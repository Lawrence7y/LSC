"""Shared test fixtures."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Add repo root and python-backend so tests can import lsc and handlers
import sys

_repo_root = os.path.join(os.path.dirname(__file__), '..')
_python_backend = os.path.join(_repo_root, 'python-backend')
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)

from lsc.config import LscConfig  # noqa: E402

# ── DNS 桩：让 URL 策略测试不依赖本机网络 ─────────────────────────────
#
# `lsc.platforms.url_policy.validate_public_url` 现在会解析域名并校验全部
# A/AAAA 记录（BUG-10）。真实 DNS 有两个问题：
#   1. 测试里的 example.com 等域名会走公网，CI 上可能超时或不可达；
#   2. 本机实测（2026-11-03）装着 fake-ip 模式的代理时，**任何**域名
#      （包括不存在的 .invalid）都被解析到 198.18.0.0/15，导致
#      "公网域名放行"与"解析失败拒绝"两条路径根本无法区分。
#
# 因此在测试进程中统一把 getaddrinfo 换成确定性桩：默认所有主机名解析到
# 一个公网地址；需要特例的用例用 monkeypatch 覆盖 `_TEST_DNS_OVERRIDES`。
_TEST_PUBLIC_IP = "93.184.216.34"
_TEST_DNS_OVERRIDES: dict[str, list[str] | None] = {}


def _looks_like_hostname(host: str) -> bool:
    """真域名才走桩；字面 IP / localhost / 单标签主机名交给真实解析。

    判据必须是「至少一个点 且 顶级标签含字母」：
    ``127.0.0.1`` 去点后也是纯字母数字，只按 isalnum 判断会把它当域名，
    于是字面回环被桩成公网地址（实测踩过）。
    """
    if host in ("localhost", "localhost.localdomain"):
        return False
    parts = host.split(".")
    if len(parts) < 2:
        return False
    tld = parts[-1]
    if not tld.isalpha():
        return False
    return all(part.replace("-", "").isalnum() for part in parts if part)


def _install_test_dns_stub() -> None:
    import socket as _socket

    real_getaddrinfo = _socket.getaddrinfo

    def _stub_getaddrinfo(host, port, *args, **kwargs):
        key = str(host).lower()
        if key in _TEST_DNS_OVERRIDES:
            ips = _TEST_DNS_OVERRIDES[key]
            if ips is None:
                raise _socket.gaierror(f"test stub: no record for {host}")
        elif _looks_like_hostname(key):
            ips = [_TEST_PUBLIC_IP]
        else:
            # 字面 IP、IPv6 等交给真实解析
            return real_getaddrinfo(host, port, *args, **kwargs)
        fam = _socket.AF_INET
        return [
            (fam, _socket.SOCK_STREAM, _socket.IPPROTO_TCP, "", (ip, port if isinstance(port, int) else 80))
            for ip in ips
        ]

    _socket.getaddrinfo = _stub_getaddrinfo  # type: ignore[assignment]


@pytest.fixture(scope="session", autouse=True)
def _dns_stub():
    """全测试套件生效：见上方注释。"""
    _install_test_dns_stub()
    yield


@pytest.fixture
def dns_overrides():
    """用例级 DNS 特例：``dns_overrides["evil.example"] = ["10.0.0.1"]``。

    设成 ``None`` 表示"解析失败"。
    """
    _TEST_DNS_OVERRIDES.clear()
    yield _TEST_DNS_OVERRIDES
    _TEST_DNS_OVERRIDES.clear()


@pytest.fixture
def sample_config(tmp_path):
    """Provide a minimal LscConfig for testing.

    Uses a nonexistent ffmpeg/ffprobe path so that capture.start() fails
    deterministically without depending on the host environment.
    """
    return LscConfig(
        ffmpeg_path="nonexistent_ffmpeg_binary",
        ffprobe_path="nonexistent_ffprobe_binary",
        output_path=str(tmp_path / "output"),
        output_dir=str(tmp_path / "output"),
    )
