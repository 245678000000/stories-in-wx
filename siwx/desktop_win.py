"""Windows 无黑框原生独立桌面窗口引擎（纯标准库，零额外依赖）。

职责：
1. 配合 PyInstaller `console=False`（Windows GUI 子系统），双击 exe 时 0 黑窗弹出；
2. 命令行显式传参运行（如 `--help` / `auto` / `mcp` / `doctor`）时，自动通过 Win32
   `AttachConsole` 桥接父终端或保留管道流，确保 CLI 与 CI 冒烟 100% 正常工作；
3. 自动寻找可用回环端口（优先 18799，保留主题/账号/免责声明持久化），通过轻量
   `/api/health` 探测本机已有实例直接复用唤醒，绝不触发全盘扫描；
4. 作为源码运行与无 WebView2 Runtime 时的兜底桌面通道：通过 PerMonitorV2 DPI 感知
   + `SPI_GETWORKAREA` + `GetDpiForMonitor` 将工作区换算为 DIP 逻辑像素计算精准居中
   与窗口状态记忆，并使用连续宽限确认守护专属 profile 浏览器进程，绝不误杀后端。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Callable

from siwx import logger as log, paths as _paths

PREFERRED_DESKTOP_PORT = 18799
PORT_SCAN_LIMIT = 30
DEFAULT_WIDTH = 1320
DEFAULT_HEIGHT = 840
MIN_WIDTH_DIP = 920
MIN_HEIGHT_DIP = 620
WORKAREA_CLAMP_RATIO = 0.92
HEALTH_PROBE_TIMEOUT = 1.5
GUARD_GRACE_CHECKS = 3
GUARD_POLL_INTERVAL = 1.5


# ── 1. Windows GUI 子系统标准流安全桥接 ───────────────────────────────

def _is_valid_stdio(stream: Any) -> bool:
    if stream is None:
        return False
    try:
        return stream.fileno() >= 0
    except Exception:
        return False


def setup_windows_gui_stdio(argv: list[str] | None = None) -> None:
    """在 Windows `console=False` 打包态下安全初始化 stdout/stderr。

    规则：
    - 裸双击（无命令行参数）：绝不调用 AttachConsole / AllocConsole，0 黑窗；
      若 stdout/stderr 为 None，静默重定向到 os.devnull 防止 print / rich 崩溃。
    - 带参数从终端启动（如 `--help` / `doctor` / `auto` / `mcp`）：
      若未通过管道重定向且 stdout 为 None，则静默附着到父控制台，使 CLI 输出
      照常可见；若已通过管道重定向（如 CI 或 MCP 客户端），保持原有管道句柄不动。
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return

    args = list(sys.argv[1:] if argv is None else argv)
    has_cli_args = len(args) > 0
    need_attach = has_cli_args and (not _is_valid_stdio(sys.stdout) or not _is_valid_stdio(sys.stderr))

    if need_attach:
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            # ATTACH_PARENT_PROCESS = -1：仅附着到已有的父终端，绝不弹窗创建新黑框
            if kernel32.AttachConsole(-1):
                if not _is_valid_stdio(sys.stdout):
                    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
                if not _is_valid_stdio(sys.stderr):
                    sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
                if not _is_valid_stdio(sys.stdin):
                    try:
                        sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
                    except OSError:
                        pass
        except Exception:
            pass

    # 双击无终端或无父控制台时，用 devnull 兜底，保证任何日志/print 永不抛 AttributeError
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")


def show_error_dialog(title: str, message: str) -> None:
    """无黑框模式下启动故障提示（Windows 原生 MessageBoxW，非 Windows 仅写日志）。"""
    log.error("desktop", f"{title}: {message}")
    if sys.platform != "win32":
        return
    try:
        import ctypes
        _enable_per_monitor_dpi_awareness()
        # MB_OK (0x0) | MB_ICONERROR (0x10) | MB_SETFOREGROUND (0x10000)
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x00010010)
    except Exception:
        pass


# ── 2. 桌面窗口模式触发判定 ──────────────────────────────────────────

def should_use_desktop_mode(
    *,
    force_desktop: bool = False,
    force_browser: bool = False,
    no_open: bool = False,
    trust_lan: bool = False,
    host: str = "127.0.0.1",
    platform_name: str | None = None,
    frozen: bool | None = None,
) -> bool:
    """判定本次 serve 是否以无黑框独立桌面窗口模式运行。"""
    if force_browser or no_open or trust_lan:
        return False
    clean_host = (host or "127.0.0.1").strip().lower()
    if clean_host not in ("127.0.0.1", "localhost", "::1", ""):
        return False
    if force_desktop:
        return True
    plat = platform_name if platform_name is not None else sys.platform
    is_frz = frozen if frozen is not None else bool(getattr(sys, "frozen", False))
    return plat == "win32" and is_frz


