"""微信收藏笔记（appmsg type=24）内嵌图片、引用解析与 hardlink Rec 目录单元测试。"""
import gc
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from siwx import api_chat, exporter, media, paths


# 1x1 合法 PNG 测试字节（用于校验明文与加密图片解码）
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestFavNoteRecord(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.p_data = mock.patch.object(paths, "data_dir", return_value=self.root / "data")
        self.p_data.start()

    def tearDown(self):
        self.p_data.stop()
        gc.collect()
        self._tmp.cleanup()

    def _sample_note_xml(self, long_text: str = "") -> str:
        body = long_text or "这是一段收藏笔记测试文本。\n第二行内容用于验证换行保留。"
        return (
            '<msg><appmsg appid="" sdkver="0"><title></title>'
            f'<des>{body[:60]}</des><type>24</type>'
            '<recorditem><![CDATA[<recordinfo><fromscene>2</fromscene>'
            '<datalist count="3">'
            '<dataitem datatype="8" dataid="11111111111111111111111111111111" htmlid="WeNoteHtmlFile">'
            '<datafmt>.htm</datafmt><datatitle>11111111111111111111111111111111.htm</datatitle>'
            '<datadesc>416B</datadesc></dataitem>'
            '<dataitem datatype="2" dataid="22222222222222222222222222222222" htmlid="WeNote_1">'
            '<datafmt>jpg</datafmt><datatitle>22222222222222222222222222222222.png</datatitle>'
            '<fullmd5>aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</fullmd5>'
            '<thumbfullmd5>bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb</thumbfullmd5>'
            '<datasize>45401</datasize></dataitem>'
            '<dataitem datatype="1" dataid="33333333333333333333333333333333" htmlid="-1">'
            f'<datadesc>{body}</datadesc></dataitem>'
            '</datalist></recordinfo>]]></recorditem></appmsg></msg>'
        )

    def test_parse_fav_note_filters_htm_extracts_md5_and_reorders(self):
        long_text = "测试长笔记：" + ("这是一段较长的微信收藏笔记正文。" * 25)
        xml = self._sample_note_xml(long_text)
        self.assertTrue(api_chat._is_recordinfo(xml))

        rec = api_chat._parse_recordinfo(xml)
        self.assertTrue(rec.get("is_note"))
        self.assertEqual(rec["title"], "微信笔记")
        # .htm 内部排版元数据应被过滤，仅保留文本 + 图片 2 项
        self.assertEqual(rec["count"], 2)
        self.assertEqual(len(rec["items"]), 2)
        # 整段正文应前置在图片之前，且不再被 200 字符截断
        self.assertEqual(rec["items"][0]["kind"], "text")
        self.assertEqual(rec["items"][0]["text"], long_text)
        self.assertEqual(rec["items"][1]["kind"], "image")
        self.assertEqual(rec["items"][1]["md5"], "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(rec["items"][1]["thumbMd5"], "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")

        # 文本摘要（供 CSV / 搜索使用）不再露出 .htm 与 .png 文件名
        fmt = api_chat._fmt(103079215153, xml)
        self.assertIn("[微信笔记]", fmt)
        self.assertIn("测试长笔记", fmt)
        self.assertIn("[图片]", fmt)
        self.assertNotIn(".htm", fmt)
        self.assertNotIn(".png", fmt)

        # 导出器不得把收藏笔记误判为文件消息
        self.assertEqual(exporter._extract_file_title(49, xml), "")

    def test_refer_to_fav_note_preserves_readable_content(self):
        import html as _html
        note_xml = self._sample_note_xml()
        refer_xml = (
            "<msg><appmsg><title>这是回复收藏笔记的文字</title><type>57</type>"
            "<refermsg><type>49</type><displayname>林舟</displayname>"
            f"<content>{_html.escape(note_xml)}</content>"
            "<createtime>1796714606</createtime></refermsg></appmsg></msg>"
        )
        q = api_chat._safe_parse_refer(refer_xml)
        self.assertIsNotNone(q)
        self.assertEqual(q["displayname"], "林舟")
        self.assertIn("[微信笔记]", q["content"])
        self.assertIn("这是一段收藏笔记测试文本", q["content"])
        self.assertIn("[图片]", q["content"])

    def test_hardlink_rec_subdir_and_get_image_plaintext(self):
        extra = b"\n\x100123456789abcdef\x10\xf8\xe2\x02"
        self.assertEqual(media._extract_hardlink_subdir(extra), "0123456789abcdef")
        self.assertEqual(media._extract_hardlink_subdir(b"\x10\xf8\xe2\x02"), "")

        wxid = "wxid_owner_1234"
        md5 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        storage_root = self.root / "xwechat_files"
        rec_img = (
            storage_root / wxid / "msg" / "attach"
            / "cccccccccccccccccccccccccccccccc" / "2026-12"
            / "Rec" / "0123456789abcdef" / "Img" / "1"
        )
        rec_img.parent.mkdir(parents=True, exist_ok=True)
        rec_img.write_bytes(_TINY_PNG)

        acc_out = self.root / "output" / wxid
        (acc_out / "hardlink").mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(acc_out / "hardlink" / "hardlink.db")) as conn:
            conn.execute("CREATE TABLE dir2id (username TEXT)")
            conn.execute("INSERT INTO dir2id (rowid, username) VALUES (31, 'cccccccccccccccccccccccccccccccc')")
            conn.execute("INSERT INTO dir2id (rowid, username) VALUES (372, '2026-12')")
            conn.execute("CREATE TABLE db_info (Key TEXT, ValueStdStr TEXT)")
            conn.execute(
                "INSERT INTO db_info (Key, ValueStdStr) VALUES ('uuid', ?)",
                (f"7_AA:BB:CC:DD:EE:FF_{storage_root}",),
            )
            conn.execute(
                "CREATE TABLE image_hardlink_info_v4 "
                "(md5 TEXT, type INTEGER, file_name TEXT, dir1 INTEGER, dir2 INTEGER, extra_buffer BLOB)"
            )
            conn.execute(
                "INSERT INTO image_hardlink_info_v4 VALUES (?, 4, '1', 31, 372, ?)",
                (md5, extra),
            )
            conn.commit()

        cands = media.resolve_image_path(acc_out, md5, wxid)
        self.assertIn(rec_img, cands)

        body, ctype = media.get_image(wxid, md5, acc_out, hq=True)
        self.assertEqual(ctype, "image/png")
        self.assertEqual(body, _TINY_PNG)


if __name__ == "__main__":
    unittest.main()
