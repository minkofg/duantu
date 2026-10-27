"""同源服务代理：给官方 JS SDK 用，`window._AMapSecurityConfig.serviceHost` 指向本模块。

官方建议（https://lbs.amap.com/api/javascript-api-v2/guide/abc/prepare）：
在 SDK 脚本之前设置 `window._AMapSecurityConfig.serviceHost = '同源/_AMapService'`，
由同源代理向官方 HTTPS 上游转发并附加 `jscode`，从而不把安全密钥暴露到浏览器。

本代理的边界（不是通用代理）：
- 上游主机与协议固定为 `https://restapi.amap.com`，路径必须在下面的白名单里；
- 只允许 GET；只允许白名单参数名；参数个数与长度有上限；
- 客户端不得自带 `jscode`（拒绝）；客户端带来的 `key` 一律丢弃，
  改由服务端按 SDK 用途填 `js_api_key`——私有 Web Service Key 与安全密钥永不出现在响应里；
- 不转发 cookie / Authorization / 其它请求头；不跟随重定向（`urllib` 默认跟随同主机 3xx，
  这里通过只认 200 与固定主机来收口）；
- 超时 6 秒、响应上限 256 KiB、每日调用次数受 `daily_web_service_limit` 约束（进程内护栏）；
- 上游失败只回结构化错误码，不回传上游正文或异常文本；
- 响应 `Cache-Control: no-store`，本应用不把结果写进数据库、快照、会话或浏览器存储。

故意不开放：`/v3/direction/*`（路径规划）、`/v3/distance`（批量距离矩阵，正是“自动采集”
那种用法）、`/v3/staticmap`（付费静态图）、`/v3/traffic/*`、`/v3/weather/*`、`/v4/*` 等。
"""

from __future__ import annotations

import json
import math
import re
from urllib.parse import unquote, urlencode, urlsplit

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from . import config as amap_config
from . import http as amap_http
from .limits import provider_calls

#: 白名单：只放“在线显示/人工核对”需要的只读接口
ALLOWED_SERVICE_PATHS = (
    "/v3/geocode/regeo",
    "/v3/geocode/geo",
    "/v3/place/text",
    "/v3/place/around",
    "/v3/assistant/inputtips",
    "/v3/assistant/coordinate/convert",
)

# Only the JS SDK's WGS84 -> GCJ-02 display conversion is added here. This does
# not open directions, distance matrices, or arbitrary Web Service endpoints.
COORDINATE_CONVERSION_PARAMS = frozenset({"locations", "coordsys"})
MAX_COORDINATE_PAIRS = 40
MAX_COORDINATE_VALUE_LENGTH = 4096

#: 官方 JS SDK 通过同源代理发来的协议参数（名字来自真实 Edge 上观察到的请求，不含凭据值）：
#: address/appname/callback/city/csid/key/language/logversion/platform/s/sdkversion
#: `key` 允许出现但一律丢弃（改用服务端 JS Key）；`jscode` 客户端禁止自带。
SDK_PROTOCOL_PARAMS = (
    "appname",
    "callback",
    "csid",
    "language",
    "logversion",
    "platform",
    "s",
    "sdkversion",
)

#: 允许透传的参数名（`jscode` 不在其中：它由服务端注入，客户端自带即拒绝）
ALLOWED_PARAMS = frozenset(
    {
        "key",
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
        *SDK_PROTOCOL_PARAMS,
    }
)

#: 严格校验的参数：名字 → 正则（`platform` 与 `appname` 单独处理，见下）
PROTOCOL_PARAM_PATTERNS = {
    "csid": r"^[A-Za-z0-9._-]{1,64}$",
    "language": r"^[A-Za-z0-9._-]{1,32}$",
    "logversion": r"^\d+(\.\d+){1,3}$",
    "s": r"^[A-Za-z0-9._-]{1,32}$",
    "sdkversion": r"^\d+(\.\d+){1,3}$",
}

#: 安全 token（既有兼容形态）
SAFE_TOKEN_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"

#: `appname` 是 SDK 自带的页面来源元数据：可能是安全 token，也可能是（多重）百分号编码的页面 URL。
#: 允许出现在其中的字符：URL 安全子集，加上合法百分号序列 `%XX`。
APPNAME_CHARSET_PATTERN = r"^(?:[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=-]|%[0-9A-Fa-f]{2})+$"

#: 合法的 JSONP 回调名：JS 标识符，可带点分命名空间；不允许括号/引号/空白/换行/分号等注入
CALLBACK_PATTERN = r"^[A-Za-z_$][A-Za-z0-9_$]*(\.[A-Za-z_$][A-Za-z0-9_$]*)*$"
MAX_CALLBACK_LENGTH = 64

#: 只用于本地包装、不转发给上游的参数
LOCAL_ONLY_PARAMS = ("callback",)
#: 服务端强制覆盖的参数（平台只允许 JS）
FORCED_PARAMS = {"platform": "JS"}

