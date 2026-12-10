"""settings.json 损坏时的 .bak 恢复回归测试（NEW-02）。

背景（2026-10-19 实测，Lead 复核）：
`SETTINGS_FILE` 是 `os.path.join(...)` 出来的 **str**（room_handler.py 顶部定义），
而旧实现在 load_settings 的恢复分支里写的是 pathlib 的
`SETTINGS_FILE.with_suffix(SETTINGS_FILE.suffix + '.bak')` —— 对 str 调用必然抛
AttributeError，且被同一分支的 `except Exception` 吞掉。净效果是：
**settings.json 损坏时 .bak 恢复路径从未生效，用户的设置被静默丢弃并回落默认值。**

这里锁住修复后的契约：坏 JSON + 合法 .bak ⇒ 用 .bak；.bak 也坏 ⇒ 回落默认值且不抛。
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_backend_dir = os.path.join(os.path.dirname(__file__), "..", "python-backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from handlers import room_handler as rh


@pytest.fixture()
def settings_dir(tmp_path, monkeypatch):
    """把 SETTINGS_FILE 指向临时目录，并清空 load_settings 的模块级缓存。

    缓存三件套必须一起置空：只清 _settings_cache 而留 _settings_cache_mtime
    会让「mtime 相等」捷径命中脏缓存，用例之间互相污染（与既有用例同惯例）。
    """
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(rh, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(rh, "_settings_cache", None)
    monkeypatch.setattr(rh, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(rh, "_settings_cache_time", 0.0)
    return tmp_path


def test_load_settings_recovers_from_bak(settings_dir) -> None:
    """settings.json 是坏 JSON、同目录有合法 .bak ⇒ 返回 .bak 内容（不是默认值）。"""
    settings_file = settings_dir / "settings.json"
    bak_file = settings_dir / "settings.json.bak"

    settings_file.write_text("{ this is not valid json", encoding="utf-8")
    restored = {
        "output_dir": os.path.join(str(settings_dir), "recovered-output"),
        "encoder": "libx264",
        "crf": 30,
    }
    bak_file.write_text(json.dumps(restored), encoding="utf-8")

    loaded = rh.load_settings()

    assert loaded["output_dir"] == restored["output_dir"], (
        "坏 settings.json 必须从 .bak 恢复；拿到默认值说明恢复路径又被打断了"
    )
    assert loaded["encoder"] == "libx264"
    assert loaded["crf"] == 30
    # 防"恰好等于默认值"的假阳性：默认 output_dir 是 ~/LSC/output，与此处不同。
    assert loaded["output_dir"] != os.path.join(os.path.expanduser("~"), "LSC", "output")


def test_load_settings_falls_back_to_defaults_when_bak_also_broken(settings_dir) -> None:
    """.bak 也是坏 JSON ⇒ 回落默认值且不抛异常（旧行为不得回归成崩溃）。"""
    settings_file = settings_dir / "settings.json"
    bak_file = settings_dir / "settings.json.bak"

    settings_file.write_text("{ broken", encoding="utf-8")
    bak_file.write_text("also broken json !!!", encoding="utf-8")

    loaded = rh.load_settings()

    assert loaded is not None
    assert loaded["output_dir"] == os.path.join(os.path.expanduser("~"), "LSC", "output")
    # PR-2.3 / S-14：坏文件 ⇒ 默认值；新安装默认录制编码器是 `copy`（原画直拷）。
    # 注意：这里测的是**兜底默认**，与"老 settings.json 缺 encoder 键"的推断无关
    # （后者见 tests/test_recording_default_copy.py）。
    assert loaded["encoder"] == "copy"
