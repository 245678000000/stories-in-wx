"""微信本地聊天记录与朋友圈上下文提取器（纯本地只读查询）。

职责：
1. 读取指定联系人/群聊在目标时间段内的全量解密消息，计算精准统计摘要；
2. 结合「近期连续对话 + 历史时间锚点 + 关键词命中片段」三段采样，在可控
   字符预算内最大化还原真实语境与双方口癖；
3. 自动抽取真实问答对（Few-Shot）用于风格回复与角色模拟；
4. 可选联动该联系人的朋友圈（sns.db），让人物画像更立体。
"""
from __future__ import annotations

import re
import sqlite3
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from siwx import sns, validate
from siwx.api_chat import _contact_names, build_messages

_FACE_RE = re.compile(r"\[([^\[\]\n]{1,10})\]")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,6}|[a-zA-Z0-9]{3,16}")
_STOP_WORDS = frozenset({
    "什么", "怎么", "这个", "那个", "一下", "可以", "不是", "没有", "就是", "还是",
    "感觉", "时候", "现在", "知道", "觉得", "应该", "比较", "其实", "可能", "已经",
    "图片", "语音", "视频", "表情", "动画表情", "撤回", "系统", "消息", "我们", "你们",
    "他们", "自己", "因为", "所以", "但是", "如果", "然后", "而且", "或者", "确实",
    "一个", "一些", "这种", "那样", "这里", "那里", "为什么", "怎么样", "分析", "聊天",
    "记录", "内容", "帮我", "给我", "总结", "一下我俩", "我俩",
})


def _range_to_start_ts(range_key: str) -> int | None:
    """将时间范围标识转换为起始 Unix 秒。"""
    now = int(time.time())
    key = (range_key or "all").strip().lower()
    if key == "7d":
        return now - 7 * 86400
    if key == "30d":
        return now - 30 * 86400
    if key == "90d":
        return now - 90 * 86400
    if key == "180d":
        return now - 180 * 86400
    if key == "365d":
        return now - 365 * 86400
    if key == "thisyear":
        dt = datetime.now()
        return int(datetime(dt.year, 1, 1).timestamp())
    return None


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _fmt_day(ts: int) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _clean_line(text: str, limit: int = 240) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) > limit:
        return s[:limit] + "…"
    return s


def _is_system_type(type_name: Any) -> bool:
    t = str(type_name or "")
    return t == "系统" or t.startswith("系统")


def _is_text_type(type_name: Any) -> bool:
    t = str(type_name or "")
    return t == "文本" or t.startswith("文本")


def _is_meaningful_msg(m: dict[str, Any]) -> bool:
    """过滤纯空白或系统噪声，保留真实表达。"""
    if _is_system_type(m.get("typeName")):
        return False
    c = (m.get("content") or "").strip()
    return bool(c)


def _extract_query_terms(query: str) -> list[str]:
    """从用户的提问中提取可用于在全量历史里定位相关对话的关键词。"""
    if not query:
        return []
    terms = []
    for tok in _TOKEN_RE.findall(query):
        low = tok.lower()
        if low in _STOP_WORDS or len(low) < 2:
            continue
        if low not in terms:
            terms.append(low)
    return terms[:8]


