"""`check_dependencies` WebSocket handler（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过参数注入。

## 两条不能改的口径

1. **30 秒缓存**：SplashScreen 与 Settings 打开各发一次，命中缓存避免重复跑
   `ffmpeg/ffprobe -version` 子进程（各 5s 超时窗口）。
2. **探测必须在 executor 里跑**：缓存过期后的冷调用若在事件循环内联执行，
   会冻结所有房间消息 10s+（2×5s 超时 + NVENC 探针）。

## 为什么编码器能力必须走 `describe_capabilities`

旧实现只报 NVENC，于是设置页出现「NVENC 不可用」与
「默认编码器 h264_nvenc（推荐）」并存的矛盾（BUG-04/06）。
`lsc.utils.encoder_caps` 是按平台顺序实测探测（nvenc → qsv → amf →
videotoolbox → libx264），设置页据此显示「实际将使用」（UI-05）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import time
from collections.abc import Callable
from typing import Any

_log = logging.getLogger('lsc.handlers')

DEPS_CHECK_CACHE_TTL = 30.0


def register_dependency_handlers(
    server,
    *,
    bridge_executor,
    load_config: Callable[[], object],
    run_hidden: Callable[..., Any],
    prepare_launch: Callable[..., tuple],
) -> None:
    """注册 `check_dependencies`。

    Args:
        server: WebSocket server（提供 `.on`）。
        bridge_executor: 编排线程池（探测必须在这里跑）。
        load_config: 读 `LscConfig` 单例（拿 ffmpeg/ffprobe 路径）。
        run_hidden: 统一短命令入口（带中央派生闸，见 CLAUDE.md §7.4）。
        prepare_launch: 跨平台启动环境准备。
    """
    # 缓存挂在**模块函数闭包**里而不是模块全局：同一进程只会注册一次
    # （server.on 对重复注册抛 ValueError），语义与原来的 register_room_handlers
    # 局部变量一致，但不会泄漏到模块命名空间被别的测试串改。
    cache: dict[str, Any] = {'data': None, 'at': 0.0}

    @server.on('check_dependencies')
    async def handle_check_dependencies(data):
        """检测系统依赖状态：FFmpeg / FFprobe / NVENC / Python"""
        # 依赖在 30s 内不会变化：SplashScreen 与 Settings 打开各发一次，
        # 命中缓存避免重复跑 ffmpeg/ffprobe -version 子进程（各 5s 超时窗口）。
        if cache['data'] is not None and time.time() - cache['at'] < DEPS_CHECK_CACHE_TTL:
            return cache['data']

        def _probe_dependencies() -> dict:
            # 子进程探测（2×5s 超时 + NVENC 探针）整体放 executor：
            # 缓存过期后的冷调用在事件循环内联执行会冻结所有房间消息 10s+
            cfg = load_config()
            results = {}
            # FFmpeg
            ffmpeg_path = cfg.ffmpeg_path or shutil.which("ffmpeg") or ""
            ffmpeg_ok = bool(ffmpeg_path) and os.path.isfile(ffmpeg_path)
            ffmpeg_version = ""
            if ffmpeg_ok:
                try:
                    env, cflags, cwd = prepare_launch(ffmpeg_path)
                    r = run_hidden(
                        [ffmpeg_path, "-version"],
                        capture_output=True, text=True, timeout=5,
                        env=env, cwd=cwd,
                        **({"creationflags": cflags} if cflags else {}),
                    )
                    if r.returncode == 0:
                        ffmpeg_version = r.stdout.split('\n')[0].strip()
                except Exception as exc:
                    _log.debug("检测 FFmpeg 版本失败: %s", exc)
            results['ffmpeg'] = {'available': ffmpeg_ok, 'path': ffmpeg_path, 'version': ffmpeg_version}
            # FFprobe
            ffprobe_path = cfg.ffprobe_path or shutil.which("ffprobe") or ""
            ffprobe_ok = bool(ffprobe_path) and os.path.isfile(ffprobe_path)
            ffprobe_version = ""
            if ffprobe_ok:
                try:
                    env, cflags, cwd = prepare_launch(ffprobe_path)
                    r = run_hidden(
                        [ffprobe_path, "-version"],
                        capture_output=True, text=True, timeout=5,
                        env=env, cwd=cwd,
                        **({"creationflags": cflags} if cflags else {}),
                    )
                    if r.returncode == 0:
                        ffprobe_version = r.stdout.split('\n')[0].strip()
                except Exception as exc:
                    _log.debug("检测 FFprobe 版本失败: %s", exc)
            results['ffprobe'] = {'available': ffprobe_ok, 'path': ffprobe_path, 'version': ffprobe_version}
            # 编码器能力：走统一探测（lsc.utils.encoder_caps），不再只看 NVENC。
            # 设置页据此显示「实际将使用」，并把不可用选项置灰（UI-05）——
            # 旧实现只报 NVENC，于是同屏出现「NVENC 不可用」与
            # 「默认编码器 h264_nvenc（推荐）」的矛盾（BUG-04/06）。
            try:
                from lsc.utils.encoder_caps import describe_capabilities

                caps = describe_capabilities() if ffmpeg_ok else {
                    'encoders': {}, 'auto_resolves_to': 'libx264',
                }
            except Exception as exc:
                _log.warning("编码器能力探测失败: %s", exc)
                caps = {'encoders': {}, 'auto_resolves_to': 'libx264'}
            encoders = caps.get('encoders', {})
            nvenc_ok = bool((encoders.get('h264_nvenc') or {}).get('available'))
            results['nvenc'] = {
                'available': nvenc_ok, 'path': '',
                'version': 'h264_nvenc' if nvenc_ok else '',
            }
            results['encoder_caps'] = caps
            # Python
            py_version = f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            results['python'] = {'available': True, 'path': sys.executable, 'version': py_version}
            _log.info("检测依赖: ffmpeg=%s, ffprobe=%s, nvenc=%s", ffmpeg_path, ffprobe_path, nvenc_ok)
            return {'success': True, 'dependencies': results}

        result = await asyncio.get_running_loop().run_in_executor(
            bridge_executor, _probe_dependencies,
        )
        cache['data'] = result
        cache['at'] = time.time()
        return result
