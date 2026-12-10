"""REC-01：批量停止录制必须并发（而不是逐房串行）。

**修复前的串行点**（实测，不是推测）：
1. ``server.py`` 单连接 ``async for message: await dispatch(message)`` —— N 条
   ``stop_recording`` 消息逐条 await；
2. 每条 handler 又 await 一次 ``manager.call``；
3. ``RoomOrchestrator`` 是单线程 actor，而 ``stop_recording`` 的阻塞段
   （``stop_recording_sink`` 三级优雅停止 + join 线程、定稿改名、ffprobe）
   **就地**在编排线程执行 ⇒ N 房必然排队。

⚠️ 关键反例：**"调用方并发 call()" 无效**。6 个线程各自 ``call(stop_recording)``
仍全部排在同一条编排线程上（见 ``test_caller_side_concurrency_does_not_help``）。
真正的解法是把阻塞段投 worker 池，且**并发等待必须发生在调用方线程**
（在 actor 内等 worker 会死锁：worker 要经 ``call`` 回 actor 定稿）。

测试用**注入固定延迟的假 controller** 做确定性验证，不依赖真实 ffmpeg 计时。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime

import pytest

from lsc.config import LscConfig

#: 单房注入的停止耗时。够大以压过线程调度噪声，够小以保持 CI 快速。
STOP_DELAY_SEC = 0.1

#: 计时类判据的采样轮数：取中位数，规避冷启动抖动（见对应用例文档串）。
_TIMING_ROUNDS = 3


def _patch_config(monkeypatch) -> None:
    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(
            ffmpeg_path="ffmpeg",
            ffprobe_path="ffprobe",
            shared_ingest_enabled=False,
        ),
    )


class _SlowController:
    """``stop_recording`` 固定耗时 ``STOP_DELAY_SEC`` 的假控制器。"""

    def __init__(self) -> None:
        self.stream_url = ""
        self.input_args: list[str] = []
        self.is_recording = True

    def stop_recording(self):
        time.sleep(STOP_DELAY_SEC)
        return True, 1.0, ""

    def stop_recording_async(self) -> bool:
        time.sleep(STOP_DELAY_SEC)
        return True


@pytest.fixture()
def manager(monkeypatch):
    from lsc.core.orchestrator import RoomOrchestrator

    _patch_config(monkeypatch)
    mgr = RoomOrchestrator(controller_factory=_SlowController)
    monkeypatch.setattr(mgr, "save_rooms", lambda: 0)
    mgr.start()
    try:
        yield mgr
    finally:
        try:
            mgr.shutdown()
        except Exception:
            pass


def _add_recording_rooms(mgr, count: int) -> list[str]:
    room_ids: list[str] = []
    for index in range(count):
        room = mgr.add_room(f"https://example.com/live{index}.m3u8")
        room.is_connected = True
        room.is_recording = True
        room_ids.append(room.room_id)
    return room_ids


def _reset_recording(mgr, room_ids: list[str]) -> None:
    for room_id in room_ids:
        mgr.get_room(room_id).is_recording = True


def _elapsed(fn) -> tuple[float, object]:
    started = time.monotonic()
    result = fn()
    return time.monotonic() - started, result


_bench_metrics: list[dict[str, object]] = []


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.01) -> bool:
    """轮询等待异步条件（时长探测是后台线程，不阻塞停止路径）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _run_gated(
    gate: _OverlapProbe, call, *, rounds: int = 2, timeout: float = 5.0
):
    """在观测线程的放行下执行 ``call``，返回 ``(elapsed, result)``。

    停止动作跑在**独立线程**里，主线程充当观测者：每观测到一次"≥expected
    个停止段同时在场"就放行一批（``rounds`` 批），最后放行剩余并等待结束。
    串行实现永远凑不齐一批 ⇒ 每轮等满 ``timeout`` ⇒ 用例快速失败而不是挂死。
    """
    outcome: dict[str, object] = {}

    def _target() -> None:
        started = time.monotonic()
        try:
            outcome["result"] = call()
        except BaseException as exc:  # noqa: BLE001 - 交给断言报告
            outcome["error"] = exc
        outcome["elapsed"] = time.monotonic() - started

    worker = threading.Thread(target=_target, name="gated-batch-stop", daemon=True)
    worker.start()
    for _ in range(rounds):
        if not gate.observe_overlap(timeout):
            break
    gate.release_all()
    worker.join(timeout + 30.0)
    assert not worker.is_alive(), "批量停止在闸门放行后仍未结束"
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return float(outcome.get("elapsed", 0.0)), outcome.get("result")


