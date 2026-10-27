"""高德服务端配置读取：只读、脱敏、缺文件不崩。

配置来源优先级：环境变量 `AMAP_CONFIG_PATH` → `<BASE_DIR>/secrets/amap.json`。
从不写回配置文件；未识别的字段原样保留在 `extra` 里（不丢弃、也不外泄其值）。

脱敏纪律：
- `web_service_key`、`js_security_code` 是私有凭据，任何对外结构（`public_status()`、
  `repr`、模板上下文、日志）都不包含它们的值，连长度和前缀都不给；
- `js_api_key` 是官方 JS SDK 的必要公开参数，允许按官方要求出现在脚本 URL；
- `storage_permission_reference` 是许可引用标识（例如工单号），不是密钥，可展示，
  但仍由调用方决定是否渲染。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

#: 私有凭据字段：值绝不外泄
PRIVATE_FIELDS = ("web_service_key", "js_security_code")
#: 官方 SDK 必需的公开字段
SDK_FIELD = "js_api_key"
# 高德 JS API 要求安全代理使用固定的一级路径。
SERVICE_HOST_PATH = "/_AMapService"
#: 布尔/计数/许可类开关
FLAG_FIELDS = (
    "map_enabled",
    "web_service_enabled",
    "daily_web_service_limit",
    "allow_provider_storage",
    "storage_permission_reference",
)
KNOWN_FIELDS = (SDK_FIELD, *PRIVATE_FIELDS, *FLAG_FIELDS)

#: 本机默认路径；测试与探针用 `AMAP_CONFIG_PATH` 指向不存在的文件即可得到“未配置”。
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "secrets" / "amap.json"


def config_path() -> Path:
    raw = str(os.environ.get("AMAP_CONFIG_PATH") or "").strip()
    return Path(raw) if raw else DEFAULT_CONFIG_PATH


@dataclass(frozen=True)
class AmapConfig:
    js_api_key: str = ""
    js_security_code: str = ""
    web_service_key: str = ""
    map_enabled: bool = False
    web_service_enabled: bool = False
    daily_web_service_limit: int = 0
    allow_provider_storage: bool = False
    storage_permission_reference: str = ""
    #: 配置文件里未识别的字段，原样保留
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: 实际读取到的路径（不含任何凭据）
    path: str = ""
    #: 结构化加载结果：ok / missing_file / unreadable / invalid_json / not_object / invalid_values
    load_state: str = "ok"

    # -- 能力判定（只回答“能不能”，不回答“密钥是什么”） --------------------------
    @property
    def sdk_ready(self) -> bool:
        """网页地图可用：开关打开且 JS Key 已配置。"""

        return bool(self.map_enabled and self.js_api_key.strip())

    @property
    def service_host_ready(self) -> bool:
        """同源代理可用：SDK 就绪且安全密钥已配置。"""

        return bool(self.sdk_ready and self.js_security_code.strip())

    @property
    def web_service_ready(self) -> bool:
        """后台 Web Service 可用：开关打开、限额大于 0、Web 服务 Key 已配置。"""

        return bool(
            self.web_service_enabled and self.daily_web_service_limit > 0 and self.web_service_key.strip()
        )

    @property
    def storage_authorised(self) -> bool:
        """是否允许把供应商返回持久保存：开关与许可引用同时具备，缺一不可。"""

        return bool(self.allow_provider_storage and self.storage_permission_reference.strip())

    def key_presence(self) -> dict[str, bool]:
        """只回答“配没配”，不回答“配了什么”。"""

        return {
            SDK_FIELD: bool(self.js_api_key.strip()),
            "js_security_code": bool(self.js_security_code.strip()),
            "web_service_key": bool(self.web_service_key.strip()),
        }

    def public_status(self) -> dict:
        """可安全渲染/记录的状态摘要：不含任何凭据值。"""

        return {
            "map_enabled": bool(self.map_enabled),
            "sdk_ready": self.sdk_ready,
            "service_host_ready": self.service_host_ready,
            "web_service_enabled": bool(self.web_service_enabled),
            "web_service_ready": self.web_service_ready,
            "daily_web_service_limit": int(self.daily_web_service_limit),
            "allow_provider_storage": bool(self.allow_provider_storage),
            "storage_permission_reference": self.storage_permission_reference.strip(),
            "storage_authorised": self.storage_authorised,
            "key_presence": self.key_presence(),
            "unrecognised_fields": sorted(str(key) for key in self.extra),
            "path": self.path,
            "load_state": self.load_state,
        }

    def __repr__(self) -> str:  # pragma: no cover - 只为防止误打印
        return (
            f"AmapConfig(map_enabled={self.map_enabled}, web_service_enabled={self.web_service_enabled}, "
            f"daily_web_service_limit={self.daily_web_service_limit}, "
            f"keys={'/'.join(name for name, ok in self.key_presence().items() if ok) or 'none'}, "
            f"load_state={self.load_state})"
        )


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _as_limit(value: Any) -> int:
    return max(0, int(value))


def _as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def parse_config(raw: Mapping[str, Any], *, path: str = "") -> AmapConfig:
    try:
        limit = _as_limit(raw.get("daily_web_service_limit", 0))
    except (OverflowError, ValueError, TypeError):
        return AmapConfig(path=path, load_state="invalid_values")
    extra = {key: value for key, value in raw.items() if key not in KNOWN_FIELDS}
    return AmapConfig(
        js_api_key=_as_text(raw.get("js_api_key")),
        js_security_code=_as_text(raw.get("js_security_code")),
        web_service_key=_as_text(raw.get("web_service_key")),
        map_enabled=_as_bool(raw.get("map_enabled")),
        web_service_enabled=_as_bool(raw.get("web_service_enabled")),
        daily_web_service_limit=limit,
        allow_provider_storage=_as_bool(raw.get("allow_provider_storage")),
        storage_permission_reference=_as_text(raw.get("storage_permission_reference")),
        extra=extra,
        path=path,
        load_state="ok",
    )


def load_config(*, target: Path | None = None) -> AmapConfig:
    """读取配置；任何失败都退化成“未启用”，且不抛出、不打印文件内容。"""

    path = target or config_path()
    if not path.exists():
        return AmapConfig(path=str(path), load_state="missing_file")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return AmapConfig(path=str(path), load_state="unreadable")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return AmapConfig(path=str(path), load_state="invalid_json")
    if not isinstance(raw, dict):
        return AmapConfig(path=str(path), load_state="not_object")
    return parse_config(raw, path=str(path))
