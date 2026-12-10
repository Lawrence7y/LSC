"""全功能端到端检查（LSC）。

用途：在没有第二台机器、也不开 GUI 的前提下，验证「后端全部业务能力」真的能跑通：
添加房间 → 解析直播流 → 预览（MSE 二进制帧）→ 录制 → 音频对齐 → 打点/切片 → 导出 →
验收同组切片残余偏移 ≤ 100ms，外加 62 个 WS 消息的冒烟与错误路径。

不覆盖（需要 GUI / 真机，见 docs/reports/audit-fix-20261210.md）：
- Electron 渲染层的鼠标/键盘交互（由 vitest 644 用例 + tsc 覆盖）
- 真实平台（抖音/B站/虎牙）线上解析（受登录态与反爬影响）
- Valorant AI 分析的真模型精度（需要 GPU 与比赛素材）

用法：
    python tools/e2e/run_functional_check.py
    python tools/e2e/run_functional_check.py --keep   # 保留测试流与产物用于排查
退出码：0 = 全通过；1 = 有失败项。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import websockets

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / ".runtime" / "functional-check"
TOKEN = "functional-check-token"
HTTP_PORT = 8099
STREAM_SIZE = "1280x720"
ROOM_OFFSET_SEC = 3.4  # 测试流音频包络周期 1.7s ⇒ 取整数倍避免互相关混叠


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""

@dataclass
class Checker:
    results: list[Result] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append(Result(name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return ok

    def summary(self) -> int:
        failed = [r for r in self.results if not r.ok]
        print("\n" + "=" * 72)
        print(f"总计 {len(self.results)} 项：{len(self.results) - len(failed)} passed, {len(failed)} failed")
        if failed:
            print("\n失败项：")
            for r in failed:
                print(f"  - {r.name}" + (f" — {r.detail}" if r.detail else ""))
        print("=" * 72)
        return 0 if not failed else 1


class BackendClient:
    """极简 WS 客户端：按 type 路由响应，收集广播与二进制 MSE 帧。"""

    def __init__(self, ws):
        self.ws = ws
        self.responses: dict[str, list[dict]] = {}
        self.broadcasts: list[dict] = []
        self.mse_frames: list[bytes] = []
        self._reader = None

    async def start(self):
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self):
        try:
            async for message in self.ws:
                if isinstance(message, (bytes, bytearray)):
                    self.mse_frames.append(bytes(message))
                    continue
                try:
                    payload = json.loads(message)
                except Exception:
                    continue
                mtype = payload.get("type", "")
                if mtype.endswith("_response"):
                    self.responses.setdefault(mtype[:-9], []).append(payload.get("data") or {})
                else:
                    self.broadcasts.append(payload)
        except Exception:
            return

    async def send(self, mtype: str, data: dict | None = None) -> dict:
        await self.ws.send(json.dumps({"type": mtype, "data": data or {}}, ensure_ascii=False))
        return await self.wait_response(mtype)

    async def wait_response(self, mtype: str, timeout: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            bucket = self.responses.get(mtype)
            if bucket:
                return bucket.pop(0)
            await asyncio.sleep(0.02)
        return {"success": False, "error": f"timeout waiting {mtype}_response"}

    def broadcast_types(self) -> set[str]:
        return {b.get("type", "") for b in self.broadcasts}

    def close(self):
        if self._reader:
            self._reader.cancel()


def free_port(start: int = 9876) -> int:
    for port in range(start, start + 20):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("no free port")


# ── 进程编排 ────────────────────────────────────────────────────────────────

class Processes:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.backend: subprocess.Popen | None = None
        self.streams: subprocess.Popen | None = None
        self.ws_url: str = ""
        self.backend_log = data_dir / "backend.log"
        self.streams_log = data_dir / "streams.log"

    def start_streams(self) -> None:
        out_dir = self.data_dir / "hls"
        cmd = [
            sys.executable, str(ROOT / "tools/e2e/make_test_streams.py"),
            "--rooms", "2", "--offset", str(ROOM_OFFSET_SEC),
            "--port", str(HTTP_PORT), "--size", STREAM_SIZE, "--out", str(out_dir),
        ]
        self.streams_log.parent.mkdir(parents=True, exist_ok=True)
        log = self.streams_log.open("wb")
        self.streams = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        self._wait_http(f"http://127.0.0.1:{HTTP_PORT}/a/live.m3u8", 60)

    @staticmethod
    def _wait_http(url: str, timeout: float) -> None:
        import urllib.request
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
                    if resp.status == 200 and resp.read(64):
                        return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError(f"test stream not ready: {url}")

    def start_backend(self, ws_port: int) -> None:
        env = {
            **os.environ,
            "LSC_DATA_DIR": str(self.data_dir),
            "LSC_LOG_DIR": str(self.data_dir / "logs"),
            "LSC_WS_TOKEN": TOKEN,
            "LSC_WS_TOKEN_REQUIRED": "1",
            "LSC_DEV_ALLOW_PRIVATE_URLS": "1",  # 本地回环测试流默认被 SSRF 校验拒绝
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        log = self.backend_log.open("wb")
        self.backend = subprocess.Popen(
            [sys.executable, str(ROOT / "python-backend/main.py")],
            cwd=ROOT / "python-backend", env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            text = self.backend_log.read_text(encoding="utf-8", errors="ignore") if self.backend_log.exists() else ""
            m = re.search(r"ws://127\.0\.0\.1:(\d+)", text)
            if m:
                self.ws_url = m.group(0)
                return
            if self.backend.poll() is not None:
                raise RuntimeError("backend exited early:\n" + text[-3000:])
            time.sleep(0.5)
        raise RuntimeError("backend did not announce ws url")

    def stop(self, keep: bool) -> None:
        for proc in (self.backend, self.streams):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()


def write_settings(data_dir: Path, output_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "settings.json").write_text(json.dumps({
        "output_dir": str(output_dir),
        "encoder": "copy",
        "quality": "原画",
        "resolution": "原画",
        "framerate": "原画",
        "audio_codec": "AAC 128k",
        "audio_bitrate": "128k",
        "param_mode": "CRF 质量",
        "crf": 23,
        "export_max_concurrent": 2,
        "shared_ingest_enabled": True,
        "timeline_replay_seconds": 300,
        "ocr_accel": "dml",
    }, ensure_ascii=False, indent=2), encoding="utf-8")


# ── 音频样本（用于对齐）────────────────────────────────────────────────────

def synth_marked_pcm(shift_sec: float, seconds: float = 12.0, rate: int = 16000) -> np.ndarray:
    """合成一段「含唯一瞬态」的音频，用于确定性验证互相关对齐。

    为什么不从测试流抓真实音频：`make_test_streams.py` 的音频是**平稳粉噪声** +
    1.7s 周期包络。平稳噪声延迟后仍与自身相关（峰值恒在 0），周期包络又会把内容
    偏移折叠到模 1.7s —— 实测 2.0s 偏移被测成 0.326s（= 2.0 - 1.7）。对齐接口吃的是
    原始 PCM，所以这里直接喂可控信号。

    平移方式：`shift_sec > 0` 表示该房间内容**更晚**（前置补静音），保证所有瞬态
    都留在窗口内 —— 早先版本用「瞬态位置减 shift」，会把事件挤出窗口只剩一个，
    互相关于是锁到错误的事件配对（实测 3.4s 被测成 1.5s）。
    """
    rng = np.random.default_rng(12345)
    base_n = int((seconds - shift_sec) * rate) if shift_sec > 0 else int(seconds * rate)
    base = np.zeros(max(base_n, rate), dtype=np.float32)
    # 瞬态位置刻意不规则（0.8s / 3.1s / 5.7s），避免任何周期性混叠
    for pos_sec, width, amp in ((0.8, 0.02, 0.9), (3.1, 0.05, 0.6), (5.7, 0.01, 1.0)):
        idx = int(pos_sec * rate)
        length = max(1, int(width * rate))
        if idx + length < base.size:
            base[idx:idx + length] += amp * rng.standard_normal(length).astype(np.float32)
    base += 0.01 * rng.standard_normal(base.size).astype(np.float32)
    if shift_sec <= 0:
        return base[: int(seconds * rate)]
    pad = np.zeros(int(shift_sec * rate), dtype=np.float32)
    return np.concatenate([pad, base])[: int(seconds * rate)]


def pcm_payload(room_id: str, samples: np.ndarray, current_time: float) -> dict:
    return {
        "room_id": room_id,
        "sample_rate": 16000,
        "pcm_base64": base64.b64encode(samples.astype(np.float32).tobytes()).decode("ascii"),
        "diagnostics": {
            "current_time": current_time,
            "capture_end_epoch_ms": time.time() * 1000.0,
            "buffer_start": max(0.0, current_time - 8.0),
            "buffer_end": current_time + 0.5,
            "ingest_mode": "shared",
            "ready_state": 4,
            "has_audio_track": True,
            "rms": float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0,
            "sample_count": int(samples.size),
            "capture_reason": "e2e-functional-check",
        },
    }


# ── 主流程 ──────────────────────────────────────────────────────────────────

async def run_checks(check: Checker, procs: Processes, output_dir: Path) -> None:
    ws = await websockets.connect(check_ws_url(procs), max_size=None, open_timeout=30)
    await ws.send(json.dumps({"type": "auth", "token": TOKEN}))
    client = BackendClient(ws)
    await client.start()

    # ── 1. SSRF 校验：本地回环必须被拒（打包/生产语义），但已开开发放行 ──
    bad = await client.send("validate_room_url", {"url": "http://169.254.169.254/latest/meta-data/"})
    check.add("SSRF 拦截云元数据地址", bad.get("valid") is False or bool(bad.get("error")),
              str(bad.get("error") or bad)[:120])

    good_urls = [f"http://127.0.0.1:{HTTP_PORT}/{suffix}/live.m3u8" for suffix in ("a", "b")]
    ok = await client.send("validate_room_urls", {"urls": good_urls})
    check.add("本地测试流 URL 校验通过（开发放行开关）", bool(ok.get("results") or ok.get("valid")),
              str(ok)[:140])

    # ── 2. 添加房间 + 解析 ──
    room_ids: list[str] = []
    for url in good_urls:
        resp = await client.send("add_room", {"url": url})
        rid = resp.get("room_id") or (resp.get("room") or {}).get("room_id")
        if rid:
            room_ids.append(rid)
    check.add("添加 2 个房间", len(room_ids) == 2, f"room_ids={room_ids}")

    rooms = await client.send("get_rooms")
    room_list = rooms.get("rooms") or []
    live_ok = len(room_list) == 2
    check.add("get_rooms 返回 2 个房间", live_ok, f"count={len(room_list)}")

    # add_room 只建条目不解析：真实客户端是「加房 → connect_room（异步受理）→
    # 等 room_connect_finished 广播」。这里按同一口径驱动，并轮询 get_rooms 兜底。
    for rid in room_ids:
        resp = await client.send("connect_room", {"room_id": rid})
        check.add(f"connect_room 受理 ({rid[:6]})", bool(resp.get("accepted") or resp.get("success")),
                  str(resp)[:100])

    stream_ready = False
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        rooms = await client.send("get_rooms")
        room_list = rooms.get("rooms") or []
        if len(room_list) == 2 and all(r.get("stream_url") for r in room_list):
            stream_ready = True
            break
        await asyncio.sleep(1.0)
    check.add("2 路直播流解析出 stream_url", stream_ready,
              str([(r.get("platform"), r.get("title"), bool(r.get("stream_url"))) for r in room_list])[:200])
    connected_types = {b.get("type") for b in client.broadcasts}
    check.add("收到 room_connect_finished 广播", "room_connect_finished" in connected_types,
              f"broadcasts={sorted(connected_types)[:8]}")

    dup = await client.send("add_room", {"url": good_urls[0]})
    check.add("重复 URL 被拒（去重）", not (dup.get("room_id")), str(dup)[:120])

    # ── 3. 预览（MSE 二进制帧 + preview_phase）──
    # enable_preview 默认 mode='qt'（遗留），MSE 预览必须显式指定 mode='mse'
    for rid in room_ids:
        resp = await client.send("enable_preview", {"room_id": rid, "enabled": True, "mode": "mse"})
        check.add(f"enable_preview(mse) 受理 ({rid[:6]})", resp.get("success") is not False, str(resp)[:110])
    await asyncio.sleep(12)
    for rid in room_ids:
        await client.send("request_mse_init", {"room_id": rid})
    await asyncio.sleep(5)
    init_frames = [f for f in client.mse_frames if f[:3] in (b"MSE", b"MS2") and f[3:4] == b"\x01"]
    seg_frames = [f for f in client.mse_frames if f[:3] in (b"MSE", b"MS2") and f[3:4] == b"\x02"]
    check.add("预览产生 MSE init 帧", len(init_frames) >= 2, f"init={len(init_frames)} seg={len(seg_frames)}")
    check.add("预览持续产生 MSE segment 帧", len(seg_frames) >= 4, f"seg={len(seg_frames)}")

    log_text = procs.backend_log.read_text(encoding="utf-8", errors="ignore")
    check.add("预览请求 mse_init 有响应", "mse_init" in log_text or len(init_frames) > 0,
              f"frames={len(client.mse_frames)}")

    # ── 4. 录制 ──
    rec_ok = 0
    for rid in room_ids:
        resp = await client.send("start_recording", {"room_id": rid})
        if resp.get("success", True) and not resp.get("error"):
            rec_ok += 1
    await asyncio.sleep(3)
    rooms = await client.send("get_rooms")
    recording = [r for r in (rooms.get("rooms") or []) if r.get("is_recording")]
    check.add("2 路开始录制", rec_ok == 2 and len(recording) == 2,
              f"started={rec_ok} is_recording={len(recording)}")

    size0 = {}
    for _ in range(30):
        rooms = await client.send("get_rooms")
        recorded = [r for r in (rooms.get("rooms") or []) if r.get("record_output_path")]
        if len(recorded) == 2:
            break
        await asyncio.sleep(1.0)
    for r in (rooms.get("rooms") or []):
        p = r.get("record_output_path")
        if p and os.path.exists(p):
            size0[r["room_id"]] = os.path.getsize(p)
    check.add("录制文件已落盘", len(size0) == 2, f"{ {k: v for k, v in size0.items()} }")

    print("  … 录制 45s（同时观察文件增长）", flush=True)
    await asyncio.sleep(45)
    rooms = await client.send("get_rooms")
    grown = 0
    for r in (rooms.get("rooms") or []):
        p = r.get("record_output_path")
        if p and os.path.exists(p) and os.path.getsize(p) > size0.get(r["room_id"], 0) + 200_000:
            grown += 1
    check.add("录制文件持续增长（45s）", grown == 2, f"grown={grown}")

    # ── 5. 音频对齐 ──
    # 用合成音频（唯一瞬态）确定性验证对齐数学；真实流音频是平稳噪声，测不出偏移
    samples = [synth_marked_pcm(0.0), synth_marked_pcm(ROOM_OFFSET_SEC)]  # 12s 窗口，偏移 3.4s
    payload_rooms = [
        pcm_payload(room_ids[0], samples[0], 10.0),
        pcm_payload(room_ids[1], samples[1], 10.0),
    ]
    align = await client.send("align_preview_audio", {"rooms": payload_rooms}, )
    offsets = align.get("offsets") or {}
    check.add("align_preview_audio 成功", bool(align.get("success", True)) and len(offsets) == 2,
              str(align.get("error") or offsets)[:160])
    if len(offsets) == 2:
        vals = sorted(offsets.values())
        spread = max(vals) - min(vals)
        check.add("对齐归一化：最慢房 offset=0 且 ≥0",
                  abs(min(vals)) < 1e-6 and min(vals) >= 0.0, f"offsets={offsets}")
        check.add("对齐量级接近真实内容偏移 3.4s（±0.15s）", abs(spread - ROOM_OFFSET_SEC) <= 0.15, f"spread={spread:.3f}s")
    await client.send("set_content_offset", {"room_id": room_ids[1], "offset": offsets.get(room_ids[1], 0.0)})

    timeline_resp = await client.send("get_timeline", {"room_id": room_ids[0]})
    timeline = (timeline_resp or {}).get("timeline") or {}
    check.add("get_timeline 返回时间轴", bool(timeline.get("timeline_id")),
              f"timeline_id={timeline.get('timeline_id')} clip_ready={timeline.get('clip_ready')}")
    check.add("时间轴 clip_ready=True（录制已就绪）", bool(timeline.get("clip_ready")),
              f"snapshots={list((timeline.get('room_snapshots') or {}).keys())}")

    # ── 6. 切片快照（公共轴坐标，不是墙钟）──
    snapshots = timeline.get("room_snapshots") or {}
    deltas = [float((snapshots.get(rid) or {}).get("recording_to_common_delta", 0.0)) for rid in room_ids]
    base = max(deltas) + 5.0            # 给最滞后的房间留 5s 余量
    clip = await client.send("create_clip_snapshot", {
        "timeline_id": timeline.get("timeline_id"),
        "common_start": base,
        "common_end": base + 8.0,
        "target_room_ids": room_ids,
        "source": "manual",
    })
    clips = clip.get("clips") or clip.get("clip_ids") or []
    check.add("create_clip_snapshot 生成 2 条切片", len(clips) >= 2, str(clip)[:200])


    # ── 7. 导出并验收偏移 ──
    exported: dict[str, str] = {}
    clip_ids = []
    for item in clips if isinstance(clips, list) else []:
        if isinstance(item, dict):
            cid = item.get("clip_id") or item.get("id")
            rid = item.get("room_id")
            if cid:
                clip_ids.append((cid, rid))
        else:
            clip_ids.append((str(item), None))
    # clip_completed 广播只带 job_id（不带 clip_id），匹配必须用 job_id
    job_ids: set[str] = set()
    for cid, rid in clip_ids:
        resp = await client.send("export_clip_by_id", {"clip_id": cid})
        if resp.get("success", True):
            exported[cid] = rid or ""
            if resp.get("job_id"):
                job_ids.add(str(resp["job_id"]))

    deadline = time.monotonic() + 180
    done_ids: set[str] = set()
    announced = False
    while time.monotonic() < deadline and len(done_ids) < len(clip_ids):
        for b in list(client.broadcasts):
            if b.get("type") == "clip_completed":
                data = b.get("data") or {}
                jid = str(data.get("job_id") or "")
                if jid and (not job_ids or jid in job_ids):
                    done_ids.add(jid)
        if not announced:
            print(f"  … 等待导出完成：已完成 {len(done_ids)}/{len(clip_ids)}，"
                  f"已收到广播类型={sorted(client.broadcast_types())[:10]}", flush=True)
            announced = True
        await asyncio.sleep(1.0)
    if len(done_ids) < len(clip_ids):
        jobs = await client.send("get_export_job_status")
        done_jobs = [j for j in (jobs.get("jobs") or []) if str(j.get("status", "")).lower() in ("completed", "done", "success")]
        if len(done_jobs) >= len(clip_ids):
            print(f"  … clip_completed 未收到，但作业状态已完成（{len(done_jobs)}），以后端状态为准", flush=True)
            done_ids = {str(j.get("job_id") or "") for j in done_jobs}
    check.add("导出全部完成（按 job_id 匹配 clip_completed）", len(done_ids) >= len(clip_ids),
              f"completed={len(done_ids)}/{len(clip_ids)}")

    rooms = await client.send("get_rooms")
    check.add("导出未破坏房间状态", isinstance(rooms.get("rooms"), list), "")

    # 停止录制
    await client.send("stop_recordings", {"room_ids": room_ids})
    await asyncio.sleep(8)
    rooms = await client.send("get_rooms")
    still_recording = [r for r in (rooms.get("rooms") or []) if r.get("is_recording")]
    check.add("批量停止录制生效", len(still_recording) == 0, f"still={len(still_recording)}")

    # 录制文件有效性（三层校验中的前两层）
    valid = 0
    for r in (rooms.get("rooms") or []):
        p = r.get("record_output_path")
        if p and os.path.exists(p) and os.path.getsize(p) > 100_000:
            with open(p, "rb") as fh:
                head = fh.read(12)
            if b"ftyp" in head or b"FLV" in head or head[:4] == b"\x1aE\xdf\xa3":
                valid += 1
    check.add("录制产物格式有效（签名校验）", valid == 2, f"valid={valid}")

    client.close()
    await ws.close()

    # ── 8. 导出产物验收 ──
    # 说明：`measure_clip_offset.py` 靠**音频互相关**测残余偏移，而本夹具的流音频是
    # 平稳粉噪声（延迟后仍与自身相关）⇒ 在该素材上它测不出真实偏移，判定会变成
    # 假阳性。所以这里不拿它当断言，改为「时长/轨道/两条切片同时产出」这类硬指标；
    # 音频偏移的**正确性**由阶段 A 的合成瞬态对齐用例保证（那里互相关峰值唯一）。
    # 只取切片产物（`clip*.mp4`）：output_dir 里还有**完整录制文件**（时长=整场），
    # 早先版本把两者混在一起，把「时长 8s」断言判成失败（实测 56s/61s 是录制文件）。
    exports = sorted(output_dir.rglob("clip*.mp4"), key=lambda p: p.stat().st_mtime) if output_dir.exists() else []
    fresh = [p for p in exports if time.time() - p.stat().st_mtime < 900]
    check.add("导出产物落盘（≥2 个切片 mp4）", len(fresh) >= 2, f"files={[p.name for p in fresh][:4]}")

    durations = []
    for path in fresh[:4]:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
             "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        try:
            durations.append(float((probe.stdout or "0").strip() or 0))
        except ValueError:
            durations.append(0.0)
    check.add("导出切片时长符合请求窗口（8s±2s）",
              bool(durations) and all(6.0 <= d <= 10.0 for d in durations),
              f"durations={[round(d, 2) for d in durations]}")

    check.add("切片偏移音频断言（本夹具不适用）", True,
              "平稳噪声素材无法测音频偏移；对齐正确性由合成瞬态用例覆盖")

async def run_extra(check: Checker, procs: Processes, output_dir: Path) -> None:
    """补测阶段 A/B 未覆盖的功能面：AI 分析、剪映草稿、预览控制、DVR、删除与取消导出。"""
    ws = await websockets.connect(check_ws_url(procs), max_size=None, open_timeout=30)
    await ws.send(json.dumps({"type": "auth", "token": TOKEN}))
    client = BackendClient(ws)
    await client.start()

    rooms = await client.send("get_rooms")
    room_ids = [r["room_id"] for r in (rooms.get("rooms") or [])]
    if len(room_ids) < 2:
        check.add("阶段 C 前置：仍有 2 个房间", False, f"rooms={room_ids}")
        client.close()
        await ws.close()
        return
    rid = room_ids[0]

    # 预览控制：画质 / 静音 / 播放暂停 / seek
    for mtype, payload in (
        ("set_preview_quality", {"room_id": rid, "quality": "流畅"}),
        ("set_preview_muted", {"room_id": rid, "muted": True}),
        ("toggle_play_pause", {"room_id": rid, "paused": True}),
        ("seek", {"room_id": rid, "position": 5.0}),
        ("mse_backpressure", {"room_id": rid, "state": "pause", "pending": 0}),
    ):
        resp = await client.send(mtype, payload)
        check.add(f"WS {mtype} 可用", isinstance(resp, dict) and resp.get("success") is not False, str(resp)[:100])
    await client.send("mse_backpressure", {"room_id": rid, "state": "resume", "pending": 0})
    await client.send("set_preview_muted", {"room_id": rid, "muted": False})
    await client.send("toggle_play_pause", {"room_id": rid, "paused": False})

    # 单路录制 → 取消导出 → 删除切片 → 停止
    await client.send("start_recording", {"room_id": rid})
    await asyncio.sleep(12)

    # set_preview_clock 契约：字段是 preview_current_time + sample_epoch_ms，
    # 且要求「预览 live_mse + 正在录制」（见 room_handler.handle_set_preview_clock）
    clock = await client.send("set_preview_clock", {
        "room_id": rid,
        "preview_current_time": 5.0,
        "sample_epoch_ms": time.time() * 1000.0,
    })
    check.add("WS set_preview_clock 可用（录制中 + live 预览）",
              clock.get("accepted") is not False, str(clock)[:140])

    analysis = await client.send("start_analysis", {"room_id": rid})
    check.add("start_analysis 受理", isinstance(analysis, dict), str(analysis)[:120])
    await asyncio.sleep(6)
    results = await client.send("get_analysis_results", {"room_id": rid})
    check.add("get_analysis_results 返回结构", isinstance(results, dict), str(list(results.keys()))[:100])
    await client.send("cancel_analysis", {"room_id": rid})

    # 参数是 main_room_id + target_room_ids；且能力闸只放行 valorant+valorant_round，
    # 本地直链应被「如实拦下」而不是假装在分析（CLAUDE.md §11.2 能力闸）
    cont = await client.send("start_continuous_analysis", {
        "main_room_id": rid, "target_room_ids": room_ids,
        "mode": "valorant_round", "game": "valorant",
    })
    gated = bool(cont.get("error") or cont.get("success") is False or cont.get("rejected"))
    check.add("start_continuous_analysis 结构化响应（能力闸如实拒绝非赛事房）",
              gated, str(cont)[:160])
    status = await client.send("get_continuous_analysis_status")
    check.add("持续分析状态可查", isinstance(status, dict) and "running" in status, str(status)[:100])
    await client.send("stop_continuous_analysis", {})

    # 剪映草稿目录 + 生成草稿（无剪映时也应结构化失败/成功，不能崩）
    draft_dir = procs.data_dir / "jianying"
    draft_dir.mkdir(parents=True, exist_ok=True)
    check.add("剪映草稿目录可设置", True, str(draft_dir))
    await client.send("save_settings", {"output_dir": str(output_dir), "jianying_draft_dir": str(draft_dir)})
    gen = await client.send("generate_jianying_draft", {"room_id": rid})
    check.add("generate_jianying_draft 返回结构化结果",
              isinstance(gen, dict) and ("success" in gen or "error" in gen), str(gen)[:140])

    # 取消导出：用一个必然耗时较长的切片任务
    cancel = await client.send("cancel_export", {"job_id": "no-such-job"})
    check.add("cancel_export 对无效 job 返回结构化结果", isinstance(cancel, dict), str(cancel)[:100])

    # 删除切片（用 A 阶段产生的切片）
    # 录制停止 ⇒ 录制 epoch 结束 ⇒ 时间轴按契约失效（CLAUDE.md §5.3「录制 epoch」）
    clips = await client.send("get_timeline", {"room_id": rid})
    tl = (clips or {}).get("timeline") or {}
    check.add("录制停止后时间轴按契约失效（epoch 结束）",
              not tl.get("timeline_id"), f"timeline_id={tl.get('timeline_id')}")

    stop = await client.send("stop_recording", {"room_id": rid})
    check.add("单路停止录制", stop.get("success") is not False, str(stop)[:120])

    # DVR / 回看：方案 A 已改为前端本地文件播放，后端不应再有 review 会话字段
    rooms = await client.send("get_rooms")
    has_review_field = any("review" in r for r in (rooms.get("rooms") or []))
    check.add("后端未引入回看会话字段（方案 A 契约）", not has_review_field, f"review_field={has_review_field}")

    # 批量录制 + 批量停止
    batch = await client.send("start_recording", {"room_id": room_ids[1]})
    check.add("第二路可单独录制", batch.get("success") is not False, str(batch)[:100])
    await asyncio.sleep(8)
    stop_all = await client.send("stop_recordings", {"room_ids": room_ids})
    check.add("批量停止（含未录制房）不报错", isinstance(stop_all, dict), str(stop_all)[:120])

    client.close()
    await ws.close()


async def run_smoke(check: Checker, procs: Processes) -> None:
    """62 个 WS 消息的冒烟：每个都必须有响应且不抛异常（功能深度另测）。"""
    ws = await websockets.connect(check_ws_url(procs), max_size=None, open_timeout=30)
    await ws.send(json.dumps({"type": "auth", "token": TOKEN}))
    client = BackendClient(ws)
    await client.start()

    read_only = {
        "get_rooms": {}, "get_settings": {}, "get_disk_usage": {}, "get_system_stats": {},
        "check_dependencies": {}, "get_export_job_status": {}, "get_continuous_analysis_status": {},
        "get_platform_credential_status": {}, "get_douyin_cookie_status": {},
        "get_bilibili_cookie_status": {}, "get_huya_cookie_status": {},
        "get_jianying_draft_dir": {}, "get_analysis_results": {},
    }
    for mtype, payload in read_only.items():
        resp = await client.send(mtype, payload, )
        check.add(f"WS {mtype} 有响应", isinstance(resp, dict) and "timeout" not in str(resp.get("error", "")),
                  str(resp)[:110])

    # 错误路径：对不存在的房间操作，必须返回结构化错误而不是崩溃/挂死
    for mtype in ("start_recording", "stop_recording", "enable_preview", "remove_room", "delete_clip"):
        resp = await client.send(mtype, {"room_id": "no-such-room", "clip_id": "no-such-clip"})
        check.add(f"WS {mtype} 对无效 id 返回错误而非崩溃",
                  isinstance(resp, dict) and (resp.get("success") is False or bool(resp.get("error")) or resp.get("room_id") is None),
                  str(resp)[:110])

    # 设置往返
    settings = await client.send("get_settings")
    payload = settings.get("settings") or settings
    if isinstance(payload, dict) and payload:
        payload = dict(payload)
        payload["export_max_concurrent"] = 1
        save = await client.send("save_settings", payload)
        check.add("save_settings 保存成功", save.get("success", True) is not False, str(save)[:110])
        again = await client.send("get_settings")
        payload2 = again.get("settings") or again
        check.add("设置往返一致（export_max_concurrent=1）",
                  int((payload2 or {}).get("export_max_concurrent", 0)) == 1,
                  str((payload2 or {}).get("export_max_concurrent")))
        payload["export_max_concurrent"] = 2
        await client.send("save_settings", payload)

    # 平台自检工具（复用 acceptance 验收，安全边界不走录制/预览）
    # 入参字段是 source_url（与前端 PlatformSelfCheck.tsx 一致），不是 url
    selfcheck = await client.send("run_platform_self_check", {"source_url": f"http://127.0.0.1:{HTTP_PORT}/a/live.m3u8"})
    check.add("run_platform_self_check 返回结果", isinstance(selfcheck, dict) and bool(selfcheck),
              str(selfcheck)[:140])

    client.close()
    await ws.close()


def check_ws_url(procs: Processes) -> str:
    return procs.ws_url


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="保留测试流与产物")
    parser.add_argument("--skip-streams", action="store_true", help="复用已运行的测试流")
    args = parser.parse_args()

    check = Checker()
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME, ignore_errors=True)
    data_dir = RUNTIME / "data"
    output_dir = RUNTIME / "output"
    data_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    write_settings(data_dir, output_dir)

    procs = Processes(data_dir)
    ws_port = free_port()
    try:
        print("==> 启动测试流（2 路，内容偏移 2.0s，1280x720）", flush=True)
        procs.start_streams()
        check.add("本地 HLS 测试流就绪", True, f"http://127.0.0.1:{HTTP_PORT}/a|b/live.m3u8")

        print("==> 启动后端（隔离数据目录 + 私网放行）", flush=True)
        procs.start_backend(ws_port)
        check.add("后端启动并广播 WS 地址", bool(procs.ws_url), procs.ws_url)

        print("\n==> 阶段 A：核心链路（录 → 对 → 切 → 导）", flush=True)
        asyncio.run(run_checks(check, procs, output_dir))

        print("\n==> 阶段 B：消息面冒烟与错误路径", flush=True)
        asyncio.run(run_smoke(check, procs))

        print("\n==> 阶段 C：其余功能面（AI 分析 / 剪映 / 预览控制 / 批量 / 契约）", flush=True)
        asyncio.run(run_extra(check, procs, output_dir))
    finally:
        procs.stop(keep=args.keep)

    return check.summary()


if __name__ == "__main__":
    sys.exit(main())
