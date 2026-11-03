"""阶段 5 低风险精简（S-03 / S-04 / S-05 / ENG-06）。

**精简类改动必须先证明再删除**（计划第 4 节原则）。本文件把「什么不该再
出现在运行时」与「什么必须仍然可见」都钉住，避免下次有人把工具搬回来
或误删运行时依赖。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


# ── S-05：调试脚本已移出运行时 ───────────────────────────────────────


def test_debug_scripts_are_not_in_python_backend() -> None:
    """三个调试脚本已移到 tools/dev/，不能再出现在 runtime 目录。"""
    backend = ROOT / "python-backend"
    for name in (
        "full_pipeline_test.py",
        "monitor_continuous_analysis.py",
        "profile_continuous_analysis.py",
    ):
        assert not (backend / name).exists(), f"{name} 仍在 python-backend/"


def test_debug_scripts_exist_under_tools_dev() -> None:
    dev = ROOT / "tools" / "dev"
    for name in (
        "full_pipeline_test.py",
        "monitor_continuous_analysis.py",
        "profile_continuous_analysis.py",
    ):
        assert (dev / name).is_file(), f"{name} 未迁到 tools/dev/"


def test_moved_scripts_resolve_repo_root_correctly() -> None:
    """移动后 _ROOT 必须仍指向仓库根 —— 否则脚本静默 import 失败。

    这是个真实踩过的坑：原位置 python-backend/x.py 用两层 dirname 得到仓库根，
    移到 tools/dev/ 后两层只到 tools/，需要三层。
    """
    import os

    for name in ("full_pipeline_test.py", "monitor_continuous_analysis.py"):
        path = ROOT / "tools" / "dev" / name
        text = path.read_text(encoding="utf-8")
        assert "_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(" in text, (
            f"{name} 的 _ROOT 未改成三层，移动后会解析到 tools/ 而不是仓库根"
        )
    # 实证：按三层算出来的目录里应当有 pyproject.toml
    resolved = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(ROOT / "tools" / "dev" / "full_pipeline_test.py")
    )))
    assert os.path.isfile(os.path.join(resolved, "pyproject.toml"))


# ── S-04：acceptance.py **不能**移出运行时 ──────────────────────────


def test_acceptance_module_stays_in_runtime() -> None:
    """计划 S-04 说 acceptance.py 运行时零引用 —— 该前提已失效。

    平台自检（`run_platform_self_check`）通过 `selfcheck_handlers` 真实引用它。
    移出运行时会让「平台自检」在打包版直接 ImportError。
    """
    assert (ROOT / "lsc" / "platforms" / "acceptance.py").is_file()
    handler = ROOT / "python-backend" / "handlers" / "selfcheck_handlers.py"
    text = handler.read_text(encoding="utf-8")
    assert "from lsc.platforms.acceptance import" in text, (
        "selfcheck_handlers 应真实 import acceptance —— 若改成注释，说明引用被移除了"
    )
    # 必须是代码行而不是注释
    for line in text.splitlines():
        if "from lsc.platforms.acceptance import" in line:
            assert not line.strip().startswith("#")


# ── ENG-06：打包范围 ────────────────────────────────────────────────


def _build_filters() -> dict[str, list[str]]:
    pkg = json.loads((ROOT / "lsc-electron" / "package.json").read_text(encoding="utf-8"))
    return {
        entry["from"]: list(entry.get("filter") or [])
        for entry in pkg["build"]["extraResources"]
        if entry.get("from", "").startswith("../")
    }


def test_scripts_dir_excludes_dev_and_design_tools() -> None:
    """scripts/ 只保留运行时真正需要的 douyin_record.py。"""
    filters = _build_filters()["../scripts"]
    # S-19 之后 Figma 脚本已迁到 docs/design-archive/，不在 scripts/ 里了；
    # 这里只断言「仍在 scripts/ 的文件」被正确排除。
    # S-21 之后开发脚本已迁到 tools/dev/，scripts/ 只剩运行时依赖与用户工具；
    # 唯一还需要兜底排除的是训练脚本目录。
    assert "!valorant_vision/**" in filters


def test_dev_tools_are_outside_scripts_and_backend() -> None:
    """S-21：开发/运维脚本已迁到 tools/dev/，不再位于打包映射的目录里。"""
    moved = [
        "audit_continuous_analysis.py",
        "check_deps.py",
        "platform_acceptance.py",
        "recover_and_backfill_broadcast.py",
        "rebuild_draft_from_finalization.py",
        "run_and_export.py",
        "run_full_export.py",
    ]
    for name in moved:
        assert (ROOT / "tools" / "dev" / name).is_file(), f"{name} 未迁到 tools/dev/"
        assert not (ROOT / "scripts" / name).exists(), f"{name} 仍在 scripts/"


def test_scripts_dir_keeps_only_runtime_and_user_tools() -> None:
    """scripts/ 应只剩 douyin_record（运行时）+ 两个用户运维脚本 + 训练目录。"""
    scripts = ROOT / "scripts"
    py = {p.name for p in scripts.glob("*.py")}
    assert "douyin_record.py" in py
    assert "recover_recording.py" in py
    dev_leftovers = {
        "audit_continuous_analysis.py", "check_deps.py", "platform_acceptance.py",
        "recover_and_backfill_broadcast.py", "rebuild_draft_from_finalization.py",
        "run_and_export.py", "run_full_export.py",
    }
    assert py & dev_leftovers == set()


def test_design_artifacts_are_outside_packaging_paths() -> None:
    """S-19：设计产物迁到 docs/design-archive/，不在打包映射的任何源目录内。

    打包只映射 python-backend/ lsc/ scripts/ 三处；docs/ 不在其中。
    """
    archive = ROOT / "docs" / "design-archive"
    for name in ("figma-export", "lsc-ui-design", "style-previews",
                 "figma_exporter.py", "dom_to_figma_svg.js"):
        assert (archive / name).exists(), f"{name} 未迁到 docs/design-archive/"
        # 原位置必须已空
        assert not (ROOT / name).exists(), f"{name} 仍留在仓库根"
    # scripts/ 里不应再有 figma 相关脚本
    scripts = ROOT / "scripts"
    leftover = [p.name for p in scripts.glob("*figma*")]
    assert leftover == [], f"scripts/ 仍有设计脚本: {leftover}"


def test_scripts_dir_keeps_douyin_record() -> None:
    """douyin_record.py 是运行时依赖（抖音适配器动态加载），不得误排除。"""
    filters = _build_filters()["../scripts"]
    assert not any("douyin_record" in f for f in filters), (
        "douyin_record.py 被排除会导致抖音适配器在打包版失效"
    )
    adapter = (ROOT / "lsc" / "platforms" / "douyin.py").read_text(encoding="utf-8")
    assert "douyin_record.py" in adapter


def test_python_backend_excludes_debug_scripts() -> None:
    filters = _build_filters()["../python-backend"]
    for name in (
        "full_pipeline_test.py",
        "monitor_continuous_analysis.py",
        "profile_continuous_analysis.py",
    ):
        assert f"!{name}" in filters, f"python-backend 打包未排除 {name}"


def test_build_config_is_still_valid_json() -> None:
    pkg = json.loads((ROOT / "lsc-electron" / "package.json").read_text(encoding="utf-8"))
    assert pkg["name"] and pkg["version"]
    assert len(pkg["build"]["extraResources"]) == 10
