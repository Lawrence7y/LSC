"""Core platform adapter primitives."""
from __future__ import annotations

import abc
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPMessage
from typing import IO, Any, Protocol
from urllib.parse import urlencode, urlparse
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)
from urllib.response import addinfourl

from lsc.utils.coerce import try_float

from .redaction import redact_text, redact_url

ERROR_UNSUPPORTED_URL = "unsupported_url"
ERROR_OFFLINE = "offline"
ERROR_RESTRICTED = "restricted"
ERROR_PARSE_FAILED = "parse_failed"
# 平台侧结构变更（页面/接口字段不再是解析器假设的样子）—— 与"网络失败"必须区分：
# 前者重试与让用户查网络都没用，只有更新解析规则才能恢复。见 registry.parse_stream 的分类。
ERROR_PARSER_STALE = "parser_stale"

# 平台降级观测的稳定 kind（经 diagnostics.note_degradation 汇总到 platform_degradation）。
DEGRADATION_PARSER_STALE = "parser_stale"
DEGRADATION_SCHEMA_CHANGED = "schema_changed"

_log = logging.getLogger(__name__)


def extract_http_status(value: object) -> int | None:
    """Return an HTTP status code carried by an exception or error text."""
    if value is None:
        return None
    for attr in ("code", "status", "status_code"):
        raw = getattr(value, attr, None)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    match = re.search(r"\b(?:HTTP\s*(?:error\s*)?)?([45]\d\d)\b", str(value), re.IGNORECASE)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def detect_http_auth_rejection(value: object) -> int | None:
    """Return 401/403 when a platform response rejected our credentials/signature."""
    status = extract_http_status(value)
    if status in (401, 403):
        return status
    text = str(value or "").lower()
    if "unauthorized" in text:
        return 401
    if "forbidden" in text:
        return 403
    return None


def note_parser_degradation(platform: str, kind: str, *, reason: str) -> bool:
    """Record a structured platform degradation event via the shared diagnostics hook."""
    from . import diagnostics as _platform_diagnostics

    first = _platform_diagnostics.note_degradation(platform, kind, reason=reason)
    if first:
        _log.warning(
            "平台解析降级 platform=%s kind=%s reason=%s",
            platform,
            kind,
            reason,
        )
    return first


def note_parser_stale(platform: str, *, reason: str) -> bool:
    """Record a parser_stale degradation (anti-bot/signature/persistedQuery rejection)."""
    return note_parser_degradation(platform, DEGRADATION_PARSER_STALE, reason=reason)


def note_schema_changed(platform: str, *, reason: str) -> bool:
    """Record a schema_changed degradation (missing/renamed JSON keys, broken SSR)."""
    return note_parser_degradation(platform, DEGRADATION_SCHEMA_CHANGED, reason=reason)


def missing_expected_keys(payload: object, expected: Iterable[str]) -> tuple[str, ...]:
    """Return expected keys absent from a JSON object payload."""
    if not isinstance(payload, Mapping):
        return tuple(expected)
    return tuple(key for key in expected if key not in payload)

# Unified HTTP defaults for all platform adapters.
DEFAULT_HTTP_TIMEOUT = 12  # seconds per attempt
DEFAULT_HTTP_RETRIES = 2   # extra attempts after the first
DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def _is_private_ip(hostname: str) -> bool:
    """检查主机名是否解析为私有/内网 IP（SSRF 防护）。

    仅阻止真正的私有/内网地址：
    - RFC 1918 私有地址（10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16）
    - loopback（127.0.0.0/8）
    - link-local（169.254.0.0/16）

    注意：不阻止 198.18.0.0/15 等保留地址，因为部分网络环境（企业代理/VPN）
    会使用这类地址作为合法网关，且实际 HTTP 请求可以正常到达。
    """
    import ipaddress
    import socket

    # 明确定义的私有网络范围（仅 RFC 1918 + loopback + link-local）
    _PRIVATE_NETWORKS = [
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("127.0.0.0/8"),
        ipaddress.ip_network("169.254.0.0/16"),
    ]
    try:
        addr_info = socket.getaddrinfo(hostname, None)
        for _family, _, _, _, sockaddr in addr_info:
            ip = ipaddress.ip_address(sockaddr[0])
            for network in _PRIVATE_NETWORKS:
                if ip in network:
                    return True
    except Exception:
        # DNS 失败不是内网。fail-closed 会把瞬时解析失败伪装成 SSRF，
        # 调用方再把「不允许访问内网」误判成主播下播并永久停录。
        return False
    return False