def _log_bench(label: str, elapsed: float, probe: _OverlapProbe) -> None:
    """记录一条**非门禁**的墙钟/并发数值（只供报告对照，不做断言）。

    并发机与冷启动会让墙钟在 200~650ms 间浮动，所以数值不进断言；但保留它
    便于人工判断"并发是否真的生效"（配合 ``max_in_flight``/``waves``）。
    """
    _bench_metrics.append({
        "label": label,
        "elapsed_ms": round(elapsed * 1000),
        "max_in_flight": probe.max_in_flight,
        "waves": probe.waves,
    })


class _OverlapProbe:
    """用同步原语观测"同时在场"的停止段，替代计时判据。

    * ``enter`` 登记在场数，达到 ``expected`` 时置 ``overlap_observed`` ——
      串行实现永远达不到，用它做**确定性**的交叠断言；
    * 每个停止段在观测到交叠前停住（``_release``），随后立即离开闸门，
      所以既是确定性判据又不拖慢用例；
    * ``wave`` 计数：在场数从 0 变 1 算一轮，用来验证上界确实在分批。
    """

    #: 闸门兜底时间：即使断言失败也不能让 worker 永久阻塞。
    MAX_HOLD_SEC = 10.0

    def __init__(
        self, *, expected: int, participants: int, hold_sec: float = MAX_HOLD_SEC
    ) -> None:
        self.expected = expected
        self.participants = participants
        self.hold_sec = hold_sec
        self.stream_url = ""
        self.input_args: list[str] = []
        self.is_recording = True
        self.video_path = ""
        self.dvr_output_path = ""
        self.total_sec = 0
        self._lock = threading.Lock()
        self._release = threading.Event()
        self.overlap_observed = threading.Event()
        self.in_flight = 0
        self.max_in_flight = 0
        self.waves = 0
        self.completed = 0
        self.overlap_observed_at = 0

    def enter(self) -> None:
        with self._lock:
            if self.in_flight == 0:
                self.waves += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            became_concurrent = self.in_flight >= self.expected
            self.overlap_observed_at = max(
                self.overlap_observed_at, self.max_in_flight
            )
        if became_concurrent:
            self.overlap_observed.set()
        # 观测线程（``observe_overlap`` / 调用方）在交叠确认后放行全部；
        # 串行实现到不了 ``became_concurrent``，只能等 ``MAX_HOLD_SEC`` 兜底 ——
        # 用例随即断言失败，且不会挂死 CI。
        self._release.wait(self.hold_sec)
        with self._lock:
            self.in_flight -= 1
            self.completed += 1
            if self.completed >= self.participants:
                self._release.set()

    def observe_overlap(self, timeout: float = 5.0) -> bool:
        """调用方线程等待"已有 ≥expected 个停止段同时在场"，然后放行全部。"""
        observed = self.overlap_observed.wait(timeout)
        self.release_all()
        return observed

    def release_all(self) -> None:
        self._release.set()

    def stop_recording(self) -> bool:
        self.enter()
        self.is_recording = False
        return True

    def stop_recording_async(self) -> bool:
        self.enter()
        self.is_recording = False
        return True

    def report(self) -> str:
        return (
            f"max_in_flight={self.max_in_flight} waves={self.waves} "
            f"completed={self.completed}/{self.participants} "
            f"expected_overlap={self.expected}"
        )


