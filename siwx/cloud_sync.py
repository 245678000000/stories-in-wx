"""云端同步核心引擎（方案 D：直连云盘账号 + 本机云盘文件夹二合一）。

支持目标类型：
1. 直连云盘（由 rclone 驱动，配置隔离保存在 data_dir()/cloud_rclone.conf，权限 0600）：
   - Google Drive（一键浏览器 OAuth 授权登录，长期有效）
   - OneDrive / Dropbox（一键浏览器 OAuth 授权登录）
   - WebDAV（123 云盘 / 坚果云 / Alist·百度网盘·夸克网盘 / 群晖 NAS）
   - S3 兼容对象存储（Cloudflare R2 / 阿里云 OSS / 腾讯云 COS / MinIO）
2. 本机云盘文件夹（零配置）：
   - 自动发现 iCloud 云盘、~/Library/CloudStorage/*（Google Drive / OneDrive / Dropbox）
   - 或任意用户指定的本机同步目录

安全与体验保障：
- 自动解析 macOS 系统代理（scutil --proxy），中国大陆环境直连 Google Drive 零折腾；
- 全量 1.5GB 微信明文库默认不裸传：开启后使用 siwx.pack (scrypt + AES-256-GCM)
  本地加密成单文件 .siwxpack 后再同步；
- 严格禁止同步 ai_config.json / cloud_rclone.conf 等敏感密钥文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from siwx import ai_profiles, ai_self_profile, logger as log, pack as _pack, paths
from siwx.ai_providers import build_cli_env, find_executable

# 默认同步的云端根目录名
DEFAULT_REMOTE_DIR = "微信记忆备份"
_OAUTH_TIMEOUT = 300.0
_RCLONE_SYNC_TIMEOUT = 1800.0


def _no_window_kwargs() -> dict[str, Any]:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _rclone_install_hint() -> str:
    if sys.platform == "win32":
        return "winget install Rclone.Rclone"
    if sys.platform == "darwin":
        return "brew install rclone"
    return "从 https://rclone.org/downloads/ 安装 rclone"

# OAuth 登录流程状态（同一时刻仅允许一个浏览器登录会话）
_AUTH_LOCK = threading.Lock()
_AUTH_STATE: dict[str, Any] = {
    "status": "idle",       # idle | waiting | ok | error | cancelled
    "provider": "",
    "name": "",
    "remote_dir": DEFAULT_REMOTE_DIR,
    "auth_url": "",
    "message": "",
    "target": None,
    "proc": None,
}

# 云同步执行任务状态
_SYNC_LOCK = threading.Lock()
_SYNC_STATE: dict[str, Any] = {
    "running": False,
    "cancel_requested": False,
    "progress": 0,
    "stage": "",
    "current_target": "",
    "logs": [],
    "started_at": 0,
    "finished_at": 0,
    "ok": False,
    "error": "",
    "summary": None,
    "proc": None,
}


def config_path() -> Path:
    return paths.data_dir() / "cloud_sync.json"


def rclone_conf_path() -> Path:
    return paths.data_dir() / "cloud_rclone.conf"


def staging_root() -> Path:
    return paths.data_dir() / "cloud_staging"


def _default_config() -> dict[str, Any]:
    return {
        "targets": [],
        "options": {
            "sync_self_profile": True,
            "sync_friend_profiles": True,
            "sync_exports": True,
            "sync_encrypted_db": False,
            "sync_mode": "copy",           # copy（增量不删云端） | sync（严格镜像）
            "use_system_proxy": True,
            "custom_proxy": "",
        },
        "history": [],
    }


def load_config() -> dict[str, Any]:
    p = config_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_config()
    except FileNotFoundError:
        return _default_config()
    except Exception as e:
        log.warn("cloud", f"cloud_sync.json 解析失败，回退默认: {e}")
        return _default_config()

    cfg = _default_config()
    cfg["targets"] = [x for x in (raw.get("targets") or []) if isinstance(x, dict)]
    if isinstance(raw.get("options"), dict):
        cfg["options"].update(raw["options"])
    cfg["history"] = [x for x in (raw.get("history") or []) if isinstance(x, dict)][:30]
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if os.name != "nt":
            os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def _tighten_rclone_conf_perm() -> None:
    p = rclone_conf_path()
    if p.is_file() and os.name != "nt":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass


# ── 系统代理与环境探测 ────────────────────────────────────────────

def _parse_win_proxy_server(raw: str) -> str:
    """解析 Windows 注册表 Internet Settings 的 ProxyServer 字符串。

    兼容两种常见形态：
      1. 单值：`127.0.0.1:7890` 或 `http://127.0.0.1:7890`
      2. 分协议：`http=127.0.0.1:7890;https=127.0.0.1:7890;socks=127.0.0.1:7891`
    """
    s = (raw or "").strip()
    if not s:
        return ""
    if "=" in s:
        by_proto: dict[str, str] = {}
        for seg in s.split(";"):
            seg = seg.strip()
            if "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k and v:
                by_proto[k] = v
        for key, default_scheme in (("https", "http"), ("http", "http"), ("socks", "socks5")):
            val = by_proto.get(key)
            if val:
                return val if "://" in val else f"{default_scheme}://{val}"
        return ""
    return s if "://" in s else f"http://{s}"


def _detect_windows_proxy() -> str:
    """通过 winreg 读取 Windows 当前用户的 Internet Settings 系统代理。"""
    try:
        import winreg  # type: ignore
    except ImportError:
        return ""
    subkey = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enable:
                return ""
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            return _parse_win_proxy_server(str(server or ""))
    except OSError:
        return ""


def detect_system_proxy() -> str:
    """跨平台自动探测当前开启的系统代理地址（环境变量 → Windows 注册表 / macOS scutil）。"""
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    if sys.platform == "win32":
        return _detect_windows_proxy()
    if sys.platform != "darwin":
        return ""
    try:
        out = subprocess.check_output(
            ["scutil", "--proxy"],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
    except Exception:
        return ""

    def _val(key: str) -> str:
        m = re.search(rf"^\s*{key}\s*:\s*(.+)$", out, re.M)
        return m.group(1).strip() if m else ""

    if _val("HTTPSEnable") == "1" and _val("HTTPSProxy") and _val("HTTPSPort"):
        return f"http://{_val('HTTPSProxy')}:{_val('HTTPSPort')}"
    if _val("HTTPEnable") == "1" and _val("HTTPProxy") and _val("HTTPPort"):
        return f"http://{_val('HTTPProxy')}:{_val('HTTPPort')}"
    if _val("SOCKSEnable") == "1" and _val("SOCKSProxy") and _val("SOCKSPort"):
        return f"socks5://{_val('SOCKSProxy')}:{_val('SOCKSPort')}"
    return ""


def _rclone_env(cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """构造 rclone 子进程环境变量，自动注入系统代理或用户自定义代理。"""
    env = build_cli_env()
    opts = (cfg or load_config()).get("options") or {}
    proxy = (opts.get("custom_proxy") or "").strip()
    if not proxy and opts.get("use_system_proxy", True):
        proxy = detect_system_proxy()
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy
    return env


def detect_rclone() -> dict[str, Any]:
    """检测本机是否安装了 rclone 及其版本。"""
    exe = find_executable("rclone")
    if not exe:
        return {
            "installed": False,
            "path": "",
            "version": "",
            "install_hint": _rclone_install_hint(),
        }
    ver = ""
    try:
        out = subprocess.check_output(
            [exe, "version"],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            env=build_cli_env(),
            **_no_window_kwargs(),
        )
        first = out.splitlines()[0].strip() if out else ""
        ver = first
    except Exception:
        ver = "已安装"
    return {
        "installed": True,
        "path": exe,
        "version": ver,
        "install_hint": _rclone_install_hint(),
    }


def detect_local_cloud_dirs() -> list[dict[str, Any]]:
    """自动扫描本机已挂载的云盘同步文件夹（macOS & Windows 全覆盖）。"""
    found: list[dict[str, Any]] = []
    seen_roots: set[str] = set()
    home = Path.home()

    def _add(label: str, provider: str, root_dir: Path) -> None:
        if not root_dir.is_dir():
            return
        try:
            norm = str(root_dir.resolve()).casefold()
        except OSError:
            norm = str(root_dir).casefold()
        if norm in seen_roots:
            return
        seen_roots.add(norm)
        found.append({
            "label": label,
            "provider": provider,
            "path": str(root_dir / DEFAULT_REMOTE_DIR),
            "root": str(root_dir),
        })

    if sys.platform == "win32":
        userprofile = Path(os.environ.get("USERPROFILE") or str(home))
        for env_key, label in (
            ("OneDrive", "OneDrive 本地目录"),
            ("OneDriveConsumer", "OneDrive 个人版本地目录"),
            ("OneDriveCommercial", "OneDrive 企业版本地目录"),
        ):
            val = (os.environ.get(env_key) or "").strip()
            if val:
                _add(label, "onedrive_local", Path(val))
        _add("OneDrive 本地目录", "onedrive_local", userprofile / "OneDrive")
        _add("Dropbox 本地目录", "dropbox_local", userprofile / "Dropbox")
        _add("iCloud 云盘", "icloud", userprofile / "iCloudDrive")
        _add("Google Drive 本地目录", "gdrive_local", userprofile / "Google Drive")
        return found

    # macOS 1. iCloud Drive
    icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    _add("iCloud 云盘", "icloud", icloud)

    # macOS 2. ~/Library/CloudStorage/*（Google Drive / OneDrive / Dropbox / Box 等官方桌面端）
    cs = home / "Library" / "CloudStorage"
    if cs.is_dir():
        for d in sorted(cs.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            low = d.name.lower()
            if "google" in low:
                prov = "gdrive_local"
                label = f"Google Drive 本地目录 ({d.name})"
            elif "onedrive" in low:
                prov = "onedrive_local"
                label = f"OneDrive 本地目录 ({d.name})"
            elif "dropbox" in low:
                prov = "dropbox_local"
                label = f"Dropbox 本地目录 ({d.name})"
            else:
                prov = "local_cloud"
                label = f"本机云盘 ({d.name})"
            _add(label, prov, d)

    return found


def _dir_size(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(p):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                continue
    return total


def estimate_local_sizes() -> dict[str, Any]:
    """估算四大模块各自的数据体量，方便用户在界面上直观决策要同步哪些项。"""
    data_dir = paths.data_dir()
    out_dir = paths.out_root()
    exports_dir = paths.exports_root()
    self_dir = data_dir / "ai_self_profiles"
    friend_dir = data_dir / "ai_profiles"

    return {
        "self_profile_bytes": _dir_size(self_dir),
        "friend_profiles_bytes": _dir_size(friend_dir),
        "exports_bytes": _dir_size(exports_dir),
        "output_db_bytes": _dir_size(out_dir),
    }


def get_public_state() -> dict[str, Any]:
    """返回云同步中心完整公开状态（不含任何明文凭证）。"""
    cfg = load_config()
    with _AUTH_LOCK:
        auth_view = {
            "status": _AUTH_STATE["status"],
            "provider": _AUTH_STATE["provider"],
            "name": _AUTH_STATE["name"],
            "auth_url": _AUTH_STATE["auth_url"],
            "message": _AUTH_STATE["message"],
            "target": _AUTH_STATE["target"],
        }
    return {
        "rclone": detect_rclone(),
        "system_proxy": detect_system_proxy(),
        "local_clouds": detect_local_cloud_dirs(),
        "sizes": estimate_local_sizes(),
        "targets": cfg["targets"],
        "options": cfg["options"],
        "history": cfg["history"],
        "auth": auth_view,
        "sync": get_sync_status(),
    }


def update_options(patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    allowed = {
        "sync_self_profile", "sync_friend_profiles", "sync_exports",
        "sync_encrypted_db", "sync_mode", "use_system_proxy", "custom_proxy",
    }
    for k, v in patch.items():
        if k in allowed:
            cfg["options"][k] = v
    if cfg["options"].get("sync_mode") not in ("copy", "sync"):
        cfg["options"]["sync_mode"] = "copy"
    save_config(cfg)
    return cfg["options"]


# ── rclone 远程管理：OAuth 一键登录 / WebDAV / S3 / 本机目录 ─────

def _rclone_obscure(exe: str, raw_pass: str) -> str:
    """使用 rclone obscure 混淆密码，避免长密码被 rclone 误判。"""
    proc = subprocess.run(
        [exe, "obscure", raw_pass],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5.0,
        env=build_cli_env(),
        **_no_window_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"密码编码失败: {(proc.stderr or '').strip()[:120]}")
    return proc.stdout.strip()


def _create_rclone_remote(remote_name: str, backend: str, params: dict[str, str], cfg: dict[str, Any]) -> None:
    rc = detect_rclone()
    if not rc["installed"]:
        raise RuntimeError(f"本机尚未安装 rclone，请先运行 {_rclone_install_hint()} 后重试")
    conf = rclone_conf_path()
    conf.parent.mkdir(parents=True, exist_ok=True)
    cmd = [rc["path"], "--config", str(conf), "config", "create", remote_name, backend]
    for k, v in params.items():
        if v != "":
            cmd.append(f"{k}={v}")
    cmd.append("--non-interactive")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20.0,
        env=_rclone_env(cfg),
        **_no_window_kwargs(),
    )
    _tighten_rclone_conf_perm()
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"创建云盘连接失败：{err[:260]}")


def _delete_rclone_remote(remote_name: str) -> None:
    rc = detect_rclone()
    conf = rclone_conf_path()
    if not rc["installed"] or not conf.is_file() or not remote_name:
        return
    try:
        subprocess.run(
            [rc["path"], "--config", str(conf), "config", "delete", remote_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
            env=build_cli_env(),
            **_no_window_kwargs(),
        )
    except Exception:
        pass


def start_oauth_login(provider: str, name: str = "", remote_dir: str = DEFAULT_REMOTE_DIR) -> dict[str, Any]:
    """启动 rclone 浏览器 OAuth 登录流程（支持 Google Drive / OneDrive / Dropbox）。"""
    prov_map = {
        "drive": ("drive", "Google Drive"),
        "gdrive": ("drive", "Google Drive"),
        "onedrive": ("onedrive", "OneDrive"),
        "dropbox": ("dropbox", "Dropbox"),
    }
    if provider not in prov_map:
        raise ValueError(f"不支持浏览器一键登录的云盘类型: {provider}")
    backend, default_label = prov_map[provider]
    rc = detect_rclone()
    if not rc["installed"]:
        raise ValueError(f"尚未安装 rclone，请先在终端运行 {_rclone_install_hint()}")

    cancel_oauth_login()
    cfg = load_config()
    display_name = (name or "").strip() or default_label
    clean_dir = (remote_dir or DEFAULT_REMOTE_DIR).strip().strip("/") or DEFAULT_REMOTE_DIR

    env = _rclone_env(cfg)
    proc = subprocess.Popen(
        [rc["path"], "authorize", backend],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        bufsize=1,
        **_no_window_kwargs(),
    )

    with _AUTH_LOCK:
        _AUTH_STATE.update({
            "status": "waiting",
            "provider": backend,
            "name": display_name,
            "remote_dir": clean_dir,
            "auth_url": "",
            "message": f"已唤醒浏览器，请在打开的 {default_label} 页面中登录并点击允许授权…",
            "target": None,
            "proc": proc,
        })

    def _watcher():
        lines: list[str] = []
        url_re = re.compile(r"https?://127\.0\.0\.1:\d+/auth\S*")
        timed_out = False

        def _on_oauth_timeout():
            nonlocal timed_out
            timed_out = True
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

        watchdog = threading.Timer(_OAUTH_TIMEOUT, _on_oauth_timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                lines.append(line)
                m = url_re.search(line)
                if m:
                    with _AUTH_LOCK:
                        if _AUTH_STATE["proc"] is proc:
                            _AUTH_STATE["auth_url"] = m.group(0)
            rc_code = proc.wait(timeout=10)
            full_out = "\n".join(lines)
            # 提取 rclone authorize 输出的 OAuth JSON Token（绝不写入日志）
            tm = re.search(r"--->\s*(\{[\s\S]*?\})\s*<---", full_out)
            if rc_code == 0 and tm and not timed_out:
                token_json = tm.group(1).strip()
                remote_name = f"siwx_{backend}_{uuid.uuid4().hex[:6]}"
                params: dict[str, str] = {"token": token_json}
                if backend == "drive":
                    params["scope"] = "drive"
                elif backend == "onedrive":
                    params["drive_type"] = "personal"
                _create_rclone_remote(remote_name, backend, params, cfg)
                target = _save_target_record({
                    "name": display_name,
                    "kind": "rclone",
                    "provider": backend,
                    "remote_name": remote_name,
                    "remote_dir": clean_dir,
                    "enabled": True,
                })
                with _AUTH_LOCK:
                    if _AUTH_STATE["proc"] is proc:
                        _AUTH_STATE["status"] = "ok"
                        _AUTH_STATE["message"] = f"已成功连接 {display_name}！"
                        _AUTH_STATE["target"] = target
                        _AUTH_STATE["proc"] = None
            else:
                with _AUTH_LOCK:
                    if _AUTH_STATE["proc"] is proc and _AUTH_STATE["status"] == "waiting":
                        _AUTH_STATE["status"] = "error"
                        _AUTH_STATE["message"] = (
                            "授权超时，已自动清理进程，请重试。"
                            if timed_out
                            else "授权未完成或被取消，请检查系统代理是否正常后重试。"
                        )
                        _AUTH_STATE["proc"] = None
        except Exception as e:
            with _AUTH_LOCK:
                if _AUTH_STATE["proc"] is proc:
                    _AUTH_STATE["status"] = "error"
                    _AUTH_STATE["message"] = f"授权异常：{e}"
                    _AUTH_STATE["proc"] = None
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

    threading.Thread(target=_watcher, daemon=True).start()
    # 给 rclone 0.4 秒打印本地回调地址，便于首帧即返回 auth_url
    time.sleep(0.45)
    with _AUTH_LOCK:
        return {
            "status": _AUTH_STATE["status"],
            "provider": _AUTH_STATE["provider"],
            "name": _AUTH_STATE["name"],
            "auth_url": _AUTH_STATE["auth_url"],
            "message": _AUTH_STATE["message"],
        }


def cancel_oauth_login() -> None:
    with _AUTH_LOCK:
        proc = _AUTH_STATE.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        _AUTH_STATE.update({
            "status": "idle",
            "auth_url": "",
            "message": "",
            "target": None,
            "proc": None,
        })


def _save_target_record(rec: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    tid = rec.get("id") or f"tgt_{uuid.uuid4().hex[:8]}"
    rec["id"] = tid
    rec.setdefault("enabled", True)
    rec.setdefault("last_sync_at", 0)
    rec.setdefault("last_status", "")
    rec.setdefault("last_summary", "")
    rec.setdefault("created_at", int(time.time()))

    idx = next((i for i, x in enumerate(cfg["targets"]) if x.get("id") == tid), -1)
    if idx >= 0:
        cfg["targets"][idx].update(rec)
        saved = cfg["targets"][idx]
    else:
        cfg["targets"].append(rec)
        saved = rec
    save_config(cfg)
    return saved


def add_webdav_target(data: dict[str, Any]) -> dict[str, Any]:
    """添加 WebDAV 云盘（123 云盘 / 坚果云 / Alist·百度网盘·夸克 / 群晖 NAS）。"""
    name = str(data.get("name") or "").strip() or "WebDAV 云盘"
    url = str(data.get("url") or "").strip()
    user = str(data.get("user") or "").strip()
    password = str(data.get("password") or "").strip()
    vendor = str(data.get("vendor") or "other").strip() or "other"
    remote_dir = str(data.get("remote_dir") or DEFAULT_REMOTE_DIR).strip().strip("/") or DEFAULT_REMOTE_DIR
    if not url or not re.match(r"^https?://", url, re.I):
        raise ValueError("WebDAV 地址必须以 http:// 或 https:// 开头")
    if not user or not password:
        raise ValueError("请填写 WebDAV 账号与应用密码")

    rc = detect_rclone()
    if not rc["installed"]:
        raise ValueError(f"本机未安装 rclone，请先运行 {_rclone_install_hint()}")
    obscured = _rclone_obscure(rc["path"], password)
    remote_name = f"siwx_webdav_{uuid.uuid4().hex[:6]}"
    _create_rclone_remote(remote_name, "webdav", {
        "url": url,
        "vendor": vendor,
        "user": user,
        "pass": obscured,
    }, load_config())

    return _save_target_record({
        "name": name,
        "kind": "rclone",
        "provider": "webdav",
        "remote_name": remote_name,
        "remote_dir": remote_dir,
        "endpoint_hint": url,
        "enabled": True,
    })


def add_s3_target(data: dict[str, Any]) -> dict[str, Any]:
    """添加 S3 兼容对象存储（Cloudflare R2 / 阿里云 OSS / 腾讯云 COS / MinIO）。"""
    name = str(data.get("name") or "").strip() or "对象存储 (S3/R2)"
    provider = str(data.get("s3_provider") or "Cloudflare").strip() or "Cloudflare"
    endpoint = str(data.get("endpoint") or "").strip()
    bucket = str(data.get("bucket") or "").strip().strip("/")
    ak = str(data.get("access_key_id") or "").strip()
    sk = str(data.get("secret_access_key") or "").strip()
    region = str(data.get("region") or "auto").strip()
    prefix = str(data.get("remote_dir") or DEFAULT_REMOTE_DIR).strip().strip("/") or DEFAULT_REMOTE_DIR

    if not endpoint or not bucket:
        raise ValueError("请填写 Endpoint 地址与 Bucket 名称")
    if not ak or not sk:
        raise ValueError("请填写 Access Key ID 与 Secret Access Key")

    remote_name = f"siwx_s3_{uuid.uuid4().hex[:6]}"
    _create_rclone_remote(remote_name, "s3", {
        "provider": provider,
        "endpoint": endpoint,
        "access_key_id": ak,
        "secret_access_key": sk,
        "region": region,
    }, load_config())

    return _save_target_record({
        "name": name,
        "kind": "rclone",
        "provider": "s3",
        "remote_name": remote_name,
        "remote_dir": f"{bucket}/{prefix}",
        "endpoint_hint": f"{provider} · {bucket}",
        "enabled": True,
    })


def add_local_target(data: dict[str, Any]) -> dict[str, Any]:
    """添加本机云盘文件夹目标（iCloud / OneDrive / Dropbox / Google Drive 本地目录等）。"""
    name = str(data.get("name") or "").strip()
    raw_path = str(data.get("local_path") or "").strip()
    provider = str(data.get("provider") or "local_cloud").strip()
    if not raw_path:
        raise ValueError("请填写本机云盘目标文件夹路径")
    expanded = Path(os.path.expanduser(raw_path)).resolve()
    # 防止用户误填根目录
    if str(expanded) in ("/", str(Path.home())):
        raise ValueError("请选择专门的子文件夹作为备份目录，不要直接指向根目录")
    if not name:
        name = expanded.parent.name or "本机云盘"
    return _save_target_record({
        "name": name,
        "kind": "local",
        "provider": provider,
        "local_path": str(expanded),
        "remote_dir": expanded.name,
        "enabled": True,
    })


def toggle_target(tid: str, enabled: bool) -> dict[str, Any]:
    cfg = load_config()
    for t in cfg["targets"]:
        if t.get("id") == tid:
            t["enabled"] = bool(enabled)
            save_config(cfg)
            return t
    raise ValueError("未找到指定云盘目标")


def delete_target(tid: str) -> bool:
    cfg = load_config()
    target = next((t for t in cfg["targets"] if t.get("id") == tid), None)
    if target is None:
        return False
    if target.get("kind") == "rclone" and target.get("remote_name"):
        _delete_rclone_remote(str(target["remote_name"]))
    cfg["targets"] = [t for t in cfg["targets"] if t.get("id") != tid]
    save_config(cfg)
    return True


def test_target(tid: str) -> dict[str, Any]:
    """检测目标云盘连通性并尝试读取云端剩余空间。"""
    cfg = load_config()
    t = next((x for x in cfg["targets"] if x.get("id") == tid), None)
    if t is None:
        return {"ok": False, "detail": "目标不存在"}

    t0 = time.perf_counter()
    if t.get("kind") == "local":
        p = Path(str(t.get("local_path") or ""))
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".siwx_cloud_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            usage = shutil.disk_usage(p)
            free_gb = round(usage.free / (1024 ** 3), 1)
            return {
                "ok": True,
                "ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"本机目录可读写，所在磁盘剩余 {free_gb} GB",
            }
        except Exception as e:
            return {"ok": False, "ms": 0, "detail": f"目录不可写：{e}"}

    rc = detect_rclone()
    if not rc["installed"]:
        return {"ok": False, "ms": 0, "detail": f"本机未安装 rclone，请先运行 {_rclone_install_hint()}"}
    conf = rclone_conf_path()
    rname = str(t.get("remote_name") or "")
    env = _rclone_env(cfg)

    # 先测 about（拿空间容量），不支持 about 的协议退回 lsd
    try:
        proc = subprocess.run(
            [rc["path"], "--config", str(conf), "about", f"{rname}:", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=18.0,
            env=env,
            **_no_window_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip().startswith("{"):
            info = json.loads(proc.stdout)
            free = info.get("free")
            used = info.get("used")
            total = info.get("total")
            parts = []
            if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
                parts.append(f"已用 {used / (1024**3):.1f} GB / 总计 {total / (1024**3):.1f} GB")
            elif isinstance(free, (int, float)):
                parts.append(f"可用空间 {free / (1024**3):.1f} GB")
            return {
                "ok": True,
                "ms": round((time.perf_counter() - t0) * 1000),
                "detail": "连接正常" + (f" · {'，'.join(parts)}" if parts else ""),
            }
    except Exception:
        pass

    # 回退 lsd 根路径（S3 需要带 bucket）
    probe_target = f"{rname}:"
    if t.get("provider") == "s3" and t.get("remote_dir"):
        bucket = str(t["remote_dir"]).split("/")[0]
        probe_target = f"{rname}:{bucket}"
    try:
        proc = subprocess.run(
            [rc["path"], "--config", str(conf), "lsd", probe_target, "--max-depth", "1"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=18.0,
            env=env,
            **_no_window_kwargs(),
        )
        if proc.returncode == 0:
            return {
                "ok": True,
                "ms": round((time.perf_counter() - t0) * 1000),
                "detail": "连接正常，远端访问通过",
            }
        err = (proc.stderr or proc.stdout or "").strip()
        return {
            "ok": False,
            "ms": round((time.perf_counter() - t0) * 1000),
            "detail": f"连接失败：{err[:220]}",
        }
    except Exception as e:
        return {"ok": False, "ms": 0, "detail": f"测试超时或异常：{e}"}


# ── 本地暂存区增量准备 + 全量数据库加密打包 ────────────────────────

def _safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "").strip())[:48] or "unnamed"


def _copy_if_changed(src: Path, dst: Path) -> bool:
    """增量比对 (size, mtime_ns)，仅在文件变化时拷贝，减少磁盘写入。"""
    st = src.stat()
    if dst.is_file():
        dst_st = dst.stat()
        if dst_st.st_size == st.st_size and abs(dst_st.st_mtime_ns - st.st_mtime_ns) < 1_000_000:
            return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def _write_text_if_changed(dst: Path, text: str) -> bool:
    data = text.encode("utf-8")
    if dst.is_file():
        try:
            if dst.read_bytes() == data:
                return False
        except OSError:
            pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    return True


def _sync_local_tree(src_dir: Path, dst_dir: Path, mirror: bool = False,
                     log_cb: Callable[[str], None] | None = None) -> tuple[int, int]:
    """将暂存区增量同步到本地云盘文件夹，返回 (拷贝文件数, 拷贝字节数)。"""
    copied_files = 0
    copied_bytes = 0
    expected_rels: set[str] = set()

    for root, _dirs, files in os.walk(src_dir):
        rel_root = Path(root).relative_to(src_dir)
        for fn in files:
            if fn.startswith(".") or fn.endswith(".part") or fn.endswith(".tmp"):
                continue
            sp = Path(root) / fn
            rel = str((rel_root / fn).as_posix())
            expected_rels.add(rel)
            dp = dst_dir / rel_root / fn
            if _copy_if_changed(sp, dp):
                copied_files += 1
                try:
                    copied_bytes += sp.stat().st_size
                except OSError:
                    pass

    if mirror and dst_dir.is_dir():
        for root, _dirs, files in os.walk(dst_dir, topdown=False):
            rel_root = Path(root).relative_to(dst_dir)
            for fn in files:
                rel = str((rel_root / fn).as_posix())
                if rel not in expected_rels and not fn.startswith("."):
                    try:
                        (Path(root) / fn).unlink(missing_ok=True)
                    except OSError:
                        pass

    if log_cb:
        mb = copied_bytes / (1024 * 1024)
        log_cb(f"本机云盘增量写入完成：更新 {copied_files} 个文件（{mb:.2f} MB）")
    return copied_files, copied_bytes


def _prepare_staging(
    options: dict[str, Any],
    db_password: str,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[int, str], None],
) -> Path:
    """按用户勾选的同步内容在 cloud_staging/ 准备干净、无敏感密钥的目录树。"""
    stage = staging_root()
    stage.mkdir(parents=True, exist_ok=True)
    data_dir = paths.data_dir()

    # 1. 我的个人总档案（自动同时导出精美离线 HTML 传记 + ME.md + JSON）
    d_self = stage / "01_我的个人总档案"
    if options.get("sync_self_profile", True):
        src_self = data_dir / "ai_self_profiles"
        if src_self.is_dir():
            cnt = 0
            for acc_dir in sorted(src_self.iterdir()):
                if not acc_dir.is_dir():
                    continue
                prof = ai_self_profile.get_self_profile(acc_dir.name)
                if not prof:
                    continue
                out_acc = d_self / acc_dir.name
                _write_text_if_changed(out_acc / "我的微信数字档案.html", ai_self_profile.render_self_html(prof))
                _write_text_if_changed(out_acc / "ME_个人数字档案.md", ai_self_profile.render_me_markdown(prof))
                _copy_if_changed(acc_dir / "current.json", out_acc / "archive.json")
                cnt += 1
            log_cb(f"[准备] 个人总档案：{cnt} 份（含离线 HTML 传记与 ME.md）")
    elif d_self.exists():
        shutil.rmtree(d_self, ignore_errors=True)

    # 2. 好友人物档案与对话风格 Skill
    d_friends = stage / "02_好友人物档案与Skill"
    if options.get("sync_friend_profiles", True):
        src_fr = data_dir / "ai_profiles"
        if src_fr.is_dir():
            cnt = 0
            for acc_dir in sorted(src_fr.iterdir()):
                if not acc_dir.is_dir():
                    continue
                out_acc = d_friends / acc_dir.name
                for fp in sorted(acc_dir.glob("*.json")):
                    try:
                        raw = json.loads(fp.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    disp = _safe_filename(str(raw.get("display") or raw.get("username") or fp.stem))
                    _write_text_if_changed(out_acc / f"{disp}_SKILL.md", ai_profiles.render_skill_markdown(raw))
                    _copy_if_changed(fp, out_acc / "json" / fp.name)
                    cnt += 1
            log_cb(f"[准备] 好友人物档案与 Skill：{cnt} 位联系人")
    elif d_friends.exists():
        shutil.rmtree(d_friends, ignore_errors=True)

    # 3. 导出的聊天与朋友圈记录
    d_exp = stage / "03_导出的聊天与朋友圈"
    if options.get("sync_exports", True):
        exp_root = paths.exports_root()
        if exp_root.is_dir():
            _sync_local_tree(exp_root, d_exp, mirror=True)
            log_cb(f"[准备] 导出的聊天与朋友圈记录已整理就绪")
    elif d_exp.exists():
        shutil.rmtree(d_exp, ignore_errors=True)

    # 4. 加密全量微信聊天与朋友圈数据库（scrypt + AES-256-GCM 单文件保险箱）
    d_db = stage / "04_加密全量聊天数据库"
    if options.get("sync_encrypted_db", False):
        if not db_password or len(db_password) < 8:
            raise ValueError("开启「同步全量聊天数据库」时，必须设置至少 8 位本地加密密码，禁止明文上传")
        out_root = paths.out_root()
        d_db.mkdir(parents=True, exist_ok=True)
        for acc_dir in sorted(out_root.iterdir()):
            if not acc_dir.is_dir() or not (acc_dir / "message").is_dir():
                continue
            # 收集该账号全部 .db 文件并算签名，若数据库没变化则直接复用已有加密包！
            files: list[tuple[str, Path]] = []
            sig_items: list[tuple[str, int, int]] = []
            for sub in ("message", "contact", "session", "sns", "head_image"):
                sd = acc_dir / sub
                if not sd.is_dir():
                    continue
                for db in sorted(sd.glob("*.db")):
                    rel = f"{sub}/{db.name}"
                    st = db.stat()
                    files.append((rel, db))
                    sig_items.append((rel, st.st_size, st.st_mtime_ns))
            if not files:
                continue
            pw_hash = hashlib.sha256(db_password.encode("utf-8")).hexdigest()[:16]
            sig_str = json.dumps({"pw": pw_hash, "files": sig_items}, sort_keys=True)
            pack_path = d_db / f"wechat_db_{acc_dir.name}.siwxpack"
            sig_path = d_db / f".sig_{acc_dir.name}.json"
            if pack_path.is_file() and sig_path.is_file() and sig_path.read_text(encoding="utf-8") == sig_str:
                log_cb(f"[加密保险箱] 账号 {acc_dir.name} 数据库未变化，直接复用已有 AES-256 加密包")
                continue

            log_cb(f"[加密保险箱] 正在流式加密 {acc_dir.name} 的 {len(files)} 个数据库文件（scrypt + AES-256-GCM）…")

            def _pk_prog(pct: int, msg: str):
                progress_cb(min(45, 5 + int(pct * 0.4)), f"正在本地加密全量库：{pct}% ({msg})")

            res = _pack.write_pack(
                pack_path,
                password=db_password,
                files=files,
                meta={"account": acc_dir.name, "kind": "cloud_db_vault", "created_at": int(time.time())},
                progress=_pk_prog,
            )
            sig_path.write_text(sig_str, encoding="utf-8")
            mb = res["size"] / (1024 * 1024)
            log_cb(f"[加密保险箱] 完成：{pack_path.name}（{mb:.1f} MB，已加密保护）")
    elif d_db.exists():
        shutil.rmtree(d_db, ignore_errors=True)

    # 写入一份简洁说明文件，方便你在手机云盘查看目录结构
    readme_txt = (
        "# 微信记忆（Stories in WX）云端备份目录\n\n"
        f"- 最近整理时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        "- `01_我的个人总档案/`：离线可读 HTML 传记与 ME.md\n"
        "- `02_好友人物档案与Skill/`：已建档好友的 SKILL.md 与画像数据\n"
        "- `03_导出的聊天与朋友圈/`：你导出的可读记录与备份包\n"
        "- `04_加密全量聊天数据库/`：本地 AES-256-GCM 加密后的全量数据库容器（无密码无法打开）\n\n"
        "> 隐私说明：本目录绝不包含你的 AI API 密钥或云盘登录凭证。\n"
    )
    _write_text_if_changed(stage / "README_备份说明.md", readme_txt)
    return stage


# ── 一键同步后台任务 ──────────────────────────────────────────────

def get_sync_status() -> dict[str, Any]:
    with _SYNC_LOCK:
        return {
            "running": _SYNC_STATE["running"],
            "progress": _SYNC_STATE["progress"],
            "stage": _SYNC_STATE["stage"],
            "current_target": _SYNC_STATE["current_target"],
            "logs": list(_SYNC_STATE["logs"][-120:]),
            "started_at": _SYNC_STATE["started_at"],
            "finished_at": _SYNC_STATE["finished_at"],
            "ok": _SYNC_STATE["ok"],
            "error": _SYNC_STATE["error"],
            "summary": _SYNC_STATE["summary"],
        }


def cancel_sync() -> bool:
    with _SYNC_LOCK:
        if not _SYNC_STATE["running"]:
            return False
        _SYNC_STATE["cancel_requested"] = True
        proc = _SYNC_STATE.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return True


def start_sync(target_ids: list[str] | None = None, db_password: str = "") -> dict[str, Any]:
    """启动异步云端同步任务（支持指定单个目标，或一键推送所有已启用云盘）。"""
    cfg = load_config()
    opts = cfg["options"]
    if target_ids:
        wanted = set(target_ids)
        targets = [t for t in cfg["targets"] if t.get("id") in wanted]
    else:
        targets = [t for t in cfg["targets"] if t.get("enabled", True)]

    if not targets:
        raise ValueError("请先添加并启用至少一个云盘目标")
    if opts.get("sync_encrypted_db") and len(db_password or "") < 8:
        raise ValueError("已开启全量聊天数据库同步，请输入至少 8 位本地加密密码")

    with _SYNC_LOCK:
        if _SYNC_STATE["running"]:
            raise ValueError("当前已有同步任务正在运行中，请稍候")
        _SYNC_STATE.update({
            "running": True,
            "cancel_requested": False,
            "progress": 2,
            "stage": "正在准备待同步文件…",
            "current_target": "",
            "logs": [],
            "started_at": int(time.time()),
            "finished_at": 0,
            "ok": False,
            "error": "",
            "summary": None,
            "proc": None,
        })

    def _append_log(msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        with _SYNC_LOCK:
            _SYNC_STATE["logs"].append(f"[{ts}] {msg}")

    def _set_progress(pct: int, stage: str, cur_target: str | None = None):
        with _SYNC_LOCK:
            _SYNC_STATE["progress"] = max(0, min(100, pct))
            _SYNC_STATE["stage"] = stage
            if cur_target is not None:
                _SYNC_STATE["current_target"] = cur_target

    def _worker():
        t0 = time.perf_counter()
        results: list[dict[str, Any]] = []
        any_error = ""
        try:
            stage = _prepare_staging(opts, db_password, _append_log, _set_progress)
            sync_mode = opts.get("sync_mode", "copy")
            rc = detect_rclone()
            conf = rclone_conf_path()
            env = _rclone_env(cfg)

            total_targets = len(targets)
            for idx, tgt in enumerate(targets):
                with _SYNC_LOCK:
                    if _SYNC_STATE["cancel_requested"]:
                        raise RuntimeError("同步已被用户手动取消")

                t_name = str(tgt.get("name") or tgt.get("id"))
                base_pct = 50 + int(idx * (48 / max(1, total_targets)))
                _set_progress(base_pct, f"正在推送到 {t_name} ({idx + 1}/{total_targets})…", t_name)
                _append_log(f"==> 开始同步至「{t_name}」")

                t_ok = False
                t_msg = ""
                if tgt.get("kind") == "local":
                    dst = Path(str(tgt.get("local_path") or ""))
                    try:
                        n_files, n_bytes = _sync_local_tree(
                            stage, dst, mirror=(sync_mode == "sync"), log_cb=_append_log
                        )
                        t_ok = True
                        t_msg = f"已更新 {n_files} 个文件 ({n_bytes / (1024*1024):.2f} MB)"
                    except Exception as e:
                        t_ok = False
                        t_msg = str(e)
                        _append_log(f"× 写入本机云盘失败：{e}")
                else:
                    if not rc["installed"]:
                        t_ok = False
                        t_msg = "本机未安装 rclone"
                        _append_log(f"× {t_msg}")
                    else:
                        rname = str(tgt.get("remote_name") or "")
                        rdir = str(tgt.get("remote_dir") or DEFAULT_REMOTE_DIR).strip("/")
                        dest = f"{rname}:{rdir}"
                        subcmd = "sync" if sync_mode == "sync" else "copy"
                        cmd = [
                            rc["path"], "--config", str(conf),
                            subcmd, str(stage), dest,
                            "--exclude", ".sig_*.json",
                            "--exclude", ".DS_Store",
                            "--transfers", "4",
                            "--stats", "1s",
                            "--stats-one-line",
                            "-v",
                        ]
                        proc = subprocess.Popen(
                            cmd,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=env,
                            bufsize=1,
                            **_no_window_kwargs(),
                        )
                        with _SYNC_LOCK:
                            _SYNC_STATE["proc"] = proc
                        last_stat = ""
                        err_lines: list[str] = []
                        sync_timed_out = False

                        def _on_sync_timeout(p=proc):
                            nonlocal sync_timed_out
                            sync_timed_out = True
                            if p.poll() is None:
                                try:
                                    p.terminate()
                                except Exception:
                                    pass

                        sync_watchdog = threading.Timer(_RCLONE_SYNC_TIMEOUT, _on_sync_timeout)
                        sync_watchdog.daemon = True
                        sync_watchdog.start()
                        code = -1
                        try:
                            assert proc.stdout is not None
                            for raw in proc.stdout:
                                line = raw.strip()
                                if not line:
                                    continue
                                if "Transferred:" in line or "%" in line:
                                    last_stat = line
                                    m_pct = re.search(r"(\d{1,3})%", line)
                                    if m_pct:
                                        sub_p = int(m_pct.group(1))
                                        span = 48 / max(1, total_targets)
                                        _set_progress(int(base_pct + sub_p * span / 100), f"{t_name}: {line[:90]}", t_name)
                                    _append_log(line)
                                elif "ERROR" in line or "Failed" in line or "Copied" in line:
                                    _append_log(line)
                                    if "ERROR" in line or "Failed" in line:
                                        err_lines.append(line)
                            code = proc.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            sync_timed_out = True
                        finally:
                            sync_watchdog.cancel()
                            if proc.poll() is None:
                                try:
                                    proc.terminate()
                                    proc.wait(timeout=2)
                                except Exception:
                                    try:
                                        proc.kill()
                                    except Exception:
                                        pass
                            if proc.stdout is not None:
                                try:
                                    proc.stdout.close()
                                except Exception:
                                    pass
                            with _SYNC_LOCK:
                                if _SYNC_STATE.get("proc") is proc:
                                    _SYNC_STATE["proc"] = None
                        if sync_timed_out:
                            t_ok = False
                            t_msg = "rclone 同步超时，已安全终止子进程"
                            _append_log(f"× 「{t_name}」{t_msg}")
                        elif code == 0:
                            t_ok = True
                            t_msg = last_stat or "增量同步完成（无变更或已全部上传）"
                            _append_log(f"√ 「{t_name}」同步成功")
                        else:
                            t_ok = False
                            t_msg = (err_lines[-1] if err_lines else f"rclone 返回退出码 {code}")[:200]
                            _append_log(f"× 「{t_name}」同步失败：{t_msg}")

                results.append({"id": tgt["id"], "name": t_name, "ok": t_ok, "detail": t_msg})
                if not t_ok and not any_error:
                    any_error = f"{t_name}: {t_msg}"

                # 更新该目标的最近同步时间与状态
                fresh_cfg = load_config()
                for item in fresh_cfg["targets"]:
                    if item.get("id") == tgt["id"]:
                        item["last_sync_at"] = int(time.time())
                        item["last_status"] = "ok" if t_ok else "error"
                        item["last_summary"] = t_msg[:120]
                        break
                save_config(fresh_cfg)

            elapsed = round(time.perf_counter() - t0, 1)
            ok_cnt = sum(1 for r in results if r["ok"])
            all_ok = ok_cnt == len(results)
            summary = {
                "ok_count": ok_cnt,
                "total_count": len(results),
                "elapsed_sec": elapsed,
                "results": results,
            }

            # 写入同步历史
            fresh_cfg = load_config()
            fresh_cfg["history"].insert(0, {
                "ts": int(time.time()),
                "ok": all_ok,
                "elapsed_sec": elapsed,
                "targets": [r["name"] for r in results],
                "detail": f"成功 {ok_cnt}/{len(results)} 个云盘，耗时 {elapsed}s",
            })
            fresh_cfg["history"] = fresh_cfg["history"][:30]
            save_config(fresh_cfg)

            with _SYNC_LOCK:
                _SYNC_STATE.update({
                    "running": False,
                    "progress": 100 if all_ok else _SYNC_STATE["progress"],
                    "stage": f"同步完成（{ok_cnt}/{len(results)} 成功，耗时 {elapsed}s）",
                    "finished_at": int(time.time()),
                    "ok": all_ok,
                    "error": "" if all_ok else any_error,
                    "summary": summary,
                })
        except Exception as e:
            _append_log(f"× 同步中止：{e}")
            with _SYNC_LOCK:
                _SYNC_STATE.update({
                    "running": False,
                    "stage": "同步失败或已取消",
                    "finished_at": int(time.time()),
                    "ok": False,
                    "error": str(e),
                    "proc": None,
                })

    threading.Thread(target=_worker, daemon=True).start()
    return get_sync_status()
