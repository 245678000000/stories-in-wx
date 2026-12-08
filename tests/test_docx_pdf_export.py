"""Word (.docx) 与 PDF (.pdf) 导出引擎测试（覆盖朋友圈导出与聊天记录导出）。"""
from __future__ import annotations

import contextlib
import sqlite3
import struct
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from siwx import api_export, doc_export, exporter, sns_export


def _make_png(width: int = 16, height: int = 12) -> bytes:
    """构造最小合法无损 PNG 字节流（零外部依赖）。"""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + (b"\x20\xa0\x60" * width) for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _assert_valid_docx(tc: unittest.TestCase, docx_path: Path, *, expected_images: int = 0) -> str:
    """严格校验 .docx ZIP 包结构、全部 XML 合法性与图片关系一致性，返回 document.xml 文本。"""
    tc.assertTrue(docx_path.is_file(), f"docx 文件未生成: {docx_path}")
    with zipfile.ZipFile(docx_path, "r") as zf:
        names = set(zf.namelist())
        for req in (
            "[Content_Types].xml",
            "_rels/.rels",
            "word/_rels/document.xml.rels",
            "word/styles.xml",
            "word/footer1.xml",
            "word/document.xml",
        ):
            tc.assertIn(req, names, f"docx 缺少必要部件: {req}")
            ET.fromstring(zf.read(req))

        doc_xml = zf.read("word/document.xml").decode("utf-8")
        rels_xml = zf.read("word/_rels/document.xml.rels").decode("utf-8")
        media_files = [n for n in names if n.startswith("word/media/")]
        tc.assertEqual(len(media_files), expected_images)
        for mf in media_files:
            rel_target = mf[len("word/"):]
            tc.assertIn(f'Target="{rel_target}"', rels_xml)
        return doc_xml


