"""房间生命周期 WebSocket handlers（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_room_lifecycle_handlers` 注入。

覆盖：`add_room` / `connect_room` / `disconnect_room`。

## `disconnect_room` 里的时间轴软失效（最重要的一段）

旧实现是"断房 = 整组失效"，于是用户断开一个**非参考房**时，之前标好的
切片全部作废。现在按三条判据分流：

| 情况 | 处置 |
|---|---|
| 断的是**参考房** | 整条公共轴失效（其它房间的公共轴以它为基准） |
| 非参考房，但剩余 < 2 | 仍然失效（一个房间构不成对齐） |
| 非参考房，剩余 ≥ 2 | **保留公共轴**，只把它移出对齐组 |

第三条是用户能直接感知的差别：误判成"整组失效"会让已标切片白做。

## 僵尸 streamer

断开时若不清理该房间的 MSE streamer，后续再开预览会被"已在运行"挡住
（`_preview_stream_registry().get(room_id)` 非空）。所以先 `pop` + `stop`
再提交 disconnect。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from lsc.platforms.redaction import redact_text, redact_url
from lsc.utils.error_messages import humanize_error

_log = logging.getLogger('lsc.handlers')

# 对齐组最少房间数：少于 2 个就不存在"多视角同步"，公共轴没有意义。
_MIN_ROOMS_FOR_TIMELINE = 2


def register_room_lifecycle_handlers(
    server,
    *,
    bridge,
    manager,
    bridge_executor,
    broadcast_rooms: Callable[..., None],
    persist_rooms: Callable[[Any], None],
    preview_stream_registry: Callable[[], Any],
    stop_idle_shared_ingest: Callable[..., None],
    invalidate_room_timeline: Callable[..., None],
    get_timeline_service: Callable[[], Any],
    load_settings: Callable[[], dict],
    error_response: Callable[[Exception], dict],
) -> None:
    """注册房间增删与连接 handlers。

    Args:
        server: WebSocket server（提供 `.on`）。
        bridge: 桥接对象（`bridge.manager.call` / `queue_broadcast`）。
        manager: `RoomOrchestrator`。
        bridge_executor: 编排线程池。
        broadcast_rooms: 广播 `rooms_updated`。
        persist_rooms: 落盘房间列表。
        preview_stream_registry: MSE 流注册表（`.pop(room_id)`）。
        stop_idle_shared_ingest: 停掉该房间的空闲共享进样。
        invalidate_room_timeline: 兜底的全组失效。
        get_timeline_service: 时间轴服务。
        load_settings: 读设置（`connect_room` 要带画质档）。
        error_response: 异常 → 统一错误响应。
    """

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
                bridge_executor, lambda: bridge.manager.call(_add, timeout=30.0),
            )
        except TimeoutError:
            _log.warning("添加房间超时: url=%s", redact_url(url))
            return {
                'success': False, 'error': '添加房间超时，请重试',
                'suggestion': '请检查网络连接，或稍后重试',
            }
        except Exception as exc:
            _log.error("添加房间异常: url=%s, error=%s", redact_url(url), redact_text(exc))
            return error_response(exc)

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

        broadcast_rooms()
        persist_rooms(manager)
        _log.info(
            "房间添加成功: room_id=%s, platform=%s, streamer=%s",
            room.room_id, room.platform, room.streamer_name,
        )
        # S-13：告知前端该平台是正式还是实验性支持。
        # 实验性平台不删代码、不阻止添加，只在添加后提示一次「可能随时失效」。
        try:
            from lsc.platforms.capabilities import support_level_for

            support_level = support_level_for(getattr(room, 'platform', ''))
        except Exception as exc:
            _log.debug("读取平台分级失败（按实验性处理）: %s", exc)
            support_level = "EXPERIMENTAL"
        return {
            'success': True,
            'room_id': room.room_id,
            'support_level': support_level,
        }

    @server.on('connect_room')
    async def handle_connect_room(data):
        """连接指定房间的直播间。

        `async_mode` 下本响应仅表示「是否受理」后台连接任务，真正结果由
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
            return manager.connect_room(
                room_id, async_mode=True, quality_preset=settings.get('quality', '原画'),
            )

        try:
            accepted = await asyncio.get_running_loop().run_in_executor(
                bridge_executor, lambda: bridge.manager.call(_connect),
            )
        except Exception as exc:
            _log.error("连接房间异常: room_id=%s, error=%s", room_id, exc)
            return {
                'success': False,
                'accepted': False,
                'error': humanize_error(str(exc)),
                'room_id': room_id,
            }
        broadcast_rooms(force=True)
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
        stale_streamer = preview_stream_registry().pop(room_id)
        if stale_streamer is not None:
            _log.info("清理断开房间的 MSE streamer: room_id=%s", room_id)

            def _stop_streamer():
                try:
                    stale_streamer.stop()
                except Exception as exc:
                    _log.debug("停止 streamer 失败 (disconnect): %s", exc)

            await asyncio.get_running_loop().run_in_executor(bridge_executor, _stop_streamer)
            stop_idle_shared_ingest(room_id, reason="room disconnected")

        # 房间断开时：仅当断开的房间是参考房或对齐组剩余不足 2 个房间时，
        # 才全组失效 TimelineContext；否则仅从对齐组移除该房间，保留公共轴。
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
            if len(remaining) < _MIN_ROOMS_FOR_TIMELINE:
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
                bridge_executor, lambda: bridge.manager.call(_soft_disconnect),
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
            invalidate_room_timeline(room_id, reason=f"room_disconnected_fallback:{room_id}")

        manager.submit(manager.disconnect_room, room_id)
        broadcast_rooms(force=True)
        _log.info("断开连接指令已提交: room_id=%s", room_id)
        return {'success': True}
