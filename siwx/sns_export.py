"""朋友圈导出。

**独立于 `exporter.py`** —— 聊天导出链路有「零插件模式下行为字节级一致」的红线，
朋友圈的数据形状（动态 + 互动 + CDN 媒体）与聊天消息差异很大，因此单独成模块，
只复用 `_safe_name` 与原子写模式，不触碰聊天导出路径。

支持格式：``json`` / ``markdown`` / ``txt`` / ``html`` / ``docx`` / ``pdf``

媒体（可选）：按需从 CDN 下载并 ISAAC64 解密，落盘为
``media/<postId>_<index>.<ext>``。
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
import re
import time
from pathlib import Path

from . import logger as _logger
from . import sns
from . import sns_cdn
from . import wx_faces
from .exporter import _safe_name

# 媒体下载失败要有地方查（logs/siwx.log，“运行日志”页会 tail 它）
_file_log = logging.getLogger("siwx")

FORMATS = ("json", "markdown", "txt", "html", "docx", "pdf")

_EXT = {
    "json": "json",
    "markdown": "md",
    "txt": "txt",
    "html": "html",
    "docx": "docx",
    "pdf": "pdf",
}

# 媒体并发上限。微信 CDN 对高并发不友好，实测 5 路稳定；
# 调太高可能被限流（表现为大量超时/失败），调太低则导出很慢。
DEFAULT_CONCURRENCY = 5
MAX_CONCURRENCY = 16


def clamp_concurrency(v) -> int:
    """把并发数夹到 [1, MAX_CONCURRENCY]；非法值回退默认。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return DEFAULT_CONCURRENCY
    return max(1, min(n, MAX_CONCURRENCY))


def _ts(sec: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(sec))
    except (OSError, ValueError):
        return str(sec)


def _iter_feeds(db_path, usernames=None, start=None, end=None, desc=True,
                keyword=None):
    """按条件迭代动态（全部走 tid 索引，不解析 XML 排序）。"""
    users = set(usernames) if usernames else None
    kw = (keyword or "").strip().lower()
    for feed in sns.iter_timeline(db_path, desc=desc):
        ts = feed.get("ts") or 0
        if start and ts < start:
            continue
        if end and ts > end:
            continue
        if users and feed.get("user_name") not in users:
            continue
        # 与 Web 搜索口径一致：标题/歌手/视频号昵称等卡片文本也算命中
        if kw and kw not in sns.search_text(feed):
            continue
        yield feed


def _card_to_dict(card: dict | None) -> dict | None:
    """卡片对外形状 —— 统一复用 ``sns.public_card``（API 与导出同一份）。

    保留一个薄封装是为了让导出侧的调用点集中，将来若要给导出加字段只改这里。
    """
    return sns.public_card(card)


def _load_display_names(db_path: Path) -> dict:
    """从同账号解密目录的 contact/contact.db 按需加载 username → 备注/昵称 映射。"""
    import sqlite3
    contact_db = Path(db_path).parent.parent / "contact" / "contact.db"
    if not contact_db.is_file():
        return {}
    names = {}
    try:
        conn = sqlite3.connect(f"file:{contact_db}?mode=ro", uri=True)
        try:
            for un, remark, nick, alias in conn.execute(
                "SELECT username, remark, nick_name, alias FROM contact"
            ):
                un = (un or "").strip()
                if not un:
                    continue
                for v in (remark, nick, alias):
                    v = (v or "").strip()
                    if v and v != un and "\ufffd" not in v:
                        names[un] = v
                        break
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return names


def _feed_to_dict(feed: dict, media_map: dict | None = None) -> dict:
    raw_author = feed.get("user_name") or feed.get("username") or ""
    display_author = feed.get("_author_display") or raw_author
    d = {
        "tid": feed.get("tid"),
        "id": feed.get("id"),
        "time": feed.get("ts"),
        "timeText": _ts(feed.get("ts") or 0),
        "author": display_author,
        "authorUsername": raw_author,
        "text": feed.get("content_desc") or "",
        "kind": feed.get("content_kind"),
        "card": _card_to_dict(feed.get("card")),
        "private": bool(feed.get("private")),
        "location": feed.get("location"),
        "likes": [{"name": x.get("nickname") or x.get("username"),
                   "username": x.get("username"),
                   "time": x.get("create_time")} for x in feed.get("likes", [])],
        "comments": [{"name": x.get("nickname") or x.get("username"),
                      "username": x.get("username"),
                      "text": x.get("content") or "",
                      "time": x.get("create_time"),
                      "replyTo": x.get("ref_username") or "",
                      "deleted": bool(x.get("deleted")),
                      "emojis": [{"md5": e.get("md5"), "url": e.get("url"),
                                  "width": e.get("width"), "height": e.get("height")}
                                 for e in (x.get("emojis") or [])],
                      # 评论图与主图同构（sns._parse_media_el），有 token 时顺带
                      # 拼出可下载链接；表情没有 token，保持原始 url。
                      "images": [{"md5": i.get("md5"), "url": i.get("url"),
                                  "token": i.get("token"),
                                  "downloadUrl": (
                                      sns_cdn.build_media_url(i.get("url") or "",
                                                              i.get("token"))
                                      if i.get("token") else "")}
                                 for i in (x.get("images") or [])]}
                     for x in feed.get("comments", [])],
        "media": [],
    }
    for i, m in enumerate(feed.get("medias", [])):
        is_video = m.get("type") == 6
        url = m.get("url") or ""
        thumb = m.get("thumb_url") or ""
        item = {
            "index": i,
            "type": "video" if is_video else "image",
            "width": m.get("width"), "height": m.get("height"),
            "url": url, "thumb": thumb,
            # CDN 原图必须带 token（缺了会 400/裂图），downloadUrl 是可直接打开的
            # 版本；无 token 时至少补上 https 与图片原图路径。
            "downloadUrl": (sns_cdn.build_media_url(url, m.get("token"),
                                                    is_video=is_video)
                            if url else ""),
            # 缩略图保持原尺寸：is_video=True 只是跳过 /0 原图改写，仍会追加 token
            "thumbDownloadUrl": (sns_cdn.build_media_url(thumb, m.get("thumb_token"),
                                                         is_video=True)
                                 if thumb else ""),
            "md5": m.get("md5"),
            # token/key 是 CDN 凭据，仅留在本地导出里供事后补下载，勿外发
            "token": m.get("token"),
            "thumb_token": m.get("thumb_token"),
            "key": m.get("key"),
        }
        if media_map and (feed.get("tid"), i, "") in media_map:
            item["localFile"] = media_map[(feed.get("tid"), i, "")]
        elif media_map:
            # 审计 §4.7：media_map 无键时导出页静默显示死图（CDN URL 常已过期）
            _logger.detailed("sns",
                             f"媒体未落盘 tid={feed.get('tid')} idx={i} live=False")
        if m.get("live_photo"):
            lp = m["live_photo"]
            lurl = lp.get("url") or ""
            live = {"md5": lp.get("md5"), "url": lurl,
                    "downloadUrl": (sns_cdn.build_media_url(lurl, lp.get("token"),
                                                            is_video=True)
                                    if lurl else ""),
                    "token": lp.get("token"), "key": lp.get("key"),
                    "duration": lp.get("video_duration"),
                    "stillMs": lp.get("live_still_ms"),
                    "width": lp.get("width"), "height": lp.get("height")}
            if media_map and (feed.get("tid"), i, "_live") in media_map:
                live["localFile"] = media_map[(feed.get("tid"), i, "_live")]
            elif media_map:
                _logger.detailed("sns",
                                 f"媒体未落盘 tid={feed.get('tid')} idx={i} live=True")
            item["livePhoto"] = live
        d["media"].append(item)
    return d


