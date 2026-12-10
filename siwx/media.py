"""媒体解密 —— 按需解密 + 内存缓存（程序关闭即消失，明文不落盘）。

原理见 docs/media-decryption-principles.md：
- V2 = AES-128-ECB 头部 + 16 字节分隔 + 单字节 XOR 尾部；账号级密钥由
  MMKV kvcomm 文件名的 code 离线派生：MD5(str(code)+清洗后wxid)[:16]。
- V1 = 固定 key；V0 = 单字节 XOR 自动检测。
- 图片路径解析：消息 XML md5 → hardlink.db → 存储根 + msg/attach/.../Img/<file_name>
"""
import atexit
import base64
import hashlib
import json
import os
import platform
import queue
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from Crypto.Cipher import AES

from siwx import logger as _media_logger

V2_MAGIC = b"\x07\x08V2\x08\x07"
V1_MAGIC = b"\x07\x08V1\x08\x07"
V1_FIXED_KEY = b"cfcd208495d565ef"          # 社区已知固定 key（原项目记录）
DEFAULT_XOR = 0xC9


def _default_event(msg: str) -> None:
    """媒体诊断事件默认进结构化轨（审计 §2.2）：CLI/serve 下开 Debug 均可见，
    不再是 no-op。serve 模式由 server 再叠加 TUI 实时输出。
    ring=False：图片三级来源诊断是逐张埋点，只进文件轨防冲环形缓冲。"""
    try:
        _media_logger.detailed("media", str(msg), ring=False)
    except Exception:
        pass


# 事件钩子：默认结构化轨；serve 模式下由 server 注入 TUI 双写
event = _default_event

_IMAGE_SIGS = (
    (b"\xff\xd8\xff", "jpeg", "image/jpeg"),
    (b"\x89PNG", "png", "image/png"),
    (b"GIF8", "gif", "image/gif"),
    (b"RIFF", "webp", "image/webp"),
    (b"wxgf", "wxgf", "image/wxgf"),
)

# ── 内存缓存（程序关闭即释放，不落盘） ──────────────────────────────
_IMG_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_IMG_CACHE_MAX = 200            # 条数上限（第二道闸；字节预算才是主闸）
# P1-7：字节预算。条数上限挡不住大图——聊天页每张都带 hq=1 高清原图
# （中位几百 KB、可达数 MB），200 张 × 数 MB 就是数百 MB 到 GB 级常驻。
# 缓存条目存转码后的编码字节串，len(body) 即真实主体占用；hq 高清与
# 缩略图走同一缓存、同一口径。与 api_chat._decoded_cache_put（256MB）
# 同一套"字节预算 + LRU"先例。
_IMG_CACHE_MAX_BYTES = 128 * 1024 * 1024
_IMG_CACHE_BYTES = 0            # 当前缓存字节总量（受 _IMG_CACHE_LOCK 保护）
# LRU OrderedDict 的 move_to_end / popitem 并发调用会损坏内部链表
# （最坏返回错误图片字节），Web API 多线程访问必须持锁
_IMG_CACHE_LOCK = threading.Lock()


def _img_cache_put(cache_key: str, body: bytes, ctype: str) -> None:
    """写入图片缓存并维持条数 + 字节双预算（P1-7）。

    同键替换先扣旧占用再计新占用；超预算按 LRU 淘汰。单条就超预算时
    会被自身淘汰（缓存为空）——与 _decoded_cache_put 同策略：预算是硬闸，
    不因单条超限放水，GB 级单图本就不该常驻。
    """
    global _IMG_CACHE_BYTES
    with _IMG_CACHE_LOCK:
        old = _IMG_CACHE.pop(cache_key, None)
        if old is not None:
            _IMG_CACHE_BYTES -= len(old[0])
        _IMG_CACHE[cache_key] = (body, ctype)
        _IMG_CACHE_BYTES += len(body)
        while _IMG_CACHE and (
                len(_IMG_CACHE) > _IMG_CACHE_MAX
                or _IMG_CACHE_BYTES > _IMG_CACHE_MAX_BYTES):
            _k, (_b, _ct) = _IMG_CACHE.popitem(last=False)
            _IMG_CACHE_BYTES -= len(_b)
        if _IMG_CACHE_BYTES < 0:      # 防御：计数永不为负
            _IMG_CACHE_BYTES = 0

# media_key.json 的"读-改-写"线程锁（跨进程由 _save_key_cache 的唯一临时名兜）
_KEY_CACHE_LOCK = threading.Lock()

# media_backup.py 全量备份目录的 md5 → 文件路径索引。全量导出/批量浏览
# 时同一个备份目录会被反复查（同一张图可能被多条消息引用），每次都现场
# rglob 六种扩展名等于把整棵目录树重新遍历一遍。按 backup_root 路径缓存
# 索引，构建一次、后续复用；索引只存路径，不常驻图片字节本身。
_BACKUP_INDEX: dict = {}
_BACKUP_INDEX_LOCK = threading.Lock()


def _backup_index_for(backup_root: Path) -> dict:
    key = str(backup_root)
    with _BACKUP_INDEX_LOCK:
        idx = _BACKUP_INDEX.get(key)
        if idx is not None:
            return idx
        idx = {}
        for p in backup_root.rglob("*"):
            if not p.is_file():
                continue
            name = p.name
            if len(name) >= 32:
                md5 = name[:32]
                if all(c in "0123456789abcdef" for c in md5):
                    idx.setdefault(md5, []).append(p)
        _BACKUP_INDEX[key] = idx
        return idx

# cache 根目录的进程内 memo：带 TTL，避免微信目录中途出现/消失时长期失真
_CACHE_ROOTS_MEMO: dict = {}
_CACHE_ROOTS_TTL = 60.0

# 派生密钥持久缓存（只有密钥，没有明文）
_KEY_FILE_NAME = "media_key.json"
# 已成功收紧到 0600 的 media_key 路径（P3-22；_tighten_key_perms 的 memo）
_KEY_PERMS_TIGHTENED = set()


def _tighten_key_perms(p: Path) -> None:
    """非 Windows 把 media_key.json 收紧到 0600（P3-22，失败只留痕）。

    Windows 无 POSIX 权限位（见 _save_key_cache 的残余风险说明），
    P3-22 决策是"不做 DPAPI，只收紧权限"，因此这里直接跳过。
    成功收紧过的路径记进 memo：candidate_keys 每张图都会调 _key_file()，
    不必每次都 chmod 一遍。
    """
    if os.name == "nt":
        return
    key = str(p)
    if key in _KEY_PERMS_TIGHTENED:
        return
    try:
        if p.is_file():
            p.chmod(0o600)
            _KEY_PERMS_TIGHTENED.add(key)
    except OSError as e:
        try:
            _media_logger.detailed(
                "media", f"media_key 权限收紧失败 {p}: {type(e).__name__}: {e}")
        except Exception:
            pass


def _key_file() -> Path:
    """派生密钥缓存位置：系统数据目录（与 cwd / 安装位置解耦，issue #11）。"""
    try:
        from siwx.paths import data_dir
        p = data_dir() / "media_key.json"
    except Exception:
        base = (os.environ.get("LOCALAPPDATA")
                or os.environ.get("USERPROFILE")
                or str(Path(tempfile.gettempdir())))
        p = Path(base) / "stories-in-wx" / "media_key.json"
    # P3-22：旧版本落下的文件权限可能是 0644，定位到之后顺手收紧一次
    _tighten_key_perms(p)
    return p


def _load_key_cache() -> dict:
    try:
        return json.loads(_key_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:
        # 审计 §4.4：区分"缓存损坏"与"缓存没坏但密钥不对"——损坏只是少了一条
        # 密钥来源（candidate_keys 还有 kvcomm 派生兜底），但要可见
        try:
            _media_logger.detailed("media", f"密钥缓存读取失败: {type(e).__name__}")
        except Exception:
            pass
        return {}


def _save_key_cache(cache: dict) -> None:
    """原子写入密钥缓存：唯一临时名 + os.replace。

    旧实现用固定 media_key.tmp：导出是多进程（每会话重建 Pool）、Web API 是
    threading=True，两个写者会抢同一个临时文件（os.replace 抛
    FileNotFoundError / Windows PermissionError），或交错写出半个 JSON ——
    缓存损坏后所有账号的派生密钥一起丢，下次全部走"V2 密钥未命中"。
    唯一临时名把"多个写者"这一条彻底消掉；os.replace 本身仍是原子的。

    P3-22 残余风险：文件内容仍是明文 {"aes":…,"xor":…}（Windows 不做 DPAPI，
    决策见 docs/fix-list-2026-10-23.md）。非 Windows 保存后 chmod 0600；
    Windows 只能依赖 %LOCALAPPDATA% 的 ACL —— 同机同用户进程可读，这是
    已接受的残余风险，授权模型见 THREAT_MODEL.md。
    """
    p = _key_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cache, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent),
                                    prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_name, p)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _tighten_key_perms(p)


def clean_wxid(wxid: str) -> str:
    parts = wxid.split("_")
    if wxid.startswith("wxid_") and len(parts) >= 3:
        return "_".join(parts[:2])
    return wxid


