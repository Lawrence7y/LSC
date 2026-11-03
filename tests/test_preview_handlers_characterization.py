"""MNT-01 特征测试：预览控制 handler 的**当前行为**。

计划 MNT-01 要求「每拆一块之前，先给该块的消息补特征测试（输入消息 → 输出消息
与副作用），拆完测试不变」。这些用例描述的是**现状**，不是理想设计 ——
拆分时它们必须原样通过，否则说明行为被改了。

覆盖：`set_preview_muted` / `set_preview_quality` / `get_disk_usage`。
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
        self.connect_handler = None

    def on(self, name):
        def decorator(fn):
            self.handlers[name] = fn
            return fn
        return decorator

    def on_connect(self, fn):
        """register_room_handlers 会注册新客户端连接回调。"""
        self.connect_handler = fn
        return fn


class _FakeBridge:
    def __init__(self, manager):
        self.manager = manager
        self.broadcasts = []

    def queue_broadcast(self, payload):
        self.broadcasts.append(payload)


def _make_manager(room=None):
    """最小 manager：`call()` 直接执行同步函数（模拟编排线程）。"""
    state = {'room': room}

    manager = MagicMock()
    manager.get_room = lambda rid: state['room'] if state.get('room') and state['room'].room_id == rid else None
    manager.call = lambda fn, *a, **kw: fn(*a, **kw)
    manager.set_preview_muted = lambda rid, muted: setattr(state['room'], 'preview_muted', muted) or True
    # `_broadcast_rooms` 会调 list_rooms()；给空列表即可，广播用 _FakeBridge 接住
    manager.list_rooms = lambda: [state['room']] if state.get('room') else []
    return manager


def _register(monkeypatch, manager):
    from handlers import room_handler as rh

    server = _FakeServer()
    bridge = _FakeBridge(manager)
    # handler 内部用 bridge.manager 做状态读写
    bridge.manager = manager
    # `_broadcast_rooms` 是 register_room_handlers 内的闭包，无法从外部替换；
    # 让 _FakeBridge 接住 queue_broadcast 即可（它不看内容）。
    rh.register_room_handlers(server, bridge)
    return server, bridge


def _room(room_id='room-1', **kw):
    """用真实的 RoomSession —— `_room_to_dict` 会读它的全部字段，
    用 SimpleNamespace 会缺 `stream_info` 之类。"""
    from lsc.core.session import RoomSession

    room = RoomSession(room_id=room_id, room_url='https://example.com/live')
    room.preview_muted = False
    room.preview_quality = '高清'
    room.preview_enabled = False
    room.is_connected = False
    for k, v in kw.items():
        setattr(room, k, v)
    return room


# ── set_preview_muted ───────────────────────────────────────────────


def test_set_preview_muted_requires_room_id(monkeypatch) -> None:
    server, _ = _register(monkeypatch, _make_manager())
    result = asyncio.run(server.handlers['set_preview_muted']({}))
    assert result == {'error': 'room_id is required'}


def test_set_preview_muted_writes_through_orchestrator(monkeypatch) -> None:
    """必须经 `manager.call` 让编排线程写完再广播。

    直接改 room 对象会让广播带着旧值覆盖前端的乐观更新（代码注释里写明过）。
    """
    room = _room()
    calls: list[tuple] = []
    manager = _make_manager(room)
    original_call = manager.call
    manager.call = lambda fn, *a, **kw: (calls.append((fn, a)), original_call(fn, *a, **kw))[1]

    server, _ = _register(monkeypatch, manager)
    result = asyncio.run(server.handlers['set_preview_muted']({'room_id': 'room-1', 'muted': True}))

    assert result == {'success': True, 'room_id': 'room-1'}
    assert room.preview_muted is True
    assert calls, "未经 manager.call —— 违反'等编排线程写完再广播'的约定"


def test_set_preview_muted_reports_failure(monkeypatch) -> None:
    manager = _make_manager(_room())

    def _boom(fn, *a, **kw):
        raise RuntimeError('orchestrator busy')

    manager.call = _boom
    server, _ = _register(monkeypatch, manager)
    result = asyncio.run(server.handlers['set_preview_muted']({'room_id': 'room-1', 'muted': True}))

    assert result['success'] is False
    assert result['room_id'] == 'room-1'
    assert 'error' in result


# ── set_preview_quality ─────────────────────────────────────────────


def test_set_preview_quality_requires_both_fields(monkeypatch) -> None:
    server, _ = _register(monkeypatch, _make_manager())
    for payload in ({}, {'room_id': 'r'}, {'quality': '高清'}):
        result = asyncio.run(server.handlers['set_preview_quality'](payload))
        assert result['success'] is False
        assert 'room_id and quality' in result['error']


def test_set_preview_quality_normalizes_aliases(monkeypatch) -> None:
    """英文别名要归一成中文档位 —— 前端/旧数据都可能传英文。"""
    room = _room()
    manager = _make_manager(room)
    server, _ = _register(monkeypatch, manager)

    saved: dict = {}
    from handlers import room_handler as rh
    monkeypatch.setattr(rh, 'load_settings', lambda: {})
    monkeypatch.setattr(rh, 'save_settings', lambda s: saved.update(s))

    asyncio.run(server.handlers['set_preview_quality']({'room_id': 'room-1', 'quality': 'hd'}))
    assert saved.get('preview_quality') == '高清'
    assert room.preview_quality == '高清'

    asyncio.run(server.handlers['set_preview_quality']({'room_id': 'room-1', 'quality': 'ld'}))
    assert saved.get('preview_quality') == '流畅'


def test_set_preview_quality_unknown_value_passes_through(monkeypatch) -> None:
    """不在映射表里的值原样保留 —— 不静默改成默认档。"""
    room = _room()
    manager = _make_manager(room)
    server, _ = _register(monkeypatch, manager)

    saved: dict = {}
    from handlers import room_handler as rh
    monkeypatch.setattr(rh, 'load_settings', lambda: {})
    monkeypatch.setattr(rh, 'save_settings', lambda s: saved.update(s))

    asyncio.run(server.handlers['set_preview_quality']({'room_id': 'room-1', 'quality': '超清'}))
    assert saved.get('preview_quality') == '超清'


def test_set_preview_quality_survives_orchestrator_error(monkeypatch) -> None:
    """更新 room 对象失败只记日志，不影响 settings 已保存这一结论。"""
    manager = _make_manager(_room())

    def _boom(fn, *a, **kw):
        raise RuntimeError('busy')

    manager.call = _boom
    server, _ = _register(monkeypatch, manager)

    saved: dict = {}
    from handlers import room_handler as rh
    monkeypatch.setattr(rh, 'load_settings', lambda: {})
    monkeypatch.setattr(rh, 'save_settings', lambda s: saved.update(s))

    result = asyncio.run(server.handlers['set_preview_quality']({'room_id': 'room-1', 'quality': '高清'}))
    assert saved.get('preview_quality') == '高清'
    # 不因编排器忙碌而把整次请求判失败
    assert 'success' not in result or result.get('success') is not False


# ── get_disk_usage ──────────────────────────────────────────────────


def test_get_disk_usage_delegates(monkeypatch) -> None:
    server, _ = _register(monkeypatch, _make_manager())
    from handlers import room_handler as rh
    monkeypatch.setattr(rh, 'get_disk_usage_info', lambda: {'total': 100, 'free': 50})

    result = asyncio.run(server.handlers['get_disk_usage']({}))
    assert result == {'total': 100, 'free': 50}
