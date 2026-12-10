"""自动更新 —— 版本检查 + 平台检测 + 安装替换。

流程:
1. 启动时异步拉取远程 version.json（第三方反代 + GitHub Raw 双源择优）
2. 比对本地版本 → 有新版本则提示
3. 用户确认 → 下载对应平台产物到系统临时目录 → 校验 SHA-256 → 安装
4. 安装（纯 Python，双平台统一，不依赖打包进产物的外部脚本）:
   - Windows: shutil.copyfile 跨盘复制（os.replace 不能跨卷，WinError 17）
              → 覆盖旧文件（运行中的 exe 只能改名不能覆盖）→ 拉起新 exe
              → 旧进程延迟退出释放端口
   - macOS:   挂载 DMG → 整包换血 .app（旧包改名，失败回滚）→ open 重启

文件名约定: 产物带版本号（stories-in-wx-v5.0.5-windows-x64.exe），用户目录里
通常是按版本号一字排开的多个 exe。因此 Windows 的安装目标是「当前运行的
exe 换上新版本号」，而不是硬编码的 stories-in-wx.exe——后者在用户机器上
往往根本不存在。

源码运行（非 frozen）→ 跳过检查，提示用户 git pull。
"""
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from siwx import logger as log
from siwx import paths
from siwx import validate

GITHUB_REPO = "245678000000/stories-in-wx"
RAW_BASE = f"https://raw.gh.1s.fan/{GITHUB_REPO}/main"
GITHUB_RAW_BASE = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main"
VERSION_URLS = [f"{RAW_BASE}/version.json", f"{GITHUB_RAW_BASE}/version.json"]
TIMEOUT = 10
DOWNLOAD_TIMEOUT = 300

# 更新链信任模型（审计 S1/S5/P1-4）：
# - 权威源 = raw.githubusercontent.com / github.com。SHA256SUMS 与产物只从
#   权威源拉取：version.json 提供的下载/哈希 URL 必须落在下方白名单（且在
#   本仓库路径下），否则跳过该候选（GitHub Release 直链兜底不受影响）；
# - raw.gh.1s.fan（第三方 GitHub 反代）只用于 version.json 的版本号发现
#   （见 VERSION_URLS），绝不参与哈希/产物下载。反代被投毒时只能污染版本号
#   竞争（最坏导致权威源下载 404 的 DoS），无法伪造可执行的更新内容。
_ALLOWED_UPDATE_HOSTS = {
    "github.com", "raw.githubusercontent.com",
}

# 不放行 objects.githubusercontent.com（P2-5）：该域托管任意公开仓库 release
# 资产的签名 URL，攻击者下载自己恶意仓库的资产即可拿到合法 URL 塞进 manifest。
# github.com 的 release 直链会 302 到该域，urllib 自动跟随重定向，无需放行。

# 只认域名时 github.com/attacker/repo 一样放行——白名单形同虚设。产物与哈希
# URL 还必须落在本仓库路径下，即使 manifest 被篡改也无法把下载源指到别处。
_REPO_PATH_PREFIX = f"/{GITHUB_REPO}/releases/"

# version 字段会被拼进文件名 / 安装目标路径 / 正则替换模板，必须是严格语义
# 版本；否则 "9.9.9/../../.." 能逃出 tmp_dir/app_dir 并最终被 Popen 执行。
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+){0,2}$")


def valid_version(v) -> bool:
    """version 字段是否为安全可用的语义版本号。"""
    return isinstance(v, str) and bool(_VERSION_RE.fullmatch(v))


def _host_allowed(url: str) -> bool:
    """URL 的 host 是否在更新链白名单内。"""
    try:
        from urllib.parse import urlsplit
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in _ALLOWED_UPDATE_HOSTS


def _manifest_url_allowed(url: str) -> bool:
    """manifest 提供的产物/哈希 URL：https + 权威域名白名单 + 本仓库路径。

    - 强制 https（P2-4）：明文 http 的 URL 可被中间人整体替换；
    - 仅权威源放行（P1-4）：第三方反代 raw.gh.1s.fan 只用于版本号发现，
      出现在哈希/产物位置一律拒绝。"""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    if (u.scheme or "").lower() != "https":
        return False
    host = (u.hostname or "").lower()
    if host not in _ALLOWED_UPDATE_HOSTS:
        return False
    if host == "github.com":
        return u.path.startswith(_REPO_PATH_PREFIX)
    # raw.githubusercontent.com
    return u.path.startswith(f"/{GITHUB_REPO}/")


def current_version() -> str:
    """获取当前版本号；唯一源头是 siwx.__version__。"""
    from siwx import __version__
    return __version__


def is_frozen() -> bool:
    """是否 PyInstaller 打包产物。"""
    return getattr(sys, "frozen", False)


def system_platform() -> str:
    """返回 'windows' / 'macos' / 'other'。"""
    s = platform.system().lower()
    if s == "windows":
        return "windows"
    if s == "darwin":
        return "macos"
    return "other"


