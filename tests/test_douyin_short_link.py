"""抖音分享短链（v.douyin.com）路由与解析守卫（2026-12-10）。

现场：用户从 App「复制链接」拿到的是 `v.douyin.com/xxxx` 短链。修复前它：
1. **不匹配** `DouyinAdapter.can_handle`（只认 `live.douyin.com`）⇒ 落到 GenericPage；
2. GenericPage 探测时**不带抖音 Referer/UA** ⇒ CDN 直接 403；
3. 用户看到的是「未找到直播流」，而同一个直播间用 `live.douyin.com/房间号` 直链一切正常。

真实直播间实测（2026-12-10，`live.douyin.com/59475730286`）：
修复后直链解析出 `platform=douyin`、主播名、标题与真实 CDN FLV 地址，
并且录到 105.7 MB / 44.5 s / h264 1920x1080 的有效 MP4。
"""
from __future__ import annotations

import pytest

from lsc.platforms.douyin import DouyinAdapter
from lsc.platforms.registry import _URL_ROUTER

SHORT_URL = "https://v.douyin.com/XGRtmKj1LXA/"
LIVE_URL = "https://live.douyin.com/59475730286?enter_from_merge=link_share"


def test_short_link_hosts_are_routed_to_douyin() -> None:
    """路由表必须把短链指给 douyin，否则会走 GenericPage（无抖音头 ⇒ 403）。"""
    for host in ("v.douyin.com", "www.iesdouyin.com", "iesdouyin.com"):
        assert _URL_ROUTER.get(host) == ("douyin",), f"{host} 未路由到 douyin 适配器"


def test_douyin_adapter_claims_short_links() -> None:
    adapter = DouyinAdapter()
    assert adapter.can_handle(SHORT_URL) is True
    # 直链仍要能接管（回归）
    assert adapter.can_handle(LIVE_URL) is True


def test_short_link_is_resolved_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """_parse 必须先解析短链，再把「直链」交给 _parse_live_room。

    否则 _parse_live_room 会拿 v.douyin.com 当直播间地址去请求 API，报「未开播」。
    """
    seen: dict[str, str] = {}

    def fake_resolve(url, *, headers=None, timeout_sec=8.0, proxy_url="", max_redirects=5):
        seen["url"] = url
        seen["referer"] = (headers or {}).get("Referer", "")
        return "https://live.douyin.com/59475730286", ""

    monkeypatch.setattr(
        "lsc.platforms.url_policy.resolve_redirect_target", fake_resolve
    )
    parsed_urls: list[str] = []

    def fake_parse_live_room(self, url, **kwargs):
        parsed_urls.append(url)
        raise RuntimeError("stop here")

    monkeypatch.setattr(DouyinAdapter, "_parse_live_room", fake_parse_live_room)

    adapter = DouyinAdapter()
    with pytest.raises(RuntimeError):
        adapter._parse(SHORT_URL)

    assert seen["url"] == SHORT_URL
    assert "douyin" in seen["referer"], "解析短链必须带抖音 Referer，否则会被反爬拦"
    assert parsed_urls and parsed_urls[0].startswith("https://live.douyin.com/")


def test_short_link_resolution_failure_falls_back_to_original(monkeypatch: pytest.MonkeyPatch) -> None:
    """短链解析失败时原样返回，让下游报真实原因，而不是编一个「短链失败」。"""
    monkeypatch.setattr(
        "lsc.platforms.url_policy.resolve_redirect_target",
        lambda url, **kwargs: ("", "dns failure"),
    )
    adapter = DouyinAdapter()
    assert adapter._resolve_short_link(SHORT_URL) == SHORT_URL


def test_direct_live_url_skips_redirect_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """直链不该多做一次重定向探测（每房一次额外 HTTP 请求）。"""
    called = {"n": 0}

    def boom(url, **kwargs):
        called["n"] += 1
        return url, ""

    monkeypatch.setattr("lsc.platforms.url_policy.resolve_redirect_target", boom)
    adapter = DouyinAdapter()
    assert adapter._resolve_short_link(LIVE_URL) == LIVE_URL
    assert called["n"] == 0


# ── 分享落地页（webcast.amemv.com）→ webRid ────────────────────────────────

LANDING = "https://webcast.amemv.com/douyin/webcast/reflow/7717597551335607082?u_code=33ff9kal6ba3"


def test_share_landing_page_yields_web_rid(monkeypatch: pytest.MonkeyPatch) -> None:
    """落地页 HTML 里的 webRid 要能拼回 live.douyin.com 直链。

    真实样本（2026-12-10 抓取）里字段被多重转义：\"webRid\":\"59475730286\"；
    页面同时还有 roomId（内部 id）—— 不能用 roomId 当房间号，否则拼出来的地址打不开。
    """
    monkeypatch.setattr(
        "lsc.platforms.url_policy.resolve_redirect_target",
        lambda url, **kwargs: (LANDING, ""),
    )
    html = "{\"\"webRid\":\"59475730286\",\"roomId\":\"7717597551335607082\"}"
    monkeypatch.setattr("lsc.platforms.douyin.fetch_url", lambda url, **kwargs: html)

    adapter = DouyinAdapter()
    assert adapter._resolve_short_link(SHORT_URL) == "https://live.douyin.com/59475730286"


def test_share_landing_without_web_rid_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """落地页拿不到 webRid 时返回原短链，由下游报真实原因（不编造地址）。"""
    monkeypatch.setattr(
        "lsc.platforms.url_policy.resolve_redirect_target",
        lambda url, **kwargs: (LANDING, ""),
    )
    monkeypatch.setattr("lsc.platforms.douyin.fetch_url", lambda url, **kwargs: "<html>no ids</html>")
    adapter = DouyinAdapter()
    assert adapter._resolve_short_link(SHORT_URL) == SHORT_URL


def test_share_landing_fetch_error_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "lsc.platforms.url_policy.resolve_redirect_target",
        lambda url, **kwargs: (LANDING, ""),
    )

    def boom(url, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr("lsc.platforms.douyin.fetch_url", boom)
    adapter = DouyinAdapter()
    assert adapter._resolve_short_link(SHORT_URL) == SHORT_URL


def test_live_douyin_url_in_landing_html_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底规则：HTML 里直接出现 live.douyin.com/<数字> 也要认。"""
    monkeypatch.setattr(
        "lsc.platforms.url_policy.resolve_redirect_target",
        lambda url, **kwargs: (LANDING, ""),
    )
    monkeypatch.setattr(
        "lsc.platforms.douyin.fetch_url",
        lambda url, **kwargs: '<a href="https://live.douyin.com/59475730286">进入直播间</a>',
    )
    adapter = DouyinAdapter()
    assert adapter._resolve_short_link(SHORT_URL) == "https://live.douyin.com/59475730286"
