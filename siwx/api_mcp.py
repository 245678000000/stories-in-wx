"""MCP 与 Agent Reader Skill 接入 API —— Skill 一键安装 + 工具开关 + 客户端配置 + 调用日志。"""
import json
import sys

from flask import Blueprint, Response, jsonify, request

from siwx import agent_skill, paths
from siwx.mcp_server import (TOOLS, _all_tools, _mcp_log_path,
                            config_path, load_config, save_config)

bp = Blueprint("mcp_api", __name__, url_prefix="/api/mcp")


def _builtin_names() -> set:
    return {t["name"] for t in TOOLS}


def _command() -> dict:
    """MCP 客户端拉起本服务器的命令。"""
    if getattr(sys, "frozen", False):
        return {"command": sys.executable, "args": ["mcp"]}
    return {"command": sys.executable,
            "args": [str(paths.app_root() / "run.py"), "mcp"]}


def _req_base_url() -> str:
    """推导当前本地只读服务地址（仅允许 127.0.0.1 / localhost）。"""
    return agent_skill.normalize_base_url(request.host_url)


@bp.get("/info")
def info():
    cmd = _command()
    client_cfg = {"mcpServers": {"stories-in-wx": cmd}}
    cfg = load_config()
    builtin = _builtin_names()
    tools = [{"name": t["name"], "description": t["description"],
              "owner": "" if t["name"] in builtin else "plugin",
              "enabled": bool((cfg.get("tools") or {}).get(t["name"], True))}
             for t in _all_tools()]
    return jsonify({
        "command": cmd,
        "client_config": json.dumps(client_cfg, ensure_ascii=False, indent=2),
        "config_path": str(config_path()),
        "tools": tools,
    })


@bp.post("/config")
def save():
    data = request.get_json(silent=True) or {}
    tools = data.get("tools") or {}
    cfg = load_config()
    cfg.setdefault("tools", {})
    for k, v in tools.items():
        cfg["tools"][k] = bool(v)
    save_config(cfg)
    return jsonify({"saved": True})


@bp.get("/logs")
def logs():
    """返回 MCP 调用日志（最近 N 行）。"""
    try:
        limit = max(1, min(int(request.args.get("limit", "200") or 200), 2000))
    except (TypeError, ValueError):
        return jsonify({"error": "limit 参数无效（必须是整数）"}), 400
    p = _mcp_log_path()
    if not p.is_file():
        return jsonify({"logs": [], "path": str(p)})
    try:
        # 读最后 limit 行（从文件末尾向前扫描换行）
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            block = min(size, 64 * 1024)
            f.seek(-block, 2)
            tail = f.read(block).decode("utf-8", errors="replace")
        lines = [ln for ln in tail.splitlines() if ln.strip()]
        lines = lines[-limit:]
        return jsonify({"logs": lines, "path": str(p), "total": len(lines)})
    except Exception as e:
        return jsonify({"logs": [f"读取日志失败: {e}"], "path": str(p)})


# ── Reader Skill 接入（给 Claude Code / Codex / OpenClaw / Antigravity） ──

@bp.get("/skill/info")
def skill_info():
    """返回 Reader Skill 概览、目标 Agent 本机检测状态、安装指令与测试提问。"""
    return jsonify(agent_skill.get_skill_overview(_req_base_url()))


@bp.get("/skill/raw")
def skill_raw():
    """直接返回纯文本 SKILL.md，供外部 Agent 通过 curl 拉取保存。"""
    md = agent_skill.render_skill_markdown(_req_base_url())
    return Response(md, mimetype="text/markdown; charset=utf-8")


@bp.post("/skill/install")
def skill_install():
    """一键将 Reader SKILL.md 写入指定本机 Agent 的用户技能目录。"""
    data = request.get_json(silent=True) or {}
    target = str(data.get("target") or "").strip().lower()
    if not target:
        return jsonify({"error": "缺少 target 参数"}), 400
    try:
        res = agent_skill.install_skill(target, _req_base_url())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写入 Skill 文件失败：{e}"}), 500
    return jsonify({**res, "overview": agent_skill.get_skill_overview(_req_base_url())})


@bp.post("/skill/uninstall")
def skill_uninstall():
    """从指定本机 Agent 目录卸载已安装的 Reader Skill。"""
    data = request.get_json(silent=True) or {}
    target = str(data.get("target") or "").strip().lower()
    if not target:
        return jsonify({"error": "缺少 target 参数"}), 400
    try:
        res = agent_skill.uninstall_skill(target)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"卸载 Skill 失败：{e}"}), 500
    return jsonify({**res, "overview": agent_skill.get_skill_overview(_req_base_url())})
