"""印厂专用后台：只暴露已支付实物订单的生产信息。"""

import os
from functools import wraps
from typing import Any, Dict, Optional

from flask import Blueprint, Response, g, jsonify, render_template, request, send_file, url_for
from werkzeug.security import check_password_hash

from core import AppDatabase
from core.time_utils import utc_now


FACTORY_STATUS_LABELS = {
    "pending": "待接单",
    "accepted": "已接单",
    "printing": "印刷中",
    "printed": "已印刷",
    "shipped": "已发货",
    "completed": "已完成",
    "exception": "异常待处理",
}
FACTORY_STATUSES = set(FACTORY_STATUS_LABELS)


def create_factory_blueprint(db: AppDatabase, book_service) -> Blueprint:
    """创建与管理员后台完全隔离的印厂工作台。"""
    bp = Blueprint("factory", __name__)

    def factory_required(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            auth = request.authorization
            shop = db.get_print_shop_by_username(auth.username) if auth else None
            valid = bool(shop and shop.get("status") == "active" and shop.get("password_hash"))
            if valid:
                try:
                    valid = check_password_hash(shop["password_hash"], auth.password or "")
                except (TypeError, ValueError):
                    valid = False
            if not valid:
                return Response(
                    "需要印厂后台认证",
                    401,
                    {"WWW-Authenticate": 'Basic realm="KidBookAI Factory"'},
                )
            g.factory_print_shop = shop
            return func(*args, **kwargs)

        return wrapper

    def _format_address(address: Dict[str, Any]) -> str:
        return "".join(
            str(address.get(key, "") or "").strip()
            for key in ("province", "city", "district", "detail")
        )

    def _order_payload(order: Dict[str, Any]) -> Dict[str, Any]:
        metadata = order.get("metadata") or {}
        draft = order.get("draft") or {}
        address = metadata.get("shipping_address") or draft.get("shipping_address") or {}
        task = order.get("task") or {}
        print_ready = bool(
            task.get("status") == "done"
            and task.get("print_pdf_path")
            and os.path.isfile(str(task.get("print_pdf_path")))
        )
        factory_status = order.get("factory_status") or "pending"
        return {
            "id": order.get("id"),
            "order_no": order.get("order_no", ""),
            "page_count": order.get("page_count", 0),
            "binding_type": (metadata.get("binding_type") or draft.get("binding_type") or ""),
            "binding_label": {
                "wireless": "无线胶装",
                "butterfly": "蝴蝶对裱",
            }.get(metadata.get("binding_type") or draft.get("binding_type") or "", "未记录"),
            "factory_status": factory_status,
            "factory_status_label": FACTORY_STATUS_LABELS.get(factory_status, factory_status),
            "factory_note": order.get("factory_note", "") or "",
            "factory_updated_at": order.get("factory_updated_at"),
            "tracking_company": order.get("tracking_company", "") or "",
            "tracking_number": order.get("tracking_number", "") or "",
            "recipient_name": address.get("recipient_name", "") or "",
            "phone": address.get("phone", "") or "",
            "address": _format_address(address),
            "print_ready": print_ready,
            "print_pdf_url": (
                url_for("factory.factory_print_pdf", order_id=order["id"])
                if print_ready
                else ""
            ),
            "task_status": task.get("status", "") or "",
            "task_step": task.get("step", "") or "",
        }

    def _get_order(order_id: int) -> Optional[Dict[str, Any]]:
        return db.get_factory_order(order_id, print_shop_id=int(g.factory_print_shop["id"]))

    def _update_factory_order(order_id: int, data: Dict[str, Any]):
        order = _get_order(order_id)
        if not order:
            return jsonify({"success": False, "error": "订单不存在或不属于印厂生产范围"}), 404

        status = str(data.get("factory_status", order.get("factory_status") or "pending")).strip().lower()
        if status not in FACTORY_STATUSES:
            return jsonify({"success": False, "error": "无效的生产状态"}), 400
        note = str(data.get("factory_note", order.get("factory_note") or "") or "").strip()[:500]
        tracking_company = str(data.get("tracking_company", order.get("tracking_company") or "") or "").strip()[:64]
        tracking_number = str(data.get("tracking_number", order.get("tracking_number") or "") or "").strip()[:128]
        if status == "shipped" and (not tracking_company or not tracking_number):
            return jsonify({"success": False, "error": "标记已发货前必须填写快递公司和快递单号"}), 400
        if status == "shipped" and not _order_payload(order).get("print_ready"):
            return jsonify({"success": False, "error": "印厂版 PDF 尚未准备好，暂不能标记已发货"}), 400

        updates = {
            "factory_status": status,
            "factory_note": note,
            "factory_updated_at": utc_now(),
            "tracking_company": tracking_company,
            "tracking_number": tracking_number,
        }
        # 只有印厂完成发货动作时才推进客户订单状态；不允许印厂修改支付、退款或生成状态。
        if status == "shipped":
            updates["status"] = "shipped"
        db.update_order(order_id, **updates)
        db.record_audit_event(
            "factory",
            "factory_order_updated",
            subject_type="order",
            subject_id=str(order_id),
            details={
                "factory_status": status,
                "tracking_company": tracking_company,
                "tracking_number": tracking_number,
            },
        )
        updated = _get_order(order_id)
        return jsonify({"success": True, "order": _order_payload(updated)})

    @bp.get("/factory")
    @factory_required
    def factory_home():
        return render_template(
            "factory_home.html",
            status_labels=FACTORY_STATUS_LABELS,
            shop_name=g.factory_print_shop.get("name", "印厂"),
        )

    @bp.get("/factory/api/orders")
    @factory_required
    def factory_orders():
        status = str(request.args.get("status", "") or "").strip().lower()
        if status and status not in FACTORY_STATUSES:
            return jsonify({"success": False, "error": "无效的生产状态"}), 400
        orders = db.list_factory_orders(
            500,
            factory_status=status,
            print_shop_id=int(g.factory_print_shop["id"]),
        )
        return jsonify({"success": True, "orders": [_order_payload(order) for order in orders]})

    @bp.get("/factory/api/orders/<int:order_id>")
    @factory_required
    def factory_order_detail(order_id: int):
        order = _get_order(order_id)
        if not order:
            return jsonify({"success": False, "error": "订单不存在或不属于印厂生产范围"}), 404
        return jsonify({"success": True, "order": _order_payload(order)})

    @bp.post("/factory/api/orders/<int:order_id>/update")
    @factory_required
    def factory_order_update(order_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"success": False, "error": "请求数据格式错误"}), 400
        return _update_factory_order(order_id, payload)

    @bp.get("/factory/orders/<int:order_id>/print-pdf")
    @factory_required
    def factory_print_pdf(order_id: int):
        order = _get_order(order_id)
        task = (order or {}).get("task") or {}
        pdf_path = str(task.get("print_pdf_path") or "")
        if not order or task.get("status") != "done" or not pdf_path or not os.path.isfile(pdf_path):
            return "印厂版 PDF 尚未准备好", 404
        return send_file(
            pdf_path,
            as_attachment=True,
            download_name=f"{order.get('order_no', order_id)}-print.pdf",
            mimetype="application/pdf",
        )

    return bp