def wxid_key_variants(wxid_full: str) -> list:
    """媒体密钥派生用的账号名候选（去重保序）。

    WeChat 4.x 数据目录名是 `<username>_<4位hex>`（如 wxid_demo_d29b、
    alias_9d93），密钥按真实 username 派生。wxid_ 前缀账号由 clean_wxid
    剥前两段即可；自定义微信号（alias_9d93 这类）此前不做任何清洗，
    按目录名派生必然错号 → 该账号全部图片 V2 解密失败。这里统一给出
    [clean, 剥尾部4位hex, 原样] 三个候选，多试一个 md5 的代价远小于漏。
    """
    out = [clean_wxid(wxid_full)]
    m = re.match(r"^(.+)_[0-9a-f]{4}$", wxid_full)
    if m and m.group(1) not in out:
        out.append(m.group(1))
    if wxid_full not in out:
        out.append(wxid_full)
    return out


def find_kvcomm_codes() -> list:
    """扫全部 kvcomm 目录提取 code。"""
    import glob
    codes = set()
    # net_1/net_2 等多网络配置文件目录与 net/ 平级，各账号的 code 可能
    # 落在不同 net* 下（实测一账号 code 只在 net_1/kvcomm → 此前恒扫不到，
    # 该账号全部图片解不开）。
    #
    # P3-4：硬编码 C:/Users/*/AppData 只在"微信装在 C 盘默认用户目录"时成立
    # （用户目录在 D 盘、漫游目录被重定向都扫不到）。优先用 %APPDATA% 拼真实
    # Tencent 路径；环境变量缺失/为空时才退回旧通配符兜底。
    pats = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        tencent = appdata.replace("\\", "/").rstrip("/") + "/Tencent"
        pats += [
            f"{tencent}/xwechat/net*/kvcomm/key_*_*.statistic",
            f"{tencent}/xwechat/ilink/kvcomm/key_*_*.statistic",
            f"{tencent}/WeChat/*/kvcomm/key_*_*.statistic",
        ]
    pats += [
        r"C:/Users/*/AppData/Roaming/Tencent/xwechat/net*/kvcomm/key_*_*.statistic",
        r"C:/Users/*/AppData/Roaming/Tencent/xwechat/ilink/kvcomm/key_*_*.statistic",
        r"C:/Users/*/AppData/Roaming/Tencent/WeChat/*/kvcomm/key_*_*.statistic",
    ]
    if platform.system() == "Darwin":
        # macOS 的 kvcomm 落盘位置在各 WeChat 沙箱容器下，文件名格式与
        # Windows 版一致（key_<code>_<...>.statistic）。此前只扫 Windows
        # 路径 → macOS 上本函数恒空集 → candidate_keys() 恒无候选 →
        # 账号级媒体密钥永远推导不出来，所有聊天/朋友圈图片都解不开
        # （P0-1，吸收自 PR #28）。容器名按含 "wechat" 匹配而非硬编码，
        # 与 discover.find_wechat_data_dirs() 一致，兼容改名/马甲包。
        containers = Path.home() / "Library" / "Containers"
        try:
            entries = [e for e in containers.iterdir()
                       if e.is_dir() and "wechat" in e.name.lower()]
        except OSError:
            entries = []
        for entry in entries:
            data = entry / "Data"
            pats += [
                str(data / "Documents" / "app_data" / "net" / "kvcomm" / "key_*_*.statistic"),
                str(data / "Documents" / "app_data" / "ilink" / "kvcomm" / "key_*_*.statistic"),
                str(data / "Documents" / "app_data" / "roam" / "ilink" / "kvcomm" / "key_*_*.statistic"),
                str(data / "Documents" / "app_data" / "radium" / "ilink" / "*" / "kvcomm" / "key_*_*.statistic"),
                str(data / ".wxapplet" / "ilink" / "*" / "kvcomm" / "key_*_*.statistic"),
            ]
    for pat in pats:
        for f in glob.glob(pat):
            m = re.match(r".*[\\/]key_(\d+)_", f.replace("\\", "/"))
            if m:
                codes.add(int(m.group(1)))
    return sorted(codes)


def _image_sig(data: bytes):
    for sig, ext, ctype in _IMAGE_SIGS:
        if data.startswith(sig):
            return ext, ctype
    return None, None


# ── wxgf → 图片：调用微信自带的 VoipEngine.dll（wxam_dec_wxam2pic_5） ──
# 实测该 DLL 在长驻进程内会随机 access violation（crash.log 2026-10-05 21:51：
# 两线程同入 DLL，整个服务进程被带走；同一输入在干净进程里必成功）。
# 因此转码固定在一次性子进程进行：崩溃只死子进程，主服务无感，且可安全重试。

_VOIP_DLL_MISSING = False   # 审计 §4.4：DLL 缺失告警每进程只发一次

_WXGF_WORKER = r'''
import base64, ctypes, os, sys

dll_path = sys.argv[1]
data = sys.stdin.buffer.read()
os.add_dll_directory(os.path.dirname(dll_path))
voip = ctypes.WinDLL(dll_path)
fn = voip.wxam_dec_wxam2pic_5
fn.argtypes = [ctypes.c_int64, ctypes.c_int, ctypes.c_int64,
               ctypes.POINTER(ctypes.c_int), ctypes.c_int64]
fn.restype = ctypes.c_int64

class _Cfg(ctypes.Structure):
    _fields_ = [("mode", ctypes.c_int), ("reserved", ctypes.c_int)]

# 只接受转码产物；wxgf→wxgf 无意义（透传正是要消灭的行为）
_SIGS = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF")
max_out = 52 * 1024 * 1024
for mode in (0, 3):
    cfg = _Cfg(mode, 0)
    in_buf = ctypes.create_string_buffer(data, len(data))
    out_buf = ctypes.create_string_buffer(max_out)
    out_sz = ctypes.c_int(max_out)
    try:
        ret = fn(ctypes.addressof(in_buf), len(data),
                 ctypes.addressof(out_buf), ctypes.byref(out_sz),
                 ctypes.addressof(cfg))
    except Exception:
        continue
    if ret == 0 and out_sz.value > 0:
        cand = out_buf.raw[:out_sz.value]
        if cand.startswith(_SIGS):
            sys.stdout.buffer.write(base64.b64encode(cand))
            sys.exit(0)
sys.exit(1)
'''


_WXGF_DAEMON = r'''
import base64, ctypes, json, os, sys

dll_path = sys.argv[1]
try:
    os.add_dll_directory(os.path.dirname(dll_path))
    voip = ctypes.WinDLL(dll_path)
    fn = voip.wxam_dec_wxam2pic_5
    fn.argtypes = [ctypes.c_int64, ctypes.c_int, ctypes.c_int64,
                   ctypes.POINTER(ctypes.c_int), ctypes.c_int64]
    fn.restype = ctypes.c_int64
except Exception as e:
    sys.stdout.write(json.dumps({"ok": False, "error": str(e)}) + "\n")
    sys.stdout.flush()
    sys.exit(1)

class _Cfg(ctypes.Structure):
    _fields_ = [("mode", ctypes.c_int), ("reserved", ctypes.c_int)]

_SIGS = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF")
max_out = 52 * 1024 * 1024
out_buf = ctypes.create_string_buffer(max_out)

sys.stdout.write(json.dumps({"ok": True, "ready": True}) + "\n")
sys.stdout.flush()

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except Exception:
        sys.stdout.write(json.dumps({"ok": False, "error": "bad_json"}) + "\n")
        sys.stdout.flush()
        continue
    if req.get("cmd") == "quit":
        sys.stdout.write(json.dumps({"ok": True, "bye": True}) + "\n")
        sys.stdout.flush()
        break
    b64 = req.get("data") or ""
    try:
        data = base64.b64decode(b64)
    except Exception:
        sys.stdout.write(json.dumps({"ok": False, "error": "bad_base64"}) + "\n")
        sys.stdout.flush()
        continue
    found = None
    in_buf = ctypes.create_string_buffer(data, len(data))
    for mode in (0, 3):
        cfg = _Cfg(mode, 0)
        out_sz = ctypes.c_int(max_out)
        try:
            ret = fn(ctypes.addressof(in_buf), len(data),
                     ctypes.addressof(out_buf), ctypes.byref(out_sz),
                     ctypes.addressof(cfg))
        except Exception:
            continue
        if ret == 0 and out_sz.value > 0:
            cand = out_buf.raw[:out_sz.value]
            if cand.startswith(_SIGS):
                found = cand
                break
    if found is not None:
        sys.stdout.write(json.dumps({"ok": True, "data": base64.b64encode(found).decode("ascii")}) + "\n")
    else:
        sys.stdout.write(json.dumps({"ok": False}) + "\n")
    sys.stdout.flush()
'''


