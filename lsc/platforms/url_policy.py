"""Network URL safety policy for direct and generic adapters."""
from __future__ import annotations

import ipaddress
import logging
import os
import socket
import threading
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
_log = logging.getLogger(__name__)

_ENV_DEV_PRIVATE_URLS = "LSC_DEV_ALLOW_PRIVATE_URLS"


def _packaged() -> bool:
    return os.environ.get("LSC_PACKAGED", "").strip() == "1"


def dev_private_urls_allowed() -> bool:
    """是否在**非打包**构建里显式允许私网/回环地址（仅 E2E 与本地开发）。"""
    if _packaged():
        return False
    return os.environ.get(_ENV_DEV_PRIVATE_URLS, "").strip() == "1"


# ── 禁止访问的网段 ────────────────────────────────────────────────────
#
# 刻意**不**用 ``ipaddress.is_private``：它把「真正的内网」与「保留/测试网段」
# 混为一谈，于是分不清下面这个真实场景 ——
#
#   本机实测（2026-11-03）：开启 fake-ip 模式的 DNS 代理（Clash / FlClash 等）
#   会把**所有**域名解析到 198.18.0.0/15：pypi.org → 198.18.0.57、
#   github.com → 198.18.0.56。这类工具在用户机上很常见。
#   按 is_private 硬拒的话，装这类代理的用户连任何直播间链接都加不进来。
#
# 所以显式列出「必须阻断」的网段，保留段单独对待（见 _RESERVED_NETWORKS）。
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",          # 本网络
        "10.0.0.0/8",         # 私有 A
        "100.64.0.0/10",      # CGNAT（运营商级 NAT，常被当内网用）
        "127.0.0.0/8",        # 回环
        "169.254.0.0/16",     # 链路本地（含云元数据 169.254.169.254）
        "172.16.0.0/12",      # 私有 B
        "192.168.0.0/16",     # 私有 C
        "::1/128",            # IPv6 回环
        "fc00::/7",           # IPv6 唯一本地
        "fe80::/10",          # IPv6 链路本地
        "ff00::/8",           # IPv6 组播
    )
)

#: 保留段（RFC 5737 / RFC 2544 等）。DNS 代理的 fake-ip 常用 198.18.0.0/15。
#:
#: **安全决策（2026-11-03）**：默认**阻断**。原本考虑放行以免误伤 fake-ip
#: 代理用户（Clash 等会把所有域名解析到 198.18.0.0/15），但实测发现放行后
#: ``a.127.0.0.1.nip.io`` 这类"解析到内网"的域名也会一并通过 —— 在 fake-ip
#: 环境下所有目标看起来都一样，放行等于 SSRF 防护整体失效。
#: 因此默认取安全侧，需要时用 ``LSC_ALLOW_RESERVED_HOSTS=1`` 显式放宽
#: （放行时打 WARNING 并计数）。
_RESERVED_NETWORKS = (
    ipaddress.ip_network("192.0.0.0/24"),     # IETF 协议分配
    ipaddress.ip_network("192.0.2.0/24"),     # TEST-NET-1
    ipaddress.ip_network("198.18.0.0/15"),    # 基准测试 / 常见 fake-ip 池
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),   # TEST-NET-3
    ipaddress.ip_network("240.0.0.0/4"),      # 保留（含 255.255.255.255）
)

#: 保留段放行计数（可观测出口；set_public_url_policy 与诊断可读）。
_reserved_hits: dict[str, int] = {}
_reserved_hits_lock = threading.Lock()


def reserved_network_hits() -> dict[str, int]:
    """返回「保留段放行」的累计计数，供诊断出口展示。"""
    with _reserved_hits_lock:
        return dict(_reserved_hits)


def _note_reserved_hit(address: str, hostname: str) -> None:
    """记录一次保留段放行 —— 放行可以，但必须留痕。"""
    with _reserved_hits_lock:
        _reserved_hits[address] = _reserved_hits.get(address, 0) + 1
        first = _reserved_hits[address] == 1
    if first:
        _log.warning(
            "放行保留网段地址 %s（主机 %s）：通常是 fake-ip DNS 代理所致。"
            "如需收紧，设 LSC_BLOCK_RESERVED_IP=1",
            address,
            hostname,
        )


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _address_is_blocked(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    hostname: str = "",
) -> bool:
    """单个 IP 是否属于禁止访问的范围（含云元数据）。

    私有 / 回环 / 链路本地一律阻断；保留段按上述安全决策默认放行并计数。
    """
    if str(address) == "169.254.169.254":
        return True
    if any(address in net for net in _BLOCKED_NETWORKS):
        return True
    if any(address in net for net in _RESERVED_NETWORKS):
        # 默认阻断。fake-ip 代理会把**所有**域名（含 a.127.0.0.1.nip.io）
        # 都解析到保留段，所以「放行保留段」在那种环境下等于 SSRF 防护整体失效
        # （2026-11-03 实测：放行后 nip.io 直接通过）。
        # 因此默认取安全侧；确实需要（如自建 fake-ip 代理做本地测试）时
        # 显式设 LSC_ALLOW_RESERVED_HOSTS=1，并由 _note_reserved_hit 留痕。
        if not _env_flag("LSC_ALLOW_RESERVED_HOSTS"):
            return True
        _note_reserved_hit(str(address), hostname)
        return False
    return bool(address.is_unspecified or address.is_multicast)


def _resolve_all_public(hostname: str, port: int) -> tuple[bool, str, tuple[str, ...]]:
    """解析 hostname 的**全部** A/AAAA 记录，要求每一条都是公网地址。

    这是 BUG-10 的核心：旧实现只对「字面 IP」做私网判定，普通域名直接
    ``return True``。于是 ``a.127.0.0.1.nip.io`` 这类"解析到内网"的域名
    一路放行（实机复现过：可直接拉到本机 HTTP 服务）。

    返回 ``(ok, reason, ips)``。解析失败视为**不安全** —— 宁可让平台解析
    报出真实错误，也不要放行一个我们无法判定归属的目标。
    """
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        return False, f"域名解析失败，无法确认目标地址: {exc}", ()
    ips = tuple(sorted({str(info[4][0]) for info in infos}))
    if not ips:
        return False, "域名未解析到任何地址", ()
    for raw in ips:
        # IPv6 可能带 zone id（fe80::1%eth0），ip_address 不接受
        candidate = raw.split("%")[0]
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            return False, f"无法识别的解析结果: {raw}", ips
        if _address_is_blocked(address, hostname=hostname) and not dev_private_urls_allowed():
            return False, "禁止访问本地、内网、链路本地或云元数据地址", ips
    return True, "", ips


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
        # 普通域名：必须解析后逐条校验全部 A/AAAA 记录（BUG-10）。
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        ok, reason, _ips = _resolve_all_public(hostname, port)
        if not ok:
            return False, reason
        return True, ""
    if _address_is_blocked(address, hostname=hostname):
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
