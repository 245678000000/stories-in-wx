"""云端同步中心单元测试（目标管理、增量本地镜像、AES-256 加密保险箱与隐私隔离）。"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from siwx import ai_profiles, ai_self_profile, cloud_sync, pack
from siwx.server import app


class TestCloudSync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True)
        # 模拟敏感文件（绝不能进入云端备份区）
        (self.data_dir / "ai_config.json").write_text('{"secret":"SHOULD_NEVER_UPLOAD"}', encoding="utf-8")
        # 模拟已解密微信数据库与导出成果
        db_dir = self.data_dir / "output" / "wxid_demo_1234" / "message"
        db_dir.mkdir(parents=True)
        (db_dir / "message_0.db").write_bytes(b"SQLite format 3\x00" + b"A" * 4096)
        exp_dir = self.data_dir / "exports" / "demo_export"
        exp_dir.mkdir(parents=True)
        (exp_dir / "chat.html").write_text("<h1>hello</h1>", encoding="utf-8")

        self._env_patch = mock.patch.dict(os.environ, {
            "SIWX_ROOT": str(self.data_dir),
            "SIWX_DATA_DIR": str(self.data_dir),
        })
        self._env_patch.start()
        # 清理路径模块缓存以命中隔离测试目录
        from siwx import paths
        paths._PATH_CACHE.clear()

        # 造一份个人总档案与好友档案
        ai_self_profile.save_self_profile("wxid_demo_1234", {
            "me_display": "测试用户",
            "headline": "保持好奇",
            "bio": "简介内容",
            "me_md_prompt": "偏好直接沟通",
        }, snapshot_prev=False)
        ai_profiles.save_profile("wxid_demo_1234", "wxid_friend_01", {
            "display": "小明",
            "relation": "好友",
            "summary": "经常聊工具",
            "skill_prompt": "自然口语回复",
        })

    def tearDown(self):
        self._env_patch.stop()
        from siwx import paths
        paths._PATH_CACHE.clear()
        self._tmp.cleanup()

    def test_local_target_sync_with_encrypted_vault_and_privacy_isolation(self):
        cloud_dst = self.root / "mock_cloud_drive" / "微信记忆备份"
        tgt = cloud_sync.add_local_target({
            "name": "测试本地云盘",
            "local_path": str(cloud_dst),
            "provider": "onedrive_local",
        })
        t_res = cloud_sync.test_target(tgt["id"])
        self.assertTrue(t_res["ok"])

        cloud_sync.update_options({
            "sync_self_profile": True,
            "sync_friend_profiles": True,
            "sync_exports": True,
            "sync_encrypted_db": True,
        })

        # 未提供 8 位以上密码应拒绝启动
        with self.assertRaises(ValueError):
            cloud_sync.start_sync([tgt["id"]], db_password="short")

        cloud_sync.start_sync([tgt["id"]], db_password="MyStrongPassword#2026")
        for _ in range(80):
            st = cloud_sync.get_sync_status()
            if not st["running"]:
                break
            time.sleep(0.05)
        st = cloud_sync.get_sync_status()
        self.assertTrue(st["ok"], f"同步失败: {st}")

        # 验证 4 大目录与产物已完整写入云盘
        self.assertTrue((cloud_dst / "01_我的个人总档案" / "wxid_demo_1234" / "我的微信数字档案.html").is_file())
        self.assertTrue((cloud_dst / "01_我的个人总档案" / "wxid_demo_1234" / "ME_个人数字档案.md").is_file())
        self.assertTrue((cloud_dst / "02_好友人物档案与Skill" / "wxid_demo_1234" / "小明_SKILL.md").is_file())
        self.assertTrue((cloud_dst / "03_导出的聊天与朋友圈" / "demo_export" / "chat.html").is_file())

        vault_file = cloud_dst / "04_加密全量聊天数据库" / "wechat_db_wxid_demo_1234.siwxpack"
        self.assertTrue(vault_file.is_file())
        # 验证加密包头合法且密文中不含明文数据库魔数
        info = pack.peek_pack(vault_file)
        self.assertEqual(info["format"], 1)
        self.assertNotIn(b"SQLite format 3", vault_file.read_bytes())

        # 验证严禁上传的敏感 API 密钥文件绝不出现在同步目录
        all_files = [p.name for p in cloud_dst.rglob("*") if p.is_file()]
        self.assertNotIn("ai_config.json", all_files)
        self.assertNotIn("cloud_rclone.conf", all_files)

        # 移除目标
        self.assertTrue(cloud_sync.delete_target(tgt["id"]))

    def test_cloud_api_state_and_options(self):
        client = app.test_client()
        r = client.get("/api/cloud/state")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertIn("rclone", d)
        self.assertIn("sizes", d)
        self.assertIn("targets", d)

        r2 = client.post("/api/cloud/options", json={"sync_mode": "copy", "use_system_proxy": True})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["options"]["sync_mode"], "copy")


if __name__ == "__main__":
    unittest.main()
