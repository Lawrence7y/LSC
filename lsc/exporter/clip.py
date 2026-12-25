"""
LSC Clip Exporter
=================

ClipExporter 是直播切片系统（LSC）的导出核心，负责将识别出的高光片段
从原始视频中精确截取并编码为独立的 MP4 文件。

整体架构
--------
- 单片段导出入口：:meth:`ClipExporter.export_clip`，构建 FFmpeg 命令并执行，
  使用 ``-ss`` 快速定位 + ``-t`` 时长截取实现精确切片。
- 批量导出入口：:meth:`ClipExporter.export_all`，以生成器模式逐个产出
  :class:`ExportResult`，便于上游流式处理而无需缓存全量结果。
- 原子写入保证：导出结果先写入 ``uuid`` 命名的临时文件，FFmpeg 成功退出
  后再通过 ``os.replace`` 更名为最终路径，避免用户看到半成品文件。
- 缩略图异步生成：利用共享线程池在后台抽取关键帧，不阻塞主导出流程。

关键特性
--------
- 双编码模式：``copy``（流拷贝，零重编码）与 ``reencode``（libx264/HW 重编码）。
- Copy 模式 Smart Rendering：非零起点无滤镜时，按 ``packet flags=K`` 关键帧做
  「头部短重编 + 中段流拷贝 + 尾部短重编」三段拼接（Case A 起点已在关键帧时直接
  ``-c copy``）；任一环节失败自动回退全段重编码，绝不牺牲切口正确性。
- Full-CUDA 9:16：支持 ``scale_cuda + pad_cuda + setsar=1`` 零拷贝 letterbox
  （等比缩放 + 补黑边，不中心裁剪，SAR=1:1，无 ``hwdownload``），运行时失败回退 CPU 滤镜。
- 中央派生预算：所有 FFmpeg 派生均经 ``spawn_slot("export", fail_open=True)``
  包住启动瞬间，并配对 ``note_child`` / ``forget_child``。
- 实时进度回调：通过 ``-progress pipe:1`` 读取 FFmpeg 进度，支持进程追踪
  与取消（``on_process``），看门狗超时统一由 ``compute_export_watchdog_timeout`` 计算。
- 路径安全防护：文件名消毒（移除 Windows 非法字符）+ ``os.path.realpath``
  双重校验，防止路径遍历攻击。
"""

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from threading import Thread
from typing import Any
from uuid import uuid4

from lsc import get_logger
from lsc.config import ExportProfile, LscConfig, preferred_hw_video_codec
from lsc.utils.encoder_caps import resolve_encoder
from lsc.utils.gpu_ffmpeg import (
    build_cpu_vf,
    build_cuda_vertical_vf,
    build_cuda_vf,
    input_hwaccel_args,
    prefer_gpu_filters,
    probe_cuda_vertical_filters,
)
from lsc.utils.process_launcher import (
    forget_child,
    kill_process_tree,
    note_child,
    prepare_launch,
    run_hidden,
    set_stream_nonblocking,
    spawn_slot,
)

_log = get_logger(__name__)

_DEFAULT_CRF = 23
_DEFAULT_AUDIO_BITRATE = "128k"
_DEFAULT_VSCALE = "scale=1080:1920"

# 帧率比较容差：源帧率与目标差异小于此值视为相等，避免无意义的 fps 滤镜
_FPS_TOLERANCE = 0.5

#: 源探测 LRU 上限（一次导出复用同一份 ffprobe 结果）
_SOURCE_PROBE_CACHE_MAX = 64
# Smart Rendering 参数
_KEYFRAME_ALIGN_TOLERANCE_SEC = 0.05
_MIN_MID_KEYFRAME_SPAN_SEC = 4.0
_KEYFRAME_PROBE_PAD_SEC = 10.0
_SMART_RENDER_DURATION_TOLERANCE_SEC = 0.35
_VIDEO_TIMESCALE = "90000"


def _parse_stream_fps(fps_str: str) -> float | None:
    """解析 FFprobe 帧率字符串（如 "30/1" 或 "30000/1001"）为浮点数。"""
    if not fps_str:
        return None
    try:
        if "/" in fps_str:
            num, den = fps_str.split("/", 1)
            num_f, den_f = float(num), float(den)
            return num_f / den_f if den_f else None
        return float(fps_str)
    except (ValueError, ZeroDivisionError):
        return None


def _parse_fps_value(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if f > 0 and math.isfinite(f) else None
    if isinstance(value, str):
        return _parse_stream_fps(value)
    return None


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        f = float(value)
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError):
        return 0.0


def compute_export_watchdog_timeout(
    width: int | None,
    height: int | None,
    hardware_encoder: bool,
    base: int = 300,
) -> int:
    """Compute FFmpeg export watchdog timeout from source resolution and encoder type."""
    timeout = base
    if width and height:
        pixels = int(width) * int(height)
        # >= so exact 4K/1080p match their tier (not just above)
        if pixels >= 3840 * 2160:
            timeout = int(timeout * 2.5)
        elif pixels >= 1920 * 1080:
            timeout = int(timeout * 1.5)
    if not hardware_encoder:
        timeout = int(timeout * 2.0)
    return timeout


