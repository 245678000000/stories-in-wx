"""内置 AI 助手子系统单元测试（引擎配置、导入脱敏、档案解析、Skill 导出与 API 路由）。"""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from siwx import ai_profiles, ai_providers, ai_runner, ai_self_profile
from siwx.server import app


class TestAiProviders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self._env_patch = mock.patch.dict(os.environ, {"SIWX_DATA_DIR": str(self.tmp_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_mask_key_and_manual_provider_crud(self):
        self.assertEqual(ai_providers.mask_key("sk-1234567890abcdef"), "sk-1••••cdef")
        self.assertEqual(ai_providers.mask_key("short"), "sh****")

        created = ai_providers.upsert_provider({
            "name": "测试渠道",
            "protocol": "openai-chat",
            "base_url": "https://api.example.com/v1/",
            "api_key": "sk-secret-value-9999",
            "model": "gpt-4o",
            "models": "gpt-4o, gpt-4o-mini",
        })
        self.assertTrue(created["has_key"])
        self.assertEqual(created["key_masked"], "sk-s••••9999")
        self.assertNotIn("api_key", created)
        self.assertEqual(created["base_url"], "https://api.example.com/v1")

        # 编辑时留空 api_key 应保留原密钥
        updated = ai_providers.upsert_provider({
            "id": created["id"],
            "name": "测试渠道-更新",
            "protocol": "anthropic",
            "base_url": "https://api.example.com",
            "api_key": "",
            "model": "claude-sonnet-4-5",
        })
        self.assertEqual(updated["name"], "测试渠道-更新")
        resolved = ai_providers.resolve_engine(created["id"])
        self.assertEqual(resolved["api_key"], "sk-secret-value-9999")
        self.assertEqual(resolved["protocol"], "anthropic")

        self.assertTrue(ai_providers.delete_provider(created["id"]))
        self.assertFalse(ai_providers.delete_provider(created["id"]))

    def test_scan_and_import_modelbar(self):
        mb_dir = self.tmp_dir / "ModelBar"
        (mb_dir / "master-keys").mkdir(parents=True)
        (mb_dir / "master-keys" / "EP-01.master").write_text("sk-mb-test-secret-8888\n", encoding="utf-8")
        (mb_dir / "state.json").write_text(json.dumps({
            "activeEndpointID": "EP-01",
            "endpoints": [{
                "id": "EP-01",
                "name": "测试站点",
                "baseURL": "https://relay.example.com/v1",
                "selectedModel": "deepseek-chat",
                "models": [{"id": "deepseek-chat"}, {"id": "claude-sonnet-4-5"}],
                "probe": {"chat": True},
            }],
        }), encoding="utf-8")

        with mock.patch.object(ai_providers, "_modelbar_dir", return_value=mb_dir):
            scanned = ai_providers.scan_modelbar()
            self.assertTrue(scanned["found"])
            self.assertEqual(len(scanned["items"]), 1)
            item = scanned["items"][0]
            self.assertNotIn("api_key", item)
            self.assertEqual(item["key_masked"], "sk-m••••8888")
            self.assertEqual(item["protocol"], "openai-chat")

            res = ai_providers.import_external_providers("modelbar", [item["source_ref"]])
            self.assertEqual(res["added"], 1)
            self.assertEqual(res["updated"], 0)

            # 重复导入应走更新而非重复追加
            res2 = ai_providers.import_external_providers("modelbar", [item["source_ref"]])
            self.assertEqual(res2["added"], 0)
            self.assertEqual(res2["updated"], 1)

    def test_scan_and_import_cc_switch(self):
        cc_db = self.tmp_dir / "cc-switch.db"
        conn = sqlite3.connect(cc_db)
        try:
            conn.execute("""
                CREATE TABLE providers (
                    id TEXT NOT NULL,
                    app_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    settings_config TEXT NOT NULL,
                    sort_index INTEGER DEFAULT 0,
                    is_current BOOLEAN NOT NULL DEFAULT 0,
                    PRIMARY KEY (id, app_type)
                )
            """)
            conn.execute(
                "INSERT INTO providers VALUES (?, ?, ?, ?, 0, 1)",
                ("p1", "claude", "我的中转", json.dumps({
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://claude-relay.example.com",
                        "ANTHROPIC_AUTH_TOKEN": "sk-ant-ccswitch-7777",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": "claude-sonnet-4-5",
                    }
                })),
            )
            conn.execute(
                "INSERT INTO providers VALUES (?, ?, ?, ?, 1, 0)",
                ("p2", "codex", "Codex渠道", json.dumps({
                    "auth": {"OPENAI_API_KEY": "sk-codex-6666"},
                    "config": 'model = "gpt-5"\nmodel_provider = "custom"\n[model_providers.custom]\nbase_url = "https://codex.example.com/v1"\nwire_api = "responses"\n',
                })),
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(ai_providers, "_cc_switch_db", return_value=cc_db):
            scanned = ai_providers.scan_cc_switch()
            self.assertTrue(scanned["found"])
            self.assertEqual(len(scanned["items"]), 2)
            by_type = {x["app_type"]: x for x in scanned["items"]}
            self.assertEqual(by_type["claude"]["protocol"], "anthropic")
            self.assertEqual(by_type["codex"]["protocol"], "openai-responses")
            self.assertEqual(by_type["codex"]["model"], "gpt-5")

            res = ai_providers.import_external_providers("cc-switch")
            self.assertEqual(res["added"], 2)


class TestAiProfilesAndRunner(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self._env_patch = mock.patch.dict(os.environ, {"SIWX_DATA_DIR": str(self.tmp_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_parse_profile_and_render_skill_md(self):
        ai_out = """```json
        {
          "relation": "大学室友",
          "summary": "聊技术与日常最多的铁哥们，爱互怼也靠谱。",
          "nicknames": "互叫老王/兄弟",
          "speaking_style": "短句连发，常用哈哈哈哈和[捂脸]",
          "my_style_with_them": "非常放松，直接开玩笑",
          "catchphrases": ["笑死了", "牛啊", "走起"],
          "interests": ["摄影", "咖啡", "AI 工具"],
          "active_hours": "晚上 22:00 - 00:30",
          "key_memories": ["2026-05 一起去看展"],
          "communication_tips": "有事直说即可，不用客套",
          "skill_prompt": "保持铁哥们的松弛口语，短句回复，绝不客套。"
        }
        ```"""
        prof = ai_profiles.parse_profile_from_ai(
            raw_text=ai_out,
            account="wxid_demo_a",
            username="wxid_friend_01",
            display="老王",
            stats={"total": 520, "peak_hours": "22:00"},
            sns_count=12,
            few_shot_pairs=[{"other": "今晚吃啥", "me": "烧烤走起", "direction": "other_to_me"}],
        )
        saved = ai_profiles.save_profile("wxid_demo_a", "wxid_friend_01", prof)
        self.assertEqual(saved["relation"], "大学室友")
        self.assertEqual(len(ai_profiles.list_profiles("wxid_demo_a")), 1)

        md = ai_profiles.render_skill_markdown(saved)
        self.assertIn("name: wechat-style-老王", md)
        self.assertIn("烧烤走起", md)
        self.assertIn("保持铁哥们的松弛口语", md)

    def test_join_api_url_and_cli_chunk_extract(self):
        self.assertEqual(
            ai_runner._join_api_url("https://api.openai.com", "/chat/completions"),
            "https://api.openai.com/v1/chat/completions",
        )
        self.assertEqual(
            ai_runner._join_api_url("https://relay.example.com/v1", "/chat/completions"),
            "https://relay.example.com/v1/chat/completions",
        )
        self.assertEqual(
            ai_runner._join_api_url("https://relay.example.com/v1/messages", "/messages"),
            "https://relay.example.com/v1/messages",
        )

        st = {"streamed": False}
        chunk = ai_runner._extract_cli_json_chunk("claude", {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"text": "你好"}},
        }, st)
        self.assertEqual(chunk, "你好")
        self.assertTrue(st["streamed"])

    def test_api_state_endpoint(self):
        client = app.test_client()
        resp = client.get("/api/ai/state")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("clis", data)
        self.assertIn("providers", data)
        self.assertIn("sources", data)

    def test_self_profile_parse_versions_and_exports(self):
        ctx = {
            "account": "wxid_owner_1234",
            "me_display": "测试用户",
            "last_ts": 1796400000,
            "snapshot": {
                "total_messages": 123456,
                "years_span": "2018 ~ 2026",
                "years_count": 9,
                "active_days": 980,
                "dm_friends_count": 120,
                "my_sns_count": 88,
                "night_owl_ratio": 19.5,
                "top_emojis": ["[捂脸]", "[破涕为笑]"],
                "top_friends": [{
                    "username": "wxid_friend_01",
                    "display": "小明",
                    "total": 1234,
                    "years": "2023~2026",
                    "active_days": 300,
                }],
            },
            "prompt_bundle": "测试上下文",
        }
        ai_json = """```json
        {
          "headline": "深夜保持好奇的折腾派",
          "archetypes": ["技术探索者", "长期主义", "嘴硬心软"],
          "bio": "热爱研究新工具，对亲近的人真诚松弛。",
          "personality": {
            "core_traits": "好奇心强，执行力高",
            "strengths": ["动手快", "靠谱"],
            "blind_spots": ["偶尔熬夜"],
            "emotional_pattern": "克制幽默",
            "decision_style": "先跑起来再优化"
          },
          "three_mirrors": {
            "private_chat": "放松爱接梗",
            "group_chat": "偶尔冒头分享干货",
            "moments": "偏爱极简生活记录"
          },
          "language_fingerprint": {
            "style_summary": "短句利落",
            "catchphrases": ["可以可以", "牛"],
            "rhythm": "深夜 23 点最活跃"
          },
          "social_circle": {
            "overview": "重质不重量",
            "circles": [{
              "tier": "核心密友",
              "description": "随时能分享灵感的同频伙伴",
              "people": [{
                "username": "wxid_friend_01",
                "display": "小明",
                "tag": "高频搭档",
                "comment": "一起聊 AI 与效率工具的高能量搭子"
              }]
            }],
            "warming_up": ["与小明近期交流频繁"],
            "worth_reconnecting": ["大学老友小陈"]
          },
          "timeline": [{"period": "2025~2026", "theme": "AI 工具折腾期", "summary": "专注打造本地效率应用"}],
          "interests_evolution": ["AI Agent", "效率工具"],
          "recent_changes": "最近完成了本地微信记忆客户端开发。",
          "me_md_prompt": "用户偏爱高效直接、拒绝废话的中文沟通。"
        }
        ```"""
        p1 = ai_self_profile.parse_self_profile_from_ai(ai_json, ctx, mode="full", prev_version=0)
        s1 = ai_self_profile.save_self_profile("wxid_owner_1234", p1, snapshot_prev=True)
        self.assertEqual(s1["version"], 1)
        self.assertEqual(s1["social_circle"]["circles"][0]["people"][0]["total"], 1234)

        # 第二次保存触发旧版本快照归档
        p2 = dict(s1, version=2, mode="incremental", headline="更新后的标题")
        s2 = ai_self_profile.save_self_profile("wxid_owner_1234", p2, snapshot_prev=True)
        self.assertEqual(s2["version"], 2)
        vers = ai_self_profile.list_self_versions("wxid_owner_1234")
        self.assertEqual(len(vers), 1)
        self.assertEqual(vers[0]["version"], 1)

        # 验证 ME.md 与离线 HTML 传记渲染完整
        md = ai_self_profile.render_me_markdown(s2)
        self.assertIn("ME.md", md)
        self.assertIn("小明", md)
        self.assertIn("用户偏爱高效直接", md)

        html_doc = ai_self_profile.render_self_html(s2)
        self.assertIn("<!DOCTYPE html>", html_doc)
        self.assertIn("更新后的标题", html_doc)
        self.assertIn("三面镜子", html_doc)

        # 验证导出 HTTP 接口
        client = app.test_client()
        r_html = client.get("/api/ai/self/export?account=wxid_owner_1234&format=html")
        self.assertEqual(r_html.status_code, 200)
        self.assertIn("text/html", r_html.content_type)
        r_md = client.get("/api/ai/self/export?account=wxid_owner_1234&format=md")
        self.assertEqual(r_md.status_code, 200)
        self.assertIn("text/markdown", r_md.content_type)


if __name__ == "__main__":
    unittest.main()