def test_batch_stop_is_concurrent_not_serial(manager) -> None:
    """6 房批量停止必须并发：单房停止段交叠执行，而不是逐房串行。

    **判据不依赖计时**（并发机 / 冷启动抖动会把墙钟判据打穿，实测同一实现
    在 219ms 与 422ms 之间浮动）。改为在假控制器里用**同步原语**直接观测交叠：

    * 每个进入 ``stop_recording`` 的 worker 先 ``entered`` 计数；
    * 阻塞在闸门上，直到**观测线程**确认"已有 ≥2 个 stopping 同时在场"再放行；
    * 串行实现永远只有 1 个在场 ⇒ 观测超时 ⇒ 断言失败（不依赖墙钟）。

    末段保留一条**非门禁**的墙钟记录（只打印，供人工对照）。
    """
    room_ids = _add_recording_rooms(manager, 6)
    gate = _OverlapProbe(expected=2, participants=len(room_ids))
    for room_id in room_ids:
        manager.get_room(room_id).controller = gate

    elapsed, results = _run_gated(
        gate, lambda: manager.stop_recordings(room_ids)
    )

    assert results == {room_id: True for room_id in room_ids}
    assert gate.max_in_flight >= 2, (
        "批量停止没有交叠：任一时刻只有 1 个停止段在跑（逐房串行）"
    )
    assert gate.overlap_observed.is_set(), gate.report()
    _log_bench("批量停止 6 房（并发观测）", elapsed, gate)


def test_batch_stop_respects_concurrency_bound(manager) -> None:
    """并发度必须有上界：``max_concurrency=2`` 时在场数不得超过 2。

    **判据不依赖计时**：让每个停止段都停在闸门上，观测线程统计"最大在场数"。
    上界失效（一次全起）⇔ 在场数 > 2；上界生效 ⇔ 恰为 2。
    ``waves`` 记录"从 0 变 1"的轮次，用来确认 6 房确实分多轮而不是只跑了一轮。
    """
    room_ids = _add_recording_rooms(manager, 6)
    gate = _OverlapProbe(expected=2, participants=len(room_ids))
    for room_id in room_ids:
        manager.get_room(room_id).controller = gate

    elapsed, results = _run_gated(
        gate,
        lambda: manager.stop_recordings(room_ids, max_concurrency=2),
        rounds=1,
    )

    assert results == {room_id: True for room_id in room_ids}
    assert gate.max_in_flight == 2, gate.report()
    assert gate.waves >= 2, gate.report()
    _log_bench("批量停止 6 房（上界 2）", elapsed, gate)


def test_caller_side_concurrency_does_not_help(manager) -> None:
    """反例守卫：**调用方并发 call() 不能提速**（串行点在 actor 内部）。

    这条用例把"为什么不能选方案一"钉死：6 个线程各调一次 stop_recording，
    它们仍排在同一条编排线程上 ⇒ 停止段**永不交叠**。若将来有人把批量停止
    改回"调用方并发"，交叠断言会立刻暴露。

    **判据不依赖计时**：用 ``_OverlapProbe`` 观测在场数；每个停止段只等
    ``PAIRING_SEC``——足够长，让"真并发"有机会凑到 2 个在场；串行实现则
    始终只有 1 个。最后放行剩余线程，不拖慢用例。
    """
    pairing_sec = 0.3
    room_ids = _add_recording_rooms(manager, 6)
    gate = _OverlapProbe(expected=2, participants=len(room_ids), hold_sec=pairing_sec)
    for room_id in room_ids:
        manager.get_room(room_id).controller = gate

    errors: list[BaseException] = []

    def _one(room_id: str) -> None:
        try:
            manager.call(
                lambda: type(manager).stop_recording(manager, room_id),
                timeout=30.0,
            )
        except BaseException as exc:  # noqa: BLE001 - 收集后统一断言
            errors.append(exc)

    threads = [threading.Thread(target=_one, args=(rid,)) for rid in room_ids]
    for thread in threads:
        thread.start()
    gate.observe_overlap(pairing_sec * 3)
    for thread in threads:
        thread.join(timeout=30.0)

    assert errors == []
    assert not gate.overlap_observed.is_set(), (
        "调用方并发竟然交叠了？说明 actor 不再是串行点，本用例的前提需重新核对"
        f"（{gate.report()}）"
    )
    assert gate.max_in_flight == 1, gate.report()


