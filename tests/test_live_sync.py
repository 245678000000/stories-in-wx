"""后台近实时无感同步模块单元测试。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from siwx import live_sync, server
from siwx.sqlcipher import PAGE_SZ


def _make_fake_db(path: Path, salt: bytes = b"\x11" * 16, extra: bytes = b"") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = salt + b"\x22" * (PAGE_SZ - len(salt)) + extra
    path.write_bytes(data)


class LiveSyncTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        live_sync._reset_for_tests()

    def tearDown(self):
        live_sync._reset_for_tests()
        self._tmp.cleanup()

    def test_scan_snapshot_tracks_db_and_wal_changes(self):
        db_dir = self.root / "db_storage"
        msg_db = db_dir / "message" / "message_0.db"
        sns_db = db_dir / "sns" / "sns.db"
        _make_fake_db(msg_db, salt=b"\x01" * 16)
        _make_fake_db(sns_db, salt=b"\x02" * 16)
        # 无关小文件与非 .db 文件应被忽略
        (db_dir / "message" / "tiny.db").write_bytes(b"123")
        (db_dir / "message" / "message_0.db-shm").write_bytes(b"shm")

        snap1, perm1 = live_sync.scan_db_snapshot(str(db_dir))
        self.assertFalse(perm1)
        self.assertEqual(sorted(snap1.keys()), ["message/message_0.db", "sns/sns.db"])

        # 模拟微信向 message_0.db-wal 写入新消息
        wal = db_dir / "message" / "message_0.db-wal"
        wal.write_bytes(b"WAL_DATA_12345")
        snap2, perm2 = live_sync.scan_db_snapshot(str(db_dir))
        self.assertFalse(perm2)
        self.assertNotEqual(snap1["message/message_0.db"], snap2["message/message_0.db"])
        self.assertEqual(snap1["sns/sns.db"], snap2["sns/sns.db"])

    def test_incremental_targeted_decrypt_only_changed_db(self):
        db_dir = self.root / "db_storage"
        out_root = self.root / "output"
        data_dir = self.root / "data"
        msg_db = db_dir / "message" / "message_0.db"
        sns_db = db_dir / "sns" / "sns.db"
        _make_fake_db(msg_db, salt=b"\xaa" * 16)
        _make_fake_db(sns_db, salt=b"\xbb" * 16)

        calls = []

        def fake_decrypt_dir(_db_dir, _out_dir, log=print, entries=None, workers=None, use_cache=True):
            rels = [e.rel for e in (entries or [])]
            calls.append(rels)
            # 首启模拟全部命中缓存，后续增量模拟全部解密成功
            st_name = "cached" if len(calls) == 1 else "ok"
            return {
                "ok": len(rels) if st_name == "ok" else 0,
                "cached": len(rels) if st_name == "cached" else 0,
                "failed": 0,
                "skipped": 0,
                "files": [{"rel": r, "status": st_name} for r in rels],
            }

        with (
            mock.patch.object(live_sync._paths, "data_dir", return_value=data_dir),
            mock.patch.object(live_sync._paths, "out_root", return_value=out_root),
            mock.patch.object(live_sync, "find_wechat_data_dirs", return_value=[("wxid_demo", str(db_dir))]),
            mock.patch.object(live_sync, "find_wechat_pids", return_value=[1234]),
            mock.patch.object(live_sync.keystore, "load", return_value={"aa" * 16: {"key": "00" * 32}}),
            mock.patch.object(live_sync.extract, "decrypt_dir", side_effect=fake_decrypt_dir),
        ):
            # 第 1 轮：首启基线，两库全部校验但命中缓存，不递增 rev
            st0 = live_sync.check_once(debounce=False, force_initial=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(sorted(calls[0]), ["message/message_0.db", "sns/sns.db"])
            self.assertEqual(st0["rev"], 0)
            self.assertEqual(st0["chat_rev"], 0)

            # 第 2 轮：无任何文件变动，完全不调用 decrypt_dir
            st1 = live_sync.check_once(debounce=False)
            self.assertEqual(len(calls), 1)
            self.assertEqual(st1["rev"], 0)

            # 第 3 轮：仅修改 message_0.db-wal → 只定向解密 message/message_0.db
            (db_dir / "message" / "message_0.db-wal").write_bytes(b"new-msg-payload")
            st2 = live_sync.check_once(debounce=False)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1], ["message/message_0.db"])
            self.assertEqual(st2["rev"], 1)
            self.assertEqual(st2["chat_rev"], 1)
            self.assertEqual(st2["sns_rev"], 0)
            self.assertEqual(st2["updated_accounts"], ["wxid_demo"])

            # 第 4 轮：仅修改 sns.db-wal → 只定向解密 sns/sns.db，只递增 sns_rev
            (db_dir / "sns" / "sns.db-wal").write_bytes(b"new-sns-payload")
            st3 = live_sync.check_once(debounce=False)
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[2], ["sns/sns.db"])
            self.assertEqual(st3["rev"], 2)
            self.assertEqual(st3["chat_rev"], 1)
            self.assertEqual(st3["sns_rev"], 1)

    def test_permission_error_degrades_gracefully(self):
        db_dir = self.root / "db_storage"
        db_dir.mkdir(parents=True, exist_ok=True)
        with (
            mock.patch.object(live_sync, "find_wechat_data_dirs", return_value=[("wxid_demo", str(db_dir))]),
            mock.patch.object(live_sync, "find_wechat_pids", return_value=[1234]),
            mock.patch.object(live_sync.keystore, "load", return_value={"aa" * 16: {"key": "00" * 32}}),
            mock.patch.object(live_sync, "scan_db_snapshot", return_value=({}, True)),
        ):
            st = live_sync.check_once(debounce=False)
            self.assertTrue(st["permission_denied"])
            if sys.platform == "darwin":
                self.assertIn("完全磁盘访问权限", st["last_error"])
            else:
                self.assertIn("权限", st["last_error"])

    def test_skips_when_server_busy_without_dropping_change(self):
        db_dir = self.root / "db_storage"
        _make_fake_db(db_dir / "message" / "message_0.db", salt=b"\xaa" * 16)
        busy_flag = {"v": True}
        old_busy = live_sync._is_busy_cb
        live_sync._is_busy_cb = lambda: busy_flag["v"]
        try:
            with (
                mock.patch.object(live_sync, "find_wechat_data_dirs", return_value=[("wxid_demo", str(db_dir))]),
                mock.patch.object(live_sync, "find_wechat_pids", return_value=[1234]),
                mock.patch.object(live_sync.keystore, "load", return_value={"aa" * 16: {"key": "00" * 32}}),
                mock.patch.object(live_sync.extract, "decrypt_dir") as m_dec,
            ):
                live_sync.check_once(debounce=False)
                m_dec.assert_not_called()
        finally:
            live_sync._is_busy_cb = old_busy

    def test_http_endpoints_status_config_poke(self):
        data_dir = self.root / "data"
        client = server.app.test_client()
        with (
            mock.patch.object(live_sync._paths, "data_dir", return_value=data_dir),
            mock.patch.object(live_sync, "check_once", side_effect=lambda **kw: live_sync.get_status()),
        ):
            r = client.get("/api/live-sync/status")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["enabled"])

            r2 = client.post("/api/live-sync/config", json={"enabled": False})
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.get_json()["enabled"])
            self.assertFalse(live_sync.load_config()["enabled"])

            r3 = client.post("/api/live-sync/config", json={"enabled": True})
            self.assertEqual(r3.status_code, 200)
            self.assertTrue(r3.get_json()["enabled"])

            r4 = client.post("/api/live-sync/poke")
            self.assertEqual(r4.status_code, 200)
            self.assertIn("rev", r4.get_json())


if __name__ == "__main__":
    unittest.main()
