"""微信 4.x 合并转发（Rec 目录图片/视频/文件 + 连续同发送者视频防误吞）单元测试。"""
from __future__ import annotations

import hashlib
import unittest
from pathlib import Path
from unittest import mock

from siwx import api_chat, media, server
from tests._base import IsolatedRootCase


class TestRecordMedia(IsolatedRootCase):
    """验证 Rec 目录解析、合并转发防误吞与 /api/chat/media/rec/* 端点。"""

    def setUp(self):
        super().setUp()
        self.client = server.app.test_client()
        self.acc = "wxid_demo_a"
        self.chat = "123456789@chatroom"
        self.rec_id = "3b67f09c5df67223"
        # 构造模拟的微信缓存根与 msg/attach/<md5(chat)>/2026-12/Rec/<rec_id>/
        self.wx_root = self.tmp / "fake_wechat_root"
        self.cache_root = self.wx_root / "cache"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        chat_md5 = hashlib.md5(self.chat.encode("utf-8")).hexdigest()
        self.rec_dir = self.wx_root / "msg" / "attach" / chat_md5 / "2026-12" / "Rec" / self.rec_id
        (self.rec_dir / "Img").mkdir(parents=True, exist_ok=True)
        (self.rec_dir / "V").mkdir(parents=True, exist_ok=True)
        (self.rec_dir / "F" / "3").mkdir(parents=True, exist_ok=True)

        # 写入真实 JPEG 头作为缩略图、明文 MP4、附件 PDF
        self.jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64 + b"\xff\xd9"
        self.mp4_bytes = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128
        (self.rec_dir / "Img" / "0_t").write_bytes(self.jpeg_bytes)
        (self.rec_dir / "Img" / "1_t").write_bytes(self.jpeg_bytes)
        (self.rec_dir / "Img" / "2_t").write_bytes(self.jpeg_bytes)
        (self.rec_dir / "V" / "1.mp4").write_bytes(self.mp4_bytes)
        (self.rec_dir / "F" / "3" / "demo_report.pdf").write_bytes(b"%PDF-1.4 demo")

    def test_extract_rec_dir_id_from_packed_info(self):
        packed = b"\x08\xc4\x1a\x10\x02J\x12\n\x103b67f09c5df67223X\x00"
        self.assertEqual(media.extract_rec_dir_id(packed), "3b67f09c5df67223")
        self.assertEqual(media.extract_rec_dir_id(b"\x08\x01"), "")
        self.assertEqual(media.extract_rec_dir_id(None), "")

    def test_consecutive_videos_not_collapsed_and_inventory_attached(self):
        xml = """<msg><appmsg><type>19</type><title>测试聊天记录</title>
        <recorditem><![CDATA[<recordinfo><datalist count="4">
          <dataitem datatype="4" dataid="aaa111">
            <sourcename>群友甲</sourcename><sourcetime>2026-12-09 18:48:36</sourcetime>
            <duration>500</duration><datasize>38825045</datasize><fromnewmsgid>1001</fromnewmsgid>
          </dataitem>
          <dataitem datatype="4" dataid="bbb222">
            <sourcename>群友甲</sourcename><sourcetime>2026-12-09 18:48:37</sourcetime>
            <duration>2300</duration><datasize>232432607</datasize><fromnewmsgid>1002</fromnewmsgid>
          </dataitem>
          <dataitem datatype="4" dataid="ccc333">
            <sourcename>群友甲</sourcename><sourcetime>2026-12-09 18:48:37</sourcetime>
            <duration>376</duration><datasize>30718480</datasize><fromnewmsgid>1003</fromnewmsgid>
          </dataitem>
          <dataitem datatype="8" dataid="ddd444">
            <sourcename>群友甲</sourcename><sourcetime>2026-12-09 18:49:00</sourcetime>
            <datatitle>demo_report.pdf</datatitle><datasize>13</datasize><datafmt>pdf</datafmt>
          </dataitem>
        </datalist></recordinfo>]]></recorditem></appmsg></msg>"""
        packed = b"\x08\xc4\x1a\x10\x02J\x12\n\x103b67f09c5df67223X\x00"
        with mock.patch.object(media, "_wechat_cache_roots", return_value=[self.cache_root]):
            _q, _l, rec, _c = api_chat.parse_quote_or_link(
                49, xml, local_id=2100, ts=1796815120,
                packed=packed, account=self.acc, chat=self.chat,
            )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["count"], 4)
        self.assertEqual(rec["recId"], self.rec_id)
        items = rec["items"]
        self.assertEqual([it["recIdx"] for it in items], [0, 1, 2, 3])
        self.assertEqual([it["video"]["duration"] for it in items[:3]], [500, 2300, 376])
        self.assertTrue(all(it.get("hasRecImg") for it in items[:3]))
        self.assertEqual([it.get("videoCached") for it in items[:3]], [False, True, False])
        self.assertEqual(items[3].get("recFileName"), "demo_report.pdf")

    def test_rec_media_http_endpoints_and_guards(self):
        qs = f"account={self.acc}&chat={self.chat}&rec_id={self.rec_id}&ts=1796815120"
        with mock.patch.object(media, "_wechat_cache_roots", return_value=[self.cache_root]):
            # 缩略图解密接口
            r_img = self.client.get(f"/api/chat/media/rec/image?{qs}&idx=0&thumb=1")
            self.assertEqual(r_img.status_code, 200)
            self.assertEqual(r_img.mimetype, "image/jpeg")
            self.assertEqual(r_img.data, self.jpeg_bytes)

            # 已缓存视频接口（支持播放与 Range）
            r_vid = self.client.get(f"/api/chat/media/rec/video?{qs}&idx=1")
            self.assertEqual(r_vid.status_code, 200)
            self.assertEqual(r_vid.mimetype, "video/mp4")
            self.assertEqual(r_vid.data, self.mp4_bytes)
            r_vid.close()

            # 未缓存视频返回明确 404
            r_miss = self.client.get(f"/api/chat/media/rec/video?{qs}&idx=0")
            self.assertEqual(r_miss.status_code, 404)

            # 文件下载接口
            r_file = self.client.get(f"/api/chat/media/rec/file?{qs}&idx=3")
            self.assertEqual(r_file.status_code, 200)
            self.assertEqual(r_file.data, b"%PDF-1.4 demo")
            r_file.close()

            # 非法 rec_id（路径穿越拦截）
            r_bad = self.client.get(f"/api/chat/media/rec/image?account={self.acc}&chat={self.chat}&rec_id=../../etc/passwd&idx=0")
            self.assertEqual(r_bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
