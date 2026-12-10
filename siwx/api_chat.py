"""聊天查看 API —— 读取解密产物（message_*.db / contact.db / session.db）。

模块化设计：Blueprint 独立于 server，可整体挪走或替换。
v1 能力：会话列表（session.db ∪ Msg_ 表统计）、消息分页、
zstd 解压、类型映射、发送者解析（前缀 / real_sender_id / origin_source）。
后续富文本（图片/语音实体）在此扩展。
"""
import bisect
import hashlib
import html
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from datetime import datetime as _dt
from pathlib import Path

from flask import Blueprint, Response, jsonify, request, current_app as _current_app, \
    send_from_directory

from siwx import logger as _logger
from siwx import media, sns_cdn, validate, voice
from siwx.plugins import chat_bridge as _plugins

# ── 分片索引（表名 → 分片路径）──────────────────────────────────
# message/ 下有十几个 *.db，而一个会话的 Msg_ 表通常只落在 1~2 个分片里；每个会话
# 却要把全部库打开查一遍 sqlite_master。实测这一步占导出总耗时的 99.5%
# （12k 条会话：close 3.1s + master 1.2s，真正的数据读取只有 78ms）。
# 这里按目录 mtime_ns 缓存索引，扫一次后：两遍导出、多会话批量、聊天页、MCP 共用。
#
# 同时修正一处不一致：聊天页原先只扫 message_*.db，而导出扫全部 *.db，
# 导致 biz_message_*.db 里的 68 个会话在聊天页完全看不到（实测本机 1.07 万条消息）。
# 索引覆盖全部 *.db，两边口径就此统一，且不会漏消息。
_SHARD_INDEX: dict = {}
_CONTACT_CACHE: dict = {}
_SESSION_CACHE: dict = {}
_SHARD_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_HOLDER_SESSIONS = {"brandsessionholder", "brandservicesessionholder", "@placeholder_foldgroup"}

# ── 聊天内搜索/筛选 ────────────────────────────────────────────
# message_content 可能是 zstd 压缩 BLOB，SQL LIKE 会漏掉全部压缩行——
# 关键词匹配必须在 Python 层解码后做。解码按 (库, 签名, 表名) 缓存，
# 逐行 zstd 解码的成本摊到第一次查询，之后同分片的搜索/翻页纯内存扫描。
_DECODED_CACHE: "OrderedDict[tuple, object]" = OrderedDict()
_DECODED_CACHE_LOCK = threading.Lock()
_DECODED_CACHE_MAX_SHARDS = 12   # 有界 LRU：大库全文缓存最多留 12 个分片
# 字节预算（P3-13）：12 个分片的条数上限挡不住「单分片几十万行」，估算
# 总占用超过该值同样按 LRU 淘汰。估算口径见 _estimate_rows_bytes。
_DECODED_CACHE_MAX_BYTES = 256 * 1024 * 1024
_DECODED_CACHE_SIZES: dict = {}   # sig -> 估算字节数（与 _DECODED_CACHE 同步维护）
_DECODED_CACHE_BYTES = 0          # 当前估算总字节（受 _DECODED_CACHE_LOCK 保护）
_ROW_OVERHEAD_BYTES = 200         # 每行元组/整数/None 的固定开销估算
# P1-8：缓存条目结构版本号，拼进缓存签名。条目结构变化（本次新增
# _TextOnlyShard 降级条目）必须 bump：旧版本的 4 元组签名与新 5 元组
# 签名天然不同键，升级后旧条目不会被新代码误读。
_DECODED_CACHE_VERSION = 2


class _TextOnlyShard:
    """超预算分片的降级缓存条目（P1-8）。

    packed 字节通常占解码结果的大头，整分片塞不进预算时改为只缓存
    文本列（packed 置 None）＋预算内多存一列预折叠小写文本（lower 在
    解码时做一次，而不是每次搜索每行分配一个新串）。搜索/筛选在缓存
    条目上跑，命中行翻页时再按页从库里补取 packed（见 _refetch_packed），
    富化结果与全文缓存路径逐字段一致。
    """

    __slots__ = ("rows", "lows")

    def __init__(self, rows, lows):
        self.rows = rows        # 行形状同全文缓存，但 packed 恒为 None
        self.lows = lows        # 与 rows 平行的小写文本列

# 前端筛选 kind → SQL 层可判定的 local_type 集合（& 0xFFFF 后的值）。
# 引用/合并转发等富文本卡片归入 link 组——它们的判定要解析 XML，
# SQL 层只按类型族粗筛，细粒度留给前端。
_KIND_TYPES = {
    "text": (1,),
    "image": (3,),
    "voice": (34,),
    "video": (43,),
    "sticker": (47,),
    "link": (48, 49, 50, 51, 57),
    "system": (10000, 10002),
    # issue #31：合并转发与普通 49 卡片同 type，筛选时需再解析内容区分
    "record": (49,),
}


def _sqlite_ro_uri(path: Path) -> str:
    """构造安全的只读 SQLite file URI，防止路径含 #/?/% 等字符时打开失败。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


def _dir_signature(msg_dir: Path):
    """基于目录内 *.db 的 (文件名, 大小, mtime_ns) 生成签名；失败返回 None。

    注意：不能用目录自身的 mtime 做缓存键 —— 实测本机 G: 盘的目录 mtime 会随
    墙钟时间自行推进（比目录内最新文件还新），导致索引每次都被判为失效并重建，
    反而比不做缓存更慢。文件的时间戳是稳定的，因此以文件签名为准。
    18 个分片一次 scandir 约 1ms，且不需要打开数据库。
    """
    try:
        with os.scandir(msg_dir) as it:
            items = []
            for e in it:
                if e.name.endswith(".db"):
                    st = e.stat()
                    items.append((e.name, st.st_size, st.st_mtime_ns))
    except OSError:
        return None
    items.sort()
    return tuple(items)


def shard_index(msg_dir: Path) -> dict:
    """建立 {Msg_ 表名: [分片路径]}，按分片文件签名自动失效。"""
    key = str(msg_dir)
    stamp = _dir_signature(msg_dir)
    if stamp is None:
        return {}
    with _SHARD_LOCK:
        hit = _SHARD_INDEX.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]

    index: dict = {}
    failed = 0
    first_error = None
    for db in sorted(msg_dir.glob("*.db")):
        try:
            conn = sqlite3.connect(db)
            try:
                names = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
            finally:
                conn.close()
        except sqlite3.Error as e:
            # 分片打不开即被剔除索引 → 该库里的会话在聊天页/MCP 里"消失"
            failed += 1
            first_error = first_error or e
            _logger.detailed("api", f"[shard] 分片读取失败 db={db.name}: {e}")
            continue
        for t in names:
            if t.startswith("Msg_"):
                index.setdefault(t, []).append(db)

    if failed:
        # 不完整的索引绝不入缓存：否则在目录签名变化前，失败分片里的会话会
        # 一直"消失"（进程重启才能恢复）。瞬时失败（文件锁/杀软占用）应由
        # 下一次请求自愈，所以顺带清掉该 key 的旧条目，强制重建。
        _logger.warn("api", f"[shard] 分片读取失败 failed={failed} "
                            f"err={type(first_error).__name__}，本次索引不入缓存，"
                            f"下次请求重建 dir={msg_dir.name}")
        with _SHARD_LOCK:
            _SHARD_INDEX.pop(key, None)
        return index

    with _SHARD_LOCK:
        _SHARD_INDEX[key] = (stamp, index)
    return index


def shards_for(acc: Path, chat: str) -> list:
    """包含该会话 Msg_ 表的分片路径；不存在时返回空列表。"""
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    return shard_index(Path(acc) / "message").get(table, [])


def message_tables_by_shard(acc: Path) -> dict:
    """{分片路径: [Msg_ 表名]}，供全库搜索按分片遍历（已排序）。"""
    out: dict = {}
    for table, dbs in shard_index(Path(acc) / "message").items():
        for db in dbs:
            out.setdefault(db, []).append(table)
    return {db: sorted(t) for db, t in sorted(out.items())}

def _log(msg: str) -> None:
    """api_chat 模块的轻量日志（同步 API 端点用，不写任务缓冲）。"""
    try:
        import logging
        logging.getLogger("siwx").info(msg)
    except Exception:
        pass

try:
    import zstandard as _zstd
    _ZCTX = _zstd.ZstdDecompressor()
except ImportError:
    _ZCTX = None
# ZstdDecompressor is not thread-safe: concurrent Flask request threads
# decoding shards through the shared instance segfault the process.
_ZCTX_LOCK = threading.Lock()

bp = Blueprint("chat_api", __name__, url_prefix="/api/chat")

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
KIND_MAP = {3: "image", 6: "file", 34: "voice", 42: "card", 43: "video",
            47: "sticker", 48: "location", 50: "call", 19: "record"}
FALLBACK_LABEL = {3: "[图片]", 6: "[文件]", 34: "[语音]", 42: "[名片]",
                  43: "[视频]", 47: "[动画表情]", 48: "[位置]", 50: "[通话]",
                  19: "[聊天记录]"}
SENDER_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_\-]+):\n")

# ── 引用消息解析（审计 D1/D2/D3/D7/D8 修复）─────────────────────
# D1：refermsg 标签可能带属性（微信服务端形态不受本控），"<refermsg>"
# 包含判断对带属性形态全盲 → 统一用容忍属性的正则判定。
REFER_MSG_RE = re.compile(r"<refermsg[\s>]")

# 被引用消息类型 → 固定文案（精确类型开关：按 refermsg 的 type 字段全等
# 判定，绝不猜类型、每类有兜底；替换原 type="?3"? 宽松正则，D2/D3）
REFER_TYPE_LABELS = {
    3: "[图片]", 6: "[文件]", 34: "[语音]", 42: "[名片]", 43: "[视频]",
    47: "[表情包]", 48: "[位置]", 49: "[链接]", 50: "[通话]", 19: "[聊天记录]",
}

# 微信 4.x/5.0 packed_info 复合 localType：完整值 = 子类型 << 16 | 基本类型(49)
# （已知形态：244813135921=引用、266287972401=拍一拍、8594229559345=红包、
# 8589934592049=转账）。低 16 位折叠后都是 49，需按完整值区分子类型文案。
COMPOSITE_49_LABELS = {
    244813135921 >> 16: "[引用]",
    266287972401 >> 16: "[拍一拍]",
    8594229559345 >> 16: "[红包]",
    8589934592049 >> 16: "[转账]",
}

# 合并转发 recordinfo 的 dataitem datatype → 文案（无法识别的给 [消息] 兜底）
RECORD_DATATYPE_LABELS = {
    "1": "", "2": "[图片]", "3": "[图片]", "4": "[视频]", "5": "[链接]",
    "6": "[文件]", "8": "[动画表情]", "17": "[文件]",
}

# datatype → 语义类别（前端据此决定子消息的渲染方式；issue #31）
RECORD_DATATYPE_KINDS = {
    "1": "text", "2": "image", "3": "image", "4": "video", "5": "link",
    "6": "file", "8": "emoji", "17": "record",
}


def has_refermsg(text: str) -> bool:
    """refermsg 存在性判定：容忍标签属性（D1）。

    原实现 `"<refermsg>" in text` 对 `<refermsg type="3">` 等带属性形态
    全盲，引用关系静默丢失；服务端形态不受本控，判定必须容忍属性。
    """
    return bool(text) and bool(REFER_MSG_RE.search(text))


def composite_49_subtype(ltype) -> int:
    """packed_info 复合 localType 的子类型段（非复合或基本类型非 49 返回 0）。"""
    if not ltype or ltype <= 0xFFFF or (ltype & 0xFFFF) != 49:
        return 0
    return ltype >> 16


def _tag_text(src: str, tag: str) -> str:
    """提取 <tag>…</tag> 的原文（未命中返回空串，永不为 None）。"""
    m = re.search(rf"<{tag}>(.*?)</{tag}>", src or "", re.S)
    return m.group(1) if m else ""


from siwx import paths as _paths


def _out_root() -> Path:
    return _paths.out_root()


def _accounts() -> list:
    root = _out_root()
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if (d / "message").is_dir():
                out.append(d.name)
    return out


def _acc_dir_or_none(account: str) -> Path | None:
    """请求里的 account → out_root 下的目录；非法/越界/未解密返回 None。

    各处此前直接 `_out_root() / account`，没有账号名校验；`..` 或绝对路径
    能上跳/顶掉 out_root（读向任意目录）。统一走 siwx.validate。
    """
    p = validate.account_dir(account, must_exist=False)
    if p is None or not (p / "message").is_dir():
        return None
    return p


def _int_arg(name: str, default=None):
    """query 参数 → int；缺省返回 default，非法返回 None（调用方据此 400）。

    裸 int(request.args.get(...)) 会让 ?before=abc 抛 ValueError → 全局 handler
    回 500 + 把完整 traceback 回显给客户端；而这是典型的客户端参数错误。
    """
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _file_signature(p: Path):
    """轻量缓存签名：文件不存在返回 None。"""
    try:
        st = p.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _is_official_account(username: str) -> bool:
    """微信 4.x 公众号 username 通常以 gh_ 开头。"""
    return (username or "").startswith("gh_")


def owner_base(account: str) -> str:
    """从账号目录名推断本人原始 wxid：剥掉末尾的纯数字 uin 段。

    目录名形如 wxid_xxx_<uin>。不能用 `split("_6")`（uin 不以 6 开头、或
    wxid 本体含 6 开头段时会把 is_me 判定整体切错），也不能用
    media.clean_wxid()（它取第一段下划线前缀，对 wxid_a_b_1234 会切错，
    且其语义被 MMKV 密钥派生与图片路径查找依赖，不能改动）。
    与前端 chat.js::ownerUsername() 的"只剥尾部纯数字段"规则保持一致。
    """
    s = (account or "").strip()
    if re.fullmatch(r"wxid_.+_\d+", s):
        return re.sub(r"_\d+$", "", s)
    return s


# ── 本人身份集合：is_me 判定的单一数据源 ─────────────────────────
# 微信 4.x 的 xwechat_files 账号目录名 = <wxid>_<十六进制段>（如
# wxid_example_01_d29b、wxalias_example_01），owner_base 的"纯数字 uin"
# 规则剥不掉十六进制段。而消息里本人发送者是不带后缀的原始 wxid，
# 结果 743 条本人消息整体被判成对方（isSend=0 落左侧），仅 15 条带
# 设备后缀 id 的通话消息被判成本人——气泡左右全面错位。
# 剥十六进制段必须数据佐证：剥出的 wxid 真实存在于联系人表、而完整
# 目录名不存在（目录名来自磁盘文件夹命名，不是真实 wxid），避免把
# 恰好以 _hex 结尾的真实 wxid 错误剥离。

_HEX_SUFFIX_RE = re.compile(r"^(.+)_[0-9a-fA-F]{1,16}$")
_CONTACT_EXISTS_CACHE: dict = {}


def _contact_exists(acc, username: str) -> bool:
    """username 是否在联系人表中（进程内缓存，签名变化失效）。"""
    db = Path(acc) / "contact" / "contact.db"
    try:
        sig = _file_signature(db)
    except OSError:
        sig = None
    key = (str(acc), username)
    cached = _CONTACT_EXISTS_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    exists = False
    if sig is not None and username:
        try:
            conn = sqlite3.connect(db)
            try:
                row = conn.execute(
                    "SELECT 1 FROM contact WHERE username = ? LIMIT 1",
                    (username,)).fetchone()
                exists = row is not None
            finally:
                conn.close()
        except sqlite3.Error as e:
            _logger.detailed("api", f"[self] contact 查询失败 {username}: {e}")
    _CONTACT_EXISTS_CACHE[key] = (sig, exists)
    return exists


def self_ids_for(acc, account: str) -> "tuple[str, frozenset]":
    """(本人展示用 wxid, 本人 wxid 全集)。

    展示用 wxid 优先取联系人表里存在的原始 wxid（设备后缀变体不在
    联系人表，归一到它 sender_name/头像才能落到本人身上）。
    """
    account = (account or "").strip()
    ids = {account}
    base = owner_base(account)
    if base != account:
        ids.add(base)                      # 纯数字 uin 后缀：沿用既有规则
        return base, frozenset(ids)
    m = _HEX_SUFFIX_RE.match(account)
    cand = m.group(1) if m else ""
    if cand and _contact_exists(acc, cand) and not _contact_exists(acc, account):
        ids.add(cand)
        return cand, frozenset(ids)
    return account, frozenset(ids)


def _is_ghost_session(username: str, summary: str, ts: int) -> bool:
    """过滤 SessionTable 中的折叠占位/空壳会话。

    这些行通常来自微信自己的折叠入口或已注销/从未实际打开的公众号：
    没有时间、没有摘要，点开后也没有可读消息，用户会感知为“幽灵会话”。
    """
    username = (username or "").strip()
    if not username or username in _HOLDER_SESSIONS:
        return True
    if not int(ts or 0) and not (summary or "").strip():
        return True
    return False


def _contact_names(acc_dir: Path) -> dict:
    p = acc_dir / "contact" / "contact.db"
    names = {}
    sig = _file_signature(p)
    if sig is None:
        return names
    key = (str(p), "all")
    with _CACHE_LOCK:
        hit = _CONTACT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    try:
        conn = sqlite3.connect(p)
        try:
            for un, remark, nick, alias in conn.execute(
                    "SELECT username, remark, nick_name, alias FROM contact"):
                un = (un or "").strip()
                if not un:
                    continue
                best = un
                for v in (remark, nick, alias):
                    v = (v or "").strip()
                    if v and v != un and "\ufffd" not in v:
                        best = v
                        break
                names[un] = best
        except sqlite3.Error as e:
            # schema 不匹配 → 降级到仅 username
            _logger.detailed("api", f"[contact] contact.db schema 降级（仅 username）"
                                    f"db={p.name}: {e}")
            try:
                for (un,) in conn.execute("SELECT username FROM contact"):
                    if (un or "").strip():
                        names[(un or "").strip()] = (un or "").strip()
            except sqlite3.Error as e2:
                _logger.detailed("api", f"[contact] contact.db 降级查询也失败"
                                        f"db={p.name}: {e2}")
        finally:
            conn.close()
    except Exception as e:
        # 数据库损坏 / 无法打开 → 返回空（不阻塞会话列表）；空结果会进缓存
        _logger.warn("api", f"[contact] contact.db 打不开，联系人名降级为空 db={p.name}: "
                            f"{type(e).__name__}: {e}")
    with _CACHE_LOCK:
        _CONTACT_CACHE[key] = (sig, names)
    return names


_FOLDED_CHATROOM_FLAG = 0x10000000  # 微信 4.x contact.flag 第 28 位：折叠该群聊


def _contact_meta_for(acc_dir: Path, usernames) -> dict:
    """按需读取 contact.db 中指定 username 的 (flag, verify_flag, alias)，用于识别折叠群聊与服务号。"""
    wanted = sorted({(u or "").strip() for u in usernames if (u or "").strip()})
    if not wanted:
        return {}
    p = acc_dir / "contact" / "contact.db"
    sig = _file_signature(p)
    if sig is None:
        return {}
    key = (str(p), "meta", tuple(wanted))
    with _CACHE_LOCK:
        hit = _CONTACT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]

    meta = {}
    try:
        conn = sqlite3.connect(p)
        try:
            for i in range(0, len(wanted), 400):
                chunk = wanted[i:i + 400]
                marks = ",".join("?" for _ in chunk)
                sql = ("SELECT username, flag, verify_flag, alias FROM contact "
                       f"WHERE username IN ({marks})")
                for un, flag, vf, alias in conn.execute(sql, chunk):
                    un = (un or "").strip()
                    if un:
                        meta[un] = (int(flag or 0), int(vf or 0), (alias or "").strip())
        except sqlite3.Error as e:
            _logger.detailed("api", f"[contact] contact.db meta 查询降级 db={p.name}: {e}")
        finally:
            conn.close()
    except Exception as e:
        _logger.warn("api", f"[contact] contact.db meta 读取失败 db={p.name}: {type(e).__name__}: {e}")
    with _CACHE_LOCK:
        _CONTACT_CACHE[key] = (sig, meta)
    return meta


def _contact_names_for(acc_dir: Path, usernames) -> dict:
    """只读取指定 username 的联系人名，避免会话列表首次加载全表扫描 contact.db。"""
    wanted = sorted({(u or "").strip() for u in usernames if (u or "").strip()})
    if not wanted:
        return {}
    p = acc_dir / "contact" / "contact.db"
    sig = _file_signature(p)
    if sig is None:
        return {}
    # 若全量缓存已存在，直接从中取子集。
    with _CACHE_LOCK:
        full = _CONTACT_CACHE.get((str(p), "all"))
        if full is not None and full[0] == sig:
            all_names = full[1]
            return {u: all_names.get(u, u) for u in wanted}
        key = (str(p), tuple(wanted))
        hit = _CONTACT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]

    names = {u: u for u in wanted}
    try:
        conn = sqlite3.connect(p)
        try:
            for i in range(0, len(wanted), 400):
                chunk = wanted[i:i + 400]
                marks = ",".join("?" for _ in chunk)
                sql = ("SELECT username, remark, nick_name, alias FROM contact "
                       f"WHERE username IN ({marks})")
                for un, remark, nick, alias in conn.execute(sql, chunk):
                    un = (un or "").strip()
                    best = un
                    for v in (remark, nick, alias):
                        v = (v or "").strip()
                        if v and v != un and "\ufffd" not in v:
                            best = v
                            break
                    if un:
                        names[un] = best
        except sqlite3.Error as e:
            # schema 不匹配时退回全量函数，保持兼容性。
            _logger.detailed("api", f"[contact] contact.db schema 降级（回退全量读取）"
                                    f"db={p.name}: {e}")
            all_names = _contact_names(acc_dir)
            names = {u: all_names.get(u, u) for u in wanted}
        finally:
            conn.close()
    except Exception as e:
        _logger.warn("api", f"[contact] contact.db 打不开，联系人名降级 db={p.name}: "
                            f"{type(e).__name__}: {e}")
    with _CACHE_LOCK:
        _CONTACT_CACHE[(str(p), tuple(wanted))] = (sig, names)
    return names


def _decode_content(content) -> str:
    """zstd 魔数解压 + UTF-8 解码。

    失败时不再静默返回空串：空串在模板里渲染成「无内容」（renderer.js:237），
    用户无法区分「解码失败」与「这条消息本来就是空的」，也没有任何计数/日志
    （只有 detailed 埋点，默认不可见）。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    raw = bytes(content)
    if raw[:4] == ZSTD_MAGIC and _ZCTX is not None:
        try:
            with _ZCTX_LOCK:
                raw = _ZCTX.decompressobj().decompress(raw)
        except Exception as e:
            # 只记 hex 头 + 长度，绝不透传正文（_FILE_LOG 存未脱敏原文）
            _logger.detailed("parse", f"[content] zstd 解压失败 len={len(raw)} "
                                      f"head={raw[:16].hex()}: {type(e).__name__}")
            return "[内容解压失败]"
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        _logger.detailed("parse", f"[content] UTF-8 解码失败 len={len(raw)} "
                                  f"head={raw[:16].hex()}")
        # 容错解码：丢掉个别坏字节，回收整条消息（而不是整条置空）
        return raw.decode("utf-8", "replace")


