"""微信通讯录全景分析与「曾经的好友」找回线索引擎（纯本地只读）。

基于解密后的本地数据库（contact.db / message_*.db / sns.db / head_image.db / watch_history）
将联系人划分为 6 大类别：
- friends   : 当前好友（普通好友 + 企业微信好友）
- groups    : 群聊（含群成员数与消息数）
- official  : 公众号（订阅号）
- service   : 服务号
- former    : 曾经的好友（已从通讯录移除/删除，但本地仍留有删除标记、私聊记录、
              朋友圈动态、当年备注或旧会话痕迹的历史好友；自动附带微信号与「共同群聊」找回线索）
- blacklist : 黑名单（flag & 8 != 0）
"""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from siwx import logger as _slog, sns_archive, validate

_CACHE_LOCK = threading.Lock()
_DIR_CACHE: dict[str, tuple[tuple, dict[str, Any]]] = {}

# 微信内置系统功能号（不归入个人好友或曾经的好友）
_SYSTEM_ACCOUNTS = {
    "filehelper", "fmessage", "floatbottle", "medianote", "newsapp", "weixin",
    "tmessage", "qmessage", "qqmail", "brandsessionholder", "notifymessage",
    "mphelper", "qqsafe", "weibo", "weixinguanhaozhushou",
    "officialaccounts", "service_officialaccounts", "opencustomerservicemsg",
    "exmail_tool", "qbrowser", "shakeapp", "lbsapp", "readerapp", "blogapp",
    "facebookapp", "qqfriend", "masssendapp", "feedsapp", "voipapp", "voiceinputapp",
    "linkedinplugin", "brandservice",
}

TAB_LABELS = {
    "friends": "好友",
    "groups": "群聊",
    "official": "公众号",
    "service": "服务号",
    "former": "曾经的好友",
    "peer_removed": "被删 / 拒收",
    "blacklist": "黑名单",
}


def _fmt_ts(ts: int) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return ""


def _decode_sys_text(raw: Any) -> str:
    """解码微信 4.x 系统提示内容（自动处理 zstd 压缩 BLOB）。"""
    if raw is None:
        return ""
    try:
        from siwx import api_chat
        return api_chat._decode_content(raw)
    except Exception:
        if isinstance(raw, memoryview):
            raw = raw.tobytes()
        return raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)


def _dir_signature(acc: Path) -> tuple:
    """通讯录缓存签名：以 contact.db / sns.db / head_image.db 为主，避免实时消息频繁击穿缓存。"""
    items: list[tuple] = []
    for rel in (
        ("contact", "contact.db"),
        ("sns", "sns.db"),
        ("head_image", "head_image.db"),
        ("session", "session.db"),
    ):
        p = acc.joinpath(*rel)
        if p.is_file():
            try:
                st = p.stat()
                items.append((rel[1], st.st_size, st.st_mtime_ns))
            except OSError:
                pass
    return tuple(items)


def _index_msg_tables(acc: Path) -> dict[str, list[Path]]:
    """极速枚举全部 message_*.db 中的 Msg_<md5> 表名归属（仅读 sqlite_master，耗时 ~3ms）。"""
    mapping: dict[str, list[Path]] = {}
    msg_dir = acc / "message"
    if not msg_dir.is_dir():
        return mapping
    for dbp in sorted(msg_dir.glob("message_*.db")):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)) as conn:
                for (tn,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                ):
                    if tn and len(tn) == 36:
                        mapping.setdefault(tn, []).append(dbp)
        except sqlite3.Error:
            continue
    return mapping


def _scan_session_last_ts(acc: Path) -> dict[str, int]:
    """极速从 session/session.db 读取各会话最近聊天时间戳（单表秒读，避免全库 COUNT）。"""
    out: dict[str, int] = {}
    sdb = acc / "session" / "session.db"
    if not sdb.is_file():
        return out
    try:
        with contextlib.closing(sqlite3.connect(f"file:{sdb}?mode=ro", uri=True)) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(SessionTable)")}
            ts_col = "sort_timestamp" if "sort_timestamp" in cols else ("last_timestamp" if "last_timestamp" in cols else None)
            if not ts_col or "username" not in cols:
                return out
            for un, ts in conn.execute(f"SELECT username, {ts_col} FROM SessionTable"):
                if un and ts:
                    out[str(un).strip()] = int(ts)
    except sqlite3.Error:
        pass
    return out