class TestDocxBuilder(unittest.TestCase):
    def test_docx_builder_sanitizes_control_chars_and_embeds_grid_images(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            imgs = []
            for i in range(3):
                p = root / f"p{i}.png"
                p.write_bytes(_make_png(120 + i * 20, 90))
                imgs.append(p)

            doc = doc_export.DocxBuilder(title="测试标题\x00\x0b\x1b")
            doc.add_header_banner("测试标题\x00\x0b", ["第一行摘要", "第二行摘要"])
            doc.add_date_divider("2026-12-08")
            doc.add_item_header("测试作者", "2026-12-08 20:00:00", badge="文本")
            doc.add_paragraph("第一段\n包含非法控制符\x00\x08和换行")
            doc.add_quote_card(["引用内容行 1", "引用内容行 2"])
            doc.add_images(imgs)
            doc.add_rich_lines_box([("赞（2）：", "小明、小红"), ("小明：", "太赞了")])

            out = root / "sample.docx"
            doc.save(out)

            xml_text = _assert_valid_docx(self, out, expected_images=3)
            self.assertIn("测试标题", xml_text)
            self.assertIn("包含非法控制符和换行", xml_text)
            self.assertIn("w:tbl", xml_text)
            self.assertIn("小明、小红", xml_text)

    def test_probe_image_png_and_gif(self):
        info = doc_export.probe_image_bytes(_make_png(320, 240))
        self.assertEqual(info, ("png", "image/png", 320, 240))
        gif = b"GIF89a" + struct.pack("<HH", 64, 48) + b"\x00" * 20
        self.assertEqual(doc_export.probe_image_bytes(gif), ("gif", "image/gif", 64, 48))


class TestSnsDocxAndPdfExport(unittest.TestCase):
    def _sample_feeds(self):
        return [
            {
                "tid": "1001",
                "id": "1001",
                "ts": 1765195200,
                "user_name": "friend_a",
                "_author_display": "测试好友A",
                "content_desc": "今天去公园散步[微笑]\n天气真好！",
                "content_kind": "image",
                "private": False,
                "location": {"name": "滨江公园", "address": "滨江大道1号"},
                "card": {
                    "kind": "link",
                    "title": "周末游记",
                    "description": "危险链接测试",
                    "url": "javascript:alert(1)",
                    "source": "测试号",
                },
                "medias": [
                    {"type": 2, "url": "https://example.qpic.cn/a.jpg", "width": 800, "height": 600},
                    {"type": 6, "url": "https://example.video.qq.com/v.mp4"},
                ],
                "likes": [{"username": "friend_b", "nickname": "好友B", "create_time": 1765195300}],
                "comments": [
                    {
                        "username": "friend_b",
                        "nickname": "好友B",
                        "content": "拍得真不错！",
                        "create_time": 1765195400,
                        "ref_username": "",
                        "emojis": [],
                        "images": [],
                    }
                ],
            }
        ]

    def test_formats_registered(self):
        self.assertIn("docx", sns_export.FORMATS)
        self.assertIn("pdf", sns_export.FORMATS)
        fmts = {f["fmt"] for f in api_export.BUILTIN_FORMATS}
        self.assertIn("docx", fmts)
        self.assertIn("pdf", fmts)

    def test_sns_write_docx_with_embedded_media_and_safe_card(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            media_dir = out_dir / "media"
            media_dir.mkdir()
            (media_dir / "photo1.png").write_bytes(_make_png(200, 150))

            feeds = self._sample_feeds()
            media_map = {("1001", 0, ""): "media/photo1.png", ("1001", 1, ""): "media/clip.mp4"}
            docx_path = out_dir / "demo_sns.docx"
            n = sns_export._write_docx(docx_path, feeds, media_map, {"exportedAt": "2026-12-08 21:00:00"})

            self.assertEqual(n, 1)
            xml_text = _assert_valid_docx(self, docx_path, expected_images=1)
            self.assertIn("测试好友A", xml_text)
            self.assertIn("今天去公园散步", xml_text)
            self.assertIn("滨江公园", xml_text)
            self.assertIn("好友B", xml_text)
            self.assertIn("拍得真不错", xml_text)
            self.assertNotIn("javascript:alert(1)", xml_text)

    def test_sns_write_pdf_html_and_render_hook(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            media_dir = out_dir / "media"
            media_dir.mkdir()
            (media_dir / "photo1.png").write_bytes(_make_png(200, 150))

            feeds = self._sample_feeds()
            media_map = {("1001", 0, ""): "media/photo1.png"}
            pdf_path = out_dir / "demo_sns.pdf"

            captured = {}

            def _fake_render(html_doc, out_pdf, **kwargs):
                captured["html"] = html_doc
                captured["base_dir"] = kwargs.get("base_dir")
                out_pdf.write_bytes(b"%PDF-1.4\n%fake\n")
                return out_pdf

            with mock.patch.object(doc_export, "render_html_to_pdf", side_effect=_fake_render):
                n = sns_export._write_pdf(pdf_path, feeds, media_map, {"exportedAt": "2026-12-08 21:00:00"})

            self.assertEqual(n, 1)
            self.assertTrue(pdf_path.is_file())
            self.assertEqual(captured["base_dir"], out_dir)
            self.assertIn("测试好友A", captured["html"])
            self.assertIn("media/photo1.png", captured["html"])
            self.assertIn("赞（1）", captured["html"])
            self.assertNotIn("javascript:alert(1)", captured["html"])
            self.assertNotIn('loading="lazy"', captured["html"])


class TestChatDocxAndPdfExport(unittest.TestCase):
    def _mock_stream(self):
        return [
            {
                "localId": 1,
                "createTime": 1765195200,
                "localType": 10000,
                "typeName": "系统",
                "isSend": False,
                "senderUsername": "",
                "senderDisplayName": "",
                "content": "你们已经成为好友",
            },
            {
                "localId": 2,
                "createTime": 1765195260,
                "localType": 1,
                "typeName": "文本",
                "isSend": False,
                "senderUsername": "wxid_peer",
                "senderDisplayName": "朋友甲",
                "content": "周末去爬山吗？",
                "quote": {"displayName": "我", "content": "最近想出去走走"},
            },
            {
                "localId": 3,
                "createTime": 1765195320,
                "localType": 3,
                "typeName": "图片",
                "isSend": True,
                "senderUsername": "wxid_me",
                "senderDisplayName": "我",
                "content": "[图片]",
                "md5": "abc123",
                "mediaFile": "media/pic.png",
            },
        ]

    def test_chat_write_docx_and_pdf_batch(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            (out_dir / "media").mkdir()
            (out_dir / "media" / "pic.png").write_bytes(_make_png(160, 120))
            session = {
                "wxid": "wxid_peer",
                "displayName": "朋友甲",
                "isGroup": False,
                "messageCount": 3,
                "firstTimestamp": 1765195200,
                "lastTimestamp": 1765195320,
            }

            docx_path = out_dir / "chat.docx"
            pdf_path = out_dir / "chat.pdf"
            sample_msgs = self._mock_stream()

            with mock.patch.object(exporter, "message_stream", side_effect=lambda *a, **kw: (dict(m) for m in sample_msgs)):
                with mock.patch.object(exporter, "_attach_media", side_effect=lambda m, mm: None):
                    n_docx = exporter._write_docx_batch(
                        docx_path, session, out_dir, "wxid_peer", None, None, "wxid_me", {}, {"k": "media/pic.png"}, None
                    )

            self.assertEqual(n_docx, 3)
            xml_text = _assert_valid_docx(self, docx_path, expected_images=1)
            self.assertIn("朋友甲", xml_text)
            self.assertIn("周末去爬山吗", xml_text)
            self.assertIn("最近想出去走走", xml_text)

            captured_pdf_html = {}

            def _fake_pdf(html_doc, out_pdf, **kwargs):
                captured_pdf_html["html"] = html_doc
                out_pdf.write_bytes(b"%PDF-1.4\n%chat\n")
                return out_pdf

            with mock.patch.object(exporter, "message_stream", side_effect=lambda *a, **kw: (dict(m) for m in sample_msgs)):
                with mock.patch.object(exporter, "_attach_media", side_effect=lambda m, mm: None):
                    with mock.patch.object(doc_export, "render_html_to_pdf", side_effect=_fake_pdf):
                        n_pdf = exporter._write_pdf_batch(
                            pdf_path, session, out_dir, "wxid_peer", None, None, "wxid_me", {}, {"k": "media/pic.png"}, None
                        )

            self.assertEqual(n_pdf, 3)
            self.assertTrue(pdf_path.is_file())
            self.assertIn("周末去爬山吗", captured_pdf_html["html"])
            self.assertIn("media/pic.png", captured_pdf_html["html"])


if __name__ == "__main__":
    unittest.main()
