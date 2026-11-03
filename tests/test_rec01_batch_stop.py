"""REC-01：批量停止必须走**一条**编排调用，而不是 N 条串行 WS 消息。

背景：WS 连接串行处理消息（`server.py` 的 `await dispatch`），单个
`stop_recording` 会 `await run_in_threadpool(manager.call(...))`。前端虽然一次性
发出 N 条，服务端仍逐个执行，每个都要等编排线程把该房停完 —— 计划实测每路约 4 秒。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_backend_registers_batch_stop_handler() -> None:
    text = (ROOT / "python-backend" / "handlers" / "recording_handlers.py").read_text(encoding="utf-8")
    assert "@server.on('stop_recording_batch')" in text


def test_batch_stop_uses_single_orchestrator_call() -> None:
    """关键：N 个房间只付**一次** `manager.call` 队列往返。"""
    text = (ROOT / "python-backend" / "handlers" / "recording_handlers.py").read_text(encoding="utf-8")
    start = text.index("@server.on('stop_recording_batch')")
    end = text.index("@server.on('repair_recording')")
    body = text[start:end]

    assert body.count("bridge.manager.call(") == 1, "批量停止应只调用一次编排器"
    # 循环必须包在**投递进去的那个函数里**，而不是在外面逐个 call
    assert "for rid in ids:" in body
    # 用的是非阻塞变体（§11.3：不要在编排线程里阻塞等 FFmpeg 退出）
    assert "stop_recording_async" in body
    assert "stop_recording(" not in body.replace("stop_recording_async(", "")


def test_batch_stop_reports_per_room_results() -> None:
    text = (ROOT / "python-backend" / "handlers" / "recording_handlers.py").read_text(encoding="utf-8")
    start = text.index("@server.on('stop_recording_batch')")
    end = text.index("@server.on('repair_recording')")
    body = text[start:end]
    assert "'stopped': stopped" in body
    assert "'failed': failed" in body


def test_frontend_uses_batch_message_for_multiple_rooms() -> None:
    ui = (ROOT / "lsc-electron" / "src" / "pages" / "Workbench" / "index.tsx").read_text(encoding="utf-8")
    assert "stop_recording_batch" in ui
    # 多房走批量，单房仍走单条
    assert "recordingRooms.length > 1" in ui


def test_frontend_handles_batch_response() -> None:
    ui = (ROOT / "lsc-electron" / "src" / "pages" / "Workbench" / "index.tsx").read_text(encoding="utf-8")
    assert "stop_recording_batch_response" in ui