def _wechat_registry_install_dirs() -> list[Path]:
    """从 Windows 注册表读取微信安装路径（兼容多盘符自定义安装）。"""
    try:
        import winreg  # type: ignore
    except ImportError:
        return []
    roots = [
        (getattr(winreg, "HKEY_CURRENT_USER", None), r"Software\Tencent\Weixin"),
        (getattr(winreg, "HKEY_CURRENT_USER", None), r"Software\Tencent\WeChat"),
        (getattr(winreg, "HKEY_LOCAL_MACHINE", None), r"SOFTWARE\Tencent\Weixin"),
        (getattr(winreg, "HKEY_LOCAL_MACHINE", None), r"SOFTWARE\Tencent\WeChat"),
        (getattr(winreg, "HKEY_LOCAL_MACHINE", None), r"SOFTWARE\WOW6432Node\Tencent\Weixin"),
        (getattr(winreg, "HKEY_LOCAL_MACHINE", None), r"SOFTWARE\WOW6432Node\Tencent\WeChat"),
    ]
    out: list[Path] = []
    for hive, subkey in roots:
        if hive is None:
            continue
        try:
            with winreg.OpenKey(hive, subkey) as key:
                for val_name in ("InstallPath", "InstallDir", "WeChatInstallPath"):
                    try:
                        val, _ = winreg.QueryValueEx(key, val_name)
                    except OSError:
                        continue
                    if isinstance(val, str) and val.strip():
                        p = Path(val.strip().strip('"'))
                        out.append(p)
        except OSError:
            continue
    return out


def _wechat_process_install_dirs() -> list[Path]:
    """从当前运行中的微信进程可执行文件路径推导安装目录（支持任意盘符与便携安装）。"""
    try:
        import psutil
    except ImportError:
        return []
    out: list[Path] = []
    try:
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if name not in ("weixin.exe", "wechat.exe"):
                    continue
                exe = (proc.info.get("exe") or "").strip()
                if not exe:
                    continue
                p = Path(exe)
                out.append(p.parent)
                if p.parent.parent != p.parent:
                    out.append(p.parent.parent)
            except Exception:
                continue
    except Exception:
        return []
    return out


def _voip_dll_search_roots() -> list[Path]:
    """汇总 VoipEngine.dll 候选根目录（进程路径 → 注册表安装路径 → Program Files / 默认 C 盘）。"""
    raw_roots: list[Path] = []
    raw_roots.extend(_wechat_process_install_dirs())
    raw_roots.extend(_wechat_registry_install_dirs())

    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = (os.environ.get(env_key) or "").strip()
        if base:
            raw_roots.append(Path(base) / "Tencent" / "Weixin")
            raw_roots.append(Path(base) / "Tencent" / "WeChat")

    raw_roots.extend([
        Path(r"C:\Program Files\Tencent\Weixin"),
        Path(r"C:\Program Files\Tencent\WeChat"),
        Path(r"C:\Program Files (x86)\Tencent\WeChat"),
    ])

    uniq: list[Path] = []
    seen: set[str] = set()
    for r in raw_roots:
        key = str(r).replace("/", "\\").rstrip("\\").lower()
        if key and key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq


def _find_voip_dll():
    """在多盘符微信安装目录、注册表路径与运行中进程目录中定位最新 VoipEngine.dll。"""
    for root in _voip_dll_search_roots():
        try:
            direct = root / "VoipEngine.dll"
            if direct.is_file():
                return str(direct)
            if not root.is_dir():
                continue
            hits = sorted(
                (p for p in root.glob("*/VoipEngine.dll") if p.is_file()),
                reverse=True,
            )
            if hits:
                return str(hits[0])
        except OSError:
            continue
    return None


def _wxgf_worker_cmd(dll):
    """一次性 wxgf 转码 worker 子进程的命令行（向后兼容入口）。

    源码态：`python -c <worker 源码> <dll>`，worker 源码是唯一事实来源。
    PyInstaller 打包后 sys.executable 是本程序的 exe，`-c` 会被 CLI 的
    argparse 当成未知参数（P1-1：打包版 wxgf 转码永远失败），因此改走
    run.py 里的 `--wxgf-worker` 独立入口——不带 `-c`，参数原样透传给
    run.py 执行的同一个 `_WXGF_WORKER` 字符串。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--wxgf-worker", str(dll)]
    return [sys.executable, "-c", _WXGF_WORKER, str(dll)]


def _wxgf_daemon_cmd(dll):
    """单实例常驻 wxgf 转码守护子进程命令行（复用已加载的 VoipEngine.dll）。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--wxgf-daemon", str(dll)]
    return [sys.executable, "-c", _WXGF_DAEMON, str(dll)]


class _WxgfDaemonManager:
    """单实例常驻 wxgf 解码子进程管理器。

    - 复用同一常驻子进程与已加载的 VoipEngine.dll，彻底避免打包态每张图
      拉起新 exe 解压 _MEI*；
    - 锁串行访问防止多线程同入 DLL 触发 Access Violation；
    - 子进程崩溃/管道断开/超时时自动销毁并重建重试一次；
    - 空闲超过 idle_timeout 自动发送 quit 回收进程与内存句柄。
    """

    def __init__(
        self,
        idle_timeout: float = 120.0,
        request_timeout: float = 30.0,
        startup_timeout: float = 10.0,
    ) -> None:
        self.idle_timeout = float(idle_timeout)
        self.request_timeout = float(request_timeout)
        self.startup_timeout = float(startup_timeout)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._dll: str = ""
        self._out_q: "queue.Queue[str | None] | None" = None
        self._last_used: float = 0.0
        self._idle_timer: threading.Timer | None = None

    @staticmethod
    def _spawn_reader(stream, out_q: "queue.Queue[str | None]") -> None:
        def _run() -> None:
            try:
                for line in stream:
                    out_q.put(line)
            except Exception:
                pass
            finally:
                out_q.put(None)
        threading.Thread(target=_run, name="siwx-wxgf-stdout", daemon=True).start()

    @staticmethod
    def _spawn_stderr_drain(stream) -> None:
        def _run() -> None:
            try:
                for _ in stream:
                    pass
            except Exception:
                pass
        threading.Thread(target=_run, name="siwx-wxgf-stderr", daemon=True).start()

    def _cancel_timer_locked(self) -> None:
        if self._idle_timer is not None:
            try:
                self._idle_timer.cancel()
            except Exception:
                pass
            self._idle_timer = None

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_timer_locked()
        if self.idle_timeout <= 0:
            return
        t = threading.Timer(self.idle_timeout, self._on_idle_timeout)
        t.daemon = True
        self._idle_timer = t
        t.start()

    def _on_idle_timeout(self) -> None:
        with self._lock:
            if self._proc is None:
                return
            if (time.monotonic() - self._last_used) >= max(0.0, self.idle_timeout - 0.05):
                self._stop_locked(graceful=True)

    def _stop_locked(self, graceful: bool = False) -> None:
        self._cancel_timer_locked()
        proc = self._proc
        self._proc = None
        self._dll = ""
        self._out_q = None
        if proc is None:
            return
        if graceful and proc.poll() is None and proc.stdin is not None:
            try:
                proc.stdin.write('{"cmd":"quit"}\n')
                proc.stdin.flush()
                proc.wait(timeout=1.5)
            except Exception:
                pass
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _start_locked(self, dll: str) -> bool:
        self._stop_locked(graceful=False)
        cmd = _wxgf_daemon_cmd(dll)
        kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            kwargs["creationflags"] = flags
        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except OSError:
            return False

        out_q: "queue.Queue[str | None]" = queue.Queue()
        assert proc.stdout is not None
        self._spawn_reader(proc.stdout, out_q)
        if proc.stderr is not None:
            self._spawn_stderr_drain(proc.stderr)

        try:
            first_line = out_q.get(timeout=self.startup_timeout)
        except queue.Empty:
            first_line = None

        ready = False
        if isinstance(first_line, str):
            try:
                hello = json.loads(first_line)
                ready = bool(isinstance(hello, dict) and hello.get("ok") and hello.get("ready"))
            except Exception:
                ready = False

        if not ready:
            self._proc = proc
            self._stop_locked(graceful=False)
            return False

        self._proc = proc
        self._dll = dll
        self._out_q = out_q
        self._last_used = time.monotonic()
        self._arm_idle_timer_locked()
        return True

    def convert(self, data: bytes, dll: str) -> tuple[bool, bytes | None]:
        """通过常驻子进程转码。返回 (handled_by_daemon, decoded_bytes_or_none)。

        handled_by_daemon=False 表示常驻子进程在握手阶段即无法启动，调用方可
        平滑降级至一次性 --wxgf-worker 兜底。
        """
        payload = json.dumps({"data": base64.b64encode(data).decode("ascii")}) + "\n"
        with self._lock:
            started_ever = self._proc is not None and self._dll == dll and self._proc.poll() is None
            for attempt in (1, 2):
                if self._proc is None or self._dll != dll or self._proc.poll() is not None:
                    if not self._start_locked(dll):
                        if not started_ever and attempt == 1:
                            return False, None
                        continue
                    started_ever = True

                proc = self._proc
                out_q = self._out_q
                if proc is None or proc.stdin is None or out_q is None:
                    self._stop_locked(graceful=False)
                    continue

                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                    resp_line = out_q.get(timeout=self.request_timeout)
                except (OSError, ValueError, queue.Empty):
                    try:
                        _media_logger.detailed(
                            "media",
                            f"wxgf 常驻进程通信异常(第{attempt}次)，将自动重建",
                            ring=False,
                        )
                    except Exception:
                        pass
                    self._stop_locked(graceful=False)
                    continue

                if resp_line is None:
                    # 常驻子进程崩溃/意外退出，重建后重试一次
                    try:
                        _media_logger.detailed(
                            "media",
                            f"wxgf 常驻进程意外退出(第{attempt}次)，自动重建重试",
                            ring=False,
                        )
                    except Exception:
                        pass
                    self._stop_locked(graceful=False)
                    continue

                self._last_used = time.monotonic()
                self._arm_idle_timer_locked()
                try:
                    resp = json.loads(resp_line)
                except Exception:
                    self._stop_locked(graceful=False)
                    continue

                if isinstance(resp, dict) and resp.get("ok") and resp.get("data"):
                    try:
                        return True, base64.b64decode(resp["data"]) or None
                    except Exception:
                        return True, None
                # 进程存活但明确返回 ok=False：本次数据在 mode 0/3 下均无法转码
                return True, None
            return True, None

    def shutdown(self) -> None:
        with self._lock:
            self._stop_locked(graceful=True)