def test_stop_recording_all_uses_the_parallel_path(manager) -> None:
    """``stop_recording_all`` 必须走并发路径（否则就是改造没接线）。

    与批量入口同一判据：用 ``_OverlapProbe`` 观测交叠，不依赖墙钟。
    """
    room_ids = _add_recording_rooms(manager, 6)
    gate = _OverlapProbe(expected=2, participants=len(room_ids))
    for room_id in room_ids:
        manager.get_room(room_id).controller = gate

    elapsed, results = _run_gated(gate, manager.stop_recording_all)

    assert results == {room_id: True for room_id in room_ids}
    assert gate.max_in_flight >= 2, gate.report()
    assert gate.overlap_observed.is_set(), gate.report()
    _log_bench("stop_recording_all 6 房", elapsed, gate)


def test_partial_failure_does_not_abort_the_batch(manager) -> None:
    """部分失败不得中断其余：单房抛异常只让它自己 False，其余照常停。"""
    room_ids = _add_recording_rooms(manager, 4)
    boom_id = room_ids[1]

    original = type(manager)._stop_recording_body

    def _flaky(self, room_id: str) -> bool:
        if room_id == boom_id:
            raise RuntimeError("injected stop failure")
        return original(self, room_id)

    # 必须打在**类**上：worker 走 type(self)._stop_recording_body，实例属性不生效。
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(type(manager), "_stop_recording_body", _flaky)
    try:
        results = manager.stop_recordings(room_ids)
    finally:
        monkeypatch.undo()

    assert results[boom_id] is False
    assert all(results[rid] is True for rid in room_ids if rid != boom_id)
    # 其余房间必须真的被停掉（不是只返回了 True）
    assert all(manager.get_room(rid).is_recording is False for rid in room_ids if rid != boom_id)


def test_unknown_and_duplicate_ids_are_handled(manager) -> None:
    """未知房间如实返回 False；重复 id 去重，不重复定稿。"""
    room_ids = _add_recording_rooms(manager, 2)

    results = manager.stop_recordings([room_ids[0], room_ids[0], "does-not-exist", ""])

    assert results == {room_ids[0]: True, "does-not-exist": False}
    assert manager.get_room(room_ids[0]).is_recording is False


def test_already_stopped_room_reports_false_without_rework(manager) -> None:
    """幂等：没在录且无控制器的房间直接 False，不占 worker 名额、不重复定稿。"""
    room_ids = _add_recording_rooms(manager, 1)
    room = manager.get_room(room_ids[0])
    room.is_recording = False
    room.controller = None

    results = manager.stop_recordings(room_ids)

    assert results == {room_ids[0]: False}


def test_empty_input_is_a_no_op(manager) -> None:
    assert manager.stop_recordings([]) == {}
    assert manager.stop_recordings(iter(())) == {}


def test_single_room_stop_semantics_unchanged(manager) -> None:
    """单路 stop_recording 的既有语义不得被批量改造改变。

    改造前 ``stop_recording`` 对"已停但控制器仍在"的房间会继续调
    ``controller.stop_recording()`` 并返回它的结果（本夹具恒 True）。这里锁的是
    **行为未被批量改造改动**，而不是给它新增一个"必须返回 False"的约定。
    """
    room_ids = _add_recording_rooms(manager, 1)

    assert manager.stop_recording(room_ids[0]) is True
    assert manager.get_room(room_ids[0]).is_recording is False
    # 控制器仍在 ⇒ 再次调用仍走 controller.stop_recording()（既有语义，不是新行为）
    assert manager.stop_recording(room_ids[0]) is True
    # 房间不存在才是 False
    assert manager.stop_recording("does-not-exist") is False


