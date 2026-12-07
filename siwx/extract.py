"""编排器：全局收割 → 统一验证 → salt 索引密钥库 → 并行解密（带缓存）。

两层缓存（"不要每次都重新跑"）：
  1. 密钥缓存：DPAPI 密钥库能覆盖全部账号全部 salt 时，跳过内存扫描；
  2. 解密缓存：输出目录 .siwx_cache.json 记录 (mtime,size)，源库未变直接命中。

全局收割：微信内存只扫一次，用全部账号 salt 联合集验证，再分发给各账号。
日志脱敏：只输出 salt 与打码密钥，永不出明文。
"""
import os
import platform
import time
from pathlib import Path

from siwx import logger as _slog
from siwx import keystore
from siwx.discover import find_wechat_data_dirs, wxid_of
from siwx.pool import (decrypt_parallel, load_manifest, manifest_has_keys,
                       save_manifest)
from siwx.sqlcipher import (collect_db_files, decrypt_database, mask_key,
                            parse_key, verify_enc_key)
from siwx.strategies import run_strategies

# manifest 中记录「产出该输出目录的 db_dir」的保留键。
# 以 @ 开头，与业务键（rel 路径，均以目录名开头）不会冲突。
# 注意：pool.load_manifest 只有 extract.py 一处读取，且只用 .get(rel) 查询，
# 从不遍历，因此新增该键不会影响任何既有逻辑。
SOURCE_FIELD = "@source"

# P3-6：每解出 N 个库把 manifest 落盘一次（进程被杀最多丢 N 条缓存记录，
# 产物本身仍在，下次重解）。池中断/异常路径会额外补一次落盘。
_MANIFEST_FLUSH_EVERY = 10


def _round_mb(n: float) -> float:
    return round(n / 1048576.0, 1)


def _discover(log_fn):
    """发现微信数据目录。"""
    dirs = find_wechat_data_dirs()
    if not dirs:
        log_fn("× 未找到微信数据目录 (xwechat_files/*/db_storage)")
        _slog.detailed("discover", "搜索路径: USERPROFILE/Documents/xwechat_files, USERPROFILE/xwechat_files, A-Z:/xwechat_files")
    else:
        log_fn(f"自动扫描到 {len(dirs)} 个微信账号")
        for wxid, db_dir in dirs:
            _slog.detailed("discover", f"账号={wxid}, 路径={db_dir}")
    return dirs


def _keystore_preset(entries_by_dir, log) -> dict:
    """检查密钥库覆盖率：全部命中返回全量 preset，否则返回 None（需收割）。"""
    log = _slog.ensure_dual(log, "keystore")
    store = keystore.load()
    if not store:
        return None
    total = covered = 0
    for entries in entries_by_dir.values():
        for e in entries:
            total += 1
            rec = store.get(e.salt_hex)
            if rec:
                try:
                    if verify_enc_key(parse_key(rec["key"]), e.page1):
                        covered += 1
                        continue
                except ValueError as ve:
                    # 核查 C.1：用条目变量 e（except 块里的 ve 是 ValueError，
                    # 用 ve.salt_hex 会 AttributeError）；存量损坏记录 warn
                    _slog.warn("keystore",
                               f"密钥库记录解析失败 salt={e.salt_hex[:16]}… err={ve}")
    if total and covered == total:
        log(f"[keystore] 密钥缓存全覆盖 ({covered}/{total})，跳过内存扫描")
        return {s: r["key"] for s, r in store.items()}
    log(f"[keystore] 密钥缓存覆盖 {covered}/{total}，需收割缺失部分")
    return None


def _use_memory_per_account() -> bool:
    """逐账号提取时是否允许依赖微信进程的策略。

    Windows：内存已由 global_harvest 一次扫完，逐账号不再重复扫 (False)。
    非 Windows：没有全局收割，macOS 的 LLDB 策略只能在逐账号阶段运行 (True)；
    密钥已被缓存全覆盖时 run_strategies 会提前退出，不会白白附加进程。
    """
    return platform.system() != "Windows"


def global_harvest(dirs, entries_by_dir, log=print, only_missing=None):
    """一次内存扫描，用 salt 联合集验证 → (global_key_map, global_attrib)。

    only_missing: None=验证全部；set=只针对缺失的 salt（收割补漏）。

    config_cipher 依赖 winproc (ctypes.windll)，仅 Windows 可用；非 Windows 直接
    返回空，由 extract_keys_for_dir 中的平台策略（macOS 为 LLDB）负责提取。
    """
    if platform.system() != "Windows":
        return {}, {}
    from siwx.strategies import config_cipher

    # 双写注入点（审计 §2.1 模式 A）：任务轨保留，结构化轨受 Debug 开关控制
    log = _slog.ensure_dual(log, "harvest")
    page1_by_salt = {}
    for entries in entries_by_dir.values():
        for e in entries:
            if only_missing is None or e.salt_hex in only_missing:
                page1_by_salt.setdefault(e.salt_hex, e.page1)
    if not page1_by_salt:
        _slog.detailed("harvest", "无待收割 salt，跳过内存扫描")
        return {}, {}

    log(f"[harvest] 收割目标 {len(page1_by_salt)} 个 salt，一次内存扫描联合验证")
    t0 = time.time()
    key_map, attrib = {}, {}
    ctx = {
        "db_dir": "", "entries": [], "page1_by_salt": page1_by_salt,
        "key_map": key_map, "attrib": attrib,
        # 直调 config_cipher（不经 run_strategies）：按策略标签单独包装
        "log": _slog.dual_log(getattr(log, "task", log), "strategy:cipher"),
        "dbg": _slog.dbg_log("strategy:cipher"),
    }
    config_cipher.extract(ctx)
    if key_map:
        log(f"[harvest] 收割完成: {len(key_map)} 个新密钥验证通过 "
            f"(耗时 {time.time() - t0:.1f}s)")
    else:
        _slog.detailed("harvest",
                       f"收割 0 命中，目标 {len(page1_by_salt)} 个 salt，"
                       f"耗时 {time.time() - t0:.1f}s")
    return key_map, attrib


