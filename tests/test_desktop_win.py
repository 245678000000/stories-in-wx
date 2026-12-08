"""Windows 无黑框原生独立窗口引擎与打包配置单元测试。"""
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from siwx import desktop_win

ROOT = Path(__file__).resolve().parents[1]


class TestDesktopWin(unittest.TestCase):
    def test_should_use_desktop_mode_matrix(self):
        # Windows 打包态默认启用独立桌面窗口
        self.assertTrue(desktop_win.should_use_desktop_mode(platform_name="win32", frozen=True))
        # Windows 源码态默认维持传统控制台 + 浏览器，显式 --desktop 可强制开启
        self.assertFalse(desktop_win.should_use_desktop_mode(platform_name="win32", frozen=False))
        self.assertTrue(desktop_win.should_use_desktop_mode(force_desktop=True, platform_name="win32", frozen=False))
        # macOS / Linux 打包态不误触发 Windows 桌面窗口
        self.assertFalse(desktop_win.should_use_desktop_mode(platform_name="darwin", frozen=True))
        self.assertFalse(desktop_win.should_use_desktop_mode(platform_name="linux", frozen=True))
        # 显式 --browser / --no-open / --trust-lan / 非回环 host 一律关闭桌面窗口
        self.assertFalse(desktop_win.should_use_desktop_mode(force_browser=True, platform_name="win32", frozen=True))
        self.assertFalse(desktop_win.should_use_desktop_mode(no_open=True, platform_name="win32", frozen=True))
        self.assertFalse(desktop_win.should_use_desktop_mode(trust_lan=True, platform_name="win32", frozen=True))
        self.assertFalse(desktop_win.should_use_desktop_mode(host="0.0.0.0", platform_name="win32", frozen=True))

    def test_choose_desktop_port_reuse_and_fallback(self):
        # 已有自家实例在首选端口 → 直接复用
        with mock.patch.object(desktop_win, "is_siwx_running_on", side_effect=[True]):
            port, reuse = desktop_win.choose_desktop_port("127.0.0.1", preferred=18799)
            self.assertEqual((port, reuse), (18799, True))

        # 首选端口被别的程序占用，下一端口空闲 → 自动顺延
        with mock.patch.object(desktop_win, "is_siwx_running_on", return_value=False), \
             mock.patch.object(desktop_win, "is_port_free", side_effect=[False, True]):
            port, reuse = desktop_win.choose_desktop_port("127.0.0.1", preferred=18799)
            self.assertEqual((port, reuse), (18800, False))

    def test_compute_centered_rect_and_window_args(self):
        w, h, x, y = desktop_win.compute_centered_window_rect(screen_w=1920, screen_h=1080)
        self.assertEqual((w, h, x, y), (1320, 840, 300, 120))

        # 较矮小屏自动收缩，绝不顶出屏幕
        w2, h2, x2, y2 = desktop_win.compute_centered_window_rect(screen_w=1280, screen_h=720)
        self.assertLessEqual(w2, 1200)
        self.assertLessEqual(h2, 640)
        self.assertGreaterEqual(x2, 20)
        self.assertGreaterEqual(y2, 20)

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "desktop_profile"
            cmd = desktop_win.build_app_window_args(
                "msedge.exe", "http://127.0.0.1:18799", prof,
                width=w, height=h, pos_x=x, pos_y=y,
            )
            self.assertEqual(cmd[0], "msedge.exe")
            self.assertIn("--app=http://127.0.0.1:18799", cmd)
            self.assertIn(f"--user-data-dir={prof}", cmd)
            self.assertIn("--window-size=1320,840", cmd)
            self.assertIn("--no-first-run", cmd)

    def test_windows_spec_and_app_ico_valid(self):
        spec_text = (ROOT / "packaging" / "siwx-win.spec").read_text(encoding="utf-8")
        self.assertIn("console=False", spec_text)
        self.assertIn("app.ico", spec_text)

        ico_path = ROOT / "packaging" / "app.ico"
        self.assertTrue(ico_path.is_file(), "缺少 Windows 应用图标 packaging/app.ico")
        raw = ico_path.read_bytes()
        reserved, kind, count = struct.unpack("<HHH", raw[:6])
        self.assertEqual(reserved, 0)
        self.assertEqual(kind, 1)
        self.assertGreaterEqual(count, 4)


if __name__ == "__main__":
    unittest.main()