# ── 真实 HeadlessRecordingController 合约（REC-01 线上回归） ────────────────
#
# 上面所有用例都注入 ``_SlowController``（``stop_recording()`` 返回三元组），
# 而**生产合约是 ``-> bool``**：``HeadlessRecordingController.stop_recording``
# 只返回 True/False（``_capture.stop()`` + 翻标志位），录制文件路径由
# ``controller.video_path`` 承载，时长由 ``controller.total_sec`` 回填。
#
# 2026-11-28 13:28:48 实测（`.runtime/e2e-20261128-130954-eaac3b/logs/backend.log`）：
# ``Capture stopped: 367.1s`` 之后两房同时报
# ``batch stop failed room=…: cannot unpack non-iterable bool object`` ——
# 批量路径解包三元组，真实控制器给的是 bool ⇒ 两路 stop 全部 False、
# is_recording 没收回、recording_stopped 没广播。
#
# 以下用例**只用真实合约的假控制器**（不模拟错误返回），因此对三元组解包的
# 实现必然失败：先让回归红，再修根因。

_REAL_PATH_DURATION_SEC = 366.8

#: 「有效录像」的最小体积（``validate_recording`` 的 0.1MB 门槛之上）。
_VALID_RECORDING_BYTES = 256 * 1024
#: 真实 MP4 的 ftyp 签名放在 offset 4（``validate_recording`` 按此判定格式）。
_MP4_FTYP_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1mp41"


class _RealContractController:
    """按 ``HeadlessRecordingController`` 真实合约实现的假控制器。

    * ``stop_recording() -> bool``（不是三元组）；
    * 录制文件路径在 ``video_path``；
    * ``probe_video_duration(on_probed=…)`` 回填真实时长到 ``total_sec``；
    * 停止耗时 ``stop_delay`` 用来验证收尾仍然并发。
    """

    def __init__(self, stream_url: str = "", *, stop_delay: float = 0.0) -> None:
        self.stream_url = stream_url
        self.input_args: list[str] = []
        self.is_recording = True
        self.video_path = ""
        self.dvr_output_path = ""
        self.total_sec = 0
        self.stop_delay = stop_delay
        self.stop_calls = 0
        #: 可选共享闸门（``_OverlapProbe``）：用来观测多个停止段是否同时在场。
        self._gate: _OverlapProbe | None = None

    def stop_recording(self) -> bool:
        self.stop_calls += 1
        if self._gate is not None:
            self._gate.enter()
        if self.stop_delay:
            time.sleep(self.stop_delay)
        self.is_recording = False
        return True

    def stop_recording_async(self) -> bool:
        self.is_recording = False
        return True

    def probe_video_duration(self, on_probed=None) -> None:
        if on_probed is not None:
            on_probed(float(_REAL_PATH_DURATION_SEC))


@pytest.fixture()
def real_contract_manager(monkeypatch):
    """工厂型 controller 夹具：每房独立 ``_RealContractController``。"""
    from lsc.core.orchestrator import RoomOrchestrator

    _patch_config(monkeypatch)
    created: list[_RealContractController] = []

    def _factory(*args, **kwargs) -> _RealContractController:
        controller = _RealContractController()
        created.append(controller)
        return controller

    mgr = RoomOrchestrator(controller_factory=_factory)
    monkeypatch.setattr(mgr, "save_rooms", lambda: 0)
    mgr.start()
    try:
        mgr.created_controllers = created  # type: ignore[attr-defined]
        yield mgr
    finally:
        try:
            mgr.shutdown()
        except Exception:
            pass


