"""Windows 必崩功能、子进程与媒体链路修复专项回归测试套件。

覆盖以下核心改造项（零真实个人数据，全合成夹具与跨平台 mock）：
1. voice_stt 对接 voice.get_voice / transcode_voice、Windows 平台引导与 whisper-cli 参数；
2. doc_export / annual_render / daily_render 无头浏览器独立 --user-data-dir、UTF-8 与 Word 字体/图片优雅降级；
3. import_decrypted 彻底移除 tkinter、Windows ctypes 原生目录选择结构体与 STA 流程、Linux 回退；
4. media 多盘符/注册表/进程 VoipEngine.dll 探测、wxgf-daemon JSON 行协议复用、崩溃自动重建、空闲回收与 run.py 入口；
5. winproc 64 位 ctypes argtypes/restype 完整签名验证；
6. ai_runner stderr 并发排空防死锁 + CREATE_NO_WINDOW、ai_providers Windows CLI 目录补全；
7. cloud_sync Windows 注册表系统代理、本地云盘目录、winget 提示与 rclone 子进程标志；
8. backup taskkill CREATE_NO_WINDOW 与 timeout=10；
9. export_stream 零值/负值/极大值/OSError 异常时间戳安全导出（TXT/CSV/MD）；
10. auto_update 热重启 --wait-pid、setup.exe 静默安装、portable.zip 安全解压与 run.py --wait-pid 轮询等待。
"""
from __future__ import annotations

import base64
import ctypes
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from siwx import (  # noqa: E402
    ai_providers,
    ai_runner,
    annual_render,
    auto_update,
    backup,
    cloud_sync,
    daily_render,
    doc_export,
    export_stream,
    import_decrypted,
    media,
    paths,
    voice,
    voice_stt,
    winproc,
)

RUN_PY = ROOT / "run.py"

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02"
    b"\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x0eIDATx\x9cc\xf8\xcf"
    b"\xc0\xc0\x00\x00\x00\x06\x00\x02\x01\xe2\x1b\x9b\xa4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _load_run_module_ns() -> dict:
    ns = {"__name__": "run_under_test", "__file__": str(RUN_PY)}
    exec(compile(RUN_PY.read_text(encoding="utf-8"), "run.py", "exec"), ns)
    return ns