def extract_keys_for_dir(db_dir: str, log=print, preset=None,
                         entries=None, use_memory=True) -> dict:
    """对单个账号执行提取。preset = 全局收割/密钥库的 {salt: key}。"""
    t0 = time.time()
    # 双写注入点（审计 §2.1 模式 A）
    log = _slog.ensure_dual(log, "extract")
    wxid = wxid_of(db_dir)
    log(f"── 账号 {wxid} ──")
    _d = lambda m: log(f"[extract] {m}") if log else None

    if entries is None:
        entries = collect_db_files(db_dir)
    log(f"[extract] 收集到 {len(entries)} 个数据库文件")
    page1_by_salt, salt_to_dbs = {}, {}
    for e in entries:
        page1_by_salt.setdefault(e.salt_hex, e.page1)
        salt_to_dbs.setdefault(e.salt_hex, []).append(e.rel)
    log(f"[extract] 唯一 salt 数: {len(page1_by_salt)}")
    for salt_hex, dbs in salt_to_dbs.items():
        _d(f"salt={salt_hex[:16]}... 关联{len(dbs)}个库: {', '.join(dbs[:3])}{'...' if len(dbs)>3 else ''}")

    key_map, attrib = {}, {}
    cached_keys = 0

    # 0) 预置密钥（全局收割 / 密钥库缓存），逐个 HMAC 复核
    preset_miss = 0
    for salt, key in (preset or {}).items():
        if salt in page1_by_salt and salt not in key_map:
            try:
                kb = parse_key(key)
            except ValueError:
                _d(f"预置密钥解析失败 salt={salt[:16]}...")
                continue
            if verify_enc_key(kb, page1_by_salt[salt]):
                key_map[salt] = key.lower()
                attrib[salt] = "缓存"
                cached_keys += 1
            else:
                preset_miss += 1
                _d(f"预置密钥HMAC失败 salt={salt[:16]}...")
    if cached_keys:
        log(f"[keystore] 缓存命中 {cached_keys} 个")
    if preset_miss:
        log(f"[extract] 预置密钥未命中 {preset_miss} 个")
    _d(f"预置密钥处理完成: 命中{cached_keys}, 未命中{preset_miss}, 待验证{len(page1_by_salt)-len(key_map)}")

    ctx = {
        "db_dir": str(db_dir), "entries": entries,
        "page1_by_salt": page1_by_salt,
        "key_map": key_map, "attrib": attrib, "log": log,
        "use_memory": use_memory,
    }
    run_strategies(ctx)
    _d(f"策略链执行后: 已验证{len(key_map)}/{len(page1_by_salt)}")

    # 交叉验证：已知密钥复测缺失 salt
    cross_ok = 0
    for salt, page1 in page1_by_salt.items():
        if salt in key_map:
            continue
        for k in set(key_map.values()):
            try:
                kb = parse_key(k)
            except ValueError:
                _slog.detailed("extract", "交叉验证: 已知密钥解析失败")
                continue
            if verify_enc_key(kb, page1):
                log(f"  [交叉验证] salt={salt[:16]}… 复用已知密钥")
                key_map[salt] = k
                attrib[salt] = "交叉验证"
                cross_ok += 1
                break
    if cross_ok:
        log(f"[extract] 交叉验证命中 {cross_ok} 个")

    if key_map:
        store = keystore.load()
        for salt, key in key_map.items():
            keystore.insert(store, salt, key, attrib.get(salt, "extract"))
        # 审计 §3.1:174-179：磁盘满/权限等 OSError 不应炸穿整个提取
        try:
            keystore.save(store)
            # 非 Windows 走明文 JSON 兜底（0600），别在这里报成 DPAPI 加密
            if platform.system() == "Windows":
                log("[keystore] 密钥已保存到 DPAPI 加密密钥库")
            else:
                log(f"[keystore] 密钥已保存到 {keystore.store_path()}（明文 JSON，权限 0600）")
        except OSError as exc:
            _slog.error("keystore", f"密钥库保存失败: {exc}")

    salts = []
    for salt in sorted(salt_to_dbs, key=lambda s: (s not in key_map, s)):
        key = key_map.get(salt)
        salts.append({
            "salt": salt, "dbs": salt_to_dbs[salt],
            "verified": key is not None,
            "strategy": attrib.get(salt),
            "key_masked": mask_key(key) if key else None,
        })

    report = {
        "wxid": wxid, "db_dir": str(db_dir), "db_count": len(entries),
        "total_salts": len(page1_by_salt), "verified": len(key_map),
        "cached": cached_keys,
        "duration_ms": int((time.time() - t0) * 1000),
        "salts": salts,
    }
    log(f"提取完成: {report['verified']}/{report['total_salts']} salt 已验证 "
        f"(耗时 {report['duration_ms']} ms)")

    # 提取失败时给出明确提示
    if report["verified"] == 0 and report["total_salts"] > 0:
        log("[extract] × 未能提取到任何密钥！可能原因:")
        log("  1. 微信未登录 — 请先启动并登录微信")
        log("  2. 微信版本不支持 — 需要 WeChat 4.1.x (Windows) 或 4.1.8+ (macOS)")
        log("  3. 密钥已过期 — 尝试在微信中重新打开聊天后重跑")
        if platform.system() == "Darwin":
            # PR #27/#30：密钥只在登录期间抓取（登录一刻微信新建全部数据库
            # 连接），且 SIP 开启时 root 也无法 attach——这两个成因不点破，
            # 用户会反复重试而永不生效。
            log("  4. macOS 密钥在登录期间抓取 — 完整退出微信（建议 killall WeChat）")
            log("     后重新登录，并在登录窗口期内立即重跑本命令")
            log("  5. SIP 未关闭 — 开启时 root 也无法 attach，必须 csrutil disable")
            log("     （详见 MACOS_SUPPORT.md 注意事项）")
        from siwx.discover import find_wechat_pids
        if not find_wechat_pids():
            log("[extract] ▲ 未检测到微信进程！请先启动微信")

    return report


