from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import pytest

from lsc.config import ExportProfile, load_config
from lsc.core.services.ingest_registry import PreviewStreamRegistry, SharedIngestRegistry
from lsc.core.services.shared_ingest import (
    PreviewSubscriber,
    SharedIngestStartResult,
    SharedPreviewHandle,
    SharedRoomIngest,
)
from lsc.recorder.manifest import ManifestStore

TS_PACKET_SIZE = 188


class _PartialWriter:
    def __init__(self, max_write: int | None = None):
        self.max_write = max_write
        self.data = bytearray()
        self.closed = False

    def write(self, data) -> int:
        if self.closed:
            raise ValueError("closed")
        raw = bytes(data)
        count = len(raw) if self.max_write is None else min(len(raw), self.max_write)
        self.data.extend(raw[:count])
        return count

    def flush(self) -> None:
        if self.closed:
            raise ValueError("closed")

    def close(self) -> None:
        self.closed = True


class _ChunkReader:
    def __init__(self, chunks: list[bytes] | None = None):
        self.chunks = list(chunks or [])
        self.closed = False

    def read(self, _size: int = -1) -> bytes:
        if self.closed or not self.chunks:
            return b""
        return self.chunks.pop(0)

    def readline(self) -> bytes:
        return self.read()

    def close(self) -> None:
        self.closed = True


class _FakeProcess:
    def __init__(
        self,
        returncode: int | None = None,
        pid: int = 4242,
        stdout_chunks: list[bytes] | None = None,
        max_write: int | None = None,
    ):
        self.pid = pid
        self.returncode = returncode
        self.stdin = _PartialWriter(max_write=max_write)
        self.stdout = _ChunkReader(stdout_chunks)
        self.stderr = _ChunkReader()
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


class _ProcessFactory:
    def __init__(self, url: str, recording_path: str = "out.mp4"):
        self.url = url
        self.recording_path = recording_path
        self.upstream = _FakeProcess(pid=1001)
        self.recording = _FakeProcess(pid=1002)
        self.preview = _FakeProcess(pid=1003)
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]):
        self.commands.append(list(command))
        if self.url in command:
            return self.upstream
        if self.recording_path in command:
            return self.recording
        return self.preview


def _box(name: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + name + payload


def _sample_fmp4() -> bytes:
    return (
        _box(b"ftyp", b"a" * 8)
        + _box(b"moov", b"b" * 8)
        + _box(b"moof", b"c" * 8)
        + _box(b"mdat", b"d" * 8)
    )


def _wait_until(predicate, timeout_sec: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _start_recording_writer(ingest: SharedRoomIngest, recording) -> None:
    ingest._recording_generation = getattr(ingest, "_recording_generation", 0) + 1
    generation = ingest._recording_generation
    ingest._recording_input_thread = ingest._start_thread(
        ingest._write_recording_input_loop,
        (recording, generation),
        f"test-recording-input-{ingest.room_id}",
    )


def _disable_preview_start(ingest: SharedRoomIngest, monkeypatch) -> None:
    monkeypatch.setattr(
        ingest,
        "start_preview",
        lambda **_kwargs: SharedIngestStartResult(ok=True),
    )


def _configure_lifecycle(ingest: SharedRoomIngest, factory: _ProcessFactory, monkeypatch) -> None:
    monkeypatch.setattr(ingest, "_launch_process", factory)
    monkeypatch.setattr(ingest, "_wait_for_startup_data", lambda _path: True)


def test_registry_returns_same_ingest_and_updates_only_when_idle():
    registry = SharedIngestRegistry()
    first = registry.get_or_create("room-a", url="http://example/old.flv", headers={})
    second = registry.get_or_create(
        "room-a",
        url="http://example/new.flv",
        headers={"Referer": "https://example"},
    )

    assert second is first
    assert second.url == "http://example/new.flv"

    first.recording_active = True
    registry.get_or_create("room-a", url="http://example/ignored.flv", headers={})
    assert first.url == "http://example/new.flv"


def test_registry_does_not_mutate_url_while_preview_is_attached():
    registry = SharedIngestRegistry()
    ingest = registry.get_or_create("room-preview", url="http://example/old.flv")
    ingest._preview_subscribers.append(PreviewSubscriber(1024))

    same = registry.get_or_create("room-preview", url="http://example/new.flv")

    assert same is ingest
    assert same.url == "http://example/old.flv"


def test_registry_stop_room_removes_and_stops_ingest():
    registry = SharedIngestRegistry()
    ingest = registry.get_or_create("room-a", url="http://example/live.flv", headers={})

    registry.stop_room("room-a", reason="test")

    assert registry.get("room-a") is None
    assert ingest.is_stopped is True


def test_three_commands_keep_network_input_only_in_upstream(tmp_path):
    url = "http://example/live.flv"
    output = tmp_path / "recording.mp4"
    ingest = SharedRoomIngest("room-a", url, headers={"Referer": "https://example"})

    upstream = ingest.build_upstream_command()
    recording = ingest.build_recording_command(str(output), ExportProfile(codec="copy"))
    preview = ingest.build_preview_command()

    assert upstream.count("-i") == 1
    assert upstream[upstream.index("-i") + 1] == url
    assert "-reconnect" in upstream
    assert "-headers" in upstream
    assert upstream[upstream.index("-protocol_whitelist") + 1] == (
        "file,http,https,tcp,tls,crypto"
    )
    assert "-f" in upstream and "mpegts" in upstream
    assert "-mpegts_flags" in upstream and "+resend_headers" in upstream
    assert upstream[-1] == "pipe:1"

    for child in (recording, preview):
        assert child[child.index("-i") + 1] == "pipe:0"
        assert "mpegts" in child
        assert url not in child
        assert "-reconnect" not in child
        assert "-headers" not in child

    assert str(output) in recording
    assert preview[-1] == "pipe:1"


def test_upstream_omits_http_reconnect_for_signed_huya_url():
    url = "https://al.flv.huya.com/src/live.flv?wsSecret=abc&wsTime=6a75d2c7"
    command = SharedRoomIngest("room-a", url).build_upstream_command()
    assert "-reconnect" not in command
    assert "-reconnect_streamed" not in command
    assert url not in command
    assert "wsSecret" not in " ".join(command)
    input_index = command.index("-i")
    assert command[input_index - 2:input_index] == ["-f", "flv"]
    assert command[input_index + 1] == "pipe:0"


def test_upstream_omits_network_options_for_file_input(tmp_path):
    source = tmp_path / "source.ts"
    command = SharedRoomIngest("room-a", str(source)).build_upstream_command()

    for option in (
        "-timeout",
        "-rw_timeout",
        "-reconnect",
        "-reconnect_streamed",
        "-reconnect_delay_max",
    ):
        assert option not in command


def test_upstream_reuses_probe_proxy_context():
    command = SharedRoomIngest(
        "room-a",
        "https://example/live.flv",
        network_context={"proxy_url": "http://proxy.example:8080"},
    ).build_upstream_command()
    assert "-http_proxy" in command
    assert command[command.index("-http_proxy") + 1] == "http://proxy.example:8080"


def test_upstream_reuses_probe_timeout_context():
    command = SharedRoomIngest(
        "room-a",
        "https://example/live.flv",
        network_context={
            "connect_timeout_sec": 2.5,
            "read_timeout_sec": 4.0,
        },
    ).build_upstream_command()
    assert command[command.index("-timeout") + 1] == "2500000"
    assert command[command.index("-rw_timeout") + 1] == "4000000"


def test_shared_ingest_segmented_sink_writes_manifest(tmp_path, monkeypatch):
    ingest = SharedRoomIngest("room-segmented", "https://example/live.flv")
    process = _FakeProcess(pid=2001)
    monkeypatch.setattr(ingest, "_launch_process", lambda _command: process)
    monkeypatch.setattr(ingest, "_wait_for_startup_data", lambda _path: True)
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")

    result = ingest.start_recording(
        str(tmp_path / "recording.mp4"),
        segmented=True,
        platform_id="direct",
        segment_seconds=30,
    )
    assert result.ok
    assert ingest.recording_manifest_path
    segment = Path(ingest._recording_segments_dir) / "000001.partial.mkv"
    segment.write_bytes(b"media")
    ingest.stop_recording_sink(reason="test")

    manifest = ManifestStore(ingest.recording_manifest_path).load()
    assert manifest.recording_state == "COMPLETE"
    assert [item.state for item in manifest.segments] == ["COMPLETE"]


@pytest.mark.parametrize(
    ("codec", "quality_option"),
    [
        ("libx264", "-crf"),
        ("libx265", "-crf"),
        ("h264_nvenc", "-cq"),
        ("hevc_nvenc", "-cq"),
    ],
)
def test_recording_command_reuses_export_profile(codec, quality_option):
    profile = ExportProfile(
        codec=codec,
        crf=21,
        preset="fast",
        audio_bitrate="192k",
        resolution="1280x720",
        fps=30,
    )

    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4",
        profile,
    )

    assert codec in command
    assert quality_option in command
    assert "192k" in command
    assert "scale=1280:720,fps=30" in command
    assert profile._hardware_preset() in command if profile.is_hardware else "fast" in command


def test_recording_copy_profile_keeps_copy_without_filters():
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4",
        ExportProfile(codec="copy"),
    )

    assert command.count("copy") == 2
    assert "-vf" not in command


