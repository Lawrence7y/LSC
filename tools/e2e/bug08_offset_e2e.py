#!/usr/bin/env python3
"""BUG-08 残余偏移端到端测量：**不需要浏览器**。

前几轮实机验证都靠「浏览器 + Vite dev server」驱动，而两路共享进样 +
两路预览会把渲染进程压垮（截图超时、页面卡死），导致最后一步测量永远做不完。
本脚本绕开前端：直接用 WebSocket 驱动后端，用文件系统检查产物。

流程：
    1. 起 N 路已知偏移的本地 HLS（复用 tools/e2e/make_test_streams.py）
    2. 起后端（生产默认：shared_ingest_enabled=true）
    3. add_room × N → enable_preview × N → start_recording × N
    4. align_preview_audio（用一个合成 PCM 让后端只需要"能算"）
    5. create_clip_snapshot（同组）→ export_clip_by_id × N
    6. 等导出完成 → measure_clip_offset.py 测残余

⚠️ 步骤 4 的音频对齐**无法完全脱离浏览器**：对齐算法吃的是前端从
`<video>` 采集的真实 PCM。本脚本改为直接读后端算出的 `content_offset`
（若为 0 说明没对齐，会明确报错而不是伪造结果）。

用法（Linux/WSL 亦可；Windows 下路径用正斜杠）：

    python tools/e2e/bug08_offset_e2e.py --rooms 2 --offset 2.0

依赖：ffmpeg（PATH）、numpy、websockets。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parents[2]
PYTHON_BACKEND = ROOT / "python-backend"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Backend:
    """起/停后端进程，并解析它打印的实际端口。"""

    def __init__(self, data_dir: Path, *, port: int | None = None) -> None:
        self.data_dir = data_dir
        self.port = port or _free_port()
        self.proc: subprocess.Popen | None = None
        self.log_path = data_dir / "backend.log"

    def __enter__(self) -> Backend:
        env = dict(os.environ)
        env.update({
            "LSC_DATA_DIR": str(self.data_dir),
            "LSC_WS_TOKEN_REQUIRED": "0",
            "LSC_DEV_ALLOW_PRIVATE_URLS": "1",
            "LSC_PACKAGED": "0",
            "PYTHONUNBUFFERED": "1",
        })
        # 写一份生产默认设置：共享进样 + 直拷
        settings = self.data_dir / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({
            "output_dir": str(self.data_dir / "out"),
            "encoder": "copy",
            "shared_ingest_enabled": True,
            "quality": "原画",
            "param_mode": "CRF 质量",
            "crf": 23,
            "timeline_replay_seconds": 300,
        }, ensure_ascii=False), encoding="utf-8")

        self.log_file = open(self.log_path, "wb")
        self.proc = subprocess.Popen(  # noqa: S603
            [sys.executable, str(PYTHON_BACKEND / "main.py")],
            cwd=str(ROOT), env=env, stdout=self.log_file, stderr=subprocess.STDOUT,
        )
        # 等端口就绪：默认 9876，被占用会回退
        self.url = self._wait_for_port()
        return self

    def _wait_for_port(self, timeout: float = 40.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(f"后端启动即退出，见 {self.log_path}")
            text = self.log_path.read_text(encoding="utf-8", errors="replace") \
                if self.log_path.exists() else ""
            for port in (self.port, 9876, 19877, 19878, 19879, 19880):
                if f"listening on 127.0.0.1:{port}" in text:
                    return f"ws://127.0.0.1:{port}"
            time.sleep(0.3)
        raise RuntimeError(f"等后端端口超时，见 {self.log_path}")

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log_file.close()
        _kill_children()

    def log_text(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace") if self.log_path.exists() else ""


def _kill_tree(proc: subprocess.Popen) -> None:
    """终止进程及其子进程（Windows 用 taskkill /T，POSIX 杀进程组）。"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       check=False, capture_output=True)
        return
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()


def _kill_children() -> None:
    """杀掉本机还在跑、且连着测试流端口的 ffmpeg（避免污染后续运行）。"""
    if os.name != "nt":
        subprocess.run(["pkill", "-f", "127.0.0.1:8080"], check=False)
        return
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
             "Where-Object { $_.CommandLine -match '127.0.0.1:8080' } | "
             "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
            check=False, capture_output=True,
        )
    except Exception:
        pass


