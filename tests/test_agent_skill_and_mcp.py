"""Agent Reader Skill 生成/安装与新增 5 个 MCP 工具单元测试。"""
import gc
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from siwx import agent_skill, ai_providers, ai_runner, daily_report, mcp_server, paths, server


def _seed_account(root: Path, account: str = "wxid_owner_1234", now_ts: int | None = None) -> Path:
    ts = int(now_ts or time.time())
    acc = root / "output" / account
    (acc / "contact").mkdir(parents=True, exist_ok=True)
    (acc / "session").mkdir(parents=True, exist_ok=True)
    (acc / "message").mkdir(parents=True, exist_ok=True)

    chat = "123456@chatroom"
    with closing(sqlite3.connect(acc / "contact" / "contact.db")) as conn:
        conn.execute(
            "CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, "
            "flag INTEGER DEFAULT 0, verify_flag INTEGER DEFAULT 0, alias TEXT DEFAULT '')"
        )
        conn.executemany(
            "INSERT INTO contact (username, nick_name, remark) VALUES (?, ?, ?)",
            [
                (chat, "核心研发群", ""),
                ("wxid_owner_1234", "本人", ""),
                ("wxid_demo_a", "林舟", "林工"),
                ("wxid_demo_b", "苏禾", ""),
            ],
        )
        conn.execute(
            "CREATE TABLE chat_room (username TEXT, owner TEXT, ext_buffer BLOB)"
        )
        conn.execute(
            "INSERT INTO chat_room (username, owner, ext_buffer) VALUES (?, ?, ?)",
            (chat, "wxid_demo_a", b""),
        )
        conn.commit()

    with closing(sqlite3.connect(acc / "session" / "session.db")) as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT, summary TEXT, sort_timestamp INTEGER)"
        )
        conn.execute("INSERT INTO SessionTable VALUES (?, ?, ?)", (chat, "今晚发版检查清单", ts))
        conn.commit()

    table = "Msg_" + hashlib.md5(chat.encode("utf-8")).hexdigest()
    with closing(sqlite3.connect(acc / "message" / "message_0.db")) as conn:
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.executemany(
            "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
            [(1, "wxid_demo_a"), (2, "wxid_demo_b"), (3, "wxid_owner_1234")],
        )
        conn.execute(
            f"CREATE TABLE [{table}] ("
            "local_id INTEGER, server_id INTEGER, local_type INTEGER, "
            "create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER, "
            "message_content TEXT, packed_info_data BLOB)"
        )
        conn.executemany(
            f"INSERT INTO [{table}] VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 5001, 1, ts - 120, 0, 1, "wxid_demo_a:\n请确认发票抬头和报销流程", b""),
                (2, 5002, 1, ts - 60, 0, 2, "wxid_demo_b:\n今晚 9 点完成 v5.9.0 灰度回归", b""),
                (3, 5003, 1, ts - 30, 1, 3, "收到，我来核对清单", b""),
            ],
        )
        conn.commit()
    return acc