# ── 3. 端口探测与轻量 /api/health 单实例检测 ─────────────────────────

def _build_no_proxy_opener() -> urllib.request.OpenerDirector:
    """构造禁用系统代理的 opener，避免本地代理软件劫持 127.0.0.1 回环探活。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_siwx_running_on(host: str, port: int, timeout: float = HEALTH_PROBE_TIMEOUT) -> bool:
    """通过零锁、零磁盘扫描的 `/api/health` 探测目标回环端口上是否运行着自家服务。"""
    url = f"http://{host}:{port}/api/health"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "StoriesInWX-Desktop/2.0"})
        opener = _build_no_proxy_opener()
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", None) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("ok") is True
    except Exception:
        return False


def is_port_free(host: str, port: int) -> bool:
    """检查本地回环端口是否空闲可绑定。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def choose_desktop_port(
    host: str = "127.0.0.1",
    preferred: int = PREFERRED_DESKTOP_PORT,
    scan_limit: int = PORT_SCAN_LIMIT,
) -> tuple[int, bool]:
    """选择独立桌面窗口使用的端口，返回 (port, reuse_existing)。

    - 若 preferred 上已有自家服务在线，返回 (preferred, True) 直接复用单实例；
    - 否则从 preferred 起顺延寻找第一个空闲端口返回 (port, False)。
    """
    base = int(preferred or PREFERRED_DESKTOP_PORT)
    if is_siwx_running_on(host, base):
        return base, True
    if is_port_free(host, base):
        return base, False
    for offset in range(1, max(2, int(scan_limit))):
        cand = base + offset
        if is_siwx_running_on(host, cand):
            return cand, True
        if is_port_free(host, cand):
            return cand, False
    return base, False


def wait_for_server(host: str, port: int, timeout: float = 15.0) -> bool:
    """阻塞等待本地服务 `/api/health` 就绪，避免独立窗口刚弹出白屏。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_siwx_running_on(host, int(port), timeout=0.6):
            return True
        try:
            with socket.create_connection((host, int(port)), timeout=0.35):
                return True
        except OSError:
            time.sleep(0.12)
    return False


# ── 4. 高 DPI 感知、DIP 逻辑居中换算与窗口状态记忆 ───────────────────

def _enable_per_monitor_dpi_awareness() -> bool:
    """优先启用 PerMonitorV2 DPI 感知（兼容 Win10 1703+ 与 Win11），失败逐级回退。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
        try:
            fn = user32.SetProcessDpiAwarenessContext
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = ctypes.c_int
            if fn(ctypes.c_void_p(-4)):
                return True
        except Exception:
            pass
        try:
            shcore = ctypes.windll.shcore
            # PROCESS_PER_MONITOR_DPI_AWARE = 2
            if shcore.SetProcessDpiAwareness(2) == 0:
                return True
        except Exception:
            pass
        try:
            return bool(user32.SetProcessDPIAware())
        except Exception:
            return False
    except Exception:
        return False


def _get_windows_work_area_and_dpi() -> tuple[tuple[int, int, int, int], int]:
    """获取 Windows 主/当前显示器工作区（物理像素）及有效 DPI。"""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080), 96

    _enable_per_monitor_dpi_awareness()
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        work_rect = wintypes.RECT()
        # SPI_GETWORKAREA = 0x0030：自动扣除任务栏区域
        has_work_area = bool(user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work_rect), 0))

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        dpi = 96
        hmon = None
        try:
            pt = wintypes.POINT(0, 0)
            user32.GetCursorPos(ctypes.byref(pt))
            # MONITOR_DEFAULTTOPRIMARY = 1
            user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            user32.MonitorFromPoint.restype = wintypes.HMONITOR
            hmon = user32.MonitorFromPoint(pt, 1)
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    work_rect = mi.rcWork
                    has_work_area = True
        except Exception:
            hmon = None

        # 优先使用 GetDpiForMonitor 获取该显示器真实有效 DPI
        dpi_resolved = False
        if hmon:
            try:
                shcore = ctypes.windll.shcore
                dpi_x = ctypes.c_uint(96)
                dpi_y = ctypes.c_uint(96)
                # MDT_EFFECTIVE_DPI = 0
                shcore.GetDpiForMonitor.argtypes = [
                    wintypes.HMONITOR,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_uint),
                    ctypes.POINTER(ctypes.c_uint),
                ]
                shcore.GetDpiForMonitor.restype = ctypes.c_long
                if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0 and dpi_x.value >= 72:
                    dpi = int(dpi_x.value)
                    dpi_resolved = True
            except Exception:
                pass

        if not dpi_resolved:
            try:
                sys_dpi = int(user32.GetDpiForSystem())
                if sys_dpi >= 72:
                    dpi = sys_dpi
            except Exception:
                dpi = 96

        if not has_work_area:
            sw = int(user32.GetSystemMetrics(0)) or 1920
            sh = int(user32.GetSystemMetrics(1)) or 1080
            return (0, 0, sw, sh), dpi

        return (int(work_rect.left), int(work_rect.top), int(work_rect.right), int(work_rect.bottom)), dpi
    except Exception:
        return (0, 0, 1920, 1080), 96