def _validate_network_url(url: str) -> None:
    """Validate every URL before it is requested, including redirects."""
    from .url_policy import validate_public_url

    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Only public HTTP/HTTPS URLs are supported, got: {url}")
    safe, reason = validate_public_url(url)
    if not safe:
        raise ValueError(reason)
    if _is_private_ip(parsed.hostname):
        raise ValueError(f"Access to private/internal IP is forbidden: {parsed.hostname}")


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Reject unsafe redirect targets before urllib opens the next hop."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        _validate_network_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# 默认 opener 显式空 ProxyHandler：禁止隐式采用 env/注册表系统代理。
# 2026-09-13 真机：注册表代理指向已死端口时，build_opener 的默认 ProxyHandler
# 让全平台解析集体报 [WinError 10061]（文案还是"网络错误"，极易误判）。
# 代理只走调用方显式传入的 scoped proxy_url（_opener_for_proxy）。
_SAFE_OPENER = build_opener(
    _SafeRedirectHandler(),
    ProxyHandler({}),
)


def _opener_for_proxy(proxy_url: str = "") -> OpenerDirector:
    """Build a safe redirect-checking opener with an optional scoped proxy."""
    proxy = str(proxy_url or "").strip()
    if not proxy:
        return _SAFE_OPENER
    parsed = urlparse(proxy)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("network proxy must be an explicit proxy URL")
    return build_opener(
        _SafeRedirectHandler(),
        ProxyHandler({"http": proxy, "https": proxy}),
    )


def fetch_url(url: str, *, headers: dict[str, str] | None = None,
              timeout: int = DEFAULT_HTTP_TIMEOUT,
              retries: int = DEFAULT_HTTP_RETRIES,
              proxy_url: str = "",
              data: bytes | None = None,
              method: str | None = None) -> str:
    """Fetch a URL with unified timeout and retry policy.

    Returns the response body as text. Raises on final failure.
    ``data`` / ``method`` are optional and enable JSON POST style calls
    (e.g. the Twitch GQL endpoint) through the same SSRF-checked opener.
    """
    # 安全检查：只允许 HTTP/HTTPS 协议
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Only HTTP/HTTPS URLs are supported, got: {url}")

    # SSRF 防护：拒绝访问私有/内网 IP
    from urllib.parse import urlparse
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    if _is_private_ip(hostname):
        raise ValueError(f"Access to private/internal IP is forbidden: {hostname}")

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            request = Request(url, data=data, headers=headers or {}, method=method)
            with _opener_for_proxy(proxy_url).open(request, timeout=timeout) as response:
                final_url = response.geturl() or url
                _validate_network_url(final_url)
                raw_bytes: bytes = response.read()
                return raw_bytes.decode("utf-8", errors="replace")
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                wait = 0.5 * (attempt + 1)
                _log.debug("fetch_url retry %d/%d for %s: %s", attempt + 1, retries, redact_url(url), redact_text(exc))
                time.sleep(wait)
    raise last_exc  # type: ignore[misc]


def open_http_stream(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
    proxy_url: str = "",
) -> addinfourl:
    """Open a public HTTP(S) URL for binary streaming. Caller must close."""
    _validate_network_url(url)
    request = Request(url, headers=headers or {})
    response: addinfourl = _opener_for_proxy(proxy_url).open(request, timeout=timeout)
    try:
        _validate_network_url(response.geturl() or url)
    except Exception:
        response.close()
        raise
    return response



