"""已解密明文微信数据库文件夹一键导入引擎 & 原生目录选择辅助。

面向以下两类用户实现「零破解、免密钥直接导入」：
  1. 已经在其他工具（如 WeChatDataAnalysis / wechat-decrypt / PyWxDump / WeFlow）
     或借用 Windows 电脑完成解密、手头已有明文 .db 文件夹的用户；
  2. 换机/迁移明文备份目录的用户。

核心能力：
  - 递归扫描目录并校验前 16 字节 SQLite 3 魔数（精准区分明文库与未解密加密库）；
  - 通过只读读取 sqlite_master 表名特征，自动归类到标准 output/<account>/{message,contact,session,sns,favorite,hardlink,media,head_image,emoticon} 结构；
  - 仅执行只读复制，绝不改动或删除用户的源目录；
  - 提供跨平台原生系统文件夹选择对话框（macOS 用 osascript，Windows 用纯 ctypes 原生 Win32 对话框，Linux 回退 zenity/kdialog），告别手敲路径。
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from siwx import logger as _slog
from siwx import paths as _paths
from siwx import validate

SQLITE_MAGIC = b"SQLite format 3\x00"
_WXID_SEG_RE = re.compile(r"^(wxid_[A-Za-z0-9_-]{4,})$", re.I)
_SAFE_ACC_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_SCAN_DEPTH = 4


def _is_plain_sqlite(path: Path) -> bool:
    """检查文件是否为未加密的标准 SQLite 3 明文数据库。"""
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def _read_sqlite_tables(path: Path) -> set[str]:
    """只读读取 SQLite 数据库内的顶层表名集合（用于精准自动归类）。"""
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' LIMIT 400"
            ).fetchall()
            return {str(r[0]) for r in rows if r and r[0]}
        finally:
            conn.close()
    except sqlite3.Error:
        return set()


def _classify_db(path: Path, tables: set[str]) -> tuple[str, str]:
    """根据表结构特征 + 文件名，确定 (目标子目录, 目标文件名)。"""
    name = path.name
    low = name.lower()
    t_low = {t.lower() for t in tables}

    # 1. 消息分片库（微信 4.x Msg_<md5> 或 Name2Id）
    if any(t.startswith("Msg_") for t in tables) or "name2id" in t_low or low.startswith(("message", "biz_message")):
        return "message", name
    # 2. 联系人库
    if "contact" in t_low or low == "contact.db":
        return "contact", "contact.db"
    # 3. 会话列表库
    if "sessiontable" in t_low or low == "session.db":
        return "session", "session.db"
    # 4. 朋友圈库
    if "snstimeline" in t_low or low == "sns.db":
        return "sns", "sns.db"
    # 5. 微信收藏库
    if any(k in t_low for k in ("favdataitem", "favitem", "fav_item", "favorite")) or "favorite" in low or low.startswith("fav"):
        return "favorite", "favorite.db"
    # 6. 媒体硬链接索引库
    if any("hardlink" in t for t in t_low) or "hardlink" in low:
        return "hardlink", "hardlink.db"
    # 7. 语音/媒体分片库
    if "voiceinfo" in t_low or low.startswith("media"):
        return "media", name
    # 8. 头像库
    if "head_image" in t_low or "headimage" in low or "head_image" in low:
        return "head_image", "head_image.db"
    # 9. 自定义表情库
    if "emoticon" in low or any("emoticon" in t for t in t_low):
        return "emoticon", "emoticon.db"

    # 兜底：保留父级子目录或放进 extra
    return "extra", name


def _sanitize_account_name(raw: str) -> str:
    """清洗为符合 validate.account_dir 单段规则的合法账号目录名。"""
    s = (raw or "").strip()
    s = _SAFE_ACC_RE.sub("_", s).strip("._-")
    if not s or s in (".", ".."):
        return ""
    return s[:64]


def _guess_account_name(src_dir: Path, classified: list[dict[str, Any]]) -> str:
    """从路径片段或已扫描的明文数据库中推断友好的默认账号名。"""
    # 1. 优先从源路径各段提取 wxid_*
    for part in reversed(src_dir.parts):
        m = _WXID_SEG_RE.match(part.strip())
        if m:
            return m.group(1)

    # 2. 若包含 contact.db 或已存在的路径父名，优先使用合理名称
    cand = src_dir.name.strip()
    if cand.lower() in ("db_storage", "decrypted", "output", "databases", "db", "wechat", "msg"):
        cand = src_dir.parent.name.strip() or "imported_account"
    cleaned = _sanitize_account_name(cand)
    if not cleaned:
        cleaned = f"imported_{time.strftime('%Y%m%d_%H%M')}"
    return cleaned


def _iter_db_candidates(root: Path) -> list[Path]:
    """有界递归扫描目标目录下的 .db / .sqlite / .sqlite3 文件。"""
    results: list[Path] = []
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        depth = len(cur.parts) - root_depth
        # 跳过隐藏目录与虚拟环境目录
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d not in ("__pycache__", "node_modules", ".venv")
        ]
        if depth >= _MAX_SCAN_DEPTH:
            dirnames[:] = []
        for fn in sorted(filenames):
            low = fn.lower()
            if low.endswith(("-wal", "-shm", "-journal")):
                continue
            if low.endswith((".db", ".sqlite", ".sqlite3")):
                results.append(cur / fn)
    return results


def inspect_decrypted_dir(src_path: str) -> dict[str, Any]:
    """预检用户指定的已解密文件夹，识别全部明文 SQLite 库及其分类。"""
    raw = (src_path or "").strip().strip('"').strip("'")
    if not raw:
        return {"ok": False, "error": "请输入或选择一个包含已解密数据库的文件夹路径。"}
    p = Path(raw).expanduser()
    if p.is_file() and p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        p = p.parent
    if not p.is_dir():
        return {"ok": False, "error": f"目录不存在或无法访问：{raw}"}

    try:
        os.listdir(p)
    except PermissionError:
        return {
            "ok": False,
            "error": "无权限读取该目录（Permission denied）。请检查文件夹访问权限或将其移动到文稿/下载目录。",
        }
    except OSError as e:
        return {"ok": False, "error": f"无法读取目录：{e}"}

    all_files = _iter_db_candidates(p)
    if not all_files:
        return {"ok": False, "error": "该目录下未发现任何 .db / .sqlite 数据库文件。"}

    plain_items: list[dict[str, Any]] = []
    encrypted_count = 0
    total_bytes = 0
    categories: dict[str, int] = {}

    for fp in all_files:
        try:
            sz = fp.stat().st_size
        except OSError:
            continue
        if sz < 100:
            continue
        if not _is_plain_sqlite(fp):
            if sz >= 4096:
                encrypted_count += 1
            continue
        tables = _read_sqlite_tables(fp)
        cat, dst_name = _classify_db(fp, tables)
        categories[cat] = categories.get(cat, 0) + 1
        total_bytes += sz
        plain_items.append({
            "src": str(fp),
            "rel": fp.relative_to(p).as_posix(),
            "category": cat,
            "dst_name": dst_name,
            "size_mb": round(sz / 1048576.0, 2),
            "table_count": len(tables),
        })

    if not plain_items:
        if encrypted_count > 0:
            return {
                "ok": False,
                "encrypted_count": encrypted_count,
                "error": (
                    f"检测到 {encrypted_count} 个数据库文件，但它们都仍是加密状态（非明文 SQLite）。"
                    "请改用「一键提取密钥」或「手动粘贴/拖入密钥」进行解密。"
                ),
            }
        return {"ok": False, "error": "未找到可识别的明文 SQLite 微信数据库文件。"}

    has_core = bool(categories.get("message") or categories.get("sns") or categories.get("favorite"))
    suggested = _guess_account_name(p, plain_items)

    return {
        "ok": True,
        "source_dir": str(p.resolve()),
        "suggested_account": suggested,
        "plain_count": len(plain_items),
        "encrypted_count": encrypted_count,
        "has_core_data": has_core,
        "categories": categories,
        "total_mb": round(total_bytes / 1048576.0, 2),
        "files": plain_items[:80],
    }


def import_decrypted_dir(
    src_path: str,
    account_name: str | None = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """将已解密明文数据库目录按标准结构复制到本应用 output/<account> 目录中。"""
    info = inspect_decrypted_dir(src_path)
    if not info.get("ok"):
        return info

    acc = _sanitize_account_name(account_name or info["suggested_account"])
    if not acc:
        return {"ok": False, "error": "账号名称不合法，请使用字母、数字、下划线或短横线。"}

    out_root = _paths.out_root()
    out_root.mkdir(parents=True, exist_ok=True)
    target_dir = validate.account_dir(acc, must_exist=False)
    if target_dir is None:
        return {"ok": False, "error": f"账号名称包含非法字符或越界：{acc}"}

    if target_dir.exists() and not overwrite:
        return {"ok": False, "error": f"账号目录 {acc} 已存在，请更换名称或开启覆盖导入。"}

    target_dir.mkdir(parents=True, exist_ok=True)

    # 重新收集全量明文文件（inspect 只截断返回前 80 条用于 UI 预览）
    src_root = Path(info["source_dir"])
    copied = 0
    categories: dict[str, int] = {}
    used_dst: set[Path] = set()

    for fp in _iter_db_candidates(src_root):
        try:
            if fp.stat().st_size < 100 or not _is_plain_sqlite(fp):
                continue
        except OSError:
            continue
        tables = _read_sqlite_tables(fp)
        cat, dst_name = _classify_db(fp, tables)
        dst_sub = target_dir / cat
        dst_sub.mkdir(parents=True, exist_ok=True)
        dst = dst_sub / dst_name
        # 同分类下若有多个同名非主库文件，自动追加序号防止互相覆盖
        if dst in used_dst:
            stem, suf = Path(dst_name).stem, Path(dst_name).suffix
            idx = 1
            while (dst_sub / f"{stem}_{idx}{suf}") in used_dst:
                idx += 1
            dst = dst_sub / f"{stem}_{idx}{suf}"
        used_dst.add(dst)

        # 避免源路径与目标路径为同一文件
        try:
            if fp.resolve() != dst.resolve():
                shutil.copy2(fp, dst)
        except OSError as e:
            _slog.warn("import", f"复制明文库失败 {fp.name}: {e}")
            continue

        # 顺带复制同名的 -wal / -shm（若存在）保证 SQLite 事务完整
        for ext in ("-wal", "-shm"):
            side = fp.with_name(fp.name + ext)
            if side.is_file():
                side_dst = dst.with_name(dst.name + ext)
                try:
                    if side.resolve() != side_dst.resolve():
                        shutil.copy2(side, side_dst)
                except OSError:
                    pass

        copied += 1
        categories[cat] = categories.get(cat, 0) + 1

    if copied == 0:
        return {"ok": False, "error": "未能成功复制任何明文数据库文件，请检查读写权限。"}

    # 写入导入来源标记，方便界面识别该账号为外部直导
    meta_file = target_dir / ".siwx_imported.json"
    try:
        meta_file.write_text(
            json.dumps(
                {
                    "account": acc,
                    "imported_at": int(time.time()),
                    "copied": copied,
                    "categories": categories,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass

    _slog.info("import", f"外部已解密数据库导入成功: account={acc}, count={copied}, cats={categories}")
    return {
        "ok": True,
        "account": acc,
        "target_dir": str(target_dir),
        "copied": copied,
        "categories": categories,
        "message": (
            f"导入成功！已为账号「{acc}」导入 {copied} 个明文数据库"
            f"（消息分片 {categories.get('message', 0)} 个"
            f"{'、含联系人' if categories.get('contact') else ''}"
            f"{'、含朋友圈' if categories.get('sns') else ''}"
            f"{'、含收藏' if categories.get('favorite') else ''}）。"
        ),
    }


class _BROWSEINFOW(ctypes.Structure):
    """Win32 BROWSEINFOW 结构体（64 位安全指针布局）。"""

    _fields_ = [
        ("hwndOwner", ctypes.c_void_p),
        ("pidlRoot", ctypes.c_void_p),
        ("pszDisplayName", ctypes.POINTER(ctypes.c_wchar)),
        ("lpszTitle", ctypes.c_wchar_p),
        ("ulFlags", ctypes.c_uint32),
        ("lpfn", ctypes.c_void_p),
        ("lParam", ctypes.c_ssize_t),
        ("iImage", ctypes.c_int),
    ]


_COINIT_APARTMENTTHREADED = 0x2
_BIF_RETURNONLYFSDIRS = 0x00000001
_BIF_EDITBOX = 0x00000010
_BIF_NEWDIALOGSTYLE = 0x00000040


def _pick_folder_windows(prompt: str, timeout: float = 120.0) -> dict[str, Any]:
    """通过纯 ctypes 在独立 STA 线程调用 Win32 原生 SHBrowseForFolderW 选择文件夹。"""
    result: dict[str, Any] = {}

    def _sta_worker() -> None:
        ole32 = ctypes.WinDLL("ole32")
        shell32 = ctypes.WinDLL("shell32")

        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(_BROWSEINFOW)]
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        shell32.SHGetPathFromIDListW.restype = ctypes.c_int

        hr = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        com_inited = hr in (0, 1)  # S_OK / S_FALSE
        pidl = None
        try:
            display_buf = ctypes.create_unicode_buffer(260)
            bi = _BROWSEINFOW()
            bi.hwndOwner = None
            bi.pidlRoot = None
            bi.pszDisplayName = display_buf
            bi.lpszTitle = prompt or "请选择文件夹"
            bi.ulFlags = _BIF_RETURNONLYFSDIRS | _BIF_NEWDIALOGSTYLE | _BIF_EDITBOX
            bi.lpfn = None
            bi.lParam = 0
            bi.iImage = 0

            pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
            if not pidl:
                result.update({"ok": False, "cancelled": True, "error": "已取消选择"})
                return

            path_buf = ctypes.create_unicode_buffer(32768)
            ok = shell32.SHGetPathFromIDListW(pidl, path_buf)
            selected = path_buf.value.strip() if ok else ""
            if selected:
                result.update({"ok": True, "path": selected})
            else:
                result.update({"ok": False, "cancelled": True, "error": "已取消选择"})
        except Exception as e:
            result.update({"ok": False, "error": f"打开系统文件夹选择框失败：{e}"})
        finally:
            if pidl:
                try:
                    ole32.CoTaskMemFree(pidl)
                except Exception:
                    pass
            if com_inited:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass

    t = threading.Thread(target=_sta_worker, name="siwx-win-folder-picker", daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        return {"ok": False, "error": "等待系统文件夹选择超时，请重试或直接粘贴路径。"}
    if not result:
        return {"ok": False, "error": "打开系统文件夹选择框失败，请直接粘贴文件夹路径。"}
    return result


def _pick_folder_linux(prompt: str) -> dict[str, Any]:
    """Linux 桌面环境优先使用 zenity / kdialog 原生目录选择器。"""
    title = prompt or "请选择文件夹"
    if shutil.which("zenity"):
        try:
            r = subprocess.run(
                ["zenity", "--file-selection", "--directory", f"--title={title}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if r.returncode == 0 and r.stdout.strip():
                return {"ok": True, "path": r.stdout.strip().rstrip("/")}
            if r.returncode == 1:
                return {"ok": False, "cancelled": True, "error": "已取消选择"}
        except Exception:
            pass
    if shutil.which("kdialog"):
        try:
            r = subprocess.run(
                ["kdialog", "--getexistingdirectory", str(Path.home()), "--title", title],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if r.returncode == 0 and r.stdout.strip():
                return {"ok": True, "path": r.stdout.strip().rstrip("/")}
            if r.returncode == 1:
                return {"ok": False, "cancelled": True, "error": "已取消选择"}
        except Exception:
            pass
    return {
        "ok": False,
        "unsupported": True,
        "error": "当前环境不支持系统目录弹窗，请直接粘贴文件夹路径。",
    }


def pick_folder_dialog(prompt: str = "请选择微信数据库所在文件夹") -> dict[str, Any]:
    """调用操作系统原生文件夹选择对话框，返回所选目录绝对路径。"""
    if sys.platform == "darwin":
        safe_prompt = (prompt or "请选择文件夹").replace('"', '\\"')
        script = f'POSIX path of (choose folder with prompt "{safe_prompt}")'
        try:
            r = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if r.returncode == 0 and r.stdout.strip():
                return {"ok": True, "path": r.stdout.strip().rstrip("/")}
            if "User canceled" in (r.stderr or "") or r.returncode == 1:
                return {"ok": False, "cancelled": True, "error": "已取消选择"}
            return {"ok": False, "error": (r.stderr or "打开文件夹选择框失败").strip()}
        except Exception as e:
            return {"ok": False, "error": f"调用系统文件夹选择器失败：{e}"}

    if sys.platform == "win32":
        return _pick_folder_windows(prompt)

    return _pick_folder_linux(prompt)
