"""``recording_stopped`` 广播必须**真的到达订阅者**（REC-01 回归）。

## 为什么单独一个文件

``EventBus.emit`` 有线程门禁（``lsc/core/events.py``）::

    if self._emitter_thread is not None and threading.current_thread() is not self._emitter_thread:
        raise RuntimeError(f"EventBus.emit({event!r}) must run on orchestrator thread")

REC-01 把停止的阻塞段挪进 worker 池之后，**停止动作本身不再跑在编排线程**。
如果停止路径图省事直接在 worker 里 emit，异常被 ``except`` 吞掉、只留一行
debug 日志 —— 广播静默丢失，前端 ``useWebSocket`` 收不到
``recording_stopped``，房间卡片永远停在「录制中」，而日志里看不出任何错误。

所以四类停止入口（批量 / 单路同步 / 单路异步 / 共享进样）都必须经
``_submit_stop_announcement`` 投回编排线程。本文件用**真实订阅者**验证
"广播到达"，而不是只检查函数被调用过：

* ``recording_stopped`` 的真实订阅方是 ``BroadcastHub._on_recording_stopped``
  （转发到 WS 队列）与 ``room_handler`` 的 offline 降级回调，鉴权点在**回调
  执行时**的线程；
* 这里注册一个**带线程门禁**的订阅者（复刻生产门禁语义）+ 一个记录者，
  断言两者都被调用；另用 A/B 证明"绕过投递、直接在 worker 里 emit"确实
  会被丢弃（否则本守卫就是空转）。

## 历史对照

2026-11-28 13:28:48 线上（``.runtime/e2e-20261128-130954-eaac3b/logs/backend.log``）
批量停止两路：``is_recording`` 没收回、``recording_stopped`` 一条都没有。
"""
from __future__ import annotations

import threading
import time

import pytest

from lsc.config import LscConfig

#: 广播投递是异步的（``submit`` 到编排线程），给它一个有界等待窗口。
DELIVERY_TIMEOUT_SEC = 5.0


def _patch_config(monkeypatch, *, shared: bool) -> None:
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(
            ffmpeg_path="ffmpeg",
            ffprobe_path="ffprobe",
            shared_ingest_enabled=shared,
        ),
    )


