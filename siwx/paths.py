"""统一的应用路径 —— 与 cwd 完全解耦，防弹版。

解析优先级（从高到低）：
1. 环境变量 SIWX_ROOT（显式覆盖，最高优先级）
2. PyInstaller 打包：exe 所在目录（sys.frozen + sys.executable）
3. 源码运行：入口脚本所在目录（sys.argv[0]，即 run.py 的位置）
4. 兜底：从 __file__ 推导（siwx/ 的上一级）

绝不使用 Path.cwd() / os.getcwd() —— 用户的启动目录不可控，
从 System32 或任何地方启动都不能导致产物写到错误位置。
"""
import os
import sys
import tempfile
from pathlib import Path

from siwx import logger as _log

_PATH_CACHE = {}


def _is_windows() -> bool:
    """统一 Windows 平台判定（兼容测试中 mock os.name 或 sys.platform）。"""
    return os.name == "nt" or sys.platform == "win32"


def _probe_dir_writable(target: Path) -> bool:
    """通过真实创建并删除临时文件检验目录可写性（替代 Windows 下失效的 os.access）。"""
    probe_path = None
    try:
        target.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".siwx_probe_", dir=str(target))
        probe_path = Path(name)
        try:
            os.write(fd, b"")
        finally:
            os.close(fd)
        probe_path.unlink(missing_ok=True)
        return True
    except OSError:
        if probe_path is not None:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def app_root() -> Path:
    # 1. 显式环境变量覆盖
    env_root = os.environ.get("SIWX_ROOT", "")
    if env_root:
        p = Path(env_root)
        if p.is_dir():
            return p
        # 用户显式指定的根目录无效却被静默忽略——排"产物去哪了"的第一现场。
        # 路径过脱敏（日志页/导出时展示层处理）
        _log.warn("paths", _log.desensitize_msg(
            f"SIWX_ROOT 指向的目录不存在，已忽略: {env_root}"))

    # 2. PyInstaller 打包
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if _is_windows():
            # Windows 打包态（兼容 onedir 下 <root>\siwx-backend\siwx-backend.exe 与单目录形态）：
            # 优先检查外壳根目录（若 exe 位于 siwx-backend 子目录）与 exe 所在目录是否存在
            # 便携标记 .portable 或历史 output/ 且真实可写；否则默认落到 %LOCALAPPDATA%\stories-in-wx，
            # 避免污染桌面/下载或写入只读 Program Files。
            portable_candidates = (
                [exe_dir.parent, exe_dir]
                if exe_dir.name.lower() == "siwx-backend"
                else [exe_dir]
            )
            for cand in portable_candidates:
                has_portable_or_legacy = (
                    (cand / ".portable").exists()
                    or (cand / "output").is_dir()
                )
                if has_portable_or_legacy and _probe_dir_writable(cand):
                    return cand
            target = data_dir()
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            return target
        return exe_dir

    # 3. 源码运行：入口脚本（run.py）所在目录
    #    比 __file__ 更可靠：即使用户从别的目录 import siwx，
    #    入口脚本的位置才是"项目根"的语义。
    try:
        main_mod = sys.modules.get("__main__")
        if main_mod and getattr(main_mod, "__file__", None):
            entry = Path(main_mod.__file__).resolve()
            # entry = .../run.py → 项目根 = run.py 所在目录
            if entry.name == "run.py" or (entry.parent / "siwx").is_dir():
                return entry.parent
    except (AttributeError, OSError, ValueError):
        pass

    # 4. 兜底：从 __file__ 推导（siwx/paths.py → 上一级 = 项目根）
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """跨平台应用数据目录 —— 持久化配置 / 密钥库 / 缓存的规范位置。

    与 app_root()（程序安装位置）刻意分离：macOS 的 .app bundle、
    Program Files 等安装位置可能只读或随升级被整体替换，用户数据
    必须落在系统数据目录，绝不能依赖启动时的工作目录。

    解析优先级（最高在前）：
    1. 环境变量 SIWX_DATA_DIR（显式覆盖，与 SIWX_ROOT 同风格；目录不存在
       也可用，调用方自行 mkdir —— 用于测试隔离与用户显式指定数据位置）
    2. 平台默认：Windows %LOCALAPPDATA%/stories-in-wx；macOS
       ~/Library/Application Support/stories-in-wx；Linux
       $XDG_DATA_HOME/stories-in-wx（默认 ~/.local/share/stories-in-wx）
    """
    env_data = os.environ.get("SIWX_DATA_DIR", "")
    if env_data:
        # 原样返回：可以是尚未创建的目录（调用方负责 mkdir），
        # 也不做 resolve，避免吞掉用户显式写下的相对/符号链接路径。
        return Path(env_data)
    if _is_windows():
        base = (os.environ.get("LOCALAPPDATA")
                or os.environ.get("USERPROFILE")
                or tempfile.gettempdir())
        if base == tempfile.gettempdir() and not (
                os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE")):
            # 极端环境兜底到 TEMP：重启即失，至少留个痕迹
            _log.detailed("paths", "LOCALAPPDATA/USERPROFILE 均不可用，"
                                   "数据目录兜底到系统 TEMP（重启即失）")
        return Path(base) / "stories-in-wx"
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "stories-in-wx"
    xdg = os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(xdg) / "stories-in-wx"


def _writable_fallback(subdir: str, primary: Path) -> Path:
    """主路径不可创建/不可写时，回退到系统可写数据目录。

    这个函数在 Web API 热路径里会频繁调用。同一进程内路径可用性不会频繁变化，
    首次探测后缓存结果即可。Windows 下 os.access 会忽略 NTFS ACL 导致假阳性，
    因此必须使用真实临时文件试写验证。
    """
    key = (subdir, str(primary))
    cached = _PATH_CACHE.get(key)
    if cached is not None:
        return cached

    if not _is_windows():
        try:
            if primary.is_dir() and os.access(primary, os.W_OK):
                _PATH_CACHE[key] = primary
                return primary
        except OSError:
            pass

    if _probe_dir_writable(primary):
        _PATH_CACHE[key] = primary
        return primary

    candidates = [
        data_dir() / subdir,
        Path(os.environ.get("USERPROFILE") or str(Path.home())) / "stories-in-wx" / subdir,
        Path(tempfile.gettempdir()) / "stories-in-wx" / subdir,
    ]
    seen = {str(primary)}
    fallback = candidates[0]
    for cand in candidates:
        c_str = str(cand)
        if c_str in seen:
            continue
        seen.add(c_str)
        if _probe_dir_writable(cand):
            fallback = cand
            break

    # 主路径不可写、产物位置悄然改变——"找不到导出的文件"的根因。
    # 有 _PATH_CACHE，每进程只触发一次，不会刷屏。
    _log.warn("paths", f"{subdir} 主路径不可写，回退: {fallback}")
    try:
        fallback.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _PATH_CACHE[key] = fallback
    return fallback


def out_root() -> Path:
    return _writable_fallback("output", app_root() / "output")


def exports_root() -> Path:
    return _writable_fallback("exports", app_root() / "exports")


def templates_root() -> Path:
    """用户自定义 HTML 导出模板根目录（<SIWX_ROOT>/templates/）。

    跟 exports_root 同思路：跟随 SIWX_ROOT/程序根，用户放这里同名目录
    即覆盖内置模板；内置包在 siwx/templates/，由 html_template 解析。"""
    return _writable_fallback("templates", app_root() / "templates")
