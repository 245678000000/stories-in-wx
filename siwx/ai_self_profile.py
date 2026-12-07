"""全量个人数字档案（「★ 我的总档案」）引擎。

架构设计（两层联动，兼顾全库精准与深度洞察）：
1. 第一层（本地全库硬统计）：
   直接复用 `stats.compute_stats(account)` 的日级全量缓存 + `sns.db`，毫秒级
   算出跨越年份、全库消息量、作息生物钟、Top 20 核心私聊人物圈（含跨年/
   活跃天数/近期活跃/朋友圈互动）与 Top 8 活跃群聊。
2. 第二层（三面镜子语境采样）：
   - 私聊切面：从 Top 14 核心好友抽取本人真实发言与代表往来；
   - 群聊切面：从 Top 5 活跃群聊抽取本人发言；
   - 朋友圈切面：读取本人跨年与近期朋友圈动态 + 互动铁粉；
   - 自动联动 `ai_profiles` 中已建立的单个好友档案。
3. 支持「全量重建」与「增量更新」（基于 `last_ts` 只抓新增消息融合演进，
   并自动留存历史版本快照供回看）。
4. 支持导出两类独立产物：
   - 精简纯文本 `ME.md`（给未来任何 AI 秒懂你的个人说明书）；
   - 精美单文件离线 HTML 传记（自带亮暗切换与目录锚点，双击浏览器即可优雅阅读）。
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from siwx import ai_profiles, annual, logger as log, paths, sns, stats, validate
from siwx.api_chat import _contact_meta_for, _contact_names, build_messages

_FACE_RE = re.compile(r"\[([^\[\]\n]{1,10})\]")
_IGNORE_FACES = frozenset({
    "图片", "语音", "视频", "动画表情", "文件", "链接", "聊天记录", "位置", "通话", "名片",
})
_MAX_VERSIONS = 12


def _self_dir(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号名: {account}")
    return paths.data_dir() / "ai_self_profiles" / account


def _current_file(account: str) -> Path:
    return _self_dir(account) / "current.json"


def _versions_dir(account: str) -> Path:
    return _self_dir(account) / "versions"


def _fmt_day(ts: int) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _fmt_dt(ts: int) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _clean_text(s: str, limit: int = 180) -> str:
    t = re.sub(r"\s+", " ", (s or "").strip())
    return (t[:limit] + "…") if len(t) > limit else t


def _norm_list(val: Any, limit: int = 16) -> list[str]:
    if isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip()]
    elif isinstance(val, str):
        items = [x.strip(" -•·") for x in re.split(r"[\n,，、;；]+", val) if x.strip(" -•·")]
    else:
        items = []
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out[:limit]


# ── 第一层：全库硬统计与增量状态探测 ─────────────────────────────

def _scan_my_sns_summary(account: str, acc_dir: Path, since_ts: int = 0) -> dict[str, Any]:
    """扫描本人朋友圈动态（全量/增量）与最常给我点赞评论的互动好友。"""
    sns_db = acc_dir / "sns" / "sns.db"
    if not sns_db.is_file():
        return {
            "total": 0, "new_count": 0, "by_year": {},
            "samples": [], "interactors": {}, "last_ts": 0,
        }

    owners = annual._owner_candidates(account)
    by_year: Counter[str] = Counter()
    interactors: Counter[str] = Counter()
    all_posts: list[dict[str, Any]] = []
    new_count = 0
    last_ts = 0

    try:
        conn = sqlite3.connect(f"file:{sns_db}?mode=ro", uri=True, timeout=3.0)
        try:
            marks = ",".join("?" * len(owners))
            rows = conn.execute(
                f"SELECT tid, user_name, content FROM SnsTimeLine "
                f"WHERE user_name IN ({marks}) ORDER BY tid DESC",
                list(owners),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        log.warn("ai", f"读取本人朋友圈失败: {e}")
        return {
            "total": 0, "new_count": 0, "by_year": {},
            "samples": [], "interactors": {}, "last_ts": 0,
        }

    for _tid, _un, raw in rows:
        feed = sns.parse_timeline(raw)
        if not feed:
            continue
        ts = int(feed.get("ts") or 0)
        if ts > last_ts:
            last_ts = ts
        if since_ts and ts > since_ts:
            new_count += 1
        yr = _fmt_day(ts)[:4]
        if yr:
            by_year[yr] += 1

        # 统计谁最常在我的朋友圈互动（点赞 + 评论）
        for lk in feed.get("likes") or []:
            u = str((lk or {}).get("username") or "").strip()
            if u and u not in owners:
                interactors[u] += 1
        for cm in feed.get("comments") or []:
            u = str((cm or {}).get("username") or "").strip()
            if u and u not in owners:
                interactors[u] += 2

        desc = _clean_text(str(feed.get("content_desc") or ""), 180)
        card = feed.get("card") or {}
        card_title = _clean_text(str(card.get("title") or ""), 70) if isinstance(card, dict) else ""
        loc = (feed.get("location") or {}).get("name") if isinstance(feed.get("location"), dict) else ""
        parts = []
        if desc:
            parts.append(desc)
        if card_title:
            parts.append(f"[分享:{card_title}]")
        if loc:
            parts.append(f"@{loc}")
        if parts:
            all_posts.append({
                "ts": ts,
                "date": _fmt_day(ts),
                "text": " ".join(parts),
            })

    # 抽样：若指定 since_ts 则聚焦新增；否则近期 25 条 + 早期跨年均匀 18 条
    if since_ts:
        picked = [p for p in all_posts if p["ts"] > since_ts][:35]
    else:
        recent = all_posts[:24]
        older = all_posts[24:]
        if len(older) > 18:
            step = max(1, len(older) // 18)
            older = [older[i] for i in range(0, len(older), step)][:18]
        picked = recent + older

    return {
        "total": len(rows),
        "new_count": new_count,
        "by_year": dict(sorted(by_year.items())),
        "samples": picked,
        "interactors": dict(interactors.most_common(30)),
        "last_ts": last_ts,
    }


def _top_groups_from_session(acc_dir: Path, names: dict[str, str], limit: int = 6) -> list[dict[str, Any]]:
    """从 session.db 快速找出最近最活跃且未折叠的群聊。"""
    sdb = acc_dir / "session" / "session.db"
    if not sdb.is_file():
        return []
    raw_groups: list[tuple[str, int]] = []
    try:
        conn = sqlite3.connect(f"file:{sdb}?mode=ro", uri=True, timeout=2.0)
        try:
            for un, ts in conn.execute(
                "SELECT username, sort_timestamp FROM SessionTable "
                "WHERE username LIKE '%@chatroom' ORDER BY sort_timestamp DESC LIMIT 40"
            ):
                un = (un or "").strip()
                if un:
                    raw_groups.append((un, int(ts or 0)))
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    meta = _contact_meta_for(acc_dir, [g[0] for g in raw_groups])
    # 优先选未折叠群聊（flag & 0x10000000 为折叠标志），不够再补折叠群
    normal = []
    folded = []
    for un, ts in raw_groups:
        m = meta.get(un)
        flag = 0
        if isinstance(m, (tuple, list)) and m:
            flag = int(m[0] or 0)
        elif isinstance(m, dict):
            flag = int(m.get("flag") or 0)
        is_folded = bool(flag & 0x10000000)
        item = {"username": un, "display": names.get(un) or un, "last_ts": ts}
        if is_folded:
            folded.append(item)
        else:
            normal.append(item)
    return (normal + folded)[:limit]


def get_self_overview(account: str) -> dict[str, Any]:
    """毫秒级返回当前账号全库概览 + 是否已建立总档案 + 距上次更新新增消息量。"""
    acc_dir = validate.account_dir(account)
    if acc_dir is None or not (acc_dir / "message").is_dir():
        raise ValueError(f"账号不存在或尚未解密: {account}")

    st = stats.compute_stats(account)
    names = _contact_names(acc_dir)
    clean_me = re.sub(r"_[0-9a-f]{4}$", "", account, flags=re.I)
    me_display = names.get(account) or names.get(clean_me) or clean_me or "我"

    cur = get_self_profile(account)
    last_ts = int((cur or {}).get("last_ts") or 0)
    by_day = st.get("by_day") or {}
    last_day = _fmt_day(last_ts) if last_ts else ""
    new_messages = 0
    if last_day:
        for d, bucket in by_day.items():
            if d > last_day:
                new_messages += int((bucket or {}).get("total") or 0)

    first_day = _fmt_day(int(st.get("ts_min") or 0))
    latest_day = _fmt_day(int(st.get("ts_max") or 0))
    years = sorted({d[:4] for d in by_day.keys() if len(d) >= 4})
    by_hour = st.get("by_hour") or [0] * 24
    total = int(st.get("total") or 0)
    night = sum(int(by_hour[h] or 0) for h in (23, 0, 1, 2, 3))
    night_ratio = round(night * 100 / total, 1) if total else 0.0
    top_hours = sorted(range(24), key=lambda h: by_hour[h], reverse=True)[:3]

    return {
        "account": account,
        "me_display": me_display,
        "has_profile": cur is not None,
        "profile": cur,
        "versions": list_self_versions(account),
        "live_stats": {
            "total_messages": total,
            "chat_count": int(st.get("chat_count") or 0),
            "dm_friends_count": len(st.get("by_chat") or {}),
            "active_days": len(by_day),
            "years_count": len(years),
            "years_span": f"{years[0]} ~ {years[-1]}" if years else f"{first_day[:4]}",
            "first_date": first_day,
            "last_date": latest_day,
            "latest_ts": int(st.get("ts_max") or 0),
            "night_owl_ratio": night_ratio,
            "peak_hours": " / ".join(f"{h:02d}:00" for h in top_hours if by_hour[h] > 0),
            "new_messages_since_last": new_messages,
        },
        "me_markdown": render_me_markdown(cur) if cur else "",
    }


def build_self_context(account: str, since_ts: int = 0) -> dict[str, Any]:
    """构建「★ 我的总档案」所需的全量硬统计 + 三面镜子语境采样包。"""
    acc_dir = validate.account_dir(account)
    if acc_dir is None or not (acc_dir / "message").is_dir():
        raise ValueError(f"账号不存在或尚未解密: {account}")

    st = stats.compute_stats(account)
    names = _contact_names(acc_dir)
    clean_me = re.sub(r"_[0-9a-f]{4}$", "", account, flags=re.I)
    me_display = names.get(account) or names.get(clean_me) or clean_me or "我"

    by_day = st.get("by_day") or {}
    by_chat_total = st.get("by_chat") or {}
    by_hour = st.get("by_hour") or [0] * 24
    total_all = int(st.get("total") or 0)
    ts_max = int(st.get("ts_max") or 0)
    years = sorted({d[:4] for d in by_day.keys() if len(d) >= 4})
    now_ts = int(time.time())
    day_90 = _fmt_day(now_ts - 90 * 86400)
    since_day = _fmt_day(since_ts) if since_ts else ""

    # 1. 利用日级缓存算出每位私聊好友的跨年、活跃天数、近期 90 天量、增量新消息量
    friend_days: dict[str, set[str]] = {}
    friend_years: dict[str, set[str]] = {}
    friend_recent: Counter[str] = Counter()
    friend_since: Counter[str] = Counter()
    year_totals: Counter[str] = Counter()
    new_total_since = 0

    for day, bucket in by_day.items():
        if not isinstance(bucket, dict):
            continue
        yr = day[:4]
        day_tot = int(bucket.get("total") or 0)
        if yr:
            year_totals[yr] += day_tot
        if since_day and day > since_day:
            new_total_since += day_tot
        for un, cnt in (bucket.get("by_chat") or {}).items():
            c = int(cnt or 0)
            if not c:
                continue
            friend_days.setdefault(un, set()).add(day)
            if yr:
                friend_years.setdefault(un, set()).add(yr)
            if day >= day_90:
                friend_recent[un] += c
            if since_day and day > since_day:
                friend_since[un] += c

    # 2. 扫描本人朋友圈 + 互动好友
    my_sns = _scan_my_sns_summary(account, acc_dir, since_ts=since_ts)
    sns_interactors = my_sns["interactors"]

    # 3. 合并选出 Top 20 核心人物圈（历史总榜 Top 16 + 近期 90 天 Top 8 + 增量最密 Top 6）
    ranked_all = [
        (x.get("wxid") or x.get("username") or "").strip()
        for x in (st.get("top_senders") or [])[:18]
        if isinstance(x, dict) and (x.get("wxid") or x.get("username"))
    ]
    if len(ranked_all) < 16:
        for un, _cnt in sorted(by_chat_total.items(), key=lambda kv: -int(kv[1] or 0)):
            if un and not un.endswith("@chatroom") and un not in ranked_all:
                ranked_all.append(un)
            if len(ranked_all) >= 18:
                break
    ranked_recent = [u for u, _ in friend_recent.most_common(8)]
    ranked_since = [u for u, _ in friend_since.most_common(6)] if since_ts else []
    cand_friends: list[str] = []
    for u in ranked_all + ranked_recent + ranked_since:
        if u and u not in cand_friends and not u.endswith("@chatroom"):
            cand_friends.append(u)
        if len(cand_friends) >= 20:
            break

    # 4. 下钻采样 Top 14 好友的真实对话（重点采集我自己的表达、互动比、深夜占比与语境）
    top_friends_meta: list[dict[str, Any]] = []
    dm_sample_blocks: list[str] = []
    my_faces: Counter[str] = Counter()
    my_text_chars = 0
    my_text_count = 0

    sample_limit = 14 if not since_ts else 10
    for idx, un in enumerate(cand_friends):
        disp = names.get(un) or un
        tot = int(by_chat_total.get(un) or 0)
        yrs = sorted(friend_years.get(un) or ())
        yr_span = f"{yrs[0]}~{yrs[-1]}" if len(yrs) >= 2 else (yrs[0] if yrs else "")
        info: dict[str, Any] = {
            "username": un,
            "display": disp,
            "total": tot,
            "active_days": len(friend_days.get(un) or ()),
            "years": yr_span,
            "recent_90d": int(friend_recent.get(un) or 0),
            "new_since": int(friend_since.get(un) or 0),
            "sns_interactions": int(sns_interactors.get(un) or 0),
            "me_ratio": 50.0,
            "night_ratio": 0.0,
        }

        if idx < sample_limit:
            try:
                msgs = build_messages(acc_dir, un, start_ts=(since_ts or None), account=account)
            except Exception:
                msgs = []
            if msgs:
                me_n = 0
                night_n = 0
                valid = []
                for m in msgs:
                    tname = str(m.get("typeName") or "")
                    if tname.startswith("系统"):
                        continue
                    content = str(m.get("content") or "").strip()
                    if not content:
                        continue
                    ts = int(m.get("createTime") or 0)
                    is_me = bool(m.get("isSend"))
                    if is_me:
                        me_n += 1
                        if tname.startswith("文本"):
                            my_text_chars += len(content)
                            my_text_count += 1
                        for fc in _FACE_RE.findall(content):
                            if fc not in _IGNORE_FACES:
                                my_faces[f"[{fc}]"] += 1
                    if ts:
                        try:
                            hr = datetime.fromtimestamp(ts).hour
                            if hr >= 23 or hr <= 3:
                                night_n += 1
                        except (OSError, OverflowError, ValueError):
                            pass
                    valid.append(m)

                if valid:
                    info["me_ratio"] = round(me_n * 100 / len(valid), 1)
                    info["night_ratio"] = round(night_n * 100 / len(valid), 1)
                    # 每个核心好友抽 10 条（前 6 位抽 14 条）：近期为主，兼顾中段
                    take = 14 if idx < 6 else 8
                    if len(valid) <= take:
                        picked = valid
                    else:
                        half = take // 2
                        mid_pos = max(0, len(valid) // 2 - half // 2)
                        picked = valid[mid_pos:mid_pos + half] + valid[-(take - half):]
                    lines = [
                        f"### 与「{disp}」(id={un}, 共{tot}条, 跨度{yr_span or '近期'}, 我发占{info['me_ratio']}%, 深夜占{info['night_ratio']}%)"
                    ]
                    for pm in picked:
                        who = "我" if pm.get("isSend") else disp
                        lines.append(f"[{_fmt_day(int(pm.get('createTime') or 0))}] {who}: {_clean_text(str(pm.get('content') or ''), 120)}")
                    dm_sample_blocks.append("\n".join(lines))

        top_friends_meta.append(info)

    # 5. 群聊切面：抽取 Top 5 活跃群里「我本人」的发言
    groups = _top_groups_from_session(acc_dir, names, limit=5)
    group_blocks: list[str] = []
    for g in groups:
        try:
            gmsgs = build_messages(acc_dir, g["username"], start_ts=(since_ts or None), account=account)
        except Exception:
            gmsgs = []
        my_g = [
            m for m in gmsgs
            if m.get("isSend") and str(m.get("typeName") or "").startswith("文本") and len(str(m.get("content") or "").strip()) >= 3
        ]
        if not my_g:
            continue
        picked = my_g[-10:]
        lines = [f"### 群聊「{g['display']}」(我共发言 {len(my_g)} 条)"]
        for pm in picked:
            lines.append(f"[{_fmt_day(int(pm.get('createTime') or 0))}] 我: {_clean_text(str(pm.get('content') or ''), 120)}")
        group_blocks.append("\n".join(lines))

    # 6. 联动已经为单个好友建好的档案摘要
    existing_profiles = ai_profiles.list_profiles(account)
    prof_lines = [
        f"- {p['display']} (id={p['username']}): 关系={p['relation'] or '未知'} | {p['summary']}"
        for p in existing_profiles[:15]
        if p.get("summary")
    ]

    # 7. 组装全量统计快照与上下文文本
    night = sum(int(by_hour[h] or 0) for h in (23, 0, 1, 2, 3))
    night_ratio = round(night * 100 / total_all, 1) if total_all else 0.0
    top_hours = sorted(range(24), key=lambda h: by_hour[h], reverse=True)[:3]
    peak_hours = " / ".join(f"{h:02d}:00" for h in top_hours if by_hour[h] > 0)
    my_avg_len = round(my_text_chars / my_text_count, 1) if my_text_count else 0.0

    snapshot = {
        "total_messages": total_all,
        "years_span": f"{years[0]} ~ {years[-1]}" if years else "",
        "years_count": len(years),
        "active_days": len(by_day),
        "dm_friends_count": len(by_chat_total),
        "my_sns_count": my_sns["total"],
        "peak_hours": peak_hours,
        "night_owl_ratio": night_ratio,
        "my_avg_len": my_avg_len,
        "top_emojis": [k for k, _ in my_faces.most_common(10)],
        "year_totals": dict(sorted(year_totals.items())),
        "top_friends": top_friends_meta[:18],
        "new_messages_count": new_total_since if since_ts else total_all,
        "new_sns_count": my_sns["new_count"] if since_ts else my_sns["total"],
    }

    # 拼装大模型上下文文本（严控字数在 ~20000 字内）
    overview_lines = [
        f"本人昵称：{me_display}（账号：{account}）",
        f"全库时间跨度：{snapshot['years_span']}（共 {snapshot['years_count']} 个年份，累计活跃 {snapshot['active_days']} 天）",
        f"全库消息总量：{total_all:,} 条（私聊过 {len(by_chat_total)} 位好友，全部会话 {st.get('chat_count', 0)} 个）",
        f"各年消息趋势：" + "、".join(f"{y}年:{c:,}" for y, c in sorted(year_totals.items())),
        f"我的作息生物钟：最活跃时段 {peak_hours}，深夜(23:00-03:00)消息占比 {night_ratio}%",
        f"我的发言特征：平均每句约 {my_avg_len} 字；高频表情：{' '.join(snapshot['top_emojis']) or '较少使用内置表情'}",
        f"本人朋友圈总量：{my_sns['total']} 条（按年：" + ("、".join(f"{y}:{c}" for y, c in my_sns['by_year'].items()) or "无") + "）",
    ]
    if since_ts:
        overview_lines.append(
            f"本次为【增量更新】：聚焦 {_fmt_dt(since_ts)} 之后新增的 {new_total_since:,} 条消息与 {my_sns['new_count']} 条新朋友圈。"
        )

    friend_table = [
        f"- {f['display']} (username={f['username']}): 共{f['total']}条, 活跃{f['active_days']}天, 跨度{f['years'] or '近期'}, "
        f"近90天{f['recent_90d']}条, 我发占{f['me_ratio']}%, 深夜占{f['night_ratio']}%, 朋友圈互动{f['sns_interactions']}次"
        for f in top_friends_meta
    ]

    sns_lines = [f"- [{p['date']}] {p['text']}" for p in my_sns["samples"][:36]]

    bundle_sections = [
        "## 一、全库量化大盘\n" + "\n".join(overview_lines),
        "## 二、核心私聊好友全景数据（Top 20，已排除公众号与系统号）\n" + "\n".join(friend_table),
    ]
    if prof_lines:
        bundle_sections.append("## 三、已建立的好友个人档案参考\n" + "\n".join(prof_lines))
    if dm_sample_blocks:
        dm_text = "\n\n".join(dm_sample_blocks)
        bundle_sections.append("## 四、私聊切面（我在不同好友面前的真实对话切片）\n" + dm_text[:11500])
    if group_blocks:
        grp_text = "\n\n".join(group_blocks)
        bundle_sections.append("## 五、群聊切面（我在公共群聊中的真实发言）\n" + grp_text[:3500])
    if sns_lines:
        bundle_sections.append("## 六、朋友圈切面（我本人对外展示的动态记录）\n" + "\n".join(sns_lines)[:4200])

    return {
        "account": account,
        "me_display": me_display,
        "last_ts": max(ts_max, my_sns["last_ts"], int(time.time())),
        "snapshot": snapshot,
        "prompt_bundle": "\n\n".join(bundle_sections),
    }


# ── 提示词构造（全量生成 / 增量融合 / 自由追问）────────────────────

_SELF_JSON_SCHEMA_SPEC = """
请严格返回一个标准 JSON 对象（可用 ```json ... ``` 包裹，不要添加多余寒暄），字段结构如下：
{
  "headline": "一句极具洞察力、有温度且像杂志封面标题的个人总评（15-30字）",
  "archetypes": ["人格底色标签1", "标签2", "标签3", "标签4"],
  "bio": "160-240字的个人全景写照：真实、克制、敏锐、有温度，不吹捧不油腻",
  "personality": {
    "core_traits": "性格内核、内在驱动力与价值观",
    "strengths": ["核心优势1", "核心优势2", "核心优势3"],
    "blind_spots": ["潜在盲区或值得留意的小软肋1", "软肋2"],
    "emotional_pattern": "情绪起伏方式、倾诉习惯与自我调节模式",
    "decision_style": "思维习惯、行动力与做事风格"
  },
  "three_mirrors": {
    "private_chat": "私聊里的我：对最亲近的人说话时的真实底色、表达节奏与放松状态",
    "group_chat": "群聊里的我：在公共群聊中扮演的角色、发言风格与社交分寸",
    "moments": "朋友圈里的我：对外呈现的审美、生活记录习惯，以及与私下里的反差"
  },
  "language_fingerprint": {
    "style_summary": "整体语言风格、句长节奏与沟通质感",
    "catchphrases": ["高频口头禅或常用词1", "词2", "词3", "词4", "词5"],
    "rhythm": "作息生物钟、最爱深度交流的时段与回消息节奏"
  },
  "social_circle": {
    "overview": "整体社交格局与交友偏好总结（广度与深度、关系边界感）",
    "circles": [
      {
        "tier": "圈层名（例如：核心密友 / 日常高频伴侣 / 兴趣与事业同路人 / 重要同行者）",
        "description": "一句话说明这一圈层的相处特征",
        "people": [
          {
            "username": "必须精确填入上方数据里对应的 username",
            "display": "好友备注或昵称",
            "tag": "2-6字关系标签",
            "comment": "结合真实互动量、跨度与对话细节写出的一句话真诚点评"
          }
        ]
      }
    ],
    "warming_up": ["近年明显升温、互动紧密的关系观察（2-4条）"],
    "worth_reconnecting": ["曾有深厚交集但近期变淡、值得偶尔问候的老友（1-3条）"]
  },
  "timeline": [
    {
      "period": "年份或阶段（如 2022~2023）",
      "theme": "阶段主题",
      "summary": "该阶段的生活重心、兴趣演化与代表性记忆"
    }
  ],
  "interests_evolution": ["长期兴趣与近期关注主题标签1", "标签2", "标签3", "标签4", "标签5"],
  "recent_changes": "近期最新的生活动向、心态变化、新话题与人际新动向（80-160字）",
  "me_md_prompt": "一段220-360字高度凝练的『给未来 AI 看的个人说明书』：直接用第一/第二人称总结用户的身份底色、核心兴趣、偏好的沟通风格、思考方式与雷区，方便直接复制给任何 AI 作为长期个人背景。"
}
"""


def build_self_generate_prompts(
    ctx: dict[str, Any],
    prev_profile: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """构造全量建档或增量融合更新的系统提示词。"""
    me = ctx["me_display"]
    if prev_profile:
        prev_compact = {
            k: prev_profile.get(k)
            for k in (
                "headline", "archetypes", "bio", "personality", "three_mirrors",
                "language_fingerprint", "social_circle", "timeline",
                "interests_evolution", "recent_changes", "me_md_prompt",
            )
        }
        system_prompt = (
            f"你是资深人物传记作家与人际洞察分析师。现在需要为用户「{me}」执行【个人总档案增量更新】。\n"
            "请结合下方【上一版个人档案】与【最新一段时间的增量微信聊天/朋友圈数据】，将新变化自然融合进档案中：\n"
            "1. 保留旧档案中长期稳定且经得起时间检验的洞察，不要丢失早期重要记忆和老友；\n"
            "2. 根据最新增量数据，重点更新 `recent_changes`、关系升温/变化、最新兴趣焦点与 `me_md_prompt`；\n"
            "3. 所有点评必须基于真实数据，绝不凭空臆造；`social_circle.circles[].people[].username` 必须忠实保留数据中的真实 username。\n\n"
            f"{_SELF_JSON_SCHEMA_SPEC}\n\n"
            "## 上一版个人档案\n"
            + json.dumps(prev_compact, ensure_ascii=False, indent=1)[:8000]
            + "\n\n"
            + ctx["prompt_bundle"]
        )
        user_msg = f"请基于最新增量数据，为「{me}」融合生成更新后的完整 JSON 个人数字档案。"
    else:
        system_prompt = (
            f"你是兼具洞察力、文学质感与克制审美的个人传记分析师。现在需要基于用户「{me}」全量微信聊天记录与朋友圈，"
            "为 TA 本人撰写一份深度、真诚、写给 TA 自己看的「个人数字档案（我是谁 & 我的世界）」。\n"
            "请严格遵守：\n"
            "1. 所有性格判断、关系点评与时间线必须扎根于下方真实的统计数据与对话切片，拒绝占星式泛泛套话，绝不编造没发生的事；\n"
            "2. 特别关注「私聊 / 群聊 / 朋友圈」三面镜子之间的细腻反差；\n"
            "3. 在 `social_circle.circles` 中挑选最有代表性的 8~14 位核心人物合理分层，并确保 `username` 与上方数据完全一致；\n"
            "4. 语气真诚、平视、有温度，像一位懂你多年的老友帮你做深度人生复盘。\n\n"
            f"{_SELF_JSON_SCHEMA_SPEC}\n\n"
            f"{ctx['prompt_bundle']}"
        )
        user_msg = f"请立即为「{me}」生成上述完整 JSON 格式的全量个人数字档案。"
    return system_prompt, [{"role": "user", "content": user_msg}]


def build_self_qa_prompts(
    profile: dict[str, Any],
    question: str,
    history: list[dict[str, str]] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """针对已生成的个人总档案进行深度自由追问。"""
    me = profile.get("me_display") or "我"
    compact = {
        k: profile.get(k)
        for k in (
            "headline", "archetypes", "bio", "personality", "three_mirrors",
            "language_fingerprint", "social_circle", "timeline",
            "interests_evolution", "recent_changes", "stats_snapshot",
        )
    }
    system_prompt = (
        f"你是用户「{me}」的专属个人档案洞察顾问。下面已经整理好了基于 TA 全量微信聊天记录与朋友圈提炼的「个人总档案」。\n"
        "请结合这份档案中的真实数据与观察，真诚、清晰、有洞察地回答用户关于自己的追问（使用优雅中文 Markdown 排版，拒绝空话和编造）。\n\n"
        "## 个人总档案数据\n"
        + json.dumps(compact, ensure_ascii=False, indent=1)[:16000]
    )
    msgs: list[dict[str, str]] = []
    for h in (history or [])[-8:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        c = str(h.get("content") or "").strip()
        if c:
            msgs.append({"role": role, "content": c[:2000]})
    msgs.append({"role": "user", "content": question.strip()})
    return system_prompt, msgs


# ── 解析、归一化与版本快照持久化 ──────────────────────────────────

def _extract_json(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if not s:
        return None
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", s, re.I)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    a, b = s.find("{"), s.rfind("}")
    if a >= 0 and b > a:
        try:
            obj = json.loads(s[a:b + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _normalize_self_profile(
    data: dict[str, Any],
    account: str,
    me_display: str = "",
) -> dict[str, Any]:
    pers = data.get("personality") if isinstance(data.get("personality"), dict) else {}
    mir = data.get("three_mirrors") if isinstance(data.get("three_mirrors"), dict) else {}
    lang = data.get("language_fingerprint") if isinstance(data.get("language_fingerprint"), dict) else {}
    soc = data.get("social_circle") if isinstance(data.get("social_circle"), dict) else {}
    snap = data.get("stats_snapshot") if isinstance(data.get("stats_snapshot"), dict) else {}

    # 建一份好友统计速查表，自动补全每位圈层朋友的真实统计信息
    friend_index = {
        str(f.get("username") or ""): f
        for f in (snap.get("top_friends") or [])
        if isinstance(f, dict) and f.get("username")
    }
    friend_by_name = {
        str(f.get("display") or ""): f
        for f in (snap.get("top_friends") or [])
        if isinstance(f, dict) and f.get("display")
    }

    circles = []
    for c in (soc.get("circles") or [])[:6]:
        if not isinstance(c, dict):
            continue
        people = []
        for p in (c.get("people") or [])[:10]:
            if not isinstance(p, dict):
                continue
            un = str(p.get("username") or "").strip()
            disp = str(p.get("display") or un).strip()
            meta = friend_index.get(un) or friend_by_name.get(disp) or {}
            if not un and meta.get("username"):
                un = str(meta["username"])
            if not disp and meta.get("display"):
                disp = str(meta["display"])
            if not disp:
                continue
            people.append({
                "username": un,
                "display": disp,
                "tag": str(p.get("tag") or "").strip(),
                "comment": str(p.get("comment") or "").strip(),
                "total": int(meta.get("total") or p.get("total") or 0),
                "years": str(meta.get("years") or p.get("years") or ""),
                "active_days": int(meta.get("active_days") or p.get("active_days") or 0),
            })
        if people or c.get("tier"):
            circles.append({
                "tier": str(c.get("tier") or "重要联系人").strip(),
                "description": str(c.get("description") or "").strip(),
                "people": people,
            })

    timeline = []
    for item in (data.get("timeline") or [])[:12]:
        if isinstance(item, dict) and (item.get("period") or item.get("summary")):
            timeline.append({
                "period": str(item.get("period") or "").strip(),
                "theme": str(item.get("theme") or "").strip(),
                "summary": str(item.get("summary") or "").strip(),
            })

    return {
        "account": account,
        "me_display": str(data.get("me_display") or me_display or account).strip(),
        "version": int(data.get("version") or 1),
        "updated_at": int(data.get("updated_at") or time.time()),
        "last_ts": int(data.get("last_ts") or time.time()),
        "mode": str(data.get("mode") or "full"),
        "stats_snapshot": snap,
        "headline": str(data.get("headline") or "").strip(),
        "archetypes": _norm_list(data.get("archetypes"), 8),
        "bio": str(data.get("bio") or "").strip(),
        "personality": {
            "core_traits": str(pers.get("core_traits") or "").strip(),
            "strengths": _norm_list(pers.get("strengths"), 8),
            "blind_spots": _norm_list(pers.get("blind_spots"), 6),
            "emotional_pattern": str(pers.get("emotional_pattern") or "").strip(),
            "decision_style": str(pers.get("decision_style") or "").strip(),
        },
        "three_mirrors": {
            "private_chat": str(mir.get("private_chat") or "").strip(),
            "group_chat": str(mir.get("group_chat") or "").strip(),
            "moments": str(mir.get("moments") or "").strip(),
        },
        "language_fingerprint": {
            "style_summary": str(lang.get("style_summary") or "").strip(),
            "catchphrases": _norm_list(lang.get("catchphrases"), 12),
            "top_emojis": _norm_list(lang.get("top_emojis") or snap.get("top_emojis"), 10),
            "rhythm": str(lang.get("rhythm") or "").strip(),
        },
        "social_circle": {
            "overview": str(soc.get("overview") or "").strip(),
            "circles": circles,
            "warming_up": _norm_list(soc.get("warming_up"), 6),
            "worth_reconnecting": _norm_list(soc.get("worth_reconnecting"), 6),
        },
        "timeline": timeline,
        "interests_evolution": _norm_list(data.get("interests_evolution"), 14),
        "recent_changes": str(data.get("recent_changes") or "").strip(),
        "me_md_prompt": str(data.get("me_md_prompt") or "").strip(),
        "raw_markdown": str(data.get("raw_markdown") or "").strip(),
    }


def parse_self_profile_from_ai(
    raw_text: str,
    ctx: dict[str, Any],
    mode: str = "full",
    prev_version: int = 0,
) -> dict[str, Any]:
    """解析 AI 输出的个人总档案 JSON，并在异常输出时优雅降级不丢内容。"""
    parsed = _extract_json(raw_text) or {}
    if not parsed:
        parsed = {
            "headline": f"{ctx['me_display']} 的个人微信数字档案",
            "bio": raw_text.strip()[:800],
            "raw_markdown": raw_text.strip(),
        }
    else:
        parsed["raw_markdown"] = raw_text.strip()

    parsed["me_display"] = ctx["me_display"]
    parsed["version"] = prev_version + 1
    parsed["updated_at"] = int(time.time())
    parsed["last_ts"] = ctx["last_ts"]
    parsed["mode"] = mode
    parsed["stats_snapshot"] = ctx["snapshot"]
    return _normalize_self_profile(parsed, ctx["account"], ctx["me_display"])


def get_self_profile(account: str, version_id: str = "") -> dict[str, Any] | None:
    """读取当前总档案或指定历史版本快照。"""
    if version_id:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", version_id)
        fp = _versions_dir(account) / f"{safe}.json"
    else:
        fp = _current_file(account)
    if not fp.is_file():
        return None
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return _normalize_self_profile(raw, account)
    except Exception as e:
        log.warn("ai", f"读取个人总档案失败 {fp.name}: {e}")
        return None


def list_self_versions(account: str) -> list[dict[str, Any]]:
    """列出已归档的历史快照版本（按时间倒序）。"""
    vdir = _versions_dir(account)
    if not vdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for fp in sorted(vdir.glob("*.json"), reverse=True):
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                out.append({
                    "id": fp.stem,
                    "version": int(d.get("version") or 1),
                    "updated_at": int(d.get("updated_at") or 0),
                    "mode": str(d.get("mode") or "full"),
                    "headline": str(d.get("headline") or "")[:60],
                    "total_messages": int((d.get("stats_snapshot") or {}).get("total_messages") or 0),
                })
        except Exception:
            continue
    return out[:_MAX_VERSIONS]


def save_self_profile(account: str, data: dict[str, Any], snapshot_prev: bool = True) -> dict[str, Any]:
    """保存当前总档案，并按需把旧版写入 versions/ 历史快照目录。"""
    cur_fp = _current_file(account)
    cur_fp.parent.mkdir(parents=True, exist_ok=True)

    if snapshot_prev and cur_fp.is_file():
        try:
            old = json.loads(cur_fp.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                vdir = _versions_dir(account)
                vdir.mkdir(parents=True, exist_ok=True)
                ts = int(old.get("updated_at") or time.time())
                ver = int(old.get("version") or 1)
                vfile = vdir / f"v{ver:03d}_{ts}.json"
                vfile.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
                # 清理过旧版本，最多保留 _MAX_VERSIONS 份
                olds = sorted(vdir.glob("*.json"), reverse=True)
                for stale in olds[_MAX_VERSIONS:]:
                    stale.unlink(missing_ok=True)
        except Exception as e:
            log.warn("ai", f"归档旧版总档案失败: {e}")

    existing = get_self_profile(account) or {}
    merged = dict(existing)
    merged.update(data)
    merged["updated_at"] = int(data.get("updated_at") or time.time())
    prof = _normalize_self_profile(merged, account, merged.get("me_display") or "")

    tmp = cur_fp.with_suffix(".tmp")
    tmp.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if os.name != "nt":
            os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, cur_fp)
    return prof


def delete_self_profile(account: str) -> bool:
    fp = _current_file(account)
    if not fp.is_file():
        return False
    fp.unlink(missing_ok=True)
    return True


# ── 双格式独立导出：ME.md（给未来 AI） + 精美单文件 HTML 传记 ───────

def render_me_markdown(profile: dict[str, Any]) -> str:
    """导出干净清爽、可直接喂给任何 AI 或自己阅读的 ME.md 个人数字档案。"""
    me = profile.get("me_display") or "我"
    snap = profile.get("stats_snapshot") or {}
    pers = profile.get("personality") or {}
    mir = profile.get("three_mirrors") or {}
    lang = profile.get("language_fingerprint") or {}
    soc = profile.get("social_circle") or {}

    lines = [
        f"# {me} · 个人数字档案（ME.md）",
        "",
        f"> **{profile.get('headline') or '我的微信个人数字档案'}**  ",
        f"> 版本 v{profile.get('version', 1)} · 更新于 {_fmt_dt(int(profile.get('updated_at') or 0))} · "
        f"数据覆盖 {snap.get('years_span', '')}（{int(snap.get('total_messages') or 0):,} 条消息 / {int(snap.get('my_sns_count') or 0)} 条朋友圈）",
        "",
    ]

    if profile.get("archetypes"):
        lines.append("**人格底色**：" + " · ".join(f"`{t}`" for t in profile["archetypes"]))
        lines.append("")

    if profile.get("me_md_prompt"):
        lines.extend([
            "## 给 AI 看的个人说明书（可直接复制到系统提示 / Memory）",
            "",
            profile["me_md_prompt"],
            "",
        ])

    if profile.get("bio"):
        lines.extend(["## 一、个人全景写照", "", profile["bio"], ""])

    lines.extend(["## 二、我是谁：性格底色与三面镜子", ""])
    if pers.get("core_traits"):
        lines.append(f"- **核心性格**：{pers['core_traits']}")
    if pers.get("strengths"):
        lines.append(f"- **核心优势**：{'；'.join(pers['strengths'])}")
    if pers.get("blind_spots"):
        lines.append(f"- **值得留意的软肋**：{'；'.join(pers['blind_spots'])}")
    if pers.get("emotional_pattern"):
        lines.append(f"- **情绪与调节**：{pers['emotional_pattern']}")
    if pers.get("decision_style"):
        lines.append(f"- **思维与做事方式**：{pers['decision_style']}")
    lines.append("")

    lines.extend([
        "### 三面镜子对照",
        f"- **私聊里的我**：{mir.get('private_chat') or '—'}",
        f"- **群聊里的我**：{mir.get('group_chat') or '—'}",
        f"- **朋友圈里的我**：{mir.get('moments') or '—'}",
        "",
    ])

    lines.extend(["### 语言指纹与作息"])
    if lang.get("style_summary"):
        lines.append(f"- **表达风格**：{lang['style_summary']}")
    if lang.get("catchphrases"):
        lines.append(f"- **高频口头禅**：{'、'.join(lang['catchphrases'])}")
    if lang.get("top_emojis"):
        lines.append(f"- **常用表情**：{' '.join(lang['top_emojis'])}")
    if lang.get("rhythm"):
        lines.append(f"- **作息与对话节奏**：{lang['rhythm']}")
    lines.append("")

    lines.extend(["## 三、我的朋友是谁：核心关系图谱", ""])
    if soc.get("overview"):
        lines.extend([soc["overview"], ""])
    for c in soc.get("circles") or []:
        lines.append(f"### {c.get('tier', '核心圈')}")
        if c.get("description"):
            lines.append(f"*{c['description']}*")
        for p in c.get("people") or []:
            meta = []
            if p.get("tag"):
                meta.append(p["tag"])
            if p.get("years"):
                meta.append(p["years"])
            if p.get("total"):
                meta.append(f"{int(p['total']):,} 条")
            meta_str = f"（{' · '.join(meta)}）" if meta else ""
            lines.append(f"- **{p.get('display', '')}**{meta_str}：{p.get('comment', '')}")
        lines.append("")
    if soc.get("warming_up"):
        lines.append("**近年升温的关系**：")
        for x in soc["warming_up"]:
            lines.append(f"- {x}")
        lines.append("")
    if soc.get("worth_reconnecting"):
        lines.append("**值得偶尔问候的老友**：")
        for x in soc["worth_reconnecting"]:
            lines.append(f"- {x}")
        lines.append("")

    if profile.get("timeline"):
        lines.extend(["## 四、我的时间线与成长轨迹", ""])
        for t in profile["timeline"]:
            lines.append(f"- **{t.get('period', '')} · {t.get('theme', '')}**：{t.get('summary', '')}")
        lines.append("")

    if profile.get("interests_evolution"):
        lines.extend([
            "## 五、兴趣图谱",
            "",
            " · ".join(profile["interests_evolution"]),
            "",
        ])

    if profile.get("recent_changes"):
        lines.extend(["## 六、近期新动向与变化", "", profile["recent_changes"], ""])

    return "\n".join(lines).strip() + "\n"


def render_self_html(profile: dict[str, Any]) -> str:
    """导出精美单文件离线 HTML 个人数字传记（自带深浅主题切换、目录锚点与打印友好）。"""
    e = _html.escape
    me = e(profile.get("me_display") or "我")
    headline = e(profile.get("headline") or "我的个人数字档案")
    bio = e(profile.get("bio") or "")
    snap = profile.get("stats_snapshot") or {}
    pers = profile.get("personality") or {}
    mir = profile.get("three_mirrors") or {}
    lang = profile.get("language_fingerprint") or {}
    soc = profile.get("social_circle") or {}
    me_md_raw = profile.get("me_md_prompt") or ""

    archetypes_html = "".join(f'<span class="pill">{e(x)}</span>' for x in (profile.get("archetypes") or []))
    strengths_html = "".join(f"<li>{e(x)}</li>" for x in (pers.get("strengths") or []))
    blinds_html = "".join(f"<li>{e(x)}</li>" for x in (pers.get("blind_spots") or []))
    catch_html = "".join(f'<span class="tag">{e(x)}</span>' for x in (lang.get("catchphrases") or []))
    emoji_html = "".join(f'<span class="tag soft">{e(x)}</span>' for x in (lang.get("top_emojis") or []))
    interest_html = "".join(f'<span class="tag accent">{e(x)}</span>' for x in (profile.get("interests_evolution") or []))

    circles_html = []
    for c in soc.get("circles") or []:
        cards = []
        for p in c.get("people") or []:
            meta_parts = [x for x in [p.get("years"), f"{int(p['total']):,} 条" if p.get("total") else ""] if x]
            cards.append(
                f'<div class="friend-card">'
                f'<div class="fc-top"><strong>{e(p.get("display", ""))}</strong>'
                f'{"<span class=fc-tag>" + e(p["tag"]) + "</span>" if p.get("tag") else ""}</div>'
                f'{"<div class=fc-meta>" + e(" · ".join(meta_parts)) + "</div>" if meta_parts else ""}'
                f'<p>{e(p.get("comment", ""))}</p></div>'
            )
        circles_html.append(
            f'<div class="tier-block"><h3>{e(c.get("tier", ""))}</h3>'
            f'{"<p class=tier-desc>" + e(c["description"]) + "</p>" if c.get("description") else ""}'
            f'<div class="friend-grid">{"".join(cards)}</div></div>'
        )

    warming_html = "".join(f"<li>{e(x)}</li>" for x in (soc.get("warming_up") or []))
    reconn_html = "".join(f"<li>{e(x)}</li>" for x in (soc.get("worth_reconnecting") or []))
    timeline_html = "".join(
        f'<div class="tl-item"><div class="tl-dot"></div><div class="tl-body">'
        f'<div class="tl-head"><span class="tl-period">{e(t.get("period", ""))}</span>'
        f'<strong>{e(t.get("theme", ""))}</strong></div>'
        f'<p>{e(t.get("summary", ""))}</p></div></div>'
        for t in (profile.get("timeline") or [])
    )

    recent_sec = ""
    if profile.get("recent_changes"):
        recent_sec = (
            '<section id="recent" class="card accent-card">'
            '<h2>近期新变化与动向</h2>'
            f'<p class="prose">{e(profile["recent_changes"])}</p></section>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{me} · 个人数字档案</title>
<style>
:root {{
  --bg: #f6f6f3; --card: #ffffff; --card-alt: #f3f2ee; --text: #1c201d; --muted: #666d68;
  --faint: #969c97; --line: #e6e5df; --accent: #07c160; --accent-soft: #e7f8ef;
  --accent-line: #b9e9cf; --accent-fg: #067a43;
}}
[data-theme="dark"] {{
  --bg: #121412; --card: #1b1d1a; --card-alt: #232622; --text: #ebece8; --muted: #9aa19b;
  --faint: #6c736d; --line: #2d302c; --accent: #14cd70; --accent-soft: #173224;
  --accent-line: #29593e; --accent-fg: #4ede96;
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.75; -webkit-font-smoothing: antialiased;
}}
.wrap {{ max-width: 960px; margin: 0 auto; padding: 36px 24px 72px; display: flex; flex-direction: column; gap: 20px; }}
.nav {{
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 10px 16px; border-radius: 12px; background: var(--card); border: 1px solid var(--line);
  position: sticky; top: 12px; z-index: 10; backdrop-filter: blur(10px);
}}
.nav-links {{ display: flex; gap: 14px; flex-wrap: wrap; font-size: 13px; }}
.nav-links a {{ color: var(--muted); text-decoration: none; font-weight: 600; }}
.nav-links a:hover {{ color: var(--accent-fg); }}
.btn {{
  height: 30px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--line);
  background: var(--card-alt); color: var(--text); font-size: 12px; font-weight: 600; cursor: pointer;
}}
.hero {{
  padding: 32px 30px; border-radius: 20px; background: var(--card); border: 1px solid var(--line);
  box-shadow: 0 10px 30px rgba(0,0,0,.04);
}}
.eyebrow {{ font-size: 12px; font-weight: 700; color: var(--accent-fg); letter-spacing: .8px; text-transform: uppercase; }}
.hero h1 {{ font-size: 28px; font-weight: 800; margin: 8px 0 6px; letter-spacing: -.3px; }}
.headline {{ font-size: 17px; color: var(--accent-fg); font-weight: 600; margin-bottom: 14px; }}
.pills {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }}
.pill {{
  padding: 4px 12px; border-radius: 999px; font-size: 12.5px; font-weight: 700;
  background: var(--accent-soft); border: 1px solid var(--accent-line); color: var(--accent-fg);
}}
.prose {{ font-size: 15px; color: var(--text); white-space: pre-wrap; }}
.kpis {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-top: 22px; }}
.kpi {{ padding: 14px 16px; border-radius: 12px; background: var(--card-alt); border: 1px solid var(--line); }}
.kpi b {{ display: block; font-size: 20px; font-weight: 800; color: var(--text); }}
.kpi span {{ font-size: 12px; color: var(--muted); }}
.card {{ padding: 24px 26px; border-radius: 18px; background: var(--card); border: 1px solid var(--line); }}
.accent-card {{ background: var(--accent-soft); border-color: var(--accent-line); }}
.card h2 {{ font-size: 18px; font-weight: 800; margin-bottom: 14px; padding-bottom: 8px; border-bottom: 1px solid var(--line); }}
.mirrors {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; margin-top: 14px; }}
.mirror {{ padding: 16px; border-radius: 14px; background: var(--card-alt); border: 1px solid var(--line); }}
.mirror h3 {{ font-size: 14px; font-weight: 700; margin-bottom: 8px; color: var(--accent-fg); }}
.mirror p {{ font-size: 13.5px; color: var(--text); }}
.two-col {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }}
.box {{ padding: 16px 18px; border-radius: 14px; background: var(--card-alt); border: 1px solid var(--line); }}
.box h3 {{ font-size: 14px; font-weight: 700; margin-bottom: 8px; }}
.box ul {{ margin-left: 18px; font-size: 13.5px; }}
.box li {{ margin: 4px 0; }}
.tags {{ display: flex; flex-wrap: wrap; gap: 7px; margin-top: 8px; }}
.tag {{ padding: 3px 10px; border-radius: 999px; font-size: 12.5px; background: var(--card); border: 1px solid var(--line); }}
.tag.accent {{ background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent-fg); }}
.tier-block {{ margin-top: 18px; }}
.tier-block h3 {{ font-size: 15px; font-weight: 700; color: var(--text); }}
.tier-desc {{ font-size: 12.5px; color: var(--muted); margin: 2px 0 10px; }}
.friend-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }}
.friend-card {{ padding: 14px 16px; border-radius: 12px; background: var(--card-alt); border: 1px solid var(--line); }}
.fc-top {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.fc-tag {{ font-size: 11px; font-weight: 700; padding: 1px 8px; border-radius: 999px; background: var(--accent-soft); color: var(--accent-fg); }}
.fc-meta {{ font-size: 11.5px; color: var(--faint); margin: 3px 0 6px; }}
.friend-card p {{ font-size: 13px; color: var(--text); }}
.tl {{ border-left: 2px solid var(--accent-line); margin-left: 8px; padding-left: 20px; display: flex; flex-direction: column; gap: 16px; }}
.tl-item {{ position: relative; }}
.tl-dot {{ position: absolute; left: -27px; top: 6px; width: 12px; height: 12px; border-radius: 50%; background: var(--accent); border: 2px solid var(--card); }}
.tl-head {{ display: flex; align-items: center; gap: 10px; margin-bottom: 4px; }}
.tl-period {{ font-size: 12px; font-weight: 700; color: var(--accent-fg); background: var(--accent-soft); padding: 1px 8px; border-radius: 6px; }}
.tl-body p {{ font-size: 13.8px; color: var(--muted); }}
pre.memd {{
  padding: 16px 18px; border-radius: 12px; background: var(--card-alt); border: 1px dashed var(--line);
  white-space: pre-wrap; word-break: break-word; font-family: inherit; font-size: 13.5px; line-height: 1.75;
}}
footer {{ text-align: center; font-size: 12px; color: var(--faint); padding-top: 12px; }}
@media (max-width: 720px) {{
  .kpis, .mirrors, .two-col, .friend-grid {{ grid-template-columns: 1fr; }}
}}
</style>
</head>
<body>
<div class="wrap">
  <nav class="nav">
    <div class="nav-links">
      <a href="#who">我是谁</a>
      <a href="#mirrors">三面镜子</a>
      <a href="#friends">我的朋友</a>
      <a href="#timeline">成长轨迹</a>
      <a href="#memd">AI 说明书</a>
    </div>
    <button class="btn" onclick="document.documentElement.dataset.theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'">切换深浅色</button>
  </nav>

  <header class="hero">
    <div class="eyebrow">PERSONAL DIGITAL ARCHIVE · v{int(profile.get("version") or 1)} · 更新于 {e(_fmt_dt(int(profile.get("updated_at") or 0)))}</div>
    <h1>{me} 的个人数字档案</h1>
    <div class="headline">“{headline}”</div>
    <div class="pills">{archetypes_html}</div>
    <p class="prose">{bio}</p>
    <div class="kpis">
      <div class="kpi"><b>{e(snap.get("years_span") or "—")}</b><span>跨越 {int(snap.get("years_count") or 0)} 个年份 · 活跃 {int(snap.get("active_days") or 0)} 天</span></div>
      <div class="kpi"><b>{int(snap.get("total_messages") or 0):,}</b><span>全库微信聊天总量</span></div>
      <div class="kpi"><b>{int(snap.get("dm_friends_count") or 0)} 位</b><span>私聊互动联系人</span></div>
      <div class="kpi"><b>{int(snap.get("my_sns_count") or 0)} 条</b><span>本人朋友圈记录 · 深夜占比 {snap.get("night_owl_ratio", 0)}%</span></div>
    </div>
  </header>

  {recent_sec}

  <section id="who" class="card">
    <h2>我是谁 · 性格内核与表达指纹</h2>
    <p class="prose" style="margin-bottom:14px">{e(pers.get("core_traits") or "")}</p>
    <div class="two-col">
      <div class="box"><h3>核心优势</h3><ul>{strengths_html}</ul></div>
      <div class="box"><h3>值得留意的软肋</h3><ul>{blinds_html}</ul></div>
      <div class="box"><h3>情绪与思考方式</h3><p style="font-size:13.5px">{e(pers.get("emotional_pattern") or "")}</p><p style="font-size:13.5px;margin-top:8px;color:var(--muted)">{e(pers.get("decision_style") or "")}</p></div>
      <div class="box"><h3>语言指纹与作息</h3><p style="font-size:13.5px">{e(lang.get("style_summary") or "")}</p><p style="font-size:12.5px;margin-top:6px;color:var(--muted)">{e(lang.get("rhythm") or "")}</p><div class="tags">{catch_html}{emoji_html}</div></div>
    </div>
  </section>

  <section id="mirrors" class="card">
    <h2>三面镜子 · 不同场域里的我</h2>
    <div class="mirrors">
      <div class="mirror"><h3>💬 私聊里的我</h3><p>{e(mir.get("private_chat") or "—")}</p></div>
      <div class="mirror"><h3>👥 群聊里的我</h3><p>{e(mir.get("group_chat") or "—")}</p></div>
      <div class="mirror"><h3>📸 朋友圈里的我</h3><p>{e(mir.get("moments") or "—")}</p></div>
    </div>
  </section>

  <section id="friends" class="card">
    <h2>我的朋友是谁 · 核心社交图谱</h2>
    <p class="prose">{e(soc.get("overview") or "")}</p>
    {"".join(circles_html)}
    <div class="two-col" style="margin-top:18px">
      <div class="box"><h3>🌱 近年明显升温的关系</h3><ul>{warming_html}</ul></div>
      <div class="box"><h3>✉️ 值得偶尔问候的老友</h3><ul>{reconn_html}</ul></div>
    </div>
  </section>

  <section id="timeline" class="card">
    <h2>我的时间线与兴趣演进</h2>
    <div class="tl">{timeline_html}</div>
    <div class="tags" style="margin-top:16px">{interest_html}</div>
  </section>

  <section id="memd" class="card">
    <h2>给未来 AI 看的个人说明书（ME.md）</h2>
    <pre class="memd" id="memd-box">{e(me_md_raw)}</pre>
    <div style="margin-top:10px;text-align:right">
      <button class="btn" onclick="navigator.clipboard.writeText(document.getElementById('memd-box').textContent).then(()=>alert('已复制到剪贴板'))">一键复制个人说明书</button>
    </div>
  </section>

  <footer>由本地「微信记忆 · Stories in WX」基于本机加密备份生成 · 数据全程留存于个人设备</footer>
</div>
</body>
</html>"""
