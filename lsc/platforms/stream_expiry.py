"""CDN 拉流 URL 过期时间解析。

只认具名过期参数（exp / expire / expires / txTime / wsTime 等白名单），禁止扫描全部
query。抖音 FLV 常带 volcTime、短 hex 等「看起来像当前 unix 时间」的字段，若全部
当过期戳，刚解析出的新地址也会被心跳判成即将过期，从而十几秒拆一次录制。

6+ 位十六进制串只有在「参数名在过期白名单内」且「解析时间戳落在可信直播窗口
[now - 300, now + 86400]」时才被当作 Unix 时间戳，避免把普通 hex 签名
（sign=65f0abcd、txSecret=deadbeef 等）误判成过期。
"""
from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse

# 具名过期参数白名单（大小写不敏感）：与 registry / resolver / 各平台历史约定对齐。
_EXPIRE_PARAM_KEYS = frozenset(
    {
        "exp",
        "expire",
        "expires",
        "expires_at",
        "expiresat",
        "txtime",
        "wstime",
        "ws_time",
        "deadline",
        "valid_until",
        "e",
        "t",
        "end",
        "until",
        "lmt",
    }
)
# 兼容旧引用：外部若读取 _EXPIRE_PARAM_KEYS 做子集断言仍可用。
EXPIRE_PARAM_KEYS = _EXPIRE_PARAM_KEYS
_DEFAULT_THRESHOLD_SEC = 60
# 刚拿到的地址若已落在「即将过期」窗口，刷新只会拿到同样短 TTL，禁止立刻再拆进程
_FRESH_PARSE_GRACE_SEC = 90.0
# 十六进制时间戳的可信直播窗口：允许 5 分钟时钟漂移 + 24 小时未来
HEX_EXPIRY_PAST_WINDOW_SEC = 300.0
HEX_EXPIRY_FUTURE_WINDOW_SEC = 86400.0
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def is_hex_expiry_candidate(raw: str) -> bool:
    """Return True for a 6+ character hexadecimal token (not a decimal integer)."""
    text = str(raw or "").strip()
    if len(text) < 6 or text.isdigit():
        return False
    return all(ch in _HEX_DIGITS for ch in text)


def parse_expiry_value(key: str, raw: str, *, now: float | None = None) -> float | None:
    """Parse one named expiry parameter into a Unix timestamp.

    Decimal digits are always accepted as Unix seconds (existing behaviour).
    Hexadecimal values are only accepted when the parameter name is in the
    expiry whitelist and the decoded timestamp falls inside the plausible live
    window ``[now - 300, now + 86400]``.
    """
    name = str(key or "").strip().lower()
    if not name or name not in _EXPIRE_PARAM_KEYS:
        return None
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.isdigit():
            decimal_ts = int(text, 10)
            return float(decimal_ts) if decimal_ts > 0 else None
        if is_hex_expiry_candidate(text):
            hex_ts = int(text, 16)
            if hex_ts <= 0:
                return None
            current = time.time() if now is None else float(now)
            ts = float(hex_ts)
            if not (
                current - HEX_EXPIRY_PAST_WINDOW_SEC
                <= ts
                <= current + HEX_EXPIRY_FUTURE_WINDOW_SEC
            ):
                return None
            return ts
    except (ValueError, OverflowError):
        return None
    return None


def _parse_timestamp(raw: str, *, key: str = "", now: float | None = None) -> float | None:
    """Backward-compatible timestamp parser for named expiry parameters."""
    name = str(key or "").strip().lower()
    if name and name not in _EXPIRE_PARAM_KEYS:
        return None
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.isdigit():
            decimal_ts = int(text, 10)
            return float(decimal_ts) if decimal_ts > 0 else None
        if is_hex_expiry_candidate(text):
            hex_ts = int(text, 16)
            if hex_ts <= 0:
                return None
            ts = float(hex_ts)
            current = time.time() if now is None else float(now)
            if not (
                current - HEX_EXPIRY_PAST_WINDOW_SEC
                <= ts
                <= current + HEX_EXPIRY_FUTURE_WINDOW_SEC
            ):
                return None
            return ts
    except (ValueError, OverflowError):
        return None
    return None


def _extract_expiry(url: str, *, now: float | None = None) -> float | None:
    """Return the Unix expiry timestamp from whitelisted URL params, else None."""
    if not url:
        return None
    try:
        params = parse_qs(urlparse(url).query, keep_blank_values=False)
    except Exception:
        return None
    current = time.time() if now is None else float(now)
    for key, vals in params.items():
        if key.lower() not in _EXPIRE_PARAM_KEYS or not vals:
            continue
        ts = parse_expiry_value(key, vals[0], now=current)
        if ts is not None:
            return ts
    return None


def parse_stream_url_expiry(url: str, *, now: float | None = None) -> float | None:
    """返回具名过期参数的 unix 时间戳；没有则 None。"""
    return _extract_expiry(url, now=now)


def is_stream_url_expiring(
    url: str,
    *,
    now: float | None = None,
    threshold_sec: int = _DEFAULT_THRESHOLD_SEC,
) -> bool:
    """仅当具名过期戳仍在未来、且剩余时间不超过 threshold 时为 True。

    已过期或 expire≈签发时刻（剩余 ≤ 0）返回 False：正在供流的地址不要主动拆掉，
    真正断流交给 watchdog / 文件停滞检测。
    """
    current = time.time() if now is None else float(now)
    ts = _extract_expiry(url, now=current)
    if ts is None:
        return False
    remaining = ts - current
    return 0 < remaining <= threshold_sec


def should_proactively_refresh_stream(
    url: str,
    parsed_at: float = 0.0,
    *,
    now: float | None = None,
    threshold_sec: int = _DEFAULT_THRESHOLD_SEC,
) -> bool:
    """心跳是否应为主动刷新而重启录制。

    刚解析出的短 TTL 地址即使命中「即将过期」，刷新也改变不了平台签发窗口，
    必须等地址用过一段时间后再考虑刷新；否则会形成无限重连。
    """
    current = time.time() if now is None else now
    if not is_stream_url_expiring(url, now=current, threshold_sec=threshold_sec):
        return False
    return not (parsed_at > 0 and (current - parsed_at) < _FRESH_PARSE_GRACE_SEC)
