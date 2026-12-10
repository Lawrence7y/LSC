"""PR-2.3 回归：录制默认直拷（BUG-06 / S-14 / UI-05）。

要点（每条都对应一个真实缺陷，不是风格偏好）：

1. **新安装默认 `copy`**：`load_settings()` 在无 settings.json 时给 `copy`；
   `start_recording` handler 的编码器缺省值同源，不在 handler 里再写死 `h264_nvenc`。
2. **老设置不动**：已有 settings.json 里的 encoder 原样读；只有"缺 encoder 键"这种
   老配置才需要推断，且推断只写内存、不落盘。
3. **copy 与滤镜互斥**：`_build_encoder_args` 走 copy 时只能输出 `-c:v copy -c:a copy`，
   混入 `-crf`/`-pix_fmt`/`-c:a aac` 会让 FFmpeg 直接报错退出。
4. **回落可见**：orchestrator 把 (requested, active, reason) 写进 RoomSession，
   且 active 来自真正下发的编码器（不是用户选的那个）。
5. **能力表是对外协议**：`check_dependencies.dependencies.encoders` 的键与值形状被前端
   消费，reason 只能是稳定短码（`unavailable`），不能塞中文。
6. **跨重启不丢**：「实际用了哪个编码器」必须进 rooms.json（整表重写会丢未序列化字段）。
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_backend_dir = os.path.join(os.path.dirname(__file__), "..", "python-backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from handlers import room_handler as rh  # noqa: E402

from lsc.config import ExportProfile, LscConfig  # noqa: E402
from lsc.core.controller import HeadlessRecordingController  # noqa: E402
from lsc.utils import encoder_caps  # noqa: E402


@pytest.fixture()
def settings_dir(tmp_path, monkeypatch):
    """把 SETTINGS_FILE 指向临时目录，并清空 load_settings 的模块级缓存三件套。"""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(rh, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(rh, "_settings_cache", None)
    monkeypatch.setattr(rh, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(rh, "_settings_cache_time", 0.0)
    return tmp_path


@pytest.fixture(autouse=True)
def _reset_encoder_cache():
    encoder_caps.reset_cache()
    yield
    encoder_caps.reset_cache()


# ── 1. 新安装默认 copy ────────────────────────────────────────────────────


def test_fresh_install_defaults_to_copy(settings_dir) -> None:
    """没有任何 settings.json ⇒ 录制默认原画直拷（BUG-06 / S-14）。"""
    loaded = rh.load_settings()
    assert loaded["encoder"] == "copy", (
        "新安装默认必须是 copy；否则无 N 卡机器会静默重编码、UI 仍显示 NVIDIA"
    )


def test_existing_settings_encoder_is_never_rewritten(settings_dir) -> None:
    """老用户 settings.json 里写了 h264_nvenc ⇒ 原样读，运行时才回落（计划书 §10）。"""
    (settings_dir / "settings.json").write_text(
        json.dumps({"output_dir": str(settings_dir), "encoder": "h264_nvenc"}), encoding="utf-8"
    )
    assert rh.load_settings()["encoder"] == "h264_nvenc"


def test_legacy_settings_without_encoder_key_keeps_reencode_semantics(settings_dir) -> None:
    """缺 encoder 键、但有 crf/param_mode ⇒ 这是重编码时代的配置，不能静默变直拷。"""
    (settings_dir / "settings.json").write_text(
        json.dumps({"output_dir": str(settings_dir), "crf": 23, "param_mode": "CRF 质量"}),
        encoding="utf-8",
    )
    loaded = rh.load_settings()
    assert loaded["encoder"] == "h264_nvenc", (
        "crf/param_mode 只对重编码有意义，说明这份配置本来是重编码的；"
        "回填新默认 copy 会静默改变老用户的产物"
    )


def test_legacy_inference_is_memory_only_never_written_to_disk(settings_dir) -> None:
    """推断结果只进内存视图：用户没动过的 settings.json 不得被改写。"""
    settings_file = settings_dir / "settings.json"
    original = {"output_dir": str(settings_dir), "crf": 20}
    settings_file.write_text(json.dumps(original), encoding="utf-8")
    before = settings_file.read_text(encoding="utf-8")

    rh.load_settings()

    assert settings_file.read_text(encoding="utf-8") == before, (
        "老设置的兼容必须在内存里完成；写盘等于替用户改了设置"
    )


def test_legacy_settings_without_any_reencode_trace_uses_new_default(settings_dir) -> None:
    """只有 output_dir 这类与编码无关的键 ⇒ 没有重编码痕迹，用新默认 copy。"""
    (settings_dir / "settings.json").write_text(
        json.dumps({"output_dir": str(settings_dir)}), encoding="utf-8"
    )
    assert rh.load_settings()["encoder"] == "copy"


def test_legacy_inference_does_not_reread_the_file(settings_dir, monkeypatch) -> None:
    """推断必须复用已解析的 dict，不得二次读盘（双读 = TOCTOU 窗口 + 多余 IO）。"""
    (settings_dir / "settings.json").write_text(
        json.dumps({"output_dir": str(settings_dir), "crf": 23}), encoding="utf-8"
    )
    real_open = open
    reads: list[str] = []

    def _counting_open(path, *args, **kwargs):  # noqa: ANN001, ANN202
        reads.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _counting_open)
    loaded = rh.load_settings()

    assert loaded["encoder"] == "h264_nvenc"
    settings_reads = [p for p in reads if p.endswith("settings.json")]
    assert len(settings_reads) == 1, f"settings.json 被读了 {len(settings_reads)} 次：{reads}"


def test_legacy_inference_applies_to_bak_restore_path(settings_dir) -> None:
    """.bak 恢复出来的老配置同样要推断，否则"主文件坏了"这条路上老用户静默变直拷。"""
    (settings_dir / "settings.json").write_text("{ broken", encoding="utf-8")
    (settings_dir / "settings.json.bak").write_text(
        json.dumps({"output_dir": str(settings_dir), "crf": 28}), encoding="utf-8"
    )
    loaded = rh.load_settings()
    assert loaded["crf"] == 28, "先确认确实走了 .bak"
    assert loaded["encoder"] == "h264_nvenc"


def test_explicitly_set_encoder_survives_legacy_inference(settings_dir) -> None:
    """用户明确设过 encoder（即使看起来像老配置）⇒ 原样保留，不被推断覆盖。"""
    (settings_dir / "settings.json").write_text(
        json.dumps(
            {"output_dir": str(settings_dir), "crf": 23, "param_mode": "CRF 质量", "encoder": "h264_amf"}
        ),
        encoding="utf-8",
    )
    assert rh.load_settings()["encoder"] == "h264_amf"


def test_empty_encoder_value_is_treated_as_unset(settings_dir) -> None:
    """手改文件留下的空值 ⇒ 视作未设置，走推断（不把空串当"用户选了空编码器"）。"""
    (settings_dir / "settings.json").write_text(
        json.dumps({"output_dir": str(settings_dir), "crf": 23, "encoder": ""}),
        encoding="utf-8",
    )
    assert rh.load_settings()["encoder"] == "h264_nvenc"


def test_recording_handler_has_no_hardcoded_nvenc_default() -> None:
    """`start_recording` handler 的编码器缺省值必须跟随 settings，不能写死 NVENC。"""
    import inspect

    from handlers import recording_handlers

    source = inspect.getsource(recording_handlers)
    assert "settings.get('encoder', 'h264_nvenc')" not in source, (
        "handler 里写死 h264_nvenc 正是 BUG-06 的来源之一"
    )
    assert "settings.get('encoder', 'copy')" in source


# ── 2. copy 与滤镜互斥（controller 回退路径） ─────────────────────────────


def test_controller_copy_args_contain_no_reencode_flags() -> None:
    """copy 模式下只能有 `-c:v copy -c:a copy`。"""
    args = HeadlessRecordingController._build_encoder_args(
        "copy", 23, "CRF 质量", "8000", "kbps", "1920:1080", "60", "128k"
    )
    assert args == ["-c:v", "copy", "-c:a", "copy"], (
        "copy 与 -crf/-pix_fmt/-vf/-r/-c:a aac 互斥，混拼会让 FFmpeg 直接失败"
    )


def test_controller_copy_alias_is_recognized() -> None:
    """UI 展示名 `Copy` 与 id `copy` 必须同义（归一化只有 encoder_caps 那一份表）。"""
    assert HeadlessRecordingController._build_encoder_args(
        "Copy", 23, "CRF 质量", "", "kbps", "", "", ""
    ) == ["-c:v", "copy", "-c:a", "copy"]


def test_controller_non_copy_args_still_reencode() -> None:
    """回归护栏：copy 分支不得吃掉重编码参数。"""
    args = HeadlessRecordingController._build_encoder_args(
        "libx264", 23, "CRF 质量", "", "kbps", "", "", ""
    )
    assert "-crf" in args and "copy" not in args


@pytest.mark.parametrize(("codec", "expected"), [
    ("h264_nvenc", ["-rc", "vbr", "-cq", "23"]),
    ("h264_qsv", ["-global_quality", "23"]),
    ("h264_amf", ["-rc", "cqp", "-qp_i", "23", "-qp_p", "23"]),
])
def test_recording_quality_uses_encoder_specific_args(codec, expected) -> None:
    profile = ExportProfile(codec=codec, crf=23)
    legacy_args = HeadlessRecordingController._build_encoder_args(
        codec, 23, "CRF 质量", "", "kbps", "", "", "",
    )
    assert profile.ffmpeg_video_args()[2:2 + len(expected)] == expected
    assert legacy_args[2:2 + len(expected)] == expected


def test_export_profile_copy_args_are_copy_only() -> None:
    """同一个不变量在 ExportProfile 上也成立（录制 sink 走的正是它）。"""
    profile = ExportProfile(codec="copy")
    assert profile.ffmpeg_video_args() == ["-c:v", "copy"]
    assert profile.ffmpeg_audio_args() == ["-c:a", "copy"]
    assert profile.ffmpeg_filter_args() == []


# ── 3. 回落可见：requested / active / reason 写进 RoomSession ──────────────


@pytest.fixture()
def _no_ffmpeg(monkeypatch):
    """模拟"本机没有任何可用硬件编码器"（探测入口全部打桩，不依赖真实 ffmpeg）。"""
    monkeypatch.setattr(encoder_caps, "available_encoders", lambda **_k: frozenset(
        {"libx264", "libx265", "h264_nvenc", "hevc_nvenc", "h264_qsv", "h264_amf"}
    ))
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda _enc: False)


def test_orchestrator_records_requested_and_actual_encoder(_no_ffmpeg, monkeypatch, tmp_path) -> None:
    """选 h264_nvenc 但本机不可用 ⇒ active 必须是 libx264，reason 必须非空。"""
    from lsc.core.orchestrator import RoomOrchestrator

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    # 不解析真实网络：直接给 controller 一个可用的流地址
    monkeypatch.setattr(
        "lsc.core.orchestrator.RoomOrchestrator._refresh_room_stream_for_recording",
        lambda self, room: True,
    )
    seen: list[str] = []

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            seen.append(encoder)
            return True, str(tmp_path / "recording.mp4"), encoder, ""

        def stop_recording(self):
            return True, 1.0, str(tmp_path / "recording.mp4")

    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)
    manager = RoomOrchestrator(controller_factory=FakeController)
    manager.start()
    try:
        room = manager.add_room("https://example.com/live.m3u8")
        room.is_connected = True

        assert manager.start_recording(room.room_id, str(tmp_path), "h264_nvenc", 23) is True

        # 真正下发给 FFmpeg 的就是回落后的编码器
        assert seen == ["libx264"], f"NVENC 不可用时应下发 libx264，实际下发 {seen}"
        assert room.encoding_requested == "h264_nvenc"
        assert room.encoding_active == "libx264"
        assert room.encoding_reason, "回落必须留下原因，否则 UI 无处显示「为什么不是 NVENC」"
    finally:
        manager.shutdown(timeout_sec=5.0)


def test_orchestrator_active_encoder_matches_dispatched_value(_no_ffmpeg, monkeypatch, tmp_path) -> None:
    """`active` 取自 controller 返回值（真正写进 `-c:v` 的那个），不是用户选值。

    child 回传与我们的解析不同时，以 child 为准 —— 这条防的是"两处各自解析"
    再次退化成"显示与实际脱钩"。
    """
    from lsc.core.orchestrator import RoomOrchestrator

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            return True, str(tmp_path / "recording.mp4"), "libx265", ""

        def stop_recording(self):
            return True, 1.0, str(tmp_path / "recording.mp4")

    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)
    manager = RoomOrchestrator(controller_factory=FakeController)
    manager.start()
    try:
        room = manager.add_room("https://example.com/live.m3u8")
        room.is_connected = True
        assert manager.start_recording(room.room_id, str(tmp_path), "h264_nvenc", 23) is True
        assert room.encoding_active == "libx265"
    finally:
        manager.shutdown(timeout_sec=5.0)


def test_orchestrator_copy_request_is_not_rewritten(monkeypatch, tmp_path) -> None:
    """copy 是"不经过编码器"，任何情况下都不得被解析成某个编码器 id。"""
    from lsc.core.orchestrator import RoomOrchestrator

    monkeypatch.setattr(
        "lsc.core.orchestrator.load_config",
        lambda: LscConfig(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", shared_ingest_enabled=False),
    )
    seen: list[str] = []

    class FakeController:
        def __init__(self) -> None:
            self.stream_url = "https://example.com/live.m3u8"
            self.input_args: list[str] = []

        def start_recording_with_crf(self, stream_url, output_dir, encoder, crf, **kwargs):
            seen.append(encoder)
            return True, str(tmp_path / "recording.mp4"), encoder, ""

        def stop_recording(self):
            return True, 1.0, str(tmp_path / "recording.mp4")

    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)
    manager = RoomOrchestrator(controller_factory=FakeController)
    manager.start()
    try:
        room = manager.add_room("https://example.com/live.m3u8")
        room.is_connected = True
        assert manager.start_recording(room.room_id, str(tmp_path), "copy", 23) is True
        assert seen == ["copy"]
        assert room.encoding_active == "copy"
        assert room.encoding_reason == ""
    finally:
        manager.shutdown(timeout_sec=5.0)


def test_recording_profile_maps_display_names_to_ffmpeg_ids() -> None:
    """展示名（历史 settings/UI 值）不得原样进 `-c:v`（否则 Unknown encoder）。"""
    from lsc.core.orchestrator import RoomOrchestrator

    assert RoomOrchestrator._build_recording_profile("Copy", 23).codec == "copy"
    assert RoomOrchestrator._build_recording_profile("H.264 CPU", 23).codec == "libx264"


def test_shared_recording_copy_ignores_saved_transcode_settings() -> None:
    from lsc.core.orchestrator import RoomOrchestrator

    profile = RoomOrchestrator._build_recording_profile(
        "copy", 18, "自定义码率", "2000", "kbps", "1280x720", "30", "192k",
    )

    assert profile.ffmpeg_video_args() == ["-c:v", "copy"]
    assert profile.ffmpeg_audio_args() == ["-c:a", "copy"]
    assert profile.ffmpeg_filter_args() == []


# ── 4. 能力表（前端协议） ─────────────────────────────────────────────────


def test_encoder_caps_cover_all_selectable_ids(_no_ffmpeg) -> None:
    """键必须覆盖前端下拉的全部 codec ID + auto / auto_hevc + copy_reencode。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    assert set(caps) == {
        "auto", "copy", "libx264", "libx265",
        "h264_nvenc", "hevc_nvenc", "h264_qsv", "h264_amf",
        "auto_hevc", "copy_reencode",
    }


