"""腾讯云短信验证码。验证码只以哈希形式短暂保存于 Redis。"""

import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone

try:
    from redis import Redis
except ImportError:  # 短信功能未配置时不应阻断整个网站启动。
    Redis = None

from config import (
    REDIS_URL,
    SECRET_KEY,
    TENCENT_SMS_REGION,
    TENCENT_SMS_SDK_APP_ID,
    TENCENT_SMS_SECRET_ID,
    TENCENT_SMS_SECRET_KEY,
    TENCENT_SMS_SIGN_NAME,
    TENCENT_SMS_TEMPLATE_ID,
    MOCK_SMS,
    SMS_CODE_TTL_SECONDS,
    SMS_RESEND_INTERVAL_SECONDS,
    SMS_DAILY_SEND_LIMIT,
)


class SmsError(RuntimeError):
    pass


class PhoneVerificationService:
    CODE_TTL_SECONDS = SMS_CODE_TTL_SECONDS
    RESEND_INTERVAL_SECONDS = SMS_RESEND_INTERVAL_SECONDS
    DAILY_SEND_LIMIT = SMS_DAILY_SEND_LIMIT
    MAX_ATTEMPTS = 5

    def __init__(self):
        self.redis = None
        self._mock_codes = {}
        if not MOCK_SMS and Redis is not None:
            self.redis = Redis.from_url(
                REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=1,
                socket_timeout=1,
            )

    def _require_redis(self) -> None:
        if self.redis is None:
            raise SmsError("短信验证依赖未安装，请先安装项目 requirements 后再启用手机号功能")

    @staticmethod
    def _phone_key(phone: str) -> str:
        return hashlib.sha256(phone.encode("utf-8")).hexdigest()

    @staticmethod
    def _code_hash(phone: str, purpose: str, code: str) -> str:
        return hmac.new(
            SECRET_KEY.encode("utf-8"),
            f"{phone}:{purpose}:{code}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _daily_limit_key(phone_key: str) -> tuple[str, int]:
        """Return a China-time calendar-day key and its expiry in seconds."""
        china_time = datetime.now(timezone(timedelta(hours=8)))
        next_day = (china_time + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        ttl = max(1, int((next_day - china_time).total_seconds()))
        return f"sms:day:phone:{china_time:%Y%m%d}:{phone_key}", ttl

    @staticmethod
    def _configured() -> bool:
        return all((
            TENCENT_SMS_SECRET_ID,
            TENCENT_SMS_SECRET_KEY,
            TENCENT_SMS_SDK_APP_ID,
            TENCENT_SMS_SIGN_NAME,
            TENCENT_SMS_TEMPLATE_ID,
        ))

    def send_code(self, phone: str, purpose: str, client_ip: str) -> None:
        if MOCK_SMS:
            # Local tests exercise the full verification path without sending
            # a code or exposing it in responses/logs.
            code = f"{secrets.randbelow(1_000_000):06d}"
            key = self._phone_key(phone)
            self._mock_codes[(purpose, key)] = (
                self._code_hash(phone, purpose, code), time.monotonic() + self.CODE_TTL_SECONDS, 0
            )
            return
        if not self._configured():
            raise SmsError("短信验证暂未配置，请先使用账号密码登录")
        self._require_redis()
        key = self._phone_key(phone)
        try:
            cooldown_key = f"sms:cooldown:{key}"
            if not self.redis.set(cooldown_key, "1", nx=True, ex=self.RESEND_INTERVAL_SECONDS):
                raise SmsError(f"验证码发送过于频繁，请 {self.RESEND_INTERVAL_SECONDS} 秒后再试")
            daily_key, daily_ttl = self._daily_limit_key(key)
            if int(self.redis.get(daily_key) or 0) >= self.DAILY_SEND_LIMIT:
                self.redis.delete(cooldown_key)
                raise SmsError("该手机号今日验证码发送次数已达上限，请明天再试")
        except SmsError:
            raise
        except Exception as exc:
            raise SmsError("验证码服务暂不可用，请稍后再试") from exc

        code = f"{secrets.randbelow(1_000_000):06d}"
        try:
            from tencentcloud.common import credential
            from tencentcloud.common.profile.client_profile import ClientProfile
            from tencentcloud.sms.v20210111 import sms_client, models

            client = sms_client.SmsClient(
                credential.Credential(TENCENT_SMS_SECRET_ID, TENCENT_SMS_SECRET_KEY),
                TENCENT_SMS_REGION,
                ClientProfile(),
            )
            request = models.SendSmsRequest()
            request.PhoneNumberSet = [f"+86{phone}"]
            request.SmsSdkAppId = TENCENT_SMS_SDK_APP_ID
            request.SignName = TENCENT_SMS_SIGN_NAME
            request.TemplateId = TENCENT_SMS_TEMPLATE_ID
            request.TemplateParamSet = [code, str(self.CODE_TTL_SECONDS // 60)]
            response = client.SendSms(request)
            status = response.SendStatusSet[0]
            if status.Code != "Ok":
                raise SmsError("短信发送失败，请稍后再试")
            daily_count = self.redis.incr(daily_key)
            if daily_count == 1:
                self.redis.expire(daily_key, daily_ttl)
            self.redis.setex(
                f"sms:code:{purpose}:{key}",
                self.CODE_TTL_SECONDS,
                self._code_hash(phone, purpose, code),
            )
        except SmsError:
            self.redis.delete(f"sms:cooldown:{key}")
            raise
        except Exception as exc:
            self.redis.delete(f"sms:cooldown:{key}")
            raise SmsError("短信发送失败，请稍后再试") from exc

    def verify_code(self, phone: str, purpose: str, code: str) -> bool:
        if MOCK_SMS:
            key = self._phone_key(phone)
            record = self._mock_codes.get((purpose, key))
            if not record:
                return False
            expected, expires_at, attempts = record
            if time.monotonic() >= expires_at or attempts >= self.MAX_ATTEMPTS:
                self._mock_codes.pop((purpose, key), None)
                return False
            if not hmac.compare_digest(expected, self._code_hash(phone, purpose, code)):
                self._mock_codes[(purpose, key)] = (expected, expires_at, attempts + 1)
                return False
            self._mock_codes.pop((purpose, key), None)
            return True
        if self.redis is None:
            return False
        key = self._phone_key(phone)
        code_key = f"sms:code:{purpose}:{key}"
        try:
            stored = self.redis.get(code_key)
            if not stored or not hmac.compare_digest(stored, self._code_hash(phone, purpose, code)):
                attempts = self.redis.incr(f"sms:attempts:{purpose}:{key}")
                self.redis.expire(f"sms:attempts:{purpose}:{key}", self.CODE_TTL_SECONDS)
                if attempts >= self.MAX_ATTEMPTS:
                    self.redis.delete(code_key)
                return False
            self.redis.delete(code_key, f"sms:attempts:{purpose}:{key}")
            return True
        except Exception:
            return False
