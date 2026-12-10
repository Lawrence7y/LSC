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
