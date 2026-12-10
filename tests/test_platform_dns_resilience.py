"""DNS 抖动不得把有效直播链接降级（2026-12-10 CI 事故守卫）。

事故：CI runner 上 `cdn.example.com` 不解析 ⇒ `DirectAdapter.can_handle` 直接
False ⇒ registry 扫完整张表无人接手 ⇒ `parse_stream()` 返回 `platform="unknown"`；
同一条 DNS 失败还会在候选过滤里把所有候选丢光 ⇒ `NO_STREAM_CANDIDATE`
（用户读到的是"未找到可用的直播流候选" = "主播没开播"）。

结论（本文件锁住的口径）：
- **识别阶段（can_handle）绝不查 DNS**：语法合格就算认出；
- **解析/候选阶段 DNS 失败不判死**：内网/回环/元数据仍然一律拒绝，
  连通性交给 probe / FFmpeg 的实际连接；
- **连接前校验（validate_public_url）保持 fail-closed**：那里失败要
  立刻挡住请求，语义不变（见 tests/test_platform_url_policy.py）。
"""
from __future__ import annotations

import socket

import pytest

from lsc.platforms.base import StreamInfo
from lsc.platforms.direct import DirectAdapter
from lsc.platforms.generic import GenericPageAdapter
from lsc.platforms.registry import parse_stream
from lsc.platforms.resolver import ResolveRequest, resolve_stream_v2
from lsc.platforms.url_policy import (
    validate_public_url,
    validate_stream_candidate,
    validate_url_syntax,
)


def _dns_down(host, port, *args, **kwargs):
    raise socket.gaierror(f"name does not resolve: {host}")


def _dns_never_called(host, port, *args, **kwargs):
    raise AssertionError(f"识别阶段不得解析 DNS: {host}")


@pytest.fixture()
def dns_down(monkeypatch):
    """所有域名解析都失败（等价 CI runner 里查不到 fake 域名的状态）。"""
    monkeypatch.setattr(socket, "getaddrinfo", _dns_down)


def test_can_handle_never_resolves_dns(monkeypatch):
    """can_handle 是纯字符串判定：一旦在这里查 DNS，DNS 抖动就会改判平台。"""
    monkeypatch.setattr(socket, "getaddrinfo", _dns_never_called)

    assert DirectAdapter().can_handle("https://cdn.example.com/live.m3u8") is True
    assert GenericPageAdapter().can_handle("https://page.example.com/room/1") is True


def test_validate_url_syntax_never_resolves_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _dns_never_called)

    assert validate_url_syntax("https://cdn.example.com/live.m3u8") == (True, "")
    assert validate_url_syntax("http://127.0.0.1/live.flv")[0] is False


def test_direct_adapter_still_detected_when_dns_fails(dns_down):
    """事故复现点：DNS 全挂时直链仍必须被识别成 direct，而不是 unknown。"""
    assert DirectAdapter().can_handle("https://cdn.example.com/live.m3u8") is True

    info = parse_stream("https://cdn.example.com/live/room.flv")

    assert info.platform == "direct"
    assert info.is_live is True
    assert info.stream_url == "https://cdn.example.com/live/room.flv"


def test_direct_parse_strips_surrounding_whitespace_when_dns_fails(dns_down):
    url = "  https://cdn.example.com/path/live.m3u8?token=abc  "

    info = parse_stream(url)

    assert info.platform == "direct"
    assert info.stream_url == url.strip()
    assert info.quality_urls == {"origin": url.strip()}


def test_private_and_metadata_targets_still_rejected_when_dns_fails(dns_down):
    """放行的只有"解析不出来"，内网/回环/元数据与 DNS 无关，必须继续拒绝。"""
    for url in (
        "http://127.0.0.1/live.flv",
        "http://10.0.0.1/live.flv",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost/live.flv",
        "http://service.localhost/live.flv",
    ):
        assert validate_url_syntax(url)[0] is False, url
        assert validate_stream_candidate(url)[0] is False, url
        assert DirectAdapter().can_handle(url) is False, url


def test_validate_public_url_keeps_failing_closed_on_dns_error(dns_down):
    """连接前校验的语义不变：解析失败即挡住请求（旧口径，别被本文件带歪）。"""
    safe, reason = validate_public_url("https://cdn.example.com/live.m3u8")

    assert safe is False
    assert "解析失败" in reason


def test_validate_stream_candidate_allows_only_dns_error(dns_down):
    safe, reason = validate_stream_candidate("https://cdn.example.com/live.m3u8")

    assert safe is True
    assert reason == ""


def test_resolver_keeps_candidates_when_dns_fails(dns_down):
    """候选不再因为 DNS 抖动被清空（NO_STREAM_CANDIDATE 的直接来源）。"""

    class FakeAdapter:
        platform = "direct"
        display_name = "Direct"

        def can_handle(self, url):
            return url.startswith("https://room.example")

        def parse(self, url):
            return StreamInfo(
                platform="direct",
                room_url=url,
                stream_url="https://cdn.example/origin.flv",
                selected_quality="origin",
                quality_urls={
                    "origin": "https://cdn.example/origin.flv",
                    "hd": "https://cdn.example/hd.flv",
                },
                is_live=True,
            )

    result = resolve_stream_v2(
        ResolveRequest("https://room.example/live"),
        adapters=[FakeAdapter()],
    )

    assert result.ok is True, result.error
    assert len(result.candidates) == 2


def test_resolver_still_drops_private_candidates_when_dns_fails(dns_down):
    class FakeAdapter:
        platform = "direct"
        display_name = "Direct"

        def can_handle(self, url):
            return True

        def parse(self, url):
            return StreamInfo(
                platform="direct",
                room_url=url,
                stream_url="http://127.0.0.1/origin.flv",
                selected_quality="origin",
                quality_urls={"origin": "http://127.0.0.1/origin.flv"},
                is_live=True,
            )

    result = resolve_stream_v2(
        ResolveRequest("https://room.example/live"),
        adapters=[FakeAdapter()],
    )

    assert result.candidates == ()
