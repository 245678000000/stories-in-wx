"""纯本地只读留痕引擎：防撤回原消息捕获 + 联系人/群聊变动时间轴。

完全不 Hook 微信、不注入进程、不修改微信数据库：
1. 防撤回留痕：跟随 live_sync 每次增量解密，滚动记录最近新出现消息的轻量指纹；
   当微信后续把某条消息改写为撤回提示（local_type=10002 / <revokemsg>）时，
   自动匹配留痕库还原被撤回的原内容。
2. 联系人变动时间轴：每次 contact.db 更新时与上一次本地基线快照比对，
   自动记录新增好友、移除好友、备注修改、昵称变更与群成员人数变化。
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from siwx import logger as _slog, paths as _paths, validate

_LOCK = threading.Lock()
_NEWMSGID_RE = re.compile(r"<newmsgid>(\d+)</newmsgid>", re.I)
_REPLACEMSG_RE = re.compile(r"<replacemsg><!\[CDATA\[(.*?)\]\]></replacemsg>", re.S | re.I)
_SENDER_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_\-]+):\n")

# 滚动保留最近 7 天的消息指纹，避免留痕库无限增长
_SEEN_KEEP_SECONDS = 7 * 86400
_SEEN_SCAN_WINDOW = 48 * 3600


def _watch_dir() -> Path:
    d = _paths.data_dir() / "watch_history"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _revoke_db_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    return _watch_dir() / f"{account}_revokes.sqlite"


def _contact_db_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    return _watch_dir() / f"{account}_contacts.sqlite"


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


def _init_revoke_db(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS seen_msgs (
            chat_hash TEXT NOT NULL,
            server_id TEXT NOT NULL,
            local_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            sender TEXT NOT NULL,
            local_type INTEGER NOT NULL,
            text_preview TEXT NOT NULL,
            seen_at INTEGER NOT NULL,
            PRIMARY KEY (chat_hash, server_id, local_id)
        );
        CREATE INDEX IF NOT EXISTS idx_seen_srv ON seen_msgs(chat_hash, server_id);
        CREATE INDEX IF NOT EXISTS idx_seen_lid ON seen_msgs(chat_hash, local_id);
        CREATE INDEX IF NOT EXISTS idx_seen_at ON seen_msgs(seen_at);

        CREATE TABLE IF NOT EXISTS revoked_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_hash TEXT NOT NULL,
            chat TEXT NOT NULL,
            server_id TEXT NOT NULL,
            local_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            sender TEXT NOT NULL,
            orig_text TEXT NOT NULL,
            revoke_notice TEXT NOT NULL,
            captured_at INTEGER NOT NULL,
            UNIQUE(chat_hash, server_id, local_id)
        );
        CREATE INDEX IF NOT EXISTS idx_rev_chat ON revoked_events(chat_hash, ts DESC);
    """)


def _init_contact_db(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS contact_snap (
            username TEXT PRIMARY KEY,
            display TEXT NOT NULL,
            remark TEXT NOT NULL,
            nick_name TEXT NOT NULL,
            is_group INTEGER NOT NULL,
            member_count INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS contact_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL,
            username TEXT NOT NULL,
            display TEXT NOT NULL,
            detail TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_cev_ts ON contact_events(ts DESC);
    """)


def _is_revoke_row(local_type: int, text: str) -> bool:
    base_t = (local_type or 0) & 0xFFFF
    if base_t == 10002 and ("revokemsg" in text or "撤回了一条消息" in text):
        return True
    if base_t == 10000 and "撤回了一条消息" in text:
        return True
    return False


def _clean_preview(local_type: int, raw_text: str) -> tuple[str, str]:
    """剥离群消息发送者前缀并返回 (sender_from_prefix, 可读预览文本)。"""
    text = raw_text or ""
    sender = ""
    m = _SENDER_PREFIX_RE.match(text[:100])
    if m and (m.group(1).startswith("wxid_") or m.group(1).startswith("gh_") or m.group(1).endswith("@chatroom")):
        sender = m.group(1)
        text = text[m.end():]
    base_t = (local_type or 0) & 0xFFFF
    if base_t == 1:
        return sender, text.strip()[:500]
    fallback = {
        3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[动画表情]",
        48: "[位置]", 49: "[链接/文件/卡片]", 50: "[音视频通话]",
    }.get(base_t)
    if fallback:
        title_m = re.search(r"<title>(.*?)</title>", text, re.S)
        if base_t == 49 and title_m:
            title = title_m.group(1).strip()
            if title:
                return sender, f"[卡片/文件] {title[:200]}"
        return sender, fallback
    return sender, text.strip()[:300]


def scan_recent_for_revokes(account: str, acc_dir: Path | None = None) -> dict[str, int]:
    """扫描最近窗口内的解密消息：留存新消息指纹并自动捕获撤回原消息。"""
    if not validate.valid_account(account):
        return {"seen": 0, "captured": 0}
    acc = acc_dir or validate.account_dir(account, must_exist=True)
    if acc is None or not (acc / "message").is_dir():
        return {"seen": 0, "captured": 0}

    from siwx import api_chat

    now = int(time.time())
    cutoff = now - _SEEN_SCAN_WINDOW
    tmap = api_chat._table_to_chat_map(acc)
    by_shard = api_chat.message_tables_by_shard(acc)
    my_base, self_ids = api_chat.self_ids_for(acc, account)

    seen_rows: list[tuple] = []
    revoke_rows: list[tuple] = []

    for db, tables in by_shard.items():
        if db.name.startswith("biz_message"):
            continue
        try:
            with contextlib.closing(_open_ro_db(db)) as conn:
                smap = api_chat._sender_map(conn)
                for table in tables:
                    chat = tmap.get(table, "")
                    if not chat or api_chat._is_official_account(chat):
                        continue
                    is_group = chat.endswith("@chatroom")
                    try:
                        cur = conn.execute(
                            f"SELECT local_id, server_id, local_type, create_time, "
                            f"origin_source, real_sender_id, message_content "
                            f"FROM [{table}] WHERE create_time >= ? "
                            f"ORDER BY create_time DESC LIMIT 400",
                            (cutoff,),
                        )
                    except sqlite3.Error:
                        continue
                    for lid, sid, ltype, ts, origin, rsid, raw in cur:
                        if raw is None:
                            continue
                        text = api_chat._decode_content(raw)
                        if not text:
                            continue
                        sid_s = str(sid or "")
                        lid_i = int(lid or 0)
                        ts_i = int(ts or 0)
                        ltype_i = int(ltype or 0)

                        if _is_revoke_row(ltype_i, text):
                            m_new = _NEWMSGID_RE.search(text)
                            target_sid = m_new.group(1) if m_new else sid_s
                            m_rep = _REPLACEMSG_RE.search(text)
                            notice = (m_rep.group(1).strip() if m_rep else text.strip())[:200]
                            revoke_rows.append((table, chat, target_sid, sid_s, lid_i, ts_i, notice))
                        else:
                            p_sender, preview = _clean_preview(ltype_i, text)
                            if not preview:
                                continue
                            sender = p_sender or api_chat._resolve_row_sender(
                                text, origin, rsid, smap, my_base, self_ids, is_group, chat
                            )
                            seen_rows.append((table, sid_s, lid_i, ts_i, sender, ltype_i, preview, now))
        except sqlite3.Error:
            continue

    captured = 0
    with _LOCK:
        with contextlib.closing(_open_rw_db(_revoke_db_path(account))) as wconn:
            _init_revoke_db(wconn)
            if seen_rows:
                wconn.executemany(
                    """INSERT OR IGNORE INTO seen_msgs
                       (chat_hash, server_id, local_id, ts, sender, local_type, text_preview, seen_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    seen_rows,
                )
            for table, chat, target_sid, sid_s, lid_i, ts_i, notice in revoke_rows:
                hit = None
                if target_sid and target_sid != "0":
                    hit = wconn.execute(
                        """SELECT server_id, local_id, ts, sender, text_preview FROM seen_msgs
                           WHERE chat_hash = ? AND server_id = ? LIMIT 1""",
                        (table, target_sid),
                    ).fetchone()
                if hit is None and lid_i:
                    hit = wconn.execute(
                        """SELECT server_id, local_id, ts, sender, text_preview FROM seen_msgs
                           WHERE chat_hash = ? AND local_id = ? LIMIT 1""",
                        (table, lid_i),
                    ).fetchone()
                if hit is not None:
                    h_sid, h_lid, h_ts, h_sender, h_text = hit
                    cur = wconn.execute(
                        """INSERT OR IGNORE INTO revoked_events
                           (chat_hash, chat, server_id, local_id, ts, sender, orig_text, revoke_notice, captured_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (table, chat, sid_s or h_sid, lid_i or h_lid, ts_i or h_ts,
                         h_sender or "", h_text, notice, now),
                    )
                    if cur.rowcount > 0:
                        captured += 1
            # 定期清理超出滚动窗口的旧指纹（已捕获的 revoked_events 永久保留）
            wconn.execute("DELETE FROM seen_msgs WHERE seen_at < ?", (now - _SEEN_KEEP_SECONDS,))
            wconn.commit()

    if captured:
        _slog.info("watch", f"防撤回留痕新捕获 {captured} 条被撤回的原消息 (account={account})")
    return {"seen": len(seen_rows), "captured": captured}


def attach_revoked_originals(account: str, chat: str, msgs: list[dict]) -> None:
    """为聊天页返回的消息列表挂载被撤回前的原内容（无留痕库时零开销）。"""
    if not msgs or not validate.valid_account(account):
        return
    dbp = _revoke_db_path(account)
    if not dbp.is_file():
        return
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    has_sys = any((m.get("type") in (10000, 10002)) or m.get("kind") == "system" for m in msgs)
    if not has_sys:
        return

    by_sid: dict[str, dict] = {}
    by_lid: dict[int, dict] = {}
    try:
        with contextlib.closing(_open_ro_db(dbp)) as conn:
            for sid, lid, ts, sender, orig_text in conn.execute(
                "SELECT server_id, local_id, ts, sender, orig_text FROM revoked_events WHERE chat_hash = ?",
                (table,),
            ):
                rec = {"text": orig_text, "sender": sender, "ts": ts}
                if sid:
                    by_sid[str(sid)] = rec
                if lid:
                    by_lid[int(lid)] = rec
    except sqlite3.Error:
        return

    if not by_sid and not by_lid:
        return
    for m in msgs:
        if m.get("type") not in (10000, 10002) and m.get("kind") != "system":
            continue
        rec = by_sid.get(str(m.get("platformMessageId") or "")) or by_lid.get(int(m.get("id") or 0))
        if rec:
            m["revoked_original"] = rec


def list_revokes(account: str, limit: int = 100) -> list[dict[str, Any]]:
    """列出本地已捕获的撤回原消息记录（倒序）。"""
    if not validate.valid_account(account):
        return []
    dbp = _revoke_db_path(account)
    if not dbp.is_file():
        return []
    acc = validate.account_dir(account, must_exist=True)
    names = {}
    if acc is not None:
        from siwx import api_chat
        names = api_chat._contact_names(acc)

    out = []
    try:
        with contextlib.closing(_open_ro_db(dbp)) as conn:
            for row in conn.execute(
                """SELECT chat, server_id, local_id, ts, sender, orig_text, revoke_notice, captured_at
                   FROM revoked_events ORDER BY ts DESC, id DESC LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            ):
                chat, sid, lid, ts, sender, orig_text, notice, cap_at = row
                out.append({
                    "chat": chat,
                    "chat_display": names.get(chat, chat),
                    "server_id": sid,
                    "local_id": lid,
                    "ts": ts,
                    "sender": sender,
                    "sender_name": names.get(sender, sender) if sender else "",
                    "orig_text": orig_text,
                    "revoke_notice": notice,
                    "captured_at": cap_at,
                })
    except sqlite3.Error:
        return []
    return out


def check_contact_changes(account: str, acc_dir: Path | None = None) -> dict[str, Any]:
    """比对当前 contact.db 与上次快照，自动记录好友与群聊变动时间轴。"""
    if not validate.valid_account(account):
        return {"baseline": 0, "added_events": 0}
    acc = acc_dir or validate.account_dir(account, must_exist=True)
    if acc is None:
        return {"baseline": 0, "added_events": 0}
    cdb = acc / "contact" / "contact.db"
    if not cdb.is_file():
        return {"baseline": 0, "added_events": 0}

    now = int(time.time())
    cur_map: dict[str, tuple[str, str, str, int, int]] = {}
    try:
        with contextlib.closing(_open_ro_db(cdb)) as conn:
            # 统计各群当前成员数
            room_counts: dict[str, int] = {}
            try:
                for uname, cnt in conn.execute(
                    """SELECT cr.username, COUNT(cm.member_id)
                       FROM chat_room cr
                       LEFT JOIN chatroom_member cm ON cr.id = cm.room_id
                       GROUP BY cr.id"""
                ):
                    u = (uname or "").strip()
                    if u:
                        room_counts[u] = int(cnt or 0)
            except sqlite3.Error:
                pass

            # 仅追踪真实好友与群聊（排除公众号 gh_ 与系统占位）
            for un, remark, nick, alias, ltype, dflag in conn.execute(
                "SELECT username, remark, nick_name, alias, local_type, delete_flag FROM contact"
            ):
                un = (un or "").strip()
                if not un or un.startswith("gh_") or int(dflag or 0) != 0:
                    continue
                is_grp = 1 if (un.endswith("@chatroom") or un.endswith("@im.chatroom")) else 0
                # 普通好友 local_type 通常为 1/2/3；群聊一律保留
                if not is_grp and int(ltype or 0) not in (1, 2, 3, 5):
                    continue
                rm = (remark or "").strip()
                nk = (nick or "").strip()
                al = (alias or "").strip()
                disp = rm or nk or al or un
                mcnt = room_counts.get(un, 0) if is_grp else 0
                cur_map[un] = (disp, rm, nk, is_grp, mcnt)
    except sqlite3.Error as e:
        _slog.detailed("watch", f"读取 contact.db 失败: {e}")
        return {"baseline": 0, "added_events": 0}

    if not cur_map:
        return {"baseline": 0, "added_events": 0}

    events: list[tuple] = []
    with _LOCK:
        with contextlib.closing(_open_rw_db(_contact_db_path(account))) as wconn:
            _init_contact_db(wconn)
            prev_map = {
                row[0]: (row[1], row[2], row[3], int(row[4]), int(row[5]))
                for row in wconn.execute(
                    "SELECT username, display, remark, nick_name, is_group, member_count FROM contact_snap"
                )
            }
            if prev_map:
                # 已有基线：计算精细差异
                for un, (disp, rm, nk, is_grp, mcnt) in cur_map.items():
                    old = prev_map.get(un)
                    if old is None:
                        if is_grp:
                            events.append((now, "room_added", un, disp, f"新加入群聊（当前 {mcnt} 人）"))
                        else:
                            events.append((now, "added", un, disp, f"新增联系人（昵称：{nk or disp}）"))
                    else:
                        o_disp, o_rm, o_nk, o_grp, o_mcnt = old
                        if rm != o_rm and (rm or o_rm):
                            events.append((now, "remark_changed", un, disp, f"备注由「{o_rm or '无'}」改为「{rm or '无'}」"))
                        elif nk != o_nk and nk and o_nk:
                            events.append((now, "nick_changed", un, disp, f"昵称由「{o_nk}」改为「{nk}」"))
                        if is_grp and mcnt != o_mcnt and (mcnt > 0 or o_mcnt > 0):
                            diff = mcnt - o_mcnt
                            sign = f"+{diff}" if diff > 0 else str(diff)
                            events.append((now, "room_members_changed", un, disp, f"群人数变化：{o_mcnt} 人 -> {mcnt} 人（{sign}）"))
                # 检查移除的联系人（单次骤降超过 200 人通常是库未同步完，跳过防误报）
                removed = [u for u in prev_map if u not in cur_map]
                if 0 < len(removed) <= 100:
                    for un in removed:
                        o_disp, _o_rm, _o_nk, o_grp, _o_mcnt = prev_map[un]
                        label = "群聊已退出或移除" if o_grp else "联系人已不在当前通讯录中"
                        events.append((now, "removed", un, o_disp, label))

            if events:
                wconn.executemany(
                    "INSERT INTO contact_events (ts, kind, username, display, detail) VALUES (?, ?, ?, ?, ?)",
                    events,
                )
            # 原子刷新基线快照
            wconn.execute("DELETE FROM contact_snap")
            wconn.executemany(
                """INSERT INTO contact_snap (username, display, remark, nick_name, is_group, member_count, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [(un, d, rm, nk, ig, mc, now) for un, (d, rm, nk, ig, mc) in cur_map.items()],
            )
            wconn.commit()

    if events:
        _slog.info("watch", f"检测到 {len(events)} 条联系人/群聊变动 (account={account})")
    return {"baseline": len(cur_map), "added_events": len(events)}


def list_contact_events(account: str, limit: int = 120) -> dict[str, Any]:
    """返回联系人变动时间轴（若尚未建立基线，先自动建立一次）。"""
    if not validate.valid_account(account):
        return {"baseline_count": 0, "items": []}
    dbp = _contact_db_path(account)
    if not dbp.is_file():
        check_contact_changes(account)
    if not dbp.is_file():
        return {"baseline_count": 0, "items": []}

    items = []
    baseline = 0
    try:
        with contextlib.closing(_open_ro_db(dbp)) as conn:
            row = conn.execute("SELECT COUNT(*) FROM contact_snap").fetchone()
            baseline = int(row[0]) if row else 0
            for ts, kind, un, disp, detail in conn.execute(
                "SELECT ts, kind, username, display, detail FROM contact_events ORDER BY ts DESC, id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ):
                items.append({
                    "ts": ts,
                    "kind": kind,
                    "username": un,
                    "display": disp,
                    "detail": detail,
                })
    except sqlite3.Error:
        return {"baseline_count": 0, "items": []}
    return {"baseline_count": baseline, "items": items}


def scan_recent_peer_anomalies(account: str) -> int:
    """增量扫描近期私聊系统提示，捕获新出现的「对方删除了我 / 被对方拒收」并写入变动时间轴。"""
    if not validate.valid_account(account):
        return 0
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return 0
    msg_dir = acc / "message"
    if not msg_dir.is_dir():
        return 0

    names: dict[str, str] = {}
    md5_to_user: dict[str, str] = {}
    cdb = acc / "contact" / "contact.db"
    if cdb.is_file():
        try:
            with contextlib.closing(_open_ro_db(cdb)) as c:
                for un, remark, nick, alias in c.execute(
                    "SELECT username, remark, nick_name, alias FROM contact"
                ):
                    u = (un or "").strip()
                    if not u or u.endswith("@chatroom") or u.startswith("gh_"):
                        continue
                    disp = next((v.strip() for v in (remark, nick, alias) if v and v.strip() and v.strip() != u), u)
                    names[u] = disp
                    md5_to_user["Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()] = u
        except sqlite3.Error:
            pass
    if not md5_to_user:
        return 0

    from siwx import api_chat

    cutoff = int(time.time()) - _SEEN_SCAN_WINDOW
    found: list[tuple[int, str, str, str, str]] = []
    for dbp in sorted(msg_dir.glob("message_*.db")):
        try:
            with contextlib.closing(_open_ro_db(dbp)) as conn:
                for (tn,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                ):
                    un = md5_to_user.get(tn)
                    if not un:
                        continue
                    try:
                        rows = conn.execute(
                            f'SELECT create_time, message_content FROM "{tn}" '
                            f'WHERE local_type IN (10000, 10002) AND create_time >= ?',
                            (cutoff,),
                        ).fetchall()
                    except sqlite3.Error:
                        continue
                    for ct, mc in rows:
                        if not mc:
                            continue
                        s = api_chat._decode_content(mc)
                        ts_i = int(ct or 0)
                        if "开启了朋友验证" in s or "你还不是他（她）朋友" in s or "你还不是他(她)朋友" in s:
                            found.append((ts_i, "peer_deleted_me", un, names.get(un, un), "发消息触发朋友验证（疑似对方已将你删除）"))
                        elif "被对方拒收" in s or "对方拒收了" in s:
                            found.append((ts_i, "peer_blocked_me", un, names.get(un, un), "消息被对方拒收（疑似对方已将你拉黑）"))
        except sqlite3.Error:
            continue

    if not found:
        return 0

    dbp = _contact_db_path(account)
    added = 0
    with _LOCK:
        with contextlib.closing(_open_rw_db(dbp)) as wconn:
            _init_contact_db(wconn)
            for ts_i, kind, un, disp, detail in found:
                exists = wconn.execute(
                    "SELECT 1 FROM contact_events WHERE kind=? AND username=? AND ABS(ts - ?) <= 60 LIMIT 1",
                    (kind, un, ts_i),
                ).fetchone()
                if not exists:
                    wconn.execute(
                        "INSERT INTO contact_events (ts, kind, username, display, detail) VALUES (?, ?, ?, ?, ?)",
                        (ts_i, kind, un, disp, detail),
                    )
                    added += 1
            if added:
                wconn.commit()
    if added:
        _slog.info("watch", f"新捕获 {added} 条对方删我/拒收关系异常记录 (account={account})")
    return added


def on_sync_updated(account: str, changed_rels: list[str]) -> None:
    """供 live_sync 在增量解密完成后静默调用：按需刷新防撤回、联系人快照与近期被删拒收提示。"""
    if not changed_rels:
        return
    norms = [str(r).replace("\\", "/").lower() for r in changed_rels]
    need_msg = any("message" in n and "fts" not in n and "media" not in n for n in norms)
    need_contact = any("contact" in n and "fts" not in n for n in norms)
    if need_msg:
        try:
            scan_recent_for_revokes(account)
        except Exception as e:
            _slog.detailed("watch", f"防撤回扫描异常: {e}")
        try:
            scan_recent_peer_anomalies(account)
        except Exception as e:
            _slog.detailed("watch", f"被删/拒收监测异常: {e}")
    if need_contact:
        try:
            check_contact_changes(account)
        except Exception as e:
            _slog.detailed("watch", f"联系人变动扫描异常: {e}")
