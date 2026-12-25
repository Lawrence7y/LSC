"""
MSE (Media Source Extensions) 流式传输服务 — 用于 Electron 预览。

通过 FFmpeg 将直播流转码为分片 MP4（fragmented MP4），
并通过 WebSocket 回调推送给 Electron 前端，
前端通过 MediaSource API 将片段组装到 <video> 元素实现平滑播放。

关键设计：
- FFmpeg 通过管道输出 fMP4 到 stdout
- 首先捕获 init segment（ftyp+moov），只发送一次
- 后续的 moof+mdat 片段实时推送到前端
- 通过 ftyp/moof 等 MP4 box 标记检测片段边界
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable

from lsc import get_logger
from lsc.config import load_config
from lsc.core.services.fmp4_segments import Fmp4SegmentParser
from lsc.platforms.base import headers_to_ffmpeg_input_args
from lsc.platforms.redaction import redact_command, redact_text
from lsc.utils.ffmpeg_caps import thread_queue_size_input_supported
from lsc.utils.gpu_ffmpeg import scale_cuda_available
from lsc.utils.process_launcher import (
    forget_child,
    kill_process_tree,
    note_child,
    prepare_launch,
    spawn_slot,
)

_log = get_logger(__name__)


def _redact_ffmpeg_cmd(cmd: list[str]) -> list[str]:
    """Compatibility wrapper around the repository-wide command redactor."""
    redacted = redact_command(cmd)
    # Preserve the historical contract for inline header arguments while the
    # shared helper handles URLs, proxy values and ``-headers`` payloads.
    for index, item in enumerate(cmd):
        lowered = str(item).lower()
        if lowered.startswith(("cookie:", "authorization:", "proxy-authorization:")):
            redacted[index] = "<redacted>"
    return redacted

# Max segment size before forcing a split (512KB)
_MAX_SEGMENT_BYTES = 512 * 1024

# 启动探测超时后判定启动失败的 stderr 特征（CDN 403/鉴权过期等）。
# 命中时即便 FFmpeg 未退出也判失败，避免"假成功"导致预览停在 probing。
_STARTUP_FAILURE_HINTS = (
    "403", "forbidden", "鉴权失败", "链接已过期",
    "unauthorized", "401", "access denied",
)

# NVENC availability cache (checked once per process lifetime)
_nvenc_available: bool | None = None
_nvenc_lock = threading.Lock()


def resolve_mse_encode_attempts(
    *,
    is_file: bool,
    nvenc_available: bool,
    gpu_scale_ok: bool,
) -> list[tuple[str, bool]]:
    """返回 (hwaccel_mode, use_nvenc) 的有序尝试列表。

    文件回看常与正在进行的直播录制/预览并行。录制侧已占用 NVENC 时，
    回看再抢同一编码器会得到 ``CreateInputBuffer failed: invalid param``；
    旧逻辑只去掉 ``-hwaccel d3d11va``、编码仍走 ``h264_nvenc``，第二次同样失败。
    因此文件路径直接软解软编。
    """
    if is_file or not nvenc_available:
        return [("", False)]
    first = "cuda_full" if gpu_scale_ok else "d3d11va"
    return [(first, True), ("", True)]


def _check_nvenc() -> bool:
    """Quick test: can FFmpeg use h264_nvenc on this system?"""
    global _nvenc_available
    with _nvenc_lock:
        if _nvenc_available is not None:
            return _nvenc_available
        try:
            cfg = load_config()
            ffmpeg = cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
            if not ffmpeg or not os.path.isfile(ffmpeg):
                _nvenc_available = False
                return False
            env, creation_flags, cwd = prepare_launch(ffmpeg)
            run_kwargs: dict = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 10,
                "env": env,
            }
            if cwd:
                run_kwargs["cwd"] = cwd
            if creation_flags:
                run_kwargs["creationflags"] = creation_flags
            result = subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error",
                 "-f", "lavfi", "-i", "testsrc=duration=1:size=256x256:rate=1",
                 "-c:v", "h264_nvenc", "-frames:v", "1",
                 "-f", "null", "-"],
                **run_kwargs,
            )
            _nvenc_available = result.returncode == 0
        except subprocess.TimeoutExpired as exc:
            # 超时不落缓存：GPU 初始化/杀软可能暂时拖慢探测，本次不缓存以便下次重试
            _log.warning("NVENC probe timed out, not caching result: %s", exc)
            return False
        except Exception as exc:
            _log.warning("NVENC probe failed, falling back to libx264: %s", exc)
            _nvenc_available = False
        return _nvenc_available


class MseStreamer:
    """将直播源以 fMP4 片段形式通过回调推送到前端。

    使用方式::

        streamer = MseStreamer(
            url="http://example.com/live.m3u8",
            on_init_segment=lambda data: ws.send(data),
            on_media_segment=lambda data: ws.send(data),
        )
        streamer.start()
        # ... later ...
        streamer.stop()

    fMP4（分片 MP4）格式说明：
    - init segment（ftyp + moov）：包含编解码器信息和样本表，只发送一次
    - media segment（moof + mdat）：包含实际的音视频帧，持续生成
    - 每个片段通过 MP4 box 标记（ftyp/moof/mdat）自动识别边界
    - 前端通过 MediaSource API 按序追加片段实现低延迟直播
    """

    def __init__(
        self,
        url: str,
        on_init_segment: Callable[[bytes], None],
        on_media_segment: Callable[[bytes], None],
        on_error: Callable[[str], None] | None = None,
        width: int = 0,
        height: int = 0,
        fps: int = 0,
        headers: dict[str, str] | None = None,
        video_bitrate: str = "",
        crf_value: int = 0,
        is_file: bool = False,
        start_offset_sec: float = 0.0,
    ):
        self._url = url
        self._is_file = is_file or (os.path.isfile(url) if url else False)
        self._start_offset_sec = max(0.0, float(start_offset_sec or 0.0))
        self._on_init = on_init_segment
        self._on_segment = on_media_segment
        self._on_error = on_error
        # YUV420/硬件编码器要求视频尺寸为偶数；后端计算路径已偶数化，
        # 这里再做一次边界防御，避免直接构造 MseStreamer 时传入 853x480。
        self._width = max(0, int(width or 0)) & ~1
        self._height = max(0, int(height or 0)) & ~1
        self._fps = fps
        self._headers = headers
        self._video_bitrate = video_bitrate
        self._crf_value = crf_value
        cfg = load_config()
        self._ffmpeg_path = cfg.ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
        # 预览软编回退 CRF 与共享进样同源（LscConfig.shared_ingest_preview_crf，默认 23）。
        # 旧实现这里硬编码 28，而 shared_ingest 的回退取同一个配置键（默认 23），
        # 同一路直播在两种预览模式下的回退画质因此不一致（双基线）。
        # 注意：正常路径的 CRF 由 room_handler._PREVIEW_QUALITY_PRESETS 按预览画质档位
        # （原画 20 / 高清 26 / 标清 30 / 流畅 32）显式传入，这里只是缺省兜底。
        self._fallback_crf = max(1, int(getattr(cfg, "shared_ingest_preview_crf", 23) or 23))
        self._process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._running = False
        self._init_sent = False
        self._segment_parser = Fmp4SegmentParser(max_buffer_bytes=_MAX_SEGMENT_BYTES)
        # 缓存最近一次 init 段，支持前端错过 init 后通过 replay_init() 补发
        self._last_init_segment: bytes | None = None
        # 缓存 FFmpeg 最近 stderr 输出，异常退出时上报具体原因
        self._last_stderr = ""
        # 防止 _on_error 被多次调用（启动探测和 _read_segments 可能同时检测到退出）
        self._error_reported = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_file(self) -> bool:
        """Whether this stream is backed by a local recording file."""
        return self._is_file

    def replay_init(self) -> bool:
        """重发缓存的 init 段。返回 True 表示有缓存可发，False 表示尚无 init 段。

        用于消除 mse_init 早于 rooms_updated 到达前端导致的竞态：
        前端挂载 VideoPreview 后主动调用 request_mse_init，后端据此补发。
        _last_init_segment 为 bytes（不可变），只读访问线程安全。
        """
        if self._last_init_segment is None:
            return False
        try:
            self._on_init(self._last_init_segment)
        except Exception as exc:
            _log.warning("MSE init replay callback failed: %s", exc)
            return False
        return True

    def start(self, startup_probe_timeout: float = 2.0) -> bool:
        """启动 FFmpeg 转码进程和分段读取线程。

        构建 FFmpeg 命令行并启动，随后启动后台线程读取 fMP4 输出。
        包含启动探测逻辑，等待 init segment 产出或 FFmpeg 异常退出。
        硬件解码优先：先尝试 GPU 硬解（降低 CPU），CDN 不兼容时自动回退软解。

        Args:
            startup_probe_timeout: 启动探测超时时间（秒）

        Returns:
            True 表示启动成功，False 表示 FFmpeg 异常退出
        """
        if self._running:
            _log.warning("MseStreamer already running")
            return False

        nvenc_available = _check_nvenc()
        # 硬件解码策略：
        # 1) NVENC + scale_cuda + 仅需 scale（无 fps）→ 全 GPU 管线（cuda 硬解 + scale_cuda）
        # 2) NVENC + 需要 fps 滤镜 → d3d11va 硬解 + CPU 滤镜（fps 无 GPU 版本）
        # 3) 无 NVENC / 文件回看 → 不加硬解（纯 CPU 软编软解）
        has_scale = self._width > 0 and self._height > 0
        has_fps = self._fps > 0
        gpu_scale_ok = (
            nvenc_available
            and has_scale
            and not has_fps
            and scale_cuda_available(self._ffmpeg_path)
        )
        attempts = resolve_mse_encode_attempts(
            is_file=self._is_file,
            nvenc_available=nvenc_available,
            gpu_scale_ok=gpu_scale_ok,
        )
        ok = False
        for index, (hwaccel_mode, use_nvenc) in enumerate(attempts):
            probe_timeout = startup_probe_timeout
            if index > 0:
                _log.warning(
                    "MSE hwaccel(%s) startup failed, retrying without hwaccel",
                    attempts[index - 1][0],
                )
                self._cleanup_after_failed_start()
                probe_timeout = min(2.0, startup_probe_timeout)
            ok = self._try_start(
                hwaccel_mode=hwaccel_mode,
                use_nvenc=use_nvenc,
                startup_probe_timeout=probe_timeout,
            )
            if ok:
                return True
        return ok

    def _cleanup_after_failed_start(self) -> None:
        """清理首次启动失败后的残留状态，为重试做准备。"""
        self._running = False
        self._init_sent = False
        self._error_reported = False
        self._cleanup_process()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=2)
        self._stderr_thread = None

    @staticmethod
    def _bitrate_kbps(video_bitrate: str, default_k: int = 2500) -> int:
        """把 '2500k'/'2.5M'/'2500kbps' 解析成 kbps；失败用默认值，绝不抛 ValueError。"""
        raw = (video_bitrate or "").strip().lower().replace("kbps", "").replace("_", "")
        if not raw:
            return default_k
        try:
            if raw.endswith("m"):
                return int(float(raw[:-1]) * 1000)
            if raw.endswith("k"):
                return int(float(raw[:-1]))
            return int(float(raw))
        except (TypeError, ValueError):
            return default_k

    @staticmethod
    def _bitrate_arg(video_bitrate: str, default: str = "2500k") -> str:
        raw = (video_bitrate or "").strip()
        return raw if raw else default

    def _try_start(
        self,
        *,
        hwaccel_mode: str,
        use_nvenc: bool,
        startup_probe_timeout: float,
    ) -> bool:
        """内部启动逻辑，支持 hwaccel 回退重试。

        Args:
            hwaccel_mode: "cuda_full"（全 GPU）| "d3d11va"（GPU 解码 + CPU 滤镜）| ""（纯 CPU）
            use_nvenc: 是否使用 NVENC 编码
            startup_probe_timeout: 启动探测超时
        """
        # Build video filter chain
        vf_parts: list[str] = []
        if hwaccel_mode == "cuda_full":
            # 全 GPU 管线：scale_cuda 缩放后 hwdownload 把帧下载回系统内存 nv12，
            # 再交给 h264_nvenc 编码。若直接以 cuda 帧交给 auto_scale/-pix_fmt yuv420p，
            # FFmpeg 无法在滤镜间转换会立即退出（历史多次 cuda_full 启动失败根因）。
            if self._width > 0 and self._height > 0:
                # force_divisible_by=2：force_original_aspect_ratio=decrease 会按源
                # 宽高比反算输出尺寸，源 AR 与目标框不一致时会产出奇数（如 854:480
                # 框内放 16:9 源 → 853x480），libx264+yuv420p 要求偶数否则秒退。
                vf_parts.append(
                    f"scale_cuda={self._width}:{self._height}"
                    f":force_original_aspect_ratio=decrease"
                    f":force_divisible_by=2"
                )
            vf_parts.append("hwdownload,format=nv12")
        else:
            # CPU 滤镜路径（d3d11va 自动下载帧到系统内存）
            if self._width > 0 and self._height > 0:
                # 同上：必须 force_divisible_by=2，否则录制回看/直播预览在源 AR
                # 非 854:480 时产出 853x480 触发 "width not divisible by 2" 崩溃。
                vf_parts.append(
                    f"scale={self._width}:{self._height}"
                    f":force_original_aspect_ratio=decrease"
                    f":force_divisible_by=2"
                )
            if self._fps > 0:
                vf_parts.append(f"fps={self._fps}")

        # FFmpeg command for low-latency fMP4 output.
        # 直接映射直播流的音视频轨（-map 0:v / -map 0:a?），保留真实音频。
        # -map 0:a? 的 ? 后缀表示音频轨可选，无音频轨的直播流不会报错。
        # 直播模式：增加 timeout/reconnect 等网络选项；本地文件模式跳过这些。
        # -re 仅用于本地文件回放限速，直播路径禁止追加（避免人为限速累积延迟）。
        cmd = [
            self._ffmpeg_path,
            "-loglevel", "error",
        ]
        if self._is_file:
            cmd += ["-re"]
            if self._start_offset_sec > 0:
                # 文件回放刻意把 MSE 片段归一到本次 -ss 后的 0 秒；
                # 回看已改为前端本地文件播放（方案 A），本文件模式暂无业务调用者。
                cmd += ["-copyts", "-start_at_zero", "-ss", f"{self._start_offset_sec:.3f}"]
        cmd += ["-fflags", "+genpts"]
        # FFmpeg 9 把 -thread_queue_size 挪到 muxer 侧，输入侧带上即硬错误
        # （详见 lsc/utils/ffmpeg_caps.py）；探测一次、进程内缓存。
        if thread_queue_size_input_supported(self._ffmpeg_path):
            cmd += ["-thread_queue_size", "1024"]

        # 硬件解码参数（插在 -i 之前）
        if hwaccel_mode == "cuda_full":
            cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        elif hwaccel_mode == "d3d11va":
            cmd += ["-hwaccel", "d3d11va"]

        if not self._is_file:
            cmd += [
                # 网络超时：连接超时 10s，读写超时 15s
                "-timeout", "10000000",
                "-rw_timeout", "15000000",
                # 断流自动重连（适用于 HLS/RTMP 流）
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
            ]
            # 插入 HTTP headers（B站/虎牙/斗鱼 CDN 强制检查 Referer，缺少会 403）
            if self._headers:
                cmd += headers_to_ffmpeg_input_args(self._headers)

        cmd += [
            "-i", self._url,
            "-map", "0:v",
            "-map", "0:a?",  # 音频轨可选，无音频时不报错
        ]

        # 编码器选择：NVENC 硬件编码优先（大幅降低 CPU 占用），不可用时回退到 libx264 软编码
        if use_nvenc:
            cmd += [
                "-c:v", "h264_nvenc",
                "-preset", "p4",       # 平衡速度与质量
                "-tune", "ll",          # 低延迟
                "-rc", "cbr",
                "-b:v", self._video_bitrate or "2500k",
                "-maxrate", str(MseStreamer._bitrate_kbps(self._video_bitrate) * 12 // 10) + "k",
                "-bufsize", str(MseStreamer._bitrate_kbps(self._video_bitrate) * 2) + "k",
            ]
        else:
            crf = self._crf_value or self._fallback_crf
            bitrate = self._video_bitrate or "1500k"
            max_bitrate = str(self._bitrate_kbps(bitrate, 1500) * 4 // 3) + "k"
            cmd += [
                "-c:v", "libx264",
                "-preset", "veryfast",
                # 低延迟：禁用 B 帧与 lookahead（预览实时性优先于压缩效率）。
                # NVENC 路径已有 -tune ll，CPU 回退路径此前缺等价设置，是软编
                # 预览延迟偏高的主因（预览比直播慢数秒）。
                "-tune", "zerolatency",
                "-crf", str(crf),
                "-b:v", bitrate,
                "-maxrate", max_bitrate,
                "-bufsize", str(int(bitrate.replace("k", "")) * 2) + "k",
            ]

        # cuda_full 已 hwdownload 到系统内存 nv12，用 nv12 作为 NVENC 输入；
        # 其余路径仍保持 yuv420p（软编/x264 及 d3d11va 下载帧的兼容格式）。
        if hwaccel_mode == "cuda_full":
            cmd += ["-pix_fmt", "nv12"]
        else:
            cmd += ["-pix_fmt", "yuv420p"]

        cmd += [
            "-g", "30",  # keyframe every 30 frames (~1s at 30fps)
            "-c:a", "aac",
            "-b:a", "128k",
            "-ar", "44100",
            "-ac", "2",
            "-shortest",
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            # muxer 不缓冲：分片一生成立即写出管道，降低 mux 侧延迟
            "-flush_packets", "1",
            "-frag_duration", "1000000",  # 1000ms fragments
            "pipe:1",
        ]
        if not self._is_file and self._url.lower().endswith('.m3u8'):
            # 从 HLS 直播最新分片开始读取；插入到唯一的 -i 之前
            # 由于 FFmpeg 按位置解析选项，-live_start_index -1 必须在对应 -i 之前
            i_indices = [i for i, arg in enumerate(cmd) if arg == '-i']
            if len(i_indices) >= 1:
                insert_idx = i_indices[0]  # 唯一的 -i 位置
                # 注意 list.insert(idx, item) 是在 idx 前插入。
                # 要得到正确的顺序 [-live_start_index, -1, -i, url]，
                # 必须先 insert -1（它会在 idx 前），再 insert -live_start_index
                # （它会在 -1 前）。否则顺序会反过来变成 [-1, -live_start_index]。
                cmd.insert(insert_idx, '-1')
                cmd.insert(insert_idx, '-live_start_index')

        # Insert video filter if needed
        if vf_parts:
            scale_str = ",".join(vf_parts)
            # 在 -c:v 之前插入 -vf scale_str
            insert_idx = -1
            for i, arg in enumerate(cmd):
                if arg == "-c:v":
                    insert_idx = i
                    break
            if insert_idx >= 0:
                cmd.insert(insert_idx, scale_str)
                cmd.insert(insert_idx, "-vf")

        try:
            env, creation_flags, cwd = prepare_launch(self._ffmpeg_path)
            # 诊断：INFO 脱敏，完整命令仅 DEBUG
            _log.info("FFmpeg command: %s", _redact_ffmpeg_cmd(cmd))
            popen_kwargs: dict = {
                # stdin 从不写入：显式 DEVNULL，避免继承父进程 stdin 句柄。
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "env": env,
            }
            if creation_flags:
                popen_kwargs["creationflags"] = creation_flags
            if cwd:
                popen_kwargs["cwd"] = cwd
            # 全局派生闸（CLAUDE.md §7.4）：预览正是 2026-09-15 冻结事故里被争抢的一方，
            # 启动瞬间必须计入中央账。名额只在 Popen 期间占用，随后转 note_child 记账。
            with spawn_slot("preview", timeout_sec=10.0):
                self._process = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S603
                note_child(self._process, "preview")
            # 读侧保持**阻塞**：stdout/stderr 各由专用读线程按阻塞 EOF 约定消费
            # （read() 返回空 = 进程退出/管道关闭）。设 O_NONBLOCK 会让无数据时的
            # read 返回 None/b'' 被判成 EOF、读线程提前退出 ⇒ 预览停滞到 15s
            # watchdog 才报「流编码无响应」（CLAUDE.md §11.2 记载的同款坑，
            # 2026-09-24 修复：此前读侧被误设非阻塞；写侧非阻塞属 shared_ingest
            # 的 stdin 路径，不在这里）。
        except Exception as exc:
            _log.error("Failed to start FFmpeg: %s", exc)
            if self._on_error:
                self._on_error(f"MSE 流启动失败: {exc}")
            return False

        self._running = True
        self._init_sent = False
        self._segment_parser = Fmp4SegmentParser(max_buffer_bytes=_MAX_SEGMENT_BYTES)
        self._last_stderr = ""
        self._thread = threading.Thread(target=self._read_segments, daemon=True)
        self._thread.start()
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()
        source_kind = "file" if self._is_file else "live"
        hw_label = hwaccel_mode or "cpu"
        _log.info("MseStreamer started (%s, hw=%s) for %s", source_kind, hw_label, self._url[:80])

        # 启动探测：轮询检查 init segment 是否已产出或 FFmpeg 是否已退出
        # 比固定 sleep 更快——init 产出后立即返回，不必等满 probe_timeout
        deadline = time.monotonic() + startup_probe_timeout
        while time.monotonic() < deadline:
            if self._init_sent:
                return True
            proc = self._process
            if proc is not None and proc.poll() is not None:
                time.sleep(0.3)
                self._running = False
                # 启动失败时清理 FFmpeg 进程，防止进程泄漏
                self._cleanup_process()
                if not self._error_reported:
                    self._error_reported = True
                    err_msg = self._last_stderr.strip()[:500] if self._last_stderr else "FFmpeg 进程异常退出"
                    _log.error("FFmpeg exited immediately: %s", err_msg)
                    if self._on_error:
                        self._on_error(f"流连接失败: {err_msg}")
                return False
            time.sleep(0.15)

        # 超时但未退出 → 检查 stderr 是否已含明确的连接失败特征（CDN 403 等），
        # 有则判失败避免"假成功"，否则假定成功（init 可能在探测后才产出）
        stderr = self._last_stderr or ""
        if any(hint in stderr.lower() for hint in _STARTUP_FAILURE_HINTS):
            self._running = False
            self._cleanup_process()
            if not self._error_reported:
                self._error_reported = True
                err_msg = stderr.strip()[:500]
                _log.error("FFmpeg probe timeout with error: %s", err_msg)
                if self._on_error:
                    self._on_error(f"流连接失败: {err_msg}")
            return False
        return True

    def _read_stderr(self) -> None:
        """读取 FFmpeg stderr，保留最近错误输出用于诊断。"""
        if self._process is None or self._process.stderr is None:
            return
        buf: list[str] = []
        try:
            while self._running:
                line = self._process.stderr.readline()
                if not line:
                    break
                buf.append(line.decode("utf-8", errors="replace").rstrip())
                if len(buf) > 100:
                    buf.pop(0)
        except Exception as exc:
            _log.warning("Error reading FFmpeg stderr: %s", redact_text(exc))
        finally:
            self._last_stderr = redact_text("\n".join(buf[-20:]))

    def _cleanup_process(self) -> None:
        """清理 FFmpeg 进程（不停止读取线程），用于启动失败时的进程回收。"""
        proc = self._process
        if proc is not None:
            try:
                if proc.poll() is None:
                    kill_process_tree(proc)
                    proc.wait(timeout=2)
            except Exception as exc:
                _log.warning("MSE process cleanup failed: %s", exc)
            finally:
                try:
                    if proc.stdout:
                        proc.stdout.close()
                except Exception as exc:
                    # 管道 close 失败在 Windows 上偶发（句柄已随进程退出回收）：
                    # 清理路径允许静默，但按 §11.4 留 debug。
                    _log.debug("MSE stdout close failed: %s", exc)
                try:
                    if proc.stderr:
                        proc.stderr.close()
                except Exception as exc:
                    _log.debug("MSE stderr close failed: %s", exc)
                self._process = None
                # 中央账（§7.4）：确认 terminate/kill/wait 流程结束后才注销。
                forget_child(proc)

    def stop(self) -> None:
        """Stop the streamer and clean up resources."""
        self._running = False
        proc = self._process
        if proc is not None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc)
                    proc.wait(timeout=2)
            except Exception as exc:
                _log.warning("Error stopping FFmpeg: %s", exc)
            finally:
                # 显式关闭管道，防止文件描述符泄漏（Windows 上尤为重要）
                try:
                    if proc.stdout:
                        proc.stdout.close()
                except Exception as exc:
                    _log.warning("MSE stdout pipe close failed: %s", exc)
                try:
                    if proc.stderr:
                        proc.stderr.close()
                except Exception as exc:
                    _log.warning("MSE stderr pipe close failed: %s", exc)
                self._process = None
                # 中央账（§7.4）：terminate/kill/wait 结束后才注销。
                forget_child(proc)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=2)
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            self._watchdog_thread.join(timeout=2)
        _log.info("MseStreamer stopped")

    def _read_segments(self) -> None:
        """从 FFmpeg stdout 读取 fMP4 输出并按片段分发。

        读取线程以 daemon 方式运行，持续从 FFmpeg 的 stdout 管道阻塞读取数据。
        通过识别 ftyp/moof/mdat 等 MP4 box 标记来分割片段：
        - ftyp + moov 组成 init segment，只发送一次
        - moof + mdat 组成 media segment，持续发送

        包含独立 watchdog 线程做无数据超时检测（15 秒），
        当 FFmpeg 停止产出数据时强杀进程以解除阻塞读取，并上报错误。
        """
        # 保存局部引用，避免 stop() 并发置 None 导致 AttributeError
        proc = self._process
        if proc is None or proc.stdout is None:
            return

        # Buffer for incomplete reads
        # Track seen box types to detect init segment boundaries
        # 上次收到数据的时间戳（用 list 包装以便 watchdog 闭包修改）
        # Python GIL 保证 float 赋值原子性，list[0] 读写同样安全
        last_data_time = [time.monotonic()]
        _NO_DATA_TIMEOUT = 15.0  # 15 秒无数据则认为 FFmpeg hang 住

        # ── Watchdog 线程：监控 stdout 数据流，超时则强杀 FFmpeg ──
        def _watchdog() -> None:
            while self._running:
                if proc.poll() is not None:
                    return
                if time.monotonic() - last_data_time[0] > _NO_DATA_TIMEOUT:
                    if not self._error_reported and self._on_error:
                        self._error_reported = True
                        _log.error(
                            "FFmpeg stdout read timeout (%ds): no data received",
                            _NO_DATA_TIMEOUT,
                        )
                        self._on_error("流编码无响应：读取超时")
                    # 强杀 FFmpeg → stdout 管道关闭 → 阻塞 read() 返回空 → 主线程退出
                    try:
                        kill_process_tree(proc)
                    except Exception as exc:
                        _log.warning("MSE watchdog kill failed: %s", exc)
                    # D-4: 显式关闭 stdout 管道，确保即使 kill 信号未及时生效，
                    # 阻塞的 read() 也能立即返回，避免读取线程永久挂起
                    try:
                        if proc.stdout:
                            proc.stdout.close()
                    except Exception as exc:
                        _log.warning("MSE watchdog stdout close failed: %s", exc)
                    return
                time.sleep(1.0)

        if not self._is_file:
            self._watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
            self._watchdog_thread.start()

        try:
            while self._running:
                # 阻塞读取：FFmpeg 产出数据时立即返回，被 kill 后返回空
                try:
                    chunk = proc.stdout.read(65536)
                except (OSError, ValueError):
                    break

                if not chunk:
                    # FFmpeg 退出或管道关闭
                    if proc.poll() is not None:
                        stderr_output = b""
                        if proc.stderr:
                            try:
                                stderr_output = proc.stderr.read(4096)
                            except Exception as exc:
                                _log.warning("MSE stderr read on FFmpeg exit failed: %s", exc)
                        if self._is_file:
                            _log.info("File MSE playback finished: %s", self._url[:80])
                        elif self._running and not self._error_reported and self._on_error:
                            self._error_reported = True
                            err_msg = redact_text((
                                self._last_stderr
                                or stderr_output.decode("utf-8", errors="replace")
                            )[:500])
                            _log.error("FFmpeg exited unexpectedly: %s", err_msg)
                            self._on_error(
                                f"流编码异常终止: {err_msg}" if err_msg else "流编码异常终止"
                            )
                    break

                last_data_time[0] = time.monotonic()
                for segment in self._segment_parser.feed(chunk):
                    if segment.kind == "init":
                        self._last_init_segment = segment.data
                        try:
                            self._on_init(segment.data)
                        except Exception as exc:
                            _log.warning("MSE init segment callback failed: %s", exc)
                        self._init_sent = True
                        _log.info("Init segment sent (%d bytes)", len(segment.data))
                    elif segment.kind == "media":
                        try:
                            self._on_segment(segment.data)
                        except Exception as exc:
                            _log.warning("MSE media segment callback failed: %s", exc)

        except Exception as exc:
            _log.error("Segment reader error: %s", exc)
            if self._running and not self._error_reported and self._on_error:
                self._error_reported = True
                self._on_error(f"分段读取错误: {exc}")
        finally:
            self._running = False
