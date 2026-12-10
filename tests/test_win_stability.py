"""Windows 稳定性与核心后端并发底座改造单元测试。

覆盖：
1. Waitress WSGI 优先 + 无全局 StringIO 泄漏 + /api/health 零锁探活 + 异步 poke + Windows 增量同步文案/策略；
2. discover.py 仅扫描 Windows DRIVE_FIXED(3) 固定硬盘 + 注册表/Documents 定位，杜绝 26 盘符阻塞；
3. sqlcipher.py _read_page1 零整库拷贝 + os.replace 退避重试 + live_sync 单库冷却/异步回调 + api_chat 句柄关闭；
4. paths.py Windows frozen 目录优先级与真实写探针 + logging_setup 不可写目录安全回退；
5. 五大业务 SQLite 模块 WAL/busy_timeout/特殊字符安全 URI + live_alerts 纯 ctypes 唤起托盘微信 + pay_ledger/sns_archive 通知修复。
"""
import ctypes
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from siwx import (
    __version__,
    agent_hub,
    api_chat,
    discover,
    live_alerts,
    live_sync,
    logging_setup,
    paths,
    pay_ledger,
    server,
    sns_archive,
    sqlcipher,
    watch_history,
)


class TestServerHealthWsgiAndSync(unittest.TestCase):
    """验证 requirements/server 的 WSGI、/api/health、异步 poke 与 Windows 同步策略。"""

    def test_requirements_includes_waitress(self):
        req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("waitress>=3.0.0", req_text)

    def test_api_health_zero_scan_fast_response(self):
        client = server.app.test_client()
        with (
            mock.patch.object(server, "find_wechat_data_dirs", side_effect=AssertionError("不得扫描磁盘")),
            mock.patch.object(server, "find_wechat_pids", side_effect=AssertionError("不得扫描进程")),
        ):
            resp = client.get("/api/health")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual(data, {"ok": True, "pid": os.getpid(), "version": __version__})

    def test_serve_wsgi_prefers_waitress_and_falls_back(self):
        called = {}
        fake_waitress = types.ModuleType("waitress")

        def _fake_serve(app_obj, **kwargs):
            called["app"] = app_obj
            called["kwargs"] = kwargs

        fake_waitress.serve = _fake_serve
        with mock.patch.dict(sys.modules, {"waitress": fake_waitress}):
            server._serve_wsgi("127.0.0.1", 18799)
        self.assertIs(called["app"], server.app)
        self.assertEqual(called["kwargs"]["host"], "127.0.0.1")
        self.assertEqual(called["kwargs"]["port"], 18799)
        self.assertEqual(called["kwargs"]["threads"], 12)
        self.assertEqual(called["kwargs"]["channel_timeout"], 60)
        self.assertTrue(called["kwargs"]["_quiet"])

        # 未安装 waitress 时优雅回退 app.run(threaded=True)
        real_import = __import__

        def _deny_waitress(name, *a, **kw):
            if name == "waitress":
                raise ImportError("no waitress")
            return real_import(name, *a, **kw)

        with (
            mock.patch.dict(sys.modules, {"waitress": None}),
            mock.patch("builtins.__import__", side_effect=_deny_waitress),
            mock.patch.object(server.app, "run") as m_run,
        ):
            server._serve_wsgi("127.0.0.1", 18800)
            m_run.assert_called_once_with(
                host="127.0.0.1", port=18800, threaded=True, debug=False, use_reloader=False
            )

        # 源码 AST 层面确认 _serve_wsgi 与 _start_background_services 彻底移除全局 StringIO 重定向泄漏
        import ast
        tree = ast.parse((ROOT / "siwx" / "server.py").read_text(encoding="utf-8"))
        called_attrs = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                called_attrs.add(node.attr)
            elif isinstance(node, ast.Name):
                called_attrs.add(node.id)
        self.assertNotIn("redirect_stdout", called_attrs)
        self.assertNotIn("redirect_stderr", called_attrs)

    def test_api_live_sync_poke_is_async_non_blocking(self):
        live_sync._reset_for_tests()
        client = server.app.test_client()
        with mock.patch.object(live_sync, "check_once", side_effect=AssertionError("poke 不得同步阻塞执行 check_once")):
            resp = client.post("/api/live-sync/poke")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertIn("rev", data)
            self.assertTrue(live_sync._wake_event.is_set())
        live_sync._reset_for_tests()

    def test_windows_sync_permission_error_not_macos(self):
        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td) / "wxid_demo_a" / "db_storage"
            db_dir.mkdir(parents=True)
            old_job = dict(server._job)
            try:
                with (
                    mock.patch.object(server.sys, "platform", "win32"),
                    mock.patch.object(server, "find_wechat_data_dirs", return_value=[("wxid_demo_a", str(db_dir))]),
                    mock.patch.object(server, "collect_db_files", return_value=[]),
                    mock.patch.object(server.os, "listdir", side_effect=PermissionError("access denied")),
                    mock.patch.object(server, "_log"),
                ):
                    server._run_job("sync")
                err = str(server._job.get("error") or "")
                self.assertFalse(server._job.get("ok"))
                self.assertNotIn("macOS", err)
                self.assertNotIn("完全磁盘访问权限", err)
                self.assertTrue("权限" in err or "占用" in err, f"Windows 报错文案不清晰: {err}")
            finally:
                server._job.clear()
                server._job.update(old_job)

    def test_windows_sync_prefers_use_memory_false_first(self):
        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td) / "wxid_demo_a" / "db_storage"
            db_dir.mkdir(parents=True)
            fake_entry = sqlcipher.DbEntry("message/m0.db", db_dir / "m0.db", 4096, "aa" * 16, b"\xaa" * 4096)
            old_job = dict(server._job)
            try:
                # 场景 1：缓存命中（verified > 0）时，Windows 只调一次 use_memory=False，绝不扫内存
                calls_hit = []

                def _extract_hit(_db, _log_fn, entries=None, use_memory=True):
                    calls_hit.append(use_memory)
                    return {"verified": 1, "total_salts": 2}

                with (
                    mock.patch.object(server.sys, "platform", "win32"),
                    mock.patch.object(server, "find_wechat_data_dirs", return_value=[("wxid_demo_a", str(db_dir))]),
                    mock.patch.object(server, "collect_db_files", return_value=[fake_entry]),
                    mock.patch.object(server.extract, "extract_keys_for_dir", side_effect=_extract_hit),
                    mock.patch.object(server.extract, "decrypt_dir", return_value={"ok": 1, "cached": 0, "failed": 0}),
                    mock.patch.object(server, "_log"),
                ):
                    server._run_job("sync")
                self.assertEqual(calls_hit, [False])

                # 场景 2：缓存完全缺密钥（verified == 0）时，先 False 再回退 True 扫内存
                calls_miss = []

                def _extract_miss(_db, _log_fn, entries=None, use_memory=True):
                    calls_miss.append(use_memory)
                    return {"verified": 0 if not use_memory else 1, "total_salts": 1}

                with (
                    mock.patch.object(server.sys, "platform", "win32"),
                    mock.patch.object(server, "find_wechat_data_dirs", return_value=[("wxid_demo_a", str(db_dir))]),
                    mock.patch.object(server, "collect_db_files", return_value=[fake_entry]),
                    mock.patch.object(server.extract, "extract_keys_for_dir", side_effect=_extract_miss),
                    mock.patch.object(server.extract, "decrypt_dir", return_value={"ok": 1, "cached": 0, "failed": 0}),
                    mock.patch.object(server, "_log"),
                ):
                    server._run_job("sync")
                self.assertEqual(calls_miss, [False, True])
            finally:
                server._job.clear()
                server._job.update(old_job)

    def test_run_server_skips_tui_when_native_shell_or_non_tty(self):
        class _FakeThread:
            def __init__(self):
                self.joined = 0

            def is_alive(self):
                return self.joined == 0

            def join(self, timeout=None):
                self.joined += 1

        # 场景 1：SIWX_NATIVE_SHELL=1 跳过交互式 TUI 状态栏
        ft1 = _FakeThread()
        with (
            mock.patch.dict(os.environ, {"SIWX_NATIVE_SHELL": "1"}, clear=False),
            mock.patch.object(server, "_start_background_services", return_value=ft1) as m_start,
            mock.patch("siwx.tui.run_live_status", side_effect=AssertionError("原生壳下不得启动 TUI 状态栏")),
        ):
            server.run_server("127.0.0.1", 18799, open_browser=False)
            m_start.assert_called_once()
            self.assertEqual(ft1.joined, 1)

        # 场景 2：非 TTY（日志重定向）同样跳过 TUI 状态栏
        ft2 = _FakeThread()
        fake_out = mock.Mock()
        fake_out.isatty.return_value = False
        with (
            mock.patch.dict(os.environ, {"SIWX_NATIVE_SHELL": ""}, clear=False),
            mock.patch.object(server.sys, "stdout", fake_out),
            mock.patch.object(server, "_start_background_services", return_value=ft2),
            mock.patch("siwx.tui.run_live_status", side_effect=AssertionError("非 TTY 下不得启动 TUI 状态栏")),
        ):
            server.run_server("127.0.0.1", 18799, open_browser=False)
            self.assertEqual(ft2.joined, 1)


