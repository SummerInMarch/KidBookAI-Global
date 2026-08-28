import json
import math
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from config import (
    BOOK_MEMBERSHIP_GRACE_DAYS,
    PRIVACY_BOOK_RETENTION_DAYS_NORMAL,
    PRIVACY_BOOK_RETENTION_DAYS_SVIP,
    PRIVACY_BOOK_RETENTION_DAYS_VIP,
)
from payment.voice_clone_pricing import VOICE_CLONE_PRODUCT_CODE


# 各等级权益。此前小程序把「保存本数」硬编码在接口里，网页端又完全不限制，
# 两边容易走偏，统一收口到这里，网页和小程序共用同一份定义。
DEFAULT_ENTITLEMENTS: Dict[str, Dict[str, Any]] = {
    "normal": {
        "saved_books": True,
        "history_access": True,
        "text_explain": True,      # 普通用户可文字提问并查看文字讲解
        "voice_explain": False,    # 绘本朗读：会员权益
        "voice_qa": False,         # 语音提问（按住说话）：会员权益
        "voice_clone": False,      # 需单独购买的声音复刻能力
        "max_books": 5,
        "book_retention_days": PRIVACY_BOOK_RETENTION_DAYS_NORMAL,
    },
    "vip": {
        "saved_books": True,
        "history_access": True,
        "text_explain": True,
        "voice_explain": True,
        "voice_qa": True,
        "voice_clone": False,
        "max_books": 15,
        "book_retention_days": PRIVACY_BOOK_RETENTION_DAYS_VIP,
    },
    "vip_daily": {
        "saved_books": True,
        "history_access": True,
        "text_explain": True,
        "voice_explain": True,
        "voice_qa": True,
        "voice_clone": False,
        "max_books": 22,
        "book_retention_days": PRIVACY_BOOK_RETENTION_DAYS_VIP,
    },
    "svip": {
        "saved_books": True,
        "history_access": True,
        "text_explain": True,
        "voice_explain": True,
        "voice_qa": True,
        "voice_clone": False,
        "max_books": 30,
        "book_retention_days": PRIVACY_BOOK_RETENTION_DAYS_SVIP,
    },
}

# 布尔型权益，require() 只对这些做校验；数值型（额度）用 get_limit 取
_BOOLEAN_CAPABILITIES = {
    "saved_books", "history_access", "text_explain",
    "voice_explain", "voice_qa", "voice_clone",
}

VOICE_TRIAL_LIMIT = 3
VOICE_CHARS_PER_MINUTE = 240
VOICE_USAGE_TYPES = ("voice_qa", "voice_playback")

