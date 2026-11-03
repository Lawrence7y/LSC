"""MNT-01 特征测试：`seek` / `set_preview_clock` 的**当前行为**。

`set_preview_clock` 是切片对齐的核心（CLAUDE.md §5.3 的「预览轴锚点」）：
前端发 `video.currentTime` + `Date.now()`，后端换算成
`recording_local → preview_local` 的 delta。**它的每条拒绝原因都被前端
消费**（弹提示 / 跳过校准），改错一条就会让导出悄悄错位。

覆盖的 9 条拒绝原因：
`invalid_sample` / `stale_sample` / `room_not_found` / `preview_not_live` /
`preview_epoch_mismatch` / `recording_not_active` /
`recording_clock_unavailable` / `sample_before_recording` / `delta_out_of_range`
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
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


def _register(*, room=None):
    from handlers import preview_clock_handlers as pch

    server = _FakeServer()
    state = {'room': room}
    manager = SimpleNamespace(
        get_room=lambda rid: state['room'] if state.get('room') and state['room'].room_id == rid else None,
    )
    pch.register_preview_clock_handlers(
        server,
        bridge_executor=None,
        bridge=SimpleNamespace(manager=SimpleNamespace(call=lambda fn: fn())),
        manager=manager,
        recording_media_start=lambda r: float(
            getattr(r, 'recording_media_start_mono', None)
            or getattr(r, 'recording_start_mono', 0.0)
            or 0.0
        ),
        epoch_ms_to_mono=lambda ms: time.monotonic() - (time.time() - float(ms) / 1000.0),
        compute_recording_to_preview_delta=lambda p, s, rs: float(p) - (float(s) - float(rs)),
        max_sample_age_sec=15.0,
        max_abs_delta_sec=24 * 60 * 60,
    )
    return server


def _room(*, preview_enabled=True, preview_mode='live_mse', epoch='ep1',
          recording=True, reconnecting=False, media_start=None):
    now = time.monotonic()
    return SimpleNamespace(
        room_id='room-1',
        preview_enabled=preview_enabled,
        preview_mode=preview_mode,
        preview_epoch_id=epoch,
        is_recording=recording,
        is_reconnecting=reconnecting,
        recording_media_start_mono=media_start if media_start is not None else now - 100.0,
        recording_start_mono=now - 100.0,
        recording_id='rec-1',
        recording_to_preview_delta=0.0,
        preview_clock_epoch_id='',
        preview_clock_anchor_mono=0.0,
        preview_clock_anchor_time=0.0,
        preview_clock_updated_mono=0.0,
        controller=None,
        preview_widget=None,
    )


def _run(coro):
    return asyncio.run(coro)


def _payload(**kw):
    base = {
        'room_id': 'room-1',
        'preview_epoch_id': 'ep1',
        'preview_current_time': 40.0,
        'sample_epoch_ms': time.time() * 1000.0,
    }
    base.update(kw)
    return base


# ── seek ────────────────────────────────────────────────────────────


def test_seek_requires_room_id() -> None:
    server = _register()
    assert _run(server.handlers['seek']({})) == {'error': 'room_id is required'}


def test_seek_sets_controller_position() -> None:
    room = _room()
    room.controller = SimpleNamespace(current_sec=0.0)
    server = _register(room=room)
    out = _run(server.handlers['seek']({'room_id': 'room-1', 'time': 12.5}))
    assert out == {'success': True}
    assert room.controller.current_sec == 12.5


def test_seek_unknown_room_returns_false() -> None:
    server = _register(room=None)
    out = _run(server.handlers['seek']({'room_id': 'nope', 'time': 1.0}))
    assert out == {'success': False}


# ── set_preview_clock：接受路径 ─────────────────────────────────────


def test_accepts_valid_sample_and_writes_clock_fields() -> None:
    room = _room(media_start=time.monotonic() - 100.0)
    server = _register(room=room)
    out = _run(server.handlers['set_preview_clock'](_payload(preview_current_time=40.0)))

    assert out['success'] is True
    assert out['accepted'] is True
    assert out['preview_clock_epoch_id'] == 'ep1'
    assert out['recording_id'] == 'rec-1'
    # 四个锚点字段必须一起写（缺一个下游就退化成纯相对偏移）
    assert room.recording_to_preview_delta != 0.0
    assert room.preview_clock_epoch_id == 'ep1'
    assert room.preview_clock_anchor_mono != 0.0
    assert room.preview_clock_anchor_time == 40.0
    assert room.preview_clock_updated_mono != 0.0


# ── set_preview_clock：9 条拒绝原因 ─────────────────────────────────


def test_rejects_missing_room_id() -> None:
    server = _register(room=_room())
    out = _run(server.handlers['set_preview_clock']({'preview_current_time': 1.0,
                                                     'sample_epoch_ms': time.time() * 1000}))
    assert out == {'success': False, 'error': 'room_id is required'}


def test_rejects_invalid_sample() -> None:
    server = _register(room=_room())
    for bad in ({'preview_current_time': -1.0}, {'sample_epoch_ms': 0.0}):
        out = _run(server.handlers['set_preview_clock'](_payload(**bad)))
        assert out['accepted'] is False
        assert out['reason'] == 'invalid_sample'


def test_rejects_stale_sample() -> None:
    """超过 15s 的样本必须丢 —— 换算出来的 delta 已经没意义。"""
    server = _register(room=_room())
    out = _run(server.handlers['set_preview_clock'](
        _payload(sample_epoch_ms=(time.time() - 60.0) * 1000.0),
    ))
    assert out['accepted'] is False
    assert out['reason'] == 'stale_sample'


def test_rejects_unknown_room() -> None:
    server = _register(room=None)
    out = _run(server.handlers['set_preview_clock'](_payload()))
    assert out['accepted'] is False
    assert out['reason'] == 'room_not_found'


def test_rejects_when_preview_not_live() -> None:
    for kw in ({'preview_enabled': False}, {'preview_mode': 'recording_review'}):
        server = _register(room=_room(**kw))
        out = _run(server.handlers['set_preview_clock'](_payload()))
        assert out['accepted'] is False
        assert out['reason'] == 'preview_not_live'


def test_rejects_epoch_mismatch_and_echoes_current() -> None:
    """epoch 不匹配说明预览已重启：必须回传当前 epoch，让前端知道要重采。"""
    server = _register(room=_room(epoch='ep2'))
    out = _run(server.handlers['set_preview_clock'](_payload(preview_epoch_id='ep1')))
    assert out['accepted'] is False
    assert out['reason'] == 'preview_epoch_mismatch'
    assert out['preview_epoch_id'] == 'ep2'


def test_accepts_when_epoch_empty_on_either_side() -> None:
    """任一侧 epoch 为空时不做比对（兼容旧前端 / 首帧）。"""
    for room_epoch, sent in (('', 'ep1'), ('ep1', ''), ('', '')):
        server = _register(room=_room(epoch=room_epoch))
        out = _run(server.handlers['set_preview_clock'](_payload(preview_epoch_id=sent)))
        assert out['accepted'] is True, f"room_epoch={room_epoch!r} sent={sent!r}"


def test_rejects_when_recording_not_active_and_not_reconnecting() -> None:
    server = _register(room=_room(recording=False, reconnecting=False))
    out = _run(server.handlers['set_preview_clock'](_payload()))
    assert out['accepted'] is False
    assert out['reason'] == 'recording_not_active'


def test_accepts_while_reconnecting() -> None:
    """重连期间仍接受：否则每次重连都要等前端重新校准。"""
    server = _register(room=_room(recording=False, reconnecting=True))
    out = _run(server.handlers['set_preview_clock'](_payload()))
    assert out['accepted'] is True


def test_rejects_when_recording_clock_unavailable() -> None:
    room = _room()
    room.recording_media_start_mono = 0.0
    room.recording_start_mono = 0.0
    server = _register(room=room)
    out = _run(server.handlers['set_preview_clock'](_payload()))
    assert out['accepted'] is False
    assert out['reason'] == 'recording_clock_unavailable'


def test_rejects_sample_before_recording() -> None:
    """样本早于录制起点 5 秒以上 = 前端在录开始之前采的，不可用。"""
    room = _room(media_start=time.monotonic() + 30.0)   # 起点在"未来"
    server = _register(room=room)
    out = _run(server.handlers['set_preview_clock'](_payload()))
    assert out['accepted'] is False
    assert out['reason'] == 'sample_before_recording'


def test_rejects_absurd_delta() -> None:
    """delta 超过 24 小时 = 时钟明显错乱，拒绝而不是把错值写进去。"""
    room = _room(media_start=time.monotonic() - 100.0)
    server = _register(room=room)
    out = _run(server.handlers['set_preview_clock'](
        _payload(preview_current_time=200000.0),
    ))
    assert out['accepted'] is False
    assert out['reason'] == 'delta_out_of_range'


def test_rejected_sample_does_not_write_any_field() -> None:
    """拒绝时一个字段都不能写 —— 半写状态会让后续校准用错锚点。"""
    room = _room(epoch='ep2')
    server = _register(room=room)
    _run(server.handlers['set_preview_clock'](_payload(preview_epoch_id='ep1')))
    assert room.recording_to_preview_delta == 0.0
    assert room.preview_clock_epoch_id == ''
    assert room.preview_clock_anchor_mono == 0.0
    assert room.preview_clock_anchor_time == 0.0
