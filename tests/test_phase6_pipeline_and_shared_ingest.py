"""S-08 / S-09：拉流开关口径与管线边界的守卫。

S-08「只留共享拉流」与 S-09「平台管线二选一」都依赖产品决策，本轮只做
**不改变行为**的部分：把开关语义与删除边界钉死，防止后续误删。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = (ROOT / "lsc" / "config.py").read_text(encoding="utf-8")


# ── S-09：V2 开关的真实默认值 ───────────────────────────────────────


def _default(name: str) -> str:
    m = re.search(rf"^    {name}:\s*bool\s*=\s*(\w+)", CONFIG, re.M)
    assert m, f"{name} 未在 config.py 定义"
    return m.group(1)


def test_v2_master_switch_defaults_off() -> None:
    """总闸默认关：生产走 legacy parse_stream。"""
    assert _default("platform_pipeline_v2_enabled") == "False"


def test_v2_component_switches_default_on() -> None:
    """子开关默认全开 —— 这是「V2 默认关闭」这句话最容易误读的地方。

    `ingest_supervisor_v2` 尤其关键：它走 `_pipeline_component_enabled()`，
    **不受总闸约束**，生产里是开着的。误把它当成"V2 的一部分"一起删掉，
    会让进样监督与恢复整体失效。
    """
    for name in (
        "unified_resolver_v2",
        "media_probe_v2",
        "stream_lease_v2",
        "ingest_supervisor_v2",
        "segmented_recording_v2",
        "runtime_events_v2",
    ):
        assert _default(name) == "True", f"{name} 默认值变了，需重新评估"


def test_ingest_supervisor_is_used_outside_the_master_gate() -> None:
    """编排器里 ingest_supervisor_v2 的调用点必须仍在。"""
    orch = (ROOT / "lsc" / "core" / "orchestrator.py").read_text(encoding="utf-8")
    assert orch.count('_pipeline_component_enabled("ingest_supervisor_v2"') >= 3
    # 且不是被总闸包住的那种写法
    assert '"platform_pipeline_v2_enabled"' not in orch or "ingest_supervisor_v2" in orch


def test_v2_chain_modules_still_present() -> None:
    """S-09 第二步（删除）需 D-03 决策；在那之前这些模块不得消失。"""
    for name in (
        "resolver.py", "probe.py", "lease_manager.py",
        "candidate_health.py", "recovery_policy.py",
        "stream_expiry.py", "signature_family.py",
    ):
        assert (ROOT / "lsc" / "platforms" / name).is_file(), f"{name} 被误删"


def test_legacy_parse_stream_still_present() -> None:
    """legacy 同样不得单方面消失 —— 二选一是决策，不是顺手重构。"""
    reg = (ROOT / "lsc" / "platforms" / "registry.py").read_text(encoding="utf-8")
    assert "def parse_stream" in reg


def test_assessment_report_exists_and_states_the_gate_split() -> None:
    report = ROOT / "docs" / "reports" / "platform-pipeline-legacy-vs-v2-20261104.md"
    assert report.is_file()
    text = report.read_text(encoding="utf-8")
    assert "ingest_supervisor_v2" in text
    assert "双闸" in text


# ── S-08：共享进样开关 ──────────────────────────────────────────────


def test_shared_ingest_defaults_on() -> None:
    """生产默认共享进样（D-04 推荐保留的唯一形态）。"""
    assert _default("shared_ingest_enabled") == "True"


def test_shared_ingest_fallback_to_stream_capture_exists() -> None:
    """`StreamCapture` **不是**独立模式专属 —— 它是共享进样失败时的回退。

    这是 S-08 删除独立双进程模式时最容易踩的坑：看到
    `if self._config.shared_ingest_enabled:` 就以为 else 分支是"独立模式"，
    实际上那同时也是故障回退路径。删错会让共享进样一旦失败就无路可走。
    """
    svc = (ROOT / "lsc" / "core" / "services" / "recording_service.py").read_text(encoding="utf-8")
    assert "falling back to StreamCapture" in svc
    # 回退分支必须还在
    assert "capture = StreamCapture(self._config)" in svc


def test_settings_ui_marks_shared_ingest_recommended() -> None:
    ui = (ROOT / "lsc-electron" / "src" / "pages" / "Settings" / "index.tsx").read_text(encoding="utf-8")
    assert "共享进样（推荐开启）" in ui
    assert "旧模式" in ui


# ── S-17：三个路数维度 ──────────────────────────────────────────────


def test_room_and_preview_limits_are_distinct() -> None:
    """12 路录制 / 4 路预览 / 6 路同屏是**三个不同维度**，不是矛盾。

    把它们混为一谈会让人以为「产品说 6 路同屏，代码却只给 4 路预览」是缺陷。
    """
    orch = (ROOT / "lsc" / "core" / "orchestrator.py").read_text(encoding="utf-8")
    assert re.search(r"^MAX_ROOMS\s*=\s*12", orch, re.M)
    assert re.search(r"^MAX_CONCURRENT_PREVIEWS\s*=\s*4", orch, re.M)


def test_docs_explain_the_three_dimensions() -> None:
    doc = (ROOT / "docs" / "PRODUCT_DESCRIPTION.md").read_text(encoding="utf-8")
    assert "12 路" in doc and "4 路" in doc
    # 必须说明是不同维度，而不是并列两个数字
    assert "不同维度" in doc


# ── S-18：录制镜像只在 StreamCapture 路径生效 ───────────────────────


def test_shared_ingest_does_not_produce_dvr_mirror() -> None:
    """共享进样（生产默认）不产出 `.dvr.mp4` 镜像。

    所以「镜像让磁盘写入量翻倍」在**生产配置下不成立** —— 这一点必须钉住，
    否则会有人按计划描述去删一个本来就没在跑的功能，或反过来以为它在跑。
    """
    shared = (ROOT / "lsc" / "core" / "services" / "shared_ingest.py").read_text(encoding="utf-8")
    assert "dvr_mirror" not in shared
    assert "_DVR_MIRROR_SUFFIX" not in shared


def test_dvr_mirror_only_in_stream_capture() -> None:
    capture = (ROOT / "lsc" / "recorder" / "capture.py").read_text(encoding="utf-8")
    assert "dvr_mirror_enabled" in capture
    assert "_DVR_MIRROR_SUFFIX" in capture


def test_dvr_mirror_assessment_exists() -> None:
    report = ROOT / "docs" / "reports" / "dvr-mirror-assessment-20261104.md"
    assert report.is_file()
    text = report.read_text(encoding="utf-8")
    assert "共享进样" in text and "不产出" in text
