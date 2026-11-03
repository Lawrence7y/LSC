from __future__ import annotations

import pytest

from lsc.config import LscConfig


@pytest.fixture(autouse=True)
def _reap_orchestrators(monkeypatch):
    """收口本文件创建的所有编排器线程。

    **这是真实踩过的坑**：本文件有 7 处 `manager.start()` 起编排线程，但只有
    1 处显式清理。泄漏的线程会持续 tick，把后续用例的房间状态改掉 ——
    表现是 `test_global_tick_runs_due_recording_reconnect` 在全量跑时稳定失败
    （断言 `room.is_recording is True` 拿到 False），单独跑必绿。
    失败日志里能看到**上一个用例的 room_id** 仍在 tick，就是它。

    做法：包一层 `RoomOrchestrator.start` 记账，用例结束后统一 stop ——
    新加用例自动受保护，不依赖作者记得写清理。
    """
    import lsc.core.orchestrator as orch_mod

    created: list = []
    real_start = orch_mod.RoomOrchestrator.start

    def _tracking_start(self, *args, **kwargs):
        created.append(self)
        return real_start(self, *args, **kwargs)

    monkeypatch.setattr(orch_mod.RoomOrchestrator, "start", _tracking_start)
    yield
    for mgr in created:
        try:
            mgr.stop(timeout=5.0)
        except Exception:  # noqa: BLE001 - 清理路径，不能因单个失败中断其余
            pass


def test_global_tick_runs_due_recording_reconnect(monkeypatch, tmp_path) -> None:
    import time as _time

    from lsc.core.orchestrator import _MEDIUM_FREQ_INTERVAL, RoomOrchestrator

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []
            self.tick_calls = 0
            self.watchdog_calls = 0
            self.stop_calls = 0
            self.start_calls = 0

        def tick(self) -> None:
            self.tick_calls += 1

        def watchdog_check(self):
            self.watchdog_calls += 1
            return None

        def stop_recording(self):
            self.stop_calls += 1
            return True, 1.0, str(tmp_path / "old.mp4")

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            self.start_calls += 1
            return True, str(tmp_path / "new.mp4"), encoder, ""

    # Reconnect landing (stop → refresh → restart) now runs in the worker
    # pool so the orchestrator thread is never blocked by 10-20s URL refresh.
    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)

    manager = RoomOrchestrator(controller_factory=FakeController)

    manager.start()
    room = manager.add_room("https://example.com/live.m3u8")
    room.is_connected = True
    room.is_recording = True
    room.is_reconnecting = True
    room.last_error = "输出文件长时间未增长，录制可能已卡住，2秒后尝试恢复..."
    room.reconnect_next_attempt_at = _time.monotonic() - 1.0
    room.reconnect_output_dir = str(tmp_path)
    room.reconnect_encoder = "Copy"
    room.reconnect_crf = 23
    room.controller.stream_url = "https://example.com/live.m3u8"

    monkeypatch.setattr(manager, "_refresh_room_stream_for_recording", lambda room: True)
    manager._tick_counter = _MEDIUM_FREQ_INTERVAL - 1

    manager.call(manager._on_global_tick)

    # 落地段异步执行：轮询等待 worker 完成。
    #
    # 预算给到 30s：这条用例会 `manager.start()` 起真实编排线程，而全量 pytest
    # 并发时线程调度可能被拖到数秒级 —— 5s 在全量跑下稳定失败（实测两次全量
    # 都红、单独跑必绿）。放宽的是**等待上限**，不是断言：条件不满足照样失败。
    deadline = _time.monotonic() + 30.0
    while _time.monotonic() < deadline:
        if room.controller.stop_calls >= 1 and room.controller.start_calls >= 1:
            break
        _time.sleep(0.02)

    assert room.controller.watchdog_calls == 0
    assert room.controller.stop_calls == 1
    assert room.controller.start_calls == 1
    assert room.is_recording is True
    assert room.is_reconnecting is False
    assert room.reconnect_next_attempt_at == 0.0


