"""年度报告高清图片集（ZIP）并行渲染引擎（纯标准库，零额外依赖）。

复用本机已安装的 Chromium 内核浏览器（Chrome / Edge / Brave / Chromium / Arc）
以 Retina 2x 像素密度并发将年度报告八幕（及完整八幕长图）渲染为无损 PNG，
并打包为标准 ZIP 压缩包直接供用户下载保存或发朋友圈/小红书。
"""
from __future__ import annotations

import io
import platform
import re
import subprocess
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from siwx import daily_render, logger as log

MAX_SLIDES = 12
MAX_SLIDE_HTML_BYTES = 8 * 1024 * 1024
MAX_CSS_BYTES = 1 * 1024 * 1024


def _normalize_local_base(base_url: str | None) -> str:
    """严格校验本地回环地址，确保无头浏览器仅访问本机头像与微信表情资源。"""
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        u = urlsplit(raw)
        if (u.scheme or "").lower() not in ("http", "https"):
            return ""
        if (u.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            return ""
        port = f":{u.port}" if u.port else ""
        return f"{u.scheme}://{u.hostname}{port}"
    except Exception:
        return ""


def _safe_png_filename(raw: str, fallback: str) -> str:
    """净化 ZIP 内 PNG 文件名，防止路径穿越或非法字符。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (raw or "").strip())
    s = s.strip(". _")[:80]
    if not s:
        s = fallback
    if not s.lower().endswith(".png"):
        s += ".png"
    return s


def _no_window_kwargs() -> dict[str, Any]:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _build_slide_document(
    slide_html: str,
    css_text: str,
    base_url: str,
    title: str,
    width: int,
    bg_color: str = "#eef3ef",
) -> str:
    """将单幕片段封装为自包含纯静态 HTML 文档（自动挂载本机资源 base href）。"""
    safe_body = daily_render._sanitize_static_html(slide_html)
    safe_css = daily_render._sanitize_static_html(css_text)
    if base_url:
        # 将相对 /api/... 路径显式改写为本机回环绝对路径，确保 file:// 下头像与小黄脸 100% 加载
        safe_body = safe_body.replace('src="/api/', f'src="{base_url}/api/')
        safe_body = safe_body.replace("src='/api/", f"src='{base_url}/api/")
    base_tag = f'<base href="{base_url}/">' if base_url else ""
    safe_title = re.sub(r"[<>]", "", title or "微信年度报告")
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="UTF-8">'
        f"{base_tag}<title>{safe_title}</title>"
        "<style>"
        ":root{--line:#e3e7e3;--card:#ffffff;--card-alt:#f2f2ef;--text:#18201b;--muted:#68786e;--accent:#07c160;}"
        "*{box-sizing:border-box;}"
        f"html,body{{margin:0;padding:0;background:{bg_color};"
        'font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;'
        "color:#18201b;-webkit-font-smoothing:antialiased;}"
        f".aw-shot-canvas{{width:{width}px;margin:0 auto;padding:22px;}}"
        ".aw-shot-canvas .aw-stage{min-height:0 !important;box-shadow:0 18px 46px -22px rgba(14,42,26,.22);}"
        ".aw-shot-canvas .aw-topbar,.aw-shot-canvas .aw-nav-group,.aw-shot-canvas .aw-dots{display:none !important;}"
        ".aw-shot-canvas .aw-body{padding-top:24px !important;}"
        ".aw-shot-canvas .aw-foot{justify-content:space-between;padding:12px 24px 16px;}"
        ".aw-shot-stack{display:flex;flex-direction:column;gap:20px;}"
        f"{safe_css}"
        "</style></head><body>"
        f'<div class="aw-shot-canvas">{safe_body}</div>'
        "</body></html>"
    )


def _render_single_slide(
    browser: str,
    tmp_dir: Path,
    idx: int,
    filename: str,
    title: str,
    html_doc: str,
    width: int,
    height: int,
    scale: float = 2.0,
) -> dict[str, Any]:
    """调用无头 Chromium 渲染单张年度报告高清 PNG。"""
    w = max(560, min(int(width or 1164), 1800))
    h = max(360, min(int(height or 840), 16000))
    dpr = float(scale or 2.0)
    if h * dpr > 15500:
        dpr = max(1.0, round(15500.0 / h, 2))

    html_path = tmp_dir / f"slide_{idx:02d}.html"
    png_path = tmp_dir / f"slide_{idx:02d}.png"
    html_path.write_text(html_doc, encoding="utf-8")

    # 每个并发渲染线程独占独立临时 --user-data-dir，杜绝 4 线程与已打开浏览器抢 Profile 锁
    with tempfile.TemporaryDirectory(prefix="siwx_chrome_", ignore_cleanup_errors=True) as chrome_dir:
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-extensions",
            "--no-first-run",
            "--hide-scrollbars",
            "--virtual-time-budget=1200",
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
                timeout=35,
                **_no_window_kwargs(),
            )
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"渲染「{title}」超时，请稍后重试") from e
        except OSError as e:
            raise RuntimeError(f"启动浏览器渲染失败：{e}") from e

    if not png_path.is_file() or png_path.stat().st_size < 128:
        err_tail = (proc.stderr or proc.stdout or "").strip()[-200:]
        log.warn("stats", f"[annual-png] 渲染失败 slide={filename} rc={proc.returncode}: {err_tail}")
        raise RuntimeError(f"渲染「{title}」未产出有效图片")

    data = png_path.read_bytes()
    pw, ph = daily_render.parse_png_dimensions(data)
    return {
        "idx": idx,
        "filename": filename,
        "title": title,
        "bytes": data,
        "width": pw,
        "height": ph,
        "size": len(data),
    }


def render_annual_images_zip(
    slides: list[dict[str, Any]],
    css_text: str = "",
    year: int = 2026,
    base_url: str = "",
    privacy: bool = False,
) -> tuple[bytes, list[dict[str, Any]]]:
    """并发渲染年度报告全幕图片并打包为 ZIP 压缩包字节流。

    返回 (zip_bytes, manifest_items)。
    """
    if not isinstance(slides, list) or not slides:
        raise ValueError("缺少可导出的年度报告画幕内容")
    if len(slides) > MAX_SLIDES:
        raise ValueError(f"单次导出图片数量不能超过 {MAX_SLIDES} 张")
    if len(css_text or "") > MAX_CSS_BYTES:
        raise ValueError("样式表体积超出限制")

    browser = daily_render.find_headless_browser()
    if not browser:
        raise RuntimeError(
            "未检测到本机 Chrome / Edge 浏览器，暂无法直接导出高清图片集；"
            "请安装 Chrome 或 Edge 后重试，或先使用「导出离线 HTML」"
        )

    local_base = _normalize_local_base(base_url)
    prepared: list[tuple[int, str, str, str, int, int, float]] = []
    used_names: set[str] = set()

    for idx, sl in enumerate(slides, 1):
        if not isinstance(sl, dict):
            continue
        raw_html = str(sl.get("html") or "")
        if not raw_html or len(raw_html) > MAX_SLIDE_HTML_BYTES:
            raise ValueError(f"第 {idx} 幕内容为空或超出大小限制")
        title = str(sl.get("title") or f"第{idx}幕").strip()[:60]
        fname = _safe_png_filename(str(sl.get("filename") or ""), f"{idx:02d}_{title}.png")
        if fname in used_names:
            stem = Path(fname).stem
            fname = f"{stem}_{idx:02d}.png"
        used_names.add(fname)
        w = max(560, min(int(sl.get("width") or 1164), 1800))
        h = max(360, min(int(sl.get("height") or 820), 16000))
        sc = float(sl.get("scale") or 2.0)
        bg = str(sl.get("bg") or "#eef3ef").strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{3,8}", bg):
            bg = "#eef3ef"
        doc = _build_slide_document(raw_html, css_text or "", local_base, title, w, bg_color=bg)
        prepared.append((idx, fname, title, doc, w, h, sc))

    if not prepared:
        raise ValueError("没有有效的画幕可供导出")

    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="siwx_annual_zip_", ignore_cleanup_errors=True) as td:
        tmp_dir = Path(td)
        workers = min(4, len(prepared))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_render_single_slide, browser, tmp_dir, *item)
                for item in prepared
            ]
            for fut in as_completed(futs):
                results.append(fut.result())

    results.sort(key=lambda x: x["idx"])
    buf = io.BytesIO()
    manifest: list[dict[str, Any]] = []
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    readme_lines = [
        f"微信记忆 · {year} 年度报告高清图集",
        f"导出时间：{now_str}",
        f"隐私打码：{'已开启' if privacy else '未开启'}",
        f"图片数量：{len(results)} 张（PNG 无损高清）",
        "",
        "文件清单：",
    ]

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for item in results:
            zf.writestr(item["filename"], item["bytes"])
            kb = round(item["size"] / 1024, 1)
            readme_lines.append(
                f"  - {item['filename']}  ({item['width']}x{item['height']}px, {kb} KB)  {item['title']}"
            )
            manifest.append({
                "filename": item["filename"],
                "title": item["title"],
                "width": item["width"],
                "height": item["height"],
                "size": item["size"],
            })
        zf.writestr("00_图集说明.txt", "\n".join(readme_lines).encode("utf-8"))

    ms = int((time.perf_counter() - t0) * 1000)
    zip_bytes = buf.getvalue()
    log.info(
        "stats",
        f"[annual-zip] 年度报告图集打包完成 year={year} count={len(results)} "
        f"size={len(zip_bytes)}B 耗时={ms}ms",
    )
    return zip_bytes, manifest
