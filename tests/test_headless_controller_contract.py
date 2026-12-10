from __future__ import annotations

import inspect
import threading
from types import SimpleNamespace

from lsc.core.controller import HeadlessRecordingController
from lsc.core.orchestrator import RoomOrchestrator
from lsc.core.session import RoomSession
from lsc.exporter.service import ClipExportService


def test_headless_controller_exposes_export_contract():
    controller = HeadlessRecordingController
    assert callable(getattr(controller, "start_export", None))
    assert callable(getattr(controller, "cancel_export", None))

    start_params = inspect.signature(controller.start_export).parameters
    assert {"start_sec", "end_sec", "output_dir", "name"}.issubset(start_params)
    assert {"on_done", "on_progress", "profile"}.issubset(start_params)
    cancel_params = inspect.signature(controller.cancel_export).parameters
    assert "export_id" in cancel_params


def test_orchestrator_reports_missing_export_method_without_attribute_error():
    orchestrator = RoomOrchestrator()
    room = RoomSession("room-contract", "https://example.test/live")
    room.controller = SimpleNamespace()
    orchestrator._rooms[room.room_id] = room

    assert orchestrator.start_export(room.room_id, 0.0, 1.0, "out") == ""
    assert "接口缺失" in room.controller._last_export_error
    assert "start_export" in room.controller._last_export_error

    orchestrator.shutdown()


def test_recording_heartbeat_reports_ffmpeg_exit_once():
    controller = HeadlessRecordingController()
    controller._capture = SimpleNamespace(
        check_and_handle_crash=lambda: 1,
        crash_message=lambda code: f"FFmpeg exited: {code}",
    )
    controller.is_recording = True
    controller.video_path = "partial.mp4"

    assert controller.tick() == "FFmpeg exited: 1"
    assert controller.is_recording is False
    assert controller.video_path == "partial.mp4"
    assert controller.tick() is None


# ── 导出服务：取消早于子进程（PR-2.2 / S-06） ────────────────────────────


class _RecordingExporter:
    """最小导出器替身：把 on_process 回调时机交给用例控制。"""

    def __init__(self, *, register_process) -> None:
        self.register_process = register_process
        self.seen: list[object] = []

    def export_clip(self, video_path, start_sec, end_sec, output_dir, **kwargs):
        from lsc.exporter.clip import ExportResult

        proc = SimpleNamespace(pid=4242, args=["ffmpeg"])
        self.seen.append(proc)
        on_process = kwargs.get("on_process")
        if on_process is not None:
            on_process(proc)
        return ExportResult(
            success=False, output_path="", clip_index=0, title="clip", error="killed",
        )


def test_service_cancel_before_process_registration_terminates_child_immediately(tmp_path, monkeypatch):
    """取消落在「线程已启动、Popen 尚未回调」窗口内时，子进程一登记就被终止。

    修复前：``cancel_export`` 只打取消标记；``Popen`` 之后照常跑完整段导出，
    用户点取消但文件仍然产出。
    """
    from lsc.exporter import service as service_mod

    source = tmp_path / "rec.mp4"
    source.write_bytes(b"\x00" * 8)

    killed: list[object] = []
    monkeypatch.setattr(service_mod, "kill_process_tree", lambda proc: killed.append(proc))

    started = threading.Event()
    release = threading.Event()
    call_count: list[int] = []

    class _GatedExporter:
        def export_clip(self, video_path, start_sec, end_sec, output_dir, **kwargs):
            from lsc.exporter.clip import ExportResult

            call_count.append(1)
            started.set()
            release.wait(5)
            proc = SimpleNamespace(pid=4242, args=["ffmpeg"])
            on_process = kwargs.get("on_process")
            if on_process is not None:
                on_process(proc)
            return ExportResult(
                success=False, output_path="", clip_index=0, title="clip", error="killed",
            )

    svc = ClipExportService(_GatedExporter)

    done = threading.Event()
    outcomes: list[tuple] = []
    export_id = svc.start(
        str(source), 0.0, 1.0, str(tmp_path), "clip",
        on_done=lambda *args: (outcomes.append(args), done.set()),
    )
    assert export_id

    assert started.wait(5)
    # 取消发生在子进程登记之前（导出器此时尚未回调 on_process）
    assert killed == [], "取消时刻还没有子进程可杀 —— 这正是要覆盖的窗口"
    assert svc.cancel(export_id) is True
    release.set()
    assert done.wait(5), "取消后 on_done 必须仍然收口（不得挂死导出槽位）"

    assert len(call_count) == 1, "导出器应被调用一次"
    assert len(killed) == 1, "子进程登记后应立即被终止"
    assert killed[0].pid == 4242
    assert outcomes and outcomes[0][0] is False
    assert "取消" in outcomes[0][2]
    assert svc.is_exporting is False


def test_service_missing_recording_reports_error_and_does_not_start(tmp_path):
    """录制文件不存在时返回空 id 并给出原因（控制器转成用户可见错误）。"""
    exporter = _RecordingExporter(register_process=False)
    svc = ClipExportService(lambda: exporter)
    export_id = svc.start(str(tmp_path / "absent.mp4"), 0.0, 1.0, str(tmp_path), "clip")
    assert export_id == ""
    assert "不存在" in svc.last_error
    assert svc.is_exporting is False
    assert exporter.seen == [], "未通过预检时不得调用底层导出器"