def _render_src(item: dict) -> str:
    """媒体渲染取址优先级：本地文件 → 带 token 的下载链接 → 原始 URL。

    默认导出（不下载媒体）时没有 localFile，原始 URL 缺 token 会 400（图片全裂），
    因此 downloadUrl 必须排在 url 前面；已落盘时优先本地文件（离线可看）。
    """
    return (item.get("localFile") or item.get("downloadUrl")
            or item.get("url") or "")


# ── 卡片渲染（txt / markdown / html 共用）────────────────────────────

def _dur(sec) -> str:
    """秒 → ``m:ss``。"""
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    return f"{sec // 60}:{sec % 60:02d}"


def _card_lines(card: dict | None) -> list[str]:
    """卡片 → 纯文本行（空行会被过滤）。"""
    if not card:
        return []
    kind = card.get("kind")
    if kind == "music":
        m = card.get("music") or {}
        head = "🎵 " + (m.get("album") or card.get("title") or "音乐")
        who = m.get("singer") or card.get("description") or ""
        if who:
            head += f" — {who}"
        d = _dur((m.get("duration_ms") or 0) // 1000)
        if d:
            head += f"（{d}）"
        return [head, card.get("url") or ""]
    if kind == "finder":
        f = card.get("finder") or {}
        head = f"📹 视频号 @{f.get('nickname') or ''}"
        d = _dur(card.get("duration"))
        if d:
            head += f"（{d}）"
        return [head, card.get("description") or ""]
    if kind == "live":
        lv = card.get("live") or {}
        return [f"📺 直播 @{lv.get('nickname') or ''}", lv.get("desc") or ""]
    if kind == "note":
        nt = card.get("note") or {}
        return ["📝 笔记", nt.get("text") or card.get("title") or ""]
    # link
    src = card.get("source") or ""
    head = "🔗 " + (card.get("title") or "")
    if src:
        head += f"（{src}）"
    return [head, card.get("description") or "", card.get("url") or ""]


# 卡片链接 scheme 白名单：与 api_chat._safe_link_url / ui/common.js safeUrl 同一条
# 规则（http/https、相对 / 与 ./ ../、锚点 #）。card.url 源自朋友圈 XML 里联系人
# 可控的 content_url，javascript: / data: / vbscript: 等伪协议必须在这里拦下，
# 不得直通导出 HTML 的 href 或 Markdown 链接（存储型 XSS，P2-1）。
_LINK_URL_RE = re.compile(r"^(?:https?:|/|\./|\.\./|#)", re.I)


def _safe_link_url(url):
    """白名单外的链接返回 None（含空串），放行时原样返回 strip 后的地址。"""
    u = (url or "").strip()
    return u if u and _LINK_URL_RE.match(u) else None


def _html_card(card: dict | None) -> str:
    """卡片 → HTML 片段。url 不在 scheme 白名单内时降级为纯文本，绝不生成可点链接。"""
    if not card:
        return ""

    def _a(url, text):
        safe = _safe_link_url(url)
        text = str(text or "")
        if not safe:
            # 白名单外（javascript:/data:/vbscript: 等伪协议或空地址）降级为纯文本
            return f'<span class="card-title-text">{_html.escape(text)}</span>'
        return f'<a href="{_html.escape(safe, quote=True)}" target="_blank" rel="noreferrer">{_html.escape(text)}</a>'

    kind = card.get("kind")
    cover = str(card.get("cover") or "")
    cov = (f'<img class="card-cover" loading="lazy" src="{_html.escape(cover, quote=True)}" alt="">'
           if cover else "")

    if kind == "music":
        m = card.get("music") or {}
        d = _dur((m.get("duration_ms") or 0) // 1000)
        title = m.get("album") or card.get("title") or "音乐"
        return (f'<div class="card card--music">{cov}<div class="card-body">'
                f'<div class="card-tag">🎵 音乐</div>'
                f'<div class="card-title">{_a(card.get("url"), title)}</div>'
                f'<div class="card-sub">{_html.escape(m.get("singer") or card.get("description") or "")}'
                f'{" · " + d if d else ""}</div></div></div>')

    if kind == "finder":
        f = card.get("finder") or {}
        d = _dur(card.get("duration"))
        sub = " · ".join(x for x in [_html.escape(f.get("nickname") or ""), d] if x)
        return (f'<div class="card card--finder">{cov}<div class="card-body">'
                f'<div class="card-tag">📹 视频号</div>'
                f'<div class="card-title">{_html.escape(f.get("nickname") or "")}</div>'
                f'<div class="card-sub">{sub}</div>'
                f'<div class="card-desc">{_html.escape(card.get("description") or "")}</div>'
                f'</div></div>')

    if kind == "live":
        lv = card.get("live") or {}
        return (f'<div class="card card--live">{cov}<div class="card-body">'
                f'<div class="card-tag">📺 视频号直播</div>'
                f'<div class="card-title">{_html.escape(lv.get("nickname") or "")}</div>'
                f'<div class="card-desc">{_html.escape(lv.get("desc") or "")}</div>'
                f'</div></div>')

    if kind == "note":
        nt = card.get("note") or {}
        return ('<div class="card card--note"><div class="card-body">'
                '<div class="card-tag">📝 笔记</div>'
                f'<div class="card-desc">{_html.escape(nt.get("text") or card.get("title") or "")}</div>'
                '</div></div>')
    # link（封面已在媒体网格里出现过，这里不重复放图）
    # 标题兜底也用过滤后的地址：白名单外的原始 url 不得出现在输出里（哪怕是文本）
    url = _safe_link_url(card.get("url"))
    sub = card.get("source") or ""
    return ('<div class="card card--link"><div class="card-body">'
            '<div class="card-tag">🔗 链接</div>'
            f'<div class="card-title">{_a(url, card.get("title") or url)}</div>'
            f'<div class="card-sub">{_html.escape(sub)}</div>'
            f'<div class="card-desc">{_html.escape(card.get("description") or "")}</div>'
            '</div></div>')


# ── 媒体下载 ────────────────────────────────────────────────────────

def _media_stem(tid, ts: int, idx: int, suffix: str, dup_ts: bool) -> str:
    """按发布时间生成导出媒体文件主名：YYYY-MM-DD_HHMMSS_<序号>[_live]。

    同秒若存在多条动态（dup_ts=True），追加短 tid 后缀防止重名覆盖；
    无有效时间戳时回退到旧规则 <tid>_<序号>。
    """
    seq = int(idx) + 1
    if ts and ts > 0:
        try:
            tstr = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(ts))
            if dup_ts:
                short_tid = str(tid or "")[-4:]
                return f"{tstr}_{short_tid}_{seq}{suffix}"
            return f"{tstr}_{seq}{suffix}"
        except (OSError, ValueError, OverflowError):
            pass
    return f"{tid}_{seq}{suffix}"


def download_media(feeds, media_dir: Path, cache_dir=None,
                   want_images=True, want_videos=True, want_livephotos=True,
                   progress=None, concurrency: int = DEFAULT_CONCURRENCY,
                   archive_account: str | None = None) -> dict:
    """并发下载动态里的媒体，返回 ``{(tid, index, suffix): 相对路径}`` 与统计。

    媒体文件按发布时间命名：``YYYY-MM-DD_HHMMSS_<序号>.<ext>``（实况照片加
    ``_live`` 后缀），并同步将文件修改时间设为发布时间，便于按时间线浏览。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    media_dir.mkdir(parents=True, exist_ok=True)
    # 统计同秒是否有多条不同动态，决定是否附加短 tid 消歧
    ts_tids: dict[int, set] = {}
    for feed in feeds:
        fts = int(feed.get("ts") or 0)
        if fts > 0:
            ts_tids.setdefault(fts, set()).add(feed.get("tid"))

    tasks = []
    for feed in feeds:
        fts = int(feed.get("ts") or 0)
        dup_ts = fts > 0 and len(ts_tids.get(fts) or ()) > 1
        for i, m in enumerate(feed.get("medias", [])):
            if not m.get("url"):
                continue
            is_video = m.get("type") == 6
            if is_video and not want_videos:
                continue
            if not is_video and not want_images:
                continue
            tasks.append((feed.get("tid"), fts, dup_ts, i, m, ""))
            # 实况照片：主图之外再下一段短视频（key 在 <enc key>）
            lp = m.get("live_photo")
            if lp and lp.get("url") and want_livephotos:
                tasks.append((feed.get("tid"), fts, dup_ts, i, lp, "_live"))

    media_map: dict = {}
    stat = {"ok": 0, "fail": 0, "bytes": 0, "total": len(tasks),
            "live_ok": 0, "live_fail": 0, "reasons": {}, "fail_samples": []}
    if not tasks:
        return {"map": media_map, **stat}

    def _one(task):
        tid, fts, dup_ts, idx, m, suffix = task
        url = m.get("url") or ""
        # 优先复用永久归档媒体库已保存的原图/视频，防微信 CDN 过期导致导出裂图
        if archive_account and url:
            try:
                from . import sns_archive
                arch_hit = sns_archive.read_archived_media(archive_account, url)
            except Exception:
                arch_hit = None
            if arch_hit is not None:
                raw_data, aext, _amime = arch_hit
                data = sns_cdn.strip_wechat_tail(raw_data)
                stem = _media_stem(tid, fts, idx, suffix, dup_ts)
                name = f"{stem}.{aext or 'jpg'}"
                dst = media_dir / name
                try:
                    dst.write_bytes(data)
                    if fts and fts > 0:
                        try:
                            os.utime(dst, (fts, fts))
                        except OSError:
                            pass
                    return tid, idx, suffix, f"media/{name}", len(data), None, None
                except OSError:
                    pass
        # tid/idx 归属随下载链路传给 _log_media_ok（成功 detailed 带定位维度）
        r = sns_cdn.fetch_media(url, key=m.get("key"),
                                token=m.get("token"), cache_dir=cache_dir,
                                tid=tid, idx=idx)
        if not r["ok"]:
            return tid, idx, suffix, None, 0, r.get("error"), r.get("reason")
        data = sns_cdn.strip_wechat_tail(r["data"])
        stem = _media_stem(tid, fts, idx, suffix, dup_ts)
        name = f"{stem}.{r['ext']}"
        dst = media_dir / name
        try:
            dst.write_bytes(data)
            if fts and fts > 0:
                try:
                    os.utime(dst, (fts, fts))
                except OSError:
                    pass
        except OSError as e:
            return tid, idx, suffix, None, 0, f"write: {e}", "write-error"
        return tid, idx, suffix, f"media/{name}", len(data), None, None

    done = 0
    workers = clamp_concurrency(concurrency)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_one, t) for t in tasks]
        for fu in as_completed(futs):
            tid, idx, suffix, rel, nbytes, err, reason = fu.result()
            done += 1
            if rel:
                media_map[(tid, idx, suffix)] = rel
                stat["ok"] += 1
                stat["bytes"] += nbytes
                if suffix == "_live":
                    stat["live_ok"] += 1
            else:
                stat["fail"] += 1
                if suffix == "_live":
                    stat["live_fail"] += 1
                # 失败原因要有地方看：明细进 stat，前 30 条进日志（避免刷爆）
                key = reason or "unknown"
                stat["reasons"][key] = stat["reasons"].get(key, 0) + 1
                if len(stat["fail_samples"]) < 30:
                    stat["fail_samples"].append(
                        {"tid": tid, "index": idx, "live": suffix == "_live",
                         "reason": key, "error": err})
                    _file_log.warning("[sns-media] 导出下载失败 tid=%s idx=%s live=%s "
                                      "reason=%s err=%s", tid, idx, suffix == "_live", key, err)
                else:
                    # 审计 §4.7：超出 30 条上限的失败明细走 detailed（防刷爆）
                    _logger.detailed("sns",
                                     f"[sns-media] 导出下载失败 tid={tid} idx={idx} "
                                     f"live={suffix == '_live'} reason={key} err={err}")
            if progress:
                try:
                    progress(done, stat["total"], f"媒体 {done}/{stat['total']}")
                except Exception:
                    pass
    if stat["fail"]:
        _file_log.warning("[sns-media] 导出媒体失败 %d/%d，原因分布 %s",
                          stat["fail"], stat["total"], stat["reasons"])
    return {"map": media_map, **stat}


# ── 各格式写出 ──────────────────────────────────────────────────────

def _write_json(path: Path, feeds, media_map, meta: dict) -> int:
    """增量写 JSON，避免把所有动态一次性堆在内存里。"""
    with path.open("w", encoding="utf-8") as f:
        f.write("{\n  \"meta\": ")
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write(",\n  \"posts\": [\n")
        n = 0
        for feed in feeds:
            if n:
                f.write(",\n")
            json.dump(_feed_to_dict(feed, media_map), f, ensure_ascii=False)
            n += 1
        f.write("\n  ]\n}\n")
    return n


def _write_txt(path: Path, feeds, media_map, meta=None) -> int:
    n = 0
    with path.open("w", encoding="utf-8") as f:
        for feed in feeds:
            d = _feed_to_dict(feed, media_map)
            f.write(f"[{d['timeText']}] {d['author']}\n")
            if d["text"]:
                f.write(d["text"] + "\n")
            for line in _card_lines(d.get("card")):
                if line:
                    f.write("  " + line + "\n")
            for m in d["media"]:
                f.write(f"  <{m['type']}> {_render_src(m)}\n")
                if m.get("livePhoto"):
                    f.write(f"  <livephoto> {_render_src(m['livePhoto'])}\n")
            if d["location"]:
                loc = d["location"]
                f.write("  📍 " + " ".join(
                    x for x in [loc.get("name") or "", loc.get("address") or ""] if x) + "\n")
            if d["likes"]:
                f.write("  赞：" + "、".join(x["name"] or "" for x in d["likes"]) + "\n")
            for c in d["comments"]:
                f.write(f"  {c['name']}：{c['text']}\n")
                for e in (c.get("emojis") or []):
                    f.write(f"    <表情> {e.get('url') or ''}\n")
                for im in (c.get("images") or []):
                    f.write(f"    <评论图> {im.get('downloadUrl') or im.get('url') or ''}\n")
            f.write("\n")
            n += 1
    return n


def _write_markdown(path: Path, feeds, media_map, meta=None) -> int:
    n = 0
    with path.open("w", encoding="utf-8") as f:
        f.write("# 朋友圈导出\n\n")
        for feed in feeds:
            d = _feed_to_dict(feed, media_map)
            f.write(f"## {d['timeText']} · {d['author']}\n\n")
            if d["text"]:
                f.write(d["text"] + "\n\n")
            card = d.get("card") or {}
            lines = [ln for ln in _card_lines(card) if ln]
            if lines:
                # 卡片用引用块呈现；有链接时写成 Markdown 链接（可点）。
                # url 须先过 scheme 白名单（联系人可控）：不合规（javascript: 等）
                # 时去掉链接只留标题文本，原始 url 行也从正文里剔除。
                kind = card.get("kind")
                raw_url = card.get("url") or ""
                url = _safe_link_url(raw_url)
                head, rest = lines[0], lines[1:]
                if raw_url:
                    rest = [x for x in rest if x != raw_url]
                if kind == "link" and url:
                    head = f"🔗 [{card.get('title') or url}]({url})"
                elif url:
                    head += f"（[打开]({url})）" if kind == "music" else ""
                f.write(f"> {head}\n")
                for ln in rest:
                    f.write(f"> {ln}\n")
                if kind in ("finder", "live") and card.get("cover"):
                    f.write(f"> ![封面]({card['cover']})\n")
                f.write("\n")
            for m in d["media"]:
                src = _render_src(m)
                f.write(f"![{m['type']}]({src})\n\n" if m["type"] == "image"
                        else f"[视频]({src})\n\n")
                lp = m.get("livePhoto")
                if lp:
                    f.write(f"[实况照片]({_render_src(lp)})\n\n")
            if d["location"]:
                loc = d["location"]
                f.write(f"📍 {loc.get('name') or ''} {loc.get('address') or ''}\n\n")
            if d["likes"]:
                f.write("**赞**：" + "、".join(x["name"] or "" for x in d["likes"]) + "\n\n")
            for c in d["comments"]:
                who = c["name"] or ""
                emo = "".join(f"![{e['md5'][:8]}]({e.get('url') or ''})" for e in (c.get("emojis") or []))
                imgs = "".join(f"![评论图]({im.get('downloadUrl') or im.get('url') or ''})"
                               for im in (c.get("images") or []))
                f.write(f"- **{who}**：{c['text']}{emo}{imgs}\n")
            if d["comments"]:
                f.write("\n")
            f.write("---\n\n")
            n += 1
    return n


_FACE_TOKEN_RE = re.compile(r"\[[^\[\]\n]{1,20}\]")


def _face_html(text) -> str:
    """HTML 导出：把已知 ``[表情名]`` 换成官方小黄脸（base64 内联，保持自包含）。

    先整体 ``html.escape`` 再替换 token，所以文本里的 ``<``/``&`` 不会变成标签；
    只注入本文本实际用到的表情（146 个全量塞进去会让文件膨胀 ~1MB）。
    未知名标签与 markdown/json/txt 导出一样，保留 ``[表情名]`` 原文。
    """
    s = _html.escape(str(text or ""))
    if not s:
        return ""
    uris = wx_faces.datauris(wx_faces.find_used(s))
    if not uris:
        return s

    def _sub(m):
        tok = m.group(0)
        uri = uris.get(tok)
        if not uri:
            return tok
        alt = _html.escape(tok)
        return (f'<img class="wx-face" alt="{alt}" title="{alt}" '
                f'src="{uri}">')

    return _FACE_TOKEN_RE.sub(_sub, s)


_HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>朋友圈导出</title>
<style>
body{max-width:760px;margin:0 auto;padding:24px 16px;background:#f5f5f5;
 font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#111}
.post{background:#fff;border:1px solid #e5e5e5;border-radius:10px;
 padding:16px;margin:0 0 14px}
.head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px}
.who{font-weight:700}.time{color:#888;font-size:12px}
.text{white-space:pre-wrap;word-break:break-word}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:10px}
.grid img,.grid video{width:100%;aspect-ratio:1;object-fit:cover;border-radius:6px;background:#eee}
.act{margin-top:10px;color:#888;font-size:12px}
.loc{margin-top:6px;color:#576b95;font-size:12px}
.card{display:flex;gap:10px;margin-top:10px;padding:10px;border:1px solid #e5e5e5;
 border-radius:8px;background:#fafafa}
.card-cover{width:96px;height:96px;object-fit:cover;border-radius:6px;background:#eee;flex:none}
.card-body{min-width:0}
.card-tag{color:#888;font-size:12px}
.card-title{font-weight:600;margin-top:2px;word-break:break-word}
.card-title a{color:#576b95;text-decoration:none}
.card-sub{color:#888;font-size:12px;margin-top:2px}
.card-desc{color:#444;font-size:13px;margin-top:4px;white-space:pre-wrap;word-break:break-word}
.cm-img{max-width:120px;max-height:120px;border-radius:4px;vertical-align:middle;margin-left:4px}
.cm{margin-top:8px;border-top:1px dashed #e5e5e5;padding-top:8px;font-size:13px}
.cm b{color:#576b95}
.cm .e{width:20px;height:20px;vertical-align:-4px;margin-left:2px}
.wx-face{width:20px;height:20px;vertical-align:-4px;margin:0 1px}
</style></head><body>
"""


def _write_html(path: Path, feeds, media_map, meta=None) -> int:
    n = 0
    with path.open("w", encoding="utf-8") as f:
        f.write(_HTML_HEAD)
        for feed in feeds:
            d = _feed_to_dict(feed, media_map)
            f.write('<article class="post">')
            f.write(f'<div class="head"><span class="who">{_html.escape(str(d["author"] or ""))}</span>'
                    f'<span class="time">{_html.escape(d["timeText"])}</span></div>')
            if d["text"]:
                f.write(f'<div class="text">{_face_html(d["text"])}</div>')
            f.write(_html_card(d.get("card")))
            if d["media"]:
                f.write('<div class="grid">')
                for m in d["media"]:
                    src = _html.escape(_render_src(m))
                    if not src:
                        continue
                    # 没有本地文件时链接指向 CDN（token 会过期），用 title 标注
                    remote = "" if m.get("localFile") else ' title="远程 CDN 链接，可能过期"'
                    if m["type"] == "video":
                        f.write(f'<video controls preload="metadata"{remote} '
                                f'src="{src}"></video>')
                    else:
                        f.write(f'<img loading="lazy"{remote} src="{src}" alt="">')
                    lp = m.get("livePhoto")
                    if lp:
                        lsrc = _html.escape(_render_src(lp))
                        if lsrc:
                            ltitle = ("实况照片" if lp.get("localFile")
                                      else "实况照片（远程 CDN 链接，可能过期）")
                            f.write(f'<video controls preload="metadata" '
                                    f'title="{ltitle}" src="{lsrc}"></video>')
                f.write("</div>")
            f.write(f'<div class="act">赞 {len(d["likes"])} · 评论 {len(d["comments"])}</div>')
            if d["location"]:
                loc = d["location"]
                f.write('<div class="loc">📍 {}{}</div>'.format(
                    _html.escape(str(loc.get("name") or "")),
                    (" " + _html.escape(str(loc.get("address") or ""))) if loc.get("address") else ""))
            if d["comments"]:
                f.write('<div class="cm">')
                for c in d["comments"]:
                    emo = "".join(
                        f'<img class="e" loading="lazy" src="{_html.escape(str(e.get("url") or ""))}" alt="">'
                        for e in (c.get("emojis") or []) if e.get("url"))
                    cimg = "".join(
                        f'<img class="cm-img" loading="lazy" src="{_html.escape(str(im.get("downloadUrl") or im.get("url") or ""))}" alt="评论图">'
                        for im in (c.get("images") or []) if (im.get("downloadUrl") or im.get("url")))
                    f.write(f'<div><b>{_html.escape(str(c["name"] or ""))}</b>：'
                            f'{_face_html(c["text"])}{emo}{cimg}</div>')
                f.write("</div>")
            f.write("</article>\n")
            n += 1
        f.write("</body></html>\n")
    return n


def _sns_summary_meta(feeds, media_map: dict, meta: dict | None, *, title: str) -> tuple[str, list[str]]:
    """整理 Word / PDF 顶部文档标题与导出摘要行。"""
    meta = meta or {}
    count = len(feeds)
    rng = meta.get("range") or {}
    start_ts = rng.get("start")
    end_ts = rng.get("end")
    span = ""
    if start_ts and end_ts:
        s1 = _ts(int(start_ts))[:10]
        s2 = _ts(int(end_ts))[:10]
        span = f"{s1} 至 {s2}" if s1 != s2 else s1
    exported_at = meta.get("exportedAt") or _ts(int(time.time()))
    lines = [f"共 {count} 条朋友圈动态" + (f"  ·  时间跨度：{span}" if span else "")]
    lines.append(f"导出时间：{exported_at}  ·  由「微信记忆 · Stories in WX」本地离线生成")
    if not media_map:
        lines.append("提示：未勾选「同时下载媒体」时仅保留文字、卡片与互动记录；勾选后可内嵌高清原图")
    return title, lines


def _write_docx(path: Path, feeds, media_map, meta=None) -> int:
    """导出为标准 Word (.docx) 文档，勾选下载媒体时自动将本地高清图片排版嵌入。"""
    from . import doc_export

    doc_title = path.stem.replace("_", " ") or "微信朋友圈导出"
    title, meta_lines = _sns_summary_meta(feeds, media_map, meta, title=doc_title)
    doc = doc_export.DocxBuilder(title=title)
    doc.add_header_banner(title, meta_lines)

    out_dir = path.parent
    n = 0
    for feed in feeds:
        d = _feed_to_dict(feed, media_map)
        badge = "仅自己可见" if d.get("private") else ""
        doc.add_item_header(
            str(d.get("author") or ""),
            str(d.get("timeText") or ""),
            badge=badge,
            border_top=(n > 0),
        )
        if d.get("text"):
            doc.add_paragraph(d["text"], color="1D2420", size_pt=10.5, space_after=80)

        card = d.get("card")
        if card:
            raw_url = card.get("url") or ""
            safe_url = _safe_link_url(raw_url)
            clines = [ln for ln in _card_lines(card) if ln]
            if raw_url and not safe_url:
                clines = [ln for ln in clines if ln != raw_url]
            if clines:
                doc.add_quote_card(clines, border_color="07C160", fill_color="F5F8F6")

        if d.get("media"):
            local_imgs: list[Path] = []
            remote_img_count = 0
            video_notes: list[str] = []
            for m in d["media"]:
                if m.get("type") == "video":
                    loc = m.get("localFile")
                    video_notes.append(f"[视频] {loc}" if loc else "[视频] 未下载本地文件")
                else:
                    loc = m.get("localFile")
                    if loc:
                        p = (out_dir / loc).resolve()
                        if p.is_file():
                            local_imgs.append(p)
                        else:
                            remote_img_count += 1
                    else:
                        remote_img_count += 1
                lp = m.get("livePhoto")
                if lp:
                    lloc = lp.get("localFile")
                    video_notes.append(f"[实况动态视频] {lloc}" if lloc else "[实况动态视频]")

            if local_imgs:
                doc.add_images(local_imgs)
            if remote_img_count:
                doc.add_paragraph(
                    f"[含 {remote_img_count} 张图片 · 勾选「同时下载媒体」导出可直接内嵌高清图]",
                    color="7D8B82", size_pt=9, space_after=60,
                )
            for vn in video_notes:
                doc.add_paragraph(vn, color="6A7A70", size_pt=9, space_after=50)

        if d.get("location"):
            loc = d["location"]
            loc_str = " ".join(x for x in [loc.get("name") or "", loc.get("address") or ""] if x)
            if loc_str:
                doc.add_paragraph(f"位置：{loc_str}", color="576B95", size_pt=9, space_after=60)

        interact: list[tuple[str, str]] = []
        if d.get("likes"):
            likers = "、".join(str(x.get("name") or "") for x in d["likes"] if x.get("name"))
            if likers:
                interact.append((f"赞（{len(d['likes'])}）：", likers))
        for c in d.get("comments") or []:
            who = str(c.get("name") or "")
            reply_to = str(c.get("replyTo") or "")
            prefix = f"{who} 回复 {reply_to}：" if reply_to else f"{who}："
            parts = [str(c.get("text") or "")]
            if c.get("emojis"):
                parts.append(f"[表情×{len(c['emojis'])}]")
            if c.get("images"):
                parts.append(f"[评论图×{len(c['images'])}]")
            body = " ".join(x for x in parts if x).strip()
            interact.append((prefix, body))
        if interact:
            doc.add_rich_lines_box(interact)

        n += 1

    doc.save(path)
    return n


_PDF_HEAD_TPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<title>{title}</title>
<style>
@page{{size:A4;margin:14mm 13mm 15mm 13mm}}
*{{box-sizing:border-box}}
html,body{{margin:0;padding:0;background:#fff;color:#18201b;
 font:13px/1.68 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
 -webkit-print-color-adjust:exact;print-color-adjust:exact}}
.doc-banner{{padding:14px 16px;margin-bottom:16px;border-left:4px solid #07c160;
 background:#f3f8f5;border-radius:0 8px 8px 0}}
.doc-banner h1{{margin:0 0 6px;font-size:20px;line-height:1.3;color:#111a14}}
.doc-banner .meta{{color:#4b5e52;font-size:11.5px;line-height:1.6}}
.post{{border:1px solid #e3e8e4;border-radius:10px;padding:13px 15px;margin:0 0 12px;
 background:#fff;break-inside:avoid;page-break-inside:avoid}}
.post--long{{break-inside:auto;page-break-inside:auto}}
.head{{display:flex;justify-content:space-between;align-items:baseline;gap:12px;
 padding-bottom:6px;margin-bottom:8px;border-bottom:1px solid #eef2ef}}
.who{{font-weight:700;font-size:14px;color:#16201a}}
.badge{{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:999px;
 background:#e8f8ef;color:#06964b;font-size:10.5px;font-weight:600}}
.time{{color:#7e8b83;font-size:11.5px;white-space:nowrap}}
.text{{white-space:pre-wrap;word-break:break-word;font-size:13px;color:#1f2722}}
.grid{{display:grid;gap:6px;margin-top:9px}}
.grid--1{{grid-template-columns:1fr;max-width:420px}}
.grid--2{{grid-template-columns:repeat(2,1fr);max-width:460px}}
.grid--3{{grid-template-columns:repeat(3,1fr)}}
.grid img{{width:100%;display:block;border-radius:6px;background:#f3f5f4;object-fit:cover}}
.grid--1 img{{max-height:340px;object-fit:contain;background:#f7f9f8}}
.grid--2 img,.grid--3 img{{aspect-ratio:1;max-height:210px}}
.media-pill{{display:inline-block;margin:8px 6px 0 0;padding:4px 9px;border-radius:6px;
 background:#f4f6f5;border:1px solid #e4e9e6;color:#5a6b60;font-size:11.5px}}
.card{{display:flex;gap:10px;margin-top:9px;padding:9px 11px;border-left:3px solid #07c160;
 border-radius:0 8px 8px 0;background:#f6f9f7}}
.card-cover{{width:64px;height:64px;object-fit:cover;border-radius:6px;background:#eee;flex:none}}
.card-body{{min-width:0;flex:1}}
.card-tag{{color:#5a7062;font-size:11px;font-weight:600}}
.card-title{{font-weight:600;font-size:12.5px;margin-top:2px;word-break:break-word;color:#1e2b23}}
.card-title a{{color:#496187;text-decoration:none}}
.card-sub{{color:#76847c;font-size:11px;margin-top:2px}}
.card-desc{{color:#3f4b44;font-size:12px;margin-top:4px;white-space:pre-wrap;word-break:break-word}}
.loc{{margin-top:7px;color:#576b95;font-size:11.5px}}
.interact{{margin-top:9px;padding:8px 10px;border-radius:6px;background:#f7f8fa;
 border-left:3px solid #d5dfe9;font-size:12px;line-height:1.6}}
.likes{{color:#4b6285;padding-bottom:4px;margin-bottom:4px;border-bottom:1px dashed #e1e6ec}}
.likes:last-child{{padding-bottom:0;margin-bottom:0;border-bottom:none}}
.cm-item{{margin-top:2px;word-break:break-word}}
.cm-item b{{color:#4b6285}}
.wx-face{{width:16px;height:16px;vertical-align:-3px;margin:0 1px}}
</style></head><body>
"""


def _build_sns_pdf_html(path: Path, feeds, media_map: dict, meta=None) -> tuple[str, int]:
    """构造面向 A4 打印优化的朋友圈 PDF HTML 文档。"""
    doc_title = path.stem.replace("_", " ") or "微信朋友圈导出"
    title, meta_lines = _sns_summary_meta(feeds, media_map, meta, title=doc_title)
    out_dir = path.parent

    parts = [
        _PDF_HEAD_TPL.format(title=_html.escape(title)),
        '<header class="doc-banner">',
        f'<h1>{_html.escape(title)}</h1>',
        "".join(f'<div class="meta">{_html.escape(ln)}</div>' for ln in meta_lines),
        "</header>",
    ]

    n = 0
    for feed in feeds:
        d = _feed_to_dict(feed, media_map)
        local_imgs: list[str] = []
        remote_img_count = 0
        media_pills: list[str] = []
        for m in d.get("media") or []:
            if m.get("type") == "video":
                loc = m.get("localFile")
                media_pills.append(f"视频：{loc}" if loc else "视频（未下载本地文件）")
            else:
                loc = m.get("localFile")
                if loc and (out_dir / loc).is_file():
                    local_imgs.append(loc)
                else:
                    remote_img_count += 1
            lp = m.get("livePhoto")
            if lp:
                lloc = lp.get("localFile")
                media_pills.append(f"实况动态：{lloc}" if lloc else "实况动态视频")

        # 超过 4 张图或正文超长时允许自然跨页，防止整页留白
        is_long = len(local_imgs) > 4 or len(d.get("text") or "") > 450 or len(d.get("comments") or []) > 8
        cls = "post post--long" if is_long else "post"
        badge = '<span class="badge">仅自己可见</span>' if d.get("private") else ""
        parts.append(f'<article class="{cls}">')
        parts.append(
            f'<div class="head"><span class="who">{_html.escape(str(d["author"] or ""))}{badge}</span>'
            f'<span class="time">{_html.escape(d["timeText"])}</span></div>'
        )
        if d.get("text"):
            parts.append(f'<div class="text">{_face_html(d["text"])}</div>')

        card = d.get("card")
        if card:
            # PDF 离线打印不依赖易过期外链封面，避免等待外网超时
            card_for_pdf = {**card, "cover": ""} if not media_map else card
            parts.append(_html_card(card_for_pdf))

        if local_imgs:
            gcls = "grid--1" if len(local_imgs) == 1 else ("grid--2" if len(local_imgs) in (2, 4) else "grid--3")
            parts.append(f'<div class="grid {gcls}">')
            for rel in local_imgs:
                parts.append(f'<img src="{_html.escape(rel, quote=True)}" alt="">')
            parts.append("</div>")

        if remote_img_count:
            media_pills.insert(0, f"含 {remote_img_count} 张图片（勾选「同时下载媒体」可内嵌高清原图）")
        if media_pills:
            parts.append("<div>" + "".join(
                f'<span class="media-pill">{_html.escape(p)}</span>' for p in media_pills
            ) + "</div>")

        if d.get("location"):
            loc = d["location"]
            loc_str = " ".join(x for x in [loc.get("name") or "", loc.get("address") or ""] if x)
            if loc_str:
                parts.append(f'<div class="loc">位置：{_html.escape(loc_str)}</div>')

        if d.get("likes") or d.get("comments"):
            parts.append('<div class="interact">')
            if d.get("likes"):
                likers = "、".join(str(x.get("name") or "") for x in d["likes"] if x.get("name"))
                parts.append(
                    f'<div class="likes"><b>赞（{len(d["likes"])}）：</b>{_html.escape(likers)}</div>'
                )
            for c in d.get("comments") or []:
                who = _html.escape(str(c.get("name") or ""))
                reply_to = _html.escape(str(c.get("replyTo") or ""))
                head = f"<b>{who}</b> 回复 <b>{reply_to}</b>：" if reply_to else f"<b>{who}</b>："
                extra = ""
                if c.get("emojis"):
                    extra += f" [表情×{len(c['emojis'])}]"
                if c.get("images"):
                    extra += f" [评论图×{len(c['images'])}]"
                parts.append(f'<div class="cm-item">{head}{_face_html(c.get("text") or "")}{_html.escape(extra)}</div>')
            parts.append("</div>")

        parts.append("</article>\n")
        n += 1

    parts.append("</body></html>\n")
    return "".join(parts), n


def _write_pdf(path: Path, feeds, media_map, meta=None) -> int:
    """导出为 A4 排版 PDF (.pdf) 文档，勾选下载媒体时自动渲染本地高清图片。"""
    from . import doc_export

    html_doc, n = _build_sns_pdf_html(path, feeds, media_map, meta)
    doc_export.render_html_to_pdf(html_doc, path, base_dir=path.parent)
    return n


_WRITERS = {
    "json": _write_json,
    "markdown": _write_markdown,
    "txt": _write_txt,
    "html": _write_html,
    "docx": _write_docx,
    "pdf": _write_pdf,
}


# ── 主入口 ──────────────────────────────────────────────────────────

def run_sns_export(db_path: Path, account: str, fmt: str = "json",
                   export_root: Path | None = None,
                   usernames=None, start=None, end=None,
                   want_media: bool = False, want_images: bool = True,
                   want_videos: bool = True,                    want_livephotos: bool = True,
                   cache_dir=None,
                   progress=None, limit: int | None = None,
                   keyword: str | None = None,
                   concurrency: int = DEFAULT_CONCURRENCY) -> dict:
    """导出朋友圈动态。

    :param fmt: ``json`` / ``markdown`` / ``txt`` / ``html`` / ``docx`` / ``pdf``
    :return: 结果 dict（含 file / count / media 统计）
    """
    if fmt not in _WRITERS:
        return {"ok": False, "error": f"不支持的格式: {fmt}"}

    t0 = time.time()
    users_clean = [str(u).strip() for u in (usernames or []) if str(u).strip()]
    feeds = list(_iter_feeds(db_path, users_clean or None, start, end, keyword=keyword))
    # 融合永久归档库里已从微信原库消失（三天过期/删除）的动态，保证导出完整不漏
    try:
        from . import sns_archive
        arch_rows = sns_archive.query_archived_rows(account, desc=True)
        if arch_rows:
            seen_tids = {int(fd.get("tid") or 0) for fd in feeds}
            users_set = set(users_clean) if users_clean else None
            kw = (keyword or "").strip().lower()
            extra_feeds = []
            for atid, awho, ablob, _amiss, _afseen in arch_rows:
                if atid in seen_tids:
                    continue
                if users_set and awho not in users_set:
                    continue
                ts_sec = sns.sns_id_to_seconds(atid)
                if start and ts_sec < start:
                    continue
                if end and ts_sec > end:
                    continue
                afd = sns.parse_timeline(ablob)
                if afd is None:
                    continue
                afd.update(tid=atid, ts_ms=sns.sns_id_to_ms(atid), ts=ts_sec, user_name=awho)
                if kw and kw not in sns.search_text(afd):
                    continue
                extra_feeds.append(afd)
            if extra_feeds:
                feeds.extend(extra_feeds)
                feeds.sort(key=lambda x: int(x.get("tid") or 0), reverse=True)
    except Exception:
        pass
    if limit:
        feeds = feeds[:limit]
    if not feeds:
        # "筛选后没有动态"不是失败：旧实现返回 ok=False，server 把它当 RuntimeError
        # 抛出（job.ok=False），前端显示成红色的"导出失败"，用户以为程序坏了。
        # 现在作为空结果成功返回，由 UI 明确呈现空态。
        return {"ok": True, "empty": True, "count": 0, "file": None,
                "error": None, "message": "没有符合条件的动态"}

    # 加载联系人备注/昵称：既用于导出正文展示，也用于指定联系人导出时的文件命名
    display_names = _load_display_names(db_path)
    if display_names:
        for fd in feeds:
            raw_u = (fd.get("user_name") or fd.get("username") or "").strip()
            if raw_u and raw_u in display_names:
                fd["_author_display"] = display_names[raw_u]

    stamp = time.strftime("%Y%m%d_%H%M%S")
    if len(users_clean) == 1:
        who = display_names.get(users_clean[0]) or users_clean[0]
        base_label = f"{who}_朋友圈"
    elif len(users_clean) > 1:
        first_who = display_names.get(users_clean[0]) or users_clean[0]
        base_label = f"{first_who}等{len(users_clean)}人_朋友圈"
    else:
        base_label = f"{account}_朋友圈"
    folder = _safe_name(f"{base_label}_{stamp}")
    if export_root is None:
        from . import paths as _paths
        export_root = _paths.exports_root()
    root = Path(export_root)
    out_dir = root / folder
    out_dir.mkdir(parents=True, exist_ok=True)

    media_stat = {"ok": 0, "fail": 0, "bytes": 0, "total": 0,
                  "live_ok": 0, "live_fail": 0}
    media_map = {}
    if want_media:
        got = download_media(feeds, out_dir / "media", cache_dir=cache_dir,
                             want_images=want_images, want_videos=want_videos,
                             want_livephotos=want_livephotos,
                             progress=progress,
                             concurrency=clamp_concurrency(concurrency),
                             archive_account=account)
        media_map = got.pop("map")
        media_stat = got

    meta = {
        "account": account, "exportedAt": _ts(int(time.time())),
        "count": len(feeds), "format": fmt,
        "usernames": users_clean or None,
        "range": {"start": feeds[-1].get("ts"), "end": feeds[0].get("ts")},
        "media": media_stat,
    }
    ext = _EXT[fmt]
    path = out_dir / f"{_safe_name(base_label)}.{ext}"
    n = _WRITERS[fmt](path, feeds, media_map, meta)

    return {
        "ok": True, "file": str(path), "export_dir": str(out_dir),
        "count": n, "media": media_stat,
        "duration_ms": int((time.time() - t0) * 1000),
    }
