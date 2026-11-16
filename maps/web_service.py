"""后台 Web Service 客户端与许可闸门。

职责边界：
- 服务端**唯一**可以使用私有 `web_service_key` 的地方（网页 SDK 走同源代理，用公开 JS Key）；
- 闸门先行：开关关闭或额度为 0 时**不发出任何请求**；
- **持久保存**供应商返回必须同时满足 `allow_provider_storage=true` 与
  `storage_permission_reference` 非空，缺一即拒绝；本轮保持 `false`；
- 本模块不做任何写入（不写数据库、不写 JSON 快照、不写会话），调用方拿到数据后
  只能用于当次在线显示。

本轮**没有**实现交通矩阵采集：`collect_transport_matrix()` 只做许可判定并拒绝，
不会循环请求，也不会生成 n(n-1) 条路段。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlencode

from . import config as amap_config
from . import http as amap_http
from .limits import provider_calls
from .proxy import ALLOWED_SERVICE_PATHS

#: 本轮明确不提供采集入口
TRANSPORT_COLLECTION_IMPLEMENTED = False

#: 调用方可传的参数名（`key`/`jscode` 由服务端注入，客户端传即拒绝）
CALLER_PARAM_NAMES = frozenset(
    {
        "keywords",
        "types",
        "city",
        "citylimit",
        "location",
        "radius",
        "sortrule",
        "offset",
        "page",
        "extensions",
        "batch",
        "address",
        "output",
        "language",
        "geojson",
        "s",
    }
)
MAX_PARAMS = 20
MAX_VALUE_LENGTH = 200
#: 客户端不得自带的凭据类参数（由服务端按用途注入）
INJECTED_PARAM_NAMES = ("key", "jscode")


def _validated_params(params: dict | None) -> list[tuple[str, str]]:
    """适配边界：内部入口也不能变成任意 HTTP 代理。

    参数名必须在白名单内、个数与长度有上限；客户端不得自带 `key`/`jscode` 等凭据参数。
    """

    items = list((params or {}).items())
    if len(items) > MAX_PARAMS:
        raise MapPermissionError("PARAM_COUNT_EXCEEDED", "参数过多，已拒绝。")
    cleaned: list[tuple[str, str]] = []
    for raw_name, raw_value in items:
        name = str(raw_name)
        if name in INJECTED_PARAM_NAMES:
            raise MapPermissionError(
                "CREDENTIAL_PARAM_NOT_ALLOWED",
                f"凭据参数 {name} 由服务端注入，调用方不得自带。",
            )
        if name not in CALLER_PARAM_NAMES:
            raise MapPermissionError("PARAM_NOT_ALLOWED", f"不支持的参数：{name}。")
        value = str(raw_value)
        if len(value) > MAX_VALUE_LENGTH:
            raise MapPermissionError("PARAM_TOO_LONG", f"参数 {name} 过长，已拒绝。")
        cleaned.append((name, value))
    return cleaned


class MapPermissionError(Exception):
    """许可/配置不满足：调用方必须按结构化原因拒绝，而不是退化成默认值。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    code: str
    message: str

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "code": self.code, "message": self.message}


def web_service_gate(cfg: amap_config.AmapConfig | None = None) -> GateDecision:
    """后台 Web Service 是否可以调用。"""

    cfg = cfg or amap_config.load_config()
    if not cfg.web_service_enabled:
        return GateDecision(False, "WEB_SERVICE_DISABLED", "后台 Web 服务未启用，未发出请求。")
    if int(cfg.daily_web_service_limit) <= 0:
        return GateDecision(False, "DAILY_LIMIT_ZERO", "每日调用额度为 0，未发出请求。")
    if not cfg.web_service_key.strip():
        return GateDecision(False, "WEB_SERVICE_KEY_MISSING", "未配置后台 Web 服务 Key，未发出请求。")
    return GateDecision(True, "OK", "可以调用。")


def storage_gate(cfg: amap_config.AmapConfig | None = None) -> GateDecision:
    """供应商返回能否**持久保存**。两项同时具备才允许。"""

    cfg = cfg or amap_config.load_config()
    if not cfg.allow_provider_storage:
        return GateDecision(False, "STORAGE_NOT_ALLOWED", "未确认保存许可（allow_provider_storage=false）。")
    if not cfg.storage_permission_reference.strip():
        return GateDecision(False, "STORAGE_REFERENCE_MISSING", "缺少保存许可引用，按未授权处理。")
    return GateDecision(True, "OK", "已确认保存许可。")


def request_json(path: str, params: dict | None = None) -> dict:
    """调用一次官方 Web Service 并返回当次结果（**不持久化**）。

    适配边界（内部入口同样适用，不能变成任意 HTTP 代理）：
    路径必须在白名单内、参数名必须在白名单内、个数与长度有上限，
    客户端不得自带 `key`/`jscode` 等凭据参数——它们一律由服务端按用途注入。
    """

    decision = web_service_gate()
    if not decision.allowed:
        raise MapPermissionError(decision.code, decision.message)
    if path not in ALLOWED_SERVICE_PATHS:
        raise MapPermissionError("PATH_NOT_ALLOWED", "该官方路径不在允许列表内。")

    cfg = amap_config.load_config()
    if not provider_calls.take(cfg.daily_web_service_limit):
        raise MapPermissionError("DAILY_LIMIT_REACHED", "今日调用额度已用尽，未发出请求。")

    query: list[tuple[str, str]] = _validated_params(params)
    query.append(("key", cfg.web_service_key))
    url = f"{amap_http.AMAP_BASE_URL}{path}?{urlencode(query)}"
    try:
        body = amap_http.request_bytes(url)
    except amap_http.UpstreamError as exc:
        raise MapPermissionError(exc.reason, "上游服务不可用，未取得数据。") from None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MapPermissionError("UPSTREAM_INVALID_BODY", "上游返回不是可解析的 JSON。") from None
    if not isinstance(payload, dict):
        raise MapPermissionError("UPSTREAM_INVALID_BODY", "上游返回结构不符合预期。")
    return payload


def collect_transport_matrix(*_args, **_kwargs):
    """交通矩阵采集：本轮**故意不实现**，只做许可判定后拒绝。

    要真正采集必须同时满足：保存许可已确认、许可引用非空、并且有人明确批准一次
    有界采集（不是本任务的自动动作）。这里不会发出任何请求，也不会生成
    n(n-1) 条路段。
    """

    storage = storage_gate()
    if not storage.allowed:
        raise MapPermissionError(storage.code, storage.message)
    raise MapPermissionError(
        "COLLECTION_NOT_IMPLEMENTED",
        "本轮未提供自动采集入口；持久交通数据需人工录入并经导入流程校验。",
    )