def _fmt(ltype: int, text: str) -> str:
    t = (ltype or 0) & 0xFFFF
    if t == 1:
        return text
    if t == 57:
        # 引用消息：用户回复文本在 <title>，被引用部分由 quote 字段单独承载
        m = re.search(r"<title>(.*?)</title>", text, re.S)
        if m:
            return _xml_text(m.group(1)) or "[引用]"
        return text or "[引用]"
    if t in (10000, 10002):
        return _fmt_sysmsg(text) or "[系统消息]"
    if t == 42:
        # 名片：新版是属性式 <msg nickname="…" sign="…" province="…" city="…"/>
        # （自闭合、无子元素），旧版才是 <nickname> 子元素。只找子元素会把
        # 名片打成光杆 "[名片]"（实测 2026-09 名片全漏）。两种形态都试。
        m = re.search(r"<nickname>(.*?)</nickname>", text, re.S) \
            or re.search(r'<msg\b[^>]*?\bnickname\s*=\s*"([^"]*)"', text)
        if m:
            nick = html.unescape(_xml_text(m.group(1)) or m.group(1)).strip()
            if nick:
                return f"[名片] {nick}"
        return FALLBACK_LABEL[42]
    if t == 49:
        if has_refermsg(text):
            # 引用消息（外层 49、内层 57）：与 t==57 同口径，只取回复文本，
            # 不带 "[链接]" 前缀；CDATA 由 _xml_text 一并剥离。
            # has_refermsg 容忍带属性形态（D1）。
            m = re.search(r"<title>(.*?)</title>", text, re.S)
            return (_xml_text(m.group(1)) if m else None) or "[引用]"
        # D5：appmsg type=19 合并转发 / type=24 微信收藏笔记（recordinfo）→ 逐条热解析
        if _is_recordinfo(text):
            rec = _parse_recordinfo(text)
            if rec.get("is_note"):
                title_part = "" if rec["title"] == "微信笔记" else f" {rec['title']}"
                head = f"[微信笔记]{title_part}".rstrip()
                parts = []
                img_cnt = 0
                for it in rec["items"]:
                    if it.get("kind") == "image":
                        img_cnt += 1
                    elif it.get("text"):
                        parts.append(re.sub(r"\s+", " ", it["text"]).strip())
                body_preview = " ".join(parts)[:300]
                if img_cnt:
                    img_tag = "[图片]" if img_cnt == 1 else f"[图片×{img_cnt}]"
                    body_preview = f"{body_preview} {img_tag}".strip()
                return f"{head} {body_preview}".strip() if body_preview else head
            head = f"[聊天记录] {rec['title']}".rstrip()
            if rec["items"]:
                preview = "；".join(
                    f"{it['sender'] or '未知'}: {it['text']}"
                    for it in rec["items"][:3])
                tail = "…" if rec["count"] > 3 else ""
                return f"{head}（{rec['count']} 条：{preview}{tail}）"
            return head
        m = re.search(r"<title>(.*?)</title>", text, re.S)
        # packed_info 复合类型（转账/红包/拍一拍）按完整 localType 细分文案；
        # 带文件扩展名/大小的 appmsg 是文件消息，不再误标 "[链接]"
        if "<finderFeed>" in text:
            # 视频号卡片（复合 ltype 大数）：占位 title 是"请升级最新版本"，
            # 改用视频描述做标签。必须排在 composite_49_subtype 之前——
            # 复合 subtype 提取对这类大数 ltype 会误命中。
            meta = _parse_finder_feed(text)
            first_line = (meta["desc"].splitlines()[0] if meta and meta["desc"] else "")
            return f"[视频号] {first_line}".strip()
        if composite_49_subtype(ltype):
            label = COMPOSITE_49_LABELS.get(composite_49_subtype(ltype), "[链接]")
        elif "<fileext>" in text or "<totallen>" in text:
            label = "[文件]"
        else:
            label = "[链接]"
        if m:
            # 剥离 CDATA 包装，避免 content 出现 <![CDATA[...]]> 原文
            return f"{label} {_xml_text(m.group(1))}".rstrip()
        return label
    return FALLBACK_LABEL.get(t, f"[类型{t}]")


def _fmt_sysmsg(text: str) -> str:
    """系统消息（type 10000/10002）渲染。

    content 大多是纯文本（拍一拍等）原样返回；XML 形态按子类型解析：
    - revokemsg：取 <content> 一句话（「"xx" 撤回了一条消息」）；
    - sysmsgtemplate：取 <template> CDATA，把 $name$ 占位符换成
      <link_list> 里对应成员的昵称（入群/进群等通知）；
    - 其余 XML 形态不透传原文，收敛为 [系统消息]。
    """
    if not text:
        return ""
    if "<" not in text:
        return text
    if "revokemsg" in text:
        m = re.search(r"<content>(.*?)</content>", text, re.S)
        if m:
            return html.unescape(_xml_text(m.group(1)) or "") or "[撤回了一条消息]"
        return "[撤回了一条消息]"
    if "<sysmsgtemplate>" in text:
        tm = re.search(r"<template>\s*<!\[CDATA\[(.*?)\]\]>\s*</template>",
                       text, re.S)
        if tm:
            links = {}
            for lm in re.finditer(
                    r'<link name="([^"]+)"[^>]*>.*?<nickname>(.*?)</nickname>',
                    text, re.S):
                links[lm.group(1)] = _xml_text(lm.group(2)) or ""
            return html.unescape(re.sub(
                r"\$(\w+)\$", lambda mm: links.get(mm.group(1), mm.group(0)),
                tm.group(1)))
        return "[系统消息]"
    return "[系统消息]"


def _is_recordinfo(text: str) -> bool:
    """appmsg type=19 合并转发（聊天记录）与 type=24 微信收藏笔记识别。

    形态：
    - <recordinfo> 元素（本地转发/收藏笔记内嵌全量子消息）；
    - <appmsg type="19"> / <type>19</type>（合并转发）；
    - <appmsg type="24"> / <type>24</type>（微信收藏笔记 WeNote）。
    不做 "type=19" 子串匹配（会误中 datatype="19" 等无关属性）。"""
    if not text:
        return False
    return ("<recordinfo>" in text
            or bool(re.search(r'<appmsg\s[^>]*type="(?:19|24)"', text))
            or "<type>19</type>" in text
            or "<type>24</type>" in text)


def _sender_map(conn) -> dict:
    """real_sender_id(rowid) → wxid（分片内有效）。"""
    try:
        return {rid: un for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id")}
    except sqlite3.Error as e:
        # 静默归零 → 群消息发送者只能显示为空/会话名
        _logger.detailed("api", f"[sender] Name2Id 读取失败，发送者映射降级为空: {e}")
        return {}


@bp.get("/accounts")
def accounts():
    _logger.detailed("api", "[accounts] 请求")
    out = []
    for acc in _accounts():
        d = _out_root() / acc
        sessions = 0
        sdb = d / "session" / "session.db"
        if sdb.is_file():
            try:
                with closing(sqlite3.connect(_sqlite_ro_uri(sdb), uri=True)) as conn:
                    sessions = conn.execute("SELECT COUNT(*) FROM SessionTable").fetchone()[0]
            except sqlite3.Error as e:
                _logger.detailed("api", f"[accounts] session.db 读取失败 "
                                        f"account={acc}: {e}")
        out.append({"wxid": acc, "sessions": sessions})
    return jsonify({"accounts": out})


@bp.get("/sessions")
def sessions():
    """轻量会话列表：只读 session.db（最新预览+排序时间），带进程内缓存。"""
    account = request.args.get("account", "")
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404

    sdb = acc / "session" / "session.db"
    contact_db = acc / "contact" / "contact.db"
    cache_key = str(acc)
    cache_sig = (_file_signature(sdb), _file_signature(contact_db))
    with _CACHE_LOCK:
        hit = _SESSION_CACHE.get(cache_key)
        if hit is not None and hit[0] == cache_sig:
            return jsonify({"account": account, "sessions": hit[1]})

    items = {}

    if sdb.is_file():
        with closing(sqlite3.connect(_sqlite_ro_uri(sdb), uri=True)) as conn:
            try:
                for un, summary, ts in conn.execute(
                        "SELECT username, summary, sort_timestamp FROM SessionTable"):
                    un = (un or "").strip()
                    summary = (summary or "").strip()
                    ts = ts or 0
                    if un and not _is_ghost_session(un, summary, ts):
                        items[un] = {"username": un, "summary": summary,
                                     "last_time": ts}
            except sqlite3.Error as e:
                # SessionTable 损坏 -> 尝试 Name2Id。这里没有摘要/时间，按幽灵会话规则不
                # 做空会话过滤，否则损坏库下会完全没有列表。
                _logger.warn("api", f"[sessions] SessionTable 读取失败，降级 Name2Id "
                                    f"account={account}: {e}")
                try:
                    for (un,) in conn.execute("SELECT user_name FROM Name2Id"):
                        if un and un not in items:
                            items[un] = {"username": un, "summary": "", "last_time": 0}
                except sqlite3.Error as e2:
                    _logger.warn("api", f"[sessions] Name2Id 降级也失败 account={account}: {e2}")

    if not items:
        _logger.warn("api", f"[sessions] session.db 无会话，降级扫描 message 分片 "
                            f"account={account}")
        for db in sorted((acc / "message").glob("*.db")):
            conn = sqlite3.connect(db)
            try:
                for (un,) in conn.execute("SELECT user_name FROM Name2Id"):
                    if un and un not in items:
                        items[un] = {"username": un, "summary": "", "last_time": 0}
            except sqlite3.Error as e:
                _logger.warn("api", f"[sessions] 分片 Name2Id 读取失败 account={account} "
                                    f"db={db.name}: {e}")
            finally:
                conn.close()

    try:
        # 会话列表只需要当前 items 的显示名与标志位，按需查询比全表读取 contact.db 快得多。
        names = _contact_names_for(acc, items.keys())
        meta = _contact_meta_for(acc, items.keys())
    except Exception as e:
        _log(f"[sessions] _contact_names_for 失败: {e}")
        names = {}
        meta = {}

    out = []
    for it in items.values():
        un = (it.get("username") or "").strip()
        if not un:
            continue
        display = (names.get(un) or un).strip()
        if not display:
            continue
        flag, verify_flag, alias = meta.get(un, (0, 0, ""))
        is_group = un.endswith("@chatroom")
        # 公众号/服务号：gh_ 前缀，或非群聊/非外部账号且带认证标记 + alias
        is_official = _is_official_account(un) or (
            not is_group and "@" not in un and verify_flag > 0 and bool(alias)
        )
        # 折叠的群聊：微信 4.x contact.flag 第 28 位（0x10000000）
        is_folded = bool(is_group and (flag & _FOLDED_CHATROOM_FLAG))
        out.append({
            "username": un, "display": display,
            "is_group": is_group,
            "is_official": is_official,
            "is_folded": is_folded,
            "kind": "official" if is_official else ("group" if is_group else "chat"),
            "preview": (it.get("summary") or "")[:60],
            "last_time": it.get("last_time", 0),
        })
    out.sort(key=lambda x: x["last_time"], reverse=True)
    out = _apply_session_plugins(out, account)
    with _CACHE_LOCK:
        _SESSION_CACHE[cache_key] = (cache_sig, out)
    _log(f"[sessions] 账号={account}, 返回 {len(out)} 个会话")
    return jsonify({"account": account, "sessions": out})


def _apply_session_plugins(sessions: list, account: str) -> list:
    """把插件层应用到会话列表（装饰器 + 过滤器）。无插件时原样返回。"""
    if not sessions or not _plugins.has_session_hooks():
        return sessions
    ctx = _plugins.chat_ctx(account, "", False)
    for s in sessions:
        _plugins.decorate_session(s, ctx, hot=False)
    return _plugins.filter_sessions(sessions, ctx)


TYPE_NAMES = {1: "文本消息", 3: "图片消息", 34: "语音消息", 42: "名片消息",
              43: "视频消息", 47: "动画表情", 48: "位置消息", 49: "链接/文件",
              50: "通话消息", 51: "状态消息", 57: "引用消息", 10000: "系统消息",
              10002: "系统消息"}


def _xml_text(s):
    """剥掉 CDATA 包装并清理转义。"""
    if s is None:
        return None
    # 修复：原替换串是控制字符 0x01，而不是捕获组引用 \1，导致所有 CDATA
    # 字段（链接标题、引用正文等）被一个不可见字符替换而丢失内容。
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S).strip()
    return s or None