def test_recording_copy_profile_with_filter_explicitly_reencodes(monkeypatch):
    monkeypatch.setattr(
        "lsc.core.services.shared_ingest.preferred_hw_video_codec",
        lambda: "h264_nvenc",
    )
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4",
        ExportProfile(codec="copy", resolution="1280x720", fps=25, audio_bitrate="160k"),
    )

    assert command[command.index("-c:v") + 1] == "h264_nvenc"
    assert command[command.index("-c:a") + 1] == "aac"
    assert "scale=1280:720,fps=25" in command
    assert "160k" in command


def test_recording_copy_profile_with_filter_falls_back_to_libx264_without_nvenc(monkeypatch):
    monkeypatch.setattr(
        "lsc.core.services.shared_ingest.preferred_hw_video_codec",
        lambda: "libx264",
    )
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4",
        ExportProfile(codec="copy", resolution="1280x720", fps=25, audio_bitrate="160k"),
    )
    assert command[command.index("-c:v") + 1] == "libx264"


def test_preview_command_discards_corrupt_mpegts_packets():
    """虎牙等 TS 流 Packet corrupt 时预览 sink 必须丢弃坏包，否则解码卡住 stdout stall。"""
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        use_nvenc=False,
    )
    flags = command[command.index("-fflags") + 1]
    assert "genpts" in flags
    assert "discardcorrupt" in flags


def test_preview_command_matches_mse_streamer_software_parameters():
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        width=960,
        height=540,
        use_nvenc=False,
        video_bitrate="1800k",
        crf_value=26,
    )

    assert any("scale=960:540:force_original_aspect_ratio=decrease" in arg for arg in command)
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-crf") + 1] == "26"
    assert command[command.index("-b:v") + 1] == "1800k"
    assert command[command.index("-maxrate") + 1] == "2400k"
    assert command[command.index("-bufsize") + 1] == "3600k"
    assert "frag_keyframe+empty_moov+default_base_moof" in command
    assert command[-1] == "pipe:1"


def test_preview_command_matches_mse_streamer_nvenc_parameters():
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        use_nvenc=True,
        video_bitrate="2500k",
    )

    assert command[command.index("-c:v") + 1] == "h264_nvenc"
    assert command[command.index("-preset") + 1] == "p4"
    assert command[command.index("-rc") + 1] == "cbr"
    assert command[command.index("-maxrate") + 1] == "3000k"
    assert command[command.index("-bufsize") + 1] == "5000k"


