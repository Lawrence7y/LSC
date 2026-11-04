"""MNT-01 特征测试：`set_preview_quality` 的**当前行为**。

画质切换不是"改个字段"，它要走完四步，每一步漏了都有用户可见的症状：

1. **写 settings** —— 漏了：重启应用后画质回退（用户以为设置没保存）；
2. **写 room.preview_quality** —— 漏了：卡片上的画质标签不变，用户以为没生效；
3. **停预览 → 再启预览**（录制中也要重启 FFmpeg）—— 漏了：**画质压根没变**；
4. **广播 rooms_updated** —— 漏了：其它格子/顶栏读到旧值。

第 3 步的"先停再启"是有意为之：并发停启会留下孤儿 FFmpeg。
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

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


def _register(*, room=None, mse_preview_raises=None):
    from handlers import preview_quality_handlers as pqh

    server = _FakeServer()
    state = {
        'saved': None,
        'mse_calls': [],
        'broadcasts': 0,
    }

    def _handle_mse_preview(_server, _manager, room_id, enabled, payload, **kw):
        state['mse_calls'].append((room_id, enabled, kw.get('force_restart', False)))
        if mse_preview_raises is not None:
            raise mse_preview_raises

    pqh.register_preview_quality_handlers(
        server,
        bridge=SimpleNamespace(
            manager=SimpleNamespace(call=lambda fn, *a, **kw: fn(*a)),
        ),
        manager=SimpleNamespace(get_room=lambda rid: room),
        bridge_executor=None,
        broadcast_rooms=lambda **kw: state.__setitem__('broadcasts', state['broadcasts'] + 1),
        load_settings=lambda: {'preview_quality': '原画', 'other': 1},
        save_settings=lambda s: state.__setitem__('saved', dict(s)),
        handle_mse_preview=_handle_mse_preview,
    )
    return server, state


def _room(**kw):
    base = {'room_id': 'r1', 'preview_quality': '原画',
            'preview_enabled': True, 'is_connected': True}
    base.update(kw)
    return SimpleNamespace(**base)


def _run(coro):
    return asyncio.run(coro)


# ── 参数校验 ────────────────────────────────────────────────────────


def test_requires_room_id_and_quality() -> None:
    server, _ = _register(room=_room())
    for bad in ({}, {'room_id': 'r1'}, {'quality': '高清'}):
        assert _run(server.handlers['set_preview_quality'](bad)) == {
            'success': False, 'error': 'room_id and quality are required'}


# ── 英文别名归一 ────────────────────────────────────────────────────


def test_normalizes_english_aliases() -> None:
    """前端/旧数据会传英文档位，必须归一到中文。"""
    cases = {
        'original': '原画', 'hd': '高清', 'sd': '标清', 'ld': '流畅',
        'high': '高清', 'medium': '标清', 'low': '流畅',
    }
    for src, expected in cases.items():
        server, state = _register(room=_room())
        _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': src}))
        assert state['saved']['preview_quality'] == expected, f"{src} → {expected}"


def test_unknown_quality_passes_through() -> None:
    """不在映射表里的值原样保留 —— 不静默改成默认档。"""
    server, state = _register(room=_room())
    _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '超清'}))
    assert state['saved']['preview_quality'] == '超清'


# ── 四步 ────────────────────────────────────────────────────────────


def test_persists_to_settings() -> None:
    server, state = _register(room=_room())
    _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '高清'}))
    assert state['saved']['preview_quality'] == '高清'
    assert state['saved']['other'] == 1, "不得丢掉其它设置项"


def test_updates_room_field() -> None:
    room = _room()
    server, _ = _register(room=room)
    _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '标清'}))
    assert room.preview_quality == '标清'


def test_restarts_preview_stop_then_start() -> None:
    """**先停再启**，且重启要 `force_restart=True`（录制中也要重启 FFmpeg）。"""
    server, state = _register(room=_room())
    _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '流畅'}))

    assert len(state['mse_calls']) == 2
    assert state['mse_calls'][0] == ('r1', False, False)   # 先停
    assert state['mse_calls'][1] == ('r1', True, True)     # 再启，强制重启


def test_skips_restart_when_preview_not_running() -> None:
    """预览没开时不重启 —— 否则会凭空起一个用户没要的预览。"""
    for kw in ({'preview_enabled': False}, {'is_connected': False}):
        server, state = _register(room=_room(**kw))
        _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '高清'}))
        assert state['mse_calls'] == []
        assert state['saved']['preview_quality'] == '高清', "设置仍要保存"


def test_always_broadcasts() -> None:
    server, state = _register(room=_room())
    _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '高清'}))
    assert state['broadcasts'] == 1


def test_survives_restart_failure() -> None:
    """重启预览失败只记日志，不能让整次设置判失败（settings 已写好）。"""
    server, state = _register(room=_room(), mse_preview_raises=RuntimeError('boom'))
    out = _run(server.handlers['set_preview_quality']({'room_id': 'r1', 'quality': '高清'}))
    assert out == {'success': True}
    assert state['saved']['preview_quality'] == '高清'


def test_survives_unknown_room() -> None:
    """房间已不存在时仍要把设置存下来（下次新建房间用得上）。"""
    server, state = _register(room=None)
    out = _run(server.handlers['set_preview_quality']({'room_id': 'gone', 'quality': '高清'}))
    assert out == {'success': True}
    assert state['saved']['preview_quality'] == '高清'
    assert state['mse_calls'] == []
