"""朋友圈永久留档监控测试（模拟「仅三天可见过期 / 对方删圈」全生命周期）。"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from siwx import paths, server, sns_archive, sns_cdn, sns_export
from tests._base import IsolatedRootCase


def _make_sns_xml(post_id: str, username: str, desc: str, *, create_time: int = 1754821555,
                  img_url: str = "") -> bytes:
    media_xml = ""
    if img_url:
        media_xml = (
            "<mediaList><media>"
            "<id>1</id><type>2</type><size width='400' height='300' totalSize='100'/>"
            f'<url type="1" md5="{"a" * 32}" token="tok1" key="123">{img_url}</url>'
            "</media></mediaList>"
        )
    xml = (
        f"<SnsDataItem><TimelineObject><id>{post_id}</id><username>{username}</username>"
        f"<createTime>{create_time}</createTime>"
        f"<contentDesc>{desc}</contentDesc>"
        f"<ContentObject><type>{2 if img_url else 1}</type>{media_xml}</ContentObject>"
        "</TimelineObject></SnsDataItem>"
    )
    return xml.encode("utf-8")


def _make_png() -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 12, 12, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x10\xb0\x50" * 12) for _ in range(12))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _create_sns_db(db_path: Path, rows: list[tuple[int, str, bytes]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS SnsTimeLine ("
            "tid INTEGER PRIMARY KEY, user_name TEXT, content BLOB)"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO SnsTimeLine(tid, user_name, content) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()


class TestSnsArchive(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp
        self.account = "wxid_example_01"
        self.acc_dir = paths.out_root() / self.account
        self.sns_db = self.acc_dir / "sns" / "sns.db"

        # 使用合法微信有符号 tid（与 sns.sns_id_to_seconds 编码一致）
        self.tid_a1 = -3726233932341759299
        self.tid_a2 = -3726233932341759298
        self.tid_b1 = -3726233932341759297
        self.img_url = "https://mmsns.qpic.cn/mmsns/demo_token_img_001/0"

        _create_sns_db(self.sns_db, [
            (self.tid_a1, "friend_a", _make_sns_xml("1", "friend_a", "三天可见的第一条珍贵动态", img_url=self.img_url)),
            (self.tid_a2, "friend_a", _make_sns_xml("2", "friend_a", "今天去海边看日落")),
            (self.tid_b1, "friend_b", _make_sns_xml("3", "friend_b", "路人好友的普通动态")),
        ])

    def tearDown(self):
        super().tearDown()

    def test_archive_retains_expired_posts_and_merges_api_and_export(self):
        # 1. 开启只监控 friend_a
        sns_archive.save_config(self.account, {
            "enabled": True,
            "mode": "selected",
            "targets": ["friend_a"],
            "auto_media": False,
        })
        r1 = sns_archive.sync_account(self.account, notify=False, spawn_media=False)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["added"], 2)

        st1 = sns_archive.get_status(self.account)
        self.assertEqual(st1["stats"]["total_posts"], 2)
        self.assertEqual(st1["stats"]["missing_posts"], 0)
        self.assertIn("friend_a", st1["stats"]["by_user"])
        self.assertNotIn("friend_b", st1["stats"]["by_user"])

        # 2. 模拟 3 天后：tid_a1 从微信 sns.db 中过期消失；tid_a2 收到新互动文本变长
        with contextlib.closing(sqlite3.connect(self.sns_db)) as conn:
            conn.execute("DELETE FROM SnsTimeLine WHERE tid = ?", (self.tid_a1,))
            conn.execute(
                "UPDATE SnsTimeLine SET content = ? WHERE tid = ?",
                (_make_sns_xml("2", "friend_a", "今天去海边看日落（附补充评论）"), self.tid_a2),
            )
            conn.commit()

        r2 = sns_archive.sync_account(self.account, notify=False, spawn_media=False)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["marked_missing"], 1)
        self.assertEqual(r2["updated"], 1)

        st2 = sns_archive.get_status(self.account)
        self.assertEqual(st2["stats"]["total_posts"], 2)
        self.assertEqual(st2["stats"]["missing_posts"], 1)

        # 3. 写入永久归档媒体，校验 /api/sns/media 在断网时仍离线秒返
        arch_media = sns_archive.archive_media_dir(self.account)
        cached_img = sns_cdn.cached_path(arch_media, self.img_url, "png")
        cached_img.write_bytes(_make_png())

        client = server.app.test_client()

        # 时间线自动合流：tid_a1 虽然已从 sns.db 删除，但仍可见且标出 missing_from_live=True
        tl = client.get(f"/api/sns/timeline?account={self.account}&username=friend_a").get_json()
        tids = [int(p["tid"]) for p in tl["timeline"]]
        self.assertIn(self.tid_a1, tids)
        self.assertIn(self.tid_a2, tids)
        p_a1 = next(p for p in tl["timeline"] if int(p["tid"]) == self.tid_a1)
        self.assertTrue(p_a1["archived"])
        self.assertTrue(p_a1["missing_from_live"])
        self.assertIn("三天可见的第一条珍贵动态", p_a1["content_desc"])

        # only_archived=1 只返回归档库里的动态（不含未监控的 friend_b）
        tl_arch = client.get(f"/api/sns/timeline?account={self.account}&only_archived=1").get_json()
        self.assertEqual(len(tl_arch["timeline"]), 2)
        self.assertTrue(all(p["user_name"] == "friend_a" for p in tl_arch["timeline"]))

        # /detail 回退读取已过期动态
        det = client.get(f"/api/sns/detail?account={self.account}&tid={self.tid_a1}").get_json()
        self.assertEqual(int(det["post"]["tid"]), self.tid_a1)
        self.assertTrue(det["post"]["missing_from_live"])

        # /friends 合并计数：friend_a 原库只剩 1 条，但合并归档已过期 1 条后总计为 2
        fr = client.get(f"/api/sns/friends?account={self.account}").get_json()
        fa = next(x for x in fr["friends"] if x["username"] == "friend_a")
        self.assertEqual(fa["count"], 2)
        self.assertEqual(fa["missing_count"], 1)

        # /media 离线直返永久归档图片，即使 fetch_media 不可用也不失败
        with mock.patch.object(sns_cdn, "fetch_media", side_effect=AssertionError("不应访问外网 CDN")):
            mresp = client.get(f"/api/sns/media?account={self.account}&url={self.img_url}")
            self.assertEqual(mresp.status_code, 200)
            self.assertEqual(mresp.headers.get("X-SIWX-SNS-Archived"), "1")
            self.assertTrue(mresp.data.startswith(b"\x89PNG"))

        # 4. 导出融合：导出 friend_a 的 Word 文档（含原图），同时涵盖已过期动态与归档图片
        with mock.patch.object(sns_cdn, "fetch_media", side_effect=AssertionError("导出应优先复用永久归档图片")):
            exp_res = sns_export.run_sns_export(
                self.sns_db,
                self.account,
                fmt="docx",
                export_root=self.root / "exports",
                usernames=["friend_a"],
                want_media=True,
            )
        self.assertTrue(exp_res["ok"])
        self.assertEqual(exp_res["count"], 2)
        with zipfile.ZipFile(exp_res["file"], "r") as zf:
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            self.assertIn("三天可见的第一条珍贵动态", doc_xml)
            self.assertIn("今天去海边看日落", doc_xml)
            self.assertTrue(any(n.startswith("word/media/") for n in zf.namelist()))

    def test_toggle_target_endpoint(self):
        client = server.app.test_client()
        with mock.patch.object(sns_archive, "start_media_backfill_async", return_value=False):
            r1 = client.post(
                "/api/sns/archive/toggle-target",
                json={"account": self.account, "username": "friend_a"},
            ).get_json()
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["added"])
        self.assertTrue(r1["config"]["enabled"])
        self.assertIn("friend_a", r1["config"]["targets"])
        self.assertEqual(r1["stats"]["total_posts"], 2)

        r2 = client.post(
            "/api/sns/archive/toggle-target",
            json={"account": self.account, "username": "friend_a"},
        ).get_json()
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["added"])
        self.assertNotIn("friend_a", r2["config"]["targets"])
        # 取消监控后，此前已经永久留档的动态绝对不会丢失
        self.assertEqual(r2["stats"]["total_posts"], 2)


if __name__ == "__main__":
    unittest.main()
