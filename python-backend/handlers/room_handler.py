"""WebSocket 消息路由器：处理前端请求并与 RoomOrchestrator 交互。
将前端的房间管理、录制、导出、预览、分析等操作路由到编排线程执行，
并通过广播将房间状态变更实时推送给前端。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil

# 添加 lsc 到 Python 路径
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import uuid4

_LSC_ROOT = os.path.join(os.path.dirname(__file__), '..', '..')
if _LSC_ROOT not in sys.path:
    sys.path.insert(0, _LSC_ROOT)
from broadcast_hub import PreRedactedBroadcast
from continuous_finalization import (
    FinalizationJob,
    boundary_quality_reason_code,
    classify_boundary_quality,
    finalization_requires_full_rescan,
    merge_ranges,
    uncovered_ranges,
)
from persistence import (
    archive_finalization_job,
    load_recording_history,
    save_analysis_results,
    save_finalization_job,
    save_rooms,
)
from persistence import (
    save_recording_history as _persist_save_recording_history,
)

from handlers.timeline_handlers import (
    register_timeline_handlers,
)
from lsc.analyzer.ocr_accel import get_ocr_accel_status
from lsc.config import (
    is_platform_pipeline_component_enabled,
    is_platform_v2_hard_blocked,
    load_config,
)
from lsc.core.orchestrator import (
    RoomOrchestrator,
    _get_configured_max_previews,
    _get_configured_max_rooms,
    _is_stream_offline_error,
)
from lsc.core.services.ingest_registry import PreviewStreamRegistry, get_shared_ingest_registry
from lsc.core.services.mse_streamer import MseStreamer, _check_nvenc
from lsc.core.services.resource_monitor import collect_system_stats, get_resource_pressure
from lsc.core.services.timeline_service import (
    get_timeline_service,
)
from lsc.platforms.base import ERROR_OFFLINE, StreamInfo
from lsc.platforms.diagnostics import degradation_snapshot, note_degradation
from lsc.platforms.failure import FailureKind, classify_failure
from lsc.platforms.recovery_policy import mark_failed_candidate, recovery_action
from lsc.platforms.redaction import redact_text, redact_url
from lsc.platforms.registry import detect_platform, get_display_name, parse_stream, select_quality
from lsc.utils.cancellable_ffmpeg import FFmpegCancelled
from lsc.utils.coerce import safe_float
from lsc.utils.error_messages import humanize_error, humanize_error_with_suggestion
from lsc.utils.process_launcher import budget_snapshot, run_hidden

_log = logging.getLogger('lsc.handlers')
_MAX_ROOM_URL_LENGTH = 2048
_MAX_ROOM_URLS_PER_ADD = 12
# 单房间录制轴→直播 MSE 预览轴校准保护。
_PREVIEW_CLOCK_MAX_SAMPLE_AGE_SEC = 15.0
# MSE currentTime 可能携带任意 PTS 基座，不能按“直播延迟通常几秒”拒绝；
# 这里只拦截明显的单位/系统时钟错误，允许约 24 小时的流时间基座。
_PREVIEW_CLOCK_MAX_ABS_DELTA_SEC = 24 * 60 * 60
def _should_refresh_failed_stream(error: object) -> bool:
    """Use typed media failures for candidate quarantine/URL refresh."""
    text = str(error or "")
    lowered = text.lower()
    if "preview stdout stalled" in lowered:
        return False
    if "signed http remote eof after media" in lowered:
        return False
    kind = classify_failure(text)
    if kind is FailureKind.PREVIEW_ENCODER_FAILURE:
        return False
    return kind in {
        FailureKind.CDN_FORBIDDEN,
        FailureKind.SIGNATURE_EXPIRED,
        FailureKind.CONNECTION_RESET,
        FailureKind.CONNECT_TIMEOUT,
    }
def _preview_auto_reconnect_allowed(stream_info_or_platform: object) -> bool:
    """Whether preview errors may enter the automatic MSE reconnect loop."""
    if isinstance(stream_info_or_platform, str):
        platform = stream_info_or_platform
    else:
        platform = str(getattr(stream_info_or_platform, "platform", "") or "")
    from lsc.platforms.capabilities import get_platform_capabilities
    return bool(get_platform_capabilities(platform).preview_auto_reconnect)
def _is_lease_rotation_error(
    stream_info: object | None,
    error: object,
    *,
    saw_first_ts: bool = False,
) -> bool:
    """True when a shared-upstream clean EOF should rotate the signed lease."""
    return recovery_action(stream_info, error, saw_first_ts=saw_first_ts) == "rotate_lease"
async def queue_export(
    room_id,
    start_sec,
    end_sec,
    label='clip',
    preset_id='',
    source='',
    job_id='',
    mark_in_wallclock=None,
    mark_out_wallclock=None,
    recording_start_mono=None,
    recording_media_start_mono=None,
    use_room_marks=False,
    content_offset=None,
    pre_mapped=False,
):
    """兼容旧导入路径，委托给统一导出实现。
    请求快照（mark_in_wallclock/mark_out_wallclock/recording_start_mono）和
    ``_resolve_export_range`` 的 exact/approximate 语义仍由统一实现负责；
    snap_in/snap_out/snap_rec 会优先于房间标记；
    部分墙钟快照缺失时只回退到 ``start_sec - content_offset``，无墙钟快照
    时才允许 use_room_marks。该桥接不直接读取房间当前标记。
    """
    from handlers.export_handlers import get_queue_export
    delegate = get_queue_export()
    if delegate is None:
        return {'error': 'export handler is not initialized'}
    return await delegate(
        room_id,
        start_sec,
        end_sec,
        label=label,
        preset_id=preset_id,
        source=source,
        job_id=job_id,
        mark_in_wallclock=mark_in_wallclock,
        mark_out_wallclock=mark_out_wallclock,
        recording_start_mono=recording_start_mono,
        recording_media_start_mono=recording_media_start_mono,
        use_room_marks=use_room_marks,
        content_offset=content_offset,
        pre_mapped=pre_mapped,
    )
def _invalid_room_url_result(url: str, error: str, error_code: str = "invalid_url") -> dict[str, Any]:
    """构造统一的直播间链接验证失败结果。"""
    safe_url = redact_url(url)
    return {
        "valid": False,
        "url": safe_url,
        "normalized_url": safe_url,
        "error": redact_text(error),
        "error_code": error_code,
    }
def _error_response(exc: Exception | str) -> dict[str, Any]:
    """生成带修复建议的错误响应（P1-1: 错误提示友好化）"""
    raw = redact_text(exc)
    info = humanize_error_with_suggestion(raw)
    return {'success': False, 'error': info['message'], 'suggestion': info.get('suggestion')}
def _room_url_shape(raw_url: object) -> tuple[str, str | None]:
    """直播间 URL 的**纯结构**校验（不做任何网络解析）。

    返回 `(规范化后的 url, 错误信息或 None)`。单条入口 `_validate_room_url_candidate`
    与批量落盘入口 `save_rooms` 必须共用这份判据：此前两条写入口两套规则，
    `save_rooms` 只查"是不是字符串"，任何超长/带控制字符/非 http(s) 的 URL 都能
    绕过 `add_room` 的约束直接进 `rooms.json`（P0 持久化）。
    """
    if not isinstance(raw_url, str):
        return "", "直播间链接必须是文本"
    url = raw_url.strip()
    if not url:
        return url, "请输入直播间链接"
    if len(url) > _MAX_ROOM_URL_LENGTH:
        return url, "直播间链接过长"
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return url, "链接中不能包含空格、换行或控制字符"
    try:
        parsed = urlsplit(url)
        # 访问 port 属性可同时触发非法端口格式校验。
        _ = parsed.port
    except ValueError:
        return url, "链接格式无效，请检查地址是否完整"
    if parsed.scheme.lower() not in {"http", "https"}:
        return url, "仅支持 http:// 或 https:// 直播间链接"
    if not parsed.hostname:
        return url, "链接缺少有效的网站域名"
    if parsed.username is not None or parsed.password is not None:
        return url, "直播间链接不能包含用户名或密码"
    return url, None


def _validate_room_url_candidate(raw_url: object) -> dict[str, Any]:
    """校验 URL 格式并通过平台适配器实际解析直播间。
    该函数会进行网络解析，必须在线程池中调用，不能阻塞 WebSocket 事件循环。
    已识别平台返回 ``offline`` 时仍视为有效直播间：用户可以先添加未开播房间。
    """
    url, shape_error = _room_url_shape(raw_url)
    if shape_error is not None:
        return _invalid_room_url_result(url, shape_error)
    # URL validation is also a platform-facing parse entry point.  Once all
    # V2 components are enabled for this platform, keep it on the same
    # resolver bridge so the first room add cannot silently warm the legacy
    # URL-only cache or bypass credential scoping.  Media probing and lease
    # issuance still happen at connect time; this stage only validates the
    # room identity and presents metadata to the UI.
    platform_hint = detect_platform(url)
    cfg = load_config()
    use_v2 = all(
        is_platform_pipeline_component_enabled(component, platform_hint, cfg)
        for component in (
            "unified_resolver_v2",
            "media_probe_v2",
            "stream_lease_v2",
        )
    )
    if use_v2:
        from lsc.platforms.models import ResolveRequest
        from lsc.platforms.resolver import resolve_stream_v2
        result = resolve_stream_v2(
            ResolveRequest(
                source_url=url,
                force_refresh=False,
                request_id="room-url-validation",
            )
        )
        resolved_platform = str(getattr(result, "platform", "") or platform_hint or "unknown")
        first_candidate = next(iter(getattr(result, "candidates", ()) or ()), None)
        # 用真实 StreamInfo 而不是 SimpleNamespace 鸭子类型：两条分支必须交出
        # 同一个形状，否则下游碰一下 `info.raw` / `quality_urls` 就 AttributeError。
        info = StreamInfo(
            platform=resolved_platform,
            room_url=str(getattr(result, "room_url", "") or url),
            stream_url=str(getattr(first_candidate, "url", "") or ""),
            streamer=str(getattr(result, "anchor_name", "") or ""),
            title=str(getattr(result, "room_title", "") or ""),
            is_live=str(getattr(result, "live_status", "") or "").upper() == "LIVE",
            error=(
                str(getattr(getattr(result, "error", None), "user_message", "") or "")
                if getattr(result, "error", None) is not None
                else ""
            ),
            error_code=str(
                getattr(getattr(result, "error", None), "code", "") or ""
            ),
        )
    else:
        info = parse_stream(url)
    platform = str(info.platform or "unknown")
    platform_name = get_display_name(platform)
    base_result: dict[str, Any] = {
        "url": redact_url(url),
        "normalized_url": redact_url(str(info.room_url or url)),
        "platform": platform,
        "platform_name": platform_name,
        "streamer": redact_text(info.streamer or ""),
        "title": redact_text(info.title or ""),
        "is_live": bool(info.is_live),
        "error_code": str(info.error_code or ""),
    }
    # 已识别的直播间即使尚未开播也允许添加，避免用户必须等开播后才能建房。
    if info.error_code == ERROR_OFFLINE and platform != "unknown":
        return {
            **base_result,
            "valid": True,
            "warning": "链接有效，主播当前未开播",
        }
    if info.error:
        return {
            **base_result,
            "valid": False,
            "error": redact_text(humanize_error(str(info.error))),
        }
    if platform == "unknown" or not (info.stream_url or info.is_live):
        return {
            **base_result,
            "valid": False,
            "error": "未能识别有效的直播间或直播流",
            "error_code": str(info.error_code or "unsupported_url"),
        }
    return {
        **base_result,
        "valid": True,
        "message": f"已识别为{platform_name}直播间",
    }
# 打包后的 backend 位于 Program Files/resources，不能在代码目录旁保存可变数据。
# Electron 启动时会传入 LSC_DATA_DIR（其 userData 目录）；开发模式保留项目内
# python-backend 目录作为回退，以避免改变本地调试的既有配置位置。
_PERSISTENCE_DIR = os.environ.get('LSC_DATA_DIR') or os.path.join(os.path.dirname(__file__), '..')
SETTINGS_FILE = os.path.join(_PERSISTENCE_DIR, 'settings.json')
RECORDING_HISTORY_FILE = os.path.join(_PERSISTENCE_DIR, 'recording_history.json')
def _load_recording_history() -> list[dict[str, Any]]:
    """从文件加载录制历史，失败返回空列表（主文件损坏时经 .bak 恢复）。"""
    return load_recording_history(RECORDING_HISTORY_FILE, max_entries=_MAX_RECORDING_HISTORY)

def _atomic_write_json(file_path: str, data: Any) -> None:
    """原子写入 JSON 文件：先写 .tmp 再 replace，防止断电损坏。"""
    tmp_path = file_path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, file_path)
def _save_recording_history(history: list[dict[str, Any]]) -> None:
    """持久化录制历史：委托 persistence（tmp + .bak + 原子替换 + 独立锁）。

    RISK-016：与 rooms.json 同口径的耐久度。异步调用方（recording_handlers）
    必须经 executor 调本函数，不要在事件循环内同步 json.dump。
    """
    if not _persist_save_recording_history(history, RECORDING_HISTORY_FILE):
        _log.error("保存录制历史失败: %s", RECORDING_HISTORY_FILE)
# 录制历史上限：防止 24x7 长期运行时 JSON 无限膨胀（#18）
# 必须在 _load_recording_history() 之前定义，因为该函数在模块加载时即调用
_MAX_RECORDING_HISTORY = 500
recording_history: list[dict[str, Any]] = _load_recording_history()
# 保护 recording_history 的锁：start_handler（asyncio 线程）与 stop_handler
# （编排线程 via orchestrator.call）并发读写，无锁可丢记录或损坏列表（#17）
_recording_history_lock = threading.Lock()
# ── 切片命名工具（与前端 clipNaming.ts 保持同步）──
def _sanitize_streamer_name(name: str, max_len: int = 6) -> str:
    """清理主播名中的非法文件名字符，默认截断至 6 字符（短列表名）。"""
    cleaned = re.sub(r'[/\\:*?"<>|]', '_', (name or '未知')).strip() or '未知'
    return cleaned[:max_len]
def format_manual_clip_label(streamer: str, index: int) -> str:
    """手动切片 label：{主播}_M{NN}"""
    return f"{_sanitize_streamer_name(streamer)}_M{index:02d}"
def format_ai_round_clip_label(streamer: str, round_idx: int, index: int = 0) -> str:
    """AI 回合切片 label：{主播}_R{NN}。

    序号用 per-room 单调计数器 ``index``（保证同房间唯一）；``round_idx`` 是
    分析器的回合枚举序号，跨扫描批次会重复——2026-09-13 真机两场都在列表里
    出现两条 R02（不同回合同号）。index<=0 时回退 round_idx 兼容旧调用。
    """
    seq = index if index and index > 0 else round_idx
    return f"{_sanitize_streamer_name(streamer)}_R{seq:02d}"
# 每房间手动切片计数器（room_id -> 当前序号）
_manual_clip_counters: dict[str, int] = {}
_clip_label_lock = threading.RLock()
# 每房间 AI 回合切片计数器（room_id -> 当前序号）
_ai_clip_counters: dict[str, int] = {}
# listed_key -> 首发分配的切片标签：upsert（边界精修重新入列）必须复用首发标签。
# 此前 upsert 直接取当前计数值，会与"最近一条首发"的切片撞号
# （2026-09-13 真机：R02 同时挂在 00:05:18-00:05:45 与 00:01:45-00:04:15 两条上）。
_listed_clip_labels: dict[str, str] = {}


def _resolve_ai_clip_label(listed_key: str, rid: str, room_name: str, round_idx: int, *, is_first: bool) -> str:
    """分配/复用 AI 回合切片标签。

    - 首发入列（is_first=True）：序号自增并按 listed_key 记忆；
    - upsert（边界精修后重新入列）：复用首发标签，避免与后续切片撞号；
    - 无首发记忆的 upsert（进程重启后）：退回当前序号，保持旧行为。
    """
    remembered = _listed_clip_labels.get(listed_key)
    if remembered:
        return remembered
    if not is_first:
        # 无首发记忆（进程重启后）：退回当前单调计数器；计数器不存在时
        # format 内部回退 round_idx（旧行为）。
        return format_ai_round_clip_label(room_name, round_idx, _ai_clip_counters.get(rid, 0))
    # 有界化与 _listed_clip_ids 同纪律（_CLIP_KEY_CACHE_MAX=20000，超限裁最旧一半）
    with _clip_label_lock:
        if len(_listed_clip_labels) >= 20000:
            for _old_key in list(_listed_clip_labels)[:10000]:
                _listed_clip_labels.pop(_old_key, None)
        _ai_clip_counters[rid] = _ai_clip_counters.get(rid, 0) + 1
        label = format_ai_round_clip_label(room_name, round_idx, _ai_clip_counters[rid])
        _listed_clip_labels[listed_key] = label
    return label
# Analytics jobs in progress: {room_id: {"progress": 0.0, "highlights": [...], "completed_at": float}}
_analysis_jobs: dict[str, dict[str, Any]] = {}
_analysis_jobs_lock = threading.RLock()
_ANALYSIS_JOB_TTL = 300.0  # 5 分钟后自动清理已完成的分析结果
# 持续分析任务状态：room_id -> {task, last_analyzed, highlights, cancelled}
# 边录边分析：后台 asyncio 任务定期对录制文件新增段做增量场景检测
_continuous_tasks: dict[str, dict[str, Any]] = {}
# 房级「终态权威快照」：持续分析任务态被 pop 之后，导出/草稿仍需回答
# 「这条 round_key 属于当前录制 epoch 吗、它的权威终态是什么」。
# 现场（2026-09-11 20:45:20→20:45:21）：收尾任务态 pop 与用户导出相隔 1 秒，权威回落到
# 20:37 的旧分析 sidecar，把 20:43:26 已定稿的 round-000105 改回 pending_lookahead 后
# 按「未确认」跳过；round-000135 则因不在任何权威集合被报成「旧分析会话遗留切片」。
# 快照只读、不改变读路径优先级（活跃任务仍是第一权威），新录制 epoch / 删房时清除。
_last_authority_snapshots: dict[str, dict[str, Any]] = {}
_AUTHORITY_SNAPSHOT_LISTED_MAX = 500


def _preserve_authority_snapshot(
    room_id: str,
    task_state: dict[str, Any] | None,
    *,
    source: str = 'continuous_finalize',
) -> None:
    """任务态被丢弃前留下终态权威快照（切片入列快照 + 拒绝 tombstone）。"""
    if not room_id or not isinstance(task_state, dict):
        return
    listed = task_state.get('listed_clips')
    if not isinstance(listed, dict) or not listed:
        return
    kept = [
        (key, dict(value))
        for key, value in list(listed.items())[-_AUTHORITY_SNAPSHOT_LISTED_MAX:]
        if isinstance(value, dict)
    ]
    with _analysis_jobs_lock:
        _last_authority_snapshots[room_id] = {
            'room_id': room_id,
            'target_room_ids': list(task_state.get('target_room_ids') or []),
            'recording_id': str(task_state.get('recording_id') or ''),
            'listed_clips': dict(kept),
            'rejected_round_keys': dict(task_state.get('rejected_round_keys') or {}),
            'listed_clip_count': len(listed),
            'saved_at': time.time(),
            'source': source,
        }
    _log.info(
        "终态权威快照已保留: room_id=%s, listed=%d, source=%s",
        room_id, len(kept), source,
    )




def _sync_analysis_save_path(manager: Any, room_id: str, video_path: str | None) -> str:
    """落盘前把分析结果路径同步到房间当前录像（归档改名后不再写旧名 sidecar）。

    录像定稿改名（`_录制中.mp4` → `_至_….mp4`）时 `sidecar 随录像定稿改名`，
    但持续分析循环里可能仍持有改名前的路径：现场 20:38:42 改名，20:39:27 那次
    落盘仍写 `…_录制中.analysis.json`，归档文件的 sidecar 冻在 20:37 快照。
    返回可用的保存路径（房间当前录像存在时以其为准，否则退回入参）。
    """
    fallback = str(video_path or "")
    try:
        room = manager.get_room(room_id) if manager is not None else None
    except Exception:  # noqa: BLE001 — 取房间失败不应阻断落盘
        room = None
    current = str(getattr(room, "record_output_path", "") or "")
    if not current or current == fallback:
        return fallback or current
    if os.path.isfile(current):
        if fallback and not os.path.isfile(fallback):
            _log.info(
                "分析落盘路径已随归档改名同步: room_id=%s, %s -> %s",
                room_id, os.path.basename(fallback), os.path.basename(current),
            )
        return current
    return fallback or current


def _clear_authority_snapshot(room_id: str) -> None:
    """清除终态权威快照（新录制 epoch / 删房）。"""
    if not room_id:
        return
    with _analysis_jobs_lock:
        _last_authority_snapshots.pop(room_id, None)
_VALORANT_INCREMENTAL_LOOKBACK_SEC = 30.0  # 纯 OCR 增量回看（失败/重连/首窗兜底，与 valorant_plugin 一致）
_VALORANT_STEADY_LOOKBACK_SEC = 8.0  # 稳态增量回看：FSM/锚点跨窗口持久化，回看只承担 seek 稳定性缓冲
_VALORANT_MAX_CATCHUP_SEC = 90.0  # 单次 tick 最多向前追赶的新内容时长
# 录制中可分析尖端 = 墙钟 − 写缓冲。frag_keyframe 下 15s 足够避开未落盘尾部；
# 旧值 30s 导致启动后空等半分钟、UI 滞后地板也卡在 ~30s。
_RECORDING_WRITE_BUFFER_SEC = 15.0
_VALORANT_KICK_AHEAD_SEC = 8.0  # 增量 kick：相对 last_analyzed 至少攒够的新媒体秒
# 停录后 ffprobe/码率缓存允许超出最后录制墙钟的容差；超过则钳制（防 open_tail 虚高出点）
_POST_STOP_DURATION_SLACK_SEC = 30.0
# OCR 扫描 TimeoutError 后：降级纯音频追赶，避免立刻再开超大 OCR 窗压垮 DirectML
_OCR_DEGRADE_TICKS_AFTER_TIMEOUT = 5
_POST_TIMEOUT_MAX_CATCHUP_SEC = 60.0
_SCAN_ABORT_GRACE_SEC = 3.0  # 停止目标：3 秒内终止 FFmpeg 并退出当前短推理批次
_SCAN_ABORT_HARD_SEC = 30.0  # 超时后继续等待线程释放 semaphore 的硬上限，避免永久挂死任务槽
_VALORANT_MIN_LIST_DURATION_SEC = 5.0  # list_only 入列下限（短 spike 回合也须进列表待确认）
_OCR_BOUNDARY_SOURCE = "valorant_ocr_v1"  # 纯 OCR 路径产出（顶部条 + 中央横幅）
# 收尾缺口补扫产出的候选（视觉低频巡检合成）：与 OCR 候选一样入列待审，
# 但来源标记独立保留，便于事后统计"哪些切片是补扫捞回来的"。
_SWEEP_BOUNDARY_SOURCE = "valorant_vision_sweep_v1"
_LISTABLE_BOUNDARY_SOURCES = frozenset({_OCR_BOUNDARY_SOURCE, _SWEEP_BOUNDARY_SOURCE})
_OCR_VALID_START_BY = frozenset({"ocr_combat", "refined_combat", "vision_gap_sweep"})
_OCR_VALID_END_BY = frozenset({"next_prep", "open_tail", "next_combat"})
_BROADCAST_VALID_END_BY = frozenset({"next_prep", "broadcast_exclusion"})
_BROADCAST_MAX_ROUND_DURATION_SEC = 150.0
_OCR_FINALIZE_OVERLAP_SEC = 120.0
# 收尾 fresh full 不再一次性扫描整段录像；每个分片最多推进 90s 新内容，
# 保留有限重叠以维持 FSM/边界连续性，最后一个分片才 force_close。
_FINALIZATION_CHUNK_SEC = 90.0
_FINALIZATION_CHUNK_OVERLAP_SEC = 8.0
# 收尾完成判定容差：worker_dur（= 收尾扫描终点）与录制终点相差小于该值视为已扫到尾部。
# 过大则尾部回合漏检；过小则码率估算/墙钟钳制的微小误差导致收尾扫描反复重扫。
_OCR_FINALIZE_TAIL_EPS = 8.0
# 副房映射越界容差：映射出点超出副房定格录制时长该值以上时跳过该副房切片
# （副房先停录、主房继续分析时，后续回合按 content_offset 映射必然越过副房文件末尾）。
_RECORDING_MAPPING_BOUNDS_EPS = 1.0
# 买枪+交战+结算(+赛事回放) 常见 90–130s；>150s 才视为异常合并/漏切
_VALORANT_MAX_ROUND_DURATION_SEC = 150.0
_MAX_SKIP_SLEEP_TICKS = 5  # 主循环连续跳过 sleep 的防御上限：超过强制 0.5s 节流，防忙循环广播风暴
# MSE 预览 backpressure：单次暂停的最长保留时间（前端正常排空只要 1-2 秒；20s 足以区分
# 「渲染慢但在推进」与「管线卡死」，超时后由推送侧自动恢复，见 _push_mse_segment）。
_MSE_PUSH_PAUSE_MAX_SEC = 20.0
_SCAN_ERROR_BACKOFF_SEC = 30.0  # 持续分析 worker 失败后的重试退避（非收尾）
_REFINE_PREEMPT_BACKLOG_SEC = 60.0  # 审计运行中 backlog 超过该值即允许粗扫抢占审计，防止 coverage 长期停滞
_BCAST_REFINE_KEEP_LAG_SEC = 90.0  # backlog 未超过该值时保留健康的后台审计
_BCAST_REFINE_KEEP_MAX_SEC = 120.0  # 后台审计最长保留时间，防止粗扫无限等待
_BCAST_REFINE_STEP_MAX_SEC = 20.0  # 单个后台审计微步骤的墙钟预算（单步硬上限，不变）
_BCAST_REFINE_STEP_MEDIA_SEC = 18.0  # 单步最多新增审计的媒体时间（滞后时保守步长）
# ------------------------------------------------------------------ 审计吞吐
# 后台审计的吞吐 = (每个扫描周期能做几个微步骤) x (每步覆盖多少媒体) x (每周期可定稿几条)。
# 旧口径三项全是 1 / 18s / 1：一条弱出点候选的窗口 ≈ 60s 回看 + 90s 后视 = 150s，
# 需要 9 个微步骤，而每个扫描周期（赛事档单窗 ~90s 媒体 ≈ 100s+ 墙钟）只推进一步
# => 单条候选要 10-19 分钟才定稿，而回合约 2 分钟出一个：审计容量只有需求的 1/5-1/8，
# 现场表现为切片列表长期停在「待审计/待确认」。
# 下面四项只放宽「一个批次内部」的推进量，**不放宽单步墙钟上限**、不放宽任何判据：
#   * 批次总预算 40s（含单步 20s 硬上限 + 步数硬上限 3）=> 快机上 2-3 步/周期；
#     慢机上实测步耗时 EMA 会让批次自动退化回「1 步」，等于旧行为；
#   * 滞后 <=15s 时步长放大到 30s（窗口步数 9 -> 5），滞后大时仍用保守 18s；
#   * 低滞后窗口允许一个批次多定稿几条（quota 1 -> 2/3），避免「定稿一条就收工」空转。
# 粗扫的保护阀原样保留：backlog > _REFINE_PREEMPT_BACKLOG_SEC(60s) 时仍在步与步之间
# 立即释放槽位（每步开头都会查 refine_abort / cancel_check）。
_BCAST_REFINE_BATCH_MAX_SEC = 40.0  # 单次后台审计批次的墙钟总预算
_BCAST_REFINE_MAX_STEPS = 3  # 单批次微步骤硬上限（防慢机上一批吞掉一个周期）
_BCAST_REFINE_STEP_MEDIA_RELAXED_SEC = 30.0  # 低滞后时的放大步长
_BCAST_REFINE_RELAXED_MEDIA_BACKLOG_SEC = 15.0  # 滞后不超过该值才放大步长
_BCAST_REFINE_MULTI_QUOTA_BACKLOG_SEC = 30.0  # 滞后不超过该值才允许 quota > 1
_BCAST_REFINE_MAX_QUOTA = 3  # 单批次最多定稿条数
_BCAST_REFINE_STEP_EST_SEED_SEC = 12.0  # 尚无实测步耗时的保守估计（只用于决定是否再放一步）
_BCAST_REFINE_STEP_EST_ALPHA = 0.3  # 步耗时 EMA 权重（越大越跟手）
_REFINE_FAIRNESS_COARSE_WINDOWS = 5  # 追赶时每 N 个粗扫窗口至少让一个审计候选运行
# ------------------------------------------------------------------ 直播沿优先（P1-5）
# 总开关：默认开。置 LSC_VALORANT_LIVE_FIRST=0/false/off/no 可退回「只按游标回填」的
# 旧行为（现场 A/B 用；改该 env 需重启后端）。
# 阈值本身在 lsc/analyzer/valorant_plugin.py:LIVE_FIRST_MAX_TAIL_LAG_SEC（240s）。
_LIVE_FIRST_ENV = "LSC_VALORANT_LIVE_FIRST"
_STOP_TAIL_MAX_WINDOWS = 3  # 停止持续分析时的尾部补扫窗口上限（有界停止，避免追直播沿无休止）
# 收尾补扫的有界兜底：coverage/delivery 均已完成、仅剩待审计队列非空时，若连续
# 这么多轮仍无法定稿，说明存在结构性无法收敛的候选（典型：录制文件尾后视窗口
# 不足的 pending_lookahead）。此时强制定稿剩余候选，避免收尾无限补扫 / 界面卡死。
_FINALIZE_TAIL_STALL_MAX_ROUNDS = 5
# 零进展提前收敛：只数轮次无法区分「还在缓慢推进」与「结构性卡死」。指纹
# （待审计队列 / listed 终态 / 账本 / coverage）连续这么多轮完全不变即判定卡死，
# 立刻强制定稿，不必再等满 _FINALIZE_TAIL_STALL_MAX_ROUNDS。
# 现场（2026-09-14 10:36:12–10:36:39）：连跑 5 轮「OCR 0 回合, 7 帧」，约 50s 纯空转。
_FINALIZE_TAIL_STALL_NO_PROGRESS_ROUNDS = 2
_STOP_TAIL_WINDOW_CAP_SEC = 120.0  # 尾部补扫单窗媒体上限（与全局单窗保护一致）；定向瞄准
                                  # 停止时刻 target，不再套用 90s 自适应追赶预算，提速停止收尾
_SCAN_MIN_RETRY_WINDOW_SEC = 5.0  # 超时拆分重试的最小窗口；不得跳过未覆盖内容
class _ScanWindowRetryError(RuntimeError):
    """扫描窗口未读取到有效帧——**预期内**的可重试状态，不是故障。

    与普通异常分开的原因是日志：外层用 ``exc_info=True`` 记异常，而录制 epoch
    切换（换段/重连）时"读不到有效帧"是正常结果，打成完整 traceback 会把
    真正的异常淹掉（2026-09-11 实测）。
    """


_WORKER_MAX_RESTARTS = 3  # worker 崩溃重建上限：超过则终止任务，防止无限重建循环
_deferred_export_jobs: list[dict[str, Any]] = []  # 延后导出队列（先入列，压力缓解后再导出）
# ── 质量优先模式 ─────────────────────────────────────────────────────
# 质量优先（默认开启）下，资源压力不再干预持续分析与导出：不暂停分析、
# 不拉长扫描间隔、不阻塞延后导出冲刷。真实压力仍照常广播供前端展示。
# 背景（2026-08-04 实测）：录制+预览+多路解码使 CPU 频繁 ≥95%，
# critical 压力触发 pause_analysis 与 ×3~×4 间隔倍率，导致分析滞后
# 持续增长到 130s+，切片输出晚于下一回合交手。
_QUALITY_FIRST_NORMAL_PRESSURE: dict[str, Any] = {
    "level": "normal",
    "analysis_interval_multiplier": 1,
    "pause_analysis": False,
    "degrade_analysis": False,
    "analysis_window_sec": 240,
    # 1.0fps：0.5fps（2.0）会漏短促准备/结算横幅，回合迟迟不闭合 → 滞后虽低但不出片
    "ocr_sample_interval": 1.0,
}
def _quality_first_enabled() -> bool:
    """质量优先开关（appSettings.analysis_quality_first，默认 True）。"""
    try:
        settings = load_settings()
        app = settings.get('appSettings', {}) if isinstance(settings, dict) else {}
        return bool(app.get('analysis_quality_first', True))
    except Exception:
        return True
def _analysis_pressure() -> dict[str, Any]:
    """分析/导出决策用的资源压力：质量优先模式下一律返回 normal。"""
    if _quality_first_enabled():
        return dict(_QUALITY_FIRST_NORMAL_PRESSURE)
    return get_resource_pressure()
def _clip_id(room_id: str, start: float, end: float) -> str:
    """生成稳定的切片 ID（前后端同算法独立计算，用于去重）。"""
    return f"{room_id}_{int(round(start * 10))}_{int(round(end * 10))}"
# 导出任务映射：前端 job_id -> 后端 clip_id，用于取消导出时定位 FFmpeg 进程
export_jobs: dict[str, str] = {}
_export_jobs_lock = threading.Lock()
_export_job_states: dict[str, dict[str, Any]] = {}
_MAX_EXPORT_JOB_STATES = 512
# 粗扫 asyncio 入口的并发上限；审计入口使用独立的 _refine_semaphore。
# DirectML 的 ONNX 上下文仍通过线程资源串行化，但审计只在一个候选步骤内
# 持有它，避免一整个 audit batch 长时间占用资源。
_analysis_semaphore = asyncio.Semaphore(1)
# 后台边界审计专用 asyncio 信号量（A-05）：审计与粗扫不再共享同一把
# asyncio 信号量。粗扫 kick 时通过 refine_abort 抢占审计，审计经
# cancel_check 数秒内退出并释放线程信号量；粗扫不再被整批审计阻塞数分钟，
# 覆盖游标持续推进。线程信号量仍全局唯一，保证 OCR/DirectML 不并发。
_refine_semaphore = asyncio.Semaphore(1)
# asyncio 信号量只覆盖持续分析事件循环；单次分析运行在 executor 线程中，
# 需要同一把线程信号量才能避免它绕过持续分析直接并发访问 OCR/DirectML。
_analysis_thread_semaphore = threading.Semaphore(1)
# Resource classes are explicit even on runtimes where ONNX/DirectML must stay
# serialized. The refine path acquires these only for one candidate step; it
# never holds them for the entire audit queue.
_ffmpeg_capture_semaphore = threading.Semaphore(1)
# One ONNX/DirectML context stays serialized across both paths: the audit wrapper
# below deliberately reuses the single slot above rather than taking its own, so a
# one-shot analysis can never infer alongside continuous analysis. Named distinctly
# at the acquire site, never aliased — two names for one slot read as two budgets.
# 全局导出队列的取消集合：与 export_handlers 共享同一个 set 对象（由 register 传入），
# 排队中的任务也能被取消。批量进度计数器/状态表**不**在这里持有 ——
# 它们 2026-09-18 已随导出簇搬家统一到 `export_handlers`（此前两个模块各一份，
# 而活的那份丢了 `_export_batch_id` 的赋值，见债务报告 §11.18）。
_export_cancelled_jobs: set[str] = set()  # 已取消的 job_id 集合（含排队中）
# MSE streamer instances keyed by room_id
_mse_streamers: dict[str, Any] = {}
# 保护 _mse_streamers 的锁：asyncio 线程与 run_in_executor 线程池均会并发访问
_mse_streamers_lock = threading.Lock()
def _preview_stream_registry() -> PreviewStreamRegistry:
    return PreviewStreamRegistry(backing=_mse_streamers, lock=_mse_streamers_lock)
_shared_ingests = get_shared_ingest_registry()
def _ingest_diagnostics() -> dict[str, int]:
    try:
        stats = _shared_ingests.snapshot_counts()
    except Exception as exc:
        _log.debug("shared ingest diagnostics failed: %s", exc)
        stats = {
            "shared_ingests": 0,
            "recording_sinks": 0,
            "preview_subscribers": 0,
            "preview_dropped_bytes": 0,
            "preview_dropped_batches": 0,
        }
    stats["legacy_mse_streamers"] = _preview_stream_registry().active_count()
    return stats
def _system_stats_extra(bridge: Any = None) -> dict[str, Any]:
    """§7.4 / P2-2 的统一诊断载荷：**唯一**构造点。

    `low_tick` 周期广播和 `get_system_stats` 按需查询都要带同一组扩展字段。
    两处各写一份 dict 的话，字段会分叉（历史上 `platform_degradation` 就只
    进了按需那条，顶栏周期刷新里看不到），所以这里收成一个函数。
    """
    extra: dict[str, Any] = {
        # 顶栏"系统负载"里可直接看到存活 FFmpeg 分类计数、在途派生数、被闸
        # 拒绝/放行累计次数 —— 预览冻结事故复盘时这就是证据链。
        **_ingest_diagnostics(),
        'ffmpeg_budget': budget_snapshot(),
        # 平台层降级聚合：parser_stale / 虎牙 SDK 回退 / Cookie 失效计数。
        # 各类在适配器侧已单独打过日志，这里给"哪个平台哪一类一共几次"，
        # 用于判断是偶发还是平台改版。
        'platform_degradation': degradation_snapshot(),
    }
    # 广播通道自检：序列号水位、队列深度、主动丢弃计数、唤醒失败计数。
    # 「前端说它没收到消息」时，这里是唯一能分辨"后端没发 / 队列丢了 / 没唤醒"的证据。
    health = getattr(bridge, 'broadcast_health', None)
    if callable(health):
        try:
            extra['broadcast'] = health()
        except Exception as exc:  # noqa: BLE001 — 诊断字段不得影响 stats 主链路
            _log.debug("broadcast_health unavailable: %s", exc)
    return extra
def _stop_idle_shared_ingest(room_id: str, reason: str) -> bool:
    if room_id in _recording_starting:
        return False
    try:
        ingest = _shared_ingests.get(room_id)
    except Exception as exc:
        _log.debug("shared ingest lookup failed during cleanup room_id=%s: %s", room_id, exc)
        return False
    if ingest is None:
        return False
    if getattr(ingest, "recording_active", False):
        return False
    if getattr(ingest, "_recording_process", None) is not None:
        return False
    try:
        supervisor = getattr(_shared_ingests, "get_supervisor_if_exists", None)
        current = supervisor(room_id) if callable(supervisor) else None
        if current is not None and bool(getattr(current, "recording_requested", False)):
            return False
    except Exception as exc:
        _log.debug("shared ingest supervisor lookup failed during cleanup room_id=%s: %s", room_id, exc)
    if getattr(ingest, "preview_subscribers", 0) > 0:
        return False
    try:
        _shared_ingests.stop_room(room_id, reason=reason)
        return True
    except Exception as exc:
        _log.warning("shared ingest cleanup failed room_id=%s: %s", room_id, exc)
        return False
def _even_preview_dimension(value: int | float) -> int:
    """将预览输出尺寸向下取偶数，满足 FFmpeg/YUV 编码约束。"""
    try:
        dimension = max(0, int(value))
    except (TypeError, ValueError):
        return 0
    return dimension - (dimension % 2)
def _compute_preview_quality_params(data: dict | None = None) -> dict[str, Any]:
    """从 settings 和消息数据计算预览画质参数，含压力感知降级。
    降级策略：
    - 3 路以上新建/重建的非放大预览上限 854×480@20fps
    - 4 路或 pressure 时 640×360@15fps
    - critical 时拒绝新增高成本任务（调用方应检查 pressure_reject）
    """
    settings = load_settings()
    preview_quality = (data or {}).get('preview_quality') or settings.get('preview_quality', '高清')
    preset = _get_preview_quality_preset(preview_quality)
    use_nvenc = _check_nvenc()
    preset_width = preset['width']
    preset_height = preset['height']
    width = preset_width
    height = preset_height
    target_fps = 0  # 0 表示保持原画帧率
    active_mse_count = _preview_stream_registry().active_count()
    # 压力感知降级
    pressure = get_resource_pressure()
    pressure_level = pressure.get('level', 'normal')
    # 默认不限制（使用 preset 原始分辨率）
    max_w, max_h = 0, 0
    degraded = False
    reason = ''
    incoming_count = active_mse_count + 1
    if pressure_level == 'critical' or active_mse_count >= 4:
        max_w, max_h, target_fps = 640, 360, 15
        reason = '系统资源紧张' if pressure_level == 'critical' else f'多路预览（{incoming_count}路）'
    elif pressure_level == 'pressure' or active_mse_count >= 3:
        max_w, max_h, target_fps = 854, 480, 20
        reason = '系统资源压力较高' if pressure_level == 'pressure' else f'多路预览（{incoming_count}路）'
    # 仅在设置了限制时才降分辨率
    if max_w > 0 and max_h > 0:
        if width == 0 or height == 0:
            width, height = max_w, max_h
            degraded = True
        elif width > max_w or height > max_h:
            ratio = min(max_w / width, max_h / height)
            width = int(width * ratio)
            height = int(height * ratio)
            degraded = True
        if target_fps > 0:
            degraded = True
        if degraded and not reason:
            reason = f'多路预览（{incoming_count}路）'
    width = _even_preview_dimension(width)
    height = _even_preview_dimension(height)
    video_bitrate = preset['nvenc_bitrate'] if use_nvenc else preset['x264_bitrate']
    crf_value = preset['x264_crf']
    return {
        'width': width,
        'height': height,
        'use_nvenc': use_nvenc,
        'video_bitrate': video_bitrate,
        'crf_value': crf_value,
        'fps': target_fps,
        'pressure_level': pressure_level,
        'pressure_reject': pressure_level == 'critical',
        'degraded': degraded,
        'reason': reason,
        'requested_width': preset_width,
        'requested_height': preset_height,
    }
def _preview_quality_response_fields(params: dict[str, Any]) -> dict[str, Any]:
    """Extract preview quality metadata for enable_preview responses."""
    fields: dict[str, Any] = {
        'width': int(params.get('width') or 0),
        'height': int(params.get('height') or 0),
        'fps': int(params.get('fps') or 0),
        'degraded': bool(params.get('degraded')),
    }
    reason = str(params.get('reason') or '').strip()
    if reason:
        fields['reason'] = reason
    return fields
def _mse_preview_success_response(
    room_id: str,
    data: dict | None,
    *,
    note: str,
) -> dict[str, Any]:
    """Build enable_preview success payload with actual preview quality metadata."""
    preview_params = _compute_preview_quality_params(data)
    response: dict[str, Any] = {
        'success': True,
        'room_id': room_id,
        'note': note,
    }
    response.update(_preview_quality_response_fields(preview_params))
    return response
def _configure_shared_preview_quality(shared_ingest, data: dict | None = None) -> None:
    """Compute preview quality params and configure them on the shared ingest."""
    params = _compute_preview_quality_params(data)
    # 过滤掉 configure_preview 不接受的参数
    valid_keys = {'width', 'height', 'use_nvenc', 'video_bitrate', 'crf_value', 'fps'}
    filtered = {k: v for k, v in params.items() if k in valid_keys}
    shared_ingest.configure_preview(**filtered)
def _bind_shared_ingest_lease(mgr, room_id: str, ingest) -> None:
    bind = getattr(ingest, "bind_lease", None)
    if ingest is None or not callable(bind):
        return
    lease = getattr(mgr, "_stream_leases", {}).get(room_id)
    lease_manager = getattr(mgr, "_lease_managers", {}).get(room_id)
    if lease is None or lease_manager is None:
        return
    bind(lease_manager, getattr(lease, "lease_id", ""))
def _shared_preview_reconnect_ready(result: object, ingest: object | None) -> bool:
    """Reconnect is ready only when upstream is live AND the preview sink is
    actually producing media.
    「进程拉起 + 上游存活」曾被视为就绪，导致预览 sink 零产出（TS 丢包洞/
    时间戳断裂）时陷入「重启→停滞→再重启」死循环（2026-09-01 斗鱼/抖音/
    B站三房实测）；就绪必须以 init+media 实际产出为准。
    """
    if not isinstance(result, dict) or not result.get("success") or ingest is None:
        return False
    checker = getattr(ingest, "upstream_is_live", None)
    if callable(checker) and not bool(checker()):
        return False
    media_ready = getattr(ingest, "preview_media_ready", None)
    if media_ready is not None:
        return bool(media_ready)
    return getattr(ingest, "process_id", None) is not None
# 正在启动 MSE 的 room_id 集合，防止启动过程中重复请求
_mse_starting: set[str] = set()
_mse_starting_lock = threading.Lock()
# 已广播 preview_phase=streaming 的房间（首个 init 段到达后置位）。
# 启动/重连成功时 discard，让新 streamer 的 init 触发一次 streaming 广播。
_mse_live_phase: set[str] = set()
# MSE 预览自动重连状态: {room_id: {"attempts": int}}
_mse_reconnect_state: dict[str, dict[str, Any]] = {}
_MSE_MAX_RECONNECT = 3
_MSE_RECONNECT_BASE_DELAY = 2.0
_MSE_RECONNECT_MAX_DELAY = 30.0
DURABLE_SUCCESS_SEC = 30.0
def _reconnect_attempts_after_event(
    state: dict | None,
    *,
    event: str,
    durable_sec: float = DURABLE_SUCCESS_SEC,
    now: float,
) -> dict:
    """Update MSE reconnect budget. event: accepted | media_ready | durable | exit | user_stop."""
    next_state = dict(state or {})
    next_state.setdefault("attempts", 0)
    if event in {"accepted", "media_ready"}:
        if event == "media_ready":
            next_state["media_ready_at"] = now
        next_state.pop("durable", None)
        return next_state
    if event == "durable":
        ready_at = float(next_state.get("media_ready_at") or 0.0)
        if ready_at and (now - ready_at) >= durable_sec:
            next_state["attempts"] = 0
            next_state["durable"] = True
        return next_state
    if event == "exit":
        if not next_state.get("durable"):
            next_state["attempts"] = int(next_state.get("attempts") or 0) + 1
        return next_state
    if event == "user_stop":
        return {}
    return next_state
def _begin_mse_reconnect(prev_state: dict | None) -> dict:
    """Keep the retry budget unless the previous session already went durable."""
    if prev_state and not prev_state.get("durable"):
        next_state = dict(prev_state)
        next_state["running"] = True
        return next_state
    return {"attempts": 0, "running": True}
def _note_mse_reconnect_event(room_id: str, event: str, *, now: float | None = None) -> dict:
    stamp = time.monotonic() if now is None else now
    state = _reconnect_attempts_after_event(
        _mse_reconnect_state.get(room_id),
        event=event,
        now=stamp,
    )
    if event in {"accepted", "media_ready"}:
        state["running"] = False
    if event == "user_stop" or not state:
        _mse_reconnect_state.pop(room_id, None)
        return {}
    _mse_reconnect_state[room_id] = state
    return state
async def _watch_mse_reconnect_durable(
    room_id: str,
    *,
    ready_at: float,
    broadcast,
    durable_sec: float = DURABLE_SUCCESS_SEC,
) -> None:
    await asyncio.sleep(max(0.0, float(durable_sec)))
    state = _mse_reconnect_state.get(room_id) or {}
    if state.get("running"):
        return
    if float(state.get("media_ready_at") or 0.0) != float(ready_at):
        return
    updated = _reconnect_attempts_after_event(
        state,
        event="durable",
        now=time.monotonic(),
        durable_sec=durable_sec,
    )
    if not updated.get("durable"):
        return
    _mse_reconnect_state.pop(room_id, None)
    try:
        await broadcast()
    except Exception as exc:
        _log.debug("mse durable reconnect broadcast failed room=%s: %s", room_id, exc)
def _is_stream_info_offline(info) -> bool:
    if info is None:
        return False
    return not info.is_live or _is_stream_offline_error(info.error or '')
def _mse_offline_error_message(raw: str = '') -> str:
    if raw:
        friendly = humanize_error(raw)
        if friendly:
            return friendly
    return '主播已下线'
def _probe_stream_offline(mgr: RoomOrchestrator, room_id: str) -> tuple[bool, str]:
    """确认直播间已下播，必要时强制解析。返回 (is_offline, friendly_message)。"""
    room = mgr.get_room(room_id)
    if room is None:
        return False, ''
    if _is_stream_offline_error(room.last_error or ''):
        return True, _mse_offline_error_message(room.last_error)
    if _is_stream_info_offline(room.stream_info):
        raw = (room.stream_info.error if room.stream_info else '') or room.last_error or ''
        return True, _mse_offline_error_message(raw)
    try:
        platform = str(
            getattr(room, "platform", "")
            or getattr(room, "platform_name", "")
            or detect_platform(room.room_url)
            or ""
        )
        cfg = load_config()
        use_v2 = all(
            is_platform_pipeline_component_enabled(component, platform, cfg)
            for component in (
                "unified_resolver_v2",
                "media_probe_v2",
                "stream_lease_v2",
            )
        )
        if use_v2:
            from lsc.platforms.models import ResolveRequest
            from lsc.platforms.resolver import resolve_stream_v2
            result = resolve_stream_v2(
                ResolveRequest(
                    source_url=room.room_url,
                    force_refresh=True,
                    request_id=f"offline-probe:{room_id}",
                    network_context=dict(getattr(room, "network_context", {}) or {}),
                )
            )
            error = getattr(result, "error", None)
            if str(getattr(result, "live_status", "") or "").upper() == "OFFLINE":
                return True, _mse_offline_error_message(
                    getattr(error, "user_message", "") if error else ""
                )
            if error is not None and str(getattr(error, "category", "")) == "OFFLINE":
                return True, _mse_offline_error_message(
                    getattr(error, "user_message", "") or ""
                )
            return False, ""
        from lsc.platforms.registry import parse_stream
        info = parse_stream(room.room_url, force_refresh=True)
    except Exception as exc:
        _log.debug("offline probe parse failed for %s: %s", room_id, exc)
        return False, ''
    if _is_stream_info_offline(info):
        return True, _mse_offline_error_message(info.error or '')
    return False, ''
def _mse_pause_should_auto_resume(
    now: float,
    paused_at: float | None,
    *,
    max_pause_sec: float = _MSE_PUSH_PAUSE_MAX_SEC,
) -> bool:
    """暂停是否已超时、必须由推送侧自动恢复（前端的 resume 可能永远不来）。

    纯函数便于单测：读不出暂停时刻（旧状态/被清过）时返回 False，
    由调用方按「没有时刻就是刚暂停」处理。
    """
    if paused_at is None:
        return False
    try:
        elapsed = float(now) - float(paused_at)
        limit = max(0.0, float(max_pause_sec))
    except (TypeError, ValueError):
        return False
    return elapsed >= limit


def _mse_pause_snapshot(room_id: str) -> tuple[bool, float | None, int]:
    """(是否暂停, 暂停时刻, 暂停期间被丢弃的分段数)。"""
    with _mse_push_paused_lock:
        return (
            room_id in _mse_push_paused,
            _mse_push_paused_at.get(room_id),
            int(_mse_push_dropped.get(room_id) or 0),
        )


def _clear_mse_push_paused(room_id: str) -> None:
    """清除 backpressure 暂停标记（预览停止 / 自动恢复时调用）。"""
    with _mse_push_paused_lock:
        _mse_push_paused.discard(room_id)
        _mse_push_paused_at.pop(room_id, None)
        _mse_push_dropped.pop(room_id, None)
def _stop_live_preview_streamer(room_id: str) -> None:
    """停止房间的直播 CDN / 共享进样预览 sink（下播后降级为本地文件回看时调用）。"""
    old = _preview_stream_registry().pop(room_id)
    if old is not None:
        try:
            old.stop()
        except Exception as exc:
            _log.debug("停止直播预览 streamer 失败: %s", exc)
    try:
        ingest = _shared_ingests.get(room_id)
        if ingest is not None:
            stop_preview = getattr(ingest, "stop_preview_sink", None)
            if callable(stop_preview):
                try:
                    stop_preview()
                except Exception as exc:
                    _log.debug("stop_preview_sink 失败: %s", exc)
    except Exception as exc:
        _log.debug("shared ingest preview stop lookup failed: %s", exc)
    _clear_mse_push_paused(room_id)
    _stop_idle_shared_ingest(room_id, reason="live preview stopped")
async def _degrade_preview_offline(
    srv,
    mgr: RoomOrchestrator,
    bridge,
    room_id: str,
    loop,
    *,
    offline_message: str = "",
    stop_recording_if_active: bool = True,
) -> bool:
    """主播下播：停直播预览 sink 并把房间标记为 degraded，**不启动任何文件流**。

    方案 A（2026-09-11）：回看不再经后端流通道（原文件回看流 helper 已整条删除）。
    前端看到 preview_mode == 'degraded' 且有 record_output_path 时改走本地文件回看，
    因此后端只需：停（可选）录制 → 停直播预览 sink → 标注降级并广播 rooms_updated /
    preview_phase。preview_enabled 保持旧语义：仍有可回看的录制文件时保持 True
    （预览卡继续挂着，由前端切到本地文件回看），完全没有可用录制文件时置 False。
    """
    def _read_room_state():
        room = mgr.get_room(room_id)
        if room is None:
            return None
        return {
            "preview_enabled": bool(room.preview_enabled),
            "is_recording": bool(room.is_recording),
        }
    try:
        state = await loop.run_in_executor(
            _bridge_executor, lambda: bridge.manager.call(_read_room_state)
        )
    except Exception as exc:
        _log.error("offline degraded state read failed: %s", exc)
        return False
    if state is None:
        return False
    if not state["preview_enabled"]:
        _log.debug("offline degraded skipped (preview disabled): room_id=%s", room_id)
        return False
    if stop_recording_if_active and state["is_recording"]:
        def _stop_recording():
            mgr.stop_recording_async(room_id)
            return True
        try:
            await loop.run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_stop_recording, timeout=10.0)
            )
        except Exception as exc:
            _log.warning("offline degraded stop recording failed: %s", exc)
        await asyncio.sleep(0.5)
    # 直播源已死：停掉直播预览 sink，避免残留进程反复重连（旧实现是「为文件回看让路」）。
    def _stop_live():
        _stop_live_preview_streamer(room_id)
        return True
    try:
        await loop.run_in_executor(_bridge_executor, lambda: bridge.manager.call(_stop_live))
    except Exception as exc:
        _log.debug("offline degraded live preview stop failed: %s", exc)
    _mse_reconnect_state.pop(room_id, None)
    _mse_live_phase.discard(room_id)
    _clear_mse_push_paused(room_id)
    def _validate_recording_path():
        from lsc.recorder.capture import validate_recording
        room = mgr.get_room(room_id)
        if room is None:
            return False, "", "房间不存在"
        path = room.record_output_path or ""
        valid, err = validate_recording(path)
        return valid, path, err
    try:
        valid, path, validation_err = await loop.run_in_executor(
            _recording_executor, lambda: bridge.manager.call(_validate_recording_path)
        )
    except Exception as exc:
        _log.error("offline degraded validate failed: %s", exc)
        valid, path, validation_err = False, "", str(exc)
    friendly = offline_message or "主播已下线"
    if not valid or not path:
        detail = validation_err or "没有可回看的录制文件"
        friendly = f"{friendly}（{detail}）"
    def _mark_degraded():
        room = mgr.get_room(room_id)
        if room is None:
            return True
        room.preview_mode = "degraded"
        room.preview_error = friendly
        # 有可回看的录制文件 → 保持 preview_enabled，前端据此切本地文件回看；
        # 没有 → 置 False（旧「录制文件无效」分支的语义）。
        room.preview_enabled = bool(valid and path)
        if not (valid and path):
            _clear_preview_clock(room)
        if offline_message:
            room.last_error = offline_message
        return True
    try:
        await loop.run_in_executor(
            _bridge_executor, lambda: bridge.manager.call(_mark_degraded)
        )
    except Exception as exc:
        _log.error("offline degraded state update failed: %s", exc)
        return False
    bridge.queue_broadcast({
        "type": "rooms_updated",
        "data": _pre_redacted_rooms_updated(mgr),
    })
    await srv.broadcast("preview_phase", {"room_id": room_id, "phase": "idle"})
    _log.info(
        "房间已降级为本地文件回看（不启动文件流）: room_id=%s, path=%s, error=%s",
        room_id, path, friendly,
    )
    return True
def _invalidate_room_timeline(room_id: str, reason: str = "") -> None:
    """若房间绑定了活动 TimelineContext，则使其失效（不删除 ClipSnapshot）。"""
    svc = get_timeline_service()
    ctx = svc.get_active_timeline_for_room(room_id)
    if ctx is None:
        return
    svc.invalidate_timeline(ctx.timeline_id, reason or f"room_lifecycle:{room_id}")
def _clear_preview_clock(room: Any) -> None:
    """清除房间当前直播预览时钟映射。"""
    clear_preview_clock = getattr(room, "clear_preview_clock", None)
    if callable(clear_preview_clock):
        clear_preview_clock()
def _set_preview_epoch(room: Any, epoch_id: str) -> None:
    """切换预览 epoch，并同步清除旧录制轴→预览轴映射。"""
    room.preview_epoch_id = epoch_id
    _clear_preview_clock(room)
    # RISK-017（后端侧）：epoch 轮换（预览重启 / 重连换代）必须同步清掉上一条
    # 流遗留的 MSE backpressure 暂停，否则旧 pause 会把新流的 media 段静默丢掉
    # （最多 20s：旧流只发 init、新流永远等不到 resume）。本函数是全部 5 处
    # preview_epoch_id 轮换的唯一收口，清一次即可覆盖。线程安全：
    # _clear_mse_push_paused 自带锁，可从编排线程调用。
    _clear_mse_push_paused(str(getattr(room, 'room_id', '') or ''))
# 专用线程池：录制操作（HTTP 刷新 + FFmpeg 启动）可阻塞 30s+，独立线程池避免饿死快操作
_recording_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix='rec')
# 快操作线程池：disconnect/mute/seek 等 orchestrator.call 操作，预期 <1s 完成
_bridge_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix='bridge')
# AI 分析专用线程池：CPU/GPU 密集型，独立线程池避免与录制/导出竞争
_ai_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='ai')
# FFprobe 探针专用线程池：-probesize 5M + -analyzeduration 2M 可阻塞 10s+，
# 独立线程池避免阻塞 bridge 快操作（disconnect/mute/seek）和录制操作（#20）
_probe_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='probe')
# 录制文件修复专用线程池：repair_recording 内部是同步 subprocess 调用、超时上限 600s。
# 放在 rec 池里时一次修复可占用 6 槽之一长达 10 分钟，多路修复叠加就能把录制启动饿死；
# 独立 1 槽既保证串行（修复本身不该并发抢磁盘），又把故障域与录制启动彻底分开。
_repair_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='repair')
# 录制并发限流：最多同时启动 2 路录制，避免 6 路同时 HTTP 刷新 + FFmpeg 启动耗尽线程和 CPU
_recording_semaphore = asyncio.Semaphore(2)
# 正在提交录制启动的 room_id 集合，防止同一房间重复提交
_recording_starting: set[str] = set()
# 等待录制并发槽位的 room_id 队列（Semaphore 已满时）
_recording_wait_queue: list[str] = []
def shutdown_room_handlers(timeout_sec: float = 10.0) -> dict[str, int]:
    """Stop handler-owned background work before backend process exit."""
    stats = {
        "continuous_tasks_cancelled": 0,
        "mse_streamers_stopped": 0,
        "shared_ingests_stopped": 0,
        "executors_shutdown": 0,
    }
    with _analysis_jobs_lock:
        for room_id, state in list(_continuous_tasks.items()):
            state["cancelled"] = True
            task = state.get("task")
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception as exc:
                    _log.debug("cancel continuous task failed room_id=%s: %s", room_id, exc)
            stats["continuous_tasks_cancelled"] += 1
        _continuous_tasks.clear()
        _analysis_jobs.clear()
    with _mse_starting_lock:
        _mse_starting.clear()
    _mse_reconnect_state.clear()
    _mse_live_phase.clear()
    _recording_starting.clear()
    _recording_wait_queue.clear()
    with _export_jobs_lock:
        export_jobs.clear()
    streamers = _preview_stream_registry().clear_items()
    for room_id, streamer in streamers:
        stop = getattr(streamer, "stop", None)
        if callable(stop):
            try:
                stop()
                stats["mse_streamers_stopped"] += 1
            except Exception as exc:
                _log.warning("stop MSE streamer failed room_id=%s: %s", room_id, exc)
    stop_all_shared = getattr(_shared_ingests, "stop_all", None)
    if callable(stop_all_shared):
        try:
            stats["shared_ingests_stopped"] = int(stop_all_shared(reason="handler shutdown") or 0)
        except Exception as exc:
            _log.warning("stop shared ingests failed during shutdown: %s", exc)
    for name, executor in (
        ("recording", _recording_executor),
        ("bridge", _bridge_executor),
        ("ai", _ai_executor),
        ("probe", _probe_executor),
        ("repair", _repair_executor),
    ):
        shutdown = getattr(executor, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown(wait=False, cancel_futures=True)
                stats["executors_shutdown"] += 1
            except TypeError:
                shutdown(wait=False)
                stats["executors_shutdown"] += 1
            except Exception as exc:
                _log.warning("shutdown %s executor failed: %s", name, exc)
    _log.info("room handlers shutdown complete timeout_sec=%.1f stats=%s", timeout_sec, stats)
    return stats
def _wait_for_recording_file(room, timeout_sec: float = 8.0) -> bool:
    """等待录制文件物理创建（FFmpeg 启动延迟）。
    录制启动后 record_output_path 会立即设置，但 FFmpeg 子进程需要
    2-5 秒才真正创建文件。此函数在超时内轮询等待文件出现。
    若录制进程已退出但文件仍未出现，立即返回 False 避免无效等待。
    """
    manifest_path = getattr(room, "record_manifest_path", "") or ""
    path = getattr(room, "record_output_path", "") or ""
    def _asset_ready() -> bool:
        if manifest_path and os.path.isfile(manifest_path):
            try:
                from lsc.recorder.assets import RecordingAsset
                return bool(RecordingAsset.recover(manifest_path).segment_paths())
            except (OSError, ValueError, RuntimeError):
                return False
        return bool(path and os.path.isfile(path))
    if _asset_ready():
        return True
    if not path and not manifest_path:
        return False
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if not getattr(room, "is_recording", False):
            _log.warning("等待录制文件时录制已停止: room=%s", getattr(room, "room_id", "?"))
            return _asset_ready()
        room_refreshed = getattr(room, "record_output_path", "")
        if room_refreshed and os.path.isfile(room_refreshed) or _asset_ready():
            return True
    return False
def _shared_ingest_v2_enabled(manager: RoomOrchestrator, room_id: str) -> bool:
    """Enable the shared supervisor path even when the legacy global switch is off."""
    try:
        cfg = load_config()
        room = manager.get_room(room_id)
        platform = ""
        if room is not None:
            platform = str(
                getattr(room, "platform", "")
                or getattr(room, "platform_name", "")
                or detect_platform(str(getattr(room, "room_url", "") or ""))
                or ""
            )
        if is_platform_v2_hard_blocked(platform):
            _log.info(
                "platform V2 hard-blocked, using legacy ingest platform=%s room=%s",
                platform,
                room_id,
            )
            return False
        if bool(getattr(cfg, "shared_ingest_enabled", False)):
            return True
        if room is None:
            return False
        return is_platform_pipeline_component_enabled(
            "ingest_supervisor_v2",
            platform,
            cfg,
        )
    except Exception as exc:
        _log.debug("shared ingest V2 gate lookup failed room=%s: %s", room_id, redact_text(exc))
        return False
def _validate_synced_analysis_targets(
    manager,
    main_room_id,
    target_room_ids,
    wait_for_file: bool = False,
) -> tuple[bool, str, Any | None, list[Any]]:
    main_room = manager.get_room(main_room_id)
    if main_room is None:
        return False, "主房间不存在", None, []
    def _has_recording_asset(room: Any) -> bool:
        manifest_path = getattr(room, "record_manifest_path", "") or ""
        if manifest_path and os.path.isfile(manifest_path):
            try:
                from lsc.recorder.assets import RecordingAsset
                return bool(RecordingAsset.recover(manifest_path).segment_paths())
            except (OSError, ValueError, RuntimeError):
                return False
        record_path = getattr(room, "record_output_path", "") or ""
        return bool(record_path and os.path.isfile(record_path))
    if not _has_recording_asset(main_room) and (
        not wait_for_file or not _wait_for_recording_file(main_room)
    ):
        return False, "主房间录制文件不存在", None, []
    seen: set[str] = set()
    unique_target_ids: list[str] = []
    if main_room_id:
        seen.add(main_room_id)
        unique_target_ids.append(main_room_id)
    for room_id in target_room_ids or []:
        if not room_id or room_id in seen:
            continue
        seen.add(room_id)
        unique_target_ids.append(room_id)
    multi_room = len(unique_target_ids) > 1
    main_group = getattr(main_room, "align_group_id", "") or ""
    if multi_room and not main_group:
        return False, "主房间未对齐，请先一键对齐", None, []
    target_rooms: list[Any] = []
    for room_id in unique_target_ids:
        room = manager.get_room(room_id)
        if room is None:
            return False, f"目标房间不存在: {room_id}", None, []
        if not _has_recording_asset(room) and (
            not wait_for_file or not _wait_for_recording_file(room)
        ):
            return False, f"目标房间录制文件不存在: {room_id}", None, []
        if multi_room and (getattr(room, "align_group_id", "") or "") != main_group:
            return False, f"房间 {room_id} 与主房间不在同一对齐组，请重新一键对齐", None, []
        target_rooms.append(room)
    return True, "", main_room, target_rooms
def _recording_media_start(room: Any) -> float:
    """返回录制文件时间轴真正的媒体起点，旧会话回退到进程启动时间。"""
    return float(
        getattr(room, "recording_media_start_mono", None)
        or getattr(room, "recording_start_mono", 0.0)
        or 0.0
    )
def _map_highlight_to_room(highlight, main_room, target_room) -> dict[str, Any]:
    source_start = float(highlight.get("start", 0) or 0)
    source_end = float(highlight.get("end", 0) or 0)
    main_rec = _recording_media_start(main_room)
    target_rec = _recording_media_start(target_room)
    delta = (main_rec - target_rec) + (
        float(getattr(main_room, "content_offset", 0.0) or 0.0)
        - float(getattr(target_room, "content_offset", 0.0) or 0.0)
    )
    mapped = dict(highlight)
    mapped.update({
        "start": max(0.0, source_start + delta),
        "end": max(0.0, source_end + delta),
        "room_id": getattr(target_room, "room_id", ""),
        "source_room_id": getattr(main_room, "room_id", ""),
        "source_start": source_start,
        "source_end": source_end,
        "offset_delta": delta,
    })
    return mapped
def _map_highlights_by_room(highlights, main_room, target_rooms) -> dict[str, list[dict[str, Any]]]:
    mapped_by_room: dict[str, list[dict[str, Any]]] = {
        getattr(room, "room_id", ""): [] for room in target_rooms
    }
    for highlight in highlights:
        source_start = float(highlight.get("start", 0) or 0)
        source_end = float(highlight.get("end", 0) or 0)
        if source_start >= source_end:
            continue
        for room in target_rooms:
            room_id = getattr(room, "room_id", "")
            mapped = _map_highlight_to_room(highlight, main_room, room)
            if float(mapped.get("start", 0) or 0) < float(mapped.get("end", 0) or 0):
                mapped_by_room[room_id].append(mapped)
    return mapped_by_room
def _new_rounds(
    prev: list[dict[str, Any]],
    current: list[dict[str, Any]],
    overlap_tol: float = 5.0,
) -> list[dict[str, Any]]:
    """全量重扫下的回合级去重：返回 current 中与 prev 无时间重叠的全新回合。
    持续分析每轮 detect_valorant_rounds 全量重扫产出从头到当前的完整回合集，
    大部分回合与上一轮重复（边界可能微调）。本函数按时间区间重叠判定：current
    中某回合若与 prev 任一回合有实质重叠（重叠 > overlap_tol 秒），视为已存在，
    否则视为新回合。仅用于前端"新增 N 个高光"增量提示，不影响累计集本身。
    """
    if not prev:
        return list(current)
    fresh: list[dict[str, Any]] = []
    for cur in current:
        cs, ce = cur.get('start', 0.0), cur.get('end', 0.0)
        overlaps = False
        for p in prev:
            ps, pe = p.get('start', 0.0), p.get('end', 0.0)
            inter = min(ce, pe) - max(cs, ps)
            if inter > overlap_tol:
                # A pending round may receive a confirmed OCR end on a later
                # trailing scan; let that update become a new export candidate.
                if (
                    not _is_auto_exportable_valorant_round(p)
                    and _is_auto_exportable_valorant_round(cur)
                ):
                    if p.get("round_key") and not cur.get("round_key"):
                        cur = dict(cur)
                        cur["round_key"] = p["round_key"]
                    continue
                overlaps = True
                break
        if not overlaps:
            fresh.append(cur)
    return fresh
def _drop_open_tail_rounds(
    rounds: list[dict[str, Any]],
    current_dur: float,
    tail_margin: float = 5.0,
) -> list[dict[str, Any]]:
    """持续分析只发布已闭合回合：过滤仍贴着录制尾部的未闭合回合。
    - end >= current_dur - 3s：尾部数据不完整，直接丢弃
    - end >= current_dur - 20s：回合可能仍在进行中，标记为 phase="pending" 保留
    - 明确闭合（end_by 在 _OCR_VALID_END_BY 或赛事审计出点 broadcast_exclusion）
      的回合按 tip 距离保留：结算帧本来就贴近扫描尖端，误删会导致「有交战
      内容但 0 回合」；赛事审计通过的回合边界已由视觉模型确认，同样不得丢弃。
    """
    if not rounds:
        return []
    cleaned = list(rounds)
    last = cleaned[-1]
    try:
        end = float(last.get("end", 0.0))
    except (TypeError, ValueError):
        end = 0.0
    if last.get("tail_by") == "open_tail":
        last["phase"] = "pending"
        return cleaned
    end_by = str(last.get("end_by", "") or "")
    if end_by in _OCR_VALID_END_BY or end_by in _BROADCAST_VALID_END_BY:
        return cleaned
    if end >= current_dur - tail_margin:
        return cleaned[:-1]
    pending_margin = 20.0
    if end >= current_dur - pending_margin:
        last["phase"] = "pending"
    return cleaned
def _valorant_vision_shadow_enabled() -> bool:
    """Pre-cutover shadow: run OCR detection but skip clip_queued / listing."""
    return os.environ.get("LSC_VALORANT_VISION_SHADOW", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
def _is_ocr_round(round_data: dict[str, Any]) -> bool:
    """可入列候选：纯 OCR 路径产出，或收尾缺口补扫合成（来源标记可辨）。"""
    return round_data.get("boundary_source") in _LISTABLE_BOUNDARY_SOURCES
def _set_boundary_quality(round_data: dict[str, Any]) -> str:
    """Attach an explicit physical-boundary quality separate from confirmation."""
    # 任务 A5：消费 OCR 的回放段。这里是**最终 end + replay_segments 唯一共存**的位置
    # （检测阶段产出回放段，视觉审计随后还会再裁一次 end），故在此做"终点不得伸进
    # 赛后回放块"的收口；取审计（像素）与 OCR（计时器不可读）两路证据中更早的一方。
    # 只改终点，不动入点；未识别到回放段时为空操作。
    # 局部导入：与本文件其余 lsc.analyzer 引用一致，避免模块加载即拉起分析栈。
    from lsc.analyzer.valorant_ocr_rounds import apply_replay_end_exclusion

    apply_replay_end_exclusion(round_data)
    quality = classify_boundary_quality(
        confirm_status=round_data.get("confirm_status"),
        end_by=round_data.get("end_by"),
        boundary_refined=bool(round_data.get("boundary_refined")),
        start_confidence=round_data.get("start_confidence"),
        end_confidence=round_data.get("end_confidence"),
        start_delta=round_data.get("start_delta"),
        end_delta=round_data.get("end_delta"),
        source_profile=round_data.get("source_profile"),
        broadcast_audit=round_data.get("broadcast_audit"),
        broadcast_audit_reason=round_data.get("broadcast_audit_reason") or round_data.get("broadcast_excluded_reason"),
    )
    round_data["boundary_quality"] = quality
    round_data["boundary_review_required"] = quality != "precise"
    round_data["boundary_audit_version"] = 1
    round_data["boundary_quality_reason_code"] = boundary_quality_reason_code(
        confirm_status=round_data.get("confirm_status"),
        end_by=round_data.get("end_by"),
        boundary_refined=bool(round_data.get("boundary_refined")),
        start_confidence=round_data.get("start_confidence"),
        end_confidence=round_data.get("end_confidence"),
        start_delta=round_data.get("start_delta"),
        end_delta=round_data.get("end_delta"),
        source_profile=round_data.get("source_profile"),
        broadcast_audit=round_data.get("broadcast_audit"),
        broadcast_audit_reason=round_data.get("broadcast_audit_reason")
        or round_data.get("broadcast_excluded_reason"),
    )
    if quality == "pending":
        round_data["boundary_review_reason"] = (
            f"{round_data['boundary_quality_reason_code']}: "
            f"出点证据不足: {round_data.get('end_by') or 'unknown'}"
        )
    elif quality == "coarse":
        round_data["boundary_review_reason"] = (
            f"{round_data['boundary_quality_reason_code']}: 尚未完成边界密扫"
        )
    elif quality == "invalid":
        round_data["boundary_review_reason"] = (
            f"{round_data['boundary_quality_reason_code']}: 边界证据或时间误差异常"
        )
    else:
        round_data.pop("boundary_review_reason", None)
    return quality
def _hybrid_clip_metadata(round_data: dict[str, Any]) -> dict[str, Any]:
    """Return the small evidence payload forwarded to clip_queued."""
    _set_boundary_quality(round_data)
    keys = (
        "start_by",
        "end_by",
        "boundary_source",
        "source_profile",
        "duration_anomaly",
        "boundary_evidence",
        "model_version",
        "start_confidence",
        "end_confidence",
        "boundary_confidence",
        "boundary_quality",
        "boundary_review_required",
        "boundary_review_reason",
        "boundary_audit_version",
        "boundary_quality_reason_code",
        "start_quality",
        "end_quality",
        "start_review_required",
        "end_review_required",
        "broadcast_result_tail_sec",
        "broadcast_audit",
        "broadcast_excluded_reason",
        "broadcast_model_version",
        "broadcast_model_provider",
        # 审计异常放行的候选：转发复核标记与原因，供前端明确标注“待人工复核”。
        "broadcast_review_required",
        "broadcast_audit_error",
        # 出点被视觉否决（OCR next_prep 与后续画面矛盾）：转发标记与原因，前端可据此
        # 说明"出点证据不足 / 正在按视觉证据重算"，而不是只看到一个无解释的 pending。
        "broadcast_next_prep_invalidated",
        "broadcast_next_prep_invalidated_reason",
        "broadcast_ocr_end_invalidated",
        # 超长分裂族合并来源（2026-09-14）：切片起止被"头碎片起点 + 尾碎片出点"
        # 合成过，前端与导出侧都要能解释这条切片为什么比 OCR 原始区间更长；
        # superseded_by_round_key 同时是跳过原因码 SUPERSEDED_BY_SPLIT_MERGE 的判据。
        "split_merged",
        "split_merged_from",
        "split_merged_original_start",
        "superseded_by_round_key",
    )
    return {key: round_data[key] for key in keys if key in round_data}
def _min_highlight_duration_for_queue(*, list_only: bool) -> float:
    """入列下限：纯 OCR 确认的回合（入点+出点齐备）直接入列导出。"""
    if list_only:
        return _VALORANT_MIN_LIST_DURATION_SEC
    return _VALORANT_MIN_LIST_DURATION_SEC
def _is_listable_ocr_round(round_data: dict[str, Any]) -> bool:
    """纯 OCR 回合入列条件：boundary_source + confirm_status + 有效边界。"""
    if not _is_ocr_round(round_data):
        return False
    if round_data.get("confirm_status") not in ("vision_confirmed", "pending"):
        return False
    try:
        start = float(round_data.get("start", 0.0))
        end = float(round_data.get("end", 0.0))
    except (TypeError, ValueError):
        return False
    if end <= start:
        return False
    if round_data.get("source_profile") == "broadcast":
        audit = round_data.get("broadcast_audit")
        if audit == "skipped":
            # 审计不可用（模型加载/抽帧异常）：按 R6.3 fail-safe 设计放行 OCR
            # 候选入列待人工复核，而非静默丢弃（否则审计一旦异常该窗口回合
            # 全部消失且无用户可见反馈）。仍受基本 sanity 约束，且不自动导出
            # （_is_auto_exportable_valorant_round 要求 broadcast_audit=="passed"）。
            if not round_data.get("broadcast_review_required"):
                return False
            if end - start > _BROADCAST_MAX_ROUND_DURATION_SEC:
                return False
            return str(round_data.get("start_by", "") or "") in _OCR_VALID_START_BY
        # 阶段一（A-01）：粗筛候选先行入列展示（confirm_status == "pending"）
        # 允许待复核候选即时呈现于切片列表，消除无反馈滞后感；自动导出仍受
        # _is_auto_exportable_valorant_round 严格门禁把关（必须 vision_confirmed + passed）。
        if round_data.get("confirm_status") == "pending":
            if end - start > _BROADCAST_MAX_ROUND_DURATION_SEC:
                return False
            start_by_ok = str(round_data.get("start_by", "") or "") in _OCR_VALID_START_BY
            end_by_val = str(round_data.get("end_by", "") or "")
            end_by_ok = end_by_val in _OCR_VALID_END_BY or end_by_val in _BROADCAST_VALID_END_BY
            return start_by_ok and end_by_ok
        # 赛事/二路定稿切片必须经过视觉阶段审计并通过
        if audit != "passed":
            return False
        if round_data.get("confirm_status") != "vision_confirmed":
            return False
        if end - start > _BROADCAST_MAX_ROUND_DURATION_SEC:
            return False
        if str(round_data.get("end_by", "") or "") not in _BROADCAST_VALID_END_BY:
            return False
    # 异常时长守卫：过长回合不得自动导出，降级 pending 待人工复核（仍入列）
    if end - start > _VALORANT_MAX_ROUND_DURATION_SEC:
        round_data['duration_anomaly'] = True
        _log.warning(
            "OCR 回合时长异常 %.1fs > %.0fs，保留 confirm_status=%s，"
            "由 boundary_quality=invalid 表达待复核: round=%s",
            end - start,
            _VALORANT_MAX_ROUND_DURATION_SEC,
            round_data.get('confirm_status'),
            _valorant_round_key(round_data),
        )
    start_by = str(round_data.get("start_by", "") or "")
    end_by = str(round_data.get("end_by", "") or "")
    if round_data.get("source_profile") == "broadcast":
        valid_end_by = (
            _OCR_VALID_END_BY | _BROADCAST_VALID_END_BY
            if round_data.get("confirm_status") == "pending"
            else _BROADCAST_VALID_END_BY
        )
    else:
        valid_end_by = _OCR_VALID_END_BY | _BROADCAST_VALID_END_BY
    return start_by in _OCR_VALID_START_BY and end_by in valid_end_by
def _is_auto_exportable_valorant_round(round_data: dict[str, Any]) -> bool:
    """Return whether an OCR round is exportable (vision_confirmed + valid boundaries)."""
    if not _is_ocr_round(round_data):
        return False
    # Jev live 门控（可选；默认 off 时该字段永不出现，行为与原来逐字节一致）：
    # 判决不达标的回合**撤销自动导出资格**，降级为待人工确认。放在这里而不是只挪
    # pending 列表，是为了让下游（收尾统计、待导出重试）看到同一个口径。
    if round_data.get(_JEV_GATED_REASON_FIELD):
        return False
    try:
        start = float(round_data.get("start", 0.0))
        end = float(round_data.get("end", 0.0))
    except (TypeError, ValueError):
        return False
    if end <= start:
        return False
    if round_data.get("confirm_status") != "vision_confirmed":
        return False
    if round_data.get("duration_anomaly") or (end - start > _VALORANT_MAX_ROUND_DURATION_SEC):
        return False
    if round_data.get("source_profile") == "broadcast":
        if round_data.get("broadcast_audit") != "passed":
            return False
        if round_data.get("broadcast_review_required"):
            return False
        if end - start > _BROADCAST_MAX_ROUND_DURATION_SEC:
            return False
        if str(round_data.get("end_by", "") or "") not in _BROADCAST_VALID_END_BY:
            return False
    start_by = str(round_data.get("start_by", "") or "")
    end_by = str(round_data.get("end_by", "") or "")
    valid_end_by = (
        _BROADCAST_VALID_END_BY
        if round_data.get("source_profile") == "broadcast"
        else (_OCR_VALID_END_BY | _BROADCAST_VALID_END_BY)
    )
    return start_by in _OCR_VALID_START_BY and end_by in valid_end_by
# ── Jev 高光判决接线（可选；默认 off 完全跳过）───────────────────────────────
# 设计、实测与成本见 docs/reports/jev-integration.md。三条边界：
#  1) highlight_judge_mode 为 off/缺失/写错时，本块**不 import** lsc.analyzer.jev_judge，
#     零启动开销、零行为变化（这是默认路径）；
#  2) shadow 是 fire-and-forget：只写 data/jev_judge_shadow.jsonl + 不一致 WARNING，
#     绝不触碰主流程的返回值、时序或异常语义；
#  3) live 是可选开关：判决跑在 _ai_executor（不占用事件循环），在下发 vision_confirmed
#     之前放行/降级——不达标只降级为 pending（仍入列待人工确认，绝不丢弃）。
_JEV_TIMEOUT_SEC = 8.0
_JEV_MAX_GATED_ROUNDS = 4
_JEV_GATED_REASON_FIELD = 'jev_judge_gate_reason'
_JEV_BACKGROUND_TASKS: set[Any] = set()
_JEV_PASSTHROUGH_KEYS: tuple[str, ...] = (
    # ⚠️ round_no 只能来自上游**真有**的字段，**严禁**从 round_key 里解析。
    # round_key 是 10 秒时间桶（lsc/analyzer/valorant_ocr_rounds.py:708-710
    # 的 _round_key = f"round-{round(start/10):06d}"），不是回合号：
    # 夹具里的 round-000105 约是录像 17.5 分钟处，当成「第 105 回合」会喂给模型
    # 一个**错误事实**（而 build_state_text 会把它当明文陈述，比 unknown 更糟）。
    'round_no',
    'phase', 'score_self', 'score_enemy', 'round_time_left_sec',
    'kills_self', 'kills_enemy', 'deaths_self', 'alive_self', 'alive_enemy',
    'spike_planted', 'spike_defused', 'ace', 'clutch_1vN',
    'ocr_text', 'recent_events',
)
def _jev_mode_and_threshold() -> tuple[str, float] | None:
    """返回 (mode, min_confidence)；mode 不是 shadow/live 时返回 None。

    off 的判定先用原始 settings 值做**廉价短路**，避免为了知道「是否开启」而 import
    判决模块——默认 off 时该模块永远不会被加载（零启动延迟）。
    """
    try:
        settings = load_settings() or {}
    except Exception as exc:
        _log.debug("Jev 接线读取 settings 失败，按 off 处理: %s", exc)
        return None
    raw = settings.get('highlight_judge_mode')
    if not isinstance(raw, str) or raw.strip().lower() not in ('shadow', 'live'):
        return None
    try:
        from lsc.analyzer.jev_judge import judge_min_confidence, judge_mode
    except Exception as exc:
        _log.warning("Jev 判决模块加载失败，已按 off 处理: %s", exc)
        return None
    mode = judge_mode(settings)
    if mode == 'off':
        return None
    return (mode, judge_min_confidence(settings))
def _jev_round_state(
    room_id: str,
    room: Any,
    round_data: dict[str, Any],
    analysis_state: dict[str, Any] | None,
) -> dict[str, Any]:
    """把 LSC 的一回合映射成 jev_judge 冻结的 state 键。

    ⚠️ 诚实边界（详见报告「已知问题」）：当前分析管线**不产出**回合级游戏语义字段
    （kills_self / spike_planted / ace / clutch_1vN / round_time_left_sec 等），
    所以这里一律**不填、不猜**——jev_judge 会把它们明确列为 NOT AVAILABLE。
    本层只做「有就透传」：上游一旦补上这些字段，接线无需改动即生效。

    同理**不往 extra 里塞边界/审计元数据**：那是「切得准不准」的证据，与「值不值得切」
    无关，塞进去只会稀释准确率（Jev 官方明确 state 越杂准确率越低）。
    """
    state: dict[str, Any] = {}
    if room_id:
        state['room_id'] = str(room_id)
    platform = str(getattr(room, 'platform', '') or '')
    if platform:
        state['platform'] = platform
    # 本分支只服务 Valorant 回合——这是这条路径的事实，不是猜测。
    state['game'] = 'valorant'
    state['mode'] = 'valorant_round'
    for key in _JEV_PASSTHROUGH_KEYS:
        value = round_data.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        state[key] = value
    extra = round_data.get('jev_extra')
    if isinstance(extra, dict) and extra:
        state['extra'] = extra
    return state
async def _jev_judge_one(state_dict: dict[str, Any]) -> Any:
    """在 _ai_executor 里跑一次判判决。

    同步阻塞的 judge_round 必须离开事件循环；判决层自身已吞掉所有异常，
    这里再兜一层是为了防线程池本身出问题。
    """
    from lsc.analyzer.jev_judge import judge_round
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _ai_executor, lambda: judge_round(state_dict, timeout=_JEV_TIMEOUT_SEC),
    )
def _jev_spawn(coro: Any) -> None:
    """fire-and-forget：保留强引用防 GC，完成即摘除。"""
    try:
        task = asyncio.ensure_future(coro)
    except RuntimeError as exc:
        _log.debug("Jev 后台任务无法创建（无运行中的事件循环）: %s", exc)
        return
    _JEV_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_JEV_BACKGROUND_TASKS.discard)
async def _jev_shadow_worker(
    room_id: str,
    room: Any,
    rounds: list[dict[str, Any]],
    analysis_state: dict[str, Any] | None,
) -> None:
    """shadow 的异步体：只记录，不改主流程。"""
    from lsc.analyzer.jev_judge import (
        append_shadow_record,
        disagrees_with_original,
        reason_text,
    )
    for round_data in rounds:
        try:
            state_dict = _jev_round_state(room_id, room, round_data, analysis_state)
            verdict = await _jev_judge_one(state_dict)
            original_worth = _is_auto_exportable_valorant_round(round_data)
            disagreed = disagrees_with_original(
                verdict, original_worth_clipping=original_worth,
            )
            record = {
                'kind': 'shadow',
                'at': time.time(),
                'room_id': str(room_id),
                'round_key': _valorant_round_key(round_data),
                'original_worth_clipping': original_worth,
                'agree': not disagreed,
                'reason_text': reason_text(verdict),
                **verdict.as_log_record(),
            }
            path = append_shadow_record(record)
            if disagreed:
                _log.warning(
                    "Jev shadow 与原决策不一致: room=%s round=%s 原=%s jev=%s "
                    "p_clip=%.3f confidence=%.2f reason=%s log=%s",
                    room_id, record['round_key'], original_worth,
                    verdict.worth_clipping, verdict.p_clip, verdict.confidence,
                    record['reason_text'], path,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.debug("Jev shadow 判决/记录异常（已忽略）: %s", exc)
def _jev_spawn_shadow(
    mode: str,
    room_id: str,
    room: Any,
    rounds: list[dict[str, Any]],
    analysis_state: dict[str, Any] | None,
) -> None:
    """把 shadow 判决投成后台任务（不 await，不阻塞分析循环）。"""
    if mode != 'shadow' or not rounds:
        return
    _jev_spawn(_jev_shadow_worker(room_id, room, list(rounds), analysis_state))
async def _jev_apply_live_gate(
    mode: str,
    min_confidence: float,
    room_id: str,
    room: Any,
    rounds: list[dict[str, Any]],
    analysis_state: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """live 门控：返回 (放行, 被降级)。

    判决并发跑在 _ai_executor，并由 _JEV_TIMEOUT_SEC 与 _JEV_MAX_GATED_ROUNDS 双重封顶，
    因此本函数对分析循环的最坏附加等待是**一次判决的 timeout**（不是 N 倍）。
    判决不可用时按 jev_judge.LIVE_GATE_FAIL_OPEN 放行（交回原逻辑），
    并把「判决不可用」写进原因串，不做静默降级。
    """
    if mode != 'live' or not rounds:
        return (rounds, [])
    from lsc.analyzer.jev_judge import gate_out_reason, reason_text
    batch = rounds[:_JEV_MAX_GATED_ROUNDS]
    overflow = rounds[_JEV_MAX_GATED_ROUNDS:]
    states = [_jev_round_state(room_id, room, item, analysis_state) for item in batch]
    verdicts = await asyncio.gather(
        *(_jev_judge_one(state_dict) for state_dict in states),
        return_exceptions=True,
    )
    kept: list[dict[str, Any]] = []
    gated: list[dict[str, Any]] = []
    # strict=False 是有意的：verdicts 由 gather 对同一批 states 生成，长度按构造必等；
    # 但真出现不等时，宁可少门控一个回合，也不能让 ValueError 冲进分析循环。
    for round_data, verdict in zip(batch, verdicts, strict=False):
        if isinstance(verdict, BaseException):
            _log.debug("Jev live 判决异常（按放行处理）: %s", verdict)
            kept.append(round_data)
            continue
        reason = gate_out_reason(verdict, min_confidence)
        if not reason:
            kept.append(round_data)
            continue
        # 降级：只撤销「自动导出资格」，不丢弃——仍入列待人工确认。
        round_data[_JEV_GATED_REASON_FIELD] = reason
        round_data['jev_judge'] = verdict.as_log_record()
        round_data['jev_judge_reason_text'] = reason_text(verdict)
        gated.append(round_data)
        _log.info(
            "Jev live 门控降级为待人工确认: room=%s round=%s reason=%s "
            "p_clip=%.3f confidence=%.2f",
            room_id, _valorant_round_key(round_data), reason,
            verdict.p_clip, verdict.confidence,
        )
    if overflow:
        _log.info(
            "Jev live 门控达单轮上限 %d，其余 %d 回合本轮按原逻辑放行",
            _JEV_MAX_GATED_ROUNDS, len(overflow),
        )
        kept.extend(overflow)
    return (kept, gated)
def _valorant_round_key(round_data: dict[str, Any]) -> str:
    """Return a boundary-stable key for one Valorant round."""
    existing = str(round_data.get("round_key") or "").strip()
    if existing:
        return existing
    try:
        start = float(round_data.get("start", 0.0))
    except (TypeError, ValueError):
        start = 0.0
    # ponytail: quantize the start only to absorb small OCR boundary drift.
    return f"round-{int(round(start / 10.0)):06d}"


def _refine_delivery_key(
    candidate: dict[str, Any],
    *,
    room_id: str = "",
    recording_id: str = "",
) -> str:
    """Build the idempotency key used by the refine delivery channel."""
    candidate_room = str(room_id or candidate.get("room_id") or "")
    candidate_recording = str(
        recording_id or candidate.get("recording_id") or ""
    )
    return ":".join(
        (candidate_room, candidate_recording, _valorant_round_key(candidate))
    )


def _finalization_job_from_state(state: dict[str, Any]) -> FinalizationJob | None:
    """从任务状态权威 payload 重建收尾 job 对象（coverage/队列以此为准）。

    worker 本地保存的 FinalizationJob 对象不会感知 ``_record_continuous_scan_coverage``
    等路径写入 state 的 coverage 账本；直接用本地对象 ``to_dict()`` 回写 sidecar
    会把 coverage 清空（``is_fully_covered`` 恒 False → 收尾无限补扫）。任何对
    job 的读取/变更都必须先从 state 重建。
    """
    payload = (state or {}).get("finalization_job")
    if not isinstance(payload, dict):
        return None
    try:
        return FinalizationJob.from_dict(payload)
    except (TypeError, ValueError):
        return None


def _persist_refine_result_queue(task_state: dict[str, Any]) -> None:
    """Persist the delivery queue when a finalization checkpoint exists.

    The live task normally drains this queue in the same event-loop turn. During
    shutdown/finalization, however, the sidecar is the recovery boundary, so
    enqueueing a result must be reflected there before the pending candidate is
    removed.
    """
    payload = task_state.get("finalization_job")
    if not isinstance(payload, dict):
        return
    try:
        job = FinalizationJob.from_dict(payload)
    except (TypeError, ValueError):
        _log.warning("精修结果队列 checkpoint 无法解析")
        return
    queue = task_state.get("refine_result_queue") or []
    job.refine_result_queue = [
        dict(item) for item in queue if isinstance(item, dict)
    ]
    job.accepted_candidates = [
        dict(item)
        for item in (task_state.get("accepted_candidates") or [])
        if isinstance(item, dict)
    ]
    job.rejected_candidates = [
        dict(item)
        for item in (task_state.get("rejected_candidates") or [])
        if isinstance(item, dict)
    ]
    runtime_state = task_state.get("ocr_runtime_state")
    if isinstance(runtime_state, dict):
        job.replace_pending_candidates(
            runtime_state.get("broadcast_pending_rounds") or []
        )
    serialized = job.to_dict()
    task_state["finalization_job"] = serialized
    if job.source_path:
        save_finalization_job(job.source_path, serialized)


def _strip_room_scoped_keys(room_id: str, *registries: Any) -> int:
    """清空所有注册表中以 ``room_id:`` 为前缀的键（dict 或 set 通用）。

    返回清除的键数。供新录制 epoch 的切片键位/精修冻结清理使用。
    """
    prefix = f"{room_id}:"
    removed = 0
    for reg in registries:
        if isinstance(reg, dict):
            for key in [k for k in reg if str(k).startswith(prefix)]:
                reg.pop(key, None)
                removed += 1
        elif isinstance(reg, set):
            # 刻意不收 frozenset：它压根不能改，写进判据只会让 `reg.discard`
            # 在真收到 frozenset 时抛 AttributeError（一个谎报支持的分支）。
            for key in [k for k in reg if str(k).startswith(prefix)]:
                reg.discard(key)
                removed += 1
    return removed


def _continuous_epoch_changed(
    prev_state: dict[str, Any] | None,
    room: Any,
    *,
    resume: bool,
) -> bool:
    """判断持续分析启动是否进入了新录制 epoch。

    - resume（崩溃恢复）延续同一录制，不算新 epoch；
    - 上一会话或当前房间任一 recording_id 缺失时，按新 epoch 处理
      （缺信息时宁可清空，也不把旧切片带进新录制）；
    - recording_id 不同即新 epoch。
    """
    if resume:
        return False
    prev_rec = str((prev_state or {}).get('recording_id') or '')
    room_rec = str(getattr(room, 'recording_id', '') or '')
    return not prev_rec or not room_rec or prev_rec != room_rec


def _prune_rejected_listed_clips(
    task_state: dict[str, Any],
    candidate: dict[str, Any],
) -> list[str]:
    """审计拒绝终态后，从权威切片快照移除该回合（覆盖所有目标房间）。

    被拒候选此前已按 pending 入列（clip_queued）；拒绝必须同步从
    ``listed_clips`` 清除，否则前端/剪映草稿会混入已被审计拒绝的旧切片。
    返回被移除的 listed_key 列表（``room:round_key``）。
    """
    if not isinstance(candidate, dict) or not isinstance(task_state, dict):
        return []
    round_key = _valorant_round_key(candidate)
    if not round_key:
        return []
    listed = task_state.get("listed_clips")
    removed: list[str] = []
    if isinstance(listed, dict):
        stale = [
            listed_key
            for listed_key in listed
            if str(listed_key) == round_key
            or str(listed_key).endswith(f":{round_key}")
        ]
        for listed_key in stale:
            listed.pop(listed_key, None)
            removed.append(str(listed_key))
    return removed


# 扫描通路终态 → durable outcome 的映射（与精修通路 `_record_audit_outcome` 同口径）
_SCAN_TERMINAL_OUTCOMES = {
    "passed": "accepted",
    "pending_no_exclusion": "manual_review",
}


def _scan_terminal_outcome(item: dict[str, Any]) -> str | None:
    """把一条扫描结果的审计结论映射成 durable outcome；非终态返回 None。"""
    audit = str(item.get("broadcast_audit") or "").strip().lower()
    if not audit or audit in {"pending_lookahead", "skipped"}:
        return None
    if audit.startswith("rejected"):
        return "rejected"
    return _SCAN_TERMINAL_OUTCOMES.get(audit)


def _rejection_reason(candidate: dict[str, Any]) -> str:
    """拒绝原因：优先审计结论，其次入点门禁，最后兜底 "rejected"。

    入点门禁通过时会留下 `broadcast_start_gate="ok"`，直接取它会让前端显示
    「已拒绝(ok)」（L3 实测），无法分辨是回放/非游戏还是入点不稳导致的拒绝。
    """
    audit = str(candidate.get("broadcast_audit") or "").strip()
    if audit.startswith("rejected"):
        return audit
    gate = str(candidate.get("broadcast_start_gate") or "").strip()
    if gate and gate.lower() != "ok":
        return gate
    return audit or gate or "rejected"


def _terminal_round_keys(task_state: dict[str, Any]) -> set[str]:
    """已有归属的 round_key：durable 终态 + 拒绝 tombstone + 待审计队列 + 待交付队列。"""
    known: set[str] = set()
    for bucket in ("accepted_candidates", "rejected_candidates"):
        for item in task_state.get(bucket) or []:
            if isinstance(item, dict):
                known.add(_valorant_round_key(item))
    known |= {str(key) for key in (task_state.get("rejected_round_keys") or {})}
    pending_queue = (task_state.get("ocr_runtime_state") or {}).get("broadcast_pending_rounds") or []
    for item in pending_queue:
        if isinstance(item, dict):
            known.add(_valorant_round_key(item))
    for entry in task_state.get("refine_result_queue") or []:
        if isinstance(entry, dict) and isinstance(entry.get("candidate"), dict):
            known.add(_valorant_round_key(entry["candidate"]))
    known.discard("")
    return known


def _finalize_progress_signature(task_state: dict[str, Any]) -> tuple[Any, ...]:
    """收尾补扫的进展指纹：任何一项变化都算"有进展"。

    现场（2026-09-14 10:36）：收尾补扫连跑 5 轮，每轮 OCR 都是「0 回合, 7 帧」
    （range=1373.8-1381.8）——候选数、审计终态、coverage、账本全不变，纯空转烧掉
    约 50s，直到撞满 ``_FINALIZE_TAIL_STALL_MAX_ROUNDS`` 才落 manual_review。
    只数轮次无法区分「还在缓慢推进」与「结构性卡死」；指纹连续不变即结构性卡死，
    可立刻收敛；指纹仍在变则即便轮次更多也应继续补扫。
    """
    ocr_state = task_state.get("ocr_runtime_state") or {}
    pending = ocr_state.get("broadcast_pending_rounds") or []
    listed = task_state.get("listed_clips") or {}
    listed_states: list[tuple[str, str, str]] = []
    if isinstance(listed, dict):
        for key, item in listed.items():
            if not isinstance(item, dict):
                continue
            listed_states.append((
                str(item.get("round_key") or key),
                str(item.get("broadcast_audit") or ""),
                str(item.get("confirm_status") or ""),
            ))
    listed_states.sort()
    return (
        len(pending),
        tuple(listed_states),
        len(_listed_items_without_terminal(task_state)),
        int(task_state.get("audit_accepted_count") or 0),
        int(task_state.get("audit_rejected_count") or 0),
        int(task_state.get("audit_manual_review_count") or 0),
        int(task_state.get("audit_delivered_total") or 0),
        tuple(tuple(item) for item in _continuous_coverage_snapshot(task_state)),
    )


def _listed_items_without_terminal(task_state: dict[str, Any]) -> list[dict[str, Any]]:
    """列在权威切片快照、却既无终态也不在待审计队列的回合（返回其 listed 条目）。

    现场：20:45:20 收尾完成判定那一刻待审计队列刚清零（round-000135 在 20:45:17
    才出结论），completed 提前成立，135 的归属与结论就此错位——导出时被判
    「不在权威集合」而不是「出点未定稿」。
    """
    listed = task_state.get("listed_clips") or {}
    if not isinstance(listed, dict) or not listed:
        return []
    known = _terminal_round_keys(task_state)
    out: list[dict[str, Any]] = []
    for key, item in listed.items():
        if not isinstance(item, dict):
            continue
        round_key = str(item.get("round_key") or "") or str(key).split(":", 1)[-1]
        if not round_key or round_key in known:
            continue
        out.append(dict(item))
    return out


def _project_scan_audit_terminals(task_state: dict[str, Any], highlights: Any) -> int:
    """把扫描通路产出的审计终态补进 durable 投影（幂等，按 round_key）。

    扫描通路的结论此前只进 ``listed_clips``：``audit_terminal_total`` / accepted /
    rejected 账本与收尾 sidecar 都看不到它，于是"任务态一 pop、权威回落旧 sidecar"
    就把已定稿切片改回 pending（2026-09-11 20:45 的 round-000105）。
    这里保持与 ``_record_audit_outcome`` 同一映射，不改变任何门禁判据。
    """
    if not isinstance(task_state, dict) or not highlights:
        return 0
    known: set[str] = set()
    for bucket in ("accepted_candidates", "rejected_candidates"):
        for item in task_state.get(bucket) or []:
            if isinstance(item, dict):
                known.add(_valorant_round_key(item))
    known |= {str(key) for key in (task_state.get("rejected_round_keys") or {})}
    for entry in task_state.get("refine_result_queue") or []:
        if isinstance(entry, dict):
            candidate = entry.get("candidate")
            if isinstance(candidate, dict):
                known.add(_valorant_round_key(candidate))
    recorded = 0
    for item in highlights:
        if not isinstance(item, dict):
            continue
        outcome = _scan_terminal_outcome(item)
        if not outcome:
            continue
        key = _valorant_round_key(item)
        if not key or key in known:
            continue
        known.add(key)
        if outcome == "rejected":
            task_state["audit_terminal_total"] = int(task_state.get("audit_terminal_total") or 0) + 1
            task_state["audit_rejected_count"] = int(task_state.get("audit_rejected_count") or 0) + 1
            task_state["last_audit_rejection"] = {
                "start": float(item.get("start") or 0.0),
                "end": float(item.get("end") or 0.0),
                "reason": str(item.get("broadcast_audit") or "rejected"),
            }
            _record_terminal_candidate_state(task_state, item, "rejected")
            _prune_rejected_listed_clips(task_state, item)
        else:
            # 扫描通路的结果**已经**入列（本次调用就发生在入列路径上），
            # 因此同时计入 delivered，delivery_gap 不会因补投影而虚增。
            task_state["audit_terminal_total"] = int(task_state.get("audit_terminal_total") or 0) + 1
            task_state["audit_delivered_total"] = int(task_state.get("audit_delivered_total") or 0) + 1
            if outcome == "accepted":
                task_state["audit_accepted_count"] = int(task_state.get("audit_accepted_count") or 0) + 1
            else:
                task_state["audit_manual_review_count"] = int(task_state.get("audit_manual_review_count") or 0) + 1
            _record_terminal_candidate_state(task_state, item, outcome)
        recorded += 1
    if recorded:
        _log.info(
            "扫描通路终态已补投影: room_id=%s, 新增 %d 条, terminal_total=%s, accepted=%s, rejected=%s",
            task_state.get("room_id") or "", recorded,
            task_state.get("audit_terminal_total"),
            task_state.get("audit_accepted_count"),
            task_state.get("audit_rejected_count"),
        )
    return recorded


def _project_scan_audit_terminals_for_room(room_id: str, highlights: Any) -> int:
    """按房间找任务态并补投影（任务态不存在时为空操作）。"""
    if not room_id or not highlights:
        return 0
    with _analysis_jobs_lock:
        task_state = _continuous_tasks.get(room_id)
    if not isinstance(task_state, dict):
        return 0
    return _project_scan_audit_terminals(task_state, highlights)


# ── L2：定稿后组内择一（同一真实回合被多条候选认领时只保留一条）───────────
# 现场（2026-09-11 20:45）：round-000123 与 round-000135 是同一段真实回合的两个候选
#（123 的区间跨了回合边界，见 L1；修好 L1 前它们的定稿区间重叠 68.75s）。
# 归组只看「出点已定稿的 broadcast 切片」：未定稿/被拒的仍由各自门禁处理，
# 不在这里"被合并"（071 END_NOT_FINAL、123 跨回合都不该由 L2 收口）。
_DEDUPE_OVERLAP_MIN = 0.2
_DEDUPE_MIN_SPAN_SEC = 5.0


def _round_dedupe_key(item: dict[str, Any]) -> str:
    return str(item.get("round_key") or "") or str(item.get("clip_id") or "")


def _round_span_sec(item: dict[str, Any]) -> tuple[float, float] | None:
    raw_start = item.get("start")
    raw_end = item.get("end")
    if raw_start is None or raw_end is None:
        return None
    try:
        start = float(raw_start)
        end = float(raw_end)
    except (TypeError, ValueError):
        return None
    if end - start < _DEDUPE_MIN_SPAN_SEC:
        return None
    return start, end


def _round_overlap_ratio(a: tuple[float, float], b: tuple[float, float]) -> float:
    """重叠度 = 交集 / 较短区间（包含关系即 1.0）。

    比 IoU 更适合"一小条落在长条里"（同一回合的截断块）这类形态。
    """
    inter = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    shorter = min(a[1] - a[0], b[1] - b[0])
    if shorter <= 0:
        return 0.0
    return inter / shorter


def _is_finalized_broadcast_round(item: dict[str, Any]) -> bool:
    """出点已定稿的赛事切片（与 `_broadcast_gate_passed` 同一判据，仅用于归组）。"""
    if not isinstance(item, dict):
        return False
    if str(item.get("source_profile") or "").strip().lower() != "broadcast":
        return False
    if str(item.get("confirm_status") or "").strip().lower() in ("rejected", "refining"):
        return False
    if str(item.get("broadcast_audit") or "").strip().lower() != "passed":
        return False
    if str(item.get("end_quality") or "").strip().lower() != "precise":
        return False
    if bool(item.get("end_review_required")) or bool(item.get("duration_anomaly")):
        return False
    return str(item.get("end_by") or "") in _BROADCAST_VALID_END_BY


def _round_dedupe_rank(item: dict[str, Any]) -> tuple:
    """择一优先级（升序，越小越优先）：起点证据强 → 无内部边界 → 区间更长 → 起点更早 → key。"""
    has_start_evidence = bool(
        item.get("start_delta") is not None
        or str(item.get("start_quality") or "").strip().lower() == "precise"
    )
    span = _round_span_sec(item)
    length = (span[1] - span[0]) if span else 0.0
    start = span[0] if span else float("inf")
    return (
        0 if has_start_evidence else 1,
        0 if not item.get("interior_boundary_resume_sec") else 1,
        -length,
        start,
        _round_dedupe_key(item),
    )


def _dedupe_overlapping_rounds(
    rounds: list[dict[str, Any]],
    *,
    overlap_min: float = _DEDUPE_OVERLAP_MIN,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """L2：把"同一真实回合被多条候选认领"的定稿切片归组择一。

    返回 ``(保留列表, 被并列表)``；被并项是**副本**，带 ``merged_into`` /
    ``duplicate_round`` / ``merge_reason``，由调用方标记权威快照并广播——不静默消失。
    归组为连通分量（允许传递：A∩B、B∩C 同组，只留一条）。
    """
    ordered = [item for item in rounds if isinstance(item, dict)]
    participants = [
        (idx, item)
        for idx, item in enumerate(ordered)
        if _is_finalized_broadcast_round(item) and _round_span_sec(item) is not None
    ]
    if len(participants) < 2:
        return ordered, []
    parent = {idx: idx for idx, _ in participants}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for pos, (idx, item) in enumerate(participants):
        room_id = str(item.get("room_id") or "")
        span = _round_span_sec(item)
        for other_idx, other in participants[pos + 1:]:
            if str(other.get("room_id") or "") != room_id:
                continue
            other_span = _round_span_sec(other)
            if span is None or other_span is None:
                continue
            if _round_overlap_ratio(span, other_span) >= overlap_min:
                root_a, root_b = _find(idx), _find(other_idx)
                if root_a != root_b:
                    parent[root_b] = root_a
    groups: dict[int, list[int]] = {}
    for idx, _ in participants:
        groups.setdefault(_find(idx), []).append(idx)
    merged_idx: dict[int, str] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        winner = min(members, key=lambda i: _round_dedupe_rank(ordered[i]))
        winner_key = _round_dedupe_key(ordered[winner])
        for idx in members:
            if idx != winner:
                merged_idx[idx] = winner_key
    if not merged_idx:
        return ordered, []
    kept = [item for idx, item in enumerate(ordered) if idx not in merged_idx]
    merged: list[dict[str, Any]] = []
    for idx in sorted(merged_idx):
        loser = dict(ordered[idx])
        loser["merged_into"] = merged_idx[idx]
        loser["duplicate_round"] = True
        loser["merge_reason"] = "duplicate_round"
        merged.append(loser)
    return kept, merged


def _mark_merged_rounds(
    room_id: str,
    merged: list[dict[str, Any]],
    *,
    broadcast: Any | None = None,
) -> int:
    """被并回合标进权威快照 + durable 拒绝账本，并广播（原因码 duplicate_round）。"""
    if not merged:
        return 0
    with _analysis_jobs_lock:
        task_state = _continuous_tasks.get(room_id)
    snapshot = (task_state or {}).get("listed_clips") if isinstance(task_state, dict) else None
    payload_base = {
        "confirm_status": "rejected",
        "broadcast_audit": "rejected_duplicate_round",
        "broadcast_audit_reason": "duplicate_round",
    }
    marked = 0
    for item in merged:
        key = _valorant_round_key(item)
        if not key:
            continue
        payload = {**payload_base, "merged_into": item.get("merged_into"), "duplicate_round": True}
        if isinstance(snapshot, dict):
            for listed in snapshot.values():
                if isinstance(listed, dict) and _valorant_round_key(listed) == key:
                    listed.update(payload)
        if isinstance(task_state, dict):
            _record_terminal_candidate_state(task_state, {**item, **payload}, "rejected")
            _persist_refine_result_queue(task_state)
        if broadcast is not None:
            broadcast({
                "type": "clip_confirm_status",
                "data": {
                    "room_id": str(item.get("room_id") or room_id),
                    "round_key": key,
                    "confirm_status": "rejected",
                    "reason": "duplicate_round",
                    "merged_into": item.get("merged_into"),
                    "start": round(float(item.get("start") or 0.0), 1),
                    "end": round(float(item.get("end") or 0.0), 1),
                },
            })
        marked += 1
    if marked:
        _log.info(
            "同一回合去重（L2）: room_id=%s, 并入 %d 条: %s",
            room_id,
            marked,
            ", ".join(f"{_valorant_round_key(i)}→{i.get('merged_into')}" for i in merged),
        )
    return marked


def _record_terminal_candidate_state(
    task_state: dict[str, Any],
    candidate: dict[str, Any],
    outcome: str,
) -> None:
    """Keep in-memory + sidecar terminal projections consistent.

    ``accepted_candidates``/``rejected_candidates`` are the durable authoritative
    terminal state used after crash/restart.  ``rejected_round_keys`` is the fast
    tombstone consumed by the merge projection so a rejected candidate cannot be
    resurrected by a stale all_highlights or sidecar highlights entry.
    """
    if not isinstance(candidate, dict):
        return
    normalized = str(outcome or "").strip().lower()
    key = _valorant_round_key(candidate)
    if normalized in {"accepted", "manual_review"}:
        target = task_state.setdefault("accepted_candidates", [])
    elif normalized == "rejected":
        target = task_state.setdefault("rejected_candidates", [])
        task_state.setdefault("rejected_round_keys", {})[key] = {
            "start": candidate.get("start"),
            "end": candidate.get("end"),
            # 拒绝原因优先取审计结论：start_gate 通过（"ok"）时也会被记为拒绝原因，
            # 前端就会看到「已拒绝(ok)」这种没有信息量的文案（L3 实测）。
            "reason": _rejection_reason(candidate)
            or "rejected",
            "recorded_at": time.time(),
        }
    else:
        return
    for index, item in enumerate(target):
        if isinstance(item, dict) and _valorant_round_key(item) == key:
            target[index] = dict(candidate)
            _persist_refine_result_queue(task_state)
            return
    target.append(dict(candidate))
    if len(target) > 512:
        del target[:256]
    if normalized == "rejected":
        task_state["rejected_round_keys"][key] = {
            "start": candidate.get("start"),
            "end": candidate.get("end"),
            "reason": _rejection_reason(candidate),
            "recorded_at": time.time(),
        }
    _persist_refine_result_queue(task_state)


def _resume_refine_result_queue(resume_job: Any | None) -> list[dict[str, Any]]:
    """Rebuild the live refine delivery queue after restart.

    ``refine_result_queue`` only stores results that have not yet been merged.
    After a crash, accepted results may already have been acked from that queue,
    so the durable ``accepted_candidates`` projection must be re-enqueued for the
    main loop to list them again.
    """
    if resume_job is None:
        return []
    queue = [
        dict(item)
        for item in resume_job.refine_result_queue
        if isinstance(item, dict)
    ]
    seen = {
        str(item.get("delivery_key") or "")
        for item in queue
        if isinstance(item, dict) and item.get("delivery_key")
    }
    for candidate in resume_job.accepted_candidates:
        if not isinstance(candidate, dict):
            continue
        key = _refine_delivery_key(
            candidate,
            room_id=str(resume_job.room_id or ""),
            recording_id=str(resume_job.recording_id or ""),
        )
        if key and key not in seen:
            queue.append({
                "delivery_key": key,
                "outcome": "accepted",
                "candidate": dict(candidate),
            })
            seen.add(key)
    return queue


def _enqueue_refine_result(
    task_state: dict[str, Any],
    candidate: dict[str, Any],
    *,
    room_id: str = "",
    recording_id: str = "",
    outcome: str = "accepted",
) -> bool:
    """Enqueue a terminal audit result before it leaves the pending queue.

    This is the P0 delivery boundary. It is intentionally independent from the
    worker's ``scan_result_container``: a slow/failed later candidate cannot
    overwrite an already accepted result.
    """
    if not isinstance(candidate, dict):
        return False
    normalized_outcome = str(outcome or "accepted").strip().lower()
    if normalized_outcome not in {"accepted", "manual_review"}:
        return False
    key = _refine_delivery_key(
        candidate,
        room_id=room_id or str(task_state.get("room_id") or ""),
        recording_id=recording_id or str(task_state.get("recording_id") or ""),
    )
    with _analysis_jobs_lock:
        queue = task_state.setdefault("refine_result_queue", [])
        if any(
            isinstance(item, dict)
            and str(item.get("delivery_key") or "") == key
            for item in queue
        ):
            return False
        delivered = task_state.setdefault("refine_delivered_keys", {})
        if key in delivered:
            return False
        queue.append({
            "delivery_key": key,
            "outcome": normalized_outcome,
            "candidate": dict(candidate),
        })
        task_state["refine_result_queue_depth"] = len(queue)
        task_state["audit_terminal_total"] = int(
            task_state.get("audit_terminal_total") or 0
        ) + 1
        if normalized_outcome == "accepted":
            task_state["audit_accepted_count"] = int(
                task_state.get("audit_accepted_count") or 0
            ) + 1
        else:
            task_state["audit_manual_review_count"] = int(
                task_state.get("audit_manual_review_count") or 0
            ) + 1
        accepted_total = int(task_state.get("audit_accepted_count") or 0)
        delivered_total = int(task_state.get("audit_delivered_total") or 0)
        task_state["audit_delivery_gap"] = max(0, accepted_total - delivered_total)
        _record_terminal_candidate_state(task_state, candidate, normalized_outcome)
    _log.info(
        "精修候选终态入可靠队列: room_id=%s, recording_id=%s, round_key=%s, "
        "candidate_state_before=%s, audit_outcome=%s, delivery_state=queued, "
        "listed_state_after=pending_delivery, elapsed_sec=%.3f",
        room_id or task_state.get("room_id", ""),
        recording_id or task_state.get("recording_id", ""),
        _valorant_round_key(candidate),
        candidate.get("broadcast_audit") or candidate.get("confirm_status") or "unknown",
        normalized_outcome,
        max(
            0.0,
            time.time() - float(task_state.get("refine_started_at") or time.time()),
        ),
    )
    return True


def _peek_refine_results(task_state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a copy of queued terminal results without acknowledging them."""
    with _analysis_jobs_lock:
        return [
            dict(item)
            for item in (task_state.get("refine_result_queue") or [])
            if isinstance(item, dict) and isinstance(item.get("candidate"), dict)
        ]


def _ack_refine_results(
    task_state: dict[str, Any],
    delivery_keys: list[str],
) -> int:
    """Acknowledge results only after the main loop has merged/listed them."""
    keys = {str(key) for key in delivery_keys if str(key).strip()}
    if not keys:
        return 0
    with _analysis_jobs_lock:
        queue = task_state.get("refine_result_queue") or []
        kept: list[dict[str, Any]] = []
        removed = 0
        for item in queue:
            if (
                isinstance(item, dict)
                and str(item.get("delivery_key") or "") in keys
            ):
                removed += 1
                continue
            if isinstance(item, dict):
                kept.append(item)
        task_state["refine_result_queue"] = kept
        task_state["refine_result_queue_depth"] = len(kept)
        delivered = task_state.setdefault("refine_delivered_keys", {})
        for key in keys:
            delivered[key] = None
        if len(delivered) > 20000:
            for old_key in list(delivered)[:10000]:
                delivered.pop(old_key, None)
        task_state["audit_delivered_total"] = int(
            task_state.get("audit_delivered_total") or 0
        ) + removed
        accepted_total = int(task_state.get("audit_accepted_count") or 0)
        task_state["audit_delivery_gap"] = max(
            0, accepted_total - int(task_state.get("audit_delivered_total") or 0)
        )
        _persist_refine_result_queue(task_state)
    if removed:
        _log.info(
            "精修候选已由主循环消费: room_id=%s, delivered=%d, "
            "delivery_state=delivered, listed_state_after=merged, elapsed_sec=%.3f",
            task_state.get("room_id", ""),
            removed,
            max(
                0.0,
                time.time() - float(task_state.get("refine_started_at") or time.time()),
            ),
        )
    return removed


# pending 切片边界自动 upsert 阈值（秒）；小于此抖动不广播
_CLIP_BOUNDS_UPSERT_THRESHOLD = 0.3
def _should_broadcast_clip_list_update(
    listed_key: str,
    round_key: str,
    start: float,
    end: float,
    confirm_status: str,
    *,
    listed_ids: dict[str, None],
    exported_ids: dict[str, None],
    refined_keys: set[str],
    listed_bounds: dict[str, tuple[float, float, str]],
    deleted_keys: dict[str, None] | None = None,
) -> str:
    """决定 list_only 路径是否广播 clip_queued。
    Returns
    -------
    ``"first"`` | ``"upsert"`` | ``"skip"``
    """
    if deleted_keys and listed_key in deleted_keys:
        return "skip"
    # 精修冻结键为 ``room:round_key`` 作用域（listed_key 即该形式）；
    # 兼容旧数据中可能残留的裸 round_key 冻结。
    if listed_key in refined_keys or round_key in refined_keys:
        return "skip"
    if listed_key in exported_ids:
        return "skip"
    if listed_key not in listed_ids:
        return "first"
    prev = listed_bounds.get(listed_key)
    if prev is None:
        return "upsert"
    prev_start, prev_end, prev_status = prev
    status_changed = (confirm_status or "") != (prev_status or "")
    bounds_changed = (
        abs(float(start) - float(prev_start)) >= _CLIP_BOUNDS_UPSERT_THRESHOLD
        or abs(float(end) - float(prev_end)) >= _CLIP_BOUNDS_UPSERT_THRESHOLD
    )
    if status_changed or bounds_changed:
        return "upsert"
    return "skip"
def _should_skip_continuous_scan_kick(
    state: dict[str, Any],
    scan_range: tuple[float, float],
    *,
    full_rescan: bool,
    use_ocr: bool,
    finalize: bool,
) -> bool:
    """同 scan_range 且 OCR 意图未变时跳过 kick；finalize 永不跳过。"""
    if finalize:
        return False
    # OCR/扫描失败后必须允许同窗重试，否则会永久卡在 skip-kick
    if state.get("last_scan_error"):
        return False
    phase = "full" if full_rescan else "incremental"
    return (
        state.get("scan_range") == scan_range
        and state.get("scan_phase") == phase
        and bool(state.get("refine_with_ocr")) == bool(use_ocr)
    )
def _is_timeout_scan_error(err: Any) -> bool:
    """识别扫描 TimeoutError（str() 常为空，须看 repr / 类型名）。"""
    if err is None:
        return False
    if isinstance(err, (TimeoutError, asyncio.TimeoutError)):
        return True
    text = err if isinstance(err, str) else repr(err)
    return "TimeoutError" in text
def _is_model_contract_error(err: Any) -> bool:
    text = err if isinstance(err, str) else repr(err)
    return "ModelContractError" in text
def _apply_scan_timeout_backoff(state: dict[str, Any]) -> None:
    """超时后记录失败计数；未覆盖窗口由拆分重试处理。"""
    failures = int(state.get("consecutive_scan_timeouts") or 0) + 1
    state["consecutive_scan_timeouts"] = failures
def _schedule_scan_timeout_retry(
    state: dict[str, Any],
    scan_range: tuple[float, float] | list[float],
    error: object,
) -> tuple[float, float] | None:
    """为超时窗口安排更小的重试，绝不通过推进游标跳过内容。
    每次超时将当前区间二分，重试任务只消费前半段；成功后游标自然推进，
    下一次正常预算会从该游标继续覆盖后半段。窗口小于最小值时保留原区间，
    由失败退避限制重试频率，但仍不能静默标记为已覆盖。
    """
    if not isinstance(scan_range, (list, tuple)) or len(scan_range) < 2:
        return None
    try:
        start = max(0.0, float(scan_range[0]))
        end = float(scan_range[1])
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    _apply_scan_timeout_backoff(state)
    state.setdefault("last_analyzed", 0.0)
    state["last_scan_error"] = str(error or "scan timeout")
    state["last_scan_error_at"] = time.time()
    span = end - start
    if span > _SCAN_MIN_RETRY_WINDOW_SEC:
        end = start + max(_SCAN_MIN_RETRY_WINDOW_SEC, span / 2.0)
    retry_range = (round(start, 3), round(end, 3))
    state["retry_scan_range"] = retry_range
    state["retry_scan_depth"] = int(state.get("retry_scan_depth", 0) or 0) + 1
    state["analysis_stage"] = "超时拆分重试"
    return retry_range
def _apply_scan_budget_degrade(
    state: dict[str, Any],
    *,
    scan_range: tuple[float, float],
    last_analyzed: float,
    use_ocr: bool,
) -> tuple[bool, tuple[float, float]]:
    """结果优先：任何情况下都不降级（不关 OCR、不缩窗），原样返回。"""
    return use_ocr, (float(scan_range[0]), float(scan_range[1]))
def _note_successful_scan_after_degrade(state: dict[str, Any]) -> None:
    """成功消费一次扫描后清除超时/拆分重试状态。"""
    state["consecutive_scan_timeouts"] = 0
    state.pop("retry_scan_range", None)
    state.pop("retry_scan_depth", None)
def _continuous_listed_clip_snapshot(task: dict[str, Any]) -> list[dict[str, Any]]:
    listed_clip_state = task.get("listed_clips") or {}
    if isinstance(listed_clip_state, dict):
        return [dict(item) for item in listed_clip_state.values() if isinstance(item, dict)]
    if isinstance(listed_clip_state, list):
        return [dict(item) for item in listed_clip_state if isinstance(item, dict)]
    return []
def _continuous_coverage_snapshot(task: dict[str, Any]) -> list[tuple[float, float]]:
    """Return the successful scan coverage without exposing mutable state.

    账本内部一律 tuple —— 与 `ContinuousFinalizationJob.coverage_ranges` 同形，
    也让 `merge_ranges` / `uncovered_ranges` 的类型声明真的成立。转成 list 是
    JSON 载荷边界的事（见 `continuous_finalization.to_payload`）。
    """
    ranges = task.get("coverage_ranges") or []
    result: list[tuple[float, float]] = []
    if isinstance(ranges, (list, tuple)):
        for item in ranges:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    start = float(item[0])
                    end = float(item[1])
                except (TypeError, ValueError):
                    continue
                if start >= 0.0 and end > start:
                    result.append((start, end))
    return merge_ranges(result)
def _refresh_audit_queue_state(task_state: dict[str, Any]) -> None:
    """刷新审计队列深度与交付差额状态。"""
    ocr_state = task_state.get("ocr_runtime_state") or {}
    pending = ocr_state.get("broadcast_pending_rounds") or []
    task_state["pending_queue_depth"] = len(pending)
    accepted = int(task_state.get("audit_accepted_count") or 0)
    delivered = int(task_state.get("audit_delivered_total") or 0)
    task_state["audit_delivery_gap"] = max(0, accepted - delivered)


def _record_continuous_scan_coverage(
    state: dict[str, Any],
    scan_range: object,
    *,
    final_duration: float | None = None,
) -> None:
    """Record a successful window without advancing coverage on failures."""
    if not isinstance(scan_range, (list, tuple)) or len(scan_range) < 2:
        return
    try:
        start = float(scan_range[0])
        end = float(scan_range[1])
    except (TypeError, ValueError):
        return
    if start < 0.0 or end <= start:
        return
    state["coverage_ranges"] = merge_ranges([
        *(_continuous_coverage_snapshot(state)),
        (start, end),
    ])
    if final_duration is not None:
        try:
            target = max(0.0, float(final_duration))
        except (TypeError, ValueError):
            target = 0.0
        state["coverage_complete"] = bool(
            target <= 0.0
            or not uncovered_ranges_for_state(state, target)
        )
    job_payload = state.get("finalization_job")
    if isinstance(job_payload, dict):
        try:
            job = FinalizationJob.from_dict(job_payload)
            job.add_coverage(start, end)
            state["finalization_job"] = job.to_dict()
            if job.source_path:
                save_finalization_job(job.source_path, state["finalization_job"])
        except (TypeError, ValueError) as exc:
            _log.warning("更新收尾 coverage 失败: %s", exc)
def uncovered_ranges_for_state(
    state: dict[str, Any],
    final_duration: float,
) -> list[tuple[float, float]]:
    """Return uncovered portions of a state ledger for status and gates."""
    return uncovered_ranges(
        ((item[0], item[1]) for item in _continuous_coverage_snapshot(state)),
        0.0,
        max(0.0, float(final_duration)),
        epsilon=2.0,
    )
def _lag_percentile(samples: list[float], percentile: float) -> float:
    """Return a deterministic nearest-rank percentile for lag telemetry."""
    if not samples:
        return 0.0
    ordered = sorted(max(0.0, float(item)) for item in samples)
    index = min(
        len(ordered) - 1,
        max(0, int(round((len(ordered) - 1) * float(percentile)))),
    )
    return ordered[index]
def _build_continuous_status_payload(
    task: dict[str, Any],
    *,
    room_id: str,
    recorded_duration: float | None = None,
    analysis_stage: str | None = None,
    phase: str | None = None,
    all_highlights: list | None = None,
    last_analyzed: float | None = None,
    current_dur: float | None = None,
    effective_interval: float | None = None,
    include_listed: bool = True,
) -> dict[str, Any]:
    """构造 continuous_analysis_status / GET 共用载荷。"""
    highlights = all_highlights if all_highlights is not None else task.get("highlights", [])
    analyzed = float(
        last_analyzed if last_analyzed is not None else task.get("last_analyzed", 0.0) or 0.0
    )
    rec_dur = float(
        recorded_duration
        if recorded_duration is not None
        else task.get("recorded_duration", analyzed) or 0.0
    )
    cur = float(current_dur if current_dur is not None else rec_dur)
    stage = analysis_stage if analysis_stage is not None else task.get("analysis_stage", "分析中")
    # confirmed_rounds 缺省必须是 0，禁止回退 len(highlights)
    confirmed = int(task.get("confirmed_rounds", 0) or 0)
    pending = int(task.get("pending_rounds", 0) or 0)
    if "pending_rounds" not in task and highlights:
        pending = max(0, len(highlights) - confirmed)
    finalizing = bool(task.get("finalizing") or phase == "finalizing")
    resolved_phase = phase or ("finalizing" if finalizing else "running")
    # 高频 tick 广播（include_listed=False）不带全量 listed_clips，仅 GET/恢复路径带权威快照，
    # 避免每 3s 序列化整个 clip 列表（前端不消费该字段，切片列表由 clip_queued 事件驱动）。
    listed_clips = _continuous_listed_clip_snapshot(task) if include_listed else []
    # 保留有限 lag 窗口，让 UI/日志能区分偶发尖峰和持续追不上；
    # 采样节流，避免状态广播本身产生大量写入。
    lag_sec = max(0.0, rec_dur - analyzed) if rec_dur else 0.0
    lag_history_raw = task.get("analysis_lag_history")
    lag_history = (
        [max(0.0, float(item)) for item in lag_history_raw if isinstance(item, (int, float))]
        if isinstance(lag_history_raw, list)
        else []
    )
    now_mono = time.monotonic()
    last_lag_sample = float(task.get("_last_lag_sample_mono", 0.0) or 0.0)
    if now_mono - last_lag_sample >= 1.0:
        lag_history = (lag_history + [lag_sec])[-120:]
        task["analysis_lag_history"] = lag_history
        task["_last_lag_sample_mono"] = now_mono
    runtime_state = task.get("ocr_runtime_state")
    broadcast_classifier = (
        runtime_state.get("broadcast_classifier")
        if isinstance(runtime_state, dict)
        else None
    )
    model_telemetry = getattr(broadcast_classifier, "telemetry", {})
    if not isinstance(model_telemetry, dict):
        model_telemetry = {}
    try:
        sample_interval = max(0.1, float(task.get("ocr_sample_interval", 1.0) or 1.0))
    except (TypeError, ValueError):
        sample_interval = 1.0
    sample_fps = round(1.0 / sample_interval, 2)
    provider = task.get("provider") or model_telemetry.get("provider")
    provider_warning = task.get("provider_warning") or model_telemetry.get("provider_warning")
    ocr_accel_status = get_ocr_accel_status()
    if ocr_accel_status.get("fallback_active"):
        ocr_warning = (
            "OCR accel fallback: requested "
            f"{ocr_accel_status.get('requested_accel')}, running on "
            f"{ocr_accel_status.get('effective_accel')} "
            f"({ocr_accel_status.get('fallback_reason') or 'unknown reason'})"
        )
        if not provider_warning:
            provider_warning = ocr_warning
        elif ocr_warning not in str(provider_warning):
            provider_warning = f"{provider_warning}; {ocr_warning}"
    # pending_rounds 已包含尚未完成 broadcast audit 的候选，不能再把
    # audit_queue_depth 直接相加，否则 UI 会把同一个候选计数两次。
    pending_review_count = max(
        pending,
        int(task.get("audit_queue_depth", 0) or 0),
        0,
    )
    delivery_gap = int(task.get("audit_delivery_gap", 0) or 0)
    if delivery_gap:
        last_gap_log = int(task.get("_last_audit_gap_log", -1) or -1)
        if last_gap_log != delivery_gap:
            refine_queue_depth = int(task.get("refine_result_queue_depth", 0) or 0)
            terminal_gap = bool(
                refine_queue_depth <= 0
                and not task.get("scan_running")
                and not task.get("refine_running")
                and (
                    task.get("completed")
                    or task.get("cancelled")
                    or task.get("finalization_state") == "completed"
                )
            )
            log_gap = _log.error if terminal_gap else _log.warning
            log_gap(
                "%s: room_id=%s, audit_terminal_total=%s, "
                "audit_accepted_count=%s, audit_delivered_total=%s, audit_delivery_gap=%s, "
                "pending_queue_depth=%s, refine_result_queue_depth=%s",
                (
                    "持续分析审计交付对账失败"
                    if terminal_gap
                    else "持续分析审计结果待主循环消费"
                ),
                room_id,
                task.get("audit_terminal_total", 0),
                task.get("audit_accepted_count", 0),
                task.get("audit_delivered_total", 0),
                delivery_gap,
                task.get("audit_queue_depth", 0),
                refine_queue_depth,
            )
            task["_last_audit_gap_log"] = delivery_gap
    if task.get("error") or task.get("last_scan_error"):
        quality_status = "error"
    elif pending_review_count > 0 or task.get("audit_rejected_count", 0):
        quality_status = "review"
    elif provider == "CPUExecutionProvider":
        quality_status = "degraded"
    else:
        quality_status = "normal"
    # stopping 阶段单独保留同一指标，便于识别收尾二次飙升。
    running = resolved_phase in ("running", "finalizing")
    payload: dict[str, Any] = {
        "running": running,
        "room_id": room_id,
        "target_room_ids": task.get("target_room_ids", []),
        "mode": task.get("mode", "scene"),
        "analyzed_duration": analyzed,
        "recorded_duration": rec_dur,
        "confirmed_rounds": confirmed,
        "pending_rounds": pending,
        "analysis_stage": stage,
        "total_highlights": len(highlights) if highlights is not None else 0,
        # Full authoritative snapshot: reconnecting/reloaded renderers reconcile
        # their ephemeral clip store instead of relying on one-shot broadcasts.
        "listed_clip_count": len(listed_clips),
        "phase": resolved_phase,
        "updated_at": time.time(),
        "scan_mode": task.get("scan_phase", "incremental"),
        "scan_range": (
            list(task.get("scan_range", (0.0, 0.0)))
            if isinstance(task.get("scan_range"), (list, tuple))
            else [0.0, 0.0]
        ),
        # 每轮扫描的实际输入范围，供状态栏明确提示本轮扫入/扫出位置。
        "scan_in_sec": task.get("scan_in_sec"),
        "scan_out_sec": task.get("scan_out_sec"),
        # 最近一次识别并入列（或待确认）的回合边界；无结果时为 null，不能
        # 复用旧值伪装成本轮新发现。
        "last_detected_in_sec": task.get("last_detected_in_sec"),
        "last_detected_out_sec": task.get("last_detected_out_sec"),
        "scan_timeout": task.get("scan_timeout", 120),
        "full_rescan": bool(task.get("full_rescan", False)),
        "refine_with_ocr": bool(task.get("refine_with_ocr", False)),
        "progress": (
            min(100.0, max(0.0, (analyzed / max(cur, 1.0)) * 100.0)) if cur else 0.0
        ),
        "scan_phase": "running" if task.get("scan_running") else task.get("scan_phase"),
        "scan_reason": "scanning" if task.get("scan_running") else task.get("scan_reason"),
        "planner": task.get("planner", "unknown"),
        "planned_new_media_sec": task.get("planned_new_media_sec"),
        "backlog_sec": task.get("backlog_sec", lag_sec),
        "requested_valorant_profile": task.get("requested_valorant_profile"),
        "profile_reason": task.get("profile_reason"),
        "profile_mismatch_warning": bool(task.get("profile_mismatch_warning", False)),
        "profile_warning_message": task.get("profile_warning_message", ""),
        "scan_elapsed_sec": (
            round(time.monotonic() - task.get("_scan_start_mono", time.monotonic()), 1)
            if task.get("scan_running")
            else 0
        ),
        "scan_wall_sec": task.get("last_scan_wall_sec"),
        "scan_throughput": task.get("last_scan_throughput"),
        "gross_scanned_sec": task.get("gross_scanned_sec"),
        "newly_covered_sec": task.get("newly_covered_sec"),
        "gross_scan_throughput": task.get("gross_scan_throughput"),
        "net_coverage_throughput": task.get("net_coverage_throughput"),
        "net_coverage_throughput_history": list(
            task.get("net_coverage_throughput_history") or []
        ),
        "lag_delta_sec": task.get("lag_delta_sec"),
        "lag_slope": task.get("lag_slope"),
        "audit_queue_depth": task.get("audit_queue_depth", 0),
        "audit_accepted_count": task.get("audit_accepted_count", 0),
        "audit_rejected_count": task.get("audit_rejected_count", 0),
        "audit_manual_review_count": task.get("audit_manual_review_count", 0),
        "audit_terminal_total": task.get("audit_terminal_total", 0),
        "audit_delivered_total": task.get("audit_delivered_total", 0),
        "audit_delivery_gap": task.get("audit_delivery_gap", 0),
        "pending_queue_depth": task.get("audit_queue_depth", 0),
        "refine_result_queue_depth": task.get("refine_result_queue_depth", 0),
        "finalization_pending_jobs": int(
            bool(
                task.get("finalization_job_id")
                and not task.get("completed")
            )
        ),
        "last_audit_rejection": task.get("last_audit_rejection"),
        "backlog_mode": task.get("backlog_mode", "realtime"),
        "scan_running": bool(task.get("scan_running", False)),
        "valorant_profile": task.get("valorant_profile"),
        "finalizing": finalizing,
        "completed": bool(task.get("completed", False)),
        "status": task.get("status", "running"),
        "analysis_lag_sec": lag_sec,
        "analysis_lag_median_sec": round(_lag_percentile(lag_history, 0.50), 2),
        "analysis_lag_p90_sec": round(_lag_percentile(lag_history, 0.90), 2),
        "analysis_lag_max_sec": round(max(lag_history, default=lag_sec), 2),
        "analysis_lag_sample_count": len(lag_history),
        "analysis_backlog_sec": max(
            0.0,
            float(task.get("analysis_backlog_sec", lag_sec) or lag_sec),
        ),
        "realtime_fast_mode": bool(task.get("realtime_fast_mode", False)),
        "scan_cycle_sec": float(task.get("scan_cycle_sec", 0.0) or 0.0),
        "last_scan_wall_sec": float(task.get("last_scan_wall_sec", 0.0) or 0.0),
        "scan_throughput_history": [
            float(item)
            for item in (task.get("scan_throughput_history") or [])
            if isinstance(item, (int, float))
        ],
        "sample_fps": sample_fps,
        "model_version": task.get("model_version") or model_telemetry.get("model_version"),
        "provider": provider,
        "provider_warning": provider_warning,
        "ocr_accel_status": ocr_accel_status,
        "last_model_inference_frames": int(
            model_telemetry.get("last_model_inference_frames", 0) or 0
        ),
        "model_inference_frames_total": int(
            model_telemetry.get("model_inference_frames_total", 0) or 0
        ),
        "model_infer_fps": float(model_telemetry.get("model_infer_fps", 0.0) or 0.0),
        "model_infer_ms_p50": float(model_telemetry.get("model_infer_ms_p50", 0.0) or 0.0),
        "model_infer_ms_p90": float(model_telemetry.get("model_infer_ms_p90", 0.0) or 0.0),
        "pending_review_count": pending_review_count,
        "analysis_quality_status": quality_status,
        "analysis_lag_phase": resolved_phase,
        # 多房间同步详细错误（P3: 多房间同步详细错误）
        "mapping_error": task.get("mapping_error"),
        "last_scan_error": task.get("last_scan_error"),
        "degraded_mode": task.get("degraded_mode"),
        "consecutive_scan_timeouts": int(task.get("consecutive_scan_timeouts", 0) or 0),
        "coverage_ranges": _continuous_coverage_snapshot(task),
        "coverage_uncovered_ranges": [
            list(item)
            for item in uncovered_ranges_for_state(task, rec_dur)
        ],
        "coverage_complete": bool(task.get("coverage_complete", False)),
        "finalization_job_id": task.get("finalization_job_id"),
        "finalization_state": (
            "completed"
            if task.get("completed")
            else (
                "finalizing"
                if finalizing
                else (
                    "checkpoint_saved"
                    if task.get("finalization_job_id")
                    else None
                )
            )
        ),
        "finalization_full_rescan": bool(task.get("finalization_full_rescan", False)),
        "finalization_full_rescan_started": bool(
            task.get("finalization_full_rescan_started", False)
        ),
    }
    # 纯 OCR/尚未启动视觉审计时，不要向前端发一组全是 None/0 的模型字段；
    # broadcast classifier 真正加载后再提供完整遥测，避免误显示“模型已运行”。
    if not (
        model_telemetry.get("model_version")
        or model_telemetry.get("provider")
        or model_telemetry.get("model_inference_frames_total")
    ):
        for _key in (
            "model_version",
            "provider",
            "provider_warning",
            "last_model_inference_frames",
            "model_inference_frames_total",
            "model_infer_fps",
            "model_infer_ms_p50",
            "model_infer_ms_p90",
        ):
            if _key == "provider_warning" and ocr_accel_status.get("fallback_active"):
                continue
            payload.pop(_key, None)
    if task.get("shadow_mode"):
        payload["shadow_mode"] = True
        payload["shadow_rounds_detected"] = int(task.get("shadow_rounds_detected", 0) or 0)
        payload["shadow_listable_rounds"] = int(task.get("shadow_listable_rounds", 0) or 0)
        payload["shadow_vision_confirmed"] = int(task.get("shadow_vision_confirmed", 0) or 0)
    if effective_interval is not None:
        payload["effective_interval"] = effective_interval
    if include_listed:
        payload["listed_clips"] = listed_clips
    return payload
def _merge_round_windows(
    existing: list[dict[str, Any]],
    window_rounds: list[dict[str, Any]],
    overlap_tol: float = 5.0,
) -> list[dict[str, Any]]:
    """Merge Valorant incremental window rounds with stable prior rounds.
    Window analysis may shift the same round by several seconds as the local
    audio threshold changes. If a new window round substantially overlaps an
    existing one, treat it as the newer boundary for that same round rather
    than keeping both.
    """
    if not existing:
        merged = [dict(item) for item in window_rounds]
        for item in merged:
            item.setdefault("round_key", _valorant_round_key(item))
        return merged
    if not window_rounds:
        return [dict(item) for item in existing]
    def _span(item: dict[str, Any]) -> tuple[float, float]:
        try:
            return float(item.get("start", 0.0)), float(item.get("end", 0.0))
        except (TypeError, ValueError):
            return 0.0, 0.0
    # OCR 回合优先：后续纯音频/full_round 不得覆盖；对照实测 round-000033 被吃掉。
    window_use: list[dict[str, Any]] = []
    superseded_old_keys: set[str] = set()
    for new in window_rounds:
        new_item = dict(new)
        new_start, new_end = _span(new_item)
        replaced_confirmed = False
        for old in existing:
            old_start, old_end = _span(old)
            if min(old_end, new_end) - max(old_start, new_start) <= overlap_tol:
                continue
            if old.get("round_key") and not new_item.get("round_key"):
                new_item["round_key"] = old["round_key"]
            old_hybrid = _is_ocr_round(old) or _is_listable_ocr_round(old)
            new_hybrid = _is_ocr_round(new_item) or _is_listable_ocr_round(new_item)
            if old_hybrid and not new_hybrid:
                replaced_confirmed = True
                break
            if new_hybrid or not old_hybrid:
                # 保护已有完整 OCR 入点：后一截断窗口（如从 219s 开始扫描）的晚入点（217s）
                # 绝不能覆盖已有 OCR 回合更早且更完整的合法入点（200s）。
                # 但对于超大回合切分出来的子块（split_from_oversize），绝不能反向拉伸回父回合起点。
                if (
                    old_hybrid
                    and not new_item.get("split_from_oversize")
                    and old_start < new_start - 3.0
                    and old_end - old_start >= 10.0
                ):
                    new_item["start"] = old_start
                    if old.get("start_by"):
                        new_item["start_by"] = old["start_by"]
                # 保护已有出点：如果旧出点已是真准备阶段确认，新出点是降级 open_tail，保留旧出点
                if (
                    old.get("end_by") == "next_prep"
                    and new_item.get("end_by") in ("open_tail", "next_combat")
                    and old_end > new_item.get("start", 0.0) + 10.0
                ):
                    new_item["end"] = old_end
                    new_item["end_by"] = old["end_by"]
                    new_item["confirm_status"] = old.get("confirm_status", new_item.get("confirm_status"))
                key = str(old.get("round_key") or "")
                if key:
                    superseded_old_keys.add(key)
                else:
                    superseded_old_keys.add(_valorant_round_key(old))
        if not replaced_confirmed:
            window_use.append(new_item)
    kept: list[dict[str, Any]] = []
    for old in existing:
        old_key = str(old.get("round_key") or _valorant_round_key(old))
        if old_key in superseded_old_keys:
            continue
        old_start, old_end = _span(old)
        overlaps_window = False
        for new in window_use:
            new_start, new_end = _span(new)
            if min(old_end, new_end) - max(old_start, new_start) > overlap_tol:
                overlaps_window = True
                break
        if not overlaps_window:
            kept.append(dict(old))
    merged = sorted(
        kept + window_use,
        key=lambda item: _span(item)[0],
    )
    for item in merged:
        item.setdefault("round_key", _valorant_round_key(item))
    # 相邻微重叠修整：优先截断前段出点至后段入点，绝不推后后段入点（防止吃掉后段交战）
    cleaned: list[dict[str, Any]] = []
    for item in merged:
        start, end = _span(item)
        if end - start < 5.0:
            continue
        if cleaned:
            prev_start, prev_end = _span(cleaned[-1])
            if start < prev_end:
                if end <= prev_end + overlap_tol:
                    continue
                # 前段出点越过了后段入点：截断前段出点至后段入点
                cleaned[-1]["end"] = round(start, 3)
                if float(cleaned[-1]["end"]) - float(cleaned[-1]["start"]) < 5.0:
                    cleaned.pop()
        cleaned.append(dict(item))
    return cleaned
def _round_lists_changed(
    prev: list[dict[str, Any]],
    current: list[dict[str, Any]],
    tol: float = 0.5,
) -> bool:
    if len(prev) != len(current):
        return True
    for old, new in zip(prev, current, strict=False):
        try:
            old_start = float(old.get("start", 0.0))
            old_end = float(old.get("end", 0.0))
            new_start = float(new.get("start", 0.0))
            new_end = float(new.get("end", 0.0))
        except (TypeError, ValueError):
            return True
        if abs(old_start - new_start) > tol or abs(old_end - new_end) > tol:
            return True
    return False
def _continuous_valorant_refine_with_ocr(*args, **kwargs):
    """纯 OCR 路径恒开 OCR；保留恒 False 契约（无 legacy OCR refine 开关）。"""
    return False
def _finalize_scan_timeout(
    duration_sec: float,
    attempt: int = 1,
    *,
    is_broadcast: bool = False,
) -> int:
    """全文件 OCR 收尾超时（秒）。
    实测约 10 分钟录像 OCR 精修需 ~3 分钟；旧公式 ``dur/180*12+90``
    对 614s 只给 ~130s，会 TimeoutError 丢弃结果并把状态卡在「收尾中」。
    broadcast（赛事/二路）模式实测吞吐仅 ~1.1x 实时，需按每分钟录像 60s 预算，
    防止 16 分钟全量扫描在 589s 就被打断。
    """
    dur = max(1.0, float(duration_sec))
    try:
        attempt_n = max(1, int(attempt))
    except (TypeError, ValueError):
        attempt_n = 1
    if is_broadcast:
        # 每分钟录像 60s 预算 + 240s 基线；重试加 180s；上限 2400s
        base = int(dur / 60.0 * 60.0 + 240.0) + (attempt_n - 1) * 180
        return int(min(2400, max(360, base)))
    # 每分钟录像约 25s 预算 + 180s 基线；重试再加 120s；夹在 5–30 分钟
    base = int(dur / 60.0 * 25.0 + 180.0) + (attempt_n - 1) * 120
    return int(min(1800, max(300, base)))
def _clamp_post_stop_duration(
    probed_dur: float,
    last_recording_wallclock: float,
    *,
    slack_sec: float = _POST_STOP_DURATION_SLACK_SEC,
) -> float:
    """停录后钳制虚高 probe/码率估算时长，避免 finalize open_tail 出点飞到未来。"""
    probed = max(0.0, float(probed_dur or 0.0))
    wall = max(0.0, float(last_recording_wallclock or 0.0))
    slack = max(0.0, float(slack_sec))
    if wall > 0.0 and probed > wall + slack:
        return wall
    return probed
def _window_scan_timeout(*args, **kwargs):
    """兼容 tests/test_continuous_analysis_guards.py。"""
    from lsc.analyzer.valorant_plugin import window_scan_timeout
    return window_scan_timeout(*args, **kwargs)
def _continuous_valorant_scan_budget(*args, **kwargs):
    """兼容 tests/test_continuous_analysis_guards.py。"""
    from lsc.analyzer.valorant_plugin import compute_valorant_scan_budget
    return compute_valorant_scan_budget(*args, **kwargs)


def _consume_broadcast_audit_outcome(
    pending: list[dict[str, Any]],
    candidate_index: int,
    outcome: Any,
    produced_audited: list[dict[str, Any]],
    task_state: dict[str, Any],
    *,
    current_duration: float,
    broadcast: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """Consume one audit outcome with durable-before-remove ordering."""
    if candidate_index < 0 or candidate_index >= len(pending):
        return False
    status = str(getattr(outcome, 'status', 'pending') or 'pending').lower()
    candidate_raw = getattr(outcome, 'candidate', pending[candidate_index])
    candidate = (
        dict(candidate_raw)
        if isinstance(candidate_raw, dict)
        else dict(pending[candidate_index])
    )
    reason = str(getattr(outcome, 'reason', 'unknown') or 'unknown')
    if status in {'accepted', 'manual_review'}:
        # Delivery is the commit point.  It must happen before pending.pop().
        queued = _enqueue_refine_result(
            task_state,
            candidate,
            outcome=status,
        )
        pending.pop(candidate_index)
        runtime_state = task_state.get("ocr_runtime_state")
        if isinstance(runtime_state, dict):
            runtime_state["broadcast_pending_rounds"] = list(pending)
            _persist_refine_result_queue(task_state)
        if queued:
            produced_audited.append(candidate)
        return True
    if status == 'rejected':
        pending.pop(candidate_index)
        task_state['audit_terminal_total'] = int(
            task_state.get('audit_terminal_total') or 0
        ) + 1
        task_state['audit_rejected_count'] = int(
            task_state.get('audit_rejected_count') or 0
        ) + 1
        task_state['last_audit_rejection'] = {
            'start': float(candidate.get('start') or 0.0),
            'end': float(candidate.get('end') or 0.0),
            'reason': reason,
        }
        _record_terminal_candidate_state(task_state, candidate, status)
        # 拒绝终态必须同步从权威切片快照移除并广播，否则已入列的 pending
        # 切片会残留到前端与剪映草稿（旧切片混入根因之一）
        removed_listed = _prune_rejected_listed_clips(task_state, candidate)
        for listed_key in removed_listed:
            listed_room = str(listed_key).split(':', 1)[0]
            if broadcast is not None:
                broadcast({
                    'type': 'clip_confirm_status',
                    'data': {
                        'room_id': listed_room,
                        'round_key': _valorant_round_key(candidate),
                        'confirm_status': 'rejected',
                        'start': round(float(candidate.get('start') or 0.0), 1),
                        'end': round(float(candidate.get('end') or 0.0), 1),
                        'reason': reason,
                    },
                })
        _log.info(
            "精修候选终态: room_id=%s, recording_id=%s, round_key=%s, "
            "candidate_state_before=%s, audit_outcome=rejected, delivery_state=not_required, "
            "listed_state_after=%s, elapsed_sec=%.3f",
            task_state.get('room_id', ''),
            task_state.get('recording_id', ''),
            _valorant_round_key(candidate),
            candidate.get('broadcast_audit') or 'unknown',
            'not_listed' if not removed_listed else f'removed:{len(removed_listed)}',
            max(0.0, time.time() - float(task_state.get('refine_started_at') or time.time())),
        )
        return True

    pending[candidate_index].update(candidate)
    pending[candidate_index]['_last_audit_dur'] = float(current_duration)
    return False


def _consume_broadcast_audit_outcome_batch(
    pending: list[dict[str, Any]],
    candidate_index: int,
    outcomes: list[Any],
    produced_audited: list[dict[str, Any]],
    task_state: dict[str, Any],
    *,
    current_duration: float,
    broadcast: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """批量消费单个候选产生的全部审计 outcome（超长分裂感知）。

    ``audit_broadcast_rounds_with_outcomes`` 对超长候选分裂后会一次返回多个
    outcome（每个子候选一个）。本函数：
      - accepted/manual_review：追加到可靠结果队列与 produced_audited；
      - rejected：计入拒绝统计；
      - 非终态（pending_lookahead）：以自身 start 为主键写回 pending，等待下
        一审计周期续扫（audit_cache 保证不重复抽帧）；
      - 全部为终态时弹出原 pending 槽位。
    返回 True 表示候选已完全定稿（可推进审计配额），False 表示仍有非终态
    子候选待后视窗口，本周期应暂停。
    """
    if candidate_index < 0 or candidate_index >= len(pending):
        return False
    original = pending[candidate_index]
    slot_open = True
    rejected_count = 0
    terminal_all = True
    for outcome in outcomes or []:
        status = str(getattr(outcome, 'status', 'pending') or 'pending').lower()
        candidate_raw = getattr(outcome, 'candidate', original)
        candidate = (
            dict(candidate_raw)
            if isinstance(candidate_raw, dict)
            else dict(original)
        )
        reason = str(getattr(outcome, 'reason', 'unknown') or 'unknown')
        if status in {'accepted', 'manual_review'}:
            # The queue write is intentionally before removing the source slot.
            # A later TimeoutError/refine_abort can therefore only leave a
            # duplicate pending item, never lose an accepted result.
            if _enqueue_refine_result(
                task_state,
                candidate,
                outcome=status,
            ):
                produced_audited.append(candidate)
            continue
        if status == 'rejected':
            rejected_count += 1
            task_state['audit_terminal_total'] = int(
                task_state.get('audit_terminal_total') or 0
            ) + 1
            task_state['last_audit_rejection'] = {
                'start': float(candidate.get('start') or 0.0),
                'end': float(candidate.get('end') or 0.0),
                'reason': reason,
            }
            _record_terminal_candidate_state(task_state, candidate, status)
            # 拒绝终态必须同步从权威切片快照移除并广播（与单 outcome 路径一致）
            removed_listed = _prune_rejected_listed_clips(task_state, candidate)
            for listed_key in removed_listed:
                listed_room = str(listed_key).split(':', 1)[0]
                if broadcast is not None:
                    broadcast({
                        'type': 'clip_confirm_status',
                        'data': {
                            'room_id': listed_room,
                            'round_key': _valorant_round_key(candidate),
                            'confirm_status': 'rejected',
                            'start': round(float(candidate.get('start') or 0.0), 1),
                            'end': round(float(candidate.get('end') or 0.0), 1),
                            'reason': reason,
                        },
                    })
            _log.info(
                "精修候选终态: room_id=%s, recording_id=%s, round_key=%s, "
                "candidate_state_before=%s, audit_outcome=rejected, delivery_state=not_required, "
                "listed_state_after=%s, elapsed_sec=%.3f",
                task_state.get('room_id', ''),
                task_state.get('recording_id', ''),
                _valorant_round_key(candidate),
                candidate.get('broadcast_audit') or 'unknown',
                'not_listed' if not removed_listed else f'removed:{len(removed_listed)}',
                max(0.0, time.time() - float(task_state.get('refine_started_at') or time.time())),
            )
            continue
        # 非终态（pending_lookahead）：保留在原槽或重新入队，等待续扫
        terminal_all = False
        candidate['_last_audit_dur'] = float(current_duration)
        if slot_open:
            pending[candidate_index] = candidate
            slot_open = False
        else:
            pending.append(candidate)
    if slot_open:
        # 全部 outcome 均为终态：弹出原槽位
        pending.pop(candidate_index)
    runtime_state = task_state.get("ocr_runtime_state")
    if isinstance(runtime_state, dict):
        runtime_state["broadcast_pending_rounds"] = list(pending)
        _persist_refine_result_queue(task_state)
    if rejected_count:
        task_state['audit_rejected_count'] = int(
            task_state.get('audit_rejected_count') or 0
        ) + rejected_count
    return terminal_all


def _deliver_audit_outcomes_on_cancel(
    sink: list[Any],
    pending: list[dict[str, Any]],
    candidate_index: int,
    produced_audited: list[dict[str, Any]],
    task_state: dict[str, Any],
    *,
    current_duration: float,
    broadcast: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """审计被中止（超预算/抢占/停止）时交付已定稿结论。

    只有 ``rejected`` 是必须立刻生效的终态——它要把已经入列的脏切片剪掉，否则
    用户列表会长期停留"未审计粗边界"（纯回放片段、跨回合超长片段）。
    ``accepted``/``manual_review`` 在预算耗尽时不下发：它们必须伴随入点密扫
    边界，交由下一轮由审计缓存复现后走完整路径（保持"accepted 必带密扫"的
    既有不变量）。被降级项以 pending 回写，保证消费端不会把残缺批次当成整批
    终态而弹掉槽位（未审计的子候选不得静默丢弃）。
    """
    outcomes = [item for item in (sink or []) if item is not None]
    if not outcomes:
        return 0
    from lsc.analyzer.valorant_broadcast import BroadcastAuditOutcome

    deliverable: list[Any] = []
    rejected = 0
    for outcome in outcomes:
        status = str(getattr(outcome, 'status', '') or '').lower()
        candidate = getattr(outcome, 'candidate', None)
        if status == 'rejected':
            deliverable.append(outcome)
            rejected += 1
        elif isinstance(candidate, dict):
            deliverable.append(BroadcastAuditOutcome(
                status='pending',
                candidate=dict(candidate),
                reason='cancelled_retry',
                retry_after_duration=float(current_duration),
            ))
    if not deliverable:
        return 0
    _consume_broadcast_audit_outcome_batch(
        pending,
        candidate_index,
        deliverable,
        produced_audited,
        task_state,
        current_duration=current_duration,
        broadcast=broadcast,
    )
    if rejected:
        _log.warning(
            "边界审计被中止，已定稿拒绝结论照常交付: room_id=%s, rejected=%d, 其余留队续扫",
            task_state.get('room_id', ''),
            rejected,
        )
    return len(deliverable)


def _continuous_scan_metrics(
    *,
    scan_in: float,
    scan_out: float,
    analyzed_before: float,
    analyzed_after: float,
    recorded_before: float,
    recorded_after: float,
    scan_wall_sec: float,
) -> dict[str, float]:
    """Calculate gross scan cost separately from net coverage progress."""
    wall = max(0.0, float(scan_wall_sec))
    gross = max(0.0, float(scan_out) - float(scan_in))
    newly_covered = max(0.0, float(analyzed_after) - float(analyzed_before))
    backlog_before = max(0.0, float(recorded_before) - float(analyzed_before))
    backlog_after = max(0.0, float(recorded_after) - float(analyzed_after))
    lag_delta = backlog_after - backlog_before
    return {
        'gross_scanned_sec': round(gross, 3),
        'newly_covered_sec': round(newly_covered, 3),
        'gross_scan_throughput': round(gross / wall, 3) if wall > 0.0 else 0.0,
        'net_coverage_throughput': (
            round(newly_covered / wall, 3) if wall > 0.0 else 0.0
        ),
        'backlog_before_sec': round(backlog_before, 3),
        'backlog_after_sec': round(backlog_after, 3),
        'lag_delta_sec': round(lag_delta, 3),
        'lag_slope': round(lag_delta / wall, 3) if wall > 0.0 else 0.0,
    }


def _continuous_throughput_history(task_state: dict[str, Any]) -> list[float]:
    """Prefer net coverage history; fall back to legacy gross history."""
    net = [
        float(value)
        for value in (task_state.get('net_coverage_throughput_history') or [])
        if float(value) > 0.0
    ]
    if net:
        return net[-5:]
    return [
        float(value)
        for value in (task_state.get('scan_throughput_history') or [])
        if float(value) > 0.0
    ][-5:]


def _count_broadcast_ready_candidates(
    pending: list[dict[str, Any]],
    current_dur: float,
) -> int:
    """Count candidates whose lookahead rear-window is fully recorded.

    Mirrors the ready/probe classification used by the refine worker: a ready
    candidate can be finalized with the evidence already on disk, so it should
    not be starved merely because coarse coverage is still catching up.
    """
    count = 0
    try:
        duration = float(current_dur or 0.0)
    except (TypeError, ValueError):
        return 0
    for candidate in pending:
        if not isinstance(candidate, dict):
            continue
        try:
            end = float(candidate.get("end", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if candidate.get("_audit_continue_ready"):
            count += 1
            continue
        has_strong = candidate.get("result_ts") is not None or str(
            candidate.get("end_by", "") or ""
        ).lower() in ("buy_phase", "next_prep")
        needed = 25.0 if has_strong else 40.0
        if duration >= end + needed:
            count += 1
    return count


def _should_run_broadcast_refine(
    backlog_sec: float,
    *,
    finalizing: bool = False,
    pending_count: int = 0,
    refine_elapsed_sec: float = 0.0,
    ready_count: int = 0,
) -> bool:
    """Allow bounded broadcast refinement without blocking coarse coverage.

    Coarse OCR is the only stage that advances the continuous-analysis
    coverage cursor. Refinement has an independent async slot and uses the
    shared ONNX resource only for one bounded candidate step, so pending
    candidates must not keep refinement enabled while the recorder is already
    behind. However, a candidate whose full rear-window is already recorded
    must be allowed to finalize even during catch-up; otherwise audit can be
    starved forever behind an ever-growing backlog.
    """
    if finalizing:
        return True
    if float(refine_elapsed_sec) >= _BCAST_REFINE_KEEP_MAX_SEC:
        return False
    if int(ready_count or 0) > 0 and int(pending_count or 0) > 0:
        return True
    return bool(float(backlog_sec) <= _BCAST_REFINE_KEEP_LAG_SEC)


def _live_first_enabled() -> bool:
    """直播沿优先（P1-5）总开关：默认开，env 显式关闭即退回旧口径。"""
    return os.environ.get(_LIVE_FIRST_ENV, "").strip().lower() not in {
        "0", "false", "off", "no",
    }


def _continuous_tail_lag_sec(
    state: dict[str, Any] | None,
    current_dur: float,
) -> float | None:
    """文件尾 - 「已覆盖到的最右端」；读不出覆盖账本时返回 None（= 不插队）。

    用覆盖账本（而不是主游标）算滞后：游标只表示「从 0 连续回填到哪里」。
    直播沿插队后游标故意不推进，两者从此不同（见 P1-5 设计注释）。
    """
    if not isinstance(state, dict):
        return None
    try:
        target = max(0.0, float(current_dur or 0.0))
    except (TypeError, ValueError):
        return None
    if target <= 0.0:
        return None
    covered_end = 0.0
    for item in _continuous_coverage_snapshot(state):
        try:
            covered_end = max(covered_end, float(item[1]))
        except (TypeError, ValueError, IndexError):
            continue
    return max(0.0, target - covered_end)


def _reset_ocr_runtime_for_noncontiguous_window(
    state: dict[str, Any] | None,
    scan_start: float,
) -> bool:
    """窗口不连续时重置 OCR 跨窗状态（FSM / 锚点 / 计时器外推 / last_processed_ts）。

    两个理由（沿用收尾短尾续扫的既有做法）：
      1. last_processed_ts 只增不减：从直播沿跳回中间缺口时，回填窗的帧会被全部
         当成「已处理过」过滤掉 —— 扫描「成功但零回合」，缺口被误标已覆盖；
      2. 相位连续性跨越大段未扫区时无效：残留的开回合会把缺口两头的画面拼成
         一条几千秒的假回合。
    返回是否实际重置。
    """
    if not isinstance(state, dict):
        # 本函数末尾要往 state 里写 `ocr_runtime_reset_at`，必须先确定它是 dict。
        return False
    runtime_state = state.get("ocr_runtime_state")
    if not isinstance(runtime_state, dict):
        return False
    try:
        runtime_state["last_processed_ts"] = float(scan_start)
    except (TypeError, ValueError):
        return False
    runtime_state.pop("ocr_fsm", None)
    runtime_state.pop("combat_anchor", None)
    runtime_state.pop("combat_cand_ts", None)
    runtime_state.pop("last_timer", None)
    runtime_state.pop("last_timer_ts", None)
    runtime_state.pop("last_raw_timer", None)
    runtime_state.pop("last_raw_ts", None)
    state["ocr_runtime_reset_at"] = round(float(scan_start), 3)
    return True


def _audit_step_media_sec(backlog_sec: float | None) -> float:
    """单微步骤的媒体预算：低滞后时放大步长（少步数），滞后大时退回保守步长。

    步长只影响「一个批次能推进多少媒体」，不影响任何判据：审计内部按窗口累计
    样本，步与步之间由 audit_cache / FrameProvider 续跑（已实现的语义）。
    """
    if backlog_sec is None:
        # 读不出滞后 = 不知道粗扫紧不紧 => 保守步长
        return float(_BCAST_REFINE_STEP_MEDIA_SEC)
    try:
        backlog = max(0.0, float(backlog_sec))
    except (TypeError, ValueError):
        # 脏值同上：宁可多几步，也不要在粗扫吃紧时放大单步开销
        return float(_BCAST_REFINE_STEP_MEDIA_SEC)
    if backlog <= _BCAST_REFINE_RELAXED_MEDIA_BACKLOG_SEC:
        return float(_BCAST_REFINE_STEP_MEDIA_RELAXED_SEC)
    return float(_BCAST_REFINE_STEP_MEDIA_SEC)


def _audit_batch_quota(
    backlog_sec: float | None,
    *,
    pending_count: int = 0,
    ready_count: int = 0,
) -> int:
    """单批次允许定稿几条候选：滞后越小给得越多（滞后大时优先保 coverage）。"""
    if int(ready_count or 0) <= 0 or int(pending_count or 0) <= 0:
        return 1
    if backlog_sec is None:
        # 读不出滞后时只给最小配额（放量必须有明确的「粗扫不紧」证据）
        return 1
    try:
        backlog = max(0.0, float(backlog_sec))
    except (TypeError, ValueError):
        return 1
    if backlog > _REFINE_PREEMPT_BACKLOG_SEC:
        return 1
    if backlog > _BCAST_REFINE_MULTI_QUOTA_BACKLOG_SEC:
        return 2
    return max(1, min(int(_BCAST_REFINE_MAX_QUOTA), int(ready_count)))


def _audit_step_estimate(task_state: dict[str, Any] | None) -> float:
    """实测步耗时估计（EMA）：没有实测值时用保守种子。"""
    if not isinstance(task_state, dict):
        return float(_BCAST_REFINE_STEP_EST_SEED_SEC)
    try:
        value = float(task_state.get('audit_step_elapsed_ema') or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0.0:
        return float(_BCAST_REFINE_STEP_EST_SEED_SEC)
    return value


def _audit_step_estimate_update(task_state: dict[str, Any] | None, elapsed_sec: float) -> float:
    """把一次微步骤的实测墙钟写进 EMA（批次是否再放一步据此决定）。"""
    try:
        elapsed = max(0.0, float(elapsed_sec or 0.0))
    except (TypeError, ValueError):
        elapsed = 0.0
    if not isinstance(task_state, dict) or elapsed <= 0.0:
        return elapsed
    try:
        previous = float(task_state.get('audit_step_elapsed_ema') or 0.0)
    except (TypeError, ValueError):
        previous = 0.0
    if previous <= 0.0:
        ema = elapsed
    else:
        alpha = float(_BCAST_REFINE_STEP_EST_ALPHA)
        ema = previous * (1.0 - alpha) + elapsed * alpha
    task_state['audit_step_elapsed_ema'] = round(ema, 3)
    return ema


def _audit_batch_has_budget(
    *,
    elapsed_sec: float,
    steps_done: int,
    step_est_sec: float,
    batch_max_sec: float | None = None,
    max_steps: int | None = None,
) -> bool:
    """本批次是否还放得下一个微步骤（步数硬上限 + 实测步耗时预估，双保险）。"""
    limit_steps = int(_BCAST_REFINE_MAX_STEPS if max_steps is None else max_steps)
    if int(steps_done or 0) >= limit_steps:
        return False
    if int(steps_done or 0) <= 0:
        return True
    budget = float(_BCAST_REFINE_BATCH_MAX_SEC if batch_max_sec is None else batch_max_sec)
    try:
        elapsed = max(0.0, float(elapsed_sec or 0.0))
        estimate = max(1.0, float(step_est_sec or 0.0))
    except (TypeError, ValueError):
        return False
    # 留 1.25 倍余量：宁可少放一步，也不要让一步跨过批次的硬墙钟边界
    return elapsed + estimate * 1.25 <= budget


def _select_scan_window(
    analyzer: Any,
    plan_state: dict[str, Any],
    current_dur: float,
    pressure: dict[str, Any] | None,
    retry_range: tuple[float, float] | list[float] | None = None,
    *,
    finalize: bool = False,
) -> tuple[tuple[float, float], bool, int, bool, str]:
    """计算持续分析的扫描窗口（单点预算入口，消除二次覆盖）。
    正常路径仅调用一次插件的 plan_scan_window()，使吞吐历史和自适应
    追赶预算生效，禁止再次被兼容预算覆盖。
    返回: (scan_range, use_ocr_this_tick, scan_timeout, full_rescan, scan_reason)
    """
    last_analyzed = float(plan_state.get('last_analyzed', 0.0) or 0.0)
    # 1. 超时重试窗口：优先级最高（finalize 阶段由外部收尾逻辑覆盖）
    if (
        isinstance(retry_range, (list, tuple))
        and len(retry_range) >= 2
        and float(retry_range[1]) > float(retry_range[0])
        and not finalize
    ):
        scan_range = (
            round(max(0.0, float(retry_range[0])), 3),
            round(float(retry_range[1]), 3),
        )
        use_ocr = True
        scan_timeout = _window_scan_timeout(
            scan_range[1] - scan_range[0],
            use_ocr=True,
        )
        full_rescan = False
        scan_reason = 'timeout_retry'
        return scan_range, use_ocr, scan_timeout, full_rescan, scan_reason
    # 2. 正常路径：自适应插件规划
    if hasattr(analyzer, 'plan_scan_window') and getattr(analyzer.capabilities(), 'realtime_continuous', False):
        window = analyzer.plan_scan_window(plan_state, current_dur, pressure or {})
        scan_range = (float(window.start_sec), float(window.end_sec))
        use_ocr = bool(window.use_ocr)
        scan_timeout = int(window.timeout_sec)
        full_rescan = bool(plan_state.get('full_rescan', last_analyzed <= 0.0))
        new_media = max(0.0, scan_range[1] - last_analyzed)
        backlog = max(0.0, current_dur - last_analyzed)
        if backlog > 45.0 or new_media > 35.0:
            scan_reason = 'catchup'
        else:
            scan_reason = 'realtime_incremental'
        return scan_range, use_ocr, scan_timeout, full_rescan, scan_reason
    # 3. 兜底路径（通用/非实时连续分析器）
    mode = str(plan_state.get('mode') or 'generic')
    scan_range, use_ocr, scan_timeout, full_rescan = _continuous_valorant_scan_budget(
        mode, last_analyzed, current_dur, pressure,
    )
    scan_reason = 'realtime_incremental'
    return scan_range, use_ocr, scan_timeout, full_rescan, scan_reason
def _continuous_effective_interval(
    interval: int,
    last_analyzed: float,
    valorant_incremental: bool,
    pressure: dict[str, Any] | None,
    *,
    round_phase: str | None = None,
    consecutive_timeouts: int = 0,
    ocr_degraded_remaining: int = 0,
) -> tuple[int, bool]:
    """Return continuous-analysis delay and whether this pass should skip.
    智能恢复逻辑（P2: 扫描超时智能恢复）：
    - 正常情况：基础间隔 * 压力倍率
    - 降级期（ocr_degraded_remaining > 0）：逐步恢复，每次成功减少降级计数
    - 连续超时：指数退避，但上限封顶
    - 买枪期：降低扫描频率（间隔拉长）
    - 战斗期：提高扫描频率（间隔缩短）
    """
    base_interval = max(5 if valorant_incremental else 10, int(interval))
    effective_interval = base_interval
    pressure = pressure or {}
    multiplier = pressure.get("analysis_interval_multiplier", 1)
    try:
        multiplier = max(1, int(multiplier))
    except (TypeError, ValueError):
        multiplier = 1
    if pressure.get("pause_analysis"):
        retry_after = pressure.get("retry_after_sec", effective_interval)
        try:
            return max(10, int(retry_after)), True
        except (TypeError, ValueError):
            return effective_interval * multiplier, True
    # 降级期：逐步恢复 OCR
    if ocr_degraded_remaining > 0:
        # 降级期使用较长间隔，但比完全跳过更积极
        effective_interval = max(effective_interval, 15)
        return effective_interval * multiplier, False
    # 连续超时退避（但不超过基础间隔的 4 倍）
    if consecutive_timeouts > 0:
        backoff = min(2 ** consecutive_timeouts, 4)
        effective_interval = int(effective_interval * backoff)
    # 基于相位的动态调整
    if round_phase and valorant_incremental:
        if round_phase == "buy":
            # 买枪期：降低频率（OCR 扫描买枪文字意义不大）
            effective_interval = int(effective_interval * 1.5)
        elif round_phase == "combat":
            # 战斗期：提高频率（需要精确捕捉回合边界）
            effective_interval = max(5, int(effective_interval * 0.7))
        elif round_phase in ("post_combat", "intermission"):
            # 等待结束/局间：正常频率
            pass
    return effective_interval * multiplier, False
def _cleanup_segments(segments: list[dict[str, Any]], min_duration: float = 5.0) -> list[dict[str, Any]]:
    """清理片段列表：过滤过短段、移除重叠、按时间排序。"""
    if not segments:
        return []
    # 过滤 < 5s 的垃圾片段
    filtered = [s for s in segments if s.get('end', 0) - s.get('start', 0) >= 5]
    if not filtered:
        return []
    # 按开始时间排序
    filtered.sort(key=lambda s: s.get('start', 0.0))
    # 移除重叠：前一片段 end 裁剪到后一片段 start - 1
    cleaned: list[dict[str, Any]] = [dict(filtered[0])]
    for seg in filtered[1:]:
        if seg['start'] < cleaned[-1]['end']:
            cleaned[-1]['end'] = seg['start'] - 1.0
            if cleaned[-1]['end'] - cleaned[-1]['start'] < min_duration:
                cleaned.pop()
        cleaned.append(dict(seg))
    return cleaned
def _analyze_scene_or_rounds(
    video_path: str,
    game: str,
    threshold: float,
    progress_callback: Callable[[str, float, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    valorant_profile: str = "pov",
) -> list[dict[str, Any]] | None:
    """scene 模式的统一分析入口：Valorant 优先回合分割，其余走场景检测。
    对一次性分析（录制已结束的完整文件）：
    - game="valorant" 时经 AnalyzerRegistry → OCR 粗定位；broadcast profile
      追加赛事阶段审计；
    - POV 无结果时仍回退到 generic scene，broadcast 无安全候选时禁止回退。
    Returns:
        高光段列表；被取消时返回 None（与 _run_scene_analysis 语义一致）。
    """
    from lsc.analyzer.registry import get as get_analyzer
    _cfg = load_config()
    _ffmpeg = _cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
    options = {
        "threshold": threshold,
        "ffmpeg_path": _ffmpeg,
        "valorant_profile": valorant_profile,
    }
    if game == "valorant":
        try:
            if progress_callback:
                progress_callback("round_detect", 0.0, "Valorant OCR 回合检测中...")
            plugin = get_analyzer("valorant")
            highlights = plugin.analyze_file(
                video_path,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                options=options,
            )
            if cancel_check and cancel_check():
                return None
            if highlights:
                _log.info(
                    "Valorant OCR 回合检测: %d 回合 (path=%s)",
                    len(highlights),
                    os.path.basename(video_path),
                )
                return highlights
            if valorant_profile == "broadcast":
                _log.warning(
                    "Valorant broadcast 审计无安全候选，禁止回退通用场景分析: %s",
                    os.path.basename(video_path),
                )
                return []
            _log.info("Valorant OCR 检测无结果，回退到场景检测")
        except Exception as exc:
            _log.warning("Valorant OCR 检测失败: %s", exc)
            if valorant_profile == "broadcast":
                return []
    return get_analyzer("generic").analyze_file(
        video_path,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        options={"threshold": threshold},
    )
# ── Duration 缓存：避免持续分析每轮都启动 ffprobe ──────────────
# 结构: {path: (duration_sec, file_size_bytes, monotonic_ts)}
_duration_cache: dict[str, tuple[float, int, float]] = {}
_duration_cache_lock = threading.Lock()
_DURATION_CACHE_TTL = 30.0  # 缓存有效期（秒）
def _get_video_duration(video_path: str) -> float:
    """Get video duration in seconds, with caching and size-based estimation.
    对正在写入的录制文件，首次 ffprobe 获取精确时长后，
    后续通过文件大小增量 / 码率估算新时长，避免每轮都 fork ffprobe。
    """
    now = time.monotonic()
    # 检查缓存
    try:
        cur_size = os.path.getsize(video_path)
    except OSError:
        return 0.0
    with _duration_cache_lock:
        cached = _duration_cache.get(video_path)
        if cached is not None:
            dur, cached_size, cached_at = cached
            age = now - cached_at
            if age < _DURATION_CACHE_TTL and dur > 0:
                # 文件未增长 → 直接返回缓存
                if cur_size <= cached_size:
                    return dur
                # 文件在增长 → 用码率估算新时长
                if cached_size > 0 and dur > 0:
                    bitrate = cached_size / dur  # bytes/sec
                    estimated = cur_size / bitrate
                    # 估算增长物理校验：写入中文件时长增量不可能超过实际经过时间
                    # 的 1.5 倍（码率波动容差）。防止码率估算自举漂移（每次估算基于
                    # 上次估算结果，漂移会逐步放大）导致时长虚高、seek 超界抽帧失败。
                    max_est = dur + max(15.0, age * 1.5)
                    if estimated <= max_est and estimated <= dur + _DURATION_CACHE_TTL * 2:
                        # 更新缓存中的 size 和估算时长
                        _duration_cache[video_path] = (estimated, cur_size, now)
                        return estimated
    # 缓存未命中或过期 → 执行 ffprobe
    _cfg2 = load_config()
    _ffprobe = _cfg2.ffprobe_path or shutil.which("ffprobe") or "ffprobe"
    try:
        result = run_hidden(
            [
                _ffprobe,
                "-v", "error",
                "-probesize", "5M",
                "-analyzeduration", "2M",
                "-show_entries", "format=duration",
                "-of", "json",
                video_path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        data = json.loads(result.stdout)
        duration = float(data.get("format", {}).get("duration", 0))
        if duration > 0:
            with _duration_cache_lock:
                _duration_cache[video_path] = (duration, cur_size, now)
                # 清理过期条目（保留最近 50 条）
                if len(_duration_cache) > 50:
                    oldest = sorted(_duration_cache, key=lambda k: _duration_cache[k][2])[:25]
                    for k in oldest:
                        del _duration_cache[k]
        return duration
    except Exception as exc:
        _log.debug("获取视频时长失败 (%s): %s", video_path, exc)
        # 失败时尝试返回旧缓存
        if cached is not None and cached[0] > 0:
            return cached[0]
        return 0.0
def _expand_user_path(path: str) -> str:
    if path.startswith('~'):
        return os.path.expanduser(path)
    return path
def _is_allowed_output_dir(path: str) -> bool:
    """导出目录合法性：拒绝系统关键路径，允许用户数据目录（含非系统盘）。
    历史策略「仅允许 home」会误伤 D 盘等合法导出目录；且 save_settings 被
    所有设置操作共用（如画质切换），历史 output_dir 一旦被判非法会阻塞
    一切设置保存。改为黑名单：仅拒绝操作系统关键目录。
    """
    if not isinstance(path, str) or not path.strip():
        return False
    stripped = path.strip()
    # POSIX 系统路径须在 realpath 前判断：Windows 会把 /etc 解析到当前盘符下
    posix_like = stripped.replace("\\", "/")
    for root in ("/etc", "/boot", "/sys", "/proc", "/dev", "/sbin", "/bin", "/usr"):
        if posix_like == root or posix_like.startswith(root + "/"):
            return False
    try:
        real = os.path.normcase(os.path.realpath(os.path.expanduser(stripped)))
    except (OSError, ValueError):
        return False
    system_roots = [
        os.environ.get("SYSTEMROOT", r"C:\Windows"),
        os.environ.get("PROGRAMFILES", r"C:\Program Files"),
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
    ]
    for root in system_roots:
        root_norm = os.path.normcase(os.path.realpath(root))
        if real == root_norm or real.startswith(root_norm + os.sep):
            return False
    # 禁止盘符根与 UNC 共享根（C:\ / D:/ / \\server\share），要求至少一层子目录
    drive = os.path.splitdrive(real)[0]
    if drive and real.rstrip("\\/") == drive.rstrip("\\/"):
        return False
    return not (real.startswith("\\\\") and real.count("\\") <= 3)
def _epoch_ms_to_mono(epoch_ms: float) -> float:
    """将前端 Date.now() 毫秒时间转换为后端 time.monotonic()。"""
    return time.monotonic() - (time.time() - float(epoch_ms) / 1000.0)
def _compute_recording_to_preview_delta(
    preview_time: float,
    sample_mono: float,
    recording_start_mono: float,
) -> float:
    """计算 preview_local = recording_local + delta 中的 delta。"""
    recording_elapsed = float(sample_mono) - float(recording_start_mono)
    return float(preview_time) - recording_elapsed
_settings_cache: dict[str, Any] | None = None
# None 是**有意的哨兵**，不是缺省值：.bak 恢复路径把它置为 None（见 load_settings），
# 使「mtime 相等 ⇒ 返回缓存」捷径必然落空，从而强制下一次真正重读磁盘。
_settings_cache_mtime: float | None = 0.0
_settings_cache_ttl: float = 5.0
_settings_cache_time: float = 0.0
#: `check_dependencies.dependencies.encoders` 的键集合（= 前端下拉里能选的 codec ID）。
#: 前端按这张表置灰 / 显示「实际将使用」，所以**键名是对外协议**，改键名等于改协议。
#: `auto_hevc` 不是用户选项，是导出侧「小文件快速」预设的 HEVC 族自动档；
#: `copy_reencode` 也不是用户选项：它是「选了 copy 却被强制重编码」时真正会用的编码器。
_RECORDER_ENCODER_CAP_KEYS: tuple[str, ...] = (
    'auto',
    'copy',
    'libx264',
    'libx265',
    'h264_nvenc',
    'hevc_nvenc',
    'h264_qsv',
    'h264_amf',
    'auto_hevc',
)
def _probe_recorder_encoder_caps(ffmpeg_ok: bool) -> dict[str, dict[str, Any]]:
    """本机编码器能力表：`{codec_id: {actual, available, reason?}}`。

    探测本身在 `lsc.utils.encoder_caps`（唯一事实源，进程级缓存）：本函数只做
    「把能力翻译成前端可消费的形状」，不重新实现判定。

    * `available` 指**这个 codec ID 本身**在本机可用（已装 ffmpeg 时 `copy` 恒 True：
      直拷不经编码器；`auto` / `auto_hevc` 恒 True：它们本来就代表"让我替你选"）；
    * `actual` 是**实际会写进 FFmpeg 的那个编码器**。显式 ID 不可用时这是回落目标，
      前端照着它显示「实际将使用：libx264」，不再出现"设置写 NVENC、实跑 libx264"；
    * `reason` 只在发生了回落/不可用时出现，且**只有稳定短码**（目前仅
      `unavailable`）。给前端做 i18n 用；详细中文原因在 encoder_caps 的日志里。

    没有 ffmpeg 时**所有条目一律 `available: false` + `unavailable`**（含 `copy`）：
    缺 ffmpeg 时任何录制路径都产不出文件，"会用直拷"是一句骗人的话。此时 `actual`
    只作诊断参考，前端应结合 `dependencyStatus.ffmpeg` 显示"未就绪：缺 FFmpeg"。
    不在这个分支做任何试编码（那会在没装 ffmpeg 的机器上白等 2s×N）。

    附加键 `copy_reencode`（不在 `_RECORDER_ENCODER_CAP_KEYS` 里，不是用户选项）：
    「选了 copy 却必须重编码」时真正会用的编码器，取自
    `lsc.config.preferred_hw_video_codec()`（NVENC 不可用即 libx264）。
    已装 ffmpeg 时 `available` 恒 True —— 它是派生值，不是可选项。
    """
    from lsc.config import preferred_hw_video_codec
    from lsc.utils.encoder_caps import resolve_encoder

    caps: dict[str, dict[str, Any]] = {}
    if not ffmpeg_ok:
        # 没有 ffmpeg ⇒ **所有录制路径都不就绪**，包括 copy。
        # 早期版本把 auto/auto_hevc 报成 available=True、actual='copy'，前端据此
        # 会显示"实际将使用：直拷"——而没有 ffmpeg 根本录不出任何文件，这是
        # 一句会骗人的话。现在一律不可用 + `unavailable`，`actual` 保留本机
        # **本会**选中的那个（诊断用），前端已有 `dependencyStatus.ffmpeg`
        # 可以据此显示"未就绪：缺 FFmpeg"而不是"会用 X"。
        for codec_id in _RECORDER_ENCODER_CAP_KEYS:
            caps[codec_id] = {
                'actual': 'copy' if codec_id == 'copy' else 'libx264',
                'available': False,
                'reason': 'unavailable',
            }
        caps['copy_reencode'] = {'actual': 'libx264', 'available': False, 'reason': 'unavailable'}
        return caps
    for codec_id in _RECORDER_ENCODER_CAP_KEYS:
        if codec_id == 'copy':
            caps[codec_id] = {'actual': 'copy', 'available': True}
            continue
        if codec_id == 'auto':
            actual, reason = resolve_encoder('auto')
            caps[codec_id] = {'actual': actual, 'available': True}
            if reason:
                # auto 的 reason 是"我按能力替你选了 X"，不是故障：不塞 reason 码，
                # 免得前端把它当成需要提示的回落。
                _log.debug("encoders.auto → %s（%s）", actual, reason)
            continue
        if codec_id == 'auto_hevc':
            actual, reason = resolve_encoder('auto', 'hevc')
            caps[codec_id] = {'actual': actual, 'available': True}
            if reason:
                _log.debug("encoders.auto_hevc → %s（%s）", actual, reason)
            continue
        actual, reason = resolve_encoder(codec_id)
        entry: dict[str, Any] = {'actual': actual, 'available': actual == codec_id}
        if actual != codec_id:
            entry['reason'] = 'unavailable'
            _log.info("编码器 %s 本机不可用，实际会回落 %s（%s）", codec_id, actual, reason)
        caps[codec_id] = entry
    # `copy_reencode`：选了 copy 但被强制重编码时的真实编码器。
    # 触发点有两处，都**不改用户选择**（保持 preferred_hw_video_codec 的既有策略）：
    #   ① 共享进样 copy + 滤镜（分辨率/帧率被改动 ⇒ 必须重编码）；
    #   ② 导出「原画」预设且入点 > 0（-c:v copy 无法精确裁切）。
    # 前端据此把「直拷」的提示改成"此路径会重编码为 libx264"，不再让用户以为真的在直拷。
    # `available` 恒 True：这是一个"会自动回落"的派生值，不是可选项。
    caps['copy_reencode'] = {
        'actual': preferred_hw_video_codec(),
        'available': True,
    }
    return caps
# 时间线直播 DVR 选项：0 表示关闭历史回放，仅保留播放器所需的短安全缓存。
_TIMELINE_REPLAY_OPTIONS_SEC = (0, 120, 300, 600)
_DEFAULT_TIMELINE_REPLAY_SECONDS = 300
def _normalize_timeline_replay_seconds(value: object) -> int:
    if value is None or isinstance(value, bool) or value == '':
        return _DEFAULT_TIMELINE_REPLAY_SECONDS
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return _DEFAULT_TIMELINE_REPLAY_SECONDS
    if not seconds.is_integer():
        return _DEFAULT_TIMELINE_REPLAY_SECONDS
    normalized = int(seconds)
    return normalized if normalized in _TIMELINE_REPLAY_OPTIONS_SEC else _DEFAULT_TIMELINE_REPLAY_SECONDS
def _infer_legacy_encoder(settings: object) -> str:
    """老 settings **缺 `encoder` 键**时，推断它「本来用的是哪个编码器」。

    为什么需要这一步：默认值从 `h264_nvenc` 改成 `copy`（PR-2.3）之后，一份
    **缺键**的老 settings.json 会拿到新默认值 ⇒ 老用户下次录制从"重编码"静默
    变成"原画直拷"，文件体积与可切精度都变（计划书 §10 明令禁止）。

    判据是这份配置**自己的内容**，而不是"我有默认值就当用户没设过"：
    `crf` / `param_mode` / `bitrate` / `preset` 只对重编码有意义，出现其中任一键即
    说明这份配置是重编码时代写下的（当时的新安装默认 = `h264_nvenc`），据此回填
    旧默认；都没有 ⇒ 确实没有重编码痕迹，交给新默认 `copy`。

    ⚠️ 入参是**已解析好的 dict**，本函数不碰文件系统：早期版本在这里重新
    `json.load` 一遍磁盘文件，与 `load_settings` 的解析构成双读（TOCTOU 窗口 +
    一次多余 IO），也让 .bak 恢复路径拿不到同样的处理。现在由调用方把
    「刚解析出来/刚从 .bak 恢复出来」的那份 dict 直接传进来，口径与数据来源单一。

    纯函数、只读：返回推断值，**不回写**入参（调用方决定是否落到内存视图）。
    """
    if not isinstance(settings, dict):
        return 'copy'
    if any(key in settings for key in ('crf', 'param_mode', 'bitrate', 'preset')):
        return 'h264_nvenc'
    return 'copy'
def _apply_legacy_encoder_inference(settings: object) -> object:
    """把老配置的 encoder 推断结果落到**内存视图**，不写盘。

    只处理「缺 encoder 键」这一种情况：
    * 用户明确设置过（键存在且非空）⇒ 原样保留，绝不被默认值或推断值覆盖；
    * 键存在但为空串/None（手改文件留下的残值）⇒ 同样视作未设置，走推断。
    """
    if not isinstance(settings, dict):
        return settings
    if settings.get('encoder') not in (None, ''):
        return settings
    legacy = _infer_legacy_encoder(settings)
    settings['encoder'] = legacy
    _log.info(
        "settings 缺 encoder 键，按配置内容推断为 %s（仅内存，不改写磁盘）",
        legacy,
    )
    return settings
def load_settings():
    """从 settings.json 加载应用设置，失败时返回默认值。
    带文件修改时间缓存：5 秒内重复调用且文件未修改时直接返回缓存，
    减少批量导出等场景的冗余磁盘 IO。
    """
    global _settings_cache, _settings_cache_mtime, _settings_cache_time
    now = time.time()
    if _settings_cache is not None and (now - _settings_cache_time) < _settings_cache_ttl:
        return _settings_cache
    if os.path.exists(SETTINGS_FILE):
        try:
            mtime = os.path.getmtime(SETTINGS_FILE)
            # 缓存被显式置 None（如 handle_save_settings 的失效路径）时不得走
            # mtime 相等捷径返回 None——否则 load_settings 从此永久返回 None。
            if mtime == _settings_cache_mtime and _settings_cache is not None:
                _settings_cache_time = now
                return _settings_cache
            with open(SETTINGS_FILE, encoding='utf-8') as f:
                _settings_cache = json.load(f)
            _settings_cache_mtime = mtime
            _settings_cache_time = now
            # 老配置缺 encoder 键：不要让它静默吃到新默认 copy（S-14 的老用户保护）。
            # 直接用**刚解析出来的这份 dict** 判定，不再二次读盘。
            _apply_legacy_encoder_inference(_settings_cache)
            return _settings_cache
        except Exception as exc:
            _log.warning("加载设置文件失败，尝试 .bak 恢复: %s", exc)
            # SETTINGS_FILE 是 str（os.path.join，见文件顶部定义），不是 Path：
            # 旧实现调 pathlib 的 .with_suffix/.suffix 必然抛 AttributeError，
            # 被下面的 except Exception 吞掉 ⇒ .bak 恢复路径从未生效过一次，
            # settings.json 损坏时用户的设置被静默丢弃并回落默认值。
            bak = SETTINGS_FILE + '.bak'
            try:
                with open(bak, encoding='utf-8') as f:
                    _settings_cache = json.load(f)
                _settings_cache_mtime = None
                _settings_cache_time = now
                # .bak 恢复出来的同样可能是缺 encoder 键的老配置：走同一条推断，
                # 否则「主文件坏了」这条路径上老用户的配置会静默变成直拷。
                _apply_legacy_encoder_inference(_settings_cache)
                _log.info("已从 settings.json.bak 恢复设置")
                return _settings_cache
            except Exception as bak_exc:
                _log.warning("settings.json.bak 也不可用，使用默认值: %s", bak_exc)
    # PR-2.3 / BUG-06 / S-14：新安装默认**原画直拷**。
    # 依据：录制默认 NVENC 时，无 N 卡的机器静默改 libx264 medium 重编码、
    # UI 仍显示 NVIDIA（BUG-06），而新手引导第 2 步写的正是「保存原始流」。
    # 直拷同时满足「不改变画面参数」「占用最低」两个承诺。
    # ⚠️ 只改**默认值**：settings.json 里已有 encoder 的老用户原样读，不在这里改写
    # （计划书 §10 风险表：老设置不动，运行时不可用才回落并提示）。
    _settings_cache = {
        'output_dir': os.path.join(os.path.expanduser('~'), 'LSC', 'output'),
        'theme': 'dark',
        'encoder': 'copy',
        'quality': '原画',
        'param_mode': 'CRF 质量',
        'crf': 23,
        'bitrate': 8000,
        'bitrate_unit': 'kbps',
        'resolution': '原画',
        'framerate': '原画',
        'audio_bitrate': '128k',
        'preview_quality': '高清',
        'timeline_replay_seconds': _DEFAULT_TIMELINE_REPLAY_SECONDS,
        'dvr_mirror_enabled': True,
        'default_export_preset': 'douyin_vertical',
        'export_max_concurrent': 2,
        'ocr_accel': 'dml',
        # Jev 高光判决（可选）。默认 off = 不 import 判决模块、零行为变化；
        # 'shadow' 只记录对照，'live' 用判决门控自动导出资格。
        'highlight_judge_mode': 'off',
        'highlight_judge_min_confidence': 0.6,
        'jianying_draft_dir': '',  # 空 = 自动探测 %LOCALAPPDATA%\JianyingPro\...
    }
    _settings_cache_time = now
    return _settings_cache
# 预览画质预设：分辨率 + NVENC 码率 + libx264 CRF/码率
_PREVIEW_QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    '原画': {'width': 0, 'height': 0, 'nvenc_bitrate': '8000k', 'x264_crf': 20, 'x264_bitrate': '6000k'},
    '高清': {'width': 1280, 'height': 720, 'nvenc_bitrate': '2500k', 'x264_crf': 26, 'x264_bitrate': '1800k'},
    '标清': {'width': 854, 'height': 480, 'nvenc_bitrate': '1500k', 'x264_crf': 30, 'x264_bitrate': '1000k'},
    '流畅': {'width': 640, 'height': 360, 'nvenc_bitrate': '800k', 'x264_crf': 32, 'x264_bitrate': '600k'},
}
def _get_preview_quality_preset(quality: str) -> dict[str, Any]:
    """返回预览画质预设参数，未知值回退到 '高清'。"""
    return _PREVIEW_QUALITY_PRESETS.get(quality, _PREVIEW_QUALITY_PRESETS['高清'])
def _apply_shared_ingest_from_settings(settings: dict) -> None:
    """将 settings.json 中的共享进样开关同步到运行时 LscConfig 单例。
    设置页写入 settings.json；预览/录制读 load_config()。二者必须同步，
    否则 UI 开关对运行时无效。
    """
    if 'shared_ingest_enabled' not in settings:
        return
    try:
        enabled = bool(settings.get('shared_ingest_enabled'))
        cfg = load_config()
        if bool(getattr(cfg, 'shared_ingest_enabled', False)) != enabled:
            cfg.shared_ingest_enabled = enabled
            _log.info("运行时 shared_ingest_enabled 已同步为 %s", enabled)
    except Exception as exc:
        _log.warning("同步 shared_ingest_enabled 到 LscConfig 失败: %s", exc)
def _apply_dvr_mirror_from_settings(settings: dict) -> None:
    """将 settings.json 的录制镜像开关同步到运行时 LscConfig 单例。

    StreamCapture 追加第二个输出前读的是 load_config().dvr_mirror_enabled，
    而设置页写的是 settings.json；二者不同步会让开关对运行时无效
    （与 shared_ingest_enabled 同一模式）。
    """
    if 'dvr_mirror_enabled' not in settings:
        return
    try:
        enabled = bool(settings.get('dvr_mirror_enabled'))
        cfg = load_config()
        if bool(getattr(cfg, 'dvr_mirror_enabled', True)) != enabled:
            cfg.dvr_mirror_enabled = enabled
            _log.info("运行时 dvr_mirror_enabled 已同步为 %s", enabled)
    except Exception as exc:
        _log.warning("同步 dvr_mirror_enabled 到 LscConfig 失败: %s", exc)
def _normalize_settings_ocr_accel(settings: dict) -> dict:
    from lsc.analyzer.ocr_accel import normalize_ocr_accel
    out = dict(settings)
    out['ocr_accel'] = normalize_ocr_accel(out.get('ocr_accel', 'dml'))
    return out
def _normalize_jianying_draft_dir(settings: dict) -> dict:
    from lsc.exporter.jianying_draft import validate_draft_dir
    out = dict(settings)
    raw = out.get('jianying_draft_dir', '')
    if raw is None:
        raw = ''
    if not isinstance(raw, str):
        raise ValueError("jianying_draft_dir 必须是字符串")
    stripped = raw.strip()
    if not stripped:
        out['jianying_draft_dir'] = ''
        return out
    if not os.path.isdir(stripped) and not validate_draft_dir(stripped):
        raise ValueError("剪映草稿目录无效或不可写")
    out['jianying_draft_dir'] = stripped
    return out
def save_settings(settings: dict):
    output_dir = settings.get('output_dir')
    if isinstance(output_dir, str) and not _is_allowed_output_dir(output_dir):
        raise ValueError("导出目录不在允许范围内")
    try:
        from lsc.analyzer.ocr_accel import normalize_ocr_accel
        previous = load_settings()
        prev_ocr_accel = normalize_ocr_accel(previous.get('ocr_accel', 'dml'))
        settings = _normalize_settings_ocr_accel(settings)
        settings = _normalize_jianying_draft_dir(settings)
        settings['timeline_replay_seconds'] = _normalize_timeline_replay_seconds(
            settings.get('timeline_replay_seconds')
        )
        new_ocr_accel = settings.get('ocr_accel', 'dml')
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        _atomic_write_json(SETTINGS_FILE, settings)
        global _settings_cache, _settings_cache_mtime, _settings_cache_time
        _settings_cache = settings
        _settings_cache_mtime = os.path.getmtime(SETTINGS_FILE) if os.path.exists(SETTINGS_FILE) else 0.0
        _settings_cache_time = time.time()
        _apply_shared_ingest_from_settings(settings)
        _apply_dvr_mirror_from_settings(settings)
        if new_ocr_accel != prev_ocr_accel:
            from lsc.analyzer.ocr_detector import invalidate_ocr
            invalidate_ocr()
    except OSError as exc:
        _log.error("保存设置失败: %s", exc)
        raise
def get_disk_usage_info():
    """获取输出目录磁盘使用情况（总容量、已用、可用）。"""
    settings = load_settings()
    output_dir = _expand_user_path(settings.get('output_dir', os.path.join(os.path.expanduser('~'), 'LSC', 'output')))
    if not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)
    try:
        total, used, free = shutil.disk_usage(output_dir)
    except Exception:
        return {'total': 0, 'used': 0, 'free': 0}
    return {'total': total, 'used': used, 'free': free}
# MSE 预览 backpressure：前端 pending 队列过高时要求后端暂停推送 media 段。
#
# ⚠️ 必须带超时自愈（2026-09-15 现场事故）：前端的 resume 只在它自己的队列排空时才发，
# 一旦解码/追加管线卡住（队列永远排不空），后端就会一直把该房的分段全丢掉 —— 直播预览
# 变成「有 init、永远没有 media」的永久断流，前端任何自动恢复都拿不到数据，用户只能
# 「请手动重新开启预览」（现场日志：12:03:42 pause 之后再无 resume，直到 12:06:19 手动重开）。
# 因此暂停必须记录时刻，超过 _MSE_PUSH_PAUSE_MAX_SEC 由推送侧自动恢复。
_mse_push_paused: set[str] = set()
_mse_push_paused_at: dict[str, float] = {}
_mse_push_dropped: dict[str, int] = {}
_mse_push_paused_lock = threading.Lock()
# （阈值 _MSE_PUSH_PAUSE_MAX_SEC 定义在文件顶部常量区：helper 的默认参数在 def 时求值）
def _push_mse_segment(
    ws_server: Any,
    loop: asyncio.AbstractEventLoop,
    kind: str,
    room_id: str,
    seg: bytes,
) -> None:
    """从 FFmpeg 回调线程调度 MSE 二进制广播（无 base64）。

    方案 A（2026-09-11）：回看不经后端流通道，MSE 只剩直播单通道，
    故不再有通道路由参数与文件流背压豁免。
    """
    normalized_kind = {
        "mse_init": "init",
        "mse_segment": "segment",
        "media": "segment",
    }.get(kind, kind)
    if normalized_kind == "segment":
        paused, paused_at, dropped = _mse_pause_snapshot(room_id)
        if paused:
            if _mse_pause_should_auto_resume(time.monotonic(), paused_at):
                # 前端 resume 丢失 / 管线卡死：绝不把该房永久停在「只发 init 不发 media」。
                # 自动恢复后前端若仍然拥塞，会按自己的 pending 重新发 pause（自带节流）。
                _log.warning(
                    "MSE 预览 backpressure 暂停超时，自动恢复推送: room=%s, 暂停=%.1fs, 期间丢弃分段=%d",
                    room_id,
                    (
                        time.monotonic() - float(paused_at)
                        if paused_at is not None
                        else -1.0
                    ),
                    dropped,
                )
                _clear_mse_push_paused(room_id)
            else:
                with _mse_push_paused_lock:
                    _mse_push_dropped[room_id] = dropped + 1
                return
    asyncio.run_coroutine_threadsafe(
        ws_server.broadcast_mse(normalized_kind, room_id, seg),
        loop,
    )
    if normalized_kind == "init" and room_id not in _mse_live_phase:
        # phase 'streaming' 延迟到首个 init 段产出。
        _mse_live_phase.add(room_id)
        asyncio.run_coroutine_threadsafe(
            ws_server.broadcast('preview_phase', {'room_id': room_id, 'phase': 'streaming'}),
            loop,
        )
def _room_to_dict(room: Any, *, redact_sensitive: bool = True) -> dict[str, Any]:
    """将 Room 对象序列化为前端可消费的字典。"""
    from lsc.core.services.ingest_registry import get_shared_ingest_registry
    from lsc.core.services.runtime_health import build_room_health
    stream_url = ''
    if room.stream_info and room.stream_info.stream_url:
        stream_url = room.stream_info.stream_url
    started_at = None
    if room.record_started_at is not None:
        if isinstance(room.record_started_at, datetime):
            started_at = room.record_started_at.isoformat()
        else:
            started_at = datetime.fromtimestamp(float(room.record_started_at)).isoformat()
    room_id = room.room_id
    supervisor = get_shared_ingest_registry().get_supervisor_if_exists(room_id)
    output_room_url = redact_url(room.room_url) if redact_sensitive else room.room_url
    # A signed media URL is ephemeral and is never needed to restore a room;
    # keep it redacted even for the internal persistence projection.
    output_stream_url = redact_url(stream_url)
    return {
        'room_id': room_id,
        # Room snapshots are sent through WebSocket/HTTP to the UI.  Keep the
        # internal signed URL in the runtime only; user-visible payloads get
        # the same redaction policy as diagnostics.
        'room_url': output_room_url,
        'platform': room.platform,
        'canonical_room_id': getattr(room, 'canonical_room_id', '') or '',
        'platform_name': room.platform_name,
        'streamer_name': redact_text(room.streamer_name),
        'stream_title': redact_text(room.stream_title),
        'stream_url': output_stream_url,
        'is_connecting': room.is_connecting,
        'is_connected': room.is_connected,
        'is_recording': room.is_recording,
        'is_recording_starting': room_id in _recording_starting,
        'is_recording_queued': room_id in _recording_wait_queue,
        'recording_queue_position': (
            _recording_wait_queue.index(room_id) + 1 if room_id in _recording_wait_queue else 0
        ),
        'is_reconnecting': getattr(room, 'is_reconnecting', False),
        'record_output_path': room.record_output_path or "",
        'record_manifest_path': getattr(room, 'record_manifest_path', '') or '',
        'record_started_at': started_at,
        'record_size_mb': room.record_size_mb,
        'last_error': redact_text(room.last_error),
        'preview_enabled': room.preview_enabled,
        'preview_paused': room.preview_paused,
        'preview_muted': room.preview_muted,
        'preview_mode': getattr(room, 'preview_mode', None) or 'live_mse',
        # 录制镜像（录制中本地回看的数据源）；无镜像时为空串，前端回退记录文件本身。
        'dvr_output_path': getattr(room, 'dvr_output_path', '') or '',
        'preview_quality': getattr(room, 'preview_quality', '') or '',
        'mark_in': room.mark_in,
        'mark_out': room.mark_out,
        'mark_in_wallclock': room.mark_in_wallclock,
        'mark_out_wallclock': room.mark_out_wallclock,
        'recording_start_mono': room.recording_start_mono,
        'recording_media_start_mono': getattr(room, 'recording_media_start_mono', None),
        'recording_to_preview_delta': getattr(room, 'recording_to_preview_delta', None),
        'preview_clock_epoch_id': getattr(room, 'preview_clock_epoch_id', '') or '',
        'preview_latency': room.preview_latency,
        'content_offset': getattr(room, 'content_offset', 0.0),
        'align_group_id': getattr(room, 'align_group_id', '') or '',
        'category': getattr(room, 'category', '') or '',
        'preview_epoch_id': getattr(room, 'preview_epoch_id', '') or '',
        'recording_id': getattr(room, 'recording_id', '') or '',
        'pipeline_health': build_room_health(room, supervisor=supervisor),
    }
# _timeline_to_dict 已迁移至 handlers.timeline_handlers.timeline_to_dict
def _rooms_list(manager: RoomOrchestrator, *, redact_sensitive: bool = True):
    """将 manager 中的所有房间序列化为字典列表。"""
    return [
        _room_to_dict(r, redact_sensitive=redact_sensitive)
        for r in manager.list_rooms()
    ]
def _persist_current_rooms(manager: RoomOrchestrator) -> bool:
    """将当前 manager 中的房间列表持久化到 JSON（1s 写合并）。"""
    from persistence import schedule_save_rooms
    # Persistence is an internal store and must retain the original room URL
    # so restart/reconnect can work.  Public HTTP/WebSocket snapshots use the
    # redacted default above.
    rooms = _rooms_list(manager, redact_sensitive=False)
    # 预览时钟映射和时间线选区只在当前推流会话内有效，不能跨重启复用。
    for room in rooms:
        room.pop('recording_to_preview_delta', None)
        room.pop('preview_clock_epoch_id', None)
        room['mark_in'] = None
        room['mark_out'] = None
        room['mark_in_wallclock'] = None
        room['mark_out_wallclock'] = None
    schedule_save_rooms(rooms)
    return True
def restore_persisted_rooms(manager: RoomOrchestrator) -> int:
    """后端启动时恢复房间配置，但不恢复连接、预览或录制等瞬时状态。
    只在后端生命周期内执行一次；不能放在 WebSocket ``on_connect`` 中，
    否则前端重连会重复创建房间。兼容 handler 的 ``room_url`` 完整快照和
    orchestrator 旧格式的 ``url`` 字段。
    """
    from persistence import load_rooms
    saved_rooms = load_rooms()
    if not saved_rooms:
        return 0
    def _restore_on_orchestrator_thread() -> int:
        existing_urls = {
            str(getattr(room, "room_url", "") or "").strip().rstrip("/").lower()
            for room in manager.list_rooms()
        }
        restored = 0
        for item in saved_rooms:
            if not isinstance(item, dict):
                continue
            url = str(item.get("room_url") or item.get("url") or "").strip()
            normalized_url = url.rstrip("/").lower()
            if not url or normalized_url in existing_urls:
                continue
            room = manager.add_room(url)
            if room is None:
                continue
            existing_urls.add(normalized_url)
            restored += 1
            for field in ("content_offset",):
                value = item.get(field)
                if value is None:
                    continue
                try:
                    setattr(room, field, float(value))
                except (TypeError, ValueError) as exc:
                    # 持久化里的 content_offset 非法：保留默认值继续恢复其余
                    # 字段，但必须留痕——静默跳过会让对齐偏移"恢复后莫名归零"
                    # 完全无法解释（2026-09-24 修复）。
                    _log.warning(
                        "restore room %s field=%s invalid value=%r ignored: %s",
                        normalized_url, field, value, exc,
                    )
            for field in ("align_group_id", "category"):
                value = item.get(field)
                if isinstance(value, str):
                    setattr(room, field, value)
            if "preview_muted" in item:
                room.preview_muted = bool(item["preview_muted"])
            if "include_in_cut" in item:
                room.include_in_cut = bool(item["include_in_cut"])
            # 恢复平台、主播名与直播标题记忆
            for field in ("streamer_name", "platform", "platform_name", "stream_title"):
                value = item.get(field)
                if value and isinstance(value, str):
                    setattr(room, field, value)
        return restored
    call = getattr(manager, "call", None)
    restored = (
        int(call(_restore_on_orchestrator_thread))
        if callable(call)
        else _restore_on_orchestrator_thread()
    )
    _log.info("后端启动恢复房间完成: restored=%d, saved=%d", restored, len(saved_rooms))
    return restored
def _get_current_pos(room: Any) -> float:
    """获取当前播放/录制位置（秒）。"""
    if room.controller is not None:
        pos = getattr(room.controller, 'current_sec', 0)
        # Electron 模式下 current_sec 可能恒为 0，回退到录制时长
        if pos is not None and pos > 0:
            return float(pos)
    if room.is_recording and room.record_started_at is not None:
        if isinstance(room.record_started_at, datetime):
            return (datetime.now() - room.record_started_at).total_seconds()
        return 0.0
    return 0.0
class _RoomsThrottle:
    """rooms_updated 广播节流：首次立即发送，300ms 内合并后续更新。"""
    _MERGE_WINDOW_SEC = 0.3
    def __init__(self) -> None:
        self._last_send_time = 0.0
        self._pending = False
    def should_send_immediate(self) -> bool:
        """首次立即发送；后续在合并窗口外也立即发送。"""
        now = time.monotonic()
        if self._last_send_time == 0.0:
            self._last_send_time = now
            return True
        if now - self._last_send_time >= self._MERGE_WINDOW_SEC:
            self._last_send_time = now
            return True
        self._pending = True
        return False
    def mark_pending(self) -> None:
        """标记有未发送的更新（供调用方在"已经自行处理过发送"之后复位/置位）。"""
        self._pending = True
    @property
    def has_pending(self) -> bool:
        return self._pending
def _resolve_export_range(
    start_sec,
    end_sec,
    *,
    source='',
    content_offset=0.0,
    snap_in=None,
    snap_out=None,
    snap_rec=None,
    use_room_marks=False,
    room_mark_in=None,
    room_mark_out=None,
    room_rec_start=None,
):
    """解析导出入/出点与精度。
    优先级：
    1. source == 'ai_highlight' → 直接用 start/end（忽略快照）
    2. 完整墙钟快照 (snap_in/out/rec) → exact
    3. use_room_marks + 房间当前墙钟 → exact
    4. 否则 start/end - content_offset → approximate
    """
    content_offset = float(content_offset or 0.0)
    start_sec = float(start_sec)
    end_sec = float(end_sec)
    if source == 'ai_highlight':
        return max(0.0, start_sec), max(0.0, end_sec), 'exact'
    if snap_in is not None and snap_out is not None and snap_rec is not None:
        return (
            max(0.0, float(snap_in) - float(snap_rec) - content_offset),
            max(0.0, float(snap_out) - float(snap_rec) - content_offset),
            'exact',
        )
    if use_room_marks:
        if (
            room_mark_in is not None
            and room_mark_out is not None
            and room_rec_start is not None
        ):
            return (
                max(0.0, float(room_mark_in) - float(room_rec_start) - content_offset),
                max(0.0, float(room_mark_out) - float(room_rec_start) - content_offset),
                'exact',
            )
        return (
            max(0.0, start_sec - content_offset - _PREVIEW_LATENCY_FALLBACK),
            max(0.0, end_sec - content_offset - _PREVIEW_LATENCY_FALLBACK),
            'approximate',
        )
    if snap_in is not None or snap_out is not None or snap_rec is not None:
        return (
            max(0.0, start_sec - content_offset),
            max(0.0, end_sec - content_offset),
            'approximate',
        )
    return (
        max(0.0, start_sec - content_offset - _PREVIEW_LATENCY_FALLBACK),
        max(0.0, end_sec - content_offset - _PREVIEW_LATENCY_FALLBACK),
        'approximate',
    )
# §8.2 降级补偿：无墙钟快照时用固定 preview_latency 近似预览流相对录制流的延迟
_PREVIEW_LATENCY_FALLBACK = 2.0
def _purge_stale_analysis_jobs() -> None:
    """#99: periodic TTL-based purge of completed analysis jobs."""
    now = time.time()
    with _analysis_jobs_lock:
        stale = [rid for rid, job in list(_analysis_jobs.items())
                 if job.get('completed_at') and now - job['completed_at'] > _ANALYSIS_JOB_TTL]
        for rid in stale:
            _analysis_jobs.pop(rid, None)
    if stale:
        _log.debug("purged %d stale analysis jobs", len(stale))
async def _ensure_export_queue():
    """Module-level backward-compat entry (server.py imports this).
    The queue implementation owns the hot-reload guard: it only replaces the
    semaphore while ``_export_queue.empty()`` and ``_export_in_flight == 0``.
    Keep that contract visible at this compatibility boundary so callers and
    static regression checks do not accidentally reintroduce an in-flight
    export race when the implementation remains delegated.
    """
    from handlers.export_handlers import ensure_export_queue
    await ensure_export_queue()
# Compatibility note for integrations that still inspect the historical
# handler location: ``async def handle_export_clip`` now lives in
# ``handlers.export_handlers``.  Its payload continues to carry
# ``content_offset`` through the delegated ``queue_export`` signature.
def _emit_rooms_updated_safe(emit: Callable[[], None], *, context: str = "rooms_updated") -> None:
    """带兜底地执行一次 rooms_updated 广播构造（RISK-006 桥接侧）。

    `_broadcast_rooms` 会经由 `loop.call_soon_threadsafe` 在事件循环线程同步
    调用 `manager.list_rooms()` 等编排入口；编排线程被慢解析 / 热备合并 / 慢盘
    IO 卡住超过 10s 时 `Orchestrator.call` 抛 TimeoutError —— 决不能让它作为
    `Exception in callback _broadcast_rooms()` 逃逸事件循环（生产日志 3 次实证）。
    跳过本次广播是安全的：rooms_updated 是 last-value 合并的整表快照，下一条
    成功的广播自然补齐状态。
    """
    try:
        emit()
    except TimeoutError as exc:
        _log.warning("%s skipped: orchestrator busy (call timed out): %s", context, exc)
    except Exception:
        _log.exception("%s failed (swallowed to protect the event loop)", context)

def _pre_redacted_rooms_updated(manager: RoomOrchestrator) -> dict[str, Any]:
    """构造已完整脱敏的 rooms_updated 载荷（OPT-02 单次脱敏）。

    `_room_to_dict(redact_sensitive=True)` 已对每处敏感字符串就地脱敏
    （room_url/stream_url → redact_url；streamer_name/stream_title/last_error
    与 pipeline_health.error → redact_text），其余字段是应用生成的标识符/路径/
    数值。打上 PreRedactedBroadcast 标记后，server 端广播不再对整棵树二次
    redact_mapping；任何**未**打标的消息仍走全量脱敏，零缺口。
    """
    return PreRedactedBroadcast({'rooms': _rooms_list(manager)})
def register_room_handlers(server, bridge):
    manager: RoomOrchestrator = bridge.manager
    # 启动时把 settings.json 的共享进样开关灌入运行时配置
    try:
        _apply_shared_ingest_from_settings(load_settings())
    except Exception as exc:
        _log.debug("启动同步 shared_ingest 失败: %s", exc)
    try:
        _apply_dvr_mirror_from_settings(load_settings())
    except Exception as exc:
        _log.debug("启动同步 dvr_mirror 失败: %s", exc)
    # rooms_updated 广播节流：首次立即发送，300ms 内合并后续更新
    _rooms_throttle = _RoomsThrottle()
    _rooms_throttle_task: asyncio.Task | None = None
    def _broadcast_rooms(*, force: bool = False):
        """广播 rooms_updated。统一走 bridge.queue_broadcast，由 drain_merge_broadcasts 做 last-value coalesce。

        RISK-006：整个构造+投递路径套 _emit_rooms_updated_safe 兜底 —— 本函数
        经 loop.call_soon_threadsafe 在事件循环线程同步跑，编排线程阻塞超时
        （TimeoutError）绝不逃逸为 `Exception in callback`。
        """
        nonlocal _rooms_throttle_task
        def _emit():
            nonlocal _rooms_throttle_task
            if force:
                _rooms_throttle._pending = False
                _rooms_throttle._last_send_time = time.monotonic()
                # 取消待发的 _flush task，防止 force 发送后 _flush 再发一遍（#103）
                if _rooms_throttle_task is not None and not _rooms_throttle_task.done():
                    _rooms_throttle_task.cancel()
                    _rooms_throttle_task = None
                bridge.queue_broadcast({
                    'type': 'rooms_updated',
                    'data': _pre_redacted_rooms_updated(manager),
                })
                return
            if _rooms_throttle.should_send_immediate():
                # 取消待发的 _flush task，防止立即发送后 _flush 再发一遍（#103）
                if _rooms_throttle_task is not None and not _rooms_throttle_task.done():
                    _rooms_throttle_task.cancel()
                    _rooms_throttle_task = None
                bridge.queue_broadcast({
                    'type': 'rooms_updated',
                    'data': _pre_redacted_rooms_updated(manager),
                })
                return
            if _rooms_throttle_task is not None and not _rooms_throttle_task.done():
                return
            async def _flush():
                try:
                    await asyncio.sleep(_RoomsThrottle._MERGE_WINDOW_SEC)
                except asyncio.CancelledError:
                    return
                if _rooms_throttle.has_pending:
                    _rooms_throttle._pending = False
                    _rooms_throttle._last_send_time = time.monotonic()
                    bridge.queue_broadcast({
                        'type': 'rooms_updated',
                        'data': _pre_redacted_rooms_updated(manager),
                    })
                _rooms_throttle_task = None
            _rooms_throttle_task = asyncio.create_task(_flush())
        _emit_rooms_updated_safe(_emit)
    async def _shared_mse_on_error(room_id: str, err: str, loop) -> None:
        """共享进样预览出错后自动重连：刷新 CDN URL 并重启预览。
        旧逻辑只广播 mse_error 并清理，前端会立刻把 preview_enabled 置 false，
        导致无法恢复。此处对齐 legacy MseStreamer 的 _on_mse_error 重连策略。
        """
        _log.info("Shared MSE error for room %s: %s", room_id, err)
        # 启动期忽略：_handle_mse_preview 启动（含 MseStreamer 硬解→软解回退
        # 重试）期间 FFmpeg 立即退出会触发 on_error；此时重连循环若介入，
        # 会与软解重试并行创建第二个 FFmpeg 进程互相覆盖。启动成败由
        # _handle_mse_preview 统一处理（_mse_starting finally 中 discard）。
        if room_id in _mse_starting:
            _log.debug(
                "Shared MSE error during startup, ignored (room=%s): %s",
                room_id, err,
            )
            return
        def _lease_rotation_decision():
            room = manager.get_room(room_id)
            if room is None:
                return False
            ingest = get_shared_ingest_registry().get(room_id)
            saw_first_ts = bool(getattr(ingest, "_upstream_has_produced_data", False))
            # 先取到局部变量再判 callable：`and` 不会替我py收窄 None，
            # 直接写 `ingest.is_lease_rotating()` 会让静态检查报属性不存在。
            rotate_probe = getattr(ingest, "is_lease_rotating", None)
            rotating = bool(callable(rotate_probe) and rotate_probe())
            return _is_lease_rotation_error(
                getattr(room, "stream_info", None),
                err,
                saw_first_ts=saw_first_ts or rotating,
            )
        try:
            rotating = await loop.run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_lease_rotation_decision)
            )
        except Exception:
            rotating = False
        if rotating:
            _log.info(
                "Shared MSE lease rotation for room %s; keep preview sink: %s",
                room_id,
                err,
            )
            def _rotate_lease():
                room = manager.get_room(room_id)
                if room is None:
                    return False
                start = getattr(manager, "_start_supervised_recovery", None)
                if callable(start):
                    return bool(start(room, err))
                recover = getattr(manager, "_recover_shared_upstream_in_place", None)
                return bool(callable(recover) and recover(room))
            try:
                await loop.run_in_executor(
                    _bridge_executor, lambda: bridge.manager.call(_rotate_lease)
                )
            except Exception as exc:
                _log.debug("Shared MSE lease rotation coordinator failed: %s", exc)
            return
        # 防重入：与 legacy 版一致，退避等待期间重复 on_error 由在途循环接管
        prev_state = _mse_reconnect_state.get(room_id)
        if prev_state and prev_state.get('running'):
            _log.info(
                "Shared MSE reconnect loop already running for room %s, "
                "ignoring duplicate error: %s", room_id, err,
            )
            return
        _mse_reconnect_state[room_id] = _begin_mse_reconnect(prev_state)
        # 旧播放器可能在用户暂停时留下 push pause；重连必须从新流开始推送。
        _clear_mse_push_paused(room_id)
        old_handle = _preview_stream_registry().pop(room_id)
        if old_handle is not None:
            try:
                old_handle.stop()
            except Exception as exc:
                _log.debug("停止旧 shared preview handle 失败: %s", exc)
        _stop_idle_shared_ingest(room_id, reason="shared mse error cleanup")
        current_error = err
        mse_failure_reason = 'network'
        async def _finalize(error_text: str, reason: str, timeline_reason: str) -> None:
            _mse_reconnect_state.pop(room_id, None)
            _mse_live_phase.discard(room_id)
            await server.broadcast('mse_error', {
                'room_id': room_id,
                'error': error_text,
                'reason': reason,
            })
            def _clear_preview():
                room = manager.get_room(room_id)
                if room is not None:
                    room.preview_enabled = False
                    room.preview_mode = 'live_mse'
                    _clear_preview_clock(room)
                _invalidate_room_timeline(room_id, reason=timeline_reason)
            try:
                await loop.run_in_executor(
                    _bridge_executor, lambda: bridge.manager.call(_clear_preview)
                )
            except Exception as exc:
                _log.error("Shared MSE error cleanup failed: %s", exc)
            bridge.queue_broadcast({
                'type': 'rooms_updated',
                'data': _pre_redacted_rooms_updated(manager),
            })
        def _peek_reconnect_platform():
            room = manager.get_room(room_id)
            if room is None:
                return ""
            return str(
                getattr(room, "platform", "")
                or getattr(getattr(room, "stream_info", None), "platform", "")
                or ""
            )
        try:
            reconnect_platform = await loop.run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_peek_reconnect_platform)
            )
        except Exception:
            reconnect_platform = ""
        if not _preview_auto_reconnect_allowed(reconnect_platform):
            _mse_reconnect_state.pop(room_id, None)
            await _finalize(
                current_error or "预览失败",
                mse_failure_reason,
                f"mse_no_auto_reconnect:{room_id}",
            )
            return
        while True:
            def _check_preview():
                room = manager.get_room(room_id)
                if room is None:
                    return False
                return bool(room.preview_enabled)
            try:
                still_previewing = await loop.run_in_executor(
                    _bridge_executor, lambda: bridge.manager.call(_check_preview)
                )
            except Exception:
                still_previewing = False
            if not still_previewing:
                _mse_reconnect_state.pop(room_id, None)
                return
            state = _mse_reconnect_state.get(room_id, {'attempts': 0})
            if state['attempts'] >= _MSE_MAX_RECONNECT:
                _log.warning(
                    "Shared MSE reconnect exhausted for room %s (%d attempts)",
                    room_id, state['attempts'],
                )
                _mse_reconnect_state.pop(room_id, None)  # 清理状态，避免残留影响后续手动重开
                exhausted_msg = (
                    _mse_offline_error_message(current_error)
                    if mse_failure_reason == 'offline'
                    else '预览重连失败，已达到最大重试次数，请手动重新开启预览'
                )
                await _finalize(
                    exhausted_msg,
                    mse_failure_reason,
                    f"mse_reconnect_exhausted:{room_id}",
                )
                return
            delay = min(
                _MSE_RECONNECT_BASE_DELAY * (2 ** state['attempts']),
                _MSE_RECONNECT_MAX_DELAY,
            )
            state['attempts'] += 1
            _mse_reconnect_state[room_id] = state
            _log.info(
                "Shared MSE reconnect attempt %d/%d for room %s (delay=%.1fs, error=%s)",
                state['attempts'], _MSE_MAX_RECONNECT, room_id, delay, current_error,
            )
            await server.broadcast('mse_reconnecting', {
                'room_id': room_id,
                'attempt': state['attempts'],
                'max_attempts': _MSE_MAX_RECONNECT,
                'delay': delay,
            })
            await asyncio.sleep(delay)
            try:
                still_previewing = await loop.run_in_executor(
                    _bridge_executor, lambda: bridge.manager.call(_check_preview)
                )
            except Exception:
                still_previewing = False
            if not still_previewing:
                _mse_reconnect_state.pop(room_id, None)
                return
            # 403/签名错误才强制刷新；预览编码器/stdout 卡住只重启 sink。
            if _should_refresh_failed_stream(current_error):
                try:
                    def _mark_failed_candidate():
                        room = manager.get_room(room_id)
                        if room is not None:
                            mark_failed_candidate(room.stream_info, current_error)
                    await loop.run_in_executor(
                        _bridge_executor,
                        lambda: bridge.manager.call(_mark_failed_candidate),
                    )
                except Exception as exc:
                    _log.debug("Shared MSE reconnect candidate policy failed: %s", exc)
                try:
                    refresh_ok = await loop.run_in_executor(
                        _recording_executor,
                        lambda: manager.refresh_stream_url(room_id, force=True),
                    )
                except Exception as exc:
                    _log.error("Shared MSE reconnect URL refresh failed: %s", exc)
                    refresh_ok = False
            else:
                refresh_ok = True
            if not refresh_ok:
                try:
                    offline, offline_msg = await loop.run_in_executor(
                        _recording_executor,
                        lambda: _probe_stream_offline(manager, room_id),
                    )
                except Exception as exc:
                    _log.debug("Shared MSE reconnect offline probe failed: %s", exc)
                    offline, offline_msg = False, ''
                if offline:
                    mse_failure_reason = 'offline'
                    await _finalize(
                        offline_msg or _mse_offline_error_message(),
                        'offline',
                        f"mse_offline:{room_id}",
                    )
                    return
                current_error = '流地址刷新失败'
                continue
            try:
                result = await _handle_mse_preview(
                    server, manager, room_id, True, None, force_restart=True,
                )
            except Exception as exc:
                _log.warning("Shared MSE reconnect start failed for %s: %s", room_id, exc)
                result = {'success': False, 'error': redact_text(exc)}
            if not isinstance(result, dict):
                result = {'success': False, 'error': '预览重连失败'}
            # 预览 sink 从 spawn 到产出 init 需要等上游首个关键帧；给最长 8s
            # 产出窗口，避免把慢启动误判为失败；零产出（转码故障/丢包洞）则
            # 不再被误判成功，3 次尝试后必然耗尽并给出明确错误，杜绝死循环。
            if isinstance(result, dict) and result.get('success'):
                media_deadline = time.monotonic() + 8.0
                while time.monotonic() < media_deadline:
                    ingest_probe = None
                    try:
                        ingest_probe = _shared_ingests.get(room_id)
                    except Exception:
                        ingest_probe = None
                    if ingest_probe is not None and getattr(
                        ingest_probe, 'preview_media_ready', False
                    ):
                        break
                    await asyncio.sleep(0.5)
            ingest = None
            try:
                ingest = _shared_ingests.get(room_id)
            except Exception as exc:
                _log.debug("Shared MSE reconnect ingest lookup failed: %s", exc)
            if _shared_preview_reconnect_ready(result, ingest):
                _mse_live_phase.discard(room_id)
                _log.info("Shared MSE reconnect succeeded for room %s", room_id)
                ready_state = _note_mse_reconnect_event(room_id, "media_ready")
                def _rotate_shared_epoch_on_reconnect():
                    room = manager.get_room(room_id)
                    if room is None:
                        return False
                    new_epoch = uuid4().hex
                    _set_preview_epoch(room, new_epoch) # preview_epoch_id = new_epoch
                    get_timeline_service().on_preview_epoch_change(room_id, new_epoch)
                    return True
                try:
                    await loop.run_in_executor(
                        _bridge_executor, lambda: bridge.manager.call(_rotate_shared_epoch_on_reconnect)
                    )
                except Exception as exc:
                    _log.debug("Shared MSE reconnect epoch rotate failed: %s", exc)
                asyncio.create_task(
                    _watch_mse_reconnect_durable(
                        room_id,
                        ready_at=float(ready_state.get("media_ready_at") or time.monotonic()),
                        broadcast=lambda: server.broadcast('mse_reconnected', {'room_id': room_id}),
                    )
                )
                _broadcast_rooms()
                return
            current_error = result.get('error') or '预览重连未拉起上游'
            _log.warning(
                "Shared MSE reconnect failed for room %s: %s",
                room_id, current_error,
            )
    def _attach_shared_preview_handle(room_id: str, shared_ingest, loop):
        def on_init(seg):
            return _push_mse_segment(server, loop, 'mse_init', room_id, seg)
        def on_media(seg):
            return _push_mse_segment(server, loop, 'mse_segment', room_id, seg)
        def on_error(err):
            return asyncio.run_coroutine_threadsafe(
                _shared_mse_on_error(room_id, err, loop), loop
            )
        try:
            room = manager.get_room(room_id)
            platform = (
                (getattr(room, "platform", "") or getattr(room, "platform_name", ""))
                if room is not None else ""
            )
            if is_platform_pipeline_component_enabled("ingest_supervisor_v2", platform):
                supervisor = _shared_ingests.get_supervisor(
                    room_id,
                    url=getattr(shared_ingest, "url", ""),
                    headers=getattr(shared_ingest, "headers", {}),
                    network_context=dict(getattr(room, "network_context", {}) or {})
                    if room is not None else {},
                )
                _bind_shared_ingest_lease(manager, room_id, shared_ingest)
                # Preview refreshes can happen while recording keeps the
                # shared upstream alive.  In that case the registry must not
                # silently overwrite the URL; explicitly switch the lease
                # generation so recording and preview consume the same new
                # candidate.
                current_info = getattr(room, "stream_info", None) if room is not None else None
                current_url = str(getattr(current_info, "stream_url", "") or "")
                current_headers = dict(getattr(current_info, "headers", {}) or {})
                current_context = dict(getattr(room, "network_context", {}) or {}) if room is not None else {}
                ingest_url = str(getattr(getattr(supervisor, "ingest", None), "url", "") or "")
                ingest_headers = dict(getattr(getattr(supervisor, "ingest", None), "headers", {}) or {})
                ingest_context = dict(getattr(getattr(supervisor, "ingest", None), "network_context", {}) or {})
                if current_url and (
                    current_url != ingest_url
                    or current_headers != ingest_headers
                    or current_context != ingest_context
                ):
                    switch_upstream = getattr(supervisor, "switch_upstream", None)
                    if callable(switch_upstream):
                        lease = getattr(manager, "_stream_leases", {}).get(room_id)
                        if not switch_upstream(
                            current_url,
                            headers=current_headers,
                            network_context=current_context,
                            generation=getattr(lease, "generation", None),
                            reason_code="PREVIEW_LEASE_REFRESH",
                        ):
                            raise RuntimeError(
                                str((supervisor.health() or {}).get(
                                    "last_error",
                                    "preview upstream switch failed",
                                ) or "preview upstream switch failed")
                            )
                handle = supervisor.attach_preview(
                    on_init_segment=on_init,
                    on_media_segment=on_media,
                    on_error=on_error,
                )
                _preview_stream_registry().set_legacy(room_id, handle)
                return handle
        except RuntimeError:
            raise
        except Exception as exc:
            _log.debug("V2 preview supervisor attach fallback: room=%s error=%s", room_id, exc)
        return _preview_stream_registry().attach_shared(
            room_id,
            shared_ingest,
            on_init_segment=on_init,
            on_media_segment=on_media,
            on_error=on_error,
        )
    async def _reattach_shared_preview_after_recording_start(room_id: str, preview_enabled: bool) -> bool:
        shared_enabled = _shared_ingest_v2_enabled(manager, room_id)
        if not shared_enabled or not preview_enabled:
            return False
        shared_ingest = _shared_ingests.get(room_id)
        if (
            shared_ingest is None
            or not getattr(shared_ingest, 'recording_active', False)
            or getattr(shared_ingest, 'is_stopped', True)
        ):
            return False
        existing = _preview_stream_registry().get(room_id)
        if (
            existing is not None
            and getattr(existing, '_ingest', None) is shared_ingest
            and getattr(shared_ingest, 'last_init_segment', None)
        ):
            try:
                existing.replay_init()
            except Exception as exc:
                _log.debug("shared preview init replay failed during recording start: %s", exc)
            return True
        loop = asyncio.get_running_loop()
        shared_handle = None
        try:
            _configure_shared_preview_quality(shared_ingest)
            shared_handle = _attach_shared_preview_handle(room_id, shared_ingest, loop)
            shared_handle.replay_init()
        except Exception as exc:
            _log.warning(
                "shared preview reattach after recording start failed: room_id=%s, error=%s",
                room_id,
                exc,
            )
            if shared_handle is not None:
                try:
                    shared_handle.stop()
                except Exception as stop_exc:
                    _log.debug("shared preview cleanup failed after reattach error: %s", stop_exc)
            return False
        if existing is not None and existing is not shared_handle:
            def _stop_existing_preview():
                try:
                    existing.stop()
                except Exception as exc:
                    _log.debug("legacy preview stop failed after shared reattach: %s", exc)
                return True
            await asyncio.get_running_loop().run_in_executor(_bridge_executor, _stop_existing_preview)
            _stop_idle_shared_ingest(room_id, reason="preview reattached to shared recording")
        def _set_preview_on():
            current = manager.get_room(room_id)
            if current is not None:
                current.preview_enabled = True
            return True
        try:
            await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_set_preview_on)
            )
        except Exception as exc:
            _log.debug("preview state sync failed after shared reattach: %s", exc)
        return True
    # 不要在注册期调用 asyncio.get_event_loop()：Python 3.12+ 在无运行中
    # 事件循环时会抛 RuntimeError，导致 handler 注册整体失败。改为惰性解析，
    # 并在 on_connect / 首个异步入口捕获真正的 WS 循环。
    _ws_loop_holder: dict[str, asyncio.AbstractEventLoop | None] = {'loop': None}
    def _queue_rooms_update(*_args, **_kwargs):
        """编排线程 tick 回调：走 _broadcast_rooms 节流/coalesce，避免高频 tick 绕过 300ms 合并。"""
        loop = _ws_loop_holder.get('loop')
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(_broadcast_rooms)
                return
            except Exception as exc:
                _log.debug("schedule _broadcast_rooms failed: %s", exc)
        # WS loop 尚未就绪时降级直发（仍由 drain_merge 做 last-value coalesce）
        bridge.queue_broadcast({
            'type': 'rooms_updated',
            'data': _pre_redacted_rooms_updated(manager),
        })
    def _queue_recording_size_patches(*_args, **_kwargs):
        """中频 tick：仅对录制中房间推送增量 room_updated，避免全量 rooms_updated。"""
        from lsc.core.services.ingest_registry import get_shared_ingest_registry
        from lsc.core.services.runtime_health import build_room_health
        ingest_registry = get_shared_ingest_registry()
        patches: list[dict[str, Any]] = []
        for room in manager.list_rooms():
            if not getattr(room, 'is_recording', False) and not getattr(room, 'is_reconnecting', False):
                continue
            room_id = getattr(room, 'room_id', '') or ''
            if not room_id:
                continue
            patches.append({
                'room_id': room_id,
                'record_size_mb': getattr(room, 'record_size_mb', 0) or 0,
                'record_output_path': getattr(room, 'record_output_path', '') or '',
                'dvr_output_path': getattr(room, 'dvr_output_path', '') or '',
                'record_manifest_path': getattr(room, 'record_manifest_path', '') or '',
                'is_recording': bool(getattr(room, 'is_recording', False)),
                'is_reconnecting': bool(getattr(room, 'is_reconnecting', False)),
                'is_recording_starting': room_id in _recording_starting,
                # last_error 可能携带 CDN 签名 URL，与全量快照（:3011）同样过 redact
                'last_error': redact_text(getattr(room, 'last_error', '') or ''),
                'pipeline_health': build_room_health(
                    room,
                    supervisor=ingest_registry.get_supervisor_if_exists(room_id),
                ),
            })
        if not patches:
            return
        def _emit() -> None:
            for patch in patches:
                bridge.queue_broadcast({'type': 'room_updated', 'data': patch})
        loop = _ws_loop_holder.get('loop')
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(_emit)
                return
            except Exception as exc:
                _log.debug("schedule room_updated patches failed: %s", exc)
        _emit()
    # 连接/录制均通过后台 worker 异步完成，状态变更发生在 EventBus emit 时，
    # 必须在此补充 rooms_updated 广播，否则前端房间卡片状态永远停留在旧值。
    # BroadcastHub 已订阅 room_connect_finished / batch_record_progress / recording_stopped
    # 做 WS 专用 payload；此处再订同一事件做 rooms_updated（与旧 bridge+handler 双 connect 同构）。
    # 纪律：订阅回调在编排线程同步执行，禁止再 orch.call 写操作（重入死锁风险）。
    bus = manager.bus
    bus.subscribe("room_connect_finished", lambda *_a: (_queue_rooms_update(), _persist_current_rooms(manager)))
    bus.subscribe("batch_record_progress", lambda *_a: _queue_rooms_update())
    bus.subscribe("batch_record_finished", lambda *_a: _queue_rooms_update())
    # 中频 tick：增量刷新录制文件大小；低频 tick：全量 snapshot 愈合漂移
    bus.subscribe("medium_tick", lambda: _queue_recording_size_patches())
    bus.subscribe("low_tick", lambda: _queue_rooms_update())
    def _capture_ws_loop(loop: asyncio.AbstractEventLoop | None = None) -> asyncio.AbstractEventLoop | None:
        if loop is not None and not loop.is_closed():
            _ws_loop_holder['loop'] = loop
            return loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and not running.is_closed():
            _ws_loop_holder['loop'] = running
            return running
        cached = _ws_loop_holder.get('loop')
        if cached is not None and not cached.is_closed():
            return cached
        return None
    def _on_manager_recording_stopped_offline(room_id: str, reason: str, message: str) -> None:
        """录制侧重连判定下播时，把预览降级为「本地文件回看」（不再启动文件流）。"""
        if reason != 'offline':
            return
        loop = _capture_ws_loop()
        if loop is None or not loop.is_running():
            _log.debug(
                "skip offline degraded preview: no running WS loop (room_id=%s)",
                room_id,
            )
            return
        asyncio.run_coroutine_threadsafe(
            _degrade_preview_offline(
                server,
                manager,
                bridge,
                room_id,
                loop,
                offline_message=message,
                stop_recording_if_active=False,
            ),
            loop,
        )
    bus.subscribe("recording_stopped", _on_manager_recording_stopped_offline)
    def _on_recording_reconnected(room_id: str) -> None:
        """录制重连成功后重新挂载共享进样预览。
        录制重连（快速路径）会 stop 整个 SharedRoomIngest 并清空预览订阅者，
        而 MSE 自动重连循环可能先行耗尽导致 preview_enabled 被置 false。
        此处兜底重新 attach 预览，恢复画面而无需用户手动重开。
        """
        loop = _capture_ws_loop()
        if loop is None or not loop.is_running():
            _log.debug(
                "skip shared preview reattach on reconnect: no running WS loop (room_id=%s)",
                room_id,
            )
            return
        asyncio.run_coroutine_threadsafe(
            _reattach_shared_preview_after_recording_start(room_id, True),
            loop,
        )
    bus.subscribe("recording_reconnected", _on_recording_reconnected)
    def _broadcast_system_stats():
        """广播系统资源快照到前端。"""
        try:
            settings = load_settings()
            output_dir = _expand_user_path(settings.get('output_dir', ''))
            stats = collect_system_stats(
                output_dir,
                extra=_system_stats_extra(bridge),
            )
            bridge.queue_broadcast({'type': 'system_stats', 'data': stats})
        except Exception as exc:
            _log.debug("System stats broadcast failed: %s", exc)
    bus.subscribe("low_tick", lambda: _broadcast_system_stats())
    @server.on_connect
    async def handle_connect(websocket):
        """新客户端连接时推送当前房间列表与设置。
        持久化房间已在 ``main.py`` 启动 WebSocket 前恢复到 manager；这里不再重复
        从磁盘加载，避免前端重连时重复创建房间。若本进程内已有房间（例如前端
        热重连），则推送内存中的当前列表。
        """
        _capture_ws_loop()
        # 推送启动阶段已经恢复好的 manager 房间
        await websocket.send(json.dumps({
            'type': 'rooms_loaded',
            'data': {'rooms': _rooms_list(manager)},
        }))
        # 推送已保存的设置（含 appSettings 主题/语言等），确保前端启动时恢复记忆
        try:
            saved = dict(load_settings())
            saved['timeline_replay_seconds'] = _normalize_timeline_replay_seconds(
                saved.get('timeline_replay_seconds')
            )
            await websocket.send(json.dumps({
                'type': 'settings_loaded',
                'data': saved,
            }))
        except Exception as exc:
            _log.error("Push settings on connect failed: %s", exc)
        # 推送当前持续分析状态（如果有）
        with _analysis_jobs_lock:
            _ct_items = list(_continuous_tasks.items())
        if _ct_items:
            active_room_id, task = _ct_items[0]
            phase = 'finalizing' if task.get('finalizing') else ('completed' if task.get('completed') else 'running')
            scan_range = task.get('scan_range', (0.0, 0.0))
            await websocket.send(json.dumps({
                'type': 'continuous_analysis_status',
                'data': {
                    'running': phase != 'completed',
                    'room_id': active_room_id,
                    'target_room_ids': task.get('target_room_ids', []),
                    'mode': task.get('mode', 'scene'),
                    'analyzed_duration': task.get('last_analyzed', 0.0),
                    'total_highlights': len(task.get('highlights', [])),
                    'phase': phase,
                    'updated_at': time.time(),
                    'scan_mode': 'full' if task.get('full_rescan') else 'incremental',
                    'scan_range': list(scan_range) if isinstance(scan_range, tuple) else scan_range,
                    'scan_timeout': task.get('scan_timeout', 120),
                    'full_rescan': bool(task.get('full_rescan', False)),
                    'refine_with_ocr': bool(task.get('refine_with_ocr', False)),
                    'progress': min(100.0, max(0.0, (task.get('last_analyzed', 0.0) / max(float(scan_range[1]) if isinstance(scan_range, tuple) and len(scan_range) > 1 else 1.0, 1.0)) * 100.0)),
                },
            }))
        # 预检测 NVENC 可用性（在后台线程中执行，不阻塞连接流程）
        # 首次预览时无需再等待 NVENC 检测，减少 1-3 秒延迟
        def _precheck_nvenc():
            try:
                from lsc.core.services.mse_streamer import _check_nvenc
                _check_nvenc()
            except Exception as exc:
                _log.warning("NVENC precheck failed: %s", exc)
        asyncio.get_running_loop().run_in_executor(None, _precheck_nvenc)
    @server.on('get_rooms')
    async def handle_get_rooms(data):
        """获取当前所有房间列表。"""
        def _do_get():
            return {'rooms': _rooms_list(manager)}
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            _bridge_executor, lambda: bridge.manager.call(_do_get)
        )
        _log.debug("获取房间列表: %d 个", len(result['rooms']))
        return result
    @server.on('refresh_room_status')
    async def handle_refresh_room_status(data):
        """刷新房间状态：清除错误标记，不阻断正在进行的录制/预览/分析。
        只清除 last_error / preview_error 等瞬态错误字段，
        不触碰 is_recording / is_reconnecting / is_connecting 等运行状态。
        正在重连的房间保留错误信息（用户需要看到重连进度）。
        """
        room_id = data.get('room_id')
        def _do_refresh():
            rooms_to_refresh = []
            if room_id:
                room = manager.get_room(room_id)
                if room:
                    rooms_to_refresh = [room]
            else:
                rooms_to_refresh = list(manager._rooms.values())
            refreshed = 0
            for room in rooms_to_refresh:
                if getattr(room, 'is_reconnecting', False):
                    continue
                if getattr(room, 'last_error', None):
                    room.last_error = None  # type: ignore[assignment]
                    refreshed += 1
                if getattr(room, 'preview_error', None):
                    room.preview_error = None  # type: ignore[assignment]
                    refreshed += 1
            return refreshed
        loop = asyncio.get_running_loop()
        refreshed = await loop.run_in_executor(
            _bridge_executor, lambda: bridge.manager.call(_do_refresh)
        )
        _broadcast_rooms()
        _log.info("刷新房间状态: %d 个房间错误已清除", refreshed)
        return {'success': True, 'refreshed': refreshed}
    @server.on('save_rooms')
    async def handle_save_rooms(data):
        """保存前端传入的房间列表。

        这是 rooms.json 的**第二条写入口**，判据必须与 `add_room` 同源：
        过去它只查"是不是字符串"，既没有 URL 结构校验，也没有房间数上限 ——
        一次批量保存就能绕过 `MAX_ROOMS` 写入任意多房间并把脏 URL 落盘。
        """
        rooms = data.get('rooms', [])
        if not isinstance(rooms, list):
            _log.warning("save_rooms 校验失败: rooms 不是列表")
            return {'success': False, 'error': 'rooms 必须是列表'}
        max_rooms = _get_configured_max_rooms()
        if len(rooms) > max_rooms:
            _log.warning("save_rooms 校验失败: %d 个房间超过上限 %d", len(rooms), max_rooms)
            return {'success': False, 'error': f'房间数超过上限（最多 {max_rooms} 个）'}
        for index, room in enumerate(rooms):
            if not isinstance(room, dict):
                _log.warning("save_rooms 校验失败: 房间数据不是对象")
                return {'success': False, 'error': '房间数据必须是对象'}
            room_id = room.get('room_id')
            if not isinstance(room_id, str) or not room_id.strip():
                _log.warning("save_rooms 校验失败: room_id 不是非空字符串 (index=%s)", index)
                return {'success': False, 'error': 'room_id 必须是非空字符串'}
            url, shape_error = _room_url_shape(room.get('room_url'))
            if shape_error is not None:
                _log.warning("save_rooms 校验失败: 第 %s 个房间 URL 非法 (%s)", index, shape_error)
                return {'success': False, 'error': f'第 {index + 1} 个房间链接非法：{shape_error}'}
        success = save_rooms(rooms)
        _log.info("save_rooms: 保存 %d 个房间, success=%s", len(rooms), success)
        return {'success': success}
    async def _validate_url_with_timeout(url: object) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    _recording_executor,
                    _validate_room_url_candidate,
                    url,
                ),
                timeout=30.0,
            )
        except asyncio.TimeoutError:
            clean_url = url.strip() if isinstance(url, str) else ""
            _log.warning("验证直播间链接超时: url=%s", redact_url(clean_url))
            return _invalid_room_url_result(
                clean_url,
                "验证直播间链接超时，请检查网络后重试",
                "validation_timeout",
            )
        except Exception as exc:
            clean_url = url.strip() if isinstance(url, str) else ""
            _log.error("验证直播间链接异常: url=%s, error=%s", redact_url(clean_url), redact_text(exc))
            return _invalid_room_url_result(
                clean_url,
                redact_text(humanize_error(str(exc))),
                "validation_failed",
            )
    @server.on('validate_room_url')
    async def handle_validate_room_url(data):
        """验证单个直播间链接，不创建房间。"""
        result = await _validate_url_with_timeout(data.get('url', ''))
        return {
            'success': bool(result.get('valid')),
            **result,
        }
    @server.on('validate_room_urls')
    async def handle_validate_room_urls(data):
        """并行验证一批直播间链接；任一无效时整批不应进入添加流程。"""
        urls = data.get('urls', [])
        if not isinstance(urls, list):
            return {
                'success': False,
                'valid': False,
                'results': [],
                'error': 'urls 必须是链接列表',
            }
        if not urls:
            return {
                'success': False,
                'valid': False,
                'results': [],
                'error': '请输入直播间链接',
            }
        if len(urls) > _MAX_ROOM_URLS_PER_ADD:
            return {
                'success': False,
                'valid': False,
                'results': [],
                'error': f'一次最多验证 {_MAX_ROOM_URLS_PER_ADD} 个直播间链接',
            }
        results = await asyncio.gather(*(_validate_url_with_timeout(url) for url in urls))
        all_valid = all(bool(result.get('valid')) for result in results)
        invalid_count = sum(1 for result in results if not result.get('valid'))
        _log.info(
            "直播间链接验证完成: total=%d, valid=%d, invalid=%d",
            len(results),
            len(results) - invalid_count,
            invalid_count,
        )
        response: dict[str, Any] = {
            'success': all_valid,
            'valid': all_valid,
            'results': results,
        }
        if not all_valid:
            response['error'] = (
                results[0].get('error', '直播间链接无效')
                if len(results) == 1
                else f'有 {invalid_count} 个链接未通过验证，请修正后重试'
            )
        return response
    @server.on('add_room')
    async def handle_add_room(data):
        """添加新房间（通过直播间 URL）。"""
        url = data.get('url', '').strip()
        if not url:
            return {'success': False, 'error': '请输入直播间链接'}
        _log.info("添加房间: url=%s", redact_url(url))
        def _add():
            return manager.add_room(url)
        try:
            room = await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_add, timeout=30.0)
            )
        except TimeoutError:
            _log.warning("添加房间超时: url=%s", redact_url(url))
            return {'success': False, 'error': '添加房间超时，请重试', 'suggestion': '请检查网络连接，或稍后重试'}
        except Exception as exc:
            _log.error("添加房间异常: url=%s, error=%s", redact_url(url), redact_text(exc))
            return _error_response(exc)
        if room is None:
            # 判断失败原因：是重复房间还是达到上限
            url_norm = url.strip().rstrip("/").lower()
            existing_urls = [
                getattr(r, "room_url", "").strip().rstrip("/").lower()
                for r in manager.list_rooms()
            ]
            if url_norm in existing_urls:
                _log.warning("添加房间失败（房间已存在）: url=%s", redact_url(url))
                return {'success': False, 'error': '该直播间已在列表中，无需重复添加'}
            _log.warning("添加房间失败（达上限）: url=%s", redact_url(url))
            return {'success': False, 'error': '房间数已达上限（最多支持 12 间）'}
        _broadcast_rooms()
        _persist_current_rooms(manager)
        _log.info("房间添加成功: room_id=%s, platform=%s, streamer=%s", room.room_id, room.platform, room.streamer_name)
        return {'success': True, 'room_id': room.room_id}
    @server.on('connect_room')
    async def handle_connect_room(data):
        """连接指定房间的直播间。
        async_mode 下本响应仅表示「是否受理」后台连接任务，真正结果由
        ``room_connect_finished`` 广播。契约：
        - 受理成功: ``{success: True, accepted: True, async: True, room_id}``
        - 已在连接 / 启动失败: ``{success: False, accepted: False, error, room_id}``
        """
        room_id = data.get('room_id')
        if not room_id:
            return {'success': False, 'accepted': False, 'error': 'room_id is required'}
        _log.info("连接房间: room_id=%s", room_id)
        def _connect():
            settings = load_settings()
            return manager.connect_room(room_id, async_mode=True, quality_preset=settings.get('quality', '原画'))
        try:
            accepted = await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_connect)
            )
        except Exception as exc:
            _log.error("连接房间异常: room_id=%s, error=%s", room_id, exc)
            return {
                'success': False,
                'accepted': False,
                'error': humanize_error(str(exc)),
                'room_id': room_id,
            }
        _broadcast_rooms(force=True)
        if not accepted:
            _log.info("连接房间未受理: room_id=%s (已在连接中或房间不存在)", room_id)
            return {
                'success': False,
                'accepted': False,
                'error': '房间不存在或已在连接中',
                'room_id': room_id,
            }
        _log.info("连接房间已受理(异步): room_id=%s", room_id)
        return {
            'success': True,
            'accepted': True,
            'room_id': room_id,
            'async': True,
        }
    @server.on('disconnect_room')
    async def handle_disconnect_room(data):
        """断开指定房间的连接。"""
        room_id = data.get('room_id')
        if not room_id:
            return {'error': 'room_id is required'}
        _log.info("断开房间连接: room_id=%s", room_id)
        # 清理 MSE streamer，防止僵尸 streamer 阻止后续预览启动
        stale_streamer = _preview_stream_registry().pop(room_id)
        if stale_streamer is not None:
            _log.info("清理断开房间的 MSE streamer: room_id=%s", room_id)
            def _stop_streamer():
                try:
                    stale_streamer.stop()
                except Exception as exc:
                    _log.debug("停止 streamer 失败 (disconnect): %s", exc)
            await asyncio.get_running_loop().run_in_executor(_bridge_executor, _stop_streamer)
            _stop_idle_shared_ingest(room_id, reason="room disconnected")
        # 房间断开时：仅当断开的房间是参考房或对齐组剩余不足 2 个房间时，
        # 才全组失效 TimelineContext；否则仅从对齐组移除该房间，保留公共轴
        def _soft_disconnect():
            svc = get_timeline_service()
            ctx = svc.get_active_timeline_for_room(room_id)
            if ctx is None:
                return {'invalidated': False, 'reason': 'no_timeline'}
            # 检查断开的房间是否为参考房
            if ctx.reference_room_id == room_id:
                svc.invalidate_timeline(ctx.timeline_id, f"reference_disconnected:{room_id}")
                return {'invalidated': True, 'reason': 'reference_room_disconnected'}
            # 检查剩余的活跃房间数量（排除当前断房的 timeline 绑定）
            remaining = [rid for rid in ctx.room_snapshots if rid != room_id]
            if len(remaining) < 2:
                svc.invalidate_timeline(ctx.timeline_id, f"rooms_below_minimum:{room_id}")
                return {'invalidated': True, 'reason': 'insufficient_rooms'}
            # 非参考房且剩余 >=2：仅清除该房间的 align_group_id，保留 TimelineContext
            room = manager.get_room(room_id)
            if room is not None:
                room.align_group_id = ''
                room.content_offset = 0.0
            _log.info(
                "非参考房断开，保留公共轴: room_id=%s, timeline_id=%s, remaining=%d",
                room_id, ctx.timeline_id, len(remaining),
            )
            return {'invalidated': False, 'reason': 'room_removed_from_group'}
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_soft_disconnect),
            )
            if result.get('invalidated'):
                _invalidate_msg = (
                    "参考房断开，公共时间轴已失效，请重新一键对齐"
                    if result.get('reason') == 'reference_room_disconnected'
                    else "对齐组房间不足 2 个，公共时间轴已失效，请重新一键对齐"
                )
                bridge.queue_broadcast({
                    'type': 'timeline_invalidated_broadcast',
                    'data': {'message': _invalidate_msg, 'reason': result.get('reason')},
                })
            else:
                _log.info("断房保留公共轴: room_id=%s, msg=%s", room_id, result.get('reason'))
                bridge.queue_broadcast({
                    'type': 'timeline_room_removed',
                    'data': {
                        'room_id': room_id,
                        'message': f'已断开房间 {room_id[:8]}...，公共时间轴仍可用',
                    },
                })
        except Exception as exc:
            _log.warning("软断房判断失败，回退全组失效: room_id=%s, error=%s", room_id, exc)
            _invalidate_room_timeline(room_id, reason=f"room_disconnected_fallback:{room_id}")
        manager.submit(manager.disconnect_room, room_id)
        _broadcast_rooms(force=True)
        _log.info("断开连接指令已提交: room_id=%s", room_id)
        return {'success': True}
    @server.on('set_preview_muted')
    async def handle_set_preview_muted(data):
        """设置房间预览静音状态。"""
        room_id = data.get('room_id')
        muted = bool(data.get('muted', False))
        if not room_id:
            return {'error': 'room_id is required'}
        _log.debug("设置静音: room_id=%s, muted=%s", room_id, muted)
        # 必须等编排线程写完 preview_muted 再广播，否则会用旧值覆盖前端乐观更新
        try:
            await asyncio.get_running_loop().run_in_executor(
                _bridge_executor,
                lambda: bridge.manager.call(manager.set_preview_muted, room_id, muted),
            )
        except Exception as exc:
            _log.warning("设置静音失败: room_id=%s, error=%s", room_id, exc)
            return {'success': False, 'error': humanize_error(str(exc)), 'room_id': room_id}
        _broadcast_rooms(force=True)
        return {'success': True, 'room_id': room_id}
    @server.on('set_preview_quality')
    async def handle_set_preview_quality(data):
        """保存预览画质并立即重启预览以生效（支持录制中切换）。"""
        room_id = data.get('room_id')
        quality = data.get('quality')
        if not room_id or not quality:
            return {'success': False, 'error': 'room_id and quality are required'}
        _quality_map = {
            'original': '原画', 'hd': '高清', 'sd': '标清', 'ld': '流畅',
            'high': '高清', 'medium': '标清', 'low': '流畅',
            '原画': '原画', '高清': '高清', '标清': '标清', '流畅': '流畅',
        }
        quality = _quality_map.get(quality, quality)
        _log.info("保存预览画质: room_id=%s, quality=%s", room_id, quality)
        # 1. 保存到全局 settings
        settings = load_settings()
        settings['preview_quality'] = quality
        save_settings(settings)
        # 2. 更新 room.preview_quality（前端可感知当前画质）
        def _set_room_quality():
            room = manager.get_room(room_id)
            if room is not None:
                room.preview_quality = quality
            return room is not None
        try:
            await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_set_room_quality)
            )
        except Exception as exc:
            _log.warning("更新 room.preview_quality 失败: room_id=%s, error=%s", room_id, exc)
        # 3. 如果预览正在运行，重启预览以应用新画质
        def _check_preview():
            room = manager.get_room(room_id)
            if room is not None:
                return room.preview_enabled and room.is_connected
            return False
        try:
            was_preview_enabled = await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_check_preview)
            )
        except Exception:
            was_preview_enabled = False
        if was_preview_enabled:
            _log.info("重启预览以应用新画质: room_id=%s, quality=%s", room_id, quality)
            # 停止预览（等 stop 完成再启动，消除竞态）
            try:
                await _handle_mse_preview(server, manager, room_id, False, {'mode': 'mse'})
            except Exception as exc:
                _log.warning("停止预览失败(画质切换): room_id=%s, error=%s", room_id, exc)
            # 重新启动预览（force_restart=True 确保录制中也重启 FFmpeg）
            try:
                await _handle_mse_preview(server, manager, room_id, True, {'mode': 'mse'}, force_restart=True)
            except Exception as exc:
                _log.error("重启预览失败: room_id=%s, error=%s", room_id, exc)
        _broadcast_rooms()
        return {'success': True}
    @server.on('remove_room')
    async def handle_remove_room(data):
        """移除指定房间。"""
        room_id = data.get('room_id')
        if not room_id:
            return {'error': 'room_id is required'}
        _log.info("移除房间: room_id=%s", room_id)
        # 房间被移除：终态权威快照一并清掉，避免房间重新加入后旧快照被当成权威集合。
        _clear_authority_snapshot(room_id)
        # 同时注销该房间按 room:round_key / room_id 登记的切片账本与标签计数器。
        # 缺这一步时，反复增删房间会让这些注册表只增不减（长挂机内存累积），
        # 且重新加入同名房间会继承上一场的"已删除 tombstone / 已入列键"从而吞掉广播。
        _forget_room_registries(room_id)
        stale_streamer = _preview_stream_registry().pop(room_id)
        if stale_streamer is not None:
            _log.info("清理移除房间的 MSE streamer: room_id=%s", room_id)
            def _stop_streamer():
                try:
                    stale_streamer.stop()
                except Exception as exc:
                    _log.debug("停止 streamer 失败 (remove): %s", exc)
            await asyncio.get_running_loop().run_in_executor(_bridge_executor, _stop_streamer)
            _stop_idle_shared_ingest(room_id, reason="room removed")
        # 房间移除时：采用与 disconnect 相同的软失效策略
        def _soft_remove():
            svc = get_timeline_service()
            ctx = svc.get_active_timeline_for_room(room_id)
            if ctx is None:
                return {'invalidated': False, 'reason': 'no_timeline'}
            if ctx.reference_room_id == room_id:
                svc.invalidate_timeline(ctx.timeline_id, f"reference_removed:{room_id}")
                return {'invalidated': True, 'reason': 'reference_room_removed'}
            remaining = [rid for rid in ctx.room_snapshots if rid != room_id]
            if len(remaining) < 2:
                svc.invalidate_timeline(ctx.timeline_id, f"rooms_below_minimum_removal:{room_id}")
                return {'invalidated': True, 'reason': 'insufficient_rooms'}
            room = manager.get_room(room_id)
            if room is not None:
                room.align_group_id = ''
                room.content_offset = 0.0
            return {'invalidated': False, 'reason': 'room_removed_from_group'}
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                _bridge_executor, lambda: bridge.manager.call(_soft_remove),
            )
            if result.get('invalidated'):
                _invalidate_msg = (
                    "参考房被移除，公共时间轴已失效，请重新一键对齐"
                    if result.get('reason') == 'reference_room_removed'
                    else "对齐组房间不足 2 个，公共时间轴已失效，请重新一键对齐"
                )
                bridge.queue_broadcast({
                    'type': 'timeline_invalidated_broadcast',
                    'data': {'message': _invalidate_msg, 'reason': result.get('reason')},
                })
            else:
                bridge.queue_broadcast({
                    'type': 'timeline_room_removed',
                    'data': {
                        'room_id': room_id,
                        'message': f'已移除房间 {room_id[:8]}...，公共时间轴仍可用',
                    },
                })
        except Exception as exc:
            _log.warning("软移除判断失败，回退全组失效: room_id=%s, error=%s", room_id, exc)
            _invalidate_room_timeline(room_id, reason=f"room_removed_fallback:{room_id}")
        await asyncio.get_running_loop().run_in_executor(
            _bridge_executor, lambda: bridge.manager.call(manager.remove_room, room_id)
        )
        _broadcast_rooms()
        _persist_current_rooms(manager)
        _log.info("房间已移除: room_id=%s", room_id)
        return {'success': True}
    @server.on('seek')
    async def handle_seek(data):
        """跳转到指定时间位置。"""
        room_id = data.get('room_id')
        time_pos = safe_float(data.get('time', 0))
        if not room_id:
            return {'error': 'room_id is required'}
        _log.debug("seek: room_id=%s, time=%.2f", room_id, time_pos)
        def _seek():
            room = manager.get_room(room_id)
            if room is None or room.controller is None:
                return False
            controller = room.controller
            controller.current_sec = time_pos
            widget = room.preview_widget
            if widget is not None:
                seek_fn = getattr(widget, 'seek', None)
                if callable(seek_fn):
                    try:
                        seek_fn(time_pos)
                        return True
                    except Exception as exc:
                        _log.debug("操作异常（已忽略）: %s", exc)
            return True
        success = await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_seek))
        return {'success': bool(success)}
    @server.on('set_preview_clock')
    async def handle_set_preview_clock(data):
        """记录直播 MSE 当前 epoch 的录制轴→预览轴映射。
        前端同时发送 video.currentTime 与 Date.now()；后端用同一台机器的
        monotonic 时钟换算录制文件已运行时长，从而得到不依赖固定延迟的映射。
        该映射只在当前 recording_id / preview_epoch_id 内有效。
        """
        room_id = str(data.get('room_id') or '').strip()
        preview_epoch_id = str(data.get('preview_epoch_id') or '').strip()
        preview_time = safe_float(data.get('preview_current_time'), -1.0)
        sample_epoch_ms = safe_float(data.get('sample_epoch_ms'), 0.0)
        if not room_id:
            return {'success': False, 'error': 'room_id is required'}
        if preview_time < 0.0 or sample_epoch_ms <= 0.0:
            return {'success': False, 'room_id': room_id, 'accepted': False, 'reason': 'invalid_sample'}
        now_epoch = time.time()
        sample_age = now_epoch - sample_epoch_ms / 1000.0
        if abs(sample_age) > _PREVIEW_CLOCK_MAX_SAMPLE_AGE_SEC:
            return {'success': False, 'room_id': room_id, 'accepted': False, 'reason': 'stale_sample'}
        sample_mono = _epoch_ms_to_mono(sample_epoch_ms)
        sample_updated_mono = time.monotonic()
        def _set_clock():
            room = manager.get_room(room_id)
            if room is None:
                return {'accepted': False, 'reason': 'room_not_found'}
            if not room.preview_enabled or getattr(room, 'preview_mode', 'live_mse') != 'live_mse':
                return {'accepted': False, 'reason': 'preview_not_live'}
            current_epoch = str(getattr(room, 'preview_epoch_id', '') or '')
            if current_epoch and preview_epoch_id and current_epoch != preview_epoch_id:
                return {
                    'accepted': False,
                    'reason': 'preview_epoch_mismatch',
                    'preview_epoch_id': current_epoch,
                }
            if not room.is_recording and not getattr(room, 'is_reconnecting', False):
                return {'accepted': False, 'reason': 'recording_not_active'}
            recording_start = _recording_media_start(room)
            if recording_start <= 0.0:
                return {'accepted': False, 'reason': 'recording_clock_unavailable'}
            recording_elapsed = sample_mono - recording_start
            if recording_elapsed < -5.0:
                return {'accepted': False, 'reason': 'sample_before_recording'}
            delta = _compute_recording_to_preview_delta(
                preview_time,
                sample_mono,
                recording_start,
            )
            if abs(delta) > _PREVIEW_CLOCK_MAX_ABS_DELTA_SEC:
                return {'accepted': False, 'reason': 'delta_out_of_range'}
            actual_epoch = current_epoch or preview_epoch_id
            room.recording_to_preview_delta = float(delta)
            room.preview_clock_epoch_id = actual_epoch
            room.preview_clock_anchor_mono = sample_mono - preview_time
            room.preview_clock_anchor_time = preview_time
            room.preview_clock_updated_mono = sample_updated_mono
            _log.info(
                "预览时钟校准: room=%s, epoch=%s, recording_elapsed=%.3f, preview=%.3f, delta=%.3f",
                room_id,
                actual_epoch,
                recording_elapsed,
                preview_time,
                delta,
            )
            return {
                'accepted': True,
                'recording_to_preview_delta': float(delta),
                'preview_clock_epoch_id': actual_epoch,
                'recording_id': str(getattr(room, 'recording_id', '') or ''),
                'sample_epoch_ms': sample_epoch_ms,
            }
        result = await asyncio.get_running_loop().run_in_executor(
            _bridge_executor,
            lambda: bridge.manager.call(_set_clock),
        )
        if not result.get('accepted'):
            return {
                'success': False,
                'room_id': room_id,
                **result,
            }
        return {
            'success': True,
            'room_id': room_id,
            **result,
        }
    @server.on('start_recording_review')
    async def handle_start_recording_review(data):
        """已废弃（方案 A，2026-09-11）：回看不再经后端流通道。

        保留声明式桩，避免旧前端版本误用后**静默失败**：回看 = 前端直接播本地录制文件
        （录制中用 record_output_path 同目录的 .dvr.mp4 镜像，否则用 record_output_path）。
        """
        _log.info(
            "start_recording_review 已废弃（回看改前端本地文件播放）: room_id=%s",
            (data or {}).get('room_id'),
        )
        return {
            'success': False,
            'error': 'deprecated: use local file playback',
            'room_id': (data or {}).get('room_id'),
        }
    @server.on('close_recording_review')
    async def handle_close_recording_review(data):
        """已废弃（方案 A，2026-09-11）：退出回看改为前端本地通道切换，后端无状态可清。"""
        _log.info(
            "close_recording_review 已废弃（回看改前端本地文件播放）: room_id=%s",
            (data or {}).get('room_id'),
        )
        return {
            'success': False,
            'error': 'deprecated: use local file playback',
            'room_id': (data or {}).get('room_id'),
        }
    @server.on('set_mark_in')
    async def handle_set_mark_in(data):
        """设置入点（剪辑起始标记）。
        live=True（默认）：实时按键标记，捕获 wallclock 用于精确导出映射。
        live=False：时间线拖动标记，不捕获 wallclock，导出时走降级路径。
        """
        room_id = data.get('room_id')
        if not room_id:
            return {'error': 'room_id is required'}
        time_value = data.get('time')
        live = data.get('live', True)
        _log.debug("设置入点: room_id=%s, time=%s, live=%s", room_id, time_value, live)
        # 支持显式传入精确计算的 wallclock（如回看或拖动微调）；未传入时 live=True 取当前 monotonic
        wallclock_val = data.get('wallclock')
        captured_wallclock: float | None
        if wallclock_val is not None:
            captured_wallclock = float(wallclock_val)
        else:
            captured_wallclock = time.monotonic() if live else None
        # 删除入点 (time: null) 场景不需要 wallclock
        if time_value is None and 'time' in data:
            captured_wallclock = None
        def _mark():
            room = manager.get_room(room_id)
            if room is None:
                return None
            if time_value is None and 'time' in data:
                # time: null → 删除入点
                room.mark_in = None
                room.mark_in_wallclock = None
                return None
            if time_value is not None:
                room.mark_in = float(time_value)
            else:
                room.mark_in = _get_current_pos(room)
            room.mark_in_wallclock = captured_wallclock
            return room.mark_in
        value = await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_mark))
        _broadcast_rooms()
        return {'success': True, 'mark_in': value}
    @server.on('set_mark_out')
    async def handle_set_mark_out(data):
        """设置出点（剪辑结束标记）。
        live=True（默认）：实时按键标记，捕获 wallclock 用于精确导出映射。
        live=False：时间线拖动标记，不捕获 wallclock，导出时走降级路径。
        """
        room_id = data.get('room_id')
        if not room_id:
            return {'error': 'room_id is required'}
        time_value = data.get('time')
        live = data.get('live', True)
        _log.debug("设置出点: room_id=%s, time=%s, live=%s", room_id, time_value, live)
        # 支持显式传入精确计算的 wallclock（如回看或拖动微调）；未传入时 live=True 取当前 monotonic
        wallclock_val = data.get('wallclock')
        captured_wallclock: float | None
        if wallclock_val is not None:
            captured_wallclock = float(wallclock_val)
        else:
            captured_wallclock = time.monotonic() if live else None
        if time_value is None and 'time' in data:
            captured_wallclock = None
        def _mark():
            room = manager.get_room(room_id)
            if room is None:
                return None
            if time_value is None and 'time' in data:
                # time: null → 删除出点
                room.mark_out = None
                room.mark_out_wallclock = None
                return None
            if time_value is not None:
                room.mark_out = float(time_value)
            else:
                room.mark_out = _get_current_pos(room)
            room.mark_out_wallclock = captured_wallclock
            return room.mark_out
        value = await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_mark))
        _broadcast_rooms()
        return {'success': True, 'mark_out': value}
    @server.on('toggle_play_pause')
    async def handle_toggle_play_pause(data):
        """切换预览播放/暂停。"""
        room_id = data.get('room_id')
        if not room_id:
            return {'error': 'room_id is required'}
        _log.debug("切换播放/暂停: room_id=%s", room_id)
        def _toggle():
            room = manager.get_room(room_id)
            if room is None:
                return False
            room.preview_paused = not room.preview_paused
            _log.debug("toggle_play_pause: room_id=%s, paused=%s", room_id, room.preview_paused)
            widget = room.preview_widget
            if widget is not None:
                pause_fn = getattr(widget, 'pause', None)
                if callable(pause_fn):
                    try:
                        pause_fn(room.preview_paused)
                        return True
                    except Exception as exc:
                        _log.debug("操作异常（已忽略）: %s", exc)
            return True
        success = await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_toggle))
        _broadcast_rooms()
        return {'success': bool(success)}
    @server.on('get_disk_usage')
    async def handle_get_disk_usage(data):
        """获取磁盘使用情况。"""
        _log.debug("获取磁盘使用情况")
        return get_disk_usage_info()
    @server.on('get_system_stats')
    async def handle_get_system_stats(data):
        """获取系统资源快照。"""
        _log.debug("获取系统资源快照")
        settings = load_settings()
        output_dir = _expand_user_path(settings.get('output_dir', ''))
        stats = collect_system_stats(output_dir, extra=_system_stats_extra(bridge))
        return {'type': 'system_stats', 'data': stats}
    @server.on('get_settings')
    async def handle_get_settings(data):
        """获取应用设置。"""
        _log.debug("获取应用设置")
        settings = dict(load_settings())
        # UI 缺省时回填运行时真值，避免开关显示与实际模式不一致
        if 'shared_ingest_enabled' not in settings:
            settings['shared_ingest_enabled'] = bool(
                getattr(load_config(), 'shared_ingest_enabled', False)
            )
        if 'ocr_accel' not in settings:
            settings['ocr_accel'] = 'dml'
        if 'jianying_draft_dir' not in settings:
            settings['jianying_draft_dir'] = ''
        settings['timeline_replay_seconds'] = _normalize_timeline_replay_seconds(
            settings.get('timeline_replay_seconds')
        )
        return settings
    @server.on('save_settings')
    async def handle_save_settings(data):
        """保存应用设置。"""
        if not isinstance(data, dict):
            _log.warning("save_settings 校验失败: data 不是对象")
            return {'success': False, 'error': '设置数据必须是对象'}
        if not isinstance(data.get('output_dir'), str):
            _log.warning("save_settings 校验失败: output_dir 不是字符串")
            return {'success': False, 'error': 'output_dir 必须是字符串'}
        if not _is_allowed_output_dir(data.get('output_dir', '')):
            _log.warning("save_settings 校验失败: output_dir 不在允许范围内")
            return {'success': False, 'error': '导出目录不在允许范围内'}
        if data.get('jianying_draft_dir') is not None and not isinstance(data.get('jianying_draft_dir'), str):
            _log.warning("save_settings 校验失败: jianying_draft_dir 不是字符串")
            return {'success': False, 'error': 'jianying_draft_dir 必须是字符串'}
        try:
            save_settings(data)
        except ValueError as exc:
            _log.warning("save_settings 校验失败: %s", exc)
            return {'success': False, 'error': str(exc)}
        except OSError as exc:
            _log.error("保存设置失败: %s", exc)
            return {'success': False, 'error': humanize_error(str(exc))}
        global _settings_cache, _settings_cache_mtime
        _settings_cache = None
        # 只清缓存不清 mtime 会让下一次 load_settings 命中「mtime 相等」捷径
        # 直接返回 None 并永久卡死；mtime 一并失效才会真正重读磁盘。
        _settings_cache_mtime = 0.0
        _log.info(
            "设置已保存: output_dir=%s, shared_ingest_enabled=%s, timeline_replay_seconds=%s",
            data.get('output_dir', ''),
            data.get('shared_ingest_enabled'),
            data.get('timeline_replay_seconds'),
        )
        return {'success': True}
    # check_dependencies 的唯一实现在这里，不在 alignment_handlers.py。
    # （server.on 对重复注册直接抛 ValueError，"按注册顺序后者优先/覆盖"的机制并不存在。）
    _DEPS_CHECK_CACHE_TTL = 30.0
    _deps_cache: dict[str, Any] = {'data': None, 'at': 0.0}
    @server.on('check_dependencies')
    async def handle_check_dependencies(data):
        """检测系统依赖状态：FFmpeg / FFprobe / NVENC / Python"""
        # 依赖在 30s 内不会变化：SplashScreen 与 Settings 打开各发一次，
        # 命中缓存避免重复跑 ffmpeg/ffprobe -version 子进程（各 5s 超时窗口）。
        if _deps_cache['data'] is not None and time.time() - _deps_cache['at'] < _DEPS_CHECK_CACHE_TTL:
            return _deps_cache['data']
        def _probe_dependencies() -> dict:
            # 子进程探测（2×5s 超时 + NVENC 探针）整体放 executor：
            # 缓存过期后的冷调用在事件循环内联执行会冻结所有房间消息 10s+
            from lsc.core.services.mse_streamer import _check_nvenc
            from lsc.utils.process_launcher import prepare_launch as _prepare_launch
            cfg = load_config()
            results: dict[str, Any] = {}
            # FFmpeg
            ffmpeg_path = cfg.ffmpeg_path or shutil.which("ffmpeg") or ""
            ffmpeg_ok = bool(ffmpeg_path) and os.path.isfile(ffmpeg_path)
            ffmpeg_version = ""
            if ffmpeg_ok:
                try:
                    env, cflags, cwd = _prepare_launch(ffmpeg_path)
                    r = run_hidden(
                        [ffmpeg_path, "-version"],
                        capture_output=True, text=True, timeout=5,
                        env=env, cwd=cwd,
                        **({"creationflags": cflags} if cflags else {}),
                    )
                    if r.returncode == 0:
                        ffmpeg_version = r.stdout.split('\n')[0].strip()
                except Exception as exc:
                    _log.debug("检测 FFmpeg 版本失败: %s", exc)
            results['ffmpeg'] = {'available': ffmpeg_ok, 'path': ffmpeg_path, 'version': ffmpeg_version}
            # FFprobe
            ffprobe_path = cfg.ffprobe_path or shutil.which("ffprobe") or ""
            ffprobe_ok = bool(ffprobe_path) and os.path.isfile(ffprobe_path)
            ffprobe_version = ""
            if ffprobe_ok:
                try:
                    env, cflags, cwd = _prepare_launch(ffprobe_path)
                    r = run_hidden(
                        [ffprobe_path, "-version"],
                        capture_output=True, text=True, timeout=5,
                        env=env, cwd=cwd,
                        **({"creationflags": cflags} if cflags else {}),
                    )
                    if r.returncode == 0:
                        ffprobe_version = r.stdout.split('\n')[0].strip()
                except Exception as exc:
                    _log.debug("检测 FFprobe 版本失败: %s", exc)
            results['ffprobe'] = {'available': ffprobe_ok, 'path': ffprobe_path, 'version': ffprobe_version}
            # NVENC（探测一次，结果同时用于日志与结果表）
            nvenc_ok = _check_nvenc() if ffmpeg_ok else False
            results['nvenc'] = {'available': nvenc_ok, 'path': '', 'version': 'h264_nvenc' if nvenc_ok else ''}
            # 编码器能力表（PR-2.3 / UI-05）：前端据此置灰不可用选项并显示
            # 「实际将使用：X」。键 = 用户可选的 codec ID，值 = {actual, available, reason?}。
            # `reason` **只给稳定短码**（当前只有 'unavailable'），详细中文原因留在
            # 日志里 —— 否则同一条原因要在 en.part.*.ts 各抄一份翻译，改一次文案就漂。
            # 显式标注类型：`results` 是各探测器值的并集，mypy 需要它接受嵌套 dict。
            results['encoders'] = _probe_recorder_encoder_caps(ffmpeg_ok)
            # Python
            py_version = f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            results['python'] = {'available': True, 'path': sys.executable, 'version': py_version}
            _log.info("检测依赖: ffmpeg=%s, ffprobe=%s, nvenc=%s", ffmpeg_path, ffprobe_path, nvenc_ok)
            return {'success': True, 'dependencies': results}
        result = await asyncio.get_running_loop().run_in_executor(_bridge_executor, _probe_dependencies)
        _deps_cache['data'] = result
        _deps_cache['at'] = time.time()
        return result
    @server.on('render_clip_preview')
    async def handle_render_clip_preview(data):
        """从录制文件抽入点/中点/出点三帧，供导出前画面预览。"""
        import base64
        room_id = data.get('room_id')
        try:
            start = float(data.get('start', 0.0))
            end = float(data.get('end', 0.0))
        except (TypeError, ValueError):
            return {'success': False, 'error': '时间参数无效'}
        if not room_id or not (end > start):
            return {'success': False, 'error': '参数无效'}
        room = manager.get_room(room_id)
        if room is None:
            return {'success': False, 'error': '房间不存在'}
        path = getattr(room, 'record_output_path', '')
        if not path or not os.path.isfile(path):
            return {'success': False, 'error': '该房间没有录制文件'}
        def _render() -> list[str | None]:
            import cv2

            from lsc.analyzer.valorant_ocr_rounds import extract_frames_cancellable
            cfg = load_config()
            ffmpeg_path = cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
            frames: list[str | None] = []
            for pt in (start, (start + end) / 2.0, end):
                t0 = max(0.0, pt - 0.4)
                got = extract_frames_cancellable(
                    video_path=path,
                    start_sec=t0,
                    end_sec=t0 + 0.8,
                    fps=1,
                    ffmpeg_path=ffmpeg_path,
                    overlap_sec=0.0,
                )
                if not got:
                    frames.append(None)
                    continue
                ok, buf = cv2.imencode(
                    '.jpg', got[0][1], [int(cv2.IMWRITE_JPEG_QUALITY), 70]
                )
                frames.append(base64.b64encode(buf.tobytes()).decode('ascii') if ok else None)
            return frames
        frames = await asyncio.get_running_loop().run_in_executor(
            _recording_executor, _render
        )
        return {'success': True, 'frames': frames, 'start': start, 'end': end}
    @server.on('enable_preview')
    async def handle_enable_preview(data):
        """开启/关闭房间预览（支持 qt / electron / mse 模式）。"""
        room_id = data.get('room_id')
        enabled = bool(data.get('enabled', True))
        mode = data.get('mode', 'qt')  # 'qt' | 'electron' | 'mse'
        if not room_id:
            return {'error': 'room_id is required'}
        _log.info("预览切换: room_id=%s, enabled=%s, mode=%s", room_id, enabled, mode)
        # MSE 模式：在 handler 层管理 MseStreamer（需要 WebSocket 推送）
        if mode == 'mse':
            # restart=true：前端播放器自救阶梯耗尽后请求重建后端预览 sink。
            # 旧实现只回一句「已在推流」而不重建 sink，前端没有任何手段强制重启
            # 后端 sink ⇒ 现场（2026-09-15）只能让用户手动关/开预览（CLAUDE.md §7.2.2 遗留项）。
            # 重建会换 preview_epoch_id，前端据此重建播放器并等新 init 段，不需要额外协议。
            force_restart = bool(data.get('restart', False)) and enabled
            if force_restart:
                _log.info("按前端自愈请求强制重启预览 sink: room_id=%s", room_id)
            return await _handle_mse_preview(
                server, manager, room_id, enabled, data, force_restart=force_restart,
            )
        def _preview():
            if enabled:
                return manager.start_preview(room_id)
            manager.stop_preview(room_id)
            return True
        success = await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_preview))
        _broadcast_rooms()
        return {'success': bool(success)}
    # MSE preview handler
    async def _handle_mse_preview(srv, mgr, room_id: str, enabled: bool, data: dict | None = None, *, force_restart: bool = False) -> dict[str, Any]:
        """Handle MSE (Media Source Extensions) preview mode.
        Creates an MseStreamer that transcodes the live stream to fragmented MP4
        and pushes segments via WebSocket for browser-native <video> playback.
        """
        if enabled:
            # 新建/恢复预览前清理旧播放器遗留的用户暂停或背压状态。
            _clear_mse_push_paused(room_id)
            # Check if already streaming / starting
            existing = _preview_stream_registry().get(room_id)
            if existing is not None and force_restart:
                _log.info("强制重启预览流以切回直播: room_id=%s", room_id)
                _preview_stream_registry().pop(room_id)
                try:
                    await asyncio.get_running_loop().run_in_executor(_bridge_executor, existing.stop)
                except Exception as exc:
                    _log.debug("existing preview stop failed: %s", exc)
                def _reset_room_preview_live():
                    r = mgr.get_room(room_id)
                    if r is not None:
                        r.preview_mode = 'live_mse'
                    return True
                await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_reset_room_preview_live))
                existing = None
            if existing is not None and existing.is_running:
                    # Streamer 仍在运行：设置 preview_enabled=True 并重发 init 段
                    _log.info("预览已在运行: room_id=%s, 重发 init 段", room_id)
                    def _set_preview_on():
                        room = mgr.get_room(room_id)
                        if room is not None:
                            room.preview_enabled = True
                        return True
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            _bridge_executor, lambda: bridge.manager.call(_set_preview_on)
                        )
                    except Exception as exc:
                        _log.error("设置 preview_enabled 失败: room_id=%s, error=%s", room_id, exc)
                    existing.replay_init()
                    _broadcast_rooms()
                    return _mse_preview_success_response(
                        room_id, data, note='already streaming, init replayed',
                    )
            # §7.3.3 硬上限：预览最多 4 路（MSE 为前端唯一预览路径，原上限检查仅存于
            # 已弃用的 mpv 路径 orchestrator.start_preview）。已在运行的重发 init 提前
            # return 不占新进程；此处仅拦截「新启动」。
            max_previews = _get_configured_max_previews()
            if _preview_stream_registry().active_count() >= max_previews:
                _log.warning(
                    "预览数已达上限 (%d)，拒绝启动 MSE 预览: room_id=%s",
                    max_previews, room_id,
                )
                return {
                    'success': False,
                    'room_id': room_id,
                    'error': f'预览数已达上限 ({max_previews})，请先关闭其它预览',
                }
            shared_enabled = _shared_ingest_v2_enabled(mgr, room_id)
            if shared_enabled:
                shared_ingest = _shared_ingests.get(room_id)
                if (
                    shared_ingest is not None
                    and getattr(shared_ingest, 'recording_active', False)
                    and not getattr(shared_ingest, 'is_stopped', True)
                ):
                    loop = asyncio.get_running_loop()
                    shared_handle = None
                    if shared_ingest is None:  # 类型收窄守卫（替代 assert，-O 模式不失效）
                        return {'success': False, 'error': '共享进样实例不可用'}
                    try:
                        if force_restart:
                            # 停止旧预览 FFmpeg 以应用新画质参数
                            def _stop_preview_sink():
                                try:
                                    shared_ingest.stop_preview_sink()  # type: ignore[union-attr]
                                except Exception as exc:
                                    _log.debug("stop_preview_sink 失败: %s", exc)
                            await asyncio.get_running_loop().run_in_executor(_bridge_executor, _stop_preview_sink)
                        _bind_shared_ingest_lease(mgr, room_id, shared_ingest)
                        _configure_shared_preview_quality(shared_ingest, data)
                        shared_handle = _attach_shared_preview_handle(
                            room_id, shared_ingest, loop,
                        )
                        if force_restart:
                            # 启动新预览 FFmpeg（subscriber 已存在，新参数已配置）
                            def _start_preview_sink():
                                preview_params = _compute_preview_quality_params(data)
                                valid_keys = {'width', 'height', 'use_nvenc', 'video_bitrate', 'crf_value', 'fps'}
                                filtered = {k: v for k, v in preview_params.items() if k in valid_keys}
                                shared_ingest.configure_preview(**filtered)  # type: ignore[union-attr]
                                return shared_ingest.start_preview(**filtered)  # type: ignore[union-attr]
                            try:
                                result = await asyncio.get_running_loop().run_in_executor(_bridge_executor, _start_preview_sink)
                                if not (getattr(result, 'accepted', False) or getattr(result, 'ok', False)):
                                    raise RuntimeError(
                                        getattr(result, 'error', '') or 'shared preview restart failed'
                                    )
                            except Exception as exc:
                                raise RuntimeError(redact_text(exc)) from exc
                        shared_handle.replay_init()
                        def _set_shared_preview_on():
                            room = mgr.get_room(room_id)
                            if room is not None:
                                new_epoch = uuid4().hex
                                room.preview_enabled = True
                                _set_preview_epoch(room, new_epoch) # preview_epoch_id = new_epoch
                                get_timeline_service().on_preview_epoch_change(room_id, new_epoch)
                            return True
                        await asyncio.get_running_loop().run_in_executor(
                            _bridge_executor, lambda: bridge.manager.call(_set_shared_preview_on)
                        )
                        _note_mse_reconnect_event(room_id, "accepted")
                        _broadcast_rooms()
                        return _mse_preview_success_response(
                            room_id, data, note='shared ingest preview attached',
                        )
                    except Exception as exc:
                        _log.warning(
                            "shared ingest preview attach failed: room_id=%s, error=%s",
                            room_id,
                            exc,
                        )
                        if shared_handle is not None:
                            try:
                                shared_handle.stop()
                            except Exception as stop_exc:
                                _log.debug("shared preview cleanup failed: %s", stop_exc)
                if shared_ingest is None or not getattr(shared_ingest, 'recording_active', False):
                    loop = asyncio.get_running_loop()
                    shared_handle = None
                    try:
                        # 提前定义，供首次启动和 code=0 重试共用
                        settings = load_settings()
                        preview_quality = (data or {}).get('preview_quality') or settings.get('preview_quality', '高清')
                        def _read_shared_snapshot():
                            room = mgr.get_room(room_id)
                            if room is None:
                                return None
                            return {
                                'is_connected': room.is_connected,
                                'stream_url': room.stream_info.stream_url if room.stream_info else '',
                                'headers': (room.stream_info.headers if room.stream_info else None) or {},
                                'quality_urls': (room.stream_info.quality_urls if room.stream_info else {}),
                            }
                        if shared_ingest is None or getattr(shared_ingest, 'is_stopped', True):
                            refresh_ok = await asyncio.get_running_loop().run_in_executor(
                                _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=force_restart)
                            )
                            if not refresh_ok:
                                raise RuntimeError("stream url refresh failed")
                            snapshot = await asyncio.get_running_loop().run_in_executor(
                                _bridge_executor, lambda: bridge.manager.call(_read_shared_snapshot)
                            )
                            if snapshot is None or not snapshot['is_connected'] or not snapshot['stream_url']:
                                raise RuntimeError("room is not connected or has no stream url")
                            stream_url = snapshot['stream_url']
                            quality_urls = snapshot.get('quality_urls') or {}
                            if quality_urls:
                                selected_url, _selected_key = select_quality(
                                    {'qualityUrls': quality_urls, 'streamUrl': stream_url, 'selectedQuality': ''},
                                    preview_quality,
                                )
                                if selected_url:
                                    stream_url = selected_url
                            shared_ingest = _shared_ingests.get_or_create(
                                room_id,
                                url=stream_url,
                                headers=snapshot.get('headers') or {},
                            )
                            _bind_shared_ingest_lease(mgr, room_id, shared_ingest)
                        _bind_shared_ingest_lease(mgr, room_id, shared_ingest)
                        upstream_dead = (
                            getattr(shared_ingest, 'process_id', None) is None
                            or getattr(shared_ingest, 'is_stopped', True)
                            or (
                                callable(getattr(shared_ingest, 'upstream_is_live', None))
                                and not shared_ingest.upstream_is_live()
                            )
                        )
                        if upstream_dead:
                            preview_params = _compute_preview_quality_params(data)
                            # 过滤掉不接受的参数
                            valid_keys = {'width', 'height', 'use_nvenc', 'video_bitrate', 'crf_value', 'fps'}
                            filtered = {k: v for k, v in preview_params.items() if k in valid_keys}
                            shared_ingest.configure_preview(**filtered)
                            result = shared_ingest.start_preview(**filtered)
                            if not (getattr(result, 'accepted', False) or getattr(result, 'ok', False)):
                                first_error = getattr(result, 'error', '') or "shared preview start failed"
                                # code=0 表示 CDN 返回空响应（虎牙反爬签名过期），强制刷新流地址后重试一次
                                if 'code=0' in first_error:
                                    _log.info(
                                        "shared preview code=0, force-refreshing stream URL: room_id=%s",
                                        room_id,
                                    )
                                    _stop_idle_shared_ingest(room_id, reason="code=0 retry")
                                    retry_refresh = await asyncio.get_running_loop().run_in_executor(
                                        _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=True)
                                    )
                                    if retry_refresh:
                                        retry_snapshot = await asyncio.get_running_loop().run_in_executor(
                                            _bridge_executor, lambda: bridge.manager.call(_read_shared_snapshot)
                                        )
                                        if retry_snapshot and retry_snapshot.get('stream_url'):
                                            retry_url = retry_snapshot['stream_url']
                                            retry_quality_urls = retry_snapshot.get('quality_urls') or {}
                                            if retry_quality_urls:
                                                sel_url, _ = select_quality(
                                                    {'qualityUrls': retry_quality_urls, 'streamUrl': retry_url, 'selectedQuality': ''},
                                                    preview_quality,
                                                )
                                                if sel_url:
                                                    retry_url = sel_url
                                            shared_ingest = _shared_ingests.get_or_create(
                                                room_id,
                                                url=retry_url,
                                                headers=retry_snapshot.get('headers') or {},
                                            )
                                            _bind_shared_ingest_lease(mgr, room_id, shared_ingest)
                                            shared_ingest.configure_preview(**filtered)
                                            result = shared_ingest.start_preview(**filtered)
                                if not (getattr(result, 'accepted', False) or getattr(result, 'ok', False)):
                                    raise RuntimeError(getattr(result, 'error', '') or first_error)
                        _configure_shared_preview_quality(shared_ingest, data)
                        shared_handle = _attach_shared_preview_handle(room_id, shared_ingest, loop)
                        shared_handle.replay_init()
                        def _set_shared_preview_on():
                            room = mgr.get_room(room_id)
                            if room is not None:
                                new_epoch = uuid4().hex
                                room.preview_enabled = True
                                _set_preview_epoch(room, new_epoch) # preview_epoch_id = new_epoch
                                get_timeline_service().on_preview_epoch_change(room_id, new_epoch)
                            return True
                        await asyncio.get_running_loop().run_in_executor(
                            _bridge_executor, lambda: bridge.manager.call(_set_shared_preview_on)
                        )
                        _note_mse_reconnect_event(room_id, "accepted")
                        _broadcast_rooms()
                        return _mse_preview_success_response(
                            room_id, data, note='shared ingest preview-only started',
                        )
                    except Exception as exc:
                        _log.warning(
                            "shared ingest preview-only failed: room_id=%s, error=%s",
                            room_id,
                            exc,
                        )
                        if shared_handle is not None:
                            try:
                                shared_handle.stop()
                            except Exception as stop_exc:
                                _log.debug("shared preview-only handle cleanup failed: %s", stop_exc)
                        if shared_ingest is not None and not getattr(shared_ingest, 'recording_active', False):
                            _stop_idle_shared_ingest(room_id, reason="shared preview-only failed")
                        return {'success': False, 'room_id': room_id, 'error': f'共享预览启动失败：{redact_text(exc)}'}
                if shared_enabled:
                    return {'success': False, 'room_id': room_id, 'error': '共享预览启动失败，请检查直播流状态'}
            with _mse_starting_lock:
                    if room_id in _mse_starting:
                        return {'success': False, 'room_id': room_id, 'error': 'MSE 正在启动中，请稍候'}
                    _mse_starting.add(room_id)
            try:
                # 先在后台线程刷新流 URL，避免阻塞编排线程（B站等平台耗时 10+ 秒）
                # force=False：连接后 120s 内复用房间流缓存，显著加快预览启动
                await srv.broadcast('preview_phase', {'room_id': room_id, 'phase': 'refreshing_url'})
                # 单连接签名平台预览挂同一条上游，禁止为“独立签名”强刷页面。
                # 能力字段 preview_refresh_when_recording 为 False 时保持 force=False。
                force_refresh = False
                def _peek_room_state():
                    r = mgr.get_room(room_id)
                    if r is None or r.stream_info is None:
                        return False
                    from lsc.platforms.recovery_policy import should_force_refresh_when_recording
                    return bool(
                        r.is_recording
                        and should_force_refresh_when_recording(r.stream_info)
                    )
                try:
                    force_refresh = await asyncio.get_running_loop().run_in_executor(
                        _bridge_executor, lambda: bridge.manager.call(_peek_room_state)
                    )
                except Exception as exc:
                    _log.debug("预览 peek 房间状态失败: %s", exc)
                refresh_ok = await asyncio.get_running_loop().run_in_executor(
                    _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=force_refresh)
                )
                if not refresh_ok:
                    # 仅在确实没有可用流时才断开；保留缓存，避免误报「房间未连接」
                    def _mark_disconnected_if_no_stream():
                        room = mgr.get_room(room_id)
                        if room is None:
                            return
                        has_url = bool(
                            (room.stream_info and room.stream_info.stream_url)
                            or room.stream_url_cached
                            or (room.controller and getattr(room.controller, "stream_url", ""))
                        )
                        if has_url:
                            _log.warning(
                                "preview refresh failed but keep connection for %s (cached stream present)",
                                room_id,
                            )
                            return
                        room.is_connected = False
                        room.stream_info = None
                    await asyncio.get_running_loop().run_in_executor(
                        _bridge_executor, lambda: bridge.manager.call(_mark_disconnected_if_no_stream)
                    )
                # 在编排线程读取刷新后的房间状态
                def _read_snapshot():
                    room = mgr.get_room(room_id)
                    if room is None:
                        return None
                    stream_url = ''
                    if room.stream_info and room.stream_info.stream_url:
                        stream_url = room.stream_info.stream_url
                    elif room.stream_url_cached:
                        stream_url = room.stream_url_cached
                    return {
                        'is_connected': room.is_connected or bool(stream_url),
                        'stream_url': stream_url,
                        'platform': room.platform,
                        'headers': (room.stream_info.headers if room.stream_info else None) or {},
                        'quality_urls': (room.stream_info.quality_urls if room.stream_info else {}),
                    }
                snapshot = await asyncio.get_running_loop().run_in_executor(
                    _bridge_executor, lambda: bridge.manager.call(_read_snapshot)
                )
                if snapshot is None:
                    await srv.broadcast('preview_phase', {'room_id': room_id, 'phase': 'error'})
                    return {'success': False, 'room_id': room_id, 'error': '房间不存在'}
                if not snapshot['is_connected'] or not snapshot['stream_url']:
                    await srv.broadcast('preview_phase', {'room_id': room_id, 'phase': 'error'})
                    return {'success': False, 'room_id': room_id, 'error': '房间未连接或无流信息（直播可能已结束）'}
                await srv.broadcast('preview_phase', {'room_id': room_id, 'phase': 'probing'})
                stream_url = snapshot['stream_url']
                # 读取预览画质预设（优先消息传入的 preview_quality，回退到全局设置）
                settings = load_settings()
                preview_quality = data.get('preview_quality') or settings.get('preview_quality', '高清')  # type: ignore[union-attr]
                platform = snapshot.get('platform', '')
                from lsc.platforms.capabilities import get_platform_capabilities
                # 根据用户选择的预览画质，从 quality_urls 中挑选对应画质的流地址
                quality_urls = snapshot.get('quality_urls') or {}
                # B站无登录态时高画质（qn=250/300）易被 CDN 403 拒绝，与适配器
                # "无 Cookie 避高 qn" 策略冲突；直接复用录制/连接已验证的流地址。
                if get_platform_capabilities(platform).anonymous_quality_fallback:
                    try:
                        from lsc.platforms.credentials import has_usable_credentials
                        if not has_usable_credentials(platform):
                            quality_urls = {}
                            _log.info("当前平台无可用凭据，预览复用已连接流地址（跳过画质重选）")
                    except Exception as exc:
                        _log.debug("检查平台凭据失败，沿用原选流逻辑: %s", exc)
                if quality_urls:
                    selected_url, selected_key = select_quality(
                        {'qualityUrls': quality_urls, 'streamUrl': stream_url, 'selectedQuality': ''},
                        preview_quality,
                    )
                    if selected_url:
                        stream_url = selected_url
                        _log.info("预览画质选择: preset=%s, quality_key=%s, url=%s", preview_quality, selected_key, redact_url(stream_url)[:80])
                # B站/虎牙等平台首次刷新 URL 耗时较长，延长 FFmpeg 启动探测超时
                probe_timeout = get_platform_capabilities(platform).probe_timeout_sec
                preview_params = _compute_preview_quality_params(data)
                width = preview_params['width']
                height = preview_params['height']
                target_fps = preview_params.get('fps', 0)
                # 提取流 headers（B站/虎牙/斗鱼 CDN 强制检查 Referer）
                preview_headers = snapshot.get('headers') or {}
                video_bitrate = preview_params['video_bitrate']
                crf_value = preview_params['crf_value']
                loop = asyncio.get_running_loop()
                async def _on_mse_error(room_id: str, err: str, loop):
                    """MSE 流错误处理：尝试自动重连，超限后清理预览状态。
                    使用 while 循环替代递归，避免异步递归控制流难以推理的问题。
                    on_error 回调仍可调用本函数，但首次进入即开始循环，不形成递归链。
                    """
                    _log.info("MSE error for room %s: %s", room_id, err)
                    # 启动期忽略：与 shared 版一致，_handle_mse_preview 启动
                    # （含硬解→软解回退）期间的 on_error 由启动流程统一处理，
                    # 避免重连循环与软解重试并行创建两个 FFmpeg 进程
                    if room_id in _mse_starting:
                        _log.debug(
                            "MSE error during startup, ignored (room=%s): %s",
                            room_id, err,
                        )
                        return
                    # 0. 防重入：退避等待期间新 on_error 可能再次触发本函数，
                    #    并发循环会各自启动 FFmpeg 进程；由在途循环接管，直接返回
                    prev_state = _mse_reconnect_state.get(room_id)
                    if prev_state and prev_state.get('running'):
                        _log.info(
                            "MSE reconnect loop already running for room %s, "
                            "ignoring duplicate error: %s", room_id, err,
                        )
                        return
                    _mse_reconnect_state[room_id] = _begin_mse_reconnect(prev_state)
                    # 1. 从 _mse_streamers 移除并停止已失效的 streamer（仅首次执行）
                    _clear_mse_push_paused(room_id)
                    old_streamer = _preview_stream_registry().pop(room_id)
                    if old_streamer is not None:
                        try:
                            old_streamer.stop()
                        except Exception as exc:
                            _log.debug("停止旧 MSE streamer 失败: %s", exc)
                        _stop_idle_shared_ingest(room_id, reason="mse error cleanup")
                    current_error = err
                    mse_failure_reason = 'network'
                    async def _finalize_mse_error(error_text: str, reason: str, timeline_reason: str) -> None:
                        _mse_reconnect_state.pop(room_id, None)
                        _mse_live_phase.discard(room_id)
                        await srv.broadcast('mse_error', {
                            'room_id': room_id,
                            'error': error_text,
                            'reason': reason,
                        })
                        if reason == 'offline':
                            await _degrade_preview_offline(
                                srv,
                                mgr,
                                bridge,
                                room_id,
                                loop,
                                offline_message=error_text,
                                stop_recording_if_active=True,
                            )
                            return
                        def _clear_preview():
                            room = mgr.get_room(room_id)
                            if room is not None:
                                room.preview_enabled = False
                                room.preview_mode = 'live_mse'
                                _clear_preview_clock(room)
                            _invalidate_room_timeline(room_id, reason=timeline_reason)
                        try:
                            await loop.run_in_executor(
                                _bridge_executor, lambda: bridge.manager.call(_clear_preview)
                            )
                        except Exception as exc:
                            _log.error("MSE error cleanup failed: %s", exc)
                        bridge.queue_broadcast({
                            'type': 'rooms_updated',
                            'data': _pre_redacted_rooms_updated(mgr),
                        })
                    def _peek_reconnect_platform():
                        room = mgr.get_room(room_id)
                        if room is None:
                            return ""
                        return str(
                            getattr(room, "platform", "")
                            or getattr(getattr(room, "stream_info", None), "platform", "")
                            or ""
                        )
                    try:
                        reconnect_platform = await loop.run_in_executor(
                            _bridge_executor, lambda: bridge.manager.call(_peek_reconnect_platform)
                        )
                    except Exception:
                        reconnect_platform = ""
                    if not _preview_auto_reconnect_allowed(reconnect_platform):
                        _mse_reconnect_state.pop(room_id, None)
                        await _finalize_mse_error(
                            current_error or "预览失败",
                            mse_failure_reason,
                            f"mse_no_auto_reconnect:{room_id}",
                        )
                        return
                    while True:
                        # 2. 检查是否仍需预览（用户可能已手动关闭）
                        def _check_preview():
                            room = mgr.get_room(room_id)
                            if room is None:
                                return False
                            return room.preview_enabled
                        try:
                            still_previewing = await loop.run_in_executor(
                                _bridge_executor, lambda: bridge.manager.call(_check_preview)
                            )
                        except Exception:
                            still_previewing = False
                        if not still_previewing:
                            _mse_reconnect_state.pop(room_id, None)
                            return
                        # 3. 检查重连次数
                        state = _mse_reconnect_state.get(room_id, {'attempts': 0})
                        if state['attempts'] >= _MSE_MAX_RECONNECT:
                            _log.warning(
                                "MSE reconnect exhausted for room %s (%d attempts)",
                                room_id, state['attempts'],
                            )
                            exhausted_msg = (
                                _mse_offline_error_message(current_error)
                                if mse_failure_reason == 'offline'
                                else '预览重连失败，已达到最大重试次数，请手动重新开启预览'
                            )
                            await _finalize_mse_error(
                                exhausted_msg,
                                mse_failure_reason,
                                f"mse_reconnect_exhausted:{room_id}",
                            )
                            return
                        # 4. 计算指数退避延迟
                        delay = min(
                            _MSE_RECONNECT_BASE_DELAY * (2 ** state['attempts']),
                            _MSE_RECONNECT_MAX_DELAY,
                        )
                        state['attempts'] += 1
                        _mse_reconnect_state[room_id] = state
                        _log.info(
                            "MSE reconnect attempt %d/%d for room %s (delay=%.1fs, error=%s)",
                            state['attempts'], _MSE_MAX_RECONNECT, room_id, delay, current_error,
                        )
                        # 5. 广播重连中
                        await srv.broadcast('mse_reconnecting', {
                            'room_id': room_id,
                            'attempt': state['attempts'],
                            'max_attempts': _MSE_MAX_RECONNECT,
                            'delay': delay,
                        })
                        # 6. 等待退避延迟
                        await asyncio.sleep(delay)
                        # 7. 再次检查是否仍在预览
                        try:
                            still_previewing = await loop.run_in_executor(
                                _bridge_executor, lambda: bridge.manager.call(_check_preview)
                            )
                        except Exception:
                            still_previewing = False
                        if not still_previewing:
                            _mse_reconnect_state.pop(room_id, None)
                            return
                        # 8. 刷新流 URL。403/签名类错误直接强制刷新（跳过缓存复用）：
                        #    缓存 URL 时间戳可能未过期但 CDN 已拒绝（虎牙线路/IP 风控），
                        #    force=False 复用缓存返回 True 会让 force=True 永不执行，
                        #    导致重试继续用 403 的 URL 直到耗尽；平台策略负责隔离候选。
                        if _should_refresh_failed_stream(current_error):
                            try:
                                def _mark_failed_candidate_403():
                                    room = mgr.get_room(room_id)
                                    if room is not None:
                                        mark_failed_candidate(room.stream_info, current_error)
                                await loop.run_in_executor(
                                    _bridge_executor,
                                    lambda: bridge.manager.call(_mark_failed_candidate_403),
                                )
                            except Exception as exc:
                                _log.debug("MSE reconnect candidate policy failed: %s", exc)
                            try:
                                refresh_ok = await loop.run_in_executor(
                                    _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=True)
                                )
                            except Exception as exc:
                                _log.error("MSE reconnect URL refresh failed: %s", exc)
                                refresh_ok = False
                        else:
                            try:
                                refresh_ok = await loop.run_in_executor(
                                    _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=False)
                                )
                                if not refresh_ok:
                                    refresh_ok = await loop.run_in_executor(
                                        _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=True)
                                    )
                            except Exception as exc:
                                _log.error("MSE reconnect URL refresh failed: %s", exc)
                                refresh_ok = False
                        if not refresh_ok:
                            try:
                                offline, offline_msg = await loop.run_in_executor(
                                    _recording_executor,
                                    lambda: _probe_stream_offline(mgr, room_id),
                                )
                            except Exception as exc:
                                _log.debug("MSE reconnect offline probe failed: %s", exc)
                                offline, offline_msg = False, ''
                            if offline:
                                mse_failure_reason = 'offline'
                                await _finalize_mse_error(
                                    offline_msg or _mse_offline_error_message(),
                                    'offline',
                                    f"mse_offline:{room_id}",
                                )
                                return
                            current_error = '流地址刷新失败'
                            continue  # 进入下一次循环重试
                        # 9. 读取刷新后的房间状态
                        def _read_snapshot():
                            room = mgr.get_room(room_id)
                            if room is None:
                                return None
                            return {
                                'is_connected': room.is_connected,
                                'stream_url': room.stream_info.stream_url if room.stream_info else '',
                                'platform': room.platform,
                                'headers': (room.stream_info.headers if room.stream_info else None) or {},
                                'quality_urls': (room.stream_info.quality_urls if room.stream_info else {}),
                            }
                        try:
                            snapshot = await loop.run_in_executor(
                                _bridge_executor, lambda: bridge.manager.call(_read_snapshot)
                            )
                        except Exception:
                            snapshot = None
                        if snapshot is None or not snapshot['is_connected'] or not snapshot['stream_url']:
                            try:
                                offline, offline_msg = await loop.run_in_executor(
                                    _recording_executor,
                                    lambda: _probe_stream_offline(mgr, room_id),
                                )
                            except Exception as exc:
                                _log.debug("MSE reconnect offline probe failed: %s", exc)
                                offline, offline_msg = False, ''
                            if offline:
                                mse_failure_reason = 'offline'
                                await _finalize_mse_error(
                                    offline_msg or _mse_offline_error_message(),
                                    'offline',
                                    f"mse_offline:{room_id}",
                                )
                                return
                            current_error = '房间未连接或无流信息'
                            continue  # 进入下一次循环重试
                        # 10. 获取预览画质（与初始启动统一走压力降级）
                        preview_params = _compute_preview_quality_params({})
                        r_width = int(preview_params.get('width') or 0)
                        r_height = int(preview_params.get('height') or 0)
                        r_fps = int(preview_params.get('fps') or 0)
                        r_bitrate = preview_params.get('video_bitrate')
                        r_crf = preview_params.get('crf_value')
                        r_headers = snapshot.get('headers') or {}
                        r_quality_urls = snapshot.get('quality_urls') or {}
                        r_stream_url = snapshot['stream_url']
                        settings = load_settings()
                        preview_quality = settings.get('preview_quality', '高清')
                        # B站无登录态时高画质易 403，复用录制/连接已验证的流（与初始启动一致）
                        from lsc.platforms.capabilities import get_platform_capabilities
                        if get_platform_capabilities(
                            snapshot.get('platform', '')
                        ).anonymous_quality_fallback:
                            try:
                                from lsc.platforms.credentials import has_usable_credentials
                                if not has_usable_credentials(snapshot.get('platform', '')):
                                    r_quality_urls = {}
                            except Exception as exc:
                                _log.debug("检查平台凭据失败，沿用原选流逻辑: %s", exc)
                        if r_quality_urls:
                            selected_url, _ = select_quality(
                                {'qualityUrls': r_quality_urls, 'streamUrl': r_stream_url, 'selectedQuality': ''},
                                preview_quality,
                            )
                            if selected_url:
                                r_stream_url = selected_url
                        from lsc.platforms.capabilities import get_platform_capabilities
                        r_probe = get_platform_capabilities(
                            snapshot.get('platform', '')
                        ).probe_timeout_sec
                        # 11. 创建并启动新的 MseStreamer
                        def _restart():
                            try:
                                streamer = MseStreamer(
                                    url=r_stream_url,
                                    width=r_width,
                                    height=r_height,
                                    fps=r_fps,
                                    headers=r_headers or None,
                                    video_bitrate=r_bitrate,  # type: ignore[arg-type]
                                    crf_value=r_crf,  # type: ignore[arg-type]
                                    on_init_segment=lambda seg, _room_id=room_id: _push_mse_segment(  # type: ignore[misc]
                                        srv, loop, 'mse_init', _room_id, seg
                                    ),
                                    on_media_segment=lambda seg, _room_id=room_id: _push_mse_segment(  # type: ignore[misc]
                                        srv, loop, 'mse_segment', _room_id, seg
                                    ),
                                    on_error=lambda e, _room_id=room_id: asyncio.run_coroutine_threadsafe(  # type: ignore[misc,arg-type]
                                        _on_mse_error(_room_id, e, loop), loop
                                    ),
                                )
                                ok = streamer.start(startup_probe_timeout=r_probe)
                                if ok:
                                    _preview_stream_registry().set_legacy(room_id, streamer)
                                    return True, ''
                                stderr_tail = ''
                                try:
                                    stderr_tail = (streamer._last_stderr or '').strip()[:300]
                                except AttributeError as exc:
                                    # 诊断字段缺失不影响停止流程，但 stderr 尾部是
                                    # 启动失败定位的主要证据，留 debug。
                                    _log.debug("读取 streamer stderr 尾部失败: %s", exc)
                                try:
                                    streamer.stop()
                                except Exception as exc:
                                    _log.debug("停止启动失败的 streamer 失败: %s", exc)
                                return False, stderr_tail
                            except Exception as exc:
                                _log.error("MSE reconnect start failed: %s", exc)
                                return False, str(exc)
                        try:
                            success, error_detail = await loop.run_in_executor(
                                _recording_executor, _restart
                            )
                        except Exception as exc:
                            success, error_detail = False, str(exc)
                        if success:
                            _mse_live_phase.discard(room_id)
                            _log.info("MSE reconnect succeeded for room %s", room_id)
                            ready_state = _note_mse_reconnect_event(room_id, "media_ready")
                            def _rotate_epoch_on_reconnect():
                                room = mgr.get_room(room_id)
                                if room is None:
                                    return False
                                new_epoch = uuid4().hex
                                _set_preview_epoch(room, new_epoch)
                                get_timeline_service().on_preview_epoch_change(room_id, new_epoch)
                                return True
                            try:
                                await loop.run_in_executor(
                                    _bridge_executor, lambda: bridge.manager.call(_rotate_epoch_on_reconnect)
                                )
                            except Exception as exc:
                                _log.debug("MSE reconnect epoch rotate failed: %s", exc)
                            quality_fields = _preview_quality_response_fields(preview_params)
                            asyncio.create_task(
                                _watch_mse_reconnect_durable(
                                    room_id,
                                    ready_at=float(ready_state.get("media_ready_at") or time.monotonic()),
                                    broadcast=lambda: srv.broadcast(
                                        'mse_reconnected',
                                        {'room_id': room_id, **quality_fields},
                                    ),
                                )
                            )
                            _broadcast_rooms()
                            return
                        else:
                            _log.warning(
                                "MSE reconnect failed for room %s: %s",
                                room_id, error_detail,
                            )
                            current_error = f'重连失败：{error_detail}'
                            continue  # 进入下一次循环重试
                def _start():
                    """启动 MseStreamer。返回 (ok, error_detail)。
                    error_detail 在 ok=False 时携带具体失败原因（FFmpeg stderr
                    尾部或异常消息），供前端精确显示，避免笼统的"请检查 FFmpeg"
                    误导用户。
                    """
                    try:
                        streamer = MseStreamer(
                            url=stream_url,
                            width=width,
                            height=height,
                            headers=preview_headers or None,
                            video_bitrate=video_bitrate,
                            crf_value=crf_value,
                            fps=target_fps,
                            on_init_segment=lambda seg: _push_mse_segment(
                                srv, loop, 'mse_init', room_id, seg
                            ),
                            on_media_segment=lambda seg: _push_mse_segment(
                                srv, loop, 'mse_segment', room_id, seg
                            ),
                            on_error=lambda err: asyncio.run_coroutine_threadsafe(  # type: ignore[arg-type]
                                _on_mse_error(room_id, err, loop), loop
                            ),
                        )
                        ok = streamer.start(startup_probe_timeout=probe_timeout)
                        if ok:
                            _preview_stream_registry().set_legacy(room_id, streamer)
                            return True, ''
                        # 启动失败：从 streamer 提取 stderr 详情
                        stderr_tail = ''
                        try:
                            stderr_tail = (streamer._last_stderr or '').strip()[:300]
                        except AttributeError as exc:
                            # 诊断字段缺失不影响停止流程，留 debug 保住可观测性
                            _log.debug("读取 streamer stderr 尾部失败 (start): %s", exc)
                        # 清理已启动的 FFmpeg 进程和管道，防止资源泄漏
                        try:
                            streamer.stop()
                        except Exception as exc:
                            _log.debug("停止启动失败的 streamer 失败 (start): %s", exc)
                        return False, stderr_tail
                    except FileNotFoundError:
                        # FFmpeg 可执行文件未找到
                        return False, 'FFmpeg 未找到，请在设置中配置 FFmpeg 路径或将其加入 PATH'
                    except Exception as exc:
                        _log.error("MSE streamer start failed: %s", exc)
                        return False, str(exc)
                success, error_detail = await asyncio.get_running_loop().run_in_executor(_recording_executor, _start)
                if not success:
                    # MSE 启动失败：不设置 preview_enabled，避免前端渲染 VideoPreview 导致反复重试。
                    # 根据 error_detail 区分失败原因：
                    # - FFmpeg 未找到 → 提示安装/配置
                    # - 有 stderr → 直播流连接失败（地址过期/主播下播/CDN 拒绝等）
                    # - 无 stderr → 未知原因
                    if not error_detail:
                        error_msg = 'MSE 流启动失败，请检查直播流是否在线'
                    elif 'FFmpeg 未找到' in error_detail:
                        error_msg = error_detail
                    else:
                        error_msg = f'直播流连接失败：{error_detail}'
                    # 403/鉴权失败：交给平台策略隔离坏候选并强制刷新。
                    if _should_refresh_failed_stream(error_detail):
                        try:
                            def _mark_failed_candidate_on_start():
                                room = mgr.get_room(room_id)
                                if room is not None:
                                    mark_failed_candidate(room.stream_info, error_detail)
                            await loop.run_in_executor(
                                _bridge_executor,
                                lambda: bridge.manager.call(_mark_failed_candidate_on_start),
                            )
                        except Exception as exc:
                            _log.debug("MSE start candidate policy failed: %s", exc)
                        try:
                            await loop.run_in_executor(
                                _recording_executor, lambda: mgr.refresh_stream_url(room_id, force=True)
                            )
                        except Exception as exc:
                            _log.error("MSE start 403 URL refresh failed: %s", exc)
                    await srv.broadcast('preview_phase', {'room_id': room_id, 'phase': 'error'})
                    return {'success': False, 'room_id': room_id, 'error': error_msg}
                # 启动成功：通过 orchestrator.call 在编排线程更新 preview_enabled
                # 若此处抛异常，streamer 已在 _mse_streamers 中但前端不知需要 stop，
                # 需主动清理避免进程泄漏
                def _set_preview_enabled():
                    room = mgr.get_room(room_id)
                    if room is not None:
                        new_epoch = uuid4().hex
                        room.preview_enabled = True
                        room.preview_mode = 'live_mse'
                        room.preview_error = ''
                        _set_preview_epoch(room, new_epoch)
                        get_timeline_service().on_preview_epoch_change(room_id, new_epoch)
                    return True
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        _bridge_executor, lambda: bridge.manager.call(_set_preview_enabled)
                    )
                except Exception as exc:
                    # orchestrator.call 失败：清理已注册的 streamer，避免进程泄漏
                    _log.error("MSE preview_enabled 设置失败，清理 streamer: %s", exc)
                    leak_streamer = _preview_stream_registry().pop(room_id)
                    if leak_streamer is not None:
                        try:
                            leak_streamer.stop()
                        except Exception as stop_exc:
                            _log.debug("停止泄漏 streamer 失败 (cleanup): %s", stop_exc)
                        _stop_idle_shared_ingest(room_id, reason="preview state sync failed")
                    return {'success': False, 'room_id': room_id, 'error': f'预览状态同步失败：{humanize_error(str(exc))}'}
                _note_mse_reconnect_event(room_id, "accepted")
                # streaming phase 由首个 init 段到达时广播（_push_mse_segment），
                # 此处仅重置 live 标志；启动期间 phase 保持 probing，避免
                # 前端 watchdog 在流未连通时误触发重连
                _mse_live_phase.discard(room_id)
                _broadcast_rooms()
                return _mse_preview_success_response(room_id, data, note='mse streaming started')
            finally:
                with _mse_starting_lock:
                    _mse_starting.discard(room_id)
        else:
            # Stop MSE streaming
            streamer = _preview_stream_registry().pop(room_id)
            if streamer is not None:
                def _stop():
                    streamer.stop()
                await asyncio.get_running_loop().run_in_executor(_bridge_executor, _stop)
                _stop_idle_shared_ingest(room_id, reason="preview stopped")
            def _disable():
                room = mgr.get_room(room_id)
                if room:
                    room.preview_enabled = False
                    room.preview_mode = 'live_mse'
                    _clear_preview_clock(room)
                return True
            await asyncio.get_running_loop().run_in_executor(_bridge_executor, lambda: bridge.manager.call(_disable))
            _mse_reconnect_state.pop(room_id, None)
            _mse_live_phase.discard(room_id)
            _clear_mse_push_paused(room_id)
            _broadcast_rooms()
            _log.info("MSE 预览已停止: room_id=%s", room_id)
            await srv.broadcast('preview_phase', {'room_id': room_id, 'phase': 'idle'})
            return {'success': True, 'note': 'mse streaming stopped'}
    @server.on('request_mse_init')
    async def handle_request_mse_init(data):
        """前端挂载 VideoPreview 后主动请求补发 init 段。
        消除 mse_init 早于 rooms_updated 到达前端导致的竞态：前端收到
        rooms_updated 后才挂载 VideoPreview 并注册 player，此时可能已
        错过后端首次广播的 mse_init。本 handler 从缓存的 init 段重发。
        """
        room_id = (data or {}).get('room_id')
        channel = (data or {}).get('channel') or 'live'
        if not room_id:
            return {'success': False, 'error': 'room_id is required'}
        _log.debug("请求 MSE init 重发: room_id=%s, channel=%s", room_id, channel)
        # 方案 A：回看不再走后端流通道，MSE 只剩直播单通道（channel 仅回显给旧前端）。
        streamer = _preview_stream_registry().get(room_id)
        if streamer is None:
            _log.debug("request_mse_init: room_id=%s 流未启动", room_id)
            return {'success': False, 'error': 'MSE 流未启动'}
        ok = streamer.replay_init()
        _log.debug("request_mse_init: room_id=%s, ok=%s, channel=%s", room_id, ok, channel)
        return {
            'success': ok,
            'room_id': room_id,
            'channel': channel,
            'note': 'init replayed' if ok else 'init not ready yet',
        }
    @server.on('mse_backpressure')
    async def handle_mse_backpressure(data):
        """前端 MSE pending 过高时通知后端暂停推送 media 段。
        data: { room_id, state: 'pause'|'resume', pending?: number }
        """
        room_id = (data or {}).get('room_id') or ''
        state = (data or {}).get('state') or ''
        if not room_id or state not in ('pause', 'resume'):
            return {'success': False, 'error': 'room_id and state=pause|resume required'}
        with _mse_push_paused_lock:
            if state == 'pause':
                _mse_push_paused.add(room_id)
                # 记录暂停时刻：推送侧据此超时自愈（前端 resume 可能永远不来）
                _mse_push_paused_at[room_id] = time.monotonic()
                _mse_push_dropped.setdefault(room_id, 0)
            else:
                _mse_push_paused.discard(room_id)
                _mse_push_paused_at.pop(room_id, None)
                _mse_push_dropped.pop(room_id, None)
            paused = room_id in _mse_push_paused
        _log.debug(
            "mse_backpressure: room=%s state=%s pending=%s paused=%s",
            room_id, state, (data or {}).get('pending'), paused,
        )
        return {'success': True, 'room_id': room_id, 'state': state}
    def _broadcast_analysis_progress(room_id: str, stage: str, progress: float, detail: str) -> None:
        """广播 AI 分析进度到前端。
        使用 bridge.queue_broadcast 线程安全地投递消息，
        与 _queue_rooms_update / _broadcast_system_stats 采用相同的广播模式。
        广播失败只记日志，不中断分析流程。
        """
        try:
            bridge.queue_broadcast({
                'type': 'analysis_progress',
                'data': {
                    'room_id': room_id,
                    'stage': stage,
                    'progress': progress,
                    'detail': detail,
                },
            })
        except Exception as exc:
            _log.warning("广播分析进度失败: %s", exc)
    def _merge_highlights(existing: list[dict[str, Any]], new_hl: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """合并历史高光与新增高光, 基于 start/end 去重 (IoU >= 0.6 视为重复, 保留分数高的)。
        用于 scene 模式增量分析的累积, 避免全量替换丢失历史高光。
        """
        from lsc.analyzer.pipeline import _deduplicate_highlights
        return _deduplicate_highlights(existing + new_hl, iou_threshold=0.6)
    _CLIP_KEY_CACHE_MAX = 20000  # clip key 缓存上限：超限裁掉最旧一半，防长期运行无限增长
    def _bounded_clip_key_add(cache: dict, key: str, value: Any = None) -> None:
        """向保序 dict 缓存写入 key；超上限时裁掉最旧一半（近似 LRU）。"""
        if len(cache) >= _CLIP_KEY_CACHE_MAX:
            for _old_key in list(cache)[: _CLIP_KEY_CACHE_MAX // 2]:
                cache.pop(_old_key, None)
        cache[key] = value
    _exported_clip_ids: dict[str, None] = {}  # 已真正导出 / 入导出队列（保序、有界）
    _listed_clip_ids: dict[str, None] = {}  # 已向切片列表广播过的 room:round_key（保序、有界）
    _listed_clip_bounds: dict[str, tuple[float, float, str]] = {}  # listed_key -> (start, end, status)
    _deleted_clip_keys: dict[str, None] = {}  # 用户删除的 listed_key（tombstone，防止 OCR upsert 复活）
    _refined_round_keys: set[str] = set()  # 精修中或已确认的 round_key（OCR 不得改边界）

    def _forget_room_registries(room_id: str) -> int:
        """房间被移除（而非仅换 epoch）时注销它的全部按房间登记的账本。

        委托既有的 `_reset_epoch_scoped_clip_state`（它已覆盖
        _listed_clip_ids / bounds / _exported_clip_ids / _deleted_clip_keys /
        _listed_clip_labels / _refined_round_keys），这里只补它管不到的
        **按裸 room_id 增长**的两个标签计数器 —— 它们此前全仓无任何 pop/clear，
        而删房路径此前一次都没调用过 epoch 清理，等于房间来回增删即永久累积。
        """
        if not room_id:
            return 0
        with _clip_label_lock:
            _manual_clip_counters.pop(room_id, None)
            _ai_clip_counters.pop(room_id, None)
        return _reset_epoch_scoped_clip_state(room_id)
    # 保护 _refined_round_keys 的锁：asyncio handler 与分析 executor 线程
    # 均会并发读写（#102），无锁可导致重复导出或 OCR 误改冻结边界
    _refined_round_keys_lock = threading.Lock()
    def _reset_epoch_scoped_clip_state(room_id: str, prev_state: dict[str, Any] | None = None) -> int:
        """新录制 epoch：清空上一会话按房间登记的切片键位与精修冻结。

        listed_clips / _listed_clip_ids / _listed_clip_bounds / _exported_clip_ids /
        _deleted_clip_keys 均以 ``room:round_key`` 为键；新录制 epoch 的同号
        round_key 是完全不同的回合，旧登记必须清理，否则旧切片会混入权威快照
        （前端/剪映草稿）或压制新切片的入列广播。
        """
        with _analysis_jobs_lock:
            removed = _strip_room_scoped_keys(
                room_id,
                _listed_clip_ids,
                _listed_clip_bounds,
                _exported_clip_ids,
                _deleted_clip_keys,
                # 标签记忆同样按 room:round_key 作用域：新 epoch 的同号 round_key
                # 必须重新分配标签，否则会复用上一场录像的标签
                _listed_clip_labels,
            )
            if isinstance(prev_state, dict):
                prev_state['listed_clips'] = {}
        # 精修冻结键已改为 ``room:round_key`` 作用域，仅清理本房间的旧 epoch 冻结，
        # 不影响其他并发分析任务的冻结边界
        with _refined_round_keys_lock:
            removed += _strip_room_scoped_keys(room_id, _refined_round_keys)
        return removed
    def _remember_continuous_listed_clip(payload: dict[str, Any]) -> None:
        """Keep an authoritative clip snapshot for WS reconnect/reload recovery."""
        room_id = str(payload.get("room_id") or "")
        if not room_id:
            return
        snapshot_key = f"{room_id}:{payload.get('round_key') or payload.get('clip_id') or ''}"
        with _analysis_jobs_lock:
            if snapshot_key in _deleted_clip_keys:
                return
            snapshots: dict[str, dict[str, Any]] | None = None
            for task_state in _continuous_tasks.values():
                target_ids = task_state.get("target_room_ids") or []
                if room_id not in target_ids:
                    continue
                snapshots = task_state.setdefault("listed_clips", {})
                break
            if snapshots is None:
                # 同步分析（start_analysis_export）无 _continuous_tasks 条目，记到
                # _analysis_jobs 任务状态，供断连后 get_analysis_status 恢复。
                for job_state in _analysis_jobs.values():
                    target_ids = job_state.get("target_room_ids") or []
                    if room_id not in target_ids:
                        continue
                    snapshots = job_state.setdefault("listed_clips", {})
                    break
            if snapshots is None:
                return
            snapshots[snapshot_key] = dict(payload)
            if len(snapshots) > 512:
                for stale_key in list(snapshots)[:256]:
                    snapshots.pop(stale_key, None)
    async def _auto_export_highlights(main_room, target_rooms, highlights, job_prefix, preset_id='',
                                      defer_export: bool = True,
                                      confirm_status: str = 'pending',
                                      list_only: bool = False):
        """确认高光先入切片列表；默认延后导出，压力缓解后再真正 queue_export。
        defer_export=True（持续分析默认）:
          - 仅广播 clip_queued（export_deferred），不启动 FFmpeg
          - 任务写入 _deferred_export_jobs，由 _flush_deferred_exports 消费
        defer_export=False:
          - 立即 queue_export（手动/一次性同步分析路径）
        list_only=True:
          - 仅广播 clip_queued 入列，不写 _deferred_export_jobs（pending/ocr 不自动导出）
        confirm_status:
          - clip_queued 载荷中的确认状态（pending/refining/user_confirmed/ocr_confirmed）
        """
        if not highlights or not target_rooms:
            return []
        # C2：扫描通路的审计终态必须同时进 durable 账本（幂等，按 round_key）。
        # 现场：20:43:26 round-000105 定稿（audit=passed）只进了 listed_clips，
        # accepted/rejected + audit_terminal_total 停在 4，收尾 sidecar 因此缺 105，
        # 导出时权威回落到 20:37 的旧分析 sidecar，被改回 pending_lookahead 后按"未确认"跳过。
        _project_scan_audit_terminals_for_room(
            str(getattr(main_room, 'room_id', '') or ''), highlights,
        )
        # L2：定稿后组内择一（同一真实回合被多条候选认领时只留一条；原因码可辨）
        _kept_highlights, _merged_highlights = _dedupe_overlapping_rounds(highlights)
        if _merged_highlights:
            _mark_merged_rounds(
                str(getattr(main_room, 'room_id', '') or ''),
                _merged_highlights,
                broadcast=bridge.queue_broadcast,
            )
            highlights = _kept_highlights
        main_rec = _recording_media_start(main_room)
        main_offset = float(getattr(main_room, 'content_offset', 0.0) or 0.0)
        submitted_jobs = set()
        min_dur = _min_highlight_duration_for_queue(list_only=list_only)
        # 副房停录后录制文件已定格：时长上限用于映射越界校验（仅对非录制房探测一次，
        # ffprobe 卸载到 _probe_executor 避免阻塞编排线程）。
        target_dur_cache: dict[str, float | None] = {}
        async def _target_recording_limit(target_room: Any) -> float | None:
            rid = getattr(target_room, 'room_id', '') or ''
            if rid in target_dur_cache:
                return target_dur_cache[rid]
            limit: float | None = None
            if not getattr(target_room, 'is_recording', False):
                _tpath = getattr(target_room, 'record_output_path', '') or ''
                if _tpath and os.path.isfile(_tpath):
                    try:
                        loop = asyncio.get_running_loop()
                        _tdur = await loop.run_in_executor(
                            _probe_executor, _get_video_duration, _tpath,
                        )
                        if _tdur and _tdur > 0:
                            limit = float(_tdur)
                    except Exception as exc:
                        _log.debug("副房录制时长探测失败，跳过越界校验: room=%s, %s", rid, exc)
            target_dur_cache[rid] = limit
            return limit
        for idx, hl in enumerate(highlights):
            source_start = float(hl.get('start', 0) or 0)
            source_end = float(hl.get('end', 0) or 0)
            if source_start >= source_end:
                continue
            if source_end - source_start < min_dur:
                _log.info(
                    "跳过过短高光 %.1f-%.1f (min=%.1fs, list_only=%s)",
                    source_start, source_end, min_dur, list_only,
                )
                continue
            round_idx = int(hl.get('round_index', idx + 1))
            round_key = _valorant_round_key(hl)
            for target_room in target_rooms:
                rid = getattr(target_room, 'room_id', '')
                if not rid:
                    continue
                target_rec = _recording_media_start(target_room)
                target_offset = float(getattr(target_room, 'content_offset', 0.0) or 0.0)
                delta = (main_rec - target_rec) + (main_offset - target_offset)
                export_start = max(0.0, source_start + delta)
                export_end = max(0.0, source_end + delta)
                if export_start >= export_end:
                    continue
                if export_end - export_start < min_dur:
                    continue
                # 多房间收尾：副房已停录时其录制文件定格，映射出点不得越过文件末尾，
                # 否则列出/导出的切片内容缺失（副房先停、主房继续分析时必然触发）。
                _tlimit = await _target_recording_limit(target_room)
                if _tlimit is not None and export_end > _tlimit + _RECORDING_MAPPING_BOUNDS_EPS:
                    _log.warning(
                        "副房已停录，映射越界跳过: room=%s, %.1f-%.1f > dur=%.1fs",
                        rid, export_start, export_end, _tlimit,
                    )
                    continue
                room_name = getattr(target_room, 'streamer_name', '') or rid
                listed_key = f"{rid}:{round_key}"
                start_r = round(export_start, 1)
                end_r = round(export_end, 1)
                if list_only:
                    # Take a snapshot under the lock to avoid concurrent
                    # mutation during the membership check (#102)
                    with _refined_round_keys_lock:
                        refined_snapshot = set(_refined_round_keys)
                    action = _should_broadcast_clip_list_update(
                        listed_key,
                        round_key,
                        start_r,
                        end_r,
                        confirm_status,
                        listed_ids=_listed_clip_ids,
                        exported_ids=_exported_clip_ids,
                        refined_keys=refined_snapshot,
                        listed_bounds=_listed_clip_bounds,
                        deleted_keys=_deleted_clip_keys,
                    )
                    if action == "skip":
                        continue
                    label = _resolve_ai_clip_label(
                        listed_key, rid, room_name, round_idx,
                        is_first=(action == "first"),
                    )
                    job_id = f"auto-{job_prefix}-{round_key}-{rid}"
                    clip_id = _clip_id(rid, export_start, export_end)
                    _bounded_clip_key_add(_listed_clip_ids, listed_key)
                    _bounded_clip_key_add(_listed_clip_bounds, listed_key, (start_r, end_r, confirm_status))
                    submitted_jobs.add((round_key, rid))
                    clip_payload = {
                            'clip_id': clip_id,
                            'job_id': job_id,
                            'room_id': rid,
                            'room_name': room_name,
                            'label': label,
                            'start': start_r,
                            'end': end_r,
                            'export_deferred': True,
                            'confirm_status': confirm_status,
                            'round_key': round_key,
                            'recording_id': str(getattr(target_room, 'recording_id', '') or ''),
                            'upsert': action == "upsert",
                            **_hybrid_clip_metadata(hl),
                    }
                    _remember_continuous_listed_clip(clip_payload)
                    bridge.queue_broadcast({
                        'type': 'clip_queued',
                        'data': clip_payload,
                    })
                    _log.info(
                        "仅入列(%s): room=%s, round_key=%s, status=%s, %.1f-%.1f",
                        action, rid, round_key, confirm_status, export_start, export_end,
                    )
                    continue
                if listed_key in _exported_clip_ids:
                    continue
                label = _resolve_ai_clip_label(listed_key, rid, room_name, round_idx, is_first=True)
                job_id = f"auto-{job_prefix}-{round_key}-{rid}"
                clip_id = _clip_id(rid, export_start, export_end)
                if defer_export:
                    _deferred_export_jobs.append({
                        'room_id': rid,
                        'start': export_start,
                        'end': export_end,
                        'label': label,
                        'preset_id': preset_id,
                        'job_id': job_id,
                        'round_key': round_key,
                        'clip_id': clip_id,
                        'room_name': room_name,
                        'listed_key': listed_key,
                    })
                    _bounded_clip_key_add(_exported_clip_ids, listed_key)
                    _bounded_clip_key_add(_listed_clip_ids, listed_key)
                    _bounded_clip_key_add(_listed_clip_bounds, listed_key, (start_r, end_r, confirm_status))
                    submitted_jobs.add((round_key, rid))
                    bridge.queue_broadcast({
                        'type': 'clip_queued',
                        'data': {
                            'clip_id': clip_id,
                            'job_id': job_id,
                            'room_id': rid,
                            'room_name': room_name,
                            'label': label,
                            'start': start_r,
                            'end': end_r,
                            'export_deferred': True,
                            'confirm_status': confirm_status,
                            'round_key': round_key,
                            'recording_id': str(getattr(target_room, 'recording_id', '') or ''),
                            **_hybrid_clip_metadata(hl),
                        },
                    })
                    _log.info("延后导出仅入列: room=%s, job_id=%s, %.1f-%.1f", rid, job_id, export_start, export_end)
                    continue
                result = await queue_export(
                    rid, export_start, export_end,
                    label=label, preset_id=preset_id,
                    source='ai_highlight', job_id=job_id,
                )
                if result.get('success'):
                    _bounded_clip_key_add(_exported_clip_ids, listed_key)
                    _bounded_clip_key_add(_listed_clip_ids, listed_key)
                    _bounded_clip_key_add(_listed_clip_bounds, listed_key, (start_r, end_r, confirm_status))
                    submitted_jobs.add((round_key, rid))
                    bridge.queue_broadcast({
                        'type': 'clip_queued',
                        'data': {
                            'clip_id': clip_id,
                            'job_id': job_id,
                            'room_id': rid,
                            'room_name': room_name,
                            'label': label,
                            'start': start_r,
                            'end': end_r,
                            'export_deferred': False,
                            'confirm_status': confirm_status,
                            'round_key': round_key,
                            'recording_id': str(getattr(target_room, 'recording_id', '') or ''),
                            **_hybrid_clip_metadata(hl),
                        },
                    })
                    _log.info("自动导出入队: room=%s, job_id=%s, %.1f-%.1f", rid, job_id, export_start, export_end)
                else:
                    _log.warning("自动导出入队失败: room=%s, error=%s", rid, result.get('error'))
            if idx < len(highlights) - 1:
                try:
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    break
        return submitted_jobs
    async def _flush_deferred_exports(force: bool = False) -> int:
        """压力缓解或收尾时，把延后队列真正送进导出 worker。"""
        if not _deferred_export_jobs:
            return 0
        pressure = _analysis_pressure()
        if not force and (
            pressure.get('pause_analysis')
            or pressure.get('level') == 'critical'
        ):
            return 0
        jobs = list(_deferred_export_jobs)
        _deferred_export_jobs.clear()
        flushed = 0
        for job in jobs:
            try:
                result = await queue_export(
                    job['room_id'], job['start'], job['end'],
                    label=job['label'], preset_id=job.get('preset_id', ''),
                    source='ai_highlight', job_id=job['job_id'],
                )
            except Exception as exc:
                # 单项异常不得吞掉剩余任务：queue_export 抛异常时本项上报失败
                # 并解除已导出去重标记（否则切片永久显示「已入列」且无法重试），
                # 其余任务继续处理。
                _log.error("延后导出抛异常: room=%s, job=%s, error=%s",
                           job['room_id'], job['job_id'], exc)
                _exported_clip_ids.pop(job.get('listed_key', ''), None)
                bridge.queue_broadcast({
                    'type': 'clip_failed',
                    'data': {
                        'room_id': job['room_id'],
                        'job_id': job['job_id'],
                        # clip_failed 始终通知（§11.4）：FFmpeg 原文转友好提示
                        'error': f"延后导出任务异常: {humanize_error(str(exc))}",
                    },
                })
                continue
            if result.get('success'):
                flushed += 1
                bridge.queue_broadcast({
                    'type': 'clip_export_started',
                    'data': {
                        'clip_id': job.get('clip_id'),
                        'job_id': job['job_id'],
                        'room_id': job['room_id'],
                    },
                })
                _log.info("延后导出入队: room=%s, job_id=%s", job['room_id'], job['job_id'])
            else:
                _deferred_export_jobs.append(job)
                _log.warning("延后导出入队失败: %s", result.get('error'))
        return flushed
    async def _continuous_valorant_worker(
        room_id, mode, game, threshold,
        _continuous_tasks, _analysis_semaphore, _analysis_thread_semaphore,
        _bridge_executor,
        scan_result_container: dict,
    ) -> None:
        """后台 Worker：连续执行 detect_valorant_rounds_ocr。
        持有 _analysis_semaphore 确保同时只有 1 个 FFmpeg。
        主循环通过 scan_result_container['video_path'] / ['current_dur'] / ['refine_with_ocr']
        传入最新参数，通过 ['done_event'] 获知何时消费完毕、何时需重启分析。
        """
        loop = asyncio.get_running_loop()
        _log.info(f"持续分析 Worker 启动: room_id={room_id}, mode={mode}")
        try:
            while True:
                with _analysis_jobs_lock:
                    if _continuous_tasks.get(room_id, {}).get('cancelled'):
                        break
                # 等待主循环 kick 或上一次结果被消费
                await asyncio.sleep(0.5)
                with _analysis_jobs_lock:
                    task_state = _continuous_tasks.get(room_id)
                if not task_state or task_state.get('cancelled'):
                    break
                if not task_state.get('scan_requested'):
                    continue
                video_path = task_state.get('video_path')
                current_dur = task_state.get('current_dur', 0.0)
                # recording_id 比路径更可靠：收尾改名可以继续消费，重连
                # 复用同一路径则必须中止旧 epoch，避免结果写回新文件。
                scan_recording_id = str(task_state.get('recording_id') or '')
                refine_with_ocr = task_state.get('refine_with_ocr', False)
                scan_range = task_state.get('scan_range', (0.0, current_dur))
                scan_timeout = int(task_state.get('scan_timeout', 120))
                _finalizing = bool(
                    task_state.get('finalizing') or task_state.get('finalize_pending')
                )
                _finalize_boundary_pass = bool(
                    task_state.get('finalize_boundary_pass', _finalizing)
                )
                task_state['degraded_mode'] = None
                if not video_path or current_dur <= 3.0:
                    task_state['scan_requested'] = False
                    continue
                _vp = video_path  # capture for closure
                rotation_cancel_logged = False
                def _scan_cancel_check():
                    nonlocal rotation_cancel_logged
                    with _analysis_jobs_lock:
                        st = _continuous_tasks.get(room_id, {})
                        cancelled = bool(st.get('cancelled') or st.get('scan_abort'))
                        current_recording_id = str(st.get('recording_id') or '')
                    if (
                        not cancelled
                        and scan_recording_id
                        and current_recording_id
                        and current_recording_id != scan_recording_id
                    ):
                        if not rotation_cancel_logged:
                            rotation_cancel_logged = True
                            _log.info(
                                "持续分析检测到录制 epoch 切换，提前中止旧文件扫描: "
                                "room_id=%s, old_epoch=%s, new_epoch=%s",
                                room_id,
                                scan_recording_id,
                                current_recording_id,
                            )
                        return True
                    return cancelled
                def _refine_cancel_check():
                    # 粗扫即将抢占时置 refine_abort，密扫须尽快退出释放 semaphore
                    with _analysis_jobs_lock:
                        st = _continuous_tasks.get(room_id, {})
                        return bool(
                            st.get('cancelled')
                            or st.get('scan_abort')
                            or st.get('refine_abort')
                        )
                def _do_scan(
                    _vp=_vp,
                    _dur=current_dur,
                    _ocr=refine_with_ocr,
                    _range=scan_range,
                    _mode=mode,
                ):
                    from lsc.utils.helpers import resolve_real_video_path
                    _vp = resolve_real_video_path(_vp)
                    from lsc.analyzer.base import ScanWindow
                    from lsc.analyzer.registry import get as get_analyzer
                    _cfg = load_config()
                    _ffmpeg = _cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
                    _cancel = _scan_cancel_check
                    plugin = get_analyzer(game)
                    if game == 'valorant' and _mode == 'valorant_round':
                        _window = ScanWindow(
                            start_sec=float(_range[0]),
                            end_sec=float(_range[1]),
                            timeout_sec=float(scan_timeout),
                            use_ocr=bool(_ocr),
                        )
                        _scan_state = {
                            'mode': _mode,
                            'game': game,
                            'ffmpeg_path': _ffmpeg,
                            'session_id': str(task_state.get('session_id', '') or ''),
                            'runtime_state': task_state.setdefault('ocr_runtime_state', {}),
                            'current_dur': _dur,
                            'finalize': _finalize_boundary_pass,
                            'valorant_profile': str(task_state.get('valorant_profile') or 'pov'),
                            'ocr_sample_interval': float(task_state.get('ocr_sample_interval', 1.0)),
                            'realtime_fast_mode': bool(task_state.get('realtime_fast_mode', False)),
                            'deferred_audit': not _finalizing,
                        }
                        _rounds = plugin.scan_window(
                            _vp, _window, _scan_state, cancel_check=_cancel,
                        )
                        return {
                            'rounds': _rounds or [],
                            'scan_succeeded': bool(_scan_state.get('scan_succeeded', True)),
                        }
                    # 走到这里说明启动侧的能力闸被绕过（`analysis_handlers
                    # .handle_start_continuous_analysis` 已把非 Valorant-回合 组合拦下）。
                    # 音频节奏粗扫已随纯 OCR 简化移除，这里**没有**可跑的持续扫描实现；
                    # 原先调 `_detect_rounds_by_audio_rhythm` 恒返回 []，于是"本轮扫描成功
                    # 但 0 回合"，把未覆盖窗口误标成已覆盖（债务报告 §11.18-D）。
                    # 现在如实报 scan_succeeded=False：窗口保持未覆盖，并由既有的
                    # `_ScanWindowRetryError` 路径记一条简短 warning。
                    if note_degradation(
                        "analyzer", "continuous_scan_combo_unsupported",
                        reason=f"{game}/{_mode}",
                    ):
                        _log.error(
                            "持续分析收到不支持的组合 game=%s mode=%s：本轮按未覆盖处理",
                            game, _mode,
                        )
                    return {'rounds': [], 'scan_succeeded': False}
                task_state['scan_requested'] = False
                task_state['scan_running'] = True
                task_state['scan_abort'] = False
                # 粗扫与审计解耦（A-05）：审计在独立 _refine_semaphore 上运行，
                # 不再占用粗扫的 asyncio semaphore。粗扫 kick 时根据实时 backlog
                # 决定是否抢占审计：
                #   - backlog > _REFINE_PREEMPT_BACKLOG_SEC 或审计超预算：置
                #     refine_abort，审计经 cancel_check 数秒内退出并释放线程
                #     semaphore，粗扫立即前进（旧实现会让一次审计批阻塞覆盖
                #     60–90s，滞后永远追不平）；
                #   - 低滞后窗口：等待审计跑完一个批次（受 _BCAST_REFINE_KEEP_MAX_SEC
                #     硬上限约束），保证审计能完整定稿而不是被无限饿死。
                _refine_started_at = float(
                    task_state.get('refine_started_at')
                    or task_state.get('refine_requested_at')
                    or 0.0
                )
                _refine_elapsed = (
                    max(0.0, time.time() - _refine_started_at)
                    if _refine_started_at > 0.0
                    else float('inf')
                )
                _refine_active_now = bool(
                    task_state.get('refine_running') or task_state.get('refine_pending')
                )
                _backlog_now = max(
                    0.0,
                    float(task_state.get('recorded_duration') or 0.0)
                    - float(scan_range[1] or 0.0),
                )
                task_state['refine_abort'] = bool(
                    _refine_active_now
                    and (
                        _backlog_now > _REFINE_PREEMPT_BACKLOG_SEC
                        or _refine_elapsed >= _BCAST_REFINE_KEEP_MAX_SEC
                    )
                    and not task_state.get('refine_fairness_active')
                )
                task_state['_scan_start_mono'] = time.monotonic()
                try:
                    # 超时后仍须持锁等到线程经 cancel_check 退出，避免双 OCR 并发压垮 DirectML。
                    async with _analysis_semaphore:
                        def _run_scan_guarded():
                            with _analysis_thread_semaphore:
                                return _do_scan()

                        fut = loop.run_in_executor(_ai_executor, _run_scan_guarded)
                        try:
                            scan_payload = await asyncio.wait_for(
                                asyncio.shield(fut),
                                timeout=scan_timeout,
                            )
                            if isinstance(scan_payload, dict) and 'rounds' in scan_payload:
                                result = scan_payload.get('rounds') or []
                                scan_succeeded = bool(scan_payload.get('scan_succeeded'))
                            else:
                                result = scan_payload or []
                                scan_succeeded = True
                            if not scan_succeeded:
                                # 取消路径（停止/录制 epoch 切换）会令 OCR 检测器置
                                # scan_succeeded=False；停止时这是正常退出，不能当成
                                # “读取失败”触发无意义的窗口重试日志/状态。
                                with _analysis_jobs_lock:
                                    _cancelling_now = bool(
                                        task_state.get('cancelled')
                                        or task_state.get('scan_abort')
                                    )
                                if _cancelling_now:
                                    _log.info(
                                        "持续分析扫描被取消，窗口不再重试: room_id=%s",
                                        room_id,
                                    )
                                    raise asyncio.CancelledError()
                                # 实测（2026-09-11）：录制 epoch 切换时窗口**已经**换了文件，
                                # 于是"读不到有效帧"是**预期**结果，不是故障。原先抛普通
                                # RuntimeError → 外层 `except Exception` 用 exc_info=True 打出
                                # 完整 traceback（run6/run7 里都能看到），把日志噪音当成异常。
                                # 这里单独分类：不抛异常，记一条简短 warning 后继续下一轮。
                                raise _ScanWindowRetryError(
                                    '扫描未读取到有效帧，保留当前窗口等待重试'
                                )
                        except TimeoutError:
                            task_state['scan_abort'] = True
                            _log.warning(
                                "持续分析扫描超时，中止 OCR/抽帧: room_id=%s, timeout=%ss",
                                room_id,
                                scan_timeout,
                            )
                            # 等待同一线程真实退出后才能离开 semaphore；硬上限防止永久挂死。
                            try:
                                await asyncio.wait_for(
                                    asyncio.shield(fut),
                                    timeout=_SCAN_ABORT_HARD_SEC,
                                )
                            except TimeoutError:
                                _log.error(
                                    "扫描线程硬超时仍未退出，放弃等待以免占死任务槽: room_id=%s",
                                    room_id,
                                )
                            raise
                        completed_dur = (
                            float(scan_range[1])
                            if game == 'valorant' and mode == 'valorant_round'
                            else current_dur
                        )
                        # 粗结果先入列：唤醒主循环，消除密扫尖峰对入列延迟
                        scan_result_container['result'] = result or []
                        scan_result_container['error'] = None
                        scan_result_container['scan_succeeded'] = True
                        scan_result_container['video_path'] = video_path
                        scan_result_container['recording_id'] = scan_recording_id
                        scan_result_container['current_dur'] = completed_dur
                        scan_result_container['scan_range'] = (
                            float(scan_range[0]), float(scan_range[1])
                        )
                        scan_result_container['completed_at'] = time.time()
                        # 直播沿优先（P1-5）：本窗是否插队到文件尾（主循环据此不推进
                        # 主游标 —— 否则中间缺口会被误认为已覆盖）。
                        scan_result_container['live_first'] = bool(
                            str(task_state.get('scan_reason') or '') == 'live_first'
                        )
                        scan_result_container['degraded_mode'] = None
                        scan_result_container['boundary_refine_pass'] = False
                        done_ev = task_state.get('scan_done_event')
                        if done_ev is not None:
                            try:
                                done_ev.set()
                            except Exception:
                                _log.debug("scan_done_event.set 失败", exc_info=True)
                        _log.info(
                            "持续分析 Worker 完成: room_id=%s, %d 回合",
                            room_id,
                            len(result or []),
                        )
                        # 密扫与 broadcast 审计改后台（A-03）：粗结果先入列并推进游标，
                        # 随后在后台执行物理入点密扫与视觉审计，避免阻塞粗扫主循环。
                        _is_bcast = str(task_state.get('valorant_profile') or 'pov') == 'broadcast'
                        _rs_state = task_state.setdefault('ocr_runtime_state', {})
                        _bcast_pending_cnt = len(_rs_state.get('broadcast_pending_rounds') or [])
                        task_state['audit_queue_depth'] = _bcast_pending_cnt
                        _need_refine = [
                            r for r in (result or [])
                            if isinstance(r, dict) and r.get('boundary_refined') is False
                        ] or (_is_bcast and _bcast_pending_cnt > 0)
                        # 已明显滞后时跳过密扫（优先追赶），优先追赶粗扫（密扫单回合可达 30–55s）。
                        # 扫描窗口可能耗时数十秒，`current_dur` 是 kick 时的快照，
                        # 不能用它判断当前是否已进入 priority/degraded catchup。
                        # 优先读取主循环近期写入的 current/recorded duration，
                        # 防止追赶期间仍启动后台密扫占用分析槽。
                        _live_current_dur = max(
                            float(current_dur or 0.0),
                            float(task_state.get('current_dur') or 0.0),
                            float(task_state.get('recorded_duration') or 0.0),
                        )
                        _lag_now = max(0.0, _live_current_dur - float(completed_dur))
                        _bcast_ready_cnt = _count_broadcast_ready_candidates(
                            _rs_state.get('broadcast_pending_rounds') or [],
                            _live_current_dur,
                        )
                        _allow_background_refine = _should_run_broadcast_refine(
                            _lag_now,
                            finalizing=_finalizing,
                            pending_count=_bcast_pending_cnt,
                            ready_count=_bcast_ready_cnt,
                        )
                        _coarse_since_refine = int(
                            task_state.get('coarse_windows_since_refine') or 0
                        )
                        _refine_fairness_due = bool(
                            _is_bcast
                            and _bcast_pending_cnt > 0
                            and (
                                _bcast_ready_cnt > 0
                                or _coarse_since_refine >= _REFINE_FAIRNESS_COARSE_WINDOWS
                            )
                        )
                        if _is_bcast and _bcast_pending_cnt > 0:
                            task_state['coarse_windows_since_refine'] = _coarse_since_refine + 1
                        _refine_task = task_state.get('refine_task')
                        _refine_active = bool(
                            _refine_task is not None and not _refine_task.done()
                        )
                        if (
                            _need_refine
                            and game == 'valorant'
                            and mode == 'valorant_round'
                            # 收尾期间默认不开新审计；但赛事分支若仍有待审计候选，
                            # 必须放行——否则候选永远等不到 finalize=True 的那次审计，
                            # 只能被 _FINALIZE_TAIL_STALL_MAX_ROUNDS 兜底强制定稿
                            # （实测 2026-09-11：收尾 10 分钟 0 帧推理，候选卡 pending，
                            # 收尾判定无限「继续补扫」）。_should_run_broadcast_refine
                            # 在 finalizing 时本就返回 True。
                            and (
                                not _finalizing
                                or (_is_bcast and _bcast_pending_cnt > 0)
                            )
                            and not task_state.get('cancelled')
                            and not task_state.get('scan_abort')
                            and not task_state.get('stop_tail_scan')
                            and (_allow_background_refine or _refine_fairness_due)
                            and not _refine_active
                        ):
                            _refine_vp = video_path
                            _refine_rounds = [dict(r) for r in (result or [])]
                            _refine_dur = completed_dur
                            _refine_profile = str(
                                task_state.get('valorant_profile') or 'pov'
                            )
                            async def _boundary_refine_bg(
                                _vp=_refine_vp,
                                _rounds=_refine_rounds,
                                _dur=_refine_dur,
                                _profile=_refine_profile,
                            ):
                                def _publish_refine_results(_rounds: list[dict[str, Any]]) -> None:
                                    # 精修结果已经在 _enqueue_refine_result 中可靠入队。
                                    # 这里只负责唤醒主循环；绝不能再写共享的单值
                                    # scan_result_container，否则会覆盖尚未消费的粗扫结果。
                                    _pub_ev = None
                                    with _analysis_jobs_lock:
                                        _pub_st = _continuous_tasks.get(room_id)
                                        if _pub_st is not None:
                                            _pub_ev = _pub_st.get('scan_done_event')
                                    if _pub_ev is not None:
                                        try:
                                            _pub_ev.set()
                                        except Exception:
                                            _log.debug("scan_done_event.set 失败", exc_info=True)
                                    _log.info(
                                        "持续分析边界精修结果入消费通知: room_id=%s, %d 回合",
                                        room_id,
                                        len(_rounds),
                                    )

                                def _do_boundary_refine():
                                    _cfg = load_config()
                                    _ffmpeg = (
                                        _cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
                                    )

                                    def _run_with_onnx_resource(fn, *args, **kwargs):
                                        """Serialize one bounded refine step only."""
                                        with (_ffmpeg_capture_semaphore,
                                              _analysis_thread_semaphore):
                                            return fn(*args, **kwargs)

                                    # 收尾阶段判定：录制已停止 / 收尾进行中时文件不再增长，
                                    # 后视窗口结构性不足的候选必须走 finalize 审计（以文件尾
                                    # 为边界直接定稿），否则会永久滞留待审计队列使收尾卡死。
                                    _finalize_now = bool(
                                        task_state.get('finalizing')
                                        or task_state.get('finalize_pending')
                                        or task_state.get('stop_requested')
                                        or str(task_state.get('finalization_state') or '')
                                        == 'finalizing'
                                    )
                                    if _profile == 'broadcast':
                                        from lsc.analyzer.frame_provider import FrameProvider
                                        from lsc.analyzer.valorant_broadcast import (
                                            audit_broadcast_rounds_with_outcomes,
                                        )
                                        from lsc.analyzer.valorant_frame_classifier import (
                                            ValorantFrameClassifier,
                                        )
                                        from lsc.analyzer.valorant_ocr_rounds import (
                                            refine_valorant_round_boundaries,
                                        )
                                        _frame_provider = _rs_state.get('broadcast_frame_provider')
                                        if not isinstance(_frame_provider, FrameProvider):
                                            _frame_provider = FrameProvider(max_frames=512)
                                            _rs_state['broadcast_frame_provider'] = _frame_provider
                                        _pending = list(_rs_state.get('broadcast_pending_rounds') or [])
                                        if not _pending:
                                            return []
                                        _pending.sort(key=lambda x: float(x.get('start', 0.0)))
                                        # 一个批次推进**多个有界微步骤**：吞吐 = 步数 x 步长 x quota。
                                        # 旧口径三项全是 1 / 18s / 1，而一条弱出点候选的窗口
                                        # ≈ 60s 回看 + 90s 后视 = 150s（9 步），每个扫描周期只推
                                        # 进一步 => 单条候选要 10-19 分钟才定稿，回合约 2 分钟一个，
                                        # 容量只有需求 1/5-1/8（现场表现：列表长期停在待审计）。
                                        # 放宽的只有「批次内推进量」：单步媒体仍 18/30s、步数硬上限 3、
                                        # 批次墙钟 40s，慢机上实测步耗时 EMA 会自动退回 1 步（= 旧行为）。
                                        produced_audited: list[dict[str, Any]] = []
                                        _batch_live_dur = max(
                                            float(_dur or 0.0),
                                            float(task_state.get('current_dur') or 0.0),
                                            float(task_state.get('recorded_duration') or 0.0),
                                        )
                                        # 滞后未知（连录制时长都读不到）时传 None：吞吐放量必须有明确证据
                                        _batch_backlog = (
                                            max(0.0, _batch_live_dur - float(_dur or 0.0))
                                            if _batch_live_dur > 0.0
                                            else None
                                        )
                                        _audit_media_step = _audit_step_media_sec(_batch_backlog)
                                        max_audit_quota = _audit_batch_quota(
                                            _batch_backlog,
                                            pending_count=len(_pending),
                                            ready_count=_count_broadcast_ready_candidates(
                                                _pending, _batch_live_dur,
                                            ),
                                        )
                                        _batch_quota_configured = int(max_audit_quota)
                                        _batch_started_mono = time.monotonic()
                                        _batch_deadline = _batch_started_mono + float(_BCAST_REFINE_BATCH_MAX_SEC)
                                        _batch_steps = 0
                                        _batch_finalized = 0
                                        _batch_stop_reason = ''

                                        while max_audit_quota > 0 and _pending:
                                            # 批次内不再放下一步的两道闸：墙钟死线 + 实测步耗时预估。
                                            # 放在循环开头（选候选之前），避免白做一轮 ready/probe 扫描。
                                            if _batch_steps > 0:
                                                _batch_elapsed = time.monotonic() - _batch_started_mono
                                                if time.monotonic() >= _batch_deadline:
                                                    _batch_stop_reason = 'deadline'
                                                    break
                                                if not _audit_batch_has_budget(
                                                    elapsed_sec=_batch_elapsed,
                                                    steps_done=_batch_steps,
                                                    step_est_sec=_audit_step_estimate(task_state),
                                                ):
                                                    _batch_stop_reason = 'budget'
                                                    break
                                            _cand = None
                                            _cand_idx = -1
                                            ready_indices: list[int] = []
                                            probe_indices: list[int] = []
                                            for idx, c in enumerate(_pending):
                                                c_end = float(c.get('end', 0.0))
                                                has_strong = c.get('result_ts') is not None or str(c.get('end_by', '')).lower() in ('buy_phase', 'next_prep')
                                                needed = 25.0 if has_strong else 40.0
                                                last_dur = float(c.get('_last_audit_dur') or 0.0)
                                                if c.get('_audit_continue_ready'):
                                                    ready_indices.append(idx)
                                                elif (_dur >= c_end + needed
                                                      or (_finalize_now and _dur <= c_end)):
                                                    # 常规后视窗口已够；或收尾且候选终点已到/超出
                                                    # 文件末尾 —— 后者必须强制尝试一次终态审计
                                                    # （finalize=True），否则该候选的
                                                    # `_last_audit_dur` 被钉到文件时长后
                                                    # ready/probe 判定永不再满足，永久滞留。
                                                    ready_indices.append(idx)
                                                elif ((last_dur <= 0.0
                                                       and _dur >= c_end + 10.0)
                                                      or (last_dur > 0.0
                                                          and _dur >= last_dur + 12.0)):
                                                    probe_indices.append(idx)
                                            target_list = ready_indices if ready_indices else probe_indices
                                            if not target_list:
                                                break
                                            _cand_idx = target_list[0]
                                            _cand = _pending[_cand_idx]
                                            # 1. 视觉出点审计（函数内部先执行入点门禁；门禁可能把起点后移到真实 combat）
                                            clf = _rs_state.get('broadcast_classifier')
                                            if not isinstance(clf, ValorantFrameClassifier):
                                                clf = ValorantFrameClassifier(profile='broadcast')
                                                _rs_state['broadcast_classifier'] = clf
                                            audit_cache = _rs_state.setdefault('broadcast_audit_cache', {})
                                            _audit_outcome_sink: list[Any] = []
                                            _step_t0 = time.monotonic()
                                            try:
                                                audit_outcomes = _run_with_onnx_resource(
                                                    audit_broadcast_rounds_with_outcomes,
                                                    [_cand],
                                                    _vp,
                                                    ffmpeg_path=_ffmpeg,
                                                    cancel_check=_refine_cancel_check,
                                                    classifier=clf,
                                                    available_end=_dur,
                                                    audit_cache=audit_cache,
                                                    finalize=_finalize_now,
                                                    lookahead_sec=45.0,
                                                    frame_provider=_frame_provider,
                                                    # 步长随滞后自适应（低滞后 30s / 滞后 18s）；
                                                    # 审计内部把样本按窗口累计，判据不变。
                                                    max_media_step_sec=_audit_media_step,
                                                    outcome_sink=_audit_outcome_sink,
                                                )
                                            except FFmpegCancelled:
                                                # 超预算/被抢占时 cancel_check 会在审计内部抛
                                                # FFmpegCancelled。已定稿的拒绝结论必须照常交付
                                                # （契约：审计结果永不丢失），否则该候选每轮重扫
                                                # 一遍、永远停留在 pending，前端长期展示未审计的
                                                # 粗边界切片（实测 12 次超预算、0 条交付）。
                                                _deliver_audit_outcomes_on_cancel(
                                                    _audit_outcome_sink,
                                                    _pending,
                                                    _cand_idx,
                                                    produced_audited,
                                                    task_state,
                                                    current_duration=_dur,
                                                    broadcast=bridge.queue_broadcast,
                                                )
                                                _rs_state['broadcast_pending_rounds'] = _pending
                                                task_state['audit_queue_depth'] = len(_pending)
                                                return produced_audited
                                            finally:
                                                # 实测步耗时进 EMA：本批次是否还放得下一步据此决定
                                                # （慢机上一批自动退回 1 步，不会久占 ONNX/DirectML）。
                                                _audit_step_estimate_update(
                                                    task_state,
                                                    time.monotonic() - _step_t0,
                                                )
                                            _batch_steps += 1
                                            # 2. 终态后执行物理密扫：只有 start gate 已经落在真实
                                            #    粗入点后，10fps 入点密扫产生的 start_delta/confidence
                                            #    才与最终 start 一致，不再出现“先密扫旧起点、门禁再移动、
                                            #    又把 start_delta 清空”的契约断裂。
                                            if audit_outcomes:
                                                from lsc.analyzer.valorant_broadcast import (
                                                    BroadcastAuditOutcome,
                                                    BroadcastAuditStatus,  # noqa: F401  (cast 目标类型)
                                                )
                                                _refined_outcomes: list[Any] = []
                                                for _outcome in audit_outcomes:
                                                    _status = str(getattr(_outcome, 'status', '') or '').lower()
                                                    _cand_out = getattr(_outcome, 'candidate', None)
                                                    if _status in {'accepted', 'manual_review'} and isinstance(_cand_out, dict):
                                                        _refined_list = _run_with_onnx_resource(
                                                            refine_valorant_round_boundaries,
                                                            [dict(_cand_out)],
                                                            _vp,
                                                            _ffmpeg,
                                                            cancel_check=_refine_cancel_check,
                                                            source_profile='broadcast',
                                                            frame_provider=_frame_provider,
                                                        )
                                                        if _refined_list:
                                                            _cand_out = _refined_list[0]
                                                        _refined_outcomes.append(BroadcastAuditOutcome(
                                                            # 外层 if 已判定 _status ∈ {accepted, manual_review}，
                                                            # cast 只是把该不变量告诉类型系统。
                                                            status=cast(
                                                                "BroadcastAuditStatus", _status
                                                            ),
                                                            candidate=_cand_out,
                                                            reason=str(getattr(_outcome, 'reason', '') or ''),
                                                            retry_after_duration=getattr(_outcome, 'retry_after_duration', None),
                                                        ))
                                                    else:
                                                        _refined_outcomes.append(_outcome)
                                                audit_outcomes = _refined_outcomes
                                            # 单个候选经超长分裂可能一次返回多个 outcome：
                                            # 批量消费（首个终态弹出槽位，其余 accepted 入列，
                                            # 非终态子候选以自身 start 重新入 pending 续扫）。
                                            if audit_outcomes and _consume_broadcast_audit_outcome_batch(
                                                _pending,
                                                _cand_idx,
                                                audit_outcomes,
                                                produced_audited,
                                                task_state,
                                                current_duration=_dur,
                                                broadcast=bridge.queue_broadcast,
                                            ):
                                                max_audit_quota -= 1
                                                _batch_finalized += 1
                                                continue
                                            if not audit_outcomes:
                                                _cand['_last_audit_dur'] = _dur
                                            # 非终态（pending_lookahead 续扫 / 后视窗口未写满 / 刚提交
                                            # 一次回扫申请）：只要批次还有预算，就在**本批次内**继续
                                            # 推进同一条候选，不再立刻 break —— 旧口径让一条 150s
                                            # 窗口的候选每个扫描周期只走一步（9 个周期 = 10-19 分钟），
                                            # 正是审计容量不足的主因。终止性由步数硬上限
                                            # (_BCAST_REFINE_MAX_STEPS) + 墙钟死线双保险保证。
                                            continue
                                        if not _pending:
                                            _batch_stop_reason = _batch_stop_reason or 'queue_empty'
                                        elif max_audit_quota <= 0:
                                            _batch_stop_reason = _batch_stop_reason or 'quota'
                                        elif _batch_steps == 0:
                                            _batch_stop_reason = _batch_stop_reason or 'no_ready'
                                        _rs_state['broadcast_pending_rounds'] = _pending
                                        task_state['audit_queue_depth'] = len(_pending)
                                        task_state['audit_batch_steps'] = int(_batch_steps)
                                        task_state['audit_batch_finalized'] = int(_batch_finalized)
                                        task_state['audit_batch_quota'] = int(_batch_quota_configured)
                                        task_state['audit_batch_elapsed_sec'] = round(
                                            time.monotonic() - _batch_started_mono, 3,
                                        )
                                        task_state['audit_media_step_sec'] = float(_audit_media_step)
                                        # 只在「有值得观察的东西」时打点（多步/有定稿/被预算或死线截断），
                                        # 否则每个扫描周期一条 INFO 会把日志刷爆；计数仍写进 task_state。
                                        _batch_notable = (
                                            _batch_steps > 1
                                            or _batch_finalized > 0
                                            or _batch_stop_reason in {'budget', 'deadline'}
                                        )
                                        if _batch_notable:
                                            _log.info(
                                                "后台审计批次: room_id=%s, steps=%d, finalized=%d, "
                                                "quota=%d, step_media=%.0fs, elapsed=%.1fs, "
                                                "stop=%s, backlog=%.1fs, queue=%d, step_ema=%.1fs",
                                                room_id,
                                                _batch_steps,
                                                _batch_finalized,
                                                _batch_quota_configured,
                                                float(_audit_media_step),
                                                task_state['audit_batch_elapsed_sec'],
                                                _batch_stop_reason,
                                                # 滞后未知（None）时打 -1：日志格式化不得抛异常
                                                (
                                                    float(_batch_backlog)
                                                    if _batch_backlog is not None
                                                    else -1.0
                                                ),
                                                len(_pending),
                                                _audit_step_estimate(task_state),
                                            )
                                        return produced_audited
                                    from lsc.analyzer.valorant_ocr_rounds import (
                                        refine_valorant_round_boundaries,
                                    )
                                    _pov_refined: list[Any] = []
                                    for _candidate in _rounds:
                                        _pov_refined.extend(
                                            _run_with_onnx_resource(
                                                refine_valorant_round_boundaries,
                                                [_candidate],
                                                _vp,
                                                _ffmpeg,
                                                cancel_check=_refine_cancel_check,
                                                source_profile=_profile,
                                            ) or []
                                        )
                                    for _candidate in _pov_refined:
                                        _enqueue_refine_result(
                                            task_state,
                                            _candidate,
                                            outcome='accepted',
                                        )
                                    return _pov_refined
                                try:
                                    async with _refine_semaphore:
                                        with _analysis_jobs_lock:
                                            st = _continuous_tasks.get(room_id)
                                            if (
                                                not st
                                                or st.get('cancelled')
                                                or st.get('scan_abort')
                                                or st.get('refine_abort')
                                            ):
                                                if st is not None:
                                                    st['refine_pending'] = False
                                                    st['refine_requested_at'] = 0.0
                                                    st['refine_fairness_active'] = False
                                                return
                                            st['refine_pending'] = False
                                            st['refine_running'] = True
                                            st['refine_started_at'] = time.time()
                                            st['refine_abort'] = False
                                        try:
                                            # 一个后台任务执行一个有界批次（多个微步骤）：单步媒体
                                            # 18/30s、步数硬上限 3、批次墙钟 40s，且只有在上一步实测
                                            # 耗时 EMA 表明「还放得下」时才继续下一步 —— 慢机上自动退化
                                            # 回「1 步」，不会出现旧实现那种「20s 死线前抢跑下一步、
                                            # 内部 FFmpeg/OCR 又不可硬中断 ⇒ 持锁数分钟」的形态。
                                            # 未完成的 _audit_continue_ready 候选由下个粗扫间隙续跑。
                                            refined = []

                                            def _run_refine_guarded():
                                                return _do_boundary_refine()

                                            _refine_fut = loop.run_in_executor(
                                                _ai_executor, _run_refine_guarded,
                                            )
                                            try:
                                                _step_refined = await asyncio.wait_for(
                                                    asyncio.shield(_refine_fut),
                                                    # 批次预算 + 一步的余量：批次自身的边界由步数上限与
                                                    # 步耗时 EMA 控制，这里只是「整批彻底卡住」的兜底死线。
                                                    timeout=(
                                                        _BCAST_REFINE_BATCH_MAX_SEC
                                                        + _BCAST_REFINE_STEP_MAX_SEC
                                                    ),
                                                )
                                            except TimeoutError:
                                                with _analysis_jobs_lock:
                                                    timeout_state = _continuous_tasks.get(room_id)
                                                    if timeout_state is not None:
                                                        timeout_state['refine_abort'] = True
                                                _log.warning(
                                                    "边界审计批次超过预算，中止并归还分析槽: room_id=%s, timeout=%.0fs",
                                                    room_id,
                                                    _BCAST_REFINE_BATCH_MAX_SEC + _BCAST_REFINE_STEP_MAX_SEC,
                                                )
                                                try:
                                                    await asyncio.wait_for(
                                                        asyncio.shield(_refine_fut),
                                                        timeout=_SCAN_ABORT_HARD_SEC,
                                                    )
                                                except TimeoutError:
                                                    # Future 仍在 executor 中结束时必须取走
                                                    # exception，否则 asyncio 会额外报
                                                    # "Future exception was never retrieved"。
                                                    _refine_fut.add_done_callback(
                                                        lambda done: done.exception()
                                                        if not done.cancelled()
                                                        else None
                                                    )
                                                    _log.error(
                                                        "边界审计中止后仍未退出: room_id=%s",
                                                        room_id,
                                                    )
                                                raise
                                            if _step_refined:
                                                refined.extend(_step_refined)
                                        finally:
                                            with _analysis_jobs_lock:
                                                st2 = _continuous_tasks.get(room_id)
                                                if st2 is not None:
                                                    st2['refine_running'] = False
                                                    st2['refine_requested_at'] = 0.0
                                                    st2['refine_fairness_active'] = False
                                except Exception as refine_exc:
                                    # 每个 accepted/manual_review 候选在审计函数返回
                                    # outcome 时已经写入可靠队列；异常只影响尚未完成的
                                    # 候选，不能以 executor 异常覆盖/清空已入队结果。
                                    _log.warning(
                                        "边界审计中止，保留已入队结果并等待主循环消费: room_id=%s, queued=%d, err=%r",
                                        room_id,
                                        len(_peek_refine_results(task_state)),
                                        refine_exc,
                                    )
                                    _publish_refine_results([])
                                    return
                                with _analysis_jobs_lock:
                                    st = _continuous_tasks.get(room_id)
                                    if (
                                        not refined
                                        or not st
                                        or st.get('cancelled')
                                        or st.get('scan_abort')
                                    ):
                                        # refine_abort（粗扫抢占）只应中止未完成部分；
                                        # 已定稿回合仍须发布，避免抢占路径吞掉审计结果。
                                        if refined:
                                            _publish_refine_results(refined)
                                        return
                                _publish_refine_results(refined)
                            # 精修任务已经排队后，下一轮粗扫 kick 时通过 refine_abort
                            # 抢占它；扫描间隙内（粗扫完成后到下一 kick 之间）
                            # 审计正常推进，两路不再互相等待。
                            task_state['refine_pending'] = True
                            task_state['refine_requested_at'] = time.time()
                            task_state['coarse_windows_since_refine'] = 0
                            task_state['refine_fairness_active'] = _refine_fairness_due
                            # 扫描已完成：开放审计入口（扫描期间 refine_abort 保持 True）
                            task_state['refine_abort'] = False
                            _refine_task = asyncio.create_task(
                                _boundary_refine_bg(),
                                name=f"boundary-refine-{room_id[:8]}",
                            )
                            task_state['refine_task'] = _refine_task
                        elif _need_refine and not _allow_background_refine:
                            _log.info(
                                "持续分析滞后追赶期间暂缓边界审计: room_id=%s, backlog=%.1fs",
                                room_id,
                                _lag_now,
                            )
                        elif _need_refine and _refine_active:
                            # 审计在跑却被允许（lag 未超限、有 ready 候选）时不该出现"长期无进展"。
                            # 任务停在 semaphore/await 上会既没有微步骤超时日志、也没有结论交付，
                            # 表现为候选永久停在 pending（现场：21 分钟内 0 帧推理、0 交付）。
                            # 这里给一条节流告警，避免再次无迹可查。
                            _stall_anchor = float(
                                task_state.get('refine_requested_at')
                                or task_state.get('refine_started_at')
                                or 0.0
                            )
                            _stall_age = (
                                time.time() - _stall_anchor if _stall_anchor > 0.0 else 0.0
                            )
                            _last_stall_log = float(
                                task_state.get('_audit_stall_logged_at') or 0.0
                            )
                            if _stall_age >= 60.0 and time.time() - _last_stall_log >= 60.0:
                                task_state['_audit_stall_logged_at'] = time.time()
                                _log.warning(
                                    "边界审计任务 %.0fs 未推进（疑似卡死）: room_id=%s, "
                                    "pending=%d, running=%s, abort=%s, queue=%d",
                                    _stall_age,
                                    room_id,
                                    _bcast_pending_cnt,
                                    bool(task_state.get('refine_running')),
                                    bool(task_state.get('refine_abort')),
                                    int(task_state.get('refine_result_queue_depth') or 0),
                                )
                except Exception as exc:
                    # TimeoutError 的 str() 常为空，必须用 repr + exc_info；
                    # 但"换段/切换文件后读不到有效帧"（_ScanWindowRetryError）是**预期内**
                    # 的可重试状态，打完整 traceback 只会把真正的异常淹掉（2026-09-11 实测）。
                    _log.warning(
                        "持续分析 Worker 异常: room_id=%s, err=%r, timeout=%ss",
                        room_id,
                        exc,
                        scan_timeout,
                        exc_info=not isinstance(exc, _ScanWindowRetryError),
                    )
                    scan_result_container['result'] = []
                    scan_result_container['error'] = repr(exc)
                    scan_result_container['scan_succeeded'] = False
                    scan_result_container['video_path'] = video_path
                    scan_result_container['recording_id'] = scan_recording_id
                    scan_result_container['current_dur'] = (
                        float(scan_range[1])
                        if game == 'valorant' and mode == 'valorant_round'
                        else current_dur
                    )
                    scan_result_container['scan_range'] = (
                        float(scan_range[0]), float(scan_range[1])
                    )
                    # 写入 completed_at，让主循环能消费失败并触发收尾重试
                    scan_result_container['completed_at'] = time.time()
                    scan_result_container['boundary_refine_pass'] = False
                finally:
                    task_state['scan_running'] = False
                    task_state['scan_abort'] = False
                    done_ev = task_state.get('scan_done_event')
                    if done_ev is not None:
                        try:
                            done_ev.set()
                        except Exception:
                            _log.debug("scan_done_event.set 失败", exc_info=True)
        except asyncio.CancelledError:
            # 停止持续分析时的正常取消路径；记录以便排查「分析突然停止」
            _log.debug("持续分析 Worker 被取消: room_id=%s", room_id)
        except Exception as exc:
            _log.error(f"持续分析 Worker 异常退出: room_id={room_id}, {exc}", exc_info=True)
            # 与单次扫描失败一致：写入失败结果并唤醒主循环。否则 scan_requested
            # 无人消费，主循环会一直「扫描中」空转；主循环随后检测到 worker 退出并重建。
            try:
                _st = _continuous_tasks.get(room_id, {})
                scan_result_container['result'] = []
                scan_result_container['error'] = repr(exc)
                scan_result_container['scan_succeeded'] = False
                scan_result_container['video_path'] = str(_st.get('video_path') or '')
                scan_result_container['recording_id'] = str(_st.get('recording_id') or '')
                scan_result_container['current_dur'] = float(_st.get('current_dur') or 0.0)
                scan_result_container['scan_range'] = tuple(
                    _st.get('scan_range') or (0.0, 0.0)
                )
                scan_result_container['completed_at'] = time.time()
                _done_ev = _st.get('scan_done_event')
                if _done_ev is not None:
                    _done_ev.set()
            except Exception:
                _log.debug("持续分析 Worker 失败上报异常", exc_info=True)
    async def _continuous_analysis_loop(
        main_room_id: str,
        target_room_ids: list[str],
        interval: int,
        threshold: float,
        mode: str = 'scene', game: str = 'valorant',
        valorant_profile: str | None = None,
        resume_job: FinalizationJob | None = None,
    ) -> None:
        """持续分析后台循环（生产者-消费者模式）。
        Worker (_continuous_valorant_worker) 在后台独立执行 OCR/音频分析。
        主循环每 interval 秒：
          1. 更新任务状态 (video_path/dur/refine_with_ocr/scan_range)
          2. Kick worker (scan_requested=True)
          3. 消费上一轮结果（如果已被 worker 写入 scan_result_container）
          4. 导出 + 广播
        关键改进：主循环不再被 detect_valorant_rounds 阻塞。
        """
        room_id = main_room_id
        last_analyzed = 0.0
        last_consumed_at = 0.0
        all_highlights: list[dict[str, Any]] = []
        # 收尾分析状态：实时阶段不可信时使用 fresh full rescan，可靠时才续扫尾部
        _finalize_pending = False        # 是否有待完成的收尾扫描
        _finalize_started = False        # 收尾扫描是否已启动
        _finalize_failures = 0           # 收尾失败次数（超时/异常），用于重试与加长超时
        _finalize_max_attempts = 3
        _recording_was_active = False    # 录制是否曾经处于活跃状态
        _recording_stop_ticks = 0        # 录制停止后经过的 tick 数（延迟确认防抖）
        _last_recording_wallclock = 0.0  # 录制中最后一次墙钟时长（停录后钳制 probe）
        video_path = ''
        current_dur = 0.0
        # 文件替换检测：重连会创建新录制文件，需重置分析游标避免反向区间
        _last_video_path = ''            # 上一轮的文件路径
        _file_switch_cooldown = 0        # 文件切换后的冷却 tick 数（抑制误判录制停止）
        _skip_sleep_ticks = 0            # 连续跳过 sleep 的 tick 数（防御忙循环）
        loop = asyncio.get_running_loop()
        _valorant_incremental_rounds = mode == "valorant_round" and game == "valorant"
        _finalization_job: FinalizationJob | None = resume_job
        if resume_job is not None:
            # 恢复任务统一重新 fresh 扫描，实时 FSM 游标不作为收尾正确性的依据。
            _finalize_pending = True
            _recording_was_active = True
        # Worker 共享状态
        scan_result: dict[str, Any] = {
            'result': [],
            'video_path': '',
            'recording_id': '',
            'current_dur': 0.0,
            'scan_range': (0.0, 0.0),
            'completed_at': 0.0,
            'scan_succeeded': False,
        }
        scan_done_event = asyncio.Event()
        def _get_recording_file_info():
            room = manager.get_room(room_id)
            if room is None or not room.record_output_path:
                return None, 0.0
            path = room.record_output_path
            if os.path.isfile(path):
                dur = _get_video_duration(path)
                if dur > 0:
                    return path, dur
            base, ext = os.path.splitext(path)
            for candidate in (path + '.tmp', base + '.tmp', path + '.tmp' + ext):
                if os.path.isfile(candidate):
                    dur = _get_video_duration(candidate)
                    if dur > 0:
                        return candidate, dur
            return None, 0.0
        def _ensure_finalization_plan(
            state: dict[str, Any],
            final_duration: float,
        ) -> None:
            """Freeze the finalization decision before the first finalize scan."""
            nonlocal _finalization_job
            if state.get('finalization_plan_ready'):
                return
            room = manager.get_room(room_id)
            source_path = str(video_path or state.get('video_path') or '')
            recording_id = str(
                getattr(room, 'recording_id', '') if room is not None else state.get('recording_id', '')
            )
            target_duration = max(0.0, float(final_duration or 0.0))
            job_id = f"finalize-{room_id}-{int(time.time() * 1000)}"
            _finalization_job = FinalizationJob.create(
                job_id=job_id,
                room_id=room_id,
                recording_id=recording_id,
                source_path=source_path,
                final_duration=target_duration,
                valorant_profile=str(state.get('valorant_profile') or 'pov'),
            )
            _cur_pending = (state.get('ocr_runtime_state') or {}).get('broadcast_pending_rounds') or []
            if _cur_pending:
                _finalization_job.update_pending_candidates(_cur_pending)
            for item in state.get('refine_result_queue') or []:
                if not isinstance(item, dict):
                    continue
                candidate = item.get('candidate')
                if isinstance(candidate, dict):
                    _finalization_job.enqueue_refine_result(
                        candidate,
                        str(item.get('delivery_key') or ''),
                        outcome=str(item.get('outcome') or 'accepted'),
                    )
            _finalization_job.accepted_candidates = [
                dict(item)
                for item in (state.get('accepted_candidates') or [])
                if isinstance(item, dict)
            ]
            _finalization_job.rejected_candidates = [
                dict(item)
                for item in (state.get('rejected_candidates') or [])
                if isinstance(item, dict)
            ]
            requires_full = finalization_requires_full_rescan(
                final_duration=target_duration,
                last_analyzed=last_analyzed,
                coverage_ranges=(
                    (item[0], item[1])
                    for item in _continuous_coverage_snapshot(state)
                ),
            )
            state['finalization_plan_ready'] = True
            state['finalization_full_rescan'] = requires_full
            state['finalization_job_id'] = job_id
            state['finalization_job'] = _finalization_job.to_dict()
            if source_path:
                save_finalization_job(source_path, state['finalization_job'])
            _log.info(
                "持续分析收尾计划: room_id=%s, job=%s, full_rescan=%s, duration=%.1fs, last_analyzed=%.1fs",
                room_id,
                job_id,
                requires_full,
                target_duration,
                last_analyzed,
            )
        # 初始化任务状态
        with _analysis_jobs_lock:
            if room_id not in _continuous_tasks:
                _continuous_tasks[room_id] = {}
            # 新录制 epoch 隔离：上一会话的 listed_clips/键位登记若带进新录制，
            # 旧切片会混入权威快照与剪映草稿（recording_id 变化即新 epoch）。
            _prev_task_state = _continuous_tasks[room_id]
            _epoch_room = manager.get_room(room_id)
            _epoch_changed = _continuous_epoch_changed(
                _prev_task_state, _epoch_room,
                resume=resume_job is not None,
            )
            if _epoch_changed:
                _reset_epoch_scoped_clip_state(room_id, _prev_task_state)
                # 新录制 epoch：上一会话的终态权威快照必须一起清掉，
                # 否则旧回合会被当成"当前 epoch 权威集合"放行（C1 的清理口）。
                _clear_authority_snapshot(room_id)
            _continuous_tasks[room_id].update({
                'cancelled': False,
                'scan_requested': False,
                'scan_running': False,
                'refine_pending': False,
                'refine_running': False,
                'refine_fairness_active': False,
                'refine_task': None,
                'scan_done_event': scan_done_event,
                'room_id': room_id,
                'video_path': '',
                'recording_id': (
                    resume_job.recording_id
                    if resume_job is not None
                    else str(getattr(_epoch_room, 'recording_id', '') or '')
                ),
                # 新 epoch 清空旧会话切片快照；同 epoch 重启分析保留已入列切片
                'listed_clips': (
                    dict(_prev_task_state.get('listed_clips') or {})
                    if not _epoch_changed else {}
                ),
                # 精修结果独立于 scan_result_container，支持审计批超时、
                # refine_abort 或抽帧异常后的至少一次交付。
                'refine_result_queue': _resume_refine_result_queue(resume_job),
                'refine_delivered_keys': {},
                'refine_result_queue_depth': (
                    len(_resume_refine_result_queue(resume_job))
                    if resume_job is not None else 0
                ),
                'audit_terminal_total': (
                    len(_resume_refine_result_queue(resume_job))
                    if resume_job is not None else 0
                ),
                'audit_accepted_count': (
                    sum(
                        1 for item in _resume_refine_result_queue(resume_job)
                        if isinstance(item, dict)
                        and str(item.get('outcome') or 'accepted') == 'accepted'
                    )
                    if resume_job is not None else 0
                ),
                'audit_manual_review_count': (
                    sum(
                        1 for item in _resume_refine_result_queue(resume_job)
                        if isinstance(item, dict)
                        and str(item.get('outcome') or '') == 'manual_review'
                    )
                    if resume_job is not None else 0
                ),
                'audit_delivered_total': 0,
                'audit_delivery_gap': (
                    sum(
                        1 for item in _resume_refine_result_queue(resume_job)
                        if isinstance(item, dict)
                        and str(item.get('outcome') or 'accepted') == 'accepted'
                    )
                    if resume_job is not None else 0
                ),
                'accepted_candidates': (
                    [dict(item) for item in resume_job.accepted_candidates if isinstance(item, dict)]
                    if resume_job is not None else []
                ),
                'rejected_candidates': (
                    [dict(item) for item in resume_job.rejected_candidates if isinstance(item, dict)]
                    if resume_job is not None else []
                ),
                'rejected_round_keys': (
                    {
                        _valorant_round_key(item): {
                            'start': item.get('start'),
                            'end': item.get('end'),
                            'reason': item.get('broadcast_start_gate')
                            or item.get('broadcast_audit')
                            or 'rejected',
                            'recorded_at': time.time(),
                        }
                        for item in resume_job.rejected_candidates
                        if isinstance(item, dict)
                    }
                    if resume_job is not None else {}
                ),
                'current_dur': 0.0,
                'refine_with_ocr': False,
                'scan_range': (0.0, 0.0),
                'scan_timeout': 120,
                'full_rescan': True,
                'last_analyzed': 0.0,
                'highlights': [],
                'result_ready': False,
                'shadow_mode': _valorant_vision_shadow_enabled() and _valorant_incremental_rounds,
                'shadow_rounds_detected': 0,
                'shadow_listable_rounds': 0,
                'shadow_vision_confirmed': 0,
                # 纯 OCR 检测器跨窗口状态（FSM/锚点/计时器外推）
                'ocr_runtime_state': (
                    {'broadcast_pending_rounds': [dict(item) for item in resume_job.pending_candidates if isinstance(item, dict)]}
                    if resume_job is not None and resume_job.pending_candidates
                    else {}
                ),
                # 来源策略由 start_continuous_analysis 解析后传入；不得写死为
                # valorant，否则官方赛事无法启用 replay/暂停安全审计。
                'valorant_profile': str(valorant_profile or 'pov'),
                # S1: worker 崩溃重建计数（达到上限则终止任务，防止无限重建循环）
                'worker_restarts': 0,
                # Successful scan ledger. A single last_analyzed cursor is not
                # enough to prove finalization coverage after a timeout or file
                # switch.
                'coverage_ranges': (
                    [list(item) for item in resume_job.coverage_ranges]
                    if resume_job is not None else []
                ),
                'coverage_complete': bool(
                    resume_job is not None and resume_job.is_fully_covered()
                ),
                # 实际扫描周期用于追赶预算；不能用 Valorant 的 5s 轮询间隔替代。
                'scan_cycle_sec': float(max(5, interval)),
                'last_scan_started_mono': 0.0,
                'last_scan_wall_sec': 0.0,
                'scan_throughput_history': [],
                'net_coverage_throughput_history': [],
                'analysis_backlog_sec': 0.0,
                'realtime_fast_mode': False,
                'retry_scan_range': None,
                'retry_scan_depth': 0,
                'finalization_job_id': resume_job.job_id if resume_job is not None else None,
                'finalization_job': resume_job.to_dict() if resume_job is not None else None,
                'finalization_full_rescan': resume_job is not None,
                'finalization_full_rescan_started': False,
                'finalization_scan_cursor': 0.0,
                'finalize_boundary_pass': False,
                'finalization_plan_ready': resume_job is not None,
                'finalizing': resume_job is not None,
                'stop_requested': resume_job is not None,
            })
        # 启动后台 Worker（崩溃后由主循环检测并重建）
        def _spawn_worker():
            _w = asyncio.create_task(
                _continuous_valorant_worker(
                    room_id, mode, game, threshold,
                    _continuous_tasks, _analysis_semaphore,
                    _analysis_thread_semaphore, _bridge_executor,
                    scan_result,
                ),
                name=f"continuous-worker-{room_id[:8]}",
            )
            with _analysis_jobs_lock:
                if room_id in _continuous_tasks:
                    _continuous_tasks[room_id]['worker_task'] = _w
            return _w
        _worker_task = _spawn_worker()
        _log.info(
            "持续分析启动: room_id=%s, mode=%s, game=%s, profile=%s, interval=%ds, 增量回合窗口=%s",
            room_id, mode, game, valorant_profile or 'pov', interval,
            _valorant_incremental_rounds,
        )
        _scan_counter = 0  # tick 计数器，用于状态机与局部 OCR 预算
        try:
            while True:
                with _analysis_jobs_lock:
                    if _continuous_tasks.get(room_id, {}).get('cancelled'):
                        break
                # 质量优先模式下压力归一化为 normal，分析不再被掐停/拉长间隔
                pressure = _analysis_pressure()
                interval_base = 5 if _valorant_incremental_rounds else max(interval, 20)
                # 获取超时状态用于智能恢复
                with _analysis_jobs_lock:
                    state = _continuous_tasks.get(room_id)
                _consecutive_timeouts = int(state.get('consecutive_scan_timeouts', 0) or 0) if state else 0
                _ocr_degraded = int(state.get('ocr_degraded_remaining', 0) or 0) if state else 0
                effective_interval, skip_for_pressure = _continuous_effective_interval(
                    interval_base, last_analyzed, _valorant_incremental_rounds, pressure,
                    consecutive_timeouts=_consecutive_timeouts,
                    ocr_degraded_remaining=_ocr_degraded,
                )
                if state:
                    state['resource_pressure'] = pressure
                    state['effective_interval'] = effective_interval
                # Fix: 首次 tick 加速；扫描中短轮询；Worker 完成立即唤醒
                _sleep_time = float(effective_interval)
                if last_analyzed <= 0.0:
                    _sleep_time = min(_sleep_time, 10.0)
                with _analysis_jobs_lock:
                    state = _continuous_tasks.get(room_id)
                if state and (state.get('scan_running') or state.get('scan_requested')):
                    _sleep_time = min(_sleep_time, 2.0)
                # 当有足够的新录制媒体待分析时，缩短休眠，迅速追平录制沿（将滞后保持在 ≤30s）
                if _valorant_incremental_rounds and float(current_dur) > float(last_analyzed) + 12.0:
                    _sleep_time = min(_sleep_time, 3.0)
                # 精修结果是独立的可靠队列；不能只看单个 scan_result_container
                # 的时间戳，否则粗扫/精修完成竞态会吞掉其中一方。
                _refine_result_items = _peek_refine_results(state or {})
                _pending_result = bool(
                    float(scan_result.get('completed_at', 0.0) or 0.0) > last_consumed_at
                    or _refine_result_items
                )
                if not _pending_result:
                    try:
                        scan_done_event.clear()
                        # 复查：stop / worker 完成可能在 clear 前已 set event
                        # （同一事件循环内的连续同步区段，set 会被 clear 吞掉），
                        # 避免停止 / 结果消费被无谓延迟一整个 sleep 周期。
                        with _analysis_jobs_lock:
                            _pre_sleep_state = _continuous_tasks.get(room_id)
                        _skip_wait = bool(
                            _pre_sleep_state is None
                            or _pre_sleep_state.get('cancelled')
                            or float(scan_result.get('completed_at', 0.0) or 0.0) > last_consumed_at
                            or _peek_refine_results(_pre_sleep_state or {})
                        )
                        if not _skip_wait:
                            await asyncio.wait_for(scan_done_event.wait(), timeout=_sleep_time)
                            _skip_sleep_ticks = 0
                        else:
                            _skip_sleep_ticks += 1
                            if _skip_sleep_ticks >= _MAX_SKIP_SLEEP_TICKS:
                                # 防御：任何路径组合导致持续跳过 sleep 时强制节流，避免忙循环广播风暴
                                await asyncio.sleep(0.5)
                                _skip_sleep_ticks = 0
                    except asyncio.TimeoutError:
                        _skip_sleep_ticks = 0
                        pass
                    except asyncio.CancelledError:
                        break
                else:
                    # worker 结果未消费时跳过本 tick 的 sleep 等待；限制连续跳过次数
                    # 防止「结果一直不消费」的路径组合（如压力让路）造成忙循环。
                    _skip_sleep_ticks += 1
                    if _skip_sleep_ticks >= _MAX_SKIP_SLEEP_TICKS:
                        await asyncio.sleep(0.5)
                        _skip_sleep_ticks = 0
                with _analysis_jobs_lock:
                    state = _continuous_tasks.get(room_id)
                if not state or state.get('cancelled'):
                    if state:
                        state['status'] = 'stopping'
                        state['analysis_stage'] = '停止中'
                        state['scan_abort'] = True
                        if state.get('scan_running'):
                            try:
                                await asyncio.wait_for(scan_done_event.wait(), timeout=_SCAN_ABORT_GRACE_SEC)
                            except asyncio.TimeoutError:
                                _log.warning("停止等待扫描超时: room_id=%s", room_id)
                    break
                # worker 存活检测：worker 只在 cancelled 时正常退出，其它退出视为崩溃
                # （内部异常已上报 scan_result 后退出，外层未捕获异常也在此兜底）。
                # 崩溃后重建 worker，避免 scan_requested 无人消费导致「扫描中」空转。
                _wt = state.get('worker_task')
                if _wt is not None and _wt.done() and not state.get('cancelled'):
                    _wt_err = _wt.exception()
                    _restarts = int(state.get('worker_restarts', 0) or 0)
                    if _restarts >= _WORKER_MAX_RESTARTS:
                        _log.error(
                            "持续分析 Worker 反复崩溃（%d 次），终止任务: room_id=%s",
                            _restarts, room_id,
                        )
                        with _analysis_jobs_lock:
                            if room_id in _continuous_tasks:
                                _continuous_tasks[room_id]['cancelled'] = True
                                _continuous_tasks[room_id]['analysis_stage'] = '扫描器异常终止'
                                _continuous_tasks[room_id]['last_scan_error'] = (
                                    repr(_wt_err) if _wt_err is not None else 'worker 反复崩溃'
                                )
                        break
                    _log.error(
                        "持续分析 Worker 崩溃，重建 (%d/%d): room_id=%s, err=%r",
                        _restarts + 1, _WORKER_MAX_RESTARTS, room_id,
                        repr(_wt_err) if _wt_err is not None else 'unknown',
                    )
                    with _analysis_jobs_lock:
                        if room_id in _continuous_tasks:
                            _continuous_tasks[room_id]['worker_restarts'] = _restarts + 1
                            _continuous_tasks[room_id]['analysis_stage'] = '扫描器重启中'
                    _worker_task = _spawn_worker()
                video_path, current_dur = await loop.run_in_executor(
                    _probe_executor, _get_recording_file_info,
                )
                # 文件替换检测：重连（如虎牙 URL 过期主动重连）会创建新录制文件。
                # 检测到文件切换时，重置分析游标和录制停止计数器，避免：
                #   1. 误判录制停止触发错误的收尾扫描
                #   2. 收尾扫描产生反向区间（last_analyzed > current_dur）导致失败
                _path_changed = video_path and video_path != _last_video_path
                if _path_changed and _last_video_path:
                    # 区分：是同一录制文件的收尾归档重命名（如 _录制中.mp4 -> _至_....mp4），还是真正的重连新文件
                    _old_base = os.path.basename(_last_video_path)
                    _new_base = os.path.basename(video_path)
                    _is_finalize_rename = False
                    if ("_录制中" in _old_base or "_in_progress" in _old_base) and (
                        "_录制中" not in _new_base and "_in_progress" not in _new_base
                    ) or not os.path.exists(_last_video_path) and os.path.exists(video_path) and current_dur >= last_analyzed:
                        _is_finalize_rename = True
                    if _is_finalize_rename:
                        _log.info(
                            "持续分析检测到录制文件收尾改名（保留分析进度）: room_id=%s, old=%s -> new=%s, 已分析=%.1fs/%.1fs",
                            room_id, _old_base, _new_base, last_analyzed, current_dur,
                        )
                        # 文件只是收尾更名，录制已停止，保留已分析进度并立即触发收尾
                        _recording_stop_ticks = 2
                        _file_switch_cooldown = 0
                        _finalize_pending = True
                        if _finalization_job is not None:
                            # 回写前从权威 state 重建，避免本地旧对象清掉 coverage 账本
                            _finalization_job = _finalization_job_from_state(state) or _finalization_job
                            _finalization_job.source_path = str(video_path)
                            _finalization_job.final_duration = max(
                                _finalization_job.final_duration,
                                float(current_dur or 0.0),
                            )
                            state['finalization_job'] = _finalization_job.to_dict()
                            if save_finalization_job(
                                _finalization_job.source_path,
                                state['finalization_job'],
                            ):
                                archive_finalization_job(_last_video_path)
                    else:
                        _log.info(
                            "持续分析检测到录制文件切换（新开录制）: room_id=%s, old=%s, new=%s, 重置分析游标",
                            room_id, _old_base, _new_base,
                        )
                        last_analyzed = 0.0
                        _recording_stop_ticks = 0
                        _finalize_pending = False
                        _finalize_started = False
                        _finalize_failures = 0
                        _last_recording_wallclock = 0.0
                        _finalization_job = None
                        _file_switch_cooldown = 3  # 冷却 3 个 tick，避免立即再次触发
                        with _analysis_jobs_lock:
                            if room_id in _continuous_tasks:
                                _continuous_tasks[room_id]['full_rescan'] = True
                                _continuous_tasks[room_id]['last_analyzed'] = 0.0
                                # 文件切换必须重置 OCR 跨窗口状态（FSM/锚点/计时器外推）：
                                # 否则旧文件 last_processed_ts 只增不减，会把新文件前 N 秒帧
                                # 全部按"已处理过"过滤，导致重新开录的前几分钟回合静默漏检。
                                _continuous_tasks[room_id]['ocr_runtime_state'] = {}
                                _continuous_tasks[room_id]['coverage_ranges'] = []
                                _continuous_tasks[room_id]['coverage_complete'] = False
                                _continuous_tasks[room_id]['finalization_job_id'] = None
                                _continuous_tasks[room_id]['finalization_job'] = None
                                _continuous_tasks[room_id]['finalization_full_rescan'] = False
                                _continuous_tasks[room_id]['finalization_full_rescan_started'] = False
                                _continuous_tasks[room_id]['finalization_scan_cursor'] = 0.0
                                _continuous_tasks[room_id]['finalize_boundary_pass'] = False
                                _continuous_tasks[room_id]['finalization_plan_ready'] = False
                if video_path:
                    _last_video_path = video_path
                room_obj = manager.get_room(room_id)
                if room_obj is not None:
                    state['recording_id'] = str(
                        getattr(room_obj, 'recording_id', '')
                        or state.get('recording_id')
                        or ''
                    )
                is_still_recording = bool(room_obj and getattr(room_obj, 'is_recording', False))
                # 共享进样模式：上游退出后 recording_active 会变为 False，
                # 此时必须同步视为"录制已停止"，否则持续分析会永久卡在"等待新片段"。
                if is_still_recording:
                    try:
                        from lsc.core.services.ingest_registry import get_shared_ingest_registry
                        _ingest = get_shared_ingest_registry().get(room_id)
                        if _ingest is not None and not getattr(_ingest, "recording_active", False):
                            is_still_recording = False
                            _log.info(
                                "持续分析检测到共享进样录制已停止: room_id=%s, recording_error=%s",
                                room_id,
                                getattr(_ingest, "recording_error", "") or getattr(_ingest, "upstream_error", ""),
                            )
                    except Exception as exc:
                        _log.debug("检查共享进样录制状态失败: room_id=%s, %s", room_id, exc)
                recording_start = float(getattr(room_obj, 'recording_start_mono', 0.0) or 0.0)
                wallclock_dur = (
                    time.monotonic() - recording_start
                    if is_still_recording and recording_start
                    else 0.0
                )
                # 录制中时长校准（双向）：写入中的 MP4 无稳定 moov，ffprobe 时长常取不到，
                # 而 _get_video_duration 的码率估算有两种失效方向：
                #   虚高（自举漂移）→ scan_range 末端 seek 超出文件实际数据 → 抽帧 0 帧失败循环；
                #   虚低（估算被物理校验拒绝后回退旧缓存）→ 窗口 end 被限制、分析追不上
                #   录制 → 滞后持续增长（real 日志：probe 299s vs 墙钟 523s）。
                # 录制中一律以墙钟为准并留写缓冲容差（frag_keyframe 下 15s），两种偏差都不超界。
                if wallclock_dur > 0:
                    _last_recording_wallclock = wallclock_dur
                    recorded_duration = wallclock_dur
                    buffered_wall = max(0.0, wallclock_dur - _RECORDING_WRITE_BUFFER_SEC)
                    if abs(current_dur - buffered_wall) > 15.0:
                        _log.debug(
                            "持续分析时长校准: room_id=%s, probed=%.1fs, wallclock=%.1fs, buffered=%.1fs",
                            room_id, current_dur, wallclock_dur, buffered_wall,
                        )
                    current_dur = buffered_wall
                else:
                    # 停录后：probe/码率缓存可能虚高（现场 1787s → 2226s），钳到最后录制墙钟
                    _clamped = _clamp_post_stop_duration(
                        current_dur, _last_recording_wallclock,
                    )
                    if _clamped < current_dur:
                        _log.warning(
                            "持续分析停录后时长虚高已钳制: room_id=%s, probed=%.1fs, last_wall=%.1fs",
                            room_id, current_dur, _last_recording_wallclock,
                        )
                        current_dur = _clamped
                    recorded_duration = (
                        max(current_dur, _last_recording_wallclock)
                        if _last_recording_wallclock > 0
                        else current_dur
                    )
                state['video_path'] = video_path or ''
                state['recording_id'] = str(
                    getattr(room_obj, 'recording_id', '')
                    or state.get('recording_id')
                    or ''
                )
                state['current_dur'] = current_dur
                state['recorded_duration'] = recorded_duration
                _analysis_backlog = max(0.0, float(recorded_duration) - float(last_analyzed))
                state['analysis_backlog_sec'] = _analysis_backlog
                # backlog 失控时只降低中央横幅 OCR 频率；顶部计时器仍逐帧读取，
                # 收尾 fresh scan 永远关闭该快速模式。
                # broadcast（赛事/二路）模式以质量为最高优先级：即使长时间落后，
                # 也不进入 realtime_fast_mode（该模式会把候选全部推迟到收尾再审计，
                # 导致后续切片得不到逐回合视觉审计，质量下降）。
                _fast_threshold = (
                    180.0
                    if state.get('valorant_profile') == 'broadcast'
                    else 60.0
                )
                state['realtime_fast_mode'] = bool(
                    _valorant_incremental_rounds
                    and _analysis_backlog > _fast_threshold
                    and state.get('valorant_profile') != 'broadcast'
                    and not (_finalize_pending or _finalize_started)
                )
                if is_still_recording:
                    _recording_was_active = True
                    _recording_stop_ticks = 0
                    if _file_switch_cooldown > 0:
                        _file_switch_cooldown -= 1
                elif _recording_was_active:
                    # 冷却期每个 tick 都要递减，防止停录后 cooldown 永久卡住导致死锁
                    if _file_switch_cooldown > 0:
                        _file_switch_cooldown -= 1
                        _recording_stop_ticks = 0
                    else:
                        # 必须在压力让路之前递增：critical 时若先 continue，收尾永远触发不了。
                        _recording_stop_ticks += 1
                    if _recording_stop_ticks >= 2 and not _finalize_started:
                        _finalize_pending = True
                        _log.info("持续分析收尾: 录制已停止，触发最终完整扫描 room_id=%s", room_id)
                        try:
                            await _flush_deferred_exports(force=True)
                        except Exception as exc:
                            _log.debug("停录后冲刷延后导出失败: %s", exc)
                if _finalize_started or _finalize_pending:
                    _is_bcast = state.get('valorant_profile') == 'broadcast'
                    state['analysis_stage'] = (
                        '收尾中（赛事转播视觉审计中，请勿关闭应用）'
                        if _is_bcast and state.get('scan_running')
                        else '收尾中'
                    )
                elif state.get('scan_running'):
                    state['analysis_stage'] = (
                        '降级追赶'
                        if state.get('degraded_mode') == 'audio_only'
                        else '扫描中'
                    )
                elif is_still_recording and not video_path:
                    state['analysis_stage'] = '等待可分析片段'
                elif is_still_recording:
                    state['analysis_stage'] = '等待新片段'
                else:
                    # 录制已停、收尾尚未触发：提示用户正在等待收尾，而非「等待新录制」
                    state['analysis_stage'] = '等待收尾'
                _scan_result_pending = (
                    float(scan_result.get('completed_at', 0.0) or 0.0)
                    > last_consumed_at
                )
                _refine_result_items = _peek_refine_results(state)
                _refine_candidates = [
                    dict(item['candidate'])
                    for item in _refine_result_items
                    if isinstance(item.get('candidate'), dict)
                ]
                _refine_delivery_keys = [
                    str(item.get('delivery_key') or '')
                    for item in _refine_result_items
                    if item.get('delivery_key')
                ]
                worker_completed_at = scan_result.get('completed_at', 0.0)
                worker_dur = scan_result.get('current_dur', 0.0)
                worker_result = (
                    list(scan_result.get('result', []) or [])
                    if _scan_result_pending else []
                ) + _refine_candidates
                # A refine-only wakeup must not advance last_analyzed or reuse
                # the coarse scan's old path metadata. It still enters the same
                # merge/list pipeline so round_key dedupe remains centralized.
                _refine_only_delivery = bool(_refine_candidates and not _scan_result_pending)
                if _refine_only_delivery:
                    worker_completed_at = max(
                        float(worker_completed_at or 0.0), time.time()
                    )
                    worker_dur = last_analyzed
                worker_error = (
                    scan_result.get('error')
                    if _scan_result_pending and not _refine_candidates
                    else None
                )
                _boundary_refine_pass = bool(
                    scan_result.get('boundary_refine_pass') or _refine_candidates
                )
                _time_since_last_consume = time.time() - last_consumed_at
                _min_consume_interval = 10.0 if _valorant_incremental_rounds else 0.0
                can_consume = (
                    (worker_completed_at > last_consumed_at or _refine_candidates)
                    and (
                        worker_dur > last_analyzed + 5.0
                        or _finalize_started
                        or bool(worker_error)
                        or not _valorant_incremental_rounds
                        or _time_since_last_consume > _min_consume_interval
                        or _boundary_refine_pass  # 密扫二次结果立即 upsert，不受 10s 消费间隔限制
                    )
                )
                if can_consume and _boundary_refine_pass:
                    scan_result['boundary_refine_pass'] = False
                # 录制文件切换守卫：在途扫描完成时若录制文件已切换（如网络重连），
                # 若扫出有效回合必须抢救入列，不可暴力丢弃；但不得将旧文件时长
                # 写回当前文件游标（避免反向区间）。
                _scanned_video = str(
                    scan_result.get('video_path') or (video_path if _refine_only_delivery else '')
                )
                _scanned_recording_id = str(
                    scan_result.get('recording_id') or (
                        getattr(room_obj, 'recording_id', '') if _refine_only_delivery else ''
                    )
                )
                _current_recording_id = str(getattr(room_obj, 'recording_id', '') or '')
                _stale_scan_result = bool(
                    (_scanned_recording_id and _current_recording_id
                     and _scanned_recording_id != _current_recording_id)
                    or (_scanned_video and video_path and _scanned_video != video_path)
                )
                # `video_path` 在文件切换的瞬间可能为 None（录制器正在换段/停止），
                # 而 `_stale_scan_result` 只要 recording_id 变了就是 True —— 于是下面那行
                # 日志 `os.path.basename(None)` 直接抛
                # `TypeError: expected str, bytes or os.PathLike object, not NoneType`，
                # **把整个持续分析循环打断**（2026-09-11 实测：验收跑里分析循环因此终止，
                # 状态轮询拿不到数据、停止时报"该房间没有持续分析任务"）。日志行绝不能
                # 成为崩溃点，故统一走 `_safe_base()`。
                def _safe_base(value: object) -> str:
                    return os.path.basename(str(value)) if value else ""

                if _stale_scan_result:
                    # 若 scanned_video 只是当前 video_path 的更名前身（_录制中.mp4 被重命名），
                    # 说明属于同一段有效内容，无需丢弃，允许正常消费！
                    _scanned_base = _safe_base(_scanned_video)
                    if ("_录制中" in _scanned_base or "_in_progress" in _scanned_base) and not os.path.exists(_scanned_video):
                        _stale_scan_result = False
                if _stale_scan_result and not worker_result:
                    # 同一对 (scanned, current) 只记一次：换段后旧文件的空扫描结果会持续
                    # 到达，实测每 ~5s 刷一条、连续数分钟（run7 日志），纯噪音。
                    _pair = (_safe_base(_scanned_video), _safe_base(video_path))
                    # 该作用域的状态句柄叫 `state`（`_continuous_tasks.get(room_id)`），
                    # 不是 worker 里的 `task_state`——用错名字会 NameError 打死整个循环
                    # （2026-09-11 实测：正是这个笔误把分析循环打断，务必与上面一致）。
                    if state is not None and state.get('_stale_scan_logged_pair') != _pair:
                        state['_stale_scan_logged_pair'] = _pair
                        _log.warning(
                            "持续分析跳过旧文件空扫描结果（文件已切换）: room_id=%s, scanned=%s, current=%s",
                            room_id, _pair[0], _pair[1],
                        )
                    last_consumed_at = worker_completed_at
                elif _stale_scan_result and worker_result:
                    _log.info(
                        "持续分析保留旧分段文件扫描回合入列: room_id=%s, scanned=%s, rounds=%d",
                        room_id, _safe_base(_scanned_video), len(worker_result),
                    )
                elif can_consume and worker_error:
                    last_consumed_at = worker_completed_at
                    scan_result['error'] = None
                    terminal_model_error = _is_model_contract_error(worker_error)
                    with _analysis_jobs_lock:
                        if room_id in _continuous_tasks:
                            _continuous_tasks[room_id]['last_scan_error'] = worker_error
                            _continuous_tasks[room_id]['last_scan_error_at'] = time.time()
                            if (_finalize_started or _finalize_pending) and _finalization_job is not None:
                                _failed_range = scan_result.get('scan_range') or (0.0, 0.0)
                                if isinstance(_failed_range, (list, tuple)) and len(_failed_range) >= 2:
                                    # 失败登记前从权威 state 重建，保留已覆盖账本
                                    _finalization_job = _finalization_job_from_state(state) or _finalization_job
                                    _finalization_job.add_failure(
                                        float(_failed_range[0]),
                                        float(_failed_range[1]),
                                        str(worker_error),
                                        attempt=_finalize_failures + 1,
                                    )
                                    _continuous_tasks[room_id]['finalization_job'] = _finalization_job.to_dict()
                                    save_finalization_job(
                                        _finalization_job.source_path,
                                        _continuous_tasks[room_id]['finalization_job'],
                                    )
                            # 失败保持退避，超时另行拆分窗口后重试。
                            # （skip-kick 因 last_scan_error 已放行同窗重试）。
                            if terminal_model_error:
                                _continuous_tasks[room_id]['analysis_stage'] = '视觉模型不可用'
                                _continuous_tasks[room_id]['completed'] = True
                                _continuous_tasks[room_id]['cancelled'] = True
                                _continuous_tasks[room_id]['terminal_error'] = worker_error
                            # 非收尾扫描超时：结果优先，不做纯音频/关 OCR 降级。
                            # 连续超时达到上限后跳过该窗口（强制推进游标），
                            # 避免同窗无限重试死循环；跳过时保留警告便于排查。
                            if (
                                _is_timeout_scan_error(worker_error)
                                and not (_finalize_started or _finalize_pending)
                            ):
                                _retry = _schedule_scan_timeout_retry(
                                    _continuous_tasks[room_id],
                                    tuple(scan_result.get('scan_range') or (0.0, 0.0)),
                                    worker_error,
                                )
                                _log.warning(
                                    "持续分析超时，拆分窗口重试: room_id=%s, retry_range=%s",
                                    room_id,
                                    _retry,
                                )
                    if terminal_model_error:
                        bridge.queue_broadcast({
                            'type': 'continuous_analysis_complete',
                            'data': {
                                'room_id': room_id,
                                'total_highlights': len(all_highlights),
                                'listed_clip_count': len(_continuous_listed_clip_snapshot(state)),
                                'listed_clips': _continuous_listed_clip_snapshot(state),
                                'error': worker_error,
                            },
                        })
                    elif _finalize_started or _finalize_pending:
                        _finalize_failures += 1
                        if _finalize_failures < _finalize_max_attempts:
                            _finalize_started = False
                            _finalize_pending = True
                            with _analysis_jobs_lock:
                                if room_id in _continuous_tasks:
                                    _continuous_tasks[room_id]['finalizing'] = False
                                    _continuous_tasks[room_id]['analysis_stage'] = '收尾中'
                                    _continuous_tasks[room_id]['finalization_state'] = 'checkpoint_saved'
                            _log.warning(
                                "持续分析收尾失败，将重试 (%d/%d): room_id=%s, err=%s",
                                _finalize_failures,
                                _finalize_max_attempts,
                                room_id,
                                worker_error,
                            )
                        else:
                            _finalize_pending = False
                            _finalize_started = False
                            _log.error(
                                "持续分析收尾放弃（已重试 %d 次）: room_id=%s, err=%s, 累计 %d 段待确认",
                                _finalize_failures,
                                room_id,
                                worker_error,
                                len(all_highlights),
                            )
                            with _analysis_jobs_lock:
                                if room_id in _continuous_tasks:
                                    _continuous_tasks[room_id]['finalizing'] = False
                                    _continuous_tasks[room_id]['analysis_stage'] = '收尾失败'
                                    _continuous_tasks[room_id]['finalization_state'] = 'checkpoint_saved'
                                    _continuous_tasks[room_id]['completed'] = False
                                    _continuous_tasks[room_id]['cancelled'] = True
                                    _continuous_tasks[room_id]['finalize_error'] = worker_error
                                    if _finalization_job is not None:
                                        # 回写前从权威 state 重建，保留已覆盖账本
                                        _finalization_job = _finalization_job_from_state(state) or _finalization_job
                                        _finalization_job.phase = 'error'
                                        _finalization_job.last_error = str(worker_error)
                                        _continuous_tasks[room_id]['finalization_job'] = _finalization_job.to_dict()
                                        save_finalization_job(
                                            _finalization_job.source_path,
                                            _continuous_tasks[room_id]['finalization_job'],
                                        )
                            bridge.queue_broadcast({
                                'type': 'continuous_analysis_complete',
                                'data': {
                                    'room_id': room_id,
                                    'total_highlights': len(all_highlights),
                                    'listed_clip_count': len(_continuous_listed_clip_snapshot(state)),
                                    'listed_clips': _continuous_listed_clip_snapshot(state),
                                    'coverage_ranges': _continuous_coverage_snapshot(state),
                                    'coverage_complete': bool(state.get('coverage_complete')),
                                    'completed': False,
                                    'error': worker_error,
                                    # 收尾超时/扫描失败（非终端模型错误）放弃：pending 候选已
                                    # 落盘到 sidecar，可由 resume_continuous_finalization 恢复。
                                    # 前端据此权威标记渲染“恢复收尾”按钮，区分不可恢复的终端错误。
                                    'finalization_recoverable': True,
                                    'finalization_state': 'checkpoint_saved',
                                    'audit_delivery_gap': state.get('audit_delivery_gap', 0),
                                    'finalization_job_id': state.get('finalization_job_id'),
                                },
                            })
                    else:
                        _log.warning(
                            "持续分析扫描失败（非收尾）: room_id=%s, err=%s",
                            room_id,
                            worker_error,
                        )
                elif can_consume:
                    last_consumed_at = worker_completed_at
                    with _analysis_jobs_lock:
                        if room_id in _continuous_tasks:
                            _continuous_tasks[room_id]['last_scan_error'] = None
                            _note_successful_scan_after_degrade(_continuous_tasks[room_id])
                            if not _stale_scan_result:
                                _record_continuous_scan_coverage(
                                    _continuous_tasks[room_id],
                                    scan_result.get('scan_range'),
                                    final_duration=recorded_duration,
                                )
                    new_hl = _cleanup_segments(list(worker_result))
                    for h in new_hl:
                        h.setdefault("reason", "回合战斗阶段")
                        h.setdefault("speech_score", 0.0)
                        h.setdefault("visual_score", 0.0)
                        h.setdefault("transcript", "")
                        _set_boundary_quality(h)
                    # 状态栏显示本轮最近一个已扫出回合的切片入/出点。仅在确有
                    # 结果时更新，保留上一次有效边界供用户核对产出节奏。
                    if new_hl:
                        latest_detected = new_hl[-1]
                        with _analysis_jobs_lock:
                            task = _continuous_tasks.get(room_id)
                            if task is not None:
                                task['last_detected_in_sec'] = float(latest_detected['start'])
                                task['last_detected_out_sec'] = float(latest_detected['end'])
                    publish_update = False
                    if _valorant_incremental_rounds:
                        # skip_refine_exported: 已成功导出的 clip 不因精修边界变化自动重导
                        # _merge_round_windows 按 round_key 去重，已存在且导出成功的回合不会被覆盖
                        _rejected_keys = set((state or {}).get('rejected_round_keys') or {})
                        window_rounds = (
                            [item for item in new_hl if _valorant_round_key(item) not in _rejected_keys]
                            if _finalize_started
                            else _drop_open_tail_rounds(
                                [item for item in new_hl if _valorant_round_key(item) not in _rejected_keys],
                                worker_dur,
                            )
                        )
                        full_rounds = _merge_round_windows(all_highlights, window_rounds)
                        full_rounds = [
                            item for item in full_rounds
                            if _valorant_round_key(item) not in _rejected_keys
                        ]
                        publish_update = _round_lists_changed(all_highlights, full_rounds) or bool(window_rounds)
                        new_hl = _new_rounds(all_highlights, full_rounds)
                        all_highlights = full_rounds
                    elif mode == 'scene':
                        all_highlights = _merge_highlights(all_highlights, new_hl)
                        publish_update = bool(new_hl)
                    else:
                        all_highlights = new_hl
                        publish_update = bool(new_hl)
                    retry_pending_exports = _valorant_incremental_rounds and any(
                        _is_auto_exportable_valorant_round(h)
                        and any(
                            f"{rid}:{_valorant_round_key(h)}" not in _exported_clip_ids
                            for rid in target_room_ids
                        )
                        for h in all_highlights
                    )
                    # publish_update 含边界微调（new_hl 可能为空），仍需 list upsert
                    if publish_update or retry_pending_exports:
                        if publish_update and new_hl:
                            await _export_and_broadcast(
                                room_id, main_room_id, target_room_ids, manager,
                                bridge, all_highlights, new_hl,
                                scan_result.get('video_path', ''), mode,
                            )
                        ok, _, main_room_for_map, target_rooms_for_map = await asyncio.get_running_loop().run_in_executor(
                            _bridge_executor,
                            lambda: _validate_synced_analysis_targets(
                                manager, main_room_id, target_room_ids, wait_for_file=True,
                            ),
                        )
                        if not ok:
                            # 录制重启会主动清除旧对齐组。副房映射必须停用，但主房
                            # 检测结果仍应正常入列，避免一次重连吞掉整轮分析结果。
                            fallback_main_room = manager.get_room(main_room_id)
                            fallback_path = (
                                getattr(fallback_main_room, "record_output_path", "")
                                if fallback_main_room is not None
                                else ""
                            )
                            if fallback_main_room is not None and fallback_path and os.path.isfile(fallback_path):
                                main_room_for_map = fallback_main_room
                                target_rooms_for_map = [fallback_main_room]
                        if _valorant_incremental_rounds:
                            # 入列：只加入切片列表与时间线（clip_queued），不启动 FFmpeg 导出；
                            # vision_confirmed（真出点）与 pending（伪造出点等确认）分流标记
                            listable_hl = [
                                h for h in all_highlights
                                if _is_listable_ocr_round(h)
                                and any(
                                    f"{rid}:{_valorant_round_key(h)}" not in _exported_clip_ids
                                    for rid in target_room_ids
                                )
                            ]
                            if state and state.get('shadow_mode'):
                                state['shadow_rounds_detected'] = len(all_highlights)
                                state['shadow_listable_rounds'] = len(listable_hl)
                                state['shadow_vision_confirmed'] = len(listable_hl)
                                _log.info(
                                    "Shadow 模式: room_id=%s, 检测 %d 回合, 可入列 %d（跳过 clip_queued）",
                                    room_id,
                                    len(all_highlights),
                                    len(listable_hl),
                                )
                        else:
                            listable_hl = list(new_hl)
                        # Jev 接线配置：off（默认）时返回 None，且**不 import** 判决模块。
                        _jev_cfg = _jev_mode_and_threshold()
                        if (
                            listable_hl
                            and ok
                            and main_room_for_map is not None
                            and target_rooms_for_map
                            and not (state and state.get('shadow_mode'))
                        ):
                            _auto_preset = load_settings().get('appSettings', {}).get('default_export_preset', '')
                            confirmed_hl = [
                                h for h in listable_hl
                                if _is_auto_exportable_valorant_round(h)
                            ]
                            pending_hl = [
                                h for h in listable_hl
                                if not _is_auto_exportable_valorant_round(h)
                            ]
                            # Jev live 门控（可选；默认 off 时 _jev_cfg 为 None 直接放行）：
                            # 只把「自动导出资格」降级为待人工确认，绝不丢弃回合。
                            if _jev_cfg and _jev_cfg[0] == 'live':
                                confirmed_hl, _jev_gated_hl = await _jev_apply_live_gate(
                                    _jev_cfg[0], _jev_cfg[1], room_id, main_room_for_map,
                                    confirmed_hl, state,
                                )
                                pending_hl.extend(_jev_gated_hl)
                            # 只入列不导出：list_only=True 仅广播 clip_queued 入切片列表与时间线
                            if confirmed_hl:
                                await _auto_export_highlights(
                                    main_room_for_map, target_rooms_for_map, confirmed_hl,
                                    job_prefix=f"{int(time.time() * 1000)}",
                                    preset_id=_auto_preset,
                                    defer_export=True,
                                    confirm_status='vision_confirmed',
                                    list_only=True,
                                )
                            if pending_hl:
                                await _auto_export_highlights(
                                    main_room_for_map, target_rooms_for_map, pending_hl,
                                    job_prefix=f"{int(time.time() * 1000)}-pending",
                                    preset_id=_auto_preset,
                                    defer_export=True,
                                    confirm_status='pending',
                                    list_only=True,
                                )
                            _log.info(
                                "持续分析入列（仅列表）: room_id=%s, 确认 %d 段, pending %d 段 × %d 房间",
                                room_id, len(confirmed_hl), len(pending_hl), len(target_rooms_for_map),
                            )
                        # Jev shadow（可选；默认 off 完全跳过）：fire-and-forget，
                        # 只落 data/jev_judge_shadow.jsonl + 不一致 WARNING，
                        # 不触碰主流程的返回值/时序/异常语义。
                        if _jev_cfg and _jev_cfg[0] == 'shadow' and listable_hl:
                            _jev_spawn_shadow(
                                _jev_cfg[0], room_id, manager.get_room(main_room_id),
                                listable_hl, state,
                            )
                        # 导出成功后，清除"最近检测边界"，避免状态栏持续显示已导出的回合。
                        # 状态栏应只展示"已分析但尚未导出"的入出点；导出完成后应等待下一轮扫描
                        # 产出新的未导出回合，再更新显示。
                        if listable_hl:
                            with _analysis_jobs_lock:
                                _task = _continuous_tasks.get(room_id)
                                if _task is not None:
                                    _task.pop('last_detected_in_sec', None)
                                    _task.pop('last_detected_out_sec', None)
                    # 压力缓解或收尾时冲刷延后导出队列
                    await _flush_deferred_exports(force=_finalize_started)
                    if _refine_delivery_keys:
                        _ack_refine_results(state, _refine_delivery_keys)
                    # 仅非旧分段切换结果才推进主分析游标，防止旧文件时长覆盖新文件的 0 起步游标。
                    # 直播沿优先窗（live_first）同样不得推进游标：那一窗与游标不相连，推进等于
                    # 宣称「中间缺口已分析」——进度会跳到 100%，收尾也不会再去补那段。
                    _scan_was_live_first = bool(
                        isinstance(scan_result, dict) and scan_result.get('live_first')
                    )
                    if not _stale_scan_result and not _refine_only_delivery:
                        with _analysis_jobs_lock:
                            if room_id in _continuous_tasks:
                                if not _scan_was_live_first:
                                    last_analyzed = worker_dur
                                    _continuous_tasks[room_id]['last_analyzed'] = last_analyzed
                                _continuous_tasks[room_id]['recorded_duration'] = max(recorded_duration, worker_dur)
                                if _finalize_started and _continuous_tasks[room_id].get(
                                    'finalization_full_rescan'
                                ):
                                    _continuous_tasks[room_id]['finalization_scan_cursor'] = worker_dur
                    if _scan_was_live_first:
                        # 遥测：插队次数与当前滞后（现场判断策略是否按预期工作）
                        _lf_lag = _continuous_tail_lag_sec(state, current_dur)
                        with _analysis_jobs_lock:
                            if room_id in _continuous_tasks:
                                _continuous_tasks[room_id]['live_first_scans'] = int(
                                    _continuous_tasks[room_id].get('live_first_scans') or 0
                                ) + 1
                                _continuous_tasks[room_id]['tail_lag_sec'] = _lf_lag
                        _log.info(
                            "持续分析直播沿优先窗完成: room_id=%s, 回填游标保持 %.1fs, 覆盖尾 %.1fs, 剩余滞后 %s",
                            room_id,
                            float(last_analyzed),
                            float(worker_dur),
                            f"{float(_lf_lag):.1f}s" if _lf_lag is not None else "unknown",
                        )
                    with _analysis_jobs_lock:
                        if room_id in _continuous_tasks:
                            # 分开跟踪含 lookback 的粗扫吞吐和真实新增
                            # coverage 吞吐；旧 scan_throughput 暂保留为粗扫口径。
                            if mode == 'valorant_round':
                                _scan_in = float(_continuous_tasks[room_id].get('scan_in_sec') or 0.0)
                                _scan_out = float(_continuous_tasks[room_id].get('scan_out_sec') or 0.0)
                                _scan_wall = time.monotonic() - float(
                                    _continuous_tasks[room_id].get('_scan_start_mono') or time.monotonic()
                                )
                                _continuous_tasks[room_id]['last_scan_wall_sec'] = max(
                                    0.0, _scan_wall
                                )
                                if _scan_out > _scan_in and _scan_wall > 0.0:
                                    _metrics = _continuous_scan_metrics(
                                        scan_in=_scan_in,
                                        scan_out=_scan_out,
                                        analyzed_before=float(
                                            _continuous_tasks[room_id].get('_scan_analyzed_before')
                                            or 0.0
                                        ),
                                        analyzed_after=float(worker_dur),
                                        recorded_before=float(
                                            _continuous_tasks[room_id].get('_scan_recorded_before')
                                            or 0.0
                                        ),
                                        recorded_after=max(float(recorded_duration), float(worker_dur)),
                                        scan_wall_sec=_scan_wall,
                                    )
                                    _continuous_tasks[room_id].update(_metrics)
                                    _thru = _metrics['gross_scan_throughput']
                                    _continuous_tasks[room_id]['last_scan_throughput'] = round(_thru, 2)
                                    _hist = list(_continuous_tasks[room_id].get('scan_throughput_history') or [])
                                    _hist.append(round(_thru, 3))
                                    _continuous_tasks[room_id]['scan_throughput_history'] = _hist[-5:]
                                    _net_hist = list(
                                        _continuous_tasks[room_id].get('net_coverage_throughput_history')
                                        or []
                                    )
                                    _net_hist.append(_metrics['net_coverage_throughput'])
                                    _continuous_tasks[room_id]['net_coverage_throughput_history'] = _net_hist[-5:]
                            confirmed_total = sum(
                                1 for item in all_highlights
                                if _is_auto_exportable_valorant_round(item)
                            )
                            _continuous_tasks[room_id]['confirmed_rounds'] = confirmed_total
                            _continuous_tasks[room_id]['pending_rounds'] = max(0, len(all_highlights) - confirmed_total)
                            _continuous_tasks[room_id]['analysis_stage'] = (
                                (
                                    '收尾中（赛事转播视觉审计中，请勿关闭应用）'
                                    if state.get('valorant_profile') == 'broadcast'
                                    else '收尾中'
                                )
                                if _finalize_started
                                else (
                                    '降级追赶'
                                    if _continuous_tasks[room_id].get('degraded_mode') == 'audio_only'
                                    else '分析中'
                                )
                            )
                            _continuous_tasks[room_id]['highlights'] = all_highlights
                            _continuous_tasks[room_id]['result_ready'] = False
                            _continuous_tasks[room_id]['full_rescan'] = False
                    # 若存在收尾任务，将最新 pending rounds 同步并落盘防丢失
                    if _finalization_job is not None:
                        _rt_pending = (state.get('ocr_runtime_state') or {}).get('broadcast_pending_rounds') or []
                        # 这是权威运行时队列：审计 accepted/rejected 后即使为空，
                        # 也必须清除 sidecar 中旧的 pending，避免恢复时重复审计。
                        # 落盘前从权威 state 重建 job：本地对象不含运行时 coverage
                        # 账本，旧对象回写会清掉 coverage（收尾判定的死循环根因）。
                        _finalization_job = _finalization_job_from_state(state) or _finalization_job
                        _finalization_job.replace_pending_candidates(_rt_pending)
                        state['finalization_job'] = _finalization_job.to_dict()
                        save_finalization_job(_finalization_job.source_path, state['finalization_job'])
                    _log.info("持续分析增量: room_id=%s, mode=%s, 新增 %d 段, 累计 %d 段 (已分析到 %.1fs)",
                              room_id, mode, len(new_hl), len(all_highlights), worker_dur)
                    # 收尾完成判定：必须由「真正覆盖到录制尾部」的扫描触发。
                    # 旧判定 `worker_dur <= last_analyzed + 5.0` 在 last_analyzed 刚被
                    # 更新为 worker_dur 之后恒真，会把停录前在途的增量窗口（扫描终点
                    # 远早于录制终点）误判为收尾完成，导致尾部 ~200s 内容从未被扫描。
                    _finalize_target = max(
                        float(recorded_duration or 0.0),
                        float(current_dur or 0.0),
                    )
                    if (
                        _finalize_started
                        and _finalize_pending
                        and worker_dur >= _finalize_target - _OCR_FINALIZE_TAIL_EPS
                    ):
                        # 终点接近文件尾仍不代表覆盖账本完整；例如 worker 使用了
                        # 虚高/虚低 probe 时，必须继续补扫而不是提前 completed。
                        coverage_complete = bool(state.get('coverage_complete'))
                        # C6：pending 队列刚清零不等于"所有已入列切片都有归属"。
                        # 现场 20:45:20 判定瞬间 round-000135 的结论刚在 20:45:17 出来，
                        # 队列已空但 listed 里的 135 还没有终态 → completed 提前成立，
                        # 导出时它被判"不在权威集合"。这里把「listed 无归属」也算作未收尾，
                        # 并复用同一处有界兜底（到上限落 manual_review 终态，不放宽门禁）。
                        _unterminal_listed = _listed_items_without_terminal(state)
                        pending_audit = bool(
                            (state.get('ocr_runtime_state') or {}).get(
                                'broadcast_pending_rounds'
                            )
                        ) or bool(_unterminal_listed)
                        # 交付完整性初始化：HEAD 原有此行，C6 改动中被误删，导致下面的
                        # `delivery_complete = delivery_complete and ...` 自引用 →
                        # UnboundLocalError（ruff F821 抓到）。这里补回。
                        delivery_complete = not bool(_peek_refine_results(state))
                        if _finalization_job is not None:
                            # 判定前从权威 state 重建 job：本地对象不含运行时
                            # coverage 账本，旧对象 is_fully_covered 恒 False 会把
                            # 已完整覆盖的收尾卡成无限补扫。
                            _finalization_job = _finalization_job_from_state(state) or _finalization_job
                            # 两份账本取并集：作业账本可能只记了最后一个收尾窗口
                            # （实测 job=[[214.86,253.37]] 而运行时=[[0.0,253.37]]），
                            # 只信 job 会让 coverage_complete 恒 False → 有界兜底
                            # （_FINALIZE_TAIL_STALL_MAX_ROUNDS）永远不计数 →
                            # 「继续补扫」无限循环、待审计候选永不定稿（2026-09-11 现场）。
                            _runtime_coverage = list(_continuous_coverage_snapshot(state))
                            if _runtime_coverage:
                                _finalization_job.coverage_ranges = merge_ranges(
                                    [
                                        *_finalization_job.coverage_ranges,
                                        *_runtime_coverage,
                                    ]
                                )
                            coverage_complete = coverage_complete and (
                                _finalization_job.is_fully_covered()
                                or not uncovered_ranges(
                                    _runtime_coverage,
                                    0.0,
                                    float(_finalization_job.final_duration or 0.0),
                                )
                            )
                            delivery_complete = delivery_complete and not bool(
                                _finalization_job.refine_result_queue
                            )
                        if not coverage_complete or pending_audit or not delivery_complete:
                            _finalize_started = False
                            _finalize_pending = True
                            # 有界兜底计数：仅当 coverage/delivery 都已满足、只剩待审计
                            # 队列非空时累加——这类滞留是结构性的（后视窗口不足），
                            # 与「暂时还没补扫到」不同，不能无限等待。
                            if coverage_complete and delivery_complete and pending_audit:
                                _stall_rounds = int(
                                    state.get('finalize_tail_stall_rounds') or 0
                                ) + 1
                                # 零进展指纹：轮次只说明"试了几次"，指纹不变才说明
                                # "再试也不会有新东西"（现场：5 轮 OCR 全 0 回合空转）。
                                _progress_sig = _finalize_progress_signature(state)
                                if _progress_sig == state.get('finalize_tail_progress_signature'):
                                    _no_progress_rounds = int(
                                        state.get('finalize_tail_no_progress_rounds') or 0
                                    ) + 1
                                else:
                                    _no_progress_rounds = 0
                                state['finalize_tail_progress_signature'] = _progress_sig
                            else:
                                _stall_rounds = 0
                                _no_progress_rounds = 0
                            state['finalize_tail_stall_rounds'] = _stall_rounds
                            state['finalize_tail_no_progress_rounds'] = _no_progress_rounds
                            _still_recording = bool(
                                getattr(manager.get_room(room_id), 'is_recording', False)
                            )
                            _stalled_by_rounds = (
                                _stall_rounds >= _FINALIZE_TAIL_STALL_MAX_ROUNDS
                            )
                            _stalled_by_no_progress = (
                                _no_progress_rounds
                                >= _FINALIZE_TAIL_STALL_NO_PROGRESS_ROUNDS
                            )
                            if (
                                (_stalled_by_rounds or _stalled_by_no_progress)
                                and pending_audit
                                and not _still_recording
                            ):
                                # 文件已定格且反复无法定稿：强制定稿剩余候选，否则收尾
                                # 会永久停在「继续补扫」。已产出 accepted 的候选不受影响。
                                _stalled = [
                                    dict(c)
                                    for c in (
                                        (state.get('ocr_runtime_state') or {}).get(
                                            'broadcast_pending_rounds'
                                        )
                                        or []
                                    )
                                    if isinstance(c, dict)
                                ]
                                state.setdefault('ocr_runtime_state', {})[
                                    'broadcast_pending_rounds'
                                ] = []
                                for _cand in _stalled:
                                    _cand.setdefault(
                                        'broadcast_audit', 'rejected_finalize_stalled'
                                    )
                                    _record_terminal_candidate_state(state, _cand, 'rejected')
                                    for _lk in _prune_rejected_listed_clips(state, _cand):
                                        bridge.queue_broadcast({
                                            'type': 'clip_confirm_status',
                                            'data': {
                                                'room_id': str(_lk).split(':', 1)[0],
                                                'round_key': _valorant_round_key(_cand),
                                                'confirm_status': 'rejected',
                                                'start': round(float(_cand.get('start') or 0.0), 1),
                                                'end': round(float(_cand.get('end') or 0.0), 1),
                                                'reason': 'finalize_stalled',
                                            },
                                        })
                                if _stalled:
                                    state['audit_rejected_count'] = int(
                                        state.get('audit_rejected_count') or 0
                                    ) + len(_stalled)
                                # C6 兜底：listed 里有、却始终没拿到终态的回合同样到上限收口。
                                # 落 manual_review（不删除、不放宽门禁）：导出侧因此能给出
                                # END_NOT_FINAL / NEVER_AUDITED 这类可辨原因，而不是"不在权威集合"，
                                # 也避免"队列空 + listed 无归属"让收尾无限重跑。
                                _stalled_listed = _listed_items_without_terminal(state)
                                for _item in _stalled_listed:
                                    _record_terminal_candidate_state(state, _item, 'manual_review')
                                    _log.warning(
                                        "收尾补扫达到上限，仍未定稿的已入列切片落 manual_review: room_id=%s, round_key=%s",
                                        room_id, _valorant_round_key(_item),
                                    )
                                _persist_refine_result_queue(state)
                                _log.warning(
                                    "收尾补扫收敛（%s），强制终止 %d 个无法定稿的候选（另 %d 条已入列切片落 manual_review）: room_id=%s, stall_rounds=%d, no_progress_rounds=%d",
                                    (
                                        '零进展'
                                        if _stalled_by_no_progress
                                        else '达到轮次上限'
                                    ),
                                    len(_stalled), len(_stalled_listed), room_id,
                                    _stall_rounds, _no_progress_rounds,
                                )
                                state['finalize_tail_stall_rounds'] = 0
                                state['finalize_tail_no_progress_rounds'] = 0
                                state.pop('finalize_tail_progress_signature', None)
                            with _analysis_jobs_lock:
                                if room_id in _continuous_tasks:
                                    _continuous_tasks[room_id]['finalizing'] = False
                                    _continuous_tasks[room_id]['analysis_stage'] = '收尾中（补齐未覆盖区间）'
                            _log.warning(
                                "持续分析收尾终点已到但 coverage/审计交付不完整，继续补扫: room_id=%s, target=%.1fs, ranges=%s, pending=%s, delivery_complete=%s, stall_rounds=%d, no_progress_rounds=%d",
                                room_id,
                                _finalize_target,
                                _continuous_coverage_snapshot(state),
                                pending_audit,
                                delivery_complete,
                                _stall_rounds,
                                _no_progress_rounds,
                            )
                        else:
                            _finalize_pending = False
                            _finalize_failures = 0
                            if _finalization_job is not None:
                                _finalization_job.phase = 'completed'
                                _finalization_job.final_round_count = len(all_highlights)
                                _finalization_job.candidate_count = len(all_highlights)
                                _finalization_job.last_error = ''
                                state['finalization_job'] = _finalization_job.to_dict()
                                save_finalization_job(
                                    _finalization_job.source_path,
                                    state['finalization_job'],
                                )
                            state['finalization_state'] = 'completed'
                            _log.info("持续分析收尾完成: room_id=%s, 累计 %d 段", room_id, len(all_highlights))
                            bridge.queue_broadcast({
                                'type': 'continuous_analysis_complete',
                                'data': {
                                    'room_id': room_id,
                                    'total_highlights': len(all_highlights),
                                    'highlights': all_highlights,
                                    'listed_clip_count': len(_continuous_listed_clip_snapshot(state)),
                                    'listed_clips': _continuous_listed_clip_snapshot(state),
                                    'coverage_ranges': _continuous_coverage_snapshot(state),
                                    'coverage_complete': True,
                                    'finalization_job_id': state.get('finalization_job_id'),
                                    'finalization_state': 'completed',
                                    'audit_delivery_gap': state.get('audit_delivery_gap', 0),
                                },
                            })
                            with _analysis_jobs_lock:
                                if room_id in _continuous_tasks:
                                    _continuous_tasks[room_id]['completed'] = True
                                    _continuous_tasks[room_id]['finalizing'] = False
                                    _continuous_tasks[room_id]['coverage_complete'] = True
                                    _continuous_tasks[room_id]['cancelled'] = True
                with _analysis_jobs_lock:
                    state = _continuous_tasks.get(room_id)
                if not state or state.get('cancelled'):
                    if state:
                        state['status'] = 'stopping'
                        state['analysis_stage'] = '停止中'
                        state['scan_abort'] = True
                        if state.get('scan_running'):
                            try:
                                await asyncio.wait_for(scan_done_event.wait(), timeout=_SCAN_ABORT_GRACE_SEC)
                            except asyncio.TimeoutError:
                                _log.warning("停止等待扫描超时: room_id=%s", room_id)
                    break
                if state.get('stop_requested') and not (_finalize_pending or _finalize_started):
                    # 已停录请求收尾停止：等待收尾自然完成；收尾无法进行时强制退出
                    if _recording_was_active and video_path:
                        _finalize_pending = True
                        _log.info("持续分析立即触发收尾（stop_requested）: room_id=%s", room_id)
                    else:
                        state['cancelled'] = True
                        state['scan_abort'] = True
                        state['status'] = 'stopping'
                        state['analysis_stage'] = '停止中'
                        continue
                # 压力让路：在 worker 结果消费之后执行，避免 skipped-sleep + 不消费
                # 组合成忙循环（completed_at 永远 > last_consumed_at → 每 tick 跳过 sleep）。
                # 让路只决定「是否 kick 新扫描」，不阻止消费已完成结果。
                # 极端压力 pause 时：若已落后 >90s，仍降级追赶，避免永久饿死确认/收尾。
                _pressure_behind = float(recorded_duration or 0.0) > float(last_analyzed) + 90.0
                if (
                    skip_for_pressure
                    and not (_finalize_pending or _finalize_started)
                    and not _pressure_behind
                ):
                    bridge.queue_broadcast({
                        'type': 'continuous_analysis_status',
                        'data': {
                            'running': True,
                            'room_id': room_id,
                            'target_room_ids': target_room_ids,
                            'mode': mode,
                            'analyzed_duration': last_analyzed,
                            'recorded_duration': state.get('recorded_duration', current_dur),
                            'confirmed_rounds': state.get('confirmed_rounds', 0),
                            'pending_rounds': state.get('pending_rounds', 0),
                            'analysis_stage': state.get('analysis_stage', '分析中'),
                            'total_highlights': len(all_highlights),
                            'phase': 'finalizing' if _finalize_started else 'running',
                            'updated_at': time.time(),
                            'scan_mode': 'incremental' if _valorant_incremental_rounds else 'full',
                            'scan_range': [max(0.0, current_dur - 1.0), current_dur] if current_dur else [0.0, 0.0],
                            'scan_timeout': state.get('scan_timeout', 120),
                            'full_rescan': bool(state.get('full_rescan', False)),
                            'refine_with_ocr': bool(state.get('refine_with_ocr', False)),
                            'progress': min(100.0, max(0.0, (last_analyzed / max(current_dur, 1.0)) * 100.0)) if current_dur else 0.0,
                            'scan_phase': state.get('scan_phase'),
                            'scan_reason': state.get('scan_reason'),
                            'effective_interval': effective_interval,
                            'scan_elapsed_sec': round(time.monotonic() - state.get('_scan_start_mono', time.monotonic()), 1) if state.get('scan_running') else 0,
                            'scan_running': state.get('scan_running', False),
                        },
                    })
                    _log.info("持续分析让路: room_id=%s, pressure=%s", room_id, pressure.get("level"))
                    continue
                if skip_for_pressure and _pressure_behind and not (_finalize_pending or _finalize_started):
                    _log.info(
                        "持续分析压力降级追赶: room_id=%s, pressure=%s, behind=%.0fs",
                        room_id,
                        pressure.get("level"),
                        float(recorded_duration or 0.0) - float(last_analyzed),
                    )
                if video_path:
                    should_kick = False
                    # 停止前的尾部补扫（stop_tail_scan）：有界地多扫几窗直到
                    # 覆盖请求时刻的尾部，或达到窗口上限；完成后置 cancelled 退出，
                    # 避免录制仍在增长时追直播沿无休止。
                    if (
                        state
                        and state.get('stop_tail_scan')
                        and not (_finalize_pending or _finalize_started)
                    ):
                        _stop_target = float(state.get('stop_tail_target') or 0.0)
                        _stop_windows = int(state.get('stop_tail_windows') or 0)
                        _kick_dur_now = max(
                            float(current_dur or 0.0),
                            float(state.get('recorded_duration') or 0.0),
                        )
                        _tail_left = max(
                            0.0, _kick_dur_now - float(last_analyzed)
                        )
                        _tail_done = bool(
                            (_stop_target > 0.0 and float(last_analyzed) >= _stop_target - 3.0)
                            or _tail_left <= _VALORANT_KICK_AHEAD_SEC + 2.0
                        )
                        if _tail_done or _stop_windows >= _STOP_TAIL_MAX_WINDOWS:
                            if not state.get('scan_running') and not state.get('scan_requested'):
                                _log.info(
                                    "持续分析尾部补扫完成，停止: room_id=%s, analyzed=%.1fs, target=%.1fs, windows=%d",
                                    room_id,
                                    float(last_analyzed),
                                    _stop_target,
                                    _stop_windows,
                                )
                                with _analysis_jobs_lock:
                                    _continuous_tasks[room_id]['cancelled'] = True
                                    _continuous_tasks[room_id]['scan_abort'] = True
                                continue
                            # 在途扫描完成后立即停止（下一 tick 检查）
                            should_kick = False
                    if _finalize_pending and not _finalize_started:
                        # 有在途扫描时先不置 _finalize_started：等其完成后，下一 tick
                        # 再 kick 收尾。若实时阶段曾明显落后或 coverage 不完整，
                        # 收尾必须切换到 fresh full scan，不能只从 last_analyzed 续扫。
                        if not state.get('scan_running'):
                            _ensure_finalization_plan(state, max(recorded_duration, current_dur))
                            should_kick = True
                            _finalize_started = True
                            with _analysis_jobs_lock:
                                if room_id in _continuous_tasks:
                                    _continuous_tasks[room_id]['finalizing'] = True
                                    _continuous_tasks[room_id]['finalization_state'] = 'finalizing'
                            if _finalization_job is not None:
                                # 回写前从权威 state 重建，保留已覆盖账本
                                _finalization_job = _finalization_job_from_state(state) or _finalization_job
                                _finalization_job.phase = 'finalizing'
                                state['finalization_job'] = _finalization_job.to_dict()
                                save_finalization_job(
                                    _finalization_job.source_path,
                                    state['finalization_job'],
                                )
                    elif _valorant_incremental_rounds:
                        # 文件时长可能滞后于墙钟录制时长；用二者较大值决定是否 kick
                        kick_dur = max(current_dur, float(state.get('recorded_duration', 0.0) or 0.0))
                        should_kick = kick_dur > last_analyzed + _VALORANT_KICK_AHEAD_SEC
                    elif current_dur > last_analyzed + 12.0:
                        should_kick = True
                    # 写缓冲期内 current_dur 仍为 0/极短：禁止 kick（避免 range=0-0 空扫烧 OCR）
                    if (
                        should_kick
                        and not (_finalize_pending or _finalize_started)
                        and current_dur <= 3.0
                    ):
                        should_kick = False
                    # 失败退避：worker 出错后 30s 内不重试（收尾除外），
                    # 避免「失败 → 立即重 kick → 再失败」的 3s 风暴。
                    _last_err_at = float(state.get('last_scan_error_at') or 0.0)
                    if (
                        should_kick
                        and _last_err_at
                        and not (_finalize_pending or _finalize_started)
                        and time.time() - _last_err_at < _SCAN_ERROR_BACKOFF_SEC
                    ):
                        should_kick = False
                        _log.debug(
                            "持续分析失败退避: room_id=%s, 距上次错误 %.0fs < %ds",
                            room_id,
                            time.time() - _last_err_at,
                            _SCAN_ERROR_BACKOFF_SEC,
                        )
                    # 粗扫与审计已解耦（A-05）：审计在独立 _refine_semaphore 上运行；
                    # 是否抢占由 worker 内按 backlog 实时判定，主循环不主动掐审计。
                    if (
                        should_kick
                        and not state.get('scan_running')
                    ):
                        state['last_progress_broadcast_at'] = time.time()
                        _scan_counter += 1
                        _kick_started_mono = time.monotonic()
                        _previous_kick_mono = float(
                            state.get('last_scan_started_mono', 0.0) or 0.0
                        )
                        if _previous_kick_mono > 0.0:
                            state['scan_cycle_sec'] = max(
                                1.0,
                                _kick_started_mono - _previous_kick_mono,
                            )
                        state['last_scan_started_mono'] = _kick_started_mono
                        # 扫描预算：单点 _select_scan_window 入口，消除兼容预算二次覆盖
                        from lsc.analyzer.registry import get as get_analyzer
                        _analyzer = get_analyzer(game)
                        _retry_range = state.get('retry_scan_range')
                        # 自适应 lookback：失败/超时/文件切换冷却期用 30s 兜底，
                        # 稳态正常增量用 8s（窗口净吞吐提升的主要来源）。
                        _need_failed_lookback = bool(
                            _retry_range
                            or int(state.get('consecutive_scan_timeouts') or 0) > 0
                            or _file_switch_cooldown > 0
                        )
                        # 直播沿优先（P1-5）：只有在「直播增量期」才把 tail_lag 交给插件；
                        # 收尾 / 停止补扫路径保持既有语义（它们有各自的定向窗口与重置）。
                        _live_first_ok = bool(
                            _live_first_enabled()
                            and _valorant_incremental_rounds
                            and not (_finalize_pending or _finalize_started)
                            and not state.get('stop_tail_scan')
                        )
                        _tail_lag_for_plan = (
                            _continuous_tail_lag_sec(state, current_dur)
                            if _live_first_ok
                            else None
                        )
                        _plan_state = {
                            'mode': mode,
                            'last_analyzed': last_analyzed,
                            'tail_lag_sec': _tail_lag_for_plan,
                            'tick_count': _scan_counter,
                            'incremental_lookback': (
                                _VALORANT_INCREMENTAL_LOOKBACK_SEC
                                if _need_failed_lookback
                                else _VALORANT_STEADY_LOOKBACK_SEC
                            ),
                            # 吞吐历史 + 实际扫描周期：自适应追赶上限输入。
                            # effective_interval 只是轮询节拍，不能代表 Worker 的处理耗时。
                            'throughput_history': _continuous_throughput_history(state),
                            'kick_interval': effective_interval,
                            'scan_cycle_sec': float(
                                state.get('scan_cycle_sec')
                                or state.get('last_scan_wall_sec')
                                or effective_interval
                            ),
                        }
                        (
                            scan_range,
                            use_ocr_this_tick,
                            _scan_timeout,
                            full_rescan,
                            _scan_reason,
                        ) = _select_scan_window(
                            _analyzer,
                            _plan_state,
                            current_dur,
                            pressure,
                            _retry_range,
                            finalize=bool(_finalize_started or _finalize_pending),
                        )
                        # 直播沿优先（P1-5）：插件把本窗标成 live_first 时改写 reason，
                        # 供 worker 回传、主循环据此「不推进主游标」并重置 OCR 跨窗状态。
                        if bool(_plan_state.get('live_first')) and not (
                            _finalize_started or _finalize_pending
                        ):
                            _scan_reason = 'live_first'
                        if not (_finalize_started or _finalize_pending) and not full_rescan:
                            # 实时录制增量追赶单窗上限保护（<=120s）：防止窗口滚雪球导致单次扫描耗时几分钟卡死
                            if scan_range[1] - scan_range[0] > 120.0:
                                scan_range = (scan_range[0], round(scan_range[0] + 120.0, 3))
                                _scan_timeout = min(_scan_timeout, _window_scan_timeout(120.0, use_ocr=use_ocr_this_tick))
                            # 停止补扫定向窗口：直接向停止时刻冻结的 target 推进，单窗
                            # 上限 _STOP_TAIL_WINDOW_CAP_SEC（与全局单窗保护一致），不再
                            # 套用自适应追赶预算（90s cap），显著缩短停止收尾时长。
                            if (
                                state
                                and state.get('stop_tail_scan')
                                and not (_finalize_pending or _finalize_started)
                            ):
                                _stop_target_win = float(state.get('stop_tail_target') or 0.0)
                                if _stop_target_win > 0.0:
                                    _stop_end_win = min(
                                        _stop_target_win,
                                        scan_range[0] + _STOP_TAIL_WINDOW_CAP_SEC,
                                    )
                                    if _stop_end_win > scan_range[0] + 1.0:
                                        scan_range = (
                                            scan_range[0],
                                            round(_stop_end_win, 3),
                                        )
                                        _scan_timeout = min(
                                            _scan_timeout,
                                            _window_scan_timeout(
                                                _stop_end_win - scan_range[0],
                                                use_ocr=use_ocr_this_tick,
                                            ),
                                        )
                        if _finalize_started or _finalize_pending:
                            _fresh_finalize = bool(
                                state.get('finalization_full_rescan')
                                and not state.get('finalization_full_rescan_started')
                            )
                            _is_bcast = state.get('valorant_profile') == 'broadcast'
                            if _fresh_finalize:
                                _finalize_target = max(
                                    float(recorded_duration or 0.0),
                                    float(current_dur or 0.0),
                                )
                                _finalize_end = min(
                                    _finalize_target,
                                    _FINALIZATION_CHUNK_SEC,
                                )
                                scan_range = (0.0, _finalize_end)
                                use_ocr_this_tick = True
                                full_rescan = True
                                _scan_reason = 'finalize_full_chunk'
                                state['finalization_full_rescan_started'] = True
                                state['finalization_scan_cursor'] = 0.0
                                state['finalize_boundary_pass'] = bool(
                                    _finalize_end >= _finalize_target - _OCR_FINALIZE_TAIL_EPS
                                )
                                state['finalization_scan_started_at'] = time.time()
                                _scan_timeout = max(
                                    _scan_timeout,
                                    _finalize_scan_timeout(
                                        max(1.0, _finalize_end),
                                        attempt=_finalize_failures + 1,
                                        is_broadcast=_is_bcast,
                                    ),
                                )
                                # 保留 broadcast_pending_rounds 候选，避免重扫失败后已发现的回合丢失
                                _saved_pending = []
                                if isinstance(state.get('ocr_runtime_state'), dict):
                                    _saved_pending = list(state['ocr_runtime_state'].get('broadcast_pending_rounds') or [])
                                state['ocr_runtime_state'] = {}
                                if _saved_pending:
                                    state['ocr_runtime_state']['broadcast_pending_rounds'] = _saved_pending
                                if _finalization_job is not None:
                                    # 回写前从权威 state 重建，保留已覆盖账本
                                    _finalization_job = _finalization_job_from_state(state) or _finalization_job
                                    _finalization_job.source_path = str(video_path)
                                    _finalization_job.final_duration = max(
                                        _finalization_job.final_duration,
                                        _finalize_target,
                                    )
                                    _finalization_job.replace_pending_candidates(_saved_pending)
                                    state['finalization_job'] = _finalization_job.to_dict()
                                    save_finalization_job(
                                        _finalization_job.source_path,
                                        state['finalization_job'],
                                    )
                                _log.info(
                                    "持续分析启动 fresh full 收尾分片: room_id=%s, range=0-%.1fs, target=%.1fs, timeout=%ds",
                                    room_id,
                                    float(_finalize_end),
                                    float(_finalize_target),
                                    _scan_timeout,
                                )
                            elif state.get('finalization_full_rescan'):
                                # fresh full 的后续分片：按已覆盖游标向前推进，
                                # 保留重叠供 last_processed_ts/FSM 去重，避免再次
                                # 扫描 [0, target] 的单个黑盒任务。
                                _finalize_target = max(
                                    float(recorded_duration or 0.0),
                                    float(current_dur or 0.0),
                                )
                                _cursor = max(
                                    float(state.get('finalization_scan_cursor') or 0.0),
                                    float(last_analyzed or 0.0),
                                )
                                _fin_start = max(0.0, _cursor - _FINALIZATION_CHUNK_OVERLAP_SEC)
                                _fin_end = min(
                                    _finalize_target,
                                    _cursor + _FINALIZATION_CHUNK_SEC,
                                )
                                if _fin_end <= _cursor + 0.001:
                                    _fin_start = _cursor
                                    _fin_end = min(
                                        _finalize_target,
                                        _cursor + _FINALIZATION_CHUNK_SEC,
                                    )
                                scan_range = (_fin_start, _fin_end)
                                use_ocr_this_tick = True
                                full_rescan = True
                                _scan_reason = 'finalize_full_chunk'
                                state['finalize_boundary_pass'] = bool(
                                    _fin_end >= _finalize_target - _OCR_FINALIZE_TAIL_EPS
                                )
                                _scan_timeout = max(
                                    _scan_timeout,
                                    _finalize_scan_timeout(
                                        max(1.0, _fin_end - _fin_start),
                                        attempt=_finalize_failures + 1,
                                        is_broadcast=_is_bcast,
                                    ),
                                )
                                if _finalization_job is not None:
                                    _finalization_job.final_duration = max(
                                        _finalization_job.final_duration,
                                        _finalize_target,
                                    )
                                    state['finalization_job'] = _finalization_job.to_dict()
                                    save_finalization_job(
                                        _finalization_job.source_path,
                                        state['finalization_job'],
                                    )
                                _log.info(
                                    "持续分析继续 fresh full 收尾分片: room_id=%s, range=%.1f-%.1f, target=%.1f, boundary_pass=%s",
                                    room_id,
                                    float(_fin_start),
                                    float(_fin_end),
                                    float(_finalize_target),
                                    state['finalize_boundary_pass'],
                                )
                            else:
                                # 停录收尾：按 coverage ledger 的真实缺口逐片续扫，
                                # 每片最多 _FINALIZATION_CHUNK_SEC，避免整段尾部一次
                                # 黑盒扫描超时，也不再无条件从 last_analyzed 回退 120s
                                # 造成已覆盖区间被重复大范围扫描。
                                full_rescan = False
                                _finalize_target = max(
                                    float(recorded_duration or 0.0),
                                    float(current_dur or 0.0),
                                )
                                _real_gaps = uncovered_ranges_for_state(
                                    state,
                                    _finalize_target,
                                )
                                if _real_gaps:
                                    _gap_start = max(0.0, float(_real_gaps[0][0]))
                                    _gap_end = min(
                                        _finalize_target,
                                        float(_real_gaps[0][1]),
                                    )
                                    _fin_start = max(
                                        0.0,
                                        _gap_start - _FINALIZATION_CHUNK_OVERLAP_SEC,
                                    )
                                    _fin_end = min(
                                        _finalize_target,
                                        _gap_start + _FINALIZATION_CHUNK_SEC,
                                    )
                                    if _fin_end <= _gap_start + 0.001:
                                        _fin_start = _gap_start
                                        _fin_end = _gap_end
                                else:
                                    # coverage 账本无缺口但收尾 FSM 仍被触发时，只补扫
                                    # 最近一段小尾窗，避免整个历史被再次回扫。
                                    _fin_start = max(
                                        0.0,
                                        float(last_analyzed) - _FINALIZATION_CHUNK_OVERLAP_SEC,
                                    )
                                    _fin_end = min(
                                        _finalize_target,
                                        _fin_start + _FINALIZATION_CHUNK_SEC,
                                    )
                                if float(last_analyzed) > float(current_dur):
                                    _log.warning(
                                        "持续分析收尾游标越界，按尾部小窗收尾: room_id=%s, last_analyzed=%.1fs > dur=%.1fs",
                                        room_id,
                                        float(last_analyzed),
                                        float(current_dur),
                                    )
                                    _fin_start = max(
                                        0.0,
                                        float(current_dur) - _FINALIZATION_CHUNK_SEC,
                                    )
                                    _fin_end = float(current_dur)
                                state['finalize_boundary_pass'] = bool(
                                    _fin_end >= _finalize_target - _OCR_FINALIZE_TAIL_EPS
                                )
                                scan_range = (_fin_start, _fin_end)
                                use_ocr_this_tick = True
                                full_rescan = False
                                _scan_reason = 'finalize_tail'
                                _scan_timeout = max(
                                    _scan_timeout,
                                    _finalize_scan_timeout(
                                        max(1.0, float(scan_range[1]) - float(scan_range[0])),
                                        attempt=_finalize_failures + 1,
                                        is_broadcast=_is_bcast,
                                    ),
                                )
                                # 短尾续扫也重置 FSM，使重叠区间可以重新确认。
                                _rs = state.get('ocr_runtime_state')
                                if _rs is not None:
                                    _rs['last_processed_ts'] = _fin_start
                                    _rs.pop('combat_anchor', None)
                                    _rs.pop('combat_cand_ts', None)
                                    _rs.pop('last_timer', None)
                                    _rs.pop('last_timer_ts', None)
                                    _rs.pop('last_raw_timer', None)
                                    _rs.pop('last_raw_ts', None)
                                    _rs.pop('ocr_fsm', None)
                        else:
                            use_ocr_this_tick, scan_range = _apply_scan_budget_degrade(
                                state,
                                scan_range=scan_range,
                                last_analyzed=last_analyzed,
                                use_ocr=use_ocr_this_tick,
                            )
                            # 纯 OCR 粗扫的锚点读取（OCR）每帧执行；降级期外必须给足
                            # 覆盖双区域 OCR 的开销，避免超时→空窗。
                            _ocr_anchor_active = not (
                                int(state.get('ocr_degraded_remaining') or 0) > 0
                            )
                            _scan_timeout = _window_scan_timeout(
                                max(1.0, float(scan_range[1]) - float(scan_range[0])),
                                use_ocr=_ocr_anchor_active,
                            )
                            # 窗口不连续（直播沿插队 / 插队后回到游标回填）时必须重置
                            # OCR 跨窗状态：last_processed_ts 只增不减会把回填窗整段过滤
                            # 掉（「成功但零回合」+ 缺口被误标已覆盖），残留的开回合也会
                            # 把缺口两头拼成几千秒的假回合。
                            if _scan_reason == 'live_first':
                                _reset_ocr_runtime_for_noncontiguous_window(
                                    state, scan_range[0],
                                )
                                state['_ocr_state_noncontiguous'] = True
                            elif state.get('_ocr_state_noncontiguous'):
                                state['_ocr_state_noncontiguous'] = False
                                _reset_ocr_runtime_for_noncontiguous_window(
                                    state, scan_range[0],
                                )
                        if _should_skip_continuous_scan_kick(
                            state,
                            scan_range,
                            full_rescan=full_rescan,
                            use_ocr=use_ocr_this_tick,
                            finalize=bool(_finalize_started or _finalize_pending),
                        ):
                            continue
                        state['video_path'] = video_path
                        state['current_dur'] = current_dur
                        state['refine_with_ocr'] = use_ocr_this_tick
                        # 顶部 HUD 恒 1fps：ocr_sample_interval 不得作为降频旋钮
                        # （降低它会同时漏掉顶部计时器跳变与短横幅，伤回合边界证据）。
                        # 降本交给中央横幅哨兵间隔 center_sentinel_sec。
                        try:
                            _budget_ocr_iv = min(
                                1.0,
                                float(pressure.get('ocr_sample_interval', 1.0) or 1.0),
                            )
                        except (TypeError, ValueError):
                            _budget_ocr_iv = 1.0
                        state['ocr_sample_interval'] = _budget_ocr_iv
                        _lag_now_budget = max(
                            0.0, float(recorded_duration) - float(last_analyzed)
                        )
                        if _finalize_started or _finalize_pending:
                            state.setdefault('ocr_runtime_state', {})['center_sentinel_sec'] = 2.0
                        elif state.get('valorant_profile') == 'broadcast':
                            # 官方解说分支质量优先：长时间滞后也不放大中央哨兵间隔，
                            # 避免后续回合因中央横幅采样变稀疏导致边界/回合判定变差。
                            state.setdefault('ocr_runtime_state', {})['center_sentinel_sec'] = 4.0
                        elif _lag_now_budget > 180.0:
                            state.setdefault('ocr_runtime_state', {})['center_sentinel_sec'] = 8.0
                        elif _lag_now_budget > 60.0:
                            state.setdefault('ocr_runtime_state', {})['center_sentinel_sec'] = 6.0
                        else:
                            state.setdefault('ocr_runtime_state', {})['center_sentinel_sec'] = 4.0
                        # 质量优先：不再在 critical 奇数 tick 关掉 OCR
                        state['refine_with_ocr'] = use_ocr_this_tick
                        state['scan_range'] = scan_range
                        state['scan_in_sec'] = float(scan_range[0])
                        state['scan_out_sec'] = float(scan_range[1])
                        state['_scan_analyzed_before'] = float(last_analyzed)
                        state['_scan_recorded_before'] = float(recorded_duration)
                        state['full_rescan'] = full_rescan
                        state['scan_timeout'] = _scan_timeout
                        state['scan_requested'] = True
                        state['scan_phase'] = 'full' if full_rescan else 'incremental'
                        state['scan_reason'] = _scan_reason
                        _backlog_before = max(0.0, float(current_dur) - float(last_analyzed))
                        _planned_new_media = max(0.0, float(scan_range[1]) - float(last_analyzed))
                        _tp_hist = _continuous_throughput_history(state)
                        _tp_avg = round(sum(_tp_hist) / len(_tp_hist), 2) if _tp_hist else None
                        _scan_cycle = float(
                            state.get('scan_cycle_sec')
                            or state.get('last_scan_wall_sec')
                            or effective_interval
                        )
                        _planner_name = (
                            'timeout_retry'
                            if _scan_reason == 'timeout_retry'
                            else (
                                'plugin_adaptive'
                                if hasattr(_analyzer, 'plan_scan_window') and getattr(_analyzer.capabilities(), 'realtime_continuous', False)
                                else 'fallback_budget'
                            )
                        )
                        from lsc.analyzer.valorant_plugin import decide_backlog_policy
                        _bcast_cnt = len((state.get('ocr_runtime_state') or {}).get('broadcast_pending_rounds') or [])
                        _backlog_mode, _ = decide_backlog_policy(
                            _backlog_before, _tp_avg, _bcast_cnt,
                            source_profile=state.get('valorant_profile', 'pov'),
                        )
                        state['planner'] = _planner_name
                        state['planned_new_media_sec'] = round(_planned_new_media, 1)
                        state['backlog_sec'] = round(_backlog_before, 1)
                        state['audit_queue_depth'] = _bcast_cnt
                        state['backlog_mode'] = _backlog_mode
                        # 仅在真正提交 kick 后清除已取出的重试范围；失败时由
                        # _schedule_scan_timeout_retry 写入下一次更小的范围。
                        if state.get('retry_scan_range') is not None:
                            state['retry_scan_range'] = None
                        bridge.queue_broadcast({
                            'type': 'continuous_analysis_status',
                            'data': {
                                'running': True,
                                'room_id': room_id,
                                'target_room_ids': target_room_ids,
                                'mode': mode,
                                'analyzed_duration': last_analyzed,
                                'recorded_duration': state.get('recorded_duration', current_dur),
                                'confirmed_rounds': state.get('confirmed_rounds', 0),
                                'pending_rounds': state.get('pending_rounds', 0),
                                'analysis_stage': state.get('analysis_stage', '分析中'),
                                'total_highlights': len(all_highlights),
                                'phase': 'stopping' if (state.get('stop_requested') or state.get('stop_tail_scan')) else ('finalizing' if _finalize_started else 'running'),
                                'updated_at': time.time(),
                                'scan_mode': 'full' if full_rescan else 'incremental',
                                'scan_range': [scan_range[0], scan_range[1]],
                                'scan_timeout': _scan_timeout,
                                'full_rescan': full_rescan,
                                'refine_with_ocr': use_ocr_this_tick,
                                'progress': min(100.0, max(0.0, (last_analyzed / max(scan_range[1], 1.0)) * 100.0)),
                                'scan_phase': 'full' if full_rescan else 'incremental',
                                'scan_reason': _scan_reason,
                                'planner': _planner_name,
                                'live_first': bool(_scan_reason == 'live_first'),
                                'tail_lag_sec': (
                                    round(float(_tail_lag_for_plan), 1)
                                    if _tail_lag_for_plan is not None
                                    else None
                                ),
                                'backlog_sec': round(_backlog_before, 1),
                                'planned_new_media_sec': round(_planned_new_media, 1),
                                'effective_interval': effective_interval,
                                'scan_elapsed_sec': round(time.monotonic() - state.get('_scan_start_mono', time.monotonic()), 1) if state.get('scan_running') else 0,
                                'scan_running': state.get('scan_running', False),
                                'valorant_profile': state.get('valorant_profile'),
                            },
                        })
                        if not state.get('scan_running'):
                            if state.get('stop_tail_scan'):
                                with _analysis_jobs_lock:
                                    _continuous_tasks[room_id]['stop_tail_windows'] = int(
                                        _continuous_tasks[room_id].get('stop_tail_windows') or 0
                                    ) + 1
                            _log.info(
                                "持续分析 kick worker: room_id=%s, dur=%.0fs, range=%.1f-%.1f, reason=%s, backlog=%.1fs, new_media=%.1fs, throughput_avg=%s, cycle=%.1fs, planner=%s, OCR=%s, full=%s, finalize=%s",
                                room_id,
                                current_dur,
                                scan_range[0],
                                scan_range[1],
                                _scan_reason,
                                _backlog_before,
                                _planned_new_media,
                                _tp_avg,
                                _scan_cycle,
                                _planner_name,
                                use_ocr_this_tick,
                                full_rescan,
                                _finalize_started,
                            )
                # 每 tick 广播状态（含等待中），避免 UI 卡在 analyzed_duration /「等待新片段」
                # 高频 tick 广播不带全量 listed_clips（前端不消费，切片列表由 clip_queued 驱动）
                bridge.queue_broadcast({
                    'type': 'continuous_analysis_status',
                    'data': _build_continuous_status_payload(
                        state,
                        room_id=room_id,
                        recorded_duration=float(state.get('recorded_duration', current_dur) or 0.0),
                        analysis_stage=state.get('analysis_stage', '分析中'),
                        phase='stopping' if (state.get('stop_requested') or state.get('stop_tail_scan')) else ('finalizing' if _finalize_started else 'running'),
                        all_highlights=all_highlights,
                        last_analyzed=last_analyzed,
                        current_dur=current_dur,
                        include_listed=False,
                        effective_interval=effective_interval,
                    ),
                })
                # 录制停止收尾已在本 tick 前半段触发（避免 pressure continue 饿死）。
                # 这里仅处理「收尾中又重新开录」的取消。
                room_obj = manager.get_room(room_id)
                is_still_recording = bool(room_obj and getattr(room_obj, 'is_recording', False))
                if is_still_recording and (_finalize_pending or _finalize_started):
                    _finalize_pending = False
                    _finalize_started = False
                    _finalize_failures = 0
                    _recording_stop_ticks = 0
                    _finalization_job = None
                    with _analysis_jobs_lock:
                        if room_id in _continuous_tasks:
                            _continuous_tasks[room_id]['finalizing'] = False
                            _continuous_tasks[room_id]['finalization_job_id'] = None
                            _continuous_tasks[room_id]['finalization_job'] = None
                            _continuous_tasks[room_id]['finalization_full_rescan'] = False
                            _continuous_tasks[room_id]['finalization_full_rescan_started'] = False
                            _continuous_tasks[room_id]['finalization_scan_cursor'] = 0.0
                            _continuous_tasks[room_id]['finalize_boundary_pass'] = False
                            _continuous_tasks[room_id]['finalization_plan_ready'] = False
                    _log.info("持续分析收尾取消: 录制已恢复 room_id=%s", room_id)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _log.error("持续分析异常: room_id=%s, %s", room_id, exc, exc_info=True)
            # 立即标记任务为异常停止，避免清理期间 status handler 仍报告 running
            with _analysis_jobs_lock:
                if room_id in _continuous_tasks:
                    _continuous_tasks[room_id]['status'] = 'stopping'
                    _continuous_tasks[room_id]['cancelled'] = True
                    _continuous_tasks[room_id]['scan_abort'] = True
                    _continuous_tasks[room_id]['analysis_stage'] = '异常退出'
        finally:
            with _analysis_jobs_lock:
                stop_state = _continuous_tasks.get(room_id, {})
            if stop_state.get('status') == 'stopping' or stop_state.get('cancelled'):
                with _analysis_jobs_lock:
                    if room_id in _continuous_tasks:
                        _continuous_tasks[room_id]['scan_abort'] = True
            # 让 worker 通过 cancel_check 自行退出；不得 cancel 协程后提前释放 semaphore。
            if _worker_task and not _worker_task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.shield(_worker_task),
                        timeout=_SCAN_ABORT_GRACE_SEC,
                    )
                except asyncio.TimeoutError:
                    _log.warning(
                        "worker 未在 %.1fs 内退出，继续等待至硬上限 %.1fs: room_id=%s",
                        _SCAN_ABORT_GRACE_SEC,
                        _SCAN_ABORT_HARD_SEC,
                        room_id,
                    )
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(_worker_task),
                            timeout=_SCAN_ABORT_HARD_SEC,
                        )
                    except asyncio.TimeoutError:
                        _log.error(
                            "worker 硬超时仍未退出，强制释放任务槽: room_id=%s",
                            room_id,
                        )
                except asyncio.CancelledError:
                    pass
            # 边界精修是 worker 派生的后台 task，不能只等待粗扫 worker；
            # 否则停止后它仍可能占用唯一分析槽或把旧结果写回共享容器。
            _refine_task = stop_state.get('refine_task')
            if _refine_task is not None and not _refine_task.done():
                with _analysis_jobs_lock:
                    if room_id in _continuous_tasks:
                        _continuous_tasks[room_id]['refine_abort'] = True
                try:
                    await asyncio.wait_for(
                        asyncio.shield(_refine_task),
                        timeout=_SCAN_ABORT_GRACE_SEC,
                    )
                except asyncio.TimeoutError:
                    _log.warning(
                        "边界精修未在 %.1fs 内退出，继续等待至硬上限 %.1fs: room_id=%s",
                        _SCAN_ABORT_GRACE_SEC,
                        _SCAN_ABORT_HARD_SEC,
                        room_id,
                    )
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(_refine_task),
                            timeout=_SCAN_ABORT_HARD_SEC,
                        )
                    except asyncio.TimeoutError:
                        _log.error(
                            "边界精修硬超时仍未退出: room_id=%s",
                            room_id,
                        )
                except asyncio.CancelledError:
                    pass
            # 终态广播：按任务结束原因分流，避免模型故障/收尾失败被当成成功/idle
            _terminal_err = stop_state.get('terminal_error')
            _finalize_err = stop_state.get('finalize_error')
            _base_terminal = {
                'running': False,
                'room_id': room_id,
                'updated_at': time.time(),
            }
            if _terminal_err:
                bridge.queue_broadcast({
                    'type': 'continuous_analysis_status',
                    'data': {
                        **_base_terminal,
                        'phase': 'error',
                        'status': 'error',
                        'error': _terminal_err,
                        'analysis_stage': '视觉模型不可用',
                        'total_highlights': len(all_highlights),
                    },
                })
            elif _finalize_err:
                bridge.queue_broadcast({
                    'type': 'continuous_analysis_status',
                    'data': {
                        **_base_terminal,
                        'phase': 'error',
                        'status': 'error',
                        'error': _finalize_err,
                        'analysis_stage': '收尾失败',
                        'total_highlights': len(all_highlights),
                        # 收尾超时/扫描失败放弃（非终端模型错误）：pending 候选已落盘，
                        # 前端据此权威标记渲染“恢复收尾”按钮（调 resume_continuous_finalization）。
                        'finalization_recoverable': True,
                        'finalization_state': 'checkpoint_saved',
                        'audit_delivery_gap': stop_state.get('audit_delivery_gap', 0),
                        'finalization_job_id': stop_state.get('finalization_job_id'),
                    },
                })
            elif stop_state.get('completed'):
                bridge.queue_broadcast({
                    'type': 'continuous_analysis_status',
                    'data': {
                        **_base_terminal,
                        'phase': 'completed',
                        'status': 'completed',
                        'analysis_stage': '已完成',
                        'total_highlights': len(all_highlights),
                    },
                })
            else:
                bridge.queue_broadcast({
                    'type': 'continuous_analysis_status',
                    'data': {
                        **_base_terminal,
                        'phase': 'idle',
                        'status': 'idle',
                        # 立即停止（仅停止分析）不产生 completed 收尾态；显式给出
                        # idle/finalization_state，前端才能据此触发“当前已入列切片”的草稿。
                        'finalization_state': 'idle',
                        'coverage_complete': bool(stop_state.get('coverage_complete', False)),
                        'audit_delivery_gap': stop_state.get('audit_delivery_gap', 0),
                        'pending_queue_depth': stop_state.get('audit_queue_depth', 0),
                        'target_room_ids': stop_state.get('target_room_ids') or [],
                    },
                })
            # C1：pop 之前把终态权威快照留下。收尾完成后用户随时可能导出/生成草稿，
            # 此时任务态已不在，只有 sidecar 可读；sidecar 可能落后于扫描通路
            # （本例 20:37 的文件 vs 20:43 的结论），没有快照就会把已定稿切片改回 pending。
            _preserve_authority_snapshot(room_id, stop_state)
            with _analysis_jobs_lock:
                _continuous_tasks.pop(room_id, None)
            _log.info("持续分析已停止: room_id=%s, 累计 %d 段高光", room_id, len(all_highlights))
    async def _export_and_broadcast(
        room_id, main_room_id, target_room_ids, manager, bridge,
        all_highlights, new_hl, video_path, mode,
    ) -> None:
        """导出 + 广播（公共逻辑，从原 loop 提取）"""
        mapped_highlights_by_room: dict[str, list[dict[str, Any]]] = {}
        mapping_fallback = False
        mapping_error = ""
        # wait_for_file=True 内部 time.sleep 轮询最长 8s，必须放 executor，
        # 否则整个 WS 事件循环冻结、所有房间消息停摆
        ok, error, main_room_for_map, target_rooms_for_map = await asyncio.get_running_loop().run_in_executor(
            _bridge_executor,
            lambda: _validate_synced_analysis_targets(
                manager, main_room_id, target_room_ids, wait_for_file=True,
            ),
        )
        if ok and main_room_for_map is not None:
            mapped_highlights_by_room = _map_highlights_by_room(
                all_highlights, main_room_for_map, target_rooms_for_map,
            )
            # 映射成功，清除错误（P3: 多房间同步详细错误）
            with _analysis_jobs_lock:
                if room_id in _continuous_tasks:
                    _continuous_tasks[room_id].pop('mapping_error', None)
        else:
            fallback_main_room = manager.get_room(main_room_id)
            fallback_path = (
                getattr(fallback_main_room, "record_output_path", "")
                if fallback_main_room is not None
                else ""
            )
            if fallback_main_room is not None and fallback_path and os.path.isfile(fallback_path):
                main_room_for_map = fallback_main_room
                target_rooms_for_map = [fallback_main_room]
        if not ok and main_room_for_map is not None:
            _log.warning("持续分析同步映射回退到主房间: %s", error)
            mapping_fallback = True
            mapping_error = error or "同步映射校验失败"
            mapped_highlights_by_room = _map_highlights_by_room(
                all_highlights, main_room_for_map, [main_room_for_map],
            )
            # 保存详细错误到 task state（P3: 多房间同步详细错误）
            with _analysis_jobs_lock:
                if room_id in _continuous_tasks:
                    _continuous_tasks[room_id]['mapping_error'] = mapping_error
        for idx, hl in enumerate(new_hl):
            bridge.queue_broadcast({
                'type': 'highlight_stream',
                'data': {
                    'room_id': room_id, 'main_room_id': main_room_id,
                    'highlight': hl, 'index': idx,
                    'total_in_round': len(new_hl), 'round_total': len(all_highlights),
                },
            })
        try:
            bridge.queue_broadcast({
                'type': 'continuous_highlights',
                'data': {
                    'room_id': room_id, 'main_room_id': main_room_id,
                    'target_room_ids': target_room_ids,
                    'highlights': all_highlights, 'new_count': len(new_hl),
                    'total': len(all_highlights),
                    'mapped_highlights_by_room': mapped_highlights_by_room,
                    'mapping_fallback': mapping_fallback,
                    'error': mapping_error if mapping_fallback else None,
                },
            })
        except Exception as exc:
            _log.warning("广播持续分析高光失败: %s", exc)
        # 非 Valorant 回合（scene/generic）：与 Valorant 一致，仅 list_only 入列待确认，
        # 禁止 defer→flush 自动 FFmpeg 导出（用户须确认后再导出）。
        if mode != 'valorant_round':
            try:
                if mapped_highlights_by_room and main_room_for_map is not None and target_rooms_for_map:
                    _auto_preset_generic = load_settings().get('appSettings', {}).get('default_export_preset', '')
                    for target_rid, hls in mapped_highlights_by_room.items():
                        if not hls:
                            continue
                        target_room = next(
                            (r for r in target_rooms_for_map if getattr(r, 'room_id', '') == target_rid),
                            None,
                        )
                        if target_room:
                            await _auto_export_highlights(
                                main_room_for_map,
                                [target_room],
                                hls,
                                job_prefix=f"auto-{int(time.time() * 1000)}",
                                preset_id=_auto_preset_generic,
                                defer_export=True,
                                confirm_status='pending',
                                list_only=True,
                            )
            except Exception as exc:
                _log.warning("持续分析入列失败: %s", exc)
        if video_path:
            with _analysis_jobs_lock:
                stop_state = _continuous_tasks.get(room_id, {})
            # 终态落盘前再次过滤 rejected tombstone，防止强停/收尾路径把已拒绝
            # 候选写回 analysis sidecar 并在恢复导出时复活。
            _rejected_keys = set((stop_state or {}).get('rejected_round_keys') or {})
            if _rejected_keys:
                all_highlights = [
                    item for item in all_highlights
                    if _valorant_round_key(item) not in _rejected_keys
                ]
            _t0 = float(
                stop_state.get("_session_t0")
                or stop_state.get("_scan_start_mono")
                or time.monotonic()
            )
            # C3：落盘路径必须跟住归档改名。现场 20:38:42 录像改名（sidecar 同步改名），
            # 20:39:27 这次落盘仍写回旧名 `…_录制中.analysis.json`，归档文件的 sidecar
            # 被冻在改名前的 20:37 快照（缺 round-000135），导出时 135 被判"不在权威集合"。
            _save_path = _sync_analysis_save_path(manager, room_id, video_path)
            save_analysis_results(
                _save_path, room_id, mode, all_highlights,
                analysis_time_sec=max(0.0, time.monotonic() - _t0),
            )
    # ── 切片精修 handlers ──────────────────────────────────────────
    _clip_refine_state: dict[str, dict[str, Any]] = {}  # { round_key: { status, start, end, room_ids } }
    @server.on('delete_clip')
    async def handle_delete_clip(data):
        """删除已入列切片：从权威快照移除并记 tombstone，防止 OCR upsert 复活。"""
        room_id = data.get('room_id', '')
        round_key = data.get('round_key', '') or data.get('clip_id', '')
        if not room_id or not round_key:
            return {'success': False, 'error': 'room_id 与 round_key 均不能为空'}
        listed_key = f"{room_id}:{round_key}"
        removed = False
        with _analysis_jobs_lock:
            if listed_key in _listed_clip_ids:
                _listed_clip_ids.pop(listed_key, None)
                removed = True
            _listed_clip_bounds.pop(listed_key, None)
            _bounded_clip_key_add(_deleted_clip_keys, listed_key)
            for task_state in _continuous_tasks.values():
                snapshots = task_state.get("listed_clips")
                if snapshots and listed_key in snapshots:
                    snapshots.pop(listed_key, None)
            for job_state in _analysis_jobs.values():
                snapshots = job_state.get("listed_clips")
                if snapshots and listed_key in snapshots:
                    snapshots.pop(listed_key, None)
        # 解除精修冻结与残留状态，避免引用已删切片（room 作用域 + 裸键兼容）
        with _refined_round_keys_lock:
            _refined_round_keys.discard(f"{room_id}:{round_key}")
            _refined_round_keys.discard(round_key)
        _clip_refine_state.pop(round_key, None)
        _log.info("删除切片: room=%s, round_key=%s, removed=%s", room_id, round_key, removed)
        return {'success': True, 'removed': removed}
    # ── 职责域子模块注册（拆分自 room_handler，保持 WebSocket 路由不变）──
    # 这里刻意用函数级 import：子模块与 room_handler 互相引用，提到模块级会成环。
    # 与 CLAUDE.md §11.4 禁止的"每个处理器各自在函数体内 import"不是一回事。
    from handlers.credential_handlers import register_credential_handlers
    register_credential_handlers(server, log=_log)
    from handlers.selfcheck_handlers import register_selfcheck_handlers
    register_selfcheck_handlers(
        server,
        log=_log,
        validate_url=_room_url_shape,
    )
    from handlers.alignment_handlers import register_alignment_handlers
    register_alignment_handlers(
        server,
        bridge=bridge,
        manager=manager,
        broadcast_rooms=_broadcast_rooms,
        bridge_executor=_bridge_executor,
        recording_executor=_recording_executor,
    )
    from handlers.recording_handlers import register_recording_handlers
    register_recording_handlers(
        server,
        bridge=bridge,
        manager=manager,
        broadcast_rooms=_broadcast_rooms,
        bridge_executor=_bridge_executor,
        recording_executor=_recording_executor,
        repair_executor=_repair_executor,
        recording_semaphore=_recording_semaphore,
        recording_starting=_recording_starting,
        recording_wait_queue=_recording_wait_queue,
        recording_history=recording_history,
        recording_history_lock=_recording_history_lock,
        max_recording_history=_MAX_RECORDING_HISTORY,
        save_recording_history=_save_recording_history,
        load_settings=load_settings,
        expand_user_path=_expand_user_path,
        reattach_shared_preview=_reattach_shared_preview_after_recording_start,
        # RISK-017（后端侧）：新录制 epoch 开跑时清除旧流遗留的 MSE 背压暂停
        clear_mse_push_paused=_clear_mse_push_paused,
    )
    from handlers.export_handlers import get_queue_export, register_export_handlers
    register_export_handlers(
        server,
        bridge=bridge,
        manager=manager,
        bridge_executor=_bridge_executor,
        load_settings=load_settings,
        expand_user_path=_expand_user_path,
        purge_stale_analysis_jobs=_purge_stale_analysis_jobs,
        ext_export_jobs=export_jobs,
        ext_export_jobs_lock=_export_jobs_lock,
        ext_export_cancelled_jobs=_export_cancelled_jobs,
    )
    # 全局唯一导出入队入口（原 room_handler 旧导出管道已删除，避免双队列并发突破
    # export_max_concurrent 上限）：所有路径（手动 export_clip / export_clip_by_id /
    # AI 自动导出 / 延后导出）统一走 handlers.export_handlers 的队列与 semaphore
    # semaphore 替换仍由 export_handlers 在 _export_queue.empty() 且无在途任务时保护。
    queue_export = get_queue_export()
    from handlers.analysis_handlers import register_analysis_handlers
    register_analysis_handlers(
        server,
        bridge=bridge,
        manager=manager,
        bridge_executor=_bridge_executor,
        ai_executor=_ai_executor,
        analysis_thread_semaphore=_analysis_thread_semaphore,
        load_settings=load_settings,
        safe_float=safe_float,
        analyze_scene_or_rounds=_analyze_scene_or_rounds,
        validate_synced_analysis_targets=_validate_synced_analysis_targets,
        continuous_analysis_loop=_continuous_analysis_loop,
        auto_export_highlights=_auto_export_highlights,
        build_continuous_status_payload=_build_continuous_status_payload,
        map_highlight_to_room=_map_highlight_to_room,
        analysis_jobs=_analysis_jobs,
        analysis_jobs_lock=_analysis_jobs_lock,
        continuous_tasks=_continuous_tasks,
        refined_round_keys=_refined_round_keys,
        refined_round_keys_lock=_refined_round_keys_lock,
    )
    # ── TimelineContext 集成（已抽离至 handlers.timeline_handlers）──
    register_timeline_handlers(server, bridge=bridge, manager=manager, queue_export=queue_export)
    from handlers.jianying_handlers import register_jianying_handlers
    register_jianying_handlers(
        server,
        bridge=bridge,
        manager=manager,
        load_settings=load_settings,
        # 权威注册表必须注入：默认空 dict 会让 listed_clips 权威补全与终态快照
        # 静默失效（草稿只剩 sidecar 回落，105 那类"已定稿却丢"就是这么丢的）。
        continuous_tasks=_continuous_tasks,
        analysis_jobs=_analysis_jobs,
        authority_snapshots=_last_authority_snapshots,
    )
    # 新客户端连接时由 on_connect 推送当前内存房间（不再从磁盘恢复）
