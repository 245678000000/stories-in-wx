"""本地微信收藏解析与多格式导出模块（读取 output/<wxid>/favorite/favorite.db）。

纯本地只读解析微信 4.x 收藏库 `fav_db_item` / `fav_tag_db_item` / `fav_bind_tag_db_item`：
- 支持笔记/文本、网页链接/公众号文章、图片、语音、视频、文件、位置、合并聊天记录等全部常见收藏类型；
- 支持关键词检索、按类型筛选、按标签与星标筛选；
- 支持一键导出为 Markdown / JSON / HTML。
"""
from __future__ import annotations

import html as _html
import json
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from siwx import logger as _slog, validate

# 微信收藏 fav_db_item.type 常见类型映射
FAV_TYPE_MAP = {
    1: ("text", "文本"),
    2: ("image", "图片"),
    3: ("voice", "语音"),
    4: ("video", "视频"),
    5: ("link", "链接"),
    6: ("location", "位置"),
    7: ("music", "音乐"),
    8: ("file", "文件"),
    14: ("record", "聊天记录"),
    16: ("video", "短视频"),
    18: ("note", "笔记"),
    19: ("miniprogram", "小程序"),
    20: ("finder", "视频号"),
}


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    try:
        # 微信收藏 update_time 有时是毫秒级（13 位）
        val = int(ts)
        if val > 10_000_000_000:
            val //= 1000
        return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _norm_ts(ts: int) -> int:
    try:
        val = int(ts or 0)
        return val // 1000 if val > 10_000_000_000 else val
    except Exception:
        return 0


def _child_text(el: ET.Element | None, path: str) -> str:
    if el is None:
        return ""
    node = el.find(path)
    if node is None or node.text is None:
        return ""
    return node.text.strip()


def _parse_fav_xml(raw_xml: str, fav_type: int) -> dict[str, Any]:
    """宽容解析微信收藏 <favitem> XML，提取标题、正文、链接、位置与附件摘要。"""
    out: dict[str, Any] = {
        "title": "",
        "desc": "",
        "url": "",
        "source_app": "",
        "location": "",
        "attachments": [],
        "raw_text": "",
    }
    if not raw_xml:
        return out
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        # 容错：非标准 XML 时保留剥离标签后的纯文本
        out["desc"] = raw_xml.strip()[:1200]
        out["raw_text"] = out["desc"]
        return out

    title = _child_text(root, "title") or _child_text(root, "weburlitem/pagetitle")
    desc = _child_text(root, "desc") or _child_text(root, "weburlitem/pagedesc")
    url = _child_text(root, "weburlitem/clean_url") or _child_text(root, "weburlitem/link") or _child_text(root, "source/link")
    source_app = _child_text(root, "source/appname") or _child_text(root, "source/brand")

    loc_el = root.find("locitem")
    if loc_el is not None:
        poi = _child_text(loc_el, "poiname")
        label = _child_text(loc_el, "label")
        out["location"] = " · ".join(x for x in (poi, label) if x)

    # 提取 datalist/dataitem 附件（笔记段落、图片、文件、聊天记录子项等）
    note_lines: list[str] = []
    attachments: list[dict[str, Any]] = []
    for di in root.findall(".//datalist/dataitem"):
        dtype = (di.attrib.get("datatype") or "").strip()
        dtitle = _child_text(di, "datatitle")
        ddesc = _child_text(di, "datadesc")
        dfmt = _child_text(di, "datafmt")
        dsize = _child_text(di, "fullsize")
        dsrc = _child_text(di, "datasrcname")
        dtime = _child_text(di, "datasrctime")
        durl = _child_text(di, "streamweburl") or _child_text(di, "cdn_dataurl")
        if dtype == "1" and (ddesc or dtitle):
            note_lines.append((f"{dsrc}：" if dsrc else "") + (ddesc or dtitle))
        attachments.append({
            "datatype": dtype,
            "title": dtitle,
            "desc": ddesc[:300],
            "fmt": dfmt,
            "size": int(dsize) if dsize.isdigit() else 0,
            "sender": dsrc,
            "time": dtime,
            "url": durl,
        })

    if not desc and note_lines:
        desc = "\n".join(note_lines)
    if not title and attachments:
        title = attachments[0].get("title") or ""
    if not title and out["location"]:
        title = out["location"]

    out["title"] = title
    out["desc"] = desc
    out["url"] = url
    out["source_app"] = source_app
    out["attachments"] = attachments[:30]
    out["raw_text"] = "\n".join(
        x for x in [title, desc, out["location"], source_app, url] if x
    )
    return out