def fetch_remote_version() -> dict | None:
    """拉取远程 version.json，返回所有可用源中的最高版本。

    更新代理可能短时间缓存旧的 version.json，因此不能在第一个有效响应处
    直接返回。每个请求同时带上防缓存参数和请求头，并在可用结果中选择最高
    版本；这样代理仍为旧版时，也能采用 GitHub Raw 上已经发布的新版本。
    """
    import urllib.parse
    import urllib.request

    candidates = []
    cache_key = str(time.time_ns())
    for base_url in VERSION_URLS:
        try:
            parts = urllib.parse.urlsplit(base_url)
            query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            query.append(("_siwx_update", cache_key))
            url = urllib.parse.urlunsplit(parts._replace(
                query=urllib.parse.urlencode(query),
            ))
            req = urllib.request.Request(url, headers={
                "User-Agent": "stories-in-wx",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            })
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = json.loads(r.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("version"):
                    if not valid_version(data.get("version")):
                        log.warn("update", f"[check] {base_url} 的 version 字段格式非法，"
                                           f"已忽略该来源")
                        continue
                    if not _manifest_download_urls_ok(data):
                        log.warn("update", f"[check] {base_url} 的下载/哈希地址不在本仓库"
                                           f"路径下，已忽略该来源")
                        continue
                    candidates.append(data)
        except Exception as e:
            # 网络错误全部丢弃会让"无更新"与"检查失败"对前端不可区分
            log.detailed("update", f"[check] {base_url} 拉取失败: "
                                   f"{type(e).__name__}: {e}")
            continue

    if not candidates:
        return None
    return max(candidates, key=lambda item: _version_tuple(item.get("version", "")))


def _version_tuple(v: str) -> tuple:
    """宽松语义版本比较：v5.0.0 / 5.0.0-rc1 都能比较。"""
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))[:3]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _manifest_download_urls_ok(remote: dict) -> bool:
    """manifest 声明的产物/哈希地址是否全部落在权威源本仓库路径下。

    哈希与产物只信权威源（P1-4）：代理源（raw.gh.1s.fan）可能被投毒，且
    fetch_remote_version 取的是「版本号最大者」——但代理域名已不在
    _manifest_url_allowed 的白名单内，被投毒的 manifest 只能引用权威源 URL，
    最坏情况是伪造版本号导致权威源下载 404（DoS），无法让客户端执行
    攻击者内容。
    """
    urls = [remote.get("sha256") or ""] + list((remote.get("assets") or {}).values())
    return all(_manifest_url_allowed(u) for u in urls if u)


def has_update() -> tuple[bool, dict | None, str]:
    """检查是否有新版本。

    返回: (是否有更新, 远程 version.json, 当前版本)
    """
    cur = current_version()
    remote = fetch_remote_version()
    if not remote:
        return False, None, cur

    new = remote.get("version", "0.0.0")
    newer = _version_tuple(new) > _version_tuple(cur)
    return newer, remote, cur


_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_DETACHED_PROCESS = 0x00000008


def _no_window_kwargs() -> dict:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _popen_detached(cmd: list[str], *, cwd: str) -> subprocess.Popen:
    """拉起独立于父 Job Object 的外部更新进程（Windows 优先 breakaway，失败回退无黑窗）。"""
    if platform.system() == "Windows":
        breakaway_flags = _CREATE_BREAKAWAY_FROM_JOB | _DETACHED_PROCESS
        try:
            return subprocess.Popen(cmd, cwd=cwd, creationflags=breakaway_flags)
        except OSError:
            pass
    return subprocess.Popen(cmd, cwd=cwd, **_no_window_kwargs())


def _is_windows_setup_asset(name_or_url: str) -> bool:
    low = (name_or_url or "").lower()
    return low.endswith("-setup.exe") or low.endswith("_setup.exe") or low.endswith("/setup.exe")


def _is_windows_zip_asset(name_or_url: str) -> bool:
    return (name_or_url or "").lower().endswith(".zip")


def _detect_windows_install_mode(running: Path | None = None) -> str:
    """识别当前 Windows 运行形态：setup（Inno 安装版）/ onedir（便携目录版）/ onefile（旧单文件）。"""
    exe = (running or Path(sys.executable)).resolve()
    parent = exe.parent
    roots = [parent]
    if parent.name.lower() == "siwx-backend" and parent.parent != parent:
        roots.append(parent.parent)
    for root in roots:
        try:
            if any(root.glob("unins*.exe")):
                return "setup"
        except OSError:
            pass
    if parent.name.lower() == "siwx-backend" or (parent / "_internal").is_dir():
        return "onedir"
    return "onefile"


def _select_windows_asset_url(remote: dict, install_mode: str | None = None) -> str:
    """按当前安装形态与 version.json 提供的资产键，择优选取合法 Windows 下载地址。"""
    assets = remote.get("assets") or {}
    if not isinstance(assets, dict):
        return ""
    mode = install_mode or _detect_windows_install_mode()
    if mode == "setup":
        key_order = ("windows_setup", "windows", "windows_portable")
    elif mode == "onedir":
        key_order = ("windows_portable", "windows_setup", "windows")
    else:
        key_order = ("windows", "windows_setup", "windows_portable")
    for k in key_order:
        u = str(assets.get(k) or "").strip()
        if u and _manifest_url_allowed(u):
            return u
    return ""


