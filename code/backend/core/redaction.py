"""Small, dependency-free redaction helpers for application diagnostics.

Diagnostics should make a local failure actionable without copying credentials or
children's media locations into terminals, CI artifacts, or centralised logs.
This module deliberately favours a false positive over emitting a secret.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional


_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_SECRET_VALUE_RE = re.compile(
    r"(?ix)(\b(?:authorization|token|api[_-]?key|secret|password|"
    r"access[_-]?token|refresh[_-]?token|sign(?:ature)?|credential)\b"
    r"\s*[:=]\s*[\"']?)([^\s,;\}\]\"']+)",
)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_WINDOWS_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>]*")
_SENSITIVE_RELATIVE_PATH_RE = re.compile(
    r"(?i)\b(?:chat_uploads|web_uploads|voice_clones?|tts|avatars?|"
    r"child_photos?|uploads?)[\\/][^\s\"'<>]*"
)


def redact_text(value: Any, *, limit: int = 4000) -> str:
    """Return a log-safe, bounded representation of ``value``.

    Do not use this as a persistence transform: it intentionally loses data.
    It is only for error/log/test output where retaining private content is not
    a product requirement.
    """
    text = str(value or "")
    text = _BEARER_RE.sub("Bearer <redacted>", text)
    text = _SECRET_VALUE_RE.sub(r"\1<redacted>", text)
    text = _PHONE_RE.sub("<phone-redacted>", text)
    text = _WINDOWS_PATH_RE.sub("<path-redacted>", text)
    text = _SENSITIVE_RELATIVE_PATH_RE.sub("<media-path-redacted>", text)
    if len(text) > limit:
        return text[:limit] + "…[truncated]"
    return text


def redact_exception(exc: BaseException) -> str:
    """Expose only a stable exception class to callers and audit logs."""
    return type(exc).__name__


class RedactingFormatter(logging.Formatter):
    """Wrap another formatter and scrub its final rendered text.

    Formatting the final message also covers third-party loggers and traceback
    text, which are otherwise easy to overlook when adding a new integration.
    """

    def __init__(self, inner: Optional[logging.Formatter] = None):
        super().__init__()
        self.inner = inner or logging.Formatter("%(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(self.inner.format(record))
