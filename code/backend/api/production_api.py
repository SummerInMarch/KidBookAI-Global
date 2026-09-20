import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import wraps
from typing import Any, Dict, Optional
from urllib.parse import urlencode

from flask import (
    Blueprint,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
    has_request_context,
)
from itsdangerous import URLSafeTimedSerializer
from PIL import Image

from config import (
    ALIPAY_ENABLED,
    PAYPAL_ENABLED,
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    ALLOWED_EXTENSIONS,
    DATA_DIR,
    INTERNAL_WEB_TOKEN,
    MOCK_WECHAT_PAY,
    MOCK_WECOM,
    PUBLIC_BASE_URL,
    SECRET_KEY,
    WECOM_CORP_ID,
    WECOM_ENCODING_AES_KEY,
    WECOM_TOKEN,
    WECHAT_PAY_MCH_ID,
)
from book import BookGenerationService
from core import AppDatabase, GenerationQueue, PhotoModerationService, parse_xml_to_dict
from feedback import WeComCustomerService
from payment import (
    AlipayService,
    PayPalService,
    WeChatPayService,
    get_book_price,
    get_membership_plan,
    is_membership_product,
    is_voice_clone_product,
    list_book_prices,
)
from user import EntitlementService
from feedback import WeComCallbackCrypto


logger = logging.getLogger(__name__)

ORDER_FIELDS = [
    "book_title",
    "child_name",
    "child_age",
    "child_gender",
    "child_personality",
    "child_hobbies",
    "recent_experience",
    "story_theme",
    "supplementary_requirements",
]


