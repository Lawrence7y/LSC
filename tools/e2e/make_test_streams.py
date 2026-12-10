#!/usr/bin/env python3
"""生成 N 路「已知偏移」的本地测试直播流（HLS），用于 E2E 验证对齐、录制、切片精度。

    python tools/e2e/make_test_streams.py --out .runtime/e2e-hls --rooms 2 --offset 2.0 --port 8080

- 单个 ffmpeg 进程生成所有路：同一时刻在直播沿上，第 k 路播出的内容比第 0 路晚 k*offset 秒
  （已实测：两路、偏移 2.0 s，同时从直播沿各录 12 s，互相关结果 +2.000 s）。
- 画面：testsrc（带秒计数器，可截帧人工核验）；音频：带 1.7 s 周期脉冲的粉噪声（便于互相关）。
- 启动后通过 http://127.0.0.1:<port>/<room>/live.m3u8 访问（room = a, b, c...）。
- 默认在仓库的 .runtime/ 下创建本次测试专用的目录。传 --out 时需指定一个尚不存在的目录。
- LSC 开发实例使用 LSC_DEV_ALLOW_PRIVATE_URLS=1 连接本地测试流。
- Ctrl+C 结束。跨平台（Windows / macOS / Linux），需要 ffmpeg 在 PATH 中。
"""
from __future__ import annotations

import argparse
import functools
import http.server
import shutil
import string
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

# 脚本位于 <repo>/tools/e2e/ 下，parents[2] 即仓库根。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_DIR = _REPO_ROOT / ".runtime"


def build_cmd(out: Path, rooms: int, offset: float, size: str, fps: int) -> list[str]:
    names = list(string.ascii_lowercase[:rooms])
    vsplit = "".join(f"[v{i}]" for i in range(rooms))
    asplit = "".join(f"[a{i}]" for i in range(rooms))
    parts = [
        f"[0:v]split={rooms}{vsplit}" if rooms > 1 else "[0:v]null[v0]",
        "[1:a]volume='if(lt(mod(t\\,1.7)\\,0.25)\\,1.0\\,0.3)':eval=frame"
        + (f",asplit={rooms}{asplit}" if rooms > 1 else "[a0]"),
    ]
    for i in range(1, rooms):
        d = offset * i
        parts.append(f"[v{i}]tpad=start_duration={d}:color=black[vo{i}]")
        parts.append(f"[a{i}]adelay=delays={int(d * 1000)}:all=1[ao{i}]")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-re",
        "-f", "lavfi", "-i", f"testsrc=size={size}:rate={fps}",
        "-f", "lavfi", "-i", "anoisesrc=c=pink:r=48000:a=0.3:seed=7",
        "-filter_complex", ";".join(parts),
    ]
    for i, n in enumerate(names):
        (out / n).mkdir(parents=True, exist_ok=True)
        v = "[v0]" if i == 0 else f"[vo{i}]"
        a = "[a0]" if i == 0 else f"[ao{i}]"
        cmd += [
            "-map", v, "-map", a,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", str(fps),
            "-b:v", "2500k", "-c:a", "aac", "-b:a", "128k",
            "-f", "hls", "-hls_time", "1", "-hls_list_size", "10",
            "-hls_flags", "delete_segments+independent_segments",
            str(out / n / "live.m3u8"),
        ]
    return cmd


def main() -> int:
    ap = argparse.ArgumentParser(description="生成本地多路已知偏移 HLS 测试流并起 http 服务")
    ap.add_argument("--out", type=Path, help="尚不存在的输出目录，默认在 .runtime 下新建")
    ap.add_argument("--rooms", type=int, default=2)
    ap.add_argument("--offset", type=float, default=2.0, help="相邻两路的偏移（秒）")
    ap.add_argument("--size", default="1280x720")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    if not shutil.which("ffmpeg"):
        print("ffmpeg 不在 PATH 中", file=sys.stderr)
        return 2
    if a.out is None:
        _RUNTIME_DIR.mkdir(exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="e2e-hls-", dir=_RUNTIME_DIR))
    else:
        out = a.out.absolute()
        try:
            out.mkdir(parents=True)
        except FileExistsError:
            ap.error(f"输出目录已存在，请指定一个新目录：{out}")
    print(f"测试流输出目录：{out}", flush=True)
    proc = subprocess.Popen(build_cmd(out, a.rooms, a.offset, a.size, a.fps))
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    for i, n in enumerate(string.ascii_lowercase[: a.rooms]):
        print(f"room {n}: http://127.0.0.1:{a.port}/{n}/live.m3u8  (相对 a 滞后 {a.offset * i:.3f} s)")
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 0
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    sys.exit(main())
