"""年度报告持久化快照缓存与高清图集 ZIP 导出单元测试。"""
from __future__ import annotations

import gc
import io
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

from siwx import annual, annual_render, annual_wrapped, daily_render, server, stats
from tests.test_annual_wrapped import _make_fake_account

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02"
    b"\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x0eIDATx\x9cc\xf8\xcf"
    b"\xc0\xc0\x00\x00\x00\x06\x00\x02\x01\xe2\x1b\x9b\xa4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestAnnualCacheAndImages(unittest.TestCase):
    def tearDown(self):
        annual.clear_annual_cache()
        annual.clear_sns_cache()
        annual_wrapped.clear_wrapped_cache()
        stats.clear_cache()
        gc.collect()

    def test_annual_report_stays_cached_across_db_writes_and_restart_until_force(self):
        """生成一次后，即便数据库新增消息且内存清空模拟重启，不点重新生成也 0 扫库直接命中缓存。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            account = "wxid_owner_1234"
            acc = _make_fake_account(root, account)

            with mock.patch.object(stats, "_out_root", return_value=root), \
                 mock.patch.object(stats, "_acc_dir", side_effect=lambda a: (root / a) if (root / a).is_dir() else None):
                annual.clear_annual_cache(account)
                annual_wrapped.clear_wrapped_cache(account)
                stats.clear_cache(account)

                # 首次生成：写盘 .siwx_annual_years.json 与 .siwx_annual_report_2025.json
                yrs1 = annual.list_years(account, force=False)
                self.assertEqual(yrs1["default_year"], 2025)
                rep1 = annual.build_annual_report(account, 2025, force=False)
                self.assertFalse(rep1["from_cache"])
                self.assertEqual(rep1["chat"]["total"], 17)
                self.assertTrue((acc / ".siwx_annual_years.json").is_file())
                self.assertTrue((acc / ".siwx_annual_report_2025.json").is_file())

                # 模拟实时同步写入一条新消息（改变 message_0.db 内容和 mtime）
                with closing(sqlite3.connect(acc / "message" / "message_0.db")) as conn:
                    tbl = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%' LIMIT 1"
                    ).fetchone()[0]
                    conn.execute(
                        f"INSERT INTO [{tbl}] (local_type, create_time, origin_source, real_sender_id, message_content) "
                        "VALUES (1, 1746100000, 1, 1, '实时同步新增测试消息')"
                    )
                    conn.commit()

                # 清空全部内存缓存，模拟重启应用
                with annual._ANNUAL_LOCK:
                    annual._ANNUAL_MEM_CACHE.clear()
                    annual._YEARS_MEM_CACHE.clear()
                with stats._CACHE_LOCK:
                    stats._MEM_CACHE.clear()
                with annual_wrapped._LOCK:
                    annual_wrapped._MEM_CACHE.clear()

                # 不点重新生成（force=False）：必须 0 次调用底层扫描，直接命中磁盘成品快照
                with mock.patch.object(stats, "_scan", side_effect=AssertionError("不应触发全库扫描")), \
                     mock.patch.object(annual_wrapped, "_compute_wrapped_raw", side_effect=AssertionError("不应触发七幕重算")):
                    yrs2 = annual.list_years(account, force=False)
                    rep2 = annual.build_annual_report(account, 2025, force=False)
                self.assertEqual(yrs2["default_year"], 2025)
                self.assertTrue(rep2["from_cache"])
                self.assertEqual(rep2["chat"]["total"], 17)

                # 用户点击「重新生成」（force=True）：立刻重新扫描并更新为 18 条消息
                rep3 = annual.build_annual_report(account, 2025, force=True)
                self.assertFalse(rep3["from_cache"])
                self.assertEqual(rep3["chat"]["total"], 18)

    def test_annual_render_security_and_zip_packaging(self):
        self.assertEqual(annual_render._normalize_local_base("http://127.0.0.1:18799/"), "http://127.0.0.1:18799")
        self.assertEqual(annual_render._normalize_local_base("https://evil.example.com"), "")
        self.assertEqual(annual_render._safe_png_filename("../../etc/passwd", "fallback.png"), "etc_passwd.png")

        slides = [
            {
                "filename": f"{i:02d}_第{i}幕.png",
                "title": f"0{i} 测试幕",
                "html": f"<section class='aw-stage'><div class='aw-body'>第 {i} 幕</div></section>",
                "width": 1164,
                "height": 820,
                "scale": 2.0,
            }
            for i in range(1, 9)
        ]

        def _fake_render(browser, tmp_dir, idx, filename, title, html_doc, width, height, scale=2.0):
            self.assertIn("http://127.0.0.1:18799/", html_doc)
            return {
                "idx": idx,
                "filename": filename,
                "title": title,
                "bytes": _TINY_PNG,
                "width": 2,
                "height": 2,
                "size": len(_TINY_PNG),
            }

        with mock.patch.object(daily_render, "find_headless_browser", return_value="/mock/chrome"), \
             mock.patch.object(annual_render, "_render_single_slide", side_effect=_fake_render):
            zip_bytes, manifest = annual_render.render_annual_images_zip(
                slides=slides,
                css_text=".aw-stage{color:#111}",
                year=2026,
                base_url="http://127.0.0.1:18799",
                privacy=True,
            )

        self.assertEqual(len(manifest), 8)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = zf.namelist()
            self.assertIn("00_图集说明.txt", names)
            pngs = [n for n in names if n.endswith(".png")]
            self.assertEqual(len(pngs), 8)
            self.assertEqual(zf.read(pngs[0]), _TINY_PNG)
            readme = zf.read("00_图集说明.txt").decode("utf-8")
            self.assertIn("隐私打码：已开启", readme)

    def test_export_images_http_endpoint(self):
        client = server.app.test_client()

        r_bad = client.post("/api/stats/annual/export-images", json={"year": 2026, "slides": []})
        self.assertEqual(r_bad.status_code, 400)

        fake_zip = io.BytesIO()
        with zipfile.ZipFile(fake_zip, "w") as zf:
            zf.writestr("01_年度序章.png", _TINY_PNG)
        with mock.patch.object(
            annual_render,
            "render_annual_images_zip",
            return_value=(fake_zip.getvalue(), [{"filename": "01_年度序章.png", "size": len(_TINY_PNG)}]),
        ):
            r_ok = client.post(
                "/api/stats/annual/export-images",
                json={"year": 2026, "privacy": False, "slides": [{"filename": "01.png", "html": "<div>ok</div>"}]},
            )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.mimetype, "application/zip")
        self.assertEqual(r_ok.headers.get("X-Image-Count"), "1")
        with zipfile.ZipFile(io.BytesIO(r_ok.data), "r") as zf:
            self.assertIn("01_年度序章.png", zf.namelist())


if __name__ == "__main__":
    unittest.main()