class TestDiscoverWinFixedDrives(unittest.TestCase):
    """验证 discover.py 仅枚举 Windows DRIVE_FIXED(3) 与注册表/Documents 优先定位。"""

    def test_win_fixed_drives_filters_only_drive_fixed(self):
        # 位掩码：C(2), D(3), E(4), Z(25)
        mask = (1 << 2) | (1 << 3) | (1 << 4) | (1 << 25)
        drive_types = {
            "C:\\": 3,  # DRIVE_FIXED
            "D:\\": 3,  # DRIVE_FIXED
            "E:\\": 2,  # DRIVE_REMOVABLE（休眠外接盘应跳过）
            "Z:\\": 4,  # DRIVE_REMOTE（断连网络盘应跳过）
        }
        probed = []

        class _FakeKernel32:
            GetLogicalDrives = mock.Mock(return_value=mask)

            @staticmethod
            def GetDriveTypeW(root):
                probed.append(root)
                return drive_types.get(root, 1)

        fake_windll = types.SimpleNamespace(kernel32=_FakeKernel32())
        with mock.patch.object(discover.ctypes, "windll", fake_windll, create=True):
            drives = discover._win_fixed_drives()

        self.assertEqual([str(d) for d in drives], ["C:\\", "D:\\"])
        self.assertNotIn("A:\\", probed)
        self.assertNotIn("B:\\", probed)
        self.assertEqual(probed, ["C:\\", "D:\\", "E:\\", "Z:\\"])

    def test_find_wechat_data_dirs_windows_uses_registry_and_docs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reg_wx = root / "reg_custom" / "xwechat_files"
            doc_wx = root / "docs_dir"
            (reg_wx / "wxid_demo_b" / "db_storage").mkdir(parents=True)
            (doc_wx / "WeChat Files" / "wxid_demo_c" / "db_storage").mkdir(parents=True)

            with (
                mock.patch.object(discover.platform, "system", return_value="Windows"),
                mock.patch.object(discover, "_win_documents_dir", return_value=doc_wx),
                mock.patch.object(discover, "_win_registry_wechat_dirs", return_value=[reg_wx]),
                mock.patch.object(discover, "_win_fixed_drives", return_value=[]),
                mock.patch.object(discover, "load_manual_data_dirs", return_value=[]),
                mock.patch.dict(os.environ, {"USERPROFILE": str(root / "empty_user")}),
            ):
                found = discover.find_wechat_data_dirs()

            wxids = [w for w, _ in found]
            self.assertIn("wxid_demo_b", wxids)
            self.assertIn("wxid_demo_c", wxids)

        # 确认不再在 find_wechat_data_dirs 中暴力遍历 26 盘符
        src = (ROOT / "siwx" / "discover.py").read_text(encoding="utf-8")
        fn_src = src.split("def find_wechat_data_dirs", 1)[1].split("def _normalize_input_path", 1)[0]
        self.assertNotIn("string.ascii_uppercase", fn_src)


