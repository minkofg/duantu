"""账号密码自定义校验器。"""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError


class LetterAndDigitPasswordValidator:
    """要求密码同时包含英文字母和数字（不区分大小写）。"""

    def validate(self, password: str, user=None) -> None:
        has_letter = bool(re.search(r"[A-Za-z]", password))
        has_digit = bool(re.search(r"[0-9]", password))
        if not (has_letter and has_digit):
            raise ValidationError(
                "密码必须同时包含英文字母和数字。",
                code="password_missing_letter_or_digit",
            )

    def get_help_text(self) -> str:
        return "至少 6 位，且必须同时包含英文字母和数字（不区分大小写）。"