def fetch_json(url: str, *, headers: dict[str, str] | None = None,
               params: dict[str, str] | None = None,
               timeout: int = DEFAULT_HTTP_TIMEOUT,
               retries: int = DEFAULT_HTTP_RETRIES,
               proxy_url: str = "") -> dict[str, Any]:
    """Fetch a URL and parse JSON response with unified timeout/retry."""
    import json
    query = urlencode(params or {})
    request_url = f"{url}?{query}" if query else url
    body = fetch_url(
        request_url,
        headers=headers,
        timeout=timeout,
        retries=retries,
        proxy_url=proxy_url,
    )
    data = json.loads(body)
    return data if isinstance(data, dict) else {}


def fetch_head(url: str, *, headers: dict[str, str] | None = None,
               timeout: int = DEFAULT_HTTP_TIMEOUT,
               retries: int = DEFAULT_HTTP_RETRIES,
               proxy_url: str = "") -> str:
    """Issue a HEAD request and return the final URL after redirects.

    Useful for expanding short links without downloading the response body.
    Returns the original URL if no redirect occurred or on final failure.
    """
    # 安全检查：只允许 HTTP/HTTPS 协议
    if not url.startswith(("http://", "https://")):
        _log.warning("fetch_head called with non-HTTP URL: %s", redact_url(url))
        return url
    try:
        _validate_network_url(url)
    except ValueError:
        return url

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            request = Request(url, headers=headers or {}, method="HEAD")
            with _opener_for_proxy(proxy_url).open(request, timeout=timeout) as response:
                final_url = response.geturl() or url
                try:
                    _validate_network_url(final_url)
                except ValueError:
                    return url
                return final_url
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                wait = 0.5 * (attempt + 1)
                _log.debug("fetch_head retry %d/%d for %s: %s", attempt + 1, retries, redact_url(url), redact_text(exc))
                time.sleep(wait)
    _log.debug("fetch_head failed for %s: %s", redact_url(url), redact_text(last_exc))
    return url


