"""Network URL safety policy for direct and generic adapters."""
from __future__ import annotations

import ipaddress
import logging
import os
import socket
import sys
from http.client import HTTPMessage
from typing import IO, Literal
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import (
    BaseHandler,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

_logger = logging.getLogger(__name__)

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data.ec2.internal",
    "metadata",
}


_DEV_ALLOW_WARNED = False

# 代理 fake-ip / RFC 2544 benchmarking 段（Clash/Surge 默认 fake-ip-range）。
# 该段既非回环也非内网：无代理时操作系统对该段无路由、连接直接失败，不构成 SSRF；
# 有代理时流量被转发到公网，等价于正常上网能力、不越过原有边界。
# 因此按"公网"放行不会削弱本机/内网防护，而拒绝会让大量国内代理用户所有平台链接失效。
_PROXY_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_FAKE_IP_WARNED = False


def _is_packaged() -> bool:
    return os.environ.get("LSC_PACKAGED") == "1" or getattr(sys, "frozen", False)


def _dev_allow_private() -> bool:
    global _DEV_ALLOW_WARNED  # noqa: PLW0603
    if os.environ.get("LSC_DEV_ALLOW_PRIVATE_URLS") != "1":
        return False
    if _is_packaged():
        return False
    if not _DEV_ALLOW_WARNED:
        _logger.warning("已允许私网地址，仅限开发环境")
        _DEV_ALLOW_WARNED = True
    return True


def _is_safe_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if str(address) == "169.254.169.254":
        return False
    if isinstance(address, ipaddress.IPv4Address) and address in _PROXY_FAKE_IP_NET:
        return True
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
        or address.is_multicast
    )


def _resolve_and_check(
    hostname: str,
) -> tuple[bool, str, Literal["ok", "private", "dns_error", "bad_address"]]:
    """Resolve *hostname* and verify every returned address is public.

    Returns a structured ``(ok, reason, kind)`` so callers can branch on
    *kind* instead of matching human-readable reason strings.
    """
    global _FAKE_IP_WARNED  # noqa: PLW0603
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return False, f"域名解析失败: {exc}", "dns_error"
    if not infos:
        return False, "域名解析无结果", "dns_error"
    saw_fake_ip = False
    for info in infos:
        # getaddrinfo 的 sockaddr 首元素在类型存根里是 str | int（IPv6 带 scope id 等形态），
        # 先 str() 再剥离 %scope，避免对 int 调用 .split。
        raw_addr = str(info[4][0])
        addr_str = raw_addr.split("%")[0]
        try:
            address = ipaddress.ip_address(addr_str)
        except ValueError:
            return False, f"无法识别的地址: {raw_addr}", "bad_address"
        if (
            isinstance(address, ipaddress.IPv4Address)
            and address in _PROXY_FAKE_IP_NET
        ):
            saw_fake_ip = True
            continue
        if not _is_safe_address(address):
            return False, "禁止访问本地、内网、链路本地或云元数据地址", "private"
    if saw_fake_ip and not _FAKE_IP_WARNED:
        _logger.warning(
            "检测到域名解析到代理 fake-ip 段（198.18.0.0/15），"
            "已按公网放行；该段不能用于访问本机/内网"
        )
        _FAKE_IP_WARNED = True
    return True, "", "ok"


