# app.py
# ============================================
# Web 服务入口 - 聊天界面
# ============================================

import sys
import os
import json
import time
import threading
import uuid
import re
import hmac
import hashlib
import shutil
import secrets
import mimetypes
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote, urlencode

import requests
from flask import Flask, Response, request, send_file, send_from_directory, render_template, jsonify, make_response, stream_with_context, redirect
from flask import session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import SERVER_HOST, SERVER_PORT, OUTPUT_DIR, LOG_LEVEL, LOG_FORMAT, SECRET_KEY, UPLOAD_DIR, ALLOWED_EXTENSIONS, MAX_CONTENT_LENGTH, DATA_DIR, BASE_DIR, FRONTEND_DIR, ADMIN_USERNAME, ADMIN_PASSWORD, INTERNAL_WEB_TOKEN, INTERNAL_TEST_ACCOUNTS, GLOBAL_FREE_BETA, MOCK_WECHAT_PAY, WECHAT_PAY_ENABLED, WECHAT_PAY_MCH_ID, ENABLE_TEST_GENERATION, IS_PRODUCTION, CUSTOMER_SERVICE_URL, ASR_MAX_AUDIO_BYTES, ASR_MAX_AUDIO_SECONDS, MOCK_ASR, CLONE_MAX_AUDIO_BYTES, VOICE_CLONE_RECORDING_TEXT, VOLCANO_CLONE_DEMO_TEXT, CLONE_MAX_WAIT_HOURS, ENABLE_VOICE_CLONE, LEGAL_ENTITY_NAME, PRIVACY_CONTACT_EMAIL, LEGAL_POLICY_VERSION, RATE_LIMIT_DEFAULT_PER_MINUTE, RATE_LIMIT_AUTH_PER_15_MINUTES, RATE_LIMIT_SMS_PER_HOUR, RATE_LIMIT_CHAT_PER_HOUR, RATE_LIMIT_VOICE_PER_MINUTE, RATE_LIMIT_READER_MEDIA_PER_MINUTE, RATE_LIMIT_UPLOAD_PER_HOUR, READER_MEDIA_BANDWIDTH_BYTES_PER_SECOND, TRUSTED_PROXY_COUNT, SMS_CODE_TTL_SECONDS, PUBLIC_BASE_URL, WECHAT_WEB_APP_ID, WECHAT_WEB_APP_SECRET, WECHAT_WEB_JSAPI_ENABLED, WECHAT_WEB_OAUTH_DOMAINS, WECHAT_WEB_OAUTH_CALLBACK_DOMAIN, SESSION_COOKIE_DOMAIN
from config import ALIPAY_ENABLED, MOCK_ALIPAY_PAY, PAYPAL_ENABLED, BRAND_NAME, LEGAL_ENTITY_ADDRESS
from api.miniapp import create_miniapp_blueprint
from chat import ChatAgent
from core import AppDatabase, ReaderMediaBandwidthScheduler
from core import (
    AdminNotificationService,
    FeedbackNotificationService,
    FulfillmentNotificationService,
    SHIPPING_DRAW_OPTIONS,
    ShippingQuoteError,
    ShippingService,
    customer_shipping_quote,
    validate_print_shop,
)
from book import BookGenerationService, BookNarrationService, BookReaderError, BookReaderService
from book.creation_contract import normalize_creation_story_fields
from book.education import (
    EducationSafetyError,
    fallback_page_recommendation,
    normalize_education_config,
    review_education_draft,
)
from core import PhotoModerationService
from core import BookRetentionService, GenerationQueue, TaskRecoveryMonitor, HealthChecker, JsonLogFormatter, OperationsMonitor, PrivacyRetentionMonitor, PrivacyRetentionService, RequestMetrics, RequestRateLimiter
from core.redaction import RedactingFormatter, redact_exception
from core.time_utils import format_china_datetime, utc_now
from payment import (
    AlipayService,
    WeChatPayService,
    get_book_price,
    get_membership_plan,
    is_membership_product,
    list_book_prices,
    list_membership_plans,
    membership_price_for_user,
    VOICE_CLONE_BASE_CENTS,
    VOICE_CLONE_USD_BASE_CENTS,
    VOICE_CLONE_PRODUCT_CODE,
    SVIP_CLONE_DISCOUNT_OPTIONS,
    is_voice_clone_product,
    voice_clone_offer,
)
from payment import PayPalService
from payment.payment_service import PaymentLink
from explain import (
    DEFAULT_VOICE,
    AsrError,
    AsrService,
    CloneError,
    TtsService,
    VoiceCloneQueue,
    VoiceClonePurchaseMonitor,
    VoiceCloneService,
    is_valid_voice,
    list_voices,
    resolve_voice,
)
from api.production_api import create_production_blueprint
from api.factory_api import create_factory_blueprint
from user import (
    EntitlementService,
    get_cloned_voice,
    get_explain_voice,
    is_vip_level,
    read_profile,
    save_cloned_voice,
    save_explain_voice,
    with_demo_url,
)
from user.sms_service import PhoneVerificationService, SmsError
from user.email_service import EmailError, EmailVerificationService
from user.password_policy import PASSWORD_POLICY_MESSAGE, password_meets_policy

# 创建 Flask 应用
app = Flask(
    __name__,
    template_folder=os.path.join(FRONTEND_DIR, "templates"),
    static_folder=os.path.join(FRONTEND_DIR, "static"),
)
app.config['SECRET_KEY'] = SECRET_KEY
app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH
app.config['SESSION_COOKIE_NAME'] = 'kidbookai_session_v2'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = IS_PRODUCTION
if SESSION_COOKIE_DOMAIN:
    app.config['SESSION_COOKIE_DOMAIN'] = SESSION_COOKIE_DOMAIN
if TRUSTED_PROXY_COUNT:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUSTED_PROXY_COUNT, x_proto=TRUSTED_PROXY_COUNT)
app.jinja_env.filters["china_datetime"] = format_china_datetime
shipping_draw_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="web-shipping-draw")
voice_clone_discount_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="web-voice-clone-discount")
wechat_web_oauth_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="web-wechat-oauth")

_CSRF_HEADER = "X-CSRF-Token"
_CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
_CSRF_PROTECTED_PREFIXES = ("/api/web/", "/api/chat/", "/api/admin/", "/internal/admin/", "/factory/")


def _csrf_token() -> str:
    """Return the browser-session CSRF token used by rendered web pages."""
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def _csrf_protection_required() -> bool:
    return (
        request.method not in _CSRF_SAFE_METHODS
        and request.path.startswith(_CSRF_PROTECTED_PREFIXES)
    )


@app.before_request
def _guard_csrf():
    """Protect session-authenticated web writes without affecting external callbacks."""
    if not _csrf_protection_required():
        return None
    expected = session.get("csrf_token", "")
    supplied = request.headers.get(_CSRF_HEADER, "")
    if expected and supplied and hmac.compare_digest(expected, supplied):
        return None
    return jsonify({"success": False, "error": "CSRF 验证失败，请刷新页面后重试。"}), 403


app.jinja_env.globals["csrf_token"] = _csrf_token
_RETIRED_PRINT_FEATURE_PREFIXES = (
    "/api/web/shipping/",
    "/api/web/user/addresses",
    "/api/miniapp/shipping/",
    "/api/miniapp/addresses",
    "/api/admin/config/print",
    "/api/admin/print-shops",
    "/internal/admin/print-shops",
    "/factory/",
    "/legal/shipping",
)


@app.before_request
def _retire_printed_book_features():
    """Keep legacy records while disabling printed-book operations."""
    path = request.path
    retired_order_action = re.fullmatch(
        r"/api/admin/orders/\d+/(?:print-shop|tracking)", path
    )
    if path.startswith(_RETIRED_PRINT_FEATURE_PREFIXES) or retired_order_action:
        return jsonify({"success": False, "error": "Only digital storybooks are available."}), 410
    return None



_BRAND_LOGO_HTML = """
<a class="brand-corner-logo" href="https://samoyeai.com" aria-label="访问萨摩智能官网">
  <img src="/static/images/samoyeai-logo-transparent-v3.png?v=20260812-3" alt="萨摩智能">
</a>
<style>
  .brand-corner-logo{position:fixed;top:128px;left:max(24px,calc(50% - 870px));z-index:1000;display:block;width:140px;height:140px;opacity:.5;transition:opacity .2s ease,transform .2s ease}
  .brand-corner-logo:hover,.brand-corner-logo:focus-visible{opacity:.8;transform:scale(1.04)}
  .brand-corner-logo img{display:block;width:100%;height:100%;object-fit:contain}
  @media (max-width:640px){.brand-corner-logo{top:84px;left:12px;width:72px;height:72px}}
</style>
"""


@app.after_request
def _add_brand_corner_logo(response):
    """Add the clickable brand logo to every server-rendered HTML page."""
    if response.mimetype != "text/html" or response.direct_passthrough:
        return response

    page = response.get_data(as_text=True)
    if "brand-corner-logo" in page:
        return response
    page, count = re.subn(r"</body\\s*>", _BRAND_LOGO_HTML + "</body>", page, count=1, flags=re.IGNORECASE)
    if count:
        response.set_data(page)
    return response

# 配置
import logging
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
if LOG_FORMAT == "json":
    for _handler in logging.getLogger().handlers:
        _handler.setFormatter(JsonLogFormatter())