def test_encoder_caps_shape_and_reason_codes(_no_ffmpeg) -> None:
    """值形状固定为 {actual, available, reason?}，reason 只能是稳定短码。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    for codec_id, entry in caps.items():
        assert set(entry) <= {"actual", "available", "reason"}, codec_id
        assert isinstance(entry["actual"], str) and entry["actual"], codec_id
        assert isinstance(entry["available"], bool), codec_id
        if "reason" in entry:
            assert entry["reason"] == "unavailable", (
                "reason 要给前端做 i18n，只能是稳定短码；中文原因留在日志"
            )


def test_unavailable_hardware_encoder_reports_fallback_actual(_no_ffmpeg) -> None:
    """不可用的硬件编码器：available=False + reason=unavailable + 回落目标。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    for codec_id, expected in (
        ("h264_nvenc", "libx264"),
        ("h264_qsv", "libx264"),
        ("h264_amf", "libx264"),
        ("hevc_nvenc", "libx265"),
    ):
        entry = caps[codec_id]
        assert entry["available"] is False, codec_id
        assert entry["reason"] == "unavailable", codec_id
        assert entry["actual"] == expected, (codec_id, entry)


def test_copy_is_always_available_and_actual_is_copy(_no_ffmpeg) -> None:
    """直拷不经编码器 ⇒ 恒可用，不得出现 reason。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    assert caps["copy"] == {"actual": "copy", "available": True}


def test_auto_entries_carry_no_reason_code(_no_ffmpeg) -> None:
    """auto / auto_hevc 的"我替你选了 X"不是故障，不能塞 unavailable。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    assert caps["auto"]["actual"] == "libx264"
    assert "reason" not in caps["auto"]
    assert "reason" not in caps["auto_hevc"]


