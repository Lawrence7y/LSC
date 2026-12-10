from __future__ import annotations

import socket
import sys

import lsc.platforms.url_policy as policy
from lsc.platforms.credentials import CredentialContext, CredentialStatus
from lsc.platforms.direct import DirectAdapter
from lsc.platforms.generic import GenericPageAdapter
from lsc.platforms.url_policy import validate_public_url, validate_redirect_chain


def _fake_getaddrinfo(mapping: dict[str, list[str]]):
    """Return a ``socket.getaddrinfo`` replacement driven by *mapping*.

    Keys are hostnames; values are lists of IP addresses (v4 or v6) the host
    should resolve to.  Hosts not present in the mapping raise ``gaierror``.
    """

    def _resolve(host, port, *args, **kwargs):
        host = host.rstrip(".").lower()
        addrs = mapping.get(host)
        if addrs is None:
            raise socket.gaierror(f"name does not resolve: {host}")
        results = []
        for addr in addrs:
            family = socket.AF_INET6 if ":" in addr else socket.AF_INET
            results.append((family, socket.SOCK_STREAM, 6, "", (addr, 0)))
        return results

    return _resolve


# ---------------------------------------------------------------------------
# existing behaviour (updated to stub DNS so tests stay offline)
# ---------------------------------------------------------------------------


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


def test_url_policy_accepts_public_stream_url(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo", _fake_getaddrinfo({"cdn.example": ["93.184.216.34"]})
    )
    assert validate_public_url("https://cdn.example/live.flv")[0] is True
    assert DirectAdapter().can_handle("https://cdn.example/live.flv") is True


def test_redirect_policy_rejects_private_target_before_network_open():
    safe, reason = validate_redirect_chain("http://127.0.0.1/live.flv")

    assert safe is False
    assert reason


def test_redirect_policy_checks_each_location_without_following_unsafe_target(
    monkeypatch,
):
    monkeypatch.setattr(
        socket, "getaddrinfo", _fake_getaddrinfo({"public.example": ["93.184.216.34"]})
    )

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


def test_generic_context_uses_scoped_proxy_timeout_and_headers(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({
            "cdn.example": ["93.184.216.34"],
        }),
    )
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


# ---------------------------------------------------------------------------
# new SSRF-defence cases (all offline via monkeypatched getaddrinfo)
# ---------------------------------------------------------------------------


def test_rejects_domain_resolving_to_loopback(monkeypatch):
    """a.127.0.0.1.nip.io resolves to 127.0.0.1 — must be blocked."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"a.127.0.0.1.nip.io": ["127.0.0.1"]}),
    )
    safe, reason = validate_public_url("http://a.127.0.0.1.nip.io:8080/a/live.m3u8")
    assert safe is False
    assert reason


def test_rejects_domain_resolving_to_private(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"stream.corp.local": ["10.0.0.5"]}),
    )
    safe, reason = validate_public_url("http://stream.corp.local/live.flv")
    assert safe is False
    assert reason


def test_rejects_domain_with_mixed_public_and_private_addresses(monkeypatch):
    """If any record is private the whole hostname must be rejected."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"dual.example": ["93.184.216.34", "10.0.0.1"]}),
    )
    safe, _reason = validate_public_url("http://dual.example/live.flv")
    assert safe is False


def test_redirect_chain_second_hop_private_is_rejected(monkeypatch):
    """First hop public, second hop resolves to private — must be blocked."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({
            "public.example": ["93.184.216.34"],
            "cdn-internal.example": ["192.168.1.10"],
        }),
    )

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
            if self.calls == 1:
                return Response(302, "http://cdn-internal.example/live.flv")
            return Response(200)

    monkeypatch.setattr(policy, "build_opener", lambda *_h: Opener())

    safe, reason = validate_redirect_chain("https://public.example/live.flv")
    assert safe is False
    assert reason


def test_rejects_literal_ipv6_loopback():
    safe, _reason = validate_public_url("http://[::1]/live.flv")
    assert safe is False


def test_rejects_literal_ipv6_private():
    safe, _reason = validate_public_url("http://[fc00::1]/live.flv")
    assert safe is False


def test_rejects_ipv6_link_local_with_scope(monkeypatch):
    """Scope suffix must be stripped before the check."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"scoped.example": ["fe80::1%eth0"]}),
    )
    safe, _reason = validate_public_url("http://scoped.example/live.flv")
    assert safe is False


def test_rejects_metadata_link_local():
    safe, _reason = validate_public_url("http://169.254.169.254/latest/meta-data")
    assert safe is False


def test_rejects_domain_resolving_to_metadata_address(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"sneaky.example": ["169.254.169.254"]}),
    )
    safe, _reason = validate_public_url("http://sneaky.example/latest/meta-data")
    assert safe is False


def test_rejects_domain_when_dns_fails(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({}))
    safe, reason = validate_public_url("http://nonexistent.invalid/live.flv")
    assert safe is False
    assert "解析失败" in reason


def test_dev_allow_private_bypasses_private_ip(monkeypatch):
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.delenv("LSC_PACKAGED", raising=False)
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    monkeypatch.delattr(sys, "frozen", raising=False)

    safe, _reason = validate_public_url("http://10.0.0.1/live.flv")
    assert safe is True


def test_dev_allow_private_bypasses_domain_resolving_to_private(monkeypatch):
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.delenv("LSC_PACKAGED", raising=False)
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"internal.example": ["10.0.0.1"]}),
    )

    safe, _reason = validate_public_url("http://internal.example/live.flv")
    assert safe is True


