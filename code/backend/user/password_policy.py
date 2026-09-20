"""Shared password rules for user account creation and password changes."""

import re


PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 20
PASSWORD_POLICY_MESSAGE = "密码须为 8 至 20 位，且至少包含字母、数字、特殊字符中的两种"


def password_meets_policy(password: str) -> bool:
    """Require the configured length and at least two character categories."""
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        return False
    categories = (
        bool(re.search(r"[A-Za-z]", password)),
        bool(re.search(r"[0-9]", password)),
        bool(re.search(r"[^A-Za-z0-9]", password)),
    )
    return sum(categories) >= 2