def test_auto_hevc_falls_back_to_h264_not_libx265(_no_ffmpeg) -> None:
    """HEVC 族全不可用 ⇒ 回落 libx264（EXP-01：软编 HEVC 太慢，不采用 libx265）。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    assert caps["auto_hevc"]["actual"] == "libx264"


def test_caps_without_ffmpeg_report_everything_not_ready(_no_ffmpeg) -> None:
    """缺 ffmpeg ⇒ 所有条目都不可用（含 copy）。

    没有 ffmpeg 时任何录制路径都产不出文件，报「会用直拷」会骗人。
    前端已有 dependencyStatus.ffmpeg，应显示"未就绪：缺 FFmpeg"。
    """
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=False)
    assert set(caps) == {
        "auto", "copy", "libx264", "libx265",
        "h264_nvenc", "hevc_nvenc", "h264_qsv", "h264_amf",
        "auto_hevc", "copy_reencode",
    }
    for codec_id, entry in caps.items():
        assert entry["available"] is False, codec_id
        assert entry["reason"] == "unavailable", codec_id


def test_auto_and_copy_are_available_when_ffmpeg_present(_no_ffmpeg) -> None:
    """有 ffmpeg 时 auto / auto_hevc / copy / copy_reencode 永不被置灰。"""
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    for codec_id in ("auto", "auto_hevc", "copy", "copy_reencode"):
        assert caps[codec_id]["available"] is True, codec_id


def test_copy_reencode_uses_preferred_hw_codec(_no_ffmpeg) -> None:
    """选了 copy 却被强制重编码时，实际用的是 preferred_hw_video_codec（NVENC 不可用⇒libx264）。

    这条**不改**既有的 preferred_hw_video_codec 选择策略，只是把它暴露给前端，
    让「直拷」提示不再假装真的在直拷。
    """
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    assert caps["copy_reencode"] == {"actual": "libx264", "available": True}


def test_copy_reencode_tracks_nvenc_when_available(monkeypatch) -> None:
    """有可用 NVENC 时 copy_reencode.actual 必须是 h264_nvenc（与实跑一致）。"""
    monkeypatch.setattr(encoder_caps, "available_encoders", lambda **_k: frozenset(
        {"libx264", "libx265", "h264_nvenc", "hevc_nvenc", "h264_qsv", "h264_amf"}
    ))
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda enc: enc == "h264_nvenc")
    caps = rh._probe_recorder_encoder_caps(ffmpeg_ok=True)
    assert caps["copy_reencode"]["actual"] == "h264_nvenc"
    assert caps["copy"]["actual"] == "copy", "copy 本身的 actual 不得被 copy_reencode 带偏"


# ── 5. 跨重启：active encoder 必须进 rooms.json ───────────────────────────


def test_serialize_room_persists_encoding_snapshot() -> None:
    """rooms.json 整表重写 ⇒ 不序列化的字段重启即丢，UI 会退回显示用户选值。"""
    from lsc.core.orchestrator import RoomOrchestrator

    contract = RoomOrchestrator._serialize_room.__doc__ or ""
    assert contract  # 防函数被整体替换

    import inspect

    source = inspect.getsource(RoomOrchestrator._serialize_room)
    assert 'entry["encoding_active"]' in source
    assert 'entry["encoding_requested"]' in source


def test_serialize_room_roundtrips_through_json(monkeypatch) -> None:
    """序列化结果必须能真的落进 JSON（rooms.json 的写入契约）。"""
    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.core.session import RoomSession

    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)
    manager = RoomOrchestrator()
    room = RoomSession(room_id="r1", room_url="https://example.com/x")
    room.encoding_requested = "h264_nvenc"
    room.encoding_active = "libx264"
    payload = json.dumps(manager._serialize_room(room))
    assert json.loads(payload)["encoding_active"] == "libx264"


def test_serialize_room_drops_empty_encoding_snapshot(monkeypatch) -> None:
    """未录过的房间不写空字段，避免 rooms.json 噪声。"""
    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.core.session import RoomSession

    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)
    manager = RoomOrchestrator()
    entry = manager._serialize_room(RoomSession(room_id="r1", room_url="https://example.com/x"))
    assert "encoding_active" not in entry
    assert "encoding_requested" not in entry


def test_serialize_room_writes_snapshot_when_present(monkeypatch) -> None:
    """回落过的房间重启后仍要显示「实际用了 libx264」。"""
    from lsc.core.orchestrator import RoomOrchestrator
    from lsc.core.session import RoomSession

    monkeypatch.setattr("lsc.core.orchestrator.RoomOrchestrator.save_rooms", lambda self: 0)
    manager = RoomOrchestrator()
    room = RoomSession(room_id="r1", room_url="https://example.com/x")
    room.encoding_requested = "h264_nvenc"
    room.encoding_active = "libx264"
    entry = manager._serialize_room(room)
    assert entry["encoding_requested"] == "h264_nvenc"
    assert entry["encoding_active"] == "libx264"
