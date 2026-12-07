"""电影级七幕年度报告（siwx.annual_wrapped）单元测试。"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from siwx import annual, annual_wrapped, stats


def _make_fake_account(root: Path, account: str = "wxid_owner_1234") -> Path:
    """在临时目录构造一个最小可运行的微信 4.x 解密账号库用于端到端年报测试。"""
    acc = root / account
    (acc / "contact").mkdir(parents=True)
    (acc / "message").mkdir(parents=True)

    # 1. 构造 contact.db
    c_conn = sqlite3.connect(acc / "contact" / "contact.db")
    c_conn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, nick_name TEXT, remark TEXT, alias TEXT)"
    )
    c_conn.executemany(
        "INSERT INTO contact VALUES (?, ?, ?, ?)",
        [
            (account, "本人测试", "", "owner"),
            ("wxid_alice", "Alice", "阿丽", "alice"),
            ("wxid_bob", "Bob", "", "bob"),
            ("10086@chatroom", "周末局群", "", ""),
        ],
    )
    c_conn.commit()
    c_conn.close()

    # 2. 构造 message_0.db（含 Name2Id 与多张 Msg_<md5> 会话表）
    m_conn = sqlite3.connect(acc / "message" / "message_0.db")
    m_conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
    m_conn.executemany(
        "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
        [
            (1, account),
            (2, "wxid_alice"),
            (3, "wxid_bob"),
            (4, "10086@chatroom"),
        ],
    )

    def _create_msg_table(chat: str) -> str:
        tname = "Msg_" + hashlib.md5(chat.encode("utf-8")).hexdigest()
        m_conn.execute(
            f"CREATE TABLE [{tname}] ("
            "local_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "local_type INTEGER, create_time INTEGER, origin_source INTEGER, "
            "real_sender_id INTEGER, message_content TEXT)"
        )
        return tname

    t_alice = _create_msg_table("wxid_alice")
    t_bob = _create_msg_table("wxid_bob")
    t_grp = _create_msg_table("10086@chatroom")

    def _ts(m: int, d: int, h: int, mi: int = 0, sec: int = 0) -> int:
        return int(_dt.datetime(2025, m, d, h, mi, sec).timestamp())

    # 私聊 Alice：包含文本、口头禅、微信小黄脸、Unicode Emoji、语音、通话、凌晨熬夜、沉睡回温表情
    alice_rows = [
        (1, _ts(1, 5, 2, 15, 0), 2, 2, "还没睡呀"),
        (1, _ts(1, 5, 2, 15, 10), 1, 1, "真的假的[旺柴]😂"),
        (1, _ts(1, 5, 2, 16, 0), 1, 1, "真的假的"),
        (34, _ts(1, 6, 14, 0, 0), 1, 1, '<msg><voicemsg voicelength="18000" /></msg>'),
        (34, _ts(1, 6, 14, 2, 0), 2, 2, '<msg><voicemsg voicelength="9000" /></msg>'),
        (50, _ts(2, 14, 21, 0, 0), 1, 1, "视频通话 通话时长 12:34"),
        (3, _ts(2, 14, 21, 30, 0), 1, 1, "img_placeholder"),
        (47, _ts(2, 14, 21, 31, 0), 1, 1, "sticker_placeholder"),
        # 间隔 60 天再次使用 [旺柴] 触发「沉睡回温」
        (1, _ts(4, 10, 15, 0, 0), 2, 2, "出来吃饭"),
        (1, _ts(4, 10, 15, 0, 20), 1, 1, "好的马上[旺柴]"),
        (1, _ts(4, 10, 15, 1, 0), 1, 1, "真的假的"),
    ]
    m_conn.executemany(
        f"INSERT INTO [{t_alice}] (local_type, create_time, origin_source, real_sender_id, message_content) "
        "VALUES (?, ?, ?, ?, ?)",
        alice_rows,
    )

    # 私聊 Bob（3 月主场）
    bob_rows = [
        (1, _ts(3, 1, 10, 0, 0), 2, 3, "项目进展怎样"),
        (1, _ts(3, 1, 10, 0, 30), 1, 1, "已经搞定啦"),
        (1, _ts(3, 2, 10, 5, 0), 2, 3, "太强了"),
        (1, _ts(3, 2, 10, 5, 15), 1, 1, "小意思[破涕为笑]"),
    ]
    m_conn.executemany(
        f"INSERT INTO [{t_bob}] (local_type, create_time, origin_source, real_sender_id, message_content) "
        "VALUES (?, ?, ?, ?, ?)",
        bob_rows,
    )

    # 群聊发言
    grp_rows = [
        (1, _ts(5, 1, 19, 0, 0), 1, 1, f"{account}:\n大家节日快乐"),
        (1, _ts(5, 1, 19, 1, 0), 2, 2, "wxid_alice:\n同乐同乐"),
    ]
    m_conn.executemany(
        f"INSERT INTO [{t_grp}] (local_type, create_time, origin_source, real_sender_id, message_content) "
        "VALUES (?, ?, ?, ?, ?)",
        grp_rows,
    )

    m_conn.commit()
    m_conn.close()
    return acc


class TestAnnualWrapped(unittest.TestCase):
    def test_pure_helpers(self):
        """校验名著折算、时段人格、键盘敲击累加与连续天数。"""
        bm = annual_wrapped._book_metaphor(850_000)
        self.assertIn("红楼梦", bm["book_title"])
        self.assertGreater(bm["a4_pages"], 400)

        p_night = annual_wrapped._time_persona(2, 25.0, 60.0)
        self.assertEqual(p_night["title"], "凌晨电波")
        p_aft = annual_wrapped._time_persona(15, 2.0, 20.0)
        self.assertEqual(p_aft["title"], "午后电台")

        keys: dict[str, int] = {}
        annual_wrapped._accumulate_keystrokes("你好World", keys)
        self.assertEqual(keys["ENTER"], 1)
        self.assertGreater(keys["N"], 0)
        self.assertGreater(keys["W"], 0)
        self.assertGreater(keys["SPACE"], 0)

        streak = annual_wrapped._longest_streak_days({"2025-01-01", "2025-01-02", "2025-01-03", "2025-01-08"})
        self.assertEqual(streak["days"], 3)
        self.assertEqual(streak["start"], "2025-01-01")
        self.assertEqual(streak["end"], "2025-01-03")

    def test_cache_valid_rules(self):
        """校验签名一致、往年封存与当年软防抖 TTL 三条缓存规则。"""
        sig_a = (("message_0.db", 100, 1),)
        sig_b = (("message_0.db", 200, 2),)
        cur_y = _dt.date.today().year
        self.assertTrue(annual_wrapped._cache_valid(sig_a, sig_a, cur_y, 0.0))
        # 往年封存：即使文件签名变化也直接复用
        self.assertTrue(annual_wrapped._cache_valid(sig_a, sig_b, cur_y - 1, 0.0))
        # 当年在防抖窗口内复用，超时后失效
        self.assertTrue(annual_wrapped._cache_valid(sig_a, sig_b, cur_y, time.time() - 30))
        self.assertFalse(annual_wrapped._cache_valid(sig_a, sig_b, cur_y, time.time() - 600))

    def test_end_to_end_wrapped_and_disk_cache(self):
        """端到端校验 7 幕真实数据计算、落盘缓存命中与清理。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            account = "wxid_owner_1234"
            _make_fake_account(root, account)

            with mock.patch.object(stats, "_out_root", return_value=root), \
                 mock.patch.object(stats, "_acc_dir", side_effect=lambda a: (root / a) if (root / a).is_dir() else None):
                annual_wrapped.clear_wrapped_cache(account)

                d = annual_wrapped.get_wrapped_data(account, 2025, force=True)
                self.assertEqual(d["year"], 2025)

                # 第 1 幕：序章
                ov = d["overview"]
                self.assertEqual(ov["total"], 17)
                self.assertGreater(ov["sent_total"], 0)
                self.assertEqual(ov["top_contact"]["wxid"], "wxid_alice")
                self.assertEqual(ov["top_contact"]["name"], "阿丽")
                self.assertEqual(ov["top_group"]["wxid"], "10086@chatroom")
                self.assertEqual(ov["media_count"], 1)
                self.assertEqual(ov["sticker_count"], 1)

                # 第 2 幕：昼夜电台 & 守夜人
                sc = d["schedule"]
                self.assertEqual(len(sc["weekday_hours"]), 7)
                self.assertEqual(sc["night_companion"]["wxid"], "wxid_alice")

                # 第 3 幕：敲字键盘 & 复古磁带
                tp = d["typing"]
                self.assertGreater(tp["me_chars"], 10)
                self.assertGreater(tp["total_keystrokes"], 20)
                vc = tp["voice_call"]
                self.assertEqual(vc["voice_sent_count"], 1)
                self.assertEqual(vc["voice_sent_sec"], 18)
                self.assertEqual(vc["voice_recv_count"], 1)
                self.assertEqual(vc["call_total"], 1)
                self.assertEqual(vc["call_video"], 1)
                self.assertEqual(vc["call_dur_sec"], 754)

                # 第 4 幕：航线登机牌
                air = d["airline"]
                self.assertEqual(air["route_count"], 2)
                self.assertEqual(air["boarding_pass"]["wxid"], "wxid_alice")
                self.assertGreaterEqual(air["reply_speed"]["p50_sec"], 10)

                # 第 5 幕：十二个月陪伴墙（1月阿丽、3月Bob）
                mc = d["monthly_companions"]
                self.assertEqual(len(mc["months"]), 12)
                self.assertEqual(mc["months"][0]["wxid"], "wxid_alice")
                self.assertEqual(mc["months"][2]["wxid"], "wxid_bob")

                # 第 6 幕：词典 & 表情宇宙
                words = [e["word"] for e in d["dictionary"]["entries"]]
                self.assertIn("真的假的", words)
                em = d["emoji_universe"]
                self.assertEqual(em["wx_faces_top"][0]["name"], "旺柴")
                self.assertEqual(em["wx_faces_top"][0]["count"], 2)
                self.assertTrue(any(r["name"] == "旺柴" and r["max_gap_days"] >= 45 for r in em["revived_faces"]))
                self.assertEqual(em["unicode_top"][0]["emoji"], "😂")

                # 磁盘缓存文件应已落盘，清内存后读取秒命中
                cf = root / account / ".siwx_wrapped_2025.json"
                self.assertTrue(cf.is_file())
                annual_wrapped._MEM_CACHE.clear()
                d_cached = annual_wrapped.get_wrapped_data(account, 2025, force=False)
                self.assertEqual(d_cached["overview"]["total"], 17)

                # 清除缓存应删掉磁盘文件
                annual_wrapped.clear_wrapped_cache(account)
                self.assertFalse(cf.is_file())


if __name__ == "__main__":
    unittest.main()
