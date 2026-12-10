"""通用 Word (.docx) 与 PDF (.pdf) 导出引擎（纯标准库，零额外三方依赖）。

设计目标：
1. Word (.docx)：按 ECMA-376 / OOXML 规范纯 Python 标准库构造，兼容 Microsoft Word、
   WPS Office、Apple Pages 与 LibreOffice；原生支持中文排版样式、元信息卡片、
   引用块、日期分隔条、单图/多图网格高清图片嵌入与页脚页码；
2. PDF (.pdf)：复用本机已安装的 Chromium 内核浏览器（Chrome / Edge / Brave /
   Chromium / Arc）以 A4 打印模式输出矢量可搜索中文 PDF，自动移除页眉页脚 URL 水印，
   支持本地离线图片与微信小黄脸完整渲染；
3. 严守跨平台规范：Windows 子进程全部附加 CREATE_NO_WINDOW，XML 输出严格剔除
   XML 1.0 非法控制字符与孤立 UTF-16 代理字符，确保任何聊天或朋友圈内容都不会破坏文档结构。
"""
from __future__ import annotations

import os
import platform
import re
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Iterable
from xml.sax.saxutils import escape as _xml_esc

from siwx import daily_render, logger as log

# XML 1.0 合法字符过滤：剔除控制字符（保留 \t \n \r）及非字符 U+FFFE/U+FFFF
_XML_ILLEGAL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ufdd0-\ufdef\ufffe\uffff]"
)
_LAZY_LOADING_RE = re.compile(r'\sloading\s*=\s*(["\'])lazy\1', re.I)

# 单文档内嵌图片安全上限（防超大历史导出耗尽内存或生成数 GB 文档）
MAX_DOCX_IMAGES = 1500
MAX_SINGLE_IMAGE_BYTES = 25 * 1024 * 1024

# 1 cm = 360000 EMU（A4 页面宽度 21cm，左右各 2.0cm 边距后正文可用约 17.0cm）
_EMU_PER_CM = 360000


def _no_window_kwargs() -> dict:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def clean_xml_text(text: object) -> str:
    """净化字符串使其 100% 符合 XML 1.0 规范并剔除孤立代理字符。"""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    s = s.encode("utf-8", errors="ignore").decode("utf-8")
    s = _XML_ILLEGAL_RE.sub("", s)
    return s


def _esc(text: object) -> str:
    return _xml_esc(clean_xml_text(text), {'"': "&quot;", "'": "&apos;"})


def probe_image_bytes(data: bytes) -> tuple[str, str, int, int] | None:
    """探测图片格式与真实像素尺寸，返回 (ext, mime, width, height)。

    仅放行 Word (OOXML) 原生高兼容格式：PNG / JPEG / GIF。
    """
    if not data or len(data) < 24:
        return None
    # PNG
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return ("png", "image/png", w, h)
        return None
    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        if w > 0 and h > 0:
            return ("gif", "image/gif", w, h)
        return None
    # JPEG
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            # SOF0..SOF15（排除 DHT 0xC4、JPG 0xC8、DAC 0xCC）
            if (0xC0 <= marker <= 0xCF) and marker not in (0xC4, 0xC8, 0xCC):
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[i + 3:i + 7])
                    if w > 0 and h > 0:
                        return ("jpeg", "image/jpeg", w, h)
                break
            i += seg_len
        return ("jpeg", "image/jpeg", 800, 600)
    return None


def _fit_emu(px_w: int, px_h: int, max_w_cm: float, max_h_cm: float) -> tuple[int, int]:
    """按原始宽高比计算不超出目标盒子的 EMU 尺寸。"""
    w = max(1, int(px_w or 800))
    h = max(1, int(px_h or 600))
    # 默认按 96 DPI 折算自然尺寸（1 px = 9525 EMU），再钳制到最大边界
    nat_w = w * 9525
    nat_h = h * 9525
    lim_w = int(max_w_cm * _EMU_PER_CM)
    lim_h = int(max_h_cm * _EMU_PER_CM)
    scale = min(lim_w / nat_w, lim_h / nat_h, 1.0)
    # 过小图标也不至于缩成不可见，同时单图不强行放大失真
    out_w = max(int(0.8 * _EMU_PER_CM), int(nat_w * scale))
    out_h = max(int(0.8 * _EMU_PER_CM), int(nat_h * scale))
    # 二次保护确保绝对不超过最大限制
    if out_w > lim_w:
        ratio = lim_w / out_w
        out_w = lim_w
        out_h = max(10000, int(out_h * ratio))
    if out_h > lim_h:
        ratio = lim_h / out_h
        out_h = lim_h
        out_w = max(10000, int(out_w * ratio))
    return out_w, out_h


