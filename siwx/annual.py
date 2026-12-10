"""年度报告统计引擎 —— 聚合聊天记录与朋友圈的年度维度数据。

设计要点：
1. 聊天年度统计直接复用 `stats.compute_stats(account)` 的日级聚合缓存 `by_day`，
   毫秒级算出 365 天热力图、最长连续聊天天数、年度话痨之日、深夜熬夜占比、
   年度密友陪伴天数与单日峰值、12 个月节奏、同比变化与年度画像标签，零额外扫库开销。
2. 朋友圈年度统计扫描 `output/<account>/sns/sns.db`，以 `sns.db` 与 `contact.db`
   文件签名缓存在 `<account>/.siwx_sns_annual.json`，首次几百毫秒、后续秒回。
3. 严守只读与路径边界校验，不接触微信原始目录。
"""
from __future__ import annotations

import calendar
import datetime as _dt
import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path

from siwx import logger as log
from siwx import sns as _sns
from siwx import stats as _stats

_SNS_ANNUAL_VERSION = 1
_ANNUAL_REPORT_VERSION = 3
_SNS_LOCK = threading.Lock()
_SNS_MEM_CACHE: dict = {}
_ANNUAL_LOCK = threading.Lock()
_ANNUAL_MEM_CACHE: dict[tuple[str, int], dict] = {}
_YEARS_MEM_CACHE: dict[str, dict] = {}

_HEX4_SUFFIX_RE = re.compile(r"_[0-9a-fA-F]{4}$")


def _owner_candidates(account: str) -> set[str]:
    """返回用于识别本人朋友圈动态的账号候选集合（兼容 _xxxx 设备后缀）。"""
    acc = (account or "").strip()
    if not acc:
        return set()
    cands = {acc}
    stripped = _HEX4_SUFFIX_RE.sub("", acc)
    if stripped:
        cands.add(stripped)
    # 兼容 wxid_xxx_1234 这类尾部纯数字段
    parts = acc.rsplit("_", 1)
    if len(parts) == 2 and parts[1].isdigit() and len(parts[1]) >= 4:
        cands.add(parts[0])
    return cands


def _sns_db_path(account: str) -> Path | None:
    acc = _stats._acc_dir(account)
    if acc is None:
        return None
    p = acc / "sns" / "sns.db"
    return p if p.is_file() else None


def _sns_sig(account: str):
    p = _sns_db_path(account)
    if p is None:
        return None
    items = [("sns/sns.db", p.stat().st_size, p.stat().st_mtime_ns)]
    acc = _stats._acc_dir(account)
    if acc is not None:
        cp = acc / "contact" / "contact.db"
        if cp.is_file():
            st = cp.stat()
            items.append(("contact/contact.db", st.st_size, st.st_mtime_ns))
    return tuple(items)


def _sns_cache_file(account: str) -> Path | None:
    acc = _stats._acc_dir(account)
    return (acc / ".siwx_sns_annual.json") if acc is not None else None


def _annual_years_cache_file(account: str) -> Path | None:
    acc = _stats._acc_dir(account)
    return (acc / ".siwx_annual_years.json") if acc is not None else None


def _annual_report_cache_file(account: str, year: int) -> Path | None:
    acc = _stats._acc_dir(account)
    return (acc / f".siwx_annual_report_{int(year)}.json") if acc is not None else None


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def clear_annual_cache(account: str | None = None) -> None:
    """清除年度报告成品快照与年份列表缓存（点击「重新生成」时调用）。"""
    with _ANNUAL_LOCK:
        if account:
            _YEARS_MEM_CACHE.pop(account, None)
            for k in [k for k in _ANNUAL_MEM_CACHE if k[0] == account]:
                _ANNUAL_MEM_CACHE.pop(k, None)
        else:
            _YEARS_MEM_CACHE.clear()
            _ANNUAL_MEM_CACHE.clear()

    targets: list[Path] = []
    if account:
        acc = _stats._acc_dir(account)
        if acc is not None:
            targets.append(acc)
    else:
        root = _stats._out_root()
        if root.is_dir():
            targets = [d for d in root.iterdir() if d.is_dir()]

    for d in targets:
        for pat in (".siwx_annual_years.json", ".siwx_annual_report_*.json"):
            for fp in d.glob(pat):
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass


def clear_sns_cache(account: str | None = None) -> None:
    """清除朋友圈年度统计缓存。"""
    with _SNS_LOCK:
        if account:
            _SNS_MEM_CACHE.pop(account, None)
        else:
            _SNS_MEM_CACHE.clear()
    if account:
        p = _sns_cache_file(account)
        if p is not None:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    else:
        root = _stats._out_root()
        if root.is_dir():
            for d in root.iterdir():
                if d.is_dir():
                    try:
                        (d / ".siwx_sns_annual.json").unlink(missing_ok=True)
                    except OSError:
                        pass


def _scan_sns_by_year(account: str) -> dict:
    """扫描账号的 sns.db，按年份聚合全部朋友圈年度维度。"""
    db = _sns_db_path(account)
    if db is None:
        return {"available": False, "years": {}}

    owners = _owner_candidates(account)
    name_map = _stats._contact_name_map(account)

    def _display_name(wxid: str, fallback: str = "") -> str:
        wxid = (wxid or "").strip()
        if wxid and wxid in name_map:
            return name_map[wxid]
        fb = (fallback or "").strip()
        return fb or wxid or "未知好友"

    def _new_year_bucket():
        return {
            "timeline_total": 0,
            "by_month": [0] * 12,
            "by_hour": [0] * 24,
            "posters": Counter(),
            "poster_images": Counter(),
            "poster_videos": Counter(),
            "my_posts": 0,
            "my_images": 0,
            "my_videos": 0,
            "my_live_photos": 0,
            "my_likes_received": 0,
            "my_comments_received": 0,
            "my_likes_given": 0,
            "my_comments_given": 0,
            "my_by_month": [0] * 12,
            "my_top_posts": [],
            "likers_to_me": Counter(),
            "commenters_to_me": Counter(),
            "nick_fallback": {},
            "my_locations": Counter(),
        }

    buckets: dict[str, dict] = {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error as e:
        log.warn("stats", f"[annual] sns.db 打开失败: {e}")
        return {"available": False, "years": {}}

    try:
        cur = conn.execute("SELECT tid, user_name, content FROM SnsTimeLine")
        for tid, uname, content in cur:
            sec = _sns.sns_id_to_seconds(tid)
            if sec <= 0:
                continue
            lt = time.localtime(sec)
            year_str = str(lt.tm_year)
            if lt.tm_year < 2011 or lt.tm_year > 2099:
                continue
            b = buckets.get(year_str)
            if b is None:
                b = _new_year_bucket()
                buckets[year_str] = b

            uname = (uname or "").strip()
            b["timeline_total"] += 1
            b["by_month"][lt.tm_mon - 1] += 1
            b["by_hour"][lt.tm_hour] += 1
            if uname:
                b["posters"][uname] += 1

            parsed = _sns.parse_timeline(content) if content else None
            medias = (parsed.get("medias") or []) if parsed else []
            img_cnt = 0
            vid_cnt = 0
            live_cnt = 0
            for m in medias:
                mtype = int(m.get("type") or 0)
                if m.get("live_photo"):
                    live_cnt += 1
                    img_cnt += 1
                elif mtype == 6 or (parsed and parsed.get("content_type") == 15):
                    vid_cnt += 1
                else:
                    img_cnt += 1
            if uname:
                if img_cnt:
                    b["poster_images"][uname] += img_cnt
                if vid_cnt:
                    b["poster_videos"][uname] += vid_cnt

            is_mine = uname in owners
            likes = [x for x in (parsed.get("likes") or []) if not x.get("deleted")] if parsed else []
            comments = [x for x in (parsed.get("comments") or []) if not x.get("deleted")] if parsed else []

            if is_mine:
                b["my_posts"] += 1
                b["my_images"] += img_cnt
                b["my_videos"] += vid_cnt
                b["my_live_photos"] += live_cnt
                b["my_by_month"][lt.tm_mon - 1] += 1

                # 统计本人动态收到的点赞与评论（排除自己给自己点赞/回复）
                ext_likes = [x for x in likes if (x.get("username") or "").strip() not in owners]
                ext_comments = [x for x in comments if (x.get("username") or "").strip() not in owners]
                b["my_likes_received"] += len(ext_likes)
                b["my_comments_received"] += len(ext_comments)

                for lk in ext_likes:
                    lu = (lk.get("username") or "").strip()
                    if lu:
                        b["likers_to_me"][lu] += 1
                        if lk.get("nickname"):
                            b["nick_fallback"].setdefault(lu, lk["nickname"])
                for cm in ext_comments:
                    cu = (cm.get("username") or "").strip()
                    if cu:
                        b["commenters_to_me"][cu] += 1
                        if cm.get("nickname"):
                            b["nick_fallback"].setdefault(cu, cm["nickname"])

                loc = parsed.get("location") if parsed else None
                if loc and (loc.get("name") or loc.get("address")):
                    loc_label = (loc.get("name") or loc.get("address") or "").strip()
                    if loc_label:
                        b["my_locations"][loc_label] += 1

                desc = (parsed.get("content_desc") or "").strip() if parsed else ""
                if not desc and parsed and parsed.get("card"):
                    card = parsed["card"]
                    desc = (card.get("title") or card.get("desc") or "").strip()
                if not desc:
                    desc = "（图片/视频动态）" if medias else "（无正文）"
                if len(desc) > 90:
                    desc = desc[:90] + "…"
                b["my_top_posts"].append({
                    "tid": str(tid),
                    "date": time.strftime("%Y-%m-%d %H:%M", lt),
                    "text": desc,
                    "likes": len(ext_likes),
                    "comments": len(ext_comments),
                    "score": len(ext_likes) + len(ext_comments) * 2,
                    "media_count": len(medias),
                })
            else:
                # 统计本人这一年给别人朋友圈送出的赞和评论
                for lk in likes:
                    if (lk.get("username") or "").strip() in owners:
                        b["my_likes_given"] += 1
                for cm in comments:
                    if (cm.get("username") or "").strip() in owners:
                        b["my_comments_given"] += 1
    except sqlite3.Error as e:
        log.warn("stats", f"[annual] sns.db 扫描异常: {e}")
    finally:
        conn.close()

    # 整理为可序列化 JSON 结构
    years_out: dict[str, dict] = {}
    for y, b in sorted(buckets.items()):
        top_posters = []
        for wxid, cnt in b["posters"].most_common(12):
            if wxid in owners:
                continue
            top_posters.append({
                "wxid": wxid,
                "name": _display_name(wxid, b["nick_fallback"].get(wxid, "")),
                "count": cnt,
                "images": b["poster_images"].get(wxid, 0),
                "videos": b["poster_videos"].get(wxid, 0),
            })
            if len(top_posters) >= 8:
                break

        top_likers = [
            {
                "wxid": u,
                "name": _display_name(u, b["nick_fallback"].get(u, "")),
                "count": c,
            }
            for u, c in b["likers_to_me"].most_common(6)
        ]
        top_commenters = [
            {
                "wxid": u,
                "name": _display_name(u, b["nick_fallback"].get(u, "")),
                "count": c,
            }
            for u, c in b["commenters_to_me"].most_common(6)
        ]
        top_posts = sorted(
            b["my_top_posts"],
            key=lambda x: (-x["score"], -x["likes"], x["date"]),
        )[:3]
        locations = [
            {"name": loc_name, "count": cnt}
            for loc_name, cnt in b["my_locations"].most_common(6)
        ]

        years_out[y] = {
            "timeline_total": b["timeline_total"],
            "active_friends": len([u for u in b["posters"] if u not in owners]),
            "by_month": b["by_month"],
            "by_hour": b["by_hour"],
            "peak_hour": b["by_hour"].index(max(b["by_hour"])) if any(b["by_hour"]) else 0,
            "my_posts": b["my_posts"],
            "my_images": b["my_images"],
            "my_videos": b["my_videos"],
            "my_live_photos": b["my_live_photos"],
            "my_likes_received": b["my_likes_received"],
            "my_comments_received": b["my_comments_received"],
            "my_likes_given": b["my_likes_given"],
            "my_comments_given": b["my_comments_given"],
            "my_by_month": b["my_by_month"],
            "top_posts": top_posts,
            "top_likers": top_likers,
            "top_commenters": top_commenters,
            "top_posters": top_posters,
            "locations": locations,
        }
    return {"available": True, "years": years_out}


def get_sns_annual_all(account: str, force: bool = False) -> dict:
    """获取账号全部年份的朋友圈年度统计（带内存与磁盘签名缓存）。"""
    sig = _sns_sig(account)
    if sig is None:
        return {"available": False, "years": {}}

    if not force:
        with _SNS_LOCK:
            hit = _SNS_MEM_CACHE.get(account)
            if hit is not None and hit[0] == sig:
                return hit[1]
        cf = _sns_cache_file(account)
        if cf is not None and cf.is_file():
            try:
                raw = json.loads(cf.read_text(encoding="utf-8"))
                if (raw.get("version") == _SNS_ANNUAL_VERSION
                        and _stats._sig_equal(raw.get("sig"), sig)
                        and isinstance(raw.get("data"), dict)):
                    with _SNS_LOCK:
                        _SNS_MEM_CACHE[account] = (sig, raw["data"])
                    return raw["data"]
            except (OSError, ValueError):
                pass

    data = _scan_sns_by_year(account)
    cf = _sns_cache_file(account)
    if cf is not None:
        try:
            cf.write_text(
                json.dumps({"version": _SNS_ANNUAL_VERSION, "sig": list(sig), "data": data},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass
    with _SNS_LOCK:
        _SNS_MEM_CACHE[account] = (sig, data)
    return data


def list_years(account: str, force: bool = False, log_fn=None) -> dict:
    """列出该账号所有有数据的年份（聊天年份与朋友圈年份并集，降序排列）。

    性能策略：只要已有年份列表成品缓存且未显式 force=True，直接秒返缓存，
    避免后台实时同步修改数据库 mtime 时反复触发几十万条消息的全库重扫。
    """
    if not force:
        with _ANNUAL_LOCK:
            hit = _YEARS_MEM_CACHE.get(account)
            if hit is not None:
                return dict(hit)
        yf = _annual_years_cache_file(account)
        if yf is not None and yf.is_file():
            try:
                raw_y = json.loads(yf.read_text(encoding="utf-8"))
                if (
                    isinstance(raw_y, dict)
                    and raw_y.get("version") == _ANNUAL_REPORT_VERSION
                    and isinstance(raw_y.get("data"), dict)
                    and isinstance(raw_y["data"].get("years"), list)
                ):
                    with _ANNUAL_LOCK:
                        _YEARS_MEM_CACHE[account] = raw_y["data"]
                    return dict(raw_y["data"])
            except (OSError, ValueError):
                pass

    raw = _stats.compute_stats(account, force=force, log=log_fn)
    sns_all = get_sns_annual_all(account, force=force)

    chat_by_year: dict[str, int] = {}
    for mon, cnt in (raw.get("by_month") or {}).items():
        if len(mon) >= 4:
            y = mon[:4]
            chat_by_year[y] = chat_by_year.get(y, 0) + int(cnt or 0)

    sns_years = sns_all.get("years") or {}
    all_years = sorted(set(chat_by_year.keys()) | set(sns_years.keys()), reverse=True)
    items = []
    for y in all_years:
        sy = sns_years.get(y) or {}
        items.append({
            "year": int(y),
            "chat_total": chat_by_year.get(y, 0),
            "sns_total": sy.get("timeline_total", 0),
            "sns_my_posts": sy.get("my_posts", 0),
        })
    result = {
        "account": account,
        "years": items,
        "default_year": items[0]["year"] if items else _dt.date.today().year,
    }
    yf = _annual_years_cache_file(account)
    if yf is not None:
        try:
            _atomic_write_json(yf, {"version": _ANNUAL_REPORT_VERSION, "data": result})
        except OSError:
            pass
    with _ANNUAL_LOCK:
        _YEARS_MEM_CACHE[account] = result
    return dict(result)


def _compute_longest_streak(active_dates: list[str]) -> dict:
    """计算当年最长连续聊天天数及起止日期。"""
    if not active_dates:
        return {"days": 0, "start": "", "end": ""}
    dates = sorted(_dt.date.fromisoformat(d) for d in set(active_dates))
    best_len = cur_len = 1
    best_start = best_end = cur_start = dates[0]
    for i in range(1, len(dates)):
        if (dates[i] - dates[i - 1]).days == 1:
            cur_len += 1
        else:
            cur_len = 1
            cur_start = dates[i]
        if cur_len > best_len or (cur_len == best_len and dates[i] > best_end):
            best_len = cur_len
            best_start = cur_start
            best_end = dates[i]
    return {
        "days": best_len,
        "start": best_start.isoformat(),
        "end": best_end.isoformat(),
    }


def _build_persona(chat: dict, sns_year: dict | None) -> dict:
    """基于真实年度统计推导主画像称号与 3~4 个趣味微标签。"""
    total = chat.get("total") or 0
    late_ratio = (chat.get("late_night") or {}).get("ratio") or 0
    active_days = chat.get("active_days") or 0
    days_in_year = chat.get("days_in_year") or 365
    attendance = active_days / days_in_year if days_in_year else 0
    top_contacts = chat.get("top_contacts") or []
    top1_share = top_contacts[0]["share"] if top_contacts else 0
    weekend_ratio = chat.get("weekend_ratio") or 0
    type_groups = {g["key"]: g["count"] for g in (chat.get("type_groups") or [])}
    visual_ratio = ((type_groups.get("image", 0) + type_groups.get("video", 0)
                     + type_groups.get("sticker", 0)) / total * 100) if total else 0
    voice_cnt = type_groups.get("voice", 0)
    my_posts = (sns_year or {}).get("my_posts") or 0
    sns_total = (sns_year or {}).get("timeline_total") or 0

    # 选主称号
    if total == 0 and sns_total > 0:
        title = "朋友圈观察家"
        subtitle = f"这一年安静潜水，在朋友圈留下了 {sns_total} 条动态足迹"
    elif late_ratio >= 16:
        title = "深夜灵魂捕手"
        subtitle = f"凌晨 0～5 点发出/收到 {late_ratio:.1f}% 的消息，夜深人静时思绪最活跃"
    elif top1_share >= 42 and top_contacts:
        title = "专属频道守护者"
        subtitle = f"与 {top_contacts[0]['name']} 的对话占全年私聊的 {top1_share:.1f}%"
    elif attendance >= 0.88:
        title = "全勤社交达人"
        subtitle = f"全年 {active_days} 天在线互动，几乎每天都在微信里留下温度"
    elif visual_ratio >= 32:
        title = "画面感表达者"
        subtitle = f"图片、视频与表情占比达 {visual_ratio:.1f}%，能用图说绝不干聊"
    elif my_posts >= 30:
        title = "热忱生活记录家"
        subtitle = f"今年在朋友圈认真记录了 {my_posts} 条生活瞬间"
    elif total >= 50000:
        title = "高能话痨引擎"
        subtitle = f"全年累计 {total:,} 条消息，聊天窗口永不冷场"
    else:
        title = "松弛感联络官"
        subtitle = f"全年 {active_days} 天留下对话，不紧不慢，恰到好处"

    # 生成趣味微标签（全部附真实数据）
    tags = []
    if late_ratio >= 10:
        tags.append(f"🌙 夜猫指数 {late_ratio:.1f}%")
    elif (chat.get("peak_hour") or 0) in range(8, 12):
        tags.append(f"☀️ 早鸟峰值 {chat['peak_hour']:02d}:00")
    else:
        tags.append(f"⚡ 高频时段 {chat.get('peak_hour', 0):02d}:00")

    streak = (chat.get("longest_streak") or {}).get("days") or 0
    if streak >= 7:
        tags.append(f"🔥 最长连聊 {streak} 天")

    if weekend_ratio >= 34:
        tags.append(f"🎉 周末社交派 ({weekend_ratio:.0f}%)")
    elif total > 0:
        tags.append(f"💼 工作日主力 ({100 - weekend_ratio:.0f}%)")

    if voice_cnt >= 200:
        tags.append(f"🎙️ 语音达人 {voice_cnt:,} 条")
    elif visual_ratio >= 20:
        tags.append(f"🖼️ 斗图/晒图 {visual_ratio:.0f}%")

    if my_posts > 0:
        tags.append(f"🌅 发圈 {my_posts} 条")
    elif sns_total > 0:
        tags.append(f"👀 刷圈 {sns_total:,} 条")

    return {"title": title, "subtitle": subtitle, "tags": tags[:5]}


def build_annual_report(account: str, year: int, force: bool = False, log_fn=None) -> dict:
    """构建指定账号在指定年份的完整年度报告（聊天 + 朋友圈 + 八幕深度分析）。

    持久化成品缓存策略：
    生成完成后会原子落盘至 `<account>/.siwx_annual_report_<year>.json`。
    之后再次打开该年份年度报告时（force=False），直接秒返已生成的快照，
    不再因后台实时同步写入新消息而反复重算；仅当用户主动点击「重新生成」
    （force=True）时才会重新扫库计算并覆盖更新快照。
    """
    year = int(year)
    cache_key = (account, year)

    if not force:
        with _ANNUAL_LOCK:
            mem_hit = _ANNUAL_MEM_CACHE.get(cache_key)
            if mem_hit is not None:
                return {**mem_hit, "from_cache": True}
        rf = _annual_report_cache_file(account, year)
        if rf is not None and rf.is_file():
            try:
                raw_snap = json.loads(rf.read_text(encoding="utf-8"))
                snap_data = raw_snap.get("data") if isinstance(raw_snap, dict) else None
                if (
                    isinstance(raw_snap, dict)
                    and raw_snap.get("version") == _ANNUAL_REPORT_VERSION
                    and isinstance(snap_data, dict)
                    and isinstance(snap_data.get("chat"), dict)
                    and snap_data.get("year") == year
                ):
                    with _ANNUAL_LOCK:
                        _ANNUAL_MEM_CACHE[cache_key] = snap_data
                    if log_fn:
                        log_fn(f"[annual] 命中成品快照缓存 account={account} year={year}")
                    return {**snap_data, "from_cache": True}
            except (OSError, ValueError):
                pass

    raw = _stats.compute_stats(account, force=force, log=log_fn)
    sns_all = get_sns_annual_all(account, force=force)
    name_map = _stats._contact_name_map(account)

    y_prefix = f"{year:04d}-"
    prev_prefix = f"{year - 1:04d}-"
    today = _dt.date.today()
    is_leap = calendar.isleap(year)
    total_days_calendar = 366 if is_leap else 365
    # 若是今年，按截至今天的天数估算覆盖率，但热力图仍展示整年网格
    elapsed_days = (
        (today - _dt.date(year, 1, 1)).days + 1
        if year == today.year
        else total_days_calendar
    )
    elapsed_days = max(1, min(elapsed_days, total_days_calendar))

    # 去年总量（用于计算同比）
    prev_total = sum(
        int(v or 0) for m, v in (raw.get("by_month") or {}).items()
        if m.startswith(prev_prefix)
    )

    by_day = raw.get("by_day") or {}
    total = 0
    by_month = [0] * 12
    by_hour = [0] * 24
    by_weekday = [0] * 7
    type_counts: dict[int, int] = {}
    sessions = set()
    heatmap = []
    active_dates = []
    ts_min = ts_max = 0

    # 深夜 00:00~04:59 统计
    late_total = 0
    late_peak_day = ""
    late_peak_cnt = 0

    # 年度最忙的一天
    busiest_date = ""
    busiest_cnt = 0
    busiest_day_chats: dict[str, int] = {}

    # 每个私聊联系人的年度汇总：总量、陪伴天数、单日峰值、首尾互动日
    contact_total: dict[str, int] = {}
    contact_days: dict[str, int] = {}
    contact_peak: dict[str, tuple[int, str]] = {}
    contact_first: dict[str, str] = {}
    contact_last: dict[str, str] = {}

    for day, d in sorted(by_day.items()):
        if not day.startswith(y_prefix):
            continue
        day_total = int(d.get("total") or 0)
        if day_total <= 0:
            continue
        total += day_total
        active_dates.append(day)
        heatmap.append([day, day_total])

        try:
            mon_idx = int(day[5:7]) - 1
            if 0 <= mon_idx < 12:
                by_month[mon_idx] += day_total
        except ValueError:
            pass

        d_hours = d.get("by_hour") or [0] * 24
        for i, v in enumerate(d_hours):
            if i < 24:
                by_hour[i] += v
        day_late = sum(d_hours[:5])
        late_total += day_late
        if day_late > late_peak_cnt:
            late_peak_cnt = day_late
            late_peak_day = day

        for i, v in enumerate(d.get("by_weekday") or [0] * 7):
            if i < 7:
                by_weekday[i] += v

        for k, v in (d.get("type_counts") or {}).items():
            ki = int(k)
            type_counts[ki] = type_counts.get(ki, 0) + v

        for tbl in (d.get("sessions") or ()):
            sessions.add(tbl)

        mn, mx = d.get("ts_min") or 0, d.get("ts_max") or 0
        if mn and (not ts_min or mn < ts_min):
            ts_min = mn
        if mx > ts_max:
            ts_max = mx

        d_chats = d.get("by_chat") or {}
        if day_total > busiest_cnt:
            busiest_cnt = day_total
            busiest_date = day
            busiest_day_chats = dict(d_chats)

        for un, c_cnt in d_chats.items():
            if c_cnt <= 0:
                continue
            contact_total[un] = contact_total.get(un, 0) + c_cnt
            contact_days[un] = contact_days.get(un, 0) + 1
            prev_p = contact_peak.get(un)
            if prev_p is None or c_cnt > prev_p[0]:
                contact_peak[un] = (c_cnt, day)
            if un not in contact_first:
                contact_first[un] = day
            contact_last[un] = day

    # 私聊亲密榜 Top 12
    private_total = sum(contact_total.values()) or 1
    top_contacts = []
    for un, cnt in sorted(contact_total.items(), key=lambda x: -x[1])[:12]:
        pk_cnt, pk_day = contact_peak.get(un, (0, ""))
        top_contacts.append({
            "wxid": un,
            "name": name_map.get(un, un),
            "count": cnt,
            "share": round(cnt / private_total * 100, 1),
            "active_days": contact_days.get(un, 0),
            "peak_day": pk_day,
            "peak_day_count": pk_cnt,
            "first_day": contact_first.get(un, ""),
            "last_day": contact_last.get(un, ""),
        })

    # 最忙那天聊得最多的人
    busiest_top = None
    if busiest_day_chats:
        b_un, b_cnt = max(busiest_day_chats.items(), key=lambda x: x[1])
        busiest_top = {"wxid": b_un, "name": name_map.get(b_un, b_un), "count": b_cnt}

    # 最忙月与最静月（仅在有数据的月份中选最静月，避免未来未到月份为 0）
    non_zero_months = [(i, v) for i, v in enumerate(by_month) if v > 0]
    busiest_month = None
    quietest_month = None
    if non_zero_months:
        bm_i, bm_v = max(non_zero_months, key=lambda x: x[1])
        qm_i, qm_v = min(non_zero_months, key=lambda x: x[1])
        busiest_month = {"month": f"{year:04d}-{bm_i + 1:02d}", "label": f"{bm_i + 1} 月", "count": bm_v}
        quietest_month = {"month": f"{year:04d}-{qm_i + 1:02d}", "label": f"{qm_i + 1} 月", "count": qm_v}

    weekend_msgs = by_weekday[5] + by_weekday[6]
    weekend_ratio = round(weekend_msgs / total * 100, 1) if total else 0.0
    late_ratio = round(late_total / total * 100, 1) if total else 0.0
    yoy_pct = round((total - prev_total) / prev_total * 100, 1) if prev_total > 0 else None

    chat_section = {
        "total": total,
        "prev_year_total": prev_total,
        "yoy_pct": yoy_pct,
        "active_days": len(active_dates),
        "days_in_year": elapsed_days,
        "calendar_days": total_days_calendar,
        "per_active_day": round(total / len(active_dates), 1) if active_dates else 0,
        "chat_count": len(sessions),
        "private_chat_count": len(contact_total),
        "span": {"min": ts_min, "max": ts_max},
        "longest_streak": _compute_longest_streak(active_dates),
        "busiest_day": {
            "date": busiest_date,
            "count": busiest_cnt,
            "top_contact": busiest_top,
        },
        "busiest_month": busiest_month,
        "quietest_month": quietest_month,
        "by_month": [
            {"month": f"{year:04d}-{i + 1:02d}", "label": f"{i + 1}月", "count": by_month[i]}
            for i in range(12)
        ],
        "by_hour": by_hour,
        "peak_hour": by_hour.index(max(by_hour)) if any(by_hour) else 0,
        "by_weekday": by_weekday,
        "peak_weekday": by_weekday.index(max(by_weekday)) if any(by_weekday) else 0,
        "weekend_ratio": weekend_ratio,
        "late_night": {
            "count": late_total,
            "ratio": late_ratio,
            "peak_day": late_peak_day,
            "peak_day_count": late_peak_cnt,
        },
        "type_groups": _stats._group_type_counts(type_counts),
        "top_contacts": top_contacts,
        "heatmap": heatmap,
    }

    sns_year = (sns_all.get("years") or {}).get(str(year))
    if sns_all.get("available"):
        if sns_year is None:
            sns_section = {
                "available": True,
                "timeline_total": 0,
                "active_friends": 0,
                "by_month": [0] * 12,
                "by_hour": [0] * 24,
                "peak_hour": 0,
                "my_posts": 0,
                "my_images": 0,
                "my_videos": 0,
                "my_live_photos": 0,
                "my_likes_received": 0,
                "my_comments_received": 0,
                "my_likes_given": 0,
                "my_comments_given": 0,
                "my_by_month": [0] * 12,
                "top_posts": [],
                "top_likers": [],
                "top_commenters": [],
                "top_posters": [],
                "locations": [],
            }
        else:
            sns_section = {"available": True, **sns_year}
    else:
        sns_section = {"available": False}

    # 账号本人展示昵称
    owner_name = account
    for cand in _owner_candidates(account):
        if cand in name_map:
            owner_name = name_map[cand]
            break

    persona = _build_persona(chat_section, sns_year)
    wrapped = None
    try:
        from siwx import annual_wrapped
        wrapped = annual_wrapped.get_wrapped_data(account, year, force=force)
    except Exception as e:
        log.warn("stats", f"[annual] 八幕深度分析计算失败，降级基础年报: {e}")

    pay_section: dict = {"available": False, "year": year}
    try:
        from siwx import pay_ledger
        pay_section = pay_ledger.get_annual_pay_summary(account, year, acc_dir=_stats._acc_dir(account))
    except Exception as e:
        log.detailed("stats", f"[annual] 年度消费摘要跳过: {e}")

    report = {
        "account": account,
        "owner_name": owner_name,
        "year": year,
        "generated_at": int(time.time()),
        "persona": persona,
        "chat": chat_section,
        "sns": sns_section,
        "pay": pay_section,
        "wrapped": wrapped,
    }
    rf = _annual_report_cache_file(account, year)
    if rf is not None:
        try:
            _atomic_write_json(rf, {"version": _ANNUAL_REPORT_VERSION, "data": report})
        except OSError:
            pass
    with _ANNUAL_LOCK:
        _ANNUAL_MEM_CACHE[cache_key] = report
    return {**report, "from_cache": False}
