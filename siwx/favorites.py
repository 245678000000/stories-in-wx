"""本地微信收藏解析与多格式导出模块（读取 output/<wxid>/favorite/favorite.db）。

纯本地只读解析微信 4.x 收藏库 `fav_db_item` / `fav_tag_db_item` / `fav_bind_tag_db_item`：
- 支持笔记/文本、网页链接/公众号文章、图片、语音、视频、文件、位置、合并聊天记录等全部常见收藏类型；
- 支持关键词检索、按类型筛选、按标签与星标筛选；
- 支持一键导出为 Markdown / JSON / HTML。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import html as _html
import json
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from siwx import logger as _slog, media as _media, validate

_MD5_RE = re.compile(r"^[0-9a-f]{32}$", re.I)
_IMAGE_FMTS = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "heic"}
_FAV_IMG_CACHE_LOCK = threading.Lock()
_FAV_IMG_PATH_CACHE: dict[tuple[str, str], Path] = {}
# 兜底无大小提示时的最大扫描解密文件数，防止极端大收藏目录阻塞请求
_FALLBACK_MAX_PROBE = 260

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
        "images": [],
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
    images: list[dict[str, Any]] = []
    for di in root.findall(".//datalist/dataitem"):
        dtype = (di.attrib.get("datatype") or "").strip()
        did = (di.attrib.get("dataid") or "").strip()
        dtitle = _child_text(di, "datatitle")
        ddesc = _child_text(di, "datadesc")
        dfmt = _child_text(di, "datafmt").lower()
        dsize_raw = _child_text(di, "fullsize")
        dsize = int(dsize_raw) if dsize_raw.isdigit() else 0
        tsize_raw = _child_text(di, "thumbfullsize")
        tsize = int(tsize_raw) if tsize_raw.isdigit() else 0
        fmd5 = _child_text(di, "fullmd5").lower()
        tmd5 = _child_text(di, "thumbfullmd5").lower()
        dsrc = _child_text(di, "datasrcname")
        dtime = _child_text(di, "datasrctime")
        durl = _child_text(di, "streamweburl") or _child_text(di, "cdn_dataurl")
        if dtype == "1" and (ddesc or dtitle):
            note_lines.append((f"{dsrc}：" if dsrc else "") + (ddesc or dtitle))

        is_img_item = (
            dtype == "2"
            or (dfmt in _IMAGE_FMTS and (bool(fmd5) or bool(tmd5)))
        )
        is_vid_thumb = (dtype in ("4", "15") and bool(tmd5))
        if is_img_item and (fmd5 or tmd5):
            images.append({
                "dataid": did,
                "md5": fmd5,
                "size": dsize,
                "thumb_md5": tmd5,
                "thumb_size": tsize,
                "fmt": dfmt or "jpg",
                "kind": "image",
            })
        elif is_vid_thumb:
            images.append({
                "dataid": did,
                "md5": tmd5,
                "size": tsize,
                "thumb_md5": "",
                "thumb_size": 0,
                "fmt": "jpg",
                "kind": "video_thumb",
            })

        attachments.append({
            "datatype": dtype,
            "dataid": did,
            "title": dtitle,
            "desc": ddesc[:300],
            "fmt": dfmt,
            "size": dsize,
            "sender": dsrc,
            "time": dtime,
            "url": durl,
            "md5": fmd5,
            "thumb_md5": tmd5,
            "is_image": is_img_item,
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
    out["images"] = images[:20]
    out["raw_text"] = "\n".join(
        x for x in [title, desc, out["location"], source_app, url] if x
    )
    return out


def _detect_plain_image(raw: bytes) -> tuple[bytes, str] | None:
    """识别明文图片字节流，返回 (bytes, mime)。"""
    if not raw or len(raw) < 12:
        return None
    if raw[:3] == b"\xff\xd8\xff":
        return raw, "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return raw, "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return raw, "image/webp"
    if raw[:2] == b"BM":
        return raw, "image/bmp"
    return None


def _decrypt_fav_file(path: Path, account: str) -> tuple[bytes, str] | None:
    """读取并解密微信本地收藏媒体文件（支持明文图与 V1/V2 .dat 加密图）。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) < 12:
        return None
    plain = _detect_plain_image(raw)
    if plain is not None:
        return plain
    dec = _media._decrypt_any(raw, account)
    if dec is not None:
        data_b, mime = dec
        if data_b and mime:
            return data_b, mime
    return None


