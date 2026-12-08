"""实时提醒引擎：红包极速强提醒 + 免打扰群关键词哨兵（纯本地只读，零封号风险）。

设计原则：
1. 纯只读监测：仅扫描 live_sync 刚刚定向解密的新增分片，绝不注入微信、绝不自动拆包；
2. 专治免打扰群：无论微信群是否开启「消息免打扰」，只要消息落盘即在 ~1 秒内捕获；
3. 严防历史轰炸：每个账号维护水位线时间戳 + SQLite 唯一键去重，仅对启动/开启之后
   最近 120 秒内的新鲜红包与关键词命中触发弹窗与提示音；
4. 跨平台原生提醒：macOS 通知中心 + afplay 清脆音效，Windows 原生 WinRT Toast + 提示音
   （子进程全带 CREATE_NO_WINDOW 不闪黑框），并支持一键将微信窗口切到前台。
"""
from __future__ import annotations

import html
import json
import os
import platform
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from siwx import logger as _slog, paths as _paths, validate

# 微信 4.x 红包复合 localType 常数（与 api_chat.COMPOSITE_49_LABELS 对齐）
RED_PACKET_COMPOSITE_TYPE = 8594229559345
RED_PACKET_SUBTYPE = RED_PACKET_COMPOSITE_TYPE >> 16
TRANSFER_COMPOSITE_TYPE = 8589934592049
TRANSFER_SUBTYPE = TRANSFER_COMPOSITE_TYPE >> 16

# 仅对最近 2 分钟内的新鲜消息触发弹窗提醒，彻底杜绝历史旧红包刷屏
FRESH_WINDOW_SECONDS = 120

_LOCK = threading.Lock()
_WATERMARKS: dict[str, int] = {}
_SENDER_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_\-]+):\n")

_DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "fast_mode": True,
    "red_packet_enabled": True,
    "keyword_enabled": False,
    "keywords": [],
    "scope": "all",  # all | groups | whitelist
    "whitelist_chats": [],
    "ignore_chats": [],
    "ignore_self": True,
    "sound_enabled": True,
    "system_notify": True,
    "auto_activate_wechat": False,
}


def _cfg_path() -> Path:
    return _paths.data_dir() / "live_alerts.json"


def _events_db_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    d = _paths.data_dir() / "watch_history"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{account}_alerts.sqlite"


