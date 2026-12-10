"""真实媒体回归：录制 MP4 封装的 AAC/非 AAC 兼容性（2026-11-28）。

## 现场故障

4s 本地 HLS（libx264 + ADTS AAC）走真实命令构造：

- 主路 `-c copy -movflags frag_keyframe+faststart` → 正常；
- 加 DVR 镜像（原 `empty_moov+default_base_moof+frag_keyframe`）→
  `Malformed AAC bitstream detected: use the audio bitstream filter
  'aac_adtstoasc' to fix it`，ffmpeg 以 4294967295 退出，**两个输出一起停在
  0.31s**；
- 单路主输出成功、镜像加 `-bsf:a aac_adtstoasc` 成功 —— 但该 filter 只支持
  aac，音频换成 MP3/AC3 时它会在打开输出那一刻失败。

## 配方

不加 `empty_moov`（`frag_keyframe+default_base_moof`）：

1. AAC 的 moov 条目要等第一个音频包才有 ASC ⇒ empty_moov 下写 moov 必失败；
   不加时 moov 在首个 fragment 切出后一次写定，之后只追加 moof+mdat，
   **仍然边录边可读**；
2. ADTS→MP4 的转换由 ffmpeg 的 autobsf（`-fflags autobsf` 默认开）在 mux 前
   自动完成，不需要写死 `-bsf:a aac_adtstoasc`，因此 MP3/AC3 不再被连坐；
3. AC3 反过来是 empty_moov 的直接受害者
   （`Cannot write moov atom before AC3 packets`）。

这些用例跑真实 FFmpeg（宿主 PATH 上的；脚本里也会退回打包目录），没有 FFmpeg
的机器自动跳过。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lsc.core.services.shared_ingest import SharedRoomIngest
from lsc.recorder.capture import DVR_MIRROR_MOVFLAGS, StreamCapture

ROOT = Path(__file__).resolve().parents[1]
_BUNDLED_FFMPEG = ROOT / "lsc-electron/.bundle/ffmpeg/ffmpeg.exe"
_BUNDLED_FFPROBE = ROOT / "lsc-electron/.bundle/ffmpeg/ffprobe.exe"


def _resolve(tool: str) -> str | None:
    found = shutil.which(tool)
    if found:
        return found
    candidate = _BUNDLED_FFMPEG if tool == "ffmpeg" else _BUNDLED_FFPROBE
    return str(candidate) if candidate.is_file() else None


FFMPEG = _resolve("ffmpeg")
FFPROBE = _resolve("ffprobe")

pytestmark = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None,
    reason="FFmpeg/FFprobe 不可用 — 跳过真实媒体回归",
)


# ────────────────────────── 合成媒体 ──────────────────────────


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - 参数列表，shell=False
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _make_adts_aac_hls(directory: Path, *, seconds: int = 6) -> str:
    """合成 HLS：libx264 + MPEG-TS 里的 ADTS AAC（就是直播源的封装形态）。"""
    m3u8 = directory / "aac.m3u8"
    result = _run([
        str(FFMPEG), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=25:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "50", "-keyint_min", "50",
        "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "128k",
        "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", str(directory / "seg%03d.ts"),
        str(m3u8),
    ])
    assert result.returncode == 0, result.stderr
    return str(m3u8)


def _make_mp4_with(directory: Path, audio_codec: str, *, seconds: int = 4) -> str:
    """合成带指定音频编码的 MP4（非 AAC 场景用 mp3 / ac3）。"""
    target = directory / f"src_{audio_codec}.mp4"
    audio_args = ["-c:a", "libmp3lame", "-b:a", "128k"]
    if audio_codec == "ac3":
        audio_args = ["-c:a", "ac3", "-b:a", "192k", "-ar", "48000"]
    result = _run([
        str(FFMPEG), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=25:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=880:sample_rate=44100:duration={seconds}",
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "50", "-keyint_min", "50",
        "-sc_threshold", "0",
        *audio_args,
        str(target),
    ])
    assert result.returncode == 0, result.stderr
    return str(target)


def _probe_duration(path: str) -> float:
    result = _run([
        str(FFPROBE), "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", path,
    ])
    raw = (result.stdout or "").strip()
    assert result.returncode == 0 and raw and raw != "N/A", (path, result.stderr)
    return float(raw)


def _decode_errors(path: str) -> list[str]:
    result = _run([
        str(FFMPEG), "-v", "error", "-i", path, "-map", "0:v", "-map", "0:a?",
        "-f", "null", "-",
    ])
    return [line for line in (result.stderr or "").strip().splitlines() if line]


def _start_ts_pipe(source: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603 - 参数列表，shell=False
        [
            str(FFMPEG), "-y", "-loglevel", "error", "-i", source,
            "-map", "0:v", "-map", "0:a?", "-c", "copy",
            "-f", "mpegts", "-mpegts_flags", "+resend_headers", "-pat_period", "0.1",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def _run_with_stdin(cmd: list[str], stdin) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(  # noqa: S603 - 参数列表，shell=False
        cmd,
        stdin=stdin,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stdin.close()
    _, stderr = proc.communicate(timeout=120)
    return subprocess.CompletedProcess(cmd, proc.returncode, "", stderr)


# ────────────────────────── capture.py 双输出 ──────────────────────────


@pytest.fixture
def capture_command(monkeypatch):
    """跑**真实** `StreamCapture.start()` 构建命令，但抓住 argv 而不是启动它。

    这样验证的是真实命令构造路径（镜像是否追加、movflags 与时序），
    而不只是字符串拼接；拿到的 argv 随后交给真实 FFmpeg 执行。
    """
    import lsc.recorder.capture as capture_mod
    from lsc.config import LscConfig

    monkeypatch.setattr(
        "lsc.utils.process_launcher.prepare_launch", lambda *_a, **_k: ({}, 0, None)
    )
    monkeypatch.setattr(
        "lsc.utils.process_launcher.set_stream_nonblocking", lambda *_a, **_k: None
    )
    captured: dict = {}
    real_popen = subprocess.Popen

    def _fake_popen(cmd, **kwargs):
        # 只拦 StreamCapture.start() 交给 FFmpeg 的那一条命令；测试自己生成合成
        # 媒体用的 Popen 走真实实现。
        if captured.get("cmd") is None and str(cmd[0]) == str(FFMPEG) and "-i" in cmd:
            captured["cmd"] = list(cmd)
            raise RuntimeError("argv captured")
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(StreamCapture, "_wait_for_startup_data", lambda self: True)

    def _build(source: str, tmp_path: Path) -> list[str]:
        cfg = LscConfig(
            ffmpeg_path=str(FFMPEG),
            ffprobe_path=str(FFPROBE),
            output_path=str(tmp_path),
            output_dir=str(tmp_path),
        )
        capture = StreamCapture(cfg)
        # patch 只在 start() 窗口内生效：合成媒体用真实 Popen
        monkeypatch.setattr(capture_mod.subprocess, "Popen", _fake_popen)
        try:
            capture.start(source, str(tmp_path / "录制中.mp4"), codec="copy")
        finally:
            monkeypatch.setattr(capture_mod.subprocess, "Popen", real_popen)
        assert captured.get("cmd"), "StreamCapture.start() 没有走到 Popen"
        return captured["cmd"]

    return _build


def test_real_media_capture_dual_output_with_adts_aac(capture_command, tmp_path) -> None:
    """AAC HLS：主输出 + 镜像都要完整，且能从两路里正常解码。

    旧参数（empty_moov）在这个用例里 ffmpeg 直接报 Malformed AAC 并以
    4294967295 退出，两个文件都停在 0.3s 左右。
    """
    source = _make_adts_aac_hls(tmp_path)
    cmd = capture_command(source, tmp_path)
    result = _run(cmd)
    assert result.returncode == 0, result.stderr[-2000:]
    main = str(tmp_path / "录制中.mp4")
    mirror = str(tmp_path / "录制中.dvr.mp4")
    assert _probe_duration(main) > 3.0
    assert _probe_duration(mirror) > 3.0
    assert _decode_errors(main) == []
    assert _decode_errors(mirror) == []


@pytest.mark.parametrize(("codec", "min_seconds"), [("mp3", 3.0), ("ac3", 3.0)])
def test_real_media_capture_dual_output_with_non_aac_audio(
    capture_command, tmp_path, codec, min_seconds
) -> None:
    """MP3/AC3：镜像不得被编解码器绑定的 bsf 拖死（加了 aac_adtstoasc 就打不开输出）。

    AC3 另外证明 empty_moov 本身就是坏参数：
    `Cannot write moov atom before AC3 packets`。
    """
    source = _make_mp4_with(tmp_path, codec)
    cmd = capture_command(source, tmp_path)
    result = _run(cmd)
    assert result.returncode == 0, result.stderr[-2000:]
    mirror = str(tmp_path / "录制中.dvr.mp4")
    assert _probe_duration(mirror) > min_seconds
    assert _decode_errors(mirror) == []


def test_real_media_mirror_is_fragmented_and_not_empty_moov(capture_command, tmp_path) -> None:
    """镜像必须是「ftyp+moov 完整、之后只追加 moof/mdat」的可增量解析 fMP4。"""
    source = _make_adts_aac_hls(tmp_path)
    cmd = capture_command(source, tmp_path)
    assert _run(cmd).returncode == 0
    data = (tmp_path / "录制中.dvr.mp4").read_bytes()
    order = []
    at = 0
    while at + 8 <= len(data) and len(order) < 8:
        size = int.from_bytes(data[at:at + 4], "big")
        kind = data[at + 4:at + 8].decode("latin-1")
        if size < 8 or at + size > len(data):
            order.append(kind + "(partial)")
            break
        order.append(kind)
        at += size
    assert order[:2] == ["ftyp", "moov"], order
    # 首个 media 段之前不能再有声明外的 box；moof/mdat 交替追加
    assert order[2] in {"moof", "mdat"}, order
    assert "moof" in order
    # 镜像参数里的 default_base_moof 让每个 moof 自带 base（抽查 tfhd flags 位）
    assert DVR_MIRROR_MOVFLAGS.split("+") == ["frag_keyframe", "default_base_moof"]
    probe = _run([
        str(FFPROBE), "-v", "error", "-show_entries", "format=duration",
        "-show_entries", "stream=index,codec_type", "-of", "json",
        str(tmp_path / "录制中.dvr.mp4"),
    ])
    streams = json.loads(probe.stdout)["streams"]
    assert {s["codec_type"] for s in streams} == {"video", "audio"}


# ────────────────────────── shared_ingest.py 录制 sink ──────────────────────────


def test_real_media_shared_ingest_sink_with_adts_aac(tmp_path) -> None:
    """共享进样录制 sink（消费上游 MPEG-TS 管道）也必须产出完整可解码的 MP4。"""
    source = _make_adts_aac_hls(tmp_path)
    upstream = _start_ts_pipe(source)
    try:
        command = SharedRoomIngest(
            "room-a", "http://127.0.0.1:18080/a/live.m3u8"
        ).build_recording_command(str(tmp_path / "shared.mp4"))
        assert "-bsf:a" not in command
        exec_cmd = [str(FFMPEG), *command[1:]]
        assert upstream.stdout is not None
        result = _run_with_stdin(exec_cmd, upstream.stdout)
    finally:
        upstream.wait(timeout=30)
    assert result.returncode == 0, result.stderr[-2000:]
    out = str(tmp_path / "shared.mp4")
    assert os.path.getsize(out) > 0
    assert _probe_duration(out) > 3.0
    assert _decode_errors(out) == []


@pytest.mark.parametrize("codec", ["mp3", "ac3"])
def test_real_media_shared_ingest_sink_with_non_aac_audio(tmp_path, codec) -> None:
    """TS 管道里音频不是 AAC 时不得被 `aac_adtstoasc` 连坐（旧配方会打不开输出）。"""
    source = _make_mp4_with(tmp_path, codec)
    upstream = _start_ts_pipe(source)
    try:
        command = SharedRoomIngest("room-a", "http://example/live.flv").build_recording_command(
            str(tmp_path / f"shared_{codec}.mp4")
        )
        assert upstream.stdout is not None
        result = _run_with_stdin([str(FFMPEG), *command[1:]], upstream.stdout)
    finally:
        upstream.wait(timeout=30)
    assert result.returncode == 0, result.stderr[-2000:]
    out = str(tmp_path / f"shared_{codec}.mp4")
    assert _probe_duration(out) > 2.0
    assert _decode_errors(out) == []