def _fav_storage_dirs(account: str) -> list[Path]:
    """收集微信 4.x 本地收藏资源目录（business/favorite/{data,mid,thumb}）。"""
    dirs: list[Path] = []
    seen: set[Path] = set()
    try:
        cache_roots = _media._wechat_cache_roots(account)
    except Exception:
        cache_roots = []

    wx_acc_candidates: list[Path] = []
    for cr in cache_roots:
        p = Path(cr)
        wx_acc_candidates.append(p.parent)
        wx_acc_candidates.append(p)

    for base in wx_acc_candidates:
        for rel in (
            ("business", "favorite", "data"),
            ("business", "favorite", "mid"),
            ("business", "favorite", "thumb"),
            ("favorite", "data"),
            ("favorite", "thumb"),
        ):
            d = base.joinpath(*rel)
            if d.is_dir() and d not in seen:
                seen.add(d)
                dirs.append(d)
    return dirs


def _search_fav_dirs_by_md5(
    account: str,
    target_md5: str,
    *,
    expected_size: int = 0,
    dataid: str = "",
) -> tuple[bytes, str] | None:
    """在 business/favorite/{data,mid,thumb} 中按大小预筛 + 明文 MD5 密码学精确匹配定位图片。"""
    md5_low = (target_md5 or "").strip().lower()
    if not _MD5_RE.match(md5_low):
        return None
    did_low = (dataid or "").strip().lower()

    cache_key = (account, md5_low)
    with _FAV_IMG_CACHE_LOCK:
        cached_path = _FAV_IMG_PATH_CACHE.get(cache_key)
    if cached_path is not None and cached_path.is_file():
        got = _decrypt_fav_file(cached_path, account)
        if got is not None and hashlib.md5(got[0]).hexdigest() == md5_low:
            return got

    fav_dirs = _fav_storage_dirs(account)
    if not fav_dirs:
        return None

    # 收集候选文件：优先文件名直中，其次按明文/密文大小差精准预筛（V2 .dat 固定多 ~31 字节）
    priority_cands: list[tuple[int, Path]] = []
    fallback_cands: list[Path] = []

    for d in fav_dirs:
        try:
            for p in d.rglob("*"):
                if not p.is_file():
                    continue
                nm = p.name.lower()
                try:
                    sz = p.stat().st_size
                except OSError:
                    continue
                if sz < 16 or sz > 35 * 1024 * 1024:
                    continue
                if md5_low in nm or (did_low and did_low in nm):
                    priority_cands.append((-1, p))
                elif expected_size > 0 and (expected_size - 64) <= sz <= (expected_size + 128):
                    # V4-V2 常见开销为 +31 字节，按距离排序优先尝试最可能命中的文件
                    score = min(abs(sz - expected_size), abs(sz - (expected_size + 31)))
                    priority_cands.append((score, p))
                elif len(fallback_cands) < _FALLBACK_MAX_PROBE:
                    fallback_cands.append(p)
        except OSError:
            continue

    priority_cands.sort(key=lambda x: x[0])
    checked: set[Path] = set()

    def _try_file(fp: Path) -> tuple[bytes, str] | None:
        if fp in checked:
            return None
        checked.add(fp)
        got = _decrypt_fav_file(fp, account)
        if got is None:
            return None
        if hashlib.md5(got[0]).hexdigest() == md5_low:
            with _FAV_IMG_CACHE_LOCK:
                _FAV_IMG_PATH_CACHE[cache_key] = fp
            return got
        return None

    for _score, fp in priority_cands:
        hit = _try_file(fp)
        if hit is not None:
            return hit

    # 若预筛未命中（例如老收藏 XML 未记录 fullsize），做受控数量的兜底扫描
    if expected_size <= 0 or len(fallback_cands) <= 40:
        for fp in fallback_cands:
            hit = _try_file(fp)
            if hit is not None:
                return hit

    return None