def _compute_stats(msgs: list[dict[str, Any]], is_group: bool) -> dict[str, Any]:
    """在全量消息上统计关系量化指标，不受采样截断影响。"""
    total = len(msgs)
    if total == 0:
        return {
            "total": 0, "me_count": 0, "other_count": 0,
            "me_ratio": 0, "active_days": 0,
            "first_date": "", "last_date": "",
            "peak_hours": "", "top_faces": [],
            "me_avg_len": 0, "other_avg_len": 0,
            "top_senders": [],
        }

    me_count = 0
    other_count = 0
    me_chars = 0
    me_text_n = 0
    other_chars = 0
    other_text_n = 0
    days: set[str] = set()
    hours = Counter()
    faces = Counter()
    senders = Counter()
    first_ts = 0
    last_ts = 0

    for m in msgs:
        ts = int(m.get("createTime") or 0)
        if ts:
            if not first_ts or ts < first_ts:
                first_ts = ts
            if ts > last_ts:
                last_ts = ts
            try:
                dt = datetime.fromtimestamp(ts)
                days.add(dt.strftime("%Y-%m-%d"))
                hours[dt.hour] += 1
            except (OSError, OverflowError, ValueError):
                pass

        is_me = bool(m.get("isSend"))
        content = str(m.get("content") or "").strip()
        is_text = _is_text_type(m.get("typeName")) and bool(content)

        if is_me:
            me_count += 1
            if is_text:
                me_chars += len(content)
                me_text_n += 1
        else:
            other_count += 1
            if is_text:
                other_chars += len(content)
                other_text_n += 1
            if is_group:
                sn = str(m.get("senderDisplayName") or "").strip()
                if sn:
                    senders[sn] += 1

        if content:
            for fc in _FACE_RE.findall(content):
                if fc not in ("图片", "语音", "视频", "动画表情", "文件", "链接", "聊天记录", "位置", "通话", "名片"):
                    faces[f"[{fc}]"] += 1

    peak_list = [f"{h:02d}:00" for h, _ in hours.most_common(3)]
    return {
        "total": total,
        "me_count": me_count,
        "other_count": other_count,
        "me_ratio": round(me_count * 100 / total, 1) if total else 0,
        "active_days": len(days),
        "first_date": _fmt_day(first_ts),
        "last_date": _fmt_day(last_ts),
        "peak_hours": " / ".join(peak_list),
        "top_faces": [k for k, _ in faces.most_common(8)],
        "me_avg_len": round(me_chars / me_text_n, 1) if me_text_n else 0,
        "other_avg_len": round(other_chars / other_text_n, 1) if other_text_n else 0,
        "top_senders": [{"name": k, "count": v} for k, v in senders.most_common(6)],
    }


def _format_msg_row(m: dict[str, Any], other_display: str, is_group: bool) -> str:
    ts = _fmt_ts(int(m.get("createTime") or 0))
    if m.get("isSend"):
        who = "我"
    elif is_group:
        who = str(m.get("senderDisplayName") or "群成员").strip()
    else:
        who = other_display or "对方"
    content = _clean_line(str(m.get("content") or ""))
    return f"[{ts}] {who}: {content}"


