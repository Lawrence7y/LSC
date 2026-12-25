"""Regression tests for OPT-05a / OPT-05b / OPT-04a / RISK-001 / RISK-002 / RISK-009 / RISK-021.

Covers:
- Single cached ffprobe per source (4 probes -> 1 subprocess) keyed by mtime/size.
- Smart Rendering keyframe probe (flags containing 'K' only, read_intervals window),
  Case A / Case B behavior, fallback on failure, real FFmpeg smoke test.
- Full-CUDA 9:16 letterbox chain (scale_cuda + pad_cuda + setsar=1, zero hwdownload)
  and runtime fallback to CPU filters.
- ClipExporter spawn budget pairing (spawn_slot + note_child/forget_child) and
  compute_export_watchdog_timeout consistency.
- AudioAligner precomputed per-room rfft reuse: identical offsets to pairwise baseline,
  1 forward rfft per room, offsets >= 0.
- Jianying draft unique uppercase UUID4 ids, meta info fields, non-overlapping
  integer-microsecond contiguous timing and compatibility metadata.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from lsc.config import ExportProfile, LscConfig
from lsc.core.models import JianyingDraftOptions
from lsc.editor import audio_aligner as aa
from lsc.exporter import clip as clip_mod
from lsc.exporter import jianying_draft as jd
from lsc.exporter.clip import ClipExporter, compute_export_watchdog_timeout
from lsc.utils import gpu_ffmpeg as gf
from lsc.utils import process_launcher as pl

_FFMPEG = shutil.which("ffmpeg")
_FFPROBE = shutil.which("ffprobe")


def _make_config(tmp_path: Path, ffmpeg: str | None = None, ffprobe: str | None = None) -> LscConfig:
    return LscConfig(
        ffmpeg_path=ffmpeg or _FFMPEG or "ffmpeg",
        ffprobe_path=ffprobe or _FFPROBE or "ffprobe",
        output_path=str(tmp_path / "output"),
        output_dir=str(tmp_path / "output"),
    )


def _make_exporter(tmp_path: Path, ffmpeg: str | None = None, ffprobe: str | None = None) -> ClipExporter:
    return ClipExporter(_make_config(tmp_path, ffmpeg, ffprobe))


# ───────────────────────── 1. Single ffprobe cache ─────────────────────────


def test_single_ffprobe_cache_four_probes_one_subprocess(tmp_path: Path, monkeypatch) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"x" * 1024)
    clip_mod.clear_source_probe_cache()

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run_hidden(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((cmd, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "format": {"duration": "12.345"},
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "60/1",
                        "pix_fmt": "yuv420p",
                    },
                    {
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "sample_rate": "48000",
                        "channels": 2,
                    },
                ],
            }),
            stderr="",
        )

    monkeypatch.setattr(clip_mod, "run_hidden", fake_run_hidden)

    res = exporter._probe_source_video(str(src))
    codec = exporter._probe_codec_name(str(src))
    pix = exporter._probe_source_pix_fmt(str(src))
    dur = exporter._get_duration(str(src))

    assert res == ((1920, 1080), 60.0)
    assert codec == "h264"
    assert pix == "yuv420p"
    assert dur == pytest.approx(12.345)
    assert len(calls) == 1, f"4 probe helpers must share 1 ffprobe call, got {len(calls)}"
    assert calls[0][0][0] == "ffprobe_bin"
    assert calls[0][1].get("encoding") == "utf-8"

    # Second export on unchanged file still hits the LRU cache (0 new calls)
    exporter._optimize_profile_filters(ExportProfile(codec="libx264", resolution="1920x1080", fps=60), str(src))
    assert len(calls) == 1

    # Mutating mtime invalidates cache -> exactly one more probe
    st = src.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    exporter._probe_codec_name(str(src))
    assert len(calls) == 2


# ───────────────────────── 2. Smart Rendering ─────────────────────────


def test_smart_keyframe_probe_filters_K_flag_and_limits_read_intervals(tmp_path: Path, monkeypatch) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "long.mp4"
    src.write_bytes(b"fake")
    captured: dict[str, Any] = {}

    csv_lines = [
        "0.000000,K__",
        "1.000000,I__",   # non-keyframe I-frame must be ignored (no 'K' in flags)
        "2.000000,___",
        "3.500000,I__",   # non-keyframe I-frame
        "4.000000,KP_",
        "6.000000,K__",
        "8.000000,KD_",   # discardable keyframe flag still contains 'K'
        "bad_line_without_comma",
        "abc,K__",
    ]

    def fake_run_hidden(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="\n".join(csv_lines), stderr="")

    monkeypatch.setattr(clip_mod, "run_hidden", fake_run_hidden)
    kfs = exporter._probe_keyframes(str(src), 20.0, 40.0)

    assert kfs == [0.0, 4.0, 6.0, 8.0]
    cmd = captured["cmd"]
    assert "-show_packets" in cmd
    assert "packet=pts_time,flags" in cmd
    assert cmd[cmd.index("-select_streams") + 1] == "v:0"
    interval = cmd[cmd.index("-read_intervals") + 1]
    assert interval == "10.000%50.000"
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert "pict_type" not in " ".join(cmd)


def test_smart_render_case_a_uses_direct_copy(tmp_path: Path, monkeypatch) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake")
    out_tmp = tmp_path / "out_tmp.mp4"

    monkeypatch.setattr(exporter, "_probe_keyframes", lambda *_a: [0.0, 2.0, 4.0, 6.0])
    cmds: list[list[str]] = []

    def fake_run_export(cmd: list[str], **kwargs: Any) -> tuple[int, str]:
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"out")
        return 0, ""

    monkeypatch.setattr(exporter, "_run_export_process", fake_run_export)
    monkeypatch.setattr(exporter, "_verify_smart_output", lambda p, d: None)

    info = clip_mod._SourceProbeInfo(codec_name="h264", width=1920, height=1080, fps=30.0, valid=True)
    ok = exporter._export_smart_render(
        video_path=str(src), start_sec=2.0, end_sec=8.5, duration=6.5,
        profile=ExportProfile(codec="copy"), tmp_output_path=str(out_tmp),
        src_info=info, watchdog_timeout=600,
    )
    assert ok is True
    assert out_tmp.is_file()
    assert len(cmds) == 1
    assert "-c" in cmds[0] and cmds[0][cmds[0].index("-c") + 1] == "copy"
    assert "-c:v" not in cmds[0]
    assert list(tmp_path.glob(".smart_render_*")) == []


def test_smart_render_case_b_three_segments_params(tmp_path: Path, monkeypatch) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake")
    out_tmp = tmp_path / "out_tmp.mp4"

    monkeypatch.setattr(exporter, "_probe_keyframes", lambda *_a: [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0])
    monkeypatch.setattr(clip_mod, "preferred_hw_video_codec", lambda: "libx264")
    cmds: list[list[str]] = []

    def fake_run_export(cmd: list[str], **kwargs: Any) -> tuple[int, str]:
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"seg")
        return 0, ""

    def fake_run_hidden(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if "-show_frames" in cmd:
            pts = "\n".join(f"{i / 30.0:.6f}" for i in range(240))
            return SimpleNamespace(returncode=0, stdout=pts, stderr="")
        return SimpleNamespace(returncode=0, stdout='{"format":{"duration":"8.86"}}', stderr="")

    monkeypatch.setattr(clip_mod, "run_hidden", fake_run_hidden)
    monkeypatch.setattr(exporter, "_run_export_process", fake_run_export)
    monkeypatch.setattr(exporter, "_verify_smart_output", lambda p, d: None)

    info = clip_mod._SourceProbeInfo(codec_name="h264", width=1280, height=720, fps=30.0, valid=True)
    ok = exporter._export_smart_render(
        video_path=str(src), start_sec=1.37, end_sec=10.23, duration=8.86,
        profile=ExportProfile(codec="copy"), tmp_output_path=str(out_tmp),
        src_info=info, watchdog_timeout=600,
    )
    assert ok is True
    assert len(cmds) == 4, f"expected head+mid+tail+concat, got {len(cmds)}"
    head_cmd, mid_cmd, tail_cmd, concat_cmd = cmds
    assert head_cmd[head_cmd.index("-bf") + 1] == "0"
    assert head_cmd[head_cmd.index("-video_track_timescale") + 1] == "90000"
    assert mid_cmd[mid_cmd.index("-c:v") + 1] == "copy"
    assert "-video_track_timescale" in mid_cmd
    mid_t = float(mid_cmd[mid_cmd.index("-t") + 1])
    assert mid_t < 8.0
    tail_ss = float(tail_cmd[tail_cmd.index("-ss") + 1])
    assert 9.5 < tail_ss <= 10.0
    assert tail_cmd[tail_cmd.index("-bf") + 1] == "0"
    assert concat_cmd[concat_cmd.index("-f") + 1] == "concat"
    assert concat_cmd[concat_cmd.index("-c") + 1] == "copy"
    assert "+faststart" in concat_cmd
    assert not list(tmp_path.glob(".smart_render_*")), "temp dir must be cleaned in finally"


@pytest.mark.parametrize("fail_stage", ["probe", "segment", "concat", "verify"])
def test_smart_render_failure_returns_false_for_fallback(tmp_path: Path, monkeypatch, fail_stage: str) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake")
    out_tmp = tmp_path / "out_tmp.mp4"

    if fail_stage == "probe":
        def boom_probe(*_a: Any) -> list[float]:
            raise RuntimeError("probe exploded")
        monkeypatch.setattr(exporter, "_probe_keyframes", boom_probe)
    else:
        monkeypatch.setattr(exporter, "_probe_keyframes", lambda *_a: [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0])

    monkeypatch.setattr(
        clip_mod, "run_hidden",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="\n".join(f"{i/30:.4f}" for i in range(240)), stderr=""
        ),
    )

    def fake_run_export(cmd: list[str], **kwargs: Any) -> tuple[int, str]:
        if fail_stage == "segment" and "-bf" in cmd:
            return 1, "segment encode failed"
        if fail_stage == "concat" and "-f" in cmd and "concat" in cmd:
            return 1, "concat failed"
        Path(cmd[-1]).write_bytes(b"seg")
        return 0, ""

    monkeypatch.setattr(exporter, "_run_export_process", fake_run_export)
    if fail_stage == "verify":
        def bad_verify(p: str, d: float) -> None:
            raise RuntimeError("bad duration")
        monkeypatch.setattr(exporter, "_verify_smart_output", bad_verify)

    info = clip_mod._SourceProbeInfo(codec_name="h264", fps=30.0, valid=True)
    ok = exporter._export_smart_render(
        video_path=str(src), start_sec=1.37, end_sec=10.23, duration=8.86,
        profile=ExportProfile(codec="copy"), tmp_output_path=str(out_tmp),
        src_info=info, watchdog_timeout=600,
    )
    assert ok is False
    assert not out_tmp.exists()
    assert not list(tmp_path.glob(".smart_render_*"))


def test_export_clip_smart_render_falls_back_to_full_reencode_on_failure(tmp_path: Path, monkeypatch) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake")
    monkeypatch.setattr(clip_mod, "input_hwaccel_args", lambda **kw: [])
    monkeypatch.setattr(clip_mod, "prefer_gpu_filters", lambda *a: False)
    monkeypatch.setattr(exporter, "_export_smart_render", lambda **kw: False)
    monkeypatch.setattr(exporter, "_probe_source_info", lambda p: clip_mod._SourceProbeInfo(
        codec_name="h264", width=1920, height=1080, fps=30.0, pix_fmt="yuv420p", valid=True
    ))
    monkeypatch.setattr(clip_mod, "preferred_hw_video_codec", lambda: "libx264")

    captured: list[list[str]] = []

    class _FakeProc:
        pid = 991122
        returncode = 0
        stderr = MagicMock()
        stdout = None

        def __init__(self, cmd: list[str]) -> None:
            self._cmd = cmd

        def communicate(self, timeout: Any = None) -> tuple[str, str]:
            Path(self._cmd[-1]).write_bytes(b"mp4 data")
            return "", ""

        def poll(self) -> int:
            return 0

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        captured.append(cmd)
        return _FakeProc(cmd)

    monkeypatch.setattr(clip_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(clip_mod, "kill_process_tree", lambda *a, **k: None)

    result = exporter.export_clip(
        str(src), 1.37, 10.23, str(tmp_path / "out"),
        profile=ExportProfile(codec="copy"),
    )
    assert result.success, result.error
    assert len(captured) == 1
    assert "libx264" in captured[0]


@pytest.mark.skipif(not _FFMPEG or not _FFPROBE, reason="ffmpeg/ffprobe required")
def test_smart_render_real_ffmpeg_12s_testsrc2_cut(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "testsrc12.mp4"
    subprocess.run(
        [
            _FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=s=640x360:d=12:r=30",
            "-f", "lavfi", "-i", "sine=frequency=440:d=12",
            "-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-keyint_min", "60",
            "-sc_threshold", "0", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", str(src),
        ],
        check=True,
        capture_output=True,
    )
    monkeypatch.setattr(clip_mod, "preferred_hw_video_codec", lambda: "libx264")

    exporter = _make_exporter(tmp_path)
    clip_mod.clear_source_probe_cache()

    smart_calls: list[bool] = []
    orig_smart = exporter._export_smart_render

    def _spy_smart(**kwargs: Any) -> bool:
        ok = orig_smart(**kwargs)
        smart_calls.append(ok)
        return ok

    monkeypatch.setattr(exporter, "_export_smart_render", _spy_smart)

    result = exporter.export_clip(
        str(src), 1.37, 10.23, str(tmp_path / "out"),
        title="smart_cut", profile=ExportProfile(codec="copy"),
    )
    assert result.success, result.error
    assert smart_calls and smart_calls[0] is True, "smart render should succeed on clean H.264 12s MP4"
    assert Path(result.output_path).is_file()
    assert result.file_size_mb > 0

    probe = subprocess.run(
        [_FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", result.output_path],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    actual_dur = float(json.loads(probe.stdout)["format"]["duration"])
    expected_dur = round(10.23, 3) - round(1.37, 3)
    assert abs(actual_dur - expected_dur) <= 0.35

    dec = subprocess.run(
        [_FFMPEG, "-v", "error", "-xerror", "-i", result.output_path, "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert dec.returncode == 0, f"decode failed: {dec.stderr}"
    assert dec.stderr.strip() == ""
    assert not list((tmp_path / "out").glob(".smart_render_*"))


# ───────────────────────── 3. Full-CUDA 9:16 vertical pipeline ─────────────────────────


def test_probe_cuda_vertical_filters_requires_scale_and_pad_and_caches(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gf, "nvenc_available", lambda: True)
    gf._cuda_vertical_filters_ok.clear()
    calls: list[list[str]] = []

    def fake_run_hidden(cmd: list[str], **kw: Any) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="... scale_cuda ...\n... pad_cuda ...\n", stderr="")

    monkeypatch.setattr(gf, "run_hidden", fake_run_hidden)
    path = str(tmp_path / "ffmpeg_cuda.exe")
    assert gf.probe_cuda_vertical_filters(path) is True
    assert gf.probe_cuda_vertical_filters(path) is True
    assert len(calls) == 1, "probe must be cached per ffmpeg path"

    gf._cuda_vertical_filters_ok.clear()
    monkeypatch.setattr(
        gf, "run_hidden",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="scale_cuda only", stderr=""),
    )
    assert gf.probe_cuda_vertical_filters(path + ".nopad") is False

    monkeypatch.setattr(gf, "nvenc_available", lambda: False)
    assert gf.probe_cuda_vertical_filters(path + ".nonvenc") is False


def test_full_cuda_vertical_chain_has_setsar_and_no_hwdownload() -> None:
    args = gf.build_cuda_vertical_vf()
    chain = args[1]
    assert "scale_cuda=1080:1920:force_original_aspect_ratio=decrease" in chain
    assert "pad_cuda=1080:1920:(ow-iw)/2:(oh-ih)/2:black" in chain
    assert chain.endswith("setsar=1")
    assert "hwdownload" not in chain
    assert "hwupload_cuda" not in chain
    assert "crop=" not in chain

    compat = gf.build_cuda_vf(vertical_crop=True, full_cuda=True)
    assert compat == args
    legacy = gf.build_cuda_vf(vertical_crop=True, fps=30)
    assert "hwdownload" in legacy[1]


def test_export_clip_uses_full_cuda_vertical_chain_and_falls_back_on_runtime_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake")

    monkeypatch.setattr(clip_mod, "resolve_encoder", lambda codec: ("h264_nvenc", "") if codec != "copy" else ("copy", ""))
    monkeypatch.setattr(clip_mod, "prefer_gpu_filters", lambda *a: True)
    monkeypatch.setattr(clip_mod, "probe_cuda_vertical_filters", lambda *a: True)
    monkeypatch.setattr(clip_mod, "input_hwaccel_args", lambda **kw: ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"])
    monkeypatch.setattr(exporter, "_probe_source_video", lambda p: ((1920, 1080), 30.0))
    monkeypatch.setattr(exporter, "_probe_codec_name", lambda p: "h264")
    monkeypatch.setattr(exporter, "_probe_source_pix_fmt", lambda p: "yuv420p")

    cmds: list[list[str]] = []

    class _GpuFailProc:
        pid = 776655

        def __init__(self, cmd: list[str]) -> None:
            self._cmd = cmd
            self.returncode = 1
            self.stderr = MagicMock()
            self.stdout = None

        def communicate(self, timeout: Any = None) -> tuple[str, str]:
            return "", "CUDA filter error: simulated failure"

        def poll(self) -> int:
            return self.returncode

    def fake_popen(cmd: list[str], **kw: Any) -> _GpuFailProc:
        cmds.append(cmd)
        return _GpuFailProc(cmd)

    fallback_called: list[dict[str, Any]] = []

    def fake_cpu_fallback(**kwargs: Any) -> bool:
        fallback_called.append(kwargs)
        Path(kwargs["tmp_output_path"]).write_bytes(b"cpu mp4")
        return True

    monkeypatch.setattr(clip_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(exporter, "_export_cpu_fallback", fake_cpu_fallback)

    result = exporter.export_clip(
        str(src), 0.0, 5.0, str(tmp_path / "out"),
        profile=ExportProfile(codec="h264_nvenc", vertical_crop=True),
    )
    assert result.success is True
    ffmpeg_cmds = [c for c in cmds if os.path.basename(c[0]).lower().startswith("ffmpeg")]
    assert len(ffmpeg_cmds) == 1, f"expected 1 ffmpeg run, got {ffmpeg_cmds}"
    vf_chain = ffmpeg_cmds[0][ffmpeg_cmds[0].index("-vf") + 1]
    assert vf_chain == (
        "scale_cuda=1080:1920:force_original_aspect_ratio=decrease,"
        "pad_cuda=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
    )
    assert "hwdownload" not in vf_chain
    assert len(fallback_called) == 1, "runtime GPU failure must trigger CPU filter fallback"

    cpu_vf = gf.build_cpu_vf(vertical_crop=True)
    assert "force_original_aspect_ratio=decrease" in cpu_vf[1]
    assert "crop=" not in cpu_vf[1]


@pytest.mark.skipif(not _FFMPEG or not _FFPROBE, reason="ffmpeg/ffprobe required")
def test_full_cuda_vertical_real_ffmpeg_letterbox_dar_9_16(tmp_path: Path, monkeypatch) -> None:
    """Real FFmpeg CUDA vertical export (if GPU present): SAR=1:1, DAR=9:16, letterbox."""
    # Reset process-level GPU probe caches that earlier mocked tests may have populated.
    monkeypatch.setattr(gf, "_nvenc_ok", None)
    monkeypatch.setattr(gf, "_scale_cuda_ok", None)
    monkeypatch.setattr(gf, "_cuda_vertical_filters_ok", {})
    if not gf.probe_cuda_vertical_filters(_FFMPEG):
        pytest.skip("CUDA scale_cuda/pad_cuda + NVENC unavailable on this host")

    src = tmp_path / "landscape.mp4"
    subprocess.run(
        [
            _FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=s=1920x1080:d=2:r=30",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
        ],
        check=True,
        capture_output=True,
    )
    monkeypatch.setattr(clip_mod, "resolve_encoder", lambda c: ("h264_nvenc", "") if c != "copy" else ("copy", ""))
    exporter = _make_exporter(tmp_path)
    result = exporter.export_clip(
        str(src), 0.0, 2.0, str(tmp_path / "vout"),
        profile=ExportProfile(codec="h264_nvenc", vertical_crop=True),
    )
    assert result.success, result.error
    p = subprocess.run(
        [
            _FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,sample_aspect_ratio,display_aspect_ratio",
            "-of", "json", result.output_path,
        ],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    st = json.loads(p.stdout)["streams"][0]
    assert (st["width"], st["height"]) == (1080, 1920)
    assert st["sample_aspect_ratio"] == "1:1"
    assert st["display_aspect_ratio"] == "9:16"


# ───────────────────────── 4. Spawn budget & watchdog alignment ─────────────────────────


@pytest.fixture
def _clean_spawn_budget(monkeypatch):
    monkeypatch.setattr(pl, "_live_children", {})
    monkeypatch.setattr(pl, "_inflight_spawns", 0)
    monkeypatch.setattr(pl, "_child_create_times", {}, raising=False)
    monkeypatch.setattr(pl, "_spawn_gate", threading.Semaphore(2))


def test_clip_exporter_spawn_budget_and_note_forget_pairing(tmp_path: Path, monkeypatch, _clean_spawn_budget) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake")
    monkeypatch.setattr(clip_mod, "input_hwaccel_args", lambda **kw: [])
    monkeypatch.setattr(clip_mod, "prefer_gpu_filters", lambda *a: False)
    monkeypatch.setattr(exporter, "_probe_source_video", lambda p: ((3840, 2160), 30.0))
    monkeypatch.setattr(exporter, "_probe_source_info", lambda p: clip_mod._SourceProbeInfo(
        codec_name="h264", width=3840, height=2160, fps=30.0, pix_fmt="yuv420p", valid=True
    ))
    monkeypatch.setattr(exporter, "_probe_codec_name", lambda p: "h264")
    monkeypatch.setattr(exporter, "_probe_source_pix_fmt", lambda p: "yuv420p")

    seen: dict[str, Any] = {}
    slot_kwargs: list[tuple[str, dict[str, Any]]] = []
    orig_spawn_slot = pl.spawn_slot

    def spy_spawn_slot(category: str, **kwargs: Any):
        slot_kwargs.append((category, kwargs))
        return orig_spawn_slot(category, **kwargs)

    monkeypatch.setattr(clip_mod, "spawn_slot", spy_spawn_slot)

    class _SlowProc:
        pid = 556677

        def __init__(self) -> None:
            self.returncode = 0
            self.stderr = MagicMock()
            self.stdout = None

        def communicate(self, timeout: Any = None) -> tuple[str, str]:
            seen["during_live_export"] = pl.budget_snapshot()["live_by_category"].get("export", 0)
            seen["during_inflight"] = pl.budget_snapshot()["inflight_spawns"]
            if "timeout_arg" not in seen:
                seen["timeout_arg"] = timeout
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)

        def poll(self) -> int:
            return self.returncode

    monkeypatch.setattr(clip_mod.subprocess, "Popen", lambda *a, **kw: _SlowProc())
    monkeypatch.setattr(clip_mod, "kill_process_tree", lambda *a, **k: None)

    result = exporter.export_clip(
        str(src), 0.0, 5.0, str(tmp_path / "out"),
        profile=ExportProfile(codec="libx264"),
    )
    assert result.success is False
    assert "1500" in result.error, f"4K software watchdog must be 1500s, got: {result.error}"
    assert seen["timeout_arg"] == compute_export_watchdog_timeout(3840, 2160, False)
    assert seen["during_live_export"] == 1
    assert seen["during_inflight"] == 0
    assert pl.budget_snapshot()["live_by_category"].get("export", 0) == 0
    assert any(cat == "export" and kw.get("fail_open") is True for cat, kw in slot_kwargs)

    # _export_cpu_fallback also pairs slot + note_child + forget_child and uses computed watchdog timeout
    fallback_waits: list[Any] = []

    class _CpuFbProc:
        pid = 556678
        returncode = 0

        def wait(self, timeout: Any = None) -> int:
            fallback_waits.append(timeout)
            Path(out_path).write_bytes(b"ok")
            return 0

    out_path = str(tmp_path / "fb.mp4")
    fb_cmds: list[list[str]] = []

    def fb_popen(cmd: list[str], **kw: Any) -> _CpuFbProc:
        fb_cmds.append(cmd)
        return _CpuFbProc()

    monkeypatch.setattr(clip_mod.subprocess, "Popen", fb_popen)
    ok_fb = exporter._export_cpu_fallback(
        video_path=str(src), start_sec=0.12345, duration=3.00049,
        effective_profile=ExportProfile(codec="libx264"),
        tmp_output_path=out_path, env={}, creation_flags=0, cwd=None,
        progress_callback=None, on_process=None,
    )
    assert ok_fb is True
    assert fallback_waits == [compute_export_watchdog_timeout(3840, 2160, False)]
    fb_ffmpeg = [c for c in fb_cmds if os.path.basename(c[0]).lower().startswith("ffmpeg")]
    assert len(fb_ffmpeg) == 1
    assert float(fb_ffmpeg[0][fb_ffmpeg[0].index("-ss") + 1]) == 0.123
    assert float(fb_ffmpeg[0][fb_ffmpeg[0].index("-t") + 1]) == 3.0
    assert pl.budget_snapshot()["live_by_category"].get("export", 0) == 0


def test_generate_thumbnail_uses_export_spawn_budget(tmp_path: Path, monkeypatch, _clean_spawn_budget) -> None:
    exporter = _make_exporter(tmp_path, ffmpeg="ffmpeg_bin", ffprobe="ffprobe_bin")
    thumb_path = tmp_path / "name_thumb.jpg"

    slot_seen: list[str] = []
    orig_slot = pl.spawn_slot

    def spy_slot(cat: str, **kw: Any):
        slot_seen.append(cat)
        return orig_slot(cat, **kw)

    monkeypatch.setattr(clip_mod, "spawn_slot", spy_slot)

    class _ThumbProc:
        pid = 445566
        returncode = 0

        def communicate(self, timeout: Any = None) -> tuple[bytes, bytes]:
            thumb_path.write_bytes(b"\xff\xd8\xff")
            assert pl.budget_snapshot()["live_by_category"].get("export", 0) == 1
            return b"", b""

    monkeypatch.setattr(clip_mod.subprocess, "Popen", lambda *a, **kw: _ThumbProc())
    out = exporter._generate_thumbnail(str(tmp_path / "v.mp4"), 1.234, str(tmp_path), "name")
    assert out == str(thumb_path)
    assert slot_seen == ["export"]
    assert pl.budget_snapshot()["live_by_category"].get("export", 0) == 0


def test_clip_module_has_no_proc_kill_or_hardcoded_300s_timeout() -> None:
    source = Path(clip_mod.__file__).read_text(encoding="utf-8")
    assert ".kill()" not in source
    assert "timeout=300" not in source


# ───────────────────────── 5. AudioAligner precomputed rfft ─────────────────────────


def test_audio_aligner_precomputed_rfft_matches_pairwise_baseline() -> None:
    rng = np.random.default_rng(2026)
    sample_rate = aa.SAMPLE_RATE
    true_offsets = {"r0": 0.0, "r1": 0.31, "r2": 0.62, "r3": 1.05, "r4": 1.48, "r5": 0.15, "r6": 0.88}
    slowest_id = max(true_offsets, key=lambda k: true_offsets[k])
    base = rng.standard_normal(sample_rate * 9).astype(np.float32)
    audio_map: dict[str, np.ndarray] = {}
    for rid, lead in true_offsets.items():
        start = int(lead * sample_rate) + 2000
        seg = base[start:start + sample_rate * 7].copy()
        seg += 0.08 * rng.standard_normal(len(seg)).astype(np.float32)
        audio_map[rid] = seg

    pair_count = 0
    orig_rfft = np.fft.rfft

    def counting_rfft(*args: Any, **kwargs: Any) -> Any:
        nonlocal pair_count
        pair_count += 1
        return orig_rfft(*args, **kwargs)

    try:
        np.fft.rfft = counting_rfft
        result = aa.align_audio_map(audio_map, sample_rate, method="preview_audio")
    finally:
        np.fft.rfft = orig_rfft

    assert result.success is True
    assert pair_count == len(audio_map), (
        f"forward rfft must be precomputed once per room ({len(audio_map)}), got {pair_count}"
    )

    # Pairwise baseline computed via compute_offset outside align context
    pair_edges: list[aa._PairwiseEdge] = []
    for i, left in enumerate(audio_map):
        for right in list(audio_map)[i + 1:]:
            off, sc = aa.compute_offset(audio_map[left], audio_map[right], sample_rate)
            pair_edges.append(aa._PairwiseEdge(left=left, right=right, offset=off, score=sc))
    reliable, _bridge = aa._select_alignment_edges(list(audio_map), pair_edges)
    assert reliable
    expected_offsets: dict[str, float] = {rid: 0.0 for rid in audio_map}
    for comp in aa._connected_components(list(audio_map), reliable):
        comp_edges = [e for e in reliable if e.left in comp and e.right in comp]
        raw = aa._solve_component_offsets(comp, comp_edges)
        slowest = min(raw.values())
        for rid, val in raw.items():
            expected_offsets[rid] = max(0.0, val - slowest)

    for rid in audio_map:
        assert abs(result.offsets[rid] - expected_offsets[rid]) < 1e-6, (rid, result.offsets[rid], expected_offsets[rid])

    assert all(v >= 0.0 for v in result.offsets.values())
    min_offset_rid = min(result.offsets, key=lambda k: result.offsets[k])
    assert result.offsets[min_offset_rid] == pytest.approx(0.0, abs=1e-6)
    assert slowest_id
    # Relative pairwise separation must equal |lead_i - lead_j| (within 5 ms)
    rids = list(true_offsets)
    for i, ra in enumerate(rids):
        for rb in rids[i + 1:]:
            got = abs(result.offsets[ra] - result.offsets[rb])
            exp = abs(true_offsets[ra] - true_offsets[rb])
            assert abs(got - exp) < 0.005, (ra, rb, got, exp)


# ───────────────────────── 6. Jianying draft UUIDs, timing & metadata ─────────────────────────


def _write_tiny_mp4(path: Path, duration: float = 20.0) -> None:
    assert _FFMPEG is not None
    subprocess.run(
        [
            _FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=red:s=320x240:d={duration:.3f}:r=30",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(not _FFMPEG, reason="ffmpeg required")
def test_jianying_unique_uuids_meta_and_20_contiguous_clips_zero_overlap(tmp_path: Path) -> None:
    media = tmp_path / "rec.mp4"
    _write_tiny_mp4(media, 20.0)
    draft_root = tmp_path / "drafts"
    draft_root.mkdir()

    rooms = [jd.RoomDraftSource("r1", "主房", str(media), 0.0, is_main=True)]
    t_cursor = 0.1234567
    clips: list[jd.ClipDraftSource] = []
    for i in range(20):
        nxt = t_cursor + 0.3333333
        clips.append(jd.ClipDraftSource(
            clip_id=f"c{i}", common_start=t_cursor, common_end=nxt,
            label=f"R{i}", precision="exact", confirm_status="user_confirmed", room_id="r1",
        ))
        t_cursor = nxt

    r1 = jd.build_session_draft(
        rooms=rooms, clips=clips,
        options=JianyingDraftOptions(draft_name="LSC_uuid_1", include_recordings=False, text_labels=False),
        draft_root=str(draft_root),
    )
    r2 = jd.build_session_draft(
        rooms=rooms, clips=clips,
        options=JianyingDraftOptions(draft_name="LSC_uuid_2", include_recordings=False, text_labels=False),
        draft_root=str(draft_root),
    )
    assert r1.success and r2.success, f"{r1.error} / {r2.error}"
    assert r1.placed_clip_count == 20

    m1 = json.loads((Path(r1.draft_dir) / "draft_meta_info.json").read_text(encoding="utf-8"))
    m2 = json.loads((Path(r2.draft_dir) / "draft_meta_info.json").read_text(encoding="utf-8"))
    c1 = json.loads((Path(r1.draft_dir) / "draft_content.json").read_text(encoding="utf-8"))
    c2 = json.loads((Path(r2.draft_dir) / "draft_content.json").read_text(encoding="utf-8"))

    assert m1["draft_id"] != m2["draft_id"]
    assert c1["id"] != c2["id"]
    assert m1["draft_id"] != c1["id"]
    for uid in (m1["draft_id"], m2["draft_id"], c1["id"], c2["id"]):
        assert uid == uid.upper()
        assert uuid.UUID(uid).version == 4

    for m, name in ((m1, "LSC_uuid_1"), (m2, "LSC_uuid_2")):
        assert m["draft_name"] == name and m["draft_name"]
        assert m["draft_fold_path"]
        assert m["draft_root_path"]
        assert "draft_materials" in m and isinstance(m["draft_materials"], list)
        assert "tm_draft_removed" in m

    tracks = c1["tracks"]
    assert len(tracks) == 1
    segs = sorted(tracks[0]["segments"], key=lambda s: s["target_timerange"]["start"])
    assert len(segs) == 20
    prev_end: int | None = None
    for s in segs:
        tr = s["target_timerange"]
        start_us = int(tr["start"])
        dur_us = int(tr["duration"])
        assert dur_us > 0
        if prev_end is not None:
            assert start_us >= prev_end, f"overlap detected: start={start_us} < prev_end={prev_end}"
            assert start_us == prev_end, f"gap detected: gap={start_us - prev_end} µs"
        prev_end = start_us + dur_us

    assert r1.draft_id == m1["draft_id"]
    assert r1.draft_format_version
    compat = jd.get_draft_compatibility_metadata(r1.draft_dir)
    assert compat["draft_id"] == m1["draft_id"]
    assert compat["content_id"] == c1["id"]
    assert compat["draft_format_version"] == r1.draft_format_version
