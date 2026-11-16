"""传输层：真实 HTTP 与测试用 mock。

- 真实传输只允许官方 HTTPS 主机、**拒绝跨主机重定向**、**无隐式重试**；
- 连接超时（socket）与整个请求的墙钟 deadline **分别生效**：逐块读取时检查 deadline，
  慢读也会被中止；
- mock 传输由服务端显式注入，**不能由请求字段切换**；每条记录带 `source` 标记。
"""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .errors import AiHttpError, AiTimeout
from .redact import redact

SOURCE_LIVE = "live"
SOURCE_MOCK = "mock"
READ_CHUNK = 8192


@dataclass(frozen=True)
class RawCall:
    source: str
    status_code: int
    body_text: str
    truncated: bool
    duration_ms: int
    request_excerpt: str = ""
    request_id: str = ""
    error_code: str = ""

    @property
    def ok(self) -> bool:
        return self.status_code == 200 and not self.error_code

    def safe_headers(self) -> dict:
        return {"x-request-id": self.request_id} if self.request_id else {}


@dataclass(frozen=True)
class MockResponse:
    """脚本化响应：body 为对象时序列化为 JSON。"""

    status_code: int = 200
    body: object = None
    delay_seconds: float = 0.0
    raw_text: str | None = None
    request_id: str = "mock-request"
    raise_timeout: bool = False
    raise_http: bool = False
    headers: dict = field(default_factory=dict)

    def as_text(self) -> str:
        if self.raw_text is not None:
            return self.raw_text
        return json.dumps(self.body if self.body is not None else {}, ensure_ascii=False)


class _SameHostOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """只允许同主机重定向；跨主机一律拒绝。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        target = urllib.parse.urlparse(newurl)
        origin = urllib.parse.urlparse(req.full_url)
        if target.hostname != origin.hostname:
            raise AiHttpError("拒绝跨主机重定向。", to_host=target.hostname or "")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HttpTransport:
    """标准库 HTTP 传输：不引入 SDK、不做隐式重试、不读系统代理。"""

    name = SOURCE_LIVE

    def __init__(self) -> None:
        # 显式构造 opener 并清空代理：代理不可来自用户请求或系统环境
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _SameHostOnlyRedirect(),
        )

    def post_json(
        self,
        url: str,
        headers: dict,
        payload: dict,
        *,
        timeout: float,
        max_bytes: int,
        connect_timeout: float | None = None,
    ) -> RawCall:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=body, method="POST")
        for key, value in headers.items():
            request.add_header(key, value)
        request.add_header("Content-Type", "application/json")

        socket_timeout = float(connect_timeout or timeout)
        started = time.monotonic()
        deadline = started + float(timeout)
        request_excerpt = redact(body.decode("utf-8", errors="replace"), limit=800)
        try:
            with self._opener.open(request, timeout=socket_timeout) as response:
                chunks: list[bytes] = []
                total = 0
                truncated = False
                while True:
                    if time.monotonic() > deadline:
                        raise AiTimeout("整个请求的墙钟上限已到，读取中止（未做隐式重试）。")
                    chunk = response.read(READ_CHUNK)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        truncated = True
                        break
                if time.monotonic() > deadline:
                    # 慢读或迟到 EOF：整段请求已超过墙钟上限，不能当作成功返回
                    raise AiTimeout("整个请求的墙钟上限已到，读取中止（未做隐式重试）。")
                text = b"".join(chunks)[:max_bytes].decode("utf-8", errors="replace")
                return RawCall(
                    source=SOURCE_LIVE,
                    status_code=response.getcode(),
                    body_text=text,
                    truncated=truncated,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    request_excerpt=request_excerpt,
                    request_id=str(response.headers.get("x-request-id", "") or ""),
                )
        except urllib.error.HTTPError as exc:
            text = ""
            try:
                text = exc.read(max_bytes).decode("utf-8", errors="replace") if exc.fp else ""
            except Exception:  # noqa: BLE001 - 读错误体失败不应掩盖原始 HTTP 状态
                text = ""
            return RawCall(
                source=SOURCE_LIVE,
                status_code=int(exc.code),
                body_text=text,
                truncated=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                request_excerpt=request_excerpt,
                error_code="AI_HTTP_ERROR",
            )
        except AiTimeout:
            raise
        except TimeoutError as exc:
            raise AiTimeout("连接或读取超时（未做隐式重试）。", elapsed_ms=int((time.monotonic() - started) * 1000)) from exc
        except AiHttpError:
            raise
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError):
                raise AiTimeout("连接或读取超时（未做隐式重试）。") from exc
            raise AiHttpError(f"网络不可用：{redact(reason)}") from exc


class MockTransport:
    """测试用传输：按顺序返回脚本化响应；显式标记 source=mock。"""

    name = SOURCE_MOCK

    def __init__(self, responses: list[MockResponse] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def queue(self, *responses: MockResponse) -> "MockTransport":
        self.responses.extend(responses)
        return self

    def post_json(
        self,
        url: str,
        headers: dict,
        payload: dict,
        *,
        timeout: float,
        max_bytes: int,
        connect_timeout: float | None = None,
    ) -> RawCall:
        self.calls.append({"url": url, "headers": dict(headers), "payload": payload})
        if not self.responses:
            return RawCall(
                source=SOURCE_MOCK,
                status_code=500,
                body_text="{}",
                truncated=False,
                duration_ms=0,
                error_code="AI_HTTP_ERROR",
            )
        scripted = self.responses.pop(0)
        if scripted.delay_seconds:
            time.sleep(scripted.delay_seconds)
        if scripted.raise_timeout:
            raise AiTimeout("调用超时（mock）。")
        if scripted.raise_http:
            raise AiHttpError("网络不可用（mock）。")
        text = scripted.as_text()
        truncated = len(text.encode("utf-8")) > max_bytes
        return RawCall(
            source=SOURCE_MOCK,
            status_code=scripted.status_code,
            body_text=text if not truncated else text[:max_bytes],
            truncated=truncated,
            duration_ms=int(scripted.delay_seconds * 1000),
            request_excerpt=redact(json.dumps(payload, ensure_ascii=False), limit=800),
            request_id=scripted.request_id,
            error_code="" if scripted.status_code == 200 else "AI_HTTP_ERROR",
        )


__all__ = [
    "HttpTransport",
    "MockResponse",
    "MockTransport",
    "RawCall",
    "SOURCE_LIVE",
    "SOURCE_MOCK",
]
