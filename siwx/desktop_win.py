"""Windows 无黑框原生独立桌面窗口引擎（纯标准库，零额外依赖）。

职责：
1. 配合 PyInstaller `console=False`（Windows GUI 子系统），双击 exe 时 0 黑窗弹出；
2. 命令行显式传参运行（如 `--help` / `auto` / `mcp` / `doctor`）时，自动通过 Win32
   `AttachConsole` 桥接父终端或保留管道流，确保 CLI 与 CI 冒烟 100% 正常工作；
3. 自动寻找可用回环端口（优先 18799，保留主题/账号/免责声明持久化），若本机已有自家
   实例运行则直接复用唤醒，避免端口冲突；
4. 使用 Windows 系统预装的 Microsoft Edge（或 Chrome / Brave）以 `--app` 无边框独立
   应用窗口模式 + 独立 profile 打开控制台：无地址栏、无标签页、屏幕自动居中、原生
   完整支持下载/复制/全屏，关闭窗口后自动优雅退出后端，不留后台僵尸进程。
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
from typing import Any

from siwx import logger as log, paths as _paths

PREFERRED_DESKTOP_PORT = 18799
PORT_SCAN_LIMIT = 30
DEFAULT_WIDTH = 1320
DEFAULT_HEIGHT = 840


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


# ── 3. 端口探测与单实例检测 ──────────────────────────────────────────

def is_siwx_running_on(host: str, port: int, timeout: float = 0.6) -> bool:
    """探测目标回环端口上是否已经运行着自家 stories-in-wx 本地服务。"""
    url = f"http://{host}:{port}/api/status"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "StoriesInWX-Desktop/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and "wechat_running" in data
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
    """阻塞等待本地 Flask 端口监听就绪，避免独立窗口刚弹出白屏。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=0.35):
                return True
        except OSError:
            time.sleep(0.12)
    return False


# ── 4. 独立应用窗口浏览器发现与居中启动 ──────────────────────────────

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


def compute_centered_window_rect(
    screen_w: int | None = None,
    screen_h: int | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> tuple[int, int, int, int]:
    """计算独立桌面窗口在主屏幕上的居中尺寸与坐标 (w, h, x, y)。"""
    sw = screen_w
    sh = screen_h
    if (sw is None or sh is None) and sys.platform == "win32":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            # 开启 DPI 感知以获取真实屏幕像素，避免高分屏偏移
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass
            sw = int(user32.GetSystemMetrics(0))
            sh = int(user32.GetSystemMetrics(1))
        except Exception:
            sw, sh = 1920, 1080
    sw = int(sw or 1920)
    sh = int(sh or 1080)

    w = min(int(width), max(960, sw - 80))
    h = min(int(height), max(640, sh - 96))
    x = max(20, (sw - w) // 2)
    y = max(20, (sh - h) // 2)
    return w, h, x, y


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
    args = [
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
    return args


def _has_live_profile_browser(profile_dir: Path) -> bool:
    """通过 psutil 检查绑定本软件专属 profile 的独立窗口进程是否仍存活。"""
    try:
        import psutil
    except Exception:
        return False
    needle = str(profile_dir).lower()
    for proc in psutil.process_iter(["cmdline"]):
        try:
            cmd = proc.info.get("cmdline") or []
            joined = " ".join(str(x) for x in cmd).lower()
            if needle in joined:
                return True
        except Exception:
            continue
    return False


def launch_desktop_window(url: str, wait_until_closed: bool = True) -> int:
    """启动独立桌面窗口，并在 `wait_until_closed=True` 时阻塞至用户关闭窗口。"""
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
    w, h, x, y = compute_centered_window_rect()
    cmd = build_app_window_args(browser, url, prof, width=w, height=h, pos_x=x, pos_y=y)
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    log.info("desktop", f"启动独立桌面窗口: {Path(browser).name} -> {url}")
    t0 = time.monotonic()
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
    elapsed = time.monotonic() - t0
    # 若已有同 profile 窗口正在运行，新拉起的浏览器进程会把窗口移交后在 1-2 秒内退出；
    # 此时继续守护，直到所有归属该专属 profile 的窗口均已关闭再优雅退出后端。
    if elapsed < 3.0 and _has_live_profile_browser(prof):
        log.info("desktop", "独立窗口已复用到同配置实例，持续守护至窗口全部关闭")
        while _has_live_profile_browser(prof):
            time.sleep(1.0)
    log.info("desktop", "桌面窗口已关闭，正在结束本地服务")
    return 0
