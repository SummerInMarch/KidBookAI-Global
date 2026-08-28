"""Resend 邮箱验证码服务；验证码仅以哈希形式短暂保存在 Redis。"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import requests
from redis import Redis


class EmailError(RuntimeError):
    pass


class EmailVerificationService:
    """Send and verify one-time email codes with Redis-backed rate limits."""
    max_attempts = 5

    def __init__(self):
        self.redis = Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
        self.secret = os.environ.get("FLASK_SECRET_KEY", "")
        self.api_key = os.environ.get("RESEND_API_KEY", "")
        self.sender = os.environ.get("EMAIL_FROM", "")
        self.reply_to = os.environ.get("EMAIL_REPLY_TO", "")
        self.ttl = max(300, int(os.environ.get("EMAIL_CODE_TTL_SECONDS", "600")))
        self.cooldown = max(30, int(os.environ.get("EMAIL_RESEND_INTERVAL_SECONDS", "60")))
        self.daily_limit = max(1, int(os.environ.get("EMAIL_DAILY_SEND_LIMIT", "10")))

    def _key(self, email):
        return hashlib.sha256(email.casefold().encode("utf-8")).hexdigest()

    def _digest(self, email, purpose, code):
        return hmac.new(self.secret.encode("utf-8"), f"{email.casefold()}:{purpose}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()

    def send_code(self, email, purpose):
        if not self.api_key or not self.sender or not self.secret:
            raise EmailError("邮件服务尚未配置")
        key = self._key(email)
        cooldown_key = f"email:cooldown:{purpose}:{key}"
        now = datetime.now(timezone.utc)
        daily_key = f"email:day:{now:%Y%m%d}:{key}"
        try:
            if not self.redis.set(cooldown_key, "1", nx=True, ex=self.cooldown):
                raise EmailError(f"验证码发送过于频繁，请 {self.cooldown} 秒后再试")
            if int(self.redis.get(daily_key) or 0) >= self.daily_limit:
                self.redis.delete(cooldown_key)
                raise EmailError("该邮箱今日验证码发送次数已达上限")
            code = f"{secrets.randbelow(1_000_000):06d}"
            payload = {"from": self.sender, "to": [email], "subject": "Your KidBookAI verification code", "text": f"Your verification code is {code}. It expires in {self.ttl // 60} minutes."}
            if self.reply_to:
                payload["reply_to"] = self.reply_to
            response = requests.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {self.api_key}"}, json=payload, timeout=10)
            if response.status_code >= 300:
                raise EmailError("验证码发送失败，请稍后再试")
            self.redis.incr(daily_key)
            next_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            self.redis.expire(daily_key, max(1, int((next_day - now).total_seconds())))
            self.redis.setex(f"email:code:{purpose}:{key}", self.ttl, self._digest(email, purpose, code))
        except EmailError:
            raise
        except Exception as exc:
            self.redis.delete(cooldown_key)
            raise EmailError("验证码服务暂不可用，请稍后再试") from exc

    def verify_code(self, email, purpose, code):
        key = self._key(email)
        code_key = f"email:code:{purpose}:{key}"
        try:
            expected = self.redis.get(code_key)
            if not expected or not hmac.compare_digest(expected, self._digest(email, purpose, code)):
                attempts_key = f"email:attempts:{purpose}:{key}"
                if self.redis.incr(attempts_key) >= self.max_attempts:
                    self.redis.delete(code_key)
                self.redis.expire(attempts_key, self.ttl)
                return False
            self.redis.delete(code_key, f"email:attempts:{purpose}:{key}")
            return True
        except Exception:
            return False
