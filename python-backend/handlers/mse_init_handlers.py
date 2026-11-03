"""MSE init 段补发 WebSocket handler（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。**

## 这段解决的是启动期竞态

时序问题（CLAUDE.md §7.3.3「init 段竞态修复」）：

1. 后端启动预览，FFmpeg 立刻吐出 init 段（`ftyp+moov`）并广播 `mse_init`；
2. 但前端此时可能**还没挂载** `VideoPreview` —— `mse_init` 早于 `rooms_updated`
   到达，前端没有 player 对象，消息被丢掉；
3. 前端挂载后主动发 `request_mse_init`，后端从缓存（`last_init_segment`）
   补发。

没有这条补发，用户会看到「预览一直转圈」—— 后端认为已经发过 init，
前端从未收到，`SourceBuffer` 永远拿不到可追加的初始化段。

## `channel` 只回显

方案 A（2026-09-11）之后回看不再走后端流通道，MSE 只剩直播单通道。
`channel` 字段保留仅为了**给旧前端回显**，不得据此分流 ——
`test_request_mse_init_has_no_review_branch` 守着这一点。
"""
from __future__ import annotations

import logging
from collections.abc import Callable

_log = logging.getLogger('lsc.handlers')


def register_mse_init_handlers(
    server,
    *,
    preview_stream_registry: Callable[[], object],
) -> None:
    """注册 `request_mse_init`。

    Args:
        server: WebSocket server（提供 `.on`）。
        preview_stream_registry: 返回 MSE 流注册表（`.get(room_id)` → streamer）。
            streamer 需提供 `replay_init() -> bool`。
    """

    @server.on('request_mse_init')
    async def handle_request_mse_init(data):
        """前端挂载 VideoPreview 后主动请求补发 init 段。

        消除 `mse_init` 早于 `rooms_updated` 到达前端导致的竞态：
        前端收到 `rooms_updated` 后才挂载 VideoPreview 并注册 player，
        此时可能已错过后端首次广播的 `mse_init`。本 handler 从缓存的
        init 段重发。
        """
        room_id = (data or {}).get('room_id')
        channel = (data or {}).get('channel') or 'live'
        if not room_id:
            return {'success': False, 'error': 'room_id is required'}
        _log.debug("请求 MSE init 重发: room_id=%s, channel=%s", room_id, channel)
        # 方案 A：回看不再走后端流通道，MSE 只剩直播单通道（channel 仅回显给旧前端）。
        streamer = preview_stream_registry().get(room_id)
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
