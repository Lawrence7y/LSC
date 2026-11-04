"""导出不得把空产物当成功（2026-11-04 实机复现）。

## 现场

E2E 脚本对一段**只有 40 秒**的录制请求导出 `45 → 60` 秒（时间范围完全
落在文件之外）。两次导出都返回 `success: True`，目录里也确实出现了两个
文件 —— 但每个只有 **262 字节**，`ffprobe` 报 `duration=N/A`。

用户在切片列表里看到「导出完成」，点开什么都没有。

## 根因

`_export_clip_impl` 只检查 `os.path.isfile(output_path)`。超出范围的请求
会让 FFmpeg "成功"退出并写出一个 header-only 的 mp4，`returncode == 0`，
于是 `isfile` 为真 ⇒ 判成功。

修复：文件 < 1 KiB 判失败并给出可操作的错误（"时间范围可能超出录制文件长度"）。

## 为什么阈值是 1 KiB

真实切片最小也有几十 KB；低于 1 KiB 只可能是空容器。取得太小（如 1 字节）
挡不住 header-only 的 262 字节；取得太大（如 1 MB）会误伤极短片段。
"""
from __future__ import annotations

import inspect

from lsc.exporter import clip as clip_mod
from lsc.exporter.clip import ClipExporter


def test_min_valid_bytes_constant_is_sane() -> None:
    """阈值必须能挡住实测的 262 字节空容器，又不能大到误伤真实切片。"""
    value = clip_mod._MIN_VALID_EXPORT_BYTES
    assert value > 262, "挡不住实测的空容器（262 字节）"
    assert value <= 4096, "阈值过大，可能误伤极短片段"


def test_empty_output_is_rejected() -> None:
    """结构守卫：大小校验必须在返回成功之前。"""
    src = inspect.getsource(ClipExporter._export_clip_impl)
    size_idx = src.index("os.path.getsize(output_path)")
    guard_idx = src.index("_MIN_VALID_EXPORT_BYTES")
    assert guard_idx > size_idx, "空产物校验必须在使用文件大小之后"

    # 校验块必须真的返回失败
    tail = src[guard_idx:]
    assert "ExportResult(" in tail[:800]
    assert "False" in tail[:400]


def test_guard_message_is_actionable() -> None:
    """错误信息要说清"可能是时间范围超出录制"，否则用户只会反复重试。"""
    src = inspect.getsource(ClipExporter._export_clip_impl)
    idx = src.index("_MIN_VALID_EXPORT_BYTES")
    block = src[idx:idx + 600]
    assert "超出录制文件长度" in block or "时间范围" in block


def test_guard_cleans_up_the_empty_file() -> None:
    """留着一个 0 字节的"导出产物"会让用户困惑，也会占位后续同名导出。"""
    src = inspect.getsource(ClipExporter._export_clip_impl)
    idx = src.index("_MIN_VALID_EXPORT_BYTES")
    block = src[idx:idx + 600]
    assert "_cleanup_tmp(output_path)" in block
