"""Network URL safety policy for direct and generic adapters."""
from __future__ import annotations

import ipaddress
import os
from http.client import HTTPMessage
from typing import IO
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import (
    BaseHandler,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

# 开发/测试放行开关（BUG-10 第 3 条）。E2E 需要 http://127.0.0.1:<port>/ 的本地
# 测试流，而 SSRF 防线必须继续拦回环地址 —— 两者冲突只能靠一个开关解决。
# **安全边界（硬性）**：打包版一律忽略本开关，即使环境变量被设成 1。
# 判据必须来自 Electron 主进程注入的 LSC_PACKAGED（取 app.isPackaged）：
# 打包后的 Python 后端不是 frozen（它是内置解释器跑源码），所以不能只看 sys.frozen。
_ENV_DEV_PRIVATE_URLS = "LSC_DEV_ALLOW_PRIVATE_URLS"


def _packaged() -> bool:
    return os.environ.get("LSC_PACKAGED", "").strip() == "1"


def dev_private_urls_allowed() -> bool:
    """是否在**非打包**构建里显式允许私网/回环地址（仅 E2E 与本地开发）。"""
    if _packaged():
        return False
    return os.environ.get(_ENV_DEV_PRIVATE_URLS, "").strip() == "1"


_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data.ec2.internal",
    "metadata",
}


def validate_public_url(url: str) -> tuple[bool, str]:
    """Reject local, loopback, link-local and cloud metadata targets."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False, "仅支持 http/https 公网地址"
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in _BLOCKED_HOSTNAMES:
        return False, "禁止访问本机或云元数据地址"
    # Cover common local/DNS aliases before any network operation. Literal IP
    # checks below handle numeric forms; these suffixes prevent a resolver
    # from bypassing the policy with names such as foo.localhost.
    if hostname.endswith((".localhost", ".local", ".internal")):
        return False, "blocked local or cloud metadata hostname"
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return True, ""
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
        or str(address) == "169.254.169.254"
    ):
        if dev_private_urls_allowed():
            return True, ""
        return False, "禁止访问本地、内网、链路本地或云元数据地址"
    return True, ""


class _NoRedirectHandler(HTTPRedirectHandler):
    """Expose redirect targets without allowing urllib to open them."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        # 返回 None 表示这一跳不再交给 urllib 自动打开，重定向目标由调用方校验。
        return None


def validate_redirect_chain(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout_sec: float = 5.0,
    proxy_url: str = "",
    max_redirects: int = 5,
) -> tuple[bool, str]:
    """Validate redirect targets before handing a direct stream to FFmpeg.

    A media probe still owns HTTP status and codec validation.  This helper
    only follows redirect metadata with a one-byte GET and rejects unsafe
    schemes/loopback/private/metadata targets.  Non-redirect HTTP failures
    are returned as safe so the real probe can report the platform-specific
    failure kind instead of duplicating transport policy here.
    """
    current = str(url or "").strip()
    # build_opener 收任意 BaseHandler：声明成具体子类列表会让 append(ProxyHandler)
    # 与 *展开两处都报错，用公共基类才是它真实的契约。
    opener_handlers: list[BaseHandler] = [_NoRedirectHandler()]
    if proxy_url:
        opener_handlers.append(
            ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    opener = build_opener(*opener_handlers)
    for _hop in range(max(0, int(max_redirects)) + 1):
        safe, reason = validate_public_url(current)
        if not safe:
            return False, reason
        request = Request(
            current,
            headers={
                **dict(headers or {}),
                "Range": "bytes=0-0",
                "Accept": "*/*",
            },
            method="GET",
        )
        try:
            with opener.open(request, timeout=max(0.1, float(timeout_sec))) as response:
                status = int(getattr(response, "status", 200) or 200)
                location = response.headers.get("Location", "")
        except HTTPError as exc:
            status = int(exc.code)
            location = str(exc.headers.get("Location", "") or "")
            if not 300 <= status < 400:
                return True, ""
        except (OSError, ValueError):
            # The real ffprobe/FFmpeg invocation will classify transport
            # failures; do not turn a transient preflight timeout into an
            # authorization or platform parse failure.
            return True, ""

        if not 300 <= status < 400 or not location:
            return True, ""
        current = urljoin(current, location)
    return False, "redirect chain exceeded safety limit"


__all__ = ["validate_public_url", "validate_redirect_chain"]
