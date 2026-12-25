"""Adapter for Douyin live room URLs and user profile URLs."""
from __future__ import annotations

import importlib.util
import inspect
import logging
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar
from urllib.parse import urlparse

from lsc.utils.coerce import try_float

from .base import (
    DEFAULT_USER_AGENT,
    ERROR_OFFLINE,
    ERROR_PARSE_FAILED,
    ERROR_PARSER_STALE,
    ERROR_RESTRICTED,
    BasePlatformAdapter,
    StreamInfo,
    detect_http_auth_rejection,
    fetch_json,
    fetch_url,
    note_parser_stale,
    note_schema_changed,
)
from .redaction import redact_text, redact_url

_log = logging.getLogger(__name__)

_COOKIE_HELP = (
    "请在浏览器登录抖音后，用 Cookie 插件导出 JSON，"
    "到本应用「设置 → 抖音 Cookie」粘贴保存，"
    "或写入 ~/.lsc/cookies/douyin.json。"
)


def _is_douyin_verify_page(html: str) -> bool:
    """抖音反爬验证页（无登录 Cookie 时常见），不含直播 SSR 数据。"""
    if not html:
        return False
    sample = html[:8000]
    lowered = sample.lower()
    if "验证码中间页" in sample or "验证中间页" in sample:
        return True
    if "sec_sdk_build" in lowered and "captcha" in lowered:
        return True
    title_match = re.search(r"<title[^>]*>([^<]*)</title>", sample, re.IGNORECASE)
    if title_match and "验证" in title_match.group(1):
        return True
    return "captcha-verify" in lowered


def _cookie_required_error(*, reason: str = "") -> str:
    prefix = reason.strip() or "抖音反爬已拦截请求（返回验证页而非直播数据）"
    return f"{prefix}。Chrome 新版 Cookie 无法自动读取，{_COOKIE_HELP}"

DOUYIN_HEADERS = {
    "Referer": "https://live.douyin.com/",
    "User-Agent": DEFAULT_USER_AGENT,
}

# RISK-018：scripts/douyin_record.py 的 fetch_page 内部固定 4 次尝试
# （_HTTP_RETRIES=3）+ 1/2/3s 退避，默认单次 20s 时最坏 86s，与 base.py 的
# 37.5s 口径分裂。这里从适配器侧强制总墙钟预算 <= 35s：
#   4 * per_attempt + 6s 退避 <= 35s  =>  per_attempt <= 7.25s
_DOUYIN_SCRIPT_TOTAL_BUDGET_SEC = 35.0
_DOUYIN_SCRIPT_MAX_ATTEMPTS = 4
_DOUYIN_SCRIPT_RETRY_SLEEP_SEC = 6.0


def _bounded_script_timeout(requested_sec: float) -> float:
    """Clamp the per-attempt script timeout so worst-case wall clock stays <= 35s."""
    usable = max(1.0, _DOUYIN_SCRIPT_TOTAL_BUDGET_SEC - _DOUYIN_SCRIPT_RETRY_SLEEP_SEC)
    per_attempt_cap = usable / float(_DOUYIN_SCRIPT_MAX_ATTEMPTS)
    try:
        requested = float(requested_sec)
    except (TypeError, ValueError):
        requested = per_attempt_cap
    return round(max(1.0, min(requested, per_attempt_cap)), 2)


def _fetch_page_accepts_keyword(fetch_page: Any, name: str) -> bool:
    try:
        params = inspect.signature(fetch_page).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


