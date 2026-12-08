"""AI 群聊日报核心引擎：群消息分片统计、结构化提炼、归档存储与定时自动生成。

设计原则：
1. 纯本地只读：严格只读取已解密的微信消息库，绝不操控微信发送消息；
2. 零虚构统计：总消息数、消息类型分布、活跃成员榜、24 小时曲线、分享链接与原话
   均由本地 SQLite 精确计算，再与 AI 提炼的语义结构融合，确保 6 套版式共用同一份
   真实数据源，秒级切换无需重跑模型；
3. 真实 4 阶段流水线：读取并筛选 -> 整理日报输入 -> 调用模型生成 -> 渲染并归档；
4. 跨平台兼容：所有时间格式化避开 strftime 汉字，不引入 GBK 脆弱符号，支持 Python 3.10+。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from siwx import ai_providers, ai_runner, logger as log, paths as _paths, validate, voice_stt
from siwx.api_chat import (
    SENDER_PREFIX_RE,
    TYPE_NAMES,
    _acc_dir_or_none,
    _contact_names,
    _decode_content,
    _fmt,
    _sender_map,
    enrich_message_row,
    make_record_resolver,
    message_kind,
    parse_quote_or_link,
    self_ids_for,
    shards_for,
)

# ── 常量定义 ──────────────────────────────────────────────────────────

MSG_TYPE_ORDER = ("text", "image", "sticker", "video", "voice", "share", "system")

MSG_TYPE_META = {
    "text": {"label": "文本", "desc": "使用文本内容、发送者和时间。"},
    "image": {"label": "图片", "desc": "统计图片数量并标记讨论配图上下文。"},
    "sticker": {"label": "表情包", "desc": "不理解表情内容，仅按类型参与统计。"},
    "video": {"label": "视频", "desc": "不理解视频画面，仅按类型参与统计。"},
    "voice": {"label": "语音", "desc": "自动复用本地离线语音转写文本提供给模型。"},
    "share": {"label": "分享/引用", "desc": "使用解析到的链接标题、摘要、引用文本与合并转发。"},
    "system": {"label": "系统消息", "desc": "使用入群、拍一拍、群公告变更等系统信息。"},
}

SECTION_ORDER = ("topics", "highlights", "qa", "resources", "quotes", "members")

SECTION_META = {
    "topics": {"label": "今日话题", "desc": "提炼群内核心讨论脉络与结论"},
    "highlights": {"label": "重要消息", "desc": "抓取通知、决策与高价值动态"},
    "qa": {"label": "问题与解答", "desc": "汇总群友提问与高质量回复"},
    "resources": {"label": "实用资源", "desc": "沉淀分享的文章、工具与链接"},
    "quotes": {"label": "精彩对话", "desc": "收录有价值的金句与精彩交锋"},
    "members": {"label": "活跃成员", "desc": "展示高频发言与关键贡献者"},
}

TEMPLATES = [
    {
        "id": "editorial",
        "group": "default",
        "tag": "推荐版式",
        "name": "极简刊物",
        "desc": "克制留白的中文刊物排版，零花哨装饰，适合发群与归档",
        "width": 640,
    },
    {
        "id": "wechat-card",
        "group": "mobile",
        "tag": "手机长图 · 400 PX",
        "name": "微信精选",
        "desc": "融合群友头像、原声气泡与精炼摘要，发回微信群最自然",
        "width": 400,
    },
    {
        "id": "morning-paper",
        "group": "mobile",
        "tag": "手机长图 · 410 PX",
        "name": "晨报纸刊",
        "desc": "再生米纸底色与经典报头排版，突出头条话题与原话摘录",
        "width": 410,
    },
    {
        "id": "slate-brief",
        "group": "mobile",
        "tag": "手机深色 · 420 PX",
        "name": "静夜深色",
        "desc": "沉静炭灰暗色排版，护眼克制，告别刺眼荧光特效",
        "width": 420,
    },
    {
        "id": "desk-board",
        "group": "desktop",
        "tag": "宽屏阅读 · 1120 PX",
        "name": "宽屏总览",
        "desc": "电脑端主副双栏编辑布局，话题、问答、资料与成员一览无余",
        "width": 1120,
    },
]

# 旧版模板 ID 向后兼容映射（历史归档无缝过渡到新版式）
LEGACY_TEMPLATE_MAP = {
    "classic": "editorial",
    "ai-magazine": "editorial",
    "wechat-feed": "wechat-card",
    "paper-daily": "morning-paper",
    "command-center": "slate-brief",
    "workbench-3col": "desk-board",
}

TEMPLATE_IDS = frozenset(t["id"] for t in TEMPLATES)


def normalize_template_id(tid: str) -> str:
    """将模板 ID 归一到当前 5 套精品版式，自动兼容历史旧 ID。"""
    key = (tid or "").strip()
    if key in TEMPLATE_IDS:
        return key
    if key in LEGACY_TEMPLATE_MAP:
        return LEGACY_TEMPLATE_MAP[key]
    return "editorial"

_DEFAULT_SCHEDULE = {
    "enabled": False,
    "time": "22:00",
    "range_mode": "today",
    "template_id": "editorial",
    "include_types": ["text", "share", "voice", "image", "sticker", "video", "system"],
    "sections": list(SECTION_ORDER),
    "targets": [],
    "engine_id": "",
    "model": "",
    "min_messages": 5,
    "last_run_date": "",
    "last_run_ts": 0,
    "last_ok": None,
    "last_message": "尚未执行",
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.I)

# ── 运行中任务状态管理（独立于全局同步/导出任务槽，互不阻塞）────────────

_TASK_LOCK = threading.Lock()
_TASKS: dict[str, dict[str, Any]] = {}
_MAX_TASKS = 40


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fmt_hm(ts: int) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromtimestamp(ts)
        return f"{dt.hour:02d}:{dt.minute:02d}"
    except (OSError, OverflowError, ValueError):
        return ""


def _fmt_md_hm(ts: int) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromtimestamp(ts)
        return f"{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}"
    except (OSError, OverflowError, ValueError):
        return ""


def _fmt_cn_date(dt: datetime) -> str:
    """使用 f-string 生成中文日期，避免 Windows Python 3.10/3.11 strftime 汉字异常。"""
    weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    return f"{dt.year}年{dt.month}月{dt.day}日 {weekdays[dt.weekday()]}"


def _clean_text(s: str, limit: int = 280) -> str:
    raw = (s or "").encode("utf-8", errors="ignore").decode("utf-8")
    out = re.sub(r"\s+", " ", raw.strip())
    if len(out) > limit:
        return out[:limit] + "…"
    return out


def _chat_hash(chat: str) -> str:
    return hashlib.md5(chat.encode("utf-8")).hexdigest()[:16]


def _reports_root(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    d = _paths.data_dir() / "daily_reports" / account
    d.mkdir(parents=True, exist_ok=True)
    return d


def _chat_reports_dir(account: str, chat: str) -> Path:
    d = _reports_root(account) / _chat_hash(chat)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _schedule_file() -> Path:
    return _paths.app_root() / "daily_schedule.json"


# ── 日期范围解析 ──────────────────────────────────────────────────────

def resolve_date_range(
    range_mode: str = "today",
    start_date: str = "",
    end_date: str = "",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """将范围标识（today / yesterday / 7d / custom）解析为起止时间戳与展示标签。"""
    now = now_dt or datetime.now()
    today_start = datetime(now.year, now.month, now.day, 0, 0, 0)
    mode = (range_mode or "today").strip().lower()

    if mode == "yesterday":
        s_dt = today_start - timedelta(days=1)
        e_dt = today_start - timedelta(seconds=1)
        return {
            "mode": "yesterday",
            "start_ts": int(s_dt.timestamp()),
            "end_ts": int(e_dt.timestamp()),
            "start_date": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}",
            "end_date": f"{e_dt.year:04d}-{e_dt.month:02d}-{e_dt.day:02d}",
            "range_label": "昨日",
            "date_label": _fmt_cn_date(s_dt),
            "date_key": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}",
        }

    if mode == "7d":
        s_dt = today_start - timedelta(days=6)
        e_dt = today_start + timedelta(days=1) - timedelta(seconds=1)
        return {
            "mode": "7d",
            "start_ts": int(s_dt.timestamp()),
            "end_ts": int(e_dt.timestamp()),
            "start_date": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}",
            "end_date": f"{today_start.year:04d}-{today_start.month:02d}-{today_start.day:02d}",
            "range_label": "近 7 天",
            "date_label": f"{s_dt.month}月{s_dt.day}日 - {today_start.month}月{today_start.day}日（近 7 天）",
            "date_key": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}_to_{today_start.year:04d}-{today_start.month:02d}-{today_start.day:02d}",
        }

    if mode == "custom":
        sd = (start_date or "").strip()
        ed = (end_date or sd).strip()
        if not _DATE_RE.match(sd):
            raise ValueError("自定义开始日期格式应为 YYYY-MM-DD")
        if not _DATE_RE.match(ed):
            raise ValueError("自定义结束日期格式应为 YYYY-MM-DD")
        s_dt = datetime.strptime(sd, "%Y-%m-%d")
        e_day = datetime.strptime(ed, "%Y-%m-%d")
        if e_day < s_dt:
            s_dt, e_day = e_day, s_dt
            sd, ed = ed, sd
        if (e_day - s_dt).days > 31:
            raise ValueError("自定义日报跨度单次最多支持 31 天")
        e_dt = e_day + timedelta(days=1) - timedelta(seconds=1)
        is_single = sd == ed
        return {
            "mode": "custom",
            "start_ts": int(s_dt.timestamp()),
            "end_ts": int(e_dt.timestamp()),
            "start_date": sd,
            "end_date": ed,
            "range_label": sd if is_single else f"{sd} 至 {ed}",
            "date_label": _fmt_cn_date(s_dt) if is_single else f"{s_dt.year}年{s_dt.month}月{s_dt.day}日 - {e_day.month}月{e_day.day}日",
            "date_key": sd if is_single else f"{sd}_to_{ed}",
        }

    # 默认：今日
    s_dt = today_start
    e_dt = today_start + timedelta(days=1) - timedelta(seconds=1)
    return {
        "mode": "today",
        "start_ts": int(s_dt.timestamp()),
        "end_ts": int(e_dt.timestamp()),
        "start_date": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}",
        "end_date": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}",
        "range_label": "今日",
        "date_label": _fmt_cn_date(s_dt),
        "date_key": f"{s_dt.year:04d}-{s_dt.month:02d}-{s_dt.day:02d}",
    }


# ── 群聊列表读取 ──────────────────────────────────────────────────────

def _group_report_counts(account: str) -> dict[str, dict[str, Any]]:
    """扫描该账号下各群已保存的历史日报数量与最新生成时间。"""
    root = _paths.data_dir() / "daily_reports" / account
    if not root.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for sub in root.iterdir():
        if not sub.is_dir():
            continue
        files = sorted(sub.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            continue
        latest_ts = 0
        latest_id = ""
        try:
            st = files[0].stat()
            latest_ts = int(st.st_mtime)
            latest_id = files[0].stem
        except OSError:
            pass
        out[sub.name] = {
            "count": len(files),
            "latest_ts": latest_ts,
            "latest_id": latest_id,
        }
    return out


def list_groups(account: str) -> list[dict[str, Any]]:
    """返回指定账号下的全部微信群聊列表（按最后活跃时间倒序，附带历史日报数）。"""
    acc = _acc_dir_or_none(account)
    if acc is None:
        raise ValueError("账号不存在或尚未解密")

    names = _contact_names(acc)
    report_map = _group_report_counts(account)
    by_user: dict[str, dict[str, Any]] = {}

    sdb = acc / "session" / "session.db"
    if sdb.is_file():
        try:
            with closing(sqlite3.connect(sdb)) as conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(SessionTable)")}
                sum_col = "summary" if "summary" in cols else "''"
                ts_col = "sort_timestamp" if "sort_timestamp" in cols else (
                    "last_timestamp" if "last_timestamp" in cols else "0"
                )
                for un, summary, ts in conn.execute(
                    f"SELECT username, {sum_col}, {ts_col} FROM SessionTable"
                ):
                    un = (un or "").strip()
                    if not un.endswith("@chatroom"):
                        continue
                    by_user[un] = {
                        "username": un,
                        "display": (names.get(un) or un).strip(),
                        "preview": _clean_text(str(summary or ""), 56),
                        "last_time": int(ts or 0),
                    }
        except sqlite3.Error as e:
            log.warn("daily", f"读取 session.db 群列表失败: {e}")

    # 补充存在于 contact.db 且有消息分片表但不在 session.db 中的群
    for un, disp in names.items():
        if not un.endswith("@chatroom") or un in by_user:
            continue
        if shards_for(acc, un):
            by_user[un] = {
                "username": un,
                "display": (disp or un).strip(),
                "preview": "",
                "last_time": 0,
            }

    out: list[dict[str, Any]] = []
    for un, item in by_user.items():
        rinfo = report_map.get(_chat_hash(un), {})
        item["report_count"] = int(rinfo.get("count") or 0)
        item["latest_report_ts"] = int(rinfo.get("latest_ts") or 0)
        item["latest_report_id"] = str(rinfo.get("latest_id") or "")
        out.append(item)

    out.sort(key=lambda x: (x["last_time"], x["report_count"]), reverse=True)
    return out


# ── 消息精准读取、分类统计与语料提取 ──────────────────────────────────

def _classify_daily_bucket(m: dict[str, Any]) -> str:
    """将解码后的单条消息精准映射到 7 大日报筛选类别。"""
    kind = str(m.get("kind") or "")
    ltype = int(m.get("type") or 0)
    if kind == "system" or ltype in (10000, 10002):
        return "system"
    if kind == "image" or ltype == 3:
        return "image"
    if kind == "sticker" or ltype == 47:
        return "sticker"
    if kind == "video" or ltype == 43:
        return "video"
    if kind == "voice" or ltype == 34:
        return "voice"
    if (
        kind in ("link", "quote", "record", "file", "channels", "card", "location")
        or m.get("link")
        or m.get("quote")
        or m.get("record")
        or ltype in (42, 48, 49, 51, 57)
    ):
        return "share"
    if ltype == 1 or kind == "text":
        return "text"
    return "share"


def _read_group_messages_in_range(
    account: str,
    chat: str,
    start_ts: int,
    end_ts: int,
) -> tuple[str, list[dict[str, Any]]]:
    """按时间窗直接查询指定群聊的消息分片，避免加载全量历史。"""
    acc = _acc_dir_or_none(account)
    if acc is None:
        raise ValueError("账号不存在或尚未解密")
    if not chat:
        raise ValueError("请先选择一个群聊")

    names = _contact_names(acc)
    display = (names.get(chat) or chat).strip()
    is_group = chat.endswith("@chatroom")
    my_base, self_ids = self_ids_for(acc, account)
    table = "Msg_" + hashlib.md5(chat.encode("utf-8")).hexdigest()

    raw_rows: list[tuple] = []
    for db in shards_for(acc, chat):
        conn = sqlite3.connect(db)
        try:
            smap = _sender_map(conn)
            sql = (
                f"SELECT local_id, server_id, local_type, create_time, "
                f"origin_source, real_sender_id, message_content, packed_info_data "
                f"FROM [{table}] WHERE create_time >= ? AND create_time <= ? "
                f"ORDER BY create_time ASC, local_id ASC"
            )
            for r in conn.execute(sql, (int(start_ts), int(end_ts))):
                raw_rows.append(r + (smap,))
        except sqlite3.Error as e:
            log.detailed("daily", f"分片查询跳过 chat={chat} db={db.name}: {e}")
        finally:
            conn.close()

    raw_rows.sort(key=lambda r: (r[3] or 0, r[0] or 0))
    resolve_many = make_record_resolver(acc, chat)
    tx_map = voice_stt.load_chat_transcripts(account, chat)

    msgs: list[dict[str, Any]] = []
    for local_id, server_id, ltype, ts, origin, rsid, content, packed, smap in raw_rows:
        text = _decode_content(content)
        sender_wxid = ""
        m_pre = SENDER_PREFIX_RE.match(text[:100]) if text else None
        if m_pre and (
            m_pre.group(1).startswith("wxid_")
            or m_pre.group(1).startswith("gh_")
            or m_pre.group(1).endswith("@chatroom")
        ):
            sender_wxid = m_pre.group(1)
            text = text[m_pre.end():]
        if not sender_wxid and rsid:
            sender_wxid = smap.get(int(rsid), "")
        if not is_group:
            if not sender_wxid:
                sender_wxid = my_base if origin == 1 else chat
        else:
            if not sender_wxid and origin == 1:
                sender_wxid = my_base
        is_me = sender_wxid in self_ids
        if is_me and sender_wxid != my_base and sender_wxid not in names and my_base in names:
            sender_wxid = my_base
        if is_group and not is_me and sender_wxid == chat:
            sender_wxid = ""

        t = int(ltype or 0) & 0xFFFF
        md5, bubble_md5, voice_meta, sticker, video_meta = enrich_message_row(t, text, packed)
        quote, link, record, channels = parse_quote_or_link(
            t, text, local_id=local_id, ts=ts, resolve_many=resolve_many,
        )
        kind = message_kind(t, quote, link, channels, record)
        fmt_text = text if t == 1 else _fmt(ltype, text)
        sender_name = (
            names.get(sender_wxid, sender_wxid)
            if sender_wxid
            else ("我" if is_me else (display if not is_group else "群成员"))
        )
        voice_text = ""
        if kind == "voice":
            voice_text = tx_map.get((int(local_id or 0), int(ts or 0)), "")

        item = {
            "id": int(local_id or 0),
            "server_id": str(server_id or ""),
            "ts": int(ts or 0),
            "type": t,
            "type_name": TYPE_NAMES.get(t, f"类型{t}"),
            "kind": kind,
            "sender_wxid": sender_wxid or (my_base if is_me else ""),
            "sender_name": sender_name or "群成员",
            "is_me": bool(is_me),
            "text": fmt_text or "",
            "quote": quote,
            "link": link,
            "record": record,
            "channels": channels,
            "voice": voice_meta,
            "voice_text": voice_text,
            "video": video_meta,
            "md5": md5,
            "bubble_md5": bubble_md5,
        }
        item["bucket"] = _classify_daily_bucket(item)
        msgs.append(item)

    return display, msgs


def _build_objective_stats(
    chat_display: str,
    msgs: list[dict[str, Any]],
    date_info: dict[str, Any],
) -> dict[str, Any]:
    """根据时间窗内全部消息，精确计算类型分布、活跃榜、24 小时热度、分享链接与真实精选原话。"""
    counts = {k: 0 for k in MSG_TYPE_ORDER}
    voice_transcribed = 0
    hourly = [0] * 24
    member_counts: Counter = Counter()
    member_wxid: dict[str, str] = {}
    member_text_samples: dict[str, list[str]] = {}
    shared_links: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    feed_samples: list[dict[str, Any]] = []

    for m in msgs:
        b = m["bucket"]
        counts[b] = counts.get(b, 0) + 1
        if b == "voice" and m.get("voice_text"):
            voice_transcribed += 1

        ts = int(m.get("ts") or 0)
        if ts:
            try:
                hourly[datetime.fromtimestamp(ts).hour] += 1
            except (OSError, OverflowError, ValueError):
                pass

        if b != "system":
            sname = str(m.get("sender_name") or "群成员").strip()
            swxid = str(m.get("sender_wxid") or "").strip()
            member_counts[sname] += 1
            if swxid and sname not in member_wxid:
                member_wxid[sname] = swxid
            txt_clean = _clean_text(m.get("text") or "", 110)
            if b == "text" and len(txt_clean) >= 6:
                member_text_samples.setdefault(sname, [])
                if len(member_text_samples[sname]) < 3:
                    member_text_samples[sname].append(txt_clean)

        # 提取真实分享链接卡片
        link = m.get("link")
        if isinstance(link, dict):
            title = _clean_text(str(link.get("title") or ""), 120)
            url = str(link.get("url") or "").strip()
            desc = _clean_text(str(link.get("desc") or link.get("des") or ""), 140)
            key = url or title
            if key and key not in seen_urls:
                seen_urls.add(key)
                shared_links.append({
                    "title": title or url,
                    "url": url,
                    "note": desc,
                    "sharer": m.get("sender_name") or "群成员",
                    "sender_wxid": m.get("sender_wxid") or "",
                    "time": _fmt_hm(ts),
                })

        # 提取文本中直接粘贴的 HTTP(S) 链接
        if b == "text" and m.get("text"):
            for u in _URL_IN_TEXT_RE.findall(m["text"]):
                u_clean = u.rstrip(".,;:!?，。；：！？")
                if u_clean and u_clean not in seen_urls:
                    seen_urls.add(u_clean)
                    shared_links.append({
                        "title": _clean_text(m["text"], 90),
                        "url": u_clean,
                        "note": "群内直接分享链接",
                        "sharer": m.get("sender_name") or "群成员",
                        "sender_wxid": m.get("sender_wxid") or "",
                        "time": _fmt_hm(ts),
                    })

        # 收集高信息密度原话（用于「微信信息流」模板还原真实对话氛围）
        if b in ("text", "share", "voice"):
            body = ""
            if b == "voice" and m.get("voice_text"):
                body = f"[语音] {_clean_text(m['voice_text'], 120)}"
            elif b == "share":
                if isinstance(link, dict) and link.get("title"):
                    body = f"[分享] {_clean_text(str(link.get('title')), 90)}"
                elif m.get("quote"):
                    q = m["quote"]
                    qname = str(q.get("displayname") or "")
                    qtxt = _clean_text(str(q.get("content") or ""), 40)
                    reply = _clean_text(m.get("text") or "", 100)
                    body = f"回复 @{qname}「{qtxt}」: {reply}" if reply else f"引用 @{qname}: {qtxt}"
                else:
                    body = _clean_text(m.get("text") or "", 120)
            else:
                body = _clean_text(m.get("text") or "", 140)
            if body and len(body) >= 8:
                feed_samples.append({
                    "sender": m.get("sender_name") or "群成员",
                    "sender_wxid": m.get("sender_wxid") or "",
                    "time": _fmt_hm(ts),
                    "ts": ts,
                    "bucket": b,
                    "text": body,
                    "score": len(body) + (30 if b == "share" else 0),
                })

    total = len(msgs)
    non_sys = max(1, total - counts["system"])
    top_members = [
        {
            "name": name,
            "sender_wxid": member_wxid.get(name, ""),
            "count": int(cnt),
            "ratio": round(cnt * 100.0 / non_sys, 1),
            "samples": member_text_samples.get(name, []),
        }
        for name, cnt in member_counts.most_common(10)
    ]

    peak_hour = max(range(24), key=lambda h: hourly[h]) if any(hourly) else None
    peak_hour_label = f"{peak_hour:02d}:00 - {(peak_hour + 1) % 24:02d}:00" if peak_hour is not None else "暂无"

    # 精选最多 12 条高信息量真实消息，按时间正序排列
    feed_samples.sort(key=lambda x: x["score"], reverse=True)
    picked_feed = sorted(feed_samples[:12], key=lambda x: x["ts"])
    for it in picked_feed:
        it.pop("score", None)

    return {
        "chat_display": chat_display,
        "date_info": date_info,
        "total": total,
        "counts": counts,
        "voice_transcribed": voice_transcribed,
        "active_member_count": len(member_counts),
        "hourly": hourly,
        "peak_hour": peak_hour,
        "peak_hour_label": peak_hour_label,
        "top_members": top_members,
        "shared_links": shared_links[:20],
        "feed_samples": picked_feed,
    }


def inspect_group_messages(
    account: str,
    chat: str,
    range_mode: str = "today",
    start_date: str = "",
    end_date: str = "",
) -> dict[str, Any]:
    """前端切换群聊或日期范围时调用：秒级返回 7 类消息条数与基础概览。"""
    date_info = resolve_date_range(range_mode, start_date, end_date)
    display, msgs = _read_group_messages_in_range(
        account, chat, date_info["start_ts"], date_info["end_ts"],
    )
    stats = _build_objective_stats(display, msgs, date_info)
    stt_info = voice_stt.detect_engine()
    return {
        "account": account,
        "chat": chat,
        "display": display,
        "date_info": date_info,
        "total": stats["total"],
        "counts": stats["counts"],
        "voice_transcribed": stats["voice_transcribed"],
        "voice_stt_available": bool(stt_info.get("available")),
        "active_member_count": stats["active_member_count"],
        "peak_hour_label": stats["peak_hour_label"],
        "top_members": stats["top_members"][:5],
        "shared_link_count": len(stats["shared_links"]),
    }


# ── Prompt 组装与 AI 结构化输出解析 ──────────────────────────────────

def _format_msg_for_prompt(m: dict[str, Any], multi_day: bool = False) -> str:
    ts_str = _fmt_md_hm(m["ts"]) if multi_day else _fmt_hm(m["ts"])
    who = m.get("sender_name") or "群成员"
    b = m["bucket"]

    if b == "system":
        return f"[{ts_str}] [系统] {_clean_text(m.get('text') or '', 120)}"
    if b == "image":
        return f"[{ts_str}] {who}: [发送了一张图片]"
    if b == "sticker":
        return f"[{ts_str}] {who}: [发送了表情包]"
    if b == "video":
        return f"[{ts_str}] {who}: [发送了一段视频]"
    if b == "voice":
        if m.get("voice_text"):
            return f"[{ts_str}] {who} [语音转写]: {_clean_text(m['voice_text'], 220)}"
        dur = (m.get("voice") or {}).get("duration") or ""
        suffix = f" {dur}秒" if dur else ""
        return f"[{ts_str}] {who}: [语音消息{suffix}]"
    if b == "share":
        parts = []
        quote = m.get("quote")
        if isinstance(quote, dict):
            qn = quote.get("displayname") or "某成员"
            qc = _clean_text(str(quote.get("content") or ""), 80)
            parts.append(f"[引用 {qn}: {qc}]")
        link = m.get("link")
        if isinstance(link, dict):
            lt = _clean_text(str(link.get("title") or ""), 100)
            lu = str(link.get("url") or "").strip()
            ld = _clean_text(str(link.get("desc") or link.get("des") or ""), 100)
            link_s = f"[分享卡片: {lt}]"
            if ld:
                link_s += f" 摘要:{ld}"
            if lu:
                link_s += f" URL:{lu}"
            parts.append(link_s)
        rec = m.get("record")
        if isinstance(rec, dict):
            rt = _clean_text(str(rec.get("title") or "聊天记录"), 80)
            sub_items = rec.get("items") or []
            preview_subs = "; ".join(
                f"{it.get('sender', '')}:{_clean_text(str(it.get('text') or ''), 40)}"
                for it in sub_items[:4]
            )
            parts.append(f"[合并转发: {rt} ({len(sub_items)}条) {preview_subs}]")
        txt = _clean_text(m.get("text") or "", 220)
        if txt and not (link and txt == link.get("title")):
            parts.append(txt)
        body = " ".join(p for p in parts if p) or "[分享/引用消息]"
        return f"[{ts_str}] {who}: {body}"

    return f"[{ts_str}] {who}: {_clean_text(m.get('text') or '', 260)}"


def _prepare_corpus(
    msgs: list[dict[str, Any]],
    include_types: list[str],
    date_info: dict[str, Any],
    max_chars: int = 24000,
) -> tuple[str, int]:
    """筛选所选消息类型并在字符预算内智能压缩，优先完整保留高信息量消息。"""
    allowed = {t for t in include_types if t in MSG_TYPE_META} or {"text"}
    selected = [m for m in msgs if m["bucket"] in allowed]
    if not selected:
        return "", 0

    multi_day = date_info.get("start_date") != date_info.get("end_date")

    # 若媒体占比很高，连续同一人发的纯表情/纯图做轻量折叠，留出预算给有内容的对话
    lines: list[str] = []
    for m in selected:
        line = _format_msg_for_prompt(m, multi_day=multi_day)
        if line:
            lines.append(line)

    full = "\n".join(lines)
    if len(full) <= max_chars:
        return full, len(selected)

    # 超出预算时：保留头 25% + 中段均匀抽样 30% + 尾 45%，确保议题起承转合完整
    n = len(lines)
    head_n = max(20, int(n * 0.2))
    tail_n = max(40, int(n * 0.4))
    head_part = lines[:head_n]
    tail_part = lines[max(head_n, n - tail_n):]
    mid_pool = lines[head_n:max(head_n, n - tail_n)]

    budget_mid = max(2000, max_chars - len("\n".join(head_part)) - len("\n".join(tail_part)) - 200)
    mid_picked: list[str] = []
    if mid_pool:
        step = max(1, len(mid_pool) // max(1, min(120, len(mid_pool))))
        used = 0
        for idx in range(0, len(mid_pool), step):
            ln = mid_pool[idx]
            if used + len(ln) + 1 > budget_mid:
                break
            mid_picked.append(ln)
            used += len(ln) + 1

    blocks = ["--- 前段对话 ---", "\n".join(head_part)]
    if mid_picked:
        blocks.extend(["--- 中段采样 ---", "\n".join(mid_picked)])
    blocks.extend(["--- 近期/收尾对话 ---", "\n".join(tail_part)])
    corpus = "\n".join(blocks)
    if len(corpus) > max_chars:
        corpus = corpus[:max_chars] + "\n...（后续已截断）"
    return corpus, len(selected)


def build_daily_prompts(
    chat_display: str,
    date_info: dict[str, Any],
    stats: dict[str, Any],
    corpus: str,
    sections: list[str],
    extra_focus: str = "",
) -> tuple[str, list[dict[str, str]]]:
    """构造高质量群聊日报结构化 JSON 生成提示词。"""
    sec_set = [s for s in SECTION_ORDER if s in (sections or SECTION_ORDER)]
    if not sec_set:
        sec_set = list(SECTION_ORDER)

    sec_desc = "、".join(SECTION_META[s]["label"] for s in sec_set)
    top_str = ", ".join(
        f"{m['name']}({m['count']}条)" for m in stats.get("top_members", [])[:8]
    ) or "暂无"
    links_str = "\n".join(
        f"- {lk['title']} | URL: {lk['url'] or '无'} | 分享人: {lk['sharer']}"
        for lk in stats.get("shared_links", [])[:12]
    ) or "无显式外链卡片"

    system_prompt = (
        "你是一位风格克制、文字精准的中文社群主编，负责把微信群聊记录整理成平实耐读的群聊日报。\n"
        "严格要求：\n"
        "1. 所有人名、事实、观点、工具名、链接与原话必须 100% 源自真实聊天记录，严禁臆造；\n"
        "2. 坚决去 AI 味：用平实、自然、具体的中文叙述，禁用「干货满满」「赋能」「抓手」「生态」「破局」"
        "「引发热议」「总而言之」「综上所述」「画上句号」等空洞套话，也不要生造中英混杂的装腔标签；\n"
        "3. 写清谁说了什么观点、不同意见的分歧在哪、是否达成结论；没定论就如实写尚无定论；\n"
        "4. 活跃成员角色标签用客观简短的动作词（如「发起讨论」「分享资料」「实操答疑」），禁止封夸张外号；\n"
        "5. 必须且仅输出一个合法 JSON 对象，不要附加额外解释；某板块确实无内容则返回空数组 []。"
    )

    schema_hint = """{
  "headline": "平实有力的一句话主题标题（14~26字，像真刊物标题，不耸动不空洞）",
  "summary": "90~160字导读：交代今天群里主要聊了哪几件事、各自推进到哪一步",
  "mood": "2~4字平实氛围词（如：讨论深入 / 务实交流 / 日常分享 / 问答集中）",
  "keywords": ["核心词1", "核心词2", "核心词3", "核心词4"],
  "topics": [
    {
      "title": "具体议题标题（自然口语或新闻标题感）",
      "tag": "简短中文分类（如：产品讨论 / 经验分享 / 真实需求 / 线下动态）",
      "summary": "60~140字讲清来龙去脉、谁提出了什么看法、分歧点在哪",
      "participants": ["参与人1", "参与人2"],
      "time_span": "09:15 - 11:30",
      "conclusion": "当前进展或共识（没有定论就如实写明或留空）"
    }
  ],
  "highlights": [
    {
      "title": "重要消息或明确动态标题",
      "detail": "具体内容与上下文",
      "sender": "发布者昵称",
      "time": "14:20",
      "level": "high"
    }
  ],
  "qa": [
    {
      "question": "群友提出的具体问题",
      "asker": "提问者昵称",
      "answer": "群里给出的具体建议、排查思路或回复",
      "answerers": ["回复者1"],
      "status": "solved"
    }
  ],
  "resources": [
    {
      "title": "文章/工具/项目/文件名称",
      "category": "文章 / 工具 / 资料 / 活动",
      "url": "真实 URL（聊天里没有则填 ""）",
      "sharer": "分享者昵称",
      "note": "一句话说明实际用途或群友评价"
    }
  ],
  "quotes": [
    {
      "speaker": "发言人昵称",
      "quote": "值得保留的原话或简短交锋",
      "context": "发生场景简注",
      "time": "20:15"
    }
  ],
  "member_spotlights": [
    {
      "name": "活跃成员昵称（与活跃榜一致）",
      "role_tag": "3~5字客观角色（如：发起讨论 / 分享资料 / 实操答疑 / 汇总观点）",
      "contribution": "一句话平实概括 TA 今天在群里的主要发言内容"
    }
  ],
  "action_items": ["群里明确提到的后续待办事项（没有就返回空数组）"]
}"""

    focus_line = f"\n用户额外关注方向：{_clean_text(extra_focus, 200)}" if extra_focus.strip() else ""
    user_msg = (
        f"群聊名称：{chat_display}\n"
        f"统计日期：{date_info['date_label']}（{date_info['range_label']}）\n"
        f"客观统计：共 {stats['total']} 条消息，{stats['active_member_count']} 位活跃成员，"
        f"高峰时段 {stats['peak_hour_label']}。\n"
        f"高频发言成员：{top_str}\n"
        f"聊天中解析到的分享链接：\n{links_str}\n"
        f"需要重点输出的模块：{sec_desc}{focus_line}\n\n"
        f"请严格按如下 JSON 结构输出（未勾选的模块填 [] 即可，已勾选模块 topics 建议 2~6 条、highlights 2~5 条、"
        f"qa 0~5 条、resources 0~8 条、quotes 2~5 条、member_spotlights 3~6 条）：\n"
        f"{schema_hint}\n\n"
        f"===== 真实群聊记录 =====\n"
        f"{corpus}"
    )
    return system_prompt, [{"role": "user", "content": user_msg}]


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """从大模型返回文本中健壮提取 JSON 对象，兼容代码围栏与前后杂项。"""
    text = (raw_text or "").strip()
    if not text:
        return {}

    # 1. 优先尝试直接解析
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # 2. 提取 ```json ... ``` 或 ``` ... ``` 代码块
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # 3. 寻找最外层配平的 { ... }
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start:end + 1]
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except Exception:
            # 容错清理尾逗号
            cleaned = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                obj = json.loads(cleaned)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

    return {}


def _normalize_ai_payload(
    parsed: dict[str, Any],
    raw_text: str,
    chat_display: str,
    date_info: dict[str, Any],
    stats: dict[str, Any],
    sections: list[str],
) -> dict[str, Any]:
    """清洗并标准化 AI 输出结构，并用真实客观数据做补齐兜底。"""
    sec_set = set(sections or SECTION_ORDER)

    def _str_list(val: Any, limit: int = 8) -> list[str]:
        if not isinstance(val, list):
            return []
        out = []
        for x in val:
            s = _clean_text(str(x or ""), 80)
            if s and s not in out:
                out.append(s)
            if len(out) >= limit:
                break
        return out

    headline = _clean_text(str(parsed.get("headline") or ""), 60)
    if not headline:
        headline = f"{chat_display} · {date_info['range_label']}精华日报"

    summary = _clean_text(str(parsed.get("summary") or ""), 400)
    if not summary:
        fallback_txt = _clean_text(re.sub(r"```.*?```", "", raw_text or "", flags=re.S), 260)
        summary = fallback_txt or (
            f"本期共统计 {stats['total']} 条消息，{stats['active_member_count']} 位成员参与讨论，"
            f"活跃高峰集中在 {stats['peak_hour_label']}。"
        )

    mood = _clean_text(str(parsed.get("mood") or "高能互动"), 20)
    keywords = _str_list(parsed.get("keywords"), limit=8)

    topics: list[dict[str, Any]] = []
    if "topics" in sec_set and isinstance(parsed.get("topics"), list):
        for idx, t in enumerate(parsed["topics"][:8]):
            if not isinstance(t, dict):
                continue
            title = _clean_text(str(t.get("title") or ""), 80)
            if not title:
                continue
            try:
                heat = max(10, min(100, int(t.get("heat") or (95 - idx * 8))))
            except (TypeError, ValueError):
                heat = max(50, 95 - idx * 8)
            topics.append({
                "title": title,
                "tag": _clean_text(str(t.get("tag") or "核心讨论"), 20),
                "heat": heat,
                "summary": _clean_text(str(t.get("summary") or ""), 320),
                "participants": _str_list(t.get("participants"), limit=6),
                "time_span": _clean_text(str(t.get("time_span") or ""), 32),
                "conclusion": _clean_text(str(t.get("conclusion") or ""), 180),
            })

    highlights: list[dict[str, Any]] = []
    if "highlights" in sec_set and isinstance(parsed.get("highlights"), list):
        for h in parsed["highlights"][:8]:
            if not isinstance(h, dict):
                continue
            title = _clean_text(str(h.get("title") or ""), 80)
            detail = _clean_text(str(h.get("detail") or ""), 260)
            if not title and not detail:
                continue
            lvl = str(h.get("level") or "normal").lower()
            if lvl not in ("high", "normal", "info"):
                lvl = "normal"
            highlights.append({
                "title": title or detail[:32],
                "detail": detail,
                "sender": _clean_text(str(h.get("sender") or ""), 32),
                "time": _clean_text(str(h.get("time") or ""), 20),
                "level": lvl,
            })

    qa_list: list[dict[str, Any]] = []
    if "qa" in sec_set and isinstance(parsed.get("qa"), list):
        for q in parsed["qa"][:8]:
            if not isinstance(q, dict):
                continue
            question = _clean_text(str(q.get("question") or ""), 160)
            answer = _clean_text(str(q.get("answer") or ""), 300)
            if not question:
                continue
            status = str(q.get("status") or ("solved" if answer else "open")).lower()
            if status not in ("solved", "open", "discussing"):
                status = "solved" if answer else "open"
            qa_list.append({
                "question": question,
                "asker": _clean_text(str(q.get("asker") or ""), 32),
                "answer": answer or "群内仍在讨论中",
                "answerers": _str_list(q.get("answerers"), limit=5),
                "status": status,
            })

    resources: list[dict[str, Any]] = []
    seen_res: set[str] = set()
    if "resources" in sec_set:
        if isinstance(parsed.get("resources"), list):
            for r in parsed["resources"][:12]:
                if not isinstance(r, dict):
                    continue
                title = _clean_text(str(r.get("title") or ""), 120)
                url = str(r.get("url") or "").strip()
                if url and not re.match(r"^https?://", url, re.I):
                    url = ""
                if not title and not url:
                    continue
                k = (url or title).lower()
                if k in seen_res:
                    continue
                seen_res.add(k)
                resources.append({
                    "title": title or url,
                    "category": _clean_text(str(r.get("category") or "实用资源"), 20),
                    "url": url,
                    "sharer": _clean_text(str(r.get("sharer") or ""), 32),
                    "note": _clean_text(str(r.get("note") or ""), 180),
                })
        # 用真实解析到的链接卡片兜底补充（防止模型漏掉群内高质量文章链接）
        for lk in stats.get("shared_links", [])[:8]:
            k = (lk.get("url") or lk.get("title") or "").lower()
            if k and k not in seen_res and len(resources) < 12:
                seen_res.add(k)
                resources.append({
                    "title": lk.get("title") or lk.get("url") or "分享链接",
                    "category": "群内分享",
                    "url": lk.get("url") or "",
                    "sharer": lk.get("sharer") or "",
                    "note": lk.get("note") or "群聊分享的参考链接",
                })

    quotes: list[dict[str, Any]] = []
    if "quotes" in sec_set and isinstance(parsed.get("quotes"), list):
        for qt in parsed["quotes"][:8]:
            if not isinstance(qt, dict):
                continue
            text_q = _clean_text(str(qt.get("quote") or ""), 240)
            if not text_q:
                continue
            quotes.append({
                "speaker": _clean_text(str(qt.get("speaker") or "群友"), 32),
                "quote": text_q,
                "context": _clean_text(str(qt.get("context") or ""), 140),
                "time": _clean_text(str(qt.get("time") or ""), 20),
            })

    # 活跃成员融合真实客观发言次数 + 头像 wxid + AI 角色贡献标签
    spot_map: dict[str, dict[str, str]] = {}
    if isinstance(parsed.get("member_spotlights"), list):
        for sp in parsed["member_spotlights"]:
            if not isinstance(sp, dict):
                continue
            nm = str(sp.get("name") or "").strip()
            if nm:
                spot_map[nm] = {
                    "role_tag": _clean_text(str(sp.get("role_tag") or "核心贡献"), 20),
                    "contribution": _clean_text(str(sp.get("contribution") or ""), 160),
                }

    members_out: list[dict[str, Any]] = []
    if "members" in sec_set:
        for idx, tm in enumerate(stats.get("top_members", [])[:8]):
            sp = spot_map.get(tm["name"], {})
            default_tag = ("高频发言" if idx == 0 else ("主要参与" if idx < 3 else "参与讨论"))
            members_out.append({
                "name": tm["name"],
                "sender_wxid": tm.get("sender_wxid") or "",
                "count": tm["count"],
                "ratio": tm["ratio"],
                "role_tag": sp.get("role_tag") or default_tag,
                "contribution": sp.get("contribution") or (
                    f"共发言 {tm['count']} 条，占比 {tm['ratio']}%"
                ),
            })

    action_items = _str_list(parsed.get("action_items"), limit=8)

    return {
        "headline": headline,
        "summary": summary,
        "mood": mood,
        "keywords": keywords,
        "topics": topics,
        "highlights": highlights,
        "qa": qa_list,
        "resources": resources,
        "quotes": quotes,
        "members": members_out,
        "action_items": action_items,
    }


# ── 归档持久化与导出（Markdown / 独立离线 HTML）──────────────────────

def save_report(report: dict[str, Any]) -> dict[str, Any]:
    """将完整日报 JSON 原子落盘到 data_dir()/daily_reports/<account>/<chat_hash>/。"""
    account = str(report.get("account") or "").strip()
    chat = str(report.get("chat") or "").strip()
    rid = str(report.get("id") or "").strip()
    if not account or not chat or not rid:
        raise ValueError("日报缺少必要标识字段")
    d = _chat_reports_dir(account, chat)
    p = d / f"{rid}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return report


def list_reports(account: str, chat: str = "", limit: int = 40) -> list[dict[str, Any]]:
    """列出某群或整个账号的已归档历史日报摘要（按生成时间倒序）。"""
    root = _reports_root(account)
    dirs = [_chat_reports_dir(account, chat)] if chat else [p for p in root.iterdir() if p.is_dir()]
    items: list[dict[str, Any]] = []
    for d in dirs:
        for f in d.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                ai_data = data.get("content") or {}
                stats = data.get("stats") or {}
                items.append({
                    "id": data.get("id") or f.stem,
                    "account": data.get("account") or account,
                    "chat": data.get("chat") or "",
                    "display": data.get("display") or "",
                    "date_label": (data.get("date_info") or {}).get("date_label") or "",
                    "range_label": (data.get("date_info") or {}).get("range_label") or "",
                    "date_key": (data.get("date_info") or {}).get("date_key") or "",
                    "headline": ai_data.get("headline") or "",
                    "mood": ai_data.get("mood") or "",
                    "total": int(stats.get("total") or 0),
                    "active_member_count": int(stats.get("active_member_count") or 0),
                    "template_id": normalize_template_id(data.get("template_id") or "editorial"),
                    "engine_name": (data.get("engine") or {}).get("name") or "",
                    "model": (data.get("engine") or {}).get("model") or "",
                    "source": data.get("source") or "manual",
                    "created_at": int(data.get("created_at") or 0),
                })
            except Exception:
                continue
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return items[:max(1, min(int(limit or 40), 200))]


def get_report(account: str, report_id: str, chat: str = "") -> dict[str, Any] | None:
    """按 report_id 读取完整日报对象。"""
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", report_id or ""):
        raise ValueError("非法的日报 ID")
    root = _reports_root(account)
    if chat:
        p = _chat_reports_dir(account, chat) / f"{report_id}.json"
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
        return None
    for f in root.glob(f"*/{report_id}.json"):
        return json.loads(f.read_text(encoding="utf-8"))
    return None


def update_report_template(account: str, report_id: str, template_id: str) -> dict[str, Any] | None:
    """更新某份历史日报的默认展示版式并持久化。"""
    tid = normalize_template_id(template_id)
    if template_id not in TEMPLATE_IDS and template_id not in LEGACY_TEMPLATE_MAP:
        raise ValueError(f"不支持的模板 ID: {template_id}")
    rep = get_report(account, report_id)
    if not rep:
        return None
    rep["template_id"] = tid
    return save_report(rep)


def delete_report(account: str, report_id: str) -> bool:
    """删除指定历史日报。"""
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", report_id or ""):
        raise ValueError("非法的日报 ID")
    root = _reports_root(account)
    removed = False
    for f in root.glob(f"*/{report_id}.json"):
        try:
            f.unlink()
            removed = True
        except OSError:
            pass
    return removed


def render_markdown(report: dict[str, Any]) -> str:
    """将完整日报渲染为干净、可直接贴入微信/飞书/Notion 的 Markdown。"""
    c = report.get("content") or {}
    st = report.get("stats") or {}
    di = report.get("date_info") or {}
    lines: list[str] = [
        f"# {c.get('headline') or report.get('display') or '群聊日报'}",
        "",
        f"> **群聊**：{report.get('display') or ''}  |  **周期**：{di.get('date_label') or ''}  |  "
        f"**消息数**：{st.get('total', 0)} 条  |  **活跃成员**：{st.get('active_member_count', 0)} 人  |  "
        f"**氛围**：{c.get('mood') or ''}",
        "",
    ]
    if c.get("summary"):
        lines.extend(["## 今日导读", "", c["summary"], ""])
    if c.get("keywords"):
        lines.extend(["**高频热词**：" + " · ".join(f"`{k}`" for k in c["keywords"]), ""])
    if c.get("topics"):
        lines.extend(["## 今日话题", ""])
        for idx, t in enumerate(c["topics"], 1):
            meta = " · ".join(x for x in [t.get("tag"), t.get("time_span"), f"热度 {t.get('heat')}"] if x)
            lines.append(f"### {idx}. {t.get('title') or ''}")
            if meta:
                lines.append(f"*{meta}*")
            lines.append("")
            if t.get("summary"):
                lines.append(t["summary"])
            if t.get("conclusion"):
                lines.append(f"- **核心结论**：{t['conclusion']}")
            if t.get("participants"):
                lines.append(f"- **参与成员**：{'、'.join(t['participants'])}")
            lines.append("")
    if c.get("highlights"):
        lines.extend(["## 重要消息", ""])
        for h in c["highlights"]:
            who = " ".join(x for x in [h.get("time"), h.get("sender")] if x)
            prefix = f"（{who}）" if who else ""
            lines.append(f"- **{h.get('title') or ''}**{prefix}：{h.get('detail') or ''}")
        lines.append("")
    if c.get("qa"):
        lines.extend(["## 问题与解答", ""])
        for q in c["qa"]:
            lines.append(f"- **Q（{q.get('asker') or '群友'}）**：{q.get('question') or ''}")
            ans_by = f"（{'、'.join(q['answerers'])}）" if q.get("answerers") else ""
            lines.append(f"  - **A{ans_by}**：{q.get('answer') or ''}")
        lines.append("")
    if c.get("resources"):
        lines.extend(["## 实用资源", ""])
        for r in c["resources"]:
            title = r.get("title") or r.get("url") or "资源"
            link_md = f"[{title}]({r['url']})" if r.get("url") else f"**{title}**"
            note = f" — {r['note']}" if r.get("note") else ""
            sharer = f"（{r['sharer']} 分享）" if r.get("sharer") else ""
            lines.append(f"- [{r.get('category') or '资源'}] {link_md}{note}{sharer}")
        lines.append("")
    if c.get("quotes"):
        lines.extend(["## 精彩对话与金句", ""])
        for qt in c["quotes"]:
            lines.append(f"> 「{qt.get('quote') or ''}」 —— **{qt.get('speaker') or '群友'}** {qt.get('time') or ''}")
            if qt.get("context"):
                lines.append(f"> *{qt['context']}*")
            lines.append("")
    if c.get("members"):
        lines.extend(["## 活跃成员", ""])
        for idx, m in enumerate(c["members"], 1):
            lines.append(
                f"{idx}. **{m.get('name')}**（{m.get('count', 0)} 条 · {m.get('ratio', 0)}%）"
                f" · `{m.get('role_tag') or ''}` — {m.get('contribution') or ''}"
            )
        lines.append("")
    if c.get("action_items"):
        lines.extend(["## 待跟进事项", ""])
        for a in c["action_items"]:
            lines.append(f"- [ ] {a}")
        lines.append("")
    lines.append("---")
    lines.append("*由 Stories in WX · AI 群聊日报本地生成*")
    return "\n".join(lines).strip() + "\n"


# ── 4 阶段真实异步任务执行管线 ────────────────────────────────────────

def _init_task_stages() -> list[dict[str, Any]]:
    return [
        {"key": "read", "label": "读取并筛选聊天记录", "status": "pending", "detail": "等待中", "ms": 0},
        {"key": "prepare", "label": "整理日报输入", "status": "pending", "detail": "等待中", "ms": 0},
        {"key": "generate", "label": "调用模型生成内容", "status": "pending", "detail": "等待中", "ms": 0},
        {"key": "archive", "label": "渲染并归档结果", "status": "pending", "detail": "等待中", "ms": 0},
    ]


def _update_stage(task_id: str, key: str, status: str, detail: str, ms: int | None = None) -> None:
    with _TASK_LOCK:
        t = _TASKS.get(task_id)
        if not t:
            return
        for st in t["stages"]:
            if st["key"] == key:
                st["status"] = status
                st["detail"] = detail
                if ms is not None:
                    st["ms"] = ms
                break
        t["updated_at"] = _now_ms()


def get_task(task_id: str) -> dict[str, Any] | None:
    with _TASK_LOCK:
        t = _TASKS.get(task_id)
        return json.loads(json.dumps(t, ensure_ascii=False)) if t else None


def get_latest_task(account: str = "", chat: str = "") -> dict[str, Any] | None:
    with _TASK_LOCK:
        cands = list(_TASKS.values())
    cands.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    for t in cands:
        if account and t.get("account") != account:
            continue
        if chat and t.get("chat") != chat:
            continue
        return json.loads(json.dumps(t, ensure_ascii=False))
    return None


def generate_daily_report_sync(
    account: str,
    chat: str,
    range_mode: str = "today",
    start_date: str = "",
    end_date: str = "",
    include_types: list[str] | None = None,
    sections: list[str] | None = None,
    template_id: str = "editorial",
    engine_id: str = "",
    model: str = "",
    extra_focus: str = "",
    source: str = "manual",
    task_id: str = "",
) -> dict[str, Any]:
    """同步执行完整 4 阶段群聊日报生成并落盘，同时更新任务流水线状态。"""
    template_id = normalize_template_id(template_id)
    inc = [t for t in (include_types or list(MSG_TYPE_ORDER)) if t in MSG_TYPE_META]
    if not inc:
        inc = ["text"]
    sec = [s for s in (sections or list(SECTION_ORDER)) if s in SECTION_META]
    if not sec:
        sec = list(SECTION_ORDER)

    # ── 阶段 1：读取并筛选聊天记录 ──
    t0 = time.perf_counter()
    if task_id:
        _update_stage(task_id, "read", "running", "正在从本地解密库读取群聊消息…")
    date_info = resolve_date_range(range_mode, start_date, end_date)
    display, msgs = _read_group_messages_in_range(
        account, chat, date_info["start_ts"], date_info["end_ts"],
    )
    if not msgs:
        raise ValueError(f"「{display}」在 {date_info['range_label']} 暂无聊天消息，无法生成日报")
    stats = _build_objective_stats(display, msgs, date_info)
    selected_count = sum(stats["counts"].get(k, 0) for k in inc)
    if selected_count <= 0:
        raise ValueError("所选消息类型在该时间范围内为 0 条，请勾选更多消息类型或放宽时间范围")
    ms1 = round((time.perf_counter() - t0) * 1000)
    if task_id:
        _update_stage(
            task_id, "read", "done",
            f"共读取 {stats['total']} 条，纳入 {selected_count} 条消息", ms1,
        )

    # ── 阶段 2：整理日报输入 ──
    t1 = time.perf_counter()
    if task_id:
        _update_stage(task_id, "prepare", "running", "正在统计活跃榜、提取链接并整理结构化提示词…")
    corpus, used_count = _prepare_corpus(msgs, inc, date_info, max_chars=24000)
    system_prompt, prompt_msgs = build_daily_prompts(
        display, date_info, stats, corpus, sec, extra_focus=extra_focus,
    )
    engine = ai_providers.resolve_engine(engine_id=engine_id, model=model)
    ms2 = round((time.perf_counter() - t1) * 1000)
    if task_id:
        _update_stage(
            task_id, "prepare", "done",
            f"已整理 {used_count} 条语料（{len(corpus)} 字），准备调用 {engine['name']}", ms2,
        )

    # ── 阶段 3：调用模型生成内容 ──
    t2 = time.perf_counter()
    eng_label = f"{engine['name']}" + (f" / {engine.get('model')}" if engine.get("model") else "")
    if task_id:
        _update_stage(task_id, "generate", "running", f"正在请求 {eng_label} 提炼日报…")
    chunks: list[str] = []
    char_count = 0
    last_tick = time.perf_counter()
    for chunk in ai_runner.stream_completion(
        engine, system_prompt, prompt_msgs, max_tokens=4096, temperature=0.45,
    ):
        chunks.append(chunk)
        char_count += len(chunk)
        if task_id and (time.perf_counter() - last_tick) >= 0.4:
            last_tick = time.perf_counter()
            _update_stage(
                task_id, "generate", "running",
                f"{eng_label} 正在生成结构化日报（已接收 {char_count} 字）…",
            )
    raw_text = "".join(chunks).strip()
    if not raw_text:
        raise RuntimeError(f"{eng_label} 未返回有效内容，请检查模型配置或稍后重试")
    ms3 = round((time.perf_counter() - t2) * 1000)
    if task_id:
        _update_stage(
            task_id, "generate", "done",
            f"{eng_label} 生成完成（{len(raw_text)} 字）", ms3,
        )

    # ── 阶段 4：渲染并归档结果 ──
    t3 = time.perf_counter()
    if task_id:
        _update_stage(task_id, "archive", "running", "正在解析结构化数据并归档至本地历史…")
    parsed = _extract_json_object(raw_text)
    normalized = _normalize_ai_payload(parsed, raw_text, display, date_info, stats, sec)
    now_ts = int(time.time())
    rid = f"{date_info['date_key']}_{now_ts}_{uuid.uuid4().hex[:6]}"
    report = {
        "id": rid,
        "version": 1,
        "account": account,
        "chat": chat,
        "display": display,
        "date_info": date_info,
        "include_types": inc,
        "sections": sec,
        "template_id": template_id,
        "source": source,
        "created_at": now_ts,
        "engine": {
            "id": engine.get("id") or "",
            "name": engine.get("name") or "",
            "model": engine.get("model") or "",
        },
        "stats": {
            "total": stats["total"],
            "selected_total": selected_count,
            "counts": stats["counts"],
            "voice_transcribed": stats["voice_transcribed"],
            "active_member_count": stats["active_member_count"],
            "hourly": stats["hourly"],
            "peak_hour": stats["peak_hour"],
            "peak_hour_label": stats["peak_hour_label"],
            "top_members": stats["top_members"],
            "feed_samples": stats["feed_samples"],
        },
        "content": normalized,
        "parse_ok": bool(parsed),
    }
    save_report(report)
    ms4 = round((time.perf_counter() - t3) * 1000)
    if task_id:
        _update_stage(task_id, "archive", "done", "已按所选版式渲染并归档，可随时复制或保存高清长图", ms4)

    log.info("daily", f"群聊日报生成完成: chat={display} range={date_info['range_label']} msgs={stats['total']}")
    return report


def start_daily_task(params: dict[str, Any]) -> dict[str, Any]:
    """启动异步群聊日报生成任务，立即返回 task 快照。"""
    account = str(params.get("account") or "").strip()
    chat = str(params.get("chat") or "").strip()
    if not account or not chat:
        raise ValueError("缺少 account 或 chat 参数")
    if _acc_dir_or_none(account) is None:
        raise ValueError("账号不存在或尚未解密")

    # 预先校验 AI 引擎是否可用，避免后台线程刚起就失败
    engine_id = str(params.get("engine_id") or "").strip()
    model = str(params.get("model") or "").strip()
    ai_providers.resolve_engine(engine_id=engine_id, model=model)

    range_mode = str(params.get("range_mode") or "today").strip()
    start_date = str(params.get("start_date") or "").strip()
    end_date = str(params.get("end_date") or "").strip()
    date_info = resolve_date_range(range_mode, start_date, end_date)

    task_id = f"dr_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    task = {
        "task_id": task_id,
        "account": account,
        "chat": chat,
        "range_label": date_info["range_label"],
        "status": "running",
        "stages": _init_task_stages(),
        "report_id": "",
        "error": "",
        "created_at": _now_ms(),
        "updated_at": _now_ms(),
    }

    with _TASK_LOCK:
        _TASKS[task_id] = task
        if len(_TASKS) > _MAX_TASKS:
            oldest = sorted(_TASKS.keys(), key=lambda k: _TASKS[k]["created_at"])[:len(_TASKS) - _MAX_TASKS]
            for k in oldest:
                _TASKS.pop(k, None)

    def _worker():
        try:
            rep = generate_daily_report_sync(
                account=account,
                chat=chat,
                range_mode=range_mode,
                start_date=start_date,
                end_date=end_date,
                include_types=params.get("include_types"),
                sections=params.get("sections"),
                template_id=str(params.get("template_id") or "editorial"),
                engine_id=engine_id,
                model=model,
                extra_focus=str(params.get("extra_focus") or ""),
                source="manual",
                task_id=task_id,
            )
            with _TASK_LOCK:
                t = _TASKS.get(task_id)
                if t:
                    t["status"] = "done"
                    t["report_id"] = rep["id"]
                    t["updated_at"] = _now_ms()
        except Exception as e:
            err_msg = str(e) or type(e).__name__
            log.warn("daily", f"生成群聊日报失败: {err_msg}")
            with _TASK_LOCK:
                t = _TASKS.get(task_id)
                if t:
                    t["status"] = "error"
                    t["error"] = err_msg
                    for st in t["stages"]:
                        if st["status"] == "running":
                            st["status"] = "error"
                            st["detail"] = err_msg
                            break
                    else:
                        t["stages"][0]["status"] = "error"
                        t["stages"][0]["detail"] = err_msg
                    t["updated_at"] = _now_ms()

    threading.Thread(target=_worker, name=f"siwx-daily-{task_id}", daemon=True).start()
    return get_task(task_id) or task


# ── 定时自动日报配置与后台轻量调度 ────────────────────────────────────

_SCHED_LOCK = threading.Lock()
_SCHED_STARTED = False
_SCHED_RUNNING = False


def load_schedule() -> dict[str, Any]:
    cfg = dict(_DEFAULT_SCHEDULE)
    try:
        raw = json.loads(_schedule_file().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warn("daily", f"daily_schedule.json 解析失败，已回退默认配置: {e}")

    cfg["enabled"] = bool(cfg.get("enabled"))
    t_str = str(cfg.get("time") or "22:00").strip()
    cfg["time"] = t_str if _TIME_RE.match(t_str) else "22:00"
    rm = str(cfg.get("range_mode") or "today").strip().lower()
    cfg["range_mode"] = rm if rm in ("today", "yesterday") else "today"
    tid = str(cfg.get("template_id") or "editorial").strip()
    cfg["template_id"] = normalize_template_id(tid)
    inc = [x for x in (cfg.get("include_types") or list(MSG_TYPE_ORDER)) if x in MSG_TYPE_META]
    cfg["include_types"] = inc or ["text"]
    sec = [x for x in (cfg.get("sections") or list(SECTION_ORDER)) if x in SECTION_META]
    cfg["sections"] = sec or list(SECTION_ORDER)
    try:
        cfg["min_messages"] = max(1, min(int(cfg.get("min_messages") or 5), 500))
    except (TypeError, ValueError):
        cfg["min_messages"] = 5

    targets = []
    if isinstance(cfg.get("targets"), list):
        seen_t: set[tuple[str, str]] = set()
        for it in cfg["targets"]:
            if not isinstance(it, dict):
                continue
            acc = str(it.get("account") or "").strip()
            ch = str(it.get("chat") or "").strip()
            disp = str(it.get("display") or ch).strip()
            if acc and ch and (acc, ch) not in seen_t:
                seen_t.add((acc, ch))
                targets.append({"account": acc, "chat": ch, "display": disp})
    cfg["targets"] = targets[:20]
    cfg["running"] = _SCHED_RUNNING
    return cfg


def save_schedule(patch: dict[str, Any]) -> dict[str, Any]:
    cur = load_schedule()
    cur.pop("running", None)
    for k in (
        "enabled", "time", "range_mode", "template_id",
        "include_types", "sections", "targets",
        "engine_id", "model", "min_messages",
        "last_run_date", "last_run_ts", "last_ok", "last_message",
    ):
        if k in patch:
            cur[k] = patch[k]

    p = _schedule_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return load_schedule()


def run_scheduled_batch(manual_trigger: bool = False) -> dict[str, Any]:
    """执行一次定时日报批次（按序为勾选群聊生成并归档，不触碰微信发消息）。"""
    global _SCHED_RUNNING
    with _SCHED_LOCK:
        if _SCHED_RUNNING:
            return {"ok": False, "error": "定时日报批次正在执行中，请稍候"}
        _SCHED_RUNNING = True

    now = datetime.now()
    today_key = f"{now.year:04d}-{now.month:02d}-{now.day:02d}"
    ok_cnt = 0
    skip_cnt = 0
    err_cnt = 0
    errors: list[str] = []

    try:
        cfg = load_schedule()
        targets = cfg.get("targets") or []
        if not targets:
            msg = "未勾选任何自动日报群聊"
            save_schedule({
                "last_run_date": today_key,
                "last_run_ts": int(time.time()),
                "last_ok": False,
                "last_message": msg,
            })
            return {"ok": False, "error": msg}

        min_msgs = int(cfg.get("min_messages") or 5)
        for t in targets:
            acc = t["account"]
            ch = t["chat"]
            disp = t.get("display") or ch
            try:
                preview = inspect_group_messages(acc, ch, range_mode=cfg["range_mode"])
                if preview["total"] < min_msgs:
                    skip_cnt += 1
                    continue
                generate_daily_report_sync(
                    account=acc,
                    chat=ch,
                    range_mode=cfg["range_mode"],
                    include_types=cfg["include_types"],
                    sections=cfg["sections"],
                    template_id=cfg["template_id"],
                    engine_id=cfg.get("engine_id") or "",
                    model=cfg.get("model") or "",
                    source="schedule",
                )
                ok_cnt += 1
            except Exception as e:
                err_cnt += 1
                errors.append(f"{disp}: {e}")
                log.warn("daily", f"定时日报执行失败 chat={disp}: {e}")

        prefix = "手动试跑" if manual_trigger else "定时执行"
        summary = f"{prefix}完成：成功 {ok_cnt} 个、跳过 {skip_cnt} 个（消息不足）、失败 {err_cnt} 个"
        if errors:
            summary += f"（首个错误：{errors[0][:80]}）"
        save_schedule({
            "last_run_date": today_key,
            "last_run_ts": int(time.time()),
            "last_ok": err_cnt == 0,
            "last_message": summary,
        })
        return {
            "ok": err_cnt == 0,
            "generated": ok_cnt,
            "skipped": skip_cnt,
            "failed": err_cnt,
            "message": summary,
        }
    finally:
        with _SCHED_LOCK:
            _SCHED_RUNNING = False


def start_daily_scheduler() -> None:
    """启动群聊定时自动日报守护线程（每 30 秒检查是否到达每日触发点）。"""
    global _SCHED_STARTED
    with _SCHED_LOCK:
        if _SCHED_STARTED:
            return
        _SCHED_STARTED = True

    def _loop():
        while True:
            time.sleep(30)
            try:
                cfg = load_schedule()
                if not cfg.get("enabled") or not cfg.get("targets"):
                    continue
                now = datetime.now()
                today_key = f"{now.year:04d}-{now.month:02d}-{now.day:02d}"
                if cfg.get("last_run_date") == today_key:
                    continue
                m = _TIME_RE.match(cfg.get("time") or "22:00")
                if not m:
                    continue
                target_h, target_m = int(m.group(1)), int(m.group(2))
                if (now.hour, now.minute) >= (target_h, target_m):
                    log.info("daily", f"到达每日定时时间 {cfg['time']}，开始后台生成 {len(cfg['targets'])} 个群聊日报")
                    run_scheduled_batch(manual_trigger=False)
            except Exception as e:
                log.warn("daily", f"定时日报调度循环异常: {e}")

    threading.Thread(target=_loop, name="siwx-daily-scheduler", daemon=True).start()
