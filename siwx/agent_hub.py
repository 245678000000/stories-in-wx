"""微信机器人工作台（Agent Hub）：微信官方 iLink Bot 长轮询 + 本地数据 AI 调度引擎。

架构特点：
1. 纯本地出站、主进程内运行：无需开放任何公网/额外本地端口，绝不向外部暴露本地数据库；
2. 走腾讯官方个人号 iLink Bot 协议（ilinkai.weixin.qq.com）：
   扫码绑定 -> 获取 bot_token -> 长轮询 getupdates -> 回传 context_token 发送文字或加密 CDN 图片；
3. 防重复消息保护（SQLite seen_msgs）、对话记录持久化回看、分级结构化运行日志；
4. 统一复用软件内已配置的 AI 引擎（支持 OpenAI / Claude / Ollama / 本机 CLI）与 9 大本地只读数据工具：
   聊天速查、全文检索、群成员、群聊日报高清图回传、消费账本实时查询、通讯录被删排查、朋友圈动态。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import html as _html
import json
import os
import queue
import random
import re
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from siwx import (
    ai_providers,
    ai_runner,
    api_chat,
    contacts,
    daily_render,
    daily_report,
    logger as _slog,
    paths as _paths,
    pay_ledger,
    qr_svg,
    sns,
    stats as _stats,
    validate,
)

ILINK_DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
ILINK_CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_BOT_TYPE = "3"
CHANNEL_VERSION = "0.1.0"

_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_POLL_THREAD: threading.Thread | None = None
_WORK_THREAD: threading.Thread | None = None
_QR_WATCH_SEQ = 0
_WORK_QUEUE: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=64)

_RUNTIME: dict[str, Any] = {
    "hub_running": False,
    "connected": False,
    "connecting": False,
    "bot_id": "",
    "user_id": "",
    "base_url": ILINK_DEFAULT_BASE,
    "account": "",
    "last_poll_at": 0,
    "last_msg_at": 0,
    "last_error": "",
    "qr_token": "",
    "qr_url": "",
    "qr_status": "idle",  # idle | wait | scaned | confirmed | expired
    "qr_created_at": 0,
    "qr_watching": False,
}

# 最多保留日志/对话条数，防止长期运行库文件膨胀
_MAX_LOGS = 500
_MAX_CONVERSATIONS = 200
_MAX_SEEN_KEEP = 5000


def _hub_dir() -> Path:
    d = _paths.data_dir() / "agent_hub"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _session_path() -> Path:
    return _hub_dir() / "session.json"


def _db_path() -> Path:
    return _hub_dir() / "hub.sqlite"


def _images_dir() -> Path:
    d = _hub_dir() / "images"
    d.mkdir(parents=True, exist_ok=True)
    return d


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


def _init_db(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS seen_msgs (
            msg_key TEXT PRIMARY KEY,
            ts INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_seen_ts ON seen_msgs(ts DESC);

        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            source TEXT NOT NULL DEFAULT 'wechat',
            user_id TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '',
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            tools_used TEXT NOT NULL DEFAULT '[]',
            image_file TEXT NOT NULL DEFAULT '',
            duration_ms INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ok'
        );
        CREATE INDEX IF NOT EXISTS idx_conv_ts ON conversations(ts DESC, id DESC);

        CREATE TABLE IF NOT EXISTS hub_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            source TEXT NOT NULL,
            level TEXT NOT NULL,
            message TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_hlog_ts ON hub_logs(id DESC);
    """)


def _fmt_hms(ts: int) -> str:
    lt = time.localtime(int(ts or time.time()))
    return f"{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}"


def _fmt_dt(ts: int) -> str:
    lt = time.localtime(int(ts or time.time()))
    return f"{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d} {lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}"


def add_log(source: str, message: str, level: str = "INFO") -> None:
    """写入 Agent Hub 结构化运行诊断日志（用于页面底部故障诊断面板）。"""
    now = int(time.time())
    src = (source or "系统").strip()[:16]
    lvl = (level or "INFO").strip().upper()[:8]
    msg = str(message or "").strip()[:800]
    if not msg:
        return
    try:
        with contextlib.closing(_open_rw_db(_db_path())) as conn:
            _init_db(conn)
            conn.execute(
                "INSERT INTO hub_logs (ts, source, level, message) VALUES (?, ?, ?, ?)",
                (now, src, lvl, msg),
            )
            conn.execute(
                "DELETE FROM hub_logs WHERE id NOT IN (SELECT id FROM hub_logs ORDER BY id DESC LIMIT ?)",
                (_MAX_LOGS,),
            )
            conn.commit()
    except sqlite3.Error:
        pass
    if lvl == "ERROR":
        _slog.warn("agent-hub", f"[{src}] {msg}")
    else:
        _slog.detailed("agent-hub", f"[{src}] {msg}")


def list_logs(source: str = "", limit: int = 120) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit or 120), 500))
    try:
        p = _db_path()
        if not p.is_file():
            return []
        with contextlib.closing(_open_ro_db(p)) as conn:
            if source and source != "all":
                rows = conn.execute(
                    "SELECT id, ts, source, level, message FROM hub_logs WHERE source = ? ORDER BY id DESC LIMIT ?",
                    (source, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, ts, source, level, message FROM hub_logs ORDER BY id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [
            {
                "id": r[0],
                "ts": r[1],
                "time": _fmt_hms(r[1]),
                "source": r[2],
                "level": r[3],
                "message": r[4],
            }
            for r in rows
        ]
    except sqlite3.Error:
        return []


def clear_logs() -> None:
    try:
        with contextlib.closing(_open_rw_db(_db_path())) as conn:
            _init_db(conn)
            conn.execute("DELETE FROM hub_logs")
            conn.commit()
    except sqlite3.Error:
        pass
    add_log("系统", "已清空运行日志")


def list_conversations(limit: int = 50) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit or 50), 200))
    try:
        p = _db_path()
        if not p.is_file():
            return []
        with contextlib.closing(_open_ro_db(p)) as conn:
            rows = conn.execute(
                "SELECT id, ts, source, user_id, account, question, answer, tools_used, image_file, duration_ms, status "
                "FROM conversations ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        out = []
        for r in rows:
            try:
                tools = json.loads(r[7] or "[]")
            except ValueError:
                tools = []
            img = str(r[8] or "")
            out.append({
                "id": r[0],
                "ts": r[1],
                "time": _fmt_dt(r[1]),
                "source": r[2],
                "user_id": r[3],
                "account": r[4],
                "question": r[5],
                "answer": r[6],
                "tools_used": tools,
                "image_url": f"/api/agent-hub/image/{img}" if img else "",
                "duration_ms": r[9],
                "status": r[10],
            })
        return out
    except sqlite3.Error:
        return []


def clear_conversations() -> None:
    try:
        with contextlib.closing(_open_rw_db(_db_path())) as conn:
            _init_db(conn)
            conn.execute("DELETE FROM conversations")
            conn.commit()
    except sqlite3.Error:
        pass
    add_log("系统", "已清空对话历史记录")


def _record_conversation(
    source: str,
    user_id: str,
    account: str,
    question: str,
    answer: str,
    tools_used: list[str],
    image_file: str,
    duration_ms: int,
    status: str = "ok",
) -> None:
    try:
        with contextlib.closing(_open_rw_db(_db_path())) as conn:
            _init_db(conn)
            conn.execute(
                "INSERT INTO conversations "
                "(ts, source, user_id, account, question, answer, tools_used, image_file, duration_ms, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(time.time()),
                    source,
                    user_id[:80],
                    account[:80],
                    question[:1000],
                    answer[:8000],
                    json.dumps(tools_used, ensure_ascii=False),
                    image_file[:120],
                    int(duration_ms),
                    status,
                ),
            )
            conn.execute(
                "DELETE FROM conversations WHERE id NOT IN (SELECT id FROM conversations ORDER BY id DESC LIMIT ?)",
                (_MAX_CONVERSATIONS,),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def _mark_seen_if_new(msg_key: str) -> bool:
    """消息防重保护：若 msg_key 首次出现返回 True 并落盘；重复消息返回 False。"""
    if not msg_key:
        return True
    try:
        with contextlib.closing(_open_rw_db(_db_path())) as conn:
            _init_db(conn)
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_msgs (msg_key, ts) VALUES (?, ?)",
                (msg_key[:160], int(time.time())),
            )
            inserted = cur.rowcount > 0
            if inserted:
                conn.execute(
                    "DELETE FROM seen_msgs WHERE msg_key NOT IN (SELECT msg_key FROM seen_msgs ORDER BY ts DESC LIMIT ?)",
                    (_MAX_SEEN_KEEP,),
                )
                conn.commit()
            return inserted
    except sqlite3.Error:
        return True