def _write_valid_recording(path) -> str:
    """写一份能过 ``validate_recording`` 三层验证的假录像（ftyp + ≥0.1MB）。"""
    payload = _MP4_FTYP_BYTES + b"\x00" * (_VALID_RECORDING_BYTES - len(_MP4_FTYP_BYTES))
    path.write_bytes(payload)
    return str(path)


def _wire_real_recording(manager, tmp_path, count: int) -> tuple[list[str], list[str]]:
    """给每房接上一个真实合约的控制器 + 一份「录制中」文件。"""
    room_ids = _add_recording_rooms(manager, count)
    output_paths: list[str] = []
    for index, room_id in enumerate(room_ids):
        room = manager.get_room(room_id)
        controller = _RealContractController(stream_url=room.room_url)
        source = _write_valid_recording(tmp_path / f"live{index}_录制中.mp4")
        controller.video_path = source
        room.controller = controller
        room.record_output_path = source
        room.record_started_at = datetime.now()
        output_paths.append(source)
    return room_ids, output_paths


class _EventRecorder:
    """收集 ``recording_stopped`` 广播（批量停止必须逐房广播）。

    ``EventBus.emit`` 有编排线程门禁，所以停止路径把广播投回 actor 执行：
    订阅回调先落进线程安全列表，读取前再 ``wait_for`` 等 actor 追上。
    """

    def __init__(self, manager) -> None:
        self._lock = threading.Lock()
        self.events: list[tuple] = []
        manager.bus.subscribe("recording_stopped", self._on)

    def _on(self, *args) -> None:
        with self._lock:
            self.events.append(args)

    def wait_for(self, count: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.events) >= count:
                    return
            time.sleep(0.01)

    def room_ids(self) -> set[str]:
        with self._lock:
            events = list(self.events)
        return {str(event[0]) for event in events if event}

    def snapshot(self) -> list[tuple]:
        with self._lock:
            return list(self.events)


def test_batch_stop_with_real_controller_contract(tmp_path, real_contract_manager) -> None:
    """真实合约（``stop_recording() -> bool``）下批量停止必须逐房成功。

    回归点（线上 13:28:48）：三元组解包 ⇒
    ``cannot unpack non-iterable bool object`` ⇒ 两路 False、状态不收回。
    """
    manager = real_contract_manager
    room_ids, output_paths = _wire_real_recording(manager, tmp_path, 2)
    recorder = _EventRecorder(manager)

    results = manager.stop_recordings(room_ids)

    assert results == {room_id: True for room_id in room_ids}
    recorder.wait_for(len(room_ids))
    for room_id in room_ids:
        room = manager.get_room(room_id)
        assert room.is_recording is False
        assert room.is_reconnecting is False
        assert room.record_started_at is None
    # 真实时长 + 真实文件路径：定稿改名后仍在磁盘上，控制器 total_sec 被回填
    for room_id, source in zip(room_ids, output_paths, strict=True):
        room = manager.get_room(room_id)
        assert room.record_output_path
        assert room.record_output_path != source, "定稿应把「录制中」改名"
        assert os.path.isfile(room.record_output_path)
        assert "_录制中" not in os.path.basename(room.record_output_path)
        assert room.controller is not None
        # 三层验证不得把有效录像标成无效
        assert room.last_error == ""
        assert room.controller.total_sec == int(_REAL_PATH_DURATION_SEC)
    # 每房都必须广播 recording_stopped（前端据此收回 is_recording）
    assert recorder.room_ids() == set(room_ids)


def test_batch_stop_broadcasts_recording_stopped_once_per_room(
    tmp_path, real_contract_manager
) -> None:
    """广播口径：每房一次 ``(room_id, reason, message)``，reason 为管理端停止。"""
    manager = real_contract_manager
    room_ids, _ = _wire_real_recording(manager, tmp_path, 3)
    recorder = _EventRecorder(manager)

    assert manager.stop_recordings(room_ids) == {room_id: True for room_id in room_ids}
    recorder.wait_for(len(room_ids))
    time.sleep(0.2)  # 给重复广播留出暴露窗口（有 bug 时会 > count）

    per_room: dict[str, list[tuple]] = {room_id: [] for room_id in room_ids}
    for event in recorder.snapshot():
        per_room.setdefault(str(event[0]), []).append(event)
    for room_id in room_ids:
        assert len(per_room[room_id]) == 1, per_room[room_id]
        _rid, reason, message = per_room[room_id][0][:3]
        assert reason == "manager_stop"
        assert message == ""


