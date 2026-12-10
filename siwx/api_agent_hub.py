"""微信机器人工作台（Agent Hub）HTTP API 蓝图（/api/agent-hub/*）。"""
from __future__ import annotations

from flask import Blueprint, jsonify, request, send_file

from siwx import agent_hub

bp = Blueprint("agent_hub_api", __name__, url_prefix="/api/agent-hub")


@bp.get("/status")
def hub_status():
    """查询 Agent Hub 运行状态、微信连接状态、AI 引擎与数据库就绪情况。"""
    account = (request.args.get("account") or "").strip()
    return jsonify(agent_hub.get_status(account=account))


@bp.post("/qr")
def hub_qr_create():
    """生成微信官方 iLink Bot 扫码登录二维码（纯本地离线渲染 SVG）。"""
    body = request.get_json(silent=True) or {}
    account = str(body.get("account") or "").strip()
    try:
        res = agent_hub.request_login_qrcode(account=account)
        return jsonify(res)
    except Exception as e:
        agent_hub.add_log("iLink", f"申请登录二维码失败：{e}", level="ERROR")
        return jsonify({"ok": False, "error": str(e)}), 502


@bp.get("/qr/poll")
def hub_qr_poll():
    """轮询扫码登录状态（wait / scaned / confirmed / expired）。"""
    qrcode = (request.args.get("qrcode") or "").strip()
    account = (request.args.get("account") or "").strip()
    try:
        res = agent_hub.poll_login_qrcode(qrcode=qrcode, account=account)
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "status": "error", "error": str(e)}), 502


@bp.post("/qr/cancel")
def hub_qr_cancel():
    """取消等待中的扫码会话。"""
    return jsonify(agent_hub.cancel_qr_login())


@bp.post("/disconnect")
def hub_disconnect():
    """断开微信机器人连接并清除本地凭证。"""
    return jsonify(agent_hub.disconnect())


@bp.post("/account")
def hub_set_account():
    """切换微信机器人默认查询的本地微信账号。"""
    body = request.get_json(silent=True) or {}
    account = str(body.get("account") or "").strip()
    try:
        return jsonify(agent_hub.set_bound_account(account))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.post("/test-ask")
def hub_test_ask():
    """在控制台直接测试自然语言提问（与手机微信共用同一本地数据调度链）。"""
    body = request.get_json(silent=True) or {}
    q = str(body.get("question") or "").strip()
    account = str(body.get("account") or "").strip()
    if not q:
        return jsonify({"ok": False, "error": "请输入要测试的问题"}), 400
    res = agent_hub.ask_local_agent(q, account=account, source="console", user_id="local_test")
    # 不在 JSON 中回传原始二进制 bytes
    safe_res = {k: v for k, v in res.items() if k != "image_bytes"}
    return jsonify(safe_res)


@bp.get("/conversations")
def hub_conversations():
    """获取最近的对话回看记录。"""
    try:
        limit = int(request.args.get("limit") or 40)
    except ValueError:
        limit = 40
    items = agent_hub.list_conversations(limit=limit)
    return jsonify({"ok": True, "items": items})


@bp.delete("/conversations")
def hub_conversations_clear():
    """清空对话历史记录。"""
    agent_hub.clear_conversations()
    return jsonify({"ok": True})


@bp.get("/logs")
def hub_logs():
    """获取 Agent Hub 结构化运行日志（支持按来源筛选）。"""
    source = (request.args.get("source") or "all").strip()
    try:
        limit = int(request.args.get("limit") or 120)
    except ValueError:
        limit = 120
    items = agent_hub.list_logs(source=source, limit=limit)
    return jsonify({"ok": True, "items": items})


@bp.delete("/logs")
def hub_logs_clear():
    """清空 Agent Hub 运行日志。"""
    agent_hub.clear_logs()
    return jsonify({"ok": True})


@bp.get("/image/<path:filename>")
def hub_image(filename: str):
    """安全返回 Agent Hub 生成的群聊总结高清 PNG 图片。"""
    p = agent_hub.get_generated_image_path(filename)
    if p is None:
        return jsonify({"ok": False, "error": "图片不存在"}), 404
    return send_file(p, mimetype="image/png")
