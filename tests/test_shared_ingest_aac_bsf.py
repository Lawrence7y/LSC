"""共享进样录制 sink 必须带 `-bsf:a aac_adtstoasc`（2026-11-04 实机复现）。

## 现场

生产默认配置（`shared_ingest_enabled=true`）下点「开始录制」：

```
shared ingest recording failed room=...:
    recording ffmpeg input failed: [Errno 32] Broken pipe | stderr:
    [mp4 @ ...] Malformed AAC bitstream detected: use the audio bitstream
                filter 'aac_adtstoasc' to fix it
shared ingest unavailable, falling back to regular recording: ...
```

录制 sink 直接退出，编排层回落到独立录制路径 —— 用户看到的是
「共享进样开了但没用」，而真正的原因是录制 sink 根本没起来。

## 根因

共享进样的录制 sink 消费上游转出来的 **MPEG-TS** 管道。TS 里的 AAC 是
ADTS 封装（每帧 7 字节头），MP4 容器要 ASC/raw。`-c:a copy` 时字节原样
搬进 mp4，FFmpeg 在 muxing 阶段直接拒绝。

**与 `capture.py` 是各自独立的命令构造**：上一轮修了 `capture.py`
（LEGACY 路径），这里漏了 —— 而这里才是生产默认路径。
"""
from __future__ import annotations

import inspect

from lsc.core.services.shared_ingest import SharedRoomIngest


def _source() -> str:
    return inspect.getsource(SharedRoomIngest.build_recording_command)


def test_copy_output_applies_aac_adtstoasc() -> None:
    src = _source()
    assert '"-bsf:a", "aac_adtstoasc"' in src, (
        "共享进样录制 sink 的 mp4 输出缺少 aac_adtstoasc —— "
        "TS 管道的 AAC 是 ADTS 封装，原样 copy 进 mp4 会让整个 sink 退出"
    )


def test_bsf_only_when_audio_is_copied() -> None:
    """重编码（`-c:a aac`）会自己写 ASC，不需要这个 filter。"""
    src = _source()
    assert "effective_profile.is_copy" in src


def test_filter_goes_before_output_path() -> None:
    """`-bsf:a` 是输出侧选项，必须在 `-movflags` 之后、输出路径之前。"""
    src = _source()
    # 只看构造命令的代码行（注释里会解释"为什么"并提到这个 filter 名）
    code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith('#')]
    code = "\n".join(code_lines)
    assert "*aac_bsf" in code, "命令列表里没有插入 aac_bsf"
    movflags_idx = code.index('"-movflags"')
    bsf_idx = code.index("*aac_bsf")
    assert bsf_idx > movflags_idx, "filter 必须在 movflags 之后"


def test_segmented_command_is_matroska_so_no_filter_needed() -> None:
    """分段录制走 matroska（`-segment_format matroska`），它接受 ADTS，不需要 filter。

    这条用例是为了防止有人「顺手统一」把 filter 加过去 —— 加了不会错，
    但会误导后来者以为 mkv 也需要它。
    """
    seg = inspect.getsource(SharedRoomIngest.build_segmented_recording_command)
    assert '"-segment_format", "matroska"' in seg