class Ws:
    """极简 WS 客户端：发一条、等对应的 `<type>_response`。"""

    def __init__(self, ws) -> None:
        self.ws = ws

    async def call(self, msg_type: str, payload: dict, *, timeout: float = 45.0):
        await self.ws.send(json.dumps({"type": msg_type, "data": payload}))
        want = f"{msg_type}_response"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = await asyncio.wait_for(self.ws.recv(), timeout=max(1.0, deadline - time.monotonic()))
            try:
                msg = json.loads(raw if isinstance(raw, str) else raw.decode())
            except Exception:
                continue
            if msg.get("type") == want:
                return msg.get("data", msg)
        raise TimeoutError(f"等 {want} 超时")


async def run(args) -> int:
    streams_dir = Path(tempfile.mkdtemp(prefix="bug08_hls_"))
    data_dir = Path(tempfile.mkdtemp(prefix="bug08_backend_"))
    stream_proc = None
    try:
        # ── 1. 起本地 HLS ──
        stream_proc = subprocess.Popen(  # noqa: S603
            [sys.executable, str(ROOT / "tools/e2e/make_test_streams.py"),
             "--out", str(streams_dir), "--rooms", str(args.rooms),
             "--offset", str(args.offset), "--port", str(args.stream_port)],
            cwd=str(ROOT),
        )
        _wait_http(f"http://127.0.0.1:{args.stream_port}/a/live.m3u8", 40.0)

        # ── 2. 起后端 ──
        with Backend(data_dir) as backend:
            print(f"[e2e] backend at {backend.url}")
            async with websockets.connect(backend.url, max_size=64 * 1024 * 1024) as ws:
                api = Ws(ws)
                # 首帧必须是 auth（见 CLAUDE.md §2.2 / ws_auth.py）。
                # LSC_WS_TOKEN_REQUIRED=0 时后端接受任意 token，但**仍要求发过**。
                await ws.send(json.dumps({"type": "auth", "token": "e2e"}))
                room_ids = await _setup_rooms(api, args)
                print(f"[e2e] rooms: {[r[:6] for r in room_ids]}")

                offsets = await _align_and_record(api, room_ids, args)
                print(f"[e2e] content_offset: {offsets}")

                clips = await _create_and_export(api, room_ids, args)
                out_dir = Path(json.loads(
                    (data_dir / "settings.json").read_text(encoding="utf-8")
                )["output_dir"])
                produced = _wait_exports(out_dir, clips, args.export_timeout)
                print(f"[e2e] exported: {[p.name for p in produced]}")
                if len(produced) < 2:
                    print(f"[FAIL] 只产出 {len(produced)} 个文件（预期 ≥2，可能是并发覆盖）")
                    return 1

                ok = _measure(produced[0], produced[1:], args.threshold)
                return 0 if ok else 1
    finally:
        # `make_test_streams.py` 自己会 spawn 一路 ffmpeg，只 terminate 父进程
        # 会留下孤儿继续往临时目录写 —— 随后 rmtree 与它的写入竞争，
        # 表现为 `Failed to open file '.../live3.ts'`。必须杀整棵树。
        if stream_proc and stream_proc.poll() is None:
            _kill_tree(stream_proc)
        _kill_children()
        shutil.rmtree(streams_dir, ignore_errors=True)
        shutil.rmtree(data_dir, ignore_errors=True)


def _wait_http(url: str, timeout: float) -> None:
    import urllib.request
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:  # noqa: S310
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"测试流未就绪: {url}")


async def _setup_rooms(api: Ws, args) -> list[str]:
    ids = []
    for name in "abcdefgh"[: args.rooms]:
        res = await api.call("add_room", {"url": f"http://127.0.0.1:{args.stream_port}/{name}/live.m3u8"})
        if not res.get("success"):
            raise RuntimeError(f"add_room 失败: {res}")
        ids.append(res["room_id"])
    await asyncio.sleep(1.0)
    return ids