#: 服务端注入、客户端禁止自带的参数
INJECTED_PARAM = "jscode"
MAX_PARAMS = 20
MAX_VALUE_LENGTH = 200

_FORBIDDEN_PATH_MARKERS = ("..", "//", "\\", "%2e", "%2f", "%5c", "%00")
_CALLBACK_RE = re.compile(CALLBACK_PATTERN)
_PROTOCOL_RES = {name: re.compile(pattern) for name, pattern in PROTOCOL_PARAM_PATTERNS.items()}
_SAFE_TOKEN_RE = re.compile(SAFE_TOKEN_PATTERN)
_APPNAME_CHARSET_RE = re.compile(APPNAME_CHARSET_PATTERN)


def _valid_appname(value: str) -> bool:
    """校验 `appname`（SDK 的页面来源元数据）。

    真实 SDK 会把它编码成百分号形式的页面 URL（本机日志观察：长度 56、额外字符仅 `%`、
    解码后是合法 http URL），所以这里同时接受：

    - 安全 token：`^[A-Za-z0-9._-]{1,64}$`（既有兼容形态）；
    - 百分号编码或已是明文的页面 URL：先按字符集严格校验（非法百分号序列如 `%ZZ`/`%2`
      不属于允许字符集，直接拒绝），再做一次百分号解码；解码结果必须能作为安全 token，
      或解析为带主机名的 http/https URL。

    安全边界：这里只做形状校验，绝不据此发起任何请求——上游主机固定为官方 HTTPS，
    `appname` 只会作为一个查询参数被转发，不参与目标选择，因此不构成 SSRF。
    控制字符与换行一律拒绝；长度上限沿用整体 200。
    """

    text = str(value or "")
    if not text or len(text) > MAX_VALUE_LENGTH:
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        return False
    if _SAFE_TOKEN_RE.match(text):
        return True
    if not _APPNAME_CHARSET_RE.match(text):
        return False
    try:
        decoded = unquote(text, errors="strict")
    except (UnicodeDecodeError, ValueError):
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in decoded):
        return False
    if _SAFE_TOKEN_RE.match(decoded):
        return True
    parsed = urlsplit(decoded)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _error(code: str, status: int, message: str) -> JsonResponse:
    """结构化错误：只给码与可读说明，不回传上游内容或凭据，也不回显可疑输入。"""

    return JsonResponse({"ok": False, "error": code, "message": message}, status=status)


def _path_is_allowed(path: str) -> bool:
    lowered = path.lower()
    if any(marker in lowered for marker in _FORBIDDEN_PATH_MARKERS):
        return False
    return path in ALLOWED_SERVICE_PATHS


def _valid_coordinate_locations(value: str) -> bool:
    """Accept the SDK's bounded ``lng,lat;lng,lat`` input for at most 40 points."""

    pairs = str(value or "").split(";")
    if not 1 <= len(pairs) <= MAX_COORDINATE_PAIRS:
        return False
    for pair in pairs:
        coordinates = pair.split(",")
        if len(coordinates) != 2:
            return False
        try:
            longitude, latitude = (float(value.strip()) for value in coordinates)
        except ValueError:
            return False
        if (
            not math.isfinite(longitude)
            or not math.isfinite(latitude)
            or not -180 <= longitude <= 180
            or not -90 <= latitude <= 90
        ):
            return False
    return True


