"""TimelineContext / ClipSnapshot 相关 WS handlers（从 room_handler 抽离）。

仅搬迁，不重构业务逻辑。依赖通过 register_timeline_handlers 参数注入，
保持与原 room_handler 内闭包实现完全一致的行为。

注册形态：room_handler.register_room_handlers 末尾调用
    register_timeline_handlers(server, bridge=bridge, manager=manager, queue_export=queue_export)
"""
from __future__ import annotations

import logging
import os
import threading
import weakref
from typing import Any
from uuid import uuid4

from lsc.core.services.timeline_service import get_timeline_service

_log = logging.getLogger('lsc.handlers')


def timeline_to_dict(ctx) -> dict[str, Any]:
    """将 TimelineContext 序列化为与 get_timeline 同构的 dict。"""
    return {
        'timeline_id': ctx.timeline_id,
        'reference_room_id': ctx.reference_room_id,
        'preview_ready': ctx.preview_ready,
        'clip_ready': ctx.clip_ready,
        'created_at': ctx.created_at,
        'room_snapshots': {
            rid: {
                'room_id': s.room_id,
                'preview_epoch_id': s.preview_epoch_id,
                'recording_id': s.recording_id,
                'preview_to_common_delta': s.preview_to_common_delta,
                'recording_to_common_delta': s.recording_to_common_delta,
                'align_confidence': s.align_confidence,
                'media_start_mono': s.media_start_mono,
            }
            for rid, s in ctx.room_snapshots.items()
        },
    }


# register_timeline_handlers 可能被多次调用（测试、热重载）：每个 (TimelineService, bridge)
# 组合只允许注册一个 context 广播回调。否则同一 clip_ready 变化会广播多条
# timeline_updated，且旧 bridge 的回调会被永久钉在 service 上。以 service 为弱键：
# service 被回收时条目一起消失，测试之间不互相污染。
_context_broadcast_listeners: weakref.WeakKeyDictionary[Any, dict[int, Any]] = (
    weakref.WeakKeyDictionary()
)
_context_listener_lock = threading.Lock()


def _ensure_context_listener(timeline_svc: Any, bridge: Any) -> None:
    """注册 clip_ready 变化 → timeline_updated 广播（幂等）。"""
    with _context_listener_lock:
        by_bridge = _context_broadcast_listeners.setdefault(timeline_svc, {})
        # 值里的回调持有 bridge 强引用，所以 id(bridge) 在其存活期间不会被复用。
        if id(bridge) in by_bridge:
            return

        def _on_context_changed(ctx: Any) -> None:
            try:
                bridge.queue_broadcast({
                    'type': 'timeline_updated',
                    # 与 timeline_ready 同构：整份 TimelineContext 包在 timeline 键下
                    'data': {'timeline': timeline_to_dict(ctx)},
                })
            except Exception as exc:
                _log.debug("broadcast timeline_updated 失败: %s", exc)

        timeline_svc.add_context_listener(_on_context_changed)
        by_bridge[id(bridge)] = _on_context_changed


