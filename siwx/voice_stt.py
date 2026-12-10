"""本地离线语音转文字引擎（Apple Silicon MLX Whisper 优先 + 多引擎兜底 + SQLite 缓存）。

职责：
1. 复用 siwx.voice 解码微信 SILK 语音为 WAV；
2. 完全在本地离线转写为中文/多语种文本（优先 mlx-whisper Metal GPU 加速，
   次选 faster-whisper / whisper-cli，零云端上传）；
3. 将转写结果持久化缓存到 data_dir()/voice_transcripts/<account>.sqlite，
   供聊天页展示、全库全文搜索与 AI 聊天分析/人物档案无缝复用。
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from siwx import logger as _slog, paths as _paths, validate, voice as _voice

_DB_LOCK = threading.Lock()
_TRANSCRIBE_LOCK = threading.Lock()
_BATCH_LOCK = threading.Lock()

# 默认选用速度快、中文准确率优秀的 Apple Silicon Whisper 小模型（约 460MB，首次自动缓存）
DEFAULT_MLX_MODEL = "mlx-community/whisper-small-mlx"
DEFAULT_FASTER_WHISPER_MODEL = "small"


def _no_window_kwargs() -> dict[str, Any]:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64")


def _ro_sqlite_uri(path: Path) -> str:
    """构造安全的只读 SQLite URI，防止 Windows 路径包含 #/?/% 时打开失败。"""
    return path.resolve().as_uri() + "?mode=ro"


def _connect_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return conn

_BATCH_STATE: dict[str, Any] = {
    "running": False,
    "account": "",
    "chat": "",
    "total": 0,
    "done": 0,
    "ok": 0,
    "failed": 0,
    "error": "",
    "engine": "",
}


