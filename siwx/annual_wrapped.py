"""电影级八幕年度报告深度分析引擎（Wrapped）。

一次只读遍历目标年份的消息分片，带文件签名落盘缓存（<account>/.siwx_wrapped_<year>.json），
首次约 1~2 秒，后续毫秒级秒开；同时保证 100% 纯本地计算，不上传任何明文。

产出八幕完整数据：
  1. overview           年度序章（发出/收到、活跃天、连聊、最疯的一天、首尾消息）
  2. schedule           昼夜电台（7×24 矩阵、时段人格、守夜人、最安静一小时）
  3. typing             敲字键盘 & 磁带留言机（字数名著隐喻、键盘键帽敲击热力、语音/通话统计）
  4. airline            关系航线登机牌（头等舱年度搭子、Top10 航线、谁先开口、回复速度 P50/P90）
  5. social_changes     相逢与告别（新增好友/最能聊新友、新增群聊/最热新群、我删的好友、删了我的好友）
  6. monthly_companions 十二个月陪伴墙（每月主演与四维评分）
  7. dictionary         年度口头禅词典（Top 32 词目 + 真实聊天原话书证）
  8. emoji_universe     表情宇宙（146 个微信小黄脸 + Unicode Emoji + 斗图时段 + 沉睡回温）
"""
from __future__ import annotations

import calendar
import contextlib
import datetime as _dt
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from siwx import api_chat as _chat
from siwx import contacts as _contacts
from siwx import logger as log
from siwx import paths as _paths
from siwx import stats as _stats
from siwx import wx_faces as _wx_faces

_WRAPPED_VERSION = 3
_SOFT_CACHE_TTL_SEC = 300.0
_LOCK = threading.Lock()
_MEM_CACHE: dict[tuple[str, int], tuple[Any, float, dict]] = {}

_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_FACE_TOKEN_RE = re.compile(r"\[([^\[\]\n]{1,16})\]")
_WX_FACE_VALID = frozenset(n[1:-1] for n in _wx_faces.NAMES)
_CALL_DUR_RE = re.compile(r"(?:通话时长|时长)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
_VOICE_DUR_RE = re.compile(r'voicelength="(\d+)"', re.I)
_SENDER_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_\-]+):\n")

# 社交关系变迁系统提示正则（匹配解压后的微信 4.x local_type=10000/10002 系统消息）
_NEW_FRIEND_SYS_RE = re.compile(
    r"(现在可以开始聊天了|通过了你的朋友验证|你已添加了|以上是打招呼的消息|以上是打招呼的内容|"
    r"已添加你为朋友|You have added|I've accepted your friend request)",
    re.I,
)
_ME_CREATE_GROUP_RE = re.compile(r"(你创建了群聊|You created the group chat)", re.I)
_ME_JOIN_GROUP_RE = re.compile(
    r"(邀请你加入了群聊|你通过扫描.+?(?:加入群聊|加入了群聊)|你通过.+?加入群聊|"
    r"你已加入群聊|invited you to the group chat|joined the group chat via)",
    re.I,
)
_ME_INVITE_GROUP_RE = re.compile(r"(你邀请.+?加入了群聊|You invited .+? to the group chat)", re.I)
_PEER_DEL_SYS_RE = re.compile(
    r"(开启了朋友验证|你还不是他[（(]她[）)]朋友|sent a friend verification)",
    re.I,
)
_PEER_BLK_SYS_RE = re.compile(
    r"(被对方拒收|对方拒收了|rejected by the receiver)",
    re.I,
)

# 匹配常见 Unicode Emoji（过滤普通数字与标点）
_UNICODE_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA70-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "]",
    re.UNICODE,
)

# 过滤系统占位词与过泛无效词（避免把 "[图片]" 或 XML 片段当成年度口头禅）
_PHRASE_SKIP_RE = re.compile(
    r"^(?:\[[^\]]+\]|https?://|<|{|@\S+|[\W_]+|\d+(?:\.\d+)?)$"
)

# 常用汉字拼音键位分布（无需外部拼音库，按真实汉字 Unicode 区间+高频字精准确认，
# 使机械键盘键帽磨损热力图真实反映汉语全拼输入分布，零依赖且极速）
_HIGH_FREQ_PINYIN: dict[str, str] = {
    "的": "de", "了": "le", "我": "wo", "你": "ni", "是": "shi", "不": "bu",
    "好": "hao", "在": "zai", "有": "you", "啊": "a", "哈": "ha", "嗯": "en",
    "就": "jiu", "也": "ye", "都": "dou", "要": "yao", "会": "hui", "去": "qu",
    "来": "lai", "说": "shuo", "看": "kan", "没": "mei", "那": "na", "这": "zhe",
    "个": "ge", "人": "ren", "吗": "ma", "吧": "ba", "呢": "ne", "呀": "ya",
    "哦": "o", "对": "dui", "行": "xing", "可": "ke", "以": "yi", "还": "hai",
    "很": "hen", "真": "zhen", "太": "tai", "大": "da", "小": "xiao", "多": "duo",
    "少": "shao", "上": "shang", "下": "xia", "中": "zhong", "天": "tian", "年": "nian",
    "今": "jin", "明": "ming", "昨": "zuo", "点": "dian", "分": "fen", "吃": "chi",
    "饭": "fan", "睡": "shui", "觉": "jue", "走": "zou", "回": "hui", "到": "dao",
    "家": "jia", "里": "li", "出": "chu", "发": "fa", "给": "gei", "他": "ta",
    "她": "ta", "它": "ta", "们": "men", "和": "he", "跟": "gen", "把": "ba",
    "被": "bei", "让": "rang", "想": "xiang", "觉": "jue", "得": "de", "知": "zhi",
    "道": "dao", "怎": "zen", "么": "me", "什": "shen", "啥": "sha", "为": "wei",
    "啥": "sha", "能": "neng", "用": "yong", "做": "zuo", "写": "xie", "买": "mai",
    "钱": "qian", "块": "kuai", "事": "shi", "情": "qing", "时": "shi", "候": "hou",
    "现": "xian", "刚": "gang", "才": "cai", "先": "xian", "再": "zai", "又": "you",
    "一": "yi", "二": "er", "三": "san", "四": "si", "五": "wu", "六": "liu",
    "七": "qi", "八": "ba", "九": "jiu", "十": "shi", "两": "liang", "百": "bai",
    "千": "qian", "万": "wan", "谢": "xie", "早": "zao", "晚": "wan", "安": "an",
    "忙": "mang", "累": "lei", "困": "kun", "笑": "xiao", "死": "si", "牛": "niu",
    "绝": "jue", "稳": "wen", "棒": "bang", "快": "kuai", "慢": "man", "等": "deng",
    "收": "shou", "已": "yi", "经": "jing", "完": "wan", "成": "cheng", "开": "kai",
    "始": "shi", "关": "guan", "心": "xin", "爱": "ai", "喜": "xi", "欢": "huan",
}
# 其余汉字按标准汉语拼音全拼字母经验权重确定性映射（固定、稳定、跨年可比）
_FALLBACK_SYLLABLES = (
    "shi", "yi", "de", "bu", "zh", "an", "en", "in", "ou", "ai",
    "ei", "ao", "ng", "ia", "uo", "ue", "li", "ji", "qi", "xi",
    "da", "ta", "na", "la", "ga", "ka", "ha", "ma", "fa", "wa",
    "yo", "zu", "cu", "su", "ru", "wu", "yu", "ke", "ge", "he",
    "me", "ne", "le", "re", "se", "ze", "ce", "be", "pe", "fe",
)


def _book_metaphor(chars: int) -> dict[str, Any]:
    """根据打字总字数折算名著规模与 A4 纸堆叠高度。"""
    tiers = [
        (800_000, "《红楼梦》全本", "曹雪芹"),
        (500_000, "《三体》全三部", "刘慈欣"),
        (300_000, "《平凡的世界》第一部", "路遥"),
        (180_000, "《朝花夕拾 + 呐喊》", "鲁迅经典合集"),
        (100_000, "《围城》精装本", "钱钟书"),
        (50_000, "《边城》中篇经典", "沈从文"),
        (25_000, "《小王子》全译本", "圣埃克苏佩里"),
        (8_000, "一本精致的散文短篇集", "个人手记"),
        (0, "一封写满一年的长信", "你的年度手记"),
    ]
    title, author = tiers[-1][1], tiers[-1][2]
    for threshold, name, auth in tiers:
        if chars >= threshold:
            title, author = name, auth
            break
    a4_pages = max(1, round(chars / 1700)) if chars > 0 else 0
    height_cm = round(a4_pages * 0.01, 1)
    return {
        "book_title": title,
        "book_author": author,
        "a4_pages": a4_pages,
        "a4_height_cm": height_cm,
    }