def _sample_messages(
    msgs: list[dict[str, Any]],
    other_display: str,
    is_group: bool,
    focus_query: str = "",
    max_chars: int = 18000,
) -> tuple[str, int]:
    """三段式采样：关键词相关片段 + 历史均匀锚点 + 近期连续对话。"""
    valid = [m for m in msgs if _is_meaningful_msg(m)]
    if not valid:
        return "（该时间范围内暂无可读取的文本/对话消息）", 0

    sections: list[tuple[str, list[int]]] = []
    used_indices: set[int] = set()

    # 1. 关键词相关片段（若用户问到特定人名/事件/话题）
    terms = _extract_query_terms(focus_query)
    if terms and len(valid) > 120:
        hit_idxs: list[int] = []
        for idx, m in enumerate(valid):
            c = str(m.get("content") or "").lower()
            if any(t in c for t in terms):
                for j in range(max(0, idx - 1), min(len(valid), idx + 3)):
                    if j not in used_indices:
                        hit_idxs.append(j)
                        used_indices.add(j)
                if len(hit_idxs) >= 36:
                    break
        if hit_idxs:
            sections.append(("与当前问题相关的历史片段", sorted(hit_idxs)))

    # 2. 近期连续对话（取最近 100 条，完整还原最新关系状态）
    recent_start = max(0, len(valid) - 100)
    recent_idxs = [i for i in range(recent_start, len(valid)) if i not in used_indices]
    used_indices.update(recent_idxs)

    # 3. 若历史更长，在早期与中期按时间均匀抽 6 个切片（每个切片 8 条连续对话）
    anchor_idxs: list[int] = []
    if recent_start > 40:
        slices = 6
        step = max(1, recent_start // slices)
        for s in range(slices):
            start = min(recent_start - 1, s * step)
            for j in range(start, min(recent_start, start + 8)):
                if j not in used_indices:
                    anchor_idxs.append(j)
                    used_indices.add(j)

    if anchor_idxs:
        sections.append(("历史阶段代表性对话切片", sorted(anchor_idxs)))
    if recent_idxs:
        sections.append(("近期连续对话记录", sorted(recent_idxs)))

    # 按字符预算拼装，优先保证「关键词片段」与「近期连续对话」完整
    out_blocks: list[str] = []
    used_chars = 0
    sampled_count = 0

    for title, idxs in sections:
        lines = [f"### {title}"]
        prev_idx = -10
        for i in idxs:
            if prev_idx >= 0 and i - prev_idx > 1:
                lines.append("...")
            line = _format_msg_row(valid[i], other_display, is_group)
            if used_chars + len(line) + 2 > max_chars:
                break
            lines.append(line)
            used_chars += len(line) + 1
            sampled_count += 1
            prev_idx = i
        if len(lines) > 1:
            out_blocks.append("\n".join(lines))
        if used_chars >= max_chars:
            break

    return "\n\n".join(out_blocks), sampled_count


def _extract_few_shot_pairs(
    msgs: list[dict[str, Any]],
    is_group: bool,
    limit: int = 12,
) -> list[dict[str, str]]:
    """抽取真实的「对方发言 → 我的回复」与「我发言 → 对方回复」短对话对，用于风格模仿。"""
    if is_group:
        return []
    text_msgs = [
        m for m in msgs
        if _is_text_type(m.get("typeName"))
        and 2 <= len(str(m.get("content") or "").strip()) <= 120
    ]
    if len(text_msgs) < 4:
        return []

    # 从最近 400 条纯文本中抽取间隔在 30 分钟内的自然回合
    window = text_msgs[-400:]
    pairs: list[dict[str, str]] = []
    i = len(window) - 2
    while i >= 0 and len(pairs) < limit:
        a = window[i]
        b = window[i + 1]
        ta = int(a.get("createTime") or 0)
        tb = int(b.get("createTime") or 0)
        if bool(a.get("isSend")) != bool(b.get("isSend")) and 0 <= (tb - ta) <= 1800:
            ca = _clean_line(str(a.get("content") or ""), 120)
            cb = _clean_line(str(b.get("content") or ""), 120)
            if not a.get("isSend") and b.get("isSend"):
                pairs.append({"other": ca, "me": cb, "direction": "other_to_me"})
            else:
                pairs.append({"me": ca, "other": cb, "direction": "me_to_other"})
            i -= 2
        else:
            i -= 1
    pairs.reverse()
    return pairs


def _load_contact_sns(acc_dir: Path, chat: str, start_ts: int | None, limit: int = 32) -> tuple[str, int]:
    """可选提取该联系人的朋友圈文本与动态卡片摘要。"""
    if chat.endswith("@chatroom"):
        return "", 0
    sns_db = acc_dir / "sns" / "sns.db"
    if not sns_db.is_file():
        return "", 0

    clean_acc = re.sub(r"_[0-9a-f]{4}$", "", acc_dir.name, flags=re.I)
    clean_chat = re.sub(r"_[0-9a-f]{4}$", "", chat, flags=re.I)
    target_set = {chat, clean_chat}
    if chat == acc_dir.name:
        target_set.add(clean_acc)

    lines: list[str] = []
    count = 0
    try:
        conn = sqlite3.connect(f"file:{sns_db}?mode=ro", uri=True, timeout=2.0)
        try:
            placeholders = ",".join("?" * len(target_set))
            sql = (
                f"SELECT tid, user_name, content FROM SnsTimeLine "
                f"WHERE user_name IN ({placeholders}) ORDER BY tid DESC LIMIT 200"
            )
            rows = conn.execute(sql, list(target_set)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return "", 0

    for tid, _un, raw in rows:
        feed = sns.parse_timeline(raw)
        if not feed:
            continue
        ts = int(feed.get("ts") or 0)
        if start_ts and ts and ts < start_ts:
            continue
        desc = _clean_line(str(feed.get("content_desc") or ""), 200)
        card = feed.get("card") or {}
        card_title = _clean_line(str(card.get("title") or ""), 80) if isinstance(card, dict) else ""
        loc = feed.get("location") or {}
        loc_name = str(loc.get("name") or "").strip() if isinstance(loc, dict) else ""
        media_n = len(feed.get("medias") or [])
        parts = []
        if desc:
            parts.append(desc)
        if card_title:
            parts.append(f"[分享: {card_title}]")
        if media_n:
            parts.append(f"({media_n}图/视频)")
        if loc_name:
            parts.append(f"@{loc_name}")
        if not parts:
            continue
        lines.append(f"- [{_fmt_ts(ts)}] {' '.join(parts)}")
        count += 1
        if count >= limit:
            break

    return "\n".join(lines), count


def build_contact_context(
    account: str,
    chat: str,
    range_key: str = "all",
    include_sns: bool = True,
    focus_query: str = "",
    max_chars: int = 18000,
) -> dict[str, Any]:
    """构建指定联系人的完整本地上下文包（统计 + 采样对话 + 朋友圈 + 风格样本对）。"""
    acc_dir = validate.account_dir(account)
    if acc_dir is None or not (acc_dir / "message").is_dir():
        raise ValueError(f"账号不存在或尚未解密: {account}")
    if not chat:
        raise ValueError("请先选择一个联系人或群聊")

    names = _contact_names(acc_dir)
    is_group = chat.endswith("@chatroom")
    display = names.get(chat) or chat
    clean_me = re.sub(r"_[0-9a-f]{4}$", "", account, flags=re.I)
    me_display = names.get(account) or names.get(clean_me) or "我"

    start_ts = _range_to_start_ts(range_key)
    msgs = build_messages(acc_dir, chat, start_ts=start_ts, account=account)
    # 融合本地离线语音转写文本：让 AI 聊天分析、人物档案与风格回复真正“听懂”语音
    try:
        from siwx import voice_stt
        vmap = voice_stt.load_chat_transcripts(account, chat)
        if vmap:
            for m in msgs:
                lid = int(m.get("localId") or m.get("id") or 0)
                ts_v = int(m.get("createTime") or 0)
                vtxt = vmap.get((lid, ts_v))
                if vtxt:
                    m["content"] = f"[语音转文字] {vtxt}"
                    m["typeName"] = "文本消息"
    except Exception:
        pass
    stats = _compute_stats(msgs, is_group=is_group)
    sample_text, sampled_count = _sample_messages(
        msgs, other_display=display, is_group=is_group,
        focus_query=focus_query, max_chars=max_chars,
    )
    few_shot_pairs = _extract_few_shot_pairs(msgs, is_group=is_group, limit=12)

    sns_text = ""
    sns_count = 0
    if include_sns and not is_group:
        sns_text, sns_count = _load_contact_sns(acc_dir, chat, start_ts=start_ts, limit=30)

    # 拼装供大模型阅读的清晰上下文摘要
    stat_lines = [
        f"对话对象：{display}（{'群聊' if is_group else '私聊'}，ID: {chat}）",
        f"我的称呼：{me_display}",
        f"统计时间范围：{stats['first_date'] or '未知'} 至 {stats['last_date'] or '未知'}（共活跃 {stats['active_days']} 天）",
        f"消息总量：{stats['total']} 条（我发 {stats['me_count']} 条 / 占 {stats['me_ratio']}%；对方发 {stats['other_count']} 条）",
        f"文字平均长度：我约 {stats['me_avg_len']} 字/条，对方约 {stats['other_avg_len']} 字/条",
    ]
    if stats["peak_hours"]:
        stat_lines.append(f"最常聊天时段：{stats['peak_hours']}")
    if stats["top_faces"]:
        stat_lines.append(f"高频微信表情：{' '.join(stats['top_faces'])}")
    if is_group and stats["top_senders"]:
        top_s = "、".join(f"{x['name']}({x['count']})" for x in stats["top_senders"])
        stat_lines.append(f"群内最活跃成员：{top_s}")

    bundle_parts = [
        "## 量化数据概览\n" + "\n".join(stat_lines),
        f"## 精选聊天记录样本（从 {stats['total']} 条中抽取 {sampled_count} 条）\n{sample_text}",
    ]
    if sns_text:
        bundle_parts.append(f"## TA 的朋友圈近期动态（共 {sns_count} 条）\n{sns_text}")

    return {
        "meta": {
            "account": account,
            "chat": chat,
            "display": display,
            "me_display": me_display,
            "is_group": is_group,
            "range_key": range_key,
            "sampled_count": sampled_count,
            "sns_count": sns_count,
        },
        "stats": stats,
        "sample_text": sample_text,
        "sns_text": sns_text,
        "few_shot_pairs": few_shot_pairs,
        "prompt_bundle": "\n\n".join(bundle_parts),
    }
