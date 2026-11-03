"""Headless recording controller for RoomOrchestrator.

Provides pure core recording and export state without any lsc.gui / PySide6 / Qt dependencies.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime
from typing import Any
from uuid import uuid4

from lsc.recorder.capture import StreamCapture
from lsc.utils.gpu_ffmpeg import nvenc_available
from lsc.utils.process_launcher import kill_process_tree

_log = logging.getLogger(__name__)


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
        self.is_exporting: bool = False
        self._last_export_error: str = ""
        self.exporter_init_error: str = ""
        self._capture: StreamCapture | None = None
        self._exporter: Any = None
        self._export_lock = threading.Lock()
        self._export_threads: dict[str, threading.Thread] = {}
        self._export_processes: dict[str, Any] = {}
        self._cancelled_exports: dict[str, bool] = {}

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
        """初始化导出组件。"""
        try:
            from lsc.config import load_config
            from lsc.exporter.clip import ClipExporter
            if self._exporter is None:
                cfg = load_config()
                self._exporter = ClipExporter(cfg)
                self.exporter_init_error = ""
        except Exception as exc:
            _log.warning("Failed to initialize exporter: %s", exc)
            self.exporter_init_error = str(exc) or "导出器初始化失败"
            self._exporter = None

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
        extra_args = self._build_encoder_args(
            encoder, crf, param_mode, bitrate, bitrate_unit,
            resolution, framerate, audio_bitrate,
        )
        _log.info(
            "[录制] 回退路径启动: encoder=%s mode=%s crf=%s %s%s resolution=%s fps=%s → %s",
            encoder, param_mode, crf, bitrate, bitrate_unit, resolution, framerate, output_path,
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
            return True, output_path, encoder, ""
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
        """
        args: list[str] = ["-c:v", encoder or "h264_nvenc"]
        mode = (param_mode or "").strip()
        if mode in ("自定义码率", "码率限制"):
            args += ["-b:v", HeadlessRecordingController._normalize_video_bitrate(bitrate, bitrate_unit)]
        elif mode != "不限制":
            args += ["-crf", str(int(crf))]      # 默认（含 "CRF 质量"）走 CRF
        if encoder and encoder.endswith("_nvenc"):
            args += ["-preset", "p4"]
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

    # ── 心跳（编排线程每轮调用） ────────────────────────────────────
    #
    # ⚠️ **2026-11-04 实测缺陷：这个方法此前根本不存在。**
    #
    # `RoomOrchestrator` 的心跳循环写的是
    # `tick_fn = getattr(controller, "tick", None)`，
    # 而本类没有 `tick()` ⇒ 每轮都落到
    # `"controller has no tick(); heartbeat continues in degraded mode"`
    # 的 WARNING 分支，**录制进程的任何异常退出都不会被发现**。
    #
    # 现场复现（两路本地 HLS，encoder=copy）：
    #   1. `StreamCapture.start()` 返回成功（ffmpeg 已 spawn、文件已建）
    #   2. 数秒后 ffmpeg 自己退出，文件停在 79 KB 不再增长
    #   3. 后端仍持续输出 `recording_elapsed=240.311`
    #   4. 前端 `is_recording === true`，切片、导出、草稿全部按"还在录"处理
    #   ⇒ 用户以为录了两小时，实际只有 0.2 秒，且**没有任何报错**。
    #
    # `StreamCapture.check_and_handle_crash()` 本来就是为这个场景写的
    # （它把进程回收、关管道、注销中央账、置 ERROR 状态都做完了），
    # 但全仓**零调用者** —— 它等的就是这个 tick。
    def tick(self) -> str | None:
        """录制心跳：发现 FFmpeg 异常退出时把录制状态收口。

        只做**检测与状态收口**，不在这里起重连线程 —— 重连由
        `RoomOrchestrator._start_recording_reconnect_thread` 统一负责。

        返回 ``None`` 表示健康；返回**错误串**表示本轮刚刚发现录制已死，
        调用方（编排循环）应把它写进 `room.last_error` 并触发重连。
        返回串而不是让调用方去读 `capture.last_error`：那个字段也可能是
        上一次失败留下的旧值，无法区分"这一轮刚崩"与"早就崩过"。

        幂等：进程已死且已收口过一次后 `is_recording` 为 False，
        下一轮直接返回 `None`，不会反复刷日志。
        """
        if not self.is_recording:
            return None
        capture = self._capture
        if capture is None:
            return None
        try:
            exit_code = capture.check_and_handle_crash()
        except Exception as exc:  # noqa: BLE001 - 心跳不得抛穿编排线程
            _log.warning("[录制] 心跳检测异常: %s", exc)
            return None
        if exit_code is None:
            return None

        # FFmpeg 已异常退出：留下可恢复特征，供 is_recoverable_error 分流
        try:
            message = capture.crash_message(exit_code)
        except Exception as exc:  # noqa: BLE001
            _log.debug("[录制] crash_message 失败，使用兜底文案: %s", exc)
            message = f"录制进程意外退出（exit={exit_code}）"
        self.video_path = ""
        self.is_recording = False
        _log.error("[录制] FFmpeg 已退出（exit=%s），录制状态收口: %s", exit_code, message)
        return message

    def start_export(
        self,
        start_sec: float,
        end_sec: float,
        output_dir: str,
        name: str,
        on_done: Any = None,
        profile: Any = None,
        on_progress: Any = None,
    ) -> str:
        """启动异步导出切片任务。"""
        self.init_exporter()
        if self._exporter is None:
            self._last_export_error = self.exporter_init_error or "导出器未初始化"
            return ""

        export_input = self.video_path
        if not export_input or not os.path.isfile(export_input):
            self._last_export_error = f"录制文件不存在: {self.video_path}"
            return ""

        export_id = uuid4().hex
        self._last_export_error = ""
        self.is_exporting = True

        def _worker_run() -> None:
            import dataclasses

            def _on_process(p: Any) -> None:
                with self._export_lock:
                    self._export_processes[export_id] = p

            kwargs: dict[str, Any] = {
                "title": name,
                "progress_callback": on_progress,
                "on_process": _on_process,
            }
            if profile is not None:
                kwargs["profile"] = profile

            # ClipExporter.export_clip 的契约是「永不抛、永远返回 ExportResult」，
            # 异常兜底已收进导出器（阶段 2 · PR-2.2 收敛）。这里不再重复拼装
            # 失败结果 —— 那会让每个调用方都得自己实现一遍同样的兜底。
            result = self._exporter.export_clip(
                export_input, start_sec, end_sec, output_dir, **kwargs
            )

            with self._export_lock:
                was_cancelled = self._cancelled_exports.pop(export_id, False)
                self._export_threads.pop(export_id, None)
                self._export_processes.pop(export_id, None)
                if not self._export_threads:
                    self.is_exporting = False

            if was_cancelled and not result.success:
                result = dataclasses.replace(
                    result, success=False, output_path="",
                    error="导出已取消", file_size_mb=0.0, thumbnail_path="",
                )

            callback_args = (
                result.success,
                result.output_path,
                result.error,
                result.file_size_mb,
                result.thumbnail_path or "",
            )
            if on_done is not None:
                try:
                    on_done(*callback_args)
                except Exception:
                    _log.exception("on_done callback failed in headless export")

        thread = threading.Thread(
            target=_worker_run,
            name=f"export-{export_id[:8]}",
            daemon=True,
        )
        with self._export_lock:
            self._export_threads[export_id] = thread
        thread.start()
        return export_id

    def cancel_export(self, export_id: str | None = None) -> bool:
        """取消指定或当前的导出任务。"""
        with self._export_lock:
            if export_id is not None:
                if export_id in self._export_threads:
                    self._cancelled_exports[export_id] = True
                    proc = self._export_processes.get(export_id)
                    if proc is not None:
                        try:
                            kill_process_tree(proc)
                        except Exception as exc:
                            # 强杀失败只意味着进程可能残留；调用方按"已取消"返回，
                            # 留 debug 便于事后核对孤儿进程。
                            _log.debug("cancel_export kill failed id=%s: %s", export_id, exc)
                    return True
                return False
            cancelled_any = False
            for eid, proc in list(self._export_processes.items()):
                self._cancelled_exports[eid] = True
                if proc is not None:
                    try:
                        kill_process_tree(proc)
                        cancelled_any = True
                    except Exception as exc:
                        # 单个导出进程强杀失败不阻断其余取消；残留进程由
                        # killBackendAndWait 的进程树兜底，这里只留痕。
                        _log.debug("cancel_export kill failed id=%s: %s", eid, exc)
            return cancelled_any