def _parse_appmsg(text: str):
    """type 49/57 公共字段：title/url/des。"""
    def g(tag):
        return _xml_text(_tag_text(text, tag)) if _tag_text(text, tag) else None
    return g("title"), g("url"), g("des")


# 链接卡 url 由对端消息 XML 提供（type-49 appmsg），导出页 renderer.js 会直接当
# href 用。esc 只防属性越界、不防 scheme，javascript: 是合法 href → 点击即执行。
# 与 ui/common.js 的白名单保持同一条规则，源头过滤后插件/MCP 消费者一并受益。
_LINK_URL_RE = re.compile(r"^(?:https?:|/|\./|\.\./|#)", re.I)


def _safe_link_url(url):
    u = (url or "").strip()
    return u if u and _LINK_URL_RE.match(u) else None


def _parse_refer(text: str):
    """type 57 引用：refermsg → {displayname, content, ts}。

    修复（对照 docs/audit-siwx-issues-2026-10-03.md）：
    - D1：refermsg 定位容忍标签属性（<refermsg type="3"> 不再全盲）；
    - D7：refermsg 无 <content>/content 为空时置空串兜底，不再对 None 做
      re.search（真实库 182 条命中：此前 TypeError 使全量导出丢整会话、
      聊天页 500）；
    - D8：微信把嵌套 XML 以 HTML 实体形态存储，提取后必须 html.unescape，
      否则 quote.content 是 "&lt;title&gt;…" 字面量（真实库 7358 条 / 23%）；
    - D2/D3：删除 type="?3"? 宽松正则；被引用类型改按 refermsg 的 type
      字段全等给固定文案，未识别类型剥标签兜底，绝不把嵌套 XML 原文直出。
    """
    m = re.search(r"<refermsg(\s[^>]*)?>(.*?)</refermsg>", text or "", re.S)
    if not m:
        return None
    attrs, blk = m.group(1) or "", m.group(2)
    dn = _xml_text(html.unescape(_tag_text(blk, "displayname")))
    # D7：content 缺失/为空 → 空串（原实现对 None 做 re.search 直接崩溃）
    raw_content = _xml_text(html.unescape(_tag_text(blk, "content"))) or ""
    content = raw_content
    # 被引用内容本身是微信收藏笔记（type=24 / WeNote）：提取笔记正文与图片摘要，避免空 <title> 丢失原文
    if _is_recordinfo(raw_content) and (
        "<type>24</type>" in raw_content
        or bool(re.search(r'<appmsg\s[^>]*type="24"', raw_content))
        or 'htmlid="WeNote' in raw_content
    ):
        rec = _parse_recordinfo(raw_content)
        texts = [
            re.sub(r"\s+", " ", it.get("text") or "").strip()
            for it in rec.get("items") or []
            if it.get("kind") != "image" and (it.get("text") or "").strip()
        ]
        img_n = sum(1 for it in rec.get("items") or [] if it.get("kind") == "image")
        snippet = " ".join(texts) or _xml_text(html.unescape(_tag_text(raw_content, "des"))) or ""
        if img_n:
            snippet = f"{snippet} [图片]" if img_n == 1 else f"{snippet} [图片×{img_n}]"
        content = f"[微信笔记] {snippet.strip()}".strip()
    else:
        # 被引用内容本身可能是 XML（图片/链接卡片）→ 优先取其 <title> 作可读文本
        inner = re.search(r"<title>(.*?)</title>", raw_content, re.S)
        if inner:
            content = _xml_text(inner.group(1)) or ""
    if not content.strip():
        content = _refer_type_label(attrs, blk) or ""
    elif re.match(r"<[a-zA-Z/?!]", content.lstrip()):
        # 无 <title> 可提取的嵌套 XML（视频/表情/未识别卡片）→ 不透传原文
        content = _refer_type_label(attrs, blk) or (
            re.sub(r"<[^>]+>", " ", content).strip() or "[引用]")
    try:
        ts = int((_tag_text(blk, "createtime") or "").strip() or 0)
    except ValueError:
        ts = 0
    return {"displayname": dn, "content": content[:500], "ts": ts}


def _refer_type_label(attrs: str, blk: str):
    """按 refermsg 的 type 字段全等判定被引用类型 → 固定文案（D2/D3）。

    先取标签属性 type="N"，缺失时回退内层 <type>N</type>；均缺失返回 None。"""
    tm = re.search(r'type\s*=\s*"(\d+)"', attrs)
    if not tm:
        tm = re.search(r"<type>\s*(\d+)\s*</type>", blk)
    return REFER_TYPE_LABELS.get(int(tm.group(1))) if tm else None


def _safe_parse_refer(text: str):
    """_parse_refer 的兜底包装：解析异常只丢弃该条引用并打详细日志，
    绝不让单条坏消息把整个会话的导出/聊天页拖垮（D7 调用点加固）。"""
    try:
        return _parse_refer(text)
    except Exception as e:
        _logger.detailed("parse",
                         f"[refer] 引用解析异常已兜底: {type(e).__name__}: {e}; "
                         f"raw={str(text)[:300]!r}")
        return None


def _iter_dataitem_blocks(text: str):
    """按嵌套深度切分 <dataitem> 块（issue #31）。

    合并转发的 datatype=17 条目内部可以再嵌一层 <recordinfo>/<dataitem>，
    原来的非贪婪正则 ``<dataitem…>(.*?)</dataitem>`` 会截断在外层块的
    第一个内层闭合标签上，导致外层条目的字段串成内层内容。这里用配平
    扫描：只有深度归零才算一个完整块。
    产出 (开标签, 块内文本)。
    """
    token_re = re.compile(r"<dataitem\b[^>]*>|</dataitem>", re.S)
    pos = 0
    while True:
        m = token_re.search(text or "", pos)
        if not m or m.group(0).startswith("</"):
            return
        depth = 1
        i = m.end()
        while depth:
            t = token_re.search(text, i)
            if not t:
                return
            depth += -1 if t.group(0).startswith("</") else 1
            i = t.end()
        yield m.group(0), text[m.end():t.start()]
        pos = i


def _parse_recordinfo(text: str, resolve_many=None, _depth: int = 0,
                      rec_id: str = "", rec_inventory: dict | None = None,
                      rec_chat: str = "", rec_ts: int = 0) -> dict:
    """appmsg type=19 合并转发与 type=24 微信收藏笔记热解析（D5）。

    除普通合并转发外，完整支持微信收藏笔记（WeNote）与微信 4.x Rec 本地缓存：
    - 识别 <type>24</type> 或 htmlid="WeNote*"，空标题自动显示「微信笔记」；
    - 过滤内部排版元数据 WeNoteHtmlFile（*.htm），不再向用户露出乱码文件名；
    - 保留每条 <dataitem> 在 <datalist> 中的 0-based 原始序号 recIdx，精准对齐
      msg/attach/{md5(chat)}/{YYYY-MM}/Rec/{rec_id}/{Img,V,F}/ 磁盘文件；
    - 去重键纳入 dataid / fromnewmsgid / 原始时间 / 大小，避免连发多条同发送者
      视频或图片在 sourcetime 为字符串（ts=0）时被误吞；
    - 直接从 <dataitem> 提取 <fullmd5>/<thumbfullmd5>、<duration>/<datasize> 供
      前端展示视频封面、时长、体积并直连播放/下载。
    返回 {"title": str, "count": int, "items": [item...], "is_note": bool}。
    """
    is_note = bool(
        "<type>24</type>" in (text or "")
        or re.search(r'<appmsg\s[^>]*type="24"', text or "")
        or 'htmlid="WeNote' in (text or "")
    )
    title = _xml_text(html.unescape(_tag_text(text, "title"))) or ("微信笔记" if is_note else "聊天记录")
    inv = rec_inventory if (_depth == 0 and isinstance(rec_inventory, dict)) else None
    inv_imgs = inv.get("images", set()) if inv else set()
    inv_vids = inv.get("videos", set()) if inv else set()
    inv_files = inv.get("files", {}) if inv else {}

    items = []
    for raw_idx, (open_tag, blk) in enumerate(_iter_dataitem_blocks(text or "")):
        dtm = re.search(r'datatype="(\d+)"', open_tag)
        dtype = dtm.group(1) if dtm else ""
        didm = re.search(r'dataid="([^"]*)"', open_tag)
        dataid = didm.group(1).strip() if didm else ""
        hidm = re.search(r'htmlid="([^"]*)"', open_tag)
        htmlid = hidm.group(1).strip() if hidm else ""
        dtitle_raw = _xml_text(html.unescape(_tag_text(blk, "datatitle"))) or ""
        # 微信收藏笔记内嵌的 WeNoteHtmlFile (*.htm) 仅是内部排版描述文件，跳过不展示
        if is_note and (
            htmlid == "WeNoteHtmlFile"
            or (dtype == "8" and dtitle_raw.lower().endswith(".htm"))
        ):
            continue
        sender = _xml_text(html.unescape(_tag_text(blk, "sourcename"))) or ""
        raw_st = (_tag_text(blk, "sourcetime") or "").strip()
        time_s = ""
        try:
            ts = int(raw_st or 0)
        except ValueError:
            ts = 0
            # 字符串形态且被 HTML 实体转义（"2026-02-03&#x20;11:14:46"），
            # 还有 12 小时制（"2026-09-04 05:33 PM"）→ 统一归一为 24h 显示
            raw_t = html.unescape(raw_st)
            m_t = re.match(r"\s*(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})"
                           r"(?::\d{2})?\s*([AaPp]\.?[Mm]\.?)?", raw_t)
            if m_t:
                y, mo, d, h, mi, ampm = m_t.groups()
                h = int(h)
                if ampm and ampm[0] in "Pp":
                    h = h % 12 + 12
                time_s = f"{y}-{int(mo):02d}-{int(d):02d} {h:02d}:{mi}"
        desc = _xml_text(html.unescape(_tag_text(blk, "datadesc"))) or ""
        dtitle = dtitle_raw
        if not desc and not dtitle:
            # 少数版本只落 sourcedesc（文本子消息）
            desc = _xml_text(html.unescape(_tag_text(blk, "sourcedesc"))) or ""
        kind = RECORD_DATATYPE_KINDS.get(dtype, "other")
        # 嵌套合并转发（datatype=17 内含下一层 recordinfo）：先解析，再从
        # 外层块里剥掉——否则内层的 datadesc 会冒领外层条目的文本
        nested = None
        if kind == "record" and _depth < 3 and "<recordinfo>" in blk:
            nested = _parse_recordinfo(blk, resolve_many, _depth + 1)
            if not nested.get("items"):
                nested = None
            else:
                blk = re.sub(r"<recordinfo>.*</recordinfo>", "", blk, flags=re.S)
                desc = _xml_text(html.unescape(_tag_text(blk, "datadesc"))) or ""
                dtitle = _xml_text(html.unescape(_tag_text(blk, "datatitle"))) or ""

        src_id = _tag_text(blk, "fromnewmsgid").strip()
        dur_s = (_tag_text(blk, "duration") or "").strip()
        dsize_s = (_tag_text(blk, "datasize") or _tag_text(blk, "filesize") or "").strip()
        dfmt = (_tag_text(blk, "datafmt") or "").strip().lower()

        key = (dtype, sender, ts, raw_st, desc, dtitle, dataid, src_id, dsize_s, dur_s)
        # 仅折叠紧邻的完全重复（防解析瑕疵双计）；不同 dataid / fromnewmsgid 绝不误吞
        if items and items[-1]["_key"] == key:
            continue
        body = (desc or dtitle or (nested["title"] if nested else "")
                or RECORD_DATATYPE_LABELS.get(dtype, "[消息]"))
        text_cap = 4000 if (is_note and kind == "text") else 200
        item = {"sender": sender, "ts": ts, "time": time_s,
                "text": body[:text_cap], "datatype": dtype, "kind": kind}
        if _depth == 0:
            item["recIdx"] = raw_idx
        if dtitle:
            item["title"] = dtitle[:200]
        if htmlid:
            item["_htmlid"] = htmlid
        # 直接从 dataitem XML 提取内容 MD5 / 缩略图 MD5（支持微信收藏笔记与跨群转发图片）
        if kind in ("image", "video", "emoji"):
            fmd5 = (_tag_text(blk, "fullmd5") or "").strip().lower()
            tmd5 = (_tag_text(blk, "thumbfullmd5") or "").strip().lower()
            if len(fmd5) == 32 and re.fullmatch(r"[0-9a-f]{32}", fmd5):
                item["md5"] = fmd5
                if len(tmd5) == 32 and re.fullmatch(r"[0-9a-f]{32}", tmd5) and tmd5 != fmd5:
                    item["thumbMd5"] = tmd5
            elif len(tmd5) == 32 and re.fullmatch(r"[0-9a-f]{32}", tmd5):
                item["md5"] = tmd5
        if kind == "video":
            vmeta = {}
            if dur_s.isdigit() and int(dur_s) > 0:
                vmeta["duration"] = int(dur_s)
            if dsize_s.isdigit() and int(dsize_s) > 0:
                vmeta["size"] = int(dsize_s)
            if vmeta:
                item["video"] = vmeta
        elif kind == "file":
            fmeta = {}
            if dsize_s.isdigit() and int(dsize_s) > 0:
                fmeta["size"] = int(dsize_s)
            if dfmt:
                fmeta["ext"] = dfmt[:16]
            if fmeta:
                item["file"] = fmeta

        # 绑定微信 4.x Rec 目录本地缓存标记（图片/视频封面、明文 MP4、明文文件）
        if _depth == 0 and rec_id:
            if raw_idx in inv_imgs:
                item["hasRecImg"] = True
            if kind == "video":
                item["videoCached"] = raw_idx in inv_vids
            if raw_idx in inv_files:
                item["recFileName"] = inv_files[raw_idx]

        # 指回原始消息的引用（issue #31：图片/文件归属）
        if src_id.isdigit():
            item["srcMsgId"] = int(src_id)
        src_lid = _tag_text(blk, "srcMsgLocalid").strip()
        if src_lid.isdigit():
            item["srcLocalId"] = int(src_lid)
        src_ts = _tag_text(blk, "srcMsgCreateTime").strip()
        if src_ts.isdigit():
            item["srcCreateTime"] = int(src_ts)
        if nested is not None:
            item["record"] = nested
        items.append({**item, "_key": key})

    # 用原始消息补全 md5 / 原文（一次批量查询，避免逐条开库）
    if resolve_many is not None and items:
        ids = [it["srcMsgId"] for it in items if it.get("srcMsgId")]
        if ids:
            resolved = resolve_many(ids) or {}
            for it in items:
                r = resolved.get(it.get("srcMsgId"))
                if not r:
                    continue
                it["resolved"] = True
                if r.get("md5"):
                    it["md5"] = r["md5"]
                if r.get("bubbleMd5"):
                    it["bubbleMd5"] = r["bubbleMd5"]
                if r.get("video"):
                    # 合并转发子项里的视频：原始消息行的视频元数据直传
                    it["video"] = r["video"]
                if r.get("text"):
                    it["resolvedText"] = r["text"][:200]
                if r.get("type") is not None:
                    it["resolvedType"] = r["type"]
                # 媒体定位用原始消息的 local_id/create_time（attach 目录依赖）
                it["srcLocalId"] = r.get("localId") or it.get("srcLocalId")
                it["srcCreateTime"] = r.get("ts") or it.get("srcCreateTime")
                # 原始消息所在的会话（跨会话转发时 attach 目录按它算）
                if r.get("chat"):
                    it["srcChat"] = r["chat"]

    # 微信收藏笔记的整段文本（htmlid="-1"）在 XML 中常排在图片之后，重排至前更符合阅读顺序
    if is_note and len(items) > 1:
        lead_texts = [it for it in items if it.get("_htmlid") == "-1" and it.get("kind") == "text"]
        if lead_texts and len(lead_texts) < len(items):
            others = [it for it in items if it not in lead_texts]
            items = lead_texts + others

    for it in items:
        it.pop("_key", None)
        it.pop("_htmlid", None)
    if not items:
        # 服务器端形态：<des> 是预览摘要
        des = _xml_text(html.unescape(_tag_text(text, "des"))) or ""
        if is_note and des.strip():
            items.append({"sender": "", "ts": 0, "time": "",
                          "text": des.strip()[:4000], "datatype": "1",
                          "kind": "text"})
        else:
            for line in des.splitlines():
                line = line.strip()
                if not line:
                    continue
                m_c = re.match(r"^(.{1,40}?)[:：]\s*(.+)$", line, re.S)
                if m_c:
                    items.append({"sender": m_c.group(1), "ts": 0, "time": "",
                                  "text": m_c.group(2)[:200], "datatype": "1",
                                  "kind": "text"})
                else:
                    items.append({"sender": "", "ts": 0, "time": "",
                                  "text": line[:200], "datatype": "1",
                                  "kind": "text"})
    out = {"title": title, "count": len(items), "items": items}
    if is_note:
        out["is_note"] = True
    if _depth == 0 and rec_id:
        out["recId"] = rec_id
        if rec_chat:
            out["recChat"] = rec_chat
        if rec_ts:
            out["recTs"] = int(rec_ts)
    return out