class TestSqlcipherLiveSyncAndApiChat(unittest.TestCase):
    """验证 sqlcipher 零整库拷贝与 os.replace 重试、live_sync 冷却/异步回调、api_chat 句柄关闭。"""

    def test_read_page1_retries_without_shutil_copy2(self):
        import builtins

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "locked.db"
            payload = b"\xab" * 16 + b"\xcd" * (sqlcipher.PAGE_SZ - 16)
            p.write_bytes(payload)

            real_open = builtins.open
            calls = {"n": 0}

            def _flaky_open(file, *a, **kw):
                if str(file) == str(p) and calls["n"] < 2:
                    calls["n"] += 1
                    raise PermissionError("simulated lock")
                return real_open(file, *a, **kw)

            with (
                mock.patch.object(sqlcipher.shutil, "copy2", side_effect=AssertionError("严禁整库拷贝")),
                mock.patch.object(sqlcipher, "_read_page1_win32_shared", return_value=None),
                mock.patch.object(sqlcipher.time, "sleep"),
                mock.patch("builtins.open", side_effect=_flaky_open),
            ):
                got = sqlcipher._read_page1(p)
            self.assertEqual(got, payload)
            self.assertEqual(calls["n"], 2)

    def test_replace_with_retry_handles_permission_error(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "a.part"
            dst = Path(td) / "a.db"
            src.write_bytes(b"new-data")
            dst.write_bytes(b"old-data")

            real_replace = os.replace
            attempts = {"n": 0}
            sleeps = []

            def _flaky_replace(s, d):
                attempts["n"] += 1
                if attempts["n"] <= 3:
                    raise PermissionError("WinError 32: file in use")
                return real_replace(s, d)

            with (
                mock.patch.object(sqlcipher.os, "replace", side_effect=_flaky_replace),
                mock.patch.object(sqlcipher.time, "sleep", side_effect=sleeps.append),
            ):
                sqlcipher._replace_with_retry(src, dst, max_attempts=6)

            self.assertEqual(attempts["n"], 4)
            self.assertEqual(len(sleeps), 3)
            self.assertEqual(dst.read_bytes(), b"new-data")

            # 持续锁死耗尽重试后必须抛出 PermissionError
            src2 = Path(td) / "b.part"
            src2.write_bytes(b"x")
            with (
                mock.patch.object(sqlcipher.os, "replace", side_effect=PermissionError("still locked")),
                mock.patch.object(sqlcipher.time, "sleep"),
            ):
                with self.assertRaises(PermissionError):
                    sqlcipher._replace_with_retry(src2, dst, max_attempts=6)

    def test_live_sync_failed_db_cooldown_and_recovery(self):
        live_sync._reset_for_tests()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_dir = root / "db_storage"
            msg_db = db_dir / "message" / "message_0.db"
            msg_db.parent.mkdir(parents=True)
            msg_db.write_bytes(b"\x11" * 16 + b"\x22" * (sqlcipher.PAGE_SZ - 16))
            calls = []
            now_clock = {"t": 1000.0}

            def _fake_decrypt(_db_dir, _out_dir, log=print, entries=None, workers=None, use_cache=True):
                rels = [e.rel for e in (entries or [])]
                calls.append(rels)
                # 首次模拟 NTFS 独占锁失败，冷却结束后第二次模拟成功
                st = "failed" if len(calls) == 1 else "ok"
                return {
                    "ok": 0 if st == "failed" else 1,
                    "cached": 0,
                    "failed": 1 if st == "failed" else 0,
                    "skipped": 0,
                    "files": [{"rel": r, "status": st, "error": "PermissionError"} for r in rels],
                }

            with (
                mock.patch.object(live_sync._paths, "out_root", return_value=root / "output"),
                mock.patch.object(live_sync, "find_wechat_data_dirs", return_value=[("wxid_cool", str(db_dir))]),
                mock.patch.object(live_sync, "find_wechat_pids", return_value=[888]),
                mock.patch.object(live_sync.keystore, "load", return_value={"11" * 16: {"key": "00" * 32}}),
                mock.patch.object(live_sync.extract, "decrypt_dir", side_effect=_fake_decrypt),
                mock.patch.object(live_sync.time, "monotonic", side_effect=lambda: now_clock["t"]),
                mock.patch.object(live_sync, "_dispatch_post_callbacks"),
            ):
                # 第 1 轮：失败，进入 15s 冷却
                live_sync.check_once(debounce=False, force_initial=True)
                self.assertEqual(len(calls), 1)

                # 2 秒后再检查：仍在冷却期内，绝不重复触发解密
                now_clock["t"] += 2.0
                live_sync.check_once(debounce=False)
                self.assertEqual(len(calls), 1)

                # 越过冷却期（+20s）：自动恢复重试并成功清冷却
                now_clock["t"] += 20.0
                st2 = live_sync.check_once(debounce=False)
                self.assertEqual(len(calls), 2)
                self.assertEqual(st2["rev"], 1)
                self.assertFalse(live_sync._is_in_cooldown("wxid_cool", "message/message_0.db", now_clock["t"]))
        live_sync._reset_for_tests()

    def test_live_sync_windows_permission_message(self):
        with mock.patch.object(live_sync.sys, "platform", "win32"):
            msg = live_sync._permission_denied_message()
            self.assertNotIn("macOS", msg)
            self.assertNotIn("完全磁盘访问权限", msg)
            self.assertIn("权限", msg)
        with mock.patch.object(live_sync.sys, "platform", "darwin"):
            msg_mac = live_sync._permission_denied_message()
            self.assertIn("完全磁盘访问权限", msg_mac)

    def test_live_sync_post_callbacks_do_not_hold_sync_lock(self):
        live_sync._reset_for_tests()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_dir = root / "db_storage"
            msg_db = db_dir / "message" / "message_0.db"
            msg_db.parent.mkdir(parents=True)
            msg_db.write_bytes(b"\x33" * 16 + b"\x44" * (sqlcipher.PAGE_SZ - 16))

            done_ev = threading.Event()
            lock_was_free = {"v": False}
            cb_thread = {"name": ""}

            def _fake_pay_cb(_wxid, _rels, is_initial=False):
                cb_thread["name"] = threading.current_thread().name
                acquired = live_sync._sync_lock.acquire(blocking=False)
                if acquired:
                    lock_was_free["v"] = True
                    live_sync._sync_lock.release()
                done_ev.set()

            def _fake_dec(_db_dir, _out_dir, log=print, entries=None, workers=None, use_cache=True):
                rels = [e.rel for e in (entries or [])]
                return {"ok": len(rels), "cached": 0, "failed": 0, "skipped": 0,
                        "files": [{"rel": r, "status": "ok"} for r in rels]}

            with (
                mock.patch.object(live_sync._paths, "out_root", return_value=root / "output"),
                mock.patch.object(live_sync, "find_wechat_data_dirs", return_value=[("wxid_cb", str(db_dir))]),
                mock.patch.object(live_sync, "find_wechat_pids", return_value=[999]),
                mock.patch.object(live_sync.keystore, "load", return_value={"33" * 16: {"key": "00" * 32}}),
                mock.patch.object(live_sync.extract, "decrypt_dir", side_effect=_fake_dec),
                mock.patch.object(watch_history, "on_sync_updated"),
                mock.patch.object(live_alerts, "on_sync_updated"),
                mock.patch.object(sns_archive, "on_sync_updated"),
                mock.patch.object(pay_ledger, "on_sync_updated", side_effect=_fake_pay_cb),
            ):
                live_sync.check_once(debounce=False, force_initial=True)
                self.assertTrue(done_ev.wait(timeout=3.0), "异步后置回调未在 3 秒内触发")
                self.assertTrue(lock_was_free["v"], "后置回调执行期间 _sync_lock 必须已释放")
                self.assertEqual(cb_thread["name"], "siwx-live-sync-post")
        live_sync._reset_for_tests()

    def test_api_chat_accounts_closes_conn_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            sdb = out_root / "wxid_example_01" / "session" / "session.db"
            sdb.parent.mkdir(parents=True)
            # 建空库（缺 SessionTable），触发 sqlite3.OperationalError
            with closing(sqlite3.connect(sdb)) as c:
                c.execute("CREATE TABLE dummy (id INTEGER)")
                c.commit()

            closed_flags = []
            real_connect = sqlite3.connect

            class _TrackedConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, *a, **kw):
                    return self._inner.execute(*a, **kw)

                def close(self):
                    closed_flags.append(True)
                    return self._inner.close()

            def _wrapped_connect(*a, **kw):
                return _TrackedConn(real_connect(*a, **kw))

            client = server.app.test_client()
            with (
                mock.patch.object(api_chat, "_out_root", return_value=out_root),
                mock.patch.object(api_chat, "_accounts", return_value=["wxid_example_01"]),
                mock.patch.object(api_chat.sqlite3, "connect", side_effect=_wrapped_connect),
            ):
                resp = client.get("/api/chat/accounts")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["accounts"], [{"wxid": "wxid_example_01", "sessions": 0}])
                self.assertEqual(closed_flags, [True], "异常路径必须关闭 session.db 连接")


