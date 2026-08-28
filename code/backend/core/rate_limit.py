"""Small dependency-light request limiter for costly and sensitive APIs.

Production workers share counters through Redis.  A process-local bounded
fallback is intentional: losing Redis must not silently turn off protection
for registration, SMS, generation, or speech endpoints.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Dict, Tuple

from config import RATE_LIMIT_ENABLED, REDIS_URL


@dataclass(frozen=True)
class LimitResult:
    allowed: bool
    remaining: int
    retry_after: int


class RequestRateLimiter:
    def __init__(self, redis_url: str = REDIS_URL, enabled: bool = RATE_LIMIT_ENABLED):
        self.redis_url = redis_url
        self.enabled = enabled
        self._lock = threading.Lock()
        self._memory: Dict[str, Tuple[int, float]] = {}
        self._redis = None
        self._redis_retry_at = 0.0

    def check(self, scope: str, identifier: str, limit: int, window_seconds: int) -> LimitResult:
        """Consume one request and return the current decision.

        `scope` is controlled by the server and `identifier` must be a stable
        non-secret label such as an authenticated user id or client IP.
        """
        if not self.enabled:
            return LimitResult(True, max(0, limit - 1), 0)
        safe_scope = "".join(ch for ch in str(scope) if ch.isalnum() or ch in "_-.")[:80]
        safe_identifier = "".join(ch for ch in str(identifier) if ch.isalnum() or ch in "._:-")[:160]
        key = f"kidbook:rate:{safe_scope}:{safe_identifier or 'anonymous'}"
        try:
            return self._check_redis(key, limit, window_seconds)
        except Exception:
            return self._check_memory(key, limit, window_seconds)

    def _redis_connection(self):
        now = time.monotonic()
        if self._redis is not None:
            return self._redis
        if now < self._redis_retry_at:
            raise RuntimeError("Redis limiter temporarily unavailable")
        try:
            from redis import Redis

            self._redis = Redis.from_url(self.redis_url, socket_connect_timeout=1, socket_timeout=1)
            self._redis.ping()
            return self._redis
        except Exception:
            self._redis = None
            self._redis_retry_at = now + 30
            raise

    def _check_redis(self, key: str, limit: int, window_seconds: int) -> LimitResult:
        redis = self._redis_connection()
        count = int(redis.incr(key))
        if count == 1:
            redis.expire(key, window_seconds)
        ttl = int(redis.ttl(key))
        retry_after = max(1, ttl if ttl > 0 else window_seconds)
        return LimitResult(
            allowed=count <= limit,
            remaining=max(0, limit - count),
            retry_after=retry_after if count > limit else 0,
        )

    def _check_memory(self, key: str, limit: int, window_seconds: int) -> LimitResult:
        now = time.monotonic()
        with self._lock:
            # Bound the fallback cache even under an IP scan.
            if len(self._memory) > 10_000:
                self._memory = {k: v for k, v in self._memory.items() if v[1] > now}
            count, expires_at = self._memory.get(key, (0, now + window_seconds))
            if expires_at <= now:
                count, expires_at = 0, now + window_seconds
            count += 1
            self._memory[key] = (count, expires_at)
        retry_after = max(1, int(expires_at - now))
        return LimitResult(
            allowed=count <= limit,
            remaining=max(0, limit - count),
            retry_after=retry_after if count > limit else 0,
        )