def _scan_peer_anomaly_events(
    acc: Path,
    account: str,
    table_dbs: dict[str, list[Path]],
    private_table_map: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """跨全部 message_*.db 扫描私聊系统提示（local_type=10000），精准识别「对方删了我 / 拉黑了我」。

    跨分片规则：
    - 仅扫描私聊表（private_table_map 已排除群聊、公众号、系统号），彻底杜绝群内转发误报；
    - 汇总全部分片上的最近一次「开启了朋友验证 / 被对方拒收」时间戳，以及最近一次「重新加回好友」
      或「之后对方主动发来非系统消息」的时间戳，准确区分「目前仍单向被删」与「曾被删但已恢复」。
    """
    if not private_table_map:
        return {}

    owners = _clean_owner_aliases(account)
    by_db: dict[Path, list[str]] = {}
    for tn in private_table_map:
        for dbp in table_dbs.get(tn, ()):
            by_db.setdefault(dbp, []).append(tn)

    # 先按表名跨分片汇总系统提示时间戳
    raw_events: dict[str, dict[str, int]] = {}
    db_owner_ids: dict[Path, set[int]] = {}

    for dbp, tables in by_db.items():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)) as conn:
                oids: set[int] = set()
                try:
                    for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                        if un in owners:
                            oids.add(int(rid))
                except sqlite3.Error:
                    pass
                db_owner_ids[dbp] = oids

                for tn in tables:
                    try:
                        rows = conn.execute(
                            f'SELECT create_time, message_content FROM "{tn}" WHERE local_type IN (10000, 10002)'
                        ).fetchall()
                    except sqlite3.Error:
                        continue
                    if not rows:
                        continue
                    del_ts = blk_ts = readd_ts = 0
                    for ct, mc in rows:
                        if not mc:
                            continue
                        s = _decode_sys_text(mc)
                        ts_i = int(ct or 0)
                        if "开启了朋友验证" in s or "你还不是他（她）朋友" in s or "你还不是他(她)朋友" in s:
                            if ts_i > del_ts:
                                del_ts = ts_i
                        elif "被对方拒收" in s or "对方拒收了" in s:
                            if ts_i > blk_ts:
                                blk_ts = ts_i
                        elif "现在可以开始聊天了" in s or "通过了你的朋友验证" in s or "你已添加了" in s:
                            if ts_i > readd_ts:
                                readd_ts = ts_i
                    if del_ts or blk_ts or readd_ts:
                        cur = raw_events.setdefault(tn, {"del_ts": 0, "blk_ts": 0, "readd_ts": 0})
                        if del_ts > cur["del_ts"]:
                            cur["del_ts"] = del_ts
                        if blk_ts > cur["blk_ts"]:
                            cur["blk_ts"] = blk_ts
                        if readd_ts > cur["readd_ts"]:
                            cur["readd_ts"] = readd_ts
        except sqlite3.Error:
            continue

    # 仅对确实命中过「被删/被拒收」的少量私聊表，跨全部分片核查后续是否收到过对方回复
    hit_tables = {tn: ev for tn, ev in raw_events.items() if ev["del_ts"] or ev["blk_ts"]}
    if not hit_tables:
        return {}

    peer_reply_ts: dict[str, int] = {}
    check_by_db: dict[Path, list[tuple[str, int]]] = {}
    for tn, ev in hit_tables.items():
        ev_ts = max(ev["del_ts"], ev["blk_ts"])
        for dbp in table_dbs.get(tn, ()):
            check_by_db.setdefault(dbp, []).append((tn, ev_ts))

    for dbp, pairs in check_by_db.items():
        oids = db_owner_ids.get(dbp, set())
        try:
            with contextlib.closing(sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)) as conn:
                for tn, ev_ts in pairs:
                    try:
                        for ct, rsid in conn.execute(
                            f'SELECT create_time, real_sender_id FROM "{tn}" '
                            f'WHERE create_time > ? AND local_type != 10000 ORDER BY create_time DESC LIMIT 40',
                            (ev_ts,),
                        ):
                            if int(rsid or 0) not in oids:
                                t_i = int(ct or 0)
                                if t_i > peer_reply_ts.get(tn, 0):
                                    peer_reply_ts[tn] = t_i
                                break
                    except sqlite3.Error:
                        continue
        except sqlite3.Error:
            continue

    result: dict[str, dict[str, Any]] = {}
    for tn, ev in hit_tables.items():
        un = private_table_map[tn]
        del_ts = ev["del_ts"]
        blk_ts = ev["blk_ts"]
        ev_ts = max(del_ts, blk_ts)
        kind = "blocked" if blk_ts > del_ts else "deleted"
        readd_ts = max(ev["readd_ts"], peer_reply_ts.get(tn, 0))
        recovered = readd_ts > ev_ts
        result[un] = {
            "kind": kind,
            "event_ts": ev_ts,
            "event_text": _fmt_ts(ev_ts),
            "recovered": recovered,
            "recovered_ts": readd_ts if recovered else 0,
            "recovered_text": _fmt_ts(readd_ts) if recovered else "",
        }
    return result