def register_timeline_handlers(server, *, bridge, manager, queue_export) -> None:
    """注册 timeline / clip snapshot / export_clip_by_id / get_timeline handlers。

    Args:
        server: WebSocket server（提供 .on / .broadcast）。
        bridge: 跨线程消息桥（提供 .queue_broadcast）。
        manager: RoomOrchestrator（用于 export_clip_by_id 读取房间录制文件）。
        queue_export: room_handler 内的统一导出入队协程。
    """
    timeline_svc = get_timeline_service()

    def _on_timeline_invalidated(timeline_id: str, reason: str) -> None:
        try:
            bridge.queue_broadcast({
                'type': 'timeline_invalidated',
                'data': {'timeline_id': timeline_id, 'reason': reason},
            })
        except Exception as exc:
            _log.debug("broadcast timeline_invalidated 失败: %s", exc)

    timeline_svc.add_invalidate_listener(_on_timeline_invalidated)
    # 录制首次就绪（clip_ready False→True）时广播最新上下文；前端据此刷新
    # 对齐时刻缓存的 clip_ready，不再被本地预检误拦。
    _ensure_context_listener(timeline_svc, bridge)

    # ── create_clip_snapshot handler ──
    @server.on('create_clip_snapshot')
    async def handle_create_clip_snapshot(data):
        """一次把公共入出点原子映射到全部目标房间。

        任一路越界或时钟不可用则整组返回 RANGE_UNAVAILABLE。
        clip_ready=false 时拒绝（CLIP_NOT_READY），禁止无录制 ID 宣称精确切片。
        """
        timeline_id = data.get('timeline_id')
        common_start = float(data.get('common_start', 0))
        common_end = float(data.get('common_end', 0))
        target_room_ids = data.get('target_room_ids', [])
        source = data.get('source', 'manual')
        source_highlight_id = data.get('source_highlight_id', '')

        if not timeline_id:
            return {'success': False, 'error': 'timeline_id is required'}
        if not target_room_ids:
            return {'success': False, 'error': 'target_room_ids is required'}

        ctx = timeline_svc.get_timeline(timeline_id)
        if ctx is None:
            return {'success': False, 'error': 'timeline not found or expired'}
        if not ctx.clip_ready:
            return {
                'success': False,
                'error': 'CLIP_NOT_READY',
                'message': '对齐可用但录制尚未就绪，请确认各房间正在录制后再添加精确切片',
            }

        shared_group_id = f"group_{timeline_id[:8]}_{uuid4().hex[:8]}"
        created_clip_ids: list[str] = []
        clips = []
        for room_id in target_room_ids:
            snap = timeline_svc.create_clip_snapshot(
                timeline_id, room_id, common_start, common_end,
                source=source, source_highlight_id=source_highlight_id,
                clip_group_id=shared_group_id,
            )
            if snap is None:
                for cid in created_clip_ids:
                    timeline_svc.delete_clip_snapshot(cid)
                return {
                    'success': False,
                    'error': 'RANGE_UNAVAILABLE',
                    'failed_room': room_id,
                }
            created_clip_ids.append(snap.clip_id)
            clips.append({
                'clip_id': snap.clip_id,
                'clip_group_id': snap.clip_group_id,
                'room_id': snap.room_id,
                'recording_id': snap.recording_id,
                'common_start': snap.common_start,
                'common_end': snap.common_end,
                'recording_start_sec': snap.recording_start_sec,
                'recording_end_sec': snap.recording_end_sec,
                'source': snap.source,
            })

        return {'success': True, 'clips': clips}

    # ── export_clip 支持 clip_id 模式 ──
    @server.on('export_clip_by_id')
    async def handle_export_clip_by_id(data):
        """通过 clip_id 导出切片 — 后端通过 recording_id 找到受信任文件。"""
        clip_id = data.get('clip_id')
        if not clip_id:
            return {'success': False, 'error': 'clip_id is required'}

        snap = timeline_svc.get_clip_snapshot(clip_id)
        if snap is None:
            return {'success': False, 'error': 'clip not found or expired'}

        # 计算时间映射（需要 manager/room 访问，在当前线程执行）
        room = manager.get_room(snap.room_id)
        if room is None:
            return {'success': False, 'error': '房间不存在'}
        if room.recording_id != snap.recording_id:
            return {'success': False, 'error': '录制文件已变化，请重新创建切片'}
        if not (
            (getattr(room, 'record_manifest_path', '') and os.path.isfile(room.record_manifest_path))
            or (getattr(room, 'record_output_path', '') and os.path.isfile(room.record_output_path))
        ):
            return {'success': False, 'error': '该房间没有录制文件'}

        content_offset = getattr(room, 'content_offset', 0.0)
        # 入队时冻结 content_offset 快照，避免导出排队期间重对齐改变历史切片
        snap_content_offset = float(content_offset or 0.0)
        ctx = timeline_svc.get_timeline(snap.timeline_id)
        if snap.recording_start_sec is not None and snap.recording_end_sec is not None:
            # ClipSnapshot 创建时已冻结录制轴坐标；即使 TimelineContext 已失效，
            # 也必须沿用这份坐标，不能用房间当前 mark/offset 重新解释旧切片。
            export_start = max(0.0, float(snap.recording_start_sec))
            export_end = max(0.0, float(snap.recording_end_sec))
        elif ctx is not None and snap.room_id in ctx.room_snapshots:
            rec_delta = ctx.room_snapshots[snap.room_id].recording_to_common_delta
            export_start = max(0.0, snap.common_start - rec_delta)
            export_end = max(0.0, snap.common_end - rec_delta)
        else:
            # 兼容旧手工构造的 snapshot：上下文失效后没有可信的录制轴映射，
            # 宁可拒绝精确导出，也不能拿当前房间标记拼出错误切片。
            return {
                'success': False,
                'error': '时间轴上下文已失效，无法精确映射旧切片，请重新创建切片',
            }

        jid = f"clip-{clip_id[:8]}"

        result = await queue_export(
            snap.room_id, export_start, export_end,
            label=data.get('label', 'clip'),
            preset_id=data.get('preset_id', ''),
            source=snap.source or data.get('source', 'manual'),
            job_id=jid,
            content_offset=snap_content_offset,
            # export_start/end 已在上面按 ClipSnapshot 的公共轴快照换算成
            # 录制文件坐标；统一队列不得再次套用 preview latency/offset。
            pre_mapped=True,
        )

        if result.get('error'):
            return {'success': False, 'error': result['error']}

        return {
            'success': True,
            'clip_id': clip_id,
            'job_id': result['job_id'],
            'queued': True,
            'export_start': result.get('export_start', export_start),
            'export_end': result.get('export_end', export_end),
            'precision': result.get('precision', 'exact'),
        }

    # ── get_timeline handler ──
    @server.on('get_timeline')
    async def handle_get_timeline(data):
        """返回当前 TimelineContext（按 timeline_id 或 room_id 查询）。"""
        timeline_id = data.get('timeline_id')
        room_id = data.get('room_id')
        if timeline_id:
            ctx = timeline_svc.get_timeline(timeline_id)
        elif room_id:
            ctx = timeline_svc.get_active_timeline_for_room(room_id)
        else:
            return {'success': False, 'error': 'timeline_id or room_id is required'}
        if ctx is None:
            return {'success': False, 'error': 'timeline not found or expired'}
        return {'success': True, 'timeline': timeline_to_dict(ctx)}
