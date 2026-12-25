"""Regression tests for core orchestrator / shared ingest optimizations.

Covers OPT-01, OPT-03a, RISK-004, RISK-006, RISK-007, RISK-008, RISK-009,
RISK-014 and RISK-015.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from lsc.config import ExportProfile, LscConfig
from lsc.core.orchestrator import RoomOrchestrator
from lsc.core.services.fmp4_segments import Fmp4SegmentParser
from lsc.core.services.ingest_registry import SharedIngestRegistry
from lsc.core.services.shared_ingest import PreviewSubscriber, SharedRoomIngest
from lsc.core.session import RoomSession

TS = 188


class _ChunkReader:
    def __init__(self, chunks: list[bytes] | None = None) -> None:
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


class _Writer:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.closed:
            raise ValueError("closed")
        self.data.extend(bytes(data))
        return len(data)

    def flush(self) -> None:
        if self.closed:
            raise ValueError("closed")

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    def __init__(self, pid: int = 4001) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stdin = _Writer()
        self.stdout = _ChunkReader()
        self.stderr = _ChunkReader()
        self.terminated = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


def _box(name: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + name + payload


# ── 1. OPT-01 COW snapshot + disk_usage TTL cache ────────────────────


def test_cow_snapshot_reads_do_not_block_while_orchestrator_busy() -> None:
    orch = RoomOrchestrator(controller_factory=lambda: object())
    orch.save_rooms = lambda: 0  # type: ignore[method-assign]
    orch.start()
    try:
        room = orch.add_room("https://example.com/cow.m3u8")
        assert room is not None
        entered = threading.Event()
        release = threading.Event()

        def blocker() -> None:
            entered.set()
            release.wait(5.0)

        worker = threading.Thread(target=lambda: orch.call(blocker, timeout=5.0))
        worker.start()
        try:
            assert entered.wait(2.0)
            started = time.monotonic()
            rooms = orch.list_rooms()
            fetched = orch.get_room(room.room_id)
            count = orch.room_count()
            elapsed = time.monotonic() - started
            assert elapsed < 0.2, f"COW reads blocked for {elapsed:.2f}s"
            assert rooms == [room]
            assert fetched is room
            assert count == 1
        finally:
            release.set()
            worker.join(5.0)

        # Synchronous call mutation must be visible immediately on return.
        added = orch.call(lambda: orch.add_room("https://example.com/cow2.m3u8"))
        assert added is not None
        assert orch.room_count() == 2
        assert any(r.room_id == added.room_id for r in orch.list_rooms())
    finally:
        orch.shutdown(timeout_sec=5.0)


def test_disk_usage_cache_ttl_reuses_value(monkeypatch, tmp_path) -> None:
    orch = RoomOrchestrator()
    calls: list[str] = []

    def fake_disk_usage(path: str):
        calls.append(path)
        return SimpleNamespace(free=123456789)

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)
    first = orch._cached_disk_free_bytes(str(tmp_path))
    second = orch._cached_disk_free_bytes(str(tmp_path))
    assert first == second == 123456789
    assert len(calls) == 1
    # Expire cache entry manually ⇒ next call hits disk_usage again.
    key = str(tmp_path.resolve())
    for cache_key in list(orch._disk_usage_cache):
        if cache_key.replace("\\", "/").lower() == key.replace("\\", "/").lower():
            orch._disk_usage_cache[cache_key] = (0.0, 123456789)
    assert orch._cached_disk_free_bytes(str(tmp_path)) == 123456789
    assert len(calls) == 2


# ── 2. OPT-03a preview copy pass-through + unused PIPE cleanup ───────


def test_preview_copy_standard_hd_passthrough_and_degraded_transcode(monkeypatch) -> None:
    ingest = SharedRoomIngest("room-copy", "http://example/live.flv")

    def codec(command: list[str]) -> str:
        return command[command.index("-c:v") + 1]

    # 高清 1280x720 + H.264 + prefer_copy default ⇒ copy.
    hd = ingest.build_preview_command(
        width=1280, height=720, use_nvenc=False, source_video_codec="h264"
    )
    assert codec(hd) == "copy"
    # 3+ 路压力降级到 854x480 必须转码（真正缩放）。
    degraded = ingest.build_preview_command(
        width=854, height=480, use_nvenc=False, source_video_codec="h264"
    )
    assert codec(degraded) == "libx264"
    # prefer_copy 关闭 ⇒ 高清回到转码，但原画（0x0）仍可 copy。
    monkeypatch.setattr(
        "lsc.core.services.shared_ingest.load_config",
        lambda: LscConfig(
            ffmpeg_path="ffmpeg",
            ffprobe_path="ffprobe",
            shared_ingest_preview_prefer_copy=False,
        ),
    )
    hd_no_prefer = ingest.build_preview_command(
        width=1280, height=720, use_nvenc=False, source_video_codec="h264"
    )
    assert codec(hd_no_prefer) == "libx264"
    native = ingest.build_preview_command(
        width=0, height=0, use_nvenc=False, source_video_codec="h264"
    )
    assert codec(native) == "copy"
    # copy 生命周期内失败后不得再走直通。
    ingest._preview_copy_disabled = True
    disabled = ingest.build_preview_command(
        width=0, height=0, use_nvenc=False, source_video_codec="h264"
    )
    assert codec(disabled) == "libx264"
    # 非 H.264 永不直通。
    ingest._preview_copy_disabled = False
    hevc = ingest.build_preview_command(
        width=1280, height=720, use_nvenc=False, source_video_codec="hevc"
    )
    assert codec(hevc) == "libx264"


def test_launch_process_uses_devnull_for_unused_pipes(monkeypatch, tmp_path) -> None:
    from lsc.core.services import shared_ingest as si

    captured: list[dict[str, object]] = []

    class _FakePopen:
        pid = 55555

        def __init__(self, command, **kwargs) -> None:
            captured.append(kwargs)
            self.stdin = None
            self.stdout = None
            self.stderr = None

    monkeypatch.setattr(si.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(si, "prepare_launch", lambda _path: ({}, 0, None))
    monkeypatch.setattr(
        "lsc.utils.process_launcher.set_stream_nonblocking", lambda _stream: None
    )
    monkeypatch.setattr(
        si,
        "spawn_slot",
        lambda *args, **kwargs: __import__("contextlib").nullcontext(),
    )

    ingest = SharedRoomIngest("room-pipe", "http://example/live.flv")
    fake_proc = _FakePopen(["ffmpeg"], stdin=None, stdout=None, stderr=None)

    upstream_cmd = ingest.build_upstream_command()
    ingest._launch_process(upstream_cmd)
    assert captured[-1]["stdin"] is subprocess.DEVNULL
    assert captured[-1]["stdout"] is subprocess.PIPE
    assert captured[-1]["stderr"] is subprocess.PIPE

    recording_cmd = ingest.build_recording_command(str(tmp_path / "out.mp4"), ExportProfile())
    ingest._launch_process(recording_cmd)
    assert captured[-1]["stdin"] is subprocess.PIPE
    assert captured[-1]["stdout"] is subprocess.DEVNULL
    assert captured[-1]["stderr"] is subprocess.PIPE

    preview_cmd = ingest.build_preview_command(use_nvenc=False, source_video_codec="h264")
    ingest._launch_process(preview_cmd)
    assert captured[-1]["stdin"] is subprocess.PIPE
    assert captured[-1]["stdout"] is subprocess.PIPE
    assert captured[-1]["stderr"] is subprocess.PIPE
    del fake_proc


# ── 3. RISK-004 stall storm throttle + writer-stall classification ───


class _StormIngest:
    def __init__(self, *, writer_stalled: bool = False) -> None:
        self.writer_stalled = writer_stalled

    def recording_sink_is_live(self) -> bool:
        return True

    def preview_sink_is_live(self) -> bool:
        return False

    def upstream_is_live(self) -> bool:
        return True

    def is_recording_writer_stalled(self) -> bool:
        return self.writer_stalled


def test_inplace_upstream_recovery_60s_window_cap(monkeypatch, caplog) -> None:
    orch = RoomOrchestrator(controller_factory=lambda: object())
    room = RoomSession("room-storm", "https://example.com/live.m3u8")
    ingest = _StormIngest()

    class _Registry:
        def get(self, _room_id: str):
            return ingest

    monkeypatch.setattr(
        "lsc.core.orchestrator.get_shared_ingest_registry", lambda: _Registry()
    )
    with caplog.at_level(logging.WARNING, logger="lsc.core.orchestrator"):
        results = [
            orch._recover_shared_upstream_in_place(room) for _ in range(4)
        ]
    assert results == [True, True, True, False]
    assert any("throttled" in rec.message for rec in caplog.records)

    # Outside the 60s window the budget resets.
    with orch._upstream_recovery_lock:
        orch._upstream_inplace_recovery_history[room.room_id] = [
            time.monotonic() - 61.0
        ]
    assert orch._recover_shared_upstream_in_place(room) is True


def test_reconnect_landing_keeps_attempts_on_repeated_inplace_recovery(monkeypatch) -> None:
    orch = RoomOrchestrator(controller_factory=lambda: object())
    room = RoomSession("room-retry", "https://example.com/live.m3u8")
    monkeypatch.setattr(
        orch, "_recover_shared_upstream_in_place", lambda _room, **_kw: True
    )

    # Repeated recovery within 60s: must NOT reset reconnect_attempts to 0.
    with orch._upstream_recovery_lock:
        now = time.monotonic()
        orch._upstream_inplace_recovery_history[room.room_id] = [now - 5.0, now]
    room.reconnect_attempts = 2
    room.is_reconnecting = True
    orch._run_reconnect_landing(room, "stall", background=True)
    assert room.reconnect_attempts == 2

    # First recovery in the window may reset the counter.
    with orch._upstream_recovery_lock:
        orch._upstream_inplace_recovery_history[room.room_id] = [time.monotonic()]
    room.reconnect_attempts = 1
    orch._run_reconnect_landing(room, "stall", background=True)
    assert room.reconnect_attempts == 0


def test_stall_check_resets_counter_and_classifies_writer_stall(
    monkeypatch, tmp_path
) -> None:
    orch = RoomOrchestrator(controller_factory=lambda: object())
    room = RoomSession("room-stall", "https://example.com/live.m3u8")
    output = tmp_path / "rec.mp4"
    output.write_bytes(b"")
    room.record_output_path = str(output)
    room._shared_ingest_stall_checks = 3

    ingest = _StormIngest(writer_stalled=True)

    class _Registry:
        def get(self, _room_id: str):
            return ingest

    monkeypatch.setattr(
        "lsc.core.orchestrator.get_shared_ingest_registry", lambda: _Registry()
    )
    message = orch._check_shared_ingest_file_stall(room)
    assert "写入线程阻塞" in message
    assert room._shared_ingest_stall_checks == 0

    ingest.writer_stalled = False
    room._shared_ingest_stall_checks = 3
    message = orch._check_shared_ingest_file_stall(room)
    assert "录制文件未写入数据" in message
    assert room._shared_ingest_stall_checks == 0


# ── 4. RISK-006 cancelled request warning ────────────────────────────


def test_cancelled_orchestrator_request_logs_warning(caplog) -> None:
    from lsc.core.orchestrator import _CallRequest

    orch = RoomOrchestrator(controller_factory=lambda: object())
    assert orch._acquire_pending_slot(time.monotonic() + 1.0)
    req = _CallRequest(
        lambda: "never",
        (),
        {},
        created_mono=time.monotonic() - 1.25,
    )
    req.cancelled = True
    with caplog.at_level(logging.WARNING, logger="lsc.core.orchestrator"):
        orch._dispatch_request(req)
    assert req.event.is_set()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "cancelled request must log WARNING"
    text = warnings[-1].getMessage()
    assert "cancelled" in text
    assert "age=" in text and "fn=" in text


# ── 5. RISK-007 recording drop visibility + 4 MiB default ────────────


def test_recording_drop_warning_throttled_and_snapshot_counts(caplog) -> None:
    ingest = SharedRoomIngest("room-drop", "http://example/live.flv")
    with caplog.at_level(logging.WARNING, logger="lsc.core.services.shared_ingest"):
        ingest._record_recording_drop(TS)
        ingest._record_recording_drop(TS)
        ingest._record_recording_drop(TS * 2)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "drop_bytes=" in msg and "dropped_batches=" in msg
    assert "queue_fill=" in msg
    assert ingest.recording_dropped_bytes == TS * 4
    assert ingest.recording_dropped_batches == 3

    # After throttle interval another warning is emitted.
    ingest._recording_drop_warn_last_mono = time.monotonic() - 2.0
    with caplog.at_level(logging.WARNING, logger="lsc.core.services.shared_ingest"):
        ingest._record_recording_drop(TS)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2

    registry = SharedIngestRegistry()
    registry._ingests["room-drop"] = ingest  # type: ignore[attr-defined]
    counts = registry.snapshot_counts()
    assert counts["recording_dropped_bytes"] == TS * 5
    assert counts["recording_dropped_batches"] == 4


def test_ingest_supervisor_health_projects_recording_drop_counters() -> None:
    from lsc.core.services.ingest_supervisor import IngestSupervisor

    ingest = SharedRoomIngest("room-health", "http://example/live.flv")
    ingest.recording_dropped_bytes = 4096
    ingest.recording_dropped_batches = 7
    health = IngestSupervisor("room-health", ingest).health()
    assert health["recording_dropped_bytes"] == 4096
    assert health["recording_dropped_batches"] == 7

    registry = SharedIngestRegistry()
    registry._ingests["room-health"] = ingest  # type: ignore[attr-defined]
    counts = registry.snapshot_counts()
    assert counts["recording_dropped_bytes"] == health["recording_dropped_bytes"]
    assert counts["recording_dropped_batches"] == health["recording_dropped_batches"]


def test_recording_queue_default_is_4_mib() -> None:
    assert LscConfig.__dataclass_fields__["shared_ingest_recording_queue_bytes"].default == (
        4 * 1024 * 1024
    )
    assert LscConfig.__dataclass_fields__["shared_ingest_preview_prefer_copy"].default is True


# ── 6. RISK-008 serialize start_preview + reset codec on upstream change ─


def test_concurrent_start_preview_launches_single_process(monkeypatch) -> None:
    ingest = SharedRoomIngest("room-preview-lock", "http://example/live.flv")
    ingest._preview_subscribers.append(PreviewSubscriber(1024))
    monkeypatch.setattr(ingest, "_ensure_upstream_started", lambda: "")
    monkeypatch.setattr(
        ingest,
        "_start_thread",
        lambda target, args, name: threading.current_thread(),
    )

    launched: list[_FakeProc] = []
    launch_lock = threading.Lock()

    def fake_launch(_command: list[str]):
        time.sleep(0.05)
        proc = _FakeProc(pid=7001)
        with launch_lock:
            launched.append(proc)
        return proc

    monkeypatch.setattr(ingest, "_launch_process", fake_launch)

    results: list[object] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                ingest.start_preview(width=854, height=480, use_nvenc=False)
            )
        )
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5.0)

    assert len(results) == 8
    assert all(getattr(r, "accepted", False) for r in results)
    assert len(launched) == 1, "lock-free start_preview spawned orphan preview processes"
    assert ingest._preview_process is launched[0]


def test_upstream_generation_change_resets_codec_probe(monkeypatch) -> None:
    ingest = SharedRoomIngest("room-codec", "https://example.com/old.flv")
    ingest._upstream_video_codec = "h264"
    ingest._upstream_pmt_pid = 0x100
    ingest._codec_scan_batches_left = 0
    monkeypatch.setattr(ingest, "_launch_process", lambda _cmd: _FakeProc(pid=8001))

    # replace_upstream idle path stops old upstream and starts a fresh one.
    error = ingest.replace_upstream("https://example.com/new.flv")
    assert error == ""
    assert ingest.source_video_codec == ""
    assert ingest._upstream_pmt_pid is None
    assert ingest._codec_scan_batches_left > 0
    assert ingest._preview_video_copy_allowed(
        width=0, height=0, source_video_codec=ingest.source_video_codec
    ) is False

    # Simulate H.264 probe then an upstream restart via _ensure_upstream_started.
    ingest._upstream_video_codec = "h264"
    ingest._upstream_pmt_pid = 0x101
    ingest._codec_scan_batches_left = 0
    with ingest._lock:
        ingest._process = None
    assert ingest._ensure_upstream_started() == ""
    assert ingest.source_video_codec == ""
    assert ingest._upstream_pmt_pid is None
    assert ingest._codec_scan_batches_left > 0


# ── 7. RISK-009 hot failover merge deadline + spawn budget tracking ───


def _setup_merge_files(tmp_path: Path) -> tuple[SharedRoomIngest, Path, Path]:
    original = tmp_path / "recording.mp4"
    fallback = tmp_path / "recording.libx264-fallback-x.mp4"
    original.write_bytes(b"nvenc")
    fallback.write_bytes(b"libx264")
    ingest = SharedRoomIngest("room-merge-deadline", "https://example/live.flv")
    ingest._recording_original_path = str(original)
    ingest._recording_path = str(fallback)
    ingest._recording_failover_source_paths = [str(original)]
    return ingest, original, fallback


def test_hot_failover_merge_uses_tracked_run_hidden_and_bounded_deadline(
    monkeypatch, tmp_path
) -> None:
    from lsc.core.services import shared_ingest as si

    ingest, original, fallback = _setup_merge_files(tmp_path)
    captured: list[dict[str, object]] = []

    def fake_run_hidden(command, **kwargs):
        captured.append({"command": list(command), **kwargs})
        Path(command[-1]).write_bytes(b"merged")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(si, "run_hidden", fake_run_hidden)
    result = ingest._merge_hot_failover_recording()
    assert result == str(original)
    assert original.read_bytes() == b"merged"
    assert not fallback.exists()
    assert captured
    assert captured[0]["spawn_category"] == "recording_merge"
    assert captured[0]["track_live_child"] is True
    assert float(captured[0]["timeout"]) <= 120.05


def test_hot_failover_merge_deadline_preserves_sources(monkeypatch, tmp_path) -> None:
    from lsc.core.services import shared_ingest as si

    ingest, original, fallback = _setup_merge_files(tmp_path)
    monkeypatch.setattr(
        si,
        "run_hidden",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    result = ingest._merge_hot_failover_recording(
        deadline_monotonic=time.monotonic() - 1.0
    )
    assert result == ""
    assert original.is_file() and fallback.is_file()
    assert "deadline" in ingest.recording_error


def test_run_hidden_track_live_child_registers_budget_and_deregisters(monkeypatch) -> None:
    from lsc.utils import process_launcher as pl

    seen_live: list[int] = []
    slot_calls: list[tuple[str, bool]] = []

    class _FakeProc:
        pid = 654321

        def __init__(self, command, **_kwargs) -> None:
            self.command = command
            self.returncode = 0

        def communicate(self, timeout=None):
            seen_live.append(
                int(pl.budget_snapshot()["live_by_category"].get("recording_merge", 0))
            )
            return ("out", "")

    orig_slot = pl.spawn_slot

    def fake_slot(category: str, *, timeout_sec: float = 30.0, fail_open: bool = False):
        slot_calls.append((category, fail_open))
        return orig_slot(category, timeout_sec=timeout_sec, fail_open=fail_open)

    monkeypatch.setattr(pl.subprocess, "Popen", _FakeProc)
    monkeypatch.setattr(pl, "spawn_slot", fake_slot)
    monkeypatch.setattr(pl, "_spawn_gate", threading.Semaphore(2))
    monkeypatch.setattr(pl, "_live_children", {})
    monkeypatch.setattr(pl, "_child_create_times", {})
    monkeypatch.setattr(pl, "_inflight_spawns", 0)
    monkeypatch.setattr(pl, "_transient_spawn_total", 0)
    monkeypatch.setattr(pl, "_transient_by_category", {})

    result = pl.run_hidden(
        ["ffmpeg", "-f", "concat"],
        spawn_category="recording_merge",
        track_live_child=True,
        timeout=5.0,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0
    assert seen_live == [1]
    assert slot_calls == [("recording_merge", True)]
    assert pl.budget_snapshot()["live_by_category"].get("recording_merge", 0) == 0


# ── 8. RISK-014 Fmp4 strict box stepping + PID identity guard ────────


def test_fmp4_parser_ignores_fake_mdat_inside_moof_payload() -> None:
    fake_mdat = b"\x00\x00\x00\x10mdat" + b"FAKE" * 2
    moof = _box(b"moof", fake_mdat + b"c" * 200)
    mdat = _box(b"mdat", b"MEDIA" * 40)
    init = _box(b"ftyp", b"a" * 8) + _box(b"moov", b"b" * 8)
    stream = init + moof + mdat

    parser = Fmp4SegmentParser()
    emitted = parser.feed(stream)
    assert [seg.kind for seg in emitted] == ["init", "media"]
    assert emitted[1].data == moof + mdat
    assert len(emitted[1].data) == len(moof) + len(mdat)

    # Chunked feed must produce the exact same media segment.
    parser2 = Fmp4SegmentParser()
    out = []
    for offset in range(0, len(stream), 7):
        out.extend(parser2.feed(stream[offset:offset + 7]))
    assert [seg.kind for seg in out] == ["init", "media"]
    assert out[1].data == moof + mdat


def test_fmp4_parser_resyncs_after_corrupt_candidate_and_reads_largesize() -> None:
    bogus_ftyp = b"\x00\x00\x00\x04ftyp"  # size 4 < 8 ⇒ invalid box header
    ftyp = _box(b"ftyp", b"a" * 8)
    moov = _box(b"moov", b"b" * 8)
    init = bogus_ftyp + ftyp + moov
    parser = Fmp4SegmentParser()
    emitted = parser.feed(init)
    assert [seg.kind for seg in emitted] == ["init"]
    assert emitted[0].data == ftyp + moov

    # 64-bit largesize moof + mdat.
    moof_payload = b"\x00\x00\x00\x10mdat" + b"x" * 16
    moof = (
        (1).to_bytes(4, "big")
        + b"moof"
        + (16 + len(moof_payload)).to_bytes(8, "big")
        + moof_payload
    )
    mdat = _box(b"mdat", b"y" * 32)
    out = parser.feed(moof + mdat)
    assert [seg.kind for seg in out] == ["media"]
    assert out[0].data == moof + mdat


def test_kill_process_tree_rejects_recycled_pid_create_time(monkeypatch) -> None:
    from lsc.utils import process_launcher as pl

    class _FakeStartupInfo:
        def __init__(self) -> None:
            self.dwFlags = 0
            self.wShowWindow = None

    monkeypatch.setattr(pl, "_IS_WINDOWS", True)
    monkeypatch.setattr(pl.subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)
    monkeypatch.setattr(pl, "_live_children", {})
    monkeypatch.setattr(pl, "_child_create_times", {})
    current_create_time = {"value": 1000.0}
    monkeypatch.setattr(
        pl, "_read_process_create_time", lambda _pid: current_create_time["value"]
    )
    runs: list[object] = []
    monkeypatch.setattr(
        pl.subprocess,
        "run",
        lambda *args, **kwargs: (runs.append(args), SimpleNamespace(returncode=0))[1],
    )

    proc = SimpleNamespace(pid=555, poll=lambda: None)
    pl.note_child(proc, "preview")
    try:
        # PID recycled: create_time now different ⇒ must not taskkill.
        current_create_time["value"] = 2000.0
        pl.kill_process_tree(proc)
        assert runs == []

        # Matching identity ⇒ taskkill allowed.
        current_create_time["value"] = 1000.0
        pl.kill_process_tree(proc)
        assert len(runs) == 1
        assert runs[0][0] == ["taskkill", "/T", "/F", "/PID", "555"]  # type: ignore[index]

        # Already-exited process ⇒ no taskkill even with matching identity.
        exited = SimpleNamespace(pid=555, poll=lambda: 0)
        pl.kill_process_tree(exited)
        assert len(runs) == 1
    finally:
        pl.forget_child(proc)


def test_forget_child_called_after_termination_in_shared_ingest(monkeypatch) -> None:
    from lsc.core.services import shared_ingest as si

    order: list[str] = []
    ingest = SharedRoomIngest("room-forget", "http://example/live.flv")

    class _Proc(_FakeProc):
        def terminate(self) -> None:
            order.append("terminate")
            super().terminate()

        def wait(self, timeout: float | None = None) -> int:
            order.append("wait")
            return super().wait(timeout)

    proc = _Proc(pid=9001)
    monkeypatch.setattr(si, "forget_child", lambda _p: order.append("forget"))
    ingest._terminate_process_object(proc)
    assert "terminate" in order
    assert order[-1] == "forget"
    assert order.index("terminate") < order.index("forget")


# ── 9. RISK-015 strict TS sync + preflight throttle + disk dir priority ─


def test_contains_ts_packet_requires_two_sync_bytes() -> None:
    single = b"<html>" + b"x" * 50 + b"\x47" + b"y" * 300
    assert SharedRoomIngest._contains_ts_packet(single) is False
    adjacent = b"\x47\x47" + b"z" * 400
    assert SharedRoomIngest._contains_ts_packet(adjacent) is False
    valid = b"\x47" + b"a" * (TS - 1) + b"\x47" + b"b" * (TS - 1)
    assert SharedRoomIngest._contains_ts_packet(valid) is True
    assert SharedRoomIngest._contains_ts_packet(b"\x47" * 100) is False


def test_preflight_concurrency_bounded_to_two(monkeypatch) -> None:
    from lsc.core.services import shared_ingest as si

    active = 0
    peak = 0
    lock = threading.Lock()

    def fake_impl(self, url, *, headers=None, network_context=None):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.08)
            return None, b"", "ok"
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(si.SharedRoomIngest, "_preflight_upstream_impl", fake_impl)
    ingest = SharedRoomIngest("room-preflight", "http://example/live.flv")
    threads = [
        threading.Thread(
            target=lambda: ingest._preflight_upstream("http://example/live.flv")
        )
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5.0)
    assert peak <= 2


def test_disk_floor_prioritizes_record_output_dir_over_controller(
    monkeypatch, tmp_path
) -> None:
    orch = RoomOrchestrator(controller_factory=lambda: object())
    target_dir = tmp_path / "target"
    old_dir = tmp_path / "old"
    target_dir.mkdir()
    old_dir.mkdir()
    room = RoomSession("room-disk", "https://example.com/live.m3u8")
    room.record_output_path = str(target_dir / "recording.mp4")
    controller = SimpleNamespace(output_dir=str(old_dir))
    checked: list[str] = []

    def fake_disk_usage(path: str):
        checked.append(path)
        return SimpleNamespace(free=128 * 1024 * 1024)

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)
    stopped: list[str] = []
    monkeypatch.setattr(
        orch, "stop_recording_async", lambda room_id: stopped.append(room_id)
    )
    orch._enforce_recording_disk_floor(room, controller)
    assert checked and Path(checked[0]).resolve() == target_dir.resolve()
    assert stopped == [room.room_id]
    assert "磁盘空间不足" in room.last_error