_RECORD_IDX_CACHE: dict = {}
_RECORD_IDX_LOCK = threading.Lock()
_RECORD_IDX_MAX_ROWS = 400_000


def _chats_by_md5(acc: Path) -> dict:
    """md5(会话 username) → username（合并转发跨会话回查用）。"""
    out = {}
    sdb = Path(acc) / "session" / "session.db"
    if not sdb.is_file():
        return out
    try:
        with closing(sqlite3.connect(sdb)) as conn:
            for (un,) in conn.execute("SELECT username FROM SessionTable"):
                un = (un or "").strip()
                if un:
                    out[hashlib.md5(un.encode()).hexdigest()] = un
    except sqlite3.Error as e:
        _logger.detailed("parse", f"[record] 会话表读取失败: {e}")
    return out


def _record_id_index(acc: Path) -> dict:
    """server_id → (db_path, 会话 username) 的全账号索引（带签名缓存）。

    合并转发子项的原始消息大多不在当前会话里（真实库实测 1000/1392 跨会话），
    只查当前会话会漏掉绝大部分图片。索引只存 server_id 与定位信息，不加载
    正文；一次导出只建一次（约 4s / 10 万条），之后按目录签名命中缓存。
    超过 _RECORD_IDX_MAX_ROWS 时返回空 dict，调用方回退到同会话回查。
    """
    key = str(Path(acc).resolve())
    sig = _dir_signature(Path(acc) / "message")
    with _RECORD_IDX_LOCK:
        hit = _RECORD_IDX_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    idx = {}
    total = 0
    chat_by_md5 = _chats_by_md5(acc)
    for table, dbs in shard_index(Path(acc) / "message").items():
        chat = chat_by_md5.get(table[4:])
        if not chat:
            continue
        for db in dbs:
            try:
                with closing(sqlite3.connect(db)) as conn:
                    for (sid,) in conn.execute(
                            f'SELECT server_id FROM [{table}] WHERE server_id>0'):
                        idx[int(sid)] = (str(db), chat)
                        total += 1
                        if total > _RECORD_IDX_MAX_ROWS:
                            _logger.warn("parse", "[record] 消息量超过跨会话索引上限，"
                                                  "回退到同会话回查")
                            with _RECORD_IDX_LOCK:
                                _RECORD_IDX_CACHE[key] = (sig, {})
                            return {}
            except sqlite3.Error:
                continue
    with _RECORD_IDX_LOCK:
        _RECORD_IDX_CACHE[key] = (sig, idx)
    return idx


def make_record_resolver(acc: Path, chat: str):
    """构造合并转发子项的原始消息解析器（issue #31）。

    返回 ``resolve_many(ids) -> {server_id: {...}}``：按 ``server_id`` 批量
    回查原始消息，取出类型/原文/媒体 md5 以及原始消息所在的会话（``chat``）。
    子消息的 ``fromnewmsgid`` 指向的就是原始消息的 server_id——命中后图片
    即可用正常媒体链路（attach/Bubble/Thumb）导出，而不是只剩 "[图片]" 占位。

    跨会话是常态（真实库 1000/1392），优先用全账号 server_id 索引；索引
    不可用（超大账号）时退回只查当前会话。未命中（原始消息已删除/不在本
    账号）时不返回条目，调用方保留占位文案——这是数据本身的边界，不编造。
    """
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    cache: dict = {}

    def _fetch(db: str, tbl: str, ids: list) -> dict:
        out = {}
        with closing(sqlite3.connect(db)) as conn:
            for start in range(0, len(ids), 900):  # SQLite 变量上限内
                chunk = ids[start:start + 900]
                q = (f"SELECT server_id, local_id, create_time, local_type, "
                     f"message_content, packed_info_data FROM [{tbl}] "
                     f"WHERE server_id IN ({','.join('?' * len(chunk))})")
                for sid, lid, ts, ltype, content, packed in conn.execute(q, chunk):
                    t = (ltype or 0) & 0xFFFF
                    raw = _decode_content(content)
                    # 群聊原文带 "wxid:\n" 前缀，展示层不需要
                    m = SENDER_PREFIX_RE.match(raw[:100]) if raw else None
                    body = raw[m.end():] if m else raw
                    md5, bubble, _v, _s, _vm = enrich_message_row(t, raw, packed)
                    out[int(sid)] = {"localId": lid, "ts": ts or 0, "type": t,
                                     "text": body, "md5": md5, "bubbleMd5": bubble,
                                     "video": _vm}
        return out

    def resolve_many(ids) -> dict:
        want = [int(i) for i in ids if i]
        todo = [i for i in want if i not in cache]
        if todo:
            idx = _record_id_index(acc)
            if idx:
                groups: dict = {}
                for sid in todo:
                    hit = idx.get(sid)
                    if hit:
                        groups.setdefault(hit, []).append(sid)
                for (db, chat_orig), sids in groups.items():
                    tbl = "Msg_" + hashlib.md5(chat_orig.encode()).hexdigest()
                    try:
                        for sid, rec in _fetch(db, tbl, sids).items():
                            rec["chat"] = chat_orig
                            cache[sid] = rec
                    except sqlite3.Error as e:
                        _logger.detailed("parse", f"[record] 跨会话回查失败 "
                                                  f"db={Path(db).name}: {e}")
                todo = [i for i in todo if i not in cache]
            else:
                # 回退：只查当前会话
                for db in shards_for(acc, chat):
                    try:
                        for sid, rec in _fetch(str(db), table, todo).items():
                            rec["chat"] = chat
                            cache[sid] = rec
                    except sqlite3.Error as e:
                        _logger.detailed("parse", f"[record] 同会话回查失败 "
                                                  f"db={Path(db).name}: {e}")
                    todo = [i for i in todo if i not in cache]
                    if not todo:
                        break
            for i in todo:  # 查不到也缓存，避免同一次导出反复扫库
                cache[i] = None
        return {i: cache[i] for i in want if cache.get(i)}

    return resolve_many


def _parse_finder_feed(text: str):
    """appmsg type=51 视频号卡片：提取客户端展示所需的展示信息。

    PC 微信对这类消息只落了占位 title（"当前版本不支持展示该内容…"），
    真正的展示数据在 <finderFeed>：作者昵称/头像、视频描述、封面图、时长。
    播放不强求（无稳定的复现链接，scheme 无公开格式），只还原"客户端里
    能看到的信息"。coverUrl/thumbUrl 与 avatar 都是腾讯 CDN 公网直链。
    """
    if not text or "<finderFeed>" not in text:
        return None

    def _tag(tag):
        # 开标签名必须止于空白或 `>`，且不能自闭合：`<nickname[^>]*>` 会把
        # `<nicknameFlag/>`、带属性自闭合的 `<nickname … />`（findernamecard
        # 名片形态实测存在）误当开标签，捕获组一路吞到 <finderFeed> 深处
        # 真正的 </nickname>，整段 XML 进入展示字段（昵称位显示裸 XML）。
        m = re.search(rf"<{tag}(?:\s[^>]*?)?(?<!/)>(.*?)</{tag}>", text, re.S)
        if not m:
            return None
        # 字段常带 CDATA 包装（实测同一会话两种形态并存），先剥壳再转义
        return html.unescape(_xml_text(m.group(1)) or "")

    def _int(tag):
        v = _tag(tag)
        try:
            n = int(v)
        except (TypeError, ValueError):
            return None
        return n if n > 0 else None      # duration=-1 表示直播/无效

    nickname = _tag("nickname")
    desc = (_tag("desc") or "").strip()
    cover = _tag("coverUrl") or _tag("thumbUrl")
    if not (nickname or desc or cover):
        return None
    return {
        "nickname": nickname or "",
        "desc": desc,
        "avatar": _tag("avatar") or "",
        "cover": cover or "",
        "duration": _int("duration"),
        "mediaCount": _int("mediaCount"),
        "nonce": _tag("objectNonceId") or "",
    }


def parse_quote_or_link(t: int, text: str, local_id=None, ts=None,
                        resolve_many=None, packed=None, account: str = "",
                        chat: str = ""):
    """type 57 / 49 的引用与链接卡统一分流（公共函数）。

    build_messages / messages / export_stream._enrich_row 三处原先逐字重复
    同一段 md5/49-57 门控与引用分流逻辑，改类型判定必须三处同步——现收敛
    到这里。返回 (quote, link, record, channels)。

    local_id / ts 为可选定位上下文（审计 §4.3）：解析"无异常但返回 None"
    的兜底分支（即前端出现 [引用]/[链接] 文案的场景）会带这两个字段记
    detailed 日志；解析**异常**路径已由 _safe_parse_refer 记录，不重复埋点。

    resolve_many: 合并转发子项的原始消息解析器（issue #31），签名见
    make_record_resolver；不传则子项只有占位文案。
    """
    def _raw_head(s: str) -> str:
        # 正文只记 hex 头 + 长度（_FILE_LOG 存未脱敏原文，绝不透传正文）
        return (s or "").encode("utf-8", "replace")[:16].hex()

    quote = link = record = channels = None
    if t == 57:
        quote = _safe_parse_refer(text)
        if quote is None:
            # ring=False：逐条埋点只进文件轨，防大导出冲掉日志页环形缓冲
            _logger.detailed("parse", f"[quote] t=57 未匹配到 refermsg（将显示 [引用]）"
                                      f"local_id={local_id} ts={ts} "
                                      f"raw_len={len(text or '')} raw_head={_raw_head(text)}",
                             ring=False)
    elif t == 49:
        if has_refermsg(text):
            quote = _safe_parse_refer(text)
            if quote is None:
                _logger.detailed("parse", f"[quote] t=49 refermsg 解析为空（将显示 [引用]）"
                                          f"local_id={local_id} ts={ts} "
                                          f"raw_len={len(text or '')} raw_head={_raw_head(text)}",
                                 ring=False)
        elif _is_recordinfo(text):
            rec_id = media.extract_rec_dir_id(packed)
            rec_inv = None
            if rec_id and account and chat:
                rec_inv = media.inspect_rec_inventory(account, chat, rec_id, ts=ts or 0)
            record = _parse_recordinfo(
                text, resolve_many,
                rec_id=rec_id, rec_inventory=rec_inv,
                rec_chat=chat, rec_ts=ts or 0,
            )
        elif "<finderFeed>" in text:
            # 视频号卡片：占位 title/url（升级提示页）没有展示价值，不生成链接卡
            channels = _parse_finder_feed(text)
        else:
            title, url, des = _parse_appmsg(text)
            safe_url = _safe_link_url(url)
            if safe_url and safe_url != url:
                _logger.detailed("parse", f"[link] t=49 url 非白名单协议已丢弃 "
                                          f"local_id={local_id} ts={ts}",
                                 ring=False)
            if title or safe_url:
                link = {"title": title or "链接", "url": safe_url, "desc": des}
            else:
                _logger.detailed("parse", f"[link] t=49 无 title/url（将显示 [链接]）"
                                          f"local_id={local_id} ts={ts} "
                                          f"raw_len={len(text or '')} raw_head={_raw_head(text)}",
                                 ring=False)
    return quote, link, record, channels


def _parse_video_meta(text: str):
    """type 43 视频：从 <videomsg> 采集播放时长/体积，供前端角标与导出。

    属性形如 playlength="152"（秒）、length="4085923"（字节）；转发场景标签
    可多行，必须 re.S。两属性全缺（某些系统转发的空壳）返回 None。
    """
    if not text or "<videomsg" not in text:
        return None
    m = re.search(r"<videomsg\b[^>]*>", text, re.S)
    if not m:
        return None
    tag = m.group(0)

    def _int(attr: str):
        v = re.search(rf'\b{attr}\s*=\s*"(\d+)"', tag)
        return int(v.group(1)) if v else None

    dur = _int("playlength")
    size = _int("length")
    if dur is None and size is None:
        return None
    return {"duration": dur, "size": size}


def _parse_emoji_meta(text: str):
    """type 47 动画表情：从消息 XML 提取 CDN 直链与尺寸。

    本地 Emoticon 缓存是微信私有封装（非 V2 容器、无已知图像签名，实测 83 个
    全部解不开），而 XML 的 cdnurl 指向的 CDN 资源是明文 GIF/PNG（实测验证，
    aeskey 只用于 encrypturl 加密变体），所以表情包渲染走 CDN 下载。
    属性形如 `cdnurl = "..."` / `aeskey= "..."`，等号两侧空格不固定。
    """
    if not text or "<emoji" not in text:
        return None
    m = re.search(r'cdnurl\s*=\s*"([^"]+)"', text)
    if not m or not m.group(1):
        return None
    meta = {"url": m.group(1).replace("&amp;", "&")}
    for attr, key in (("width", "w"), ("height", "h")):
        sm = re.search(rf'{attr}\s*=\s*"(\d+)"', text)
        if sm:
            meta[key] = int(sm.group(1))
    return meta


def enrich_message_row(t: int, text: str, packed):
    """md5 / 气泡 md5 / 语音元数据 / 表情包元数据 / 视频元数据采集（原三处逐字重复逻辑收敛于此）。"""
    md5 = media.extract_md5_from_xml(text) if t in (3, 47) else None
    voice_meta = voice.parse_voice_meta(text) if t == 34 else None
    sticker = _parse_emoji_meta(text) if t == 47 else None
    video_meta = _parse_video_meta(text) if t == 43 else None
    bubble_md5 = None
    if t in (3, 47) and packed:
        m2 = re.search(rb"[0-9a-f]{32}", bytes(packed))
        bubble_md5 = m2.group().decode() if m2 else None
    if t == 43:
        # 4.x 视频的消息→文件关联键，优先级按实机命中率定：
        # ① packed_info_data 的 protobuf field 8（"\x42\x20"+32hex）——真库
        #    实测磁盘文件名跟的是它（155 个 mp4 里命中 9 个）；
        # ② field8 形态缺席时退 packed 首枚 32hex；
        # ③ XML <videomsg md5=...> 属性——实测与磁盘文件名不是同一个 md5
        #    （同一批消息 0 命中），仅作为上两种都缺时的兜底。
        # 与文件内容 md5 也无关（实测 5/5 均不同）。
        md5 = None
        if packed:
            pk = bytes(packed)
            m2 = re.search(rb"\x42\x20([0-9a-f]{32})", pk)
            if m2:
                md5 = m2.group(1).decode()
            else:
                m3 = re.search(rb"[0-9a-f]{32}", pk)
                md5 = m3.group().decode() if m3 else None
        if not md5:
            md5 = media.extract_md5_from_xml(text)
    return md5, bubble_md5, voice_meta, sticker, video_meta


def message_kind(t: int, quote, link, channels=None, record=None) -> str:
    """按类型与解析结果定 kind（原三处重复逻辑收敛于此）。"""
    if t == 57 or (t == 49 and quote):
        return "quote"
    if t == 49 and channels:
        return "channels"
    if t == 49 and record:
        # issue #31：合并转发单列一类，前端可单独筛选/渲染子消息
        return "record"
    if t == 49 and link and link.get("url"):
        return "link"
    return KIND_MAP.get(t, "text")


def build_messages(acc: Path, chat: str, start_ts=None, end_ts=None,
                   account: str = None):
    """读取一个会话的全部消息并富化。

    生产调用方只有 MCP（mcp_server.tool_get_messages / tool_search_messages）；
    导出走 export_stream.message_stream，API /messages 是端点内联查询
    （原 docstring 的"导出与 API 共用"是过时描述，审计核查 B1 已更正）。

    account: 数据库归属账号（wxid），用于判定 is_me；None 时从 acc 推断。
    返回 dict 列表，字段同时服务前端（id/ts/kind/...）与导出（CipherTalk 风格）。
    """
    account = account or acc.name
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    # 合并转发子项 → 原始消息（issue #31）；惰性连接，只有遇到记录消息才查库
    resolve_many = make_record_resolver(acc, chat)

    rows = []
    # 用分片索引直接定位分片，避免每个会话都把十几个库全打开查一遍
    for db in shards_for(acc, chat):
        conn = sqlite3.connect(db)
        try:
            smap = _sender_map(conn)
            for r in conn.execute(
                    f"SELECT local_id, server_id, local_type, create_time, "
                    f"origin_source, real_sender_id, message_content, "
                    f"packed_info_data FROM [{table}] ORDER BY create_time"):
                rows.append(r + (smap,))
        except sqlite3.Error as e:
            # 生产调用方只有 MCP：该分片 0 条消息 → MCP 工具结果缺段（数据完整性）
            _logger.error("api", f"[build] 表查询失败 chat={chat} db={db.name}: {e}")
        finally:
            conn.close()

    rows.sort(key=lambda r: (r[3] or 0, r[0] or 0))
    msgs = []
    for local_id, server_id, ltype, ts, origin, rsid, content, packed, smap in rows:
        if start_ts and (ts or 0) < start_ts:
            continue
        if end_ts and (ts or 0) > end_ts:
            continue
        text = _decode_content(content)
        raw_text = text
        sender_wxid = ""
        m = SENDER_PREFIX_RE.match(text[:100]) if text else None
        if m and (m.group(1).startswith("wxid_") or m.group(1).startswith("gh_")
                  or m.group(1).endswith("@chatroom")):
            sender_wxid = m.group(1)
            text = text[m.end():]
        if not sender_wxid and rsid:
            sender_wxid = smap.get(int(rsid), "")
        if not is_group:
            if sender_wxid and sender_wxid != chat:
                pass
            elif origin == 1:
                sender_wxid = my_base
            else:
                sender_wxid = chat
        if is_group and not sender_wxid and origin == 1:
            sender_wxid = my_base
        is_me = sender_wxid in self_ids
        # 本人发送者归一到展示用 wxid：设备后缀变体不在联系人表，
        # 不归一的话 sender_name/头像落不到本人身上
        if is_me and sender_wxid != my_base and sender_wxid not in names \
                and my_base in names:
            sender_wxid = my_base
        if is_group and not is_me and sender_wxid == chat:
            sender_wxid = ""

        t = ltype & 0xFFFF
        md5, bubble_md5, voice_meta, sticker, video_meta = enrich_message_row(t, text, packed)

        quote, link, record, channels = parse_quote_or_link(
            t, text, local_id=local_id, ts=ts, resolve_many=resolve_many)
        kind = message_kind(t, quote, link, channels, record)

        msgs.append({
            # 前端形状
            "id": local_id,
            "ts": ts or 0,
            "type": t,
            "kind": kind,
            "sender_wxid": sender_wxid,
            "sender_name": names.get(sender_wxid, sender_wxid) if sender_wxid
            else (names.get(chat, chat) if not is_group else ""),
            "is_me": bool(is_me),
            "md5": md5,
            "bubble_md5": bubble_md5,
            "voice": voice_meta,
            "video": video_meta,
            "sticker": sticker,
            "channels": channels,
            "quote": quote,
            "link": link,
            "record": record,
            "text": _fmt(ltype, text) if t != 1 else text,
            # 导出形状（CipherTalk 风格）
            "localId": local_id,
            "platformMessageId": str(server_id or ""),
            "createTime": ts or 0,
            "localType": t,
            "typeName": TYPE_NAMES.get(t, f"类型{t}"),
            "rawContent": raw_text,
            "content": _fmt(ltype, text) if t != 1 else text,
            "isSend": 1 if is_me else 0,
            "senderUsername": sender_wxid or chat,
            "senderDisplayName": names.get(sender_wxid, sender_wxid) if sender_wxid
            else (names.get(chat, chat) if not is_group else chat),
        })
    return msgs


