"""预览画质切换 WebSocket handler（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_preview_quality_handlers` 注入。

## 切换画质要走完四步

| 步骤 | 漏掉的症状 |
|---|---|
| 1. 写 `settings.json` | 重启应用后画质回退，用户以为设置没保存 |
| 2. 写 `room.preview_quality` | 卡片上的画质标签不变，用户以为没生效 |
| 3. 停预览 → 再启预览（`force_restart=True`） | **画质压根没变**（FFmpeg 还在用旧参数跑） |
| 4. 广播 `rooms_updated` | 其它格子/顶栏读到旧值 |

第 3 步的**先停再启**是有意为之：并发停启会留下孤儿 FFmpeg（旧的还在推
分片，新的也起来了，前端收到两路 init）。

第 3 步失败（或房间已不存在）只记日志，**不能**让整次设置判失败 ——
settings 已经写好了，判失败会让用户以为设置没保存。

## 为什么需要注入 `_handle_mse_preview`

它是 `enable_preview`（900+ 行）的核心函数，与预览/共享进样/重连全都缠在一起。
本 handler 只需要它"能停能启"，注入即可，不必把整块搬过来。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from lsc.utils.error_messages import humanize_error  # noqa: F401  (与其他 handler 保持同一套错误面)

_log = logging.getLogger('lsc.handlers')

# 前端/旧数据可能传英文档位，统一归一成中文
_QUALITY_ALIASES: dict[str, str] = {
    'original': '原画', 'hd': '高清', 'sd': '标清', 'ld': '流畅',
    'high': '高清', 'medium': '标清', 'low': '流畅',
    '原画': '原画', '高清': '高清', '标清': '标清', '流畅': '流畅',
}


def register_preview_quality_handlers(
    server,
    *,
    bridge,
    manager,
    bridge_executor,
    broadcast_rooms: Callable[..., None],
    load_settings: Callable[[], dict],
    save_settings: Callable[[dict], None],
    handle_mse_preview: Callable[..., object],
) -> None:
    """注册 `set_preview_quality`。

    Args:
        server: WebSocket server（提供 `.on`）。
        bridge: 桥接对象（`bridge.manager.call`）。
        manager: `RoomOrchestrator`。
        bridge_executor: 编排线程池。
        broadcast_rooms: 广播 `rooms_updated`。
        load_settings: 读设置。
        save_settings: 写设置。
        handle_mse_preview: `_handle_mse_preview` —— 启停预览的唯一入口。
    """

    @server.on('set_preview_quality')
    async def handle_set_preview_quality(data):
        """保存预览画质并立即重启预览以生效（支持录制中切换）。"""
        room_id = data.get('room_id')
        quality = data.get('quality')
        if not room_id or not quality:
            return {'success': False, 'error': 'room_id and quality are required'}
        quality = _QUALITY_ALIASES.get(quality, quality)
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
                bridge_executor, lambda: bridge.manager.call(_set_room_quality),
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
                bridge_executor, lambda: bridge.manager.call(_check_preview),
            )
        except Exception:
            was_preview_enabled = False

        if was_preview_enabled:
            _log.info("重启预览以应用新画质: room_id=%s, quality=%s", room_id, quality)
            # 先停（等 stop 完成再启动，消除竞态：并发停启会留下孤儿 FFmpeg）
            try:
                await handle_mse_preview(server, manager, room_id, False, {'mode': 'mse'})
            except Exception as exc:
                _log.warning("停止预览失败(画质切换): room_id=%s, error=%s", room_id, exc)
            # 再启（force_restart=True 确保录制中也重启 FFmpeg）
            try:
                await handle_mse_preview(
                    server, manager, room_id, True, {'mode': 'mse'}, force_restart=True,
                )
            except Exception as exc:
                _log.error("重启预览失败: room_id=%s, error=%s", room_id, exc)

        # 4. 广播
        broadcast_rooms()
        return {'success': True}
