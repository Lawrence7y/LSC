"""W4 后端桥接优化回归测试（OPT-02 / OPT-03c / RISK-006 / RISK-013 / RISK-016 / RISK-017）。

覆盖六块修复：
- OPT-02：单次脱敏快路径（PreRedactedBroadcast）+ 紧凑 JSON 序列化，零泄密；
- OPT-03c：pack_mse_frame 单次 join 分配，字节级往返等价；
- RISK-006（桥接侧）：_broadcast_rooms 吞掉编排线程超时，不逃逸事件循环；
  stop_recording 异常恢复分支不被二次超时覆盖、超时回 pending 态；
- RISK-013：BroadcastHub 驱逐计数 / 重放竞态计数 / 5000 封顶带号丢弃可见缺口 /
  last-value 槽位化；align_preview_audio 上限收紧 + 解码离开事件循环；
- RISK-016：统一 bootstrap（实例锁 + 恢复 + 自愈 + 看门狗）、CancelledError 不绕过
  loop.close()、持久化按文件拆锁、录制历史 .bak 耐久度；
- RISK-017（后端侧）：epoch 轮换同步清除 _mse_push_paused。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
_backend_dir = str(ROOT / "python-backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

import broadcast_hub  # noqa: E402
from broadcast_hub import BroadcastHub, PreRedactedBroadcast  # noqa: E402
from mse_ws_frames import (  # noqa: E402
    KIND_SEGMENT,
    MS2_MAGIC,
    MSE_MAGIC,
    pack_mse_frame,
    unpack_mse_frame,
)
from server import (  # noqa: E402
    LSCWebSocketServer,
    _json_dumps,
    _redact_public_payload,
    drain_merge_broadcasts,
)

from lsc.platforms import diagnostics  # noqa: E402


class _Bus:
    def subscribe(self, *_args, **_kwargs) -> None:
        return None


class _Orchestrator:
    bus = _Bus()


@pytest.fixture(autouse=True)
def _isolate_degradation_counters():
    """降级计数是进程级注册表：用例之间必须隔离。"""
    diagnostics.reset()
    yield
    diagnostics.reset()


@pytest.fixture()
def hub() -> BroadcastHub:
    return BroadcastHub(_Orchestrator())


class _RecordingClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message):
        self.sent.append(message)


def _server_with_client() -> tuple[LSCWebSocketServer, _RecordingClient]:
    server = LSCWebSocketServer()
    client = _RecordingClient()
    server.clients.add(client)
    return server, client


# ── OPT-02：单次脱敏快路径 + 紧凑 JSON ──────────────────────────────────────


def test_pre_redacted_payload_bypasses_second_redaction() -> None:
    """已打标载荷不再二次遍历：脱敏后占位符必须原样保留（证明没有第二遍改写）。"""
    marked = PreRedactedBroadcast({"rooms": [{"room_id": "r1", "stream_url": "<redacted>"}]})
    out = _redact_public_payload(marked)
    assert out == {"rooms": [{"room_id": "r1", "stream_url": "<redacted>"}]}
    assert type(out) is dict  # 浅拷贝为普通 dict，后续 seq 注入不污染调用方


def test_unmarked_payload_still_fully_redacted() -> None:
    """任何未打标消息仍走全量 redact_mapping —— 快路径不制造脱敏缺口。"""
    payload = {
        "stream_url": "https://cdn.example/live.flv?token=ws-secret-token",
        "headers": {"Cookie": "SESSDATA=cookie-secret-value"},
        "Authorization": "Bearer bearer-secret-value",
        "nested": [{"url": "https://cdn.example/x?signature=nested-secret"}],
    }
    out = _redact_public_payload(payload)
    text = json.dumps(out, ensure_ascii=False)
    assert "ws-secret-token" not in text
    assert "cookie-secret-value" not in text
    assert "bearer-secret-value" not in text
    assert "nested-secret" not in text


def test_broadcast_pre_redacted_wire_is_compact_and_leak_free() -> None:
    """端到端：rooms_updated 预脱敏载荷上线后零泄密且输出为紧凑 JSON。"""
    server, client = _server_with_client()
    rooms = PreRedactedBroadcast({
        "rooms": [{
            "room_id": "room-1",
            "stream_url": "https://cdn.example/live.flv",
            "streamer_name": "主播甲",
            "last_error": "",
        }],
    })
    asyncio.run(server.broadcast("rooms_updated", rooms, seq=3))
    wire = client.sent[0]
    # 紧凑分隔符：键/元素之间没有 ": " 与 ", "
    assert '": ' not in wire.replace('": "', "") or ': "' not in wire
    assert ", " not in wire
    data = json.loads(wire)
    assert data["type"] == "rooms_updated"
    assert data["data"]["_seq"] == 3
    assert data["data"]["rooms"][0]["streamer_name"] == "主播甲"
    assert "secret" not in wire


def test_broadcast_unmarked_wire_still_redacts_secrets() -> None:
    """未打标的敏感载荷广播时必须被全量脱敏（防线不被快路径绕过）。"""
    server, client = _server_with_client()
    payload = {
        "stream_url": "https://cdn.example/live.flv?token=wire-secret-token",
        "headers": {"Cookie": "SESSDATA=wire-cookie-secret"},
    }
    asyncio.run(server.broadcast("diagnostic", payload))
    wire = client.sent[0]
    assert "wire-secret-token" not in wire
    assert "wire-cookie-secret" not in wire


def test_json_dumps_is_compact_and_unicode_direct() -> None:
    out = _json_dumps({"名": "值", "n": 1, "arr": [1, 2]})
    assert out == '{"名":"值","n":1,"arr":[1,2]}'
    assert json.loads(out) == {"名": "值", "n": 1, "arr": [1, 2]}


def test_all_rooms_updated_producers_are_pre_redacted_and_guarded() -> None:
    """源码守卫：所有 rooms_updated 生产点都走预脱敏构造，_broadcast_rooms 全程兜底。"""
    src = (ROOT / "python-backend" / "handlers" / "room_handler.py").read_text(encoding="utf-8")
    # 统一引号风格后再切分（生产点同时存在单引号/双引号写法）
    normalized = src.replace('"', "'")
    blocks = normalized.split("'type': 'rooms_updated'")[1:]
    assert len(blocks) >= 7, f"rooms_updated 生产点数量异常: {len(blocks)}"
    for i, block in enumerate(blocks):
        data_line = next(
            line for line in block.splitlines() if "'data':" in line
        )
        assert "_pre_redacted_rooms_updated(" in data_line, (
            f"rooms_updated 生产点 #{i + 1} 未走单次脱敏快路径: {data_line.strip()}"
        )
    assert "_emit_rooms_updated_safe(_emit)" in src


# ── OPT-03c：pack_mse_frame 单次 join ──────────────────────────────────────


def test_pack_mse_frame_v1_exact_layout_and_roundtrip() -> None:
    payload = bytes(range(256)) * 64  # 16 KiB 任意内容
    frame = pack_mse_frame("segment", "room-1", payload)
    assert frame[:3] == MSE_MAGIC
    assert frame[3] == KIND_SEGMENT
    rid_len = int.from_bytes(frame[4:6], "big")
    assert rid_len == len(b"room-1")
    assert frame[6:6 + rid_len] == b"room-1"
    assert frame[6 + rid_len:] == payload  # 头部之后必须与 payload 逐字节一致
    assert unpack_mse_frame(frame) == ("mse_segment", "room-1", payload)


def test_pack_mse_frame_v2_exact_layout_and_roundtrip() -> None:
    payload = b"\x00\x01\x02\x03" * 32
    frame = pack_mse_frame("init", "room-2", payload, channel="review", stream_id="stream-9")
    assert frame[:3] == MS2_MAGIC
    msg_type, room_id, got, channel, stream_id = unpack_mse_frame(frame, include_channel=True)
    assert (msg_type, room_id, channel, stream_id) == ("mse_init", "room-2", "review", "stream-9")
    assert got == payload


def test_pack_mse_frame_large_payload_exact_equivalence() -> None:
    """750KiB 级分段（生产 MSE segment 量级）往返逐字节一致。"""
    payload = os.urandom(750 * 1024)
    frame = pack_mse_frame("segment", "r", payload)
    assert frame[:3] == b"MSE"
    assert int.from_bytes(frame[4:6], "big") == 1  # rid_len = len("r")
    assert frame[6:7] == b"r"
    assert frame[7:] == payload  # 头部之后必须与 payload 逐字节一致（单次 join）
    assert unpack_mse_frame(frame) == ("mse_segment", "r", payload)


def test_pack_mse_frame_accepts_numeric_kind() -> None:
    frame = pack_mse_frame(2, "room-3", b"px")
    assert unpack_mse_frame(frame) == ("mse_segment", "room-3", b"px")


# ── RISK-006（桥接侧）：_broadcast_rooms 超时不逃逸事件循环 ────────────────


def _register_room_handler(server, bridge):
    from handlers.room_handler import register_room_handlers

    register_room_handlers(server, bridge)


def test_emit_rooms_updated_safe_swallows_timeout(caplog) -> None:
    """编排线程阻塞超时（TimeoutError）必须被吞掉且留 WARNING。"""
    from handlers.room_handler import _emit_rooms_updated_safe

    calls: list[str] = []

    def _timeout_emit() -> None:
        calls.append("attempted")
        raise TimeoutError("orchestrator call timed out")

    with caplog.at_level(logging.WARNING):
        _emit_rooms_updated_safe(_timeout_emit)  # 不抛
    assert calls == ["attempted"]
    assert any("orchestrator busy" in r.getMessage() for r in caplog.records)


def test_emit_rooms_updated_safe_swallows_generic_exception(caplog) -> None:
    from handlers.room_handler import _emit_rooms_updated_safe

    def _boom() -> None:
        raise RuntimeError("unexpected")

    with caplog.at_level(logging.ERROR):
        _emit_rooms_updated_safe(_boom)  # 不抛
    assert any("swallowed to protect the event loop" in r.getMessage() for r in caplog.records)


def test_emit_rooms_updated_safe_passes_success_through() -> None:
    from handlers.room_handler import _emit_rooms_updated_safe

    ran: list[bool] = []
    _emit_rooms_updated_safe(lambda: ran.append(True))
    assert ran == [True]


def test_stop_recording_timeout_returns_pending_instead_of_false_failure() -> None:
    """stop_recording 超时 = 结果未知：回查未停时必须回 pending 态而非伪造失败。"""
    from handlers import recording_handlers

    class _TimeoutManager:
        def call(self, fn, *args, **kwargs):
            raise TimeoutError("orchestrator call timed out")

    class _TimeoutBridge:
        manager = _TimeoutManager()

        def queue_broadcast(self, msg):
            return None

    server = _FakeOnServer()
    broadcasts: list[str] = []
    _register_recording_with(
        server,
        bridge=_TimeoutBridge(),
        broadcast_rooms=lambda **_kw: broadcasts.append("x"),
    )
    handler = server.handlers["stop_recording"]

    async def _still_recording(*_args, **_kwargs):
        return False

    original_wait = recording_handlers.wait_recording_stopped
    recording_handlers.wait_recording_stopped = _still_recording
    try:
        resp = asyncio.run(handler({"room_id": "room-1"}))
    finally:
        recording_handlers.wait_recording_stopped = original_wait
    assert resp["success"] is False
    assert resp.get("pending") is True
    assert "不要重复点击" in resp.get("detail", "")
    assert "orchestrator call timed out" in resp["error"]
    assert broadcasts, "超时未停时状态广播必须照常发出"


def test_stop_recording_probe_failure_does_not_mask_original_error() -> None:
    """回查自身二次超时不得覆盖原始异常（RISK-006 生产日志实证的掩盖链）。"""
    from handlers import recording_handlers

    class _TimeoutManager:
        def call(self, fn, *args, **kwargs):
            raise TimeoutError("orchestrator call timed out")

    class _TimeoutBridge:
        manager = _TimeoutManager()

        def queue_broadcast(self, msg):
            return None

    server = _FakeOnServer()
    _register_recording_with(server, bridge=_TimeoutBridge())
    handler = server.handlers["stop_recording"]

    async def _exploding_probe(*_args, **_kwargs):
        raise TimeoutError("probe also timed out")

    original_wait = recording_handlers.wait_recording_stopped
    recording_handlers.wait_recording_stopped = _exploding_probe
    try:
        resp = asyncio.run(handler({"room_id": "room-1"}))  # 不抛
    finally:
        recording_handlers.wait_recording_stopped = original_wait
    assert resp["success"] is False
    assert resp.get("pending") is True
    assert "orchestrator call timed out" in resp["error"]  # 原始异常保留


def test_stop_recording_timeout_but_recheck_stopped_reports_success() -> None:
    """超时后回查确认已停：按成功回答（停止仍在编排线程跑完了）。"""
    from handlers import recording_handlers

    class _TimeoutManager:
        def call(self, fn, *args, **kwargs):
            raise TimeoutError("orchestrator call timed out")

    class _TimeoutBridge:
        manager = _TimeoutManager()

        def queue_broadcast(self, msg):
            return None

    saved: list = []
    history: list[dict] = [{"room_id": "room-1", "start_time": "2026-01-01T00:00:00"}]
    server = _FakeOnServer()
    _register_recording_with(
        server,
        bridge=_TimeoutBridge(),
        recording_history=history,
        save_recording_history=lambda h: saved.append(list(h)),
    )
    handler = server.handlers["stop_recording"]

    async def _stopped_probe(*_args, **_kwargs):
        return True

    original_wait = recording_handlers.wait_recording_stopped
    recording_handlers.wait_recording_stopped = _stopped_probe
    try:
        resp = asyncio.run(handler({"room_id": "room-1"}))
    finally:
        recording_handlers.wait_recording_stopped = original_wait
    assert resp["success"] is True
    assert resp.get("pending") is None
    # 录制历史在 executor 里落盘，且 end_time 已补
    assert saved and saved[0][0].get("end_time")


def test_start_recording_clears_mse_push_paused_on_new_epoch() -> None:
    """RISK-017：新录制 epoch 开跑必须清掉旧流的 backpressure 暂停。"""
    cleared: list[str] = []

    class _StartManager:
        def start_recording(self, *_args, **_kwargs):
            return True

        def get_recording_status(self, _room_id):
            return {
                "exists": True,
                "is_recording": True,
                "streamer_name": "主播甲",
                "platform_name": "测试平台",
                "last_error": "",
            }

        def get_room(self, _room_id):
            return None

    class _StartBridge:
        manager = _StartManager()

        def queue_broadcast(self, msg):
            return None

    server = _FakeOnServer()
    _register_recording_with(
        server,
        bridge=_StartBridge(),
        clear_mse_push_paused=cleared.append,
    )
    handler = server.handlers["start_recording"]
    resp = asyncio.run(handler({"room_id": "room-1"}))
    assert resp.get("success") is True
    assert cleared == ["room-1"]


# ── 测试脚手架：recording handlers 注册 ────────────────────────────────────


class _FakeOnServer:
    def __init__(self) -> None:
        self.handlers: dict = {}

    def on(self, message_type: str):
        def decorator(fn):
            self.handlers[message_type] = fn
            return fn
        return decorator


def _register_recording_with(
    server,
    *,
    bridge,
    recording_history: list | None = None,
    save_recording_history=None,
    clear_mse_push_paused=None,
    broadcast_rooms=None,
) -> None:
    from handlers.recording_handlers import register_recording_handlers

    register_recording_handlers(
        server,
        bridge=bridge,
        manager=bridge.manager,
        broadcast_rooms=broadcast_rooms or (lambda **_kw: None),
        bridge_executor=ThreadPoolExecutor(max_workers=1),
        recording_executor=ThreadPoolExecutor(max_workers=1),
        repair_executor=ThreadPoolExecutor(max_workers=1),
        recording_semaphore=asyncio.Semaphore(2),  # 生产传的是 asyncio.Semaphore（有 .locked()）
        recording_starting=set(),
        recording_wait_queue=[],
        recording_history=recording_history if recording_history is not None else [],
        recording_history_lock=threading.Lock(),
        max_recording_history=500,
        save_recording_history=save_recording_history or (lambda _h: None),
        load_settings=lambda: {},
        expand_user_path=lambda p: p,
        reattach_shared_preview=_noop_reattach_shared_preview,
        clear_mse_push_paused=clear_mse_push_paused,
    )


async def _noop_reattach_shared_preview(_room_id: str, _preview_enabled: bool) -> None:
    return None


# ── RISK-013：BroadcastHub 记账与丢弃可见性 ────────────────────────────────


def _drain_seqs(h: BroadcastHub) -> list[int]:
    out: list[int] = []
    while True:
        item = h.get_broadcast(block=False)
        if item is None:
            return out
        if "_seq" in item:
            out.append(int(item["_seq"]))


def test_evicted_droppables_are_counted_for_terminal_admission(hub) -> None:
    """995 关键 + 5 可丢弃 + 1 关键：驱逐的 5 条可丢弃必须全部计数。"""
    for i in range(995):
        hub.queue_broadcast({"type": "clip_completed", "data": {"n": i}})
    for i in range(5):
        hub.queue_broadcast({"type": "mse_segment", "data": {"n": i}})
    hub.queue_broadcast({"type": "clip_failed", "data": {"n": -1}})

    health = hub.broadcast_health()
    assert health["dropped_droppable"] == 5
    assert health["terminal_dropped"] == 0
    seqs = _drain_seqs(hub)
    assert len(seqs) == 996
    assert seqs == list(range(1, 997)), "队列顺序必须与序列号顺序一致"


def test_replay_race_counts_every_dropped_terminal(hub) -> None:
    """满队重放竞态：被拒幸存者及其后不再重放的全部带号消息都要计入。"""

    class _FlakyQueue(queue.Queue):
        def __init__(self, maxsize):
            super().__init__(maxsize)
            self.reject_at: int | None = None  # 第 N 次 put_nowait 拒绝（1-based）
            self._puts = 0

        def put_nowait(self, item):
            self._puts += 1
            if self.reject_at is not None and self._puts == self.reject_at:
                raise queue.Full()
            return super().put_nowait(item)

    fq = _FlakyQueue(maxsize=10)
    hub._broadcast_queue = fq
    for i in range(5):
        item = {"type": "clip_completed", "data": {}}
        item["_seq"] = i + 1
        fq.put_nowait(item)
    for _ in range(5):
        fq.put_nowait({"type": "mse_segment", "data": {}})
    hub._seq = 5
    fq._puts = 0  # 只统计 queue_broadcast 发起的 put（填充期的直写不入计）
    # put#1 = 新消息自身对满队的自然 Full；put#2 = survivor1 重放成功；
    # put#3 = survivor2 被拒 → 连同 survivor3..5 一共 4 条带号关键消息被丢
    fq.reject_at = 3
    hub.queue_broadcast({"type": "clip_failed", "data": {}})

    health = hub.broadcast_health()
    assert health["dropped_droppable"] == 5
    assert health["terminal_dropped"] == 4, "重放竞态丢弃的带号幸存者必须逐条计数"
    assert _drain_seqs(hub) == [1, 6]


def test_5000_cap_terminal_drop_keeps_seq_gap_visible(hub, monkeypatch, caplog) -> None:
    """5000 封顶：带号丢弃（不抹号），号段前推使前端缺号检测触发 resync。"""
    monkeypatch.setattr(broadcast_hub, "_SATURATION_RETRY_SEC", 0.05)
    monkeypatch.setattr(broadcast_hub, "_SATURATION_RETRY_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(broadcast_hub, "_SATURATION_FINAL_BLOCK_SEC", 0.05)
    # 先把队列换成 5000 硬上限再填满（模拟 _expand 广容到顶后的状态）；
    # 直写必须用 put_nowait —— 满队上阻塞 put 会把测试本身挂死。
    hub._broadcast_queue = queue.Queue(maxsize=5000)
    for i in range(5000):
        item = {"type": "clip_completed", "data": {"n": i}}
        item["_seq"] = i + 1
        hub._broadcast_queue.put_nowait(item)
    hub._seq = 5000

    with caplog.at_level(logging.ERROR, logger="broadcast_hub"):
        hub.queue_broadcast({"type": "clip_failed", "data": {"n": -1}})

    health = hub.broadcast_health()
    assert health["terminal_dropped"] == 1
    assert hub._broadcast_queue.qsize() == 5000  # 消息没有入队
    assert hub._seq == 5001, "号段必须提交：丢弃的号不能被回滚抹掉"
    assert any("DROPPED" in r.getMessage() for r in caplog.records)

    # 腾出一个位置后，下一条消息携带 5002 → 前端看到 5001 缺口 → resync
    hub._broadcast_queue.get_nowait()
    probe = {"type": "clip_completed", "data": {"probe": True}}
    hub.queue_broadcast(probe)
    assert probe["_seq"] == 5002


def test_last_value_slot_overwrites_and_drain_delivers_latest(hub) -> None:
    """生产者侧 last-value：同类型高频消息只保留最新一份，drain 投递最新态。"""
    for v in range(1, 4):
        hub.queue_broadcast({"type": "rooms_updated", "data": {"v": v}})
    assert hub.get_broadcast(block=False) is None, "last-value 类型不得再占队列空间"
    merged = drain_merge_broadcasts(hub)
    assert len(merged) == 1
    assert merged[0]["type"] == "rooms_updated"
    assert merged[0]["data"] == {"v": 3}
    assert "_seq" not in merged[0]


def test_slot_message_follows_numbered_queue_messages(hub) -> None:
    """槽位在队列之后拉取：先入队的关键消息先投递，槽内最新态殿后。"""
    hub.queue_broadcast({"type": "clip_completed", "data": {"n": 1}})
    hub.queue_broadcast({"type": "system_stats", "data": {"cpu": 1}})
    merged = drain_merge_broadcasts(hub)
    assert [m["type"] for m in merged] == ["clip_completed", "system_stats"]
    assert merged[0]["_seq"] == 1
    assert "_seq" not in merged[1]


def test_broadcast_health_reports_pending_slot(hub) -> None:
    hub.queue_broadcast({"type": "rooms_updated", "data": {}})
    assert hub.broadcast_health()["pending_last_value"] == 1
    hub.pull_pending_last_value()
    assert hub.broadcast_health()["pending_last_value"] == 0


def test_drain_merge_pulls_slot_for_fake_bridges_without_slot() -> None:
    """无槽位的 duck-typed bridge（旧测试桩）不得被 drain 破坏。"""

    class _FakeBridge:
        def __init__(self, messages):
            self._q = list(messages)

        def get_broadcast(self, block: bool = False):
            if not self._q:
                return None
            return self._q.pop(0)

    bridge = _FakeBridge([{"type": "rooms_updated", "data": {"rooms": [1]}}])
    merged = drain_merge_broadcasts(bridge)
    assert len(merged) == 1


# ── RISK-013：align_preview_audio 上限与离循环解码 ─────────────────────────


def test_alignment_limits_are_tightened() -> None:
    from handlers import alignment_handlers

    assert alignment_handlers._MAX_ALIGN_ROOMS == 16
    assert alignment_handlers._MAX_PCM_BASE64_BYTES == 2 * 1024 * 1024


def _b64_pcm(samples: int, rate: int = 16000) -> str:
    import base64

    import numpy as np

    t = np.arange(samples, dtype=np.float32) / rate
    wave = (0.5 * np.sin(2 * 3.14159265 * 440.0 * t)).astype(np.float32)
    return base64.b64encode(wave.tobytes()).decode("ascii")


def test_decode_align_rooms_skips_bad_payloads_but_keeps_good_ones() -> None:
    from handlers.alignment_handlers import _decode_align_rooms

    good = _b64_pcm(16000)
    audio_map, skipped, error = _decode_align_rooms([
        ("r1", 16000, good),
        ("r2", 16000, "!!!not-base64!!!"),
        ("r3", 16000, _b64_pcm(100)),  # 样本过少 → 跳过
    ])
    assert error is None
    assert list(audio_map) == ["r1"]
    assert {rid for rid, _ in skipped} == {"r2", "r3"}


def test_decode_align_rooms_first_error_aborts() -> None:
    from handlers.alignment_handlers import _decode_align_rooms

    # 15s+1sample 超时长上限 → 整次失败
    audio_map, _skipped, error = _decode_align_rooms([
        ("r1", 16000, _b64_pcm(16000 * 15 + 1)),
    ])
    assert audio_map == {}
    assert error is not None and "15 秒上限" in error

    # 采样率不一致 → 整次失败
    _am, _sk, error2 = _decode_align_rooms([
        ("r1", 16000, _b64_pcm(16000)),
        ("r2", 8000, _b64_pcm(8000, rate=8000)),
    ])
    assert error2 is not None and "采样率不一致" in error2


class _AlignFakeServer:
    def __init__(self) -> None:
        self.handlers: dict = {}

    def on(self, message_type: str):
        def decorator(fn):
            self.handlers[message_type] = fn
            return fn
        return decorator


class _AlignManager:
    def call(self, fn, *args, **kwargs):
        return fn()

    def get_room(self, _room_id):
        return None


class _AlignBridge:
    manager = _AlignManager()

    def queue_broadcast(self, msg):
        return None


def _register_alignment(monkeypatch, executor):
    from handlers import alignment_handlers

    server = _AlignFakeServer()
    alignment_handlers.register_alignment_handlers(
        server,
        bridge=_AlignBridge(),
        manager=_AlignBridge.manager,
        broadcast_rooms=lambda **_kw: None,
        bridge_executor=ThreadPoolExecutor(max_workers=1),
        recording_executor=executor,
    )
    # 轻桩 timeline 依赖：只验证解码卸载与请求编排，不验证 DSP/时间轴细节
    fake_svc = SimpleNamespace(
        get_active_timeline_for_room=lambda _rid: None,
        invalidate_timeline=lambda *_a, **_k: None,
        create_timeline=lambda *_a, **_k: SimpleNamespace(timeline_id="t1"),
    )
    monkeypatch.setattr(alignment_handlers, "get_timeline_service", lambda: fake_svc)
    monkeypatch.setattr(
        alignment_handlers,
        "build_room_snapshots_from_align",
        lambda ref, **_kw: {"r1": {}, "r2": {}},
    )
    monkeypatch.setattr(alignment_handlers, "timeline_to_dict", lambda _ctx: {"timeline_id": "t1"})
    return server.handlers["align_preview_audio"]


def test_align_handler_rejects_more_than_16_rooms(monkeypatch) -> None:
    handler = _register_alignment(monkeypatch, ThreadPoolExecutor(max_workers=1))
    rooms = [{"room_id": f"r{i}", "sample_rate": 16000, "pcm_base64": ""} for i in range(17)]
    resp = asyncio.run(handler({"rooms": rooms}))
    assert resp["success"] is False
    assert "上限 16" in resp["error"]


def test_align_handler_rejects_oversized_room_payload(monkeypatch) -> None:
    from handlers import alignment_handlers

    handler = _register_alignment(monkeypatch, ThreadPoolExecutor(max_workers=1))
    oversized = "A" * (alignment_handlers._MAX_PCM_BASE64_BYTES + 1)
    rooms = [
        {"room_id": "r1", "sample_rate": 16000, "pcm_base64": _b64_pcm(16000)},
        {"room_id": "r2", "sample_rate": 16000, "pcm_base64": oversized},
    ]
    resp = asyncio.run(handler({"rooms": rooms}))
    assert resp["success"] is False
    assert "过大" in resp["error"]


def test_align_handler_decodes_off_event_loop(monkeypatch) -> None:
    """12 房 base64 解码必须离开 asyncio 事件循环（recording_executor 执行）。"""
    from handlers import alignment_handlers

    main_thread = threading.get_ident()
    seen_threads: dict[str, int] = {}
    real_decode = alignment_handlers._decode_align_rooms

    def _spy_decode(jobs):
        seen_threads["decode"] = threading.get_ident()
        return real_decode(jobs)

    monkeypatch.setattr(alignment_handlers, "_decode_align_rooms", _spy_decode)

    # align 计算也打桩（避免真 FFT），但同样记录执行线程
    fake_result = SimpleNamespace(
        success=True,
        offsets={"r1": 0.0, "r2": 0.5},
        correlation_scores={"r1": 0.9, "r2": 0.9},
        reference_room_id="r1",
        method="preview_audio",
    )

    import lsc.editor.audio_aligner as audio_aligner

    monkeypatch.setattr(audio_aligner, "align_audio_map", lambda *_a, **_k: fake_result)

    executor = ThreadPoolExecutor(max_workers=2)
    try:
        handler = _register_alignment(monkeypatch, executor)
        rooms = [
            {"room_id": "r1", "sample_rate": 16000, "pcm_base64": _b64_pcm(16000)},
            {"room_id": "r2", "sample_rate": 16000, "pcm_base64": _b64_pcm(16000)},
        ]
        resp = asyncio.run(handler({"rooms": rooms}))
    finally:
        executor.shutdown(wait=False)
    assert resp["success"] is True
    assert resp["offsets"] == {"r1": 0.0, "r2": 0.5}
    assert seen_threads["decode"] != main_thread, "base64 解码不得在事件循环线程执行"


# ── RISK-016：统一 bootstrap / 停机链 / 持久化拆锁 ─────────────────────────


def test_close_ws_loop_closes_loop_on_clean_path() -> None:
    import main as main_module

    loop = asyncio.new_event_loop()

    async def _spin():
        await asyncio.Event().wait()

    broadcaster = loop.create_task(_spin())
    main_module._close_ws_loop(broadcaster, loop)
    assert loop.is_closed()
    assert broadcaster.cancelled()


def test_close_ws_loop_closes_loop_even_when_cancelled_error_raised(monkeypatch) -> None:
    """CancelledError 继承 BaseException：不能让它跳过 loop.close()。"""
    import main as main_module

    loop = asyncio.new_event_loop()

    async def _spin():
        await asyncio.Event().wait()

    spin_coro = _spin()
    broadcaster = loop.create_task(spin_coro)

    real_ruc = loop.run_until_complete

    def _exploding_ruc(coro):
        coro.close()
        raise asyncio.CancelledError()

    monkeypatch.setattr(loop, "run_until_complete", _exploding_ruc)
    main_module._close_ws_loop(broadcaster, loop)
    spin_coro.close()
    assert loop.is_closed(), "CancelledError 路径上 loop 也必须被关闭"
    del real_ruc  # 仅证明存在原始实现（保留引用避免 lint 未使用告警语义歧义）


def test_stop_joins_thread_and_warns_when_still_alive(monkeypatch, caplog) -> None:
    """join 超时后线程仍活着必须升级 WARNING（RISK-016）。"""
    import main as main_module
    from handlers import room_handler

    monkeypatch.setattr(room_handler, "shutdown_room_handlers", lambda timeout_sec=None: {})
    monkeypatch.setattr(main_module, "flush_pending_room_saves", lambda **_kw: True)

    backend = object.__new__(main_module.LSCWebSocketBackend)
    backend.manager = SimpleNamespace(shutdown=lambda **_kw: None)
    backend.server = SimpleNamespace(_server=SimpleNamespace(close=lambda: None))
    backend.bridge = SimpleNamespace()
    backend._ws_thread = SimpleNamespace(
        join=lambda timeout=None: None,
        is_alive=lambda: True,  # 模拟 3s 后仍未退出
    )
    backend._loop = None
    backend._stop_event = None
    backend._shutdown = False
    backend._main_stop = threading.Event()
    backend._stop_lock = threading.Lock()
    backend._parent_watch_thread = None

    with caplog.at_level(logging.WARNING):
        backend.stop()  # 不得抛
    assert backend._main_stop.is_set()
    assert any("still alive" in r.getMessage() for r in caplog.records)


def test_persistence_locks_are_independent(tmp_path, monkeypatch) -> None:
    """save_analysis_results 的 os.fsync 阻塞不得拖住 save_rooms（RISK-016 拆锁）。"""
    persistence = importlib.import_module("persistence")

    gate = threading.Event()
    release = threading.Event()
    real_fsync = os.fsync

    def _gated_fsync(fd):
        gate.set()
        assert release.wait(timeout=10), "save_rooms 被分析落盘阻塞 —— 锁没有拆开"
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _gated_fsync)

    video = tmp_path / "a.mp4"
    video.write_bytes(b"\x00" * 16)
    rooms_path = tmp_path / "rooms.json"

    analysis_done = threading.Event()

    def _blocking_analysis_save():
        assert persistence.save_analysis_results(str(video), "r1", "manual", [])
        analysis_done.set()

    worker = threading.Thread(target=_blocking_analysis_save, daemon=True)
    worker.start()
    try:
        assert gate.wait(timeout=10), "分析落盘线程未进入 fsync"
        # 分析线程正卡在 fsync（持有 _analysis_lock）：rooms 落盘必须照常完成
        started = time.monotonic()
        assert persistence.save_rooms([{"room_id": "r1", "room_url": "https://live.example/1"}], rooms_path)
        elapsed = time.monotonic() - started
        assert elapsed < 5.0, f"save_rooms 被阻塞了 {elapsed:.2f}s —— _rooms_lock 未独立"
    finally:
        release.set()
        worker.join(timeout=10)
    assert analysis_done.is_set()


def test_recording_history_has_bak_durability(tmp_path) -> None:
    """录制历史与 rooms.json 同口径：.bak 备份 + 损坏恢复 + 原子替换。"""
    persistence = importlib.import_module("persistence")
    hist_path = tmp_path / "recording_history.json"

    assert persistence.save_recording_history([{"room_id": "r1"}], hist_path)
    assert persistence.save_recording_history(
        [{"room_id": "r1"}, {"room_id": "r2"}], hist_path
    )
    bak = tmp_path / "recording_history.json.bak"
    assert bak.exists(), "覆盖前必须留 .bak"

    # 主文件写坏 → 从 .bak 恢复**上一版好文件**（.bak 语义：覆盖前快照）
    hist_path.write_text("{corrupted", encoding="utf-8")
    loaded = persistence.load_recording_history(hist_path)
    assert [r["room_id"] for r in loaded] == ["r1"]

    # 上限裁剪
    many = [{"room_id": f"r{i}"} for i in range(600)]
    assert persistence.save_recording_history(many, hist_path)
    assert len(persistence.load_recording_history(hist_path, max_entries=500)) == 500


def test_room_handler_recording_history_delegates_to_persistence(tmp_path, monkeypatch) -> None:
    """room_handler 的历史读写必须走 persistence（.bak 耐久度 + 独立锁）。"""
    from handlers import room_handler

    hist_path = tmp_path / "recording_history.json"
    monkeypatch.setattr(room_handler, "RECORDING_HISTORY_FILE", str(hist_path))
    room_handler._save_recording_history([{"room_id": "r1", "title": "t"}])
    assert hist_path.exists()
    loaded = room_handler._load_recording_history()
    assert loaded and loaded[0]["room_id"] == "r1"

    # 第二次写入留 .bak → 主文件损坏后 room_handler 读取经 .bak 恢复
    room_handler._save_recording_history([{"room_id": "r2"}])
    hist_path.write_text("not-json", encoding="utf-8")
    recovered = room_handler._load_recording_history()
    assert [r["room_id"] for r in recovered] == ["r1"]  # .bak = 覆盖前快照


def _spawn_sleeper() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_instance_lock_rejects_live_owner_and_reclaims_stale(tmp_path) -> None:
    """活 PID 占据 → 拒绝；持有者死亡 → 陈旧锁自动回收。"""
    persistence = importlib.import_module("persistence")
    lock_path = tmp_path / persistence.INSTANCE_LOCK_FILENAME

    sleeper = _spawn_sleeper()
    try:
        lock_path.write_text(f"{sleeper.pid} 2026-01-01T00:00:00\n", encoding="utf-8")
        ok, message = persistence.acquire_instance_lock(tmp_path)
        assert not ok, "活 PID 持有时必须拒绝"
        assert str(sleeper.pid) in message
        assert persistence._instance_lock_fh is None
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)

    # 持有者已死：陈旧锁回收成功
    ok2, _msg2 = persistence.acquire_instance_lock(tmp_path)
    assert ok2
    assert persistence._instance_lock_fh is not None
    persistence.release_instance_lock(tmp_path)
    assert not lock_path.exists()


def test_instance_lock_is_idempotent_for_same_process(tmp_path) -> None:
    persistence = importlib.import_module("persistence")
    ok, _ = persistence.acquire_instance_lock(tmp_path)
    assert ok
    ok2, msg2 = persistence.acquire_instance_lock(tmp_path)
    assert ok2 and "already owned" in msg2
    persistence.release_instance_lock(tmp_path)
    assert not (tmp_path / persistence.INSTANCE_LOCK_FILENAME).exists()


def test_instance_lock_honors_allow_multi_env(tmp_path, monkeypatch) -> None:
    persistence = importlib.import_module("persistence")
    monkeypatch.setenv("LSC_ALLOW_MULTI_INSTANCE", "1")
    ok, message = persistence.acquire_instance_lock(tmp_path)
    assert ok
    assert "skipped" in message
    persistence.release_instance_lock(tmp_path)


def test_bootstrap_runtime_runs_lock_restore_heal(tmp_path, monkeypatch) -> None:
    """统一 bootstrap：实例锁 → 房间恢复 → 录像自愈，按序执行且返回成功。"""
    persistence = importlib.import_module("persistence")
    main_module = importlib.import_module("main")
    from handlers import room_handler

    monkeypatch.setattr(persistence, "_PERSISTENCE_ROOT", tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        room_handler, "restore_persisted_rooms", lambda _manager: calls.append("restore") or 3
    )
    monkeypatch.setattr(
        main_module, "_heal_orphan_recordings", lambda _manager: calls.append("heal") or []
    )

    assert main_module.bootstrap_runtime(object(), log=logging.getLogger("test.bootstrap"))
    assert calls == ["restore", "heal"]
    main_module.release_instance_lock()
    assert not (tmp_path / persistence.INSTANCE_LOCK_FILENAME).exists()


def test_bootstrap_runtime_aborts_when_data_dir_owned(tmp_path, monkeypatch) -> None:
    """数据目录被另一个活实例占用：bootstrap 必须返回 False 且不碰恢复/自愈。"""
    persistence = importlib.import_module("persistence")
    main_module = importlib.import_module("main")
    from handlers import room_handler

    monkeypatch.setattr(persistence, "_PERSISTENCE_ROOT", tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        room_handler, "restore_persisted_rooms", lambda _manager: calls.append("restore")
    )
    monkeypatch.setattr(
        main_module, "_heal_orphan_recordings", lambda _manager: calls.append("heal")
    )

    sleeper = _spawn_sleeper()
    try:
        (tmp_path / persistence.INSTANCE_LOCK_FILENAME).write_text(
            f"{sleeper.pid} 2026-01-01T00:00:00\n", encoding="utf-8"
        )
        ok = main_module.bootstrap_runtime(object(), log=logging.getLogger("test.bootstrap"))
        assert not ok
        assert calls == [], "锁被占用时不得执行恢复/自愈"
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)


def test_all_three_entries_call_shared_bootstrap() -> None:
    """源码守卫：server.py __main__ 与 start.py 都走 main.bootstrap_runtime。"""
    server_src = (ROOT / "python-backend" / "server.py").read_text(encoding="utf-8")
    start_src = (ROOT / "python-backend" / "start.py").read_text(encoding="utf-8")
    main_src = (ROOT / "python-backend" / "main.py").read_text(encoding="utf-8")
    assert "from main import bootstrap_runtime" in server_src
    assert "_setup_logging, bootstrap_runtime" in start_src or "from main import bootstrap_runtime" in start_src
    assert "if not bootstrap_runtime(" in main_src
    assert "def bootstrap_runtime(" in main_src
    # main 入口的 _run_ws_server 不再自带恢复（上移到 bootstrap）
    run_ws_body = main_src.split("def _run_ws_server", 1)[1].split("def ", 2)[0]
    assert "restore_persisted_rooms" not in run_ws_body


# ── RISK-017（后端侧）：epoch 轮换清除背压暂停 ─────────────────────────────


@pytest.fixture()
def _clean_mse_pause_state():
    from handlers import room_handler

    with room_handler._mse_push_paused_lock:
        room_handler._mse_push_paused.clear()
        room_handler._mse_push_paused_at.clear()
        room_handler._mse_push_dropped.clear()
    yield
    with room_handler._mse_push_paused_lock:
        room_handler._mse_push_paused.clear()
        room_handler._mse_push_paused_at.clear()
        room_handler._mse_push_dropped.clear()


def test_set_preview_epoch_clears_mse_push_paused(_clean_mse_pause_state) -> None:
    """preview_epoch_id 轮换（预览重启 / 重连换代）必须清掉旧流的暂停标记。"""
    from handlers import room_handler

    room = SimpleNamespace(room_id="room-1", preview_epoch_id="old", clear_preview_clock=None)
    with room_handler._mse_push_paused_lock:
        room_handler._mse_push_paused.add("room-1")
        room_handler._mse_push_paused_at["room-1"] = time.monotonic()
        room_handler._mse_push_dropped["room-1"] = 7

    room_handler._set_preview_epoch(room, "new-epoch")

    assert room.preview_epoch_id == "new-epoch"
    paused, paused_at, dropped = room_handler._mse_pause_snapshot("room-1")
    assert paused is False
    assert paused_at is None
    assert dropped == 0


def test_recording_epoch_rotation_sites_covered(_clean_mse_pause_state) -> None:
    """源码守卫：_set_preview_epoch（全部轮换收口）内含背压清理。"""
    src = (ROOT / "python-backend" / "handlers" / "room_handler.py").read_text(encoding="utf-8")
    body = src.split("def _set_preview_epoch", 1)[1].split("\ndef ", 1)[0]
    assert "_clear_mse_push_paused(" in body
    # 新录制开跑的 handler 侧清理
    rec_src = (
        (ROOT / "python-backend" / "handlers" / "recording_handlers.py")
        .read_text(encoding="utf-8")
    )
    assert "clear_mse_push_paused" in rec_src