def window_state_path() -> Path:
    """窗口几何状态记忆文件（与原生 WebView2 壳共享目录）。"""
    return _paths.data_dir() / "window_state.json"


def load_window_state(path: Path | None = None) -> dict[str, Any] | None:
    """读取上次保存的窗口位置与尺寸，文件不存在或损坏时安全返回 None。"""
    target = path or window_state_path()
    try:
        if not target.is_file():
            return None
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        for key in ("x", "y", "width", "height"):
            if key not in raw or not isinstance(raw[key], (int, float)):
                return None
        if raw["width"] < 400 or raw["height"] < 300:
            return None
        return raw
    except Exception:
        return None


def save_window_state(
    width: int,
    height: int,
    x: int,
    y: int,
    *,
    dpi: int = 96,
    maximized: bool = False,
    coord_space: str = "dip",
    path: Path | None = None,
) -> bool:
    """将窗口尺寸与位置持久化到 window_state.json。"""
    target = path or window_state_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "x": int(x),
            "y": int(y),
            "width": int(width),
            "height": int(height),
            "maximized": bool(maximized),
            "dpi": int(dpi or 96),
            "coord_space": str(coord_space),
        }
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return True
    except Exception:
        return False


def _clamp_saved_rect_to_work_area(
    saved: dict[str, Any],
    wa_left: int,
    wa_top: int,
    wa_w: int,
    wa_h: int,
    current_dpi: int,
) -> tuple[int, int, int, int] | None:
    """将持久化窗口状态规范到 DIP 工作区内，拦截多屏拔出后的越界坐标。"""
    try:
        saved_dpi = max(72, int(saved.get("dpi") or current_dpi or 96))
        coord_space = str(saved.get("coord_space") or "physical").lower()
        scale = 1.0 if coord_space == "dip" else (saved_dpi / 96.0)

        w = int(round(float(saved["width"]) / scale))
        h = int(round(float(saved["height"]) / scale))
        x = int(round(float(saved["x"]) / scale))
        y = int(round(float(saved["y"]) / scale))
    except Exception:
        return None

    if w < 400 or h < 300:
        return None

    # 判断窗口是否与当前工作区具备基本可见交集（防外接显示器拔出后跑飞到屏外）
    wa_right = wa_left + wa_w
    wa_bottom = wa_top + wa_h
    inter_w = min(x + w, wa_right) - max(x, wa_left)
    inter_h = min(y + h, wa_bottom) - max(y, wa_top)
    if inter_w < 200 or inter_h < 120:
        return None

    w = min(w, wa_w)
    h = min(h, wa_h)
    x = max(wa_left, min(x, wa_right - w))
    y = max(wa_top, min(y, wa_bottom - h))
    return w, h, x, y


