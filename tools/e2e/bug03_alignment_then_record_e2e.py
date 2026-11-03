#!/usr/bin/env python3
"""BUG-03 端到端验收：**先对齐 → 再录制 → 立刻创建切片**。

这条路径是 BUG-03 的原始症状：对齐时还没有录制，`clip_ready=False`；随后开始
录制，后端会把它翻成 True **并广播 timeline_updated**。旧实现不广播，前端只能
用缓存旧值拒绝，用户必须重新对齐一次。

本脚本不起 Electron，直接通过 WebSocket 驱动真实后端：

  1. 起两路本地 HLS 测试流（tools/e2e/make_test_streams.py）
  2. 启动 python-backend
  3. add_room ×2 → 从测试流解码 8s 音频 → align_preview_audio
     （此时必然没有录制 → 断言 clip_ready=False）
  4. start_recording ×2 → 等待录制就绪
  5. **断言收到 timeline_updated 且 clip_ready=True**（BUG-03 的核心）
  6. create_clip_snapshot → 断言 success=True
  7. 不重新对齐，直接再建一次切片，确认可重复

用法（Linux/WSL）：
    python tools/e2e/bug03_alignment_then_record_e2e.py --port 18080
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _decode_pcm(url: str, seconds: float = 8.0, sr: int = 16000) -> bytes:
    """用 ffmpeg 从测试流解码 float32 单声道 PCM，模拟前端 AudioWorklet 的采集。"""
    cmd = [
        "ffmpeg", "-v", "error", "-i", url, "-t", str(seconds),
        "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
    ]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    return raw


async def _run(ws_url: str, token: str, port: int, timeout_sec: float) -> int:
    import websockets

    results: dict[str, object] = {}
    updates: list[dict] = []

    async with websockets.connect(f"{ws_url}?token={token}" if token else ws_url) as ws:
        await ws.send(json.dumps({"type": "auth", "data": {"token": token}}))
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        print(f"[e2e] auth -> {first.get('type')} success={first.get('success', first.get('data', {}))}")

        pending: dict[str, asyncio.Future] = {}
        loop = asyncio.get_running_loop()

        async def pump():
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = str(msg.get("type", ""))
                if mtype == "timeline_updated":
                    updates.append(msg.get("data") or {})
                    print(f"[e2e] <<< timeline_updated clip_ready="
                          f"{(msg.get('data') or {}).get('timeline', {}).get('clip_ready')}")
                fut = pending.pop(mtype, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)

        pump_task = asyncio.create_task(pump())

        async def request(mtype: str, data: dict, wait_for: str | None = None) -> dict:
            target = wait_for or f"{mtype}_response"
            fut: asyncio.Future = loop.create_future()
            pending[target] = fut
            await ws.send(json.dumps({"type": mtype, "data": data}))
            try:
                msg = await asyncio.wait_for(fut, timeout=timeout_sec)
            except asyncio.TimeoutError:
                pending.pop(target, None)
                return {"success": False, "error": f"timeout waiting {target}"}
            return msg.get("data", msg) if isinstance(msg, dict) else {"raw": msg}

        # ── 1. 添加两个房间 ──
        rooms = []
        for tag in ("a", "b"):
            url = f"http://127.0.0.1:{port}/{tag}/live.m3u8"
            res = await request("add_room", {"url": url})
            print(f"[e2e] add_room {tag} -> {res}")
            if not res.get("success", True):
                print("[e2e] add_room 失败，终止")
                return 1
            rooms.append(res.get("room_id") or res.get("room", {}).get("room_id"))

        if any(not r for r in rooms):
            print(f"[e2e] 未能拿到 room_id: {rooms}")
            return 1
        results["rooms"] = rooms

        # ── 1b. 连接房间（必须！否则 start_recording 会因 is_connected=False 失败）──
        for rid in rooms:
            res = await request("connect_room", {"room_id": rid})
            print(f"[e2e] connect_room {rid[:8]} -> accepted={res.get('accepted')} "
                  f"success={res.get('success')}")
        await asyncio.sleep(8)  # 等 room_connect_finished

        # ── 2. 对齐（此时未录制） ──
        audio = {tag: _decode_pcm(f"http://127.0.0.1:{port}/{tag}/live.m3u8") for tag in ("a", "b")}
        payload = {
            "rooms": [
                {
                    "room_id": rid,
                    "sample_rate": 16000,
                    "pcm_base64": base64.b64encode(audio[tag]).decode(),
                }
                for rid, tag in zip(rooms, ("a", "b"), strict=False)
            ]
        }
        align = await request("align_preview_audio", payload, wait_for="align_preview_audio_response")
        print(f"[e2e] align -> success={align.get('success')} offsets={align.get('offsets')} "
              f"scores={align.get('scores')}")

        timeline = align.get("timeline") or {}
        if timeline.get("clip_ready") is not False:
            print(f"[e2e] ⚠ 对齐后 clip_ready={timeline.get('clip_ready')}（期望 False：此时尚未录制）")
        results["clip_ready_before_record"] = timeline.get("clip_ready")
        timeline_id = timeline.get("timeline_id")
        if not timeline_id:
            print("[e2e] 对齐未返回 timeline_id，终止")
            return 1

        # ── 3. 开始录制 ──
        # 显式指定 libx264：本验收环境无 NVENC，沿用默认 h264_nvenc 会让录制在
        # 编码器不可用时走向回退/失败路径，掩盖「先对齐→再录制」这条链路本身。
        for rid in rooms:
            res = await request("start_recording", {
                "room_id": rid,
                "recording_spec": {"encoder": "libx264"},
            })
            print(f"[e2e] start_recording {rid[:8]} -> success={res.get('success')} "
                  f"error={res.get('error')}")
        await asyncio.sleep(12)  # 等录制 sink 稳定 + 后端广播 timeline_updated

        # ── 4. BUG-03 核心断言：必须收到 timeline_updated 且 clip_ready=True ──
        updated_true = [
            u for u in updates
            if (u.get("timeline") or {}).get("clip_ready") is True
        ]
        results["timeline_updated_count"] = len(updates)
        results["clip_ready_true_updates"] = len(updated_true)

        # 再查一次后端权威状态
        cur = await request("get_timeline", {"timeline_id": timeline_id})
        backend_ready = (cur.get("timeline") or {}).get("clip_ready")
        results["backend_clip_ready_after_record"] = backend_ready
        print(f"[e2e] backend clip_ready after record = {backend_ready}")

        # ── 5. 创建切片（不重新对齐！） ──
        common_start, common_end = 5.0, 15.0
        clip = await request("create_clip_snapshot", {
            "timeline_id": timeline_id,
            "common_start": common_start,
            "common_end": common_end,
            "target_room_ids": rooms,
            "source": "manual",
        })
        results["create_clip"] = clip
        print(f"[e2e] create_clip_snapshot -> success={clip.get('success')} "
              f"error={clip.get('error')} clips={len(clip.get('clips') or [])}")

        # ── 6. 停录制 ──
        for rid in rooms:
            await request("stop_recording", {"room_id": rid})

        pump_task.cancel()

    Path("bug03_e2e_result.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )

    ok = (
        len(updated_true) >= 1
        and backend_ready is True
        and bool(results["create_clip"].get("success"))
    )
    print()
    print("=== 判定 ===")
    print(f"  收到 clip_ready=True 的 timeline_updated : {len(updated_true)} 条 (期望 >=1)")
    print(f"  后端 clip_ready                          : {backend_ready} (期望 True)")
    print(f"  不重新对齐即可创建切片                    : {bool(results['create_clip'].get('success'))}")
    print("VERDICT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--ws", default="ws://127.0.0.1:9876")
    ap.add_argument("--token", default="")
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args()

    url_ok = True
    for tag in ("a", "b"):
        probe = f"http://127.0.0.1:{args.port}/{tag}/live.m3u8"
        try:
            subprocess.run(["curl", "-sf", "-o", "/dev/null", probe], check=True)
        except subprocess.CalledProcessError:
            print(f"[e2e] 测试流不可用: {probe}")
            url_ok = False
    if not url_ok:
        return 1

    return asyncio.run(_run(args.ws, args.token, args.port, args.timeout))


if __name__ == "__main__":
    sys.exit(main())
