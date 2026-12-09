"""通讯录与「曾经的好友」找回 API 蓝图（/api/contacts/*）。"""
from __future__ import annotations

from flask import Blueprint, Response, jsonify, request

from siwx import contacts, validate

bp = Blueprint("contacts_api", __name__, url_prefix="/api/contacts")


@bp.get("/list")
def contacts_list():
    """查询指定分类的通讯录联系人与 6 大分类实时计数。"""
    account = (request.args.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    tab = (request.args.get("tab") or "friends").strip().lower()
    q = (request.args.get("q") or "").strip()
    force = request.args.get("refresh") == "1"
    try:
        limit = int(request.args.get("limit") or 500)
    except ValueError:
        limit = 500
    res = contacts.list_contacts(account, tab=tab, q=q, limit=limit, force=force)
    return jsonify(res), (200 if res.get("ok") else 404)


@bp.get("/changes")
def contacts_changes():
    """读取后台联系人变动留痕时间轴（新增/移除/改备注/群变动）。"""
    account = (request.args.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    try:
        limit = max(1, min(int(request.args.get("limit") or 150), 500))
    except ValueError:
        limit = 150
    try:
        from siwx import watch_history
        res = watch_history.list_contact_events(account, limit=limit)
        events = res.get("items") if isinstance(res, dict) else (res or [])
    except Exception as e:
        return jsonify({"ok": False, "error": f"读取变动记录失败：{e}", "events": []}), 500
    return jsonify({"ok": True, "total": len(events), "events": events})


@bp.get("/export")
def contacts_export():
    """导出指定分类联系人名单（支持 xlsx / csv / json）。"""
    account = (request.args.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    tab = (request.args.get("tab") or "former").strip().lower()
    q = (request.args.get("q") or "").strip()
    fmt = (request.args.get("format") or "xlsx").strip().lower()
    body, mime, fname = contacts.export_contacts_bytes(account, tab=tab, q=q, fmt=fmt)
    return Response(
        body,
        mimetype=mime,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