def test_upstream_reader_dispatches_only_complete_ts_packets_and_keeps_order():
    first = b"a" * 100
    second = b"b" * 100
    process = _FakeProcess(stdout_chunks=[first, second])
    recording = _FakeProcess(max_write=17)
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest._process = process
    ingest._recording_process = recording
    ingest.recording_active = True
    _start_recording_writer(ingest, recording)

    ingest._read_upstream_stdout_loop(process)
    expected = (first + second)[:TS_PACKET_SIZE]
    assert _wait_until(lambda: bytes(recording.stdin.data) == expected)

    assert bytes(recording.stdin.data) == expected
    assert len(recording.stdin.data) % TS_PACKET_SIZE == 0
    ingest._stop_recording_process()


@pytest.mark.parametrize(
    ("policy", "expected_preview"),
    [
        ("drop_oldest", b"b" * TS_PACKET_SIZE + b"c" * TS_PACKET_SIZE),
        ("drop_newest", b"a" * TS_PACKET_SIZE + b"b" * TS_PACKET_SIZE),
    ],
)
def test_preview_overflow_drops_whole_batches_while_recording_receives_all(
    policy,
    expected_preview,
):
    batches = [bytes([value]) * TS_PACKET_SIZE for value in (97, 98, 99)]
    upstream = _FakeProcess(stdout_chunks=batches)
    recording = _FakeProcess(max_write=19)
    preview = _FakeProcess()
    ingest = SharedRoomIngest(
        "room-a",
        "http://example/live.flv",
        preview_queue_bytes=TS_PACKET_SIZE * 2,
        preview_drop_policy=policy,
    )
    ingest._process = upstream
    ingest._recording_process = recording
    ingest._preview_process = preview
    ingest.recording_active = True
    ingest._preview_subscribers.append(PreviewSubscriber(1024))
    _start_recording_writer(ingest, recording)

    ingest._read_upstream_stdout_loop(upstream)
    expected_recording = b"".join(batches)
    assert _wait_until(lambda: bytes(recording.stdin.data) == expected_recording)

    assert bytes(recording.stdin.data) == expected_recording
    assert b"".join(ingest._preview_ts_queue) == expected_preview
    assert all(len(batch) % TS_PACKET_SIZE == 0 for batch in ingest._preview_ts_queue)
    assert ingest.preview_dropped_bytes == TS_PACKET_SIZE
    assert ingest.preview_dropped_batches == 1
    ingest._stop_recording_process()


def test_preview_then_recording_reuses_same_upstream(monkeypatch):
    url = "http://example/live.flv"
    ingest = SharedRoomIngest("room-a", url)
    factory = _ProcessFactory(url)
    _configure_lifecycle(ingest, factory, monkeypatch)

    preview = ingest.start_preview_only()
    assert preview.accepted is True
    assert preview.ok is False
    subscriber = ingest.attach_preview_subscriber()
    upstream = ingest._process
    result = ingest.start_recording("out.mp4")

    assert result.ok is True
    assert ingest._process is upstream
    assert ingest.process_id == 1001
    assert ingest.preview_process_id == 1003
    assert ingest.recording_process_id == 1002
    assert sum(url in command for command in factory.commands) == 1

    ingest.detach_preview_subscriber(subscriber)
    ingest.stop_recording_sink()