class TestAgentSkillAndMcp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "fake_home"
        (self.fake_home / ".claude").mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".codex").mkdir(parents=True, exist_ok=True)
        self.p_root = mock.patch.object(paths, "app_root", return_value=self.root)
        self.p_out = mock.patch.object(paths, "out_root", return_value=self.root / "output")
        self.p_data = mock.patch.object(paths, "data_dir", return_value=self.root / "data")
        self.p_home = mock.patch.object(Path, "home", return_value=self.fake_home)
        self.p_root.start()
        self.p_out.start()
        self.p_data.start()
        self.p_home.start()
        self.now_ts = int(time.time())
        _seed_account(self.root, now_ts=self.now_ts)

    def tearDown(self):
        self.p_home.stop()
        self.p_root.stop()
        self.p_out.stop()
        self.p_data.stop()
        gc.collect()
        self._tmp.cleanup()

    def test_normalize_base_url_blocks_non_loopback(self):
        self.assertEqual(agent_skill.normalize_base_url("http://127.0.0.1:18799/"), "http://127.0.0.1:18799")
        self.assertEqual(agent_skill.normalize_base_url("http://localhost:8787"), "http://localhost:8787")
        self.assertEqual(agent_skill.normalize_base_url("https://evil.example.com:9999"), agent_skill.DEFAULT_BASE_URL)
        self.assertEqual(agent_skill.normalize_base_url("javascript:alert(1)"), agent_skill.DEFAULT_BASE_URL)

    def test_skill_install_and_uninstall_lifecycle(self):
        ov0 = agent_skill.get_skill_overview("http://127.0.0.1:18799")
        self.assertTrue(ov0["db_ready"])
        self.assertEqual(ov0["account_count"], 1)
        self.assertFalse(ov0["any_installed"])
        tmap = {t["id"]: t for t in ov0["targets"]}
        self.assertTrue(tmap["claude"]["detected"])
        self.assertTrue(tmap["codex"]["detected"])
        self.assertFalse(tmap["openclaw"]["detected"])

        # 安装到 claude
        res = agent_skill.install_skill("claude", "http://127.0.0.1:18799")
        self.assertTrue(res["ok"])
        dest = Path(res["path"])
        self.assertTrue(dest.is_file())
        md = dest.read_text(encoding="utf-8")
        self.assertIn("name: stories-in-wx-reader", md)
        self.assertIn("/api/chat/search", md)
        self.assertIn("/api/daily/generate", md)

        ov1 = agent_skill.get_skill_overview("http://127.0.0.1:18799")
        self.assertTrue(ov1["any_installed"])
        tmap1 = {t["id"]: t for t in ov1["targets"]}
        self.assertTrue(tmap1["claude"]["installed"])
        self.assertTrue(tmap1["claude"]["up_to_date"])

        # 卸载
        u = agent_skill.uninstall_skill("claude")
        self.assertTrue(u["removed"])
        self.assertFalse(dest.exists())

        # other 不允许自动落盘
        with self.assertRaises(ValueError):
            agent_skill.install_skill("other")

    def test_skill_http_endpoints(self):
        client = server.app.test_client()

        r_info = client.get("/api/mcp/skill/info")
        self.assertEqual(r_info.status_code, 200)
        d = r_info.get_json()
        self.assertEqual(d["skill_name"], "stories-in-wx-reader")
        self.assertTrue(d["db_ready"])

        r_raw = client.get("/api/mcp/skill/raw")
        self.assertEqual(r_raw.status_code, 200)
        self.assertIn("stories-in-wx-reader", r_raw.get_data(as_text=True))

        r_inst = client.post("/api/mcp/skill/install", json={"target": "antigravity"})
        self.assertEqual(r_inst.status_code, 200)
        self.assertTrue(r_inst.get_json()["ok"])
        self.assertTrue((self.fake_home / ".agents/skills/stories-in-wx-reader/SKILL.md").is_file())

        r_bad = client.post("/api/mcp/skill/install", json={"target": "other"})
        self.assertEqual(r_bad.status_code, 400)

        r_un = client.post("/api/mcp/skill/uninstall", json={"target": "antigravity"})
        self.assertEqual(r_un.status_code, 200)
        self.assertTrue(r_un.get_json()["removed"])

    def test_new_mcp_tools_end_to_end(self):
        names = {t["name"] for t in mcp_server.TOOLS}
        for want in (
            "get_group_members",
            "search_all_messages",
            "list_daily_reports",
            "get_daily_report",
            "generate_daily_report",
        ):
            self.assertIn(want, names)
            self.assertIn(want, mcp_server._HANDLERS)

        # 1. 群成员查询
        m_out = json.loads(mcp_server._tool_call(
            "get_group_members",
            {"account": "wxid_owner_1234", "chat": "123456@chatroom"},
        ))
        self.assertEqual(m_out["display"], "核心研发群")
        self.assertGreaterEqual(m_out["total"], 2)

        # 2. 全库跨会话搜索
        s_out = json.loads(mcp_server._tool_call(
            "search_all_messages",
            {"account": "wxid_owner_1234", "keyword": "发票"},
        ))
        self.assertEqual(s_out["total"], 1)
        self.assertEqual(s_out["results"][0]["chat"], "123456@chatroom")

        # 3. 群聊日报：生成 -> 列表 -> 读取详情
        fake_ai_json = json.dumps({
            "headline": "研发群发版前核对完成",
            "summary": "群内确认了报销发票与灰度回归排期。",
            "topics": [{"title": "灰度回归", "heat": "高", "detail": "今晚 9 点完成验证"}],
            "quotes": [{"speaker": "苏禾", "quote": "今晚 9 点完成 v5.9.0 灰度回归"}],
            "todos": [{"owner": "本人", "task": "核对发版检查清单"}],
            "resources": [],
        }, ensure_ascii=False)

        with mock.patch.object(
            ai_providers,
            "resolve_engine",
            return_value={"id": "mock", "name": "MockAI", "model": "mock-1"},
        ), mock.patch.object(
            ai_runner,
            "stream_completion",
            return_value=iter([fake_ai_json]),
        ):
            g_out = json.loads(mcp_server._tool_call(
                "generate_daily_report",
                {
                    "account": "wxid_owner_1234",
                    "chat": "123456@chatroom",
                    "range_mode": "today",
                    "template_id": "editorial",
                },
            ))
        self.assertIn("report", g_out)
        self.assertIn("markdown", g_out)
        rid = g_out["report"]["id"]
        self.assertTrue(rid)

        l_out = json.loads(mcp_server._tool_call(
            "list_daily_reports",
            {"account": "wxid_owner_1234", "chat": "123456@chatroom"},
        ))
        self.assertEqual(l_out["total"], 1)
        self.assertEqual(l_out["reports"][0]["id"], rid)

        d_out = json.loads(mcp_server._tool_call(
            "get_daily_report",
            {"account": "wxid_owner_1234", "report_id": rid},
        ))
        self.assertEqual(d_out["report"]["id"], rid)
        self.assertIn("核心研发群", d_out["markdown"])


if __name__ == "__main__":
    unittest.main()
