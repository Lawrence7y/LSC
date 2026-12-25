"""W6 regression tests: platform resilience, cookie/expiry robustness, model whitelist, packaging pins.

Covers:
- RISK-018: Douyu dynamic did, Douyin bounded fallback timeout, V2 fresh cache reuse,
  standardized 401/403 + schema/signature degradation signals.
- RISK-019: Chrome v20 App-Bound Encryption status, strict stream expiry whitelist/window,
  unified Cookie header policy across probe/ingest per capabilities.auth_mode.
- RISK-012: 5-file runtime model whitelist and <= 20 MiB budget.
- RISK-020: dependency platform split/pins, FFmpeg/uv pinning + SHA-256, long-path guidance.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]


# ── RISK-018: Douyu dynamic did ──────────────────────────────────────────


def test_douyu_generates_fresh_valid_32hex_did_per_parse(monkeypatch) -> None:
    from lsc.platforms.douyu import DouyuAdapter

    seen_dids: list[str] = []
    adapter = DouyuAdapter()

    def fake_post_form(url, data, **kwargs):  # noqa: ARG001
        seen_dids.append(str(data["did"]))
        return {
            "error": 0,
            "data": {
                "rtmp_url": "https://hlshw3a.example/live",
                "rtmp_live": "178432abc.flv?token=preview",
            },
        }

    monkeypatch.setattr(adapter, "_post_form", fake_post_form)

    first = adapter._fetch_preview_stream("178432")
    second = adapter._fetch_preview_stream("178432")

    assert ".flv" in first
    assert ".flv" in second
    assert len(seen_dids) == 2
    assert seen_dids[0] != seen_dids[1], "did 必须每次 parse 重新生成，不能是固定常量"
    for did in seen_dids:
        assert re.fullmatch(r"[0-9a-f]{32}", did), did
    # Adapter stays stateless: did is a local variable, never an instance attr.
    assert not hasattr(adapter, "did")
    assert "10000000000000000000000000001501" not in (
        ROOT / "lsc" / "platforms" / "douyu.py"
    ).read_text(encoding="utf-8")


# ── RISK-018: Douyin bounded fallback timeout (<= 35s) ───────────────────


def test_douyin_fallback_timeout_is_bounded_to_35s_budget(monkeypatch) -> None:
    from lsc.platforms.douyin import DouyinAdapter

    seen: dict[str, object] = {}

    class FakeDouyinModule:
        @staticmethod
        def fetch_page(url, cookies=None, *, proxy_url="", timeout_sec=None):  # noqa: ARG004
            seen["timeout_sec"] = timeout_sec
            seen["proxy_url"] = proxy_url
            return "<html>fake</html>", None

        @staticmethod
        def extract_ssr_data(html):  # noqa: ARG004
            return {
                "isLive": True,
                "title": "抖音直播",
                "streamerName": "主播",
                "streamUrl": "https://pull.example.com/live.flv",
                "qualityUrls": {"origin": "https://pull.example.com/live.flv"},
            }

    adapter = DouyinAdapter()
    monkeypatch.setattr(adapter, "_load_script_module", lambda: FakeDouyinModule)
    monkeypatch.setattr(adapter, "_get_douyin_cookies", lambda: {"ttwid": "x"})

    info = adapter.parse("https://live.douyin.com/123456")
    assert info.is_live is True
    timeout_sec = float(seen["timeout_sec"])  # type: ignore[arg-type]
    # scripts/douyin_record.py does 4 attempts with 1+2+3s backoff.
    assert 1.0 <= timeout_sec <= 7.25
    assert timeout_sec * 4 + 6.0 <= 35.0, "最坏总墙钟必须 <= 35s（旧实现 86s）"


def test_douyin_fallback_enforces_wall_clock_budget(monkeypatch) -> None:
    from lsc.platforms import douyin as douyin_mod

    monkeypatch.setattr(douyin_mod, "_DOUYIN_SCRIPT_TOTAL_BUDGET_SEC", 0.1)

    class SlowModule:
        @staticmethod
        def fetch_page(url, cookies=None):  # noqa: ARG004
            time.sleep(0.8)
            return "<html>late</html>", None

        @staticmethod
        def extract_ssr_data(html):  # noqa: ARG004
            raise AssertionError("超时后不得解析迟到的响应")

    adapter = douyin_mod.DouyinAdapter()
    monkeypatch.setattr(adapter, "_load_script_module", lambda: SlowModule)
    monkeypatch.setattr(adapter, "_get_douyin_cookies", lambda: {"ttwid": "x"})

    started = time.monotonic()
    info = adapter.parse("https://live.douyin.com/123456")
    elapsed = time.monotonic() - started

    assert elapsed < 0.5, f"墙钟预算未生效：耗时 {elapsed:.2f}s"
    assert info.error_code == "parse_failed"
    assert "总预算" in info.error


# ── RISK-018: V2 fresh _ParseCache reuse ─────────────────────────────────


def test_resolve_stream_v2_reuses_fresh_cache_without_force_refresh() -> None:
    from lsc.platforms.base import StreamInfo
    from lsc.platforms.models import ResolveRequest
    from lsc.platforms.resolver import resolve_stream_v2

    calls: list[str] = []

    class CountingAdapter:
        platform = "direct"

        def can_handle(self, url: str) -> bool:
            return True

        def parse(self, url: str) -> StreamInfo:
            calls.append(url)
            return StreamInfo(
                platform="direct",
                room_url=url,
                stream_url="https://cdn.example/live.flv",
                is_live=True,
            )

    adapter = CountingAdapter()
    url = "https://cache-reuse.example/live"

    first = resolve_stream_v2(ResolveRequest(url), adapters=(adapter,))
    second = resolve_stream_v2(ResolveRequest(url), adapters=(adapter,))
    assert first.ok and second.ok
    assert calls == [url], "2s 内重复 resolve 不应重复解析同一房间"

    forced = resolve_stream_v2(ResolveRequest(url, force_refresh=True), adapters=(adapter,))
    assert forced.ok
    assert calls == [url, url], "force_refresh=True 必须绕过缓存"


def test_resolve_stream_v2_cache_is_scoped_by_account() -> None:
    from lsc.platforms.base import StreamInfo
    from lsc.platforms.credentials import CredentialContext, CredentialStatus
    from lsc.platforms.models import ResolveRequest
    from lsc.platforms.resolver import resolve_stream_v2

    calls: list[str] = []

    class ScopedAdapter:
        platform = "direct"

        def can_handle(self, url: str) -> bool:
            return True

        def parse(self, url: str) -> StreamInfo:
            calls.append(url)
            return StreamInfo(
                platform="direct",
                room_url=url,
                stream_url="https://cdn.example/live.flv",
                is_live=True,
            )

    class Provider:
        def get_context(self, platform, account_ref="default", purpose="RESOLVE"):
            return CredentialContext(
                platform=platform,
                account_ref=account_ref,
                purpose=purpose,
                status=CredentialStatus.AVAILABLE,
            )

    adapter = ScopedAdapter()
    url = "https://cache-scope.example/live"
    provider = Provider()
    resolve_stream_v2(
        ResolveRequest(url, account_ref="account-a"),
        adapters=(adapter,),
        credential_provider=provider,
    )
    resolve_stream_v2(
        ResolveRequest(url, account_ref="account-b"),
        adapters=(adapter,),
        credential_provider=provider,
    )
    assert calls == [url, url], "不同账号不得共用 URL-only 缓存条目"


# ── RISK-018: structured degradation signals ─────────────────────────────


def test_twitch_persisted_query_rejection_records_parser_stale(monkeypatch) -> None:
    from lsc.platforms import diagnostics
    from lsc.platforms.base import ERROR_PARSE_FAILED
    from lsc.platforms.twitch import TwitchAdapter

    diagnostics.reset()
    monkeypatch.setattr(
        "lsc.platforms.twitch.fetch_url",
        lambda *_a, **_k: json.dumps({"errors": [{"message": "PersistedQueryNotFound"}]}),
    )
    info = TwitchAdapter().parse("https://www.twitch.tv/shroud")
    assert info.error_code == ERROR_PARSE_FAILED
    snap = diagnostics.degradation_snapshot()
    assert snap["twitch"]["parser_stale"] >= 1


def test_twitch_http_403_and_missing_schema_are_not_offline(monkeypatch) -> None:
    from lsc.platforms import diagnostics
    from lsc.platforms.base import ERROR_PARSER_STALE
    from lsc.platforms.twitch import TwitchAdapter

    diagnostics.reset()

    def forbidden(*_args, **_kwargs):
        raise HTTPError("https://gql.twitch.tv/gql", 403, "Forbidden", None, None)

    monkeypatch.setattr("lsc.platforms.twitch.fetch_url", forbidden)
    info = TwitchAdapter().parse("https://www.twitch.tv/shroud")
    assert info.error_code != "offline"
    assert diagnostics.degradation_snapshot()["twitch"]["parser_stale"] >= 1

    diagnostics.reset()
    monkeypatch.setattr(
        "lsc.platforms.twitch.fetch_url",
        lambda *_a, **_k: json.dumps({"unexpected": True}),
    )
    info = TwitchAdapter().parse("https://www.twitch.tv/shroud")
    assert info.error_code == ERROR_PARSER_STALE
    assert diagnostics.degradation_snapshot()["twitch"]["schema_changed"] >= 1


def test_kick_http_403_and_missing_schema_record_degradation(monkeypatch) -> None:
    from lsc.platforms import diagnostics
    from lsc.platforms.base import ERROR_PARSER_STALE
    from lsc.platforms.kick import KickAdapter

    diagnostics.reset()

    def forbidden(*_args, **_kwargs):
        raise HTTPError("https://kick.com/api/v2/channels/xqc", 403, "Forbidden", None, None)

    monkeypatch.setattr("lsc.platforms.kick.fetch_url", forbidden)
    info = KickAdapter().parse("https://kick.com/xqc")
    assert info.error_code != "offline"
    assert diagnostics.degradation_snapshot()["kick"]["parser_stale"] >= 1

    diagnostics.reset()
    monkeypatch.setattr(
        "lsc.platforms.kick.fetch_url",
        lambda *_a, **_k: json.dumps({"completely": "different"}),
    )
    info = KickAdapter().parse("https://kick.com/xqc")
    assert info.error_code == ERROR_PARSER_STALE
    assert diagnostics.degradation_snapshot()["kick"]["schema_changed"] >= 1


def test_douyu_room_info_403_and_missing_keys_record_degradation(monkeypatch) -> None:
    from lsc.platforms import diagnostics
    from lsc.platforms.douyu import DouyuAdapter

    adapter = DouyuAdapter()
    diagnostics.reset()

    def forbidden(*_args, **_kwargs):
        raise HTTPError("https://m.douyu.com/api/room/info", 403, "Forbidden", None, None)

    monkeypatch.setattr("lsc.platforms.douyu.fetch_url", forbidden)
    assert adapter._fetch_room_info("123", headers={}, timeout=5, proxy_url="") is None
    assert diagnostics.degradation_snapshot()["douyu"]["parser_stale"] >= 1

    diagnostics.reset()
    monkeypatch.setattr(
        "lsc.platforms.douyu.fetch_url",
        lambda *_a, **_k: json.dumps({"code": 0, "data": {}}),
    )
    assert adapter._fetch_room_info("123", headers={}, timeout=5, proxy_url="") is None
    assert diagnostics.degradation_snapshot()["douyu"]["schema_changed"] >= 1


def test_huya_missing_init_and_403_record_degradation(monkeypatch) -> None:
    from lsc.platforms import diagnostics
    from lsc.platforms.huya import HuyaAdapter

    adapter = HuyaAdapter()
    diagnostics.reset()
    monkeypatch.setattr(adapter, "_fetch_page", lambda url, **_kw: "<html><title>empty</title></html>")
    info = adapter.parse("https://www.huya.com/660000")
    assert info.error_code == "parse_failed"
    assert diagnostics.degradation_snapshot()["huya"]["schema_changed"] >= 1

    diagnostics.reset()

    def forbidden(*_args, **_kwargs):
        raise HTTPError("https://www.huya.com/660000", 403, "Forbidden", None, None)

    monkeypatch.setattr(adapter, "_fetch_page", forbidden)
    info = adapter.parse("https://www.huya.com/660000")
    assert info.error_code != "offline"
    assert diagnostics.degradation_snapshot()["huya"]["parser_stale"] >= 1


def test_douyin_missing_ssr_schema_and_http_403_record_degradation(monkeypatch) -> None:
    from lsc.platforms import diagnostics
    from lsc.platforms.base import ERROR_PARSER_STALE
    from lsc.platforms.douyin import DouyinAdapter

    class BrokenSsrModule:
        @staticmethod
        def fetch_page(url, cookies=None):  # noqa: ARG004
            return "<html>changed</html>", None

        @staticmethod
        def extract_ssr_data(html):  # noqa: ARG004
            return {}

    adapter = DouyinAdapter()
    monkeypatch.setattr(adapter, "_load_script_module", lambda: BrokenSsrModule)
    monkeypatch.setattr(adapter, "_get_douyin_cookies", lambda: {"ttwid": "x"})
    diagnostics.reset()
    info = adapter.parse("https://live.douyin.com/123456")
    assert info.error_code == ERROR_PARSER_STALE
    assert diagnostics.degradation_snapshot()["douyin"]["schema_changed"] >= 1

    class ForbiddenModule:
        @staticmethod
        def fetch_page(url, cookies=None):  # noqa: ARG004
            return None, "HTTP 403"

        @staticmethod
        def extract_ssr_data(html):  # noqa: ARG004
            raise AssertionError("should not parse")

    adapter2 = DouyinAdapter()
    monkeypatch.setattr(adapter2, "_load_script_module", lambda: ForbiddenModule)
    monkeypatch.setattr(adapter2, "_get_douyin_cookies", lambda: {"ttwid": "x"})
    diagnostics.reset()
    info2 = adapter2.parse("https://live.douyin.com/123456")
    assert info2.error_code == "parse_failed"
    assert diagnostics.degradation_snapshot()["douyin"]["parser_stale"] >= 1


# ── RISK-019: strict stream expiry whitelist + hex window ────────────────


def test_stream_expiry_hex_signatures_are_not_misclassified_as_expired() -> None:
    from lsc.platforms import stream_expiry

    now = 1_800_000_000.0
    for query in (
        "sign=65f0abcd",
        "txSecret=deadbeef",
        "token=67001234",
        "sign=65f0abcd&token=67001234&txSecret=deadbeef",
    ):
        url = f"https://cdn.example/live.flv?{query}"
        assert stream_expiry._extract_expiry(url, now=now) is None, query
        assert stream_expiry.is_stream_url_expiring(url, now=now) is False, query


def test_stream_expiry_accepts_real_txtime_and_exp_hex_within_window() -> None:
    from lsc.platforms import stream_expiry

    now = 1_800_000_000.0
    target = int(now + 30)
    for key in ("txTime", "exp", "wsTime", "ws_time", "deadline", "expires"):
        url = f"https://cdn.example/live.flv?{key}={target:x}&sign=deadbeef"
        assert stream_expiry._extract_expiry(url, now=now) == float(target), key
    assert stream_expiry.is_stream_url_expiring(
        f"https://cdn.example/live.flv?txTime={target:x}", now=now
    ) is True


def test_stream_expiry_rejects_hex_outside_plausible_live_window() -> None:
    from lsc.platforms import stream_expiry

    now = 1_800_000_000.0
    too_far = int(now + 86400 + 3600)
    too_old = int(now - 3600)
    assert stream_expiry._extract_expiry(f"https://x/live?exp={too_far:x}", now=now) is None
    assert stream_expiry._extract_expiry(f"https://x/live?exp={too_old:x}", now=now) is None
    # deadbeef -> 3735928559 (year 2088), far outside [now-300, now+86400]
    assert stream_expiry._extract_expiry("https://x/live?exp=deadbeef", now=now) is None


def test_resolver_extract_expiry_tightens_hex_but_keeps_decimal_epoch() -> None:
    from lsc.platforms.resolver import _extract_expiry

    now = 1_800_000_000.0
    assert _extract_expiry(
        "https://cdn.example/live?sign=65f0abcd&token=67001234", {}, now=now
    ) is None
    assert _extract_expiry(
        "https://cdn.example/live?txSecret=deadbeef&exp=65f0abcd", {}, now=now
    ) is None

    target = int(now + 45)
    assert _extract_expiry(
        f"https://cdn.example/live?txTime={target:x}", {}, now=now
    ) == float(target)
    assert _extract_expiry(
        f"https://cdn.example/live?exp={target:x}", {}, now=now
    ) == float(target)
    # Decimal epoch timestamps keep existing behaviour (far-future decimal allowed).
    assert _extract_expiry(
        "https://cdn.example/live?expires=4102444800", {}, now=now
    ) == 4102444800.0

    far_hex = f"{int(now + 86400 + 7200):x}"
    assert _extract_expiry(
        f"https://cdn.example/live?wsTime={far_hex}", {}, now=now
    ) is None


# ── RISK-019: Chrome v20 App-Bound Encryption status ─────────────────────


def _make_cookie_db(path: Path, rows: list[tuple[str, str, str, bytes]]) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB)"
        )
        conn.executemany(
            "INSERT INTO cookies (host_key, name, value, encrypted_value) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def test_cookie_helper_distinguishes_v20_app_bound_from_empty(tmp_path) -> None:
    from lsc.platforms import cookie_helper

    v20_blob = b"v20" + bytes(range(16, 64))
    db_path = tmp_path / "Cookies"
    _make_cookie_db(db_path, [("douyin.com", "ttwid", "", v20_blob)])

    cookies, status = cookie_helper._query_cookie_db_with_status(str(db_path), "douyin.com")
    assert cookies == {}
    assert status == cookie_helper.BROWSER_APP_BOUND_ENCRYPTED == "browser_app_bound_encrypted"

    value, reason = cookie_helper._decrypt_chrome_value_detailed(v20_blob)
    assert value == ""
    assert reason == "browser_app_bound_encrypted"
    # Backward-compatible helper still returns empty string.
    assert cookie_helper._decrypt_chrome_value(v20_blob) == ""

    empty_db = tmp_path / "EmptyCookies"
    _make_cookie_db(empty_db, [])
    assert cookie_helper._query_cookie_db_with_status(str(empty_db), "douyin.com") == (
        {},
        cookie_helper.BROWSER_COOKIE_STATUS_NOT_FOUND,
    )


def test_cookie_status_surfaces_app_bound_encryption_reason(tmp_path, monkeypatch) -> None:
    from lsc.platforms import cookie_helper

    db_path = tmp_path / "Cookies"
    _make_cookie_db(db_path, [("douyin.com", "ttwid", "", b"v20" + b"\x01" * 32)])

    def _expand(path: str) -> str:
        if path.startswith("~"):
            return str(tmp_path / path[2:].lstrip("/\\").replace("/", os.sep))
        return path

    monkeypatch.setattr(cookie_helper.os.path, "expanduser", _expand)
    monkeypatch.delenv("LSC_DOUYIN_COOKIES", raising=False)
    monkeypatch.setattr(cookie_helper, "_chrome_cookie_db_paths", lambda: [str(db_path)])
    monkeypatch.setattr(cookie_helper, "_edge_cookie_db_paths", lambda: [])

    status = cookie_helper.get_douyin_cookie_status()
    assert status["configured"] is False
    assert status["status"] == "browser_app_bound_encrypted"
    assert status["browser_cookie_status"] == "browser_app_bound_encrypted"
    assert status["reason"] == "browser_app_bound_encrypted"
    hint = str(status["hint"])
    assert "v20" in hint or "App-Bound" in hint


# ── RISK-019: unified Cookie header policy ───────────────────────────────


def test_headers_to_ffmpeg_input_args_cookie_policy_by_auth_mode() -> None:
    from lsc.platforms.base import headers_to_ffmpeg_input_args

    headers = {"Referer": "https://live.bilibili.com/", "Cookie": "SESSDATA=abc"}

    cookie_args = headers_to_ffmpeg_input_args(headers, platform="bilibili")
    cookie_blob = cookie_args[cookie_args.index("-headers") + 1]
    assert "Cookie: SESSDATA=abc" in cookie_blob

    for platform in ("huya", "douyu", "twitch", "kick"):
        args = headers_to_ffmpeg_input_args(headers, platform=platform)
        blob = args[args.index("-headers") + 1]
        assert "cookie" not in blob.lower(), platform

    explicit_keep = headers_to_ffmpeg_input_args(headers, auth_mode="cookie")
    assert "Cookie: SESSDATA=abc" in explicit_keep[explicit_keep.index("-headers") + 1]
    explicit_drop = headers_to_ffmpeg_input_args(headers, auth_mode="signed")
    assert "cookie" not in explicit_drop[explicit_drop.index("-headers") + 1].lower()

    # Empty Cookie omitted cleanly.
    empty = headers_to_ffmpeg_input_args(
        {"Referer": "https://live.bilibili.com/", "Cookie": "   "},
        platform="bilibili",
    )
    assert "cookie" not in empty[empty.index("-headers") + 1].lower()


def test_candidate_headers_follow_platform_auth_mode() -> None:
    from lsc.platforms.resolver import _candidate_from_url

    bili = _candidate_from_url(
        platform="bilibili",
        quality="origin",
        url="https://cdn.example/live.flv",
        headers={"Referer": "https://live.bilibili.com/", "Cookie": "SESSDATA=abc"},
        priority=0,
        raw={},
    )
    assert bili is not None
    assert bili.request_headers.get("Cookie") == "SESSDATA=abc"

    huya = _candidate_from_url(
        platform="huya",
        quality="origin",
        url="https://cdn.example/live.flv",
        headers={"Referer": "https://www.huya.com/", "Cookie": "udb_uid=1"},
        priority=0,
        raw={},
    )
    assert huya is not None
    assert "Cookie" not in huya.request_headers


def test_resolver_credential_merge_does_not_reinject_stripped_cookie() -> None:
    from lsc.platforms.base import StreamInfo
    from lsc.platforms.credentials import CredentialContext, CredentialStatus
    from lsc.platforms.models import ResolveRequest
    from lsc.platforms.resolver import resolve_stream_v2

    class Adapter:
        platform = "douyin"

        def can_handle(self, url: str) -> bool:
            return True

        def parse(self, url: str) -> StreamInfo:
            return StreamInfo(
                platform="douyin",
                room_url=url,
                stream_url="https://cdn.example/live.flv",
                headers={"Referer": "https://live.douyin.com/"},
                is_live=True,
            )

    class Provider:
        def get_context(self, platform, account_ref="default", purpose="RESOLVE"):
            return CredentialContext(
                platform=platform,
                account_ref=account_ref,
                purpose=purpose,
                status=CredentialStatus.AVAILABLE,
                headers={"Cookie": "ttwid=x"},
            )

    result = resolve_stream_v2(
        ResolveRequest("https://live.douyin.com/123456"),
        adapters=(Adapter(),),
        credential_provider=Provider(),
    )
    assert result.ok
    assert "Cookie" not in result.candidates[0].request_headers


# ── RISK-012: model whitelist & packaging pins ───────────────────────────


def test_powershell_scripts_keep_utf8_bom_and_pin_tool_versions() -> None:
    prep_path = ROOT / "lsc-electron" / "scripts" / "prep-bundle.ps1"
    msix_path = ROOT / "lsc-electron" / "scripts" / "build-msix.ps1"
    for path in (prep_path, msix_path):
        assert path.read_bytes().startswith(b"\xef\xbb\xbf"), f"{path.name} 缺少 UTF-8 BOM"

    prep = prep_path.read_text(encoding="utf-8-sig")
    assert "releases/latest" not in prep
    assert "$DefaultUvVersion" in prep and "0.12.0" in prep
    assert "$DefaultFfmpegReleaseTag" in prep
    assert "$DefaultUvSha256" in prep
    assert "$DefaultFfmpegSha256" in prep
    assert "LSC_UV_VERSION" in prep and "LSC_FFMPEG_RELEASE_TAG" in prep
    assert "--reinstall-package onnxruntime-directml" in prep
    assert "DmlExecutionProvider" in prep
    assert "onnxruntime; sys_platform != 'win32'" in prep

    msix = msix_path.read_text(encoding="utf-8-sig")
    assert "LongPathsEnabled" in msix
    assert "lsc/analyzer/models" in msix
    assert "20MB" in msix
    # Store policy 10.2.5 needles must remain present.
    for needle in ("install-runtime-dependencies.ps1", "dependency_manager.py", '"uv"'):
        assert needle in msix

    iss = (ROOT / "lsc-electron" / "build" / "installer.iss").read_text(encoding="utf-8-sig")
    assert "LongPathsEnabled" in iss
    assert "PrivilegesRequired=lowest" in iss
    assert "powershell" not in iss.lower()


def test_requirements_platform_split_and_numpy_pin() -> None:
    req_ai = (ROOT / "requirements-ai.txt").read_text(encoding="utf-8")
    assert "onnxruntime-directml>=1.18,<2; sys_platform == 'win32'" in req_ai
    assert "onnxruntime>=1.18,<2; sys_platform != 'win32'" in req_ai
    active_lines = [line.split("#", 1)[0].strip() for line in req_ai.splitlines()]
    onnx_lines = [line for line in active_lines if line.startswith("onnxruntime")]
    assert onnx_lines and all("sys_platform" in line for line in onnx_lines), onnx_lines

    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "numpy>=1.26,<2.3" in req