def parse_ffmpeg_progress_line(line: str, state: dict[str, int]) -> None:
    """Parse a single FFmpeg progress line and update state dict.

    不同 FFmpeg 版本会输出 ``out_time_us``、``out_time_ms`` 或
    ``out_time=HH:MM:SS.microseconds``。其中历史字段 ``out_time_ms`` 的
    实际单位也是微秒。统一换算为 ``out_time_us``。
    """
    if "=" not in line:
        return
    key, value = line.strip().split("=", 1)
    if key in {"out_time_us", "out_time_ms"}:
        try:
            elapsed_us = int(value)
        except ValueError:
            return
        state["out_time_us"] = max(0, elapsed_us)
        # 保留旧键，兼容现有调用方与测试。
        state["out_time_ms"] = max(0, elapsed_us)
        return
    if key == "out_time":
        try:
            hours, minutes, seconds = value.split(":", 2)
            elapsed_us = int(
                (int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1_000_000
            )
        except (TypeError, ValueError):
            return
        state["out_time_us"] = max(0, elapsed_us)
        state["out_time_ms"] = max(0, elapsed_us)


@dataclass
class ExportResult:
    """Result of a clip export operation."""
    success: bool
    output_path: str
    clip_index: int
    title: str
    duration: float = 0.0
    file_size_mb: float = 0.0
    thumbnail_path: str = ""
    error: str = ""


@dataclass(frozen=True)
class _SourceProbeInfo:
    """单次 ffprobe 聚合探测结果（视频 + 音频信息一次取回）。"""

    codec_name: str = ""
    width: int = 0
    height: int = 0
    fps: float | None = None
    pix_fmt: str = ""
    duration: float = 0.0
    has_audio: bool = False
    audio_codec: str = ""
    audio_sample_rate: int = 0
    audio_channels: int = 0
    valid: bool = False


_SOURCE_PROBE_CACHE: "OrderedDict[tuple[str, int, int], _SourceProbeInfo]" = OrderedDict()
_SOURCE_PROBE_CACHE_LOCK = threading.RLock()


def _source_cache_key(video_path: str) -> tuple[str, int, int] | None:
    try:
        st = os.stat(video_path)
        return (os.path.abspath(video_path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def clear_source_probe_cache() -> None:
    """清空源视频探测 LRU 缓存（测试与长会话手动失效用）。"""
    with _SOURCE_PROBE_CACHE_LOCK:
        _SOURCE_PROBE_CACHE.clear()


def _cleanup_tmp(path: str) -> None:
    """安全删除临时文件，忽略不存在的情况。"""
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _concat_file_line(path: str) -> str:
    """FFmpeg concat demuxer ``file`` 行转义（统一正斜杠 + 单引号转义）。"""
    normalized = path.replace("\\", "/")
    escaped = normalized.replace("'", "'\\''")
    return f"file '{escaped}'\n"


class ClipExporter:
    """基于 FFmpeg 的片段导出器，支持缩略图、竖屏 letterbox 与 Smart Rendering。

    生命周期
    --------
    ``__init__(config)`` → :meth:`export_clip` 或 :meth:`export_all`
    → 产出 :class:`ExportResult`。

    导出模式
    --------
    - ``copy``：直接拷贝视频/音频流，速度最快。配置了滤镜时回退重编码；
      非零起点优先尝试 Smart Rendering（仅短首尾重编码、中段流拷贝），
      失败再回退全段重编码。
    - ``reencode``：使用 ``libx264``（或配置的硬件编码器）重新编码，确保起止时间
      精确。
    """

    # Shared pool for thumbnail generation so exports don't block each other.
    _thumbnail_executor: ThreadPoolExecutor | None = None
    _thumbnail_lock = threading.Lock()

    def _probe_source_info(self, video_path: str) -> _SourceProbeInfo:
        """单次 ffprobe 拉取全部源信息并按 (abspath, mtime_ns, size) 做 LRU 缓存。"""
        if not video_path or not os.path.isfile(video_path):
            return _SourceProbeInfo()
        key = _source_cache_key(video_path)
        if key is not None:
            with _SOURCE_PROBE_CACHE_LOCK:
                cached = _SOURCE_PROBE_CACHE.get(key)
                if cached is not None:
                    _SOURCE_PROBE_CACHE.move_to_end(key)
                    return cached

        info = _SourceProbeInfo()
        cmd = [
            self.ffprobe,
            "-v", "error",
            "-show_entries",
            (
                "format=duration:"
                "stream=index,codec_type,codec_name,width,height,"
                "r_frame_rate,avg_frame_rate,pix_fmt,duration,sample_rate,channels,time_base"
            ),
            "-of", "json",
            video_path,
        ]
        try:
            result = run_hidden(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                spawn_category="export_probe",
            )
            if result.returncode == 0:
                payload = json.loads(result.stdout or "{}")
                streams = payload.get("streams") or []
                fmt = payload.get("format") or {}
                duration = _safe_float(fmt.get("duration"))
                v_stream: dict[str, Any] | None = None
                a_stream: dict[str, Any] | None = None
                for s in streams:
                    if not isinstance(s, dict):
                        continue
                    ctype = s.get("codec_type")
                    if ctype == "video" and v_stream is None:
                        v_stream = s
                    elif ctype == "audio" and a_stream is None:
                        a_stream = s
                if v_stream is not None:
                    fps = _parse_fps_value(v_stream.get("avg_frame_rate")) or _parse_fps_value(
                        v_stream.get("r_frame_rate")
                    )
                    stream_dur = _safe_float(v_stream.get("duration"))
                    info = _SourceProbeInfo(
                        codec_name=str(v_stream.get("codec_name") or "").lower(),
                        width=_safe_int(v_stream.get("width")),
                        height=_safe_int(v_stream.get("height")),
                        fps=fps if fps and fps > 0 else None,
                        pix_fmt=str(v_stream.get("pix_fmt") or "").lower(),
                        duration=duration or stream_dur,
                        has_audio=a_stream is not None,
                        audio_codec=str((a_stream or {}).get("codec_name") or "").lower(),
                        audio_sample_rate=_safe_int((a_stream or {}).get("sample_rate")),
                        audio_channels=_safe_int((a_stream or {}).get("channels")),
                        valid=True,
                    )
                elif key is not None:
                    # 没有视频流也缓存结果，避免重复 ffprobe 同一个坏文件。
                    info = _SourceProbeInfo(
                        has_audio=a_stream is not None,
                        duration=duration,
                        valid=True,
                    )
        except Exception as exc:
            _log.debug("source probe failed for %s: %s", video_path, exc)
            info = _SourceProbeInfo()

        if key is not None and info.valid:
            with _SOURCE_PROBE_CACHE_LOCK:
                _SOURCE_PROBE_CACHE[key] = info
                _SOURCE_PROBE_CACHE.move_to_end(key)
                while len(_SOURCE_PROBE_CACHE) > _SOURCE_PROBE_CACHE_MAX:
                    _SOURCE_PROBE_CACHE.popitem(last=False)
        return info

    def _probe_source_video(self, video_path: str) -> tuple[tuple[int, int] | None, float | None]:
        """探测源视频的分辨率和平均帧率（走单次 ffprobe LRU 缓存）。"""
        info = self._probe_source_info(video_path)
        resolution = (info.width, info.height) if (info.width and info.height) else None
        fps = float(info.fps) if info.fps else None
        return resolution, fps

    def _probe_codec_name(self, video_path: str) -> str | None:
        info = self._probe_source_info(video_path)
        return info.codec_name or None

    def _probe_source_pix_fmt(self, video_path: str) -> str | None:
        """源视频像素格式（用于决定能不能交给 `-c:v *_cuvid`）。

        必须显式探测：`h264_cuvid` 对 4:4:4 源会报
        `Codec h264_cuvid is not supported with this chroma format` 并以 -22 退出；
        而这条失败在「无 GPU 滤镜」的分支上不会触发 CPU 回退 ⇒ 导出整体失败。
        """
        info = self._probe_source_info(video_path)
        return info.pix_fmt or None

    def _run_export_process(
        self,
        cmd: list[str],
        *,
        timeout_sec: float,
        env: dict[str, str] | None = None,
        creation_flags: int = 0,
        cwd: str | None = None,
        on_process: Callable[[subprocess.Popen], None] | None = None,
    ) -> tuple[int, str]:
        """在 ``spawn_slot('export', fail_open=True)`` 下启动 FFmpeg 并登记存活账。"""
        env_l, flags_l, cwd_l = prepare_launch(self.ffmpeg)
        use_env = env if env is not None else env_l
        use_flags = creation_flags or flags_l
        use_cwd = cwd if cwd is not None else cwd_l
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": use_env,
            "cwd": use_cwd,
        }
        if use_flags:
            popen_kwargs["creationflags"] = use_flags

        proc: subprocess.Popen | None = None
        try:
            with spawn_slot("export", timeout_sec=10.0, fail_open=True):
                proc = subprocess.Popen(cmd, **popen_kwargs)
            note_child(proc, category="export")
            if on_process is not None:
                try:
                    on_process(proc)
                except Exception as exc:
                    _log.warning("导出 on_process 回调异常: %s", exc)
            try:
                _out, err = proc.communicate(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                try:
                    kill_process_tree(proc)
                    proc.communicate(timeout=5)
                except Exception as exc:
                    _log.warning("timeout cleanup failed (pid=%s): %s", proc.pid, exc)
                raise
            return int(proc.returncode or 0), (err or "")
        finally:
            if proc is not None:
                forget_child(proc)

    def _export_cpu_fallback(
        self,
        *,
        video_path: str,
        start_sec: float,
        duration: float,
        effective_profile: ExportProfile,
        tmp_output_path: str,
        env: dict[str, str],
        creation_flags: int,
        cwd: str | None,
        progress_callback: Callable[[float, float], bool] | None,
        on_process: Callable[[subprocess.Popen], None] | None,
    ) -> bool:
        """GPU 滤镜失败后：CUVID 硬解 + CPU letterbox/scale + NVENC/软编。"""
        cpu_vf = build_cpu_vf(
            vertical_crop=effective_profile.vertical_crop,
            resolution=effective_profile.resolution,
            fps=effective_profile.fps,
        )
        codec_name = self._probe_codec_name(video_path)
        hw = input_hwaccel_args(
            codec_name=codec_name,
            prefer_cuvid=True,
            output_format_cuda=False,
            ffmpeg_path=self.ffmpeg,
        )
        start_r = round(float(start_sec), 3)
        dur_r = max(0.001, round(float(duration), 3))
        cmd = [self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output", *hw]
        cmd += ["-ss", f"{start_r:.3f}", "-i", video_path, "-t", f"{dur_r:.3f}"]
        cmd += effective_profile.ffmpeg_video_args()
        cmd += effective_profile.ffmpeg_audio_args()
        cmd += cpu_vf
        cmd += ["-movflags", "+faststart", tmp_output_path]
        _log.info("export CPU fallback filters=%s", cpu_vf[1] if cpu_vf else "none")
        proc: subprocess.Popen | None = None
        try:
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "env": env,
                "cwd": cwd,
            }
            if creation_flags:
                popen_kwargs["creationflags"] = creation_flags
            with spawn_slot("export", timeout_sec=10.0, fail_open=True):
                proc = subprocess.Popen(cmd, **popen_kwargs)
            note_child(proc, category="export")
            if on_process is not None:
                try:
                    on_process(proc)
                except Exception as exc:
                    _log.warning("导出 on_process 回调异常: %s", exc)
            src_res, _ = self._probe_source_video(video_path)
            src_w, src_h = src_res if src_res else (None, None)
            hw_enc = bool(getattr(effective_profile, "is_hardware", True))
            watchdog_timeout = compute_export_watchdog_timeout(src_w, src_h, hw_enc)
            try:
                returncode = proc.wait(timeout=watchdog_timeout)
            except subprocess.TimeoutExpired:
                try:
                    kill_process_tree(proc)
                    proc.wait(timeout=5)
                except Exception as exc:
                    _log.warning(
                        "Failed to kill CPU fallback FFmpeg (PID=%s): %s",
                        proc.pid, exc,
                    )
                return False
            return returncode == 0 and os.path.isfile(tmp_output_path)
        except Exception as exc:
            _log.warning("CPU fallback export failed: %s", exc)
            return False
        finally:
            if proc is not None:
                forget_child(proc)

    def _probe_keyframes(self, video_path: str, start_sec: float, end_sec: float) -> list[float]:
        """在 ``[start-10, end+10]`` 窗口内探测关键帧 PTS（仅取 ``flags`` 含 ``K`` 的包）。

        注意：不能用 ``pict_type=I`` 替代——非关键帧 I-frame 在开放 GOP / 场景切换中
        真实存在，把非 K 的 I 帧当切点会产生花屏与 Non-monotonic DTS。
        """
        lo = max(0.0, round(float(start_sec) - _KEYFRAME_PROBE_PAD_SEC, 3))
        hi = max(lo + 1.0, round(float(end_sec) + _KEYFRAME_PROBE_PAD_SEC, 3))
        cmd = [
            self.ffprobe,
            "-v", "error",
            "-select_streams", "v:0",
            "-read_intervals", f"{lo:.3f}%{hi:.3f}",
            "-show_packets",
            "-show_entries", "packet=pts_time,flags",
            "-of", "csv=p=0",
            video_path,
        ]
        result = run_hidden(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            spawn_category="export_probe",
        )
        if result.returncode != 0:
            raise RuntimeError(f"keyframe ffprobe failed: {(result.stderr or '').strip()[-200:]}")
        keyframes: list[float] = []
        for line in (result.stdout or "").splitlines():
            line = line.strip()
            if not line or "," not in line:
                continue
            parts = line.split(",")
            flags = parts[1].strip()
            if "K" not in flags:
                continue
            try:
                pts = float(parts[0].strip())
            except (ValueError, IndexError):
                continue
            if math.isfinite(pts):
                keyframes.append(round(pts, 6))
        keyframes.sort()
        # 去重
        out: list[float] = []
        for k in keyframes:
            if not out or abs(k - out[-1]) > 1e-4:
                out.append(k)
        return out

    def _smart_render_head_tail_profile(
        self,
        src_codec: str,
        pix_fmt: str,
        fps: float | None,
    ) -> tuple[list[str], list[str]]:
        """构造与源编码族匹配的短首尾重编码参数（-bf 0 -video_track_timescale 90000）。"""
        pix_yuv = pix_fmt if pix_fmt in ("yuv420p", "nv12") else "yuv420p"
        if src_codec in ("hevc", "h265"):
            nvenc_hevc = resolve_encoder("hevc_nvenc")[0] == "hevc_nvenc"
            codec = "hevc_nvenc" if nvenc_hevc else "libx265"
            vargs = ["-c:v", codec]
            if codec.endswith("_nvenc"):
                vargs += ["-preset", "p1", "-rc", "vbr", "-cq", str(_DEFAULT_CRF)]
            else:
                vargs += ["-preset", "veryfast", "-crf", str(_DEFAULT_CRF)]
            if pix_fmt in ("p010le", "yuv420p10le") and not nvenc_hevc:
                vargs += ["-pix_fmt", pix_fmt]
            else:
                vargs += ["-pix_fmt", pix_yuv]
            vargs += ["-bf", "0", "-tag:v", "hvc1"]
        else:
            codec = preferred_hw_video_codec()
            vargs = ["-c:v", codec]
            if codec.endswith("_nvenc"):
                vargs += ["-preset", "p1", "-rc", "vbr", "-cq", str(_DEFAULT_CRF)]
            else:
                vargs += ["-preset", "veryfast", "-crf", str(_DEFAULT_CRF)]
            vargs += ["-pix_fmt", pix_yuv, "-bf", "0"]
        if fps and fps > 0:
            vargs += ["-r", f"{fps:.6g}"]
        vargs += ["-vf", "setsar=1", "-video_track_timescale", _VIDEO_TIMESCALE]
        return vargs, ["-c:a", "aac", "-b:a", _DEFAULT_AUDIO_BITRATE]

    def _probe_file_duration_seconds(self, path: str) -> float:
        cmd = [
            self.ffprobe,
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "json",
            path,
        ]
        result = run_hidden(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            spawn_category="export_probe",
        )
        if result.returncode != 0:
            raise RuntimeError(f"duration probe failed for {path}")
        data = json.loads(result.stdout or "{}")
        return _safe_float((data.get("format") or {}).get("duration"))

    def _verify_smart_output(self, path: str, expected_duration: float) -> None:
        """校验产物存在、非空、时长在 ±0.35s 内且可完整解码无错误。"""
        if not os.path.isfile(path):
            raise RuntimeError("smart render output missing")
        if os.path.getsize(path) <= 0:
            raise RuntimeError("smart render output is empty")
        out_dur = self._probe_file_duration_seconds(path)
        if out_dur <= 0 or abs(out_dur - expected_duration) > _SMART_RENDER_DURATION_TOLERANCE_SEC:
            raise RuntimeError(
                f"smart render duration mismatch: got {out_dur:.3f}s, expected {expected_duration:.3f}s"
            )
        # 完整解码校验（-xerror 遇解码错误立即非零退出），确保 K_out 排除/拼接边界无损坏帧。
        dec_cmd = [
            self.ffmpeg, "-v", "error", "-xerror", "-i", path, "-f", "null", "-",
        ]
        env, creation_flags, cwd = prepare_launch(self.ffmpeg)
        proc: subprocess.Popen | None = None
        try:
            with spawn_slot("export", timeout_sec=10.0, fail_open=True):
                proc = subprocess.Popen(  # type: ignore[call-overload]
                    dec_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=cwd,
                    **({"creationflags": creation_flags} if creation_flags else {}),
                )
            note_child(proc, category="export")
            _out, err = proc.communicate(timeout=120)
            if proc.returncode != 0 or (err or "").strip():
                raise RuntimeError(
                    f"smart render decode check failed: {(err or '').strip()[:300]}"
                )
        except subprocess.TimeoutExpired as exc:
            if proc is not None:
                kill_process_tree(proc)
            raise RuntimeError("smart render decode check timed out") from exc
        finally:
            if proc is not None:
                forget_child(proc)

    def _export_smart_render(
        self,
        *,
        video_path: str,
        start_sec: float,
        end_sec: float,
        duration: float,
        profile: ExportProfile,
        tmp_output_path: str,
        src_info: _SourceProbeInfo,
        watchdog_timeout: int,
        on_process: Callable[[subprocess.Popen], None] | None = None,
    ) -> bool:
        """Smart Rendering 主流程。任何步骤失败返回 False（由调用方回退全段重编码）。"""
        start_r = round(float(start_sec), 3)
        end_r = round(float(end_sec), 3)
        dur_r = max(0.001, round(end_r - start_r, 3))

        codec_name = (src_info.codec_name or "").lower()
        if codec_name not in ("h264", "hevc", "h265"):
            return False
        if not video_path.lower().endswith((".mp4", ".m4v", ".mov")):
            return False

        tmp_dir = ""
        try:
            keyframes = self._probe_keyframes(video_path, start_r, end_r)
            tmp_dir = tempfile.mkdtemp(prefix=".smart_render_", dir=os.path.dirname(tmp_output_path) or None)

            # Case A: 起点已在关键帧上（±0.05s 内）→ 直接单次 -c copy。
            near_keys = [k for k in keyframes if abs(k - start_r) <= _KEYFRAME_ALIGN_TOLERANCE_SEC]
            if near_keys:
                target_k = min(near_keys, key=lambda k: abs(k - start_r))
                seek_in = max(0.0, round(target_k, 3))
                seek_dur = max(0.001, round(end_r - seek_in, 3))
                case_a_out = os.path.join(tmp_dir, "case_a.mp4")
                cmd = [
                    self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output",
                    "-ss", f"{seek_in:.3f}", "-i", video_path, "-t", f"{seek_dur:.3f}",
                    "-c", "copy", "-movflags", "+faststart", case_a_out,
                ]
                rc, err = self._run_export_process(
                    cmd, timeout_sec=watchdog_timeout, on_process=on_process,
                )
                if rc != 0:
                    raise RuntimeError(f"case A copy failed (rc={rc}): {err[-200:]}")
                self._verify_smart_output(case_a_out, dur_r)
                os.replace(case_a_out, tmp_output_path)
                _log.info("smart render Case A (-c copy at keyframe %.3f) succeeded", target_k)
                return True

            # Case B: K_in 为严格晚于 start 的第一个关键帧，K_out 为严格早于 end 的最后一个关键帧。
            after_keys = [k for k in keyframes if k > start_r + _KEYFRAME_ALIGN_TOLERANCE_SEC]
            before_keys = [k for k in keyframes if k < end_r - _KEYFRAME_ALIGN_TOLERANCE_SEC]
            if not after_keys or not before_keys:
                return False
            k_in = after_keys[0]
            k_out = before_keys[-1]
            if k_in >= k_out or (k_out - k_in) < _MIN_MID_KEYFRAME_SPAN_SEC:
                _log.info(
                    "smart render skip: middle keyframe span %.3fs < %.1fs",
                    max(0.0, k_out - k_in), _MIN_MID_KEYFRAME_SPAN_SEC,
                )
                return False

            fps = src_info.fps if src_info.fps and src_info.fps > 0 else 30.0
            frame_dur = 1.0 / fps
            venc_args, aenc_args = self._smart_render_head_tail_profile(
                codec_name, src_info.pix_fmt, src_info.fps,
            )
            ar_args: list[str] = []
            if src_info.audio_sample_rate > 0:
                ar_args = ["-ar", str(src_info.audio_sample_rate)]

            head_path = os.path.join(tmp_dir, "head.mp4")
            mid_path = os.path.join(tmp_dir, "mid.mp4")
            tail_path = os.path.join(tmp_dir, "tail.mp4")
            concat_out = os.path.join(tmp_dir, "concat.mp4")
            list_path = os.path.join(tmp_dir, "concat_list.txt")

            # 1) Head segment [start_sec, K_in)：只重编这一小段 GOP。
            head_dur = round(k_in - start_r, 3)
            if head_dur >= 0.02:
                head_cmd = [
                    self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output",
                    "-accurate_seek", "-ss", f"{start_r:.3f}", "-i", video_path, "-t", f"{head_dur:.3f}",
                    "-map", "0:v:0",
                ]
                if src_info.has_audio:
                    head_cmd += ["-map", "0:a:0?"]
                head_cmd += venc_args + aenc_args
                if src_info.has_audio:
                    head_cmd += ar_args
                head_cmd += ["-movflags", "+faststart", head_path]
                rc, err = self._run_export_process(
                    head_cmd, timeout_sec=watchdog_timeout, on_process=on_process,
                )
                if rc != 0 or not os.path.isfile(head_path) or os.path.getsize(head_path) <= 0:
                    raise RuntimeError(f"head segment failed (rc={rc}): {err[-200:]}")

            # 2) Middle segment [K_in, K_out)：流拷贝 + timescale 90000，排除重复的 K_out 帧。
            #    减去少量帧余量防止 B 帧重排把 K_out 及其后向参考帧带入；随后探测确认 K_out 不在内。
            expected_mid_frames = max(1, int(round((k_out - k_in) * fps)))
            mid_span_verified: float | None = None
            tail_src_start = k_out
            for margin_mult in (2.2, 1.5, 3.2, 4.2):
                mid_t = round((k_out - k_in) - margin_mult * frame_dur, 6)
                if mid_t <= 0.1:
                    continue
                mid_cmd = [
                    self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output",
                    "-ss", f"{k_in:.3f}", "-i", video_path, "-t", f"{mid_t:.6f}",
                    "-map", "0:v:0",
                ]
                if src_info.has_audio:
                    mid_cmd += ["-map", "0:a:0?"]
                mid_cmd += ["-c:v", "copy"]
                if src_info.has_audio:
                    mid_cmd += aenc_args + ar_args
                mid_cmd += ["-video_track_timescale", _VIDEO_TIMESCALE, mid_path]
                rc, err = self._run_export_process(
                    mid_cmd, timeout_sec=watchdog_timeout, on_process=on_process,
                )
                if rc != 0 or not os.path.isfile(mid_path) or os.path.getsize(mid_path) <= 0:
                    continue

                # 用解码帧 PTS 确认最后帧在源轴的位置，确保未包含 K_out 且无大洞。
                probe_frames = run_hidden(
                    [
                        self.ffprobe, "-v", "error", "-select_streams", "v:0",
                        "-show_frames", "-show_entries", "frame=pts_time", "-of", "csv=p=0", mid_path,
                    ],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=20, spawn_category="export_probe",
                )
                if probe_frames.returncode != 0:
                    continue
                fpts: list[float] = []
                for ln in (probe_frames.stdout or "").splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        fpts.append(float(ln.split(",")[0]))
                    except ValueError:
                        continue
                if not fpts:
                    continue
                fpts.sort()
                f0 = fpts[0]
                rel_last = fpts[-1] - f0
                # 末帧源时刻（相对 K_in 偏移）必须严格小于 (K_out - K_in)，即 mid 不含 K_out 帧；
                # 下一段从末帧后一帧 tail_src_start 开始精确重编（可恰好等于 K_out，无重叠无缺口）。
                if rel_last >= (k_out - k_in) - 1e-3:
                    continue
                next_src_time = round(k_in + rel_last + frame_dur, 6)
                missing_frames = expected_mid_frames - len(fpts)
                if missing_frames < -1 or missing_frames > max(6, int(round(fps * 0.25))):
                    continue
                mid_span_verified = max(0.05, round(rel_last + frame_dur, 6))
                tail_src_start = next_src_time
                break

            if mid_span_verified is None:
                raise RuntimeError("could not cut clean middle keyframe span without K_out duplication")

            # 3) Tail segment [tail_src_start, end_sec]：与源匹配的短重编。
            tail_dur = max(0.02, round(end_r - tail_src_start, 6))
            tail_cmd = [
                self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output",
                "-accurate_seek", "-ss", f"{tail_src_start:.6f}", "-i", video_path, "-t", f"{tail_dur:.6f}",
                "-map", "0:v:0",
            ]
            if src_info.has_audio:
                tail_cmd += ["-map", "0:a:0?"]
            tail_cmd += venc_args + aenc_args
            if src_info.has_audio:
                tail_cmd += ar_args
            tail_cmd += ["-movflags", "+faststart", tail_path]
            rc, err = self._run_export_process(
                tail_cmd, timeout_sec=watchdog_timeout, on_process=on_process,
            )
            if rc != 0 or not os.path.isfile(tail_path) or os.path.getsize(tail_path) <= 0:
                raise RuntimeError(f"tail segment failed (rc={rc}): {err[-200:]}")

            # 4) Concat demuxer 无损拼接（-c copy -movflags +faststart）。
            parts = [p for p in (head_path if os.path.isfile(head_path) else None, mid_path, tail_path) if p]
            with open(list_path, "w", encoding="utf-8") as fh:
                for p in parts:
                    fh.write(_concat_file_line(p))
            concat_cmd = [
                self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output",
                "-f", "concat", "-safe", "0", "-i", list_path,
                "-c", "copy", "-video_track_timescale", _VIDEO_TIMESCALE,
                "-movflags", "+faststart", concat_out,
            ]
            rc, err = self._run_export_process(
                concat_cmd, timeout_sec=watchdog_timeout, on_process=on_process,
            )
            if rc != 0:
                raise RuntimeError(f"concat failed (rc={rc}): {err[-200:]}")

            # 5) 验证产物并原子移交给外层 rename。
            self._verify_smart_output(concat_out, dur_r)
            os.replace(concat_out, tmp_output_path)
            _log.info(
                "smart render Case B succeeded: k_in=%.3f k_out=%.3f tail_src=%.3f expected_dur=%.3f",
                k_in, k_out, tail_src_start, dur_r,
            )
            return True
        except Exception as exc:
            _log.info("smart render unavailable, fallback to full re-encode: %s", exc)
            _cleanup_tmp(tmp_output_path)
            return False
        finally:
            if tmp_dir and os.path.isdir(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def _optimize_profile_filters(self, profile: ExportProfile, video_path: str) -> ExportProfile:
        """根据源视频参数优化 profile，移除不必要的 scale/fps 滤镜。

        当 profile 的目标分辨率/帧率与源视频相同时，移除 scale/fps 滤镜，
        避免无意义的解码→滤镜→编码处理，从而降低画质损失。

        「B站横屏」保留目标以内且宽高比相同的原始尺寸，其余使用等比缩小与补边。

        vertical_crop 滤镜永远不会被移除（它改变了画面构图）。
        """
        if not profile.resolution and not profile.fps:
            return profile  # 无滤镜需要优化

        src_res, src_fps = self._probe_source_video(video_path)
        if src_res is None and src_fps is None:
            return profile  # 探测失败，保守返回原始 profile

        new_resolution = profile.resolution
        new_fps = profile.fps
        resolution_mode = getattr(profile, "resolution_mode", "exact")

        # 检查分辨率是否匹配 / 是否触发「上界语义，绝不放大」
        if profile.resolution and src_res:
            # profile.resolution 格式为 "1920x1080"
            try:
                target_w_raw, target_h_raw = profile.resolution.split("x", 1)
                target_w, target_h = int(target_w_raw), int(target_h_raw)
            except (ValueError, IndexError):
                target_w = target_h = 0
            if target_w and target_h:
                src_w, src_h = int(src_res[0]), int(src_res[1])
                if resolution_mode == "max":
                    if src_w <= target_w and src_h <= target_h and src_w * target_h == src_h * target_w:
                        _log.debug(
                            "resolution_mode=max: 源 %dx%d 不大于目标 %dx%d，移除 scale（绝不放大）",
                            src_w, src_h, target_w, target_h,
                        )
                        new_resolution = ""
                elif src_w == target_w and src_h == target_h:
                    _log.debug(
                        "源视频分辨率 %dx%d 与 profile 一致，跳过 scale 滤镜",
                        src_w, src_h,
                    )
                    new_resolution = ""

        # 检查帧率是否匹配（允许容差）
        if profile.fps and profile.fps > 0 and src_fps is not None and abs(profile.fps - src_fps) < _FPS_TOLERANCE:
            _log.debug(
                "源视频帧率 %.2f 与 profile fps=%.1f 一致，跳过 fps 滤镜",
                src_fps, profile.fps,
            )
            new_fps = 0.0

        # 如果没有变化，返回原 profile
        if new_resolution == profile.resolution and new_fps == profile.fps:
            return profile

        # 返回优化后的 profile（vertical_crop 保持不变）
        return ExportProfile(
            crf=profile.crf, codec=profile.codec, preset=profile.preset,
            audio_bitrate=profile.audio_bitrate,
            vertical_crop=profile.vertical_crop,
            rate_mode=profile.rate_mode, video_bitrate=profile.video_bitrate,
            resolution=new_resolution, fps=new_fps,
            generate_thumbnail=getattr(profile, 'generate_thumbnail', False),
            resolution_mode=resolution_mode,
        )

    @classmethod
    def _get_thumbnail_executor(cls) -> ThreadPoolExecutor:
        """获取（或惰性创建）缩略图生成专用线程池。"""
        if cls._thumbnail_executor is None:
            with cls._thumbnail_lock:
                if cls._thumbnail_executor is None:
                    cls._thumbnail_executor = ThreadPoolExecutor(
                        max_workers=4, thread_name_prefix="lsc-thumb"
                    )
        return cls._thumbnail_executor

    def __init__(self, config: LscConfig):
        self.config = config
        self.export_cfg = config.profile.export
        self.ffmpeg = config.ffmpeg_path
        self.ffprobe = config.ffprobe_path

    def export_clip(self, video_path: str, start_sec: float, end_sec: float,
                    output_dir: str, *,
                    title: str = "",
                    clip_index: int = 0,
                    vertical_crop: bool = False,
                    codec: str = "",
                    profile: ExportProfile | None = None,
                    progress_callback: Callable[..., Any] | None = None,
                    on_process: Callable[[subprocess.Popen], None] | None = None) -> ExportResult:
        """从视频中导出单个片段（竖屏为 letterbox 等比缩放+黑边，非中心裁剪）。"""
        if not os.path.isfile(video_path):
            _log.debug("录制文件不存在: %s", video_path)
            return ExportResult(False, "", clip_index, title or f"clip_{clip_index}",
                                error=f"录制文件不存在 / video not found: {os.path.basename(video_path)}")

        os.makedirs(output_dir, exist_ok=True)

        # RISK-021: 统一毫秒舍入后再求差，杜绝 start/end 独立 .3f 格式化漂移。
        start_r = round(float(start_sec), 3)
        end_r = round(float(end_sec), 3)
        duration = max(0.001, round(end_r - start_r, 3))
        if duration < 1:
            return ExportResult(False, "", clip_index, title or f"clip_{clip_index}",
                                error=f"片段过短 / clip too short: {end_sec - start_sec:.1f}s（至少需要 1 秒）")

        # Build output filename with path traversal protection
        raw_title = title or f"highlight_{clip_index}"
        safe_title = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', '_', raw_title)
        safe_title = safe_title.replace('..', '__').strip('. ')
        reserved = {'CON','PRN','AUX','NUL','COM1','COM2','COM3','COM4','COM5','COM6','COM7','COM8','COM9',
                    'LPT1','LPT2','LPT3','LPT4','LPT5','LPT6','LPT7','LPT8','LPT9'}
        stem = safe_title.rsplit('.',1)[0].upper() if '.' in safe_title else safe_title.upper()
        if stem in reserved:
            safe_title = f'_{safe_title}'
        if not safe_title:
            safe_title = f"highlight_{clip_index}"
        output_path = os.path.join(output_dir, f"{safe_title}.mp4")
        real_out = os.path.realpath(output_path)
        real_dir = os.path.realpath(output_dir)
        if not real_out.startswith(real_dir + os.sep):
            _log.error("Path traversal detected: title=%r resolved outside output_dir", title)
            return ExportResult(False, "", clip_index, safe_title,
                                error="无效的片段标题（包含非法路径字符）")

        if profile is None:
            profile = self.export_cfg
            if codec:
                profile = replace(profile, codec=codec, codec_reason="", vertical_crop=vertical_crop or profile.vertical_crop)
            elif vertical_crop:
                profile = replace(profile, vertical_crop=True)

        actual_codec, codec_reason = resolve_encoder(profile.codec)
        if actual_codec != profile.codec:
            profile = replace(profile, codec=actual_codec, codec_reason=codec_reason)

        profile = self._optimize_profile_filters(profile, video_path)

        filter_args = profile.ffmpeg_filter_args()
        effective_profile = profile
        can_smart_render = bool(
            profile.is_copy
            and start_r > 0
            and not profile.vertical_crop
            and not filter_args
            and not profile.resolution
            and not (profile.fps and profile.fps > 0)
        )

        needs_reencode = bool(profile.is_copy and filter_args)
        if profile.is_copy and start_r > 0 and not can_smart_render:
            needs_reencode = True
            _log.info(
                "copy mode with non-zero start (%.3fs) and filters/unsupported layout "
                "falls back to HW/soft reencode for precise cut",
                start_r,
            )
        smart_fallback_profile: ExportProfile | None = None
        if can_smart_render:
            # Smart Rendering 失败后的全段重编码 profile（保持原配置的 scale/fps 为空）
            fallback_codec = preferred_hw_video_codec()
            smart_fallback_profile = ExportProfile(
                crf=profile.crf, codec=fallback_codec,
                preset="faster" if fallback_codec.endswith("_nvenc") else "medium",
                audio_bitrate=profile.audio_bitrate, vertical_crop=profile.vertical_crop,
                rate_mode=profile.rate_mode, video_bitrate=profile.video_bitrate,
                resolution=profile.resolution, fps=profile.fps,
                resolution_mode=profile.resolution_mode,
                generate_thumbnail=profile.generate_thumbnail,
            )
        if needs_reencode:
            fallback_codec = preferred_hw_video_codec()
            export_preset = "faster" if fallback_codec.endswith("_nvenc") else "medium"
            effective_profile = ExportProfile(
                crf=profile.crf, codec=fallback_codec, preset=export_preset,
                audio_bitrate=profile.audio_bitrate, vertical_crop=profile.vertical_crop,
                rate_mode=profile.rate_mode, video_bitrate=profile.video_bitrate,
                resolution=profile.resolution, fps=profile.fps,
                resolution_mode=profile.resolution_mode,
                generate_thumbnail=profile.generate_thumbnail,
            )
            filter_args = effective_profile.ffmpeg_filter_args()
            _log.info("export reencode fallback codec=%s", fallback_codec)

        src_info = self._probe_source_info(video_path)
        src_w = src_info.width or None
        src_h = src_info.height or None
        codec_name = src_info.codec_name or self._probe_codec_name(video_path)
        source_pix_fmt = src_info.pix_fmt or self._probe_source_pix_fmt(video_path)

        def _hwaccel_for(prof: ExportProfile) -> list[str]:
            if prof.codec == "copy":
                return []
            return input_hwaccel_args(
                codec_name=codec_name,
                prefer_cuvid=True,
                output_format_cuda=False,
                pix_fmt=source_pix_fmt,
                ffmpeg_path=self.ffmpeg,
            )

        # 有滤镜时优先 GPU 滤镜；Full-CUDA 9:16 在支持 scale_cuda+pad_cuda 时走零拷贝 GPU 链。
        use_full_cuda_vertical = False
        use_gpu_filters = (
            effective_profile.resolution_mode != "max"
            and prefer_gpu_filters(self.ffmpeg)
            and bool(filter_args)
            and effective_profile.is_hardware
        )
        hwaccel: list[str] = []
        if use_gpu_filters:
            hwaccel = input_hwaccel_args(
                codec_name=codec_name,
                prefer_cuvid=True,
                pix_fmt=source_pix_fmt,
                ffmpeg_path=self.ffmpeg,
            )
            if (
                effective_profile.vertical_crop
                and effective_profile.codec in ("h264_nvenc", "hevc_nvenc")
                and "-hwaccel_output_format" in hwaccel
                and "cuda" in hwaccel
                and not (effective_profile.fps and effective_profile.fps > 0)
                and probe_cuda_vertical_filters(self.ffmpeg)
            ):
                use_full_cuda_vertical = True
                filter_args = build_cuda_vertical_vf()

            if not use_full_cuda_vertical:
                filter_args = build_cuda_vf(
                    vertical_crop=effective_profile.vertical_crop,
                    resolution=effective_profile.resolution,
                    fps=effective_profile.fps,
                )
            if effective_profile.codec.endswith("_nvenc") and effective_profile.preset in (
                "medium", "slow", "slower", "veryslow",
            ):
                effective_profile = ExportProfile(
                    crf=effective_profile.crf, codec=effective_profile.codec, preset="faster",
                    audio_bitrate=effective_profile.audio_bitrate,
                    vertical_crop=effective_profile.vertical_crop,
                    rate_mode=effective_profile.rate_mode,
                    video_bitrate=effective_profile.video_bitrate,
                    resolution=effective_profile.resolution, fps=effective_profile.fps,
                    generate_thumbnail=getattr(effective_profile, "generate_thumbnail", False),
                    resolution_mode=effective_profile.resolution_mode,
                )
        elif effective_profile.codec != "copy":
            hwaccel = _hwaccel_for(effective_profile)

        def _assemble_cmd(hw: list[str], vf: list[str], prof: ExportProfile) -> list[str]:
            out = [self.ffmpeg, "-y", "-loglevel", "warning", "-abort_on", "empty_output", *hw]
            out += ["-accurate_seek", "-ss", f"{start_r:.3f}", "-i", video_path, "-t", f"{duration:.3f}"]
            out += prof.ffmpeg_video_args()
            if prof.is_copy:
                out += prof.ffmpeg_audio_args()
            else:
                out += ["-c:a", "aac", "-b:a", "128k"]
            out += vf
            out += ["-movflags", "+faststart"]
            return out

        base, ext = os.path.splitext(output_path)
        tmp_output_path = f"{base}.{uuid4().hex[:8]}_tmp{ext}"

        hw_enc = bool(getattr(effective_profile, "is_hardware", True))
        watchdog_timeout = compute_export_watchdog_timeout(src_w, src_h, hw_enc)

        try:
            env, creation_flags, cwd = prepare_launch(self.ffmpeg)
            smart_done = False
            if can_smart_render:
                smart_done = self._export_smart_render(
                    video_path=video_path,
                    start_sec=start_r,
                    end_sec=end_r,
                    duration=duration,
                    profile=profile,
                    tmp_output_path=tmp_output_path,
                    src_info=src_info,
                    watchdog_timeout=watchdog_timeout,
                    on_process=on_process,
                )

            run_profile = effective_profile
            run_hwaccel = hwaccel
            run_filter_args = filter_args
            if not smart_done and smart_fallback_profile is not None:
                # Smart Rendering 失败 → 全段重编码回退（NVENC/libx264）
                run_profile = smart_fallback_profile
                run_hwaccel = _hwaccel_for(run_profile)
                run_filter_args = run_profile.ffmpeg_filter_args()

            if not smart_done:
                cmd = _assemble_cmd(run_hwaccel, run_filter_args, run_profile)
                _log.info(
                    "export ffmpeg: codec=%s hwaccel=%s filters=%s start=%.3f dur=%.3f",
                    run_profile.codec,
                    " ".join(run_hwaccel) if run_hwaccel else "none",
                    run_filter_args[1] if run_filter_args else "none",
                    start_r,
                    duration,
                )
                track_process = progress_callback is not None or on_process is not None
                if track_process:
                    cmd += ["-progress", "pipe:1", "-nostats"]
                cmd.append(tmp_output_path)

                if track_process:
                    ok, error_tail = self._run_tracked_export(
                        cmd=cmd,
                        tmp_output_path=tmp_output_path,
                        start_r=start_r,
                        duration=duration,
                        env=env,
                        creation_flags=creation_flags,
                        cwd=cwd,
                        watchdog_timeout=watchdog_timeout,
                        use_gpu_filters=use_gpu_filters or use_full_cuda_vertical,
                        effective_profile=run_profile,
                        video_path=video_path,
                        progress_callback=progress_callback,
                        on_process=on_process,
                    )
                    if not ok:
                        return ExportResult(False, output_path, clip_index, safe_title, error=error_tail)
                else:
                    try:
                        rc, stderr_text = self._run_export_process(
                            cmd,
                            timeout_sec=watchdog_timeout,
                            env=env,
                            creation_flags=creation_flags,
                            cwd=cwd,
                            on_process=on_process,
                        )
                    except subprocess.TimeoutExpired:
                        _cleanup_tmp(tmp_output_path)
                        return ExportResult(
                            False, output_path, clip_index, safe_title,
                            error=f"导出超时 timed out（FFmpeg 运行超过 {watchdog_timeout} 秒无响应）",
                        )
                    if rc != 0 or not os.path.isfile(tmp_output_path):
                        _cleanup_tmp(tmp_output_path)
                        if use_gpu_filters or use_full_cuda_vertical:
                            _log.warning(
                                "GPU 导出失败，回退 CPU 滤镜: %s",
                                (stderr_text or "")[-200:],
                            )
                            if not self._export_cpu_fallback(
                                video_path=video_path,
                                start_sec=start_r,
                                duration=duration,
                                effective_profile=run_profile,
                                tmp_output_path=tmp_output_path,
                                env=env,
                                creation_flags=creation_flags,
                                cwd=cwd,
                                progress_callback=None,
                                on_process=on_process,
                            ):
                                return ExportResult(
                                    False, output_path, clip_index, safe_title,
                                    error=(stderr_text or "")[-500:] or "FFmpeg 导出失败（GPU/CPU 均失败）",
                                )
                        else:
                            return ExportResult(
                                False, output_path, clip_index, safe_title,
                                error=stderr_text[-500:] or "FFmpeg 导出失败（无详细错误信息）",
                            )
        except Exception as e:
            _cleanup_tmp(tmp_output_path)
            return ExportResult(False, output_path, clip_index, safe_title,
                                error=str(e))

        # Reserve the final name after encoding, so concurrent same-title clips cannot overwrite one another.
        reserved_path: str | None = None
        try:
            for suffix in range(10_000):
                candidate = output_path if suffix == 0 else f"{output_path[:-4]}_{suffix}.mp4"
                try:
                    fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                except FileExistsError:
                    continue
                reserved_path = candidate
                os.close(fd)
                break
            if reserved_path is None:
                raise OSError("No available export filename")
            os.replace(tmp_output_path, reserved_path)
        except OSError as exc:
            _cleanup_tmp(tmp_output_path)
            if reserved_path is not None:
                _cleanup_tmp(reserved_path)
            return ExportResult(False, output_path, clip_index, safe_title,
                                error=f"Failed to finalize output: {exc}")
        output_path = reserved_path

        if not os.path.isfile(output_path):
            return ExportResult(False, output_path, clip_index, safe_title,
                                error="Output file not created")

        try:
            file_size_mb = os.path.getsize(output_path) / (1024 * 1024)
        except OSError as exc:
            _cleanup_tmp(tmp_output_path)
            return ExportResult(False, output_path, clip_index, safe_title,
                                error=f"Output file vanished: {exc}")

        actual_duration = duration
        thumbnail_path = ""
        if profile and profile.generate_thumbnail:
            thumb_future = None
            try:
                midpoint = (start_r + end_r) / 2
                thumb_future = self._get_thumbnail_executor().submit(
                    self._generate_thumbnail, video_path, midpoint, output_dir, safe_title
                )
            except Exception as exc:
                _log.warning("Failed to submit thumbnail job for %s: %s", output_path, exc)

            if thumb_future is not None:
                try:
                    thumbnail_path = thumb_future.result(timeout=10.0)
                except Exception as exc:
                    _log.warning("Thumbnail generation failed/timeout for %s: %s", output_path, exc)
        if progress_callback is not None:
            try:
                progress_callback(100.0, duration, duration)
            except Exception as exc:
                _log.warning("导出最终进度回调异常: %s", exc)

        _log.info(
            "export completed: output=%s duration=%.2fs size=%.2fMB",
            output_path,
            actual_duration,
            file_size_mb,
        )

        return ExportResult(
            success=True,
            output_path=output_path,
            clip_index=clip_index,
            title=safe_title,
            duration=actual_duration or duration,
            file_size_mb=round(file_size_mb, 2),
            thumbnail_path=thumbnail_path,
        )

    def _run_tracked_export(
        self,
        *,
        cmd: list[str],
        tmp_output_path: str,
        start_r: float,
        duration: float,
        env: dict[str, str],
        creation_flags: int,
        cwd: str | None,
        watchdog_timeout: int,
        use_gpu_filters: bool,
        effective_profile: ExportProfile,
        video_path: str,
        progress_callback: Callable[..., Any] | None,
        on_process: Callable[[subprocess.Popen], None] | None,
    ) -> tuple[bool, str]:
        """带进度管道、watchdog 线程与取消回调的导出执行，返回 (ok, error)。"""
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
            "cwd": cwd,
        }
        if creation_flags:
            popen_kwargs["creationflags"] = creation_flags

        proc: subprocess.Popen | None = None
        try:
            with spawn_slot("export", timeout_sec=10.0, fail_open=True):
                proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[call-overload]
            note_child(proc, category="export")
            set_stream_nonblocking(proc.stderr)
            if on_process is not None:
                try:
                    on_process(proc)
                except Exception as exc:
                    _log.warning("导出 on_process 回调异常: %s", exc)

            state: dict[str, int] = {}
            last_reported_percent = -1.0
            last_reported_time = 0.0
            stderr_tail: deque[str] = deque(maxlen=20)
            timed_out_flag = [False]

            def _stderr_reader() -> None:
                try:
                    if proc is not None and proc.stderr is not None:
                        for line in proc.stderr:
                            stderr_tail.append(line.rstrip())
                except Exception as exc:
                    _log.warning("导出 stderr 读取异常: %s", exc)

            def _watchdog() -> None:
                try:
                    if proc is not None:
                        proc.wait(timeout=watchdog_timeout)
                except subprocess.TimeoutExpired:
                    timed_out_flag[0] = True
                    try:
                        if proc is not None:
                            kill_process_tree(proc)
                            proc.wait(timeout=5)
                    except Exception as exc:
                        _log.warning("Failed to kill FFmpeg export process: %s", exc)

            stderr_thread = Thread(target=_stderr_reader, daemon=True)
            stderr_thread.start()
            watchdog_thread = Thread(target=_watchdog, daemon=True)
            watchdog_thread.start()

            try:
                if proc.stdout is None:
                    return False, "FFmpeg 进程管道初始化失败（内部错误）"
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    parse_ffmpeg_progress_line(line, state)
                    if "out_time_us" in state:
                        elapsed_sec = state["out_time_us"] / 1_000_000.0
                        percent = min(100.0, (elapsed_sec / duration) * 100.0) if duration > 0 else 0.0
                        now = time.time()
                        if percent - last_reported_percent >= 1.0 or now - last_reported_time >= 0.2:
                            last_reported_percent = percent
                            last_reported_time = now
                            try:
                                if progress_callback is not None:
                                    progress_callback(percent, elapsed_sec, duration)
                            except Exception as exc:
                                _log.warning("导出进度回调异常: %s", exc)
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc)
                timed_out_flag[0] = True

            stderr_thread.join(timeout=2)
            watchdog_thread.join(timeout=2)

            if timed_out_flag[0]:
                _cleanup_tmp(tmp_output_path)
                return False, f"导出超时（FFmpeg 运行超过 {watchdog_timeout} 秒无响应）"
            if proc.returncode != 0 or not os.path.isfile(tmp_output_path):
                error_tail = "\n".join(stderr_tail)
                _cleanup_tmp(tmp_output_path)
                if use_gpu_filters:
                    _log.warning("GPU 导出失败，回退 CPU 滤镜: %s", error_tail[-200:])
                    if self._export_cpu_fallback(
                        video_path=video_path,
                        start_sec=round(start_r, 3),
                        duration=duration,
                        effective_profile=effective_profile,
                        tmp_output_path=tmp_output_path,
                        env=env,
                        creation_flags=creation_flags,
                        cwd=cwd,
                        progress_callback=progress_callback,
                        on_process=on_process,
                    ):
                        return True, ""
                    return False, error_tail[-500:] or "FFmpeg 导出失败（GPU/CPU 均失败）"
                return False, error_tail[-500:] or "FFmpeg 导出失败（无详细错误信息）"
            return True, ""
        finally:
            if proc is not None:
                forget_child(proc)

    def export_all(self, video_path: str, highlights: list, output_dir: str, *,
                   vertical_crop: bool = False) -> Generator[ExportResult, None, None]:
        """批量导出所有高光片段，以生成器逐个产出 :class:`ExportResult`。"""
        os.makedirs(output_dir, exist_ok=True)

        total = len(highlights)
        for i, hl in enumerate(highlights):
            start = hl.get("start_sec", hl.get("start", 0))
            end = hl.get("end_sec", hl.get("end", 0))
            score = hl.get("score", 0)
            desc = hl.get("description", f"highlight_{i+1}")
            round_num = hl.get("round_number", 0)

            title_parts = []
            if round_num:
                title_parts.append(f"R{round_num}")
            title_parts.append(f"score_{score:.2f}")
            title = f"{'_'.join(title_parts)}_{desc}" if title_parts else desc

            _log.info("[%d/%d] Exporting %.1fs-%.1fs (score=%.2f)...",
                      i + 1, total, start, end, score)

            result = self.export_clip(
                video_path, start, end, output_dir,
                title=title, clip_index=i+1,
                vertical_crop=vertical_crop,
            )

            if result.success:
                _log.info("    OK: %s (%.1fMB)", result.output_path, result.file_size_mb)
            else:
                _log.error("    FAIL: %s", result.error)

            yield result

    @staticmethod
    def save_export_manifest(video_path: str, output_dir: str,
                             results: list[ExportResult]) -> str:
        """Persist a manifest JSON describing the exported clips."""
        manifest = {
            "source": video_path,
            "total_clips": len(results),
            "successful": sum(1 for r in results if r.success),
            "failed": sum(1 for r in results if not r.success),
            "clips": [
                {
                    "index": r.clip_index,
                    "title": r.title,
                    "output": r.output_path,
                    "duration": r.duration,
                    "size_mb": r.file_size_mb,
                    "thumbnail": r.thumbnail_path,
                    "success": r.success,
                }
                for r in results
            ]
        }

        manifest_path = os.path.join(output_dir, "export_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        return manifest_path

    def _generate_thumbnail(self, video_path: str, time_sec: float,
                            output_dir: str, name: str) -> str:
        """在指定时间点生成缩略图（走中央派生预算 + 存活记账）。"""
        thumb_path = os.path.join(output_dir, f"{name}_thumb.jpg")

        cmd = [
            self.ffmpeg, "-y", "-loglevel", "quiet",
            "-ss", f"{time_sec:.3f}", "-i", video_path,
            "-vframes", "1",
            "-q:v", "3",
            thumb_path
        ]

        env, creation_flags, cwd = prepare_launch(self.ffmpeg)
        proc: subprocess.Popen | None = None
        try:
            with spawn_slot("export", timeout_sec=10.0, fail_open=True):
                proc = subprocess.Popen(  # type: ignore[call-overload]
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                    cwd=cwd,
                    **({"creationflags": creation_flags} if creation_flags else {}),
                )
            note_child(proc, category="export")
            try:
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc)
                try:
                    proc.communicate(timeout=5)
                except Exception as exc:
                    _log.debug("thumbnail cleanup after timeout failed: %s", exc)
                return ""
            if proc.returncode == 0 and os.path.isfile(thumb_path):
                return thumb_path
        except Exception as exc:
            _log.debug("thumbnail generation failed: %s", exc)
        finally:
            if proc is not None:
                forget_child(proc)
        return ""

    def _get_duration(self, filepath: str) -> float:
        return self._probe_source_info(filepath).duration