def test_recording_reconnect_stops_when_stream_is_offline(monkeypatch, tmp_path) -> None:
    import time as _time

    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.platforms.base import StreamInfo

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []
            self.stop_calls = 0
            self.start_calls = 0

        def stop_recording(self):
            self.stop_calls += 1
            return True, 1.0, str(tmp_path / "old.mp4")

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            self.start_calls += 1
            return True, str(tmp_path / "new.mp4"), encoder, ""

    offline_info = StreamInfo(
        platform="douyin",
        room_url="https://live.douyin.com/offline",
        stream_url="",
        is_live=False,
        error="直播间已下播",
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.parse_stream",
        lambda url, force_refresh=False: offline_info,
    )

    manager = RoomOrchestrator(controller_factory=FakeController)

    manager.start()
    room = manager.add_room("https://live.douyin.com/offline")
    room.is_connected = True
    room.is_recording = True
    room.is_reconnecting = True
    room.last_error = "输出文件长时间未增长，录制可能已卡住，2秒后尝试恢复..."
    room.reconnect_next_attempt_at = _time.monotonic() - 1.0
    room.reconnect_output_dir = str(tmp_path)
    room.reconnect_encoder = "Copy"
    room.reconnect_crf = 23

    manager._attempt_recording_reconnect(room, room.last_error)

    assert room.controller.stop_calls == 1
    assert room.controller.start_calls == 0
    assert room.is_recording is False
    assert room.is_reconnecting is False
    assert room.reconnect_next_attempt_at == 0.0
    assert "下播" in room.last_error


def test_huya_ffmpeg_crash_code0_forces_reconnect(monkeypatch, tmp_path) -> None:
    """虎牙 FFmpeg code=0 异常退出即使无 403 特征也强制换线重连（回归 #3b）。"""
    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.platforms.base import StreamInfo

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )

    class FakeController:
        def __init__(self) -> None:
            self.stop_calls = 0
            self.start_calls = 0

        def stop_recording(self):
            self.stop_calls += 1
            return True, 1.0, str(tmp_path / "old.mp4")

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            self.start_calls += 1
            return True, str(tmp_path / "new.mp4"), encoder, ""

    manager = RoomOrchestrator(controller_factory=FakeController)

    manager.start()
    room = manager.add_room("https://www.huya.com/example")
    room.is_connected = True
    room.is_recording = True
    room.stream_info = StreamInfo(
        platform="huya",
        room_url="https://www.huya.com/example",
        stream_url="https://tx.flv.huya.com/live.flv",
        is_live=True,
    )

    # code=0 异常退出文案无 403 特征 → is_recoverable_error 判 False，
    # 但虎牙 "异常退出" 应放行走重连，而非置不可恢复停止
    manager._attempt_recording_reconnect(room, "FFmpeg 异常退出 (code 0)")

    assert room.controller.stop_calls == 0
    assert room.is_recording is True
    assert room.is_reconnecting is True


def test_recording_start_auth_failure_does_not_quarantine_huya_cdn(monkeypatch, tmp_path) -> None:
    """虎牙录制启动鉴权失败走签名族失效，不得当成 CDN 换线。"""
    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.platforms.base import StreamInfo

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )

    marked: list[str] = []
    monkeypatch.setattr(
        "lsc.platforms.huya.mark_cdn_bad",
        lambda cdn: marked.append(cdn),
    )

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://tx.flv.huya.com/live.flv"
            self.input_args: list[str] = []

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            return False, "", encoder, "直播流鉴权失败或链接已过期 (code 3436169992)"

    manager = RoomOrchestrator(controller_factory=FakeController)

    manager.start()
    room = manager.add_room("https://www.huya.com/example")
    room.is_connected = True
    room.stream_info = StreamInfo(
        platform="huya",
        room_url="https://www.huya.com/example",
        stream_url="https://tx.flv.huya.com/live.flv",
        is_live=True,
    )
    monkeypatch.setattr(manager, "_refresh_room_stream_for_recording", lambda room: True)

    ok = manager.start_recording(room.room_id, str(tmp_path), "Copy", 23)

    assert ok is False
    assert marked == []
    assert "鉴权" in room.last_error