class TestVoiceSttFixes(unittest.TestCase):
    """改造项 1：voice_stt 对接 voice.get_voice / transcode_voice 与 Windows 适配。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.p_data = mock.patch.object(paths, "data_dir", return_value=self.root / "data")
        self.p_out = mock.patch.object(paths, "out_root", return_value=self.root / "output")
        self.p_data.start()
        self.p_out.start()

    def tearDown(self):
        self.p_data.stop()
        self.p_out.stop()
        self._tmp.cleanup()

    def test_transcribe_message_calls_real_voice_functions(self):
        acc_dir = self.root / "output" / "wxid_demo_a"
        msg_dir = acc_dir / "message"
        msg_dir.mkdir(parents=True)

        # 构造含 WAV 载荷的 VoiceInfo 测试库，真实走 voice.get_voice + voice.transcode_voice
        wav_bytes = voice.pcm_to_wav(b"\x00\x01" * 800)
        with closing(sqlite3.connect(msg_dir / "media_0.db")) as conn:
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (1, 'wxid_friend_01')")
            conn.execute(
                "CREATE TABLE VoiceInfo ("
                "chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, "
                "svr_id INTEGER, voice_data BLOB, data_index TEXT)"
            )
            conn.execute(
                "INSERT INTO VoiceInfo VALUES (1, 1765195200, 7, 9001, ?, '')",
                (wav_bytes,),
            )
            conn.commit()

        with mock.patch.object(voice_stt, "_run_offline_stt", return_value=("你好世界", "Faster-Whisper")) as m_stt:
            res = voice_stt.transcribe_message(
                "wxid_demo_a",
                "wxid_friend_01",
                local_id=7,
                ts=1765195200,
                svr_id="9001",
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["text"], "你好世界")
        self.assertEqual(res["engine"], "Faster-Whisper")
        self.assertFalse(res["cached"])
        m_stt.assert_called_once()
        self.assertTrue(m_stt.call_args[0][0].startswith(b"RIFF"))

        # 再次调用应命中本地缓存，不再重复转写
        with mock.patch.object(voice_stt, "_run_offline_stt", side_effect=AssertionError("不应重复转写")):
            res2 = voice_stt.transcribe_message(
                "wxid_demo_a", "wxid_friend_01", local_id=7, ts=1765195200, svr_id="9001"
            )
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["cached"])
        self.assertEqual(res2["text"], "你好世界")

    def test_windows_detect_engine_recommends_faster_whisper_not_mlx(self):
        with mock.patch.object(voice_stt.sys, "platform", "win32"), \
             mock.patch.object(voice_stt.platform, "machine", return_value="AMD64"), \
             mock.patch.object(voice_stt.shutil, "which", return_value=None), \
             mock.patch.dict(sys.modules, {"faster_whisper": None, "mlx_whisper": None}):
            eng = voice_stt.detect_engine()
        self.assertFalse(eng["available"])
        self.assertNotIn("mlx-whisper", eng["label"])
        self.assertNotIn("mlx-whisper", eng["install_hint"])
        self.assertIn("faster-whisper", eng["install_hint"])

    def test_whisper_cli_command_format_and_utf8_no_window(self):
        wav = voice.pcm_to_wav(b"\x00\x00" * 100)
        captured = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            # 模拟 whisper-cli 写出 -of 对应的 .txt 文件
            of_idx = cmd.index("-of")
            Path(cmd[of_idx + 1] + ".txt").write_text("离线中文转写结果\n", encoding="utf-8")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        fake_model = self.root / "ggml-small.bin"
        fake_model.write_bytes(b"fake")
        with mock.patch.object(
            voice_stt,
            "detect_engine",
            return_value={"available": True, "engine": "whisper-cli", "path": "C:/tools/whisper-cli.exe"},
        ), mock.patch.object(voice_stt.platform, "system", return_value="Windows"), \
             mock.patch.object(voice_stt, "_find_whisper_cpp_model", return_value=str(fake_model)), \
             mock.patch.object(voice_stt.subprocess, "run", side_effect=_fake_run):
            text, eng_name = voice_stt._run_offline_stt(wav, language="zh")

        self.assertEqual(text, "离线中文转写结果")
        self.assertEqual(eng_name, "whisper-cli")
        self.assertIn("-f", captured["cmd"])
        self.assertIn("-otxt", captured["cmd"])
        self.assertIn("-of", captured["cmd"])
        self.assertIn("-m", captured["cmd"])
        self.assertEqual(captured["kwargs"].get("encoding"), "utf-8")
        self.assertEqual(captured["kwargs"].get("errors"), "replace")
        self.assertIn("creationflags", captured["kwargs"])


class TestHeadlessBrowserAndDocxFixes(unittest.TestCase):
    """改造项 2：无头浏览器独立 --user-data-dir、UTF-8、CREATE_NO_WINDOW 与 Word 导出兼容。"""

    def test_doc_export_pdf_uses_isolated_user_data_dir_and_utf8(self):
        with tempfile.TemporaryDirectory() as td:
            out_pdf = Path(td) / "out.pdf"
            captured = {}

            def _fake_run(cmd, **kwargs):
                captured["cmd"] = list(cmd)
                captured["kwargs"] = dict(kwargs)
                pdf_arg = next(a for a in cmd if a.startswith("--print-to-pdf="))
                Path(pdf_arg.split("=", 1)[1]).write_bytes(b"%PDF-1.4\n" + b"0" * 200)
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.object(daily_render, "find_headless_browser", return_value="msedge.exe"), \
                 mock.patch.object(doc_export.platform, "system", return_value="Windows"), \
                 mock.patch.object(doc_export.subprocess, "run", side_effect=_fake_run):
                res = doc_export.render_html_to_pdf("<html><body>hello</body></html>", out_pdf)

            self.assertEqual(res, out_pdf)
            udir_args = [a for a in captured["cmd"] if a.startswith("--user-data-dir=")]
            self.assertEqual(len(udir_args), 1)
            self.assertIn("siwx_chrome_", udir_args[0])
            self.assertEqual(captured["kwargs"].get("encoding"), "utf-8")
            self.assertEqual(captured["kwargs"].get("errors"), "replace")
            self.assertIn("creationflags", captured["kwargs"])

    def test_annual_render_uses_distinct_user_data_dirs_across_slides(self):
        seen_dirs: list[str] = []
        lock = threading.Lock()

        def _fake_run(cmd, **kwargs):
            udir = next(a for a in cmd if a.startswith("--user-data-dir="))
            shot = next(a for a in cmd if a.startswith("--screenshot="))
            self.assertEqual(kwargs.get("encoding"), "utf-8")
            self.assertEqual(kwargs.get("errors"), "replace")
            self.assertIn("creationflags", kwargs)
            with lock:
                seen_dirs.append(udir)
            Path(shot.split("=", 1)[1]).write_bytes(_TINY_PNG + b"\x00" * 160)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        slides = [
            {"filename": f"0{i}.png", "title": f"幕{i}", "html": f"<div>slide {i}</div>"}
            for i in range(1, 5)
        ]
        with mock.patch.object(daily_render, "find_headless_browser", return_value="msedge.exe"), \
             mock.patch.object(annual_render.platform, "system", return_value="Windows"), \
             mock.patch.object(annual_render.subprocess, "run", side_effect=_fake_run):
            zip_bytes, manifest = annual_render.render_annual_images_zip(slides, year=2026)

        self.assertEqual(len(manifest), 4)
        self.assertEqual(len(seen_dirs), 4)
        self.assertEqual(len(set(seen_dirs)), 4, "4 线程并发必须各自使用独立 --user-data-dir")
        self.assertTrue(len(zip_bytes) > 100)

    def test_daily_render_png_and_clipboard_pass_user_data_dir_and_no_window(self):
        captured = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            shot = next(a for a in cmd if a.startswith("--screenshot="))
            Path(shot.split("=", 1)[1]).write_bytes(_TINY_PNG + b"\x00" * 160)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(daily_render, "find_headless_browser", return_value="msedge.exe"), \
             mock.patch.object(daily_render.platform, "system", return_value="Windows"), \
             mock.patch.object(daily_render.subprocess, "run", side_effect=_fake_run):
            data, w, h = daily_render.render_html_to_png("<html><body>hi</body></html>")

        self.assertEqual((w, h), (2, 2))
        self.assertTrue(any(a.startswith("--user-data-dir=") and "siwx_chrome_" in a for a in captured["cmd"]))
        self.assertEqual(captured["kwargs"].get("encoding"), "utf-8")
        self.assertEqual(captured["kwargs"].get("errors"), "replace")
        self.assertIn("creationflags", captured["kwargs"])

        # Windows 剪贴板 PowerShell 调用同样应带 CREATE_NO_WINDOW 与 UTF-8
        clip_cap = {}

        def _fake_clip(cmd, **kwargs):
            clip_cap["cmd"] = cmd
            clip_cap["kwargs"] = kwargs
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(daily_render.platform, "system", return_value="Windows"), \
             mock.patch.object(daily_render.subprocess, "run", side_effect=_fake_clip):
            daily_render.copy_png_to_clipboard(_TINY_PNG)
        self.assertEqual(clip_cap["cmd"][0], "powershell")
        self.assertIn("creationflags", clip_cap["kwargs"])
        self.assertEqual(clip_cap["kwargs"].get("encoding"), "utf-8")

    def test_docx_font_microsoft_yahei_and_windows_webp_graceful_skip(self):
        styles = doc_export.DocxBuilder._styles_xml()
        self.assertIn('w:ascii="Microsoft YaHei"', styles)
        self.assertIn('w:eastAsia="Microsoft YaHei"', styles)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            webp = root / "pic.webp"
            webp.write_bytes(b"RIFF\x20\x00\x00\x00WEBP" + b"\x00" * 32)
            png = root / "ok.png"
            png.write_bytes(_TINY_PNG)

            builder = doc_export.DocxBuilder(title="兼容测试")
            with mock.patch.object(doc_export.platform, "system", return_value="Windows"), \
                 mock.patch.object(doc_export.DocxBuilder, "_convert_to_png_pillow", return_value=None):
                added = builder.add_images([webp, png])
            self.assertEqual(added, 1)
            self.assertEqual(builder.skipped_images, 1)
            out = root / "out.docx"
            builder.save(out)
            self.assertTrue(out.is_file())


class TestRemoveTkinterImportDecrypted(unittest.TestCase):
    """改造项 3：import_decrypted 彻底移除 tkinter 并使用原生 Win32/Linux 文件夹选择。"""

    def test_no_tkinter_reference_in_source(self):
        src = (ROOT / "siwx" / "import_decrypted.py").read_text(encoding="utf-8")
        self.assertNotIn("tkinter", src.lower())
        self.assertNotIn("askdirectory", src)

    def test_windows_browseinfow_struct_and_sta_dialog_flow(self):
        fields = dict(import_decrypted._BROWSEINFOW._fields_)
        self.assertEqual(fields["hwndOwner"], ctypes.c_void_p)
        self.assertEqual(fields["lpszTitle"], ctypes.c_wchar_p)
        self.assertEqual(fields["ulFlags"], ctypes.c_uint32)

        events: list[str] = []

        class _FakeFn:
            def __init__(self, impl):
                self._impl = impl
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._impl(*args)

        class _FakeOle32:
            def __init__(self):
                self.CoInitializeEx = _FakeFn(lambda _pv, flags: (events.append(f"coinit:{flags}"), 0)[1])
                self.CoUninitialize = _FakeFn(lambda: events.append("couninit"))
                self.CoTaskMemFree = _FakeFn(lambda pidl: events.append(f"free:{pidl}"))

        class _FakeShell32:
            def __init__(self):
                self.SHBrowseForFolderW = _FakeFn(lambda _bi_ref: (events.append("browse"), 0x123456)[1])

                def _get_path(pidl, buf):
                    events.append(f"getpath:{pidl}")
                    buf.value = r"D:\WeChatData\decrypted"
                    return 1

                self.SHGetPathFromIDListW = _FakeFn(_get_path)

        fake_ole = _FakeOle32()
        fake_shell = _FakeShell32()

        def _fake_windll(name):
            return fake_ole if name == "ole32" else fake_shell

        with mock.patch.object(import_decrypted.sys, "platform", "win32"), \
             mock.patch.object(import_decrypted.ctypes, "WinDLL", side_effect=_fake_windll, create=True):
            res = import_decrypted.pick_folder_dialog("请选择解密目录")

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["path"], r"D:\WeChatData\decrypted")
        self.assertIn(f"coinit:{import_decrypted._COINIT_APARTMENTTHREADED}", events)
        self.assertIn("free:1193046", events)
        self.assertIn("couninit", events)

    def test_linux_zenity_fallback(self):
        with mock.patch.object(import_decrypted.sys, "platform", "linux"), \
             mock.patch.object(import_decrypted.shutil, "which", side_effect=lambda x: "/usr/bin/zenity" if x == "zenity" else None), \
             mock.patch.object(
                 import_decrypted.subprocess,
                 "run",
                 return_value=types.SimpleNamespace(returncode=0, stdout="/home/user/dec\n", stderr=""),
             ):
            res = import_decrypted.pick_folder_dialog("选择")
        self.assertTrue(res["ok"])
        self.assertEqual(res["path"], "/home/user/dec")


class TestWxgfDaemonAndDllDiscovery(unittest.TestCase):
    """改造项 4：多盘符 VoipEngine.dll 探测 + wxgf-daemon 常驻协议、崩溃重建与空闲回收。"""

    def test_find_voip_dll_from_registry_and_running_process(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reg_install = root / "D_Weixin"
            reg_ver = reg_install / "4.1.2.10"
            reg_ver.mkdir(parents=True)
            reg_dll = reg_ver / "VoipEngine.dll"
            reg_dll.write_bytes(b"MZ")

            with mock.patch.object(media, "_wechat_process_install_dirs", return_value=[]), \
                 mock.patch.object(media, "_wechat_registry_install_dirs", return_value=[reg_install]):
                hit = media._find_voip_dll()
            self.assertEqual(hit, str(reg_dll))

            # 运行中微信进程路径优先级最高
            proc_dir = root / "E_Portable_Weixin" / "4.2.0.1"
            proc_dir.mkdir(parents=True)
            proc_dll = proc_dir / "VoipEngine.dll"
            proc_dll.write_bytes(b"MZ")
            with mock.patch.object(media, "_wechat_process_install_dirs", return_value=[proc_dir]), \
                 mock.patch.object(media, "_wechat_registry_install_dirs", return_value=[reg_install]):
                hit2 = media._find_voip_dll()
            self.assertEqual(hit2, str(proc_dll))

    def test_wxgf_daemon_reuses_process_recovers_crash_and_reaps_idle(self):
        # 构造一个真实的轻量 Python 子进程模拟 --wxgf-daemon JSON 行协议
        mock_daemon_code = r'''
import base64, json, sys
sys.stdout.write(json.dumps({"ok": True, "ready": True}) + "\n")
sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("cmd") == "quit":
        sys.stdout.write(json.dumps({"ok": True, "bye": True}) + "\n")
        sys.stdout.flush()
        break
    raw = base64.b64decode(req["data"])
    if raw == b"CRASH_NOW":
        sys.exit(139)
    out = b"\xff\xd8\xff" + raw
    sys.stdout.write(json.dumps({"ok": True, "data": base64.b64encode(out).decode("ascii")}) + "\n")
    sys.stdout.flush()
'''
        mgr = media._WxgfDaemonManager(idle_timeout=0.35, request_timeout=5.0, startup_timeout=5.0)
        try:
            with mock.patch.object(media, "_wxgf_daemon_cmd", return_value=[sys.executable, "-c", mock_daemon_code]):
                # 1. 连续两次转码必须复用同一个常驻子进程 PID
                ok1, out1 = mgr.convert(b"img1", "fake.dll")
                self.assertTrue(ok1)
                self.assertEqual(out1, b"\xff\xd8\xffimg1")
                pid1 = mgr._proc.pid

                ok2, out2 = mgr.convert(b"img2", "fake.dll")
                self.assertTrue(ok2)
                self.assertEqual(out2, b"\xff\xd8\xffimg2")
                self.assertEqual(mgr._proc.pid, pid1, "第二次调用应复用常驻子进程")

                # 2. 强制触发崩溃后，下次请求自动重建新进程恢复服务
                mgr._proc.kill()
                mgr._proc.wait(timeout=3)
                ok3, out3 = mgr.convert(b"img3", "fake.dll")
                self.assertTrue(ok3)
                self.assertEqual(out3, b"\xff\xd8\xffimg3")
                pid3 = mgr._proc.pid
                self.assertNotEqual(pid3, pid1, "崩溃后必须自动重建新守护进程")

                # 3. 超过 idle_timeout 自动空闲回收
                time.sleep(0.65)
                self.assertIsNone(mgr._proc, "空闲超时后常驻子进程应自动回收")
        finally:
            mgr.shutdown()

    def test_run_py_wxgf_daemon_flag_and_missing_arg(self):
        proc = subprocess.run(
            [sys.executable, str(RUN_PY), "--wxgf-daemon"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        combined = (proc.stdout or "") + (proc.stderr or "")
        self.assertNotIn("unrecognized arguments", combined)
        self.assertEqual(proc.returncode, 2)


class TestWinprocAiCloudBackupExportUpdate(unittest.TestCase):
    """改造项 5：winproc 64 位签名、ai_runner 防死锁、cloud_sync、backup、export_stream、auto_update。"""

    def test_winproc_64bit_ctypes_signatures(self):
        class _DummyFn:
            argtypes = None
            restype = None

        class _FakeK32:
            OpenProcess = _DummyFn()
            ReadProcessMemory = _DummyFn()
            VirtualQueryEx = _DummyFn()
            CloseHandle = _DummyFn()

        k32 = winproc._configure_kernel32(_FakeK32())
        self.assertEqual(k32.OpenProcess.restype, winproc._HANDLE)
        self.assertEqual(len(k32.OpenProcess.argtypes), 3)
        self.assertEqual(
            k32.ReadProcessMemory.argtypes,
            [
                winproc._HANDLE,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_size_t),
            ],
        )
        self.assertEqual(k32.ReadProcessMemory.restype, winproc._BOOL)
        self.assertEqual(
            k32.VirtualQueryEx.argtypes,
            [winproc._HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t],
        )
        self.assertEqual(k32.VirtualQueryEx.restype, ctypes.c_size_t)
        self.assertEqual(k32.CloseHandle.argtypes, [winproc._HANDLE])
        self.assertEqual(k32.CloseHandle.restype, winproc._BOOL)

    def test_ai_runner_drains_large_stderr_without_deadlock(self):
        # 构造一个向 stderr 疯狂输出 >256KB 后再向 stdout 输出正常内容的脚本，验证不发生管道死锁
        script = (
            "import sys\n"
            "if hasattr(sys.stdout, 'reconfigure'):\n"
            "    sys.stdout.reconfigure(encoding='utf-8')\n"
            "if hasattr(sys.stderr, 'reconfigure'):\n"
            "    sys.stderr.reconfigure(encoding='utf-8')\n"
            "_ = sys.stdin.read()\n"
            "for i in range(4000):\n"
            "    sys.stderr.write('diag-log-line-' + str(i) + ('x' * 70) + '\\n')\n"
            "sys.stderr.flush()\n"
            "sys.stdout.write('{\"type\":\"result\",\"result\":\"完成输出\"}\\n')\n"
            "sys.stdout.flush()\n"
        )
        real_popen = subprocess.Popen

        def _fake_popen(_cmd, **kwargs):
            self.assertEqual(kwargs.get("encoding"), "utf-8")
            self.assertEqual(kwargs.get("errors"), "replace")
            return real_popen([sys.executable, "-c", script], **{
                k: v for k, v in kwargs.items() if k != "creationflags"
            })

        engine = {"kind": "cli", "cli_type": "claude", "path": "claude", "name": "Claude Code", "model": ""}
        with mock.patch.object(ai_runner.subprocess, "Popen", side_effect=_fake_popen):
            chunks = list(ai_runner._stream_local_cli(engine, "sys", [{"role": "user", "content": "hi"}]))
        self.assertEqual("".join(chunks), "完成输出")

    def test_ai_providers_windows_extra_bin_dirs(self):
        fake_env = {
            "APPDATA": r"C:\Users\example\AppData\Roaming",
            "LOCALAPPDATA": r"C:\Users\example\AppData\Local",
            "USERPROFILE": r"C:\Users\example",
            "PROGRAMFILES": r"C:\Program Files",
        }
        with mock.patch.object(ai_providers.sys, "platform", "win32"):
            dirs = ai_providers._extra_bin_dirs(fake_env)
        joined = "\n".join(dirs)
        self.assertIn("npm", joined)
        self.assertIn("Ollama", joined)
        self.assertIn(".local", joined)

    def test_cloud_sync_windows_proxy_local_dirs_and_winget_hint(self):
        self.assertEqual(cloud_sync._parse_win_proxy_server("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(
            cloud_sync._parse_win_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7891;socks=127.0.0.1:7892"),
            "http://127.0.0.1:7891",
        )
        self.assertEqual(
            cloud_sync._parse_win_proxy_server("socks=127.0.0.1:1080"),
            "socks5://127.0.0.1:1080",
        )

        # 模拟 winreg 读取 ProxyEnable=1 / ProxyServer
        class _FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            OpenKey=lambda _h, _k: _FakeKey(),
            QueryValueEx=lambda _k, name: (1, 4) if name == "ProxyEnable" else ("127.0.0.1:7897", 1),
        )
        clean_env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(cloud_sync.sys, "platform", "win32"), \
             mock.patch.dict(sys.modules, {"winreg": fake_winreg}):
            self.assertEqual(cloud_sync.detect_system_proxy(), "http://127.0.0.1:7897")

        # Windows 本地云盘目录探测
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            od = home / "OneDrive"
            dbx = home / "Dropbox"
            ic = home / "iCloudDrive"
            for d in (od, dbx, ic):
                d.mkdir()
            with mock.patch.object(cloud_sync.sys, "platform", "win32"), \
                 mock.patch.dict(
                     os.environ,
                     {"USERPROFILE": str(home), "OneDrive": str(od), "OneDriveConsumer": str(od)},
                     clear=False,
                 ):
                found = cloud_sync.detect_local_cloud_dirs()
            provs = {x["provider"] for x in found}
            self.assertIn("onedrive_local", provs)
            self.assertIn("dropbox_local", provs)
            self.assertIn("icloud", provs)
            # OneDrive 与 OneDriveConsumer 指向同一目录时必须去重
            self.assertEqual(sum(1 for x in found if x["provider"] == "onedrive_local"), 1)

        # Windows 缺 rclone 提示 winget 而非 brew
        with mock.patch.object(cloud_sync.sys, "platform", "win32"), \
             mock.patch.object(cloud_sync, "detect_rclone", return_value={"installed": False, "path": "", "version": ""}):
            with self.assertRaises(ValueError) as ctx:
                cloud_sync.start_oauth_login("drive")
        self.assertIn("winget install Rclone.Rclone", str(ctx.exception))
        self.assertNotIn("brew install", str(ctx.exception))

    def test_backup_taskkill_uses_no_window_and_timeout(self):
        calls = []

        def _fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(backup, "find_wechat_pids", return_value=[4242]), \
             mock.patch.object(backup.platform, "system", return_value="Windows"), \
             mock.patch.object(backup.psutil, "pid_exists", return_value=False), \
             mock.patch.object(backup.subprocess, "run", side_effect=_fake_run):
            res = backup.stop_wechat(confirm_kill=lambda _p: True, log=lambda _m: None)
        self.assertTrue(res["killed"])
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertEqual(cmd, ["taskkill", "/PID", "4242"])
        self.assertEqual(kwargs.get("timeout"), 10)
        self.assertIn("creationflags", kwargs)

    def test_export_stream_handles_bad_and_zero_timestamps_without_crashing(self):
        bad_msgs = [
            {
                "localId": 1,
                "createTime": 0,
                "typeName": "文本",
                "senderDisplayName": "甲",
                "isSend": 0,
                "content": "零值时间戳消息",
            },
            {
                "localId": 2,
                "createTime": -99999999999,
                "typeName": "文本",
                "senderDisplayName": "我",
                "isSend": 1,
                "content": "负值溢出消息",
            },
            {
                "localId": 3,
                "createTime": 99999999999999999,
                "typeName": "文本",
                "senderDisplayName": "乙",
                "isSend": 0,
                "content": "超大时间戳消息",
            },
            {
                "localId": 4,
                "createTime": 1765195200,
                "typeName": "文本",
                "senderDisplayName": "丙",
                "isSend": 0,
                "content": "正常消息",
            },
        ]
        session = {"displayName": "测试会话", "type": "单聊", "messageCount": 4}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_txt = root / "out.txt"
            p_csv = root / "out.csv"
            p_md = root / "out.md"
            self.assertEqual(export_stream.stream_export_txt(p_txt, session, list(bad_msgs)), 4)
            self.assertEqual(export_stream.stream_export_csv(p_csv, list(bad_msgs)), 4)
            self.assertEqual(export_stream.stream_export_md(p_md, session, list(bad_msgs)), 4)
            txt_body = p_txt.read_text(encoding="utf-8")
            self.assertIn("[未知时间]", txt_body)
            self.assertIn("正常消息", txt_body)
            md_body = p_md.read_text(encoding="utf-8")
            self.assertIn("## 未知日期", md_body)
            self.assertIn("`--:--:--`", md_body)

    def test_auto_update_wait_pid_and_setup_installer_and_zip(self):
        # 1. 单文件 exe 替换必须向新版传入 --wait-pid <current_pid>
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_dir = root / "app"
            app_dir.mkdir()
            old_exe = app_dir / "stories-in-wx-v5.10.0-windows-x64.exe"
            old_exe.write_bytes(b"old")
            new_dl = root / "stories-in-wx-v5.11.0-windows-x64.exe"
            new_dl.write_bytes(b"new-binary-content")

            popen_calls = []
            with mock.patch.object(auto_update.paths, "app_root", return_value=app_dir), \
                 mock.patch.object(auto_update.sys, "executable", str(old_exe)), \
                 mock.patch.object(auto_update, "current_version", return_value="5.10.0"), \
                 mock.patch.object(auto_update, "_schedule_exit") as m_exit, \
                 mock.patch.object(auto_update.subprocess, "Popen", side_effect=lambda cmd, **kw: popen_calls.append(cmd)):
                res = auto_update._replace_windows_exe(new_dl, "5.11.0")
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(popen_calls), 1)
            self.assertIn("--wait-pid", popen_calls[0])
            self.assertIn(str(os.getpid()), popen_calls[0])
            self.assertEqual(popen_calls[0][-1], "serve")
            m_exit.assert_called_once()

        # 2. Inno Setup *-setup.exe 必须使用静默安装参数 + Job Object 逃逸标志（失败回退无黑窗）
        with tempfile.TemporaryDirectory() as td:
            setup_exe = Path(td) / "StoriesInWX-v5.11.0-windows-x64-setup.exe"
            setup_exe.write_bytes(b"MZ")
            setup_calls = []
            with mock.patch.object(auto_update.platform, "system", return_value="Windows"), \
                 mock.patch.object(auto_update, "_schedule_exit") as m_exit, \
                 mock.patch.object(
                     auto_update.subprocess,
                     "Popen",
                     side_effect=lambda cmd, **kw: setup_calls.append((cmd, kw)),
                 ):
                res = auto_update._replace_windows_exe(setup_exe, "5.11.0")
            self.assertTrue(res["ok"])
            cmd0, kw0 = setup_calls[0]
            self.assertIn("/VERYSILENT", cmd0)
            self.assertIn("/SUPPRESSMSGBOXES", cmd0)
            self.assertIn("/NORESTART", cmd0)
            self.assertEqual(
                kw0.get("creationflags"),
                auto_update._CREATE_BREAKAWAY_FROM_JOB | auto_update._DETACHED_PROCESS,
            )
            m_exit.assert_called_once()

        # 3. 资产名大小写对齐 + SHA256SUMS 完整文件名精确匹配
        with mock.patch.object(auto_update, "_detect_windows_install_mode", return_value="setup"):
            self.assertEqual(
                auto_update._asset_name({"version": "5.11.0"}, "windows"),
                "StoriesInWX-v5.11.0-windows-x64-setup.exe",
            )
        with mock.patch.object(auto_update, "_detect_windows_install_mode", return_value="onedir"):
            self.assertEqual(
                auto_update._asset_name({"version": "5.11.0"}, "windows"),
                "StoriesInWX-v5.11.0-windows-x64-portable.zip",
            )
        fake_sha_a = "0" * 64
        fake_sha_b = "1" * 64
        sums_text = (
            f"{fake_sha_a}  StoriesInWX-v5.11.0-windows-x64-setup.exe.sig\n"
            f"{fake_sha_b} *dist/StoriesInWX-v5.11.0-windows-x64-setup.exe\n"
        )
        self.assertEqual(
            auto_update._parse_sha256sums_for(sums_text, "StoriesInWX-v5.11.0-windows-x64-setup.exe"),
            fake_sha_b,
        )
        self.assertEqual(
            auto_update._parse_sha256sums_for(sums_text, "storiesinwx-v5.11.0-windows-x64-setup.exe"),
            "",
        )

        # 4. 便携 ZIP 安全解压（拒绝 ZipSlip）+ 同目录关壳 + Job 逃逸
        with tempfile.TemporaryDirectory() as td:
            bad_zip = Path(td) / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "evil")
            with self.assertRaises(RuntimeError):
                auto_update._safe_extract_zip(bad_zip, Path(td) / "out")

            ok_zip = Path(td) / "StoriesInWX-v5.11.0-windows-x64-portable.zip"
            with zipfile.ZipFile(ok_zip, "w") as zf:
                zf.writestr("StoriesInWX/StoriesInWX.exe", "MZ-new")
                zf.writestr("StoriesInWX/siwx-backend/siwx-backend.exe", "MZ-be")
            fake_backend = Path(td) / "app" / "siwx-backend" / "siwx-backend.exe"
            fake_backend.parent.mkdir(parents=True)
            fake_backend.write_bytes(b"old")
            zip_calls = []
            stage_dir = Path(td) / "stage"
            stage_dir.mkdir()
            with mock.patch.object(auto_update.platform, "system", return_value="Windows"), \
                 mock.patch.object(auto_update.sys, "executable", str(fake_backend)), \
                 mock.patch.object(auto_update.tempfile, "mkdtemp", return_value=str(stage_dir)), \
                 mock.patch.object(auto_update, "_schedule_exit") as m_exit, \
                 mock.patch.object(
                     auto_update.subprocess,
                     "Popen",
                     side_effect=lambda cmd, **kw: zip_calls.append((cmd, kw)),
                 ):
                res_zip = auto_update._replace_windows_exe(ok_zip, "5.11.0")
            self.assertTrue(res_zip["ok"], res_zip)
            self.assertEqual(len(zip_calls), 1)
            zcmd, zkw = zip_calls[0]
            self.assertEqual(zcmd[0], "powershell")
            self.assertIn("StoriesInWX", zcmd[-1])
            self.assertIn("CloseMainWindow", zcmd[-1])
            self.assertEqual(
                zkw.get("creationflags"),
                auto_update._CREATE_BREAKAWAY_FROM_JOB | auto_update._DETACHED_PROCESS,
            )
            m_exit.assert_called_once()

        # 5. run.py --wait-pid 解析与轮询等待退出
        ns = _load_run_module_ns()
        pid, rest = ns["_consume_wait_pid_arg"](["--wait-pid", "9876", "serve", "--no-open"])
        self.assertEqual(pid, 9876)
        self.assertEqual(rest, ["serve", "--no-open"])
        pid2, rest2 = ns["_consume_wait_pid_arg"](["--wait-pid=4321", "serve"])
        self.assertEqual(pid2, 4321)
        self.assertEqual(rest2, ["serve"])

        # 模拟进程存活两次轮询后退出
        states = iter([True, True, False])
        orig_alive = ns["_pid_is_alive"]
        ns["_pid_is_alive"] = lambda _p: next(states, False)
        try:
            exited = ns["_wait_for_pid_exit"](999999, timeout=2.0, poll_interval=0.01)
            self.assertTrue(exited)
        finally:
            ns["_pid_is_alive"] = orig_alive


if __name__ == "__main__":
    unittest.main()