def _init_events_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            chat_hash TEXT NOT NULL,
            chat TEXT NOT NULL,
            chat_display TEXT NOT NULL,
            server_id TEXT NOT NULL,
            local_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            sender_wxid TEXT NOT NULL,
            sender_name TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            matched_keyword TEXT NOT NULL DEFAULT '',
            captured_at INTEGER NOT NULL,
            UNIQUE(kind, chat_hash, server_id, local_id)
        );
        CREATE INDEX IF NOT EXISTS idx_alert_ts ON alert_events(ts DESC, id DESC);
    """)


# ── 1. 配置读写与校验 ─────────────────────────────────────────────────

def _clean_str_list(val: Any, limit: int = 100) -> list[str]:
    if isinstance(val, str):
        raw_items = re.split(r"[,，;\n]+", val)
    elif isinstance(val, list):
        raw_items = [str(x or "") for x in val]
    else:
        return []
    out: list[str] = []
    for x in raw_items:
        s = x.strip()
        if s and s not in out:
            out.append(s[:80])
        if len(out) >= limit:
            break
    return out


def load_config() -> dict[str, Any]:
    cfg = dict(_DEFAULT_CONFIG)
    p = _cfg_path()
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update({k: raw[k] for k in _DEFAULT_CONFIG if k in raw})
    except Exception as e:
        _slog.warn("alerts", f"读取 live_alerts.json 失败，回退默认配置: {e}")

    for bk in (
        "enabled", "fast_mode", "red_packet_enabled", "keyword_enabled",
        "ignore_self", "sound_enabled", "system_notify", "auto_activate_wechat",
    ):
        cfg[bk] = bool(cfg.get(bk))
    sc = str(cfg.get("scope") or "all").strip().lower()
    cfg["scope"] = sc if sc in ("all", "groups", "whitelist") else "all"
    cfg["keywords"] = _clean_str_list(cfg.get("keywords"), limit=50)
    cfg["whitelist_chats"] = _clean_str_list(cfg.get("whitelist_chats"), limit=200)
    cfg["ignore_chats"] = _clean_str_list(cfg.get("ignore_chats"), limit=200)
    return cfg


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    prev = load_config()
    merged = dict(prev)
    for k in _DEFAULT_CONFIG:
        if k in (patch or {}):
            merged[k] = patch[k]

    # 归一化
    merged["keywords"] = _clean_str_list(merged.get("keywords"), limit=50)
    merged["whitelist_chats"] = _clean_str_list(merged.get("whitelist_chats"), limit=200)
    merged["ignore_chats"] = _clean_str_list(merged.get("ignore_chats"), limit=200)
    sc = str(merged.get("scope") or "all").strip().lower()
    merged["scope"] = sc if sc in ("all", "groups", "whitelist") else "all"
    for bk in (
        "enabled", "fast_mode", "red_packet_enabled", "keyword_enabled",
        "ignore_self", "sound_enabled", "system_notify", "auto_activate_wechat",
    ):
        merged[bk] = bool(merged.get(bk))

    p = _cfg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)

    # 从关闭切到开启时刷新全部水位线，避免开启瞬间把刚才旧红包补弹出来
    if merged["enabled"] and not prev["enabled"]:
        now = int(time.time())
        with _LOCK:
            for k in list(_WATERMARKS.keys()):
                _WATERMARKS[k] = max(_WATERMARKS[k], now)

    # 联动 live_sync 极速模式；若用户开启提醒且实时同步处于暂停状态，自动顺手打开实时同步
    try:
        from siwx import live_sync
        live_sync.set_fast_mode(bool(merged["enabled"] and merged["fast_mode"]))
        if merged["enabled"] and not live_sync.get_status().get("enabled"):
            live_sync.set_enabled(True)
    except Exception:
        pass

    return load_config()


def init_account_watermark(account: str, ts: int | None = None) -> None:
    """初始化账号水位线，确保首次启动绝不回放历史红包或旧消息提醒。"""
    if not account:
        return
    now = int(ts if ts is not None else time.time())
    with _LOCK:
        _WATERMARKS[account] = max(_WATERMARKS.get(account, 0), now)


# ── 2. 微信红包精准识别与关键词匹配 ──────────────────────────────────

def _xml_tag(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", text or "", re.S | re.I)
    if not m:
        return ""
    val = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S)
    return html.unescape(val).strip()


def detect_red_packet(local_type: int, raw_text: str) -> dict[str, str] | None:
    """判断单条消息是否为微信红包，并提取祝福语；非红包返回 None。"""
    ltype = int(local_type or 0)
    base_t = ltype & 0xFFFF
    sub_t = (ltype >> 16) if ltype > 0xFFFF else 0

    # 明确排除转账消息（避免转账误报为红包）
    if base_t == 49 and sub_t == TRANSFER_SUBTYPE:
        return None

    text = raw_text or ""
    low = text.lower()
    is_rp = False

    if base_t == 49 and sub_t == RED_PACKET_SUBTYPE:
        is_rp = True
    elif base_t == 49 and "<wcpayinfo" in low:
        # XML 内排除纯转账节点（feedesc/transferid 且无红包标识）
        is_transfer_xml = ("<transferid>" in low or "<paysubtype>" in low) and (
            "c2cbizmessagehandler" not in low and "<sendertitle>" not in low
        )
        if not is_transfer_xml and (
            "<type>2001</type>" in low
            or "c2cbizmessagehandler" in low
            or "<sendertitle>" in low
            or "<receivertitle>" in low
            or "微信红包" in text
        ):
            is_rp = True

    if not is_rp:
        return None

    wishing = (
        _xml_tag(text, "sendertitle")
        or _xml_tag(text, "receivertitle")
        or _xml_tag(text, "title")
        or "恭喜发财，大吉大利"
    )
    wishing = re.sub(r"\s+", " ", wishing).strip()[:100]
    if wishing in ("[微信红包]", "微信红包"):
        wishing = "恭喜发财，大吉大利"
    return {"wishing": wishing}


def _extract_searchable_text(local_type: int, text: str) -> str:
    """提取可用于关键词匹配的可读文本（支持普通文本、引用回复与链接卡片标题）。"""
    base_t = int(local_type or 0) & 0xFFFF
    if base_t == 1:
        return (text or "").strip()
    if base_t in (49, 57):
        title = _xml_tag(text, "title")
        des = _xml_tag(text, "des")
        return " ".join(p for p in (title, des) if p).strip()
    return ""


def match_keywords(text: str, keywords: list[str]) -> str:
    """大小写不敏感匹配首个命中的关键词，未命中返回空串。"""
    if not text or not keywords:
        return ""
    low = text.lower()
    for kw in keywords:
        k = (kw or "").strip()
        if k and k.lower() in low:
            return k
    return ""


def _chat_allowed(chat: str, cfg: dict[str, Any]) -> bool:
    if not chat:
        return False
    if chat in set(cfg.get("ignore_chats") or []):
        return False
    scope = cfg.get("scope") or "all"
    if scope == "groups":
        return chat.endswith("@chatroom")
    if scope == "whitelist":
        return chat in set(cfg.get("whitelist_chats") or [])
    return True


# ── 3. 跨平台原生桌面通知、清脆提示音与一键切到微信 ──────────────────

def _no_window_kwargs() -> dict[str, Any]:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def activate_wechat_window() -> dict[str, Any]:
    """一键将本机微信窗口唤起到前台，方便用户手点抢红包或回复消息。"""
    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            r = subprocess.run(
                ["osascript", "-e", 'tell application "WeChat" to activate'],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode != 0:
                subprocess.run(
                    ["osascript", "-e", 'tell application "微信" to activate'],
                    capture_output=True, text=True, timeout=5,
                )
            return {"ok": True, "message": "已将微信切到前台"}

        if sys_name == "Windows":
            ps = (
                "Add-Type @'\n"
                "using System;\n"
                "using System.Runtime.InteropServices;\n"
                "public class WxFocus {\n"
                "  [DllImport(\"user32.dll\")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);\n"
                "  [DllImport(\"user32.dll\")] public static extern bool SetForegroundWindow(IntPtr hWnd);\n"
                "}\n"
                "'@;\n"
                "$p = Get-Process -Name WeChat,Weixin -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1;\n"
                "if ($p) { [WxFocus]::ShowWindow($p.MainWindowHandle, 9) | Out-Null; [WxFocus]::SetForegroundWindow($p.MainWindowHandle) | Out-Null; exit 0 } else { exit 1 }"
            )
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=6,
                **_no_window_kwargs(),
            )
            if r.returncode == 0:
                return {"ok": True, "message": "已将微信切到前台"}
            return {"ok": False, "message": "未找到正在显示的微信主窗口（可能已最小化到托盘）"}

        return {"ok": False, "message": "当前系统暂不支持自动切回微信窗口"}
    except Exception as e:
        return {"ok": False, "message": f"切回微信失败：{e}"}


def play_alert_sound(kind: str = "red_packet") -> None:
    """异步播放清脆提示音，绝不阻塞主同步循环。"""
    def _play():
        sys_name = platform.system()
        try:
            if sys_name == "Darwin":
                sound_file = (
                    "/System/Library/Sounds/Glass.aiff"
                    if kind == "red_packet"
                    else "/System/Library/Sounds/Pop.aiff"
                )
                if Path(sound_file).is_file():
                    subprocess.run(["afplay", sound_file], capture_output=True, timeout=4)
                    if kind == "red_packet":
                        # 红包双响更醒目，区别于普通消息提示
                        time.sleep(0.12)
                        subprocess.run(["afplay", sound_file], capture_output=True, timeout=4)
            elif sys_name == "Windows":
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                if kind == "red_packet":
                    time.sleep(0.16)
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass

    threading.Thread(target=_play, name="siwx-alert-sound", daemon=True).start()


def send_system_notification(title: str, subtitle: str, body: str, sound: bool = True) -> None:
    """发送跨平台原生系统通知（macOS 通知中心 / Windows 10/11 原生 Toast）。"""
    def _send():
        sys_name = platform.system()
        try:
            if sys_name == "Darwin":
                t_esc = (title or "").replace("\\", "\\\\").replace('"', '\\"')
                s_esc = (subtitle or "").replace("\\", "\\\\").replace('"', '\\"')
                b_esc = (body or "").replace("\\", "\\\\").replace('"', '\\"')
                snd = ' sound name "Glass"' if sound else ""
                script = f'display notification "{b_esc}" with title "{t_esc}" subtitle "{s_esc}"{snd}'
                subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
            elif sys_name == "Windows":
                def _xml_e(x: str) -> str:
                    return (x or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "''")
                line1 = _xml_e(title)
                line2 = _xml_e(f"{subtitle} · {body}" if subtitle else body)
                ps = (
                    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
                    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
                    f"$xml = '<toast duration=\"short\"><visual><binding template=\"ToastText02\"><text id=\"1\">{line1}</text><text id=\"2\">{line2}</text></binding></visual></toast>';"
                    "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument;"
                    "$doc.LoadXml($xml);"
                    "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc);"
                    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Stories in WX').Show($toast);"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True, timeout=8,
                    **_no_window_kwargs(),
                )
        except Exception as e:
            _slog.detailed("alerts", f"发送系统通知失败: {e}")

    threading.Thread(target=_send, name="siwx-alert-notify", daemon=True).start()


def dispatch_alert(event: dict[str, Any], cfg: dict[str, Any]) -> None:
    """触发实际提醒动作（系统通知 + 提示音 + 可选自动切微信前台 + 前端角标递增）。"""
    kind = event.get("kind") or "red_packet"
    if cfg.get("system_notify", True):
        send_system_notification(
            title=event.get("title") or "微信提醒",
            subtitle=event.get("chat_display") or "",
            body=event.get("body") or "",
            sound=bool(cfg.get("sound_enabled", True)),
        )
    if cfg.get("sound_enabled", True):
        play_alert_sound(kind)
    if kind == "red_packet" and cfg.get("auto_activate_wechat", False):
        threading.Thread(target=activate_wechat_window, name="siwx-alert-focus", daemon=True).start()
    try:
        from siwx import live_sync
        live_sync.bump_alert_rev()
    except Exception:
        pass


# ── 4. 跟随 live_sync 定向秒扫新增消息分片 ───────────────────────────

def scan_updated_shards(
    account: str,
    ok_rels: list[str],
    acc_dir: Path | None = None,
    now_ts: int | None = None,
    dispatch: bool = True,
) -> list[dict[str, Any]]:
    """仅扫描本次刚解密的 message_*.db 分片中最近的新鲜消息，毫秒级捕获红包与关键词。"""
    cfg = load_config()
    if not cfg.get("enabled"):
        return []
    if not cfg.get("red_packet_enabled") and not (cfg.get("keyword_enabled") and cfg.get("keywords")):
        return []
    if not validate.valid_account(account):
        return []

    acc = acc_dir or validate.account_dir(account, must_exist=True)
    if acc is None or not (acc / "message").is_dir():
        return []

    # 仅定位本次确实变动的 message/*.db（过滤 biz_message 公众号分片）
    target_dbs: list[Path] = []
    for rel in ok_rels or []:
        norm = str(rel or "").replace("\\", "/")
        if "message" not in norm.lower() or not norm.lower().endswith(".db"):
            continue
        if Path(norm).name.startswith("biz_message"):
            continue
        p = acc / norm
        if p.is_file() and p not in target_dbs:
            target_dbs.append(p)
    if not target_dbs:
        return []

    from siwx import api_chat

    now = int(now_ts if now_ts is not None else time.time())
    with _LOCK:
        wm = _WATERMARKS.get(account, 0)
        if wm == 0:
            # 首次未建水位线时兜底回退 5 秒，避免历史刷屏
            wm = now - 5
            _WATERMARKS[account] = now
    cutoff = max(wm - 2, now - FRESH_WINDOW_SECONDS)

    names = api_chat._contact_names(acc)
    tmap = api_chat._table_to_chat_map(acc)
    my_base, self_ids = api_chat.self_ids_for(acc, account)

    candidates: list[dict[str, Any]] = []
    max_seen_ts = wm

    for db in target_dbs:
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
            try:
                tables = [
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                    )
                ]
                smap = api_chat._sender_map(conn)
            except sqlite3.Error:
                continue

            for table in tables:
                chat = tmap.get(table, "")
                if not chat or api_chat._is_official_account(chat):
                    continue
                if not _chat_allowed(chat, cfg):
                    continue
                is_group = chat.endswith("@chatroom")
                try:
                    rows = conn.execute(
                        f"SELECT local_id, server_id, local_type, create_time, "
                        f"origin_source, real_sender_id, message_content "
                        f"FROM [{table}] WHERE create_time >= ? "
                        f"ORDER BY create_time DESC LIMIT 60",
                        (cutoff,),
                    ).fetchall()
                except sqlite3.Error:
                    continue

                for lid, sid, ltype, ts, origin, rsid, raw in rows:
                    if raw is None:
                        continue
                    ts_i = int(ts or 0)
                    if ts_i > max_seen_ts:
                        max_seen_ts = ts_i
                    text = api_chat._decode_content(raw)
                    if not text:
                        continue

                    # 剥离群聊发送者前缀并解析发送者
                    body_text = text
                    p_sender = ""
                    m_pre = _SENDER_PREFIX_RE.match(text[:100])
                    if m_pre and (
                        m_pre.group(1).startswith("wxid_")
                        or m_pre.group(1).startswith("gh_")
                        or m_pre.group(1).endswith("@chatroom")
                    ):
                        p_sender = m_pre.group(1)
                        body_text = text[m_pre.end():]

                    sender_wxid = p_sender or api_chat._resolve_row_sender(
                        text, origin, rsid, smap, my_base, self_ids, is_group, chat
                    )
                    is_me = (sender_wxid in self_ids) or (not is_group and origin == 1)
                    if cfg.get("ignore_self", True) and is_me:
                        continue

                    sender_name = names.get(sender_wxid, sender_wxid) if sender_wxid else (
                        names.get(chat, chat) if not is_group else "群成员"
                    )
                    chat_display = names.get(chat, chat) or chat
                    ltype_i = int(ltype or 0)
                    sid_s = str(sid or "")
                    lid_i = int(lid or 0)

                    # 1. 优先判定红包
                    if cfg.get("red_packet_enabled"):
                        rp = detect_red_packet(ltype_i, body_text)
                        if rp is not None:
                            candidates.append({
                                "kind": "red_packet",
                                "chat_hash": table,
                                "chat": chat,
                                "chat_display": chat_display,
                                "server_id": sid_s,
                                "local_id": lid_i,
                                "ts": ts_i,
                                "sender_wxid": sender_wxid,
                                "sender_name": sender_name,
                                "title": f"红包提醒 · {chat_display}",
                                "body": f"{sender_name} 发了一个红包：{rp['wishing']}",
                                "matched_keyword": "",
                                "captured_at": now,
                            })
                            continue

                    # 2. 关键词哨兵匹配
                    if cfg.get("keyword_enabled") and cfg.get("keywords"):
                        searchable = _extract_searchable_text(ltype_i, body_text)
                        hit_kw = match_keywords(searchable, cfg["keywords"])
                        if hit_kw:
                            preview = re.sub(r"\s+", " ", searchable).strip()[:120]
                            candidates.append({
                                "kind": "keyword",
                                "chat_hash": table,
                                "chat": chat,
                                "chat_display": chat_display,
                                "server_id": sid_s,
                                "local_id": lid_i,
                                "ts": ts_i,
                                "sender_wxid": sender_wxid,
                                "sender_name": sender_name,
                                "title": f"关键词「{hit_kw}」· {chat_display}",
                                "body": f"{sender_name}: {preview}",
                                "matched_keyword": hit_kw,
                                "captured_at": now,
                            })

    with _LOCK:
        _WATERMARKS[account] = max(_WATERMARKS.get(account, 0), max_seen_ts)

    if not candidates:
        return []

    # 持久化去重写入 SQLite
    newly_triggered: list[dict[str, Any]] = []
    with _LOCK:
        with closing(sqlite3.connect(_events_db_path(account))) as wconn:
            _init_events_db(wconn)
            for ev in candidates:
                cur = wconn.execute(
                    """INSERT OR IGNORE INTO alert_events
                       (kind, chat_hash, chat, chat_display, server_id, local_id, ts,
                        sender_wxid, sender_name, title, body, matched_keyword, captured_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ev["kind"], ev["chat_hash"], ev["chat"], ev["chat_display"],
                        ev["server_id"], ev["local_id"], ev["ts"],
                        ev["sender_wxid"], ev["sender_name"], ev["title"], ev["body"],
                        ev["matched_keyword"], ev["captured_at"],
                    ),
                )
                if cur.rowcount > 0:
                    ev["id"] = int(cur.lastrowid or 0)
                    newly_triggered.append(ev)
            wconn.commit()

    if newly_triggered and dispatch:
        # 若同一瞬间捕获多条，最多连发 3 条系统通知防刷屏，全部都会留在记录列表里
        for ev in newly_triggered[:3]:
            dispatch_alert(ev, cfg)
        _slog.info(
            "alerts",
            f"实时提醒捕获 {len(newly_triggered)} 条新事件 (account={account}, "
            f"kinds={[e['kind'] for e in newly_triggered[:4]]})",
        )

    return newly_triggered