else:
    for _handler in logging.getLogger().handlers:
        _handler.setFormatter(RedactingFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')))
logger = logging.getLogger(__name__)
SVIP_TECH_SUPPORT_EMAIL = "488995771@qq.com"
WEB_FLOWER_PACK_USD_CENTS = max(
    1, int(os.environ.get("PRICE_USD_FLOWER_PACK_CENTS", "10"))
)

# 初始化 ChatAgent
chat_agent = ChatAgent()
app_db = AppDatabase()


def _is_internal_test_account(user_id: int) -> bool:
    """判断账号 ID 是否属于配置中的内测账号。"""
    account_id = app_db.get_user_account_id(int(user_id))
    return str(account_id).strip() in INTERNAL_TEST_ACCOUNTS
book_service = BookGenerationService(app_db)
fulfillment_notifications = FulfillmentNotificationService(app_db)
admin_notifications = AdminNotificationService(app_db)
feedback_notifications = FeedbackNotificationService()
photo_moderation = PhotoModerationService()
web_payments = WeChatPayService(app_db)
alipay_payments = AlipayService(app_db)
paypal_payments = PayPalService()
entitlement_service = EntitlementService(app_db)
book_retention_service = BookRetentionService(app_db)
shipping_service = ShippingService(app_db)
phone_verification_service = PhoneVerificationService()
email_verification_service = EmailVerificationService()
app_db.init_db()
rate_limiter = RequestRateLimiter()
request_metrics = RequestMetrics()
health_checker = HealthChecker(app_db)
operations_monitor = OperationsMonitor(
    app_db, health_checker, alert_callback=admin_notifications.operational_health_changed
)
privacy_retention_service = PrivacyRetentionService(app_db)
privacy_retention_monitor = PrivacyRetentionMonitor(privacy_retention_service)
_runtime_monitor_lock = threading.Lock()
_runtime_monitors_started = False


def start_runtime_monitors() -> None:
    """Start background monitors for this web process exactly once."""
    global _runtime_monitors_started
    with _runtime_monitor_lock:
        if _runtime_monitors_started:
            return
        task_recovery_monitor.start()
        operations_monitor.start()
        privacy_retention_monitor.start()
        _runtime_monitors_started = True


def start_privacy_retention_monitor() -> None:
    """Start privacy cleanup in Gunicorn workers with leader failover."""
    privacy_retention_monitor.start()


def stop_runtime_monitors() -> None:
    """Stop web-process monitors during a graceful server shutdown."""
    global _runtime_monitors_started
    with _runtime_monitor_lock:
        if not _runtime_monitors_started:
            return
        task_recovery_monitor.stop()
        operations_monitor.stop()
        privacy_retention_monitor.stop()
        _runtime_monitors_started = False

# Persist a lightweight logged-in presence heartbeat at most once per minute
# per web worker. This supports aggregate operations metrics without recording
# page paths, customer content, or anonymous visitors.
_activity_heartbeat_lock = threading.Lock()
_activity_heartbeat_at = {}

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _is_safe_id(value: str) -> bool:
    return bool(value and SAFE_ID_RE.fullmatch(value))


def _remember_web_chat_session(session_id: str) -> None:
    """Keep browser-scoped authorization for opaque chat-photo preview URLs."""
    known = list(session.get("web_chat_session_ids", []))
    if session_id not in known:
        known.append(session_id)
    session["web_chat_session_ids"] = known[-8:]


def _has_web_chat_session_access(session_id: str) -> bool:
    return session_id in set(session.get("web_chat_session_ids", []))


def _review_creation_content(fields: dict, source: str):
    """Return a response for unsafe creation text, otherwise ``None``."""
    review = chat_agent.review_draft_content(fields, source=source)
    if review.get("allowed"):
        return None
    status = 503 if review.get("risk_level") == "unavailable" else 422
    return jsonify({
        "success": False,
        "error": review.get("reason") or "内容需要调整后再试。",
        "risk_level": review.get("risk_level", "medium"),
        "category": review.get("category", "other"),
    }), status


def _review_web_education_order(education: dict, child: dict | None) -> tuple[dict, dict, str]:
    """Run the shared AI Academy safety gate before creating a web order."""
    try:
        result = review_education_draft(education, child, chat_agent.review_draft_content)
    except EducationSafetyError as exc:
        logger.warning(
            "education safety rejected channel=web reference_id=%s",
            exc.reference_id or "none",
        )
        raise
    logger.info("education safety approved channel=web reference_id=%s", result[2])
    return result



def _record_child_photo_consent() -> None:
    """将监护人确认留存在当前会话，供上传审计与后续生成流程核验。"""
    session["child_photo_consent"] = {
        "version": LEGAL_POLICY_VERSION,
        "accepted_at": utc_now().isoformat(),
    }


def _client_ip() -> str:
    """Return the client address after an explicitly trusted proxy chain.

    ProxyFix rewrites ``remote_addr`` only when TRUSTED_PROXY_COUNT is set;
    accepting X-Forwarded-For directly would let a caller spoof this field.
    """
    return request.remote_addr or "127.0.0.1"



def _create_paypal_payment(order):
    """Create an authoritative USD PayPal Checkout order and retain its ID."""
    if str(order.get("currency") or "").upper() != "USD":
        raise ValueError("海外网页订单必须以 USD 创建")
    link = paypal_payments.create_checkout_order(order)
    metadata = dict(order.get("metadata") or {})
    metadata["paypal_order_id"] = (link.params or {}).get("paypal_order_id", "")
    metadata["payment_provider"] = "paypal"
    app_db.update_order(order["id"], metadata=metadata)
    return link

def _create_alipay_payment(order):
    """Choose Alipay's WAP product only for mobile browser requests."""
    user_agent = (request.headers.get("User-Agent") or "").lower()
    is_mobile = any(token in user_agent for token in ("android", "iphone", "ipod", "windows phone"))
    if is_mobile:
        return alipay_payments.create_wap_payment(order)
    return alipay_payments.create_web_payment(order)


def _is_wechat_browser() -> bool:
    """判断当前网页是否在微信内置浏览器中打开。"""
    return "micromessenger" in (request.headers.get("User-Agent") or "").lower()


def _wechat_web_request_host() -> str:
    """Return the current host only when it is explicitly allowed for OAuth."""
    host = (request.host or "").split(":", 1)[0].lower().rstrip(".")
    allowed_hosts = set(WECHAT_WEB_OAUTH_DOMAINS)
    allowed_hosts.add(WECHAT_WEB_OAUTH_CALLBACK_DOMAIN)
    return host if host in allowed_hosts else ""


def _wechat_web_origin(host: str) -> str:
    """Build the public HTTPS origin without relying on proxy headers."""
    return f"https://{host}"


def _wechat_web_oauth_url(order_no: str, user_id: int, host: str) -> str:
    """生成绑定当前登录会话与订单的公众号静默授权地址。"""
    if not WECHAT_WEB_APP_ID or not WECHAT_WEB_APP_SECRET:
        raise RuntimeError("网页端微信支付缺少 WECHAT_WEB_APP_ID 或 WECHAT_WEB_APP_SECRET")
    state = wechat_web_oauth_serializer.dumps({
        "order_no": order_no,
        "user_id": int(user_id),
        "host": host,
    })
    callback_url = (
        f"{_wechat_web_origin(WECHAT_WEB_OAUTH_CALLBACK_DOMAIN)}"
        "/api/web/wechat/oauth/callback"
    )
    query = urlencode({
        "appid": WECHAT_WEB_APP_ID,
        "redirect_uri": callback_url,
        "response_type": "code",
        "scope": "snsapi_base",
        "state": state,
    })
    return f"https://open.weixin.qq.com/connect/oauth2/authorize?{query}#wechat_redirect"


def _create_web_wechat_payment(order):
    """微信网页支付：微信内走公众号 JSAPI，其他环境保持原 Native/H5 逻辑。"""
    host = _wechat_web_request_host()
    if not WECHAT_WEB_JSAPI_ENABLED or not _is_wechat_browser() or not host:
        return web_payments.create_web_payment(order, payer_client_ip=_client_ip())

    user_id = session.get("web_user_id")
    openid = session.get("wechat_web_openid")
    openid_user_id = session.get("wechat_web_openid_user_id")
    if openid and str(openid_user_id) == str(user_id):
        return web_payments.create_web_payment(order, openid=str(openid))

    return PaymentLink(
        "wechat_pay",
        order["order_no"],
        _wechat_web_oauth_url(order["order_no"], int(user_id), host),
        False,
        600,
        "oauth",
    )


def _reconcile_web_wechat_paid_order(order):
    """回调未及时落库时，严格校验微信查单结果后补记网页订单。"""
    transaction = web_payments.query_order(order["order_no"])
    if transaction.get("trade_state") != "SUCCESS":
        return False
    if transaction.get("out_trade_no") != order["order_no"]:
        raise ValueError("微信查单订单号不匹配")
    amount_total = (transaction.get("amount") or {}).get("total")
    if amount_total is None or int(amount_total) != int(order["amount_cents"]):
        raise ValueError("微信查单金额缺失或与订单金额不一致")
    if transaction.get("mchid") != WECHAT_PAY_MCH_ID:
        raise ValueError("微信查单商户号不匹配")

    transaction_id = str(transaction.get("transaction_id") or "").strip()
    if not transaction_id:
        raise ValueError("微信查单缺少交易号")

    app_db.mark_order_paid(order["id"], transaction_id)
    inserted = app_db.record_payment_event(
        "wechat_pay", transaction_id, "TRANSACTION.SUCCESS.QUERY", transaction, order["id"], True
    )
    if not inserted:
        return True

    product_code = order.get("product_code", "")
    if product_code == "flower_pack_10":
        app_db.grant_paid_flowers(order["id"])
    elif is_membership_product(product_code):
        metadata = order.get("metadata") or {}
        plan = get_membership_plan(
            product_code,
            allow_unavailable_svip=metadata.get("upgrade_from") == "vip",
        )
        app_db.grant_membership(order["user_id"], plan.level, plan.days, plan.period)
    elif is_voice_clone_product(product_code):
        app_db.record_audit_event(
            "payment", "voice_clone_purchased", order.get("user_id"),
            "order", str(order.get("id", "")), {"order_no": order.get("order_no", "")},
        )
    elif product_code == "book_generation":
        app_db.consume_flower_coupon_for_order(order["id"])

    logger.warning(
        "微信支付回调未落库，已通过查单补记 order_no=%s transaction_id=%s",
        order["order_no"], transaction_id,
    )
    return True


def _web_payment_mode(payment_provider: str) -> str:
    """Return the payment mode used to create a web order."""
    if payment_provider == "paypal":
        return "paypal_redirect"
    if payment_provider == "alipay":
        return "alipay"
    host = _wechat_web_request_host()
    if (
        WECHAT_WEB_JSAPI_ENABLED
        and _is_wechat_browser()
        and host in set(WECHAT_WEB_OAUTH_DOMAINS)
    ):
        return "wechat_jsapi"
    return "wechat_native"


def _payment_payload(link):
    """统一输出网页支付字段，兼容支付宝链接与微信 JSAPI 参数。"""
    payload = {
        "method": link.method,
        "url": link.payment_url,
        "expires_in_seconds": link.expires_in_seconds,
    }
    params = getattr(link, "params", None)
    if params is not None:
        payload["params"] = params
    return payload


def _request_limit_rule(path: str):
    """Return (scope, limit, period) for sensitive/cost-bearing endpoints."""
    if path in {"/api/web/login", "/api/web/register", "/api/web/password/reset", "/api/web/email/login", "/api/web/email/register", "/api/web/email/password/reset", "/api/web/email/send-code", "/api/miniapp/login"}:
        return "auth", RATE_LIMIT_AUTH_PER_15_MINUTES, 15 * 60
    if path == "/api/web/phone/send-code":
        return "sms", RATE_LIMIT_SMS_PER_HOUR, 60 * 60
    if path in {"/api/chat", "/api/chat/confirm", "/api/web/tutorial/ask"}:
        return "chat", RATE_LIMIT_CHAT_PER_HOUR, 60 * 60
    if request.method != "GET" and (
        path in {"/api/web/asr", "/api/miniapp/asr"}
        or path.endswith("/narration")
        or path.endswith("/voice-clone")
    ):
        return "voice", RATE_LIMIT_VOICE_PER_MINUTE, 60
    # 阅读器会在打开时预加载后续页面；使用独立额度，避免这些受保护的图片
    # 请求挤占普通接口额度而让用户在正常翻页时遇到 429。
    if request.method == "GET" and re.fullmatch(r"/api/web/books/[^/]+/pages/\\d+", path):
        return "reader_media", RATE_LIMIT_READER_MEDIA_PER_MINUTE, 60
    if path in {"/api/web/upload", "/api/chat/upload", "/api/web/avatar"} or "/children/" in path and path.endswith("/photos"):
        return "upload", RATE_LIMIT_UPLOAD_PER_HOUR, 60 * 60
    if path.endswith("/feedback"):
        return "feedback", 5, 60 * 60
    return "default", RATE_LIMIT_DEFAULT_PER_MINUTE, 60


def _request_limit_identity() -> str:
    user_id = session.get("web_user_id")
    if user_id:
        return f"web-user:{user_id}"
    # A bearer token is a credential; store only a digest in the limiter.
    bearer = request.headers.get("Authorization", "")
    if bearer.startswith("Bearer "):
        digest = hashlib.sha256(bearer[7:].encode("utf-8")).hexdigest()[:24]
        return f"token:{digest}"
    return f"ip:{request.remote_addr or 'unknown'}"


@app.before_request
def _record_logged_in_activity():
    """Refresh the aggregate customer-presence signal for authenticated web users."""
    if request.path == "/health" or request.endpoint == "static":
        return None
    try:
        user_id = int(session.get("web_user_id", 0))
    except (TypeError, ValueError):
        return None
    if user_id <= 0:
        return None
    now = time.monotonic()
    with _activity_heartbeat_lock:
        previous = _activity_heartbeat_at.get(user_id, 0.0)
        if now - previous < 60:
            return None
        _activity_heartbeat_at[user_id] = now
        if len(_activity_heartbeat_at) > 20_000:
            _activity_heartbeat_at.clear()
            _activity_heartbeat_at[user_id] = now
    try:
        app_db.touch_user_activity(user_id)
    except Exception:
        logger.warning("user activity heartbeat failed", exc_info=True)
    return None


@app.before_request
def _guard_request_rate():
    if request.path == "/health" or request.endpoint == "static":
        return None
    scope, limit, window = _request_limit_rule(request.path)
    identity = _request_limit_identity()
    result = rate_limiter.check(scope, identity, limit, window)
    if result.allowed:
        return None
    # One audit event per client/scope/hour prevents an attack from growing the
    # audit table while retaining an actionable trace for operations.
    audit = rate_limiter.check(f"audit-{scope}", identity, 1, 60 * 60)
    if audit.allowed:
        try:
            app_db.record_audit_event(
                "security", "rate_limit_blocked", subject_type="endpoint",
                subject_id=request.path, details={"scope": scope},
            )
        except Exception:
            logger.warning("rate-limit audit write failed", exc_info=True)
    detail = f"{scope} 请求在 {window} 秒内超过 {limit} 次限制"
    response = jsonify({
        "success": False,
        "error": f"请求过于频繁：{detail}，请 {result.retry_after} 秒后再试",
        # 内测期直接说明触发原因，便于用户反馈和运营排查；不暴露身份或内部状态。
        "rate_limit": {"scope": scope, "limit": limit, "window_seconds": window},
        "reason": detail,
        "retry_after": result.retry_after,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(result.retry_after)
    return response


@app.before_request
def _start_request_timing():
    request.environ["kidbook.request_started_at"] = time.perf_counter()


@app.after_request
def _record_request_metrics(response):
    started = request.environ.get("kidbook.request_started_at")
    if started is not None:
        request_metrics.record_request(
            request.url_rule.rule if request.url_rule else "unmatched",
            request.method,
            response.status_code,
            (time.perf_counter() - started) * 1000,
        )
    # Versioned frontend assets are immutable.  Keep private child media on its
    # dedicated authenticated endpoints; never apply this policy to them.
    if request.endpoint == "static" and request.args.get("v"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


@app.teardown_request
def _close_request_uploads(_error=None):
    """Release Werkzeug temporary upload streams promptly on Windows."""
    for storage in request.files.values():
        try:
            storage.close()
        except OSError:
            pass


def _safe_dir_name(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (value or "").strip())
    cleaned = cleaned.strip(" ._")
    return (cleaned or fallback)[:50]


def _safe_join(base_dir: str, *parts: str) -> str:
    base_abs = os.path.abspath(base_dir)
    target_abs = os.path.abspath(os.path.join(base_abs, *parts))
    if os.path.commonpath([base_abs, target_abs]) != base_abs:
        raise ValueError("非法路径")
    return target_abs


def _user_explain_voice(user_id: int) -> str:
    """取用户讲解音色。规则与小程序端共用，见 user/voice_profile.py。"""
    return get_explain_voice(app_db, entitlement_service, user_id)


def _verify_image_file(path: str) -> bool:
    """校验文件确实是图片，而不是改了扩展名的任意二进制。

    仅靠 filename 的后缀无法阻止伪装上传，这里用 Pillow 解析文件头。
    """
    try:
        from PIL import Image
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception as exc:
        logger.warning("上传文件不是有效图片 path=%s: %s", path, exc)
        return False


def _web_child_avatar_source_paths(photo_paths: list) -> list:
    """只接受当前网页创作会话保存的照片，避免把任意服务器文件交给图像服务。"""
    chat_upload_root = os.path.abspath(os.path.join(DATA_DIR, "chat_uploads"))
    valid_paths = []
    for raw_path in photo_paths[:2]:
        if not isinstance(raw_path, str) or not raw_path:
            continue
        path = os.path.abspath(raw_path)
        try:
            is_chat_upload = os.path.commonpath([chat_upload_root, path]) == chat_upload_root
        except ValueError:
            is_chat_upload = False
        if is_chat_upload and os.path.isfile(path) and _verify_image_file(path):
            valid_paths.append(path)
        elif raw_path:
            logger.warning("忽略非网页会话照片 path=%s", raw_path)
    return valid_paths


def _remove_managed_child_avatar(path: str) -> None:
    """仅移除本服务生成的旧卡通形象，绝不按数据库中的任意路径删除文件。"""
    if not path:
        return
    avatar_root = os.path.abspath(os.path.join(DATA_DIR, "child_avatars"))
    target = os.path.abspath(path)
    try:
        is_managed_avatar = os.path.commonpath([avatar_root, target]) == avatar_root
    except ValueError:
        is_managed_avatar = False
    if is_managed_avatar and os.path.isfile(target):
        try:
            os.remove(target)
        except OSError:
            logger.warning("清理旧孩子卡通形象失败 path=%s", target, exc_info=True)


def _save_web_child_cartoon_avatar(
    user_id: int,
    child_id: int,
    chat_session_id: str,
    photo_paths: list,
) -> str:
    """将网页创作照片转成可复用的孩子卡通形象。

    原照片继续仅作为当前绘本输入保留；孩子档案中只保存卡通图路径和来源元数据，
    这样网页和小程序均可安全地复用同一个角色形象。
    """
    source_paths = _web_child_avatar_source_paths(photo_paths)
    if not source_paths:
        return ""

    child = app_db.get_child_for_user(child_id, user_id)
    if not child:
        return ""
    try:
        profile = json.loads(child.get("profile_json") or "{}")
    except (TypeError, ValueError):
        profile = {}
    if not isinstance(profile, dict):
        profile = {}

    current_avatar = str(profile.get("cartoon_avatar_path", ""))
    source = profile.get("avatar_source") or {}
    if (
        source.get("kind") == "web_creation_photo"
        and source.get("chat_session_id") == chat_session_id
        and current_avatar
        and os.path.isfile(current_avatar)
    ):
        return current_avatar

    def clarity_score(path: str) -> int:
        try:
            from PIL import Image
            with Image.open(path) as image:
                width, height = image.size
            return width * height
        except Exception:
            return os.path.getsize(path)

    selected = max(source_paths, key=clarity_score)
    work_dir = _safe_join(
        DATA_DIR,
        "child_avatar_generation",
        str(user_id),
        str(child_id),
        uuid.uuid4().hex,
    )
    avatar_path = ""
    try:
        from book.image_agent import ImageAgent

        agent = ImageAgent(ref_image_paths=[selected], temp_dir=work_dir)
        candidates = [
            path for path in agent.ref_image_paths
            if os.path.abspath(path) != os.path.abspath(selected) and os.path.isfile(path)
        ]
        if not candidates:
            # 测试模式或图片服务短暂不可用时，绝不把原照片伪装成卡通头像保存。
            return ""

        avatar_dir = _safe_join(DATA_DIR, "child_avatars", str(user_id), str(child_id))
        os.makedirs(avatar_dir, exist_ok=True)
        avatar_path = _safe_join(avatar_dir, f"{uuid.uuid4().hex}.png")
        # 统一转换为 PNG，保证小程序头像接口的 MIME 类型与文件内容一致。
        from PIL import Image
        with Image.open(candidates[0]) as image:
            image.convert("RGBA").save(avatar_path, "PNG")

        profile["cartoon_avatar_path"] = avatar_path
        profile["avatar_status"] = "approved"
        profile["avatar_source"] = {
            "kind": "web_creation_photo",
            "chat_session_id": chat_session_id,
            "photo_count": len(source_paths),
            "moderated": True,
            "updated_at": int(time.time()),
        }
        app_db.update_child(child_id, profile=profile)
        if current_avatar and current_avatar != avatar_path:
            _remove_managed_child_avatar(current_avatar)
        return avatar_path
    except Exception:
        logger.exception(
            "网页创作照片的孩子卡通形象生成失败 user_id=%s child_id=%s",
            user_id,
            child_id,
        )
        if avatar_path:
            _remove_managed_child_avatar(avatar_path)
        return ""
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _is_safe_download_filename(filename: str) -> bool:
    return (
        bool(filename)
        and filename == os.path.basename(filename)
        and filename.lower().endswith(".pdf")
        and "\x00" not in filename
    )


def _admin_api_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        auth = request.authorization
        valid = bool(
            auth
            and hmac.compare_digest(auth.username or "", ADMIN_USERNAME)
            and hmac.compare_digest(auth.password or "", ADMIN_PASSWORD)
        )
        if not valid:
            return jsonify({"success": False, "error": "admin auth required"}), 401, {
                "WWW-Authenticate": 'Basic realm="KidBookAI Internal"'
            }
        return func(*args, **kwargs)

    return wrapper


def _internal_required(func):
    """内部/联调接口鉴权：要求 X-Internal-Token 头或 token 参数匹配 INTERNAL_WEB_TOKEN。"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-Internal-Token") or request.args.get("token", "")
        if not INTERNAL_WEB_TOKEN or not hmac.compare_digest(token or "", INTERNAL_WEB_TOKEN):
            return jsonify({"success": False, "error": "internal token required"}), 403
        return func(*args, **kwargs)

    return wrapper


def _test_generation_required(func):
    """遗留的免费生成接口：必须开启 ENABLE_TEST_GENERATION 且携带内部令牌，生产环境默认关闭。"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not ENABLE_TEST_GENERATION or IS_PRODUCTION:
            return jsonify({"success": False, "error": "test generation disabled"}), 404
        token = request.headers.get("X-Internal-Token") or request.args.get("token", "")
        if not INTERNAL_WEB_TOKEN or not hmac.compare_digest(token or "", INTERNAL_WEB_TOKEN):
            return jsonify({"success": False, "error": "internal token required"}), 403
        return func(*args, **kwargs)

    return wrapper


# ============================================
# 任务状态管理
# ============================================

# 状态存储目录
STATUS_DIR = os.path.join(DATA_DIR, "output", "tasks")
os.makedirs(STATUS_DIR, exist_ok=True)

def _task_status_path(task_id: str) -> str:
    if not _is_safe_id(task_id):
        raise ValueError("非法任务ID")
    return os.path.join(STATUS_DIR, f"{task_id}.json")

def _write_task_status(task_id: str, status: dict):
    """写入任务状态到文件"""
    try:
        path = _task_status_path(task_id)
        tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(status, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception as e:
        logger.error(f"任务状态写入失败: {e}")

def _read_task_status(task_id: str) -> dict:
    """读取任务状态"""
    try:
        path = _task_status_path(task_id)
    except ValueError:
        return {"status": "error", "message": "非法任务ID"}
    if not os.path.exists(path):
        return {"status": "not_found", "message": "任务不存在"}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {"status": "error", "message": "状态读取失败"}


generation_queue = GenerationQueue(book_service, _write_task_status)
health_checker.attach_thread_queue(generation_queue)
health_checker.attach_privacy_monitor(privacy_retention_monitor)
task_recovery_monitor = TaskRecoveryMonitor(app_db, generation_queue)
app.register_blueprint(
    create_production_blueprint(app_db, chat_agent, _write_task_status, generation_queue)
)
app.register_blueprint(create_factory_blueprint(app_db, book_service))
tts_service = TtsService()  # mock 与否由 .env 的 MOCK_TTS 决定
asr_service = AsrService()  # 同上，由 MOCK_ASR 决定
clone_service = VoiceCloneService()  # 复刻与合成共用凭证，跟随 MOCK_TTS
clone_queue = VoiceCloneQueue(app_db, clone_service)
voice_clone_purchase_monitor = VoiceClonePurchaseMonitor(
    app_db, clone_queue, admin_notifications, enabled=False
)
book_reader = BookReaderService(app_db)
reader_media_scheduler = ReaderMediaBandwidthScheduler(READER_MEDIA_BANDWIDTH_BYTES_PER_SECOND)
book_narration = BookNarrationService(app_db, tts_service)
book_service.set_narration_service(book_narration)
# 小程序与网页端共用服务实例，保留既有 /api/miniapp/* 接口兼容性。
app.register_blueprint(create_miniapp_blueprint(
    app_db, book_service, tts_service, reader_media_scheduler=reader_media_scheduler,
    chat_agent=chat_agent, asr_service=asr_service, clone_service=clone_service,
    phone_verification_service=phone_verification_service,
))


# ============================================
# 网页聊天路由
# ============================================

def _render_index_page(active_page: str = "home", initial_book_task_id: str = ""):
    """Render one addressable section of the web application."""
    web_session_authenticated = False
    user_id = session.get("web_user_id")
    if user_id:
        user = app_db.get_user(user_id)
        if user:
            profile = _read_profile(user)
            web_session_authenticated = bool(
                profile.get("password_hash") or user.get("phone")
            )
    # 客服入口地址由 .env 的 CUSTOMER_SERVICE_URL 配置，未配置时前端隐藏该按钮
    response = make_response(
        render_template(
            'index.html',
            customer_service_url=CUSTOMER_SERVICE_URL,
            wechat_pay_enabled=WECHAT_PAY_ENABLED,
            alipay_enabled=ALIPAY_ENABLED,
            paypal_enabled=PAYPAL_ENABLED,
            brand_name=BRAND_NAME,
            global_free_beta=GLOBAL_FREE_BETA,
            active_page=active_page,
            initial_book_task_id=initial_book_task_id,
            web_session_authenticated=web_session_authenticated,
            auth_mode=os.environ.get("AUTH_MODE", "email").strip().lower(),
        )
    )
    return response


@app.route('/')
def index():
    """首页 - AI聊天界面"""
    return _render_index_page()


@app.route('/create', methods=['GET'])
def create_page():
    """Serve the book-creation section at its own URL."""
    return _render_index_page("create")


@app.route('/books', methods=['GET'])
def books_page():
    """Serve the personal book library at its own URL."""
    return _render_index_page("books")


@app.route('/community', methods=['GET'])
def community_page():
    """Serve the public community discovery page."""
    return _render_index_page("community")


@app.route('/academy', methods=['GET'])
def academy_page():
    """Serve the AI Academy at an addressable URL."""
    return _render_index_page("academy")


@app.route('/api/web/education/recommendation', methods=['GET'])
def web_education_recommendation():
    """Return an advisory page count while keeping the parent's choice authoritative."""
    try:
        knowledge_point = str(request.args.get("knowledge_point", "") or "").strip()
        age_band = str(request.args.get("age_band", "") or "").strip()
        locale = "zh-CN" if request.args.get("locale") == "zh-CN" else "en"
        normalized = normalize_education_config(
            {
                "knowledge_point": knowledge_point,
                "age_band": age_band,
                "language": "en-us",
            }
        )
        recommendation = chat_agent.recommend_education_pages(
            normalized["knowledge_point"], normalized["age_band"], locale
        )
        if recommendation:
            return jsonify(
                {
                    "success": True,
                    "available": True,
                    "recommended_page_count": recommendation["page_count"],
                    "reason": recommendation["reason"],
                }
            )
        page_count, reason = fallback_page_recommendation(
            normalized["knowledge_point"], normalized["age_band"]
        )
        if locale == "zh-CN":
            reason = {
                12: "这个问题适合从一本聚焦的 12 页小故事开始。",
                20: "这个主题适合用 20 页呈现一次完整的发现过程。",
                32: "这个主题适合加入更多观察、比较和思考，建议使用 32 页。",
            }[page_count]
        return jsonify(
            {
                "success": True,
                "available": False,
                "recommended_page_count": page_count,
                "reason": reason,
            }
        )
    except EducationSafetyError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        logger.warning("AI Academy page recommendation unavailable", exc_info=True)
        return jsonify(
            {
                "success": True,
                "available": False,
                "recommended_page_count": 12,
                "reason": "A focused 12-page story is a good starting point for this question.",
            }
        )



@app.route('/orders', methods=['GET'])
def orders_page():
    """Serve the order section at its own URL."""
    return _render_index_page("orders")


@app.route('/tutorials', methods=['GET'])
def tutorials_page():
    """Serve the operation tutorials at their own URL."""
    return _render_index_page("tutorial")


@app.route('/books/<task_id>', methods=['GET'])
def book_detail_page(task_id):
    """Open one completed book in the original reader at an addressable URL."""
    _, error = _current_web_book(task_id)
    if error:
        return error
    return _render_index_page("books", task_id)


@app.route('/legal/<document>', methods=['GET'])
def legal_document(document):
    documents = {
        "privacy": "Privacy Policy",
        "agreement": "Terms of Service",
        "children": "Children Privacy Rules",
        "data-rights": "Data Deletion and Account Closure",
        "refunds": "Refund Policy",
        "contact": "Contact Us",
        "shipping": "Shipping Information",
    }
    title = documents.get(document)
    if not title:
        return "Page not found", 404
    return render_template(
        "legal.html",
        document=document,
        title=title,
        entity_name=LEGAL_ENTITY_NAME,
        entity_address=LEGAL_ENTITY_ADDRESS,
        brand_name=BRAND_NAME,
        contact_email=PRIVACY_CONTACT_EMAIL,
        policy_version=LEGAL_POLICY_VERSION,
    )


@app.route('/api/chat', methods=['POST'])
def api_chat():
    """聊天API - 接收用户消息，返回AI回复"""
    try:
        data = request.get_json(silent=True) or {}
        session_id = data.get('session_id', '')
        user_message = data.get('message', '').strip()
        
        if not user_message:
            return jsonify({"success": False, "error": "请输入消息"}), 400
        blocked = _review_creation_content({"message": user_message}, source="chat")
        if blocked:
            return blocked
        
        if not session_id:
            session_id = str(uuid.uuid4())
        elif not _is_safe_id(session_id):
            return jsonify({"success": False, "error": "非法会话ID"}), 400
        _remember_web_chat_session(session_id)
        
        result = chat_agent.chat(session_id, user_message)
        
        return jsonify({
            "success": True,
            "session_id": result["session_id"],
            "response": result["response"],
            "photo_count": result.get("photo_count", 0),
            "can_generate": result["can_generate"],
            "collected_info": result.get("collected_info", {}),
            "photos": chat_agent.get_photo_references(result["session_id"]),
        })
    
    except Exception as e:
        logger.error(f"聊天API出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/chat/session', methods=['POST'])
def api_create_session():
    """创建新会话"""
    try:
        session_id = str(uuid.uuid4())
        _remember_web_chat_session(session_id)
        result = chat_agent.chat(session_id, "你好")
        return jsonify({
            "success": True,
            "session_id": session_id,
            "response": result["response"],
            "photo_count": result.get("photo_count", 0),
            "can_generate": result["can_generate"],
            "collected_info": result.get("collected_info", {}),
            "photos": chat_agent.get_photo_references(session_id),
        })
    except Exception as e:
        logger.error(f"创建会话出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/chat/upload', methods=['POST'])
def api_chat_upload():
    """聊天界面图片上传（支持多张）"""
    try:
        session_id = request.form.get('session_id', '')
        if not session_id:
            return jsonify({"success": False, "error": "会话ID不能为空"}), 400
        if not _is_safe_id(session_id):
            return jsonify({"success": False, "error": "非法会话ID"}), 400
        # 填表页会先在浏览器生成会话 ID；上传成功后必须授权该会话，预览接口才能读取照片。
        _remember_web_chat_session(session_id)
        
        files = request.files.getlist('files')
        if not files or len(files) == 0:
            return jsonify({"success": False, "error": "请选择图片"}), 400
        if len(files) > 2:
            return jsonify({"success": False, "error": "最多只能上传2张照片"}), 400
        if len(chat_agent.get_photo_references(session_id)) + len(files) > 2:
            return jsonify({"success": False, "error": "最多只能上传2张照片"}), 400
        if request.form.get("guardian_consent") != "yes":
            return jsonify({"success": False, "error": "上传儿童照片前必须确认监护人授权"}), 400
        _record_child_photo_consent()
        
        session_upload_dir = _safe_join(DATA_DIR, "chat_uploads", session_id)
        os.makedirs(session_upload_dir, exist_ok=True)
        
        uploaded_count = 0
        for file in files:
            if not file or not file.filename:
                continue
            
            ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else ''
            if ext not in ALLOWED_EXTENSIONS:
                continue
            
            safe_name = f"{int(time.time())}_{uploaded_count}_{uuid.uuid4().hex[:8]}.{ext}"
            file_path = _safe_join(session_upload_dir, safe_name)
            file.save(file_path)
            if not _verify_image_file(file_path):
                os.remove(file_path)
                return jsonify({"success": False, "error": "上传文件不是有效图片"}), 400
            review = photo_moderation.review(file_path)
            if not review.allowed:
                os.remove(file_path)
                return jsonify({"success": False, "error": review.reason}), 400
            
            chat_agent.add_photo(session_id, file_path)
            uploaded_count += 1
        
        if uploaded_count == 0:
            return jsonify({"success": False, "error": "没有有效的图片文件"}), 400
        
        message = request.form.get('message', '')
        if message:
            result = chat_agent.chat(session_id, message)
        else:
            result = chat_agent.chat(session_id, f"我上传了{uploaded_count}张照片，希望绘本主角能像照片里的孩子")
        
        return jsonify({
            "success": True,
            "session_id": session_id,
            "response": result["response"],
            "photo_count": result.get("photo_count", 0),
            "can_generate": result["can_generate"],
            "collected_info": result.get("collected_info", {}),
            "photos": chat_agent.get_photo_references(session_id),
        })
    
    except Exception as e:
        logger.error(f"图片上传出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/chat/image/<session_id>/<filename>')
def api_chat_image(session_id, filename):
    """获取聊天上传的图片"""
    try:
        if not _is_safe_id(session_id):
            return "非法会话ID", 400
        if not _has_web_chat_session_access(session_id):
            return "无权访问图片", 403
        ext = filename.rsplit('.', 1)[1].lower() if '.' in filename else ''
        if filename != os.path.basename(filename) or ext not in ALLOWED_EXTENSIONS:
            return "非法文件名", 400

        session_upload_dir = _safe_join(DATA_DIR, "chat_uploads", session_id)
        file_path = _safe_join(session_upload_dir, filename)
        if not os.path.exists(file_path):
            return "图片不存在", 404
        return send_from_directory(
            session_upload_dir,
            filename,
            as_attachment=False
        )
    except Exception as e:
        logger.error(f"获取图片出错: {e}")
        return "获取图片失败", 500


@app.route('/api/chat/photo/delete', methods=['POST'])
def api_chat_delete_photo():
    """删除填表创作中已上传的照片，避免它参与后续绘本生成。"""
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id", "")).strip()
    photo_id = str(data.get("photo_id", "")).strip()
    if not _is_safe_id(session_id):
        return jsonify({"success": False, "error": "创作草稿无效，请刷新后重试"}), 400
    if photo_id != os.path.basename(photo_id) or not re.fullmatch(r"[A-Za-z0-9._-]{1,180}", photo_id):
        return jsonify({"success": False, "error": "照片标识无效"}), 400
    if not _has_web_chat_session_access(session_id):
        return jsonify({"success": False, "error": "无权修改该创作草稿"}), 403
    if not chat_agent.remove_photo(session_id, photo_id):
        return jsonify({"success": False, "error": "照片不存在或已删除"}), 404
    return jsonify({"success": True, "photos": chat_agent.get_photo_references(session_id)})


@app.route('/api/chat/confirm', methods=['POST'])
@_test_generation_required
def api_chat_confirm():
    """用户确认生成绘本 - 基于完整聊天历史 + 照片路径生成"""
    try:
        data = request.get_json(silent=True) or {}
        session_id = data.get('session_id', '')
        
        if not session_id:
            return jsonify({"success": False, "error": "会话ID不能为空"}), 400
        if not _is_safe_id(session_id):
            return jsonify({"success": False, "error": "非法会话ID"}), 400
        
        # 获取生成上下文：完整聊天历史 + 照片绝对路径 + 提取的姓名年龄
        ctx = chat_agent.get_generation_context(session_id)
        chat_history = ctx["chat_history"]
        photo_paths = ctx["photo_paths"]
        child_name = ctx.get("child_name", "")
        child_age = ctx.get("child_age", "")
        
        if not chat_history:
            return jsonify({"success": False, "error": "会话历史为空，请先聊天"}), 400
        if not ctx.get("can_generate", False):
            return jsonify({"success": False, "error": "请先在聊天中确认开始生成绘本"}), 400
        
        try:
            page_count = int(data.get('page_count', 12))
        except (TypeError, ValueError):
            page_count = 12
        try:
            page_count = get_book_price(page_count).page_count
        except ValueError:
            return jsonify({"success": False, "error": "页数只能选择12、20、32，或33至50页"}), 400

        prepared = book_service.prepare_internal_chat_generation(
            session_id=session_id,
            chat_context=ctx,
            page_count=page_count,
            api_choice=data.get('api_choice', 'ark')
        )
        queue_details = generation_queue.enqueue(prepared.task_id)
        
        return jsonify({
            "success": True,
            "task_id": prepared.task_id,
            "order_id": prepared.order_id,
            "internal_test": True,
            **queue_details,
        })
    
    except Exception as e:
        logger.error("确认生成失败 type=%s", redact_exception(e))
        return jsonify({"success": False, "error": "生成请求暂时失败"}), 500


@app.route('/api/chat/info/<session_id>')
def api_chat_info(session_id):
    """获取会话收集的信息（新架构下仅返回照片数量等基本信息）"""
    try:
        if not _is_safe_id(session_id):
            return jsonify({"success": False, "error": "非法会话ID"}), 400
        # 允许刷新后的填表页继续读取此前上传的照片预览。
        _remember_web_chat_session(session_id)
        info = chat_agent.get_collected_info(session_id)
        return jsonify({"success": True, **info})
    except Exception as e:
        logger.error("获取会话信息失败 type=%s", redact_exception(e))
        return jsonify({"success": False, "error": "会话信息暂时不可用"}), 500


# ============================================
# 原有表单路由（保留兼容）
# ============================================

@app.route('/generate', methods=['POST'])
@_test_generation_required
def generate():
    """接收表单数据和孩子照片，启动异步生成任务（返回JSON给前端AJAX）

    遗留联调接口：不建订单、不排队、不做支付校验，仅在开启 ENABLE_TEST_GENERATION
    且携带内部令牌时可用；生产环境禁用。正式用户入口为企业微信客服流程。
    """
    try:
        child_name = request.form.get('child_name', '').strip()
        child_age = request.form.get('child_age', '').strip()
        gender = request.form.get('gender', '').strip()
        book_title = request.form.get('book_title', '').strip() or f"{child_name}的绘本"
        personality = request.form.get('personality', '').strip()
        interests = request.form.get('interests', '').strip()
        favorite_animal = request.form.get('favorite_animal', '').strip()
        values = request.form.get('values', '').strip()
        scene = request.form.get('scene', '').strip()
        family_members = request.form.get('family_members', '').strip()
        special_wish = request.form.get('special_wish', '').strip()
        other_info = request.form.get('other_info', '').strip()

        if not child_name or not child_age or not gender:
            return jsonify({"success": False, "error": "请填写孩子姓名、年龄和性别"}), 400
        if len(book_title) > 60:
            return jsonify({"success": False, "error": "绘本名称不能超过60个字"}), 400

        # ---- 生成用户子目录 ----
        from datetime import datetime
        timestamp = int(time.time())
        formatted_time = datetime.fromtimestamp(timestamp).strftime("%Y%m%d%H%M")
        safe_child_name = _safe_dir_name(child_name, "child")
        unique_suffix = uuid.uuid4().hex[:8]
        session_id = f"{safe_child_name}-{formatted_time}-{unique_suffix}"
        user_dir = _safe_join(DATA_DIR, session_id)
        user_upload_dir = _safe_join(user_dir, "uploads")
        os.makedirs(user_upload_dir, exist_ok=True)

        # ---- 保存用户上传的照片（支持多张，字段名 child_photos，最多2张）----
        photo_paths = []
        photo_files = request.files.getlist('child_photos')
        # 兼容旧字段名（单张）
        if not photo_files:
            single = request.files.get('child_photo')
            if single and single.filename:
                photo_files = [single]

        # 限制最多2张照片
        if len(photo_files) > 2:
            return jsonify({"success": False, "error": "最多只能上传2张照片"}), 400

        for idx, pf in enumerate(photo_files):
            if not pf or not pf.filename:
                continue
            ext = pf.filename.rsplit('.', 1)[1].lower() if '.' in pf.filename else ''
            if ext not in ALLOWED_EXTENSIONS:
                return jsonify({"success": False, "error": f"不支持的图片格式：{ext}"}), 400
            safe_name = f"{idx}.{ext}"
            p_path = _safe_join(user_upload_dir, safe_name)
            pf.save(p_path)
            # 扩展名可伪造，必须验证真实图片内容
            if not _verify_image_file(p_path):
                os.remove(p_path)
                return jsonify({"success": False, "error": "上传文件不是有效图片"}), 400
            # 儿童照片属敏感内容，所有落盘路径统一过审核
            review = photo_moderation.review(p_path)
            if not review.allowed:
                os.remove(p_path)
                return jsonify({"success": False, "error": review.reason}), 400
            photo_paths.append(p_path)
            logger.info("已保存用户照片(%d/%d): %s", idx + 1, len(photo_files), p_path)

        # 为了保持向后兼容（photo_path 单字符串），同时给新逻辑（列表）
        photo_path = photo_paths[0] if photo_paths else None

        # 生成任务ID并初始化状态
        task_id = f"book_{timestamp}_{unique_suffix}"
        _write_task_status(task_id, {
            "task_id": task_id,
            "status": "starting",
            "progress": 0,
            "step": "正在启动...",
            "child_name": child_name,
            "message": "绘本生成任务已启动",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        })

        # 后台线程生成绘本
        book_params = {
            'book_title': book_title,
            'child_name': child_name,
            'child_age': child_age,
            'gender': gender,
            'personality': personality,
            'interests': interests,
            'favorite_animal': favorite_animal,
            'values': values,
            'scene': scene,
            'family_members': family_members,
            'special_wish': special_wish,
            'other_info': other_info,
            'photo_path': photo_path,        # 兼容旧调用（单张）
            'photo_paths': photo_paths,       # 新逻辑（多张）
            'recent_event': request.form.get('recent_event', '').strip(),
            'mood': request.form.get('mood', '').strip(),
            'upcoming': request.form.get('upcoming', '').strip(),
            'grid_layout': request.form.get('grid_layout', '4x3'),
            'api_choice': request.form.get('api_choice', 'ark')
        }

        def _async_generate():
            try:
                from book.generate_book import generate_book
                pdf_path = generate_book(
                    task_id=task_id,  # 传入task_id以便生成过程写进度
                    **book_params,
                    user_id='web_user'
                )
                if pdf_path and os.path.exists(pdf_path):
                    filename = os.path.basename(pdf_path)
                    _write_task_status(task_id, {
                        "task_id": task_id,
                        "status": "done",
                        "progress": 100,
                        "step": "✅ 生成完成",
                        "child_name": child_name,
                        "filename": filename,
                        "download_url": f"/download/{filename}?token=" + INTERNAL_WEB_TOKEN,
                        "message": "绘本已生成，可以下载啦"
                    })
                else:
                    _write_task_status(task_id, {
                        "task_id": task_id,
                        "status": "failed",
                        "progress": 0,
                        "step": "❌ 生成失败",
                        "child_name": child_name,
                        "message": "绘本生成失败，请检查 API 配置和网络连接"
                    })
            except Exception as e:
                logger.error(f"后台生成失败: {e}")
                import traceback
                traceback.print_exc()
                _write_task_status(task_id, {
                    "task_id": task_id,
                    "status": "failed",
                    "progress": 0,
                    "step": "❌ 出错了",
                    "child_name": child_name,
                    "message": f"生成出错: {str(e)}"
                })

        t = threading.Thread(target=_async_generate, daemon=True)
        t.start()

        return jsonify({"success": True, "task_id": task_id})

    except Exception as e:
        logger.error(f"提交任务出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/status/<task_id>')
def api_status(task_id):
    """查询任务状态（前端轮询用）"""
    return jsonify(_read_task_status(task_id))


@app.route('/api/orders/create', methods=['POST'])
@_internal_required
def api_create_order():
    """Create a pending order. Real payment provider integration comes later.

    内部接口：需内部令牌。正式下单走企业微信客服流程。
    """
    try:
        data = request.get_json(silent=True) or {}
        user_source = data.get("user_source", "wecom")
        external_user_id = data.get("external_user_id", "")
        page_count = int(data.get("page_count", 12))
        edition = str(data.get("edition", "electronic"))
        if edition != "electronic":
            return jsonify({"success": False, "error": "Only digital storybooks are available."}), 400
        binding_type = ""
        if not external_user_id:
            return jsonify({"success": False, "error": "external_user_id required"}), 400
        order_id = book_service.create_pending_order(
            user_source=user_source,
            external_user_id=external_user_id,
            page_count=page_count,
            edition=edition,
            binding_type=binding_type,
            draft=data.get("draft", {}),
            metadata=data.get("metadata", {}),
        )
        order = app_db.get_order(order_id)
        return jsonify({"success": True, "order": order})
    except Exception as e:
        logger.error(f"创建订单失败: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/orders/<int:order_id>/mark-paid', methods=['POST'])
@_internal_required
def api_mark_order_paid(order_id):
    """Internal-only payment callback simulator for integration testing.

    仅用于联调模拟支付：需内部令牌，且只在 MOCK_WECHAT_PAY 开启时可用。
    真实支付必须走 /api/payments/wechat/notify 验签回调，不得通过本接口标记已付。
    """
    if not MOCK_WECHAT_PAY:
        return jsonify({"success": False, "error": "mark-paid disabled outside mock mode"}), 403
    try:
        data = request.get_json(silent=True) or {}
        book_service.mark_order_paid(order_id, provider_trade_no=data.get("provider_trade_no", "internal_paid"))
        return jsonify({"success": True, "order_id": order_id, "status": "paid"})
    except Exception as e:
        logger.error(f"标记订单支付失败: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/book-tasks/start', methods=['POST'])
@_internal_required
def api_start_paid_book_task():
    """Start generation only when the supplied order is paid. 内部接口：需内部令牌。"""
    try:
        data = request.get_json(silent=True) or {}
        order_id = data.get("order_id")
        user_source = data.get("user_source", "wecom")
        external_user_id = data.get("external_user_id", "")
        book_request = data.get("book_request", {})

        if not order_id:
            return jsonify({"success": False, "error": "order_id required"}), 400
        if not external_user_id:
            return jsonify({"success": False, "error": "external_user_id required"}), 400
        if not isinstance(book_request, dict):
            return jsonify({"success": False, "error": "book_request must be an object"}), 400

        prepared = book_service.prepare_paid_generation(
            user_source=user_source,
            external_user_id=external_user_id,
            order_id=int(order_id),
            book_request=book_request,
        )
        queue_details = generation_queue.enqueue(prepared.task_id)
        return jsonify({"success": True, "task_id": prepared.task_id, "order_id": prepared.order_id, **queue_details})
    except PermissionError as e:
        return jsonify({"success": False, "error": str(e)}), 402
    except Exception as e:
        logger.error(f"启动已支付订单生成失败: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


# ============================================
# 下载接口
# ============================================

@app.route('/download/<path:filename>')
@_internal_required
def download_book(filename):
    """下载绘本 PDF（遗留联调接口，需内部令牌）。

    正式下载走签名链接 /d/<task_id>?token=...，按 task 校验归属，避免按文件名枚举他人绘本。
    """
    try:
        # 安全检查：只允许下载 PDF 文件
        if not _is_safe_download_filename(filename):
            return "非法文件类型", 403

        # 首先尝试旧位置
        file_path = _safe_join(OUTPUT_DIR, filename)
        
        # 如果旧位置不存在，搜索用户子目录
        if not os.path.exists(file_path):
            for user_dir_name in os.listdir(DATA_DIR):
                user_dir = os.path.join(DATA_DIR, user_dir_name)
                if os.path.isdir(user_dir):
                    books_dir = _safe_join(user_dir, "books")
                    candidate_path = _safe_join(books_dir, filename)
                    if os.path.exists(candidate_path):
                        file_path = candidate_path
                        break

        if not os.path.exists(file_path):
            return "文件不存在", 404

        return send_from_directory(
            os.path.dirname(file_path),
            filename,
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        logger.error(f"下载文件失败: {e}")
        return "下载失败", 500


def _send_pdf_via_nginx(pdf_path: str, filename: str):
    """让 Nginx 直传数据目录中的 PDF，应用层只负责鉴权。"""
    data_root = os.path.realpath(DATA_DIR)
    absolute_path = os.path.realpath(pdf_path)
    if os.path.commonpath([data_root, absolute_path]) != data_root:
        return "文件路径无效", 403
    relative_path = os.path.relpath(absolute_path, data_root).replace(os.sep, "/")
    response = make_response("")
    response.headers["X-Accel-Redirect"] = "/__kidbook_pdf/" + quote(relative_path, safe="/")
    response.headers["Content-Type"] = "application/pdf"
    response.headers["Content-Length"] = str(os.path.getsize(absolute_path))
    response.headers["Content-Disposition"] = (
        "attachment; filename=book.pdf; filename*=UTF-8''" + quote(filename)
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route('/d/<task_id>')
def download_book_by_task(task_id):
    """Download a generated PDF using a signed task link."""
    try:
        if not _is_safe_id(task_id):
            return "非法任务ID", 403
        token = request.args.get("token", "")
        if not book_service.validate_download_token(task_id, token):
            return "下载链接已失效", 403

        task = app_db.get_book_task(task_id)
        pdf_path = str((task or {}).get("output_pdf_path") or "")
        if not pdf_path or not os.path.isfile(pdf_path):
            pdf_path = book_service.ensure_download_pdf(task_id)
        filename = os.path.basename(pdf_path)
        if not pdf_path or not os.path.isfile(pdf_path) or not _is_safe_download_filename(filename):
            return "文件不存在", 404

        return _send_pdf_via_nginx(pdf_path, filename)
    except Exception as e:
        logger.error(f"签名下载失败: {e}")
        return "下载失败", 500


@app.route('/print/d/<task_id>')
def download_print_book_by_task(task_id):
    """Download the printer-only square PDF using a print-scoped signed link."""
    try:
        if not _is_safe_id(task_id):
            return "非法任务ID", 403
        token = request.args.get("token", "")
        if not book_service.validate_download_token(task_id, token, file_type="print"):
            return "下载链接已失效", 403
        task = app_db.get_book_task(task_id)
        pdf_path = (task or {}).get("print_pdf_path", "")
        filename = os.path.basename(pdf_path)
        if not pdf_path or not os.path.isfile(pdf_path) or not _is_safe_download_filename(filename):
            return "文件不存在", 404
        return _send_pdf_via_nginx(pdf_path, filename)
    except Exception as e:
        logger.error(f"印厂版签名下载失败: {e}")
        return "下载失败", 500


# ============================================
# API 接口（保留原有后台生成）
# ============================================

@app.route('/api/generate', methods=['POST'])
@_test_generation_required
def api_generate():
    """API 接口：后台异步生成绘本（遗留联调接口，需开启 ENABLE_TEST_GENERATION + 内部令牌）"""
    try:
        data = request.get_json(silent=True) or {}
        user_id = data.get('user_id', 'unknown')
        child_name = data.get('child_name', '')
        child_age = data.get('child_age', '')
        gender = data.get('gender', '')

        if not child_name or not child_age:
            return {'error': '缺少必填参数'}, 400

        import threading
        thread = threading.Thread(
            target=_run_background_generation,
            args=(user_id, {
                'name': child_name,
                'age': child_age,
                'gender': gender
            })
        )
        thread.daemon = True
        thread.start()

        return {'status': 'started', 'message': '绘本生成任务已启动，请稍后...', 'user_id': user_id}

    except Exception as e:
        logger.error(f"API 调用失败: {e}")
        return {'error': str(e)}, 500


def _run_background_generation(user_id: str, book_info: dict):
    """后台异步生成绘本（内部函数）"""
    try:
        from book.generate_book import generate_book

        pdf_path = generate_book(
            child_name=book_info['name'],
            child_age=book_info['age'],
            gender=book_info.get('gender', ''),
            user_id=user_id
        )

        if pdf_path:
            filename = os.path.basename(pdf_path)
            logger.info(f"绘本生成成功: {pdf_path}")
            print(f"\n📬 绘本已生成: {filename}")
        else:
            logger.error("绘本生成失败")

    except Exception as e:
        logger.error(f"后台生成失败: {e}")


@app.route('/health')
def health():
    """Readiness check used by Docker/load balancers and manual diagnosis."""
    report = health_checker.check()
    payload = {'service': '绘本生成系统', **report.as_dict()}
    return jsonify(payload), 200 if report.status == "ok" else 503


@app.route('/api/admin/operations', methods=['GET'])
@_admin_api_required
def admin_operations():
    """Protected operational snapshot; it never exposes user or child data."""
    return jsonify({
        "success": True,
        "health": health_checker.check().as_dict(),
        "metrics": request_metrics.snapshot(),
        "open_alerts": app_db.list_admin_alerts("open", 50),
        "recent_privacy_audit": app_db.list_audit_events("privacy", 20),
    })


@app.route('/api/admin/privacy-cleanup', methods=['POST'])
@_admin_api_required
def admin_privacy_cleanup():
    """Allow an authorised operator to run the same scheduled cleanup now."""
    result = privacy_retention_service.run_once()
    return jsonify({"success": True, "cleanup": result})


# ============================================
# 网页版 API（与小程序的 web 端对齐）
# ============================================

import random
_WEB_QUOTES = [
    "愿你今天像小太阳一样，温暖自己也温暖别人 ☀️",
    "每一个认真长大的孩子，都值得被世界温柔以待 🌱",
    "今天也是被爱包围的一天哦 ❤️",
    "你笑起来的样子，是世界上最美的风景 🌸",
    "慢慢来，你已经在发光了 ✨",
    "别怕犯错，每一次尝试都是成长 🦋",
    "你比想象中更勇敢，也比想象中更被爱 💪",
    "今天也要好好吃饭，好好睡觉，好好长大 🌙",
    "你的每一个梦想，都值得被认真对待 🎈",
    "世界很大，但你从不孤单 🌍",
    "今天的你，比昨天更棒了一点 🌟",
    "要像向日葵一样，永远朝着阳光的方向生长 🌻",
    "你是爸爸妈妈的小天使，也是自己的小英雄 🦸",
    "你今天真棒，妈妈为你骄傲 🏆",
    "你的每一次坚持，都会变成未来的礼物 🎁",
]


@app.route('/api/web/init', methods=['POST'])
def web_init():
    """Return the existing web session without creating anonymous visitor users."""
    return jsonify({"success": True, "user_id": session.get('web_user_id')})


@app.route('/api/web/quote', methods=['GET'])
def web_quote():
    return jsonify({"quote": random.choice(_WEB_QUOTES)})


def _tutorial_knowledge_base(modules: list[dict]) -> str:
    """Build a compact, non-personal knowledge base for the tutorial assistant."""
    sections = []
    for module in modules:
        content = module.get("content") or {}
        if not isinstance(content, dict):
            continue
        steps = content.get("steps") if isinstance(content.get("steps"), list) else []
        tips = content.get("tips") if isinstance(content.get("tips"), list) else []
        faqs = content.get("faqs") if isinstance(content.get("faqs"), list) else []
        faq_text = "\n".join(
            f"问：{str(item.get('question', ''))[:160]}\n答：{str(item.get('answer', ''))[:300]}"
            for item in faqs if isinstance(item, dict)
        )
        sections.append(
            f"【{module.get('title', '')}】\n"
            f"简介：{str(content.get('intro', ''))[:700]}\n"
            f"步骤：{'；'.join(str(item)[:400] for item in steps[:12])}\n"
            f"提示：{'；'.join(str(item)[:300] for item in tips[:8])}\n"
            f"常见问题：{faq_text}"
        )
    return "\n\n".join(sections)


@app.route('/api/web/tutorials', methods=['GET'])
def web_tutorials():
    """Return published, structured tutorial modules for the public website."""
    return jsonify({"success": True, "modules": app_db.list_tutorial_modules(published_only=True)})


@app.route('/api/web/tutorial/ask', methods=['POST'])
def web_tutorial_ask():
    """Answer a parent question strictly from the published tutorial knowledge base."""
    data = request.get_json(silent=True) or {}
    question = str(data.get("question") or "").strip()
    if not question:
        return jsonify({"success": False, "error": "请输入想了解的问题"}), 400
    if len(question) > 500:
        return jsonify({"success": False, "error": "问题不能超过 500 个字"}), 400
    context = _tutorial_knowledge_base(app_db.list_tutorial_modules(published_only=True))
    if not context:
        return jsonify({"success": False, "error": "操作教程暂未配置，请稍后再试"}), 503
    try:
        answer = chat_agent.answer_tutorial_question(context, question)
    except Exception:
        logger.exception("操作教程问答失败")
        return jsonify({"success": False, "error": "教程助手暂时无法回答，请稍后再试"}), 503
    return jsonify({"success": True, "answer": answer})


@app.route('/api/admin/tutorials', methods=['GET'])
@_admin_api_required
def admin_list_tutorials():
    """List every tutorial module, including unpublished drafts, for admins."""
    return jsonify({"success": True, "modules": app_db.list_tutorial_modules()})


@app.route('/api/admin/tutorials/<slug>', methods=['PUT'])
@_admin_api_required
def admin_update_tutorial(slug: str):
    """Update one fixed tutorial module from the internal administration page."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", slug):
        return jsonify({"success": False, "error": "教程模块无效"}), 400
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()[:80]
    summary = str(data.get("summary") or "").strip()[:300]
    icon = str(data.get("icon") or "📖").strip()[:16]
    content = data.get("content")
    if not title or not isinstance(content, dict):
        return jsonify({"success": False, "error": "请填写模块名称和教程内容"}), 400
    try:
        sort_order = int(data.get("sort_order", 0))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "排序必须是数字"}), 400
    normalized_content = {
        "intro": str(content.get("intro") or "").strip()[:1200],
        "steps": [str(item).strip()[:500] for item in (content.get("steps") or []) if str(item).strip()][:12],
        "tips": [str(item).strip()[:400] for item in (content.get("tips") or []) if str(item).strip()][:8],
        "faqs": [
            {"question": str(item.get("question") or "").strip()[:200], "answer": str(item.get("answer") or "").strip()[:700]}
            for item in (content.get("faqs") or [])
            if isinstance(item, dict) and str(item.get("question") or "").strip()
        ][:10],
    }
    updated = app_db.update_tutorial_module(
        slug, title=title, summary=summary, icon=icon, content=normalized_content,
        sort_order=sort_order, is_published=bool(data.get("is_published", False)),
    )
    if not updated:
        return jsonify({"success": False, "error": "教程模块不存在"}), 404
    app_db.record_audit_event(
        "admin_tutorial", "tutorial_updated", subject_type="tutorial", subject_id=slug,
        details={"published": bool(updated.get("is_published")), "sort_order": updated.get("sort_order")},
    )
    return jsonify({"success": True, "module": updated})


def _decode_shipping_draw(user_id: int, token: str) -> dict:
    if not token:
        return {}
    try:
        payload = shipping_draw_serializer.loads(token, max_age=1800)
    except (BadSignature, SignatureExpired) as exc:
        raise ShippingQuoteError("运费抽签已失效，请重新抽签") from exc
    if int(payload.get("user_id", 0)) != int(user_id):
        raise ShippingQuoteError("运费抽签无效，请重新抽签")
    level = entitlement_service.get_for_user(user_id).get("level", "normal")
    options = dict(SHIPPING_DRAW_OPTIONS.get(level, ()))
    discount_bps = int(payload.get("discount_bps", -1))
    if payload.get("level") != level or discount_bps not in options:
        raise ShippingQuoteError("运费抽签与当前会员等级不匹配，请重新抽签")
    return {"discount_bps": discount_bps, "label": options[discount_bps]}


def _voice_clone_discount_payload(user_id: int, create: bool = False) -> dict:
    """读取或首抽 SVIP 优惠；签名令牌可重签，抽签结果不可重置。"""
    draw = app_db.get_voice_clone_discount_draw(user_id)
    is_first_draw = False
    if create and not draw:
        discount_bps, _ = random.choice(SVIP_CLONE_DISCOUNT_OPTIONS)
        draw, is_first_draw = app_db.get_or_create_voice_clone_discount_draw(
            user_id, discount_bps
        )
    if not draw:
        return {}
    discount_bps = int(draw["discount_bps"])
    offer = voice_clone_offer("svip", discount_bps, currency="USD")
    token = voice_clone_discount_serializer.dumps({
        "user_id": int(user_id), "level": "svip", "discount_bps": discount_bps,
        "draw_id": int(draw["id"]),
    })
    return {
        "discount_bps": discount_bps,
        "label": offer.discount_label,
        "amount_cents": offer.amount_cents,
        "draw_token": token,
        "expires_in_seconds": 1800,
        "is_first_draw": is_first_draw,
    }


def _voice_clone_purchase_state(user_id: int) -> dict:
    """返回加购资格与已购状态；复刻使用仍要求会员处于有效期。"""
    membership = entitlement_service.get_for_user(user_id)
    level = membership.get("level", "normal")
    eligible = level in {"vip", "svip"}
    purchased = app_db.has_paid_product(user_id, VOICE_CLONE_PRODUCT_CODE)
    state = {
        "level": level,
        "eligible": eligible,
        "purchased": purchased,
        "can_clone": bool(ENABLE_VOICE_CLONE and eligible and purchased),
    }
    if level == "svip" and not purchased:
        state["svip_discount_draw"] = _voice_clone_discount_payload(user_id)
    return state


def _decode_voice_clone_discount(user_id: int, token: str, level: str) -> dict:
    if level != "svip":
        return {}
    if not token:
        raise ValueError("请先抽取 SVIP 专属优惠")
    try:
        payload = voice_clone_discount_serializer.loads(token, max_age=1800)
    except (BadSignature, SignatureExpired) as exc:
        raise ValueError("SVIP 优惠已失效，请重新抽取") from exc
    discount_bps = int(payload.get("discount_bps", -1))
    if (
        int(payload.get("user_id", 0)) != int(user_id)
        or payload.get("level") != "svip"
        or discount_bps not in dict(SVIP_CLONE_DISCOUNT_OPTIONS)
    ):
        raise ValueError("SVIP 优惠无效，请重新抽取")
    saved_draw = app_db.get_voice_clone_discount_draw(user_id)
    if not saved_draw or int(saved_draw["discount_bps"]) != discount_bps:
        raise ValueError("SVIP 优惠与首次抽签结果不一致")
    return {"discount_bps": discount_bps, "label": dict(SVIP_CLONE_DISCOUNT_OPTIONS)[discount_bps]}


@app.route('/api/web/shipping/draw', methods=['POST'])
def web_shipping_draw():
    """抽取本次纸质版订单可用的会员运费折扣。"""
    user_id = session.get("web_user_id")
    if not user_id:
        return jsonify({"success": False, "error": "请先初始化会话"}), 401
    level = entitlement_service.get_for_user(user_id).get("level", "normal")
    options = SHIPPING_DRAW_OPTIONS.get(level)
    if not options:
        return jsonify({"success": False, "error": "当前会员等级暂不可抽取运费折扣"}), 403
    discount_bps, label = random.choice(options)
    token = shipping_draw_serializer.dumps({
        "user_id": int(user_id),
        "level": level,
        "discount_bps": discount_bps,
        "draw_id": uuid.uuid4().hex,
    })
    return jsonify({
        "success": True,
        "membership_level": level,
        "discount_bps": discount_bps,
        "label": label,
        "draw_token": token,
        "expires_in_seconds": 1800,
    })


@app.route('/api/web/shipping/quote', methods=['POST'])
def web_shipping_quote():
    """根据当前用户的地址、套餐和会员等级生成实时运费账单。"""
    user_id = session.get("web_user_id")
    if not user_id:
        return jsonify({"success": False, "error": "请先初始化会话"}), 401
    data = request.get_json(silent=True) or {}
    try:
        page_count = int(data.get("page_count", 12))
        binding_type = str(data.get("binding_type", "") or "").strip().lower()
        if not binding_type:
            raise ValueError("请选择装订方式：无线精装或蝴蝶对裱")
        product_price = get_book_price(page_count, edition="physical", binding_type=binding_type)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "请选择有效的页数和装订方式"}), 400
    address_id = str(data.get("shipping_address_id", "") or "").strip()
    addresses = _profile_addresses(_read_profile(app_db.get_user(user_id)))
    address = next((item for item in addresses if item.get("id") == address_id), None)
    if not address:
        return jsonify({"success": False, "error": "请选择有效的收货地址"}), 400
    try:
        draw = _decode_shipping_draw(user_id, str(data.get("draw_token", "") or "").strip())
        quote = shipping_service.quote(
            user_id=user_id,
            address=address,
            page_count=product_price.page_count,
            product_amount_cents=product_price.amount_cents,
            binding_type=binding_type,
            draw_discount_bps=draw.get("discount_bps"),
            draw_label=draw.get("label", ""),
        )
    except ShippingQuoteError as exc:
        return jsonify({"success": False, "error": str(exc)}), 422
    return jsonify({"success": True, "quote": customer_shipping_quote(quote)})


@app.route('/api/web/upload', methods=['POST'])
def web_upload():
    """网页版照片上传"""
    try:
        session_id = request.form.get('session_id', str(uuid.uuid4()))
        if not _is_safe_id(session_id):
            return jsonify({"success": False, "error": "非法会话ID"}), 400
        if not _has_web_chat_session_access(session_id):
            return jsonify({"success": False, "error": "无权访问该创作草稿"}), 403
        if not _has_web_chat_session_access(session_id):
            return jsonify({"success": False, "error": "无权访问该创作草稿"}), 403
        _remember_web_chat_session(session_id)
        files = request.files.getlist('files')
        if not files or len(files) == 0:
            return jsonify({"success": False, "error": "请选择图片"}), 400
        if len(files) > 2:
            return jsonify({"success": False, "error": "最多只能上传2张照片"}), 400
        if len(chat_agent.get_photo_references(session_id)) + len(files) > 2:
            return jsonify({"success": False, "error": "最多只能上传2张照片"}), 400
        if request.form.get("guardian_consent") != "yes":
            return jsonify({"success": False, "error": "上传儿童照片前必须确认监护人授权"}), 400
        _record_child_photo_consent()

        user_upload_dir = _safe_join(DATA_DIR, "chat_uploads", session_id)
        os.makedirs(user_upload_dir, exist_ok=True)

        paths = []
        for idx, f in enumerate(files):
            if not f or not f.filename:
                continue
            ext = f.filename.rsplit('.', 1)[1].lower() if '.' in f.filename else ''
            if ext not in ALLOWED_EXTENSIONS:
                continue
            safe_name = f"{int(time.time())}_{idx}_{uuid.uuid4().hex[:8]}.{ext}"
            file_path = _safe_join(user_upload_dir, safe_name)
            f.save(file_path)
            if not _verify_image_file(file_path):
                os.remove(file_path)
                return jsonify({"success": False, "error": "上传文件不是有效图片"}), 400
            review = photo_moderation.review(file_path)
            if not review.allowed:
                os.remove(file_path)
                return jsonify({"success": False, "error": review.reason}), 400
            chat_agent.add_photo(session_id, file_path)
            paths.append(file_path)

        return jsonify({
            "success": True,
            "photos": chat_agent.get_photo_references(session_id),
            "photo_count": len(chat_agent.get_photo_references(session_id)),
            "session_id": session_id,
        })
    except Exception as e:
        logger.error(f"网页版上传出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/generate', methods=['POST'])
def web_generate():
    """Create a storybook order; free grants bypass payment, otherwise PayPal starts generation."""
    try:
        data = request.get_json(silent=True) or {}
        user_id = session.get("web_user_id")
        if not user_id:
            return jsonify({"success": False, "error": "Please sign in before checkout."}), 401
        if GLOBAL_FREE_BETA and not app_db.get_free_purchase_summary(user_id).get("remaining_uses", 0):
            return jsonify({"success": False, "error": "Free beta must be disabled before PayPal sales are available."}), 503

        chat_session_id = str(data.get("session_id", "")).strip()
        chat_context = {"photo_paths": [], "collected_info": {}}
        if chat_session_id:
            if not _is_safe_id(chat_session_id) or not _has_web_chat_session_access(chat_session_id):
                return jsonify({"success": False, "error": "You do not have access to this storybook draft."}), 403
            chat_context = chat_agent.get_generation_context(chat_session_id)
        chat_info = chat_context.get("collected_info", {}) or {}

        def submitted_value(field, *aliases):
            for key in (field, *aliases):
                value = str(data.get(key, "") or "").strip()
                if value:
                    return value
            for key in (field, *aliases):
                value = str(chat_info.get(key, "") or "").strip()
                if value:
                    return value
            return ""

        book_type = str(data.get("book_type", "story") or "story").strip().lower()
        if book_type not in {"story", "education"}:
            return jsonify({"success": False, "error": "Invalid storybook type."}), 400

        education = None
        safe_profile = {}
        selected_child_id = None
        safety_reference_id = ""
        language_aliases = {"en": "en-us", "en_us": "en-us", "en-gb": "en-gb", "en-au": "en-au", "zh-cn": "zh"}
        valid_languages = {"en-us", "en-gb", "en-au", "zh", "bilingual"}

        if book_type == "education":
            raw_child_id = data.get("child_id")
            child_for_review = None
            if raw_child_id not in (None, ""):
                try:
                    selected_child_id = int(raw_child_id)
                except (TypeError, ValueError):
                    return jsonify({"success": False, "error": "Invalid child profile."}), 400
                child = app_db.get_child_for_user(selected_child_id, user_id)
                if not child:
                    return jsonify({"success": False, "error": "This child profile is unavailable."}), 403
                child_profile = child.get("profile")
                if child_profile is None:
                    try:
                        child_profile = json.loads(child.get("profile_json") or "{}")
                    except (TypeError, ValueError):
                        child_profile = {}
                child_for_review = {
                    "name": child.get("name"),
                    "age": child.get("age"),
                    "gender": child.get("gender"),
                    "profile": child_profile if isinstance(child_profile, dict) else {},
                }
            try:
                education, safe_profile, safety_reference_id = _review_web_education_order(
                    data.get("education"), child_for_review
                )
            except EducationSafetyError as exc:
                body = {"success": False, "error": str(exc)}
                if exc.reference_id:
                    body["reference_id"] = exc.reference_id
                return jsonify(body), 503 if exc.reference_id else 400
            child_name = safe_profile.get("name", "") if selected_child_id else ""
            child_age = safe_profile.get("age", "") if selected_child_id else ""
            child_gender = safe_profile.get("gender", "") if selected_child_id else ""
            character_pronouns = safe_profile.get("character_pronouns", "") or "name"
            book_language = education["language"]
        else:
            child_name = submitted_value("child_name")
            child_age = submitted_value("child_age")
            child_gender = submitted_value("child_gender")  # Retained for legacy drafts.
            character_pronouns = submitted_value("character_pronouns") or "name"
            raw_language = submitted_value("book_language").lower()
            book_language = language_aliases.get(raw_language, raw_language or "en-us")
            valid_age_ranges = {"0-2", "3-4", "5-7", "8-10", "11-12"}
            valid_pronouns = {"she-her", "he-him", "they-them", "name", "prefer-not-to-say"}
            legacy_age_pattern = r"[0-9]{1,2}(?:\s*岁|\s*(?:years?|yrs?)(?:\s*old)?)?"
            if not child_name or not child_age:
                return jsonify({"success": False, "error": "Please provide the child's name and age range."}), 400
            if len(child_name) > 80 or (
                child_age not in valid_age_ranges
                and not re.fullmatch(legacy_age_pattern, child_age, re.IGNORECASE)
            ):
                return jsonify({"success": False, "error": "Please provide a valid child name and age range."}), 400
            if character_pronouns not in valid_pronouns:
                return jsonify({"success": False, "error": "Please select a valid character pronoun option."}), 400
            if book_language not in valid_languages:
                return jsonify({"success": False, "error": "Please select a valid book language."}), 400
            blocked = _review_creation_content(data, source="form")
            if blocked:
                return blocked

        page_count = int(data.get("page_count", 12))
        edition = str(data.get("edition", "electronic"))
        if edition != "electronic":
            return jsonify({"success": False, "error": "Only digital storybooks are available."}), 400
        binding_type = ""
        try:
            price = get_book_price(page_count, edition=edition, binding_type=binding_type)
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400

        shipping_address = None
        if edition == "physical":
            profile = _read_profile(app_db.get_user(user_id))
            address_id = str(data.get("shipping_address_id", "")).strip()
            addresses = _profile_addresses(profile)
            shipping_address = next((item for item in addresses if item.get("id") == address_id), None) if address_id else None
            if not shipping_address:
                shipping_address = next((item for item in addresses if item.get("is_default")), None)
            if not shipping_address:
                return jsonify({"success": False, "error": "Please add a shipping address before ordering a printed book."}), 400

        if book_type == "education":
            raw_story_fields = {
                "child_personality": safe_profile.get("personality", ""),
                "child_hobbies": safe_profile.get("hobbies", ""),
                "favorite_animal": safe_profile.get("favorite_animal", ""),
                "recent_experience": safe_profile.get("recent_experience", ""),
                "mood": safe_profile.get("mood", ""),
                "story_theme": safe_profile.get("story_theme", ""),
                "cultural_setting": safe_profile.get("cultural_setting", ""),
                "topics_to_avoid": safe_profile.get("topics_to_avoid", ""),
            }
        else:
            raw_story_fields = {
                "other_info": submitted_value("other_info"),
                "child_personality": submitted_value("child_personality", "personality"),
                "child_hobbies": submitted_value("child_hobbies", "hobbies"),
                "recent_experience": submitted_value("recent_experience"),
                "mood": submitted_value("mood"),
                "upcoming": submitted_value("upcoming"),
                "story_theme": submitted_value("story_theme"),
                "favorite_animal": submitted_value("favorite_animal"),
                "family_members": submitted_value("family_members"),
                "special_wish": submitted_value("special_wish"),
                "cultural_setting": submitted_value("cultural_setting"),
                "topics_to_avoid": submitted_value("topics_to_avoid"),
            }
        story_field_limits = {
            "other_info": 500, "child_personality": 300, "child_hobbies": 300,
            "favorite_animal": 120, "recent_experience": 800, "mood": 200,
            "upcoming": 300, "story_theme": 300, "family_members": 300,
            "special_wish": 300, "cultural_setting": 160, "topics_to_avoid": 300,
        }
        for field, maximum in story_field_limits.items():
            if len(str(raw_story_fields.get(field, "") or "")) > maximum:
                return jsonify({"success": False, "error": f"{field.replace('_', ' ')} is too long."}), 400
        story_fields = normalize_creation_story_fields(raw_story_fields)
        draft = {
            "book_type": book_type,
            "title_source": "deepseek",
            "child_name": child_name,
            "child_age": child_age,
            "child_gender": child_gender,
            "character_pronouns": character_pronouns,
            "book_language": book_language,
            **story_fields,
            "photo_paths": chat_context.get("photo_paths", [])[:2] if book_type == "story" else [],
            "photo_ids": (
                [item["photo_id"] for item in chat_agent.get_photo_references(chat_session_id)]
                if chat_session_id and book_type == "story"
                else []
            ),
            "chat_session_id": chat_session_id if book_type == "story" else "",
            "source": "web",
            "edition": edition,
            "binding_type": binding_type,
        }
        if education:
            education["uses_child_profile"] = selected_child_id is not None
            draft["education"] = education
        child_id = selected_child_id
        if book_type == "story":
            child_id = app_db.upsert_child(
                user_id,
                name=child_name,
                age=child_age,
                gender=child_gender,
                profile=app_db._child_history_profile(draft),
            )
        draft["child_id"] = child_id
        if book_type == "story" and chat_session_id and draft["photo_paths"]:
            _save_web_child_cartoon_avatar(user_id, child_id, chat_session_id, draft["photo_paths"])
        if shipping_address:
            draft["shipping_address"] = shipping_address
            draft["shipping_address_id"] = shipping_address.get("id", "")

        metadata = {
            "source": "web",
            "payment_provider": "paypal",
            "payment_mode": "paypal_redirect",
            "currency": "USD",
            "shipping_method": "not_applicable",
            "shipping_charge_in_paypal_cents": 0,
        }
        if education:
            metadata["education_recommendation"] = {
                "page_count": education.get("recommended_page_count"),
                "reason": education.get("recommendation_reason", ""),
                "safety_reference_id": safety_reference_id,
            }
        if binding_type:
            metadata["binding_type"] = binding_type
        if shipping_address:
            metadata["shipping_address"] = shipping_address

        existing = None
        draft_order_no = str(data.get("draft_order_no", "") or "").strip()
        if draft_order_no and _is_safe_id(draft_order_no):
            candidate = app_db.get_order_by_no(draft_order_no)
            if candidate and int(candidate.get("user_id", 0)) == int(user_id) and candidate.get("status") == "pending_payment":
                existing = candidate
        reusable = bool(
            existing
            and existing.get("provider") == "paypal"
            and str(existing.get("currency") or "").upper() == "USD"
            and int(existing.get("amount_cents") or 0) == price.amount_cents
            and int(existing.get("page_count") or 0) == price.page_count
            and existing.get("edition") == edition
            and (existing.get("metadata") or {}).get("binding_type", "") == binding_type
        )
        if reusable:
            order_id = existing["id"]
            app_db.update_order(
                order_id, amount_cents=price.amount_cents, charged_amount_cents=price.amount_cents,
                page_count=price.page_count, edition=edition, draft=draft, metadata=metadata,
            )
        else:
            if existing:
                app_db.update_order(existing["id"], status="cancelled")
            order_id = app_db.create_order(
                user_id=user_id, status="pending_payment", amount_cents=price.amount_cents,
                charged_amount_cents=price.amount_cents, currency="USD", provider="paypal",
                product_code="book_generation", page_count=price.page_count, edition=edition,
                draft=draft, metadata=metadata,
            )

        order = app_db.get_order(order_id)
        free_purchase = _redeem_free_purchase(user_id, order_id)
        if free_purchase:
            prepared = book_service.prepare_paid_generation(
                user_source="web",
                external_user_id=str(user_id),
                order_id=order_id,
                book_request=order.get("draft") or {},
                user_id=user_id,
            )
            queue_details = generation_queue.enqueue(prepared.task_id)
            return jsonify({
                "success": True,
                "requires_payment": False,
                "free_purchase_used": True,
                "order_id": order_id,
                "order_no": order["order_no"],
                "task_id": prepared.task_id,
                **queue_details,
            })

        if not PAYPAL_ENABLED:
            return jsonify({"success": False, "error": "PayPal is not configured yet. Please contact support."}), 503
        link = _create_paypal_payment(order)
        return jsonify({
            "success": True,
            "requires_payment": True,
            "order_id": order_id,
            "order_no": order["order_no"],
            "amount_cents": order["amount_cents"],
            "currency": "USD",
            "payment_provider": "paypal",
            "payment": _payment_payload(link),
        })
    except (ValueError, RuntimeError) as exc:
        logger.warning("PayPal checkout creation failed: %s", exc)
        return jsonify({"success": False, "error": "Payment could not be started. Please try again or contact rui@truemiwa.xyz."}), 503
    except Exception:
        logger.exception("Web PayPal checkout failed")
        return jsonify({"success": False, "error": "Unable to create this order."}), 500

@app.route('/api/web/wechat/oauth/callback', methods=['GET'])
def web_wechat_oauth_callback():
    """公众号静默授权回调：只保存当前登录用户的 openid，不处理支付结果。"""
    state = request.args.get("state", "")
    code = request.args.get("code", "")
    try:
        payload = wechat_web_oauth_serializer.loads(state, max_age=600)
        user_id = session.get("web_user_id")
        if not user_id or int(payload.get("user_id", 0)) != int(user_id):
            raise ValueError("网页授权会话已失效")
        callback_host = _wechat_web_request_host()
        return_host = str(payload.get("host") or "").lower().rstrip(".")
        if callback_host != WECHAT_WEB_OAUTH_CALLBACK_DOMAIN:
            raise ValueError("网页授权回调域名配置不正确")
        if return_host not in set(WECHAT_WEB_OAUTH_DOMAINS):
            raise ValueError("网页授权回调域名不在允许列表中")
        if not code:
            raise ValueError("微信未返回授权 code")
        if not WECHAT_WEB_APP_ID or not WECHAT_WEB_APP_SECRET:
            raise ValueError("网页端微信支付配置不完整")

        response = requests.get(
            "https://api.weixin.qq.com/sns/oauth2/access_token",
            params={
                "appid": WECHAT_WEB_APP_ID,
                "secret": WECHAT_WEB_APP_SECRET,
                "code": code,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("errcode") or not result.get("openid"):
            raise ValueError("微信网页授权失败")
        session["wechat_web_openid"] = str(result["openid"])
        session["wechat_web_openid_user_id"] = int(user_id)
        return redirect(_wechat_web_origin(return_host) + "/?" + urlencode({
            "wechat_pay": payload["order_no"],
            "wechat_oauth": "success",
        }))
    except Exception as exc:
        logger.warning("微信网页授权失败: %s", exc)
        return redirect("/?wechat_oauth=error")


@app.route('/api/web/orders/<order_no>/payment-status', methods=['GET'])
def web_order_payment_status(order_no):
    """前端支付页轮询：查询订单是否已收款，并返回生成任务 ID。

    收款的权威来源是微信支付回调 /api/payments/wechat/notify；
    回调异常时，仅对微信查单明确成功且校验通过的订单做一次补记。
    若已付款但任务尚未建立，这里再做补偿性入队。
    """
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先登录"}), 401

        order = app_db.get_order_by_no(order_no)
        if not order or int(order["user_id"]) != int(user_id):
            return jsonify({"success": False, "error": "订单不存在"}), 404

        paid_states = {"paid", "submitted", "generating", "completed", "shipped", "needs_manual_review"}
        is_paid = order["status"] in paid_states
        if (
            not is_paid
            and not MOCK_WECHAT_PAY
            and order.get("provider") in {"wechat", "wechat_pay"}
            and order.get("status") in {"draft", "pending_payment"}
        ):
            try:
                if _reconcile_web_wechat_paid_order(order):
                    order = app_db.get_order(order["id"])
                    is_paid = order["status"] in paid_states
            except Exception as exc:
                # 查单失败不影响正常轮询；回调仍是主路径，详细原因留在服务端日志。
                logger.warning("微信支付查单补偿失败 order_no=%s: %s", order_no, exc)
        payload = {
            "success": True,
            "order_no": order_no,
            "status": order["status"],
            "paid": is_paid,
            "task_id": "",
        }
        if not is_paid:
            return jsonify(payload)

        # 会员订单没有生成任务，权益已在支付回调里发放，这里只回报状态
        if is_membership_product(order.get("product_code", "")):
            membership = app_db.get_membership(user_id)
            payload["kind"] = "membership"
            payload["level"] = membership.get("level", "normal")
            return jsonify(payload)

        if is_voice_clone_product(order.get("product_code", "")):
            payload["kind"] = "voice_clone"
            payload["purchased"] = True
            return jsonify(payload)

        if order.get("product_code") == "flower_pack_10":
            payload["kind"] = "flowers"
            payload.update(app_db.grant_paid_flowers(order["id"]))
            return jsonify(payload)

        payload["kind"] = "book"
        existing = app_db.get_book_task_by_order(order["id"])
        if existing:
            payload["task_id"] = existing.get("task_id", "")
            return jsonify(payload)

        # 已付款但没有任务：补偿性入队（prepare_paid_generation 按 order_id 去重）
        prepared = book_service.prepare_paid_generation(
            user_source="web",
            external_user_id=str(user_id),
            order_id=order["id"],
            book_request=order.get("draft") or {},
            user_id=user_id,
        )
        generation_queue.enqueue(prepared.task_id)
        payload["task_id"] = prepared.task_id
        logger.info("订单 %s 已付款，补偿性入队 task_id=%s", order_no, prepared.task_id)
        return jsonify(payload)
    except Exception as e:
        logger.error(f"查询支付状态出错 order_no={order_no}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/orders/<order_no>/pay', methods=['POST'])
def web_resume_order_payment(order_no):
    """Create/reuse a real PayPal Checkout approval link for a pending USD order."""
    user_id = session.get("web_user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Please sign in."}), 401
    if not PAYPAL_ENABLED:
        return jsonify({"success": False, "error": "PayPal is not configured yet."}), 503
    order = app_db.get_order_by_no(order_no)
    if not order or int(order.get("user_id", 0)) != int(user_id):
        return jsonify({"success": False, "error": "Order not found."}), 404
    if order.get("status") not in {"draft", "pending_payment"}:
        return jsonify({"success": False, "error": "This order no longer requires payment."}), 409
    if order.get("provider") != "paypal" or str(order.get("currency") or "").upper() != "USD":
        return jsonify({"success": False, "error": "This is a legacy order and cannot be paid through PayPal."}), 409
    try:
        link = _create_paypal_payment(order)
        return jsonify({
            "success": True,
            "requires_payment": True,
            "order_id": order["id"],
            "order_no": order["order_no"],
            "amount_cents": order["amount_cents"],
            "currency": "USD",
            "payment_provider": "paypal",
            "payment": _payment_payload(link),
        })
    except (ValueError, RuntimeError) as exc:
        logger.warning("PayPal resume failed order_no=%s: %s", order_no, exc)
        return jsonify({"success": False, "error": "Payment service is temporarily unavailable."}), 503

@app.route('/api/web/membership/plans', methods=['GET'])
def web_membership_plans():
    """可购买的会员套餐。SVIP 未开放售卖时不会出现在列表里。"""
    plans = list_membership_plans(currency="USD")
    user_id = session.get('web_user_id')
    if user_id:
        current_level = entitlement_service.get_for_user(user_id).get("level", "normal")
        if current_level == "vip":
            plans = [item for item in plans if item.get("code") != "svip_monthly"]
            plan = get_membership_plan("svip_monthly", allow_unavailable_svip=True)
            plans.append({
                "code": plan.code,
                "level": plan.level,
                "period": plan.period,
                "days": plan.days,
                "period_label": "按自然月",
                "amount_cents": membership_price_for_user(plan, current_level, currency="USD"),
                "label": "SVIP 月卡升级（首月补差价）",
                "upgrade": True,
                "upgrade_from": current_level,
            })
    return jsonify({"success": True, "plans": plans})


@app.route('/api/web/membership', methods=['GET'])
def web_membership_status():
    """当前用户的会员状态与权益明细。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    info = entitlement_service.get_for_user(user_id)
    expires_at = info.get("expires_at")
    voice_trials = {
        capability: entitlement_service.get_voice_access(user_id, capability)
        for capability in ("voice_explain", "voice_qa")
    }
    upgrade_plans = []
    if info["level"] == "vip":
        plan = get_membership_plan("svip_monthly", allow_unavailable_svip=True)
        upgrade_plans.append({
            "code": plan.code,
            "label": "SVIP 月卡升级（首月补差价）",
            "amount_cents": membership_price_for_user(plan, info["level"], currency="USD"),
            "upgrade": True,
        })
    return jsonify({
        "success": True,
        "level": info["level"],
        "raw_level": info.get("raw_level", info["level"]),
        "expired": info.get("expired", False),
        "expires_at": expires_at.isoformat() if hasattr(expires_at, "isoformat") else expires_at,
        "entitlements": info["entitlements"],
        "voice_trials": voice_trials,
        "voice_quota": entitlement_service.get_voice_quota(user_id),
        "upgrade_plans": upgrade_plans,
    })


@app.route('/api/web/membership/order', methods=['POST'])
def web_membership_order():
    """创建会员订单并返回支付信息。开通在支付回调里完成，此处不发放权益。"""
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先登录"}), 401

        data = request.get_json(silent=True) or {}
        default_provider = "paypal" if PAYPAL_ENABLED else ("alipay" if ALIPAY_ENABLED and not WECHAT_PAY_ENABLED else "wechat")
        payment_provider = str(data.get("payment_provider", default_provider) or default_provider).strip().lower()
        if payment_provider not in {"wechat", "alipay", "paypal"}:
            return jsonify({"success": False, "error": "不支持的支付方式"}), 400
        if payment_provider == "paypal" and not PAYPAL_ENABLED:
            return jsonify({"success": False, "error": "PayPal is not configured yet. Please contact support."}), 503
        if payment_provider == "wechat" and not WECHAT_PAY_ENABLED:
            return jsonify({"success": False, "error": "微信支付暂未启用，请选择支付宝支付"}), 503
        if payment_provider == "alipay" and not ALIPAY_ENABLED:
            return jsonify({"success": False, "error": "支付宝支付暂未启用"}), 503
        payment_is_mock = (
            MOCK_ALIPAY_PAY if payment_provider == "alipay"
            else (MOCK_WECHAT_PAY if payment_provider == "wechat" else False)
        )
        current_level = entitlement_service.get_for_user(user_id).get("level", "normal")
        is_vip_upgrade = current_level == "vip" and data.get("plan_code") == "svip_monthly"
        try:
            plan = get_membership_plan(data.get("plan_code", ""), allow_unavailable_svip=is_vip_upgrade)
        except ValueError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        amount_cents = membership_price_for_user(plan, current_level, currency="USD")

        order_id = app_db.create_order(
            user_id=user_id,
            status="pending_payment",
            amount_cents=amount_cents,
            currency="USD",
            provider=(
                "mock"
                if payment_is_mock
                else ("paypal" if payment_provider == "paypal" else ("alipay" if payment_provider == "alipay" else "wechat_pay"))
            ),
            product_code=plan.code,
            metadata={
                "source": "web",
                "membership_level": plan.level,
                "days": plan.days,
                "period": plan.period,
                "payment_provider": payment_provider,
                "charged_amount_cents": amount_cents,
                "upgrade_from": current_level if is_vip_upgrade else "",
            },
        )
        order = app_db.get_order(order_id)
        free_purchase = _redeem_free_purchase(user_id, order_id)
        if free_purchase:
            result = app_db.grant_membership(user_id, plan.level, plan.days, plan.period)
            return jsonify({
                "success": True,
                "requires_payment": False,
                "free_purchase_used": True,
                "order_no": order["order_no"],
                "level": result.get("level"),
                "expires_at": result.get("expires_at").isoformat() if result.get("expires_at") else None,
            })

        if payment_is_mock:
            # 本地联调：直接开通，跳过支付
            app_db.mark_order_paid(order_id, provider_trade_no=f"mock_vip_{uuid.uuid4().hex[:16]}")
            result = app_db.grant_membership(user_id, plan.level, plan.days, plan.period)
            return jsonify({
                "success": True,
                "requires_payment": False,
                "order_no": order["order_no"],
                "level": result.get("level"),
                "expires_at": result.get("expires_at").isoformat() if result.get("expires_at") else None,
            })

        try:
            if payment_provider == "paypal":
                link = _create_paypal_payment(order)
            elif payment_provider == "alipay":
                link = _create_alipay_payment(order)
            else:
                link = _create_web_wechat_payment(order)
        except (ValueError, RuntimeError) as e:
            logger.error("会员支付创建失败 order_id=%s: %s", order_id, e)
            admin_notifications.order_failed(order_id, user_id, str(e), {"source": "web_membership_payment"})
            return jsonify({
                "success": False,
                "error": "支付服务暂不可用，请稍后再试",
                "detail": str(e),
            }), 503

        return jsonify({
            "success": True,
            "requires_payment": True,
            "order_id": order_id,
            "order_no": order["order_no"],
            "amount_cents": order["amount_cents"],
            "payment_provider": payment_provider,
            "plan": {"code": plan.code, "label": plan.label, "level": plan.level},
            "payment": _payment_payload(link),
        })
    except Exception as e:
        logger.exception("创建会员订单失败: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/voices', methods=['GET'])
def web_voices():
    """讲解音色列表。附带当前用户已选音色和是否有权使用语音。"""
    user_id = session.get('web_user_id')
    selected = DEFAULT_VOICE
    voice_access = {"allowed": False, "is_trial": True, "remaining": 0}
    membership = {"level": "normal"}
    cloned = {}
    if user_id:
        user = app_db.get_user(user_id)
        profile = _read_profile(user)
        selected = resolve_voice(profile.get("explain_voice", ""), DEFAULT_VOICE)
        voice_access = entitlement_service.get_voice_access(user_id, "voice_explain")
        membership = entitlement_service.get_for_user(user_id)
        cloned = get_cloned_voice(app_db, user_id)
    is_vip = is_vip_level(membership.get("level"))
    can_use_clone = bool(user_id and entitlement_service.has(user_id, "voice_clone"))
    voices = []
    for voice in list_voices():
        is_default = voice["id"] == DEFAULT_VOICE
        voice["allowed"] = bool(voice_access["allowed"] and (is_default or is_vip))
        voice["condition"] = "VIP 及以上可用"
        voices.append(voice)
    custom_voice = {
        "id": str(cloned.get("voice_id") or ""),
        "name": str(cloned.get("name") or "我的定制音色"),
        "description": "使用专属复刻声音陪读",
        "allowed": bool(
            can_use_clone and cloned.get("status") == "active" and cloned.get("voice_id")
        ),
        "condition": "购买声音复刻后可用" if not can_use_clone else "请先完成声音复刻并启用",
    }
    return jsonify({
        "success": True,
        "voices": voices,
        "custom_voice": custom_voice,
        "default_voice": DEFAULT_VOICE,
        "selected": selected,
        "can_use_voice": voice_access["allowed"],
        "voice_trial": voice_access["is_trial"],
        "voice_trial_remaining": voice_access["remaining"],
        "can_use_reader_assistant": bool(user_id and entitlement_service.has(user_id, "text_explain")),
        "voice_service_status": tts_service.availability_status(),
    })


@app.route('/api/web/voices/select', methods=['POST'])
def web_select_voice():
    """保存用户选择的讲解音色。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    if not entitlement_service.has(user_id, "voice_explain"):
        return jsonify({"success": False, "error": "开通会员后可选择讲解音色。"}), 403
    data = request.get_json(silent=True) or {}
    voice_id = str(data.get("voice_id", "")).strip()
    cloned = get_cloned_voice(app_db, user_id)
    is_known_clone = bool(cloned.get("voice_id") and voice_id == cloned.get("voice_id"))
    if not is_valid_voice(voice_id) and not is_known_clone:
        return jsonify({"success": False, "error": "音色不存在"}), 400
    # 这里仅保存偏好，真正合成时会按会员等级二次校验，避免用直接请求绕过权限。

    try:
        save_explain_voice(app_db, user_id, voice_id)
    except KeyError:
        return jsonify({"success": False, "error": "用户不存在"}), 404
    return jsonify({"success": True, "voice_id": voice_id})


@app.route('/api/web/orders/<order_no>/qrcode.png', methods=['GET'])
def web_order_qrcode(order_no):
    """把 Native 支付的 code_url 渲染成二维码 PNG。

    不落库缓存 code_url：微信对同一未支付的 out_trade_no 重复下单会返回同一笔交易，
    所以这里按需重新下单即可，避免多存一份支付态。
    """
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401

    order = app_db.get_order_by_no(order_no)
    if not order or int(order["user_id"]) != int(user_id):
        return jsonify({"success": False, "error": "订单不存在"}), 404
    if order["status"] not in {"draft", "pending_payment"}:
        return jsonify({"success": False, "error": "订单无需支付"}), 400
    if order.get("provider") not in {"wechat", "wechat_pay", "mock"}:
        return jsonify({"success": False, "error": "该订单不是微信支付订单"}), 400

    try:
        import io
        import qrcode
    except ImportError:
        logger.error("未安装 qrcode 依赖，无法生成支付二维码。请执行 pip install 'qrcode[pil]'")
        return jsonify({"success": False, "error": "二维码组件未安装"}), 503

    try:
        link = web_payments.create_native_payment(order)
    except RuntimeError as e:
        logger.error("生成支付二维码失败 order_no=%s: %s", order_no, e)
        admin_notifications.order_failed(order["id"], user_id, str(e), {"source": "web_native_qrcode"})
        return jsonify({"success": False, "error": "支付服务暂不可用"}), 503

    image = qrcode.make(link.payment_url)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    response = make_response(buffer.getvalue())
    response.headers["Content-Type"] = "image/png"
    # 支付二维码属于用户私有且有时效，禁止任何层级缓存
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route('/api/web/orders', methods=['GET'])
def web_orders():
    """获取网页版订单列表"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "orders": []})
    try:
        all_orders = app_db.list_orders(limit=200)
        user_orders = [
            o for o in all_orders
            if int(o.get("user_id", 0)) == user_id and o.get("edition") == "electronic"
        ]
        for order in user_orders:
            metadata = order.get("metadata") or {}
            if "shipping_quote" in metadata:
                order["metadata"] = {
                    **metadata,
                    "shipping_quote": customer_shipping_quote(metadata["shipping_quote"]),
                }
            task = app_db.get_book_task_by_order(order["id"])
            if task:
                order.update({
                    "task_id": task["task_id"],
                    "task_status": task.get("status", ""),
                    "task_progress": task.get("progress", 0),
                    "task_step": task.get("step", ""),
                    "task_error": task.get("error_message", ""),
                })
        return jsonify({"success": True, "orders": user_orders})
    except Exception as e:
        logger.error(f"获取订单列表出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/tasks/<task_id>/retry', methods=['POST'])
def web_retry_task(task_id):
    """重新尝试当前网页用户的失败生成任务。"""
    try:
        if not _is_safe_id(task_id):
            return jsonify({"success": False, "error": "非法任务ID"}), 400
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先初始化会话"}), 401

        task = app_db.get_book_task(task_id)
        if not task or int(task.get("user_id", 0)) != int(user_id):
            return jsonify({"success": False, "error": "任务不属于当前用户"}), 404
        if task.get("status") not in {"failed", "needs_manual_review"}:
            return jsonify({"success": False, "error": "当前任务无需重试"}), 400
        if task.get("order_id"):
            order = app_db.get_order(int(task["order_id"]))
            if order and order.get("edition") != "electronic":
                return jsonify({"success": False, "error": "Only digital storybooks are available."}), 410

        # 通过队列重新入队（recovery=True 触发失败重试），避免在 Web 进程内直接起长任务线程；
        # 生产 RQ 模式下由独立 Worker 执行，thread 模式下仍走统一队列，保留去重与租约。
        if task.get("order_id"):
            app_db.update_order(task["order_id"], status="submitted")
        queue_details = generation_queue.enqueue(task_id, recovery=True)
        return jsonify({"success": True, "task_id": task_id, **queue_details})
    except Exception as e:
        logger.error(f"重试生成任务出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


def _is_web_book_expired(task: dict, user_id: int) -> bool:
    """Only explicit quota cleanup makes a saved book unavailable."""
    return task.get("status") == "expired"


@app.route('/api/web/children', methods=['GET'])
def web_children():
    """Return safe child-profile summaries for optional Academy personalization."""
    user_id = session.get("web_user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Please sign in.", "children": []}), 401
    try:
        from sqlalchemy import select
        from core.datastore import Child

        with app_db.session_scope() as db_session:
            rows = db_session.scalars(
                select(Child)
                .where(Child.user_id == int(user_id), Child.status == "active")
                .order_by(Child.id.asc())
            ).all()
            children = []
            for row in rows:
                try:
                    profile = json.loads(row.profile_json or "{}")
                except (TypeError, ValueError):
                    profile = {}
                profile = profile if isinstance(profile, dict) else {}
                children.append(
                    {
                        "id": row.id,
                        "name": row.name or "",
                        "age": row.age or "",
                        "profile": {
                            key: str(profile.get(key, "") or "").strip()
                            for key in (
                                "personality",
                                "hobbies",
                                "favorite_animal",
                                "recent_experience",
                                "mood",
                                "story_theme",
                            )
                        },
                    }
                )
        return jsonify({"success": True, "children": children})
    except Exception:
        logger.exception("Unable to load web child profiles")
        return jsonify(
            {"success": False, "error": "Child profiles are temporarily unavailable.", "children": []}
        ), 500


@app.route('/api/web/books', methods=['GET'])
def web_books():
    """获取网页版绘本馆：可共读、已过期与待支付草稿。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "books": [], "drafts": []})
    try:
        book_retention_service.evaluate_user(int(user_id))
        from sqlalchemy import select
        from core.datastore import BookTask
        with app_db.session_scope() as sess:
            rows = sess.scalars(
                select(BookTask)
                .where(BookTask.user_id == user_id, BookTask.status.in_(("done", "expired")))
                .order_by(BookTask.finished_at.desc())
            ).all()
            books = []
            for row in rows:
                d = {c.name: getattr(row, c.name) for c in row.__table__.columns}
                input_data = json.loads(d.pop("input_json", "{}") or "{}")
                child_name = input_data.get("child_name", "") or "宝贝"
                d["expired"] = _is_web_book_expired(d, user_id)
                d["title"] = input_data.get("book_title") or (
                    "已过期绘本" if d["expired"] else f"{child_name}的绘本"
                )
                d["child_name"] = child_name
                d["page_count"] = d.get("page_count") or input_data.get("page_count", 12)
                d["community"] = app_db.get_book_community_state(int(user_id), d["task_id"])
                if not d["expired"]:
                    d["download_url"] = book_service.create_download_url(d["task_id"])
                    d["cover_url"] = f"/api/web/books/{d['task_id']}/pages/1"
                books.append(d)

        drafts = []
        for order in app_db.list_orders(limit=200):
            if (
                int(order.get("user_id", 0)) != int(user_id)
                or order.get("status") != "pending_payment"
                or order.get("product_code") != "book_generation"
                or order.get("edition") != "electronic"
            ):
                continue
            draft = order.get("draft") or {}
            child_name = str(draft.get("child_name") or "宝贝").strip()
            drafts.append({
                "order_no": order["order_no"],
                "title": str(draft.get("book_title") or f"{child_name}的绘本").strip(),
                "child_name": child_name,
                "page_count": order.get("page_count") or 12,
                "edition": order.get("edition") or "electronic",
                "amount_cents": order.get("amount_cents") or 0,
                "created_at": order.get("created_at"),
            })
        return jsonify({"success": True, "books": books, "drafts": drafts})
    except Exception as e:
        logger.error(f"获取绘本列表出错: {e}")
        return jsonify({"success": False, "error": str(e), "books": [], "drafts": []}), 500


@app.route('/api/web/books/<task_id>/community', methods=['POST'])
def web_set_book_community_visibility(task_id):
    """由绘本拥有者决定是否将完整绘本公开到社区。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    if not _is_safe_id(task_id):
        return jsonify({"success": False, "error": "非法绘本ID"}), 400
    data = request.get_json(silent=True) or {}
    is_public = bool(data.get('is_public'))
    if is_public and data.get('confirmed') is not True:
        return jsonify({"success": False, "error": "请确认你了解完整绘本将公开展示"}), 400
    try:
        state = app_db.set_book_community_visibility(int(user_id), task_id, is_public)
        state["is_public"] = state.get("status") == "published"
        app_db.record_audit_event(
            "community", "book_visibility_changed", int(user_id), "book", task_id,
            {"is_public": is_public, "status": state.get("status")},
        )
        return jsonify({"success": True, "community": state})
    except KeyError:
        return jsonify({"success": False, "error": "绘本不存在"}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409


@app.route('/api/web/community/books', methods=['GET'])
def web_community_books():
    """公开社区列表；登录用户额外得到自己的点赞状态。"""
    try:
        limit = int(request.args.get('limit', 24))
    except (TypeError, ValueError):
        limit = 24
    viewer_id = session.get('web_user_id')
    flower_limit = 2 if viewer_id and is_vip_level(entitlement_service.get_for_user(int(viewer_id)).get("level")) else 1
    return jsonify({
        "success": True,
        "books": app_db.list_community_books(viewer_id, limit=limit, flower_limit=flower_limit),
    })


def _public_community_book(task_id: str):
    if not _is_safe_id(task_id):
        return None, (jsonify({"success": False, "error": "非法绘本ID"}), 400)
    row = app_db.get_public_community_book(task_id)
    if not row:
        return None, (jsonify({"success": False, "error": "该绘本未公开或已下架"}), 404)
    return row, None


@app.route('/api/web/community/books/<task_id>/detail', methods=['GET'])
def web_community_book_detail(task_id):
    """返回社区公开绘本的阅读页元数据，不提供下载链接。"""
    row, error = _public_community_book(task_id)
    if error:
        return error
    task = row['task']
    title, _ = _book_title_and_input(task)
    pages = book_reader.get_page_content(task)
    for page in pages:
        page['image_url'] = f"/api/web/community/books/{task_id}/pages/{page['page_num']}"
    community = row['community']
    return jsonify({
        "success": True,
        "book": {
            "id": community['id'], "task_id": task_id, "title": title,
            "author_name": community.get('author_name') or "绘芽小画家",
            "like_count": community.get('like_count', 0),
            "flower_count": community.get('flower_count', 0),
            "page_count": len(pages), "pages": pages,
        },
    })


@app.route('/api/web/community/books/<task_id>/pages/<int:page_number>', methods=['GET'])
def web_community_book_page(task_id, page_number):
    """仅为已公开绘本提供公开阅读图片。"""
    row, error = _public_community_book(task_id)
    if error:
        return error
    try:
        task = row['task']
        path = book_reader.get_page_image(task, page_number)
        mimetype = "image/webp" if path.lower().endswith(".webp") else "image/png"
        response = Response(
            stream_with_context(reader_media_scheduler.stream_file(path, str(task['user_id']), "normal")),
            mimetype=mimetype,
        )
        response.content_length = os.path.getsize(path)
        response.cache_control.public = True
        response.cache_control.max_age = 300
        return response
    except BookReaderError as exc:
        return jsonify({"success": False, "error": str(exc)}), 404
    except Exception as exc:
        logger.exception("社区绘本页面加载失败 task=%s page=%s", task_id, page_number)
        return jsonify({"success": False, "error": "绘本页面加载失败"}), 500


@app.route('/api/web/community/books/<int:community_book_id>/like', methods=['POST'])
def web_toggle_community_like(community_book_id):
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录后点赞"}), 401
    try:
        return jsonify({"success": True, **app_db.toggle_community_like(int(user_id), community_book_id)})
    except KeyError:
        return jsonify({"success": False, "error": "绘本未公开或已下架"}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/web/flowers', methods=['GET'])
def web_flowers():
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    return jsonify({"success": True, **app_db.get_flower_state(int(user_id))})


@app.route('/api/web/flowers/daily-claim', methods=['POST'])
def web_daily_flower_claim():
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    result = app_db.claim_daily_flowers(int(user_id))
    return jsonify({"success": True, **result})


@app.route('/api/web/community/books/<int:community_book_id>/flowers', methods=['POST'])
def web_send_community_flowers(community_book_id):
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录后送花"}), 401
    data = request.get_json(silent=True) or {}
    try:
        amount = int(data.get('amount', 1))
        flower_limit = 2 if is_vip_level(entitlement_service.get_for_user(int(user_id)).get("level")) else 1
        result = app_db.send_community_flowers(int(user_id), community_book_id, amount, max_per_book=flower_limit)
        return jsonify({"success": True, **result})
    except (TypeError, ValueError) as exc:
        return jsonify({"success": False, "error": str(exc) or "花朵数量无效"}), 400
    except KeyError:
        return jsonify({"success": False, "error": "绘本未公开或已下架"}), 404


@app.route('/api/web/flowers/redeem', methods=['POST'])
def web_redeem_flower_coupon():
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    data = request.get_json(silent=True) or {}
    try:
        result = app_db.redeem_flower_coupon(int(user_id), str(data.get('coupon_type') or ''))
        return jsonify({"success": True, **result})
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/web/flowers/purchase', methods=['POST'])
def web_purchase_flower_pack():
    """购买 10 朵花；支付成功后通过统一回调幂等发放。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    data = request.get_json(silent=True) or {}
    default_provider = "paypal" if PAYPAL_ENABLED else ("alipay" if ALIPAY_ENABLED and not WECHAT_PAY_ENABLED else "wechat")
    provider = str(data.get('payment_provider') or default_provider).strip().lower()
    if provider not in {"wechat", "alipay", "paypal"}:
        return jsonify({"success": False, "error": "不支持的支付方式"}), 400
    if provider == "paypal" and not PAYPAL_ENABLED:
        return jsonify({"success": False, "error": "PayPal is not configured yet. Please contact support."}), 503
    if (provider == "wechat" and not WECHAT_PAY_ENABLED) or (provider == "alipay" and not ALIPAY_ENABLED):
        return jsonify({"success": False, "error": "当前支付方式暂不可用"}), 503
    is_mock = MOCK_ALIPAY_PAY if provider == "alipay" else (MOCK_WECHAT_PAY if provider == "wechat" else False)
    provider_code = "mock" if is_mock else ("paypal" if provider == "paypal" else ("alipay" if provider == "alipay" else "wechat_pay"))
    payment_mode = _web_payment_mode(provider)
    existing = app_db.get_pending_product_order(int(user_id), "flower_pack_10")
    existing_metadata = existing.get("metadata") if existing else {}
    existing_mode = existing_metadata.get("payment_mode") if isinstance(existing_metadata, dict) else ""
    if (
        existing
        and existing.get("provider") == provider_code
        and existing_mode == payment_mode
    ):
        order = existing
    else:
        if existing:
            app_db.update_order(existing['id'], status='cancelled')
        order_id = app_db.create_order(
            user_id=int(user_id), status='pending_payment', amount_cents=WEB_FLOWER_PACK_USD_CENTS,
            currency='USD',
            provider=provider_code, product_code='flower_pack_10', page_count=0,
            edition='electronic', draft={}, metadata={
                'source': 'web', 'flower_amount': 10, 'payment_mode': payment_mode,
            },
        )
        order = app_db.get_order(order_id)
    if is_mock:
        app_db.mark_order_paid(order['id'], provider_trade_no=f"mock_flower_{uuid.uuid4().hex[:16]}")
        result = app_db.grant_paid_flowers(order['id'])
        return jsonify({"success": True, "requires_payment": False, "amount_cents": WEB_FLOWER_PACK_USD_CENTS, **result})
    try:
        link = _create_paypal_payment(order) if provider == 'paypal' else (_create_alipay_payment(order) if provider == 'alipay' else _create_web_wechat_payment(order))
    except (ValueError, RuntimeError) as exc:
        return jsonify({"success": False, "error": "支付服务暂不可用，请稍后重试"}), 503
    return jsonify({
        "success": True, "requires_payment": True, "order_no": order['order_no'],
        "amount_cents": order['amount_cents'], "payment_provider": provider,
        "payment": _payment_payload(link),
    })


@app.route('/api/web/book-retention', methods=['GET'])
def web_book_retention():
    """Return the book quota, expiry notices, and pending cleanup choice."""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    try:
        return jsonify({"success": True, **book_retention_service.get_state(int(user_id))})
    except Exception as e:
        logger.error(f"获取绘本保留状态出错: {e}")
        return jsonify({"success": False, "error": "暂时无法获取绘本保留状态"}), 500


@app.route('/api/web/book-retention/selection', methods=['POST'])
def web_book_retention_selection():
    """Delete the user's chosen excess books before the automatic deadline."""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    data = request.get_json(silent=True) or {}
    task_ids = data.get("task_ids")
    if not isinstance(task_ids, list):
        return jsonify({"success": False, "error": "请选择要删除的绘本"}), 400
    try:
        result = book_retention_service.delete_selected_books(int(user_id), task_ids)
        return jsonify({"success": True, **result, **book_retention_service.get_state(int(user_id))})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logger.error(f"用户选择清理绘本出错: {e}")
        return jsonify({"success": False, "error": "清理失败，请稍后重试"}), 500


@app.route('/api/web/orders/<order_no>/draft', methods=['GET'])
def web_order_draft(order_no):
    """读取待支付绘本订单的可编辑内容，不暴露服务端照片路径。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    if not _is_safe_id(order_no):
        return jsonify({"success": False, "error": "订单号格式不正确"}), 400
    order = app_db.get_order_by_no(order_no)
    if (
        not order
        or int(order.get("user_id", 0)) != int(user_id)
        or order.get("status") != "pending_payment"
        or order.get("product_code") != "book_generation"
    ):
        return jsonify({"success": False, "error": "该草稿已不可编辑"}), 409

    raw_draft = order.get("draft") or {}
    editable_fields = {
        "book_title", "child_name", "child_age", "child_gender", "character_pronouns", "book_language", "other_info",
        "child_personality", "child_hobbies", "favorite_animal", "recent_experience",
        "mood", "upcoming", "story_theme", "family_members", "special_wish", "cultural_setting", "topics_to_avoid",
    }
    draft = {key: raw_draft.get(key, "") for key in editable_fields}
    draft["edition"] = order.get("edition") or "electronic"
    draft["page_count"] = order.get("page_count") or 12
    chat_session_id = str(raw_draft.get("chat_session_id") or "").strip()
    photos = []
    if _is_safe_id(chat_session_id) and _has_web_chat_session_access(chat_session_id):
        draft["chat_session_id"] = chat_session_id
        photos = chat_agent.get_photo_references(chat_session_id)
    return jsonify({"success": True, "order_no": order_no, "draft": draft, "photos": photos})


def _current_web_book(task_id: str):
    if not _is_safe_id(task_id):
        return None, (jsonify({"success": False, "error": "非法任务ID"}), 400)
    user_id = session.get("web_user_id")
    if not user_id:
        return None, (jsonify({"success": False, "error": "请先初始化会话"}), 401)
    task = app_db.get_book_task(task_id)
    if not task or int(task.get("user_id", 0)) != int(user_id):
        return None, (jsonify({"success": False, "error": "绘本不存在"}), 404)
    if task.get("status") != "done":
        return None, (jsonify({"success": False, "error": "绘本尚未生成完成"}), 409)
    if _is_web_book_expired(task, int(user_id)):
        return None, (jsonify({"success": False, "error": "绘本已过期，暂不可阅读"}), 410)
    return task, None


def _viewer_readable_web_book(task_id: str):
    """Return an owned book or a published community book for the current reader.

    Community reading never borrows the author's entitlements: callers still
    charge and validate against the viewing user's own account.
    """
    if not _is_safe_id(task_id):
        return None, (jsonify({"success": False, "error": "非法任务ID"}), 400)
    user_id = session.get("web_user_id")
    if not user_id:
        return None, (jsonify({"success": False, "error": "请先初始化会话"}), 401)
    task = app_db.get_book_task(task_id)
    if task and int(task.get("user_id", 0)) == int(user_id):
        if task.get("status") != "done":
            return None, (jsonify({"success": False, "error": "绘本尚未生成完成"}), 409)
        if _is_web_book_expired(task, int(user_id)):
            return None, (jsonify({"success": False, "error": "绘本已过期，暂不可阅读"}), 410)
        return task, None

    public_row = app_db.get_public_community_book(task_id)
    if public_row:
        return public_row["task"], None
    return None, (jsonify({"success": False, "error": "绘本不存在或未公开"}), 404)


def _book_title_and_input(task: dict):
    input_data = task.get("input") or {}
    if not isinstance(input_data, dict):
        input_data = {}
    child_name = str(input_data.get("child_name") or "宝贝").strip()
    title = str(input_data.get("book_title") or f"{child_name}的绘本").strip()
    return title, input_data


@app.route('/api/web/books/<task_id>/detail', methods=['GET'])
def web_book_detail(task_id):
    """返回网页阅读器需要的逐页元数据。"""
    task, error = _current_web_book(task_id)
    if error:
        return error

    title, _ = _book_title_and_input(task)
    pages = book_reader.get_page_content(task)
    for page in pages:
        page["image_url"] = f"/api/web/books/{task_id}/pages/{page['page_num']}"

    return jsonify({
        "success": True,
        "book": {
            "task_id": task_id,
            "title": title,
            "page_count": len(pages),
            "pages": pages,
            "download_url": book_service.create_download_url(task_id),
        },
    })


@app.route('/api/web/books/<task_id>/pages/<int:page_number>', methods=['GET'])
def web_book_page(task_id, page_number):
    """返回保存的绘本原图；旧绘本没有原图时才从 PDF 回退渲染。"""
    task, error = _current_web_book(task_id)
    if error:
        return error
    try:
        path = book_reader.get_page_image(task, page_number)
        membership = entitlement_service.get_for_user(int(task["user_id"]))
        mimetype = "image/webp" if path.lower().endswith(".webp") else "image/png"
        response = Response(
            stream_with_context(reader_media_scheduler.stream_file(
                path, str(task["user_id"]), membership.get("level", "normal"),
            )),
            mimetype=mimetype,
        )
        response.content_length = os.path.getsize(path)
        response.cache_control.private = True
        response.cache_control.max_age = 86400
        return response
    except BookReaderError as exc:
        status = 404 if "页码" in str(exc) else 500
        return jsonify({"success": False, "error": str(exc)}), status
    except Exception as exc:
        logger.exception("绘本页图生成失败 task=%s page=%s", task_id, page_number)
        return jsonify({"success": False, "error": f"绘本页面加载失败：{exc}"}), 500


@app.route('/api/web/books/<task_id>/explain', methods=['POST'])
def web_book_explain(task_id):
    """讲解当前页或整本绘本；普通用户可获取文字讲解。"""
    task, error = _viewer_readable_web_book(task_id)
    if error:
        return error

    web_user_id = int(session.get("web_user_id"))
    if not entitlement_service.has(web_user_id, "text_explain"):
        return jsonify({"success": False, "error": "开通会员后可使用绘本讲解和提问功能。"}), 403

    data = request.get_json(silent=True) or {}
    scope = data.get("scope", "auto")
    if scope not in {"auto", "page", "book"}:
        return jsonify({"success": False, "error": "不支持的讲解范围"}), 400

    pages = book_reader.get_page_content(task)
    try:
        page_number = int(data.get("page_num") or 1)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "页码格式不正确"}), 400
    if page_number < 1 or page_number > len(pages):
        return jsonify({"success": False, "error": "页码不存在"}), 404

    question = str(data.get("question") or "").strip()[:500]
    if not question:
        return jsonify({"success": False, "error": "请输入想问的问题"}), 400

    selected_pages = pages if scope in {"auto", "book"} else [pages[page_number - 1]]
    context_parts = []
    for page in selected_pages:
        text = page.get("text") or ""
        image_description = page.get("image_description") or ""
        content = text
        if image_description:
            content = f"{content}\n画面：{image_description}".strip()
        current_mark = "（当前正在阅读）" if scope == "auto" and page["page_num"] == page_number else ""
        context_parts.append(
            f"第{page['page_num']}页{current_mark}：{content or '本页没有可读取的文字'}"
        )

    title, user_input = _book_title_and_input(task)
    book_language = user_input.get("book_language", "en-us")
    logger.info(f"📖 Explaining book: task_id={task_id}, title={title}, book_language={book_language}, question={question[:50]}")
    try:
        answer = chat_agent.explain_book(
            title=title,
            context="\n\n".join(context_parts),
            question=question,
            scope=scope,
            language=book_language,
        )
    except Exception as exc:
        logger.exception("网页绘本讲解失败 task=%s", task_id)
        return jsonify({"success": False, "error": f"讲解暂时不可用：{exc}"}), 502

    # 讲解权限已在入口处校验；语音额度仍由会员套餐控制。
    want_audio = bool(data.get("want_audio", False))
    audio_url = ""
    voice_locked = False
    voice_status = "not_requested"
    voice_message = ""
    voice_access = entitlement_service.get_voice_access(web_user_id, "voice_explain")
    voice_quota = entitlement_service.get_voice_quota(web_user_id)

    if want_audio:
        if not voice_access["allowed"]:
            # 不报错打断阅读，仍然返回文字答案，只是标记需要开通会员
            voice_locked = True
            voice_status = "locked"
        else:
            playback_seconds = entitlement_service.voice_seconds_for_text(answer)
            quota_check = entitlement_service.check_voice_seconds(
                web_user_id, "voice_playback", playback_seconds
            )
            if not quota_check["allowed"]:
                voice_locked = True
                voice_status = "quota_locked"
                voice_message = (
                    "今日语音播放额度已用完，请明天再试。"
                    if quota_check["reason"] == "daily"
                    else "本月语音播放额度已用完，请下月再试。"
                )
            else:
                voice_status = tts_service.availability_status()
                if voice_status == "coming_soon":
                    voice_message = "语音功能即将开放，文字讲解仍可正常查看。"
                elif voice_status != "available":
                    voice_message = "语音服务暂时不可用，请稍后重试。"
                else:
                    try:
                        selected_voice = _user_explain_voice(web_user_id)
                        membership = entitlement_service.get_for_user(web_user_id)
                        if selected_voice != DEFAULT_VOICE and not is_vip_level(membership.get("level")):
                            selected_voice = DEFAULT_VOICE
                        audio_path = tts_service.synthesize(
                            answer,
                            voice_id=selected_voice,
                            user_id=web_user_id,
                        )
                        audio_url = f"/api/web/audio/{os.path.basename(audio_path)}"
                        voice_status = "ready"
                        if voice_quota["enabled"]:
                            voice_quota = entitlement_service.consume_voice_seconds(
                                web_user_id, "voice_playback", playback_seconds
                            ).get("quota", voice_quota)
                        elif voice_access["is_trial"]:
                            voice_access = entitlement_service.consume_voice_trial(
                                web_user_id, "voice_explain"
                            )
                    except Exception as exc:
                        logger.warning("网页讲解语音生成失败 task=%s error=%s", task_id, exc)
                        voice_status = "unavailable"
                        voice_message = "语音服务暂时不可用，请稍后重试。"

    return jsonify({
        "success": True,
        "answer": answer,
        "audio_url": audio_url,
        "voice_locked": voice_locked,
        "voice_status": voice_status,
        "voice_message": voice_message,
        "voice_trial_remaining": voice_access["remaining"],
        "voice_quota": voice_quota,
        "scope": scope,
        "page_num": page_number,
    })


WEB_AUDIO_PREFIX = "/api/web/audio"


def _save_cloned_voice(user_id: int, voice: dict) -> None:
    save_cloned_voice(app_db, user_id, voice)


def _get_cloned_voice(user_id: int) -> dict:
    return _with_demo_url(get_cloned_voice(app_db, user_id))


def _with_demo_url(voice: dict) -> dict:
    return with_demo_url(voice, WEB_AUDIO_PREFIX)


def _redeem_free_purchase(user_id: int, order_id: int):
    """核销后台发放的免单资格，并保留不含敏感信息的审计记录。"""
    redeemed = app_db.redeem_free_purchase(user_id, order_id)
    if not redeemed:
        return None
    order = redeemed["order"]
    app_db.record_audit_event(
        "admin_grant",
        "free_purchase_redeemed",
        user_id,
        "order",
        str(order["id"]),
        {"grant_id": redeemed["grant"]["id"], "product_code": order["product_code"]},
    )
    return redeemed


def _queued_voice_clone_recording_path(request_row: dict) -> str:
    """返回待训练录音的安全路径；训练开始后不再对用户提供回放。"""
    if request_row.get("status") not in {"queued", "ordering"}:
        return ""
    storage_dir = os.path.realpath(os.path.join(DATA_DIR, "voice_samples"))
    resolved_path = os.path.realpath(str(request_row.get("audio_path") or ""))
    try:
        is_owned_file = os.path.commonpath([storage_dir, resolved_path]) == storage_dir
    except ValueError:
        is_owned_file = False
    return resolved_path if is_owned_file and os.path.isfile(resolved_path) else ""


@app.route('/api/web/voice-clone', methods=['GET'])
def web_voice_clone_status():
    """当前用户的复刻音色状态与排队进度。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401

    access = _voice_clone_purchase_state(user_id)
    request_row = app_db.get_voice_clone_request(user_id) or {}
    deadline = request_row.get("deadline_at")
    return jsonify({
        "success": True,
        "feature_enabled": ENABLE_VOICE_CLONE,
        "can_clone": access["can_clone"],
        "purchase": {
            "eligible": access["eligible"],
            "purchased": access["purchased"],
            "base_amount_cents": VOICE_CLONE_USD_BASE_CENTS,
            "svip_discount_options": [
                {"discount_bps": bps, "label": label}
                for bps, label in SVIP_CLONE_DISCOUNT_OPTIONS
            ] if access["level"] == "svip" else [],
            "svip_discount_draw": access.get("svip_discount_draw", {}),
        },
        "voice": _get_cloned_voice(user_id),
        "recording_text": VOICE_CLONE_RECORDING_TEXT,
        "demo_text": VOLCANO_CLONE_DEMO_TEXT,
        "request": {
            "status": request_row.get("status", ""),
            "queue_position": clone_queue.queue_position(user_id) if request_row else 0,
            "deadline_at": deadline.isoformat() if hasattr(deadline, "isoformat") else deadline,
            "max_wait_hours": CLONE_MAX_WAIT_HOURS,
            "max_wait_days": CLONE_MAX_WAIT_HOURS / 24,
            "recording_available": bool(_queued_voice_clone_recording_path(request_row)),
        } if request_row else None,
    })


@app.route('/api/web/voice-clone/recording', methods=['GET'])
def web_voice_clone_recording():
    """仅让录音所属用户试听排队中的原始录音。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    request_row = app_db.get_voice_clone_request(user_id) or {}
    audio_path = _queued_voice_clone_recording_path(request_row)
    if not audio_path:
        return jsonify({"success": False, "error": "当前没有可试听的待训练录音"}), 404
    audio_format = str(request_row.get("audio_format") or "wav").lower()
    mimetype = mimetypes.types_map.get(f".{audio_format}", "audio/wav")
    response = send_file(audio_path, mimetype=mimetype, conditional=True, max_age=0)
    response.headers["Cache-Control"] = "no-store, private"
    return response


@app.route('/api/web/voice-clone/discount-draw', methods=['POST'])
def web_voice_clone_discount_draw():
    """为 SVIP 签发一次声音复刻优惠券。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    access = _voice_clone_purchase_state(user_id)
    if access["level"] != "svip":
        return jsonify({"success": False, "error": "仅 SVIP 可抽取复刻优惠"}), 403
    if access["purchased"]:
        return jsonify({"success": False, "error": "你已开通声音复刻，无需重复购买"}), 409
    draw = _voice_clone_discount_payload(user_id, create=True)
    return jsonify({
        "success": True,
        "drawn_once": True,
        "already_drawn": not draw["is_first_draw"],
        **draw,
    })


@app.route('/api/web/voice-clone/order', methods=['POST'])
def web_voice_clone_order():
    """创建一次性声音复刻加购订单；支付成功后才允许提交录音。"""
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先登录"}), 401
        access = _voice_clone_purchase_state(user_id)
        if not access["eligible"]:
            return jsonify({"success": False, "error": "声音复刻仅限有效 VIP 或 SVIP 购买"}), 403
        if access["purchased"]:
            return jsonify({"success": False, "error": "你已开通声音复刻，无需重复购买"}), 409

        data = request.get_json(silent=True) or {}
        default_provider = "paypal" if PAYPAL_ENABLED else ("alipay" if ALIPAY_ENABLED and not WECHAT_PAY_ENABLED else "wechat")
        payment_provider = str(data.get("payment_provider", default_provider) or default_provider).strip().lower()
        if payment_provider not in {"wechat", "alipay", "paypal"}:
            return jsonify({"success": False, "error": "不支持的支付方式"}), 400
        if payment_provider == "paypal" and not PAYPAL_ENABLED:
            return jsonify({"success": False, "error": "PayPal is not configured yet. Please contact support."}), 503
        if payment_provider == "wechat" and not WECHAT_PAY_ENABLED:
            return jsonify({"success": False, "error": "微信支付暂未启用，请选择支付宝支付"}), 503
        if payment_provider == "alipay" and not ALIPAY_ENABLED:
            return jsonify({"success": False, "error": "支付宝支付暂未启用，请选择微信支付"}), 503

        requested_payment_mode = _web_payment_mode(payment_provider)
        order = app_db.get_pending_product_order(user_id, VOICE_CLONE_PRODUCT_CODE)
        if order:
            # 旧订单可能由 Native 创建；支付模式变化时必须换订单号。
            metadata = order.get("metadata") or {}
            stored_provider = str(
                metadata.get("payment_provider")
                or ("alipay" if order.get("provider") == "alipay" else "wechat")
            )
            stored_payment_mode = str(metadata.get("payment_mode") or "")
            if not stored_payment_mode and stored_provider == "wechat":
                stored_payment_mode = "wechat_native"
            if stored_payment_mode != requested_payment_mode:
                app_db.update_order(order["id"], status="cancelled")
                order = None

        if order:
            # 同一支付模式下重复点击继续使用原订单。
            metadata = order.get("metadata") or {}
            payment_provider = str(metadata.get("payment_provider") or payment_provider)
            payment_is_mock = order.get("provider") == "mock"
            offer_bps = int(metadata.get("discount_bps") or 10000)
            offer_label = str(metadata.get("discount_label") or "声音复刻")
            reused_order = True
        else:
            discount = _decode_voice_clone_discount(
                user_id, str(data.get("discount_draw_token", "") or ""), access["level"]
            )
            offer = voice_clone_offer(access["level"], discount.get("discount_bps"), currency="USD")
            payment_is_mock = MOCK_ALIPAY_PAY if payment_provider == "alipay" else (MOCK_WECHAT_PAY if payment_provider == "wechat" else False)
            order_id = app_db.create_order(
                user_id=user_id,
                status="pending_payment",
                amount_cents=offer.amount_cents,
                provider="mock" if payment_is_mock else ("paypal" if payment_provider == "paypal" else ("alipay" if payment_provider == "alipay" else "wechat_pay")),
                product_code=VOICE_CLONE_PRODUCT_CODE,
                metadata={
                    "source": "web", "payment_provider": payment_provider,
                    "payment_mode": requested_payment_mode,
                    "clone_membership_level": access["level"],
                    "base_amount_cents": VOICE_CLONE_USD_BASE_CENTS,
                    "discount_bps": offer.discount_bps,
                    "discount_label": offer.discount_label,
                },
            )
            order = app_db.get_order(order_id)
            offer_bps = offer.discount_bps
            offer_label = offer.discount_label
            reused_order = False
        free_purchase = _redeem_free_purchase(user_id, order["id"])
        if free_purchase:
            return jsonify({
                "success": True,
                "requires_payment": False,
                "free_purchase_used": True,
                "order_no": order["order_no"],
                "purchased": True,
            })
        if payment_is_mock:
            app_db.mark_order_paid(order["id"], provider_trade_no=f"mock_clone_{uuid.uuid4().hex[:16]}")
            return jsonify({"success": True, "requires_payment": False, "order_no": order["order_no"], "purchased": True})

        link = _create_paypal_payment(order) if payment_provider == "paypal" else (_create_alipay_payment(order) if payment_provider == "alipay" else _create_web_wechat_payment(order))
        return jsonify({
            "success": True, "requires_payment": True, "order_id": order["id"],
            "order_no": order["order_no"], "amount_cents": order["amount_cents"],
            "reused_order": reused_order,
            "payment_provider": payment_provider,
            "offer": {"discount_label": offer_label, "discount_bps": offer_bps},
            "payment": _payment_payload(link),
        })
    except (ValueError, RuntimeError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        logger.exception("创建声音复刻订单失败")
        return jsonify({"success": False, "error": "创建声音复刻订单失败，请稍后再试"}), 500


@app.route('/api/web/voice-clone', methods=['POST'])
def web_voice_clone():
    """上传家长录音，复刻声音。

    复刻完成后音色处于 pending 状态，只能试听 —— 官方规则是「首次调用合成
    即视为转正并收取音色槽位费」，所以必须等家长听过 demo 并确认满意，
    再由 /confirm 置为可用，避免一录完就开始计费。
    """
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    if not ENABLE_VOICE_CLONE:
        return jsonify({"success": False, "error": "声音复刻功能暂未开放"}), 403
    if not entitlement_service.has(user_id, "voice_clone"):
        return jsonify({
            "success": False,
            "error": "请先购买声音复刻，并保持有效 VIP 或 SVIP 会员",
            "voice_locked": True,
        }), 403
    if request.form.get("voice_clone_consent") != "yes":
        return jsonify({"success": False, "error": "请确认已获得录音者授权"}), 400

    audio_file = request.files.get('audio')
    if not audio_file:
        return jsonify({"success": False, "error": "没有收到录音"}), 400
    audio_bytes = audio_file.read(CLONE_MAX_AUDIO_BYTES + 1)
    if len(audio_bytes) > CLONE_MAX_AUDIO_BYTES:
        return jsonify({"success": False, "error": "录音文件太大，请控制在 10MB 以内"}), 413

    voice_name = str(request.form.get("name", "")).strip()[:20] or "我的声音"
    reference_text = str(request.form.get("reference_text", "")).strip()[:300]

    filename = (audio_file.filename or "").lower()
    audio_format = "wav"
    for candidate in ("wav", "mp3", "ogg", "m4a", "aac", "pcm"):
        if filename.endswith("." + candidate):
            audio_format = candidate
            break

    # 不即时训练：音色槽位按下单量阶梯计价，攒批采购才划算。
    # 用户在此排队，最长等待时间由 CLONE_MAX_WAIT_HOURS 控制。
    try:
        row = clone_queue.enqueue(
            user_id=user_id,
            audio_bytes=audio_bytes,
            voice_name=voice_name,
            audio_format=audio_format,
            reference_text=reference_text,
        )
    except Exception as exc:
        logger.exception("声音复刻排队失败 user=%s", user_id)
        return jsonify({"success": False, "error": f"提交失败：{exc}"}), 500
    app_db.record_audit_event(
        "privacy", "voice_clone_consent", user_id, "voice_clone_request", str(row["id"]),
        {"retention": "delete_after_training_or_user_deletion"},
    )

    # 提交后立刻评估一次：可能已经攒够批次或临近截止
    try:
        decision = clone_queue.evaluate_batch()
        if decision.should_order:
            voice_clone_purchase_monitor.scan_once()
        elif decision.reason == "slots_available":
            # 有空闲槽位就直接训练，不用等
            clone_queue.process_queue()
    except Exception:
        logger.exception("复刻批次评估失败（不影响用户排队）")

    deadline = row.get("deadline_at")
    return jsonify({
        "success": True,
        "queued": True,
        "status": row.get("status", "queued"),
        "queue_position": clone_queue.queue_position(user_id),
        "deadline_at": deadline.isoformat() if hasattr(deadline, "isoformat") else deadline,
        "max_wait_hours": CLONE_MAX_WAIT_HOURS,
        "max_wait_days": CLONE_MAX_WAIT_HOURS / 24,
    })


@app.route('/api/web/voice-clone/confirm', methods=['POST'])
def web_voice_clone_confirm():
    """家长试听满意后确认启用。此后合成才会用这个音色（并开始计槽位费）。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    if not entitlement_service.has(user_id, "voice_clone"):
        return jsonify({"success": False, "error": "请先购买声音复刻，并保持有效 VIP 或 SVIP 会员"}), 403

    voice = _get_cloned_voice(user_id)
    if not voice.get("voice_id"):
        return jsonify({"success": False, "error": "还没有复刻过声音"}), 400

    voice["status"] = "active"
    voice.pop("demo_playback_url", None)  # 派生字段不入库
    _save_cloned_voice(user_id, voice)
    logger.info("用户 %s 确认启用复刻音色 %s", user_id, voice.get("voice_id"))
    return jsonify({"success": True, "voice": _with_demo_url(voice)})


@app.route('/api/admin/voice-slots/plan', methods=['GET'])
@_admin_api_required
def admin_voice_slot_plan():
    """看当前排队人数、建议采购量和能省多少钱。"""
    decision = clone_queue.evaluate_batch()
    return jsonify({
        "success": True,
        "free_slots": app_db.count_free_voice_slots(),
        **decision.to_dict(),
    })


@app.route('/api/admin/voice-clone/requests', methods=['GET'])
@_admin_api_required
def admin_voice_clone_requests():
    """后台查看复刻队列；不返回用户录音或文本内容。"""
    rows = app_db.list_voice_clone_requests_for_admin(limit=200)
    for row in rows:
        for key in ("created_at", "deadline_at", "submitted_at", "completed_at"):
            value = row.get(key)
            if hasattr(value, "isoformat"):
                row[key] = value.isoformat()
    return jsonify({
        "success": True,
        "queued_count": sum(1 for row in rows if row.get("status") == "queued"),
        "svip_priority_count": sum(
            1 for row in rows
            if row.get("status") == "queued" and row.get("priority") == "svip"
        ),
        "requests": rows,
    })


@app.route('/api/admin/voice-clone/requests/<int:request_id>/retry', methods=['POST'])
@_admin_api_required
def admin_retry_voice_clone_request(request_id: int):
    """Retry a failed clone request with its existing assigned voice slot."""
    if not app_db.retry_failed_voice_clone_request(request_id):
        return jsonify({"success": False, "error": "仅失败的声音复刻申请可以重试"}), 409

    stats = clone_queue.process_queue()
    return jsonify({"success": True, "request_id": request_id, **stats})


@app.route('/api/admin/users/lookup', methods=['GET'])
@_admin_api_required
def admin_lookup_user():
    """仅按注册邮箱精确查找海外站用户。"""
    lookup_type = str(request.args.get("lookup_type", "") or "").strip()
    if lookup_type != "email":
        return jsonify({"success": False, "error": "仅支持按注册邮箱查询"}), 400
    try:
        email = _normalized_email(request.args.get("email", ""))
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    user = app_db.get_identity_user("email", email)
    if not user:
        return jsonify({"success": False, "error": "未找到该注册邮箱"}), 404
    free_purchase = app_db.get_free_purchase_summary(user["id"])
    return jsonify({
        "success": True,
        "user": {
            "id": user["id"],
            "email": email,
            "status": user.get("status", ""),
        },
        "free_purchase": free_purchase,
    })


@app.route('/api/admin/users', methods=['POST'])
@_admin_api_required
def admin_create_user():
    """由管理员创建不绑定手机号的账号；密码只保存为 PBKDF2 哈希。"""
    data = request.get_json(silent=True) or {}
    account = str(data.get("account", "") or "").strip()
    password = str(data.get("password", "") or "")
    if not 3 <= len(account) <= 40 or any(char.isspace() or ord(char) < 32 for char in account):
        return jsonify({"success": False, "error": "账号长度应为 3 至 40 个字符，且不能包含空格"}), 400
    if not password_meets_policy(password):
        return jsonify({"success": False, "error": PASSWORD_POLICY_MESSAGE}), 400
    salt = secrets.token_hex(16)
    profile = {
        "password_salt": salt,
        "password_hash": hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex(),
        "password_changed_at": utc_now().isoformat(),
    }
    try:
        user_id = app_db.create_account_user(account, profile)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    user = app_db.get_user(user_id) or {}
    app_db.record_audit_event("admin", "account_created", user_id, "user", str(user_id), {"account": account})
    return jsonify({"success": True, "user": {"id": user_id, "account": account, "public_id": user.get("public_id", "")}}), 201


@app.route('/api/admin/free-purchase-grants', methods=['POST'])
@_admin_api_required
def admin_grant_free_purchase():
    """给指定账号发放指定次数的全品类免单资格。"""
    data = request.get_json(silent=True) or {}
    account_id = str(data.get("account_id", "") or "").strip()
    try:
        quantity = int(data.get("quantity", 1))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "免费次数必须是数字"}), 400
    # 发放操作只接收查询成功后返回的内部 ID，避免前端改写搜索条件。
    user = app_db.find_user_by_account_id(account_id, "internal_id")
    if not user:
        return jsonify({"success": False, "error": "未找到该账号"}), 404
    try:
        grants = app_db.grant_free_purchases(user["id"], quantity)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    app_db.record_audit_event(
        "admin_grant",
        "free_purchase_granted",
        user["id"],
        "free_purchase_grant",
        str(grants[-1]["id"]),
        {
            "account_id": user.get("public_id") or str(user["id"]),
            "quantity": quantity,
        },
    )
    return jsonify({
        "success": True,
        "created": True,
        "granted_uses": quantity,
        "user": {
            "id": user["id"],
            "email": app_db.get_user_identity_value(user["id"], "email"),
            "status": user.get("status", ""),
        },
        "free_purchase": app_db.get_free_purchase_summary(user["id"]),
    })


@app.route('/api/admin/voice-slots', methods=['POST'])
@_admin_api_required
def admin_add_voice_slots():
    """录入在控制台采购到的 speaker_id，随后自动分配并训练排队用户。"""
    data = request.get_json(silent=True) or {}
    speaker_ids = data.get("speaker_ids") or []
    if isinstance(speaker_ids, str):
        speaker_ids = [s.strip() for s in speaker_ids.replace("\n", ",").split(",")]
    speaker_ids = [s for s in (str(x).strip() for x in speaker_ids) if s]
    if not speaker_ids:
        return jsonify({"success": False, "error": "请提供 speaker_ids"}), 400

    added = app_db.add_voice_slots(
        speaker_ids,
        batch_no=str(data.get("batch_no", "")).strip(),
        unit_price_cents=int(data.get("unit_price_cents", 0) or 0),
    )
    stats = clone_queue.process_queue()
    return jsonify({
        "success": True,
        "added": added,
        "skipped": len(speaker_ids) - added,
        "free_slots": app_db.count_free_voice_slots(),
        **stats,
    })


@app.route('/api/web/voice-clone', methods=['DELETE'])
def web_voice_clone_delete():
    """删除复刻音色及尚未训练的录音，讲解回落到通用音色。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    from core.privacy_files import remove_managed_paths

    row = app_db.get_voice_clone_request(user_id) or {}
    if row.get("status") == "training":
        return jsonify({"success": False, "error": "声音正在训练，请完成后再删除"}), 409
    # 训练中的录音正被工作进程读取，不能并发删除；其余状态均可安全清理。
    if row.get("id") and row.get("status") in {"queued", "ordering", "failed", "pending_confirm"}:
        app_db.update_voice_clone_request(row["id"], status="deleted", audio_path="", error_message="")
        remove_managed_paths([str(row.get("audio_path") or "")])
    _save_cloned_voice(user_id, {})
    app_db.record_audit_event("privacy", "voice_clone_deleted", user_id, "voice_clone_request", str(row.get("id") or ""))
    return jsonify({"success": True})


@app.route('/api/web/asr', methods=['POST'])
def web_asr():
    """按住说话 → 转文字。只做识别，答问仍走 /explain。

    拆成两步而不是一个接口包办，是为了让前端能先把识别结果显示给用户确认，
    孩子发音不准时家长可以改完再提问，避免答非所问还白烧一次讲解额度。
    """
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    voice_access = entitlement_service.get_voice_access(user_id, "voice_qa")
    if not voice_access["allowed"]:
        return jsonify({
            "success": False,
            "error": "免费体验次数已用完，开通 VIP 后可继续使用语音提问。",
            "voice_locked": True,
            "voice_trial_remaining": 0,
        }), 403

    asr_status = asr_service.availability_status()
    if asr_status != "available":
        return jsonify({
            "success": False,
            "error": "语音功能即将开放，请先手动输入问题。",
            "voice_status": asr_status,
            "voice_trial_remaining": voice_access["remaining"],
        }), 503

    audio_file = request.files.get('audio')
    if not audio_file:
        return jsonify({"success": False, "error": "没有收到录音"}), 400

    audio_bytes = audio_file.read(ASR_MAX_AUDIO_BYTES + 1)
    if len(audio_bytes) > ASR_MAX_AUDIO_BYTES:
        return jsonify({"success": False, "error": "录音太长了，请说得简短一些"}), 413

    try:
        duration_seconds = float(request.form.get("duration_seconds", 0) or 0)
    except (TypeError, ValueError):
        duration_seconds = 0
    if duration_seconds <= 0:
        # 兼容旧客户端：16kHz/16bit/单声道 PCM 约为 32KB/秒。
        duration_seconds = max(1, len(audio_bytes) / 32000)
    duration_seconds = min(float(ASR_MAX_AUDIO_SECONDS), duration_seconds)
    voice_quota = entitlement_service.get_voice_quota(user_id)
    if voice_quota["enabled"]:
        quota_check = entitlement_service.check_voice_seconds(
            user_id, "voice_qa", duration_seconds
        )
        if not quota_check["allowed"]:
            message = (
                "今日语音提问额度已用完，请明天再试。"
                if quota_check["reason"] == "daily"
                else "本月语音提问额度已用完，请下月再试。"
            )
            return jsonify({
                "success": False,
                "error": message,
                "voice_locked": True,
                "voice_quota_locked": True,
                "voice_quota": voice_quota,
                "voice_trial_remaining": voice_access["remaining"],
            }), 403

    # 前端用 Web Audio 直采并降到 16kHz/16bit/单声道 PCM 上传。
    # 不用 MediaRecorder：Chrome 只给 webm/opus，而识别服务只收 pcm/wav/ogg/mp3。
    filename = (audio_file.filename or "").lower()
    mimetype = (audio_file.mimetype or "").lower()
    audio_format = "pcm"
    for candidate in ("wav", "ogg", "mp3"):
        if filename.endswith("." + candidate) or candidate in mimetype:
            audio_format = candidate
            break

    try:
        text = asr_service.transcribe(audio_bytes, audio_format=audio_format)
    except AsrError as exc:
        return jsonify({"success": False, "error": str(exc)}), 502
    except Exception as exc:
        logger.exception("语音识别异常 user=%s", user_id)
        return jsonify({"success": False, "error": f"识别失败：{exc}"}), 500

    if not text:
        return jsonify({
            "success": False,
            "error": "没有听清，请再说一次",
            **_reader_unheard_audio_payload(user_id),
        }), 200

    if voice_quota["enabled"]:
        voice_quota = entitlement_service.consume_voice_seconds(
            user_id, "voice_qa", duration_seconds
        ).get("quota", voice_quota)
    elif voice_access["is_trial"]:
        voice_access = entitlement_service.consume_voice_trial(user_id, "voice_qa")
    return jsonify({
        "success": True,
        "text": text,
        "voice_trial_remaining": voice_access["remaining"],
        "voice_quota": voice_quota,
    })


READER_UNHEARD_PROMPT = "我没有听清，可以再说一次吗？"


def _reader_unheard_audio_payload(user_id: int) -> dict:
    """返回当前音频版本的“没听清”提示音，并缓存文件名。"""
    if tts_service.availability_status() != "available":
        return {}

    voice_id = _user_explain_voice(user_id)
    cache_key = voice_id or "default"
    user = app_db.get_user(user_id) or {}
    profile = _read_profile(user)
    cache = profile.get("reader_unheard_audio_cache")
    filename = cache.get(cache_key) if isinstance(cache, dict) else ""

    from explain.tts_service import TTS_AUDIO_PROCESSING_VERSION, TTS_DATA_DIR

    expected_prefix = f"tts_{TTS_AUDIO_PROCESSING_VERSION}_"

    if (
        not isinstance(filename, str)
        or filename != os.path.basename(filename)
        or not filename.startswith(expected_prefix)
        or not os.path.isfile(os.path.join(TTS_DATA_DIR, filename))
    ):
        try:
            path = tts_service.synthesize(
                READER_UNHEARD_PROMPT,
                voice_id=voice_id,
                user_id=user_id,
            )
        except Exception:
            logger.exception("生成没听清提示音失败 user=%s", user_id)
            return {}
        filename = os.path.basename(path)

        def save_cache(updated_profile: dict) -> None:
            stored_cache = updated_profile.get("reader_unheard_audio_cache")
            if not isinstance(stored_cache, dict):
                stored_cache = {}
                updated_profile["reader_unheard_audio_cache"] = stored_cache
            stored_cache[cache_key] = filename

        try:
            _write_user_profile(user_id, save_cache)
        except Exception:
            logger.exception("保存没听清提示音缓存失败 user=%s", user_id)

    return {"audio_url": f"{WEB_AUDIO_PREFIX}/{filename}"}


@app.route('/api/web/reader/unheard', methods=['POST'])
def web_reader_unheard():
    """录音过短时播放已缓存的“没听清”语音提示。"""
    user_id = session.get("web_user_id")
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    voice_access = entitlement_service.get_voice_access(user_id, "voice_qa")
    if not voice_access["allowed"]:
        return jsonify({"success": False, "error": "语音提问暂不可用", "voice_locked": True}), 403
    payload = _reader_unheard_audio_payload(int(user_id))
    if not payload.get("audio_url"):
        return jsonify({"success": False, "error": "提示音暂时不可用"}), 503
    return jsonify({"success": True, **payload})


@app.route('/api/web/books/<task_id>/pages/<int:page_number>/narration', methods=['GET', 'POST'])
def web_book_page_narration(task_id, page_number):
    """触发一次朗读生成，或无副作用地查询其准备状态。

    POST 才可能启动一次真实 TTS，受语音配额限流保护；GET 仅轮询已经
    发起的生成结果，绝不能消耗语音请求额度。
    """
    task, error = _viewer_readable_web_book(task_id)
    if error:
        return error
    data = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
    requested_voice = data.get("voice_id") if request.method == "POST" else request.args.get("voice_id")
    voice_id = str(requested_voice or DEFAULT_VOICE).strip()
    user_id = int(session.get("web_user_id"))
    pages = book_reader.get_page_content(task)
    if page_number < 1 or page_number > len(pages):
        return jsonify({"success": False, "error": "页码不存在"}), 404
    page_text = pages[page_number - 1].get("text", "")
    playback_seconds = entitlement_service.voice_seconds_for_text(page_text)

    voice_access = entitlement_service.get_voice_access(user_id, "voice_explain")
    current = entitlement_service.get_for_user(user_id)
    cloned = get_cloned_voice(app_db, user_id)
    is_clone = (
        entitlement_service.has(user_id, "voice_clone")
        and cloned.get("status") == "active"
        and voice_id == cloned.get("voice_id")
    )
    if is_valid_voice(voice_id):
        permitted_voice = voice_id == DEFAULT_VOICE or is_vip_level(current.get("level"))
    else:
        permitted_voice = is_clone
    if not voice_access["allowed"] or not permitted_voice:
        return jsonify({
            "success": False,
            "voice_locked": True,
            "voice_trial_remaining": voice_access["remaining"],
            "message": "语音朗读可免费体验 3 次，VIP 后可不限次使用。",
        }), 403
    voice_quota = entitlement_service.get_voice_quota(user_id)

    # 前端在 POST 后使用 GET 轮询。轮询只读 Asset 表，既不会再次启动
    # TTS 线程，也不会命中 _guard_request_rate 的 voice 限额。
    if request.method == "GET":
        path = book_narration.get_audio_path(task_id, page_number, voice_id)
        if not path:
            return jsonify({
                "success": True,
                "pending": True,
                "message": "正在准备这一页的朗读。",
            }), 202
        return jsonify({
            "success": True,
            "audio_url": f"/api/web/audio/{os.path.basename(path)}",
            "voice_trial_remaining": voice_access["remaining"],
            "voice_quota": voice_quota,
        })

    if tts_service.availability_status() != "available":
        return jsonify({"success": True, "message": "语音服务暂时不可用，可以先阅读画面内容。"})

    if voice_quota["enabled"]:
        quota_check = entitlement_service.check_voice_seconds(
            user_id, "voice_playback", playback_seconds
        )
        if not quota_check["allowed"]:
            message = (
                "今日语音播放额度已用完，请明天再试。"
                if quota_check["reason"] == "daily"
                else "本月语音播放额度已用完，请下月再试。"
            )
            return jsonify({
                "success": False,
                "voice_locked": True,
                "voice_quota_locked": True,
                "voice_quota": voice_quota,
                "voice_trial_remaining": voice_access["remaining"],
                "message": message,
            }), 403
    path = book_narration.get_or_start_page(task, page_number, voice_id)
    if not path:
        return jsonify({
            "success": True,
            "pending": True,
            "message": "正在准备这一页的朗读，你可以先看看画面。",
        }), 202
    if voice_quota["enabled"]:
        voice_quota = entitlement_service.consume_voice_seconds(
            user_id, "voice_playback", playback_seconds
        ).get("quota", voice_quota)
    elif voice_access["is_trial"]:
        voice_access = entitlement_service.consume_voice_trial(user_id, "voice_explain")
    return jsonify({
        "success": True,
        "audio_url": f"/api/web/audio/{os.path.basename(path)}",
        "voice_trial_remaining": voice_access["remaining"],
        "voice_quota": voice_quota,
    })


@app.route('/api/web/books/<task_id>/pages/<int:page_number>/narration/played', methods=['POST'])
def web_book_narration_played(task_id, page_number):
    """Record bounded, deduplicated playback telemetry for voice preference ranking."""
    task, error = _viewer_readable_web_book(task_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    playback_id = str(data.get("playback_id") or "").strip()
    voice_id = str(data.get("voice_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", playback_id):
        return jsonify({"success": False, "error": "播放会话无效"}), 400
    if not voice_id or len(voice_id) > 128:
        return jsonify({"success": False, "error": "音色无效"}), 400
    pages = book_reader.get_page_content(task)
    if page_number < 1 or page_number > len(pages):
        return jsonify({"success": False, "error": "页码不存在"}), 404
    user_id = int(session.get("web_user_id"))
    current = entitlement_service.get_for_user(user_id)
    cloned = get_cloned_voice(app_db, user_id)
    is_clone = (
        entitlement_service.has(user_id, "voice_clone")
        and cloned.get("status") == "active"
        and voice_id == cloned.get("voice_id")
    )
    permitted_voice = (
        is_clone
        or (is_valid_voice(voice_id) and (voice_id == DEFAULT_VOICE or is_vip_level(current.get("level"))))
    )
    if not entitlement_service.has(user_id, "voice_explain") or not permitted_voice:
        return jsonify({"success": False, "error": "当前音色不可用"}), 403
    try:
        raw_seconds = float(data.get("played_seconds") or 0)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "播放时长无效"}), 400
    expected_seconds = entitlement_service.voice_seconds_for_text(
        pages[page_number - 1].get("text", "")
    )
    # Client telemetry is used only for preference ranking.  Clamp it to a
    # plausible page duration so a forged report cannot distort the ranking.
    played_seconds = max(0, min(int(raw_seconds), max(15, expected_seconds * 3)))
    try:
        row = app_db.record_voice_playback(
            playback_id=playback_id,
            user_id=user_id,
            task_id=task_id,
            page_number=page_number,
            voice_id=voice_id,
            played_seconds=played_seconds,
            completed=bool(data.get("completed")),
        )
    except ValueError:
        return jsonify({"success": False, "error": "播放会话不匹配"}), 409
    return jsonify({
        "success": True,
        "played_seconds": row["played_seconds"],
        "completed": row["completed"],
    })


@app.route('/api/web/audio/<filename>', methods=['GET'])
def web_book_audio(filename):
    """返回当前网页用户生成的讲解音频。"""
    if not session.get("web_user_id"):
        return jsonify({"success": False, "error": "请先初始化会话"}), 401
    if (
        not filename
        or filename != os.path.basename(filename)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,180}", filename)
    ):
        return jsonify({"success": False, "error": "非法音频文件名"}), 400

    from explain.tts_service import TTS_DATA_DIR

    path = os.path.join(TTS_DATA_DIR, filename)
    if not os.path.isfile(path):
        return jsonify({"success": False, "error": "音频不存在"}), 404
    with open(path, "rb") as handle:
        mimetype = "audio/wav" if handle.read(4) == b"RIFF" else "audio/mpeg"
    user_id = int(session["web_user_id"])
    membership = entitlement_service.get_for_user(user_id)
    response = Response(
        stream_with_context(reader_media_scheduler.stream_file(path, str(user_id), membership.get("level", "normal"))),
        mimetype=mimetype,
    )
    response.content_length = os.path.getsize(path)
    response.cache_control.private = True
    response.cache_control.max_age = 86400
    return response


# ============================================
# 启动服务
# ============================================

def _hash_password(password: str, salt: str) -> str:
    import hashlib
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), 100000).hex()


def _verify_web_password(profile: dict, password: str) -> bool:
    """验证旧账号与邮箱账号使用的两种密码哈希。"""
    stored_hash = str(profile.get("password_hash") or "")
    if not stored_hash:
        return False
    # Support both explicit scheme metadata and Werkzeug hashes from older accounts.
    is_werkzeug_hash = profile.get("password_hash_scheme") == "werkzeug" or stored_hash.startswith(("scrypt:", "pbkdf2:"))
    if is_werkzeug_hash:
        try:
            return check_password_hash(stored_hash, password)
        except ValueError:
            return False
    return hmac.compare_digest(_hash_password(password, profile.get("password_salt", "")), stored_hash)

def _remove_managed_files(file_paths: list[str]) -> None:
    """只删除数据目录下由本服务生成的文件，防止注销请求越界删除。"""
    data_root = os.path.abspath(DATA_DIR)
    for file_path in set(path for path in file_paths if path):
        try:
            candidate = os.path.abspath(file_path)
            if os.path.commonpath([data_root, candidate]) == data_root and os.path.isfile(candidate):
                os.remove(candidate)
        except (OSError, ValueError):
            logger.warning("注销时删除文件失败: %s", file_path)


def _read_profile(user: dict) -> dict:
    """与小程序端共用同一份实现，见 user/voice_profile.py。"""
    return read_profile(user)


def _profile_addresses(profile: dict) -> list:
    addresses = profile.get("shipping_addresses", [])
    if not isinstance(addresses, list):
        return []
    clean = []
    for item in addresses:
        if not isinstance(item, dict):
            continue
        address_id = str(item.get("id", "")).strip()
        if not address_id:
            continue
        clean.append({
            "id": address_id,
            "recipient_name": str(item.get("recipient_name", "")).strip(),
            "phone": str(item.get("phone", "")).strip(),
            "country": str(item.get("country", "")).strip(),
            "province": str(item.get("province", "")).strip(),
            "city": str(item.get("city", "")).strip(),
            "district": str(item.get("district", "")).strip(),
            "detail": str(item.get("detail", "")).strip(),
            "postal_code": str(item.get("postal_code", "")).strip(),
            "label": str(item.get("label", "")).strip(),
            "is_default": bool(item.get("is_default")),
        })
    if clean and not any(item.get("is_default") for item in clean):
        clean[0]["is_default"] = True
    return clean


def _clean_shipping_address(data: dict, address_id: str = "") -> dict:
    recipient_name = str(data.get("recipient_name", "")).strip()
    phone = re.sub(r"[()\s-]", "", str(data.get("phone", "")).strip())
    country = str(data.get("country", "")).strip()
    province = str(data.get("province", "")).strip()
    city = str(data.get("city", "")).strip()
    district = str(data.get("district", "")).strip()
    detail = str(data.get("detail", "")).strip()
    postal_code = str(data.get("postal_code", "")).strip()
    label = str(data.get("label", "")).strip()
    if not recipient_name:
        raise ValueError("请填写收货人姓名")
    if not (re.fullmatch(r"\+[1-9]\d{6,14}", phone) or re.fullmatch(r"1[0-9]{10}", phone)):
        raise ValueError("Please enter a valid international phone number.")
    if not detail:
        raise ValueError("请填写详细地址")
    return {
        "id": address_id or uuid.uuid4().hex[:12],
        "recipient_name": recipient_name[:40],
        "phone": phone,
        "country": country[:80],
        "province": province[:80],
        "city": city[:80],
        "district": district[:80],
        "detail": detail[:180],
        "postal_code": postal_code[:20],
        "label": label[:40],
        "is_default": bool(data.get("is_default")),
    }


def _write_user_profile(user_id: int, updater):
    from core.datastore import User

    with app_db.session_scope() as sess:
        user = sess.get(User, int(user_id))
        if not user:
            raise KeyError("用户不存在")
        profile = _read_profile({"profile_json": user.profile_json})
        result = updater(profile)
        user.profile_json = json.dumps(profile, ensure_ascii=False)
        return result


def _validate_web_account(account: str) -> str:
    if not re.fullmatch(r"[0-9]{3,12}", account or ""):
        return "账号 ID 仅支持 3-12 位数字"
    return ""


def _generate_unique_web_account() -> str:
    import secrets

    for _ in range(100):
        # Use eight digits so automatically assigned account IDs never look like a phone number.
        account = f"{secrets.randbelow(90_000_000) + 10_000_000:08d}"
        if not app_db.account_identity_exists(account):
            return account
    raise RuntimeError("暂时无法生成可用账号，请稍后再试")


@app.route('/api/web/account/random', methods=['GET', 'POST'])
def web_random_account():
    """生成一个未被注册的网页账号。"""
    try:
        return jsonify({"success": True, "account": _generate_unique_web_account()})
    except Exception as e:
        logger.error(f"生成随机账号出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/register', methods=['POST'])
def web_register():
    """Register by verified phone number and assign a numeric account ID automatically."""
    try:
        import secrets
        data = request.get_json(silent=True) or {}
        password = str(data.get('password', ''))
        phone = data.get('phone', '').strip()
        verification_code = data.get('verification_code', '').strip()
        privacy_consent = data.get('privacy_consent') is True
        if not phone or not password:
            return jsonify({"success": False, "error": "请填写手机号和密码"}), 400
        if not privacy_consent:
            return jsonify({"success": False, "error": "请阅读并同意用户协议和隐私政策"}), 400
        if not re.fullmatch(r"1[0-9]{10}", phone):
            return jsonify({"success": False, "error": "请输入正确的11位手机号"}), 400
        if not re.fullmatch(r"[0-9]{6}", verification_code):
            return jsonify({"success": False, "error": "请输入6位短信验证码"}), 400
        if not password_meets_policy(password):
            return jsonify({"success": False, "error": PASSWORD_POLICY_MESSAGE}), 400
        if app_db.get_identity_user("phone", phone):
            return jsonify({"success": False, "error": "该手机号已注册，请直接登录或找回密码"}), 409
        if not phone_verification_service.verify_code(phone, "register", verification_code):
            return jsonify({"success": False, "error": "验证码错误或已过期"}), 401
        salt = secrets.token_hex(16)
        pwd_hash = _hash_password(password, salt)
        profile = {
            "password_salt": salt,
            "password_hash": pwd_hash,
            "legal_consents": {
                "privacy_and_agreement": {
                    "version": LEGAL_POLICY_VERSION,
                    "accepted_at": utc_now().isoformat(),
                }
            },
        }
        account = ""
        user_id = 0
        for _ in range(5):
            account = _generate_unique_web_account()
            try:
                user_id = app_db.create_phone_registered_user(account, phone, profile)
                break
            except ValueError as exc:
                if str(exc) != "账号 ID 已被占用":
                    raise
        if not user_id:
            raise RuntimeError("暂时无法生成可用账号 ID，请稍后再试")
        old_uid = session.get('web_user_id')
        if old_uid and int(old_uid) != int(user_id):
            _merge_web_user(int(old_uid), int(user_id))
        session['web_user_id'] = user_id
        return jsonify({"success": True, "user_id": user_id, "account": account})
    except Exception as e:
        logger.error(f"注册出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


def _email_auth_enabled() -> bool:
    return os.environ.get("AUTH_MODE", "email").strip().lower() == "email"


def _normalized_email(value: str) -> str:
    email = str(value or "").strip().casefold()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
        raise ValueError("请输入有效的邮箱地址")
    return email


def _email_user(email: str):
    return app_db.get_identity_user("email", email)


@app.route('/api/web/email/send-code', methods=['POST'])
def web_email_send_code():
    if not _email_auth_enabled():
        return jsonify({"success": False, "error": "当前环境未启用邮箱登录"}), 404
    try:
        data = request.get_json(silent=True) or {}
        email = _normalized_email(data.get("email"))
        purpose = str(data.get("purpose", "")).strip()
        if purpose not in {"register", "reset_password"}:
            return jsonify({"success": False, "error": "验证码用途无效"}), 400
        exists = bool(_email_user(email))
        if purpose == "register" and exists:
            return jsonify({"success": False, "error": "该邮箱已注册，请直接登录或找回密码"}), 409
        if purpose == "reset_password" and not exists:
            return jsonify({"success": True, "expires_in_seconds": email_verification_service.ttl})
        email_verification_service.send_code(email, purpose)
        return jsonify({"success": True, "expires_in_seconds": email_verification_service.ttl})
    except (ValueError, EmailError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/web/email/register', methods=['POST'])
def web_email_register():
    if not _email_auth_enabled():
        return jsonify({"success": False, "error": "当前环境未启用邮箱登录"}), 404
    try:
        data = request.get_json(silent=True) or {}
        email = _normalized_email(data.get("email"))
        code = str(data.get("verification_code", "")).strip()
        password = str(data.get("password", ""))
        if data.get("privacy_consent") is not True:
            return jsonify({"success": False, "error": "请阅读并同意用户协议和隐私政策"}), 400
        if not re.fullmatch(r"\d{6}", code):
            return jsonify({"success": False, "error": "请填写6位验证码"}), 400
        if not password_meets_policy(password):
            return jsonify({"success": False, "error": PASSWORD_POLICY_MESSAGE}), 400
        if _email_user(email):
            return jsonify({"success": False, "error": "该邮箱已注册，请直接登录"}), 409
        if not email_verification_service.verify_code(email, "register", code):
            return jsonify({"success": False, "error": "验证码错误或已过期"}), 401
        from core.datastore import Membership, User, UserIdentity
        with app_db.session_scope() as db_session:
            user = User(public_id=str(uuid.uuid4()), display_name=email.split("@", 1)[0][:120], profile_json=json.dumps({"password_hash": generate_password_hash(password), "password_hash_scheme": "werkzeug", "email_verified_at": utc_now().isoformat(), "legal_consents": {"privacy_and_agreement": {"version": LEGAL_POLICY_VERSION, "accepted_at": utc_now().isoformat()}}}, ensure_ascii=False))
            db_session.add(user); db_session.flush()
            db_session.add_all((UserIdentity(user_id=user.id, source="email", external_id=email), Membership(user_id=user.id, level="normal", entitlements_json="{}")))
            db_session.flush(); user_id = int(user.id)
        old_uid = session.get("web_user_id")
        if old_uid and int(old_uid) != user_id:
            _merge_web_user(int(old_uid), user_id)
        session["web_user_id"] = user_id
        return jsonify({"success": True, "user_id": user_id, "email": email})
    except (ValueError, EmailError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/web/email/login', methods=['POST'])
def web_email_login():
    if not _email_auth_enabled():
        return jsonify({"success": False, "error": "当前环境未启用邮箱登录"}), 404
    try:
        data = request.get_json(silent=True) or {}
        email = _normalized_email(data.get("email")); password = str(data.get("password", ""))
        user = _email_user(email)
        if not user or not check_password_hash(_read_profile(user).get("password_hash", ""), password):
            return jsonify({"success": False, "error": "邮箱或密码不正确"}), 401
        session["web_user_id"] = int(user["id"])
        return jsonify({"success": True, "user_id": user["id"], "email": email})
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/web/email/password/reset', methods=['POST'])
def web_email_password_reset():
    if not _email_auth_enabled():
        return jsonify({"success": False, "error": "当前环境未启用邮箱登录"}), 404
    try:
        data = request.get_json(silent=True) or {}
        email = _normalized_email(data.get("email")); code = str(data.get("verification_code", "")).strip(); password = str(data.get("new_password", ""))
        if not re.fullmatch(r"\d{6}", code):
            return jsonify({"success": False, "error": "请填写6位验证码"}), 400
        if not password_meets_policy(password):
            return jsonify({"success": False, "error": PASSWORD_POLICY_MESSAGE}), 400
        user = _email_user(email)
        if not user or not email_verification_service.verify_code(email, "reset_password", code):
            return jsonify({"success": False, "error": "验证码错误或已过期"}), 401
        from core.datastore import User
        with app_db.session_scope() as db_session:
            row = db_session.get(User, int(user["id"])); profile = _read_profile({"profile_json": row.profile_json}); profile["password_hash"] = generate_password_hash(password); profile["password_hash_scheme"] = "werkzeug"; row.profile_json = json.dumps(profile, ensure_ascii=False)
        return jsonify({"success": True})
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

@app.route('/api/web/status', methods=['GET'])
def web_status():
    """检查当前用户注册状态"""
    user_id = session.get('web_user_id')
    status = {"registered": False, "user_id": user_id}
    if user_id:
        user = app_db.get_user(user_id)
        if user:
            profile = _read_profile(user)
            status["display_name"] = user.get('display_name', '')
            status["has_password"] = bool(profile.get('password_hash'))
            status["phone"] = user.get('phone', '') or ''
            status["registered"] = status["has_password"] or bool(status["phone"])
            status["is_guest"] = not status["registered"]
    return jsonify({"success": True, "status": status})


@app.route('/api/web/login', methods=['POST'])
def web_login():
    """使用账号或已验证手机号与密码登录。"""
    try:
        data = request.get_json(silent=True) or {}
        account = data.get('account', '').strip()
        password = str(data.get('password', ''))
        if not account:
            return jsonify({"success": False, "error": "请输入账号或手机号"}), 400
        if not password:
            return jsonify({"success": False, "error": "请输入密码"}), 400
        is_phone_login = bool(re.fullmatch(r"1[0-9]{10}", account))
        if is_phone_login:
            user = app_db.get_identity_user("phone", account)
            # An 11-digit account ID is valid too. Phone lookup remains first as specified.
            if not user:
                user = app_db.get_account_user(account)
        else:
            user = app_db.get_account_user(account)
        if not user:
            return jsonify({"success": False, "error": "账号或手机号不存在，请先注册"}), 404
        profile = _read_profile(user)
        if not profile.get('password_hash'):
            return jsonify({"success": False, "error": "该账号尚未设置密码，请使用账号完成密码设置"}), 400
        if _hash_password(password, profile.get('password_salt', '')) != profile['password_hash']:
            return jsonify({"success": False, "error": "账号或密码不正确"}), 401
        user_id = user['id']
        old_uid = session.get('web_user_id')
        if old_uid and int(old_uid) != int(user_id):
            _merge_web_user(int(old_uid), int(user_id))
        session['web_user_id'] = user_id
        user = app_db.get_user(user_id)
        membership = app_db.get_membership(user_id)
        return jsonify({"success": True, "user_id": user_id, "display_name": (user or {}).get("display_name", ""), "membership": membership})
    except Exception as e:
        logger.error(f"登录出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/logout', methods=['POST'])
def web_logout():
    """退出当前网页登录会话，保留账号和历史数据。"""
    session.pop('web_user_id', None)
    return jsonify({"success": True})


@app.route('/api/web/user/delete-account', methods=['POST'])
def web_delete_account():
    """网页端账号注销：密码与明确文案二次确认后匿名化可删除资料。"""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    data = request.get_json(silent=True) or {}
    confirm_text = str(data.get("confirm_text", "")).strip()
    if confirm_text.upper() != "DELETE ACCOUNT" and confirm_text != "注销账号":
        return jsonify({"success": False, "error": "请输入“注销账号”确认操作"}), 400
    user = app_db.get_user(user_id)
    profile = _read_profile(user)
    password = data.get("password", "")
    if not _verify_web_password(profile, password):
        return jsonify({"success": False, "error": "当前密码不正确"}), 401
    avatar = profile.get("avatar", "")
    file_paths = app_db.anonymize_user(int(user_id))
    if avatar:
        file_paths.append(_safe_join(DATA_DIR, "web_avatars", os.path.basename(avatar)))
    _remove_managed_files(file_paths)
    session.clear()
    return jsonify({"success": True})


def _merge_web_user(from_uid: int, to_uid: int):
    try:
        from sqlalchemy import select
        from core.datastore import Child, Order, BookTask, User
        with app_db.session_scope() as sess:
            for o in sess.scalars(select(Order).where(Order.user_id == from_uid)).all():
                o.user_id = to_uid
            for t in sess.scalars(select(BookTask).where(BookTask.user_id == from_uid)).all():
                t.user_id = to_uid
            target_children = sess.scalars(
                select(Child).where(Child.user_id == to_uid, Child.status == "active")
            ).all()
            target_by_name = {
                str(child.name or "").strip().casefold(): child
                for child in target_children
                if str(child.name or "").strip()
            }
            for child in sess.scalars(select(Child).where(Child.user_id == from_uid)).all():
                key = str(child.name or "").strip().casefold()
                target = target_by_name.get(key) if child.status == "active" else None
                if target:
                    for task in sess.scalars(select(BookTask).where(BookTask.child_id == child.id)).all():
                        task.child_id = target.id
                    if not str(target.age or "").strip():
                        target.age = child.age
                    if not str(target.gender or "").strip():
                        target.gender = child.gender
                    target.profile_json = json.dumps(
                        app_db._merge_child_profile(
                            json.loads(target.profile_json or "{}"),
                            json.loads(child.profile_json or "{}"),
                            overwrite=False,
                        ),
                        ensure_ascii=False,
                    )
                    child.status = "merged"
                else:
                    child.user_id = to_uid
                    if key and child.status == "active":
                        target_by_name[key] = child
            from_user = sess.get(User, from_uid)
            to_user = sess.get(User, to_uid)
            if from_user and to_user:
                from_profile = _read_profile({"profile_json": from_user.profile_json})
                to_profile = _read_profile({"profile_json": to_user.profile_json})
                existing_ids = {item.get("id") for item in _profile_addresses(to_profile)}
                merged_addresses = _profile_addresses(to_profile)
                for addr in _profile_addresses(from_profile):
                    if addr.get("id") not in existing_ids:
                        addr["is_default"] = bool(addr.get("is_default")) and not any(x.get("is_default") for x in merged_addresses)
                        merged_addresses.append(addr)
                if merged_addresses and not any(item.get("is_default") for item in merged_addresses):
                    merged_addresses[0]["is_default"] = True
                to_profile["shipping_addresses"] = merged_addresses
                if not to_profile.get("avatar") and from_profile.get("avatar"):
                    to_profile["avatar"] = from_profile.get("avatar")
                to_user.profile_json = json.dumps(to_profile, ensure_ascii=False)
    except Exception as e:
        logger.error(f"合并用户数据失败: {e}")


@app.route('/api/web/feedback', methods=['POST'])
def web_feedback():
    try:
        data = request.get_json(silent=True) or {}
        content = data.get('content', '').strip()
        contact = data.get('contact', '').strip()
        if not content:
            return jsonify({"success": False, "error": "反馈内容不能为空"}), 400
        from core.datastore import Feedback
        with app_db.session_scope() as sess:
            row = Feedback(user_id=session.get("web_user_id", 0), content=content, contact=contact)
            sess.add(row); sess.flush()
            fb_id = row.id
        user_id = session.get("web_user_id")
        user = app_db.get_user(user_id) if user_id else None
        feedback_notifications.customer_feedback(
            fb_id,
            user_id,
            (user or {}).get("display_name", ""),
            content,
            contact,
            "网页端",
        )
        return jsonify({"success": True, "id": fb_id})
    except Exception as e:
        logger.error(f"反馈提交出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/svip-tech-support', methods=['GET'])
def web_svip_tech_support():
    """仅向有效 SVIP 用户提供技术支持联系邮箱。"""
    user_id = session.get("web_user_id")
    if not user_id:
        return jsonify({"success": False, "error": "请先登录后使用专属技术支持"}), 401
    if entitlement_service.get_for_user(user_id).get("level") != "svip":
        return jsonify({"success": False, "error": "专属技术支持仅对 SVIP 用户开放", "svip_only": True}), 403
    return jsonify({
        "success": True,
        "email": SVIP_TECH_SUPPORT_EMAIL,
        "notice": "这是技术人员私人邮箱，仅用于 SVIP 技术支持，请勿转发或公开。",
    })


@app.route('/api/web/user/me', methods=['GET'])
def web_user_me():
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "user": None})
    user = app_db.get_user(user_id)
    membership = app_db.get_membership(user_id)
    info = {"id": user_id, "display_name": "", "account": "", "email": "", "phone": "",
            "has_password": False, "avatar": "", "is_guest": True}
    if user:
        profile = _read_profile(user)
        info["display_name"] = user.get("display_name", "")
        info["phone"] = user.get("phone", "") or ""
        info["email"] = app_db.get_user_identity_value(int(user_id), "email")
        info["has_password"] = bool(profile.get("password_hash"))
        info["avatar"] = profile.get("avatar", "")
        info["is_guest"] = not info["has_password"] and not info["phone"]
        if info["has_password"]:
            info["account"] = app_db.get_user_account_id(int(user_id)) or info["display_name"]
    return jsonify({"success": True, "user": info, "membership": membership})


@app.route('/api/web/user/account-id', methods=['POST'])
def web_set_account_id():
    """Allow a signed-in user to replace the automatically assigned account ID."""
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    data = request.get_json(silent=True) or {}
    account = str(data.get("account", "")).strip()
    account_error = _validate_web_account(account)
    if account_error:
        return jsonify({"success": False, "error": account_error}), 400
    try:
        if not app_db.update_user_account_id(int(user_id), account):
            return jsonify({"success": False, "error": "该账号 ID 已被使用，请换一个"}), 409
        return jsonify({"success": True, "account": account})
    except KeyError:
        return jsonify({"success": False, "error": "用户不存在"}), 404
    except Exception as exc:
        logger.error("设置账号 ID 出错: %s", exc)
        return jsonify({"success": False, "error": "设置账号 ID 失败，请稍后再试"}), 500


@app.route('/api/web/user/addresses', methods=['GET'])
def web_user_addresses():
    user_id = session.get('web_user_id')
    if not user_id:
        return jsonify({"success": False, "error": "请先初始化会话"}), 401
    user = app_db.get_user(user_id)
    return jsonify({"success": True, "addresses": _profile_addresses(_read_profile(user))})


@app.route('/api/web/user/addresses', methods=['POST'])
def web_save_user_address():
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先初始化会话"}), 401
        data = request.get_json(silent=True) or {}

        def update(profile):
            addresses = _profile_addresses(profile)
            address_id = str(data.get("id", "")).strip()
            existing_index = next((idx for idx, item in enumerate(addresses) if item.get("id") == address_id), None)
            address = _clean_shipping_address(data, address_id if existing_index is not None else "")
            if not addresses:
                address["is_default"] = True
            if address.get("is_default"):
                for item in addresses:
                    item["is_default"] = False
            if existing_index is None:
                addresses.append(address)
            else:
                addresses[existing_index] = address
            if addresses and not any(item.get("is_default") for item in addresses):
                addresses[0]["is_default"] = True
            profile["shipping_addresses"] = addresses
            return address

        address = _write_user_profile(int(user_id), update)
        user = app_db.get_user(user_id)
        return jsonify({"success": True, "address": address, "addresses": _profile_addresses(_read_profile(user))})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logger.error(f"保存收货地址出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/user/addresses/<address_id>/default', methods=['POST'])
def web_set_default_user_address(address_id):
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先初始化会话"}), 401

        def update(profile):
            addresses = _profile_addresses(profile)
            found = False
            for item in addresses:
                is_target = item.get("id") == address_id
                item["is_default"] = is_target
                found = found or is_target
            if not found:
                raise KeyError("收货地址不存在")
            profile["shipping_addresses"] = addresses

        _write_user_profile(int(user_id), update)
        user = app_db.get_user(user_id)
        return jsonify({"success": True, "addresses": _profile_addresses(_read_profile(user))})
    except KeyError as e:
        return jsonify({"success": False, "error": str(e)}), 404
    except Exception as e:
        logger.error(f"设置默认收货地址出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/user/addresses/<address_id>', methods=['DELETE'])
def web_delete_user_address(address_id):
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先初始化会话"}), 401

        def update(profile):
            addresses = _profile_addresses(profile)
            new_addresses = [item for item in addresses if item.get("id") != address_id]
            if len(new_addresses) == len(addresses):
                raise KeyError("收货地址不存在")
            if new_addresses and not any(item.get("is_default") for item in new_addresses):
                new_addresses[0]["is_default"] = True
            profile["shipping_addresses"] = new_addresses

        _write_user_profile(int(user_id), update)
        user = app_db.get_user(user_id)
        return jsonify({"success": True, "addresses": _profile_addresses(_read_profile(user))})
    except KeyError as e:
        return jsonify({"success": False, "error": str(e)}), 404
    except Exception as e:
        logger.error(f"删除收货地址出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/user/password', methods=['POST'])
def web_change_password():
    """通过原密码或当前账号已验证手机号的验证码修改密码。"""
    try:
        import secrets
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先登录"}), 401
        data = request.get_json(silent=True) or {}
        verification_method = data.get('verification_method', 'password').strip()
        old_pwd = str(data.get('old_password', ''))
        verification_code = data.get('verification_code', '').strip()
        new_pwd = str(data.get('new_password', ''))
        if not password_meets_policy(new_pwd):
            return jsonify({"success": False, "error": PASSWORD_POLICY_MESSAGE}), 400

        user = app_db.get_user(int(user_id))
        if not user:
            return jsonify({"success": False, "error": "用户不存在"}), 404
        if _is_internal_test_account(user_id):
            return jsonify({"success": False, "error": "内测账号禁止修改密码"}), 403
        profile = _read_profile(user)
        last_changed_at = profile.get("password_changed_at")
        if last_changed_at:
            try:
                last_changed_time = datetime.fromisoformat(str(last_changed_at))
                if last_changed_time.tzinfo is not None:
                    last_changed_time = last_changed_time.replace(tzinfo=None)
                next_change_at = last_changed_time + timedelta(days=30)
                if utc_now() < next_change_at:
                    return jsonify({
                        "success": False,
                        "error": "密码每30天仅可修改一次",
                        "next_change_at": next_change_at.isoformat(),
                    }), 429
            except (TypeError, ValueError):
                logger.warning("用户 %s 的 password_changed_at 格式无效", user_id)
        if verification_method == "password":
            if not profile.get('password_hash'):
                return jsonify({"success": False, "error": "当前账号没有原密码，请使用手机验证码"}), 400
            if not _verify_web_password(profile, old_pwd):
                return jsonify({"success": False, "error": "原密码不正确"}), 401
        elif verification_method == "sms":
            phone = (user.get("phone") or "").strip()
            if not re.match(r'^1[0-9]{10}$', phone):
                return jsonify({"success": False, "error": "当前账号尚未绑定手机号"}), 400
            if not re.match(r'^[0-9]{6}$', verification_code):
                return jsonify({"success": False, "error": "请输入6位短信验证码"}), 400
            if not phone_verification_service.verify_code(phone, "change_password", verification_code):
                return jsonify({"success": False, "error": "验证码错误或已过期"}), 401
        else:
            return jsonify({"success": False, "error": "不支持的密码验证方式"}), 400

        from core.datastore import User
        with app_db.session_scope() as sess:
            u = sess.get(User, int(user_id))
            if not u:
                return jsonify({"success": False, "error": "用户不存在"}), 404
            profile = _read_profile({"profile_json": u.profile_json})
            if profile.get("password_hash_scheme") == "werkzeug":
                profile['password_hash'] = generate_password_hash(new_pwd)
            else:
                salt = secrets.token_hex(16)
                profile['password_salt'] = salt
                profile['password_hash'] = _hash_password(new_pwd, salt)
            profile['password_changed_at'] = utc_now().isoformat()
            profile.pop('password_text', None)  # 清除历史明文密码
            u.profile_json = json.dumps(profile, ensure_ascii=False)
        return jsonify({"success": True, "verification_method": verification_method})
    except Exception as e:
        logger.error(f"修改密码出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/user/bind-phone', methods=['POST'])
def web_bind_phone():
    """绑定用于手机号密码登录和找回密码的手机号。"""
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先登录"}), 401
        data = request.get_json(silent=True) or {}
        phone = data.get('phone', '').strip()
        verification_code = data.get('verification_code', '').strip()
        if not re.match(r'^1[0-9]{10}$', phone):
            return jsonify({"success": False, "error": "请输入正确的11位手机号"}), 400
        existing_owner = app_db.get_identity_user("phone", phone)
        if existing_owner and int(existing_owner["id"]) != int(user_id):
            bound_account = (existing_owner.get("display_name") or f"账号 #{existing_owner['id']}").strip()
            if not verification_code:
                return jsonify({
                    "success": False,
                    "error": f"该手机号已绑定账号“{bound_account}”",
                    "requires_verification": True,
                    "bound_account": bound_account,
                }), 409
            if not re.match(r"^[0-9]{6}$", verification_code):
                return jsonify({"success": False, "error": "请输入6位短信验证码"}), 400
            if not phone_verification_service.verify_code(phone, "transfer_phone", verification_code):
                return jsonify({"success": False, "error": "验证码错误或已过期"}), 401
            if not app_db.transfer_identity(int(user_id), "phone", phone):
                return jsonify({"success": False, "error": "手机号绑定状态已变化，请重新尝试"}), 409
            return jsonify({"success": True, "phone": phone, "transferred": True})

        # 先占用手机号身份，避免写入用户资料后才发现手机号属于其他账号。
        if not app_db.attach_identity(int(user_id), "phone", phone):
            return jsonify({"success": False, "error": "该手机号已绑定其他账号，请重新尝试"}), 409
        from core.datastore import User
        with app_db.session_scope() as sess:
            u = sess.get(User, int(user_id))
            if not u:
                return jsonify({"success": False, "error": "用户不存在"}), 404
            u.phone = phone
        return jsonify({"success": True, "phone": phone})
    except Exception as e:
        logger.error(f"绑定手机号出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/phone/send-code', methods=['POST'])
def web_send_phone_code():
    """Send verification codes for registration, password changes, and phone transfer."""
    data = request.get_json(silent=True) or {}
    phone = data.get("phone", "").strip()
    purpose = data.get("purpose", "").strip()
    if purpose not in {"register", "change_password", "reset_password", "transfer_phone"}:
        return jsonify({"success": False, "error": "验证码用途不正确"}), 400

    user_id = session.get("web_user_id")
    if purpose == "register":
        if not re.match(r"^1[0-9]{10}$", phone):
            return jsonify({"success": False, "error": "手机号格式不正确"}), 400
        if app_db.get_identity_user("phone", phone):
            return jsonify({"success": False, "error": "该手机号已注册，请直接登录或找回密码"}), 409
        try:
            phone_verification_service.send_code(phone, purpose, _client_ip())
            return jsonify({"success": True, "expires_in_seconds": SMS_CODE_TTL_SECONDS})
        except SmsError as exc:
            return jsonify({"success": False, "error": str(exc)}), 503
    if purpose == "reset_password":
        if not re.match(r"^1[0-9]{10}$", phone):
            return jsonify({"success": False, "error": "手机号格式不正确"}), 400
        reset_user = app_db.get_identity_user("phone", phone)
        if not reset_user:
            return jsonify({"success": False, "error": "该手机号未绑定账号"}), 404
        if _is_internal_test_account(reset_user["id"]):
            return jsonify({"success": False, "error": "内测账号禁止修改密码"}), 403
        try:
            phone_verification_service.send_code(phone, purpose, _client_ip())
            return jsonify({"success": True, "expires_in_seconds": SMS_CODE_TTL_SECONDS})
        except SmsError as exc:
            return jsonify({"success": False, "error": str(exc)}), 503
    if not user_id:
        return jsonify({"success": False, "error": "请先登录"}), 401
    if purpose == "transfer_phone":
        if not re.match(r"^1[0-9]{10}$", phone):
            return jsonify({"success": False, "error": "手机号格式不正确"}), 400
        existing_owner = app_db.get_identity_user("phone", phone)
        if not existing_owner or int(existing_owner["id"]) == int(user_id):
            return jsonify({"success": False, "error": "该手机号当前无需迁移"}), 400
        try:
            phone_verification_service.send_code(phone, purpose, _client_ip())
            return jsonify({"success": True, "expires_in_seconds": SMS_CODE_TTL_SECONDS})
        except SmsError as exc:
            return jsonify({"success": False, "error": str(exc)}), 503
    user = app_db.get_user(int(user_id))
    if purpose == "change_password" and user and _is_internal_test_account(user_id):
        return jsonify({"success": False, "error": "内测账号禁止修改密码"}), 403
    phone = ((user or {}).get("phone") or "").strip()
    if not re.match(r"^1[0-9]{10}$", phone):
        return jsonify({"success": False, "error": "当前账号尚未绑定手机号"}), 400
    try:
        phone_verification_service.send_code(phone, purpose, _client_ip())
        response = {"success": True, "expires_in_seconds": SMS_CODE_TTL_SECONDS}
        response["masked_phone"] = f"{phone[:3]}****{phone[-4:]}"
        return jsonify(response)
    except SmsError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503


@app.route('/api/web/password/reset', methods=['POST'])
def web_reset_password():
    """通过已绑定手机号收到的短信验证码重置密码，无需登录。"""
    try:
        import secrets

        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "")).strip()
        verification_code = str(data.get("verification_code", "")).strip()
        new_password = str(data.get("new_password", ""))
        if not re.match(r"^1[0-9]{10}$", phone):
            return jsonify({"success": False, "error": "请输入正确的11位手机号"}), 400
        if not re.match(r"^[0-9]{6}$", verification_code):
            return jsonify({"success": False, "error": "请输入6位短信验证码"}), 400
        if not password_meets_policy(new_password):
            return jsonify({"success": False, "error": PASSWORD_POLICY_MESSAGE}), 400
        user = app_db.get_identity_user("phone", phone)
        if not user:
            return jsonify({"success": False, "error": "该手机号未绑定账号"}), 404
        if _is_internal_test_account(user["id"]):
            return jsonify({"success": False, "error": "内测账号禁止修改密码"}), 403
        if not phone_verification_service.verify_code(phone, "reset_password", verification_code):
            return jsonify({"success": False, "error": "验证码错误或已过期"}), 401

        from core.datastore import User
        with app_db.session_scope() as sess:
            db_user = sess.get(User, int(user["id"]))
            if not db_user:
                return jsonify({"success": False, "error": "用户不存在"}), 404
            profile = _read_profile({"profile_json": db_user.profile_json})
            salt = secrets.token_hex(16)
            profile["password_salt"] = salt
            profile["password_hash"] = _hash_password(new_password, salt)
            profile["password_changed_at"] = utc_now().isoformat()
            profile.pop("password_text", None)
            db_user.profile_json = json.dumps(profile, ensure_ascii=False)
        return jsonify({"success": True})
    except Exception as exc:
        logger.error("找回密码出错: %s", exc)
        return jsonify({"success": False, "error": "密码重置失败，请稍后再试"}), 500


@app.route('/api/web/avatar', methods=['POST'])
def web_avatar_upload():
    """上传头像"""
    try:
        user_id = session.get('web_user_id')
        if not user_id:
            return jsonify({"success": False, "error": "请先登录"}), 401
        f = request.files.get('file')
        if not f or not f.filename:
            return jsonify({"success": False, "error": "请选择图片"}), 400
        ext = f.filename.rsplit('.', 1)[1].lower() if '.' in f.filename else ''
        if ext not in ALLOWED_EXTENSIONS:
            return jsonify({"success": False, "error": "仅支持图片格式"}), 400
        avatar_dir = _safe_join(DATA_DIR, "web_avatars")
        os.makedirs(avatar_dir, exist_ok=True)
        fname = f"u{user_id}_{int(time.time())}.{ext}"
        avatar_path = _safe_join(avatar_dir, fname)
        f.save(avatar_path)
        # 扩展名可伪造，先验证是真实图片再过内容审核
        if not _verify_image_file(avatar_path):
            os.remove(avatar_path)
            return jsonify({"success": False, "error": "上传文件不是有效图片"}), 400
        review = photo_moderation.review(avatar_path)
        if not review.allowed:
            os.remove(avatar_path)
            return jsonify({"success": False, "error": review.reason}), 400
        from core.datastore import User
        with app_db.session_scope() as sess:
            u = sess.get(User, int(user_id))
            if u:
                profile = _read_profile({"profile_json": u.profile_json})
                profile['avatar'] = fname
                u.profile_json = json.dumps(profile, ensure_ascii=False)
        return jsonify({"success": True, "avatar": fname, "url": f"/api/web/avatar/file/{fname}"})
    except Exception as e:
        logger.error(f"头像上传出错: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/web/avatar/file/<filename>', methods=['GET'])
def web_avatar_file(filename):
    filename = os.path.basename(filename)
    return send_from_directory(_safe_join(DATA_DIR, "web_avatars"), filename)


@app.route('/api/web/avatar/check', methods=['GET'])
def web_avatar_check():
    """检查是否有孩子缓存的卡通头像"""
    child_name = request.args.get('child_name', '').strip()
    user_id = session.get("web_user_id")
    if not child_name or not user_id:
        return jsonify({"success": False, "cached": False})
    import hashlib
    child_hash = hashlib.md5(f"{user_id}:{child_name}".encode()).hexdigest()[:12]
    av_dir = _safe_join(DATA_DIR, "avatars")
    av_idx = _safe_join(av_dir, "index.json")
    if os.path.exists(av_idx):
        try:
            with open(av_idx, 'r', encoding='utf-8') as f:
                idx = json.load(f)
            if child_hash in idx:
                av_path = _safe_join(av_dir, idx[child_hash]["avatar_path"])
                if os.path.exists(av_path):
                    return jsonify({
                        "success": True, "cached": True,
                        "child_name": idx[child_hash].get("child_name", ""),
                        "avatar_url": f"/api/web/avatar/cached/{child_hash}.png",
                        "updated_at": idx[child_hash].get("updated_at", "")
                    })
        except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
            # 缓存索引异常按「无缓存」处理，不影响主流程
            logger.warning("读取头像缓存索引失败: %s", exc)
    return jsonify({"success": True, "cached": False})


@app.route('/api/web/avatar/cached/<filename>', methods=['GET'])
def web_avatar_cached(filename):
    filename = os.path.basename(filename)
    return send_from_directory(_safe_join(DATA_DIR, "avatars"), filename)


@app.route('/api/web/prices', methods=['GET'])
def web_prices():
    return jsonify({"success": True, "prices": list_book_prices()})


@app.route('/api/web/calc-price', methods=['GET'])
def web_calc_price():
    try:
        pc = int(request.args.get("page_count", 12))
        edition = request.args.get("edition", "electronic")
        if edition != "electronic":
            return jsonify({"success": False, "error": "Only digital storybooks are available."}), 400
        binding_type = str(request.args.get("binding_type", "") or "").strip().lower()
        if edition == "physical" and not binding_type:
            raise ValueError("请选择装订方式：无线精装或蝴蝶对裱")
        price = get_book_price(pc, edition=edition, binding_type=binding_type)
        return jsonify({
            "success": True,
            "page_count": price.page_count,
            "amount_cents": price.amount_cents,
            "edition": edition,
            "electronic_amount_cents": price.amount_cents,
        })
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


# ============================================
# 后台管理路由 - 实物发货与印刷配置
# ============================================

@app.route('/api/admin/config/print', methods=['GET'])
@_admin_api_required
def admin_get_print_config():
    """获取印刷配置"""
    config = app_db.get_print_config()
    return jsonify({"success": True, "config": config})


@app.route('/api/admin/config/print', methods=['POST'])
@_admin_api_required
def admin_update_print_config():
    """更新印刷配置"""
    data = request.get_json(silent=True) or {}
    app_db.update_print_config(data)
    return jsonify({"success": True, "config": app_db.get_print_config()})


@app.route('/api/admin/print-shops', methods=['GET'])
@_admin_api_required
def admin_list_print_shops():
    return jsonify({"success": True, "print_shops": app_db.list_print_shops()})


@app.route('/api/admin/print-shops', methods=['POST'])
@_admin_api_required
def admin_create_print_shop():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求数据格式错误"}), 400
    username = str(data.get("username", "") or "").strip()
    password = str(data.get("password", "") or "")
    if not username or len(username) > 64 or len(password) < 8 or len(password) > 20:
        return jsonify({"success": False, "error": "新打印店必须设置账号，密码长度应为 8 至 20 位"}), 400
    if username.casefold() == str(ADMIN_USERNAME).casefold():
        return jsonify({"success": False, "error": "打印店账号不能使用管理员账号"}), 400
    if app_db.print_shop_username_exists(username):
        return jsonify({"success": False, "error": "打印店账号已存在"}), 409
    try:
        fields = validate_print_shop(data)
        fields = shipping_service.geocode_print_shop(fields)
    except (ValueError, ShippingQuoteError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    fields["username"] = username[:64]
    fields["password_hash"] = generate_password_hash(password)
    shop_id = app_db.create_print_shop(**fields)
    return jsonify({
        "success": True,
        "print_shop": app_db.get_print_shop(shop_id),
    }), 201


@app.route('/api/admin/print-shops/<int:shop_id>', methods=['PUT'])
@_admin_api_required
def admin_update_print_shop(shop_id):
    existing = app_db.get_print_shop(shop_id)
    if not existing:
        return jsonify({"success": False, "error": "打印店不存在"}), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求数据格式错误"}), 400
    username = str(data.get("username", "") or "").strip()
    password = str(data.get("password", "") or "")
    if username:
        if len(username) > 64:
            return jsonify({"success": False, "error": "打印店账号不能超过64位"}), 400
        if username.casefold() == str(ADMIN_USERNAME).casefold():
            return jsonify({"success": False, "error": "打印店账号不能使用管理员账号"}), 400
        if app_db.print_shop_username_exists(username, exclude_shop_id=shop_id):
            return jsonify({"success": False, "error": "打印店账号已存在"}), 409
    if password and (len(password) < 8 or len(password) > 20):
        return jsonify({"success": False, "error": "密码长度应为 8 至 20 位"}), 400
    if password and not username and not existing.get("username"):
        return jsonify({"success": False, "error": "设置密码前请先填写打印店账号"}), 400
    try:
        fields = validate_print_shop(data)
        fields = shipping_service.geocode_print_shop(fields)
    except (ValueError, ShippingQuoteError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    if username:
        fields["username"] = username
    if password:
        fields["password_hash"] = generate_password_hash(password)
    app_db.update_print_shop(shop_id, **fields)
    return jsonify({
        "success": True,
        "print_shop": app_db.get_print_shop(shop_id),
    })


@app.route('/api/admin/print-shops/<int:shop_id>/status', methods=['POST'])
@_admin_api_required
def admin_set_print_shop_status(shop_id):
    shop = app_db.get_print_shop(shop_id)
    if not shop:
        return jsonify({"success": False, "error": "打印店不存在"}), 404
    status = str((request.get_json(silent=True) or {}).get("status", "")).strip()
    if status not in {"active", "inactive"}:
        return jsonify({"success": False, "error": "打印店状态无效"}), 400
    app_db.update_print_shop(shop_id, status=status)
    return jsonify({"success": True, "print_shop": app_db.get_print_shop(shop_id)})


@app.route('/api/admin/orders/<int:order_id>/print-shop', methods=['POST'])
@_admin_api_required
def admin_set_order_print_shop(order_id):
    """管理员将实物订单分配给指定打印店；空值表示解除分配。"""
    order = app_db.get_order(order_id)
    if not order:
        return jsonify({"success": False, "error": "订单不存在"}), 404
    if order.get("edition") != "physical":
        return jsonify({"success": False, "error": "只有实物版订单可以分配打印店"}), 400
    task = app_db.get_book_task_by_order(order_id)
    if (
        not task
        or task.get("status") != "done"
        or not task.get("print_pdf_path")
        or not os.path.isfile(str(task["print_pdf_path"]))
    ):
        return jsonify({"success": False, "error": "印厂 PDF 尚未生成完成，暂不能分配打印店"}), 409
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求数据格式错误"}), 400
    raw_shop_id = data.get("print_shop_id")
    if raw_shop_id in (None, ""):
        shop_id = None
    else:
        try:
            shop_id = int(raw_shop_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "打印店无效"}), 400
        shop = app_db.get_print_shop(shop_id)
        if not shop or shop.get("status") != "active":
            return jsonify({"success": False, "error": "只能分配给启用中的打印店"}), 400
    app_db.update_order(order_id, print_shop_id=shop_id)
    app_db.record_audit_event(
        "admin",
        "order_print_shop_assigned",
        subject_type="order",
        subject_id=str(order_id),
        details={"print_shop_id": shop_id},
    )
    return jsonify({"success": True, "order": app_db.get_order(order_id)})


@app.route('/api/admin/orders/<int:order_id>/tracking', methods=['POST'])
@_admin_api_required
def admin_set_tracking(order_id):
    """后台填写快递信息"""
    data = request.get_json(silent=True) or {}
    company = str(data.get("tracking_company", "")).strip()
    number = str(data.get("tracking_number", "")).strip()
    if not company or not number:
        return jsonify({"success": False, "error": "快递公司和单号不能为空"}), 400
    order = app_db.get_order(order_id)
    if not order:
        return jsonify({"success": False, "error": "订单不存在"}), 404
    if order.get("edition") != "physical":
        return jsonify({"success": False, "error": "只有实物版订单可以录入物流"}), 400
    if order.get("status") not in {"completed", "shipped"}:
        return jsonify({"success": False, "error": "订单制作完成后才能录入物流"}), 409

    tracking_changed = (
        order.get("tracking_company") != company
        or order.get("tracking_number") != number
    )
    updates = {"tracking_company": company, "tracking_number": number}
    updates["status"] = "shipped"
    app_db.update_order(order_id, **updates)
    if tracking_changed:
        fulfillment_notifications.tracking_updated(order_id, company, number)
    return jsonify({"success": True, "message": "快递信息已更新"})


@app.route('/api/admin/orders', methods=['GET'])
@_admin_api_required
def admin_list_orders():
    """后台订单列表（含物流信息）"""
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    orders = app_db.list_paid_orders_with_tasks(limit=limit)
    result = []
    for o in orders:
        task = o.get("task")
        result.append({
            "id": o["id"],
            "order_no": o.get("order_no", ""),
            "user_id": o.get("user_id"),
            "status": o.get("status"),
            "amount_cents": o.get("amount_cents"),
            "bill": (o.get("metadata") or {}).get("shipping_quote"),
            "page_count": o.get("page_count"),
            "edition": o.get("edition", "electronic"),
            "tracking_company": o.get("tracking_company", ""),
            "tracking_number": o.get("tracking_number", ""),
            "paid_at": str(o.get("paid_at", "")) if o.get("paid_at") else None,
            "created_at": str(o.get("created_at", "")) if o.get("created_at") else None,
            "task_status": task.get("status") if task else None,
            "task_id": task.get("task_id") if task else None,
        })
    return jsonify({"success": True, "orders": result})



def start_server(host=SERVER_HOST, port=SERVER_PORT):
    """启动 Web 服务"""
    start_runtime_monitors()
    print("=" * 60)
    print("      📚 儿童绘本生成系统 - Web 服务")
    print("=" * 60)
    print(f"\n🌐 聊天界面:  http://{host}:{port}/")
    print(f"📥 下载接口:  http://{host}:{port}/download/<filename>")
    print("\n" + "=" * 60)
    print("\n💡 提示：")
    print("   1. 生产用户入口为企业微信「微信客服」/api/wecom/callback")
    print("   2. 本地联调请开启 MOCK_WECHAT_PAY、MOCK_WECOM 和 QUEUE_MODE=thread")
    print("\n" + "=" * 60 + "\n")

    try:
        app.run(host=host, port=port, debug=False, threaded=True)
    finally:
        stop_runtime_monitors()


if __name__ == '__main__':
    start_server()

