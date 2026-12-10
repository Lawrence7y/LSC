"""切片导出任务的业务入口。

服务持有导出线程、子进程和取消状态。底层 ClipExporter 负责生成媒体文件。
每项已启动的任务由导出线程统一回报完成结果。
"""
from __future__ import annotations

import dataclasses
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from uuid import uuid4

from lsc.config import ExportProfile, load_config
from lsc.exporter.clip import ClipExporter, ExportResult
from lsc.utils.process_launcher import kill_process_tree

_log = logging.getLogger(__name__)

DoneCallback = Callable[[bool, str, str, float, str], None]
ProgressCallback = Callable[[float, float, float], None]


class ClipExportService:
    """切片导出服务：``ClipExporter`` 之上唯一的业务入口。"""

    def __init__(self, exporter_factory: Callable[[], ClipExporter] | None = None) -> None:
        self._exporter_factory = exporter_factory
        self._exporter: ClipExporter | None = None
        self._init_lock = threading.Lock()
        self.init_error = ""
        self.last_error = ""

        self._lock = threading.Lock()
        self._jobs: set[str] = set()
        self._processes: dict[str, subprocess.Popen] = {}
        self._cancelled: set[str] = set()

    @property
    def is_exporting(self) -> bool:
        with self._lock:
            return bool(self._jobs)

    # ── 内部 ────────────────────────────────────────────────

    def _ensure_exporter(self) -> ClipExporter | None:
        """惰性初始化底层导出器；失败时把原因写入 ``init_error``。"""
        with self._init_lock:
            if self._exporter is not None:
                return self._exporter
            try:
                factory = self._exporter_factory
                self._exporter = factory() if factory is not None else ClipExporter(load_config())
                self.init_error = ""
            except Exception as exc:  # noqa: BLE001 - 初始化错误需要回报给调用方
                _log.warning("Failed to initialize exporter: %s", exc)
                self.init_error = str(exc) or "导出器初始化失败"
            return self._exporter

    @staticmethod
    def _kill_process(proc: subprocess.Popen) -> None:
        try:
            kill_process_tree(proc)
        except Exception as exc:  # noqa: BLE001 - 单个进程退出失败不能中断其余取消
            _log.debug("cancel_export kill failed pid=%s: %s", proc.pid, exc)

    def warm_up(self) -> bool:
        """预构造底层导出器并返回初始化状态。"""
        return self._ensure_exporter() is not None

    def start(
        self,
        video_path: str,
        start_sec: float,
        end_sec: float,
        output_dir: str,
        name: str,
        *,
        on_done: DoneCallback | None = None,
        profile: ExportProfile | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        """启动一次导出，返回 ``export_id``（空串表示未启动，原因见 ``last_error``）。"""
        exporter = self._ensure_exporter()
        if exporter is None:
            self.last_error = self.init_error or "导出器未初始化"
            return ""

        export_input = video_path
        if not export_input or not os.path.isfile(export_input):
            self.last_error = f"录制文件不存在: {video_path}"
            return ""

        export_id = uuid4().hex
        self.last_error = ""

        def _on_process(proc: subprocess.Popen) -> None:
            with self._lock:
                self._processes[export_id] = proc
                cancelled = export_id in self._cancelled
            if cancelled:
                self._kill_process(proc)

        def _run() -> None:
            try:
                result = exporter.export_clip(
                    export_input, start_sec, end_sec, output_dir,
                    title=name, progress_callback=on_progress, on_process=_on_process,
                    profile=profile,
                )
            except Exception as exc:  # noqa: BLE001 - 线程入口不得抛穿
                _log.exception("Export service export_clip raised: %s", exc)
                result = ExportResult(
                    success=False,
                    output_path="",
                    clip_index=0,
                    title=name or "clip_0",
                    error=f"导出异常：{exc}",
                    file_size_mb=0.0,
                    thumbnail_path="",
                )

            with self._lock:
                was_cancelled = export_id in self._cancelled
                self._cancelled.discard(export_id)
                self._jobs.remove(export_id)
                self._processes.pop(export_id, None)

            if was_cancelled and not result.success:
                result = dataclasses.replace(
                    result,
                    success=False,
                    output_path="",
                    error="导出已取消",
                    file_size_mb=0.0,
                    thumbnail_path="",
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
                except Exception:  # noqa: BLE001 - 回调失败不得影响导出槽位回收
                    _log.exception("on_done callback failed in headless export")

        thread = threading.Thread(
            target=_run,
            name=f"export-{export_id[:8]}",
            daemon=True,
        )
        with self._lock:
            self._jobs.add(export_id)
            try:
                thread.start()
            except RuntimeError as exc:
                self._jobs.remove(export_id)
                self.last_error = f"导出线程启动失败：{exc}"
                return ""
        return export_id

    def cancel(self, export_id: str | None = None) -> bool:
        """标记指定任务或全部在途任务，并终止已经登记的子进程。"""
        with self._lock:
            job_ids = self._jobs if export_id is None else self._jobs.intersection({export_id})
            self._cancelled.update(job_ids)
            processes = [self._processes[job] for job in job_ids if job in self._processes]
            found = bool(job_ids)
        for proc in processes:
            self._kill_process(proc)
        return found