def _query_exact_dm_stats(table_dbs: dict[str, list[Path]], target_tables: set[str]) -> dict[str, tuple[int, int]]:
    """仅对指定目标表（如「曾经的好友」/「黑名单」等少量候选）做精确消息数与最后时间统计。"""
    if not target_tables:
        return {}
    by_db: dict[Path, list[str]] = {}
    for tn in target_tables:
        for dbp in table_dbs.get(tn, ()):
            by_db.setdefault(dbp, []).append(tn)

    stats: dict[str, tuple[int, int]] = {}
    for dbp, tables in by_db.items():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)) as conn:
                for tn in tables:
                    try:
                        row = conn.execute(f'SELECT COUNT(*), MAX(create_time) FROM "{tn}"').fetchone()
                    except sqlite3.Error:
                        continue
                    if not row:
                        continue
                    cnt = int(row[0] or 0)
                    last_ts = int(row[1] or 0)
                    if cnt <= 0:
                        continue
                    prev = stats.get(tn)
                    stats[tn] = (cnt, last_ts) if prev is None else (prev[0] + cnt, max(prev[1], last_ts))
        except sqlite3.Error:
            continue
    return stats


def _scan_sns_counts(acc: Path, account: str) -> dict[str, int]:
    """统计每个好友在 sns.db 及永久归档库中的朋友圈动态条数。"""
    counts: dict[str, int] = {}
    sns_db = acc / "sns" / "sns.db"
    if sns_db.is_file():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{sns_db}?mode=ro", uri=True)) as conn:
                for u, n in conn.execute("SELECT user_name, COUNT(*) FROM SnsTimeLine GROUP BY user_name"):
                    if u:
                        counts[str(u).strip()] = int(n or 0)
        except sqlite3.Error:
            pass
    try:
        for aa in sns_archive.iter_archived_authors(account):
            u = aa.get("username") or ""
            if u:
                counts[u] = max(counts.get(u, 0), int(aa.get("count") or 0))
    except Exception:
        pass
    return counts


def _scan_avatar_set(acc: Path) -> set[str]:
    found: set[str] = set()
    hdb = acc / "head_image" / "head_image.db"
    if not hdb.is_file():
        return found
    try:
        with contextlib.closing(sqlite3.connect(f"file:{hdb}?mode=ro", uri=True)) as conn:
            for (u,) in conn.execute("SELECT username FROM head_image"):
                if u:
                    found.add(str(u).strip())
    except sqlite3.Error:
        pass
    return found


def _load_removed_from_watch(account: str) -> dict[str, dict[str, Any]]:
    """从本地 watch_history 联系人变动追踪库拉取历史被移除好友记录。"""
    out: dict[str, dict[str, Any]] = {}
    try:
        from siwx import watch_history
        res = watch_history.list_contact_events(account, limit=500)
        events = res.get("items") if isinstance(res, dict) else (res or [])
        for ev in events:
            if not isinstance(ev, dict):
                continue
            kind = ev.get("kind") or ev.get("event_type") or ""
            if kind in ("removed", "friend_removed") and ev.get("username"):
                un = str(ev["username"]).strip()
                if un not in out:
                    out[un] = ev
    except Exception:
        pass
    return out


def _clean_owner_aliases(account: str) -> set[str]:
    clean = account
    if "_" in account and len(account.rsplit("_", 1)[-1]) == 4:
        clean = account.rsplit("_", 1)[0]
    return {account, clean}


def _display_name(remark: str, nick: str, alias: str, username: str) -> str:
    for v in (remark, nick, alias):
        s = (v or "").strip()
        if s and s != username and "\ufffd" not in s:
            return s
    return username


