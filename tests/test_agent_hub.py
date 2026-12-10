"""微信机器人工作台（siwx.qr_svg / siwx.agent_hub / siwx.api_agent_hub）单元测试。"""
from __future__ import annotations

import base64
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from siwx import agent_hub, qr_svg, server, stats
from tests._base import IsolatedRootCase


class TestQrSvg(unittest.TestCase):
    """纯本地离线 ISO/IEC 18004 QR Code SVG 生成器校验。"""

    def test_render_wechat_liteapp_url(self):
        url = "https://liteapp.weixin.qq.com/q/7SDNPl?qrcode=0123456789abcdef0123456789abcdef&bot_type=3"
        svg = qr_svg.render_qr_svg(url, pixel_size=220, border=4)
        self.assertTrue(svg.startswith("<svg "))
        self.assertIn('viewBox="0 0 ', svg)
        self.assertIn('<path d="M', svg)
        self.assertTrue(svg.endswith("</svg>"))

    def test_empty_and_oversized_raise(self):
        with self.assertRaises(ValueError):
            qr_svg.render_qr_svg("")
        with self.assertRaises(ValueError):
            qr_svg.render_qr_svg("x" * 600)


class TestAgentHubCore(IsolatedRootCase):
    """Agent Hub 扫码状态机、iLink 协议加解密、防重、AI 调度与 Flask 端点测试。"""

    def setUp(self):
        super().setUp()
        # 每次测试重置运行时内存态，隔离用例间污染
        agent_hub._STOP_EVENT.set()
        with agent_hub._LOCK:
            agent_hub._RUNTIME.update({
                "hub_running": True,
                "connected": False,
                "connecting": False,
                "bot_id": "",
                "user_id": "",
                "base_url": agent_hub.ILINK_DEFAULT_BASE,
                "account": "",
                "last_poll_at": 0,
                "last_msg_at": 0,
                "last_error": "",
                "qr_token": "",
                "qr_url": "",
                "qr_status": "idle",
                "qr_created_at": 0,
                "qr_watching": False,
            })
        # 构造一个最小已解密账号目录（白名单占位符 wxid_demo_a）
        self.acc_dir = stats._out_root() / "wxid_demo_a"
        (self.acc_dir / "message").mkdir(parents=True, exist_ok=True)
        self.client = server.app.test_client()

    def tearDown(self):
        agent_hub._STOP_EVENT.set()
        super().tearDown()

    def test_qr_login_lifecycle_and_token_isolation(self):
        fake_qr_resp = {
            "ret": 0,
            "qrcode": "abcdef0123456789abcdef0123456789",
            "qrcode_img_content": "https://liteapp.weixin.qq.com/q/7SDNPl?qrcode=abcdef0123456789",
        }
        with (
            mock.patch.object(agent_hub, "_ilink_http_json", return_value=fake_qr_resp),
            mock.patch.object(agent_hub, "_start_qr_watcher") as m_watch,
        ):
            r = self.client.post("/api/agent-hub/qr", json={"account": "wxid_demo_a"})
            self.assertEqual(r.status_code, 200)
            data = r.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["qrcode"], "abcdef0123456789abcdef0123456789")
            self.assertTrue(data["qr_svg"].startswith("<svg "))
            m_watch.assert_called_once()

        # 轮询状态：wait -> scaned -> confirmed
        with mock.patch.object(agent_hub, "_ilink_http_json", return_value={"status": "scaned"}):
            r = self.client.get("/api/agent-hub/qr/poll?qrcode=abcdef0123456789abcdef0123456789")
            self.assertEqual(r.get_json()["status"], "scaned")

        confirmed_resp = {
            "status": "confirmed",
            "bot_token": "secret_ilink_bot_token_for_unit_test",
            "baseurl": "https://ilinkai.weixin.qq.com",
            "ilink_bot_id": "bot_demo_001@im.bot",
            "ilink_user_id": "user_demo_001@im.wechat",
        }
        with (
            mock.patch.object(agent_hub, "_ilink_http_json", return_value=confirmed_resp),
            mock.patch.object(agent_hub, "_start_loops_locked") as m_start,
        ):
            r = self.client.get("/api/agent-hub/qr/poll?qrcode=abcdef0123456789abcdef0123456789")
            d = r.get_json()
            self.assertEqual(d["status"], "confirmed")
            self.assertTrue(d["connected"])
            self.assertEqual(d["bot_id"], "bot_demo_001@im.bot")
            m_start.assert_called_once()

        # 确认凭证落盘且权限收紧为 0600（POSIX）
        sess_path = agent_hub._session_path()
        self.assertTrue(sess_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(sess_path.stat().st_mode), 0o600)

        # 状态接口绝不泄露 bot_token
        st = self.client.get("/api/agent-hub/status?account=wxid_demo_a").get_json()
        self.assertTrue(st["ok"])
        self.assertNotIn("bot_token", st)
        self.assertNotIn("secret_ilink_bot_token_for_unit_test", json.dumps(st))

        # 断开连接后凭证应被清除
        r_disc = self.client.post("/api/agent-hub/disconnect")
        self.assertTrue(r_disc.get_json()["ok"])
        self.assertFalse(sess_path.exists())

    def test_ilink_send_text_chunks_and_context_token(self):
        sent_payloads: list[dict] = []

        def fake_http(method, url, payload=None, bot_token="", timeout=20):
            sent_payloads.append({"method": method, "url": url, "payload": payload, "token": bot_token})
            return {"ret": 0}

        long_text = ("测试段落\n" * 600).strip()
        with mock.patch.object(agent_hub, "_ilink_http_json", side_effect=fake_http):
            agent_hub.ilink_send_text(
                "https://ilinkai.weixin.qq.com",
                "tok_123",
                "user_demo@im.wechat",
                f"**重点**\n{long_text}",
                "ctx_token_abc",
            )

        self.assertGreaterEqual(len(sent_payloads), 2)
        for p in sent_payloads:
            msg = p["payload"]["msg"]
            self.assertEqual(msg["message_type"], 2)
            self.assertEqual(msg["message_state"], 2)
            self.assertEqual(msg["context_token"], "ctx_token_abc")
            self.assertEqual(msg["to_user_id"], "user_demo@im.wechat")
        # 粗体 Markdown 标记应被清洗
        first_txt = sent_payloads[0]["payload"]["msg"]["item_list"][0]["text_item"]["text"]
        self.assertTrue(first_txt.startswith("重点"))
        self.assertNotIn("**", first_txt)

    def test_ilink_send_image_aes_ecb_protocol(self):
        fake_png = b"\x89PNG\r\n\x1a\n" + b"siwx-daily-card-bytes-" * 20
        calls: list[dict] = []
        uploaded_cipher: list[bytes] = []

        def fake_http(method, url, payload=None, bot_token="", timeout=20):
            calls.append({"url": url, "payload": payload})
            if url.endswith("/getuploadurl"):
                return {"upload_full_url": "https://novac2c.cdn.weixin.qq.com/c2c/upload?sig=demo"}
            return {"ret": 0}

        class _FakeResp:
            headers = {"x-encrypted-param": "enc_param_demo_xyz"}

            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=45, context=None):
            uploaded_cipher.append(req.data)
            return _FakeResp()

        with (
            mock.patch.object(agent_hub, "_ilink_http_json", side_effect=fake_http),
            mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            agent_hub.ilink_send_image(
                "https://ilinkai.weixin.qq.com",
                "tok_123",
                "user_demo@im.wechat",
                fake_png,
                "ctx_img_999",
            )

        self.assertEqual(len(calls), 2)
        up_req = calls[0]["payload"]
        aes_hex = up_req["aeskey"]
        self.assertEqual(len(aes_hex), 32)
        self.assertEqual(up_req["rawsize"], len(fake_png))
        self.assertEqual(len(uploaded_cipher), 1)
        self.assertEqual(len(uploaded_cipher[0]) % 16, 0)

        # 验证 sendmessage 携带的 Base64 aes_key 能还原出原始 PNG
        send_msg = calls[1]["payload"]["msg"]
        self.assertEqual(send_msg["context_token"], "ctx_img_999")
        media = send_msg["item_list"][0]["image_item"]["media"]
        self.assertEqual(media["encrypt_query_param"], "enc_param_demo_xyz")
        decoded_hex = base64.b64decode(media["aes_key"]).decode("ascii")
        self.assertEqual(decoded_hex, aes_hex)
        plain = unpad(AES.new(bytes.fromhex(decoded_hex), AES.MODE_ECB).decrypt(uploaded_cipher[0]), 16)
        self.assertEqual(plain, fake_png)

    def test_seen_dedup_logs_and_path_traversal_guard(self):
        # 消息防重保护
        self.assertTrue(agent_hub._mark_seen_if_new("msg_unique_001"))
        self.assertFalse(agent_hub._mark_seen_if_new("msg_unique_001"))

        # 日志按来源筛选与清空
        agent_hub.add_log("系统", "启动日志测试")
        agent_hub.add_log("iLink", "通道日志测试", level="WARN")
        only_ilink = self.client.get("/api/agent-hub/logs?source=iLink").get_json()["items"]
        self.assertEqual(len(only_ilink), 1)
        self.assertEqual(only_ilink[0]["source"], "iLink")

        self.client.delete("/api/agent-hub/logs")
        after_clear = self.client.get("/api/agent-hub/logs").get_json()["items"]
        self.assertEqual(len(after_clear), 1)
        self.assertIn("已清空", after_clear[0]["message"])

        # 图片防路径穿越
        self.assertIsNone(agent_hub.get_generated_image_path("../session.json"))
        self.assertIsNone(agent_hub.get_generated_image_path("not_png.txt"))
        p = agent_hub._images_dir() / "demo_card.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.assertEqual(agent_hub.get_generated_image_path("demo_card.png"), p)

    def test_ask_local_agent_fallback_and_react_tool_flow(self):
        # 1. 无 AI 配置时，走规则直答兜底查询消费账本
        fake_pay = json.dumps({"insight": "2026 年本月净支出 ¥320.50，头号用途是餐饮美食。"}, ensure_ascii=False)
        with (
            mock.patch.object(agent_hub.ai_providers, "resolve_engine", return_value=None),
            mock.patch.object(agent_hub, "_execute_local_tool", return_value=fake_pay) as m_tool,
        ):
            r = self.client.post(
                "/api/agent-hub/test-ask",
                json={"question": "这个月花了多少钱？", "account": "wxid_demo_a"},
            )
            self.assertEqual(r.status_code, 200)
            d = r.get_json()
            self.assertTrue(d["ok"])
            self.assertIn("320.50", d["answer"])
            self.assertEqual(d["tools_used"], ["pay_summary"])
            m_tool.assert_called_once()

        # 2. 有 AI 引擎时，验证两轮 ReAct（第 1 轮输出工具 JSON，第 2 轮输出自然语言回答）
        fake_engine = {"id": "demo", "name": "Demo-AI", "kind": "openai"}
        ai_turns = iter([
            ['{"tool": "contact_anomalies", "args": {}}'],
            ["本地未检测到单向删除你的好友，当前通讯录状态健康。"],
        ])
        with (
            mock.patch.object(agent_hub.ai_providers, "resolve_engine", return_value=fake_engine),
            mock.patch.object(agent_hub.ai_runner, "stream_completion", side_effect=lambda *a, **kw: next(ai_turns)),
            mock.patch.object(agent_hub, "_execute_local_tool", return_value='{"peer_removed": []}'),
        ):
            r2 = self.client.post(
                "/api/agent-hub/test-ask",
                json={"question": "最近有谁删了我吗", "account": "wxid_demo_a"},
            )
            d2 = r2.get_json()
            self.assertTrue(d2["ok"])
            self.assertIn("健康", d2["answer"])
            self.assertEqual(d2["tools_used"], ["contact_anomalies"])

        # 校验对话历史接口能回看到两条记录，并支持清空
        convs = self.client.get("/api/agent-hub/conversations").get_json()["items"]
        self.assertEqual(len(convs), 2)
        self.client.delete("/api/agent-hub/conversations")
        self.assertEqual(len(self.client.get("/api/agent-hub/conversations").get_json()["items"]), 0)

    def test_daily_card_html_escapes_content(self):
        html_doc = agent_hub._render_daily_card_html({
            "title": "产品交流群 <script>alert(1)</script>",
            "range_label": "今天",
            "summary": "讨论了版本发布与体验优化。",
            "stats": {"total_messages": 42, "active_users": 8},
            "topics": [{"title": "发布节奏", "detail": "计划本周内完成测试"}],
            "highlights": ["已完成回归验证"],
            "quotes": [{"speaker": "群友A", "text": "细节决定体验"}],
            "active_members": [{"name": "群友A", "count": 15}],
        })
        self.assertNotIn("<script>", html_doc)
        self.assertIn("&lt;script&gt;", html_doc)
        self.assertIn("发布节奏", html_doc)
        self.assertIn("42", html_doc)


if __name__ == "__main__":
    unittest.main()
