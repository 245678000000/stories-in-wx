"""后台近实时无感同步模块（轻量变动监听 + 定向秒解）。

设计原则：
1. 极低开销：守护线程平时仅对微信 db_storage 下的 .db / .db-wal 执行 os.stat，
   不打开文件内容、不扫描进程内存、绝不触发 LLDB 附加。
2. 定向秒解：仅当检测到某些 .db 或其 -wal 的 (size, mtime_ns) 发生变化时，
   经短防抖合并连续写入后，只为发生变动的 1~2 个库构造 DbEntry 并调用
   extract.decrypt_dir(..., entries=changed, use_cache=True) 增量解密。
3. 零干扰：完全独立于全局单槽 _job，不抢占导出/备份/手动同步任务槽，不污染任务日志；
   当重量任务正在运行时自动退让一拍。
4. 领域版本：维护总版本号 rev 以及 chat_rev / sns_rev / contact_rev 三个独立单调序号，
   前端按各自关心的领域序号决定是否静默刷新，既不漏更也不做无效请求。
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from siwx import extract, keystore, logger as _slog, paths as _paths
from siwx.discover import find_wechat_data_dirs, find_wechat_pids
from siwx.sqlcipher import DbEntry, PAGE_SZ, SALT_SZ, _read_page1

# 默认配置：微信在线时 2.5s 探测一次，变动后防抖 1.5s 合并连续写入
DEFAULT_POLL_SECONDS = 2.5
IDLE_POLL_SECONDS = 10.0
ERROR_POLL_SECONDS = 15.0
DEFAULT_DEBOUNCE_SECONDS = 1.5
# 极速监听模式（开启红包/关键词实时提醒时自动启用，关闭后自动恢复省电节拍）
FAST_POLL_SECONDS = 0.5
FAST_DEBOUNCE_SECONDS = 0.3
_POKE_MIN_INTERVAL = 0.8  # 防止前端短时间连续 focus 触发重复探测
# 单库失败冷却退避（秒）：避免 Windows NTFS 独占锁等导致每 2s 无限重解死循环
FAIL_COOLDOWN_BASE_SECONDS = 15.0
FAIL_COOLDOWN_MAX_SECONDS = 30.0

_state_lock = threading.Lock()
_sync_lock = threading.Lock()
_wake_event = threading.Event()
_started = False
_poke_immediate = False

# 单库失败冷却表：{(wxid, rel): (consecutive_fails, next_retry_mono)}
_fail_cooldowns: dict[tuple[str, str], tuple[int, float]] = {}

# 后置重回调异步队列（防撤回、实时提醒、朋友圈归档、支付预算预警等不占 _sync_lock）
_post_queue: "queue.Queue[tuple[str, list[str], bool, bool]]" = queue.Queue(maxsize=64)
_post_worker_lock = threading.Lock()
_post_worker_started = False

# 运行时状态（全部通过 get_status() 返回副本）
_state = {
    "enabled": True,
    "rev": 0,
    "chat_rev": 0,
    "sns_rev": 0,
    "contact_rev": 0,
    "syncing": False,
    "last_sync_at": 0,
    "last_check_at": 0,
    "last_changed_dbs": [],
    "updated_accounts": [],
    "last_error": "",
    "permission_denied": False,
    "wechat_running": False,
    "poll_seconds": DEFAULT_POLL_SECONDS,
    "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
    "fast_mode": False,
    "alert_rev": 0,
}

# 每个账号上一次已同步完成的文件快照：{wxid: {rel: (db_sz, db_mt, wal_sz, wal_mt)}}
_snapshots: dict[str, dict[str, tuple[int, int, int, int]]] = {}
_initial_synced: set[str] = set()
_last_poke_mono: float = 0.0

# 由 server 注入的协作钩子：判断重量任务是否运行中、以及数据更新后使状态缓存失效
_is_busy_cb: Callable[[], bool] | None = None
_on_updated_cb: Callable[[], None] | None = None


def _cfg_path() -> Path:
    return _paths.data_dir() / "live_sync.json"


def load_config() -> dict:
    """读取持久化配置（容错回退默认值）。"""
    cfg = {
        "enabled": True,
        "poll_seconds": DEFAULT_POLL_SECONDS,
        "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
    }
    p = _cfg_path()
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if "enabled" in raw:
                    cfg["enabled"] = bool(raw["enabled"])
                if isinstance(raw.get("poll_seconds"), (int, float)):
                    cfg["poll_seconds"] = max(1.0, min(60.0, float(raw["poll_seconds"])))
                if isinstance(raw.get("debounce_seconds"), (int, float)):
                    cfg["debounce_seconds"] = max(0.3, min(10.0, float(raw["debounce_seconds"])))
    except Exception as e:
        _slog.warn("live-sync", f"读取 live_sync.json 失败，使用默认配置: {e}")
    return cfg


def save_config(cfg: dict) -> None:
    """原子落盘实时同步配置。"""
    p = _cfg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    payload = {
        "enabled": bool(cfg.get("enabled", True)),
        "poll_seconds": float(cfg.get("poll_seconds", DEFAULT_POLL_SECONDS)),
        "debounce_seconds": float(cfg.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS)),
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _classify_rel(rel: str) -> set[str]:
    """根据数据库相对路径归类影响的业务领域（chat / sns / contact）。"""
    norm = str(rel or "").replace("\\", "/").lower()
    kinds: set[str] = set()
    if norm.startswith("sns/") or "/sns/" in norm or norm.endswith("sns.db"):
        kinds.add("sns")
    if norm.startswith("contact/") or "/contact/" in norm or norm.endswith("contact.db"):
        kinds.add("contact")
        kinds.add("chat")  # 联系人备注/头像变动也会影响聊天页展示
    if (
        norm.startswith("message/")
        or norm.startswith("session/")
        or "/message/" in norm
        or "/session/" in norm
        or "message" in norm
        or "session" in norm
    ):
        kinds.add("chat")
    return kinds


def _stat_one_db(path: Path) -> tuple[int, int, int, int] | None:
    """轻量读取单个 .db 及其对应 -wal 的 (size, mtime_ns) 四元组，不打开文件内容。"""
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size < PAGE_SZ:
        return None
    wal = path.with_name(path.name + "-wal")
    try:
        wst = wal.stat()
        wal_sz, wal_mt = int(wst.st_size), int(wst.st_mtime_ns)
    except OSError:
        wal_sz, wal_mt = 0, 0
    return (int(st.st_size), int(st.st_mtime_ns), wal_sz, wal_mt)


def scan_db_snapshot(db_dir: str) -> tuple[dict[str, tuple[int, int, int, int]], bool]:
    """极轻量扫描 db_dir 下全部 .db 及 -wal 的 stat 快照。

    返回 (snapshot_map, permission_denied)。
    仅执行 stat，零文件读取开销。
    """
    root = Path(db_dir)
    if not root.is_dir():
        return {}, False
    try:
        os.listdir(root)
    except PermissionError:
        return {}, True
    except OSError:
        return {}, False

    snap: dict[str, tuple[int, int, int, int]] = {}
    perm_denied = False

    def _on_walk_err(err: OSError) -> None:
        nonlocal perm_denied
        if isinstance(err, PermissionError):
            perm_denied = True

    for dirpath, _dirs, files in os.walk(root, onerror=_on_walk_err):
        for name in files:
            if not name.endswith(".db") or name.endswith("-wal") or name.endswith("-shm"):
                continue
            p = Path(dirpath) / name
            sig = _stat_one_db(p)
            if sig is None:
                continue
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            snap[rel] = sig

    if not snap and perm_denied:
        return {}, True
    return snap, perm_denied


def _build_entry(db_dir: str, rel: str) -> DbEntry | None:
    """仅针对发生变动的单个相对路径构造 DbEntry（读前 4KB 页头拿 salt）。"""
    p = Path(db_dir) / rel
    try:
        size = p.stat().st_size
    except OSError:
        return None
    if size < PAGE_SZ:
        return None
    page1 = _read_page1(p)
    if page1 is None:
        return None
    return DbEntry(rel, p, size, page1[:SALT_SZ].hex(), page1)


def _silent_log(msg: str) -> None:
    """后台实时同步的静默日志：仅写入详细调试轨，不打扰控制台和全局任务缓冲。"""
    _slog.detailed("live-sync", str(msg))


def _is_server_busy() -> bool:
    if _is_busy_cb is None:
        return False
    try:
        return bool(_is_busy_cb())
    except Exception:
        return False


def get_status() -> dict:
    """返回实时同步当前状态快照（响应 <1ms）。"""
    with _state_lock:
        return {
            "enabled": bool(_state["enabled"]),
            "rev": int(_state["rev"]),
            "chat_rev": int(_state["chat_rev"]),
            "sns_rev": int(_state["sns_rev"]),
            "contact_rev": int(_state["contact_rev"]),
            "syncing": bool(_state["syncing"]),
            "last_sync_at": int(_state["last_sync_at"]),
            "last_check_at": int(_state["last_check_at"]),
            "last_changed_dbs": list(_state["last_changed_dbs"]),
            "updated_accounts": list(_state["updated_accounts"]),
            "last_error": str(_state["last_error"]),
            "permission_denied": bool(_state["permission_denied"]),
            "wechat_running": bool(_state["wechat_running"]),
            "poll_seconds": float(_state["poll_seconds"]),
            "debounce_seconds": float(_state["debounce_seconds"]),
            "fast_mode": bool(_state["fast_mode"]),
            "alert_rev": int(_state["alert_rev"]),
        }


def set_fast_mode(enabled: bool) -> dict:
    """开启或关闭极速监听模式（仅运行时生效，不覆盖用户常规省电配置）。"""
    flag = bool(enabled)
    with _state_lock:
        _state["fast_mode"] = flag
    if flag:
        _wake_event.set()
    return get_status()


def bump_alert_rev() -> int:
    """提醒引擎捕获到新事件时递增序号，供前端复用状态轮询即时弹出页内卡片。"""
    with _state_lock:
        _state["alert_rev"] += 1
        return int(_state["alert_rev"])


def set_enabled(enabled: bool) -> dict:
    """开启或暂停后台实时同步，并持久化保存。"""
    flag = bool(enabled)
    with _state_lock:
        _state["enabled"] = flag
        if not flag:
            _state["syncing"] = False
        cfg = {
            "enabled": flag,
            "poll_seconds": _state["poll_seconds"],
            "debounce_seconds": _state["debounce_seconds"],
        }
    try:
        save_config(cfg)
    except OSError as e:
        _slog.warn("live-sync", f"保存实时同步配置失败: {e}")
    if flag:
        _wake_event.set()
    return get_status()


def bump_rev(kinds: set[str] | None = None, accounts: list[str] | None = None) -> int:
    """供手动同步完成后递增版本号，保持前后端版本感知一致。"""
    now = int(time.time())
    target_kinds = kinds if kinds is not None else {"chat", "sns", "contact"}
    with _state_lock:
        _state["rev"] += 1
        if "chat" in target_kinds:
            _state["chat_rev"] += 1
        if "sns" in target_kinds:
            _state["sns_rev"] += 1
        if "contact" in target_kinds:
            _state["contact_rev"] += 1
        _state["last_sync_at"] = now
        if accounts:
            _state["updated_accounts"] = list(accounts)
        _state["last_error"] = ""
        _state["permission_denied"] = False
        return int(_state["rev"])


def _permission_denied_message() -> str:
    """按平台返回准确的数据库读取权限错误提示，绝不在 Windows 上串台 macOS 文案。"""
    if sys.platform == "win32":
        return (
            "无法读取微信数据库目录（权限不足或文件正被微信进程占用）："
            "请确认微信运行权限（若微信以管理员运行，请以管理员身份运行本应用），"
            "并检查杀毒软件是否拦截了文件夹访问"
        )
    if sys.platform == "darwin":
        return "无法读取微信数据库目录（macOS 完全磁盘访问权限不足）：请前往系统设置重新勾选 StoriesInWX 后重启"
    return "无法读取微信数据库目录（权限不足）：请检查微信数据目录的读取权限"


def _is_in_cooldown(wxid: str, rel: str, now_m: float | None = None) -> bool:
    """判断某个库是否处于失败冷却期内。"""
    now = time.monotonic() if now_m is None else now_m
    with _state_lock:
        rec = _fail_cooldowns.get((wxid, rel))
        if rec is None:
            return False
        return now < rec[1]


def _mark_db_failed(wxid: str, rel: str, reason: str = "") -> float:
    """记录单库失败并设置 15~30s 退避冷却，防止每 2 秒死循环重解。"""
    now_m = time.monotonic()
    with _state_lock:
        prev_fails = _fail_cooldowns.get((wxid, rel), (0, 0.0))[0]
        fails = prev_fails + 1
        backoff = min(FAIL_COOLDOWN_MAX_SECONDS, FAIL_COOLDOWN_BASE_SECONDS * (1.5 ** (fails - 1)))
        _fail_cooldowns[(wxid, rel)] = (fails, now_m + backoff)
    _slog.detailed(
        "live-sync",
        f"单库 {wxid}/{rel} 同步失败（第 {fails} 次），进入 {backoff:.0f}s 冷却退避"
        + (f" ({reason})" if reason else ""),
    )
    return backoff


def _clear_db_cooldown(wxid: str, rel: str) -> None:
    with _state_lock:
        _fail_cooldowns.pop((wxid, rel), None)


def _run_post_sync_task(wxid: str, ok_rels: list[str], is_first: bool, is_initial_cached: bool) -> None:
    """在独立后台工作线程中串行执行后置引擎回调，不占用 _sync_lock。"""
    if ok_rels:
        # 纯本地只读留痕：顺带扫描近期新消息防撤回 & 联系人变动快照
        try:
            from siwx import watch_history
            watch_history.on_sync_updated(wxid, ok_rels)
        except Exception:
            pass
        # 实时提醒中心：定向扫描本次刚更新分片中的新红包与关键词命中
        try:
            from siwx import live_alerts
            live_alerts.on_sync_updated(wxid, ok_rels, is_initial=is_first)
        except Exception:
            pass
        # 朋友圈永久留档监控：sns.db 更新时增量保存关注好友动态并抢存原图
        try:
            from siwx import sns_archive
            sns_archive.on_sync_updated(wxid, ok_rels, is_initial=is_first)
        except Exception:
            pass
        # 微信支付账单监控：biz_message/message/general 更新时刷新并检查预算预警
        try:
            from siwx import pay_ledger
            pay_ledger.on_sync_updated(wxid, ok_rels, is_initial=is_first)
        except Exception:
            pass
    elif is_initial_cached:
        # 首次启动即便全部命中缓存，也静默建立一次防撤回近期指纹与联系人基线
        try:
            from siwx import watch_history
            watch_history.on_sync_updated(wxid, ["message/init.db", "contact/contact.db"])
        except Exception:
            pass
        try:
            from siwx import live_alerts
            live_alerts.init_account_watermark(wxid)
        except Exception:
            pass
        try:
            from siwx import sns_archive
            sns_archive.on_sync_updated(wxid, ["sns/sns.db"], is_initial=True)
        except Exception:
            pass


def _post_worker_loop() -> None:
    while True:
        item = _post_queue.get()
        try:
            wxid, ok_rels, is_first, is_initial_cached = item
            _run_post_sync_task(wxid, ok_rels, is_first, is_initial_cached)
        except Exception as e:
            _slog.detailed("live-sync", f"后置回调执行异常: {e}")
        finally:
            _post_queue.task_done()


def _ensure_post_worker() -> None:
    global _post_worker_started
    with _post_worker_lock:
        if _post_worker_started:
            return
        _post_worker_started = True
        t = threading.Thread(target=_post_worker_loop, name="siwx-live-sync-post", daemon=True)
        t.start()


def _dispatch_post_callbacks(tasks: list[tuple[str, list[str], bool, bool]]) -> None:
    """将后置重回调异步投递到后台工作线程（队列满时丢弃最旧一条防阻塞）。"""
    if not tasks:
        return
    _ensure_post_worker()
    for task in tasks:
        try:
            _post_queue.put_nowait(task)
        except queue.Full:
            try:
                _post_queue.get_nowait()
                _post_queue.task_done()
            except queue.Empty:
                pass
            try:
                _post_queue.put_nowait(task)
            except queue.Full:
                pass


def _record_error(msg: str, permission_denied: bool = False) -> None:
    with _state_lock:
        _state["last_error"] = msg
        _state["permission_denied"] = bool(permission_denied)
        _state["last_check_at"] = int(time.time())


def _clear_error() -> None:
    with _state_lock:
        _state["last_error"] = ""
        _state["permission_denied"] = False
        _state["last_check_at"] = int(time.time())


def check_once(debounce: bool = True, force_initial: bool = False) -> dict:
    """执行一轮轻量变动探测与按需定向秒解。

    - debounce=True：发现变动后等待 debounce_seconds 再收齐一次 stat，合并连续消息写入；
    - debounce=False：立即定向解密（用于前端切回窗口 poke 快查）。
    """
    with _state_lock:
        enabled = bool(_state["enabled"])
        debounce_sec = FAST_DEBOUNCE_SECONDS if _state["fast_mode"] else float(_state["debounce_seconds"])
    if not enabled:
        return get_status()

    if not _sync_lock.acquire(blocking=False):
        # 已有同步在跑，不重入、不阻塞请求
        return get_status()

    post_tasks: list[tuple[str, list[str], bool, bool]] = []
    try:
        wechat_online = bool(find_wechat_pids())
        with _state_lock:
            _state["wechat_running"] = wechat_online

        if _is_server_busy():
            with _state_lock:
                _state["last_check_at"] = int(time.time())
            return get_status()

        dirs = find_wechat_data_dirs()
        if not dirs:
            with _state_lock:
                _state["last_check_at"] = int(time.time())
            return get_status()

        # 没有密钥库时无法静默解密（绝不在后台触碰 LLDB）
        if not keystore.load():
            with _state_lock:
                _state["last_check_at"] = int(time.time())
            return get_status()

        # 第一遍轻量 stat：找出哪些账号的哪些 .db 相对上次快照有变动（跳过失败冷却期内的库）
        pending: list[tuple[str, str, dict[str, tuple[int, int, int, int]], list[str], bool]] = []
        any_perm_denied = False
        any_readable = False
        now_m = time.monotonic()

        for wxid, db_dir in dirs:
            snap, perm_denied = scan_db_snapshot(db_dir)
            if perm_denied and not snap:
                any_perm_denied = True
                continue
            if not snap:
                continue
            any_readable = True
            prev = _snapshots.get(wxid)
            is_first = (prev is None) or (force_initial and wxid not in _initial_synced)
            if is_first:
                # 首启基线：全量交由 decrypt_dir(use_cache=True) 极速核对一次（未变库毫秒跳过），
                # 把重启期间或启动前的新消息立刻补齐，同时建立快照基线
                changed_rels = [
                    rel for rel in sorted(snap.keys())
                    if not _is_in_cooldown(wxid, rel, now_m)
                ]
            else:
                changed_rels = [
                    rel for rel, sig in sorted(snap.items())
                    if prev.get(rel) != sig and not _is_in_cooldown(wxid, rel, now_m)
                ]
            if changed_rels:
                pending.append((wxid, db_dir, snap, changed_rels, is_first))

        if any_perm_denied and not any_readable:
            _record_error(
                _permission_denied_message(),
                permission_denied=True,
            )
            return get_status()

        if not pending:
            _clear_error()
            return get_status()

        # 若不是首启且开启防抖：短等合并微信连续写入（如连发多条消息同时写 message + session）
        has_incremental = any(not item[4] for item in pending)
        if debounce and has_incremental and debounce_sec > 0:
            time.sleep(debounce_sec)
            # 防抖窗口后再检查一次是否被暂停或有重量任务启动
            with _state_lock:
                if not _state["enabled"]:
                    return get_status()
            if _is_server_busy():
                return get_status()
            # 重新 stat，把防抖期间顺带变化的其他库也合并进来
            refreshed: list[tuple[str, str, dict[str, tuple[int, int, int, int]], list[str], bool]] = []
            now_m2 = time.monotonic()
            for wxid, db_dir, old_snap, _old_rels, is_first in pending:
                snap2, perm2 = scan_db_snapshot(db_dir)
                if perm2 and not snap2:
                    continue
                if not snap2:
                    continue
                prev = _snapshots.get(wxid)
                if is_first or prev is None:
                    rels2 = [
                        rel for rel in sorted(snap2.keys())
                        if not _is_in_cooldown(wxid, rel, now_m2)
                    ]
                else:
                    rels2 = [
                        rel for rel, sig in sorted(snap2.items())
                        if prev.get(rel) != sig and not _is_in_cooldown(wxid, rel, now_m2)
                    ]
                if rels2:
                    refreshed.append((wxid, db_dir, snap2, rels2, is_first))
            pending = refreshed
            if not pending:
                _clear_error()
                return get_status()

        # 进入定向秒解阶段
        with _state_lock:
            _state["syncing"] = True

        total_ok = 0
        changed_dbs_all: list[str] = []
        updated_accounts: list[str] = []
        affected_kinds: set[str] = set()

        try:
            for wxid, db_dir, snap, changed_rels, is_first in pending:
                if _is_server_busy():
                    break
                entries: list[DbEntry] = []
                for rel in changed_rels:
                    e = _build_entry(db_dir, rel)
                    if e is not None:
                        entries.append(e)
                    else:
                        # 读不到页头（如正被微信独占锁定）时置冷却，避免每 2 秒反复撞锁
                        _mark_db_failed(wxid, rel, "page1不可读")
                if not entries:
                    # 无可读实体，但快照需保持原样等冷却结束后再检查
                    continue

                out_dir = str(_paths.out_root() / wxid)
                # 仅 1~2 个库变动时优先单/少线程，降低进程池拉起延迟
                workers = 1 if len(entries) <= 2 else min(4, len(entries))
                try:
                    dec = extract.decrypt_dir(
                        db_dir,
                        out_dir,
                        log=_silent_log,
                        entries=entries,
                        workers=workers,
                        use_cache=True,
                    )
                except Exception as dec_err:
                    for e in entries:
                        _mark_db_failed(wxid, e.rel, f"{type(dec_err).__name__}: {dec_err}")
                    _slog.warn("live-sync", f"定向解密 {wxid} 异常，相关库已冷却: {dec_err}")
                    continue

                # 解密完成后按实际结果更新快照：
                # 若某库在解密窗口期又被微信写入导致 stat 改变，不推进该库快照，留给下一拍补齐
                base_snap = dict(_snapshots.get(wxid) or {})
                if is_first:
                    base_snap.update(snap)
                    _initial_synced.add(wxid)

                ok_rels: list[str] = []
                for fitem in dec.get("files") or []:
                    rel = fitem.get("rel") or ""
                    st_name = fitem.get("status")
                    if st_name == "ok":
                        ok_rels.append(rel)
                    if st_name in ("ok", "cached", "skipped", "conflict"):
                        _clear_db_cooldown(wxid, rel)
                        now_sig = _stat_one_db(Path(db_dir) / rel)
                        if now_sig is not None and now_sig == snap.get(rel):
                            base_snap[rel] = now_sig
                        else:
                            # 解密期间文件再次变化：回退快照确保下一轮立即重解
                            base_snap.pop(rel, None)
                    elif st_name == "failed":
                        # 失败库（如 NTFS os.replace 独占锁）不推进快照，但记录单库冷却时间（15~30s），
                        # 杜绝每 2 秒无限重解死循环
                        base_snap.pop(rel, None)
                        _mark_db_failed(wxid, rel, str(fitem.get("error") or "decrypt_failed"))

                _snapshots[wxid] = base_snap

                if ok_rels:
                    total_ok += len(ok_rels)
                    updated_accounts.append(wxid)
                    for rel in ok_rels:
                        changed_dbs_all.append(rel)
                        affected_kinds.update(_classify_rel(rel))
                    post_tasks.append((wxid, list(ok_rels), is_first, False))
                elif is_first:
                    post_tasks.append((wxid, [], True, True))
        finally:
            with _state_lock:
                _state["syncing"] = False

        now = int(time.time())
        if total_ok > 0:
            if not affected_kinds:
                affected_kinds.add("chat")
            with _state_lock:
                _state["rev"] += 1
                if "chat" in affected_kinds:
                    _state["chat_rev"] += 1
                if "sns" in affected_kinds:
                    _state["sns_rev"] += 1
                if "contact" in affected_kinds:
                    _state["contact_rev"] += 1
                _state["last_sync_at"] = now
                _state["last_check_at"] = now
                _state["last_changed_dbs"] = changed_dbs_all[:8]
                _state["updated_accounts"] = updated_accounts
                _state["last_error"] = ""
                _state["permission_denied"] = False
            if _on_updated_cb is not None:
                try:
                    _on_updated_cb()
                except Exception:
                    pass
            _slog.info(
                "live-sync",
                f"实时增量同步完成: {total_ok} 个库更新 ({', '.join(changed_dbs_all[:4])})"
                f" -> rev={_state['rev']}",
            )
        else:
            _clear_error()

        return get_status()
    except PermissionError:
        _record_error(
            _permission_denied_message(),
            permission_denied=True,
        )
        return get_status()
    except Exception as e:
        _slog.warn("live-sync", f"实时同步检查异常: {type(e).__name__}: {e}")
        _record_error(f"实时同步异常：{e}", permission_denied=False)
        return get_status()
    finally:
        _sync_lock.release()
        # 释放 _sync_lock 后再异步派发重回调，确保预算预警/归档/防撤回绝不阻塞同步锁
        if post_tasks:
            _dispatch_post_callbacks(post_tasks)


def wake(immediate: bool = False) -> None:
    """非阻塞唤醒后台同步守护循环。"""
    global _poke_immediate
    if immediate:
        with _state_lock:
            _poke_immediate = True
    _wake_event.set()


def poke_async() -> dict:
    """切回应用窗口时的非阻塞唤醒入口：立即唤醒后台同步循环并返回当前状态 JSON。"""
    global _last_poke_mono
    with _state_lock:
        if not _state["enabled"]:
            return get_status()
    now_m = time.monotonic()
    if now_m - _last_poke_mono < _POKE_MIN_INTERVAL:
        return get_status()
    _last_poke_mono = now_m
    wake(immediate=True)
    return get_status()


def poke() -> dict:
    """切回应用窗口时触发的即时探测（带 0.8s 节流，跳过防抖；供同步调用方兼容）。"""
    global _last_poke_mono
    with _state_lock:
        if not _state["enabled"]:
            return get_status()
    now_m = time.monotonic()
    if now_m - _last_poke_mono < _POKE_MIN_INTERVAL:
        return get_status()
    _last_poke_mono = now_m
    return check_once(debounce=False)


def _loop() -> None:
    """后台实时监听守护循环。"""
    global _poke_immediate
    # 启动后稍等 1.2s 让 Flask 端口优先完成监听，随即执行一次首启基线补齐
    _wake_event.wait(1.2)
    _wake_event.clear()
    try:
        check_once(debounce=False, force_initial=True)
    except Exception as e:
        _slog.warn("live-sync", f"首启同步检查失败: {e}")

    while True:
        with _state_lock:
            enabled = bool(_state["enabled"])
            poll_sec = FAST_POLL_SECONDS if _state["fast_mode"] else float(_state["poll_seconds"])
            perm_err = bool(_state["permission_denied"])
            wx_on = bool(_state["wechat_running"])

        if not enabled:
            wait_sec = 5.0
        elif perm_err:
            wait_sec = ERROR_POLL_SECONDS
        elif not wx_on:
            wait_sec = IDLE_POLL_SECONDS
        else:
            wait_sec = poll_sec

        _wake_event.wait(wait_sec)
        _wake_event.clear()

        with _state_lock:
            if not _state["enabled"]:
                _poke_immediate = False
                continue
            immediate = _poke_immediate
            _poke_immediate = False
        check_once(debounce=(not immediate))


def start(
    is_busy: Callable[[], bool] | None = None,
    on_updated: Callable[[], None] | None = None,
) -> None:
    """初始化配置并启动后台实时监听守护线程（幂等）。"""
    global _started, _is_busy_cb, _on_updated_cb
    if is_busy is not None:
        _is_busy_cb = is_busy
    if on_updated is not None:
        _on_updated_cb = on_updated

    cfg = load_config()
    fast_init = False
    try:
        from siwx import live_alerts
        acfg = live_alerts.load_config()
        fast_init = bool(acfg.get("enabled") and acfg.get("fast_mode", True))
    except Exception:
        pass
    with _state_lock:
        _state["enabled"] = bool(cfg["enabled"])
        _state["poll_seconds"] = float(cfg["poll_seconds"])
        _state["debounce_seconds"] = float(cfg["debounce_seconds"])
        _state["fast_mode"] = fast_init
        if _started:
            return
        _started = True

    t = threading.Thread(target=_loop, name="siwx-live-sync", daemon=True)
    t.start()
    _slog.info("live-sync", f"后台实时监听已启动 (enabled={cfg['enabled']}, poll={cfg['poll_seconds']}s)")


def _reset_for_tests() -> None:
    """仅供单元测试重置内部状态。"""
    global _last_poke_mono, _poke_immediate
    with _state_lock:
        _state.update({
            "enabled": True,
            "rev": 0,
            "chat_rev": 0,
            "sns_rev": 0,
            "contact_rev": 0,
            "syncing": False,
            "last_sync_at": 0,
            "last_check_at": 0,
            "last_changed_dbs": [],
            "updated_accounts": [],
            "last_error": "",
            "permission_denied": False,
            "wechat_running": False,
            "poll_seconds": DEFAULT_POLL_SECONDS,
            "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
            "fast_mode": False,
            "alert_rev": 0,
        })
        _fail_cooldowns.clear()
        _poke_immediate = False
    _snapshots.clear()
    _initial_synced.clear()
    _last_poke_mono = 0.0
    _wake_event.clear()
