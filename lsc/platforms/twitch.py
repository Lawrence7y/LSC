"""Adapter for Twitch live channel URLs.

Twitch resolves live streams through two public HTTP endpoints used by the
web player:

1. ``POST https://gql.twitch.tv/gql`` with the public web Client-ID and the
   ``PlaybackAccessToken`` persisted query returns ``{value, signature}``.
2. ``GET https://usher.ttvnw.net/api/v2/channel/hls/<login>.m3u8`` with the
   signed token returns the HLS master playlist with per-quality variants.

The adapter stays stateless: all per-request state lives in local variables.
"""
from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from .base import (
    DEFAULT_USER_AGENT,
    ERROR_OFFLINE,
    ERROR_PARSE_FAILED,
    ERROR_PARSER_STALE,
    ERROR_RESTRICTED,
    BasePlatformAdapter,
    StreamInfo,
    detect_http_auth_rejection,
    fetch_url,
    note_parser_stale,
    note_schema_changed,
)

_log = logging.getLogger(__name__)

TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_PLAYBACK_TOKEN_HASH = "ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9"
TWITCH_USHER_URL = "https://usher.ttvnw.net/api/v2/channel/hls/{login}.m3u8"

_CHANNEL_HOSTS = {"twitch.tv", "www.twitch.tv", "m.twitch.tv", "go.twitch.tv"}
_PLAYER_HOSTS = {"player.twitch.tv"}
# Paths that look like a channel segment but are Twitch site routes.
_RESERVED_SEGMENTS = {
    "directory",
    "search",
    "videos",
    "settings",
    "login",
    "signup",
    "downloads",
    "subscriptions",
    "wallet",
    "drops",
    "p",
    "inventory",
    "turbo",
    "jobs",
    "store",
    "teams",
    "download",
    "privacy",
    "security",
    "legal",
}
_LOGIN_RE = re.compile(r"^[A-Za-z0-9_]{1,25}$")
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')

_GQL_HEADERS = {
    "Client-ID": TWITCH_CLIENT_ID,
    "Content-Type": "application/json",
    "User-Agent": DEFAULT_USER_AGENT,
}
_PLAYER_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Referer": "https://player.twitch.tv/",
    "Origin": "https://player.twitch.tv",
}


def _request_context(network_context: Mapping[str, object] | None) -> tuple[int, str]:
    context: dict[str, Any] = dict(network_context or {})
    proxy_url = str(
        context.get("proxy_url")
        or context.get("http_proxy")
        or context.get("https_proxy")
        or ""
    ).strip()
    try:
        timeout = max(1, min(300, int(float(context.get("timeout_sec", 12)))))
    except (TypeError, ValueError):
        timeout = 12
    return timeout, proxy_url


