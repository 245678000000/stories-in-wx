"""微信支付监控与消费账本引擎（纯本地只读解析 + 轻量本地规则/补录账本）。

三路数据源自动合流并按交易单号去重：
1. 「微信支付」服务号凭证（biz_message_*.db -> gh_3dfda90e39d6）：
   扫码付款、商户消费、自动/免密扣费、商户退款、收款码入账、零钱提现；
   内置容错 XML + 正则双通道解析器，避免含裸 `&` 字符的凭证漏单。
2. 好友私聊/群聊转账（message_*.db subtype=2000 + general.db -> transferTable）：
   按 transfer_id 聚合去重并结合权威状态，精准区分已收款支出/收入与已退还/过期退回。
3. 可选导入的微信官方导出账单（CSV / XLSX，纯标准库零依赖解析）：
   自动按交易单号与时间窗口去重，补齐普通红包与更早历史年份。

同时支持：
- 今日 / 本周 / 本月 / 今年 / 自定义区间多维聚合与趋势图表；
- 10 大生活化用途自动归类 + 用户手动改分类并永久记住商户规则；
- 日预算 / 月预算进度条与实时同步（live_sync）超支提醒；
- Excel / CSV / JSON 账单导出与年度报告消费摘要接入。
"""
from __future__ import annotations

import calendar
import contextlib
import csv
import datetime as _dt
import hashlib
import io
import json
import os
import platform
import re
import sqlite3
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from siwx import api_chat as _chat
from siwx import logger as _slog
from siwx import paths as _paths
from siwx import stats as _stats
from siwx import validate

# 微信支付官方服务号 ID
WECHAT_PAY_GH = "gh_3dfda90e39d6"

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, float, list[dict[str, Any]]]] = {}

# 微信 4.x 转账消息的精确 local_type 值：(2000 << 32) | 49 = 8589934592049
_TRANSFER_LOCAL_TYPE = (2000 << 32) | 49
_SOFT_CACHE_TTL_SEC = 15.0

# 10 大生活化消费用途定义（顺序固定，用于图表和下拉）
CATEGORIES: list[dict[str, str]] = [
    {"id": "dining",        "label": "餐饮美食",   "icon": "🍜", "color": "#f97316"},
    {"id": "transport",     "label": "交通出行",   "icon": "🚗", "color": "#0ea5e9"},
    {"id": "shopping",      "label": "购物日用",   "icon": "🛍️", "color": "#ec4899"},
    {"id": "digital",       "label": "数码与订阅", "icon": "📱", "color": "#6366f1"},
    {"id": "housing",       "label": "居住与生活", "icon": "🏠", "color": "#14b8a6"},
    {"id": "health",        "label": "医疗健康",   "icon": "🏥", "color": "#ef4444"},
    {"id": "entertainment", "label": "休闲娱乐",   "icon": "🎬", "color": "#a855f7"},
    {"id": "education",     "label": "学习教育",   "icon": "📚", "color": "#3b82f6"},
    {"id": "transfer",      "label": "好友转账",   "icon": "🤝", "color": "#07c160"},
    {"id": "other",         "label": "其他消费",   "icon": "📦", "color": "#64748b"},
]
CATEGORY_MAP: dict[str, dict[str, str]] = {c["id"]: c for c in CATEGORIES}

# 智能分类关键词规则（按优先级从高到低匹配，命中即归类）
_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("dining", (
        "美团", "美餐", "饿了么", "肯德基", "kfc", "麦当劳", "mcdonald", "汉堡王", "必胜客", "达美乐",
        "塔斯汀", "华莱士", "星巴克", "starbucks", "瑞幸", "luckin", "coffee", "cafe", "库迪",
        "霸王茶姬", "喜茶", "奈雪", "蜜雪冰城", "古茗", "茶百道", "一点点", "沪上阿姨", "书亦",
        "益禾堂", "茶颜悦色", "爷爷不泡茶", "海底捞", "巴奴", "呷哺", "太二", "西贝", "外婆家",
        "绿茶餐厅", "萨莉亚", "吉野家", "真功夫", "老乡鸡", "乡村基", "米村拌饭", "和府捞面",
        "遇见小面", "杨国福", "张亮麻辣烫", "绝味", "周黑鸭", "紫燕", "好利来", "鲍师傅",
        "盒马", "叮咚买菜", "朴朴", "小象超市", "多多买菜", "美团优选", "很久以前",
        "餐饮", "饭店", "酒楼", "餐厅", "小吃", "外卖", "奶茶", "咖啡", "烧烤", "火锅", "面馆",
        "米线", "米粉", "麻辣烫", "烤肉", "自助餐", "甜品", "烘焙", "面包", "蛋糕", "水果", "鲜果",
        "生鲜", "菜场", "食堂", "早点", "早餐", "午饭", "晚饭", "宵夜", "夜宵", "饮品", "茶饮",
        "零食", "炒菜", "盖饭", "饺子", "包子", "炸鸡", "烤鱼", "龙虾", "烤串", "羊肉", "牛肉",
        "排骨", "小厨", "私房菜", "茶楼", "粥铺", "卤味", "熟食", "食品", "拉面", "砂锅", "酸菜鱼",
    )),
    ("transport", (
        "滴滴", "高德打车", "曹操出行", "t3出行", "享道出行", "如祺", "阳光出行", "花小猪", "嘀嗒",
        "哈啰", "青桔", "美团单车", "松果出行", "骑行", "单车", "电单车",
        "12306", "中国铁路", "中铁", "铁旅", "携程", "去哪儿", "飞猪", "同程", "智行", "航旅",
        "航空", "机票", "火车票", "车票", "高铁", "地铁", "公交", "通卡", "乘车码", "交通卡",
        "中石化", "中石油", "中国石化", "中国石油", "壳牌", "加油", "油站", "充电", "特来电",
        "星星充电", "国家电网", "蔚来", "小鹏", "特斯拉", "停车", "泊车", "高速", "etc",
        "打车", "出行", "顺风车", "客运", "轮渡", "出租车", "车费", "路费", "过路费", "洗车", "修车",
    )),
    ("digital", (
        "apple", "app store", "icloud", "itunes", "google", "openai", "chatgpt", "claude",
        "anthropic", "cursor", "github", "cloudflare", "vercel", "notion", "spotify", "netflix",
        "腾讯视频", "爱奇艺", "优酷", "芒果tv", "哔哩哔哩", "bilibili", "b站", "网易云音乐",
        "qq音乐", "酷狗", "喜马拉雅", "qq会员", "微信读书", "百度网盘", "夸克网盘", "阿里云盘",
        "wps", "金山办公", "阿里云", "腾讯云", "华为云", "火山引擎", "字节跳动",
        "steam", "任天堂", "playstation", "xbox", "米哈游", "王者荣耀", "和平精英", "腾讯游戏", "网易游戏",
        "中国移动", "中国联通", "中国电信", "广电", "话费", "流量", "宽带", "通讯", "通信", "网费",
        "vip", "svip", "会员", "续费", "订阅", "云服务", "软件", "充值", "域名", "服务器",
    )),
    ("housing", (
        "房租", "租金", "租房", "物业", "水费", "电费", "燃气", "煤气", "暖气", "供暖", "水电",
        "宿舍", "水控", "水管", "电控", "云裳", "物联", "洗衣", "干洗", "烘干", "洗澡", "澡堂",
        "校园卡", "一卡通", "饮水", "直饮水", "扫扫易付", "易付",
        "自如", "链家", "贝壳", "我爱我家", "泊寓", "冠寓", "长租",
        "酒店", "宾馆", "民宿", "客栈", "旅馆", "公寓", "华住", "全季", "桔子", "汉庭", "亚朵",
        "如家", "维也纳", "锦江", "希尔顿", "万豪", "洲际", "凯悦", "爱彼迎", "airbnb", "途家",
        "顺丰", "菜鸟", "中通", "圆通", "韵达", "申通", "极兔", "邮政", "ems", "京东快递", "德邦",
        "丰巢", "快递", "寄件", "运费", "搬家", "货拉拉", "快狗", "家政", "保洁", "开锁",
    )),
    ("health", (
        "医院", "诊所", "卫生院", "社康", "门诊", "保健院", "药房", "大药房", "药店", "医药",
        "老百姓", "益丰", "大参林", "一心堂", "海王星辰", "同仁堂", "国大药房", "叮当快药",
        "美年大健康", "爱康国宾", "慈铭", "体检", "挂号", "医疗", "医保", "牙科", "口腔", "眼科",
        "中医", "理疗", "按摩", "推拿", "足浴", "健身", "keep", "乐刻", "超级猩猩", "瑜伽",
        "游泳", "羽毛球", "网球", "球馆", "体育", "理发", "美发", "造型", "美容", "护肤", "皮肤管理",
    )),
    ("entertainment", (
        "电影", "影城", "影院", "万达影城", "cgv", "猫眼", "淘票票", "大麦", "纷玩岛", "摩天轮",
        "演出", "演唱会", "音乐节", "话剧", "脱口秀", "livehouse", "酒吧", "清吧", "ktv",
        "剧本杀", "密室", "桌游", "台球", "桌球", "保龄球", "网吧", "网咖", "电竞", "游乐",
        "迪士尼", "环球影城", "方特", "长隆", "欢乐谷", "景区", "门票", "公园", "动物园", "博物馆",
        "展览", "漫展", "盲盒", "泡泡玛特", "抓娃娃", "彩票", "体彩", "福彩", "旅游",
    )),
    ("education", (
        "书店", "新华书店", "西西弗", "诚品", "当当", "多抓鱼", "孔夫子", "图书", "得到", "知乎", "极客时间",
        "慕课", "网易云课堂", "腾讯课堂", "新东方", "学而思", "粉笔", "中公", "华图", "驾校", "知网",
        "课程", "培训", "教育", "学习", "考试", "报名费", "学费", "书费", "教材", "打印", "复印", "文具", "晨光",
        "校园", "大学", "学院", "师范", "办公",
    )),
    ("shopping", (
        "京东", "淘宝", "天猫", "拼多多", "抖音电商", "抖店", "快手小店", "小红书", "得物", "唯品会",
        "苏宁", "网易严选", "小米有品", "名创优品", "屈臣氏", "丝芙兰", "无印良品", "muji", "宜家", "ikea",
        "优衣库", "zara", "hm", "耐克", "nike", "阿迪达斯", "adidas", "安踏", "李宁", "迪卡侬",
        "山姆", "开市客", "costco", "沃尔玛", "永辉", "大润发", "华润万家", "物美", "联华", "胖东来",
        "全家", "familymart", "7-11", "7eleven", "罗森", "lawson", "便利蜂", "美宜佳", "天福", "红旗连锁",
        "超市", "便利店", "百货", "商超", "商城", "商贸", "贸易", "专卖店", "旗舰店", "小卖部",
        "零售", "日用", "杂货", "花店", "鲜花", "宠物", "母婴", "数码", "电器", "服装", "鞋服", "美妆",
    )),
]

