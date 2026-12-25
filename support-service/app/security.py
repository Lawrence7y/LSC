"""安全基础件：凭证哈希/校验、会话签名、限流、URL 与路径校验。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request

SESSION_COOKIE_NAME = "lsc_admin_session"
SESSION_TTL_SECONDS = 8 * 60 * 60
RATE_WINDOW_SECONDS = 60.0
CSRF_HEADER = "x-requested-with"
CSRF_HEADER_VALUE = "lsc-admin"


def generate_token() -> str:
    """生成不可猜测的反馈查询凭证（仅返回给提交方一次）。"""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token_hash(token: str, expected_hash: str) -> bool:
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_token(token), expected_hash)


def verify_admin_key(candidate: str, admin_key: str) -> bool:
    if not candidate or not admin_key:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), admin_key.encode("utf-8"))


def sign_session(admin_key: str, expires_at: int) -> str:
    payload = str(expires_at)
    mac = hmac.new(admin_key.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{mac}"


def verify_session(value: str, admin_key: str, now: float) -> bool:
    if not value or "." not in value:
        return False
    payload, mac = value.rsplit(".", 1)
    if not payload.isdigit() or len(payload) > 16 or len(mac) != 64:
        return False
    expires_at = int(payload)
    if expires_at <= int(now):
        return False
    expected = hmac.new(
        admin_key.encode("utf-8"), payload.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(mac, expected)


class RateLimiter:
    """进程内滑动窗口限流。单进程部署足够；多 worker 见 README 限制说明。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[tuple[str, str], deque[float]] = {}

    def allow(
        self,
        bucket: str,
        identity: str,
        limit: int,
        *,
        window: float = RATE_WINDOW_SECONDS,
        now: float | None = None,
    ) -> bool:
        if limit <= 0:
            return False
        current = time.monotonic() if now is None else now
        cutoff = current - window
        key = (bucket, identity)
        with self._lock:
            events = self._events.get(key)
            if events is None:
                events = deque()
                self._events[key] = events
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= limit:
                return False
            events.append(current)
            if len(self._events) > 4096:
                self._prune_locked(cutoff)
            return True

    def _prune_locked(self, cutoff: float) -> None:
        empty_keys = [
            key for key, events in self._events.items() if not events or events[-1] <= cutoff
        ]
        for key in empty_keys:
            self._events.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