def _db_path(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号: {account}")
    d = _paths.data_dir() / "voice_transcripts"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{account}.sqlite"


def _init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transcripts (
            chat TEXT NOT NULL,
            local_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            svr_id TEXT NOT NULL DEFAULT '',
            sender TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL,
            engine TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (chat, local_id, ts)
        );
        CREATE INDEX IF NOT EXISTS idx_vtx_chat ON transcripts(chat, ts DESC);
    """)


def detect_engine() -> dict[str, Any]:
    """探测本机可用的离线语音转写引擎（不触发模型下载）。"""
    if _is_apple_silicon():
        try:
            import mlx_whisper  # noqa: F401
            return {
                "available": True,
                "engine": "mlx-whisper",
                "label": "MLX Whisper (Apple Silicon GPU 离线)",
                "model": os.environ.get("SIWX_WHISPER_MODEL", DEFAULT_MLX_MODEL),
            }
        except Exception:
            pass

    try:
        import faster_whisper  # noqa: F401
        return {
            "available": True,
            "engine": "faster-whisper",
            "label": "Faster-Whisper (本地离线)",
            "model": os.environ.get("SIWX_WHISPER_MODEL", DEFAULT_FASTER_WHISPER_MODEL),
        }
    except Exception:
        pass

    for cmd in ("whisper-cli", "whisper-cpp", "whisper"):
        path = shutil.which(cmd)
        if path:
            return {
                "available": True,
                "engine": cmd,
                "label": f"{cmd} (本机命令行离线)",
                "path": path,
            }

    if _is_apple_silicon():
        return {
            "available": False,
            "engine": "",
            "label": "未安装本地语音模型（建议安装 mlx-whisper 或 faster-whisper）",
            "install_hint": "uv pip install mlx-whisper",
        }
    if sys.platform == "win32":
        return {
            "available": False,
            "engine": "",
            "label": "未安装本地语音模型（建议安装 faster-whisper，或安装 whisper-cli 并加入 PATH）",
            "install_hint": "pip install faster-whisper",
        }
    return {
        "available": False,
        "engine": "",
        "label": "未安装本地语音模型（建议安装 faster-whisper 或 whisper-cli）",
        "install_hint": "pip install faster-whisper",
    }


def _find_whisper_cpp_model() -> str:
    """查找 whisper.cpp (whisper-cli) 可用的 ggml 模型文件路径。"""
    env_model = (os.environ.get("SIWX_WHISPER_CPP_MODEL") or os.environ.get("SIWX_WHISPER_MODEL") or "").strip()
    if env_model and Path(env_model).is_file():
        return env_model
    search_dirs = [
        _paths.data_dir() / "whisper_models",
        Path.home() / ".cache" / "whisper",
        Path.home() / "whisper.cpp" / "models",
    ]
    for d in search_dirs:
        if not d.is_dir():
            continue
        for pat in ("ggml-small*.bin", "ggml-medium*.bin", "ggml-base*.bin", "ggml-*.bin"):
            hits = sorted(d.glob(pat))
            if hits:
                return str(hits[0])
    return ""


def _build_cli_stt_cmd(
    engine_name: str,
    cmd_path: str,
    wav_path: Path,
    out_prefix: Path,
    language: str,
) -> tuple[list[str], Path]:
    """按不同 CLI 形态构造命令行及预期输出文本路径。"""
    lang = language or "zh"
    if engine_name in ("whisper-cli", "whisper-cpp"):
        cmd = [cmd_path, "-f", str(wav_path), "-l", lang, "-otxt", "-of", str(out_prefix), "--no-timestamps"]
        model_path = _find_whisper_cpp_model()
        if model_path:
            cmd.extend(["-m", model_path])
        return cmd, Path(str(out_prefix) + ".txt")
    # OpenAI whisper Python CLI
    cmd = [
        cmd_path,
        str(wav_path),
        "--language",
        lang,
        "--output_format",
        "txt",
        "--output_dir",
        str(wav_path.parent),
    ]
    return cmd, wav_path.with_suffix(".txt")


def _clean_whisper_cli_stdout(stdout: str) -> str:
    """从 whisper-cli 标准输出兜底提取纯文本（去除时间戳前缀）。"""
    lines = []
    for ln in (stdout or "").splitlines():
        s = re.sub(r"^\[\d{2}:\d{2}:\d{2}[.,]\d+\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d+\]\s*", "", ln.strip())
        if s:
            lines.append(s)
    return " ".join(lines).strip()


def _run_offline_stt(wav_bytes: bytes, language: str = "zh") -> tuple[str, str]:
    """对 WAV 字节流执行本地离线识别 → (转写文本, 使用的引擎名)。"""
    eng = detect_engine()
    if not eng.get("available"):
        hint = eng.get("install_hint") or "pip install faster-whisper"
        raise RuntimeError(
            f"本机尚未安装离线语音识别引擎（请先运行 {hint}，或安装 whisper-cli 后重试）"
        )

    fd, tmp_name = tempfile.mkstemp(prefix="siwx_stt_", suffix=".wav")
    os.close(fd)
    wav_path = Path(tmp_name)
    out_prefix = wav_path.with_suffix("")
    txt_file: Path | None = None
    try:
        wav_path.write_bytes(wav_bytes)
        name = eng["engine"]
        if name == "mlx-whisper":
            import mlx_whisper
            model_repo = eng.get("model") or DEFAULT_MLX_MODEL
            # 在 Apple Silicon Metal GPU 上串行转写，避免并发爆显存
            with _TRANSCRIBE_LOCK:
                res = mlx_whisper.transcribe(
                    str(wav_path),
                    path_or_hf_repo=model_repo,
                    language=language or "zh",
                    condition_on_previous_text=False,
                )
            text = str((res or {}).get("text") or "").strip()
            return text, "MLX Whisper"

        if name == "faster-whisper":
            from faster_whisper import WhisperModel
            model_name = eng.get("model") or DEFAULT_FASTER_WHISPER_MODEL
            with _TRANSCRIBE_LOCK:
                model = WhisperModel(model_name, device="auto", compute_type="int8")
                segs, _ = model.transcribe(str(wav_path), language=language or "zh")
                text = "".join(s.text for s in segs).strip()
            return text, "Faster-Whisper"

        # CLI 兜底（whisper-cli / whisper-cpp / whisper）
        cmd_path = eng.get("path") or name
        cli_cmd, txt_file = _build_cli_stt_cmd(name, cmd_path, wav_path, out_prefix, language or "zh")
        with _TRANSCRIBE_LOCK:
            proc = subprocess.run(
                cli_cmd,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                **_no_window_kwargs(),
            )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[:300]
            if name in ("whisper-cli", "whisper-cpp") and ("model" in err.lower() or "failed to open" in err.lower()):
                raise RuntimeError(
                    f"{name} 缺少 ggml 模型文件，请设置环境变量 SIWX_WHISPER_CPP_MODEL 指向模型 .bin 文件（详情：{err}）"
                )
            raise RuntimeError(f"{name} 转写失败 (退出码 {proc.returncode})：{err or '未知错误'}")

        text = ""
        if txt_file and txt_file.is_file():
            text = txt_file.read_text(encoding="utf-8", errors="replace").strip()
        if not text and proc.stdout:
            text = _clean_whisper_cli_stdout(proc.stdout)
        return text, name
    finally:
        wav_path.unlink(missing_ok=True)
        if txt_file is not None:
            txt_file.unlink(missing_ok=True)


def get_cached_transcript(account: str, chat: str, local_id: int, ts: int) -> dict[str, Any] | None:
    """查询单条语音的本地转写缓存。"""
    if not validate.valid_account(account):
        return None
    p = _db_path(account)
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(_ro_sqlite_uri(p), uri=True, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT text, engine, updated_at FROM transcripts WHERE chat = ? AND local_id = ? AND ts = ?",
                (chat, int(local_id or 0), int(ts or 0)),
            ).fetchone()
            if row:
                return {"text": row[0], "engine": row[1], "updated_at": row[2], "cached": True}
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return None


def save_transcript(
    account: str,
    chat: str,
    local_id: int,
    ts: int,
    text: str,
    engine: str = "",
    svr_id: str = "",
    sender: str = "",
) -> None:
    """持久化单条语音转写结果。"""
    now = int(time.time())
    with _DB_LOCK:
        conn = _connect_rw(_db_path(account))
        try:
            _init_db(conn)
            conn.execute(
                """INSERT OR REPLACE INTO transcripts
                   (chat, local_id, ts, svr_id, sender, text, engine, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (chat, int(local_id or 0), int(ts or 0), str(svr_id or ""),
                 str(sender or ""), text.strip(), engine, now),
            )
            conn.commit()
        finally:
            conn.close()


def load_chat_transcripts(account: str, chat: str) -> dict[tuple[int, int], str]:
    """批量加载某会话的全部已转写语音 {(local_id, ts): text}。"""
    if not validate.valid_account(account):
        return {}
    p = _paths.data_dir() / "voice_transcripts" / f"{account}.sqlite"
    if not p.is_file():
        return {}
    out: dict[tuple[int, int], str] = {}
    try:
        conn = sqlite3.connect(_ro_sqlite_uri(p), uri=True, timeout=5.0)
        try:
            for lid, ts, text in conn.execute(
                "SELECT local_id, ts, text FROM transcripts WHERE chat = ?",
                (chat,),
            ):
                if text:
                    out[(int(lid), int(ts))] = text
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return out


def attach_transcripts(account: str, chat: str, msgs: list[dict]) -> None:
    """为聊天页返回的消息列表挂载已缓存的语音转写文本（零额外解码开销）。"""
    if not msgs or not any(m.get("kind") == "voice" for m in msgs):
        return
    tx_map = load_chat_transcripts(account, chat)
    if not tx_map:
        return
    for m in msgs:
        if m.get("kind") != "voice":
            continue
        t = tx_map.get((int(m.get("id") or 0), int(m.get("ts") or 0)))
        if t:
            m["transcript"] = t


def search_transcripts(account: str, q: str, limit: int = 80) -> list[dict[str, Any]]:
    """跨会话检索所有已转写的语音文本（无缝融入全库全文搜索）。"""
    if not q or not validate.valid_account(account):
        return []
    p = _paths.data_dir() / "voice_transcripts" / f"{account}.sqlite"
    if not p.is_file():
        return []
    like_q = f"%{q.strip()}%"
    out = []
    try:
        conn = sqlite3.connect(_ro_sqlite_uri(p), uri=True, timeout=5.0)
        try:
            for chat, lid, ts, sender, text in conn.execute(
                """SELECT chat, local_id, ts, sender, text FROM transcripts
                   WHERE text LIKE ? ORDER BY ts DESC LIMIT ?""",
                (like_q, max(1, min(int(limit), 300))),
            ):
                out.append({
                    "chat": chat,
                    "local_id": int(lid),
                    "ts": int(ts),
                    "sender": sender or "",
                    "text": text,
                })
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return out


def count_transcripts(account: str) -> int:
    if not validate.valid_account(account):
        return 0
    p = _paths.data_dir() / "voice_transcripts" / f"{account}.sqlite"
    if not p.is_file():
        return 0
    try:
        conn = sqlite3.connect(_ro_sqlite_uri(p), uri=True, timeout=5.0)
        try:
            row = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _parse_svr_id(svr_id: Any) -> int:
    try:
        s = str(svr_id or "").strip()
        return int(s) if s else 0
    except (TypeError, ValueError):
        return 0


def transcribe_message(
    account: str,
    chat: str,
    local_id: int = 0,
    ts: int = 0,
    svr_id: str = "",
    sender: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """对单条语音消息执行解包 + 离线转写 + 缓存。"""
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return {"ok": False, "error": "账号不存在或未解密"}

    if not force:
        hit = get_cached_transcript(account, chat, local_id, ts)
        if hit:
            return {"ok": True, **hit}

    # 复用 siwx.voice 从 media_*.db 取出 SILK/原始语音并转为 WAV
    raw_voice, voice_info = _voice.get_voice(
        acc,
        chat=chat,
        local_id=int(local_id or 0),
        svr_id=_parse_svr_id(svr_id),
        ts=int(ts or 0),
    )
    if not raw_voice:
        reason = voice_info if isinstance(voice_info, str) and voice_info else "本机未找到该条语音的音频数据（可能尚未在微信下载）"
        return {"ok": False, "error": reason}

    wav_bytes, transcode_info = _voice.transcode_voice(raw_voice, target="wav")
    if not wav_bytes:
        reason = transcode_info if isinstance(transcode_info, str) and transcode_info else "语音解码为 WAV 失败"
        return {"ok": False, "error": reason}

    try:
        text, eng_name = _run_offline_stt(wav_bytes, language="zh")
    except Exception as e:
        _slog.warn("voice-stt", f"离线转写失败: {type(e).__name__}: {e}")
        return {"ok": False, "error": str(e)}

    save_transcript(
        account, chat, int(local_id or 0), int(ts or 0),
        text=text, engine=eng_name, svr_id=str(svr_id or ""), sender=str(sender or ""),
    )
    return {"ok": True, "text": text, "engine": eng_name, "cached": False}


def get_batch_status() -> dict[str, Any]:
    with _BATCH_LOCK:
        return dict(_BATCH_STATE)


def start_batch_transcribe(account: str, chat: str, limit: int = 40) -> dict[str, Any]:
    """后台批量离线转写指定会话最近 N 条未转写的语音消息。"""
    eng = detect_engine()
    if not eng.get("available"):
        return {"started": False, "error": eng.get("label")}
    acc = validate.account_dir(account, must_exist=True)
    if acc is None:
        return {"started": False, "error": "账号不存在或未解密"}

    with _BATCH_LOCK:
        if _BATCH_STATE["running"]:
            return {"started": False, "error": "已有批量语音转写任务在运行"}
        _BATCH_STATE.update({
            "running": True, "account": account, "chat": chat,
            "total": 0, "done": 0, "ok": 0, "failed": 0,
            "error": "", "engine": eng.get("label", ""),
        })

    def _worker():
        try:
            from siwx import api_chat
            import hashlib
            table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
            cached = load_chat_transcripts(account, chat)
            targets = []
            for db in reversed(api_chat.shards_for(acc, chat)):
                conn = sqlite3.connect(_ro_sqlite_uri(Path(db)), uri=True, timeout=5.0)
                try:
                    for lid, sid, ts in conn.execute(
                        f"SELECT local_id, server_id, create_time FROM [{table}] "
                        f"WHERE (local_type & 65535) = 34 ORDER BY create_time DESC LIMIT ?",
                        (max(1, min(int(limit), 200)),),
                    ):
                        if (int(lid or 0), int(ts or 0)) not in cached:
                            targets.append((int(lid or 0), str(sid or ""), int(ts or 0)))
                except sqlite3.Error:
                    continue
                finally:
                    conn.close()
                if len(targets) >= limit:
                    break
            targets = targets[:limit]
            with _BATCH_LOCK:
                _BATCH_STATE["total"] = len(targets)
            for lid, sid, ts in targets:
                res = transcribe_message(account, chat, local_id=lid, ts=ts, svr_id=sid)
                with _BATCH_LOCK:
                    _BATCH_STATE["done"] += 1
                    if res.get("ok"):
                        _BATCH_STATE["ok"] += 1
                    else:
                        _BATCH_STATE["failed"] += 1
        except Exception as e:
            with _BATCH_LOCK:
                _BATCH_STATE["error"] = str(e)
        finally:
            with _BATCH_LOCK:
                _BATCH_STATE["running"] = False

    threading.Thread(target=_worker, name="siwx-voice-stt", daemon=True).start()
    return {"started": True, "status": get_batch_status()}