def _estimate_rows_bytes(rows) -> int:
    """估算解码行列表的常驻内存（P3-13 字节预算用）。

    行形状: (ts, local_id, server_id, local_type, origin, rsid, text, packed, smap)。
    text 是 Python str（中文按 2 字节/字符估算，另加对象头），packed 是 bytes
    （长度即主体占用），其余字段按固定开销计。只求量级正确，不做精确测量。
    """
    total = 0
    for r in rows:
        total += _ROW_OVERHEAD_BYTES
        text = r[6] if len(r) > 6 else None
        packed = r[7] if len(r) > 7 else None
        if isinstance(text, str) and text:
            total += len(text) * 2 + 64
        if isinstance(packed, (bytes, bytearray)) and packed:
            total += len(packed)
    return total


def _cache_put(sig, entry, size: int) -> None:
    """插入解码缓存条目并维持分片数 + 字节预算（P3-13/P1-8；调用方不持锁）。

    entry 是全文行列表或 _TextOnlyShard，size 由调用方按各自口径估算。
    """
    global _DECODED_CACHE_BYTES
    with _DECODED_CACHE_LOCK:
        if _DECODED_CACHE.pop(sig, None) is not None:
            # 同签名替换：先扣掉旧占用再加新占用
            _DECODED_CACHE_BYTES -= _DECODED_CACHE_SIZES.pop(sig, 0)
        _DECODED_CACHE[sig] = entry
        _DECODED_CACHE_SIZES[sig] = size
        _DECODED_CACHE_BYTES += size
        while _DECODED_CACHE and (
                len(_DECODED_CACHE) > _DECODED_CACHE_MAX_SHARDS
                or _DECODED_CACHE_BYTES > _DECODED_CACHE_MAX_BYTES):
            # 按 LRU 淘汰并扣减；单条就超预算时连它自己也会被淘汰（缓存为空）
            old_sig, _old_rows = _DECODED_CACHE.popitem(last=False)
            _DECODED_CACHE_BYTES -= _DECODED_CACHE_SIZES.pop(old_sig, 0)
        if _DECODED_CACHE_BYTES < 0:      # 防御：计数永不为负
            _DECODED_CACHE_BYTES = 0


def _decoded_cache_put(sig, rows) -> None:
    """插入全文解码缓存并维持分片数 + 字节预算（P3-13；调用方不持锁）。"""
    _cache_put(sig, rows, _estimate_rows_bytes(rows))


def _estimate_textonly_bytes(rows, lows) -> int:
    """降级条目（_TextOnlyShard）的估算口径：文本列 + 小写列 + 行开销。

    小写列是纯增量内存（约等于文本列再翻一倍）；换来的收益是每次搜索
    不再对每行分配一个新 lower() 串。降级路径本身省掉了 packed 大头，
    加上小写列后仍远小于整分片全文缓存。
    """
    total = _ROW_OVERHEAD_BYTES * len(rows) + 64      # +64: lows 列表对象本身
    for r, low in zip(rows, lows):
        text = r[6] if len(r) > 6 else None
        if isinstance(text, str) and text:
            total += len(text) * 2 + 64
        if isinstance(low, str) and low:
            total += len(low) * 2 + 64
    return total


def _decoded_cache_put_textonly(sig, rows, lows) -> None:
    """插入降级缓存条目（P1-8；调用方不持锁）。

    若连文本列 + 小写列都超预算，_cache_put 会把它自身淘汰（缓存为空），
    搜索退化为每次全量解码——这与旧版行为一致，是预算硬闸的既定代价。
    """
    _cache_put(sig, _TextOnlyShard(rows, lows),
               _estimate_textonly_bytes(rows, lows))


def _decoded_shard(db: Path, table: str):
    """分片解码缓存：文本行按 (库, 文件签名+版本, 表名) 缓存，搜索零重复解码。

    message_content 可能是 zstd 压缩 BLOB，SQL LIKE 对压缩行完全失明，
    关键词匹配必须在 Python 层解码后做；把逐行解码的成本摊到第一次
    查询，之后同分片的搜索/翻页是纯内存扫描。有界 LRU 防大库吃穿内存。
    行形状: (ts, local_id, server_id, local_type, origin, rsid, text, packed, smap)。
    local_type 保留原始完整值（复合 49 的高 16 位 subtype 不能丢），
    类型判定时再由 _enrich_chat_row / 筛选路径取低 16 位基本类型。

    返回 ("full", rows, None) 或 ("textonly", rows, lows)：
    - full：整分片在字节预算内，rows 即缓存行（packed 在列）；
    - textonly（P1-8）：估算超过预算的分片整片塞不进缓存（旧版会在
      写入后被自身淘汰 → 每次搜索全量重解码），降级为只缓存文本列
      （packed 置 None），并预存一列小写文本供大小写不敏感匹配复用；
      命中行翻页时由 _filtered_messages_response 按页补取 packed。
    """
    try:
        st = db.stat()
        sig = (str(db), st.st_mtime_ns, st.st_size, table,
               _DECODED_CACHE_VERSION)
    except OSError:
        sig = (str(db), 0, 0, table, _DECODED_CACHE_VERSION)
    with _DECODED_CACHE_LOCK:
        hit = _DECODED_CACHE.get(sig)
        if hit is not None:
            _DECODED_CACHE.move_to_end(sig)
            if isinstance(hit, _TextOnlyShard):
                return "textonly", hit.rows, hit.lows
            return "full", hit, None
    rows = []
    conn = sqlite3.connect(db)
    try:
        smap = _sender_map(conn)
        for r in conn.execute(
                f"SELECT local_id, server_id, local_type, create_time, "
                f"origin_source, real_sender_id, message_content, "
                f"packed_info_data FROM [{table}]"):
            ts = r[3] or 0
            rows.append((ts, r[0] or 0, r[1], r[2], r[4], r[5],
                         _decode_content(r[6]), r[7], smap))
        rows.sort(key=lambda x: (x[0], x[1]))
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    if _estimate_rows_bytes(rows) <= _DECODED_CACHE_MAX_BYTES:
        _decoded_cache_put(sig, rows)
        return "full", rows, None
    # P1-8 降级：去掉 packed 大头，小写列在解码时只算一次
    low_rows = [(ts, lid, sid, t, origin, rsid, text, None, smap)
                for (ts, lid, sid, t, origin, rsid, text, _pk, smap) in rows]
    lows = [(r[6] or "").lower() for r in low_rows]
    _decoded_cache_put_textonly(sig, low_rows, lows)
    return "textonly", low_rows, lows


def _enrich_chat_row(local_id, server_id, t, ts, origin, rsid, text, packed,
                     smap, names, my_base, self_ids, is_group, chat,
                     resolve_many=None, account: str = "") -> dict:
    """单条消息行 → 前端气泡形状。/messages 的富化逻辑，普通分页与筛选
    搜索两条路径共用；text 必须已经过 _decode_content。

    t 为原始 local_type（复合 49 保留高 16 位 subtype）。类型判定/富化按
    低 16 位基本类型进行；_fmt 收完整值才能输出 [转账]/[红包]/[拍一拍] 等
    细分文案，否则复合 49 会统一退化成 [链接]。

    resolve_many: 合并转发子项的原始消息解析器（issue #31），见
    make_record_resolver。"""
    base_t = (t or 0) & 0xFFFF
    sender_wxid = ""
    m = SENDER_PREFIX_RE.match(text[:100]) if text else None
    if m and (m.group(1).startswith("wxid_") or m.group(1).startswith("gh_")
              or m.group(1).endswith("@chatroom")):
        sender_wxid = m.group(1)
        text = text[m.end():]
    if not sender_wxid and rsid:
        sender_wxid = smap.get(int(rsid), "")
    if not is_group:
        if sender_wxid and sender_wxid != chat:
            pass
        elif origin == 1:
            sender_wxid = my_base
        else:
            sender_wxid = chat
    if is_group and not sender_wxid and origin == 1:
        sender_wxid = my_base
    is_me = sender_wxid in self_ids
    # 本人发送者归一到展示用 wxid：设备后缀变体不在联系人表，
    # 不归一的话 sender_name/头像落不到本人身上
    if is_me and sender_wxid != my_base and sender_wxid not in names \
            and my_base in names:
        sender_wxid = my_base
    if is_group and not is_me and sender_wxid == chat:
        sender_wxid = ""

    md5, bubble_md5, voice_meta, sticker, video_meta = enrich_message_row(base_t, text, packed)
    quote, link, record, channels = parse_quote_or_link(
        base_t, text, local_id=local_id, ts=ts, resolve_many=resolve_many,
        packed=packed, account=account, chat=chat)
    kind = message_kind(base_t, quote, link, channels, record)
    return {
        "id": local_id, "platformMessageId": str(server_id or ""),
        "ts": ts or 0, "type": base_t, "kind": kind,
        "sender_wxid": sender_wxid,
        "sender_name": names.get(sender_wxid, sender_wxid) if sender_wxid
        else (names.get(chat, chat) if not is_group else ""),
        "is_me": bool(is_me), "md5": md5, "bubble_md5": bubble_md5,
        "voice": voice_meta, "video": video_meta, "sticker": sticker, "channels": channels,
        "quote": quote, "link": link, "record": record,
        "text": _fmt(t, text) if base_t != 1 else text,
    }


_INF = float("inf")


def _refetch_packed(db: Path, table: str, local_ids) -> dict:
    """降级缓存路径（P1-8）：按页补取命中行的 packed_info_data。

    只对当页（≤limit 行）做一次按 local_id 的点查，packed 大头依旧不进
    常驻缓存；行取不到（库已变化/被删）或查询失败时该行按无 packed
    处理，与库里本来就没有 packed 的行同形，不影响其余命中行。
    """
    out = {}
    if not local_ids:
        return out
    conn = sqlite3.connect(db)
    try:
        q = (f"SELECT local_id, packed_info_data FROM [{table}] "
             f"WHERE local_id IN ({','.join('?' * len(local_ids))})")
        for lid, packed in conn.execute(q, list(local_ids)):
            out[(str(db), lid)] = packed
    except sqlite3.Error as e:
        _logger.detailed("api", f"[msg] packed 补取失败 db={db.name}: {e}")
    finally:
        conn.close()
    return out


def _resolve_row_sender(text, origin, rsid, smap, my_base, self_ids, is_group, chat) -> str:
    """快速解析单条消息行的发送者 wxid（用于按发言人筛选与群活跃统计）。"""
    sender_wxid = ""
    m = SENDER_PREFIX_RE.match(text[:100]) if text else None
    if m and (m.group(1).startswith("wxid_") or m.group(1).startswith("gh_")
              or m.group(1).endswith("@chatroom")):
        sender_wxid = m.group(1)
    if not sender_wxid and rsid:
        sender_wxid = smap.get(int(rsid), "")
    if not is_group:
        if sender_wxid and sender_wxid != chat:
            pass
        elif origin == 1:
            sender_wxid = my_base
        else:
            sender_wxid = chat
    if is_group and not sender_wxid and origin == 1:
        sender_wxid = my_base
    if sender_wxid in self_ids:
        sender_wxid = my_base
    if is_group and sender_wxid == chat:
        sender_wxid = ""
    return sender_wxid


def _filtered_messages_response(acc, account, chat, table, names, my_base,
                                self_ids, is_group, q, kind, start_ts, end_ts,
                                before, before_id, after, after_id, limit,
                                sender: str = ""):
    """筛选/搜索模式：Python 层匹配 + 内存游标分页。

    支持关键词 q（同时匹配本地语音转写文本）、类型 kind、日期 start/end 与
    群聊发言人 sender 自由叠加筛选；总数精确返回，游标语义与普通分页一致。"""
    q_low = q.lower() if q else ""
    sender_target = (sender or "").strip()
    sender_match_set = (set(self_ids) | {my_base}) if (sender_target and sender_target in self_ids) else ({sender_target} if sender_target else set())
    type_set = _KIND_TYPES.get(kind, ()) if kind else ()
    resolve_many = make_record_resolver(acc, chat)

    # 若携带关键词，预取本会话已有语音转写索引（无转写记录时毫秒返回空 dict）
    voice_tx_map = {}
    if q_low:
        try:
            from siwx import voice_stt
            voice_tx_map = voice_stt.load_chat_transcripts(account, chat)
        except Exception:
            voice_tx_map = {}

    matches = []
    match_srcs = []   # 与 matches 平行：None=全文缓存行；Path=降级分片来源
    for db in shards_for(acc, chat):
        mode, rows, lows = _decoded_shard(db, table)
        if mode == "full":
            for (ts, local_id, server_id, t, origin, rsid, text, packed,
                 smap) in rows:
                base_t = (t or 0) & 0xFFFF
                if kind == "record":
                    if base_t != 49 or not _is_recordinfo(text):
                        continue
                elif type_set and base_t not in type_set:
                    continue
                if start_ts and ts < start_ts:
                    continue
                if end_ts and ts > end_ts:
                    continue
                if sender_match_set:
                    row_sender = _resolve_row_sender(
                        text, origin, rsid, smap, my_base, self_ids, is_group, chat
                    )
                    if row_sender not in sender_match_set:
                        continue
                if q_low:
                    hit = q_low in (text or "").lower()
                    if not hit and base_t == 34 and voice_tx_map:
                        vtxt = voice_tx_map.get((int(local_id or 0), int(ts or 0))) or ""
                        hit = q_low in vtxt.lower()
                    if not hit:
                        continue
                matches.append((ts, local_id, server_id, t, origin, rsid,
                                text, packed, smap))
                match_srcs.append(None)
        else:
            for i, (ts, local_id, server_id, t, origin, rsid, text, _pk,
                    smap) in enumerate(rows):
                base_t = (t or 0) & 0xFFFF
                if kind == "record":
                    if base_t != 49 or not _is_recordinfo(text):
                        continue
                elif type_set and base_t not in type_set:
                    continue
                if start_ts and ts < start_ts:
                    continue
                if end_ts and ts > end_ts:
                    continue
                if sender_match_set:
                    row_sender = _resolve_row_sender(
                        text, origin, rsid, smap, my_base, self_ids, is_group, chat
                    )
                    if row_sender not in sender_match_set:
                        continue
                if q_low:
                    hit = q_low in lows[i]
                    if not hit and base_t == 34 and voice_tx_map:
                        vtxt = voice_tx_map.get((int(local_id or 0), int(ts or 0))) or ""
                        hit = q_low in vtxt.lower()
                    if not hit:
                        continue
                matches.append((ts, local_id, server_id, t, origin, rsid,
                                text, None, smap))
                match_srcs.append(db)
    order = sorted(range(len(matches)),
                   key=lambda i: (matches[i][0], matches[i][1]))
    matches = [matches[i] for i in order]
    match_srcs = [match_srcs[i] for i in order]
    total = len(matches)
    keys = [(m[0], m[1]) for m in matches]
    forward = bool(after)
    if forward:
        lo = (bisect.bisect_right(keys, (after, after_id)) if after_id
              else bisect.bisect_right(keys, (after, _INF)))
        page = matches[lo:lo + limit]
        page_srcs = match_srcs[lo:lo + limit]
        has_more = lo + limit < total     # after 模式：has_more = 还有更新的
        has_newer = has_more
    else:
        if before:
            hi = (bisect.bisect_left(keys, (before, before_id)) if before_id
                  else bisect.bisect_left(keys, (before,)))
        else:
            hi = total
        start = max(0, hi - limit)
        page = matches[start:hi]
        page_srcs = match_srcs[start:hi]
        has_more = start > 0
        has_newer = hi < total
    # 降级分片的命中行补取 packed：按来源分片分组、一次 IN 点查/分片
    fetched = {}
    need = {}
    for m, src in zip(page, page_srcs):
        if src is not None and m[7] is None:
            entry = need.setdefault(str(src), (src, set()))
            entry[1].add(m[1])
    for src, lids in need.values():
        fetched.update(_refetch_packed(src, table, sorted(lids)))
    msgs = []
    for (ts, local_id, server_id, t, origin, rsid, text, packed, smap), src \
            in zip(page, page_srcs):
        if packed is None and src is not None:
            packed = fetched.get((str(src), local_id))
        msgs.append(_enrich_chat_row(
            local_id, server_id, t, ts, origin, rsid, text, packed, smap,
            names, my_base, self_ids, is_group, chat,
            resolve_many=resolve_many, account=account))
    try:
        from siwx import watch_history
        watch_history.attach_revoked_originals(account, chat, msgs)
    except Exception:
        pass
    try:
        from siwx import voice_stt
        voice_stt.attach_transcripts(account, chat, msgs)
    except Exception:
        pass
    display = names.get(chat, chat)
    _log(f"[msg] 筛选返回 {len(msgs)}/{total} 条, q={'有' if q else '无'}, "
         f"kind={kind or '全部'}, has_more={has_more}, has_newer={has_newer}")
    return jsonify({"account": account, "chat": chat, "display": display,
                    "is_group": is_group, "owner": my_base,
                    "messages": msgs, "has_more": has_more,
                    "has_newer": has_newer, "filtered": True, "total": total})


