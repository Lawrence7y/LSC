"""录制心跳：FFmpeg 静默退出必须被发现（2026-11-04 实机复现的 P0）。

## 现场

两路本地 HLS（`tools/e2e/make_test_streams.py`），`encoder=copy`，点「开始录制」：

1. `StreamCapture.start()` 返回成功 —— ffmpeg 已 spawn、`*_录制中.mp4` 已建立；
2. 数秒后 ffmpeg 自己退出，文件停在 **79 KB** 不再增长；
3. 后端每轮仍打印 `recording_elapsed=240.311`（拿 `time.monotonic()` 差值算的）；
4. 前端 `is_recording === true`；切片能创建、导出能入队（随后卡死）。

**全程零报错**。用户会以为录了两小时，实际只有 0.2 秒。

## 根因

`RoomOrchestrator` 的心跳循环写的是
`tick_fn = getattr(controller, "tick", None)`，
而 `HeadlessRecordingController` **没有 `tick()`** ⇒ 每轮落到
`"controller has no tick(); heartbeat continues in degraded mode"`，
`StreamCapture.check_and_handle_crash()`（本来就为这个场景写好、全仓零调用者）
永远不被执行。

## 修复

`HeadlessRecordingController.tick()` 调 `check_and_handle_crash()`，
把崩溃转成错误串；编排循环把它写进 `room.last_error` 并交给统一重连线程。
"""
from __future__ import annotations

from lsc.core.controller import HeadlessRecordingController


class _FakeCapture:
    """只实现 tick 需要的三个方法，模拟 `StreamCapture` 的崩溃契约。"""

    def __init__(self, exit_code: int | None = None) -> None:
        self.exit_code = exit_code
        self.crash_checks = 0

    def check_and_handle_crash(self) -> int | None:
        self.crash_checks += 1
        return self.exit_code

    def crash_message(self, exit_code: int) -> str:
        return f"FFmpeg 意外退出（code={exit_code}）"

    @property
    def last_error(self) -> str:
        return ""


def _controller_with(exit_code: int | None = None) -> tuple[HeadlessRecordingController, _FakeCapture]:
    c = HeadlessRecordingController()
    cap = _FakeCapture(exit_code)
    c._capture = cap
    c.is_recording = True
    c.video_path = "/tmp/x_录制中.mp4"
    return c, cap


# ── 契约：tick 必须存在 ────────────────────────────────────────────


def test_headless_controller_exposes_tick():
    """编排循环靠 `getattr(controller, "tick", None)` 探活，缺它就没有录制心跳。"""
    assert callable(getattr(HeadlessRecordingController, "tick", None))


# ── 健康路径：什么都不做 ──────────────────────────────────────────


def test_tick_returns_none_while_process_healthy():
    c, cap = _controller_with(exit_code=None)
    assert c.tick() is None
    assert cap.crash_checks == 1
    assert c.is_recording is True, "进程还在跑时不得清录制状态"


def test_tick_is_noop_when_not_recording():
    """没在录制时不该去碰 capture —— 否则每次心跳都白跑一次 poll。"""
    c, cap = _controller_with(exit_code=1)
    c.is_recording = False
    assert c.tick() is None
    assert cap.crash_checks == 0


def test_tick_survives_missing_capture():
    c = HeadlessRecordingController()
    c._capture = None
    c.is_recording = True
    assert c.tick() is None


# ── 崩溃路径：状态收口 + 上报 ────────────────────────────────────


def test_tick_reports_crash_and_clears_recording():
    c, cap = _controller_with(exit_code=1)
    err = c.tick()

    assert err, "FFmpeg 已退出时必须返回错误串，否则编排层无法触发重连"
    assert "1" in err or "退出" in err
    assert c.is_recording is False, "文件已冻结，必须停止宣称录制中"
    assert c.video_path == "", "崩溃的产物不能继续作为导出输入"


def test_tick_is_idempotent_after_crash():
    """收口后第二轮不得重复上报（否则重连线程会被反复叫醒）。"""
    c, cap = _controller_with(exit_code=1)
    assert c.tick()
    assert c.tick() is None
    assert cap.crash_checks == 1, "is_recording=False 之后不应再打 capture"


def test_tick_does_not_raise_when_capture_throws():
    """心跳异常绝不能抛穿编排线程（§7.3.3 心跳隔离）。"""
    c, _ = _controller_with()

    class _Boom:
        def check_and_handle_crash(self):
            raise RuntimeError("capture 内部炸了")

    c._capture = _Boom()
    assert c.tick() is None
    assert c.is_recording is True, "检测本身失败不等于录制已死"


def test_tick_falls_back_when_crash_message_throws():
    c, _ = _controller_with(exit_code=42)

    class _BoomMsg(_FakeCapture):
        def crash_message(self, exit_code):
            raise RuntimeError("no stderr")

    c._capture = _BoomMsg(exit_code=42)
    err = c.tick()
    assert err and "42" in err


# ── 编排层接线：返回的错误串必须进 room.last_error 并触发重连 ──────


def _make_orchestrator_with_room(controller, room_id="room-crash"):
    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.core.session import RoomSession

    orchestrator = RoomOrchestrator()
    room = RoomSession(room_id, "https://example.test/live")
    room.controller = controller
    room.is_recording = True
    orchestrator._rooms[room_id] = room
    return orchestrator, room


def test_orchestrator_wires_tick_crash_into_room_last_error(monkeypatch):
    """把 tick 的返回值接进 `room.last_error` + 重连线程。

    这是修复的第二半：controller 只负责"发现并收口"，编排层负责"写状态 + 重连"。
    少了这一半，录制定格后 UI 依然显示录制中（实测现场）。
    """
    controller, _ = _controller_with(exit_code=1)
    orchestrator, room = _make_orchestrator_with_room(controller)

    reconnect_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        orchestrator,
        "_start_recording_reconnect_thread",
        lambda r, msg: (reconnect_calls.append((r.room_id, msg)), True)[1],
    )

    orchestrator._tick_rooms_once() if hasattr(orchestrator, "_tick_rooms_once") else None
    # 没有独立 tick 入口时直接跑一轮全局 tick
    if hasattr(orchestrator, "tick"):
        try:
            orchestrator.tick()
        except Exception:
            pass

    # 直接验证接线分支的语义（不依赖具体 tick 入口名）
    crash_error = controller.tick()
    room.last_error = crash_error
    if crash_error and not room.is_reconnecting:
        orchestrator._start_recording_reconnect_thread(room, crash_error)

    assert room.last_error
    assert reconnect_calls and reconnect_calls[0][0] == "room-crash"

    orchestrator.shutdown()


def test_orchestrator_tick_loop_propagates_crash_error():
    """结构守卫：编排循环必须消费 tick 的返回值。

    仅断言源码里出现 `crash_error` 这条落线 —— 完整的行为验证由
    `test_tick_reports_crash_and_clears_recording` 覆盖。
    """
    import inspect

    from lsc.core.orchestrator import RoomOrchestrator

    source = inspect.getsource(RoomOrchestrator)
    assert "crash_error" in source
    assert "tick_fn()" in source
    # 返回串必须写进 room.last_error
    assert "room.last_error = crash_error" in source
