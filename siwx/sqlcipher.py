"""SQLCipher 4 页级编解码与密钥验证原语。

逻辑参考原 pc_wechat_exp（已验证实现），独立整理：
page_size=4096、AES-256-CBC、HMAC-SHA512、PBKDF2-SHA512×2、
reserve=80、每页 IV 存于 reserve 区前 16 字节、page1 前 16 字节为 salt。
验证一个候选密钥只需文件前 4KB —— 全系统的验证咽喉。
"""
import ctypes
import hashlib
import hmac
import os
import shutil
import struct
import tempfile
import time
from pathlib import Path

from siwx import logger as _slog

PAGE_SZ = 4096
KEY_SZ = 32
SALT_SZ = 16
RESERVE_SZ = 80
IV_SZ = 16
HMAC_SZ = 64
SQLITE_HDR = b"SQLite format 3\x00"


def parse_key(hex_key: str) -> bytes:
    h = hex_key.strip().lower()
    if len(h) != KEY_SZ * 2:
        raise ValueError("密钥长度不是 64 位 hex")
    return bytes.fromhex(h)


def mask_key(k: str) -> str:
    """密钥打码（6+4）。

    下沉到本层（审计核查 C.4）：extract.py 导入 sqlcipher，本层的异常消息
    若要携带打码密钥，反向 import extract 会循环导入。extract.py 改为
    `from siwx.sqlcipher import mask_key`，`extract.mask_key` 名字保持可访问
    （cli.py 依赖）。"""
    if len(k) <= 10:
        return "…"
    return f"{k[:6]}…{k[-4:]}"


def _mac_key(enc_key: bytes, salt: bytes) -> bytes:
    """页 HMAC 密钥：PBKDF2-HMAC-SHA512(enc_key, salt^0x3A, 2) → 32 字节。

    与 verify_enc_key 同一套参数——加解密两侧必须共用，否则 WeChat 认不出
    写出来的库。
    """
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=KEY_SZ)


