"""回归测试：BUG-02 —— POSIX 非阻塞管道上的部分写入不能导致数据重复或丢失。

放入仓库 tests/ 目录后运行：
    pytest tests/test_shared_ingest_posix_partial_write.py -q
修复前：读端收到的字节数远大于写入量（实测 1 MiB → 约 10 MB），断言失败。
修复后：读端收到的数据与写入数据逐字节一致。
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX 非阻塞管道语义；Windows 上 shared_ingest 走阻塞写，不受影响")

from lsc.core.services.shared_ingest import SharedRoomIngest  # noqa: E402


class _FakeProc:
    def __init__(self, stdin):
        self.stdin = stdin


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
