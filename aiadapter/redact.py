"""脱敏：任何写库、写日志、抛异常的文本都先经过这里。

除了通用密钥形态，还要**按已配置的 Key 原值**做替换——
独立探针用非 `sk-` 前缀的测试 Key 验证回显，通用正则抓不到。
"""

from __future__ import annotations

import re
from typing import Any

#: 常见密钥形态与认证头
_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{6,}"),
    re.compile(r"(?i)\b(api[-_]?key|authorization|token|secret)\b\s*[:=]\s*[\"']?[^\s\"',}]{4,}"),
    re.compile(r"(?i)\"(api[-_]?key|authorization|token|secret)\"\s*:\s*\"[^\"]*\""),
)

REDACTED = "<已脱敏>"
DEFAULT_LIMIT = 2000
#: 短于该长度的字符串不做原值替换，避免误伤普通词
MIN_KEY_LENGTH = 6

#: 由服务端登记需要原值替换的密钥（例如当前配置的 Key），不落盘
_REGISTERED: set[str] = set()


def register_secret(value: Any) -> None:
    """登记一个需要原值替换的密钥；空值或过短值忽略。"""

    text = str(value or "")
    if len(text) >= MIN_KEY_LENGTH:
        _REGISTERED.add(text)


def clear_registered() -> None:
    _REGISTERED.clear()


def redact(text: Any, *, limit: int | None = DEFAULT_LIMIT) -> str:
    """去掉疑似密钥与已登记密钥，并按需截断长度。"""

    if text is None:
        return ""
    value = str(text)
    for secret in _REGISTERED:
        if secret and secret in value:
            value = value.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        value = pattern.sub(REDACTED, value)
    if limit is not None and len(value) > limit:
        value = value[:limit] + f"…（已截断，原长 {len(value)}）"
    return value


def redact_mapping(payload: Any, *, limit: int | None = DEFAULT_LIMIT) -> Any:
    """递归脱敏：字典/列表保持结构，标量按需截断。"""

    if isinstance(payload, dict):
        return {str(key): redact_mapping(value, limit=limit) for key, value in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [redact_mapping(item, limit=limit) for item in payload]
    if payload is None or isinstance(payload, (int, float, bool)):
        return payload
    return redact(payload, limit=limit)


__all__ = [
    "DEFAULT_LIMIT",
    "MIN_KEY_LENGTH",
    "REDACTED",
    "clear_registered",
    "redact",
    "redact_mapping",
    "register_secret",
]