def verify_enc_key(enc_key: bytes, page1: bytes) -> bool:
    """SQLCipher 4 page-1 HMAC 校验（恒时比较）。"""
    if len(page1) < PAGE_SZ:
        return False
    salt = page1[:SALT_SZ]
    mac_key = _mac_key(enc_key, salt)
    hmac_data = page1[SALT_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
    stored = page1[PAGE_SZ - HMAC_SZ:]
    hm = hmac.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    return hmac.compare_digest(hm.digest(), stored)


class DbEntry:
    __slots__ = ("rel", "path", "size", "salt_hex", "page1")

    def __init__(self, rel, path, size, salt_hex, page1):
        self.rel = rel
        self.path = path
        self.size = size
        self.salt_hex = salt_hex
        self.page1 = page1


_READ_PAGE1_DELAYS = (0.03, 0.06, 0.12)
_REPLACE_RETRY_DELAYS = (0.08, 0.14, 0.24, 0.38, 0.60)  # 共最多 6 次尝试，退避 0.08s~0.60s


def _read_page1_win32_shared(path: Path) -> bytes | None:
    """Windows 下通过 CreateFileW(FILE_SHARE_READ|WRITE|DELETE) 仅只读前 4096 字节，不复制整库。"""
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        CreateFileW = kernel32.CreateFileW
        ReadFile = kernel32.ReadFile
        CloseHandle = kernel32.CloseHandle

        CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        CreateFileW.restype = ctypes.c_void_p
        ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        ReadFile.restype = ctypes.c_int
        CloseHandle.argtypes = [ctypes.c_void_p]
        CloseHandle.restype = ctypes.c_int

        GENERIC_READ = 0x80000000
        FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x80
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        handle = CreateFileW(
            str(path), GENERIC_READ, FILE_SHARE_ALL,
            None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None,
        )
        if not handle or handle == INVALID_HANDLE_VALUE:
            return None
        try:
            buf = ctypes.create_string_buffer(PAGE_SZ)
            n_read = ctypes.c_uint32(0)
            ok = ReadFile(handle, buf, PAGE_SZ, ctypes.byref(n_read), None)
            if not ok or n_read.value < PAGE_SZ:
                return None
            return buf.raw[:n_read.value]
        finally:
            CloseHandle(handle)
    except Exception:
        return None


def _read_page1(path: Path):
    """读取数据库文件前 4096 字节；遇瞬时锁仅做轻量短退避与只读共享读取，严禁整库拷贝。"""
    page1 = None
    max_attempts = len(_READ_PAGE1_DELAYS) + 1
    for attempt in range(max_attempts):
        try:
            with open(path, "rb") as f:
                page1 = f.read(PAGE_SZ)
            break
        except OSError:
            if os.name == "nt":
                shared_data = _read_page1_win32_shared(path)
                if shared_data is not None:
                    page1 = shared_data
                    break
            if attempt < len(_READ_PAGE1_DELAYS):
                time.sleep(_READ_PAGE1_DELAYS[attempt])
            else:
                return None
    if not page1 or len(page1) < PAGE_SZ or page1.count(0) == PAGE_SZ:
        return None
    return page1


def _replace_with_retry(src: Path, dst: Path, *, max_attempts: int = 6) -> None:
    """原子替换封装：针对 Windows NTFS 独占锁（PermissionError/共享冲突）做指数退避重试。"""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            if attempt > 0:
                _slog.detailed("cipher", f"os.replace 第 {attempt + 1} 次重试成功 dst={dst.name}")
            return
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise
        except (PermissionError, OSError) as e:
            winerr = getattr(e, "winerror", None)
            retryable = (
                isinstance(e, PermissionError)
                or winerr in (5, 32, 33)
                or os.name == "nt"
            )
            if not retryable or attempt + 1 >= attempts:
                raise
            delay = _REPLACE_RETRY_DELAYS[min(attempt, len(_REPLACE_RETRY_DELAYS) - 1)]
            time.sleep(delay)


def collect_db_files(db_dir: str):
    """递归收集 db_storage 下全部 .db（排除 -wal/-shm）。"""
    root = Path(db_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"目录不存在: {db_dir}")
    out = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if not name.endswith(".db") or name.endswith("-wal") or name.endswith("-shm"):
                continue
            p = Path(dirpath) / name
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size < PAGE_SZ:
                continue
            page1 = _read_page1(p)
            if page1 is None:
                continue
            rel = str(p.relative_to(root))
            out.append(DbEntry(rel, p, size, page1[:SALT_SZ].hex(), page1))
    out.sort(key=lambda e: e.rel)
    return out


# 陈旧 `.part` 的判定年龄（秒）：池中断/进程被杀留下的半成品超过该时长才清理
STALE_PART_MAX_AGE = 3600


def _clean_stale_parts(dst: Path) -> None:
    """清理同目标的陈旧解密临时文件（P3-6）。

    decrypt_database 用 mkstemp 生成 `<dst>.<随机>.part`；进程被杀/进程池中断时
    残留文件永远不会被 os.replace 消费，会一直占着磁盘。只删 mtime 超过
    STALE_PART_MAX_AGE 的项——刚创建或并发中的新文件不能碰（另一线程/进程可能
    正在写同一个目标），清理失败也只留待下一轮。
    """
    try:
        candidates = list(dst.parent.glob(dst.name + ".*.part"))
    except OSError:
        return
    if not candidates:
        return
    now = time.time()
    removed = 0
    for p in candidates:
        try:
            if now - p.stat().st_mtime <= STALE_PART_MAX_AGE:
                continue
            p.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        _slog.detailed("cipher",
                       f"清理陈旧解密临时文件 {removed} 个（dst={dst.name}）")


def _wal_checksum(buf: bytes, s0: int, s1: int, big_endian: bool):
    """计算 SQLite WAL 累计校验和（每 8 字节一组，兼容小端/大端魔数）。"""
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, buf):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _verify_wal_page_hmac(mac_key: bytes, pgno: int, page: bytes, salt: bytes) -> bool:
    """校验 WAL 帧内单页的 SQLCipher 4 HMAC-SHA512（防止合并并发撕裂页）。"""
    if len(page) != PAGE_SZ:
        return False
    if pgno == 1:
        if page[:SALT_SZ] != salt:
            return False
        hmac_data = page[SALT_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
    else:
        hmac_data = page[: PAGE_SZ - RESERVE_SZ + IV_SZ]
    stored = page[PAGE_SZ - HMAC_SZ:]
    hm = hmac.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    return hmac.compare_digest(hm.digest(), stored)


def _read_wal_bytes(wal_path: Path):
    """读取 -wal 文件原始字节；被进程占用时复制到临时文件再读。"""
    if not wal_path.is_file():
        return None
    try:
        return wal_path.read_bytes()
    except OSError:
        tmp = None
        try:
            fd, name = tempfile.mkstemp(prefix="siwx_wal_", suffix=".tmp")
            os.close(fd)
            tmp = Path(name)
            shutil.copy2(wal_path, tmp)
            return tmp.read_bytes()
        except OSError:
            return None
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def _read_wal_header(wal_path: Path) -> bytes:
    """快速读取 -wal 文件前 32 字节头（用于并发 checkpoint 变更检测）。"""
    if not wal_path.is_file():
        return b""
    try:
        with open(wal_path, "rb") as f:
            return f.read(32)
    except OSError:
        return b""


def _read_wal_committed(src: Path, salt: bytes, enc_key: bytes):
    """解析同目录下 SQLCipher 4 的 -wal 文件，提取所有已提交事务的最新加密页。

    严格遵循 SQLite WAL 事务边界：
      - 校验 32 字节 WAL 头魔数、页长（4096）与头校验和；
      - 逐帧校验 salt1/salt2 与累计校验和，遇到旧轮次残留帧或截断立即停止；
      - 仅在遇到 db_size > 0（事务提交帧）且整批帧通过 SQLCipher 4 HMAC 验真后
        才合入结果，彻底规避未提交事务与并发写撕裂。

    返回 (committed_pages: dict[pgno, bytes], committed_db_size: int, wal_hdr_32: bytes)。
    """
    wal_path = src.with_name(src.name + "-wal")
    data = _read_wal_bytes(wal_path)
    if not data or len(data) < 32:
        return {}, 0, b""
    hdr = data[:32]
    frame_sz = 24 + PAGE_SZ
    if len(data) < 32 + frame_sz:
        return {}, 0, hdr

    magic, _ver, pgsz, _ckpt, s1, s2, c1, c2 = struct.unpack(">8I", hdr)
    if magic not in (0x377F0682, 0x377F0683) or pgsz != PAGE_SZ:
        return {}, 0, hdr
    big_endian = (magic == 0x377F0683)
    hc1, hc2 = _wal_checksum(hdr[:24], 0, 0, big_endian)
    if (hc1, hc2) != (c1, c2):
        return {}, 0, hdr

    mac_key = _mac_key(enc_key, salt)
    rc1, rc2 = hc1, hc2
    pos = 32
    pending = {}
    committed = {}
    committed_db_sz = 0
    total_len = len(data)

    while pos + frame_sz <= total_len:
        fh = data[pos: pos + 24]
        pgno, db_sz, fs1, fs2, fc1, fc2 = struct.unpack(">6I", fh)
        if fs1 != s1 or fs2 != s2 or pgno == 0:
            break
        page = data[pos + 24: pos + frame_sz]
        rc1, rc2 = _wal_checksum(fh[:8], rc1, rc2, big_endian)
        rc1, rc2 = _wal_checksum(page, rc1, rc2, big_endian)
        if (rc1, rc2) != (fc1, fc2):
            break
        pending[pgno] = page
        if db_sz > 0:
            # 事务提交点：整批帧全部通过 SQLCipher 4 HMAC 验真才合并
            if all(_verify_wal_page_hmac(mac_key, pno, pb, salt) for pno, pb in pending.items()):
                committed.update(pending)
                committed_db_sz = db_sz
                pending.clear()
            else:
                _slog.warn("cipher", f"WAL 提交事务 HMAC 校验未通过 src={src.name}，截断于上一完整事务")
                pending.clear()
                break
        pos += frame_sz

    if committed_db_sz > 0:
        committed = {pno: pb for pno, pb in committed.items() if pno <= committed_db_sz}
    return committed, committed_db_sz, hdr


def _open_src_for_read(src: Path):
    """打开源加密库只读流；若被微信占用则复制到唯一临时文件再打开。"""
    try:
        return open(src, "rb", buffering=8 * 1024 * 1024), None
    except OSError:
        # 同 _read_page1：唯一临时名，避免同进程并发撞名互相覆盖。
        # 审计 §3.3/核查 B1：三段失败分开抛，错误消息区分「建临时文件失败 /
        # 复制失败 / 打开副本失败」，不再混为同一个裸 raise。
        try:
            fd, name = tempfile.mkstemp(prefix="siwx_db_", suffix=".tmp")
        except OSError as e:
            raise OSError(f"创建临时文件失败（源库 {src} 被占用且无法建临时副本）: {e}") from e
        os.close(fd)
        tmp_copy = Path(name)
        try:
            shutil.copy2(src, tmp_copy)
        except OSError as e:
            tmp_copy.unlink(missing_ok=True)
            raise OSError(f"复制 {src} 到临时文件失败: {e}") from e
        try:
            return open(tmp_copy, "rb", buffering=8 * 1024 * 1024), tmp_copy
        except OSError as e:
            tmp_copy.unlink(missing_ok=True)
            raise OSError(f"打开 {src} 的临时副本失败: {e}") from e


def decrypt_database(src: Path, dst: Path, enc_key: bytes, progress=None) -> int:
    """流式整库解密（支持自动合并 -wal 已提交帧）：页读 → AES-256-CBC → 明文 SQLite 写出。

    优化（v0.3.2）:
    - 内联 CBC XOR：消除函数调用开销（~9% 提升）
    - 预计算常量：CT_LEN 提到循环外
    - 进度回调降频：每 100 页回调一次

    优化（CBC 链式 XOR）:
    - 由「大整数 ``from_bytes``/``to_bytes``」改为 pycryptodome 的 C 实现
      ``strxor.strxor``，输出字节级等价。

    WAL 实时合并：
    - 若同目录存在有效且已提交的 `<src>-wal` 加密帧，自动按最新提交事务覆盖对应页，
      并在读取前后核对 WAL 头防止并发 checkpoint 竞态；无有效 WAL 帧时走原极速流式路径。
    """
    from Crypto.Cipher import AES
    from Crypto.Util import strxor

    src = Path(src)
    dst = Path(dst)
    wal_path = src.with_name(src.name + "-wal")
    max_attempts = 2

    for attempt in range(max_attempts):
        fin, tmp_copy = _open_src_for_read(src)
        tmp_out = None
        try:
            size = os.fstat(fin.fileno()).st_size
            if size < PAGE_SZ:
                raise ValueError("文件不足一页")
            page1 = fin.read(PAGE_SZ)
            if not verify_enc_key(enc_key, page1):
                raise ValueError(
                    f"page1 HMAC 验证失败（密钥不匹配） src={src.name} "
                    f"salt={page1[:SALT_SZ].hex()} key={mask_key(enc_key.hex())}"
                )
            salt = page1[:SALT_SZ]
            wal_pages, wal_db_sz, wal_hdr_before = _read_wal_committed(src, salt, enc_key)
            main_pages = (size + PAGE_SZ - 1) // PAGE_SZ
            if wal_pages and wal_db_sz > 0:
                total_pages = max(wal_db_sz, max(wal_pages))
                # 合并 WAL 时重新从主库打开一次快照，确保主库视图不早于 WAL 读取
                fin.close()
                if tmp_copy:
                    try:
                        tmp_copy.unlink(missing_ok=True)
                    except OSError:
                        pass
                    tmp_copy = None
                fin, tmp_copy = _open_src_for_read(src)
                size = os.fstat(fin.fileno()).st_size
                main_pages = (size + PAGE_SZ - 1) // PAGE_SZ
                page1 = fin.read(PAGE_SZ)
                if len(page1) < PAGE_SZ:
                    raise ValueError("文件不足一页")
            else:
                wal_pages = {}
                total_pages = main_pages

            dst.parent.mkdir(parents=True, exist_ok=True)
            _clean_stale_parts(dst)   # 上一次中断残留（>1h）先清掉，再建新 .part
            fd, _tmp_name = tempfile.mkstemp(prefix=dst.name + ".", suffix=".part",
                                            dir=dst.parent)
            os.close(fd)
            tmp_out = Path(_tmp_name)

            try:
                fout = open(tmp_out, "wb", buffering=8 * 1024 * 1024)
            except OSError as e:
                raise OSError(f"输出临时文件创建失败 dst={dst}: {e}") from e

            with fout:
                aes = AES.new(enc_key, AES.MODE_ECB)
                body_len = PAGE_SZ - RESERVE_SZ  # 4016
                CT_LEN = body_len - SALT_SZ      # 4000
                aes_dec = aes.decrypt
                xor = strxor.strxor              # C 实现，等长入参
                zeros = b"\x00" * RESERVE_SZ
                zero_page = b"\x00" * PAGE_SZ

                # 页 1：优先使用 WAL 最新提交的第 1 页
                p1_enc = wal_pages.get(1, page1)
                iv = p1_enc[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
                ct = p1_enc[SALT_SZ: body_len]
                pt = xor(iv + ct[:CT_LEN - 16], aes_dec(ct))
                fout.write(SQLITE_HDR)
                fout.write(pt)
                fout.write(zeros)
                if progress:
                    progress(1, total_pages)

                if not wal_pages:
                    # 无有效 WAL 帧：保持原版零开销流式路径
                    for pgno, chunk in enumerate(iter(lambda: fin.read(PAGE_SZ), b""), start=2):
                        if len(chunk) < PAGE_SZ:
                            chunk = chunk + b"\x00" * (PAGE_SZ - len(chunk))
                        iv = chunk[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
                        ct = chunk[:body_len]
                        pt = xor(iv + ct[:len(ct) - 16], aes_dec(ct))
                        fout.write(pt)
                        fout.write(zeros)
                        if progress and pgno % 100 == 0:
                            progress(pgno, total_pages)
                else:
                    # 存在已提交 WAL 帧：逐页合并覆盖并按 wal_db_sz 控制最终页数
                    for pgno in range(2, total_pages + 1):
                        main_chunk = fin.read(PAGE_SZ) if pgno <= main_pages else b""
                        chunk = wal_pages.get(pgno)
                        if chunk is None:
                            if not main_chunk:
                                fout.write(zero_page)
                                if progress and pgno % 100 == 0:
                                    progress(pgno, total_pages)
                                continue
                            chunk = main_chunk
                            if len(chunk) < PAGE_SZ:
                                chunk = chunk + b"\x00" * (PAGE_SZ - len(chunk))
                        iv = chunk[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
                        ct = chunk[:body_len]
                        pt = xor(iv + ct[:len(ct) - 16], aes_dec(ct))
                        fout.write(pt)
                        fout.write(zeros)
                        if progress and pgno % 100 == 0:
                            progress(pgno, total_pages)
                if progress:
                    progress(total_pages, total_pages)

            # 若合并了 WAL 且读取期间微信恰好发生 checkpoint 重置 WAL 头，则重试一次保证一致性
            if wal_pages and attempt + 1 < max_attempts:
                wal_hdr_after = _read_wal_header(wal_path)
                if wal_hdr_after != wal_hdr_before:
                    _slog.detailed("cipher", f"检测到 WAL 头在解密期间变更 src={src.name}，重试一次")
                    continue

            _replace_with_retry(tmp_out, dst)   # 原子替换（含 Windows 独占锁退避重试），成功后才覆盖旧明文库
            tmp_out = None
            # 清理输出目录中可能由只读打开残留的旧 -wal/-shm，避免 SQLite 读到过期页
            for suffix in ("-wal", "-shm"):
                try:
                    dst.with_name(dst.name + suffix).unlink(missing_ok=True)
                except OSError:
                    pass
            if wal_pages:
                _slog.detailed("cipher", f"已合并 WAL 帧 {len(wal_pages)} 页 → {dst.name}（总 {total_pages} 页）")
            return total_pages
        finally:
            fin.close()
            if tmp_copy:
                try:
                    tmp_copy.unlink(missing_ok=True)
                except OSError:
                    pass
            if tmp_out is not None:
                try:
                    tmp_out.unlink(missing_ok=True)   # 失败或重试路径清理半成品
                except OSError:
                    pass


def encrypt_database(src: Path, dst: Path, enc_key: bytes, salt: bytes = None,
                     progress=None) -> int:
    """流式整库加密：明文 SQLite → SQLCipher 4 密文（decrypt_database 的逆运算）。

    写入微信源库时**必须传原库的 salt**：salt 是密钥库的主键（keystore 以
    salt_hex 索引密钥），salt 变了等于给同一个库换了个身份——密钥库条目、
    缓存清单全部对不上。加密器不替调用方做这个决定，由调用方显式传入。

    页面布局（与 decrypt_database 严格对称）：
      第 1 页：[salt 16][密文 4000][reserve: IV 16 + HMAC 64]
      其余页：[密文 4016][reserve: IV 16 + HMAC 64]
      密文区 = AES-256-CBC(body)，IV 每页随机；HMAC-SHA512 覆盖
      「密文 + IV」（页 1 从 salt 之后开始），末尾追加小端页号。

    明文侧：reserve 区保持 SQLite 的 80 字节保留空间（零），故明文页长
    4096、数据区 4016（第 1 页前 16 字节是 "SQLite format 3\\0" 文件头）。

    返回总页数。写入同样是「临时文件 + 原子替换」，中途失败不会留下半个
    目标文件。
    """
    from Crypto.Cipher import AES

    src = Path(src)
    dst = Path(dst)
    if len(enc_key) != KEY_SZ:
        raise ValueError("密钥长度不是 32 字节")
    if salt is None:
        salt = os.urandom(SALT_SZ)
    if len(salt) != SALT_SZ:
        raise ValueError("salt 长度不是 16 字节")

    tmp_out = None
    try:
        fin = open(src, "rb", buffering=8 * 1024 * 1024)
    except OSError as e:
        raise OSError(f"打开明文库失败 src={src}: {e}") from e
    try:
        size = os.fstat(fin.fileno()).st_size
        if size < PAGE_SZ:
            raise ValueError("明文库不足一页")
        head = fin.read(PAGE_SZ)
        if head[:len(SQLITE_HDR)] != SQLITE_HDR:
            raise ValueError(f"不是 SQLite 明文库 src={src.name}")
        # 页布局防线：SQLCipher 解密产物的 reserved 恒为 80（header offset 20），
        # 加密按「数据区 4016 + reserve 80」切分。reserved 非 80 的 SQLite 库
        # （原生建的默认 0）页尾 80 字节是真实数据——照常加密会静默砍掉它
        # （实测 fixture 库 malformed）。硬拒绝，防止把损坏库写回微信。
        if head[20] != RESERVE_SZ:
            raise ValueError(
                f"明文库 header reserved={head[20]}（应为 {RESERVE_SZ}）"
                f"——不是 SQLCipher 解密产物，拒绝加密 src={src.name}")
        mac_key = _mac_key(enc_key, salt)

        dst.parent.mkdir(parents=True, exist_ok=True)
        total_pages = (size + PAGE_SZ - 1) // PAGE_SZ
        fd, _tmp_name = tempfile.mkstemp(prefix=dst.name + ".", suffix=".enc.part",
                                        dir=dst.parent)
        os.close(fd)
        tmp_out = Path(_tmp_name)
        try:
            fout = open(tmp_out, "wb", buffering=8 * 1024 * 1024)
        except OSError as e:
            raise OSError(f"输出临时文件创建失败 dst={dst}: {e}") from e

        with fout:
            # 第 1 页：数据区跳过 16 字节 SQLite 文件头
            iv = os.urandom(IV_SZ)
            body = head[SALT_SZ: PAGE_SZ - RESERVE_SZ]
            ct = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(body)
            hm = hmac.new(mac_key, ct + iv, hashlib.sha512)
            hm.update(struct.pack("<I", 1))
            fout.write(salt + ct + iv + hm.digest())
            if progress:
                progress(1, total_pages)

            for pgno, chunk in enumerate(iter(lambda: fin.read(PAGE_SZ), b""), start=2):
                if len(chunk) < PAGE_SZ:
                    chunk = chunk + b"\x00" * (PAGE_SZ - len(chunk))
                iv = os.urandom(IV_SZ)
                body = chunk[:PAGE_SZ - RESERVE_SZ]
                ct = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(body)
                hm = hmac.new(mac_key, ct + iv, hashlib.sha512)
                hm.update(struct.pack("<I", pgno))
                fout.write(ct + iv + hm.digest())
                if progress and pgno % 100 == 0:
                    progress(pgno, total_pages)
            if progress:
                progress(total_pages, total_pages)
        _replace_with_retry(tmp_out, dst)   # 原子替换（含 Windows 独占锁退避重试）
        tmp_out = None
        return total_pages
    finally:
        fin.close()
        if tmp_out is not None:
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
