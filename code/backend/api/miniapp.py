# src/api/miniapp.py
# 微信小程序专用 API（第五阶段）
# ===================================================
# 说明：所有新增接口在此文件中实现，不修改已有 API。
# 依赖：复用 backend 下的业务服务层。

import json
import hashlib
import logging
import os
import random
import re
import secrets
import shutil
import time
import uuid
from functools import wraps
from typing import Any, Dict, Optional

import requests
from flask import Blueprint, Response, jsonify, request, send_file, current_app, stream_with_context
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from config import (
    ASR_MAX_AUDIO_BYTES,
    CLONE_MAX_AUDIO_BYTES,
    CLONE_MAX_WAIT_HOURS,
    DATA_DIR,
    ENABLE_VOICE_CLONE,
    PUBLIC_BASE_URL,
    SECRET_KEY,
    MOCK_WECHAT_PAY,
    WECHAT_PAY_ENABLED,
    ALLOWED_EXTENSIONS,
    VOICE_CLONE_RECORDING_TEXT,
    VOLCANO_CLONE_DEMO_TEXT,
    WECHAT_APP_ID,
    WECHAT_APP_SECRET,
    MINIAPP_SUBSCRIBE_PAYMENT_TEMPLATE_ID,
    MINIAPP_SUBSCRIBE_BOOK_READY_TEMPLATE_ID,
    MINIAPP_SUBSCRIBE_LOGISTICS_TEMPLATE_ID,
    MINIAPP_MOCK_LOGIN,
    SMS_CODE_TTL_SECONDS,
    LEGAL_POLICY_VERSION,
)
from book import BookGenerationService, BookReaderService
from book.creation_contract import CREATION_STORY_FIELDS, normalize_creation_story_fields
from core import (
    AdminNotificationService,
    BookRetentionService,
    AppDatabase,
    FeedbackNotificationService,
    FulfillmentNotificationService,
    GenerationQueue,
    PhotoModerationService,
    ShippingQuoteError,
    ShippingService,
    customer_shipping_quote,
    SHIPPING_DRAW_OPTIONS,
)
from core.time_utils import utc_now
from feedback import WeComCustomerService
from payment import (
    WeChatPayService,
    get_book_price,
    get_membership_plan,
    is_membership_product,
    list_book_prices,
    list_membership_plans,
    membership_price_for_user,
    VOICE_CLONE_BASE_CENTS,
    VOICE_CLONE_PRODUCT_CODE,
    SVIP_CLONE_DISCOUNT_OPTIONS,
    is_voice_clone_product,
    voice_clone_offer,
)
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
from user.password_policy import PASSWORD_POLICY_MESSAGE, password_meets_policy
from explain import (
    DEFAULT_VOICE,
    AsrError,
    AsrService,
    TtsService,
    VoiceCloneQueue,
    VoiceClonePurchaseMonitor,
    VoiceCloneService,
    is_valid_voice,
    list_voices,
    resolve_voice,
)


logger = logging.getLogger(__name__)

# ============================
# 小程序配置（从环境变量读取，不修改 config.py）
# ============================
_MINIAPP_APP_ID = os.environ.get("MINIAPP_APP_ID", WECHAT_APP_ID)
_MINIAPP_APP_SECRET = os.environ.get("MINIAPP_APP_SECRET", WECHAT_APP_SECRET)
_MINIAPP_TOKEN_TTL = 7 * 24 * 3600
# 每日暖句列表
_DAILY_QUOTES = [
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
    "今天的运气一定不会太差，因为努力的人运气都好 🍀",
    "你的每一次坚持，都会变成未来的礼物 🎁",
]


MINIAPP_AUDIO_PREFIX = "/api/miniapp/audio"


