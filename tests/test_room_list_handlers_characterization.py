"""MNT-01 特征测试：房间列表读取与 URL 校验的**当前行为**。

覆盖 `get_rooms` / `refresh_room_status` / `validate_room_url` /
`validate_room_urls`。拆前锁行为，拆后原样通过。

其中 `refresh_room_status` 的口径最容易在搬迁中改坏：
**只清瞬态错误，不动运行状态**，且**正在重连的房间必须保留错误**
（用户要看重连进度）。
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


def _register(*, rooms=None, validate_result=None, max_urls=10):
    from handlers import room_list_handlers as rlh

    server = _FakeServer()
    rooms = rooms or []
    broadcasts = []
    validate_calls = []

    def _validate(url):
        validate_calls.append(url)
        if callable(validate_result):
            return validate_result(url)
        return validate_result or {'valid': True, 'url': url, 'platform': 'direct'}

    rlh.register_room_list_handlers(
        server,
        bridge_executor=None,                 # 同步执行
        manager=SimpleNamespace(_rooms={r.room_id: r for r in rooms}, get_room=lambda rid: next(
            (r for r in rooms if r.room_id == rid), None)),
        rooms_list=lambda m: [{'room_id': r.room_id} for r in m._rooms.values()],
        broadcast_rooms=lambda **kw: broadcasts.append(kw),
        bridge=SimpleNamespace(manager=SimpleNamespace(call=lambda fn: fn())),
        validate_room_url_candidate=_validate,
        invalid_room_url_result=lambda url, msg, code='invalid': {
            'valid': False, 'url': url, 'error': msg, 'error_code': code,
        },
        recording_executor=None,
        max_room_urls_per_add=max_urls,
    )
    return server, broadcasts, validate_calls


def _room(room_id, *, reconnecting=False, last_error=None, preview_error=None):
    return SimpleNamespace(
        room_id=room_id,
        is_reconnecting=reconnecting,
        last_error=last_error,
        preview_error=preview_error,
        is_recording=True,          # 运行状态：必须不被触碰
        is_connected=True,
    )


def _run(coro):
    return asyncio.run(coro)


# ── get_rooms ───────────────────────────────────────────────────────


def test_get_rooms_returns_rooms_from_orchestrator() -> None:
    server, _, _ = _register(rooms=[_room('a'), _room('b')])
    out = _run(server.handlers['get_rooms']({}))
    assert [r['room_id'] for r in out['rooms']] == ['a', 'b']


# ── refresh_room_status ─────────────────────────────────────────────


def test_refresh_clears_transient_errors_only() -> None:
    """只清 `last_error` / `preview_error`，不触碰运行状态。"""
    r = _room('a', last_error='boom', preview_error='mse down')
    server, broadcasts, _ = _register(rooms=[r])
    out = _run(server.handlers['refresh_room_status']({'room_id': 'a'}))

    assert out == {'success': True, 'refreshed': 2}
    assert r.last_error is None
    assert r.preview_error is None
    assert r.is_recording is True, "运行状态不得被刷新清掉"
    assert r.is_connected is True
    assert broadcasts, "刷新后必须广播 rooms_updated"


def test_refresh_skips_reconnecting_rooms() -> None:
    """正在重连的房间保留错误 —— 用户需要看到重连进度。"""
    r = _room('a', reconnecting=True, last_error='reconnecting...')
    server, _, _ = _register(rooms=[r])
    out = _run(server.handlers['refresh_room_status']({'room_id': 'a'}))

    assert out['refreshed'] == 0
    assert r.last_error == 'reconnecting...'


def test_refresh_without_room_id_covers_all_rooms() -> None:
    r1 = _room('a', last_error='e1')
    r2 = _room('b', last_error='e2')
    r3 = _room('c', reconnecting=True, last_error='e3')
    server, _, _ = _register(rooms=[r1, r2, r3])
    out = _run(server.handlers['refresh_room_status']({}))

    assert out['refreshed'] == 2, "重连中的那间不计入"
    assert r1.last_error is None
    assert r2.last_error is None
    assert r3.last_error == 'e3'


def test_refresh_unknown_room_is_noop() -> None:
    server, _, _ = _register(rooms=[_room('a', last_error='x')])
    out = _run(server.handlers['refresh_room_status']({'room_id': 'nope'}))
    assert out == {'success': True, 'refreshed': 0}


# ── validate_room_url / validate_room_urls ──────────────────────────


def test_validate_single_url_wraps_valid_flag() -> None:
    server, _, calls = _register(validate_result={'valid': True, 'url': 'u', 'platform': 'direct'})
    out = _run(server.handlers['validate_room_url']({'url': 'http://x/live.m3u8'}))
    assert out['success'] is True
    assert out['valid'] is True
    assert calls == ['http://x/live.m3u8']


def test_validate_single_url_reports_invalid() -> None:
    server, _, _ = _register(validate_result={'valid': False, 'error': '打不开'})
    out = _run(server.handlers['validate_room_url']({'url': 'bad'}))
    assert out['success'] is False
    assert out['valid'] is False


def test_validate_batch_rejects_non_list() -> None:
    server, _, _ = _register()
    out = _run(server.handlers['validate_room_urls']({'urls': 'notalist'}))
    assert out == {'success': False, 'valid': False, 'results': [], 'error': 'urls 必须是链接列表'}


def test_validate_batch_rejects_empty() -> None:
    server, _, _ = _register()
    out = _run(server.handlers['validate_room_urls']({'urls': []}))
    assert out['error'] == '请输入直播间链接'


def test_validate_batch_enforces_max() -> None:
    server, _, _ = _register(max_urls=2)
    out = _run(server.handlers['validate_room_urls']({'urls': ['a', 'b', 'c']}))
    assert out['success'] is False
    assert '最多验证 2 个' in out['error']


def test_validate_batch_all_valid() -> None:
    server, _, calls = _register(validate_result={'valid': True})
    out = _run(server.handlers['validate_room_urls']({'urls': ['u1', 'u2']}))
    assert out['success'] is True
    assert out['valid'] is True
    assert len(out['results']) == 2
    assert calls == ['u1', 'u2']


def test_validate_batch_reports_first_error_when_any_invalid() -> None:
    """任一无效即整批失败，错误取第一条的（前端只展示一句）。"""
    def _v(url):
        return {'valid': url == 'u1', 'error': '坏链接'}

    server, _, _ = _register(validate_result=_v)
    out = _run(server.handlers['validate_room_urls']({'urls': ['u1', 'u2']}))
    assert out['success'] is False
    assert out['valid'] is False
    assert out['error']


def test_validate_batch_aggregates_failure_count() -> None:
    def _v(url):
        return {'valid': url == 'u1', 'error': '坏'}

    server, _, _ = _register(validate_result=_v)
    out = _run(server.handlers['validate_room_urls']({'urls': ['u1', 'u2', 'u3']}))
    assert '2' in out['error'], "多于一条时应给出无效条数"
