"""8 大核心升级综合单元测试：
- 朋友圈导出媒体按发布时间命名与修改时间写入
- 跨会话全库搜索 / 群发言人筛选 / 群成员表导出 / 媒体墙
- 纯只读防撤回留痕与联系人变动时间轴
- 微信收藏本地解析与多格式导出
- 本地离线语音转写缓存与搜索融合
- 人物档案精细记忆维度与隐私分权过滤
"""
import hashlib
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from siwx import (
    ai_profiles,
    favorites,
    server,
    sns_export,
    voice_stt,
    watch_history,
)


class UpgradesV2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.out_root = self.root / "output"
        self.account = "wxid_owner_1234"
        self.acc_dir = self.out_root / self.account
        (self.acc_dir / "message").mkdir(parents=True, exist_ok=True)
        (self.acc_dir / "contact").mkdir(parents=True, exist_ok=True)
        (self.acc_dir / "session").mkdir(parents=True, exist_ok=True)
        (self.acc_dir / "favorite").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _seed_sample_dbs(self):
        # 1. contact.db（含普通好友 + 群聊 + 群成员）
        cdb = self.acc_dir / "contact" / "contact.db"
        conn = sqlite3.connect(cdb)
        conn.executescript("""
            CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT,
                                 delete_flag INTEGER, remark TEXT, nick_name TEXT, flag INTEGER, verify_flag INTEGER);
            CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB);
            CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER);
        """)
        conn.execute("INSERT INTO contact VALUES (1, 'wxid_owner_1234', 1, 'me_alias', 0, '', '我本人', 0, 0)")
        conn.execute("INSERT INTO contact VALUES (2, 'wxid_alice', 1, 'alice01', 0, '阿丽', 'Alice', 0, 0)")
        conn.execute("INSERT INTO contact VALUES (3, 'wxid_bob', 1, 'bob02', 0, '老王', 'Bob', 0, 0)")
        conn.execute("INSERT INTO contact VALUES (4, '10086@chatroom', 2, '', 0, '核心项目群', '核心项目群', 0, 0)")
        conn.execute("INSERT INTO chat_room VALUES (10, '10086@chatroom', 'wxid_alice', NULL)")
        conn.execute("INSERT INTO chatroom_member VALUES (10, 1), (10, 2), (10, 3)")
        conn.commit()
        conn.close()

        # 2. session.db
        sdb = self.acc_dir / "session" / "session.db"
        conn = sqlite3.connect(sdb)
        conn.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, sort_timestamp INTEGER)")
        now = int(time.time())
        conn.execute("INSERT INTO SessionTable VALUES ('wxid_alice', '周五见', ?)", (now,))
        conn.execute("INSERT INTO SessionTable VALUES ('10086@chatroom', '方案发群里了', ?)", (now,))
        conn.commit()
        conn.close()

        # 3. message_0.db（私聊 + 群聊）
        mdb = self.acc_dir / "message" / "message_0.db"
        conn = sqlite3.connect(mdb)
        conn.execute("CREATE TABLE Name2Id(rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("INSERT INTO Name2Id VALUES (1, 'wxid_owner_1234'), (2, 'wxid_alice'), (3, 'wxid_bob')")

        t_dm = "Msg_" + hashlib.md5(b"wxid_alice").hexdigest()
        t_grp = "Msg_" + hashlib.md5(b"10086@chatroom").hexdigest()
        for t in (t_dm, t_grp):
            conn.execute(f"""
                CREATE TABLE [{t}](
                    local_id INTEGER, server_id INTEGER, local_type INTEGER, create_time INTEGER,
                    origin_source INTEGER, real_sender_id INTEGER, message_content TEXT, packed_info_data BLOB
                )
            """)
        conn.execute(f"INSERT INTO [{t_dm}] VALUES (101, 9001, 1, ?, 0, 2, '周末去露营吗', NULL)", (now - 120,))
        conn.execute(f"INSERT INTO [{t_dm}] VALUES (102, 9002, 1, ?, 1, 1, '好呀，带咖啡壶', NULL)", (now - 60,))
        conn.execute(f"INSERT INTO [{t_grp}] VALUES (201, 9101, 1, ?, 0, 2, 'wxid_alice:\n合同方案发群里了', NULL)", (now - 90,))
        conn.execute(f"INSERT INTO [{t_grp}] VALUES (202, 9102, 1, ?, 0, 3, 'wxid_bob:\n收到，我马上复核', NULL)", (now - 30,))
        conn.commit()
        conn.close()

        # 4. favorite.db
        fdb = self.acc_dir / "favorite" / "favorite.db"
        conn = sqlite3.connect(fdb)
        conn.executescript("""
            CREATE TABLE fav_db_item(local_id INTEGER PRIMARY KEY, server_id INTEGER, type INTEGER,
                                     update_time INTEGER, content TEXT, fromusr TEXT, realchatname TEXT, star INTEGER);
            CREATE TABLE fav_tag_db_item(local_id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE fav_bind_tag_db_item(tag_local_id INTEGER, fav_local_id INTEGER);
        """)
        xml_note = (
            "<favitem><title>上海探店清单</title><desc>咖啡馆与法餐推荐</desc>"
            "<weburlitem><link>https://example.com/list</link></weburlitem></favitem>"
        )
        conn.execute(
            "INSERT INTO fav_db_item VALUES (1, 5001, 18, ?, ?, 'wxid_alice', '', 1)",
            (now, xml_note),
        )
        conn.execute("INSERT INTO fav_tag_db_item VALUES (1, '美食')")
        conn.execute("INSERT INTO fav_bind_tag_db_item VALUES (1, 1)")
        conn.commit()
        conn.close()
        return now, t_dm

    def test_sns_media_named_by_publish_time_and_utime(self):
        ts = 1755253822  # 固定时间戳
        feeds = [{
            "tid": "1234567890",
            "ts": ts,
            "medias": [{"type": 2, "url": "https://fake.example/img.jpg", "key": "", "token": ""}],
        }]
        out_media = self.root / "sns_media"
        fake_res = {"ok": True, "data": b"\xff\xd8\xff\xe0FAKEJPG", "ext": "jpg"}
        with mock.patch.object(sns_export.sns_cdn, "fetch_media", return_value=fake_res):
            got = sns_export.download_media(feeds, out_media)
        self.assertEqual(got["ok"], 1)
        rel = got["map"][("1234567890", 0, "")]
        expected_prefix = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(ts))
        self.assertEqual(rel, f"media/{expected_prefix}_1.jpg")
        written = out_media / f"{expected_prefix}_1.jpg"
        self.assertTrue(written.is_file())
        self.assertEqual(int(written.stat().st_mtime), ts)

    def test_global_search_sender_filter_and_members_export(self):
        self._seed_sample_dbs()
        client = server.app.test_client()
        with (
            mock.patch("siwx.paths.out_root", return_value=self.out_root),
            mock.patch("siwx.paths.data_dir", return_value=self.data_dir),
        ):
            # 1. 跨会话全库搜索
            r = client.get(f"/api/chat/search?account={self.account}&q=露营")
            self.assertEqual(r.status_code, 200)
            d = r.get_json()
            self.assertEqual(d["total"], 1)
            self.assertEqual(d["results"][0]["chat"], "wxid_alice")

            # 2. 群聊按发言人筛选
            r2 = client.get(f"/api/chat/messages?account={self.account}&chat=10086@chatroom&sender=wxid_bob")
            self.assertEqual(r2.status_code, 200)
            msgs = r2.get_json()["messages"]
            self.assertEqual(len(msgs), 1)
            self.assertIn("复核", msgs[0]["text"])

            # 3. 群成员名单与多格式导出
            r3 = client.get(f"/api/chat/members?account={self.account}&chat=10086@chatroom")
            self.assertEqual(r3.status_code, 200)
            mems = r3.get_json()["members"]
            self.assertGreaterEqual(len(mems), 3)
            owner = next(x for x in mems if x["username"] == "wxid_alice")
            self.assertEqual(owner["role"], "群主")

            for fmt in ("csv", "xlsx", "json"):
                rx = client.get(f"/api/chat/members?account={self.account}&chat=10086@chatroom&export={fmt}")
                self.assertEqual(rx.status_code, 200)
                self.assertGreater(len(rx.data), 20)

    def test_anti_revoke_and_contact_changes(self):
        now, t_dm = self._seed_sample_dbs()
        with (
            mock.patch("siwx.paths.out_root", return_value=self.out_root),
            mock.patch("siwx.paths.data_dir", return_value=self.data_dir),
        ):
            # 第 1 轮：记录新消息指纹 & 建立联系人基线
            s1 = watch_history.scan_recent_for_revokes(self.account, acc_dir=self.acc_dir)
            self.assertGreaterEqual(s1["seen"], 2)
            c1 = watch_history.check_contact_changes(self.account, acc_dir=self.acc_dir)
            self.assertGreaterEqual(c1["baseline"], 3)
            self.assertEqual(c1["added_events"], 0)

            # 模拟微信原地把 server_id=9001 改成撤回消息
            conn = sqlite3.connect(self.acc_dir / "message" / "message_0.db")
            conn.execute(
                f"UPDATE [{t_dm}] SET local_type=10002, message_content=? WHERE local_id=101",
                ('<sysmsg type="revokemsg"><revokemsg><newmsgid>9001</newmsgid><replacemsg><![CDATA["阿丽"撤回了一条消息]]></replacemsg></revokemsg></sysmsg>',),
            )
            conn.commit()
            conn.close()

            s2 = watch_history.scan_recent_for_revokes(self.account, acc_dir=self.acc_dir)
            self.assertEqual(s2["captured"], 1)
            revs = watch_history.list_revokes(self.account)
            self.assertEqual(len(revs), 1)
            self.assertEqual(revs[0]["orig_text"], "周末去露营吗")

            # 模拟修改好友备注 + 新增好友
            cconn = sqlite3.connect(self.acc_dir / "contact" / "contact.db")
            cconn.execute("UPDATE contact SET remark='阿丽(新备注)' WHERE username='wxid_alice'")
            cconn.execute("INSERT INTO contact VALUES (5, 'wxid_demo_c', 1, 'ch05', 0, '', '查理', 0, 0)")
            cconn.commit()
            cconn.close()

            c2 = watch_history.check_contact_changes(self.account, acc_dir=self.acc_dir)
            self.assertEqual(c2["added_events"], 2)
            ev_kinds = {x["kind"] for x in watch_history.list_contact_events(self.account)["items"]}
            self.assertEqual(ev_kinds, {"remark_changed", "added"})

    def test_favorites_and_voice_stt_cache(self):
        now, _ = self._seed_sample_dbs()
        with (
            mock.patch("siwx.paths.out_root", return_value=self.out_root),
            mock.patch("siwx.paths.data_dir", return_value=self.data_dir),
        ):
            # 收藏读取、按标签/关键词过滤与三格式导出
            res = favorites.list_favorites(self.account, q="探店", tag="美食", star_only=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["items"][0]["title"], "上海探店清单")
            for fmt in ("markdown", "html", "json"):
                body, _mime, fname = favorites.export_favorites_bytes(self.account, fmt=fmt)
                self.assertIn("上海探店清单", body.decode("utf-8"))
                self.assertTrue(fname.startswith("wechat_favorites_"))

            # 语音转写缓存 + 跨会话全文搜索联动
            voice_stt.save_transcript(
                self.account, "wxid_alice", 777, now, "明晚七点在静安寺地铁口见", engine="MLX Whisper"
            )
            hit = voice_stt.get_cached_transcript(self.account, "wxid_alice", 777, now)
            self.assertIsNotNone(hit)
            self.assertIn("静安寺", hit["text"])

            client = server.app.test_client()
            r = client.get(f"/api/chat/search?account={self.account}&q=静安寺")
            self.assertEqual(r.status_code, 200)
            rows = r.get_json()["results"]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["from_voice"])

    def test_rich_profile_dimensions_and_privacy_filter(self):
        with mock.patch("siwx.paths.data_dir", return_value=self.data_dir):
            raw_json = """```json
            {
              "relation": "大学室友",
              "summary": "直率讲义气的老友",
              "identity_home": "上海 · 互联网产品经理",
              "family_friends": "家里有一只橘猫",
              "how_we_get_along": "互怼但靠谱，不用客套",
              "dislikes_taboos": ["被催促", "画大饼"],
              "plans_concerns": [{"text": "年底计划去北海道滑雪", "quote": "年底咱去北海道滑一趟吧", "month": "2026-10"}],
              "health_recent": "最近熬夜多，偶尔肩颈酸",
              "private_notes": [
                {"category": "健康", "text": "正在调理睡眠", "status": "pending"},
                {"category": "财务", "text": "房贷压力较大", "status": "private"},
                {"category": "偏好", "text": "不吃香菜", "status": "shared"}
              ]
            }
            ```"""
            prof = ai_profiles.parse_profile_from_ai(
                raw_json, self.account, "wxid_alice", "阿丽", {"total": 200}
            )
            saved = ai_profiles.save_profile(self.account, "wxid_alice", prof)
            self.assertEqual(saved["identity_home"], "上海 · 互联网产品经理")
            self.assertEqual(saved["dislikes_taboos"], ["被催促", "画大饼"])
            self.assertEqual(saved["plans_concerns"][0]["month"], "2026-10")
            self.assertEqual(len(saved["private_notes"]), 3)

            # 隐私闸门：只放行 status=shared 的条目
            safe = ai_profiles.filter_profile_for_ai(saved)
            self.assertEqual(len(safe["private_notes"]), 1)
            self.assertEqual(safe["private_notes"][0]["text"], "不吃香菜")

            # 关闭 allow_ai_ref 后整体拒绝 AI 引用
            saved2 = ai_profiles.save_profile(self.account, "wxid_alice", {"allow_ai_ref": False})
            self.assertIsNone(ai_profiles.filter_profile_for_ai(saved2))


if __name__ == "__main__":
    unittest.main()
