"""本地离线语音转文字 API 蓝图（/api/voice/*）。"""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from siwx import voice_stt

bp = Blueprint("voice_api", __name__, url_prefix="/api/voice")


@bp.get("/status")
def voice_status():
    """查询本机离线语音识别引擎状态与当前账号已缓存转写数。"""
    account = (request.args.get("account") or "").strip()
    eng = voice_stt.detect_engine()
    return jsonify({
        **eng,
        "cached_count": voice_stt.count_transcripts(account) if account else 0,
        "batch": voice_stt.get_batch_status(),
    })


@bp.post("/transcribe")
def voice_transcribe():
    """对单条语音消息执行本地离线转写（带持久化缓存）。"""
    data = request.get_json(silent=True) or {}
    account = (data.get("account") or "").strip()
    chat = (data.get("chat") or "").strip()
    if not account or not chat:
        return jsonify({"ok": False, "error": "缺少 account 或 chat 参数"}), 400
    try:
        local_id = int(data.get("local_id") or 0)
        ts = int(data.get("ts") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "local_id 或 ts 参数无效"}), 400
    res = voice_stt.transcribe_message(
        account=account,
        chat=chat,
        local_id=local_id,
        ts=ts,
        svr_id=str(data.get("svr_id") or ""),
        sender=str(data.get("sender") or ""),
        force=bool(data.get("force")),
    )
    return jsonify(res), (200 if res.get("ok") else 400)


@bp.post("/batch")
def voice_batch_start():
    """启动指定会话的后台批量离线语音转写。"""
    data = request.get_json(silent=True) or {}
    account = (data.get("account") or "").strip()
    chat = (data.get("chat") or "").strip()
    limit = int(data.get("limit") or 40)
    if not account or not chat:
        return jsonify({"started": False, "error": "缺少 account 或 chat 参数"}), 400
    res = voice_stt.start_batch_transcribe(account, chat, limit=limit)
    return jsonify(res), (200 if res.get("started") else 409)


@bp.get("/batch/status")
def voice_batch_status():
    return jsonify(voice_stt.get_batch_status())
