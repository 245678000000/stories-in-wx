"""macOS 免关 SIP 临时副本一键取密引擎。

设计目标：
  让开启了 SIP（系统完整性保护）的普通 macOS 用户无需进入恢复模式关闭 SIP，
  也无需修改官方 /Applications/WeChat.app，即可安全捕获微信 4.x 数据库密钥并解密。

核心原理：
  1. 将官方 WeChat.app 完整克隆到临时目录（使用 ditto 保留符号链接与全部框架）；
  2. 仅对临时副本执行本地 ad-hoc 签名并附加 com.apple.security.get-task-allow=true；
     由于具备调试权限，macOS AMFI 在 SIP 开启时同样允许 LLDB 附着该临时副本；
  3. 退出原微信并启动临时副本，用户扫码登录一次，触发 SQLCipher / CCKeyDerivationPBKDF；
  4. 复用 siwx.strategies.macos_lldb 捕获 32 字节 passphrase，逐库 PBKDF2-SHA512 + HMAC 验真入库；
  5. 在 finally 中无条件终止临时副本并彻底删除临时目录，官方 WeChat.app 零改动。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from siwx import extract, keystore
from siwx import logger as _slog
from siwx.discover import find_wechat_pids, wxid_of
from siwx.sqlcipher import collect_db_files, verify_enc_key
from siwx.strategies import macos_lldb

TEMP_PREFIX = "siwx-wechat-nosip-"
MIN_FREE_BYTES = 1_200_000_000  # 至少预留约 1.2GB 临时空间用于克隆微信 App

# 仅附加标准本地调试授权，绝不附带受限 entitlement（否则 ad-hoc 签名会被 AMFI 拒绝）
_ENTITLEMENTS_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.security.get-task-allow</key>
  <true/>
  <key>com.apple.security.cs.allow-unsigned-executable-memory</key>
  <true/>
  <key>com.apple.security.cs.disable-library-validation</key>
  <true/>
</dict>
</plist>
"""

_MINIMAL_ENTITLEMENTS_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.security.get-task-allow</key>
  <true/>
