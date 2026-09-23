import json
import os
import re
import uuid
import calendar
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    case,
    delete,
    event,
    func,
    inspect,
    select,
    text,
    update,
    and_,
    or_,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from config import DATABASE_URL, INTERNAL_TEST_ACCOUNTS
from .time_utils import utc_now
from .privacy_files import chat_artifact_paths, remove_legacy_avatar_index_entries, task_artifact_paths, user_scoped_artifact_paths
from .redaction import redact_text


def _json_dump(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _json_load(value: Optional[str], default: Any = None) -> Any:
    if not value:
        return {} if default is None else default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {} if default is None else default


_AUDIT_BLOCKED_KEYS = {"password", "token", "phone", "address", "audio", "photo", "path", "content", "message", "secret"}
ACCOUNT_IDENTITY_SOURCE = "account"
LEGACY_ACCOUNT_IDENTITY_SOURCES = ("web_custom", "miniapp_custom")


def _audit_details(value: Any) -> Dict[str, Any]:
    """Keep audit rows useful without preserving original personal content."""
    if not isinstance(value, dict):
        return {}
    result: Dict[str, Any] = {}
    for key, item in value.items():
        key = str(key)[:64]
        if any(blocked in key.lower() for blocked in _AUDIT_BLOCKED_KEYS):
            result[key] = "<redacted>"
        elif isinstance(item, (str, int, float, bool)) or item is None:
            result[key] = redact_text(item, limit=120) if isinstance(item, str) else item
        elif isinstance(item, (list, tuple)):
            result[key] = {"count": len(item)}
        elif isinstance(item, dict):
            result[key] = {"keys": len(item)}
    return result


def _payment_event_summary(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Retain reconciliation fields, never callback customer/contact content."""
    transaction = payload.get("transaction", payload) if isinstance(payload, dict) else {}
    amount = transaction.get("amount", {}) if isinstance(transaction, dict) else {}
    return {
        "transaction_id": str(
            transaction.get("transaction_id") or transaction.get("trade_no") or ""
        )[:96],
        "out_trade_no": str(transaction.get("out_trade_no", ""))[:96],
        "trade_state": str(
            transaction.get("trade_state") or transaction.get("trade_status") or ""
        )[:32],
        "amount_total": (
            amount.get("total")
            if isinstance(amount, dict) and amount.get("total") is not None
            else transaction.get("total_amount")
        ),
    }


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    phone: Mapped[str] = mapped_column(String(32), default="", index=True)
    profile_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(24), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class UserIdentity(Base):
    __tablename__ = "user_identities"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_identity_source_external"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    external_id: Mapped[str] = mapped_column(String(160), index=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class UserActivity(Base):
    """Latest authenticated web activity for privacy-conscious operations metrics."""

    __tablename__ = "user_activity"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class Child(Base):
    __tablename__ = "children"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    age: Mapped[str] = mapped_column(String(32), default="")
    gender: Mapped[str] = mapped_column(String(32), default="")
    profile_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(24), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class Membership(Base):
    __tablename__ = "memberships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    level: Mapped[str] = mapped_column(String(16), default="normal")
    status: Mapped[str] = mapped_column(String(24), default="active")
    starts_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    entitlements_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class UserNotification(Base):
    """Durable in-site notices, deduplicated by a business-specific key."""

    __tablename__ = "user_notifications"
    __table_args__ = (UniqueConstraint("notification_key", name="uq_user_notification_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    notification_key: Mapped[str] = mapped_column(String(180), index=True)
    category: Mapped[str] = mapped_column(String(48), index=True)
    title: Mapped[str] = mapped_column(String(160), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_no: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(24), default="draft", index=True)
    # 锁定总价用于商品/运费校验；实收金额单独保存，免单时为 0。
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    charged_amount_cents: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    provider: Mapped[str] = mapped_column(String(32), default="wechat_pay")
    provider_trade_no: Mapped[str] = mapped_column(String(96), default="", index=True)
    product_code: Mapped[str] = mapped_column(String(48), default="book_generation")
    page_count: Mapped[int] = mapped_column(Integer, default=12)
    edition: Mapped[str] = mapped_column(String(16), default="electronic", index=True)  # "electronic" | "physical"
    print_shop_id: Mapped[Optional[int]] = mapped_column(ForeignKey("print_shops.id"), nullable=True, index=True)
    tracking_company: Mapped[str] = mapped_column(String(64), default="")  # express company
    tracking_number: Mapped[str] = mapped_column(String(128), default="")  # tracking number
    factory_status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    factory_note: Mapped[str] = mapped_column(Text, default="")
    factory_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class PaymentEvent(Base):
    __tablename__ = "payment_events"
    __table_args__ = (UniqueConstraint("provider", "event_id", name="uq_payment_provider_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), index=True)
    event_id: Mapped[str] = mapped_column(String(128), index=True)
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(64), default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (UniqueConstraint("channel", "external_session_id", name="uq_chat_channel_session"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    channel: Mapped[str] = mapped_column(String(32), index=True)
    external_session_id: Mapped[str] = mapped_column(String(160), index=True)
    state: Mapped[str] = mapped_column(String(32), default="collecting", index=True)
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id"), index=True)
    role: Mapped[str] = mapped_column(String(24))
    content: Mapped[str] = mapped_column(Text, default="")
    external_message_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, unique=True, index=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class BookTask(Base):
    __tablename__ = "book_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(String(96), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    child_id: Mapped[Optional[int]] = mapped_column(ForeignKey("children.id"), nullable=True, index=True)
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"), nullable=True, unique=True, index=True)
    source: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    page_count: Mapped[int] = mapped_column(Integer, default=12)
    api_choice: Mapped[str] = mapped_column(String(24), default="ark")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    step: Mapped[str] = mapped_column(String(160), default="")
    queue_position: Mapped[int] = mapped_column(Integer, default=0)
    estimated_wait_seconds: Mapped[int] = mapped_column(Integer, default=0)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    input_json: Mapped[str] = mapped_column(Text, default="{}")
    checkpoint_json: Mapped[str] = mapped_column(Text, default="{}")
    output_pdf_path: Mapped[str] = mapped_column(Text, default="")
    print_pdf_path: Mapped[str] = mapped_column(Text, default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class CommunityBook(Base):
    """用户明确同意后公开展示的完整绘本。"""

    __tablename__ = "community_books"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("book_tasks.task_id"), unique=True, index=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # pending / published / hidden / rejected；第一版由基础规则自动审核。
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    author_name: Mapped[str] = mapped_column(String(120), default="绘芽小画家")
    review_note: Mapped[str] = mapped_column(String(240), default="")
    like_count: Mapped[int] = mapped_column(Integer, default=0)
    flower_count: Mapped[int] = mapped_column(Integer, default=0)
    consented_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    hidden_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class CommunityLike(Base):
    """同一用户只能为同一本社区绘本点赞一次。"""

    __tablename__ = "community_likes"
    __table_args__ = (UniqueConstraint("community_book_id", "user_id", name="uq_community_like"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    community_book_id: Mapped[int] = mapped_column(ForeignKey("community_books.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class FlowerAccount(Base):
    """花朵仅是站内积分，不是可提现的充值余额。"""

    __tablename__ = "flower_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    balance: Mapped[int] = mapped_column(Integer, default=0)
    last_daily_claim_date: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class FlowerLedger(Base):
    """花朵变动流水；余额只作为读取优化，流水才是审计依据。"""

    __tablename__ = "flower_ledger"
    __table_args__ = (UniqueConstraint("event_key", name="uq_flower_ledger_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amount: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(32), index=True)
    event_key: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    community_book_id: Mapped[Optional[int]] = mapped_column(ForeignKey("community_books.id"), nullable=True, index=True)
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)


class FlowerCoupon(Base):
    """由花朵兑换的单次优惠券，订单支付成功后才会核销。"""

    __tablename__ = "flower_coupons"
    __table_args__ = (UniqueConstraint("code", name="uq_flower_coupon_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    code: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    coupon_type: Mapped[str] = mapped_column(String(32), index=True)
    discount_cents: Mapped[int] = mapped_column(Integer, default=0)
    min_order_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    reserved_order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    reserved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    used_order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"), nullable=True, unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


FLOWER_COUPON_OFFERS = {
    "discount_5": {"flowers": 50, "discount_cents": 500, "min_order_cents": 5000},
    "discount_99": {"flowers": 100, "discount_cents": 990, "min_order_cents": 9900},
}


class BookRetentionSelection(Base):
    """One current self-service cleanup choice per user."""

    __tablename__ = "book_retention_selections"
    __table_args__ = (UniqueConstraint("user_id", name="uq_book_retention_selection_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source_level: Mapped[str] = mapped_column(String(16), default="normal")
    quota: Mapped[int] = mapped_column(Integer, default=5)
    required_delete_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    selected_task_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(String(96), index=True)
    asset_type: Mapped[str] = mapped_column(String(32), index=True)
    path: Mapped[str] = mapped_column(Text)
    retained: Mapped[bool] = mapped_column(Boolean, default=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class VoicePlaybackSession(Base):
    """Aggregated, owner-bound playback telemetry for voice preference ranking."""

    __tablename__ = "voice_playback_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    playback_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    task_id: Mapped[str] = mapped_column(String(96), index=True)
    page_number: Mapped[int] = mapped_column(Integer, default=1)
    voice_id: Mapped[str] = mapped_column(String(128), index=True)
    played_seconds: Mapped[int] = mapped_column(Integer, default=0)
    completed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class AdminAlert(Base):
    __tablename__ = "admin_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_type: Mapped[str] = mapped_column(String(48), index=True)
    severity: Mapped[str] = mapped_column(String(16), default="error", index=True)
    status: Mapped[str] = mapped_column(String(24), default="open", index=True)
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    task_id: Mapped[str] = mapped_column(String(96), default="", index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text)
    details_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AuditEvent(Base):
    """Append-only operational/privacy audit trail with no raw child data."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[str] = mapped_column(String(32), index=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    actor_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    subject_type: Mapped[str] = mapped_column(String(32), default="")
    subject_id: Mapped[str] = mapped_column(String(96), default="", index=True)
    details_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)



class VoiceSlot(Base):
    """已购买的声音复刻音色槽位。

    槽位是一次性买断的资源（付一次钱永久持有，含 15 次训练机会），
    所以必须记录归属——同一个槽位被两个用户训练会覆盖掉前一个人的声纹。
    """

    __tablename__ = "voice_slots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    speaker_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    # free（空闲可分配）/ assigned（已分配给用户）/ retired（作废不再使用）
    status: Mapped[str] = mapped_column(String(16), default="free", index=True)
    assigned_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    batch_no: Mapped[str] = mapped_column(String(48), default="", index=True)
    unit_price_cents: Mapped[int] = mapped_column(Integer, default=0)
    training_times_left: Mapped[int] = mapped_column(Integer, default=15)
    purchased_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    assigned_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class VoiceCloneRequest(Base):
    """用户提交的声音复刻申请，攒批后统一采购槽位再训练。

    不即时训练是为了凑够阶梯采购量降本；但排队有硬上限，
    到点必须强制下单，不能为了凑单让用户无限等待。
    """

    __tablename__ = "voice_clone_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    voice_name: Mapped[str] = mapped_column(String(64), default="我的声音")
    audio_path: Mapped[str] = mapped_column(String(512), default="")
    audio_format: Mapped[str] = mapped_column(String(16), default="wav")
    reference_text: Mapped[str] = mapped_column(Text, default="")
    # queued（排队中）/ ordering（已纳入采购批次，等槽位到货）/ training（训练中）
    # / pending_confirm（待用户试听确认）/ active（已启用）/ failed / cancelled
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    speaker_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    batch_no: Mapped[str] = mapped_column(String(48), default="", index=True)
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class VoiceCloneDiscountDraw(Base):
    """SVIP 声音复刻的一次性抽签结果；同一用户只能保留一条。"""

    __tablename__ = "voice_clone_discount_draws"
    __table_args__ = (UniqueConstraint("user_id", name="uq_voice_clone_discount_draw_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    discount_bps: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class FreePurchaseGrant(Base):
    """后台发放的一次性全品类免单资格。"""

    __tablename__ = "free_purchase_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # active（可用）/ consumed（已核销）/ revoked（已撤销）
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    consumed_order_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("orders.id"), nullable=True, unique=True, index=True
    )
    granted_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    content: Mapped[str] = mapped_column(Text)
    contact: Mapped[str] = mapped_column(String(160), default="")
    status: Mapped[str] = mapped_column(String(24), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class PrintConfig(Base):
    __tablename__ = "print_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    config_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    config_value: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(String(256), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class PrintShop(Base):
    __tablename__ = "print_shops"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    username: Mapped[str] = mapped_column(String(64), default="", index=True)
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    province: Mapped[str] = mapped_column(String(40), default="")
    city: Mapped[str] = mapped_column(String(40), default="")
    district: Mapped[str] = mapped_column(String(40), default="")
    address: Mapped[str] = mapped_column(String(240), default="")
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    base_shipping_cents: Mapped[int] = mapped_column(Integer, default=1200)
    included_distance_km: Mapped[int] = mapped_column(Integer, default=50)
    distance_step_km: Mapped[int] = mapped_column(Integer, default=500)
    extra_per_step_cents: Mapped[int] = mapped_column(Integer, default=300)
    max_distance_km: Mapped[int] = mapped_column(Integer, default=0)
    same_city_shipping_cents: Mapped[int] = mapped_column(Integer, default=1200)
    same_province_shipping_cents: Mapped[int] = mapped_column(Integer, default=1500)
    cross_province_shipping_cents: Mapped[int] = mapped_column(Integer, default=2000)
    remote_surcharge_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


DEFAULT_PRINT_CONFIG = {
    "paper_size": "210x210mm",
    "binding": "perfect_binding",
    "paper_type": "200g_coated_matte",
    "cover": "250g_coated_matte",
    "color": "CMYK",
}


# 面向家长的操作教程以结构化 JSON 保存，便于前端展示与后台维护。
DEFAULT_TUTORIAL_MODULES = [
    {"slug": "home", "title": "书屋", "summary": "从这里开始创作，也能发现社区里温暖的亲子故事。", "icon": "🏠", "sort_order": 10, "content": {"intro": "书屋是绘芽的首页，适合从这里开始创作，也能看看大家正在分享的绘本故事。", "steps": ["点击“开始创作”或顶部“创作”，进入绘本创作页面。", "页面会随机展示一句暖心话语，陪伴家长和孩子开启创作。", "首页下方的“绘本社区”会展示其他家庭主动公开的完整绘本，点击即可阅读。", "打开绘本后可先选择陪读声音，也可暂不使用语音直接阅读。"], "tips": ["未登录时无法查看自己保存的绘本，建议先登录账号。", "绘本生成进度请前往“订单”查看。"], "faqs": [{"question": "首页的绘本社区显示什么？", "answer": "显示由创作者主动选择完整公开的绘本，首页最多展示三本。"}, {"question": "为什么没有看到新绘本？", "answer": "请先确认是否已完成支付，再到“订单”查看生成状态。"}]}},
    {"slug": "create", "title": "创作", "summary": "填写孩子信息，或和小绘聊天，生成专属故事。", "icon": "🎨", "sort_order": 20, "content": {"intro": "创作页提供填表创作和智能填表助手两种方式。信息越完整，故事通常会越贴近孩子。", "steps": ["填写孩子姓名、年龄和性别，这三项为必填信息。", "按需补充性格、爱好、喜欢的动物、最近发生的事和特别愿望等内容。", "也可点击左下角的小绘，用聊天方式说明孩子和故事想法，小绘会协助整理并填写表单。", "照片为选填，最多上传两张；勾选监护人授权后上传，照片会用于让绘本角色更像孩子。", "选择页数后提交电子绘本订单并完成支付，系统会开始后台生成。"], "tips": ["不上传照片时，系统也会根据填写信息自动设计卡通主角。"], "faqs": [{"question": "不会写故事怎么办？", "answer": "可以直接告诉小绘孩子的年龄、爱好和想讲的事情，小绘会协助完成填表。"}, {"question": "照片有什么作用？", "answer": "照片用于帮助生成更贴近孩子形象的绘本角色；上传前请确认已获得监护人授权。"}]}},
    {"slug": "books", "title": "绘本馆", "summary": "阅读、听讲解、提问、下载和管理绘本公开状态。", "icon": "📚", "sort_order": 30, "content": {"intro": "绘本馆是亲子共读的书架，可查看可读绘本、过期绘本和待支付草稿，也可决定是否把完成的绘本公开到社区。", "steps": ["在“亲子共读”中点击绘本，选择陪读声音后进入阅读；也可跳过声音直接阅读。", "左右轻扫绘本，或点击左右箭头翻页。", "打开右上角“功能”菜单，可播放或暂停讲解、开启连播、更换音色或绘本伙伴。", "有语音权益时，轻点绘本小伙伴可暂停或继续讲解；按住小伙伴约 0.5 秒，听到提示后说话，松开即可发送问题。", "也可以在“功能”中使用文字提问、查看使用教程，或下载 PDF。", "在已完成绘本的卡片上点击“公开到社区”，阅读确认提示后即可让系统展示这本完整绘本；需要停止分享时，点击“取消公开”。"], "tips": ["公开后，绘本中的姓名、文字和图片都可能被其他用户看到；确认前请和孩子一起考虑。", "语音朗读、语音提问和部分音色需要相应会员权益，具体以页面提示为准。", "语音识别请在安静环境中使用，并允许浏览器访问麦克风。"], "faqs": [{"question": "怎样暂停朗读？", "answer": "有语音权益时，轻点绘本小伙伴即可暂停或继续，也可在“功能”菜单中操作。"}, {"question": "PDF 在哪里下载？", "answer": "打开绘本阅读页右上角的“功能”菜单，点击“下载 PDF”。"}, {"question": "公开后还能取消吗？", "answer": "可以。在绘本馆找到该已完成绘本，点击“取消公开”后，它会立即从社区下架。"}]}},
    {"slug": "community", "title": "绘本社区", "summary": "分享完整绘本、点赞送花，并用花朵兑换优惠。", "icon": "🌼", "sort_order": 35, "content": {"intro": "绘本社区是家庭之间分享故事的花园。只有创作者在绘本馆中主动确认公开的完整绘本，才会在这里展示。", "steps": ["进入“绘本馆”，找到已完成的绘本，点击“公开到社区”。", "仔细阅读提示：公开后，绘本中的姓名、文字和图片都可能被其他用户看到；确认后，系统会进行基础筛选并展示。", "在“社区”阅读其他家庭的绘本；喜欢某本作品时，可点赞或点击“送 1 朵花”。", "每天首次登录可领取 1 朵花；也可以在社区页面按提示购买花朵。", "在“花朵小铺”用花朵兑换运费抵扣券或优惠券；下次购买绘本时，在结算页选择可用的券即可。", "想停止分享自己的绘本时，回到“绘本馆”点击“取消公开”，绘本会立即从社区下架。"], "tips": ["社区目前仅支持“完整公开”或“不公开”两种状态，不提供匿名或部分公开。", "送出的花朵会从你的花朵余额扣除；花朵不可提现，也不能转回。", "请只为真正喜欢的作品送花，共同维护温暖友善的故事花园。"], "faqs": [{"question": "公开绘本会显示哪些内容？", "answer": "会展示绘本的完整内容，包括绘本中的姓名、文字和图片；公开前请认真确认。"}, {"question": "怎么领花？", "answer": "每天首次登录后，在社区页点击“领取今日 1 朵花”即可。"}, {"question": "花朵能换成现金吗？", "answer": "不能。花朵仅用于给绘本送花或兑换站内可用的运费抵扣券、优惠券。"}, {"question": "送花后可以提现吗？", "answer": "送出的花朵会计入作者的花朵余额，但花朵不能兑换现金。"}]}},
    {"slug": "orders", "title": "订单", "summary": "查看付款和电子绘本生成进度。", "icon": "📋", "sort_order": 40, "content": {"intro": "订单页汇总电子绘本订单，并展示生成进度。", "steps": ["进入“订单”查看订单编号、页数、金额和下单时间。", "待支付订单可继续支付；支付成功后，订单会进入排队或生成状态。", "正在生成的订单可查看当前处理进度；失败或需要人工处理时，按页面提示查看处理状态。", "完成后可在线共读或下载 PDF。"], "tips": ["绘本生成状态以订单页面显示为准。"], "faqs": [{"question": "绘本生成到哪里了？", "answer": "进入“订单”，找到对应订单即可查看排队、生成或完成状态。"}]}},
    {"slug": "profile", "title": "我的", "summary": "管理账号、会员、声音和账号安全。", "icon": "👤", "sort_order": 50, "content": {"intro": "“我的”集中管理账号资料、会员权益、声音复刻和账号安全。", "steps": ["点击头像可上传或更换头像；可查看账号和已绑定手机号。", "在“会员中心”购买服务、查看权益和当前语音额度。", "在“声音设置”中，符合条件并购买声音复刻后，可按提示录制约 10 至 20 秒音频、试听并启用专属声音。", "在“我的绘本”进入绘本馆，在“订单”查看电子绘本生成进度。", "绑定手机号后可用于找回密码。", "注销账号需要输入当前密码和“注销账号”确认，操作不可撤销。"], "tips": ["声音复刻仅可上传已获得授权的录音。", "账号注销后，可删除的账号和儿童资料会按规则处理；已完成订单及依法需保留的记录会按合规要求保留。"], "faqs": [{"question": "怎么找回密码？", "answer": "在登录页点击“忘记密码”，使用已绑定手机号接收验证码后重设密码。"}, {"question": "声音复刻怎么使用？", "answer": "先在会员中心购买符合条件的声音复刻服务，再到“声音设置”录音、试听并确认启用。"}]}},
]


class TutorialModule(Base):
    __tablename__ = "tutorial_modules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(80), default="")
    summary: Mapped[str] = mapped_column(String(300), default="")
    icon: Mapped[str] = mapped_column(String(16), default="📖")
    content_json: Mapped[str] = mapped_column(Text, default="{}")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, index=True)
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class AppDatabase:
    def __init__(self, database_url: Optional[str] = None):
        self.database_url = database_url or DATABASE_URL
        is_sqlite = self.database_url.startswith("sqlite")
        connect_args = {"check_same_thread": False, "timeout": 30} if is_sqlite else {}
        self.engine = create_engine(self.database_url, pool_pre_ping=True, connect_args=connect_args)
        if is_sqlite:
            # 并发写场景（生成线程高频更新 + Web 请求）下开启 WAL 并设置忙等超时，
            # 避免默认 rollback journal 频繁报 "database is locked"。
            @event.listens_for(self.engine, "connect")
            def _set_sqlite_pragma(dbapi_connection, connection_record):
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA busy_timeout=30000")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                finally:
                    cursor.close()
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

    def init_db(self) -> None:
        self._prepare_legacy_sqlite_schema()
        Base.metadata.create_all(self.engine)
        self._ensure_user_profile_column()
        self._ensure_order_columns()
        self._ensure_book_task_columns()
        self._ensure_print_shop_columns()
        self._clear_unready_print_shop_assignments()
        self._migrate_legacy_account_identities()
        self.seed_default_tutorial_modules()

    def _migrate_legacy_account_identities(self) -> None:
        """将历史网页/小程序账号收敛为统一 account 身份。

        若同名账号曾异常归属到不同用户，保留旧记录而不自动猜测归属；
        登录仍可通过旧兼容逻辑访问，避免迁移时丢失账号。
        """
        with self.session_scope() as session:
            legacy_rows = list(session.scalars(
                select(UserIdentity)
                .where(UserIdentity.source.in_(LEGACY_ACCOUNT_IDENTITY_SOURCES))
                .order_by(UserIdentity.external_id.asc(), UserIdentity.id.asc())
            ))
            groups: Dict[str, List[UserIdentity]] = {}
            for row in legacy_rows:
                groups.setdefault(row.external_id, []).append(row)
            for account, rows in groups.items():
                existing = session.scalar(
                    select(UserIdentity).where(
                        UserIdentity.source == ACCOUNT_IDENTITY_SOURCE,
                        UserIdentity.external_id == account,
                    )
                )
                user_ids = {row.user_id for row in rows}
                if existing:
                    user_ids.add(existing.user_id)
                if len(user_ids) != 1:
                    continue
                canonical = existing or rows[0]
                for row in rows:
                    if row.id != canonical.id:
                        session.delete(row)
                canonical.source = ACCOUNT_IDENTITY_SOURCE

    def _ensure_print_shop_columns(self) -> None:
        inspector = inspect(self.engine)
        if "print_shops" not in set(inspector.get_table_names()):
            return
        columns = {item["name"] for item in inspector.get_columns("print_shops")}
        additions = {
            "username": "VARCHAR(64) DEFAULT ''",
            "password_hash": "VARCHAR(255) DEFAULT ''",
            "same_city_shipping_cents": "INTEGER DEFAULT 1200",
            "same_province_shipping_cents": "INTEGER DEFAULT 1500",
            "cross_province_shipping_cents": "INTEGER DEFAULT 2000",
            "remote_surcharge_cents": "INTEGER DEFAULT 0",
        }
        with self.engine.begin() as connection:
            for name, definition in additions.items():
                if name not in columns:
                    connection.execute(text(f"ALTER TABLE print_shops ADD COLUMN {name} {definition}"))

    @staticmethod
    def _print_shop_id_from_metadata(metadata: Any) -> Optional[int]:
        shipping_quote = metadata.get("shipping_quote") if isinstance(metadata, dict) else {}
        selected_shop = shipping_quote.get("print_shop") if isinstance(shipping_quote, dict) else {}
        if not isinstance(selected_shop, dict):
            return None
        try:
            return int(selected_shop.get("id")) if selected_shop.get("id") is not None else None
        except (TypeError, ValueError):
            return None

    def _clear_unready_print_shop_assignments(self) -> None:
        """清理历史上在印厂 PDF 就绪前就被分配的实物订单。"""
        unready_statuses = {
            "draft", "pending_payment", "paid", "submitted", "generating",
            "needs_manual_review", "pending_refund", "refunded", "cancelled",
        }
        with self.session_scope() as session:
            rows = session.scalars(
                select(Order).where(
                    Order.edition == "physical",
                    Order.print_shop_id.is_not(None),
                    Order.status.in_(unready_statuses),
                )
            ).all()
            for row in rows:
                row.print_shop_id = None

    def assign_print_shop_after_print_pdf_ready(self, order_id: int) -> Optional[int]:
        """在实物订单的印厂 PDF 已生成并落盘后，正式分配给报价选定的打印店。"""
        with self.session_scope() as session:
            order = session.get(Order, int(order_id))
            if not order or order.edition != "physical":
                return None
            if order.status in {"cancelled", "pending_refund", "refunded"}:
                return None
            task = session.scalar(select(BookTask).where(BookTask.order_id == order.id))
            if (
                not task
                or task.status != "done"
                or not task.print_pdf_path
                or not os.path.isfile(task.print_pdf_path)
            ):
                return None
            if order.print_shop_id is not None:
                return int(order.print_shop_id)
            shop_id = self._print_shop_id_from_metadata(_json_load(order.metadata_json))
            if shop_id is not None:
                order.print_shop_id = shop_id
            return shop_id

    def _ensure_user_profile_column(self) -> None:
        """历史库补 users.profile_json 列（create_all 不会给已存在的表加列）"""
        inspector = inspect(self.engine)
        if "users" not in set(inspector.get_table_names()):
            return
        columns = {item["name"] for item in inspector.get_columns("users")}
        if "profile_json" in columns:
            return
        with self.engine.begin() as connection:
            connection.execute(text("ALTER TABLE users ADD COLUMN profile_json TEXT DEFAULT '{}'"))

    def _ensure_order_columns(self) -> None:
        """为历史 orders 表补齐履约与实收金额字段。"""
        inspector = inspect(self.engine)
        if "orders" not in set(inspector.get_table_names()):
            return
        columns = {item["name"] for item in inspector.get_columns("orders")}
        datetime_type = "DATETIME" if self.database_url.startswith("sqlite") else "TIMESTAMP"
        additions = []
        if "edition" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN edition VARCHAR(16) DEFAULT 'electronic'")
        if "tracking_company" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN tracking_company VARCHAR(64) DEFAULT ''")
        if "tracking_number" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN tracking_number VARCHAR(128) DEFAULT ''")
        if "print_shop_id" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN print_shop_id INTEGER")
        if "factory_status" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN factory_status VARCHAR(32) DEFAULT 'pending'")
        if "factory_note" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN factory_note TEXT DEFAULT ''")
        if "factory_updated_at" not in columns:
            additions.append(f"ALTER TABLE orders ADD COLUMN factory_updated_at {datetime_type}")
        if "charged_amount_cents" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN charged_amount_cents INTEGER")
        if "currency" not in columns:
            additions.append("ALTER TABLE orders ADD COLUMN currency VARCHAR(8) DEFAULT 'USD'")
        if additions:
            with self.engine.begin() as connection:
                for stmt in additions:
                    connection.execute(text(stmt))

    def _ensure_book_task_columns(self) -> None:
        """Keep existing deployments compatible with print-production files."""
        inspector = inspect(self.engine)
        if "book_tasks" not in set(inspector.get_table_names()):
            return
        columns = {item["name"] for item in inspector.get_columns("book_tasks")}
        if "print_pdf_path" in columns:
            return
        with self.engine.begin() as connection:
            connection.execute(text("ALTER TABLE book_tasks ADD COLUMN print_pdf_path TEXT DEFAULT ''"))

    def get_print_config(self) -> dict:
        """获取当前印刷配置"""
        config = dict(DEFAULT_PRINT_CONFIG)
        with self.session_scope() as session:
            rows = session.scalars(select(PrintConfig)).all()
            for row in rows:
                config[row.config_key] = row.config_value
        return config

    def update_print_config(self, config_updates: dict) -> None:
        """更新印刷配置"""
        with self.session_scope() as session:
            for key, value in config_updates.items():
                row = session.scalar(select(PrintConfig).where(PrintConfig.config_key == key))
                if row:
                    row.config_value = str(value)
                else:
                    session.add(PrintConfig(config_key=key, config_value=str(value)))

    def list_print_shops(self, active_only: bool = False) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            statement = select(PrintShop)
            if active_only:
                statement = statement.where(PrintShop.status == "active")
            rows = session.scalars(statement.order_by(PrintShop.id.asc())).all()
            return [self._safe_print_shop_dict(row) for row in rows]

    def get_print_shop(self, shop_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.get(PrintShop, int(shop_id))
            return self._safe_print_shop_dict(row) if row else None

    @staticmethod
    def _safe_print_shop_dict(row: Optional[PrintShop]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        result = AppDatabase._as_dict(row)
        result.pop("password_hash", None)
        return result

    def get_print_shop_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        """仅供印厂认证读取账号哈希；普通打印店接口不返回密码哈希。"""
        normalized = str(username or "").strip()
        if not normalized:
            return None
        with self.session_scope() as session:
            row = session.scalar(select(PrintShop).where(PrintShop.username == normalized))
            return self._as_dict(row) if row else None

    def print_shop_username_exists(self, username: str, exclude_shop_id: Optional[int] = None) -> bool:
        normalized = str(username or "").strip()
        if not normalized:
            return False
        with self.session_scope() as session:
            statement = select(PrintShop.id).where(PrintShop.username == normalized)
            if exclude_shop_id is not None:
                statement = statement.where(PrintShop.id != int(exclude_shop_id))
            return session.scalar(statement) is not None

    def create_print_shop(self, **fields: Any) -> int:
        allowed = {
            "name", "province", "city", "district", "address", "latitude", "longitude",
            "username", "password_hash",
            "base_shipping_cents", "included_distance_km", "distance_step_km",
            "extra_per_step_cents", "max_distance_km", "status",
            "same_city_shipping_cents", "same_province_shipping_cents",
            "cross_province_shipping_cents", "remote_surcharge_cents",
        }
        values = {key: value for key, value in fields.items() if key in allowed}
        with self.session_scope() as session:
            row = PrintShop(**values)
            session.add(row)
            session.flush()
            return row.id

    def update_print_shop(self, shop_id: int, **fields: Any) -> None:
        allowed = {
            "name", "province", "city", "district", "address", "latitude", "longitude",
            "username", "password_hash",
            "base_shipping_cents", "included_distance_km", "distance_step_km",
            "extra_per_step_cents", "max_distance_km", "status",
            "same_city_shipping_cents", "same_province_shipping_cents",
            "cross_province_shipping_cents", "remote_surcharge_cents",
        }
        with self.session_scope() as session:
            row = session.get(PrintShop, int(shop_id))
            if not row:
                raise KeyError("print shop not found")
            for key, value in fields.items():
                if key in allowed:
                    setattr(row, key, value)

    def _prepare_legacy_sqlite_schema(self) -> None:
        if not self.database_url.startswith("sqlite"):
            return
        inspector = inspect(self.engine)
        tables = set(inspector.get_table_names())
        if "users" not in tables:
            return
        user_columns = {item["name"] for item in inspector.get_columns("users")}
        if "public_id" in user_columns:
            return

        conflicting = ["users", "children", "memberships", "orders", "chat_messages", "book_tasks"]
        with self.engine.begin() as connection:
            non_empty = []
            for table_name in conflicting:
                if table_name not in tables:
                    continue
                count = connection.execute(text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one()
                if count:
                    non_empty.append(f"{table_name}({count})")
            if non_empty:
                raise RuntimeError(
                    "检测到旧版SQLite表中存在数据，已停止自动迁移以保护数据："
                    + "、".join(non_empty)
                    + "。请先执行专用数据迁移。"
                )
            for table_name in conflicting:
                if table_name not in tables:
                    continue
                legacy_name = f"legacy_v1_{table_name}"
                if legacy_name in tables:
                    connection.execute(text(f'DROP TABLE "{table_name}"'))
                else:
                    connection.execute(text(f'ALTER TABLE "{table_name}" RENAME TO "{legacy_name}"'))

    @contextmanager
    def session_scope(self):
        session = self.Session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    @staticmethod
    def _as_dict(row: Any) -> Dict[str, Any]:
        result = {column.name: getattr(row, column.name) for column in row.__table__.columns}
        for key in list(result):
            if key.endswith("_json"):
                result[key[:-5]] = _json_load(result.pop(key))
        return result

    def ensure_user(self, source: str, external_id: str, display_name: str = "") -> int:
        if not source or not external_id:
            raise ValueError("source and external_id are required")

        def _lookup(session):
            return session.scalar(
                select(UserIdentity).where(
                    UserIdentity.source == source,
                    UserIdentity.external_id == external_id,
                )
            )

        try:
            with self.session_scope() as session:
                identity = _lookup(session)
                if identity:
                    user = session.get(User, identity.user_id)
                    if user and display_name and not user.display_name:
                        user.display_name = display_name
                    return identity.user_id

                import uuid

                user = User(public_id=str(uuid.uuid4()), display_name=display_name)
                session.add(user)
                session.flush()
                session.add(UserIdentity(user_id=user.id, source=source, external_id=external_id))
                session.add(Membership(user_id=user.id, level="normal", entitlements_json="{}"))
                session.flush()
                return user.id
        except IntegrityError:
            # 并发首次消息可能同时创建同一身份，唯一约束触发后重查已存在的记录。
            with self.session_scope() as session:
                identity = _lookup(session)
                if identity:
                    return identity.user_id
                raise

    def attach_identity(self, user_id: int, source: str, external_id: str) -> bool:
        """把 (source, external_id) 身份挂到已有用户上。

        返回 True 表示已绑定到该用户；若该身份已被其他用户占用则返回 False。
        """
        if not source or not external_id:
            raise ValueError("source and external_id are required")
        try:
            with self.session_scope() as session:
                identity = session.scalar(
                    select(UserIdentity).where(
                        UserIdentity.source == source,
                        UserIdentity.external_id == external_id,
                    )
                )
                if identity:
                    return int(identity.user_id) == int(user_id)
                session.add(UserIdentity(user_id=int(user_id), source=source, external_id=external_id))
                session.flush()
                return True
        except IntegrityError:
            with self.session_scope() as session:
                identity = session.scalar(
                    select(UserIdentity).where(
                        UserIdentity.source == source,
                        UserIdentity.external_id == external_id,
                    )
                )
                return bool(identity and int(identity.user_id) == int(user_id))

    def transfer_identity(self, new_user_id: int, source: str, external_id: str) -> bool:
        """将已存在的身份原子转移给新用户，返回 False 表示身份不存在。"""
        if not source or not external_id:
            raise ValueError("source and external_id are required")
        with self.session_scope() as session:
            identity = session.scalar(
                select(UserIdentity).where(
                    UserIdentity.source == source,
                    UserIdentity.external_id == external_id,
                )
            )
            if not identity:
                return False
            previous_user_id = int(identity.user_id)
            target_user = session.get(User, int(new_user_id))
            if not target_user:
                raise ValueError("target user does not exist")
            if previous_user_id != int(new_user_id):
                previous_user = session.get(User, previous_user_id)
                if previous_user and previous_user.phone == external_id:
                    previous_user.phone = ""
                identity.user_id = int(new_user_id)
            target_user.phone = external_id
            session.flush()
            return True

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.get(User, user_id)
            return self._as_dict(row) if row else None

    @staticmethod
    def _supplement_community_tutorial(existing: TutorialModule) -> None:
        """补充社区说明，不覆盖已由运营维护的其他教程内容。"""
        content = _json_load(existing.content_json)
        if not isinstance(content, dict):
            return
        changed = False
        if existing.slug == "home":
            steps = content.get("steps")
            if isinstance(steps, list):
                for index, step in enumerate(steps):
                    if "最近绘本" in str(step):
                        steps[index] = "首页下方的“绘本社区”会展示其他家庭主动公开的完整绘本，点击即可阅读。"
                        changed = True
            faqs = content.get("faqs")
            if isinstance(faqs, list):
                for faq in faqs:
                    if isinstance(faq, dict) and "最近绘本" in str(faq.get("question") or ""):
                        faq["question"] = "首页的绘本社区显示什么？"
                        faq["answer"] = "显示由创作者主动选择完整公开的绘本，首页最多展示三本。"
                        changed = True
            if existing.summary == "从这里开始创作，也能快速回到最近完成的绘本。":
                existing.summary = "从这里开始创作，也能发现社区里温暖的亲子故事。"
        elif existing.slug == "books":
            steps = content.setdefault("steps", [])
            if isinstance(steps, list) and not any("公开到社区" in str(step) for step in steps):
                steps.append("在已完成绘本的卡片上点击“公开到社区”，阅读确认提示后即可让系统展示这本完整绘本；需要停止分享时，点击“取消公开”。")
                changed = True
            tips = content.setdefault("tips", [])
            if isinstance(tips, list) and not any("姓名、文字和图片" in str(tip) for tip in tips):
                tips.insert(0, "公开后，绘本中的姓名、文字和图片都可能被其他用户看到；确认前请和孩子一起考虑。")
                changed = True
            faqs = content.setdefault("faqs", [])
            if isinstance(faqs, list) and not any("公开后还能取消" in str(faq.get("question") or "") for faq in faqs if isinstance(faq, dict)):
                faqs.append({"question": "公开后还能取消吗？", "answer": "可以。在绘本馆找到该已完成绘本，点击“取消公开”后，它会立即从社区下架。"})
                changed = True
            if existing.summary == "阅读、听讲解、提问和下载专属绘本。":
                existing.summary = "阅读、听讲解、提问、下载和管理绘本公开状态。"
        if changed:
            existing.content_json = _json_dump(content)

    def seed_default_tutorial_modules(self) -> None:
        """Create missing tutorial modules and safely supplement community guidance."""
        with self.session_scope() as session:
            for item in DEFAULT_TUTORIAL_MODULES:
                existing = session.scalar(
                    select(TutorialModule).where(TutorialModule.slug == item["slug"])
                )
                if existing:
                    if item["slug"] in {"create", "orders", "profile"}:
                        existing.title = item["title"]
                        existing.summary = item["summary"]
                        existing.icon = item["icon"]
                        existing.content_json = _json_dump(item["content"])
                        existing.sort_order = item["sort_order"]
                    else:
                        self._supplement_community_tutorial(existing)
                    continue
                session.add(TutorialModule(
                    slug=item["slug"],
                    title=item["title"],
                    summary=item["summary"],
                    icon=item["icon"],
                    content_json=_json_dump(item["content"]),
                    sort_order=item["sort_order"],
                    is_published=True,
                ))

    def list_tutorial_modules(self, published_only: bool = False) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            statement = select(TutorialModule).order_by(TutorialModule.sort_order.asc(), TutorialModule.id.asc())
            if published_only:
                statement = statement.where(TutorialModule.is_published.is_(True))
            return [self._as_dict(row) for row in session.scalars(statement).all()]

    def update_tutorial_module(self, slug: str, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {"title", "summary", "icon", "content", "sort_order", "is_published"}
        with self.session_scope() as session:
            row = session.scalar(select(TutorialModule).where(TutorialModule.slug == slug))
            if not row:
                return None
            for key, value in fields.items():
                if key not in allowed:
                    continue
                if key == "content":
                    row.content_json = _json_dump(value)
                else:
                    setattr(row, key, value)
            row.updated_at = utc_now()
            session.flush()
            return self._as_dict(row)

    def get_identity_user(self, source: str, external_id: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            identity = session.scalar(
                select(UserIdentity).where(
                    UserIdentity.source == source,
                    UserIdentity.external_id == external_id,
                )
            )
            if not identity:
                return None
            row = session.get(User, identity.user_id)
            return self._as_dict(row) if row else None

    def get_user_identity_value(self, user_id: int, source: str) -> str:
        """Return one identity value without exposing unrelated identities."""
        with self.session_scope() as session:
            identity = session.scalar(
                select(UserIdentity)
                .where(UserIdentity.user_id == int(user_id), UserIdentity.source == source)
                .order_by(UserIdentity.id.asc())
            )
            return str(identity.external_id) if identity else ""

    def account_identity_exists(self, account: str) -> bool:
        """判断统一账号或兼容中的历史账号是否已存在。"""
        value = str(account or "").strip()
        if not value:
            return False
        with self.session_scope() as session:
            return session.scalar(
                select(UserIdentity.id).where(
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                    UserIdentity.external_id == value,
                ).limit(1)
            ) is not None

    def get_account_user(self, account: str) -> Optional[Dict[str, Any]]:
        """读取统一账号；迁移未完成的历史身份仍可兼容登录。"""
        value = str(account or "").strip()
        if not value:
            return None
        with self.session_scope() as session:
            rows = list(session.scalars(
                select(UserIdentity)
                .where(
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                    UserIdentity.external_id == value,
                )
                .order_by(UserIdentity.id.asc())
            ))
            if len({row.user_id for row in rows}) != 1:
                return None
            row = session.get(User, rows[0].user_id) if rows else None
            return self._as_dict(row) if row else None

    def get_user_account_id(self, user_id: int) -> str:
        """Return the canonical account ID without relying on display_name."""
        with self.session_scope() as session:
            identity = session.scalar(
                select(UserIdentity)
                .where(
                    UserIdentity.user_id == int(user_id),
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                )
                .order_by(
                    case((UserIdentity.source == ACCOUNT_IDENTITY_SOURCE, 0), else_=1),
                    UserIdentity.id.asc(),
                )
            )
            return str(identity.external_id) if identity else ""

    def create_phone_registered_user(
        self, account_id: str, phone: str, profile: Optional[Dict[str, Any]] = None
    ) -> int:
        """Create a web account whose phone and numeric account ID are both unique."""
        with self.session_scope() as session:
            existing_phone = session.scalar(
                select(UserIdentity.id).where(
                    UserIdentity.source == "phone",
                    UserIdentity.external_id == phone,
                ).limit(1)
            )
            if existing_phone:
                raise ValueError("该手机号已注册，请直接登录或找回密码")
            existing_account = session.scalar(
                select(UserIdentity.id).where(
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                    UserIdentity.external_id == account_id,
                ).limit(1)
            )
            if existing_account:
                raise ValueError("账号 ID 已被占用")

            import uuid

            user = User(
                public_id=str(uuid.uuid4()),
                display_name=account_id,
                phone=phone,
                profile_json=_json_dump(profile),
            )
            session.add(user)
            session.flush()
            session.add_all((
                UserIdentity(user_id=user.id, source=ACCOUNT_IDENTITY_SOURCE, external_id=account_id),
                UserIdentity(user_id=user.id, source="phone", external_id=phone),
                Membership(user_id=user.id, level="normal", entitlements_json="{}"),
            ))
            session.flush()
            return int(user.id)

    def create_account_user(self, account_id: str, profile: Optional[Dict[str, Any]] = None) -> int:
        """创建仅使用账号和密码登录的用户，不绑定手机号。"""
        with self.session_scope() as session:
            existing_account = session.scalar(
                select(UserIdentity.id).where(
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                    UserIdentity.external_id == account_id,
                ).limit(1)
            )
            if existing_account:
                raise ValueError("账号已被占用")

            user = User(
                public_id=str(uuid.uuid4()),
                display_name=account_id,
                profile_json=_json_dump(profile),
            )
            session.add(user)
            session.flush()
            session.add_all((
                UserIdentity(user_id=user.id, source=ACCOUNT_IDENTITY_SOURCE, external_id=account_id),
                Membership(user_id=user.id, level="normal", entitlements_json="{}"),
            ))
            session.flush()
            return int(user.id)

    def update_user_account_id(self, user_id: int, account_id: str) -> bool:
        """Replace a user's account ID while preserving non-account identities."""
        with self.session_scope() as session:
            user = session.get(User, int(user_id))
            if not user:
                raise KeyError("用户不存在")
            conflicting_identity = session.scalar(
                select(UserIdentity).where(
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                    UserIdentity.external_id == account_id,
                ).limit(1)
            )
            if conflicting_identity and int(conflicting_identity.user_id) != int(user_id):
                return False

            identities = list(session.scalars(
                select(UserIdentity)
                .where(
                    UserIdentity.user_id == int(user_id),
                    UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                )
                .order_by(
                    case((UserIdentity.source == ACCOUNT_IDENTITY_SOURCE, 0), else_=1),
                    UserIdentity.id.asc(),
                )
            ))
            primary = identities[0] if identities else None
            if primary:
                primary.source = ACCOUNT_IDENTITY_SOURCE
                primary.external_id = account_id
                for identity in identities[1:]:
                    session.delete(identity)
            else:
                session.add(UserIdentity(
                    user_id=int(user_id), source=ACCOUNT_IDENTITY_SOURCE, external_id=account_id
                ))
            user.display_name = account_id
            session.flush()
            return True

    def create_child(
        self,
        user_id: int,
        name: str = "",
        age: str = "",
        gender: str = "",
        profile: Optional[Dict[str, Any]] = None,
    ) -> int:
        with self.session_scope() as session:
            row = Child(
                user_id=user_id,
                name=name,
                age=age,
                gender=gender,
                profile_json=_json_dump(profile),
            )
            session.add(row)
            session.flush()
            return row.id

    def update_child(self, child_id: int, **fields: Any) -> None:
        allowed = {"name", "age", "gender", "profile_json", "status"}
        with self.session_scope() as session:
            row = session.get(Child, child_id)
            if not row:
                raise KeyError("child not found")
            for key, value in fields.items():
                if key == "profile":
                    row.profile_json = _json_dump(value)
                elif key in allowed:
                    setattr(row, key, value)

    def get_child(self, child_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.get(Child, child_id)
            return self._as_dict(row) if row else None

    def get_child_for_user(self, child_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(
                select(Child).where(
                    Child.id == int(child_id), Child.user_id == int(user_id), Child.status == "active"
                )
            )
            return self._as_dict(row) if row else None

    def create_order(
        self,
        user_id: int,
        status: str = "draft",
        amount_cents: int = 0,
        charged_amount_cents: Optional[int] = None,
        currency: str = "USD",
        provider: str = "wechat_pay",
        product_code: str = "book_generation",
        page_count: int = 12,
        edition: str = "electronic",
        print_shop_id: Optional[int] = None,
        tracking_company: str = "",
        tracking_number: str = "",
        draft: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> int:
        import secrets

        order_no = utc_now().strftime("%Y%m%d%H%M%S") + secrets.token_hex(5).upper()
        with self.session_scope() as session:
            row = Order(
                order_no=order_no,
                user_id=user_id,
                status=status,
                amount_cents=amount_cents,
                charged_amount_cents=(amount_cents if charged_amount_cents is None else charged_amount_cents),
                currency=str(currency or "USD").upper(),
                provider=provider,
                product_code=product_code,
                page_count=page_count,
                edition=edition,
                print_shop_id=print_shop_id,
                tracking_company=tracking_company,
                tracking_number=tracking_number,
                draft_json=_json_dump(draft),
                metadata_json=_json_dump(metadata),
            )
            session.add(row)
            session.flush()
            return row.id

    def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.get(Order, order_id)
            return self._as_dict(row) if row else None

    def find_user_by_account_id(
        self, account_id: str, lookup_type: str = "internal_id"
    ) -> Optional[Dict[str, Any]]:
        """按后台指定的标识类型精确查找账号，避免猜测数字输入的含义。"""
        value = str(account_id or "").strip()
        if not value:
            return None
        with self.session_scope() as session:
            if lookup_type == "internal_id":
                row = session.get(User, int(value)) if value.isdigit() else None
            elif lookup_type == "public_id":
                row = session.scalar(select(User).where(User.public_id == value))
            elif lookup_type == "account":
                identities = list(session.scalars(
                    select(UserIdentity).where(
                        UserIdentity.source.in_((ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)),
                        UserIdentity.external_id == value,
                    )
                ))
                row = (
                    session.get(User, identities[0].user_id)
                    if len({item.user_id for item in identities}) == 1 and identities
                    else None
                )
            elif lookup_type == "phone":
                row = session.scalar(select(User).where(User.phone == value))
                if not row:
                    identity = session.scalar(
                        select(UserIdentity).where(
                            UserIdentity.source == "phone",
                            UserIdentity.external_id == value,
                        )
                    )
                    row = session.get(User, identity.user_id) if identity else None
            else:
                raise ValueError("unsupported lookup type")
            return self._as_dict(row) if row else None

    def get_order_by_no(self, order_no: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(select(Order).where(Order.order_no == order_no))
            return self._as_dict(row) if row else None

    def has_paid_product(self, user_id: int, product_code: str) -> bool:
        """支付成功的加购产品视为永久已购；会员有效性由权益层另行判断。"""
        paid_statuses = {"paid", "submitted", "generating", "completed", "shipped"}
        with self.session_scope() as session:
            row = session.scalar(
                select(Order.id)
                .where(
                    Order.user_id == int(user_id),
                    Order.product_code == str(product_code),
                    (Order.paid_at.is_not(None)) | Order.status.in_(paid_statuses),
                )
                .limit(1)
            )
            return row is not None

    def get_pending_product_order(self, user_id: int, product_code: str) -> Optional[Dict[str, Any]]:
        """返回同一加购商品最近的一笔待支付订单，避免重复创建扣款入口。"""
        with self.session_scope() as session:
            row = session.scalar(
                select(Order)
                .where(
                    Order.user_id == int(user_id),
                    Order.product_code == str(product_code),
                    Order.status == "pending_payment",
                )
                .order_by(Order.id.desc())
            )
            return self._as_dict(row) if row else None

    def grant_free_purchases(self, user_id: int, quantity: int) -> List[Dict[str, Any]]:
        """批量发放免单资格；每条记录只可被一笔订单原子核销一次。"""
        quantity = int(quantity)
        if not 1 <= quantity <= 100:
            raise ValueError("免费次数必须在 1 到 100 之间")
        with self.session_scope() as session:
            if not session.get(User, int(user_id)):
                raise KeyError("user not found")
            rows = [FreePurchaseGrant(user_id=int(user_id), status="active") for _ in range(quantity)]
            session.add_all(rows)
            session.flush()
            return [self._as_dict(row) for row in rows]

    def grant_free_purchase(self, user_id: int) -> tuple[Dict[str, Any], bool]:
        """兼容旧调用：一次发放一条免单资格。"""
        return self.grant_free_purchases(user_id, 1)[0], True

    def get_latest_free_purchase_grant(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(
                select(FreePurchaseGrant)
                .where(FreePurchaseGrant.user_id == int(user_id))
                .order_by(FreePurchaseGrant.id.desc())
            )
            return self._as_dict(row) if row else None

    def get_free_purchase_summary(self, user_id: int) -> Dict[str, Any]:
        """返回后台所需的剩余、已核销次数与最近发放时间。"""
        with self.session_scope() as session:
            active_uses = int(session.scalar(
                select(func.count()).select_from(FreePurchaseGrant).where(
                    FreePurchaseGrant.user_id == int(user_id),
                    FreePurchaseGrant.status == "active",
                )
            ) or 0)
            consumed_uses = int(session.scalar(
                select(func.count()).select_from(FreePurchaseGrant).where(
                    FreePurchaseGrant.user_id == int(user_id),
                    FreePurchaseGrant.status == "consumed",
                )
            ) or 0)
            latest = session.scalar(
                select(FreePurchaseGrant)
                .where(FreePurchaseGrant.user_id == int(user_id))
                .order_by(FreePurchaseGrant.id.desc())
            )
            return {
                "remaining_uses": active_uses,
                "consumed_uses": consumed_uses,
                "latest_granted_at": latest.granted_at if latest else None,
            }

    def redeem_free_purchase(self, user_id: int, order_id: int) -> Optional[Dict[str, Any]]:
        """原子核销当前账号的一次免单资格，并将订单直接标记为已付。"""
        with self.session_scope() as session:
            order = session.get(Order, int(order_id))
            if not order or order.user_id != int(user_id):
                raise KeyError("order not found")
            if order.status not in {"draft", "pending_payment"}:
                return None
            # PostgreSQL 下锁定资格行；SQLite 写事务也会串行化该状态变更。
            grant = session.scalar(
                select(FreePurchaseGrant)
                .where(
                    FreePurchaseGrant.user_id == int(user_id),
                    FreePurchaseGrant.status == "active",
                )
                .order_by(FreePurchaseGrant.id.asc())
                .with_for_update()
            )
            if not grant:
                return None
            metadata = _json_load(order.metadata_json)
            metadata.update({
                "free_purchase_grant_id": grant.id,
                "original_amount_cents": order.amount_cents,
            })
            now = utc_now()
            grant.status = "consumed"
            grant.consumed_order_id = order.id
            grant.consumed_at = now
            # 不改写锁定总价，否则后续会把 0 元实收误判为页数/运费篡改。
            order.charged_amount_cents = 0
            order.provider = "free_grant"
            order.provider_trade_no = f"free_grant_{grant.id}"
            order.status = "paid"
            order.paid_at = now
            order.metadata_json = _json_dump(metadata)
            session.flush()
            return {"grant": self._as_dict(grant), "order": self._as_dict(order)}

    def get_voice_clone_discount_draw(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(
                select(VoiceCloneDiscountDraw)
                .where(VoiceCloneDiscountDraw.user_id == int(user_id))
            )
            return self._as_dict(row) if row else None

    def get_or_create_voice_clone_discount_draw(
        self, user_id: int, discount_bps: int
    ) -> tuple[Dict[str, Any], bool]:
        """原子保存首次抽签结果；并发重复请求也只能得到同一结果。"""
        try:
            with self.session_scope() as session:
                existing = session.scalar(
                    select(VoiceCloneDiscountDraw)
                    .where(VoiceCloneDiscountDraw.user_id == int(user_id))
                )
                if existing:
                    return self._as_dict(existing), False
                row = VoiceCloneDiscountDraw(
                    user_id=int(user_id), discount_bps=int(discount_bps)
                )
                session.add(row)
                session.flush()
                return self._as_dict(row), True
        except IntegrityError:
            # 唯一索引处理并发首抽；失败的请求读取赢家的既有结果。
            existing = self.get_voice_clone_discount_draw(user_id)
            if existing:
                return existing, False
            raise

    def update_order(self, order_id: int, **fields: Any) -> None:
        allowed = {
            "status",
            "amount_cents",
            "charged_amount_cents",
            "provider_trade_no",
            "page_count",
            "edition",
            "print_shop_id",
            "tracking_company",
            "tracking_number",
            "factory_status",
            "factory_note",
            "factory_updated_at",
            "paid_at",
            "submitted_at",
        }
        with self.session_scope() as session:
            row = session.get(Order, order_id)
            if not row:
                raise KeyError("order not found")
            for key, value in fields.items():
                if key == "draft":
                    row.draft_json = _json_dump(value)
                elif key == "metadata":
                    row.metadata_json = _json_dump(value)
                elif key in allowed:
                    setattr(row, key, value)

    def mark_order_paid(self, order_id: int, provider_trade_no: str = "") -> None:
        with self.session_scope() as session:
            row = session.get(Order, order_id)
            if not row:
                raise KeyError("order not found")
            if row.status in {"paid", "submitted", "generating", "completed", "shipped"}:
                return
            if row.status not in {"draft", "pending_payment"}:
                raise ValueError(f"order cannot be paid from status {row.status}")
            row.status = "paid"
            row.provider_trade_no = provider_trade_no or row.provider_trade_no
            row.paid_at = utc_now()

    def record_payment_event(
        self,
        provider: str,
        event_id: str,
        event_type: str,
        payload: Dict[str, Any],
        order_id: Optional[int] = None,
        processed: bool = False,
    ) -> bool:
        with self.session_scope() as session:
            existing = session.scalar(
                select(PaymentEvent).where(
                    PaymentEvent.provider == provider,
                    PaymentEvent.event_id == event_id,
                )
            )
            if existing:
                return False
            session.add(
                PaymentEvent(
                    provider=provider,
                    event_id=event_id,
                    order_id=order_id,
                    event_type=event_type,
                    payload_json=_json_dump(_payment_event_summary(payload)),
                    processed=processed,
                )
            )
            return True

    def create_book_task(
        self,
        task_id: str,
        user_id: int,
        child_id: Optional[int],
        order_id: Optional[int],
        source: str,
        page_count: int,
        api_choice: str,
        input_data: Dict[str, Any],
        status: str = "queued",
    ) -> str:
        """幂等创建生成任务；返回实际持久化的 task_id。

        订单已有任务（或并发插入撞 order_id 唯一约束）时，返回已存在任务的 task_id，
        调用方据此复用，避免出现未入库的“幽灵 task_id”。
        """
        def _existing_task_id(session):
            if order_id:
                existing = session.scalar(select(BookTask).where(BookTask.order_id == order_id))
                if existing:
                    return existing.task_id
            return None

        try:
            with self.session_scope() as session:
                existing_tid = _existing_task_id(session)
                if existing_tid:
                    return existing_tid
                row = BookTask(
                    task_id=task_id,
                    user_id=user_id,
                    child_id=child_id,
                    order_id=order_id,
                    source=source,
                    page_count=page_count,
                    api_choice=api_choice,
                    input_json=_json_dump(input_data),
                    status=status,
                )
                session.add(row)
                session.flush()
                return row.task_id
        except IntegrityError:
            with self.session_scope() as session:
                existing_tid = _existing_task_id(session)
                if existing_tid:
                    return existing_tid
                raise

    def get_book_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(select(BookTask).where(BookTask.task_id == task_id))
            return self._as_dict(row) if row else None

    def get_book_task_by_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(select(BookTask).where(BookTask.order_id == order_id))
            return self._as_dict(row) if row else None

    def list_paid_book_orders_without_tasks(self, limit: int = 100) -> List[Dict[str, Any]]:
        """返回已收款但尚未创建生成任务的订单，供巡检补偿。"""
        paid_statuses = {"paid", "submitted", "generating"}
        with self.session_scope() as session:
            rows = session.scalars(
                select(Order)
                .outerjoin(BookTask, BookTask.order_id == Order.id)
                .where(
                    Order.product_code == "book_generation",
                    (Order.paid_at.is_not(None)) | Order.status.in_(paid_statuses),
                    BookTask.id.is_(None),
                )
                .order_by(Order.paid_at.asc(), Order.id.asc())
                .limit(max(1, min(int(limit), 500)))
            ).all()
            return [self._as_dict(row) for row in rows]

    def update_book_task(self, task_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "progress",
            "step",
            "queue_position",
            "estimated_wait_seconds",
            "attempt_count",
            "max_attempts",
            "output_pdf_path",
            "print_pdf_path",
            "error_message",
            "started_at",
            "finished_at",
        }
        with self.session_scope() as session:
            row = session.scalar(select(BookTask).where(BookTask.task_id == task_id))
            if not row:
                raise KeyError("book task not found")
            for key, value in fields.items():
                if key == "input_data":
                    row.input_json = _json_dump(value)
                elif key == "checkpoint":
                    row.checkpoint_json = _json_dump(value)
                elif key in allowed:
                    setattr(row, key, value)

    def set_book_community_visibility(self, user_id: int, task_id: str, is_public: bool) -> Dict[str, Any]:
        """保存完整公开授权，并执行第一版的基础自动筛选。"""
        with self.session_scope() as session:
            task = session.scalar(select(BookTask).where(BookTask.task_id == task_id))
            if not task or int(task.user_id) != int(user_id):
                raise KeyError("book task not found")
            if task.status != "done":
                raise ValueError("绘本尚未生成完成，暂不能公开到社区")
            row = session.scalar(select(CommunityBook).where(CommunityBook.task_id == task_id))
            now = utc_now()
            if not row:
                row = CommunityBook(task_id=task_id, owner_user_id=int(user_id))
                session.add(row)
                session.flush()
            if not is_public:
                row.status = "hidden"
                row.hidden_at = now
                row.review_note = "用户已取消公开"
            else:
                # 第一版规则：仅已完成、由本人主动授权的绘本进入公开社区。
                row.status = "published"
                row.consented_at = now
                row.reviewed_at = now
                row.published_at = now
                row.hidden_at = None
                row.review_note = "系统基础筛选已通过"
                user = session.get(User, int(user_id))
                name = str(getattr(user, "display_name", "") or "").strip()
                row.author_name = name[:120] or "绘芽小画家"
            session.flush()
            return self._as_dict(row)

    def get_book_community_state(self, user_id: int, task_id: str) -> Dict[str, Any]:
        with self.session_scope() as session:
            row = session.scalar(select(CommunityBook).where(
                CommunityBook.task_id == task_id,
                CommunityBook.owner_user_id == int(user_id),
            ))
            if not row:
                return {"is_public": False, "status": "not_shared", "review_note": ""}
            data = self._as_dict(row)
            data["is_public"] = row.status == "published"
            return data

    def list_community_books(self, viewer_user_id: Optional[int] = None, limit: int = 24,
                             flower_limit: int = 1) -> List[Dict[str, Any]]:
        """返回公开社区卡片，不投影原始儿童资料。"""
        limit = max(1, min(int(limit), 60))
        with self.session_scope() as session:
            rows = session.execute(
                select(CommunityBook, BookTask)
                .join(BookTask, BookTask.task_id == CommunityBook.task_id)
                .where(CommunityBook.status == "published", BookTask.status == "done")
                .order_by(CommunityBook.published_at.desc(), CommunityBook.id.desc())
                .limit(limit)
            ).all()
            liked_ids = set()
            if viewer_user_id:
                liked_ids = set(session.scalars(
                    select(CommunityLike.community_book_id).where(CommunityLike.user_id == int(viewer_user_id))
                ).all())
            sent_by_book: Dict[int, int] = {}
            if viewer_user_id:
                sent_rows = session.execute(
                    select(FlowerLedger.community_book_id, func.coalesce(func.sum(FlowerLedger.amount), 0))
                    .where(
                        FlowerLedger.user_id == int(viewer_user_id),
                        FlowerLedger.category == "send",
                        FlowerLedger.community_book_id.is_not(None),
                    )
                    .group_by(FlowerLedger.community_book_id)
                ).all()
                sent_by_book = {int(book_id): max(0, -int(total or 0)) for book_id, total in sent_rows}
            result = []
            for community, task in rows:
                source = _json_load(task.input_json)
                title = str(source.get("book_title") or f"{source.get('child_name') or '宝贝'}的绘本").strip()
                result.append({
                    "id": community.id,
                    "task_id": task.task_id,
                    "title": title[:120],
                    "author_name": community.author_name or "绘芽小画家",
                    "page_count": task.page_count,
                    "like_count": community.like_count,
                    "flower_count": community.flower_count,
                    "published_at": community.published_at.isoformat() if community.published_at else "",
                    "liked": community.id in liked_ids,
                    "is_owner": bool(viewer_user_id and int(community.owner_user_id) == int(viewer_user_id)),
                    "flowers_sent": sent_by_book.get(int(community.id), 0),
                    "flower_limit": max(1, int(flower_limit)),
                })
            return result

    def get_public_community_book(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.execute(
                select(CommunityBook, BookTask)
                .join(BookTask, BookTask.task_id == CommunityBook.task_id)
                .where(CommunityBook.task_id == task_id, CommunityBook.status == "published", BookTask.status == "done")
            ).first()
            if not row:
                return None
            community, task = row
            return {"community": self._as_dict(community), "task": self._as_dict(task)}

    def toggle_community_like(self, user_id: int, community_book_id: int) -> Dict[str, Any]:
        with self.session_scope() as session:
            book = session.get(CommunityBook, int(community_book_id))
            if not book or book.status != "published":
                raise KeyError("community book not found")
            like = session.scalar(select(CommunityLike).where(
                CommunityLike.community_book_id == book.id,
                CommunityLike.user_id == int(user_id),
            ))
            if like:
                session.delete(like)
                book.like_count = max(0, int(book.like_count or 0) - 1)
                liked = False
            else:
                session.add(CommunityLike(community_book_id=book.id, user_id=int(user_id)))
                book.like_count = int(book.like_count or 0) + 1
                liked = True
            session.flush()
            return {"liked": liked, "like_count": book.like_count}

    @staticmethod
    def _flower_account(session, user_id: int) -> FlowerAccount:
        account = session.scalar(select(FlowerAccount).where(FlowerAccount.user_id == int(user_id)))
        if not account:
            account = FlowerAccount(user_id=int(user_id), balance=0)
            session.add(account)
            session.flush()
        return account

    @staticmethod
    def _add_flower_ledger(session, *, user_id: int, amount: int, category: str, event_key: str,
                           community_book_id: Optional[int] = None, order_id: Optional[int] = None,
                           metadata: Optional[Dict[str, Any]] = None) -> None:
        session.add(FlowerLedger(
            user_id=int(user_id), amount=int(amount), category=category,
            event_key=event_key, community_book_id=community_book_id, order_id=order_id,
            metadata_json=_json_dump(metadata or {}),
        ))

    def get_flower_state(self, user_id: int) -> Dict[str, Any]:
        with self.session_scope() as session:
            account = self._flower_account(session, int(user_id))
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            coupons = session.scalars(
                select(FlowerCoupon)
                .where(FlowerCoupon.user_id == int(user_id), FlowerCoupon.status.in_(("active", "reserved")), FlowerCoupon.expires_at > utc_now())
                .order_by(FlowerCoupon.created_at.desc())
            ).all()
            for coupon in coupons:
                offer = FLOWER_COUPON_OFFERS.get(coupon.coupon_type)
                if offer and coupon.min_order_cents != offer["min_order_cents"]:
                    coupon.min_order_cents = offer["min_order_cents"]
            return {
                "balance": int(account.balance or 0),
                "daily_claimed": account.last_daily_claim_date == today,
                "coupons": [self._as_dict(coupon) for coupon in coupons],
            }

    def claim_daily_flowers(self, user_id: int) -> Dict[str, Any]:
        with self.session_scope() as session:
            account = self._flower_account(session, int(user_id))
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            if account.last_daily_claim_date == today:
                return {"claimed": False, "balance": int(account.balance or 0)}
            account.last_daily_claim_date = today
            account.balance = int(account.balance or 0) + 1
            self._add_flower_ledger(
                session, user_id=user_id, amount=1, category="daily_claim",
                event_key=f"daily:{int(user_id)}:{today}", metadata={"date": today},
            )
            return {"claimed": True, "balance": account.balance}

    def grant_paid_flowers(self, order_id: int) -> Dict[str, Any]:
        """支付回调幂等发放花朵包。"""
        with self.session_scope() as session:
            order = session.get(Order, int(order_id))
            if not order or order.product_code != "flower_pack_10":
                raise ValueError("花朵订单不存在")
            account = self._flower_account(session, int(order.user_id))
            event_key = f"purchase:{order.id}"
            existing = session.scalar(select(FlowerLedger.id).where(FlowerLedger.event_key == event_key))
            if existing:
                return {"granted": False, "balance": int(account.balance or 0)}
            account.balance = int(account.balance or 0) + 10
            self._add_flower_ledger(
                session, user_id=order.user_id, amount=10, category="purchase",
                event_key=event_key, order_id=order.id, metadata={"product_code": order.product_code},
            )
            return {"granted": True, "balance": account.balance}

    def send_community_flowers(self, user_id: int, community_book_id: int, amount: int = 1,
                               max_per_book: int = 1) -> Dict[str, Any]:
        amount = int(amount)
        max_per_book = max(1, int(max_per_book))
        if amount < 1 or amount > max_per_book:
            raise ValueError(f"每次最多赠送 {max_per_book} 朵花")
        with self.session_scope() as session:
            book = session.get(CommunityBook, int(community_book_id))
            if not book or book.status != "published":
                raise KeyError("community book not found")
            if int(book.owner_user_id) == int(user_id):
                raise ValueError("不能给自己的作品送花")
            sent_total = session.scalar(
                select(func.coalesce(func.sum(FlowerLedger.amount), 0)).where(
                    FlowerLedger.user_id == int(user_id),
                    FlowerLedger.community_book_id == book.id,
                    FlowerLedger.category == "send",
                )
            )
            flowers_sent = max(0, -int(sent_total or 0))
            if flowers_sent + amount > max_per_book:
                raise ValueError(f"每个作品最多赠送 {max_per_book} 朵花")
            sender = self._flower_account(session, int(user_id))
            if int(sender.balance or 0) < amount:
                raise ValueError("花朵不足，请先领取或购买花朵")
            recipient = self._flower_account(session, int(book.owner_user_id))
            event_key = f"send:{book.id}:{int(user_id)}:{uuid.uuid4().hex}"
            sender.balance -= amount
            recipient.balance += amount
            book.flower_count = int(book.flower_count or 0) + amount
            self._add_flower_ledger(session, user_id=user_id, amount=-amount, category="send",
                                    event_key=f"{event_key}:out", community_book_id=book.id)
            self._add_flower_ledger(session, user_id=book.owner_user_id, amount=amount, category="receive",
                                    event_key=f"{event_key}:in", community_book_id=book.id)
            return {
                "balance": sender.balance,
                "flower_count": book.flower_count,
                "flowers_sent": flowers_sent + amount,
                "flower_limit": max_per_book,
            }

    def redeem_flower_coupon(self, user_id: int, coupon_type: str) -> Dict[str, Any]:
        offer = FLOWER_COUPON_OFFERS.get(str(coupon_type or ""))
        if not offer:
            raise ValueError("不支持的兑换类型")
        with self.session_scope() as session:
            account = self._flower_account(session, int(user_id))
            if int(account.balance or 0) < offer["flowers"]:
                raise ValueError("花朵不足")
            account.balance -= offer["flowers"]
            code = f"FLW{uuid.uuid4().hex[:12].upper()}"
            coupon = FlowerCoupon(
                user_id=int(user_id), code=code, coupon_type=str(coupon_type),
                discount_cents=offer["discount_cents"], min_order_cents=offer["min_order_cents"],
                expires_at=utc_now() + timedelta(days=30),
            )
            session.add(coupon)
            self._add_flower_ledger(
                session, user_id=user_id, amount=-offer["flowers"], category="redeem",
                event_key=f"redeem:{int(user_id)}:{coupon.id or uuid.uuid4().hex}",
                metadata={"coupon_type": coupon_type, "coupon_code": code},
            )
            session.flush()
            return {"balance": account.balance, "coupon": self._as_dict(coupon)}

    def get_usable_flower_coupon(self, user_id: int, code: str, order_amount_cents: int, edition: str) -> Dict[str, Any]:
        """校验兑换券可否进入当前订单，尚不改变券状态。"""
        with self.session_scope() as session:
            coupon = session.scalar(select(FlowerCoupon).where(
                FlowerCoupon.user_id == int(user_id), FlowerCoupon.code == str(code),
            ))
            if not coupon or coupon.status != "active" or coupon.expires_at <= utc_now():
                raise ValueError("优惠券不可用或已过期")
            offer = FLOWER_COUPON_OFFERS.get(coupon.coupon_type)
            min_order_cents = int((offer or {}).get("min_order_cents", coupon.min_order_cents or 0))
            # 让规则调整同步作用于历史上尚未使用的优惠券。
            if coupon.min_order_cents != min_order_cents:
                coupon.min_order_cents = min_order_cents
            if int(order_amount_cents) < min_order_cents:
                raise ValueError(f"当前订单未达到使用门槛，需满{min_order_cents / 100:g}元")
            if coupon.coupon_type == "shipping_3" and edition != "physical":
                raise ValueError("运费抵扣券仅可用于实物版绘本")
            return self._as_dict(coupon)

    def reserve_flower_coupon(self, user_id: int, code: str, order_id: int) -> None:
        """将优惠券锁定到待支付订单，防止多笔订单同时使用。"""
        with self.session_scope() as session:
            coupon = session.scalar(select(FlowerCoupon).where(
                FlowerCoupon.user_id == int(user_id), FlowerCoupon.code == str(code),
            ))
            if not coupon or coupon.expires_at <= utc_now():
                raise ValueError("优惠券不可用或已过期")
            if coupon.status == "reserved" and int(coupon.reserved_order_id or 0) == int(order_id):
                return
            if coupon.status != "active":
                raise ValueError("优惠券已被其他订单使用")
            coupon.status = "reserved"
            coupon.reserved_order_id = int(order_id)
            coupon.reserved_at = utc_now()

    def release_flower_coupon_reservation(self, order_id: int) -> None:
        with self.session_scope() as session:
            rows = session.scalars(select(FlowerCoupon).where(
                FlowerCoupon.reserved_order_id == int(order_id), FlowerCoupon.status == "reserved",
            )).all()
            for coupon in rows:
                coupon.status = "active"
                coupon.reserved_order_id = None
                coupon.reserved_at = None

    def consume_flower_coupon_for_order(self, order_id: int) -> None:
        """支付成功后核销订单锁定的花朵券；重复回调保持幂等。"""
        with self.session_scope() as session:
            coupon = session.scalar(select(FlowerCoupon).where(
                FlowerCoupon.reserved_order_id == int(order_id),
            ))
            if not coupon or coupon.status == "used":
                return
            if coupon.status != "reserved":
                raise ValueError("订单优惠券状态异常")
            coupon.status = "used"
            coupon.used_order_id = int(order_id)
            coupon.used_at = utc_now()

    def list_queued_tasks(self) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            rows = session.scalars(
                select(BookTask)
                .where(BookTask.status == "queued")
                .order_by(BookTask.created_at.asc())
            ).all()
            return [self._as_dict(row) for row in rows]

    def list_incomplete_book_tasks(self) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            rows = session.scalars(
                select(BookTask)
                .where(BookTask.status.in_(["queued", "running", "retrying"]))
                .order_by(BookTask.updated_at.asc())
            ).all()
            return [self._as_dict(row) for row in rows]

    def count_tasks_ahead(self, task_id: str) -> int:
        task = self.get_book_task(task_id)
        if not task:
            return 0
        with self.session_scope() as session:
            rows = session.scalars(
                select(BookTask).where(
                    BookTask.status.in_(["queued", "running", "retrying"]),
                    BookTask.created_at < task["created_at"],
                )
            ).all()
            return len(rows)

    def add_asset(
        self,
        task_id: str,
        asset_type: str,
        path: str,
        metadata: Optional[Dict[str, Any]] = None,
        retained: bool = True,
    ) -> int:
        with self.session_scope() as session:
            row = Asset(
                task_id=task_id,
                asset_type=asset_type,
                path=path,
                metadata_json=_json_dump(metadata),
                retained=retained,
            )
            session.add(row)
            session.flush()
            return row.id

    def record_voice_playback(
        self,
        *,
        playback_id: str,
        user_id: int,
        task_id: str,
        page_number: int,
        voice_id: str,
        played_seconds: int,
        completed: bool = False,
    ) -> Dict[str, Any]:
        """Upsert one browser playback session without double-counting its time."""
        with self.session_scope() as session:
            row = session.scalar(
                select(VoicePlaybackSession).where(
                    VoicePlaybackSession.playback_id == playback_id
                )
            )
            if row:
                if (
                    row.user_id != int(user_id)
                    or row.task_id != task_id
                    or row.page_number != int(page_number)
                    or row.voice_id != voice_id
                ):
                    raise ValueError("playback session does not match request")
                row.played_seconds = max(row.played_seconds, int(played_seconds))
                row.completed = bool(row.completed or completed)
            else:
                row = VoicePlaybackSession(
                    playback_id=playback_id,
                    user_id=int(user_id),
                    task_id=task_id,
                    page_number=int(page_number),
                    voice_id=voice_id,
                    played_seconds=int(played_seconds),
                    completed=bool(completed),
                )
                session.add(row)
            session.flush()
            return self._as_dict(row)

    def preferred_voice_for_user(
        self,
        user_id: int,
        *,
        since: datetime,
        minimum_seconds: int,
        minimum_share: float,
    ) -> str:
        """Return a clear recent voice preference, otherwise an empty string."""
        with self.session_scope() as session:
            rows = list(session.execute(
                select(
                    VoicePlaybackSession.voice_id,
                    func.coalesce(func.sum(VoicePlaybackSession.played_seconds), 0),
                )
                .where(
                    VoicePlaybackSession.user_id == int(user_id),
                    VoicePlaybackSession.created_at >= since,
                )
                .group_by(VoicePlaybackSession.voice_id)
                .order_by(func.sum(VoicePlaybackSession.played_seconds).desc())
            ))
        if not rows:
            return ""
        total = sum(int(seconds or 0) for _, seconds in rows)
        voice_id, top_seconds = rows[0]
        top_seconds = int(top_seconds or 0)
        if (
            not voice_id
            or top_seconds < max(1, int(minimum_seconds))
            or total <= 0
            or top_seconds / total < float(minimum_share)
        ):
            return ""
        return str(voice_id)

    def purge_voice_playback_before(self, cutoff: datetime) -> int:
        """Delete aged preference telemetry as part of privacy retention."""
        with self.session_scope() as session:
            result = session.execute(
                delete(VoicePlaybackSession).where(VoicePlaybackSession.updated_at < cutoff)
            )
            return int(result.rowcount or 0)

    def ensure_chat_session(
        self,
        user_id: int,
        channel: str,
        session_id: str,
        state: str = "collecting",
        context: Optional[Dict[str, Any]] = None,
    ) -> int:
        with self.session_scope() as session:
            row = session.scalar(
                select(ChatSession).where(
                    ChatSession.channel == channel,
                    ChatSession.external_session_id == session_id,
                )
            )
            if row:
                return row.id
            row = ChatSession(
                user_id=user_id,
                channel=channel,
                external_session_id=session_id,
                state=state,
                context_json=_json_dump(context),
            )
            session.add(row)
            session.flush()
            return row.id

    def get_chat_session(self, channel: str, session_id: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(
                select(ChatSession).where(
                    ChatSession.channel == channel,
                    ChatSession.external_session_id == session_id,
                )
            )
            return self._as_dict(row) if row else None

    def update_chat_session(self, channel: str, session_id: str, **fields: Any) -> None:
        with self.session_scope() as session:
            row = session.scalar(
                select(ChatSession).where(
                    ChatSession.channel == channel,
                    ChatSession.external_session_id == session_id,
                )
            )
            if not row:
                raise KeyError("chat session not found")
            if "state" in fields:
                row.state = fields["state"]
            if "context" in fields:
                row.context_json = _json_dump(fields["context"])

    def add_chat_messages(
        self,
        user_id: int,
        channel: str,
        session_id: str,
        messages: Iterable[Dict[str, Any]],
    ) -> None:
        chat_session_id = self.ensure_chat_session(user_id, channel, session_id)
        with self.session_scope() as session:
            for item in messages:
                external_message_id = str(item.get("external_message_id", "") or "")
                if external_message_id:
                    existing = session.scalar(
                        select(ChatMessage.id).where(ChatMessage.external_message_id == external_message_id)
                    )
                    if existing:
                        continue
                session.add(
                    ChatMessage(
                        chat_session_id=chat_session_id,
                        role=str(item.get("role", "user")),
                        content=str(item.get("content", "")),
                        external_message_id=external_message_id or None,
                        metadata_json=_json_dump(item.get("metadata")),
                    )
                )

    def add_chat_message(
        self,
        user_id: int,
        channel: str,
        session_id: str,
        role: str,
        content: str,
        external_message_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.add_chat_messages(
            user_id,
            channel,
            session_id,
            [
                {
                    "role": role,
                    "content": content,
                    "external_message_id": external_message_id,
                    "metadata": metadata,
                }
            ],
        )

    def chat_message_exists(self, external_message_id: str) -> bool:
        if not external_message_id:
            return False
        with self.session_scope() as session:
            return bool(
                session.scalar(
                    select(ChatMessage.id).where(ChatMessage.external_message_id == external_message_id)
                )
            )

    def get_chat_history(self, channel: str, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            chat = session.scalar(
                select(ChatSession).where(
                    ChatSession.channel == channel,
                    ChatSession.external_session_id == session_id,
                )
            )
            if not chat:
                return []
            rows = session.scalars(
                select(ChatMessage)
                .where(ChatMessage.chat_session_id == chat.id)
                .order_by(ChatMessage.id.desc())
                .limit(limit)
            ).all()
            return [self._as_dict(row) for row in reversed(rows)]

    def create_admin_alert(
        self,
        alert_type: str,
        message: str,
        order_id: Optional[int] = None,
        task_id: str = "",
        user_id: Optional[int] = None,
        severity: str = "error",
        details: Optional[Dict[str, Any]] = None,
    ) -> int:
        with self.session_scope() as session:
            row = AdminAlert(
                alert_type=alert_type,
                message=message,
                order_id=order_id,
                task_id=task_id,
                user_id=user_id,
                severity=severity,
                details_json=_json_dump(details),
            )
            session.add(row)
            session.flush()
            return row.id

    def get_open_admin_alert(self, alert_type: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(
                select(AdminAlert)
                .where(AdminAlert.alert_type == str(alert_type), AdminAlert.status == "open")
                .order_by(AdminAlert.id.desc())
            )
            return self._as_dict(row) if row else None

    def get_open_admin_alert_for_task(
        self, alert_type: str, task_id: str, order_id: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Return the current open alert for one task/order pair."""
        with self.session_scope() as session:
            statement = select(AdminAlert).where(
                AdminAlert.alert_type == str(alert_type),
                AdminAlert.status == "open",
                AdminAlert.task_id == str(task_id or ""),
            )
            if order_id is not None:
                statement = statement.where(AdminAlert.order_id == int(order_id))
            row = session.scalar(statement.order_by(AdminAlert.id.desc()))
            return self._as_dict(row) if row else None

    def update_admin_alert(self, alert_id: int, *, message: str, severity: str, details: Dict[str, Any]) -> None:
        with self.session_scope() as session:
            row = session.get(AdminAlert, int(alert_id))
            if not row:
                raise KeyError("admin alert not found")
            row.message = str(message)
            row.severity = str(severity)
            row.details_json = _json_dump(details)

    def resolve_open_admin_alerts(self, alert_type: str) -> int:
        with self.session_scope() as session:
            rows = session.scalars(
                select(AdminAlert).where(
                    AdminAlert.alert_type == str(alert_type), AdminAlert.status == "open"
                )
            ).all()
            now = utc_now()
            for row in rows:
                row.status = "resolved"
                row.resolved_at = now
            return len(rows)

    @staticmethod
    def _child_history_profile(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Extract reusable child-profile fields from a book/order payload."""
        aliases = {
            "personality": ("child_personality", "personality"),
            "hobbies": ("child_hobbies", "hobbies", "interests"),
            "favorite_animal": ("favorite_animal",),
            "story_theme": ("story_theme", "values"),
            "family_members": ("family_members",),
            "special_wish": ("special_wish", "supplementary_requirements"),
            "other_info": ("other_info",),
            "recent_experience": ("recent_experience", "recent_event"),
            "mood": ("mood",),
            "upcoming": ("upcoming",),
            "character_pronouns": ("character_pronouns",),
            "book_language": ("book_language",),
            "cultural_setting": ("cultural_setting",),
            "topics_to_avoid": ("topics_to_avoid",),
        }
        profile: Dict[str, Any] = {}
        for target, candidates in aliases.items():
            for key in candidates:
                value = payload.get(key)
                if value not in (None, "", [], {}):
                    profile[target] = value
                    break
        return profile

    @staticmethod
    def _merge_child_profile(current: Any, incoming: Optional[Dict[str, Any]], overwrite: bool) -> Dict[str, Any]:
        merged = current if isinstance(current, dict) else {}
        merged = dict(merged)
        for key, value in (incoming or {}).items():
            if value in (None, "", [], {}):
                continue
            if overwrite or merged.get(key) in (None, "", [], {}):
                merged[key] = value
        return merged

    def _upsert_child_in_session(
        self,
        session,
        user_id: int,
        name: str,
        age: str = "",
        gender: str = "",
        profile: Optional[Dict[str, Any]] = None,
        *,
        overwrite: bool = True,
    ) -> Child:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("child name is required")
        normalized_name = clean_name.casefold()
        rows = session.scalars(
            select(Child).where(Child.user_id == int(user_id), Child.status == "active")
        ).all()
        row = next(
            (item for item in rows if str(item.name or "").strip().casefold() == normalized_name),
            None,
        )
        if row is None:
            row = Child(
                user_id=int(user_id),
                name=clean_name,
                age=str(age or "").strip(),
                gender=str(gender or "").strip(),
                profile_json=_json_dump(profile),
            )
            session.add(row)
            session.flush()
            return row

        if overwrite or not str(row.age or "").strip():
            row.age = str(age or row.age or "").strip()
        if overwrite or not str(row.gender or "").strip():
            row.gender = str(gender or row.gender or "").strip()
        row.profile_json = _json_dump(
            self._merge_child_profile(_json_load(row.profile_json), profile, overwrite)
        )
        session.flush()
        return row

    def upsert_child(
        self,
        user_id: int,
        name: str,
        age: str = "",
        gender: str = "",
        profile: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Create or refresh one logical child profile instead of duplicating it per book."""
        with self.session_scope() as session:
            return self._upsert_child_in_session(
                session, user_id, name, age, gender, profile, overwrite=True
            ).id

    def sync_children_from_history(self, user_id: int) -> int:
        """Backfill child profiles from legacy web orders/tasks and link old tasks.

        Existing child edits win; history only fills missing fields. The method is
        idempotent and is safe to call whenever the child-management page loads.
        """
        created = 0
        with self.session_scope() as session:
            active_children = session.scalars(
                select(Child).where(Child.user_id == int(user_id), Child.status == "active")
            ).all()
            children_by_name = {
                str(row.name or "").strip().casefold(): row
                for row in active_children
                if str(row.name or "").strip()
            }

            def child_from_payload(payload: Dict[str, Any]) -> Child:
                nonlocal created
                name = str(payload.get("child_name", "")).strip()
                key = name.casefold()
                child = children_by_name.get(key)
                if child is None:
                    child = Child(
                        user_id=int(user_id),
                        name=name,
                        age=str(payload.get("child_age", "") or "").strip(),
                        gender=str(
                            payload.get("child_gender") or payload.get("gender", "") or ""
                        ).strip(),
                        profile_json=_json_dump(self._child_history_profile(payload)),
                    )
                    session.add(child)
                    session.flush()
                    children_by_name[key] = child
                    created += 1
                    return child

                if not str(child.age or "").strip():
                    child.age = str(payload.get("child_age", "") or "").strip()
                if not str(child.gender or "").strip():
                    child.gender = str(
                        payload.get("child_gender") or payload.get("gender", "") or ""
                    ).strip()
                child.profile_json = _json_dump(
                    self._merge_child_profile(
                        _json_load(child.profile_json),
                        self._child_history_profile(payload),
                        overwrite=False,
                    )
                )
                return child

            orders = session.scalars(
                select(Order).where(Order.user_id == int(user_id)).order_by(Order.id.asc())
            ).all()
            for order in orders:
                payload = _json_load(order.draft_json)
                if not isinstance(payload, dict) or not str(payload.get("child_name", "")).strip():
                    continue
                child = child_from_payload(payload)
                if payload.get("child_id") != child.id:
                    payload["child_id"] = child.id
                    order.draft_json = _json_dump(payload)

            tasks = session.scalars(
                select(BookTask).where(BookTask.user_id == int(user_id)).order_by(BookTask.id.asc())
            ).all()
            for task in tasks:
                payload = _json_load(task.input_json)
                if not isinstance(payload, dict) or not str(payload.get("child_name", "")).strip():
                    continue
                child = child_from_payload(payload)
                if task.child_id is None:
                    task.child_id = child.id
        return created

    def record_audit_event(
        self,
        category: str,
        action: str,
        actor_user_id: Optional[int] = None,
        subject_type: str = "",
        subject_id: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Persist non-sensitive traceability for security and privacy actions."""
        with self.session_scope() as session:
            row = AuditEvent(
                category=str(category or "system")[:32],
                action=str(action or "unknown")[:80],
                actor_user_id=actor_user_id,
                subject_type=str(subject_type or "")[:32],
                subject_id=str(subject_id or "")[:96],
                details_json=_json_dump(_audit_details(details)),
            )
            session.add(row)
            session.flush()
            return row.id

    def list_audit_events(self, category: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            statement = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(max(1, min(int(limit), 500)))
            if category:
                statement = statement.where(AuditEvent.category == category)
            return [self._as_dict(row) for row in session.scalars(statement).all()]

    def touch_user_activity(self, user_id: int) -> None:
        """Record a logged-in web customer's latest activity without storing request details."""
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return
        now = utc_now()
        with self.session_scope() as session:
            row = session.scalar(select(UserActivity).where(UserActivity.user_id == user_id))
            if row:
                row.last_seen_at = now
            elif session.get(User, user_id):
                session.add(UserActivity(user_id=user_id, first_seen_at=now, last_seen_at=now))

    @staticmethod
    def _confirmed_payment_condition():
        """Return the compatibility-safe condition for a confirmed order payment."""
        paid_statuses = {"paid", "submitted", "generating", "completed", "shipped", "needs_manual_review", "pending_refund", "refunded"}
        return or_(Order.paid_at.is_not(None), Order.status.in_(paid_statuses))

    @staticmethod
    def _non_beta_order_condition():
        """Exclude free beta orders from real-payment metrics."""
        return Order.provider != "free_beta"

    @staticmethod
    def _charged_amount_expression():
        """实际收款额；历史订单尚未迁移时回退到原金额字段。"""
        return func.coalesce(Order.charged_amount_cents, Order.amount_cents)

    @staticmethod
    def _internal_test_user_ids(session) -> List[int]:
        """Resolve configured internal accounts without hard-coding database IDs."""
        if not INTERNAL_TEST_ACCOUNTS:
            return []
        return list(session.scalars(
            select(UserIdentity.user_id).where(UserIdentity.external_id.in_(INTERNAL_TEST_ACCOUNTS)).distinct()
        ))

    @staticmethod
    def _registered_user_condition():
        """Return the canonical condition for a user with a registered account."""
        account_sources = (ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)
        account_user_ids = select(UserIdentity.user_id).where(
            UserIdentity.source.in_(account_sources)
        )
        return User.id.in_(account_user_ids)

    @staticmethod
    def _registered_today_user_condition(day_start: datetime):
        """Return users whose account was created since the Beijing day boundary."""
        account_sources = (ACCOUNT_IDENTITY_SOURCE, *LEGACY_ACCOUNT_IDENTITY_SOURCES)
        account_user_ids = select(UserIdentity.user_id).where(
            UserIdentity.source.in_(account_sources),
            UserIdentity.created_at >= day_start,
        )
        return User.id.in_(account_user_ids)

    @classmethod
    def _web_guest_user_condition(cls):
        """Return anonymous web visitors that have not registered an account."""
        web_user_ids = select(UserIdentity.user_id).where(UserIdentity.source == "web")
        return and_(User.id.in_(web_user_ids), ~cls._registered_user_condition())

    @staticmethod
    def _china_day_start_utc(now: datetime) -> datetime:
        """Return the current China business-day boundary in legacy naive UTC."""
        local_now = now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Shanghai"))
        local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return local_start.astimezone(timezone.utc).replace(tzinfo=None)

    def get_admin_dashboard(self) -> Dict[str, Any]:
        """Return aggregate revenue, customer and task metrics for the internal dashboard."""
        now = utc_now()
        day_start = self._china_day_start_utc(now)
        online_since = now - timedelta(minutes=5)
        overdue_generation_before = now - timedelta(minutes=20)
        paid = self._confirmed_payment_condition()
        valid_paid = and_(paid, Order.status != "refunded")
        paid_today = and_(paid, Order.paid_at.is_not(None), Order.paid_at >= day_start)

        with self.session_scope() as session:
            internal_user_ids = self._internal_test_user_ids(session)
            real_user = ~User.id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            real_order = ~Order.user_id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            real_task = ~BookTask.user_id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            registered_user = self._registered_user_condition()
            web_guest_user = self._web_guest_user_condition()
            paid_user = User.id.in_(
                select(Order.user_id).where(
                    valid_paid, real_order, self._non_beta_order_condition()
                )
            )
            visitor_users = int(session.scalar(
                select(func.count(User.id)).where(web_guest_user, real_user)
            ) or 0)
            registered_users = int(session.scalar(
                select(func.count(User.id)).where(registered_user, real_user)
            ) or 0)
            paid_users = int(session.scalar(
                select(func.count(User.id)).where(paid_user, real_user)
            ) or 0)
            registrations_today = int(session.scalar(
                select(func.count(User.id)).where(
                    self._registered_today_user_condition(day_start), real_user
                )
            ) or 0)
            online_users = int(session.scalar(
                select(func.count(UserActivity.id)).join(User, User.id == UserActivity.user_id)
                .where(UserActivity.last_seen_at >= online_since, real_user)
            ) or 0)
            active_today = int(session.scalar(
                select(func.count(UserActivity.id)).join(User, User.id == UserActivity.user_id)
                .where(UserActivity.last_seen_at >= day_start, real_user)
            ) or 0)
            charged_amount = self._charged_amount_expression()
            paid_orders, paid_amount_cents, refunded_amount_cents = session.execute(
                select(
                    func.coalesce(func.sum(case((and_(paid_today, real_order, self._non_beta_order_condition()), 1), else_=0)), 0),
                    func.coalesce(func.sum(case((and_(paid_today, real_order, self._non_beta_order_condition(), Order.status != "refunded"), charged_amount), else_=0)), 0),
                    func.coalesce(func.sum(case((and_(paid_today, real_order, self._non_beta_order_condition(), Order.status == "refunded"), charged_amount), else_=0)), 0),
                )
            ).one()
            total_valid_revenue = int(session.scalar(
                select(func.coalesce(func.sum(case((and_(valid_paid, real_order, self._non_beta_order_condition()), charged_amount), else_=0)), 0))
            ) or 0)
            task_rows = session.execute(
                select(BookTask.status, func.count(BookTask.id)).where(real_task).group_by(BookTask.status)
            ).all()
            funnel_registrations = int(session.scalar(
                select(func.count(User.id)).where(
                    self._registered_today_user_condition(day_start), real_user
                )
            ) or 0)
            funnel_pending_payment = int(session.scalar(
                select(func.count(Order.id)).where(
                    Order.created_at >= day_start, Order.status == "pending_payment", real_order
                )
            ) or 0)
            funnel_confirmed_paid = int(session.scalar(
                select(func.count(Order.id)).where(paid_today, real_order, self._non_beta_order_condition())
            ) or 0)
            funnel_completed = int(session.scalar(
                select(func.count(BookTask.id)).where(
                    BookTask.finished_at >= day_start, BookTask.status == "done", real_task
                )
            ) or 0)
            pending_rows = session.execute(
                select(Order).where(Order.status == "pending_payment", real_order)
                .order_by(Order.created_at.asc()).limit(20)
            ).scalars().all()
            book_order_codes = ("book_generation", "book", "physical_book")
            paid_book_without_task = session.execute(
                select(Order).outerjoin(BookTask, BookTask.order_id == Order.id).where(
                    paid,
                    Order.product_code.in_(book_order_codes),
                    BookTask.id.is_(None),
                    Order.created_at <= now - timedelta(minutes=5), real_order,
                ).order_by(Order.paid_at.asc()).limit(20)
            ).scalars().all()
            attention_tasks = session.execute(
                select(BookTask, Order).outerjoin(Order, Order.id == BookTask.order_id).where(
                    BookTask.status.in_(("failed", "needs_manual_review")), real_task
                ).order_by(BookTask.updated_at.asc()).limit(20)
            ).all()
            overdue_tasks = session.execute(
                select(BookTask, Order).outerjoin(Order, Order.id == BookTask.order_id).where(
                    BookTask.status.in_(("queued", "running", "retrying")),
                    BookTask.created_at <= overdue_generation_before, real_task,
                ).order_by(BookTask.created_at.asc()).limit(20)
            ).all()
        task_counts = {str(status): int(count) for status, count in task_rows}
        def order_summary(order: Order) -> Dict[str, Any]:
            return {
                "id": int(order.id), "order_no": order.order_no, "amount_cents": int(order.amount_cents),
                "provider": order.provider, "product_code": order.product_code, "edition": order.edition,
                "status": order.status, "created_at": order.created_at, "paid_at": order.paid_at,
            }

        def task_summary(task: BookTask, order: Optional[Order], category: str) -> Dict[str, Any]:
            return {
                "category": category, "task_id": task.task_id, "task_status": task.status,
                "order_id": int(order.id) if order else None,
                "order_no": order.order_no if order else "-",
                "created_at": task.created_at, "updated_at": task.updated_at,
            }

        todos = []
        todos.extend({"category": "paid_without_task", **order_summary(row)} for row in paid_book_without_task)
        todos.extend(task_summary(task, order, "generation_attention") for task, order in attention_tasks)
        todos.extend(task_summary(task, order, "generation_overdue") for task, order in overdue_tasks)
        return {
            "generated_at": now,
            "online_users": online_users,
            "active_today": active_today,
            "registrations_today": registrations_today,
            "user_segments": {
                "visitors": visitor_users,
                "registered": registered_users,
                "paid": paid_users,
            },
            "paid_orders_today": int(paid_orders or 0),
            "revenue_today_cents": int(paid_amount_cents or 0),
            "refunded_today_cents": int(refunded_amount_cents or 0),
            "total_valid_revenue_cents": total_valid_revenue,
            "tasks": {
                "queued": task_counts.get("queued", 0) + task_counts.get("retrying", 0),
                "running": task_counts.get("running", 0) + task_counts.get("generating", 0),
                "done": task_counts.get("done", 0),
                "needs_attention": task_counts.get("failed", 0) + task_counts.get("needs_manual_review", 0),
            },
            "funnel": {
                "registrations": funnel_registrations,
                "pending_payment": funnel_pending_payment,
                "confirmed_paid": funnel_confirmed_paid,
                "completed": funnel_completed,
            },
            "pending_payments": [order_summary(row) for row in pending_rows],
            "todos": todos[:40],
            "todo_counts": {
                "paid_without_task": len(paid_book_without_task),
                "generation_attention": len(attention_tasks),
                "generation_overdue": len(overdue_tasks),
            },
            "definitions": {
                "online_users": "最近 5 分钟内有请求的已登录网页用户",
                "active_today": "北京时间今日至少有一次已登录网页请求的用户",
                "visitors": "注册限制上线前已创建网页匿名会话、尚未注册账号的历史用户记录；不等同于网站 PV 或 UV",
                "registered_users": "已创建网站账号的累计去重用户数，包含有付费订单的用户",
                "paid_users": "至少有一笔已确认支付且当前未退款订单的去重用户数，可能同时属于注册用户",
                "revenue_today": "北京时间今日确认支付且尚未退款的订单金额",
                "funnel": "今日注册、今日待支付订单、今日确认支付订单、今日完成绘本任务；各步骤为运营观察口径，不代表严格的一对一用户转化。",
                "generation_overdue": "已排队、运行或重试超过 20 分钟的绘本任务，需优先检查。",
            },
        }

    def get_admin_dashboard_detail(self, metric: str, page: int = 1) -> Dict[str, Any]:
        """Return privacy-minimised rows behind one operations-dashboard metric."""
        page = max(1, int(page or 1))
        page_size = 50
        now = utc_now()
        day_start = self._china_day_start_utc(now)
        paid = self._confirmed_payment_condition()
        valid_paid = and_(paid, Order.status != "refunded")
        online_since = now - timedelta(minutes=5)
        metric = str(metric or "").strip()
        titles = {
            "online_users": "当前在线用户",
            "active_today": "今日活跃用户",
            "registrations_today": "今日新增注册",
            "visitor_users": "累计匿名访客",
            "registered_users": "累计注册用户",
            "paid_users": "累计付费用户",
            "revenue_today": "今日有效收款订单",
            "refunded_today": "今日退款订单",
            "total_revenue": "累计有效收款订单",
            "tasks_queued": "排队中绘本任务",
            "tasks_running": "生成中绘本任务",
            "tasks_done": "已完成绘本任务",
            "tasks_attention": "需关注绘本任务",
            "funnel_pending_payment": "今日创建的待支付订单",
            "funnel_confirmed_paid": "今日确认支付订单",
            "funnel_completed": "今日完成绘本任务",
        }
        if metric not in titles:
            raise ValueError("不支持的看板指标")

        with self.session_scope() as session:
            internal_user_ids = self._internal_test_user_ids(session)
            real_user = ~User.id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            real_order = ~Order.user_id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            real_task = ~BookTask.user_id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            if metric in {
                "online_users", "active_today", "registrations_today",
                "visitor_users", "registered_users", "paid_users",
            }:
                statement = select(User, UserActivity).outerjoin(
                    UserActivity, UserActivity.user_id == User.id
                )
                if metric == "online_users":
                    statement = statement.where(UserActivity.last_seen_at >= online_since, real_user)
                elif metric == "active_today":
                    statement = statement.where(UserActivity.last_seen_at >= day_start, real_user)
                elif metric == "registrations_today":
                    statement = statement.where(
                        self._registered_today_user_condition(day_start), real_user
                    )
                elif metric == "visitor_users":
                    statement = statement.where(self._web_guest_user_condition(), real_user)
                elif metric == "registered_users":
                    statement = statement.where(self._registered_user_condition(), real_user)
                else:
                    paid_user = User.id.in_(
                        select(Order.user_id).where(
                            valid_paid, real_order, self._non_beta_order_condition()
                        )
                    )
                    statement = statement.where(paid_user, real_user)
                statement = statement.order_by(
                    (UserActivity.last_seen_at if metric in {"online_users", "active_today"} else User.created_at).desc()
                )
                total = int(session.scalar(select(func.count()).select_from(statement.subquery())) or 0)
                rows = session.execute(statement.offset((page - 1) * page_size).limit(page_size)).all()
                items = [{
                    "user_id": int(user.id), "public_id": str(user.public_id or "")[:8],
                    "registered_at": user.created_at, "last_seen_at": activity.last_seen_at if activity else None,
                } for user, activity in rows]
                detail_type = "users"
            elif metric.startswith("tasks_") or metric == "funnel_completed":
                status_filters = {
                    "tasks_queued": ("queued", "retrying"),
                    "tasks_running": ("running", "generating"),
                    "tasks_done": ("done",),
                    "tasks_attention": ("failed", "needs_manual_review"),
                    "funnel_completed": ("done",),
                }
                statement = select(BookTask, Order, User).outerjoin(
                    Order, Order.id == BookTask.order_id
                ).join(User, User.id == BookTask.user_id).where(
                    BookTask.status.in_(status_filters[metric]), real_task
                )
                if metric == "funnel_completed":
                    statement = statement.where(BookTask.finished_at >= day_start, real_task)
                statement = statement.order_by(BookTask.finished_at.desc(), BookTask.updated_at.desc())
                total = int(session.scalar(select(func.count()).select_from(statement.subquery())) or 0)
                rows = session.execute(statement.offset((page - 1) * page_size).limit(page_size)).all()
                items = [self._admin_task_detail(task, order, user) for task, order, user in rows]
                detail_type = "tasks"
            else:
                statement = select(Order, User).join(User, User.id == Order.user_id)
                if metric == "revenue_today":
                    statement = statement.where(
                        paid, Order.paid_at.is_not(None), Order.paid_at >= day_start, Order.status != "refunded", real_order, self._non_beta_order_condition()
                    )
                elif metric == "refunded_today":
                    statement = statement.where(
                        Order.status == "refunded", Order.paid_at.is_not(None), Order.paid_at >= day_start, real_order, self._non_beta_order_condition()
                    )
                elif metric == "total_revenue":
                    statement = statement.where(valid_paid, real_order, self._non_beta_order_condition())
                elif metric == "funnel_pending_payment":
                    statement = statement.where(Order.status == "pending_payment", Order.created_at >= day_start, real_order)
                elif metric == "funnel_confirmed_paid":
                    statement = statement.where(paid, Order.paid_at.is_not(None), Order.paid_at >= day_start, real_order, self._non_beta_order_condition())
                statement = statement.order_by(Order.paid_at.desc(), Order.created_at.desc())
                total = int(session.scalar(select(func.count()).select_from(statement.subquery())) or 0)
                rows = session.execute(statement.offset((page - 1) * page_size).limit(page_size)).all()
                items = [self._admin_order_detail(order, user) for order, user in rows]
                detail_type = "orders"
        return {
            "metric": metric, "title": titles[metric], "detail_type": detail_type,
            "items": items, "page": page, "page_size": page_size, "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
        }

    @staticmethod
    def _admin_order_detail(order: Order, user: User) -> Dict[str, Any]:
        return {
            "id": int(order.id), "order_no": order.order_no, "user_id": int(user.id),
            "public_id": str(user.public_id or "")[:8], "product_code": order.product_code,
            "edition": order.edition, "page_count": order.page_count,
            "amount_cents": int(order.amount_cents or 0), "status": order.status,
            "provider": order.provider, "created_at": order.created_at, "paid_at": order.paid_at,
        }

    @staticmethod
    def _admin_task_detail(task: BookTask, order: Optional[Order], user: User) -> Dict[str, Any]:
        return {
            "task_id": task.task_id, "task_status": task.status, "user_id": int(user.id),
            "public_id": str(user.public_id or "")[:8], "order_id": int(order.id) if order else None,
            "order_no": order.order_no if order else "-",
            "product_code": order.product_code if order else "book_generation",
            "edition": order.edition if order else "-", "page_count": order.page_count if order else task.page_count,
            "amount_cents": int(order.amount_cents or 0) if order else 0,
            "created_at": task.created_at, "finished_at": task.finished_at, "updated_at": task.updated_at,
        }

    def list_admin_customers(
        self,
        page: int = 1,
        page_size: int = 50,
        sort: str = "spend",
        query: str = "",
        query_type: str = "default",
    ) -> Dict[str, Any]:
        """List privacy-minimised customer aggregates for authorised operators."""
        page = max(1, int(page))
        page_size = max(10, min(int(page_size), 100))
        search = str(query or "").strip()[:64]
        selected_query_type = query_type if query_type in {"default", "phone"} else "default"
        paid = self._confirmed_payment_condition()
        valid_paid = and_(paid, Order.status != "refunded")
        real_paid = and_(paid, self._non_beta_order_condition())
        real_valid_paid = and_(valid_paid, self._non_beta_order_condition())
        spend = func.coalesce(func.sum(case((real_valid_paid, self._charged_amount_expression()), else_=0)), 0).label("spend_cents")
        paid_order_count = func.coalesce(func.sum(case((real_paid, 1), else_=0)), 0).label("paid_order_count")
        last_paid_at = func.max(case((real_paid, Order.paid_at), else_=None)).label("last_paid_at")

        sort_columns = {
            "spend": spend.desc(),
            "registered": User.created_at.desc(),
            "last_paid": last_paid_at.desc(),
            "orders": paid_order_count.desc(),
        }
        selected_sort = sort if sort in sort_columns else "spend"
        with self.session_scope() as session:
            internal_user_ids = self._internal_test_user_ids(session)
            real_user = ~User.id.in_(internal_user_ids) if internal_user_ids else text("TRUE")
            statement = (
                select(
                    User.id, User.public_id, User.created_at,
                    Membership.level, Membership.expires_at,
                    UserActivity.last_seen_at, spend, paid_order_count, last_paid_at,
                )
                .select_from(User)
                .outerjoin(Order, Order.user_id == User.id)
                .outerjoin(Membership, Membership.user_id == User.id)
                .outerjoin(UserActivity, UserActivity.user_id == User.id)
                .group_by(
                    User.id, User.public_id, User.created_at,
                    Membership.level, Membership.expires_at, UserActivity.last_seen_at,
                )
            )
            statement = statement.where(real_user)
            if search:
                if selected_query_type == "phone":
                    if re.fullmatch(r"1[0-9]{10}", search):
                        phone_identity_user_ids = select(UserIdentity.user_id).where(
                            UserIdentity.source == "phone",
                            UserIdentity.external_id == search,
                        )
                        statement = statement.where(
                            or_(User.phone == search, User.id.in_(phone_identity_user_ids))
                        )
                    else:
                        statement = statement.where(text("FALSE"))
                elif search.isdigit():
                    statement = statement.where(User.id == int(search))
                else:
                    statement = statement.where(User.public_id.ilike(f"%{search}%"))
            total = int(session.scalar(select(func.count()).select_from(statement.subquery())) or 0)
            rows = session.execute(
                statement.order_by(sort_columns[selected_sort], User.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()

        customers = []
        for row in rows:
            customers.append({
                "id": int(row.id),
                "public_id": str(row.public_id or "")[:8],
                "registered_at": row.created_at,
                "membership_level": row.level or "normal",
                "membership_expires_at": row.expires_at,
                "last_seen_at": row.last_seen_at,
                "spend_cents": int(row.spend_cents or 0),
                "paid_order_count": int(row.paid_order_count or 0),
                "last_paid_at": row.last_paid_at,
            })
        return {
            "customers": customers,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "sort": selected_sort,
            "query": search,
            "query_type": selected_query_type,
        }

    def list_orders(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            rows = session.scalars(select(Order).order_by(Order.id.desc()).limit(limit)).all()
            return [self._as_dict(row) for row in rows]

    def list_paid_orders_with_tasks(
        self, limit: int = 100, paid_on: Optional[date] = None
    ) -> List[Dict[str, Any]]:
        """Return paid orders and their optional generation task in two queries.

        An order becomes visible to internal operations only after a confirmed
        payment transition.  The status list also covers the subsequent
        fulfilment and refund states of an already-paid order.
        """
        paid_statuses = {
            "paid", "submitted", "generating", "completed", "shipped",
            "needs_manual_review", "pending_refund", "refunded",
        }
        with self.session_scope() as session:
            internal_user_ids = self._internal_test_user_ids(session)
            statement = select(Order).where(
                # paid_at preserves visibility for a paid order later marked
                # cancelled, while the status fallback keeps legacy records.
                (Order.paid_at.is_not(None)) | Order.status.in_(paid_statuses)
            )
            if internal_user_ids:
                statement = statement.where(~Order.user_id.in_(internal_user_ids))
            if paid_on:
                day_start = datetime.combine(paid_on, datetime.min.time())
                day_end = day_start + timedelta(days=1)
                statement = statement.where(
                    Order.paid_at >= day_start, Order.paid_at < day_end
                )
            orders = session.scalars(
                statement.order_by(Order.id.desc()).limit(max(1, min(int(limit), 500)))
            ).all()
            order_dicts = [self._as_dict(order) for order in orders]
            if not order_dicts:
                return []

            order_ids = [order["id"] for order in order_dicts]
            tasks_by_order = {
                task.order_id: self._as_dict(task)
                for task in session.scalars(
                    select(BookTask).where(BookTask.order_id.in_(order_ids))
                ).all()
            }
            for order in order_dicts:
                order["task"] = tasks_by_order.get(order["id"])
            return order_dicts

    def list_factory_orders(
        self,
        limit: int = 200,
        factory_status: str = "",
        print_shop_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """返回已分配且印厂 PDF 已就绪的实物订单。"""
        paid_statuses = {
            "paid", "submitted", "generating", "completed", "shipped",
            "needs_manual_review",
        }
        with self.session_scope() as session:
            internal_user_ids = self._internal_test_user_ids(session)
            statement = select(Order).where(
                Order.product_code == "book_generation",
                Order.edition == "physical",
                ((Order.paid_at.is_not(None)) | Order.status.in_(paid_statuses)),
                ~Order.status.in_({"cancelled", "pending_refund", "refunded"}),
            )
            if print_shop_id is not None:
                statement = statement.where(Order.print_shop_id == int(print_shop_id))
            if internal_user_ids:
                statement = statement.where(~Order.user_id.in_(internal_user_ids))
            if factory_status:
                statement = statement.where(Order.factory_status == factory_status)
            orders = session.scalars(
                statement.order_by(Order.id.desc()).limit(max(1, min(int(limit), 500)))
            ).all()
            order_dicts = [self._as_dict(order) for order in orders]
            if not order_dicts:
                return []
            order_ids = [order["id"] for order in order_dicts]
            tasks_by_order = {
                task.order_id: self._as_dict(task)
                for task in session.scalars(
                    select(BookTask).where(BookTask.order_id.in_(order_ids))
                ).all()
            }
            for order in order_dicts:
                order["task"] = tasks_by_order.get(order["id"])
            return [
                order for order in order_dicts
                if (
                    (order.get("task") or {}).get("status") == "done"
                    and str((order.get("task") or {}).get("print_pdf_path") or "")
                    and os.path.isfile(str((order.get("task") or {})["print_pdf_path"]))
                )
            ]

    def get_factory_order(self, order_id: int, print_shop_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """按印厂权限读取单个已支付实物订单及其生成任务。"""
        paid_statuses = {
            "paid", "submitted", "generating", "completed", "shipped",
            "needs_manual_review",
        }
        with self.session_scope() as session:
            row = session.get(Order, int(order_id))
            if not row or row.product_code != "book_generation" or row.edition != "physical":
                return None
            if print_shop_id is not None and row.print_shop_id != int(print_shop_id):
                return None
            if row.user_id in self._internal_test_user_ids(session):
                return None
            if row.status in {"cancelled", "pending_refund", "refunded"}:
                return None
            if row.paid_at is None and row.status not in paid_statuses:
                return None
            result = self._as_dict(row)
            task = session.scalar(select(BookTask).where(BookTask.order_id == row.id))
            result["task"] = self._as_dict(task) if task else None
            if (
                not result["task"]
                or result["task"].get("status") != "done"
                or not result["task"].get("print_pdf_path")
                or not os.path.isfile(str(result["task"]["print_pdf_path"]))
            ):
                return None
            return result

    def list_admin_alerts(self, status: str = "open", limit: int = 100) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            statement = select(AdminAlert).order_by(AdminAlert.id.desc()).limit(limit)
            if status:
                statement = statement.where(AdminAlert.status == status)
            rows = session.scalars(statement).all()
            return [self._as_dict(row) for row in rows]

    def resolve_admin_alert(self, alert_id: int) -> None:
        with self.session_scope() as session:
            row = session.get(AdminAlert, alert_id)
            if not row:
                raise KeyError("alert not found")
            row.status = "resolved"
            row.resolved_at = utc_now()

    def get_membership(self, user_id: int) -> Dict[str, Any]:
        """返回会员信息。level 是**生效中**的等级，已过期一律按 normal 处理。

        原始等级保留在 raw_level，前端展示「已过期，去续费」时用得到。
        """
        with self.session_scope() as session:
            row = session.scalar(select(Membership).where(Membership.user_id == user_id))
            if not row:
                return {
                    "user_id": user_id,
                    "level": "normal",
                    "raw_level": "normal",
                    "status": "active",
                    "expired": False,
                    "entitlements": {},
                }
            data = self._as_dict(row)
            raw_level = data.get("level", "normal")
            expires_at = data.get("expires_at")
            # 过期判定放在读取侧：不依赖定时任务，任何时刻读到的都是准确等级
            expired = bool(
                raw_level != "normal"
                and expires_at is not None
                and expires_at <= utc_now()
            )
            data["raw_level"] = raw_level
            data["expired"] = expired
            if expired or data.get("status") != "active":
                data["level"] = "normal"
            return data

    def grant_membership(self, user_id: int, level: str, days: int, period: str = "days") -> Dict[str, Any]:
        """开通/续费会员。已有有效期未用完的，在剩余时间基础上顺延。

        等级取「现有生效等级」和「本次购买等级」的较高者，
        避免 SVIP 用户误买 VIP 月卡后被降级。
        """
        from payment.membership_pricing import level_rank

        if level not in {"vip_daily", "vip", "svip"}:
            raise ValueError(f"不支持的会员等级: {level}")
        if days <= 0:
            raise ValueError("会员天数必须为正")
        if period not in {"days", "daily", "monthly", "yearly"}:
            raise ValueError("不支持的会员周期")

        def add_period(base: datetime) -> datetime:
            if period in {"days", "daily"}:
                return base + timedelta(days=days)
            months = 1 if period == "monthly" else 12
            month_index = base.month - 1 + months
            year = base.year + month_index // 12
            month = month_index % 12 + 1
            day = min(base.day, calendar.monthrange(year, month)[1])
            return base.replace(year=year, month=month, day=day)

        now = utc_now()
        with self.session_scope() as session:
            row = session.scalar(select(Membership).where(Membership.user_id == user_id))
            still_valid = False
            current_level = "normal"
            is_daily_addon = False
            if not row:
                row = Membership(user_id=user_id, level=level, status="active")
                session.add(row)
                session.flush()
                base = now
                new_level = level
            else:
                still_valid = (
                    row.level != "normal"
                    and row.status == "active"
                    and row.expires_at is not None
                    and row.expires_at > now
                )
                # 过期的会员不顺延旧时间，从当下重新计算
                current_level = row.level if still_valid else "normal"
                # VIP 升级 SVIP 立即生效；升级首月用差价覆盖当前会员周期，
                # 不把 SVIP 顺延到原 VIP 到期之后。
                is_upgrade = still_valid and current_level == "vip" and level == "svip"
                # VIP/SVIP 购买一日会员是额度加购，不延长原会员有效期；
                # 已有一日会员再次购买则延长一天并追加一个额度包。
                is_daily_addon = still_valid and level == "vip_daily" and current_level in {"vip", "svip"}
                base = now if is_upgrade else (row.expires_at if still_valid else now)
                new_level = level if level_rank(level) >= level_rank(current_level) else current_level
                if is_daily_addon:
                    base = row.expires_at
                    new_level = current_level

            row.level = new_level
            row.status = "active"
            row.starts_at = row.starts_at or now
            if not is_daily_addon:
                row.expires_at = add_period(base)
            row.updated_at = now

            # 首次购买一日会员用 vip_daily 基础额度；在有效会员期间再次购买，
            # 追加一份 1.5 倍 VIP 日额度，避免“已用完额度但买了不能用”。
            if level == "vip_daily" and still_valid:
                user = session.get(User, int(user_id))
                if user:
                    profile = _json_load(user.profile_json, {})
                    if not isinstance(profile, dict):
                        profile = {}
                    packs = profile.get("voice_quota_packs")
                    if not isinstance(packs, list):
                        packs = []
                    pack_expires_at = (
                        row.expires_at
                        if current_level == "vip_daily"
                        else now + timedelta(days=days)
                    )
                    packs.append({
                        "expires_at": pack_expires_at.isoformat(),
                        "voice_qa_daily_seconds": 15 * 60 * 3 // 2,
                        "voice_playback_daily_seconds": 30 * 60 * 3 // 2,
                        "voice_qa_monthly_seconds": 15 * 60 * 3 // 2,
                        "voice_playback_monthly_seconds": 30 * 60 * 3 // 2,
                    })
                    profile["voice_quota_packs"] = packs
                    user.profile_json = _json_dump(profile)
            return self._as_dict(row)

    # ============================
    # 声音复刻：排队与槽位
    # ============================

    def create_voice_clone_request(
        self,
        user_id: int,
        audio_path: str,
        voice_name: str = "我的声音",
        audio_format: str = "wav",
        reference_text: str = "",
        max_wait_hours: int = 72,
    ) -> Dict[str, Any]:
        """提交复刻申请。同一用户重复提交时覆盖尚未开始训练的旧申请。"""
        now = utc_now()
        with self.session_scope() as session:
            existing = session.scalar(
                select(VoiceCloneRequest)
                .where(
                    VoiceCloneRequest.user_id == user_id,
                    VoiceCloneRequest.status.in_(("queued", "ordering")),
                )
                .order_by(VoiceCloneRequest.id.desc())
            )
            if existing:
                # 还没进入训练，直接换成新录音，排队位置（deadline）保持不变，
                # 避免用户反复重录把自己排到队尾
                existing.audio_path = audio_path
                existing.audio_format = audio_format
                existing.voice_name = voice_name
                existing.reference_text = reference_text
                return self._as_dict(existing)

            row = VoiceCloneRequest(
                user_id=user_id,
                voice_name=voice_name,
                audio_path=audio_path,
                audio_format=audio_format,
                reference_text=reference_text,
                status="queued",
                created_at=now,
                deadline_at=now + timedelta(hours=max_wait_hours),
            )
            session.add(row)
            session.flush()
            return self._as_dict(row)

    def get_voice_clone_request(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            row = session.scalar(
                select(VoiceCloneRequest)
                .where(VoiceCloneRequest.user_id == user_id)
                .order_by(VoiceCloneRequest.id.desc())
            )
            return self._as_dict(row) if row else None

    def list_voice_clone_requests(self, status: str = "queued", limit: int = 500) -> List[Dict[str, Any]]:
        with self.session_scope() as session:
            # SVIP 复刻请求优先，其余请求保持提交先后顺序。到期会员不会
            # 占用优先权，避免用历史 SVIP 身份长期插队。
            now = utc_now()
            svip_first = case(
                (
                    and_(
                        Membership.level == "svip",
                        Membership.status == "active",
                        Membership.expires_at.is_not(None),
                        Membership.expires_at > now,
                    ),
                    0,
                ),
                else_=1,
            )
            statement = (
                select(VoiceCloneRequest)
                .outerjoin(Membership, Membership.user_id == VoiceCloneRequest.user_id)
                .order_by(svip_first.asc(), VoiceCloneRequest.created_at.asc(), VoiceCloneRequest.id.asc())
                .limit(limit)
            )
            if status:
                statement = statement.where(VoiceCloneRequest.status == status)
            return [self._as_dict(row) for row in session.scalars(statement).all()]

    def list_voice_clone_requests_for_admin(self, limit: int = 200) -> List[Dict[str, Any]]:
        """后台队列视图：仅返回调度字段，不泄露录音路径或参考文本。"""
        with self.session_scope() as session:
            now = utc_now()
            svip_active = and_(
                Membership.level == "svip",
                Membership.status == "active",
                Membership.expires_at.is_not(None),
                Membership.expires_at > now,
            )
            statement = (
                select(
                    VoiceCloneRequest,
                    Membership.level,
                    Membership.status,
                    Membership.expires_at,
                )
                .outerjoin(Membership, Membership.user_id == VoiceCloneRequest.user_id)
                .order_by(
                    case((svip_active, 0), else_=1).asc(),
                    VoiceCloneRequest.created_at.asc(),
                    VoiceCloneRequest.id.asc(),
                )
                .limit(max(1, min(int(limit), 500)))
            )
            result = []
            for row, level, membership_status, expires_at in session.execute(statement):
                item = self._as_dict(row)
                item.pop("audio_path", None)
                item.pop("reference_text", None)
                item["membership_level"] = level or "normal"
                item["priority"] = "svip" if (
                    level == "svip"
                    and membership_status == "active"
                    and expires_at is not None
                    and expires_at > now
                ) else "standard"
                result.append(item)
            return result

    def count_queued_voice_clone_requests(self) -> int:
        with self.session_scope() as session:
            return int(
                session.scalar(
                    select(func.count()).select_from(VoiceCloneRequest)
                    .where(VoiceCloneRequest.status == "queued")
                )
                or 0
            )

    def earliest_queued_deadline(self) -> Optional[datetime]:
        with self.session_scope() as session:
            return session.scalar(
                select(func.min(VoiceCloneRequest.deadline_at))
                .where(VoiceCloneRequest.status == "queued")
            )

    def update_voice_clone_request(self, request_id: int, **fields: Any) -> None:
        allowed = {
            "status", "speaker_id", "batch_no", "error_message",
            "submitted_at", "completed_at", "audio_path",
        }
        with self.session_scope() as session:
            row = session.get(VoiceCloneRequest, request_id)
            if not row:
                raise KeyError("voice clone request not found")
            for key, value in fields.items():
                if key in allowed:
                    setattr(row, key, value)

    def claim_voice_clone_request_for_training(self, request_id: int) -> bool:
        """原子领取排队申请，避免多个工作进程重复训练同一份录音。"""
        with self.session_scope() as session:
            result = session.execute(
                update(VoiceCloneRequest)
                .where(
                    VoiceCloneRequest.id == int(request_id),
                    VoiceCloneRequest.status == "queued",
                )
                .values(status="training", submitted_at=utc_now())
            )
            return bool(result.rowcount)

    def retry_failed_voice_clone_request(self, request_id: int) -> bool:
        """Requeue one failed request while retaining its assigned prepaid slot."""
        with self.session_scope() as session:
            result = session.execute(
                update(VoiceCloneRequest)
                .where(
                    VoiceCloneRequest.id == int(request_id),
                    VoiceCloneRequest.status == "failed",
                )
                .values(status="queued", error_message="", submitted_at=None, completed_at=None)
            )
            return bool(result.rowcount)

    def add_voice_slots(
        self, speaker_ids: List[str], batch_no: str = "", unit_price_cents: int = 0
    ) -> int:
        """录入采购到的槽位。已存在的 speaker_id 跳过，便于重复执行。"""
        added = 0
        with self.session_scope() as session:
            for speaker_id in speaker_ids:
                speaker_id = (speaker_id or "").strip()
                if not speaker_id:
                    continue
                exists = session.scalar(
                    select(VoiceSlot).where(VoiceSlot.speaker_id == speaker_id)
                )
                if exists:
                    continue
                session.add(VoiceSlot(
                    speaker_id=speaker_id,
                    status="free",
                    batch_no=batch_no,
                    unit_price_cents=unit_price_cents,
                ))
                added += 1
        return added

    def count_free_voice_slots(self) -> int:
        with self.session_scope() as session:
            return int(
                session.scalar(
                    select(func.count()).select_from(VoiceSlot).where(VoiceSlot.status == "free")
                )
                or 0
            )

    def claim_voice_slot(self, user_id: int) -> Optional[Dict[str, Any]]:
        """给用户占一个空闲槽位。

        用户已有槽位时直接复用——预付费槽位含 15 次训练机会，
        重录应该训练回自己那个槽，而不是消耗一个新槽位。
        """
        with self.session_scope() as session:
            owned = session.scalar(
                select(VoiceSlot)
                .where(VoiceSlot.assigned_user_id == user_id, VoiceSlot.status == "assigned")
                .with_for_update()
            )
            if owned:
                return self._as_dict(owned)

            slot = session.scalar(
                select(VoiceSlot)
                .where(VoiceSlot.status == "free")
                .order_by(VoiceSlot.id.asc())
                .with_for_update(skip_locked=True)
            )
            if not slot:
                return None
            slot.status = "assigned"
            slot.assigned_user_id = user_id
            slot.assigned_at = utc_now()
            return self._as_dict(slot)

    def consume_slot_training(self, speaker_id: str) -> int:
        """训练一次，扣减剩余次数，返回剩余值。"""
        with self.session_scope() as session:
            slot = session.scalar(select(VoiceSlot).where(VoiceSlot.speaker_id == speaker_id))
            if not slot:
                return 0
            slot.training_times_left = max(0, slot.training_times_left - 1)
            return slot.training_times_left

    def anonymize_user(self, user_id: int) -> List[str]:
        file_paths: List[str] = []
        with self.session_scope() as session:
            user = session.get(User, user_id)
            if not user:
                raise KeyError("user not found")
            user.display_name = ""
            user.phone = ""
            user.profile_json = "{}"
            user.status = "deleted"
            identities = session.scalars(select(UserIdentity).where(UserIdentity.user_id == user_id)).all()
            for identity in identities:
                identity.external_id = f"deleted-{identity.id}-{user.public_id}"
                identity.metadata_json = "{}"
            children = session.scalars(select(Child).where(Child.user_id == user_id)).all()
            child_names = []
            for child in children:
                child_names.append(child.name)
                child.name = ""
                child.age = ""
                child.gender = ""
                child.profile_json = "{}"
                child.status = "deleted"
            chats = session.scalars(select(ChatSession).where(ChatSession.user_id == user_id)).all()
            for chat in chats:
                file_paths.extend(chat_artifact_paths(chat.session_id))
                session.execute(delete(ChatMessage).where(ChatMessage.chat_session_id == chat.id))
                session.delete(chat)
            tasks = session.scalars(select(BookTask).where(BookTask.user_id == user_id)).all()
            for task in tasks:
                file_paths.extend(task_artifact_paths(task.task_id))
                if task.output_pdf_path:
                    file_paths.append(task.output_pdf_path)
                if task.print_pdf_path:
                    file_paths.append(task.print_pdf_path)
                assets = session.scalars(select(Asset).where(Asset.task_id == task.task_id)).all()
                for asset in assets:
                    file_paths.append(asset.path)
                    session.delete(asset)
                task.input_json = "{}"
                task.checkpoint_json = "{}"
                task.output_pdf_path = ""
                task.print_pdf_path = ""
                task.error_message = ""
                task.status = "user_deleted"
            session.execute(delete(VoicePlaybackSession).where(VoicePlaybackSession.user_id == user_id))
            orders = session.scalars(select(Order).where(Order.user_id == user_id)).all()
            for order in orders:
                order.draft_json = "{}"
                order.metadata_json = "{}"
            membership = session.scalar(select(Membership).where(Membership.user_id == user_id))
            if membership:
                session.delete(membership)
            clones = session.scalars(select(VoiceCloneRequest).where(VoiceCloneRequest.user_id == user_id)).all()
            for clone in clones:
                if clone.audio_path:
                    file_paths.append(clone.audio_path)
                clone.audio_path = ""
                clone.reference_text = ""
                clone.voice_name = ""
                clone.speaker_id = ""
                clone.error_message = ""
                clone.status = "deleted"
        file_paths.extend(user_scoped_artifact_paths(user_id))
        file_paths.extend(remove_legacy_avatar_index_entries(user_id, child_names))
        self.record_audit_event("privacy", "account_anonymized", user_id, "user", str(user_id), {"files_requested": len(file_paths)})
        return list(dict.fromkeys(path for path in file_paths if path))
