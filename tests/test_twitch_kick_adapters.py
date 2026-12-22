"""Offline tests for the Twitch and Kick platform adapters."""
from __future__ import annotations

import json

from lsc.platforms.base import ERROR_OFFLINE, ERROR_PARSE_FAILED
from lsc.platforms.kick import KickAdapter
from lsc.platforms.registry import detect_platform
from lsc.platforms.twitch import TwitchAdapter, _parse_master_playlist

_TOKEN_OK = json.dumps(
    {
        "data": {
            "streamPlaybackAccessToken": {
                "value": '{"chansub":{"restricted_bitrates":[]}}',
                "signature": "sig-abc",
            }
        }
    }
)

_MASTER_PLAYLIST = """#EXTM3U
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="chunked",NAME="1080p60 (source)"
#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=1920x1080,FRAME-RATE=60.000,VIDEO="chunked",STABLE-VARIANT-ID="chunked"
https://cdn.example/chunked/index-dvr.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="720p60",NAME="720p60"
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1280x720,FRAME-RATE=60.000,VIDEO="720p60",STABLE-VARIANT-ID="720p60"
https://cdn.example/720p60/index-dvr.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="480p30",NAME="480p30"
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=852x480,FRAME-RATE=30.000,VIDEO="480p30",STABLE-VARIANT-ID="480p30"
https://cdn.example/480p30/index-dvr.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="audio_only",NAME="audio_only"
#EXT-X-STREAM-INF:BANDWIDTH=160000,VIDEO="audio_only",STABLE-VARIANT-ID="audio_only"
https://cdn.example/audio_only/index-dvr.m3u8
"""


def test_twitch_url_recognition_and_routing():
    adapter = TwitchAdapter()
    assert adapter.can_handle("https://www.twitch.tv/shroud")
    assert adapter.can_handle("https://twitch.tv/shroud/")
    assert adapter.can_handle("https://m.twitch.tv/shroud")
    assert adapter.can_handle("https://go.twitch.tv/shroud")
    assert adapter.can_handle("https://player.twitch.tv/?channel=shroud&parent=localhost")
    assert not adapter.can_handle("https://www.twitch.tv/directory")
    assert not adapter.can_handle("https://www.twitch.tv/videos/123456")
    assert not adapter.can_handle("https://www.twitch.tv/search?term=foo")
    assert not adapter.can_handle("https://example.com/shroud")
    assert detect_platform("https://www.twitch.tv/shroud") == "twitch"
    assert detect_platform("https://player.twitch.tv/?channel=shroud") == "twitch"


def test_kick_url_recognition_and_routing():
    adapter = KickAdapter()
    assert adapter.can_handle("https://kick.com/xqc")
    assert adapter.can_handle("https://www.kick.com/xqc/")
    assert not adapter.can_handle("https://kick.com/categories")
    assert not adapter.can_handle("https://kick.com/xqc/videos")
    assert not adapter.can_handle("https://example.com/xqc")
    assert detect_platform("https://kick.com/xqc") == "kick"


def test_twitch_live_parses_token_and_usher_playlist(monkeypatch):
    calls: list[dict[str, object]] = []

    def fake_fetch(url, **kwargs):
        calls.append({"url": url, **kwargs})
        if url == "https://gql.twitch.tv/gql":
            return _TOKEN_OK
        return _MASTER_PLAYLIST

    monkeypatch.setattr("lsc.platforms.twitch.fetch_url", fake_fetch)
    info = TwitchAdapter().parse("https://www.twitch.tv/Shroud")

    assert info.is_live is True
    assert info.streamer == "shroud"
    assert info.stream_url == "https://cdn.example/chunked/index-dvr.m3u8"
    assert info.selected_quality == "origin"
    assert info.quality_urls["origin"] == "https://cdn.example/chunked/index-dvr.m3u8"
    assert info.quality_urls["hd"] == "https://cdn.example/720p60/index-dvr.m3u8"
    assert info.quality_urls["sd"] == "https://cdn.example/480p30/index-dvr.m3u8"
    assert info.quality_urls["ld"] == "https://cdn.example/audio_only/index-dvr.m3u8"
    assert info.quality_urls["720p60"] == "https://cdn.example/720p60/index-dvr.m3u8"
    assert info.headers["Referer"] == "https://player.twitch.tv/"

    gql_call = calls[0]
    assert gql_call["method"] == "POST"
    payload = json.loads(bytes(gql_call["data"]).decode("utf-8"))
    assert payload["operationName"] == "PlaybackAccessToken"
    assert payload["variables"]["login"] == "shroud"
    assert payload["extensions"]["persistedQuery"]["version"] == 1
    assert calls[1]["url"].startswith(
        "https://usher.ttvnw.net/api/v2/channel/hls/shroud.m3u8?"
    )
    assert "sig=sig-abc" in str(calls[1]["url"])
    assert "token=" in str(calls[1]["url"])


