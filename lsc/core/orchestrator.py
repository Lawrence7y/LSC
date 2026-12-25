"""RoomOrchestrator — Qt-free multi-room session orchestration (actor model).

Migrated from ``lsc.gui.multi_room.manager.MultiRoomManager`` (M1 Tasks 4–5).
Public API signatures match the manager; Qt Signals/QTimer/QThread are replaced
with EventBus / deadline waits / ThreadPoolExecutor jobs.
"""
from __future__ import annotations

import logging
import os
import queue
import shutil
import threading
import time
import time as _time
import traceback
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, TypeVar, cast
from uuid import uuid4

from lsc.config import (
    ExportProfile,
    is_platform_pipeline_component_enabled,
    load_config,
)
from lsc.core.events import EventBus
from lsc.core.recording_layout import (
    finalize_in_progress_recording,
    finalize_room_recording,
    recording_in_progress_path,
    room_recording_dir,
)
from lsc.core.services.ingest_registry import get_shared_ingest_registry
from lsc.core.services.recording_service import RecordingService
from lsc.core.services.timeline_service import get_timeline_service
from lsc.core.session import RoomSession
from lsc.platforms.base import (
    ERROR_OFFLINE,
    ERROR_PARSE_FAILED,
    ERROR_RESTRICTED,
    ERROR_UNSUPPORTED_URL,
    StreamInfo,
)
from lsc.platforms.failure import FailureKind, classify_failure, normalize_failure_kind
from lsc.platforms.models import ProbeResult, ResolveResult
from lsc.platforms.redaction import redact_text
from lsc.platforms.registry import detect_platform, parse_stream, select_quality
from lsc.platforms.stream_expiry import (
    is_stream_url_expiring,
    should_proactively_refresh_stream,
)
from lsc.utils.encoder_caps import resolve_encoder

_log = logging.getLogger(__name__)

# 多个 RoomOrchestrator（测试、热重启或迁移期桥接）可能指向同一个 rooms.json。
# 原子替换所用的固定 .tmp 路径必须跨实例串行，否则一个实例会先移走另一个
# 实例的临时文件，表现为 WinError 2，并可能让录制/预览状态恢复数据丢失。
_ROOMS_PERSIST_LOCK = threading.Lock()

_T = TypeVar("_T")

ControllerFactory = Callable[[], object]
PreviewFactory = Callable[[], object]

# ── Resource limits ──────────────────────────────────────────
# 可通过 settings.json 的 max_rooms / max_concurrent_previews 覆盖
MAX_ROOMS = 12
MAX_CONCURRENT_PREVIEWS = 4
# 录制过程中磁盘剩余空间低于此阈值时停止录制（2 GB）
_MIN_FREE_BYTES_WHILE_RECORDING = 2 * 1024 * 1024 * 1024


def _get_configured_max_rooms() -> int:
    """从 settings.json 读取最大房间数，默认 MAX_ROOMS。"""
    try:
        cfg = load_config()
        return int(getattr(cfg, "max_rooms", MAX_ROOMS))
    except Exception:
        return MAX_ROOMS


def _get_configured_max_previews() -> int:
    """从 settings.json 读取最大并发预览数，默认 MAX_CONCURRENT_PREVIEWS。"""
    try:
        cfg = load_config()
        return int(getattr(cfg, "max_concurrent_previews", MAX_CONCURRENT_PREVIEWS))
    except Exception:
        return MAX_CONCURRENT_PREVIEWS


def _room_platform_key(room: Any) -> str:
    """Return a canonical platform id before a room has been resolved.

    Newly added rooms do not have ``RoomSession.platform`` populated yet.  A
    pure adapter ``can_handle`` check is enough to route the feature flag and
    does not perform page/network parsing, so an allowlisted platform cannot
    accidentally take the legacy path on its first connection.
    """
    current = str(
        getattr(room, "platform", "")
        or getattr(room, "platform_name", "")
        or ""
    ).strip()
    if current:
        return current
    try:
        return str(detect_platform(str(getattr(room, "room_url", "") or "")) or "")
    except Exception as exc:
        _log.debug("platform pre-routing failed: %s", redact_text(exc))
        return ""

# ── Reconnect strategy ───────────────────────────────────────
_MAX_RECONNECT_ATTEMPTS = 3
_RECONNECT_DELAY_SEC = 2.0  # Base delay for exponential backoff
_RECONNECT_MAX_DELAY_SEC = 30.0  # Maximum delay between attempts
_RECONNECT_BACKOFF_FACTOR = 2.0  # Exponential backoff multiplier

# 停录定稿改名的有界等待窗口。改名可能被并发读者（收尾分析 / ffprobe 探测）短暂挡住
# 文件句柄；给足时间等其释放，但绝不无限等——超时保留「录制中」名并告警，不复制文件
# （见 _finalize_and_commit_recording 与 recording_layout.finalize_recording_file）。
_FINALIZE_LAYOUT_TIMEOUT_SEC = 5.0

# 流 URL 主动刷新阈值：过期前 60 秒主动刷新（与 registry 一致）
_STREAM_URL_REFRESH_THRESHOLD_SEC = 60
# 连接成功后房间级流缓存复用窗口：预览/录制启动时跳过重复 HTTP 解析
_STREAM_CACHE_REUSE_SEC = 120.0

# ── Heartbeat intervals (seconds) ────────────────────────────
# Timer fires every 3s; stagger medium work across rooms to cut I/O spikes.
_TICK_INTERVAL_MS = 3000
# High-frequency: elapsed time, playback position (every tick ≈ 3s)
_HIGH_FREQ_INTERVAL = 1
# Medium-frequency: file size / FFmpeg health — every tick, but staggered by room
_MEDIUM_FREQ_INTERVAL = 1
_SHARED_INGEST_STALL_CHECKS = 4  # 4 × 3s ≈ 12s，与 capture.check_health 量级对齐
# Low-frequency: disk space check (every N ticks ≈ 12s)
_LOW_FREQ_INTERVAL = 4
# 磁盘满保护每 ~6s 检查一次（2 × 3s tick），结果命中 disk_usage TTL 缓存。
_DISK_FLOOR_CHECK_INTERVAL = 2
# shutil.disk_usage 慢盘缓存 TTL：避免慢盘阻塞编排线程。
_DISK_USAGE_CACHE_TTL_SEC = 6.0
# RISK-004：原地换上游 60s 滑动窗口内最多 3 次；超限升级为重启录制 sink。
_UPSTREAM_INPLACE_RECOVERY_WINDOW_SEC = 60.0
_UPSTREAM_INPLACE_RECOVERY_MAX = 3
# 交错轮询：同一次 tick 只处理 1/N 房间的 medium 工作
_STAGGER_GROUPS = 3

_OFFLINE_STREAM_ERROR_PATTERNS = (
    "下播",
    "未开播",
    "未直播",
    "直播已结束",
    "直播间已结束",
    "不在直播",
    "not live",
    "offline",
)


def _is_stream_offline_error(message: str) -> bool:
    if not message:
        return False
    if classify_failure(message) is FailureKind.OFFLINE:
        return True
    lowered = message.lower()
    return any(pattern in lowered for pattern in _OFFLINE_STREAM_ERROR_PATTERNS)


def _offline_stream_error_message(raw: str = "") -> str:
    if raw and _is_stream_offline_error(raw):
        return f"{raw}，录制已停止"
    return "直播间已下播或未开播，录制已停止"


def _is_offline_stream_info(info: StreamInfo | None, message: str = "") -> bool:
    """解析失败 / 风控 / 不支持 不得当成主播下播（否则会永久停录）。"""
    if info is None:
        return _is_stream_offline_error(message)
    code = str(getattr(info, "error_code", "") or "")
    if code == ERROR_OFFLINE:
        return True
    if code in {ERROR_PARSE_FAILED, ERROR_RESTRICTED, ERROR_UNSUPPORTED_URL}:
        return False
    text = message or str(getattr(info, "error", "") or "")
    if _is_stream_offline_error(text):
        return True
    return not bool(info.is_live) and not bool(info.stream_url)


def _is_stream_url_expiring(url: str, threshold_sec: int = _STREAM_URL_REFRESH_THRESHOLD_SEC) -> bool:
    """检查流 URL 是否即将过期（具名 expire/expires/wsTime，且仍在未来窗口内）。"""
    return is_stream_url_expiring(url, threshold_sec=threshold_sec)


def _should_proactively_refresh_stream(
    url: str,
    parsed_at: float = 0.0,
    threshold_sec: int = _STREAM_URL_REFRESH_THRESHOLD_SEC,
) -> bool:
    """心跳是否应为主动过期刷新而重启录制。刚解析出的短 TTL 地址不得立刻再拆。"""
    return should_proactively_refresh_stream(
        url,
        parsed_at,
        threshold_sec=threshold_sec,
    )


def _get_room_stream_url(room: RoomSession) -> str:
    """取房间当前可用流地址（优先 stream_info → cache → controller）。"""
    if room.stream_info and room.stream_info.stream_url:
        return str(room.stream_info.stream_url)
    if room.stream_url_cached:
        return str(room.stream_url_cached)
    controller = room.controller
    if controller is not None:
        return str(getattr(controller, "stream_url", "") or "")
    return ""


def _room_stream_is_reusable(room: RoomSession) -> bool:
    """连接后短时间内的流地址可直接复用，避免预览/录制再打一轮平台解析。

    必须有 ``stream_parsed_at``（由 apply_stream_info 写入），否则仍走解析，
    防止旧会话/过期无参 URL 被误当成新鲜缓存。
    """
    if room.stream_parsed_at <= 0:
        return False
    url = _get_room_stream_url(room)
    if not url:
        return False
    if _is_stream_url_expiring(url):
        return False
    last_error = str(getattr(room, "last_error", "") or "")
    if last_error:
        kind = classify_failure(last_error)
        if kind in {
            FailureKind.CDN_FORBIDDEN,
            FailureKind.SIGNATURE_EXPIRED,
            FailureKind.CONNECTION_RESET,
            FailureKind.CONNECT_TIMEOUT,
        }:
            return False
    age = time.time() - float(room.stream_parsed_at)
    return age <= _STREAM_CACHE_REUSE_SEC


def _sync_controller_stream(room: RoomSession, info: StreamInfo | None = None) -> None:
    """把流地址/headers 同步到 RecordingController。"""
    controller = room.controller
    if controller is None:
        return
    if info is not None:
        legacy_info = info.to_legacy_dict()
        controller.stream_url = info.stream_url
        controller.input_args = legacy_info.get("_inputArgs", [])
        controller.selected_quality = legacy_info.get("selectedQuality", info.selected_quality)
        return
    url = _get_room_stream_url(room)
    if url:
        controller.stream_url = url
    if room.stream_info is not None:
        legacy_info = room.stream_info.to_legacy_dict()
        controller.input_args = legacy_info.get("_inputArgs", [])
        if legacy_info.get("selectedQuality"):
            controller.selected_quality = legacy_info.get("selectedQuality")


def _heal_connected_flag(room: RoomSession) -> bool:
    """修复「前端显示已连接但 is_connected 被预览刷新失败清掉」的脏状态。"""
    if room.is_connected:
        return True
    url = _get_room_stream_url(room)
    if not url or _is_stream_url_expiring(url):
        return False
    room.is_connected = True
    if room.stream_info is None and room.stream_url_cached:
        room.stream_info = StreamInfo(
            platform=room.platform or "unknown",
            room_url=room.room_url,
            stream_url=room.stream_url_cached,
            is_live=True,
            selected_quality=room.selected_quality,
        )
    _sync_controller_stream(room)
    _log.warning("healed stale is_connected for room %s (had usable stream cache)", room.room_id)
    return True


def _make_room_output_dir(base_dir: str, room: RoomSession) -> str:
    """主播名子目录；已存在则复用，不再追加 _1/_2。"""
    return room_recording_dir(
        base_dir,
        streamer_name=room.streamer_name or "",
        stream_title=room.stream_title or "",
        room_id=room.room_id,
        bundle_dir=getattr(room, "output_bundle_dir", "") or "",
    )


class SizeUpdateJob:
    """Background task to query file size without blocking the GUI thread.

    Includes caching to avoid redundant file system calls.
    """
    _size_cache: dict[str, tuple[float, float]] = {}  # path -> (size_mb, timestamp)
    _cache_lock: threading.Lock = threading.Lock()
    _CACHE_TTL = 2.0  # Cache for 2 seconds

    def __init__(self, room: RoomSession, path: str) -> None:
        self.room = room
        self.path = path

    def run(self) -> None:
        try:
            import time as _time
            now = _time.time()

            # Check cache first
            with self._cache_lock:
                cached = self._size_cache.get(self.path)
                if cached and (now - cached[1]) < self._CACHE_TTL:
                    with self.room._room_lock:
                        self.room.record_size_mb = cached[0]
                    return

            # Query file system
            size = os.path.getsize(self.path) / (1024 * 1024)
            with self.room._room_lock:
                self.room.record_size_mb = size

            # Update cache
            with self._cache_lock:
                self._size_cache[self.path] = (size, now)

                # Clean old cache entries (keep last 100)
                if len(self._size_cache) > 100:
                    oldest_keys = sorted(
                        self._size_cache.keys(),
                        key=lambda k: self._size_cache[k][1]
                    )[:50]
                    for k in oldest_keys:
                        del self._size_cache[k]
        except OSError as exc:
            _log.debug("更新文件大小失败 (%s): %s", self.path, exc)



class _ConnectJob:
    """Background job for non-blocking stream URL parsing."""

    def __init__(self, room_id: str, url: str, quality_preset: str = "原画"):
        self.room_id = room_id
        self.url = url
        self.quality_preset = quality_preset
        self.cancel = threading.Event()

    def run(self) -> tuple[str, bool, str, object | None]:
        try:
            if self.cancel.is_set():
                return self.room_id, False, "已取消", None
            info = parse_stream(self.url)
            if self.cancel.is_set():
                return self.room_id, False, "已取消", None
            if info.is_live and self.quality_preset:
                stream_url, selected_quality = select_quality(info, self.quality_preset)
                if stream_url:
                    info.stream_url = stream_url
                    info.selected_quality = selected_quality
            success = bool(info.is_live and info.stream_url)
            error = "" if success else (info.error or "连接失败")
            return self.room_id, success, error, info
        except Exception as exc:
            return self.room_id, False, str(exc), None


class _MetadataProbeJob:
    """Background job for non-blocking ffprobe of stream resolution/fps."""

    def __init__(self, room_id: str, stream_url: str, controller: object):
        self.room_id = room_id
        self.stream_url = stream_url
        self.controller = controller
        self.cancel = threading.Event()

    def run(self) -> tuple[str, str, str] | None:
        try:
            if self.cancel.is_set():
                return None
            probe_fn = getattr(self.controller, "probe_stream_metadata", None)
            if not callable(probe_fn):
                return None
            resolution, fps = probe_fn(self.stream_url)
            if self.cancel.is_set():
                return None
            return self.room_id, resolution, fps
        except Exception as exc:
            _log.debug("Metadata probe failed for room %s: %s", self.room_id, exc)
            return self.room_id, "", ""


class _BatchRecordJob:
    """Background job for parallel batch recording start."""

    def __init__(self, orchestrator: RoomOrchestrator, room_ids: list[str],
                 output_dir: str, encoder: str, crf: int,
                 param_mode: str = "CRF 质量", bitrate: str | None = None,
                 bitrate_unit: str = "kbps",
                 resolution: str | None = None,
                 framerate: str | None = None,
                 audio_bitrate: str | None = None):
        self._orchestrator = orchestrator
        self._room_ids = room_ids
        self._output_dir = output_dir
        self._encoder = encoder
        self._crf = crf
        self._param_mode = param_mode
        self._bitrate = bitrate
        self._bitrate_unit = bitrate_unit
        # 分辨率/帧率/音频必须跟着批量一起透传：批量录制弹窗
        # （RecordingSpecSelector）本来就给了这三项，旧实现只把前五项传下去，
        # 结果是"单房录制按弹窗、批量录制按默认值"，同一份规格出两种产物。
        self._resolution = resolution
        self._framerate = framerate
        self._audio_bitrate = audio_bitrate
        self.cancel = threading.Event()

    def run(self) -> None:
        started = 0
        worker_count = min(12, len(self._room_ids))
        try:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = {}
                try:
                    for room_id in self._room_ids:
                        if self.cancel.is_set():
                            break
                        fut = pool.submit(
                            self._orchestrator.start_recording,
                            room_id, self._output_dir, self._encoder, self._crf,
                            param_mode=self._param_mode,
                            bitrate=self._bitrate,
                            bitrate_unit=self._bitrate_unit,
                            resolution=self._resolution,
                            framerate=self._framerate,
                            audio_bitrate=self._audio_bitrate,
                            _run_in_background=True,
                        )
                        futures[fut] = room_id
                except RuntimeError as exc:
                    # 池已关/邮箱满：剩余房间不再入队，但 finished 必须照发
                    # （否则前端批量录制永远停在「进行中」）。
                    _log.error("批量录制入队失败: %s", exc)
                for fut in as_completed(futures):
                    room_id = futures[fut]
                    try:
                        ok = fut.result()
                        if ok:
                            started += 1
                    except Exception as exc:
                        _log.error("批量录制房间异常: room_id=%s, error=%s", room_id, exc)
                        ok = False
                    orch = self._orchestrator
                    try:
                        orch.submit(lambda rid=room_id, success=ok: orch.bus.emit(
                            "batch_record_progress", rid, success
                        ))
                    except Exception as exc:
                        _log.error("批量录制进度上报失败: room_id=%s: %s", room_id, exc)
        finally:
            # 收尾必须无条件送达：orch.submit 在邮箱满时抛 RuntimeError，
            # 旧实现会让整个 job 死在这里 ⇒ batch_record_finished 永不发出、
            # _batch_record_job 残留还会让后续批量录制全部被拒。
            total = len(self._room_ids)
            orch = self._orchestrator
            try:
                orch.submit(lambda: orch.bus.emit("batch_record_finished", started, total))
            except Exception as exc:
                _log.error("batch_record_finished 上报失败: %s", exc)
            # 直接清理作业句柄（不经 submit）：残留会让下次批量启动被拒
            orch._batch_record_job = None


class _CallRequest:
    def __init__(
        self,
        fn: Callable,
        args: tuple,
        kwargs: dict,
        *,
        created_mono: float | None = None,
    ):
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.created_mono = (
            time.monotonic() if created_mono is None else created_mono
        )
        self.result: Any = None
        self.exception: BaseException | None = None
        self.traceback: str | None = None
        self.event = threading.Event()
        self.cancelled = False


def _mark_failed_candidate(room: RoomSession, error_msg: str) -> None:
    """Delegate failed-candidate handling to the owning platform policy."""
    try:
        from lsc.platforms.recovery_policy import mark_failed_candidate

        network_context = getattr(room, "network_context", {}) or {}
        network_profile = ""
        if isinstance(network_context, dict):
            network_profile = str(
                network_context.get("profile")
                or network_context.get("proxy_url")
                or ""
            )
        ingest = None
        registry = get_shared_ingest_registry()
        getter = getattr(registry, "get", None)
        if callable(getter):
            ingest = getter(str(getattr(room, "room_id", "") or ""))
        saw_first_ts = bool(getattr(ingest, "_upstream_has_produced_data", False))
        mark_failed_candidate(
            getattr(room, "stream_info", None),
            error_msg,
            room_id=str(getattr(room, "room_id", "") or ""),
            network_profile=network_profile,
            saw_first_ts=saw_first_ts,
        )
    except Exception as exc:
        _log.debug("mark_failed_cdn policy failed: %s", exc)


_QUARANTINE_PROBE_KINDS = {
    "CDN_FORBIDDEN",
    "SIGNATURE_EXPIRED",
    "CONNECT_TIMEOUT",
    "CONNECTION_RESET",
}


def _quarantine_failed_probe_candidates(
    room: RoomSession,
    resolve_result: ResolveResult,
    probes: Mapping[str, ProbeResult],
) -> None:
    """Isolate probed-dead CDN lines before the next parse/retry."""
    if str(getattr(resolve_result, "platform", "") or "") != "huya":
        return
    try:
        from lsc.platforms.huya import mark_cdn_bad
    except Exception as exc:
        _log.debug("huya CDN quarantine import failed: %s", exc)
        return
    network_context = getattr(room, "network_context", {}) or {}
    network_profile = ""
    if isinstance(network_context, dict):
        network_profile = str(
            network_context.get("profile")
            or network_context.get("proxy_url")
            or ""
        )
    candidates = {
        str(getattr(item, "candidate_id", "") or ""): item
        for item in tuple(getattr(resolve_result, "candidates", ()) or ())
    }
    room_key = str(getattr(room, "room_url", "") or "")
    for item in (probes or {}).values():
        kind = str(getattr(item, "failure_kind", "") or "")
        if kind not in _QUARANTINE_PROBE_KINDS:
            continue
        cdn_id = str(getattr(item, "cdn_id", "") or "")
        if not cdn_id:
            candidate = candidates.get(str(getattr(item, "candidate_id", "") or ""))
            cdn_id = str(getattr(candidate, "cdn_id", "") or "") if candidate else ""
        if not cdn_id:
            continue
        try:
            mark_cdn_bad(
                cdn_id,
                room_key=room_key,
                network_profile=network_profile,
            )
        except Exception as exc:
            _log.debug("huya CDN quarantine failed: %s", exc)


