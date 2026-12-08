"""AI 群聊日报 Web API 蓝图：群列表、实时条数预览、4 阶段异步生成、归档管理与定时自动化。"""
from __future__ import annotations

import threading

from flask import Blueprint, Response, jsonify, request

from siwx import ai_providers, daily_render, daily_report, logger as log

bp = Blueprint("daily_api", __name__, url_prefix="/api/daily")


def _engine_summary(force_cli: bool = False) -> dict:
    """获取当前可用 AI 引擎摘要（与 AI 助手共享本机 CLI 探测与已导入 API 渠道），不暴露敏感密钥。"""
    pub = ai_providers.load_public_state(force_cli=force_cli)
    active_id = pub.get("active_id") or ""
    active_model = pub.get("active_model") or ""
    ready = False
    label = "尚未配置 AI 模型"
    try:
        eng = ai_providers.resolve_engine(engine_id=active_id, model=active_model)
        ready = True
        m = eng.get("model") or ""
        label = f"{eng['name']}" + (f" · {m}" if m else "")
    except Exception:
        ready = False
    clis = pub.get("clis") or []
    return {
        "ready": ready,
        "label": label,
        "active_id": active_id,
        "active_model": active_model,
        "clis": clis,
        "providers": pub.get("providers") or [],
    }


@bp.get("/meta")
def daily_meta():
    """返回模板目录、消息类型与模块元数据、当前 AI 模型状态与定时调度概况。"""
    force_cli = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify({
        "templates": daily_report.TEMPLATES,
        "msg_types": [
            {"key": k, **daily_report.MSG_TYPE_META[k]}
            for k in daily_report.MSG_TYPE_ORDER
        ],
        "sections": [
            {"key": k, **daily_report.SECTION_META[k]}
            for k in daily_report.SECTION_ORDER
        ],
        "engine": _engine_summary(force_cli=force_cli),
        "schedule": daily_report.load_schedule(),
        "image_export_ready": bool(daily_render.find_headless_browser()),
    })


@bp.get("/groups")
def daily_groups():
    """列出指定账号下的全部微信群聊（附历史日报数与最新活跃时间）。"""
    account = (request.args.get("account") or "").strip()
    try:
        groups = daily_report.list_groups(account)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"account": account, "groups": groups, "total": len(groups)})


@bp.post("/preview")
def daily_preview():
    """按所选群聊与时间范围实时统计 7 大消息类型条数与概览指标。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    chat = str(data.get("chat") or "").strip()
    range_mode = str(data.get("range_mode") or "today").strip()
    start_date = str(data.get("start_date") or "").strip()
    end_date = str(data.get("end_date") or "").strip()
    try:
        info = daily_report.inspect_group_messages(
            account=account,
            chat=chat,
            range_mode=range_mode,
            start_date=start_date,
            end_date=end_date,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(info)


@bp.post("/generate")
def daily_generate():
    """启动 4 阶段异步日报生成任务，返回 task_id 供前端轮询真实阶段状态。"""
    data = request.get_json(silent=True) or {}
    try:
        task = daily_report.start_daily_task(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        log.warn("daily", f"启动日报任务异常: {e}")
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True, "task": task})


@bp.get("/task")
def daily_task():
    """查询指定 task_id 或某群最新一次任务的 4 阶段进度。"""
    task_id = (request.args.get("task_id") or "").strip()
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    if task_id:
        t = daily_report.get_task(task_id)
    else:
        t = daily_report.get_latest_task(account=account, chat=chat)
    return jsonify({"task": t})


@bp.get("/reports")
def daily_reports():
    """列出某群或整个账号的已归档日报历史列表。"""
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    try:
        limit = int(request.args.get("limit") or 50)
    except ValueError:
        limit = 50
    try:
        items = daily_report.list_reports(account, chat=chat, limit=limit)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"account": account, "chat": chat, "reports": items})


@bp.get("/report/<report_id>")
def daily_report_detail(report_id: str):
    """获取单份完整日报（附带渲染好的 Markdown 文本）。"""
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    try:
        rep = daily_report.get_report(account, report_id, chat=chat)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not rep:
        return jsonify({"error": "未找到该份日报记录"}), 404
    return jsonify({
        "report": rep,
        "markdown": daily_report.render_markdown(rep),
    })


@bp.patch("/report/<report_id>/template")
def daily_report_template(report_id: str):
    """保存某份日报的默认展示版式。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    template_id = str(data.get("template_id") or "").strip()
    try:
        rep = daily_report.update_report_template(account, report_id, template_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not rep:
        return jsonify({"error": "未找到该份日报记录"}), 404
    return jsonify({"ok": True, "template_id": rep["template_id"]})


@bp.delete("/report/<report_id>")
def daily_report_delete(report_id: str):
    """删除一份历史日报归档。"""
    account = (request.args.get("account") or "").strip()
    try:
        ok = daily_report.delete_report(account, report_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"deleted": ok})


@bp.get("/schedule")
def daily_schedule_get():
    """读取定时自动日报配置与最近执行状态。"""
    return jsonify(daily_report.load_schedule())


@bp.post("/schedule")
def daily_schedule_save():
    """保存定时自动日报配置（仅本地自动生成归档，绝不自动向微信发送消息）。"""
    data = request.get_json(silent=True) or {}
    cfg = daily_report.save_schedule(data)
    return jsonify(cfg)


@bp.post("/schedule/run")
def daily_schedule_run():
    """后台手动立即试跑一次定时日报批次。"""
    cfg = daily_report.load_schedule()
    if cfg.get("running"):
        return jsonify({"ok": False, "error": "定时日报批次正在执行中，请稍候"}), 409
    if not cfg.get("targets"):
        return jsonify({"ok": False, "error": "请先勾选至少一个关注群聊并保存配置"}), 400

    def _bg():
        daily_report.run_scheduled_batch(manual_trigger=True)

    threading.Thread(target=_bg, name="siwx-daily-manual-batch", daemon=True).start()
    return jsonify({"ok": True, "message": f"已启动后台批次，将为 {len(cfg['targets'])} 个群聊生成并归档日报"})


@bp.post("/render-png")
def daily_render_png():
    """在后端以 Retina 2x 渲染静态日报 HTML 为高清 PNG 并直接返回图片流（绕开 WKWebView 安全限制）。"""
    data = request.get_json(silent=True) or {}
    html_doc = str(data.get("html") or "")
    width = int(data.get("width") or 720)
    height = int(data.get("height") or 1200)
    scale = float(data.get("scale") or 2.0)
    try:
        png_bytes, pw, ph = daily_render.render_html_to_png(html_doc, width=width, height=height, scale=scale)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    resp = Response(png_bytes, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Image-Width"] = str(pw)
    resp.headers["X-Image-Height"] = str(ph)
    return resp


@bp.post("/copy-image")
def daily_copy_image():
    """在后端以 Retina 2x 渲染高清 PNG 并直接写入操作系统剪贴板，切回微信即可直接粘贴发群。"""
    data = request.get_json(silent=True) or {}
    html_doc = str(data.get("html") or "")
    width = int(data.get("width") or 720)
    height = int(data.get("height") or 1200)
    scale = float(data.get("scale") or 2.0)
    try:
        png_bytes, pw, ph = daily_render.render_html_to_png(html_doc, width=width, height=height, scale=scale)
        daily_render.copy_png_to_clipboard(png_bytes)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({
        "ok": True,
        "bytes": len(png_bytes),
        "width": pw,
        "height": ph,
        "message": "高清长图已复制到剪贴板，切回微信直接 ⌘V 粘贴即可",
    })
