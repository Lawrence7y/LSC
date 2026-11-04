"""MSE backpressure 暂停状态与 handler（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。**

## 这组状态为什么必须带超时自愈

2026-09-15 现场事故：前端的 `mse_backpressure resume` 只在它自己的队列排空时
才发。一旦解码/追加管线卡住（队列永远排不空），后端就会一直把该房的分段全
丢掉 —— 直播预览变成「有 init、永远没有 media」的永久断流，前端任何自动恢复
都拿不到数据，用户只能手动重开预览（现场日志：12:03:42 pause 之后再无
resume，直到 12:06:19 手动重开）。

因此 `pause` 必须记录**时刻**，超过 `_MSE_PUSH_PAUSE_MAX_SEC` 由推送侧
（`_push_mse_segment`）自动恢复。**禁止**把"前端 resume 会来"当作不变量。

## 模块边界

状态与它的三个访问函数（`snapshot` / `clear` / `should_auto_resume`）都放在
这里，`room_handler` 反向 import。这样状态不再散落在 10,000 行文件的
两个位置（常量区 + 4400 行附近），也避免了"注入一堆可变字典"这种
拿不到一致视图的写法。
"""
from __future__ import annotations

import threading
import time

# 暂停超过这个秒数由推送侧自动恢复（见上面的 2026-09-15 事故）
MSE_PUSH_PAUSE_MAX_SEC = 20.0

_mse_push_paused: set[str] = set()
_mse_push_paused_at: dict[str, float] = {}
_mse_push_dropped: dict[str, int] = {}
_mse_push_paused_lock = threading.Lock()


def mse_pause_snapshot(room_id: str) -> tuple[bool, float | None, int]:
    """(是否暂停, 暂停时刻, 暂停期间被丢弃的分段数)。"""
    with _mse_push_paused_lock:
        return (
            room_id in _mse_push_paused,
            _mse_push_paused_at.get(room_id),
            int(_mse_push_dropped.get(room_id) or 0),
        )


def clear_mse_push_paused(room_id: str) -> None:
    """清除 backpressure 暂停标记（预览停止 / 自动恢复时调用）。"""
    with _mse_push_paused_lock:
        _mse_push_paused.discard(room_id)
        _mse_push_paused_at.pop(room_id, None)
        _mse_push_dropped.pop(room_id, None)


def note_mse_push_dropped(room_id: str) -> int:
    """记一次「因暂停而丢弃的分段」，返回累计值（供诊断快照）。"""
    with _mse_push_paused_lock:
        current = int(_mse_push_dropped.get(room_id) or 0) + 1
        _mse_push_dropped[room_id] = current
        return current


def mse_pause_should_auto_resume(
    now: float,
    paused_at: float | None,
    *,
    max_pause_sec: float = MSE_PUSH_PAUSE_MAX_SEC,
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


def register_mse_backpressure_handlers(server, *, log) -> None:
    """注册 `mse_backpressure`。

    Args:
        server: WebSocket server（提供 `.on`）。
        log: logger（复用调用方的 `lsc.handlers`，保持日志分类一致）。
    """

    @server.on('mse_backpressure')
    async def handle_mse_backpressure(data):
        """前端 MSE pending 过高时通知后端暂停推送 media 段。

        data: `{ room_id, state: 'pause'|'resume', pending?: number }`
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
        log.debug(
            "mse_backpressure: room=%s state=%s pending=%s paused=%s",
            room_id, state, (data or {}).get('pending'), paused,
        )
        return {'success': True, 'room_id': room_id, 'state': state}
