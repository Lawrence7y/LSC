"""MNT-01 特征测试：`request_mse_init` 的**当前行为**。

它解决的是启动期竞态：`mse_init` 可能早于 `rooms_updated` 到达前端，
此时 VideoPreview 还没挂载、消息被丢掉。前端挂载后主动请求补发。

判据：
- 流未启动时返回 `success: False` + 明确原因（不能静默成功）；
- `success` 跟随 `replay_init()` 的返回值；
- `channel` **只回显**，不得据此分流（方案 A 之后只有直播单通道）。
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


def _register(*, streamer):
    from handlers import mse_init_handlers as mih

    server = _FakeServer()
    mih.register_mse_init_handlers(
        server,
        preview_stream_registry=lambda: SimpleNamespace(
            get=lambda rid: streamer if streamer is not None and rid == 'room-1' else None,
        ),
    )
    return server


def _streamer(replay_ok=True):
    calls = {'replay': 0}

    def _replay():
        calls['replay'] += 1
        return replay_ok

    return SimpleNamespace(replay_init=_replay), calls


def _run(coro):
    return asyncio.run(coro)


def test_requires_room_id() -> None:
    server = _register(streamer=None)
    assert _run(server.handlers['request_mse_init']({})) == {
        'success': False, 'error': 'room_id is required'}
    assert _run(server.handlers['request_mse_init'](None)) == {
        'success': False, 'error': 'room_id is required'}


def test_unknown_stream_reports_clearly() -> None:
    """流未启动必须返回明确原因，不能静默成功让前端一直转圈。"""
    server = _register(streamer=None)
    out = _run(server.handlers['request_mse_init']({'room_id': 'room-1'}))
    assert out == {'success': False, 'error': 'MSE 流未启动'}


def test_replays_init_and_echoes_channel() -> None:
    streamer, calls = _streamer(replay_ok=True)
    server = _register(streamer=streamer)
    out = _run(server.handlers['request_mse_init']({'room_id': 'room-1', 'channel': 'live'}))

    assert out['success'] is True
    assert out['channel'] == 'live'
    assert out['note'] == 'init replayed'
    assert calls['replay'] == 1


def test_success_follows_replay_result() -> None:
    """`replay_init()` 返回 False 时（init 还没就绪）不能报成功。"""
    streamer, _ = _streamer(replay_ok=False)
    server = _register(streamer=streamer)
    out = _run(server.handlers['request_mse_init']({'room_id': 'room-1'}))

    assert out['success'] is False
    assert out['note'] == 'init not ready yet'


def test_channel_defaults_to_live() -> None:
    streamer, _ = _streamer()
    server = _register(streamer=streamer)
    out = _run(server.handlers['request_mse_init']({'room_id': 'room-1'}))
    assert out['channel'] == 'live'


def test_channel_is_echo_only_not_routing() -> None:
    """方案 A 之后只有这样一条通道；传 `review` 也只回显，仍走同一个 streamer。"""
    streamer, calls = _streamer()
    server = _register(streamer=streamer)
    out = _run(server.handlers['request_mse_init']({'room_id': 'room-1', 'channel': 'review'}))

    assert out['success'] is True
    assert out['channel'] == 'review'      # 只回显
    assert calls['replay'] == 1            # 仍然调同一个 replay


def test_no_review_branch_in_source() -> None:
    """结构守卫：不得出现按 channel 分流的旧回看分支。"""
    import inspect

    from handlers import mse_init_handlers as mih

    src = inspect.getsource(mih.handle_request_mse_init) if hasattr(mih, 'handle_request_mse_init') \
        else inspect.getsource(mih)
    assert "channel == 'review'" not in src
    assert 'channel == "review"' not in src
