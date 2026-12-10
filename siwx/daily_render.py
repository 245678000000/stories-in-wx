"""群聊日报高清长图渲染与系统剪贴板写入引擎（纯标准库，零额外三方依赖）。

设计目标：
1. 彻底绕开 macOS WKWebView 中 canvas + foreignObject 必报 `The operation is insecure.` 的限制；
2. 自动调用本机已安装的 Chromium 内核浏览器（Chrome / Edge / Brave / Chromium / Arc）
   以 Retina 2x 像素密度将静态日报 HTML 渲染为高清无损 PNG；
3. 支持跨平台一键将高清 PNG 直接写入系统剪贴板（macOS osascript / Windows PowerShell /
   Linux wl-copy & xclip），切回微信直接粘贴发群；
4. 严格过滤脚本标签与外链事件，仅渲染受控的纯静态日报文档。
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from siwx import logger as log

_SCRIPT_TAG_RE = re.compile(r"<\s*script\b[^>]*>.*?<\s*/\s*script\s*>", re.I | re.S)
_EVENT_ATTR_RE = re.compile(r"\s+on[a-z]+\s*=", re.I)


def _no_window_kwargs() -> dict:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def find_headless_browser() -> str | None:
    """跨平台自动探测本机可用于无头截图的 Chromium 内核浏览器。"""
    env_path = (os.environ.get("SIWX_CHROME_PATH") or "").strip()
    if env_path and Path(env_path).is_file():
        return env_path

    sys_name = platform.system()
    candidates: list[str] = []

    if sys_name == "Darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Arc.app/Contents/MacOS/Arc",
            str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            str(Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ])
    elif sys_name == "Windows":
        roots = [
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_bins = [
            "Google/Chrome/Application/chrome.exe",
            "Microsoft/Edge/Application/msedge.exe",
            "BraveSoftware/Brave-Browser/Application/brave.exe",
            "Chromium/Application/chrome.exe",
        ]
        for r in roots:
            if not r:
                continue
            for rel in rel_bins:
                candidates.append(str(Path(r) / rel))

    for cmd in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "msedge", "brave-browser"):
        found = shutil.which(cmd)
        if found:
            candidates.append(found)

    for p in candidates:
        if p and Path(p).is_file():
            return p
    return None


def _sanitize_static_html(html_doc: str) -> str:
    """剥离脚本标签、内联事件与孤立 UTF-16 代理字符，确保 UTF-8 写盘与纯静态排版 100% 安全。"""
    cleaned = _SCRIPT_TAG_RE.sub("", html_doc or "")
    cleaned = _EVENT_ATTR_RE.sub(" data-blocked-ev=", cleaned)
    # 剔除可能来自 Emoji 截断的孤立代理字符（\ud800-\udfff），彻底杜绝 surrogates not allowed
    cleaned = cleaned.encode("utf-8", errors="ignore").decode("utf-8")
    return cleaned


def parse_png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    """从 PNG 头部 IHDR 解析真实像素宽高。"""
    if len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        w = int.from_bytes(png_bytes[16:20], "big")
        h = int.from_bytes(png_bytes[20:24], "big")
        return w, h
    return 0, 0


def render_html_to_png(
    html_doc: str,
    width: int = 720,
    height: int = 1200,
    scale: float = 2.0,
) -> tuple[bytes, int, int]:
    """将独立静态 HTML 渲染为高清 PNG 字节流，返回 (png_bytes, pixel_w, pixel_h)。"""
    if not html_doc or len(html_doc) > 15 * 1024 * 1024:
        raise ValueError("日报 HTML 内容为空或超出体积限制")

    browser = find_headless_browser()
    if not browser:
        raise RuntimeError(
            "未检测到本机 Chrome / Edge 浏览器，暂无法直接导出 PNG 长图；"
            "请安装 Chrome/Edge 或先使用「导出 HTML」"
        )

    # macOS Chrome --headless=new 内部排版视口存在 500px 最小宽度下限；
    # 若 window-size 小于 500，页面按 500 居中排版但截图仅按请求宽裁切，导致左右明显偏移。
    w = max(500, min(int(width or 720), 1600))
    h = max(240, min(int(height or 1200), 16000))
    dpr = float(scale or 2.0)
    if h * dpr > 16000:
        dpr = max(1.0, round(16000.0 / h, 2))

    safe_html = _sanitize_static_html(html_doc)

    with tempfile.TemporaryDirectory(prefix="siwx_dr_png_", ignore_cleanup_errors=True) as td:
        tmp_dir = Path(td)
        html_path = tmp_dir / "report.html"
        png_path = tmp_dir / "report.png"
        html_path.write_text(safe_html, encoding="utf-8")

        # 独立临时 --user-data-dir，避免 Windows 下与已打开的 Edge/Chrome 冲突或挂起
        with tempfile.TemporaryDirectory(prefix="siwx_chrome_", ignore_cleanup_errors=True) as chrome_dir:
            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-extensions",
                "--no-first-run",
                "--hide-scrollbars",
                f"--user-data-dir={chrome_dir}",
                f"--force-device-scale-factor={dpr}",
                f"--window-size={w},{h}",
                f"--screenshot={png_path}",
                html_path.as_uri(),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    **_no_window_kwargs(),
                )
            except subprocess.TimeoutExpired as e:
                raise RuntimeError("渲染高清长图超时，请稍后重试或改用导出 HTML") from e
            except OSError as e:
                raise RuntimeError(f"调用浏览器渲染失败：{e}") from e

        if not png_path.is_file() or png_path.stat().st_size < 128:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
            log.warn("daily", f"无头浏览器渲染 PNG 失败 rc={proc.returncode}: {err_tail}")
            raise RuntimeError("长图渲染未产出有效图片，请重试或改用导出 HTML")

        data = png_path.read_bytes()
        pw, ph = parse_png_dimensions(data)
        return data, pw, ph


def copy_png_to_clipboard(png_bytes: bytes) -> None:
    """将 PNG 图片直接写入操作系统剪贴板，方便在微信中直接粘贴发送。"""
    if not png_bytes or len(png_bytes) < 24:
        raise ValueError("无效的 PNG 图片数据")

    sys_name = platform.system()
    with tempfile.TemporaryDirectory(prefix="siwx_dr_clip_", ignore_cleanup_errors=True) as td:
        png_path = Path(td) / "daily_report.png"
        png_path.write_bytes(png_bytes)

        if sys_name == "Darwin":
            escaped = str(png_path).replace("\\", "\\\\").replace('"', '\\"')
            script = f'set the clipboard to (read (POSIX file "{escaped}") as «class PNGf»)'
            r = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if r.returncode != 0:
                raise RuntimeError(f"写入 macOS 剪贴板失败：{(r.stderr or '').strip() or '未知错误'}")
            return

        if sys_name == "Windows":
            escaped = str(png_path).replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                f"$img = [System.Drawing.Image]::FromFile('{escaped}'); "
                "[System.Windows.Forms.Clipboard]::SetImage($img); "
                "$img.Dispose();"
            )
            r = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                **_no_window_kwargs(),
            )
            if r.returncode != 0:
                raise RuntimeError(f"写入 Windows 剪贴板失败：{(r.stderr or '').strip() or '未知错误'}")
            return

        # Linux: 优先 Wayland wl-copy，次选 X11 xclip
        if shutil.which("wl-copy"):
            r = subprocess.run(
                ["wl-copy", "--type", "image/png"],
                input=png_bytes,
                capture_output=True,
                timeout=10,
            )
            if r.returncode == 0:
                return
        if shutil.which("xclip"):
            r = subprocess.run(
                ["xclip", "-selection", "clipboard", "-t", "image/png", "-i", str(png_path)],
                capture_output=True,
                timeout=10,
            )
            if r.returncode == 0:
                return
        raise RuntimeError("当前系统未找到可用的剪贴板图片工具（请使用「保存 PNG」）")
