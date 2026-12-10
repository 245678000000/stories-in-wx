"""Windows 原生 WebView2 桌面壳、desktop_win 高 DPI/守护与 onedir/CI 打包测试。"""
from __future__ import annotations

import http.server
import json
import re
import socketserver
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import yaml

from siwx import desktop_win

ROOT = Path(__file__).resolve().parents[1]


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    """本地临时 HTTP 服务，验证仅探测 /api/health 而不触发 /api/status。"""

    requested_paths: list[str] = []
    response_code: int = 200
    response_body: bytes = b'{"ok": true, "pid": 4242, "version": "5.13.0"}'

    def do_GET(self):  # noqa: N802
        type(self).requested_paths.append(self.path)
        self.send_response(type(self).response_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(type(self).response_body)))
        self.end_headers()
        self.wfile.write(type(self).response_body)

    def log_message(self, format, *args):  # noqa: A002
        return


class TestDesktopWinHighDpiAndGuard(unittest.TestCase):
    """测试 desktop_win.py 的高 DPI DIP 居中换算、窗口状态记忆、/api/health 探活与守护宽限。"""

    def test_high_dpi_dip_centering_never_overflows(self):
        # 覆盖 4 种常见 Windows 屏幕与缩放比，全部确保绝不爆屏、绝不被任务栏遮挡
        cases = [
            # (名称, 物理工作区, DPI, 期望逻辑宽, 期望逻辑高)
            ("1080p@150%", (0, 0, 1920, 1032), 144, 1280, 688),
            ("1080p@125%", (0, 0, 1920, 1032), 120, 1536, 826),
            ("4K@200%", (0, 0, 3840, 2080), 192, 1920, 1040),
            ("1366x768@100%", (0, 0, 1366, 728), 96, 1366, 728),
        ]
        for label, work_area, dpi, exp_wa_w, exp_wa_h in cases:
            with self.subTest(label=label):
                w, h, x, y = desktop_win.compute_centered_window_rect(
                    work_area=work_area, dpi=dpi
                )
                self.assertGreaterEqual(w, 640, f"{label}: 宽度过小")
                self.assertGreaterEqual(h, 480, f"{label}: 高度过小")
                self.assertLessEqual(w, int(exp_wa_w * 0.92) + 1, f"{label}: 宽度超出工作区 92%")
                self.assertLessEqual(h, int(exp_wa_h * 0.92) + 1, f"{label}: 高度超出工作区 92%")
                self.assertGreaterEqual(x, 0, f"{label}: x 越过左边界")
                self.assertGreaterEqual(y, 0, f"{label}: y 越过上边界")
                self.assertLessEqual(x + w, exp_wa_w, f"{label}: 右边界爆屏")
                self.assertLessEqual(y + h, exp_wa_h, f"{label}: 底边界被任务栏遮挡")

        # 特别断言 4K@200% 不再像旧版一样把 x=1260 甩向屏幕右下角
        w4k, h4k, x4k, y4k = desktop_win.compute_centered_window_rect(
            work_area=(0, 0, 3840, 2080), dpi=192
        )
        self.assertEqual((w4k, h4k, x4k, y4k), (1320, 840, 300, 100))

    def test_nonzero_work_area_origin_respects_top_or_left_taskbar(self):
        # 模拟左侧与顶部存在停靠任务栏（物理 work_area 左=72, 上=48 @ 125% DPI=120）
        w, h, x, y = desktop_win.compute_centered_window_rect(
            work_area=(72, 48, 1920, 1080), dpi=120
        )
        # 逻辑工作区起点约 (58, 38)，宽高约 (1478, 826)
        self.assertGreaterEqual(x, 58)
        self.assertGreaterEqual(y, 38)
        self.assertLessEqual(x + w, 58 + 1478)
        self.assertLessEqual(y + h, 38 + 826)

    def test_window_state_persistence_and_offscreen_protection(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "window_state.json"

            # 1. 保存并正常恢复 DIP 状态
            ok = desktop_win.save_window_state(1100, 700, 120, 60, dpi=144, coord_space="dip", path=state_file)
            self.assertTrue(ok)
            w, h, x, y = desktop_win.compute_centered_window_rect(
                work_area=(0, 0, 1920, 1032),
                dpi=144,
                use_saved_state=True,
                state_path=state_file,
            )
            # 1080p@150% 逻辑工作区高 688，700 自动被 clamp 至 <= 688
            self.assertEqual(w, 1100)
            self.assertLessEqual(h, 688)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x + w, 1280)
            self.assertLessEqual(y + h, 688)

            # 2. 原生壳写入物理像素 + dpi=144 时能正确折算为 DIP 恢复
            state_file.write_text(
                json.dumps({"x": 150, "y": 90, "width": 1500, "height": 900, "dpi": 144}),
                encoding="utf-8",
            )
            w2, h2, x2, y2 = desktop_win.compute_centered_window_rect(
                work_area=(0, 0, 1920, 1032),
                dpi=144,
                use_saved_state=True,
                state_path=state_file,
            )
            self.assertEqual((w2, h2, x2, y2), (1000, 600, 100, 60))

            # 3. 外接显示器拔出：上次窗口坐标 (3500, 200) 完全在当前工作区外 → 自动回退安全居中
            desktop_win.save_window_state(1200, 760, 3500, 200, dpi=96, coord_space="dip", path=state_file)
            w3, h3, x3, y3 = desktop_win.compute_centered_window_rect(
                work_area=(0, 0, 1920, 1032),
                dpi=144,
                use_saved_state=True,
                state_path=state_file,
            )
            self.assertLessEqual(x3 + w3, 1280)
            self.assertLessEqual(y3 + h3, 688)
            self.assertGreaterEqual(x3, 0)

    def test_health_endpoint_probe_uses_api_health_and_timeout(self):
        self.assertGreaterEqual(desktop_win.HEALTH_PROBE_TIMEOUT, 1.5)

        class _ReusableServer(socketserver.TCPServer):
            allow_reuse_address = True

        _HealthHandler.requested_paths = []
        _HealthHandler.response_code = 200
        _HealthHandler.response_body = b'{"ok": true, "pid": 999, "version": "5.13.0"}'

        with _ReusableServer(("127.0.0.1", 0), _HealthHandler) as httpd:
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                self.assertTrue(desktop_win.is_siwx_running_on("127.0.0.1", port))
                self.assertEqual(_HealthHandler.requested_paths, ["/api/health"])

                # 非 ok 响应返回 False，且绝不额外访问 /api/status
                _HealthHandler.response_body = b'{"ok": false}'
                self.assertFalse(desktop_win.is_siwx_running_on("127.0.0.1", port))
                self.assertNotIn("/api/status", _HealthHandler.requested_paths)

                # HTTP 500 返回 False
                _HealthHandler.response_code = 500
                self.assertFalse(desktop_win.is_siwx_running_on("127.0.0.1", port))
            finally:
                httpd.shutdown()
                t.join(timeout=2.0)

    def test_guard_grace_period_without_3s_threshold(self):
        # 场景 A：瞬断 2 次（浏览器热重启恢复）后重新存活，不应提前误杀，
        # 直到连续 3 次均离线才退出守护
        states = iter([True, False, False, True, False, False, False])
        sleeps: list[float] = []
        misses = desktop_win.wait_for_profile_browser_exit(
            Path("/tmp/siwx_prof"),
            grace_checks=3,
            poll_interval=1.5,
            probe_fn=lambda _p: next(states),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(misses, 3)
        # 总共 7 次探测，前 6 次之间各休眠 1.5s，最后一次达到 3 次连续离线立即返回
        self.assertEqual(sleeps, [1.5] * 6)

    def test_launch_desktop_window_always_runs_grace_guard_even_after_long_session(self):
        # 验证移除 elapsed < 3.0 门槛：即便 proc.wait() 耗时很久（如运行中浏览器恢复重启），
        # 仍会调用 wait_for_profile_browser_exit 确认同 profile 无存活窗口
        fake_proc = mock.MagicMock()
        fake_proc.wait.return_value = 0

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "desktop_profile"
            prof.mkdir()
            state_file = Path(td) / "window_state.json"

            with mock.patch.object(desktop_win, "find_app_window_browser", return_value="msedge.exe"), \
                 mock.patch.object(desktop_win, "desktop_profile_dir", return_value=prof), \
                 mock.patch.object(desktop_win, "window_state_path", return_value=state_file), \
                 mock.patch.object(desktop_win, "compute_centered_window_rect", return_value=(1200, 760, 100, 50)), \
                 mock.patch.object(desktop_win.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(desktop_win, "wait_for_profile_browser_exit", return_value=3) as mock_wait:
                rc = desktop_win.launch_desktop_window("http://127.0.0.1:18799", wait_until_closed=True)
                self.assertEqual(rc, 0)
                mock_wait.assert_called_once_with(prof)

    def test_cmdline_profile_matching_handles_slashes_and_case(self):
        target = {r"c:/users/example/appdata/local/stories-in-wx/desktop_profile"}
        self.assertTrue(
            desktop_win._cmdline_matches_profile(
                [r"C:\Program Files\Edge\msedge.exe", r"--user-data-dir=C:\Users\example\AppData\Local\stories-in-wx\desktop_profile"],
                target,
            )
        )
        self.assertTrue(
            desktop_win._cmdline_matches_profile(
                ["msedge.exe", "--user-data-dir", r"C:\Users\example\AppData\Local\stories-in-wx\desktop_profile\\"],
                target,
            )
        )
        self.assertFalse(
            desktop_win._cmdline_matches_profile(
                ["msedge.exe", r"--user-data-dir=C:\Users\example\AppData\Local\Microsoft\Edge\User Data"],
                target,
            )
        )


class TestWinNativeShellAndPackagingConfigs(unittest.TestCase):
    """校验 win-app 原生 WebView2 壳、onedir spec、installer.iss、release.yml 与 update_win.bat 完整性。"""

    def test_app_manifest_valid_xml_with_dpi_and_long_path(self):
        manifest_path = ROOT / "win-app" / "app.manifest"
        self.assertTrue(manifest_path.is_file(), "缺少 win-app/app.manifest")
        text = manifest_path.read_text(encoding="utf-8")
        # 严格 XML 解析校验
        root = ET.fromstring(text)
        self.assertTrue(root.tag.endswith("assembly"))
        self.assertIn("PerMonitorV2", text)
        self.assertIn("<longPathAware", text)
        self.assertIn(">true</longPathAware>", text)
        self.assertIn("Microsoft.Windows.Common-Controls", text)
        self.assertIn('level="asInvoker"', text)

    def test_win_app_main_cpp_api_order_and_native_capabilities(self):
        cpp_path = ROOT / "win-app" / "main.cpp"
        self.assertTrue(cpp_path.is_file(), "缺少 win-app/main.cpp")
        src = cpp_path.read_text(encoding="utf-8")

        # 关键头文件顺序：winsock2.h 必须在 windows.h 之前
        idx_ws2 = src.find("#include <winsock2.h>")
        idx_win = src.find("#include <windows.h>")
        self.assertGreater(idx_ws2, -1)
        self.assertGreater(idx_win, idx_ws2, "winsock2.h 必须位于 windows.h 之前")

        required_tokens = [
            'Local\\\\StoriesInWX_NativeShell_Mutex',
            "CreateMutexW",
            "FindWindowW",
            "SetForegroundWindow",
            "GetDpiForWindow",
            "MonitorFromPoint",
            "SPI_GETWORKAREA",
            "WM_GETMINMAXINFO",
            "WM_DPICHANGED",
            "window_state.json",
            "CreateJobObjectW",
            "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
            "JOB_OBJECT_LIMIT_BREAKAWAY_OK",
            "wc.hbrBackground = nullptr;",
            "--wait-pid=",
            "CREATE_NO_WINDOW",
            "win_app_backend.log",
            "siwx-backend",
            "/api/health",
            "WINHTTP_ACCESS_TYPE_NO_PROXY",
            "WaitForSingleObject",
            "DwmSetWindowAttribute",
            "kDwmwaUseImmersiveDarkMode = 20",
            "kDwmwaCaptionColor = 35",
            "AddScriptToExecuteOnDocumentCreated",
            "desktop-app",
            "win-app",
            "SIWX_DESKTOP",
            "add_WebMessageReceived",
            "get_WebMessageAsJson",
            "add_NavigationStarting",
            "add_NewWindowRequested",
            "ShellExecuteW",
            "put_ZoomFactor",
            "webview2_profile",
            "CreateCoreWebView2EnvironmentWithOptions",
            "ERROR_FILE_NOT_FOUND",
            "一键重启服务",
            "打开日志目录",
        ]
        for token in required_tokens:
            self.assertIn(token, src, f"win-app/main.cpp 缺失关键原生能力标记: {token}")

    def test_win_app_cmake_rc_and_build_script(self):
        cmake_text = (ROOT / "win-app" / "CMakeLists.txt").read_text(encoding="utf-8")
        rc_text = (ROOT / "win-app" / "resource.rc").read_text(encoding="utf-8")
        ps1_text = (ROOT / "win-app" / "build_win_app.ps1").read_text(encoding="utf-8")
        self.assertTrue((ROOT / "win-app" / "resource.h").is_file())
        self.assertTrue((ROOT / "win-app" / "version_config.h.in").is_file())

        # CMake 必须静态链接 /MT、禁用默认 UAC manifest 防冲突，并链接 WebView2LoaderStatic.lib 及全部系统库
        self.assertIn("MultiThreaded", cmake_text)
        self.assertIn("/MANIFESTUAC:NO", cmake_text)
        self.assertIn("WebView2LoaderStatic.lib", cmake_text)
        for lib in ("dwmapi", "winhttp", "ws2_32", "shell32", "ole32", "uuid", "advapi32", "version"):
            self.assertIn(lib, cmake_text, f"CMakeLists.txt 漏掉链接库: {lib}")

        # resource.rc 必须使用 winver.h（避免缺少 MFC winres.h 导致 CI 编译失败）
        self.assertIn("#include <winver.h>", rc_text)
        self.assertNotIn("winres.h", rc_text)
        self.assertIn("VS_VERSION_INFO VERSIONINFO", rc_text)
        self.assertIn("IDI_APP_ICON ICON", rc_text)

        # PowerShell 构建脚本包含 NuGet 下载、CMake 配置与编译
        self.assertIn("microsoft.web.webview2", ps1_text.lower())
        self.assertIn("WebView2LoaderStatic.lib", ps1_text)
        self.assertIn("cmake --build", ps1_text)

    def test_siwx_win_spec_onedir_excludes_and_hiddenimports(self):
        spec_path = ROOT / "packaging" / "siwx-win.spec"
        spec_text = spec_path.read_text(encoding="utf-8")

        # 确认语法合法
        compile(spec_text, str(spec_path), "exec")

        # 确认迁移为 onedir 模式且保留既有兼容断言项
        self.assertIn("exclude_binaries=True", spec_text)
        self.assertIn("COLLECT(", spec_text)
        self.assertIn('name="siwx-backend"', spec_text)
        self.assertIn("console=False", spec_text)
        self.assertIn("app.ico", spec_text)
        self.assertIn("app.manifest", spec_text)
        self.assertIn("VSVersionInfo", spec_text)

        # 确认显式排除重型/测试冗余依赖
        for pkg in ("tkinter", "_tkinter", "unittest", "pydoc", "doctest", "test", "pygments"):
            self.assertIn(f'"{pkg}"', spec_text, f"siwx-win.spec 漏掉 excludes 项: {pkg}")

        # 确认 datas 完整覆盖 ui / assets / templates / version.json
        for asset in ('"ui"', '"siwx/assets"', '"siwx/templates"', '"version.json"'):
            self.assertIn(asset, spec_text, f"siwx-win.spec 漏掉 datas 项: {asset}")

        # 真实调用 spec 中的 _collect_siwx_hiddenimports 校验全部关键模块均被收入
        ns: dict = {"SPECPATH": str(ROOT / "packaging")}
        # 提取辅助函数定义段（Analysis 调用之前）执行验证
        helper_src = spec_text.split("APP_VERSION = _app_version()", 1)[0]
        exec(compile(helper_src, str(spec_path), "exec"), ns)
        hidden = set(ns["_collect_siwx_hiddenimports"]())
        for mod in (
            "waitress",
            "pilk",
            "siwx.agent_hub",
            "siwx.api_agent_hub",
            "siwx.qr_svg",
            "siwx.pay_ledger",
            "siwx.api_pay",
            "siwx.desktop_win",
            "siwx.server",
            "siwx.live_sync",
            "siwx.live_alerts",
        ):
            self.assertIn(mod, hidden, f"siwx-win.spec hiddenimports 遗漏关键模块: {mod}")

    def test_inno_setup_installer_iss_user_level_config(self):
        iss_path = ROOT / "packaging" / "installer.iss"
        self.assertTrue(iss_path.is_file(), "缺少 packaging/installer.iss")
        raw_bytes = iss_path.read_bytes()
        # 必须为 UTF-8 with BOM，防止英文 locale 的 Windows CI (ISCC.exe) 按 cp1252 解析中文乱码
        self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"), "installer.iss 必须保存为 UTF-8 with BOM")
        iss = raw_bytes.decode("utf-8-sig")

        self.assertIn("PrivilegesRequired=lowest", iss)
        self.assertIn(r"DefaultDirName={localappdata}\Programs\StoriesInWX", iss)
        self.assertIn("StoriesInWX.exe", iss)
        self.assertIn("siwx-backend", iss)
        self.assertIn("AppUserModelID", iss)
        self.assertIn("CloseApplications=force", iss)
        self.assertIn("StoriesInWX-v{#AppVersion}-windows-x64-setup", iss)
        # 静默更新完成后自动拉起新版客户端
        self.assertIn("ShouldRelaunchSilent", iss)
        self.assertIn("skipifnotsilent", iss)
        # 防 CI 缺 ChineseSimplified.isl 报错：必须条件引入并保留 Default.isl
        self.assertIn("FileExists(", iss)
        self.assertIn("compiler:Default.isl", iss)

    def test_generate_version_json_matches_windows_release_assets(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("gen_ver_json", ROOT / "scripts" / "generate_version_json.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from siwx import __version__
        ver = __version__.lstrip("v")
        data = mod.build_version_json(f"v{ver}", "example/stories-in-wx")
        assets = data["assets"]
        self.assertTrue(assets["windows"].endswith(f"/StoriesInWX-v{ver}-windows-x64-setup.exe"))
        self.assertTrue(assets["windows_setup"].endswith(f"/StoriesInWX-v{ver}-windows-x64-setup.exe"))
        self.assertTrue(assets["windows_portable"].endswith(f"/StoriesInWX-v{ver}-windows-x64-portable.zip"))
        self.assertTrue(assets["macos_dmg"].endswith(f"/stories-in-wx-v{ver}-macos.dmg"))

    def test_release_workflow_yaml_and_windows_pipeline(self):
        wf_path = ROOT / ".github" / "workflows" / "release.yml"
        wf_text = wf_path.read_text(encoding="utf-8")
        doc = yaml.safe_load(wf_text)

        self.assertIn("jobs", doc)
        bw = doc["jobs"]["build-windows"]
        rel = doc["jobs"]["release"]
        bw_runs = "\n".join(str(s.get("run", "")) for s in bw["steps"])
        bw_uses = [str(s.get("uses", "")) for s in bw["steps"]]

        self.assertIn("stories-in-wx.ico", bw_runs)
        self.assertIn("build_win_app.ps1", bw_runs)
        self.assertIn("packaging/siwx-win.spec", bw_runs)
        self.assertIn("siwx-backend.exe", bw_runs)
        self.assertIn("-windows-x64-portable.zip", bw_runs)
        self.assertIn("packaging\\installer.iss", bw_runs)
        self.assertIn("-windows-x64-setup.exe", bw_runs)
        self.assertIn("actions/upload-artifact@v4", bw_uses)

        # 验证 upload-artifact 与 release job 同时携带 .exe 与 .zip
        upload_step = [s for s in bw["steps"] if s.get("uses") == "actions/upload-artifact@v4"][0]
        upload_paths = str(upload_step["with"]["path"])
        self.assertIn("-windows-x64-setup.exe", upload_paths)
        self.assertIn("-windows-x64-portable.zip", upload_paths)

        rel_text = json.dumps(rel, ensure_ascii=False)
        self.assertIn("release/*.exe", rel_text)
        self.assertIn("release/*.zip", rel_text)
        self.assertIn("release/*.dmg", rel_text)

    def test_update_win_bat_no_python_or_certutil_dependency(self):
        bat_path = ROOT / "scripts" / "update_win.bat"
        bat = bat_path.read_text(encoding="utf-8")
        # 剥离注释行后校验可执行命令中彻底不含 python 与 certutil 依赖
        exec_lines = [
            line for line in bat.splitlines()
            if not line.lstrip().startswith("#") and not line.lstrip().upper().startswith("REM ")
        ]
        exec_body = "\n".join(exec_lines)

        self.assertIsNone(re.search(r"\bpython(?:\.exe|3)?\b", exec_body, re.IGNORECASE), "update_win.bat 不应依赖系统 python")
        self.assertIsNone(re.search(r"\bcertutil\b", exec_body, re.IGNORECASE), "update_win.bat 不应依赖 certutil")

        # 验证使用内置 PowerShell Get-FileHash -Algorithm SHA256 并兼容安装包与便携目录版
        self.assertIn("Get-FileHash", exec_body)
        self.assertIn("-Algorithm SHA256", exec_body)
        self.assertIn("LastIndexOf", exec_body)
        self.assertIn("-windows-x64-setup.exe", exec_body)
        self.assertIn("-windows-x64-portable.zip", exec_body)
        self.assertIn("Expand-Archive", exec_body)


if __name__ == "__main__":
    unittest.main()
