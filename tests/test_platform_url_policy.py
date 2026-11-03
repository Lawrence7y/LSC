from __future__ import annotations

import pytest

from lsc.platforms.credentials import CredentialContext, CredentialStatus
from lsc.platforms.direct import DirectAdapter
from lsc.platforms.generic import GenericPageAdapter
from lsc.platforms.url_policy import validate_public_url, validate_redirect_chain


def test_url_policy_rejects_private_and_metadata_targets():
    for url in (
        "http://127.0.0.1/live.flv",
        "http://10.0.0.1/live.flv",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost/live.flv",
        "http://service.localhost/live.flv",
        "http://metadata.google.internal/live.flv",
    ):
        assert validate_public_url(url)[0] is False
        assert DirectAdapter().can_handle(url) is False


class TestDevPrivateUrlEscapeHatch:
    """E2E 需要本地测试流，但 SSRF 防线必须继续拦回环地址 —— 只能靠开关。

    安全边界：开关只在**非打包**构建里生效；打包版即使环境变量为 1 也一律拒绝。
    """

    URL = "http://127.0.0.1:8080/a/live.m3u8"

    def test_disabled_by_default(self, monkeypatch) -> None:
        monkeypatch.delenv("LSC_DEV_ALLOW_PRIVATE_URLS", raising=False)
        monkeypatch.delenv("LSC_PACKAGED", raising=False)
        assert validate_public_url(self.URL)[0] is False

    def test_allows_loopback_in_dev_build(self, monkeypatch) -> None:
        monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
        monkeypatch.setenv("LSC_PACKAGED", "0")
        assert validate_public_url(self.URL)[0] is True

    def test_packaged_build_ignores_escape_hatch(self, monkeypatch) -> None:
        """打包版 Python 后端不是 frozen，判据只能来自主进程注入的 LSC_PACKAGED。"""
        monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
        monkeypatch.setenv("LSC_PACKAGED", "1")
        assert validate_public_url(self.URL)[0] is False

    def test_does_not_escape_non_ip_hostname_rules(self, monkeypatch) -> None:
        """放行开关只作用于 IP 判定分支，元数据主机名仍必须拒绝。"""
        monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
        monkeypatch.setenv("LSC_PACKAGED", "0")
        for url in (
            "http://metadata.google.internal/latest/meta-data",
            "http://localhost/live.flv",
        ):
            assert validate_public_url(url)[0] is False

    def test_redirect_chain_honours_escape_hatch(self, monkeypatch) -> None:
        monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
        monkeypatch.setenv("LSC_PACKAGED", "0")
        safe, reason = validate_redirect_chain(self.URL, timeout_sec=0.01)
        # 放行后不再在策略层拒绝（真实连接由 ffprobe 负责，这里可能因无服务而
        # 走"传输失败视为安全"的分支），关键是不再返回私网拒绝原因。
        assert "禁止访问本地" not in reason
        assert safe is True or reason == ""


def test_url_policy_accepts_public_stream_url(fake_dns):
    # 必须桩掉 DNS：本机 fake-ip 代理会把所有域名解析到保留段，
    # 真实解析下这条会（正确地）被拒，测的就不是"公网域名放行"了。
    fake_dns["cdn.example"] = ["93.184.216.34"]
    assert validate_public_url("https://cdn.example/live.flv")[0] is True
    assert DirectAdapter().can_handle("https://cdn.example/live.flv") is True


def test_redirect_policy_rejects_private_target_before_network_open():
    safe, reason = validate_redirect_chain("http://127.0.0.1/live.flv")

    assert safe is False
    assert reason


