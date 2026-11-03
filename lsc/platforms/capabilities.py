"""Static capabilities for the built-in platform adapters."""
from __future__ import annotations

from .models import (
    CONN_POLICY_DIRECT,
    CONN_POLICY_REUSABLE_URL,
    CONN_POLICY_SHARED_UPSTREAM,
    PlatformCapabilities,
)

_QUALITY_MAPPING = {"原画": "origin", "高清": "hd", "标清": "sd", "流畅": "ld"}

_CAPABILITIES: dict[str, PlatformCapabilities] = {
    "bilibili": PlatformCapabilities(
        platform="bilibili",
        # 正式支持（S-13 / D-02）：抖音、B站、虎牙、斗鱼、直链为稳定档。
        support_level="STABLE",
        auth_mode="cookie",
        credential_kinds=("cookie",),
        preferred_protocols=("flv", "hls"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        max_connect_concurrency=2,
        expected_ttl_seconds=120.0,
        multi_cdn=True,
        signed_url=True,
        anonymous_quality_fallback=True,
        refresh_triggers=("CDN_FORBIDDEN", "SIGNATURE_EXPIRED"),
        max_probe_candidates=8,
    ),
    "huya": PlatformCapabilities(
        platform="huya",
        support_level="STABLE",
        auth_mode="signed",
        # Public rooms resolve without login. Optional Cookie is used on the
        # room page fetch and does not change anonymous availability.
        credential_kinds=("cookie",),
        preferred_protocols=("flv", "hls"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        max_connect_concurrency=1,
        expected_ttl_seconds=120.0,
        multi_cdn=True,
        signed_url=True,
        preview_refresh_when_recording=False,
        preview_auto_reconnect=True,
        probe_profile="ingest",
        refresh_triggers=("SIGNATURE_EXPIRED",),
        max_probe_candidates=4,
        probe_timeout_sec=5.0,
    ),
    "kuaishou": PlatformCapabilities(
        platform="kuaishou",
        auth_mode="anonymous",
        credential_kinds=(),
        preferred_protocols=("hls", "flv"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        max_connect_concurrency=2,
        expected_ttl_seconds=90.0,
        signed_url=True,
    ),
    "douyu": PlatformCapabilities(
        platform="douyu",
        # S-13 / D-02：stable 档。
        support_level="STABLE",
        auth_mode="signed",
        credential_kinds=(),
        preferred_protocols=("flv", "hls"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        max_connect_concurrency=2,
        expected_ttl_seconds=90.0,
        signed_url=True,
        multi_cdn=True,
    ),
    "xiaohongshu": PlatformCapabilities(
        platform="xiaohongshu",
        auth_mode="anonymous",
        # The current compatibility adapter only uses public page headers;
        # a future authenticated resolver can opt into Cookie explicitly.
        credential_kinds=(),
        preferred_protocols=("hls", "flv"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
    ),
    "weibo": PlatformCapabilities(
        platform="weibo",
        auth_mode="anonymous",
        credential_kinds=(),
        preferred_protocols=("hls", "flv"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
    ),
    "douyin": PlatformCapabilities(
        platform="douyin",
        # S-13 / D-02：stable 档。
        support_level="STABLE",
        auth_mode="cookie",
        supports_anonymous=False,
        credential_kinds=("cookie",),
        preferred_protocols=("flv", "hls"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        expected_ttl_seconds=60.0,
        signed_url=True,
        multi_cdn=True,
    ),
    "direct": PlatformCapabilities(
        platform="direct",
        support_level="STABLE",
        auth_mode="anonymous",
        credential_kinds=(),
        preferred_protocols=("flv", "hls", "ts"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        connection_policy=CONN_POLICY_DIRECT,
    ),
    "generic": PlatformCapabilities(
        platform="generic",
        # S-13 / D-02：通用页面兜底为实验性档。
        support_level="EXPERIMENTAL",
        auth_mode="anonymous",
        credential_kinds=(),
        preferred_protocols=("hls", "flv", "ts"),
        qualities=("原画", "高清", "标清", "流畅"),
        quality_mapping=_QUALITY_MAPPING,
        connection_policy=CONN_POLICY_REUSABLE_URL,
    ),
}


def uses_ingest_probe(capabilities: PlatformCapabilities | None) -> bool:
    """Whether the real shared upstream is the media probe.

    ``probe_profile="ingest"`` is explicit. Signed single-connect platforms
    also take this path so a forgotten profile cannot reopen the same
    signature URL via ffprobe.
    """
    if capabilities is None:
        return False
    profile = str(capabilities.probe_profile or "").strip().lower()
    if profile == "ingest":
        return True
    return bool(capabilities.signed_url) and int(capabilities.max_connect_concurrency) <= 1


def get_platform_capabilities(platform: str) -> PlatformCapabilities:
    key = str(platform or "").strip().lower()
    return _CAPABILITIES.get(
        key,
        PlatformCapabilities(
            platform=key or "unknown",
            connection_policy=CONN_POLICY_SHARED_UPSTREAM,
        ),
    )


def all_platform_capabilities() -> dict[str, PlatformCapabilities]:
    return dict(_CAPABILITIES)


#: 正式支持档（S-13 / D-02）。其余（快手/小红书/微博/通用页面）为实验性：
#: 不删代码、不删适配器，只是添加房间时提示「可能随时失效」，且不出现在宣传里。
STABLE_SUPPORT_LEVELS = frozenset({"STABLE"})


def support_level_for(platform: str) -> str:
    """返回平台的支撑档：``STABLE`` 或 ``EXPERIMENTAL``。

    未知平台（没有声明 capabilities 的）按 EXPERIMENTAL 处理 —— 宁可多提示，
    也不要让用户误以为一个没维护的适配器是稳定的。
    """
    caps = _CAPABILITIES.get(str(platform or "").strip().lower())
    if caps is None:
        return "EXPERIMENTAL"
    level = str(caps.support_level or "").strip().upper()
    return "STABLE" if level in STABLE_SUPPORT_LEVELS else "EXPERIMENTAL"


def is_experimental_platform(platform: str) -> bool:
    return support_level_for(platform) == "EXPERIMENTAL"


__all__ = [
    "STABLE_SUPPORT_LEVELS",
    "all_platform_capabilities",
    "is_experimental_platform",
    "get_platform_capabilities",
    "support_level_for",
    "uses_ingest_probe",
]
