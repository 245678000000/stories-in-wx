"""自动更新 API —— 缓存状态、自动检查偏好配置、即时联网检查与安全触发更新。"""
from flask import Blueprint, jsonify, request

from siwx.auto_update import (
    GITHUB_REPO, check_now, current_version, get_cached_status,
    has_update, is_frozen, release_url_for, run_update, save_update_config,
    system_platform,
)

bp = Blueprint("update_api", __name__, url_prefix="/api/update")


def _no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@bp.get("/status")
def status():
    """零网络延迟读取自动检查更新配置与最近一次检查结果（供全局壳层轻提示用）。"""
    return _no_cache(jsonify(get_cached_status()))


@bp.post("/config")
def update_config():
    """保存自动检查更新偏好（开关 / 检查周期 / 忽略版本）。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求体必须为 JSON 对象"}), 400
    return _no_cache(jsonify(save_update_config(data)))


@bp.get("/check")
def check():
    """立即联网检查新版本并更新本地缓存；响应禁止缓存。"""
    source = "auto" if request.args.get("auto") in ("1", "true") else "manual"
    payload = check_now(source=source, checker=has_update)
    return _no_cache(jsonify(payload))


@bp.post("/do")
def do_update():
    """执行更新。

    安全（审计 S5，P0）：本接口不接受客户端提交的版本 manifest——一律由
    服务端从 VERSION_URLS 白名单域名自行拉取，客户端提交的内容仅做忽略处理。
    """
    if request.get_json(silent=True):
        from siwx import logger as _log
        _log.warn("update", "[update] 忽略客户端提交的更新 manifest（安全策略，"
                            "更新源仅从服务端白名单域名拉取）")
    has, remote, cur = has_update()  # 服务端自行拉取
    if not remote:
        return jsonify({"ok": False, "message": "无法获取远程版本信息（服务端拉取失败）"})
    if not has:
        return jsonify({"ok": False, "message": f"当前已是最新版本 v{cur}，无需更新"})
    result = run_update(remote)
    return jsonify(result)


@bp.get("/current")
def current():
    """当前版本信息。"""
    ver = current_version()
    return jsonify({
        "version": ver,
        "frozen": is_frozen(),
        "platform": system_platform(),
        "repo": GITHUB_REPO,
        "release_url": release_url_for(ver),
    })
