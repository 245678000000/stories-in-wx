"""通讯录六大分类与「曾经的好友」找回线索（含共同群聊、私聊/朋友圈取证与导出）测试。"""
from __future__ import annotations

import contextlib
import hashlib
import io
import sqlite3

from openpyxl import load_workbook

from siwx import contacts, paths, server
from tests._base import IsolatedRootCase


class TestContactsDirectory(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        contacts._DIR_CACHE.clear()
        self.account = "wxid_example_01"
        self.acc_dir = paths.out_root() / self.account
        (self.acc_dir / "contact").mkdir(parents=True, exist_ok=True)
        (self.acc_dir / "message").mkdir(parents=True, exist_ok=True)
        (self.acc_dir / "sns").mkdir(parents=True, exist_ok=True)

        cdb = self.acc_dir / "contact" / "contact.db"
        with contextlib.closing(sqlite3.connect(cdb)) as conn:
            conn.executescript("""
                CREATE TABLE contact (
                    id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER,
                    alias TEXT, flag INTEGER, delete_flag INTEGER, verify_flag INTEGER,
                    remark TEXT, nick_name TEXT, pin_yin_initial TEXT, quan_pin TEXT,
                    description TEXT
                );
                CREATE TABLE biz_info (username TEXT, type INTEGER);
                CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT);
                CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER);
            """)
            conn.executemany(
                "INSERT INTO contact VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (1, "user_friend_1", 1, "alice_wx", 3, 0, 0, "老同学A", "Alice", "LTX", "laotongxue", ""),
                    (2, "99999@chatroom", 2, "", 2, 0, 0, "", "周末爬山群", "ZMPS", "zhoumopashan", ""),
                    (3, "gh_sub_01", 1, "", 3, 0, 8, "", "每日科技订阅号", "MRKJ", "meirikeji", ""),
                    (4, "gh_srv_01", 1, "", 3, 0, 24, "", "银行服务号", "YHFW", "yinhangfuwu", ""),
                    # 曾经的好友（已删/非当前好友，但留有私聊+备注+共同群聊+自定义微信号）
                    (5, "user_former_1", 3, "bob_2024", 2, 0, 0, "前同事Bob", "Bob", "QTS", "qiantongshi", ""),
                    # 曾经的好友（delete_flag=1 显式删除）
                    (6, "user_former_2", 0, "", 0, 1, 0, "", "已删好友C", "YSHY", "yishan", ""),
                    # 黑名单（flag & 8）
                    (7, "user_black_1", 0, "spam_id", 8, 0, 0, "", "拉黑用户D", "LHYH", "lahei", ""),
                    # 纯陌生群友（local_type=3, flag=4, 无私聊/无朋友圈/无备注 -> 绝不能混入曾经的好友）
                    (8, "user_stranger_group", 3, "", 4, 0, 0, "", "纯群路人E", "CQLR", "chunqun", ""),
                ],
            )
            conn.executemany("INSERT INTO biz_info VALUES (?,?)", [("gh_sub_01", 0), ("gh_srv_01", 1)])
            conn.execute("INSERT INTO chat_room VALUES (2, '99999@chatroom')")
            # user_former_1 与 user_friend_1 均在共同群聊 99999@chatroom
            conn.executemany("INSERT INTO chatroom_member VALUES (?,?)", [(2, 1), (2, 5), (2, 8)])
            conn.commit()

        # 为 user_former_1（我删了对方）、user_friend_1（对方删了我且未恢复）构造私聊记录
        mdb = self.acc_dir / "message" / "message_0.db"
        tbl_former = "Msg_" + hashlib.md5(b"user_former_1").hexdigest()
        tbl_friend = "Msg_" + hashlib.md5(b"user_friend_1").hexdigest()
        with contextlib.closing(sqlite3.connect(mdb)) as conn:
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.executemany("INSERT INTO Name2Id VALUES (?)", [(self.account,), ("user_former_1",), ("user_friend_1",)])
            conn.execute(
                f'CREATE TABLE "{tbl_former}" '
                "(local_id INTEGER PRIMARY KEY, local_type INTEGER, real_sender_id INTEGER, create_time INTEGER, message_content TEXT)"
            )
            conn.executemany(
                f'INSERT INTO "{tbl_former}" VALUES (?,?,?,?,?)',
                [
                    (1, 1, 1, 1750000100, "你好"),
                    (2, 1, 2, 1750000200, "在的"),
                    (3, 1, 1, 1750000300, "回见"),
                ],
            )
            conn.execute(
                f'CREATE TABLE "{tbl_friend}" '
                "(local_id INTEGER PRIMARY KEY, local_type INTEGER, real_sender_id INTEGER, create_time INTEGER, message_content TEXT)"
            )
            conn.executemany(
                f'INSERT INTO "{tbl_friend}" VALUES (?,?,?,?,?)',
                [
                    (1, 1, 1, 1750001000, "最近怎么样"),
                    (2, 10000, 1, 1750001001, "老同学A开启了朋友验证，你还不是他（她）朋友。请先发送朋友验证请求"),
                ],
            )
            conn.commit()

        # 为 user_former_1 构造 2 条历史朋友圈
        sdb = self.acc_dir / "sns" / "sns.db"
        with contextlib.closing(sqlite3.connect(sdb)) as conn:
            conn.execute("CREATE TABLE SnsTimeLine (tid INTEGER PRIMARY KEY, user_name TEXT, content BLOB)")
            conn.executemany("INSERT INTO SnsTimeLine VALUES (?,?,?)", [(101, "user_former_1", b""), (102, "user_former_1", b"")])
            conn.commit()

    def tearDown(self):
        contacts._DIR_CACHE.clear()
        super().tearDown()

    def test_six_categories_and_former_friend_clues_and_export(self):
        client = server.app.test_client()

        res = client.get(f"/api/contacts/list?account={self.account}&tab=former").get_json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["counts"], {
            "friends": 1,
            "groups": 1,
            "official": 1,
            "service": 1,
            "former": 2,
            "peer_removed": 1,
            "blacklist": 1,
        })
        uns = [it["username"] for it in res["items"]]
        self.assertEqual(uns, ["user_former_1", "user_former_2"])
        self.assertNotIn("user_stranger_group", uns)

        bob = res["items"][0]
        self.assertEqual(bob["alias"], "bob_2024")
        self.assertEqual(bob["dm_count"], 3)
        self.assertEqual(bob["sns_count"], 2)
        self.assertEqual(bob["delete_direction"], "i_deleted_peer")
        self.assertEqual(bob["common_groups"], [{"chat": "99999@chatroom", "name": "周末爬山群"}])
        self.assertIn("留有当年备注", bob["reasons"])
        self.assertIn("1 个共同群聊", bob["reasons"])

        # 「被删 / 拒收」分类精准捕获 user_friend_1 且判定为尚未恢复
        pr_res = client.get(f"/api/contacts/list?account={self.account}&tab=peer_removed").get_json()
        self.assertEqual(pr_res["total"], 1)
        alice = pr_res["items"][0]
        self.assertEqual(alice["username"], "user_friend_1")
        self.assertEqual(alice["delete_direction"], "peer_deleted_me")
        self.assertFalse(alice["anomaly"]["recovered"])
        self.assertEqual(alice["anomaly"]["event_ts"], 1750001001)

        # 若后续对方回复了新消息，应自动判别为「曾被删但已恢复」
        mdb = self.acc_dir / "message" / "message_0.db"
        tbl_friend = "Msg_" + hashlib.md5(b"user_friend_1").hexdigest()
        with contextlib.closing(sqlite3.connect(mdb)) as conn:
            conn.execute(f'INSERT INTO "{tbl_friend}" VALUES (3, 1, 3, 1750002000, "重新加上啦")')
            conn.commit()
        pr_res2 = client.get(f"/api/contacts/list?account={self.account}&tab=peer_removed&refresh=1").get_json()
        self.assertTrue(pr_res2["items"][0]["anomaly"]["recovered"])
        self.assertEqual(pr_res2["items"][0]["delete_direction"], "peer_removed_recovered")

        # 搜索支持命中共同群聊名称
        search_res = client.get(f"/api/contacts/list?account={self.account}&tab=former&q=爬山群").get_json()
        self.assertEqual(search_res["total"], 1)
        self.assertEqual(search_res["items"][0]["username"], "user_former_1")

        # 黑名单精准识别
        bl_res = client.get(f"/api/contacts/list?account={self.account}&tab=blacklist").get_json()
        self.assertEqual([x["username"] for x in bl_res["items"]], ["user_black_1"])

        # Excel / CSV / JSON 导出校验
        r_xlsx = client.get(f"/api/contacts/export?account={self.account}&tab=former&format=xlsx")
        self.assertEqual(r_xlsx.status_code, 200)
        wb = load_workbook(io.BytesIO(r_xlsx.data), read_only=True)
        rows = list(wb.active.iter_rows(values_only=True))
        self.assertEqual(len(rows), 3)  # 1 表头 + 2 条记录
        self.assertIn("bob_2024", rows[1])
        self.assertIn("周末爬山群", rows[1])

        r_csv = client.get(f"/api/contacts/export?account={self.account}&tab=former&format=csv")
        self.assertEqual(r_csv.status_code, 200)
        self.assertIn("bob_2024", r_csv.data.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