def compute_centered_window_rect(
    screen_w: int | None = None,
    screen_h: int | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    *,
    dpi: int | None = None,
    work_area: tuple[int, int, int, int] | None = None,
    use_saved_state: bool = False,
    state_path: Path | None = None,
) -> tuple[int, int, int, int]:
    """按 DIP 逻辑像素计算独立桌面窗口在工作区上的居中尺寸与坐标 (w, h, x, y)。

    关键保证：
    - Windows 自动开启 PerMonitorV2 并通过 SPI_GETWORKAREA + GetDpiForMonitor 获取
      物理工作区与真实缩放 DPI，统一除以 (dpi / 96) 换算为 DIP 逻辑坐标；
    - 对 1080p@150%、1080p@125%、4K@200%、1366x768@100% 等全部常见屏幕自动 clamp
      至工作区 92% 内并严格居中，绝不爆屏、绝不被任务栏遮挡、绝不甩出屏外。
    """
    if work_area is not None:
        left, top, right, bottom = (int(v) for v in work_area)
        eff_dpi = int(dpi or 96)
    elif screen_w is None or screen_h is None:
        (left, top, right, bottom), detected_dpi = _get_windows_work_area_and_dpi()
        eff_dpi = int(dpi or detected_dpi or 96)
        if screen_w is not None:
            left, right = 0, int(screen_w)
        if screen_h is not None:
            top, bottom = 0, int(screen_h)
    else:
        left, top, right, bottom = 0, 0, int(screen_w), int(screen_h)
        eff_dpi = int(dpi or 96)

    scale = max(0.5, float(eff_dpi) / 96.0)
    wa_left = int(round(left / scale))
    wa_top = int(round(top / scale))
    wa_w = max(320, int(round((right - left) / scale)))
    wa_h = max(240, int(round((bottom - top) / scale)))

    if use_saved_state:
        saved = load_window_state(state_path)
        if saved is not None:
            restored = _clamp_saved_rect_to_work_area(saved, wa_left, wa_top, wa_w, wa_h, eff_dpi)
            if restored is not None:
                return restored

    # 兼顾小屏防爆屏（<= 92% 且留出舒适边距）与标准 1080p@100% 居中比例
    max_w = min(int(wa_w * WORKAREA_CLAMP_RATIO), max(320, wa_w - 80)) if wa_w >= 640 else max(320, wa_w - 20)
    max_h = min(int(wa_h * WORKAREA_CLAMP_RATIO), max(240, wa_h - 80)) if wa_h >= 480 else max(240, wa_h - 20)

    w = max(320, min(int(width), max_w, wa_w))
    h = max(240, min(int(height), max_h, wa_h))

    x = wa_left + max(0, (wa_w - w) // 2)
    y = wa_top + max(0, (wa_h - h) // 2)
    # 保证原点留出最小边距且绝不越出工作区右/下边界
    if wa_w - w >= 40:
        x = max(wa_left + 20, min(x, wa_left + wa_w - w))
    if wa_h - h >= 40:
        y = max(wa_top + 20, min(y, wa_top + wa_h - h))
    return w, h, x, y


# ── 5. 独立应用窗口浏览器发现、路径规范化与宽限守护 ──────────────────

def find_app_window_browser(platform_name: str | None = None) -> str | None:
    """查找支持 `--app=` 无地址栏独立窗口模式的系统浏览器（Windows 优先 Edge）。"""
    env_bin = (os.environ.get("SIWX_DESKTOP_BROWSER") or "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    plat = platform_name if platform_name is not None else sys.platform
    candidates: list[str] = []

    if plat == "win32":
        roots = [
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rels = [
            r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
            r"Chromium\Application\chrome.exe",
        ]
        for r in roots:
            if not r:
                continue
            for rel in rels:
                candidates.append(str(Path(r) / rel))
    elif plat == "darwin":
        candidates.extend([
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        ])
    else:
        import shutil
        for cmd in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser", "brave-browser"):
            found = shutil.which(cmd)
            if found:
                candidates.append(found)

    for p in candidates:
        if p and Path(p).is_file():
            return p
    return None


def desktop_profile_dir() -> Path:
    """独立的桌面窗口配置目录，绝不与用户日常浏览器配置混用。"""
    p = _paths.data_dir() / "desktop_profile"
    p.mkdir(parents=True, exist_ok=True)
    return p


def build_app_window_args(
    browser_exe: str,
    url: str,
    profile_dir: Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    pos_x: int = 80,
    pos_y: int = 60,
) -> list[str]:
    """构造无地址栏、无标签页、无首次欢迎干扰的独立桌面窗口启动参数。"""
    return [
        browser_exe,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={int(width)},{int(height)}",
        f"--window-position={int(pos_x)},{int(pos_y)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeSidebarV2,msHubApps",
        "--new-window",
    ]


def normalize_win_long_path(path_value: str | Path) -> str:
    """规范化路径为统一长路径小写形式，消除 Windows 8.3 短路径名与斜杠差异。"""
    raw = str(path_value or "").strip().strip('"')
    if not raw:
        return ""
    expanded = raw
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            buf = ctypes.create_unicode_buffer(1024)
            n = kernel32.GetLongPathNameW(raw, buf, len(buf))
            if n > len(buf):
                buf = ctypes.create_unicode_buffer(n + 1)
                n = kernel32.GetLongPathNameW(raw, buf, len(buf))
            if n > 0:
                expanded = buf.value
        except Exception:
            expanded = raw
    else:
        try:
            expanded = str(Path(raw).resolve(strict=False))
        except Exception:
            expanded = raw

    normalized = expanded.replace("\\", "/").rstrip("/").lower()
    return normalized


def _cmdline_matches_profile(cmdline: list[str] | tuple[str, ...], target_norms: set[str]) -> bool:
    """判断进程命令行是否归属于指定独立桌面 profile 目录。"""
    if not cmdline or not target_norms:
        return False

    for idx, token in enumerate(cmdline):
        s = str(token or "")
        low = s.lower()
        if low.startswith("--user-data-dir="):
            val = s.split("=", 1)[1]
            if normalize_win_long_path(val) in target_norms:
                return True
            if val.replace("\\", "/").rstrip("/").lower() in target_norms:
                return True
        elif low == "--user-data-dir" and idx + 1 < len(cmdline):
            val = str(cmdline[idx + 1] or "")
            if normalize_win_long_path(val) in target_norms:
                return True
            if val.replace("\\", "/").rstrip("/").lower() in target_norms:
                return True

    joined = " ".join(str(x) for x in cmdline).replace("\\", "/").lower()
    return any(needle and needle in joined for needle in target_norms)


def _has_live_profile_browser(profile_dir: Path) -> bool:
    """通过 psutil 结合长路径规范化检查归属本软件专属 profile 的浏览器进程是否存活。"""
    try:
        import psutil
    except Exception:
        return False

    raw_norm = str(profile_dir).replace("\\", "/").rstrip("/").lower()
    long_norm = normalize_win_long_path(profile_dir)
    target_norms = {n for n in (raw_norm, long_norm) if n}
    if not target_norms:
        return False

    for proc in psutil.process_iter(["cmdline"]):
        try:
            cmd = proc.info.get("cmdline") or []
            if _cmdline_matches_profile(cmd, target_norms):
                return True
        except Exception:
            continue
    return False


def wait_for_profile_browser_exit(
    profile_dir: Path,
    *,
    grace_checks: int = GUARD_GRACE_CHECKS,
    poll_interval: float = GUARD_POLL_INTERVAL,
    probe_fn: Callable[[Path], bool] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    """无时间门槛守护：确认专属 profile 浏览器连续 `grace_checks` 次均退出后再放行关闭后端。

    彻底消除旧版 `elapsed < 3.0` 硬门槛导致的冷启动移交 / 运行中浏览器热恢复误杀后端问题。
    返回退出前确认到的连续离线次数。
    """
    probe = probe_fn or _has_live_profile_browser
    sleeper = sleep_fn or time.sleep
    required = max(1, int(grace_checks))
    interval = max(0.0, float(poll_interval))

    consecutive_misses = 0
    logged_handover = False
    while consecutive_misses < required:
        if probe(profile_dir):
            if not logged_handover:
                log.info("desktop", "检测到独立窗口仍归属同配置浏览器实例，持续守护至窗口全部关闭")
                logged_handover = True
            consecutive_misses = 0
            sleeper(interval)
        else:
            consecutive_misses += 1
            if consecutive_misses < required:
                sleeper(interval)
    return consecutive_misses


def launch_desktop_window(url: str, wait_until_closed: bool = True) -> int:
    """启动独立桌面窗口，并在 `wait_until_closed=True` 时安全守护至窗口真正全部关闭。"""
    browser = find_app_window_browser()
    if not browser:
        log.warn("desktop", "未找到 Edge / Chrome，回退系统默认浏览器打开控制台")
        webbrowser.open(url)
        if wait_until_closed:
            # 无法监听默认浏览器标签关闭，保持后台运行直到进程被手动结束
            while True:
                time.sleep(3600)
        return 0

    prof = desktop_profile_dir()
    w, h, x, y = compute_centered_window_rect(use_saved_state=True)
    # 首次无状态文件时写入初始 DIP 位置，供下次启动或跨模式一致恢复
    if not window_state_path().is_file():
        save_window_state(w, h, x, y, coord_space="dip")

    cmd = build_app_window_args(browser, url, prof, width=w, height=h, pos_x=x, pos_y=y)
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    log.info("desktop", f"启动独立桌面窗口: {Path(browser).name} -> {url}")
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as e:
        log.warn("desktop", f"独立桌面窗口启动失败，回退默认浏览器: {e}")
        webbrowser.open(url)
        if wait_until_closed:
            while True:
                time.sleep(3600)
        return 0

    if not wait_until_closed:
        return 0

    proc.wait()
    # 移除旧版 elapsed < 3.0 硬门槛：无论初始进程何时退出，均连续宽限确认专属 profile 无存活实例
    wait_for_profile_browser_exit(prof)
    log.info("desktop", "桌面窗口已关闭，正在结束本地服务")
    return 0
