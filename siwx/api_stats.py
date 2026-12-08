"""聊天统计 API —— 为统计面板提供数据。

端点：
    GET  /api/stats/accounts            列出可统计的账号
    GET  /api/stats/overview            概览 + 图表数据（支持 start/end 月份过滤）
    GET  /api/stats/types               完整类型分布（未归并）
    POST /api/stats/refresh             清缓存并强制重算

`start` / `end` 接受 `YYYY-MM-DD` 或 `YYYY-MM`；后端会基于日级聚合缓存
过滤整页指标，不再只裁剪月度趋势。

设计说明：统计计算成本较高（需扫全部分片），因此 `/overview` 默认走
`stats.compute_stats()` 的签名缓存；只有显式 `refresh=1` 或 POST /refresh 才重算。
"""
import re
import traceback

from flask import Blueprint, Response, jsonify, request

from siwx import annual as _annual
from siwx import logger as log
from siwx import stats as _stats


bp = Blueprint("stats_api", __name__, url_prefix="/api/stats")

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?")


def _stats_log():
    """接通 stats._scan 的既有 log 回调（审计核查 B3/C2：该通道此前从未被传参）。

    进结构化轨 detailed（stats 标签），详细模式下可看到分片数/总条数/私聊
    发送者数与缓存来源标记。"""
    return lambda m: log.detailed("stats", m)


def _date_arg(name: str):
    """把 `YYYY-MM` / `YYYY-MM-DD` 归一化；非法输入返回 None。"""
    v = (request.args.get(name) or "").strip()
    if not v:
        return None
    m = _DATE_RE.match(v)
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    day = int(m.group(3) or 1)
    if not (1 <= mo <= 12) or not (1 <= day <= 31) or not (1970 <= y <= 2999):
        return None
    return f"{y:04d}-{mo:02d}-{day:02d}" if m.group(3) else f"{y:04d}-{mo:02d}"


@bp.get("/accounts")
def accounts():
    """列出有解密产物、可统计的账号。"""
    out = []
    root = _stats._out_root()
    if root.is_dir():
        for d in sorted(root.iterdir()):
            msg_dir = d / "message"
            if not msg_dir.is_dir():
                continue
            shards = len(list(msg_dir.glob("*.db")))
            if not shards:
                continue
            cached = (d / ".siwx_stats.json").is_file()
            out.append({"wxid": d.name, "shards": shards, "cached": cached})
    return jsonify({"accounts": out})


@bp.get("/overview")
def overview():
    """统计概览：总量、类型分布、月度趋势、活跃度、私聊发送者排行。"""
    account = request.args.get("account", "")
    if not account:
        return jsonify({"error": "缺少 account 参数"}), 400
    start = _date_arg("start")
    end = _date_arg("end")
    if start and end and start > end:
        start, end = end, start          # 容错：用户把起止填反了
    force = request.args.get("refresh") == "1"

    try:
        raw = _stats.compute_stats(account, force=force, log=_stats_log())
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:                       # 统计失败不应拖垮面板
        # 500 兜底绕过了全局 errorhandler —— traceback 必须在这里补记
        log.error("stats", f"[overview] account={account} 统计失败: "
                           f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

    return jsonify(_stats.summarize(raw, start=start, end=end))


@bp.get("/types")
def types():
    """完整类型分布（未归并），供明细表使用。"""
    account = request.args.get("account", "")
    if not account:
        return jsonify({"error": "缺少 account 参数"}), 400
    try:
        raw = _stats.compute_stats(account, log=_stats_log())
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    su = _stats.summarize(raw)
    return jsonify({"total": su["total"], "types": su["type_raw"]})


@bp.post("/refresh")
def refresh():
    """强制清除统计缓存并重算。"""
    data = request.get_json(silent=True) or {}
    account = data.get("account") or ""
    try:
        _stats.clear_cache(account or None)
        _annual.clear_sns_cache(account or None)
        _annual.clear_annual_cache(account or None)
        try:
            from siwx import annual_wrapped
            annual_wrapped.clear_wrapped_cache(account or None)
        except Exception:
            pass
        if not account:
            return jsonify({"ok": True, "cleared": "all"})
        raw = _stats.compute_stats(account, force=True, log=_stats_log())
        return jsonify({"ok": True, "account": account, "total": raw.get("total", 0)})
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        # 500 兜底绕过了全局 errorhandler —— traceback 必须在这里补记
        log.error("stats", f"[refresh] account={account} 重算失败: "
                           f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


@bp.get("/annual/years")
def annual_years():
    """列出该账号所有有聊天或朋友圈数据的年份（降序）。"""
    account = request.args.get("account", "")
    if not account:
        return jsonify({"error": "缺少 account 参数"}), 400
    force = request.args.get("refresh") == "1"
    try:
        return jsonify(_annual.list_years(account, force=force, log_fn=_stats_log()))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        log.error("stats", f"[annual/years] account={account} 失败: "
                           f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


@bp.get("/annual")
def annual_report():
    """获取指定年份的完整年度报告（聊天 + 朋友圈）。"""
    account = request.args.get("account", "")
    if not account:
        return jsonify({"error": "缺少 account 参数"}), 400
    year_raw = (request.args.get("year") or "").strip()
    force = request.args.get("refresh") == "1"
    try:
        if year_raw.isdigit():
            year = int(year_raw)
        else:
            ys = _annual.list_years(account, force=force, log_fn=_stats_log())
            year = ys["default_year"]
        if not (2011 <= year <= 2099):
            return jsonify({"error": "year 参数超出合理范围"}), 400
        return jsonify(_annual.build_annual_report(account, year, force=force, log_fn=_stats_log()))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        log.error("stats", f"[annual] account={account} year={year_raw} 失败: "
                           f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500


@bp.post("/annual/export-images")
def annual_export_images():
    """将年度报告全部画幕并发渲染为 2x 高清 PNG 并打包为 ZIP 下载。"""
    from urllib.parse import quote
    from siwx import annual_render

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "请求体必须为 JSON 对象"}), 400
    slides = data.get("slides") or []
    css_text = str(data.get("css") or "")
    privacy = bool(data.get("privacy", False))
    try:
        year = int(data.get("year") or 2026)
    except (TypeError, ValueError):
        year = 2026
    if not (2011 <= year <= 2099):
        year = 2026

    try:
        zip_bytes, manifest = annual_render.render_annual_images_zip(
            slides=slides,
            css_text=css_text,
            year=year,
            base_url=request.host_url,
            privacy=privacy,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        log.error("stats", f"[annual/export-images] 渲染失败: "
                           f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        return jsonify({"error": f"导出高清图集失败：{e}"}), 500

    suffix = "_隐私版" if privacy else ""
    cn_name = f"微信年度报告_{year}_高清图集{suffix}.zip"
    ascii_name = f"wechat-annual-{year}-images.zip"
    resp = Response(zip_bytes, mimetype="application/zip")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(cn_name)}"
    )
    resp.headers["X-Image-Count"] = str(len(manifest))
    return resp
