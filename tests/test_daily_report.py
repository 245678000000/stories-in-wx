"""AI 群聊日报模块完整单元测试（纯合成临时数据库，零真实个人数据）。"""
import gc
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest import mock

from siwx import daily_render, daily_report, paths, server, voice_stt


def _create_mock_account(root: Path, account: str = "wxid_owner_1234",
                         chat: str = "123456@chatroom", now_ts: int | None = None) -> Path:
    """构造最小可运行的解密输出目录（contact.db / session.db / message_0.db）。"""
    ts = int(now_ts or time.time())
    acc = root / "output" / account
    (acc / "contact").mkdir(parents=True, exist_ok=True)
    (acc / "session").mkdir(parents=True, exist_ok=True)
    (acc / "message").mkdir(parents=True, exist_ok=True)

    # contact.db
    with closing(sqlite3.connect(acc / "contact" / "contact.db")) as conn:
        conn.execute(
            "CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, "
            "flag INTEGER DEFAULT 0, verify_flag INTEGER DEFAULT 0, alias TEXT DEFAULT '')"
        )
        conn.executemany(
            "INSERT INTO contact (username, nick_name, remark) VALUES (?, ?, ?)",
            [
                (chat, "技术产品交流群", ""),
                ("111111@chatroom", "周末读书会", ""),
                ("wxid_owner_1234", "本人", ""),
                ("wxid_demo_a", "林舟", ""),
                ("wxid_demo_b", "苏禾", ""),
            ],
        )
        conn.commit()

    # session.db
    with closing(sqlite3.connect(acc / "session" / "session.db")) as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT, summary TEXT, sort_timestamp INTEGER)"
        )
        conn.executemany(
            "INSERT INTO SessionTable VALUES (?, ?, ?)",
            [
                (chat, "分享了本地 AI 工作流文章", ts),
                ("111111@chatroom", "下周读书清单", ts - 7200),
                ("wxid_demo_a", "单聊消息不应出现在群列表", ts),
            ],
        )
        conn.commit()

    # message_0.db
    table = "Msg_" + hashlib.md5(chat.encode("utf-8")).hexdigest()
    share_xml = (
        "<msg><appmsg><title><![CDATA[本地离线语音转写实战指南]]></title>"
        "<des><![CDATA[Apple Silicon 端侧加速评测]]></des>"
        "<url><![CDATA[https://example.com/stt-guide]]></url></appmsg></msg>"
    )
    refer_xml = (
        "<msg><appmsg><title>赞同这个方案，只读归档最稳妥</title>"
        "<refermsg><displayname>林舟</displayname><content>建议纯本地读取</content></refermsg>"
        "</appmsg></msg>"
    )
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
                (1, 1001, 1, ts - 300, 0, 1, "wxid_demo_a:\n建议纯本地读取微信库并生成群聊日报", b""),
                (2, 1002, 3, ts - 260, 0, 1, "wxid_demo_a:\n<msg><img md5='abc'/></msg>", b""),
                (3, 1003, 47, ts - 240, 0, 2, "wxid_demo_b:\n<msg><emoji/></msg>", b""),
                (4, 1004, 43, ts - 220, 0, 2, "wxid_demo_b:\n<msg><videomsg/></msg>", b""),
                (5, 1005, 34, ts - 200, 0, 1, "wxid_demo_a:\n<msg><voicemsg voicelength='6000'/></msg>", b""),
                (6, 1006, 49, ts - 160, 0, 2, f"wxid_demo_b:\n{share_xml}", b""),
                (7, 1007, 57, ts - 120, 0, 2, f"wxid_demo_b:\n{refer_xml}", b""),
                (8, 1008, 10000, ts - 80, 0, 0, "林舟 邀请了新成员加入群聊", b""),
                (9, 1009, 1, ts - 40, 1, 3, "今天可以上线六套版式一键切换", b""),
            ],
        )
        conn.commit()
    return acc


class TestDailyReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.now_dt = datetime(2026, 12, 8, 15, 30, 0)
        self.now_ts = int(self.now_dt.timestamp())
        self.p_root = mock.patch.object(paths, "app_root", return_value=self.root)
        self.p_out = mock.patch.object(paths, "out_root", return_value=self.root / "output")
        self.p_data = mock.patch.object(paths, "data_dir", return_value=self.root / "data")
        self.p_root.start()
        self.p_out.start()
        self.p_data.start()
        _create_mock_account(self.root, now_ts=self.now_ts)
        # 写入一条离线语音转写缓存，验证群聊日报自动挂载语音文本
        voice_stt.save_transcript(
            "wxid_owner_1234", "123456@chatroom", 5, self.now_ts - 200,
            "这条语音已经提前在本地离线转写完成", engine="MLX Whisper",
        )

    def tearDown(self):
        self.p_root.stop()
        self.p_out.stop()
        self.p_data.stop()
        gc.collect()
        self._tmp.cleanup()

    def test_resolve_date_range_modes(self):
        r_today = daily_report.resolve_date_range("today", now_dt=self.now_dt)
        self.assertEqual(r_today["start_date"], "2026-12-08")
        self.assertEqual(r_today["range_label"], "今日")

        r_yest = daily_report.resolve_date_range("yesterday", now_dt=self.now_dt)
        self.assertEqual(r_yest["start_date"], "2026-12-07")

        r_7d = daily_report.resolve_date_range("7d", now_dt=self.now_dt)
        self.assertEqual(r_7d["start_date"], "2026-12-02")
        self.assertEqual(r_7d["end_date"], "2026-12-08")

        # 反向自定义日期应自动交换纠正
        r_custom = daily_report.resolve_date_range("custom", "2026-12-08", "2026-12-05")
        self.assertEqual(r_custom["start_date"], "2026-12-05")
        self.assertEqual(r_custom["end_date"], "2026-12-08")

        with self.assertRaises(ValueError):
            daily_report.resolve_date_range("custom", "2026-01-01", "2026-05-01")
        with self.assertRaises(ValueError):
            daily_report.resolve_date_range("custom", "bad-date", "")

    def test_list_groups_and_inspect_all_7_buckets(self):
        groups = daily_report.list_groups("wxid_owner_1234")
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]["username"], "123456@chatroom")
        self.assertEqual(groups[0]["display"], "技术产品交流群")

        info = daily_report.inspect_group_messages(
            "wxid_owner_1234", "123456@chatroom",
            range_mode="custom", start_date="2026-12-08", end_date="2026-12-08",
        )
        self.assertEqual(info["total"], 9)
        self.assertEqual(info["counts"]["text"], 2)
        self.assertEqual(info["counts"]["image"], 1)
        self.assertEqual(info["counts"]["sticker"], 1)
        self.assertEqual(info["counts"]["video"], 1)
        self.assertEqual(info["counts"]["voice"], 1)
        self.assertEqual(info["counts"]["share"], 2)
        self.assertEqual(info["counts"]["system"], 1)
        self.assertEqual(info["voice_transcribed"], 1)
        self.assertEqual(info["shared_link_count"], 1)
        self.assertGreaterEqual(info["active_member_count"], 3)

    def test_json_extract_and_generate_archive_crud(self):
        fake_ai_reply = """```json
        {
          "headline": "本地只读群聊日报与六套版式方案敲定",
          "summary": "群内就纯本地读取与多版式长图方案达成一致。",
          "mood": "硬核实操",
          "keywords": ["群聊日报", "离线语音", "六套版式"],
          "topics": [
            {
              "title": "本地只读日报架构",
              "tag": "技术架构",
              "heat": 95,
              "summary": "明确仅读取本地解密库且不代发微信消息。",
              "participants": ["林舟", "苏禾"],
              "time_span": "15:25 - 15:30",
              "conclusion": "安全边界与阅读体验兼得"
            }
          ],
          "highlights": [
            {"title": "六套版式共用同一份 JSON", "detail": "生成一次即可自由切换", "sender": "本人", "time": "15:29", "level": "high"}
          ],
          "qa": [],
          "resources": [],
          "quotes": [
            {"speaker": "苏禾", "quote": "赞同这个方案，只读归档最稳妥", "context": "核心共识", "time": "15:28"}
          ],
          "member_spotlights": [
            {"name": "林舟", "role_tag": "方案发起人", "contribution": "提出本地只读与语音融合思路"}
          ],
          "action_items": ["上线后测试定时归档"],
        }
        ```"""
        fake_engine = {"id": "cli:claude", "kind": "cli", "name": "Claude Code", "model": "sonnet"}

        with mock.patch("siwx.ai_providers.resolve_engine", return_value=fake_engine), \
             mock.patch("siwx.ai_runner.stream_completion", return_value=iter([fake_ai_reply])):
            rep = daily_report.generate_daily_report_sync(
                account="wxid_owner_1234",
                chat="123456@chatroom",
                range_mode="custom",
                start_date="2026-12-08",
                end_date="2026-12-08",
                include_types=["text", "voice", "share", "image"],
                sections=list(daily_report.SECTION_ORDER),
                template_id="ai-magazine",
            )

        self.assertTrue(rep["parse_ok"])
        # 旧 ID ai-magazine 自动映射到新版 editorial
        self.assertEqual(rep["template_id"], "editorial")
        self.assertEqual(rep["content"]["headline"], "本地只读群聊日报与六套版式方案敲定")
        # 即使 AI resources 为空，也应自动用聊天中解析到的真实链接兜底补齐
        self.assertEqual(len(rep["content"]["resources"]), 1)
        self.assertEqual(rep["content"]["resources"][0]["url"], "https://example.com/stt-guide")
        # 活跃成员融合真实计数
        self.assertGreaterEqual(len(rep["content"]["members"]), 2)

        # 归档读取、模板切换（兼容旧 ID 映射）、Markdown 与删除
        listed = daily_report.list_reports("wxid_owner_1234", chat="123456@chatroom")
        self.assertEqual(len(listed), 1)
        rid = listed[0]["id"]

        updated = daily_report.update_report_template("wxid_owner_1234", rid, "slate-brief")
        self.assertEqual(updated["template_id"], "slate-brief")

        md = daily_report.render_markdown(updated)
        self.assertIn("本地只读群聊日报与六套版式方案敲定", md)
        self.assertIn("https://example.com/stt-guide", md)

        self.assertTrue(daily_report.delete_report("wxid_owner_1234", rid))
        self.assertIsNone(daily_report.get_report("wxid_owner_1234", rid))

    def test_schedule_save_and_flask_api(self):
        client = server.app.test_client()

        r_meta = client.get("/api/daily/meta")
        self.assertEqual(r_meta.status_code, 200)
        j_meta = r_meta.get_json()
        self.assertEqual(len(j_meta["templates"]), 5)
        self.assertEqual(len(j_meta["msg_types"]), 7)
        self.assertEqual(len(j_meta["sections"]), 6)
        self.assertIsInstance(j_meta["engine"]["clis"], list)

        r_grp = client.get("/api/daily/groups?account=wxid_owner_1234")
        self.assertEqual(r_grp.status_code, 200)
        self.assertEqual(r_grp.get_json()["total"], 2)

        r_prev = client.post("/api/daily/preview", json={
            "account": "wxid_owner_1234",
            "chat": "123456@chatroom",
            "range_mode": "custom",
            "start_date": "2026-12-08",
            "end_date": "2026-12-08",
        })
        self.assertEqual(r_prev.status_code, 200)
        self.assertEqual(r_prev.get_json()["total"], 9)

        # 定时配置保存与读取（旧模板 ID 自动映射）
        r_sc = client.post("/api/daily/schedule", json={
            "enabled": True,
            "time": "21:30",
            "range_mode": "today",
            "template_id": "paper-daily",
            "min_messages": 10,
            "targets": [{"account": "wxid_owner_1234", "chat": "123456@chatroom", "display": "技术产品交流群"}],
        })
        self.assertEqual(r_sc.status_code, 200)
        sc = r_sc.get_json()
        self.assertTrue(sc["enabled"])
        self.assertEqual(sc["time"], "21:30")
        self.assertEqual(sc["template_id"], "morning-paper")
        self.assertEqual(len(sc["targets"]), 1)

        # 非法 report_id 必须 400 拦截
        r_bad = client.get("/api/daily/report/..evil?account=wxid_owner_1234")
        self.assertEqual(r_bad.status_code, 400)

        # 渲染接口安全校验（含孤立 UTF-16 代理字符清洗）+ mock 渲染与拷贝接口
        self.assertNotIn("<script", daily_render._sanitize_static_html("<div>ok</div><script>alert(1)</script>"))
        clean_sur = daily_render._sanitize_static_html("<div>\ud83e测试</div>")
        self.assertEqual(clean_sur, "<div>测试</div>")
        clean_sur.encode("utf-8")  # 必须可安全 UTF-8 编码不抛 surrogates not allowed
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (800).to_bytes(4, "big") + (1200).to_bytes(4, "big") + b"\x00" * 32
        self.assertEqual(daily_render.parse_png_dimensions(fake_png), (800, 1200))
        with mock.patch.object(daily_render, "render_html_to_png", return_value=(fake_png, 800, 1200)):
            r_png = client.post("/api/daily/render-png", json={"html": "<html><body>hi</body></html>", "width": 400, "height": 600})
            self.assertEqual(r_png.status_code, 200)
            self.assertEqual(r_png.mimetype, "image/png")
        with mock.patch.object(daily_render, "render_html_to_png", return_value=(fake_png, 800, 1200)), \
             mock.patch.object(daily_render, "copy_png_to_clipboard") as m_clip:
            r_cp = client.post("/api/daily/copy-image", json={"html": "<html><body>hi</body></html>", "width": 400, "height": 600})
            self.assertEqual(r_cp.status_code, 200)
            self.assertTrue(r_cp.get_json()["ok"])
            m_clip.assert_called_once()


if __name__ == "__main__":
    unittest.main()