def _time_persona(peak_hour: int, late_ratio: float, night_ratio: float) -> dict[str, str]:
    """根据作息峰值与深夜浓度推导时段人格称号。"""
    if late_ratio >= 18 or peak_hour in (0, 1, 2, 3, 4):
        return {
            "title": "凌晨电波",
            "subtitle": f"夜深人静时思绪最清晰，{peak_hour:02d}:00 是你最亮起的频段。",
        }
    if night_ratio >= 52 or peak_hour in (21, 22, 23):
        return {
            "title": "夜色常客",
            "subtitle": f"白天的喧嚣散去后，{peak_hour:02d}:00 才是你真正松弛聊天的黄金档。",
        }
    if peak_hour in (6, 7, 8, 9, 10, 11):
        return {
            "title": "晨光早八人",
            "subtitle": f"清晨与上午精力最旺，{peak_hour:02d}:00 已经开启元气满满的联络。",
        }
    if peak_hour in (12, 13, 14, 15, 16, 17):
        return {
            "title": "午后电台",
            "subtitle": f"阳光正好时你的话也最多，{peak_hour:02d}:00 是你最爱分享的时刻。",
        }
    return {
        "title": "落日漫游",
        "subtitle": f"傍晚 {peak_hour:02d}:00 华灯初上，工作与生活交界处的话匣子悄然打开。",
    }


def _fmt_md(ts: int) -> str:
    """将时间戳格式化为中文「MM月DD日」（避开 Windows strftime 汉字编码报错）。"""
    if not ts or ts <= 0:
        return ""
    lt = time.localtime(int(ts))
    return f"{lt.tm_mon:02d}月{lt.tm_mday:02d}日"


def _fmt_md_hm(ts: int) -> str:
    """将时间戳格式化为中文「MM月DD日 HH:MM」（避开 Windows Python 3.10/3.11 strftime 汉字编码报错）。"""
    if not ts or ts <= 0:
        return ""
    lt = time.localtime(int(ts))
    return f"{lt.tm_mon:02d}月{lt.tm_mday:02d}日 {lt.tm_hour:02d}:{lt.tm_min:02d}"


def _read_contact_roles(acc: Path, owners: set[str]) -> tuple[set[str], set[str], dict[str, int]]:
    """只读扫描 contact.db，返回 (当前好友集合, 曾经好友/非现好友候选集合, delete_flag 映射)。"""
    cur_friends: set[str] = set()
    former_candidates: set[str] = set()
    del_flags: dict[str, int] = {}
    cdb = acc / "contact" / "contact.db"
    if not cdb.is_file():
        return cur_friends, former_candidates, del_flags
    try:
        with contextlib.closing(sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(contact)")}
            if "username" not in cols:
                return cur_friends, former_candidates, del_flags
            has_meta = {"local_type", "delete_flag", "flag"}.issubset(cols)
            has_vf = "verify_flag" in cols
            if has_meta:
                vf_expr = "verify_flag" if has_vf else "0"
                sql = f"SELECT username, local_type, flag, delete_flag, {vf_expr} FROM contact"
                for raw_un, lt, flg, df, vf in conn.execute(sql):
                    un = str(raw_un or "").strip()
                    if (
                        not un
                        or un.endswith("@chatroom")
                        or un.endswith("@im.chatroom")
                        or un.startswith("gh_")
                        or un in _contacts._SYSTEM_ACCOUNTS
                        or un in owners
                    ):
                        continue
                    lt_i, flg_i, df_i, vf_i = int(lt or 0), int(flg or 0), int(df or 0), int(vf or 0)
                    if vf_i != 0:
                        continue
                    is_black = bool(flg_i & 8)
                    if is_black:
                        continue
                    del_flags[un] = df_i
                    if lt_i in (1, 5) and df_i == 0:
                        cur_friends.add(un)
                    else:
                        former_candidates.add(un)
            else:
                # 兼容极简 contact 表结构（如部分轻量测试库）
                for (raw_un,) in conn.execute("SELECT username FROM contact"):
                    un = str(raw_un or "").strip()
                    if (
                        not un
                        or un.endswith("@chatroom")
                        or un.endswith("@im.chatroom")
                        or un.startswith("gh_")
                        or un in _contacts._SYSTEM_ACCOUNTS
                        or un in owners
                    ):
                        continue
                    cur_friends.add(un)
    except sqlite3.Error:
        pass
    return cur_friends, former_candidates, del_flags


def _read_fmessage_year(acc: Path, t_start: int, t_end: int, owners: set[str]) -> dict[str, int]:
    """从 general/general.db 的 FMessageTable 提取当年好友验证记录（返回 wxid -> 最早时间戳）。"""
    out: dict[str, int] = {}
    gdb = acc / "general" / "general.db"
    if not gdb.is_file():
        return out
    try:
        with contextlib.closing(sqlite3.connect(f"file:{gdb}?mode=ro", uri=True)) as conn:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='FMessageTable' LIMIT 1"
            ).fetchone()
            if not tbl:
                return out
            for raw_un, raw_ts in conn.execute("SELECT user_name_, timestamp_ FROM FMessageTable"):
                if not raw_un or not raw_ts:
                    continue
                ts_val = int(raw_ts)
                if ts_val > 10**12:
                    ts_val //= 1000
                if not (t_start <= ts_val < t_end):
                    continue
                un = str(raw_un).strip()
                if (
                    not un
                    or un.endswith("@chatroom")
                    or un.endswith("@im.chatroom")
                    or un.startswith("gh_")
                    or un in _contacts._SYSTEM_ACCOUNTS
                    or un in owners
                ):
                    continue
                prev = out.get(un)
                if prev is None or ts_val < prev:
                    out[un] = ts_val
    except sqlite3.Error:
        pass
    return out


def _read_watch_events_if_local(acc: Path, account: str, t_start: int, t_end: int) -> tuple[dict[str, int], dict[str, int], dict[str, tuple[int, str]]]:
    """仅当 acc 位于当前有效数据目录下时读取 watch_history 当年增删与被删事件，避免隔离单测串库。"""
    added: dict[str, int] = {}
    removed: dict[str, int] = {}
    peer_ev: dict[str, tuple[int, str]] = {}
    try:
        data_root = _paths.data_dir().resolve()
        if data_root not in acc.resolve().parents:
            return added, removed, peer_ev
        from siwx import watch_history as _wh
        res = _wh.list_contact_events(account, limit=500)
        events = res.get("items") if isinstance(res, dict) else (res or [])
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ts_val = int(ev.get("ts") or 0)
            if not (t_start <= ts_val < t_end):
                continue
            un = str(ev.get("username") or "").strip()
            if not un or un.endswith("@chatroom") or un.endswith("@im.chatroom") or un.startswith("gh_"):
                continue
            kind = str(ev.get("kind") or ev.get("event_type") or "")
            if kind in ("added", "friend_added"):
                if un not in added or ts_val < added[un]:
                    added[un] = ts_val
            elif kind in ("removed", "friend_removed"):
                if un not in removed or ts_val > removed[un]:
                    removed[un] = ts_val
            elif kind == "peer_deleted_me":
                if un not in peer_ev or ts_val > peer_ev[un][0]:
                    peer_ev[un] = (ts_val, "deleted")
            elif kind == "peer_blocked_me":
                if un not in peer_ev or ts_val > peer_ev[un][0]:
                    peer_ev[un] = (ts_val, "blocked")
    except Exception:
        pass
    return added, removed, peer_ev