# 仅做非消费过滤的微信支付营销/状态标题前缀或关键词
_IGNORE_PAY_TITLES = (
    "微信支付有优惠",
    "你有优惠",
    "你有多张优惠",
    "优惠已使用",
    "提现免费券",
    "先享后付",
    "先用后付",
    "咨询的订单",
    "你报名的活动",
    "转入零钱通",
    "退款申请受理",
    "退款发起通知",
    "账单提醒",
    "月账单",
    "周账单",
    "记账日报",
    "记账周报",
    "记账月报",
    "服务开通",
    "签约成功",
    "解约成功",
    "自动扣费签约",
    "支付分",
    "免费领取",
    "免密支付开通",
    "到账语音",
    "信用卡还款提醒",
)

_AMOUNT_RE = re.compile(r"[¥￥]\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)")
_PLAIN_NUM_RE = re.compile(r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)")
_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_DEFAULT_BUDGET = {
    "daily_limit": 0.0,       # 每日预算（元），0 表示未开启
    "monthly_limit": 0.0,     # 每月预算（元），0 表示未开启
    "warn_ratio": 80,         # 预警百分比（如 80%）
    "notify_enabled": True,   # 超支/达到预警线时发原生桌面通知
    "include_transfers": True,  # 支出总览与预算是否计入好友转出（默认计入，用户可随时切换）
}


def _ledger_dir() -> Path:
    d = _paths.data_dir() / "pay_ledger"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ledger_db_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    return _ledger_dir() / f"{account}_ledger.sqlite"


def _sqlite_ro_uri(path: Path) -> str:
    """构造安全的只读 SQLite file URI，避免路径含 #/?/% 时打开失败。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


def _open_rw_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return conn


def _open_ro_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return conn


def _init_ledger_db(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS merchant_rules (
            merchant TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tx_overrides (
            tx_id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            excluded INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS budget_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS budget_alerts_sent (
            alert_key TEXT PRIMARY KEY,
            sent_at INTEGER NOT NULL,
            detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS imported_tx (
            tx_id TEXT PRIMARY KEY,
            ts INTEGER NOT NULL,
            direction TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            merchant TEXT NOT NULL,
            item_desc TEXT NOT NULL DEFAULT '',
            pay_method TEXT NOT NULL DEFAULT '',
            trade_type TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'done',
            source TEXT NOT NULL DEFAULT 'official_bill',
            imported_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_imp_ts ON imported_tx(ts DESC);
    """)


def _parse_cents(raw: str | float | int | None) -> int:
    """将金额字符串（如 '¥128.50'、'1,234.5'）精确转为整型分（cents），杜绝浮点误差。"""
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(round(float(raw) * 100)))
    s = str(raw).strip()
    if not s:
        return 0
    m = _AMOUNT_RE.search(s) or _PLAIN_NUM_RE.search(s)
    if not m:
        return 0
    num_s = m.group(1).replace(",", "")
    try:
        if "." in num_s:
            whole, frac = num_s.split(".", 1)
            frac = (frac + "00")[:2]
            return max(0, int(whole or "0") * 100 + int(frac))
        return max(0, int(num_s) * 100)
    except ValueError:
        return 0


def _cents_to_yuan(cents: int) -> float:
    return round(int(cents or 0) / 100.0, 2)


def _fmt_dt(ts: int) -> str:
    if not ts or ts <= 0:
        return ""
    lt = time.localtime(int(ts))
    return f"{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d} {lt.tm_hour:02d}:{lt.tm_min:02d}"


def _fmt_date(ts: int) -> str:
    if not ts or ts <= 0:
        return ""
    lt = time.localtime(int(ts))
    return f"{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}"


def _clean_pay_method(raw: str) -> str:
    """规范化支付方式展示文案（如 '使用零钱支付' -> '零钱'，'Paid by Balance' -> '零钱'）。"""
    s = (raw or "").strip()
    if not s:
        return "微信支付"
    low = s.lower()
    if "balance" in low or "零钱通" in s:
        return "零钱通" if "零钱通" in s else "零钱"
    if "零钱" in s:
        return "零钱"
    # 去掉前缀「使用」「通过」和后缀「支付」「扣款」「付款」
    s = re.sub(r"^(?:使用|通过|Paid by\s+)", "", s, flags=re.I)
    s = re.sub(r"(?:支付|扣款|付款)$", "", s)
    s = s.strip()
    return s or "微信支付"


def classify_expense(
    merchant: str,
    item_desc: str = "",
    source: str = "wechat_pay",
    custom_rules: dict[str, str] | None = None,
) -> str:
    """根据用户记忆规则 + 内置生活化关键词，将交易自动归入 10 大用途之一。"""
    m_clean = (merchant or "").strip()
    if custom_rules and m_clean and m_clean in custom_rules:
        cid = custom_rules[m_clean]
        if cid in CATEGORY_MAP:
            return cid

    blob = f"{m_clean} {item_desc or ''}".strip().lower()
    if blob:
        for cat_id, keywords in _CATEGORY_RULES:
            for kw in keywords:
                if kw in blob:
                    return cat_id

    if source in ("transfer", "redpacket"):
        return "transfer"
    return "other"