def on_sync_updated(account: str, ok_rels: list[str], is_initial: bool = False) -> None:
    """由 live_sync 在每次定向解密完成后调用。"""
    if is_initial:
        init_account_watermark(account)
        return
    try:
        scan_updated_shards(account, ok_rels, dispatch=True)
    except Exception as e:
        _slog.warn("alerts", f"实时提醒扫描异常: {e}")


# ── 5. 提醒记录查询、清空与测试触发 ──────────────────────────────────

def list_events(account: str, limit: int = 80) -> dict[str, Any]:
    """查询指定账号的提醒捕获历史与今日统计。"""
    if not validate.valid_account(account):
        raise ValueError("无效账号")
    p = _paths.data_dir() / "watch_history" / f"{account}_alerts.sqlite"
    if not p.is_file():
        return {"items": [], "today_red_packets": 0, "today_keywords": 0}

    now = time.localtime()
    today_start = int(time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1)))
    items: list[dict[str, Any]] = []
    today_rp = 0
    today_kw = 0

    with closing(sqlite3.connect(f"file:{p}?mode=ro", uri=True)) as conn:
        try:
            row_cnt = conn.execute(
                """SELECT
                       SUM(CASE WHEN kind='red_packet' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN kind='keyword' THEN 1 ELSE 0 END)
                   FROM alert_events WHERE ts >= ?""",
                (today_start,),
            ).fetchone()
            if row_cnt:
                today_rp = int(row_cnt[0] or 0)
                today_kw = int(row_cnt[1] or 0)
            rows = conn.execute(
                """SELECT id, kind, chat, chat_display, ts, sender_wxid, sender_name,
                          title, body, matched_keyword, captured_at
                   FROM alert_events
                   ORDER BY ts DESC, id DESC LIMIT ?""",
                (max(1, min(int(limit or 80), 300)),),
            ).fetchall()
            for r in rows:
                items.append({
                    "id": int(r[0]),
                    "kind": r[1],
                    "chat": r[2],
                    "chat_display": r[3],
                    "ts": int(r[4]),
                    "sender_wxid": r[5],
                    "sender_name": r[6],
                    "title": r[7],
                    "body": r[8],
                    "matched_keyword": r[9],
                    "captured_at": int(r[10]),
                })
        except sqlite3.Error:
            pass

    return {
        "items": items,
        "today_red_packets": today_rp,
        "today_keywords": today_kw,
    }


def clear_events(account: str) -> int:
    """清空指定账号的提醒历史记录。"""
    if not validate.valid_account(account):
        raise ValueError("无效账号")
    p = _paths.data_dir() / "watch_history" / f"{account}_alerts.sqlite"
    if not p.is_file():
        return 0
    with _LOCK:
        with closing(sqlite3.connect(p)) as conn:
            cur = conn.execute("DELETE FROM alert_events")
            deleted = int(cur.rowcount or 0)
            conn.commit()
    return deleted


def send_test_alert() -> dict[str, Any]:
    """触发一条本地测试红包通知与清脆提示音，验证桌面通知与音量是否正常。"""
    cfg = load_config()
    ev = {
        "kind": "red_packet",
        "chat_display": "测试群聊",
        "title": "红包提醒 · 测试群聊",
        "body": "群友发了一个红包：恭喜发财，大吉大利（这是一条测试提醒）",
    }
    send_system_notification(
        title=ev["title"],
        subtitle=ev["chat_display"],
        body=ev["body"],
        sound=bool(cfg.get("sound_enabled", True)),
    )
    if cfg.get("sound_enabled", True):
        play_alert_sound("red_packet")
    return {"ok": True, "message": "已发送测试红包通知并播放提示音"}
