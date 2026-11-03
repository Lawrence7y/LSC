"""MNT-01 特征测试：标记 / 播放控制 / 系统统计 handler 的**当前行为**。

计划要求「每拆一块之前，先给该块的消息补特征测试（输入消息 → 输出消息
与副作用），拆完测试不变」。这些用例描述现状 —— 拆分时必须原样通过。

诊断依据（2026-11-04 实机）：`set_mark_in/out` 的 wallclock 口径直接决定导出
能否走 `exact` 路径；写错会让所有导出悄悄降级到 `preview_latency` 补偿。
"""
from __future__ import annotations

import asyncio
import os
import sys
from unittest.mock import MagicMock

_python_backend = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)


class _FakeServer:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def decorator(fn):
            self.handlers[name] = fn
            return fn
        return decorator


def _register(monkeypatch=None, *, room=None, disk=None, stats=None):
    from handlers import room_ops_handlers as roh

    server = _FakeServer()
    state = {'room': room}
    manager = MagicMock()
    manager.get_room = lambda rid: state['room'] if state.get('room') and state['room'].room_id == rid else None
    manager.call = lambda fn, *a, **kw: fn(*a, **kw)
    bridge = MagicMock()
    bridge.manager = manager

    broadcasts = []
    roh.register_room_ops_handlers(
        server,
        bridge=bridge,
        manager=manager,
        broadcast_rooms=lambda **kw: broadcasts.append(kw),
        bridge_executor=None,          # 不排队，直接调
        get_current_pos=lambda r: 42.0,
        system_stats_extra=lambda b=None: {'extra': True},
        collect_system_stats=lambda d, extra=None: {'cpu': 1.0, 'extra': extra},
        get_disk_usage_info=lambda: (disk or {'total': 100, 'used': 40, 'free': 60}),
        load_settings=lambda: {'output_dir': '/tmp/out'},
    )
    return server, broadcasts, state


def _room(room_id='room-1'):
    from lsc.core.session import RoomSession

    room = RoomSession(room_id=room_id, room_url='https://example.test/live')
    room.preview_paused = False
    room.mark_in = None
    room.mark_out = None
    room.mark_in_wallclock = None
    room.mark_out_wallclock = None
    return room


def _run(coro):
    return asyncio.run(coro)


# ── set_mark_in ─────────────────────────────────────────────────────


def test_set_mark_in_requires_room_id() -> None:
    server, _, _ = _register()
    assert _run(server.handlers['set_mark_in']({})) == {'error': 'room_id is required'}


def test_set_mark_in_live_captures_wallclock(monkeypatch) -> None:
    """`live=True`（实时按键）必须捕获 monotonic —— 这是 exact 导出的前提。"""
    room = _room()
    server, broadcasts, _ = _register(room=room)
    before = __import__('time').monotonic()
    out = _run(server.handlers['set_mark_in']({'room_id': 'room-1', 'time': 12.5, 'live': True}))
    after = __import__('time').monotonic()

    assert out == {'success': True, 'mark_in': 12.5}
    assert room.mark_in == 12.5
    assert room.mark_in_wallclock is not None
    assert before <= room.mark_in_wallclock <= after
    assert broadcasts, "标记后必须广播 rooms_updated，否则前端看不到"


def test_set_mark_in_drag_does_not_capture_wallclock() -> None:
    """`live=False`（时间线拖动）**不**捕获 wallclock，导出走降级路径。"""
    room = _room()
    server, _, _ = _register(room=room)
    _run(server.handlers['set_mark_in']({'room_id': 'room-1', 'time': 3.0, 'live': False}))
    assert room.mark_in == 3.0
    assert room.mark_in_wallclock is None


def test_set_mark_in_explicit_wallclock_wins() -> None:
    """显式传入的 wallclock 优先于 live 推断（回看/微调场景）。"""
    room = _room()
    server, _, _ = _register(room=room)
    _run(server.handlers['set_mark_in'](
        {'room_id': 'room-1', 'time': 3.0, 'live': True, 'wallclock': 999.5},
    ))
    assert room.mark_in_wallclock == 999.5


