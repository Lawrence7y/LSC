"""阶段 5 · S-13 平台分级 / S-16 设置项精简。"""
from __future__ import annotations

from pathlib import Path

from lsc.platforms.capabilities import (
    STABLE_SUPPORT_LEVELS,
    is_experimental_platform,
    support_level_for,
)

ROOT = Path(__file__).resolve().parents[1]


# ── S-13 平台分级（决策 D-02）────────────────────────────────────────


def test_stable_platforms_are_the_five_advertised_ones() -> None:
    """正式支持 = 抖音 / B站 / 虎牙 / 斗鱼 / 直链。"""
    for platform in ("douyin", "bilibili", "huya", "douyu", "direct"):
        assert support_level_for(platform) == "STABLE", platform
        assert is_experimental_platform(platform) is False


def test_other_platforms_are_experimental() -> None:
    """快手 / 小红书 / 微博 / 通用页面为实验性：**不删代码**，只是提示。"""
    for platform in ("kuaishou", "xiaohongshu", "weibo", "generic"):
        assert support_level_for(platform) == "EXPERIMENTAL", platform
        assert is_experimental_platform(platform) is True


def test_unknown_platform_defaults_to_experimental() -> None:
    """没声明 capabilities 的平台按实验性处理 —— 宁可多提示。"""
    assert support_level_for("no_such_platform") == "EXPERIMENTAL"
    assert support_level_for("") == "EXPERIMENTAL"


def test_experimental_adapters_still_exist() -> None:
    """分级不等于删除：实验性平台的适配器必须仍在注册表里。"""
    from lsc.platforms.registry import _DEFAULT_ADAPTERS

    names = {a.platform for a in _DEFAULT_ADAPTERS}
    for platform in ("kuaishou", "xiaohongshu", "weibo"):
        assert platform in names, f"{platform} 适配器被误删"


def test_add_room_response_carries_support_level() -> None:
    """添加房间时后端要告知前端该平台是正式还是实验性。

    MNT-01（2026-11-04）：`add_room` 迁到 room_lifecycle_handlers.py，
    **判据不变**（响应里必须带 support_level，且来自 support_level_for），
    只换查找位置。
    """
    text = (ROOT / "python-backend" / "handlers" / "room_lifecycle_handlers.py").read_text(
        encoding="utf-8"
    )
    assert "'support_level': support_level" in text
    assert "support_level_for(" in text


def test_frontend_warns_on_experimental_platform() -> None:
    hook = (ROOT / "lsc-electron" / "src" / "hooks" / "useAddRoom.ts").read_text(encoding="utf-8")
    assert "EXPERIMENTAL" in hook
    assert "实验性支持" in hook


def test_stable_support_level_constant() -> None:
    assert "STABLE" in STABLE_SUPPORT_LEVELS
    assert "EXPERIMENTAL" not in STABLE_SUPPORT_LEVELS


# ── S-16 设置项精简 ─────────────────────────────────────────────────


def test_ocr_accel_default_is_auto() -> None:
    """默认改为 auto（探测最快可用）。

    旧默认 `dml` 是 DirectML —— 在非 Windows / 无 GPU 机器上是无效默认值，
    用户看到的「推荐 DirectML」在其机器上根本不成立。
    """
    from handlers.room_handler import _normalize_settings_ocr_accel

    assert _normalize_settings_ocr_accel({})["ocr_accel"] == "auto"


def test_ocr_accel_normalizer_still_accepts_explicit_values() -> None:
    from handlers.room_handler import _normalize_settings_ocr_accel

    for value in ("dml", "cuda", "cpu", "auto"):
        assert _normalize_settings_ocr_accel({"ocr_accel": value})["ocr_accel"] == value
    # 非法值仍回退 auto
    assert _normalize_settings_ocr_accel({"ocr_accel": "bogus"})["ocr_accel"] == "auto"


def test_no_dml_default_left_in_backend() -> None:
    text = (ROOT / "python-backend" / "handlers" / "room_handler.py").read_text(encoding="utf-8")
    assert "'ocr_accel': 'dml'" not in text
    assert "get('ocr_accel', 'dml')" not in text


def test_settings_ui_hides_directml_off_windows() -> None:
    """DirectML 是 Windows 专有后端，非 Windows 上应隐藏而不是列出来再失败。"""
    ui = (ROOT / "lsc-electron" / "src" / "pages" / "Settings" / "index.tsx").read_text(encoding="utf-8")
    assert "isWindows" in ui
    assert "...(isWindows ? [{ value: 'dml'" in ui
    # 默认值跟随 auto
    assert "settings.ocr_accel || 'auto'" in ui