def validate_url_syntax(url: str) -> tuple[bool, str]:
    """只查协议/主机形态与**字面**地址的校验，**绝不做 DNS**。

    给「平台识别」（can_handle）这类不该依赖网络状态的场景用。
    2026-12-10 CI 实测：CI 里 cdn.example.com 不解析 ⇒ DirectAdapter.can_handle
    直接 False ⇒ registry 扫完整张表都无人接手 ⇒ 平台变 unknown。也就是说
    **一次 DNS 抖动就能让所有直链被判成"不认识的平台"**，用户侧表现为
    「链接无效/无法解析」，与真实原因无关。

    这里只回答「这串 URL 在语法上是不是一个公网 http(s) 目标」；
    真正的 SSRF 防护仍在连接前一步的 validate_public_url 执行。
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False, "仅支持 http/https 公网地址"
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in _BLOCKED_HOSTNAMES:
        return False, "禁止访问本机或云元数据地址"
    if hostname.endswith((".localhost", ".local", ".internal")):
        return False, "blocked local or cloud metadata hostname"
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        # 域名：语法合格即可，解析留给连接时。
        return True, ""
    if _is_safe_address(address):
        return True, ""
    if _dev_allow_private():
        return True, ""
    return False, "禁止访问本地、内网、链路本地或云元数据地址"


def validate_stream_candidate(url: str) -> tuple[bool, str]:
    """候选流地址校验：**DNS 解析失败不判不安全**。

    与 validate_public_url 只差一处：解析失败时放行（记 DEBUG）。
    内网/回环/链路本地/元数据**仍然一律拒绝** —— 那与 DNS 是否可用无关，
    SSRF 防护不打折；放行的只是"现在解析不出来"这一种情况，真实连通性
    由 probe / FFmpeg 的实际连接去回答。

    为什么需要它：候选过滤发生在解析阶段，DNS 抖动一次就会把所有候选
    丢光，上层报成 NO_STREAM_CANDIDATE（用户读到的是"未找到可用的
    直播流候选"，等价于"主播没开播"），把网络故障伪装成业务状态。
    """
    parsed = urlparse((url or "").strip())
    safe, reason = validate_url_syntax(url)
    if not safe:
        return False, reason
    hostname = (parsed.hostname or "").rstrip(".").lower()
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        ok, reason, kind = _resolve_and_check(hostname)
        if ok:
            return True, ""
        if kind == "dns_error":
            _logger.debug("候选域名暂不可解析，放行交给连接期判定: %s", hostname)
            return True, ""
        if kind == "private" and _dev_allow_private():
            return True, ""
        return False, reason
    return True, ""


def validate_public_url(url: str) -> tuple[bool, str]:
    """Reject local, loopback, link-local and cloud metadata targets."""
    parsed = urlparse((url or "").strip())
    safe, reason = validate_url_syntax(url)
    if not safe:
        return False, reason
    hostname = (parsed.hostname or "").rstrip(".").lower()
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        ok, reason, kind = _resolve_and_check(hostname)
        if ok:
            return True, ""
        if kind == "private" and _dev_allow_private():
            return True, ""
        return False, reason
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




def resolve_redirect_target(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout_sec: float = 8.0,
    proxy_url: str = "",
    max_redirects: int = 5,
) -> tuple[str, str]:
    """把短链解析成最终地址，返回 ``(final_url, error)``。

    与 :func:`validate_redirect_chain` 的区别：那个只回答「这串跳转安全吗」，
    这个要把**最终落点**交回调用方 —— 平台短链（``v.douyin.com/xxx``、
    ``b23.tv/xxx``）必须先解析出真实直播间地址，才能交给对应适配器解析。

    安全语义与 ``validate_redirect_chain`` 完全一致：**每一跳**都先过
    :func:`validate_public_url`（拒绝本地/内网/元数据地址），再发请求；
    urllib 被禁止自动跟随（``_NoRedirectHandler``），避免绕过校验。
    无重定向时返回入参本身；解析失败返回空串 + 原因（调用方可降级）。
    """
    current = str(url or "").strip()
    if not current:
        return "", "empty url"
    opener_handlers: list[BaseHandler] = [_NoRedirectHandler()]
    if proxy_url:
        opener_handlers.append(ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = build_opener(*opener_handlers)
    request_headers = {
        **dict(headers or {}),
        "Accept": "text/html,application/xhtml+xml,*/*",
    }
    for _hop in range(max(0, int(max_redirects)) + 1):
        safe, reason = validate_public_url(current)
        if not safe:
            return "", reason
        # HEAD 更省流量；部分 CDN 不支持 HEAD，回落到 `Range: bytes=0-0` 的 GET。
        try:
            with opener.open(
                Request(current, headers=request_headers, method="HEAD"),
                timeout=max(0.1, float(timeout_sec)),
            ) as response:
                status = int(getattr(response, "status", 200) or 200)
                location = response.headers.get("Location", "")
        except HTTPError as exc:
            status = int(exc.code)
            location = str(exc.headers.get("Location", "") or "")
        except (OSError, ValueError) as exc:
            return "", f"redirect probe failed: {exc}"
        if not 300 <= status < 400 or not location:
            return current, ""
        current = urljoin(current, location)
    return "", "redirect chain exceeded safety limit"

__all__ = [
    "resolve_redirect_target",
    "validate_public_url",
    "validate_redirect_chain",
    "validate_stream_candidate",
    "validate_url_syntax",
]