def get_favorite_image(
    account: str,
    md5: str = "",
    *,
    size: int = 0,
    thumb_md5: str = "",
    thumb_size: int = 0,
    dataid: str = "",
) -> tuple[bytes | None, str | None]:
    """定位并解密指定收藏图片（原图优先，找不到自动降级缩略图与聊天媒体库）。"""
    acc_dir = validate.account_dir(account, must_exist=True)
    if acc_dir is None:
        return None, None

    attempts: list[tuple[str, int]] = []
    if _MD5_RE.match((md5 or "").strip()):
        attempts.append((md5.strip().lower(), max(0, int(size or 0))))
    if _MD5_RE.match((thumb_md5 or "").strip()):
        t_low = thumb_md5.strip().lower()
        if not attempts or attempts[0][0] != t_low:
            attempts.append((t_low, max(0, int(thumb_size or 0))))

    for target_md5, exp_sz in attempts:
        # 1. 优先查微信收藏专属目录 business/favorite/{data,mid,thumb}
        got = _search_fav_dirs_by_md5(account, target_md5, expected_size=exp_sz, dataid=dataid)
        if got is not None:
            return got
        # 2. 回退查聊天原图 / hardlink / Bubble / Thumb 目录
        try:
            data_b, mime = _media.get_image(acc_dir, account, "", target_md5, "", 0, 0)
            if data_b and mime:
                return data_b, mime
        except Exception:
            pass

    return None, None


def _load_contact_names(acc: Path) -> dict[str, str]:
    cdb = acc / "contact" / "contact.db"
    if not cdb.is_file():
        return {}
    names: dict[str, str] = {}
    try:
        with contextlib.closing(sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)) as conn:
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

    try:
        with contextlib.closing(sqlite3.connect(f"file:{fdb}?mode=ro", uri=True)) as conn:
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
            "images": parsed["images"],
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
            imgs_html = ""
            if it.get("images"):
                img_tags = []
                for im in it["images"][:9]:
                    ib, imime = get_favorite_image(
                        account,
                        im.get("md5") or "",
                        size=int(im.get("size") or 0),
                        thumb_md5=im.get("thumb_md5") or "",
                        thumb_size=int(im.get("thumb_size") or 0),
                        dataid=im.get("dataid") or "",
                    )
                    if ib and imime and len(ib) <= 5 * 1024 * 1024:
                        b64 = base64.b64encode(ib).decode("ascii")
                        img_tags.append(f'<img class="fav-img" src="data:{imime};base64,{b64}" alt="">')
                if img_tags:
                    imgs_html = f'<div class="fav-imgs">{"".join(img_tags)}</div>'
            cards.append(
                f'<article class="card"><div class="meta"><b>{_html.escape(it["kind_label"])}</b>'
                f' · {_html.escape(it["time_text"])}'
                f'{(" · 来源：" + _html.escape(it["from_display"])) if it["from_display"] else ""}'
                f'{tags_html}</div><h3>{_html.escape(it["title"])}</h3>{desc_html}{imgs_html}{link_html}</article>'
            )
        doc = (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
            '<title>微信收藏导出</title><style>'
            'body{max-width:820px;margin:0 auto;padding:24px 16px;background:#f6f6f4;font:14px/1.7 -apple-system,sans-serif;color:#1c1d1f}'
            '.card{background:#fff;border:1px solid #e5e5e3;border-radius:12px;padding:16px 18px;margin-bottom:14px}'
            '.meta{font-size:12px;color:#777;margin-bottom:6px}.tag{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:99px;background:#e8f8ef;color:#078f47}'
            'h3{margin:0 0 8px;font-size:15.5px}.desc{white-space:pre-wrap;font:inherit;margin:6px 0;color:#333}'
            '.fav-imgs{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}.fav-img{max-width:360px;max-height:320px;border-radius:8px;border:1px solid #e5e5e3}'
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
