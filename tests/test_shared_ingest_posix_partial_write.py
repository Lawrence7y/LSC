"""BUG-02 回归：POSIX 非阻塞 stdin 上的部分写入 / EAGAIN 不得污染数据或打死 sink。

`SharedRoomIngest._write_all()` 写的是 `_launch_process()` 建出来的 `proc.stdin`：
POSIX 上它被 `set_stream_nonblocking()` 设过 `O_NONBLOCK`（Windows 上是 no-op），
于是背压时有**两种** EAGAIN 形态：

1. `write()` 抛 `BlockingIOError` —— 抛之前可能已有若干字节进了管道，字节数在
   `exc.characters_written`。只重试不记账的话，下一轮从旧 offset 重写同一段 TS，
   导致数据重复 ⇒ 时间戳不连续（计划书 BUG-02：POSIX 上预览约 90 s 崩溃）。
2. `flush()` 抛 `BlockingIOError` —— 裸调 flush 时异常直接冲出 `_write_all`，
   被 `_write_recording_input_loop` / `_write_preview_input_loop` 当成 sink 故障，
   把**健康**的预览/录制进程摘掉。

本文件全部用例都能在本机（Windows）真实执行：
* `_ScriptedStdin` 精确复现 POSIX 语义（部分写入 / would-block / EAGAIN 带
  characters_written），与平台和时序无关；
* `test_write_all_under_real_pipe_backpressure_is_exact` 用**真实的**非阻塞管道
  （Windows 匿名管道同样支持 `os.set_blocking(fd, False)`，实测写满时 `write()`
  抛 `BlockingIOError`、errno=EAGAIN）做端到端逐字节校验，等价于验证工具包里
  只能在 POSIX 上跑的原始用例。

本文件守护的失效模式（任意一条出现即回归）：
1. 数据重复：EAGAIN 之前已进管道的字节没计入 offset，同一段 TS 被重发 ⇒ 时间戳不连续；
2. EAGAIN 逃逸：flush 的 BlockingIOError 冲出 `_write_all`，被 input loop 当成 sink 故障；
3. 健康 sink 被摘：预览/录制进程因此被摘除（现场表现即 POSIX 上「预览约 90 s 崩溃」）。
修复前征兆：`6 failed, 2 passed` —— 真实管道用例断言数据不精确（收到的字节数 ≠ 发出的字节数，
重复倍数随调度变化：同一条 262144 用例实测出现过 331776 / 811008 两种），另一条在裸 flush 处
抛 BlockingIOError（读者排空更快时会先写完写入循环、以断言失败收场，异常类型同样随调度变化）。
**具体重复倍数与异常类型都是调度相关的，断言只守护三个不变量：数据精确 / EAGAIN 不逃逸 / sink 不被摘，
不要把任何具体数字当基准。** 把 `_write_all` 换回「EAGAIN 不记账 + 末尾裸调 flush」再跑本文件即可复现，
无需任何外部插件（TEMP 里的 pytest 插件只是取证载体）。
"""
from __future__ import annotations

import errno
import os
import threading
import time

import pytest

from lsc.core.services import shared_ingest
from lsc.core.services.shared_ingest import (
    TS_PACKET_SIZE,
    PreviewSubscriber,
    SharedRoomIngest,
)

_PAYLOAD = bytes((i * 31 + 7) % 251 for i in range(4096))


class _FakeProc:
    """`_write_all` / input loop / `_terminate_process_object` 需要的进程表面。"""

    def __init__(self, stdin: object, pid: int = 4242) -> None:
        self.stdin = stdin
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


def _eagain(characters_written: int = 0) -> BlockingIOError:
    """构造与 CPython `BufferedWriter` 一致的 EAGAIN（带已写字节数）。"""
    exc = BlockingIOError(errno.EAGAIN, "write could not complete without blocking")
    exc.characters_written = characters_written
    return exc


