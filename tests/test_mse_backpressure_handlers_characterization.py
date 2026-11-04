"""MNT-01 特征测试：MSE backpressure 状态机与 handler。

这组状态的**核心不变量**来自 2026-09-15 现场事故：`pause` 必须记录时刻，
超时由推送侧自动恢复 —— 前端的 `resume` 可能永远不来（队列卡住时它不会
排空）。把"前端会 resume"当成不变量，会让该房间永久只收 init。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

_python_backend = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)

from handlers import mse_backpressure_handlers as mb  # noqa: E402

mh = mb


def _setup():
    mb.clear_mse_push_paused('room-1')


class _FakeServer:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def decorator(fn):
            self.handlers[name] = fn
            return fn
        return decorator


def _register():
    server = _FakeServer()
    mh.register_mse_backpressure_handlers(server, log=logging.getLogger('test'))
    return server


def _run(coro):
    return asyncio.run(coro)


# ── handler 契约 ────────────────────────────────────────────────────


def test_rejects_invalid_payload() -> None:
    server = _register()
    _setup()
    for bad in ({}, {'room_id': 'r'}, {'state': 'pause'}, {'room_id': 'r', 'state': 'bogus'}):
        out = _run(server.handlers['mse_backpressure'](bad))
        assert out['success'] is False
        assert 'pause|resume' in out['error']


def test_pause_then_resume_roundtrip() -> None:
    server = _register()
    _setup()

    out = _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'pause'}))
    assert out == {'success': True, 'room_id': 'room-1', 'state': 'pause'}
    paused, paused_at, dropped = mb.mse_pause_snapshot('room-1')
    assert paused is True
    assert paused_at is not None, "pause 必须记录时刻，否则推送侧无法自愈"
    assert dropped == 0

    out = _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'resume'}))
    assert out['state'] == 'resume'
    paused, paused_at, _ = mb.mse_pause_snapshot('room-1')
    assert paused is False
    assert paused_at is None


def test_resume_clears_all_three_maps() -> None:
    """resume 必须把三个字典都清干净 —— 留下 `_at` 会让下一次 pause 的
    超时判断用旧时刻（表现为"刚暂停就立刻被自动恢复"）。"""
    server = _register()
    _setup()
    _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'pause'}))
    mb.note_mse_push_dropped('room-1')
    _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'resume'}))

    paused, paused_at, dropped = mb.mse_pause_snapshot('room-1')
    assert (paused, paused_at, dropped) == (False, None, 0)


def test_pause_is_idempotent() -> None:
    server = _register()
    _setup()
    _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'pause'}))
    first = mb.mse_pause_snapshot('room-1')[1]
    _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'pause'}))
    second = mb.mse_pause_snapshot('room-1')[1]
    # 重复 pause 会刷新时刻（每次前端报 pending 都重新计时）——这不会导致
    # 永久暂停：超时判定用的是"最近一次 pause"，而持续 pending 说明确实该停。
    assert second >= first


def test_rooms_are_isolated() -> None:
    server = _register()
    _setup()
    mb.clear_mse_push_paused('room-2')
    _run(server.handlers['mse_backpressure']({'room_id': 'room-1', 'state': 'pause'}))
    assert mb.mse_pause_snapshot('room-1')[0] is True
    assert mb.mse_pause_snapshot('room-2')[0] is False
    mb.clear_mse_push_paused('room-2')


# ── 超时自愈判据 ────────────────────────────────────────────────────


def test_auto_resume_triggers_after_timeout() -> None:
    """这是 2026-09-15 事故的核心防线。"""
    assert mb.mse_pause_should_auto_resume(100.0 + 20.0, 100.0, max_pause_sec=20.0) is True
    assert mb.mse_pause_should_auto_resume(100.0 + 19.9, 100.0, max_pause_sec=20.0) is False


def test_auto_resume_is_false_without_timestamp() -> None:
    """没有时刻（旧状态/被清过）时返回 False，由调用方按"刚暂停"处理。"""
    assert mb.mse_pause_should_auto_resume(100.0, None) is False


def test_auto_resume_handles_bad_input() -> None:
    assert mb.mse_pause_should_auto_resume('x', 100.0) is False  # type: ignore[arg-type]
    assert mb.mse_pause_should_auto_resume(100.0, 'y') is False  # type: ignore[arg-type]


def test_default_timeout_is_20_seconds() -> None:
    """阈值 20s 是事故后定的；改小会让正常的大 pending 抖动被误恢复。"""
    assert mb.MSE_PUSH_PAUSE_MAX_SEC == 20.0


# ── 丢弃计数 ────────────────────────────────────────────────────────


def test_note_dropped_accumulates() -> None:
    _setup()
    assert mb.note_mse_push_dropped('room-1') == 1
    assert mb.note_mse_push_dropped('room-1') == 2
    assert mb.mse_pause_snapshot('room-1')[2] == 2
    _setup()
