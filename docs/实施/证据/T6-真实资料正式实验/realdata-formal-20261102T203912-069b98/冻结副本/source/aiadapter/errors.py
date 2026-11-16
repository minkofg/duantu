"""适配器错误分类。

每一类都对应页面与脚本里可识别的结果，便于「超时/失败/非法/预算」分别留痕。
"""

from __future__ import annotations


class AiError(Exception):
    code = "AI_ERROR"
    http_status = 502

    def __init__(self, message: str, **detail) -> None:
        super().__init__(message)
        self.message = str(message)
        self.detail = dict(detail)
        # 允许子类语义通过 code 覆盖（例如 MUST_VISIT_MISSING、EMPTY_ORDER）
        explicit = self.detail.pop("code", "")
        if explicit:
            self.code = str(explicit)

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class NoKeyError(AiError):
    """未配置系统专用 Key：不联网，业务降级。"""

    code = "AI_NO_KEY"
    http_status = 409


class LiveDisabledError(AiError):
    """实时调用被禁用（例如价格未配置或预算不足）。"""

    code = "AI_LIVE_DISABLED"
    http_status = 409


class AiInputTooLarge(AiError):
    """输入超过保守字节上界：拒绝发送，不产生费用。"""

    code = "AI_INPUT_TOO_LARGE"
    http_status = 422


class AiIncomplete(AiError):
    """模型未正常结束（截断/中断）：不视为完整候选。"""

    code = "AI_INCOMPLETE"
    http_status = 502


class AiInFlight(AiError):
    """同一请求标识正在处理中：不再调用模型。"""

    code = "AI_IN_FLIGHT"
    http_status = 409


class AiStaleBasis(AiError):
    """调用期间依赖（条件/事实/资料）发生变化：拒绝产出当前有效结果。"""

    code = "AI_STALE_BASIS"
    http_status = 409


class AiTimeout(AiError):
    code = "AI_TIMEOUT"
    http_status = 504


class AiHttpError(AiError):
    code = "AI_HTTP_ERROR"
    http_status = 502


class AiParseError(AiError):
    code = "AI_PARSE_ERROR"
    http_status = 502


class AiSchemaError(AiError):
    code = "AI_SCHEMA_ERROR"
    http_status = 422


class BudgetExhausted(AiError):
    code = "AI_BUDGET_EXHAUSTED"
    http_status = 409


__all__ = [
    "AiError",
    "AiHttpError",
    "AiInFlight",
    "AiIncomplete",
    "AiInputTooLarge",
    "AiParseError",
    "AiSchemaError",
    "AiStaleBasis",
    "AiTimeout",
    "BudgetExhausted",
    "LiveDisabledError",
    "NoKeyError",
]
