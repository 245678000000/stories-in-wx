"""自动检查更新引擎（后台配置/缓存/忽略版本/API 与仓库源校验）单元测试。"""
import gc
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from siwx import auto_update, paths, server


class TestAutoUpdateChecker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.p_data = mock.patch.object(paths, "data_dir", return_value=self.root / "data")
        self.p_data.start()

    def tearDown(self):
        self.p_data.stop()
        gc.collect()
        self._tmp.cleanup()

    def test_repo_pinned_to_current_repository(self):
        self.assertEqual(auto_update.GITHUB_REPO, "245678000000/stories-in-wx")
        self.assertTrue(auto_update._manifest_url_allowed(
            "https://github.com/245678000000/stories-in-wx/releases/download/v5.10.0/stories-in-wx-v5.10.0-macos.dmg"
        ))
        self.assertFalse(auto_update._manifest_url_allowed(
            "https://github.com/ImUpXuu/SIWX/releases/download/v5.10.0/x.dmg"
        ))
        self.assertEqual(
            auto_update.release_url_for("5.10.0"),
            "https://github.com/245678000000/stories-in-wx/releases/tag/v5.10.0",
        )

    def test_config_persistence_and_ignore_version(self):
        st0 = auto_update.get_cached_status()
        self.assertTrue(st0["auto_check"])
        self.assertEqual(st0["interval_hours"], 6)
        self.assertFalse(st0["has_update"])

        fake_remote = {
            "version": "9.9.9",
            "notes": "v9.9.9 测试更新说明",
            "assets": {
                "windows": "https://github.com/245678000000/stories-in-wx/releases/download/v9.9.9/stories-in-wx-v9.9.9-windows-x64.exe",
                "macos_dmg": "https://github.com/245678000000/stories-in-wx/releases/download/v9.9.9/stories-in-wx-v9.9.9-macos.dmg",
            },
            "sha256": "https://github.com/245678000000/stories-in-wx/releases/download/v9.9.9/SHA256SUMS.txt",
        }
        with mock.patch.object(auto_update, "fetch_remote_version", return_value=fake_remote):
            st1 = auto_update.check_now(source="test")
        self.assertTrue(st1["has_update"])
        self.assertTrue(st1["should_notify"])
        self.assertFalse(st1["is_ignored"])
        self.assertTrue(st1["last_ok"])
        self.assertGreater(st1["last_checked_at"], 0)

        # 忽略该版本后不再弹窗提醒，但仍保留 has_update 供设置页可见
        st2 = auto_update.save_update_config({
            "auto_check": False,
            "interval_hours": 24,
            "ignored_version": "v9.9.9",
        })
        self.assertFalse(st2["auto_check"])
        self.assertEqual(st2["interval_hours"], 24)
        self.assertEqual(st2["ignored_version"], "9.9.9")
        self.assertTrue(st2["has_update"])
        self.assertTrue(st2["is_ignored"])
        self.assertFalse(st2["should_notify"])

        # 清除忽略后恢复提醒
        st3 = auto_update.save_update_config({"ignored_version": ""})
        self.assertTrue(st3["should_notify"])
        self.assertFalse(st3["is_ignored"])

    def test_check_now_network_failure_records_error(self):
        with mock.patch.object(auto_update, "fetch_remote_version", return_value=None):
            st = auto_update.check_now(source="test")
        self.assertFalse(st["has_update"])
        self.assertFalse(st["last_ok"])
        self.assertTrue(bool(st["last_error"]))

    def test_update_http_endpoints(self):
        client = server.app.test_client()

        r_cur = client.get("/api/update/current")
        self.assertEqual(r_cur.status_code, 200)
        self.assertEqual(r_cur.get_json()["repo"], "245678000000/stories-in-wx")

        r_st = client.get("/api/update/status")
        self.assertEqual(r_st.status_code, 200)
        self.assertTrue(r_st.get_json()["auto_check"])

        r_cfg = client.post("/api/update/config", json={"auto_check": False, "interval_hours": 168})
        self.assertEqual(r_cfg.status_code, 200)
        d = r_cfg.get_json()
        self.assertFalse(d["auto_check"])
        self.assertEqual(d["interval_hours"], 168)

        fake_remote = {
            "version": "9.8.0",
            "notes": "API 测试新版",
            "assets": {
                "windows": "https://github.com/245678000000/stories-in-wx/releases/download/v9.8.0/stories-in-wx-v9.8.0-windows-x64.exe",
            },
            "sha256": "https://github.com/245678000000/stories-in-wx/releases/download/v9.8.0/SHA256SUMS.txt",
        }
        with mock.patch.object(auto_update, "fetch_remote_version", return_value=fake_remote):
            r_chk = client.get("/api/update/check")
            self.assertEqual(r_chk.status_code, 200)
            body = r_chk.get_json()
            self.assertTrue(body["has_update"])
            self.assertTrue(body["should_notify"])
            self.assertEqual(body["remote"]["version"], "9.8.0")


if __name__ == "__main__":
    unittest.main()