# ── Session 持久化（0600 严格权限保护 bot_token） ────────────────────

def _load_session() -> dict[str, Any]:
    p = _session_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_session(sess: dict[str, Any]) -> None:
    p = _session_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sess, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def _clear_session() -> None:
    p = _session_path()
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


# ── 微信官方 iLink Bot 协议通信客户端 ─────────────────────────────────

def _random_uin_b64() -> str:
    n = random.randint(1, (1 << 32) - 1)
    return base64.b64encode(str(n).encode("ascii")).decode("ascii")


def _ilink_headers(bot_token: str = "") -> dict[str, str]:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "StoriesInWX/1.0",
        "iLink-App-ClientVersion": "1",
        "X-WECHAT-UIN": _random_uin_b64(),
    }
    if bot_token:
        h["AuthorizationType"] = "ilink_bot_token"
        h["Authorization"] = f"Bearer {bot_token}"
    return h


def _ilink_http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    bot_token: str = "",
    timeout: int = 20,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers=_ilink_headers(bot_token),
        method=method,
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        raise RuntimeError(f"iLink 接口 HTTP {e.code}: {body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接微信 iLink 服务：{e.reason}") from e


def _qr_watch_loop(seq: int, qrcode: str, account: str) -> None:
    """后台单线程串行长轮询微信官方 get_qrcode_status（每次约 30s），避免前端轮询堆积线程。"""
    deadline = time.time() + 240
    try:
        while time.time() < deadline:
            with _LOCK:
                if _QR_WATCH_SEQ != seq or _RUNTIME.get("qr_token") != qrcode:
                    return
            try:
                res = _poll_login_qrcode_once(qrcode=qrcode, account=account, expected_seq=seq)
            except Exception as e:
                add_log("iLink", f"扫码状态轮询瞬时异常：{e}", level="WARN")
                time.sleep(2.0)
                continue
            st = str(res.get("status") or "wait")
            if st in ("confirmed", "expired", "cancelled", "error"):
                return
            # 已扫码态保持紧凑衔接，等待用户手机点确认
            time.sleep(0.3)
        with _LOCK:
            if _QR_WATCH_SEQ == seq and _RUNTIME.get("qr_token") == qrcode and _RUNTIME.get("qr_status") in ("wait", "scaned"):
                _RUNTIME["qr_status"] = "expired"
        add_log("iLink", "登录二维码已超时，请重新点击获取", level="WARN")
    finally:
        with _LOCK:
            if _QR_WATCH_SEQ == seq:
                _RUNTIME["qr_watching"] = False


def _start_qr_watcher(qrcode: str, account: str) -> None:
    global _QR_WATCH_SEQ
    with _LOCK:
        _QR_WATCH_SEQ += 1
        seq = _QR_WATCH_SEQ
        _RUNTIME["qr_watching"] = True
    t = threading.Thread(
        target=_qr_watch_loop,
        args=(seq, qrcode, account),
        name="siwx-agent-hub-qr-watch",
        daemon=True,
    )
    t.start()


def cancel_qr_login() -> dict[str, Any]:
    """取消当前等待中的扫码会话，终止旧的后台扫码监听。"""
    global _QR_WATCH_SEQ
    with _LOCK:
        _QR_WATCH_SEQ += 1
        _RUNTIME["qr_watching"] = False
        _RUNTIME["qr_token"] = ""
        _RUNTIME["qr_url"] = ""
        _RUNTIME["qr_status"] = "idle"
    return {"ok": True, "status": "idle"}


def request_login_qrcode(account: str = "") -> dict[str, Any]:
    """向微信官方 iLink 服务申请登录二维码，并在本地离线渲染为 SVG。"""
    url = f"{ILINK_DEFAULT_BASE}/ilink/bot/get_bot_qrcode?bot_type={ILINK_BOT_TYPE}"
    res = _ilink_http_json("GET", url, timeout=15)
    qrcode = str(res.get("qrcode") or "").strip()
    qr_content = str(res.get("qrcode_img_content") or "").strip()
    if not qrcode or not qr_content:
        raise RuntimeError(f"获取登录二维码失败：{res.get('errmsg') or res}")

    svg_markup = qr_svg.render_qr_svg(qr_content, pixel_size=220, border=4)
    now = int(time.time())
    with _LOCK:
        _RUNTIME["qr_token"] = qrcode
        _RUNTIME["qr_url"] = qr_content
        _RUNTIME["qr_status"] = "wait"
        _RUNTIME["qr_created_at"] = now
        _RUNTIME["last_error"] = ""
        if account and validate.valid_account(account):
            _RUNTIME["account"] = account
        bound_acc = _RUNTIME["account"]

    _start_qr_watcher(qrcode, bound_acc)
    add_log("iLink", "已生成微信机器人扫码登录二维码，等待手机微信扫描")
    return {
        "ok": True,
        "qrcode": qrcode,
        "status": "wait",
        "qr_svg": svg_markup,
        "expires_in": 180,
    }


