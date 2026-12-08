"""实时提醒中心（红包极速提醒 + 关键词哨兵）单元测试。"""
import gc
import hashlib
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from siwx import live_alerts, live_sync, paths, server


def _make_mock_acc(root: Path, account: str = "wxid_owner_1234", now_ts: int | None = None) -> tuple[Path, int]:
    """构造含群聊红包、转账、关键词与私聊的合成测试账号库。"""
    ts = int(now_ts or time.time())
    acc = root / "output" / account
    (acc / "contact").mkdir(parents=True, exist_ok=True)
    (acc / "session").mkdir(parents=True, exist_ok=True)
    (acc / "message").mkdir(parents=True, exist_ok=True)

    grp_a = "123456@chatroom"
    grp_b = "111111@chatroom"
    dm_user = "wxid_demo_a"

    with closing(sqlite3.connect(acc / "contact" / "contact.db")) as conn:
        conn.execute(
            "CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, "
            "flag INTEGER DEFAULT 0, verify_flag INTEGER DEFAULT 0, alias TEXT DEFAULT '')"
        )
        conn.executemany(
            "INSERT INTO contact (username, nick_name, remark) VALUES (?, ?, ?)",
            [
                (grp_a, "免打扰福利群", ""),
                (grp_b, "广告闲聊群", ""),
                ("wxid_owner_1234", "本人", ""),
                ("wxid_demo_a", "林舟", ""),
                ("wxid_demo_b", "苏禾", ""),
            ],
        )
        conn.commit()

    with closing(sqlite3.connect(acc / "session" / "session.db")) as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT, summary TEXT, sort_timestamp INTEGER)"
        )
        conn.executemany(
            "INSERT INTO SessionTable VALUES (?, ?, ?)",
            [
                (grp_a, "[微信红包]恭喜发财", ts),
                (grp_b, "[微信红包]广告红包", ts),
                (dm_user, "私聊消息", ts),
            ],
        )
        conn.commit()

    def _tbl(name: str) -> str:
        return "Msg_" + hashlib.md5(name.encode("utf-8")).hexdigest()

    rp_xml = (
        "<msg><appmsg><type>2001</type><title>[微信红包]</title>"
        "<wcpayinfo><sendertitle><![CDATA[开工大吉，先到先得]]></sendertitle>"
        "<nativeurl>wxpay://c2cbizmessagehandler/hongbao/receivehongbao</nativeurl>"
        "</wcpayinfo></appmsg></msg>"
    )
    transfer_xml = (
        "<msg><appmsg><type>2000</type><title>[微信转账]</title>"
        "<wcpayinfo><transferid>10001</transferid><paysubtype>1</paysubtype>"
        "<feedesc>￥50.00</feedesc></wcpayinfo></appmsg></msg>"
    )

    with closing(sqlite3.connect(acc / "message" / "message_0.db")) as conn:
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.executemany(
            "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
            [(1, "wxid_demo_a"), (2, "wxid_demo_b"), (3, "wxid_owner_1234")],
        )
        for chat in (grp_a, grp_b, dm_user):
            t = _tbl(chat)
            conn.execute(
                f"CREATE TABLE [{t}] ("
                "local_id INTEGER, server_id INTEGER, local_type INTEGER, "
                "create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER, "
                "message_content TEXT, packed_info_data BLOB)"
            )

        # 群 A：1 条历史旧红包（应被水位线跳过）、1 条新鲜群友红包、1 条转账（不应误报）、
        # 1 条本人发的红包（ignore_self=True 应忽略）、1 条命中关键词的群消息
        conn.executemany(
            f"INSERT INTO [{_tbl(grp_a)}] VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 2001, live_alerts.RED_PACKET_COMPOSITE_TYPE, ts - 600, 0, 1, f"wxid_demo_a:\n{rp_xml}", b""),
                (2, 2002, live_alerts.RED_PACKET_COMPOSITE_TYPE, ts - 1, 0, 1, f"wxid_demo_a:\n{rp_xml}", b""),
                (3, 2003, live_alerts.TRANSFER_COMPOSITE_TYPE, ts - 1, 0, 2, f"wxid_demo_b:\n{transfer_xml}", b""),
                (4, 2004, live_alerts.RED_PACKET_COMPOSITE_TYPE, ts - 1, 1, 3, rp_xml, b""),
                (5, 2005, 1, ts - 1, 0, 2, "wxid_demo_b:\n今晚 8 点有急事需要确认发票抬头", b""),
            ],
        )
        # 群 B：1 条新鲜红包（用于测试白名单与屏蔽名单过滤）
        conn.executemany(
            f"INSERT INTO [{_tbl(grp_b)}] VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 3001, live_alerts.RED_PACKET_COMPOSITE_TYPE, ts - 1, 0, 2, f"wxid_demo_b:\n{rp_xml}", b""),
            ],
        )
        # 私聊：1 条新鲜红包（用于测试 scope='groups' 过滤）
        conn.executemany(
            f"INSERT INTO [{_tbl(dm_user)}] VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 4001, live_alerts.RED_PACKET_COMPOSITE_TYPE, ts - 1, 0, 1, rp_xml, b""),
            ],
        )
        conn.commit()

    return acc, ts


