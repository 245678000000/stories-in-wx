"""方案 1（macOS 免关 SIP 临时副本取密）与方案 2（密钥解析扩展 & 已解密库一键导入）单元测试。"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from siwx import extract, import_decrypted, macos_nosip, paths
from siwx.server import app


def _make_plain_db(path: Path, sql_statements: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    for st in sql_statements:
        conn.execute(st)
    conn.commit()
    conn.close()


class TestEasySetup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "app_data"
        self.data_dir.mkdir(parents=True)
        self._env_patch = mock.patch.dict(os.environ, {
            "SIWX_ROOT": str(self.data_dir),
            "SIWX_DATA_DIR": str(self.data_dir),
        })
        self._env_patch.start()
        paths._PATH_CACHE.clear()

    def tearDown(self):
        self._env_patch.stop()
        paths._PATH_CACHE.clear()
        self._tmp.cleanup()

    def test_manual_key_parser_extended_formats(self):
        """验证新增第三方 JSON 字段（db_key/passphrase）与空格分隔 64 位 hex 解析。"""
        k1 = "a1" * 32
        k2 = "b2" * 32
        s1 = "c3" * 16
        # JSON 带 db_key 与 passphrase
        raw_json = f'{{"salt": "{s1}", "db_key": "{k1}", "extra": {{"passphrase": "{k2}"}}}}'
        pairs, cands = extract._parse_manual_key_input(raw_json)
        self.assertIn((s1, k1), pairs)
        self.assertIn(k2, cands)

        # 空格分隔的 32 字节 hex
        spaced = " ".join("d4" for _ in range(32))
        _p2, c2 = extract._parse_manual_key_input(spaced)
        self.assertIn("d4" * 32, c2)

    def test_inspect_and_import_decrypted_dir_end_to_end(self):
        """验证扁平/嵌套明文 SQLite 目录智能归类、加密库过滤、只读复制与 HTTP 接口。"""
        src = self.root / "external_dump" / "wxid_demo_a"
        _make_plain_db(src / "msg_part0.db", [
            "CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)",
            "CREATE TABLE Msg_1234567890abcdef (local_id INTEGER PRIMARY KEY, create_time INTEGER)",
        ])
        _make_plain_db(src / "sub" / "friends.db", [
            "CREATE TABLE contact (username TEXT PRIMARY KEY, nick_name TEXT)",
        ])
        _make_plain_db(src / "moments.db", [
            "CREATE TABLE SnsTimeLine (tid TEXT PRIMARY KEY)",
        ])
        _make_plain_db(src / "my_fav.db", [
            "CREATE TABLE FavDataItem (id INTEGER PRIMARY KEY)",
        ])
        # 混入一个未解密的加密库（应自动跳过并计入 encrypted_count）
        (src / "still_encrypted.db").write_bytes(b"\x99" * 8192)

        info = import_decrypted.inspect_decrypted_dir(str(src))
        self.assertTrue(info["ok"])
        self.assertEqual(info["suggested_account"], "wxid_demo_a")
        self.assertEqual(info["plain_count"], 4)
        self.assertEqual(info["encrypted_count"], 1)
        self.assertEqual(info["categories"].get("message"), 1)
        self.assertEqual(info["categories"].get("contact"), 1)
        self.assertEqual(info["categories"].get("sns"), 1)
        self.assertEqual(info["categories"].get("favorite"), 1)

        # 通过 HTTP 接口一键导入
        client = app.test_client()
        r1 = client.post("/api/import/decrypted/inspect", json={"path": str(src)})
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.get_json()["ok"])

        r2 = client.post("/api/import/decrypted", json={
            "path": str(src),
            "account": "wxid_demo_a",
            "overwrite": True,
        })
        self.assertEqual(r2.status_code, 200)
        d2 = r2.get_json()
        self.assertTrue(d2["ok"])
        self.assertEqual(d2["copied"], 4)

        out_acc = paths.out_root() / "wxid_demo_a"
        self.assertTrue((out_acc / "message" / "msg_part0.db").is_file())
        self.assertTrue((out_acc / "contact" / "contact.db").is_file())
        self.assertTrue((out_acc / "sns" / "sns.db").is_file())
        self.assertTrue((out_acc / "favorite" / "favorite.db").is_file())
        self.assertTrue((out_acc / ".siwx_imported.json").is_file())
        # 源目录文件完好未被移动
        self.assertTrue((src / "msg_part0.db").is_file())

    def test_inspect_rejects_all_encrypted_dir(self):
        """全是未解密加密库时应明确提示用户改用提取密钥或粘贴密钥。"""
        enc_dir = self.root / "enc_only"
        enc_dir.mkdir()
        (enc_dir / "message_0.db").write_bytes(b"\x77" * 8192)
        res = import_decrypted.inspect_decrypted_dir(str(enc_dir))
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("encrypted_count"), 1)
        self.assertIn("加密状态", res["error"])

    def test_nosip_check_and_stale_cleanup(self):
        """验证 macOS 免关 SIP 环境体检、非 macOS 降级提示与残留目录清理。"""
        with mock.patch.object(macos_nosip.sys, "platform", "win32"):
            r_win = macos_nosip.check_environment()
            self.assertFalse(r_win["supported"])
            self.assertFalse(r_win["ready"])

        # 模拟残留临时目录清理
        stale_base = self.root / "fake_tmp"
        stale_base.mkdir()
        d1 = stale_base / f"{macos_nosip.TEMP_PREFIX}aaa"
        d2 = stale_base / "other_dir"
        d1.mkdir()
        (d1 / "dummy.txt").write_text("x", encoding="utf-8")
        d2.mkdir()
        self.assertEqual(len(macos_nosip.list_stale_temp_dirs(stale_base)), 1)
        c_res = macos_nosip.cleanup_stale_temps(stale_base)
        self.assertTrue(c_res["ok"])
        self.assertEqual(c_res["removed"], 1)
        self.assertFalse(d1.exists())
        self.assertTrue(d2.exists())

        # HTTP 检查端点（无论运行在 Windows 还是 macOS 均返回 200 JSON）
        client = app.test_client()
        rc = client.get("/api/macos/nosip/check")
        self.assertEqual(rc.status_code, 200)
        self.assertIn("supported", rc.get_json())

    def test_nosip_pipeline_always_cleans_temp_on_failure(self):
        """验证免关 SIP 流程即使捕获失败也会在 finally 中彻底销毁临时副本目录。"""
        fake_db_dir = self.root / "wxid_owner_1234" / "db_storage"
        (fake_db_dir / "message").mkdir(parents=True)
        (fake_db_dir / "message" / "message_0.db").write_bytes(b"\x11" * 4096)
        fake_app = self.root / "WeChat.app"
        (fake_app / "Contents" / "MacOS").mkdir(parents=True)
        (fake_app / "Contents" / "MacOS" / "WeChat").write_bytes(b"fakebin")

        created_tmps: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def _spy_mkdtemp(**kw):
            d = real_mkdtemp(**kw)
            created_tmps.append(Path(d))
            return d

        class _FakeProc:
            pid = 99999
            returncode = None
            terminated = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self.terminated = True

        fake_proc = _FakeProc()

        def _fake_run(cmd, *args, **kwargs):
            # 模拟 ditto 复制
            if cmd and cmd[0] == "ditto":
                dst = Path(cmd[2])
                (dst / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
                (dst / "Contents" / "MacOS" / "WeChat").write_bytes(b"fakebin")
            return mock.MagicMock(returncode=0, stdout="", stderr="")

        with mock.patch.object(macos_nosip, "check_environment", return_value={
                "supported": True, "ready": True, "wechat_app": str(fake_app), "free_gb": 50.0,
             }), \
             mock.patch.object(macos_nosip.tempfile, "mkdtemp", side_effect=_spy_mkdtemp), \
             mock.patch.object(macos_nosip.subprocess, "run", side_effect=_fake_run), \
             mock.patch.object(macos_nosip.subprocess, "Popen", return_value=fake_proc), \
             mock.patch.object(macos_nosip, "find_wechat_pids", return_value=[]), \
             mock.patch.object(macos_nosip.time, "sleep", return_value=None), \
             mock.patch.object(macos_nosip.macos_lldb, "_capture_passphrase_via_lldb", return_value=[]):
            with self.assertRaises(RuntimeError):
                macos_nosip.run_nosip_capture(
                    str(fake_db_dir), str(self.root / "out"), log_fn=lambda _m: None
                )

        self.assertTrue(fake_proc.terminated)
        self.assertEqual(len(created_tmps), 1)
        self.assertFalse(created_tmps[0].exists(), "失败退出时必须彻底删除临时微信副本目录")


if __name__ == "__main__":
    unittest.main()
