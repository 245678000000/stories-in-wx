"""朋友圈永久留档监控引擎（纯本地只读，防「仅三天/半年可见」过期与对方删除）。

工作原理：
1. 独立于微信覆盖解密产物 `output/<account>/sns/sns.db`，在 `data_dir()/sns_archive/`
   维护只增不删的 SQLite 永久归档库与本地永久媒体库；
2. 跟随 `live_sync` 每次检测到 `sns.db` 更新，自动将监控名单中好友的新动态、最新点赞与评论
   增量写入归档库；若某条已归档动态后续从微信原库中消失（过期/删除/屏蔽），仅将其标记为
   `missing_from_live=1`，绝不删除；
3. 自动在后台趁微信 CDN 链接尚未过期，把归档动态的图片、视频和实况照片下载解密落盘到永久媒体目录；
4. 严格零注入、零 Hook、零模拟点击，绝不触碰微信进程或私自发请求抓相册，100% 零封号风险。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from siwx import logger as _slog, paths as _paths, sns, sns_cdn, validate

_LOCK = threading.Lock()
_MEDIA_WORKERS_ACTIVE: dict[str, bool] = {}
_MEDIA_PROGRESS: dict[str, dict[str, Any]] = {}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "mode": "selected",        # "selected" | "all"
    "targets": [],             # 监控好友 username 列表
    "auto_media": True,        # 自动抢存原图/视频/实况到本地永久目录
    "want_images": True,
    "want_videos": True,
    "want_livephotos": True,
    "notify_new": False,       # 监控对象发新动态时弹出桌面通知
}


def _archive_root() -> Path:
    d = _paths.data_dir() / "sns_archive"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cfg_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    return _archive_root() / f"{account}_config.json"


def archive_db_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    return _archive_root() / f"{account}_archive.sqlite"


def archive_media_dir(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    d = _archive_root() / f"{account}_media"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sns_db_path(account: str) -> Path | None:
    acc_dir = validate.account_dir(account)
    if acc_dir is None:
        return None
    p = acc_dir / "sns" / "sns.db"
    return p if p.is_file() else None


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
        CREATE TABLE IF NOT EXISTS archived_posts (
            tid INTEGER PRIMARY KEY,
            user_name TEXT NOT NULL,
            ts INTEGER NOT NULL,
            content BLOB NOT NULL,
            first_seen_at INTEGER NOT NULL,
            last_seen_at INTEGER NOT NULL,
            missing_from_live INTEGER NOT NULL DEFAULT 0,
            media_total INTEGER NOT NULL DEFAULT 0,
            media_saved INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_arch_user_tid ON archived_posts(user_name, tid DESC);
        CREATE INDEX IF NOT EXISTS idx_arch_missing ON archived_posts(missing_from_live, tid DESC);
        CREATE INDEX IF NOT EXISTS idx_arch_media_pending ON archived_posts(media_saved, media_total);
    """)