class _ScriptedStdin:
    """按脚本回放 POSIX 非阻塞流语义的假 stdin。

    `writes` 的每一项对应一次 `write()`：`int` 表示只接收这么多字节（部分写入，
    返回该数量）；`None` 表示 would-block、本轮无进展；异常对象表示「先按
    `characters_written` 收下字节，再把异常抛给调用方」。脚本用完后 `write()`
    收下全部剩余数据（管道恢复通畅）。`flushes` 同理，用完后按 `flush_default`
    处理（默认成功）。
    """

    def __init__(
        self,
        writes: list[object] | None = None,
        flushes: list[object] | None = None,
        *,
        flush_default: object = None,
    ) -> None:
        self._writes = list(writes or [])
        self._flushes = list(flushes or [])
        self._flush_default = flush_default
        self.received = bytearray()
        self.write_calls = 0
        self.flush_calls = 0
        self.closed = False

    def write(self, data: object) -> int | None:
        self.write_calls += 1
        raw = bytes(data)  # type: ignore[arg-type]
        step = self._writes.pop(0) if self._writes else len(raw)
        if step is None:
            return None
        if isinstance(step, BaseException):
            count = min(int(getattr(step, "characters_written", 0) or 0), len(raw))
            self.received.extend(raw[:count])
            raise step
        count = min(int(step), len(raw))
        self.received.extend(raw[:count])
        return count

    def flush(self) -> None:
        self.flush_calls += 1
        result = self._flushes.pop(0) if self._flushes else self._flush_default
        if isinstance(result, BaseException):
            raise result

    def close(self) -> None:
        self.closed = True


class _SleepSpy:
    """包住真实 time 模块，记录 sleep 调用（只替换 `shared_ingest.time`）。"""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        time.sleep(seconds)

    def monotonic(self) -> float:
        return time.monotonic()