def extract_json_after_marker(
    html: str,
    marker: str,
    *,
    sanitize: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Extract a JSON object immediately following ``marker`` in ``html``.

    The function searches for the first ``{`` after the marker and parses
    the matching JSON object. If ``sanitize`` is provided, it is applied to
    the raw text before JSON parsing (useful for replacing ``undefined``
    literals with ``null``).

    Returns ``None`` if the marker or a valid JSON object is not found.
    """
    import json

    marker_index = html.find(marker)
    if marker_index < 0:
        return None

    brace_index = html.find("{", marker_index)
    if brace_index < 0:
        return None

    payload = html[brace_index:]
    if sanitize is not None:
        payload = sanitize(payload)

    try:
        decoder = json.JSONDecoder()
        data, _ = decoder.raw_decode(payload)
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


def extract_braced_block(html: str, start_index: int) -> str:
    """Return the brace-balanced block starting at ``start_index``.

    Respects double-quoted strings and backslash escapes. Returns an empty
    string if no balanced block can be found.
    """
    if start_index >= len(html) or html[start_index] != "{":
        return ""

    depth = 0
    in_str = False
    esc = False
    for i in range(start_index, len(html)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start_index : i + 1]
    return ""


def sanitize_undefined_to_null(text: str) -> str:
    """Replace JavaScript ``undefined`` literals with JSON ``null``."""
    return re.sub(r"\bundefined\b", "null", text)


def normalize_stream_request_headers(
    headers: Mapping[str, str] | None,
    *,
    platform: str = "",
    auth_mode: str | None = None,
) -> dict[str, str]:
    """Normalize probe/ingest request headers according to platform ``auth_mode``.

    ``auth_mode == "cookie"`` platforms need Cookie for stream auth, so a
    non-empty Cookie header is preserved. Anonymous/signed platforms omit
    Cookie cleanly. Empty values are always dropped so no blank header is sent.
    """
    mode = str(auth_mode or "").strip().lower()
    if not mode and platform:
        try:
            from .capabilities import get_platform_capabilities

            mode = str(get_platform_capabilities(platform).auth_mode or "").strip().lower()
        except Exception:
            mode = ""
    keep_cookie = mode in {"", "cookie"}
    normalized: dict[str, str] = {}
    for key, value in (headers or {}).items():
        key_text = str(key).replace("\r", "").replace("\n", "").strip()
        value_text = str(value).replace("\r", "").replace("\n", "").strip()
        if not key_text or not value_text:
            continue
        if key_text.lower() == "cookie" and not keep_cookie:
            continue
        normalized[key_text] = value_text
    return normalized


def headers_to_ffmpeg_input_args(
    headers: dict[str, str] | None,
    *,
    platform: str = "",
    auth_mode: str | None = None,
) -> list[str]:
    """Convert request headers to FFmpeg input arguments.

    Cookie handling is unified with ``PlatformCapabilities.auth_mode``:
    cookie-auth platforms keep a non-empty Cookie so probe and ingest use the
    same authenticated header set; anonymous/signed platforms omit it cleanly.
    Legacy probe/ingest callers that do not pass a platform consume headers
    already normalized by the resolver, so a present Cookie is preserved.
    """
    # FFmpeg libavformat/http.c 对 -headers 参数有硬限制：旧版（≤7.x）为
    # 32768 字节，新版（8.x master，如 BtbN 2026-08 内置构建）收紧到 4096
    # 字节，超限直接报 "overlong headers" + EINVAL（code -22）。
    # 实测内置 FFmpeg：4000B 通过、8192B 触发。取 3800 上限：低于 4096 留
    # 余量，同时保住抖音/B站等平台的完整 Cookie（2067B 实测被 2048 误杀）；
    # UA 走独立的 -user_agent，不占此预算。
    _FFMPEG_HEADERS_MAX_BYTES = 3800

    clean_headers = normalize_stream_request_headers(
        headers,
        platform=platform,
        auth_mode=auth_mode,
    )
    if not clean_headers:
        return []

    user_agent = ""
    for key, value in clean_headers.items():
        if key.lower() == "user-agent" and not user_agent:
            user_agent = value

    def _blob_for(hdrs: dict[str, str]) -> str:
        return "".join(f"{key}: {value}\r\n" for key, value in hdrs.items())

    header_blob = _blob_for(clean_headers)
    blob_bytes = len(header_blob.encode("utf-8", errors="replace"))
    if blob_bytes > _FFMPEG_HEADERS_MAX_BYTES:
        # 超限保护：先逐项丢弃最长的非 Cookie 头，保住拉流鉴权所需的 Cookie；
        # 仍然超限才丢 Cookie，绝不让 FFmpeg 因 "overlong headers" 直接失败。
        dropped: list[str] = []
        trimmed = dict(clean_headers)
        header_blob = ""
        while trimmed:
            candidate = _blob_for(trimmed)
            if len(candidate.encode("utf-8", errors="replace")) <= _FFMPEG_HEADERS_MAX_BYTES:
                header_blob = candidate
                break
            non_cookie = [key for key in trimmed if key.lower() != "cookie"]
            if non_cookie:
                longest = max(non_cookie, key=lambda key: len(trimmed[key]))
            else:
                longest = max(trimmed, key=lambda key: len(trimmed[key]))
            dropped.append(longest)
            del trimmed[longest]
        if dropped:
            _log.warning(
                "FFmpeg -headers 超长（%d 字节 > %dB 限制），已丢弃: %s",
                blob_bytes,
                _FFMPEG_HEADERS_MAX_BYTES,
                ", ".join(dropped),
            )

    args: list[str] = []
    if user_agent:
        # FFmpeg HTTP ignores User-Agent inside -headers and sends Lavf/* unless
        # this dedicated option is set.
        args.extend(["-user_agent", user_agent])
    if header_blob:
        args.extend(["-headers", header_blob])
    return args


def network_timeout_args(
    network_context: Mapping[str, object] | None = None,
    *,
    default_connect_sec: float = 10.0,
    default_read_sec: float = 15.0,
) -> list[str]:
    """Build bounded FFmpeg network timeout arguments from one request context.

    ``connect_timeout_sec`` and ``read_timeout_sec`` are deliberately kept in
    the non-secret network context so ffprobe and the real ingest process can
    consume the same timeout policy.  A single ``timeout_sec`` is accepted as
    a convenient override for both phases.  Values are clamped to prevent a
    malformed platform response from disabling the deadline entirely.
    """
    # 本地拷贝，不动 `Mapping[str, object]` 这条对外契约；只是让下面的
    # float()/int() 取值不必每处再 cast 一次。
    context: dict[str, Any] = dict(network_context or {})

    def _value(key: str, fallback: float) -> float:
        raw = context.get(key, fallback)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = fallback
        return max(0.1, min(300.0, value))

    shared = context.get("timeout_sec")
    shared_value = try_float(shared) if shared not in (None, "") else None
    connect_default = shared_value if shared_value is not None else default_connect_sec
    read_default = shared_value if shared_value is not None else default_read_sec
    connect_sec = _value("connect_timeout_sec", connect_default)
    read_sec = _value("read_timeout_sec", read_default)
    return [
        "-timeout",
        str(max(100_000, int(connect_sec * 1_000_000))),
        "-rw_timeout",
        str(max(100_000, int(read_sec * 1_000_000))),
    ]


@dataclass(slots=True)
class StreamInfo:
    platform: str
    room_url: str
    stream_url: str = ""
    title: str = ""
    streamer: str = ""
    is_live: bool = False
    quality_urls: dict[str, str] = field(default_factory=dict)
    selected_quality: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    error_code: str = ""
    category: str = ""
    # Optional V2-only alternatives.  Legacy consumers continue to see the
    # stable ``quality_urls`` mapping; Resolver consumes this richer list so
    # multiple CDN hosts for the same quality are not collapsed prematurely.
    candidate_urls: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_legacy_dict(self) -> dict[str, Any]:
        """Return the dictionary shape consumed by the current GUI code."""
        return {
            "platform": self.platform,
            "roomUrl": self.room_url,
            "streamUrl": self.stream_url,
            "title": self.title,
            "streamerName": self.streamer,
            "isLive": self.is_live,
            "selectedQuality": self.selected_quality,
            "availableQualities": list(self.quality_urls.keys()),
            "qualityUrls": dict(self.quality_urls),
            "error": self.error,
            "errorCode": self.error_code,
            "_headers": dict(self.headers),
            "_inputArgs": headers_to_ffmpeg_input_args(self.headers, platform=self.platform),
            "_raw": dict(self.raw),
            "category": self.category,
        }


class PlatformAdapter(Protocol):
    """Interface implemented by concrete platform adapters.

    Statelessness contract
    ----------------------
    Adapters MUST be stateless: the ``parse`` method must not mutate any
    instance attributes and must not rely on mutable instance state shared
    between calls. This allows adapters to be safely registered as module-level
    singletons (see ``lsc.platforms.registry._DEFAULT_ADAPTERS``) and reused
    concurrently across multiple rooms.

    All per-request state (headers, parsed JSON, temporary URLs) must live in
    local variables inside ``parse`` and be returned via :class:`StreamInfo`.
    """

    # 三个成员必须是**只读属性**声明。写成普通可变属性（`platform: str`）时，
    # 用 `@property` 实现的适配器全部不满足协议 —— 实测 9 个内置适配器
    # 无一能通过 `PlatformAdapter` 检查（mypy: "expected settable variable,
    # got read-only attribute"）。后果不只是 registry 那一行报错：这条协议
    # 纸面上存在、实际永远匹配不上，**新写一个漏了 parse() 的适配器也不会被拦**。
    @property
    def platform(self) -> str:
        """Platform identifier (e.g. 'bilibili')."""

    @property
    def display_name(self) -> str:
        """Human-readable platform name."""

    @property
    def capabilities(self) -> Any:
        """Declarative capabilities for this platform."""

    def can_handle(self, url: str) -> bool:
        """Return whether this adapter owns the URL."""

    def parse(self, url: str) -> StreamInfo:
        """Parse a room URL or stream URL into StreamInfo."""


class BasePlatformAdapter(abc.ABC):
    """Optional base class for stateless platform adapters.

    Provides common helpers for URL matching, failure result construction,
    and HTML/JSON extraction. Concrete adapters can inherit from this class
    and still satisfy the :class:`PlatformAdapter` protocol.
    """

    @property
    @abc.abstractmethod
    def platform(self) -> str:
        """Platform identifier (e.g. 'bilibili')."""

    @property
    @abc.abstractmethod
    def display_name(self) -> str:
        """Human-readable platform name (e.g. '哔哩哔哩')."""

    @property
    def capabilities(self) -> Any:
        """Return declarative capabilities without creating adapter state."""
        from .capabilities import get_platform_capabilities

        return get_platform_capabilities(self.platform)

    def _failed(
        self,
        url: str,
        error: str,
        error_code: str = ERROR_PARSE_FAILED,
        *,
        headers: dict[str, str] | None = None,
        raw: dict[str, Any] | None = None,
    ) -> StreamInfo:
        """Build a failed StreamInfo for this platform."""
        return StreamInfo(
            platform=self.platform,
            room_url=url,
            error=redact_text(error),
            error_code=error_code,
            headers=headers or {},
            raw=raw or {},
        )

    def _success(
        self,
        url: str,
        *,
        stream_url: str = "",
        title: str = "",
        streamer: str = "",
        is_live: bool = False,
        quality_urls: dict[str, str] | None = None,
        selected_quality: str = "",
        headers: dict[str, str] | None = None,
        raw: dict[str, Any] | None = None,
        category: str = "",
    ) -> StreamInfo:
        """Build a successful StreamInfo for this platform."""
        return StreamInfo(
            platform=self.platform,
            room_url=url,
            stream_url=stream_url,
            title=title,
            streamer=streamer,
            is_live=is_live,
            quality_urls=quality_urls or {},
            selected_quality=selected_quality,
            headers=headers or {},
            raw=raw or {},
            category=category,
        )

    def _can_handle_by_hosts(
        self,
        url: str,
        hosts: set[str],
        *,
        path_regex: str | None = None,
    ) -> bool:
        """Return True when the URL matches one of the given hosts.

        If ``path_regex`` is provided, the URL path must also match it.
        """
        try:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"}:
                return False
            if parsed.netloc.lower() not in hosts:
                return False
            return path_regex is None or re.search(path_regex, parsed.path) is not None
        except Exception:
            return False

    @abc.abstractmethod
    def parse(self, url: str) -> StreamInfo:
        """Parse a room URL or stream URL into StreamInfo."""

    def parse_with_context(self, url: str, context: object) -> StreamInfo:
        """Parse without the registry cache under a scoped request context.

        Platform adapters that need credentials can override this method and
        consume ``context.headers`` directly.  The default deliberately calls
        ``parse`` on the adapter instance instead of ``registry.parse_stream``:
        V2 requests must not reuse a URL-only legacy cache entry across
        accounts, proxies or credential generations.  The resolver merges the
        scoped headers into the normalized candidates for adapters that do not
        need custom parsing.
        """
        del context
        return self.parse(url)

    def can_handle(self, url: str) -> bool:
        """Default implementation: subclasses should override this.

        DirectAdapter overrides with direct stream URL detection; most
        platform adapters should use :meth:`_can_handle_by_hosts`.
        """
        return False