def _wal_stat(db_path: Path):
    """获取对应 -wal 文件状态 (wal_size, wal_mtime_ns, wal_hdr_hex)，用于缓存失效判定。"""
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        st = wal.stat()
        with open(wal, "rb") as f:
            hdr_hex = f.read(32).hex()
        return st.st_size, int(st.st_mtime_ns), hdr_hex
    except OSError:
        return 0, 0, ""


def decrypt_dir(db_dir: str, out_dir: str, log=print, entries=None,
                workers=None, use_cache=True, should_cancel=None) -> dict:
    """并行解密 + 产物缓存：源库 (mtime_ns,size) 未变直接命中，秒回。

    来源保护：manifest 记录产出该目录的 db_dir（`@source`）。当同名账号存在
    多个副本目录时，它们共用同一个 output/<wxid>/；若当前 db_dir 与记录不符，
    说明会覆盖另一副本的产物，此时跳过并计入 conflict，避免静默丢数据。
    旧 manifest 无 `@source`（升级自 v5.0.x）视为放行，行为与旧版一致。

    取消粒度（P2-10）：should_cancel 透传给 decrypt_parallel，在单库批次边界
    （串行逐库、并行每个结果）检查；取消后未执行/未收集的库记 cancelled
    （不计失败、不写 manifest），已写出的产物保留。
    """
    t0 = time.time()
    # 双写注入点（审计 §2.1 模式 A）
    log = _slog.ensure_dual(log, "decrypt")
    wxid = wxid_of(db_dir)
    store = keystore.load()
    if entries is None:
        entries = collect_db_files(db_dir)
    uniq = list(dict.fromkeys(keystore.unique_keys(store)))
    out_root = Path(out_dir)
    log(f"── 解密 {wxid}: {len(entries)} 个数据库 → {out_root} ──")
    log(f"[decrypt] 密钥库: {len(store)} 条, 唯一密钥: {len(uniq)} 个")

    manifest = load_manifest(out_root) if use_cache else {}
    # S6 迁移：旧版缓存清单把每个库的 SQLCipher 明文密钥落盘了——加载时已
    # 就地剥离，这里立即重写，把磁盘上的存量明文也清掉。
    if manifest and manifest_has_keys(manifest):
        log("[decrypt] ▲ 检测到旧版缓存清单含明文密钥，已剥离并重写"
            "（密钥改为每次会话从加密密钥库重取，见审计 S6）")
        save_manifest(out_root, manifest)
    # 本次来源标签 + 历史来源标签（用于覆盖保护）
    try:
        src_tag = str(Path(db_dir).resolve()).casefold()
    except OSError:
        src_tag = str(db_dir).casefold()
        _slog.detailed("decrypt", f"resolve 失败，来源标签用原始路径: {db_dir}")
    source_guard = (manifest.get(SOURCE_FIELD) or "").strip() or None
    if source_guard and src_tag and source_guard != src_tag:
        log(f"[decrypt] ▲ 该输出目录上次由其他副本目录产出：")
        log(f"[decrypt]     历史来源 {source_guard}")
        log(f"[decrypt]     本次来源 {src_tag}")
        log(f"[decrypt]     已存在的产物将跳过，不覆盖（如需切换请清空该账号输出目录）")
    files, tasks = [], []
    ok = failed = skipped = cached = cancelled = 0
    conflicts = []
    pre_stat = {}   # rel -> (mtime 秒, mtime_ns)：解密前快照，成功后比对

    def _resolve_key(e):
        rec = store.get(e.salt_hex)
        if rec:
            kb = None
            try:
                kb = parse_key(rec["key"])
            except ValueError:
                # 核查 C.1：ValueError 块里用条目变量，勿用异常对象取属性
                _slog.detailed("decrypt",
                               f"{e.rel} keystore 记录解析失败 salt={e.salt_hex[:16]}…")
            if kb is not None:
                if verify_enc_key(kb, e.page1):
                    return rec["key"]
                # 有记录但 HMAC 不过 = 密钥轮换，重要诊断信号（审计 §3.1:255-271）
                _slog.detailed("decrypt",
                               f"{e.rel} keystore 记录 HMAC 未命中 salt={e.salt_hex[:16]}…")
        for k in uniq:
            try:
                kb = parse_key(k)
            except ValueError:
                continue
            if verify_enc_key(kb, e.page1):
                return k
        return None

    for e in entries:
        key_hex = _resolve_key(e)
        if key_hex is None:
            log(f"  [decrypt] 跳过 {e.rel} (salt={e.salt_hex[:16]}… 无密钥)")
            files.append({"rel": e.rel, "size_mb": _round_mb(e.size), "pages": 0,
                          "status": "skipped", "key_masked": ""})
            skipped += 1
            continue
        try:
            st = e.path.stat()
            mtime = int(st.st_mtime)          # 秒级：兼容旧 manifest 条目
            mtime_ns = int(st.st_mtime_ns)    # 纳秒：缓存判定首选
            size_now = st.st_size
        except OSError as oe:
            mtime, mtime_ns, size_now = 0, None, e.size
            _slog.warn("decrypt", f"stat 失败 {e.rel}: {oe}（该库缓存将永不命中）")
        wal_size, wal_mtime_ns, wal_hdr = _wal_stat(e.path)
        m = manifest.get(e.rel)
        dst = out_root / e.rel
        # S6：缓存命中需同时满足主库 (mtime_ns, size) 与对应 -wal (wal_size, wal_mtime_ns, wal_hdr) 均未变更。
        if use_cache and m and m.get("size") == e.size and dst.is_file():
            if m.get("mtime_ns") is not None and mtime_ns is not None:
                fresh = int(m["mtime_ns"]) == mtime_ns
            elif mtime_ns is not None:
                fresh = m.get("mtime") == mtime
            else:
                fresh = False   # 当前 stat 失败，不敢判缓存
            if fresh:
                # 兼容旧 manifest（无 wal_* 字段）：只要当前也没有 -wal（wal_size == 0）即视为一致
                wal_fresh = (
                    m.get("wal_size", 0) == wal_size
                    and m.get("wal_mtime_ns", 0) == wal_mtime_ns
                    and m.get("wal_hdr", "") == wal_hdr
                )
                fresh = wal_fresh
            if fresh:
                cached += 1
                files.append({"rel": e.rel, "size_mb": _round_mb(e.size),
                              "pages": m.get("pages", 0), "status": "cached",
                              "key_masked": mask_key(key_hex)})
                log(f"  [decrypt] 缓存命中 {e.rel} ({_round_mb(e.size)}MB, 未变)")
                continue
        # 来源保护：同名账号的多个副本目录会共用 output/<wxid>/，若当前来源与
        # 产出该目录的来源不同，直接覆盖会把另一副本（可能数据更全）的产物
        # 冲掉。这里跳过并告警，由用户决定是否清理目录后重跑。
        # 兼容：旧 manifest 无 @source（升级用户）视为放行，保持原有行为。
        if source_guard and dst.is_file() and src_tag and src_tag != source_guard:
            conflicts.append(e.rel)
            files.append({"rel": e.rel, "size_mb": _round_mb(e.size), "pages": 0,
                          "status": "conflict", "key_masked": ""})
            log(f"  [decrypt] ▲ 跳过 {e.rel}：已有产物来自其他副本目录")
            continue
        tasks.append((e.rel, str(e.path), str(dst), key_hex))
        pre_stat[e.rel] = (mtime, mtime_ns, size_now, wal_size, wal_mtime_ns, wal_hdr)

    log(f"[decrypt] 待解密: {len(tasks)} 个, 缓存命中: {cached}, 缺密钥: {skipped}")

    # P3-6：边收边写 manifest —— 进程池中断/进程被杀时，已完成条目不能随
    # 异常一起丢弃。rel → 条目/密钥 预先建索引，避免结果循环里 O(n²) 的查找。
    entry_by_rel = {e.rel: e for e in entries}
    key_by_rel = {t[0]: t[3] for t in tasks}
    consumed = set()
    dirty = 0

    def _flush_manifest():
        nonlocal dirty
        try:
            save_manifest(out_root, manifest)
            dirty = 0
        except OSError:
            # save_manifest 已记 error；中途落盘失败不该打断解密，结束时还会再写
            pass

    def _consume(r):
        """记账一条解密结果；on_done 与最终遍历共用，保证只计一次。"""
        nonlocal ok, failed, cancelled, dirty
        rel, pages, status, err = r
        if rel in consumed:
            return
        e = entry_by_rel.get(rel)
        if e is None:
            # 池返回了未知条目的结果（调用方/pool 被替换时的防御），不污染计数
            _slog.detailed("decrypt", f"解密结果无对应条目，已忽略: {rel}")
            return
        consumed.add(rel)
        key_hex = key_by_rel.get(rel)
        if status == "ok":
            ok += 1
            log(f"  [cipher] 已解密 {rel} ({pages} 页)")
            # P2-7：manifest 必须记录**解密前**的 (mtime_ns,size)。解密窗口内
            # 源库若被写入且大小不变，写解密后 stat 会让下次错误命中旧产物、
            # 新增消息永久缺失；此时宁可删条目、下次强制重解。
            prev = pre_stat.get(rel) or (0, None, e.size, 0, 0, "")
            changed = None
            try:
                st2 = e.path.stat()
            except OSError as oe:
                changed = f"解密后 stat 失败: {oe}"
            else:
                wal2_size, wal2_mtime_ns, wal2_hdr = _wal_stat(e.path)
                if prev[1] is None:
                    changed = "解密前 stat 失败，无法确认源库稳定"
                elif st2.st_size != prev[2] or int(st2.st_mtime_ns) != prev[1]:
                    changed = (f"源库在解密期间变化(size {prev[2]}->{st2.st_size}, "
                               f"mtime_ns {prev[1]}->{st2.st_mtime_ns})")
                elif wal2_size != prev[3] or wal2_mtime_ns != prev[4] or wal2_hdr != prev[5]:
                    changed = (f"WAL 在解密期间变化(size {prev[3]}->{wal2_size}, "
                               f"mtime_ns {prev[4]}->{wal2_mtime_ns})")
            if changed:
                manifest.pop(rel, None)
                _slog.warn("decrypt",
                           f"{rel} 不写入缓存清单：{changed}；下次强制重解")
            else:
                manifest[rel] = {"size": prev[2],
                                 "mtime": prev[0],
                                 "mtime_ns": prev[1],
                                 "wal_size": prev[3],
                                 "wal_mtime_ns": prev[4],
                                 "wal_hdr": prev[5],
                                 "pages": pages}
                dirty += 1
        elif status == "cancelled":
            # 取消不等于失败：未执行的库已有产物不入 manifest（下次会重解）
            cancelled += 1
            log(f"  [cancel] 已取消 {rel}")
            manifest.pop(rel, None)
        else:
            failed += 1
            log(f"  [err] 失败 {rel}: {err}")
        files.append({"rel": rel, "size_mb": _round_mb(e.size), "pages": pages,
                      "status": status,
                      "key_masked": mask_key(key_hex) if key_hex else ""})
        if dirty >= _MANIFEST_FLUSH_EVERY:
            _flush_manifest()

    # P2-10：仅在显式传入取消探针时才把它交给 pool——旧调用/monkeypatch 的
    # 三参数 decrypt_parallel(tasks, workers, on_done) 必须继续可用。
    dkw = {"workers": workers, "on_done": _consume}
    if should_cancel is not None:
        dkw["should_cancel"] = should_cancel
    try:
        results = decrypt_parallel(tasks, **dkw)
    except BaseException:
        # P3-6：向上抛（含中断）之前把已完成条目落盘；不吞任何异常
        if dirty:
            _flush_manifest()
        raise
    for r in results:
        _consume(r)

    if tasks:
        # 记录来源：本次确实写出了产物，该目录即归属于本 db_dir。
        # 无历史来源时才写入；来源不一致时产物已被跳过，不应改写标记。
        if not source_guard:
            manifest[SOURCE_FIELD] = src_tag
        save_manifest(out_root, manifest)
    if conflicts:
        log(f"[decrypt] ▲ {len(conflicts)} 个库因来源不同被跳过（已有产物来自其他副本目录）")

    cancel_flag = False
    if should_cancel is not None:
        try:
            cancel_flag = bool(should_cancel())
        except Exception:
            cancel_flag = False
    report = {
        "wxid": wxid, "out_dir": str(out_root),
        "ok": ok, "failed": failed, "skipped": skipped, "cached": cached,
        "conflicts": len(conflicts),
        "cancelled": cancelled,
        "is_cancelled": bool(cancelled) or cancel_flag,
        "duration_ms": int((time.time() - t0) * 1000),
        "files": files,
    }
    log(f"解密完成: {ok} 成功（缓存命中 {cached}）"
        + (f"，{failed} 失败" if failed else "")
        + (f"，{skipped} 缺密钥" if skipped else "")
        + (f"，{cancelled} 已取消" if cancelled else "")
        + (f"，{len(conflicts)} 来源冲突跳过" if conflicts else "")
        + f" (耗时 {report['duration_ms']} ms)")
    return report