def _build_social_changes(
    acc: Path,
    account: str,
    year: int,
    t_start: int,
    t_end: int,
    by_shard: dict[Path, list[str]],
    owners: set[str],
    dname_fn,
    dm_sent: Counter,
    dm_recv: Counter,
    dm_days: dict[str, set[str]],
    group_total: Counter,
    group_me: Counter,
    dm_add_sys_ts: dict[str, int],
    dm_peer_del_ts: dict[str, int],
    dm_peer_blk_ts: dict[str, int],
    grp_create_ts: dict[str, int],
    grp_join_ts: dict[str, int],
    grp_invite_ts: dict[str, int],
) -> dict[str, Any]:
    """汇总年度社交版图变迁（新增好友、新增群聊、我删的好友、删了我的好友）。"""
    cur_friends, former_candidates, del_flags = _read_contact_roles(acc, owners)
    fmsg_year = _read_fmessage_year(acc, t_start, t_end, owners)
    wh_added, wh_removed, wh_peer = _read_watch_events_if_local(acc, account, t_start, t_end)

    # 倒排索引：Msg_<md5> -> [分片 Path]（仅排除 biz_message）
    table_to_dbs: dict[str, list[Path]] = defaultdict(list)
    for db, tables in by_shard.items():
        if db.name.startswith("biz_message"):
            continue
        for t in tables:
            table_to_dbs[t].append(db)

    def _tbl_of(chat: str) -> str:
        return "Msg_" + hashlib.md5(chat.encode("utf-8")).hexdigest()

    # 1) 汇总当年新增好友候选（仅纳入明确信号：私聊加好友提示 / 已通过的 FMessageTable / watch added）
    add_candidates: dict[str, int] = {}
    for u, ts in dm_add_sys_ts.items():
        if u not in owners and u not in _contacts._SYSTEM_ACCOUNTS:
            add_candidates[u] = ts
    for u, ts in fmsg_year.items():
        if u in cur_friends or (_tbl_of(u) in table_to_dbs):
            prev = add_candidates.get(u)
            if prev is None or ts < prev:
                add_candidates[u] = ts
    for u, ts in wh_added.items():
        # 严格校验当前为正式好友（排除进群自动写入 contact 表的 local_type=3 纯群友）
        if u in cur_friends:
            prev = add_candidates.get(u)
            if prev is None or ts < prev:
                add_candidates[u] = ts

    # 2) 批量按分片查询候选表是否早于 t_start 已有历史消息（区分纯新相识 vs 老友重逢，以及新建群 vs 老群拉人）
    prior_check_chats: set[str] = set(add_candidates.keys()) | set(grp_invite_ts.keys())
    former_with_tbl = {u for u in former_candidates if _tbl_of(u) in table_to_dbs}
    peer_hit_users: set[str] = set(dm_peer_del_ts.keys()) | set(dm_peer_blk_ts.keys()) | set(wh_peer.keys())

    # 按分片聚合需二次轻量查询的表，每个分片只开闭一次连接
    prior_by_db: dict[Path, list[tuple[str, str]]] = defaultdict(list)
    for ch in prior_check_chats:
        tn = _tbl_of(ch)
        for dbp in table_to_dbs.get(tn, ()):
            prior_by_db[dbp].append((ch, tn))

    former_by_db: dict[Path, list[tuple[str, str]]] = defaultdict(list)
    for u in former_with_tbl:
        tn = _tbl_of(u)
        for dbp in table_to_dbs.get(tn, ()):
            former_by_db[dbp].append((u, tn))

    # 当年每个被删/被拒收好友的最新事件时间与类型
    peer_event_map: dict[str, tuple[int, str]] = {}
    for u in peer_hit_users:
        d_ts = dm_peer_del_ts.get(u, 0)
        b_ts = dm_peer_blk_ts.get(u, 0)
        w_ts, w_kind = wh_peer.get(u, (0, ""))
        if w_ts > max(d_ts, b_ts):
            peer_event_map[u] = (w_ts, w_kind)
        elif b_ts > d_ts:
            peer_event_map[u] = (b_ts, "blocked")
        elif d_ts > 0:
            peer_event_map[u] = (d_ts, "deleted")

    peer_by_db: dict[Path, list[tuple[str, str, int]]] = defaultdict(list)
    for u, (ev_ts, _k) in peer_event_map.items():
        tn = _tbl_of(u)
        for dbp in table_to_dbs.get(tn, ()):
            peer_by_db[dbp].append((u, tn, ev_ts))

    has_prior_msg: set[str] = set()
    former_last_ts: dict[str, int] = {}
    former_total_cnt: dict[str, int] = {}
    peer_recovered_ts: dict[str, int] = {}

    all_need_dbs = set(prior_by_db.keys()) | set(former_by_db.keys()) | set(peer_by_db.keys())
    for dbp in sorted(all_need_dbs):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)) as conn:
                # 2a) 检查是否早于 t_start 已有历史消息
                for ch, tn in prior_by_db.get(dbp, ()):
                    if ch in has_prior_msg:
                        continue
                    try:
                        hit = conn.execute(
                            f"SELECT 1 FROM [{tn}] WHERE create_time > 1000000000 AND create_time < ? LIMIT 1",
                            (t_start,),
                        ).fetchone()
                        if hit:
                            has_prior_msg.add(ch)
                    except sqlite3.Error:
                        continue

                # 2b) 对非现好友（曾经的好友）统计全历史最后一条消息时间与条数
                for u, tn in former_by_db.get(dbp, ()):
                    try:
                        row = conn.execute(
                            f"SELECT COUNT(*), MAX(create_time) FROM [{tn}] WHERE create_time > 1000000000"
                        ).fetchone()
                        if row and row[0]:
                            cnt_i = int(row[0] or 0)
                            mx_i = int(row[1] or 0)
                            former_total_cnt[u] = former_total_cnt.get(u, 0) + cnt_i
                            if mx_i > former_last_ts.get(u, 0):
                                former_last_ts[u] = mx_i
                    except sqlite3.Error:
                        continue

                # 2c) 对当年被删/被拒收好友，检查事后是否重加或收到对方非系统回复
                p_list = peer_by_db.get(dbp)
                if p_list:
                    oids: set[int] = set()
                    try:
                        for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                            if un in owners:
                                oids.add(int(rid))
                    except sqlite3.Error:
                        pass
                    for u, tn, ev_ts in p_list:
                        try:
                            # 查事后是否有重加好友系统提示
                            for ct, mc in conn.execute(
                                f"SELECT create_time, message_content FROM [{tn}] "
                                f"WHERE create_time > ? AND local_type IN (10000, 10002)",
                                (ev_ts,),
                            ):
                                if mc and _NEW_FRIEND_SYS_RE.search(_chat._decode_content(mc)):
                                    t_i = int(ct or 0)
                                    if t_i > peer_recovered_ts.get(u, 0):
                                        peer_recovered_ts[u] = t_i
                            # 查事后是否有对方发来的非系统消息
                            for ct, rsid, origin in conn.execute(
                                f"SELECT create_time, real_sender_id, origin_source FROM [{tn}] "
                                f"WHERE create_time > ? AND (local_type & 65535) NOT IN (10000, 10002) "
                                f"ORDER BY create_time DESC LIMIT 40",
                                (ev_ts,),
                            ):
                                is_self_row = (int(rsid or 0) in oids) or (int(origin or 0) == 1)
                                if not is_self_row:
                                    t_i = int(ct or 0)
                                    if t_i > peer_recovered_ts.get(u, 0):
                                        peer_recovered_ts[u] = t_i
                                    break
                        except sqlite3.Error:
                            continue
        except sqlite3.Error:
            continue

    # ── 组装 A：今年新增好友 & 新增好友最能聊榜 ──
    truly_new_friends: dict[str, int] = {}
    readded_friends: dict[str, int] = {}
    for u, ts in add_candidates.items():
        if u in has_prior_msg:
            readded_friends[u] = ts
        else:
            truly_new_friends[u] = ts

    nf_pool = truly_new_friends if truly_new_friends else add_candidates
    nf_ranked = []
    for u, met_ts in nf_pool.items():
        tot = dm_sent[u] + dm_recv[u]
        if tot <= 0:
            continue
        nf_ranked.append({
            "wxid": u,
            "name": dname_fn(u),
            "total": tot,
            "sent": dm_sent[u],
            "recv": dm_recv[u],
            "active_days": len(dm_days.get(u) or ()),
            "met_date": _fmt_md(met_ts),
            "met_ts": met_ts,
            "still_friend": u in cur_friends,
        })
    nf_ranked.sort(key=lambda x: (-x["total"], -x["active_days"], x["met_ts"]))

    new_friends_info = {
        "count": len(truly_new_friends),
        "readded_count": len(readded_friends),
        "total_added": len(add_candidates),
        "top_chat": nf_ranked[0] if nf_ranked else None,
        "top_list": nf_ranked[:5],
    }

    # ── 组装 B：今年新增群聊 & 新增群聊最活跃榜 ──
    new_groups_map: dict[str, tuple[int, str]] = {}  # chat -> (ts, "created"|"joined")
    for g, ts in grp_join_ts.items():
        new_groups_map[g] = (ts, "joined")
    for g, ts in grp_create_ts.items():
        prev = new_groups_map.get(g)
        new_groups_map[g] = (min(ts, prev[0]) if prev else ts, "created")
    for g, ts in grp_invite_ts.items():
        if g in has_prior_msg:
            continue
        if g not in new_groups_map:
            new_groups_map[g] = (ts, "created")

    created_cnt = sum(1 for _, how in new_groups_map.values() if how == "created")
    joined_cnt = len(new_groups_map) - created_cnt

    ng_items = []
    for g, (j_ts, how) in new_groups_map.items():
        tot = group_total[g]
        me_c = group_me[g]
        if tot <= 0:
            continue
        ng_items.append({
            "wxid": g,
            "name": dname_fn(g),
            "total": tot,
            "me_count": me_c,
            "joined_date": _fmt_md(j_ts),
            "joined_ts": j_ts,
            "how": how,
        })
    # 优先按「我发言最多」排序（与序章最热群聊口径一致），同票按群内总消息数排序
    ng_by_me = sorted(ng_items, key=lambda x: (-(1 if x["me_count"] > 0 else 0), -x["me_count"], -x["total"], x["joined_ts"]))
    ng_by_tot = sorted(ng_items, key=lambda x: (-x["total"], -x["me_count"], x["joined_ts"]))
    top_ng = ng_by_me[0] if ng_by_me else None
    most_lively_ng = None
    if ng_by_tot and top_ng and ng_by_tot[0]["wxid"] != top_ng["wxid"] and ng_by_tot[0]["total"] > top_ng["total"]:
        most_lively_ng = ng_by_tot[0]

    new_groups_info = {
        "count": len(new_groups_map),
        "joined_count": joined_cnt,
        "created_count": created_cnt,
        "top_chat": top_ng,
        "most_lively": most_lively_ng,
        "top_list": ng_by_me[:5],
    }

    # ── 组装 C：今年对方删了我 / 拒收了我 ──
    peer_items = []
    for u, (ev_ts, kind) in peer_event_map.items():
        rec_ts = peer_recovered_ts.get(u, 0)
        recovered = rec_ts > ev_ts
        peer_items.append({
            "wxid": u,
            "name": dname_fn(u),
            "kind": kind,
            "event_ts": ev_ts,
            "event_date": _fmt_md_hm(ev_ts),
            "recovered": recovered,
            "recovered_ts": rec_ts if recovered else 0,
            "recovered_date": _fmt_md(rec_ts) if recovered else "",
            "year_msg_count": dm_sent[u] + dm_recv[u],
            "still_in_friends": u in cur_friends,
        })
    peer_items.sort(key=lambda x: (1 if x["recovered"] else 0, -x["event_ts"]))
    peer_active_cnt = sum(1 for x in peer_items if not x["recovered"])
    peer_rec_cnt = len(peer_items) - peer_active_cnt

    deleted_by_peer_info = {
        "count": len(peer_items),
        "active_count": peer_active_cnt,
        "recovered_count": peer_rec_cnt,
        "items": peer_items[:30],
    }

    # ── 组装 D：今年我删了多少好友 ──
    # 排除当前已恢复为好友者，且排除纯「对方删了我」未恢复的误归类
    peer_active_set = {x["wxid"] for x in peer_items if not x["recovered"]}
    my_del_map: dict[str, dict[str, Any]] = {}

    for u, r_ts in wh_removed.items():
        if u in cur_friends or u in peer_active_set:
            continue
        # 仅采纳确有私聊记录或明确删除标记的移除事件（排除纯群友退群导致的快照消失）
        cnt_u = (dm_sent[u] + dm_recv[u]) or former_total_cnt.get(u, 0)
        if cnt_u <= 0 and del_flags.get(u, 0) == 0:
            continue
        my_del_map[u] = {
            "wxid": u,
            "name": dname_fn(u),
            "date": _fmt_md(r_ts),
            "ts": r_ts,
            "msg_count": cnt_u,
            "exact": True,
        }

    for u in former_with_tbl:
        if u in my_del_map or u in cur_friends or u in peer_active_set:
            continue
        last_ts = former_last_ts.get(u, 0)
        if not (t_start <= last_ts < t_end):
            continue
        # 需确有私聊记录或明确删除标记（避免误算纯群友）
        cnt_all = former_total_cnt.get(u, 0)
        if cnt_all <= 0 and del_flags.get(u, 0) == 0:
            continue
        my_del_map[u] = {
            "wxid": u,
            "name": dname_fn(u),
            "date": _fmt_md(last_ts),
            "ts": last_ts,
            "msg_count": (dm_sent[u] + dm_recv[u]) or cnt_all,
            "exact": False,
        }

    my_del_list = sorted(
        my_del_map.values(),
        key=lambda x: (0 if x["exact"] else 1, -x["msg_count"], -x["ts"]),
    )
    tracked_cnt = sum(1 for x in my_del_list if x["exact"])
    inferred_cnt = len(my_del_list) - tracked_cnt

    deleted_by_me_info = {
        "count": len(my_del_list),
        "tracked_count": tracked_cnt,
        "inferred_count": inferred_cnt,
        "items": my_del_list[:12],
    }

    return {
        "new_friends": new_friends_info,
        "new_groups": new_groups_info,
        "deleted_by_me": deleted_by_me_info,
        "deleted_by_peer": deleted_by_peer_info,
    }


