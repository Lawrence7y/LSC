from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError, URLError

from lsc import get_logger
from lsc.config import ExportProfile, load_config, preferred_hw_video_codec
from lsc.core.services.fmp4_segments import Fmp4SegmentParser
from lsc.platforms.base import headers_to_ffmpeg_input_args, network_timeout_args, open_http_stream
from lsc.platforms.failure import FailureKind, classify_failure
from lsc.platforms.redaction import redact_text
from lsc.recorder.manifest import ManifestStore, RecordingManifest
from lsc.utils.coerce import safe_float
from lsc.utils.process_launcher import (
    forget_child,
    kill_process_tree,
    note_child,
    prepare_launch,
    spawn_slot,
)

_log = get_logger(__name__)
STARTUP_PROBE_TIMEOUT_SEC = 15.0
STARTUP_PROBE_INTERVAL_SEC = 0.2
# MP4 会在启动时先写入很小的文件头；仅凭文件非空会把随即退出的 FFmpeg
# 误认为录制成功。要求录制进程至少稳定存活一小段时间再确认启动成功。
_RECORDING_START_STABLE_SEC = 1.0
# 上游连接超时后仍无数据则快速失败（上游 -timeout 为 10s，加 3s 缓冲）
_UPSTREAM_NO_DATA_FAST_FAIL_SEC = 13.0
TS_PACKET_SIZE = 188
_WRITE_TIMEOUT_SEC = 10.0
# POSIX 非阻塞 stdin 的 would-block 重试间隔（BlockingIOError / write 返回 None）
_WRITE_RETRY_INTERVAL_SEC = 0.02
_RECORDING_OVERFLOW_SEC = 5.0
# 预览 stdout 超过该秒数无数据视为挂死，触发 on_error / 进程恢复
_PREVIEW_STDOUT_STALL_SEC = 15.0
_HOT_FAILOVER_MERGE_TIMEOUT_SEC = 1800.0

_NVENC_LOCK_FAILURE_RE = re.compile(
    r"failed locking bitstream buffer|h264_nvenc.*invalid param|hevc_nvenc.*invalid param",
    re.IGNORECASE,
)

_FfmpegProcess = subprocess.Popen[Any]


def _is_network_url(url: str) -> bool:
    return url.startswith(("http://", "https://"))


_H264_STARTUP_NOISE_RE = re.compile(
    r"non-existing PPS|no frame!",
    re.IGNORECASE,
)


def _is_h264_startup_noise(stderr: str) -> bool:
    """True when recording stderr is only live-H264 mid-GOP decoder noise."""
    text = str(stderr or "").strip()
    if not text:
        return False
    parts = [part.strip() for part in text.split("|") if part.strip()]
    if not parts:
        return False
    return all(_H264_STARTUP_NOISE_RE.search(part) for part in parts)


def lease_rotate_lead_sec(ttl: float) -> float:
    """Seconds before a bounded HTTP session TTL to pre-parse the next lease."""
    try:
        value = float(ttl or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    return min(15.0, value * 0.125)


def _uses_signed_http_pipe(url: str, network_context: Mapping[str, object] | None = None) -> bool:
    """True when FFmpeg must not open the signed URL itself.

    Huya's FLV CDN 403s FFmpeg's HTTP client even with the same Range/Referer/
    User-Agent that urllib uses successfully. Python performs the single GET
    and FFmpeg remuxes FLV from stdin.
    """
    if not _is_signed_network_url(url, network_context):
        return False
    return str(url or "").split("?", 1)[0].lower().endswith(".flv")


def _is_signed_network_url(url: str, network_context: Mapping[str, object] | None = None) -> bool:
    # 本地拷贝：对外契约仍是 Mapping[str, object]，只是本地取标量时
    # 不必每处再 cast。见 `lsc/platforms/base.py` 同一写法。
    context: dict[str, Any] = dict(network_context or {})
    if bool(context.get("signed_url") or context.get("disable_http_reconnect")):
        return True
    lowered = str(url or "").lower()
    return any(
        marker in lowered
        for marker in ("wssecret=", "wstime=", "ctype=huya_live")
    )


def _network_input_args(
    url: str,
    network_context: Mapping[str, object] | None = None,
) -> list[str]:
    if not _is_network_url(url):
        return []
    # 本地拷贝：对外契约仍是 Mapping[str, object]，只是本地取标量时
    # 不必每处再 cast。见 `lsc/platforms/base.py` 同一写法。
    context: dict[str, Any] = dict(network_context or {})
    args = [
        *network_timeout_args(
            context,
            default_connect_sec=10.0,
            default_read_sec=15.0,
        ),
    ]
    # Signed Huya/CDN leases die after EOF; FFmpeg HTTP reconnect retries the
    # same expired URL for several seconds and then takes recording with it.
    if not _is_signed_network_url(url, context):
        args.extend([
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
        ])
    else:
        # Signed FLV leases are single-GET. Default HTTP seekable=-1 makes
        # FFmpeg open the URL a second time after probing, which returns 403.
        args.extend(["-seekable", "0", "-icy", "0"])
    proxy = str(
        context.get("proxy_url")
        or context.get("http_proxy")
        or context.get("https_proxy")
        or ""
    ).strip()
    if proxy:
        args.extend(["-http_proxy", proxy])
    return args


def _scaled_kbitrate(value: str, numerator: int, denominator: int = 1) -> str:
    return f"{int(value.replace('k', '')) * numerator // denominator}k"


@dataclass(frozen=True)
class SharedIngestStartResult:
    ok: bool
    use_legacy_fallback: bool = False
    error: str = ""
    accepted: bool = False
    media_ready: bool = False


def ingest_start_result(
    *,
    accepted: bool = False,
    media_ready: bool = False,
    error: str = "",
    use_legacy_fallback: bool = False,
) -> SharedIngestStartResult:
    return SharedIngestStartResult(
        ok=media_ready,
        accepted=accepted or media_ready,
        media_ready=media_ready,
        error=error,
        use_legacy_fallback=use_legacy_fallback,
    )


def preview_start_accepted(result: SharedIngestStartResult | None) -> bool:
    if result is None:
        return False
    return bool(getattr(result, "accepted", False) or getattr(result, "ok", False))


class PreviewSubscriber:
    def __init__(self, max_bytes: int, drop_policy: str = "drop_oldest"):
        self.max_bytes = max(1, int(max_bytes))
        self.drop_policy = drop_policy
        self.queue: deque[tuple[str, bytes]] = deque()
        self.queued_bytes = 0
        self.dropped_segments = 0
        self._lock = threading.RLock()
        self._drain_condition = threading.Condition(self._lock)

    def push(self, kind: str, data: bytes) -> None:
        with self._lock:
            data_len = len(data)
            if data_len > self.max_bytes:
                self.dropped_segments += 1
                return
            if self.drop_policy == "drop_newest" and self.queued_bytes + data_len > self.max_bytes:
                self.dropped_segments += 1
                return
            while self.queue and self.queued_bytes + data_len > self.max_bytes:
                _, old = self.queue.popleft()
                self.queued_bytes -= len(old)
                self.dropped_segments += 1
            self.queue.append((kind, data))
            self.queued_bytes += data_len
            self._drain_condition.notify()

    def drain(self) -> list[tuple[str, bytes]]:
        with self._lock:
            items = list(self.queue)
            self.queue.clear()
            self.queued_bytes = 0
            return items

    def wait_for_data(self, timeout: float = 0.1) -> bool:
        """等待新数据到达。返回 True 表示有数据，False 表示超时。"""
        with self._lock:
            if self.queue:
                return True
            self._drain_condition.wait(timeout=timeout)
            return bool(self.queue)


class SharedPreviewHandle:
    def __init__(
        self,
        ingest: SharedRoomIngest,
        on_init_segment: Callable[[bytes], None],
        on_media_segment: Callable[[bytes], None],
        on_error: Callable[[str], None] | None = None,
        pump_interval_sec: float = 0.05,
        auto_start: bool = False,
    ):
        self._ingest = ingest
        self._on_init = on_init_segment
        self._on_segment = on_media_segment
        self._on_error = on_error
        self._subscriber = ingest.attach_preview_subscriber()
        self._pump_interval_sec = max(0.005, float(pump_interval_sec))
        self._stop_event = threading.Event()
        self._pump_thread: threading.Thread | None = None
        self._stopped = False
        self._error_reported = False
        if auto_start:
            self.start()

    @property
    def is_running(self) -> bool:
        if self._stopped or self._ingest.is_stopped or self._ingest.preview_error:
            return False
        return not (self._ingest.upstream_error and not self._ingest.is_lease_rotating())

    def replay_init(self) -> bool:
        segment = self._ingest.last_init_segment
        if segment is None:
            return False
        self._on_init(segment)
        return True

    def drain(self) -> None:
        if self._stopped:
            return
        for kind, data in self._subscriber.drain():
            try:
                if kind == "init":
                    self._on_init(data)
                elif kind == "media":
                    self._on_segment(data)
            except Exception as exc:
                _log.debug("shared preview callback failed room=%s: %s", self._ingest.room_id, exc)
                self.stop()
                return

    def start(self) -> None:
        if self._stopped:
            return
        if self._pump_thread is not None and self._pump_thread.is_alive():
            return
        self._pump_thread = threading.Thread(
            target=self._pump_loop,
            name=f"shared-preview-pump-{self._ingest.room_id}",
            daemon=True,
        )
        self._pump_thread.start()

    def _pump_loop(self) -> None:
        """使用条件通知的 preview pump — 有新数据时立即唤醒，避免固定轮询开销。"""
        while not self._stop_event.is_set():
            if not self._ingest.upstream_error and not self._ingest.preview_error:
                self._error_reported = False
            if self._ingest.is_stopped or self._ingest.preview_error:
                self._report_error_if_needed()
                self.stop()
                return
            if self._ingest.upstream_error:
                self._report_error_if_needed()
                if self._should_stop_for_upstream_error():
                    self.stop()
                    return
            # 等待新数据或停止信号
            has_data = self._subscriber.wait_for_data(timeout=self._pump_interval_sec)
            if has_data:
                self.drain()

    def _should_stop_for_upstream_error(self) -> bool:
        if self._ingest.is_stopped or self._ingest.preview_error:
            return True
        if not self._ingest.upstream_error:
            return False
        return not self._ingest.is_lease_rotating()

    def _report_error_if_needed(self) -> None:
        if self._error_reported or self._stopped or self._on_error is None:
            return
        error = self._ingest.preview_error or self._ingest.upstream_error or self._ingest.stop_reason
        if not error:
            return
        self._error_reported = True
        try:
            self._on_error(error)
        except Exception as exc:
            _log.debug("shared preview error callback failed room=%s: %s", self._ingest.room_id, exc)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()
        self._ingest.detach_preview_subscriber(self._subscriber)
        thread = self._pump_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1)