def _build_directory_uncached(acc: Path, account: str) -> dict[str, Any]:
    cdb = acc / "contact" / "contact.db"
    if not cdb.is_file():
        return {
            "ok": True,
            "has_db": False,
            "counts": {k: 0 for k in TAB_LABELS},
            "buckets": {k: [] for k in TAB_LABELS},
            "notice": "当前账号目录中暂无已解密的 contact.db 通讯录数据库",
        }

    table_dbs = _index_msg_tables(acc)
    session_last_ts = _scan_session_last_ts(acc)
    sns_counts = _scan_sns_counts(acc, account)
    avatar_set = _scan_avatar_set(acc)
    removed_watch = _load_removed_from_watch(account)
    owners = _clean_owner_aliases(account)

    contacts_rows: list[tuple] = []
    biz_types: dict[str, int] = {}
    room_member_counts: dict[str, int] = {}
    user_common_groups: dict[str, list[str]] = {}
    room_names: dict[str, str] = {}

    try:
        with contextlib.closing(sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)) as conn:
            # 1. 公众号 / 服务号细分类型表
            try:
                for bun, btype in conn.execute("SELECT username, type FROM biz_info"):
                    if bun:
                        biz_types[str(bun).strip()] = int(btype or 0)
            except sqlite3.Error:
                pass

            # 2. 读取全部 contact 主表
            cols = {r[1] for r in conn.execute("PRAGMA table_info(contact)")}
            sel_cols = [
                "id", "username", "local_type", "alias", "flag", "delete_flag",
                "verify_flag", "remark", "nick_name", "pin_yin_initial", "quan_pin",
                "description" if "description" in cols else "''",
            ]
            contacts_rows = list(conn.execute(f"SELECT {', '.join(sel_cols)} FROM contact"))

            id_to_un: dict[int, str] = {}
            for row in contacts_rows:
                cid, un = int(row[0] or 0), str(row[1] or "").strip()
                if not un:
                    continue
                id_to_un[cid] = un
                if un.endswith("@chatroom"):
                    room_names[un] = _display_name(row[7] or "", row[8] or "", row[3] or "", un)

            # 3. 共同群聊映射：chatroom_member -> (room_id -> chat_room.username, member_id -> contact.username)
            try:
                room_id_to_un: dict[int, str] = {}
                for rid, run in conn.execute("SELECT id, username FROM chat_room"):
                    run_s = str(run or "").strip()
                    if run_s.endswith("@chatroom"):
                        room_id_to_un[int(rid)] = run_s
                for rid, mid in conn.execute("SELECT room_id, member_id FROM chatroom_member"):
                    r_un = room_id_to_un.get(int(rid))
                    if not r_un:
                        continue
                    room_member_counts[r_un] = room_member_counts.get(r_un, 0) + 1
                    m_un = id_to_un.get(int(mid))
                    if m_un and not m_un.endswith("@chatroom"):
                        lst = user_common_groups.setdefault(m_un, [])
                        if len(lst) < 8 and r_un not in lst:
                            lst.append(r_un)
            except sqlite3.Error:
                pass
    except sqlite3.Error as e:
        _slog.warn("contacts", f"读取 contact.db 失败 account={account}: {e}")
        return {
            "ok": False,
            "has_db": False,
            "error": f"读取通讯录数据库失败：{e}",
            "counts": {k: 0 for k in TAB_LABELS},
            "buckets": {k: [] for k in TAB_LABELS},
        }

    # 构造私聊表映射（排除群聊/公众号/系统号），用于扫描「对方删了我 / 被对方拒收」铁证
    private_table_map: dict[str, str] = {}
    exact_targets: set[str] = set()
    for row in contacts_rows:
        un = str(row[1] or "").strip()
        if not un or un.endswith("@chatroom") or un.startswith("gh_") or un in _SYSTEM_ACCOUNTS or un in owners:
            continue
        lt_i, flg_i, df_i, vf_i = int(row[2] or 0), int(row[4] or 0), int(row[5] or 0), int(row[6] or 0)
        if vf_i != 0:
            continue
        tn = "Msg_" + hashlib.md5(un.encode("utf-8")).hexdigest()
        if tn in table_dbs:
            private_table_map[tn] = un
        is_black = bool(flg_i & 8)
        is_active_friend = (lt_i in (1, 5)) and df_i == 0 and not is_black
        if not is_active_friend and tn in table_dbs:
            exact_targets.add(tn)
    for un in removed_watch:
        tn = "Msg_" + hashlib.md5(un.encode("utf-8")).hexdigest()
        if tn in table_dbs:
            private_table_map.setdefault(tn, un)
            exact_targets.add(tn)

    peer_anomalies = _scan_peer_anomaly_events(acc, account, table_dbs, private_table_map)
    for un in peer_anomalies:
        tn = "Msg_" + hashlib.md5(un.encode("utf-8")).hexdigest()
        if tn in table_dbs:
            exact_targets.add(tn)
    exact_dm_stats = _query_exact_dm_stats(table_dbs, exact_targets)

    buckets: dict[str, list[dict[str, Any]]] = {k: [] for k in TAB_LABELS}
    seen_uns: set[str] = set()

    for row in contacts_rows:
        _cid, raw_un, lt, alias, flag, df, vf, remark, nick, py_init, qpin, desc = row
        un = str(raw_un or "").strip()
        if not un or un in seen_uns or un in _SYSTEM_ACCOUNTS or un in owners:
            continue
        seen_uns.add(un)

        lt_i = int(lt or 0)
        flg_i = int(flag or 0)
        df_i = int(df or 0)
        vf_i = int(vf or 0)
        alias_s = str(alias or "").strip()
        remark_s = str(remark or "").strip()
        nick_s = str(nick or "").strip()
        desc_s = str(desc or "").strip()
        disp = _display_name(remark_s, nick_s, alias_s, un)

        tbl_name = "Msg_" + hashlib.md5(un.encode("utf-8")).hexdigest()
        if tbl_name in exact_dm_stats:
            dm_cnt, dm_last_ts = exact_dm_stats[tbl_name]
        else:
            dm_last_ts = session_last_ts.get(un, 0)
            dm_cnt = 1 if (tbl_name in table_dbs and dm_last_ts > 0) else 0
            # 对好友/群聊不在列表里做全表 COUNT，标记 has_chat 即可供一键跳聊天
        has_msg_table = tbl_name in table_dbs
        sns_cnt = sns_counts.get(un, 0)
        has_ava = un in avatar_set
        is_wecom = un.endswith("@openim")

        base_item: dict[str, Any] = {
            "username": un,
            "display": disp,
            "nick_name": nick_s,
            "remark": remark_s,
            "alias": alias_s,
            "description": desc_s[:160],
            "pinyin": f"{py_init or ''} {qpin or ''}".strip().lower(),
            "has_avatar": has_ava,
            "is_wecom": is_wecom,
            "has_chat": has_msg_table or dm_last_ts > 0,
            "dm_count": dm_cnt if tbl_name in exact_dm_stats else 0,
            "dm_last_ts": dm_last_ts,
            "dm_last_text": _fmt_ts(dm_last_ts),
            "sns_count": sns_cnt,
            "delete_flag": df_i,
            "local_type": lt_i,
        }

        # 1) 群聊
        if un.endswith("@chatroom"):
            base_item["category"] = "groups"
            base_item["category_label"] = "群聊"
            base_item["member_count"] = room_member_counts.get(un, 0)
            buckets["groups"].append(base_item)
            continue

        # 2) 公众号 / 服务号
        if un.startswith("gh_") or vf_i != 0:
            btype = biz_types.get(un)
            # 微信 4.x biz_info.type=1 多为服务号；其余（0/2/3）及未知 verify_flag!=24 归公众号
            is_service = (btype == 1) or (btype is None and vf_i == 24)
            cat = "service" if is_service else "official"
            base_item["category"] = cat
            base_item["category_label"] = TAB_LABELS[cat]
            buckets[cat].append(base_item)
            continue

        # 3) 附加「对方曾删我 / 拉黑拒收」交叉取证（适用于好友、曾经的好友、黑名单）
        anomaly = peer_anomalies.get(un)
        if anomaly:
            cgroups_a = [
                {"chat": g, "name": room_names.get(g) or g}
                for g in user_common_groups.get(un, [])[:6]
            ]
            is_still_friend = (lt_i in (1, 5) and df_i == 0 and not bool(flg_i & 8))
            is_blk_ev = (anomaly["kind"] == "blocked")
            ev_date = (anomaly["event_text"] or "")[:10]
            if anomaly["recovered"]:
                rel_dir = "peer_removed_recovered"
                rel_label = f"曾被对方{'拒收' if is_blk_ev else '删除'}（已恢复）"
                an_reasons = [
                    f"{'触发拒收' if is_blk_ev else '触发朋友验证'}：{anomaly['event_text']}",
                    f"后续已恢复聊天（{anomaly['recovered_text'][:10]}）" if anomaly["recovered_text"] else "后续已恢复聊天",
                ]
            else:
                rel_dir = "peer_blocked_me" if is_blk_ev else "peer_deleted_me"
                rel_label = (
                    ("对方已拉黑你" if is_blk_ev else "对方已将你删除")
                    + (" · 仍在你好友列表" if is_still_friend else " · 你也已移除")
                )
                an_reasons = [
                    f"{'被对方拒收（拉黑）' if is_blk_ev else '触发朋友验证（被对方删除）'}：{anomaly['event_text']}",
                    "目前仍在你的好友列表中" if is_still_friend else "你随后也已将其移出通讯录",
                ]
            if dm_cnt > 0:
                an_reasons.append(f"共 {dm_cnt} 条私聊记录")
            if sns_cnt > 0:
                an_reasons.append(f"{sns_cnt} 条朋友圈")
            if cgroups_a:
                an_reasons.append(f"{len(cgroups_a)} 个共同群聊")
            peer_item = {
                **base_item,
                "category": "peer_removed",
                "category_label": rel_label,
                "delete_direction": rel_dir,
                "delete_direction_label": rel_label,
                "anomaly": anomaly,
                "still_in_friends": is_still_friend,
                "common_groups": cgroups_a,
                "reasons": an_reasons,
            }
            buckets["peer_removed"].append(peer_item)
            # 也把删除方向信息透传给原对象（用于好友/曾经的好友卡片标注）
            base_item["anomaly"] = anomaly
            base_item["delete_direction"] = rel_dir
            base_item["delete_direction_label"] = (
                f"对方曾{'拒收' if is_blk_ev else '删过你'} ({ev_date})"
                if not anomaly["recovered"]
                else f"曾被对方删过 ({ev_date}，后已重加)"
            )

        # 4) 黑名单（flag 第 4 位 bit3=8）
        is_black = bool(flg_i & 8)
        if is_black:
            cgroups = [
                {"chat": g, "name": room_names.get(g) or g}
                for g in user_common_groups.get(un, [])[:6]
            ]
            base_item["category"] = "blacklist"
            base_item["category_label"] = "黑名单"
            base_item["delete_direction"] = "i_blocked_peer"
            base_item["delete_direction_label"] = "我拉黑了对方"
            base_item["common_groups"] = cgroups
            reasons = ["我将其加入黑名单"]
            if dm_cnt > 0:
                reasons.append(f"{dm_cnt} 条历史私聊")
            if sns_cnt > 0:
                reasons.append(f"{sns_cnt} 条朋友圈")
            if remark_s:
                reasons.append("留有备注")
            base_item["reasons"] = reasons
            buckets["blacklist"].append(base_item)
            continue

        # 5) 当前好友（普通好友 local_type=1 或 企业微信好友 local_type=5，且未删除）
        if lt_i in (1, 5) and df_i == 0:
            base_item["category"] = "friends"
            base_item["category_label"] = "企业微信" if is_wecom else "好友"
            buckets["friends"].append(base_item)
            continue

        # 6) 曾经的好友（严格依赖多重本地证据，排除 2 万多条无关纯群友）
        reasons: list[str] = []
        score = 0
        if anomaly and not anomaly["recovered"]:
            is_blk_ev = anomaly["kind"] == "blocked"
            reasons.append(f"{'对方曾拒收（拉黑）' if is_blk_ev else '对方曾删过你'} · {anomaly['event_text'][:10]}")
            score += 55
        elif df_i != 0:
            reasons.append("微信已标记删除")
            score += 40
        if un in removed_watch:
            reasons.append("留痕库记录曾移除")
            score += 40
        if dm_cnt > 0:
            reasons.append(f"{dm_cnt} 条历史私聊")
            score += 35 + min(30, dm_cnt)
        if sns_cnt > 0:
            reasons.append(f"{sns_cnt} 条朋友圈")
            score += 25
        if remark_s:
            reasons.append("留有当年备注")
            score += 20
        if (lt_i == 3 and (flg_i & 2) != 0) or lt_i == 2:
            reasons.append("保留旧会话记录")
            score += 15

        if not reasons:
            # 纯陌生群成员或无任何互动残留，不污染「曾经的好友」
            continue

        cgroups = [
            {"chat": g, "name": room_names.get(g) or g}
            for g in user_common_groups.get(un, [])[:6]
        ]
        if cgroups:
            reasons.append(f"{len(cgroups)} 个共同群聊")
            score += 18
        if alias_s:
            score += 15

        base_item["category"] = "former"
        base_item["category_label"] = "曾经的好友"
        if not base_item.get("delete_direction"):
            # 未检测到对方删我系统提示时，微信只有用户主动删除对方才会将其移出 contact 好友状态
            base_item["delete_direction"] = "i_deleted_peer"
            base_item["delete_direction_label"] = "我删除了对方（本地移除）"
        base_item["reasons"] = reasons
        base_item["common_groups"] = cgroups
        base_item["_score"] = score
        buckets["former"].append(base_item)

    # 补充：仅存在于 watch_history 移除记录里、但已被彻底清出 contact 表的老好友
    for un, ev in removed_watch.items():
        if un in seen_uns or un in _SYSTEM_ACCOUNTS or un in owners or un.endswith("@chatroom"):
            continue
        disp = str(ev.get("display") or un)
        tbl_name = "Msg_" + hashlib.md5(un.encode("utf-8")).hexdigest()
        dm_cnt, dm_last_ts = exact_dm_stats.get(tbl_name, (0, session_last_ts.get(un, 0)))
        sns_cnt = sns_counts.get(un, 0)
        cgroups = [
            {"chat": g, "name": room_names.get(g) or g}
            for g in user_common_groups.get(un, [])[:6]
        ]
        reasons = ["留痕库记录曾移除"]
        if dm_cnt > 0:
            reasons.append(f"{dm_cnt} 条历史私聊")
        if sns_cnt > 0:
            reasons.append(f"{sns_cnt} 条朋友圈")
        if cgroups:
            reasons.append(f"{len(cgroups)} 个共同群聊")
        buckets["former"].append({
            "username": un,
            "display": disp,
            "nick_name": disp,
            "remark": "",
            "alias": "",
            "description": str(ev.get("detail") or ""),
            "pinyin": "",
            "has_avatar": un in avatar_set,
            "is_wecom": un.endswith("@openim"),
            "dm_count": dm_cnt,
            "dm_last_ts": dm_last_ts,
            "dm_last_text": _fmt_ts(dm_last_ts),
            "sns_count": sns_cnt,
            "delete_flag": 1,
            "local_type": 0,
            "category": "former",
            "category_label": "曾经的好友",
            "delete_direction": "i_deleted_peer",
            "delete_direction_label": "我删除了对方（留痕捕获）",
            "reasons": reasons,
            "common_groups": cgroups,
            "_score": 50 + dm_cnt,
        })

    # 各分类智能排序
    buckets["friends"].sort(key=lambda x: (-x["dm_last_ts"], -x["dm_count"], x["display"]))
    buckets["groups"].sort(key=lambda x: (-x["dm_last_ts"], -x["member_count"], x["display"]))
    buckets["official"].sort(key=lambda x: (-x["dm_last_ts"], -x["dm_count"], x["display"]))
    buckets["service"].sort(key=lambda x: (-x["dm_last_ts"], -x["dm_count"], x["display"]))
    buckets["former"].sort(key=lambda x: (-x.get("_score", 0), -x["dm_last_ts"], -x["dm_count"], x["display"]))
    # 被删/拒收：仍处于单向被删/拒收置顶，其次按触发时间由近到远排序
    buckets["peer_removed"].sort(
        key=lambda x: (
            1 if (x.get("anomaly") or {}).get("recovered") else 0,
            -((x.get("anomaly") or {}).get("event_ts") or 0),
            x["display"],
        )
    )
    buckets["blacklist"].sort(key=lambda x: (-x["dm_last_ts"], -x["dm_count"], x["display"]))

    # 去掉内部排序打分字段
    for it in buckets["former"]:
        it.pop("_score", None)

    counts = {k: len(v) for k, v in buckets.items()}
    return {
        "ok": True,
        "has_db": True,
        "counts": counts,
        "buckets": buckets,
        "generated_at": int(time.time()),
    }