def test_twitch_player_url_uses_channel_query(monkeypatch):
    def fake_fetch(url, **_kwargs):
        if url == "https://gql.twitch.tv/gql":
            return _TOKEN_OK
        return _MASTER_PLAYLIST

    monkeypatch.setattr("lsc.platforms.twitch.fetch_url", fake_fetch)
    info = TwitchAdapter().parse("https://player.twitch.tv/?channel=shroud")
    assert info.is_live is True
    assert "/hls/shroud.m3u8" in info.stream_url or info.streamer == "shroud"


def test_twitch_offline_when_token_missing(monkeypatch):
    monkeypatch.setattr(
        "lsc.platforms.twitch.fetch_url",
        lambda *_a, **_k: json.dumps({"data": {"streamPlaybackAccessToken": None}}),
    )
    info = TwitchAdapter().parse("https://www.twitch.tv/offline_channel")
    assert info.is_live is False
    assert info.error_code == ERROR_OFFLINE


def test_twitch_gql_error_reports_parse_failure(monkeypatch):
    monkeypatch.setattr(
        "lsc.platforms.twitch.fetch_url",
        lambda *_a, **_k: json.dumps(
            {"errors": [{"message": "PersistedQueryNotFound"}]}
        ),
    )
    info = TwitchAdapter().parse("https://www.twitch.tv/shroud")
    assert info.is_live is False
    assert info.error_code == ERROR_PARSE_FAILED
    assert "PersistedQueryNotFound" in info.error


def test_twitch_gql_transport_error_reports_parse_failure(monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("network down")

    monkeypatch.setattr("lsc.platforms.twitch.fetch_url", boom)
    info = TwitchAdapter().parse("https://www.twitch.tv/shroud")
    assert info.error_code == ERROR_PARSE_FAILED


def test_twitch_master_playlist_without_extm3u_is_offline(monkeypatch):
    def fake_fetch(url, **_kwargs):
        if url == "https://gql.twitch.tv/gql":
            return _TOKEN_OK
        return "Sorry, this channel is offline."

    monkeypatch.setattr("lsc.platforms.twitch.fetch_url", fake_fetch)
    info = TwitchAdapter().parse("https://www.twitch.tv/shroud")
    assert info.error_code == ERROR_OFFLINE


def test_parse_master_playlist_handles_relative_variant_urls():
    playlist = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080,'
        'VIDEO="chunked",STABLE-VARIANT-ID="chunked"\n'
        "chunked/index-dvr.m3u8\n"
    )
    quality_urls, origin_url = _parse_master_playlist(
        playlist, "https://video-weaver.example/hls/shroud.m3u8?token=abc"
    )
    assert origin_url == "https://video-weaver.example/hls/chunked/index-dvr.m3u8"
    assert quality_urls["origin"] == origin_url


def test_kick_live_channel_returns_playback_url(monkeypatch):
    payload = {
        "slug": "xqc",
        "playback_url": "https://stream.kick.example/master.m3u8?token=abc",
        "livestream": {"is_live": True, "session_title": "Just Chatting"},
    }
    monkeypatch.setattr(
        "lsc.platforms.kick.fetch_url",
        lambda *_a, **_k: json.dumps(payload),
    )
    info = KickAdapter().parse("https://kick.com/xqc")
    assert info.is_live is True
    assert info.stream_url == "https://stream.kick.example/master.m3u8?token=abc"
    assert info.title == "Just Chatting"
    assert info.streamer == "xqc"
    assert info.selected_quality == "origin"


def test_kick_offline_and_missing_stream_report_offline(monkeypatch):
    monkeypatch.setattr(
        "lsc.platforms.kick.fetch_url",
        lambda *_a, **_k: json.dumps({"slug": "xqc", "livestream": None}),
    )
    info = KickAdapter().parse("https://kick.com/xqc")
    assert info.is_live is False
    assert info.error_code == ERROR_OFFLINE

    monkeypatch.setattr(
        "lsc.platforms.kick.fetch_url",
        lambda *_a, **_k: json.dumps({"slug": "xqc", "livestream": {"is_live": True}}),
    )
    info = KickAdapter().parse("https://kick.com/xqc")
    assert info.error_code == ERROR_OFFLINE


def test_kick_invalid_json_reports_parse_failure(monkeypatch):
    monkeypatch.setattr(
        "lsc.platforms.kick.fetch_url",
        lambda *_a, **_k: "not-json",
    )
    info = KickAdapter().parse("https://kick.com/xqc")
    assert info.is_live is False
    assert info.error_code == ERROR_PARSE_FAILED