class TestPathsAndLoggingFallback(unittest.TestCase):
    """验证 paths.py 在 Windows frozen 下默认目录逻辑与 logging_setup 不可写回退。"""

    def setUp(self):
        paths._PATH_CACHE.clear()

    def tearDown(self):
        paths._PATH_CACHE.clear()

    def test_win_frozen_app_root_priority_and_portable_legacy(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            exe_dir = base / "ProgramFiles" / "SIWX"
            exe_dir.mkdir(parents=True)
            fake_exe = exe_dir / "stories-in-wx.exe"
            fake_exe.write_bytes(b"")
            local_app = base / "LocalAppData"
            custom_root = base / "CustomRoot"
            custom_root.mkdir()

            env_base = {"LOCALAPPDATA": str(local_app), "SIWX_ROOT": "", "SIWX_DATA_DIR": ""}
            with (
                mock.patch.dict(os.environ, env_base, clear=False),
                mock.patch.object(paths.sys, "frozen", True, create=True),
                mock.patch.object(paths.sys, "platform", "win32"),
                mock.patch.object(paths.sys, "executable", str(fake_exe)),
            ):
                # 1. 默认无 .portable 也无历史 output/ -> 落到 %LOCALAPPDATA%\stories-in-wx
                self.assertEqual(paths.app_root(), local_app / "stories-in-wx")

                # 2. 存在 .portable 且可写 -> 沿用 exe 所在目录
                (exe_dir / ".portable").write_text("", encoding="utf-8")
                self.assertEqual(paths.app_root(), exe_dir.resolve())

                # 3. 存在 .portable 但 exe 目录只读 -> 回落到 %LOCALAPPDATA%\stories-in-wx
                with mock.patch.object(paths, "_probe_dir_writable", return_value=False):
                    self.assertEqual(paths.app_root(), local_app / "stories-in-wx")
                (exe_dir / ".portable").unlink()

                # 4. 存在历史 output/ 且可写 -> 兼容沿用 exe 所在目录
                (exe_dir / "output").mkdir()
                self.assertEqual(paths.app_root(), exe_dir.resolve())

                # 5. 显式 SIWX_ROOT 优先级最高
                with mock.patch.dict(os.environ, {"SIWX_ROOT": str(custom_root)}, clear=False):
                    self.assertEqual(paths.app_root(), custom_root)

            # 6. onedir 形态（<root>\siwx-backend\siwx-backend.exe）下识别外壳根目录 .portable 与 output/
            shell_root = base / "PortableShell"
            backend_dir = shell_root / "siwx-backend"
            backend_dir.mkdir(parents=True)
            backend_exe = backend_dir / "siwx-backend.exe"
            backend_exe.write_bytes(b"")
            with (
                mock.patch.dict(os.environ, env_base, clear=False),
                mock.patch.object(paths.sys, "frozen", True, create=True),
                mock.patch.object(paths.sys, "platform", "win32"),
                mock.patch.object(paths.sys, "executable", str(backend_exe)),
            ):
                self.assertEqual(paths.app_root(), local_app / "stories-in-wx")
                (shell_root / ".portable").write_text("", encoding="utf-8")
                self.assertEqual(paths.app_root(), shell_root.resolve())
                (shell_root / ".portable").unlink()
                (shell_root / "output").mkdir()
                self.assertEqual(paths.app_root(), shell_root.resolve())

    def test_win_writable_fallback_does_not_trust_os_access(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            primary = base / "readonly_like"
            primary.mkdir()
            local_app = base / "LocalAppData"

            def _fake_probe(target: Path) -> bool:
                return Path(target) != primary

            with (
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app), "SIWX_DATA_DIR": ""}, clear=False),
                mock.patch.object(paths.sys, "platform", "win32"),
                mock.patch.object(paths.os, "access", return_value=True),  # 模拟 Windows os.access 假阳性
                mock.patch.object(paths, "_probe_dir_writable", side_effect=_fake_probe),
            ):
                got = paths._writable_fallback("output", primary)
                self.assertEqual(got, local_app / "stories-in-wx" / "output")

    def test_logging_setup_falls_back_to_data_dir_without_crashing(self):
        import logging

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ro_root = base / "ro_app"
            ro_root.mkdir()
            data_dir = base / "local_data"

            logger = logging.getLogger("siwx")
            old_handlers = list(logger.handlers)
            old_crash = logging_setup._CRASH_FH
            logger.handlers = []
            try:
                real_mkdir = Path.mkdir

                def _deny_ro_logs(self_p, *a, **kw):
                    if str(self_p).startswith(str(ro_root / "logs")):
                        raise PermissionError("read-only Program Files")
                    return real_mkdir(self_p, *a, **kw)

                with (
                    mock.patch.object(logging_setup._paths, "app_root", return_value=ro_root),
                    mock.patch.object(logging_setup._paths, "data_dir", return_value=data_dir),
                    mock.patch.object(Path, "mkdir", _deny_ro_logs),
                ):
                    logging_setup.setup_file_logger()
                    logging_setup.install_crash_hooks()

                file_handlers = [
                    h for h in logger.handlers if getattr(h, "baseFilename", None)
                ]
                self.assertTrue(file_handlers, "回退后应成功挂载文件日志 handler")
                self.assertTrue(
                    str(file_handlers[0].baseFilename).startswith(str(data_dir / "logs")),
                    f"siwx.log 应回退至 data_dir/logs，实际: {file_handlers[0].baseFilename}",
                )
                self.assertTrue((data_dir / "logs" / "crash.log").is_file())
            finally:
                for h in logger.handlers:
                    try:
                        h.close()
                    except Exception:
                        pass
                logger.handlers = old_handlers
                if logging_setup._CRASH_FH is not None and logging_setup._CRASH_FH is not old_crash:
                    try:
                        logging_setup._CRASH_FH.close()
                    except Exception:
                        pass
                logging_setup._CRASH_FH = old_crash


