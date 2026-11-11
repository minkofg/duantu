"""适配器配置：固定官方主机与 HTTPS，Key 只从环境或已忽略的服务端配置读取。

默认约束：
- 默认模型 `deepseek-flash`；
- 关闭思考（`thinking.type=disabled`）、JSON 输出、较小 `max_tokens`；
- 连接超时与整个请求的墙钟 deadline 分别生效；
- 输入长度受保守上界约束（UTF-8 字节 + 固定开销），超界即拒绝或提高预留。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

OFFICIAL_HOST = "api.deepseek.com"
OFFICIAL_BASE_URL = f"https://{OFFICIAL_HOST}"
ALLOWED_HOSTS = frozenset({OFFICIAL_HOST})

DEFAULT_MODEL_ID = "deepseek-flash"
DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_TOTAL_TIMEOUT = 30.0
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024
#: 官方核验：明确设置较小 max_tokens
DEFAULT_MAX_OUTPUT_TOKENS = 1024
MAX_OUTPUT_TOKENS_LIMIT = 2048
#: 保守输入上界（UTF-8 字节）；超出即拒绝或提高预留，不静默发送
DEFAULT_MAX_INPUT_BYTES = 24_000
#: 每条消息的固定协议开销（字节），用于保守估算
MESSAGE_OVERHEAD_BYTES = 64

ENV_KEY = "DEEPSEEK_API_KEY"
ENV_MODEL = "DEEPSEEK_MODEL"
ENV_PRICE = "DEEPSEEK_PRICE_JSON"
ENV_CONFIG_PATH = "DEEPSEEK_CONFIG_PATH"
DEFAULT_CONFIG_PATH = "secrets/deepseek.json"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class PriceTable:
    """价格表：微元/百万 token（1 元 = 1_000_000 微元，1 分 = 10_000 微元）。

    官方按高峰/空闲两档计价；本实现默认按高峰 + 全部输入未命中的上界预留，
    基于 usage 算出的费用一律称为「保守估算」，不冒充账户实扣。
    """

    version: str = ""
    source_date: str = ""
    # None 表示未提供价格；显式的 0 才表示免费。
    input_micros_per_million: int | None = None
    cached_input_micros_per_million: int | None = None
    output_micros_per_million: int | None = None
    source_note: str = ""

    def __post_init__(self) -> None:
        for name in ("input_micros_per_million", "cached_input_micros_per_million", "output_micros_per_million"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ConfigError(f"{name} 必须是非负整数。")

    @property
    def configured(self) -> bool:
        if not all(isinstance(value, str) and value.strip() for value in (self.version, self.source_date)):
            return False
        try:
            date.fromisoformat(self.source_date)
        except ValueError:
            return False
        return all(type(value) is int and value >= 0 for value in (
            self.input_micros_per_million, self.cached_input_micros_per_million, self.output_micros_per_million,
        ))

    def estimate_micros(self, *, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> int:
        """按 token 估算费用（微元，向上取整）。不按分取整，避免夸大微额成本。"""

        if not self.configured:
            raise ConfigError("价格表未完整配置，不能估算费用。")
        fresh = max(0, int(prompt_tokens) - max(0, int(cached_tokens)))
        cached = max(0, int(cached_tokens))
        completion = max(0, int(completion_tokens))
        total = (
            fresh * self.input_micros_per_million
            + cached * self.cached_input_micros_per_million
            + completion * self.output_micros_per_million
        )
        return -(-total // 1_000_000)

    def as_dict(self) -> dict:
        return {
            "version": self.version,
            "source_date": self.source_date,
            "input_micros_per_million": self.input_micros_per_million,
            "cached_input_micros_per_million": self.cached_input_micros_per_million,
            "output_micros_per_million": self.output_micros_per_million,
            "source_note": self.source_note,
            "configured": self.configured,
        }


@dataclass(frozen=True)
class AiConfig:
    base_url: str = OFFICIAL_BASE_URL
    model_id: str = DEFAULT_MODEL_ID
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES
    price_table: PriceTable = field(default_factory=PriceTable)
    #: repr=False：Django 错误上下文里打印配置不能带出 Key
    api_key: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        parsed = urlparse(self.base_url)
        if parsed.scheme != "https":
            raise ConfigError("只允许 HTTPS 的官方主机，不接受其他协议或代理来源。")
        if parsed.hostname not in ALLOWED_HOSTS:
            raise ConfigError(f"只允许官方主机 {sorted(ALLOWED_HOSTS)}，不接受用户请求提供的地址。")
        if not 0 < self.connect_timeout <= 120:
            raise ConfigError("连接超时必须是 0 到 120 秒之间的正数。")
        if not 0 < self.total_timeout <= 600:
            raise ConfigError("总超时必须是 0 到 600 秒之间的正数。")
        if not 0 < self.max_output_tokens <= MAX_OUTPUT_TOKENS_LIMIT:
            raise ConfigError(f"max_tokens 必须在 1 到 {MAX_OUTPUT_TOKENS_LIMIT} 之间。")
        if self.max_input_bytes <= 0:
            raise ConfigError("输入字节上界必须是正数。")

    # -- 可用性 ------------------------------------------------------------ #
    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def live_blockers(self) -> list[str]:
        blockers: list[str] = []
        if not self.has_key:
            blockers.append("未配置系统专用 Key（设置环境变量或已忽略的服务端配置后启用）")
        if not self.price_table.configured:
            blockers.append("价格表未配置完整或无效（须有版本、来源日期及全部非负整数价格），实时调用按规则禁用")
        return blockers

    @property
    def live_available(self) -> bool:
        return not self.live_blockers()

    # -- 请求 -------------------------------------------------------------- #
    def chat_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"

    def message_bytes(self, messages: list[dict]) -> int:
        """保守估算消息体的 UTF-8 字节数（含每条固定开销）。"""

        total = 0
        for item in messages:
            total += MESSAGE_OVERHEAD_BYTES
            total += len(str(item.get("role", "")).encode("utf-8"))
            total += len(str(item.get("content", "")).encode("utf-8"))
        return total

    def input_upper_bound_tokens(self) -> int:
        """由字节上界换算的保守 token 上界（1 token 至少 1 字节，中文通常更少）。"""

        return int(self.max_input_bytes) + MESSAGE_OVERHEAD_BYTES * 8

    def with_price(self, table: PriceTable) -> "AiConfig":
        return replace(self, price_table=table)

    def safe_summary(self) -> dict:
        """可写入页面/日志的配置摘要：不含 Key。"""

        return {
            "base_url": self.base_url,
            "model_id": self.model_id,
            "connect_timeout": self.connect_timeout,
            "total_timeout": self.total_timeout,
            "max_response_bytes": self.max_response_bytes,
            "max_output_tokens": self.max_output_tokens,
            "max_input_bytes": self.max_input_bytes,
            "has_key": self.has_key,
            "live_available": self.live_available,
            "live_blockers": self.live_blockers(),
            "price_table": self.price_table.as_dict(),
        }


def _read_config_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _price_from(raw: dict) -> PriceTable:
    price = raw.get("price") if isinstance(raw.get("price"), dict) else {}
    try:
        return PriceTable(
            version=price.get("version", ""),
            source_date=price.get("source_date", ""),
            input_micros_per_million=price.get("input_micros_per_million"),
            cached_input_micros_per_million=price.get("cached_input_micros_per_million"),
            output_micros_per_million=price.get("output_micros_per_million"),
            source_note=str(price.get("source_note") or ""),
        )
    except ConfigError:
        return PriceTable()


def load_config(*, root: Path | None = None) -> AiConfig:
    """只从环境变量与已忽略的服务端配置文件读取，不读取系统代理凭据。"""

    base = Path(root) if root is not None else Path(__file__).resolve().parent.parent
    path = Path(os.environ.get(ENV_CONFIG_PATH) or (base / DEFAULT_CONFIG_PATH))
    file_raw = _read_config_file(path)

    api_key = os.environ.get(ENV_KEY) or str(file_raw.get("api_key", "") or "")
    model_id = os.environ.get(ENV_MODEL) or str(file_raw.get("model_id", "") or DEFAULT_MODEL_ID)

    price_raw: dict = {}
    if os.environ.get(ENV_PRICE):
        try:
            parsed = json.loads(os.environ[ENV_PRICE])
            price_raw = {"price": parsed} if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            price_raw = {}
    elif isinstance(file_raw.get("price"), dict):
        price_raw = file_raw

    return AiConfig(
        base_url=str(file_raw.get("base_url", "") or OFFICIAL_BASE_URL),
        model_id=model_id,
        connect_timeout=float(file_raw.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT)),
        total_timeout=float(file_raw.get("total_timeout", DEFAULT_TOTAL_TIMEOUT)),
        max_response_bytes=int(file_raw.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES)),
        max_output_tokens=int(file_raw.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)),
        max_input_bytes=int(file_raw.get("max_input_bytes", DEFAULT_MAX_INPUT_BYTES)),
        price_table=_price_from(price_raw),
        api_key=str(api_key),
    )


__all__ = [
    "ALLOWED_HOSTS",
    "AiConfig",
    "ConfigError",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_MAX_INPUT_BYTES",
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_MODEL_ID",
    "DEFAULT_TOTAL_TIMEOUT",
    "ENV_CONFIG_PATH",
    "ENV_KEY",
    "ENV_MODEL",
    "ENV_PRICE",
    "MAX_OUTPUT_TOKENS_LIMIT",
    "MESSAGE_OVERHEAD_BYTES",
    "OFFICIAL_BASE_URL",
    "OFFICIAL_HOST",
    "PriceTable",
    "load_config",
]