class SharedRoomIngest:
    def __init__(
        self,
        room_id: str,
        url: str,
        headers: dict[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
        preview_queue_bytes: int = 8 * 1024 * 1024,
        preview_drop_policy: str = "drop_oldest",
        recording_queue_bytes: int = 2 * 1024 * 1024,
    ):
        self.room_id = room_id
        self.url = url
        self.headers = dict(headers or {})
        self.network_context = dict(network_context or {})
        self.preview_queue_bytes = max(1, int(preview_queue_bytes))
        self.preview_drop_policy = preview_drop_policy
        self.recording_queue_bytes = max(1, int(recording_queue_bytes))
        self.is_stopped = False
        self.stop_reason = ""
        self.preview_error = ""
        self.recording_error = ""
        self.upstream_error = ""
        self.recording_active = False
        self.recording_manifest_path = ""
        self.recording_media_start_mono = 0.0
        self.last_init_segment: bytes | None = None
        self.preview_dropped_bytes = 0
        self.preview_dropped_batches = 0
        self.recording_dropped_bytes = 0
        self.recording_dropped_batches = 0
        # Monotonic media-progress counters used by runtime health and the
        # real-platform acceptance runner.  They are deliberately cumulative
        # for the room session so a sink restart cannot hide a stalled source.
        self.upstream_bytes = 0
        self.preview_segment_count = 0
        self.preview_media_bytes = 0
        # 预览 sink stdin 实际写入字节数：区分「上游没喂进来」与「喂了但解不出」
        self.preview_input_bytes = 0
        # Preview decoder recovery telemetry. These counters are cumulative for
        # the room ingest so a sink restart remains visible to health checks.
        self.preview_stall_count = 0
        self.preview_recovery_count = 0
        self.preview_last_stall_mono = 0.0
        self.preview_last_recovery_mono = 0.0

        self._lock = threading.RLock()
        self._recording_failover_lock = threading.RLock()
        self._preview_condition = threading.Condition(self._lock)
        self._recording_condition = threading.Condition(self._lock)
        self._preview_subscribers: list[PreviewSubscriber] = []
        self._error_callbacks: list[Callable[[str, str], None]] = []
        self._preview_ts_queue: deque[bytes] = deque()
        self._preview_queued_bytes = 0
        self._recording_ts_queue: deque[bytes] = deque()
        self._recording_queued_bytes = 0
        self._recording_generation = 0
        self._recording_overflow_since = 0.0

        self._process: _FfmpegProcess | None = None
        # Every upstream process owns a generation.  Reader/watchdog threads
        # must verify it before dispatching bytes, otherwise a late chunk from
        # an expired lease can be written after a refreshed upstream starts.
        self._upstream_generation = 0
        self._recording_process: _FfmpegProcess | None = None
        self._preview_process: _FfmpegProcess | None = None
        self._recording_path = ""
        self._recording_segmented = False
        self._recording_segments_dir = ""
        self._recording_manifest_store: ManifestStore | None = None
        self._recording_manifest: RecordingManifest | None = None
        self._recording_original_path = ""
        self._recording_profile: ExportProfile | None = None
        self._recording_failover_attempted = False
        self._recording_failover_in_progress = False
        self._recording_failover_source_paths: list[str] = []
        self._recording_failover_current_path = ""
        self.recording_failover_count = 0
        self._last_command: list[str] = []
        self._last_recording_command: list[str] = []
        self._last_preview_command: list[str] = []
        self._last_error = ""

        self._preview_options: dict[str, Any] = {
            "width": 0,
            "height": 0,
            "use_nvenc": False,
            "video_bitrate": "",
            "crf_value": 0,
            "preview_pipe": "pipe:1",
        }
        self._preview_requested = False
        self._preview_parser = Fmp4SegmentParser()
        self._preview_has_init = False
        self._preview_has_media_segment = False
        self._upstream_thread: threading.Thread | None = None
        self._upstream_watch_thread: threading.Thread | None = None
        self._recording_watch_thread: threading.Thread | None = None
        self._recording_input_thread: threading.Thread | None = None
        self._preview_input_thread: threading.Thread | None = None
        self._preview_thread: threading.Thread | None = None
        self._preview_watch_thread: threading.Thread | None = None
        # _stderr_threads: clean up dead threads on stop() to prevent memory leak
        self._stderr_threads: list[threading.Thread] = []
        self._stderr_buffer: deque[str] = deque(maxlen=100)
        self._recording_stderr_buffer: deque[str] = deque(maxlen=100)
        self._preview_stderr_buffer: deque[str] = deque(maxlen=100)
        self._upstream_has_produced_data = False
        # Bytes read while preflighting a replacement upstream are handed to
        # the normal generation-checked reader instead of being discarded.
        self._upstream_prefetch: dict[int, bytes] = {}
        self._lease_manager: object | None = None
        self._bound_lease_id = ""
        self._signed_http_opened_at = 0.0
        self._pending_lease: dict[str, Any] | None = None

    @property
    def preview_subscribers(self) -> int:
        with self._lock:
            return len(self._preview_subscribers)

    @property
    def process_id(self) -> int | None:
        with self._lock:
            proc = self._process
        return getattr(proc, "pid", None) if proc is not None else None

    def upstream_is_live(self) -> bool:
        with self._lock:
            proc = self._process
        return proc is not None and self._poll(proc) is None

    def recording_sink_is_live(self) -> bool:
        with self._lock:
            proc = self._recording_process
            active = self.recording_active
        in_progress = self._recording_failover_in_progress
        return bool(in_progress or (active and proc is not None and self._poll(proc) is None))

    @property
    def recording_failover_in_progress(self) -> bool:
        with self._lock:
            return bool(self._recording_failover_in_progress)

    def preview_sink_is_live(self) -> bool:
        with self._lock:
            proc = self._preview_process
            subscribers = len(self._preview_subscribers)
        if subscribers <= 0:
            return False
        return proc is None or self._poll(proc) is None

    def mark_signed_http_opened(self, now: float | None = None) -> None:
        stamp = time.monotonic() if now is None else float(now)
        with self._lock:
            self._signed_http_opened_at = stamp

    def _http_session_ttl_and_lead(self) -> tuple[float, float]:
        context = dict(self.network_context or {})
        ttl = safe_float(context.get("http_session_ttl_sec") or 0.0)
        lead = safe_float(context.get("lease_rotate_lead_sec") or 0.0)
        if ttl <= 0 and "huya.com" in str(self.url or "").lower():
            from lsc.platforms.capabilities import get_platform_capabilities

            ttl = safe_float(get_platform_capabilities("huya").expected_ttl_seconds or 0.0)
        if ttl <= 0:
            return 0.0, 0.0
        if lead <= 0:
            lead = lease_rotate_lead_sec(ttl)
        return ttl, lead

    def needs_lease_prefetch(self, now: float | None = None) -> bool:
        with self._lock:
            if self._pending_lease is not None or self.is_stopped:
                return False
            opened_at = self._signed_http_opened_at
            error = self.upstream_error
        if opened_at <= 0 or error:
            return False
        ttl, lead = self._http_session_ttl_and_lead()
        if ttl <= 0:
            return False
        stamp = time.monotonic() if now is None else float(now)
        return stamp >= opened_at + max(0.0, ttl - lead)

    def stash_pending_lease(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
        lease_id: str = "",
        generation: int | None = None,
    ) -> None:
        pending = {
            "url": str(url or ""),
            "headers": dict(headers or {}),
            "network_context": dict(network_context or {}),
            "lease_id": str(lease_id or ""),
            "generation": generation,
        }
        with self._lock:
            self._pending_lease = pending

    def take_pending_lease(self) -> dict[str, Any] | None:
        with self._lock:
            pending = self._pending_lease
            self._pending_lease = None
        return pending

    def is_lease_rotating(self) -> bool:
        with self._lock:
            produced = self._upstream_has_produced_data
            text = str(self.upstream_error or "").lower()
        if not produced or not text:
            return False
        if "signed http remote eof after media" in text:
            return True
        if "remote eof before media" in text:
            return False
        return "code=0" in text.replace(" ", "") and "exited" in text

    @property
    def recording_process_id(self) -> int | None:
        with self._lock:
            proc = self._recording_process
        return getattr(proc, "pid", None) if proc is not None else None

    @property
    def preview_process_id(self) -> int | None:
        with self._lock:
            proc = self._preview_process
        return getattr(proc, "pid", None) if proc is not None else None

    @property
    def upstream_generation(self) -> int:
        with self._lock:
            return self._upstream_generation

    def bind_lease(self, manager: object, lease_id: str) -> None:
        self._lease_manager = manager
        self._bound_lease_id = str(lease_id or "")

    def _lease_is_consumed(self) -> bool:
        manager = self._lease_manager
        lease_id = self._bound_lease_id
        if manager is None or not lease_id:
            return False
        checker = getattr(manager, "is_consumed", None)
        return bool(callable(checker) and checker(lease_id))

    def _consume_bound_lease(self) -> None:
        manager = self._lease_manager
        lease_id = self._bound_lease_id
        if manager is None or not lease_id:
            return
        marker = getattr(manager, "mark_consumed", None)
        if callable(marker):
            marker(lease_id)

    @property
    def recording_size_bytes(self) -> int:
        """Return the current recording output size without trusting process state."""
        with self._lock:
            path = self._recording_path
            segments_dir = self._recording_segments_dir
            segmented = self._recording_segmented
            failover_sources = list(self._recording_failover_source_paths)
        if not path and not segments_dir and not failover_sources:
            return 0
        try:
            targets: list[Path] = []
            if path:
                targets.append(Path(path))
            targets.extend(Path(item) for item in failover_sources if item)
            # Segmented recording writes partial/final files into this
            # directory while the public target remains a compatibility path.
            if segmented and segments_dir:
                targets.append(Path(segments_dir))
            total = 0
            seen: set[str] = set()
            for target in targets:
                identity = str(target.resolve())
                if identity in seen:
                    continue
                seen.add(identity)
                if target.is_dir():
                    total += sum(
                        item.stat().st_size
                        for item in target.rglob("*")
                        if item.is_file()
                    )
                elif target.is_file():
                    total += target.stat().st_size
            return total
        except OSError:
            return 0

    @property
    def last_command(self) -> list[str]:
        with self._lock:
            return list(self._last_command)

    @property
    def last_upstream_command(self) -> list[str]:
        return self.last_command

    @property
    def last_recording_command(self) -> list[str]:
        with self._lock:
            return list(self._last_recording_command)

    @property
    def recording_last_command(self) -> list[str]:
        return self.last_recording_command

    @property
    def last_preview_command(self) -> list[str]:
        with self._lock:
            return list(self._last_preview_command)

    @property
    def preview_last_command(self) -> list[str]:
        return self.last_preview_command

    def configure_preview(
        self,
        width: int = 0,
        height: int = 0,
        use_nvenc: bool | None = None,
        video_bitrate: str = "",
        crf_value: int = 0,
        fps: int = 0,
    ) -> None:
        if use_nvenc is None:
            from lsc.core.services.mse_streamer import _check_nvenc
            use_nvenc = _check_nvenc()
        with self._lock:
            self._preview_options = {
                "width": width,
                "height": height,
                "use_nvenc": use_nvenc,
                "video_bitrate": video_bitrate,
                "crf_value": crf_value,
                "fps": fps,
                "preview_pipe": "pipe:1",
            }

    def add_error_callback(self, callback: Callable[[str, str], None]) -> None:
        """Register a non-blocking sink/upstream error observer."""
        with self._lock:
            if callback not in self._error_callbacks:
                self._error_callbacks.append(callback)

    def _notify_error(self, sink: str, error: str) -> None:
        with self._lock:
            callbacks = list(self._error_callbacks)
        for callback in callbacks:
            try:
                callback(sink, error)
            except Exception as exc:
                _log.debug(
                    "shared ingest error callback failed room=%s sink=%s: %s",
                    self.room_id,
                    sink,
                    exc,
                )

    def attach_preview_subscriber(self) -> PreviewSubscriber:
        subscriber = PreviewSubscriber(
            max_bytes=self.preview_queue_bytes,
            drop_policy=self.preview_drop_policy,
        )
        with self._lock:
            self._preview_subscribers.append(subscriber)
            first = len(self._preview_subscribers) == 1
            should_start = first and (
                self._preview_requested
                or self._process is not None
                or self._recording_process is not None
            )
            options = dict(self._preview_options)
        if should_start:
            result = self.start_preview(**options)
            if not preview_start_accepted(result):
                _log.warning("shared preview start failed room=%s: %s", self.room_id, result.error)
        return subscriber

    def detach_preview_subscriber(self, subscriber: PreviewSubscriber) -> None:
        with self._lock:
            if subscriber in self._preview_subscribers:
                self._preview_subscribers.remove(subscriber)
            last = not self._preview_subscribers
        if last:
            self.stop_preview_sink(reason="last preview subscriber detached")

    def publish_preview_segment(self, data: bytes, kind: str = "media") -> None:
        with self._lock:
            if kind == "init":
                self.last_init_segment = data
                self._preview_has_init = True
            elif kind == "media":
                self._preview_has_media_segment = True
            self.preview_segment_count += 1
            self.preview_media_bytes += len(data)
            subscribers = list(self._preview_subscribers)
        for subscriber in subscribers:
            subscriber.push(kind=kind, data=data)

    def handle_preview_error(self, error: str) -> None:
        with self._lock:
            proc = self._preview_process
        self._handle_preview_process_exit(proc, error) if proc is not None else self._set_preview_error(error)

    def _set_preview_error(self, error: str) -> None:
        with self._lock:
            self.preview_error = error
        self._notify_error("preview", error)
        self._stop_upstream_if_idle(reason=error)

    def handle_upstream_error(self, error: str, proc: Any | None = None) -> None:
        with self._lock:
            if proc is not None and self._process is not proc:
                return
            tail = self._stderr_tail(self._stderr_buffer)
            self.upstream_error = f"{error} | stderr: {tail}" if tail else error
            safe_error = self.upstream_error
        self._notify_error("upstream", safe_error)
        # An upstream failure is recoverable and must not tear down healthy
        # recording/preview sinks.  Invalidate only the failed upstream;
        # IngestSupervisor is the sole owner of the subsequent replacement.
        self._stop_upstream_process()
        self._stop_upstream_if_idle(reason=safe_error)

    def _get_stderr_tail(self, lines: int = 20) -> str:
        return self._stderr_tail(self._stderr_buffer, lines)

    @staticmethod
    def _stderr_tail(buffer: deque[str], lines: int = 20) -> str:
        return redact_text(" | ".join(list(buffer)[-lines:])) if buffer else ""

    def _ffmpeg_path(self) -> str:
        cfg = load_config()
        return cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"

    def build_upstream_command(self) -> list[str]:
        command = [
            self._ffmpeg_path(),
            "-y",
            "-loglevel", "warning",
            "-fflags", "+genpts",
            "-thread_queue_size", "1024",
        ]
        if _uses_signed_http_pipe(self.url, self.network_context):
            command += [
                "-probesize", "2000000",
                "-analyzeduration", "5000000",
                "-f", "flv",
                "-i", "pipe:0",
                "-map", "0:v:0",
                "-map", "0:a:0?",
                "-c:v", "copy",
                "-c:a", "aac",
                "-ac", "2",
                "-ar", "44100",
                "-b:a", "128k",
                "-f", "mpegts",
                "-mpegts_flags", "+resend_headers",
                "-pat_period", "0.1",
                "pipe:1",
            ]
            return command
        command += _network_input_args(self.url, self.network_context)
        if self.headers:
            command += headers_to_ffmpeg_input_args(self.headers)
        command += [
            "-protocol_whitelist",
            "file,http,https,tcp,tls,crypto",
        ]
        command += [
            "-i", self.url,
            "-map", "0:v",
            "-map", "0:a?",
            "-c", "copy",
            "-f", "mpegts",
            "-mpegts_flags", "+resend_headers",
            "-pat_period", "0.1",
            "pipe:1",
        ]
        return command

    @staticmethod
    def _mpegts_pipe_input_args() -> list[str]:
        # Live pipe muxers must start reading immediately. Default probesize
        # (5MB) plus +faststart will buffer the entire recording in memory
        # and never create an output file during the 15s startup probe.
        return [
            "-fflags", "+genpts+discardcorrupt",
            "-probesize", "1000000",
            "-analyzeduration", "2000000",
            "-thread_queue_size", "1024",
            "-f", "mpegts",
            "-i", "pipe:0",
        ]

    def build_recording_command(
        self,
        recording_path: str,
        profile: ExportProfile | None = None,
    ) -> list[str]:
        profile = profile or ExportProfile(codec="copy")
        filter_args = profile.ffmpeg_filter_args()
        if profile.is_copy and filter_args:
            # copy 无法叠加滤镜；优先 NVENC，避免默认 libx264 打满 CPU
            hw = preferred_hw_video_codec()
            effective_profile = replace(profile, codec=hw)
            _log.info(
                "shared ingest recording: copy+filter → reencode with %s",
                hw,
            )
        else:
            effective_profile = profile
        # AAC bitstream filter（2026-11-04 实机复现，与 capture.py 是同一个坑）
        # ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
        # 共享进样的录制 sink 消费的是上游转出来的 **MPEG-TS** 管道；TS 里的
        # AAC 是 ADTS 封装（每帧 7 字节头），而 MP4 容器要 ASC/raw。
        #
        # `-c:a copy` 时音频字节原样搬进 mp4 ⇒ FFmpeg 在 muxing 阶段报：
        #   `Malformed AAC bitstream detected: use the audio bitstream filter
        #    'aac_adtstoasc' to fix it`
        # 然后整个录制 sink 退出，编排层回落到独立录制：
        #   `shared ingest unavailable, falling back to regular recording`
        #
        # ⚠️ 这条路径**是生产默认**（`shared_ingest_enabled=true`），所以这个
        # 缺陷意味着「共享进样下录制永远起不来」。上一轮只修了 `capture.py`
        # （LEGACY 路径），漏了这里 —— 两处是各自独立的命令构造。
        #
        # 只在音频 copy 时加：重编码（`-c:a aac`）会自己写 ASC，加了也是空转。
        aac_bsf = ["-bsf:a", "aac_adtstoasc"] if effective_profile.is_copy else []
        return [
            self._ffmpeg_path(),
            "-y",
            "-loglevel", "warning",
            *self._mpegts_pipe_input_args(),
            "-map", "0:v",
            "-map", "0:a?",
            *effective_profile.ffmpeg_video_args(),
            *effective_profile.ffmpeg_audio_args(),
            *filter_args,
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            *aac_bsf,
            recording_path,
        ]

    def build_segmented_recording_command(
        self,
        segments_dir: str,
        profile: ExportProfile | None = None,
        *,
        segment_seconds: int = 60,
    ) -> list[str]:
        """Build a segment-muxer command consuming the shared TS pipe."""
        profile = profile or ExportProfile(codec="copy")
        filter_args = profile.ffmpeg_filter_args()
        if profile.is_copy and filter_args:
            effective_profile = replace(profile, codec=preferred_hw_video_codec())
        else:
            effective_profile = profile
        Path(segments_dir).mkdir(parents=True, exist_ok=True)
        pattern = str(Path(segments_dir) / "%06d.partial.mkv")
        return [
            self._ffmpeg_path(),
            "-y",
            "-loglevel", "warning",
            *self._mpegts_pipe_input_args(),
            "-map", "0:v",
            "-map", "0:a?",
            *effective_profile.ffmpeg_video_args(),
            *effective_profile.ffmpeg_audio_args(),
            *filter_args,
            "-f", "segment",
            "-segment_time", str(max(5, int(segment_seconds))),
            "-reset_timestamps", "1",
            "-segment_format", "matroska",
            pattern,
        ]

    def build_preview_command(
        self,
        width: int = 0,
        height: int = 0,
        use_nvenc: bool | None = None,
        video_bitrate: str = "",
        crf_value: int = 0,
        preview_pipe: str = "pipe:1",
    ) -> list[str]:
        cfg = load_config()
        if use_nvenc is None:
            from lsc.core.services.mse_streamer import _check_nvenc
            use_nvenc = _check_nvenc()
        effective_crf = crf_value or cfg.shared_ingest_preview_crf
        effective_preset = cfg.shared_ingest_preview_preset or "veryfast"
        # 注意：mpegts pipe 输入上不要加 -hwaccel cuda / scale_cuda。
        # 直播管道硬解极易失败，表现为预览进程秒退、mse_init 永远不就绪。
        # 与录制 sink 共用 _mpegts_pipe_input_args：+discardcorrupt 丢掉虎牙等
        # TS 坏包，避免 H.264 参考链断裂后 stdout 停滞、队列溢出。
        command = [
            self._ffmpeg_path(),
            "-y",
            "-loglevel", "warning",
            *self._mpegts_pipe_input_args(),
            "-map", "0:v",
            "-map", "0:a?",
        ]
        if width > 0 and height > 0:
            # force_divisible_by=2：force_original_aspect_ratio=decrease 按源 AR 反算
            # 输出，源与目标框 AR 不一致时会产出奇数（如 853x480），libx264+yuv420p
            # 要求偶数，否则预览进程秒退、mse_init 永远不就绪。
            command += [
                "-vf",
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2",
            ]
        if use_nvenc:
            bitrate = video_bitrate or "2500k"
            command += [
                "-c:v", "h264_nvenc",
                "-preset", "p4",
                "-tune", "ll",
                "-rc", "cbr",
                "-b:v", bitrate,
                "-maxrate", _scaled_kbitrate(bitrate, 12, 10),
                "-bufsize", _scaled_kbitrate(bitrate, 2),
            ]
        else:
            bitrate = video_bitrate or "1500k"
            command += [
                "-c:v", "libx264",
                "-preset", effective_preset,
                "-crf", str(effective_crf),
                # 多房间预览各自默认拉满线程会互相饿死 → 编码跟不上消费 →
                # 预览队列溢出丢 TS 包洞 → h264 参考链断裂永远解不出首帧
                # （2026-09-01 三房预览零产出实测）。预览不需要吞吐，封顶线程数。
                "-threads", "2",
                "-b:v", bitrate,
                "-maxrate", _scaled_kbitrate(bitrate, 4, 3),
                "-bufsize", _scaled_kbitrate(bitrate, 2),
            ]
        command += [
            "-pix_fmt", "yuv420p",
            "-g", "30",
            "-c:a", "aac",
            "-b:a", "128k",
            "-ar", "44100",
            "-ac", "2",
            "-shortest",
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration", "1000000",
            preview_pipe,
        ]
        return command

    def build_ffmpeg_command(
        self,
        recording_path: str,
        preview_pipe: str = "pipe:1",
        profile: ExportProfile | None = None,
    ) -> list[str]:
        del preview_pipe
        return self.build_recording_command(recording_path, profile)

    def build_preview_only_command(self, preview_pipe: str = "pipe:1", **kwargs: Any) -> list[str]:
        return self.build_preview_command(preview_pipe=preview_pipe, **kwargs)

    def start_recording_and_preview(
        self,
        recording_path: str,
        preview_pipe: str = "pipe:1",
        profile: ExportProfile | None = None,
        segmented: bool = False,
        segment_seconds: int = 60,
        platform_id: str = "",
        canonical_room_id: str = "",
        manifest_path: str = "",
    ) -> SharedIngestStartResult:
        del preview_pipe
        if (
            not any((segmented, manifest_path, platform_id, canonical_room_id))
            and segment_seconds == 60
        ):
            return self.start_recording(recording_path, profile=profile)
        return self.start_recording(
            recording_path,
            profile=profile,
            segmented=segmented,
            segment_seconds=segment_seconds,
            platform_id=platform_id,
            canonical_room_id=canonical_room_id,
            manifest_path=manifest_path,
        )

    def start_recording(
        self,
        recording_path: str,
        profile: ExportProfile | None = None,
        *,
        segmented: bool = False,
        segment_seconds: int = 60,
        platform_id: str = "",
        canonical_room_id: str = "",
        manifest_path: str = "",
        _hot_failover: bool = False,
    ) -> SharedIngestStartResult:
        with self._lock:
            if self._recording_process is not None and self.recording_active:
                return ingest_start_result(accepted=True, media_ready=True)
            if not _hot_failover:
                self._recording_original_path = recording_path
                self._recording_failover_attempted = False
                self._recording_failover_source_paths.clear()
                self._recording_failover_current_path = ""
                self._recording_stderr_buffer.clear()
                self.recording_media_start_mono = 0.0
            self._recording_profile = profile or ExportProfile(codec="copy")
            self.recording_error = ""
        startup_probe_path = recording_path
        manifest_store: ManifestStore | None = None
        manifest: RecordingManifest | None = None
        segments_dir = ""
        if segmented:
            target = Path(recording_path).resolve()
            session_dir = target.parent / (
                f"{target.stem}_session_{uuid.uuid4().hex[:10]}"
            )
            segments_path = session_dir / "segments"
            segments_path.mkdir(parents=True, exist_ok=False)
            manifest_store = ManifestStore(
                manifest_path or str(session_dir / "manifest.json")
            )
            manifest = RecordingManifest.create(
                room_session_id=self.room_id,
                platform_id=platform_id or "unknown",
                canonical_room_id=canonical_room_id,
            )
            manifest.add_segment("segments/000001.partial.mkv")
            manifest_store.save(manifest)
            segments_dir = str(segments_path)
            startup_probe_path = segments_dir
            command = self.build_segmented_recording_command(
                segments_dir,
                profile,
                segment_seconds=segment_seconds,
            )
        else:
            command = self.build_recording_command(recording_path, profile)
        try:
            proc = self._launch_process(command)
        except Exception as exc:
            if manifest is not None and manifest_store is not None:
                manifest.close(state="FAILED", unclean=True)
                manifest_store.save(manifest)
            return self._recording_start_failed(f"recording ffmpeg start failed: {exc}")
        return_code = self._poll(proc)
        if return_code is not None:
            self._terminate_process_object(proc)
            return self._recording_start_failed(
                f"recording ffmpeg exited immediately: code={return_code}"
            )

        with self._lock:
            self._recording_process = proc
            self._recording_path = recording_path
            self._recording_segmented = bool(segmented)
            self._recording_segments_dir = segments_dir
            self._recording_manifest_store = manifest_store
            self._recording_manifest = manifest
            self.recording_manifest_path = (
                str(manifest_store.path) if manifest_store is not None else ""
            )
            self._last_recording_command = list(command)
            self.recording_active = True
            self.is_stopped = False
            self.stop_reason = ""
            self._recording_generation += 1
            recording_generation = self._recording_generation
            if not _hot_failover:
                self._recording_ts_queue.clear()
                self._recording_queued_bytes = 0
            self._recording_overflow_since = 0.0
        self._start_stderr_reader(proc, self._recording_stderr_buffer, "recording")
        self._recording_input_thread = self._start_thread(
            self._write_recording_input_loop,
            (proc, recording_generation),
            f"shared-recording-input-{self.room_id}",
        )
        self._recording_watch_thread = self._start_thread(
            self._watch_recording_process_loop,
            (proc,),
            f"shared-recording-watch-{self.room_id}",
        )

        upstream_error = self._ensure_upstream_started()
        if upstream_error:
            self._stop_recording_process()
            return self._recording_start_failed(upstream_error)
        if not self._wait_for_startup_data(startup_probe_path):
            tail = self._stderr_tail(self._recording_stderr_buffer)
            upstream_tail = self._stderr_tail(self._stderr_buffer)
            existing = (self.recording_error or "").strip()
            # Prefer the upstream diagnostic. Live H264 often logs PPS/no-frame
            # while waiting for the next IDR; that is not the failure cause.
            upstream_kind = classify_failure(
                self.upstream_error or upstream_tail
            )
            if existing and "startup probe failed" not in existing.lower():
                error = existing
            elif (
                (self.upstream_error or upstream_tail)
                and upstream_kind is not FailureKind.UNKNOWN
            ):
                error = (
                    "录制启动失败：直播流连接异常 | upstream: "
                    f"{upstream_tail or self.upstream_error}"
                )
            elif not self._upstream_has_produced_data:
                error = "录制启动失败：直播流无数据返回"
                if upstream_tail:
                    error = f"{error} | upstream: {upstream_tail}"
            elif _is_h264_startup_noise(tail):
                error = "录制启动失败：直播流尚未出现可解码关键帧"
            else:
                error = "录制启动失败：录制文件未开始写入"
                if tail:
                    error = f"{error} | stderr: {tail}"
            self._stop_recording_process()
            self._stop_upstream_if_idle(reason=error)
            return self._recording_start_failed(error)

        if _hot_failover:
            with self._lock:
                self._recording_failover_current_path = recording_path
        _log.info(
            "shared recording started room=%s upstream_pid=%s recording_pid=%s%s",
            self.room_id,
            self.process_id,
            self.recording_process_id,
            " (hot failover)" if _hot_failover else "",
        )
        return ingest_start_result(accepted=True, media_ready=True)

    def _recording_start_failed(self, error: str) -> SharedIngestStartResult:
        with self._lock:
            self.recording_error = error
            self._last_error = error
            self.recording_active = False
        self._notify_error("recording", error)
        self._stop_upstream_if_idle(reason=error)
        return SharedIngestStartResult(ok=False, use_legacy_fallback=False, error=error)

    def start_preview(
        self,
        width: int = 0,
        height: int = 0,
        use_nvenc: bool | None = None,
        video_bitrate: str = "",
        crf_value: int = 0,
        fps: int = 0,
        preview_pipe: str = "pipe:1",
    ) -> SharedIngestStartResult:
        if use_nvenc is None:
            from lsc.core.services.mse_streamer import _check_nvenc
            use_nvenc = _check_nvenc()
        options = {
            "width": width,
            "height": height,
            "use_nvenc": use_nvenc,
            "video_bitrate": video_bitrate,
            "crf_value": crf_value,
            "preview_pipe": preview_pipe,
        }
        with self._lock:
            recovering = bool(self.preview_error)
            self._preview_options = options
            self._preview_requested = True
            if not self._preview_subscribers:
                return ingest_start_result(accepted=True)
            if self._preview_process is not None and self._poll(self._preview_process) is None:
                return ingest_start_result(
                    accepted=True,
                    media_ready=bool(self._preview_has_init and self._preview_has_media_segment),
                )
            self.preview_error = ""
            if recovering:
                self.preview_recovery_count += 1
                self.preview_last_recovery_mono = time.monotonic()
        command = self.build_preview_command(**cast(Any, options))
        try:
            proc = self._launch_process(command)
        except Exception as exc:
            return self._preview_start_failed(f"preview ffmpeg start failed: {exc}")
        return_code = self._poll(proc)
        if return_code is not None:
            self._terminate_process_object(proc)
            return self._preview_start_failed(f"preview ffmpeg exited immediately: code={return_code}")

        with self._preview_condition:
            self._preview_process = proc
            self._last_preview_command = list(command)
            self._preview_parser = Fmp4SegmentParser()
            self.last_init_segment = None
            self._preview_has_init = False
            self._preview_has_media_segment = False
            self._preview_ts_queue.clear()
            self._preview_queued_bytes = 0
            self.preview_input_bytes = 0
            self.is_stopped = False
            self.stop_reason = ""
        self._start_stderr_reader(proc, self._preview_stderr_buffer, "preview")
        self._preview_thread = self._start_thread(
            self._read_preview_stdout_loop,
            (proc,),
            f"shared-preview-output-{self.room_id}",
        )
        self._preview_input_thread = self._start_thread(
            self._write_preview_input_loop,
            (proc,),
            f"shared-preview-input-{self.room_id}",
        )
        self._preview_watch_thread = self._start_thread(
            self._watch_preview_process_loop,
            (proc,),
            f"shared-preview-watch-{self.room_id}",
        )

        upstream_error = self._ensure_upstream_started()
        if upstream_error:
            self._stop_preview_process()
            return self._preview_start_failed(upstream_error)
        return_code = self._poll(proc)
        if return_code is not None:
            error = f"preview ffmpeg exited immediately: code={return_code}"
            self._handle_preview_process_exit(proc, error)
            return SharedIngestStartResult(ok=False, use_legacy_fallback=False, error=error)

        _log.info(
            "shared preview started room=%s upstream_pid=%s preview_pid=%s",
            self.room_id,
            self.process_id,
            self.preview_process_id,
        )
        return ingest_start_result(accepted=True)

    def _preview_start_failed(self, error: str) -> SharedIngestStartResult:
        with self._lock:
            self.preview_error = error
            self._last_error = error
        self._notify_error("preview", error)
        self._stop_upstream_if_idle(reason=error)
        return SharedIngestStartResult(ok=False, use_legacy_fallback=False, error=error)

    def start_preview_only(self, preview_pipe: str = "pipe:1") -> SharedIngestStartResult:
        return self.start_preview(preview_pipe=preview_pipe)

    def _start_preview_only_ffmpeg(self, preview_pipe: str = "pipe:1") -> bool:
        return self.start_preview(preview_pipe=preview_pipe).accepted

    def _ensure_upstream_started(self) -> str:
        with self._lock:
            current = self._process
        if current is not None:
            return_code = self._poll(current)
            if return_code is None:
                return ""
            error = f"shared ingest upstream ffmpeg exited: code={return_code}"
            self.handle_upstream_error(error, current)
            return error

        if self._lease_is_consumed():
            return "signed lease already consumed"
        command = self.build_upstream_command()
        self._consume_bound_lease()
        try:
            proc = self._launch_process(command)
        except Exception as exc:
            return f"upstream ffmpeg start failed: {exc}"
        return_code = self._poll(proc)
        if return_code is not None:
            self._terminate_process_object(proc)
            return f"upstream ffmpeg exited immediately: code={return_code}"

        with self._lock:
            self._process = proc
            self._upstream_generation += 1
            generation = self._upstream_generation
            self._last_command = list(command)
            self.upstream_error = ""
            self.is_stopped = False
            self.stop_reason = ""
            self._signed_http_opened_at = 0.0
        self._upstream_has_produced_data = False
        self._start_stderr_reader(proc, self._stderr_buffer, "upstream")
        self._upstream_thread = self._start_thread(
            self._read_upstream_stdout_loop,
            (proc, generation),
            f"shared-upstream-output-{self.room_id}",
        )
        self._upstream_watch_thread = self._start_thread(
            self._watch_upstream_process_loop,
            (proc, generation),
            f"shared-upstream-watch-{self.room_id}",
        )
        if _uses_signed_http_pipe(self.url, self.network_context):
            self._start_thread(
                self._feed_signed_http_loop,
                (proc, generation),
                f"shared-upstream-http-{self.room_id}",
            )
        return ""

    def replace_upstream(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
        preflight: bool = False,
    ) -> str:
        """Switch the remote source while retaining both downstream sinks.

        The old reader is invalidated before its process is terminated.  A
        new upstream is started only when at least one sink is still active;
        existing recording/preview FFmpeg processes continue consuming the
        new TS stream through their existing pipes.
        """
        with self._lock:
            old_process = self._process
            has_sink = bool(
                self.recording_active
                or self._preview_process is not None
                or self._preview_subscribers
            )
        if not has_sink:
            with self._lock:
                self.url = str(url or "")
                self.headers = dict(headers or {})
                self.network_context = dict(network_context or {})
            self._stop_upstream_process()
            return ""

        use_preflight = (
            preflight
            and old_process is not None
            and not _uses_signed_http_pipe(str(url or ""), network_context)
        )
        if use_preflight:
            candidate, prefetched, error = self._preflight_upstream(
                url,
                headers=headers,
                network_context=network_context,
            )
            if error:
                return error
            # _preflight_upstream 当前契约保证 error=="" 时 candidate 非 None，
            # 但运行时校验不得用 assert（-O 模式下会被移除，之后 None 会传导到
            # _start_stderr_reader(None) 才崩，2026-09-24 修复：§11.4-2）。
            if candidate is None:
                self.recording_error = "replace_upstream preflight returned no process"
                _log.error("room=%s %s", self.room_id, self.recording_error)
                return self.recording_error
            with self._lock:
                self.url = str(url or "")
                self.headers = dict(headers or {})
                self.network_context = dict(network_context or {})
                self._process = candidate
                self._upstream_generation += 1
                generation = self._upstream_generation
                self._last_command = self.build_upstream_command()
                self.upstream_error = ""
                self.is_stopped = False
                self.stop_reason = ""
                self._upstream_has_produced_data = False
                if prefetched:
                    self._upstream_prefetch[id(candidate)] = prefetched
            self._start_stderr_reader(candidate, self._stderr_buffer, "upstream")
            self._upstream_thread = self._start_thread(
                self._read_upstream_stdout_loop,
                (candidate, generation),
                f"shared-upstream-output-{self.room_id}",
            )
            self._upstream_watch_thread = self._start_thread(
                self._watch_upstream_process_loop,
                (candidate, generation),
                f"shared-upstream-watch-{self.room_id}",
            )
            self._terminate_process_object(old_process)
            return ""

        with self._lock:
            self.url = str(url or "")
            self.headers = dict(headers or {})
            self.network_context = dict(network_context or {})
        self._stop_upstream_process()
        return self._ensure_upstream_started()

    def _preflight_upstream(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> tuple[_FfmpegProcess | None, bytes, str]:
        """Start a candidate upstream and require a valid MPEG-TS packet."""
        if self._lease_is_consumed():
            return None, b"", "signed lease already consumed"
        with self._lock:
            old_url, old_headers, old_context = self.url, self.headers, self.network_context
            self.url = str(url or "")
            self.headers = dict(headers or {})
            self.network_context = dict(network_context or {})
            try:
                command = self.build_upstream_command()
            finally:
                self.url, self.headers, self.network_context = old_url, old_headers, old_context
        self._consume_bound_lease()
        try:
            candidate = self._launch_process(command)
        except Exception as exc:
            return None, b"", f"upstream preflight start failed: {redact_text(exc)}"
        return_code = self._poll(candidate)
        if return_code is not None:
            self._terminate_process_object(candidate)
            return None, b"", f"upstream preflight exited immediately: code={return_code}"

        self._start_stderr_reader(candidate, self._stderr_buffer, "preflight")
        stdout = getattr(candidate, "stdout", None)
        if stdout is None:
            self._terminate_process_object(candidate)
            return None, b"", "upstream preflight stdout unavailable"

        result: dict[str, bytes] = {}
        done = threading.Event()

        def _read_first_chunk() -> None:
            buffered = bytearray()
            deadline = time.monotonic() + 8.0
            try:
                while time.monotonic() < deadline:
                    chunk = stdout.read(65536)
                    if chunk:
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8", errors="ignore")
                        buffered.extend(chunk)
                        if self._contains_ts_packet(buffered):
                            result["data"] = bytes(buffered)
                            return
                    elif self._poll(candidate) is not None:
                        return
                    time.sleep(0.02)
            except (OSError, ValueError):
                return
            finally:
                done.set()

        reader = threading.Thread(
            target=_read_first_chunk,
            name=f"shared-upstream-preflight-{self.room_id}",
            daemon=True,
        )
        reader.start()
        done.wait(timeout=8.5)
        if "data" not in result:
            self._terminate_process_object(candidate)
            reader.join(timeout=1)
            return None, b"", "upstream preflight did not produce a valid media packet"
        reader.join(timeout=1)
        return candidate, result["data"], ""

    @staticmethod
    def _contains_ts_packet(data: bytes | bytearray) -> bool:
        raw = bytes(data)
        return any(raw[offset] == 0x47 for offset in range(max(0, len(raw) - TS_PACKET_SIZE + 1)))

    def _launch_process(self, command: list[str]) -> _FfmpegProcess:
        from lsc.utils.process_launcher import set_stream_nonblocking
        ffmpeg_path = command[0]
        env, creation_flags, cwd = prepare_launch(ffmpeg_path)
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": env,
        }
        if creation_flags:
            popen_kwargs["creationflags"] = creation_flags
        if cwd:
            popen_kwargs["cwd"] = cwd
        # 全局派生闸（CLAUDE.md §7.4）：**只闸启动瞬间**，`with` 退出即归还名额，
        # 不做存活记账 ⇒ 不可能出现"某处忘了注销、后来全部起不来"。
        # 超时取 6s：必须明显小于 `orchestrator.call` 的 10s 默认预算，否则上游恢复
        # 若在编排线程上触发就会把整条 call 通道一起拖超时。
        # ⚠️ **fail_open=True**：这里是**录制进样的重启/换线路径**，按闸自己的规矩
        # "启动失败 = 用户丢一整场数据"的路径只能削峰不能否决 —— 拿不到名额时
        # 照样起流并留 WARNING + 计数。现场见过硬拒后落成
        # `upstream ffmpeg start failed` + `failure=TIMESTAMP_DISCONTINUITY`，
        # 代价是丢一段录制，比多等一个名额贵得多。
        with spawn_slot(f"shared_ingest:{self.room_id}", timeout_sec=6.0, fail_open=True):
            proc = subprocess.Popen(command, **popen_kwargs)  # noqa: S603
        # 中央派生账（CLAUDE.md §7.4）：Popen 后立即登记长生命周期进程。
        # 生产 shared_ingest_enabled=True 下 12 房 ×（上游+录制 sink+预览 sink）
        # 是 FFmpeg 主体，不记账 ⇒ budget_snapshot 对生产失明、
        # MAX_LIVE_CHILDREN 软上限成死代码。注销在 _terminate_process_object
        # （所有退出路径的唯一漏斗）。
        note_child(proc, "shared_ingest")
        set_stream_nonblocking(proc.stdin)
        return proc

    @staticmethod
    def _start_thread(
        target: Callable[..., Any],
        args: tuple[Any, ...],
        name: str,
    ) -> threading.Thread:
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        thread.start()
        return thread

    def _start_stderr_reader(self, proc: _FfmpegProcess, buffer: deque[str], label: str) -> None:
        thread = self._start_thread(
            self._read_stderr_loop,
            (proc, buffer),
            f"shared-{label}-stderr-{self.room_id}",
        )
        with self._lock:
            # 先清理已结束的 stderr 线程，防止长时间运行时列表无限增长
            self._stderr_threads = [t for t in self._stderr_threads if t.is_alive()]
            self._stderr_threads.append(thread)

    def _read_stderr_loop(self, proc: _FfmpegProcess, buffer: deque[str] | None = None) -> None:
        stderr = getattr(proc, "stderr", None)
        if stderr is None:
            return
        target = buffer if buffer is not None else self._stderr_buffer
        try:
            while True:
                line = stderr.readline()
                if not line:
                    return
                if isinstance(line, bytes):
                    line = line.decode("utf-8", errors="replace")
                target.append(line.rstrip("\r\n"))
        except (OSError, ValueError):
            return
        except Exception as exc:
            # 非预期异常升级为 warning：stderr 读取线程退出后管道可能写满阻塞 FFmpeg
            _log.warning("shared stderr reader error room=%s: %s", self.room_id, redact_text(exc))

    def _read_upstream_stdout_loop(
        self,
        proc: _FfmpegProcess,
        generation: int | None = None,
    ) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            self.handle_upstream_error("shared ingest upstream stdout unavailable", proc)
            return
        with self._lock:
            prefetched = self._upstream_prefetch.pop(id(proc), b"")
        pending = bytearray(prefetched)
        try:
            while True:
                chunk = stdout.read(65536)
                if not chunk:
                    return_code = self._poll(proc)
                    if return_code is not None:
                        self.handle_upstream_error(
                            f"shared ingest upstream ffmpeg exited: code={return_code}",
                            proc,
                        )
                    return
                with self._lock:
                    if self._process is not proc or (
                        generation is not None and self._upstream_generation != generation
                    ):
                        return
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="ignore")
                with self._lock:
                    if self._process is not proc or (
                        generation is not None and self._upstream_generation != generation
                    ):
                        return
                    self.upstream_bytes += len(chunk)
                pending.extend(chunk)
                complete_size = len(pending) // TS_PACKET_SIZE * TS_PACKET_SIZE
                if complete_size:
                    batch = bytes(pending[:complete_size])
                    del pending[:complete_size]
                    self._dispatch_ts_batch(batch, proc=proc, generation=generation)
        except (OSError, ValueError) as exc:
            with self._lock:
                current = self._process is proc
            if current:
                self.handle_upstream_error(f"shared ingest upstream read failed: {exc}", proc)

    def _dispatch_ts_batch(
        self,
        batch: bytes,
        *,
        proc: _FfmpegProcess | None = None,
        generation: int | None = None,
    ) -> None:
        with self._lock:
            if proc is not None and self._process is not proc:
                return
            if generation is not None and self._upstream_generation != generation:
                return
            if not self._upstream_has_produced_data:
                self._upstream_has_produced_data = True
        with self._lock:
            recording = self._recording_process if self.recording_active else None
        if recording is not None:
            self._enqueue_recording_ts(batch)
        self._enqueue_preview_ts(batch)

    def _signed_http_timeout_sec(self, network_context: Mapping[str, object] | None = None) -> float:
        context = dict(network_context or self.network_context or {})
        return max(5.0, safe_float(context.get("read_timeout_sec") or 15.0, 15.0))

    def _signed_http_proxy(self, network_context: Mapping[str, object] | None = None) -> str:
        context = dict(network_context or self.network_context or {})
        return str(
            context.get("proxy_url")
            or context.get("http_proxy")
            or context.get("https_proxy")
            or ""
        ).strip()

    def _feed_signed_http_loop(
        self,
        proc: _FfmpegProcess,
        generation: int | None,
        url: str | None = None,
        headers: Mapping[str, str] | None = None,
        network_context: Mapping[str, object] | None = None,
    ) -> None:
        source = str(url if url is not None else self.url)
        hdrs = dict(headers if headers is not None else self.headers)
        context = dict(network_context if network_context is not None else self.network_context)
        response = None
        try:
            response = open_http_stream(
                source,
                headers=hdrs,
                timeout=self._signed_http_timeout_sec(context),
                proxy_url=self._signed_http_proxy(context),
            )
            _log.info(
                "signed http ingest opened room=%s status=%s length=%s range=%s",
                self.room_id,
                getattr(response, "status", None),
                response.headers.get("Content-Length"),
                response.headers.get("Content-Range"),
            )
            self.mark_signed_http_opened()
            received_any = False
            while True:
                with self._lock:
                    if self._process is not proc:
                        return
                    if generation is not None and self._upstream_generation != generation:
                        return
                chunk = response.read(64 * 1024)
                if not chunk:
                    if received_any:
                        _log.info(
                            "signed http remote EOF after media room=%s",
                            self.room_id,
                        )
                        self.handle_upstream_error(
                            "signed http remote EOF after media",
                            proc,
                        )
                    else:
                        self.handle_upstream_error(
                            "signed http remote EOF before media",
                            proc,
                        )
                    return
                received_any = True
                if not self._upstream_has_produced_data:
                    self._upstream_has_produced_data = True
                self._write_all(proc, chunk)
        except HTTPError as exc:
            self.handle_upstream_error(
                f"HTTP error {exc.code} {exc.reason or 'Forbidden'}",
                proc,
            )
        except (URLError, OSError, TimeoutError, ValueError) as exc:
            self.handle_upstream_error(
                f"signed http ingest failed: {redact_text(exc)}",
                proc,
            )
        except Exception as exc:
            _log.error("signed http ingest crashed: %s", redact_text(exc), exc_info=True)
            self.handle_upstream_error(
                f"signed http ingest failed: {redact_text(exc)}",
                proc,
            )
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception as exc:
                    _log.debug("signed http response close failed: %s", redact_text(exc))
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.close()
                except Exception as exc:
                    _log.debug("signed http stdin close failed: %s", redact_text(exc))

    @staticmethod
    def _write_all(proc: _FfmpegProcess, data: bytes) -> None:
        """把 ``data`` 完整写入 sink 的 stdin；POSIX 非阻塞语义下也必须逐字节精确。

        **两条不变式**（BUG-02，2026-11-03）：

        1. 写进去的字节数必须**恰好**等于 ``len(data)``。``BufferedWriter.write()``
           抛 ``BlockingIOError`` 时**可能已经消费了一部分数据**，已写字节数记录在
           ``exc.characters_written``。旧实现忽略它、下一轮从旧 ``offset`` 重写，
           于是下游 ffmpeg 收到重复的 TS 包 → ``timestamp discontinuity`` →
           预览约 90s 崩溃（POSIX 实测）。
        2. ``flush()`` 在非阻塞管道上同样可能 EAGAIN。旧实现把它放在循环外裸调，
           异常直接冒泡成「写入失败」，同样误杀健康的 sink。

        语义分工：``written is None`` 表示**本轮没有进展**（合法重试），
        ``written <= 0`` 表示流已关闭（应立即失败）——两者不可混为一谈。
        """
        stream = getattr(proc, "stdin", None)
        if stream is None:
            raise OSError("stdin unavailable")
        view = memoryview(data)
        offset = 0
        deadline = time.monotonic() + _WRITE_TIMEOUT_SEC
        while offset < len(view):
            if time.monotonic() > deadline:
                raise TimeoutError(f"stdin write timed out after {_WRITE_TIMEOUT_SEC}s")
            try:
                written = stream.write(view[offset:])
            except BlockingIOError as exc:
                # 关键：部分写入必须计入 offset，否则重发已写过的字节。
                offset += int(getattr(exc, "characters_written", 0) or 0)
                # POSIX：stdin 已设 O_NONBLOCK（_launch_process）。管道瞬时背压
                # 属正常现象，让出 CPU 后重试——旧实现把异常抛给
                # _write_recording_input_loop，会误杀健康的录制 sink。
                time.sleep(_WRITE_RETRY_INTERVAL_SEC)
                continue
            if written is None:
                # 非阻塞流 would-block：本轮无进展，重试直至 deadline。
                # 旧实现把它当「全部写完」会静默丢掉剩余数据。
                time.sleep(_WRITE_RETRY_INTERVAL_SEC)
                continue
            if written <= 0:
                raise OSError("stdin write returned no progress")
            offset += written
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"stdin flush timed out after {_WRITE_TIMEOUT_SEC}s")
            try:
                stream.flush()
                break
            except BlockingIOError:
                time.sleep(_WRITE_RETRY_INTERVAL_SEC)
        # 注：deadline 保护在 POSIX（非阻塞写）上生效；Windows 的 stdin 为
        # 阻塞写，单次 write 可超过 deadline，依赖下游
        # _RECORDING_OVERFLOW_SEC 队列溢出强杀兜底（见 CLAUDE.md §11.2）。

    def _enqueue_preview_ts(self, batch: bytes) -> None:
        with self._preview_condition:
            if self._preview_process is None or not self._preview_subscribers:
                return
            batch_size = len(batch)
            if batch_size > self.preview_queue_bytes:
                self._record_preview_drop(batch_size)
                return
            if (
                self.preview_drop_policy == "drop_newest"
                and self._preview_queued_bytes + batch_size > self.preview_queue_bytes
            ):
                self._record_preview_drop(batch_size)
                return
            while (
                self._preview_ts_queue
                and self._preview_queued_bytes + batch_size > self.preview_queue_bytes
            ):
                dropped = self._preview_ts_queue.popleft()
                self._preview_queued_bytes -= len(dropped)
                self._record_preview_drop(len(dropped))
            if self._preview_queued_bytes + batch_size > self.preview_queue_bytes:
                self._record_preview_drop(batch_size)
                return
            self._preview_ts_queue.append(batch)
            self._preview_queued_bytes += batch_size
            self._preview_condition.notify()

    def _record_preview_drop(self, size: int) -> None:
        self.preview_dropped_bytes += size
        self.preview_dropped_batches += 1

    def _enqueue_recording_ts(self, batch: bytes) -> None:
        overflow_proc = None
        with self._recording_condition:
            if (
                self._recording_process is None
                or (not self.recording_active and not self._recording_failover_in_progress)
            ):
                return
            batch_size = len(batch)
            if batch_size > self.recording_queue_bytes:
                self._record_recording_drop(batch_size)
            else:
                while (
                    self._recording_ts_queue
                    and self._recording_queued_bytes + batch_size > self.recording_queue_bytes
                ):
                    old = self._recording_ts_queue.popleft()
                    self._recording_queued_bytes -= len(old)
                    self._record_recording_drop(len(old))
                if self._recording_queued_bytes + batch_size > self.recording_queue_bytes:
                    self._record_recording_drop(batch_size)
                else:
                    self._recording_ts_queue.append(batch)
                    self._recording_queued_bytes += batch_size
                    self._recording_overflow_since = 0.0
                    self._recording_condition.notify()
                    return
            now = time.monotonic()
            if self._recording_overflow_since <= 0:
                self._recording_overflow_since = now
            elif now - self._recording_overflow_since >= _RECORDING_OVERFLOW_SEC:
                overflow_proc = self._recording_process
        if overflow_proc is not None:
            self._handle_recording_process_exit(
                overflow_proc,
                "RECORDING_SINK_FAILURE: recording stdin queue overflow",
            )

    def _record_recording_drop(self, size: int) -> None:
        self.recording_dropped_bytes += size
        self.recording_dropped_batches += 1

    def _write_recording_input_loop(self, proc: _FfmpegProcess, generation: int) -> None:
        while True:
            with self._recording_condition:
                while (
                    self._recording_process is proc
                    and self._recording_generation == generation
                    and not self._recording_ts_queue
                ):
                    self._recording_condition.wait()
                if (
                    self._recording_process is not proc
                    or self._recording_generation != generation
                ):
                    return
                batch = self._recording_ts_queue.popleft()
                self._recording_queued_bytes -= len(batch)
            try:
                self._write_all(proc, batch)
            except Exception as extra:
                self._handle_recording_process_exit(
                    proc,
                    f"recording ffmpeg input failed: {extra}",
                )
                return

    def _write_preview_input_loop(self, proc: _FfmpegProcess) -> None:
        while True:
            with self._preview_condition:
                while self._preview_process is proc and not self._preview_ts_queue:
                    self._preview_condition.wait()
                if self._preview_process is not proc:
                    return
                batch = self._preview_ts_queue.popleft()
                self._preview_queued_bytes -= len(batch)
            try:
                self._write_all(proc, batch)
                self.preview_input_bytes += len(batch)
            except Exception as exc:
                self._handle_preview_process_exit(proc, f"preview ffmpeg input failed: {exc}")
                return

    @property
    def preview_media_ready(self) -> bool:
        """预览 sink 是否已实际产出 init+media；重连就绪判定必须以此为准。"""
        return bool(self._preview_has_init and self._preview_has_media_segment)

    def _read_preview_stdout_loop(self, proc: _FfmpegProcess) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            self._handle_preview_process_exit(proc, "preview ffmpeg stdout unavailable")
            return
        last_data_time = [time.monotonic()]
        stop_watchdog = threading.Event()

        def _stdout_stall_watchdog() -> None:
            while not stop_watchdog.wait(1.0):
                with self._lock:
                    if self._preview_process is not proc:
                        return
                if self._poll(proc) is not None:
                    return
                if time.monotonic() - last_data_time[0] > _PREVIEW_STDOUT_STALL_SEC:
                    with self._preview_condition:
                        dropped_bytes = self.preview_dropped_bytes
                        dropped_batches = self.preview_dropped_batches
                        queued_batches = len(self._preview_ts_queue)
                        self.preview_stall_count += 1
                        self.preview_last_stall_mono = time.monotonic()
                        stall_count = self.preview_stall_count
                    # 停滞诊断必须一次带全：stderr 尾部定位解码故障（TS 丢包洞/
                    # 时间戳断裂），dropped/queued 判定是否队列溢出抠流，
                    # media_bytes 区分「从未产出」与「中途停滞」。
                    _log.error(
                        "shared preview stdout stalled (%ds) room=%s "
                        "media_bytes=%d segments=%d dropped=%dB/%d queued=%d "
                        "upstream_bytes=%d stall_count=%d stderr=%s",
                        _PREVIEW_STDOUT_STALL_SEC,
                        self.room_id,
                        self.preview_media_bytes,
                        self.preview_segment_count,
                        dropped_bytes,
                        dropped_batches,
                        queued_batches,
                        self.upstream_bytes,
                        stall_count,
                        self._stderr_tail(self._preview_stderr_buffer) or "<empty>",
                    )
                    # 树杀失败时尝试 terminate + 关闭 stdin 作为备用方案
                    try:
                        kill_process_tree(proc)
                    except Exception as exc:
                        _log.warning(
                            "shared preview stall kill failed room=%s: %s, trying terminate",
                            self.room_id, exc,
                        )
                        try:
                            proc.terminate()
                        except Exception as exc:
                            # 树杀已失败、terminate 是最后手段：它的失败意味着
                            # 进程可能残留，必须留痕（§11.4）。
                            _log.debug(
                                "shared preview stall terminate failed room=%s: %s",
                                self.room_id, exc,
                            )
                    try:
                        if proc.stdin:
                            proc.stdin.close()
                    except Exception as exc:
                        _log.debug(
                            "shared preview stall stdin close failed room=%s: %s",
                            self.room_id, exc,
                        )
                    try:
                        if proc.stdout:
                            proc.stdout.close()
                    except Exception as exc:
                        _log.debug(
                            "shared preview stall stdout close failed: %s", exc,
                        )
                    return

        watchdog = threading.Thread(target=_stdout_stall_watchdog, daemon=True)
        watchdog.start()
        try:
            while True:
                chunk = stdout.read(65536)
                if not chunk:
                    return_code = self._poll(proc)
                    if return_code is not None:
                        self._handle_preview_process_exit(
                            proc,
                            f"preview ffmpeg exited: code={return_code}",
                        )
                    return
                last_data_time[0] = time.monotonic()
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="ignore")
                for segment in self._preview_parser.feed(chunk):
                    self.publish_preview_segment(segment.data, kind=segment.kind)
        except (OSError, ValueError) as exc:
            with self._lock:
                current = self._preview_process is proc
            if current:
                self._handle_preview_process_exit(proc, f"preview ffmpeg read failed: {exc}")
        finally:
            stop_watchdog.set()
            if watchdog.is_alive() and watchdog is not threading.current_thread():
                watchdog.join(timeout=2)

    def _watch_upstream_process_loop(
        self,
        proc: _FfmpegProcess,
        generation: int | None = None,
    ) -> None:
        while True:
            with self._lock:
                if self._process is not proc or (
                    generation is not None and self._upstream_generation != generation
                ):
                    return
            return_code = self._poll(proc)
            if return_code is not None:
                self.handle_upstream_error(
                    f"shared ingest upstream ffmpeg exited: code={return_code}",
                    proc,
                )
                return
            time.sleep(0.25)

    def _watch_recording_process_loop(self, proc: _FfmpegProcess) -> None:
        while True:
            with self._lock:
                if self._recording_process is not proc:
                    return
            return_code = self._poll(proc)
            if return_code is not None:
                self._handle_recording_process_exit(
                    proc,
                    f"recording ffmpeg exited: code={return_code}",
                )
                return
            time.sleep(0.25)

    def _watch_preview_process_loop(self, proc: _FfmpegProcess) -> None:
        while True:
            with self._lock:
                if self._preview_process is not proc:
                    return
            return_code = self._poll(proc)
            if return_code is not None:
                self._handle_preview_process_exit(
                    proc,
                    f"preview ffmpeg exited: code={return_code}",
                )
                return
            time.sleep(0.25)

    def _handle_recording_process_exit(self, proc: _FfmpegProcess, error: str) -> None:
        # A concurrent user stop owns the failover lock. If it won the race,
        # it has already cleared/terminated this sink and no failure callback
        # should be emitted. Never wait here: stop joins the watcher thread.
        if not self._recording_failover_lock.acquire(blocking=False):
            # 持锁方通常是 stop_recording_sink 的 hot-failover 合并（最长
            # 1800s）。丢掉回调是正确的，但必须留痕——否则合并窗口内的 sink
            # 死亡在后端零证据（2026-09-24 审查修复）。
            _log.warning(
                "recording exit callback skipped room=%s: "
                "failover lock held by concurrent stop",
                self.room_id,
            )
            return
        try:
            self._handle_recording_process_exit_locked(proc, error)
        finally:
            self._recording_failover_lock.release()

    def _handle_recording_process_exit_locked(
        self, proc: _FfmpegProcess, error: str
    ) -> None:
        failover = False
        with self._recording_condition:
            if self._recording_process is not proc:
                return
            tail = self._stderr_tail(self._recording_stderr_buffer)
            full_error = f"{error} | stderr: {tail}" if tail else error
            active_profile = self._recording_profile
            active_codec = str(getattr(active_profile, "codec", "") or "").lower()
            can_failover = (
                not self._recording_failover_attempted
                and not self._recording_segmented
                and active_codec in {"h264_nvenc", "hevc_nvenc"}
                and bool(self._recording_original_path)
                and self._is_nvenc_lock_failure(full_error)
                and os.path.isfile(self._recording_path or "")
            )
            if can_failover:
                # Keep the ingest and preview alive. Only the failed encoder
                # sink is replaced; the orchestrator must not see a recording stop.
                self._recording_failover_attempted = True
                self._recording_failover_in_progress = True
                self.recording_error = ""
                self._recording_failover_source_paths = [
                    os.path.abspath(self._recording_path)
                ]
                self._recording_process = None
                self.recording_active = False
                self._recording_generation += 1
                # Keep TS bytes captured while the replacement encoder starts;
                # the hot-failover writer drains this queue without clearing it.
                self._recording_condition.notify_all()
                failover = True
            else:
                self.recording_error = full_error
                self._recording_process = None
                self.recording_active = False
                self._recording_generation += 1
                self._recording_ts_queue.clear()
                self._recording_queued_bytes = 0
                self._recording_condition.notify_all()
            segmented = self._recording_segmented
            manifest_store = self._recording_manifest_store
            segments_dir = self._recording_segments_dir
            failover_attempted = self._recording_failover_attempted

        self._terminate_process_object(proc)
        if failover and self._start_nvenc_hot_failover(full_error):
            return
        if failover:
            full_error = self.recording_error or full_error
        elif failover_attempted:
            # The libx264 fallback itself failed. Preserve every already-written
            # segment before surfacing the recording failure to the supervisor.
            self._merge_hot_failover_recording()
            full_error = self.recording_error or full_error

        if not failover:
            with self._recording_condition:
                self.recording_error = full_error
        self._notify_error("recording", self.recording_error or full_error)
        if segmented and manifest_store is not None:
            self._finalize_segmented_manifest(
                manifest_store,
                segments_dir,
                unclean=True,
            )
        self._stop_upstream_if_idle(reason=self.recording_error or full_error)

    @staticmethod
    def _is_nvenc_lock_failure(text: str) -> bool:
        return bool(_NVENC_LOCK_FAILURE_RE.search(str(text or "")))

    @staticmethod
    def _unique_recording_path(path: str, tag: str) -> str:
        source = Path(path)
        candidate = source.with_name(
            f"{source.stem}{tag}-{uuid.uuid4().hex[:8]}{source.suffix or '.mp4'}"
        )
        return str(candidate)

    def _start_nvenc_hot_failover(self, trigger_error: str) -> bool:
        with self._recording_failover_lock:
            return self._start_nvenc_hot_failover_locked(trigger_error)

    def _start_nvenc_hot_failover_locked(self, trigger_error: str) -> bool:
        with self._lock:
            original_path = str(self._recording_original_path or "")
            base_profile = self._recording_profile or ExportProfile(codec="h264_nvenc")
            sources = list(self._recording_failover_source_paths)
        if not original_path or not sources:
            with self._lock:
                self._recording_failover_in_progress = False
            self.recording_error = (
                "NVENC hot failover unavailable: recording source path is missing"
            )
            return False

        fallback_profile = replace(
            base_profile,
            codec="libx264",
            preset="veryfast",
            rate_mode="crf",
            video_bitrate="",
        )
        fallback_path = self._unique_recording_path(original_path, ".libx264-fallback")
        _log.warning(
            "recording NVENC sink failed; hot failover to libx264 room=%s original=%s fallback=%s trigger=%s",
            self.room_id,
            original_path,
            fallback_path,
            redact_text(trigger_error)[:500],
        )
        try:
            result = self.start_recording(
                fallback_path,
                profile=fallback_profile,
                _hot_failover=True,
            )
        except Exception as exc:
            result = None
            start_error = redact_text(exc)
        else:
            start_error = str(getattr(result, "error", "") or "")
        if result is not None and result.ok:
            with self._lock:
                self.recording_failover_count += 1
                self._recording_failover_in_progress = False
            return True

        with self._recording_condition:
            self._recording_failover_in_progress = False
            self._recording_ts_queue.clear()
            self._recording_queued_bytes = 0
        self.recording_error = (
            "NVENC hot failover to libx264 failed: "
            f"{start_error or 'unknown error'}"
        )
        self._merge_hot_failover_recording()
        return False

    def _merge_hot_failover_recording(
        self,
        *,
        deadline_monotonic: float | None = None,
    ) -> str:
        with self._lock:
            original_path = os.path.abspath(self._recording_original_path or "")
            current_path = os.path.abspath(self._recording_path or "")
            sources = [
                os.path.abspath(path)
                for path in self._recording_failover_source_paths
                if path
            ]
        if current_path:
            sources.append(current_path)
        sources = list(dict.fromkeys(
            path for path in sources
            if path and os.path.isfile(path) and os.path.getsize(path) > 0
        ))
        if not original_path or not sources:
            return original_path if original_path and os.path.isfile(original_path) else ""
        if len(sources) == 1:
            source = sources[0]
            if os.path.normcase(source) != os.path.normcase(original_path):
                os.replace(source, original_path)
            with self._lock:
                self._recording_path = original_path
                self._recording_failover_source_paths.clear()
                self._recording_failover_current_path = ""
            return original_path

        root = os.path.dirname(original_path) or "."
        os.makedirs(root, exist_ok=True)
        descriptor_fd, descriptor_path = tempfile.mkstemp(
            prefix=".recording-hot-failover-", suffix=".txt", dir=root, text=True
        )
        output_fd, output_path = tempfile.mkstemp(
            prefix=".recording-hot-failover-", suffix=".mp4", dir=root
        )
        os.close(output_fd)
        try:
            with os.fdopen(descriptor_fd, "w", encoding="utf-8", newline="\n") as handle:
                for path in sources:
                    escaped = path.replace("'", "'\\''")
                    handle.write(f"file '{escaped}'\n")
                handle.flush()
                os.fsync(handle.fileno())

            executable = self._ffmpeg_path()
            env, creation_flags, cwd = prepare_launch(executable)
            run_kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "check": False,
                "env": env,
            }
            if creation_flags:
                run_kwargs["creationflags"] = creation_flags
            if cwd:
                run_kwargs["cwd"] = cwd
            commands = [
                [
                    executable, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "concat", "-safe", "0", "-i", descriptor_path,
                    "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
                    "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
                    output_path,
                ],
                [
                    executable, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "concat", "-safe", "0", "-i", descriptor_path,
                    "-map", "0:v:0", "-map", "0:a?",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                    "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
                    output_path,
                ],
            ]
            last_error = ""
            for command in commands:
                timeout = _HOT_FAILOVER_MERGE_TIMEOUT_SEC
                if deadline_monotonic is not None:
                    timeout = max(1.0, min(timeout, deadline_monotonic - time.monotonic()))
                completed = subprocess.run(  # noqa: S603
                    command,
                    timeout=timeout,
                    **run_kwargs,
                )
                if completed.returncode == 0 and os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
                    os.replace(output_path, original_path)
                    for path in sources:
                        if os.path.normcase(path) == os.path.normcase(original_path):
                            continue
                        try:
                            os.unlink(path)
                        except OSError as exc:
                            # 合段成功后删旧分段：残留只多占磁盘，但会让"合并产物
                            # 与分段并存"，留 debug 便于解释磁盘占用异常。
                            _log.debug(
                                "hot failover segment cleanup failed room=%s path=%s: %s",
                                self.room_id, path, exc,
                            )
                    with self._lock:
                        self._recording_path = original_path
                        self._recording_failover_source_paths.clear()
                        self._recording_failover_current_path = ""
                        self.recording_manifest_path = ""
                    _log.info(
                        "recording hot failover merged room=%s segments=%d output=%s",
                        self.room_id,
                        len(sources),
                        original_path,
                    )
                    return original_path
                last_error = redact_text((completed.stderr or "").strip()[-500:])
            self.recording_error = (
                "recording hot failover merge failed: "
                f"{last_error or 'ffmpeg returned no output'}"
            )
            _log.error("recording hot failover merge failed room=%s: %s", self.room_id, self.recording_error)
            return ""
        except Exception as exc:
            self.recording_error = (
                f"recording hot failover merge failed: {redact_text(exc)}"
            )
            _log.error("recording hot failover merge failed room=%s: %s", self.room_id, self.recording_error)
            return ""
        finally:
            for path in (descriptor_path, output_path):
                try:
                    os.unlink(path)
                except OSError as exc:
                    # 合并临时文件清理失败：下次合并会新建临时文件，这里只留痕
                    _log.debug("hot failover temp cleanup failed room=%s path=%s: %s", self.room_id, path, exc)

    def _handle_preview_process_exit(self, proc: _FfmpegProcess, error: str) -> None:
        with self._preview_condition:
            if self._preview_process is not proc:
                return
            tail = self._stderr_tail(self._preview_stderr_buffer)
            self.preview_error = f"{error} | stderr: {tail}" if tail else error
            self._preview_process = None
            self._preview_ts_queue.clear()
            self._preview_queued_bytes = 0
            self._preview_condition.notify_all()
        self._terminate_process_object(proc)
        self._notify_error("preview", self.preview_error)
        self._stop_upstream_if_idle(reason=self.preview_error)

    def _wait_for_startup_data(self, recording_path: str) -> bool:
        deadline = time.monotonic() + STARTUP_PROBE_TIMEOUT_SEC
        fast_fail_at = time.monotonic() + _UPSTREAM_NO_DATA_FAST_FAIL_SEC
        output_seen_at: float | None = None
        while True:
            with self._lock:
                proc = self._recording_process
                upstream = self._process
            # Watcher 线程已清空进程引用，说明录制端已经退出；即便 MP4 文件头
            # 已落盘也不能视作有效录制，交由调用方回退到常规录制器。
            if proc is None or self._poll(proc) is not None:
                return False
            if self._recording_output_has_started(recording_path):
                now = time.monotonic()
                if output_seen_at is None:
                    output_seen_at = now
                elif now - output_seen_at >= _RECORDING_START_STABLE_SEC:
                    if self.recording_media_start_mono <= 0:
                        # 用首次观察到输出数据的时刻作为媒体起点，而不是稳定 1s 后的 now；
                        # 后者会让所有房间的录制起点统一偏晚约 1s，导致时间线/导出轴错位。
                        self.recording_media_start_mono = float(output_seen_at or now)
                    return True
            # Upstream EOF is recoverable while the recording sink is still
            # alive: keep the pipe open and replace the remote source so the
            # next IDR can land.  Aborting here surfaces benign H264 PPS
            # warnings as a recording start failure.
            if upstream is None:
                self._ensure_upstream_started()
            # 快速失败：上游超时仍无数据，检查上游 stderr 诊断原因
            if not self._upstream_has_produced_data and time.monotonic() >= fast_fail_at:
                upstream_tail = self._stderr_tail(self._stderr_buffer)
                _log.warning(
                    "shared ingest upstream no data after %.0fs room=%s upstream_stderr: %s",
                    _UPSTREAM_NO_DATA_FAST_FAIL_SEC,
                    self.room_id,
                    upstream_tail or "(empty)",
                )
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(STARTUP_PROBE_INTERVAL_SEC)

    @staticmethod
    def _recording_output_has_started(recording_path: str) -> bool:
        try:
            if os.path.isdir(recording_path):
                return any(
                    path.is_file() and path.stat().st_size > 0
                    for path in Path(recording_path).glob("*.mkv")
                )
            return (
                bool(recording_path)
                and os.path.isfile(recording_path)
                and os.path.getsize(recording_path) > 0
            )
        except OSError:
            return False

    def stop_recording_sink(self, reason: str = "recording stopped") -> None:
        with self._lock:
            self.stop_reason = reason
        self._stop_recording_process()
        self._stop_upstream_if_idle(reason=reason)

    def _stop_recording_process(self) -> None:
        with self._recording_failover_lock:
            with self._recording_condition:
                proc = self._recording_process
                self._recording_process = None
                self.recording_active = False
                self._recording_failover_in_progress = False
                self._recording_generation += 1
                self._recording_ts_queue.clear()
                self._recording_queued_bytes = 0
                self._recording_condition.notify_all()
                segmented = self._recording_segmented
                manifest_store = self._recording_manifest_store
                segments_dir = self._recording_segments_dir
            if proc is not None:
                return_code = self._poll(proc)
                self._terminate_process_object(proc, graceful_stdin=True)
                if segmented and manifest_store is not None:
                    self._finalize_segmented_manifest(
                        manifest_store,
                        segments_dir,
                        unclean=return_code not in (None, 0),
                    )
            self._join_thread(self._recording_input_thread)
            self._join_thread(self._recording_watch_thread)
        # hot-failover 合并（concat 最长 1800s）必须在 failover 锁**之外**执行：
        # 持锁合并会让 _handle_recording_process_exit 在整个合并窗口内抢不到锁，
        # 只能丢弃 sink 死亡通知。合并自身只用 self._lock 读写状态，不依赖该锁。
        # 「不占编排线程」由 orchestrator 的 deferred stop 路径负责（CLAUDE.md §11.3）。
        self._merge_hot_failover_recording()

    @staticmethod
    def _finalize_segmented_manifest(
        store: ManifestStore,
        segments_dir: str,
        *,
        unclean: bool,
    ) -> None:
        """Recover/close the manifest without deleting partial evidence."""
        del segments_dir
        try:
            manifest = store.recover()
            if not unclean:
                for entry in manifest.segments:
                    if entry.state == "RECOVERED":
                        entry.state = "COMPLETE"
            manifest.close(
                state="PARTIAL" if unclean else "COMPLETE",
                unclean=unclean,
            )
            store.save(manifest)
        except (OSError, ValueError, TypeError) as exc:
            _log.warning("segmented manifest finalize failed path=%s: %s", store.path, exc)

    def stop_preview_sink(self, reason: str = "preview stopped") -> None:
        with self._lock:
            self.stop_reason = reason
            self._preview_requested = False
        self._stop_preview_process()
        self._stop_upstream_if_idle(reason=reason)

    def _stop_preview_process(self) -> None:
        with self._preview_condition:
            proc = self._preview_process
            self._preview_process = None
            self._preview_ts_queue.clear()
            self._preview_queued_bytes = 0
            self._preview_has_init = False
            self._preview_has_media_segment = False
            self.last_init_segment = None
            self._preview_condition.notify_all()
        if proc is not None:
            self._terminate_process_object(proc)
        self._join_thread(self._preview_input_thread)
        self._join_thread(self._preview_thread)
        self._join_thread(self._preview_watch_thread)

    def _stop_upstream_if_idle(self, reason: str = "") -> None:
        with self._lock:
            has_recording = self._recording_process is not None and self.recording_active
            has_preview = self._preview_process is not None
        if has_recording or has_preview:
            return
        self._stop_upstream_process()
        with self._lock:
            self.is_stopped = True
            if reason:
                self.stop_reason = reason

    def _stop_upstream_process(self) -> None:
        with self._lock:
            proc = self._process
            self._process = None
            self._upstream_generation += 1
            self._signed_http_opened_at = 0.0
            if proc is not None:
                self._upstream_prefetch.pop(id(proc), None)
        if proc is not None:
            self._terminate_process_object(proc)
        self._join_thread(self._upstream_thread)
        self._join_thread(self._upstream_watch_thread)

    def stop(
        self,
        reason: str = "",
        *,
        deadline_monotonic: float | None = None,
    ) -> None:
        if not self.is_stopped:
            _log.info("shared ingest stopping room=%s reason=%s", self.room_id, reason or "no reason")
        with self._preview_condition:
            upstream = self._process
            recording = self._recording_process
            preview = self._preview_process
            self._process = None
            self._recording_process = None
            self._preview_process = None
            self.recording_active = False
            self._recording_failover_in_progress = False
            self.is_stopped = True
            self.stop_reason = reason
            self._preview_requested = False
            self._preview_subscribers.clear()
            self._preview_ts_queue.clear()
            self._preview_queued_bytes = 0
            self._preview_condition.notify_all()
            if upstream is not None:
                self._upstream_prefetch.pop(id(upstream), None)
        if recording is not None:
            self._terminate_process_object(
                recording,
                graceful_stdin=True,
                deadline_monotonic=deadline_monotonic,
            )
        if preview is not None:
            self._terminate_process_object(
                preview,
                deadline_monotonic=deadline_monotonic,
            )
        if upstream is not None:
            self._terminate_process_object(
                upstream,
                deadline_monotonic=deadline_monotonic,
            )
        for thread in (
            self._recording_watch_thread,
            self._preview_input_thread,
            self._preview_thread,
            self._preview_watch_thread,
            self._upstream_thread,
            self._upstream_watch_thread,
        ):
            self._join_thread(thread, deadline_monotonic=deadline_monotonic)
        # 回收 stderr 读取线程：进程已终止、管道已关闭，readline 会返回 EOF
        with self._lock:
            stderr_threads = list(self._stderr_threads)
            self._stderr_threads.clear()
        for thread in stderr_threads:
            self._join_thread(thread, deadline_monotonic=deadline_monotonic)
        self._merge_hot_failover_recording(deadline_monotonic=deadline_monotonic)

    def _terminate_process(self) -> None:
        self._stop_upstream_process()

    def _terminate_process_object(
        self,
        proc: _FfmpegProcess | None,
        graceful_stdin: bool = False,
        *,
        deadline_monotonic: float | None = None,
    ) -> None:
        if proc is None:
            # 调用方在换线路径上可能拿到 None 旧进程；不先判就在这里变成
            # "shared process cleanup failed" 的假告警。
            return

        # 中央账注销（CLAUDE.md §7.4）：这是所有退出路径（停止/崩溃/换线/
        # 孤儿回收）的唯一漏斗，进程即将不存在时先记账出账，与 _launch_process
        # 的 note_child 配对。幂等：进程已因崩溃被回收时 pop 不到条目也无害。
        forget_child(proc)

        def remaining(fallback: float) -> float:
            if deadline_monotonic is None:
                return fallback
            return max(0.0, min(fallback, deadline_monotonic - time.monotonic()))

        try:
            if graceful_stdin:
                self._close_pipe(getattr(proc, "stdin", None))
                try:
                    proc.wait(timeout=remaining(3.0))
                except subprocess.TimeoutExpired:
                    pass
            if self._poll(proc) is None:
                proc.terminate()
                try:
                    proc.wait(timeout=remaining(3.0))
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc)
                    # Once the hard deadline is reached, keep a small fixed
                    # reap window so the killed child is not left as a zombie.
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
        except Exception as exc:
            _log.warning("shared process cleanup failed room=%s: %s", self.room_id, exc)
        finally:
            for pipe_name in ("stdin", "stdout", "stderr"):
                self._close_pipe(getattr(proc, pipe_name, None))

    @staticmethod
    def _poll(proc: _FfmpegProcess) -> int | None:
        try:
            return proc.poll()
        except Exception:
            return None

    @staticmethod
    def _close_pipe(pipe: Any) -> None:
        if pipe is None:
            return
        try:
            pipe.close()
        except Exception as exc:
            _log.debug("关闭管道失败: %s", exc)

    @staticmethod
    def _join_thread(
        thread: threading.Thread | None,
        *,
        deadline_monotonic: float | None = None,
    ) -> None:
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            timeout = 2.0
            if deadline_monotonic is not None:
                timeout = max(0.0, min(timeout, deadline_monotonic - time.monotonic()))
            thread.join(timeout=timeout)


__all__ = [
    "PreviewSubscriber",
    "SharedIngestStartResult",
    "SharedPreviewHandle",
    "SharedRoomIngest",
    "ingest_start_result",
    "lease_rotate_lead_sec",
    "preview_start_accepted",
]