def test_attach_to_logical_recording_without_process_does_not_launch_ffmpeg(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest.recording_active = True
    launched: list[list[str]] = []
    monkeypatch.setattr(ingest, "_launch_process", lambda command: launched.append(command))

    subscriber = ingest.attach_preview_subscriber()

    assert launched == []
    assert ingest.preview_subscribers == 1
    ingest.detach_preview_subscriber(subscriber)


def test_recording_then_preview_reuses_same_upstream(monkeypatch):
    url = "http://example/live.flv"
    ingest = SharedRoomIngest("room-a", url)
    factory = _ProcessFactory(url)
    _configure_lifecycle(ingest, factory, monkeypatch)

    assert ingest.start_recording("out.mp4").ok is True
    upstream = ingest._process
    subscriber = ingest.attach_preview_subscriber()

    assert ingest._process is upstream
    assert sum(url in command for command in factory.commands) == 1
    assert ingest.last_command == ingest.build_upstream_command()
    assert "out.mp4" in ingest.last_recording_command
    assert ingest.last_preview_command[-1] == "pipe:1"

    ingest.detach_preview_subscriber(subscriber)
    ingest.stop_recording_sink()


def test_stopping_one_sink_keeps_other_and_last_sink_stops_upstream(monkeypatch):
    url = "http://example/live.flv"
    ingest = SharedRoomIngest("room-a", url)
    factory = _ProcessFactory(url)
    _configure_lifecycle(ingest, factory, monkeypatch)

    assert ingest.start_recording("out.mp4").ok is True
    subscriber = ingest.attach_preview_subscriber()
    upstream = ingest._process

    ingest.stop_recording_sink(reason="recording stopped")

    assert factory.recording.terminated is True
    assert ingest.recording_active is False
    assert ingest._process is upstream
    assert ingest.preview_process_id == factory.preview.pid
    assert ingest.is_stopped is False

    ingest.detach_preview_subscriber(subscriber)

    assert factory.preview.terminated is True
    assert factory.upstream.terminated is True
    assert ingest.process_id is None
    assert ingest.is_stopped is True


def test_stopping_preview_keeps_recording_and_then_stops_upstream(monkeypatch):
    url = "http://example/live.flv"
    ingest = SharedRoomIngest("room-a", url)
    factory = _ProcessFactory(url)
    _configure_lifecycle(ingest, factory, monkeypatch)

    assert ingest.start_recording("out.mp4").ok is True
    subscriber = ingest.attach_preview_subscriber()

    ingest.detach_preview_subscriber(subscriber)

    assert factory.preview.terminated is True
    assert factory.upstream.terminated is False
    assert ingest.recording_process_id == factory.recording.pid

    ingest.stop_recording_sink()

    assert factory.upstream.terminated is True
    assert ingest.process_id is None


def test_preview_only_wrapper_does_not_create_child_without_subscriber(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    launched: list[list[str]] = []
    monkeypatch.setattr(ingest, "_launch_process", lambda command: launched.append(command))

    result = ingest.start_preview_only()

    assert result.accepted is True
    assert result.ok is False
    assert result.media_ready is False
    assert result.use_legacy_fallback is False
    assert launched == []
    assert ingest.process_id is None
    assert ingest.preview_process_id is None


def test_recording_and_preview_wrapper_only_delegates_recording(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    calls: list[tuple[str, ExportProfile | None]] = []

    def start_recording(path: str, profile: ExportProfile | None = None):
        calls.append((path, profile))
        return SharedIngestStartResult(ok=True)

    monkeypatch.setattr(ingest, "start_recording", start_recording)

    result = ingest.start_recording_and_preview("out.mp4")

    assert result.ok is True
    assert calls == [("out.mp4", None)]
    assert ingest.preview_process_id is None


def test_upstream_failure_keeps_sinks_for_supervised_recovery():
    upstream = _FakeProcess(returncode=7, pid=1001)
    recording = _FakeProcess(pid=1002)
    preview = _FakeProcess(pid=1003)
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest._process = upstream
    ingest._recording_process = recording
    ingest._preview_process = preview
    ingest.recording_active = True
    ingest._preview_subscribers.append(PreviewSubscriber(1024))
    ingest._upstream_generation = 1

    ingest._read_upstream_stdout_loop(upstream, 1)

    assert ingest.is_stopped is False
    assert "code=7" in ingest.upstream_error
    assert ingest.recording_active is True
    assert ingest.preview_subscribers == 1
    assert recording.terminated is False
    assert preview.terminated is False
    assert ingest.process_id is None
    assert ingest.upstream_is_live() is False
    assert ingest.recording_sink_is_live() is True


def test_signed_http_empty_read_after_media_reports_remote_eof(monkeypatch):
    ingest = SharedRoomIngest("room-a", "https://hs.flv.huya.com/src/live.flv?wsSecret=abc")
    proc = _FakeProcess(pid=1001)
    ingest._process = proc
    ingest._upstream_generation = 3

    class _Response:
        status = 200
        headers = {"Content-Length": None}

        def __init__(self):
            self.reads = 0

        def read(self, _size: int = -1) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return b"flv-payload"
            return b""

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "lsc.core.services.shared_ingest.open_http_stream",
        lambda *_args, **_kwargs: _Response(),
    )
    ingest._feed_signed_http_loop(proc, 3, url=ingest.url, headers={}, network_context={})
    assert "remote EOF after media" in ingest.upstream_error
    assert ingest._upstream_has_produced_data is True


def test_preview_handle_keeps_sink_during_lease_rotation():
    ingest = SharedRoomIngest("room-a", "https://hs.flv.huya.com/src/live.flv?wsSecret=abc")
    ingest.upstream_error = "signed http remote EOF after media"
    ingest._upstream_has_produced_data = True
    handle = SharedPreviewHandle(
        ingest,
        on_init_segment=lambda _data: None,
        on_media_segment=lambda _data: None,
        auto_start=False,
    )
    assert ingest.is_lease_rotating() is True
    assert handle._should_stop_for_upstream_error() is False
    handle.stop()


def test_stash_pending_lease_skips_refresh_on_rotate():
    ingest = SharedRoomIngest("room-a", "https://old.example/live.flv?wsSecret=old")
    ingest.stash_pending_lease(
        url="https://new.example/live.flv?wsSecret=new",
        headers={"Referer": "https://www.huya.com/"},
        network_context={"http_session_ttl_sec": 0.2},
        lease_id="lease-new",
        generation=4,
    )
    pending = ingest.take_pending_lease()
    assert pending is not None
    assert pending["url"].endswith("wsSecret=new")
    assert ingest.take_pending_lease() is None


def test_replace_upstream_invalidates_old_generation_without_detaching_sinks(monkeypatch):
    old_upstream = _FakeProcess(pid=1001)
    new_upstream = _FakeProcess(pid=2001)
    recording = _FakeProcess(pid=1002)
    preview = _FakeProcess(pid=1003)
    ingest = SharedRoomIngest("room-a", "https://old.example/live.flv")
    ingest._process = old_upstream
    ingest._recording_process = recording
    ingest._preview_process = preview
    ingest.recording_active = True
    ingest._preview_subscribers.append(PreviewSubscriber(1024))
    ingest._upstream_generation = 4
    monkeypatch.setattr(ingest, "_launch_process", lambda _command: new_upstream)

    error = ingest.replace_upstream(
        "https://new.example/live.flv",
        headers={"Referer": "https://new.example/"},
    )

    assert error == ""
    assert old_upstream.terminated is True
    assert ingest.process_id == new_upstream.pid
    assert ingest.upstream_generation > 4
    assert ingest.recording_active is True
    assert ingest.preview_subscribers == 1
    assert recording.terminated is False
    assert preview.terminated is False


def test_replace_upstream_preflight_adopts_only_after_first_ts_packet(monkeypatch):
    old_upstream = _FakeProcess(pid=1101)
    new_upstream = _FakeProcess(
        pid=2101,
        # 严格 TS 同步校验要求连续两个 188 字节对齐的 0x47。
        stdout_chunks=[
            b"\x47" + b"x" * (TS_PACKET_SIZE - 1)
            + b"\x47" + b"x" * (TS_PACKET_SIZE - 1)
        ],
    )
    recording = _FakeProcess(pid=1102)
    ingest = SharedRoomIngest("room-a", "https://old.example/live.flv")
    ingest._process = old_upstream
    ingest._recording_process = recording
    ingest.recording_active = True
    ingest._upstream_generation = 2
    monkeypatch.setattr(ingest, "_launch_process", lambda _command: new_upstream)

    error = ingest.replace_upstream(
        "https://new.example/live.flv",
        preflight=True,
    )

    assert error == ""
    assert ingest.process_id == new_upstream.pid
    assert old_upstream.terminated is True
    assert ingest.upstream_generation == 3
    assert ingest.recording_active is True


def test_replace_upstream_preflight_rejects_candidate_without_media(monkeypatch):
    old_upstream = _FakeProcess(pid=1201)
    new_upstream = _FakeProcess(pid=2201)
    ingest = SharedRoomIngest("room-a", "https://old.example/live.flv")
    ingest._process = old_upstream
    ingest._recording_process = _FakeProcess(pid=1202)
    ingest.recording_active = True
    ingest._upstream_generation = 5
    monkeypatch.setattr(ingest, "_launch_process", lambda _command: new_upstream)

    error = ingest.replace_upstream(
        "https://new.example/live.flv",
        preflight=True,
    )

    assert "preflight" in error
    assert ingest.process_id == old_upstream.pid
    assert old_upstream.terminated is False
    assert new_upstream.terminated is True
    assert ingest.upstream_generation == 5


def test_recording_failure_isolated_from_preview_and_upstream():
    upstream = _FakeProcess(pid=1001)
    recording = _FakeProcess(returncode=8, pid=1002)
    preview = _FakeProcess(pid=1003)
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest._process = upstream
    ingest._recording_process = recording
    ingest._preview_process = preview
    ingest.recording_active = True
    ingest._preview_subscribers.append(PreviewSubscriber(1024))

    ingest._watch_recording_process_loop(recording)

    assert "code=8" in ingest.recording_error
    assert ingest.recording_active is False
    assert ingest.recording_process_id is None
    assert ingest._process is upstream
    assert ingest._preview_process is preview
    assert ingest.is_stopped is False


def test_preview_failure_isolated_from_recording_and_upstream():
    upstream = _FakeProcess(pid=1001)
    recording = _FakeProcess(pid=1002)
    preview = _FakeProcess(returncode=9, pid=1003)
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest._process = upstream
    ingest._recording_process = recording
    ingest._preview_process = preview
    ingest.recording_active = True
    ingest._preview_subscribers.append(PreviewSubscriber(1024))

    ingest._watch_preview_process_loop(preview)

    assert "code=9" in ingest.preview_error
    assert ingest.preview_process_id is None
    assert ingest._process is upstream
    assert ingest._recording_process is recording
    assert ingest.recording_active is True
    assert ingest.preview_subscribers == 1


def test_stale_process_exit_does_not_change_current_processes():
    current = _FakeProcess(pid=1001)
    stale = _FakeProcess(returncode=10, pid=999)
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest._recording_process = current
    ingest.recording_active = True

    ingest._watch_recording_process_loop(stale)

    assert ingest._recording_process is current
    assert ingest.recording_active is True
    assert ingest.recording_error == ""


def test_start_failure_never_requests_legacy_fallback(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    monkeypatch.setattr(
        ingest,
        "_launch_process",
        lambda _command: (_ for _ in ()).throw(OSError("cannot launch")),
    )

    result = ingest.start_recording("out.mp4")

    assert result.ok is False
    assert result.use_legacy_fallback is False
    assert "cannot launch" in result.error


def test_preview_immediate_exit_is_concrete_failure_without_fallback(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    preview = _FakeProcess(returncode=3, pid=1003)
    upstream = _FakeProcess(pid=1001)
    commands: list[list[str]] = []

    def launch(command: list[str]):
        commands.append(command)
        return upstream if ingest.url in command else preview

    monkeypatch.setattr(ingest, "_launch_process", launch)
    ingest._preview_subscribers.append(PreviewSubscriber(1024))

    result = ingest.start_preview()

    assert result.ok is False
    assert result.use_legacy_fallback is False
    assert "code=3" in result.error
    assert ingest.preview_process_id is None
    assert ingest.process_id is None


def test_shared_preview_handle_replays_and_drains_segments(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    _disable_preview_start(ingest, monkeypatch)
    init_segments: list[bytes] = []
    media_segments: list[bytes] = []
    ingest.publish_preview_segment(b"init-data", kind="init")
    handle = SharedPreviewHandle(
        ingest,
        on_init_segment=init_segments.append,
        on_media_segment=media_segments.append,
    )

    ingest.publish_preview_segment(b"seg-1", kind="media")
    assert handle.replay_init() is True
    handle.drain()
    handle.stop()

    assert init_segments == [b"init-data"]
    assert media_segments == [b"seg-1"]
    assert ingest.preview_subscribers == 0


def test_shared_preview_handle_reports_preview_error_once_and_detaches(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    _disable_preview_start(ingest, monkeypatch)
    errors: list[str] = []
    handle = SharedPreviewHandle(
        ingest,
        on_init_segment=lambda _data: None,
        on_media_segment=lambda _data: None,
        on_error=errors.append,
        pump_interval_sec=0.01,
        auto_start=True,
    )

    ingest.handle_preview_error("preview failed")

    assert _wait_until(lambda: errors == ["preview failed"])
    time.sleep(0.03)
    assert errors == ["preview failed"]
    assert handle.is_running is False
    assert ingest.preview_subscribers == 0


def test_preview_stream_registry_attaches_shared_handle(monkeypatch):
    registry = PreviewStreamRegistry()
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    _disable_preview_start(ingest, monkeypatch)

    handle = registry.attach_shared(
        "room-a",
        ingest,
        on_init_segment=lambda _data: None,
        on_media_segment=lambda _data: None,
    )

    assert registry.get("room-a") is handle
    assert ingest.preview_subscribers == 1
    registry.stop_room("room-a")
    assert ingest.preview_subscribers == 0


def test_shared_ingest_tracks_media_progress_counters(tmp_path):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest.publish_preview_segment(b"init", kind="init")
    ingest.publish_preview_segment(b"media", kind="media")
    assert ingest.preview_segment_count == 2
    assert ingest.preview_media_bytes == len(b"init") + len(b"media")

    recording = tmp_path / "recording.mkv"
    recording.write_bytes(b"media-bytes")
    ingest._recording_path = str(recording)
    assert ingest.recording_size_bytes == len(b"media-bytes")

    segments_dir = tmp_path / "recording_session" / "segments"
    segments_dir.mkdir(parents=True)
    (segments_dir / "000001.partial.mkv").write_bytes(b"segment-bytes")
    ingest._recording_segmented = True
    ingest._recording_segments_dir = str(segments_dir)
    assert ingest.recording_size_bytes == len(b"media-bytes") + len(b"segment-bytes")


def test_startup_probe_keeps_waiting_after_upstream_eof(tmp_path, monkeypatch):
    import lsc.core.services.shared_ingest as shared_ingest_mod

    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    recording = _FakeProcess(pid=1002)
    ingest._recording_process = recording
    ingest.recording_active = True
    ingest.upstream_error = (
        "shared ingest upstream ffmpeg exited: code=0 | stderr: error=End of file."
    )
    ingest._upstream_has_produced_data = True
    ingest._process = _FakeProcess(pid=1001)
    path = tmp_path / "out.mp4"
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")
    monkeypatch.setattr(shared_ingest_mod, "STARTUP_PROBE_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(shared_ingest_mod, "_RECORDING_START_STABLE_SEC", 0.0)
    monkeypatch.setattr(shared_ingest_mod, "STARTUP_PROBE_TIMEOUT_SEC", 1.0)

    def fake_sleep(_seconds):
        if not path.exists():
            path.write_bytes(b"media")

    monkeypatch.setattr(shared_ingest_mod.time, "sleep", fake_sleep)
    assert ingest._wait_for_startup_data(str(path)) is True


def test_startup_probe_restarts_dead_upstream_while_recording_alive(tmp_path, monkeypatch):
    import lsc.core.services.shared_ingest as shared_ingest_mod

    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    recording = _FakeProcess(pid=1002)
    ingest._recording_process = recording
    ingest.recording_active = True
    ingest._process = None
    ingest.upstream_error = "shared ingest upstream ffmpeg exited: code=0"
    ingest._upstream_has_produced_data = True
    path = tmp_path / "out.mp4"
    restarted = {"n": 0}

    def restart():
        restarted["n"] += 1
        ingest._process = _FakeProcess(pid=2001)
        ingest.upstream_error = ""
        path.write_bytes(b"media")
        return ""

    monkeypatch.setattr(ingest, "_ensure_upstream_started", restart)
    monkeypatch.setattr(shared_ingest_mod, "STARTUP_PROBE_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(shared_ingest_mod, "_RECORDING_START_STABLE_SEC", 0.0)
    monkeypatch.setattr(shared_ingest_mod, "STARTUP_PROBE_TIMEOUT_SEC", 1.0)
    assert ingest._wait_for_startup_data(str(path)) is True
    assert restarted["n"] >= 1


def test_recording_start_reports_upstream_eof_not_h264_pps(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    factory = _ProcessFactory(ingest.url)
    monkeypatch.setattr(ingest, "_launch_process", factory)
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")
    monkeypatch.setattr(ingest, "_wait_for_startup_data", lambda _path: False)
    ingest._upstream_has_produced_data = True
    ingest.upstream_error = (
        "shared ingest upstream ffmpeg exited: code=0 | stderr: error=End of file."
    )
    ingest._stderr_buffer.append(
        "[https @ 1] Will reconnect at 1573622 in 0 second(s), error=End of file."
    )
    ingest._recording_stderr_buffer.append(
        "[h264 @ 00000270e245b740] non-existing PPS 0 referenced"
    )
    ingest._recording_stderr_buffer.append("[h264 @ 00000270e245b740] no frame!")

    result = ingest.start_recording("out.mp4")

    assert result.ok is False
    assert "PPS" not in result.error
    assert "no frame" not in result.error.lower()
    assert "连接异常" in result.error or "End of file" in result.error


def test_recording_command_discards_corrupt_startup_packets():
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4"
    )
    flags = command[command.index("-fflags") + 1]
    assert "genpts" in flags
    assert "discardcorrupt" in flags


def test_recording_command_writes_fragmented_mp4_without_faststart():
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4"
    )
    movflags = command[command.index("-movflags") + 1]
    assert "faststart" not in movflags
    assert "frag_keyframe" in movflags
    assert "default_base_moof" in movflags
    # empty_moov 会在首个 moof 前写死空壳 moov，AAC/AC3 拿不到编码参数 ⇒
    # mux 失败（2026-11-28 实测：sink 直接退出，生产默认路径录制起不来）。
    assert "empty_moov" not in movflags


def test_recording_command_avoids_codec_bound_audio_bsf():
    """`-bsf:a aac_adtstoasc` 只支持 aac，MP3/AC3 会在打开输出时直接失败。

    ADTS→MP4 由 ffmpeg 的 autobsf（默认 `-fflags autobsf`）在 mux 前完成，
    不需要（也不能）在命令里写死这个 filter。
    """
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4"
    )
    assert "aac_adtstoasc" not in command
    # ADTS 场景仍要有 autobsf 的余量：不能被 -fflags 显式关掉
    if "-fflags" in command:
        flags = command[command.index("-fflags") + 1]
        assert "-autobsf" not in flags


def test_recording_command_probes_mpegts_pipe_before_input():
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
        "out.mp4"
    )
    input_index = command.index("-i")
    assert command[input_index + 1] == "pipe:0"
    assert "-probesize" in command[:input_index]
    assert "-analyzeduration" in command[:input_index]


def test_recording_start_reports_file_not_written_instead_of_english_probe(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    factory = _ProcessFactory(ingest.url)
    monkeypatch.setattr(ingest, "_launch_process", factory)
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")
    monkeypatch.setattr(ingest, "_wait_for_startup_data", lambda _path: False)
    ingest._upstream_has_produced_data = True

    result = ingest.start_recording("out.mp4")

    assert result.ok is False
    assert "startup probe failed" not in result.error.lower()
    assert "录制文件未开始写入" in result.error


def test_recording_start_prefers_stdin_write_timeout_error(monkeypatch):
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    factory = _ProcessFactory(ingest.url)
    monkeypatch.setattr(ingest, "_launch_process", factory)
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")

    def fail_wait(_path):
        ingest.recording_error = "recording ffmpeg input failed: stdin write timed out after 10.0s"
        ingest._recording_process = None
        ingest.recording_active = False
        return False

    monkeypatch.setattr(ingest, "_wait_for_startup_data", fail_wait)
    ingest._upstream_has_produced_data = True

    result = ingest.start_recording("out.mp4")

    assert result.ok is False
    assert "stdin write timed out" in result.error


def test_nvenc_lock_failure_detection():
    assert SharedRoomIngest._is_nvenc_lock_failure(
        "[h264_nvenc] Failed locking bitstream buffer: invalid param (8)"
    )
    assert SharedRoomIngest._is_nvenc_lock_failure(
        "[hevc_nvenc] error: invalid param"
    )
    assert not SharedRoomIngest._is_nvenc_lock_failure(
        "[libx264] Error while opening encoder"
    )


def test_nvenc_recording_failure_hot_failovers_to_libx264(tmp_path, monkeypatch):
    original = tmp_path / "recording.mp4"
    original.write_bytes(b"nvenc-segment")
    ingest = SharedRoomIngest("room-hot-failover", "https://example/live.flv")
    ingest._recording_process = _FakeProcess(pid=31001)
    ingest.recording_active = True
    ingest._recording_path = str(original)
    ingest._recording_original_path = str(original)
    ingest._recording_profile = ExportProfile(codec="h264_nvenc", crf=27, preset="medium")
    ingest._recording_stderr_buffer.append(
        "[h264_nvenc @ 1] Failed locking bitstream buffer: invalid param (8)"
    )

    fallback_commands: list[list[str]] = []
    fallback_process = _FakeProcess(pid=31002)

    def launch(command):
        fallback_commands.append(list(command))
        assert "libx264" in command
        assert "h264_nvenc" not in command
        return fallback_process

    def startup_ready(path):
        Path(path).write_bytes(b"libx264-segment")
        return True

    monkeypatch.setattr(ingest, "_launch_process", launch)
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")
    monkeypatch.setattr(ingest, "_wait_for_startup_data", startup_ready)

    ingest._handle_recording_process_exit(
        ingest._recording_process,
        "recording ffmpeg input failed: [Errno 32] Broken pipe",
    )

    assert ingest.recording_active is True
    assert ingest.recording_error == ""
    assert ingest.recording_failover_count == 1
    assert ingest.recording_failover_in_progress is False
    assert ingest._recording_failover_source_paths == [str(original)]
    assert ingest._recording_path != str(original)
    assert ".libx264-fallback-" in ingest._recording_path
    assert len(fallback_commands) == 1
    monkeypatch.setattr(
        ingest,
        "_merge_hot_failover_recording",
        lambda **_kwargs: str(original),
    )
    ingest.stop_recording_sink(reason="test cleanup")


def test_hot_failover_merge_joins_segments_and_restores_original(tmp_path, monkeypatch):
    import lsc.core.services.shared_ingest as shared_ingest_mod

    original = tmp_path / "recording.mp4"
    fallback = tmp_path / "recording.libx264-fallback-test.mp4"
    original.write_bytes(b"nvenc")
    fallback.write_bytes(b"libx264")
    ingest = SharedRoomIngest("room-merge", "https://example/live.flv")
    ingest._recording_original_path = str(original)
    ingest._recording_path = str(fallback)
    ingest._recording_failover_attempted = True
    ingest._recording_failover_source_paths = [str(original)]

    captured: list[list[str]] = []

    class _FakeMergePopen:
        def __init__(self, command, **_kwargs):
            captured.append(list(command))
            Path(command[-1]).write_bytes(b"merged")
            self.pid = 987_654
            self.returncode = 0

        def communicate(self, timeout=None):
            return ("", "")

        def poll(self):
            return self.returncode

    monkeypatch.setattr(shared_ingest_mod.subprocess, "Popen", _FakeMergePopen)

    result = ingest._merge_hot_failover_recording()

    assert result == str(original)
    assert original.read_bytes() == b"merged"
    assert not fallback.exists()
    assert ingest._recording_path == str(original)
    assert ingest._recording_failover_source_paths == []
    assert captured and captured[0][captured[0].index("-f") + 1] == "concat"
    assert "concat" in captured[0]


# ---- BUG-07：预览视频直通（源已 H.264 + 不缩放 ⇒ -c:v copy）-----------------

_PMT_PID = 0x1000
_VIDEO_PID = 0x1011
_AUDIO_PID = 0x1012


def _ts_section_packet(pid: int, section: bytes) -> bytes:
    """构造一个带 PSI section 的 TS 包（PUSI + pointer_field=0，尾部填 0xFF）。"""
    header = bytes([0x47, 0x40 | ((pid >> 8) & 0x1F), pid & 0xFF, 0x10])
    body = header + b"\x00" + section
    return body + b"\xff" * (TS_PACKET_SIZE - len(body))


def _pat_section(pmt_pid: int, program: int = 1) -> bytes:
    programs = program.to_bytes(2, "big") + (0xE000 | pmt_pid).to_bytes(2, "big")
    body = b"\x00\x01" + b"\xc1\x00\x00" + programs
    return b"\x00" + (0x3000 | (len(body) + 4)).to_bytes(2, "big") + body + b"\x00" * 4


def _pmt_section(streams: list[tuple[int, int]], pcr_pid: int = _VIDEO_PID) -> bytes:
    entries = b"".join(
        bytes([stream_type]) + (0xE000 | pid).to_bytes(2, "big") + b"\xf0\x00"
        for stream_type, pid in streams
    )
    body = (
        b"\x00\x01"                      # program_number
        + b"\xc1\x00\x00"                # version/current + section_number + last_section_number
        + (0xE000 | pcr_pid).to_bytes(2, "big")
        + b"\xf0\x00"                    # program_info_length = 0
        + entries
    )
    return b"\x02" + (0x3000 | (len(body) + 4)).to_bytes(2, "big") + body + b"\x00" * 4


def _ts_batch_with_pmt(video_stream_type: int) -> bytes:
    """一个最小 TS 批次：PAT + PMT（视频 stream_type 由参数决定）+ AAC 音频流。"""
    return _ts_section_packet(0x0000, _pat_section(_PMT_PID)) + _ts_section_packet(
        _PMT_PID,
        _pmt_section([(video_stream_type, _VIDEO_PID), (0x0F, _AUDIO_PID)]),
    )


def _preview_video_codec_arg(command: list[str]) -> str:
    return command[command.index("-c:v") + 1]


@pytest.mark.parametrize("use_nvenc", [False, True])
def test_preview_command_copies_h264_video_without_scaling(use_nvenc):
    """源 H.264 + 不缩放 ⇒ 视频直通；不得再出现任何软件/硬件编码器。"""
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        use_nvenc=use_nvenc,
        source_video_codec="h264",
    )

    assert _preview_video_codec_arg(command) == "copy"
    assert "libx264" not in command
    assert "h264_nvenc" not in command
    # copy 下不能带只对编码器生效的参数，更不能带滤镜
    assert "-vf" not in command
    assert "-pix_fmt" not in command
    assert "-g" not in command
    assert "-crf" not in command


def test_preview_command_transcodes_h264_when_scaling_needed():
    """需要缩放时 copy 必然失败（-vf 与 copy 不兼容）⇒ 仍走转码。"""
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        width=854,
        height=480,
        use_nvenc=False,
        source_video_codec="h264",
    )

    assert _preview_video_codec_arg(command) == "libx264"
    assert any("scale=854:480:force_original_aspect_ratio=decrease" in arg for arg in command)


@pytest.mark.parametrize("source_codec", ["hevc", "av1", "mpeg2video", ""])
def test_preview_command_transcodes_non_h264_or_unknown_source(source_codec):
    """非 H.264（含未知）一律转码：绝不靠猜直通导致预览黑屏。"""
    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        use_nvenc=False,
        source_video_codec=source_codec,
    )

    assert _preview_video_codec_arg(command) == "libx264"
    assert "-pix_fmt" in command and command[command.index("-pix_fmt") + 1] == "yuv420p"


def test_preview_copy_and_transcode_share_mse_muxer_parameters():
    """直通只换视频编码方式，muxer/音频参数必须与转码分支逐项一致（MSE init 段依赖）。"""
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    copy_command = ingest.build_preview_command(use_nvenc=False, source_video_codec="h264")
    transcode_command = ingest.build_preview_command(use_nvenc=False, source_video_codec="hevc")

    copy_tail = copy_command[copy_command.index("-c:a"):]
    transcode_tail = transcode_command[transcode_command.index("-c:a"):]
    assert copy_tail == transcode_tail
    assert "frag_keyframe+empty_moov+default_base_moof" in copy_tail
    assert copy_tail[copy_tail.index("-frag_duration") + 1] == "1000000"
    assert copy_tail[-1] == "pipe:1"

    copy_head = copy_command[:copy_command.index("-map")]
    transcode_head = transcode_command[:transcode_command.index("-map")]
    assert copy_head == transcode_head


@pytest.mark.parametrize(
    ("video_stream_type", "expected_codec"),
    [(0x1B, "h264"), (0x24, "hevc"), (0x02, "mpeg2video")],
)
def test_upstream_ts_pmt_supplies_source_video_codec(video_stream_type, expected_codec):
    """源编码只能来自事实上游：TS PMT 的 stream_type 即源编码，无需额外 ffprobe。"""
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")

    ingest._detect_upstream_video_codec(_ts_batch_with_pmt(video_stream_type))

    assert ingest.source_video_codec == expected_codec


def test_preview_copy_uses_detected_upstream_codec():
    """探测到 h264 ⇒ 预览命令直通；探测到 hevc ⇒ 预览命令转码。"""
    h264_ingest = SharedRoomIngest("room-h264", "http://example/live.flv")
    h264_ingest._detect_upstream_video_codec(_ts_batch_with_pmt(0x1B))
    h264_command = h264_ingest.build_preview_command(use_nvenc=False)

    hevc_ingest = SharedRoomIngest("room-hevc", "http://example/live.flv")
    hevc_ingest._detect_upstream_video_codec(_ts_batch_with_pmt(0x24))
    hevc_command = hevc_ingest.build_preview_command(use_nvenc=False)

    assert _preview_video_codec_arg(h264_command) == "copy"
    assert _preview_video_codec_arg(hevc_command) == "libx264"


def test_preview_codec_detection_stops_after_bounded_scan():
    """探测有界：编码未知时只扫有限批次，之后不再白扫（成本可控）。"""
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")

    for _ in range(40):
        ingest._detect_upstream_video_codec(b"\x00" * TS_PACKET_SIZE)

    assert ingest.source_video_codec == ""
    assert ingest._codec_scan_batches_left == 0


def test_preview_copy_can_be_disabled_by_config(monkeypatch):
    """配置开关关闭 ⇒ 即便源是 H.264 也回到转码（可回退路径）。"""
    monkeypatch.setattr(
        "lsc.core.services.shared_ingest.load_config",
        lambda: replace(load_config(), shared_ingest_preview_copy=False),
    )

    command = SharedRoomIngest("room-a", "http://example/live.flv").build_preview_command(
        use_nvenc=False,
        source_video_codec="h264",
    )

    assert _preview_video_codec_arg(command) == "libx264"


def test_preview_copy_downgrades_to_transcode_after_sink_failure():
    """直通 sink 异常退出 ⇒ 本 ingest 后续预览重启一律转码，不再静默重试 copy。"""
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    preview = _FakeProcess(pid=1003)
    ingest._preview_process = preview
    ingest._preview_copy_active = True

    ingest._handle_preview_process_exit(preview, "preview ffmpeg exited: code=1")

    assert ingest._preview_copy_disabled is True
    assert ingest.preview_video_copy_active is False
    retry = ingest.build_preview_command(use_nvenc=False, source_video_codec="h264")
    assert _preview_video_codec_arg(retry) == "libx264"