def _covered_salts(store, entries_by_dir) -> set:
    """密钥库能 HMAC 覆盖的 salt 集合（extract_all / auto_all 共用，审计 §3.1）。

    损坏记录（parse_key ValueError）detailed 记录后按未覆盖处理，不影响其余。"""
    covered = set()
    for entries in entries_by_dir.values():
        for e in entries:
            rec = store.get(e.salt_hex)
            if not rec:
                continue
            try:
                if verify_enc_key(parse_key(rec["key"]), e.page1):
                    covered.add(e.salt_hex)
            except ValueError as ve:
                _slog.detailed("keystore",
                               f"覆盖判定: 记录解析失败 salt={e.salt_hex[:16]}… err={ve}")
    return covered


def _collect_entries_by_dir(dirs) -> dict:
    """逐账号收集 db 文件（审计 §3.1:364/400）：单账号目录损坏只跳过该账号，
    不再让 extract_all/auto_all 整体失败。"""
    entries_by_dir = {}
    for _w, db in dirs:
        try:
            entries_by_dir[db] = collect_db_files(db)
        except Exception as exc:
            _slog.error("discover", f"收集 {db} 失败: {exc}")
    return entries_by_dir


def extract_all(log=print, use_cache=True, dirs=None):
    """自动发现全部账号 → 缓存判定 → 收割补漏 → 逐账号提取。

    dirs: [(wxid, db_dir)]，显式指定账号目录（CLI --db-dir）时跳过自动发现；
    None 保持全盘自动发现，行为不变。LLDB 等断点型策略一生只命中一次，
    多账号机器必须能用它把捕获窗口留给目标账号。
    """
    log = _slog.ensure_dual(log, "extract")
    if dirs is None:
        dirs = _discover(log)
    if not dirs:
        return []
    entries_by_dir = _collect_entries_by_dir(dirs)
    preset_full = _keystore_preset(entries_by_dir, log) if use_cache else None
    preset = preset_full
    if preset is None:
        # 收割补漏：只针对密钥库未覆盖的 salt
        store = keystore.load()
        covered = _covered_salts(store, entries_by_dir)
        missing = {e.salt_hex for es in entries_by_dir.values() for e in es
                   if e.salt_hex not in covered}
        gm, ga = ({}, {})
        if missing:
            gm, ga = global_harvest(dirs, entries_by_dir, log, only_missing=missing)
        preset = {**{s: r["key"] for s, r in store.items()}, **gm}
        # 合并全局收割的 attrib 信息
        attrib = {**{s: "keystore" for s in store}, **ga}
    else:
        attrib = {s: "keystore" for s in preset}
    return [extract_keys_for_dir(db, log, preset=preset,
                                 entries=entries_by_dir.get(db),
                                 use_memory=_use_memory_per_account())
            for _w, db in dirs if db in entries_by_dir]


