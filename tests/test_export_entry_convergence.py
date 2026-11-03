"""导出入口收敛（阶段 2 · PR-2.2）。

计划原文是「把 ClipExporter 降为 ExportService 的内部实现，只保留一个对外导出入口」。
**该前提在当前代码上已不成立**：`ExportService` 在阶段 1 的死代码清理中已删除
（CLAUDE.md §11.5：449 行，真实导出统一走 export_handlers 的 asyncio 全局队列）。

实际拓扑是**单链**，不存在"两条并存路径"：

    queue_export (export_handlers)
      → Orchestrator.start_export
        → HeadlessRecordingController.start_export
          → ClipExporter.export_clip      ← 唯一生产调用点

因此本文件守的是收敛后的**入口契约**，而不是一个人为新建的层：

1. `ClipExporter.export_clip` 永不向调用方抛异常，永远返回 ExportResult。
2. `HeadlessRecordingController.start_export` 不再自己拼装失败结果。
3. `export_all` 是 `export_clip` 之上的批量门面，自动继承同一契约。
4. 生产代码中 `ClipExporter` 只在 controller 一处被实例化。
"""
from __future__ import annotations

import re
from pathlib import Path

from lsc.exporter.clip import ClipExporter, ExportResult

ROOT = Path(__file__).resolve().parents[1]


def _make_exporter(tmp_path) -> ClipExporter:
    from lsc.config import LscConfig

    return ClipExporter(LscConfig(output_dir=str(tmp_path)))


# ── 1. export_clip 永不抛 ────────────────────────────────────────────


def test_export_clip_returns_result_instead_of_raising(tmp_path, monkeypatch) -> None:
    """内部实现抛任何异常，调用方拿到的必须是失败结果而不是异常。

    这条契约此前不存在：controller 必须在自己的工作线程里
    `import ExportResult` 并手工拼一个失败结果 —— 每个调用方都得重复这套逻辑。
    """
    exporter = _make_exporter(tmp_path)

    def boom(*_a, **_kw):
        raise RuntimeError("模拟导出器内部崩溃")

    monkeypatch.setattr(exporter, "_export_clip_impl", boom)

    source = tmp_path / "src.mp4"
    source.write_bytes(b"x")
    result = exporter.export_clip(str(source), 0.0, 5.0, str(tmp_path / "out"), title="t")

    assert isinstance(result, ExportResult)
    assert result.success is False
    assert "模拟导出器内部崩溃" in result.error
    # title 必须保留：旧实现按位置传参把 title 弄丢过
    assert result.title == "t"


def test_export_clip_missing_file_is_a_result_not_an_exception(tmp_path) -> None:
    exporter = _make_exporter(tmp_path)
    result = exporter.export_clip(str(tmp_path / "nope.mp4"), 0.0, 5.0, str(tmp_path / "out"))
    assert isinstance(result, ExportResult)
    assert result.success is False
    assert result.error


def test_export_clip_rejects_too_short_clip(tmp_path) -> None:
    exporter = _make_exporter(tmp_path)
    source = tmp_path / "src.mp4"
    source.write_bytes(b"x")
    result = exporter.export_clip(str(source), 10.0, 10.5, str(tmp_path / "out"))
    assert result.success is False
    assert "过短" in result.error or "short" in result.error.lower()


# ── 2. controller 不再重复拼装 ───────────────────────────────────────


def test_controller_does_not_rebuild_export_result() -> None:
    """失败结果的构造只能有一处：ClipExporter。

    controller 里若再次出现 `ExportResult(` 构造，说明兜底逻辑被复制回去了。
    """
    text = (ROOT / "lsc" / "core" / "controller.py").read_text(encoding="utf-8")
    code_lines = [
        ln for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    offenders = [ln for ln in code_lines if "ExportResult(" in ln]
    assert offenders == [], f"controller 仍在构造 ExportResult: {offenders}"


def test_controller_does_not_import_export_result() -> None:
    text = (ROOT / "lsc" / "core" / "controller.py").read_text(encoding="utf-8")
    assert "from lsc.exporter.clip import ExportResult" not in text


# ── 3. export_all 是门面，继承同一契约 ───────────────────────────────


def test_export_all_delegates_to_export_clip(tmp_path, monkeypatch) -> None:
    """export_all 必须逐条走 export_clip，不能自己拼 FFmpeg 命令。"""
    exporter = _make_exporter(tmp_path)
    calls: list[tuple] = []

    def fake_export(video_path, start, end, output_dir, **kw):
        calls.append((video_path, start, end, kw))
        return ExportResult(True, "out.mp4", kw.get("clip_index", 0), kw.get("title", ""))

    monkeypatch.setattr(exporter, "export_clip", fake_export)
    source = tmp_path / "src.mp4"
    source.write_bytes(b"x")

    results = list(exporter.export_all(
        str(source),
        [
            {"start_sec": 0.0, "end_sec": 2.0, "score": 0.9, "description": "a"},
            {"start_sec": 2.0, "end_sec": 4.0, "score": 0.8, "description": "b"},
        ],
        str(tmp_path / "out"),
    ))

    assert len(calls) == 2
    assert all(r.success for r in results)


def test_export_all_never_raises_when_export_clip_fails(tmp_path, monkeypatch) -> None:
    exporter = _make_exporter(tmp_path)

    def fake_export(video_path, start, end, output_dir, **kw):
        return ExportResult(False, "", kw.get("clip_index", 0), "", error="boom")

    monkeypatch.setattr(exporter, "export_clip", fake_export)
    results = list(exporter.export_all(str(tmp_path / "s.mp4"), [{"start": 0, "end": 2}], str(tmp_path / "o")))
    assert len(results) == 1
    assert results[0].success is False


# ── 4. 生产代码里只有一个实例化点 ────────────────────────────────────


def test_clip_exporter_is_instantiated_only_in_controller() -> None:
    """导出器只允许由 controller 创建；别处 new 一个就是又开了一条路径。"""
    offenders: list[str] = []
    for folder in ("lsc", "python-backend"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if re.search(r"ClipExporter\(", stripped):
                    offenders.append(f"{path.relative_to(ROOT)}: {stripped}")
    assert len(offenders) == 1, f"ClipExporter 应只在 controller 实例化，实得: {offenders}"
    assert "controller.py" in offenders[0]


def test_no_export_service_resurrected() -> None:
    """计划 PR-2.2 提到要合并进 ExportService —— 它已被删除，不要重建。"""
    assert not list((ROOT / "lsc").rglob("export_service.py"))
    for path in (ROOT / "lsc").rglob("*.py"):
        assert "class ExportService" not in path.read_text(encoding="utf-8", errors="replace")
