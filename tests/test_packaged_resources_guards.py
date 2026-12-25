"""打包资源守卫（ENG-06 / 2026-12-10）。

背景：`package.json` 的 `build.extraResources` 此前把整个 `scripts/` 塞进安装包
（含 Valorant 训练/标注脚本、Figma 导出脚本、一次性修复脚本）。审计 ENG-06 要求
只打包运行时真正需要的东西。

但 `scripts/` **不能整目录砍掉**：`lsc/platforms/douyin.py:_load_script_module()`
会在运行时按 `<resources>/scripts/douyin_record.py` 用 importlib 加载抖音取流兜底
模块 —— 漏打包 = 抖音房间在用户机器上解析失败，而开发机永远复现不出来。

所以这里锁两条：
1. `scripts` 只允许打包显式允许列表里的文件；
2. 代码里出现新的 `scripts/<name>.py` 运行时引用时，它必须在允许列表里，
   否则打红 —— 把「漏打包」从线上事故变成 CI 失败。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ELECTRON = ROOT / "lsc-electron"


def _package_json() -> dict:
    return json.loads((ELECTRON / "package.json").read_text(encoding="utf-8"))


def _scripts_resource() -> dict:
    for item in _package_json()["build"]["extraResources"]:
        if item.get("from") == "../scripts":
            return item
    raise AssertionError("extraResources 里没有 ../scripts 映射（抖音取流会缺文件）")


def test_scripts_packaged_as_explicit_allowlist() -> None:
    """scripts/ 必须是白名单，而不是带排除项的 **/*（排除项会随新增脚本失效）。"""
    resource = _scripts_resource()
    assert resource["to"] == "scripts"
    filters = resource["filter"]
    assert "**/*" not in filters, (
        "scripts/ 又变回「全收再排除」：新增的开发脚本会自动进安装包（ENG-06 回归）"
    )
    assert all(not item.startswith("!") for item in filters), (
        f"白名单里不该再有排除项：{filters}"
    )


def test_douyin_runtime_script_is_packaged() -> None:
    """抖音兜底脚本是运行时硬依赖，必须留在允许列表里。"""
    assert "douyin_record.py" in _scripts_resource()["filter"]

    douyin = (ROOT / "lsc/platforms/douyin.py").read_text(encoding="utf-8")
    assert '"scripts" / "douyin_record.py"' in douyin, (
        "douyin.py 的运行时脚本路径变了，请同步 verify 期望与打包白名单"
    )


def test_every_runtime_scripts_reference_is_packaged() -> None:
    """扫描 lsc/ 与 python-backend/ 里引用的 scripts/<name>.py，必须都在白名单内。"""
    allowed = set(_scripts_resource()["filter"])
    pattern = re.compile(r'"scripts"\s*/\s*"([A-Za-z0-9_]+\.py)"')

    referenced: dict[str, str] = {}
    for root in (ROOT / "lsc", ROOT / "python-backend"):
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for name in pattern.findall(text):
                referenced.setdefault(name, str(path.relative_to(ROOT)))

    missing = {name: where for name, where in referenced.items() if name not in allowed}
    assert not missing, (
        "下列脚本被运行时引用但不在打包白名单里（用户机器上会 FileNotFoundError）："
        + json.dumps(missing, ensure_ascii=False)
    )

# ── RISK-012：5 文件运行时模型白名单与 <= 20 MiB 预算 ───────────────────

EXPECTED_RUNTIME_MODELS = (
    "valorant_phase_v1.onnx",
    "valorant_phase_v1.json",
    "valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_phase_v1.onnx",
    "valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_phase_v1.json",
    "valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_marker_v1.onnx",
)
MODELS_BUDGET_BYTES = 20 * 1024 * 1024


def _models_resource() -> dict:
    for item in _package_json()["build"]["extraResources"]:
        if item.get("to") == "lsc/analyzer/models":
            return item
    raise AssertionError("extraResources 里没有 lsc/analyzer/models 白名单条目（RISK-012）")


def test_lsc_resource_excludes_all_analyzer_models_before_whitelist() -> None:
    """../lsc 整目录必须排除 analyzer/models/**，再由独立白名单条目重新包含。"""
    for item in _package_json()["build"]["extraResources"]:
        if item.get("from") == "../lsc":
            assert "!analyzer/models/**" in item["filter"]
            return
    raise AssertionError("找不到 ../lsc extraResources 条目")


def test_runtime_model_whitelist_is_exact_and_budgeted() -> None:
    resource = _models_resource()
    assert resource["from"] == "../lsc/analyzer/models"
    assert resource["filter"] == list(EXPECTED_RUNTIME_MODELS)
    assert all(not item.startswith("!") for item in resource["filter"])
    assert "**/*" not in resource["filter"]

    models_dir = ROOT / "lsc" / "analyzer" / "models"
    # 核心 POV 模型（2 文件）已入库；赛事融合模型（3 文件）位于 gitignored 本地权重目录，
    # 在本地打包机必须齐全，在干净 CI checkout 中允许缺席但白名单与预算仍严格校验。
    core_tracked = {"valorant_phase_v1.onnx", "valorant_phase_v1.json"}
    fused_dir_present = (
        models_dir / "valorant_phase_broadcast_finetune_v4_fused_20260907"
    ).is_dir()
    total = 0
    for rel in EXPECTED_RUNTIME_MODELS:
        path = models_dir / rel
        if rel in core_tracked or fused_dir_present:
            assert path.is_file(), f"白名单模型缺失：{rel}"
        if path.is_file():
            total += path.stat().st_size
    assert total <= MODELS_BUDGET_BYTES, (
        f"运行时模型总量 {total} 超过 20 MiB 预算（RISK-012）"
    )
    assert not any(
        "backups" in rel or rel.endswith(".bak") for rel in EXPECTED_RUNTIME_MODELS
    )
    # valorant_marker_v1.json 运行时不被 marker_roi_branch 读取（只读 .onnx）。
    assert "valorant_marker_v1.json" not in EXPECTED_RUNTIME_MODELS


def test_verify_artifact_enforces_model_whitelist_and_budget() -> None:
    script = (ELECTRON / "scripts" / "verify-artifact.mjs").read_text(encoding="utf-8")
    assert "REQUIRED_MODEL_FILES" in script
    assert "MODELS_SIZE_BUDGET_BYTES" in script
    assert "20 * 1024 * 1024" in script
    assert "lsc/analyzer/models" in script
    for rel in EXPECTED_RUNTIME_MODELS:
        assert rel in script, f"verify-artifact.mjs 没有校验运行时模型 {rel}"
    assert "process.exit(1)" in script