def _wait_until(predicate, timeout_sec: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_write_all_counts_bytes_written_before_eagain():
    """EAGAIN 之前已进管道的字节必须计入 offset，否则同一段数据会被重发。"""
    stdin = _ScriptedStdin(writes=[100, _eagain(150), None, 250])
    SharedRoomIngest._write_all(_FakeProc(stdin), _PAYLOAD)
    assert bytes(stdin.received) == _PAYLOAD


def test_write_all_flush_eagain_is_retried_until_success():
    """flush 的 EAGAIN 必须在预算内重试；数据不重复、不丢失。"""
    payload = b"ts" * 500
    stdin = _ScriptedStdin(flushes=[_eagain(), _eagain()])
    SharedRoomIngest._write_all(_FakeProc(stdin), payload)
    assert bytes(stdin.received) == payload
    assert stdin.flush_calls == 3


def test_write_all_flush_timeout_is_reported_as_timeout(monkeypatch):
    """flush 一直 EAGAIN：超出 deadline 后必须是 TimeoutError，而不是 EAGAIN 逃逸。"""
    monkeypatch.setattr(shared_ingest, "_WRITE_TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(shared_ingest, "_WRITE_RETRY_INTERVAL_SEC", 0.01)
    stdin = _ScriptedStdin(flush_default=_eagain())
    with pytest.raises(TimeoutError, match="stdin flush timed out"):
        SharedRoomIngest._write_all(_FakeProc(stdin), b"x" * 64)
    assert stdin.flush_calls > 1


def test_write_all_flush_real_io_error_is_not_retried_or_swallowed():
    """只有 EAGAIN 才重试；真实 IO 错误原样上抛（不计入重试预算）。"""
    stdin = _ScriptedStdin(flush_default=BrokenPipeError(errno.EPIPE, "Broken pipe"))
    with pytest.raises(BrokenPipeError):
        SharedRoomIngest._write_all(_FakeProc(stdin), b"x" * 128)
    assert stdin.flush_calls == 1


def test_write_all_healthy_stream_flushes_once_and_never_sleeps(monkeypatch):
    """Windows 阻塞 stdin：一次 write + 一次 flush 即返回，不引入额外 sleep。"""
    stdin = _ScriptedStdin()
    spy = _SleepSpy()
    monkeypatch.setattr(shared_ingest, "time", spy)
    SharedRoomIngest._write_all(_FakeProc(stdin), b"y" * 321)
    assert bytes(stdin.received) == b"y" * 321
    assert (stdin.write_calls, stdin.flush_calls) == (1, 1)
    assert spy.sleeps == []


def test_preview_input_loop_survives_transient_flush_eagain():
    """flush EAGAIN 不得被 `_write_preview_input_loop` 当成 sink 故障摘掉进程。"""
    batch = b"p" * TS_PACKET_SIZE
    stdin = _ScriptedStdin(flushes=[_eagain(), _eagain()])
    preview = _FakeProc(stdin, pid=1003)
    ingest = SharedRoomIngest("room-a", "http://example/live.flv")
    ingest._preview_process = preview
    ingest._preview_subscribers.append(PreviewSubscriber(4096))
    ingest._start_thread(ingest._write_preview_input_loop, (preview,), "test-preview-input")
    try:
        ingest._enqueue_preview_ts(batch)
        # preview_input_bytes 只在 _write_all（含 flush 重试）整体返回后累加，
        # 用它当完成信号，才能覆盖到「flush EAGAIN 被重试」这一段。
        assert _wait_until(
            lambda: ingest.preview_input_bytes == len(batch)
        ), "预览 sink 没有完成这一批写入"
        assert ingest._preview_process is preview
        assert ingest.preview_error == ""
        assert bytes(stdin.received) == batch
    finally:
        with ingest._preview_condition:
            ingest._preview_process = None
            ingest._preview_condition.notify_all()
        ingest._preview_subscribers.clear()


@pytest.mark.parametrize("size", [1 << 18, 1 << 20])
def test_write_all_under_real_pipe_backpressure_is_exact(monkeypatch, size: int):
    """真实非阻塞管道 + 真实背压：数据必须逐字节精确（无重复、无丢失）。

    只把重试间隔压到 5ms（最坏情况按 4 KiB 管道容量算也远快于 10s 预算），
    不改任何写入语义。
    """
    monkeypatch.setattr(shared_ingest, "_WRITE_RETRY_INTERVAL_SEC", 0.005)
    spy = _SleepSpy()
    monkeypatch.setattr(shared_ingest, "time", spy)

    r_fd, w_fd = os.pipe()
    try:
        os.set_blocking(w_fd, False)
    except (OSError, AttributeError) as exc:
        # OSError：Windows 3.12 之前的匿名管道不支持非阻塞；
        # AttributeError：`os.set_blocking` 本身是 Unix 专有（Windows 到 3.12
        # 的 os 模块才有），CI 的 3.10/3.11 矩阵上直接是 "module 'os' has no
        # attribute 'set_blocking'"（2026-12-10 实测），与"背压写坏数据"无关，
        # 必须按平台不支持跳过而不是判红。
        os.close(r_fd)
        os.close(w_fd)
        pytest.skip(f"平台不支持非阻塞匿名管道: {exc}")
    writer = os.fdopen(w_fd, "wb", buffering=64 * 1024)

    payload = bytes((i * 31 + 7) % 251 for i in range(size))
    received = bytearray()
    done = threading.Event()

    def _reader() -> None:
        time.sleep(0.05)  # 先让管道写满，确保真的走到 EAGAIN 分支
        while True:
            chunk = os.read(r_fd, 65536)
            if not chunk:
                break
            received.extend(chunk)
        done.set()

    reader = threading.Thread(target=_reader, name="bug02-pipe-reader", daemon=True)
    reader.start()
    try:
        SharedRoomIngest._write_all(_FakeProc(writer), payload)
    finally:
        try:
            writer.close()
        except OSError:
            pass
    assert done.wait(30), "reader did not drain the pipe"
    os.close(r_fd)
    assert spy.sleeps, "没有发生 EAGAIN 重试，用例没有覆盖到背压路径"
    assert len(received) == len(payload), f"expected {len(payload)} bytes, got {len(received)}"
    assert bytes(received) == payload, "data corrupted (duplicated or reordered)"