def get_directory(account: str, *, force: bool = False) -> dict[str, Any]:
    """获取指定账号的通讯录全部分类数据（带文件签名内存缓存）。"""
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return {
            "ok": False,
            "has_db": False,
            "error": "账号不存在或尚未解密",
            "counts": {k: 0 for k in TAB_LABELS},
            "buckets": {k: [] for k in TAB_LABELS},
        }
    sig = _dir_signature(acc)
    if not force:
        with _CACHE_LOCK:
            hit = _DIR_CACHE.get(account)
            if hit is not None:
                cached_sig, cached_data = hit
                age = time.time() - float(cached_data.get("generated_at") or 0)
                if cached_sig == sig or age < 30.0:
                    return cached_data
    data = _build_directory_uncached(acc, account)
    if data.get("ok"):
        with _CACHE_LOCK:
            _DIR_CACHE[account] = (sig, data)
    return data


def list_contacts(
    account: str,
    *,
    tab: str = "friends",
    q: str = "",
    limit: int = 500,
    force: bool = False,
) -> dict[str, Any]:
    """按分类与搜索词返回联系人列表及全部分类计数。"""
    tab_clean = (tab or "friends").strip().lower()
    if tab_clean not in TAB_LABELS:
        tab_clean = "friends"

    directory = get_directory(account, force=force)
    if not directory.get("ok"):
        return {**directory, "tab": tab_clean, "total": 0, "items": [], "changes_count": 0}
    if not directory.get("has_db"):
        return {**directory, "tab": tab_clean, "total": 0, "items": [], "changes_count": 0}

    rows = directory["buckets"].get(tab_clean) or []
    kw = (q or "").strip().lower()
    if kw:
        filtered = []
        for it in rows:
            hay = " ".join([
                it.get("display") or "",
                it.get("nick_name") or "",
                it.get("remark") or "",
                it.get("alias") or "",
                it.get("username") or "",
                it.get("pinyin") or "",
                it.get("description") or "",
                " ".join(g.get("name") or "" for g in (it.get("common_groups") or [])),
            ]).lower()
            if kw in hay:
                filtered.append(it)
        rows = filtered

    changes_count = 0
    try:
        from siwx import watch_history
        ev_res = watch_history.list_contact_events(account, limit=200)
        changes_count = len(ev_res.get("items") or []) if isinstance(ev_res, dict) else len(ev_res or [])
    except Exception:
        pass

    cap = max(1, min(int(limit or 500), 2000))
    return {
        "ok": True,
        "has_db": True,
        "tab": tab_clean,
        "tab_label": TAB_LABELS[tab_clean],
        "counts": directory["counts"],
        "changes_count": changes_count,
        "total": len(rows),
        "items": rows[:cap],
    }