class RoomOrchestrator:
    _MAX_PENDING_REQUESTS = 8
    # Bound the command mailbox so producer threads cannot exhaust memory
    # when a room controller or UI client floods the orchestrator.  Keep this
    # separate from the synchronous pending-request cap: fire-and-forget
    # callbacks are allowed to queue more work, but still have a hard limit.
    _MAX_QUEUED_COMMANDS = 1024

    # 批量停止的并发上界（REC-01）。取值理由：
    # * 单房停止的墙钟主要是「FFmpeg 三级优雅停止」（capture.py:565 —— stdin 'q'
    #   等 5s、terminate 等 3s、强杀等 5s；正常路径 1~3s），其次是定稿改名；
    # * 录制**启动**方向用 asyncio.Semaphore(2) 限流（room_handler.py:1184），
    #   是为了不把 12 路 HTTP 刷新 + FFmpeg 启动同时压到网络/CPU 上。停止方向
    #   不建连、不探测，成本低得多，但会与仍在启动/重连的房间抢线程与磁盘 I/O；
    # * 4 已把 6 房的墙钟从 ~6T 压到 ~2T（T 为单房耗时），再放大只会在同一瞬间
    #   堆起更多 rename/ffprobe，而瓶颈从来不是编排线程本身。
    _BATCH_STOP_MAX_CONCURRENCY = 4

    # 房间配置合并落盘的三个状态位。它们不在 __init__ 里初始化、读取全靠
    # `getattr(self, ..., None)` 兜底，所以必须在类上声明可空类型：否则
    # 首次赋值把 `_save_rooms_timer` 钉成 `Timer`，之后 `= None` 就是
    # "把 None 赋给 Timer"（mypy assignment）。
    _save_rooms_timer: threading.Timer | None
    _pending_save_payload: dict[str, object] | None
    _pending_save_count: int

    def __init__(
        self,
        controller_factory: ControllerFactory | None = None,
        preview_factory: PreviewFactory | None = None,
    ) -> None:
        self._controller_factory = controller_factory
        self._preview_factory = preview_factory
        self.bus = EventBus()
        self._cmd_queue: queue.Queue[Any] = queue.Queue(maxsize=self._MAX_QUEUED_COMMANDS)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # shutdown() 幂等守卫：历史缺陷是第二次调用会向已停止的循环投递回调并抛
        # TimeoutError（幂等性原由已删除的 Qt 门面用 _shut_down 标志提供）。
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._pending_count = 0
        self._pending_lock = threading.Lock()
        # 满了要"等一会儿"而不是立刻甩回调用方，所以需要条件变量；与计数器
        # 共用同一把锁，避免信号量 + 计数器两套真相漂移。
        self._pending_cond = threading.Condition(self._pending_lock)
        self._rooms: dict[str, RoomSession] = {}
        # OPT-01：不可变 COW 映射快照。list_rooms/get_room/room_count 直接从
        # 快照读取，不再经 _cmd_queue 排队（编排线程阻塞时读路径仍 O(1)）。
        # 写命令在编排线程同步结束后立即发布新快照。
        self._rooms_snapshot: dict[str, RoomSession] = {}
        # shutil.disk_usage 按解析目录的 TTL 缓存（path -> (expires_mono, free))。
        self._disk_usage_cache: dict[str, tuple[float, int]] = {}
        self._disk_usage_lock = threading.Lock()
        # RISK-004：原地换上游的 60s 滑动窗口历史（room_id -> timestamps）。
        self._upstream_recovery_lock = threading.Lock()
        self._upstream_inplace_recovery_history: dict[str, list[float]] = {}
        # _lock 保护_rooms 及其属性（is_recording/last_error 等）并发读写
        self._lock = threading.RLock()
        self._connect_jobs: dict[str, _ConnectJob] = {}
        self._metadata_probe_jobs: dict[str, _MetadataProbeJob] = {}
        self._batch_record_job: _BatchRecordJob | None = None
        self._refresh_cancels: dict[str, threading.Event] = {}
        self._lease_managers: dict[str, Any] = {}
        self._stream_leases: dict[str, Any] = {}
        self._pending_stream_infos: dict[str, StreamInfo] = {}
        self._lease_refresh_inflight: set[str] = set()
        self._tick_counter = 0
        self._next_tick_deadline: float | None = None
        self._loop_deadline: float | None = None
        self._dirty_recording: bool = False
        self._dirty_connection: bool = False
        self._missing_controller_tick_warned: set[str] = set()
        self._loop_room_id: str | None = None
        self._loop_start: float = 0.0
        self._loop_end: float = 0.0
        self._loop_native: bool = False
        self._worker_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="orch-worker")
        # 批量停止专用池（REC-01）：与 orch-worker 分开，避免一次 12 房停止把
        # 延迟定稿 / 后台定稿等长尾任务挤在同一批槽位里排队。槽位数就是
        # _BATCH_STOP_MAX_CONCURRENCY，真正的并发上界由 _begin_parallel_stop
        # 里的 BoundedSemaphore 控制（池只负责提供线程）。
        self._batch_stop_pool = ThreadPoolExecutor(
            max_workers=self._BATCH_STOP_MAX_CONCURRENCY,
            thread_name_prefix="orch-batch-stop",
        )

    @property
    def thread_ident(self) -> int | None:
        t = self._thread
        return t.ident if t else None

    @staticmethod
    def _pipeline_component_enabled(
        component: str,
        room: RoomSession,
        config: Any | None = None,
    ) -> bool:
        """Evaluate a V2 gate with the room's rollout context."""
        context = getattr(room, "network_context", {}) or {}
        if not isinstance(context, dict):
            context = {}
        platform = _room_platform_key(room)
        try:
            return is_platform_pipeline_component_enabled(
                component,
                platform,
                config,
                room_id=room.room_id,
                user_id=str(context.get("user_id", "") or "") or None,
                account_ref=str(
                    getattr(room, "account_ref", "")
                    or context.get("account_ref", "")
                    or ""
                ) or None,
                app_version=str(
                    context.get("app_version", "")
                    or os.environ.get("LSC_APP_VERSION", "")
                    or ""
                ) or None,
            )
        except TypeError as exc:
            # Preserve test/third-party gate shims that still implement the
            # original three-argument callable.
            if not any(name in str(exc) for name in ("room_id", "user_id", "account_ref", "app_version")):
                raise
            try:
                return is_platform_pipeline_component_enabled(component, platform, config)
            except TypeError as legacy_exc:
                if "positional argument" not in str(legacy_exc):
                    raise
                return is_platform_pipeline_component_enabled(component, platform)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="RoomOrchestrator", daemon=True)
        self._thread.start()
        while self._thread.ident is None:
            time.sleep(0.001)
        self.bus.bind_emitter_thread(self._thread)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            timeout = self._compute_wait_timeout()
            try:
                item = self._cmd_queue.get(timeout=timeout)
            except queue.Empty:
                self._safe_on_deadlines()
                continue
            if item is None:
                break
            if isinstance(item, _CallRequest):
                self._dispatch_request(item)
            elif callable(item):
                try:
                    item()
                except Exception:
                    _log.exception("orchestrator command failed")
                self._publish_rooms_snapshot()
            self._safe_on_deadlines()

    def _safe_on_deadlines(self) -> None:
        """执行到期 tick，任何异常都不得杀死编排线程。

        编排线程死亡 = 全部房间的录制/预览/重连/磁盘守卫整体冻结且无法自动恢复。
        单房 controller tick 已有内部兜底，这里再包一层防御全局 tick
        （文件竞态 OSError、lease 刷新异常等）不预期的异常。
        """
        try:
            self._on_deadlines()
        except Exception:
            _log.exception("orchestrator global tick crashed, continuing")
        self._publish_rooms_snapshot()

    def _compute_wait_timeout(self) -> float | None:
        now = time.monotonic()
        deadlines = [d for d in (self._next_tick_deadline, self._loop_deadline) if d is not None]
        if not deadlines:
            return 0.05
        return max(0.0, min(deadlines) - now)

    def _on_deadlines(self) -> None:
        now = time.monotonic()
        if self._next_tick_deadline is not None and now >= self._next_tick_deadline:
            self._on_global_tick()
            self._next_tick_deadline = now + (_TICK_INTERVAL_MS / 1000.0)
        if self._loop_deadline is not None and now >= self._loop_deadline:
            self._on_preview_loop_tick()
            # Only re-arm if still active (stop_range_loop clears deadline)
            if self._loop_deadline is not None:
                self._loop_deadline = now + 0.05

    def _acquire_pending_slot(self, deadline: float) -> bool:
        """占用一个同步调用槽位；到 `deadline` 仍拿不到则返回 False。

        满员时**等待**而不是立刻拒绝：`add_room` 等入口由线程池并发投递，
        一次 8~12 个房间的批量操作会瞬时打满 `_MAX_PENDING_REQUESTS`，
        立即抛错等于把正常的背压变成用户可见的失败。上限本身不变，
        内存与积压仍受 `_MAX_QUEUED_COMMANDS` 和本槽位数约束。
        """
        cond = self._pending_cond
        with cond:
            while self._pending_count >= self._MAX_PENDING_REQUESTS:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                cond.wait(remaining)
            self._pending_count += 1
            return True

    def _release_pending_slot(self) -> None:
        with self._pending_cond:
            self._pending_count -= 1
            self._pending_cond.notify()

    def _publish_rooms_snapshot(self) -> None:
        """Refresh the COW read snapshot from ``_rooms`` (called on orch thread)."""
        with self._lock:
            self._rooms_snapshot = dict(self._rooms)

    def _dispatch_request(self, req: _CallRequest) -> None:
        if req.cancelled:
            # RISK-006：超时后被取消的请求不再静默丢弃，必须留痕便于定位
            # 「超时后副作用分裂」问题。
            age = max(0.0, time.monotonic() - req.created_mono)
            fn_desc = getattr(req.fn, "__qualname__", None) or repr(req.fn)
            _log.warning(
                "orchestrator skipped cancelled request age=%.2fs fn=%s",
                age,
                fn_desc,
            )
            self._release_pending_slot()
            req.event.set()
            return
        try:
            req.result = req.fn(*req.args, **req.kwargs)
        except Exception as exc:
            req.exception = exc
            req.traceback = traceback.format_exc()
            _log.error("orchestrator call raised", exc_info=True)
        finally:
            # 快照必须在 req.event.set() 之前刷新：调用方同步 call() 返回后
            # 立即 get_room/list_rooms 必须看到本次命令造成的变更。
            self._publish_rooms_snapshot()
            self._release_pending_slot()
            req.event.set()

    def call(self, fn: Callable[..., _T], *args: Any, timeout: float = 10.0, **kwargs: Any) -> _T:
        if self._thread and threading.current_thread() is self._thread:
            return fn(*args, **kwargs)
        deadline = time.monotonic() + timeout
        if not self._acquire_pending_slot(deadline):
            raise TimeoutError(
                f"orchestrator too busy ({self._pending_count} pending, "
                f"max {self._MAX_PENDING_REQUESTS})"
            )
        req = _CallRequest(fn, args, kwargs, created_mono=time.monotonic())
        try:
            self._cmd_queue.put_nowait(req)
        except queue.Full as exc:
            self._release_pending_slot()
            raise RuntimeError("command queue full") from exc
        if not req.event.wait(timeout=max(0.0, deadline - time.monotonic())):
            req.cancelled = True
            raise TimeoutError("orchestrator call timed out")
        if req.exception is not None:
            raise req.exception
        # req.result 是 Any（跨线程回填），这里按调用方声明的 _T 交出去
        return cast("_T", req.result)

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        if self._thread and threading.current_thread() is self._thread:
            try:
                fn(*args, **kwargs)
            except Exception:
                _log.exception("submit on orch thread failed")
            return
        try:
            self._cmd_queue.put_nowait(lambda: fn(*args, **kwargs))
        except queue.Full as exc:
            raise RuntimeError("command queue full") from exc

    def _submit_worker(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
        """Submit background work unless shutdown has started.

        The orchestrator loop can still finish one deadline tick while
        ``shutdown()`` is joining it.  Guarding the executor boundary avoids
        ``cannot schedule new futures after shutdown`` and treats late
        maintenance work as safely discarded.
        """
        if self._stop.is_set():
            return False
        if bool(getattr(self._worker_pool, "_shutdown", False)):
            return False
        try:
            self._worker_pool.submit(fn, *args, **kwargs)
            return True
        except RuntimeError as exc:
            # Executor shutdown is an expected teardown race; avoid logging
            # against a test/application stream that may already be closed.
            if not self._stop.is_set() and not bool(
                getattr(self._worker_pool, "_shutdown", False)
            ):
                _log.warning("worker submission rejected: %s", redact_text(exc))
            return False

    def _on_ingest_event(self, event: Any) -> None:
        """Publish supervisor events on the orchestrator-owned EventBus."""
        room = self.get_room(str(getattr(event, "room_id", "") or ""))
        platform = str(
            getattr(event, "platform_id", "")
            or getattr(room, "platform", "")
            or getattr(room, "platform_name", "")
            or ""
        ) if room is not None else ""
        if not platform:
            platform = str(getattr(event, "platform_id", "") or "")
        runtime_gate = (
            self._pipeline_component_enabled("runtime_events_v2", room)
            if room is not None
            else is_platform_pipeline_component_enabled(
                "runtime_events_v2", platform, load_config()
            )
        )
        if not runtime_gate:
            return
        if self._thread is not None and threading.current_thread() is self._thread:
            self.bus.emit("runtime_event", event)
        else:
            self.submit(self.bus.emit, "runtime_event", event)

    def _ensure_tick_armed(self) -> None:
        if self._next_tick_deadline is None:
            self._next_tick_deadline = time.monotonic() + (_TICK_INTERVAL_MS / 1000.0)

    def _disarm_tick_if_empty(self) -> None:
        if len(self._rooms_snapshot) == 0:
            self._next_tick_deadline = None


    def _create_controller(self) -> object:
        if self._controller_factory is not None:
            return self._controller_factory()
        from lsc.core.controller import HeadlessRecordingController
        controller = HeadlessRecordingController()
        controller.init_capture()
        controller.init_exporter()
        return controller

    def _create_preview(self) -> object:
        if self._preview_factory is not None:
            return self._preview_factory()
        # Electron 后端通过 WebRTC/MSE 预览，默认不创建废弃的 MPV 视图；如需使用由调用方注入工厂
        return None

    # ── Room CRUD ────────────────────────────────────────────

    def add_room(self, url: str) -> RoomSession | None:
        """Add a room. Returns None if max_rooms limit is reached."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).add_room(self, url=url))
        max_rooms = _get_configured_max_rooms()
        with self._lock:
            if len(self._rooms) >= max_rooms:
                _log.warning("Room limit reached (%d), cannot add more", max_rooms)
                return None

            # #27: duplicate URL detection
            url_stripped = url.strip().rstrip("/").lower()
            for existing in list(self._rooms.values()):
                existing_url = getattr(existing, "room_url", "").strip().rstrip("/").lower()
                if existing_url == url_stripped:
                    _log.warning("duplicate URL rejected: %s", url)
                    return None
            room_id = uuid4().hex
            controller = self._create_controller()

            # Preview widget is created lazily when the user clicks "预览".
            # This avoids the cost of one libmpv instance per room upfront in
            # multi-room scenarios.
            room = RoomSession(
                room_id=room_id,
                room_url=url.strip(),
                controller=controller,
                preview_widget=None,
            )
            self._rooms[room_id] = room
            self._rooms_snapshot = dict(self._rooms)

        # Auto-start global timer when first room is added
        if self.room_count() == 1:
            self._ensure_tick_armed()

        # Persist the updated room list (skip during batch load)
        if not getattr(self, "_batch_loading", False):
            self.save_rooms()

        return room

    def get_room(self, room_id: str) -> RoomSession | None:
        """Return the ``RoomSession`` for ``room_id``, or ``None`` if not found.

        OPT-01：从 COW 快照直接读取（不排队到 _cmd_queue）。
        """
        room = self._rooms_snapshot.get(room_id)
        if room is not None:
            return room
        # 兼容直接操作 _rooms 的旧调用/测试：快照未命中时回退并刷新。
        with self._lock:
            room = self._rooms.get(room_id)
            if room is not None or len(self._rooms) != len(self._rooms_snapshot):
                self._rooms_snapshot = dict(self._rooms)
            return room

    @staticmethod
    def _legacy_recording_owns(room: RoomSession) -> bool:
        """录制是否归 legacy controller 所有（共享录制启动失败回退后的混合态）。

        共享录制启动失败（VMware pipe 场景）会回退到
        ``controller.start_recording_with_crf``：此时 ingest 只承载预览，
        ``recording_active=False`` 是**正常**状态，而房间确实在录制。tick 的
        共享分支与 ``get_recording_status`` 曾据此把这种房误判为"共享录制已
        停止"：is_recording 被置 False 并广播 recording_stopped，而 FFmpeg
        仍在写盘（2026-09-24 审查修复）。判据用 controller 自报的
        ``is_recording``——它是回退路径唯一的权威状态源。
        """
        controller = room.controller
        return controller is not None and bool(getattr(controller, "is_recording", False))

    def get_recording_status(self, room_id: str) -> dict[str, Any]:
        """Return a small, lock-protected recording status snapshot.

        This read-only helper deliberately does not marshal through ``call()``.
        Starting a recording is performed in a worker because URL refresh and the
        FFmpeg startup probe may block; waiting for a busy orchestrator thread just
        to read the final state can otherwise turn a successful recording start into
        a misleading ``orchestrator call timed out`` error.
        """
        with self._lock:
            room = self._rooms.get(room_id)
            if room is None:
                return {
                    "exists": False,
                    "is_recording": False,
                    "last_error": "",
                    "streamer_name": "",
                    "platform_name": "",
                    "preview_enabled": False,
                }
            is_recording = bool(room.is_recording)
            last_error = str(room.last_error or "")
            # 主动刷新/恢复期间进样会短暂停止，但仍视为录制中，避免持续分析被拒。
            if room.is_reconnecting:
                is_recording = True
            else:
                # 共享录制使用独立 FFmpeg sink。它退出后必须立刻反映到状态，不能只
                # 依赖 RoomSession 的旧布尔值，否则界面会继续显示“录制中”。
                try:
                    shared_ingest = get_shared_ingest_registry().get(room_id)
                except Exception:
                    shared_ingest = None
                if (
                    shared_ingest is not None
                    and not bool(getattr(shared_ingest, "recording_active", False))
                    and not bool(getattr(shared_ingest, "recording_failover_in_progress", False))
                    # 混合态（共享录制启动失败回退 legacy controller）：录制归
                    # controller 所有，ingest 的 recording_active=False 是正常
                    # 状态，不得据此把房间报成"未在录制"（2026-09-24 修复）。
                    and not self._legacy_recording_owns(room)
                ):
                    is_recording = False
                    shared_error = str(getattr(shared_ingest, "recording_error", "") or "")
                    if shared_error:
                        last_error = shared_error
            return {
                "exists": True,
                "is_recording": is_recording,
                "last_error": last_error,
                "streamer_name": str(room.streamer_name or ""),
                "platform_name": str(room.platform_name or ""),
                "preview_enabled": bool(room.preview_enabled),
            }

    def list_rooms(self) -> list[RoomSession]:
        """Return all currently managed ``RoomSession`` objects (COW snapshot)."""
        snapshot = self._rooms_snapshot
        if len(snapshot) != len(self._rooms):
            self._publish_rooms_snapshot()
            snapshot = self._rooms_snapshot
        return list(snapshot.values())

    def room_count(self) -> int:
        """Return the number of rooms currently managed (COW snapshot)."""
        snapshot = self._rooms_snapshot
        if len(snapshot) != len(self._rooms):
            self._publish_rooms_snapshot()
            snapshot = self._rooms_snapshot
        return len(snapshot)

    def max_rooms(self) -> int:
        """Return the configured upper limit on concurrently managed rooms."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).max_rooms(self))
        return _get_configured_max_rooms()

    def remove_room(self, room_id: str) -> bool:
        """Remove a room and clean up all associated resources.

        Stops any active preview or recording, cancels pending async workers
        (connect, metadata probe, refresh), disposes the controller and
        preview widget, and persists the updated room list. If this was the
        last room, the global heartbeat timer is also stopped.

        Returns:
            True if the room was found and removed; False otherwise.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).remove_room(self, room_id=room_id))
        with self._lock:
            room = self._rooms.pop(room_id, None)
            self._rooms_snapshot = dict(self._rooms)
        if room is None:
            return False
        with self._upstream_recovery_lock:
            self._upstream_inplace_recovery_history.pop(room_id, None)
        self._pending_stream_infos.pop(room_id, None)
        self._stream_leases.pop(room_id, None)
        self._lease_managers.pop(room_id, None)
        self._lease_refresh_inflight.discard(room_id)
        self._missing_controller_tick_warned.discard(room_id)
        # 若正在循环试听这个房间,停止 timer,避免删房后空转。
        if self._loop_room_id == room_id:
            self.stop_range_loop()
        # 先取消后台重连线程，防止删房后重连线程继续操作已移除的 room 对象
        self._cancel_reconnect_thread(room_id)
        if room.preview_enabled:
            self.stop_preview(room_id)
        # 非阻塞停止录制，避免 capture.stop() 阻塞 Qt 主线程最长 13 秒
        if room.is_recording:
            controller = room.controller
            if controller is not None:
                try:
                    controller.stop_recording_async()
                except Exception as exc:
                    _log.debug("操作异常（已忽略）: %s", exc)
            room.is_recording = False
            room.is_reconnecting = False

        # Cancel pending async connect
        self._cancel_connect_worker(room_id)

        # Cancel pending metadata probe (avoid late callback into a removed room)
        probe = self._metadata_probe_jobs.pop(room_id, None)
        if probe is not None:
            probe.cancel.set()

        controller = room.controller
        if controller is not None:
            cleanup_fn = getattr(controller, "cleanup", None)
            if callable(cleanup_fn):
                try:
                    cleanup_fn()
                except Exception as exc:
                    _log.warning("Controller cleanup failed for room %s: %s", room_id, exc)

        # Cleanup preview widget
        preview = room.preview_widget
        if preview is not None:
            cleanup_fn = getattr(preview, "cleanup", None)
            if callable(cleanup_fn):
                try:
                    cleanup_fn()
                except Exception as exc:
                    _log.warning("Preview cleanup failed for room %s: %s", room_id, exc)

        # Stop global timer when last room is removed
        if not self.room_count():
            self._disarm_tick_if_empty()

        # Persist the updated room list
        self.save_rooms()

        return True

    # ── Persistence ─────────────────────────────────────────

    def _config_file_path(self) -> str:
        """Return the JSON config file path for room persistence.

        根目录优先取 ``LSC_DATA_DIR``（Electron 启动后端时指向其 userData），使编排器
        的房间快照与后端权威持久化（``persistence.py`` 的 ``data/rooms.json``）落在同一
        数据根下；未设置时回退到历史全局位置 ``~/.lsc/LiveStreamClipper``，与
        ``python-backend/main.py`` 的日志目录回退约定保持一致。

        修复背景：此前无条件硬编码 ``~/.lsc/LiveStreamClipper``，使**任何**开发/测试
        进程与打包进程共用同一份用户全局配置（该文件在生产链路无人读取：
        ``load_rooms()`` 无调用方，见 ``tests/test_frontend_stability_guards.py``）。

        ⚠️ 文件名刻意与 ``persistence.py`` 的 ``data/rooms.json`` 区分：两者 schema
        不同（本文件只存房间标识/标题等纯数据，不存 mark/录制/预览状态），若共用同一
        文件会互相覆盖导致状态丢失。
        """
        data_dir = os.environ.get("LSC_DATA_DIR", "").strip()
        if data_dir:
            base = os.path.join(data_dir, "orchestrator")
        else:
            base = os.path.join(
                os.path.expanduser("~"),
                ".lsc",
                "LiveStreamClipper",
            )
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, "rooms.json")

    def _backup_config_path(self) -> str:
        return self._config_file_path() + ".bak"

    def _temp_config_path(self) -> str:
        return self._config_file_path() + ".tmp"

    def _serialize_room(self, room: RoomSession) -> dict[str, Any]:
        """把单个房间序列化为可持久化的 dict。

        仅保存用户偏好与配置（跨重启稳定的纯数据），不保存瞬时连接/录制状态、
        controller/preview_widget 等运行时句柄。
        选区 mark_in/mark_out 与当前推流会话强绑定，不得跨会话持久化。
        """
        entry: dict[str, Any] = {"url": room.room_url}
        # include_in_cut / preview_muted 与默认值不同时才存,减少噪声
        # (RoomSession 的默认值见 session.py 字段定义)
        if room.include_in_cut is not True:
            entry["include_in_cut"] = room.include_in_cut
        if room.preview_muted is not True:
            entry["preview_muted"] = room.preview_muted
        # #29: persist alignment state across restarts
        if room.align_group_id:
            entry["align_group_id"] = room.align_group_id
        if room.content_offset:
            entry["content_offset"] = room.content_offset
        # 记忆平台与主播名/标题，确保重启后卡片仍能认出主播与平台
        if room.platform:
            entry["platform"] = room.platform
        if room.platform_name:
            entry["platform_name"] = room.platform_name
        if room.streamer_name:
            entry["streamer_name"] = room.streamer_name
        if room.stream_title:
            entry["stream_title"] = room.stream_title
        # A stopped recording's epoch is needed to validate a finalization
        # sidecar after an application restart.  It is not an active process
        # handle; persisting it does not resurrect recording state.
        if room.recording_id:
            entry["recording_id"] = room.recording_id
        # 「实际用了哪个编码器」必须能跨重启存活：rooms.json 每次 save_rooms
        # 都是**整表重写**，不在这里写出去的字段重启即丢，UI 就会退回显示
        # 用户选的（可能是不可用的 NVENC），重新变成 BUG-06 的"显示与实际脱钩"。
        # 只存实际使用值的快照，不含任何进程/录制状态，重启不会复活录制。
        if room.encoding_active:
            entry["encoding_active"] = room.encoding_active
        if room.encoding_requested:
            entry["encoding_requested"] = room.encoding_requested
        return entry

    def save_rooms(self) -> int:
        """Persist the current room list atomically (debounced 1s, fsync every N writes).

        Writes to a temporary file first, then renames it into place.
        Keeps a .bak copy of the previous config so load_rooms can recover
        from a corrupt primary file.

        Returns number of rooms queued for save.
        """
        with self._lock:
            rooms_copy = [self._serialize_room(room) for room in self._rooms.values()]
            count = len(rooms_copy)
            data = {
                "version": 2,
                "saved_at": datetime.now().isoformat(timespec="seconds"),
                "rooms": rooms_copy,
            }
            self._pending_save_payload = data
            self._pending_save_count = count
            timer = getattr(self, "_save_rooms_timer", None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception as exc:
                    _log.debug("cancel save_rooms timer failed: %s", exc)
            timer = threading.Timer(1.0, self._flush_save_rooms)
            timer.daemon = True
            self._save_rooms_timer = timer
            timer.start()
        return count

    def flush_save_rooms(self) -> int:
        """Cancel debounce and flush immediately (tests / shutdown)."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).flush_save_rooms(self))
        timer = getattr(self, "_save_rooms_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception as exc:
                _log.debug("cancel save_rooms timer failed: %s", exc)
            self._save_rooms_timer = None
        return self._flush_save_rooms()

    def _flush_save_rooms(self) -> int:
        """写出合并后的房间配置。"""
        import json

        self._save_rooms_timer = None
        data = getattr(self, "_pending_save_payload", None)
        count = int(getattr(self, "_pending_save_count", 0) or 0)
        self._pending_save_payload = None
        if data is None:
            return 0

        path = self._config_file_path()
        tmp_path = self._temp_config_path()
        bak_path = self._backup_config_path()
        write_n = int(getattr(self, "_rooms_write_count", 0) or 0) + 1
        self._rooms_write_count = write_n
        do_fsync = write_n % 5 == 0

        try:
            with _ROOMS_PERSIST_LOCK:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    if do_fsync:
                        os.fsync(f.fileno())

                if os.path.isfile(path):
                    try:
                        os.replace(path, bak_path)
                    except Exception as exc:
                        _log.warning("Failed to create config backup: %s", exc)

                os.replace(tmp_path, path)
            _log.info("Saved %d rooms to %s", count, path)
            return count
        except Exception as exc:
            _log.error("Failed to save rooms: %s", exc)
            return 0

    def _load_json_file(self, path: str) -> dict[str, Any] | None:
        """Load and parse a JSON config file. Returns None on any failure."""
        import json
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception as exc:
            _log.debug("Failed to load JSON from %s: %s", path, exc)
            return None

    def load_rooms(self) -> int:
        """Load rooms from the persisted config.

        If the primary config file is missing or corrupt, attempts to fall
        back to the .bak copy. Returns number of loaded rooms.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).load_rooms(self))
        path = self._config_file_path()
        bak_path = self._backup_config_path()

        data = self._load_json_file(path)
        if data is None and os.path.isfile(bak_path):
            _log.warning("Primary config missing or corrupt, trying backup: %s", bak_path)
            data = self._load_json_file(bak_path)

        if data is None:
            if not os.path.isfile(path):
                _log.info("No saved room config at %s", path)
            else:
                _log.warning("Failed to load rooms from %s and backup is unavailable", path)
            return 0

        rooms = data.get("rooms", []) if isinstance(data, dict) else []
        if not isinstance(rooms, list):
            return 0

        loaded = 0
        self._batch_loading = True
        for item in rooms:
            if not isinstance(item, dict):
                continue
            url = item.get("url", "").strip()
            if not url:
                continue
            room = self.add_room(url)
            if room is None:
                continue
            loaded += 1
            # 恢复用户偏好配置(向后兼容:缺失字段保持 RoomSession 默认值)
            # 选区 mark_in/mark_out 为会话级瞬时状态，即使历史配置中存在也予以忽略
            if "include_in_cut" in item:
                room.include_in_cut = bool(item["include_in_cut"])
            if "preview_muted" in item:
                room.preview_muted = bool(item["preview_muted"])
            # 恢复平台与主播名/标题记忆
            if "platform" in item and item["platform"]:
                room.platform = str(item["platform"])
            if "platform_name" in item and item["platform_name"]:
                room.platform_name = str(item["platform_name"])
            if "streamer_name" in item and item["streamer_name"]:
                room.streamer_name = str(item["streamer_name"])
            if "stream_title" in item and item["stream_title"]:
                room.stream_title = str(item["stream_title"])
            if "recording_id" in item and item["recording_id"]:
                room.recording_id = str(item["recording_id"])

        self._batch_loading = False
        self.save_rooms()
        _log.info("Loaded %d rooms from %s", loaded, path)
        return loaded

    # ── Connection ───────────────────────────────────────────

    def connect_room(self, room_id: str, *, async_mode: bool = False,
                     quality_preset: str = "原画") -> bool:
        """Connect a room to its live stream.

        Args:
            room_id: The room identifier.
            async_mode: If True, parsing runs in a background thread and
                ``room_connect_finished`` is emitted on completion.

        Returns:
            For sync mode: True if connected successfully.
            For async mode: True if the background job was launched.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).connect_room(self, room_id=room_id, async_mode=async_mode, quality_preset=quality_preset))
        room = self.get_room(room_id)
        if room is None:
            return False
        # 新连接开始时清空上一会话遗留的选区与墙钟戳
        room.mark_in = None
        room.mark_out = None
        room.mark_in_wallclock = None
        room.mark_out_wallclock = None

        if async_mode:
            return self._connect_room_async(room, quality_preset=quality_preset)
        return self._connect_room_sync(room, quality_preset=quality_preset)

    def _connect_room_sync(self, room: RoomSession, quality_preset: str = "原画") -> bool:
        try:
            cfg = load_config()
            if (
                self._pipeline_component_enabled("unified_resolver_v2", room, cfg)
                and self._pipeline_component_enabled("media_probe_v2", room, cfg)
                and self._pipeline_component_enabled("stream_lease_v2", room, cfg)
            ):
                info = self._resolve_v2_stream_info(room, cfg, quality_preset=quality_preset)
                return bool(info and self._apply_stream_info(room, info))
        except Exception as exc:
            room.set_error(f"V2 直播流连接失败: {exc}")
            return False
        info = parse_stream(room.room_url)
        if info.is_live and quality_preset:
            stream_url, selected_quality = select_quality(info, quality_preset)
            if stream_url:
                info.stream_url = stream_url
                info.selected_quality = selected_quality
        return self._apply_stream_info(room, info)

    def _connect_room_async(self, room: RoomSession, quality_preset: str = "原画") -> bool:
        if room.room_id in self._connect_jobs:
            return False  # Already connecting

        room.is_connecting = True
        room.last_error = ""

        job = _ConnectJob(room.room_id, room.room_url, quality_preset)
        self._connect_jobs[room.room_id] = job

        def _run() -> None:
            try:
                cfg = load_config()
                if (
                    self._pipeline_component_enabled("unified_resolver_v2", room, cfg)
                    and self._pipeline_component_enabled("media_probe_v2", room, cfg)
                    and self._pipeline_component_enabled("stream_lease_v2", room, cfg)
                ):
                    info = self._resolve_v2_stream_info(
                        room,
                        cfg,
                        quality_preset=job.quality_preset,
                        cancellation=job.cancel,
                    )
                    result: tuple[str, bool, str, object | None] = (
                        room.room_id,
                        bool(info),
                        "" if info else (room.last_error or "V2 直播流连接失败"),
                        info,
                    )
                else:
                    result = job.run()
            except Exception as exc:
                result = (room.room_id, False, str(exc), None)
            self.submit(self._on_connect_finished, *result)

        self._submit_worker(_run)
        return True

    def _on_connect_finished(self, room_id: str, success: bool, error: str,
                             info: StreamInfo | None) -> None:
        self._connect_jobs.pop(room_id, None)
        room = self.get_room(room_id)
        if room is None or room.disconnect_requested:
            return

        if success and info is not None:
            # Reuse the StreamInfo parsed in the worker thread — no second HTTP request.
            self._apply_stream_info(room, info)
            # 异步探测分辨率/帧率回填详情面板（原详情面板"帧率"恒为 --）。
            if info.stream_url:
                from lsc.platforms.capabilities import (
                    get_platform_capabilities,
                    uses_ingest_probe,
                )

                if not uses_ingest_probe(get_platform_capabilities(info.platform)):
                    self._probe_metadata_async(room_id, info.stream_url)
        else:
            room.set_error(error or "连接失败")

        self.bus.emit("room_connect_finished", room_id, success, error)

    def _probe_metadata_async(self, room_id: str, stream_url: str) -> None:
        """启动后台 ffprobe 探测直播流分辨率/帧率，结果回填 RoomSession。"""
        room = self.get_room(room_id)
        if room is None or room.controller is None:
            return
        # 若已有探测在跑，先取消旧的
        existing = self._metadata_probe_jobs.pop(room_id, None)
        if existing is not None:
            existing.cancel.set()
        job = _MetadataProbeJob(room_id, stream_url, room.controller)
        self._metadata_probe_jobs[room_id] = job

        def _run() -> None:
            result = job.run()
            if result is not None:
                self.submit(self._on_probe_finished, *result)

        self._submit_worker(_run)

    def _on_probe_finished(self, room_id: str, resolution: str, fps: str) -> None:
        """ffprobe 探测完成回调（主线程执行）：回填分辨率/帧率并刷新 UI。"""
        self._metadata_probe_jobs.pop(room_id, None)
        room = self.get_room(room_id)
        if room is None:
            return
        room.stream_resolution = resolution
        room.stream_fps = fps
        self._dirty_connection = True


    def _apply_stream_info(self, room: RoomSession, info: StreamInfo) -> bool:
        """Apply parsed StreamInfo to room session and controller."""
        room.apply_stream_info(info)
        raw_context = getattr(info, "raw", {}) or {}
        if isinstance(raw_context, dict):
            context = raw_context.get("network_context")
            if isinstance(context, dict):
                room.network_context = dict(context)
        room.preview_error = ""
        # Mark state changed for UI refresh
        self._dirty_connection = True
        if not info.is_live or not info.stream_url:
            room.set_error(info.error or "连接失败")
            return False
        controller = room.controller
        if controller is not None:
            legacy_info = info.to_legacy_dict()
            controller.stream_url = info.stream_url
            controller.input_args = legacy_info.get("_inputArgs", [])
            controller.selected_quality = legacy_info.get("selectedQuality", info.selected_quality)
        # 成功解析出主播名和平台后，自动保存记忆
        self.save_rooms()
        return True

    def _cancel_connect_worker(self, room_id: str) -> None:
        """取消进行中的异步连接 worker,避免其完成后回写覆盖用户的断开/删除意图。"""
        job = self._connect_jobs.pop(room_id, None)
        if job is not None:
            job.cancel.set()

    def _cancel_reconnect_thread(self, room_id: str) -> None:
        """取消后台重连线程，防止断开/删除后重连线程继续修改房间状态。"""
        room = self.get_room(room_id)
        if room is None:
            return
        room._cancel_reconnect.set()
        room.is_reconnecting = False
        room.reconnect_next_attempt_at = 0.0
        t = getattr(room, '_reconnect_thread', None)
        if t is not None:
            try:
                if hasattr(t, 'is_alive') and t.is_alive():
                    t.join(timeout=2.0)
            except Exception as exc:
                _log.debug("操作异常（已忽略）: %s", exc)
        room._reconnect_thread = None

    def disconnect_room(self, room_id: str) -> bool:
        """Disconnect a room from its live stream.

        Cancels any pending async connection, stops the preview if active,
        stops recording if active (non-blocking), cancels background reconnect,
        and clears all connection-related state. The room object itself is
        retained so the user can reconnect later.

        Returns:
            True if the room was found and disconnected.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).disconnect_room(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None:
            return False
        # 先取消进行中的连接,否则 worker 跑完会通过 _on_connect_finished 把
        # is_connected 重新置 True,覆盖用户的断开意图。
        self._cancel_connect_worker(room_id)
        # 取消后台重连线程，防止断开后重连线程继续修改房间状态
        self._cancel_reconnect_thread(room_id)
        if room.preview_enabled:
            self.stop_preview(room_id)
        # 非阻塞停止录制，避免阻塞 Qt 主线程
        if room.is_recording:
            controller = room.controller
            if controller is not None:
                try:
                    controller.stop_recording_async()
                except Exception as exc:
                    _log.debug("操作异常（已忽略）: %s", exc)
        # 重置所有状态
        room.is_connected = False
        room.is_connecting = False
        room.is_recording = False
        room.is_reconnecting = False
        room.reconnect_attempts = 0
        room.reconnect_next_attempt_at = 0.0
        room.preview_error = ""
        room.last_error = ""
        # 断开连接时清空时间线选区与单调时钟戳
        room.mark_in = None
        room.mark_out = None
        room.mark_in_wallclock = None
        room.mark_out_wallclock = None
        return True

    # ── Preview ──────────────────────────────────────────────

    def get_active_preview_count(self) -> int:
        """Return the number of rooms with an enabled, un-paused preview."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).get_active_preview_count(self))
        return sum(1 for r in self._rooms.values()
                   if r.preview_enabled and not r.preview_paused)

    def start_preview(self, room_id: str) -> bool:
        """Enable preview playback for a connected room.

        A preview widget is created lazily on first use. The method enforces
        ``MAX_CONCURRENT_PREVIEWS``; if the limit is reached the request is
        rejected and an error is set on the room.

        Returns:
            True if the preview was started; False if the room is not
            connected, the widget could not be created, or the concurrency
            limit was reached.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).start_preview(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None or not room.is_connected:
            return False

        # Enforce preview concurrency limit
        max_previews = _get_configured_max_previews()
        if self.get_active_preview_count() >= max_previews:
            _log.warning("Preview limit reached (%d), cannot start more", max_previews)
            room.preview_error = f"预览数已达上限 ({max_previews})"
            return False

        # Lazy creation: only create the mpv widget when the user actually
        # wants to preview this room.
        if room.preview_widget is None:
            try:
                room.preview_widget = self._create_preview()
            except Exception as exc:
                _log.warning("Preview widget creation failed: %s", exc)
                room.preview_error = "无法创建预览组件"
                return False

        # 如果组件创建成功但后端（libmpv）未初始化，提前失败并给出友好提示
        is_available_fn = getattr(room.preview_widget, "is_available", None)
        if callable(is_available_fn) and not is_available_fn():
            room.preview_error = getattr(room.preview_widget, "init_error", lambda: "预览初始化失败")()
            return False

        room.preview_enabled = True
        room.preview_paused = False
        room.preview_error = ""

        # 播放交由调用方在 widget 嵌入卡片并 reparent/rebind 后触发
        # （见 play_preview_stream）。此处不抢跑播放：mpv 若绑定到尚未稳定的
        # HWND，reparent 后句柄变更会导致首帧渲染丢失、画面黑屏。
        return True

    def play_preview_stream(self, room_id: str) -> None:
        """在 widget 嵌入卡片并完成 rebind 后播放直播流。

        ``start_preview`` 仅创建 widget 并置状态，真正的 ``mpv.play`` 必须在
        reparent/rebind 之后再触发，否则在 Windows 上 reparent 改变 HWND 会让
        绑定到旧句柄的播放请求失效，表现为预览黑屏。本方法封装了
        ``_play_stream``，供 ``MultiRoomPage._on_preview`` 在延迟回调中调用。
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).play_preview_stream(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None:
            return
        if not room.preview_enabled:
            return
        self._play_stream(room)

    def pause_preview(self, room_id: str) -> bool:
        """Pause the preview widget without tearing down the mpv instance.

        Returns:
            True if the room's preview was paused; False if the room or
            preview does not exist.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).pause_preview(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None or not room.preview_enabled:
            return False
        room.preview_paused = True

        widget = room.preview_widget
        if widget is not None:
            widget.pause()
        return True

    def resume_preview(self, room_id: str) -> bool:
        """Resume a previously paused preview widget.

        Returns:
            True if the room's preview was resumed; False if the room or
            preview does not exist.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).resume_preview(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None or not room.preview_enabled:
            return False
        room.preview_paused = False

        widget = room.preview_widget
        if widget is not None:
            widget.resume()
        return True

    def stop_preview(self, room_id: str) -> bool:
        """Stop preview playback and release the preview widget.

        The underlying mpv instance is stopped but retained on the room so
        that a subsequent ``start_preview`` can resume without a full
        re-creation.

        Returns:
            True if the room's preview was stopped; False if the room does
            not exist.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).stop_preview(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None:
            return False
        room.preview_enabled = False
        room.preview_paused = False

        widget = room.preview_widget
        if widget is not None:
            widget.stop()
        return True

    def set_preview_muted(self, room_id: str, muted: bool) -> None:
        """Set the mute state of the room's preview widget.

        The preference is also persisted on ``RoomSession.preview_muted`` so
        it survives across preview stop/start cycles.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).set_preview_muted(self, room_id=room_id, muted=muted))
        room = self.get_room(room_id)
        if room is None:
            return
        room.preview_muted = muted

        # Pass mute state to mpv widget
        widget = room.preview_widget
        if widget is not None:
            widget.set_muted(muted)

    def seek_preview(self, room_id: str, seconds: float) -> bool:
        """Seek the room's preview widget to an absolute position.

        Also updates ``controller.current_sec`` so the timeline reflects
        the new position immediately even before the next widget callback.
        Returns False if the room or preview widget does not exist.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).seek_preview(self, room_id=room_id, seconds=seconds))
        room = self.get_room(room_id)
        if room is None:
            return False
        controller = room.controller
        if controller is not None:
            controller.current_sec = max(0.0, float(seconds))
        widget = room.preview_widget
        if widget is None:
            return False
        seek_fn = getattr(widget, "seek", None)
        if callable(seek_fn):
            seek_fn(seconds)
        return True

    def get_preview_position(self, room_id: str) -> float:
        """Return the current playback position of the room's preview widget.

        Falls back to ``controller.current_sec`` when the widget is not
        available or reports no position (e.g. live streams).
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).get_preview_position(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None:
            return 0.0
        widget = room.preview_widget
        if widget is not None:
            pos_fn = getattr(widget, "time_pos", None)
            if callable(pos_fn):
                try:
                    pos = float(pos_fn() or 0.0)
                    if pos > 0:
                        return pos
                except Exception as exc:
                    _log.debug("操作异常（已忽略）: %s", exc)
        controller = room.controller
        if controller is not None:
            return float(getattr(controller, "current_sec", 0.0) or 0.0)
        return 0.0

    def get_preview_duration(self, room_id: str) -> float:
        """Return the duration reported by the preview widget.

        For live streams mpv may report 0; callers should fall back to
        ``controller.total_sec`` in that case.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).get_preview_duration(self, room_id=room_id))
        room = self.get_room(room_id)
        if room is None:
            return 0.0
        widget = room.preview_widget
        if widget is not None:
            dur_fn = getattr(widget, "duration", None)
            if callable(dur_fn):
                try:
                    return float(dur_fn() or 0.0)
                except Exception as exc:
                    _log.debug("操作异常（已忽略）: %s", exc)
        return 0.0

    def align_previews_to_live(self) -> int:
        """Seek every active preview to its live edge (latest position).

        This gives users a one-click way to re-synchronise all multi-room
        previews to "now" after seeking backwards in one of them. Returns
        the number of previews that were aligned.

        For live streams the duration reported by mpv is often 0, so we use
        the maximum current playback position across all selected previews as
        the live edge target instead.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).align_previews_to_live(self))
        candidate_positions: list[float] = []
        active_rooms: list[RoomSession] = []
        for room in list(self._rooms.values()):
            if not room.preview_enabled or room.preview_widget is None:
                continue
            active_rooms.append(room)
            pos = self.get_preview_position(room.room_id)
            if pos > 0:
                candidate_positions.append(pos)
            duration = self.get_preview_duration(room.room_id)
            if duration > 0:
                candidate_positions.append(duration)
            total = float(getattr(room.controller, "total_sec", 0) or 0)
            if total > 0:
                candidate_positions.append(total)

        if not candidate_positions:
            return 0

        target = max(candidate_positions)
        aligned = 0
        for room in active_rooms:
            self.seek_preview(room.room_id, target)
            aligned += 1
        return aligned

    # ── Range loop preview ─────────────────────────────────

    def start_range_loop(self, room_id: str, start: float, end: float) -> None:
        """循环播放 [start, end]。

        优先使用 mpv 原生 A-B 循环（精度高、无 polling 开销）；
        若预览组件不支持，则回退到 50ms 轮询检查位置并手动 seek。
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).start_range_loop(self, room_id=room_id, start=start, end=end))
        self.stop_range_loop()
        self._loop_room_id = room_id
        self._loop_start = start
        self._loop_end = end
        self.seek_preview(room_id, start)
        room = self.get_room(room_id)
        widget = room.preview_widget if room else None
        if widget is not None and hasattr(widget, "set_ab_loop"):
            try:
                self._loop_native = widget.set_ab_loop(start, end)
            except Exception:
                self._loop_native = False
        if not self._loop_native:
            self._loop_deadline = time.monotonic() + 0.05

    def stop_range_loop(self) -> None:
        """停止选区循环播放。"""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).stop_range_loop(self))
        if self._loop_native:
            room = self.get_room(self._loop_room_id or "")
            widget = room.preview_widget if room else None
            if widget is not None and hasattr(widget, "clear_ab_loop"):
                try:
                    widget.clear_ab_loop()
                except Exception as exc:
                    _log.debug("操作异常（已忽略）: %s", exc)
            self._loop_native = False
        self._loop_deadline = None
        self._loop_room_id = None

    def is_range_loop_active(self) -> bool:
        """返回当前是否正在循环试听。"""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).is_range_loop_active(self))
        return self._loop_room_id is not None

    def _on_preview_loop_tick(self) -> None:
        """循环试听的心跳：检查播放位置是否超出选区，若是则 seek 回起点。"""
        if self._loop_room_id is None:
            return
        pos = self.get_preview_position(self._loop_room_id)
        if pos >= self._loop_end or pos < self._loop_start:
            self.seek_preview(self._loop_room_id, self._loop_start)

    def seek_selected_previews(self, room_ids: list[str], seconds: float) -> None:
        """Seek the previews of every room in ``room_ids`` to ``seconds``.

        Used by the multi-room page when multiple cards are selected so a
        single timeline drag moves all selected previews at once.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).seek_selected_previews(self, room_ids=room_ids, seconds=seconds))
        for room_id in room_ids:
            self.seek_preview(room_id, seconds)

    def _play_stream(self, room: RoomSession) -> None:
        """Start playing the stream URL in the room's preview widget."""
        widget = room.preview_widget
        if widget is None:
            return

        stream_url = ""
        if room.stream_info and room.stream_info.stream_url:
            stream_url = room.stream_info.stream_url

        if not stream_url:
            return

        # Pass HTTP headers (Referer, User-Agent, etc.) so platform CDNs
        # accept the preview request — without these Douyin/Bilibili/Huya
        # streams return 403 Forbidden.
        headers = {}
        if room.stream_info and room.stream_info.headers:
            headers = dict(room.stream_info.headers)
        set_headers_fn = getattr(widget, "set_stream_headers", None)
        if callable(set_headers_fn) and headers:
            set_headers_fn(headers)

        widget.play_live(stream_url)
        widget.set_muted(room.preview_muted)

    def refresh_stream_url(self, room_id: str, *, force: bool = False,
                           _run_in_background: bool = False) -> bool:
        """Re-parse the stream to get a fresh CDN URL. Returns True on success.

        Args:
            force: If True, bypass the 30s parse cache and force a fresh
                   HTTP request. Used by MSE reconnect to avoid getting
                   a cached (possibly expired) stream URL.
            _run_in_background: 允许在后台线程直接执行（跳过 call 回编守卫），
                   与 start_recording 的 _run_in_background 语义一致——录制重连
                   落地段在 worker 池执行时 URL 刷新（10s+ 网络/探测）不能再
                   排队回编排线程阻塞全局 tick。
        """
        if (self._thread is not None and threading.current_thread() is not self._thread
                and not _run_in_background):
            return self.call(lambda: type(self).refresh_stream_url(self, room_id=room_id, force=force))
        room = self.get_room(room_id)
        if room is None:
            return False
        # 连接刚完成时复用房间级流缓存，避免预览再打一轮 10s+ 平台解析
        if not force and _room_stream_is_reusable(room):
            room.is_connected = True
            _sync_controller_stream(room)
            _log.info("refresh_stream_url reuse cached stream for %s (age<=%.0fs)", room_id, _STREAM_CACHE_REUSE_SEC)
            return True

        # Once a platform is admitted to the V2 pipeline, every refresh and
        # reconnect must keep the Resolver -> Probe -> Lease contract.  The
        # legacy branch below remains the explicit rollback path when the
        # global/platform gate is disabled; silently calling parse_stream here
        # would reintroduce an unprobed URL during recovery.
        try:
            cfg = load_config()
            use_v2 = all(
                self._pipeline_component_enabled(component, room, cfg)
                for component in (
                    "unified_resolver_v2",
                    "media_probe_v2",
                    "stream_lease_v2",
                )
            )
        except Exception as exc:
            _log.debug("V2 refresh gate lookup failed room=%s: %s", room_id, redact_text(exc))
            use_v2 = False

        if use_v2:
            try:
                info = self._resolve_v2_stream_info(
                    room,
                    cfg,
                    quality_preset=getattr(room, "selected_quality", "") or None,
                )
            except Exception as exc:
                _log.warning("V2 refresh_stream_url failed for %s: %s", room_id, redact_text(exc))
                room.set_error(redact_text(exc))
                return False
            if info is None or not info.is_live or not info.stream_url:
                _log.warning("V2 refresh_stream_url returned no playable stream for %s", room_id)
                return False
            room.apply_stream_info(info)
            _sync_controller_stream(room, info)
            return True

        try:
            # 利用 30 秒缓存避免每次预览都重新发 HTTP 请求；
            # 缓存过期或 URL 失效时自动重新解析
            info = parse_stream(room.room_url, force_refresh=force)
        except Exception as exc:
            _log.warning("refresh_stream_url failed for %s: %s", room_id, exc)
            # 解析失败但房间仍有可用缓存时，不打断连接态（预览可继续用旧 URL 尝试）
            if _room_stream_is_reusable(room) or (_get_room_stream_url(room) and not _is_stream_url_expiring(_get_room_stream_url(room))):
                room.is_connected = True
                _sync_controller_stream(room)
                _log.warning("refresh_stream_url falling back to cached stream for %s", room_id)
                return True
            return False
        if not info.is_live or not info.stream_url:
            if _get_room_stream_url(room) and not _is_stream_url_expiring(_get_room_stream_url(room)):
                room.is_connected = True
                _sync_controller_stream(room)
                _log.warning("refresh_stream_url parse offline, keep cached stream for %s", room_id)
                return True
            return False
        room.apply_stream_info(info)
        _sync_controller_stream(room, info)
        return True

    def refresh_stream_url_async(self, room_id: str, callback: Callable[[str, bool], None]) -> None:
        """Refresh stream URL in a background thread, then call callback(room_id, success)."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).refresh_stream_url_async(self, room_id=room_id, callback=callback))
        room = self.get_room(room_id)
        if room is None:
            callback(room_id, False)
            return

        cancel = threading.Event()
        key = f"_refresh_{room_id}"
        self._refresh_cancels[key] = cancel

        def _run() -> None:
            try:
                if cancel.is_set():
                    return
                ok = self.refresh_stream_url(room_id)
                if cancel.is_set():
                    return
                self.submit(callback, room_id, ok)
            finally:
                self.submit(lambda: self._refresh_cancels.pop(key, None))

        self._submit_worker(_run)

    # ── Mute ─────────────────────────────────────────────────

    def mute_room(self, room_id: str, muted: bool) -> None:
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).mute_room(self, room_id=room_id, muted=muted))
        self.set_preview_muted(room_id, muted)

    # ── Recording ────────────────────────────────────────────

    def _refresh_room_stream_for_recording(self, room: RoomSession) -> bool:
        """Refresh short-lived CDN URLs before starting FFmpeg recording."""
        try:
            cfg = load_config()
            if (
                self._pipeline_component_enabled("unified_resolver_v2", room, cfg)
                and self._pipeline_component_enabled("media_probe_v2", room, cfg)
                and self._pipeline_component_enabled("stream_lease_v2", room, cfg)
            ):
                pending = self._pending_stream_infos.pop(room.room_id, None)
                pending_lease = self._stream_leases.get(room.room_id)
                pending_manager = self._lease_managers.get(room.room_id)
                if pending is not None and pending_lease is not None and pending_manager is not None:
                    try:
                        if not pending_manager.is_expired(
                            pending_lease,
                            now=_time.monotonic(),
                        ):
                            return self._apply_stream_info(room, pending)
                    except Exception as exc:
                        _log.debug(
                            "pending V2 lease rejected room=%s: %s",
                            room.room_id,
                            exc,
                        )
                info = self._resolve_v2_stream_info(room, cfg)
                if info is None:
                    return False
                return self._apply_stream_info(room, info)
        except Exception as exc:
            room.set_error(f"V2 直播流解析失败: {exc}")
            _log.warning("V2 stream refresh failed room=%s: %s", room.room_id, exc)
            return False

        # 共享进样已在 preview-only：切录制会重建上游，强制刷流避免缓存 URL 触发 CDN 断流
        force_fresh = False
        try:
            cfg = load_config()
            if getattr(cfg, "shared_ingest_enabled", False):
                shared = get_shared_ingest_registry().get(room.room_id)
                if (
                    shared is not None
                    and not getattr(shared, "recording_active", False)
                    and not getattr(shared, "recording_failover_in_progress", False)
                    and getattr(shared, "preview_subscribers", 0) > 0
                ):
                    force_fresh = True
                    _log.info(
                        "recording force-refresh stream for %s (shared preview→recording)",
                        room.room_id,
                    )
        except Exception as exc:
            _log.debug("shared ingest force-refresh check failed: %s", exc)

        # 刚连接成功时直接复用缓存，避免录制前再解析一次（抖音/B站可达 10s+）
        if not force_fresh and _room_stream_is_reusable(room):
            room.is_connected = True
            _sync_controller_stream(room)
            _log.info(
                "recording reuse cached stream for %s (age<=%.0fs)",
                room.room_id,
                _STREAM_CACHE_REUSE_SEC,
            )
            return True

        previous_quality = room.selected_quality
        try:
            info = parse_stream(room.room_url, force_refresh=force_fresh)
            if not info or not info.stream_url or not info.is_live or _is_stream_url_expiring(info.stream_url):
                info = parse_stream(room.room_url, force_refresh=True)
        except Exception as exc:
            room.last_error = f"刷新直播流失败: {exc}"
            return False

        if info.is_live and previous_quality and previous_quality in info.quality_urls:
            info.stream_url = info.quality_urls[previous_quality]
            info.selected_quality = previous_quality

        if not info.is_live or not info.stream_url:
            message = info.error or ""
            if _is_offline_stream_info(info, message):
                room.set_error(_offline_stream_error_message(message))
            else:
                room.set_error(message or "刷新直播流失败")
            return False

        return self._apply_stream_info(room, info)

    def _resolve_v2_stream_info(
        self,
        room: RoomSession,
        cfg: Any,
        *,
        quality_preset: str | None = None,
        deadline_monotonic: float | None = None,
        cancellation: Any | None = None,
    ) -> StreamInfo | None:
        """Resolve, probe and lease a stream before it reaches FFmpeg."""
        from lsc.platforms.capabilities import uses_ingest_probe
        from lsc.platforms.lease_manager import LeaseManager
        from lsc.platforms.models import ResolveRequest
        from lsc.platforms.probe import summarize_probe_failures
        from lsc.platforms.resolver import (
            limit_probe_candidates,
            probe_candidates,
            resolve_stream_v2,
            select_ingest_lease,
            select_stream_lease,
        )

        deadline = deadline_monotonic or (_time.monotonic() + 20.0)
        result = resolve_stream_v2(
            ResolveRequest(
                source_url=room.room_url,
                requested_quality=quality_preset or room.selected_quality,
                account_ref=str(
                    getattr(room, "account_ref", "")
                    or (getattr(room, "network_context", {}) or {}).get("account_ref", "")
                    or "default"
                ),
                force_refresh=True,
                request_id=f"recording:{room.room_id}",
                deadline_monotonic=deadline,
                cancellation=cancellation,
                network_context=dict(getattr(room, "network_context", {}) or {}),
            )
        )
        credential_status = getattr(result, "credential_status", None)
        room.credential_status = str(
            getattr(credential_status, "value", credential_status)
            or "NOT_CONFIGURED"
        )
        if not result.candidates:
            message = result.error.user_message if result.error else "未找到直播流候选"
            room.set_error(message)
            return None
        capabilities = result.capabilities
        manager = self._lease_managers.setdefault(room.room_id, LeaseManager())
        probes: dict = {}
        if uses_ingest_probe(capabilities):
            lease = select_ingest_lease(
                result,
                room_id=room.room_id,
                lease_manager=manager,
                requested_quality=quality_preset or room.selected_quality,
            )
        else:
            probe_timeout = capabilities.probe_timeout_sec if capabilities else 8.0
            max_concurrency = capabilities.max_connect_concurrency if capabilities else 1
            limited = limit_probe_candidates(result.candidates, capabilities)
            if deadline_monotonic is None and int(max_concurrency or 1) <= 1:
                # Serial signed-CDN failover needs wall time for each line,
                # plus parse overhead already consumed above.
                needed = _time.monotonic() + (
                    float(probe_timeout) * max(1, len(limited))
                ) + 5.0
                deadline = max(deadline, needed)
            probes = probe_candidates(
                limited,
                ffprobe_path=getattr(cfg, "ffprobe_path", "") or "ffprobe",
                timeout_sec=probe_timeout,
                max_concurrency=max_concurrency,
                request_id=f"probe:{room.room_id}",
                deadline_monotonic=deadline,
                cancellation=cancellation,
                network_context=dict(getattr(room, "network_context", {}) or {}),
                platform=result.platform,
                account_ref=str(
                    getattr(room, "account_ref", "")
                    or (getattr(room, "network_context", {}) or {}).get("account_ref", "")
                    or "default"
                ),
            )
            lease = select_stream_lease(
                result,
                probes,
                room_id=room.room_id,
                lease_manager=manager,
                requested_quality=quality_preset or room.selected_quality,
            )
        if lease is None:
            if uses_ingest_probe(capabilities):
                message = (
                    result.error.user_message
                    if result.error and result.error.user_message
                    else "未找到可播放的直播流"
                )
            else:
                message = summarize_probe_failures(probes)
                _log.warning(
                    "V2 probe selected no lease room=%s platform=%s probes=%s",
                    room.room_id,
                    result.platform,
                    {
                        candidate_id: getattr(item, "failure_kind", "")
                        for candidate_id, item in probes.items()
                    },
                )
                _quarantine_failed_probe_candidates(room, result, probes)
            room.set_error(message)
            return None
        self._stream_leases[room.room_id] = lease
        # A V2 StreamInfo represents one probed lease, not the entire
        # resolver response. Publishing every candidate through the legacy
        # quality map lets preview code silently replace the leased URL with
        # an unprobed (and often 403ing) CDN line. Quality changes must run a
        # new resolve -> probe -> lease cycle; compatibility consumers may
        # only reuse the selected lease here.
        quality_urls = (
            {lease.candidate.quality_id: lease.candidate.url}
            if lease.candidate.quality_id
            else {}
        )
        selected_quality = lease.candidate.quality_id or room.selected_quality
        account_ref = str(
            getattr(room, "account_ref", "")
            or (getattr(room, "network_context", {}) or {}).get("account_ref", "")
            or "default"
        )
        # 先取一次探测结果再交给下面的字典：三元表达式会**先**算条件，
        # 所以把赋值写进 true 分支里、却在条件中引用它 = NameError。
        lease_probe = probes.get(lease.candidate.candidate_id)
        return StreamInfo(
            platform=result.platform,
            room_url=room.room_url,
            stream_url=lease.candidate.url,
            title=result.room_title,
            streamer=result.anchor_name,
            is_live=result.live_status == "LIVE",
            quality_urls=quality_urls,
            selected_quality=selected_quality,
            headers=dict(lease.candidate.request_headers),
            raw={
                "v2": True,
                "lease_id": lease.lease_id,
                "lease_generation": lease.generation,
                "candidate_id": lease.candidate.candidate_id,
                "candidate_cdn_id": lease.candidate.cdn_id,
                "candidate_protocol": lease.candidate.protocol,
                "candidate_quality_id": lease.candidate.quality_id,
                "account_ref": account_ref,
                "probe": lease_probe.failure_detail if lease_probe is not None else "",
                "network_context": dict(getattr(room, "network_context", {}) or {}),
            },
        )

    def _schedule_v2_lease_refresh(self, room: RoomSession) -> None:
        """Resolve/probe the next lease in the worker pool without stopping sinks.

        The current upstream keeps running while the next signed URL is
        resolved and probed.  The pending result is consumed only by the next
        reconnect/sink restart, so a successful pre-refresh cannot interrupt a
        healthy recording or preview.
        """
        room_id = room.room_id
        lease = self._stream_leases.get(room_id)
        manager = self._lease_managers.get(room_id)
        if lease is None or manager is None:
            return
        try:
            if not manager.needs_refresh(lease, now=_time.monotonic()):
                return
        except Exception as exc:
            _log.debug("lease refresh eligibility failed room=%s: %s", room_id, exc)
            return
        if room_id in self._lease_refresh_inflight:
            return
        if not self._pipeline_component_enabled("stream_lease_v2", room):
            return
        self._lease_refresh_inflight.add(room_id)
        registry = get_shared_ingest_registry()
        supervisor = registry.get_supervisor_if_exists(room_id)
        if supervisor is not None:
            supervisor.begin_refresh("LEASE_REFRESH_PROACTIVE")

        old_lease_id = str(getattr(lease, "lease_id", ""))

        def _refresh() -> None:
            cfg = load_config()
            try:
                info = self._resolve_v2_stream_info(
                    room,
                    cfg,
                    quality_preset=getattr(room, "selected_quality", "") or None,
                )
                refreshed_lease = self._stream_leases.get(room_id)
                self.submit(
                    self._finish_v2_lease_refresh,
                    room_id,
                    old_lease_id,
                    str(getattr(refreshed_lease, "lease_id", "")),
                    info,
                    None,
                )
            except Exception as exc:
                self.submit(
                    self._finish_v2_lease_refresh,
                    room_id,
                    old_lease_id,
                    "",
                    None,
                    exc,
                )

        self._submit_worker(_refresh)

    def _finish_v2_lease_refresh(
        self,
        room_id: str,
        old_lease_id: str,
        refreshed_lease_id: str,
        info: StreamInfo | None,
        error: Exception | None,
    ) -> None:
        self._lease_refresh_inflight.discard(room_id)
        supervisor = get_shared_ingest_registry().get_supervisor_if_exists(room_id)
        room = self._rooms.get(room_id)
        success = bool(info is not None and error is None and room is not None)
        # 把 `success` 隐含的 info/room 非空条件重述一遍：`bool(...)` 存进变量后
        # mypy 不再收窄，于是下一行往 `dict[str, StreamInfo]` 里写 info 会报
        # None 泄漏。写出来既不依赖 reader 记住 success 的含义，也不改行为。
        if success and room is not None and info is not None:
            current = self._stream_leases.get(room_id)
            # Resolver may have been superseded by a reconnect while the worker
            # was running.  Never overwrite a newer generation.
            current_id = str(getattr(current, "lease_id", "")) if current is not None else ""
            if current is not None and current_id == refreshed_lease_id:
                self._pending_stream_infos[room_id] = info
                success = True
            else:
                success = False
        if supervisor is not None:
            supervisor.finish_refresh(
                success,
                reason_code=(
                    "LEASE_REFRESH_READY"
                    if success
                    else "LEASE_REFRESH_FAILED"
                ),
            )
        if not success:
            _log.warning(
                "V2 lease refresh failed room=%s error=%s",
                room_id,
                redact_text(error) if error else "superseded",
            )

    def _maybe_prefetch_http_session_lease(self, room: RoomSession) -> None:
        """Parse the next signed URL before a bounded HTTP session ends."""
        ingest = get_shared_ingest_registry().get(room.room_id)
        needs = getattr(ingest, "needs_lease_prefetch", None)
        if ingest is None or not callable(needs) or not needs():
            return
        if room.room_id in self._lease_refresh_inflight:
            return
        self._lease_refresh_inflight.add(room.room_id)
        room_id = room.room_id

        def _refresh() -> None:
            ok = False
            try:
                ok = bool(self.refresh_stream_url(room_id, force=True))
            except Exception as exc:
                _log.warning(
                    "HTTP session lease prefetch failed room=%s: %s",
                    room_id,
                    redact_text(exc),
                )
            self.submit(self._finish_http_session_lease_prefetch, room_id, ok)

        self._submit_worker(_refresh)

    def _finish_http_session_lease_prefetch(self, room_id: str, ok: bool) -> None:
        self._lease_refresh_inflight.discard(room_id)
        if not ok:
            return
        room = self._rooms.get(room_id)
        ingest = get_shared_ingest_registry().get(room_id)
        stash = getattr(ingest, "stash_pending_lease", None)
        if room is None or ingest is None or not callable(stash):
            return
        info = getattr(room, "stream_info", None)
        url = str(getattr(info, "stream_url", "") or "")
        if not url:
            return
        lease = self._stream_leases.get(room_id)
        stash(
            url=url,
            headers=dict(getattr(info, "headers", {}) or {}),
            network_context=dict(getattr(room, "network_context", {}) or {}),
            lease_id=str(getattr(lease, "lease_id", "") or ""),
            generation=getattr(lease, "generation", None) if lease is not None else None,
        )
        _log.info("Room %s stashed next signed HTTP lease for rotation", room_id)

    def start_recording(self, room_id: str, output_dir: str, encoder: str, crf: int,
                        param_mode: str = "CRF 质量", bitrate: str | None = None,
                        bitrate_unit: str = "kbps",
                        resolution: str | None = None,
                        framerate: str | None = None,
                        audio_bitrate: str | None = None,
                        *, _run_in_background: bool = False) -> bool:
        """Start FFmpeg recording for a single connected room.

        The method performs a pre-flight disk-space check, refreshes the
        short-lived CDN URL, creates a per-room output sub-directory to
        avoid filename collisions in multi-room scenarios, and delegates to
        ``RecordingController.start_recording_with_crf``. On success the
        room's recording state and reconnect parameters are updated so that
        an automatic reconnect can resume if the stream drops.

        Args:
            room_id: Target room identifier.
            output_dir: Base directory for all room recordings.
            encoder: FFmpeg video encoder name (e.g. ``libx264``).
            crf: Constant Rate Factor for quality control.
            param_mode: ``"CRF 质量"`` or ``"CBR 码率"``.
            bitrate: Target bitrate string (used only in CBR mode).
            bitrate_unit: Unit for ``bitrate`` (``"kbps"`` or ``"Mbps"``).
            resolution: Optional output resolution override.
            framerate: Optional output framerate override.
            audio_bitrate: Optional audio bitrate override.

        Returns:
            True if recording started successfully.
        """
        if (self._thread is not None and threading.current_thread() is not self._thread
                and not _run_in_background):
            return self.call(lambda: type(self).start_recording(self, room_id=room_id, output_dir=output_dir, encoder=encoder, crf=crf, param_mode=param_mode, bitrate=bitrate, bitrate_unit=bitrate_unit, resolution=resolution, framerate=framerate, audio_bitrate=audio_bitrate))
        _log.info("[录制诊断] start_recording called for room_id=%s", room_id)
        # ``_run_in_background`` 由 Electron 后端的录制执行器使用：URL 刷新和
        # FFmpeg 首帧探测可能超过 10 秒，不能再排队到编排线程后触发 call 超时。
        # 读取房间引用受 _lock 保护；后续耗时工作不持锁，避免阻塞其他状态读取。
        with self._lock:
            room = self._rooms.get(room_id)
        if room is None:
            _log.warning("[录制诊断] room not found: %s", room_id)
            return False
        previous_recording_id = str(getattr(room, "recording_id", "") or "")
        keep_started_at = room.record_started_at if room.is_reconnecting else None

        def _commit_recording_epoch(media_start_mono: float | None) -> None:
            """提交新录制 epoch；重启时清除旧音频对齐，禁止复用陈旧 offset。"""
            new_recording_id = uuid4().hex
            room.recording_id = new_recording_id
            get_timeline_service().on_recording_id_change(
                room_id,
                new_recording_id,
                media_start_mono=media_start_mono,
            )
            # 录制文件时间轴换代后，旧直播预览映射不再可信；下一次预览
            # 稳定采样时重新建立 recording_local → preview_local 关系。
            clear_preview_clock = getattr(room, "clear_preview_clock", None)
            if callable(clear_preview_clock):
                clear_preview_clock()
            if previous_recording_id:
                if room.align_group_id or room.content_offset:
                    _log.warning(
                        "Room %s recording epoch changed; clearing stale alignment group %s",
                        room_id,
                        room.align_group_id,
                    )
                room.align_group_id = ""
                room.content_offset = 0.0
                room.output_bundle_dir = ""

        controller = room.controller
        if controller is None:
            _log.warning("[录制诊断] controller is None for room %s (is_connected=%s)", room_id, room.is_connected)
            room.last_error = "录制控制器未初始化"
            return False
        effective_encoder = encoder
        # 编码器解析收口到 encoder_caps（PR-2.3 / BUG-06 / BUG-05）：
        # 旧实现只对 `*nvenc*` 特判，且把结果改写成 UI 展示名（"H.264 CPU"）；
        # h264_qsv / h264_amf 完全没探测 ⇒ 设置里选了也静默回落 libx264，
        # 而 UI 仍显示用户选的那个。现在：
        #   * 解析只发生在**使用点**（此处），与 DTO 不探测的约束一致；
        #   * `actual` 是真正写进 `-c:v` 的 id，`reason` 是给人看的中文短句；
        #   * 回落不再改写成展示名 —— `_build_recording_profile` 有独立映射，
        #     改写成展示名再映射回来是同一件事的两处真相。
        requested_encoder = encoder
        effective_encoder, encoding_reason = resolve_encoder(encoder)
        if encoding_reason:
            _log.warning(
                "录制编码器回落 room=%s requested=%s actual=%s（%s）",
                room_id, requested_encoder, effective_encoder, encoding_reason,
            )
        room.encoding_requested = requested_encoder or ""
        room.encoding_active = effective_encoder or ""
        room.encoding_reason = encoding_reason or ""
        _log.info("[录制诊断] controller OK, is_connected=%s, stream_url=%s", room.is_connected, bool(getattr(controller, 'stream_url', None)))
        # 预览刷新失败可能误清 is_connected，但流缓存仍可用
        if not room.is_connected and not _heal_connected_flag(room):
            room.last_error = "房间未连接"
            return False
        # Pre-flight disk space check；重连中用 2GB 阈值，开录仍用默认 8GB/路
        _preflight_min = (
            _MIN_FREE_BYTES_WHILE_RECORDING if room.is_reconnecting else None
        )
        preflight = RecordingService.preflight_check(
            output_dir,
            concurrent_streams=1,
            min_free_bytes_per_stream=_preflight_min,
        )
        if preflight:
            # Fallback chain for unwritable / full output directories:
            #   1. If the configured dir fails, try ~/LSC/output (user home, usually writable;
            #      与 settings/handler 层默认 output_dir 同一目录，避免分裂出 ~/.lsc 孤儿目录).
            #   2. If that also fails, surface the error and abort so FFmpeg
            #      doesn't start and immediately die mid-write.
            fallback_base = os.path.join(os.path.expanduser('~'), 'LSC', 'output')
            if os.path.abspath(fallback_base) != os.path.abspath(output_dir):
                _log.warning("预检失败 %s，回退到 %s", output_dir, fallback_base)
                fallback_preflight = RecordingService.preflight_check(
                    fallback_base,
                    concurrent_streams=1,
                    min_free_bytes_per_stream=_preflight_min,
                )
                if not fallback_preflight:
                    output_dir = fallback_base
                    preflight = ""
                else:
                    _log.warning("回退目录预检也失败: %s", fallback_preflight)
            if preflight:
                room.last_error = preflight
                _log.warning("录制预检失败: %s", preflight)
                return False
        _log.info("[录制诊断] refreshing stream for recording...")
        if not self._refresh_room_stream_for_recording(room):
            _log.warning("[录制诊断] stream refresh failed, last_error=%s", room.last_error)
            return False
        stream_url = controller.stream_url
        input_args = controller.input_args
        _log.info("[录制诊断] stream refreshed, stream_url=%s", bool(stream_url))

        # 换段（重连/epoch 轮转）前把**上一段仍在 `_录制中` 的录像定稿**。
        # 实测该路径会直接开新文件、把旧文件一直留在 `_录制中`：剪映草稿守卫按文件名
        # 判"仍在录制" → 旧录像永远导不出草稿；持续分析还会每 2s 刷"跳过旧文件空扫描
        # 结果"。原先只靠"下次启动自愈"事后补救，这里在切换点即时做掉。
        # helper 内部按 mtime 静默（<3s 视为仍在写）判断，重复调用/正在录时自动跳过。
        previous_output_path = getattr(room, "record_output_path", "") or ""
        if previous_output_path:
            try:
                finalized = finalize_in_progress_recording(previous_output_path)
                if finalized:
                    _log.warning(
                        "换段：上一段录像已定稿 %s（原名含 '_录制中' 会挡住草稿导出）",
                        os.path.basename(finalized),
                    )
            except OSError as exc:
                _log.warning("换段定稿失败（不影响新录制）: %s", exc)

        # Per-room output directory: {output}/{streamer}/，已存在则复用。
        # 新开录（非重连）清掉上一场对齐组合目录，避免新录像写进旧的 A+B 文件夹。
        if room.is_reconnecting and room.reconnect_output_dir and os.path.isdir(room.reconnect_output_dir):
            room_output_dir = room.reconnect_output_dir
        else:
            if not room.is_reconnecting:
                room.output_bundle_dir = ""
            room_output_dir = _make_room_output_dir(output_dir, room)
        try:
            os.makedirs(room_output_dir, exist_ok=True)
        except OSError:
            # 默认目录不可写（如沙箱环境），回退到 ~/LSC/output
            fallback_base = os.path.join(os.path.expanduser('~'), 'LSC', 'output')
            fallback_dir = os.path.join(fallback_base, os.path.basename(room_output_dir))
            _log.warning("录制目录不可写 %s，回退到 %s", room_output_dir, fallback_dir)
            room_output_dir = fallback_dir
            try:
                os.makedirs(room_output_dir, exist_ok=True)
            except OSError as exc:
                room.last_error = f"录制目录不可写，请在设置中修改输出目录（{exc.strerror or exc}）"
                return False

        _log.info("[录制诊断] calling start_recording_with_crf, output_dir=%s", room_output_dir)
        shared_profile = self._build_recording_profile(
            effective_encoder, crf, param_mode, bitrate, bitrate_unit, resolution, framerate, audio_bitrate,
        )
        shared_output, shared_media_start, shared_error = self._start_shared_recording_if_enabled(
            room, room_output_dir, stream_url, shared_profile,
        )
        if shared_output:
            output_path = shared_output
            media_start_mono = shared_media_start
            room.is_recording = True
            room.record_output_path = output_path
            # 共享进样当前只有主录制 sink；若磁盘上确无镜像则为空串（回看退化为播主文件）。
            room.dvr_output_path = self._present_dvr_mirror(output_path)
            room.record_started_at = keep_started_at or room.record_started_at or datetime.now()
            # 共享进样模式也需要同步 controller.video_path，否则导出时找不到文件
            if controller is not None:
                controller.video_path = output_path
            room.recording_start_mono = _time.monotonic()
            room.recording_media_start_mono = media_start_mono or None
            room._first_frame_corrected = False
            room._shared_ingest_last_file_size = 0
            room._shared_ingest_stall_checks = 0
            _commit_recording_epoch(
                room.recording_media_start_mono or room.recording_start_mono
            )
            self._dirty_recording = True
            room.reconnect_output_dir = room_output_dir
            room.reconnect_encoder = effective_encoder
            room.reconnect_crf = crf
            room.reconnect_param_mode = param_mode
            room.reconnect_bitrate = bitrate or ""
            room.reconnect_bitrate_unit = bitrate_unit
            room.reconnect_resolution = resolution or ""
            room.reconnect_framerate = framerate or ""
            room.reconnect_audio_bitrate = audio_bitrate or ""
            room.reconnect_attempts = 0
            room.reconnect_next_attempt_at = 0.0
            return True
        if shared_error:
            room.last_error = shared_error
            _mark_failed_candidate(room, shared_error)
            if self._pipeline_component_enabled("ingest_supervisor_v2", room):
                # Once a room enters the V2 ownership model the supervisor is
                # the only component allowed to own its upstream and sinks.
                # Falling through to StreamCapture here reuses the candidate
                # that just failed (typically a 403/expired signature),
                # creates a second lifecycle owner and can report a false
                # recording success before that process exits.
                _log.warning(
                    "V2 shared ingest recording failed; legacy fallback is disabled: "
                    "room=%s, error=%s",
                    room_id,
                    shared_error,
                )
                room.is_recording = False
                room.record_output_path = ""
                room.dvr_output_path = ""
                room.record_started_at = None
                room.recording_start_mono = None
                room.recording_media_start_mono = None
                room.recording_id = ""
                self._dirty_recording = True
                return False
            # 共享进样只是性能优化，不应成为录制可用性的单点故障。尤其在 VMware
            # 等环境中，pipe sink 可能启动后立即退出；此时改用常规 StreamCapture。
            _log.warning(
                "shared ingest unavailable, falling back to regular recording: room=%s, error=%s",
                room_id,
                shared_error,
            )

        ok, output_path, _encoder_used, error_msg = controller.start_recording_with_crf(
            stream_url,
            room_output_dir,
            effective_encoder,
            crf,
            param_mode=param_mode,
            bitrate=bitrate,
            bitrate_unit=bitrate_unit,
            input_args=input_args or None,
            resolution=resolution,
            framerate=framerate,
            audio_bitrate=audio_bitrate,
        )
        _log.info("[录制诊断] start_recording_with_crf returned ok=%s, error_msg=%s", ok, error_msg)
        room.is_recording = ok
        room.record_output_path = output_path
        # `_encoder_used` 是 controller 实际写进 `-c:v` 的那个编码器；它可能与
        # 我们解析出的 effective_encoder 不同（controller 自己也会解析一次，
        # 且可能被测试桩替换）。以返回值回填，保证「UI 显示 = 实跑」。
        if ok and _encoder_used:
            room.encoding_active = str(_encoder_used)
        # StreamCapture 在配置允许时会追加 .dvr.mp4 镜像输出（本地回看数据源）。
        room.dvr_output_path = (
            str(getattr(controller, "dvr_output_path", "") or "") if ok else ""
        )
        room.record_started_at = (keep_started_at or room.record_started_at or datetime.now()) if ok else None
        if ok:
            room.recording_start_mono = getattr(controller, 'recording_start_mono', 0.0) or _time.monotonic()
            room.recording_media_start_mono = None
            # 重置首帧校正标记, 以便中频 tick 重新校正 (重连场景)
            room._first_frame_corrected = False
            room._shared_ingest_last_file_size = 0
            room._shared_ingest_stall_checks = 0
            _commit_recording_epoch(
                room.recording_media_start_mono or room.recording_start_mono
            )
        else:
            room.recording_start_mono = None
            room.recording_media_start_mono = None
            room.recording_id = ''
        # Mark state changed for UI refresh
        self._dirty_recording = True
        if ok:
            # Save recording params for auto-reconnect
            room.reconnect_output_dir = room_output_dir
            room.reconnect_encoder = effective_encoder
            room.reconnect_crf = crf
            room.reconnect_param_mode = param_mode
            room.reconnect_bitrate = bitrate or ""
            room.reconnect_bitrate_unit = bitrate_unit
            room.reconnect_resolution = resolution or ""
            room.reconnect_framerate = framerate or ""
            room.reconnect_audio_bitrate = audio_bitrate or ""
            room.reconnect_attempts = 0
            room.reconnect_next_attempt_at = 0.0
        if not ok:
            room.last_error = error_msg or "录制启动失败"
            # Platform policy decides family invalidation vs CDN quarantine.
            _mark_failed_candidate(room, room.last_error)
        return bool(ok)

    @staticmethod
    def _build_recording_profile(
        encoder: str,
        crf: int,
        param_mode: str = "CRF 质量",
        bitrate: str | None = None,
        bitrate_unit: str = "kbps",
        resolution: str | None = None,
        framerate: str | None = None,
        audio_bitrate: str | None = None,
    ) -> ExportProfile:
        ffmpeg_codec, _ = resolve_encoder(encoder)
        if ffmpeg_codec == "copy":
            return ExportProfile(codec="copy")

        rate_mode = {
            "自定义码率": "bitrate", "码率限制": "bitrate", "不限制": "unrestricted",
        }.get(param_mode, "crf")
        raw_bitrate = (bitrate or "8000").strip()
        unit = (bitrate_unit or "kbps").strip()
        if not raw_bitrate.endswith(("k", "K", "M", "m")):
            if unit == "Mbps":
                video_bitrate = f"{raw_bitrate}M"
            else:
                video_bitrate = f"{raw_bitrate}k"
        else:
            video_bitrate = raw_bitrate
        res = (resolution or "").replace(":", "x")
        if res in ("原画", "原始", "", "auto"):
            res = ""
        fps = 0.0
        if framerate and framerate not in ("原画", "原始", "", "auto"):
            try:
                fps = float(framerate)
            except (TypeError, ValueError):
                fps = 0.0
        return ExportProfile(
            codec=ffmpeg_codec,
            crf=crf,
            preset="medium",
            audio_bitrate=(audio_bitrate or "128k").strip() or "128k",
            rate_mode=rate_mode,
            video_bitrate=video_bitrate,
            resolution=res,
            fps=fps,
        )

    def _stop_failed_recording_keep_preview(self, room_id: str, reason: str) -> None:
        """录制启动失败后的清理：只停录制 sink，预览健康时不得连坐整房。

        共享进样契约（CLAUDE.md §7.3.3）：录制 sink 故障不得停止预览。
        旧实现三条失败路径都直接 registry.stop_room() → 清空预览订阅者并
        terminate 上游，预览-only 房间点「开始录制」失败即黑屏。这里对齐
        stop_recording 的既有守卫：仅当 ingest 已整体停止或没有预览订阅者
        时才允许 stop_room。
        """
        registry = get_shared_ingest_registry()
        ingest = registry.get(room_id)
        supervisor = registry.get_supervisor_if_exists(room_id)
        try:
            if supervisor is not None:
                supervisor.stop_recording(reason=reason)
            elif ingest is not None:
                ingest.stop_recording_sink(reason=reason)
        except Exception as exc:
            _log.warning("stop failed recording sink error room=%s: %s", room_id, exc)
        if ingest is None or ingest.is_stopped or ingest.preview_subscribers <= 0:
            registry.stop_room(room_id, reason=reason)

    def _start_shared_recording_if_enabled(
        self,
        room: RoomSession,
        room_output_dir: str,
        stream_url: str,
        profile: ExportProfile | None = None,
    ) -> tuple[str, float, str]:
        """Returns (output_path, media_start_mono, error). Empty output_path + empty error means shared not enabled."""
        try:
            cfg = load_config()
        except Exception as exc:
            _log.debug("shared ingest config unavailable: %s", exc)
            return "", 0.0, ""
        use_v2_ingest = self._pipeline_component_enabled(
            "ingest_supervisor_v2", room, cfg
        )
        use_segmented_recording = self._pipeline_component_enabled(
            "segmented_recording_v2", room, cfg
        )
        if not getattr(cfg, "shared_ingest_enabled", False) and not use_v2_ingest:
            return "", 0.0, ""

        started_at = room.record_started_at if room.is_reconnecting and room.record_started_at else datetime.now()
        if room.record_started_at is None:
            room.record_started_at = started_at
        output_path = recording_in_progress_path(room_output_dir, started_at)
        headers = {}
        if room.stream_info is not None:
            headers = dict(getattr(room.stream_info, "headers", {}) or {})

        registry = get_shared_ingest_registry()
        try:
            if use_v2_ingest:
                supervisor = registry.get_supervisor(
                    room.room_id,
                    url=stream_url,
                    headers=headers,
                    network_context=dict(getattr(room, "network_context", {}) or {}),
                    event_callback=self._on_ingest_event,
                )
                lease = self._stream_leases.get(room.room_id)
                set_lease_context = getattr(supervisor, "set_lease_context", None)
                if callable(set_lease_context) and lease is not None:
                    set_lease_context(
                        session_id=getattr(room, "recording_id", "") or room.room_id,
                        platform_id=str(
                            getattr(room, "platform", "")
                            or getattr(room, "platform_name", "")
                            or ""
                        ),
                        lease_id=getattr(lease, "lease_id", ""),
                        candidate_id=getattr(
                            getattr(lease, "candidate", None), "candidate_id", ""
                        ),
                        generation=getattr(lease, "generation", 0),
                        quality_id=str(
                            getattr(getattr(lease, "candidate", None), "quality_id", "")
                            or ""
                        ),
                        protocol=str(
                            getattr(getattr(lease, "candidate", None), "protocol", "")
                            or ""
                        ),
                        cdn_id=str(
                            getattr(getattr(lease, "candidate", None), "cdn_id", "")
                            or ""
                        ),
                        expires_at=getattr(lease, "expires_at", None),
                        refresh_at=getattr(lease, "refresh_at", None),
                    )
                    ingest = getattr(supervisor, "ingest", None)
                    bind_lease = getattr(ingest, "bind_lease", None)
                    lease_manager = self._lease_managers.get(room.room_id)
                    if callable(bind_lease) and lease_manager is not None:
                        bind_lease(lease_manager, getattr(lease, "lease_id", ""))
                # A refreshed lease must replace the remote upstream before a
                # new recording sink is attached.  Keep an existing preview
                # subscriber alive while the shared ingest swaps processes;
                # the supervisor/generation guard prevents late bytes from
                # the expired URL reaching either sink.
                existing_ingest = getattr(supervisor, "ingest", None)
                existing_context = dict(
                    getattr(existing_ingest, "network_context", {}) or {}
                )
                existing_headers = dict(getattr(existing_ingest, "headers", {}) or {})
                if (
                    existing_ingest is not None
                    and (
                        str(getattr(existing_ingest, "url", "") or "") != str(stream_url)
                        or existing_headers != headers
                        or existing_context != dict(getattr(room, "network_context", {}) or {})
                    )
                ):
                    switch_upstream = getattr(supervisor, "switch_upstream", None)
                    if callable(switch_upstream):
                        switched = switch_upstream(
                            stream_url,
                            headers=headers,
                            network_context=dict(getattr(room, "network_context", {}) or {}),
                            generation=getattr(lease, "generation", None) if lease is not None else None,
                        )
                        if not switched:
                            error = str(supervisor.health().get("last_error", "upstream switch failed"))
                            return "", 0.0, error
                if use_segmented_recording:
                    result_ok = supervisor.start_recording(
                        output_path,
                        profile=profile,
                        segmented=True,
                        platform_id=getattr(room, "platform", "") or room.platform_name,
                        canonical_room_id=getattr(room, "canonical_room_id", "") or "",
                    )
                else:
                    result_ok = supervisor.start_recording(output_path, profile=profile)
                result_error = supervisor.health().get("last_error", "")
            else:
                ingest = registry.get_or_create(
                    room.room_id,
                    url=stream_url,
                    headers=headers,
                    network_context=dict(getattr(room, "network_context", {}) or {}),
                )
                if use_segmented_recording:
                    result = ingest.start_recording(
                        output_path,
                        profile=profile,
                        segmented=True,
                        platform_id=getattr(room, "platform", "") or room.platform_name,
                        canonical_room_id=getattr(room, "canonical_room_id", "") or "",
                    )
                else:
                    result = ingest.start_recording(output_path, profile=profile)
                result_ok = result.ok
                result_error = result.error
        except Exception as exc:
            self._stop_failed_recording_keep_preview(room.room_id, "shared recording start exception")
            _log.warning("shared ingest recording failed room=%s: %s", room.room_id, exc)
            return "", 0.0, str(exc)
        if result_ok:
            ingest = registry.get(room.room_id)
            if use_segmented_recording and ingest is not None:
                room.record_manifest_path = str(
                    getattr(ingest, "recording_manifest_path", "") or ""
                )
                controller = getattr(room, "controller", None)
                if controller is not None:
                    controller.record_manifest_path = room.record_manifest_path
            # _wait_for_startup_data 已确保录制进程稳定存活 1 秒以上；
            # 此处仅检查 recording_active 作为最终确认，不再额外检�� PID，
            # 避免在 mock/测试环境中因无真实进程而误判。
            if not bool(getattr(ingest, "recording_active", False)):
                error = str(getattr(ingest, "recording_error", "") or "shared recording process is not running")
                self._stop_failed_recording_keep_preview(room.room_id, "shared recording process unavailable")
                _log.warning("shared ingest recording unusable room=%s: %s", room.room_id, error)
                return "", 0.0, error
            return output_path, getattr(ingest, "recording_media_start_mono", 0.0), ""
        self._stop_failed_recording_keep_preview(room.room_id, "shared recording start failed")
        _log.warning("shared ingest recording failed room=%s: %s", room.room_id, result_error)
        return "", 0.0, str(result_error)

    @staticmethod
    def _present_dvr_mirror(record_path: str) -> str:
        """返回实际存在于磁盘的录制镜像路径（<录像去扩展名>.dvr.mp4）。

        镜像只是「录制中本地回看」的数据源，属可选增强：定稿改名后按**新录像名**
        推导镜像名（改名动作已由 finalize_recording_file 同步完成），不存在即返回
        空串，让上层/前端回退到直接播主录制文件。
        """
        from lsc.core.recording_layout import dvr_mirror_path

        candidate = dvr_mirror_path(record_path)
        return candidate if candidate and os.path.isfile(candidate) else ""

    def _finalize_and_commit_recording(self, room: RoomSession, output_path: str) -> str:
        """停录后把「录制中」改名为时间至时间，若已对齐则搬进组合目录。

        ⚠️ 幂等性契约（P1 修复）：重试**不得累积副本**。
        原实现固定重试 3 次、每次间隔 0.15s，且每次都取 ``datetime.now()`` 作结束
        时刻；配合 ``finalize_recording_file`` 当时会在源被占用时"复制成功但删源
        失败"，每重试一次就多留一份完整录像副本（实测一次退出留 3 份 1045MB）。
        现在改为：源文件消失即视为已定稿并直接复用（幂等），并给出更长的有界等待
        窗口等并发读者（收尾分析/ffprobe）释放句柄；仍未成功则保留原「录制中」名
        并告警——宁可"没改名"也绝不留下重复副本。
        """
        if not output_path:
            return ""
        last_error: OSError | None = None
        deadline = time.monotonic() + _FINALIZE_LAYOUT_TIMEOUT_SEC
        while True:
            if not os.path.isfile(output_path):
                # 源已不在：上一轮改名已成功（或文件被外部移走）。此时不得再改名，
                # 否则会以新的结束时刻复制出第二份副本。
                committed = str(getattr(room, "record_output_path", "") or "")
                if committed and committed != output_path and os.path.isfile(committed):
                    room.dvr_output_path = self._present_dvr_mirror(committed)
                    return committed
                return output_path
            try:
                new_path = finalize_room_recording(room, output_path)
                room.record_output_path = new_path
                # 镜像随录像定稿同步改名（finalize_recording_file 内已改名），
                # 这里只把房间字段指向改名后的镜像路径；无镜像则留空串。
                room.dvr_output_path = self._present_dvr_mirror(new_path)
                controller = room.controller
                if controller is not None and getattr(controller, "video_path", None):
                    controller.video_path = new_path
                return new_path
            except OSError as exc:
                last_error = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
        _log.warning(
            "finalize recording layout failed (file may be busy) room=%s path=%s: %s",
            room.room_id,
            output_path,
            last_error,
        )
        room.record_output_path = output_path
        return output_path

    @staticmethod
    def _shared_stop_needs_deferred_merge(shared_ingest: Any) -> bool:
        """hot-failover 分段待合并 ⇒ 停止必须走 deferred 路径（CLAUDE.md §11.3）。

        合并是 concat 转码，最长达 ``_HOT_FAILOVER_MERGE_TIMEOUT_SEC``
        （1800s）；在编排线程内联执行会冻结全部 ``orchestrator.call``，
        与 2026-09-01 22:56 全房断流事故同形。无待合并分段时走原同步快路径。
        """
        try:
            return bool(list(getattr(shared_ingest, "_recording_failover_source_paths", ()) or ()))
        except Exception:
            return False

    def _stop_shared_recording_sink_and_finalize(
        self, room: RoomSession, shared_ingest: Any, reason: str
    ) -> bool:
        """共享进样：停录制 sink → 定稿 → 收紧房间状态 → 广播（每房一份实现）。

        ``stop_recording`` / ``stop_recording_async`` / ``stop_recordings`` 全部
        走这里，避免三处各写一遍导致口径漂移（批量停止曾漏掉状态翻转与广播）。

        hot-failover 待合并时不在这里合并：见 ``_shared_stop_needs_deferred_merge``，
        停 sink 与 concat 合并整体投 worker（§11.3）。
        """
        room_id = room.room_id
        registry = get_shared_ingest_registry()
        output_path = room.record_output_path or getattr(shared_ingest, "_recording_path", "")
        if self._shared_stop_needs_deferred_merge(shared_ingest):
            # §11.3：hot-failover 合并（concat 最长 1800s）绝不能占编排线程
            # ——冻结全部 orchestrator.call 与 2026-09-01 全房断流同形。
            # 停 sink + 合并 + 定稿整体投 worker；room 状态立即翻转，
            # 最终路径由 worker 定稿后经 call() 回填（同 _delayed_finalize）。
            _log.info(
                "Room %s stop recording deferred: hot-failover merge pending",
                room_id,
            )
            self._submit_worker(
                self._stop_shared_recording_merge_deferred, room_id, output_path
            )
            room.is_recording = False
            room.is_reconnecting = False
            room.record_started_at = None
            room.reconnect_attempts = 0
            room.reconnect_next_attempt_at = 0.0
            self._dirty_recording = True
            self._submit_stop_announcement(room)
            return True
        if self._pipeline_component_enabled("ingest_supervisor_v2", room):
            registry.get_supervisor(
                room_id,
                url=getattr(shared_ingest, "url", ""),
                headers=getattr(shared_ingest, "headers", {}),
                network_context=dict(getattr(room, "network_context", {}) or {}),
            ).stop_recording(reason=reason)
        else:
            shared_ingest.stop_recording_sink(reason=reason)
        if shared_ingest.is_stopped or shared_ingest.preview_subscribers <= 0:
            registry.stop_room(room_id, reason=reason)
        if output_path:
            # 三层验证（§5.1.1）：无效录像不得静默定稿上报成功
            self._validate_recording_output(room, output_path)
            output_path = self._finalize_and_commit_recording(room, output_path)
        room.is_recording = False
        room.is_reconnecting = False
        room.record_started_at = None
        room.reconnect_attempts = 0
        room.reconnect_next_attempt_at = 0.0
        self._dirty_recording = True
        if output_path:
            room.record_output_path = output_path
        self._submit_stop_announcement(room)
        return True

    def _stop_shared_recording_merge_deferred(self, room_id: str, output_path: str) -> None:
        """worker 线程完成 hot-failover 合并期间的共享录制停止与定稿。

        编排线程只翻 room 状态并立即返回；停 sink（含最长 1800s 的 concat
        合并）与定稿改名都在本线程完成，最终路径经 ``call()`` 回填后由
        后续 tick 广播。模式与 legacy 的 ``_delayed_finalize`` 一致。
        """
        try:
            registry = get_shared_ingest_registry()
            shared_ingest = registry.get(room_id)
            if shared_ingest is not None:
                shared_ingest.stop_recording_sink(
                    reason="manager stop recording (merge deferred)"
                )
                if shared_ingest.is_stopped or shared_ingest.preview_subscribers <= 0:
                    registry.stop_room(
                        room_id, reason="manager stop recording (merge deferred)"
                    )
        except Exception as exc:
            _log.warning("deferred shared recording stop failed room=%s: %s", room_id, exc)
            return
        if not output_path:
            return

        def _apply() -> None:
            room = self.get_room(room_id)
            if room is None:
                return
            # 三层验证（§5.1.1）：合并后的成品同样不得漏验
            self._validate_recording_output(room, output_path)
            final_path = self._finalize_and_commit_recording(room, output_path)
            if final_path:
                room.record_output_path = final_path

        try:
            # 只回填定稿路径（改名，内部另有 5s 有界等待），30s 余量足够。
            self.call(_apply, timeout=30.0)
        except Exception as exc:
            _log.warning("deferred shared recording finalize failed room=%s: %s", room_id, exc)

    @staticmethod
    def _validate_recording_output(room: RoomSession, output_path: str) -> bool:
        """三层验证（CLAUDE.md §5.1.1）：录制文件必须有效才算「有效录制」。

        生产停止/重连路径曾全部绕过 ``validate_recording``：0 字节 / <0.1MB /
        无视频格式头的损坏录像会被定稿改名并上报成功，用户到导出阶段才发现
        （2026-09-24 审查修复）。失败只标记错误状态并留 ERROR 日志，**不删除
        现场文件**——用户可手动修复或查看；验证自身故障同样不得阻断停止流程。
        """
        if not output_path or not os.path.isfile(output_path):
            # 路径不在（外部移动/已定稿改名）不是本层能判定的失败
            return True
        try:
            from lsc.recorder.capture import validate_recording

            valid, error = validate_recording(output_path)
        except Exception as exc:
            _log.warning("validate_recording failed room=%s: %s", room.room_id, exc)
            return True
        if not valid:
            _log.error(
                "recording output invalid room=%s path=%s: %s",
                room.room_id, output_path, error,
            )
            room.last_error = f"录制文件无效：{error}"
            return False
        return True

    def stop_recording(self, room_id: str) -> bool:
        """Stop FFmpeg recording for a room and reset reconnect state.

        Delegates to ``RecordingController.stop_recording``, clears the
        room's recording flags, and triggers an async duration probe so the
        UI can show the final clip length once FFprobe reports back.

        Returns:
            True if the controller accepted the stop request.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).stop_recording(self, room_id=room_id))
        return type(self)._stop_recording_body(self, room_id)

    def _stop_recording_body(self, room_id: str) -> bool:
        """``stop_recording`` 的实际实现（**不带 actor 门禁**）。

        单路入口 ``stop_recording`` 仍是「门禁 + 本方法」，语义与拆分前逐行一致。
        ``stop_recordings`` 在 worker 池里并发调用本方法，于是阻塞段（停 sink、
        等 FFmpeg 退出、定稿改名、ffprobe 探测）不再占编排线程。

        ⚠️ 控制器合约（2026-11-28 REC-01 线上回归）：真实
        ``HeadlessRecordingController`` 的录制归属分散在三个字段——
        ``stop_recording() -> bool``、``video_path``（录制文件）、
        ``total_sec``（时长，probe 回填）。本方法**不得**假定
        ``stop_recording()`` 返回 ``(ok, size_mb, path)`` 三元组：那样批量停止
        两路同时抛 ``cannot unpack non-iterable bool object``，房间永远停留在
        「录制中」。共享进样分支走 ``_stop_shared_recording_sink_and_finalize``。
        """
        room = self.get_room(room_id)
        if room is None:
            return False
        controller = room.controller
        registry = get_shared_ingest_registry()
        shared_ingest = registry.get(room_id)
        if shared_ingest is not None and (
            getattr(shared_ingest, "recording_active", False)
            or getattr(shared_ingest, "recording_failover_in_progress", False)
        ):
            return self._stop_shared_recording_sink_and_finalize(
                room, shared_ingest, "manager stop recording"
            )
        if controller is None:
            return False
        # 真实控制器合约：``stop_recording()`` 只回答"是否接受停止"
        # （``HeadlessRecordingController`` 返回 bool），录制文件在
        # ``controller.video_path``（停止前先取，控制器可能随后清空）。
        stopping_path = str(getattr(controller, "video_path", "") or "") or str(
            room.record_output_path or ""
        )
        ok = type(self)._controller_stop_result(controller.stop_recording())
        self._finish_recording_stop(room, stopping_path)
        self._submit_stop_announcement(room)
        return ok

    @staticmethod
    def _controller_stop_result(result: Any) -> bool:
        """把控制器停止返回值归一成 bool，**不假定形状**。

        真实 ``HeadlessRecordingController.stop_recording() -> bool``；但历史
        形态与部分测试桩/第三方控制器返回 ``(ok, size_mb, path)`` 三元组。
        REC-01 线上事故正是"按三元组解包 bool"：``cannot unpack non-iterable
        bool object`` ⇒ 停录失败、``is_recording`` 不收回、不广播。这里只读
        首项判定成败，两种形态都安全（``bool((True, 12.3, path))`` 恒 True，
        所以三元组必须先取首项，不能直接 ``bool(result)``）。
        """
        if isinstance(result, (tuple, list)):
            return bool(result[0]) if result else False
        return bool(result)

    def _finish_recording_stop(self, room: RoomSession, output_path: str) -> None:
        """控制器停止后的共用收尾：三层验证 → 定稿 → 收紧状态 → 时长探测。

        批量停止（``_run_parallel_stop`` → ``_stop_recording_body``）目前跑在
        worker 池里，任何**跨池的等待**都会把它串行化：
        * ``_finalize_and_commit_recording`` 只是本线程内的文件改名/复制；
        * ``_probe_controller_duration`` 可能把探测投到别的执行器（``submit``
          或另起线程）——实测用 ``submit`` 投探测会让 6 房 6×100ms 退化成
          ~560ms（与串行 600ms 同量级），批量并发形同失效。所以探测必须
          **非阻塞**：另起一条守护线程，收尾路径不等待它。
        """
        if output_path:
            # 三层验证（§5.1.1）：无效录像不得静默定稿上报成功
            self._validate_recording_output(room, output_path)
            output_path = self._finalize_and_commit_recording(room, output_path)
        room.is_recording = False
        room.is_reconnecting = False
        room.record_started_at = None
        room.reconnect_attempts = 0
        room.reconnect_next_attempt_at = 0.0
        # Mark state changed for UI refresh
        self._dirty_recording = True
        if output_path:
            room.record_output_path = output_path
            self._probe_controller_duration(room.controller)

    def _submit_stop_announcement(self, room: RoomSession) -> None:
        """把 ``recording_stopped`` 广播投回编排线程（EventBus 只允许在那里 emit）。

        停止的阻塞段现在跑在 worker 池（REC-01 批量并发）或调用方线程上，
        而 ``EventBus.emit`` 有线程门禁：直接在 worker 里 emit 会抛
        ``must run on orchestrator thread``，广播被吞掉、前端永远收不到
        ``recording_stopped``。这里用 ``submit`` 投递（非阻塞、不带等待），
        房间状态已经收紧，广播属尽力而为。
        """
        if self._thread is not None and threading.current_thread() is self._thread:
            self._announce_recording_stopped(room)
            return
        try:
            self.submit(type(self)._announce_recording_stopped, self, room)
        except Exception as exc:  # noqa: BLE001 - 投递失败不得回滚已完成的停止
            _log.debug(
                "recording_stopped submit failed room=%s: %s", room.room_id, exc
            )

    def _announce_recording_stopped(self, room: RoomSession) -> None:
        """管理端停录成功后广播 ``recording_stopped``（每房一次）。

        前端 ``useWebSocket`` 收到本事件才收回 ``is_recording``；批量停止此前
        既不广播、``is_recording`` 也没收回，房间卡片就一直显示「录制中」。
        ``reason`` 用 ``manager_stop``：与断流/磁盘满等被动停止区分，前端对
        该事件只处理 ``disk_full`` 的强提示，管理端停止不额外弹警告。

        广播失败只记 debug —— 房间状态已经收紧，广播属尽力而为。
        """
        try:
            self.bus.emit("recording_stopped", room.room_id, "manager_stop", "")
        except Exception as exc:  # noqa: BLE001 - 广播失败不得回滚已完成的停止
            _log.debug("recording_stopped emit failed room=%s: %s", room.room_id, exc)

    @staticmethod
    def _probe_controller_duration(controller: Any) -> None:
        """停录后探测真实时长，回填 ``controller.total_sec``（既有语义）。

        ⚠️ 必须**非阻塞**：批量停止跑在 ``_batch_stop_pool`` 的 worker 上，
        若探测走 ``self.submit``（编排线程执行）或任何跨池等待，6 房停止会被
        重新串行化（实测 6×100ms 从 ~200ms 退化到 ~560ms，与串行 600ms 同量级）。
        这里另起一条守护线程，收尾路径立即返回；``total_sec`` 由回调异步回填。

        没有探测能力的控制器（如测试桩）直接跳过：真实
        ``HeadlessRecordingController`` 也不定义 ``probe_video_duration``，
        时长的权威来源是 ``get_recording_duration()`` 与 ``total_sec``。
        """
        probe_fn = getattr(controller, "probe_video_duration", None)
        if not callable(probe_fn):
            return

        def _on_probed(duration: float) -> None:
            if duration > 0:
                controller.total_sec = int(duration)

        def _probe() -> None:
            try:
                probe_fn(on_probed=_on_probed)
            except Exception as exc:  # noqa: BLE001 - 探测失败不影响已完成的停止
                _log.debug("probe_video_duration failed: %s", exc)

        threading.Thread(
            target=_probe, name="rec-duration-probe", daemon=True
        ).start()

    def stop_recording_async(self, room_id: str) -> bool:
        """Non-blocking stop: marks state immediately, FFmpeg cleaned up in background.

        Avoids blocking the Qt main thread for up to 13 seconds (5+3+5 three-level stop).
        The caller can continue immediately; FFmpeg is cleaned up in a background thread.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).stop_recording_async(self, room_id=room_id))
        return type(self)._stop_recording_async_body(self, room_id)

    def _stop_recording_async_body(self, room_id: str) -> bool:
        """``stop_recording_async`` 的实际实现（**不带 actor 门禁**）。

        与 ``_stop_recording_body`` 同一拆分口径：批量停止在 worker 池里并发调用，
        单路入口语义不变。
        """
        room = self.get_room(room_id)
        if room is None:
            return False
        controller = room.controller
        shared_ingest = get_shared_ingest_registry().get(room_id)
        if shared_ingest is not None and (
            getattr(shared_ingest, "recording_active", False)
            or getattr(shared_ingest, "recording_failover_in_progress", False)
        ):
            if self._shared_stop_needs_deferred_merge(shared_ingest):
                # 同 stop_recording：合并不占编排线程（§11.3）。async 变体的
                # 语义本来就是非阻塞，deferred 只是把 sink 停止也一并后移。
                _log.info(
                    "Room %s async stop recording deferred: hot-failover merge pending",
                    room.room_id,
                )
            # 停 sink / 定稿 / 状态翻转 / 广播与同步变体共享同一份实现。
            return self._stop_shared_recording_sink_and_finalize(
                room, shared_ingest, "manager async stop recording"
            )
        if controller is None:
            return False
        output_path = room.record_output_path or ""
        started_at = room.record_started_at
        bundle_dir = getattr(room, "output_bundle_dir", "") or ""
        if not room.is_recording:
            # 没在录（也从未有录制文件）的房间：停止是空操作，如实回 False。
            # 否则"启动失败 → 批量停止"会把它报成停止成功，掩盖启动失败。
            # 判断放在调控制器之前，避免"先停再判"的竞态。
            return False
        controller.stop_recording_async()
        room.is_recording = False
        room.is_reconnecting = False
        room.record_started_at = None
        room.reconnect_attempts = 0
        room.reconnect_next_attempt_at = 0.0
        self._dirty_recording = True
        if output_path:
            room.record_output_path = output_path
            def _delayed_finalize() -> None:
                time.sleep(1.5)

                def _apply() -> bool:
                    room2 = self.get_room(room_id)
                    if room2 is None:
                        return False
                    if room2.record_started_at is None:
                        room2.record_started_at = started_at
                    if bundle_dir and not getattr(room2, "output_bundle_dir", ""):
                        room2.output_bundle_dir = bundle_dir
                    # 三层验证（§5.1.1）：异步定稿路径同样不得漏验
                    self._validate_recording_output(room2, output_path)
                    self._finalize_and_commit_recording(room2, output_path)
                    room2.record_started_at = None
                    return True

                try:
                    self.call(_apply)
                except Exception as exc:
                    _log.warning("delayed recording finalize failed room=%s: %s", room_id, exc)

            self._submit_worker(_delayed_finalize)
            self._probe_controller_duration(controller)
        self._submit_stop_announcement(room)
        return True

    def start_recording_all(self, output_dir: str, encoder: str, crf: int,
                            param_mode: str = "CRF 质量", bitrate: str | None = None,
                            bitrate_unit: str = "kbps",
                            resolution: str | None = None,
                            framerate: str | None = None,
                            audio_bitrate: str | None = None) -> dict[str, bool]:
        """Start recording on every managed room (synchronous, blocking).

        `resolution` / `framerate` / `audio_bitrate` 与单房 `start_recording`
        同口径透传（旧实现丢掉了这三项 ⇒ 批量产物与弹窗规格不一致）。
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).start_recording_all(
                self, output_dir=output_dir, encoder=encoder, crf=crf,
                param_mode=param_mode, bitrate=bitrate, bitrate_unit=bitrate_unit,
                resolution=resolution, framerate=framerate,
                audio_bitrate=audio_bitrate,
            ))
        rooms = self.list_rooms()
        # Pre-flight: ensure disk space scales with concurrent stream count.
        if rooms:
            preflight = RecordingService.preflight_check(
                output_dir, concurrent_streams=len(rooms)
            )
            if preflight:
                _log.warning("批量录制预检失败: %s", preflight)
                return {r.room_id: False for r in rooms}
        if not rooms:
            return {}
        with ThreadPoolExecutor(max_workers=min(12, len(rooms))) as pool:
            futures = {
                pool.submit(
                    self.start_recording,
                    room.room_id,
                    output_dir,
                    encoder,
                    crf,
                    param_mode=param_mode,
                    bitrate=bitrate,
                    bitrate_unit=bitrate_unit,
                    resolution=resolution,
                    framerate=framerate,
                    audio_bitrate=audio_bitrate,
                    _run_in_background=True,
                ): room.room_id
                for room in rooms
            }
            results: dict[str, bool] = {}
            for future in as_completed(futures):
                room_id = futures[future]
                try:
                    results[room_id] = bool(future.result())
                except Exception as exc:
                    _log.error("Batch recording room failed: room_id=%s, error=%s", room_id, exc)
                    results[room_id] = False
            return results

    def start_recording_all_async(self, output_dir: str, encoder: str, crf: int,
                                  param_mode: str = "CRF 质量", bitrate: str | None = None,
                                  bitrate_unit: str = "kbps",
                                  resolution: str | None = None,
                                  framerate: str | None = None,
                                  audio_bitrate: str | None = None) -> bool:
        """Start recording on all connected rooms without blocking the caller thread.

        Pre-flight disk space check runs synchronously on the caller thread;
        if it fails, returns False and emits no signals. Otherwise a
        background worker iterates over rooms, emitting
        ``batch_record_progress`` per room and ``batch_record_finished``
        when done.

        Returns True if the worker was started, False on pre-flight failure
        or if a batch is already running.
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).start_recording_all_async(
                self, output_dir=output_dir, encoder=encoder, crf=crf,
                param_mode=param_mode, bitrate=bitrate, bitrate_unit=bitrate_unit,
                resolution=resolution, framerate=framerate,
                audio_bitrate=audio_bitrate,
            ))
        if self._batch_record_job is not None:
            _log.warning("批量录制已在进行中，忽略重复请求")
            return False

        rooms = self.list_rooms()
        if not rooms:
            return False

        # Pre-flight: ensure disk space scales with concurrent stream count.
        preflight = RecordingService.preflight_check(
            output_dir, concurrent_streams=len(rooms)
        )
        if preflight:
            _log.warning("批量录制预检失败: %s", preflight)
            return False

        room_ids = [r.room_id for r in rooms]
        job = _BatchRecordJob(
            self,
            room_ids,
            output_dir,
            encoder,
            crf,
            param_mode=param_mode,
            bitrate=bitrate,
            bitrate_unit=bitrate_unit,
            resolution=resolution,
            framerate=framerate,
            audio_bitrate=audio_bitrate,
        )
        self._batch_record_job = job
        self._submit_worker(job.run)
        return True

    def stop_recordings(
        self,
        room_ids: Iterable[str],
        *,
        max_concurrency: int = _BATCH_STOP_MAX_CONCURRENCY,
    ) -> dict[str, bool]:
        """Stop several rooms' recordings with bounded parallelism (REC-01).

        为什么不能只靠「调用方并发 call()」：``RoomOrchestrator`` 是**单线程
        actor**，每个 ``call()`` 都在同一条编排线程上串行执行；而
        ``_stop_recording_body`` 里的阻塞段（``stop_recording_sink`` 的三级优雅
        停止 + join 线程、定稿改名、ffprobe）是就地跑的。实测 6 房 × 100ms：
        串行 594ms，6 个线程各自 call() 并发等待 610ms —— 完全没提速。
        所以真正要做的是**把阻塞段挪出编排线程**：

        1. 在编排线程上**一次**做完全部房间的状态翻转与派发（廉价、无阻塞）；
        2. 每个房间的实际停止投 worker 池并发执行，并发度受
           ``max_concurrency`` 约束；
        3. 定稿改名这类需要房间权威状态的操作由 worker 内部经 ``self.call``
           回编排线程（``_finalize_and_commit_recording`` 本来就在 actor 上跑）。

        语义保证（与逐房调用 ``stop_recording`` 完全一致）：
        * 幂等 —— 已停止的房间返回 False，不重复定稿；
        * 录制文件三层验证 / 定稿 / 状态广播全部复用同一份代码；
        * **部分失败不中断其余**：每房结果独立收集，单房抛异常只记 ERROR 并置
          False，其余照常跑完；
        * 返回 ``{room_id: bool}``，顺序与入参去重后的顺序一致。

        Args:
            room_ids: 要停止的房间 id；重复项自动去重。
            max_concurrency: 并发上限（默认 ``_BATCH_STOP_MAX_CONCURRENCY``）。

        Returns:
            每房结果；未知房间（含 ``None``/``""`` 等非法 id）返回 False。
        """
        wanted = type(self)._normalize_room_ids(room_ids)
        if not wanted:
            return {}

        # 在编排线程上被调用时**不得等待 worker**：worker 里的
        # ``_stop_recording_body`` 会经 ``self.call`` 回 actor 读房间/定稿，
        # actor 若在这里 join worker 就是互相等待的死锁。此时退回逐房内联
        # 执行（= 改造前的行为，语义正确，只是不快）。生产路径不经过这里。
        if self._thread is not None and threading.current_thread() is self._thread:
            return {
                room_id: type(self)._stop_recording_body(self, room_id)
                for room_id in wanted
            }

        limit = max(1, int(max_concurrency))
        # 阶段一（编排线程，廉价、无阻塞）：判定哪些房要停 + 投 worker 池。
        started = self.call(
            lambda: type(self)._begin_parallel_stop(self, wanted, limit),
            timeout=10.0,
        )
        # 阶段二（**调用方线程**，不是编排线程）：并发等待各房停止完成。
        # 等待期间编排线程空闲，worker 需要 actor 的回填（定稿改名）能立即被服务。
        return type(self)._collect_parallel_stop(started)

    @staticmethod
    def _normalize_room_ids(room_ids: Iterable[str]) -> list[str]:
        """去重并丢弃非法 id，保持入参顺序（批量停止的唯一入口口径）。"""
        normalized: list[str] = []
        seen: set[str] = set()
        try:
            raw_items = list(room_ids)
        except TypeError:
            return normalized
        for item in raw_items:
            room_id = str(item or "").strip()
            if not room_id or room_id in seen:
                continue
            seen.add(room_id)
            normalized.append(room_id)
        return normalized

    def _begin_parallel_stop(
        self, wanted: list[str], limit: int
    ) -> list[tuple[str, bool | Future[bool]]]:
        """阶段一（**必须跑在编排线程上**）：判定 + 派发，不等待任何停止完成。

        返回 ``[(room_id, 已定结果 | Future)]``：无需停止的房间直接给出 False，
        其余给出 worker 的 future，交给调用方线程并发等待。
        """
        gate = threading.BoundedSemaphore(limit)
        dispatched: list[tuple[str, bool | Future[bool]]] = []
        for room_id in wanted:
            try:
                room = self.get_room(room_id)
                if room is None:
                    _log.warning("批量停止: 房间不存在 room_id=%s", room_id)
                    dispatched.append((room_id, False))
                    continue
                if not room.is_recording and room.controller is None:
                    # 与单路 stop_recording 一致：没在录也没有控制器 ⇒ False。
                    # 不为它占 worker 名额。
                    dispatched.append((room_id, False))
                    continue
                future = self._batch_stop_pool.submit(
                    type(self)._run_parallel_stop, self, room_id, gate
                )
                dispatched.append((room_id, future))
            except Exception as exc:  # noqa: BLE001 - 单房失败不得中断整批
                _log.error("batch stop dispatch failed room=%s: %s", room_id, exc)
                dispatched.append((room_id, False))
        return dispatched

    def _run_parallel_stop(
        self, room_id: str, gate: threading.BoundedSemaphore
    ) -> bool:
        """阶段二 worker 体：在并发上界内执行单房停止的阻塞段。

        停止语义完全复用 ``_stop_recording_body``（三层验证 / 定稿 / 状态翻转
        与单路 stop_recording 是同一份代码），这里只额外套一层并发闸。
        """
        with gate:
            return type(self)._stop_recording_body(self, room_id)

    @staticmethod
    def _collect_parallel_stop(
        started: list[tuple[str, bool | Future[bool]]],
    ) -> dict[str, bool]:
        """阶段二（调用方线程）：并发等待各房结果，部分失败不中断其余。"""
        results: dict[str, bool] = {}
        pending: list[tuple[str, Future[bool]]] = []
        for room_id, outcome in started:
            if isinstance(outcome, Future):
                pending.append((room_id, outcome))
            else:
                results[room_id] = bool(outcome)
        for room_id, future in pending:
            try:
                results[room_id] = bool(future.result())
            except Exception as exc:  # noqa: BLE001 - 单房失败不得中断整批
                _log.error("batch stop failed room=%s: %s", room_id, exc)
                results[room_id] = False
        _log.info(
            "批量停止完成: rooms=%d, ok=%d, failed=%d",
            len(results),
            sum(1 for ok in results.values() if ok),
            sum(1 for ok in results.values() if not ok),
        )
        return results

    def stop_recording_all(self) -> dict[str, bool]:
        """Stop recording on every managed room and return per-room results.

        走 ``stop_recordings``（REC-01）：阻塞段在 worker 池里按上界并发执行，
        返回结构仍是 ``{room_id: bool}``，逐房语义与 ``stop_recording`` 完全一致
        （三层验证 / 定稿 / 状态翻转复用同一份 ``_stop_recording_body``）。

        ⚠️ 这里**不能**先把整个调用 ``self.call`` 进编排线程再调
        ``stop_recordings``：那样 ``stop_recordings`` 会在 actor 线程上被调用，
        命中「不得等待 worker」的退化分支，批量并发完全失效（实测 6 房 ×
        100ms 仍是 594ms）。并发等待必须发生在**调用方线程**上。
        """
        return type(self).stop_recordings(
            self, [r.room_id for r in self.list_rooms()]
        )

    def shutdown(self, timeout_sec: float = 10.0) -> dict[str, int]:
        """Release all runtime resources owned by the orchestrator.

        This is an application-exit cleanup path. It intentionally does not
        call save_rooms(), because shutdown should not overwrite the user's
        persisted room list with an empty runtime state.

        幂等：重复调用（含并发调用）直接返回空统计，不再重复清理。
        """
        with self._shutdown_lock:
            if self._shutdown_done:
                _log.debug("RoomOrchestrator.shutdown 重复调用，已忽略")
                return {}
            self._shutdown_done = True

        if self._thread is not None and threading.current_thread() is not self._thread:
            try:
                # 清理预算 +5s 余量：12 房逐房停止（FFmpeg 三级停止各数秒）可以
                # 超过 timeout_sec 本身；call 超时会抛 TimeoutError。
                stats = self.call(
                    type(self)._shutdown_resources, self, timeout_sec + 5.0
                )
            except TimeoutError:
                # 超时 ≠ 清理完成：编排线程可能仍在停 FFmpeg。记录后继续走本地
                # 停机步骤（_stop.set()/join/worker 池关闭）——绝不让整个停机链
                # 断在这里，否则表现为"退出后 python 后端进程残留"。
                _log.warning(
                    "shutdown_resources 超过 %.1fs 未返回，继续本地停机步骤",
                    timeout_sec + 5.0,
                )
                stats = {}
        else:
            stats = self._shutdown_resources(timeout_sec)

        self._stop.set()
        # Shutdown must still be able to wake the loop if a producer filled
        # the bounded mailbox.  Drop one queued callback when necessary; the
        # normal resource cleanup has already run synchronously above.
        try:
            self._cmd_queue.put_nowait(None)
        except queue.Full:
            try:
                self._cmd_queue.get_nowait()
            except queue.Empty:
                pass
            self._cmd_queue.put_nowait(None)
        if self._thread:
            self._thread.join(timeout=timeout_sec)
        self._worker_pool.shutdown(wait=False, cancel_futures=True)
        return stats

    def _shutdown_resources(self, timeout_sec: float = 10.0) -> dict[str, int]:
        """Manager-parity resource cleanup (runs on orchestrator thread)."""
        self._publish_rooms_snapshot()
        shutdown_deadline = _time.monotonic() + max(0.1, float(timeout_sec))
        stats = {
            "rooms": len(self._rooms),
            "recordings_stopped": 0,
            "previews_stopped": 0,
            "shared_ingests_stopped": 0,
            "workers_cancelled": 0,
            "controllers_cleaned": 0,
            "previews_cleaned": 0,
        }

        self.stop_range_loop()
        self._disarm_tick_if_empty()
        self._next_tick_deadline = None

        def _stop_job(job: object | None) -> bool:
            if job is None:
                return False
            try:
                cancel = getattr(job, "cancel", None)
                if cancel is not None and hasattr(cancel, "set"):
                    cancel.set()
                return True
            except Exception as exc:
                _log.warning("Worker shutdown failed: %s", exc)
                return False

        for job in list(self._connect_jobs.values()):
            if _stop_job(job):
                stats["workers_cancelled"] += 1
        self._connect_jobs.clear()

        for cancel in list(self._refresh_cancels.values()):
            try:
                cancel.set()
                stats["workers_cancelled"] += 1
            except Exception as exc:
                _log.debug("refresh cancel failed: %s", exc)
        self._refresh_cancels.clear()

        # 不复用 `job`：本函数里它先后指 _ConnectJob / _RefreshWorker /
        # _MetadataProbeJob 三种作业，静态检查只能记住第一个类型。
        for probe_job in list(self._metadata_probe_jobs.values()):
            if _stop_job(probe_job):
                stats["workers_cancelled"] += 1
        self._metadata_probe_jobs.clear()

        if _stop_job(self._batch_record_job):
            stats["workers_cancelled"] += 1
        self._batch_record_job = None

        for room in list(self._rooms.values()):
            try:
                self._cancel_reconnect_thread(room.room_id)
            except Exception as exc:
                _log.debug("Reconnect thread cleanup failed for room %s: %s", room.room_id, exc)

            if room.preview_enabled:
                try:
                    if self.stop_preview(room.room_id):
                        stats["previews_stopped"] += 1
                except Exception as exc:
                    _log.warning("Preview stop failed for room %s: %s", room.room_id, exc)

            controller = room.controller
            if room.is_recording and controller is not None:
                try:
                    stop_async = getattr(controller, "stop_recording_async", None)
                    if callable(stop_async):
                        stop_async()
                    else:
                        stop = getattr(controller, "stop_recording", None)
                        if callable(stop):
                            stop()
                    stats["recordings_stopped"] += 1
                except Exception as exc:
                    _log.warning("Recording stop failed for room %s: %s", room.room_id, exc)

            # V2/shared-ingest recording can run without a legacy controller.
            # Always release the room-owned upstream here so application
            # restart cannot leave an ffmpeg process or preview queue alive.
            try:
                registry = get_shared_ingest_registry()
                if registry.get(room.room_id) is not None:
                    try:
                        registry.stop_room(
                            room.room_id,
                            reason="orchestrator shutdown",
                            deadline_monotonic=shutdown_deadline,
                        )
                    except TypeError as exc:
                        if "deadline_monotonic" not in str(exc):
                            raise
                        registry.stop_room(
                            room.room_id,
                            reason="orchestrator shutdown",
                        )
                    stats["shared_ingests_stopped"] += 1
            except Exception as exc:
                _log.warning("Shared ingest cleanup failed for room %s: %s", room.room_id, exc)

            if controller is not None:
                cleanup_fn = getattr(controller, "cleanup", None)
                if callable(cleanup_fn):
                    try:
                        cleanup_fn()
                        stats["controllers_cleaned"] += 1
                    except Exception as exc:
                        _log.warning("Controller cleanup failed for room %s: %s", room.room_id, exc)

            preview = room.preview_widget
            if preview is not None:
                cleanup_fn = getattr(preview, "cleanup", None)
                if callable(cleanup_fn):
                    try:
                        cleanup_fn()
                        stats["previews_cleaned"] += 1
                    except Exception as exc:
                        _log.warning("Preview cleanup failed for room %s: %s", room.room_id, exc)

            room.is_connected = False
            room.is_connecting = False
            room.is_recording = False
            room.is_reconnecting = False
            room.preview_enabled = False
            room.preview_paused = False

        self._rooms.clear()
        self._rooms_snapshot = {}
        self._pending_stream_infos.clear()
        self._stream_leases.clear()
        self._lease_managers.clear()
        self._lease_refresh_inflight.clear()
        self._dirty_recording = False
        self._dirty_connection = False
        _log.info("RoomOrchestrator shutdown complete: %s", stats)
        return stats


    # ── Export ───────────────────────────────────────────────

    def start_export(self, room_id: str, start_sec: float, end_sec: float,
                     output_dir: str, title: str = "",
                     on_done: Callable[[bool, str, str, float, str], None] | None = None,
                     on_progress: Callable[[float, float, float], None] | None = None,
                     profile: ExportProfile | None = None) -> str:
        """Start async clip export for a room's recording.

        Parameters
        ----------
        on_done : callable | None
            完成回调 ``callback(success, path, error, size_mb, thumbnail_path)``。
        on_progress : callable | None
            进度回调 ``callback(percent: float, elapsed: float, total: float)``。
        profile : ExportProfile | None
            编码配置。若为 None 则使用默认配置。

        Returns
        -------
        str
            export_id（非空字符串）表示已启动；空字符串表示启动失败。
            可传给 :meth:`cancel_export` 取消该任务。
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).start_export(self, room_id=room_id, start_sec=start_sec, end_sec=end_sec, output_dir=output_dir, title=title, on_done=on_done, on_progress=on_progress, profile=profile))
        room = self.get_room(room_id)
        if room is None:
            return ""
        controller = room.controller
        if controller is None:
            return ""
        start_export = getattr(controller, "start_export", None)
        if not callable(start_export):
            # Controller 是跨版本/打包边界；接口缺失必须变成明确的启动失败，
            # 不能让 handler 只得到 AttributeError 的泛化异常。
            error = "导出接口缺失：HeadlessRecordingController.start_export"
            controller._last_export_error = error
            _log.error("Export controller contract missing: room=%s method=start_export", room_id)
            return ""
        try:
            export_id = start_export(
                start_sec,
                end_sec,
                output_dir,
                title,
                on_done,
                profile=profile,
                on_progress=on_progress,
            )
        except AttributeError as exc:
            error = f"导出接口调用失败：{exc}"
            controller._last_export_error = error
            _log.exception("Export controller contract failed: room=%s", room_id)
            return ""
        if not export_id and not getattr(controller, "_last_export_error", ""):
            # 启动失败时在 controller 上标记错误原因
            controller._last_export_error = "导出启动失败（控制器异常）"
        return str(export_id or "")

    def cancel_export(self, export_id: str) -> bool:
        """取消指定 export_id 的导出任务。

        Returns
        -------
        bool
            True 表示已发送 kill 信号；False 表示任务不存在或已结束。
        """
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).cancel_export(self, export_id=export_id))
        # export_id 可能注册在任意房间的 controller 上，需要遍历查找
        for room in self._rooms.values():
            controller = room.controller
            if controller is None:
                continue
            # RecordingController 维护全局 _export_workers，但实例独立
            # 这里遍历所有 controller 尝试取消
            if hasattr(controller, 'cancel_export'):
                try:
                    if controller.cancel_export(export_id):
                        return True
                except Exception:
                    _log.exception("cancel_export failed for export_id=%s", export_id)
        return False

    # ── Cut ──────────────────────────────────────────────────

    def get_rooms_for_cut(self) -> list[RoomSession]:
        """Return rooms that have opted in to the cut/export pipeline."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).get_rooms_for_cut(self))
        return [r for r in self.list_rooms() if r.include_in_cut]

    def get_total_recording_size_mb(self) -> float:
        """返回所有房间当前录制文件的总大小（MB）。"""
        if self._thread is not None and threading.current_thread() is not self._thread:
            return self.call(lambda: type(self).get_total_recording_size_mb(self))
        return sum(r.record_size_mb for r in self._rooms.values() if r.is_recording)

    # ── Global heartbeat ─────────────────────────────────────

    # ── Recording reconnect ─────────────────────────────────

    def _check_shared_ingest_file_stall(self, room: RoomSession) -> str:
        """检测共享进样录制文件是否停滞。返回错误信息或空字符串。"""
        output_path = room.record_output_path
        if not output_path:
            return ""
        file_exists = os.path.isfile(output_path)
        cur_size = os.path.getsize(output_path) if file_exists else 0
        if cur_size == 0 or cur_size == room._shared_ingest_last_file_size:
            room._shared_ingest_stall_checks += 1
            stall_checks = room._shared_ingest_stall_checks
        else:
            room._shared_ingest_stall_checks = 0
            stall_checks = 0
        room._shared_ingest_last_file_size = cur_size
        if stall_checks >= _SHARED_INGEST_STALL_CHECKS:
            # RISK-004：触发停滞恢复后立即复位计数，避免每轮都持续命中。
            room._shared_ingest_stall_checks = 0
            # 先看录制写线程是否阻塞在 _write_all：若是则直接归类为录制 sink
            # 故障，而不是误判为上游断流反复原地换上游。
            try:
                ingest = get_shared_ingest_registry().get(room.room_id)
            except Exception:
                ingest = None
            writer_stalled = getattr(ingest, "is_recording_writer_stalled", None)
            if callable(writer_stalled):
                try:
                    if bool(writer_stalled()):
                        return "录制写入线程阻塞，录制 sink 可能已卡住"
                except Exception as exc:
                    _log.debug(
                        "Room %s writer stall probe failed: %s",
                        room.room_id,
                        exc,
                    )
            if cur_size == 0:
                return "录制文件未写入数据，直播流可能已中断"
            return "输出文件长时间未增长，录制可能已卡住"
        return ""

    def _shared_ingest_recovery_allowed(
        self,
        room: RoomSession,
        ingest: Any,
        error: str,
    ) -> bool:
        """Use typed supervisor failure state before legacy text heuristics."""
        from lsc.platforms.failure import is_recoverable_failure
        from lsc.utils.error_messages import is_recoverable_error

        failure_kind = ""
        supervisor = get_shared_ingest_registry().get_supervisor_if_exists(room.room_id)
        if supervisor is not None:
            try:
                raw_failure_kind = supervisor.health().get("failure_kind", "") or ""
                failure_kind = (
                    normalize_failure_kind(raw_failure_kind).value
                    if raw_failure_kind
                    else ""
                )
            except Exception as exc:
                _log.debug("shared ingest typed failure lookup failed: %s", redact_text(exc))
        if failure_kind:
            typed = normalize_failure_kind(failure_kind)
            if typed is not FailureKind.UNKNOWN:
                return is_recoverable_failure(typed)
        from lsc.platforms.recovery_policy import recovery_action

        saw_first_ts = bool(getattr(ingest, "_upstream_has_produced_data", False))
        if recovery_action(getattr(room, "stream_info", None), error, saw_first_ts=saw_first_ts) == "rotate_lease":
            return True
        return bool(error and is_recoverable_error(error))

    def _inplace_recovery_count(self, room_id: str) -> int:
        """Count in-place upstream recoveries in the current 60s window."""
        now = _time.monotonic()
        cutoff = now - _UPSTREAM_INPLACE_RECOVERY_WINDOW_SEC
        with self._upstream_recovery_lock:
            history = [
                ts for ts in self._upstream_inplace_recovery_history.get(room_id, [])
                if ts > cutoff
            ]
            if history:
                self._upstream_inplace_recovery_history[room_id] = history
            else:
                self._upstream_inplace_recovery_history.pop(room_id, None)
            return len(history)

    def _allow_inplace_upstream_recovery(self, room_id: str) -> bool:
        """60s sliding-window throttle: max 3 in-place recoveries (RISK-004)."""
        now = _time.monotonic()
        cutoff = now - _UPSTREAM_INPLACE_RECOVERY_WINDOW_SEC
        with self._upstream_recovery_lock:
            history = [
                ts for ts in self._upstream_inplace_recovery_history.get(room_id, [])
                if ts > cutoff
            ]
            if len(history) >= _UPSTREAM_INPLACE_RECOVERY_MAX:
                self._upstream_inplace_recovery_history[room_id] = history
                return False
            history.append(now)
            self._upstream_inplace_recovery_history[room_id] = history
            return True

    def _recover_shared_upstream_in_place(self, room: RoomSession, *,
                                          _run_in_background: bool = False) -> bool:
        """Replace a dead remote upstream while keeping the recording sink and clock."""
        registry = get_shared_ingest_registry()
        ingest = registry.get(room.room_id)
        if ingest is None:
            return False
        recording_live = getattr(ingest, "recording_sink_is_live", None)
        if callable(recording_live):
            recording_ok = bool(recording_live())
        else:
            recording_ok = bool(getattr(ingest, "recording_active", False))
        preview_live = getattr(ingest, "preview_sink_is_live", None)
        if callable(preview_live):
            preview_ok = bool(preview_live())
        else:
            preview_ok = int(getattr(ingest, "preview_subscribers", 0) or 0) > 0
        if not recording_ok and not preview_ok:
            return False
        if not self._allow_inplace_upstream_recovery(room.room_id):
            _log.warning(
                "Room %s in-place upstream recovery throttled "
                "(max %d per %.0fs); escalating to recording sink restart",
                room.room_id,
                _UPSTREAM_INPLACE_RECOVERY_MAX,
                _UPSTREAM_INPLACE_RECOVERY_WINDOW_SEC,
            )
            return False
        upstream_live = getattr(ingest, "upstream_is_live", None)
        if callable(upstream_live) and upstream_live():
            return True
        pending = None
        take_pending = getattr(ingest, "take_pending_lease", None)
        if callable(take_pending):
            try:
                pending = take_pending()
            except Exception as exc:
                _log.debug(
                    "Room %s pending lease lookup failed: %s",
                    room.room_id,
                    redact_text(exc),
                )
                pending = None
        stream_url = str((pending or {}).get("url") or "")
        headers = dict((pending or {}).get("headers") or {})
        network_context = dict(
            (pending or {}).get("network_context")
            or getattr(room, "network_context", {})
            or {}
        )
        generation = (pending or {}).get("generation")
        lease_id = str((pending or {}).get("lease_id") or "")
        if not stream_url:
            room.stream_parsed_at = 0.0
            try:
                if not self.refresh_stream_url(room.room_id, force=True,
                                               _run_in_background=_run_in_background):
                    return False
            except Exception as exc:
                _log.warning(
                    "Room %s in-place upstream refresh failed: %s",
                    room.room_id,
                    redact_text(exc),
                )
                return False
            stream_url = _get_room_stream_url(room)
            if not stream_url:
                return False
            stream_info = getattr(room, "stream_info", None)
            headers = dict(getattr(stream_info, "headers", {}) or {})
            network_context = dict(getattr(room, "network_context", {}) or {})
            lease = self._stream_leases.get(room.room_id)
            generation = getattr(lease, "generation", None) if lease is not None else None
            lease_id = str(getattr(lease, "lease_id", "") or "")
        lease = self._stream_leases.get(room.room_id)
        lease_manager = self._lease_managers.get(room.room_id)
        bind_lease = getattr(ingest, "bind_lease", None)
        if callable(bind_lease) and lease_manager is not None and lease_id:
            bind_lease(lease_manager, lease_id)
        elif callable(bind_lease) and lease is not None and lease_manager is not None:
            bind_lease(lease_manager, getattr(lease, "lease_id", ""))
        supervisor = (
            registry.get_supervisor_if_exists(room.room_id)
            if callable(getattr(registry, "get_supervisor_if_exists", None))
            else None
        )
        if supervisor is not None:
            switch_upstream = getattr(supervisor, "switch_upstream", None)
            if callable(switch_upstream):
                return bool(
                    switch_upstream(
                        stream_url,
                        headers=headers,
                        network_context=network_context,
                        generation=generation,
                        reason_code="UPSTREAM_EOF_RECOVERY",
                    )
                )
        replace = getattr(ingest, "replace_upstream", None)
        if not callable(replace):
            return False
        error = replace(
            stream_url,
            headers=headers,
            network_context=network_context,
        )
        return not str(error or "")

    def _attempt_recording_reconnect(self, room: RoomSession, error_msg: str,
                                     *, _background: bool = False) -> bool:
        """Attempt to reconnect a failed recording with exponential backoff.

        The reconnection strategy is:
        1. Validate that the error is recoverable (network hiccup, not a
           codec or permission failure).
        2. Enforce a hard cap of ``_MAX_RECONNECT_ATTEMPTS`` so we don't
           loop forever on a permanently dead stream.
        3. Compute delay = min(base * factor ** attempts, max_delay).
           The first retry happens after ~2s; subsequent retries double
           the wait up to 30s.
        4. On each attempt, stop the failed FFmpeg process, optionally
           flag the old file as corrupt (if < 1KB), re-parse the CDN URL,
           and call ``start_recording`` with the saved parameters.

        Args:
            _background: True 时落地段（原地恢复→stop→刷新→重启录制）整体提交到
                worker 池执行——URL 刷新与 FFmpeg 首帧探测可达 10-20s，不能再
                在编排线程同步跑（全局 tick 冻结、orchestrator.call 批量超时）。
                ``_reconnect_in_progress`` 由落地段结束时复位。

        Returns:
            True 表示已进入落地段（后台模式为已调度，落地完成时自复位
            ``_reconnect_in_progress``）；False 表示提前返回（未进入落地段，
            调用方须立即复位 ``_reconnect_in_progress``）。
        """
        from lsc.utils.error_messages import is_recoverable_error

        # 用户已断开/删除房间，取消重连
        if room._cancel_reconnect.is_set():
            return False

        # Check if error is recoverable
        if not is_recoverable_error(error_msg):
            # 虎牙 FFmpeg 异常退出（尤其 code 0）多为 CDN 签名/线路问题，值得换线重连；
            # 403/鉴权特征已在 watchdog 文案中保留，is_recoverable_error 仍优先匹配。
            from lsc.platforms.recovery_policy import should_force_recovery

            force_recovery = should_force_recovery(
                getattr(room, "stream_info", None),
                error_msg,
            )
            if force_recovery:
                _log.info(
                    "Room %s platform policy requested recovery: %s",
                    room.room_id, error_msg,
                )
            else:
                room.last_error = error_msg
                room.is_recording = False
                room.is_reconnecting = False
                room.record_started_at = None
                _log.warning("Room %s non-recoverable error: %s", room.room_id, error_msg)
                controller = room.controller
                if controller is not None:
                    try:
                        controller.stop_recording()
                    except Exception as exc:
                        _log.warning("Reconnect stop failed (non-recoverable) room=%s: %s", room.room_id, exc)
                return False

        if room.reconnect_attempts >= _MAX_RECONNECT_ATTEMPTS:
            room.last_error = error_msg
            room.is_recording = False
            room.is_reconnecting = False
            room.record_started_at = None
            _log.warning("Room %s reconnect exhausted (%d attempts), giving up",
                         room.room_id, room.reconnect_attempts)
            controller = room.controller
            if controller is not None:
                try:
                    controller.stop_recording()
                except Exception as exc:
                    _log.warning("Reconnect stop failed (exhausted) room=%s: %s", room.room_id, exc)
            if room.preview_enabled:
                self.stop_preview(room.room_id)
                _log.info("Room %s preview stopped after reconnect exhausted", room.room_id)
            return False

        # Calculate exponential backoff delay
        delay = min(
            _RECONNECT_DELAY_SEC * (_RECONNECT_BACKOFF_FACTOR ** room.reconnect_attempts),
            _RECONNECT_MAX_DELAY_SEC,
        )

        if room.reconnect_next_attempt_at <= 0:
            room.reconnect_next_attempt_at = _time.monotonic() + delay
            room.is_reconnecting = True
            room.last_error = f"{error_msg}，{delay:.0f}秒后尝试恢复..."
            _log.info("Room %s scheduling reconnect attempt %d/%d (delay=%.1fs)",
                      room.room_id, room.reconnect_attempts + 1, _MAX_RECONNECT_ATTEMPTS, delay)
            return False

        if _time.monotonic() < room.reconnect_next_attempt_at:
            return False

        # 用户已断开/删除房间，取消重连
        if room._cancel_reconnect.is_set():
            return False

        room.reconnect_attempts += 1
        room.reconnect_next_attempt_at = 0.0
        _log.info("Room %s attempting reconnect %d/%d",
                  room.room_id, room.reconnect_attempts, _MAX_RECONNECT_ATTEMPTS)
        room.last_error = f"正在尝试恢复录制 ({room.reconnect_attempts}/{_MAX_RECONNECT_ATTEMPTS})..."

        if _background:
            # 落地段（原地恢复 → stop → 刷新 → 重启录制）整体在 worker 池执行，
            # 不在编排线程同步跑。落地段结束时自行复位 _reconnect_in_progress。
            err = error_msg
            self._submit_worker(
                lambda: self._run_reconnect_landing(room, err, background=True)
            )
            return True

        self._run_reconnect_landing(room, error_msg, background=False)
        return True

    def _run_reconnect_landing(self, room: RoomSession, error_msg: str, *,
                               background: bool) -> None:
        """重连落地段：原地恢复优先，否则停止旧 FFmpeg → 刷新流 → 重启录制。

        Args:
            background: True 时本方法运行在 worker 池线程。内部所有耗时调用
                （refresh_stream_url / start_recording）必须传
                ``_run_in_background=True`` 跳过 call 回编守卫，否则会排队回
                编排线程造成同样的全局冻结。结束时复位 ``_reconnect_in_progress``
                （同步模式由 _start_supervised_recovery 的 finally 管理）。
        """
        try:
            if self._recover_shared_upstream_in_place(room, _run_in_background=background):
                recovery_count = self._inplace_recovery_count(room.room_id)
                if recovery_count <= 1:
                    room.reconnect_attempts = 0
                else:
                    # 60s 窗口内重复原地恢复：不再无条件清零重连计数，
                    # 让后续触发按退避/上限升级为重启录制 sink。
                    _log.warning(
                        "Room %s repeated in-place upstream recovery (%d in %.0fs); "
                        "keeping reconnect_attempts=%d",
                        room.room_id,
                        recovery_count,
                        _UPSTREAM_INPLACE_RECOVERY_WINDOW_SEC,
                        room.reconnect_attempts,
                    )
                _log.info("Room %s recovered shared upstream without resetting recording", room.room_id)
                room.reconnect_next_attempt_at = 0.0
                room.is_reconnecting = False
                room.last_error = ""
                return

            # 保存原始错误信息和旧文件路径
            original_error = error_msg
            old_output_path = room.record_output_path

            # Stop the failed recording gracefully
            # ponytail: shared ingest 走快速路径，避免 stop_recording_sink 先重启为 preview-only 再被 start_recording 杀死的双重重启
            registry = get_shared_ingest_registry()
            shared_ingest = registry.get(room.room_id)
            if shared_ingest is not None and (
                getattr(shared_ingest, "recording_active", False)
                or getattr(shared_ingest, "recording_failover_in_progress", False)
            ):
                lookup_supervisor = getattr(registry, "get_supervisor_if_exists", None)
                supervisor = (
                    lookup_supervisor(room.room_id)
                    if callable(lookup_supervisor)
                    else None
                )
                if supervisor is not None:
                    # V2 recovery is sink-scoped: recording may restart while
                    # an attached preview keeps consuming the same upstream.
                    supervisor.stop_recording("reconnect fast path")
                    if shared_ingest.is_stopped or shared_ingest.preview_subscribers <= 0:
                        registry.stop_room(room.room_id, reason="reconnect fast path")
                else:
                    shared_ingest.stop(reason="reconnect fast path")
                    registry.stop_room(room.room_id, reason="reconnect fast path")
            else:
                controller = room.controller
                if controller is not None:
                    try:
                        controller.stop_recording()
                    except Exception as exc:
                        _log.warning("Reconnect attempt stop failed room=%s: %s", room.room_id, exc)
            room.is_recording = False

            # 旧文件三层验证（CLAUDE.md §5.1.1）：曾只对 <1KB 打一条 warning，
            # 0.5MB 无视频头的损坏件同样会被静默留在磁盘上无人知晓
            if old_output_path and os.path.isfile(old_output_path):
                self._validate_recording_output(room, old_output_path)

            # Re-parse the stream URL and restart recording
            if not room.reconnect_output_dir:
                room.last_error = f"恢复失败：缺少录制参数（原始错误: {original_error}）"
                return

            # CDN 地址失效后必须强制刷新，禁止复用 120s 内的死链缓存
            room.stream_parsed_at = 0.0
            try:
                if not self.refresh_stream_url(room.room_id, force=True, _run_in_background=True):
                    _log.warning(
                        "Room %s reconnect URL refresh failed, start_recording will retry parse",
                        room.room_id,
                    )
            except Exception as exc:
                _log.warning("Room %s reconnect URL refresh error: %s", room.room_id, exc)

            ok = self.start_recording(
                room.room_id,
                room.reconnect_output_dir,
                room.reconnect_encoder,
                room.reconnect_crf,
                param_mode=room.reconnect_param_mode,
                bitrate=room.reconnect_bitrate,
                bitrate_unit=room.reconnect_bitrate_unit,
                resolution=room.reconnect_resolution or None,
                framerate=room.reconnect_framerate or None,
                audio_bitrate=room.reconnect_audio_bitrate or None,
                _run_in_background=True,
            )
            if ok:
                _log.info("Room %s reconnect succeeded", room.room_id)
                room.reconnect_attempts = 0
                room.reconnect_next_attempt_at = 0.0
                room.is_reconnecting = False
            else:
                if _is_stream_offline_error(room.last_error):
                    room.is_recording = False
                    room.is_reconnecting = False
                    room.record_started_at = None
                    room.reconnect_next_attempt_at = 0.0
                    offline_msg = room.last_error or _offline_stream_error_message()
                    _log.info("Room %s reconnect stopped because stream is offline: %s",
                              room.room_id, offline_msg)
                    try:
                        # EventBus.emit 仅允许编排线程；后台落地段须回投队列执行
                        if background:
                            self.submit(
                                self.bus.emit, "recording_stopped",
                                room.room_id, 'offline', offline_msg,
                            )
                        else:
                            self.bus.emit("recording_stopped", room.room_id, 'offline', offline_msg)
                    except Exception as exc:
                        _log.debug("recording_stopped emit failed: %s", exc)
                    return
                _log.warning("Room %s reconnect attempt %d failed: %s",
                             room.room_id, room.reconnect_attempts, room.last_error)
                # 保留原始错误信息
                if not room.last_error or room.last_error == "录制启动失败":
                    room.last_error = f"恢复失败（原始错误: {original_error}）"
                # Calculate next delay with exponential backoff
                next_delay = min(
                    _RECONNECT_DELAY_SEC * (_RECONNECT_BACKOFF_FACTOR ** room.reconnect_attempts),
                    _RECONNECT_MAX_DELAY_SEC,
                )
                room.reconnect_next_attempt_at = _time.monotonic() + next_delay
                room.is_reconnecting = True
        finally:
            if background:
                room._reconnect_in_progress = False
                self._dirty_recording = True

    def _is_recording_active_and_healthy(self, room: RoomSession) -> bool:
        """检查当前录制是否正在持续健康写入数据。

        若录制链路正在正常下发数据、文件持续增长且无错误，说明底层 TCP / HTTP
        传输仍然健康。CDN 常在 URL 附带的 expire / wsTime 到期后继续供流；
        正在正常写入的录制绝不可因 URL query 倒计时而主动掐死并切段文件。
        真正断流由看门狗（文件停滞/进程退出）负责秒级兜底。
        """
        if not room.is_recording:
            return False
        # 共享进样检查
        try:
            registry = get_shared_ingest_registry()
            shared = registry.get(room.room_id)
            if shared is not None and (
                (
                    getattr(shared, "recording_active", False)
                    or getattr(shared, "recording_failover_in_progress", False)
                )
                and not getattr(shared, "recording_error", "")
                and not getattr(shared, "upstream_error", "")
                and not getattr(shared, "is_stopped", False)
                and getattr(shared, "upstream_bytes", 0) > 0
            ):
                return True
        except Exception as exc:
            # 共享进样健康检查失败时按 legacy 判据兜底是设计行为，但健康状态
            # 误判路径必须可观测（2026-09-24 修复：此前静默 pass）。
            _log.debug(
                "Room %s shared ingest health probe failed, falling back to controller check: %s",
                room.room_id, exc,
            )
        # 传统 controller 检查
        controller = room.controller
        if controller is not None:
            is_rec = getattr(controller, "is_recording", None)
            if (
                callable(is_rec)
                and is_rec()
                and getattr(room, "record_size_mb", 0) > 0
                and not getattr(room, "last_error", "")
            ):
                return True
        return False

    def _do_proactive_reconnect(self, room: RoomSession) -> None:
        """URL 过期前重启录制（由 global tick 在编排线程调用）。

        整条重启链都必须跑在 worker 池：**停止段**（shared_ingest.stop 三个
        进程各 3+3+0.5s、StreamCapture.stop 最坏 5+3+5s ≈16s）与**落地段**
        （URL 刷新 + FFmpeg 首帧探测 10-30s）都能把编排线程冻住——该线程
        内联执行会冻结全部 orchestrator.call（含预览恢复、广播快照），
        2026-09-01 22:56 全房预览断流事故即此因。失败时回退到常规重连流程
        （_attempt_recording_reconnect），避免录制静默死亡。
        """
        def _run() -> None:
            if not self._stop_proactive_reconnect_sources(room):
                return  # 停止失败：内部已回退常规重连并复位 is_reconnecting
            self._restart_recording_after_proactive_stop(room)

        # 停止段 2026-09-24 前是内联的：URL 临期且流已死时每过期周期触发一次，
        # 最坏 ~16s 冻结。现在与落地段一样整体投 worker。
        self._submit_worker(_run)

    def _stop_proactive_reconnect_sources(self, room: RoomSession) -> bool:
        """停止主动刷新前的录制源（worker 线程执行，勿在编排线程调用）。

        Returns:
            False 表示停止失败——已回退常规重连，调用方不得继续重启段。
        """
        try:
            registry = get_shared_ingest_registry()
            shared_ingest = registry.get(room.room_id)
            if shared_ingest is not None and (
                getattr(shared_ingest, "recording_active", False)
                or getattr(shared_ingest, "recording_failover_in_progress", False)
            ):
                lookup_supervisor = getattr(registry, "get_supervisor_if_exists", None)
                supervisor = (
                    lookup_supervisor(room.room_id)
                    if callable(lookup_supervisor)
                    else None
                )
                if supervisor is not None:
                    supervisor.stop_recording("proactive reconnect")
                    if shared_ingest.is_stopped or shared_ingest.preview_subscribers <= 0:
                        registry.stop_room(room.room_id, reason="proactive reconnect")
                else:
                    shared_ingest.stop(reason="proactive reconnect")
                    registry.stop_room(room.room_id, reason="proactive reconnect")
            else:
                controller = room.controller
                if controller is not None:
                    try:
                        controller.stop_recording()
                    except Exception as exc:
                        _log.warning("Proactive reconnect stop failed room=%s: %s", room.room_id, exc)
            return True
        except Exception as exc:
            # stop 阶段失败：立即回退常规重连，不复位 is_recording（同下方约定）
            room.is_reconnecting = False
            self._dirty_recording = True
            _log.warning("Room %s proactive reconnect failed: %s, falling back to regular reconnect",
                         room.room_id, exc)
            self._start_recording_reconnect_thread(room, str(exc))
            return False

    def _restart_recording_after_proactive_stop(self, room: RoomSession) -> None:
        """主动刷新停止段完成后，在 worker 线程重启录制。"""

        def _restart_on_worker() -> None:
            try:
                ok = self.start_recording(
                    room.room_id,
                    room.reconnect_output_dir,
                    room.reconnect_encoder,
                    room.reconnect_crf,
                    param_mode=room.reconnect_param_mode,
                    bitrate=room.reconnect_bitrate,
                    bitrate_unit=room.reconnect_bitrate_unit,
                    resolution=room.reconnect_resolution or None,
                    framerate=room.reconnect_framerate or None,
                    audio_bitrate=room.reconnect_audio_bitrate or None,
                    _run_in_background=True,
                )
            except Exception as exc:
                ok = False
                error = str(exc)
            else:
                error = room.last_error or "主动刷新录制失败"
            # 保持 is_recording=True：停止进样到新进程起来之间持续分析仍视为在录。
            # 启动失败由 start_recording / 常规重连回落再清标志。
            room.is_reconnecting = False
            self._dirty_recording = True
            if ok:
                _log.info("Room %s proactive reconnect succeeded", room.room_id)
                return
            _log.warning("Room %s proactive reconnect failed: %s, falling back to regular reconnect",
                         room.room_id, error)
            self._start_recording_reconnect_thread(room, error)

        _restart_on_worker()

    def _start_recording_reconnect_thread(self, room: RoomSession, error_msg: str) -> bool:
        """调度录制重连（由 global tick 调用）。

        重连落地段（原地恢复 → stop → 刷新 URL → 重启录制）在 worker 池执行，
        URL 刷新与 FFmpeg 首帧探测（可达 10-20s）不再阻塞编排线程——
        全局 tick、其他房间录制/预览、orchestrator.call 全部保持响应。
        """
        if getattr(room, "_reconnect_in_progress", False):
            return False
        if self._use_supervised_recovery(room):
            return self._start_supervised_recovery(room, error_msg)
        room._cancel_reconnect.clear()
        room._reconnect_in_progress = True
        try:
            entered = self._attempt_recording_reconnect(room, error_msg, _background=True)
        except Exception as exc:
            _log.error("Room %s reconnect failed: %s", room.room_id, exc)
            room._reconnect_in_progress = False
            self._dirty_recording = True
            return True
        if not entered:
            # 提前返回路径（不可恢复/重连耗尽/退避等待中）：落地段未调度，
            # 在此立即复位；后台落地段结束时由 _run_reconnect_landing 自行复位。
            room._reconnect_in_progress = False
            self._dirty_recording = True
        return True

    def _use_supervised_recovery(self, room: RoomSession) -> bool:
        """Return whether this room is running the V2 single-recovery path."""
        if not self._pipeline_component_enabled("ingest_supervisor_v2", room):
            return False
        return get_shared_ingest_registry().get_supervisor_if_exists(room.room_id) is not None

    def _start_supervised_recovery(self, room: RoomSession, error_msg: str) -> bool:
        """Run one reconnect through IngestSupervisor's unique coordinator."""
        supervisor = get_shared_ingest_registry().get_supervisor_if_exists(room.room_id)
        if supervisor is None or getattr(room, "_reconnect_in_progress", False):
            return False
        from lsc.platforms.failure import classify_failure
        from lsc.platforms.recovery_policy import recovery_action

        room._cancel_reconnect.clear()
        room._reconnect_in_progress = True
        original_next = room.reconnect_next_attempt_at
        room.reconnect_next_attempt_at = _time.monotonic()

        def recover(_recovery_id: str) -> bool:
            # run_recovery 在调用方线程同步执行回调，而调用方是 global tick：
            # 落地段（URL 刷新 + FFmpeg 首帧探测 10-20s）必须走后台，
            # 否则编排线程被冻结、全部 orchestrator.call 排队超时
            # （§11.3，与 _do_proactive_reconnect 停止段同款要求）。
            self._attempt_recording_reconnect(room, error_msg, _background=True)
            return bool(room.is_recording and not room.is_reconnecting)

        try:
            registry = get_shared_ingest_registry()
            getter = getattr(registry, "get", None)
            ingest = getter(room.room_id) if callable(getter) else None
            saw_first_ts = bool(getattr(ingest, "_upstream_has_produced_data", False))
            action = recovery_action(
                getattr(room, "stream_info", None),
                error_msg,
                saw_first_ts=saw_first_ts,
            )
            if action == "restart_preview_sink":
                restart = getattr(supervisor, "restart_preview_sink", None)
                if callable(restart):
                    # Preview encoder重启也必须经过统一 recovery lock、退避和
                    # 有限预算，避免 stdout stall 时每个 global tick 都重启一次。
                    return bool(
                        supervisor.run_recovery(
                            lambda _recovery_id: bool(restart()),
                            reason_code="PREVIEW_ENCODER_FAILURE",
                        )
                    )
            if action == "rotate_lease":
                def rotate(_recovery_id: str) -> bool:
                    return self._recover_shared_upstream_in_place(room)

                return bool(
                    supervisor.run_recovery(
                        rotate,
                        reason_code=classify_failure(error_msg).value,
                    )
                )
            return bool(
                supervisor.run_recovery(
                    recover,
                    reason_code=classify_failure(error_msg).value,
                )
            )
        finally:
            room._reconnect_in_progress = False
            if not room.is_reconnecting and not room.is_recording:
                room.reconnect_next_attempt_at = original_next if original_next > 0 else 0.0
            self._dirty_recording = True

    def _start_global_timer(self) -> None:
        self._ensure_tick_armed()

    def _stop_global_timer(self) -> None:
        self._disarm_tick_if_empty()

    def _on_global_tick(self) -> None:
        """Layered heartbeat: high/medium/low frequency operations.

        Timer fires every 3s. Medium work is staggered across rooms
        (``_STAGGER_GROUPS``) so 12-room size/health I/O is spread out.
        Low-frequency disk guard runs every ``_LOW_FREQ_INTERVAL`` ticks.

        Layered breakdown:
        - **High-frequency (every tick)**: controller ``tick()`` for elapsed
          time, and sync of preview playback position into the controller.
        - **Medium-frequency (staggered each tick)**: file-size polling via
          ``SizeUpdateJob`` and FFmpeg watchdog health-check. Failed
          recordings trigger an auto-reconnect in a background thread to
          keep the UI responsive.
        - **Low-frequency (~12s)**: disk-space guard; if free space
          drops below ``_MIN_FREE_BYTES_WHILE_RECORDING`` the recording is
          stopped automatically to prevent a mid-write crash.

        Dirty flags are reset after signal emission so the UI only refreshes
        when something actually changed.
        """
        self._tick_counter += 1
        self._publish_rooms_snapshot()
        is_medium_tick = (self._tick_counter % _MEDIUM_FREQ_INTERVAL == 0)
        is_low_tick = (self._tick_counter % _LOW_FREQ_INTERVAL == 0)
        is_disk_tick = (self._tick_counter % _DISK_FLOOR_CHECK_INTERVAL == 0)
        stagger_slot = self._tick_counter % _STAGGER_GROUPS

        for room_idx, room in enumerate(list(self._rooms_snapshot.values())):
            controller = room.controller
            room_medium = is_medium_tick and (room_idx % _STAGGER_GROUPS == stagger_slot)

            # ── Low-frequency (~12s): disk-full guard ──
            # 必须放在共享/legacy 路径分流**之前**：共享进样分支末尾的 continue
            # 曾让后面的磁盘检查对共享房间永不可达，而生产默认就是共享进样
            # （§5.1 承诺的 2GB 在录底线整体空转，2026-09-24 审查修复）。
            if is_disk_tick and room.is_recording:
                self._enforce_recording_disk_floor(room, controller)

            # ── Shared ingest health check (controller is None in Electron) ──
            registry = get_shared_ingest_registry()
            ingest = registry.get(room.room_id)
            # ── Check the capture even when shared ingest only serves preview ──
            if room.is_recording and (ingest is None or self._legacy_recording_owns(room)):
                tick_fn = getattr(controller, "tick", None)
                if callable(tick_fn):
                    try:
                        error_msg = tick_fn()
                        if error_msg and not room.is_reconnecting:
                            _mark_failed_candidate(room, error_msg)
                            self._start_recording_reconnect_thread(room, error_msg)
                    except Exception as exc:
                        # 单个 controller 的计时异常不得杀死 RoomOrchestrator；
                        # 否则所有房间的预览重连、磁盘守卫和持续分析状态都会冻结。
                        _log.warning(
                            "Room %s controller tick failed: %s",
                            room.room_id,
                            exc,
                        )
                elif room.room_id not in self._missing_controller_tick_warned:
                    self._missing_controller_tick_warned.add(room.room_id)
                    _log.warning(
                        "Room %s controller has no tick(); heartbeat continues in degraded mode",
                        room.room_id,
                    )

            use_shared_health = ingest is not None and (
                room.is_recording or room.preview_enabled
            )
            if use_shared_health:
                try:
                    self._maybe_prefetch_http_session_lease(room)
                    if ingest is not None:
                        # 关键修复：上游退出后 recording_active 会立即变为 False。
                        # 如果错误可恢复（403/网络断开），先尝试重连再放弃；
                        # 仅在不可恢复或重连耗尽时才标记录制停止。
                        # 混合态例外：共享录制启动失败回退 legacy controller 后，
                        # 本房录制归 controller 所有（ingest 只承载预览），
                        # recording_active=False 是**正常**状态，不得据此判死
                        # （2026-09-24 修复：曾把这种房误判为共享录制停止，
                        # is_recording 置 False 而 FFmpeg 仍在写盘）。
                        if (
                            room.is_recording
                            and not getattr(ingest, "recording_active", False)
                            and not getattr(ingest, "recording_failover_in_progress", False)
                            and not room.is_reconnecting
                            and not self._legacy_recording_owns(room)
                        ):
                            err = getattr(ingest, "recording_error", "") or getattr(ingest, "upstream_error", "")
                            # 标记失败的 CDN 线路，让下次 re-parse 跳过它
                            _mark_failed_candidate(room, err)
                            recoverable = self._shared_ingest_recovery_allowed(room, ingest, err)
                            if err and recoverable and room.reconnect_attempts < _MAX_RECONNECT_ATTEMPTS:
                                _log.warning(
                                    "Room %s shared ingest 已停止（可恢复），触发重连: %s",
                                    room.room_id, err[:120],
                                )
                                room.is_reconnecting = True
                                self._start_recording_reconnect_thread(room, err)
                            else:
                                _log.warning(
                                    "Room %s shared ingest 已停止（不可恢复/重连耗尽），同步 is_recording=False: %s",
                                    room.room_id, err,
                                )
                                room.is_recording = False
                                room.is_reconnecting = False
                                if err:
                                    room.last_error = err
                                self._dirty_recording = True
                                self.bus.emit("recording_stopped",
                                    room.room_id,
                                    'shared_ingest_stopped',
                                    err or "共享进样上游已停止",
                                )
                                continue
                        preview_error = getattr(ingest, "preview_error", "")
                        if preview_error and room.preview_enabled and not room.is_reconnecting:
                            from lsc.platforms.recovery_policy import (
                                recovery_action as _preview_recovery_action,
                            )

                            preview_action = _preview_recovery_action(
                                getattr(room, "stream_info", None),
                                preview_error,
                                saw_first_ts=bool(
                                    getattr(ingest, "_upstream_has_produced_data", False)
                                ),
                            )
                            if preview_action == "restart_preview_sink":
                                _log.warning(
                                    "Room %s shared preview sink failed; scheduling isolated restart: %s",
                                    room.room_id,
                                    preview_error[:160],
                                )
                                if self._start_supervised_recovery(room, preview_error):
                                    # restart_preview_sink only replaces the preview
                                    # encoder; recording/upstream state is untouched.
                                    room.preview_error = ""

                        ingest_error = getattr(ingest, "recording_error", "") or getattr(ingest, "upstream_error", "")
                        rotate_lease = False
                        if ingest_error:
                            from lsc.platforms.recovery_policy import (
                                recovery_action as _recovery_action,
                            )

                            rotate_lease = (
                                _recovery_action(
                                    getattr(room, "stream_info", None),
                                    ingest_error,
                                    saw_first_ts=bool(
                                        getattr(ingest, "_upstream_has_produced_data", False)
                                    ),
                                )
                                == "rotate_lease"
                            )
                        if rotate_lease and not room.is_reconnecting:
                            _log.info(
                                "Room %s rotating signed HTTP lease: %s",
                                room.room_id,
                                ingest_error[:120],
                            )
                            if self._use_supervised_recovery(room):
                                self._start_supervised_recovery(room, ingest_error)
                            elif not self._recover_shared_upstream_in_place(room):
                                # RISK-004：原地换上游被 60s 窗口限流或无法执行时，
                                # 升级为重启录制 sink（不得静默停留在死状态）。
                                _log.warning(
                                    "Room %s in-place upstream rotation unavailable; "
                                    "escalating to recording reconnect",
                                    room.room_id,
                                )
                                room.is_reconnecting = True
                                self._start_recording_reconnect_thread(
                                    room, ingest_error
                                )
                        elif ingest_error and not room.is_reconnecting and not self._shared_ingest_recovery_allowed(room, ingest, ingest_error):
                            if not room.is_recording:
                                continue
                            # 混合态保护：录制归 legacy controller 时，ingest 的
                            # 终态错误只影响预览/上游，不得把房间录制判死
                            # （2026-09-24 修复，同上方 recording_active 判定）。
                            if self._legacy_recording_owns(room):
                                _log.warning(
                                    "Room %s shared ingest terminal failure but recording owned by legacy controller; keep recording: %s",
                                    room.room_id,
                                    ingest_error,
                                )
                            else:
                                _log.warning(
                                    "Room %s shared ingest terminal failure; skip reconnect: %s",
                                    room.room_id,
                                    ingest_error,
                                )
                                room.is_recording = False
                                room.is_reconnecting = False
                                room.last_error = ingest_error
                                self._dirty_recording = True
                                self.bus.emit(
                                    "recording_stopped",
                                    room.room_id,
                                    "shared_ingest_terminal_failure",
                                    ingest_error,
                                )
                        elif ingest_error and not room.is_reconnecting:
                            _log.warning("Room %s shared ingest error: %s", room.room_id, ingest_error)
                            if room.is_recording:
                                _mark_failed_candidate(room, ingest_error)
                                self._start_recording_reconnect_thread(room, ingest_error)
                            elif room.preview_enabled and self._use_supervised_recovery(room):
                                self._start_supervised_recovery(room, ingest_error)
                        elif room_medium and not room.is_reconnecting:
                            if (
                                getattr(ingest, "recording_active", False)
                                and not getattr(ingest, "recording_failover_in_progress", False)
                                and room.record_output_path
                            ):
                                stall_msg = self._check_shared_ingest_file_stall(room)
                                if stall_msg:
                                    _log.warning("Room %s shared ingest stall: %s", room.room_id, stall_msg)
                                    self._start_recording_reconnect_thread(room, stall_msg)
                        if (room.is_reconnecting
                                and room.reconnect_next_attempt_at > 0
                                and _time.monotonic() >= room.reconnect_next_attempt_at):
                            self._start_recording_reconnect_thread(
                                room,
                                room.last_error or "录制恢复到期",
                            )
                        # 主动流 URL 过期检测（与 controller 路径对齐）
                        # 正在健康录制中时禁止主动切断；真正的断流由看门狗毫秒级接管
                        if (
                            is_low_tick
                            and room.is_recording
                            and not room.is_reconnecting
                            and not self._is_recording_active_and_healthy(room)
                        ):
                            stream_url = ""
                            if room.stream_info and room.stream_info.stream_url:
                                stream_url = room.stream_info.stream_url
                            if stream_url and _should_proactively_refresh_stream(
                                stream_url, room.stream_parsed_at
                            ):
                                _log.info("Room %s stream URL expiring soon (shared ingest), proactive reconnect", room.room_id)
                                room.is_reconnecting = True
                                room._cancel_reconnect.clear()
                                self._do_proactive_reconnect(room)
                except Exception as exc:
                    # §7.3.3 心跳隔离：单房共享进样 tick 的未预期异常不得中止本轮
                    # 对其余房间的处理，也不得跳过后续的 global_tick 广播。
                    _log.warning(
                        "Room %s shared ingest health tick failed: %s",
                        room.room_id,
                        exc,
                    )
                continue

            if room.preview_enabled and not room.preview_paused:
                widget = room.preview_widget
                if widget is not None:
                    pos_fn = getattr(widget, "time_pos", None)
                    if callable(pos_fn):
                        try:
                            pos = float(pos_fn() or 0.0)
                            # 预览开着但没在录的房间，room.controller 可能还是 None：
                            # 上面 tick 走的是 getattr(controller, ...) 容错，这里直接
                            # 赋属性就会 AttributeError，必须显式判。
                            if pos > 0 and controller is not None:
                                controller.current_sec = pos
                        except Exception as exc:
                            _log.debug("操作异常（已忽略）: %s", exc)

            # ── Medium-frequency (staggered): file size + health check ──
            if room_medium:
                # 首帧写入校正: 仅在 recording_media_start_mono 未设置精确值时执行。
                # 共享进样模式下 _wait_for_start_mono 已写入精确值，不可被启发式覆盖。
                if (room.is_recording and room.record_output_path
                        and room.recording_start_mono
                        and not getattr(room, '_first_frame_corrected', False)
                        and not getattr(room, 'recording_media_start_mono', None)):
                    try:
                        if os.path.exists(room.record_output_path):
                            file_size = os.path.getsize(room.record_output_path)
                            if file_size > 10240:
                                # 不要用固定的 2.5s 猜测覆盖已捕获到的首帧时刻。
                                # recording_start_mono 在 capture.start 的首帧探测返回后设置，
                                # 比“now - 2.5”更接近真实媒体起点；不同网络/编码耗时可能偏差数秒。
                                media_start = room.recording_start_mono or (_time.monotonic() - 2.5)
                                room.recording_start_mono = media_start
                                room.recording_media_start_mono = media_start
                                room._first_frame_corrected = True
                                if room.recording_id:
                                    get_timeline_service().on_recording_id_change(
                                        room.room_id,
                                        room.recording_id,
                                        media_start_mono=media_start,
                                    )
                                _log.info(
                                    "Room %s recording_start_mono 首帧校正完成 (file_size=%d)",
                                    room.room_id, file_size,
                                )
                    except OSError as exc:
                        # isfile 与 getsize 之间的竞态（文件刚好被定稿改名）：
                        # 本 tick 跳过首帧校正即可，但留 debug 便于对账。
                        _log.debug(
                            "Room %s first-frame correction skipped: %s", room.room_id, exc
                        )

                if room.is_recording and room.record_output_path:
                    self._submit_worker(
                        SizeUpdateJob(room, room.record_output_path).run
                    )

                if room.is_recording and not room.is_reconnecting:
                    watchdog_fn = getattr(controller, "watchdog_check", None)
                    try:
                        error_msg = watchdog_fn() if callable(watchdog_fn) else None
                    except Exception as exc:
                        _log.warning(
                            "Room %s controller watchdog failed: %s",
                            room.room_id,
                            exc,
                        )
                        error_msg = None
                    if error_msg:
                        _log.warning("Room %s watchdog: %s", room.room_id, error_msg)
                        _mark_failed_candidate(room, error_msg)
                        self._start_recording_reconnect_thread(room, error_msg)

            # 重连到期必须每 tick 检查，不得被交错轮询推迟
            if (room.is_recording and room.is_reconnecting
                    and room.reconnect_next_attempt_at > 0
                    and _time.monotonic() >= room.reconnect_next_attempt_at):
                self._start_recording_reconnect_thread(
                    room,
                    room.last_error or "录制恢复到期",
                )

            # ── Low-frequency (~12s): lease refresh (disk guard 已前置到路径分流前) ──
            if is_low_tick and room.is_recording:
                if self._pipeline_component_enabled("stream_lease_v2", room):
                    self._schedule_v2_lease_refresh(room)

                # 主动流 URL 过期检测：在 URL 过期前重启录制以获取新 URL
                # 正在健康录制中时禁止主动切断；真正的断流由看门狗毫秒级接管
                if (
                    room.is_recording
                    and not room.is_reconnecting
                    and not self._is_recording_active_and_healthy(room)
                ):
                    stream_url = ""
                    if room.stream_info and room.stream_info.stream_url:
                        stream_url = room.stream_info.stream_url
                    if stream_url and _should_proactively_refresh_stream(
                        stream_url, room.stream_parsed_at
                    ):
                        _log.info("Room %s stream URL expiring soon, proactive reconnect", room.room_id)
                        room.is_reconnecting = True
                        room._cancel_reconnect.clear()
                        self._do_proactive_reconnect(room)

        # Notify UI to refresh timelines and stats.
        # Always emit on high-frequency ticks for smooth timeline updates.
        self.bus.emit("global_tick")

        # Medium-frequency: emit signal so backend can broadcast updated
        # file sizes for recording rooms (rooms_updated with fresh record_size_mb).
        if is_medium_tick:
            self.bus.emit("medium_tick")

        if is_low_tick:
            self.bus.emit("low_tick")

        # Reset dirty flags after emission
        self._dirty_recording = False
        self._dirty_connection = False

    def _cached_disk_free_bytes(self, path: str) -> int:
        """`shutil.disk_usage` 按目录 6s TTL 缓存（慢盘不阻塞编排线程）。"""
        key = os.path.abspath(path)
        now = _time.monotonic()
        with self._disk_usage_lock:
            cached = self._disk_usage_cache.get(key)
            if cached is not None and cached[0] > now:
                return cached[1]
        free = int(shutil.disk_usage(key).free)
        with self._disk_usage_lock:
            self._disk_usage_cache[key] = (now + _DISK_USAGE_CACHE_TTL_SEC, free)
        return free

    def _enforce_recording_disk_floor(self, room: Any, controller: Any) -> None:
        """磁盘满保护（CLAUDE.md §5.1）：录制中剩余空间低于 2GB 时强制安全关停。

        共享进样与 legacy 两条录制路径都必须覆盖——由 ``_on_global_tick`` 在
        路径分流之前统一调用，任何分支的提前 ``continue`` 都不可能绕过它。
        优先检查 ``room.record_output_path`` 所在目录（跨盘输出时不看可能过期的
        ``controller.output_dir``，RISK-015），并用 6s 缓存避免慢盘卡顿。
        """
        try:
            output_path = str(getattr(room, "record_output_path", "") or "")
            rec_dir = os.path.dirname(output_path) if output_path else ""
            if not rec_dir or not os.path.isdir(rec_dir):
                rec_dir = str(getattr(controller, "output_dir", "") or "")
            if not rec_dir or not os.path.isdir(rec_dir):
                _log.debug("Disk check skipped for room %s: rec_dir=%r", room.room_id, rec_dir)
                return
            free = self._cached_disk_free_bytes(rec_dir)
            if free < _MIN_FREE_BYTES_WHILE_RECORDING:
                _log.warning(
                    "Room %s disk space low (%.1f GB left), stopping recording",
                    room.room_id,
                    free / (1024 ** 3),
                )
                self.stop_recording_async(room.room_id)
                disk_msg = f"磁盘空间不足，录制已自动停止（剩余 {free / (1024 ** 3):.1f} GB）"
                room.last_error = disk_msg
                self._dirty_recording = True
                try:
                    self.bus.emit("recording_stopped",
                        room.room_id, 'disk_full', disk_msg,
                    )
                except Exception as exc:
                    _log.debug("recording_stopped emit failed: %s", exc)
        except Exception as exc:
            _log.warning("Disk space check failed for room %s: %s", room.room_id, exc)