_WXGF_DAEMON_MGR = _WxgfDaemonManager()
atexit.register(_WXGF_DAEMON_MGR.shutdown)


def _convert_wxgf_oneshot(data: bytes, dll: str):
    """一次性 --wxgf-worker 兜底转码（兼容旧入口与常驻进程启动失败时的降级）。"""
    frozen = bool(getattr(sys, "frozen", False))
    for attempt in (1, 2):
        try:
            proc = subprocess.run(
                _wxgf_worker_cmd(dll),
                input=data, capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as e:
            try:
                _media_logger.detailed(
                    "media",
                    f"wxgf 转码子进程异常: {type(e).__name__} frozen={frozen}")
            except Exception:
                pass
            continue
        if proc.returncode == 0 and proc.stdout:
            try:
                return base64.b64decode(proc.stdout) or None
            except Exception:
                pass
        try:
            _media_logger.detailed(
                "media",
                f"wxgf 转码失败(第{attempt}次) frozen={frozen} rc={proc.returncode} "
                f"{len(data)}B stderr={proc.stderr[:120]!r}", ring=False)
        except Exception:
            pass
    return None


def convert_wxgf(data: bytes):
    """wxgf → JPEG/PNG（微信官方解码器，单实例常驻子进程隔离）。失败返回 None。

    优先复用常驻 --wxgf-daemon 子进程（崩溃自动重建、空闲自动回收），
    若常驻进程无法握手则降级至一次性 --wxgf-worker 重试兜底。
    """
    dll = _find_voip_dll()
    if dll is None:
        global _VOIP_DLL_MISSING
        if not _VOIP_DLL_MISSING:
            _VOIP_DLL_MISSING = True
            try:
                _media_logger.warn("media", "VoipEngine.dll 未找到，wxgf 将无法转码")
            except Exception:
                pass
        return None
    handled, res = _WXGF_DAEMON_MGR.convert(data, dll)
    if handled:
        return res
    return _convert_wxgf_oneshot(data, dll)


def _xor_table(xor_key: int) -> bytes:
    return bytes(i ^ xor_key for i in range(256))


def decrypt_v2_body(data: bytes, aes_key: bytes, xor_key: int):
    """V2 整文件解密 → (bytes, ext) 或 (None, None)。

    审计 §4.4（方案②）：三处失败在函数内部直接 detailed 区分原因
    （too-short / bad-aes-size / head-not-image），不改返回签名、
    不动 5 个解包调用点。head-not-image 是"密钥错或密文损坏"的混合信号
    （V2 无签名字段，用 reason 码 head-not-image 而非 sig-miss）。"""
    if len(data) < 31:
        try:
            _media_logger.detailed("media", f"V2解密失败 too-short len={len(data)}")
        except Exception:
            pass
        return None, None
    aes_size = struct.unpack("<I", data[6:10])[0]
    if aes_size <= 0 or 15 + aes_size + 16 > len(data):
        try:
            _media_logger.detailed(
                "media", f"V2解密失败 bad-aes-size aes_size={aes_size} len={len(data)}")
        except Exception:
            pass
        return None, None
    head = AES.new(aes_key, AES.MODE_ECB).decrypt(data[15: 15 + aes_size])
    ext, ctype = _image_sig(head)
    if ext is None:
        try:
            _media_logger.detailed(
                "media", f"V2解密失败 head-not-image head={head[:8].hex()}")
        except Exception:
            pass
        return None, None
    tail = data[15 + aes_size + 16: 15 + aes_size + 16 + struct.unpack(
        "<I", data[10:14])[0]]
    table = _xor_table(xor_key)
    return head + tail.translate(table), ctype


def candidate_keys(wxid_full: str):
    """生成候选 (aes_key, xor_key)：持久缓存优先，其次 kvcomm 派生。

    派生账号名用 wxid_key_variants()：目录名 `<username>_<4hex>` 的自定义
    微信号账号按原样派生必错号（见该函数注释），多一个候选只是多一次 md5。
    """
    out = []
    cache = _load_key_cache().get(clean_wxid(wxid_full))
    if cache:
        try:
            out.append((bytes.fromhex(cache["aes"]), int(cache["xor"], 16)))
        except (KeyError, ValueError):
            try:
                _media_logger.detailed(
                    "media", f"缓存密钥格式非法 wx={clean_wxid(wxid_full)}")
            except Exception:
                pass
    for code in find_kvcomm_codes():
        for wx in wxid_key_variants(wxid_full):
            aes = hashlib.md5(f"{code}{wx}".encode()).hexdigest()[:16].encode()
            out.append((aes, code & 0xFF))
    # 去重保序
    seen, uniq = set(), []
    for k in out:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq


# ── 路径解析：消息 md5 → 磁盘 .dat ──────────────────────────────────

def _extract_hardlink_subdir(extra) -> str:
    """提取 image_hardlink_info_v4.extra_buffer 中 protobuf field 1（Rec 子目录名）。

    WeChat 4.x 合并转发与微信收藏笔记的内嵌图片（hardlink type=4）落盘在
    msg/attach/<dir1>/<dir2>/Rec/<16位hex>/Img/<file_name>[.dat]，其中
    16 位目录名保存在 extra_buffer 的 field 1（0x0A <len> <ascii>）。
    """
    if not extra or not isinstance(extra, (bytes, bytearray, memoryview)):
        return ""
    b = bytes(extra)
    if len(b) >= 3 and b[0] == 0x0A:
        ln = b[1]
        if 4 <= ln <= 64 and len(b) >= 2 + ln:
            try:
                s = b[2:2 + ln].decode("ascii")
            except UnicodeDecodeError:
                return ""
            if re.fullmatch(r"[0-9A-Za-z_-]{4,64}", s):
                return s
    return ""


def resolve_image_path(acc_out_dir: Path, md5: str, wxid: str = None):
    """hardlink 链路：md5 → (file_name, dir1, dir2, extra_buffer) → 绝对路径。"""
    hl = acc_out_dir / "hardlink" / "hardlink.db"
    if not hl.is_file() or not md5 or len(md5) != 32:
        # 审计 §4.4：hardlink 链路不可用此前全静默
        try:
            _media_logger.detailed(
                "media", f"hardlink不可用 db={hl.is_file()} md5_len={len(md5 or '')}")
        except Exception:
            pass
        return []
    conn = sqlite3.connect(hl)
    try:
        try:
            rows = conn.execute(
                "SELECT file_name, dir1, dir2, extra_buffer FROM image_hardlink_info_v4 "
                "WHERE md5=? OR file_name LIKE ? "
                "ORDER BY CASE WHEN file_name LIKE '%\\_t\\_%' ESCAPE '\\' THEN 2 "
                "WHEN file_name LIKE '%\\_h%' ESCAPE '\\' THEN 3 ELSE 1 END",
                (md5, md5 + "%")).fetchall()
        except sqlite3.OperationalError:
            # 兼容精简/旧结构表（无 extra_buffer 列）
            rows = [
                (fn, d1, d2, b"")
                for fn, d1, d2 in conn.execute(
                    "SELECT file_name, dir1, dir2 FROM image_hardlink_info_v4 "
                    "WHERE md5=? OR file_name LIKE ? "
                    "ORDER BY CASE WHEN file_name LIKE '%\\_t\\_%' ESCAPE '\\' THEN 2 "
                    "WHEN file_name LIKE '%\\_h%' ESCAPE '\\' THEN 3 ELSE 1 END",
                    (md5, md5 + "%")).fetchall()
            ]
        dir_ids = set()
        for _fn, d1, d2, _ex in rows:
            if d1:
                dir_ids.add(d1)
            if d2:
                dir_ids.add(d2)
        names = {}
        for did in dir_ids:
            r = conn.execute("SELECT username FROM dir2id WHERE rowid=?", (did,)).fetchone()
            names[did] = r[0] if r else ""
        uuid_row = conn.execute("SELECT ValueStdStr FROM db_info WHERE Key='uuid'").fetchone()
        # ValueStdStr 可能为 NULL：uuid_row=(None,) 时直接 .split 会崩
        storage_root = (uuid_row[0] or "").split("_", 2)[-1] if uuid_row else ""
    finally:
        conn.close()

    wxid = wxid or ""
    out = []
    for file_name, d1, d2, extra_buf in rows:
        d1n, d2n = names.get(d1, ""), names.get(d2, "")
        base = Path(storage_root) / wxid / "msg" / "attach"
        rec_dir = _extract_hardlink_subdir(extra_buf)
        if rec_dir:
            # 合并转发 / 收藏笔记内嵌图片：msg/attach/<dir1>/<dir2>/Rec/<rec_dir>/Img/<file_name>
            rec_base = base / d1n / d2n / "Rec" / rec_dir
            for cand in (
                rec_base / "Img" / file_name,
                rec_base / "Img" / (file_name + ".dat"),
                rec_base / "Img" / (file_name + "_h"),
                rec_base / "Img" / (file_name + "_h.dat"),
                rec_base / "Img" / (file_name + "_t"),
                rec_base / "Img" / (file_name + "_t.dat"),
                rec_base / "F" / file_name,
                rec_base / "F" / (file_name + ".dat"),
                rec_base / file_name,
                rec_base / (file_name + ".dat"),
            ):
                out.append(cand)
        for cand in (
            base / d1n / d2n / "Img" / file_name,
            base / d1n / d2n / "Img" / (file_name + ".dat"),
            base / d1n / d2n / file_name,
            base / d2n / "Img" / file_name,
        ):
            out.append(cand)
    return out


def _wechat_cache_roots(wxid_full: str):
    """该账号的 cache/ 根目录列表（进程内 TTL memo）。

    旧实现每张图都调一次 find_wechat_data_dirs()：26 个盘符 is_dir() + Users
    一层 iterdir，而且 discover 每次都无条件 detailed 打一条扫描日志——实测
    logs/siwx.log 里 42% 的行都是这条，把 UI 的 5000 行环形缓冲反复冲掉。
    """
    now = time.time()
    hit = _CACHE_ROOTS_MEMO.get(wxid_full)
    if hit is not None and now - hit[0] < _CACHE_ROOTS_TTL:
        return hit[1]
    from siwx.discover import find_wechat_data_dirs
    out = []
    for wxid, db in find_wechat_data_dirs():
        if wxid != wxid_full:
            continue
        cache = Path(db).parent / "cache"
        if cache.is_dir():
            out.append(cache)
    _CACHE_ROOTS_MEMO[wxid_full] = (now, out)
    return out


def bubble_paths(wxid_full: str, chat: str, local_id: int, ts: int,
                 bubble_md5: str = None, xml_md5: str = None):
    """消息气泡缓存：cache/<月>/Message/<md5(chat)>/Bubble/<名>_b.dat。

    命名有两种实测形态：
      a) packed_info_data 内嵌的 md5（消息→气泡精确映射，优先）
      b) {local_id}_{ts} 消息定位
    目录名 = md5(会话username)，实测确认。
    """
    target = hashlib.md5(chat.encode()).hexdigest()
    # 实测两种文件名形态：<md5>_b.dat 与 <local_id>_<ts>_b.dat。local_id 分支
    # 必须带下划线边界并带上 ts：旧写法 f"{local_id}*.dat" 里 local_id=9 会命中
    # 91_…、9abc… 等同目录的兄弟文件，先选错再缓存 → 同一张图反复显示错图。
    patterns = []
    for md5v in (bubble_md5, xml_md5):
        if md5v:
            patterns.append(f"{md5v}*.dat")
    if local_id:
        patterns.append(f"{local_id}_{ts}_*.dat" if ts else f"{local_id}_*.dat")
    out = []
    for cache_root in _wechat_cache_roots(wxid_full):
        for pat in patterns:
            for f in cache_root.glob(f"*/Message/{target}/Bubble/{pat}"):
                if f.is_file() and f not in out:
                    out.append(f)
    return out


def thumb_paths(wxid_full: str, chat: str, local_id: int, ts: int):
    """明文缩略图：cache/<月>/Message/<md5(chat)>/Thumb/{local_id}_{ts}_thumb.jpg

    命名实测统一为 {local_id}_{ts}_thumb.jpg，与 bubble_paths 同理必须带 ts：
    消息按月分库、local_id 每月重排，同会话不同年份会撞号（实测 local_id=45
    同时是 2020-03 的图片消息与 2025-09 的视频号消息）。裸 {local_id}_* 会把
    别的年份消息的缩略图配到本消息上——原图早已清理时三级来源只剩这里，
    错图会静默顶替正确结果；缺图好过错图，ts 缺失才退回裸前缀。
    """
    target = hashlib.md5(chat.encode()).hexdigest()
    pat = f"{local_id}_{ts}_*" if ts else f"{local_id}_*"
    out = []
    for cache_root in _wechat_cache_roots(wxid_full):
        for f in cache_root.glob(f"*/Message/{target}/Thumb/{pat}"):
            if f.is_file():
                out.append(f)
    return out


# ── 视频（4.x 明文直存，无需解密）────────────────────────────────────
# 实测 WeChat 4.1.x：视频落盘即标准 MP4（ftyp mp42）、缩略图即 JPEG，均不加密，
# 与图片的 V0/V1/V2 加密完全不同。存放于 msg/video/<年-月>/<md5>.mp4 +
# <md5>_thumb.jpg；文件名 md5 来自消息 packed_info_data（protobuf field 8，
# "\x42\x20"+32hex），与视频内容 md5 无关（实测 5/5 均不同）。
# cache/**/VideoTemp/ 是流式临时目录，实测恒为空，不作为来源。
_VIDEO_IDX_MEMO: dict = {}


def video_index(wxid_full: str, extra_roots=()) -> dict:
    """该账号 msg/video/ 下 {md5: {"video": Path, "thumb": Path}} 索引（TTL memo）。

    月份目录未知（覆盖年份不定），一次全量扫描建索引（实测 749 文件毫秒级），
    之后按 md5 直查。多数据根（换盘/迁移残留）全合并：同 md5 取更大的文件，
    防半成品/中断下载的空壳顶掉完整文件。

    extra_roots：调用方已知的账号数据根（导出链路经 media_backup._account_root
    定位到的那一个）。与自动发现结果合并去重——这样"导出"与"网页预览"共用
    同一套选取规则（同 md5 取最大），不会再出现两边拿到不同副本的情况。
    """
    extra = tuple(Path(r) for r in extra_roots)
    memo_key = (wxid_full, tuple(sorted(str(r) for r in extra)))
    now = time.time()
    hit = _VIDEO_IDX_MEMO.get(memo_key)
    if hit is not None and now - hit[0] < _CACHE_ROOTS_TTL:
        return hit[1]
    from siwx.discover import find_wechat_data_dirs
    roots = []
    for wxid, db in find_wechat_data_dirs():
        if wxid != wxid_full:
            continue
        roots.append(Path(db).parent)
    roots.extend(extra)
    idx: dict = {}
    seen_roots = set()
    for root in roots:
        try:
            root_key = str(root.resolve()).casefold()
        except OSError:
            root_key = str(root).casefold()
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        video_root = root / "msg" / "video"
        if not video_root.is_dir():
            continue
        try:
            months = sorted(video_root.iterdir())
        except OSError:
            continue
        for month in months:
            if not month.is_dir():
                continue
            try:
                files = list(month.iterdir())
            except OSError:
                continue
            for f in files:
                if not f.is_file():
                    continue
                name = f.name
                if name.endswith(".mp4"):
                    md5, kind = name[:-4], "video"
                elif name.endswith("_thumb.jpg"):
                    md5, kind = name[:-10], "thumb"
                else:
                    continue
                ent = idx.setdefault(md5, {})
                old = ent.get(kind)
                try:
                    if old is None or f.stat().st_size > old.stat().st_size:
                        ent[kind] = f
                except OSError:
                    continue
    _VIDEO_IDX_MEMO[memo_key] = (now, idx)
    return idx


def locate_video(wxid_full: str, md5: str):
    """按 packed_info md5 定位视频与缩略图 → (video_path|None, thumb_path|None)。"""
    if not md5:
        return None, None
    ent = video_index(wxid_full).get(md5.lower())
    if not ent:
        return None, None
    return ent.get("video"), ent.get("thumb")


_REC_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def extract_rec_dir_id(packed) -> str:
    """从消息 packed_info_data 提取微信 4.x 合并转发 Rec 目录 ID（16 位十六进制）。

    实测微信 4.x 将合并转发子项媒体落盘在
    `msg/attach/{md5(chat)}/{YYYY-MM}/Rec/{rec_id}/{Img,V,F}/`，
    其中 rec_id 写在 packed_info_data 的 protobuf field 9 (0x4a) 内嵌
    field 1 (0x0a 0x10 + 16 字节小写 hex)。
    """
    if not packed:
        return ""
    raw = bytes(packed)
    m = re.search(rb"\x4a.{1,3}\x0a\x10([0-9a-f]{16})", raw, re.S)
    if m:
        return m.group(1).decode("ascii")
    return ""


def locate_rec_dir(wxid_full: str, chat: str, rec_id: str, ts: int = 0):
    """定位合并转发 Rec 目录：msg/attach/{md5(chat)}/{YYYY-MM}/Rec/{rec_id}。"""
    rid = (rec_id or "").strip().lower()
    if not wxid_full or not chat or not _REC_ID_RE.match(rid):
        return None
    chat_md5 = hashlib.md5(chat.encode("utf-8")).hexdigest()
    month_hint = ""
    if ts and int(ts) > 0:
        try:
            lt = time.localtime(int(ts))
            month_hint = f"{lt.tm_year:04d}-{lt.tm_mon:02d}"
        except (OSError, ValueError, OverflowError):
            month_hint = ""
    for cache_root in _wechat_cache_roots(wxid_full):
        att_chat = cache_root.parent / "msg" / "attach" / chat_md5
        if not att_chat.is_dir():
            continue
        if month_hint:
            cand = att_chat / month_hint / "Rec" / rid
            if cand.is_dir():
                return cand
        try:
            months = sorted(att_chat.iterdir(), reverse=True)
        except OSError:
            continue
        for mdir in months:
            if not mdir.is_dir() or mdir.name == month_hint:
                continue
            cand = mdir / "Rec" / rid
            if cand.is_dir():
                return cand
    return None


def inspect_rec_inventory(wxid_full: str, chat: str, rec_id: str, ts: int = 0) -> dict:
    """一次读取合并转发 Rec 目录里本机已缓存的图片/视频/文件下标清单。"""
    inv = {"images": set(), "videos": set(), "files": {}}
    rdir = locate_rec_dir(wxid_full, chat, rec_id, ts=ts)
    if rdir is None:
        return inv
    img_dir = rdir / "Img"
    if img_dir.is_dir():
        try:
            for f in img_dir.iterdir():
                if not f.is_file() or f.name.startswith("."):
                    continue
                m = re.match(r"^(\d+)(?:_t|_h)?(?:\.dat)?$", f.name)
                if m:
                    inv["images"].add(int(m.group(1)))
        except OSError:
            pass
    v_dir = rdir / "V"
    if v_dir.is_dir():
        try:
            for f in v_dir.iterdir():
                if not f.is_file() or f.name.startswith("."):
                    continue
                m = re.match(r"^(\d+)\.mp4$", f.name, re.I)
                if m and f.stat().st_size > 0:
                    inv["videos"].add(int(m.group(1)))
        except OSError:
            pass
    f_dir = rdir / "F"
    if f_dir.is_dir():
        try:
            for sub in f_dir.iterdir():
                if not sub.is_dir() or not sub.name.isdigit():
                    continue
                idx = int(sub.name)
                for item in sorted(sub.iterdir()):
                    if item.is_file() and not item.name.startswith("."):
                        inv["files"][idx] = item.name
                        break
        except OSError:
            pass
    return inv


def locate_rec_image(wxid_full: str, chat: str, rec_id: str, idx: int,
                     ts: int = 0, thumb: bool = False):
    """定位合并转发 Rec/Img/{idx} 或 {idx}_t 加密图片/视频封面文件。"""
    if not isinstance(idx, int) or idx < 0 or idx > 9999:
        return None
    rdir = locate_rec_dir(wxid_full, chat, rec_id, ts=ts)
    if rdir is None:
        return None
    img_dir = rdir / "Img"
    if not img_dir.is_dir():
        return None
    order = (f"{idx}_t", f"{idx}", f"{idx}_h") if thumb else (f"{idx}_h", f"{idx}", f"{idx}_t")
    for name in order:
        p = img_dir / name
        if p.is_file():
            return p
    return None


def read_rec_image(wxid_full: str, chat: str, rec_id: str, idx: int,
                   ts: int = 0, thumb: bool = False):
    """按需解密合并转发 Rec/Img/{idx}(_t) 为浏览器可读图片字节 → (bytes, mimetype) | None。"""
    path = locate_rec_image(wxid_full, chat, rec_id, idx, ts=ts, thumb=thumb)
    if path is None:
        return None
    cache_key = f"rec:{wxid_full}:{rec_id}:{idx}:{1 if thumb else 0}:{path.name}"
    with _IMG_CACHE_LOCK:
        cached = _IMG_CACHE.get(cache_key)
        if cached is not None:
            _IMG_CACHE.move_to_end(cache_key)
            return cached
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    dec = _decrypt_any(raw, wxid_full)
    if dec is None:
        return None
    body, ctype = dec
    _img_cache_put(cache_key, body, ctype)
    return body, ctype


def locate_rec_video(wxid_full: str, chat: str, rec_id: str, idx: int, ts: int = 0):
    """定位合并转发内嵌明文视频 Rec/V/{idx}.mp4。"""
    if not isinstance(idx, int) or idx < 0 or idx > 9999:
        return None
    rdir = locate_rec_dir(wxid_full, chat, rec_id, ts=ts)
    if rdir is None:
        return None
    p = rdir / "V" / f"{idx}.mp4"
    return p if p.is_file() else None


def locate_rec_file(wxid_full: str, chat: str, rec_id: str, idx: int, ts: int = 0):
    """定位合并转发内嵌文件 Rec/F/{idx}/<原始文件名>。"""
    if not isinstance(idx, int) or idx < 0 or idx > 9999:
        return None
    rdir = locate_rec_dir(wxid_full, chat, rec_id, ts=ts)
    if rdir is None:
        return None
    sub = rdir / "F" / str(idx)
    if not sub.is_dir():
        return None
    try:
        for item in sorted(sub.iterdir()):
            if item.is_file() and not item.name.startswith("."):
                return item
    except OSError:
        return None
    return None


def attach_paths(wxid_full: str, chat: str, xml_md5: str,
                 bubble_md5: str = None):
    """按消息 XML md5 直查原图目录：msg/attach/{md5(chat)}/**/Img/<md5>*.dat。

    返回按质量排序的候选：聊天显示版(.dat) → 高清(_h.dat) → 缩略(_t.dat)。
    （目录名 = md5(会话username)，与 hardlink 表解耦，覆盖其缺记录的情况。）

    实测 WeChat 4.x 的 attach 文件名取自消息 packed_info 的 md5（气泡 md5），
    与消息 XML 里的 md5 属性不是同一个值；两个前缀都要试，否则缩略图
    明明就在 attach 目录下也永远匹配不上（三级来源全空的实测根因）。
    """
    prefixes = [m for m in (xml_md5, bubble_md5)
                if m and len(m) == 32]
    if not prefixes:
        return []
    target = hashlib.md5(chat.encode()).hexdigest()
    out = []
    for cache_root in _wechat_cache_roots(wxid_full):
        attach_root = cache_root.parent / "msg" / "attach" / target
        if attach_root.is_dir():
            for prefix in prefixes:
                for f in attach_root.rglob(f"{prefix}*.dat"):
                    if f.is_file():
                        out.append(f)
    def _rank(p: Path):
        n = p.name
        if "_t.dat" in n: return 2
        if "_h" in n: return 1     # 高清原图
        return 0                    # 聊天显示版
    return sorted(out, key=_rank)


# ── 主入口 ──────────────────────────────────────────────────────────

def _finalize(body: bytes, ext: str, ctype: str):
    """wxgf 统一转码为浏览器可显示格式；转不出来返回 None。

    旧实现把转码失败的原始 wxgf 字节透传（200 + image/wxgf），浏览器解码
    失败被前端误判为"原图未下载"，且坏结果进了缓存导致重试永远失败 ——
    现在失败统一返回 None，由调用方落到下一级候选或按失败处理。
    """
    if ext == "wxgf":
        converted = convert_wxgf(body)
        if not converted and platform.system() == "Darwin":
            # Windows 走 VoipEngine.dll（上面 convert_wxgf），macOS 没有对应
            # 独立 DLL，走活体微信进程 + LLDB 调用的专属转码路径（原理见
            # media_wxgf_macos.py 顶部说明）。需要微信正在运行且 SIP 关闭，
            # 任一不满足就优雅返回 None，走"转码失败"的既有兜底，不影响
            # 其余图片的正常展示。（P0-1，吸收自 PR #28）
            #
            # P1-2：导入/调用整段兜异常——macOS .app 打包后没有 .py 源文件，
            # 旧实现在模块导入时执行 inspect.getsource 直接抛 OSError，会把
            # 单图请求打成 500。这里降级为"转码失败"（返回 None），由调用方
            # 落到下一级候选或按失败处理。
            try:
                from siwx import media_wxgf_macos
                result = media_wxgf_macos.convert_wxgf_for_web(body, log=event)
            except Exception as e:
                result = None
                try:
                    event(f"macOS wxgf 转码模块异常，按转码失败处理: "
                          f"{type(e).__name__}: {e}")
                except Exception:
                    pass
            if result:
                jpeg_body, jpeg_ctype = result
                return jpeg_body, "jpeg", jpeg_ctype
        if not converted:
            return None
        ext, ctype = _image_sig(converted) or (None, None)
        if ext is None:
            return None
        body = converted
    return body, ext, ctype


def _plausible_image(body: bytes) -> bool:
    """解密产物完整性快检：头部签名已验，补尾部特征。

    拦掉半截下载或解密错尾的坏文件（实测例：白熊图 _h.dat 头部 JPEG 完好、
    尾部缺失，浏览器无法解码）。尾部窗口放宽到 64B：VoipEngine 转码产物
    会在 FFD9 后附一小段填充（实测 26B），不能按"绝对末尾"判。wxgf 不做
    强校验，由转码环节把关。
    """
    if body.startswith(b"\xff\xd8\xff"):
        return body.rfind(b"\xff\xd9") >= len(body) - 64
    if body.startswith(b"\x89PNG"):
        return b"IEND" in body[-64:]
    if body.startswith(b"GIF8"):
        return b"\x3b" in body[-8:]
    return True


def _decrypt_any(data: bytes, wxid: str):
    """按文件头分派解密 → (bytes, ctype) 或 (None, None)。"""
    if not data:
        # 0 字节 .dat（下载中断/磁盘满）：下面 V0 分支的 data[0] 会 IndexError，
        # 网页端没有 try 兜 → 500 + 完整 traceback 回显
        return None, None
    head = data[:6]
    if head == V2_MAGIC:
        for aes_key, xor_key in candidate_keys(wxid):
            body, ctype = decrypt_v2_body(data, aes_key, xor_key)
            if body:
                _remember_key(wxid, aes_key, xor_key)
                return body, ctype
        return None, None
    if head == V1_MAGIC:
        return decrypt_v2_body(data, V1_FIXED_KEY, DEFAULT_XOR)
    for known, ext, ctype in _IMAGE_SIGS:
        xk = data[0] ^ known[0]
        body = data.translate(_xor_table(xk))
        ext2, _ct = _image_sig(body)
        if ext2:
            return body, ctype
    return None, None


def _candidate_failed(src: str, path, e: BaseException, label: str) -> None:
    """候选级异常留痕（P3-1）：坏图/读取竞态只丢该候选，不打断整张图请求。"""
    try:
        name = getattr(path, "name", None) or str(path)
        _media_logger.detailed(
            "media",
            f"{src}候选异常 {str(name)[:32]}: {type(e).__name__}: {e} ({label})",
            ring=False)
    except Exception:
        pass


def get_image(account: str, md5: str, acc_out_dir: Path,
              chat: str = None, local_id: int = None, ts: int = None,
              bubble_md5: str = None, hq: bool = False):
    """按需解密一张图 → (bytes, content_type) 或 (None, error_reason)。

    多级来源：attach 原图目录（hq=True 时优先高清 _h 版）→ Bubble 气泡缓存
    （packed_info md5 映射）→ hardlink → Thumb 明文缩略图。
    """
    # 缓存键必须带 ts：同一 (chat, local_id) 在不同 ts 下是不同消息，
    # 缺 ts 时先命中的那张图会粘住后续请求（错图 + 缓存放大错误）
    cache_key = f"{account}:{chat}:{local_id}:{ts}:{md5}:{bubble_md5}:{hq}"
    with _IMG_CACHE_LOCK:
        if cache_key in _IMG_CACHE:
            _IMG_CACHE.move_to_end(cache_key)
            b, ct = _IMG_CACHE[cache_key]
            return b, ct

    wxid = account
    last_err = "未找到文件"
    label = f"{(chat or '')[:12]}… local_id={local_id} md5={(md5 or '')[:8]}… bm={(bubble_md5 or '')[:8]}…"

    # wxgf 留档键（P0-1②）：解码失败的原始 wxgf 不再直接丢弃，留档到
    # 输出目录供用户离线转换；优先用消息 md5 命名，缺 md5 时退回会话+消息号。
    if md5 and len(md5) == 32:
        wxgf_key = md5
    elif chat and local_id:
        wxgf_key = re.sub(r"[^\w.-]", "_", f"{chat}_{local_id}")[:80]
    else:
        wxgf_key = None

    def _archive_wxgf(key: str, body: bytes):
        d = acc_out_dir / "wxgf_archive"
        try:
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{key}.wxgf"
            if not (f.is_file() and f.stat().st_size == len(body)):
                f.write_bytes(body)
            return f
        except OSError as e:
            try:
                _media_logger.detailed("media", f"wxgf 留档失败: {type(e).__name__}")
            except Exception:
                pass
            return None

    def _emit(body: bytes, ext: str):
        """转码 + 缓存。转码失败返回 (None, None)，调用方落到下一级候选；
        失败结果绝不进缓存（旧实现缓存坏 wxgf 导致重试永远失败）。

        P3-1：转码（含 DLL 子进程/HEIC/sips）与缓存写入的异常一律按
        "本候选不可用"处理——单张坏图不能把整个 HTTP 请求打成 500。"""
        nonlocal last_err
        try:
            fin = _finalize(body, ext, f"image/{ext}")
        except Exception as e:
            try:
                _media_logger.detailed(
                    "media", f"转码异常 ext={ext}: {type(e).__name__}: {e}",
                    ring=False)
            except Exception:
                pass
            return None, None
        if fin is None:
            if ext == "wxgf":
                f = _archive_wxgf(wxgf_key, body) if wxgf_key else None
                last_err = (f"wxgf 转码失败（原始文件已留档: "
                            f"wxgf_archive/{wxgf_key}.wxgf）" if f
                            else "wxgf 转码失败")
            return None, None
        body, _ext, ctype = fin
        try:
            _img_cache_put(cache_key, body, ctype)
        except Exception:
            # 缓存写失败不影响本次返回（缓存是优化，不是结果）
            pass
        return body, ctype

    # 复用离线全量备份（media_backup.py）已经转码好的结果，优先于现场
    # 解密+转码：wxgf→可预览格式依赖活的微信进程 + LLDB，单张现场转码
    # 不像批量备份那样能把 attach 开销摊到一批图片上；全量备份往往已经
    # 批量转过一遍、结果就在磁盘上——有就直接读，省掉重新附加微信进程
    # 的开销，也让"微信没开"时已备份过的图片依然能看。
    if md5 and len(md5) == 32:
        backup_root = acc_out_dir / "media_backup" / "images"
        try:
            backup_hits = (
                [p for p in _backup_index_for(backup_root).get(md5, [])
                 if p.suffix.lstrip(".") in
                 ("jpeg", "jpg", "png", "gif", "heic", "wxgf")]
                if backup_root.is_dir() else [])
        except Exception as e:
            backup_hits = []
            _candidate_failed("备份索引", backup_root, e, label)
        if backup_hits:
            def _rank(p: Path):
                n = p.name
                is_t = "_t_" in n or "_t." in n
                is_h = "_h" in n and not is_t
                if hq:  # 查看大图：高清优先
                    return 0 if is_h else (2 if is_t else 1)
                return 2 if is_t else (1 if is_h else 0)  # 默认：主图优先
            backup_hits.sort(key=_rank)
            # P2-8：备份产物可能是被中断/截断的半成品，复用前必须校验；
            # 坏文件绝不进 _IMG_CACHE，继续下一个候选，全部坏则落到现场
            # 解密来源。
            for p in backup_hits:
                try:
                    ext = p.suffix.lstrip(".")
                    if ext == "wxgf":  # wxgf 是转码失败时的兜底留档，让它落到
                                       # 下面走一遍现场转码
                        continue
                    body = p.read_bytes()
                    bad = None
                    if ext == "heic":
                        # heic 尾特征不固定，只做"非空 + 长度合理 + ftyp 盒"轻校验
                        if len(body) < 64 or b"ftyp" not in body[:32]:
                            bad = "heic 过短/缺少 ftyp"
                    elif not _plausible_image(body):
                        bad = "尾部特征缺失"
                    if bad:
                        event(f"备份产物不完整，跳过({p.name[:24]}): {label} ({len(body)}B)")
                        _media_logger.detailed(
                            "media", f"备份复用跳过坏文件 {p.name[:32]}: {bad} ({len(body)}B)")
                        last_err = "备份产物不完整"
                        continue
                    if ext == "heic":
                        # HEIC 在浏览器 <img> 里原生支持不可靠（Safari 能显示，
                        # Chrome/Firefox 普遍不行），补一次轻量本地 sips 转码
                        if platform.system() == "Darwin":
                            from siwx import media_wxgf_macos
                            jpeg = media_wxgf_macos._heic_to_jpeg(body, log=event)
                            if jpeg:
                                return _emit(jpeg, "jpeg")
                        return _emit(body, "heic")  # sips 失败/非 macOS：原样返回好过没有
                    r = _emit(body, "jpeg" if ext == "jpg" else ext)
                    if r[0] is not None:
                        return r
                except OSError as e:
                    _media_logger.detailed(
                        "media", f"备份复用读取失败 {p.name[:24]}: {type(e).__name__}")
                    last_err = "未找到文件"
                    continue
                except Exception as e:
                    _candidate_failed("备份复用", p, e, label)
                    last_err = "备份产物处理失败"
                    continue

    # ⓪ attach 原图目录直查（按消息 XML md5 / packed_info md5 命名，不依赖
    #    hardlink；hq=True 时优先高清 _h 版，供点击查看大图使用）
    if chat and (md5 and len(md5) == 32 or bubble_md5 and len(bubble_md5) == 32):
        try:
            cands = attach_paths(wxid, chat, md5, bubble_md5=bubble_md5)
            if hq:
                cands = sorted(cands, key=lambda p: (0 if "_h" in p.name else 1))
        except Exception as e:
            cands = []
            _candidate_failed("attach 枚举", acc_out_dir, e, label)
        if not cands:
            event(f"attach 目录无该图: {label}")
        for path in cands:
            try:
                if not path.is_file():
                    continue
                data = path.read_bytes()
                body, ctype = _decrypt_any(data, wxid)
                if body and not _plausible_image(body):
                    event(f"attach 产物不完整，跳过({path.name[:24]}): {label} ({len(body)}B)")
                    last_err = "解密产物不完整"
                    continue
                if body:
                    event(f"图片attach命中({path.name[:24]}): {label} ({len(body)}B)")
                    r = _emit(body, ctype.split("/")[1])
                    if r[0] is not None:
                        return r
                    continue
                last_err = "attach 解密失败"
            except OSError as e:
                _media_logger.detailed(
                    "media", f"attach 读取失败 {path.name[:24]}: {type(e).__name__}")
                last_err = "未找到文件"
                continue
            except Exception as e:
                _candidate_failed("attach", path, e, label)
                last_err = "attach 处理失败"
                continue

    # ① hardlink 原图
    if md5 and len(md5) == 32:
        try:
            hl_cands = resolve_image_path(acc_out_dir, md5, wxid)
        except Exception as e:
            hl_cands = []
            _candidate_failed("hardlink 枚举", acc_out_dir, e, label)
        for path in hl_cands:
            try:
                if not path.is_file():
                    last_err = f"文件不存在: {path.name}"
                    continue
                data = path.read_bytes()
                if not data:
                    last_err = "文件为空"
                    continue
                head = data[:6]
                if head == V2_MAGIC:
                    for aes_key, xor_key in candidate_keys(wxid):
                        body, ctype = decrypt_v2_body(data, aes_key, xor_key)
                        if body and not _plausible_image(body):
                            event(f"hardlink 产物不完整，跳过: {label} ({len(body)}B)")
                            last_err = "解密产物不完整"
                            continue
                        if body:
                            _remember_key(wxid, aes_key, xor_key)
                            event(f"图片原图命中 hardlink: {label} ({len(body)}B, {ctype})")
                            r = _emit(body, ctype.split("/")[1])
                            if r[0] is not None:
                                return r
                            continue
                    last_err = "V2 密钥未命中（请确认微信已登录过该账号）"
                elif head == V1_MAGIC:
                    body, ctype = decrypt_v2_body(data, V1_FIXED_KEY, DEFAULT_XOR)
                    if body and _plausible_image(body):
                        r = _emit(body, ctype.split("/")[1])
                        if r[0] is not None:
                            return r
                    last_err = "V1 解密失败"
                else:
                    # 明文图片（如收藏笔记 Rec/Img 下的明文 PNG/JPEG/GIF/WEBP）直接返回，
                    # 否则走 V0 单字节 XOR 自动检测与 wxgf 兜底解码
                    plain_ext, _plain_ct = _image_sig(data)
                    if plain_ext and _plausible_image(data):
                        r = _emit(data, plain_ext)
                        if r[0] is not None:
                            return r
                    for known, ext, ctype in _IMAGE_SIGS:
                        xk = data[0] ^ known[0]
                        body = data.translate(_xor_table(xk))
                        ext2, _ct = _image_sig(body)
                        if ext2 and _plausible_image(body):
                            r = _emit(body, ext2)
                            if r[0] is not None:
                                return r
                    body_any, ctype_any = _decrypt_any(data, wxid)
                    if body_any and _plausible_image(body_any):
                        r = _emit(body_any, ctype_any.split("/")[1])
                        if r[0] is not None:
                            return r
                    last_err = "未知格式"
            except OSError as e:
                _media_logger.detailed(
                    "media", f"原图读取失败 {path.name[:24]}: {type(e).__name__}")
                last_err = "未找到文件"
                continue
            except Exception as e:
                _candidate_failed("hardlink", path, e, label)
                last_err = "原图处理失败"
                continue

    # ② Bubble 气泡缓存（packed_info 的 md5 精确映射 + local_id 定位）
    if chat and local_id and ts:
        try:
            cands = bubble_paths(wxid, chat, local_id, ts,
                                 bubble_md5=bubble_md5, xml_md5=md5)
        except Exception as e:
            cands = []
            _candidate_failed("气泡枚举", acc_out_dir, e, label)
        if not cands:
            event(f"图片气泡未命中: {label}")
        for f in cands:
            try:
                data = f.read_bytes()
                head = data[:6]
                if head == V2_MAGIC:
                    for aes_key, xor_key in candidate_keys(wxid):
                        body, ctype = decrypt_v2_body(data, aes_key, xor_key)
                        if body and not _plausible_image(body):
                            event(f"气泡产物不完整，跳过: {label} ({len(body)}B)")
                            last_err = "解密产物不完整"
                            continue
                        if body:
                            _remember_key(wxid, aes_key, xor_key)
                            event(f"图片气泡命中: {label} ← {f.name[:20]}… ({len(body)}B)")
                            r = _emit(body, ctype.split("/")[1])
                            if r[0] is not None:
                                return r
                            continue
                    last_err = "Bubble V2 密钥未命中"
                else:
                    ext, ctype = _image_sig(data)
                    if ext and _plausible_image(data):
                        event(f"图片气泡命中(明文): {label} ← {f.name[:20]}…")
                        r = _emit(data, ext)
                        if r[0] is not None:
                            return r
                    last_err = "Bubble 未知格式"
            except OSError as e:
                _media_logger.detailed(
                    "media", f"气泡读取失败 {f.name[:24]}: {type(e).__name__}")
                last_err = "未找到文件"
                continue
            except Exception as e:
                _candidate_failed("气泡", f, e, label)
                last_err = "Bubble 处理失败"
                continue

    # ③ Thumb 明文缩略图
    if chat and local_id and ts:
        try:
            thumbs = thumb_paths(wxid, chat, local_id, ts)
        except Exception as e:
            thumbs = []
            _candidate_failed("缩略图枚举", acc_out_dir, e, label)
        if not thumbs:
            event(f"图片三级来源全部未命中: {label}")
        for f in thumbs:
            try:
                data = f.read_bytes()
                ext, ctype = _image_sig(data)
                if ext and _plausible_image(data):
                    event(f"缩略图命中: {label} ← {f.name[:20]}…")
                    r = _emit(data, ext)
                    if r[0] is not None:
                        return r
            except OSError as e:
                _media_logger.detailed(
                    "media", f"缩略图读取失败 {f.name[:24]}: {type(e).__name__}")
                last_err = "未找到文件"
                continue
            except Exception as e:
                _candidate_failed("缩略图", f, e, label)
                last_err = "缩略图处理失败"
                continue
        last_err = "本地无原图/气泡/缩略图"
    return None, last_err


def _remember_key(wxid_full: str, aes_key: bytes, xor_key: int) -> None:
    """把验证成功的派生 key 记下来（只存密钥，不存明文）。

    写缓存失败绝不能影响图片本身：静态目录里多个导出进程/请求线程会同时
    读改写这个文件，旧实现把异常一路上抛——已经成功解密的图片被记成
    ok=False（导出）或直接 500（网页端）。这里吞掉 OSError 只留痕。
    线程内用锁串行化"读-改-写"，跨进程靠唯一临时名（_save_key_cache）。
    """
    try:
        wx_clean = clean_wxid(wxid_full)
        rec = {"aes": aes_key.hex(), "xor": f"{xor_key:02x}"}
        with _KEY_CACHE_LOCK:
            cache = _load_key_cache()
            if cache.get(wx_clean) == rec:
                return
            cache[wx_clean] = rec
            _save_key_cache(cache)
    except OSError as e:
        try:
            _media_logger.warn("media", f"派生密钥缓存写入失败（本次解密不受影响）: "
                                        f"{type(e).__name__}: {e}")
        except Exception:
            pass


def extract_md5_from_xml(text: str):
    # 左边界：真实 XML 里并存 originsourcemd5 / androidmd5 / cdnthumbmd5 等属性，
    # 裸 `md5\s*=` 只靠"真实 md5 属性恰好排在前面"才不误命中（实测 4343 条 0 例，
    # 但那是运气）。加左边界后与属性顺序无关。
    m = re.search(r'(?<![0-9A-Za-z_])md5\s*=\s*["\']([0-9a-fA-F]{32})["\']', text)
    return m.group(1).lower() if m else None
