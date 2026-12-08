"""实时提醒中心 API 蓝图：配置读写、事件记录、测试通知与一键切到微信。"""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from siwx import live_alerts, live_sync, validate

bp = Blueprint("alerts_api", __name__, url_prefix="/api/alerts")


def _status_payload(cfg: dict | None = None) -> dict:
    st = live_sync.get_status()
    return {
        "config": cfg if cfg is not None else live_alerts.load_config(),
        "live_sync_enabled": bool(st.get("enabled")),
        "live_sync_fast_mode": bool(st.get("fast_mode")),
        "alert_rev": int(st.get("alert_rev") or 0),
    }


@bp.route("/config", methods=["GET"])
def api_alerts_config_get():
    return jsonify(_status_payload())


@bp.route("/config", methods=["POST"])
def api_alerts_config_set():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求体必须为 JSON 对象"}), 400
    try:
        cfg = live_alerts.save_config(data)
    except Exception as e:
        return jsonify({"error": f"保存提醒规则失败：{e}"}), 500
    return jsonify(_status_payload(cfg))


@bp.route("/events", methods=["GET"])
def api_alerts_events_list():
    account = (request.args.get("account") or "").strip()
    if not validate.valid_account(account):
        return jsonify({"error": "缺少或无效的 account 参数"}), 400
    try:
        limit = int(request.args.get("limit") or 80)
    except ValueError:
        limit = 80
    try:
        data = live_alerts.list_events(account, limit=limit)
    except Exception as e:
        return jsonify({"error": f"读取提醒记录失败：{e}"}), 500
    return jsonify(data)


@bp.route("/events", methods=["DELETE"])
def api_alerts_events_clear():
    account = (request.args.get("account") or "").strip()
    if not validate.valid_account(account):
        return jsonify({"error": "缺少或无效的 account 参数"}), 400
    try:
        deleted = live_alerts.clear_events(account)
    except Exception as e:
        return jsonify({"error": f"清空提醒记录失败：{e}"}), 500
    return jsonify({"ok": True, "deleted": deleted})


@bp.route("/test", methods=["POST"])
def api_alerts_test():
    try:
        res = live_alerts.send_test_alert()
    except Exception as e:
        return jsonify({"error": f"触发测试提醒失败：{e}"}), 500
    return jsonify(res)


@bp.route("/activate-wechat", methods=["POST"])
def api_alerts_activate_wechat():
    try:
        res = live_alerts.activate_wechat_window()
    except Exception as e:
        return jsonify({"error": f"切到微信窗口失败：{e}"}), 500
    return jsonify(res)