</dict>
</plist>
"""


def find_official_wechat_app() -> Path | None:
    """查找本机已安装的官方微信 App Bundle 路径。"""
    candidates = [
        Path("/Applications/WeChat.app"),
        Path.home() / "Applications" / "WeChat.app",
    ]
    for p in candidates:
        if (p / "Contents" / "MacOS" / "WeChat").is_file():
            return p
    return None


def detect_sip_status() -> dict:
    """探测 macOS SIP 状态（非 macOS 或命令不可用时返回未知）。"""
    if sys.platform != "darwin":
        return {"enabled": None, "raw": "non-darwin"}
    try:
        r = subprocess.run(
            ["csrutil", "status"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        raw = (r.stdout or r.stderr or "").strip()
        low = raw.lower()
        if "enabled" in low:
            return {"enabled": True, "raw": raw}
        if "disabled" in low:
            return {"enabled": False, "raw": raw}
        return {"enabled": None, "raw": raw}
    except Exception as e:
        return {"enabled": None, "raw": f"check-error: {e}"}


def list_stale_temp_dirs(base_dir: Path | None = None) -> list[Path]:
    """列出残留的临时副本目录（防止上次异常退出占用磁盘）。"""
    root = Path(base_dir) if base_dir is not None else Path(tempfile.gettempdir())
    if not root.is_dir():
        return []
    out = []
    try:
        for p in root.iterdir():
            if p.is_dir() and p.name.startswith(TEMP_PREFIX):
                out.append(p)
    except OSError:
        pass
    return sorted(out)


def cleanup_stale_temps(base_dir: Path | None = None) -> dict:
    """清理本机所有残留的免关 SIP 临时微信副本目录。"""
    dirs = list_stale_temp_dirs(base_dir)
    removed = 0
    errors = []
    for d in dirs:
        try:
            shutil.rmtree(d)
            removed += 1
        except OSError as e:
            errors.append(f"{d.name}: {e}")
    return {"ok": len(errors) == 0, "removed": removed, "errors": errors}


def check_environment() -> dict:
    """前置体检：返回当前机器是否满足免关 SIP 临时副本取密条件。"""
    if sys.platform != "darwin":
        return {
            "supported": False,
            "ready": False,
            "platform": sys.platform,
            "reason": "仅 macOS 需要免关 SIP 模式，当前平台直接使用一键提取即可。",
        }

    wechat_app = find_official_wechat_app()
    lldb_bin = shutil.which("lldb")
    codesign_bin = shutil.which("codesign")
    ditto_bin = shutil.which("ditto")
    sip = detect_sip_status()
    pids = find_wechat_pids()
    stale = list_stale_temp_dirs()

    free_bytes = 0
    try:
        free_bytes = shutil.disk_usage(tempfile.gettempdir()).free
    except OSError:
        free_bytes = 0
    free_gb = round(free_bytes / (1024 ** 3), 2)

    issues = []
    if wechat_app is None:
        issues.append("未在 /Applications/WeChat.app 找到已安装的微信客户端。")
    if not lldb_bin:
        issues.append("未检测到 lldb 调试工具，请在终端运行 xcode-select --install 安装命令行工具。")
    if not codesign_bin or not ditto_bin:
        issues.append("缺少系统签名/复制工具（codesign 或 ditto）。")
    if free_bytes and free_bytes < MIN_FREE_BYTES:
        issues.append(f"临时目录可用空间不足（当前 {free_gb} GB，建议至少预留 1.2 GB）。")

    return {
        "supported": True,
        "ready": len(issues) == 0,
        "platform": sys.platform,
        "wechat_app": str(wechat_app) if wechat_app else "",
        "wechat_running": bool(pids),
        "wechat_pids": pids,
        "has_lldb": bool(lldb_bin),
        "has_codesign": bool(codesign_bin),
        "sip_enabled": sip["enabled"],
        "sip_raw": sip["raw"],
        "free_gb": free_gb,
        "stale_temp_count": len(stale),
        "issues": issues,
    }


def _sign_temp_bundle(temp_app: Path, ent_file: Path, log_fn: Callable[[str], None]) -> None:
    """仅对临时副本执行 ad-hoc 签名并附加 get-task-allow，不动官方微信。"""
    # 清除临时副本上的扩展隔离属性，避免 Gatekeeper 拦截启动
    subprocess.run(["xattr", "-cr", str(temp_app)], capture_output=True, timeout=30)

    # 先尝试整包深度签名；若遇个别嵌入式插件失败，再降级逐组件重签 + 主包重签
    cmd = [
        "codesign", "--force", "--deep", "--sign", "-",
        "--entitlements", str(ent_file),
        str(temp_app),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode == 0:
        return

    log_fn("[nosip] 整包签名遇到嵌套框架限制，自动切换逐组件重签…")
    # 对内部 dylib / framework / appex 先做无 entitlement 的 ad-hoc 签名
    contents = temp_app / "Contents"
    nested: list[Path] = []
    for pattern in ("*.dylib", "*.framework", "*.appex", "*.xpc"):
        nested.extend(contents.rglob(pattern))
    # 路径越深越先签
    nested.sort(key=lambda p: len(p.parts), reverse=True)
    for item in nested:
        subprocess.run(
            ["codesign", "--force", "--sign", "-", str(item)],
            capture_output=True,
            timeout=30,
        )

    # 主可执行体先用完整 plist 试签，失败再降级最小 get-task-allow plist
    res2 = subprocess.run(
        ["codesign", "--force", "--sign", "-", "--entitlements", str(ent_file), str(temp_app)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if res2.returncode == 0:
        return

    min_ent = ent_file.with_name("entitlements_min.plist")
    min_ent.write_text(_MINIMAL_ENTITLEMENTS_PLIST, encoding="utf-8")
    res3 = subprocess.run(
        ["codesign", "--force", "--sign", "-", "--entitlements", str(min_ent), str(temp_app)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if res3.returncode != 0:
        err_msg = (res3.stderr or res3.stdout or res.stderr or "未知签名错误").strip()
        raise RuntimeError(f"临时微信副本本地签名失败：{err_msg[:260]}")


def _stop_process_gracefully(proc: subprocess.Popen | None) -> None:
    """安全终止我们拉起的临时微信副本进程。"""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    except Exception:
        pass


def _derive_and_save_candidates(
    candidates: list[str],
    page1_by_salt: dict[str, bytes],
    log_fn: Callable[[str], None],
) -> tuple[dict[str, str], int]:
    """将捕获到的 32 字节 passphrase 候选逐库 PBKDF2 派生并经 SQLCipher HMAC 验真入库。"""
    store = keystore.load()
    matched: dict[str, str] = {}
    newly_added = 0

    for cand_hex in candidates:
        try:
            pass_bytes = bytes.fromhex(cand_hex)
        except ValueError:
            continue
        hit_this = 0
        for salt_hex, page1 in page1_by_salt.items():
            if salt_hex in matched:
                continue
            dk = hashlib.pbkdf2_hmac(
                macos_lldb.PBKDF2_DIGEST,
                pass_bytes,
                bytes.fromhex(salt_hex),
                macos_lldb.PBKDF2_ITERATIONS,
                dklen=macos_lldb.PBKDF2_DKLEN,
            )
            if verify_enc_key(dk, page1):
                k_hex = dk.hex()
                matched[salt_hex] = k_hex
                hit_this += 1
                if salt_hex not in store:
                    newly_added += 1
                keystore.insert(store, salt_hex, k_hex, "macos_nosip_lldb")
                log_fn(f"  [nosip] 验真通过 salt={salt_hex[:16]}... (key={k_hex[:8]}...)")
        if hit_this > 0 and len(matched) >= len(page1_by_salt):
            break

    if matched:
        keystore.save(store)
    return matched, newly_added


def run_nosip_capture(
    db_dir: str,
    out_dir: str,
    log_fn=print,
    progress_cb: Callable[[int, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    auto_quit_wechat: bool = True,
) -> dict:
    """执行完整的 macOS 免关 SIP 临时副本取密 + 自动解密流程。"""
    log_fn = _slog.ensure_dual(log_fn, "nosip")
    dbg_fn = lambda msg: _slog.detailed("nosip", str(msg))

    def _prog(pct: int, msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    def _cancelled() -> bool:
        return bool(should_cancel and should_cancel())

    env = check_environment()
    if not env.get("ready"):
        msg = "；".join(env.get("issues") or [env.get("reason") or "当前环境不满足免关 SIP 取密条件"])
        raise RuntimeError(msg)

    wxid = wxid_of(db_dir)
    _prog(5, "检查目标微信数据库与已有密钥缓存")
    log_fn(f"[nosip] 1/6 检查账号 {wxid} 的加密数据库…")
    entries = collect_db_files(db_dir)
    if not entries:
        raise RuntimeError(
            "未在目标目录发现加密数据库文件。若开启了 macOS 隐私保护，请先在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」勾选本应用后重启。"
        )
    page1_by_salt = {}
    for e in entries:
        page1_by_salt.setdefault(e.salt_hex, e.page1)

    # 先检查密钥库是否已完整覆盖（避免无谓克隆副本）
    store = keystore.load()
    cached_ok = 0
    for salt_hex, page1 in page1_by_salt.items():
        rec = store.get(salt_hex)
        if rec:
            try:
                if verify_enc_key(bytes.fromhex(rec["key"]), page1):
                    cached_ok += 1
            except ValueError:
                pass
    if cached_ok >= len(page1_by_salt):
        log_fn(f"[nosip] 密钥库已完整覆盖全部 {cached_ok}/{len(page1_by_salt)} 个数据库，直接跳过取密并开始解密！")
        _prog(80, "密钥缓存已全覆盖，开始并行解密")
        dec = extract.decrypt_dir(
            db_dir, out_dir, log_fn, entries=entries, should_cancel=should_cancel
        )
        _prog(100, "解密完成")
        return {
            "wxid": wxid,
            "db_dir": db_dir,
            "total_salts": len(page1_by_salt),
            "verified": cached_ok,
            "newly_matched": 0,
            "decrypt": dec,
            "reused_cache": True,
        }

    wechat_app = Path(env["wechat_app"])
    tmp_root = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    temp_app = tmp_root / "WeChatTemp.app"
    ent_file = tmp_root / "entitlements.plist"
    proc: subprocess.Popen | None = None

    try:
        if _cancelled():
            raise RuntimeError("用户已取消取密任务")

        # 步骤 2：克隆官方微信到临时目录（原官方 App 绝不改动）
        _prog(15, "正在安全复制临时微信副本（原官方微信零改动）")
        log_fn(f"[nosip] 2/6 克隆官方微信副本至临时目录（约 2~5 秒，不动 /Applications/WeChat.app）…")
        r_copy = subprocess.run(
            ["ditto", str(wechat_app), str(temp_app)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if r_copy.returncode != 0 or not (temp_app / "Contents" / "MacOS" / "WeChat").is_file():
            err = (r_copy.stderr or r_copy.stdout or "ditto 复制失败").strip()
            raise RuntimeError(f"复制临时微信副本失败：{err[:240]}")

        if _cancelled():
            raise RuntimeError("用户已取消取密任务")

        # 步骤 3：仅对临时副本执行本地调试权限签名
        _prog(35, "为临时副本附加本地调试签名（无需关闭 SIP）")
        log_fn("[nosip] 3/6 为临时微信副本附加 get-task-allow 本地签名…")
        ent_file.write_text(_ENTITLEMENTS_PLIST, encoding="utf-8")
        _sign_temp_bundle(temp_app, ent_file, log_fn)

        if _cancelled():
            raise RuntimeError("用户已取消取密任务")

        # 步骤 4：退出正在运行的原微信并拉起临时副本
        _prog(48, "准备启动临时微信副本供扫码登录")
        running_pids = find_wechat_pids()
        if running_pids and auto_quit_wechat:
            log_fn(f"[nosip] 4/6 检测到正在运行的微信（PID={running_pids}），先温和退出以让临时副本接管登录…")
            subprocess.run(["killall", "WeChat"], capture_output=True, timeout=10)
            for _ in range(15):
                if not find_wechat_pids():
                    break
                time.sleep(0.2)

        temp_bin = temp_app / "Contents" / "MacOS" / "WeChat"
        log_fn("[nosip] 启动临时微信副本，准备挂接 LLDB 断点…")
        proc = subprocess.Popen(
            [str(temp_bin)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(1.5)
        if proc.poll() is not None:
            raise RuntimeError(
                f"临时微信副本启动后立即退出（退出码 {proc.returncode}）。请重试或改用「手动导入密钥」。"
            )

        if _cancelled():
            raise RuntimeError("用户已取消取密任务")

        # 步骤 5：挂接 LLDB 等待用户扫码登录
        _prog(58, "请在弹出的临时微信窗口中手机扫码登录（登录成功后几秒自动捕获）")
        log_fn("=" * 56)
        log_fn("[nosip] 5/6 LLDB 已就绪！请在弹出的临时微信窗口中扫码登录（150 秒内）")
        log_fn("[nosip]     登录成功后几秒内会自动捕获密钥、关闭临时副本并开始解密！")
        log_fn("=" * 56)

        candidates = macos_lldb._capture_passphrase_via_lldb(proc.pid, log_fn, dbg_fn)
        if not candidates:
            raise RuntimeError(
                "在等待窗口内未捕获到密钥。请确认已在弹出的临时微信窗口中完成了扫码登录，且微信版本为 4.1.8+。"
            )

        _prog(78, f"已捕获 {len(candidates)} 组候选密钥，正在 PBKDF2 派生并逐库验真")
        log_fn(f"[nosip] 捕获到 {len(candidates)} 个候选密钥，开始对 {len(page1_by_salt)} 个数据库逐一验真…")
        matched, newly_added = _derive_and_save_candidates(candidates, page1_by_salt, log_fn)

        # 立即关闭临时微信副本，释放文件锁后再并行解密
        _stop_process_gracefully(proc)
        proc = None

        if not matched:
            raise RuntimeError(
                "已捕获到候选密钥，但未通过目标账号数据库的 HMAC 校验。请确认刚才扫码登录的是当前选中的同一个微信号。"
            )

        total_verified = max(len(matched), cached_ok)
        _prog(86, f"密钥验真通过 {len(matched)}/{len(page1_by_salt)}，正在并行解密全部数据库")
        log_fn(f"[nosip] 6/6 密钥已入库（新增 {newly_added} 条），开始并行解密数据库…")
        dec = extract.decrypt_dir(
            db_dir, out_dir, log_fn, entries=entries, should_cancel=should_cancel
        )
        _prog(100, "免关 SIP 取密与解密全部完成！临时副本已清理，现在可正常打开官方微信")
        log_fn("[nosip] 全部完成！临时微信副本已自动销毁，现在可以直接打开官方原版微信正常使用。")
        return {
            "wxid": wxid,
            "db_dir": db_dir,
            "total_salts": len(page1_by_salt),
            "verified": total_verified,
            "newly_matched": len(matched),
            "newly_added": newly_added,
            "decrypt": dec,
            "reused_cache": False,
        }
    finally:
        # 铁律清理：无论成功、异常或取消，必须杀掉临时副本进程并删干净临时目录
        _stop_process_gracefully(proc)
        try:
            if tmp_root.exists():
                shutil.rmtree(tmp_root, ignore_errors=True)
                _slog.detailed("nosip", f"已清理临时副本目录: {tmp_root.name}")
        except Exception:
            pass