def test_dev_allow_private_does_not_bypass_dns_failure(monkeypatch):
    """The switch only relaxes address checks, not DNS resolution failures."""
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.delenv("LSC_PACKAGED", raising=False)
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({}))

    safe, reason = validate_public_url("http://nonexistent.invalid/live.flv")
    assert safe is False
    assert "解析失败" in reason


def test_dev_allow_private_ignored_when_packaged_via_env(monkeypatch):
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.setenv("LSC_PACKAGED", "1")
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)

    safe, _reason = validate_public_url("http://10.0.0.1/live.flv")
    assert safe is False


def test_dev_allow_private_ignored_when_frozen(monkeypatch):
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.delenv("LSC_PACKAGED", raising=False)
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    sys.frozen = True  # type: ignore[attr-defined]
    try:
        safe, _reason = validate_public_url("http://10.0.0.1/live.flv")
        assert safe is False
    finally:
        delattr(sys, "frozen")


def test_dev_allow_private_logs_warning_once(monkeypatch):
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.delenv("LSC_PACKAGED", raising=False)
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    monkeypatch.delattr(sys, "frozen", raising=False)

    warnings: list[str] = []
    monkeypatch.setattr(policy._logger, "warning", lambda msg: warnings.append(msg))

    validate_public_url("http://10.0.0.1/a.flv")
    validate_public_url("http://10.0.0.1/b.flv")

    assert len(warnings) == 1
    assert "私网" in warnings[0]


def test_normal_public_domain_accepted(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"cdn.example.com": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]}),
    )
    safe, _reason = validate_public_url("https://cdn.example.com/live.m3u8")
    assert safe is True


# ---------------------------------------------------------------------------
# proxy fake-ip (198.18.0.0/15) — Clash/Surge fake-ip-range
# ---------------------------------------------------------------------------


def test_fake_ip_domain_accepted_and_warning_only_once(monkeypatch):
    """198.18.0.0/15 is proxy fake-ip, treated as public; WARNING fires once."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"example.com": ["198.18.0.90"]}),
    )
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)

    warnings: list[str] = []
    monkeypatch.setattr(policy._logger, "warning", lambda msg: warnings.append(msg))

    safe1, _ = validate_public_url("http://example.com/x")
    safe2, _ = validate_public_url("http://example.com/y")

    assert safe1 is True
    assert safe2 is True
    assert len(warnings) == 1
    assert "fake-ip" in warnings[0]
    assert policy._FAKE_IP_WARNED is True


def test_fake_ip_still_rejects_real_private_networks(monkeypatch):
    """10/8, 192.168/16, 127/8, 169.254/16 still rejected under fake-ip DNS."""
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    for host, addr in (
        ("ten.example", "10.1.2.3"),
        ("oneninetwo.example", "192.168.1.1"),
        ("loopback.example", "127.0.0.1"),
        ("metadata.example", "169.254.169.254"),
    ):
        monkeypatch.setattr(
            socket, "getaddrinfo", _fake_getaddrinfo({host: [addr]})
        )
        safe, reason = validate_public_url(f"http://{host}/x")
        assert safe is False, f"{addr} should be rejected"
        assert reason


def test_fake_ip_mixed_with_private_is_rejected(monkeypatch):
    """If any record is real private, the whole hostname is rejected."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"mixed.example": ["198.18.0.90", "10.1.2.3"]}),
    )
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)

    safe, reason = validate_public_url("http://mixed.example/x")
    assert safe is False
    assert reason


def test_dns_failure_rejected_even_with_dev_allow(monkeypatch):
    """kind == 'dns_error' must not be relaxed by the dev switch."""
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.delenv("LSC_PACKAGED", raising=False)
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo({}))

    safe, reason = validate_public_url("http://nonexistent.invalid/x")
    assert safe is False
    assert "解析失败" in reason


def test_fake_ip_accepted_without_dev_switch():
    """fake-ip is treated as public on its own — no env switch needed."""
    # Use a literal fake-ip host to avoid DNS; the literal path goes through
    # _is_safe_address which also has the fake-ip exception.
    safe, _reason = validate_public_url("http://198.18.0.90/x")
    assert safe is True


def test_fake_ip_packaged_still_accepted_as_public(monkeypatch):
    """Packaged mode: fake-ip still accepted (it's public, not via dev switch)."""
    monkeypatch.setenv("LSC_PACKAGED", "1")
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"example.com": ["198.18.0.90"]}),
    )

    safe, _reason = validate_public_url("http://example.com/x")
    assert safe is True


def test_fake_ip_packaged_still_rejects_real_private(monkeypatch):
    """Packaged mode: real private networks still rejected."""
    monkeypatch.setenv("LSC_PACKAGED", "1")
    monkeypatch.setenv("LSC_DEV_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.setattr(policy, "_DEV_ALLOW_WARNED", False)
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)

    safe, _reason = validate_public_url("http://10.1.2.3/x")
    assert safe is False


def test_literal_127_still_rejected_on_fake_ip_dns(monkeypatch):
    """Lead's reproduction: 127.0.0.1 literal must still be rejected."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo({"example.com": ["198.18.0.90"]}),
    )
    monkeypatch.setattr(policy, "_FAKE_IP_WARNED", False)

    safe, _reason = validate_public_url("http://example.com/x")
    assert safe is True

    safe_literal, reason_literal = validate_public_url("http://127.0.0.1:8080/x")
    assert safe_literal is False
    assert reason_literal