def _xml_tag_text(raw: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>", raw, re.S | re.I)
    return m.group(1).strip() if m else ""


def _parse_pay_card_xml(raw_text: str, create_time: int, server_id: str) -> dict[str, Any] | None:
    """容错解析单条「微信支付」官方凭证消息（gh_3dfda90e39d6）。

    返回统一交易字典，非资金类营销通知返回 None。
    """
    if not raw_text:
        return None
    idx = raw_text.find("<msg>")
    xml_part = raw_text[idx:] if idx >= 0 else raw_text

    title = ""
    display_name = ""
    tx_no = ""
    pub_ts = 0
    top_k = ""
    top_v = ""
    lines: dict[str, str] = {}
    des = ""

    # 优先使用容错清洗后的标准 XML 解析器
    cleaned = _CTRL_CHAR_RE.sub("", xml_part)
    cleaned = _BARE_AMP_RE.sub("&amp;", cleaned)
    parsed_ok = False
    try:
        root = ET.fromstring(cleaned)
        parsed_ok = True
        title = (root.findtext("./appmsg/title") or "").strip()
        des = (root.findtext("./appmsg/des") or "").strip()
        display_name = (root.findtext("./appmsg/mmreader/template_header/display_name") or "").strip()
        tx_no = (root.findtext("./appmsg/mmreader/template_header/transaction_id") or "").strip()
        pub_s = (root.findtext("./appmsg/mmreader/template_header/pub_time") or "").strip()
        if pub_s.isdigit():
            pub_ts = int(pub_s)
        top_k = (root.findtext("./appmsg/mmreader/template_detail/line_content/topline/key/word") or "").strip()
        top_v = (root.findtext("./appmsg/mmreader/template_detail/line_content/topline/value/word") or "").strip()
        for ln in root.findall("./appmsg/mmreader/template_detail/line_content/lines/line"):
            k = (ln.findtext("./key/word") or "").strip()
            v = (ln.findtext("./value/word") or "").strip()
            if k:
                lines[k] = v
    except ET.ParseError:
        pass

    if not parsed_ok:
        # 正则兜底解析，确保含特殊字符的 100% 账单卡片不漏单
        title = _xml_tag_text(xml_part, "title")
        des = _xml_tag_text(xml_part, "des")
        display_name = _xml_tag_text(xml_part, "display_name")
        tx_no = _xml_tag_text(xml_part, "transaction_id")
        pub_s = _xml_tag_text(xml_part, "pub_time")
        if pub_s.isdigit():
            pub_ts = int(pub_s)
        m_top = re.search(
            r"<topline>.*?<key>.*?<word>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</word>.*?"
            r"<value>.*?<word>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</word>",
            xml_part,
            re.S | re.I,
        )
        if m_top:
            top_k, top_v = m_top.group(1).strip(), m_top.group(2).strip()
        for mk, mv in re.findall(
            r"<line>.*?<key>.*?<word>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</word>.*?"
            r"<value>.*?<word>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</word>",
            xml_part,
            re.S | re.I,
        ):
            if mk.strip():
                lines[mk.strip()] = mv.strip()

    if not title:
        return None
    for ig in _IGNORE_PAY_TITLES:
        if ig in title:
            return None

    ts = pub_ts if pub_ts > 1_000_000_000 else int(create_time or 0)
    if ts <= 1_000_000_000:
        return None

    # 判断资金方向与类型
    direction = ""
    trade_type = ""
    refund_scope = ""
    amount_cents = 0
    merchant = display_name
    item_desc = ""
    pay_method = _clean_pay_method(top_k)

    # 1) 商户支付 / 扫码支付 / 英文版支付
    if title.startswith("已支付") or re.search(r"paid$", title, re.I) or title.startswith(("付款成功", "支付成功", "购买成功")):
        direction = "expense"
        trade_type = "商户消费"
        amount_cents = _parse_cents(top_v) or _parse_cents(title) or _parse_cents(lines.get("付款金额"))
        merchant = merchant or lines.get("收款方") or lines.get("商户名称") or lines.get("商品详情") or "微信支付商户"
        item_desc = lines.get("商品详情") or lines.get("备注") or lines.get("商品说明") or ""
        if lines.get("付款方式"):
            pay_method = _clean_pay_method(lines["付款方式"])

    # 2) 免密/自动扣费（乘车码、会员续费、免押扣款等）
    elif title.startswith("已扣费") or "扣费成功" in title:
        direction = "expense"
        trade_type = "自动扣费"
        amount_cents = (
            _parse_cents(lines.get("扣费金额"))
            or _parse_cents(top_v)
            or _parse_cents(title)
        )
        svc = lines.get("扣费服务") or lines.get("扣费项目") or ""
        cnt = lines.get("扣费内容") or lines.get("备注") or ""
        merchant = svc or merchant or "自动扣费服务"
        item_desc = cnt
        if lines.get("扣费方式"):
            pay_method = _clean_pay_method(lines["扣费方式"])

    # 3) 退款到账通知（区分商户退款 / 红包退款 / 转账退款）
    elif "退款到账" in title:
        direction = "refund"
        amount_cents = _parse_cents(lines.get("退款金额")) or _parse_cents(top_v) or _parse_cents(title)
        if "红包退款" in title:
            trade_type = "红包退回"
            refund_scope = "redpacket"
            merchant = "微信红包退回"
            item_desc = lines.get("退款原因") or lines.get("备注") or ""
        elif "转账" in title:
            trade_type = "转账退回"
            refund_scope = "transfer"
            merchant = "转账过期/退回"
            item_desc = lines.get("退款原因") or lines.get("备注") or ""
        else:
            trade_type = "商户退款"
            refund_scope = "merchant"
            merchant = lines.get("商户名称") or merchant or "商户退款"
            item_desc = lines.get("商品详情") or lines.get("退款原因") or ""
        if lines.get("退款方式"):
            pay_method = _clean_pay_method(lines["退款方式"])

    # 4) 个人收款码 / 收款入账 / 春节活动红包到账
    elif ("收款" in title and ("到账" in title or "入账" in title)) or "红包到账" in title:
        direction = "income"
        trade_type = "收款入账" if "收款" in title else "活动红包入账"
        amount_cents = (
            _parse_cents(lines.get("收款金额"))
            or _parse_cents(top_v)
            or _parse_cents(title)
        )
        merchant = lines.get("付款方") or merchant or title
        item_desc = lines.get("转账备注") or lines.get("汇总") or lines.get("备注") or ""
        if lines.get("收款账户"):
            pay_method = _clean_pay_method(lines["收款账户"])

    # 5) 零钱提现（资产内部流转，只采纳「已到账」避免「发起+到账」重复记两次）
    elif "零钱提现已到账" in title:
        direction = "transfer_self"
        trade_type = "零钱提现"
        amount_cents = _parse_cents(lines.get("提现金额")) or _parse_cents(top_v)
        bank = lines.get("提现银行") or "银行卡"
        merchant = f"提现至{bank}"
        item_desc = lines.get("备注") or ""
        pay_method = "零钱"
    else:
        return None

    if amount_cents <= 0:
        return None

    uid = tx_no or f"wxpay_{server_id or ts}_{amount_cents}_{hashlib.md5(merchant.encode('utf-8')).hexdigest()[:8]}"
    return {
        "tx_id": uid,
        "tx_no": tx_no,
        "ts": ts,
        "direction": direction,          # expense | income | refund | transfer_self
        "refund_scope": refund_scope,    # "" | merchant | transfer | redpacket
        "amount_cents": amount_cents,
        "merchant": merchant[:80],
        "item_desc": item_desc[:120],
        "pay_method": pay_method[:40],
        "trade_type": trade_type,
        "source": "wechat_pay",
        "status": "done",
        "peer_wxid": "",
    }


def _scan_wechat_pay_records(acc: Path) -> list[dict[str, Any]]:
    """扫描 biz_message_*.db 中的「微信支付」官方凭证表。"""
    msg_dir = acc / "message"
    if not msg_dir.is_dir():
        return []
    tn = "Msg_" + hashlib.md5(WECHAT_PAY_GH.encode("utf-8")).hexdigest()
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for dbp in sorted(msg_dir.glob("*message_*.db")):
        if dbp.name.startswith("message_fts") or dbp.name.startswith("media_"):
            continue
        try:
            with contextlib.closing(_open_ro_db(dbp)) as conn:
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tn,)
                ).fetchone():
                    continue
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info([{tn}])")}
                srv_col = "server_id" if "server_id" in cols else "local_id"
                for ct, sid, mc in conn.execute(
                    f"SELECT create_time, {srv_col}, message_content FROM [{tn}] WHERE create_time > 1000000000"
                ):
                    if not mc:
                        continue
                    s = _chat._decode_content(mc)
                    rec = _parse_pay_card_xml(s, int(ct or 0), str(sid or ""))
                    if rec is None:
                        continue
                    key = rec["tx_no"] or rec["tx_id"]
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                    records.append(rec)
        except sqlite3.Error:
            continue
    return records


def _scan_transfer_records(
    acc: Path,
    account: str,
    name_map: dict[str, str],
) -> list[dict[str, Any]]:
    """扫描私聊/群聊转账消息并与 general.db -> transferTable 交叉校验，按 transfer_id 去重。"""
    msg_dir = acc / "message"
    if not msg_dir.is_dir():
        return []

    my_base, self_ids = _chat.self_ids_for(acc, account)
    owners = set(self_ids) | ({my_base} if my_base else set()) | {account}
    tmap = _chat._table_to_chat_map(acc)

    # 1. 读取 general.db -> transferTable 权威状态、付款/收款方及涉及会话集合（用于定向加速扫描）
    tb_meta: dict[str, dict[str, Any]] = {}
    target_tables: set[str] = set()
    gdb = acc / "general" / "general.db"
    if gdb.is_file():
        try:
            with contextlib.closing(_open_ro_db(gdb)) as gc:
                if gc.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transferTable'"
                ).fetchone():
                    for tid, pst, payer, receiver, btime, session in gc.execute(
                        "SELECT transfer_id, pay_sub_type, pay_payer, pay_receiver, "
                        "begin_transfer_time, session_name FROM transferTable"
                    ):
                        t_s = str(tid or "").strip()
                        sess_s = str(session or "").strip()
                        if sess_s:
                            target_tables.add("Msg_" + hashlib.md5(sess_s.encode("utf-8")).hexdigest())
                        if t_s:
                            tb_meta[t_s] = {
                                "status": int(pst or 0),
                                "payer": str(payer or "").strip(),
                                "receiver": str(receiver or "").strip(),
                                "begin_ts": int(btime or 0),
                                "session": sess_s,
                            }
        except sqlite3.Error:
            pass

    # 2. 跨 message_*.db 定向收集 subtype=2000 转账卡片（若有 transferTable 仅扫涉及会话，提速 100×）
    grouped: dict[str, dict[str, Any]] = {}
    for dbp in sorted(msg_dir.glob("message_*.db")):
        try:
            with contextlib.closing(_open_ro_db(dbp)) as conn:
                smap = _chat._sender_map(conn)
                all_tables = [
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                    )
                ]
                scan_tables = [tn for tn in all_tables if tn in target_tables] if target_tables else all_tables
                for tn in scan_tables:
                    chat = tmap.get(tn, "")
                    if not chat or _chat._is_official_account(chat):
                        continue
                    try:
                        rows = conn.execute(
                            f"SELECT create_time, origin_source, real_sender_id, message_content "
                            f"FROM [{tn}] WHERE local_type = ?",
                            (_TRANSFER_LOCAL_TYPE,),
                        ).fetchall()
                    except sqlite3.Error:
                        continue
                    for ct, origin, rsid, mc in rows:
                        if not mc:
                            continue
                        s = _chat._decode_content(mc)
                        if not s:
                            continue
                        tid = _xml_tag_text(s, "transferid") or _xml_tag_text(s, "transcationid")
                        if not tid:
                            continue
                        sub_s = _xml_tag_text(s, "paysubtype")
                        sub = int(sub_s) if sub_s.isdigit() else 0
                        fee_cents = _parse_cents(_xml_tag_text(s, "feedesc"))
                        memo = _xml_tag_text(s, "pay_memo")
                        btime_s = _xml_tag_text(s, "begintransfertime")
                        btime = int(btime_s) if btime_s.isdigit() else 0
                        ts = btime if btime > 1_000_000_000 else int(ct or 0)

                        sender_wxid = _chat._resolve_row_sender(
                            s, int(origin or 0), int(rsid or 0), smap, my_base, self_ids,
                            chat.endswith("@chatroom"), chat,
                        )
                        is_me_msg = (sender_wxid in owners) or (int(origin or 0) == 1 and not chat.endswith("@chatroom"))

                        g = grouped.get(tid)
                        if g is None:
                            g = {
                                "tid": tid,
                                "chat": chat,
                                "ts": ts,
                                "amount_cents": fee_cents,
                                "memo": memo,
                                "subtypes": set(),
                                "init_is_me": None,
                                "recv_is_me": None,
                            }
                            grouped[tid] = g
                        else:
                            if ts > 1_000_000_000 and (g["ts"] <= 1_000_000_000 or ts < g["ts"]):
                                g["ts"] = ts
                            if fee_cents > 0 and g["amount_cents"] <= 0:
                                g["amount_cents"] = fee_cents
                            if memo and not g["memo"]:
                                g["memo"] = memo

                        if sub > 0:
                            g["subtypes"].add(sub)
                        if sub in (1, 8, 9):
                            g["init_is_me"] = is_me_msg
                        elif sub == 3:
                            # sub=3 是收款确认气泡，发送这条确认气泡的人是收款方
                            g["recv_is_me"] = is_me_msg
        except sqlite3.Error:
            continue

    now_ts = int(time.time())
    records: list[dict[str, Any]] = []
    for tid, g in grouped.items():
        if g["amount_cents"] <= 0 or g["ts"] <= 1_000_000_000:
            continue
        meta = tb_meta.get(tid) or {}
        tb_st = int(meta.get("status") or 0)
        subs = g["subtypes"]

        # 确定成交状态：优先识别已退还/过期退回，其次已收款
        if tb_st in (2, 4) or 4 in subs or 2 in subs:
            # 已退还 / 过期退回：不计入消费与收入
            continue
        accepted = (tb_st == 3) or (3 in subs) or (10 in subs)
        if not accepted:
            # 超过 24 小时未收款视为自动过期，不计支出；24 小时内标 pending 也不计已成交支出
            if now_ts - g["ts"] > 86400:
                continue
            continue

        # 精准判断付款方是否是本人
        payer = meta.get("payer") or ""
        receiver = meta.get("receiver") or ""
        if payer:
            is_me_payer = payer in owners
        elif receiver:
            is_me_payer = receiver not in owners
        elif g["init_is_me"] is not None:
            is_me_payer = bool(g["init_is_me"])
        elif g["recv_is_me"] is not None:
            is_me_payer = not bool(g["recv_is_me"])
        else:
            continue

        peer_wxid = receiver if is_me_payer else payer
        if not peer_wxid or peer_wxid in owners:
            peer_wxid = g["chat"]
        peer_name = name_map.get(peer_wxid) or name_map.get(g["chat"]) or peer_wxid or "微信好友"

        records.append({
            "tx_id": f"tr_{tid}",
            "tx_no": tid,
            "ts": g["ts"],
            "direction": "expense" if is_me_payer else "income",
            "refund_scope": "",
            "amount_cents": g["amount_cents"],
            "merchant": f"转账给 {peer_name}" if is_me_payer else f"收到 {peer_name} 转账",
            "item_desc": g["memo"],
            "pay_method": "微信转账",
            "trade_type": "微信转账",
            "source": "transfer",
            "status": "done",
            "peer_wxid": peer_wxid,
        })
    return records