def create_miniapp_blueprint(
    db: AppDatabase,
    book_service: BookGenerationService,
    tts_service: Optional[TtsService] = None,
    chat_agent=None,
    asr_service: Optional[AsrService] = None,
    clone_service: Optional[VoiceCloneService] = None,
    reader_media_scheduler=None,
    phone_verification_service: Optional[PhoneVerificationService] = None,
) -> Blueprint:
    """创建小程序 API Blueprint。

    音色、会员、语音讲解/提问、声音复刻的规则与网页端完全一致，
    共享 user/voice_profile.py 与 explain/ 下的服务，避免两端再次走偏。
    """
    bp = Blueprint("miniapp", __name__, url_prefix="/api/miniapp")
    serializer = URLSafeTimedSerializer(SECRET_KEY, salt="miniapp-token")
    media_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="miniapp-media")
    clone_discount_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="miniapp-voice-clone-discount")
    shipping_draw_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="miniapp-shipping-draw")
    entitlement_svc = EntitlementService(db)
    book_retention_svc = BookRetentionService(db)
    pay_svc = WeChatPayService(db)
    tts = tts_service or TtsService()
    asr_svc = asr_service or AsrService()
    clone_queue = VoiceCloneQueue(db, clone_service or VoiceCloneService())
    admin_notifications = AdminNotificationService(db)
    voice_clone_purchase_monitor = VoiceClonePurchaseMonitor(
        db, clone_queue, admin_notifications, enabled=False
    )
    feedback_notifications = FeedbackNotificationService()
    fulfillment_notifications = FulfillmentNotificationService(db)
    shipping_service = ShippingService(db)
    phone_verifier = phone_verification_service or PhoneVerificationService()

    def _clone_discount_payload(user_id: int, create: bool = False) -> Dict[str, Any]:
        """复用已保存的首次抽签结果，并按需重新签发短时支付令牌。"""
        draw = db.get_voice_clone_discount_draw(user_id)
        is_first_draw = False
        if create and not draw:
            discount_bps, _ = random.choice(SVIP_CLONE_DISCOUNT_OPTIONS)
            draw, is_first_draw = db.get_or_create_voice_clone_discount_draw(
                user_id, discount_bps
            )
        if not draw:
            return {}
        discount_bps = int(draw["discount_bps"])
        offer = voice_clone_offer("svip", discount_bps)
        token = clone_discount_serializer.dumps({
            "user_id": int(user_id), "level": "svip", "discount_bps": discount_bps,
            "draw_id": int(draw["id"]),
        })
        return {
            "discount_bps": discount_bps, "label": offer.discount_label,
            "amount_cents": offer.amount_cents, "draw_token": token,
            "expires_in_seconds": 1800, "is_first_draw": is_first_draw,
        }

    def _decode_shipping_draw(user_id: int, token: str) -> Dict[str, Any]:
        if not token:
            return {}
        try:
            payload = shipping_draw_serializer.loads(token, max_age=1800)
        except (BadSignature, SignatureExpired) as exc:
            raise ShippingQuoteError("运费抽签已过期，请重新抽取") from exc
        level = entitlement_svc.get_for_user(user_id).get("level", "normal")
        bps = int(payload.get("discount_bps", -1))
        if int(payload.get("user_id", 0)) != int(user_id) or payload.get("level") != level:
            raise ShippingQuoteError("运费抽签与当前账号不匹配")
        labels = dict(SHIPPING_DRAW_OPTIONS.get(level, ()))
        if bps not in labels:
            raise ShippingQuoteError("运费抽签结果无效")
        return {"discount_bps": bps, "label": labels[bps]}

    # 与网页端使用同一个 BookGenerationService；这里的队列只是小程序的
    # 入队适配层，任务状态以数据库为准，不另建业务状态机。
    generation_queue = GenerationQueue(book_service, lambda _task_id, _status: None)
    if chat_agent is None:
        from chat import ChatAgent

        chat_agent = ChatAgent()
    
    # ============================
    # Token 认证装饰器
    # ============================
    
    def _require_auth(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return jsonify({"error": "missing_token"}), 401
            token = auth[7:]
            try:
                data = serializer.loads(token, max_age=_MINIAPP_TOKEN_TTL)
            except Exception:
                return jsonify({"error": "invalid_token"}), 401
            user_id = data.get("user_id")
            if not user_id:
                return jsonify({"error": "invalid_token"}), 401
            user = db.get_user(user_id)
            if not user or user.get("status") != "active":
                return jsonify({"error": "user_disabled"}), 403
            kwargs["_user_id"] = user_id
            kwargs["_user"] = user
            kwargs["_openid"] = str(data.get("openid", "")).strip()
            return f(*args, **kwargs)
        return wrapper
    
    # ============================
    # 辅助函数
    # ============================
    
    def _wechat_code_to_openid(code: str) -> Optional[str]:
        if MINIAPP_MOCK_LOGIN:
            logger.warning("MINIAPP_MOCK_LOGIN=true，使用本地 Mock 登录")
            return f"mock_openid_{code[:16]}" if code else "mock_openid_dev"
        if not _MINIAPP_APP_ID or not _MINIAPP_APP_SECRET:
            logger.warning("MINIAPP_APP_ID/SECRET 未配置，使用 Mock openId")
            return f"mock_openid_{code[:16]}" if code else "mock_openid_dev"
        params = {
            "appid": _MINIAPP_APP_ID,
            "secret": _MINIAPP_APP_SECRET,
            "js_code": code,
            "grant_type": "authorization_code",
        }
        url = "https://api.weixin.qq.com/sns/jscode2session"
        try:
            resp = requests.get(url, params=params, timeout=10)
            data = resp.json()
            if "openid" in data:
                return data["openid"]
            logger.error("微信登录失败: %s", data.get("errmsg", ""))
        except requests.RequestException as exc:
            logger.error("微信登录网络错误: %s", exc)
        return None

    def _account_error(account: str) -> str:
        if not account:
            return "请填写账号"
        if not 3 <= len(account) <= 40:
            return "账号长度应为3至40个字符"
        if any(char.isspace() or ord(char) < 32 for char in account):
            return "账号不能包含空格或不可见字符"
        return ""

    def _password_hash(password: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex()

    def _account_token(user_id: int, openid: str = "") -> str:
        """账号登录同样携带小程序 OpenID，供 JSAPI 支付校验付款人。"""
        return serializer.dumps({"user_id": user_id, "openid": openid})

    def _account_login_openid(code: str) -> str:
        """获取本次账号会话的付款 OpenID，不将微信号永久绑定到账号。"""
        if not code:
            return ""
        openid = _wechat_code_to_openid(code)
        if not openid:
            raise ValueError("微信登录失败，无法发起支付")
        return openid

    def _account_user(account: str):
        """统一账号密码入口；历史端来源账号由数据库层兼容。"""
        return db.get_account_user(account)

    def _generate_account_id() -> str:
        """分配与网页端相同格式的八位数字账号。"""
        for _ in range(100):
            account = f"{secrets.randbelow(90_000_000) + 10_000_000:08d}"
            if not db.account_identity_exists(account):
                return account
        raise RuntimeError("暂时无法生成可用账号，请稍后再试")

    @staticmethod
    def _masked_phone(phone: str) -> str:
        return f"{phone[:3]}****{phone[-4:]}" if re.fullmatch(r"1[0-9]{10}", phone or "") else ""

    def _set_account_password(user_id: int, password: str) -> bool:
        """仅保存密码哈希，供找回密码和后续登录共用。"""
        from core.datastore import User
        with db.session_scope() as session:
            user = session.get(User, int(user_id))
            if not user:
                return False
            profile = read_profile({"profile_json": user.profile_json})
            salt = secrets.token_hex(16)
            profile["password_salt"] = salt
            profile["password_hash"] = _password_hash(password, salt)
            profile["password_changed_at"] = utc_now().isoformat()
            profile.pop("password_text", None)
            user.profile_json = json.dumps(profile, ensure_ascii=False)
        return True

    _CREATION_DRAFT_KEY = "miniapp_creation_draft"
    _CREATION_DRAFT_TEXT_FIELDS = {
        "bookTitle": 60,
        "childName": 80,
        "childAge": 32,
        "childGender": 32,
        "personality": 300,
        "hobbies": 500,
        "favoriteAnimal": 500,
        "recentExperience": 500,
        "mood": 500,
        "upcoming": 500,
        "storyTheme": 500,
        "familyMembers": 500,
        "specialWish": 500,
        "otherInfo": 500,
        "selectedAddressId": 80,
    }

    def _clean_creation_draft(payload: Any) -> dict:
        """只持久化可恢复的文字和配置，绝不保存照片临时路径。"""
        raw = payload if isinstance(payload, dict) else {}
        draft = {
            key: str(raw.get(key, "") or "").strip()[:limit]
            for key, limit in _CREATION_DRAFT_TEXT_FIELDS.items()
        }
        try:
            page_count = int(raw.get("pageCount", 12))
        except (TypeError, ValueError):
            page_count = 12
        draft["pageCount"] = page_count if page_count in {12, 20, 32} or 33 <= page_count <= 50 else 12
        draft["edition"] = raw.get("edition") if raw.get("edition") in {"electronic", "physical"} else "electronic"
        draft["bindingType"] = raw.get("bindingType") if raw.get("bindingType") in {"wireless", "butterfly"} else ""
        try:
            draft["selectedChildId"] = max(0, int(raw.get("selectedChildId", 0) or 0))
        except (TypeError, ValueError):
            draft["selectedChildId"] = 0
        draft["guardianConsent"] = bool(raw.get("guardianConsent"))
        return draft
    
    def _children_list(user_id: int) -> list:
        """获取用户的孩子列表。"""
        # 旧版网页把孩子信息保存在订单/绘本任务里。首次读取时幂等补齐到
        # children 表，之后网页端与小程序端都以统一档案为准。
        db.sync_children_from_history(user_id)
        # 通过 db session 查询 children 表
        from sqlalchemy import select
        from core.datastore import Child
        with db.session_scope() as session:
            rows = session.scalars(
                select(Child).where(Child.user_id == user_id, Child.status == "active")
            ).all()
            result = []
            for row in rows:
                d = {c.name: getattr(row, c.name) for c in row.__table__.columns}
                if d.get("profile_json"):
                    d["profile"] = json.loads(d.pop("profile_json"))
                else:
                    d.pop("profile_json", None)
                    d["profile"] = {}
                avatar_path = str(d["profile"].get("cartoon_avatar_path", ""))
                d["avatar_url"] = (
                    f"{PUBLIC_BASE_URL}/api/miniapp/children/{d['id']}/avatar"
                    if avatar_path else ""
                )
                # 原图不会随档案返回或长期保存；仅保留审核结论供家长查看。
                d["photo_reviews"] = d["profile"].get("photo_reviews", [])
                result.append(d)
            return result

    def _child_for_user(child_id: int, user_id: int):
        from core.datastore import Child
        with db.session_scope() as session:
            row = session.get(Child, child_id)
            if not row or row.user_id != user_id or row.status != "active":
                return None
            return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    def _child_payload(row: dict) -> dict:
        profile = row.get("profile")
        if profile is None:
            try:
                profile = json.loads(row.get("profile_json") or "{}")
            except (TypeError, ValueError):
                profile = {}
        profile = profile if isinstance(profile, dict) else {}
        return {
            "id": row["id"], "name": row.get("name", ""), "age": row.get("age", ""),
            "gender": row.get("gender", ""), "profile": profile,
            "photo_reviews": profile.get("photo_reviews", []),
            "avatar_url": f"{PUBLIC_BASE_URL}/api/miniapp/children/{row['id']}/avatar"
            if profile.get("cartoon_avatar_path") else "",
        }

    def _clean_child(data: dict) -> dict:
        name = str(data.get("name", "")).strip()[:80]
        age = str(data.get("age", "")).strip()[:32]
        gender = str(data.get("gender", "")).strip()[:32]
        if not name:
            raise ValueError("请填写孩子姓名")
        if not age:
            raise ValueError("请填写孩子年龄")
        if not gender:
            raise ValueError("请选择孩子性别")
        profile = data.get("profile", {})
        if not isinstance(profile, dict):
            profile = {}
        allowed = ("personality", "hobbies", "recent_experience", "story_theme")
        return {
            "name": name, "age": age, "gender": gender,
            "profile": {key: str(profile.get(key, "")).strip()[:300] for key in allowed},
        }

    def _is_valid_photo(path: str, ext: str) -> bool:
        """与网页端相同的内容校验；Pillow 未编译 HEIC 时仅接受标准 HEIC 头。"""
        try:
            from PIL import Image
            with Image.open(path) as image:
                image.verify()
            return True
        except Exception:
            if ext in {"heic", "heif"}:
                try:
                    with open(path, "rb") as source:
                        header = source.read(32)
                    return len(header) >= 12 and header[4:8] == b"ftyp" and header[8:12] in {
                        b"heic", b"heix", b"hevc", b"hevx", b"mif1",
                    }
                except OSError:
                    return False
            return False

    def _safe_remove(path: str) -> None:
        try:
            root = os.path.abspath(DATA_DIR)
            candidate = os.path.abspath(path)
            if os.path.commonpath([root, candidate]) == root and os.path.isfile(candidate):
                os.remove(candidate)
        except (OSError, ValueError):
            logger.warning("删除儿童资料文件失败")

    def _assistant_session_id(user_id: int, client_session: str) -> str:
        """构造只属于当前账号的小绘会话标识。"""
        return f"mini_{int(user_id)}_{client_session}"

    def _assistant_session_payload(user_id: int, client_session: str) -> dict:
        """返回可恢复的助手会话，照片只暴露短时签名预览地址。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", client_session):
            return {}
        session_id = _assistant_session_id(user_id, client_session)
        context = chat_agent.get_generation_context(session_id)
        history = [
            {"role": item.get("role", "assistant"), "text": str(item.get("content", ""))[:2000]}
            for item in context.get("chat_history", [])[-40:]
            if item.get("role") in {"user", "assistant"}
        ]
        photos = []
        for path in context.get("photo_paths", [])[:2]:
            filename = os.path.basename(str(path))
            if not filename:
                continue
            access = media_serializer.dumps({"user_id": int(user_id), "session_id": client_session, "filename": filename})
            photos.append({"photo_id": filename, "preview_url": f"{PUBLIC_BASE_URL}/api/miniapp/creation/assistant/photos/{client_session}/{filename}?access={access}"})
        try:
            updated_at = int(os.path.getmtime(os.path.join(chat_agent.session_dir, f"{session_id}.json")) * 1000)
        except OSError:
            updated_at = 0
        return {"session_id": client_session, "messages": history, "collected_info": context.get("collected_info", {}) or {}, "photos": photos, "photo_count": len(photos), "updated_at": updated_at}

    def _avatar_url(user: dict) -> str:
        profile = read_profile(user)
        filename = os.path.basename(str(profile.get("avatar", "") or ""))
        base_url = request.host_url.rstrip("/")
        return f"{base_url}/api/web/avatar/file/{filename}" if filename else ""

    def _start_paid_generation(order: dict) -> Optional[dict]:
        """支付后的唯一补偿入口，复用网页端的已支付订单生成服务。"""
        if order.get("product_code") != "book_generation":
            return None
        task = db.get_book_task_by_order(order["id"])
        if task:
            return task
        if order.get("status") not in {"paid", "submitted", "generating", "completed", "shipped"}:
            return None
        try:
            prepared = book_service.prepare_paid_generation(
                user_source="miniapp",
                external_user_id=str(order.get("user_id") or ""),
                order_id=order["id"],
                book_request=order.get("draft") or {},
                user_id=order.get("user_id"),
            )
            generation_queue.enqueue(prepared.task_id)
            return db.get_book_task(prepared.task_id)
        except Exception as exc:
            logger.exception("小程序已支付订单入队失败 order=%s", order.get("order_no"))
            admin_notifications.order_failed(order.get("id"), order.get("user_id"), str(exc), {"source": "miniapp_generation"})
            return None

    def _redeem_free_purchase(order: dict) -> Optional[dict]:
        """核销后台免单资格，并执行与支付成功相同的后续动作。"""
        redeemed = db.redeem_free_purchase(order["user_id"], order["id"])
        if not redeemed:
            return None
        paid_order = redeemed["order"]
        product_code = paid_order.get("product_code", "")
        result = {"order": paid_order, "membership": None, "task": None}
        if is_membership_product(product_code):
            metadata = paid_order.get("metadata") or {}
            result["membership"] = db.grant_membership(
                paid_order["user_id"],
                str(metadata.get("membership_level") or "normal"),
                int(metadata.get("days") or 0),
                str(metadata.get("period") or "days"),
            )
        elif product_code == "book_generation":
            result["task"] = _start_paid_generation(paid_order)
        db.record_audit_event(
            "admin_grant",
            "free_purchase_redeemed",
            paid_order["user_id"],
            "order",
            str(paid_order["id"]),
            {"grant_id": redeemed["grant"]["id"], "product_code": product_code},
        )
        return result

    def _order_view(order: dict, user_id: int) -> dict:
        """把共享订单/任务状态投影为小程序统一展示阶段，不写入第二套状态。"""
        task = db.get_book_task_by_order(order["id"])
        task_status = (task or {}).get("status", "")
        status = order.get("status", "")
        failed = task_status in {"failed", "error", "needs_manual_review"} or status in {"failed", "cancelled"}
        if failed:
            stage, label = "failed", "生成失败"
            reason = (task or {}).get("error_message") or (order.get("metadata") or {}).get("failure_reason", "请联系客服协助处理")
        elif status == "pending_payment":
            stage, label, reason = "pending_payment", "待支付", ""
        elif task_status in {"queued", "retrying"} or status == "submitted":
            stage, label, reason = "reviewing", "信息审核中", ""
        elif task_status == "running" or status == "generating":
            stage, label, reason = "generating", "正在生成", ""
        elif task_status == "done" or status in {"completed", "shipped", "signed"}:
            if order.get("edition") == "physical" and status == "signed":
                stage, label = "signed", "已签收"
            elif order.get("edition") == "physical" and status == "shipped":
                stage, label = "shipping", "运输中"
            elif order.get("edition") == "physical":
                stage, label = "awaiting_shipment", "待发货"
            else:
                stage, label = "completed", "绘本已完成"
            reason = ""
        else:
            stage, label, reason = "paid", "已支付", ""
        draft = order.get("draft") or {}
        metadata = order.get("metadata") or {}
        can_cancel = status == "paid" and not task
        # 待支付订单尚未进入生成队列，允许用户回到创作页修改；照片临时路径和
        # 收货地址全文不返回，避免把不必要的敏感数据再次下发到客户端。
        editable_draft = None
        if status == "pending_payment" and order.get("product_code") == "book_generation":
            editable_draft = {
                "bookTitle": draft.get("book_title", ""), "childName": draft.get("child_name", ""),
                "childAge": draft.get("child_age", ""), "childGender": draft.get("child_gender", ""),
                "personality": draft.get("child_personality", ""), "hobbies": draft.get("child_hobbies", ""),
                "favoriteAnimal": draft.get("favorite_animal", ""), "recentExperience": draft.get("recent_experience", ""),
                "mood": draft.get("mood", ""), "upcoming": draft.get("upcoming", ""),
                "storyTheme": draft.get("story_theme", ""), "familyMembers": draft.get("family_members", ""),
                "specialWish": draft.get("special_wish", ""), "otherInfo": draft.get("other_info", ""),
                "pageCount": order.get("page_count", 12), "edition": order.get("edition", "electronic"),
                "bindingType": metadata.get("binding_type", ""),
                "selectedAddressId": draft.get("shipping_address_id", ""),
                "selectedChildId": draft.get("child_id", 0), "guardianConsent": False,
            }
        return {
            "id": order["id"], "order_no": order["order_no"], "status": status,
            "stage": stage, "stage_label": label, "failure_reason": reason,
            "edition": order.get("edition", "electronic"), "page_count": order.get("page_count"),
            "amount_cents": int(order.get("amount_cents") or 0), "created_at": order.get("created_at").isoformat() if hasattr(order.get("created_at"), "isoformat") else order.get("created_at"),
            "bill": customer_shipping_quote(metadata.get("shipping_quote")),
            "book_title": draft.get("book_title") or f"{draft.get('child_name') or '宝贝'}的绘本",
            "child_name": draft.get("child_name", ""), "task_id": (task or {}).get("task_id", ""),
            "task_progress": (task or {}).get("progress", 0), "task_step": (task or {}).get("step", ""),
            "tracking_company": order.get("tracking_company", ""), "tracking_number": order.get("tracking_number", ""),
            "shipping_address": draft.get("shipping_address") if order.get("edition") == "physical" else None,
            "can_pay": status in {"draft", "pending_payment"},
            "can_edit": editable_draft is not None,
            "editable_draft": editable_draft,
            "can_cancel_request": can_cancel,
            "customer_service_url": os.environ.get("CUSTOMER_SERVICE_URL", "").strip(),
            "can_read": bool(task and task_status == "done"),
            "can_preview_pdf": bool(task and task_status == "done" and task.get("output_pdf_path")),
            "subscription": {"configured": bool(MINIAPP_SUBSCRIBE_PAYMENT_TEMPLATE_ID or MINIAPP_SUBSCRIBE_BOOK_READY_TEMPLATE_ID or MINIAPP_SUBSCRIBE_LOGISTICS_TEMPLATE_ID)},
        }
    
    def _user_books(user_id: int, db_session) -> list:
        from sqlalchemy import select
        from core.datastore import BookTask
        rows = db_session.scalars(
            select(BookTask)
            .where(BookTask.user_id == user_id, BookTask.status == "done")
            .order_by(BookTask.finished_at.desc())
        ).all()
        
        books = []
        for row in rows:
            task = {c.name: getattr(row, c.name) for c in row.__table__.columns}
            input_data = json.loads(task.pop("input_json", "{}") or "{}")
            
            # The shared service enforces quota cleanup. Within the quota a
            # book remains available indefinitely, regardless of age.
            task["expired"] = False
            
            child_name = input_data.get("child_name", "") or "宝贝"
            task["title"] = input_data.get("book_title") or f"{child_name}的绘本"
            task["child_name"] = child_name
            task["cover_image"] = _book_cover_url(task) if False else ""  # 后面补
            task["page_count"] = task.get("page_count") or input_data.get("page_count", 12)
            books.append(task)
        
        return books
    
    def _book_cover_url(task: Dict[str, Any]) -> str:
        """返回绘本封面图片 URL。取第一页图片或 PDF 转图片。"""
        # 后续实现：从 Assets 表取第一张 page image
        return ""

    def _profile_addresses(user: Optional[dict]) -> list:
        profile = read_profile(user)
        addresses = profile.get("shipping_addresses", [])
        if not isinstance(addresses, list):
            return []
        cleaned = []
        for item in addresses:
            if not isinstance(item, dict):
                continue
            address_id = str(item.get("id", "")).strip()
            if not address_id:
                continue
            cleaned.append({
                "id": address_id,
                "recipient_name": str(item.get("recipient_name", "")).strip(),
                "phone": str(item.get("phone", "")).strip(),
                "province": str(item.get("province", "")).strip(),
                "city": str(item.get("city", "")).strip(),
                "district": str(item.get("district", "")).strip(),
                "detail": str(item.get("detail", "")).strip(),
                "postal_code": str(item.get("postal_code", "")).strip(),
                "label": str(item.get("label", "")).strip(),
                "is_default": bool(item.get("is_default")),
            })
        if cleaned and not any(item["is_default"] for item in cleaned):
            cleaned[0]["is_default"] = True
        return cleaned

    def _clean_address(data: dict, address_id: str = "") -> dict:
        recipient_name = str(data.get("recipient_name", "")).strip()
        phone = str(data.get("phone", "")).strip()
        detail = str(data.get("detail", "")).strip()
        if not recipient_name:
            raise ValueError("请填写收货人姓名")
        if not re.fullmatch(r"1[0-9]{10}", phone):
            raise ValueError("请填写正确的11位手机号")
        if not detail:
            raise ValueError("请填写详细地址")
        return {
            "id": address_id or uuid.uuid4().hex[:12],
            "recipient_name": recipient_name[:40],
            "phone": phone,
            "province": str(data.get("province", "")).strip()[:40],
            "city": str(data.get("city", "")).strip()[:40],
            "district": str(data.get("district", "")).strip()[:40],
            "detail": detail[:200],
            "postal_code": str(data.get("postal_code", "")).strip()[:20],
            "label": str(data.get("label", "")).strip()[:20],
            "is_default": bool(data.get("is_default")),
        }

    def _save_addresses(user_id: int, addresses: list) -> None:
        from core.datastore import User
        with db.session_scope() as session:
            row = session.get(User, int(user_id))
            if not row:
                raise KeyError("user not found")
            profile = read_profile({"profile_json": row.profile_json})
            profile["shipping_addresses"] = addresses
            row.profile_json = json.dumps(profile, ensure_ascii=False)
    
    # ============================
    # API 端点
    # ============================
    
    @bp.route("/login", methods=["POST"])
    def login():
        """微信登录：code → token + 用户信息"""
        data = request.get_json(silent=True) or {}
        code = data.get("code", "")
        
        openid = _wechat_code_to_openid(code)
        if not openid:
            return jsonify({"error": "login_failed", "message": "微信登录失败"}), 400
        
        # 查找或创建用户
        user_id = db.ensure_user("miniapp", openid)
        user = db.get_user(user_id)
        
        # 生成 token
        token = serializer.dumps({"user_id": user_id, "openid": openid})
        
        membership = db.get_membership(user_id)
        children = _children_list(user_id)
        
        return jsonify({
            "token": token,
            "user": {
                "id": user["id"],
                "display_name": user.get("display_name", ""),
                "public_id": user.get("public_id", ""),
                "membership": membership,
                "children": children,
            },
        })
    
    @bp.route("/user/info", methods=["GET"])
    @_require_auth
    def user_info(*args, _user_id: int, _user: dict, **kwargs):
        """获取用户完整信息。"""
        membership = db.get_membership(_user_id)
        children = _children_list(_user_id)
        return jsonify({
            "user": {
                "id": _user["id"],
                "display_name": _user.get("display_name", ""),
                "public_id": _user.get("public_id", ""),
                # 账号 ID 与展示 ID 分开返回，兼容历史账号数据。
                "account_id": db.get_user_account_id(_user_id) or _user.get("public_id", ""),
                "avatar_url": _avatar_url(_user),
            },
            "membership": membership,
            "children": children,
        })
    
    @bp.route("/user/update", methods=["POST"])
    @_require_auth
    def user_update(*args, _user_id: int, _user: dict, **kwargs):
        """更新用户信息（显示名等）。"""
        data = request.get_json(silent=True) or {}
        display_name = data.get("display_name", "").strip()
        if display_name:
            with db.session_scope() as session:
                from core.datastore import User
                row = session.get(User, _user_id)
                if row:
                    row.display_name = display_name
        return jsonify({"ok": True})

    @bp.route("/user/account-id", methods=["POST"])
    @_require_auth
    def user_account_id(*args, _user_id: int, **kwargs):
        """小程序账号 ID 设置，复用网页端的账号唯一性规则。"""
        account = str((request.get_json(silent=True) or {}).get("account", "") or "").strip()
        if not re.fullmatch(r"\d{3,12}", account):
            return jsonify({"error": "账号 ID 仅支持 3-12 位数字"}), 400
        try:
            if not db.update_user_account_id(_user_id, account):
                return jsonify({"error": "该账号 ID 已被使用，请换一个"}), 409
        except KeyError:
            return jsonify({"error": "用户不存在"}), 404
        return jsonify({"ok": True, "account": account})

    @bp.route("/creation/draft", methods=["GET", "POST", "DELETE"])
    @_require_auth
    def creation_draft(*args, _user_id: int, **kwargs):
        """保存未下单的创作草稿，供同一账号跨设备恢复。"""
        from core.datastore import User
        with db.session_scope() as session:
            user = session.get(User, _user_id)
            if not user:
                return jsonify({"error": "user_not_found", "message": "用户不存在"}), 404
            profile = read_profile({"profile_json": user.profile_json})
            if request.method == "GET":
                saved = profile.get(_CREATION_DRAFT_KEY, {})
                return jsonify({"draft": saved if isinstance(saved, dict) else {}})
            if request.method == "DELETE":
                profile.pop(_CREATION_DRAFT_KEY, None)
                user.profile_json = json.dumps(profile, ensure_ascii=False)
                return jsonify({"ok": True})
            draft = _clean_creation_draft((request.get_json(silent=True) or {}).get("draft"))
            draft["updated_at"] = utc_now().isoformat()
            profile[_CREATION_DRAFT_KEY] = draft
            user.profile_json = json.dumps(profile, ensure_ascii=False)
        return jsonify({"ok": True, "draft": draft})

    @bp.route("/user/avatar", methods=["POST"])
    @_require_auth
    def user_avatar_upload(*args, _user_id: int, **kwargs):
        """上传用户头像；与网页端共用 profile.avatar 和 web_avatars 存储。"""
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            return jsonify({"error": "请选择图片"}), 400
        ext = uploaded.filename.rsplit(".", 1)[-1].lower() if "." in uploaded.filename else ""
        if ext not in {"jpg", "jpeg", "png", "webp"}:
            return jsonify({"error": "仅支持 JPG、PNG 或 WebP 图片"}), 400
        avatar_dir = os.path.join(DATA_DIR, "web_avatars")
        os.makedirs(avatar_dir, exist_ok=True)
        filename = f"u{_user_id}_{uuid.uuid4().hex}.{ext}"
        path = os.path.join(avatar_dir, filename)
        uploaded.save(path)
        if not _is_valid_photo(path, ext):
            _safe_remove(path)
            return jsonify({"error": "上传文件不是有效图片"}), 400
        from core.datastore import User
        with db.session_scope() as session:
            user = session.get(User, _user_id)
            if not user:
                _safe_remove(path)
                return jsonify({"error": "用户不存在"}), 404
            profile = read_profile({"profile_json": user.profile_json})
            profile["avatar"] = filename
            user.profile_json = json.dumps(profile, ensure_ascii=False)
        return jsonify({"avatar_url": f"{request.host_url.rstrip('/')}/api/web/avatar/file/{filename}"}), 201

    # ============================
    # 孩子档案与儿童照片
    # ============================

    @bp.route("/children", methods=["GET"])
    @_require_auth
    def children_list(*args, _user_id: int, **kwargs):
        return jsonify({"children": _children_list(_user_id)})

    @bp.route("/children", methods=["POST"])
    @_require_auth
    def children_create(*args, _user_id: int, **kwargs):
        try:
            child = _clean_child(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        child_id = db.create_child(_user_id, **child)
        row = _child_for_user(child_id, _user_id)
        return jsonify({"child": _child_payload(row)}), 201

    @bp.route("/children/<int:child_id>", methods=["GET"])
    @_require_auth
    def children_detail(child_id: int, *args, _user_id: int, **kwargs):
        row = _child_for_user(child_id, _user_id)
        if not row:
            return jsonify({"error": "孩子档案不存在"}), 404
        return jsonify({"child": _child_payload(row)})

    @bp.route("/children/<int:child_id>", methods=["POST"])
    @_require_auth
    def children_update(child_id: int, *args, _user_id: int, **kwargs):
        row = _child_for_user(child_id, _user_id)
        if not row:
            return jsonify({"error": "孩子档案不存在"}), 404
        try:
            cleaned = _clean_child(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        old_profile = json.loads(row.get("profile_json") or "{}")
        old_profile.update(cleaned.pop("profile"))
        db.update_child(child_id, **cleaned, profile=old_profile)
        return jsonify({"child": _child_payload(_child_for_user(child_id, _user_id))})

    @bp.route("/children/<int:child_id>/photos", methods=["POST"])
    @_require_auth
    def children_photos_upload(child_id: int, *args, _user_id: int, **kwargs):
        """审核后即删除原图，仅保留审核记录及成功生成的卡通形象。"""
        row = _child_for_user(child_id, _user_id)
        if not row:
            return jsonify({"error": "孩子档案不存在"}), 404
        if request.form.get("guardian_consent") != "yes":
            return jsonify({"error": "上传儿童照片前请确认监护人授权"}), 400
        files = [item for item in request.files.getlist("photos") if item and item.filename]
        if not files:
            one = request.files.get("photo")
            files = [one] if one and one.filename else []
        if not files or len(files) > 2:
            return jsonify({"error": "每个孩子一次最多上传2张照片"}), 400

        existing_profile = json.loads(row.get("profile_json") or "{}")
        existing_reviews = existing_profile.get("photo_reviews", [])
        if not isinstance(existing_reviews, list):
            existing_reviews = []
        if len(existing_reviews) + len(files) > 2:
            return jsonify({"error": "每个孩子最多保留2张照片记录，请先删除已有照片"}), 400

        upload_dir = os.path.join(DATA_DIR, "miniapp_photo_review", str(_user_id), str(child_id), uuid.uuid4().hex)
        os.makedirs(upload_dir, exist_ok=True)
        temporary_paths = []
        reviews = []
        try:
            for index, uploaded in enumerate(files):
                ext = os.path.splitext(uploaded.filename or "")[1].lower().lstrip(".")
                if ext not in ALLOWED_EXTENSIONS:
                    return jsonify({"error": "仅支持 JPG、PNG、HEIC 图片"}), 400
                target = os.path.join(upload_dir, f"{index}.{ext}")
                uploaded.save(target)
                if os.path.getsize(target) > 10 * 1024 * 1024:
                    return jsonify({"error": "单张照片不能超过10MB"}), 413
                if not _is_valid_photo(target, ext):
                    return jsonify({"error": "上传文件不是有效图片"}), 400
                review = PhotoModerationService().review(target)
                if not review.allowed:
                    # 审核原因直接返回给前端，不能被泛化成“上传失败”。
                    return jsonify({"error": review.reason, "review_status": "rejected", "reason": review.reason}), 400
                temporary_paths.append(target)
                reviews.append({
                    "id": uuid.uuid4().hex[:12], "status": "approved", "reason": review.reason,
                    "provider": review.provider, "reviewed_at": int(time.time()),
                })

            # 两张同时上传时优先用像素面积更大的照片；若无法读取 HEIC 则按文件大小兜底。
            def clarity_score(path: str) -> int:
                try:
                    from PIL import Image
                    with Image.open(path) as image:
                        width, height = image.size
                    return width * height
                except Exception:
                    return os.path.getsize(path)

            selected = max(temporary_paths, key=clarity_score)
            avatar_path = ""
            try:
                from book.image_agent import ImageAgent
                cartoon_temp = os.path.join(upload_dir, "cartoon")
                agent = ImageAgent(ref_image_paths=[selected], temp_dir=cartoon_temp)
                candidates = [path for path in agent.ref_image_paths if os.path.abspath(path) != os.path.abspath(selected)]
                if candidates and os.path.isfile(candidates[0]):
                    avatar_dir = os.path.join(DATA_DIR, "child_avatars", str(_user_id), str(child_id))
                    os.makedirs(avatar_dir, exist_ok=True)
                    avatar_path = os.path.join(avatar_dir, f"{uuid.uuid4().hex}.png")
                    shutil.copy2(candidates[0], avatar_path)
            except Exception:
                # 生成服务短暂不可用不能让原图变成长期素材；审核结论仍然保留。
                logger.exception("孩子卡通形象生成暂不可用 child_id=%s", child_id)

            profile = existing_profile
            old_avatar = str(profile.get("cartoon_avatar_path", ""))
            if avatar_path:
                profile["cartoon_avatar_path"] = avatar_path
                profile["avatar_status"] = "approved"
                profile["avatar_source"] = {
                    "kind": "miniapp_child_photos",
                    "review_ids": [item["id"] for item in existing_reviews + reviews],
                    "updated_at": int(time.time()),
                }
            else:
                profile["avatar_status"] = "approved_pending_cartoon"
            profile["photo_reviews"] = existing_reviews + reviews
            db.update_child(child_id, profile=profile)
            if avatar_path and old_avatar and old_avatar != avatar_path:
                _safe_remove(old_avatar)
            return jsonify({
                "child": _child_payload(_child_for_user(child_id, _user_id)),
                "reviews": reviews,
                "avatar_generated": bool(avatar_path),
            })
        finally:
            # 原图严格只存在于审核/生成的临时目录中，成功、失败和异常都会清理。
            shutil.rmtree(upload_dir, ignore_errors=True)

    @bp.route("/children/<int:child_id>/photos/<photo_id>", methods=["DELETE"])
    @_require_auth
    def children_photo_delete(child_id: int, photo_id: str, *args, _user_id: int, **kwargs):
        row = _child_for_user(child_id, _user_id)
        if not row:
            return jsonify({"error": "孩子档案不存在"}), 404
        profile = json.loads(row.get("profile_json") or "{}")
        reviews = [item for item in profile.get("photo_reviews", []) if item.get("id") != photo_id]
        if len(reviews) == len(profile.get("photo_reviews", [])):
            return jsonify({"error": "照片记录不存在"}), 404
        profile["photo_reviews"] = reviews
        # 仅在卡通形象确实来源于小程序这些原图时才随照片删除而失效。
        # 网页创作新生成的形象不应被旧照片记录的删除操作误删。
        avatar_source = profile.get("avatar_source") or {}
        if avatar_source.get("kind") != "web_creation_photo":
            _safe_remove(str(profile.get("cartoon_avatar_path", "")))
            profile.pop("cartoon_avatar_path", None)
            profile.pop("avatar_source", None)
            profile["avatar_status"] = ""
        db.update_child(child_id, profile=profile)
        return jsonify({"child": _child_payload(_child_for_user(child_id, _user_id))})

    @bp.route("/children/<int:child_id>/avatar", methods=["GET"])
    @_require_auth
    def children_avatar(child_id: int, *args, _user_id: int, **kwargs):
        row = _child_for_user(child_id, _user_id)
        if not row:
            return jsonify({"error": "not_found"}), 404
        profile = json.loads(row.get("profile_json") or "{}")
        avatar = str(profile.get("cartoon_avatar_path", ""))
        if not avatar or not os.path.isfile(avatar):
            return jsonify({"error": "not_found"}), 404
        return send_file(avatar, mimetype="image/png")

    @bp.route("/children/<int:child_id>", methods=["DELETE"])
    @_require_auth
    def children_delete(child_id: int, *args, _user_id: int, **kwargs):
        """删除可识别儿童资料/关联产物；订单金额和支付流水匿名保留。"""
        if not (request.get_json(silent=True) or {}).get("confirmed"):
            return jsonify({"error": "请确认删除孩子档案"}), 400
        row = _child_for_user(child_id, _user_id)
        if not row:
            return jsonify({"error": "孩子档案不存在"}), 404
        from sqlalchemy import select
        from core.datastore import Asset, BookTask, Child, Order
        from core.privacy_files import remove_managed_paths, task_artifact_paths
        remove_paths = []
        with db.session_scope() as session:
            child = session.get(Child, child_id)
            profile = json.loads(child.profile_json or "{}")
            if profile.get("cartoon_avatar_path"):
                remove_paths.append(profile["cartoon_avatar_path"])
            tasks = session.scalars(select(BookTask).where(BookTask.child_id == child_id)).all()
            order_ids = [task.order_id for task in tasks if task.order_id]
            for task in tasks:
                remove_paths.extend(task_artifact_paths(task.task_id))
                if task.output_pdf_path:
                    remove_paths.append(task.output_pdf_path)
                assets = session.scalars(select(Asset).where(Asset.task_id == task.task_id)).all()
                for asset in assets:
                    remove_paths.append(asset.path)
                    session.delete(asset)
                task.status, task.input_json, task.output_pdf_path, task.error_message = "deleted", "{}", "", ""
            orders = session.scalars(select(Order).where(Order.id.in_(order_ids))).all() if order_ids else []
            for order in orders:
                draft = json.loads(order.draft_json or "{}")
                for key in (
                    "child_name", "child_age", "child_gender", "photo_paths",
                    "shipping_address", "shipping_address_id", *CREATION_STORY_FIELDS,
                ):
                    draft[key] = [] if key == "photo_paths" else ""
                metadata = json.loads(order.metadata_json or "{}")
                metadata.pop("child_id", None)
                metadata.pop("shipping_address", None)
                order.draft_json, order.metadata_json = json.dumps(draft, ensure_ascii=False), json.dumps(metadata, ensure_ascii=False)
            child.name = child.age = child.gender = ""
            child.profile_json, child.status = "{}", "deleted"
        remove_managed_paths(remove_paths)
        db.record_audit_event("privacy", "child_deleted", _user_id, "child", str(child_id), {"task_count": len(tasks)})
        return jsonify({"ok": True})

    @bp.route("/creation/assistant", methods=["POST"])
    @_require_auth
    def creation_assistant(*args, _user_id: int, **kwargs):
        """小程序创作助手；会话强制绑定当前用户，不能跨账号读取。"""
        data = request.get_json(silent=True) or {}
        message = str(data.get("message", "") or "").strip()
        client_session = str(data.get("session_id", "") or "").strip()
        if not message:
            return jsonify({"error": "请输入想告诉小绘的内容"}), 400
        if client_session and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", client_session):
            return jsonify({"error": "会话标识无效"}), 400
        review = chat_agent.review_draft_content({"message": message}, source="miniapp_chat")
        if not review.get("allowed"):
            return jsonify({"error": review.get("reason") or "内容暂不适合用于儿童绘本创作"}), 422
        client_session = client_session or uuid.uuid4().hex
        session_id = _assistant_session_id(_user_id, client_session)
        result = chat_agent.chat(session_id, message)
        return jsonify({
            "session_id": client_session,
            "response": result.get("response", ""),
            "can_generate": bool(result.get("can_generate")),
            "collected_info": result.get("collected_info", {}),
        })

    @bp.route("/creation/assistant/session", methods=["GET"])
    @_require_auth
    def creation_assistant_session(*args, _user_id: int, **kwargs):
        """恢复当前账号最近一次未完成的小绘会话，避免依赖本地缓存。"""
        requested = str(request.args.get("session_id", "") or "").strip()
        candidates = [requested] if requested else []
        if not requested:
            prefix = f"mini_{int(_user_id)}_"
            try:
                names = [name for name in os.listdir(chat_agent.session_dir) if name.startswith(prefix) and name.endswith(".json")]
                names.sort(key=lambda name: os.path.getmtime(os.path.join(chat_agent.session_dir, name)), reverse=True)
                candidates = [name[len(prefix):-5] for name in names[:8]]
            except OSError:
                candidates = []
        for client_session in candidates:
            payload = _assistant_session_payload(_user_id, client_session)
            if payload and (payload["messages"] or payload["photos"]):
                return jsonify({"session": payload})
        return jsonify({"session": None})

    @bp.route("/creation/assistant/photos", methods=["POST"])
    @_require_auth
    def creation_assistant_photo(*args, _user_id: int, **kwargs):
        """助手照片按账号会话隔离保存，并复用儿童照片内容审核。"""
        client_session = str(request.form.get("session_id", "") or "").strip() or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", client_session):
            return jsonify({"error": "会话标识无效"}), 400
        if request.form.get("guardian_consent") != "yes":
            return jsonify({"error": "上传儿童照片前必须确认监护人授权"}), 400
        photo = request.files.get("photo")
        if not photo or not photo.filename:
            return jsonify({"error": "请选择照片"}), 400
        ext = os.path.splitext(photo.filename)[1].lower().lstrip(".")
        if ext not in ALLOWED_EXTENSIONS:
            return jsonify({"error": "不支持的图片格式"}), 400
        session_id = f"mini_{_user_id}_{client_session}"
        if len(chat_agent.get_photo_references(session_id)) >= 2:
            return jsonify({"error": "最多上传两张照片"}), 400
        target_dir = os.path.join(DATA_DIR, "miniapp_assistant_photos", str(_user_id), client_session)
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, f"{uuid.uuid4().hex}.{ext}")
        photo.save(target)
        if os.path.getsize(target) > 10 * 1024 * 1024:
            _safe_remove(target)
            return jsonify({"error": "单张照片不能超过10MB"}), 413
        if not _is_valid_photo(target, ext):
            _safe_remove(target)
            return jsonify({"error": "上传文件不是有效图片"}), 400
        review = PhotoModerationService().review(target)
        if not review.allowed:
            try: os.remove(target)
            except OSError: pass
            return jsonify({"error": review.reason or "照片未通过审核"}), 422
        chat_agent.add_photo(session_id, target)
        access = media_serializer.dumps({"user_id": _user_id, "session_id": client_session, "filename": os.path.basename(target)})
        return jsonify({"session_id": client_session, "photo_id": os.path.basename(target), "preview_url": f"{PUBLIC_BASE_URL}/api/miniapp/creation/assistant/photos/{client_session}/{os.path.basename(target)}?access={access}", "photo_count": len(chat_agent.get_photo_references(session_id))})

    @bp.route("/creation/assistant/photos/<session_id>/<filename>", methods=["GET"])
    def creation_assistant_photo_preview(session_id: str, filename: str):
        """预览地址使用短期签名，避免小程序 image 请求暴露 Bearer Token。"""
        try: data = media_serializer.loads(str(request.args.get("access", "")), max_age=1800)
        except (BadSignature, SignatureExpired): return jsonify({"error": "预览链接已过期"}), 401
        if data.get("session_id") != session_id or data.get("filename") != filename or filename != os.path.basename(filename): return jsonify({"error": "无权访问"}), 403
        path = os.path.join(DATA_DIR, "miniapp_assistant_photos", str(data.get("user_id")), session_id, filename)
        if not os.path.isfile(path): return jsonify({"error": "照片不存在"}), 404
        return send_file(path)

    @bp.route("/creation/assistant/photos/<session_id>/<filename>", methods=["DELETE"])
    @_require_auth
    def creation_assistant_photo_delete(session_id: str, filename: str, *args, _user_id: int, **kwargs):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", session_id) or filename != os.path.basename(filename): return jsonify({"error": "照片标识无效"}), 400
        path = os.path.join(DATA_DIR, "miniapp_assistant_photos", str(_user_id), session_id, filename)
        chat_agent.remove_photo(f"mini_{_user_id}_{session_id}", filename)
        try: os.remove(path)
        except FileNotFoundError: pass
        return jsonify({"ok": True})

    @bp.route("/addresses", methods=["GET"])
    @_require_auth
    def addresses_list(*args, _user_id: int, _user: dict, **kwargs):
        return jsonify({"addresses": _profile_addresses(_user)})

    @bp.route("/addresses", methods=["POST"])
    @_require_auth
    def addresses_save(*args, _user_id: int, _user: dict, **kwargs):
        data = request.get_json(silent=True) or {}
        addresses = _profile_addresses(_user)
        address_id = str(data.get("id", "")).strip()
        existing_index = next(
            (index for index, item in enumerate(addresses) if item["id"] == address_id),
            None,
        )
        try:
            address = _clean_address(
                data, address_id if existing_index is not None else ""
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not addresses:
            address["is_default"] = True
        if address["is_default"]:
            for item in addresses:
                item["is_default"] = False
        if existing_index is None:
            addresses.append(address)
        else:
            addresses[existing_index] = address
        if addresses and not any(item["is_default"] for item in addresses):
            addresses[0]["is_default"] = True
        _save_addresses(_user_id, addresses)
        return jsonify({"address": address, "addresses": addresses})

    @bp.route("/addresses/<address_id>/default", methods=["POST"])
    @_require_auth
    def addresses_default(address_id: str, *args, _user_id: int, _user: dict, **kwargs):
        addresses = _profile_addresses(_user)
        found = False
        for item in addresses:
            item["is_default"] = item["id"] == address_id
            found = found or item["is_default"]
        if not found:
            return jsonify({"error": "收货地址不存在"}), 404
        _save_addresses(_user_id, addresses)
        return jsonify({"addresses": addresses})

    @bp.route("/addresses/<address_id>", methods=["DELETE"])
    @_require_auth
    def addresses_delete(address_id: str, *args, _user_id: int, _user: dict, **kwargs):
        addresses = _profile_addresses(_user)
        remaining = [item for item in addresses if item["id"] != address_id]
        if len(remaining) == len(addresses):
            return jsonify({"error": "收货地址不存在"}), 404
        if remaining and not any(item["is_default"] for item in remaining):
            remaining[0]["is_default"] = True
        _save_addresses(_user_id, remaining)
        return jsonify({"addresses": remaining})

    @bp.route("/shipping/draw", methods=["POST"])
    @_require_auth
    def shipping_draw(*args, _user_id: int, **kwargs):
        """为本次纸质版订单签发 30 分钟有效的运费抽签结果。"""
        level = entitlement_svc.get_for_user(_user_id).get("level", "normal")
        options = SHIPPING_DRAW_OPTIONS.get(level)
        if not options:
            return jsonify({"error": "当前会员等级暂不可抽取运费折扣"}), 403
        discount_bps, label = random.choice(options)
        token = shipping_draw_serializer.dumps({
            "user_id": int(_user_id), "level": level, "discount_bps": discount_bps,
            "draw_id": uuid.uuid4().hex,
        })
        return jsonify({"discount_bps": discount_bps, "label": label, "draw_token": token, "membership_level": level, "expires_in_seconds": 1800})

    @bp.route("/flowers", methods=["GET"])
    @_require_auth
    def flowers(*args, _user_id: int, **kwargs):
        return jsonify(db.get_flower_state(_user_id))

    @bp.route("/flowers/daily-claim", methods=["POST"])
    @_require_auth
    def flowers_daily_claim(*args, _user_id: int, **kwargs):
        return jsonify(db.claim_daily_flowers(_user_id))

    @bp.route("/flowers/redeem", methods=["POST"])
    @_require_auth
    def flowers_redeem(*args, _user_id: int, **kwargs):
        try:
            return jsonify(db.redeem_flower_coupon(_user_id, str((request.get_json(silent=True) or {}).get("coupon_type") or "")))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @bp.route("/flowers/purchase", methods=["POST"])
    @_require_auth
    def flowers_purchase(*args, _user_id: int, **kwargs):
        """小程序仅创建微信支付花朵订单，支付参数仍由统一 /pay 接口签发。"""
        if not WECHAT_PAY_ENABLED:
            return jsonify({"error": "wechat_pay_disabled", "message": "微信支付暂未启用"}), 503
        existing = db.get_pending_product_order(_user_id, "flower_pack_10")
        # 微信预支付单会失效，不能复用历史待支付订单，否则收银台会提示订单过期。
        if existing:
            db.update_order(existing["id"], status="cancelled")
        order_id = db.create_order(
            user_id=_user_id, status="pending_payment", amount_cents=100,
            provider="mock" if MOCK_WECHAT_PAY else "wechat_pay", product_code="flower_pack_10",
            page_count=0, edition="electronic", draft={},
            metadata={"source": "miniapp", "flower_amount": 10},
        )
        order = db.get_order(order_id)
        if MOCK_WECHAT_PAY:
            db.mark_order_paid(order["id"], provider_trade_no=f"mock_flower_{uuid.uuid4().hex[:16]}")
            return jsonify({"mock": True, "requires_payment": False, "order_no": order["order_no"], **db.grant_paid_flowers(order["id"])})
        return jsonify({"requires_payment": True, "order_no": order["order_no"], "amount_cents": order["amount_cents"]})

    @bp.route("/community/books", methods=["GET"])
    @_require_auth
    def community_books(*args, _user_id: int, **kwargs):
        try:
            limit = int(request.args.get("limit", 24))
        except (TypeError, ValueError):
            limit = 24
        flower_limit = 2 if is_vip_level(entitlement_svc.get_for_user(_user_id).get("level")) else 1
        return jsonify({"books": db.list_community_books(_user_id, limit=limit, flower_limit=flower_limit), "flowers": db.get_flower_state(_user_id)})

    @bp.route("/community/books/<task_id>", methods=["POST"])
    @_require_auth
    def community_visibility(task_id: str, *args, _user_id: int, **kwargs):
        data = request.get_json(silent=True) or {}
        is_public = bool(data.get("is_public"))
        if is_public and data.get("confirmed") is not True:
            return jsonify({"error": "请确认完整绘本将公开展示"}), 400
        try:
            state = db.set_book_community_visibility(_user_id, task_id, is_public)
            return jsonify({"community": {**state, "is_public": state.get("status") == "published"}})
        except KeyError:
            return jsonify({"error": "绘本不存在"}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409

    @bp.route("/community/books/<int:community_book_id>/like", methods=["POST"])
    @_require_auth
    def community_like(community_book_id: int, *args, _user_id: int, **kwargs):
        try:
            return jsonify(db.toggle_community_like(_user_id, community_book_id))
        except KeyError:
            return jsonify({"error": "绘本未公开或已下架"}), 404

    @bp.route("/community/books/<int:community_book_id>/flowers", methods=["POST"])
    @_require_auth
    def community_flowers(community_book_id: int, *args, _user_id: int, **kwargs):
        try:
            amount = int((request.get_json(silent=True) or {}).get("amount", 1))
            flower_limit = 2 if is_vip_level(entitlement_svc.get_for_user(_user_id).get("level")) else 1
            return jsonify(db.send_community_flowers(_user_id, community_book_id, amount, max_per_book=flower_limit))
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc) or "花朵数量无效"}), 400
        except KeyError:
            return jsonify({"error": "绘本未公开或已下架"}), 404

    @bp.route("/book-retention", methods=["GET"])
    @_require_auth
    def book_retention(*args, _user_id: int, **kwargs):
        return jsonify(book_retention_svc.get_state(_user_id))

    @bp.route("/book-retention/selection", methods=["POST"])
    @_require_auth
    def book_retention_selection(*args, _user_id: int, **kwargs):
        task_ids = (request.get_json(silent=True) or {}).get("task_ids")
        if not isinstance(task_ids, list):
            return jsonify({"error": "请选择要删除的绘本"}), 400
        try:
            result = book_retention_svc.delete_selected_books(_user_id, task_ids)
            return jsonify({**result, **book_retention_svc.get_state(_user_id)})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    
    @bp.route("/books", methods=["GET"])
    @_require_auth
    def book_list(*args, _user_id: int, _user: dict, **kwargs):
        """获取用户绘本列表。"""
        book_retention_svc.evaluate_user(_user_id)
        with db.session_scope() as session:
            books = _user_books(_user_id, session)
        return jsonify({"books": books})
    
    @bp.route("/books/<task_id>/detail", methods=["GET"])
    @_require_auth
    def book_detail(task_id, *args, _user_id: int, _user: dict, **kwargs):
        """获取绘本详细内容（含每页图片和文字）。"""
        task = db.get_book_task(task_id)
        if not task or task["user_id"] != _user_id:
            return jsonify({"error": "not_found"}), 404
        
        # 从 Assets 表获取页面图片
        from core.datastore import Asset
        from sqlalchemy import select
        with db.session_scope() as session:
            assets = session.scalars(
                select(Asset)
                .where(Asset.task_id == task_id, Asset.asset_type == "page_image")
                .order_by(Asset.id)
            ).all()
        
        input_data = json.loads(task.get("input_json", "{}") or "{}")
        storyboard = input_data.get("storyboard", [])
        
        pages = []
        for idx, asset in enumerate(assets):
            page_info = {c.name: getattr(asset, c.name) for c in asset.__table__.columns}
            # 查找对应页码的故事板文字
            page_text = ""
            if idx < len(storyboard):
                page = storyboard[idx]
                if isinstance(page, dict):
                    scenes = page.get("scenes", [page])
                    page_text = " ".join(
                        s.get("text", "") for s in scenes if s.get("text")
                    )
            pages.append({
                "page_num": idx + 1,
                "image_url": f"{PUBLIC_BASE_URL}/api/miniapp/image/{task_id}/{idx}?access={media_serializer.dumps({'user_id': _user_id, 'task_id': task_id, 'page': idx})}",
                "text": page_text,
            })
        
        return jsonify({
            "book": {
                "task_id": task["task_id"],
                "title": input_data.get("book_title") or input_data.get("child_name", "宝贝") + "的绘本",
                "status": task.get("status", ""),
                "page_count": len(pages),
                "pages": pages,
                # 小程序下载时使用网页端同一份短期签名链接，避免暴露本地文件路径。
                "download_url": book_service.create_download_url(task_id),
            }
        })
    
    @bp.route("/image/<task_id>/<int:page_index>", methods=["GET"])
    def serve_page_image(task_id, page_index):
        """Provide a short-lived, owner-bound media URL for image tags."""
        try:
            grant = media_serializer.loads(request.args.get("access", ""), max_age=10 * 60)
        except Exception:
            return jsonify({"error": "invalid_media_access"}), 403
        if grant.get("task_id") != task_id or grant.get("page") != page_index:
            return jsonify({"error": "invalid_media_access"}), 403
        task = db.get_book_task(task_id)
        is_public = bool(grant.get("community_public"))
        if is_public and not db.get_public_community_book(task_id):
            return jsonify({"error": "not_found"}), 404
        if not task or (not is_public and task.get("user_id") != grant.get("user_id")):
            return jsonify({"error": "not_found"}), 404
        if is_public:
            # 社区阅读页与网页端共用检查点中的逻辑页，不能用历史 Asset 总数计页。
            reader = getattr(getattr(book_service, "narration_service", None), "reader", None) or BookReaderService(db)
            try:
                path = reader.get_page_image(task, page_index + 1)
            except Exception:
                return jsonify({"error": "not_found"}), 404
        else:
            from core.datastore import Asset
            from sqlalchemy import select
            with db.session_scope() as session:
                assets = session.scalars(
                    select(Asset)
                    .where(Asset.task_id == task_id, Asset.asset_type == "page_image")
                    .order_by(Asset.id)
                ).all()
                if page_index < 0 or page_index >= len(assets):
                    return jsonify({"error": "not_found"}), 404
                path = assets[page_index].path
        if not os.path.isfile(path):
            return jsonify({"error": "file_not_found"}), 404
        mimetype = "image/webp" if path.lower().endswith(".webp") else "image/png"
        if reader_media_scheduler is not None:
            membership = entitlement_svc.get_for_user(int(grant.get("user_id", 0)))
            response = Response(
                stream_with_context(reader_media_scheduler.stream_file(
                    path, str(grant.get("user_id", "")), membership.get("level", "normal"),
                )),
                mimetype=mimetype,
            )
            response.content_length = os.path.getsize(path)
            response.cache_control.private = True
            response.cache_control.max_age = 600
            return response
        return send_file(path, mimetype=mimetype)

    @bp.route("/community/books/<task_id>/detail", methods=["GET"])
    @_require_auth
    def community_book_detail(task_id: str, *args, _user_id: int, **kwargs):
        """公开社区绘本只提供在线阅读，不提供下载或作者隐私数据。"""
        row = db.get_public_community_book(task_id)
        if not row:
            return jsonify({"error": "该绘本未公开或已下架"}), 404
        task = row["task"]
        reader = getattr(getattr(book_service, "narration_service", None), "reader", None) or BookReaderService(db)
        source = json.loads(task.get("input_json", "{}") or "{}")
        reader_pages = reader.get_page_content(task)
        pages = []
        for index, page in enumerate(reader_pages):
            token = media_serializer.dumps({"task_id": task_id, "page": index, "community_public": True})
            pages.append({
                "page_num": page.get("page_num", index + 1),
                "text": page.get("text", ""),
                "image_url": f"{PUBLIC_BASE_URL}/api/miniapp/image/{task_id}/{index}?access={token}",
            })
        community = row["community"]
        return jsonify({"book": {"id": community["id"], "task_id": task_id, "title": source.get("book_title") or "绘芽故事", "author_name": community.get("author_name") or "绘芽小画家", "pages": pages}})

    @bp.route("/books/<task_id>/pages/<int:page_number>/narration", methods=["GET", "POST"])
    @_require_auth
    def book_page_narration(task_id, page_number, *args, _user_id: int, _user: dict, **kwargs):
        """查询或准备小程序阅读器的逐页朗读音频。"""
        task = db.get_book_task(task_id)
        # 已公开的社区绘本可由登录用户陪读；私有绘本仍仅限作者本人。
        can_read = task and (
            int(task.get("user_id", 0)) == int(_user_id)
            or bool(db.get_public_community_book(task_id))
        )
        if not can_read:
            return jsonify({"error": "not_found"}), 404
        narration = getattr(book_service, "narration_service", None)
        if narration is None:
            return jsonify({"error": "语音朗读暂未开放"}), 503
        if page_number < 1 or page_number > len(narration.reader.get_page_content(task)):
            return jsonify({"error": "页码不存在"}), 404
        page_text = narration.reader.get_page_content(task)[page_number - 1].get("text", "")
        playback_seconds = entitlement_svc.voice_seconds_for_text(page_text)

        data = request.get_json(silent=True) or {} if request.method == "POST" else {}
        requested_voice = data.get("voice_id") if request.method == "POST" else request.args.get("voice_id")
        profile = read_profile(_user)
        voice_id = str(requested_voice or resolve_voice(profile.get("explain_voice", ""), DEFAULT_VOICE)).strip()
        membership = entitlement_svc.get_for_user(_user_id)
        cloned = get_cloned_voice(db, _user_id)
        is_clone = entitlement_svc.has(_user_id, "voice_clone") and cloned.get("status") == "active" and voice_id == cloned.get("voice_id")
        permitted_voice = is_clone or (is_valid_voice(voice_id) and (voice_id == DEFAULT_VOICE or is_vip_level(membership.get("level"))))
        voice_access = entitlement_svc.get_voice_access(_user_id, "voice_explain")
        if not voice_access["allowed"] or not permitted_voice:
            return jsonify({"voice_locked": True, "message": "语音朗读可免费体验 3 次，VIP 后可不限次使用。"}), 403
        voice_quota = entitlement_svc.get_voice_quota(_user_id)

        def response_for(path: str):
            if not path:
                return jsonify({"pending": True, "message": "正在准备这一页的朗读。"}), 202
            filename = os.path.basename(path)
            return jsonify({
                "pending": False,
                "audio_url": f"{PUBLIC_BASE_URL}/api/miniapp/audio/{filename}?access={media_serializer.dumps({'user_id': _user_id, 'filename': filename})}",
                "voice_quota": voice_quota,
            })

        if request.method == "GET":
            return response_for(narration.get_audio_path(task_id, page_number, voice_id))
        if tts.availability_status() != "available":
            return jsonify({"message": "语音服务暂时不可用，可以先阅读画面内容。"})
        if voice_quota["enabled"]:
            quota_check = entitlement_svc.check_voice_seconds(
                _user_id, "voice_playback", playback_seconds
            )
            if not quota_check["allowed"]:
                message = (
                    "今日语音播放额度已用完，请明天再试。"
                    if quota_check["reason"] == "daily"
                    else "本月语音播放额度已用完，请下月再试。"
                )
                return jsonify({
                    "voice_locked": True,
                    "voice_quota_locked": True,
                    "voice_quota": voice_quota,
                    "message": message,
                }), 403
        path = narration.get_or_start_page(task, page_number, voice_id)
        if voice_quota["enabled"]:
            voice_quota = entitlement_svc.consume_voice_seconds(
                _user_id, "voice_playback", playback_seconds
            ).get("quota", voice_quota)
        return response_for(path)
    
    @bp.route("/explain", methods=["POST"])
    @_require_auth
    def explain(*args, _user_id: int, _user: dict, **kwargs):
        """绘本讲解：页码 + 问题 → AI 回答。

        与网页端保持一致：普通用户可使用文字讲解；语音朗读和语音提问为会员权益。
        """
        if not entitlement_svc.has(_user_id, "text_explain"):
            return jsonify({"error": "开通会员后可使用绘本讲解和提问功能。"}), 403
        data = request.get_json(silent=True) or {}
        task_id = data.get("task_id", "")
        question = str(data.get("question", "")).strip()[:500]
        scope = data.get("scope", "auto")
        if scope not in {"auto", "page", "book"}:
            scope = "auto"

        if not task_id or not question:
            return jsonify({"error": "missing_params"}), 400

        task = db.get_book_task(task_id)
        # 社区公开状态是互动阅读的唯一例外，撤下后立即恢复作者私有。
        can_read = task and (
            int(task.get("user_id", 0)) == int(_user_id)
            or bool(db.get_public_community_book(task_id))
        )
        if not can_read:
            return jsonify({"error": "not_found"}), 404

        input_data = json.loads(task.get("input_json", "{}") or "{}")
        storyboard = input_data.get("storyboard", []) or []
        child_name = input_data.get("child_name", "宝贝")
        book_title = input_data.get("book_title") or f"{child_name}的绘本"

        try:
            page_number = int(data.get("page_num", 1) or 1)
        except (TypeError, ValueError):
            page_number = 1

        # 组织上下文：整本 / 当前页，与网页端保持一致
        def page_text(page):
            if not isinstance(page, dict):
                return str(page or "")
            parts = []
            for scene in page.get("scenes", [page]):
                if isinstance(scene, dict):
                    text = scene.get("text", "")
                    description = scene.get("image_description", "")
                    parts.append(f"{text}\n画面：{description}".strip() if description else text)
            return " ".join(p for p in parts if p)

        selected = list(enumerate(storyboard, start=1))
        if scope == "page":
            selected = [(page_number, storyboard[page_number - 1])] if 0 < page_number <= len(storyboard) else []
        context_parts = []
        for num, page in selected:
            mark = "（当前正在阅读）" if scope == "auto" and num == page_number else ""
            context_parts.append(f"第{num}页{mark}：{page_text(page) or '本页没有可读取的文字'}")

        try:
            answer = chat_agent.explain_book(
                title=book_title,
                context="\n\n".join(context_parts),
                question=question,
                scope=scope,
            )
        except Exception as e:
            logger.exception("绘本讲解失败 task=%s", task_id)
            answer = "小助手暂时没想好怎么回答，你再问一次好不好？"

        # 文字免费；非会员可按统一规则体验三次语音讲解。
        want_audio = bool(data.get("want_audio", False))
        audio_url = ""
        voice_locked = False
        voice_status = "not_requested"
        voice_message = ""
        voice_access = entitlement_svc.get_voice_access(_user_id, "voice_explain")
        voice_quota = entitlement_svc.get_voice_quota(_user_id)
        if want_audio:
            if not voice_access["allowed"]:
                voice_locked = True
                voice_status = "locked"
            else:
                playback_seconds = entitlement_svc.voice_seconds_for_text(answer)
                quota_check = entitlement_svc.check_voice_seconds(
                    _user_id, "voice_playback", playback_seconds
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
                    voice_status = tts.availability_status()
                    if voice_status == "coming_soon":
                        voice_message = "语音功能即将开放，文字讲解仍可正常查看。"
                    elif voice_status != "available":
                        voice_message = "语音服务暂时不可用，请稍后重试。"
                    else:
                        try:
                            audio_path = tts.synthesize(
                                answer,
                                voice_id=get_explain_voice(db, entitlement_svc, _user_id),
                                user_id=_user_id,
                            )
                            filename = os.path.basename(audio_path)
                            access_token = media_serializer.dumps({"user_id": _user_id, "filename": filename})
                            audio_url = f"{PUBLIC_BASE_URL}/api/miniapp/audio/{filename}?access={access_token}"
                            voice_status = "ready"
                            if voice_quota["enabled"]:
                                voice_quota = entitlement_svc.consume_voice_seconds(
                                    _user_id, "voice_playback", playback_seconds
                                ).get("quota", voice_quota)
                            elif voice_access["is_trial"]:
                                voice_access = entitlement_svc.consume_voice_trial(
                                    _user_id, "voice_explain"
                                )
                        except Exception as e:
                            logger.warning("TTS 合成失败 task=%s: %s", task_id, e)
                            voice_status = "unavailable"
                            voice_message = "语音服务暂时不可用，请稍后重试。"

        return jsonify({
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

    @bp.route("/reader/unheard", methods=["POST"])
    @_require_auth
    def reader_unheard(*args, _user_id: int, **kwargs):
        """语音提问未识别时，返回绘本员的固定语音提示。"""
        voice_access = entitlement_svc.get_voice_access(_user_id, "voice_qa")
        if not voice_access["allowed"]:
            return jsonify({"error": "语音提问暂不可用", "voice_locked": True}), 403
        if tts.availability_status() != "available":
            return jsonify({"message": "我没有听清，可以再说一次吗？"}), 503
        try:
            audio_path = tts.synthesize(
                "我没有听清，可以再说一次吗？",
                voice_id=get_explain_voice(db, entitlement_svc, _user_id),
                user_id=_user_id,
            )
        except Exception:
            logger.exception("生成未听清提示音失败 user=%s", _user_id)
            return jsonify({"message": "我没有听清，可以再说一次吗？"}), 503
        filename = os.path.basename(audio_path)
        access_token = media_serializer.dumps({"user_id": _user_id, "filename": filename})
        return jsonify({
            "audio_url": f"{PUBLIC_BASE_URL}/api/miniapp/audio/{filename}?access={access_token}",
            "message": "我没有听清，可以再说一次吗？",
        })

    @bp.route("/account/register", methods=["POST"])
    def account_register():
        """手机号注册与网页端共用用户、手机号身份和密码哈希。"""
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "") or "").strip()
        verification_code = str(data.get("verification_code", "") or "").strip()
        account = str(data.get("account", "")).strip()
        password = str(data.get("password", ""))
        code = str(data.get("code", "") or "").strip()
        privacy_consent = data.get("privacy_consent") is True
        if phone:
            if not privacy_consent:
                return jsonify({"error": "privacy_consent_required", "message": "请阅读并同意用户协议和隐私政策"}), 400
            if not re.fullmatch(r"1[0-9]{10}", phone):
                return jsonify({"error": "invalid_phone", "message": "请输入正确的11位手机号"}), 400
            if not re.fullmatch(r"[0-9]{6}", verification_code):
                return jsonify({"error": "invalid_code", "message": "请输入6位短信验证码"}), 400
            if not password_meets_policy(password):
                return jsonify({"error": "invalid_password", "message": PASSWORD_POLICY_MESSAGE}), 400
            if db.get_identity_user("phone", phone):
                return jsonify({"error": "phone_in_use", "message": "该手机号已注册，请直接登录或找回密码"}), 409
            if not phone_verifier.verify_code(phone, "register", verification_code):
                return jsonify({"error": "invalid_code", "message": "验证码错误或已过期"}), 401
            for _ in range(5):
                generated_account = _generate_account_id()
                salt = secrets.token_hex(16)
                profile = {
                    "password_salt": salt,
                    "password_hash": _password_hash(password, salt),
                    "legal_consents": {"privacy_and_agreement": {
                        "version": LEGAL_POLICY_VERSION, "accepted_at": utc_now().isoformat(),
                    }},
                }
                try:
                    user_id = db.create_phone_registered_user(generated_account, phone, profile)
                    openid = _account_login_openid(code)
                    return jsonify({
                        "token": _account_token(user_id, openid),
                        "user": {"id": user_id, "display_name": generated_account},
                        "account": generated_account,
                    }), 201
                except ValueError as exc:
                    if str(exc) == "微信登录失败，无法发起支付":
                        return jsonify({"error": "wechat_login_failed", "message": str(exc)}), 400
                    if str(exc) != "账号 ID 已被占用":
                        raise
            return jsonify({"error": "register_failed", "message": "暂时无法生成可用账号，请稍后再试"}), 500

        # 兼容已发布小程序的自定义账号注册；新版本界面不再展示该入口。
        error = _account_error(account)
        if error:
            return jsonify({"error": "invalid_account", "message": error}), 400
        if not password_meets_policy(password):
            return jsonify({"error": "invalid_password", "message": PASSWORD_POLICY_MESSAGE}), 400
        if _account_user(account):
            return jsonify({"error": "account_exists", "message": "该账号已被注册，请换一个账号"}), 409

        user_id = db.ensure_user("account", account, display_name=account)
        salt = secrets.token_hex(16)
        from core.datastore import User
        with db.session_scope() as session:
            user = session.get(User, user_id)
            if not user:
                return jsonify({"error": "register_failed", "message": "注册失败，请稍后重试"}), 500
            profile = read_profile({"profile_json": user.profile_json})
            profile["password_salt"] = salt
            profile["password_hash"] = _password_hash(password, salt)
            profile.pop("password_text", None)
            user.profile_json = json.dumps(profile, ensure_ascii=False)
        try:
            openid = _account_login_openid(code)
        except ValueError as exc:
            return jsonify({"error": "wechat_login_failed", "message": str(exc)}), 400
        return jsonify({"token": _account_token(user_id, openid), "user": {"id": user_id, "display_name": account}}), 201

    @bp.route("/account/login", methods=["POST"])
    def account_login():
        """使用已注册的账号 ID 或手机号与密码登录。"""
        data = request.get_json(silent=True) or {}
        account = str(data.get("account", "")).strip()
        password = str(data.get("password", ""))
        code = str(data.get("code", "") or "").strip()
        user = db.get_identity_user("phone", account) if re.fullmatch(r"1[0-9]{10}", account) else None
        user = user or _account_user(account)
        if not user:
            return jsonify({"error": "account_not_found", "message": "账号不存在，请先注册"}), 404
        profile = read_profile(user)
        expected = profile.get("password_hash", "")
        salt = profile.get("password_salt", "")
        if not expected or not secrets.compare_digest(_password_hash(password, salt), expected):
            return jsonify({"error": "invalid_credentials", "message": "账号或密码不正确"}), 401
        try:
            openid = _account_login_openid(code)
        except ValueError as exc:
            return jsonify({"error": "wechat_login_failed", "message": str(exc)}), 400
        return jsonify({"token": _account_token(user["id"], openid), "user": {"id": user["id"], "display_name": user.get("display_name", account)}})

    @bp.route("/account/security", methods=["GET"])
    @_require_auth
    def account_security(*args, _user_id: int, _user: dict, **kwargs):
        """返回账号安全摘要；只暴露脱敏手机号。"""
        profile = read_profile(_user)
        return jsonify({
            "account": db.get_user_account_id(_user_id) or _user.get("display_name", ""),
            "masked_phone": _masked_phone(str(_user.get("phone", "") or "")),
            "has_phone": bool(_masked_phone(str(_user.get("phone", "") or ""))),
            "has_password": bool(profile.get("password_hash")),
        })

    @bp.route("/account/phone/send-code", methods=["POST"])
    def account_phone_send_code():
        """发送绑定或找回密码验证码；验证码内容不会返回给客户端。"""
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "") or "").strip()
        purpose = str(data.get("purpose", "") or "").strip()
        if purpose not in {"register", "bind_phone", "reset_password"}:
            return jsonify({"error": "invalid_purpose", "message": "验证码用途不正确"}), 400
        if not re.fullmatch(r"1[0-9]{10}", phone):
            return jsonify({"error": "invalid_phone", "message": "请输入正确的11位手机号"}), 400
        if purpose == "register":
            if db.get_identity_user("phone", phone):
                return jsonify({"error": "phone_in_use", "message": "该手机号已注册，请直接登录或找回密码"}), 409
        elif purpose == "reset_password":
            if not db.get_identity_user("phone", phone):
                return jsonify({"error": "phone_not_bound", "message": "该手机号未绑定账号"}), 404
        else:
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return jsonify({"error": "missing_token"}), 401
            try:
                token_data = serializer.loads(auth[7:], max_age=_MINIAPP_TOKEN_TTL)
                user_id = int(token_data.get("user_id") or 0)
            except Exception:
                return jsonify({"error": "invalid_token"}), 401
            if not user_id or not db.get_user(user_id):
                return jsonify({"error": "invalid_token"}), 401
            owner = db.get_identity_user("phone", phone)
            if owner and int(owner["id"]) != user_id:
                return jsonify({"error": "phone_in_use", "message": "该手机号已绑定其他账号"}), 409
        try:
            phone_verifier.send_code(phone, purpose, request.remote_addr or "")
        except SmsError as exc:
            return jsonify({"error": "sms_unavailable", "message": str(exc)}), 503
        return jsonify({"ok": True, "expires_in_seconds": SMS_CODE_TTL_SECONDS})

    @bp.route("/account/phone/bind", methods=["POST"])
    @_require_auth
    def account_phone_bind(*args, _user_id: int, **kwargs):
        """验证短信后绑定手机号，不支持跨账号静默迁移。"""
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "") or "").strip()
        code = str(data.get("verification_code", "") or "").strip()
        if not re.fullmatch(r"1[0-9]{10}", phone):
            return jsonify({"error": "invalid_phone", "message": "请输入正确的11位手机号"}), 400
        if not re.fullmatch(r"[0-9]{6}", code):
            return jsonify({"error": "invalid_code", "message": "请输入6位短信验证码"}), 400
        owner = db.get_identity_user("phone", phone)
        if owner and int(owner["id"]) != _user_id:
            return jsonify({"error": "phone_in_use", "message": "该手机号已绑定其他账号"}), 409
        if not phone_verifier.verify_code(phone, "bind_phone", code):
            return jsonify({"error": "invalid_code", "message": "验证码错误或已过期"}), 401
        if not db.attach_identity(_user_id, "phone", phone):
            return jsonify({"error": "phone_in_use", "message": "该手机号已绑定其他账号"}), 409
        from sqlalchemy import select
        from core.datastore import User, UserIdentity
        with db.session_scope() as session:
            user = session.get(User, _user_id)
            if not user:
                return jsonify({"error": "user_not_found", "message": "用户不存在"}), 404
            # 换绑后旧号码不能继续作为找回密码凭据。
            old_identities = session.scalars(
                select(UserIdentity).where(
                    UserIdentity.user_id == _user_id,
                    UserIdentity.source == "phone",
                    UserIdentity.external_id != phone,
                )
            ).all()
            for identity in old_identities:
                session.delete(identity)
            user.phone = phone
        return jsonify({"ok": True, "masked_phone": _masked_phone(phone)})

    @bp.route("/account/password/reset", methods=["POST"])
    def account_password_reset():
        """使用已绑定手机号的短信验证码重设密码。"""
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "") or "").strip()
        code = str(data.get("verification_code", "") or "").strip()
        password = str(data.get("new_password", "") or "")
        if not re.fullmatch(r"1[0-9]{10}", phone):
            return jsonify({"error": "invalid_phone", "message": "请输入正确的11位手机号"}), 400
        if not re.fullmatch(r"[0-9]{6}", code):
            return jsonify({"error": "invalid_code", "message": "请输入6位短信验证码"}), 400
        if not password_meets_policy(password):
            return jsonify({"error": "invalid_password", "message": PASSWORD_POLICY_MESSAGE}), 400
        user = db.get_identity_user("phone", phone)
        if not user:
            return jsonify({"error": "phone_not_bound", "message": "该手机号未绑定账号"}), 404
        if not phone_verifier.verify_code(phone, "reset_password", code):
            return jsonify({"error": "invalid_code", "message": "验证码错误或已过期"}), 401
        if not _set_account_password(int(user["id"]), password):
            return jsonify({"error": "user_not_found", "message": "用户不存在"}), 404
        return jsonify({"ok": True})

    @bp.route("/account/password/change", methods=["POST"])
    @_require_auth
    def account_password_change(*args, _user_id: int, _user: dict, **kwargs):
        """登录状态下使用原密码修改，规则与网页端保持一致。"""
        data = request.get_json(silent=True) or {}
        old_password = str(data.get("old_password", "") or "")
        new_password = str(data.get("new_password", "") or "")
        if not password_meets_policy(new_password):
            return jsonify({"error": "invalid_password", "message": PASSWORD_POLICY_MESSAGE}), 400
        profile = read_profile(_user)
        expected = str(profile.get("password_hash", "") or "")
        salt = str(profile.get("password_salt", "") or "")
        if not expected or not secrets.compare_digest(_password_hash(old_password, salt), expected):
            return jsonify({"error": "invalid_credentials", "message": "原密码不正确"}), 401
        changed_at = str(profile.get("password_changed_at", "") or "")
        if changed_at:
            try:
                from datetime import datetime, timedelta
                previous = datetime.fromisoformat(changed_at).replace(tzinfo=None)
                if utc_now() < previous + timedelta(days=30):
                    return jsonify({"error": "change_too_soon", "message": "密码每30天仅可修改一次"}), 429
            except (TypeError, ValueError):
                logger.warning("小程序用户 %s 的 password_changed_at 格式无效", _user_id)
        if not _set_account_password(_user_id, new_password):
            return jsonify({"error": "user_not_found", "message": "用户不存在"}), 404
        return jsonify({"ok": True})

    @bp.route("/account/delete", methods=["POST"])
    @_require_auth
    def account_delete(*args, _user_id: int, _user: dict, **kwargs):
        """二次确认后匿名化账号资料，并清理服务管理的文件。"""
        data = request.get_json(silent=True) or {}
        if str(data.get("confirm_text", "") or "").strip() != "注销账号":
            return jsonify({"error": "invalid_confirmation", "message": "请输入“注销账号”确认操作"}), 400
        profile = read_profile(_user)
        password = str(data.get("password", "") or "")
        expected = str(profile.get("password_hash", "") or "")
        salt = str(profile.get("password_salt", "") or "")
        if not expected or not secrets.compare_digest(_password_hash(password, salt), expected):
            return jsonify({"error": "invalid_credentials", "message": "当前密码不正确"}), 401
        from core.privacy_files import remove_managed_paths
        file_paths = db.anonymize_user(_user_id)
        remove_managed_paths(file_paths)
        db.record_audit_event("privacy", "account_deleted", _user_id, "user", str(_user_id), {"source": "miniapp"})
        return jsonify({"ok": True})
    
    @bp.route("/audio/<filename>", methods=["GET"])
    def serve_audio(filename):
        """Provide a short-lived, owner-bound media URL for audio tags."""
        try:
            grant = media_serializer.loads(request.args.get("access", ""), max_age=10 * 60)
        except Exception:
            return jsonify({"error": "invalid_media_access"}), 403
        from explain.tts_service import TTS_DATA_DIR
        safe_name = os.path.basename(filename or "")
        if not safe_name or safe_name != filename or not re.fullmatch(r"[A-Za-z0-9_.\-]+", safe_name):
            return jsonify({"error": "invalid_filename"}), 400
        # 签名令牌已同时绑定用户与文件名。TTS 缓存文件名在处理版本升级后
        # 变为 tts_<version>_<user_id>_...，不能再假定用户 ID 紧跟 tts_。
        if grant.get("filename") != safe_name or int(grant.get("user_id", 0) or 0) <= 0:
            return jsonify({"error": "invalid_media_access"}), 403
        base = os.path.abspath(TTS_DATA_DIR)
        path = os.path.abspath(os.path.join(base, safe_name))
        if os.path.commonpath([base, path]) != base:
            return jsonify({"error": "invalid_filename"}), 400
        if os.path.isfile(path):
            # Mock 模式会生成 WAV；真实服务也可能按配置返回其他格式。按文件头判断
            # 才能让小程序 InnerAudioContext 使用正确的解码器。
            with open(path, "rb") as audio_file:
                audio_header = audio_file.read(12)
            if audio_header.startswith(b"RIFF") and audio_header[8:12] == b"WAVE":
                mimetype = "audio/wav"
            elif audio_header.startswith(b"OggS"):
                mimetype = "audio/ogg"
            else:
                mimetype = "audio/mpeg"
            if reader_media_scheduler is not None:
                user_id = int(grant.get("user_id", 0))
                membership = entitlement_svc.get_for_user(user_id)
                response = Response(
                    stream_with_context(reader_media_scheduler.stream_file(
                        path, str(user_id), membership.get("level", "normal"),
                    )),
                    mimetype=mimetype,
                )
                response.content_length = os.path.getsize(path)
                response.cache_control.private = True
                response.cache_control.max_age = 600
                return response
            return send_file(path, mimetype=mimetype)
        return jsonify({"error": "not_found"}), 404
    
    @bp.route("/orders", methods=["POST"])
    @_require_auth
    def create_order(*args, _user_id: int, _user: dict, **kwargs):
        """创建绘本订单（小程序入口）。"""
        data = request.get_json(silent=True) or {}
        required = ["child_name", "child_age", "child_gender", "page_count"]
        for field in required:
            if field not in data:
                return jsonify({"error": f"缺少必填字段: {field}"}), 400
        
        child_name = data.get("child_name", "").strip()
        child_age = data.get("child_age", "").strip()
        child_gender = data.get("child_gender", "").strip()
        book_title = data.get("book_title", "").strip() or f"{child_name}的绘本"
        if not child_name or not child_age or not child_gender:
            return jsonify({"error": "请填写孩子姓名、年龄并选择性别"}), 400
        if len(book_title) > 60:
            return jsonify({"error": "绘本名称不能超过60个字"}), 400
        story_fields = normalize_creation_story_fields(data)
        child_personality = story_fields["child_personality"]
        try:
            page_count = int(data.get("page_count", 12))
        except (TypeError, ValueError):
            return jsonify({"error": "页数必须是数字"}), 400
        edition = str(data.get("edition", "electronic"))
        if edition != "electronic":
            return jsonify({"error": "Only digital storybooks are available."}), 400
        binding_type = ""
        child_id = data.get("child_id")
        photo_paths = []
        child_profile = {}
        assistant_session = str(data.get("assistant_session_id", "") or "").strip()
        if assistant_session:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", assistant_session):
                return jsonify({"error": "小绘会话无效，请重新打开创作助手"}), 400
            # 会话前缀携带账号，不接受客户端提供的任意文件路径。
            assistant_context = chat_agent.get_generation_context(_assistant_session_id(_user_id, assistant_session))
            photo_paths = [str(path) for path in assistant_context.get("photo_paths", [])[:2] if os.path.isfile(str(path))]
        if child_id not in (None, ""):
            try:
                child_id = int(child_id)
            except (TypeError, ValueError):
                return jsonify({"error": "孩子档案无效"}), 400
            child = _child_for_user(child_id, _user_id)
            if not child:
                return jsonify({"error": "孩子档案不存在或不属于当前用户"}), 404
            # 档案信息是可复用的唯一来源，防止客户端借 child_id 冒用别人的资料。
            child_profile = json.loads(child.get("profile_json") or "{}")
            child_name, child_age, child_gender = child["name"], child["age"], child["gender"]
            # 小程序表单照片已在选择时完成腾讯云审核；只使用其生成的卡通形象，
            # 不恢复或长期保留原始儿童照片。
            avatar_path = str(child_profile.get("cartoon_avatar_path", "") or "")
            if not photo_paths and avatar_path and os.path.isfile(avatar_path):
                photo_paths = [avatar_path]
        style = data.get("style", "1")
        
        try:
            price = get_book_price(page_count, edition=edition, binding_type=binding_type)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        
        draft = {
            "book_title": book_title,
            "child_name": child_name,
            "child_age": child_age,
            "child_gender": child_gender,
            "child_personality": child_personality,
            "photo_paths": photo_paths,
            "style": style,
            "source": "miniapp",
            "edition": edition,
            "binding_type": binding_type,
            "child_id": child_id,
            **story_fields,
        }
        metadata = {"child_id": child_id, "source": "miniapp", "binding_type": binding_type}
        if assistant_session:
            metadata["assistant_session_id"] = assistant_session
        shipping_quote = None
        if edition == "physical":
            address_id = str(data.get("shipping_address_id", "")).strip()
            addresses = _profile_addresses(_user)
            shipping_address = next(
                (item for item in addresses if item["id"] == address_id), None
            )
            if not shipping_address:
                shipping_address = next(
                    (item for item in addresses if item["is_default"]), None
                )
            if not shipping_address:
                return jsonify({"error": "购买打印版前，请先添加收货地址"}), 400
            draft["shipping_address"] = shipping_address
            draft["shipping_address_id"] = shipping_address["id"]
            metadata["shipping_address"] = shipping_address
            try:
                draw = _decode_shipping_draw(_user_id, str(data.get("shipping_draw_token", "") or ""))
                shipping_quote = shipping_service.quote(
                    user_id=_user_id,
                    address=shipping_address,
                    page_count=price.page_count,
                    product_amount_cents=price.amount_cents,
                    binding_type=binding_type,
                    draw_discount_bps=draw.get("discount_bps"), draw_label=draw.get("label", ""),
                )
            except ShippingQuoteError as exc:
                return jsonify({"error": str(exc)}), 422
            metadata["shipping_quote"] = shipping_quote

        if child_id in (None, ""):
            child_id = db.upsert_child(
                _user_id,
                name=child_name,
                age=child_age,
                gender=child_gender,
                profile=db._child_history_profile({
                    **data,
                    "child_personality": child_personality,
                }),
            )
            draft["child_id"] = child_id
            metadata["child_id"] = child_id
        
        amount_cents = shipping_quote["total_amount_cents"] if shipping_quote else price.amount_cents
        draft_order_no = str(data.get("draft_order_no", "") or "").strip()
        existing_draft_order = None
        if draft_order_no:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", draft_order_no):
                return jsonify({"error": "草稿订单无效，请从订单详情重新打开"}), 400
            existing_draft_order = db.get_order_by_no(draft_order_no)
            if (
                not existing_draft_order
                or int(existing_draft_order.get("user_id") or 0) != int(_user_id)
                or existing_draft_order.get("status") != "pending_payment"
                or existing_draft_order.get("product_code") != "book_generation"
            ):
                return jsonify({"error": "该草稿已不可编辑，请刷新订单后重试"}), 409

        # 同金额、套餐和履约方式的修改复用原支付订单；若报价变化则关闭旧订单，
        # 新建订单以避免第三方支付侧同一订单号金额不一致。
        can_reuse_draft_order = bool(
            existing_draft_order
            and existing_draft_order.get("provider") == "wechat_pay"
            and int(existing_draft_order.get("amount_cents") or 0) == int(amount_cents)
            and int(existing_draft_order.get("page_count") or 0) == int(price.page_count)
            and existing_draft_order.get("edition") == edition
            and (existing_draft_order.get("metadata") or {}).get("binding_type", "") == binding_type
        )
        if can_reuse_draft_order:
            order_id = existing_draft_order["id"]
            db.update_order(order_id, amount_cents=amount_cents, page_count=price.page_count, edition=edition, draft=draft, metadata=metadata)
        else:
            if existing_draft_order:
                db.update_order(existing_draft_order["id"], status="cancelled")
            order_id = db.create_order(
                user_id=_user_id, status="pending_payment", amount_cents=amount_cents,
                provider="wechat_pay", product_code="book_generation", page_count=price.page_count,
                edition=edition, draft=draft, metadata=metadata,
            )
        order = db.get_order(order_id)
        # 与网页端实物履约共用订单机器人；通知故障不会影响下单。
        fulfillment_notifications.order_created(order_id)
        
        return jsonify({
            "order": {
                "id": order["id"],
                "order_no": order["order_no"],
                "amount_cents": order["amount_cents"],
                "page_count": order["page_count"],
                "edition": order.get("edition", edition),
                "status": order["status"],
                "bill": customer_shipping_quote(
                    (order.get("metadata") or {}).get("shipping_quote")
                ),
            }
        })

    @bp.route("/shipping/quote", methods=["POST"])
    @_require_auth
    def shipping_quote(*args, _user_id: int, _user: dict, **kwargs):
        data = request.get_json(silent=True) or {}
        try:
            page_count = int(data.get("page_count", 12))
            binding_type = str(data.get("binding_type", "") or "").strip().lower()
            if not binding_type:
                raise ValueError("请选择装订方式：普通胶装或蝴蝶精装")
            product_price = get_book_price(
                page_count,
                edition="physical",
                binding_type=binding_type,
            )
        except (TypeError, ValueError):
            return jsonify({"error": "页数只能选择12、20、30，或31至50页"}), 400
        address_id = str(data.get("shipping_address_id", "") or "").strip()
        address = next(
            (item for item in _profile_addresses(_user) if item["id"] == address_id),
            None,
        )
        if not address:
            return jsonify({"error": "请选择有效的收货地址"}), 400
        try:
            draw = _decode_shipping_draw(_user_id, str(data.get("shipping_draw_token", "") or ""))
            quote = shipping_service.quote(
                user_id=_user_id,
                address=address,
                page_count=product_price.page_count,
                product_amount_cents=product_price.amount_cents,
                binding_type=binding_type, draw_discount_bps=draw.get("discount_bps"), draw_label=draw.get("label", ""),
            )
        except ShippingQuoteError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify({"quote": customer_shipping_quote(quote)})

    @bp.route("/orders", methods=["GET"])
    @_require_auth
    def orders_list(*args, _user_id: int, **kwargs):
        from sqlalchemy import select
        from core.datastore import Order
        with db.session_scope() as session:
            rows = session.scalars(
                select(Order)
                .where(Order.user_id == _user_id, Order.edition == "electronic")
                .order_by(Order.created_at.desc())
            ).all()
            orders = [db._as_dict(row) for row in rows]
        return jsonify({"orders": [_order_view(order, _user_id) for order in orders]})

    @bp.route("/orders/<order_no>", methods=["GET"])
    @_require_auth
    def order_detail(order_no: str, *args, _user_id: int, **kwargs):
        order = db.get_order_by_no(order_no)
        if not order or order.get("user_id") != _user_id:
            return jsonify({"error": "order_not_found"}), 404
        # 微信支付回调到达但进程在入队前中断时，订单详情承担网页端同样的补偿职责。
        if order.get("status") == "paid":
            _start_paid_generation(order)
            order = db.get_order(order["id"]) or order
        return jsonify({"order": _order_view(order, _user_id)})

    @bp.route("/orders/<order_no>/sync", methods=["POST"])
    @_require_auth
    def order_sync(order_no: str, *args, _user_id: int, **kwargs):
        order = db.get_order_by_no(order_no)
        if not order or order.get("user_id") != _user_id:
            return jsonify({"error": "order_not_found"}), 404
        _start_paid_generation(order)
        order = db.get_order(order["id"]) or order
        return jsonify({"order": _order_view(order, _user_id)})

    @bp.route("/tasks/<task_id>/retry", methods=["POST"])
    @_require_auth
    def task_retry(task_id: str, *args, _user_id: int, **kwargs):
        """复用统一队列重试本人的失败绘本任务。"""
        task = db.get_book_task(task_id)
        if not task or int(task.get("user_id") or 0) != int(_user_id):
            return jsonify({"error": "任务不存在"}), 404
        if task.get("status") not in {"failed", "needs_manual_review"}:
            return jsonify({"error": "当前任务无需重试"}), 400
        if task.get("order_id"):
            db.update_order(task["order_id"], status="submitted")
        return jsonify({"ok": True, "task_id": task_id, **generation_queue.enqueue(task_id, recovery=True)})

    @bp.route("/orders/<order_no>/cancel-request", methods=["POST"])
    @_require_auth
    def order_cancel_request(order_no: str, *args, _user_id: int, _user: dict, **kwargs):
        order = db.get_order_by_no(order_no)
        if not order or order.get("user_id") != _user_id:
            return jsonify({"error": "order_not_found"}), 404
        if order.get("status") != "paid" or db.get_book_task_by_order(order["id"]):
            return jsonify({"error": "绘本已开始生成，请联系客服处理"}), 409
        metadata = dict(order.get("metadata") or {})
        if not metadata.get("cancel_requested_at"):
            metadata["cancel_requested_at"] = int(time.time())
            db.update_order(order["id"], metadata=metadata)
            feedback_notifications.customer_feedback(
                0, _user_id, (_user or {}).get("display_name", ""),
                f"订单 {order_no} 提交了支付后取消申请", "", "小程序取消申请",
            )
        return jsonify({"ok": True, "message": "已提交客服取消申请，请留意客服回复"})

    @bp.route("/orders/<order_no>/pdf", methods=["GET"])
    @_require_auth
    def order_pdf(order_no: str, *args, _user_id: int, **kwargs):
        order = db.get_order_by_no(order_no)
        if not order or order.get("user_id") != _user_id:
            return jsonify({"error": "order_not_found"}), 404
        task = db.get_book_task_by_order(order["id"])
        pdf_path = (task or {}).get("output_pdf_path", "")
        if not task or task.get("status") != "done" or not pdf_path or not os.path.isfile(pdf_path):
            return jsonify({"error": "pdf_not_ready"}), 404
        # 该读取入口复用订单归属鉴权；不会暴露网页端签名下载链接或本地路径。
        return send_file(pdf_path, as_attachment=False, download_name=f"{order_no}.pdf", mimetype="application/pdf")
    
    @bp.route("/pay", methods=["POST"])
    @_require_auth
    def pay(*args, _user_id: int, _user: dict, **kwargs):
        """小程序支付：获取 JSAPI 调起支付参数。"""
        if not WECHAT_PAY_ENABLED:
            return jsonify({"error": "wechat_pay_disabled", "detail": "微信支付暂未启用"}), 503
        data = request.get_json(silent=True) or {}
        order_no = data.get("order_no", "")
        
        order = db.get_order_by_no(order_no)
        if not order or order["user_id"] != _user_id:
            return jsonify({"error": "order_not_found"}), 404
        if order["status"] not in ("draft", "pending_payment"):
            return jsonify({"error": "order_already_paid"}), 400

        free_purchase = _redeem_free_purchase(order)
        if free_purchase:
            paid_order = free_purchase["order"]
            task = free_purchase["task"]
            membership = free_purchase["membership"]
            return jsonify({
                "free_purchase_used": True,
                "status": (db.get_order(paid_order["id"]) or paid_order).get("status", "paid"),
                "payment": None,
                "task_id": (task or {}).get("task_id", ""),
                "purchased": is_voice_clone_product(paid_order.get("product_code", "")),
                "level": (membership or {}).get("level"),
            })
        
        if MOCK_WECHAT_PAY:
            # Mock 支付：直接标记已付款
            db.mark_order_paid(order["id"], provider_trade_no=f"mock_{uuid.uuid4().hex}")
            updated = db.get_order(order["id"])
            task = None if is_voice_clone_product(order.get("product_code", "")) else (_start_paid_generation(updated) if updated else None)
            return jsonify({
                "mock": True,
                "status": (db.get_order(order["id"]) or order).get("status", "paid"),
                "payment": None,
                "task_id": (task or {}).get("task_id", ""),
                "purchased": bool(updated and is_voice_clone_product(updated.get("product_code", ""))),
            })
        
        # openid 属于登录身份而非 users 表字段，从已验签的小程序 token 读取。
        openid = str(kwargs.get("_openid", "")).strip()
        try:
            payment = pay_svc.create_jsapi_payment(order, openid)
            return jsonify({"payment": payment, "order_no": order["order_no"]})
        except ValueError as e:
            # 入参问题（如缺少 openid），属于客户端错误
            logger.warning("JSAPI 支付参数错误 order_no=%s: %s", order_no, e)
            return jsonify({"error": str(e)}), 400
        except RuntimeError as e:
            # 支付配置不完整或微信下单接口返回错误，属于服务端未就绪
            logger.error("JSAPI 支付创建失败 order_no=%s: %s", order_no, e)
            admin_notifications.order_failed(order["id"], _user_id, str(e), {"source": "miniapp_jsapi"})
            return jsonify({"error": "payment_unavailable", "detail": str(e)}), 503
        except Exception as e:
            logger.exception("JSAPI 支付创建异常 order_no=%s: %s", order_no, e)
            admin_notifications.order_failed(order["id"], _user_id, str(e), {"source": "miniapp_jsapi"})
            return jsonify({"error": "payment_failed"}), 500
    
    @bp.route("/prices", methods=["GET"])
    def prices():
        """获取定价列表。"""
        return jsonify({"prices": list_book_prices()})
    
    @bp.route("/feedback", methods=["POST"])
    @_require_auth
    def feedback(*args, _user_id: int, _user: dict, **kwargs):
        """提交意见反馈。"""
        data = request.get_json(silent=True) or {}
        content = data.get("content", "").strip()
        if not content:
            return jsonify({"error": "反馈内容不能为空"}), 400
        
        from core.datastore import Feedback
        with db.session_scope() as session:
            row = Feedback(
                user_id=_user_id,
                content=content,
                contact=data.get("contact", "").strip(),
            )
            session.add(row)
            session.flush()
            fb_id = row.id
        feedback_notifications.customer_feedback(
            fb_id,
            _user_id,
            (_user or {}).get("display_name", ""),
            content,
            data.get("contact", "").strip(),
            "小程序",
        )
        return jsonify({"id": fb_id, "ok": True})
    
    @bp.route("/quote", methods=["GET"])
    def daily_quote():
        """获取每日暖句。"""
        quote = random.choice(_DAILY_QUOTES)
        return jsonify({"quote": quote})

    @bp.route("/subscriptions/config", methods=["GET"])
    @_require_auth
    def subscription_config(*args, **kwargs):
        """仅暴露已配置模板；未配置时空数组让前端静默降级。"""
        templates = [
            {"event": "payment_success", "template_id": MINIAPP_SUBSCRIBE_PAYMENT_TEMPLATE_ID},
            {"event": "book_ready", "template_id": MINIAPP_SUBSCRIBE_BOOK_READY_TEMPLATE_ID},
            {"event": "logistics_updated", "template_id": MINIAPP_SUBSCRIBE_LOGISTICS_TEMPLATE_ID},
        ]
        return jsonify({"templates": [item for item in templates if item["template_id"]]})
    
    # ============================
    # 音色选择（与网页端共用同一份目录）
    # ============================

    @bp.route("/voices", methods=["GET"])
    @_require_auth
    def voices_list(*args, _user_id: int, _user: dict, **kwargs):
        """可选讲解音色，附带当前选择与语音权限。"""
        profile = read_profile(_user)
        voice_access = entitlement_svc.get_voice_access(_user_id, "voice_explain")
        membership = entitlement_svc.get_for_user(_user_id)
        is_vip = is_vip_level(membership.get("level"))
        can_use_clone = entitlement_svc.has(_user_id, "voice_clone")
        voices = []
        for voice in list_voices():
            item = dict(voice)
            is_default = item.get("id") == DEFAULT_VOICE
            item["allowed"] = bool(voice_access["allowed"] and (is_default or is_vip))
            item["condition"] = "VIP 及以上可用"
            voices.append(item)
        cloned = get_cloned_voice(db, _user_id)
        return jsonify({
            "voices": voices,
            "selected": resolve_voice(profile.get("explain_voice", ""), DEFAULT_VOICE),
            "can_use_voice": voice_access["allowed"],
            "voice_trial": voice_access["is_trial"],
            "voice_trial_remaining": voice_access["remaining"],
            "can_use_reader_assistant": entitlement_svc.has(_user_id, "text_explain"),
            "custom_voice": {
                "id": str(cloned.get("voice_id") or ""),
                "name": str(cloned.get("name") or "我的定制音色"),
                "description": "使用专属复刻声音陪读",
                "allowed": bool(can_use_clone and cloned.get("status") == "active" and cloned.get("voice_id")),
                "condition": "购买声音复刻后可用" if not can_use_clone else "请先完成声音复刻并启用",
            },
        })

    @bp.route("/voices/select", methods=["POST"])
    @_require_auth
    def voices_select(*args, _user_id: int, _user: dict, **kwargs):
        data = request.get_json(silent=True) or {}
        voice_id = str(data.get("voice_id", "")).strip()
        if not entitlement_svc.has(_user_id, "voice_explain"):
            return jsonify({"error": "开通会员后可选择讲解音色。"}), 403
        # 音色 ID 来自客户端，必须收敛到白名单，否则可指定任意付费音色
        if not is_valid_voice(voice_id):
            return jsonify({"error": "音色不存在"}), 400
        save_explain_voice(db, _user_id, voice_id)
        return jsonify({"ok": True, "voice_id": voice_id})

    # ============================
    # 会员
    # ============================

    @bp.route("/membership", methods=["GET"])
    @_require_auth
    def membership_status(*args, _user_id: int, _user: dict, **kwargs):
        info = entitlement_svc.get_for_user(_user_id)
        expires_at = info.get("expires_at")
        return jsonify({
            "level": info["level"],
            "raw_level": info.get("raw_level", info["level"]),
            "expired": info.get("expired", False),
            "expires_at": expires_at.isoformat() if hasattr(expires_at, "isoformat") else expires_at,
            "entitlements": info["entitlements"],
            "voice_quota": entitlement_svc.get_voice_quota(_user_id),
        })

    @bp.route("/membership/plans", methods=["GET"])
    def membership_plans():
        return jsonify({"plans": list_membership_plans()})

    @bp.route("/membership/order", methods=["POST"])
    @_require_auth
    def membership_order(*args, _user_id: int, _user: dict, **kwargs):
        """创建会员订单。开通在支付回调里完成，这里不发放权益。"""
        if not WECHAT_PAY_ENABLED:
            return jsonify({"error": "wechat_pay_disabled", "detail": "微信支付暂未启用"}), 503
        data = request.get_json(silent=True) or {}
        current_level = entitlement_svc.get_for_user(_user_id).get("level", "normal")
        is_vip_upgrade = current_level == "vip" and data.get("plan_code") == "svip_monthly"
        try:
            plan = get_membership_plan(data.get("plan_code", ""), allow_unavailable_svip=is_vip_upgrade)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        amount_cents = membership_price_for_user(plan, current_level)

        order_id = db.create_order(
            user_id=_user_id,
            status="pending_payment",
            amount_cents=amount_cents,
            provider="wechat_pay" if not MOCK_WECHAT_PAY else "mock",
            product_code=plan.code,
            metadata={
                "source": "miniapp",
                "membership_level": plan.level,
                "days": plan.days,
                "period": plan.period,
                "charged_amount_cents": amount_cents,
                "upgrade_from": current_level if is_vip_upgrade else "",
            },
        )
        order = db.get_order(order_id)

        free_purchase = _redeem_free_purchase(order)
        if free_purchase:
            membership = free_purchase["membership"] or {}
            return jsonify({
                "requires_payment": False,
                "free_purchase_used": True,
                "order_no": order["order_no"],
                "level": membership.get("level"),
            })

        if MOCK_WECHAT_PAY:
            db.mark_order_paid(order_id, provider_trade_no=f"mock_vip_{uuid.uuid4().hex[:16]}")
            result = db.grant_membership(_user_id, plan.level, plan.days, plan.period)
            return jsonify({
                "mock": True,
                "requires_payment": False,
                "order_no": order["order_no"],
                "level": result.get("level"),
            })

        # 小程序走 JSAPI 支付，前端拿 order_no 再调 /pay 换调起参数
        return jsonify({
            "requires_payment": True,
            "order_no": order["order_no"],
            "amount_cents": order["amount_cents"],
            "plan": {"code": plan.code, "label": plan.label, "level": plan.level},
        })

    # ============================
    # 语音提问（按住说话）
    # ============================

    @bp.route("/asr", methods=["POST"])
    @_require_auth
    def asr(*args, _user_id: int, _user: dict, **kwargs):
        """录音转文字。只做识别，答问仍走 /explain，便于用户确认后再提交。"""
        voice_access = entitlement_svc.get_voice_access(_user_id, "voice_qa")
        if not voice_access["allowed"]:
            return jsonify({
                "error": "免费体验次数已用完，开通 VIP 后可继续使用语音提问。",
                "voice_locked": True,
                "voice_trial_remaining": 0,
            }), 403
        asr_status = asr_svc.availability_status()
        if asr_status != "available":
            return jsonify({
                "error": "语音功能即将开放，请先手动输入问题。",
                "voice_status": asr_status,
                "voice_trial_remaining": voice_access["remaining"],
            }), 503

        audio_file = request.files.get("audio")
        if not audio_file:
            return jsonify({"error": "没有收到录音"}), 400
        audio_bytes = audio_file.read(ASR_MAX_AUDIO_BYTES + 1)
        if len(audio_bytes) > ASR_MAX_AUDIO_BYTES:
            return jsonify({"error": "录音太长了，请说得简短一些"}), 413

        try:
            duration_seconds = float(request.form.get("duration_seconds", 0) or 0)
        except (TypeError, ValueError):
            duration_seconds = 0
        if duration_seconds <= 0:
            duration_seconds = max(1, len(audio_bytes) / 32000)
        voice_quota = entitlement_svc.get_voice_quota(_user_id)
        if voice_quota["enabled"]:
            quota_check = entitlement_svc.check_voice_seconds(
                _user_id, "voice_qa", duration_seconds
            )
            if not quota_check["allowed"]:
                message = (
                    "今日语音提问额度已用完，请明天再试。"
                    if quota_check["reason"] == "daily"
                    else "本月语音提问额度已用完，请下月再试。"
                )
                return jsonify({
                    "error": message,
                    "voice_locked": True,
                    "voice_quota_locked": True,
                    "voice_quota": voice_quota,
                    "voice_trial_remaining": voice_access["remaining"],
                }), 403

        filename = (audio_file.filename or "").lower()
        audio_format = "pcm"
        for candidate in ("wav", "ogg", "mp3"):
            if filename.endswith("." + candidate):
                audio_format = candidate
                break

        try:
            text = asr_svc.transcribe(audio_bytes, audio_format=audio_format)
        except AsrError as exc:
            return jsonify({"error": str(exc)}), 502
        if not text:
            return jsonify({"error": "没有听清，请再说一次"}), 200
        if voice_quota["enabled"]:
            voice_quota = entitlement_svc.consume_voice_seconds(
                _user_id, "voice_qa", duration_seconds
            ).get("quota", voice_quota)
        elif voice_access["is_trial"]:
            voice_access = entitlement_svc.consume_voice_trial(_user_id, "voice_qa")
        return jsonify({
            "text": text,
            "voice_trial_remaining": voice_access["remaining"],
            "voice_quota": voice_quota,
        })

    # ============================
    # 声音复刻：VIP/SVIP 一次性加购，SVIP 享折扣与优先队列
    # ============================

    @bp.route("/voice-clone/discount-draw", methods=["POST"])
    @_require_auth
    def voice_clone_discount_draw(*args, _user_id: int, **kwargs):
        level = entitlement_svc.get_for_user(_user_id).get("level", "normal")
        if level != "svip":
            return jsonify({"error": "仅 SVIP 可抽取复刻优惠"}), 403
        if db.has_paid_product(_user_id, VOICE_CLONE_PRODUCT_CODE):
            return jsonify({"error": "你已开通声音复刻，无需重复购买"}), 409
        draw = _clone_discount_payload(_user_id, create=True)
        return jsonify({
            "drawn_once": True,
            "already_drawn": not draw["is_first_draw"],
            **draw,
        })

    @bp.route("/voice-clone/order", methods=["POST"])
    @_require_auth
    def voice_clone_order(*args, _user_id: int, **kwargs):
        """创建声音复刻加购订单，支付成功后才能提交录音。"""
        if not WECHAT_PAY_ENABLED:
            return jsonify({"error": "wechat_pay_disabled", "detail": "微信支付暂未启用"}), 503
        level = entitlement_svc.get_for_user(_user_id).get("level", "normal")
        if level not in {"vip", "svip"}:
            return jsonify({"error": "声音复刻仅限有效 VIP 或 SVIP 购买"}), 403
        if db.has_paid_product(_user_id, VOICE_CLONE_PRODUCT_CODE):
            return jsonify({"error": "你已开通声音复刻，无需重复购买"}), 409

        existing_order = db.get_pending_product_order(_user_id, VOICE_CLONE_PRODUCT_CODE)
        # 与花朵订单相同，重新发起时必须生成新预支付单，不能沿用已失效订单。
        if existing_order:
            db.update_order(existing_order["id"], status="cancelled")

        data = request.get_json(silent=True) or {}
        discount_bps = None
        if level == "svip":
            token = str(data.get("discount_draw_token", "") or "")
            if not token:
                return jsonify({"error": "请先抽取 SVIP 专属优惠"}), 400
            try:
                draw = clone_discount_serializer.loads(token, max_age=1800)
                discount_bps = int(draw.get("discount_bps", -1))
            except (BadSignature, SignatureExpired, TypeError, ValueError):
                return jsonify({"error": "SVIP 优惠已失效，请重新抽取"}), 400
            if (
                int(draw.get("user_id", 0)) != int(_user_id)
                or draw.get("level") != "svip"
                or discount_bps not in dict(SVIP_CLONE_DISCOUNT_OPTIONS)
            ):
                return jsonify({"error": "SVIP 优惠无效，请重新抽取"}), 400
            saved_draw = db.get_voice_clone_discount_draw(_user_id)
            if not saved_draw or int(saved_draw["discount_bps"]) != discount_bps:
                return jsonify({"error": "SVIP 优惠与首次抽签结果不一致"}), 400
        offer = voice_clone_offer(level, discount_bps)
        order_id = db.create_order(
            user_id=_user_id, status="pending_payment", amount_cents=offer.amount_cents,
            provider="mock" if MOCK_WECHAT_PAY else "wechat_pay",
            product_code=VOICE_CLONE_PRODUCT_CODE,
            metadata={
                "source": "miniapp", "clone_membership_level": level,
                "base_amount_cents": VOICE_CLONE_BASE_CENTS,
                "discount_bps": offer.discount_bps, "discount_label": offer.discount_label,
            },
        )
        order = db.get_order(order_id)
        free_purchase = _redeem_free_purchase(order)
        if free_purchase:
            return jsonify({
                "requires_payment": False,
                "free_purchase_used": True,
                "order_no": order["order_no"],
                "purchased": True,
            })
        if MOCK_WECHAT_PAY:
            db.mark_order_paid(order_id, provider_trade_no=f"mock_clone_{uuid.uuid4().hex[:16]}")
            return jsonify({"mock": True, "requires_payment": False, "order_no": order["order_no"], "purchased": True})
        return jsonify({
            "requires_payment": True, "order_no": order["order_no"],
            "amount_cents": order["amount_cents"],
            "offer": {"discount_bps": offer.discount_bps, "discount_label": offer.discount_label},
        })

    @bp.route("/voice-clone", methods=["GET"])
    @_require_auth
    def voice_clone_status(*args, _user_id: int, _user: dict, **kwargs):
        info = entitlement_svc.get_for_user(_user_id)
        level = info.get("level", "normal")
        purchased = db.has_paid_product(_user_id, VOICE_CLONE_PRODUCT_CODE)
        row = db.get_voice_clone_request(_user_id) or {}
        deadline = row.get("deadline_at")
        return jsonify({
            "feature_enabled": ENABLE_VOICE_CLONE,
            "can_clone": ENABLE_VOICE_CLONE and entitlement_svc.has(_user_id, "voice_clone"),
            "purchase": {
                "eligible": level in {"vip", "svip"}, "purchased": purchased,
                "base_amount_cents": VOICE_CLONE_BASE_CENTS,
                "svip_discount_options": [
                    {"discount_bps": bps, "label": label}
                    for bps, label in SVIP_CLONE_DISCOUNT_OPTIONS
                ] if level == "svip" else [],
                "svip_discount_draw": (
                    _clone_discount_payload(_user_id)
                    if level == "svip" and not purchased else {}
                ),
            },
            "voice": with_demo_url(get_cloned_voice(db, _user_id), MINIAPP_AUDIO_PREFIX),
            "recording_text": VOICE_CLONE_RECORDING_TEXT,
            "demo_text": VOLCANO_CLONE_DEMO_TEXT,
            "request": {
                "status": row.get("status", ""),
                "queue_position": clone_queue.queue_position(_user_id),
                "deadline_at": deadline.isoformat() if hasattr(deadline, "isoformat") else deadline,
                "max_wait_hours": CLONE_MAX_WAIT_HOURS,
                "max_wait_days": CLONE_MAX_WAIT_HOURS / 24,
            } if row else None,
        })

    @bp.route("/voice-clone", methods=["POST"])
    @_require_auth
    def voice_clone_submit(*args, _user_id: int, _user: dict, **kwargs):
        """提交录音排队复刻。

        不即时训练：音色槽位按下单量阶梯计价，攒批采购才划算。
        用户最长等待时间由 CLONE_MAX_WAIT_HOURS 控制，到点强制下单。
        """
        if not ENABLE_VOICE_CLONE:
            return jsonify({"error": "声音复刻功能暂未开放"}), 403
        if not entitlement_svc.has(_user_id, "voice_clone"):
            return jsonify({"error": "请先购买声音复刻，并保持有效 VIP 或 SVIP 会员", "voice_locked": True}), 403
        if request.form.get("voice_clone_consent") != "yes":
            return jsonify({"error": "请确认已获得录音者授权"}), 400

        audio_file = request.files.get("audio")
        if not audio_file:
            return jsonify({"error": "请上传录音文件"}), 400
        audio_bytes = audio_file.read(CLONE_MAX_AUDIO_BYTES + 1)
        if len(audio_bytes) > CLONE_MAX_AUDIO_BYTES:
            return jsonify({"error": "录音文件太大，请控制在 10MB 以内"}), 413

        raw_ext = os.path.splitext(audio_file.filename or "")[1].lower().lstrip(".")
        audio_format = raw_ext if raw_ext in {"wav", "mp3", "ogg", "m4a", "aac", "pcm"} else "wav"
        voice_name = str(request.form.get("name", "")).strip()[:20] or "我的声音"

        row = clone_queue.enqueue(
            user_id=_user_id,
            audio_bytes=audio_bytes,
            voice_name=voice_name,
            audio_format=audio_format,
            reference_text=str(request.form.get("reference_text", "")).strip()[:300],
        )
        db.record_audit_event(
            "privacy", "voice_clone_consent", _user_id, "voice_clone_request", str(row["id"]),
            {"retention": "delete_after_training_or_user_deletion"},
        )
        try:
            decision = clone_queue.evaluate_batch()
            if decision.should_order:
                voice_clone_purchase_monitor.scan_once()
            elif decision.reason == "slots_available":
                clone_queue.process_queue()
        except Exception:
            logger.exception("复刻批次评估失败（不影响排队）")

        deadline = row.get("deadline_at")
        return jsonify({
            "queued": True,
            "status": row.get("status", "queued"),
            "queue_position": clone_queue.queue_position(_user_id),
            "deadline_at": deadline.isoformat() if hasattr(deadline, "isoformat") else deadline,
            "max_wait_hours": CLONE_MAX_WAIT_HOURS,
            "max_wait_days": CLONE_MAX_WAIT_HOURS / 24,
        })

    @bp.route("/voice-clone/confirm", methods=["POST"])
    @_require_auth
    def voice_clone_confirm(*args, _user_id: int, _user: dict, **kwargs):
        """试听满意后确认启用。确认前不会用于合成。"""
        if not entitlement_svc.has(_user_id, "voice_clone"):
            return jsonify({"error": "请先购买声音复刻，并保持有效 VIP 或 SVIP 会员"}), 403
        voice = get_cloned_voice(db, _user_id)
        if not voice.get("voice_id"):
            return jsonify({"error": "还没有复刻过声音"}), 400
        voice["status"] = "active"
        voice.pop("demo_playback_url", None)
        save_cloned_voice(db, _user_id, voice)
        return jsonify({"voice": with_demo_url(voice, MINIAPP_AUDIO_PREFIX)})

    @bp.route("/voice-clone", methods=["DELETE"])
    @_require_auth
    def voice_clone_delete(*args, _user_id: int, _user: dict, **kwargs):
        from core.privacy_files import remove_managed_paths
        row = db.get_voice_clone_request(_user_id) or {}
        if row.get("status") == "training":
            return jsonify({"error": "声音正在训练，请完成后再删除"}), 409
        # 训练中的录音正被工作进程读取，不能并发删除；其余状态均可安全清理。
        if row.get("id") and row.get("status") in {"queued", "ordering", "failed", "pending_confirm"}:
            db.update_voice_clone_request(
                row["id"], status="deleted", audio_path="", error_message=""
            )
            remove_managed_paths([str(row.get("audio_path") or "")])
        save_cloned_voice(db, _user_id, {})
        db.record_audit_event("privacy", "voice_clone_deleted", _user_id, "voice_clone", str(row.get("id", "")), {})
        return jsonify({"ok": True})

    return bp