def _fmt_dur_cn(sec: float) -> str:
    s = int(round(max(0.0, sec)))
    if s < 1:
        return "不到 1 秒"
    if s < 60:
        return f"{s} 秒"
    if s < 3600:
        m, r = divmod(s, 60)
        return f"{m} 分 {r} 秒" if r else f"{m} 分钟"
    if s < 86400:
        h, r = divmod(s, 3600)
        m = r // 60
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    d, r = divmod(s, 86400)
    h = r // 3600
    return f"{d} 天 {h} 小时" if h else f"{d} 天"


def _accumulate_keystrokes(text: str, keys: dict[str, int]) -> None:
    """将发出的一段聊天文本折算为拟物机械键盘按键次数（使用普通 dict 高速累加）。"""
    if not text:
        return
    keys["ENTER"] = keys.get("ENTER", 0) + 1
    han_run = 0
    hf = _HIGH_FREQ_PINYIN
    fb = _FALLBACK_SYLLABLES
    fb_len = len(fb)
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF:
            py = hf.get(ch)
            if py is None:
                py = fb[code % fb_len]
            for c in py:
                up = chr(ord(c) - 32)
                keys[up] = keys.get(up, 0) + 1
            han_run += 1
            # 汉语拼音输入法大约每 3~4 个汉字敲一次空格选词上屏
            if han_run % 3 == 0:
                keys["SPACE"] = keys.get("SPACE", 0) + 1
            continue
        if han_run > 0:
            if han_run % 3 != 0:
                keys["SPACE"] = keys.get("SPACE", 0) + 1
            han_run = 0
        if 65 <= code <= 90:
            keys[ch] = keys.get(ch, 0) + 1
        elif 97 <= code <= 122:
            up = chr(code - 32)
            keys[up] = keys.get(up, 0) + 1
        elif ch == " ":
            keys["SPACE"] = keys.get("SPACE", 0) + 1
    if han_run > 0 and han_run % 3 != 0:
        keys["SPACE"] = keys.get("SPACE", 0) + 1


def _longest_streak_days(date_set: set[str]) -> dict[str, Any]:
    if not date_set:
        return {"days": 0, "start": "", "end": ""}
    dates = sorted(_dt.date.fromisoformat(d) for d in date_set)
    best_len = cur_len = 1
    best_s = best_e = cur_s = dates[0]
    for i in range(1, len(dates)):
        if (dates[i] - dates[i - 1]).days == 1:
            cur_len += 1
        else:
            cur_len = 1
            cur_s = dates[i]
        if cur_len > best_len or (cur_len == best_len and dates[i] > best_e):
            best_len = cur_len
            best_s = cur_s
            best_e = dates[i]
    return {"days": best_len, "start": best_s.isoformat(), "end": best_e.isoformat()}


def _wrapped_cache_file(account: str, year: int) -> Path | None:
    acc = _stats._acc_dir(account)
    return (acc / f".siwx_wrapped_{year}.json") if acc is not None else None


def clear_wrapped_cache(account: str | None = None) -> None:
    """清除电影级七幕年报缓存。"""
    with _LOCK:
        if account:
            for k in [k for k in _MEM_CACHE if k[0] == account]:
                _MEM_CACHE.pop(k, None)
        else:
            _MEM_CACHE.clear()
    root = _stats._out_root()
    if not root.is_dir():
        return
    dirs = [root / account] if account else [d for d in root.iterdir() if d.is_dir()]
    for d in dirs:
        if not d.is_dir():
            continue
        for fp in d.glob(".siwx_wrapped_*.json"):
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass


def _compute_wrapped_raw(account: str, year: int) -> dict[str, Any]:
    """扫描指定年份全部消息分片，一次性提炼 7 幕全部真实指标。"""
    acc = _stats._acc_dir(account)
    if acc is None or not (acc / "message").is_dir():
        raise FileNotFoundError(f"账号不存在或尚未解密: {account}")

    t_start = int(_dt.datetime(year, 1, 1, 0, 0, 0).timestamp())
    t_end = int(_dt.datetime(year + 1, 1, 1, 0, 0, 0).timestamp())

    names = _stats._contact_name_map(account)
    my_base, self_ids = _chat.self_ids_for(acc, account)
    tmap = _chat._table_to_chat_map(acc)
    by_shard = _chat.message_tables_by_shard(acc)

    def _dname(wxid: str) -> str:
        return names.get(wxid, wxid) if wxid else "未知好友"

    # 全局聚合器
    sent_total = recv_total = 0
    sent_people: set[str] = set()
    active_days_set: set[str] = set()
    media_count = sticker_count = 0
    weekday_hours = [[0] * 24 for _ in range(7)]
    by_day_total: Counter = Counter()
    by_day_chat: dict[str, Counter] = defaultdict(Counter)
    by_day_first: dict[str, tuple[int, str, str]] = {}  # day -> (ts, who, text)
    by_day_last: dict[str, tuple[int, str, str]] = {}

    first_msg: tuple[int, str, str] | None = None
    last_msg: tuple[int, str, str] | None = None

    # 群聊发言统计（找最活跃群聊）
    group_total: Counter = Counter()
    group_me: Counter = Counter()

    # 字数 & 机械键盘敲击
    me_chars = other_chars = 0
    key_counts: dict[str, int] = {}

    # 按整小时桶缓存本地时间拆解（一年最多 8784 个桶，兼容任意时区/夏令时，速度提升 ~15×）
    hour_cache: dict[int, tuple[str, int, int, int]] = {}

    def _local_parts(ts_val: int) -> tuple[str, int, int, int]:
        hb = ts_val // 3600
        hit = hour_cache.get(hb)
        if hit is not None:
            return hit
        lt = time.localtime(ts_val)
        res = (f"{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}", lt.tm_wday, lt.tm_mon, lt.tm_hour)
        hour_cache[hb] = res
        return res

    # 语音 & 通话（复古磁带留言机）
    voice_sent_cnt = voice_sent_sec = 0
    voice_recv_cnt = voice_recv_sec = 0
    longest_voice: dict[str, Any] | None = None
    voice_to_cnt: Counter = Counter()
    voice_from_cnt: Counter = Counter()
    call_total = call_video = call_audio = call_dur_sec = 0
    call_partner_cnt: Counter = Counter()
    call_partner_sec: Counter = Counter()

    # 深夜（0:00~5:59）守夜人统计
    night_chat_me: Counter = Counter()
    night_chat_other: Counter = Counter()
    night_latest: dict[str, tuple[int, str]] = {}  # wxid -> (ts, text)

    # 口头禅词典（我发出的 2~12 字短句）
    phrase_counts: Counter = Counter()
    phrase_evidences: dict[str, list[dict[str, str]]] = defaultdict(list)
    total_short_phrases = 0

    # 表情宇宙（小黄脸 + Unicode + 动画表情）
    wx_face_counts: Counter = Counter()
    wx_face_days: dict[str, list[str]] = defaultdict(list)
    unicode_counts: Counter = Counter()
    emoji_by_hour = [0] * 24
    emoji_by_wd_hr = [[0] * 24 for _ in range(7)]
    emoji_days_set: set[str] = set()
    sticker_partner_cnt: Counter = Counter()

    # 私聊逐会话汇总（用于航线登机牌 / 谁先开口 / 回复速度 / 每月主演）
    dm_sent: Counter = Counter()
    dm_recv: Counter = Counter()
    dm_days: dict[str, set[str]] = defaultdict(set)
    dm_hours: dict[str, Counter] = defaultdict(Counter)
    dm_turns: Counter = Counter()
    dm_reply_secs: dict[str, list[int]] = defaultdict(list)
    dm_fastest: dict[str, int] = {}
    dm_slowest: dict[str, int] = {}
    dm_me_start: Counter = Counter()
    dm_other_start: Counter = Counter()

    # 每月私聊统计：month (1..12) -> wxid -> {total, turns, days: set, reply_secs: list}
    monthly_dm: dict[int, dict[str, dict[str, Any]]] = {m: {} for m in range(1, 13)}

    all_reply_secs: list[int] = []
    global_fastest: tuple[int, str] | None = None   # (sec, wxid)
    global_slowest: tuple[int, str] | None = None   # (sec, wxid)

    # 为避免单条消息跨分片乱序，按会话收集私聊时间序列轻元组 (ts, is_me) 做回复速度与回合计算
    dm_timeline: dict[str, list[tuple[int, bool]]] = defaultdict(list)

    # 社交关系变迁系统提示采集（在主循环中顺手解码 local_type=10000/10002，零额外全库扫描）
    dm_add_sys_ts: dict[str, int] = {}
    dm_peer_del_ts: dict[str, int] = {}
    dm_peer_blk_ts: dict[str, int] = {}
    grp_create_ts: dict[str, int] = {}
    grp_join_ts: dict[str, int] = {}
    grp_invite_ts: dict[str, int] = {}

    for db, tables in by_shard.items():
        if db.name.startswith("biz_message"):
            continue
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            smap = _chat._sender_map(conn)
            for table in tables:
                chat = tmap.get(table, "")
                if not chat or _chat._is_official_account(chat):
                    continue
                if chat in _chat._HOLDER_SESSIONS:
                    continue
                is_group = chat.endswith("@chatroom") or chat.endswith("@im.chatroom")
                try:
                    # 仅对文本/语音/通话/系统提示加载 message_content，图片/视频/表情/卡片直接跳过大 BLOB 与 zstd 解压
                    cur = conn.execute(
                        f"SELECT local_type, create_time, origin_source, real_sender_id, "
                        f"CASE WHEN (local_type & 65535) IN (1, 34, 50, 10000, 10002) THEN message_content ELSE NULL END "
                        f"FROM [{table}] WHERE create_time >= ? AND create_time < ?",
                        (t_start, t_end),
                    )
                except sqlite3.Error:
                    continue

                for ltype, ts_raw, origin, rsid, raw_content in cur:
                    ts = int(ts_raw or 0)
                    if ts < t_start or ts >= t_end:
                        continue
                    base_t = int(ltype or 0) & 0xFFFF
                    # 系统提示不计入主动聊天语料，仅顺手提取新增好友、进群、被删/拒收事件
                    if base_t in (10000, 10002):
                        if raw_content is not None:
                            sys_txt = _chat._decode_content(raw_content)
                            if sys_txt:
                                if is_group:
                                    if _ME_CREATE_GROUP_RE.search(sys_txt):
                                        prev_t = grp_create_ts.get(chat)
                                        if prev_t is None or ts < prev_t:
                                            grp_create_ts[chat] = ts
                                    elif _ME_JOIN_GROUP_RE.search(sys_txt):
                                        prev_t = grp_join_ts.get(chat)
                                        if prev_t is None or ts < prev_t:
                                            grp_join_ts[chat] = ts
                                    elif _ME_INVITE_GROUP_RE.search(sys_txt):
                                        prev_t = grp_invite_ts.get(chat)
                                        if prev_t is None or ts < prev_t:
                                            grp_invite_ts[chat] = ts
                                else:
                                    if _NEW_FRIEND_SYS_RE.search(sys_txt):
                                        prev_t = dm_add_sys_ts.get(chat)
                                        if prev_t is None or ts < prev_t:
                                            dm_add_sys_ts[chat] = ts
                                    if _PEER_DEL_SYS_RE.search(sys_txt):
                                        if ts > dm_peer_del_ts.get(chat, 0):
                                            dm_peer_del_ts[chat] = ts
                                    elif _PEER_BLK_SYS_RE.search(sys_txt):
                                        if ts > dm_peer_blk_ts.get(chat, 0):
                                            dm_peer_blk_ts[chat] = ts
                        continue

                    text = _chat._decode_content(raw_content) if raw_content is not None else ""
                    sender_wxid = _chat._resolve_row_sender(
                        text, origin, rsid, smap, my_base, self_ids, is_group, chat
                    )
                    is_me = (sender_wxid == my_base) or (sender_wxid in self_ids) or (origin == 1 and not is_group)

                    # 剥离群消息发送者前缀
                    clean_text = text
                    if clean_text and is_group:
                        m_pre = _SENDER_PREFIX_RE.match(clean_text[:100])
                        if m_pre and (
                            m_pre.group(1).startswith("wxid_")
                            or m_pre.group(1).startswith("gh_")
                            or m_pre.group(1).endswith("@chatroom")
                        ):
                            clean_text = clean_text[m_pre.end():]

                    day_str, wd, mon, hr = _local_parts(ts)

                    active_days_set.add(day_str)
                    weekday_hours[wd][hr] += 1
                    by_day_total[day_str] += 1
                    by_day_chat[day_str][chat] += 1

                    # 延迟构造摘要：只在刷新全局/单日首尾边界时才切文本与查名字
                    if first_msg is None or ts < first_msg[0]:
                        sp = clean_text.strip().replace("\n", " ")[:60] if base_t == 1 else _chat.FALLBACK_LABEL.get(base_t, "[消息]")
                        first_msg = (ts, chat, sp)
                    if last_msg is None or ts > last_msg[0]:
                        sp = clean_text.strip().replace("\n", " ")[:60] if base_t == 1 else _chat.FALLBACK_LABEL.get(base_t, "[消息]")
                        last_msg = (ts, chat, sp)

                    prev_df = by_day_first.get(day_str)
                    if prev_df is None or ts < prev_df[0]:
                        sp = clean_text.strip().replace("\n", " ")[:60] if base_t == 1 else _chat.FALLBACK_LABEL.get(base_t, "[消息]")
                        by_day_first[day_str] = (ts, "我" if is_me else _dname(chat), sp)
                    prev_dl = by_day_last.get(day_str)
                    if prev_dl is None or ts > prev_dl[0]:
                        sp = clean_text.strip().replace("\n", " ")[:60] if base_t == 1 else _chat.FALLBACK_LABEL.get(base_t, "[消息]")
                        by_day_last[day_str] = (ts, "我" if is_me else _dname(chat), sp)

                    if is_me:
                        sent_total += 1
                        sent_people.add(chat)
                    else:
                        recv_total += 1

                    if is_group:
                        group_total[chat] += 1
                        if is_me:
                            group_me[chat] += 1
                    else:
                        # 私聊精细追踪
                        dm_days[chat].add(day_str)
                        dm_hours[chat][hr] += 1
                        dm_timeline[chat].append((ts, is_me))
                        if is_me:
                            dm_sent[chat] += 1
                        else:
                            dm_recv[chat] += 1

                        # 月度陪伴桶
                        mb = monthly_dm[mon].get(chat)
                        if mb is None:
                            mb = {"total": 0, "days": set(), "turns": 0, "reply_secs": []}
                            monthly_dm[mon][chat] = mb
                        mb["total"] += 1
                        mb["days"].add(day_str)

                        # 深夜守夜人（00:00~05:59）
                        if hr < 6:
                            if is_me:
                                night_chat_me[chat] += 1
                            else:
                                night_chat_other[chat] += 1
                            if base_t == 1 and clean_text:
                                st_n = clean_text.strip()
                                if st_n:
                                    mi_now = (ts % 3600) // 60
                                    prev_nl = night_latest.get(chat)
                                    if prev_nl is None or (hr, mi_now) >= (prev_nl[2], prev_nl[3]):
                                        night_latest[chat] = (ts, st_n[:50], hr, mi_now)

                    # 媒体与表情分类计数
                    if base_t in (3, 43):
                        media_count += 1
                    elif base_t == 47:
                        sticker_count += 1
                        if is_me:
                            emoji_by_hour[hr] += 1
                            emoji_by_wd_hr[wd][hr] += 1
                            emoji_days_set.add(day_str)
                            if not is_group:
                                sticker_partner_cnt[chat] += 1

                    # 语音统计
                    elif base_t == 34:
                        vm = _VOICE_DUR_RE.search(clean_text or "")
                        vsec = max(1, round(int(vm.group(1)) / 1000)) if vm else 3
                        if is_me:
                            voice_sent_cnt += 1
                            voice_sent_sec += vsec
                            if not is_group:
                                voice_to_cnt[chat] += 1
                        else:
                            voice_recv_cnt += 1
                            voice_recv_sec += vsec
                            if not is_group:
                                voice_from_cnt[chat] += 1
                        if longest_voice is None or vsec > longest_voice["duration_sec"]:
                            longest_voice = {
                                "duration_sec": vsec,
                                "wxid": chat,
                                "who": "我" if is_me else _dname(chat),
                                "date": f"{int(day_str[5:7])}月{int(day_str[8:10])}日",
                            }

                    # 音视频通话统计
                    elif base_t == 50:
                        call_total += 1
                        low_c = (clean_text or "").lower()
                        if "视频" in clean_text or "video" in low_c:
                            call_video += 1
                        else:
                            call_audio += 1
                        cm = _CALL_DUR_RE.search(clean_text or "")
                        csec = 0
                        if cm:
                            if cm.group(3):
                                csec = int(cm.group(1)) * 3600 + int(cm.group(2)) * 60 + int(cm.group(3))
                            else:
                                csec = int(cm.group(1)) * 60 + int(cm.group(2))
                        call_dur_sec += csec
                        if not is_group:
                            call_partner_cnt[chat] += 1
                            call_partner_sec[chat] += csec

                    # 文本内容：字数、键盘敲击、口头禅词典、表情宇宙
                    elif base_t == 1 and clean_text:
                        stripped = clean_text.strip()
                        if not stripped:
                            continue
                        if is_me:
                            slen = len(stripped)
                            me_chars += slen
                            _accumulate_keystrokes(stripped, key_counts)

                            # 提取短句口头禅（2~12字，不含链接和纯标点）
                            if 2 <= slen <= 20:
                                norm_p = re.sub(r"\s+", " ", stripped) if (" " in stripped or "\n" in stripped or "\t" in stripped) else stripped
                                if 2 <= len(norm_p) <= 12 and not _PHRASE_SKIP_RE.match(norm_p):
                                    total_short_phrases += 1
                                    phrase_counts[norm_p] += 1
                                    evs = phrase_evidences[norm_p]
                                    if len(evs) < 5:
                                        mi_now = (ts % 3600) // 60
                                        evs.append({
                                            "date": f"{day_str[5:]} {hr:02d}:{mi_now:02d}",
                                            "chat_name": _dname(chat),
                                            "text": stripped[:60],
                                        })

                            # 微信小黄脸 & Unicode Emoji（仅统计“我”发出的情绪表情）
                            got_em = False
                            if "[" in stripped:
                                for fm in _FACE_TOKEN_RE.findall(stripped):
                                    if fm in _WX_FACE_VALID:
                                        wx_face_counts[fm] += 1
                                        wx_face_days[fm].append(day_str)
                                        got_em = True
                            if not stripped.isascii():
                                for um in _UNICODE_EMOJI_RE.findall(stripped):
                                    unicode_counts[um] += 1
                                    got_em = True
                            if got_em:
                                emoji_by_hour[hr] += 1
                                emoji_by_wd_hr[wd][hr] += 1
                                emoji_days_set.add(day_str)
                        else:
                            other_chars += len(stripped)
        except sqlite3.Error as e:
            log.detailed("stats", f"[wrapped] 分片扫描跳过 {db.name}: {e}")
        finally:
            conn.close()

    # ── 私聊时间线二次计算：谁先开口、回复速度、往返回合、月度连聊分 ──
    for chat, seq in dm_timeline.items():
        if not seq:
            continue
        seq.sort(key=lambda x: x[0])
        prev_ts, prev_me = seq[0]
        if prev_me:
            dm_me_start[chat] += 1
        else:
            dm_other_start[chat] += 1

        for ts, is_me in seq[1:]:
            gap = ts - prev_ts
            # 超过 2 小时静默视为新的一轮对话开口
            if gap >= 7200:
                if is_me:
                    dm_me_start[chat] += 1
                else:
                    dm_other_start[chat] += 1
            elif is_me != prev_me:
                dm_turns[chat] += 1
                mon = _local_parts(ts)[2]
                if chat in monthly_dm[mon]:
                    monthly_dm[mon][chat]["turns"] += 1
                # 记录“我回复对方”的响应耗时（过滤 >12h 的隔夜情况）
                if is_me and not prev_me and 0 <= gap <= 43200:
                    dm_reply_secs[chat].append(gap)
                    all_reply_secs.append(gap)
                    if chat in monthly_dm[mon]:
                        monthly_dm[mon][chat]["reply_secs"].append(gap)
                    if chat not in dm_fastest or gap < dm_fastest[chat]:
                        dm_fastest[chat] = gap
                    if chat not in dm_slowest or gap > dm_slowest[chat]:
                        dm_slowest[chat] = gap
                    if global_fastest is None or gap < global_fastest[0]:
                        global_fastest = (gap, chat)
                # 最长等待记录（超过 12h 仍接话也单独记录跨天延迟，让塔台日志更有趣）
                if is_me and not prev_me and gap > 0:
                    if global_slowest is None or gap > global_slowest[0]:
                        global_slowest = (gap, chat)
            prev_ts, prev_me = ts, is_me

    # ── 组装第 1 幕：年度序章 ──
    total_all = sent_total + recv_total
    active_days = len(active_days_set)
    streak_global = _longest_streak_days(active_days_set)

    top_dm_wxid = max(
        (set(dm_sent.keys()) | set(dm_recv.keys())),
        key=lambda u: dm_sent[u] + dm_recv[u],
        default="",
    )
    top_grp_wxid = group_me.most_common(1)[0][0] if group_me else (
        group_total.most_common(1)[0][0] if group_total else ""
    )
    top_phrase = phrase_counts.most_common(1)[0] if phrase_counts else ("", 0)

    # 最疯的一天
    busiest_day_str = by_day_total.most_common(1)[0][0] if by_day_total else ""
    busiest_cnt = by_day_total[busiest_day_str] if busiest_day_str else 0
    avg_daily_all = (total_all / active_days) if active_days else 0.0
    busiest_info: dict[str, Any] = {
        "date": busiest_day_str,
        "weekday": _WEEKDAY_CN[_dt.date.fromisoformat(busiest_day_str).weekday()] if busiest_day_str else "",
        "count": busiest_cnt,
        "multiple": round(busiest_cnt / avg_daily_all, 1) if avg_daily_all else 0.0,
        "share_pct": round(busiest_cnt / total_all * 100, 1) if total_all else 0.0,
        "top_chat": None,
        "first": None,
        "last": None,
        "span_text": "",
    }
    if busiest_day_str:
        bchats = by_day_chat.get(busiest_day_str)
        if bchats:
            bu, bc = bchats.most_common(1)[0]
            busiest_info["top_chat"] = {"wxid": bu, "name": _dname(bu), "count": bc}
        bf = by_day_first.get(busiest_day_str)
        bl = by_day_last.get(busiest_day_str)
        if bf:
            busiest_info["first"] = {
                "time": time.strftime("%H:%M", time.localtime(bf[0])),
                "who": bf[1],
                "text": bf[2],
            }
        if bl:
            busiest_info["last"] = {
                "time": time.strftime("%H:%M", time.localtime(bl[0])),
                "who": bl[1],
                "text": bl[2],
            }
        if bf and bl and bl[0] >= bf[0]:
            busiest_info["span_text"] = _fmt_dur_cn(bl[0] - bf[0])

    overview = {
        "total": total_all,
        "sent_total": sent_total,
        "recv_total": recv_total,
        "sent_daily_avg": round(sent_total / active_days, 1) if active_days else 0.0,
        "daily_avg": round(total_all / active_days, 1) if active_days else 0.0,
        "sent_people_count": len(sent_people),
        "active_days": active_days,
        "longest_streak": streak_global,
        "media_count": media_count,
        "sticker_count": sticker_count,
        "top_contact": {
            "wxid": top_dm_wxid,
            "name": _dname(top_dm_wxid),
            "total": dm_sent[top_dm_wxid] + dm_recv[top_dm_wxid],
            "sent": dm_sent[top_dm_wxid],
            "recv": dm_recv[top_dm_wxid],
        } if top_dm_wxid else None,
        "top_group": {
            "wxid": top_grp_wxid,
            "name": _dname(top_grp_wxid),
            "me_count": group_me[top_grp_wxid],
            "total": group_total[top_grp_wxid],
        } if top_grp_wxid else None,
        "top_phrase": {"word": top_phrase[0], "count": top_phrase[1]} if top_phrase[0] else None,
        "busiest_day": busiest_info,
        "first_msg": {
            "time": _fmt_md_hm(first_msg[0]),
            "chat_name": _dname(first_msg[1]),
        } if first_msg else None,
        "last_msg": {
            "time": _fmt_md_hm(last_msg[0]),
            "chat_name": _dname(last_msg[1]),
        } if last_msg else None,
    }

    # ── 组装第 2 幕：昼夜电台 ──
    by_hour = [sum(weekday_hours[w][h] for w in range(7)) for h in range(24)]
    by_wd = [sum(weekday_hours[w]) for w in range(7)]
    peak_hr = by_hour.index(max(by_hour)) if any(by_hour) else 14
    peak_wd = by_wd.index(max(by_wd)) if any(by_wd) else 4
    quiet_hr = min(range(24), key=lambda h: by_hour[h]) if any(by_hour) else 4

    late_total = sum(by_hour[0:6])
    night_total = sum(by_hour[18:24]) + late_total
    late_ratio = round(late_total / total_all * 100, 1) if total_all else 0.0
    night_ratio = round(night_total / total_all * 100, 1) if total_all else 0.0
    workday_avg = round(sum(by_wd[:5]) / 5, 1)
    weekend_avg = round(sum(by_wd[5:]) / 2, 1)
    ww_ratio = round(workday_avg / weekend_avg, 2) if weekend_avg > 0 else 1.0

    # 守夜人（凌晨 0~6 点陪聊最多）
    night_dm_all = Counter()
    for u in set(night_chat_me.keys()) | set(night_chat_other.keys()):
        night_dm_all[u] = night_chat_me[u] + night_chat_other[u]
    night_dm_sum = sum(night_dm_all.values()) or 1
    night_companion = None
    if night_dm_all:
        nu, ncnt = night_dm_all.most_common(1)[0]
        nl = night_latest.get(nu)
        night_companion = {
            "wxid": nu,
            "name": _dname(nu),
            "total": ncnt,
            "me_count": night_chat_me[nu],
            "other_count": night_chat_other[nu],
            "share_pct": round(ncnt / night_dm_sum * 100, 1),
            "latest_time": _fmt_md_hm(nl[0]) if nl else "",
            "latest_text": nl[1] if nl else "",
        }

    schedule = {
        "weekday_hours": weekday_hours,
        "by_hour": by_hour,
        "by_weekday": by_wd,
        "peak_hour": peak_hr,
        "peak_weekday": peak_wd,
        "peak_weekday_cn": _WEEKDAY_CN[peak_wd],
        "quietest_hour": {"hour": quiet_hr, "count": by_hour[quiet_hr]},
        "late_night_count": late_total,
        "late_night_ratio": late_ratio,
        "night_ratio": night_ratio,
        "workday_avg": workday_avg,
        "weekend_avg": weekend_avg,
        "workday_weekend_ratio": ww_ratio,
        "persona": _time_persona(peak_hr, late_ratio, night_ratio),
        "night_companion": night_companion,
    }

    # ── 组装第 3 幕：敲字键盘 & 磁带留言机 ──
    letter_keys = {k: key_counts.get(k, 0) for k in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
    special_keys = {
        "SPACE": key_counts.get("SPACE", 0),
        "ENTER": key_counts.get("ENTER", 0),
    }
    total_keystrokes = sum(letter_keys.values()) + sum(special_keys.values())
    top_keys = sorted(
        list(letter_keys.items()) + [("SPACE", special_keys["SPACE"])],
        key=lambda x: -x[1],
    )[:3]

    most_called = None
    if call_partner_cnt:
        cu, ccnt = call_partner_cnt.most_common(1)[0]
        most_called = {
            "wxid": cu,
            "name": _dname(cu),
            "count": ccnt,
            "duration_sec": call_partner_sec[cu],
            "duration_text": _fmt_dur_cn(call_partner_sec[cu]),
        }
    most_voice_to = None
    if voice_to_cnt:
        vu, vc = voice_to_cnt.most_common(1)[0]
        most_voice_to = {"wxid": vu, "name": _dname(vu), "count": vc}
    most_voice_from = None
    if voice_from_cnt:
        vu, vc = voice_from_cnt.most_common(1)[0]
        most_voice_from = {"wxid": vu, "name": _dname(vu), "count": vc}

    typing = {
        "me_chars": me_chars,
        "other_chars": other_chars,
        "metaphor": _book_metaphor(me_chars),
        "received_metaphor": _book_metaphor(other_chars),
        "total_keystrokes": total_keystrokes,
        "key_counts": {**letter_keys, **special_keys},
        "top_keys": [{"key": ("空格" if k == "SPACE" else k), "raw": k, "count": v} for k, v in top_keys],
        "voice_call": {
            "voice_sent_count": voice_sent_cnt,
            "voice_sent_sec": voice_sent_sec,
            "voice_sent_text": _fmt_dur_cn(voice_sent_sec),
            "voice_recv_count": voice_recv_cnt,
            "voice_recv_sec": voice_recv_sec,
            "voice_recv_text": _fmt_dur_cn(voice_recv_sec),
            "longest_voice": longest_voice,
            "call_total": call_total,
            "call_video": call_video,
            "call_audio": call_audio,
            "call_dur_sec": call_dur_sec,
            "call_dur_hms": f"{call_dur_sec // 3600}:{(call_dur_sec % 3600) // 60:02d}:{call_dur_sec % 60:02d}",
            "most_called": most_called,
            "most_voice_to": most_voice_to,
            "most_voice_from": most_voice_from,
        },
    }

    # ── 组装第 4 幕：关系航线登机牌（WX AIR）──
    all_dm_users = list(set(dm_sent.keys()) | set(dm_recv.keys()))
    all_dm_users.sort(key=lambda u: -(dm_sent[u] + dm_recv[u]))

    top_routes = [
        {
            "wxid": u,
            "name": _dname(u),
            "sent": dm_sent[u],
            "recv": dm_recv[u],
            "total": dm_sent[u] + dm_recv[u],
        }
        for u in all_dm_users[:10]
    ]

    boarding_pass = None
    if all_dm_users:
        bp_u = all_dm_users[0]
        bp_streak = _longest_streak_days(dm_days[bp_u])
        bp_gate = dm_hours[bp_u].most_common(1)[0][0] if dm_hours[bp_u] else 20
        bp_rsecs = dm_reply_secs.get(bp_u) or []
        bp_avg = (sum(bp_rsecs) / len(bp_rsecs)) if bp_rsecs else 0
        boarding_pass = {
            "wxid": bp_u,
            "name": _dname(bp_u),
            "flight_no": f"WX-{max(1000, dm_turns[bp_u])}",
            "gate": f"{bp_gate:02d}:00",
            "streak_days": bp_streak["days"],
            "turns": dm_turns[bp_u],
            "sent": dm_sent[bp_u],
            "recv": dm_recv[bp_u],
            "total": dm_sent[bp_u] + dm_recv[bp_u],
            "avg_reply_sec": round(bp_avg),
            "avg_reply_text": _fmt_dur_cn(bp_avg) if bp_rsecs else "秒回达人",
            "fastest_text": _fmt_dur_cn(dm_fastest.get(bp_u, 0)),
            "slowest_text": _fmt_dur_cn(dm_slowest.get(bp_u, 0)),
        }

    # 回复速度分位数
    all_reply_secs.sort()
    n_rep = len(all_reply_secs)
    p50_sec = all_reply_secs[n_rep // 2] if n_rep else 0
    p90_sec = all_reply_secs[min(n_rep - 1, int(n_rep * 0.9))] if n_rep else 0

    me_starts_sum = sum(dm_me_start.values())
    other_starts_sum = sum(dm_other_start.values())
    total_sessions_sum = me_starts_sum + other_starts_sum

    # 寻找最势均力敌的好友（双方发消息都 >=20 且最接近 1:1）
    mutual_best = None
    best_bal_score = -1.0
    for u in all_dm_users[:30]:
        s_c, r_c = dm_sent[u], dm_recv[u]
        if s_c >= 15 and r_c >= 15:
            ratio = min(s_c, r_c) / max(s_c, r_c)
            score = ratio * math.log10(s_c + r_c)
            if score > best_bal_score:
                best_bal_score = score
                mutual_best = {
                    "wxid": u,
                    "name": _dname(u),
                    "me": s_c,
                    "other": r_c,
                    "ratio": round(ratio, 2),
                }

    airline = {
        "route_count": len(all_dm_users),
        "total_replies": n_rep,
        "boarding_pass": boarding_pass,
        "top_routes": top_routes,
        "initiator": {
            "total_sessions": total_sessions_sum,
            "me_first": me_starts_sum,
            "other_first": other_starts_sum,
            "me_first_pct": round(me_starts_sum / total_sessions_sum * 100, 1) if total_sessions_sum else 50.0,
            "most_i_start": [
                {"wxid": u, "name": _dname(u), "count": c}
                for u, c in dm_me_start.most_common(3)
            ],
            "most_they_start": [
                {"wxid": u, "name": _dname(u), "count": c}
                for u, c in dm_other_start.most_common(3)
            ],
            "mutual_best": mutual_best,
        },
        "reply_speed": {
            "p50_sec": p50_sec,
            "p50_text": _fmt_dur_cn(p50_sec),
            "p90_sec": p90_sec,
            "p90_text": _fmt_dur_cn(p90_sec),
            "fastest": {
                "wxid": global_fastest[1],
                "name": _dname(global_fastest[1]),
                "sec": global_fastest[0],
                "text": _fmt_dur_cn(global_fastest[0]),
            } if global_fastest else None,
            "slowest": {
                "wxid": global_slowest[1],
                "name": _dname(global_slowest[1]),
                "sec": global_slowest[0],
                "text": _fmt_dur_cn(global_slowest[0]),
            } if global_slowest else None,
        },
    }

    # ── 组装第 5 幕：十二个月陪伴墙 ──
    tape_palette = (
        "#d4684e", "#5b82c4", "#45a674", "#c9963e", "#876ac4", "#4296b5",
        "#c85a7d", "#4f7ec9", "#5ca163", "#c97d42", "#8e6cc0", "#4b8ec2",
    )
    monthly_list = []
    mvp_counter: Counter = Counter()
    for m in range(1, 13):
        bucket = monthly_dm[m]
        dim_days = calendar.monthrange(year, m)[1]
        if not bucket:
            monthly_list.append({
                "month": m,
                "wxid": "",
                "name": "",
                "total": 0,
                "turns": 0,
                "active_days": 0,
                "score": 0,
                "dims": {"interaction": 0, "speed": 0, "streak": 0, "coverage": 0},
                "tape": tape_palette[m - 1],
            })
            continue
        best_u, info = max(bucket.items(), key=lambda kv: (kv[1]["total"], len(kv[1]["days"])))
        mvp_counter[best_u] += 1
        m_days = len(info["days"])
        m_streak = _longest_streak_days(info["days"])["days"]
        rlist = info["reply_secs"]
        med_r = sorted(rlist)[len(rlist) // 2] if rlist else 600
        # 4 维直观评分（0~100）
        s_inter = min(100, round(math.log10(max(1, info["turns"] + 1)) / 3.0 * 100))
        s_speed = min(100, max(20, round(100 - min(med_r, 3600) / 45)))
        s_streak = min(100, round(m_streak / max(1, dim_days * 0.5) * 100))
        s_cov = min(100, round(m_days / dim_days * 100))
        total_score = round((s_inter * 0.35 + s_speed * 0.2 + s_streak * 0.2 + s_cov * 0.25), 1)
        monthly_list.append({
            "month": m,
            "wxid": best_u,
            "name": _dname(best_u),
            "total": info["total"],
            "turns": info["turns"],
            "active_days": m_days,
            "score": total_score,
            "dims": {
                "interaction": s_inter,
                "speed": s_speed,
                "streak": s_streak,
                "coverage": s_cov,
            },
            "tape": tape_palette[m - 1],
        })

    mvp_star = None
    if mvp_counter:
        mu, mm = mvp_counter.most_common(1)[0]
        mvp_star = {"wxid": mu, "name": _dname(mu), "months": mm}

    monthly_companions = {
        "months": monthly_list,
        "active_months": sum(1 for x in monthly_list if x["total"] > 0),
        "mvp": mvp_star,
    }

    # ── 组装第 6 幕：年度口头禅词典 & 表情宇宙 ──
    dict_entries = []
    for word, cnt in phrase_counts.most_common(32):
        avg_days = round(max(1, active_days) / cnt, 1) if cnt > 0 else 0.0
        dict_entries.append({
            "word": word,
            "count": cnt,
            "char_len": len(word),
            "avg_days": avg_days,
            "share_pct": round(cnt / total_short_phrases * 100, 1) if total_short_phrases else 0.0,
            "evidences": phrase_evidences.get(word, [])[:5],
        })

    dictionary = {
        "total_phrases": total_short_phrases,
        "unique_phrases": len(phrase_counts),
        "entries": dict_entries,
    }

    # 表情新鲜度与沉睡回温统计
    wx_faces_top = []
    revived_faces = []
    for fname, cnt in wx_face_counts.most_common(20):
        fdays = sorted(set(wx_face_days.get(fname) or []))
        max_gap = 0
        if len(fdays) >= 2:
            ds = [_dt.date.fromisoformat(x) for x in fdays]
            for i in range(1, len(ds)):
                g = (ds[i] - ds[i - 1]).days
                if g > max_gap:
                    max_gap = g
        item = {
            "name": fname,
            "count": cnt,
            "first_day": fdays[0] if fdays else "",
            "last_day": fdays[-1] if fdays else "",
            "max_gap_days": max_gap,
        }
        wx_faces_top.append(item)
        if max_gap >= 45:
            revived_faces.append(item)
    revived_faces.sort(key=lambda x: -x["max_gap_days"])

    # 斗图峰值（星期 × 小时）
    best_em_wd, best_em_hr, best_em_val = 2, 15, 0
    for w in range(7):
        for h in range(24):
            if emoji_by_wd_hr[w][h] > best_em_val:
                best_em_val = emoji_by_wd_hr[w][h]
                best_em_wd, best_em_hr = w, h

    top_sticker_partner = None
    if sticker_partner_cnt:
        su, sc = sticker_partner_cnt.most_common(1)[0]
        top_sticker_partner = {"wxid": su, "name": _dname(su), "count": sc}

    emoji_total_all = sticker_count + sum(wx_face_counts.values()) + sum(unicode_counts.values())
    emoji_active_n = len(emoji_days_set)
    emoji_universe = {
        "total": emoji_total_all,
        "sticker_total": sticker_count,
        "wx_face_total": sum(wx_face_counts.values()),
        "unicode_total": sum(unicode_counts.values()),
        "unique_wx_faces": len(wx_face_counts),
        "unique_unicode": len(unicode_counts),
        "active_days": emoji_active_n,
        "daily_avg": round(emoji_total_all / emoji_active_n, 1) if emoji_active_n else 0.0,
        "peak_weekday_cn": _WEEKDAY_CN[best_em_wd],
        "peak_hour": best_em_hr,
        "by_hour": emoji_by_hour,
        "wx_faces_top": wx_faces_top[:16],
        "unicode_top": [{"emoji": e, "count": c} for e, c in unicode_counts.most_common(12)],
        "revived_faces": revived_faces[:6],
        "top_sticker_partner": top_sticker_partner,
    }

    # ── 组装第 5 幕：相逢与告别（年度社交版图变迁） ──
    owners_all = set(self_ids) | ({my_base} if my_base else set()) | {account}
    social_changes = _build_social_changes(
        acc=acc,
        account=account,
        year=year,
        t_start=t_start,
        t_end=t_end,
        by_shard=by_shard,
        owners=owners_all,
        dname_fn=_dname,
        dm_sent=dm_sent,
        dm_recv=dm_recv,
        dm_days=dm_days,
        group_total=group_total,
        group_me=group_me,
        dm_add_sys_ts=dm_add_sys_ts,
        dm_peer_del_ts=dm_peer_del_ts,
        dm_peer_blk_ts=dm_peer_blk_ts,
        grp_create_ts=grp_create_ts,
        grp_join_ts=grp_join_ts,
        grp_invite_ts=grp_invite_ts,
    )

    return {
        "version": _WRAPPED_VERSION,
        "year": year,
        "overview": overview,
        "schedule": schedule,
        "typing": typing,
        "airline": airline,
        "social_changes": social_changes,
        "monthly_companions": monthly_companions,
        "dictionary": dictionary,
        "emoji_universe": emoji_universe,
    }


def _cache_valid(cached_sig: Any, sig: Any, year: int, generated_at: float) -> bool:
    """判断缓存是否有效：签名一致、往年封存、或当年在防抖窗口内（避免实时同步频繁击穿）。"""
    if _stats._sig_equal(cached_sig, sig):
        return True
    cur_year = _dt.date.today().year
    if year < cur_year:
        return True
    if generated_at and (time.time() - generated_at) < _SOFT_CACHE_TTL_SEC:
        return True
    return False


def get_wrapped_data(account: str, year: int, force: bool = False) -> dict[str, Any]:
    """获取指定账号指定年份的七幕深度年度数据（带内存+磁盘文件签名缓存与防抖）。"""
    year = int(year)
    sig = _stats.signature(account)
    key = (account, year)
    if not force and sig is not None:
        with _LOCK:
            hit = _MEM_CACHE.get(key)
            if hit is not None and _cache_valid(hit[0], sig, year, hit[1]):
                return hit[2]
        cf = _wrapped_cache_file(account, year)
        if cf is not None and cf.is_file():
            try:
                raw = json.loads(cf.read_text(encoding="utf-8"))
                gen_at = float(raw.get("generated_at") or 0.0)
                if (
                    raw.get("version") == _WRAPPED_VERSION
                    and _cache_valid(raw.get("sig"), sig, year, gen_at)
                    and isinstance(raw.get("data"), dict)
                ):
                    with _LOCK:
                        _MEM_CACHE[key] = (sig, gen_at or time.time(), raw["data"])
                    return raw["data"]
            except (OSError, ValueError):
                pass

    t0 = time.perf_counter()
    data = _compute_wrapped_raw(account, year)
    now_ts = time.time()
    ms = int((time.perf_counter() - t0) * 1000)
    log.detailed("stats", f"[wrapped] 计算完成 account={account} year={year} 耗时 {ms}ms")

    cf = _wrapped_cache_file(account, year)
    if cf is not None and sig is not None:
        try:
            cf.write_text(
                json.dumps(
                    {"version": _WRAPPED_VERSION, "sig": list(sig), "generated_at": now_ts, "data": data},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
    if sig is not None:
        with _LOCK:
            _MEM_CACHE[key] = (sig, now_ts, data)
    return data