def test_single_stop_with_real_controller_contract(tmp_path, real_contract_manager) -> None:
    """单路 ``stop_recording`` 同样不得要求控制器返回三元组。"""
    manager = real_contract_manager
    room_ids, output_paths = _wire_real_recording(manager, tmp_path, 1)
    recorder = _EventRecorder(manager)

    assert manager.stop_recording(room_ids[0]) is True

    recorder.wait_for(1)
    room = manager.get_room(room_ids[0])
    assert room.is_recording is False
    assert room.record_output_path
    assert room.record_output_path != output_paths[0]
    assert os.path.isfile(room.record_output_path)
    assert room.last_error == ""
    assert room.controller is not None
    assert room.controller.total_sec == int(_REAL_PATH_DURATION_SEC)
    assert recorder.room_ids() == {room_ids[0]}


def test_batch_stop_keeps_finalize_concurrent(tmp_path, monkeypatch) -> None:
    """收尾（停录 → 三层验证 → 定稿改名 → 时长探测）仍必须并发。

    真实合约控制器 + 有效录像 + 探测回填，正是线上两路 HLS 的停止路径。
    探测若同步或跨池等待，6 房会被重新串行化（实测 ~560ms ≈ 串行 600ms）。

    **判据不依赖计时**：控制器在执行停止时先过闸门并登记在场数；串行实现
    最大在场数恒为 1。末段只记录一条非门禁的墙钟数值 —— 全量并发时同一
    实现实测在 219ms~422ms 之间浮动，阈值化会误报，故不进断言。
    """
    from lsc.core.orchestrator import RoomOrchestrator

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(
            ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False
        ),
    )

    def _factory(*args, **kwargs) -> _RealContractController:
        return _RealContractController()

    manager = RoomOrchestrator(controller_factory=_factory)
    monkeypatch.setattr(manager, "save_rooms", lambda: 0)
    manager.start()
    try:
        room_ids, output_paths = _wire_real_recording(manager, tmp_path, 6)
        gate = _OverlapProbe(expected=2, participants=len(room_ids))
        # 所有房间共用同一组闸门计数：单房控制器各自承载 video_path / 探测回调，
        # 只有"是否同时在场"这一项必须共享。
        for index, room_id in enumerate(room_ids):
            room = manager.get_room(room_id)
            room.controller._gate = gate  # type: ignore[union-attr]
            room.controller.video_path = output_paths[index]  # type: ignore[union-attr]

        elapsed, results = _run_gated(
            gate, lambda: manager.stop_recordings(room_ids)
        )
        finalize_paths = [manager.get_room(rid).record_output_path for rid in room_ids]
        controllers = [manager.get_room(rid).controller for rid in room_ids]
    finally:
        try:
            manager.shutdown()
        except Exception:
            pass

    assert results == {room_id: True for room_id in room_ids}
    assert gate.max_in_flight >= 2, gate.report()
    assert gate.overlap_observed.is_set(), gate.report()
    # 收尾本身仍然有效：真实路径改名 + 真实时长回填（探测是非阻塞后台线程）
    for final_path, source in zip(finalize_paths, output_paths, strict=True):
        assert final_path and final_path != source
        assert os.path.isfile(final_path)
    _wait_until(
        lambda: all(
            int(getattr(controller, "total_sec", 0) or 0) == int(_REAL_PATH_DURATION_SEC)
            for controller in controllers
        )
    )
    _log_bench("批量停止 6 房收尾（真实合约）", elapsed, gate)