def _extract_login(url: str) -> str:
    """Return the lowercase Twitch channel login for a supported URL."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"}:
        return ""
    host = (parsed.hostname or "").lower()
    if host in _PLAYER_HOSTS:
        query = parse_qs(parsed.query)
        login = (query.get("channel") or [""])[0].strip().lower()
        return login if _LOGIN_RE.match(login) else ""
    if host not in _CHANNEL_HOSTS:
        return ""
    path = parsed.path.rstrip("/")
    if not path.startswith("/"):
        return ""
    parts = [part for part in path[1:].split("/") if part]
    if len(parts) != 1:
        return ""
    login = parts[0].lower()
    if not _LOGIN_RE.match(login) or login in _RESERVED_SEGMENTS:
        return ""
    return login


def _parse_attrs(line: str) -> dict[str, str]:
    return {
        match.group(1): match.group(2).strip('"')
        for match in _ATTR_RE.finditer(line)
    }


def _normalize_variant_name(
    variant_id: str,
    *,
    resolution: str,
    frame_rate: str,
) -> str:
    lowered = variant_id.strip().lower()
    if "chunked" in lowered or "source" in lowered or "origin" in lowered:
        return "origin"
    if "audio" in lowered:
        return "audio_only"
    if re.fullmatch(r"\d{3,4}p\d{1,3}", lowered):
        return lowered
    height = ""
    if "x" in resolution.lower():
        height = resolution.lower().split("x", 1)[1].strip()
    if height.isdigit():
        try:
            fps = int(round(float(frame_rate)))
        except (TypeError, ValueError):
            fps = 0
        return f"{height}p{fps}" if fps > 0 else f"{height}p"
    return lowered or "variant"


def _parse_master_playlist(playlist: str, base_url: str) -> tuple[dict[str, str], str]:
    """Build the quality map from a Twitch HLS master playlist."""
    lines = playlist.splitlines()
    media_names: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_attrs(stripped[len("#EXT-X-MEDIA:"):])
            if attrs.get("TYPE", "").upper() == "VIDEO":
                group_id = attrs.get("GROUP-ID", "")
                name = attrs.get("NAME", "")
                if group_id and name:
                    media_names[group_id] = name

    variants: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped.startswith("#EXT-X-STREAM-INF:"):
            index += 1
            continue
        attrs = _parse_attrs(stripped[len("#EXT-X-STREAM-INF:"):])
        url = ""
        probe = index + 1
        while probe < len(lines):
            candidate = lines[probe].strip()
            if candidate and not candidate.startswith("#"):
                url = urljoin(base_url, candidate)
                break
            probe += 1
        index = probe + 1 if url else index + 1
        if not url:
            continue
        variant_id = attrs.get("STABLE-VARIANT-ID") or attrs.get("VIDEO") or ""
        display = media_names.get(variant_id, "")
        name = _normalize_variant_name(
            variant_id or display,
            resolution=attrs.get("RESOLUTION", ""),
            frame_rate=attrs.get("FRAME-RATE", ""),
        )
        try:
            bandwidth = int(attrs.get("BANDWIDTH", "0"))
        except ValueError:
            bandwidth = 0
        height = 0
        resolution = attrs.get("RESOLUTION", "")
        if "x" in resolution.lower():
            tail = resolution.lower().split("x", 1)[1]
            if tail.isdigit():
                height = int(tail)
        variants.append(
            {
                "name": name,
                "url": url,
                "bandwidth": bandwidth,
                "height": height,
                "audio_only": name == "audio_only",
            }
        )

    if not variants:
        return {}, ""

    ordered = sorted(variants, key=lambda item: int(item["bandwidth"]), reverse=True)
    video_variants = [item for item in ordered if not item["audio_only"]]
    origin = video_variants[0] if video_variants else ordered[0]
    quality_urls: dict[str, str] = {"origin": str(origin["url"])}
    for item in ordered:
        name = str(item["name"])
        if name == "origin":
            continue
        quality_urls.setdefault(name, str(item["url"]))

    def _pick_height(target: int, prefer_higher: bool) -> str:
        candidates = [
            item for item in video_variants if item is not origin and int(item["height"]) > 0
        ]
        if not candidates:
            return ""
        if prefer_higher:
            candidates.sort(
                key=lambda item: (abs(int(item["height"]) - target), -int(item["height"]))
            )
        else:
            candidates.sort(
                key=lambda item: (abs(int(item["height"]) - target), int(item["height"]))
            )
        return str(candidates[0]["url"])

    hd_url = _pick_variant(video_variants, "720p", exclude_origin=origin) or _pick_height(720, True)
    sd_url = _pick_variant(video_variants, "480p", exclude_origin=origin) or _pick_variant(
        video_variants, "360p", exclude_origin=origin
    ) or _pick_height(480, True)
    low_items = [item for item in reversed(ordered) if item is not origin]
    ld_url = str(low_items[0]["url"]) if low_items else ""

    quality_urls.setdefault("hd", hd_url or str(origin["url"]))
    quality_urls.setdefault("sd", sd_url or str(origin["url"]))
    quality_urls.setdefault("ld", ld_url or str(origin["url"]))
    return quality_urls, str(origin["url"])


def _pick_variant(
    variants: list[dict[str, Any]],
    prefix: str,
    *,
    exclude_origin: dict[str, Any],
) -> str:
    for item in variants:
        if item is exclude_origin:
            continue
        if str(item["name"]).startswith(prefix):
            return str(item["url"])
    return ""


class TwitchAdapter(BasePlatformAdapter):
    platform = "twitch"
    display_name = "Twitch"

    def can_handle(self, url: str) -> bool:
        return bool(_extract_login(url))

    def parse(self, url: str) -> StreamInfo:
        return self._parse(url)

    def parse_with_context(self, url: str, context: object) -> StreamInfo:
        request_headers = dict(getattr(context, "headers", {}) or {})
        network_context = getattr(context, "network_context", {}) or {}
        return self._parse(
            url,
            request_headers=request_headers,
            network_context=network_context,
        )

    def _parse(
        self,
        url: str,
        *,
        request_headers: Mapping[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> StreamInfo:
        clean_url = (url or "").strip()
        login = _extract_login(clean_url)
        media_headers = dict(_PLAYER_HEADERS)
        if not login:
            return self._failed(
                clean_url,
                "无法识别 Twitch 频道名",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        timeout, proxy_url = _request_context(network_context)

        payload = {
            "operationName": "PlaybackAccessToken",
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": TWITCH_PLAYBACK_TOKEN_HASH,
                }
            },
            "variables": {
                "isLive": True,
                "login": login,
                "isVod": False,
                "vodID": "",
                "playerType": "embed",
                "platform": "site",
            },
        }
        gql_headers = dict(_GQL_HEADERS)
        if request_headers:
            gql_headers.update(dict(request_headers))
        try:
            body = fetch_url(
                TWITCH_GQL_URL,
                headers=gql_headers,
                timeout=timeout,
                retries=1,
                proxy_url=proxy_url,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
            )
        except Exception as exc:
            if getattr(exc, "code", None) == 404:
                return self._failed(
                    clean_url,
                    "Twitch 频道未开播或不存在",
                    ERROR_OFFLINE,
                    headers=media_headers,
                )
            status = detect_http_auth_rejection(exc)
            if status is not None:
                note_parser_stale("twitch", reason=f"gql_http_{status}")
                return self._failed(
                    clean_url,
                    f"Twitch 接口拒绝请求（HTTP {status}），解析器可能需要更新",
                    ERROR_RESTRICTED,
                    headers=media_headers,
                )
            _log.debug("Twitch GQL request failed for %s: %s", login, exc)
            return self._failed(
                clean_url,
                f"Twitch 接口请求失败: {exc}",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )

        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            note_schema_changed("twitch", reason="invalid_json")
            return self._failed(
                clean_url,
                "Twitch 返回数据无法解析",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        if not isinstance(data, dict):
            note_schema_changed("twitch", reason="payload_not_object")
            return self._failed(
                clean_url,
                "Twitch 返回数据无法解析",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        errors = data.get("errors")
        if errors:
            message = ""
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                message = str(errors[0].get("message", ""))
            lowered = message.lower()
            if (
                "persistedquery" in lowered
                or "persisted_query" in lowered
                or "persisted query" in lowered
                or "sha256" in lowered
                or ("persisted" in lowered and ("hash" in lowered or "query" in lowered))
                or ("invalid" in lowered and "hash" in lowered)
            ):
                note_parser_stale("twitch", reason="persisted_query_rejected")
            return self._failed(
                clean_url,
                f"Twitch 接口返回错误: {message}".strip(),
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        if "data" not in data:
            note_schema_changed("twitch", reason="missing_data_key")
            return self._failed(
                clean_url,
                "Twitch 接口返回结构已变化（缺少 data 字段）",
                ERROR_PARSER_STALE,
                headers=media_headers,
            )
        payload_data = data.get("data")
        if payload_data is not None and not isinstance(payload_data, dict):
            note_schema_changed("twitch", reason="data_not_object")
            return self._failed(
                clean_url,
                "Twitch 接口返回结构已变化（data 字段类型异常）",
                ERROR_PARSER_STALE,
                headers=media_headers,
            )
        if isinstance(payload_data, dict) and "streamPlaybackAccessToken" not in payload_data:
            note_schema_changed("twitch", reason="missing_streamPlaybackAccessToken")
            return self._failed(
                clean_url,
                "Twitch 接口返回结构已变化（缺少 streamPlaybackAccessToken）",
                ERROR_PARSER_STALE,
                headers=media_headers,
            )
        token = (
            payload_data.get("streamPlaybackAccessToken")
            if isinstance(payload_data, dict)
            else None
        )
        if not isinstance(token, dict):
            return self._failed(
                clean_url,
                "Twitch 频道未开播或不存在",
                ERROR_OFFLINE,
                headers=media_headers,
            )
        if "value" not in token or "signature" not in token:
            note_schema_changed("twitch", reason="missing_token_fields")
            return self._failed(
                clean_url,
                "Twitch 接口返回结构已变化（令牌字段缺失）",
                ERROR_PARSER_STALE,
                headers=media_headers,
            )
        value = token.get("value")
        signature = token.get("signature")
        if not isinstance(value, str) or not isinstance(signature, str) or not value or not signature:
            return self._failed(
                clean_url,
                "Twitch 频道未开播或不存在",
                ERROR_OFFLINE,
                headers=media_headers,
            )

        usher_params = {
            "platform": "web",
            "p": str(random.randint(0, 999999)),
            "allow_source": "true",
            "allow_audio_only": "true",
            "playlist_include_framerate": "true",
            "multigroup_video": "true",
            "supported_codecs": "h264",
            "fast_bread": "true",
            "sig": signature,
            "token": value,
        }
        usher_url = (
            TWITCH_USHER_URL.format(login=login) + "?" + urlencode(usher_params)
        )
        try:
            playlist = fetch_url(
                usher_url,
                headers=media_headers,
                timeout=timeout,
                retries=1,
                proxy_url=proxy_url,
            )
        except Exception as exc:
            status = detect_http_auth_rejection(exc)
            if status is not None:
                note_parser_stale("twitch", reason=f"usher_http_{status}")
            _log.debug("Twitch usher request failed for %s: %s", login, exc)
            return self._failed(
                clean_url,
                "Twitch 播放列表获取失败",
                ERROR_RESTRICTED,
                headers=media_headers,
            )

        quality_urls, origin_url = _parse_master_playlist(playlist, usher_url)
        if not origin_url or "#EXTM3U" not in playlist:
            lowered_playlist = (playlist or "").lower()
            if not any(
                marker in lowered_playlist
                for marker in ("offline", "not live", "does not exist", "channel is")
            ):
                note_schema_changed("twitch", reason="usher_playlist_missing_extm3u")
            return self._failed(
                clean_url,
                "Twitch 频道未开播或不存在",
                ERROR_OFFLINE,
                headers=media_headers,
            )

        return self._success(
            clean_url,
            stream_url=origin_url,
            title="",
            streamer=login,
            is_live=True,
            quality_urls=quality_urls,
            selected_quality="origin",
            headers=media_headers,
            raw={
                "source_kind": "official",
                "confidence": 0.85,
                "state_source": "gql_usher",
                "variants": list(quality_urls.keys()),
            },
        )
