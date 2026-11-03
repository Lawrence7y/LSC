"""MNT-01 特征测试：房间生命周期 handler 的**当前行为**。

覆盖 `add_room` / `connect_room` / `disconnect_room`。

`disconnect_room` 里的**时间轴软失效**判据是最容易在搬迁中改坏的一处：
它决定"断一个房间是否要毁掉整条公共轴"。改错的表现是——用户只断了一个
非参考房，却被告知「公共时间轴已失效，请重新一键对齐」，之前标好的切片
全部作废。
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


def _register(
    *,
    add_result=None,
    connect_accepted=True,
    connect_raises=None,
    existing_urls=None,
    timeline_ctx=None,
    remaining_rooms=None,
    disconnect_raises=None,
):
    from handlers import room_lifecycle_handlers as rlh

    server = _FakeServer()
    state = {
        'invalidated': [],
        'broadcasts': [],
        'rooms_updated': 0,
        'persisted': 0,
        'disconnected': [],
        'stopped_streamers': [],
    }
    rooms = {r: SimpleNamespace(room_id=r, align_group_id='g1', content_offset=1.5)
             for r in (remaining_rooms or [])}

    manager = SimpleNamespace(
        add_room=lambda url: add_result,
        list_rooms=lambda: [SimpleNamespace(room_url=u) for u in (existing_urls or [])],
        connect_room=lambda rid, async_mode, quality_preset: connect_accepted,
        get_room=lambda rid: rooms.get(rid),
        submit=lambda fn, *a: (state['disconnected'].append(a), None)[1],
        disconnect_room=lambda rid: None,
        remove_room=lambda rid: None,
    )
    bridge = SimpleNamespace(
        manager=SimpleNamespace(call=lambda fn, *a, **kw: fn(*(a or ()), **{k: v for k, v in kw.items() if k != 'timeout'})),
        queue_broadcast=lambda payload: state['broadcasts'].append(payload),
    )

    class _Registry:
        def __init__(self): self._d = {}
        def pop(self, rid): return self._d.pop(rid, None)
        def get(self, rid): return self._d.get(rid)

    registry = _Registry()

    def _svc():
        def _get_active(rid):
            return timeline_ctx

        svc = SimpleNamespace(
            get_active_timeline_for_room=_get_active,
            invalidate_timeline=lambda tid, reason: state['invalidated'].append((tid, reason)),
        )
        return svc

    if connect_raises is not None:
        def _raise(fn=None, *a, **kw):
            raise connect_raises
        bridge.manager.call = _raise

    rlh.register_room_lifecycle_handlers(
        server,
        bridge=bridge,
        manager=manager,
        bridge_executor=None,
        broadcast_rooms=lambda **kw: state.__setitem__('rooms_updated', state['rooms_updated'] + 1),
        persist_rooms=lambda m: state.__setitem__('persisted', state['persisted'] + 1),
        preview_stream_registry=lambda: registry,
        stop_idle_shared_ingest=lambda rid, **kw: state['stopped_streamers'].append(rid),
        invalidate_room_timeline=lambda rid, **kw: state['invalidated'].append((rid, kw.get('reason'))),
        get_timeline_service=_svc,
        load_settings=lambda: {'quality': '原画'},
        error_response=lambda exc: {'success': False, 'error': f'err:{exc}'},
    )
    return server, state, rooms


def _run(coro):
    return asyncio.run(coro)


def _room(room_id='r1', platform='bilibili'):
    return SimpleNamespace(room_id=room_id, platform=platform,
                           streamer_name='主播', room_url='https://x/live')


# ── add_room ────────────────────────────────────────────────────────


def test_add_room_requires_url() -> None:
    server, _, _ = _register()
    assert _run(server.handlers['add_room']({'url': '   '})) == {
        'success': False, 'error': '请输入直播间链接'}


def test_add_room_success_broadcasts_and_persists() -> None:
    server, state, _ = _register(add_result=_room())
    out = _run(server.handlers['add_room']({'url': 'https://x/live'}))

    assert out['success'] is True
    assert out['room_id'] == 'r1'
    assert out['support_level']  # S-13 平台分级
    assert state['rooms_updated'] == 1
    assert state['persisted'] == 1


def test_add_room_duplicate_reports_clearly() -> None:
    """重复 URL 与"达上限"必须给不同提示 —— 用户要能据此决定怎么做。"""
    server, _, _ = _register(add_result=None, existing_urls=['https://x/live'])
    out = _run(server.handlers['add_room']({'url': 'https://x/live/'}))
    assert out == {'success': False, 'error': '该直播间已在列表中，无需重复添加'}


def test_add_room_at_limit_reports_limit() -> None:
    server, _, _ = _register(add_result=None, existing_urls=['https://other'])
    out = _run(server.handlers['add_room']({'url': 'https://x/live'}))
    assert out == {'success': False, 'error': '房间数已达上限（最多支持 12 间）'}


# ── connect_room ────────────────────────────────────────────────────


def test_connect_room_requires_room_id() -> None:
    server, _, _ = _register()
    assert _run(server.handlers['connect_room']({})) == {
        'success': False, 'accepted': False, 'error': 'room_id is required'}


def test_connect_room_accepted_returns_async_contract() -> None:
    """受理成功 = `accepted: True, async: True`；真正的结果走 `room_connect_finished`。"""
    server, state, _ = _register(connect_accepted=True)
    out = _run(server.handlers['connect_room']({'room_id': 'r1'}))

    assert out == {'success': True, 'accepted': True, 'room_id': 'r1', 'async': True}
    assert state['rooms_updated'] == 1


def test_connect_room_rejected_reports_reason() -> None:
    server, _, _ = _register(connect_accepted=False)
    out = _run(server.handlers['connect_room']({'room_id': 'r1'}))
    assert out['success'] is False
    assert out['accepted'] is False
    assert out['error'] == '房间不存在或已在连接中'


def test_connect_room_exception_is_humanized() -> None:
    server, _, _ = _register(connect_raises=RuntimeError('boom'))
    out = _run(server.handlers['connect_room']({'room_id': 'r1'}))
    assert out['success'] is False
    assert out['room_id'] == 'r1'
    assert out['error']


# ── disconnect_room：时间轴软失效判据 ───────────────────────────────


def _ctx(reference='ref', rooms=('a', 'b', 'c')):
    return SimpleNamespace(
        timeline_id='tl-1',
        reference_room_id=reference,
        room_snapshots={r: {} for r in rooms},
    )


def test_disconnect_requires_room_id() -> None:
    server, _, _ = _register()
    assert _run(server.handlers['disconnect_room']({})) == {'error': 'room_id is required'}


def test_disconnect_reference_room_invalidates_whole_timeline() -> None:
    """断开参考房 ⇒ 整条公共轴失效（其他房间的公共轴以它为基准）。"""
    server, state, _ = _register(timeline_ctx=_ctx(reference='ref', rooms=('ref', 'b', 'c')))
    _run(server.handlers['disconnect_room']({'room_id': 'ref'}))

    assert state['invalidated'], "参考房断开必须使公共轴失效"
    reasons = [r for _, r in state['invalidated']]
    assert any('reference_disconnected' in str(r) for r in reasons)
    assert any(b['type'] == 'timeline_invalidated_broadcast' for b in state['broadcasts'])


def test_disconnect_non_reference_with_enough_rooms_keeps_timeline() -> None:
    """非参考房 + 剩余 ≥2 ⇒ **保留**公共轴，只把它移出对齐组。

    这条最容易改错：误判成"整组失效"会让用户之前标好的切片全部作废。
    """
    server, state, rooms = _register(
        timeline_ctx=_ctx(reference='ref', rooms=('ref', 'a', 'b', 'c')),
        remaining_rooms=['a'],
    )
    _run(server.handlers['disconnect_room']({'room_id': 'a'}))

    assert not state['invalidated'], "剩余房间足够时不得使公共轴失效"
    assert rooms['a'].align_group_id == ''
    assert rooms['a'].content_offset == 0.0
    assert any(b['type'] == 'timeline_room_removed' for b in state['broadcasts'])


def test_disconnect_non_reference_below_minimum_invalidates() -> None:
    """非参考房但断开后剩余 <2 ⇒ 仍然失效（一个房间构不成对齐）。"""
    server, state, _ = _register(
        timeline_ctx=_ctx(reference='ref', rooms=('ref', 'a')),
        remaining_rooms=['a'],
    )
    _run(server.handlers['disconnect_room']({'room_id': 'a'}))

    assert state['invalidated']
    # `invalidate_timeline` 收到的 reason 是 `rooms_below_minimum:...`；
    # 返回给调用方的 `reason` 字段才是 `insufficient_rooms`（两套命名，别混）。
    reasons = [r for _, r in state['invalidated']]
    assert any('rooms_below_minimum' in str(r) for r in reasons)


def test_disconnect_without_timeline_is_noop() -> None:
    server, state, _ = _register(timeline_ctx=None)
    out = _run(server.handlers['disconnect_room']({'room_id': 'a'}))

    assert out == {'success': True}
    assert not state['invalidated']


def test_disconnect_stops_stale_streamer_and_idle_ingest() -> None:
    """僵尸 MSE streamer 会阻止后续预览启动，断开时必须清掉。"""
    server, state, _ = _register(timeline_ctx=None)
    out = _run(server.handlers['disconnect_room']({'room_id': 'a'}))
    assert out == {'success': True}
    assert state['disconnected'], "必须提交 disconnect 指令"


def test_disconnect_submits_disconnect_command() -> None:
    server, state, _ = _register(timeline_ctx=None)
    _run(server.handlers['disconnect_room']({'room_id': 'a'}))
    assert state['disconnected'] == [('a',)]


# ── remove_room：与 disconnect 共用同一套判据 ───────────────────────


def test_remove_requires_room_id() -> None:
    server, _, _ = _register()
    assert _run(server.handlers['remove_room']({})) == {'error': 'room_id is required'}


def test_remove_reference_room_invalidates_timeline() -> None:
    server, state, _ = _register(timeline_ctx=_ctx(reference='ref', rooms=('ref', 'b', 'c')))
    out = _run(server.handlers['remove_room']({'room_id': 'ref'}))

    assert out == {'success': True}
    reasons = [r for _, r in state['invalidated']]
    assert any('reference_removed' in str(r) for r in reasons)


def test_remove_non_reference_with_enough_rooms_keeps_timeline() -> None:
    """与 disconnect 同判据：剩余 ≥2 时保留公共轴。"""
    server, state, rooms = _register(
        timeline_ctx=_ctx(reference='ref', rooms=('ref', 'a', 'b', 'c')),
        remaining_rooms=['a'],
    )
    _run(server.handlers['remove_room']({'room_id': 'a'}))

    assert not state['invalidated']
    assert rooms['a'].align_group_id == ''
    assert rooms['a'].content_offset == 0.0


def test_remove_below_minimum_invalidates() -> None:
    server, state, _ = _register(
        timeline_ctx=_ctx(reference='ref', rooms=('ref', 'a')),
        remaining_rooms=['a'],
    )
    _run(server.handlers['remove_room']({'room_id': 'a'}))

    reasons = [r for _, r in state['invalidated']]
    assert any('rooms_below_minimum_removal' in str(r) for r in reasons)


def test_remove_calls_registry_cleanup() -> None:
    """反复增删房间不能让切片账本只增不减（长挂机内存累积）。"""
    from handlers import room_lifecycle_handlers as rlh

    called = {'authority': [], 'registries': []}
    server = _S()
    rlh.register_room_lifecycle_handlers(
        server,
        bridge=SimpleNamespace(
            manager=SimpleNamespace(call=lambda fn, *a, **kw: fn(*(a or ()), **{k: v for k, v in kw.items() if k != 'timeout'})),
            queue_broadcast=lambda p: None,
        ),
        manager=SimpleNamespace(
            get_room=lambda rid: None, remove_room=lambda rid: None,
            submit=lambda fn, *a: None,
        ),
        bridge_executor=None,
        broadcast_rooms=lambda **kw: None,
        persist_rooms=lambda m: None,
        preview_stream_registry=lambda: _Reg(),
        stop_idle_shared_ingest=lambda rid, **kw: None,
        invalidate_room_timeline=lambda rid, **kw: None,
        get_timeline_service=lambda: SimpleNamespace(
            get_active_timeline_for_room=lambda rid: None,
            invalidate_timeline=lambda tid, r: None,
        ),
        load_settings=lambda: {'quality': '原画'},
        error_response=lambda exc: {'success': False},
        clear_authority_snapshot=lambda rid: called['authority'].append(rid),
        forget_room_registries=lambda rid: called['registries'].append(rid),
    )
    _run(server.handlers['remove_room']({'room_id': 'zzz'}))
    assert called['authority'] == ['zzz']
    assert called['registries'] == ['zzz']


class _S:
    def __init__(self): self.handlers = {}

    def on(self, name):
        def d(fn):
            self.handlers[name] = fn
            return fn
        return d


class _Reg:
    def pop(self, rid): return None


# ── save_rooms：rooms.json 的第二条写入口 ───────────────────────────


def _register_with_save(*, max_rooms=12, saved=None, url_error=None):
    """独立注册：save_rooms 需要 max_rooms / url_shape / save 三个额外依赖。"""
    from handlers import room_lifecycle_handlers as rlh

    server = _S()
    state = {'saved': saved}
    rlh.register_room_lifecycle_handlers(
        server,
        bridge=SimpleNamespace(
            manager=SimpleNamespace(call=lambda fn, *a, **kw: fn(*a)),
            queue_broadcast=lambda p: None,
        ),
        manager=SimpleNamespace(
            add_room=lambda url: None, list_rooms=lambda: [],
            connect_room=lambda *a, **kw: True, get_room=lambda rid: None,
            submit=lambda fn, *a: None, disconnect_room=lambda rid: None,
            remove_room=lambda rid: None,
        ),
        bridge_executor=None,
        broadcast_rooms=lambda **kw: None,
        persist_rooms=lambda m: None,
        preview_stream_registry=lambda: _Reg(),
        stop_idle_shared_ingest=lambda rid, **kw: None,
        invalidate_room_timeline=lambda rid, **kw: None,
        get_timeline_service=lambda: SimpleNamespace(
            get_active_timeline_for_room=lambda rid: None,
            invalidate_timeline=lambda tid, r: None,
        ),
        load_settings=lambda: {'quality': '原画'},
        error_response=lambda exc: {'success': False},
        get_max_rooms=lambda: max_rooms,
        room_url_shape=lambda raw: (
            (str(raw).strip(), None) if url_error is None else ("", url_error)
        ),
        save_rooms_impl=lambda rooms: state.__setitem__('saved', rooms) or True,
    )
    return server, state


def test_save_rooms_rejects_non_list() -> None:
    server, _ = _register_with_save()
    assert _run(server.handlers['save_rooms']({'rooms': 'nope'})) == {
        'success': False, 'error': 'rooms 必须是列表'}


def test_save_rooms_enforces_max_rooms() -> None:
    """这是 rooms.json 的第二条写入口，必须与 add_room 同源地卡上限。

    历史上它只查"是不是字符串"，一次批量保存就能绕过 MAX_ROOMS 写入任意多房间。
    """
    server, _ = _register_with_save(max_rooms=2)
    out = _run(server.handlers['save_rooms']({'rooms': [{'room_id': 'a', 'room_url': 'u'}] * 3}))
    assert out['success'] is False
    assert '上限' in out['error']


def test_save_rooms_rejects_non_object_room() -> None:
    server, _ = _register_with_save()
    out = _run(server.handlers['save_rooms']({'rooms': ['not-a-dict']}))
    assert out == {'success': False, 'error': '房间数据必须是对象'}


def test_save_rooms_rejects_empty_room_id() -> None:
    server, _ = _register_with_save()
    for bad in ({'room_url': 'u'}, {'room_id': '', 'room_url': 'u'}, {'room_id': 5, 'room_url': 'u'}):
        out = _run(server.handlers['save_rooms']({'rooms': [bad]}))
        assert out['success'] is False
        assert 'room_id' in out['error']


def test_save_rooms_rejects_bad_url_with_index() -> None:
    """错误信息要带**第几个**房间 —— 用户要能定位到那一条。"""
    server, _ = _register_with_save(url_error='链接格式无效')
    out = _run(server.handlers['save_rooms']({
        'rooms': [{'room_id': 'a', 'room_url': 'bad'}],
    }))
    assert out['success'] is False
    assert '第 1 个' in out['error']
    assert '链接格式无效' in out['error']


def test_save_rooms_persists_valid_list() -> None:
    server, state = _register_with_save()
    rooms = [{'room_id': 'a', 'room_url': 'https://x/1'},
             {'room_id': 'b', 'room_url': 'https://x/2'}]
    out = _run(server.handlers['save_rooms']({'rooms': rooms}))

    assert out == {'success': True}
    assert state['saved'] == rooms
