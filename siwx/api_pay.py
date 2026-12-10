"""微信支付监控与消费账本 HTTP API 蓝图（/api/pay/*）。"""
from __future__ import annotations

from flask import Blueprint, Response, jsonify, request

from siwx import pay_ledger, validate

bp = Blueprint("pay_api", __name__, url_prefix="/api/pay")

_MAX_BILL_UPLOAD_BYTES = 25 * 1024 * 1024


def _parse_bool_arg(raw: str | None) -> bool | None:
    if raw is None or raw == "":
        return None
    low = str(raw).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return None


@bp.get("/overview")
def pay_overview():
    """查询消费监控看板（今日/本月/今年实时 KPI + 选定区间分析 + 账单明细）。"""
    account = (request.args.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400

    range_mode = (request.args.get("range") or "month").strip()
    start_date = (request.args.get("start") or "").strip()
    end_date = (request.args.get("end") or "").strip()
    category = (request.args.get("category") or "").strip()
    direction = (request.args.get("direction") or "").strip()
    q = (request.args.get("q") or "").strip()
    inc_tr = _parse_bool_arg(request.args.get("include_transfers"))
    force = request.args.get("refresh") == "1"
    try:
        limit = max(1, min(int(request.args.get("limit") or 200), 1000))
    except ValueError:
        limit = 200

    try:
        data = pay_ledger.get_overview(
            account=account,
            range_mode=range_mode,
            start_date=start_date,
            end_date=end_date,
            category=category,
            direction=direction,
            q=q,
            include_transfers=inc_tr,
            limit=limit,
            force=force,
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": f"加载消费账本失败：{e}"}), 500


@bp.post("/budget")
def pay_budget_save():
    """保存日预算、月预算、预警线、提醒开关与是否计入好友转出设置。"""
    body = request.get_json(silent=True) or {}
    account = str(body.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    try:
        saved = pay_ledger.save_budget_config(account, body)
        return jsonify({"ok": True, "budget": saved})
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": f"预算参数无效：{e}"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"保存预算设置失败：{e}"}), 500


@bp.post("/category")
def pay_category_update():
    """修改单笔消费分类，并可选永久记住该商户的自动分类规则。"""
    body = request.get_json(silent=True) or {}
    account = str(body.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    tx_id = str(body.get("tx_id") or "").strip()
    category = str(body.get("category") or "").strip()
    merchant = str(body.get("merchant") or "").strip()
    note = str(body.get("note") or "").strip()
    apply_to_merchant = bool(body.get("apply_to_merchant", True))
    try:
        res = pay_ledger.set_transaction_category(
            account=account,
            tx_id=tx_id,
            category=category,
            merchant=merchant,
            apply_to_merchant=apply_to_merchant,
            note=note,
        )
        return jsonify(res)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"更新分类失败：{e}"}), 500


@bp.post("/import")
def pay_import_bill():
    """一键导入微信手机端导出的官方账单 CSV / XLSX，自动去重合并。"""
    account = (request.form.get("account") or request.args.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"ok": False, "error": "请选择微信导出的 CSV 或 XLSX 账单文件"}), 400
    raw = f.read(_MAX_BILL_UPLOAD_BYTES + 1)
    if len(raw) > _MAX_BILL_UPLOAD_BYTES:
        return jsonify({"ok": False, "error": "账单文件超过 25MB 限制"}), 413
    try:
        res = pay_ledger.import_official_bill(account, f.filename, raw)
        return jsonify(res)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"导入账单失败：{e}"}), 500


@bp.get("/export")
def pay_export():
    """导出指定区间消费流水（支持 CSV / JSON）。"""
    account = (request.args.get("account") or "").strip()
    if not account or not validate.valid_account(account):
        return jsonify({"ok": False, "error": "缺少或无效的 account 参数"}), 400
    range_mode = (request.args.get("range") or "month").strip()
    start_date = (request.args.get("start") or "").strip()
    end_date = (request.args.get("end") or "").strip()
    category = (request.args.get("category") or "").strip()
    direction = (request.args.get("direction") or "").strip()
    q = (request.args.get("q") or "").strip()
    fmt = (request.args.get("format") or "csv").strip().lower()
    body, mime, fname = pay_ledger.export_ledger_bytes(
        account=account,
        range_mode=range_mode,
        start_date=start_date,
        end_date=end_date,
        category=category,
        direction=direction,
        q=q,
        fmt=fmt,
    )
    return Response(
        body,
        mimetype=mime,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
