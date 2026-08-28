"""Timezone-safe helpers for the legacy naive-UTC database schema.

The database stores UTC values without ``tzinfo`` for backwards compatibility.
Keeping that conversion in one place avoids deprecated ``datetime.utcnow`` calls
without silently mixing local time and UTC.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


CHINA_TIMEZONE = ZoneInfo("Asia/Shanghai")


def utc_now() -> datetime:
    """Return the current UTC time as a naive datetime for existing columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def format_china_datetime(value, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Format legacy naive-UTC timestamps for Beijing-time administrative screens."""
    if not value:
        return "-"
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(CHINA_TIMEZONE).strftime(fmt)
