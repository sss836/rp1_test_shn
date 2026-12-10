"""Password plan A.

Every account: at least eight characters and not composed only of digits. System
administrators (and the seed administrator): at least twelve characters, not only digits.
Every human account whose current password no longer satisfies its rule is asked to
change it at its next successful sign-in.

The backend is authoritative. The same rule is mirrored for user feedback in
``frontend/src/passwordPolicy.ts``.
"""
from __future__ import annotations

PASSWORD_MIN_LENGTH = 8
ADMIN_PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 1024
ADMIN_ROLES = frozenset({"SYSTEM_ADMIN"})
PASSWORD_POLICY_MESSAGE = "密码至少 8 位，且不能全是数字。"
ADMIN_PASSWORD_POLICY_MESSAGE = "密码至少 12 位，且不能全是数字（系统管理员）。"


def min_length_for(role: str | None) -> int:
    return ADMIN_PASSWORD_MIN_LENGTH if role in ADMIN_ROLES else PASSWORD_MIN_LENGTH


def policy_message(role: str | None) -> str:
    return ADMIN_PASSWORD_POLICY_MESSAGE if role in ADMIN_ROLES else PASSWORD_POLICY_MESSAGE


class PasswordPolicyError(ValueError):
    """A new password does not satisfy the password policy for its role."""

    def __init__(self, role: str | None = None) -> None:
        super().__init__(policy_message(role))


def violates_password_policy(password: str, role: str | None = None) -> bool:
    # Length counts Unicode code points. isdecimal() covers ASCII and full-width
    # digits so an IME-entered "１２３４５６７８" is treated as all digits too.
    return len(password) < min_length_for(role) or password.isdecimal()


def require_password_policy(password: str, role: str | None = None) -> None:
    if violates_password_policy(password, role):
        raise PasswordPolicyError(role)