def _asset_name(remote: dict, plat: str) -> str:
    """指定平台的产物文件名（与 _get_asset_sha、SHA256SUMS.txt、release.yml 保持一致）。"""
    ver = remote.get("version", "")
    if plat == "macos":
        primary = str((remote.get("assets") or {}).get("macos_dmg") or "").strip()
        if primary and _manifest_url_allowed(primary):
            nm = PurePosixPath(urlsplit(primary).path).name
            if nm:
                return nm
        return f"stories-in-wx-v{ver}-macos.dmg"
    primary = _select_windows_asset_url(remote)
    if primary:
        nm = PurePosixPath(urlsplit(primary).path).name
        if nm:
            return nm
    mode = _detect_windows_install_mode()
    if mode == "onedir":
        return f"StoriesInWX-v{ver}-windows-x64-portable.zip"
    return f"StoriesInWX-v{ver}-windows-x64-setup.exe"


def _asset_urls(remote: dict, plat: str) -> list:
    """候选下载地址：version.json 提供的在前（权威域名白名单校验），GitHub
    Release 直链兜底在后。"""
    ver = remote.get("version", "")
    urls = []
    if plat == "macos":
        primary = str((remote.get("assets") or {}).get("macos_dmg") or "").strip()
        if primary and _manifest_url_allowed(primary):
            urls.append(primary)
    else:
        primary = _select_windows_asset_url(remote)
        if primary:
            urls.append(primary)
    fallback = (f"https://github.com/{GITHUB_REPO}/releases/download/"
                f"v{ver}/{_asset_name(remote, plat)}")
    if fallback not in urls:
        urls.append(fallback)
    return urls


def _download_file(url: str, dest: Path, attempts: int = 2) -> bool:
    """下载文件到 dest，失败重试。

    白名单校验只作用于调用方传入的 manifest 声明 URL（必须是权威域）；
    urllib 会自动跟随重定向（github.com release 直链 302 到
    objects.githubusercontent.com），重定向落点不做二次白名单校验。"""
    import urllib.request
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "stories-in-wx"})
            with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as r, \
                    open(dest, "wb") as f:
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
            return True
        except Exception as e:
            log.warn("update", f"[download] 第 {i + 1}/{attempts} 次下载失败: "
                               f"{type(e).__name__}: {e}")
            if dest.exists():
                dest.unlink(missing_ok=True)
            if i + 1 < attempts:
                time.sleep(1)
    return False


def _download_asset(remote: dict, plat: str, dest: Path) -> bool:
    """按候选地址逐个尝试下载产物。"""
    for url in _asset_urls(remote, plat):
        if _download_file(url, dest):
            return True
    return False


def _verify_sha256(file_path: Path, expected_sha: str) -> bool:
    """校验文件 SHA-256。

    fail-closed（审计 S1）：expected_sha 为空返回 False 而不是 True——
    静默放行等于校验形同虚设；调用方必须在拿到期望哈希后才允许安装。"""
    if not expected_sha:
        return False
    try:
        import hashlib
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(1 << 16)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest().lower() == expected_sha.strip().lower()
    except Exception as e:
        # IO 错误（权限/磁盘/占用）≠ 文件损坏，勿让上层文案误导
        log.warn("update", f"[verify] 校验过程异常（IO 错误，非文件损坏）: "
                           f"{type(e).__name__}: {e}")
        return False


_SHA_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")


def _parse_sha256sums_for(text: str, asset_name: str) -> str:
    """从 SHA256SUMS.txt 文本按 `<hex>  *?<name>` 精确匹配目标文件名（区分大小写）。"""
    if not text or not asset_name:
        return ""
    for line in text.splitlines():
        m = _SHA_LINE_RE.match(line)
        if not m:
            continue
        digest, raw_name = m.group(1), m.group(2)
        fname = PurePosixPath(raw_name.replace("\\", "/")).name
        if fname == asset_name:
            return digest.lower()
    return ""