# 语音额度统一按秒保存。SVIP 是 VIP 的四倍；每天和每月两道额度都要同时满足。
VOICE_QUOTAS: Dict[str, Dict[str, Dict[str, int]]] = {
    "vip": {
        "daily": {"voice_qa": 15 * 60, "voice_playback": 30 * 60},
        "monthly": {"voice_qa": 400 * 60, "voice_playback": 800 * 60},
    },
    "vip_daily": {
        "daily": {"voice_qa": 15 * 60 * 3 // 2, "voice_playback": 30 * 60 * 3 // 2},
        "monthly": {"voice_qa": 400 * 60 * 3 // 2, "voice_playback": 800 * 60 * 3 // 2},
    },
    "svip": {
        "daily": {"voice_qa": 60 * 60, "voice_playback": 120 * 60},
        "monthly": {"voice_qa": 1600 * 60, "voice_playback": 3200 * 60},
    },
}
VIP_LEVELS = {"vip", "vip_daily", "svip"}
VOICE_LOCAL_TZ = timezone(timedelta(hours=8))
_VOICE_TRIAL_KEYS = {
    "voice_explain": "voice_explain_trials_used",
    "voice_qa": "voice_qa_trials_used",
}


def is_vip_level(level: str) -> bool:
    return str(level or "normal") in VIP_LEVELS


class EntitlementService:
    """会员权益校验入口。等级由 db.get_membership 给出，已过期的会返回 normal。"""

    def __init__(self, db):
        self.db = db

    def get_for_user(self, user_id: int) -> Dict[str, Any]:
        membership = self.db.get_membership(user_id)
        # get_membership 已把过期会员降为 normal，这里直接用
        level = membership.get("level", "normal")
        entitlements = deepcopy(DEFAULT_ENTITLEMENTS.get(level, DEFAULT_ENTITLEMENTS["normal"]))
        # 旧数据中可能保存了注册时的 false 权益。它们不能覆盖套餐本身的
        # 标准权益，否则会出现“会员页显示 VIP、语音却被锁定”的矛盾状态。
        # 自定义 true 仍可用于运营补偿/内测白名单，非布尔额度也仍允许覆盖。
        for key, value in (membership.get("entitlements", {}) or {}).items():
            if isinstance(value, bool) and value is False and entitlements.get(key) is True:
                continue
            entitlements[key] = value
        # 槽位属于一次性加购资产；但实际使用必须仍处在有效 VIP/SVIP 期内。
        entitlements["voice_clone"] = bool(
            level in {"vip", "svip"}
            and self.db.has_paid_product(user_id, VOICE_CLONE_PRODUCT_CODE)
        )
        return {
            "level": level,
            "raw_level": membership.get("raw_level", level),
            "expired": membership.get("expired", False),
            "expires_at": membership.get("expires_at"),
            "status": membership.get("status", "active"),
            "entitlements": entitlements,
        }

    def has(self, user_id: int, capability: str) -> bool:
        current = self.get_for_user(user_id)
        if current["status"] != "active":
            return False
        return bool(current["entitlements"].get(capability, False))

    def require(self, user_id: int, capability: str) -> None:
        if not self.has(user_id, capability):
            raise PermissionError("当前会员等级不包含此权益，请开通或升级会员")

    def get_limit(self, user_id: int, name: str, default: int = 0) -> int:
        current = self.get_for_user(user_id)
        value = current["entitlements"].get(name, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def get_book_retention_policy(self, user_id: int, now: datetime | None = None) -> Dict[str, Any]:
        """Return the book-count policy without extending expired member capabilities.

        Membership capabilities use :meth:`get_for_user` and stop at expiry.
        Only the saved-book quota keeps the former membership allowance for the
        configured post-expiry grace period.
        """
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        membership = self.db.get_membership(user_id)
        raw_level = str(membership.get("raw_level") or "normal")
        expires_at = membership.get("expires_at")
        active_level = str(membership.get("level") or "normal")

        def quota_for(level: str) -> int:
            entitlements = deepcopy(DEFAULT_ENTITLEMENTS.get(level, DEFAULT_ENTITLEMENTS["normal"]))
            for key, value in (membership.get("entitlements") or {}).items():
                if key == "max_books":
                    entitlements[key] = value
            try:
                return max(1, int(entitlements.get("max_books", 5)))
            except (TypeError, ValueError):
                return 5

        if active_level != "normal":
            return {
                "max_books": quota_for(active_level), "source_level": active_level,
                "phase": "member", "expires_at": expires_at, "grace_ends_at": None,
            }
        if (
            raw_level in VIP_LEVELS
            and membership.get("expired")
            and expires_at is not None
            and now <= expires_at + timedelta(days=BOOK_MEMBERSHIP_GRACE_DAYS)
        ):
            return {
                "max_books": quota_for(raw_level), "source_level": raw_level,
                "phase": "grace", "expires_at": expires_at,
                "grace_ends_at": expires_at + timedelta(days=BOOK_MEMBERSHIP_GRACE_DAYS),
            }
        return {
            "max_books": quota_for("normal"), "source_level": "normal",
            "phase": "normal", "expires_at": expires_at, "grace_ends_at": None,
        }

    def get_voice_access(self, user_id: int, capability: str) -> Dict[str, Any]:
        """返回语音权限；普通用户不提供朗读或语音提问体验。"""
        if capability not in _VOICE_TRIAL_KEYS:
            raise ValueError(f"不支持的语音权益：{capability}")
        if self.has(user_id, capability):
            return {"allowed": True, "is_trial": False, "remaining": None}

        return {
            "allowed": False,
            "is_trial": False,
            "remaining": 0,
        }

    @staticmethod
    def voice_seconds_for_text(text: str) -> int:
        """按正常语速估算一段中文语音需要的秒数，最少计 1 秒。"""
        compact = "".join(str(text or "").split())
        if not compact:
            return 1
        return max(1, int(math.ceil(len(compact) * 60 / VOICE_CHARS_PER_MINUTE)))

    def get_voice_quota(self, user_id: int) -> Dict[str, Any]:
        """返回当前会员的每日/月度语音额度与剩余量。"""
        current = self.get_for_user(user_id)
        level = current.get("level", "normal")
        limits = VOICE_QUOTAS.get(level)
        result: Dict[str, Any] = {
            "enabled": bool(limits),
            "level": level,
            "chars_per_minute": VOICE_CHARS_PER_MINUTE,
            "voice_qa": {},
            "voice_playback": {},
        }
        if not limits:
            return result

        profile = self._get_profile(user_id)
        daily_period, monthly_period = self._voice_periods()
        usage = profile.get("voice_usage") or {}
        daily = usage.get("daily") if isinstance(usage, dict) else {}
        monthly = usage.get("monthly") if isinstance(usage, dict) else {}
        daily = daily if isinstance(daily, dict) and daily.get("period") == daily_period else {}
        monthly = monthly if isinstance(monthly, dict) and monthly.get("period") == monthly_period else {}
        bonus_daily = self._voice_bonus_seconds(profile, "daily")
        bonus_monthly = self._voice_bonus_seconds(profile, "monthly")

        for usage_type in VOICE_USAGE_TYPES:
            daily_limit = limits["daily"][usage_type] + bonus_daily.get(usage_type, 0)
            monthly_limit = limits["monthly"][usage_type] + bonus_monthly.get(usage_type, 0)
            daily_used = self._safe_seconds(daily.get(f"{usage_type}_seconds", 0))
            monthly_used = self._safe_seconds(monthly.get(f"{usage_type}_seconds", 0))
            result[usage_type] = {
                "daily_limit_seconds": daily_limit,
                "daily_used_seconds": min(daily_used, daily_limit),
                "daily_remaining_seconds": max(0, daily_limit - daily_used),
                "monthly_limit_seconds": monthly_limit,
                "monthly_used_seconds": min(monthly_used, monthly_limit),
                "monthly_remaining_seconds": max(0, monthly_limit - monthly_used),
            }
        return result

    def check_voice_seconds(self, user_id: int, usage_type: str, seconds: int) -> Dict[str, Any]:
        """检查本次语音消耗是否同时满足每日和每月额度。"""
        self._validate_voice_usage_type(usage_type)
        seconds = max(0, int(math.ceil(float(seconds or 0))))
        quota = self.get_voice_quota(user_id)
        if not quota["enabled"]:
            return {"allowed": True, "seconds": seconds, "reason": "not_limited", "quota": quota}
        item = quota[usage_type]
        daily_allowed = seconds <= item["daily_remaining_seconds"]
        monthly_allowed = seconds <= item["monthly_remaining_seconds"]
        return {
            "allowed": daily_allowed and monthly_allowed,
            "seconds": seconds,
            "reason": "daily" if not daily_allowed else ("monthly" if not monthly_allowed else ""),
            "quota": quota,
        }

    def consume_voice_seconds(self, user_id: int, usage_type: str, seconds: int) -> Dict[str, Any]:
        """成功完成一次语音服务后，原子地累计每日和每月秒数。"""
        self._validate_voice_usage_type(usage_type)
        seconds = max(0, int(math.ceil(float(seconds or 0))))
        current = self.get_for_user(user_id)
        quota_snapshot = self.get_voice_quota(user_id)
        if not quota_snapshot["enabled"] or seconds == 0:
            return {"allowed": True, "seconds": seconds, "quota": self.get_voice_quota(user_id)}

        from core.datastore import User

        daily_period, monthly_period = self._voice_periods()
        failure_reason = ""
        with self.db.session_scope() as session:
            row = session.get(User, int(user_id))
            if not row:
                raise KeyError("user not found")
            profile = self._profile_from_row(row)
            usage = profile.get("voice_usage")
            if not isinstance(usage, dict):
                usage = {}
            daily = usage.get("daily")
            if not isinstance(daily, dict) or daily.get("period") != daily_period:
                daily = {"period": daily_period}
            monthly = usage.get("monthly")
            if not isinstance(monthly, dict) or monthly.get("period") != monthly_period:
                monthly = {"period": monthly_period}

            daily_used = self._safe_seconds(daily.get(f"{usage_type}_seconds", 0))
            monthly_used = self._safe_seconds(monthly.get(f"{usage_type}_seconds", 0))
            quota_item = quota_snapshot[usage_type]
            if daily_used + seconds > quota_item["daily_limit_seconds"]:
                failure_reason = "daily"
            elif monthly_used + seconds > quota_item["monthly_limit_seconds"]:
                failure_reason = "monthly"
            else:
                daily[f"{usage_type}_seconds"] = daily_used + seconds
                monthly[f"{usage_type}_seconds"] = monthly_used + seconds
                usage["daily"] = daily
                usage["monthly"] = monthly
                profile["voice_usage"] = usage
                row.profile_json = json.dumps(profile, ensure_ascii=False)

        if failure_reason:
            return {"allowed": False, "reason": failure_reason, "seconds": seconds, "quota": self.get_voice_quota(user_id)}

        return {"allowed": True, "seconds": seconds, "quota": self.get_voice_quota(user_id)}

    def _get_profile(self, user_id: int) -> Dict[str, Any]:
        user = self.db.get_user(user_id) or {}
        profile = user.get("profile") or {}
        return profile if isinstance(profile, dict) else {}

    @staticmethod
    def _voice_bonus_seconds(profile: Dict[str, Any], period: str) -> Dict[str, int]:
        totals = {usage_type: 0 for usage_type in VOICE_USAGE_TYPES}
        packs = profile.get("voice_quota_packs") or []
        if not isinstance(packs, list):
            return totals
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for pack in packs:
            if not isinstance(pack, dict):
                continue
            try:
                expires_at = datetime.fromisoformat(str(pack.get("expires_at", "")))
            except (TypeError, ValueError):
                continue
            if expires_at <= now:
                continue
            for usage_type in VOICE_USAGE_TYPES:
                key = f"{usage_type}_{period}_seconds"
                try:
                    totals[usage_type] += max(0, int(pack.get(key, 0) or 0))
                except (TypeError, ValueError):
                    continue
        return totals

    @staticmethod
    def _profile_from_row(row) -> Dict[str, Any]:
        try:
            profile = json.loads(row.profile_json or "{}")
        except (TypeError, ValueError):
            profile = {}
        return profile if isinstance(profile, dict) else {}

    @staticmethod
    def _safe_seconds(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _voice_periods() -> tuple[str, str]:
        now = datetime.now(VOICE_LOCAL_TZ)
        return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")

    @staticmethod
    def _validate_voice_usage_type(usage_type: str) -> None:
        if usage_type not in VOICE_USAGE_TYPES:
            raise ValueError(f"不支持的语音额度类型：{usage_type}")

    def consume_voice_trial(self, user_id: int, capability: str) -> Dict[str, Any]:
        """在一次真实语音服务成功后扣除体验次数。"""
        if capability not in _VOICE_TRIAL_KEYS:
            raise ValueError(f"不支持的语音权益：{capability}")
        if self.has(user_id, capability):
            return {"allowed": True, "is_trial": False, "remaining": None}

        from core.datastore import User

        key = _VOICE_TRIAL_KEYS[capability]
        with self.db.session_scope() as session:
            row = session.get(User, int(user_id))
            if not row:
                raise KeyError("user not found")
            try:
                profile = json.loads(row.profile_json or "{}")
            except (TypeError, ValueError):
                profile = {}
            if not isinstance(profile, dict):
                profile = {}

            try:
                used = max(0, int(profile.get(key, 0) or 0))
            except (TypeError, ValueError):
                used = 0
            if used >= VOICE_TRIAL_LIMIT:
                return {"allowed": False, "is_trial": True, "remaining": 0}
            profile[key] = used + 1
            row.profile_json = json.dumps(profile, ensure_ascii=False)
            return {
                "allowed": True,
                "is_trial": True,
                "remaining": VOICE_TRIAL_LIMIT - used - 1,
            }

    def _get_voice_trials_used(self, user_id: int, capability: str) -> int:
        user = self.db.get_user(user_id) or {}
        profile = user.get("profile") or {}
        if not isinstance(profile, dict):
            profile = {}
        try:
            return max(0, int(profile.get(_VOICE_TRIAL_KEYS[capability], 0) or 0))
        except (TypeError, ValueError):
            return 0