def auto_all(out_dir: str, log=print, use_cache=True, workers=None):
    """全自动：发现 → 缓存判定 → 收割补漏 → 提取 → 并行解密。"""
    log = _slog.ensure_dual(log, "extract")
    dirs = _discover(log)
    if not dirs:
        return []
    entries_by_dir = _collect_entries_by_dir(dirs)
    preset_full = _keystore_preset(entries_by_dir, log) if use_cache else None
    attrib = {}
    if preset_full is not None:
        preset = preset_full
        attrib = {s: "keystore" for s in preset}
    else:
        store = keystore.load()
        covered = _covered_salts(store, entries_by_dir)
        missing = {e.salt_hex for es in entries_by_dir.values() for e in es
                   if e.salt_hex not in covered}
        gm, ga = ({}, {})
        if missing:
            gm, ga = global_harvest(dirs, entries_by_dir, log, only_missing=missing)
        preset = {**{s: r["key"] for s, r in store.items()}, **gm}
        attrib = {**{s: "keystore" for s in store}, **ga}

    accounts = []
    for wxid, db in dirs:
        if db not in entries_by_dir:
            continue   # 收集失败的账号已记 error，此处跳过（勿再触发重收集）
        rep = extract_keys_for_dir(db, log, preset=preset,
                                   entries=entries_by_dir.get(db),
                                   use_memory=_use_memory_per_account())
        log(f"账号 {wxid}: 密钥 {rep['verified']}/{rep['total_salts']}")
        dec = None
        if rep["verified"] > 0:
            dec = decrypt_dir(db, str(Path(out_dir) / wxid), log,
                              entries=entries_by_dir.get(db),
                              workers=workers, use_cache=use_cache)
        else:
            # 审计 §3.1:432-436：0 密钥跳过解密不再静默
            _slog.detailed("extract", f"账号 {wxid} 无已验证密钥，跳过解密")
        accounts.append({**rep, "decrypt": dec})
    return accounts


