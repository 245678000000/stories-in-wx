"""内置 AI 助手 Web API 蓝图（引擎配置 + 外部导入 + 人物档案 + 流式对话）。"""
from __future__ import annotations

import json
from typing import Any

from flask import Blueprint, Response, jsonify, request, stream_with_context

from siwx import ai_context, ai_profiles, ai_providers, ai_runner, ai_self_profile
from siwx import logger as log

bp = Blueprint("ai_api", __name__, url_prefix="/api/ai")


def _sse(event: str, data: dict[str, Any]) -> str:
    """格式化单帧 SSE 事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ── 引擎与一键导入 ────────────────────────────────────────────────

@bp.get("/state")
def get_state():
    """获取本机 CLI 探测结果、已导入/手动配置的 API 列表（全脱敏）与激活引擎。"""
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify(ai_providers.load_public_state(force_cli=force))


@bp.post("/active")
def set_active():
    data = request.get_json(silent=True) or {}
    active_id = str(data.get("active_id") or "")
    active_model = str(data.get("active_model") or "")
    return jsonify(ai_providers.set_active_engine(active_id, active_model))


@bp.post("/providers")
def save_provider():
    data = request.get_json(silent=True) or {}
    try:
        item = ai_providers.upsert_provider(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"provider": item, "state": ai_providers.load_public_state()})


@bp.delete("/providers/<path:pid>")
def remove_provider(pid: str):
    ok = ai_providers.delete_provider(pid)
    return jsonify({"deleted": ok, "state": ai_providers.load_public_state()})


@bp.get("/import/scan")
def scan_import():
    """扫描本机 ModelBar 或 CC Switch 可导入的 API 渠道（密钥脱敏）。"""
    source = (request.args.get("source") or "modelbar").strip().lower()
    if source == "modelbar":
        return jsonify(ai_providers.scan_modelbar())
    if source == "cc-switch":
        return jsonify(ai_providers.scan_cc_switch())
    return jsonify({"error": f"不支持的导入来源: {source}"}), 400


@bp.post("/import/apply")
def apply_import():
    data = request.get_json(silent=True) or {}
    source = str(data.get("source") or "").strip().lower()
    refs = data.get("source_refs")
    if refs is not None and not isinstance(refs, list):
        return jsonify({"error": "source_refs 必须为字符串数组"}), 400
    try:
        res = ai_providers.import_external_providers(source, refs)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(res)


@bp.post("/test")
def test_connection():
    data = request.get_json(silent=True) or {}
    engine_id = str(data.get("engine_id") or "")
    model = str(data.get("model") or "")
    try:
        engine = ai_providers.resolve_engine(engine_id=engine_id, model=model)
    except ValueError as e:
        return jsonify({"ok": False, "detail": str(e)}), 400
    return jsonify(ai_runner.test_engine(engine))


# ── 上下文概览与人物档案 ─────────────────────────────────────────

@bp.get("/context/preview")
def context_preview():
    """返回选定联系人的消息量、活跃天数、朋友圈条数与是否已建档。"""
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    range_key = (request.args.get("range") or "all").strip()
    include_sns = request.args.get("include_sns", "1") not in ("0", "false", "no")
    try:
        ctx = ai_context.build_contact_context(
            account=account,
            chat=chat,
            range_key=range_key,
            include_sns=include_sns,
            max_chars=2000,
        )
        profile = ai_profiles.get_profile(account, chat)
        safe_for_skill = ai_profiles.filter_profile_for_ai(profile)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({
        "meta": ctx["meta"],
        "stats": ctx["stats"],
        "few_shot_count": len(ctx["few_shot_pairs"]),
        "has_profile": profile is not None,
        "profile": profile,
        "skill_markdown": ai_profiles.render_skill_markdown(safe_for_skill) if safe_for_skill else "",
    })


@bp.get("/profiles")
def list_profiles():
    account = (request.args.get("account") or "").strip()
    try:
        items = ai_profiles.list_profiles(account)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"profiles": items})


@bp.get("/profile")
def get_profile():
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    try:
        profile = ai_profiles.get_profile(account, chat)
        safe_for_skill = ai_profiles.filter_profile_for_ai(profile)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({
        "profile": profile,
        "skill_markdown": ai_profiles.render_skill_markdown(safe_for_skill) if safe_for_skill else "",
    })


@bp.put("/profile")
def update_profile():
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    chat = str(data.get("username") or data.get("chat") or "").strip()
    try:
        saved = ai_profiles.save_profile(account, chat, data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({
        "profile": saved,
        "skill_markdown": ai_profiles.render_skill_markdown(saved),
    })


@bp.delete("/profile")
def remove_profile():
    account = (request.args.get("account") or "").strip()
    chat = (request.args.get("chat") or "").strip()
    try:
        deleted = ai_profiles.delete_profile(account, chat)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"deleted": deleted})


# ── 流式生成：建档 / 聊天分析 / 风格回复与模拟 ─────────────────────

@bp.post("/profile/generate")
def generate_profile():
    """流式调用 AI 为指定联系人提炼人物档案与对话风格 Skill，并自动持久化保存。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    chat = str(data.get("chat") or "").strip()
    range_key = str(data.get("range") or "all").strip()
    include_sns = bool(data.get("include_sns", True))
    engine_id = str(data.get("engine_id") or "")
    model = str(data.get("model") or "")

    try:
        engine = ai_providers.resolve_engine(engine_id=engine_id, model=model)
        ctx = ai_context.build_contact_context(
            account=account,
            chat=chat,
            range_key=range_key,
            include_sns=include_sns,
            max_chars=18000,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    system_prompt, messages = ai_runner.build_profile_prompts(ctx)

    def _gen():
        yield _sse("meta", {
            "engine": engine["name"],
            "model": engine.get("model") or "",
            "total": ctx["stats"]["total"],
            "sampled": ctx["meta"]["sampled_count"],
            "sns_count": ctx["meta"]["sns_count"],
        })
        buf: list[str] = []
        try:
            for chunk in ai_runner.stream_completion(engine, system_prompt, messages, max_tokens=2800, temperature=0.5):
                buf.append(chunk)
                yield _sse("delta", {"text": chunk})
            raw_text = "".join(buf)
            if not raw_text.strip():
                yield _sse("error", {"message": "AI 未返回有效内容，请检查当前引擎或模型配置"})
                return
            profile = ai_profiles.parse_profile_from_ai(
                raw_text=raw_text,
                account=account,
                username=chat,
                display=ctx["meta"]["display"],
                stats=ctx["stats"],
                sns_count=ctx["meta"]["sns_count"],
                few_shot_pairs=ctx["few_shot_pairs"],
            )
            saved = ai_profiles.save_profile(account, chat, profile)
            yield _sse("profile", {
                "profile": saved,
                "skill_markdown": ai_profiles.render_skill_markdown(saved),
            })
            yield _sse("done", {"ok": True})
        except Exception as e:
            log.warn("ai", f"生成人物档案失败: {e}")
            yield _sse("error", {"message": str(e)})

    resp = Response(stream_with_context(_gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@bp.post("/chat")
def ai_chat():
    """流式 AI 对话：支持聊天深度分析（analyze）、帮我拟回复（draft_reply）、模拟 TA 对话（roleplay）。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    chat = str(data.get("chat") or "").strip()
    mode = str(data.get("mode") or "analyze").strip()
    prompt = str(data.get("prompt") or "").strip()
    range_key = str(data.get("range") or "all").strip()
    include_sns = bool(data.get("include_sns", True))
    tone = str(data.get("tone") or "natural").strip()
    history = data.get("history") if isinstance(data.get("history"), list) else []
    engine_id = str(data.get("engine_id") or "")
    model = str(data.get("model") or "")

    if not prompt:
        return jsonify({"error": "请输入想问或想回复的内容"}), 400

    try:
        engine = ai_providers.resolve_engine(engine_id=engine_id, model=model)
        ctx = ai_context.build_contact_context(
            account=account,
            chat=chat,
            range_key=range_key,
            include_sns=include_sns,
            focus_query=prompt if mode == "analyze" else "",
            max_chars=18000 if mode == "analyze" else 10000,
        )
        raw_profile = ai_profiles.get_profile(account, chat)
        profile = ai_profiles.filter_profile_for_ai(raw_profile)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if mode in ("draft_reply", "roleplay"):
        system_prompt, messages = ai_runner.build_style_prompts(
            ctx=ctx, profile=profile, style_mode=mode,
            tone=tone, user_input=prompt, history=history,
        )
        temp = 0.85 if mode == "roleplay" else 0.75
    else:
        system_prompt, messages = ai_runner.build_analysis_prompts(
            ctx=ctx, profile=profile, question=prompt, history=history,
        )
        temp = 0.65

    def _gen():
        yield _sse("meta", {
            "engine": engine["name"],
            "model": engine.get("model") or "",
            "total": ctx["stats"]["total"],
            "sampled": ctx["meta"]["sampled_count"],
            "sns_count": ctx["meta"]["sns_count"],
            "has_profile": profile is not None,
        })
        got = False
        try:
            for chunk in ai_runner.stream_completion(engine, system_prompt, messages, max_tokens=4096, temperature=temp):
                got = True
                yield _sse("delta", {"text": chunk})
            if not got:
                yield _sse("error", {"message": "AI 返回为空，请检查模型名称或切换其他引擎重试"})
                return
            yield _sse("done", {"ok": True})
        except Exception as e:
            log.warn("ai", f"AI 对话流式输出失败: {e}")
            yield _sse("error", {"message": str(e)})

    resp = Response(stream_with_context(_gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ── 我的全量数字档案（全量建档 / 增量更新 / 历史快照 / 追问 / 独立导出）──

@bp.get("/self/overview")
def self_overview():
    """毫秒级返回全库大盘统计、个人总档案、历史版本与新增消息提示。"""
    account = (request.args.get("account") or "").strip()
    try:
        data = ai_self_profile.get_self_overview(account)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(data)


@bp.get("/self/version")
def self_version():
    """读取指定历史快照版本的个人总档案。"""
    account = (request.args.get("account") or "").strip()
    version_id = (request.args.get("version_id") or "").strip()
    try:
        prof = ai_self_profile.get_self_profile(account, version_id=version_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if prof is None:
        return jsonify({"error": "未找到对应的个人档案版本"}), 404
    return jsonify({
        "profile": prof,
        "me_markdown": ai_self_profile.render_me_markdown(prof),
    })


@bp.put("/self")
def self_update():
    """手动编辑微调我的个人总档案并落盘。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    try:
        saved = ai_self_profile.save_self_profile(account, data, snapshot_prev=False)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({
        "profile": saved,
        "me_markdown": ai_self_profile.render_me_markdown(saved),
    })


@bp.delete("/self")
def self_delete():
    account = (request.args.get("account") or "").strip()
    try:
        ok = ai_self_profile.delete_self_profile(account)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"deleted": ok})


@bp.get("/self/export")
def self_export():
    """导出独立单文件 HTML 传记或 ME.md 纯文本档案。"""
    from urllib.parse import quote
    account = (request.args.get("account") or "").strip()
    fmt = (request.args.get("format") or "html").strip().lower()
    version_id = (request.args.get("version_id") or "").strip()
    try:
        prof = ai_self_profile.get_self_profile(account, version_id=version_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if prof is None:
        return jsonify({"error": "尚未生成个人总档案"}), 404

    date_tag = ai_self_profile._fmt_day(int(prof.get("updated_at") or 0)).replace("-", "") or "archive"
    if fmt == "md":
        text = ai_self_profile.render_me_markdown(prof)
        fname = f"ME_个人数字档案_{date_tag}.md"
        resp = Response(text, mimetype="text/markdown; charset=utf-8")
    else:
        html_text = ai_self_profile.render_self_html(prof)
        fname = f"我的微信数字档案_{date_tag}.html"
        resp = Response(html_text, mimetype="text/html; charset=utf-8")
    resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(fname)}"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.post("/self/generate")
def self_generate():
    """流式生成或增量更新「我的个人全量数字档案」，自动归档旧版本。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    mode = str(data.get("mode") or "full").strip().lower()
    engine_id = str(data.get("engine_id") or "")
    model = str(data.get("model") or "")

    try:
        engine = ai_providers.resolve_engine(engine_id=engine_id, model=model)
        prev = ai_self_profile.get_self_profile(account)
        is_inc = (mode == "incremental" and prev is not None and int(prev.get("last_ts") or 0) > 0)
        since_ts = int(prev["last_ts"]) if is_inc else 0
        ctx = ai_self_profile.build_self_context(account=account, since_ts=since_ts)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    system_prompt, messages = ai_self_profile.build_self_generate_prompts(
        ctx=ctx,
        prev_profile=prev if is_inc else None,
    )
    actual_mode = "incremental" if is_inc else "full"
    prev_ver = int((prev or {}).get("version") or 0)

    def _gen():
        snap = ctx["snapshot"]
        yield _sse("meta", {
            "engine": engine["name"],
            "model": engine.get("model") or "",
            "mode": actual_mode,
            "total_messages": snap.get("total_messages") or 0,
            "years_span": snap.get("years_span") or "",
            "my_sns_count": snap.get("my_sns_count") or 0,
            "friends_sampled": len(snap.get("top_friends") or []),
        })
        buf: list[str] = []
        try:
            for chunk in ai_runner.stream_completion(
                engine, system_prompt, messages, max_tokens=4500, temperature=0.55
            ):
                buf.append(chunk)
                yield _sse("delta", {"text": chunk})
            raw_text = "".join(buf)
            if not raw_text.strip():
                yield _sse("error", {"message": "AI 未返回有效内容，请检查当前引擎或切换模型重试"})
                return
            prof = ai_self_profile.parse_self_profile_from_ai(
                raw_text=raw_text,
                ctx=ctx,
                mode=actual_mode,
                prev_version=prev_ver,
            )
            saved = ai_self_profile.save_self_profile(account, prof, snapshot_prev=True)
            yield _sse("profile", {
                "profile": saved,
                "versions": ai_self_profile.list_self_versions(account),
                "me_markdown": ai_self_profile.render_me_markdown(saved),
            })
            yield _sse("done", {"ok": True})
        except Exception as e:
            log.warn("ai", f"生成个人总档案失败: {e}")
            yield _sse("error", {"message": str(e)})

    resp = Response(stream_with_context(_gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@bp.post("/self/qa")
def self_qa():
    """针对已生成的个人全量数字档案进行流式自由追问。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account") or "").strip()
    prompt = str(data.get("prompt") or "").strip()
    history = data.get("history") if isinstance(data.get("history"), list) else []
    engine_id = str(data.get("engine_id") or "")
    model = str(data.get("model") or "")

    if not prompt:
        return jsonify({"error": "请输入想了解关于自己的问题"}), 400
    try:
        engine = ai_providers.resolve_engine(engine_id=engine_id, model=model)
        prof = ai_self_profile.get_self_profile(account)
        if prof is None:
            return jsonify({"error": "请先生成一次「我的总档案」，再针对档案自由追问"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    system_prompt, messages = ai_self_profile.build_self_qa_prompts(prof, prompt, history)

    def _gen():
        yield _sse("meta", {"engine": engine["name"], "model": engine.get("model") or ""})
        got = False
        try:
            for chunk in ai_runner.stream_completion(
                engine, system_prompt, messages, max_tokens=3072, temperature=0.65
            ):
                got = True
                yield _sse("delta", {"text": chunk})
            if not got:
                yield _sse("error", {"message": "AI 返回为空，请重试"})
                return
            yield _sse("done", {"ok": True})
        except Exception as e:
            log.warn("ai", f"个人档案追问失败: {e}")
            yield _sse("error", {"message": str(e)})

    resp = Response(stream_with_context(_gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp
