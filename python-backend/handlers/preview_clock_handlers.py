"""`seek` / `set_preview_clock` WebSocket handlers（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_preview_clock_handlers` 注入。

## `set_preview_clock` 为什么值得单独一个模块

它是 CLAUDE.md §5.3「预览轴锚点」的唯一写入点：前端发
`video.currentTime` + `Date.now()`，后端用**同一台机器的 monotonic 时钟**
换算录制文件已运行时长，得到 `preview_local = recording_local + delta`。
该映射只在当前 `recording_id` / `preview_epoch_id` 内有效。

老实现直接拿 `currentTime` 与 `recording_start_mono` 做差，于是 MSE 流的
任意基座（数百~数千秒）被当成真实偏移，导致导出错位。锚点四项
（`recording_to_preview_delta` / `preview_clock_epoch_id` /
`preview_clock_anchor_mono` / `preview_clock_anchor_time`）必须**一起写**，
缺一个下游就退化成纯相对偏移。

九条拒绝原因全部被前端消费，任何一条改名或改判据都会让校准悄悄失效。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from lsc.utils.coerce import safe_float

_log = logging.getLogger('lsc.handlers')


def register_preview_clock_handlers(
    server,
    *,
    bridge_executor,
    bridge,
    manager,
    recording_media_start: Callable[[object], float],
    epoch_ms_to_mono: Callable[[float], float],
    compute_recording_to_preview_delta: Callable[[float, float, float], float],
    max_sample_age_sec: float,
    max_abs_delta_sec: float,
) -> None:
    """注册 `seek` / `set_preview_clock`。

    Args:
        server: WebSocket server（提供 `.on`）。
        bridge_executor: 编排线程池。
        bridge: 桥接对象（`bridge.manager.call`）。
        manager: `RoomOrchestrator`。
        recording_media_start: 录制轴真实媒体起点（旧会话回退进程启动时间）。
        epoch_ms_to_mono: 前端 `Date.now()` 毫秒 → 后端 `time.monotonic()`。
        compute_recording_to_preview_delta: 计算 delta。
        max_sample_age_sec: 样本最大允许时延（超过判 `stale_sample`）。
        max_abs_delta_sec: `|delta|` 上限（超过判 `delta_out_of_range`）。
    """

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

        success = await asyncio.get_running_loop().run_in_executor(
            bridge_executor, lambda: bridge.manager.call(_seek),
        )
        return {'success': bool(success)}

    @server.on('set_preview_clock')
    async def handle_set_preview_clock(data):
        """记录直播 MSE 当前 epoch 的录制轴→预览轴映射。

        前端同时发送 `video.currentTime` 与 `Date.now()`；后端用同一台机器的
        monotonic 时钟换算录制文件已运行时长，从而得到不依赖固定延迟的映射。
        该映射只在当前 `recording_id` / `preview_epoch_id` 内有效。
        """
        room_id = str(data.get('room_id') or '').strip()
        preview_epoch_id = str(data.get('preview_epoch_id') or '').strip()
        preview_time = safe_float(data.get('preview_current_time'), -1.0)
        sample_epoch_ms = safe_float(data.get('sample_epoch_ms'), 0.0)
        if not room_id:
            return {'success': False, 'error': 'room_id is required'}
        if preview_time < 0.0 or sample_epoch_ms <= 0.0:
            return {
                'success': False, 'room_id': room_id,
                'accepted': False, 'reason': 'invalid_sample',
            }
        now_epoch = time.time()
        sample_age = now_epoch - sample_epoch_ms / 1000.0
        if abs(sample_age) > max_sample_age_sec:
            return {
                'success': False, 'room_id': room_id,
                'accepted': False, 'reason': 'stale_sample',
            }
        sample_mono = epoch_ms_to_mono(sample_epoch_ms)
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
            recording_start = recording_media_start(room)
            if recording_start <= 0.0:
                return {'accepted': False, 'reason': 'recording_clock_unavailable'}
            recording_elapsed = sample_mono - recording_start
            if recording_elapsed < -5.0:
                return {'accepted': False, 'reason': 'sample_before_recording'}
            delta = compute_recording_to_preview_delta(
                preview_time,
                sample_mono,
                recording_start,
            )
            if abs(delta) > max_abs_delta_sec:
                return {'accepted': False, 'reason': 'delta_out_of_range'}
            actual_epoch = current_epoch or preview_epoch_id
            # 四个锚点字段必须一起写：缺一个下游就退化成纯相对偏移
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
            bridge_executor,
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
