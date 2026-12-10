"""本地 AI 引擎探测、外部配置一键导入与安全持久化。

支持的引擎来源：
1. 本机 CLI Agent：Claude Code (claude)、Codex (codex)、Antigravity (agy)、
   OpenCode (opencode)、Ollama (本地 HTTP)。
2. 外部 API 配置一键导入：ModelBar (state.json + keys/master-keys)、
   CC Switch (~/.cc-switch/cc-switch.db)。
3. 手动配置的自定义 API（OpenAI Chat / OpenAI Responses / Anthropic Messages）。

安全约定：
- 密钥仅写入用户数据目录 `ai_config.json`（POSIX 下强制 0600 权限）；
- 返回给前端的视图一律掩码脱敏，不回传明文 api_key。
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
try:
    import tomllib  # Python 3.11+ 标准库
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 兼容回退
    tomllib = None  # type: ignore[assignment]
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from siwx import logger as log
from siwx import paths

# macOS 从 Finder 启动 .app 时 PATH 极简，需要补充常见用户级 CLI 安装目录
_EXTRA_BIN_DIRS = (
    "~/.local/bin",
    "~/.npm-global/bin",
    "~/.opencode/bin",
    "~/.bun/bin",
    "~/.cargo/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
)

# 已知本地 CLI Agent 定义表
_CLI_SPECS = (
    {
        "id": "cli:claude",
        "cli_type": "claude",
        "bin": "claude",
        "name": "Claude Code",
        "badge": "本机 CLI",
        "description": "直接调用本机 Claude Code 命令行分析聊天与生成档案，无需额外配置密钥。",
        "version_args": ["--version"],
    },
    {
        "id": "cli:codex",
        "cli_type": "codex",
        "bin": "codex",
        "name": "Codex",
        "badge": "本机 CLI",
        "description": "直接调用本机 OpenAI Codex CLI（只读沙盒模式）进行对话分析与建档。",
        "version_args": ["--version"],
    },
    {
        "id": "cli:agy",
        "cli_type": "agy",
        "bin": "agy",
        "name": "Antigravity",
        "badge": "本机 CLI",
        "description": "直接调用本机 Antigravity CLI（agy）执行深度关系分析与风格生成。",
        "version_args": ["--help"],
    },
    {
        "id": "cli:opencode",
        "cli_type": "opencode",
        "bin": "opencode",
        "name": "OpenCode",
        "badge": "本机 CLI",
        "description": "直接调用本机 OpenCode CLI（无痕归档会话模式）进行本地分析。",
        "version_args": ["--version"],
    },
    {
        "id": "cli:ollama",
        "cli_type": "ollama",
        "bin": "ollama",
        "name": "Ollama 本地模型",
        "badge": "纯离线",
        "description": "调用本机 Ollama 模型（数据完全不出本机，隐私性最高）。",
        "version_args": ["--version"],
    },
)

# CLI 探测短期缓存（避免频繁子进程检查拖慢页面）
_CLI_CACHE: dict[str, Any] = {"ts": 0.0, "items": None}


def _no_window_kwargs() -> dict[str, Any]:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _extra_bin_dirs(env: dict[str, str]) -> list[str]:
    """按平台返回应补充到子进程 PATH 的常见用户级 CLI 安装目录。"""
    dirs: list[str] = []
    if sys.platform == "win32" or os.name == "nt":
        appdata = (env.get("APPDATA") or "").strip()
        localappdata = (env.get("LOCALAPPDATA") or "").strip()
        userprofile = (env.get("USERPROFILE") or str(Path.home())).strip()
        prog_files = (env.get("PROGRAMFILES") or env.get("ProgramFiles") or "").strip()
        if appdata:
            dirs.append(os.path.join(appdata, "npm"))
        if localappdata:
            dirs.extend([
                os.path.join(localappdata, "Programs", "Ollama"),
                os.path.join(localappdata, "Programs", "claude-code"),
                os.path.join(localappdata, "Microsoft", "WinGet", "Links"),
            ])
        if userprofile:
            dirs.extend([
                os.path.join(userprofile, ".local", "bin"),
                os.path.join(userprofile, ".npm-global"),
                os.path.join(userprofile, ".npm-global", "bin"),
                os.path.join(userprofile, ".opencode", "bin"),
                os.path.join(userprofile, ".bun", "bin"),
                os.path.join(userprofile, ".cargo", "bin"),
                os.path.join(userprofile, "scoop", "shims"),
            ])
        if prog_files:
            dirs.append(os.path.join(prog_files, "nodejs"))
    else:
        for raw in _EXTRA_BIN_DIRS:
            dirs.append(os.path.expanduser(raw))
    return dirs


def build_cli_env() -> dict[str, str]:
    """构造补全常见安装目录后的子进程环境变量。"""
    env = dict(os.environ)
    existing = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    seen = {p.lower() if (sys.platform == "win32" or os.name == "nt") else p for p in existing}
    extra = []
    for p in _extra_bin_dirs(env):
        if not p:
            continue
        key = p.lower() if (sys.platform == "win32" or os.name == "nt") else p
        if key not in seen and os.path.isdir(p):
            extra.append(p)
            seen.add(key)
    env["PATH"] = os.pathsep.join(extra + existing)
    return env


def find_executable(name: str) -> str | None:
    """在增强 PATH 中查找可执行文件完整路径。"""
    env = build_cli_env()
    return shutil.which(name, path=env.get("PATH", ""))


def mask_key(key: str) -> str:
    """将 API Key 脱敏为前后少量字符 + 掩码形式，避免明文暴露给前端。"""
    s = (key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return f"{s[:4]}••••{s[-4:]}"


def config_path() -> Path:
    """AI 引擎与导入配置持久化路径。"""
    return paths.data_dir() / "ai_config.json"


def _default_config() -> dict[str, Any]:
    return {
        "active_id": "",
        "active_model": "",
        "cli_models": {},
        "providers": [],
    }


def load_config() -> dict[str, Any]:
    """读取本地 AI 配置，缺失或损坏时回退默认结构。"""
    p = config_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_config()
    except FileNotFoundError:
        return _default_config()
    except Exception as e:
        log.warn("ai", f"ai_config.json 读取失败，已回退默认配置: {e}")
        return _default_config()

    cfg = _default_config()
    cfg["active_id"] = str(raw.get("active_id") or "")
    cfg["active_model"] = str(raw.get("active_model") or "")
    cfg["cli_models"] = raw.get("cli_models") if isinstance(raw.get("cli_models"), dict) else {}
    provs = raw.get("providers")
    cfg["providers"] = [x for x in provs if isinstance(x, dict)] if isinstance(provs, list) else []
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    """原子写入 AI 配置并收紧文件权限为仅当前用户可读。"""
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if os.name != "nt":
            os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def _probe_cli_version(path: str, args: list[str], cli_type: str) -> str:
    """安全探测 CLI 版本号，失败时返回空字符串。"""
    if cli_type == "agy":
        return "CLI 已就绪"
    try:
        proc = subprocess.run(
            [path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            env=build_cli_env(),
            **_no_window_kwargs(),
        )
        out = (proc.stdout or proc.stderr or "").strip()
        if not out:
            return ""
        first = out.splitlines()[0].strip()
        return first[:60]
    except Exception:
        return ""


def _probe_ollama_models(base_url: str = "http://127.0.0.1:11434") -> list[str]:
    """短超时查询本机 Ollama 已安装的模型列表。"""
    url = f"{base_url.rstrip('/')}/api/tags"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        models = []
        for item in data.get("models") or []:
            name = (item.get("name") or item.get("model") or "").strip()
            if name:
                models.append(name)
        return models
    except Exception:
        return []


def detect_local_clis(force: bool = False) -> list[dict[str, Any]]:
    """扫描本机可用的 CLI Agent 与 Ollama 本地模型。"""
    import time
    now = time.monotonic()
    if not force and _CLI_CACHE["items"] is not None and (now - _CLI_CACHE["ts"]) < 30.0:
        return [dict(x) for x in _CLI_CACHE["items"]]

    results: list[dict[str, Any]] = []
    for spec in _CLI_SPECS:
        exe = find_executable(spec["bin"])
        models: list[str] = []
        version = ""
        available = bool(exe)
        if spec["cli_type"] == "ollama":
            models = _probe_ollama_models()
            if models:
                available = True
                version = f"服务运行中 · {len(models)} 个模型"
            elif exe:
                available = False
                version = "已安装（Ollama 服务未启动）"
        elif exe:
            version = _probe_cli_version(exe, list(spec["version_args"]), spec["cli_type"])

        results.append({
            "id": spec["id"],
            "kind": "cli",
            "cli_type": spec["cli_type"],
            "name": spec["name"],
            "badge": spec["badge"],
            "description": spec["description"],
            "available": available,
            "path": exe or "",
            "version": version,
            "models": models,
        })

    _CLI_CACHE["ts"] = now
    _CLI_CACHE["items"] = results
    return [dict(x) for x in results]


# ── ModelBar 扫描与导入 ───────────────────────────────────────────

def _modelbar_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ModelBar"
    if sys.platform == "win32":
        appdata = (os.environ.get("APPDATA") or "").strip()
        if appdata:
            cand = Path(appdata) / "ModelBar"
            if cand.is_dir():
                return cand
    return Path.home() / ".config" / "ModelBar"


def _read_modelbar_key(base_dir: Path, ep_id: str) -> str:
    """按 ModelBar 存储习惯读取端点密钥（优先 keys/<id>.key，次选 master-keys/<id>.master）。"""
    safe_id = (ep_id or "").strip()
    if not safe_id or "/" in safe_id or "\\" in safe_id or ".." in safe_id:
        return ""
    candidates = (
        base_dir / "keys" / f"{safe_id}.key",
        base_dir / "master-keys" / f"{safe_id}.master",
    )
    for fp in candidates:
        if fp.is_file():
            try:
                text = fp.read_text(encoding="utf-8").strip()
                if text:
                    return text
            except OSError:
                continue
    return ""


def _infer_modelbar_protocol(probe: dict[str, Any] | None, base_url: str) -> str:
    """根据 ModelBar 探测结果和 URL 推断最佳调用协议。"""
    p = probe if isinstance(probe, dict) else {}

    def _ok(val: Any) -> bool:
        if val is True:
            return True
        if isinstance(val, dict):
            return bool(val.get("ok") or val.get("supported") or val.get("status") in (200, "ok"))
        if isinstance(val, str):
            return val.lower() in ("ok", "supported", "true", "pass")
        return False

    if _ok(p.get("chat")):
        return "openai-chat"
    if _ok(p.get("messages")):
        return "anthropic"
    if _ok(p.get("responses")):
        return "openai-responses"
    low = (base_url or "").lower()
    if "anthropic" in low:
        return "anthropic"
    return "openai-chat"


def _parse_modelbar_entries(include_secrets: bool = False) -> tuple[Path, list[dict[str, Any]]]:
    base_dir = _modelbar_dir()
    state_file = base_dir / "state.json"
    if not state_file.is_file():
        return base_dir, []
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception as e:
        log.warn("ai", f"ModelBar state.json 解析失败: {e}")
        return base_dir, []

    active_ep = str(data.get("activeEndpointID") or "")
    entries: list[dict[str, Any]] = []
    for ep in data.get("endpoints") or []:
        if not isinstance(ep, dict):
            continue
        ep_id = str(ep.get("id") or "").strip()
        name = str(ep.get("name") or ep_id).strip()
        base_url = str(ep.get("baseURL") or "").strip().rstrip("/")
        if not ep_id or not base_url:
            continue

        raw_models = ep.get("models") or []
        models: list[str] = []
        for m in raw_models:
            if isinstance(m, dict):
                mid = str(m.get("id") or m.get("name") or "").strip()
            else:
                mid = str(m or "").strip()
            if mid and mid not in models:
                models.append(mid)

        selected = str(ep.get("selectedModel") or "").strip()
        if selected and selected not in models:
            models.insert(0, selected)
        if not selected and models:
            selected = models[0]

        key = _read_modelbar_key(base_dir, ep_id)
        protocol = _infer_modelbar_protocol(ep.get("probe"), base_url)
        item: dict[str, Any] = {
            "source": "modelbar",
            "source_ref": f"modelbar:{ep_id}",
            "name": f"ModelBar · {name}",
            "raw_name": name,
            "protocol": protocol,
            "base_url": base_url,
            "model": selected,
            "models": models[:120],
            "models_count": len(models),
            "has_key": bool(key),
            "key_masked": mask_key(key),
            "is_current": ep_id == active_ep,
            "headers": {},
        }
        if include_secrets:
            item["api_key"] = key
        entries.append(item)
    return base_dir, entries


def scan_modelbar() -> dict[str, Any]:
    """扫描本机 ModelBar 配置，返回脱敏可导入清单。"""
    base_dir, entries = _parse_modelbar_entries(include_secrets=False)
    return {
        "source": "modelbar",
        "label": "ModelBar",
        "found": (base_dir / "state.json").is_file(),
        "path": str(base_dir),
        "items": entries,
    }


# ── CC Switch 扫描与导入 ──────────────────────────────────────────

def _cc_switch_db() -> Path:
    return Path.home() / ".cc-switch" / "cc-switch.db"


def _extract_cc_switch_provider(
    pid: str, app_type: str, name: str, is_current: bool, raw_cfg: str
) -> dict[str, Any] | None:
    """将 CC Switch 中不同 app_type 的 settings_config 统一解析为标准 API 项。"""
    try:
        cfg = json.loads(raw_cfg) if raw_cfg else {}
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None

    base_url = ""
    api_key = ""
    protocol = "openai-chat"
    models: list[str] = []
    model = ""
    headers: dict[str, str] = {}

    if app_type in ("claude", "claude-desktop"):
        env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        base_url = str(env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/")
        api_key = str(
            env.get("ANTHROPIC_AUTH_TOKEN")
            or env.get("ANTHROPIC_API_KEY")
            or ""
        ).strip()
        protocol = "anthropic"
        for k in (
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        ):
            mv = str(env.get(k) or "").strip()
            if mv and mv not in models:
                models.append(mv)
        model = models[0] if models else "claude-sonnet-4-5"

    elif app_type == "codex":
        auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
        api_key = str(auth.get("OPENAI_API_KEY") or "").strip()
        toml_str = cfg.get("config") if isinstance(cfg.get("config"), str) else ""
        wire_api = ""
        if toml_str.strip():
            try:
                if tomllib is None:
                    raise RuntimeError("tomllib unavailable")
                parsed = tomllib.loads(toml_str)
                model = str(parsed.get("model") or "").strip()
                mp = str(parsed.get("model_provider") or "").strip()
                mprovs = parsed.get("model_providers")
                if isinstance(mprovs, dict):
                    sec = mprovs.get(mp) if mp and isinstance(mprovs.get(mp), dict) else None
                    if sec is None and mprovs:
                        first_v = next(iter(mprovs.values()))
                        sec = first_v if isinstance(first_v, dict) else None
                    if sec:
                        base_url = str(sec.get("base_url") or "").strip().rstrip("/")
                        wire_api = str(sec.get("wire_api") or "").strip().lower()
            except Exception:
                # Python 3.10 或 TOML 片段不规范时回退正则提取
                m_url = re.search(r'base_url\s*=\s*"([^"]+)"', toml_str)
                if m_url:
                    base_url = m_url.group(1).strip().rstrip("/")
                m_mod = re.search(r'^model\s*=\s*"([^"]+)"', toml_str, re.M)
                if m_mod:
                    model = m_mod.group(1).strip()
                m_wire = re.search(r'wire_api\s*=\s*"([^"]+)"', toml_str)
                if m_wire:
                    wire_api = m_wire.group(1).strip().lower()
        if not base_url and api_key:
            base_url = "https://api.openai.com/v1"
        protocol = "openai-responses" if wire_api == "responses" else "openai-chat"
        if model:
            models.append(model)

    else:
        # 兼容 opencode / pi / mcode / dsh 等通用 OpenAI / Anthropic 结构
        opts = cfg.get("options") if isinstance(cfg.get("options"), dict) else {}
        base_url = str(
            opts.get("baseURL")
            or opts.get("baseUrl")
            or cfg.get("baseUrl")
            or cfg.get("baseURL")
            or ""
        ).strip().rstrip("/")
        api_key = str(opts.get("apiKey") or cfg.get("apiKey") or "").strip()
        if isinstance(opts.get("headers"), dict):
            headers = {str(k): str(v) for k, v in opts["headers"].items() if isinstance(v, str)}
        api_hint = str(cfg.get("api") or cfg.get("npm") or "").lower()
        if "anthropic" in api_hint:
            protocol = "anthropic"
        elif "responses" in api_hint:
            protocol = "openai-responses"
        else:
            protocol = "openai-chat"

        raw_models = cfg.get("models")
        if isinstance(raw_models, dict):
            models = [str(k).strip() for k in raw_models.keys() if str(k).strip()]
        elif isinstance(raw_models, list):
            for m in raw_models:
                if isinstance(m, dict):
                    mid = str(m.get("id") or m.get("name") or "").strip()
                else:
                    mid = str(m or "").strip()
                if mid and mid not in models:
                    models.append(mid)
        model = models[0] if models else ""

    # 跳过没有 base_url 且没有 api_key 的纯官方占位条目
    if not base_url or not api_key:
        return None

    return {
        "source": "cc-switch",
        "source_ref": f"cc-switch:{app_type}:{pid}",
        "name": f"CC Switch · {name} ({app_type})",
        "raw_name": name,
        "app_type": app_type,
        "protocol": protocol,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "models": models[:120],
        "models_count": len(models),
        "has_key": bool(api_key),
        "key_masked": mask_key(api_key),
        "is_current": bool(is_current),
        "headers": headers,
    }


def _parse_cc_switch_entries(include_secrets: bool = False) -> tuple[Path, list[dict[str, Any]]]:
    db_path = _cc_switch_db()
    if not db_path.is_file():
        return db_path, []
    entries: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT id, app_type, name, is_current, settings_config "
                "FROM providers ORDER BY is_current DESC, sort_index ASC, name ASC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        log.warn("ai", f"CC Switch 数据库读取失败: {e}")
        return db_path, []

    for pid, app_type, name, is_cur, raw_cfg in rows:
        item = _extract_cc_switch_provider(
            str(pid), str(app_type), str(name), bool(is_cur), str(raw_cfg or "")
        )
        if item is None:
            continue
        if not include_secrets:
            item.pop("api_key", None)
        entries.append(item)
    return db_path, entries


def scan_cc_switch() -> dict[str, Any]:
    """扫描本机 CC Switch 数据库，返回脱敏可导入清单。"""
    db_path, entries = _parse_cc_switch_entries(include_secrets=False)
    return {
        "source": "cc-switch",
        "label": "CC Switch",
        "found": db_path.is_file(),
        "path": str(db_path),
        "items": entries,
    }


def import_external_providers(source: str, source_refs: list[str] | None = None) -> dict[str, Any]:
    """从 ModelBar 或 CC Switch 一键导入勾选的 API 渠道到本地 ai_config.json。"""
    if source == "modelbar":
        _, entries = _parse_modelbar_entries(include_secrets=True)
    elif source == "cc-switch":
        _, entries = _parse_cc_switch_entries(include_secrets=True)
    else:
        raise ValueError(f"不支持的导入来源: {source}")

    wanted = set(source_refs) if source_refs is not None else None
    cfg = load_config()
    by_ref = {p.get("source_ref"): p for p in cfg["providers"] if p.get("source_ref")}

    added = 0
    updated = 0
    imported_ids: list[str] = []

    for item in entries:
        ref = item["source_ref"]
        if wanted is not None and ref not in wanted:
            continue
        if not item.get("api_key"):
            continue
        existing = by_ref.get(ref)
        record = {
            "id": existing["id"] if existing else f"api:{uuid.uuid4().hex[:10]}",
            "name": item["name"],
            "source": item["source"],
            "source_ref": ref,
            "protocol": item["protocol"],
            "base_url": item["base_url"],
            "api_key": item["api_key"],
            "model": item["model"],
            "models": item["models"],
            "headers": item.get("headers") or {},
        }
        if existing:
            existing.update(record)
            updated += 1
        else:
            cfg["providers"].append(record)
            by_ref[ref] = record
            added += 1
        imported_ids.append(record["id"])

    # 若当前还没有激活引擎，自动激活刚导入的第一个渠道
    if imported_ids and not cfg.get("active_id"):
        first = next((p for p in cfg["providers"] if p["id"] == imported_ids[0]), None)
        if first:
            cfg["active_id"] = first["id"]
            cfg["active_model"] = first.get("model") or ""

    save_config(cfg)
    return {
        "added": added,
        "updated": updated,
        "imported_ids": imported_ids,
        "state": load_public_state(),
    }


# ── 手动配置增删改与激活态管理 ───────────────────────────────────

def _public_provider(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": p.get("id") or "",
        "kind": "api",
        "name": p.get("name") or "自定义 API",
        "source": p.get("source") or "manual",
        "source_ref": p.get("source_ref") or "",
        "protocol": p.get("protocol") or "openai-chat",
        "base_url": p.get("base_url") or "",
        "has_key": bool(p.get("api_key")),
        "key_masked": mask_key(str(p.get("api_key") or "")),
        "model": p.get("model") or "",
        "models": list(p.get("models") or []),
    }


def upsert_provider(data: dict[str, Any]) -> dict[str, Any]:
    """新增或更新一条自定义 API 配置（编辑时若 api_key 留空则保留原密钥）。"""
    name = str(data.get("name") or "").strip()
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    protocol = str(data.get("protocol") or "openai-chat").strip()
    if protocol not in ("openai-chat", "openai-responses", "anthropic"):
        protocol = "openai-chat"
    model = str(data.get("model") or "").strip()
    api_key = str(data.get("api_key") or "").strip()
    raw_models = data.get("models")
    models: list[str] = []
    if isinstance(raw_models, list):
        models = [str(m).strip() for m in raw_models if str(m).strip()]
    elif isinstance(raw_models, str):
        models = [m.strip() for m in re.split(r"[\n,;]+", raw_models) if m.strip()]
    if model and model not in models:
        models.insert(0, model)

    if not name:
        raise ValueError("请填写渠道名称")
    if not base_url or not re.match(r"^https?://", base_url, re.I):
        raise ValueError("API 地址必须以 http:// 或 https:// 开头")

    cfg = load_config()
    pid = str(data.get("id") or "").strip()
    target = next((p for p in cfg["providers"] if p.get("id") == pid), None) if pid else None

    if target is None:
        if not api_key:
            raise ValueError("新增渠道必须填写 API Key")
        pid = f"api:{uuid.uuid4().hex[:10]}"
        target = {
            "id": pid,
            "source": "manual",
            "source_ref": "",
            "headers": {},
        }
        cfg["providers"].append(target)

    target["name"] = name
    target["base_url"] = base_url
    target["protocol"] = protocol
    target["model"] = model or (models[0] if models else "")
    target["models"] = models[:120]
    if api_key:
        target["api_key"] = api_key

    if data.get("activate") or not cfg.get("active_id"):
        cfg["active_id"] = target["id"]
        cfg["active_model"] = target["model"]

    save_config(cfg)
    return _public_provider(target)


def delete_provider(pid: str) -> bool:
    """删除指定 API 渠道。"""
    cfg = load_config()
    before = len(cfg["providers"])
    cfg["providers"] = [p for p in cfg["providers"] if p.get("id") != pid]
    if len(cfg["providers"]) == before:
        return False
    if cfg.get("active_id") == pid:
        cfg["active_id"] = ""
        cfg["active_model"] = ""
    save_config(cfg)
    return True


def set_active_engine(active_id: str, active_model: str = "") -> dict[str, Any]:
    """设置默认激活的 AI 引擎与模型。"""
    cfg = load_config()
    cfg["active_id"] = (active_id or "").strip()
    cfg["active_model"] = (active_model or "").strip()
    if cfg["active_id"].startswith("cli:") and cfg["active_model"]:
        cfg["cli_models"][cfg["active_id"]] = cfg["active_model"]
    elif cfg["active_id"].startswith("api:") and cfg["active_model"]:
        for p in cfg["providers"]:
            if p.get("id") == cfg["active_id"]:
                p["model"] = cfg["active_model"]
                if cfg["active_model"] not in (p.get("models") or []):
                    p.setdefault("models", []).insert(0, cfg["active_model"])
                break
    save_config(cfg)
    return load_public_state()


def load_public_state(force_cli: bool = False) -> dict[str, Any]:
    """汇总本机 CLI 与已保存的 API 引擎列表（全脱敏）及当前选中态。"""
    cfg = load_config()
    clis = detect_local_clis(force=force_cli)
    for c in clis:
        saved_m = str((cfg.get("cli_models") or {}).get(c["id"]) or "")
        if saved_m:
            c["model"] = saved_m
        elif c["models"]:
            c["model"] = c["models"][0]
        else:
            c["model"] = ""

    providers = [_public_provider(p) for p in cfg["providers"]]

    # 自动选一个可用引擎兜底（优先保留用户选择，其次可用 CLI，其次已导入 API）
    active_id = cfg.get("active_id") or ""
    active_model = cfg.get("active_model") or ""
    valid_ids = {c["id"] for c in clis if c["available"]} | {p["id"] for p in providers}
    if active_id not in valid_ids:
        avail_cli = next((c for c in clis if c["available"]), None)
        if avail_cli:
            active_id = avail_cli["id"]
            active_model = avail_cli.get("model") or ""
        elif providers:
            active_id = providers[0]["id"]
            active_model = providers[0].get("model") or ""
        else:
            active_id = ""
            active_model = ""

    return {
        "active_id": active_id,
        "active_model": active_model,
        "clis": clis,
        "providers": providers,
        "sources": {
            "modelbar": (_modelbar_dir() / "state.json").is_file(),
            "cc_switch": _cc_switch_db().is_file(),
        },
    }


def resolve_engine(engine_id: str = "", model: str = "") -> dict[str, Any]:
    """供后端执行层解析最终要调用的引擎完整配置（含真实路径或真实 api_key）。"""
    cfg = load_config()
    clis = detect_local_clis()
    eid = (engine_id or cfg.get("active_id") or "").strip()
    chosen_model = (model or "").strip()

    if not eid:
        avail_cli = next((c for c in clis if c["available"]), None)
        if avail_cli:
            eid = avail_cli["id"]
        elif cfg["providers"]:
            eid = cfg["providers"][0]["id"]

    if not eid:
        raise ValueError("尚未配置可用的 AI 引擎，请先点击右上角「引擎配置」选择本机 Agent 或导入 API")

    if eid.startswith("cli:"):
        c = next((x for x in clis if x["id"] == eid), None)
        if c is None or not c["available"]:
            raise ValueError(f"本机未检测到可用 CLI 引擎: {eid}")
        resolved_model = chosen_model or str((cfg.get("cli_models") or {}).get(eid) or "")
        if not resolved_model and c["models"]:
            resolved_model = c["models"][0]
        return {
            "kind": "cli",
            "id": c["id"],
            "cli_type": c["cli_type"],
            "name": c["name"],
            "path": c["path"],
            "model": resolved_model,
        }

    p = next((x for x in cfg["providers"] if x.get("id") == eid), None)
    if p is None:
        raise ValueError(f"未找到指定的 API 引擎: {eid}")
    resolved_model = chosen_model or str(p.get("model") or "")
    if not resolved_model and p.get("models"):
        resolved_model = str(p["models"][0])
    return {
        "kind": "api",
        "id": p["id"],
        "name": p.get("name") or "API",
        "protocol": p.get("protocol") or "openai-chat",
        "base_url": str(p.get("base_url") or "").rstrip("/"),
        "api_key": str(p.get("api_key") or ""),
        "model": resolved_model,
        "headers": dict(p.get("headers") or {}),
    }
