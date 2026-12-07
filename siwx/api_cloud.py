"""云端同步中心 Web API 蓝图（Google Drive / WebDAV / S3 / 本机云盘二合一）。"""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from siwx import cloud_sync

bp = Blueprint("cloud_api", __name__, url_prefix="/api/cloud")


@bp.get("/state")
def get_state():
    """返回云端同步中心全量状态（不含任何明文凭证）。"""
    return jsonify(cloud_sync.get_public_state())


@bp.post("/options")
def save_options():
    data = request.get_json(silent=True) or {}
    opts = cloud_sync.update_options(data)
    return jsonify({"options": opts, "state": cloud_sync.get_public_state()})


@bp.post("/oauth/start")
def oauth_start():
    data = request.get_json(silent=True) or {}
    provider = str(data.get("provider") or "drive").strip().lower()
    name = str(data.get("name") or "").strip()
    remote_dir = str(data.get("remote_dir") or cloud_sync.DEFAULT_REMOTE_DIR).strip()
    try:
        res = cloud_sync.start_oauth_login(provider=provider, name=name, remote_dir=remote_dir)
    except (ValueError, RuntimeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(res)


@bp.post("/oauth/cancel")
def oauth_cancel():
    cloud_sync.cancel_oauth_login()
    return jsonify({"ok": True})


@bp.post("/targets/webdav")
def add_webdav():
    data = request.get_json(silent=True) or {}
    try:
        tgt = cloud_sync.add_webdav_target(data)
    except (ValueError, RuntimeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"target": tgt, "state": cloud_sync.get_public_state()})


@bp.post("/targets/s3")
def add_s3():
    data = request.get_json(silent=True) or {}
    try:
        tgt = cloud_sync.add_s3_target(data)
    except (ValueError, RuntimeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"target": tgt, "state": cloud_sync.get_public_state()})


@bp.post("/targets/local")
def add_local():
    data = request.get_json(silent=True) or {}
    try:
        tgt = cloud_sync.add_local_target(data)
    except (ValueError, RuntimeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"target": tgt, "state": cloud_sync.get_public_state()})


@bp.post("/targets/<tid>/toggle")
def toggle_target(tid: str):
    data = request.get_json(silent=True) or {}
    try:
        tgt = cloud_sync.toggle_target(tid, bool(data.get("enabled", True)))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"target": tgt, "state": cloud_sync.get_public_state()})


@bp.post("/targets/<tid>/test")
def test_target(tid: str):
    return jsonify(cloud_sync.test_target(tid))


@bp.delete("/targets/<tid>")
def delete_target(tid: str):
    ok = cloud_sync.delete_target(tid)
    return jsonify({"deleted": ok, "state": cloud_sync.get_public_state()})


@bp.post("/sync/start")
def sync_start():
    data = request.get_json(silent=True) or {}
    target_ids = data.get("target_ids")
    if target_ids is not None and not isinstance(target_ids, list):
        return jsonify({"error": "target_ids 必须为数组"}), 400
    # 加密密码仅从请求体进内存，绝不落盘、绝不入日志
    db_password = str(data.get("db_password") or "")
    try:
        st = cloud_sync.start_sync(target_ids=target_ids, db_password=db_password)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(st)


@bp.get("/sync/status")
def sync_status():
    return jsonify(cloud_sync.get_sync_status())


@bp.post("/sync/cancel")
def sync_cancel():
    return jsonify({"cancelled": cloud_sync.cancel_sync()})
