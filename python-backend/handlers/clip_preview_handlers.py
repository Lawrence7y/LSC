"""导出前画面预览 WebSocket handler（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_clip_preview_handlers` 注入。

## 为什么单独一个模块

`render_clip_preview` 是导出弹窗里"入点 / 中点 / 出点"三张缩略图的唯一来源。
它的三个判据看起来琐碎，但每一个错了用户都能直接看到：

1. **三个时间点 = `start` / `(start+end)/2` / `end`**（不是 `start+固定偏移`）；
2. **每帧抽一个 0.8s 窗口**（`t0 = max(0, pt - 0.4)`）而不是单帧 ——
   直播源的关键帧间隔可能 2s，抽单帧经常拿到黑屏；
3. **抽不到帧时返回 `None` 占位**，绝不塌缩数组 —— 前端按下标对应
   入/中/出三点，少一个元素会把"中点"显示成"出点"。
"""
from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Callable
from typing import Any

_log = logging.getLogger('lsc.handlers')


def register_clip_preview_handlers(
    server,
    *,
    manager,
    recording_executor,
    load_config: Callable[[], object],
    is_file: Callable[[str], bool],
    which: Callable[[str], str | None],
    extract_frames: Callable[..., list],
    encode_jpeg: Callable[[Any], tuple[bool, Any]],
) -> None:
    """注册 `render_clip_preview`。

    Args:
        server: WebSocket server（提供 `.on`）。
        manager: `RoomOrchestrator`（读 `record_output_path`）。
        recording_executor: 录制/抽帧线程池（抽帧是 CPU 密集，不能占事件循环）。
        load_config: 读 `LscConfig`（拿 ffmpeg 路径）。
        is_file: `os.path.isfile`（可替换，便于测试）。
        which: `shutil.which`（ffmpeg 回退查找）。
        extract_frames: 抽帧实现（真实现见 `valorant_ocr_rounds`）。
        encode_jpeg: JPEG 编码（`cv2.imencode` 的薄包装）。
    """

    @server.on('render_clip_preview')
    async def handle_render_clip_preview(data):
        """从录制文件抽入点/中点/出点三帧，供导出前画面预览。"""
        room_id = data.get('room_id')
        try:
            start = float(data.get('start', 0.0))
            end = float(data.get('end', 0.0))
        except (TypeError, ValueError):
            return {'success': False, 'error': '时间参数无效'}
        if not room_id or not (end > start):
            return {'success': False, 'error': '参数无效'}
        room = manager.get_room(room_id)
        if room is None:
            return {'success': False, 'error': '房间不存在'}
        path = getattr(room, 'record_output_path', '')
        if not path or not is_file(path):
            return {'success': False, 'error': '该房间没有录制文件'}

        def _render() -> list[str | None]:
            cfg = load_config()
            ffmpeg_path = getattr(cfg, 'ffmpeg_path', '') or which("ffmpeg") or "ffmpeg"
            frames: list[str | None] = []
            # 三点：入 / 中 / 出（中点用 (start+end)/2，不是固定偏移）
            for pt in (start, (start + end) / 2.0, end):
                # 抽 0.8s 窗口而不是单帧：关键帧间隔可能 2s，单帧常拿到黑屏
                t0 = max(0.0, pt - 0.4)
                got = extract_frames(
                    video_path=path,
                    start_sec=t0,
                    end_sec=t0 + 0.8,
                    fps=1,
                    ffmpeg_path=ffmpeg_path,
                    overlap_sec=0.0,
                )
                if not got:
                    frames.append(None)
                    continue
                ok, buf = encode_jpeg(got[0][1])
                frames.append(base64.b64encode(buf.tobytes()).decode('ascii') if ok else None)
            return frames

        frames = await asyncio.get_running_loop().run_in_executor(
            recording_executor, _render,
        )
        return {'success': True, 'frames': frames, 'start': start, 'end': end}