@bp.get("/messages")
def messages():
    """分页加载聊天消息：SQL LIMIT/OFFSET，不载入全部消息。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    # 全是 query 参数：裸 int() 遇到 ?before=abc 会 500（并回显 traceback）。
    # 非法一律 400，且报出具体哪个参数。
    before = _int_arg("before", 0)
    before_id = _int_arg("before_id", 0)
    after = _int_arg("after", 0)
    after_id = _int_arg("after_id", 0)
    limit_raw = _int_arg("limit", 100)
    for _n, _v in (("before", before), ("before_id", before_id),
                   ("after", after), ("after_id", after_id), ("limit", limit_raw)):
        if _v is None:
            return jsonify({"error": f"{_n} 参数无效（必须是整数）"}), 400
    # 游标升级为 (create_time, local_id) 组合：只用时间戳做 `<` 条件时，
    # 翻页边界落在同一秒的一批消息中间（连发消息、消息与系统提示同秒很
    # 常见），剩余同秒消息会被永久跳过。before_id 与 before 配套使用；
    # 只传 before 时保持旧语义（向后兼容旧前端）。
    # 正向游标（after/after_id）：时间轴跳转加载的是"某日之前的窗口"，
    # 窗口之后（更新）的消息此前没有任何入口可载入。语义与 before/
    # before_id 对称：create_time > after 或（同秒时）local_id > after_id，
    # 取最早的 limit 条。
    forward = bool(after)
    # 修复：limit 只做了上限、没做下限。负数会被直接拼进 SQL，而 SQLite 的
    # LIMIT -2 等同「无限制」，一次请求就能把整个会话读进内存。
    limit = max(1, min(limit_raw, 300))
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404

    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    _log(f"[msg] 查询消息: account={account}, chat={chat}, table={table}, "
         f"before={before}, before_id={before_id}, after={after}, limit={limit}")

    # ── 聊天内搜索/筛选（微信式）：q=关键词 kind=类型 sender=群发言人 start/end=日期 ──
    q = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    sender = (request.args.get("sender") or "").strip()
    start_d = (request.args.get("start") or "").strip()
    end_d = (request.args.get("end") or "").strip()
    if len(q) > 200:
        return jsonify({"error": "q 参数过长（≤200 字符）"}), 400
    if kind and kind not in _KIND_TYPES:
        return jsonify({"error": f"kind 参数无效: {kind}"}), 400

    def _day_ts(s, end=False):
        try:
            base = _dt.strptime(s, "%Y-%m-%d")
        except ValueError:
            return None
        return int(base.timestamp()) + (86399 if end else 0)

    start_ts = _day_ts(start_d) if start_d else None
    end_ts = _day_ts(end_d, end=True) if end_d else None
    if (start_d and start_ts is None) or (end_d and end_ts is None):
        return jsonify({"error": "start/end 参数无效（格式 YYYY-MM-DD）"}), 400
    if q or kind or sender or start_ts or end_ts:
        return _filtered_messages_response(
            acc, account, chat, table, names, my_base, self_ids, is_group,
            q, kind, start_ts, end_ts,
            before, before_id, after, after_id, limit, sender=sender)

    # 用分片索引只打开真正含该会话的分片（原来是把十几个库全扫一遍）。
    # 反向取最新的 limit 条（DESC），正向取最早的 limit 条（ASC）。
    candidates = []
    shard_idx = 0
    for db in reversed(shards_for(acc, chat)):
        shard_idx += 1
        conn = sqlite3.connect(db)
        try:
            smap = _sender_map(conn)
            sql = (f"SELECT local_id, server_id, local_type, create_time, "
                   f"origin_source, real_sender_id, message_content, "
                   f"packed_info_data FROM [{table}]")
            params = []
            if forward:
                if after_id:
                    sql += (" WHERE (create_time > ?) "
                            "OR (create_time = ? AND local_id > ?)")
                    params = [after, after, after_id]
                else:
                    sql += " WHERE create_time > ?"
                    params.append(after)
                sql += f" ORDER BY create_time ASC LIMIT {limit * 2}"
            else:
                if before:
                    if before_id:
                        sql += (" WHERE (create_time < ?) "
                                "OR (create_time = ? AND local_id < ?)")
                        params = [before, before, before_id]
                    else:
                        sql += " WHERE create_time < ?"
                        params.append(before)
                sql += f" ORDER BY create_time DESC LIMIT {limit * 2}"
            rows = list(conn.execute(sql, params))
            if rows:
                _log(f"[msg] 分片{shard_idx} {db.name}: 取 {len(rows)} 条候选")
            for r in rows:
                candidates.append((r, smap))
        except sqlite3.Error as e:
            _logger.detailed("api", f"[msg] 分片查询失败 account={account} chat={chat} "
                                    f"db={db.name}: {e}")
        finally:
            conn.close()

    _log(f"[msg] 候选总数: {len(candidates)}, 分片数: {shard_idx}")

    # 合并排序（ASC 旧→新）。反向取最后 limit 条（最新），正向取最前
    # limit 条（最早，即游标之后紧接着的消息）。
    candidates.sort(key=lambda x: (x[0][3] or 0, x[0][0] or 0))
    page = candidates[-limit:] if not forward else candidates[:limit]
    has_more = len(candidates) > limit

    # has_newer：是否还有比本页更新的消息（反向窗口尾部之后）。
    # 正向加载时它与 has_more 同义；反向带游标时查游标之后是否仍有消息
    # （游标排除边界，同秒消息尚未消费完也算"有更新"）。
    if forward:
        has_newer = has_more
    elif before:
        has_newer = False
        for db in shards_for(acc, chat):
            conn = sqlite3.connect(db)
            try:
                if conn.execute(
                        f"SELECT 1 FROM [{table}] WHERE create_time >= ? LIMIT 1",
                        (before,)).fetchone():
                    has_newer = True
                    break
            except sqlite3.Error:
                continue
            finally:
                conn.close()
    else:
        has_newer = False

    msgs = []
    resolve_many = make_record_resolver(acc, chat)
    for (local_id, server_id, ltype, ts, origin, rsid, content, packed), smap in page:
        msgs.append(_enrich_chat_row(
            local_id, server_id, ltype, ts, origin, rsid,
            _decode_content(content), packed, smap,
            names, my_base, self_ids, is_group, chat,
            resolve_many=resolve_many, account=account))
    try:
        from siwx import watch_history
        watch_history.attach_revoked_originals(account, chat, msgs)
    except Exception:
        pass
    try:
        from siwx import voice_stt
        voice_stt.attach_transcripts(account, chat, msgs)
    except Exception:
        pass

    # ── 插件层（无插件时零开销）──────────────────────────────
    if msgs and _plugins.has_message_hooks():
        pctx = _plugins.chat_ctx(account, chat, is_group, names=names)
        for m in msgs:
            # 装饰器默认不进热路径：仅 hot=True 的插件生效（带超时熔断）
            _plugins.decorate_message(m, pctx, hot=False)
            # 渲染器可替换 kind / 追加结构化 render 节点树
            _plugins.apply_renderer(m, pctx)
            if m.get("text"):
                m["text"] = _plugins.transform_content(m["text"], m, pctx)

    display = names.get(chat, chat)
    _log(f"[msg] 返回 {len(msgs)} 条消息, has_more={has_more}, has_newer={has_newer}")
    return jsonify({"account": account, "chat": chat, "display": display,
                    "is_group": is_group, "owner": my_base,
                    "messages": msgs, "has_more": has_more,
                    "has_newer": has_newer})


@bp.get("/timeline")
def timeline():
    """单个会话时间轴：默认只聚合月份，展开时才查询指定月的日期。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    month = (request.args.get("month") or "").strip()
    _logger.detailed("api", f"[timeline] account={account} chat={chat} month={month or '全部'}")
    if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        return jsonify({"error": "month 参数格式应为 YYYY-MM"}), 400
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    key_name = "day" if month else "month"
    fmt = "%Y-%m-%d" if month else "%Y-%m"
    buckets = {}
    total = 0
    ts_min = ts_max = 0
    for db in shards_for(acc, chat):
        conn = sqlite3.connect(db)
        try:
            where = "create_time > 0"
            params = []
            if month:
                where += " AND strftime('%Y-%m', create_time, 'unixepoch', 'localtime') = ?"
                params.append(month)
            sql = (f"SELECT strftime('{fmt}', create_time, 'unixepoch', 'localtime') AS k, "
                   f"COUNT(*), MIN(create_time), MAX(create_time) FROM [{table}] "
                   f"WHERE {where} GROUP BY k")
            for key, cnt, mn, mx in conn.execute(sql, params):
                if not key:
                    continue
                item = buckets.setdefault(key, {key_name: key, "count": 0,
                                                "first_ts": 0, "last_ts": 0})
                item["count"] += int(cnt or 0)
                if mn and (not item["first_ts"] or mn < item["first_ts"]):
                    item["first_ts"] = int(mn)
                if mx and mx > item["last_ts"]:
                    item["last_ts"] = int(mx)
                total += int(cnt or 0)
                if mn and (not ts_min or mn < ts_min):
                    ts_min = int(mn)
                if mx and mx > ts_max:
                    ts_max = int(mx)
        except sqlite3.Error as e:
            _logger.detailed("api", f"[timeline] 分片查询失败 account={account} "
                                    f"chat={chat} db={db.name}: {e}")
        finally:
            conn.close()
    result = {"account": account, "chat": chat, "total": total,
              "ts_min": ts_min, "ts_max": ts_max}
    result["days" if month else "months"] = [buckets[k] for k in sorted(buckets, reverse=True)]
    if month:
        result["month"] = month
    return jsonify(result)