def test_proactive_reconnect_keeps_recording_flag_while_restarting(monkeypatch, tmp_path) -> None:
    """主动刷新不得先清 is_recording，否则持续分析会在空窗里报「尚未开始录制」。"""
    from lsc.core.orchestrator import RoomOrchestrator

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []
            self.stop_calls = 0

        def stop_recording(self):
            self.stop_calls += 1
            return True, 1.0, str(tmp_path / "old.mp4")

    seen: dict[str, bool] = {}

    manager = RoomOrchestrator(controller_factory=FakeController)

    manager.start()
    room = manager.add_room("https://example.com/live.m3u8")
    room.is_connected = True
    room.is_recording = True
    room.is_reconnecting = True
    room.reconnect_output_dir = str(tmp_path)
    room.reconnect_encoder = "Copy"
    room.reconnect_crf = 23

    def fake_start(room_id, *args, **kwargs):
        seen["is_recording"] = bool(manager.get_room(room_id).is_recording)
        manager.get_room(room_id).is_recording = True
        return True

    monkeypatch.setattr(manager, "start_recording", fake_start)
    manager._do_proactive_reconnect(room)
    # 落地段（URL 刷新 + FFmpeg 首帧探测）已移入 worker 池以避免冻结编排线程；
    # 测试中等待池排空后再断言，保证与同步语义等价。
    manager._worker_pool.shutdown(wait=True)

    assert room.controller.stop_calls == 1
    assert seen.get("is_recording") is True
    assert room.is_recording is True
    assert room.is_reconnecting is False


def test_get_recording_status_stays_true_during_reconnect(monkeypatch) -> None:
    from lsc.core.orchestrator import RoomOrchestrator

    orch = RoomOrchestrator(controller_factory=lambda: object(), preview_factory=lambda: object())
    room = orch.add_room("https://example.com/live.m3u8")
    room.is_recording = True
    room.is_reconnecting = True

    class DeadIngest:
        recording_active = False
        recording_error = "proactive reconnect"

    monkeypatch.setattr(
        "lsc.core.orchestrator.get_shared_ingest_registry",
        lambda: type("Reg", (), {"get": staticmethod(lambda _rid: DeadIngest())})(),
    )

    status = orch.get_recording_status(room.room_id)
    assert status["exists"] is True
    assert status["is_recording"] is True


def test_get_recording_status_stays_true_during_hot_failover(monkeypatch) -> None:
    from lsc.core.orchestrator import RoomOrchestrator

    orch = RoomOrchestrator(controller_factory=lambda: object(), preview_factory=lambda: object())
    room = orch.add_room("https://example.com/live.m3u8")
    room.is_recording = True
    room.is_reconnecting = False

    class FailingOverIngest:
        recording_active = False
        recording_failover_in_progress = True
        recording_error = ""

    monkeypatch.setattr(
        "lsc.core.orchestrator.get_shared_ingest_registry",
        lambda: type(
            "Reg",
            (),
            {"get": staticmethod(lambda _rid: FailingOverIngest())},
        )(),
    )

    status = orch.get_recording_status(room.room_id)
    assert status["exists"] is True
    assert status["is_recording"] is True


def test_parse_failed_reconnect_is_not_treated_as_offline(monkeypatch, tmp_path) -> None:
    import time as _time

    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.platforms.base import ERROR_PARSE_FAILED, StreamInfo

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []
            self.stop_calls = 0
            self.start_calls = 0

        def stop_recording(self):
            self.stop_calls += 1
            return True, 1.0, str(tmp_path / "old.mp4")

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            self.start_calls += 1
            return True, str(tmp_path / "new.mp4"), encoder, ""

    failed = StreamInfo(
        platform="douyin",
        room_url="https://live.douyin.com/4577510133",
        stream_url="",
        is_live=False,
        error="无法获取抖音直播间页面：不允许访问内网/保留地址。请检查网络连接或稍后重试。",
        error_code=ERROR_PARSE_FAILED,
    )
    monkeypatch.setattr(
        "lsc.core.orchestrator.parse_stream",
        lambda url, force_refresh=False: failed,
    )

    manager = RoomOrchestrator(controller_factory=FakeController)

    manager.start()
    room = manager.add_room("https://live.douyin.com/4577510133")
    room.is_connected = True
    room.is_recording = True
    room.is_reconnecting = True
    room.last_error = "流 URL 即将过期，主动刷新"
    room.reconnect_next_attempt_at = _time.monotonic() - 1.0
    room.reconnect_output_dir = str(tmp_path)
    room.reconnect_encoder = "Copy"
    room.reconnect_crf = 23

    manager._attempt_recording_reconnect(room, room.last_error)

    assert room.controller.stop_calls == 1
    assert room.controller.start_calls == 0
    assert "下播" not in (room.last_error or "")
    assert room.is_reconnecting is True