def test_redirect_policy_checks_each_location_without_following_unsafe_target(monkeypatch, fake_dns):
    fake_dns['public.example'] = ['93.184.216.34']
    import lsc.platforms.url_policy as policy

    class Response:
        def __init__(self, status, location=""):
            self.status = status
            self.headers = {"Location": location} if location else {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Opener:
        def __init__(self):
            self.calls = 0

        def open(self, _request, timeout):
            self.calls += 1
            return Response(302, "http://127.0.0.1/metadata")

    opener = Opener()
    monkeypatch.setattr(policy, "build_opener", lambda *_handlers: opener)

    safe, reason = policy.validate_redirect_chain("https://public.example/live.flv")

    assert safe is False
    assert reason
    assert opener.calls == 1


def test_generic_does_not_return_private_media_url():
    html = '<video src="http://127.0.0.1/live.m3u8"></video>'
    assert GenericPageAdapter()._find_stream_url(html) == ""


def test_generic_context_uses_scoped_proxy_timeout_and_headers(monkeypatch, fake_dns):
    fake_dns['page.example'] = ['93.184.216.34']
    fake_dns['cdn.example'] = ['93.184.216.34']
    seen = {}

    def fake_fetch(url, **kwargs):
        seen.update(kwargs)
        return '<title>Live</title>' + ('x' * 100) + 'https://cdn.example/live.m3u8'

    monkeypatch.setattr("lsc.platforms.generic.fetch_url", fake_fetch)
    result = GenericPageAdapter().parse_with_context(
        "https://page.example/live",
        CredentialContext(
            platform="generic",
            purpose="RESOLVE",
            status=CredentialStatus.AVAILABLE,
            headers={"Referer": "https://page.example/"},
            network_context={"proxy_url": "http://proxy.example:8080", "timeout_sec": 4},
        ),
    )

    assert not result.error
    assert seen["proxy_url"] == "http://proxy.example:8080"
    assert seen["timeout"] == 4
    assert seen["headers"]["Referer"] == "https://page.example/"


def test_safe_redirect_handler_validates_url_not_header_blob(monkeypatch):
    from urllib.request import Request

    from lsc.platforms.base import _SafeRedirectHandler

    seen: list[str] = []

    monkeypatch.setattr(
        "lsc.platforms.base._validate_network_url",
        lambda url: seen.append(str(url)),
    )
    monkeypatch.setattr(
        "urllib.request.HTTPRedirectHandler.redirect_request",
        lambda self, req, fp, code, msg, headers, newurl: Request(newurl),
    )
    handler = _SafeRedirectHandler()
    headers = {"Location": "https://cdn.example/live.flv", "Server": "Tengine"}
    new_req = handler.redirect_request(
        Request("https://tx.example/from.flv"),
        None,
        302,
        "Found",
        headers,
        "https://cdn.example/live.flv",
    )

    assert seen == ["https://cdn.example/live.flv"]
    assert new_req.full_url == "https://cdn.example/live.flv"


@pytest.fixture
def fake_dns(monkeypatch):
    """把域名解析换成可控桩。

    必须这么做，不能依赖真实 DNS：实测本机 fake-ip 代理会把**任何**域名
    （包括不存在的 .invalid）都解析到 198.18.0.x，于是"无法解析"这条路径
    在真 DNS 下根本走不到，测试会随网络环境飘。
    """
    import socket as _socket

    mapping: dict[str, list[str]] = {}

    def _getaddrinfo(host, port, **kwargs):
        if host not in mapping:
            raise _socket.gaierror(f"stub: no record for {host}")
        return [
            (2, 1, 6, "", (ip, port if isinstance(port, int) else 80))
            for ip in mapping[host]
        ]

    import lsc.platforms.url_policy as policy

    monkeypatch.setattr(policy.socket, "getaddrinfo", _getaddrinfo)
    return mapping


class TestDnsResolutionSsrf:
    """BUG-10：只拦字面 IP 是不够的，域名可以解析到内网/本机。

    旧实现对普通域名直接 `return True`，于是 ``a.127.0.0.1.nip.io`` 这类
    "解析到回环"的域名一路放行（实机复现过：能直接拉到本机 HTTP 服务）。
    """

    def test_domain_resolving_to_loopback_is_rejected(self, monkeypatch) -> None:
        import lsc.platforms.url_policy as policy

        monkeypatch.setattr(
            policy, "_resolve_all_public",
            lambda host, port: (False, "禁止访问本地、内网、链路本地或云元数据地址", ("127.0.0.1",)),
        )
        safe, reason = policy.validate_public_url("http://a.127.0.0.1.nip.io:8080/a/live.m3u8")
        assert safe is False
        assert reason

    def test_domain_resolving_to_private_ip_is_rejected(self, fake_dns) -> None:
        """全部 A/AAAA 记录必须逐个校验，任一命中即拒绝。"""
        import lsc.platforms.url_policy as policy

        fake_dns["multi.example"] = ["93.184.216.34", "10.0.0.7"]
        ok, reason, ips = policy._resolve_all_public("multi.example", 80)
        assert ok is False
        assert ips == ("10.0.0.7", "93.184.216.34")

    def test_domain_with_only_public_records_passes(self, fake_dns) -> None:
        import lsc.platforms.url_policy as policy

        fake_dns["ok.example"] = ["93.184.216.34"]
        ok, reason, _ips = policy._resolve_all_public("ok.example", 80)
        assert ok is True, reason

    def test_unresolvable_domain_is_rejected_not_allowed(self, fake_dns) -> None:
        """解析失败必须按不安全处理。

        宁可让平台解析报出真实错误，也不要放行一个我们无法判定归属的目标。
        """
        import lsc.platforms.url_policy as policy

        ok, reason, ips = policy._resolve_all_public("no-such-host-xyz.invalid", 80)
        assert ok is False
        assert "解析" in reason
        assert ips == ()

    def test_literal_private_ip_still_rejected(self) -> None:
        import lsc.platforms.url_policy as policy

        for url in ("http://10.0.0.1/x", "http://192.168.1.5/x", "http://127.0.0.1/x"):
            assert policy.validate_public_url(url)[0] is False

    def test_cloud_metadata_always_blocked(self) -> None:
        import lsc.platforms.url_policy as policy

        assert policy.validate_public_url("http://169.254.169.254/latest/meta-data")[0] is False


class TestReservedNetworkPolicy:
    """保留段（fake-ip 代理常用 198.18.0.0/15）的策略选择。

    **2026-11-03 实测背景**：开启 fake-ip 的 DNS 代理会把所有域名解析到
    198.18.0.0/15。放行保留段看似能救这类用户，但实测表明**放行后
    ``a.127.0.0.1.nip.io`` 也会一并通过** —— 在 fake-ip 环境下所有目标
    看起来都一样，放行等于 SSRF 防护整体失效。

    因此默认取安全侧（阻断），需要时用 LSC_ALLOW_RESERVED_HOSTS=1 显式放宽。
    """

    def test_reserved_networks_are_blocked_by_default(self, monkeypatch) -> None:
        import lsc.platforms.url_policy as policy

        monkeypatch.delenv("LSC_ALLOW_RESERVED_HOSTS", raising=False)
        monkeypatch.delenv("LSC_PACKAGED", raising=False)
        import ipaddress

        assert policy._address_is_blocked(ipaddress.ip_address("198.18.0.17")) is True

    def test_reserved_networks_can_be_explicitly_allowed(self, monkeypatch) -> None:
        import ipaddress

        import lsc.platforms.url_policy as policy

        monkeypatch.setenv("LSC_ALLOW_RESERVED_HOSTS", "1")
        assert policy._address_is_blocked(
            ipaddress.ip_address("198.18.0.17"), hostname="cdn.example.com"
        ) is False

    def test_allowing_reserved_does_not_unblock_private_ranges(self, monkeypatch) -> None:
        """放宽保留段**不得**顺带放开真正的私有网段。"""
        import ipaddress

        import lsc.platforms.url_policy as policy

        monkeypatch.setenv("LSC_ALLOW_RESERVED_HOSTS", "1")
        for ip in ("10.0.0.1", "192.168.1.1", "127.0.0.1", "169.254.169.254", "172.16.0.1"):
            assert policy._address_is_blocked(ipaddress.ip_address(ip)) is True, ip

    def test_reserved_hits_are_counted(self, monkeypatch) -> None:
        """放行必须留痕：计数可被诊断出口读取。"""
        import ipaddress

        import lsc.platforms.url_policy as policy

        monkeypatch.setenv("LSC_ALLOW_RESERVED_HOSTS", "1")
        before = policy.reserved_network_hits().get("198.18.0.99", 0)
        policy._address_is_blocked(ipaddress.ip_address("198.18.0.99"), hostname="x.example")
        assert policy.reserved_network_hits().get("198.18.0.99", 0) == before + 1