class TestSqliteWalUriAndWindowsNotifications(unittest.TestCase):
    """验证 5 个自建业务库 WAL/busy_timeout/特殊字符 URI 与 Windows 唤起/通知修复。"""

    def test_five_business_modules_wal_busy_timeout_and_special_uri(self):
        with tempfile.TemporaryDirectory() as td:
            # 构造含 #、%、空格（POSIX 额外含 ?；Windows NTFS 禁止文件名出现 ?，改用 &）的极端目录名，
            # 验证 as_uri() + "?mode=ro" 完全可用
            dir_name = "user #1 %20 &data" if os.name == "nt" else "user #1 %20 ?data"
            weird_dir = Path(td) / dir_name
            weird_dir.mkdir(parents=True)

            modules = [
                ("agent_hub", agent_hub),
                ("watch_history", watch_history),
                ("live_alerts", live_alerts),
                ("sns_archive", sns_archive),
                ("pay_ledger", pay_ledger),
            ]
            for name, mod in modules:
                dbp = weird_dir / f"{name}.sqlite"
                with closing(mod._open_rw_db(dbp)) as wconn:
                    mode = wconn.execute("PRAGMA journal_mode").fetchone()[0]
                    busy = wconn.execute("PRAGMA busy_timeout").fetchone()[0]
                    self.assertEqual(str(mode).lower(), "wal", f"{name} 未开启 WAL")
                    self.assertGreaterEqual(int(busy), 5000, f"{name} busy_timeout 不足 5000")
                    wconn.execute("CREATE TABLE t_check (k TEXT PRIMARY KEY)")
                    wconn.execute("INSERT INTO t_check VALUES (?)", (name,))
                    wconn.commit()

                uri = mod._sqlite_ro_uri(dbp)
                self.assertIn("%23", uri, f"{name} URI 未编码 #")
                self.assertIn("%2520", uri.upper(), f"{name} URI 未编码 %")
                if os.name != "nt":
                    self.assertIn("%3F", uri.upper(), f"{name} URI 未编码 ?")
                self.assertTrue(uri.endswith("?mode=ro"))
                with closing(mod._open_ro_db(dbp)) as rconn:
                    row = rconn.execute("SELECT k FROM t_check").fetchone()
                    self.assertEqual(row, (name,))
                    rbusy = rconn.execute("PRAGMA busy_timeout").fetchone()[0]
                    self.assertGreaterEqual(int(rbusy), 5000)

    def test_live_alerts_win32_activate_no_add_type_and_tray_window(self):
        src = (ROOT / "siwx" / "live_alerts.py").read_text(encoding="utf-8")
        self.assertNotIn("Add-Type @'", src)

        actions = []

        class _FakeUser32:
            def EnumWindows(self, cb, lparam):
                # 模拟一个隐藏在托盘的微信主窗口 hwnd=0x123400
                cb(0x123400, lparam)
                return 1

            def GetClassNameW(self, hwnd, buf, max_len):
                s = "WeChatMainWndForPC"
                buf.value = s
                return len(s)

            def GetWindowTextW(self, hwnd, buf, max_len):
                buf.value = "微信"
                return 2

            def GetWindowThreadProcessId(self, hwnd, pid_ptr):
                if pid_ptr:
                    ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = 4242
                return 77

            def IsWindowVisible(self, hwnd):
                return 0  # 模拟隐藏到系统托盘

            def IsIconic(self, hwnd):
                return 1

            def ShowWindow(self, hwnd, cmd):
                actions.append(("ShowWindow", int(hwnd), int(cmd)))
                return 1

            def BringWindowToTop(self, hwnd):
                actions.append(("BringWindowToTop", int(hwnd)))
                return 1

            def SetForegroundWindow(self, hwnd):
                actions.append(("SetForegroundWindow", int(hwnd)))
                return 1

            def FindWindowW(self, cls, title):
                return 0

            def GetForegroundWindow(self):
                return 0

            def AttachThreadInput(self, a, b, attach):
                return 1

        class _FakeKernel32:
            def GetCurrentThreadId(self):
                return 88

        fake_windll = types.SimpleNamespace(user32=_FakeUser32(), kernel32=_FakeKernel32())
        with (
            mock.patch.object(live_alerts.platform, "system", return_value="Windows"),
            mock.patch.object(live_alerts.ctypes, "windll", fake_windll, create=True),
            mock.patch.object(discover, "find_wechat_pids", return_value=[4242]),
            mock.patch.object(live_alerts.subprocess, "run", side_effect=AssertionError("不得调用 PowerShell")),
        ):
            res = live_alerts.activate_wechat_window()

        self.assertTrue(res["ok"], res)
        self.assertIn(("ShowWindow", 0x123400, 5), actions)
        self.assertIn(("ShowWindow", 0x123400, 9), actions)
        self.assertIn(("SetForegroundWindow", 0x123400), actions)

    def test_pay_ledger_budget_notify_reuses_live_alerts_and_fallback_waits_4500ms(self):
        # 1. 优先复用 live_alerts.send_system_notification
        with mock.patch.object(live_alerts, "send_system_notification") as m_notify:
            pay_ledger._send_budget_notify("超支测试", "今日已超支")
            m_notify.assert_called_once()
            _, kw = m_notify.call_args
            self.assertEqual(kw["title"], "超支测试")
            self.assertEqual(kw["body"], "今日已超支")

        # 2. 源码确认气泡销毁等待已增至 4500ms（不再是 300ms）
        pay_src = (ROOT / "siwx" / "pay_ledger.py").read_text(encoding="utf-8")
        self.assertNotIn("Start-Sleep -Milliseconds 300", pay_src)
        self.assertIn("Start-Sleep -Milliseconds 4500", pay_src)
        self.assertGreaterEqual(live_alerts._WIN_BALLOON_WAIT_MS, 4500)

    def test_sns_archive_calls_send_system_notification(self):
        now_ts = int(time.time())
        with (
            mock.patch.object(sns_archive.validate, "account_dir", return_value=None),
            mock.patch.object(sns_archive.sns, "parse_timeline", return_value={"content_desc": "今天去海边看日落"}),
            mock.patch.object(live_alerts, "send_system_notification") as m_notify,
        ):
            sns_archive._notify_new_posts("wxid_example_01", [(123, "wxid_friend", now_ts, b"xml")])
            m_notify.assert_called_once()
            _, kw = m_notify.call_args
            self.assertIn("wxid_friend", kw["title"])
            self.assertIn("海边看日落", kw["body"])

        sns_src = (ROOT / "siwx" / "sns_archive.py").read_text(encoding="utf-8")
        self.assertNotIn("_send_desktop_notification", sns_src)

    def test_no_gbk_fragile_glyphs_in_modified_modules(self):
        fragile = "✓✔✗✘▸✦⚠"
        targets = [
            "siwx/server.py", "siwx/discover.py", "siwx/sqlcipher.py",
            "siwx/live_sync.py", "siwx/paths.py", "siwx/logging_setup.py",
            "siwx/api_chat.py", "siwx/agent_hub.py", "siwx/watch_history.py",
            "siwx/live_alerts.py", "siwx/sns_archive.py", "siwx/pay_ledger.py",
        ]
        for rel in targets:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for ch in fragile:
                self.assertNotIn(ch, text, f"{rel} 含有 GBK 脆弱字符 {ch!r}")


if __name__ == "__main__":
    unittest.main()