@bp.get("/stats")
def conversation_stats():
    """单个会话统计：供聊天页右上角弹窗使用。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    type_counts = {}
    by_day = {}
    by_hour = [0] * 24
    total = sent = 0
    ts_min = ts_max = 0
    _logger.detailed("api", f"[stats] account={account} chat={chat}")
    for db in shards_for(acc, chat):
        conn = sqlite3.connect(db)
        try:
            for cnt, mn, mx, sent_cnt in conn.execute(
                    f"SELECT COUNT(*), MIN(create_time), MAX(create_time), "
                    f"SUM(CASE WHEN origin_source = 1 THEN 1 ELSE 0 END) "
                    f"FROM [{table}] WHERE create_time > 0"):
                total += int(cnt or 0)
                sent += int(sent_cnt or 0)
                if mn and (not ts_min or mn < ts_min):
                    ts_min = int(mn)
                if mx and mx > ts_max:
                    ts_max = int(mx)
            for t, cnt in conn.execute(
                    f"SELECT (local_type & 65535), COUNT(*) FROM [{table}] "
                    f"WHERE create_time > 0 GROUP BY (local_type & 65535)"):
                type_counts[int(t or 0)] = type_counts.get(int(t or 0), 0) + int(cnt or 0)
            for day, cnt in conn.execute(
                    f"SELECT strftime('%Y-%m-%d', create_time, 'unixepoch', 'localtime'), "
                    f"COUNT(*) FROM [{table}] WHERE create_time > 0 GROUP BY 1"):
                if day:
                    by_day[day] = by_day.get(day, 0) + int(cnt or 0)
            for hour, cnt in conn.execute(
                    f"SELECT CAST(strftime('%H', create_time, 'unixepoch', 'localtime') AS INTEGER), "
                    f"COUNT(*) FROM [{table}] WHERE create_time > 0 GROUP BY 1"):
                if hour is not None:
                    by_hour[int(hour)] += int(cnt or 0)
        except sqlite3.Error as e:
            _logger.detailed("api", f"[stats] 分片查询失败 account={account} "
                                    f"chat={chat} db={db.name}: {e}")
        finally:
            conn.close()
    received = max(0, total - sent)
    busiest_day = {"day": "", "count": 0}
    if by_day:
        day, cnt = max(by_day.items(), key=lambda x: x[1])
        busiest_day = {"day": day, "count": cnt}
    busiest_hour = max(range(24), key=lambda h: by_hour[h]) if any(by_hour) else None
    types = [{"type": t, "label": TYPE_NAMES.get(t, f"类型{t}"), "count": c}
             for t, c in sorted(type_counts.items(), key=lambda x: -x[1])]
    return jsonify({"account": account, "chat": chat,
                    "display": names.get(chat, chat), "total": total,
                    "sent": sent, "received": received,
                    "first_ts": ts_min, "last_ts": ts_max,
                    "active_days": len(by_day), "busiest_day": busiest_day,
                    "busiest_hour": busiest_hour, "types": types})


@bp.get("/avatar")
def avatar():
    """联系人头像：head_image.db 的 image_buffer 为明文 JPEG。

    内置实现优先；查不到时询问插件头像解析器（插件可按需给出缓存/远程头像）。
    """
    account = request.args.get("account", "")
    username = request.args.get("username", "")
    _logger.detailed("api", f"[avatar] account={account} username={username}")

    def _plugin_avatar():
        if not username:
            return None
        return _plugins.resolve_avatar(username, account,
                                       {"out_root": str(_out_root())})

    base = validate.account_dir(account, must_exist=False)
    db = (base / "head_image" / "head_image.db") if base else None
    if not username:
        return jsonify({"error": "无头像"}), 404
    if not db or not db.is_file():
        data = _plugin_avatar()
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return jsonify({"error": "无头像"}), 404
    try:
        # closing：close() 此前写在 try 里，读取异常时连接不关（句柄/文件锁滞留）
        with closing(sqlite3.connect(db)) as conn:
            candidates = [username]
            # 输出目录名通常是 wxid_xxx_6409 这类带后缀的账号目录，而头像库里的
            # 本人 username 是原始 wxid_xxx。给“自己的头像”做一次兼容回退。
            if username == account:
                # 输出目录名 = <真实username>_<4位hex>；媒体模块的
                # wxid_key_variants 已统一处理 wxid_ 前缀与自定义微信号两种
                # 形态（自定义 ID 此前 rsplit 回退漏网 → 本人头像 404）。
                for cand in media.wxid_key_variants(account):
                    if cand not in candidates:
                        candidates.append(cand)
            row = None
            for u in candidates:
                row = conn.execute(
                    "SELECT image_buffer FROM head_image WHERE username=?",
                    (u,)).fetchone()
                if row and row[0]:
                    break
    except sqlite3.Error as e:
        # 非 pass：降级到插件头像解析器再 404，缺的是日志而非处理
        _logger.detailed("api", f"[avatar] head_image.db 读取失败，降级插件解析器 "
                                f"account={account} username={username}: {e}")
        data = _plugin_avatar()
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return jsonify({"error": "无头像"}), 404
    if not row or not row[0]:
        data = _plugin_avatar()
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return jsonify({"error": "无头像"}), 404
    return Response(row[0], mimetype="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


@bp.get("/faces")
def faces():
    """聊天查看页内联小黄脸：返回权威名称表（不带方括号）。

    与导出管线共用 siwx/wx_faces.py 的素材；前端据此把正文/引用/系统
    消息里的 [表情名] 替换成 /api/chat/face 的内联图。"""
    from siwx import wx_faces
    return jsonify({"names": [n[1:-1] for n in wx_faces.load_faces()]})


@bp.get("/face")
def face():
    """单个表情 PNG。名字先查权威表再定文件序号，不拼用户路径。"""
    from siwx import wx_faces
    p = wx_faces.face_file(request.args.get("name", ""))
    if not p:
        return jsonify({"error": "未知表情"}), 404
    return send_from_directory(p.parent, p.name, mimetype="image/png",
                               max_age=86400)


@bp.get("/media/voice")
def media_voice():
    """读取或转码解密后的语音数据。

    默认保持向后兼容，返回原始 SILK；传 format=wav 时尝试用本机可选解码器
    转成浏览器可播放的 WAV。项目不新增强制外部依赖，缺少解码器时返回 415。
    """
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    fmt = (request.args.get("format") or request.args.get("fmt") or "silk").lower()
    try:
        local_id = int(request.args.get("local_id", "0") or 0)
        ts = int(request.args.get("ts", "0") or 0)
        svr_id = int(request.args.get("svr_id", "0") or request.args.get("server_id", "0") or 0)
    except ValueError:
        local_id = ts = svr_id = 0
        # 参数非法静默归零 → 后续按 local_id=0 查询，大概率误导性 404
        _logger.detailed("api", f"[voice] local_id/ts/svr_id 参数非法，已归零 "
                                f"account={account} chat={chat}")
    if not account:
        return jsonify({"error": "参数缺失"}), 400
    acc_dir = validate.account_dir(account, must_exist=False)
    if acc_dir is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    _logger.detailed("api", f"[voice] account={account} chat={chat} "
                            f"local_id={local_id} ts={ts} fmt={fmt}")
    body, info = voice.get_voice(acc_dir, chat=chat,
                                 local_id=local_id, svr_id=svr_id, ts=ts)
    if body is None:
        return jsonify({"error": info}), 404

    if fmt in ("wav", "wave"):
        wav, meta = voice.transcode_voice(body, "wav")
        if wav is None:
            return jsonify({"error": meta, "fallback": "silk"}), 415
        filename = f"voice_{local_id or info.get('localId') or 'msg'}.wav"
        return Response(wav, mimetype=meta["mimetype"], headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-SIWX-Voice-Format": meta["format"],
            "X-SIWX-Voice-Transcoder": meta.get("engine", ""),
            "X-SIWX-Voice-Source": str(info.get("db", "")),
        })

    if fmt not in ("silk", "raw", "original"):
        return jsonify({"error": f"暂不支持的语音格式: {fmt}"}), 400
    filename = f"voice_{local_id or info.get('localId') or 'msg'}.silk"
    return Response(body, mimetype=info.get("mimetype", "audio/silk"), headers={
        "Cache-Control": "private, max-age=86400",
        "Content-Disposition": f'inline; filename="{filename}"',
        "X-SIWX-Voice-Format": str(info.get("format", "unknown")),
        "X-SIWX-Voice-Source": str(info.get("db", "")),
    })


def _image_fail_reason(info) -> str:
    """图片失败原因归类（P2-7）：此前一切失败坍缩成一个 404 文案，前端只有
    「原图未下载」一种提示——macOS 上因 wxgf 无法解码而反复点重试的用户
    永远不会生效。前端按 reason 选文案。"""
    s = info or ""
    if "wxgf" in s:
        return "no_decoder_on_platform"
    if ("未找到" in s or "不存在" in s or "为空" in s or "无原图" in s):
        return "missing_local"
    return "decrypt_failed"


@bp.get("/media/image")
def media_image():
    """按需解密单张图片：三级来源（hardlink 原图 → Bubble 气泡缓存 → Thumb 缩略图）。

    P3-1：media.get_image 已对每个候选来源逐级兜底，但端点自身（参数拼接、
    路径校验、Response 构造）仍有意外异常面。这里整体再包一层，任何未预期
    异常都返回现有 404 JSON（而不是 Flask 的 500），失败原因照常带 reason。
    """
    account = request.args.get("account", "")
    md5 = request.args.get("md5", "")
    chat = request.args.get("chat", "")
    bubble_md5 = request.args.get("bubble_md5", "")
    hq = request.args.get("hq", "") in ("1", "true")
    try:
        local_id = int(request.args.get("local_id", "0") or 0)
        ts = int(request.args.get("ts", "0") or 0)
    except ValueError:
        local_id = ts = 0
        # 参数非法静默归零 → 后续按 local_id=0 查询，大概率误导性 404
        _logger.detailed("api", f"[image] local_id/ts 参数非法，已归零 "
                                f"account={account} chat={chat} md5={(md5 or '')[:8]}")
    try:
        if not account:
            return jsonify({"error": "参数缺失"}), 400
        acc_dir = validate.account_dir(account, must_exist=False)
        if acc_dir is None:
            return jsonify({"error": "账号不存在或未解密"}), 404
        # 高频端点：detailed 天然节流（仅详细模式可见）
        _logger.detailed("api", f"[image] account={account} chat={chat} "
                                f"local_id={local_id} ts={ts} md5={(md5 or '')[:8]} hq={hq}")
        body, info = media.get_image(account, md5, acc_dir,
                                     chat=chat or None, local_id=local_id or None,
                                     ts=ts or None, bubble_md5=bubble_md5 or None,
                                     hq=hq)
        if body is None:
            return jsonify({"error": info,
                            "reason": _image_fail_reason(info)}), 404
        headers = {"Cache-Control": "private, max-age=86400"}
        if request.args.get("download", "") in ("1", "true"):
            ext = {
                "image/jpeg": "jpg",
                "image/png": "png",
                "image/gif": "gif",
                "image/webp": "webp",
                "image/bmp": "bmp",
                "image/heic": "heic",
            }.get(str(info).lower(), "jpg")
            fname = f"siwx_img_{(md5 or str(local_id) or 'photo')[:12]}.{ext}"
            headers["Content-Disposition"] = f'attachment; filename="{fname}"'
        return Response(body, mimetype=info, headers=headers)
    except Exception as e:  # noqa: BLE001 端点级兜底：单图失败不能升级成 500
        _logger.detailed("api", f"[image] 未预期异常 account={account} "
                                f"md5={(md5 or '')[:8]} local_id={local_id} "
                                f"ts={ts}: {type(e).__name__}: {e}")
        return jsonify({"error": f"图片读取失败: {type(e).__name__}",
                        "reason": "decrypt_failed"}), 404


@bp.get("/media/video")
def media_video():
    """视频（type 43）与缩略图按需投递（4.x 明文 MP4，无解密环节）。

    4.x 视频落盘于微信数据目录 msg/video/<月>/<md5>.mp4（md5 = 消息
    packed_info_data 的 field 8），本端点只做定位与文件流式回传：
    - send_file(conditional=True) 自带 Range/206——<video> 拖进度条必需；
    - thumb=1 回缩略图（poster 用），download=1 走附件下载。
    本机无此文件（从未点开播放/已被微信清理）返回 404 JSON + reason，
    前端据此显示"视频未在本机"占位而不是无限转圈。
    """
    from flask import send_file
    account = request.args.get("account", "")
    md5 = (request.args.get("md5", "") or "").lower().strip()
    want_thumb = request.args.get("thumb", "") in ("1", "true")
    download = request.args.get("download", "") in ("1", "true")
    try:
        if not account or not md5:
            return jsonify({"error": "参数缺失"}), 400
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            return jsonify({"error": "md5 参数非法"}), 400
        vp, tp = media.locate_video(account, md5)
        path = tp if want_thumb else vp
        if path is None or not path.is_file():
            _logger.detailed("api", f"[video] 本机无文件 account={account} "
                                    f"md5={md5[:8]} thumb={want_thumb}")
            return jsonify({"error": "视频未在本机",
                            "reason": "not_on_disk"}), 404
        if want_thumb:
            return send_file(path, mimetype="image/jpeg", conditional=True)
        # 大文件（实测单个 35MB+）：整读进内存会拖垮 UI 进程，必须文件流
        resp = send_file(path, mimetype="video/mp4", conditional=True,
                         as_attachment=download,
                         download_name=f"siwx_video_{md5[:8]}.mp4")
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp
    except Exception as e:  # noqa: BLE001 端点级兜底：单视频失败不能升级成 500
        _logger.detailed("api", f"[video] 未预期异常 account={account} "
                                f"md5={md5[:8]}: {type(e).__name__}: {e}")
        return jsonify({"error": f"视频读取失败: {type(e).__name__}",
                        "reason": "read_failed"}), 404


def _parse_rec_media_args():
    """校验合并转发 Rec 媒体接口通用参数（防路径穿越与非法下标）。"""
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    rec_id = (request.args.get("rec_id") or "").strip().lower()
    idx_s = (request.args.get("idx") or "").strip()
    ts_s = (request.args.get("ts") or "0").strip()
    if not account or not chat or not rec_id or not idx_s.isdigit():
        return None, (jsonify({"error": "参数缺失或非法"}), 400)
    if not validate.valid_account(account):
        return None, (jsonify({"error": "account 参数非法"}), 400)
    if not re.fullmatch(r"[0-9a-f]{16}", rec_id):
        return None, (jsonify({"error": "rec_id 参数非法"}), 400)
    idx = int(idx_s)
    if idx < 0 or idx > 9999:
        return None, (jsonify({"error": "idx 超出范围"}), 400)
    ts = int(ts_s) if ts_s.isdigit() else 0
    return (account, chat, rec_id, idx, ts), None


@bp.get("/media/rec/image")
def media_rec_image():
    """合并转发 Rec/Img/{idx}(_t) 解密图片或视频封面按需返回。"""
    parsed, err = _parse_rec_media_args()
    if err is not None:
        return err
    account, chat, rec_id, idx, ts = parsed
    want_thumb = request.args.get("thumb", "") in ("1", "true")
    try:
        dec = media.read_rec_image(account, chat, rec_id, idx, ts=ts, thumb=want_thumb)
        if dec is None:
            return jsonify({"error": "图片未在本机", "reason": "not_on_disk"}), 404
        body, ctype = dec
        return Response(body, mimetype=ctype,
                        headers={"Cache-Control": "private, max-age=86400"})
    except Exception as e:  # noqa: BLE001
        _logger.detailed("api", f"[rec-img] 读取失败 rec={rec_id} idx={idx}: {e}")
        return jsonify({"error": "图片解密失败", "reason": "decrypt_failed"}), 404


@bp.get("/media/rec/video")
def media_rec_video():
    """合并转发内嵌视频 Rec/V/{idx}.mp4 流式播放（支持 Range 拖拽）。"""
    from flask import send_file
    parsed, err = _parse_rec_media_args()
    if err is not None:
        return err
    account, chat, rec_id, idx, ts = parsed
    download = request.args.get("download", "") in ("1", "true")
    try:
        vp = media.locate_rec_video(account, chat, rec_id, idx, ts=ts)
        if vp is None or not vp.is_file():
            return jsonify({"error": "视频尚未在微信中下载缓存", "reason": "not_on_disk"}), 404
        resp = send_file(vp, mimetype="video/mp4", conditional=True,
                         as_attachment=download,
                         download_name=f"siwx_rec_{rec_id[:8]}_{idx}.mp4")
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp
    except Exception as e:  # noqa: BLE001
        _logger.detailed("api", f"[rec-video] 读取失败 rec={rec_id} idx={idx}: {e}")
        return jsonify({"error": "视频读取失败", "reason": "read_failed"}), 404


@bp.get("/media/rec/file")
def media_rec_file():
    """合并转发内嵌文件 Rec/F/{idx}/<文件名> 安全下载。"""
    from flask import send_file
    parsed, err = _parse_rec_media_args()
    if err is not None:
        return err
    account, chat, rec_id, idx, ts = parsed
    try:
        fp = media.locate_rec_file(account, chat, rec_id, idx, ts=ts)
        if fp is None or not fp.is_file():
            return jsonify({"error": "文件未在本机缓存", "reason": "not_on_disk"}), 404
        return send_file(fp, as_attachment=True, download_name=fp.name)
    except Exception as e:  # noqa: BLE001
        _logger.detailed("api", f"[rec-file] 读取失败 rec={rec_id} idx={idx}: {e}")
        return jsonify({"error": "文件读取失败", "reason": "read_failed"}), 404


# ── 动画表情（type 47）───────────────────────────────────────────────
# 本地 Emoticon 缓存是微信私有封装（非 V2 容器、无已知图像签名），解不开；
# 消息 XML 的 cdnurl 指向的 CDN 资源实测是明文 GIF/PNG，按需拉取。
# 与 media.py 同口径：明文只进内存缓存，不落盘。

_STICKER_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_STICKER_CACHE_MAX = 150
_STICKER_CACHE_LOCK = threading.Lock()
_STICKER_MAX_BYTES = 10 * 1024 * 1024      # 表情包上限（实测最大约 0.7MB）


@bp.get("/media/sticker")
def media_sticker():
    """按消息 XML 的 cdnurl 拉取动画表情 → (bytes, content_type) 或 404。

    安全：域名白名单复用 sns_cdn.is_wechat_cdn（只放腾讯自家 CDN，防 SSRF），
    大小上限 _STICKER_MAX_BYTES，下载失败返回 404 由前端回退为文字。
    """
    account = request.args.get("account", "")
    md5 = (request.args.get("md5", "") or "").lower()
    url = request.args.get("url", "")
    if not account or not md5 or not url:
        return jsonify({"error": "参数缺失"}), 400
    if not sns_cdn.is_wechat_cdn(url):
        return jsonify({"error": "非微信 CDN 域名"}), 403
    cache_key = f"{account}:{md5}"
    with _STICKER_CACHE_LOCK:
        if cache_key in _STICKER_CACHE:
            _STICKER_CACHE.move_to_end(cache_key)
            body, ctype = _STICKER_CACHE[cache_key]
            return Response(body, mimetype=ctype,
                            headers={"Cache-Control": "private, max-age=86400"})
    try:
        body, _hdrs = sns_cdn.fetch(url, timeout=15.0)
    except Exception as e:
        # 埋点进文件轨：cdnurl 会过期，过期后前端回退文字属预期行为
        _logger.detailed("api", f"[sticker] 下载失败 md5={md5} "
                                f"url={sns_cdn.safe_url(url)}: {type(e).__name__}",
                         ring=False)
        return jsonify({"error": "表情下载失败"}), 404
    if not body or len(body) > _STICKER_MAX_BYTES:
        return jsonify({"error": "表情数据异常"}), 404
    ext, ctype = media._image_sig(body)
    if not ext:
        _logger.detailed("api", f"[sticker] 非图像签名 md5={md5} "
                                f"head={body[:6].hex()}", ring=False)
        return jsonify({"error": "表情数据无法识别"}), 404
    with _STICKER_CACHE_LOCK:
        _STICKER_CACHE[cache_key] = (body, ctype)
        if len(_STICKER_CACHE) > _STICKER_CACHE_MAX:
            _STICKER_CACHE.popitem(last=False)
    return Response(body, mimetype=ctype,
                    headers={"Cache-Control": "private, max-age=86400"})


@bp.get("/media-gallery")
def media_gallery():
    """返回指定会话中的图片与视频清单（供页内沉浸式灯箱与媒体墙浏览）。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    limit_raw = _int_arg("limit", 240)
    if limit_raw is None:
        return jsonify({"error": "limit 参数无效"}), 400
    limit = max(1, min(limit_raw, 600))
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    if not chat:
        return jsonify({"error": "缺少 chat 参数"}), 400

    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    resolve_many = make_record_resolver(acc, chat)

    rows_all = []
    for db in reversed(shards_for(acc, chat)):
        conn = sqlite3.connect(db)
        try:
            smap = _sender_map(conn)
            sql = (
                f"SELECT local_id, server_id, local_type, create_time, "
                f"origin_source, real_sender_id, message_content, packed_info_data "
                f"FROM [{table}] WHERE (local_type & 65535) IN (3, 43) "
                f"ORDER BY create_time DESC, local_id DESC LIMIT ?"
            )
            for r in conn.execute(sql, (limit,)):
                rows_all.append((r, smap))
        except sqlite3.Error:
            continue
        finally:
            conn.close()

    rows_all.sort(key=lambda x: (x[0][3] or 0, x[0][0] or 0), reverse=True)
    rows_all = rows_all[:limit]

    items = []
    for (local_id, server_id, ltype, ts, origin, rsid, content, packed), smap in rows_all:
        m = _enrich_chat_row(
            local_id, server_id, ltype, ts, origin, rsid,
            _decode_content(content), packed, smap,
            names, my_base, self_ids, is_group, chat,
            resolve_many=resolve_many, account=account,
        )
        base_t = (ltype or 0) & 0xFFFF
        if base_t == 3:
            md5 = m.get("md5") or ""
            bmd5 = m.get("bubble_md5") or ""
            # 检查本机是否存在同 md5 实况照片伴随视频
            live_src = ""
            if md5 and re.fullmatch(r"[0-9a-fA-F]{32}", md5):
                vp, _ = media.locate_video(account, md5.lower())
                if vp is not None and vp.is_file():
                    live_src = f"/api/chat/media/video?account={account}&md5={md5.lower()}"
            items.append({
                "kind": "image",
                "id": local_id,
                "ts": ts,
                "sender": m.get("sender_name") or m.get("sender") or "",
                "md5": md5,
                "bubble_md5": bmd5,
                "live_src": live_src,
            })
        elif base_t == 43:
            vmeta = m.get("video") or {}
            vmd5 = (vmeta.get("md5") or m.get("md5") or "").lower()
            if vmd5:
                items.append({
                    "kind": "video",
                    "id": local_id,
                    "ts": ts,
                    "sender": m.get("sender_name") or m.get("sender") or "",
                    "md5": vmd5,
                    "duration": vmeta.get("duration") or 0,
                })

    return jsonify({"account": account, "chat": chat, "total": len(items), "items": items})


def _pb_read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while idx < n:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
    return val, idx