def _run_xml(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    color: str | None = None,
    size_pt: float | None = None,
    font: str | None = None,
) -> str:
    """构造单个 w:r（自动处理多行文本中的换行符为 w:br/）。"""
    clean = clean_xml_text(text)
    if not clean:
        return ""
    rpr_parts: list[str] = []
    if font:
        ef = _esc(font)
        rpr_parts.append(f'<w:rFonts w:ascii="{ef}" w:hAnsi="{ef}" w:eastAsia="{ef}" w:cs="{ef}"/>')
    if bold:
        rpr_parts.append("<w:b/><w:bCs/>")
    if italic:
        rpr_parts.append("<w:i/><w:iCs/>")
    if color:
        rpr_parts.append(f'<w:color w:val="{_esc(color.lstrip("#"))}"/>')
    if size_pt is not None:
        hp = int(round(size_pt * 2))
        rpr_parts.append(f'<w:sz w:val="{hp}"/><w:szCs w:val="{hp}"/>')
    rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""

    lines = clean.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    inner: list[str] = []
    for idx, seg in enumerate(lines):
        if idx > 0:
            inner.append("<w:br/>")
        if seg:
            inner.append(f'<w:t xml:space="preserve">{_xml_esc(seg)}</w:t>')
    return f"<w:r>{rpr}{''.join(inner)}</w:r>"


