"""微信收藏图片解析、本地 business/favorite 定位解密与 /api/fav/image 接口测试。"""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import struct
import zlib
from unittest import mock

from siwx import favorites, media, paths, server
from tests._base import IsolatedRootCase


def _make_png(w: int = 24, h: int = 18) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x40\xc0\x70" * w) for _ in range(h))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


class TestFavImages(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        favorites._FAV_IMG_PATH_CACHE.clear()
        self.account = "wxid_example_01"
        self.acc_dir = paths.out_root() / self.account
        self.fav_db = self.acc_dir / "favorite" / "favorite.db"
        self.fav_db.parent.mkdir(parents=True, exist_ok=True)

        self.full_png = _make_png(32, 24)
        self.thumb_png = _make_png(12, 10)
        self.full_md5 = hashlib.md5(self.full_png).hexdigest()
        self.thumb_md5 = hashlib.md5(self.thumb_png).hexdigest()

        xml = (
            "<favitem type='2'>"
            "<datalist count='1'>"
            "<dataitem datatype='2' dataid='deadbeef000011112222333344445555'>"
            "<datafmt>png</datafmt>"
            f"<fullmd5>{self.full_md5}</fullmd5>"
            f"<fullsize>{len(self.full_png)}</fullsize>"
            f"<thumbfullmd5>{self.thumb_md5}</thumbfullmd5>"
            f"<thumbfullsize>{len(self.thumb_png)}</thumbfullsize>"
            "</dataitem>"
            "</datalist>"
            "</favitem>"
        )
        with contextlib.closing(sqlite3.connect(self.fav_db)) as conn:
            conn.execute(
                "CREATE TABLE fav_db_item ("
                "local_id INTEGER PRIMARY KEY, server_id INTEGER, type INTEGER, "
                "update_time INTEGER, content TEXT, fromusr TEXT, realchatname TEXT, star INTEGER)"
            )
            conn.execute(
                "INSERT INTO fav_db_item VALUES (7, 100, 2, 1791785280, ?, 'wxid_example_01', '', 0)",
                (xml,),
            )
            conn.commit()

        # 构造模拟微信目录：cache 与 business/favorite/{data,thumb} 位于同一 wx_acc 下
        self.wx_acc = self.tmp / "wx_mock_acc"
        self.wx_cache = self.wx_acc / "cache"
        self.wx_cache.mkdir(parents=True, exist_ok=True)
        (self.wx_acc / "business" / "favorite" / "data" / "c8").mkdir(parents=True, exist_ok=True)
        (self.wx_acc / "business" / "favorite" / "thumb" / "68").mkdir(parents=True, exist_ok=True)

        # 模拟不透明 32 位 hex 文件名 + 加密包裹（通过 mock _decrypt_any 解回原图）
        self.enc_full = b"\x07\x08V2\x08\x07" + b"\x00" * 25 + self.full_png
        self.enc_thumb = b"\x07\x08V2\x08\x07" + b"\x00" * 25 + self.thumb_png
        (self.wx_acc / "business" / "favorite" / "data" / "c8" / ("a1" * 16)).write_bytes(self.enc_full)
        (self.wx_acc / "business" / "favorite" / "thumb" / "68" / ("b2" * 16)).write_bytes(self.enc_thumb)

    def tearDown(self):
        favorites._FAV_IMG_PATH_CACHE.clear()
        super().tearDown()

    def test_list_and_image_endpoint_decrypts_by_size_and_md5(self):
        def _fake_decrypt(raw, _acc):
            if raw == self.enc_full:
                return self.full_png, "image/png"
            if raw == self.enc_thumb:
                return self.thumb_png, "image/png"
            return None

        client = server.app.test_client()
        lst = client.get(f"/api/fav/list?account={self.account}").get_json()
        self.assertTrue(lst["ok"])
        self.assertEqual(len(lst["items"]), 1)
        imgs = lst["items"][0]["images"]
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0]["md5"], self.full_md5)
        self.assertEqual(imgs[0]["size"], len(self.full_png))

        with mock.patch.object(media, "_wechat_cache_roots", return_value=[self.wx_cache]):
            with mock.patch.object(media, "_decrypt_any", side_effect=_fake_decrypt):
                # 1. 原图命中
                r = client.get(
                    f"/api/fav/image?account={self.account}&md5={self.full_md5}"
                    f"&size={len(self.full_png)}&thumb_md5={self.thumb_md5}&thumb_size={len(self.thumb_png)}"
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.mimetype, "image/png")
                self.assertEqual(r.data, self.full_png)

                # 2. 原图文件缺失时自动降级返回缩略图
                (self.wx_acc / "business" / "favorite" / "data" / "c8" / ("a1" * 16)).unlink()
                favorites._FAV_IMG_PATH_CACHE.clear()
                r2 = client.get(
                    f"/api/fav/image?account={self.account}&md5={self.full_md5}"
                    f"&size={len(self.full_png)}&thumb_md5={self.thumb_md5}&thumb_size={len(self.thumb_png)}"
                )
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.data, self.thumb_png)

                # 3. HTML 导出自动内嵌 base64 图片
                html_resp = client.get(f"/api/fav/export?account={self.account}&format=html")
                self.assertEqual(html_resp.status_code, 200)
                self.assertIn(b"data:image/png;base64,", html_resp.data)


if __name__ == "__main__":
    unittest.main()
