"""微信收藏本地浏览与导出 API 蓝图（/api/fav/*）。"""
from __future__ import annotations

from flask import Blueprint, Response, jsonify, request

from siwx import favorites

bp = Blueprint("fav_api", __name__, url_prefix="/api/fav")


@bp.get("/list")
def fav_list():
    """读取并筛选当前账号的本地微信收藏。"""
    account = (request.args.get("account") or "").strip()
    if not account:
        return jsonify({"ok": False, "error": "缺少 account 参数"}), 400
    q = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    tag = (request.args.get("tag") or "").strip()
    star_only = request.args.get("star", "") in ("1", "true")
    try:
        limit = int(request.args.get("limit") or 300)
    except ValueError:
        limit = 300
    res = favorites.list_favorites(
        account=account, q=q, kind=kind, tag=tag, star_only=star_only, limit=limit
    )
    return jsonify(res), (200 if res.get("ok") else 404)


@bp.get("/export")
def fav_export():
    """将筛选后的本地微信收藏导出为 Markdown / JSON / HTML。"""
    account = (request.args.get("account") or "").strip()
    if not account:
        return jsonify({"ok": False, "error": "缺少 account 参数"}), 400
    fmt = (request.args.get("format") or "markdown").strip().lower()
    q = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    tag = (request.args.get("tag") or "").strip()
    star_only = request.args.get("star", "") in ("1", "true")
    body, mime, fname = favorites.export_favorites_bytes(
        account=account, fmt=fmt, q=q, kind=kind, tag=tag, star_only=star_only
    )
    return Response(
        body,
        mimetype=mime,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@bp.get("/image")
def fav_image():
    """定位并解密单张微信收藏图片（支持原图自动降级缩略图与聊天媒体库）。"""
    account = (request.args.get("account") or "").strip()
    if not account:
        return jsonify({"ok": False, "error": "缺少 account 参数"}), 400
    md5 = (request.args.get("md5") or "").strip()
    thumb_md5 = (request.args.get("thumb_md5") or "").strip()
    dataid = (request.args.get("dataid") or "").strip()
    try:
        size = int(request.args.get("size") or 0)
    except ValueError:
        size = 0
    try:
        thumb_size = int(request.args.get("thumb_size") or 0)
    except ValueError:
        thumb_size = 0

    if not md5 and not thumb_md5:
        return jsonify({"ok": False, "error": "缺少 md5 参数"}), 400

    img_bytes, mime = favorites.get_favorite_image(
        account,
        md5,
        size=size,
        thumb_md5=thumb_md5,
        thumb_size=thumb_size,
        dataid=dataid,
    )
    if not img_bytes or not mime:
        return jsonify({"ok": False, "error": "未找到本地收藏图片缓存"}), 404
    return Response(
        img_bytes,
        mimetype=mime,
        headers={"Cache-Control": "private, max-age=86400"},
    )