# ── 手动导入密钥（支持 raw key、x'<96hex>'、JSON 映射与 32 字节主密钥派生）──

_HEX32_RE = __import__("re").compile(r"^[0-9a-fA-F]{32}$")
_HEX64_RE = __import__("re").compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{64})(?![0-9a-fA-F])")
_HEX96_RE = __import__("re").compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{96})(?![0-9a-fA-F])")

_MANUAL_PBKDF2_DIGEST = "sha512"
_MANUAL_PBKDF2_ITERATIONS = 256000
_MANUAL_PBKDF2_DKLEN = 32
_MANUAL_MAX_CANDIDATES = 200


def _parse_manual_key_input(key_text: str):
    """解析用户手动输入的密钥文本，返回 (explicit_pairs, candidates)。

    - explicit_pairs: list[(salt_hex, key_hex)]，包含 96 位 hex（前 64 位 key + 后 32 位 salt）
      以及 JSON 中以 32 位 salt 为键的条目；
    - candidates: list[str]，去重且保序的 64 位十六进制候选密钥（可为单库 raw key
      或微信 4.x 32 字节 passphrase 主密钥）。
    """
    import json as _json
    import re as _re

    text = (key_text or "").strip()
    if not text:
        return [], []

    explicit_pairs = []
    seen_pairs = set()
    candidates = []
    seen_cands = set()

    def _add_cand(h: str):
        hl = h.lower()
        if hl not in seen_cands and len(candidates) < _MANUAL_MAX_CANDIDATES:
            seen_cands.add(hl)
            candidates.append(hl)

    def _add_pair(salt_hex: str, key_hex: str):
        sl, kl = salt_hex.lower(), key_hex.lower()
        if (sl, kl) not in seen_pairs:
            seen_pairs.add((sl, kl))
            explicit_pairs.append((sl, kl))
        _add_cand(kl)

    def _clean_hex_str(v: str) -> str:
        s = v.strip()
        if len(s) >= 3 and s[0] in ("x", "X") and s[1] in ("'", '"') and s[-1] == s[1]:
            s = s[2:-1].strip()
        if s.lower().startswith("0x"):
            s = s[2:].strip()
        return s

    def _walk_json(obj):
        if isinstance(obj, dict):
            # 识别 {"salt": "...", "key"/"enc_key"/"raw_key"/"db_key"/"passphrase": "..."} 结构
            salt_val = obj.get("salt")
            key_val = (
                obj.get("key") or obj.get("enc_key") or obj.get("raw_key")
                or obj.get("db_key") or obj.get("passphrase") or obj.get("aes_key")
            )
            if isinstance(salt_val, str) and isinstance(key_val, str):
                cs, ck = _clean_hex_str(salt_val), _clean_hex_str(key_val)
                if _HEX32_RE.match(cs) and len(ck) == 64 and _HEX64_RE.fullmatch(ck):
                    _add_pair(cs, ck)
            for k, v in obj.items():
                if isinstance(k, str) and _HEX32_RE.match(k.strip()):
                    sk = k.strip()
                    if isinstance(v, str):
                        cv = _clean_hex_str(v)
                        if len(cv) == 64 and _HEX64_RE.fullmatch(cv):
                            _add_pair(sk, cv)
                        elif len(cv) == 96 and _HEX96_RE.fullmatch(cv):
                            _add_pair(cv[64:], cv[:64])
                    elif isinstance(v, dict):
                        kv = (
                            v.get("key") or v.get("enc_key") or v.get("raw_key")
                            or v.get("db_key") or v.get("passphrase") or v.get("aes_key")
                        )
                        if isinstance(kv, str):
                            ck = _clean_hex_str(kv)
                            if len(ck) == 64 and _HEX64_RE.fullmatch(ck):
                                _add_pair(sk, ck)
                            elif len(ck) == 96 and _HEX96_RE.fullmatch(ck):
                                _add_pair(ck[64:], ck[:64])
                _walk_json(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk_json(item)
        elif isinstance(obj, str):
            cv = _clean_hex_str(obj)
            if len(cv) == 96 and _HEX96_RE.fullmatch(cv):
                _add_pair(cv[64:], cv[:64])
            elif len(cv) == 64 and _HEX64_RE.fullmatch(cv):
                _add_cand(cv)

    # 1) 优先尝试 JSON 解析（兼容 all_keys.json / keystore.bin / 各类导出工具 JSON）
    if text[0] in ("{", "["):
        try:
            _walk_json(_json.loads(text))
        except ValueError:
            pass

    # 2) 提取所有 96 位 hex（例如 x'<64位key><32位salt>'）
    for m in _HEX96_RE.findall(text):
        _add_pair(m[64:], m[:64])

    # 3) 提取所有独立 64 位 hex（例如单个主密钥、单库 raw key 或多行文本）
    cleaned = text.replace("0x", " ").replace("0X", " ")
    for m in _HEX64_RE.findall(cleaned):
        _add_cand(m)

    # 4) 兼容空格/短横线分隔的 32 字节十六进制串（例如 "01 23 45 ... ef"）
    compact = _re.sub(r"[\s:-]+", "", cleaned)
    if len(compact) == 64 and _HEX64_RE.fullmatch(compact):
        _add_cand(compact)

    return explicit_pairs, candidates


def import_manual_keys(key_text: str, db_dir: str = None) -> dict:
    """手动导入并验真微信数据库密钥，验真通过后写入本地密钥库。

    验证顺序：
      1. 显式 (salt, raw_key) 对直接做 SQLCipher 4 page-1 HMAC 验真；
      2. 64 位 hex 候选作为单库 raw key 逐库验真；
      3. 仍未命中的库，将 64 位 hex 候选作为微信 4.x 32 字节 passphrase，
         使用 PBKDF2-HMAC-SHA512 (256000 次迭代) 派生独立密钥并验真。
    """
    import hashlib

    explicit_pairs, candidates = _parse_manual_key_input(key_text)
    if not explicit_pairs and not candidates:
        return {
            "ok": False,
            "error": "未识别到有效的 64 位或 96 位十六进制密钥，请检查粘贴内容（支持单条密钥、x'...' 或 JSON）。",
        }

    if db_dir:
        dirs = [(wxid_of(db_dir), str(db_dir))]
    else:
        dirs = find_wechat_data_dirs()
    if not dirs:
        return {"ok": False, "error": "未找到微信数据目录，请先选择或手动指定数据目录。"}

    page1_by_salt = {}
    salt_to_dbs = {}
    perm_denied = False
    for _wxid, d in dirs:
        try:
            os.listdir(d)
        except PermissionError:
            perm_denied = True
            _slog.warn("keystore", f"[manual] 无权限访问微信数据目录: {d}")
            continue
        except OSError:
            pass
        try:
            entries = collect_db_files(d)
        except PermissionError:
            perm_denied = True
            _slog.warn("keystore", f"[manual] 无权限读取数据库目录: {d}")
            continue
        except OSError as e:
            _slog.warn("keystore", f"[manual] 收集数据库失败 dir={d}: {e}")
            continue
        for e in entries:
            page1_by_salt.setdefault(e.salt_hex, e.page1)
            salt_to_dbs.setdefault(e.salt_hex, []).append(e.rel)

    if not page1_by_salt:
        if perm_denied or (platform.system() == "Darwin" and any("Containers/com.tencent.xinWeChat" in d for _, d in dirs)):
            return {
                "ok": False,
                "error": (
                    "macOS 隐私保护拦截了对微信数据目录的读取（Operation not permitted）。"
                    "请打开「系统设置 → 隐私与安全性 → 完全磁盘访问权限」，添加并勾选「微信记忆（StoriesInWX）」后重启应用。"
                ),
            }
        return {"ok": False, "error": "目标目录下未发现有效的加密数据库文件（.db）。"}

    store = keystore.load()
    verified_existing = {}
    for salt_hex, page1 in page1_by_salt.items():
        rec = store.get(salt_hex)
        if rec:
            try:
                if verify_enc_key(parse_key(rec["key"]), page1):
                    verified_existing[salt_hex] = rec["key"].lower()
            except ValueError:
                pass

    matched_now = {}
    matched_strategy = {}
    raw_hits = 0
    derived_hits = 0

    # 第 1 轮：显式 (salt, key) 对直接验真
    for salt_hex, key_hex in explicit_pairs:
        if salt_hex in page1_by_salt and salt_hex not in matched_now:
            try:
                kb = parse_key(key_hex)
            except ValueError:
                continue
            if verify_enc_key(kb, page1_by_salt[salt_hex]):
                matched_now[salt_hex] = key_hex
                matched_strategy[salt_hex] = "manual_raw"
                raw_hits += 1

    # 第 2 轮：64 位候选作为 raw key 逐库验真（微秒级）
    if candidates:
        cand_bytes = [(c, bytes.fromhex(c)) for c in candidates]
        for salt_hex, page1 in page1_by_salt.items():
            if salt_hex in matched_now:
                continue
            for c_hex, c_raw in cand_bytes:
                if verify_enc_key(c_raw, page1):
                    matched_now[salt_hex] = c_hex
                    matched_strategy[salt_hex] = "manual_raw"
                    raw_hits += 1
                    break

    # 第 3 轮：对仍未命中的库，用 64 位候选作为微信 4.x 32 字节 passphrase 派生验真
    # 不跳过 verified_existing，确保用户重复粘贴同一把有效主密钥时也能正常通过校验并触发解密
    remaining = [s for s in page1_by_salt if s not in matched_now]
    if remaining and candidates:
        # 优先把 sns.db 对应的 salt 放在探测队列最前面
        def _is_sns(s):
            return any("sns" in rel.lower() for rel in salt_to_dbs.get(s, []))

        remaining.sort(key=lambda s: (not _is_sns(s), s))
        probe_salts = remaining[:3] if len(candidates) > 2 else remaining

        def _try_derive(pass_bytes: bytes, label: str) -> int:
            nonlocal derived_hits
            hit_here = 0
            # 先快速探测代表库
            probed_hit = False
            for s_hex in probe_salts:
                if s_hex in matched_now:
                    continue
                dk = hashlib.pbkdf2_hmac(
                    _MANUAL_PBKDF2_DIGEST,
                    pass_bytes,
                    bytes.fromhex(s_hex),
                    _MANUAL_PBKDF2_ITERATIONS,
                    dklen=_MANUAL_PBKDF2_DKLEN,
                )
                if verify_enc_key(dk, page1_by_salt[s_hex]):
                    matched_now[s_hex] = dk.hex()
                    matched_strategy[s_hex] = label
                    derived_hits += 1
                    hit_here += 1
                    probed_hit = True
            if not probed_hit:
                return 0
            # 探测命中后，派生全部剩余未命中的数据库
            for s_hex in remaining:
                if s_hex in matched_now:
                    continue
                dk = hashlib.pbkdf2_hmac(
                    _MANUAL_PBKDF2_DIGEST,
                    pass_bytes,
                    bytes.fromhex(s_hex),
                    _MANUAL_PBKDF2_ITERATIONS,
                    dklen=_MANUAL_PBKDF2_DKLEN,
                )
                if verify_enc_key(dk, page1_by_salt[s_hex]):
                    matched_now[s_hex] = dk.hex()
                    matched_strategy[s_hex] = label
                    derived_hits += 1
                    hit_here += 1
            return hit_here

        for c_hex in candidates:
            if len(matched_now) >= len(page1_by_salt):
                break
            hits = _try_derive(bytes.fromhex(c_hex), "manual_passphrase")
            if hits == 0 and len(candidates) <= 3:
                # 兼容少数工具把 64 字符 ASCII hex 本身当作 passphrase 的情况
                _try_derive(c_hex.encode("utf-8"), "manual_passphrase_utf8")

    # 仅将通过 HMAC 验真的密钥写入本地密钥库
    newly_added = 0
    if matched_now:
        for salt_hex, key_hex in matched_now.items():
            if salt_hex not in verified_existing:
                newly_added += 1
            keystore.insert(store, salt_hex, key_hex, matched_strategy.get(salt_hex, "manual"))
        keystore.save(store)

    all_verified = set(verified_existing.keys()) | set(matched_now.keys())
    sns_matched = any(
        any("sns" in rel.lower() for rel in salt_to_dbs.get(s, []))
        for s in all_verified
    )

    _slog.info(
        "keystore",
        f"[manual] 手动导入密钥完成: 命中={len(matched_now)} (raw={raw_hits}, derived={derived_hits}), "
        f"总覆盖={len(all_verified)}/{len(page1_by_salt)}, sns={sns_matched}",
    )

    if not matched_now:
        return {
            "ok": False,
            "total_salts": len(page1_by_salt),
            "verified": len(all_verified),
            "already_cached": len(verified_existing),
            "sns_matched": sns_matched,
            "error": (
                f"提供的密钥未通过任何数据库的校验（共检测 {len(page1_by_salt)} 个数据库）。"
                "请确认该密钥属于当前选中的微信账号，且为 64 位十六进制主密钥/单库密钥或完整 JSON。"
            ),
        }

    mode_desc = (
        "主密钥派生" if (derived_hits and not raw_hits)
        else "单库原始密钥" if (raw_hits and not derived_hits)
        else "混合模式"
    )
    return {
        "ok": True,
        "total_salts": len(page1_by_salt),
        "verified": len(all_verified),
        "newly_matched": len(matched_now),
        "newly_added": newly_added,
        "already_cached": len(verified_existing),
        "raw_matched": raw_hits,
        "derived_matched": derived_hits,
        "mode_used": mode_desc,
        "sns_matched": sns_matched,
        "message": (
            f"验证通过并已保存（{mode_desc}）：已覆盖 {len(all_verified)}/{len(page1_by_salt)} 个数据库"
            + ("，含朋友圈库 sns.db (已匹配)" if sns_matched else "，暂未匹配到朋友圈库 sns.db")
        ),
    }