class _DeliveryRecorder:
    """同时验证"回调被执行"与"执行时满足编排线程门禁"。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.events: list[tuple[str, str, str]] = []
        self.gate_violations: list[str] = []

    def make_callback(self, orch) -> None:
        emitter_thread = orch._thread

        def _on(room_id: str, reason: str, message: str) -> None:
            with self._lock:
                self.events.append((room_id, reason, message))
                if emitter_thread is not None and (
                    threading.current_thread() is not emitter_thread
                ):
                    self.gate_violations.append(threading.current_thread().name)

        orch.bus.subscribe("recording_stopped", _on)

    def wait_for(self, count: int, timeout: float = DELIVERY_TIMEOUT_SEC) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.events) >= count:
                    return True
            time.sleep(0.01)
        with self._lock:
            return len(self.events) >= count

    def snapshot(self) -> list[tuple[str, str, str]]:
        with self._lock:
            return list(self.events)


def _make_manager(monkeypatch):
    from lsc.core.orchestrator import RoomOrchestrator

    _patch_config(monkeypatch, shared=False)
    manager = RoomOrchestrator(controller_factory=lambda: _NoopController())
    monkeypatch.setattr(manager, "save_rooms", lambda: 0)
    manager.start()
    return manager


class _NoopController:
    stream_url = ""
    input_args: list[str] = []
    is_recording = True
    video_path = ""

    def stop_recording(self) -> bool:
        self.is_recording = False
        return True

    def stop_recording_async(self) -> bool:
        self.is_recording = False
        return True


class _FastSharedIngest:
    """无待合并分段的共享进样替身（走同步停止路径）。"""

    recording_active = True
    recording_failover_in_progress = False
    is_stopped = False
    preview_subscribers = 0
    _recording_path = ""

    def __init__(self) -> None:
        self._recording_failover_source_paths: list[str] = []
        self.stop_calls = 0

    def stop_recording_sink(self, reason: str = "") -> None:
        self.stop_calls += 1
        self.recording_active = False


class _FakeRegistry:
    def __init__(self, ingest) -> None:
        self._ingest = ingest
        self.stopped_rooms: list[str] = []

    def get(self, room_id: str):
        return self._ingest

    def get_supervisor_if_exists(self, room_id: str):
        return None

    def stop_room(self, room_id: str, reason: str = "") -> None:
        self.stopped_rooms.append(room_id)


@pytest.fixture()
def manager(monkeypatch):
    mgr = _make_manager(monkeypatch)
    try:
        yield mgr
    finally:
        try:
            mgr.shutdown()
        except Exception:
            pass


def _add_recording_room(mgr, index: int = 0, controller=None) -> str:
    # 每房必须不同 URL：add_room 按 URL 去重，重复会返回 None。
    room = mgr.add_room(f"https://example.com/live{index}.m3u8")
    assert room is not None
    room.is_connected = True
    room.is_recording = True
    if controller is not None:
        room.controller = controller
    return room.room_id


def test_batch_stop_broadcast_reaches_subscribers_on_emitter_thread(manager) -> None:
    """批量停止（worker 池内执行）的广播必须到达订阅者且跑在编排线程。"""
    recorder = _DeliveryRecorder()
    recorder.make_callback(manager)
    room_ids = [_add_recording_room(manager, index) for index in range(3)]

    assert manager.stop_recordings(room_ids) == {rid: True for rid in room_ids}

    assert recorder.wait_for(len(room_ids)), (
        f"recording_stopped 未到达订阅者（{recorder.snapshot()}）——"
        "广播很可能在 worker 线程被 EventBus 门禁吞掉了"
    )
    delivered = recorder.snapshot()
    assert {event[0] for event in delivered} == set(room_ids)
    assert all(event[1] == "manager_stop" for event in delivered)
    assert recorder.gate_violations == [], (
        f"订阅者在非编排线程被调用：{recorder.gate_violations}"
    )


def test_single_stop_broadcast_reaches_subscribers(manager) -> None:
    """单路同步 ``stop_recording``（wait_for_finalize 路径）同样必须到达。"""
    recorder = _DeliveryRecorder()
    recorder.make_callback(manager)
    room_id = _add_recording_room(manager)

    assert manager.stop_recording(room_id) is True

    assert recorder.wait_for(1), recorder.snapshot()
    assert recorder.snapshot()[0][0] == room_id
    assert recorder.gate_violations == []


def test_async_stop_broadcast_reaches_subscribers(manager) -> None:
    """单路异步 ``stop_recording_async``（调用方线程）同样必须到达。"""
    recorder = _DeliveryRecorder()
    recorder.make_callback(manager)
    room_id = _add_recording_room(manager)

    assert manager.stop_recording_async(room_id) is True

    assert recorder.wait_for(1), recorder.snapshot()
    assert recorder.snapshot()[0][0] == room_id
    assert recorder.gate_violations == []


def test_shared_ingest_stop_broadcast_reaches_subscribers(
    manager, monkeypatch, tmp_path
) -> None:
    """共享进样停止（``_stop_shared_recording_sink_and_finalize``）同样必须到达。

    这条路径在 worker 池里跑（批量停止），最容易踩线程门禁。
    """
    ingest = _FastSharedIngest()
    registry = _FakeRegistry(ingest)
    monkeypatch.setattr(
        "lsc.core.orchestrator.get_shared_ingest_registry", lambda: registry
    )
    # 绕过三层验证的失败分支，聚焦广播本身
    monkeypatch.setattr(
        "lsc.core.orchestrator.RoomOrchestrator._validate_recording_output",
        staticmethod(lambda room, path: True),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.RoomOrchestrator._finalize_and_commit_recording",
        lambda self, room, path: path,
    )

    recorder = _DeliveryRecorder()
    recorder.make_callback(manager)
    room_id = _add_recording_room(manager)
    room = manager.get_room(room_id)
    source = tmp_path / "shared_录制中.mp4"
    source.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x11" * 4096)
    room.record_output_path = str(source)

    assert manager.stop_recordings([room_id]) == {room_id: True}

    assert recorder.wait_for(1), (
        f"共享进样停止的 recording_stopped 未到达：{recorder.snapshot()}"
    )
    assert recorder.snapshot()[0][0] == room_id
    assert recorder.gate_violations == []
    assert ingest.stop_calls == 1


def test_direct_emit_from_worker_thread_is_rejected(manager) -> None:
    """A/B 前提守卫：**直接在 worker 里 emit 会被门禁拒绝**。

    这条用例保证上面几条不是空转：如果有人把 ``_submit_stop_announcement``
    改回"worker 里直接 emit"，这四处广播会静默丢失。这里直接演示门禁行为
    （在非编排线程 emit 抛 ``RuntimeError``），锁定"必须投回编排线程"这一前提。
    """
    errors: list[BaseException] = []

    def _emit_off_thread() -> None:
        try:
            manager.bus.emit("recording_stopped", "r1", "manager_stop", "")
        except BaseException as exc:  # noqa: BLE001 - 收集后统一断言
            errors.append(exc)

    worker = threading.Thread(target=_emit_off_thread, name="not-orch-thread")
    worker.start()
    worker.join(timeout=5.0)

    assert len(errors) == 1, "EventBus 线程门禁没有生效，本守卫的前提需重新核对"
    assert "must run on orchestrator thread" in str(errors[0])