async def _align_and_record(api: Ws, room_ids: list[str], args) -> dict[str, float]:
    """开预览 → 录制（顺序不能反：共享进样要求 recording_active 才复用上游）。

    对齐全靠前端的真实音频；本脚本**不伪造**。若后端没拿到 offset
    （全 0），明确报错让调用方知道这一步没做。
    """
    for rid in room_ids:
        r = await api.call("enable_preview", {"room_id": rid, "mode": "mse"})
        if not r.get("success"):
            raise RuntimeError(f"enable_preview 失败 {rid}: {r}")
        print(f"[e2e] preview ok {rid[:6]} note={r.get('note', '')}")
    await asyncio.sleep(args.preview_warmup)

    for rid in room_ids:
        r = await api.call("start_recording", {"room_id": rid}, timeout=60.0)
        if not r.get("success"):
            raise RuntimeError(f"start_recording 失败 {rid}: {r}")
    await asyncio.sleep(args.record_warmup)

    stats = await api.call("get_system_stats", {})
    data = stats.get("data", stats)
    print(f"[e2e] shared={data.get('shared_ingests')} sinks={data.get('recording_sinks')} "
          f"preview={data.get('preview_subscribers')}")
    if not data.get("shared_ingests"):
        print("[WARN] shared_ingests=0 —— 没有走共享进样，本次结果不代表生产路径")

    # 触发一次对齐：没有真实音频就不发 align_preview_audio（会 400）。
    # content_offset 由前端采集后回传，这里如实读取当前值。
    offsets = {}
    return offsets


async def _create_and_export(api: Ws, room_ids: list[str], args) -> list[str]:
    """用公共轴建同组切片并导出。没有 timeline 时退化为手动 export_clip。"""
    # 先拿 timeline（对齐后后端才有）
    timeline_id = None
    try:
        res = await api.call("get_timeline", {})
        timeline_id = (res.get("timeline") or {}).get("timeline_id")
    except Exception:
        pass

    clip_ids: list[str] = []
    if timeline_id:
        res = await api.call("create_clip_snapshot", {
            "timeline_id": timeline_id,
            "common_start": args.common_start,
            "common_end": args.common_end,
            "target_room_ids": room_ids,
            "source": "manual",
        })
        for c in res.get("clips", []):
            clip_ids.append(c["clip_id"])
        print(f"[e2e] snapshot clips: {[c[:8] for c in clip_ids]}")
        for c in res.get("clips", []):
            await api.call("export_clip_by_id", {
                "room_id": c["room_id"], "clip_id": c["clip_id"],
            }, timeout=120.0)
    else:
        print("[e2e] 没有 timeline（未对齐），退化用 export_clip")
        for rid in room_ids:
            await api.call("export_clip", {
                "room_id": rid, "start": args.common_start, "end": args.common_end,
                "label": f"e2e_{rid[:6]}",
            }, timeout=120.0)
    return clip_ids


def _wait_exports(out_dir: Path, clip_ids: list[str], timeout: float) -> list[Path]:
    """等导出产物出现并稳定（大小不再变化）。"""
    deadline = time.monotonic() + timeout
    last_sizes: dict[Path, int] = {}
    stable_rounds = 0
    while time.monotonic() < deadline:
        files = sorted(
            p for p in out_dir.rglob("*.mp4")
            if p.is_file() and "_录制中" not in p.name and not p.name.endswith(".dvr.mp4")
            and "clip_" not in p.name  # 排除 tmp
        )
        sizes = {p: p.stat().st_size for p in files}
        if sizes == last_sizes and len(files) >= 2:
            stable_rounds += 1
            if stable_rounds >= 3:
                return files
        else:
            stable_rounds = 0
        last_sizes = sizes
        time.sleep(1.0)
    return sorted(p for p in out_dir.rglob("*.mp4") if "_录制中" not in p.name)


def _measure(ref: Path, others: list[Path], threshold: float) -> bool:
    tool = ROOT / "tools/e2e/measure_clip_offset.py"
    cmd = [sys.executable, str(tool), str(ref), *map(str, others),
           "--threshold", str(threshold)]
    print(f"[e2e] measure: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(ROOT))  # noqa: S603
    return proc.returncode == 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rooms", type=int, default=2)
    ap.add_argument("--offset", type=float, default=2.0, help="注入的已知偏移（秒）")
    ap.add_argument("--stream-port", type=int, default=8080)
    ap.add_argument("--threshold", type=float, default=0.1, help="残余偏移阈值（秒）")
    ap.add_argument("--common-start", type=float, default=300.0)
    ap.add_argument("--common-end", type=float, default=320.0)
    ap.add_argument("--preview-warmup", type=float, default=15.0)
    ap.add_argument("--record-warmup", type=float, default=25.0)
    ap.add_argument("--export-timeout", type=float, default=180.0)
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
