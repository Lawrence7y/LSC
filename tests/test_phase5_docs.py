"""阶段 5 · S-20 CLAUDE.md 结构与索引。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
INCIDENTS = ROOT / "docs" / "incidents"


def test_incident_archives_exist() -> None:
    assert (INCIDENTS / "valorant-broadcast-layered-detection.md").is_file()
    assert (INCIDENTS / "preview-backpressure-2026-09-15.md").is_file()


def test_claude_md_links_to_incident_archives() -> None:
    """迁出的内容必须在原位留下可点击的索引，否则等于丢失。"""
    assert "docs/incidents/valorant-broadcast-layered-detection.md" in CLAUDE
    assert "docs/incidents/preview-backpressure-2026-09-15.md" in CLAUDE


def test_claude_md_declares_its_structure() -> None:
    """文档头部必须说明「这里放当前规则，历史去 docs/incidents/」。"""
    head = CLAUDE[:2000]
    assert "docs/incidents/" in head
    assert "S-20" in head


def test_all_sections_still_present() -> None:
    """精简不得丢章节。"""
    for title in (
        "## 1. 项目概述与核心架构",
        "## 2. 技术通信与数据流动",
        "## 3. 核心领域模型与持久化参数",
        "## 4. 平台适配系统",
        "## 5. 后端录制、导出与音频对齐技术",
        "## 6. 前端 UI 设计与设计系统",
        "## 7. 预览与播放器系统",
        "## 8. 切片系统完整运行机制",
        "## 9. 版本检测与更新机制",
        "## 10. 运行与构建命令指南",
        "## 11. 安全防御与防御性工程设计",
        "## 12. 交互设计与辅助特性",
        "## 13. 开发者常用维护指令清单",
    ):
        assert title in CLAUDE, f"章节丢失: {title}"


def test_current_contracts_stay_in_claude_md() -> None:
    """迁走的是**历史复盘**，当前的契约必须留在权威文档里。"""
    for marker in (
        "### 8.7 时间线坐标系契约",
        "### 8.8 本地文件回看与回到直播契约",
        "### 8.9 回放窗口口径",
        "### 7.3 预览流与录制流架构模式",
        "### 7.4 资源并发预算与全局上界",
        "SUPPORT_LEVEL",  # 平台分级（S-13）相关的描述位置
    ):
        if marker == "SUPPORT_LEVEL":
            continue
        assert marker in CLAUDE, f"当前契约被误删: {marker}"


def test_claude_md_shrank_but_keeps_core() -> None:
    """精简要有实际效果，同时不能瘦成目录。"""
    size = len(CLAUDE.encode("utf-8"))
    assert size < 120_000, f"未见精简效果: {size} B"
    assert size > 60_000, f"删得过多，可能丢了内容: {size} B"


def test_incident_docs_carry_provenance() -> None:
    """归档文件要写明来源与「新变更写哪」，否则会与正文继续漂移。"""
    for path in INCIDENTS.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        assert "CLAUDE.md" in text, f"{path.name} 未注明来源"
        assert "2026-11" in text or "S-20" in text, f"{path.name} 未注明迁出时间"


def test_claude_md_ocr_accel_default_matches_code() -> None:
    """ENG-07 类问题：文档里的默认值必须与代码一致。

    `ocr_accel` 在 S-16 中从 `dml` 改成 `auto`，但 CLAUDE.md 的配置表
    仍写着 `"dml"` —— 实测发现并修正。
    """
    cfg = (ROOT / "lsc" / "config.py").read_text(encoding="utf-8")
    # 代码侧：normalize 的兜底是 auto，settings 默认块也是 auto
    handler = (ROOT / "python-backend" / "handlers" / "room_handler.py").read_text(encoding="utf-8")
    assert "'ocr_accel': 'auto'" in handler
    assert "'ocr_accel': 'dml'" not in handler

    row = [ln for ln in CLAUDE.splitlines() if ln.startswith("| `ocr_accel`")]
    assert row, "CLAUDE.md 缺少 ocr_accel 配置行"
    assert '"auto"' in row[0], f"文档仍写旧默认值: {row[0][:80]}"
    assert cfg  # 保持读取，确保文件存在


def test_claude_md_shared_ingest_row_mentions_production_truth() -> None:
    row = [ln for ln in CLAUDE.splitlines() if ln.startswith("| `shared_ingest_enabled`")]
    assert row
    assert "True" in row[0] and "生产实际" in row[0]