def _poll_login_qrcode_once(qrcode: str = "", account: str = "", expected_seq: int | None = None) -> dict[str, Any]:
    """向腾讯官方 get_qrcode_status 发起单次长轮询（服务端约 30s 返回）。"""
    with _LOCK:
        tok = (qrcode or _RUNTIME.get("qr_token") or "").strip()
        if account and validate.valid_account(account):
            _RUNTIME["account"] = account
        bound_acc = _RUNTIME.get("account") or ""
    if not tok:
        return {"ok": False, "status": "idle", "error": "请先点击获取登录二维码"}

    q = urllib.parse.urlencode({"qrcode": tok})
    url = f"{ILINK_DEFAULT_BASE}/ilink/bot/get_qrcode_status?{q}"
    try:
        res = _ilink_http_json("GET", url, timeout=38)
    except Exception as e:
        if "timed out" in str(e).lower():
            return {"ok": True, "status": "wait", "connected": False}
        raise

    st = str(res.get("status") or "wait").strip().lower()
    with _LOCK:
        if expected_seq is not None and _QR_WATCH_SEQ != expected_seq:
            return {"ok": True, "status": "cancelled", "connected": False}
        prev_st = _RUNTIME.get("qr_status")
        _RUNTIME["qr_status"] = st

    if st == "confirmed":
        bot_token = str(res.get("bot_token") or "").strip()
        base_url = str(res.get("baseurl") or ILINK_DEFAULT_BASE).strip().rstrip("/") or ILINK_DEFAULT_BASE
        bot_id = str(res.get("ilink_bot_id") or "").strip()
        user_id = str(res.get("ilink_user_id") or "").strip()
        if not bot_token:
            return {"ok": False, "status": "error", "error": "扫码已确认但未返回 bot_token"}

        if not bound_acc:
            bound_acc = _pick_default_account()

        sess = {
            "bot_token": bot_token,
            "base_url": base_url,
            "bot_id": bot_id,
            "user_id": user_id,
            "account": bound_acc,
            "get_updates_buf": "",
            "connected_at": int(time.time()),
        }
        _save_session(sess)
        add_log("iLink", f"手机微信扫码确认成功，已建立连接（Bot: {bot_id[:16] or '已绑定'}）")
        _start_loops_locked(sess)
        return {
            "ok": True,
            "status": "confirmed",
            "connected": True,
            "bot_id": bot_id,
            "user_id": user_id,
        }

    if st == "scaned":
        if prev_st != "scaned":
            add_log("iLink", "检测到手机微信已扫码，等待用户在手机端确认登录")
        return {"ok": True, "status": "scaned", "connected": False}
    if st == "expired":
        add_log("iLink", "登录二维码已过期，请重新点击获取", level="WARN")
        return {"ok": True, "status": "expired", "connected": False}
    return {"ok": True, "status": st or "wait", "connected": False}


def poll_login_qrcode(qrcode: str = "", account: str = "") -> dict[str, Any]:
    """查询扫码状态：后台长轮询看护中时毫秒级返回当前状态；否则执行单次长轮询。"""
    with _LOCK:
        if account and validate.valid_account(account):
            _RUNTIME["account"] = account
        tok = (qrcode or _RUNTIME.get("qr_token") or "").strip()
        watching = bool(_RUNTIME.get("qr_watching"))
        same_tok = bool(tok) and tok == _RUNTIME.get("qr_token")
        cur_st = str(_RUNTIME.get("qr_status") or "idle")
        connected = bool(_RUNTIME.get("connected"))
        bot_id = str(_RUNTIME.get("bot_id") or "")
        user_id = str(_RUNTIME.get("user_id") or "")

    if connected:
        return {
            "ok": True,
            "status": "confirmed",
            "connected": True,
            "bot_id": bot_id,
            "user_id": user_id,
        }
    if not tok:
        return {"ok": False, "status": "idle", "error": "请先点击获取登录二维码"}
    if watching and same_tok:
        return {
            "ok": True,
            "status": cur_st or "wait",
            "connected": False,
        }
    return _poll_login_qrcode_once(qrcode=tok, account=account)


def ilink_send_text(
    base_url: str,
    bot_token: str,
    to_user_id: str,
    text: str,
    context_token: str,
) -> None:
    """向微信用户回复文本消息（超长自动按 1800 字分段，严格回传 context_token）。"""
    clean = (text or "").strip()
    if not clean:
        return
    # 微信聊天里去除多余 Markdown 粗体/标题符号提升手机阅读质感
    clean = re.sub(r"\*\*(.+?)\*\*", r"\1", clean)
    chunks: list[str] = []
    limit = 1800
    while len(clean) > limit:
        cut = clean.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(clean[:cut].strip())
        clean = clean[cut:].strip()
    if clean:
        chunks.append(clean)

    endpoint = f"{base_url.rstrip('/')}/ilink/bot/sendmessage"
    for part in chunks:
        payload = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": f"siwx-{uuid.uuid4().hex[:16]}",
                "message_type": 2,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [
                    {"type": 1, "text_item": {"text": part}},
                ],
            },
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        res = _ilink_http_json("POST", endpoint, payload=payload, bot_token=bot_token, timeout=20)
        ret = res.get("ret")
        if ret not in (None, 0):
            raise RuntimeError(f"发送文本消息失败 ret={ret}: {res.get('errmsg') or res}")


