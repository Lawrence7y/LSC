"""并发导出不得互相覆盖（2026-11-04 实机复现）。

## 现场

两路共享进样录制正常，一键对齐成功（`content_offset=2.148s`，
`clip_ready=true`），用 `create_clip_snapshot` 创建同组两条切片
（公共轴 `300→320`，两路各一条）后依次 `export_clip_by_id`。

两条都报 `success: True, queued: True`，日志也各自 `export completed`。
但目录里**只有一个文件**：

```
直链/直链/clip.mp4   1,486,825 bytes   20.000s
```

前一条被后一条**静默覆盖**，没有任何报错。

## 根因

`export_clip` 在**开头**用 `os.path.exists` 挑一个不冲突的名字，然后跑完整个
FFmpeg 转码（十几秒）才 `os.replace`。并发导出（`export_max_concurrent=2`）时
两条任务在同一瞬间都看到 `clip.mp4` 不存在、都选定这个名字，最后两次
`os.replace` 落到同一路径。

修复：`_reserve_output_path` 用 `O_CREAT|O_EXCL`（文件系统级原子操作）
在 rename 前**再抢一次名字**，并发下只有一个能占到。
"""
from __future__ import annotations

import os
import threading

from lsc.exporter.clip import _reserve_output_path


def test_reserve_returns_first_free_name(tmp_path) -> None:
    base = str(tmp_path / "clip.mp4")
    got = _reserve_output_path(base)
    assert got == base
    # 占位文件**必须留着**：它是"这个名字已被占用"的唯一持久凭证。
    # 早期版本抢到后立即删除，并发调用又抢到同一个名字，等于没修。
    assert os.path.exists(got)
    assert os.path.getsize(got) == 0


def test_reserve_skips_existing_files(tmp_path) -> None:
    base = str(tmp_path / "clip.mp4")
    (tmp_path / "clip.mp4").write_bytes(b"x")
    (tmp_path / "clip_1.mp4").write_bytes(b"x")
    assert _reserve_output_path(base) == str(tmp_path / "clip_2.mp4")


def test_concurrent_reservations_never_collide(tmp_path) -> None:
    """并发抢占同一个 base 时，每个线程必须拿到**不同**的名字。

    这是本条修复的核心：修复前两条导出会落到同一个路径。
    """
    base = str(tmp_path / "clip.mp4")
    results: list[str] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            got = _reserve_output_path(base)
            if got is not None:
                results.append(got)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert len(results) == 12
    assert len(set(results)) == 12, f"并发抢占出现重复名字: {results}"
    # 每个名字都对应一个留下的占位文件 —— 这正是它们互不冲突的原因
    for path in results:
        assert os.path.exists(path), f"占位文件不见了: {path}"


def test_missing_video_extension_still_works(tmp_path) -> None:
    """不带 .mp4 后缀时也能工作（防御性，当前调用方总会带）。"""
    base = str(tmp_path / "clip")
    got = _reserve_output_path(base)
    assert got == base + ".mp4"


def test_returns_none_when_directory_missing(tmp_path) -> None:
    """目录不存在时返回 None 而不是抛异常 —— 调用方要能干净地报错。"""
    assert _reserve_output_path(str(tmp_path / "no-such-dir" / "clip.mp4")) is None


def test_export_clip_calls_reserve_before_rename() -> None:
    """结构守卫：`os.replace` 之前必须有一次 `_reserve_output_path`。

    删掉它就会回到"先查后用"的竞态 —— 并发导出再次互相覆盖。
    """
    import inspect

    from lsc.exporter.clip import ClipExporter

    # 真正的实现体在 `_export_clip_impl`（`export_clip` 是外层包装）
    src = inspect.getsource(ClipExporter._export_clip_impl)
    reserve_idx = src.index("_reserve_output_path(")
    replace_idx = src.index("os.replace(tmp_output_path", reserve_idx)
    assert reserve_idx < replace_idx, "_reserve_output_path 必须在 os.replace 之前"
