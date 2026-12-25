"""Adapter for Kick live channel URLs.

Uses the public channel endpoint consumed by kick.com's web frontend:
``GET https://kick.com/api/v2/channels/<slug>`` which returns live state
(``livestream``) and a signed HLS playback URL (``playback_url`` or the
legacy ``playable_url`` / ``playable_url_download`` fields).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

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

KICK_CHANNEL_API = "https://kick.com/api/v2/channels/{slug}"
_KICK_HOSTS = {"kick.com", "www.kick.com"}
_RESERVED_SEGMENTS = {
    "categories",
    "browse",
    "following",
    "videos",
    "clips",
    "community",
    "settings",
    "login",
    "signup",
    "search",
    "dashboard",
    "terms",
    "privacy",
    "about",
}
_SLUG_RE = re.compile(r"^[A-Za-z0-9_]{2,30}$")
_API_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json",
    "Referer": "https://kick.com/",
}
_MEDIA_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Referer": "https://kick.com/",
}


def _extract_slug(url: str) -> str:
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"}:
        return ""
    host = (parsed.hostname or "").lower()
    if host not in _KICK_HOSTS:
        return ""
    path = parsed.path.rstrip("/")
    if not path.startswith("/"):
        return ""
    parts = [part for part in path[1:].split("/") if part]
    if len(parts) != 1:
        return ""
    slug = parts[0]
    if not _SLUG_RE.match(slug) or slug.lower() in _RESERVED_SEGMENTS:
        return ""
    return slug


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


class KickAdapter(BasePlatformAdapter):
    platform = "kick"
    display_name = "Kick"

    def can_handle(self, url: str) -> bool:
        return bool(_extract_slug(url))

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
        slug = _extract_slug(clean_url)
        media_headers = dict(_MEDIA_HEADERS)
        if not slug:
            return self._failed(
                clean_url,
                "无法识别 Kick 频道名",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        timeout, proxy_url = _request_context(network_context)
        api_headers = dict(_API_HEADERS)
        if request_headers:
            api_headers.update(dict(request_headers))
        try:
            body = fetch_url(
                KICK_CHANNEL_API.format(slug=slug),
                headers=api_headers,
                timeout=timeout,
                retries=1,
                proxy_url=proxy_url,
            )
        except Exception as exc:
            if getattr(exc, "code", None) == 404:
                return self._failed(
                    clean_url,
                    "Kick 频道未开播或不存在",
                    ERROR_OFFLINE,
                    headers=media_headers,
                )
            status = detect_http_auth_rejection(exc)
            if status is not None:
                note_parser_stale("kick", reason=f"api_http_{status}")
                return self._failed(
                    clean_url,
                    f"Kick 接口拒绝请求（HTTP {status}），解析器可能需要更新",
                    ERROR_RESTRICTED,
                    headers=media_headers,
                )
            _log.debug("Kick channel request failed for %s: %s", slug, exc)
            return self._failed(
                clean_url,
                f"Kick 频道数据获取失败: {exc}",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )

        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            note_schema_changed("kick", reason="invalid_json")
            return self._failed(
                clean_url,
                "Kick 频道数据解析失败",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        if not isinstance(data, dict):
            note_schema_changed("kick", reason="payload_not_object")
            return self._failed(
                clean_url,
                "Kick 频道数据解析失败",
                ERROR_PARSE_FAILED,
                headers=media_headers,
            )
        playback_keys = ("playback_url", "playable_url", "playable_url_download")
        if "livestream" not in data and not any(key in data for key in playback_keys):
            note_schema_changed("kick", reason="missing_livestream_key")
            return self._failed(
                clean_url,
                "Kick 接口返回结构已变化（缺少 livestream 字段）",
                ERROR_PARSER_STALE,
                headers=media_headers,
            )

        livestream = data.get("livestream")
        is_live = isinstance(livestream, dict) and livestream.get("is_live") is not False
        stream_url = ""
        for key in playback_keys:
            candidate = data.get(key)
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                stream_url = candidate
                break
        if not is_live or not stream_url:
            if is_live and not any(key in data for key in playback_keys):
                note_schema_changed("kick", reason="missing_playback_url")
            return self._failed(
                clean_url,
                "Kick 频道未开播或不存在",
                ERROR_OFFLINE,
                headers=media_headers,
            )

        title = ""
        if isinstance(livestream, dict):
            title = str(livestream.get("session_title") or "")
        streamer = str(data.get("slug") or slug)
        return self._success(
            clean_url,
            stream_url=stream_url,
            title=title,
            streamer=streamer,
            is_live=True,
            quality_urls={"origin": stream_url},
            selected_quality="origin",
            headers=media_headers,
            raw={
                "source_kind": "official",
                "confidence": 0.8,
                "state_source": "channel_api",
            },
        )
