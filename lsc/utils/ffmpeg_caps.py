"""FFmpeg 版本能力探测（进程级缓存，只问"这份二进制支持吗"，不猜版本号）。

存在的理由：FFmpeg 9 把 `-thread_queue_size` 从 **demuxer 侧** 挪到了
**muxer 侧**（`ffmpeg -h full` 的说明由
"set the maximum number of queued packets *from the demuxer*" 变成
"set the maximum number of queued packets per stream *on the muxer*"）。
于是沿用多年的管道写法

    ffmpeg -thread_queue_size 1024 -f mpegts -i pipe:0 ...

在 9.x 上直接是硬错误：

    Option thread_queue_size ... cannot be applied to input url pipe:0

共享进样的录制 sink / 预览 sink / 上游转推都走这条管道写法，一旦命中
就是"录制与预览双双起不来"（2026-12-10 CI 实测：choco ffmpeg 9.1.0）。

为什么不直接判断版本号：版本字符串有 `4.4.2-0ubuntu0.22.04.1`、
`N-109000-g...`、`9.1.0-full_build` 等多种形态，解析错了就是录制全灭；
而"拿最小命令真跑一次"问的是**同一件事本身**——这条选项在这种位置拼，
这份二进制接受不接受。
"""
from __future__ import annotations

import logging
import threading

from lsc.utils.process_launcher import run_hidden

_log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_THREAD_QUEUE_SUPPORTED: dict[str, bool] = {}

#: 探测用最小命令：只有一处输入，`-thread_queue_size` 放在 `-i` 之前 ——
#: 正是生产路径的拼法。输入取 lavfi（不依赖网络、不依赖外部文件）。
_PROBE_ARGS = [
    "-hide_banner",
    "-loglevel", "error",
    "-thread_queue_size", "1024",
    "-f", "lavfi",
    "-i", "testsrc=duration=0.04:size=32x32:rate=10",
    "-frames:v", "1",
    "-f", "null",
    "-",
]


def thread_queue_size_input_supported(ffmpeg_path: str = "ffmpeg") -> bool:
    """这份 FFmpeg 是否仍然接受"输入侧"的 `-thread_queue_size`。

    结果按 ffmpeg 路径缓存（同一进程内只试跑一次）。探测本身失败
    （找不到二进制 / 超时）按**支持**处理：这时录制链路有更大的问题，
    不该由这里先改命令形状。
    """
    key = ffmpeg_path or "ffmpeg"
    with _LOCK:
        cached = _THREAD_QUEUE_SUPPORTED.get(key)
    if cached is not None:
        return cached

    try:
        result = run_hidden(
            [key, *_PROBE_ARGS],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=10,
        )
        supported = result.returncode == 0
        if not supported:
            _log.info(
                "FFmpeg 不支持输入侧 -thread_queue_size（%s），管道命令将省略该选项: %s",
                key,
                (result.stderr or "").strip()[:200],
            )
    except Exception as exc:  # noqa: BLE001 - 探测失败不得影响录制启动
        _log.debug("thread_queue_size probe failed (%s): %s", key, exc)
        supported = True

    with _LOCK:
        _THREAD_QUEUE_SUPPORTED[key] = supported
    return supported


def reset_cache() -> None:
    """清空缓存（测试用）。"""
    with _LOCK:
        _THREAD_QUEUE_SUPPORTED.clear()


__all__ = ["reset_cache", "thread_queue_size_input_supported"]