def _get_asset_sha(remote: dict, platform_key: str) -> str:
    """从远程 version.json 获取指定平台产物的 SHA-256。

    哈希 URL 同样受权威域名白名单约束（审计 S1/S5/P1-4）：哈希源不在
    白名单内时返回空串，由 run_update 拒绝安装，而不是静默跳过校验。"""
    sha_url = remote.get("sha256", "")
    asset_name = _asset_name(remote, platform_key)
    if not sha_url or not asset_name:
        return ""
    if not _manifest_url_allowed(sha_url):
        return ""
    try:
        import urllib.request
        req = urllib.request.Request(sha_url, headers={"User-Agent": "stories-in-wx"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", errors="replace")
        return _parse_sha256sums_for(body, asset_name)
    except Exception as e:
        # sha 拉取失败会让 run_update 拒绝安装（fail-closed），必须留痕
        log.warn("update", f"[sha] SHA-256 清单拉取失败: {type(e).__name__}: {e}")
    return ""


def run_update(remote: dict, progress=None) -> dict:
    """执行更新。返回 {"ok": bool, "message": str}。"""
    if not is_frozen():
        return {"ok": False, "message": "源码运行模式，请手动 git pull 更新"}

    plat = system_platform()
    if plat not in ("windows", "macos"):
        return {"ok": False, "message": f"不支持的平台: {plat}"}

    ver = remote.get("version", "")
    if not ver:
        return {"ok": False, "message": "远程版本信息缺少 version 字段"}
    # version 会被拼进文件名 / 安装目标路径 / re.sub 替换模板：非法格式既能让
    # dest/target 逃出 tmp_dir/app_dir（"../.." 穿越），也会让 re.sub 抛错。
    if not valid_version(ver):
        log.warn("update", f"[run] version 字段格式非法，拒绝安装: {ver!r}")
        return {"ok": False, "message": f"远程版本号格式非法，已拒绝安装: {ver}"}

    # 拒绝降级/重装（P2-12）：do_update 已按 has_update() 拦过一层，但
    # run_update 是安装入口，必须自己兜底——远程 manifest 可能是同版本或
    # 旧版本（代理缓存、镜像回退），装下去等于静默降级。
    cur = current_version()
    if _version_tuple(ver) <= _version_tuple(cur):
        log.warn("update", f"[run] 远程版本 v{ver} 不高于当前 v{cur}，拒绝安装")
        return {"ok": False, "message": "远程版本不高于当前版本，已拒绝安装"}

    log.info("update", f"[run] 开始更新: v{cur} → v{ver} "
                       f"平台={plat}")
    # 下载到系统临时目录；装到哪个盘由安装阶段决定（支持跨盘复制）
    tmp_dir = Path(tempfile.gettempdir()) / "siwx_update"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dest = tmp_dir / _asset_name(remote, plat)
    if not validate.within(dest, tmp_dir):
        return {"ok": False, "message": "产物落地路径越界，已拒绝安装"}

    if progress:
        progress(10, f"下载 v{ver}...")
    if not _download_asset(remote, plat, dest):
        return {"ok": False, "message": "下载失败，请检查网络"}
    log.info("update", f"[run] 下载完成: {dest.name} ({dest.stat().st_size} 字节)")

    # 校验（审计 S1：哈希缺失时拒绝安装，不再静默跳过校验继续安装）
    if progress:
        progress(50, "校验 SHA-256...")
    expected_sha = _get_asset_sha(remote, plat)
    if not expected_sha:
        dest.unlink(missing_ok=True)
        return {"ok": False,
                "message": "无法获取官方 SHA-256 校验值，已拒绝安装（防更新链投毒）"}
    if not _verify_sha256(dest, expected_sha):
        dest.unlink(missing_ok=True)
        return {"ok": False, "message": "SHA-256 校验失败，文件可能损坏"}
    log.info("update", f"[run] SHA-256 校验通过，进入安装: {plat}")

    # 安装
    if progress:
        progress(80, "安装新版本...")
    if plat == "windows":
        return _replace_windows_exe(dest, ver, expected_sha)
    return _replace_macos_app(dest, ver)


# ── Windows 安装 ───────────────────────────────────────────────

def _target_exe_name(running_name: str, cur_ver: str, new_ver: str) -> str:
    """计算更新后的文件名。

    产物通常带版本号（stories-in-wx-v5.0.4-windows-x64.exe），用户也习惯
    直接运行它——更新目标应是同格式换上新版本号；文件名里没有当前版本号
    （如 stories-in-wx.exe）则沿用原名，就地替换。
    """
    if cur_ver and new_ver:
        new_name = re.sub(rf"v{re.escape(cur_ver)}(?![\d.])", f"v{new_ver}",
                          running_name, count=1)
        if new_name != running_name:
            return new_name
    return running_name


def _install_copy(src: Path, dst: Path, expected_sha: str = "") -> None:
    """把新产物复制到 dst。统一走 copyfile：os.replace 不能跨盘（WinError 17）。

    复制后复核完整性（优先 SHA-256，否则比对大小），失败删除残留并抛出。
    """
    shutil.copyfile(src, dst)
    try:
        if expected_sha:
            if not _verify_sha256(dst, expected_sha):
                raise RuntimeError("复制后 SHA-256 校验失败")
        elif src.stat().st_size != dst.stat().st_size:
            raise RuntimeError("复制后文件大小不一致")
    except Exception:
        dst.unlink(missing_ok=True)
        raise


def _run_windows_setup_installer(setup_exe: Path, ver: str) -> dict:
    """以 Inno Setup 静默参数执行安装包更新并退出当前旧进程释放文件锁。"""
    cmd = [
        str(setup_exe),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
    ]
    try:
        _popen_detached(cmd, cwd=str(setup_exe.parent))
    except Exception as e:
        log.warn("update", f"[install] 启动安装包失败: {type(e).__name__}: {e}")
        return {"ok": False, "message": f"启动安装程序失败: {e}"}
    _schedule_exit()
    return {"ok": True, "message": f"正在静默安装 v{ver}，完成后将自动重启"}


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """安全解压 ZIP 到目标目录，严格拦截路径穿越（ZipSlip）。"""
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.startswith(("/", "\\")):
                raise RuntimeError(f"压缩包内存在非法路径: {name}")
            target = (dest_root / name).resolve()
            if not validate.within(target, dest_root):
                raise RuntimeError(f"压缩包路径越界，已拒绝解压: {name}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)


def _install_windows_portable_zip(zip_path: Path, ver: str) -> dict:
    """安装 Windows 便携目录版 ZIP：安全解压并拉起独立更新脚本关闭同目录旧壳/等后端退出后换血重启。"""
    running = Path(sys.executable).resolve()
    install_root = (
        running.parent.parent
        if running.parent.name.lower() == "siwx-backend" and running.parent.parent != running.parent
        else running.parent
    )
    stage_parent = Path(tempfile.mkdtemp(prefix=f"siwx_zip_v{ver}_"))
    try:
        _safe_extract_zip(zip_path, stage_parent)
        entries = [p for p in stage_parent.iterdir() if not p.name.startswith(".")]
        src_root = entries[0] if (len(entries) == 1 and entries[0].is_dir()) else stage_parent
    except Exception as e:
        shutil.rmtree(stage_parent, ignore_errors=True)
        log.warn("update", f"[install] 便携包解压失败: {type(e).__name__}: {e}")
        return {"ok": False, "message": f"更新包解压失败: {e}"}

    # 优先重启原生壳 StoriesInWX.exe，否则回退启动后端 exe（带 --wait-pid）
    if (src_root / "StoriesInWX.exe").is_file():
        launch_exe = install_root / "StoriesInWX.exe"
        launch_args = ""
    elif (src_root / "siwx-backend" / "siwx-backend.exe").is_file():
        launch_exe = install_root / "siwx-backend" / "siwx-backend.exe"
        launch_args = f"--wait-pid {os.getpid()} serve"
    else:
        launch_exe = install_root / running.name
        launch_args = f"--wait-pid {os.getpid()} serve"

    pid = os.getpid()
    esc = lambda p: str(p).replace("'", "''")
    root_esc = esc(install_root)
    ps_script = (
        f"$pidToWait = {pid}; "
        f"$installRoot = '{root_esc}'; "
        "$shellExe = [System.IO.Path]::GetFullPath((Join-Path $installRoot 'StoriesInWX.exe')); "
        "for ($i = 0; $i -lt 60; $i++) { "
        "  if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) { break } "
        "  Start-Sleep -Milliseconds 250 "
        "}; "
        "$shells = @(Get-Process -Name 'StoriesInWX' -ErrorAction SilentlyContinue | Where-Object { "
        "  try { $_.Path -and ([System.IO.Path]::GetFullPath($_.Path).Equals($shellExe, [System.StringComparison]::OrdinalIgnoreCase)) } catch { $false } "
        "}); "
        "foreach ($p in $shells) { try { $null = $p.CloseMainWindow() } catch {} }; "
        "for ($j = 0; $j -lt 24; $j++) { "
        "  $alive = @($shells | Where-Object { -not $_.HasExited }); "
        "  if ($alive.Count -eq 0) { break } "
        "  Start-Sleep -Milliseconds 250 "
        "}; "
        "foreach ($p in $shells) { if (-not $p.HasExited) { try { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } catch {} } }; "
        "Start-Sleep -Milliseconds 200; "
        f"Copy-Item -Path '{esc(src_root)}\\*' "
        f"-Destination '{root_esc}' -Recurse -Force; "
        f"Remove-Item -Path '{esc(stage_parent)}' -Recurse -Force -ErrorAction SilentlyContinue; "
        f"Start-Process -FilePath '{esc(launch_exe)}'"
        + (f" -ArgumentList '{launch_args}'" if launch_args else "")
    )
    try:
        _popen_detached(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            cwd=str(install_root),
        )
    except Exception as e:
        shutil.rmtree(stage_parent, ignore_errors=True)
        log.warn("update", f"[install] 拉起便携版替换脚本失败: {type(e).__name__}: {e}")
        return {"ok": False, "message": f"启动目录更新脚本失败: {e}"}
    _schedule_exit()
    return {"ok": True, "message": f"已准备更新到 v{ver}，新版即将自动替换并重启"}


def _replace_windows_exe(new_exe: Path, ver: str, expected_sha: str = "") -> dict:
    """安装 Windows 更新：兼容 Inno Setup 安装包、onedir 便携 ZIP 与单文件 exe。

    不做 taskkill——通配符 stories-in-wx* 会匹配到当前进程自己，更新线程
    会连同旧进程一起被杀，用户连错误提示都收不到。运行中的 exe 在 Windows
    上允许改名（不允许覆盖/删除），「改名旧文件 → 落新文件」即可平滑换血；
    拉起新版时传入 `--wait-pid <old_pid>` 防止新进程秒启撞上单实例锁。
    """
    if _is_windows_setup_asset(new_exe.name):
        return _run_windows_setup_installer(new_exe, ver)
    if _is_windows_zip_asset(new_exe.name):
        return _install_windows_portable_zip(new_exe, ver)

    app_dir = paths.app_root()
    running = Path(sys.executable).resolve()
    cur = current_version()
    target = app_dir / _target_exe_name(running.name, cur, ver)
    # 落点断言：target 只能是 app_dir 下的文件名，绝不允许穿越到别处再 Popen
    if not validate.within(target, app_dir):
        log.warn("update", f"[install] 安装目标越界，已拒绝: {target}")
        return {"ok": False, "message": "安装目标路径越界，已拒绝安装"}
    try:
        if target.resolve() != running:
            # 带版本号命名：新文件是新名字，完全不碰正在运行的旧 exe
            if target.exists():
                target.unlink()
            _install_copy(new_exe, target, expected_sha)
        else:
            # 就地替换：先改名运行中的 exe（同盘原子操作），失败可改回
            backup = app_dir / (running.stem + ".backup" + running.suffix)
            backup.unlink(missing_ok=True)
            os.rename(running, backup)
            try:
                _install_copy(new_exe, target, expected_sha)
            except Exception:
                os.rename(backup, running)
                raise
    except Exception as e:
        log.warn("update", f"[install] 替换失败: {type(e).__name__}: {e}")
        return {"ok": False, "message": f"替换失败: {e}"}

    try:
        # 传入当前进程 PID，让新版启动后先等待旧进程完全退出，杜绝单实例探测竞态双双退出
        subprocess.Popen(
            [str(target), "--wait-pid", str(os.getpid()), "serve"],
            cwd=str(app_dir),
            **_no_window_kwargs(),
        )
    except Exception as e:
        # 新文件已就位，但拉起失败：不退出旧进程，让用户手动启动
        log.warn("update", f"[install] 新版拉起失败，需手动启动: {e}")
        return {"ok": True, "message": f"已更新到 v{ver}，请手动启动新版程序"}
    _schedule_exit()
    return {"ok": True, "message": f"已更新到 v{ver}，新版即将自动启动"}


# ── macOS 安装 ─────────────────────────────────────────────────

def _find_app_bundle(binary: Path) -> Path | None:
    """从可执行文件路径向上找所属的 .app bundle（不在 bundle 内则 None）。"""
    for p in binary.parents:
        if p.suffix == ".app":
            return p
    return None


def _mount_dmg(dmg: Path) -> Path | None:
    """挂载 DMG，返回挂载点。优先固定挂载点（免去解析 /Volumes 输出）。"""
    mp = Path(tempfile.mkdtemp(prefix="siwx_mount_"))
    r = subprocess.run(
        ["hdiutil", "attach", str(dmg), "-readonly", "-nobrowse",
         "-mountpoint", str(mp)],
        capture_output=True, timeout=120)
    if r.returncode == 0 and mp.is_dir():
        return mp
    # 兜底：默认挂载，从输出解析挂载点
    r = subprocess.run(
        ["hdiutil", "attach", str(dmg), "-readonly", "-nobrowse"],
        capture_output=True, timeout=120)
    m = re.search(r"(/Volumes/.+)", r.stdout.decode("utf-8", "replace"))
    if m:
        p = Path(m.group(1).strip())
        if p.is_dir():
            return p
    return None


def _detach_dmg(mount: Path) -> None:
    try:
        subprocess.run(["hdiutil", "detach", str(mount)],
                       capture_output=True, timeout=30)
    except Exception:
        pass
    # 固定挂载点是我们建的临时目录，卸载后顺手清掉
    if str(mount).startswith(tempfile.gettempdir()):
        shutil.rmtree(mount, ignore_errors=True)


def _swap_app_bundle(src_app: Path, bundle: Path) -> None:
    """整包换血：旧包改名（原子）→ 拷入新包 → 成功删旧包，失败改回去。

    删除正在运行的应用 bundle 是允许的（POSIX unlink），运行中的进程
    不受影响；改名同理。拷新包到 <bundle>.new 再原子改名，避免拷贝
    中途失败留下半个包。
    """
    parent = bundle.parent
    tmp_new = parent / (bundle.stem + ".updating.app")
    old = parent / (bundle.name + ".old")
    for p in (tmp_new, old):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    shutil.copytree(src_app, tmp_new, symlinks=True)
    os.rename(bundle, old)
    try:
        os.rename(tmp_new, bundle)
    except Exception:
        os.rename(old, bundle)
        shutil.rmtree(tmp_new, ignore_errors=True)
        raise
    shutil.rmtree(old, ignore_errors=True)


def _replace_macos_app(dmg: Path, ver: str) -> dict:
    """安装 macOS 更新：挂载 DMG，替换 .app bundle（或裸二进制），重启。"""
    running = Path(sys.executable).resolve()
    bundle = _find_app_bundle(running)

    mount = _mount_dmg(dmg)
    if not mount:
        return {"ok": False, "message": "挂载更新镜像失败"}
    try:
        src_apps = sorted(mount.glob("*.app"))
        if not src_apps:
            return {"ok": False, "message": "更新镜像内未找到 .app"}
        src_app = src_apps[0]
        try:
            if bundle is not None:
                _swap_app_bundle(src_app, bundle)
                launch_cmd = ["open", "-n", str(bundle), "--args", "serve"]
            else:
                # 非 .app 布局（裸二进制）：替换二进制本身
                src_bin = next((src_app / "Contents" / "MacOS").glob("*"), None)
                if src_bin is None:
                    return {"ok": False, "message": "更新镜像内未找到可执行文件"}
                tmp_bin = running.with_name(running.name + ".new")
                shutil.copyfile(src_bin, tmp_bin)
                tmp_bin.chmod(0o755)
                os.rename(tmp_bin, running)
                launch_cmd = [str(running), "serve"]
        except Exception as e:
            log.warn("update", f"[install] macOS 替换失败: {type(e).__name__}: {e}")
            return {"ok": False, "message": f"替换失败: {e}"}

        try:
            subprocess.Popen(launch_cmd)
        except Exception as e:
            log.warn("update", f"[install] 新版拉起失败，需手动启动: {e}")
            return {"ok": True, "message": f"已更新到 v{ver}，请手动启动新版程序"}
        _schedule_exit()
        return {"ok": True, "message": f"已更新到 v{ver}，新版即将自动启动"}
    finally:
        _detach_dmg(mount)


# ── 重启衔接 ───────────────────────────────────────────────────

def _schedule_exit(delay: float = 2.0) -> None:
    """延迟退出旧进程。

    留 2 秒让 /api/update/do 的响应先返回给前端，再硬退出释放端口；
    新进程侧由 server 的「等端口释放」逻辑兜底（见 server.run_server）。
    """
    threading.Timer(delay, os._exit, args=(0,)).start()


# ── 后台定时静默检查与持久化状态 ─────────────────────────────

_UPDATE_LOCK = threading.Lock()
_UPDATE_WAKE = threading.Event()
_SCHEDULER_STARTED = False
_CHECKING = False
_DEFAULT_AUTO_CONFIG = {
    "auto_check": True,
    "interval_hours": 6,        # 0=每次启动检查；1~168=按小时间隔静默复查
    "ignored_version": "",
    "last_checked_at": 0,
    "last_ok": None,
    "last_error": "",
    "remote": None,
}


def release_url_for(version: str = "") -> str:
    """返回指定版本（或最新 Release）的 GitHub 发布页地址。"""
    v = (version or "").strip().lstrip("v")
    if v and valid_version(v):
        return f"https://github.com/{GITHUB_REPO}/releases/tag/v{v}"
    return f"https://github.com/{GITHUB_REPO}/releases/latest"


def _update_cfg_path() -> Path:
    return paths.data_dir() / "auto_update.json"


def _normalize_interval_hours(val) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 6
    if n <= 0:
        return 0
    return max(1, min(n, 168))


def load_update_config() -> dict:
    """读取自动更新偏好与最近一次检查缓存。"""
    cfg = dict(_DEFAULT_AUTO_CONFIG)
    p = _update_cfg_path()
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if "auto_check" in raw:
                    cfg["auto_check"] = bool(raw["auto_check"])
                if "interval_hours" in raw:
                    cfg["interval_hours"] = _normalize_interval_hours(raw["interval_hours"])
                if isinstance(raw.get("ignored_version"), str):
                    iv = raw["ignored_version"].strip().lstrip("v")
                    cfg["ignored_version"] = iv if valid_version(iv) else ""
                if isinstance(raw.get("last_checked_at"), (int, float)):
                    cfg["last_checked_at"] = max(0, int(raw["last_checked_at"]))
                if raw.get("last_ok") in (True, False, None):
                    cfg["last_ok"] = raw["last_ok"]
                if isinstance(raw.get("last_error"), str):
                    cfg["last_error"] = raw["last_error"][:300]
                rem = raw.get("remote")
                if (
                    isinstance(rem, dict)
                    and valid_version(rem.get("version"))
                    and _manifest_download_urls_ok(rem)
                ):
                    cfg["remote"] = rem
    except Exception as e:
        log.warn("update", f"读取 auto_update.json 失败，使用默认设置: {e}")
    return cfg


def _write_update_config(cfg: dict) -> None:
    p = _update_cfg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _build_status_payload(
    cfg: dict,
    *,
    cur_override: str | None = None,
    has_override: bool | None = None,
    remote_override: dict | None = None,
) -> dict:
    cur = cur_override if cur_override is not None else current_version()
    remote = remote_override if remote_override is not None else cfg.get("remote")
    if has_override is not None:
        has = bool(has_override)
    else:
        has = False
        if isinstance(remote, dict) and valid_version(remote.get("version")):
            has = _version_tuple(remote["version"]) > _version_tuple(cur)
    remote_ver = (remote.get("version") or "") if isinstance(remote, dict) else ""
    ignored = cfg.get("ignored_version") or ""
    is_ignored = bool(has and remote_ver and ignored == remote_ver)
    frozen = is_frozen()
    return {
        "has_update": has,
        "should_notify": bool(has and not is_ignored),
        "is_ignored": is_ignored,
        "current": cur,
        "remote": remote if isinstance(remote, dict) else None,
        "frozen": frozen,
        "platform": system_platform(),
        "update_available": bool(has and frozen),
        "repo": GITHUB_REPO,
        "release_url": release_url_for(remote_ver if has else cur),
        "auto_check": bool(cfg.get("auto_check", True)),
        "interval_hours": _normalize_interval_hours(cfg.get("interval_hours", 6)),
        "ignored_version": ignored,
        "last_checked_at": int(cfg.get("last_checked_at") or 0),
        "last_ok": cfg.get("last_ok"),
        "last_error": cfg.get("last_error") or "",
        "checking": bool(_CHECKING),
    }


def get_cached_status() -> dict:
    """无网络延迟读取当前自动更新配置与最近一次检查结果。"""
    with _UPDATE_LOCK:
        cfg = load_update_config()
        return _build_status_payload(cfg)


def save_update_config(patch: dict) -> dict:
    """更新自动检查开关、检查周期或忽略版本号，并返回最新状态快照。"""
    with _UPDATE_LOCK:
        cfg = load_update_config()
        if "auto_check" in (patch or {}):
            cfg["auto_check"] = bool(patch["auto_check"])
        if "interval_hours" in (patch or {}):
            cfg["interval_hours"] = _normalize_interval_hours(patch["interval_hours"])
        if "ignored_version" in (patch or {}):
            raw_iv = str(patch.get("ignored_version") or "").strip().lstrip("v")
            cfg["ignored_version"] = raw_iv if valid_version(raw_iv) else ""
        _write_update_config(cfg)
        payload = _build_status_payload(cfg)
    _UPDATE_WAKE.set()
    return payload


def check_now(source: str = "manual", checker=None) -> dict:
    """执行一次远程版本检查并刷新本地缓存与时间戳。"""
    global _CHECKING
    with _UPDATE_LOCK:
        if _CHECKING:
            return _build_status_payload(load_update_config())
        _CHECKING = True

    try:
        fn = checker or has_update
        has, remote, cur = fn()
        now = int(time.time())
        with _UPDATE_LOCK:
            cfg = load_update_config()
            cfg["last_checked_at"] = now
            if remote is not None:
                has_urls = isinstance(remote, dict) and bool(remote.get("assets") or remote.get("sha256"))
                if has_urls and valid_version(remote.get("version")) and _manifest_download_urls_ok(remote):
                    cfg["remote"] = remote
                cfg["last_ok"] = True
                cfg["last_error"] = ""
            else:
                cfg["last_ok"] = False
                cfg["last_error"] = "无法连接到更新源，请检查网络后重试"
            _write_update_config(cfg)
            _CHECKING = False
            payload = _build_status_payload(
                cfg,
                cur_override=cur,
                has_override=has,
                remote_override=remote,
            )

        if has and remote:
            log.info(
                "update",
                f"[{source}] 发现新版本 v{remote.get('version')}（当前 v{cur}）",
            )
        elif remote:
            log.detailed("update", f"[{source}] 版本检查完成：当前已是最新 v{cur}")
        else:
            log.detailed("update", f"[{source}] 版本检查未获取到远程清单")
        return payload
    finally:
        with _UPDATE_LOCK:
            _CHECKING = False


def start_update_scheduler(initial_delay: float = 6.0) -> None:
    """启动后台自动检查更新守护线程（幂等）。

    启动延迟数秒后按偏好做一次静默检查，此后按 interval_hours 定时复查，
    全程不阻塞主启动流程；发现新版本后由前端全局壳层轻提醒。
    """
    global _SCHEDULER_STARTED
    with _UPDATE_LOCK:
        if _SCHEDULER_STARTED:
            return
        _SCHEDULER_STARTED = True

    def _loop():
        # 启动后先静待应用完全就绪再做首次检查
        _UPDATE_WAKE.wait(max(0.5, float(initial_delay)))
        _UPDATE_WAKE.clear()
        startup_done = False

        while True:
            try:
                cfg = load_update_config()
                if cfg.get("auto_check", True):
                    hours = _normalize_interval_hours(cfg.get("interval_hours", 6))
                    last_ts = int(cfg.get("last_checked_at") or 0)
                    now = int(time.time())
                    due = (
                        (not startup_done and hours == 0)
                        or last_ts == 0
                        or (hours > 0 and (now - last_ts) >= hours * 3600)
                    )
                    if due:
                        check_now(source="auto" if startup_done else "startup")
                startup_done = True
            except Exception as e:
                log.detailed("update", f"后台自动检查更新异常: {type(e).__name__}: {e}")
            # 每 15 分钟唤醒核对一次周期，或收到配置变更立即唤醒
            _UPDATE_WAKE.wait(900)
            _UPDATE_WAKE.clear()

    threading.Thread(target=_loop, name="siwx-auto-update", daemon=True).start()


def check_in_background(callback):
    """后台线程检查更新。callback(has_update, remote, current)。"""

    def _check():
        has, remote, cur = has_update()
        callback(has, remote, cur)

    t = threading.Thread(target=_check, daemon=True)
    t.start()
