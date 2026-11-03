"""导出硬解失败必须能降级到软解（2026-11-04 实机复现的导出卡死）。

## 现场

两路本地 HLS，录制正常、打标正常、点导出后：

- 后端打印 `export ffmpeg: codec=h264_nvenc hwaccel=-hwaccel cuda -c:v h264_cuvid`；
- 之后**再无任何日志** —— 没有进度、没有 `clip_completed`、没有失败；
- 前端导出按钮一直转，切片永远停在「导出中」。

手动跑同一条命令得到真因：

    [h264_cuvid @ ...] Codec h264_cuvid is not supported with this chroma format.
    [dec:h264_cuvid @ ...] Error while opening decoder: Invalid argument

录制文件是 **yuv444p**（部分直播源 / 测试流就是 4:4:4），而 `h264_cuvid`
只支持 4:2:0。

## 为什么没降级

`clip.py` 的失败分支写的是：

    if use_gpu_filters:  -> _export_cpu_fallback(...)      # 换的是滤镜
    else:                -> 直接 return ExportResult(False) # 没有任何降级

而 `_export_cpu_fallback` 本身仍带 `prefer_cuvid=True` —— 它换的是**滤镜**，
不是**解码器**，对"解码器打不开"这类失败无效。

修复：新增 `_export_sw_decode_retry`（完全不带 `-hwaccel` / `-c:v *_cuvid`），
接到两条 `else` 分支上。实测同一条切点用 `libx264` 软解可以正常export。
"""
from __future__ import annotations

import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIP = (ROOT / "lsc/exporter/clip.py").read_text(encoding="utf-8")


def test_sw_decode_retry_exists_and_takes_no_hwaccel_args() -> None:
    """软解重试必须存在，且**命令里不能出现任何硬解参数**。

    这是它与 `_export_cpu_fallback` 的关键差别：后者带 `prefer_cuvid=True`，
    对"解码器不支持该像素格式"完全无效（实测就是这样卡住的）。
    """
    from lsc.exporter.clip import ClipExporter

    assert hasattr(ClipExporter, "_export_sw_decode_retry")
    src = inspect.getsource(ClipExporter._export_sw_decode_retry)
    # 只看**构造命令**的那几行 —— docstring 里会解释"为什么不能用 cuvid"，
    # 直接全文搜会把说明文字当成违规。
    cmd_lines = [ln for ln in src.splitlines() if "cmd" in ln or "hwaccel" in ln.lower()]
    cmd_text = "\n".join(cmd_lines)
    assert "input_hwaccel_args(" not in src, "软解重试不得再请求硬解"
    assert "prefer_cuvid" not in cmd_text, "软解重试的命令构造里不得出现 prefer_cuvid"


def test_both_failure_branches_fall_back_to_sw_decode() -> None:
    """两条失败分支（有/无进度回调）都要能降级。

    只接一条的话，`export_clip_by_id`（会带回调）能降级而批量导出（不带）不能，
    表现为"手动导能出、批量导卡死"这种更难定位的差异。
    """
    body = CLIP.split("def export_clip(", 1)[1]
    assert body.count("self._export_sw_decode_retry(") >= 2, (
        "有/无进度回调两条失败分支各需一处调用"
    )


def test_sw_decode_retry_preserves_encoder_profile() -> None:
    """软解只换**解码**：编码参数仍走 effective_profile（NVENC 仍可用）。"""
    from lsc.exporter.clip import ClipExporter

    src = inspect.getsource(ClipExporter._export_sw_decode_retry)
    assert "effective_profile.ffmpeg_video_args()" in src


def test_sw_decode_retry_has_watchdog() -> None:
    """软解重试同样要有 watchdog，否则换一条路径继续挂死。"""
    from lsc.exporter.clip import ClipExporter

    src = inspect.getsource(ClipExporter._export_sw_decode_retry)
    assert "compute_export_watchdog_timeout" in src
    assert "kill_process_tree" in src
