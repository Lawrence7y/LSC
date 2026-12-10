"""平台自检的凭据状态口径（2026-12-10）。

现场：真实抖音房间 Cookie 明明是 AVAILABLE，run_platform_self_check 却报
credential_status=NOT_CONFIGURED —— 因为 resolve 在 **deadline 早退**分支
构造 ResolveResult 时没填 credential_status，acceptance 报告回落到默认值。
这会误导用户去重配凭据（真正原因是网络尖峰）。
"""
from __future__ import annotations

import time

from lsc.platforms.credentials import CredentialStatus
from lsc.platforms.resolver import ResolveRequest, resolve_stream_v2


class _StubProvider:
    """status 固定返回 AVAILABLE 的凭据提供者（不真读 Cookie）。"""

    def get_status(self, platform: str, account_ref: str = "default") -> CredentialStatus:
        return CredentialStatus.AVAILABLE

    def get_context(self, platform: str, account_ref: str = "default", purpose: str = "RESOLVE"):
        raise AssertionError("deadline 早退不应去取凭据上下文")


def test_deadline_early_exit_reports_real_credential_status() -> None:
    request = ResolveRequest(
        source_url="https://live.douyin.com/59475730286",
        deadline_monotonic=time.monotonic() - 1.0,
    )
    result = resolve_stream_v2(request, credential_provider=_StubProvider())
    assert getattr(result.error, "code", "") == "UPSTREAM_TIMEOUT"
    assert result.credential_status == CredentialStatus.AVAILABLE, (
        "deadline 早退必须如实带凭据状态；否则自检报告会把网络超时谎报成「未配 Cookie」"
    )


def test_deadline_early_exit_keeps_platform_identity() -> None:
    request = ResolveRequest(
        source_url="https://live.douyin.com/59475730286",
        deadline_monotonic=time.monotonic() - 1.0,
    )
    result = resolve_stream_v2(request, credential_provider=_StubProvider())
    assert result.platform == "douyin", "早退也要给出识别到的平台，便于报告定位"


def test_acceptance_resolve_budget_covers_observed_spike() -> None:
    """resolve 预算必须覆盖实测尖峰（抖音单次解析偶发 22s）。"""
    from lsc.platforms.acceptance import AcceptanceOptions

    options = AcceptanceOptions(source_url="https://live.douyin.com/59475730286")
    assert options.resolve_timeout_sec >= 30.0, (
        f"resolve 预算 {options.resolve_timeout_sec}s 小于实测尖峰 22s，一次抖动就会误判失败"
    )