def ilink_send_image(
    base_url: str,
    bot_token: str,
    to_user_id: str,
    png_bytes: bytes,
    context_token: str,
) -> None:
    """三步加密上传 PNG 图片至微信 CDN 并通过 iLink sendmessage 发送给用户。"""
    if not png_bytes:
        return
    raw_size = len(png_bytes)
    raw_md5 = hashlib.md5(png_bytes).hexdigest()
    aes_key_bytes = os.urandom(16)
    aes_key_hex = aes_key_bytes.hex()
    filekey = os.urandom(16).hex()

    cipher = AES.new(aes_key_bytes, AES.MODE_ECB)
    enc_bytes = cipher.encrypt(pad(png_bytes, 16))
    enc_size = len(enc_bytes)

    # 1. 申请预签名上传参数
    up_req = {
        "filekey": filekey,
        "media_type": 1,
        "to_user_id": to_user_id,
        "rawsize": raw_size,
        "rawfilemd5": raw_md5,
        "filesize": enc_size,
        "no_need_thumb": True,
        "aeskey": aes_key_hex,
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    up_res = _ilink_http_json(
        "POST",
        f"{base_url.rstrip('/')}/ilink/bot/getuploadurl",
        payload=up_req,
        bot_token=bot_token,
        timeout=25,
    )
    upload_full = str(up_res.get("upload_full_url") or "").strip()
    upload_param = str(up_res.get("upload_param") or "").strip()
    if not upload_full:
        if not upload_param:
            raise RuntimeError(f"获取图片上传地址失败：{up_res}")
        upload_full = (
            f"{ILINK_CDN_BASE}/upload?"
            f"encrypted_query_param={urllib.parse.quote(upload_param, safe='')}"
            f"&filekey={urllib.parse.quote(filekey, safe='')}"
        )

    # 2. 上传 AES-128-ECB 密文到微信 CDN
    req = urllib.request.Request(
        upload_full,
        data=enc_bytes,
        headers={
            "Content-Type": "application/octet-stream",
            "User-Agent": "StoriesInWX/1.0",
        },
        method="POST",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
            enc_param = (resp.headers.get("x-encrypted-param") or "").strip()
            body = resp.read().decode("utf-8", errors="replace").strip()
            if not enc_param and body.startswith("{"):
                try:
                    j = json.loads(body)
                    enc_param = str(j.get("encrypt_query_param") or j.get("encrypted_query_param") or "").strip()
                except ValueError:
                    pass
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"微信 CDN 上传图片失败 HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"连接微信 CDN 失败：{e.reason}") from e

    if not enc_param:
        raise RuntimeError("CDN 上传成功但未返回 x-encrypted-param")

    # 3. 发送图片消息（aes_key 需 Base64 编码）
    aes_key_b64 = base64.b64encode(aes_key_hex.encode("ascii")).decode("ascii")
    payload = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": f"siwx-img-{uuid.uuid4().hex[:14]}",
            "message_type": 2,
            "message_state": 2,
            "context_token": context_token,
            "item_list": [
                {
                    "type": 2,
                    "image_item": {
                        "media": {
                            "encrypt_query_param": enc_param,
                            "aes_key": aes_key_b64,
                            "encrypt_type": 1,
                        },
                        "mid_size": enc_size,
                    },
                },
            ],
        },
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    res = _ilink_http_json(
        "POST",
        f"{base_url.rstrip('/')}/ilink/bot/sendmessage",
        payload=payload,
        bot_token=bot_token,
        timeout=25,
    )
    ret = res.get("ret")
    if ret not in (None, 0):
        raise RuntimeError(f"发送图片消息失败 ret={ret}: {res.get('errmsg') or res}")


# ── 本地 9 大微信只读数据工具（直接复用软件内置引擎） ─────────────────

def _pick_default_account() -> str:
    root = _stats._out_root()
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.is_dir() and (d / "message").is_dir():
                return d.name
    return ""


def _resolve_chat_id(account: str, chat_or_name: str, prefer_group: bool = False) -> tuple[str, str]:
    """根据用户自然语言中的好友备注/昵称或群名，模糊匹配最准确的 chat username。"""
    target = (chat_or_name or "").strip()
    if not target:
        return "", ""
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return "", ""
    names = api_chat._contact_names(acc)
    if target in names or target.endswith("@chatroom"):
        return target, names.get(target, target)

    low = target.lower()
    exact_hits: list[tuple[int, str, str]] = []
    partial_hits: list[tuple[int, str, str]] = []
    for un, disp in names.items():
        if api_chat._is_official_account(un):
            continue
        is_grp = un.endswith("@chatroom") or un.endswith("@im.chatroom")
        pri = 0 if (is_grp == prefer_group) else 1
        d_low = (disp or "").lower()
        if d_low == low:
            exact_hits.append((pri, un, disp))
        elif low in d_low or (len(d_low) >= 2 and d_low in low):
            partial_hits.append((pri, un, disp))
    if exact_hits:
        exact_hits.sort(key=lambda x: x[0])
        return exact_hits[0][1], exact_hits[0][2]
    if partial_hits:
        partial_hits.sort(key=lambda x: (x[0], len(x[2])))
        return partial_hits[0][1], partial_hits[0][2]
    return "", ""


def _render_daily_card_html(report: dict[str, Any]) -> str:
    """将群聊日报结构化数据渲染为适合手机微信阅读的高清长图 HTML（极简刊物风）。"""
    e = _html.escape
    title = e(str(report.get("title") or report.get("chat_name") or "群聊日报"))
    subtitle = e(str(report.get("subtitle") or report.get("range_label") or ""))
    summary = e(str(report.get("summary") or ""))
    st = report.get("stats") or {}
    total_msgs = int(st.get("total_messages") or st.get("total") or 0)
    active_users = int(st.get("active_senders") or st.get("active_users") or 0)

    topics_html = ""
    for i, tp in enumerate((report.get("topics") or [])[:6], 1):
        t_title = e(str(tp.get("title") or tp.get("topic") or f"话题 {i}"))
        t_desc = e(str(tp.get("summary") or tp.get("detail") or tp.get("conclusion") or ""))
        topics_html += (
            f'<div class="item"><div class="it-t"><span class="idx">{i:02d}</span>{t_title}</div>'
            f'<div class="it-d">{t_desc}</div></div>'
        )

    hl_html = ""
    for hl in (report.get("highlights") or [])[:5]:
        h_txt = e(str(hl.get("content") or hl.get("title") or hl.get("summary") or hl) if isinstance(hl, dict) else str(hl))
        if h_txt:
            hl_html += f"<li>{h_txt}</li>"

    quotes_html = ""
    for q in (report.get("quotes") or [])[:4]:
        if isinstance(q, dict):
            who = e(str(q.get("sender") or q.get("who") or ""))
            txt = e(str(q.get("quote") or q.get("text") or q.get("content") or ""))
        else:
            who, txt = "", e(str(q))
        if txt:
            quotes_html += f'<div class="q-box">「{txt}」{f"<span>— {who}</span>" if who else ""}</div>'

    members = (st.get("top_senders") or [])[:5]
    mem_html = "".join(
        f'<span class="chip">{e(str(m.get("name") or ""))} · {int(m.get("count") or 0)}条</span>'
        for m in members if isinstance(m, dict)
    )

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><style>
*{{box-sizing:border-box}}
body{{margin:0;padding:24px;background:#eef4f0;color:#17211b;font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}}
.card{{background:#fff;border-radius:18px;border:1px solid #dce6df;overflow:hidden;box-shadow:0 14px 34px -20px rgba(10,40,22,.28)}}
.head{{background:linear-gradient(145deg,#0c4f2d,#078f48);color:#fff;padding:22px 24px 18px}}
.kicker{{font-size:11px;letter-spacing:1.2px;opacity:.8;font-weight:700}}
h1{{margin:6px 0 4px;font-size:21px;line-height:1.3;font-weight:800}}
.sub{{font-size:12px;opacity:.88}}
.kpis{{display:flex;gap:12px;margin-top:14px}}
.kpi{{background:rgba(255,255,255,.15);border-radius:10px;padding:7px 12px;font-size:12px}}
.kpi b{{font-size:16px;margin-right:4px}}
.body{{padding:20px 24px;display:flex;flex-direction:column;gap:16px}}
.sum{{background:#f4faf6;border-left:3.5px solid #07c160;border-radius:8px;padding:11px 14px;font-size:13.5px;color:#203026}}
h2{{margin:0 0 8px;font-size:13.5px;color:#078f48;letter-spacing:.3px;font-weight:800}}
.item{{padding:10px 12px;border-radius:10px;background:#f8faf9;border:1px solid #eaf0ec;margin-bottom:8px}}
.it-t{{font-weight:800;font-size:14px;color:#16221b;margin-bottom:4px}}
.idx{{display:inline-block;background:#07c160;color:#fff;font-size:10.5px;padding:0 6px;border-radius:6px;margin-right:7px}}
.it-d{{font-size:13px;color:#47584e}}
ul{{margin:0;padding-left:18px;color:#2b3a31;font-size:13px}}
li{{margin-bottom:5px}}
.q-box{{background:#fbf9f3;border:1px solid #ece5d5;border-radius:10px;padding:9px 12px;font-size:12.5px;color:#3d3528;margin-bottom:7px}}
.q-box span{{display:block;text-align:right;font-size:11px;color:#827764;margin-top:3px}}
.chips{{display:flex;flex-wrap:wrap;gap:6px}}
.chip{{background:#f1f7f3;border:1px solid #ddebe2;border-radius:999px;padding:3px 10px;font-size:11.5px;color:#24382c;font-weight:600}}
.foot{{padding:12px 24px;border-top:1px solid #eef2ef;font-size:11px;color:#73847a;display:flex;justify-content:space-between}}
</style></head><body><div class="card">
<div class="head">
  <div class="kicker">STORIES IN WX · 群聊智能日报</div>
  <h1>{title}</h1>
  <div class="sub">{subtitle}</div>
  <div class="kpis"><div class="kpi"><b>{total_msgs}</b>条消息</div><div class="kpi"><b>{active_users}</b>位发言成员</div></div>
</div>
<div class="body">
  {f'<div class="sum">{summary}</div>' if summary else ''}
  {f'<div><h2>核心话题</h2>{topics_html}</div>' if topics_html else ''}
  {f'<div><h2>重要动态</h2><ul>{hl_html}</ul></div>' if hl_html else ''}
  {f'<div><h2>群友金句</h2>{quotes_html}</div>' if quotes_html else ''}
  {f'<div><h2>活跃成员</h2><div class="chips">{mem_html}</div></div>' if mem_html else ''}
</div>
<div class="foot"><span>由本机微信记忆 Agent Hub 生成</span><span>100% 本地私密处理</span></div>
</div></body></html>"""


def _execute_local_tool(
    account: str,
    tool_name: str,
    args: dict[str, Any],
    artifacts: dict[str, Any],
) -> str:
    """执行单个本地只读数据工具并返回紧凑 JSON 文本供 AI 综合回答。"""
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return json.dumps({"error": f"当前账号尚未解密：{account}"}, ensure_ascii=False)

    add_log("工具", f"调用 {tool_name}({json.dumps(args, ensure_ascii=False)[:120]})")
    try:
        if tool_name == "recent_messages":
            limit = max(1, min(int(args.get("limit") or 10), 30))
            sessions = api_chat._list_sessions_from_db(acc, account, include_official=False)
            sessions.sort(key=lambda x: -int(x.get("last_time") or 0))
            rows = []
            for s in sessions[:limit]:
                chat_id = s.get("username") or ""
                msgs_res = api_chat.build_messages(acc, account, chat_id, limit=1)
                last_m = (msgs_res.get("messages") or [])[-1] if msgs_res.get("messages") else None
                rows.append({
                    "chat": s.get("display") or chat_id,
                    "is_group": bool(s.get("is_group")),
                    "time": _fmt_dt(int(s.get("last_time") or 0)),
                    "sender": (last_m.get("sender_name") if last_m else "") or s.get("display") or "",
                    "preview": ((last_m.get("text") if last_m else "") or s.get("summary") or "")[:120],
                })
            return json.dumps({"recent_messages": rows}, ensure_ascii=False)

        if tool_name == "list_chats":
            q = str(args.get("q") or "").strip().lower()
            kind = str(args.get("kind") or "all").strip().lower()
            limit = max(1, min(int(args.get("limit") or 20), 40))
            sessions = api_chat._list_sessions_from_db(acc, account, include_official=False)
            out = []
            for s in sessions:
                is_grp = bool(s.get("is_group"))
                if kind == "group" and not is_grp:
                    continue
                if kind == "chat" and is_grp:
                    continue
                disp = str(s.get("display") or s.get("username") or "")
                if q and q not in disp.lower() and q not in str(s.get("username") or "").lower():
                    continue
                out.append({
                    "username": s.get("username"),
                    "name": disp,
                    "is_group": is_grp,
                    "last_time": _fmt_dt(int(s.get("last_time") or 0)),
                })
                if len(out) >= limit:
                    break
            return json.dumps({"chats": out, "total": len(out)}, ensure_ascii=False)

        if tool_name == "read_chat":
            target = str(args.get("chat_or_name") or args.get("name") or args.get("chat") or "").strip()
            limit = max(1, min(int(args.get("limit") or 25), 60))
            cid, disp = _resolve_chat_id(account, target, prefer_group=target.endswith("群"))
            if not cid:
                return json.dumps({"error": f"未找到名为「{target}」的联系人或群聊"}, ensure_ascii=False)
            res = api_chat.build_messages(acc, account, cid, limit=limit)
            msgs = []
            for m in (res.get("messages") or [])[-limit:]:
                txt = str(m.get("text") or "").strip()
                if not txt:
                    continue
                msgs.append({
                    "time": m.get("time_str") or _fmt_dt(int(m.get("ts") or 0)),
                    "sender": "我" if m.get("is_me") else (m.get("sender_name") or disp),
                    "text": txt[:200],
                })
            return json.dumps({"chat": disp, "count": len(msgs), "messages": msgs}, ensure_ascii=False)

        if tool_name == "search_messages":
            kw = str(args.get("keyword") or args.get("q") or "").strip()
            if not kw:
                return json.dumps({"error": "缺少搜索关键词"}, ensure_ascii=False)
            limit = max(1, min(int(args.get("limit") or 15), 30))
            res = api_chat._search_all_messages(acc, account, kw, kind="all", include_official=False, limit=limit)
            hits = []
            for it in (res.get("items") or [])[:limit]:
                hits.append({
                    "chat": it.get("chat_name") or it.get("chat"),
                    "sender": it.get("sender_name") or "",
                    "time": it.get("time_str") or "",
                    "text": str(it.get("text") or "")[:160],
                })
            return json.dumps({"keyword": kw, "total": len(hits), "hits": hits}, ensure_ascii=False)

        if tool_name == "group_members":
            target = str(args.get("group_name_or_id") or args.get("group") or "").strip()
            cid, disp = _resolve_chat_id(account, target, prefer_group=True)
            if not cid or not cid.endswith("@chatroom"):
                return json.dumps({"error": f"未找到群聊「{target}」"}, ensure_ascii=False)
            from siwx import mcp_server as _mcp
            data = _mcp._tool_get_group_members({"account": account, "chat": cid, "limit": 40})
            return json.dumps(data, ensure_ascii=False)[:3200]

        if tool_name == "pay_summary":
            rm = str(args.get("range_mode") or "month").strip().lower()
            q = str(args.get("q") or "").strip()
            ov = pay_ledger.get_overview(account, range_mode=rm, q=q, limit=15)
            slim = {
                "range": ov.get("range_label"),
                "today": ov["kpis"]["today"],
                "month": ov["kpis"]["month"],
                "year": ov["kpis"]["year"],
                "selected": ov["kpis"]["selected"],
                "insight": ov.get("insight"),
                "top_categories": ov.get("by_category", [])[:6],
                "top_merchants": ov.get("top_merchants", [])[:6],
                "max_single": ov.get("max_single"),
                "recent_items": [
                    {
                        "time": it["time_text"],
                        "merchant": it["merchant"],
                        "amount": it["amount"],
                        "direction": it["direction"],
                        "category": it["category_label"],
                    }
                    for it in (ov.get("items") or [])[:8]
                ],
            }
            return json.dumps(slim, ensure_ascii=False)

        if tool_name == "contact_anomalies":
            cdir = contacts.get_directory(account)
            buckets = cdir.get("buckets") or {}
            peer_rm = [
                {
                    "name": x.get("display"),
                    "label": x.get("delete_direction_label"),
                    "event_time": (x.get("anomaly") or {}).get("event_text", ""),
                    "recovered": bool((x.get("anomaly") or {}).get("recovered")),
                }
                for x in (buckets.get("peer_removed") or [])[:15]
            ]
            former_sample = [
                {"name": x.get("display"), "last_chat": x.get("dm_last_text", ""), "dm_count": x.get("dm_count", 0)}
                for x in (buckets.get("former") or [])[:10]
            ]
            return json.dumps({
                "counts": cdir.get("counts"),
                "peer_removed": peer_rm,
                "former_sample": former_sample,
            }, ensure_ascii=False)

        if tool_name == "recent_moments":
            author = str(args.get("author") or "").strip()
            limit = max(1, min(int(args.get("limit") or 12), 25))
            author_id = ""
            if author:
                author_id, _ = _resolve_chat_id(account, author, prefer_group=False)
            res = sns.list_timeline(account, author=author_id, limit=limit)
            items = []
            for p in (res.get("items") or [])[:limit]:
                items.append({
                    "author": p.get("author_name") or p.get("username"),
                    "time": p.get("time_text") or "",
                    "text": str(p.get("content_desc") or "")[:160],
                    "likes": len(p.get("likes") or []),
                    "comments": len(p.get("comments") or []),
                })
            return json.dumps({"moments": items}, ensure_ascii=False)

        if tool_name == "generate_group_daily_image":
            target = str(args.get("group_name_or_id") or args.get("group") or "").strip()
            rm = str(args.get("range_mode") or "today").strip().lower()
            if rm not in ("today", "yesterday", "3d", "7d"):
                rm = "today"
            cid, disp = _resolve_chat_id(account, target, prefer_group=True)
            if not cid or not cid.endswith("@chatroom"):
                return json.dumps({"error": f"未找到匹配的群聊「{target}」"}, ensure_ascii=False)
            rep = daily_report.generate_daily_report_sync(
                account=account,
                chat=cid,
                range_mode=rm,
                template_id="wechat-card",
                source="agent_hub",
            )
            html_doc = _render_daily_card_html(rep)
            # 按话题条数动态估算合理高度，交由无头 Chromium 渲染 Retina 2x PNG
            est_h = 460 + len(rep.get("topics") or []) * 105 + len(rep.get("highlights") or []) * 36 + len(rep.get("quotes") or []) * 72
            png_bytes, pw, ph = daily_render.render_html_to_png(
                html_doc, width=540, height=max(620, min(est_h, 2800)), scale=2.0
            )
            fname = f"daily_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
            fpath = _images_dir() / fname
            fpath.write_bytes(png_bytes)
            artifacts["image_bytes"] = png_bytes
            artifacts["image_file"] = fname
            add_log("工具", f"已生成「{disp}」群聊日报长图 ({pw}x{ph}px, {len(png_bytes) // 1024}KB)")
            return json.dumps({
                "ok": True,
                "group": disp,
                "range": rep.get("range_label"),
                "title": rep.get("title"),
                "summary": rep.get("summary"),
                "image_ready": True,
            }, ensure_ascii=False)

        return json.dumps({"error": f"未知工具：{tool_name}"}, ensure_ascii=False)
    except Exception as e:
        add_log("工具", f"工具 {tool_name} 执行异常：{e}", level="WARN")
        return json.dumps({"error": str(e)}, ensure_ascii=False)


_AGENT_SYSTEM_PROMPT = """你是运行在用户本机的「微信记忆 Agent Hub」私人微信数据助手。
你可以调用本机只读工具查询微信聊天记录、通讯录、消费账本、朋友圈，并能为指定群聊生成高清日报图片发回微信。

可用工具列表（仅在需要查询数据时输出单个 JSON 对象，不要输出额外文字）：
1. recent_messages: {"tool": "recent_messages", "args": {"limit": 10}} — 查看最近几条消息是谁发的
2. list_chats: {"tool": "list_chats", "args": {"q": "关键词", "kind": "all|chat|group"}} — 查找联系人或群聊名
3. read_chat: {"tool": "read_chat", "args": {"chat_or_name": "备注或群名", "limit": 25}} — 查看某好友/群聊最近聊天内容
4. search_messages: {"tool": "search_messages", "args": {"keyword": "关键词", "limit": 15}} — 全库搜聊天关键词
5. group_members: {"tool": "group_members", "args": {"group_name_or_id": "群名"}} — 查群成员
6. pay_summary: {"tool": "pay_summary", "args": {"range_mode": "today|week|month|year", "q": ""}} — 查微信消费账单（今日/本月/今年花了多少、用途、最大单笔）
7. contact_anomalies: {"tool": "contact_anomalies", "args": {}} — 查近期谁删了我/拒收了我、曾经的好友
8. recent_moments: {"tool": "recent_moments", "args": {"author": "好友名(可空)", "limit": 12}} — 查朋友圈动态
9. generate_group_daily_image: {"tool": "generate_group_daily_image", "args": {"group_name_or_id": "群名", "range_mode": "today|yesterday|3d|7d"}} — 生成群聊日报总结图片直接发回微信

规则：
- 当需要调工具时，**只输出一行严格 JSON**：{"tool": "工具名", "args": {...}}
- 拿到工具返回的数据后，用自然、简洁、适合在手机微信里快速阅读的中文直接回复用户（条理清晰，不要贴原始 JSON，不要编造未查到的数据）。
- 如果 generate_group_daily_image 返回 image_ready=true，告知用户总结图片已随消息发回，并附 2~3 句精炼要点。"""


def _parse_tool_call(raw_text: str) -> tuple[str, dict[str, Any]] | None:
    s = (raw_text or "").strip()
    if not s:
        return None
    # 剥离 ```json ... ``` 代码块包裹
    m_code = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    cand = m_code.group(1) if m_code else s
    if not (cand.startswith("{") and cand.endswith("}")):
        m_brace = re.search(r'\{\s*"tool"\s*:\s*"[a-z_]+"[^}]*\}', cand, re.S)
        if not m_brace:
            return None
        cand = m_brace.group(0)
    try:
        obj = json.loads(cand)
        if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
            args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
            return obj["tool"].strip(), args
    except ValueError:
        pass
    return None


def _rule_fallback_answer(account: str, question: str, artifacts: dict[str, Any]) -> tuple[str, list[str]]:
    """当尚未配置 AI 模型时，对高频直白问题提供精准本地直答兜底。"""
    q = (question or "").strip()
    tools_used: list[str] = []

    # 1. 最近几条消息
    if re.search(r"最近.{0,6}消息", q):
        m_n = re.search(r"(\d+)", q)
        n = int(m_n.group(1)) if m_n else 5
        tools_used.append("recent_messages")
        raw = json.loads(_execute_local_tool(account, "recent_messages", {"limit": min(max(1, n), 15)}, artifacts))
        rows = raw.get("recent_messages") or []
        if not rows:
            return "暂未查到最近的聊天记录。", tools_used
        lines = [f"最近 {len(rows)} 条活跃会话消息："]
        for i, r in enumerate(rows, 1):
            lines.append(f"{i}. {r['chat']}（{r['time'][5:16]}）\n   {r['sender']}：{r['preview'] or '[非文本消息]'}")
        return "\n".join(lines), tools_used

    # 2. 消费账单
    if re.search(r"(花了多少|消费|账单|开销|支出)", q):
        rm = "today" if "今" in q and "今年" not in q else ("year" if "今年" in q or "全年" in q else ("week" if "周" in q else "month"))
        tools_used.append("pay_summary")
        raw = json.loads(_execute_local_tool(account, "pay_summary", {"range_mode": rm}, artifacts))
        return str(raw.get("insight") or "暂无消费账单数据。"), tools_used

    # 3. 谁删了我
    if re.search(r"(谁删了我|被删|拒收|拉黑)", q):
        tools_used.append("contact_anomalies")
        raw = json.loads(_execute_local_tool(account, "contact_anomalies", {}, artifacts))
        prs = raw.get("peer_removed") or []
        if not prs:
            return "本地未检测到被好友单向删除或拒收的系统提示。", tools_used
        lines = [f"共检测到 {len(prs)} 位曾触发朋友验证或拒收的好友："]
        for p in prs[:10]:
            st = "（后续已恢复）" if p.get("recovered") else "（目前仍单向）"
            lines.append(f"- {p['name']}：{p['event_time']} {st}")
        return "\n".join(lines), tools_used

    return (
        "收到你的提问！目前软件尚未配置 AI 模型，你可以前往桌面端「AI 助手」一键导入或配置模型即可开启完整自然语言对话。\n"
        "暂未配 AI 时，我已可直接回答：\n"
        "• 最近 5 条消息是谁\n"
        "• 今天/本月/今年花了多少钱\n"
        "• 最近谁删了我",
        tools_used,
    )


def ask_local_agent(
    question: str,
    account: str = "",
    source: str = "wechat",
    user_id: str = "",
) -> dict[str, Any]:
    """核心问答入口：调度已配置 AI + 本地 9 大工具，返回回答文本与可选图片字节。"""
    t0 = time.perf_counter()
    q_txt = (question or "").strip()
    acc = (account or "").strip()
    if not acc:
        with _LOCK:
            acc = _RUNTIME.get("account") or ""
    if not acc:
        acc = _pick_default_account()

    if not q_txt:
        return {"ok": False, "answer": "消息内容为空", "tools_used": [], "image_bytes": b"", "image_file": ""}

    artifacts: dict[str, Any] = {}
    tools_used: list[str] = []
    answer = ""
    status = "ok"

    # 解析已配置的 AI 引擎
    engine = None
    try:
        engine = ai_providers.resolve_engine()
    except Exception:
        engine = None

    if engine is None:
        add_log("AI", "未检测到已配置的 AI 引擎，切换至本地规则直答兜底", level="WARN")
        answer, tools_used = _rule_fallback_answer(acc, q_txt, artifacts)
    else:
        add_log("AI", f"使用引擎「{engine.get('name')}」处理提问：{q_txt[:60]}")
        messages: list[dict[str, str]] = [{"role": "user", "content": q_txt}]
        try:
            for _step in range(4):
                reply = "".join(
                    ai_runner.stream_completion(
                        engine,
                        system_prompt=_AGENT_SYSTEM_PROMPT,
                        messages=messages,
                        max_tokens=1600,
                        temperature=0.3,
                    )
                ).strip()
                tcall = _parse_tool_call(reply)
                if tcall is None:
                    answer = reply
                    break
                tname, targs = tcall
                tools_used.append(tname)
                tresult = _execute_local_tool(acc, tname, targs, artifacts)
                messages.append({"role": "assistant", "content": reply})
                messages.append({
                    "role": "user",
                    "content": f"[工具 {tname} 返回结果]\n{tresult[:6000]}\n请根据上述真实数据直接回复用户，若还需补充数据可继续调用工具。",
                })
            if not answer:
                # 若连续 4 轮工具仍未给出总结，最后再要求一句话直答
                messages.append({"role": "user", "content": "请直接根据已获取的数据给出简洁清晰的中文回复，不要再调用工具。"})
                answer = "".join(
                    ai_runner.stream_completion(
                        engine,
                        system_prompt=_AGENT_SYSTEM_PROMPT,
                        messages=messages,
                        max_tokens=1200,
                        temperature=0.3,
                    )
                ).strip()
        except Exception as e:
            add_log("AI", f"AI 调用失败，回退规则直答：{e}", level="ERROR")
            fb_ans, fb_tools = _rule_fallback_answer(acc, q_txt, artifacts)
            tools_used.extend(fb_tools)
            answer = fb_ans
            status = "fallback"

    ms = int((time.perf_counter() - t0) * 1000)
    img_file = str(artifacts.get("image_file") or "")
    _record_conversation(
        source=source,
        user_id=user_id,
        account=acc,
        question=q_txt,
        answer=answer,
        tools_used=tools_used,
        image_file=img_file,
        duration_ms=ms,
        status=status,
    )
    return {
        "ok": True,
        "answer": answer,
        "tools_used": tools_used,
        "image_bytes": artifacts.get("image_bytes") or b"",
        "image_file": img_file,
        "image_url": f"/api/agent-hub/image/{img_file}" if img_file else "",
        "duration_ms": ms,
        "status": status,
    }


# ── 主进程后台长轮询与消息工作线程 ───────────────────────────────────

def _extract_incoming_text(msg_obj: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in (msg_obj.get("item_list") or []):
        if not isinstance(item, dict):
            continue
        ti = item.get("text_item")
        if isinstance(ti, dict) and ti.get("text"):
            parts.append(str(ti["text"]).strip())
        vi = item.get("voice_item")
        if isinstance(vi, dict) and vi.get("text"):
            parts.append(str(vi["text"]).strip())
    return "\n".join(p for p in parts if p).strip()


def _worker_loop() -> None:
    while not _STOP_EVENT.is_set():
        try:
            task = _WORK_QUEUE.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            from_uid = task["from_user_id"]
            ctx_tok = task["context_token"]
            text = task["text"]
            base_url = task["base_url"]
            bot_token = task["bot_token"]
            account = task["account"]

            res = ask_local_agent(text, account=account, source="wechat", user_id=from_uid)
            ans = res.get("answer") or "已收到消息，但未能生成回复。"
            ilink_send_text(base_url, bot_token, from_uid, ans, ctx_tok)
            add_log("iLink", f"已回复微信用户文本（{len(ans)} 字，耗时 {res.get('duration_ms')}ms）")

            img_bytes = res.get("image_bytes") or b""
            if img_bytes:
                try:
                    ilink_send_image(base_url, bot_token, from_uid, img_bytes, ctx_tok)
                    add_log("iLink", f"已向微信发送生成的图片（{len(img_bytes) // 1024} KB）")
                except Exception as ie:
                    add_log("iLink", f"图片上传发送失败（文字总结已发）：{ie}", level="WARN")
                    ilink_send_text(base_url, bot_token, from_uid, f"（图片发送失败：{ie}，可在桌面端查看高清图）", ctx_tok)
        except Exception as e:
            add_log("iLink", f"处理微信提问异常：{e}", level="ERROR")
        finally:
            _WORK_QUEUE.task_done()


def _poll_loop() -> None:
    backoff = 2.0
    add_log("系统", "Agent Hub 微信长轮询已在主进程内启动（不开放任何公网或额外本地端口）")
    while not _STOP_EVENT.is_set():
        sess = _load_session()
        bot_token = str(sess.get("bot_token") or "").strip()
        if not bot_token:
            with _LOCK:
                _RUNTIME["connected"] = False
            break
        base_url = str(sess.get("base_url") or ILINK_DEFAULT_BASE).strip().rstrip("/") or ILINK_DEFAULT_BASE
        buf = str(sess.get("get_updates_buf") or "")
        account = str(sess.get("account") or _RUNTIME.get("account") or _pick_default_account())

        try:
            res = _ilink_http_json(
                "POST",
                f"{base_url}/ilink/bot/getupdates",
                payload={
                    "get_updates_buf": buf,
                    "base_info": {"channel_version": CHANNEL_VERSION},
                },
                bot_token=bot_token,
                timeout=42,
            )
            with _LOCK:
                _RUNTIME["last_poll_at"] = int(time.time())
                _RUNTIME["last_error"] = ""
                _RUNTIME["connected"] = True
            backoff = 2.0

            ret = res.get("ret")
            errcode = res.get("errcode")
            if errcode == -14 or ret == -14:
                add_log("iLink", "微信机器人登录会话已过期，请重新扫码连接", level="WARN")
                with _LOCK:
                    _RUNTIME["connected"] = False
                    _RUNTIME["last_error"] = "登录会话已过期，请重新扫码"
                _clear_session()
                break

            new_buf = res.get("get_updates_buf")
            if isinstance(new_buf, str) and new_buf != buf:
                sess["get_updates_buf"] = new_buf
                _save_session(sess)

            msgs = res.get("msgs") or []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                # message_type=1 代表用户入站消息（2 为机器人自己发出，避免自循环）
                if int(m.get("message_type") or 1) != 1:
                    continue
                from_uid = str(m.get("from_user_id") or "").strip()
                ctx_tok = str(m.get("context_token") or "").strip()
                text = _extract_incoming_text(m)
                if not from_uid or not text:
                    continue

                msg_id = str(m.get("message_id") or m.get("seq") or "")
                mkey = msg_id or hashlib.md5(f"{from_uid}:{m.get('create_time_ms', '')}:{text}".encode("utf-8")).hexdigest()
                if not _mark_seen_if_new(mkey):
                    add_log("iLink", "命中消息重复保护，已跳过重复投递")
                    continue

                with _LOCK:
                    _RUNTIME["last_msg_at"] = int(time.time())
                add_log("iLink", f"收到微信提问：{text[:60]}")
                try:
                    _WORK_QUEUE.put_nowait({
                        "from_user_id": from_uid,
                        "context_token": ctx_tok,
                        "text": text,
                        "base_url": base_url,
                        "bot_token": bot_token,
                        "account": account,
                    })
                except queue.Full:
                    add_log("iLink", "处理队列已满，暂缓接收新消息", level="WARN")
        except Exception as e:
            if _STOP_EVENT.is_set():
                break
            err_s = str(e)
            # 长轮询正常超时属于预期行为，直接发起下一轮
            if "timed out" in err_s.lower():
                continue
            with _LOCK:
                _RUNTIME["last_error"] = err_s[:180]
            add_log("iLink", f"长轮询瞬时异常，{int(backoff)}s 后重连：{err_s[:160]}", level="WARN")
            _STOP_EVENT.wait(backoff)
            backoff = min(30.0, backoff * 1.8)

    with _LOCK:
        _RUNTIME["connecting"] = False


def _start_loops_locked(sess: dict[str, Any]) -> None:
    global _POLL_THREAD, _WORK_THREAD
    with _LOCK:
        _STOP_EVENT.clear()
        _RUNTIME["hub_running"] = True
        _RUNTIME["connected"] = True
        _RUNTIME["connecting"] = False
        _RUNTIME["bot_id"] = str(sess.get("bot_id") or "")
        _RUNTIME["user_id"] = str(sess.get("user_id") or "")
        _RUNTIME["base_url"] = str(sess.get("base_url") or ILINK_DEFAULT_BASE)
        _RUNTIME["account"] = str(sess.get("account") or _RUNTIME.get("account") or _pick_default_account())
        _RUNTIME["last_error"] = ""
        if _WORK_THREAD is None or not _WORK_THREAD.is_alive():
            _WORK_THREAD = threading.Thread(target=_worker_loop, name="siwx-agent-hub-worker", daemon=True)
            _WORK_THREAD.start()
        if _POLL_THREAD is None or not _POLL_THREAD.is_alive():
            _POLL_THREAD = threading.Thread(target=_poll_loop, name="siwx-agent-hub-poll", daemon=True)
            _POLL_THREAD.start()


def start_hub_on_boot() -> None:
    """应用主进程启动时调用：标记 Agent Hub 运行中；若已保存扫码凭证则自动续连。"""
    with _LOCK:
        _RUNTIME["hub_running"] = True
        if not _RUNTIME["account"]:
            _RUNTIME["account"] = _pick_default_account()
    add_log("系统", "Agent Hub 已在主进程内启动（纯本地直连，不开放额外本地桥接端口）")
    sess = _load_session()
    if sess.get("bot_token"):
        add_log("iLink", "检测到已保存的微信机器人会话，正在自动恢复连接")
        _start_loops_locked(sess)


def disconnect() -> dict[str, Any]:
    """断开微信机器人连接并清除本地保存的 bot_token。"""
    global _QR_WATCH_SEQ
    _STOP_EVENT.set()
    _clear_session()
    with _LOCK:
        _QR_WATCH_SEQ += 1
        _RUNTIME["connected"] = False
        _RUNTIME["connecting"] = False
        _RUNTIME["bot_id"] = ""
        _RUNTIME["user_id"] = ""
        _RUNTIME["qr_token"] = ""
        _RUNTIME["qr_url"] = ""
        _RUNTIME["qr_status"] = "idle"
        _RUNTIME["qr_watching"] = False
        _RUNTIME["last_error"] = ""
    add_log("系统", "已断开微信机器人连接并清除本地凭证")
    return {"ok": True, "connected": False}


def set_bound_account(account: str) -> dict[str, Any]:
    if not account or not validate.valid_account(account):
        raise ValueError("无效的微信号参数")
    with _LOCK:
        _RUNTIME["account"] = account
    sess = _load_session()
    if sess:
        sess["account"] = account
        _save_session(sess)
    return {"ok": True, "account": account}


def get_status(account: str = "") -> dict[str, Any]:
    """返回 Agent Hub 全量运行状态、AI 配置与本地数据库就绪状态。"""
    if account and validate.valid_account(account):
        with _LOCK:
            if not _RUNTIME["account"]:
                _RUNTIME["account"] = account

    # 检查 AI 引擎是否已配置
    ai_ready = False
    ai_name = ""
    try:
        eng = ai_providers.resolve_engine()
        if eng:
            ai_ready = True
            ai_name = str(eng.get("name") or eng.get("id") or "")
    except Exception:
        pass

    # 检查本地已解密账号数
    root = _stats._out_root()
    accs = [d.name for d in sorted(root.iterdir()) if d.is_dir() and (d / "message").is_dir()] if root.is_dir() else []

    with _LOCK:
        st = dict(_RUNTIME)
    if not st["account"] and accs:
        st["account"] = accs[0]

    return {
        "ok": True,
        "hub_running": bool(st["hub_running"]),
        "connected": bool(st["connected"]),
        "bot_id": st["bot_id"],
        "user_id": st["user_id"],
        "account": st["account"],
        "accounts_count": len(accs),
        "db_ready": len(accs) > 0,
        "ai_ready": ai_ready,
        "ai_name": ai_name,
        "qr_status": st["qr_status"],
        "last_poll_at": st["last_poll_at"],
        "last_msg_at": st["last_msg_at"],
        "last_error": st["last_error"],
    }


def get_generated_image_path(filename: str) -> Path | None:
    """安全校验并返回 Agent Hub 生成的图片路径（防路径穿越）。"""
    clean = Path(filename or "").name
    if not clean or clean != filename or not clean.endswith(".png"):
        return None
    p = _images_dir() / clean
    return p if p.is_file() else None
