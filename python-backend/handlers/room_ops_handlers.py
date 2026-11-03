"""房间标记 / 预览播放控制 / 系统统计 WebSocket handlers（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_room_ops_handlers` 参数注入，
与原 `room_handler` 内闭包实现逐行等价 —— 这是 MNT-01 的要求：
每拆一块之前先补特征测试，拆完测试必须**原样通过**。

覆盖的消息：

| 消息 | 作用 |
|---|---|
| `set_mark_in` / `set_mark_out` | 入/出点标记（含 wallclock 捕获与删除语义） |
| `toggle_play_pause` | 预览播放/暂停 |
| `get_disk_usage` | 磁盘余量 |
| `get_system_stats` | 系统资源快照（含 §7.4 统一诊断载荷） |
| `start_recording_review` / `close_recording_review` | 方案 A 之后的声明式弃用桩 |

## 两条容易改错的口径

1. **wallclock 捕获**（`set_mark_in/out`）：
   - `live=True`（默认，实时按键）→ 未显式传 `wallclock` 时取 `time.monotonic()`；
   - `live=False`（时间线拖动）→ **不捕获**，导出时走降级路径；
   - `time: null`（删除标记）→ 连 wallclock 一起清空。
   三者混淆会让导出切错位置或多等 2 秒（降级路径的 `preview_latency`）。

2. **删除标记用 `time_value is None and 'time' in data`**，不是 `time_value is None`：
   前端不传 `time` 字段时表示"取当前位置"，传 `null` 才是删除。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from handlers.room_utils import expand_user_path
from lsc.utils.error_messages import humanize_error

_log = logging.getLogger('lsc.handlers')


def register_room_ops_handlers(
    server,
    *,
    bridge,
    manager,
    broadcast_rooms: Callable[..., None],
    bridge_executor,
    get_current_pos: Callable[[Any], float],
    system_stats_extra: Callable[..., dict],
    collect_system_stats: Callable[..., dict],
    get_disk_usage_info: Callable[[], dict],
    load_settings: Callable[[], dict],
) -> None:
    """注册标记 / 播放控制 / 系统统计 handlers。

    Args:
        server: WebSocket server（提供 `.on`）。
        bridge: 桥接对象（读 `bridge.manager`）。
        manager: `RoomOrchestrator`。
        broadcast_rooms: 广播 `rooms_updated`（带节流的闭包）。
        bridge_executor: 编排线程池。
        get_current_pos: 读取房间当前播放/录制位置。
        system_stats_extra: §7.4 统一诊断载荷构造点。
        collect_system_stats: 资源采样（带 `extra` 参数）。
        get_disk_usage_info: 输出目录磁盘余量（定义在 room_handler，含建目录副作用）。
        load_settings: 设置读取（测试可替换）。
    """

    # ── 废弃桩（方案 A，2026-09-11）──────────────────────────────
    @server.on('start_recording_review')
    async def handle_start_recording_review(data):
        """已废弃：回看不再经后端流通道。

        保留声明式桩，避免旧前端版本误用后**静默失败**：回看 = 前端直接播本地
        录制文件（录制中用 `record_output_path` 同目录的 `.dvr.mp4` 镜像，
        否则用 `record_output_path`）。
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
        """已废弃：退出回看改为前端本地通道切换，后端无状态可清。"""
        _log.info(
            "close_recording_review 已废弃（回看改前端本地文件播放）: room_id=%s",
            (data or {}).get('room_id'),
        )
        return {
            'success': False,
            'error': 'deprecated: use local file playback',
            'room_id': (data or {}).get('room_id'),
        }

    # ── 预览静音 ───────────────────────────────────────────────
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
                bridge_executor,
                lambda: bridge.manager.call(manager.set_preview_muted, room_id, muted),
            )
        except Exception as exc:
            _log.warning("设置静音失败: room_id=%s, error=%s", room_id, exc)
            return {'success': False, 'error': humanize_error(str(exc)), 'room_id': room_id}
        broadcast_rooms(force=True)
        return {'success': True, 'room_id': room_id}

    # ── 入/出点标记 ─────────────────────────────────────────────
    def _resolve_wallclock(data: dict, live: bool) -> float | None:
        """按「显式传入 > live 取 monotonic > 拖动不取」的优先级解析 wallclock。"""
        wallclock_val = data.get('wallclock')
        if wallclock_val is not None:
            return float(wallclock_val)
        return time.monotonic() if live else None

    async def _apply_mark(data, *, field: str, wallclock_field: str):
        """`set_mark_in` / `set_mark_out` 的共用实现。

        （抽出共用体是因为两份代码此前是逐字复制的 —— 包括那三处 wallclock
        判据。保留两条独立消息名，避免前端改动。）
        """
        room_id = data.get('room_id')
        if not room_id:
            return {'error': 'room_id is required'}
        time_value = data.get('time')
        live = data.get('live', True)
        # 删除标记（time: null）不需要 wallclock
        is_delete = time_value is None and 'time' in data
        captured_wallclock = None if is_delete else _resolve_wallclock(data, live)

        def _mark():
            room = manager.get_room(room_id)
            if room is None:
                return None
            if is_delete:
                setattr(room, field, None)
                setattr(room, wallclock_field, None)
                return None
            if time_value is not None:
                setattr(room, field, float(time_value))
            else:
                setattr(room, field, get_current_pos(room))
            setattr(room, wallclock_field, captured_wallclock)
            return getattr(room, field)

        value = await asyncio.get_running_loop().run_in_executor(
            bridge_executor, lambda: bridge.manager.call(_mark),
        )
        broadcast_rooms()
        return {'success': True, field: value}

    @server.on('set_mark_in')
    async def handle_set_mark_in(data):
        """设置入点（剪辑起始标记）。

        `live=True`（默认）：实时按键标记，捕获 wallclock 用于精确导出映射。
        `live=False`：时间线拖动标记，不捕获 wallclock，导出时走降级路径。
        """
        _log.debug(
            "设置入点: room_id=%s, time=%s, live=%s",
            (data or {}).get('room_id'), (data or {}).get('time'), (data or {}).get('live', True),
        )
        return await _apply_mark(data, field='mark_in', wallclock_field='mark_in_wallclock')

    @server.on('set_mark_out')
    async def handle_set_mark_out(data):
        """设置出点（剪辑结束标记）。wallclock 口径同 `set_mark_in`。"""
        _log.debug(
            "设置出点: room_id=%s, time=%s, live=%s",
            (data or {}).get('room_id'), (data or {}).get('time'), (data or {}).get('live', True),
        )
        return await _apply_mark(data, field='mark_out', wallclock_field='mark_out_wallclock')

    # ── 预览播放控制 ───────────────────────────────────────────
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

        success = await asyncio.get_running_loop().run_in_executor(
            bridge_executor, lambda: bridge.manager.call(_toggle),
        )
        broadcast_rooms()
        return {'success': bool(success)}

    # ── 系统信息 ───────────────────────────────────────────────
    @server.on('get_disk_usage')
    async def handle_get_disk_usage(data):
        """获取磁盘使用情况。"""
        _log.debug("获取磁盘使用情况")
        return get_disk_usage_info()

    @server.on('get_system_stats')
    async def handle_get_system_stats(data):
        """获取系统资源快照（含 §7.4 统一诊断载荷）。"""
        _log.debug("获取系统资源快照")
        settings = load_settings()
        output_dir = expand_user_path(settings.get('output_dir', ''))
        stats = collect_system_stats(output_dir, extra=system_stats_extra(bridge))
        return {'type': 'system_stats', 'data': stats}