def create_production_blueprint(
    db: AppDatabase,
    chat_agent,
    status_writer,
    generation_queue: GenerationQueue,
):
    bp = Blueprint("production", __name__)
    books = BookGenerationService(db)
    # 管理操作必须与 Web 端共用同一个队列实例。在线程队列模式下，
    # 取消标记只保存在实例内；另建实例会导致退款后原任务继续执行。
    queue = generation_queue
    payments = WeChatPayService(db)
    alipay = AlipayService(db)
    paypal = PayPalService()
    wecom = WeComCustomerService()
    moderation = PhotoModerationService()
    entitlements = EntitlementService(db)
    serializer = URLSafeTimedSerializer(SECRET_KEY)

    def order_token(order_no: str) -> str:
        return serializer.dumps({"order_no": order_no}, salt="order-confirm")

    def valid_order_token(order_no: str, token: str) -> bool:
        try:
            payload = serializer.loads(token, salt="order-confirm", max_age=7 * 24 * 3600)
            return payload.get("order_no") == order_no
        except Exception:
            return False

    def admin_required(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            auth = request.authorization
            valid = bool(
                auth
                and hmac.compare_digest(auth.username or "", ADMIN_USERNAME)
                and hmac.compare_digest(auth.password or "", ADMIN_PASSWORD)
            )
            if not valid:
                return Response("需要内部管理员认证", 401, {"WWW-Authenticate": 'Basic realm="KidBookAI Internal"'})
            return func(*args, **kwargs)

        return wrapper

    def internal_required(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            token = request.headers.get("X-Internal-Token") or request.args.get("token", "")
            if not INTERNAL_WEB_TOKEN or not hmac.compare_digest(token, INTERNAL_WEB_TOKEN):
                return jsonify({"success": False, "error": "internal token required"}), 403
            return func(*args, **kwargs)

        return wrapper

    # 按 external_user_id 串行处理客服消息，避免并发回调对同一用户重复下单 / 撞唯一约束。
    _user_locks: Dict[str, threading.Lock] = {}
    _user_locks_guard = threading.Lock()

    def _user_lock(external_user_id: str) -> threading.Lock:
        with _user_locks_guard:
            lock = _user_locks.get(external_user_id)
            if lock is None:
                lock = threading.Lock()
                _user_locks[external_user_id] = lock
            return lock

    def chat_session_id(external_user_id: str) -> str:
        digest = hashlib.sha256(external_user_id.encode("utf-8")).hexdigest()[:40]
        return f"wecom_{digest}"

    def send_confirmation_link(order: Dict[str, Any]) -> None:
        metadata = order.get("metadata") or {}
        external_user_id = metadata.get("external_user_id", "")
        if not external_user_id:
            return
        link = f"{PUBLIC_BASE_URL}/order/{order['order_no']}/confirm?token={order_token(order['order_no'])}"
        wecom.send_text(external_user_id, f"支付成功。请确认孩子信息，可修改文字并选择上传0至2张照片：{link}")

    def activate_membership(order: Dict[str, Any]) -> bool:
        """会员订单支付成功后开通对应等级，并返回是否成功。"""
        product_code = order.get("product_code", "")
        try:
            metadata = order.get("metadata") or {}
            plan = get_membership_plan(
                product_code,
                allow_unavailable_svip=metadata.get("upgrade_from") == "vip",
            )
        except ValueError:
            logger.error("订单 %s 的会员套餐 %s 不存在，无法开通", order.get("order_no"), product_code)
            db.create_admin_alert(
                "membership_plan_missing",
                f"订单 {order.get('order_no')} 套餐 {product_code} 不存在，已收款但未开通",
                order_id=order.get("id"),
                user_id=order.get("user_id"),
            )
            return False
        try:
            result = db.grant_membership(order["user_id"], plan.level, plan.days, plan.period)
            logger.info(
                "订单 %s 开通会员成功 user=%s level=%s 到期=%s",
                order.get("order_no"), order["user_id"], result.get("level"), result.get("expires_at"),
            )
            return True
        except Exception:
            logger.exception("订单 %s 已收款但会员开通失败", order.get("order_no"))
            db.create_admin_alert(
                "membership_grant_failed",
                f"订单 {order.get('order_no')} 已收款但会员开通失败，需人工补开",
                order_id=order.get("id"),
                user_id=order.get("user_id"),
            )
            return False

    def start_web_generation(order: Dict[str, Any]) -> Optional[str]:
        """网页/小程序渠道：信息在下单时已收集齐，支付成功后直接排队生成。

        企业微信渠道走的是「支付 → 发确认链接 → 用户补充照片 → 再生成」，
        网页渠道没有这个补充环节，所以在支付回调里直接入队。
        prepare_paid_generation 内部按 order_id 去重，重复回调不会重复建任务。
        """
        draft = order.get("draft") or {}
        if not draft:
            logger.warning("订单 %s 缺少 draft，无法自动开始生成", order.get("order_no"))
            return None
        metadata = order.get("metadata") or {}
        try:
            prepared = books.prepare_paid_generation(
                user_source=metadata.get("source", "web"),
                external_user_id=str(order.get("user_id") or ""),
                order_id=order["id"],
                book_request=draft,
                user_id=order.get("user_id"),
            )
            queue.enqueue(prepared.task_id)
            logger.info("订单 %s 支付成功，已入队生成 task_id=%s", order.get("order_no"), prepared.task_id)
            return prepared.task_id
        except Exception:
            # 支付已成功，生成失败不能让回调返回失败（否则微信会不断重推）；
            # 交给 TaskRecoveryMonitor / 人工补偿。
            logger.exception("订单 %s 支付成功但自动入队失败，需人工介入", order.get("order_no"))
            return None

    def fulfill_paid_order(order: Dict[str, Any]) -> bool:
        """按产品完成已收款订单，并用订单元数据保证回调幂等。"""
        order_id = order.get("id")
        with _user_lock(f"paid-order:{order_id}"):
            metadata = dict(order.get("metadata") or {})
            if metadata.get("payment_fulfilled"):
                return True

            fulfilled = False
            product_code = order.get("product_code")
            if product_code == "flower_pack_10":
                db.grant_paid_flowers(order["id"])
                fulfilled = True
            elif is_membership_product(product_code or ""):
                fulfilled = activate_membership(order)
            elif is_voice_clone_product(product_code or ""):
                db.record_audit_event(
                    "payment", "voice_clone_purchased", order.get("user_id"),
                    "order", str(order.get("id", "")), {"order_no": order.get("order_no", "")},
                )
                fulfilled = True
            else:
                if product_code == "book_generation":
                    db.consume_flower_coupon_for_order(order["id"])
                source = metadata.get("source", "wecom")
                if source in {"web", "miniapp"}:
                    fulfilled = bool(start_web_generation(order))
                else:
                    send_confirmation_link(order)
                    fulfilled = True

            if fulfilled:
                metadata["payment_fulfilled"] = True
                db.update_order(order["id"], metadata=metadata)
            return fulfilled

    def process_customer_text(
        external_user_id: str,
        content: str,
        external_message_id: str = "",
        open_kfid: str = "",
    ) -> Dict[str, Any]:
        # 串行化同一用户的消息处理，保证“去重检查 → 下单”整体原子。
        with _user_lock(external_user_id):
            return _process_customer_text_locked(
                external_user_id, content, external_message_id, open_kfid
            )

    def _process_customer_text_locked(
        external_user_id: str,
        content: str,
        external_message_id: str = "",
        open_kfid: str = "",
    ) -> Dict[str, Any]:
        if external_message_id and db.chat_message_exists(external_message_id):
            return {"state": "duplicate", "reply": ""}
        user_id = db.ensure_user("wecom", external_user_id)
        session_id = chat_session_id(external_user_id)
        session = db.get_chat_session("wecom", session_id)
        context = dict((session or {}).get("context") or {})
        state = (session or {}).get("state", "collecting")
        db.ensure_chat_session(user_id, "wecom", session_id, state=state, context=context)
        db.add_chat_message(
            user_id,
            "wecom",
            session_id,
            "user",
            content,
            external_message_id=external_message_id,
        )

        normalized = content.strip()
        if normalized == "注销账号":
            delete_token = serializer.dumps({"user_id": user_id}, salt="account-delete")
            link = f"{PUBLIC_BASE_URL}/account/delete?token={delete_token}"
            reply = f"注销会删除身份信息和孩子资料。请在链接中再次确认：{link}"
            wecom.send_text(external_user_id, reply, open_kfid)
            db.add_chat_message(user_id, "wecom", session_id, "assistant", reply)
            return {"state": state, "reply": reply}

        if state == "awaiting_page_count":
            match = re.search(r"(?<!\d)(12|20|32|3[3-9]|4\d|50)(?!\d)", normalized)
            if not match:
                reply = "请选择电子绘本页数：12页、20页、32页，或输入33至50页。32页以上每增加1页加1元。"
                wecom.send_text(external_user_id, reply, open_kfid)
                db.add_chat_message(user_id, "wecom", session_id, "assistant", reply)
                return {"state": state, "reply": reply}

            pages = int(match.group(1))
            if re.search(r"实物|纸质|印刷|邮寄|快递", normalized):
                reply = "当前仅提供电子绘本，请只回复页数继续下单。"
                wecom.send_text(external_user_id, reply, open_kfid)
                db.add_chat_message(user_id, "wecom", session_id, "assistant", reply)
                return {"state": state, "reply": reply}
            edition = "electronic"
            price = get_book_price(pages, edition=edition)
            draft = dict(context.get("collected_info") or {})
            draft["edition"] = edition
            draft["chat_history"] = [
                {"role": item["role"], "content": item["content"]}
                for item in db.get_chat_history("wecom", session_id)
            ]
            order_id = books.create_pending_order(
                "wecom",
                external_user_id,
                pages,
                edition=edition,
                draft=draft,
                metadata={"open_kfid": open_kfid},
            )
            order = db.get_order(order_id)
            client_ip = request.remote_addr if has_request_context() else "127.0.0.1"
            payment = payments.create_h5_payment(order, client_ip or "127.0.0.1")
            context.update({"order_id": order_id, "payment_url": payment.payment_url})
            db.update_chat_session("wecom", session_id, state="pending_payment", context=context)
            reply = f"已确认{pages}页电子绘本，价格{price.amount_cents / 100:.2f}元。页数支付后不能修改，请点击支付：{payment.payment_url}"
            wecom.send_text(external_user_id, reply, open_kfid)
            db.add_chat_message(user_id, "wecom", session_id, "assistant", reply)
            return {"state": "pending_payment", "reply": reply, "order_id": order_id}

        if state == "pending_payment":
            if "再做一本" in normalized or "新做一本" in normalized:
                db.update_chat_session("wecom", session_id, state="collecting", context={})
            else:
                reply = f"订单正在等待支付，请使用之前的链接完成支付：{context.get('payment_url', '')}"
                wecom.send_text(external_user_id, reply, open_kfid)
                db.add_chat_message(user_id, "wecom", session_id, "assistant", reply)
                return {"state": state, "reply": reply}

        history = db.get_chat_history("wecom", session_id)
        result = chat_agent.chat_with_history(
            session_id,
            history,
            content,
            allow_photo_upload=False,
            photo_count=0,
        )
        reply = result["response"]
        collected = result.get("collected_info") or {}
        context["collected_info"] = collected
        context["can_generate"] = bool(result.get("can_generate"))
        next_state = "awaiting_page_count" if result.get("can_generate") else "collecting"
        if next_state == "awaiting_page_count":
            reply += "\n\n请选择电子绘本页数：12页、20页、32页，或输入33至50页。32页以上每增加1页加1元。"
        db.update_chat_session("wecom", session_id, state=next_state, context=context)
        db.add_chat_message(user_id, "wecom", session_id, "assistant", reply)
        wecom.send_text(external_user_id, reply, open_kfid)
        return {"state": next_state, "reply": reply, "collected_info": collected}

    def process_synced_messages(callback_token: str = "") -> None:
        try:
            cursor = ""
            while True:
                payload = wecom.sync_messages(cursor=cursor, token=callback_token)
                for message in payload.get("msg_list", []):
                    if message.get("origin") != 3 or message.get("msgtype") != "text":
                        continue
                    process_customer_text(
                        message.get("external_userid", ""),
                        (message.get("text") or {}).get("content", ""),
                        external_message_id=message.get("msgid", ""),
                        open_kfid=message.get("open_kfid", ""),
                    )
                cursor = payload.get("next_cursor", "")
                if not payload.get("has_more"):
                    break
        except Exception:
            import logging

            logging.getLogger(__name__).exception("同步企业微信客服消息失败")

    def parse_xml(data: Any) -> Dict[str, str]:
        # 企业微信回调是外部输入，走 defusedxml 防实体扩展 DoS
        return parse_xml_to_dict(data)

    @bp.get("/api/prices")
    def prices():
        return jsonify({"success": True, "prices": list_book_prices()})

    @bp.route("/api/wecom/callback", methods=["GET", "POST"])
    def wecom_callback():
        if MOCK_WECOM:
            if request.method == "GET":
                return request.args.get("echostr", "mock-wecom-ok")
            supplied = request.headers.get("X-Internal-Token") or request.args.get("token", "")
            if not INTERNAL_WEB_TOKEN or not hmac.compare_digest(supplied, INTERNAL_WEB_TOKEN):
                return jsonify({"success": False, "error": "internal token required"}), 403
            payload = request.get_json(silent=True) or {}
            result = process_customer_text(
                payload.get("external_user_id", ""),
                payload.get("content", ""),
                external_message_id=payload.get("message_id", f"mock-{uuid.uuid4().hex}"),
                open_kfid=payload.get("open_kfid", ""),
            )
            return jsonify({"success": True, **result})

        crypto = WeComCallbackCrypto(WECOM_TOKEN, WECOM_ENCODING_AES_KEY, WECOM_CORP_ID)
        signature = request.args.get("msg_signature", "")
        timestamp = request.args.get("timestamp", "")
        nonce = request.args.get("nonce", "")
        if request.method == "GET":
            echo = crypto.verify_and_decrypt(signature, timestamp, nonce, request.args.get("echostr", ""))
            return echo
        outer = parse_xml(request.data)
        plain_xml = crypto.verify_and_decrypt(signature, timestamp, nonce, outer.get("Encrypt", ""))
        event = parse_xml(plain_xml)
        if event.get("Event") == "kf_msg_or_event":
            threading.Thread(target=process_synced_messages, args=(event.get("Token", ""),), daemon=True).start()
        return "success"

    @bp.post("/api/wecom/mock/message")
    @internal_required
    def mock_wecom_message():
        if not MOCK_WECOM:
            return jsonify({"success": False, "error": "MOCK_WECOM is disabled"}), 403
        payload = request.get_json(silent=True) or {}
        external_user_id = str(payload.get("external_user_id", "mock-user")).strip()
        content = str(payload.get("content", "")).strip()
        if not content:
            return jsonify({"success": False, "error": "content required"}), 400
        result = process_customer_text(external_user_id, content)
        return jsonify({"success": True, **result})

    @bp.post("/api/payments/wechat/notify")
    def wechat_pay_notify():
        try:
            # Mock 模式回调不验签，必须携带内部令牌，避免任意人伪造支付成功回调。
            if MOCK_WECHAT_PAY:
                supplied = request.headers.get("X-Internal-Token") or request.args.get("token", "")
                if not INTERNAL_WEB_TOKEN or not hmac.compare_digest(supplied or "", INTERNAL_WEB_TOKEN):
                    return jsonify({"code": "FAIL", "message": "internal token required"}), 403
            parsed = payments.parse_callback(dict(request.headers), request.get_data())
            transaction = parsed.get("transaction", parsed)
            order = db.get_order_by_no(transaction.get("out_trade_no", ""))
            if not order:
                return jsonify({"code": "FAIL", "message": "订单不存在"}), 404
            # 金额必须存在且一致：字段缺失一律判失败，不再以订单金额兜底放行。
            amount_total = (transaction.get("amount") or {}).get("total")
            if amount_total is None or int(amount_total) != int(order["amount_cents"]):
                raise ValueError("支付回调金额缺失或与订单金额不一致")
            if not MOCK_WECHAT_PAY and transaction.get("mchid") != WECHAT_PAY_MCH_ID:
                raise ValueError("支付回调商户号不匹配")
            # trade_state 必须显式为 SUCCESS：缺失或其他状态都不标记已付。
            if transaction.get("trade_state") != "SUCCESS":
                return "", 204
            # 以交易号作为幂等键，使查单补偿与异步回调不会重复发放权益。
            event_id = transaction.get("transaction_id") or parsed.get("event_id") or uuid.uuid4().hex
            books.mark_order_paid(order["id"], transaction.get("transaction_id", ""))
            inserted = db.record_payment_event("wechat_pay", event_id, "TRANSACTION.SUCCESS", parsed, order["id"], True)
            if inserted:
                fulfill_paid_order(db.get_order(order["id"]))
            return "", 204
        except Exception as exc:
            # 回调失败必须留痕，便于区分验签、解密、订单校验和发放异常；不记录支付报文或密钥。
            logger.exception("微信支付回调处理失败 path=%s", request.path)
            return jsonify({"code": "FAIL", "message": str(exc)}), 400

    @bp.post("/api/payments/alipay/notify")
    def alipay_pay_notify():
        """支付宝异步通知是到账的唯一权威来源；必须返回纯文本 success。"""
        if not ALIPAY_ENABLED:
            return Response("failure", status=404, mimetype="text/plain")
        try:
            notification = alipay.parse_notification(request.form.to_dict(flat=True))
            order = db.get_order_by_no(notification.order_no)
            if not order:
                raise ValueError("订单不存在")
            if order.get("provider") != "alipay":
                raise ValueError("订单支付渠道不匹配")

            expected_amount = Decimal(int(order["amount_cents"])) / Decimal(100)
            if notification.total_amount != expected_amount:
                raise ValueError("支付宝通知金额与订单金额不一致")

            # 未支付状态也确认收悉，但绝不改变订单；后续成功通知仍会正常处理。
            if notification.trade_status not in {"TRADE_SUCCESS", "TRADE_FINISHED"}:
                return Response("success", status=200, mimetype="text/plain")

            books.mark_order_paid(order["id"], notification.trade_no)
            inserted = db.record_payment_event(
                "alipay",
                notification.trade_no,
                notification.trade_status,
                notification.raw,
                order["id"],
                True,
            )
            if inserted:
                fulfill_paid_order(db.get_order(order["id"]))
            return Response("success", status=200, mimetype="text/plain")
        except (PermissionError, ValueError, InvalidOperation, RuntimeError) as exc:
            logger.warning("支付宝异步通知拒绝：%s", exc)
            return Response("failure", status=400, mimetype="text/plain")
        except Exception:
            logger.exception("支付宝异步通知处理异常")
            return Response("failure", status=500, mimetype="text/plain")

    @bp.get("/api/payments/alipay/return")
    def alipay_pay_return():
        """同步跳回仅改善用户体验，不在这里把订单标记为已付款。"""
        if not ALIPAY_ENABLED:
            return "支付宝支付未启用", 404
        try:
            order_no = alipay.verify_return(request.args.to_dict(flat=True))
            order = db.get_order_by_no(order_no)
            if not order or order.get("provider") != "alipay":
                raise ValueError("订单不存在或支付渠道不匹配")
            query = urlencode(
                {
                    "pay": "done",
                    "provider": "alipay",
                    "order_no": order_no,
                }
            )
            return redirect(f"/?{query}")
        except (PermissionError, ValueError, RuntimeError) as exc:
            logger.warning("支付宝同步返回拒绝：%s", exc)
            return "支付宝返回参数校验失败，请从“我的订单”查看支付状态", 400


    def _validate_paypal_checkout(
        order: Dict[str, Any], checkout: Dict[str, Any], capture_id: str = ""
    ) -> str:
        """校验 PayPal 返回的订单、金额和 capture，防止错单发放权益。"""
        if str(checkout.get("status") or "").upper() != "COMPLETED":
            raise ValueError("PayPal checkout order is not completed")
        unit = (checkout.get("purchase_units") or [{}])[0]
        order_no = str(unit.get("custom_id") or unit.get("reference_id") or "").strip()
        if order_no != str(order.get("order_no") or ""):
            raise ValueError("PayPal merchant order does not match")
        metadata = order.get("metadata") or {}
        paypal_order_id = str(metadata.get("paypal_order_id") or "").strip()
        if str(checkout.get("id") or "") != paypal_order_id:
            raise ValueError("PayPal checkout order does not match stored order")
        amount = unit.get("amount") or {}
        if (
            str(order.get("currency") or "").upper() != "USD"
            or str(amount.get("currency_code") or "").upper() != "USD"
            or Decimal(str(amount.get("value") or "")) != Decimal(int(order["amount_cents"])) / Decimal(100)
        ):
            raise ValueError("PayPal amount or currency does not match the USD order")
        if capture_id:
            return capture_id
        captures = (((unit.get("payments") or {}).get("captures") or [{}])[0])
        capture_id = str(captures.get("id") or "").strip()
        if not capture_id:
            raise ValueError("PayPal checkout has no capture ID")
        return capture_id

    def _capture_paypal_order(order: Dict[str, Any]) -> str:
        metadata = order.get("metadata") or {}
        paypal_order_id = str(metadata.get("paypal_order_id") or "").strip()
        if not paypal_order_id:
            raise ValueError("订单缺少 PayPal order ID")
        checkout = paypal.capture_checkout_order(paypal_order_id)
        return _validate_paypal_checkout(order, checkout)

    @bp.post("/api/payments/paypal/webhook")
    def paypal_webhook():
        """Verify each PayPal webhook remotely before accepting a completed capture."""
        if not PAYPAL_ENABLED:
            return "", 404
        try:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                raise ValueError("PayPal webhook payload must be a JSON object")
            event = paypal.verify_webhook(dict(request.headers), payload)
            if event.event_type != "PAYMENT.CAPTURE.COMPLETED":
                return "", 204

            capture = event.resource
            paypal_order_id = str(
                ((capture.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id") or ""
            ).strip()
            capture_id = str(capture.get("id") or "").strip()
            if not paypal_order_id or not capture_id:
                raise ValueError("PayPal capture lacks an order or capture ID")
            checkout = paypal.get_checkout_order(paypal_order_id)
            unit = (checkout.get("purchase_units") or [{}])[0]
            order_no = str(unit.get("custom_id") or unit.get("reference_id") or "").strip()
            order = db.get_order_by_no(order_no)
            if not order or order.get("provider") != "paypal":
                raise ValueError("PayPal merchant order does not match")
            _validate_paypal_checkout(order, checkout, capture_id)

            books.mark_order_paid(order["id"], capture_id)
            inserted = db.record_payment_event(
                "paypal", event.event_id, event.event_type, event.raw, order["id"], True
            )
            if inserted:
                fulfill_paid_order(db.get_order(order["id"]))
            return "", 204
        except (PermissionError, ValueError, InvalidOperation, RuntimeError) as exc:
            logger.warning("PayPal webhook rejected: %s", exc)
            return jsonify({"error": "webhook rejected"}), 400
        except Exception:
            logger.exception("PayPal webhook processing failed")
            return jsonify({"error": "webhook processing failed"}), 500

    def _paypal_return_redirect(cancelled: bool):
        order_no = str(request.args.get("order_no") or "").strip()
        token = str(request.args.get("token") or "").strip()
        order = db.get_order_by_no(order_no)
        if not order or order.get("provider") != "paypal":
            return "PayPal order not found", 404
        expected = str((order.get("metadata") or {}).get("paypal_order_id") or "")
        if not token or not hmac.compare_digest(expected, token):
            return "PayPal return could not be verified", 400

        if not cancelled:
            try:
                paid_states = {"paid", "submitted", "generating", "completed", "shipped"}
                if order.get("status") not in paid_states and not order.get("paid_at"):
                    capture_id = _capture_paypal_order(order)
                    books.mark_order_paid(order["id"], capture_id)
                # This also retries a previous payment whose webhook could not fulfill it.
                fulfill_paid_order(db.get_order(order["id"]))
            except (PermissionError, ValueError, InvalidOperation, RuntimeError) as exc:
                logger.warning("PayPal return pending for order %s: %s", order_no, exc)
                return redirect("/?" + urlencode({
                    "pay": "pending",
                    "provider": "paypal",
                    "order_no": order_no,
                }))

        return redirect("/?" + urlencode({
            "pay": "cancelled" if cancelled else "done",
            "provider": "paypal",
            "order_no": order_no,
        }))
    @bp.get("/api/payments/paypal/return")
    def paypal_pay_return():
        """PayPal return completes capture immediately; webhook remains a duplicate-safe fallback."""
        return _paypal_return_redirect(False)

    @bp.get("/api/payments/paypal/cancel")
    def paypal_pay_cancel():
        return _paypal_return_redirect(True)
    @bp.route("/pay/mock/<order_no>", methods=["GET", "POST"])
    def mock_pay(order_no: str):
        if not MOCK_WECHAT_PAY:
            return "模拟支付未启用", 404
        order = db.get_order_by_no(order_no)
        if not order:
            return "订单不存在", 404
        if request.method == "POST":
            # Mock payment state changes stay internal even in a local stack.
            supplied = request.headers.get("X-Internal-Token") or request.form.get("internal_token", "")
            if not INTERNAL_WEB_TOKEN or not hmac.compare_digest(supplied, INTERNAL_WEB_TOKEN):
                return jsonify({"success": False, "error": "internal token required"}), 403
            books.mark_order_paid(order["id"], f"mock-{uuid.uuid4().hex[:16]}")
            paid_order = db.get_order(order["id"])
            send_confirmation_link(paid_order)
            return redirect(
                url_for(
                    "production.confirm_order",
                    order_no=order_no,
                    token=order_token(order_no),
                )
            )
        return render_template("mock_pay.html", order=order)

    @bp.route("/order/<order_no>/confirm", methods=["GET", "POST"])
    def confirm_order(order_no: str):
        token = request.args.get("token") or request.form.get("token", "")
        if not valid_order_token(order_no, token):
            return "确认链接无效或已过期", 403
        order = db.get_order_by_no(order_no)
        if not order:
            return "订单不存在", 404
        if order["status"] not in {
            "paid",
            "submitted",
            "generating",
            "completed",
            "shipped",
            "needs_manual_review",
        }:
            return "订单尚未支付", 402

        if request.method == "GET":
            task = db.get_book_task_by_order(order["id"])
            return render_template("order_confirm.html", order=order, draft=order.get("draft") or {}, task=task, token=token)

        existing_task = db.get_book_task_by_order(order["id"])
        if existing_task:
            return jsonify({"success": True, "task_id": existing_task["task_id"], "reused": True})

        draft = dict(order.get("draft") or {})
        for field in ORDER_FIELDS:
            draft[field] = request.form.get(field, "").strip()
        if not draft.get("child_name") or not draft.get("child_age"):
            return jsonify({"success": False, "error": "请填写孩子姓名和年龄"}), 400
        draft["book_title"] = draft.get("book_title") or f"{draft['child_name']}的绘本"
        if len(draft["book_title"]) > 60:
            return jsonify({"success": False, "error": "绘本名称不能超过60个字"}), 400

        files = [item for item in request.files.getlist("photos") if item and item.filename]
        if len(files) > 2:
            return jsonify({"success": False, "error": "最多上传2张照片"}), 400
        if files and request.form.get("guardian_consent") != "yes":
            return jsonify({"success": False, "error": "上传儿童照片前必须由监护人确认授权"}), 400

        upload_dir = os.path.join(DATA_DIR, "order_uploads", order_no)
        os.makedirs(upload_dir, exist_ok=True)
        photo_paths = []
        for index, uploaded in enumerate(files):
            ext = uploaded.filename.rsplit(".", 1)[1].lower() if "." in uploaded.filename else ""
            if ext not in ALLOWED_EXTENSIONS:
                return jsonify({"success": False, "error": f"不支持的图片格式：{ext}"}), 400
            target = os.path.join(upload_dir, f"{index}_{uuid.uuid4().hex[:8]}.{ext}")
            uploaded.save(target)
            try:
                with Image.open(target) as image:
                    image.verify()
            except Exception:
                os.remove(target)
                return jsonify({"success": False, "error": "上传文件不是有效图片"}), 400
            review = moderation.review(target)
            if not review.allowed:
                os.remove(target)
                return jsonify({"success": False, "error": review.reason}), 400
            photo_paths.append(target)

        draft["photo_paths"] = photo_paths
        draft["guardian_consent"] = bool(files)
        metadata = order.get("metadata") or {}
        prepared = books.prepare_paid_generation(
            metadata.get("source", "wecom"),
            metadata.get("external_user_id", ""),
            order["id"],
            draft,
        )
        details = queue.enqueue(prepared.task_id)
        download_url = books.create_download_url(prepared.task_id)
        status_url = download_url.replace(f"/d/{prepared.task_id}", f"/public/tasks/{prepared.task_id}")
        if metadata.get("external_user_id"):
            wecom.send_text(
                metadata["external_user_id"],
                f"信息已提交，前面还有{details['queue_position']}本，预计等待约{max(1, details['estimated_wait_seconds'] // 60)}分钟。我们正在处理，请不用着急。",
                metadata.get("open_kfid", ""),
            )
        return jsonify({"success": True, "task_id": prepared.task_id, "status_url": status_url, **details})

    @bp.get("/public/tasks/<task_id>")
    def public_task_status(task_id: str):
        token = request.args.get("token", "")
        if not books.validate_download_token(task_id, token):
            return jsonify({"success": False, "error": "invalid token"}), 403
        task = db.get_book_task(task_id)
        if not task:
            return jsonify({"success": False, "error": "task not found"}), 404
        status_path = os.path.join(DATA_DIR, "output", "tasks", f"{task_id}.json")
        if os.path.isfile(status_path):
            try:
                with open(status_path, "r", encoding="utf-8") as source:
                    task.update(json.load(source))
            except (OSError, ValueError):
                pass
        if task["status"] == "queued":
            task.update(books.queue_details(task_id))
        return jsonify({"success": True, "task": task})

    @bp.get("/d/<task_id>")
    def public_download(task_id: str):
        token = request.args.get("token", "")
        if not books.validate_download_token(task_id, token):
            return "下载链接无效或已过期", 403
        task = db.get_book_task(task_id)
        if not task or task.get("status") != "done":
            return "绘本尚未生成完成", 404
        pdf_path = task.get("output_pdf_path", "")
        if not pdf_path or not os.path.isfile(pdf_path):
            return "PDF文件不存在", 404
        return send_file(pdf_path, as_attachment=True, download_name=os.path.basename(pdf_path), mimetype="application/pdf")

    @bp.get("/print/d/<task_id>")
    def public_print_download(task_id: str):
        token = request.args.get("token", "")
        if not books.validate_download_token(task_id, token, file_type="print"):
            return "下载链接无效或已过期", 403
        task = db.get_book_task(task_id)
        pdf_path = (task or {}).get("print_pdf_path", "")
        if not task or task.get("status") != "done" or not pdf_path or not os.path.isfile(pdf_path):
            return "印厂版 PDF 尚未生成完成", 404
        return send_file(pdf_path, as_attachment=True, download_name=os.path.basename(pdf_path), mimetype="application/pdf")

    @bp.route("/account/delete", methods=["GET", "POST"])
    def delete_account():
        token = request.args.get("token") or request.form.get("token", "")
        try:
            payload = serializer.loads(token, salt="account-delete", max_age=24 * 3600)
            user_id = int(payload["user_id"])
        except Exception:
            return "注销链接无效或已过期", 403
        if request.method == "POST":
            file_paths = db.anonymize_user(user_id)
            data_root = os.path.abspath(DATA_DIR)
            for file_path in file_paths:
                candidate = os.path.abspath(file_path)
                try:
                    if os.path.commonpath([data_root, candidate]) == data_root and os.path.isfile(candidate):
                        os.remove(candidate)
                except (OSError, ValueError):
                    pass
            return "账号身份和孩子资料已删除。已完成订单及财务记录将按合规要求保留。"
        return render_template("account_delete.html", token=token)

    @bp.get("/internal/admin")
    @admin_required
    def admin_home():
        """后台功能入口；具体业务页面独立承载，避免单页堆叠。"""
        return render_template("admin_home.html")

    @bp.get("/internal/admin/operations-dashboard")
    @admin_required
    def admin_operations_dashboard():
        """Show aggregate revenue and service metrics without customer PII."""
        return render_template("admin_operations_dashboard.html", dashboard=db.get_admin_dashboard())

    @bp.get("/internal/admin/operations-dashboard/detail")
    @admin_required
    def admin_operations_dashboard_detail():
        """Drill into one dashboard metric without exposing child-content data."""
        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page = 1
        try:
            detail = db.get_admin_dashboard_detail(request.args.get("metric", ""), page=page)
        except ValueError as exc:
            return str(exc), 400
        return render_template("admin_operations_detail.html", **detail)

    @bp.get("/internal/admin/customers")
    @admin_required
    def admin_customers():
        """List privacy-minimised customer aggregates for daily operations."""
        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page = 1
        customer_page = db.list_admin_customers(
            page=page,
            sort=request.args.get("sort", "spend"),
            query=request.args.get("q", ""),
            query_type=request.args.get("query_type", "default"),
        )
        return render_template("admin_customers.html", **customer_page)

    @bp.get("/internal/admin/orders")
    @admin_required
    def admin_orders():
        selected_date = request.args.get("date", "").strip()
        selected_order_id = request.args.get("order_id", "").strip()
        selected_view = request.args.get("view", "").strip().lower()
        if selected_view not in {"", "physical"}:
            selected_view = ""
        pending_orders = []
        processed_orders = []
        date_error = ""

        def is_processed(order):
            if order.get("status") == "cancelled":
                return True
            if order.get("edition") == "physical":
                # 纸质订单在发货后完成；兼容印厂直接标记为已完成的历史数据。
                return (
                    order.get("status") == "shipped"
                    or order.get("factory_status") in {"shipped", "completed"}
                )
            task = order.get("task")
            return bool(task and task.get("status") == "done")

        if selected_view == "physical":
            paid_on = None
            if selected_date:
                try:
                    paid_on = date.fromisoformat(selected_date)
                except ValueError:
                    date_error = "日期格式不正确，请使用 YYYY-MM-DD。"
            if not date_error:
                for order in db.list_paid_orders_with_tasks(500, paid_on=paid_on):
                    if order.get("edition") != "physical":
                        continue
                    (processed_orders if is_processed(order) else pending_orders).append(order)
        elif selected_order_id:
            try:
                order_id = int(selected_order_id)
            except ValueError:
                date_error = "订单 ID 必须是数字。"
            else:
                order = db.get_order(order_id)
                if not order:
                    date_error = "未找到该订单。"
                else:
                    order["task"] = db.get_book_task_by_order(order_id)
                    (processed_orders if is_processed(order) else pending_orders).append(order)
        elif selected_date:
            try:
                paid_on = date.fromisoformat(selected_date)
            except ValueError:
                date_error = "日期格式不正确，请使用 YYYY-MM-DD。"
            else:
                for order in db.list_paid_orders_with_tasks(500, paid_on=paid_on):
                    (processed_orders if is_processed(order) else pending_orders).append(order)
        return render_template(
            "admin_orders.html",
            pending_orders=pending_orders,
            processed_orders=processed_orders,
            selected_date=selected_date,
            selected_order_id=selected_order_id,
            selected_view=selected_view,
            date_error=date_error,
            alerts=db.list_admin_alerts("", 50),
        )

    @bp.get("/internal/admin/voice-clone")
    @admin_required
    def admin_voice_clone():
        return render_template("admin_voice_clone.html")

    @bp.get("/internal/admin/print-shops")
    @admin_required
    def admin_print_shops():
        return render_template("admin_print_shops.html")

    @bp.get("/internal/admin/user-benefits")
    @admin_required
    def admin_user_benefits():
        return render_template("admin_user_benefits.html")

    @bp.get("/internal/admin/users")
    @admin_required
    def admin_users():
        return render_template("admin_users.html")

    @bp.get("/internal/admin/tutorials")
    @admin_required
    def admin_tutorials():
        return render_template("admin_tutorials.html")

    @bp.post("/internal/admin/orders/<int:order_id>/retry")
    @admin_required
    def admin_retry(order_id: int):
        order = db.get_order(order_id)
        if order and order.get("edition") != "electronic":
            return jsonify({"success": False, "error": "Only digital storybooks are available."}), 410
        task = db.get_book_task_by_order(order_id)
        if not task:
            return jsonify({"success": False, "error": "订单没有生成任务"}), 404
        db.update_order(order_id, status="submitted")
        db.update_book_task(task["task_id"], status="retrying", progress=0, step="retrying", attempt_count=0, error_message="")
        details = queue.enqueue(task["task_id"], recovery=True)
        return jsonify({"success": True, "task_id": task["task_id"], **details})

    @bp.post("/internal/admin/orders/<int:order_id>/pending-refund")
    @admin_required
    def admin_pending_refund(order_id: int):
        order = db.get_order(order_id)
        if not order:
            return jsonify({"success": False, "error": "订单不存在"}), 404
        task = db.get_book_task_by_order(order_id)
        if task:
            # Persist cancellation before removing the queue job, so a worker
            # that has just started also observes the terminal state.
            db.update_book_task(
                task["task_id"],
                status="cancelled",
                progress=0,
                step="pending_refund",
                error_message="Order marked pending refund",
            )
        db.update_order(order_id, status="pending_refund")
        if task:
            queue.cancel(task["task_id"])
        db.create_admin_alert(
            "refund_pending",
            "订单已标记为待退款；真实退款接口待商户配置完成后接入。",
            order_id=order_id,
            user_id=order["user_id"],
            severity="warning",
        )
        return jsonify({"success": True, "order_id": order_id, "status": "pending_refund"})
    @bp.post("/internal/admin/orders/<int:order_id>/cancel")
    @admin_required
    def admin_cancel(order_id: int):
        order = db.get_order(order_id)
        if not order:
            return jsonify({"success": False, "error": u"订单不存在"}), 404
        task = db.get_book_task_by_order(order_id)
        if task:
            db.update_book_task(
                task["task_id"],
                status="cancelled",
                progress=0,
                step="cancelled",
                error_message="Admin cancelled",
            )
        db.update_order(order_id, status="cancelled")
        if task:
            queue.cancel(task["task_id"])
        db.create_admin_alert(
            "order_cancelled",
            u"管理员已终止该订单的运行。",
            order_id=order_id,
            user_id=order["user_id"],
            severity="info",
        )
        return jsonify({"success": True, "order_id": order_id, "status": "cancelled"})


    @bp.get("/internal/admin/orders/<int:order_id>/download")
    @admin_required
    def admin_download(order_id: int):
        task = db.get_book_task_by_order(order_id)
        if not task or task.get("status") != "done":
            return "该订单没有可下载的PDF", 404
        pdf_path = task.get("output_pdf_path", "")
        if not pdf_path or not os.path.isfile(pdf_path):
            return "PDF文件不存在", 404
        return send_file(pdf_path, as_attachment=True, download_name=os.path.basename(pdf_path), mimetype="application/pdf")

    @bp.get("/api/users/<int:user_id>/membership")
    @admin_required
    def membership_info(user_id: int):
        return jsonify({"success": True, **entitlements.get_for_user(user_id)})

    return bp
