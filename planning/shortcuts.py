"""视图层公用工具：统一的领域异常处理与请求解析。"""

from __future__ import annotations

from functools import wraps

from django.db import OperationalError
from django.shortcuts import render

from aiadapter import AiError

from .errors import DomainError, InvalidInput, StorageBusy

SOD_MAX = 86400

BUSY_MARKERS = ("database is locked", "database table is locked", "database is busy")


def render_domain_error(request, exc: DomainError):
    return render(
        request,
        "domain_error.html",
        {"error_code": exc.code, "error_message": exc.message, "error_detail": exc.detail},
        status=exc.http_status,
    )


def render_ai_error(request, exc: AiError):
    """适配器异常按其自身的状态码渲染（处理中/过期 = 409），不落成未捕获 500。"""

    return render(
        request,
        "domain_error.html",
        {"error_code": exc.code, "error_message": exc.message, "error_detail": exc.detail},
        status=exc.http_status,
    )


def handle_domain_errors(view):
    """把领域异常、适配器异常与 SQLite 锁冲突渲染成带状态码的页面，不产生未捕获 500。"""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except DomainError as exc:
            return render_domain_error(request, exc)
        except AiError as exc:
            # 处理中（AI_IN_FLIGHT）、依据变化（AI_STALE_BASIS）、无 Key、预算不足等
            # 都是可预期的结果，按各自状态码返回，不冒充服务器错误。
            return render_ai_error(request, exc)
        except OperationalError as exc:
            text = str(exc).lower()
            if any(marker in text for marker in BUSY_MARKERS):
                return render_domain_error(
                    request,
                    StorageBusy("数据库写入繁忙，本次写入未生效；请刷新后重试。", reason=str(exc)[:120]),
                )
            raise

    return wrapper


def int_field(data, key: str, label: str, *, required: bool = True):
    raw = data.get(key)
    if raw in (None, ""):
        if required:
            raise InvalidInput(f"请填写{label}。")
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise InvalidInput(f"{label}必须是整数。") from None


def hhmm_field(data, key: str, label: str, *, required: bool = True):
    """接受 `HH:MM`、`HH:MM:SS` 或当日整数秒；空值按 required 处理。

    浏览器时间控件在 `step="1"` 时会提交 `HH:MM:SS`，这里必须保留秒精度。
    """

    raw = data.get(key)
    if raw in (None, ""):
        if required:
            raise InvalidInput(f"请填写{label}。")
        return None
    text = str(raw).strip()
    if ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
            raise InvalidInput(f"{label}请使用 HH:MM、HH:MM:SS 或当日秒数。")
        numbers = [int(part) for part in parts]
        while len(numbers) < 3:
            numbers.append(0)
        hour, minute, second = numbers
        if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
            raise InvalidInput(f"{label}请使用 HH:MM、HH:MM:SS 或当日秒数。")
        return hour * 3600 + minute * 60 + second
    try:
        value = int(text)
    except ValueError:
        raise InvalidInput(f"{label}请使用 HH:MM、HH:MM:SS 或当日秒数。") from None
    if not 0 <= value < SOD_MAX:
        raise InvalidInput(f"{label}必须在 0 到 86399 秒之间。")
    return value


def codes_field(data, key: str) -> list[str]:
    raw = data.get(key, "")
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        items = str(raw).replace("，", ",").split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def bool_field(data, key: str) -> bool:
    return str(data.get(key, "")).lower() in {"1", "true", "on", "yes"}
