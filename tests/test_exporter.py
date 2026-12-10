"""Tests for ClipExporter, ExportResult, and I/O paths."""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from lsc.exporter.clip import ClipExporter, ExportResult


@pytest.fixture
def exporter(sample_config):
    return ClipExporter(sample_config)


class TestExportResult:
    def test_success_result(self):
        r = ExportResult(True, "/path/to/clip.mp4", 1, "test_clip", 10.0, 5.5)
        assert r.success is True
        assert r.output_path == "/path/to/clip.mp4"
        assert r.clip_index == 1
        assert r.title == "test_clip"
        assert r.duration == 10.0
        assert r.file_size_mb == 5.5
        assert r.error == ""
        assert r.thumbnail_path == ""

    def test_failure_result(self):
        r = ExportResult(False, "", 1, "test_clip", error="Video not found")
        assert r.success is False
        assert r.error == "Video not found"

    def test_defaults(self):
        r = ExportResult(True, "/path", 0, "")
        assert r.duration == 0.0
        assert r.file_size_mb == 0.0
        assert r.thumbnail_path == ""
        assert r.error == ""


class TestClipExporter:
    def test_export_clip_nonexistent_video(self, exporter, tmp_path):
        result = exporter.export_clip(
            "/nonexistent/video.mp4", 0.0, 10.0, str(tmp_path)
        )
        assert result.success is False
        assert "not found" in result.error.lower()

    def test_export_clip_short_duration(self, exporter, tmp_path):
        dummy = tmp_path / "video.mp4"
        dummy.write_bytes(b"fake")
        result = exporter.export_clip(
            str(dummy), 5.0, 5.5, str(tmp_path / "output")
        )
        assert result.success is False
        assert "short" in result.error.lower()


class TestExporterIO:
    def test_export_nonexistent_video(self, exporter, tmp_path):
        result = exporter.export_clip("/nonexistent/video.mp4", 0, 10, str(tmp_path))
        assert not result.success
        assert "not found" in result.error.lower()

    def test_export_short_duration(self, exporter, tmp_path):
        dummy = tmp_path / "video.mp4"
        dummy.write_bytes(b"fake")
        result = exporter.export_clip(str(dummy), 5.0, 5.5, str(tmp_path / "out"))
        assert not result.success
        assert "short" in result.error.lower()

    def test_export_ffmpeg_timeout(self, exporter, tmp_path, monkeypatch):
        # 这条用例全局 patch 了 subprocess.run，而导出路径会做本机硬件探测
        # （nvenc/d3d11va 都是起子进程）⇒ 探测会被 mock 连带打断，报的是
        # "Command 'ffmpeg' timed out" 之类与用例意图无关的错。
        # 这里把硬解参数钉成空：本用例守的是 FFmpeg 超时的错误处理。
        import lsc.exporter.clip as clip_mod

        monkeypatch.setattr(clip_mod, "input_hwaccel_args", lambda **kwargs: [])
        dummy = tmp_path / "video.mp4"
        dummy.write_bytes(b"fake")
        with patch('subprocess.run') as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(cmd="ffmpeg", timeout=300)
            result = exporter.export_clip(str(dummy), 0, 10, str(tmp_path / "out"))
            assert not result.success
            assert "timed out" in result.error.lower()

    def test_export_ffmpeg_error(self, exporter, tmp_path, monkeypatch):
        # 同上：钉住硬解探测，避免被 patch('subprocess.run') 连带打断。
        import lsc.exporter.clip as clip_mod

        monkeypatch.setattr(clip_mod, "input_hwaccel_args", lambda **kwargs: [])
        dummy = tmp_path / "video.mp4"
        dummy.write_bytes(b"fake")
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stderr="ffmpeg error")
            result = exporter.export_clip(str(dummy), 0, 10, str(tmp_path / "out"))
            assert not result.success
            assert "ffmpeg error" in result.error


def test_parse_ffmpeg_progress_line_extracts_out_time_ms() -> None:
    from lsc.exporter.clip import parse_ffmpeg_progress_line

    state = {}
    parse_ffmpeg_progress_line("out_time_ms=15000000", state)
    assert state["out_time_ms"] == 15000000
    assert state["out_time_us"] == 15000000


def test_parse_ffmpeg_progress_line_supports_new_out_time_us() -> None:
    from lsc.exporter.clip import parse_ffmpeg_progress_line

    state = {}
    parse_ffmpeg_progress_line("out_time_us=2500000", state)
    assert state["out_time_us"] == 2500000


def test_parse_ffmpeg_progress_line_supports_clock_time() -> None:
    from lsc.exporter.clip import parse_ffmpeg_progress_line

    state = {}
    parse_ffmpeg_progress_line("out_time=00:01:02.500000", state)
    assert state["out_time_us"] == 62_500_000


class TestExportCpuFallback:
    def test_export_cpu_fallback_uses_popen_and_on_process(
        self, exporter, tmp_path, monkeypatch,
    ) -> None:
        import inspect

        from lsc.config import ExportProfile

        on_process_calls: list[object] = []
        mock_proc = MagicMock()
        mock_proc.wait.return_value = 0

        def fake_popen(cmd, **kwargs):
            return mock_proc

        monkeypatch.setattr("lsc.exporter.clip.subprocess.Popen", fake_popen)
        monkeypatch.setattr(exporter, "_probe_codec_name", lambda _p: "h264")
        monkeypatch.setattr(exporter, "_probe_source_video", lambda _p: ((1920, 1080), 30.0))

        tmp_out = tmp_path / "out_tmp.mp4"
        tmp_out.write_bytes(b"mp4")

        profile = ExportProfile(codec="libx264", preset="medium")
        ok = exporter._export_cpu_fallback(
            video_path=str(tmp_path / "src.mp4"),
            start_sec=0.0,
            duration=5.0,
            effective_profile=profile,
            tmp_output_path=str(tmp_out),
            env={},
            creation_flags=0,
            cwd=None,
            progress_callback=None,
            on_process=lambda p: on_process_calls.append(p),
        )

        assert ok is True
        assert on_process_calls == [mock_proc]
        mock_proc.wait.assert_called_once()
        source = inspect.getsource(exporter._export_cpu_fallback)
        assert "subprocess.run" not in source

    def test_export_cpu_fallback_source_guard_no_subprocess_run(self) -> None:
        import inspect

        from lsc.exporter.clip import ClipExporter

        source = inspect.getsource(ClipExporter._export_cpu_fallback)
        assert "subprocess.run" not in source
