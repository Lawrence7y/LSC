"""前后端导出预设逐字段一致性守卫（PR-2.4 / EXP-01）。

背景：导出请求只发 `preset_id`，真正生效的参数在后端
`export_handlers._get_export_preset`；前端 `exportPresets.ts` 是展示层镜像。
两边一旦漂移，用户看到的画幅/帧率与实际导出的不是一回事（2026-10-19 曾出现
"前端说软编、后端默认 nvenc"的反向漂移）。

为什么用"Python 读 TS 字面量"而不是共享常量：
- 共享常量需要后端在运行时吐 JSON 或前端 import Python —— 都是为测试改产品结构；
- 现有 TS 结构是稳定的展示数据（无嵌套对象、无计算），正则解析足够；
- **形状变化必须显式报错**：解析不到数组/字段时本文件直接给出可操作的
  AssertionError（提示更新解析器），不会静默跳过任何预设或字段。
"""
from __future__ import annotations

import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_backend_dir = os.path.join(ROOT, "python-backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

import handlers.export_handlers as eh  # noqa: E402

_FRONTEND_PRESETS = os.path.join(
    ROOT, "lsc-electron", "src", "services", "exportPresets.ts",
)

#: 前端 ExportPreset 与后端预设 dict 共有的字段（resolution_mode/codec_preference
#: 是后端执行语义，前端不展示，不参与比对）。
_COMPARED_FIELDS = (
    "crf", "resolution", "framerate", "codec", "vertical_crop", "audio_bitrate",
)

_ENTRY_RE = re.compile(
    r"\{\s*\n\s*id:\s*'([^']+)',(?P<body>.*?)\n  \}",
    re.S,
)


def _parse_ts_presets(source: str) -> dict[str, dict]:
    """把 exportPresets.ts 的 EXPORT_PRESETS 数组解析成 id → 字段 dict。"""
    marker = "export const EXPORT_PRESETS: ExportPreset[] = ["
    if marker not in source:
        raise AssertionError(
            "exportPresets.ts 中找不到 'export const EXPORT_PRESETS: ExportPreset[] = ['；"
            "若数组声明形状变了，请同步更新本解析器（不允许静默跳过）",
        )
    block = source.split(marker, 1)[1]
    entries = list(_ENTRY_RE.finditer(block))
    if not entries:
        raise AssertionError(
            "exportPresets.ts 的 EXPORT_PRESETS 里解析不到任何 { id: '...', ... } 条目；"
            "若对象写法变了，请同步更新本解析器（不允许静默跳过）",
        )

    def _field_str(body: str, field: str, preset_id: str) -> str:
        m = re.search(rf"\b{field}:\s*'([^']*)'", body)
        if not m:
            raise AssertionError(
                f"前端预设 {preset_id!r} 缺少字符串字段 {field!r}；"
                "若字段改名/删除，请同步本守卫与后端预设表",
            )
        return m.group(1)

    def _field_num(body: str, field: str, preset_id: str) -> float:
        m = re.search(rf"\b{field}:\s*(-?\d+(?:\.\d+)?)", body)
        if not m:
            raise AssertionError(
                f"前端预设 {preset_id!r} 缺少数字字段 {field!r}；请同步本守卫与后端预设表",
            )
        return float(m.group(1))

    def _field_bool(body: str, field: str, preset_id: str) -> bool:
        m = re.search(rf"\b{field}:\s*(true|false)", body)
        if not m:
            raise AssertionError(
                f"前端预设 {preset_id!r} 缺少布尔字段 {field!r}；请同步本守卫与后端预设表",
            )
        return m.group(1) == "true"

    parsed: dict[str, dict] = {}
    for entry in entries:
        preset_id = entry.group(1)
        body = entry.group("body")
        parsed[preset_id] = {
            "crf": _field_num(body, "crf", preset_id),
            "resolution": _field_str(body, "resolution", preset_id),
            "framerate": _field_str(body, "framerate", preset_id),
            "codec": _field_str(body, "codec", preset_id),
            "vertical_crop": _field_bool(body, "vertical_crop", preset_id),
            "audio_bitrate": _field_str(body, "audio_bitrate", preset_id),
        }
    return parsed


@pytest.fixture(scope="module")
def frontend_presets() -> dict[str, dict]:
    assert os.path.isfile(_FRONTEND_PRESETS), f"缺少前端预设文件: {_FRONTEND_PRESETS}"
    with open(_FRONTEND_PRESETS, encoding="utf-8") as fh:
        source = fh.read()
    return _parse_ts_presets(source)


def test_frontend_and_backend_have_same_preset_ids(frontend_presets):
    backend_ids = {
        pid for pid in ("douyin_vertical", "bilibili_horizontal", "original",
                        "high_quality", "small_file")
        if eh._get_export_preset(pid, lambda: {}) is not None  # noqa: SLF001
    }
    assert set(frontend_presets) == backend_ids, (
        "前后端预设 id 集合不一致（新增/删除预设必须两边同步）："
        f"frontend={sorted(frontend_presets)} backend={sorted(backend_ids)}"
    )


@pytest.mark.parametrize(
    "preset_id",
    ["douyin_vertical", "bilibili_horizontal", "original", "high_quality", "small_file"],
)
def test_frontend_preset_matches_backend_field_by_field(frontend_presets, preset_id):
    backend = eh._get_export_preset(preset_id, lambda: {})  # noqa: SLF001
    assert backend is not None, f"后端缺少内置预设 {preset_id}"
    frontend = frontend_presets[preset_id]

    mismatches: list[str] = []
    for field in _COMPARED_FIELDS:
        expected = backend.get(field)
        actual = frontend[field]
        # crf 在后端是 int，前端解析成 float；按数值比较
        equal = (
            abs(float(expected) - float(actual)) < 1e-9
            if field == "crf"
            else expected == actual
        )
        if not equal:
            mismatches.append(f"  {field}: backend={expected!r} frontend={actual!r}")
    assert not mismatches, (
        f"预设 {preset_id} 前后端参数漂移（前端仅展示，后端才是实际导出参数）：\n"
        + "\n".join(mismatches)
    )