def _collect_params(request, *, coordinate_conversion: bool = False):
    """校验并收集参数；返回 (参数, 回调名, 错误响应)。

    - 参数名必须在白名单内、个数与长度有上限；
    - 客户端不得自带 `jscode`；带来的 `key` 一律丢弃；
    - `platform` 只允许 JS；`s`/`logversion`/`sdkversion` 等按格式校验；
    - `callback` 必须是合法 JS 标识符（可点分），否则拒绝且不回显该值。
    """

    if len(request.GET) > MAX_PARAMS:
        return None, "", _error("PARAM_COUNT_EXCEEDED", 400, "参数过多，已拒绝。")
    if INJECTED_PARAM in request.GET:
        return None, "", _error(
            "JSCode_NOT_ALLOWED", 400, "安全密钥由服务端注入，客户端不得自带 jscode。"
        )
    collected: dict[str, list[str]] = {}
    allowed_params = ALLOWED_PARAMS | (COORDINATE_CONVERSION_PARAMS if coordinate_conversion else frozenset())
    callback = ""
    for name in request.GET:
        if name not in allowed_params:
            return None, "", _error("PARAM_NOT_ALLOWED", 400, f"不支持的参数：{name}。")
        values = [str(value) for value in request.GET.getlist(name)]
        max_length = MAX_COORDINATE_VALUE_LENGTH if name == "locations" else MAX_VALUE_LENGTH
        if any(len(value) > max_length for value in values):
            return None, "", _error("PARAM_TOO_LONG", 400, f"参数 {name} 过长，已拒绝。")
        if name == "key":
            continue  # 客户端 Key 一律丢弃，改用服务端 JS Key
        if name == "callback":
            candidate = values[-1].strip() if values else ""
            if not candidate or len(candidate) > MAX_CALLBACK_LENGTH or not _CALLBACK_RE.match(candidate):
                return None, "", _error(
                    "CALLBACK_INVALID", 400, "callback 必须是合法的 JavaScript 标识符（可点分）。"
                )
            callback = candidate
            continue
        if name == "platform":
            if not values or values[-1].strip().upper() != FORCED_PARAMS["platform"]:
                return None, "", _error(
                    "PLATFORM_NOT_ALLOWED", 400, "该服务代理只接受 JS 平台调用。"
                )
            continue
        if name == "appname":
            if any(not _valid_appname(value) for value in values):
                return None, "", _error(
                    "PROTOCOL_PARAM_INVALID", 400, "参数 appname 的格式不被接受。"
                )
            collected[name] = values
            continue
        if name == "locations" and not _valid_coordinate_locations(values[-1] if values else ""):
            return None, "", _error("COORDINATES_INVALID", 400, "locations 必须是 1 到 40 个有效经纬度点。")
        if name == "coordsys" and any(value.strip().lower() != "gps" for value in values):
            return None, "", _error("COORDINATE_SYSTEM_NOT_ALLOWED", 400, "坐标转换只接受 GPS/WGS84 输入。")
        pattern = _PROTOCOL_RES.get(name)
        if pattern is not None and any(not pattern.match(value.strip()) for value in values):
            return None, "", _error(
                "PROTOCOL_PARAM_INVALID", 400, f"参数 {name} 的格式不被接受。"
            )
        collected[name] = values
    if coordinate_conversion and not {"locations", "coordsys"}.issubset(collected):
        return None, "", _error("COORDINATES_REQUIRED", 400, "坐标转换需要 locations 与 coordsys。")
    return collected, callback, None


def _render(payload: dict, callback: str) -> HttpResponse:
    """有合法 callback 时按 JSONP 返回（正确 JS MIME），否则返回普通 JSON。"""

    text = json.dumps(payload, ensure_ascii=False)
    if callback:
        # 转义可能提前结束 <script> 或破坏 JS 字面量的字符（U+2028/U+2029 在 JS 里是换行）
        safe = (
            text.replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        response = HttpResponse(
            f"{callback}({safe});", content_type="application/javascript; charset=utf-8"
        )
    else:
        response = HttpResponse(text, content_type="application/json; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    # 显式声明，不依赖中间件：JSONP 是脚本、普通 JSON 不是，两者都不允许嗅探
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Map-Proxy"] = "amap-service-host"
    return response


@require_GET
def service_host(request, upstream: str):
    """同源代理入口；SDK 使用 `/_AMapService/`。"""

    # SDK 遥测仅在本地消音：不读取参数、不执行回调，也不占用上游额度。
    if upstream == "v3/log/init":
        response = HttpResponse("/* noop */", content_type="application/javascript; charset=utf-8")
        response["Cache-Control"] = "no-store"
        return response

    cfg = amap_config.load_config()
    if not cfg.service_host_ready:
        return _error("MAP_SERVICE_DISABLED", 503, "地图服务未启用或未配置，未发出任何上游请求。")

    path = f"/{str(upstream).lstrip('/')}"
    if not _path_is_allowed(path):
        return _error("PATH_NOT_ALLOWED", 403, "该官方路径不在允许列表内。")

    coordinate_conversion = path == "/v3/assistant/coordinate/convert"
    params, callback, failure = _collect_params(request, coordinate_conversion=coordinate_conversion)
    if failure is not None:
        return failure

    if not provider_calls.take(cfg.daily_web_service_limit):
        return _error("DAILY_LIMIT_REACHED", 429, "今日调用额度已用尽，未发出上游请求。")

    query: list[tuple[str, str]] = []
    for name, values in params.items():
        if name in LOCAL_ONLY_PARAMS:
            continue
        for value in values:
            query.append((name, value))
    # 平台由服务端强制为 JS（客户端已被校验过），避免被改成别的平台
    for name, value in FORCED_PARAMS.items():
        query.append((name, value))
    # 凭据只在服务端拼接：SDK 用途用公开 JS Key，安全密钥作为 jscode 注入。
    # 私有 Web Service Key 只走后台客户端，不拿来冒充 JS SDK 代理 Key。
    query.append(("key", cfg.js_api_key))
    query.append((INJECTED_PARAM, cfg.js_security_code))
    url = f"{amap_http.AMAP_BASE_URL}{path}?{urlencode(query)}"

    try:
        body = amap_http.request_bytes(url)
    except amap_http.UpstreamError as exc:
        status = 504 if exc.reason in {"UPSTREAM_TIMEOUT", "UPSTREAM_UNREACHABLE"} else 502
        return _error(exc.reason, status, "上游服务不可用，未取得地图数据。")

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _error("UPSTREAM_INVALID_BODY", 502, "上游返回不是可解析的 JSON。")

    return _render(payload, callback)
