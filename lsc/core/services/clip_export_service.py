"""``ClipExportService`` 兼容导出模块。

生产实现位于 :mod:`lsc.exporter.service`（控制器与后端均从该处导入）。
本模块在 ``lsc.core.services`` 命名空间下提供同名入口，便于按服务目录约定定位；
所有 FFmpeg 派生均由 ``ClipExporter`` 统一纳入中央派生闸 ``spawn_slot('export')``
与 ``note_child``/``forget_child`` 记账。
"""

from lsc.exporter.service import (
    ClipExportService,
    DoneCallback,
    ProgressCallback,
)

__all__ = [
    "ClipExportService",
    "DoneCallback",
    "ProgressCallback",
]
