"""Fair, membership-aware bandwidth scheduling for reader media streams."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Iterator


_WEIGHTS = {"normal": 1, "vip_daily": 4, "vip": 3, "svip": 6}


class ReaderMediaBandwidthScheduler:
    """Share a global media cap among active reader users by membership level."""

    def __init__(self, bytes_per_second: int, chunk_size: int = 128 * 1024):
        self.bytes_per_second = max(1024 * 1024, int(bytes_per_second))
        self.chunk_size = max(16 * 1024, int(chunk_size))
        self._lock = threading.RLock()
        self._active: dict[str, dict[str, int]] = defaultdict(dict)

    @staticmethod
    def _level(value: str) -> str:
        return value if value in _WEIGHTS else "normal"

    def _register(self, user_key: str, level: str) -> tuple[str, str]:
        user_key, level = str(user_key or "anonymous"), self._level(level)
        with self._lock:
            users = self._active[level]
            users[user_key] = users.get(user_key, 0) + 1
        return user_key, level

    def _unregister(self, user_key: str, level: str) -> None:
        with self._lock:
            users = self._active.get(level, {})
            count = users.get(user_key, 0) - 1
            if count > 0:
                users[user_key] = count
            else:
                users.pop(user_key, None)
            if not users:
                self._active.pop(level, None)

    def _delay_for(self, level: str, byte_count: int) -> float:
        with self._lock:
            active_levels = {name: users for name, users in self._active.items() if users}
            total_weight = sum(_WEIGHTS[name] for name in active_levels) or 1
            users_at_level = max(1, len(active_levels.get(level, {})))
            user_rate = self.bytes_per_second * _WEIGHTS[level] / total_weight / users_at_level
        return byte_count / max(1.0, user_rate)

    def stream_file(self, path: str, user_key: str, membership_level: str) -> Iterator[bytes]:
        user_key, level = self._register(user_key, membership_level)
        try:
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(self.chunk_size)
                    if not chunk:
                        break
                    delay = self._delay_for(level, len(chunk))
                    if delay:
                        time.sleep(delay)
                    yield chunk
        finally:
            self._unregister(user_key, level)