def _load_ledger_state(account: str) -> tuple[dict[str, str], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """读取用户自定义商户分类规则、单笔覆写与手动导入的官方账单。"""
    rules: dict[str, str] = {}
    overrides: dict[str, dict[str, Any]] = {}
    imported: list[dict[str, Any]] = []
    try:
        dbp = _ledger_db_path(account)
        if not dbp.is_file():
            return rules, overrides, imported
        with contextlib.closing(_open_ro_db(dbp)) as conn:
            for m, c in conn.execute("SELECT merchant, category FROM merchant_rules"):
                if m and c in CATEGORY_MAP:
                    rules[str(m)] = str(c)
            for tid, cat, note, excl in conn.execute(
                "SELECT tx_id, category, note, excluded FROM tx_overrides"
            ):
                overrides[str(tid)] = {
                    "category": str(cat or ""),
                    "note": str(note or ""),
                    "excluded": bool(excl),
                }
            for row in conn.execute(
                "SELECT tx_id, ts, direction, amount_cents, merchant, item_desc, "
                "pay_method, trade_type, status, source FROM imported_tx"
            ):
                imported.append({
                    "tx_id": str(row[0]),
                    "tx_no": str(row[0]).removeprefix("imp_"),
                    "ts": int(row[1] or 0),
                    "direction": str(row[2] or "expense"),
                    "refund_scope": "merchant" if row[2] == "refund" else "",
                    "amount_cents": int(row[3] or 0),
                    "merchant": str(row[4] or ""),
                    "item_desc": str(row[5] or ""),
                    "pay_method": str(row[6] or ""),
                    "trade_type": str(row[7] or ""),
                    "status": str(row[8] or "done"),
                    "source": str(row[9] or "official_bill"),
                    "peer_wxid": "",
                })
    except (sqlite3.Error, ValueError):
        pass
    return rules, overrides, imported


def _source_signature(acc: Path, account: str) -> tuple:
    """签名仅追踪微信支付服务号库、general.db（含 transferTable）与本地规则账本，避免普通群聊消息击穿缓存。"""
    items: list[tuple] = []
    msg_dir = acc / "message"
    if msg_dir.is_dir():
        for p in sorted(msg_dir.glob("biz_message_*.db")):
            try:
                st = p.stat()
                items.append((p.name, st.st_size, st.st_mtime_ns))
            except OSError:
                pass
    for rel in (("general", "general.db"), ("contact", "contact.db")):
        p = acc.joinpath(*rel)
        if p.is_file():
            try:
                st = p.stat()
                items.append((rel[1], st.st_size, st.st_mtime_ns))
            except OSError:
                pass
    try:
        lp = _ledger_db_path(account)
        if lp.is_file():
            st = lp.stat()
            items.append(("ledger.sqlite", st.st_size, st.st_mtime_ns))
    except Exception:
        pass
    return tuple(items)


def clear_cache(account: str | None = None) -> None:
    with _LOCK:
        if account:
            _CACHE.pop(account, None)
        else:
            _CACHE.clear()


def _load_all_transactions(
    account: str,
    acc_dir: Path | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """汇总全部交易流水（自动监控 + 转账 + 官方账单补录），带签名缓存。"""
    acc = acc_dir or validate.account_dir(account, must_exist=True)
    if acc is None:
        return []

    sig = _source_signature(acc, account)
    now_m = time.monotonic()
    if not force:
        with _LOCK:
            hit = _CACHE.get(account)
            if hit is not None and (hit[0] == sig or (now_m - hit[1]) < _SOFT_CACHE_TTL_SEC):
                return hit[2]

    name_map = _stats._contact_name_map(account)
    rules, overrides, imported = _load_ledger_state(account)

    pay_rows = _scan_wechat_pay_records(acc)
    tr_rows = _scan_transfer_records(acc, account, name_map)

    merged: list[dict[str, Any]] = []
    seen_tx_no: set[str] = set()
    # 用于官方导入账单模糊去重：(ts//120, amount_cents, direction)
    fuzzy_keys: set[tuple[int, int, str]] = set()

    for r in pay_rows + tr_rows:
        if r.get("tx_no"):
            seen_tx_no.add(r["tx_no"])
        fuzzy_keys.add((r["ts"] // 120, r["amount_cents"], r["direction"]))
        merged.append(r)

    # 合并用户导入的微信官方账单（优先按交易单号去重，次按 2 分钟 + 同金额同方向去重）
    for imp in imported:
        tn = (imp.get("tx_no") or "").strip()
        if tn and tn in seen_tx_no:
            continue
        fk = (imp["ts"] // 120, imp["amount_cents"], imp["direction"])
        fk_prev = (imp["ts"] // 120 - 1, imp["amount_cents"], imp["direction"])
        fk_next = (imp["ts"] // 120 + 1, imp["amount_cents"], imp["direction"])
        if fk in fuzzy_keys or fk_prev in fuzzy_keys or fk_next in fuzzy_keys:
            continue
        if tn:
            seen_tx_no.add(tn)
        fuzzy_keys.add(fk)
        merged.append(imp)

    # 应用智能用途分类与用户单笔覆写
    final_rows: list[dict[str, Any]] = []
    for r in merged:
        tid = r["tx_id"]
        ov = overrides.get(tid) or {}
        if ov.get("excluded"):
            continue
        if r["direction"] == "expense":
            cat_id = ov.get("category") if ov.get("category") in CATEGORY_MAP else classify_expense(
                r["merchant"], r.get("item_desc", ""), r.get("source", ""), rules
            )
        elif r["direction"] == "refund":
            cat_id = "other"
        elif r["direction"] == "income":
            cat_id = "transfer" if r.get("source") == "transfer" else "other"
        else:
            cat_id = "other"

        cat_meta = CATEGORY_MAP.get(cat_id, CATEGORY_MAP["other"])
        row_copy = dict(r)
        row_copy["category"] = cat_id
        row_copy["category_label"] = cat_meta["label"]
        row_copy["category_icon"] = cat_meta["icon"]
        row_copy["category_color"] = cat_meta["color"]
        row_copy["amount"] = _cents_to_yuan(r["amount_cents"])
        row_copy["time_text"] = _fmt_dt(r["ts"])
        row_copy["date"] = _fmt_date(r["ts"])
        if ov.get("note"):
            row_copy["note"] = ov["note"]
        else:
            row_copy["note"] = ""
        final_rows.append(row_copy)

    final_rows.sort(key=lambda x: (-x["ts"], x["tx_id"]))

    with _LOCK:
        _CACHE[account] = (sig, time.monotonic(), final_rows)
    return final_rows


# ── 预算配置与用户自定义分类规则持久化 ──────────────────────────────

def get_budget_config(account: str) -> dict[str, Any]:
    cfg = dict(_DEFAULT_BUDGET)
    try:
        dbp = _ledger_db_path(account)
        if not dbp.is_file():
            return cfg
        with contextlib.closing(_open_ro_db(dbp)) as conn:
            for k, v in conn.execute("SELECT key, value FROM budget_config"):
                if k in cfg:
                    try:
                        cfg[k] = json.loads(v)
                    except ValueError:
                        pass
    except (sqlite3.Error, ValueError):
        pass
    cfg["daily_limit"] = max(0.0, round(float(cfg.get("daily_limit") or 0.0), 2))
    cfg["monthly_limit"] = max(0.0, round(float(cfg.get("monthly_limit") or 0.0), 2))
    cfg["warn_ratio"] = max(50, min(100, int(cfg.get("warn_ratio") or 80)))
    cfg["notify_enabled"] = bool(cfg.get("notify_enabled", True))
    cfg["include_transfers"] = bool(cfg.get("include_transfers", True))
    return cfg


def save_budget_config(account: str, patch: dict[str, Any]) -> dict[str, Any]:
    cur = get_budget_config(account)
    for k in _DEFAULT_BUDGET:
        if k in (patch or {}):
            cur[k] = patch[k]
    cur["daily_limit"] = max(0.0, round(float(cur.get("daily_limit") or 0.0), 2))
    cur["monthly_limit"] = max(0.0, round(float(cur.get("monthly_limit") or 0.0), 2))
    cur["warn_ratio"] = max(50, min(100, int(cur.get("warn_ratio") or 80)))
    cur["notify_enabled"] = bool(cur.get("notify_enabled", True))
    cur["include_transfers"] = bool(cur.get("include_transfers", True))

    dbp = _ledger_db_path(account)
    with _LOCK:
        with contextlib.closing(_open_rw_db(dbp)) as conn:
            _init_ledger_db(conn)
            for k, v in cur.items():
                conn.execute(
                    "INSERT OR REPLACE INTO budget_config (key, value) VALUES (?, ?)",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
            conn.commit()
    clear_cache(account)
    return cur


def set_transaction_category(
    account: str,
    tx_id: str,
    category: str,
    merchant: str = "",
    apply_to_merchant: bool = True,
    note: str = "",
) -> dict[str, Any]:
    """修改单笔消费分类；勾选 apply_to_merchant 时永久记住该商户的默认分类规则。"""
    if category not in CATEGORY_MAP:
        raise ValueError(f"不支持的消费分类: {category}")
    tid = (tx_id or "").strip()
    if not tid:
        raise ValueError("缺少交易 ID")

    now = int(time.time())
    dbp = _ledger_db_path(account)
    with _LOCK:
        with contextlib.closing(_open_rw_db(dbp)) as conn:
            _init_ledger_db(conn)
            conn.execute(
                "INSERT INTO tx_overrides (tx_id, category, note, excluded, updated_at) "
                "VALUES (?, ?, ?, 0, ?) "
                "ON CONFLICT(tx_id) DO UPDATE SET category=excluded.category, "
                "note=CASE WHEN excluded.note != '' THEN excluded.note ELSE tx_overrides.note END, "
                "updated_at=excluded.updated_at",
                (tid, category, (note or "").strip()[:120], now),
            )
            m_clean = (merchant or "").strip()
            if apply_to_merchant and m_clean and not m_clean.startswith(("转账给 ", "收到 ")):
                conn.execute(
                    "INSERT OR REPLACE INTO merchant_rules (merchant, category, updated_at) VALUES (?, ?, ?)",
                    (m_clean, category, now),
                )
            conn.commit()
    clear_cache(account)
    return {"ok": True, "tx_id": tid, "category": category, "remembered_merchant": bool(apply_to_merchant and merchant)}


# ── 多维消费看板与账单查询 ───────────────────────────────────────────

def _range_bounds(
    range_mode: str,
    start_date: str = "",
    end_date: str = "",
    now_dt: _dt.datetime | None = None,
) -> tuple[int, int, str]:
    now = now_dt or _dt.datetime.now()
    today_start = _dt.datetime(now.year, now.month, now.day)
    mode = (range_mode or "month").strip().lower()

    if mode == "today":
        t0 = int(today_start.timestamp())
        t1 = int((today_start + _dt.timedelta(days=1)).timestamp())
        return t0, t1, f"今日（{today_start.strftime('%Y-%m-%d')}）"
    if mode == "week":
        monday = today_start - _dt.timedelta(days=today_start.weekday())
        t0 = int(monday.timestamp())
        t1 = int((today_start + _dt.timedelta(days=1)).timestamp())
        return t0, t1, f"本周（{monday.strftime('%m-%d')} 起）"
    if mode == "month":
        m0 = _dt.datetime(now.year, now.month, 1)
        next_m = _dt.datetime(now.year + (1 if now.month == 12 else 0), 1 if now.month == 12 else now.month + 1, 1)
        return int(m0.timestamp()), int(next_m.timestamp()), f"{now.year} 年 {now.month} 月"
    if mode == "last_month":
        if now.month == 1:
            lm_y, lm_m = now.year - 1, 12
        else:
            lm_y, lm_m = now.year, now.month - 1
        m0 = _dt.datetime(lm_y, lm_m, 1)
        m1 = _dt.datetime(now.year, now.month, 1)
        return int(m0.timestamp()), int(m1.timestamp()), f"{lm_y} 年 {lm_m} 月"
    if mode == "year":
        y0 = _dt.datetime(now.year, 1, 1)
        y1 = _dt.datetime(now.year + 1, 1, 1)
        return int(y0.timestamp()), int(y1.timestamp()), f"{now.year} 全年"
    if mode == "all":
        return 0, 2**31 - 1, "全部历史记录"
    if mode == "custom" and start_date and end_date:
        try:
            d0 = _dt.date.fromisoformat(start_date[:10])
            d1 = _dt.date.fromisoformat(end_date[:10])
            if d1 < d0:
                d0, d1 = d1, d0
            t0 = int(_dt.datetime(d0.year, d0.month, d0.day).timestamp())
            t1 = int(_dt.datetime(d1.year, d1.month, d1.day).timestamp()) + 86400
            return t0, t1, f"{d0.isoformat()} ~ {d1.isoformat()}"
        except ValueError:
            pass
    # 兼容直接传年份字符串，如 "2025" / "2026"
    if mode.isdigit() and len(mode) == 4:
        yr = int(mode)
        return (
            int(_dt.datetime(yr, 1, 1).timestamp()),
            int(_dt.datetime(yr + 1, 1, 1).timestamp()),
            f"{yr} 全年",
        )
    # 兼容传月份字符串，如 "2026-11"
    if re.fullmatch(r"\d{4}-\d{2}", mode):
        yr, mo = int(mode[:4]), int(mode[5:7])
        if 1 <= mo <= 12:
            m0 = _dt.datetime(yr, mo, 1)
            m1 = _dt.datetime(yr + (1 if mo == 12 else 0), 1 if mo == 12 else mo + 1, 1)
            return int(m0.timestamp()), int(m1.timestamp()), f"{yr} 年 {mo} 月"
    m0 = _dt.datetime(now.year, now.month, 1)
    next_m = _dt.datetime(now.year + (1 if now.month == 12 else 0), 1 if now.month == 12 else now.month + 1, 1)
    return int(m0.timestamp()), int(next_m.timestamp()), f"{now.year} 年 {now.month} 月"


def _calc_expense_cents(rows: list[dict[str, Any]], include_transfers: bool) -> dict[str, int]:
    """计算指定交易集的总支出、商户退款冲减、净支出、总收入、提现额与笔数。"""
    exp_cents = exp_cnt = 0
    refund_merchant_cents = refund_all_cents = refund_cnt = 0
    inc_cents = inc_cnt = 0
    wd_cents = wd_cnt = 0
    for r in rows:
        d = r["direction"]
        c = r["amount_cents"]
        if d == "expense":
            if not include_transfers and r.get("source") == "transfer":
                continue
            exp_cents += c
            exp_cnt += 1
        elif d == "refund":
            refund_all_cents += c
            refund_cnt += 1
            if r.get("refund_scope") == "merchant":
                refund_merchant_cents += c
        elif d == "income":
            if not include_transfers and r.get("source") == "transfer":
                continue
            inc_cents += c
            inc_cnt += 1
        elif d == "transfer_self":
            wd_cents += c
            wd_cnt += 1
    net_exp = max(0, exp_cents - refund_merchant_cents)
    return {
        "expense_cents": exp_cents,
        "expense_count": exp_cnt,
        "net_expense_cents": net_exp,
        "refund_cents": refund_merchant_cents,
        "refund_all_cents": refund_all_cents,
        "refund_count": refund_cnt,
        "income_cents": inc_cents,
        "income_count": inc_cnt,
        "withdraw_cents": wd_cents,
        "withdraw_count": wd_cnt,
    }


def get_overview(
    account: str,
    range_mode: str = "month",
    start_date: str = "",
    end_date: str = "",
    category: str = "",
    direction: str = "",
    q: str = "",
    include_transfers: bool | None = None,
    limit: int = 200,
    force: bool = False,
    acc_dir: Path | None = None,
    now_dt: _dt.datetime | None = None,
) -> dict[str, Any]:
    """返回完整消费监控看板数据（今日/本月/今年实时指标 + 选定区间分析 + 筛选明细）。"""
    all_rows = _load_all_transactions(account, acc_dir=acc_dir, force=force)
    budget = get_budget_config(account)
    inc_tr = budget["include_transfers"] if include_transfers is None else bool(include_transfers)

    now = now_dt or _dt.datetime.now()
    today_0 = int(_dt.datetime(now.year, now.month, now.day).timestamp())
    today_1 = today_0 + 86400
    mon_0 = int(_dt.datetime(now.year, now.month, 1).timestamp())
    mon_1 = int(_dt.datetime(now.year + (1 if now.month == 12 else 0), 1 if now.month == 12 else now.month + 1, 1).timestamp())
    yr_0 = int(_dt.datetime(now.year, 1, 1).timestamp())
    yr_1 = int(_dt.datetime(now.year + 1, 1, 1).timestamp())

    # 1. 顶部固定 3 大实时KPI：今日、本月、今年
    today_sum = _calc_expense_cents([r for r in all_rows if today_0 <= r["ts"] < today_1], inc_tr)
    month_sum = _calc_expense_cents([r for r in all_rows if mon_0 <= r["ts"] < mon_1], inc_tr)
    year_sum = _calc_expense_cents([r for r in all_rows if yr_0 <= r["ts"] < yr_1], inc_tr)

    # 可选年份列表（供顶部快捷切年）
    years_seen = sorted({int(r["date"][:4]) for r in all_rows if r.get("date") and len(r["date"]) >= 4}, reverse=True)
    if now.year not in years_seen:
        years_seen.insert(0, now.year)

    # 2. 选定区间内全部流水
    t0, t1, range_label = _range_bounds(range_mode, start_date, end_date, now_dt=now)
    in_range = [r for r in all_rows if t0 <= r["ts"] < t1]
    range_sum = _calc_expense_cents(in_range, inc_tr)

    # 3. 区间内支出维度深度分析（用途环形图、趋势柱图、Top 商户、支付方式、最大单笔）
    exp_rows = [
        r for r in in_range
        if r["direction"] == "expense" and (inc_tr or r.get("source") != "transfer")
    ]
    cat_cents: Counter = Counter()
    cat_cnt: Counter = Counter()
    merchant_cents: Counter = Counter()
    merchant_cnt: Counter = Counter()
    merchant_cat: dict[str, str] = {}
    method_cents: Counter = Counter()
    method_cnt: Counter = Counter()
    by_day_cents: Counter = Counter()
    by_month_cents: Counter = Counter()
    by_hour_cents = [0] * 24
    max_single: dict[str, Any] | None = None

    for r in exp_rows:
        c = r["amount_cents"]
        cid = r["category"]
        cat_cents[cid] += c
        cat_cnt[cid] += 1
        m = r["merchant"]
        merchant_cents[m] += c
        merchant_cnt[m] += 1
        merchant_cat.setdefault(m, cid)
        pm = r["pay_method"] or "微信支付"
        method_cents[pm] += c
        method_cnt[pm] += 1
        d_str = r["date"]
        by_day_cents[d_str] += c
        by_month_cents[d_str[:7]] += c
        hr = time.localtime(r["ts"]).tm_hour
        by_hour_cents[hr] += c
        if max_single is None or c > max_single["amount_cents"]:
            max_single = r

    total_exp_c = sum(cat_cents.values()) or 1
    by_category = []
    for cid, cents in cat_cents.most_common():
        meta = CATEGORY_MAP.get(cid, CATEGORY_MAP["other"])
        by_category.append({
            "id": cid,
            "label": meta["label"],
            "icon": meta["icon"],
            "color": meta["color"],
            "amount": _cents_to_yuan(cents),
            "cents": cents,
            "count": cat_cnt[cid],
            "share": round(cents / total_exp_c * 100, 1),
        })

    top_merchants = []
    for m, cents in merchant_cents.most_common(12):
        cid = merchant_cat.get(m, "other")
        meta = CATEGORY_MAP.get(cid, CATEGORY_MAP["other"])
        top_merchants.append({
            "merchant": m,
            "amount": _cents_to_yuan(cents),
            "count": merchant_cnt[m],
            "avg": _cents_to_yuan(cents // max(1, merchant_cnt[m])),
            "category": cid,
            "category_label": meta["label"],
            "category_icon": meta["icon"],
            "share": round(cents / total_exp_c * 100, 1),
        })

    by_method = [
        {
            "method": pm,
            "amount": _cents_to_yuan(cents),
            "count": method_cnt[pm],
            "share": round(cents / total_exp_c * 100, 1),
        }
        for pm, cents in method_cents.most_common(8)
    ]

    # 趋势序列：按区间跨度自动选「按小时 / 按日 / 按月」
    span_days = max(1, (min(t1, int(time.time()) + 86400) - t0) // 86400) if t0 > 0 else 400
    trend_unit = "day"
    trend: list[dict[str, Any]] = []
    if range_mode == "today":
        trend_unit = "hour"
        trend = [{"label": f"{h:02d}时", "key": f"{h:02d}", "amount": _cents_to_yuan(by_hour_cents[h])} for h in range(24)]
    elif range_mode in ("year", "all") or range_mode.isdigit() or span_days > 65:
        trend_unit = "month"
        if range_mode == "year" or range_mode.isdigit():
            yr = int(range_mode) if range_mode.isdigit() else now.year
            trend = [
                {"label": f"{mo}月", "key": f"{yr:04d}-{mo:02d}", "amount": _cents_to_yuan(by_month_cents.get(f"{yr:04d}-{mo:02d}", 0))}
                for mo in range(1, 13)
            ]
        else:
            for mk in sorted(by_month_cents.keys()):
                trend.append({"label": mk[2:], "key": mk, "amount": _cents_to_yuan(by_month_cents[mk])})
    else:
        trend_unit = "day"
        cur_d = _dt.date.fromtimestamp(t0)
        end_d = _dt.date.fromtimestamp(max(t0, t1 - 1))
        if range_mode == "month" and cur_d.year == now.year and cur_d.month == now.month:
            # 当月展示到今天或月末（完整日历便于看全月节奏）
            last_dom = calendar.monthrange(cur_d.year, cur_d.month)[1]
            end_d = _dt.date(cur_d.year, cur_d.month, last_dom)
        while cur_d <= end_d:
            ds = cur_d.isoformat()
            trend.append({"label": ds[5:], "key": ds, "amount": _cents_to_yuan(by_day_cents.get(ds, 0))})
            cur_d += _dt.timedelta(days=1)

    # 一句话消费洞察（清晰回答「都干什么了，主要用途是啥」）
    insight_parts: list[str] = []
    if exp_rows:
        top_c = by_category[0]
        insight_parts.append(
            f"{range_label}共消费 {len(exp_rows)} 笔，合计 ¥{_cents_to_yuan(range_sum['expense_cents']):,.2f}"
            + (f"（含商户退款 ¥{_cents_to_yuan(range_sum['refund_cents']):,.2f}，净支出 ¥{_cents_to_yuan(range_sum['net_expense_cents']):,.2f}）" if range_sum["refund_cents"] > 0 else "")
        )
        insight_parts.append(f"头号用途是 {top_c['icon']} {top_c['label']}（占比 {top_c['share']}%，¥{top_c['amount']:,.2f}）")
        if top_merchants:
            tm = top_merchants[0]
            insight_parts.append(f"花钱最多的去处是「{tm['merchant']}」（{tm['count']} 笔，¥{tm['amount']:,.2f}）")
    else:
        insight_parts.append(f"{range_label}暂无消费支出记录。")

    # 4. 列表筛选（按方向 / 分类 / 关键词）
    q_low = (q or "").strip().lower()
    cat_f = (category or "").strip().lower()
    dir_f = (direction or "").strip().lower()
    filtered: list[dict[str, Any]] = []
    for r in in_range:
        if not inc_tr and r.get("source") == "transfer":
            continue
        if dir_f and dir_f != "all" and r["direction"] != dir_f:
            continue
        if cat_f and cat_f != "all" and r["category"] != cat_f:
            continue
        if q_low:
            hay = f"{r['merchant']} {r['item_desc']} {r['pay_method']} {r['trade_type']} {r['category_label']} {r.get('note', '')}".lower()
            if q_low not in hay:
                continue
        filtered.append(r)

    # 预算状态计算
    daily_lim = budget["daily_limit"]
    monthly_lim = budget["monthly_limit"]
    today_yuan = _cents_to_yuan(today_sum["net_expense_cents"])
    month_yuan = _cents_to_yuan(month_sum["net_expense_cents"])
    budget_status = {
        **budget,
        "today_spent": today_yuan,
        "today_pct": round(today_yuan / daily_lim * 100, 1) if daily_lim > 0 else 0.0,
        "today_over": bool(daily_lim > 0 and today_yuan >= daily_lim),
        "today_warn": bool(daily_lim > 0 and today_yuan >= daily_lim * budget["warn_ratio"] / 100.0),
        "month_spent": month_yuan,
        "month_pct": round(month_yuan / monthly_lim * 100, 1) if monthly_lim > 0 else 0.0,
        "month_over": bool(monthly_lim > 0 and month_yuan >= monthly_lim),
        "month_warn": bool(monthly_lim > 0 and month_yuan >= monthly_lim * budget["warn_ratio"] / 100.0),
    }

    # 数据覆盖最早/最晚日期与来源统计
    src_counts = Counter(r.get("source") for r in all_rows)
    earliest_date = all_rows[-1]["date"] if all_rows else ""
    latest_date = all_rows[0]["date"] if all_rows else ""

    return {
        "ok": True,
        "account": account,
        "range_mode": range_mode,
        "range_label": range_label,
        "include_transfers": inc_tr,
        "years": years_seen,
        "categories": CATEGORIES,
        "kpis": {
            "today": {
                "expense": _cents_to_yuan(today_sum["expense_cents"]),
                "net_expense": today_yuan,
                "count": today_sum["expense_count"],
                "income": _cents_to_yuan(today_sum["income_cents"]),
                "refund": _cents_to_yuan(today_sum["refund_cents"]),
            },
            "month": {
                "expense": _cents_to_yuan(month_sum["expense_cents"]),
                "net_expense": month_yuan,
                "count": month_sum["expense_count"],
                "income": _cents_to_yuan(month_sum["income_cents"]),
                "refund": _cents_to_yuan(month_sum["refund_cents"]),
                "avg_per_day": round(month_yuan / max(1, now.day), 2),
            },
            "year": {
                "year": now.year,
                "expense": _cents_to_yuan(year_sum["expense_cents"]),
                "net_expense": _cents_to_yuan(year_sum["net_expense_cents"]),
                "count": year_sum["expense_count"],
                "income": _cents_to_yuan(year_sum["income_cents"]),
                "refund": _cents_to_yuan(year_sum["refund_cents"]),
                "withdraw": _cents_to_yuan(year_sum["withdraw_cents"]),
            },
            "selected": {
                "expense": _cents_to_yuan(range_sum["expense_cents"]),
                "net_expense": _cents_to_yuan(range_sum["net_expense_cents"]),
                "count": range_sum["expense_count"],
                "income": _cents_to_yuan(range_sum["income_cents"]),
                "income_count": range_sum["income_count"],
                "refund": _cents_to_yuan(range_sum["refund_cents"]),
                "refund_count": range_sum["refund_count"],
                "withdraw": _cents_to_yuan(range_sum["withdraw_cents"]),
                "withdraw_count": range_sum["withdraw_count"],
                "avg_per_tx": _cents_to_yuan(range_sum["expense_cents"] // max(1, range_sum["expense_count"])) if range_sum["expense_count"] else 0.0,
            },
        },
        "budget": budget_status,
        "insight": "；".join(insight_parts) + "。",
        "by_category": by_category,
        "top_merchants": top_merchants,
        "by_method": by_method,
        "max_single": {
            "merchant": max_single["merchant"],
            "amount": max_single["amount"],
            "date": max_single["time_text"],
            "category_label": max_single["category_label"],
            "category_icon": max_single["category_icon"],
            "item_desc": max_single["item_desc"],
        } if max_single else None,
        "trend_unit": trend_unit,
        "trend": trend,
        "total_matched": len(filtered),
        "items": filtered[: max(1, min(int(limit or 200), 1000))],
        "meta": {
            "total_all": len(all_rows),
            "earliest_date": earliest_date,
            "latest_date": latest_date,
            "sources": dict(src_counts),
        },
    }


def get_annual_pay_summary(account: str, year: int, acc_dir: Path | None = None) -> dict[str, Any]:
    """为年度报告提供精炼的年度消费账单摘要（兼容无支付数据的账号）。"""
    all_rows = _load_all_transactions(account, acc_dir=acc_dir, force=False)
    y0 = int(_dt.datetime(int(year), 1, 1).timestamp())
    y1 = int(_dt.datetime(int(year) + 1, 1, 1).timestamp())
    in_y = [r for r in all_rows if y0 <= r["ts"] < y1]
    if not in_y:
        return {"available": False, "year": int(year)}

    budget = get_budget_config(account)
    inc_tr = budget["include_transfers"]
    s = _calc_expense_cents(in_y, inc_tr)
    exp_rows = [r for r in in_y if r["direction"] == "expense" and (inc_tr or r.get("source") != "transfer")]
    if not exp_rows and s["income_count"] == 0:
        return {"available": False, "year": int(year)}

    cat_cents: Counter = Counter()
    merch_cents: Counter = Counter()
    merch_cnt: Counter = Counter()
    mon_cents = [0] * 12
    max_tx: dict[str, Any] | None = None

    for r in exp_rows:
        c = r["amount_cents"]
        cat_cents[r["category"]] += c
        merch_cents[r["merchant"]] += c
        merch_cnt[r["merchant"]] += 1
        mo = int(r["date"][5:7]) - 1
        if 0 <= mo < 12:
            mon_cents[mo] += c
        if max_tx is None or c > max_tx["amount_cents"]:
            max_tx = r

    tot_exp = sum(cat_cents.values()) or 1
    top_cats = []
    for cid, cents in cat_cents.most_common(4):
        meta = CATEGORY_MAP.get(cid, CATEGORY_MAP["other"])
        top_cats.append({
            "id": cid,
            "label": meta["label"],
            "icon": meta["icon"],
            "color": meta["color"],
            "amount": _cents_to_yuan(cents),
            "share": round(cents / tot_exp * 100, 1),
        })

    top_merchant = None
    if merch_cents:
        tm, tc = merch_cents.most_common(1)[0]
        top_merchant = {"merchant": tm, "amount": _cents_to_yuan(tc), "count": merch_cnt[tm]}

    peak_month = None
    if any(mon_cents):
        pm_i = max(range(12), key=lambda i: mon_cents[i])
        peak_month = {"month": pm_i + 1, "amount": _cents_to_yuan(mon_cents[pm_i])}

    return {
        "available": True,
        "year": int(year),
        "expense": _cents_to_yuan(s["expense_cents"]),
        "net_expense": _cents_to_yuan(s["net_expense_cents"]),
        "expense_count": s["expense_count"],
        "income": _cents_to_yuan(s["income_cents"]),
        "refund": _cents_to_yuan(s["refund_cents"]),
        "top_categories": top_cats,
        "top_merchant": top_merchant,
        "peak_month": peak_month,
        "max_single": {
            "merchant": max_tx["merchant"],
            "amount": max_tx["amount"],
            "date": max_tx["date"][5:],
        } if max_tx else None,
    }


# ── 微信官方导出账单（CSV / XLSX）纯标准库解析与导入 ─────────────────

def _parse_xlsx_rows(data: bytes) -> list[list[str]]:
    """纯标准库解析 .xlsx 第一个工作表的全部单元格行（零三方依赖）。"""
    rows_out: list[list[str]] = []
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root_ss = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root_ss.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                    shared.append("".join(parts))

        sheet_name = next((n for n in sorted(zf.namelist()) if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)), None)
        if not sheet_name:
            return rows_out

        root_sh = ET.fromstring(zf.read(sheet_name))
        for r_el in root_sh.iter():
            if not (r_el.tag.endswith("}row") or r_el.tag == "row"):
                continue
            row_vals: list[str] = []
            for c_el in r_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                ref = c_el.attrib.get("r", "")
                m_col = re.match(r"([A-Z]+)", ref)
                if m_col:
                    col_idx = 0
                    for ch in m_col.group(1):
                        col_idx = col_idx * 26 + (ord(ch) - 64)
                    col_idx -= 1
                    while len(row_vals) < col_idx:
                        row_vals.append("")
                ctype = c_el.attrib.get("t", "")
                val = ""
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    raw_v = (v_el.text or "").strip() if v_el is not None else ""
                    if ctype == "s" and raw_v.isdigit():
                        idx_s = int(raw_v)
                        val = shared[idx_s] if 0 <= idx_s < len(shared) else ""
                    else:
                        val = raw_v
                row_vals.append(val)
            if any(x.strip() for x in row_vals):
                rows_out.append(row_vals)
    return rows_out


def _parse_csv_rows(data: bytes) -> list[list[str]]:
    text = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = data.decode("utf-8", errors="ignore")
    return list(csv.reader(io.StringIO(text)))


def _parse_bill_ts(raw: str) -> int:
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return 0
    # 兼容 Excel 序列日期浮点数（如 46000.5）
    if re.fullmatch(r"\d{5}(?:\.\d+)?", s):
        try:
            days = float(s)
            dt = _dt.datetime(1899, 12, 30) + _dt.timedelta(days=days)
            return int(dt.timestamp())
        except Exception:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d"):
        try:
            return int(_dt.datetime.strptime(s[:19], fmt).timestamp())
        except ValueError:
            continue
    return 0


def import_official_bill(account: str, filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """导入微信手机端导出的官方账单 CSV 或 XLSX，按交易单号自动去重持久化。"""
    if not raw_bytes:
        raise ValueError("上传文件为空")
    fname = (filename or "").lower()
    if fname.endswith(".xlsx") or raw_bytes[:2] == b"PK":
        rows = _parse_xlsx_rows(raw_bytes)
    else:
        rows = _parse_csv_rows(raw_bytes)

    # 定位表头行（「交易时间」「交易类型」「交易对方」「收/支」「金额(元)」）
    hdr_idx = -1
    col_map: dict[str, int] = {}
    for i, r in enumerate(rows[:40]):
        cells = [c.strip().lstrip("\ufeff") for c in r]
        if "交易时间" in cells and ("金额(元)" in cells or "金额" in cells):
            hdr_idx = i
            for ci, name in enumerate(cells):
                col_map[name] = ci
            break
    if hdr_idx < 0:
        raise ValueError("未识别到微信官方账单表头（需包含「交易时间」「金额(元)」列）")

    def _cell(r: list[str], *keys: str) -> str:
        for k in keys:
            ci = col_map.get(k)
            if ci is not None and ci < len(r):
                return r[ci].strip().strip("\t")
        return ""

    parsed: list[tuple] = []
    skipped = 0
    now = int(time.time())
    for r in rows[hdr_idx + 1:]:
        if not r or not any(x.strip() for x in r):
            continue
        ts = _parse_bill_ts(_cell(r, "交易时间"))
        if ts <= 1_000_000_000:
            skipped += 1
            continue
        amt_c = _parse_cents(_cell(r, "金额(元)", "金额"))
        if amt_c <= 0:
            skipped += 1
            continue

        io_dir = _cell(r, "收/支")
        t_type = _cell(r, "交易类型")
        peer = _cell(r, "交易对方") or t_type or "微信账单"
        goods = _cell(r, "商品")
        if goods == "/":
            goods = ""
        method = _clean_pay_method(_cell(r, "支付方式"))
        status_s = _cell(r, "当前状态")
        tx_no = _cell(r, "交易单号").strip().strip("\t")
        remark = _cell(r, "备注")
        if remark == "/":
            remark = ""

        # 过滤未支付/已全额退还等无效状态
        if any(k in status_s for k in ("已全额退款", "已退还", "已退款", "对方已退还", "已过期", "交易关闭", "支付失败")):
            skipped += 1
            continue

        if "退款" in t_type or "退还" in t_type:
            direction = "refund"
        elif io_dir == "支出":
            direction = "expense"
        elif io_dir == "收入":
            direction = "income"
        elif "提现" in t_type or "零钱通" in t_type or "充值" in t_type:
            direction = "transfer_self"
        else:
            skipped += 1
            continue

        src = "redpacket" if "红包" in t_type else ("transfer" if "转账" in t_type else "official_bill")
        desc = " · ".join(p for p in (goods, remark) if p)[:120]
        uid = f"imp_{tx_no}" if tx_no else f"imp_{ts}_{amt_c}_{hashlib.md5(f'{peer}:{goods}'.encode('utf-8')).hexdigest()[:8]}"
        parsed.append((uid, ts, direction, amt_c, peer[:80], desc, method[:40], t_type[:40], "done", src, now))

    if not parsed:
        raise ValueError("账单文件中没有可导入的有效交易记录")

    dbp = _ledger_db_path(account)
    inserted = 0
    with _LOCK:
        with contextlib.closing(_open_rw_db(dbp)) as conn:
            _init_ledger_db(conn)
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO imported_tx "
                "(tx_id, ts, direction, amount_cents, merchant, item_desc, pay_method, trade_type, status, source, imported_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                parsed,
            )
            conn.commit()
            inserted = conn.total_changes - before

    clear_cache(account)
    return {
        "ok": True,
        "total_parsed": len(parsed),
        "inserted": inserted,
        "duplicates": len(parsed) - inserted,
        "skipped": skipped,
    }


# ── 账单导出（CSV / JSON） ────────────────────────────────────────────

def export_ledger_bytes(
    account: str,
    range_mode: str = "month",
    start_date: str = "",
    end_date: str = "",
    category: str = "",
    direction: str = "",
    q: str = "",
    fmt: str = "csv",
) -> tuple[bytes, str, str]:
    ov = get_overview(
        account,
        range_mode=range_mode,
        start_date=start_date,
        end_date=end_date,
        category=category,
        direction=direction,
        q=q,
        limit=10000,
    )
    items = ov.get("items") or []
    tag = re.sub(r"[^0-9A-Za-z_-]+", "_", range_mode or "month")
    dir_cn = {"expense": "支出", "income": "收入", "refund": "退款", "transfer_self": "内部流转"}
    src_cn = {"wechat_pay": "微信支付凭证", "transfer": "微信转账", "official_bill": "官方账单导入", "redpacket": "微信红包(导入)"}

    if fmt == "json":
        payload = {
            "account": account,
            "range": ov["range_label"],
            "summary": ov["kpis"]["selected"],
            "by_category": ov["by_category"],
            "items": items,
        }
        return (
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            "application/json; charset=utf-8",
            f"wechat_pay_{tag}.json",
        )

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["交易时间", "收支方向", "金额(元)", "用途分类", "商户/对方", "商品/备注", "支付方式", "交易类型", "来源", "交易单号"])
    for it in items:
        w.writerow([
            it.get("time_text", ""),
            dir_cn.get(it.get("direction", ""), it.get("direction", "")),
            f"{float(it.get('amount') or 0):.2f}",
            it.get("category_label", ""),
            it.get("merchant", ""),
            it.get("note") or it.get("item_desc", ""),
            it.get("pay_method", ""),
            it.get("trade_type", ""),
            src_cn.get(it.get("source", ""), it.get("source", "")),
            it.get("tx_no", ""),
        ])
    return (
        ("\ufeff" + buf.getvalue()).encode("utf-8"),
        "text/csv; charset=utf-8",
        f"wechat_pay_{tag}.csv",
    )


# ── 实时监控（live_sync 联动）与预算超支桌面提醒 ──────────────────────

def _send_budget_notify(title: str, body: str) -> None:
    """跨平台异步发送原生桌面预算预警通知（优先复用 live_alerts，绝不阻塞 live_sync）。"""
    try:
        from siwx import live_alerts
        live_alerts.send_system_notification(
            title=title,
            subtitle="微信消费预算提醒",
            body=body,
            sound=True,
        )
        return
    except Exception:
        pass

    def _fallback_send() -> None:
        sys_name = platform.system()
        try:
            if sys_name == "Darwin":
                safe_t = title.replace("\\", "\\\\").replace('"', '\\"')
                safe_b = body.replace("\\", "\\\\").replace('"', '\\"')
                subprocess.run(
                    ["osascript", "-e", f'display notification "{safe_b}" with title "{safe_t}" sound name "Glass"'],
                    capture_output=True, text=True, timeout=5,
                )
            elif sys_name == "Windows":
                safe_t = title.replace("'", "''")
                safe_b = body.replace("'", "''")
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms;"
                    "$n=New-Object System.Windows.Forms.NotifyIcon;"
                    "$n.Icon=[System.Drawing.SystemIcons]::Information;"
                    "$n.Visible=$true;"
                    f"$n.ShowBalloonTip(5000,'{safe_t}','{safe_b}',[System.Windows.Forms.ToolTipIcon]::Warning);"
                    "Start-Sleep -Milliseconds 4500;$n.Dispose()"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
        except Exception:
            pass

    threading.Thread(target=_fallback_send, name="siwx-pay-budget-notify", daemon=True).start()


def check_budget_alerts(account: str) -> list[dict[str, Any]]:
    """检查今日与本月花费是否触发预算预警/超支（同日同档去重，只提醒一次）。"""
    cfg = get_budget_config(account)
    if not cfg.get("notify_enabled"):
        return []
    if cfg["daily_limit"] <= 0 and cfg["monthly_limit"] <= 0:
        return []

    ov = get_overview(account, range_mode="month", force=False)
    b = ov["budget"]
    now = _dt.datetime.now()
    day_tag = now.strftime("%Y-%m-%d")
    mon_tag = now.strftime("%Y-%m")

    candidates: list[tuple[str, str, str]] = []
    if cfg["daily_limit"] > 0:
        if b["today_over"]:
            candidates.append((
                f"daily_over:{day_tag}",
                "今日微信消费已超预算",
                f"今日净支出 ¥{b['today_spent']:,.2f}，已达到日预算 ¥{cfg['daily_limit']:,.2f}（{b['today_pct']}%）",
            ))
        elif b["today_warn"]:
            candidates.append((
                f"daily_warn:{day_tag}",
                "今日微信消费接近预算",
                f"今日净支出 ¥{b['today_spent']:,.2f}，已达日预算的 {b['today_pct']}%（限额 ¥{cfg['daily_limit']:,.2f}）",
            ))

    if cfg["monthly_limit"] > 0:
        if b["month_over"]:
            candidates.append((
                f"month_over:{mon_tag}",
                "本月微信消费已超预算",
                f"本月净支出 ¥{b['month_spent']:,.2f}，已达到月预算 ¥{cfg['monthly_limit']:,.2f}（{b['month_pct']}%）",
            ))
        elif b["month_warn"]:
            candidates.append((
                f"month_warn:{mon_tag}",
                "本月微信消费接近预算",
                f"本月净支出 ¥{b['month_spent']:,.2f}，已达月预算的 {b['month_pct']}%（限额 ¥{cfg['monthly_limit']:,.2f}）",
            ))

    if not candidates:
        return []

    fired: list[dict[str, Any]] = []
    dbp = _ledger_db_path(account)
    now_ts = int(time.time())
    with _LOCK:
        with contextlib.closing(_open_rw_db(dbp)) as conn:
            _init_ledger_db(conn)
            for akey, title, body in candidates:
                exists = conn.execute(
                    "SELECT 1 FROM budget_alerts_sent WHERE alert_key = ? LIMIT 1", (akey,)
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    "INSERT INTO budget_alerts_sent (alert_key, sent_at, detail) VALUES (?, ?, ?)",
                    (akey, now_ts, body),
                )
                fired.append({"key": akey, "title": title, "body": body})
            if fired:
                conn.commit()

    for item in fired:
        _slog.info("pay", f"[budget-alert] {item['title']}: {item['body']}")
        _send_budget_notify(item["title"], item["body"])
    return fired


def on_sync_updated(account: str, changed_rels: list[str], is_initial: bool = False) -> None:
    """供 live_sync 在增量解密后调用：支付相关库更新时刷新缓存并触发预算超支检查。"""
    if not changed_rels:
        return
    norms = [str(r).replace("\\", "/").lower() for r in changed_rels]
    touched = any(
        ("biz_message" in n) or ("message_" in n and "fts" not in n and "media" not in n) or ("general.db" in n)
        for n in norms
    )
    if not touched:
        return
    clear_cache(account)
    if is_initial:
        return
    try:
        check_budget_alerts(account)
    except Exception as e:
        _slog.detailed("pay", f"支付预算监控检查异常: {e}")
