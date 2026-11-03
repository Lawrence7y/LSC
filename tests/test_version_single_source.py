"""ENG-02：版本号必须单一来源，三处一致。

历史问题：`lsc-electron/package.json=1.0.17`、`pyproject.toml=1.0.16`、
`package-lock.json=1.0.11` 曾经三处不同步，而旧的发布守卫只比 `package.json`，
所以「发版没同步」这件事不可见（lock 落后 6 个版本）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pyproject_version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"(.+?)"', text, re.M)
    assert m, "pyproject.toml 缺少 version"
    return m.group(1)


def _package_json_version() -> str:
    return json.loads((ROOT / "lsc-electron" / "package.json").read_text(encoding="utf-8"))["version"]


def _lockfile_version() -> str:
    lock = json.loads((ROOT / "lsc-electron" / "package-lock.json").read_text(encoding="utf-8"))
    # lockfileVersion 3 里根包版本在 packages[""]，老格式在顶层 version
    return lock.get("packages", {}).get("", {}).get("version") or lock.get("version", "")


def test_all_three_versions_match() -> None:
    versions = {
        "pyproject.toml": _pyproject_version(),
        "package.json": _package_json_version(),
        "package-lock.json": _lockfile_version(),
    }
    unique = set(versions.values())
    assert len(unique) == 1, f"版本号不一致: {versions}"


def test_version_has_no_prefix() -> None:
    """版本号本身不带 `v` 前缀 —— tag 才带（`v1.0.17`）。"""
    for value in (_pyproject_version(), _package_json_version()):
        assert not value.startswith("v"), value