def _normalize_config(raw: dict | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = bool(raw.get("enabled", False))
    mode = str(raw.get("mode") or "selected").strip().lower()
    cfg["mode"] = "all" if mode == "all" else "selected"
    targets_raw = raw.get("targets")
    seen: set[str] = set()
    clean_targets: list[str] = []
    if isinstance(targets_raw, (list, tuple, set)):
        for item in targets_raw:
            u = str(item or "").strip()
            if u and u not in seen:
                seen.add(u)
                clean_targets.append(u)
    cfg["targets"] = clean_targets[:500]
    cfg["auto_media"] = bool(raw.get("auto_media", True))
    cfg["want_images"] = bool(raw.get("want_images", True))
    cfg["want_videos"] = bool(raw.get("want_videos", True))
    cfg["want_livephotos"] = bool(raw.get("want_livephotos", True))
    cfg["notify_new"] = bool(raw.get("notify_new", False))
    return cfg


def load_config(account: str) -> dict[str, Any]:
    """读取指定账号的朋友圈永久留档配置。"""
    p = _cfg_path(account)
    if not p.is_file():
        return dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return _normalize_config(raw)
    except Exception as e:
        _slog.warn("sns-archive", f"读取归档配置失败 account={account}: {e}")
        return dict(DEFAULT_CONFIG)


def save_config(account: str, raw: dict[str, Any]) -> dict[str, Any]:
    """原子落盘朋友圈永久留档配置。"""
    cfg = _normalize_config(raw)
    p = _cfg_path(account)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return cfg


def toggle_target(account: str, username: str, *, auto_enable: bool = True) -> tuple[dict[str, Any], bool]:
    """快捷加入或移出单个重点监控好友，返回 (新配置, 是否处于监控中)。"""
    u = str(username or "").strip()
    if not u:
        raise ValueError("缺少好友 username")
    cfg = load_config(account)
    targets = list(cfg.get("targets") or [])
    if u in targets:
        targets = [x for x in targets if x != u]
        added = False
    else:
        targets.append(u)
        added = True
        if auto_enable:
            cfg["enabled"] = True
            if cfg.get("mode") != "all":
                cfg["mode"] = "selected"
    cfg["targets"] = targets
    saved = save_config(account, cfg)
    return saved, added


def _count_media_items(content_blob: bytes, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """解析单条动态需要永久保存的媒体项列表。"""
    feed = sns.parse_timeline(content_blob)
    if not feed:
        return []
    want_img = bool(cfg.get("want_images", True))
    want_vid = bool(cfg.get("want_videos", True))
    want_lp = bool(cfg.get("want_livephotos", True))
    items: list[dict[str, Any]] = []
    for idx, m in enumerate(feed.get("medias") or []):
        url = (m.get("url") or "").strip()
        if not url or not sns_cdn.is_wechat_cdn(url):
            continue
        is_video = m.get("type") == 6
        if is_video and want_vid:
            items.append({
                "idx": idx, "is_video": True, "live": False,
                "url": url, "key": m.get("key"), "token": m.get("token"),
                "thumb": m.get("thumb_url"), "thumb_token": m.get("thumb_token"),
            })
        elif (not is_video) and want_img:
            items.append({
                "idx": idx, "is_video": False, "live": False,
                "url": url, "key": m.get("key"), "token": m.get("token"),
                "thumb": m.get("thumb_url"), "thumb_token": m.get("thumb_token"),
            })
        lp = m.get("live_photo")
        if lp and want_lp:
            lurl = (lp.get("url") or "").strip()
            if lurl and sns_cdn.is_wechat_cdn(lurl):
                items.append({
                    "idx": idx, "is_video": True, "live": True,
                    "url": lurl, "key": lp.get("key"), "token": lp.get("token"),
                    "thumb": None, "thumb_token": None,
                })
    return items


def _find_cached_media_file(cache_dir: Path, url: str) -> Path | None:
    """检查指定媒体缓存目录中是否已经落盘该 URL（与 sns_cdn 视频前缀命名完全一致）。"""
    if not cache_dir or not cache_dir.is_dir() or not url:
        return None
    is_vid = sns_cdn.is_video_url(url)
    stems = []
    if is_vid:
        stems.append(f"{sns_cdn.VIDEO_CACHE_TAG}_{sns_cdn.cache_key(url)}")
    stems.append(sns_cdn.cache_key(url))
    for stem in stems:
        for p in cache_dir.glob(f"{stem}.*"):
            if p.suffix == ".part":
                continue
            try:
                if p.is_file() and p.stat().st_size > 32:
                    return p
            except OSError:
                continue
    return None


def find_archived_media_file(account: str, url: str) -> Path | None:
    """在账号永久归档媒体库中查找已落盘的原图/视频，命中可直接离线返回。"""
    if not account or not url or not validate.valid_account(account):
        return None
    d = _archive_root() / f"{account}_media"
    return _find_cached_media_file(d, url)


def read_archived_media(account: str, url: str) -> tuple[bytes, str, str] | None:
    """直接读取归档库已保存的图片/媒体，返回 (bytes, ext, mime)，未命中返回 None。"""
    if not account or not url or not validate.valid_account(account):
        return None
    d = _archive_root() / f"{account}_media"
    if not d.is_dir():
        return None
    ctag = sns_cdn.VIDEO_CACHE_TAG if sns_cdn.is_video_url(url) else None
    hit = sns_cdn.read_cached(d, url, tag=ctag)
    if hit is None and ctag:
        hit = sns_cdn.read_cached(d, url)
    return hit


def _seed_from_live_cache(url: str, live_cache: Path | None, arch_cache: Path) -> bool:
    """若主页面浏览时已在 output/<acc>/sns_media 缓存过该文件，直接复制到永久库免再下一次。"""
    if _find_cached_media_file(arch_cache, url) is not None:
        return True
    if live_cache is None or not live_cache.is_dir():
        return False
    hit = _find_cached_media_file(live_cache, url)
    if hit is None:
        return False
    dst = arch_cache / hit.name
    try:
        shutil.copy2(hit, dst)
        return True
    except OSError:
        return False


def _save_post_media_sync(account: str, cfg: dict[str, Any], *, max_posts: int = 80) -> dict[str, int]:
    """拉取归档库中尚未完成本地媒体落盘的动态媒体（后台线程调用）。"""
    db_file = archive_db_path(account)
    if not db_file.is_file():
        return {"posts": 0, "ok": 0, "fail": 0}
    arch_cache = archive_media_dir(account)
    acc_dir = validate.account_dir(account)
    live_cache = (acc_dir / "sns_media") if acc_dir else None

    with _LOCK:
        with contextlib.closing(_open_rw_db(db_file)) as conn:
            _init_db(conn)
            pending = conn.execute(
                "SELECT tid, content, media_total, media_saved FROM archived_posts "
                "WHERE media_total > media_saved ORDER BY tid DESC LIMIT ?",
                (max_posts,),
            ).fetchall()

    if not pending:
        return {"posts": 0, "ok": 0, "fail": 0}

    ok_total = 0
    fail_total = 0
    _MEDIA_PROGRESS[account] = {
        "running": True, "done_posts": 0, "total_posts": len(pending),
        "saved": 0, "failed": 0, "updated_at": int(time.time()),
    }

    def _download_one(item: dict[str, Any]) -> bool:
        url = item["url"]
        if _seed_from_live_cache(url, live_cache, arch_cache):
            return True
        r = sns_cdn.fetch_media(
            url,
            key=item.get("key"),
            token=item.get("token"),
            cache_dir=arch_cache,
            thumb_url=item.get("thumb"),
            thumb_token=item.get("thumb_token"),
        )
        return bool(r.get("ok"))

    try:
        for p_idx, (tid, blob, _mtot, _msav) in enumerate(pending, 1):
            items = _count_media_items(blob, cfg)
            if not items:
                with _LOCK:
                    with contextlib.closing(_open_rw_db(db_file)) as conn:
                        conn.execute(
                            "UPDATE archived_posts SET media_total=0, media_saved=0 WHERE tid=?",
                            (tid,),
                        )
                        conn.commit()
                continue

            saved_here = 0
            failed_here = 0
            with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
                futs = [pool.submit(_download_one, it) for it in items]
                for fu in as_completed(futs):
                    try:
                        if fu.result():
                            saved_here += 1
                            ok_total += 1
                        else:
                            failed_here += 1
                            fail_total += 1
                    except Exception:
                        failed_here += 1
                        fail_total += 1

            with _LOCK:
                with contextlib.closing(_open_rw_db(db_file)) as conn:
                    conn.execute(
                        "UPDATE archived_posts SET media_total=?, media_saved=? WHERE tid=?",
                        (len(items), saved_here, tid),
                    )
                    conn.commit()

            _MEDIA_PROGRESS[account] = {
                "running": True, "done_posts": p_idx, "total_posts": len(pending),
                "saved": ok_total, "failed": fail_total, "updated_at": int(time.time()),
            }
    finally:
        _MEDIA_PROGRESS[account] = {
            "running": False, "done_posts": len(pending), "total_posts": len(pending),
            "saved": ok_total, "failed": fail_total, "updated_at": int(time.time()),
        }
    return {"posts": len(pending), "ok": ok_total, "fail": fail_total}


def start_media_backfill_async(account: str, cfg: dict[str, Any] | None = None) -> bool:
    """启动单槽后台守护线程拉取归档媒体，避免重复并发或阻塞同步主循环。"""
    if not validate.valid_account(account):
        return False
    cfg = cfg or load_config(account)
    if not cfg.get("auto_media", True):
        return False
    with _LOCK:
        if _MEDIA_WORKERS_ACTIVE.get(account):
            return False
        _MEDIA_WORKERS_ACTIVE[account] = True

    def _run():
        try:
            res = _save_post_media_sync(account, cfg)
            if res["ok"] or res["fail"]:
                _slog.info(
                    "sns-archive",
                    f"朋友圈归档媒体抢存完成 account={account}: "
                    f"处理 {res['posts']} 条动态，成功 {res['ok']}，失败 {res['fail']}",
                )
        except Exception as e:
            _slog.warn("sns-archive", f"朋友圈归档媒体抢存异常 account={account}: {e}")
        finally:
            with _LOCK:
                _MEDIA_WORKERS_ACTIVE[account] = False

    threading.Thread(target=_run, name=f"sns-arch-media-{account}", daemon=True).start()
    return True


def _notify_new_posts(account: str, new_posts: list[tuple[int, str, int, bytes]]) -> None:
    """当监控好友发了新朋友圈时弹出跨平台系统桌面通知（可选）。"""
    if not new_posts:
        return
    now = int(time.time())
    # 只对最近 24 小时内的新动态发通知，防止首次把 3 年前老动态加入归档时轰炸弹窗
    recent = [p for p in new_posts if p[2] and (now - p[2]) <= 86400]
    if not recent:
        return
    names: dict[str, str] = {}
    acc_dir = validate.account_dir(account)
    if acc_dir is not None:
        try:
            from siwx.api_chat import _contact_names
            names = _contact_names(acc_dir)
        except Exception:
            pass
    try:
        from siwx import live_alerts
    except Exception:
        return
    first_tid, first_user, _ts, first_blob = recent[0]
    who = names.get(first_user) or first_user
    feed = sns.parse_timeline(first_blob) or {}
    snippet = (feed.get("content_desc") or "").strip().replace("\n", " ")[:48]
    if not snippet:
        snippet = "发布了新动态（含图片/卡片）"
    title = f"特别关注发朋友圈了 · {who}"
    body = snippet if len(recent) == 1 else f"{snippet}（共捕获 {len(recent)} 条新动态，已自动永久留档）"
    try:
        live_alerts.send_system_notification(
            title=title,
            subtitle="朋友圈永久留档",
            body=body,
            sound=True,
        )
    except Exception:
        pass


def sync_account(
    account: str,
    *,
    notify: bool = False,
    spawn_media: bool = True,
    force_even_disabled: bool = False,
) -> dict[str, Any]:
    """将当前 `sns.db` 中符合监控名单的朋友圈动态增量合并到永久归档库。

    - 只增不删：新动态插入，已有动态在内容变丰富时更新互动；
    - 缺失标记：原归档中属于监控范围、但当前 `sns.db` 中已消失的动态标记 `missing_from_live=1`；
    - 若开启 `auto_media` 且 `spawn_media=True`，异步拉取未落盘的原图/视频/实况照片。
    """
    if not validate.valid_account(account):
        return {"ok": False, "error": "无效账号"}
    cfg = load_config(account)
    if not cfg.get("enabled") and not force_even_disabled:
        return {"ok": True, "skipped": True, "reason": "disabled"}
    if cfg.get("mode") == "selected" and not cfg.get("targets"):
        return {"ok": True, "skipped": True, "reason": "no-targets"}

    live_db = _sns_db_path(account)
    if live_db is None:
        return {"ok": False, "error": "该账号暂无朋友圈数据库"}

    targets = list(cfg.get("targets") or [])
    mode = cfg.get("mode", "selected")
    now = int(time.time())

    # 1. 只读扫描当前 sns.db 命中监控名单的动态
    live_rows: list[tuple[int, str, int, bytes]] = []
    try:
        with contextlib.closing(_open_ro_db(live_db)) as lcon:
            lcon.text_factory = bytes
            if mode == "all":
                sql = "SELECT tid, user_name, content FROM SnsTimeLine ORDER BY tid DESC"
                cur = lcon.execute(sql)
            else:
                marks = ",".join("?" * len(targets))
                sql = f"SELECT tid, user_name, content FROM SnsTimeLine WHERE user_name IN ({marks}) ORDER BY tid DESC"
                cur = lcon.execute(sql, targets)
            for tid, who_b, content_b in cur:
                if not content_b:
                    continue
                who = who_b.decode("utf-8", "replace") if isinstance(who_b, bytes) else str(who_b or "")
                blob = content_b if isinstance(content_b, bytes) else str(content_b).encode("utf-8", "replace")
                ts_sec = sns.sns_id_to_seconds(tid)
                live_rows.append((int(tid), who, int(ts_sec or 0), blob))
    except sqlite3.Error as e:
        _slog.warn("sns-archive", f"读取 sns.db 失败 account={account}: {e}")
        return {"ok": False, "error": f"读取朋友圈数据库失败: {e}"}

    db_file = archive_db_path(account)
    arch_cache = archive_media_dir(account)
    acc_dir = validate.account_dir(account)
    live_cache = (acc_dir / "sns_media") if acc_dir else None

    added_count = 0
    updated_count = 0
    marked_missing = 0
    new_posts: list[tuple[int, str, int, bytes]] = []
    live_tids = {r[0] for r in live_rows}

    with _LOCK:
        with contextlib.closing(_open_rw_db(db_file)) as aconn:
            _init_db(aconn)
            existing: dict[int, tuple[int, int, int, int]] = {}
            for tid, clen, miss, msav in aconn.execute(
                "SELECT tid, length(content), missing_from_live, media_saved FROM archived_posts"
            ):
                existing[int(tid)] = (int(clen or 0), int(miss or 0), int(msav or 0), 0)

            for tid, who, ts_sec, blob in live_rows:
                prev = existing.get(tid)
                if prev is None:
                    media_items = _count_media_items(blob, cfg) if cfg.get("auto_media", True) else []
                    # 若主界面浏览时已缓存在本地，立刻同步计数，减少后台重复下载
                    already_saved = 0
                    for it in media_items:
                        if _seed_from_live_cache(it["url"], live_cache, arch_cache):
                            already_saved += 1
                    aconn.execute(
                        "INSERT INTO archived_posts "
                        "(tid, user_name, ts, content, first_seen_at, last_seen_at, "
                        " missing_from_live, media_total, media_saved) "
                        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                        (tid, who, ts_sec, blob, now, now, len(media_items), already_saved),
                    )
                    added_count += 1
                    new_posts.append((tid, who, ts_sec, blob))
                else:
                    prev_len, prev_miss, _prev_saved, _ = prev
                    # 内容变长或变化（如新增点赞/评论）则刷新为更新版本；同时恢复在线状态
                    if len(blob) != prev_len or prev_miss != 0:
                        aconn.execute(
                            "UPDATE archived_posts SET content=?, last_seen_at=?, missing_from_live=0 "
                            "WHERE tid=?",
                            (blob, now, tid),
                        )
                        updated_count += 1
                    else:
                        aconn.execute(
                            "UPDATE archived_posts SET last_seen_at=? WHERE tid=?",
                            (now, tid),
                        )

            # 标记「原本在监控范围内、现已从微信原库消失（三天过期/对方删除）」的归档条目
            if mode == "all":
                cand_rows = aconn.execute(
                    "SELECT tid FROM archived_posts WHERE missing_from_live = 0"
                ).fetchall()
            else:
                marks = ",".join("?" * len(targets))
                cand_rows = aconn.execute(
                    f"SELECT tid FROM archived_posts WHERE missing_from_live = 0 AND user_name IN ({marks})",
                    targets,
                ).fetchall()
            to_mark = [(int(r[0]),) for r in cand_rows if int(r[0]) not in live_tids]
            if to_mark:
                aconn.executemany(
                    "UPDATE archived_posts SET missing_from_live = 1 WHERE tid = ?",
                    to_mark,
                )
                marked_missing = len(to_mark)
            aconn.commit()

    if added_count or marked_missing:
        _slog.info(
            "sns-archive",
            f"朋友圈永久留档同步完成 account={account}: "
            f"新增 {added_count} 条，更新互动 {updated_count} 条，检出原库消失仍保留 {marked_missing} 条",
        )

    if notify and cfg.get("notify_new") and new_posts:
        _notify_new_posts(account, new_posts)

    media_started = False
    if spawn_media and cfg.get("auto_media", True):
        media_started = start_media_backfill_async(account, cfg)

    return {
        "ok": True,
        "added": added_count,
        "updated": updated_count,
        "marked_missing": marked_missing,
        "scanned_live": len(live_rows),
        "media_started": media_started,
    }


def on_sync_updated(account: str, ok_rels: list[str], *, is_initial: bool = False) -> None:
    """挂接在 live_sync.py 上的增量回调：仅当 sns.db 更新或首次启动时执行。"""
    if not validate.valid_account(account):
        return
    has_sns = any(
        (str(r or "").replace("\\", "/").lower().startswith("sns/")
         or str(r or "").lower().endswith("sns.db"))
        for r in (ok_rels or [])
    )
    if not has_sns:
        return
    cfg = load_config(account)
    if not cfg.get("enabled"):
        return
    try:
        sync_account(account, notify=(not is_initial), spawn_media=True)
    except Exception as e:
        _slog.warn("sns-archive", f"实时留档回调异常 account={account}: {e}")


def get_status(account: str) -> dict[str, Any]:
    """返回该账号的朋友圈永久留档配置、统计数据与分好友留档数。"""
    cfg = load_config(account)
    db_file = archive_db_path(account)
    total_posts = 0
    missing_posts = 0
    media_total = 0
    media_saved = 0
    by_user: dict[str, dict[str, int]] = {}
    last_archive_at = 0

    if db_file.is_file():
        try:
            with contextlib.closing(_open_ro_db(db_file)) as conn:
                row = conn.execute(
                    "SELECT COUNT(*), "
                    "COALESCE(SUM(CASE WHEN missing_from_live=1 THEN 1 ELSE 0 END), 0), "
                    "COALESCE(SUM(media_total), 0), "
                    "COALESCE(SUM(media_saved), 0), "
                    "COALESCE(MAX(last_seen_at), 0) "
                    "FROM archived_posts"
                ).fetchone()
                if row:
                    total_posts = int(row[0] or 0)
                    missing_posts = int(row[1] or 0)
                    media_total = int(row[2] or 0)
                    media_saved = int(row[3] or 0)
                    last_archive_at = int(row[4] or 0)
                for u, cnt, miss in conn.execute(
                    "SELECT user_name, COUNT(*), "
                    "COALESCE(SUM(CASE WHEN missing_from_live=1 THEN 1 ELSE 0 END), 0) "
                    "FROM archived_posts GROUP BY user_name"
                ):
                    by_user[str(u or "")] = {"count": int(cnt or 0), "missing": int(miss or 0)}
        except sqlite3.Error as e:
            _slog.warn("sns-archive", f"查询归档统计失败 account={account}: {e}")

    media_bytes = 0
    media_files = 0
    mdir = _archive_root() / f"{account}_media"
    if mdir.is_dir():
        try:
            for fp in mdir.iterdir():
                if fp.is_file():
                    media_files += 1
                    media_bytes += fp.stat().st_size
        except OSError:
            pass

    prog = _MEDIA_PROGRESS.get(account) or {"running": False}
    return {
        "config": cfg,
        "stats": {
            "total_posts": total_posts,
            "missing_posts": missing_posts,
            "media_total": media_total,
            "media_saved": media_saved,
            "media_files": media_files,
            "media_bytes": media_bytes,
            "last_archive_at": last_archive_at,
            "by_user": by_user,
        },
        "media_worker": prog,
    }


def query_archived_rows(
    account: str,
    *,
    user: str | None = None,
    before_tid: int | None = None,
    lo_tid: int | None = None,
    hi_tid: int | None = None,
    limit: int | None = None,
    desc: bool = True,
) -> list[tuple[int, str, bytes, int, int]]:
    """从独立永久归档库查询原始动态记录，返回 [(tid, user_name, content_blob, missing_from_live, first_seen_at), ...]。"""
    if not validate.valid_account(account):
        return []
    db_file = archive_db_path(account)
    if not db_file.is_file():
        return []
    where: list[str] = []
    args: list[Any] = []
    if user:
        where.append("user_name = ?")
        args.append(user)
    if before_tid is not None:
        where.append("tid < ?")
        args.append(int(before_tid))
    if lo_tid is not None:
        where.append("tid >= ?")
        args.append(int(lo_tid))
    if hi_tid is not None:
        where.append("tid <= ?")
        args.append(int(hi_tid))
    sql = (
        "SELECT tid, user_name, content, missing_from_live, first_seen_at FROM archived_posts"
        + (" WHERE " + " AND ".join(where) if where else "")
        + (" ORDER BY tid DESC" if desc else " ORDER BY tid ASC")
    )
    if limit is not None:
        sql += " LIMIT ?"
        args.append(int(limit))
    try:
        with contextlib.closing(_open_ro_db(db_file)) as conn:
            conn.text_factory = bytes
            out: list[tuple[int, str, bytes, int, int]] = []
            for tid, who_b, blob, miss, fseen in conn.execute(sql, args):
                who = who_b.decode("utf-8", "replace") if isinstance(who_b, bytes) else str(who_b or "")
                raw_b = blob if isinstance(blob, bytes) else str(blob or "").encode("utf-8", "replace")
                out.append((int(tid), who, raw_b, int(miss or 0), int(fseen or 0)))
            return out
    except sqlite3.Error as e:
        _slog.warn("sns-archive", f"读取永久归档记录失败 account={account}: {e}")
        return []


def get_archived_meta_map(account: str, tids: list[int]) -> dict[int, tuple[int, int]]:
    """批量查询给定 tid 是否已归档，返回 {tid: (missing_from_live, first_seen_at)}。"""
    if not tids or not validate.valid_account(account):
        return {}
    db_file = archive_db_path(account)
    if not db_file.is_file():
        return {}
    out: dict[int, tuple[int, int]] = {}
    try:
        with contextlib.closing(_open_ro_db(db_file)) as conn:
            for i in range(0, len(tids), 400):
                chunk = [int(x) for x in tids[i:i + 400]]
                marks = ",".join("?" * len(chunk))
                for tid, miss, fseen in conn.execute(
                    f"SELECT tid, missing_from_live, first_seen_at FROM archived_posts WHERE tid IN ({marks})",
                    chunk,
                ):
                    out[int(tid)] = (int(miss or 0), int(fseen or 0))
    except sqlite3.Error:
        return {}
    return out


def get_archived_detail(account: str, tid: int) -> tuple[int, str, bytes, int, int] | None:
    """按 tid 从归档库获取单条动态（当微信原库已过期/删除时作为回退源）。"""
    if not validate.valid_account(account):
        return None
    db_file = archive_db_path(account)
    if not db_file.is_file():
        return None
    try:
        with contextlib.closing(_open_ro_db(db_file)) as conn:
            conn.text_factory = bytes
            row = conn.execute(
                "SELECT tid, user_name, content, missing_from_live, first_seen_at "
                "FROM archived_posts WHERE tid = ?",
                (int(tid),),
            ).fetchone()
            if not row:
                return None
            who = row[1].decode("utf-8", "replace") if isinstance(row[1], bytes) else str(row[1] or "")
            blob = row[2] if isinstance(row[2], bytes) else str(row[2] or "").encode("utf-8", "replace")
            return (int(row[0]), who, blob, int(row[3] or 0), int(row[4] or 0))
    except sqlite3.Error:
        return None


def iter_archived_authors(account: str) -> list[dict[str, Any]]:
    """按发布者聚合永久归档库中的条数（用于合并到好友下拉列表，防止过期归零的好友消失）。"""
    if not validate.valid_account(account):
        return []
    db_file = archive_db_path(account)
    if not db_file.is_file():
        return []
    try:
        with contextlib.closing(_open_ro_db(db_file)) as conn:
            rows = conn.execute(
                "SELECT user_name, COUNT(*) AS n, MIN(ts), MAX(ts), "
                "COALESCE(SUM(CASE WHEN missing_from_live=1 THEN 1 ELSE 0 END), 0) "
                "FROM archived_posts GROUP BY user_name"
            ).fetchall()
            return [
                {
                    "username": str(u or ""),
                    "count": int(n or 0),
                    "first_ts": int(lo or 0),
                    "last_ts": int(hi or 0),
                    "missing_count": int(miss or 0),
                }
                for u, n, lo, hi, miss in rows if u
            ]
    except sqlite3.Error:
        return []
