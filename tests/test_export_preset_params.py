"""PR-2.4 EXP-01：内置导出预设参数（B站横屏不放大 / auto / small_file HEVC→H.264）。

这些用例守的是「预设表 → ExportProfile → 滤镜链」的**接线**，而不只是断言字典常量：
- 预设表（`lsc.exporter.profile.BUILTIN_EXPORT_PRESETS`）里的
  `resolution_mode`/`codec_preference` 要真的被 `build_export_profile`
  （S-06 之后的唯一构建入口）消费；
- 「绝不放大」不是滤镜字符串，而是 `_optimize_profile_filters` 在探测到源尺寸后
  **移除 scale**，所以必须单独覆盖滤镜链这一层。
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_backend_dir = os.path.join(ROOT, "python-backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

import handlers.export_handlers as eh  # noqa: E402

from lsc.config import ExportProfile  # noqa: E402
from lsc.exporter import profile as export_profile  # noqa: E402
from lsc.exporter.clip import ClipExporter  # noqa: E402
from lsc.utils import encoder_caps  # noqa: E402


def _preset(preset_id: str) -> dict:
    preset = export_profile.get_export_preset(preset_id, lambda: {})
    assert preset is not None, f"内置预设缺失: {preset_id}"
    return preset


# ───────────────────────── 预设表（声明层） ─────────────────────────


class TestPresetTable:
    def test_bilibili_horizontal_is_upper_bound_mode(self):
        """B站横屏：1920x1080 是上界，不是强制输出尺寸。"""
        preset = _preset("bilibili_horizontal")
        assert preset["resolution"] == "1920:1080"
        assert preset["resolution_mode"] == "max"

    def test_only_bilibili_horizontal_uses_max_mode(self):
        """抖音竖屏等既定输出尺寸必须保持 exact（否则竖屏导出会退化成不放大）。"""
        for preset_id in ("douyin_vertical", "original", "high_quality", "small_file"):
            assert _preset(preset_id).get("resolution_mode", "exact") == "exact", preset_id

    def test_high_quality_keeps_source_framerate(self):
        """旧值 '60' 会把 30fps 源重复帧到 60（实测 nb_frames 60→120）。"""
        assert _preset("high_quality")["framerate"] == "原画"

    def test_codec_intent_is_auto_except_original(self):
        """预设不再写死 NVENC：解析收敛到 encoder_caps.resolve_encoder。"""
        for preset_id in ("douyin_vertical", "bilibili_horizontal", "high_quality", "small_file"):
            assert _preset(preset_id)["codec"] == "auto", preset_id
        assert _preset("original")["codec"] == "copy"

    def test_small_file_declares_hevc_preference(self):
        assert _preset("small_file")["codec_preference"] == "hevc"


# ─────────────────── 活路径：预设 → ExportProfile（接线层） ───────────────────


class _FakeServer:
    def __init__(self) -> None:
        self.handlers: dict = {}

    def on(self, name, *args, **kwargs):
        def _deco(fn):
            self.handlers[name] = fn
            return fn

        return _deco

    async def broadcast(self, *args, **kwargs):
        return None


class _FakeManager:
    """只实现导出链用到的接口；start_export 按真实现的回调契约同步收口。"""

    def __init__(self, room) -> None:
        self.room = room
        self.started: list[dict] = []
        self.cancelled: list[str] = []

    def get_room(self, room_id):
        return self.room if room_id == self.room.room_id else None

    def call(self, fn):
        return fn()

    def cancel_export(self, clip_id):
        self.cancelled.append(clip_id)
        return True

    def start_export(self, room_id, start, end, **kwargs):
        self.started.append({"room_id": room_id, "start": start, "end": end, **kwargs})
        kwargs["on_done"](True, "D:/out/clip.mp4", "", 1.0, "D:/out/clip.jpg")
        return "clip-1"


@pytest.fixture()
def preset_env(tmp_path, monkeypatch):
    """注册真实 export handlers，返回能捕获 manager.start_export(profile=...) 的环境。"""
    room = SimpleNamespace(
        room_id="r1",
        streamer_name="主播",
        stream_title="",
        content_offset=0.0,
        mark_in_wallclock=None,
        mark_out_wallclock=None,
        recording_start_mono=1000.0,
        recording_media_start_mono=1000.0,
        output_bundle_dir="",
        controller=None,
    )
    server = _FakeServer()
    manager = _FakeManager(room)
    settings = {
        "output_dir": str(tmp_path), "encoder": "H.264 CPU", "crf": 21,
        "framerate": "30", "resolution": "", "bitrate": 8000, "audio_bitrate": "128k",
    }
    eh.register_export_handlers(
        server,
        bridge=SimpleNamespace(manager=manager, queue_broadcast=lambda msg: None),
        manager=manager,
        bridge_executor=None,
        load_settings=lambda: dict(settings),
        expand_user_path=lambda p: p,
    )
    encoder_caps.reset_cache()
    yield {"server": server, "manager": manager}
    for worker in list(eh._EXPORT_WORKERS):
        worker.cancel()
    eh._EXPORT_WORKERS.clear()
    eh._export_queue = None
    eh._export_semaphore = asyncio.Semaphore(2)
    eh._export_semaphore_limit = 2
    eh._export_job_states.clear()
    eh.export_jobs.clear()
    eh._export_cancelled_jobs.clear()
    eh._reset_export_batch(0, "")
    eh._ctx = None
    eh._queue_export_fn = None
    encoder_caps.reset_cache()


_JOB_COUNTER = {"n": 0}


def _profile_for_preset(env, preset_id: str) -> ExportProfile:
    """走真实 export_clip handler → queue_export → _build_export_profile，取回 profile。"""
    _JOB_COUNTER["n"] += 1
    job_id = f"j-preset-{_JOB_COUNTER['n']}"

    async def _drive():
        payload = {
            "room_id": "r1", "start": 10.0, "end": 20.0, "label": "clip",
            "mark_in_wallclock": 1010.0, "mark_out_wallclock": 1020.0,
            "recording_media_start_mono": 1000.0, "job_id": job_id,
            "preset_id": preset_id,
        }
        response = await env["server"].handlers["export_clip"](payload)
        assert response.get("success") is True, response
        for _ in range(600):
            states = eh._get_export_job_states([job_id])
            if states and states[0].get("status") in ("completed", "failed"):
                break
            await asyncio.sleep(0.005)

    asyncio.run(_drive())
    started = env["manager"].started[-1]
    profile = started["profile"]
    assert isinstance(profile, ExportProfile)
    return profile


class TestProfileFromPreset:
    def test_bilibili_horizontal_profile_is_max_mode(self, preset_env):
        profile = _profile_for_preset(preset_env, "bilibili_horizontal")
        assert profile.resolution == "1920x1080"
        assert profile.resolution_mode == "max"
        assert profile.fps == pytest.approx(30.0)

    def test_high_quality_profile_keeps_source_fps(self, preset_env):
        profile = _profile_for_preset(preset_env, "high_quality")
        assert profile.fps == 0.0

    def test_small_file_falls_back_to_h264_when_hevc_unavailable(self, preset_env, monkeypatch):
        """EXP-01：hevc_nvenc 不可用时 small_file 必须落 libx264，而不是 libx265。"""
        monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda enc: False)
        encoder_caps.reset_cache()

        profile = _profile_for_preset(preset_env, "small_file")

        assert profile.codec == "libx264", profile.codec
        assert profile.codec != "libx265"
        assert "libx264" in profile.codec_reason

    def test_small_file_uses_hevc_when_available(self, preset_env, monkeypatch):
        monkeypatch.setattr(
            encoder_caps, "_probe_hardware_encoder", lambda enc: enc == "hevc_nvenc",
        )
        encoder_caps.reset_cache()

        profile = _profile_for_preset(preset_env, "small_file")

        assert profile.codec == "hevc_nvenc"


# ─────────── 无预设轨迹：沿 settings，不读盘、不改写用户设置（S-06） ───────────


class TestNoPresetTrajectory:
    """没有 ``preset_id`` 时必须完全沿 settings 轨迹（历史行为，逐条锁住）。"""

    def test_settings_values_pass_through_unchanged(self):
        settings = {
            "encoder": "H.264 CPU", "crf": 21, "framerate": "30",
            "resolution": "", "bitrate": 8000, "audio_bitrate": "128k",
            "param_mode": "CRF 质量",
        }
        snapshot = dict(settings)

        profile = export_profile.build_export_profile(settings, load_settings=lambda: {})

        assert profile.crf == 21
        assert profile.fps == pytest.approx(30.0)
        assert profile.resolution == ""
        assert profile.video_bitrate == "8000k"
        assert profile.rate_mode == "crf"
        assert profile.vertical_crop is False
        assert profile.resolution_mode == "exact"
        assert settings == snapshot, "构建 profile 不得改写用户设置"

    def test_legacy_saved_recording_encoder_is_honoured_not_overwritten(self, monkeypatch):
        """旧版本保存的录制编码器原样进入解析器，不被改写成新默认值。

        S-14 把**新安装默认**改成 ``copy``，但老用户的 ``settings['encoder']``
        不得被本模块或默认值覆盖 —— 只在 ``resolve_encoder`` 里运行时回落。
        """
        seen: list[tuple] = []

        def _fake_resolve(encoder, preference=None):
            seen.append((encoder, preference))
            return "libx264", ""

        monkeypatch.setattr(export_profile, "resolve_encoder", _fake_resolve)

        profile = export_profile.build_export_profile(
            {"encoder": "libx265", "crf": 23}, load_settings=lambda: {},
        )

        assert seen == [("libx265", None)], "用户保存的编码器必须原样交给唯一 resolver"
        assert profile.codec == "libx264"

    def test_missing_encoder_key_falls_back_without_touching_settings(self, monkeypatch):
        seen: list[str] = []
        monkeypatch.setattr(
            export_profile, "resolve_encoder",
            lambda encoder, preference=None: (seen.append(encoder), ("h264_nvenc", ""))[1],
        )

        export_profile.build_export_profile({}, load_settings=lambda: {})

        assert seen == ["h264_nvenc"], "缺键时才用构造点默认，且不写回 settings"

    def test_preset_overrides_only_declared_fields(self):
        settings = {"encoder": "libx264", "crf": 30, "bitrate": 4000, "param_mode": "码率限制"}

        profile = export_profile.build_export_profile(
            settings, "high_quality", load_settings=lambda: {},
        )

        assert profile.crf == 18, "预设显式字段覆盖 settings"
        assert profile.video_bitrate == "4000k", "码率未被预设声明，沿 settings"
        assert profile.rate_mode == "bitrate", "rate_mode 只由 settings.param_mode 决定"

    def test_colon_resolution_is_normalised_to_x(self):
        profile = export_profile.build_export_profile(
            {"resolution": "1920:1080"}, load_settings=lambda: {},
        )
        assert profile.resolution == "1920x1080"

    def test_original_resolution_and_custom_bitrate_are_supported(self):
        profile = export_profile.build_export_profile(
            {"encoder": "copy", "resolution": "原画", "param_mode": "自定义码率"},
            load_settings=lambda: {},
        )
        assert profile.ffmpeg_filter_args() == []
        assert profile.rate_mode == "bitrate"

    def test_invalid_crf_falls_back_to_23(self):
        profile = export_profile.build_export_profile(
            {"crf": "abc"}, load_settings=lambda: {},
        )
        assert profile.crf == 23


class TestSingleSourceOfTruth:
    """S-06/S-07 收口守卫：预设表与构建逻辑只在一处。"""

    def test_handler_has_no_duplicate_preset_table_or_codec_map(self):
        import inspect

        handler_src = inspect.getsource(eh)
        assert "douyin_vertical" not in handler_src, "预设表不得再内联在 handler"
        assert "codec_map" not in handler_src, "不得再引入第二份 codec 映射"
        # 编码器解析只允许在 profile 模块里出现
        assert "resolve_encoder(" not in handler_src, (
            "handler 不得自行解析编码器；唯一 resolver 在 lsc/exporter/profile.py"
        )

    def test_profile_module_is_the_only_builder(self):
        import inspect

        src = inspect.getsource(export_profile)
        assert "def build_export_profile(" in src
        assert "def get_export_preset(" in src
        # 唯一 resolver：本模块只允许**调用**一次（导入语句不计入）
        assert src.count("resolve_encoder(") == 1, (
            "profile 模块应只有一次 resolve_encoder 调用；"
            "多出调用点意味着又出现了一份编码器解析口径"
        )


# ─────────────────── 「绝不放大」：_optimize_profile_filters 滤镜链 ───────────────────


class TestMaxModeFilterChain:
    @staticmethod
    def _exporter(monkeypatch, sample_config, src_res, src_fps=30.0):
        exporter = ClipExporter(sample_config)
        monkeypatch.setattr(
            exporter, "_probe_source_video", lambda _path: (src_res, src_fps),
        )
        return exporter

    def test_720p_source_never_upscaled_to_1080p(self, monkeypatch, sample_config):
        """720p 源 + B站横屏上界模式：scale 必须被移除，滤镜链不含 scale。"""
        exporter = self._exporter(monkeypatch, sample_config, (1280, 720))
        profile = ExportProfile(
            codec="libx264", crf=23, resolution="1920x1080", fps=30.0,
            resolution_mode="max",
        )

        optimized = exporter._optimize_profile_filters(profile, "video.mp4")  # noqa: SLF001

        assert optimized.resolution == ""
        assert optimized.ffmpeg_filter_args() == []
        assert optimized.resolution_mode == "max"  # 语义透传不得丢

    def test_1080p_source_keeps_target_size(self, monkeypatch, sample_config):
        exporter = self._exporter(monkeypatch, sample_config, (1920, 1080))
        profile = ExportProfile(
            codec="libx264", crf=23, resolution="1920x1080", fps=30.0,
            resolution_mode="max",
        )

        optimized = exporter._optimize_profile_filters(profile, "video.mp4")  # noqa: SLF001

        assert optimized.resolution == ""

    def test_4k_source_is_downscaled(self, monkeypatch, sample_config):
        exporter = self._exporter(monkeypatch, sample_config, (3840, 2160))
        profile = ExportProfile(
            codec="libx264", crf=23, resolution="1920x1080", fps=30.0,
            resolution_mode="max",
        )

        optimized = exporter._optimize_profile_filters(profile, "video.mp4")  # noqa: SLF001

        assert optimized.resolution == "1920x1080"
        assert "force_original_aspect_ratio=decrease" in optimized.ffmpeg_filter_args()[1]

    def test_cross_dimension_preserves_aspect_ratio_with_padding(self, monkeypatch, sample_config):
        """一维超出目标时等比缩小，并补足画布尺寸。"""
        exporter = self._exporter(monkeypatch, sample_config, (2560, 720))
        profile = ExportProfile(
            codec="libx264", crf=23, resolution="1920x1080", fps=30.0,
            resolution_mode="max",
        )

        optimized = exporter._optimize_profile_filters(profile, "video.mp4")  # noqa: SLF001

        assert optimized.resolution == "1920x1080"
        filters = optimized.ffmpeg_filter_args()[1]
        assert "min(iw,1920)" in filters
        assert "pad=1920:1080" in filters

    def test_exact_mode_keeps_upscale_behaviour(self, monkeypatch, sample_config):
        """exact 语义（抖音竖屏等既定输出尺寸）不受本 PR 影响。"""
        exporter = self._exporter(monkeypatch, sample_config, (1280, 720))
        profile = ExportProfile(
            codec="libx264", crf=23, resolution="1920x1080", fps=30.0,
            resolution_mode="exact",
        )

        optimized = exporter._optimize_profile_filters(profile, "video.mp4")  # noqa: SLF001

        assert optimized.resolution == "1920x1080"


def test_export_profile_rejects_unknown_resolution_mode(monkeypatch):
    """字段只做合法性校验，不做任何探测（构造期严禁探测）。"""
    profile = ExportProfile(codec="libx264", resolution_mode="bogus")
    assert profile.resolution_mode == "exact"
