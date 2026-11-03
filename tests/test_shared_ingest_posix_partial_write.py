"""回归测试：BUG-02 —— POSIX 非阻塞管道上的部分写入不能导致数据重复或丢失。

    pytest tests/test_shared_ingest_posix_partial_write.py -q

**修复前**：读端收到的字节数远大于写入量（实测 1 MiB → 约 10 MB），断言失败。
**修复后**：读端收到的数据与写入数据逐字节一致。

关于平台：缺陷的触发条件是「管道 fd 处于非阻塞模式 + 消费者慢」，这两件事
在 Windows 上用 ``os.pipe()`` + ``os.set_blocking(False)`` 同样成立
（Python 3.5+ 在 Windows 上也支持非阻塞管道），所以本用例**不跳过 Windows**
—— 它在两个平台都能抓到该缺陷。生产代码在 Windows 上走的是阻塞 stdin，
但这里直接调用 ``_write_all``，验证的就是函数自身的写入语义。
"""
from __future__ import annotations

import os
import threading
import time

import pytest

from lsc.core.services.shared_ingest import SharedRoomIngest


class _FakeProc:
    def __init__(self, stdin):
        self.stdin = stdin


class _FlushEagainStream:
    """只测 flush 路径：写入一次成功，flush 连续抛 BlockingIOError。

    用法：``errors_left`` 次 EAGAIN 之后放行。用于锁住「flush 在非阻塞管道上
    同样会 EAGAIN」这条 —— 旧实现把它裸调在循环外，异常会直接冒泡成写入失败。
    """

    def __init__(self, errors_left: int = 3):
        self.errors_left = errors_left
        self.written = 0
        self.flushed = 0

    def write(self, payload) -> int:
        self.written += len(payload)
        return len(payload)

    def flush(self) -> None:
        if self.errors_left > 0:
            self.errors_left -= 1
            raise BlockingIOError(11, "write could not complete without blocking")
        self.flushed += 1


def _run(payload: bytes, read_chunk: int, read_delay: float) -> bytes:
    r_fd, w_fd = os.pipe()
    os.set_blocking(w_fd, False)  # 与 _launch_process 在 POSIX 上的设置一致
    writer = os.fdopen(w_fd, "wb", buffering=64 * 1024)  # BufferedWriter
    received = bytearray()
    done = threading.Event()

    def _reader():
        while True:
            chunk = os.read(r_fd, read_chunk)
            if not chunk:
                break
            received.extend(chunk)
            time.sleep(read_delay)  # 模拟慢消费者，制造背压
        done.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        SharedRoomIngest._write_all(_FakeProc(writer), payload)
    finally:
        writer.close()
    assert done.wait(30), "reader did not finish"
    os.close(r_fd)
    return bytes(received)


@pytest.mark.parametrize("size", [1 << 20, 3 * (1 << 20) + 17])
def test_write_all_under_backpressure_is_exact(size: int) -> None:
    payload = bytes((i * 31 + 7) % 251 for i in range(size))
    got = _run(payload, read_chunk=8192, read_delay=0.0005)
    assert len(got) == len(payload), f"expected {len(payload)} bytes, got {len(got)}"
    assert got == payload, "data corrupted (duplicated or reordered)"


def test_write_all_retries_flush_on_eagain() -> None:
    """flush 遇到 EAGAIN 必须重试，而不是把异常抛给调用方。

    调用方（``_write_recording_input_loop`` / ``_write_preview_input_loop``）
    把 ``_write_all`` 的任何异常都当成 sink 死亡，会直接杀掉一个健康的 ffmpeg。
    """
    stream = _FlushEagainStream(errors_left=3)
    SharedRoomIngest._write_all(_FakeProc(stream), b"x" * 1024)

    assert stream.written == 1024
    assert stream.flushed == 1
    assert stream.errors_left == 0


def test_write_all_raises_timeout_when_flush_never_succeeds() -> None:
    """flush 永久 EAGAIN 时必须是有界的 TimeoutError，不能无限重试。"""
    from lsc.core.services import shared_ingest as si

    stream = _FlushEagainStream(errors_left=10**9)
    original = si._WRITE_TIMEOUT_SEC
    si._WRITE_TIMEOUT_SEC = 0.2
    si._WRITE_RETRY_INTERVAL_SEC = 0.01
    try:
        with pytest.raises(TimeoutError, match="flush"):
            SharedRoomIngest._write_all(_FakeProc(stream), b"x" * 16)
    finally:
        si._WRITE_TIMEOUT_SEC = original
        si._WRITE_RETRY_INTERVAL_SEC = 0.02
