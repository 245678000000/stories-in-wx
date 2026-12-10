"""微信支付监控与消费账本（siwx.pay_ledger & siwx.api_pay）单元测试。"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import io
import sqlite3
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import zstandard

from siwx import annual, paths, pay_ledger, server, stats
from tests._base import IsolatedRootCase


def _build_pay_xml(
    title: str,
    display_name: str = "",
    top_key: str = "使用零钱支付",
    top_val: str = "",
    lines: list[tuple[str, str]] | None = None,
    tx_no: str = "",
    pub_ts: int = 0,
) -> str:
    line_xml = "".join(
        f"<line><key><word>{k}</word></key><value><word>{v}</word></value></line>"
        for k, v in (lines or [])
    )
    return (
        "<msg><appmsg>"
        f"<title>{title}</title>"
        "<mmreader>"
        "<template_header>"
        f"<display_name>{display_name}</display_name>"
        f"<transaction_id>{tx_no}</transaction_id>"
        f"<pub_time>{pub_ts}</pub_time>"
        "</template_header>"
        "<template_detail><line_content>"
        f"<topline><key><word>{top_key}</word></key><value><word>{top_val}</word></value></topline>"
        f"<lines>{line_xml}</lines>"
        "</line_content></template_detail>"
        "</mmreader></appmsg></msg>"
    )


def _build_transfer_xml(tid: str, subtype: int, fee: str, memo: str = "", begin_ts: int = 0) -> str:
    return (
        "<msg><appmsg><type>2000</type><wcpayinfo>"
        f"<paysubtype>{subtype}</paysubtype>"
        f"<feedesc>{fee}</feedesc>"
        f"<transferid>{tid}</transferid>"
        f"<pay_memo>{memo}</pay_memo>"
        f"<begintransfertime>{begin_ts}</begintransfertime>"
        "</wcpayinfo></appmsg></msg>"
    )


def _make_mini_xlsx(rows: list[list[str]]) -> bytes:
    """用纯标准库构造最小合法 .xlsx 账单文件用于测试官方 XLSX 账单导入。"""
    def _col(idx: int) -> str:
        s = ""
        n = idx + 1
        while n:
            n, r = divmod(n - 1, 26)
            s = chr(65 + r) + s
        return s

    row_xmls = []
    for ri, row in enumerate(rows, 1):
        cells = []
        for ci, val in enumerate(row):
            esc_v = str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            cells.append(f'<c r="{_col(ci)}{ri}" t="inlineStr"><is><t>{esc_v}</t></is></c>')
        row_xmls.append(f'<row r="{ri}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return buf.getvalue()


class TestPayLedger(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        pay_ledger.clear_cache()
        self.account = "wxid_owner_1234"
        self.acc = stats._out_root() / self.account
        (self.acc / "contact").mkdir(parents=True, exist_ok=True)
        (self.acc / "message").mkdir(parents=True, exist_ok=True)
        (self.acc / "general").mkdir(parents=True, exist_ok=True)

        self.now = _dt.datetime(2026, 12, 9, 14, 0, 0)

        def _ts(y: int, m: int, d: int, h: int = 12, mi: int = 0) -> int:
            return int(_dt.datetime(y, m, d, h, mi, 0).timestamp())

        # 1. contact.db
        with contextlib.closing(sqlite3.connect(self.acc / "contact" / "contact.db")) as c:
            c.execute(
                "CREATE TABLE contact (username TEXT PRIMARY KEY, nick_name TEXT, remark TEXT, alias TEXT)"
            )
            c.executemany(
                "INSERT INTO contact VALUES (?, ?, ?, ?)",
                [
                    (self.account, "本人", "", "owner"),
                    ("wxid_demo_a", "好友甲", "甲甲", ""),
                    ("wxid_demo_b", "好友乙", "", ""),
                    (pay_ledger.WECHAT_PAY_GH, "微信支付", "", ""),
                ],
            )
            c.commit()

        # 2. biz_message_0.db（微信支付服务号各类凭证 + zstd 压缩 + 含裸 & 商户名）
        zcomp = zstandard.ZstdCompressor()
        pay_tbl = "Msg_" + hashlib.md5(pay_ledger.WECHAT_PAY_GH.encode("utf-8")).hexdigest()
        with contextlib.closing(sqlite3.connect(self.acc / "message" / "biz_message_0.db")) as bconn:
            bconn.execute(
                f"CREATE TABLE [{pay_tbl}] (local_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "server_id INTEGER, local_type INTEGER, create_time INTEGER, message_content BLOB)"
            )
            pay_rows = [
                # 今日消费：星巴克 38.50（餐饮美食，含裸 & 测试容错解析）
                (
                    101, 21474836529, _ts(2026, 12, 9, 9, 30),
                    zcomp.compress(_build_pay_xml(
                        "已支付¥38.50", "Starbucks & Coffee 星巴克", "使用零钱支付", "¥38.50",
                        tx_no="4200000001001", pub_ts=_ts(2026, 12, 9, 9, 30),
                    ).encode("utf-8")),
                ),
                # 本月消费：滴滴打车自动扣费 45.00（交通出行）
                (
                    102, 21474836529, _ts(2026, 12, 5, 20, 10),
                    _build_pay_xml(
                        "已扣费¥45.00", "", "通过零钱扣款", "¥45.00",
                        lines=[("扣费服务", "滴滴出行免密支付"), ("扣费内容", "快车车费")],
                        tx_no="4200000001002", pub_ts=_ts(2026, 12, 5, 20, 10),
                    ),
                ),
                # 本月消费：英文版支付 20.00（Apple 订阅 -> 数码与订阅）
                (
                    103, 21474836529, _ts(2026, 12, 2, 10, 0),
                    _build_pay_xml(
                        "¥20.00 paid", "Apple App Store", "Paid by Balance", "¥20.00",
                        tx_no="4200000001003", pub_ts=_ts(2026, 12, 2, 10, 0),
                    ),
                ),
                # 本月商户退款：10.00（冲减净支出）
                (
                    104, 21474836529, _ts(2026, 12, 6, 15, 0),
                    _build_pay_xml(
                        "退款到账通知", "", "退款金额", "¥10.00",
                        lines=[("退款金额", "￥10.00"), ("商户名称", "滴滴出行"), ("退款方式", "退回零钱")],
                        tx_no="4200000001004", pub_ts=_ts(2026, 12, 6, 15, 0),
                    ),
                ),
                # 今年更早（10 月）：未知小店 100.00（归其他消费，用于测试手工改分类与记忆规则）
                (
                    105, 21474836529, _ts(2026, 10, 12, 18, 0),
                    _build_pay_xml(
                        "已支付¥100.00", "神秘巷子铺", "使用某银行储蓄卡支付", "¥100.00",
                        tx_no="4200000001005", pub_ts=_ts(2026, 10, 12, 18, 0),
                    ),
                ),
                # 零钱提现发起 + 已到账：仅记 1 笔内部流转，不计消费支出
                (
                    106, 21474836529, _ts(2026, 12, 4, 11, 0),
                    _build_pay_xml("零钱提现发起", "", "提现金额", "¥500.00", lines=[("提现金额", "￥500.00")], pub_ts=_ts(2026, 12, 4, 11, 0)),
                ),
                (
                    107, 21474836529, _ts(2026, 12, 4, 11, 5),
                    _build_pay_xml("零钱提现已到账", "", "提现金额", "¥500.00", lines=[("提现金额", "￥500.00"), ("提现银行", "储蓄卡")], pub_ts=_ts(2026, 12, 4, 11, 5)),
                ),
                # 营销通知：必须忽略不入账
                (
                    108, 21474836529, _ts(2026, 12, 8, 12, 0),
                    _build_pay_xml("你有优惠即将过期", "", "优惠额度", "¥5.00", pub_ts=_ts(2026, 12, 8, 12, 0)),
                ),
                # 收款入账：200.00（收入）
                (
                    109, 21474836529, _ts(2026, 12, 7, 13, 0),
                    _build_pay_xml("个人收款码到账¥200.00", "", "收款金额", "¥200.00", lines=[("收款金额", "￥200.00")], tx_no="4200000001009", pub_ts=_ts(2026, 12, 7, 13, 0)),
                ),
            ]
            bconn.executemany(
                f"INSERT INTO [{pay_tbl}] (server_id, local_type, create_time, message_content) VALUES (?, ?, ?, ?)",
                pay_rows,
            )
            bconn.commit()

        # 3. general.db -> transferTable（3 笔转账：1 笔我转出已收、1 笔对方转我已收、1 笔已退还）
        with contextlib.closing(sqlite3.connect(self.acc / "general" / "general.db")) as gconn:
            gconn.execute(
                "CREATE TABLE transferTable ("
                "transfer_id TEXT, transcation_id TEXT, message_server_id INTEGER, "
                "second_message_server_id INTEGER, session_name TEXT, pay_sub_type INTEGER, "
                "pay_receiver TEXT, pay_payer TEXT, begin_transfer_time INTEGER)"
            )
            gconn.executemany(
                "INSERT INTO transferTable VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("TR_OUT_01", "TX_OUT_01", 1, 2, "wxid_demo_a", 3, "wxid_demo_a", self.account, _ts(2026, 12, 9, 12, 0)),
                    ("TR_IN_02",  "TX_IN_02",  3, 4, "wxid_demo_a", 3, self.account, "wxid_demo_a", _ts(2026, 12, 8, 16, 0)),
                    ("TR_REF_03", "TX_REF_03", 5, 6, "wxid_demo_b", 4, "wxid_demo_b", self.account, _ts(2026, 12, 3, 10, 0)),
                ],
            )
            gconn.commit()

        # 4. message_0.db（含转账发起 + 收款/退还多条消息，验证按 transfer_id 完美去重）
        tr_lt = pay_ledger._TRANSFER_LOCAL_TYPE
        with contextlib.closing(sqlite3.connect(self.acc / "message" / "message_0.db")) as mconn:
            mconn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            mconn.executemany(
                "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
                [(1, self.account), (2, "wxid_demo_a"), (3, "wxid_demo_b")],
            )
            for u, rows in [
                ("wxid_demo_a", [
                    # 今日我转出 60.00（备注午饭AA -> 自动归餐饮美食），发起 + 收款两条气泡应去重为 1 笔
                    (tr_lt, _ts(2026, 12, 9, 12, 0), 1, 1, _build_transfer_xml("TR_OUT_01", 1, "￥60.00", "午饭AA", _ts(2026, 12, 9, 12, 0))),
                    (tr_lt, _ts(2026, 12, 9, 12, 1), 2, 2, _build_transfer_xml("TR_OUT_01", 3, "￥60.00", "午饭AA", _ts(2026, 12, 9, 12, 0))),
                    # 本月对方转我 150.00 已收 -> 收入
                    (tr_lt, _ts(2026, 12, 8, 16, 0), 2, 2, _build_transfer_xml("TR_IN_02", 1, "￥150.00", "垫付返还", _ts(2026, 12, 8, 16, 0))),
                    (tr_lt, _ts(2026, 12, 8, 16, 2), 1, 1, _build_transfer_xml("TR_IN_02", 3, "￥150.00", "垫付返还", _ts(2026, 12, 8, 16, 0))),
                ]),
                ("wxid_demo_b", [
                    # 我转出 88.00 但已退还 -> 绝不能计入支出
                    (tr_lt, _ts(2026, 12, 3, 10, 0), 1, 1, _build_transfer_xml("TR_REF_03", 1, "￥88.00", "", _ts(2026, 12, 3, 10, 0))),
                    (tr_lt, _ts(2026, 12, 3, 10, 5), 2, 3, _build_transfer_xml("TR_REF_03", 4, "￥88.00", "", _ts(2026, 12, 3, 10, 0))),
                ]),
            ]:
                tn = "Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()
                mconn.execute(
                    f"CREATE TABLE [{tn}] (local_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "local_type INTEGER, create_time INTEGER, origin_source INTEGER, "
                    "real_sender_id INTEGER, message_content BLOB)"
                )
                mconn.executemany(
                    f"INSERT INTO [{tn}] (local_type, create_time, origin_source, real_sender_id, message_content) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
            mconn.commit()

    def tearDown(self):
        pay_ledger.clear_cache()
        super().tearDown()

    def test_overview_metrics_classification_and_transfers(self):
        """验证今日/本月/今年金额、退款冲减、转账去重、裸 & 容错与用途分类。"""
        ov = pay_ledger.get_overview(self.account, range_mode="month", force=True, now_dt=self.now)
        self.assertTrue(ov["ok"])

        # 今日：星巴克 38.50 + 转出午饭AA 60.00 = 98.50
        self.assertAlmostEqual(ov["kpis"]["today"]["expense"], 98.50)
        self.assertEqual(ov["kpis"]["today"]["count"], 2)

        # 本月：38.50 + 45.00 + 20.00 + 60.00 = 163.50；扣商户退款 10.00 -> 净支出 153.50（退还转账 88 不计入！）
        self.assertAlmostEqual(ov["kpis"]["month"]["expense"], 163.50)
        self.assertAlmostEqual(ov["kpis"]["month"]["refund"], 10.00)
        self.assertAlmostEqual(ov["kpis"]["month"]["net_expense"], 153.50)
        # 本月收入：收款码 200.00 + 好友转入 150.00 = 350.00
        self.assertAlmostEqual(ov["kpis"]["month"]["income"], 350.00)
        # 提现 500 仅计入 withdraw，不混入消费支出
        self.assertAlmostEqual(ov["kpis"]["selected"]["withdraw"], 500.00)

        # 全年：本月 163.50 + 10 月神秘巷子铺 100.00 = 263.50；净支出 253.50
        self.assertAlmostEqual(ov["kpis"]["year"]["expense"], 263.50)
        self.assertAlmostEqual(ov["kpis"]["year"]["net_expense"], 253.50)

        # 本月头号用途应为 餐饮美食（38.50 + 60.00 = 98.50）
        self.assertEqual(ov["by_category"][0]["id"], "dining")
        self.assertAlmostEqual(ov["by_category"][0]["amount"], 98.50)

        # 关闭「计入好友转账」后，今日仅剩星巴克 38.50
        ov_no_tr = pay_ledger.get_overview(
            self.account, range_mode="month", include_transfers=False, now_dt=self.now
        )
        self.assertAlmostEqual(ov_no_tr["kpis"]["today"]["expense"], 38.50)
        self.assertAlmostEqual(ov_no_tr["kpis"]["month"]["expense"], 103.50)

    def test_custom_category_memory_and_budget_alerts_dedup(self):
        """验证单笔改分类自动记住商户规则，以及预算超支桌面提醒去重不刷屏。"""
        ov = pay_ledger.get_overview(self.account, range_mode="year", now_dt=self.now)
        mystery = next(it for it in ov["items"] if it["merchant"] == "神秘巷子铺")
        self.assertEqual(mystery["category"], "other")

        # 改为「购物日用」并记住该商户规则
        pay_ledger.set_transaction_category(
            self.account, mystery["tx_id"], "shopping", merchant="神秘巷子铺", apply_to_merchant=True, note="买纪念品"
        )
        ov2 = pay_ledger.get_overview(self.account, range_mode="year", now_dt=self.now)
        mystery2 = next(it for it in ov2["items"] if it["merchant"] == "神秘巷子铺")
        self.assertEqual(mystery2["category"], "shopping")
        self.assertEqual(mystery2["note"], "买纪念品")

        # 保存预算并验证预警去重
        pay_ledger.save_budget_config(self.account, {"daily_limit": 50.0, "monthly_limit": 100.0, "notify_enabled": True})
        with mock.patch.object(pay_ledger, "_send_budget_notify") as m_notify, \
             mock.patch.object(pay_ledger, "get_overview", wraps=lambda *a, **kw: pay_ledger.get_overview(*a, now_dt=self.now, **kw)):
            # 直接构造带固定时间检查
            pass
        # 通过真实今日数据触发（先插入一条今天实时的记录验证 check_budget_alerts）
        now_real = _dt.datetime.now()
        csv_today = (
            "微信支付账单明细\n"
            "交易时间,交易类型,交易对方,商品,收/支,金额(元),支付方式,当前状态,交易单号,商户单号,备注\n"
            f"{now_real.strftime('%Y-%m-%d %H:%M:%S')},商户消费,实时咖啡馆,拿铁,支出,¥80.00,零钱,支付成功,9990001,M1,/\n"
        ).encode("utf-8")
        pay_ledger.import_official_bill(self.account, "bill.csv", csv_today)
        with mock.patch.object(pay_ledger, "_send_budget_notify") as m_notify:
            fired1 = pay_ledger.check_budget_alerts(self.account)
            self.assertGreaterEqual(len(fired1), 1)
            self.assertGreaterEqual(m_notify.call_count, 1)
            # 同一天重复检查不应再弹窗刷屏
            fired2 = pay_ledger.check_budget_alerts(self.account)
            self.assertEqual(fired2, [])

    def test_official_csv_and_xlsx_import_dedup_and_http_api(self):
        """验证微信官方 CSV/XLSX 账单导入（含单号去重与红包补录）及全套 HTTP API。"""
        # CSV 含 1 笔重复单号（4200000001001）+ 1 笔新红包支出 + 1 笔已全额退款忽略
        csv_body = (
            "微信支付账单明细,,,,,,,,,\n"
            "交易时间,交易类型,交易对方,商品,收/支,金额(元),支付方式,当前状态,交易单号,商户单号,备注\n"
            "2026-12-09 09:30:00,商户消费,星巴克,咖啡,支出,¥38.50,零钱,支付成功,4200000001001,M01,/\n"
            "2026-12-09 10:00:00,微信红包,群红包,新年快乐,支出,¥50.00,零钱,支付成功,4200000099999,M02,/\n"
            "2026-12-09 10:05:00,商户消费,测试取消,商品,支出,¥99.00,零钱,已全额退款,4200000099998,M03,/\n"
        ).encode("utf-8-sig")
        res_csv = pay_ledger.import_official_bill(self.account, "wechat_bill.csv", csv_body)
        self.assertEqual(res_csv["inserted"], 2)
        self.assertEqual(res_csv["skipped"], 1)

        # XLSX 补录 1 笔更早 2025 年消费
        xlsx_bytes = _make_mini_xlsx([
            ["微信支付账单明细列表"],
            ["交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)", "支付方式", "当前状态", "交易单号", "备注"],
            ["2025-11-11 20:00:00", "商户消费", "京东商城", "机械键盘", "支出", "¥299.00", "零钱", "支付成功", "4200000088888", "/"],
        ])
        res_xlsx = pay_ledger.import_official_bill(self.account, "bill_2025.xlsx", xlsx_bytes)
        self.assertEqual(res_xlsx["inserted"], 1)

        # 验证合并去重后：4200000001001 只出现 1 次，且 50 元红包补录成功计入 2026-12
        ov = pay_ledger.get_overview(self.account, range_mode="month", now_dt=self.now)
        self.assertAlmostEqual(ov["kpis"]["today"]["expense"], 148.50)  # 38.50 + 60 + 50（无重复 38.50）

        # 验证年度报告摘要正确接入
        ann_pay = pay_ledger.get_annual_pay_summary(self.account, 2025, acc_dir=self.acc)
        self.assertTrue(ann_pay["available"])
        self.assertAlmostEqual(ann_pay["net_expense"], 299.00)
        self.assertEqual(ann_pay["top_categories"][0]["id"], "shopping")

        # 验证 HTTP API 蓝图全端点
        client = server.app.test_client()
        r_ov = client.get(f"/api/pay/overview?account={self.account}&range=year")
        self.assertEqual(r_ov.status_code, 200)
        self.assertTrue(r_ov.get_json()["ok"])

        r_bg = client.post("/api/pay/budget", json={"account": self.account, "monthly_limit": 2000})
        self.assertEqual(r_bg.status_code, 200)
        self.assertEqual(r_bg.get_json()["budget"]["monthly_limit"], 2000.0)

        r_exp = client.get(f"/api/pay/export?account={self.account}&range=year&format=csv")
        self.assertEqual(r_exp.status_code, 200)
        self.assertIn("Starbucks", r_exp.data.decode("utf-8"))

        r_imp = client.post(
            f"/api/pay/import?account={self.account}",
            data={"file": (io.BytesIO(xlsx_bytes), "dup.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_imp.status_code, 200)
        self.assertEqual(r_imp.get_json()["duplicates"], 1)


if __name__ == "__main__":
    unittest.main()