class DocxBuilder:
    """零依赖标准 OOXML (.docx) 文档构建器。"""

    def __init__(self, title: str = "微信导出文档", subtitle: str = ""):
        self.title = clean_xml_text(title) or "微信导出文档"
        self.subtitle = clean_xml_text(subtitle)
        self._body: list[str] = []
        self._media: list[tuple[str, str, bytes]] = []  # (zip_name, rId, data)
        self._media_exts: set[str] = set()
        self._next_rid = 3  # rId1=styles.xml, rId2=footer1.xml
        self._next_docpr = 1
        self.embedded_images = 0
        self.skipped_images = 0

    def add_header_banner(self, title: str, meta_lines: Iterable[str]) -> None:
        """添加顶部文档标题与浅绿左边框元信息摘要卡片。"""
        self._body.append(
            '<w:p><w:pPr><w:spacing w:before="0" w:after="120"/></w:pPr>'
            + _run_xml(title, bold=True, color="111A14", size_pt=20)
            + "</w:p>"
        )
        lines = [clean_xml_text(x).strip() for x in meta_lines if clean_xml_text(x).strip()]
        if lines:
            ppr = (
                "<w:pPr>"
                '<w:pBdr><w:left w:val="single" w:sz="18" w:space="10" w:color="07C160"/></w:pBdr>'
                '<w:shd w:val="clear" w:color="auto" w:fill="F3F8F5"/>'
                '<w:ind w:left="140" w:right="120"/>'
                '<w:spacing w:before="40" w:after="220" w:line="320" w:lineRule="auto"/>'
                "</w:pPr>"
            )
            runs = []
            for i, ln in enumerate(lines):
                if i > 0:
                    runs.append("<w:r><w:br/></w:r>")
                runs.append(_run_xml(ln, color="4B5E52", size_pt=9.5))
            self._body.append(f"<w:p>{ppr}{''.join(runs)}</w:p>")

    def add_date_divider(self, date_label: str) -> None:
        """添加居中日期分隔条（聊天记录按日分组）。"""
        self._body.append(
            "<w:p><w:pPr>"
            '<w:jc w:val="center"/>'
            '<w:shd w:val="clear" w:color="auto" w:fill="F2F4F3"/>'
            '<w:spacing w:before="200" w:after="120"/>'
            "</w:pPr>"
            + _run_xml(f"  {date_label}  ", bold=True, color="5A6B60", size_pt=9.5)
            + "</w:p>"
        )

    def add_item_header(
        self,
        author: str,
        time_text: str,
        *,
        badge: str = "",
        author_color: str = "18201B",
        border_top: bool = True,
    ) -> None:
        """添加单条动态/消息的标题行（作者 + 时间 + 可选标签）。"""
        bdr = (
            '<w:pBdr><w:top w:val="single" w:sz="4" w:space="8" w:color="E4EAE6"/></w:pBdr>'
            if border_top else ""
        )
        ppr = (
            f"<w:pPr>{bdr}"
            '<w:keepNext/>'
            '<w:spacing w:before="180" w:after="60"/>'
            "</w:pPr>"
        )
        runs = [_run_xml(author or "未知用户", bold=True, color=author_color, size_pt=11)]
        if time_text:
            runs.append(_run_xml(f"   {time_text}", color="7F8C84", size_pt=9))
        if badge:
            runs.append(_run_xml(f"   [{badge}]", color="07A150", size_pt=8.5))
        self._body.append(f"<w:p>{ppr}{''.join(runs)}</w:p>")

    def add_paragraph(
        self,
        text: str,
        *,
        color: str = "222824",
        size_pt: float = 10.5,
        bold: bool = False,
        italic: bool = False,
        indent_left: int = 0,
        space_before: int = 0,
        space_after: int = 80,
    ) -> None:
        """添加常规段落（保留内部换行）。"""
        clean = clean_xml_text(text)
        if not clean:
            return
        ind = f'<w:ind w:left="{indent_left}"/>' if indent_left else ""
        ppr = (
            f"<w:pPr>{ind}"
            f'<w:spacing w:before="{space_before}" w:after="{space_after}" '
            'w:line="320" w:lineRule="auto"/>'
            "</w:pPr>"
        )
        self._body.append(
            f"<w:p>{ppr}"
            + _run_xml(clean, bold=bold, italic=italic, color=color, size_pt=size_pt)
            + "</w:p>"
        )

    def add_quote_card(
        self,
        lines: Iterable[str],
        *,
        border_color: str = "07C160",
        fill_color: str = "F6F8F7",
        text_color: str = "3B4A41",
        size_pt: float = 9.5,
    ) -> None:
        """添加带左侧竖线和浅灰底纹的卡片块（转发链接/视频号/引用回复/互动区）。"""
        valid = [clean_xml_text(x) for x in lines if clean_xml_text(x).strip()]
        if not valid:
            return
        ppr = (
            "<w:pPr>"
            f'<w:pBdr><w:left w:val="single" w:sz="12" w:space="8" w:color="{_esc(border_color)}"/></w:pBdr>'
            f'<w:shd w:val="clear" w:color="auto" w:fill="{_esc(fill_color)}"/>'
            '<w:ind w:left="140" w:right="100"/>'
            '<w:spacing w:before="40" w:after="90" w:line="300" w:lineRule="auto"/>'
            "</w:pPr>"
        )
        runs = []
        for idx, ln in enumerate(valid):
            if idx > 0:
                runs.append("<w:r><w:br/></w:r>")
            runs.append(_run_xml(ln, color=text_color, size_pt=size_pt))
        self._body.append(f"<w:p>{ppr}{''.join(runs)}</w:p>")

    def add_rich_lines_box(
        self,
        items: Iterable[tuple[str, str]],
        *,
        fill_color: str = "F7F8FA",
        border_color: str = "D6DFE8",
        size_pt: float = 9.2,
    ) -> None:
        """添加互动框（每项为 (粗体前缀, 普通正文)，适用于朋友圈点赞与评论区）。"""
        rows = [(clean_xml_text(a), clean_xml_text(b)) for a, b in items if a or b]
        if not rows:
            return
        ppr = (
            "<w:pPr>"
            f'<w:pBdr><w:left w:val="single" w:sz="10" w:space="8" w:color="{_esc(border_color)}"/></w:pBdr>'
            f'<w:shd w:val="clear" w:color="auto" w:fill="{_esc(fill_color)}"/>'
            '<w:ind w:left="140" w:right="100"/>'
            '<w:spacing w:before="40" w:after="100" w:line="300" w:lineRule="auto"/>'
            "</w:pPr>"
        )
        runs: list[str] = []
        for idx, (prefix, body) in enumerate(rows):
            if idx > 0:
                runs.append("<w:r><w:br/></w:r>")
            if prefix:
                runs.append(_run_xml(prefix, bold=True, color="4B6285", size_pt=size_pt))
            if body:
                runs.append(_run_xml(body, color="2F3A34", size_pt=size_pt))
        self._body.append(f"<w:p>{ppr}{''.join(runs)}</w:p>")

    def _register_image(self, image_path: Path) -> tuple[str, int, int] | None:
        """校验并注册一张本地图片到 OOXML media 包，返回 (rId, px_w, px_h)。"""
        if self.embedded_images >= MAX_DOCX_IMAGES:
            self.skipped_images += 1
            return None
        try:
            if not image_path.is_file():
                return None
            if image_path.stat().st_size > MAX_SINGLE_IMAGE_BYTES:
                self.skipped_images += 1
                return None
            raw = image_path.read_bytes()
        except OSError:
            self.skipped_images += 1
            return None

        info = probe_image_bytes(raw)
        if info is None:
            raw_png = self._convert_to_png(image_path, raw)
            if raw_png:
                info = probe_image_bytes(raw_png)
                if info is not None:
                    raw = raw_png
            if info is None:
                self.skipped_images += 1
                try:
                    log.detailed(
                        "export",
                        f"docx 跳过非 PNG/JPEG/GIF 图片（无可用转码器）: {image_path.name}",
                    )
                except Exception:
                    pass
                return None

        ext, _mime, px_w, px_h = info
        rid = f"rId{self._next_rid}"
        self._next_rid += 1
        self.embedded_images += 1
        zip_name = f"media/image{self.embedded_images}.{ext}"
        self._media.append((zip_name, rid, raw))
        self._media_exts.add(ext)
        return (rid, px_w, px_h)

    @classmethod
    def _convert_to_png(cls, src: Path, raw: bytes) -> bytes | None:
        """优雅兼容 WEBP/HEIC/BMP 等非原生 OOXML 图片格式转 PNG。

        优先尝试可选依赖 Pillow（跨平台，未安装时不报错）；macOS 回退系统内置 sips；
        Windows 无 Pillow 且无 sips 时返回 None 由上层安全跳过，绝不崩坏文档。
        """
        raw_png = cls._convert_to_png_pillow(raw)
        if raw_png:
            return raw_png
        if platform.system() == "Darwin":
            return cls._convert_to_png_macos(src)
        return None

    @staticmethod
    def _convert_to_png_pillow(raw: bytes) -> bytes | None:
        try:
            import io
            from PIL import Image  # type: ignore
        except Exception:
            return None
        try:
            with Image.open(io.BytesIO(raw)) as img:
                out = io.BytesIO()
                img.save(out, format="PNG")
                return out.getvalue()
        except Exception:
            return None

    @staticmethod
    def _convert_to_png_macos(src: Path) -> bytes | None:
        try:
            with tempfile.TemporaryDirectory(prefix="siwx_docx_img_", ignore_cleanup_errors=True) as td:
                out_p = Path(td) / "img.png"
                r = subprocess.run(
                    ["sips", "-s", "format", "png", str(src), "--out", str(out_p)],
                    capture_output=True,
                    timeout=10,
                )
                if r.returncode == 0 and out_p.is_file():
                    return out_p.read_bytes()
        except Exception:
            return None
        return None

    def _drawing_run(self, rid: str, cx: int, cy: int, name: str) -> str:
        """构造 Word 标准内联图片 w:drawing XML。"""
        docpr_id = self._next_docpr
        self._next_docpr += 1
        safe_nm = _esc(name or f"Picture {docpr_id}")
        return (
            "<w:r><w:drawing>"
            '<wp:inline distT="0" distB="0" distL="0" distR="0">'
            f'<wp:extent cx="{cx}" cy="{cy}"/>'
            '<wp:effectExtent l="0" t="0" r="0" b="0"/>'
            f'<wp:docPr id="{docpr_id}" name="{safe_nm}"/>'
            "<wp:cNvGraphicFramePr>"
            '<a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" noChangeAspect="1"/>'
            "</wp:cNvGraphicFramePr>"
            '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            "<pic:nvPicPr>"
            f'<pic:cNvPr id="{docpr_id}" name="{safe_nm}"/>'
            "<pic:cNvPicPr/>"
            "</pic:nvPicPr>"
            "<pic:blipFill>"
            f'<a:blip r:embed="{rid}"/>'
            "<a:stretch><a:fillRect/></a:stretch>"
            "</pic:blipFill>"
            "<pic:spPr>"
            f'<a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            "</pic:spPr>"
            "</pic:pic>"
            "</a:graphicData>"
            "</a:graphic>"
            "</wp:inline>"
            "</w:drawing></w:r>"
        )

    def add_images(self, image_paths: Iterable[Path], *, single_max_w_cm: float = 13.8, single_max_h_cm: float = 11.0) -> int:
        """将 1 张或多张本地图片排版嵌入正文（单张大图 / 多图无边框 2~3 列网格）。"""
        registered: list[tuple[str, int, int, str]] = []
        for p in image_paths:
            reg = self._register_image(p)
            if reg is not None:
                rid, pw, ph = reg
                registered.append((rid, pw, ph, p.name))
        if not registered:
            return 0

        if len(registered) == 1:
            rid, pw, ph, nm = registered[0]
            cx, cy = _fit_emu(pw, ph, single_max_w_cm, single_max_h_cm)
            self._body.append(
                '<w:p><w:pPr><w:spacing w:before="60" w:after="100"/></w:pPr>'
                + self._drawing_run(rid, cx, cy, nm)
                + "</w:p>"
            )
            return 1

        # 2 张或 4 张用 2 列，其余用 3 列（类似朋友圈相册九宫格排版）
        cols = 2 if len(registered) in (2, 4) else 3
        cell_max_w = 7.4 if cols == 2 else 4.9
        cell_max_h = 6.2 if cols == 2 else 4.8
        cell_dxa = int(9200 // cols)

        grid_cols = "".join(f'<w:gridCol w:w="{cell_dxa}"/>' for _ in range(cols))
        rows_xml: list[str] = []
        for i in range(0, len(registered), cols):
            chunk = registered[i:i + cols]
            cells_xml: list[str] = []
            for j in range(cols):
                if j < len(chunk):
                    rid, pw, ph, nm = chunk[j]
                    cx, cy = _fit_emu(pw, ph, cell_max_w, cell_max_h)
                    p = (
                        '<w:p><w:pPr><w:jc w:val="center"/><w:spacing w:before="40" w:after="40"/></w:pPr>'
                        + self._drawing_run(rid, cx, cy, nm)
                        + "</w:p>"
                    )
                else:
                    p = '<w:p><w:pPr><w:spacing w:before="0" w:after="0"/></w:pPr></w:p>'
                cells_xml.append(
                    f'<w:tc><w:tcPr><w:tcW w:w="{cell_dxa}" w:type="dxa"/>'
                    '<w:vAlign w:val="center"/></w:tcPr>'
                    f"{p}</w:tc>"
                )
            rows_xml.append(f"<w:tr>{''.join(cells_xml)}</w:tr>")

        tbl = (
            "<w:tbl><w:tblPr>"
            '<w:tblW w:w="9200" w:type="dxa"/>'
            "<w:tblBorders>"
            '<w:top w:val="none"/><w:left w:val="none"/><w:bottom w:val="none"/>'
            '<w:right w:val="none"/><w:insideH w:val="none"/><w:insideV w:val="none"/>'
            "</w:tblBorders>"
            "<w:tblCellMar>"
            '<w:top w:w="40" w:type="dxa"/><w:left w:w="50" w:type="dxa"/>'
            '<w:bottom w:w="40" w:type="dxa"/><w:right w:w="50" w:type="dxa"/>'
            "</w:tblCellMar>"
            "</w:tblPr>"
            f"<w:tblGrid>{grid_cols}</w:tblGrid>"
            f"{''.join(rows_xml)}"
            "</w:tbl>"
            '<w:p><w:pPr><w:spacing w:before="0" w:after="60"/></w:pPr></w:p>'
        )
        self._body.append(tbl)
        return len(registered)

    def _content_types_xml(self) -> str:
        ext_defaults = [
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
            '<Default Extension="xml" ContentType="application/xml"/>',
        ]
        mime_map = {"png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif"}
        for ext in sorted(self._media_exts):
            if ext in mime_map:
                ext_defaults.append(f'<Default Extension="{ext}" ContentType="{mime_map[ext]}"/>')
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            + "".join(ext_defaults)
            + '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            + '<Override PartName="/word/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            + '<Override PartName="/word/footer1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
            + "</Types>"
        )

    @staticmethod
    def _root_rels_xml() -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>"
        )

    def _doc_rels_xml(self) -> str:
        rels = [
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>',
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" '
            'Target="footer1.xml"/>',
        ]
        for zip_name, rid, _data in self._media:
            rels.append(
                f'<Relationship Id="{rid}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                f'Target="{zip_name}"/>'
            )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(rels)
            + "</Relationships>"
        )

    @staticmethod
    def _styles_xml() -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:docDefaults><w:rPrDefault><w:rPr>"
            '<w:rFonts w:ascii="Microsoft YaHei" w:hAnsi="Microsoft YaHei" '
            'w:eastAsia="Microsoft YaHei" w:cs="Microsoft YaHei"/>'
            '<w:color w:val="222824"/>'
            '<w:sz w:val="21"/><w:szCs w:val="21"/>'
            "</w:rPr></w:rPrDefault>"
            '<w:pPrDefault><w:pPr><w:spacing w:after="80" w:line="300" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
            "</w:docDefaults>"
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
            '<w:name w:val="Normal"/>'
            "</w:style>"
            "</w:styles>"
        )

    @staticmethod
    def _footer_xml() -> str:
        """底部居中自动页码（第 X 页 / 共 Y 页）。"""
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:p><w:pPr><w:jc w:val="center"/></w:pPr>'
            '<w:r><w:rPr><w:color w:val="8C9991"/><w:sz w:val="17"/></w:rPr>'
            '<w:t xml:space="preserve">Stories in WX  ·  第 </w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:rPr><w:color w:val="8C9991"/><w:sz w:val="17"/></w:rPr><w:t>1</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            '<w:r><w:rPr><w:color w:val="8C9991"/><w:sz w:val="17"/></w:rPr>'
            '<w:t xml:space="preserve"> 页 / 共 </w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:instrText xml:space="preserve"> NUMPAGES </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:rPr><w:color w:val="8C9991"/><w:sz w:val="17"/></w:rPr><w:t>1</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            '<w:r><w:rPr><w:color w:val="8C9991"/><w:sz w:val="17"/></w:rPr>'
            '<w:t xml:space="preserve"> 页</w:t></w:r>'
            "</w:p></w:ftr>"
        )

    def _document_xml(self) -> str:
        body_inner = "".join(self._body) or '<w:p><w:r><w:t></w:t></w:r></w:p>'
        sect_pr = (
            "<w:sectPr>"
            '<w:footerReference w:type="default" r:id="rId2"/>'
            '<w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
            'w:header="708" w:footer="708" w:gutter="0"/>'
            "</w:sectPr>"
        )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document '
            'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
            f"<w:body>{body_inner}{sect_pr}</w:body>"
            "</w:document>"
        )

    def save(self, out_path: Path) -> Path:
        """原子写入标准 .docx 文件。"""
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(".docx.tmp")
        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("[Content_Types].xml", self._content_types_xml().encode("utf-8"))
                zf.writestr("_rels/.rels", self._root_rels_xml().encode("utf-8"))
                zf.writestr("word/_rels/document.xml.rels", self._doc_rels_xml().encode("utf-8"))
                zf.writestr("word/styles.xml", self._styles_xml().encode("utf-8"))
                zf.writestr("word/footer1.xml", self._footer_xml().encode("utf-8"))
                zf.writestr("word/document.xml", self._document_xml().encode("utf-8"))
                for zip_name, _rid, data in self._media:
                    zf.writestr(f"word/{zip_name}", data, compress_type=zipfile.ZIP_STORED)
            os.replace(tmp_path, out_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return out_path


def _prepare_print_html(html_doc: str, base_dir: Path | None) -> str:
    """净化打印用静态 HTML：去除脚本与 lazy 加载，注入本机文件目录 base href。"""
    safe = daily_render._sanitize_static_html(html_doc)
    safe = _LAZY_LOADING_RE.sub("", safe)
    if base_dir is not None:
        base_uri = base_dir.resolve().as_uri().rstrip("/") + "/"
        base_tag = f'<base href="{_esc(base_uri)}">'
        if re.search(r"<head\b[^>]*>", safe, re.I):
            safe = re.sub(r"(<head\b[^>]*>)", rf"\1{base_tag}", safe, count=1, flags=re.I)
        else:
            safe = f"<head>{base_tag}</head>" + safe
    return safe


def render_html_to_pdf(
    html_doc: str,
    out_pdf: Path,
    *,
    base_dir: Path | None = None,
    timeout: int = 180,
    progress: Callable[[str], None] | None = None,
) -> Path:
    """将纯静态打印版 HTML 通过本机无头 Chromium 输出为高质感 A4 PDF。"""
    if not html_doc:
        raise ValueError("PDF 源 HTML 内容为空")

    browser = daily_render.find_headless_browser()
    if not browser:
        raise RuntimeError(
            "未检测到本机 Chrome / Edge 浏览器，暂无法直接导出 PDF；"
            "请安装 Chrome 或 Edge 后重试，或改选 Word (.docx) / HTML 格式导出"
        )

    out_pdf = Path(out_pdf)
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    effective_base = base_dir or out_pdf.parent
    prepared = _prepare_print_html(html_doc, effective_base)

    # 根据文档体量自适应拉宽超时上限（超大记录多页排版需要更多时间）
    doc_mb = len(prepared.encode("utf-8")) / (1024 * 1024)
    eff_timeout = max(int(timeout or 180), min(600, int(90 + doc_mb * 25)))

    if progress:
        try:
            progress("正在调用本机浏览器排版生成 PDF…")
        except Exception:
            pass

    tmp_pdf = out_pdf.with_suffix(".pdf.tmp")
    with tempfile.TemporaryDirectory(prefix="siwx_pdf_", ignore_cleanup_errors=True) as td:
        tmp_html = Path(td) / "export_print.html"
        tmp_html.write_text(prepared, encoding="utf-8")

        # 优先使用现代 --no-pdf-header-footer，失败则降级 --print-to-pdf-no-header
        last_err = ""
        for header_flag in ("--no-pdf-header-footer", "--print-to-pdf-no-header"):
            try:
                tmp_pdf.unlink(missing_ok=True)
            except OSError:
                pass
            # 每次调用分配独立临时 --user-data-dir，避免与用户已打开的 Chrome/Edge 抢 Profile 锁
            with tempfile.TemporaryDirectory(prefix="siwx_chrome_", ignore_cleanup_errors=True) as chrome_dir:
                cmd = [
                    browser,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--disable-extensions",
                    "--no-first-run",
                    "--allow-file-access-from-files",
                    f"--user-data-dir={chrome_dir}",
                    header_flag,
                    f"--print-to-pdf={tmp_pdf}",
                    tmp_html.as_uri(),
                ]
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=eff_timeout,
                        **_no_window_kwargs(),
                    )
                except subprocess.TimeoutExpired as e:
                    raise RuntimeError(
                        "PDF 排版超时（数据量较大），建议缩小时间范围或改选 Word (.docx) / HTML 导出"
                    ) from e
                except OSError as e:
                    raise RuntimeError(f"调用浏览器生成 PDF 失败：{e}") from e

            if tmp_pdf.is_file() and tmp_pdf.stat().st_size > 128:
                head = tmp_pdf.read_bytes()[:5]
                if head == b"%PDF-":
                    os.replace(tmp_pdf, out_pdf)
                    return out_pdf
            last_err = (proc.stderr or proc.stdout or "").strip()[-240:]

        try:
            tmp_pdf.unlink(missing_ok=True)
        except OSError:
            pass
        log.warn("export", f"无头浏览器生成 PDF 失败: {last_err}")
        raise RuntimeError(
            "PDF 导出未产出有效文件，请检查本机 Chrome/Edge 状态或改选 Word (.docx) 导出"
        )
