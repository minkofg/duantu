"""DeepSeek 服务端客户端：一次调用一次请求，无隐式重试。

核验依据 `docs/实施/T4-官方接口核验.md`：
- 非流式、关闭思考、JSON 输出、较小 max_tokens；
- `finish_reason` 不是 `stop` 一律**不视为完整候选**（仍保存响应与已知 usage）；
- usage 严格校验（非负整数、缓存命中 ≤ 输入、命中+未命中 = 输入、总数一致），
  矛盾即标未知并保留预留，不填零；
- 输入长度受保守字节上界约束，超界直接拒绝（不发送、不计费）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .config import AiConfig
from .errors import AiHttpError, AiInputTooLarge, AiParseError, LiveDisabledError, NoKeyError
from .prompts import PROMPT_VERSION, build_messages
from .redact import redact, register_secret
from .transport import HttpTransport, RawCall

#: 视为完整结束的 finish_reason
COMPLETE_FINISH_REASONS = frozenset({"stop"})


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    miss_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    consistent: bool = False

    @property
    def known(self) -> bool:
        return bool(self.consistent) and self.prompt_tokens is not None and self.completion_tokens is not None

    def as_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "miss_tokens": self.miss_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "known": self.known,
            "consistent": bool(self.consistent),
        }


@dataclass(frozen=True)
class ChatResult:
    content: str
    usage: Usage
    raw: RawCall
    model_id: str
    finish_reason: str = ""
    prompt_version: str = PROMPT_VERSION
    tool_calls: tuple[dict, ...] = ()

    @property
    def source(self) -> str:
        return self.raw.source


@dataclass(frozen=True)
class ClientResult:
    chat: ChatResult | None
    error_code: str = ""
    error_message: str = ""
    detail: dict = field(default_factory=dict)
    #: 未成功但仍有原响应可留痕（例如 finish_reason=length）
    raw: RawCall | None = None

    @property
    def ok(self) -> bool:
        return self.chat is not None and not self.error_code


def chat_payload(
    *,
    model: str,
    messages: list[dict],
    max_tokens: int,
    temperature: float | None = None,
    tools: list[dict] | None = None,
    tool_choice: str = "required",
) -> dict:
    """Assemble the exact JSON request payload sent over HTTP."""

    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "stream": False,
        "response_format": {"type": "json_object"},
        # 官方核验：关闭思考，避免非预期输出与费用
        "thinking": {"type": "disabled"},
        "reasoning_effort": "none",
    }
    if tools:
        del payload["response_format"]
        del payload["reasoning_effort"]
        payload.update(tools=tools, tool_choice=tool_choice)
    if temperature is not None:
        payload["temperature"] = float(temperature)
    return payload


def serialized_payload_bytes(payload: dict) -> int:
    """Return the exact UTF-8 byte count of the serialized HTTP JSON request body."""

    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


class DeepSeekClient:
    """一次 `chat` 调用 = 一次 HTTP 请求；失败直接返回分类结果，不重试。"""

    def __init__(self, config: AiConfig, transport=None) -> None:
        self.config = config
        self.transport = transport or HttpTransport()
        register_secret(config.api_key)

    # -- 调用 -------------------------------------------------------------- #
    def chat(self, *, stage: str, user_text: str, context: str = "", max_tokens: int | None = None) -> ClientResult:
        """原系统入口：由 `build_messages` 组装消息、用配置里的 model。

        行为保持不变；需要自带消息（例如实验用**冻结**提示与指定 model）时用 `chat_messages`。
        """

        messages = build_messages(stage, user_text=user_text, context=context)
        return self.chat_messages(messages=messages, max_tokens=max_tokens)

    def chat_messages(
        self,
        *,
        messages: list[dict],
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        tools: list[dict] | None = None,
        tool_choice: str = "required",
    ) -> ClientResult:
        """**显式消息入口**：调用方自带完整 messages（可含 system/assistant 多轮）与请求 model。

        与 `chat` 共用同一套约束：可用性阻断、输入字节上界、超时、无隐式重试、
        `finish_reason` 判定与 usage 严格解析。`temperature` 只在显式给出时进请求体。
        """

        is_mock = self.transport.name == "mock"
        blockers = [] if is_mock else self.config.live_blockers()
        if blockers:
            if not self.config.has_key:
                return ClientResult(chat=None, error_code=NoKeyError.code, error_message=blockers[0],
                                    detail={"blockers": blockers})
            return ClientResult(chat=None, error_code=LiveDisabledError.code,
                                error_message="；".join(blockers), detail={"blockers": blockers})

        payload = chat_payload(
            model=model or self.config.model_id,
            messages=messages,
            max_tokens=int(max_tokens or self.config.max_output_tokens),
            temperature=temperature,
            tools=tools,
            tool_choice=tool_choice,
        )
        size = serialized_payload_bytes(payload)
        if size > self.config.max_input_bytes:
            return ClientResult(
                chat=None,
                error_code=AiInputTooLarge.code,
                error_message=(
                    f"输入 {size} 字节，超过上界 {self.config.max_input_bytes} 字节；"
                    "已拒绝发送（未计费）。请缩短描述或拆分请求。"
                ),
                detail={"bytes": size, "limit": self.config.max_input_bytes},
            )
        headers = {"Authorization": f"Bearer {self.config.api_key}"} if self.config.api_key else {}
        try:
            raw = self.transport.post_json(
                self.config.chat_url(),
                headers,
                payload,
                timeout=self.config.total_timeout,
                max_bytes=self.config.max_response_bytes,
                connect_timeout=self.config.connect_timeout,
            )
        except AiHttpError as exc:
            return ClientResult(chat=None, error_code=exc.code, error_message=exc.message)
        except Exception as exc:  # noqa: BLE001 - 超时等统一分类，不让异常穿透业务层
            code = getattr(exc, "code", "AI_TIMEOUT")
            return ClientResult(chat=None, error_code=code, error_message=redact(exc))

        if raw.status_code != 200:
            return ClientResult(
                chat=None,
                error_code=raw.error_code or "AI_HTTP_ERROR",
                error_message=f"HTTP {raw.status_code}：{redact(raw.body_text, limit=200)}",
                detail={"status_code": raw.status_code},
                raw=raw,
            )

        parsed, error = parse_chat_body(raw.body_text, allow_tools=bool(tools))
        if error is not None:
            return ClientResult(chat=None, error_code=error.code, error_message=error.message,
                                detail=error.detail, raw=raw)

        finish_reason = parsed["finish_reason"]
        chat = ChatResult(
            content=parsed["content"],
            usage=parsed["usage"],
            raw=raw,
            model_id=str(parsed.get("model") or self.config.model_id),
            finish_reason=finish_reason,
            tool_calls=parsed["tool_calls"],
        )
        complete = finish_reason in COMPLETE_FINISH_REASONS
        if tools:
            complete = (
                finish_reason == "tool_calls" and bool(chat.tool_calls)
            ) or (
                tool_choice == "auto" and complete and not chat.tool_calls and bool(chat.content.strip())
            )
        if not complete:
            # 截断/中断等非正常停止：不视为完整候选，但保留响应与已知 usage
            return ClientResult(
                chat=None,
                error_code="AI_INCOMPLETE",
                error_message=f"模型未正常结束（finish_reason={finish_reason or '未知'}），不视为完整候选。",
                detail={"finish_reason": finish_reason, "usage": chat.usage.as_dict()},
                raw=raw,
            )
        return ClientResult(chat=chat)

    def safe_summary(self) -> dict:
        return self.config.safe_summary()


def parse_chat_body(body_text: str, *, allow_tools: bool = False) -> tuple[dict, AiParseError | None]:
    """解析响应体：区分 JSON 解析失败与结构不符；usage 矛盾标未知。"""

    try:
        data = json.loads(body_text)
    except json.JSONDecodeError as exc:
        return {}, AiParseError(
            "响应不是合法 JSON。",
            detail={"error": str(exc), "excerpt": redact(body_text, limit=400)},
        )
    if not isinstance(data, dict):
        return {}, AiParseError("响应不是 JSON 对象。", detail={"got": type(data).__name__})
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return {}, AiParseError("响应缺少 choices。", detail={"keys": sorted(data)})
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    tool_calls = message.get("tool_calls") if allow_tools and isinstance(message, dict) else None
    if allow_tools and isinstance(message, dict) and content is None:
        content = ""
    if not isinstance(content, str):
        return {}, AiParseError(
            "响应缺少 message.content。",
            detail={"keys": sorted(first) if isinstance(first, dict) else []},
        )
    finish_reason = str(first.get("finish_reason", "") or "")
    usage = parse_usage(data.get("usage"))
    return {
        "content": content,
        "tool_calls": tuple(tool_calls) if isinstance(tool_calls, list) else (),
        "usage": usage,
        "model": data.get("model", ""),
        "finish_reason": finish_reason,
    }, None


def parse_usage(raw) -> Usage:
    """严格校验 usage；任何矛盾都标为未知（不填零、不低估费用）。"""

    if not isinstance(raw, dict):
        return Usage(consistent=False)

    def as_int(value) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    prompt = as_int(raw.get("prompt_tokens"))
    completion = as_int(raw.get("completion_tokens"))
    total = as_int(raw.get("total_tokens"))
    details = raw.get("prompt_tokens_details") if isinstance(raw.get("prompt_tokens_details"), dict) else {}
    cached = as_int(raw.get("prompt_cache_hit_tokens"))
    if cached is None:
        cached = as_int(details.get("cached_tokens"))
    miss = as_int(raw.get("prompt_cache_miss_tokens"))

    values = [item for item in (prompt, completion, total, cached, miss) if item is not None]
    if any(item < 0 for item in values):
        return Usage(consistent=False)
    if prompt is None or completion is None:
        return Usage(consistent=False)
    if total is not None and total != prompt + completion:
        return Usage(consistent=False)
    if cached is not None and cached > prompt:
        return Usage(consistent=False)
    if miss is not None and miss > prompt:
        return Usage(consistent=False)
    if cached is not None and miss is not None and cached + miss != prompt:
        return Usage(consistent=False)
    return Usage(
        prompt_tokens=prompt,
        cached_tokens=cached,
        miss_tokens=miss,
        completion_tokens=completion,
        total_tokens=total,
        consistent=True,
    )


def parse_content_json(content: str) -> tuple[object, AiParseError | None]:
    """把模型给出的 content 解析成 JSON 对象。"""

    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, AiParseError("模型输出不是合法 JSON。", detail={"error": str(exc), "excerpt": redact(text, limit=400)})


__all__ = [
    "COMPLETE_FINISH_REASONS",
    "ChatResult",
    "ClientResult",
    "DeepSeekClient",
    "Usage",
    "parse_chat_body",
    "parse_content_json",
    "parse_usage",
    "serialized_payload_bytes",
    "chat_payload",
]
