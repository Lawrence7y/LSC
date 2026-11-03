"""MNT-01 特征测试：`render_clip_preview` 的**当前行为**。

导出前画面预览：从录制文件抽入点 / 中点 / 出点三帧，base64 JPEG 回传。

这段的判据比看起来多：
- 三个时间点的**取值**（首尾 + 中点，中点不是 `start+0.4` 而是 `(start+end)/2`）；
- 每帧抽的是一个 **0.8s 窗口**（`t0 = max(0, pt-0.4)`），不是单帧；
- 抽不到帧时返回 `None` 占位，**不能**塌缩数组（前端按下标对应入/中/出，
  少一个元素会让"中点"显示成"出点"）。
"""
from __future__ import annotations

import asyncio
import base64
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


def _register(*, room=None, frames_per_point=None, record_file=True):
    from handlers import clip_preview_handlers as cph

    server = _FakeServer()
    calls: list[tuple[float, float]] = []

    def _extract(*, video_path, start_sec, end_sec, fps, ffmpeg_path, overlap_sec):
        calls.append((start_sec, end_sec))
        if frames_per_point is None:
            return []
        # 返回 [(time, ndarray-like)]
        return [(start_sec, _FakeFrame())]

    class _FakeFrame:
        """让 `cv2.imencode` 能拿到东西；真实 cv2 在 _render 里 import，
        这里通过替换 `img_bytes` 的实现间接喂数据。"""

        def tobytes(self):  # pragma: no cover - 由假 cv2 调用
            return b"\xff\xd8\xff"

    cph.register_clip_preview_handlers(
        server,
        manager=SimpleNamespace(get_room=lambda rid: room),
        recording_executor=None,
        load_config=lambda: SimpleNamespace(ffmpeg_path='ffmpeg'),
        is_file=lambda p: record_file,
        which=lambda name: 'ffmpeg',
        extract_frames=_extract,
        encode_jpeg=lambda _frame: (True, SimpleNamespace(tobytes=lambda: b'\xff\xd8\xff')),
    )
    return server, calls


def _room(path='C:/rec/a.mp4'):
    return SimpleNamespace(room_id='room-1', record_output_path=path)


def _run(coro):
    return asyncio.run(coro)


# ── 参数校验 ────────────────────────────────────────────────────────


def test_rejects_bad_time_params() -> None:
    server, _ = _register(room=_room())
    for payload in ({'room_id': 'r', 'start': 'x', 'end': 5}, {'room_id': 'r', 'start': 0, 'end': None}):
        out = _run(server.handlers['render_clip_preview'](payload))
        assert out == {'success': False, 'error': '时间参数无效'}


def test_rejects_missing_room_or_invalid_range() -> None:
    server, _ = _register(room=_room())
    assert _run(server.handlers['render_clip_preview']({'start': 0, 'end': 5})) == {
        'success': False, 'error': '参数无效'}
    assert _run(server.handlers['render_clip_preview']({'room_id': 'r', 'start': 5, 'end': 5})) == {
        'success': False, 'error': '参数无效'}
    assert _run(server.handlers['render_clip_preview']({'room_id': 'r', 'start': 9, 'end': 5})) == {
        'success': False, 'error': '参数无效'}


def test_rejects_unknown_room() -> None:
    server, _ = _register(room=None)
    out = _run(server.handlers['render_clip_preview']({'room_id': 'nope', 'start': 0, 'end': 5}))
    assert out == {'success': False, 'error': '房间不存在'}


def test_rejects_room_without_recording_file() -> None:
    server, _ = _register(room=_room(path=''), record_file=False)
    out = _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 0, 'end': 5}))
    assert out == {'success': False, 'error': '该房间没有录制文件'}


def test_rejects_missing_file_on_disk() -> None:
    server, _ = _register(room=_room(path='C:/rec/gone.mp4'), record_file=False)
    out = _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 0, 'end': 5}))
    assert out == {'success': False, 'error': '该房间没有录制文件'}


# ── 抽帧口径 ────────────────────────────────────────────────────────


def test_extracts_three_points_at_in_mid_out() -> None:
    """三个时间点必须是 start / (start+end)/2 / end。"""
    server, calls = _register(room=_room(), frames_per_point=1)
    _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 10.0, 'end': 20.0}))

    assert len(calls) == 3
    starts = [c[0] for c in calls]
    # 每帧抽的是 [t0, t0+0.8]，t0 = max(0, pt-0.4)
    assert starts == [9.6, 14.6, 19.6]


def test_first_frame_window_clamped_at_zero() -> None:
    """start 很小时 t0 会被夹到 0（不能是负数）。"""
    server, calls = _register(room=_room(), frames_per_point=1)
    _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 0.1, 'end': 2.0}))
    assert calls[0][0] == 0.0
    assert calls[0][1] == 0.8


def test_returns_three_slots_even_when_frames_missing() -> None:
    """抽不到帧时返回 `None` 占位 —— 塌缩数组会让前端错位。"""
    server, _ = _register(room=_room(), frames_per_point=None)  # 全部抽不到
    out = _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 0, 'end': 10}))
    assert out['success'] is True
    assert out['frames'] == [None, None, None]


def test_returns_base64_jpeg_strings() -> None:
    server, _ = _register(room=_room(), frames_per_point=1)
    out = _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 0, 'end': 10}))
    assert out['success'] is True
    assert len(out['frames']) == 3
    for f in out['frames']:
        assert isinstance(f, str)
        assert base64.b64decode(f).startswith(b'\xff\xd8')  # JPEG SOI


def test_echoes_start_and_end() -> None:
    """回传的时间必须与请求一致（前端用它校准时间轴）。"""
    server, _ = _register(room=_room(), frames_per_point=1)
    out = _run(server.handlers['render_clip_preview']({'room_id': 'room-1', 'start': 3.5, 'end': 9.5}))
    assert out['start'] == 3.5
    assert out['end'] == 9.5
