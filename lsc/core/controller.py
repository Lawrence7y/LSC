"""Headless recording controller for RoomOrchestrator.

Provides pure core recording and export state without any lsc.gui / PySide6 / Qt dependencies.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from lsc.config import ExportProfile
from lsc.exporter.service import ClipExportService, DoneCallback, ProgressCallback
from lsc.recorder.capture import StreamCapture
from lsc.utils.encoder_caps import normalize_codec, resolve_encoder
from lsc.utils.gpu_ffmpeg import nvenc_available

_log = logging.getLogger(__name__)


def _is_copy_encoder(encoder: str | None) -> bool:
    """`encoder` 是不是直拷（`copy` / UI 展示名 `Copy`）。

    走 `encoder_caps.normalize_codec` 而不是自己 `== "copy"`：全仓的编码器
    别名归一化只有那一份表（BUG-04/05 收口点），这里另写一份就会再次分裂。
    """
    return normalize_codec(encoder) == "copy"


class HeadlessRecordingController:
    """无头录制控制器。

    作为核心编排层与录制捕获/导出服务之间的桥梁，彻底解除对 `lsc.gui`
    和 Qt 事件循环的依赖。
    """

    def __init__(self) -> None:
        self.stream_url: str = ""
        self.input_args: list[str] | None = None
        self.video_path: str = ""
        # 录制镜像路径（本地回看数据源）；无镜像时为空串。
        self.dvr_output_path: str = ""
        self.record_manifest_path: str = ""
        self.is_recording: bool = False
        self.recording_start_mono: float = 0.0
        self._last_export_error: str = ""
        self.exporter_init_error: str = ""
        self._capture: StreamCapture | None = None
        self._export_service = ClipExportService()

    @property
    def is_exporting(self) -> bool:
        return self._export_service.is_exporting

    def init_capture(self) -> None:
        """初始化录制捕获组件。"""
        if self._capture is None:
            try:
                from lsc.config import load_config
                cfg = load_config()
                self._capture = StreamCapture(cfg)
            except Exception as exc:
                _log.debug("StreamCapture init deferred/failed: %s", exc)

    def init_exporter(self) -> None:
        """预初始化底层导出器。"""
        self._export_service.warm_up()
        self.exporter_init_error = self._export_service.init_error

    def is_nvenc_available(self) -> bool:
        """检测系统 NVENC 硬件加速是否可用。"""
        try:
            return nvenc_available()
        except Exception:
            return False

    def start_recording_with_crf(
        self,
        stream_url: str,
        output_dir: str,
        encoder: str,
        crf: int,
        param_mode: str = "crf",
        bitrate: str = "",
        bitrate_unit: str = "kbps",
        input_args: list[str] | None = None,
        resolution: str = "",
        framerate: str = "",
        audio_bitrate: str = "",
    ) -> tuple[bool, str, str, str]:
        """启动录制（单文件模式回退）。

        ⚠️ **2026-09-11 修复：这条回退路径此前是死的。** 原实现调用
        ``self._capture.start_with_crf(...)``，而 ``lsc/recorder/capture.py`` 的
        ``StreamCapture`` **从来没有这个方法**（``git log -S "def start_with_crf"
        -- lsc/recorder/capture.py`` 为空）→ 一旦走到这里就
        ``AttributeError: 'StreamCapture' object has no attribute 'start_with_crf'``。
        实测现场：无预览/shared-ingest 的环境（headless 起后端）会回退到这条路径 →
        录制报错，持续分析随即被拒（"主直播间尚未开始录制"）。
        真实入口是 ``StreamCapture.start(url, output_path, *, codec, input_args,
        extra_args)``；CRF/码率等编码参数走 ``codec="custom"`` + ``extra_args`` 传下去。
        产物仍按 ``*_录制中.mp4`` 命名，与收尾定稿、剪映草稿守卫的命名契约一致。
        """
        self.init_capture()
        if self._capture is None:
            return False, "", "", "Capture component unavailable"

        self.stream_url = stream_url
        self.input_args = input_args
        self.dvr_output_path = ""
        from lsc.core.recording_layout import recording_in_progress_path

        output_path = recording_in_progress_path(output_dir, datetime.now())
        # 编码器解析收口到 encoder_caps（PR-2.3 / BUG-06）：
        # 这条回退路径此前把 UI 传来的字符串**原样**拼进 `-c:v`，于是
        # ① 选中但本机不可用的 h264_qsv/h264_amf 会直接让 FFmpeg 报错退出；
        # ② 展示名（"H.264 CPU"/"Copy"）会被当成编码器 id 传给 FFmpeg；
        # ③ 显示与实际用的编码器可以是两个东西。现在统一拿 (actual, reason)。
        actual_encoder, encoding_reason = resolve_encoder(encoder)
        extra_args = self._build_encoder_args(
            actual_encoder, crf, param_mode, bitrate, bitrate_unit,
            resolution, framerate, audio_bitrate,
        )
        _log.info(
            "[录制] 回退路径启动: requested=%s actual=%s%s mode=%s crf=%s %s%s "
            "resolution=%s fps=%s → %s",
            encoder, actual_encoder,
            f"（{encoding_reason}）" if encoding_reason else "",
            param_mode, crf, bitrate, bitrate_unit, resolution, framerate, output_path,
        )
        try:
            ok = bool(self._capture.start(
                stream_url, output_path, codec="custom",
                input_args=input_args, extra_args=extra_args,
            ))
        except Exception as exc:  # noqa: BLE001 - 回退路径必须把失败转成返回值，不能抛穿
            _log.error("[录制] 回退路径启动异常: %s", exc)
            return False, "", "", f"start failed: {exc}"
        if ok:
            self.is_recording = True
            self.video_path = output_path
            self.dvr_output_path = str(getattr(self._capture, "dvr_output_path", "") or "")
            self.recording_start_mono = time.monotonic()
            # 返回 **actual**（不是 requested）：调用方（orchestrator）把它记进
            # room.encoding_active / UI 的「实际将使用」，这条链路必须与实际
            # 写进 `-c:v` 的值同源，否则又回到"显示与实际脱钩"。
            return True, output_path, actual_encoder, ""
        err = (self._capture.last_error or self._capture.stderr_tail or "capture start failed").strip()
        return False, "", "", err

    @staticmethod
    def _normalize_video_bitrate(bitrate: str, bitrate_unit: str) -> str:
        """把 UI 的码率+单位翻译成 FFmpeg 的 `-b:v` 值（与 orchestrator._build_recording_profile 同口径）。

        ``kbps`` → ``8000k``，``Mbps`` → ``8M``；已带 k/K/M/m 后缀时原样保留。
        禁止再拼出 ``8000M``/``8000kbps`` 这类错误单位。
        """
        raw = (bitrate or "8000").strip()
        unit = (bitrate_unit or "kbps").strip()
        if raw.endswith(("k", "K", "M", "m")):
            return raw
        if unit == "Mbps":
            return f"{raw}M"
        return f"{raw}k"

    @staticmethod
    def _build_encoder_args(
        encoder: str,
        crf: int,
        param_mode: str,
        bitrate: str,
        bitrate_unit: str,
        resolution: str,
        framerate: str,
        audio_bitrate: str,
    ) -> list[str]:
        """把 UI 的录制参数翻译成 ffmpeg 输出侧参数（``codec="custom"`` 用）。

        ``param_mode`` 口径与 ``python-backend/handlers/recording_handlers.py`` 的
        effective spec 一致：``CRF 质量`` / ``自定义码率`` / ``码率限制`` / ``不限制``。

        **`copy`（原画直拷）单独一条分支**：直拷与 `-crf` / `-pix_fmt` / `-r` /
        `-vf` / `-c:a aac -b:a` 全部互斥，混着拼 FFmpeg 会直接报错退出
        （S-14 后 `copy` 成为新安装默认，这条路径从"几乎不走"变成"主路径"）。
        直拷只保留 `-c:v copy -c:a copy`，音频格式由源流决定 —— 与
        ``ExportProfile.ffmpeg_video_args``/``ffmpeg_audio_args`` 的 copy 分支同口径。
        """
        if _is_copy_encoder(encoder):
            return ["-c:v", "copy", "-c:a", "copy"]
        mode = (param_mode or "").strip()
        rate_mode = {
            "自定义码率": "bitrate", "码率限制": "bitrate", "不限制": "unrestricted",
        }.get(mode, "crf")
        profile = ExportProfile(
            codec=encoder or "auto",
            crf=int(crf),
            preset="medium" if encoder.endswith(("_nvenc", "_qsv", "_amf")) else "",
            rate_mode=rate_mode,
            video_bitrate=HeadlessRecordingController._normalize_video_bitrate(bitrate, bitrate_unit),
        )
        args = profile.ffmpeg_video_args()
        if resolution and resolution != "原画":
            width, _, height = resolution.partition(":")
            if width.isdigit() and height.isdigit():
                args += ["-vf", f"scale={width}:{height}"]
        if framerate and framerate != "原画" and str(framerate).isdigit():
            args += ["-r", str(framerate)]
        args += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", audio_bitrate or "128k"]
        return args

    def stop_recording(self) -> bool:
        """停止录制。"""
        if self._capture is not None and self.is_recording:
            try:
                self._capture.stop()
            except Exception as exc:
                _log.warning("Error stopping capture: %s", exc)
        self.is_recording = False
        return True

    def stop_recording_async(self) -> bool:
        """非阻塞停止录制（回退路径）。

        ⚠️ **2026-09-11 修复：与 ``StreamCapture`` 的接口不一致（第二处）。**
        ``orchestrator`` 有三处调用 ``controller.stop_recording_async()``，
        而控制器此前只有同步的 ``stop_recording`` → 停止录制时
        ``AttributeError: 'HeadlessRecordingController' object has no attribute
        'stop_recording_async'``（实测：验收脚本 stop_recording 失败，录像因此
        永远停在 ``_录制中``，剪映草稿被守卫永久拒绝）。真实接口是
        ``StreamCapture.stop_async()``（立即置 STOPPING、后台线程执行三级优雅停止）。
        """
        if self._capture is None:
            self.is_recording = False
            return False
        try:
            self._capture.stop_async()
        except Exception as exc:  # noqa: BLE001 - 停止路径同样不得抛穿
            _log.warning("Error stopping capture (async): %s", exc)
        self.is_recording = False
        return True

    def get_recording_duration(self) -> float:
        """获取已录制秒数。"""
        if not self.is_recording or self.recording_start_mono <= 0:
            return 0.0
        return max(0.0, time.monotonic() - self.recording_start_mono)

    def tick(self) -> str | None:
        """Report a capture process exit once so the orchestrator can recover it."""
        capture = self._capture
        if not self.is_recording or capture is None:
            return None
        exit_code = capture.check_and_handle_crash()
        if exit_code is None:
            return None
        self.is_recording = False
        return capture.crash_message(exit_code)

    def start_export(
        self,
        start_sec: float,
        end_sec: float,
        output_dir: str,
        name: str,
        on_done: DoneCallback | None = None,
        profile: ExportProfile | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        """启动异步导出切片任务。

        导出任务生命周期（线程、子进程、取消标记、终态回调）由
        :class:`lsc.exporter.service.ClipExportService` 拥有；本方法只把控制器
        持有的录制文件与状态字段接过去，签名与回调契约保持不变（PR-2.2 / S-06）。
        """
        service = self._export_service
        export_id = service.start(
            self.video_path,
            start_sec,
            end_sec,
            output_dir,
            name,
            on_done=on_done,
            profile=profile,
            on_progress=on_progress,
        )
        self.exporter_init_error = service.init_error
        self._last_export_error = "" if export_id else (service.last_error or "导出启动失败")
        return export_id

    def cancel_export(self, export_id: str | None = None) -> bool:
        """取消指定或全部在途导出任务。"""
        return self._export_service.cancel(export_id)