def test_set_mark_in_without_time_uses_current_pos() -> None:
    """不传 `time` 字段 = 取当前位置（不是删除）。"""
    room = _room()
    server, _, _ = _register(room=room)
    out = _run(server.handlers['set_mark_in']({'room_id': 'room-1'}))
    assert room.mark_in == 42.0  # get_current_pos 注入值
    assert out['mark_in'] == 42.0


def test_set_mark_in_null_time_deletes_mark_and_wallclock() -> None:
    """`time: null` = 删除标记；wallclock 必须一起清空，否则导出拿旧锚点。"""
    room = _room()
    room.mark_in = 5.0
    room.mark_in_wallclock = 123.0
    server, _, _ = _register(room=room)
    out = _run(server.handlers['set_mark_in']({'room_id': 'room-1', 'time': None}))

    assert out == {'success': True, 'mark_in': None}
    assert room.mark_in is None
    assert room.mark_in_wallclock is None


# ── set_mark_out ────────────────────────────────────────────────────


def test_set_mark_out_mirrors_mark_in_semantics() -> None:
    room = _room()
    server, _, _ = _register(room=room)

    _run(server.handlers['set_mark_out']({'room_id': 'room-1', 'time': 20.0, 'live': True}))
    assert room.mark_out == 20.0
    assert room.mark_out_wallclock is not None

    _run(server.handlers['set_mark_out']({'room_id': 'room-1', 'time': 21.0, 'live': False}))
    assert room.mark_out == 21.0
    assert room.mark_out_wallclock is None

    _run(server.handlers['set_mark_out']({'room_id': 'room-1', 'time': None}))
    assert room.mark_out is None
    assert room.mark_out_wallclock is None


def test_set_mark_out_only_touches_out_fields() -> None:
    """出点操作不得顺手改入点。"""
    room = _room()
    room.mark_in = 1.0
    room.mark_in_wallclock = 11.0
    server, _, _ = _register(room=room)
    _run(server.handlers['set_mark_out']({'room_id': 'room-1', 'time': 9.0}))
    assert room.mark_in == 1.0
    assert room.mark_in_wallclock == 11.0


# ── toggle_play_pause ───────────────────────────────────────────────


def test_toggle_play_pause_flips_and_broadcasts() -> None:
    room = _room()
    server, broadcasts, _ = _register(room=room)
    out = _run(server.handlers['toggle_play_pause']({'room_id': 'room-1'}))
    assert out == {'success': True}
    assert room.preview_paused is True
    assert broadcasts


def test_toggle_play_pause_missing_room() -> None:
    server, _, _ = _register()
    assert _run(server.handlers['toggle_play_pause']({})) == {'error': 'room_id is required'}


# ── 系统信息 ────────────────────────────────────────────────────────


def test_get_disk_usage_delegates() -> None:
    server, _, _ = _register(disk={'total': 1, 'used': 2, 'free': 3})
    assert _run(server.handlers['get_disk_usage']({})) == {'total': 1, 'used': 2, 'free': 3}


def test_get_system_stats_carries_extra_payload() -> None:
    """`get_system_stats` 必须带 §7.4 的统一诊断载荷（与 low_tick 同源）。"""
    server, _, _ = _register()
    out = _run(server.handlers['get_system_stats']({}))
    assert out['type'] == 'system_stats'
    assert out['data']['extra'] == {'extra': True}


# ── 废弃桩 ──────────────────────────────────────────────────────────


def test_review_stubs_are_declared_deprecated() -> None:
    """方案 A 之后回看不经后端流；桩必须明确说 deprecated，不能静默失败。"""
    server, _, _ = _register()
    for name in ('start_recording_review', 'close_recording_review'):
        out = _run(server.handlers[name]({'room_id': 'room-1'}))
        assert out['success'] is False
        assert 'deprecated' in out['error']
        assert out['room_id'] == 'room-1'