def _call_script_fetch_page(
    module: Any,
    url: str,
    cookies: dict[str, str],
    *,
    proxy_url: str,
    timeout_sec: float,
    budget_sec: float | None = None,
) -> tuple[str | None, str | None]:
    """Invoke the external fallback script under a strict wall-clock budget."""
    fetch_page = module.fetch_page
    kwargs: dict[str, Any] = {"cookies": cookies}
    if _fetch_page_accepts_keyword(fetch_page, "proxy_url"):
        kwargs["proxy_url"] = proxy_url
    if _fetch_page_accepts_keyword(fetch_page, "timeout_sec"):
        kwargs["timeout_sec"] = timeout_sec
    total_budget = (
        _DOUYIN_SCRIPT_TOTAL_BUDGET_SEC if budget_sec is None else float(budget_sec)
    )
    total_budget = max(0.05, total_budget)
    result: dict[str, Any] = {}

    def _target() -> None:
        try:
            result["value"] = fetch_page(url, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - re-raised on caller thread
            result["error"] = exc

    worker = threading.Thread(target=_target, name="douyin-fetch-budget", daemon=True)
    worker.start()
    worker.join(timeout=total_budget)
    if worker.is_alive():
        return None, f"抖音页面抓取超过 {total_budget:g}s 总预算"
    if "error" in result:
        error = result["error"]
        if isinstance(error, BaseException):
            raise error
        raise RuntimeError(str(error))
    value = result.get("value")
    if isinstance(value, tuple) and len(value) == 2:
        return value[0], value[1]
    return None, None


def _cookie_header_to_map(value: object) -> dict[str, str]:
    """Convert a scoped HTTP Cookie header back to the script's cookie map."""
    result: dict[str, str] = {}
    for part in str(value or "").split(";"):
        name, separator, cookie_value = part.strip().partition("=")
        if separator and name.strip() and cookie_value.strip():
            result[name.strip()] = cookie_value.strip()
    return result

# 用户主页URL模式: https://www.douyin.com/user/xxx
_USER_PROFILE_RE = re.compile(r"^/user/(?P<sec_uid>[^/?#]+)/?$")
# 直播间URL模式: https://live.douyin.com/xxx
_LIVE_ROOM_RE = re.compile(r"^/\d+/?$")
# 关注直播URL模式: https://www.douyin.com/follow/live/xxx
_FOLLOW_LIVE_RE = re.compile(r"^/follow/live/(?P<room_id>\d+)/?$")


class DouyinAdapter(BasePlatformAdapter):
    platform = "douyin"
    display_name = "抖音"
    _cached_module: ClassVar[ModuleType | None] = None

    _LIVE_HOSTS = {"live.douyin.com"}
    _USER_HOSTS = {"www.douyin.com", "douyin.com"}
    # 分享短链（App「复制链接」给的就是这种）必须由本适配器接管，否则落到
    # GenericPage —— 探测不带抖音 Referer/UA，CDN 直接 403（2026-12-10 真实链接实测）。
    _SHORT_HOSTS = {"v.douyin.com", "www.iesdouyin.com", "iesdouyin.com"}

    def can_handle(self, url: str) -> bool:
        parsed = urlparse((url or "").strip())
        host = parsed.netloc.lower()
        path = parsed.path.rstrip("/")

        # 分享短链: v.douyin.com/xxxx（真实直播间地址需跳转后才知道）
        if host in self._SHORT_HOSTS and path:
            return True


        # 直播间URL: live.douyin.com/123456
        if host in self._LIVE_HOSTS and bool(_LIVE_ROOM_RE.fullmatch(path)):
            return True

        # 用户主页URL: www.douyin.com/user/xxx
        if host in self._USER_HOSTS and bool(_USER_PROFILE_RE.fullmatch(path)):
            return True

        # 关注直播URL: www.douyin.com/follow/live/xxx
        return host in self._USER_HOSTS and bool(_FOLLOW_LIVE_RE.fullmatch(path))

    def parse(self, url: str) -> StreamInfo:
        return self._parse(url)

    def parse_with_context(self, url: str, context: object) -> StreamInfo:
        """Use the V2 scoped Cookie header instead of re-reading cookie files."""
        headers = dict(getattr(context, "headers", {}) or {})
        cookies = _cookie_header_to_map(headers.get("Cookie"))
        return self._parse(
            url,
            cookies=cookies,
            network_context=getattr(context, "network_context", {}) or {},
        )

    def _resolve_short_link(
        self,
        url: str,
        *,
        network_context: Mapping[str, object] | None = None,
    ) -> str:
        """把 `v.douyin.com` 分享短链解析成真实直播间地址。

        抖音分享链有两级跳转：
          1. `v.douyin.com/xxx` → 302 → `webcast.amemv.com/douyin/webcast/reflow/<share_id>`
             这是**分享落地页**，不是直播间；只跟随重定向会得到「未开播」。
          2. 落地页 HTML 里带 `webRid`（真实直播间号，2026-12-10 实测：
             `\\"webRid\\":\\"59475730286\\"`）⇒ 拼回 `live.douyin.com/<webRid>`。

        解析失败时**原样返回**：让后续 `_parse_live_room` 报真实失败原因，
        而不是在这里编一个「短链解析失败」（对用户没有可操作信息）。
        """
        host = urlparse(url).netloc.lower()
        if host not in self._SHORT_HOSTS:
            return url
        from lsc.platforms.url_policy import resolve_redirect_target

        context: dict[str, Any] = dict(network_context or {})
        proxy_url = str(
            context.get("proxy_url")
            or context.get("http_proxy")
            or context.get("https_proxy")
            or ""
        ).strip()
        resolved, error = resolve_redirect_target(
            url,
            headers=dict(DOUYIN_HEADERS),
            timeout_sec=self._context_timeout(context, default=8),
            proxy_url=proxy_url,
        )
        if not resolved:
            _log.warning("Douyin: 短链解析失败（%s），按原地址继续", error or "no redirect")
            return url
        if resolved == url:
            return url

        resolved_host = urlparse(resolved).netloc.lower()
        if resolved_host in self._SHORT_HOSTS or resolved_host in self._LIVE_HOSTS:
            _log.info("Douyin: 短链已解析 -> %s", redact_url(resolved)[:100])
            return resolved

        # 分享落地页：抓 HTML 提 webRid
        web_rid = self._extract_web_rid(resolved, context, proxy_url)
        if web_rid:
            live_url = f"https://live.douyin.com/{web_rid}"
            _log.info("Douyin: 短链经落地页解析 -> %s", live_url)
            return live_url
        _log.warning(
            "Douyin: 短链落在分享页但未提取到 webRid（host=%s），按原地址继续",
            resolved_host,
        )
        return url

    def _extract_web_rid(
        self,
        page_url: str,
        context: dict[str, Any],
        proxy_url: str,
    ) -> str:
        """从抖音分享落地页 HTML 中提取真实直播间号（webRid）。

        页面里的 JSON 被多重转义（`\\"webRid\\":\\"59475730286\\"`），
        所以正则同时接受 `webRid"`/`webRid\\"` 两种形态；再兜底找
        `live.douyin.com/<数字>`。抓取失败返回空串（调用方降级）。
        """
        try:
            html = fetch_url(
                page_url,
                headers={
                    **DOUYIN_HEADERS,
                    # 分享落地页按移动端渲染时才有完整的 room 数据
                    "User-Agent": (
                        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                        "Mobile/15E148 Safari/604.1"
                    ),
                },
                timeout=self._context_timeout(context, default=12),
                proxy_url=proxy_url,
            )
        except Exception as exc:
            _log.debug("Douyin: 分享落地页抓取失败: %s", redact_text(exc))
            return ""
        for pattern in (
            r'webRid\\*"\s*:\s*\\*"(\d{4,})',
            r'web_rid\\*"\s*:\s*\\*"(\d{4,})',
            r'live\.douyin\.com/(\d{4,})',
        ):
            match = re.search(pattern, html)
            if match:
                return match.group(1)
        return ""

    def _parse(
        self,
        url: str,
        *,
        cookies: dict[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> StreamInfo:
        clean_url = (url or "").strip()
        _log.info("Douyin: parsing %s", redact_url(clean_url)[:80])
        clean_url = self._resolve_short_link(clean_url, network_context=network_context)
        parsed = urlparse(clean_url)
        host = parsed.netloc.lower()
        path = parsed.path.rstrip("/")

        # 用户主页URL - 需要先获取直播间ID
        if host in ("www.douyin.com", "douyin.com"):
            match = _USER_PROFILE_RE.fullmatch(path)
            if match:
                sec_uid = match.group("sec_uid")
                return self._parse_user_profile(
                    clean_url,
                    sec_uid,
                    cookies=cookies,
                    network_context=network_context,
                )

            # 关注直播URL - 提取房间ID
            match = _FOLLOW_LIVE_RE.fullmatch(path)
            if match:
                room_id = match.group("room_id")
                live_url = f"https://live.douyin.com/{room_id}"
                return self._parse_live_room(
                    live_url,
                    cookies=cookies,
                    network_context=network_context,
                )

        # 直播间URL - 直接解析
        return self._parse_live_room(
            clean_url,
            cookies=cookies,
            network_context=network_context,
        )

    def _parse_user_profile(
        self,
        url: str,
        sec_uid: str,
        *,
        cookies: dict[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> StreamInfo:
        """从用户主页获取直播信息。"""
        try:
            # 尝试通过API获取用户直播状态
            live_room_id = self._get_user_live_room(
                sec_uid,
                cookies=cookies,
                network_context=network_context,
            )
            if not live_room_id:
                return self._failed(
                    url,
                    "该用户未在直播或无法获取直播间信息。",
                    ERROR_OFFLINE,
                )

            # 使用获取到的直播间ID构造直播URL并解析
            live_url = f"https://live.douyin.com/{live_room_id}"
            return self._parse_live_room(
                live_url,
                cookies=cookies,
                network_context=network_context,
            )

        except Exception as exc:
            return self._failed(url, f"获取用户直播信息失败: {exc}", ERROR_PARSE_FAILED)

    def _get_user_live_room(
        self,
        sec_uid: str,
        *,
        cookies: dict[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> str:
        """通过用户sec_uid获取直播间ID。"""
        from urllib.error import HTTPError, URLError
        # 本地拷贝：对外契约仍是 Mapping[str, object]，只是本地取标量时
        # 不必每处再 cast。见 `lsc/platforms/base.py` 同一写法。
        context: dict[str, Any] = dict(network_context or {})
        proxy_url = str(
            context.get("proxy_url")
            or context.get("http_proxy")
            or context.get("https_proxy")
            or ""
        ).strip()
        timeout = self._context_timeout(context, default=12)
        try:
            # 使用抖音API获取用户信息
            api_url = (
                "https://live.douyin.com/webcast/room/web/enter/"
                f"?aid=6383&app_name=douyin_web&live_id=1&device_platform=web"
                f"&language=zh-CN&browser_language=zh-CN&browser_platform=Win32"
                f"&browser_name=Chrome&browser_version=120.0.0.0&sec_uid={sec_uid}"
            )

            request_kwargs: dict[str, Any] = {
                "headers": self._headers_with_cookies(cookies),
            }
            if context:
                request_kwargs.update({"timeout": timeout, "proxy_url": proxy_url})
            data = fetch_json(api_url, **request_kwargs)

            # 从返回数据中提取直播间ID
            room_id = data.get("data", {}).get("room_id", "")
            if room_id:
                return str(room_id)

        except HTTPError as exc:
            status = detect_http_auth_rejection(exc)
            if status is not None:
                note_parser_stale("douyin", reason=f"profile_api_http_{status}")
            _log.warning("抖音API HTTP错误 %d: %s", exc.code, redact_text(exc))
        except (URLError, Exception) as exc:
            _log.warning("抖音API获取直播间ID失败: %s", redact_text(exc))

        # 备用方案: 尝试从用户页面HTML中提取
        try:
            return self._extract_room_from_page(
                sec_uid,
                cookies=cookies,
                network_context=network_context,
            )
        except Exception as exc:
            _log.warning("抖音页面提取直播间ID失败: %s", redact_text(exc))

        return ""

    def _extract_room_from_page(
        self,
        sec_uid: str,
        *,
        cookies: dict[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> str:
        """从用户页面HTML中提取直播间ID。"""
        url = f"https://www.douyin.com/user/{sec_uid}"
        try:
            # 本地拷贝：对外契约仍是 Mapping[str, object]，只是本地取标量时
            # 不必每处再 cast。见 `lsc/platforms/base.py` 同一写法。
            context: dict[str, Any] = dict(network_context or {})
            request_kwargs: dict[str, Any] = {
                "headers": self._headers_with_cookies(cookies),
            }
            if context:
                proxy_url = str(
                    context.get("proxy_url")
                    or context.get("http_proxy")
                    or context.get("https_proxy")
                    or ""
                ).strip()
                request_kwargs.update({
                    "timeout": self._context_timeout(context, default=12),
                    "proxy_url": proxy_url,
                })
            html = fetch_url(url, **request_kwargs)

            # 尝试从HTML中提取直播间ID
            # 常见模式: "room_id":"123456" 或 roomId:123456
            patterns = [
                r'"room_id"\s*:\s*"?(\d+)"?',
                r'"roomId"\s*:\s*"?(\d+)"?',
                r'room_id=(\d+)',
            ]

            for pattern in patterns:
                match = re.search(pattern, html)
                if match:
                    return match.group(1)

        except Exception as exc:
            _log.debug("抖音页面提取房间号失败: %s", redact_text(exc))

        return ""

    def _parse_live_room(
        self,
        url: str,
        *,
        cookies: dict[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> StreamInfo:
        """解析直播间URL。"""
        try:
            # 获取抖音登录态 Cookie，绕过反爬验证页面（验证中间页/CAPTCHA）
            request_cookies = (
                self._get_douyin_cookies() if cookies is None else dict(cookies)
            )
            if not request_cookies:
                _log.warning("Douyin parse aborted: no usable cookies url=%s", redact_url(url)[:80])
                return self._failed(
                    url,
                    _cookie_required_error(reason="未检测到有效的抖音登录 Cookie"),
                    ERROR_RESTRICTED,
                )
            module = self._load_script_module()
            # 本地拷贝：对外契约仍是 Mapping[str, object]，只是本地取标量时
            # 不必每处再 cast。见 `lsc/platforms/base.py` 同一写法。
            context: dict[str, Any] = dict(network_context or {})
            proxy_url = ""
            if context:
                proxy_url = str(
                    context.get("proxy_url")
                    or context.get("http_proxy")
                    or context.get("https_proxy")
                    or ""
                ).strip()
            script_timeout = _bounded_script_timeout(
                self._context_timeout(context, default=20)
            )
            html, fetch_err = _call_script_fetch_page(
                module,
                url,
                request_cookies,
                proxy_url=proxy_url,
                timeout_sec=script_timeout,
            )
            if not html:
                if fetch_err:
                    status = detect_http_auth_rejection(fetch_err)
                    if status is not None:
                        note_parser_stale("douyin", reason=f"page_http_{status}")
                    msg = f"无法获取抖音直播间页面：{fetch_err}。请检查网络连接或稍后重试。"
                else:
                    msg = "无法获取抖音直播间页面。请检查网络连接或稍后重试。"
                _log.warning("Douyin fetch failed url=%s err=%s", redact_url(url)[:80], fetch_err)
                return self._failed(url, msg, ERROR_PARSE_FAILED)
            if _is_douyin_verify_page(html):
                _log.warning("Douyin verify/captcha page url=%s cookies=%d", redact_url(url)[:80], len(request_cookies))
                note_parser_stale("douyin", reason="verify_page")
                return self._failed(
                    url,
                    _cookie_required_error(reason="抖音返回了验证中间页，当前 Cookie 无效或已过期"),
                    ERROR_RESTRICTED,
                )
            raw_ssr = module.extract_ssr_data(html)
            if not isinstance(raw_ssr, dict) or "isLive" not in raw_ssr:
                note_schema_changed("douyin", reason="missing_ssr_keys")
                return self._failed(
                    url,
                    "抖音页面结构可能已变更，未能提取直播数据（不是网络问题）",
                    ERROR_PARSER_STALE,
                )
            data = raw_ssr
        except Exception as exc:
            if isinstance(exc, (KeyError, IndexError, TypeError, AttributeError)):
                note_schema_changed("douyin", reason=type(exc).__name__)
            return self._failed(url, f"抖音直播间解析失败: {exc}", ERROR_PARSE_FAILED)

        stream_url = str(data.get("streamUrl", "") or "")
        is_live_flag = bool(data.get("isLive"))
        if not is_live_flag or not stream_url:
            error_msg = str(data.get("error", "") or "")
            if not error_msg:
                if is_live_flag and not stream_url:
                    error_msg = "抖音直播间流地址已过期，请重新连接获取新地址。"
                else:
                    # 有 Cookie 且非验证页时，才判定为真正未开播
                    error_msg = "抖音直播间未开播。"
            return self._failed(
                url,
                error_msg,
                ERROR_OFFLINE,
                raw=data if isinstance(data, dict) else {},
            )

        raw_quality_urls = data.get("qualityUrls") or {}
        quality_urls: dict[str, str] = {}
        if isinstance(raw_quality_urls, dict):
            quality_urls = {
                str(key): str(value)
                for key, value in raw_quality_urls.items()
                if isinstance(value, str) and value.startswith(("http://", "https://"))
            }
        if stream_url and not quality_urls:
            quality_urls = {"origin": stream_url}

        # Fallback: try to extract title / streamer from HTML <title> tag
        _INVALID = {"", "$undefined", "undefined", "null", "None", "false", "广告投放"}
        title = str(data.get("title", "") or "")
        streamer = str(data.get("streamerName", "") or "")
        room_id = str(data.get("roomId", "") or "")
        category = str(data.get("category", "") or "")

        if title in _INVALID:
            title = ""
        if streamer in _INVALID:
            streamer = ""
        if room_id in _INVALID:
            room_id = ""
        if category in _INVALID:
            category = ""

        if not title or not streamer:
            title_match = re.search(r"<title[^>]*>([^<]+)</title>", html, re.IGNORECASE)
            if title_match:
                page_title = title_match.group(1).strip()
                # 过滤无效标题
                if page_title in _INVALID or len(page_title) < 2:
                    page_title = ""
                if page_title:
                    # 移除常见后缀
                    for suffix in ["- 抖音直播", "_抖音直播", " - 抖音", "的抖音直播间", "的直播间"]:
                        if page_title.endswith(suffix):
                            page_title = page_title[: -len(suffix)].strip()
                    # 尝试分割主播名和标题
                    if not title and not streamer:
                        parts = re.split(r"\s*[-_|｜]\s*", page_title, maxsplit=1)
                        if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
                            streamer = parts[0].strip()
                            title = parts[1].strip()
                        elif page_title:
                            title = page_title
                            streamer = "抖音主播"
                    elif not title:
                        title = page_title
                    elif not streamer:
                        parts = re.split(r"\s*[-_|｜]\s*", page_title, maxsplit=1)
                        if parts and parts[0].strip():
                            streamer = parts[0].strip()

        if not title:
            title = f"抖音直播 {room_id}" if room_id else "抖音直播"
        if not streamer:
            streamer = "抖音主播"

        return self._success(
            url,
            stream_url=stream_url,
            title=title,
            streamer=streamer,
            is_live=True,
            quality_urls=quality_urls,
            selected_quality=str(data.get("selectedQuality", "") or next(iter(quality_urls), "")),
            # Page fetch used login Cookie; CDN pull only needs Referer/UA.
            headers=self._cdn_request_headers(
                self._headers_with_cookies(request_cookies)
            ),
            raw={
                "source_kind": "official",
                "confidence": 0.9,
                "state_source": "ssr_data",
            },
            category=category,
        )

    def _get_douyin_cookies(self) -> dict[str, str]:
        """获取抖音登录态 Cookie，用于绕过反爬验证页面。

        抖音会在请求无登录态时返回"验证中间页"（含 CAPTCHA JS），
        导致 SSR 数据解析失败、房间显示为"未开播"。
        """
        try:
            from .cookie_helper import get_douyin_cookies
            return get_douyin_cookies()
        except Exception as exc:
            _log.debug("获取抖音Cookie失败: %s", redact_text(exc))
            return {}

    @staticmethod
    def _headers_with_cookies(cookies: dict[str, str] | None) -> dict[str, str]:
        headers = dict(DOUYIN_HEADERS)
        if cookies:
            headers["Cookie"] = "; ".join(
                f"{key}={value}" for key, value in cookies.items()
            )
        return headers

    @staticmethod
    def _cdn_request_headers(headers: Mapping[str, str] | None = None) -> dict[str, str]:
        """Drop Cookie/Origin from Douyin CDN pull headers.

        Page fetches still need login Cookie to pass the anti-bot interstitial.
        The signed FLV/HLS URL does not; forwarding dozens of browser cookies
        to FFmpeg overflows libavformat's 8KB HTTP request buffer and exits
        with ``overlong headers`` / EINVAL (Windows code 4294967274).
        """
        return {
            key: value
            for key, value in dict(headers or DOUYIN_HEADERS).items()
            if key.lower() not in {"cookie", "origin"}
        }

    @staticmethod
    def _context_timeout(context: Mapping[str, object], *, default: int) -> int:
        """Return a bounded adapter timeout without leaking untrusted values."""
        raw = context.get("timeout_sec", context.get("read_timeout_sec", default))
        parsed = try_float(raw)
        if parsed is None:
            return default
        return max(1, min(300, int(parsed)))

    def _failed(
        self,
        url: str,
        error: str,
        error_code: str = "parse_failed",
        *,
        headers: dict[str, str] | None = None,
        raw: dict[str, Any] | None = None,
    ) -> StreamInfo:
        """Failed result always carries Douyin request headers."""
        return super()._failed(url, error, error_code, headers=dict(DOUYIN_HEADERS), raw=raw)

    def _load_script_module(self) -> ModuleType:
        if self._cached_module is not None:
            return self._cached_module

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "douyin_record.py"
        if not script_path.exists():
            raise FileNotFoundError(f"missing script: {script_path}")

        spec = importlib.util.spec_from_file_location("douyin_record", str(script_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"unable to load spec for {script_path}")

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        DouyinAdapter._cached_module = module
        return module
