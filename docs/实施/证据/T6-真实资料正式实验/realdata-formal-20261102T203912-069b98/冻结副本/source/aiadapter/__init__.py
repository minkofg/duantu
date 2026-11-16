"""DeepSeek 系统内适配器（纯 Python，无 Django）。

用法：

    from aiadapter import load_config, DeepSeekClient, MockTransport, MockResponse

    config = load_config()
    client = DeepSeekClient(config, MockTransport([MockResponse(body={...})]))
    result = client.chat(stage="clarify", user_text="周六带爸妈，别太赶")

无 Key 时 `chat` 直接返回 `AI_NO_KEY`，**不发起任何网络请求**。
测试用的 mock 传输由服务端显式注入，不能由请求字段切换。
"""

from __future__ import annotations

from .client import (
    ChatResult,
    ClientResult,
    DeepSeekClient,
    Usage,
    parse_chat_body,
    parse_content_json,
    parse_usage,
)
from .config import AiConfig, ConfigError, OFFICIAL_BASE_URL, OFFICIAL_HOST, PriceTable, load_config
from .errors import (
    AiError,
    AiHttpError,
    AiInFlight,
    AiIncomplete,
    AiInputTooLarge,
    AiParseError,
    AiSchemaError,
    AiStaleBasis,
    AiTimeout,
    BudgetExhausted,
    LiveDisabledError,
    NoKeyError,
)
from .prompts import PROMPT_VERSION, SYSTEM_PROMPTS, build_messages
from .redact import clear_registered, redact, redact_mapping, register_secret
from .schema import (
    CandidateOrder,
    ConditionPatch,
    Suggestion,
    parse_candidate_order,
    parse_condition_patch,
    parse_suggestion,
)
from .transport import HttpTransport, MockResponse, MockTransport, RawCall, SOURCE_LIVE, SOURCE_MOCK

__all__ = [
    "AiConfig",
    "AiError",
    "AiHttpError",
    "AiInFlight",
    "AiIncomplete",
    "AiInputTooLarge",
    "AiParseError",
    "AiSchemaError",
    "AiStaleBasis",
    "AiSchemaError",
    "AiTimeout",
    "BudgetExhausted",
    "CandidateOrder",
    "ChatResult",
    "ClientResult",
    "ConditionPatch",
    "ConfigError",
    "DeepSeekClient",
    "HttpTransport",
    "LiveDisabledError",
    "MockResponse",
    "MockTransport",
    "NoKeyError",
    "OFFICIAL_BASE_URL",
    "OFFICIAL_HOST",
    "PROMPT_VERSION",
    "PriceTable",
    "RawCall",
    "SOURCE_LIVE",
    "SOURCE_MOCK",
    "SYSTEM_PROMPTS",
    "Suggestion",
    "Usage",
    "build_messages",
    "load_config",
    "parse_candidate_order",
    "parse_chat_body",
    "parse_condition_patch",
    "parse_content_json",
    "parse_suggestion",
    "clear_registered",
    "parse_usage",
    "redact",
    "redact_mapping",
    "register_secret",
]