def _load_contact_names(acc: Path) -> dict[str, str]:
    cdb = acc / "contact" / "contact.db"
    if not cdb.is_file():
        return {}
    names: dict[str, str] = {}
    try:
        conn = sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)
        try:
            for un, remark, nick, alias in conn.execute(
                "SELECT username, remark, nick_name, alias FROM contact"
            ):
                un = (un or "").strip()
                if not un:
                    continue
                for v in (remark, nick, alias):
                    v = (v or "").strip()
                    if v and v != un:
                        names[un] = v
                        break
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return names


def list_favorites(
    account: str,
    q: str = "",
    kind: str = "",
    tag: str = "",
    star_only: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """读取并筛选指定账号的本地微信收藏。"""
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return {"ok": False, "error": "账号不存在或未解密", "items": [], "tags": [], "counts": {}}
    fdb = acc / "favorite" / "favorite.db"
    if not fdb.is_file():
        return {
            "ok": True,
            "has_db": False,
            "total": 0,
            "items": [],
            "tags": [],
            "counts": {},
            "notice": "当前账号目录中暂无已解密的 favorite.db 收藏库",
        }

    names = _load_contact_names(acc)
    tags_by_id: dict[int, str] = {}
    item_tags: dict[int, list[str]] = {}
    raw_rows: list[tuple] = []

    conn = sqlite3.connect(f"file:{fdb}?mode=ro", uri=True)
    try:
        try:
            for tid, tname in conn.execute("SELECT local_id, name FROM fav_tag_db_item"):
                if tname:
                    tags_by_id[int(tid)] = str(tname).strip()
            for t_lid, f_lid in conn.execute("SELECT tag_local_id, fav_local_id FROM fav_bind_tag_db_item"):
                tn = tags_by_id.get(int(t_lid))
                if tn:
                    item_tags.setdefault(int(f_lid), []).append(tn)
        except sqlite3.Error:
            pass

        cols = {r[1] for r in conn.execute("PRAGMA table_info(fav_db_item)")}
        has_star = "star" in cols
        star_expr = "star" if has_star else "0"
        sql = (
            f"SELECT local_id, server_id, type, update_time, content, fromusr, realchatname, {star_expr} "
            f"FROM fav_db_item ORDER BY update_time DESC, local_id DESC"
        )
        raw_rows = list(conn.execute(sql))
    except sqlite3.Error as e:
        _slog.warn("fav", f"读取 favorite.db 失败: {e}")
        return {"ok": False, "error": f"读取收藏库失败：{e}", "items": [], "tags": [], "counts": {}}
    finally:
        conn.close()

    q_low = (q or "").strip().lower()
    kind_f = (kind or "").strip().lower()
    tag_f = (tag or "").strip()

    counts: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for lid, sid, ftype, utime, content, fromusr, realchat, star in raw_rows:
        kind_key, kind_label = FAV_TYPE_MAP.get(int(ftype or 0), ("other", f"类型 {ftype}"))
        parsed = _parse_fav_xml(content or "", int(ftype or 0))
        ts = _norm_ts(utime)
        from_u = (fromusr or "").strip()
        chat_u = (realchat or "").strip()
        tags = item_tags.get(int(lid), [])
        is_star = bool(star)

        counts[kind_key] = counts.get(kind_key, 0) + 1

        if kind_f and kind_key != kind_f:
            continue
        if star_only and not is_star:
            continue
        if tag_f and tag_f not in tags:
            continue
        if q_low:
            hay = f"{parsed['raw_text']} {names.get(from_u, from_u)} {' '.join(tags)}".lower()
            if q_low not in hay:
                continue

        items.append({
            "id": int(lid),
            "server_id": int(sid or 0),
            "type": int(ftype or 0),
            "kind": kind_key,
            "kind_label": kind_label,
            "ts": ts,
            "time_text": _fmt_ts(ts),
            "title": parsed["title"] or f"收藏 · {kind_label}",
            "desc": parsed["desc"],
            "url": parsed["url"],
            "source_app": parsed["source_app"],
            "location": parsed["location"],
            "from_username": from_u,
            "from_display": names.get(from_u, from_u) if from_u else "",
            "chat_display": names.get(chat_u, chat_u) if chat_u else "",
            "star": is_star,
            "tags": tags,
            "attachments": parsed["attachments"],
        })

    total_matched = len(items)
    return {
        "ok": True,
        "has_db": True,
        "total_all": len(raw_rows),
        "total": total_matched,
        "counts": counts,
        "tags": sorted(set(tags_by_id.values())),
        "items": items[:max(1, min(int(limit), 1000))],
    }


def export_favorites_bytes(
    account: str,
    fmt: str = "markdown",
    q: str = "",
    kind: str = "",
    tag: str = "",
    star_only: bool = False,
) -> tuple[bytes, str, str]:
    """将筛选后的微信收藏导出为 (字节内容, mimetype, 推荐文件名)。"""
    res = list_favorites(account, q=q, kind=kind, tag=tag, star_only=star_only, limit=1000)
    items = res.get("items") or []
    stamp = time.strftime("%Y%m%d_%H%M%S")
    fmt_low = (fmt or "markdown").lower()

    if fmt_low == "json":
        payload = {
            "account": account,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(items),
            "items": items,
        }
        return (
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            "application/json; charset=utf-8",
            f"wechat_favorites_{stamp}.json",
        )

    if fmt_low == "html":
        cards = []
        for it in items:
            tags_html = "".join(f'<span class="tag">{_html.escape(t)}</span>' for t in it["tags"])
            link_html = (
                f'<p><a href="{_html.escape(it["url"])}" target="_blank" rel="noreferrer">{_html.escape(it["url"])}</a></p>'
                if it["url"].startswith(("http://", "https://")) else ""
            )
            desc_html = f'<pre class="desc">{_html.escape(it["desc"])}</pre>' if it["desc"] else ""
            cards.append(
                f'<article class="card"><div class="meta"><b>{_html.escape(it["kind_label"])}</b>'
                f' · {_html.escape(it["time_text"])}'
                f'{(" · 来源：" + _html.escape(it["from_display"])) if it["from_display"] else ""}'
                f'{tags_html}</div><h3>{_html.escape(it["title"])}</h3>{desc_html}{link_html}</article>'
            )
        doc = (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
            '<title>微信收藏导出</title><style>'
            'body{max-width:820px;margin:0 auto;padding:24px 16px;background:#f6f6f4;font:14px/1.7 -apple-system,sans-serif;color:#1c1d1f}'
            '.card{background:#fff;border:1px solid #e5e5e3;border-radius:12px;padding:16px 18px;margin-bottom:14px}'
            '.meta{font-size:12px;color:#777;margin-bottom:6px}.tag{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:99px;background:#e8f8ef;color:#078f47}'
            'h3{margin:0 0 8px;font-size:15.5px}.desc{white-space:pre-wrap;font:inherit;margin:6px 0;color:#333}'
            'a{color:#07944a;word-break:break-all}</style></head><body>'
            f'<h1>微信收藏导出（共 {len(items)} 条）</h1>' + "\n".join(cards) + '</body></html>'
        )
        return doc.encode("utf-8"), "text/html; charset=utf-8", f"wechat_favorites_{stamp}.html"

    # 默认 Markdown
    lines = [f"# 微信收藏导出（共 {len(items)} 条）", ""]
    for it in items:
        star_s = " ★" if it["star"] else ""
        lines.append(f"## [{it['kind_label']}] {it['title']}{star_s}")
        meta = [x for x in [it["time_text"], f"来源：{it['from_display']}" if it["from_display"] else "", f"标签：{'、'.join(it['tags'])}" if it["tags"] else ""] if x]
        if meta:
            lines.append(f"> {' · '.join(meta)}")
        lines.append("")
        if it["desc"]:
            lines.append(it["desc"])
            lines.append("")
        if it["url"]:
            lines.append(f"- 链接：{it['url']}")
        if it["location"]:
            lines.append(f"- 位置：{it['location']}")
        for att in it["attachments"]:
            if att.get("title") or att.get("fmt"):
                lines.append(f"- 附件：{att.get('title') or att.get('fmt')}")
        lines.append("\n---\n")
    return "\n".join(lines).encode("utf-8"), "text/markdown; charset=utf-8", f"wechat_favorites_{stamp}.md"
