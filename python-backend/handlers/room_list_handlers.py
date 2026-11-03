"""房间列表读取与直播间链接校验 WebSocket handlers（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_room_list_handlers` 注入。

覆盖：`get_rooms` / `refresh_room_status` / `validate_room_url` /
`validate_room_urls`。

## 三条不能改的口径

1. **`refresh_room_status` 只清瞬态错误**（`last_error` / `preview_error`），
   **不动运行状态**（`is_recording` / `is_reconnecting` / `is_connected`）——
   用户点「刷新」是想清掉红字，不是想停录制。
2. **正在重连的房间必须跳过**：它的 `last_error` 正承载重连进度，清掉用户就
   不知道还在不在重连。
3. **`validate_room_urls` 任一无效即整批失败**；错误文案在只有一条时直接透传
   该条原因，多条时给"有 N 个未通过"（前端只展示一句）。上限
   `_MAX_ROOM_URLS_PER_ADD` 由调用方注入，与 `add_room` 同源。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from lsc.platforms.redaction import redact_text, redact_url
from lsc.utils.error_messages import humanize_error

_log = logging.getLogger('lsc.handlers')

# 单个链接的验证超时。前端响应 watchdog 为 30 秒，与之对齐。
_VALIDATE_TIMEOUT_SEC = 30.0


def register_room_list_handlers(
    server,
    *,
    bridge_executor,
    recording_executor,
    bridge,
    manager,
    rooms_list: Callable[[Any], list],
    broadcast_rooms: Callable[..., None],
    validate_room_url_candidate: Callable[[object], dict],
    invalid_room_url_result: Callable[..., dict],
    max_room_urls_per_add: int,
) -> None:
    """注册房间列表与链接校验 handlers。

    Args:
        server: WebSocket server（提供 `.on`）。
        bridge_executor: 读房间列表用的线程池。
        recording_executor: 链接校验用的线程池（可并发，与录制启动池分开）。
        bridge: 桥接对象（`bridge.manager.call`）。
        manager: `RoomOrchestrator`。
        rooms_list: 序列化房间列表。
        broadcast_rooms: 广播 `rooms_updated`。
        validate_room_url_candidate: 真正的解析校验（会发网络请求）。
        invalid_room_url_result: 构造失败结果（统一 error_code 口径）。
        max_room_urls_per_add: 单次批量校验上限，与 `add_room` 同源。
    """

    @server.on('get_rooms')
    async def handle_get_rooms(data):
        """获取当前所有房间列表。"""
        def _do_get():
            return {'rooms': rooms_list(manager)}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            bridge_executor, lambda: bridge.manager.call(_do_get),
        )
        _log.debug("获取房间列表: %d 个", len(result['rooms']))
        return result

    @server.on('refresh_room_status')
    async def handle_refresh_room_status(data):
        """刷新房间状态：清除错误标记，不阻断正在进行的录制/预览/分析。

        只清除 `last_error` / `preview_error` 等瞬态错误字段，
        不触碰 `is_recording` / `is_reconnecting` / `is_connecting` 等运行状态。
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
            bridge_executor, lambda: bridge.manager.call(_do_refresh),
        )
        broadcast_rooms()
        _log.info("刷新房间状态: %d 个房间错误已清除", refreshed)
        return {'success': True, 'refreshed': refreshed}

    # ── 链接校验 ───────────────────────────────────────────────
    async def _validate_url_with_timeout(url: object) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    recording_executor,
                    validate_room_url_candidate,
                    url,
                ),
                timeout=_VALIDATE_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            clean_url = url.strip() if isinstance(url, str) else ""
            _log.warning("验证直播间链接超时: url=%s", redact_url(clean_url))
            return invalid_room_url_result(
                clean_url,
                "验证直播间链接超时，请检查网络后重试",
                "validation_timeout",
            )
        except Exception as exc:
            clean_url = url.strip() if isinstance(url, str) else ""
            _log.error(
                "验证直播间链接异常: url=%s, error=%s",
                redact_url(clean_url), redact_text(exc),
            )
            return invalid_room_url_result(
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
                'success': False, 'valid': False, 'results': [],
                'error': 'urls 必须是链接列表',
            }
        if not urls:
            return {
                'success': False, 'valid': False, 'results': [],
                'error': '请输入直播间链接',
            }
        if len(urls) > max_room_urls_per_add:
            return {
                'success': False, 'valid': False, 'results': [],
                'error': f'一次最多验证 {max_room_urls_per_add} 个直播间链接',
            }
        results = await asyncio.gather(
            *(_validate_url_with_timeout(url) for url in urls),
        )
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