class TestLiveAlerts(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.p_root = mock.patch.object(paths, "app_root", return_value=self.root)
        self.p_out = mock.patch.object(paths, "out_root", return_value=self.root / "output")
        self.p_data = mock.patch.object(paths, "data_dir", return_value=self.root / "data")
        self.p_root.start()
        self.p_out.start()
        self.p_data.start()
        with live_alerts._LOCK:
            live_alerts._WATERMARKS.clear()
        live_sync.set_fast_mode(False)

    def tearDown(self):
        with live_alerts._LOCK:
            live_alerts._WATERMARKS.clear()
        live_sync.set_fast_mode(False)
        self.p_root.stop()
        self.p_out.stop()
        self.p_data.stop()
        gc.collect()
        self._tmp.cleanup()

    def test_detect_red_packet_and_exclude_transfer(self):
        xml_rp = (
            "<msg><appmsg><type>2001</type><wcpayinfo>"
            "<sendertitle><![CDATA[新年快乐]]></sendertitle>"
            "</wcpayinfo></appmsg></msg>"
        )
        hit = live_alerts.detect_red_packet(live_alerts.RED_PACKET_COMPOSITE_TYPE, xml_rp)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["wishing"], "新年快乐")

        # 仅 XML 标识（base_type == 49）也可准确识别
        hit2 = live_alerts.detect_red_packet(49, xml_rp)
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2["wishing"], "新年快乐")

        # 普通转账必须严格排除
        xml_tf = (
            "<msg><appmsg><type>2000</type><wcpayinfo>"
            "<transferid>99</transferid><paysubtype>1</paysubtype>"
            "</wcpayinfo></appmsg></msg>"
        )
        self.assertIsNone(live_alerts.detect_red_packet(live_alerts.TRANSFER_COMPOSITE_TYPE, xml_tf))
        self.assertIsNone(live_alerts.detect_red_packet(49, xml_tf))
        self.assertIsNone(live_alerts.detect_red_packet(1, "我给你发个微信红包"))

    def test_match_keywords_case_insensitive(self):
        self.assertEqual(live_alerts.match_keywords("请查看 Urgent 发票", ["发票", "会议"]), "发票")
        self.assertEqual(live_alerts.match_keywords("Please check URGENT doc", ["urgent"]), "urgent")
        self.assertEqual(live_alerts.match_keywords("普通聊天", ["急事"]), "")

    def test_save_config_toggles_fast_mode(self):
        cfg = live_alerts.save_config({
            "enabled": True,
            "fast_mode": True,
            "keywords": "急事, 发票\n会议",
            "scope": "groups",
        })
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["keywords"], ["急事", "发票", "会议"])
        self.assertEqual(cfg["scope"], "groups")
        self.assertTrue(live_sync.get_status()["fast_mode"])

        # 关闭提醒后自动退出极速同步模式
        live_alerts.save_config({"enabled": False})
        self.assertFalse(live_sync.get_status()["fast_mode"])

    def test_scan_updated_shards_and_dedup(self):
        acc, now_ts = _make_mock_acc(self.root)
        live_alerts.init_account_watermark("wxid_owner_1234", ts=now_ts - 10)
        live_alerts.save_config({
            "enabled": True,
            "red_packet_enabled": True,
            "keyword_enabled": True,
            "keywords": ["急事", "发票"],
            "scope": "groups",
            "ignore_chats": ["111111@chatroom"],
            "ignore_self": True,
        })

        # 第一次扫描：只捕获 123456@chatroom 的新鲜群友红包 + 1 条关键词消息
        # 历史旧红包、本人红包、转账、屏蔽群 111111@chatroom、私聊全部被过滤
        evs = live_alerts.scan_updated_shards(
            "wxid_owner_1234",
            ["message/message_0.db"],
            acc_dir=acc,
            now_ts=now_ts,
            dispatch=False,
        )
        self.assertEqual(len(evs), 2)
        kinds = sorted(e["kind"] for e in evs)
        self.assertEqual(kinds, ["keyword", "red_packet"])
        rp_ev = [e for e in evs if e["kind"] == "red_packet"][0]
        self.assertEqual(rp_ev["chat"], "123456@chatroom")
        self.assertIn("开工大吉", rp_ev["body"])
        self.assertEqual(rp_ev["sender_name"], "林舟")
        kw_ev = [e for e in evs if e["kind"] == "keyword"][0]
        self.assertEqual(kw_ev["matched_keyword"], "急事")

        # 第二次重复扫描同一分片：SQLite 唯一键去重，绝不重复触发
        evs2 = live_alerts.scan_updated_shards(
            "wxid_owner_1234",
            ["message/message_0.db"],
            acc_dir=acc,
            now_ts=now_ts,
            dispatch=False,
        )
        self.assertEqual(evs2, [])

        # 查询记录与今日计数
        listed = live_alerts.list_events("wxid_owner_1234")
        self.assertEqual(len(listed["items"]), 2)
        self.assertEqual(listed["today_red_packets"], 1)
        self.assertEqual(listed["today_keywords"], 1)

        # 清空记录
        deleted = live_alerts.clear_events("wxid_owner_1234")
        self.assertEqual(deleted, 2)
        self.assertEqual(live_alerts.list_events("wxid_owner_1234")["items"], [])

    def test_whitelist_scope_filtering(self):
        acc, now_ts = _make_mock_acc(self.root)
        live_alerts.init_account_watermark("wxid_owner_1234", ts=now_ts - 10)
        live_alerts.save_config({
            "enabled": True,
            "red_packet_enabled": True,
            "keyword_enabled": False,
            "scope": "whitelist",
            "whitelist_chats": ["111111@chatroom"],
            "ignore_self": True,
        })
        evs = live_alerts.scan_updated_shards(
            "wxid_owner_1234",
            ["message/message_0.db"],
            acc_dir=acc,
            now_ts=now_ts,
            dispatch=False,
        )
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["chat"], "111111@chatroom")

    def test_api_endpoints(self):
        client = server.app.test_client()

        r = client.get("/api/alerts/config")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertFalse(body["config"]["enabled"])
        self.assertIn("alert_rev", body)

        r2 = client.post("/api/alerts/config", json={
            "enabled": True,
            "fast_mode": True,
            "keyword_enabled": True,
            "keywords": ["会议", "开抢"],
            "scope": "groups",
        })
        self.assertEqual(r2.status_code, 200)
        b2 = r2.get_json()
        self.assertTrue(b2["config"]["enabled"])
        self.assertTrue(b2["live_sync_fast_mode"])
        self.assertEqual(b2["config"]["keywords"], ["会议", "开抢"])

        r3 = client.get("/api/alerts/events?account=wxid_owner_1234")
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.get_json()["items"], [])

        r_bad = client.get("/api/alerts/events?account=../bad")
        self.assertEqual(r_bad.status_code, 400)

        with mock.patch.object(live_alerts, "send_system_notification") as m_notify, \
             mock.patch.object(live_alerts, "play_alert_sound") as m_sound:
            r4 = client.post("/api/alerts/test")
            self.assertEqual(r4.status_code, 200)
            self.assertTrue(r4.get_json()["ok"])
            self.assertTrue(m_notify.called)
            self.assertTrue(m_sound.called)

        with mock.patch.object(live_alerts, "activate_wechat_window", return_value={"ok": True, "message": "ok"}):
            r5 = client.post("/api/alerts/activate-wechat")
            self.assertEqual(r5.status_code, 200)
            self.assertTrue(r5.get_json()["ok"])

        r6 = client.delete("/api/alerts/events?account=wxid_owner_1234")
        self.assertEqual(r6.status_code, 200)
        self.assertEqual(r6.get_json()["deleted"], 0)


if __name__ == "__main__":
    unittest.main()
