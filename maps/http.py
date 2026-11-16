"""出网封装：固定官方主机、固定协议、有超时与响应大小上限。

这里**只**允许访问高德官方 HTTPS 主机；任何其它主机一律拒绝，避免本模块被当成
通用出网工具。测试与探针通过替换 `request_bytes` 完全屏蔽真实网络。
"""

from __future__ import annotations

import urllib.error
import urllib.request

#: 允许的上游主机（固定，不来自请求参数、不来自配置）
AMAP_HOST = "restapi.amap.com"
AMAP_BASE_URL = f"https://{AMAP_HOST}"

DEFAULT_TIMEOUT_SECONDS = 6.0
MAX_RESPONSE_BYTES = 256 * 1024


class UpstreamError(Exception):
    """上游失败的**结构化**原因；不携带上游正文，避免把敏感内容带进异常链。"""

    def __init__(self, reason: str, status: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class _BlockRedirects(urllib.request.HTTPRedirectHandler):
    """**禁止任何重定向**：跨主机、协议降级、二次外发都在这里被拦下。

    固定官方 HTTPS 目的地不能只检查初始 URL 字符串：一旦跟随 302 就可能被引到别处，
    所以这里既阻止跟随，也在拿到响应后复核最终地址仍是官方主机。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise UpstreamError("UPSTREAM_REDIRECT_BLOCKED")


def request_bytes(url: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS, max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    """按固定主机与协议取回响应正文；不发送 cookie/auth，**不跟随重定向**。"""

    if not url.startswith(f"https://{AMAP_HOST}/"):
        raise UpstreamError("HOST_NOT_ALLOWED")
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    opener = urllib.request.build_opener(_BlockRedirects)
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise UpstreamError("UPSTREAM_STATUS", status=response.status)
            # 固定官方 HTTPS 目的地不能只检查初始字符串：拿到响应后再复核最终地址
            final_url = response.geturl()
            if not final_url.startswith(f"https://{AMAP_HOST}/"):
                raise UpstreamError("UPSTREAM_REDIRECT_BLOCKED")
            body = response.read(max_bytes + 1)
    except UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        raise UpstreamError("UPSTREAM_STATUS", status=exc.code) from None
    except TimeoutError:
        raise UpstreamError("UPSTREAM_TIMEOUT") from None
    except urllib.error.URLError:
        raise UpstreamError("UPSTREAM_UNREACHABLE") from None
    if len(body) > max_bytes:
        raise UpstreamError("UPSTREAM_TOO_LARGE")
    return body
