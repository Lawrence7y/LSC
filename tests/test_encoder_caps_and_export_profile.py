"""阶段 2 · 统一编码器探测与导出 profile（BUG-04 / BUG-05 / EXP-01 / S-07）。

三条不变量：

1. **所有编码入口走同一个解析器**：`resolve_encoder` 返回的 `actual` 必须是
   本机**实测可用**的编码器，回落时必须给出理由。
2. **两份重复实现已消失**：`export_handlers` 与 `room_handler` 共用
   `lsc.exporter.profile`，不再各自维护 codec_map 与预设表。
3. **预设参数不再写死 NVENC、不再放大、不再强改帧率**（EXP-01）。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from lsc.exporter import profile as profile_mod
from lsc.utils import encoder_caps as caps

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    caps.reset_probe_cache()
    yield
    caps.reset_probe_cache()


def _settings(**over) -> dict:
    base = {
        "encoder": "auto",
        "crf": 23,
        "bitrate": "8000",
        "param_mode": "CRF 质量",
        "audio_bitrate": "128k",
    }
    base.update(over)
    return base


def _no_settings():
    return {}


# ── 1. 编码器名归一与回落 ───────────────────────────────────────────


@pytest.mark.parametrize("raw,expected", [
    ("H.264 NVENC", "h264_nvenc"),
    ("H.264 CPU", "libx264"),
    ("Copy", "copy"),
    ("copy", "copy"),
    ("自动", "auto"),
    ("", "auto"),
    (None, "auto"),
    ("h264_qsv", "h264_qsv"),
    ("H264_QSV", "h264_qsv"),
])
def test_normalize_encoder_name(raw, expected) -> None:
    assert caps.normalize_encoder_name(raw) == expected


def test_resolve_encoder_falls_back_with_reason(monkeypatch) -> None:
    """首选不可用时必须回落到**同 codec** 的软件编码器，并给出理由。"""
    monkeypatch.setattr(caps, "is_encoder_available", lambda name, **_kw: False)
    res = caps.resolve_encoder("h264_qsv")
    assert res.actual == "libx264"
    assert res.fell_back is True
    assert "QSV" in res.reason


def test_resolve_encoder_hevc_falls_back_to_libx265(monkeypatch) -> None:
    monkeypatch.setattr(caps, "is_encoder_available", lambda name, **_kw: False)
    res = caps.resolve_encoder("hevc_nvenc")
    assert res.actual == "libx265"


def test_resolve_encoder_keeps_available_choice(monkeypatch) -> None:
    monkeypatch.setattr(
        caps, "is_encoder_available", lambda name, **_kw: name == "h264_amf"
    )
    res = caps.resolve_encoder("h264_amf")
    assert res.actual == "h264_amf"
    assert res.fell_back is False
    assert res.reason == ""


def test_resolve_encoder_auto_is_not_a_fallback(monkeypatch) -> None:
    """auto 的含义就是"由探测决定"，落到 libx264 也是正常结果。"""
    monkeypatch.setattr(caps, "is_encoder_available", lambda name, **_kw: False)
    res = caps.resolve_encoder("auto")
    assert res.actual == "libx264"
    assert res.fell_back is False


def test_resolve_encoder_unknown_name_falls_back(monkeypatch) -> None:
    monkeypatch.setattr(caps, "is_encoder_available", lambda name, **_kw: True)
    res = caps.resolve_encoder("totally_bogus")
    assert res.actual == "libx264"
    assert res.fell_back is True


def test_copy_is_always_available() -> None:
    res = caps.resolve_encoder("copy")
    assert res.actual == "copy"
    assert caps.is_encoder_available("copy") is True


def test_hardware_encoders_require_real_probe(monkeypatch) -> None:
    """出现在 `-encoders` 里 ≠ 能用：h264_qsv 在无 Intel GPU 的机器上必失败。"""
    monkeypatch.setattr(caps, "_list_encoders", lambda _ff: {"h264_qsv"})
    monkeypatch.setattr(caps, "_probe_hardware_encoder", lambda _ff, _enc: False)
    assert caps.is_encoder_available("h264_qsv") is False

    # 结论是进程级缓存的：换探测结果必须同时清缓存，否则读到的还是上一次
    caps.reset_probe_cache()
    monkeypatch.setattr(caps, "_list_encoders", lambda _ff: {"h264_qsv"})
    monkeypatch.setattr(caps, "_probe_hardware_encoder", lambda _ff, _enc: True)
    assert caps.is_encoder_available("h264_qsv") is True


def test_probe_result_is_cached(monkeypatch) -> None:
    calls: list[str] = []

    def fake_probe(_ff, enc):
        calls.append(enc)
        return True

    monkeypatch.setattr(caps, "_list_encoders", lambda _ff: {"h264_nvenc"})
    monkeypatch.setattr(caps, "_probe_hardware_encoder", fake_probe)
    assert caps.is_encoder_available("h264_nvenc") is True
    assert caps.is_encoder_available("h264_nvenc") is True
    assert len(calls) == 1, "探测结果必须缓存：每路导出重试一次注定失败的硬件初始化代价很高"


# ── 2. 两份实现已合并 ────────────────────────────────────────────────


def test_no_duplicate_codec_maps_remain() -> None:
    """codec_map 现在只存在于 encoder_caps 概念里；两份旧字典必须消失。"""
    for rel in ("python-backend/handlers/export_handlers.py",
                "python-backend/handlers/room_handler.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        # 允许出现在注释里提到它，但不允许有实际赋值
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert "codec_map = {" not in stripped, f"{rel} 仍有 codec_map 赋值"


def test_export_handlers_uses_shared_profile() -> None:
    text = (ROOT / "python-backend/handlers/export_handlers.py").read_text(encoding="utf-8")
    assert "_build_export_profile_shared" in text


def test_room_handler_has_no_own_profile_builder() -> None:
    """room_handler 里的同名构建函数曾是纯死代码（无调用点），已整体移除。

    导出 profile 只能有一个构建入口：`lsc.exporter.profile.build_export_profile`，
    经 `export_handlers._build_export_profile` 暴露给 WS 路径。
    """
    text = (ROOT / "python-backend/handlers/room_handler.py").read_text(encoding="utf-8")
    assert "def _build_export_profile" not in text
    assert "_build_export_profile_shared" not in text


def test_export_handlers_is_the_only_ws_profile_builder() -> None:
    text = (ROOT / "python-backend/handlers/export_handlers.py").read_text(encoding="utf-8")
    assert "def _build_export_profile" in text
    assert "_build_export_profile_shared" in text


def test_builtin_preset_tables_are_not_duplicated() -> None:
    """预设表只能有一份：两份旧表都写死 h264_nvenc，已漂移。"""
    for rel in ("python-backend/handlers/export_handlers.py",
                "python-backend/handlers/room_handler.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "'douyin_vertical': {" not in text, f"{rel} 仍有内联预设表"


# ── 3. 预设参数（EXP-01）────────────────────────────────────────────


def test_builtin_presets_do_not_hardcode_nvenc() -> None:
    for pid, cfg in profile_mod.builtin_presets().items():
        assert cfg["codec"] in ("auto", "copy"), f"预设 {pid} 写死了 {cfg['codec']}"


def test_original_preset_stays_copy() -> None:
    prof, reason = profile_mod.build_export_profile(
        _settings(), "original", load_settings=_no_settings
    )
    assert prof.codec == "copy"
    assert reason == ""
    # copy 模式不能带重编码参数
    assert prof.crf == 0
    assert prof.fps == 0.0
    assert prof.audio_bitrate == "copy"


def test_high_quality_preset_keeps_source_framerate() -> None:
    """旧值写死 60 fps，对 30fps 源会插帧。"""
    prof, _ = profile_mod.build_export_profile(
        _settings(), "high_quality", load_settings=_no_settings
    )
    assert prof.fps == 0.0, "预设不应强制改帧率"


def test_all_builtin_presets_keep_source_framerate() -> None:
    for pid in profile_mod.BUILTIN_PRESET_ORDER:
        prof, _ = profile_mod.build_export_profile(
            _settings(), pid, load_settings=_no_settings
        )
        assert prof.fps == 0.0, f"{pid} 强制改了帧率: {prof.fps}"


def test_small_file_preset_no_longer_requires_hevc_nvenc() -> None:
    cfg = profile_mod.builtin_presets()["small_file"]
    assert cfg["codec"] == "auto"


def test_bilibili_preset_targets_1080p() -> None:
    prof, _ = profile_mod.build_export_profile(
        _settings(), "bilibili_horizontal", load_settings=_no_settings
    )
    assert prof.resolution == "1920x1080"


def test_douyin_preset_is_vertical() -> None:
    prof, _ = profile_mod.build_export_profile(
        _settings(), "douyin_vertical", load_settings=_no_settings
    )
    assert prof.vertical_crop is True
    assert prof.resolution == "1080x1920"


def test_unknown_preset_falls_back_to_settings() -> None:
    prof, _ = profile_mod.build_export_profile(
        _settings(encoder="libx264", crf=30), "no_such_preset", load_settings=_no_settings
    )
    assert prof.codec == "libx264"
    assert prof.crf == 30


def test_custom_preset_takes_precedence() -> None:
    def load_settings():
        return {"appSettings": {"custom_export_presets": [
            {"id": "my_preset", "codec": "auto", "crf": 15, "resolution": "1280x720"},
        ]}}

    prof, _ = profile_mod.build_export_profile(_settings(), "my_preset", load_settings=load_settings)
    assert prof.crf == 15
    assert prof.resolution == "1280x720"


def test_resolution_colon_is_normalized_to_x() -> None:
    prof, _ = profile_mod.build_export_profile(
        _settings(resolution="1920:1080"), None, load_settings=_no_settings
    )
    assert prof.resolution == "1920x1080"


def test_fallback_reason_surfaces_through_profile(monkeypatch) -> None:
    """回落理由必须能从 build_export_profile 传出来，供 UI 显示。"""
    monkeypatch.setattr(caps, "is_encoder_available", lambda name, **_kw: False)
    _prof, reason = profile_mod.build_export_profile(
        _settings(encoder="h264_nvenc"), None, load_settings=_no_settings
    )
    assert reason and "NVENC" in reason


# ── 4. 不放大（EXP-01 的核心）────────────────────────────────────────


def _load_clip_module():
    path = ROOT / "lsc" / "exporter" / "clip.py"
    spec = importlib.util.spec_from_file_location("lsc_clip_profile_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("src,target,expect_empty", [
    ((1280, 720), "1920x1080", True),   # 源更小 → 不放大
    ((1920, 1080), "1920x1080", True),  # 完全相同 → 不加滤镜
    ((3840, 2160), "1920x1080", False),  # 源更大 → 缩小
    ((2560, 1080), "1920x1080", False),  # 宽超出
])
def test_no_upscale_in_export_profile(src, target, expect_empty) -> None:
    from lsc.config import ExportProfile

    clip_mod = _load_clip_module()
    exporter = object.__new__(clip_mod.ClipExporter)
    exporter._probe_source_video = lambda _p: (src, None)  # type: ignore[method-assign]

    prof = ExportProfile(codec="libx264", crf=23, resolution=target)
    out = exporter._optimize_profile_filters(prof, "dummy.mp4")

    if expect_empty:
        assert out.resolution == "", f"{src} -> {target} 不应缩放"
    else:
        assert out.resolution == target, f"{src} -> {target} 应缩放"


# ── 5. 默认值收敛（S-14 / BUG-06）───────────────────────────────────


def test_export_profile_default_codec_is_auto() -> None:
    """ExportProfile 默认不能写死 h264_nvenc：那是有 GPU 才成立的前提。"""
    from lsc.config import ExportProfile

    assert ExportProfile().codec == "auto"


def test_record_settings_default_encoder_is_copy() -> None:
    """录制默认直拷：零 CPU、零画质损失，与新手引导「保存原始流」一致。"""

    path = ROOT / "python-backend" / "handlers" / "room_handler.py"
    text = path.read_text(encoding="utf-8")
    # 默认设置块里出现 'encoder': 'copy'
    assert "'encoder': 'copy'" in text, "录制默认编码器应回到 copy（直拷）"
    assert "_DEFAULT_SETTINGS" in text or "def load_settings" in text


def test_preferred_hw_video_codec_uses_unified_probe(monkeypatch) -> None:
    """旧实现只看 NVENC；无 N 卡但有 AMF 的机器会被无谓地降到 CPU。"""
    import lsc.config as cfg_mod
    from lsc.utils import encoder_caps as _caps

    monkeypatch.setattr(_caps, "preferred_hardware_encoder", lambda: "h264_amf")
    assert cfg_mod.preferred_hw_video_codec() == "h264_amf"

    monkeypatch.setattr(_caps, "preferred_hardware_encoder", lambda: "libx264")
    assert cfg_mod.preferred_hw_video_codec() == "libx264"


# ── 6. ClipExporter 直调路径也解析编码器（BUG-04）───────────────────


def test_clip_exporter_resolves_auto_codec(monkeypatch, tmp_path) -> None:
    """把 `auto` 原样交给 FFmpeg 会得到 `Unknown encoder 'auto'`。

    直调路径此前完全没有可用性检查，这正是 BUG-04 的形态。
    这里驱动真实导出流程（源视频用 ffmpeg 生成），断言导出成功。

    ⚠️ 把 `auto` 钉到 **libx264**：本用例要验的是「auto 被解析」，
    不是「硬件编码器能跑」。不钉的话本机会解析到 h264_nvenc，全量并发
    （其他用例同时占 GPU）时 NVENC 初始化会失败，变成一条随机红的用例
    —— 那是测试环境争抢，不是产品缺陷。
    """
    pytest.importorskip("numpy")
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg 不可用")

    from lsc.utils import encoder_caps as _caps

    monkeypatch.setattr(_caps, "preferred_hardware_encoder", lambda: _caps.LIBX264)
    _caps.reset_probe_cache()

    from lsc.config import LscConfig
    from lsc.exporter.clip import ClipExporter

    source = tmp_path / "src.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "testsrc=duration=2:size=320x240:rate=25",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)],
        check=True, capture_output=True,
    )

    exporter = ClipExporter(LscConfig(ffmpeg_path=shutil.which("ffmpeg") or "ffmpeg"))
    result = exporter.export_clip(
        str(source), 0.5, 1.5, str(tmp_path / "out"),
        codec="auto", title="auto_codec",
    )
    assert result.success is True, f"auto 编码器未被解析: {result.error}"