def _pb_parse_fields(buf: bytes) -> list[tuple[int, int, object]]:
    """极简容错 protobuf 字段解包（用于解析 chat_room.ext_buffer 群成员群昵称）。"""
    out = []
    idx = 0
    n = len(buf)
    while idx < n:
        tag, idx = _pb_read_varint(buf, idx)
        if tag <= 0:
            break
        fno = tag >> 3
        wt = tag & 7
        if wt == 0:
            v, idx = _pb_read_varint(buf, idx)
            out.append((fno, wt, v))
        elif wt == 2:
            ln, idx = _pb_read_varint(buf, idx)
            if ln < 0 or idx + ln > n:
                break
            out.append((fno, wt, buf[idx:idx + ln]))
            idx += ln
        elif wt == 5:
            if idx + 4 > n:
                break
            out.append((fno, wt, buf[idx:idx + 4]))
            idx += 4
        elif wt == 1:
            if idx + 8 > n:
                break
            out.append((fno, wt, buf[idx:idx + 8]))
            idx += 8
        else:
            break
    return out


def _parse_chatroom_ext_buffer(ext_buf: bytes | None) -> tuple[dict[str, str], set[str], list[str]]:
    """解析 chat_room.ext_buffer → ({username: 群昵称}, 管理员集合, 成员顺序列表)。"""
    group_nicks: dict[str, str] = {}
    admins: set[str] = set()
    order: list[str] = []
    if not ext_buf:
        return group_nicks, admins, order
    try:
        for fno, wt, val in _pb_parse_fields(bytes(ext_buf)):
            if fno != 1 or wt != 2 or not isinstance(val, (bytes, bytearray)):
                continue
            uname = ""
            gnick = ""
            mflag = 0
            for sf, swt, sval in _pb_parse_fields(bytes(val)):
                if sf == 1 and swt == 2:
                    uname = bytes(sval).decode("utf-8", errors="ignore").strip()
                elif sf == 2 and swt == 2:
                    gnick = bytes(sval).decode("utf-8", errors="ignore").strip()
                elif sf in (3, 4) and swt == 0 and isinstance(sval, int):
                    mflag = sval
            if uname:
                order.append(uname)
                if gnick:
                    group_nicks[uname] = gnick
                # 微信群成员标记位 2048 通常代表群管理员
                if mflag and (mflag & 2048):
                    admins.add(uname)
    except Exception:
        pass
    return group_nicks, admins, order


def _collect_group_members(acc: Path, account: str, chat: str) -> list[dict]:
    """收集群聊完整成员列表（合并 contact.db 成员表、群昵称与实际发言统计）。"""
    my_base, self_ids = self_ids_for(acc, account)
    contact_db = acc / "contact" / "contact.db"
    owner = ""
    group_nicks: dict[str, str] = {}
    admins: set[str] = set()
    member_usernames: list[str] = []
    contact_info: dict[str, dict] = {}

    if contact_db.is_file():
        with closing(sqlite3.connect(_sqlite_ro_uri(contact_db), uri=True)) as conn:
            try:
                row = conn.execute(
                    "SELECT id, owner, ext_buffer FROM chat_room WHERE username = ? LIMIT 1",
                    (chat,),
                ).fetchone()
                room_id = None
                if row:
                    room_id, owner, ext_buf = row[0], (row[1] or "").strip(), row[2]
                    group_nicks, admins, ext_order = _parse_chatroom_ext_buffer(ext_buf)
                    member_usernames.extend(ext_order)
                if room_id is not None:
                    for (u,) in conn.execute(
                        """SELECT c.username FROM chatroom_member cm
                           JOIN contact c ON c.id = cm.member_id
                           WHERE cm.room_id = ?""",
                        (room_id,),
                    ):
                        u = (u or "").strip()
                        if u and u not in member_usernames:
                            member_usernames.append(u)
                # 批量读取 contact 详细信息
                for un, remark, nick, alias in conn.execute(
                    "SELECT username, remark, nick_name, alias FROM contact"
                ):
                    un = (un or "").strip()
                    if un:
                        contact_info[un] = {
                            "remark": (remark or "").strip(),
                            "nick_name": (nick or "").strip(),
                            "alias": (alias or "").strip(),
                        }
            except sqlite3.Error as e:
                _logger.detailed("api", f"[members] 读取 contact.db 失败 chat={chat}: {e}")

    # 统计每位成员在该群里的真实发言数（顺带把已退群但曾发言的历史成员也收进来）
    msg_counts: dict[str, int] = {}
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    for db in shards_for(acc, chat):
        conn = sqlite3.connect(db)
        try:
            smap = _sender_map(conn)
            for origin, rsid, content in conn.execute(
                f"SELECT origin_source, real_sender_id, message_content FROM [{table}]"
            ):
                # 仅在需要时取前缀（大部分行靠 rsid 即可 O(1) 命中，极快）
                su = ""
                if rsid:
                    su = smap.get(int(rsid), "")
                if not su and origin == 1:
                    su = my_base
                if not su and isinstance(content, str) and content:
                    m = SENDER_PREFIX_RE.match(content[:100])
                    if m:
                        su = m.group(1)
                if su in self_ids:
                    su = my_base
                if su and su != chat:
                    msg_counts[su] = msg_counts.get(su, 0) + 1
        except sqlite3.Error:
            continue
        finally:
            conn.close()

    in_room_set = set(member_usernames)
    all_users = list(dict.fromkeys(member_usernames + list(msg_counts.keys())))
    out = []
    for u in all_users:
        ci = contact_info.get(u) or {}
        remark = ci.get("remark") or ""
        nick = ci.get("nick_name") or ""
        alias = ci.get("alias") or ""
        gnick = group_nicks.get(u) or ""
        display = remark or gnick or nick or alias or u
        if u == owner:
            role = "群主"
        elif u in admins:
            role = "管理员"
        elif u in in_room_set:
            role = "成员"
        else:
            role = "历史发言成员"
        out.append({
            "username": u,
            "display": display,
            "group_nick": gnick,
            "remark": remark,
            "nick_name": nick,
            "alias": alias,
            "role": role,
            "is_owner": u == owner,
            "is_admin": u in admins,
            "is_me": u in self_ids or u == my_base,
            "in_room": u in in_room_set,
            "msg_count": msg_counts.get(u, 0),
        })

    # 排序：先按发言数降序，再按群主/管理员/成员优先
    role_rank = {"群主": 0, "管理员": 1, "成员": 2, "历史发言成员": 3}
    out.sort(key=lambda x: (-x["msg_count"], role_rank.get(x["role"], 9), x["display"]))
    return out


@bp.get("/members")
def group_members():
    """查询群成员列表（含本群发言统计与角色），并支持 export=xlsx|csv|json 导出。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    export_fmt = (request.args.get("export") or "").strip().lower()
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    if not chat:
        return jsonify({"error": "缺少 chat 参数"}), 400

    names = _contact_names(acc)
    chat_display = names.get(chat, chat)
    members = _collect_group_members(acc, account, chat)

    if export_fmt in ("csv", "xlsx", "json"):
        safe_title = re.sub(r'[\\/:*?"<>|]+', "_", chat_display or chat).strip("_") or "group"
        stamp = _dt.now().strftime("%Y%m%d_%H%M%S")
        if export_fmt == "json":
            import json as _json
            body = _json.dumps(
                {"account": account, "chat": chat, "display": chat_display,
                 "count": len(members), "members": members},
                ensure_ascii=False, indent=2,
            ).encode("utf-8")
            return Response(
                body,
                mimetype="application/json; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{safe_title}_members_{stamp}.json"'},
            )
        if export_fmt == "csv":
            import csv as _csv
            import io as _io
            buf = _io.StringIO()
            w = _csv.writer(buf)
            w.writerow(["显示名", "群昵称", "好友备注", "微信昵称", "微信号", "微信ID", "群内身份", "本群发言数"])
            for m in members:
                w.writerow([
                    m["display"], m["group_nick"], m["remark"], m["nick_name"],
                    m["alias"], m["username"], m["role"], m["msg_count"],
                ])
            body = ("\ufeff" + buf.getvalue()).encode("utf-8")
            return Response(
                body,
                mimetype="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{safe_title}_members_{stamp}.csv"'},
            )
        if export_fmt == "xlsx":
            import io as _io
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "群成员名单"
            ws.append(["显示名", "群昵称", "好友备注", "微信昵称", "微信号", "微信ID", "群内身份", "本群发言数"])
            for m in members:
                ws.append([
                    m["display"], m["group_nick"], m["remark"], m["nick_name"],
                    m["alias"], m["username"], m["role"], m["msg_count"],
                ])
            bio = _io.BytesIO()
            wb.save(bio)
            return Response(
                bio.getvalue(),
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="{safe_title}_members_{stamp}.xlsx"'},
            )

    return jsonify({
        "account": account,
        "chat": chat,
        "display": chat_display,
        "total": len(members),
        "members": members,
    })


def _table_to_chat_map(acc: Path) -> dict[str, str]:
    """构建 {Msg_<md5>: chat_username} 反查表，覆盖 session.db 与全部分片 Name2Id。"""
    tmap: dict[str, str] = {}
    sdb = acc / "session" / "session.db"
    if sdb.is_file():
        with closing(sqlite3.connect(_sqlite_ro_uri(sdb), uri=True)) as conn:
            try:
                for (un,) in conn.execute("SELECT username FROM SessionTable"):
                    un = (un or "").strip()
                    if un:
                        tmap["Msg_" + hashlib.md5(un.encode()).hexdigest()] = un
            except sqlite3.Error:
                pass
    cdb = acc / "contact" / "contact.db"
    if cdb.is_file():
        with closing(sqlite3.connect(_sqlite_ro_uri(cdb), uri=True)) as conn:
            try:
                for (un,) in conn.execute("SELECT username FROM contact"):
                    un = (un or "").strip()
                    if un:
                        tmap.setdefault("Msg_" + hashlib.md5(un.encode()).hexdigest(), un)
                for (un,) in conn.execute("SELECT username FROM chat_room"):
                    un = (un or "").strip()
                    if un:
                        tmap.setdefault("Msg_" + hashlib.md5(un.encode()).hexdigest(), un)
            except sqlite3.Error:
                pass
    return tmap


def run_global_search(
    acc: Path,
    account: str,
    q: str,
    kind: str = "",
    include_official: bool = False,
    limit: int = 100,
) -> dict:
    """全库跨会话全文搜索核心实现（供 HTTP API 与 MCP 工具共用）。"""
    q = (q or "").strip()
    kind = (kind or "").strip()
    limit = max(1, min(int(limit or 100), 300))
    if not q:
        raise ValueError("请输入搜索关键词")
    if len(q) > 200:
        raise ValueError("搜索关键词过长（<=200 字符）")
    if kind and kind not in _KIND_TYPES:
        raise ValueError(f"kind 参数无效: {kind}")

    q_low = q.lower()
    type_set = _KIND_TYPES.get(kind, ()) if kind else ()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    tmap = _table_to_chat_map(acc)

    # 先搜本地语音转写库（若有离线转写结果，一并命中）
    hits: list[dict] = []
    seen_keys: set[tuple] = set()
    if not kind or kind == "voice":
        try:
            from siwx import voice_stt
            for vh in voice_stt.search_transcripts(account, q, limit=limit):
                chat = vh["chat"]
                if not include_official and _is_official_account(chat):
                    continue
                k = (chat, vh["ts"], vh["local_id"])
                seen_keys.add(k)
                hits.append({
                    "chat": chat,
                    "chat_display": names.get(chat, chat),
                    "is_group": chat.endswith("@chatroom"),
                    "id": vh["local_id"],
                    "ts": vh["ts"],
                    "kind": "voice",
                    "sender_wxid": vh.get("sender") or "",
                    "sender_name": names.get(vh.get("sender") or "", vh.get("sender") or ""),
                    "text": f"[语音转文字] {vh['text']}",
                    "from_voice": True,
                })
        except Exception:
            pass

    # 遍历各分片中的 Msg_ 表做全文检索（默认跳过公众号推送分片 biz_message_*）
    by_shard = message_tables_by_shard(acc)
    max_scan_hits = max(limit * 4, 400)
    for db, tables in by_shard.items():
        if not include_official and db.name.startswith("biz_message"):
            continue
        conn = sqlite3.connect(_sqlite_ro_uri(db), uri=True)
        try:
            smap = _sender_map(conn)
            for table in tables:
                chat = tmap.get(table, "")
                if not chat:
                    continue
                if not include_official and _is_official_account(chat):
                    continue
                is_group = chat.endswith("@chatroom")
                sql = (
                    f"SELECT local_id, local_type, create_time, origin_source, "
                    f"real_sender_id, message_content FROM [{table}]"
                )
                if type_set:
                    placeholders = ",".join(str(int(x)) for x in type_set)
                    sql += f" WHERE (local_type & 65535) IN ({placeholders})"
                try:
                    cur = conn.execute(sql)
                except sqlite3.Error:
                    continue
                for lid, ltype, ts, origin, rsid, raw_content in cur:
                    if not raw_content:
                        continue
                    text = _decode_content(raw_content)
                    if not text or q_low not in text.lower():
                        continue
                    base_t = (ltype or 0) & 0xFFFF
                    if kind == "record" and (base_t != 49 or not _is_recordinfo(text)):
                        continue
                    # 剥离群消息发送者前缀后构造简洁摘要
                    sender_wxid = _resolve_row_sender(
                        text, origin, rsid, smap, my_base, self_ids, is_group, chat
                    )
                    clean_text = text
                    m_pre = SENDER_PREFIX_RE.match(clean_text[:100])
                    if m_pre and (
                        m_pre.group(1).startswith("wxid_")
                        or m_pre.group(1).startswith("gh_")
                        or m_pre.group(1).endswith("@chatroom")
                    ):
                        clean_text = clean_text[m_pre.end():]
                    rendered = _fmt(ltype, clean_text) if base_t != 1 else clean_text
                    if q_low not in (rendered or "").lower() and q_low not in clean_text.lower():
                        continue
                    k = (chat, int(ts or 0), int(lid or 0))
                    if k in seen_keys:
                        continue
                    seen_keys.add(k)
                    display_text = (rendered or clean_text).strip()
                    # 围绕命中的关键词截取前后片段，避免整篇长 XML 撑爆
                    pos = display_text.lower().find(q_low)
                    if pos >= 0 and len(display_text) > 160:
                        lo = max(0, pos - 48)
                        hi = min(len(display_text), pos + len(q) + 96)
                        snippet = ("…" if lo > 0 else "") + display_text[lo:hi] + ("…" if hi < len(display_text) else "")
                    else:
                        snippet = display_text[:180] + ("…" if len(display_text) > 180 else "")
                    hits.append({
                        "chat": chat,
                        "chat_display": names.get(chat, chat),
                        "is_group": is_group,
                        "id": int(lid or 0),
                        "ts": int(ts or 0),
                        "kind": KIND_MAP.get(base_t, "text" if base_t == 1 else "other"),
                        "sender_wxid": sender_wxid,
                        "sender_name": names.get(sender_wxid, sender_wxid) if sender_wxid else "",
                        "text": snippet,
                        "from_voice": False,
                    })
                    if len(hits) >= max_scan_hits:
                        break
                if len(hits) >= max_scan_hits:
                    break
        except sqlite3.Error:
            continue
        finally:
            conn.close()
        if len(hits) >= max_scan_hits:
            break

    hits.sort(key=lambda x: (x["ts"], x["id"]), reverse=True)
    total_hits = len(hits)
    truncated = total_hits >= max_scan_hits

    # 按会话聚合命中统计（方便前端快速按联系人过滤搜索结果）
    by_chat_map: dict[str, dict] = {}
    for h in hits:
        c = h["chat"]
        rec = by_chat_map.get(c)
        if rec is None:
            by_chat_map[c] = {
                "chat": c,
                "display": h["chat_display"],
                "is_group": h["is_group"],
                "count": 1,
                "latest_ts": h["ts"],
            }
        else:
            rec["count"] += 1
            if h["ts"] > rec["latest_ts"]:
                rec["latest_ts"] = h["ts"]
    by_chat = sorted(by_chat_map.values(), key=lambda x: (-x["count"], -x["latest_ts"]))[:40]

    return {
        "account": account,
        "q": q,
        "total": total_hits,
        "truncated": truncated,
        "by_chat": by_chat,
        "results": hits[:limit],
    }


@bp.get("/search")
def global_search():
    """全库跨会话全文搜索：支持关键词、消息类型筛选，自动联合搜索本地语音转写。"""
    account = request.args.get("account", "")
    q = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    include_official = request.args.get("include_official", "") in ("1", "true")
    limit_raw = _int_arg("limit", 100)
    if limit_raw is None:
        return jsonify({"error": "limit 参数无效"}), 400
    limit = max(1, min(limit_raw, 300))

    if not q:
        return jsonify({"error": "请输入搜索关键词"}), 400
    if len(q) > 200:
        return jsonify({"error": "搜索关键词过长（≤200 字符）"}), 400
    if kind and kind not in _KIND_TYPES:
        return jsonify({"error": f"kind 参数无效: {kind}"}), 400

    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404

    return jsonify(run_global_search(
        acc, account, q, kind=kind, include_official=include_official, limit=limit,
    ))


@bp.get("/revokes")
def chat_revokes():
    """返回本地防撤回留痕记录（纯只读捕获）。"""
    account = request.args.get("account", "")
    limit = _int_arg("limit", 100)
    if limit is None:
        return jsonify({"error": "limit 参数无效"}), 400
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    from siwx import watch_history
    items = watch_history.list_revokes(account, limit=limit)
    return jsonify({"account": account, "total": len(items), "items": items})


@bp.get("/contact-events")
def contact_events():
    """返回联系人与群聊变动时间轴。"""
    account = request.args.get("account", "")
    limit = _int_arg("limit", 120)
    if limit is None:
        return jsonify({"error": "limit 参数无效"}), 400
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    from siwx import watch_history
    data = watch_history.list_contact_events(account, limit=limit)
    return jsonify({"account": account, **data})
