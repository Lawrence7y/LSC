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
    must_exclude = [
        "valorant_vision/**",
        "dom_to_figma_svg.js",
        "export_figma_complete.js",
        "export_figma_json.js",
        "figma_exporter.py",
        "platform_acceptance.py",
        "recover_recording.py",
        "audit_continuous_analysis.py",
        "check_deps.py",
    ]
    for pattern in must_exclude:
        assert f"!{pattern}" in filters, f"scripts/ 打包未排除 {pattern}"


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