def _normalize_forwarded_identity(value: str) -> str | None:
    """用标准 ipaddress 校验并规范化 X-Forwarded-For 条目（仅接受规范 IP，可带端口），否则 None。

    只在 trust_proxy=True（受信代理已覆盖/清洗 X-Forwarded-For 的隔离部署）时使用。
    直连部署下默认 trust_proxy=False，永远用 socket 对端地址，客户端无法伪造限流身份。
    """
    candidate = value.strip().strip('"')
    if not candidate or len(candidate) > 64:
        return None
    if candidate.startswith("["):
        # [IPv6]:port 或 [IPv6]
        end = candidate.find("]")
        if end < 0:
            return None
        host = candidate[1:end]
        rest = candidate[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        candidate = host
    elif candidate.count(":") == 1:
        # IPv4:port
        host, _, port = candidate.partition(":")
        if not port.isdigit():
            return None
        candidate = host
    if "%" in candidate:
        return None
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    return str(ip)


def client_identity(request: Request, *, trust_proxy: bool) -> str:
    """限流/审计用客户端标识。

    默认不信任 X-Forwarded-For，避免用户输入直接决定限流身份；仅当运营方确认
    服务**隔离部署在受信反向代理之后**、且该代理会**覆盖/清洗** X-Forwarded-For
    （不透传客户端自带值）时，才显式开启 trust_proxy。

    开启后取最右侧条目：标准 X-Forwarded-For 由每一跳代理把自己看到的直连对端
    追加到右侧，因此最右项是离本服务最近的受信代理最后写入的地址（单级代理按文档
    覆盖该头时即真实客户端地址；多级受信代理链需保证右侧所有跳均为受信代理）。
    最左项可能由客户端伪造，绝不采用；最右项必须通过标准 ipaddress 的规范 IP 校验，
    否则回退到 socket 对端地址。
    """
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            # 取最右侧条目（最接近本服务的受信代理最后追加/覆盖写入，不采用客户端可伪造的左侧值）
            normalized = _normalize_forwarded_identity(forwarded.split(",")[-1])
            if normalized:
                return normalized
    client = request.client
    if client and client.host:
        return client.host
    return "unknown"


_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_IPV4_LIKE_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
# 非标准数字型 IP 写法：前导零（010.0.0.1）、十六进制（0x7f000001）、单整数（2130706433）、
# 八进制（0177.0.0.1）等——桌面端 isPublicHostname 同样拒绝，这里保持同口径。
_AMBIGUOUS_NUMERIC_RE = re.compile(r"^(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*$", re.IGNORECASE)

_PRIVATE_SUFFIXES = (".local", ".internal", ".lan", ".home", ".localhost", ".arpa")


def _is_canonical_ipv4(host: str) -> bool:
    """仅接受标准点分十进制且每段无前导零（前导零会被某些解析器当八进制）。"""
    if not _IPV4_LIKE_RE.match(host):
        return False
    parts = host.split(".")
    if any(len(part) > 1 and part.startswith("0") for part in parts):
        return False
    return all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def is_public_hostname(hostname: str) -> bool:
    """公网主机名校验：与桌面端 isPublicHostname 同口径。

    拒绝：空值/超长、localhost 及内部后缀、非标准数字 IP（前导零/十六进制/整数）、
    私网/保留/回环 IPv4、私网/回环/未指定 IPv6、非法标签（含空格/下划线/空标签）。
    正常 HTTPS 域名（带点的合规标签）不会被误拒。
    """
    if not isinstance(hostname, str):
        return False
    host = hostname.strip().lower().rstrip(".")
    if not host or len(host) > 253:
        return False
    if host in {"localhost", "localhost.localdomain"} or host.endswith(_PRIVATE_SUFFIXES):
        return False
    # 非标准数字/十六进制写法：不得被当作普通域名放行
    if _AMBIGUOUS_NUMERIC_RE.match(host):
        if not _is_canonical_ipv4(host):
            return False
        ip = ipaddress.IPv4Address(host)
        if ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
            return False
        return bool(ip.is_global)
    if host.startswith("[") or host.endswith("]") or ":" in host:
        try:
            ip6 = ipaddress.IPv6Address(host.strip("[]"))
        except ValueError:
            return False
        if ip6.is_loopback or ip6.is_unspecified or ip6.is_private or ip6.is_link_local:
            return False
        if ip6.is_multicast or ip6.is_reserved or ip6.is_site_local:
            return False
        if ip6.ipv4_mapped is not None:
            mapped = ip6.ipv4_mapped
            if mapped.is_multicast or mapped.is_reserved or mapped.is_loopback:
                return False
            return bool(mapped.is_global)
        return bool(ip6.is_global)
    if "." not in host:
        return False
    return all(_LABEL_RE.match(label) for label in host.split("."))


def validate_download_url(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = (),
) -> str:
    """校验独立安装包下载页：仅 HTTPS、公网主机、无凭证、无片段。返回规范化 URL。"""
    value = raw.strip()
    if not value or len(value) > 2048:
        raise ValueError("download_url_invalid")
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError("download_url_invalid")
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError("download_url_invalid") from exc
    if parsed.scheme.lower() != "https":
        raise ValueError("download_url_invalid")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("download_url_invalid")
    if parsed.fragment:
        raise ValueError("download_url_invalid")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname or not is_public_hostname(hostname):
        raise ValueError("download_url_invalid")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("download_url_invalid") from exc
    if port is not None and port not in (443, 8443):
        raise ValueError("download_url_invalid")
    if allowed_hosts:
        matched = any(
            hostname == allowed or hostname.endswith("." + allowed) for allowed in allowed_hosts
        )
        if not matched:
            raise ValueError("download_url_host_not_allowed")
    return value


def safe_attachment_path(root: Path | str, filename: str) -> Path:
    """解析附件私有存储路径，拒绝任何路径分隔符/越界。"""
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
    ):
        raise ValueError("invalid_attachment_name")
    root_path = Path(root).resolve()
    candidate = (root_path / filename).resolve()
    if candidate.parent != root_path:
        raise ValueError("invalid_attachment_name")
    return candidate