def export_contacts_bytes(
    account: str,
    *,
    tab: str = "former",
    q: str = "",
    fmt: str = "xlsx",
) -> tuple[bytes, str, str]:
    """将指定分类的联系人名单（如「曾经的好友」）导出为 xlsx / csv / json。"""
    res = list_contacts(account, tab=tab, q=q, limit=2000)
    items = res.get("items") or []
    tab_clean = res.get("tab") or "former"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    fmt_low = (fmt or "xlsx").strip().lower()

    if fmt_low == "json":
        payload = {
            "account": account,
            "category": tab_clean,
            "category_label": TAB_LABELS.get(tab_clean, tab_clean),
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(items),
            "items": items,
        }
        return (
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            "application/json; charset=utf-8",
            f"wechat_contacts_{tab_clean}_{stamp}.json",
        )

    headers = [
        "分类", "删除方向 / 关系状态", "显示名称", "微信昵称", "备注", "微信号", "原始ID",
        "历史私聊条数", "最近聊天时间", "朋友圈条数", "共同群聊", "留痕与找回依据",
    ]

    def _row_values(it: dict[str, Any]) -> list[Any]:
        cgroups = "、".join(g.get("name") or "" for g in (it.get("common_groups") or []) if g.get("name"))
        reasons = "；".join(it.get("reasons") or [])
        return [
            it.get("category_label") or TAB_LABELS.get(tab_clean, ""),
            it.get("delete_direction_label") or "",
            it.get("display") or "",
            it.get("nick_name") or "",
            it.get("remark") or "",
            it.get("alias") or "",
            it.get("username") or "",
            int(it.get("dm_count") or 0),
            it.get("dm_last_text") or "",
            int(it.get("sns_count") or 0),
            cgroups,
            reasons,
        ]

    if fmt_low == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        for it in items:
            writer.writerow(_row_values(it))
        return (
            ("\ufeff" + buf.getvalue()).encode("utf-8"),
            "text/csv; charset=utf-8",
            f"wechat_contacts_{tab_clean}_{stamp}.csv",
        )

    # 默认 Excel (.xlsx)
    from openpyxl import Workbook
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(TAB_LABELS.get(tab_clean, "通讯录")[:30])
    ws.append(headers)
    for it in items:
        ws.append(_row_values(it))
    out = io.BytesIO()
    wb.save(out)
    return (
        out.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"wechat_contacts_{tab_clean}_{stamp}.xlsx",
    )
