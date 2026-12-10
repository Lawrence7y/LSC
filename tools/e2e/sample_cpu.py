#!/usr/bin/env python3
"""按进程类别采样 LSC 运行时的 CPU / 内存占用，用于对比优化前后的性能基线。

    python tools/e2e/sample_cpu.py 120 .runtime/cpu_preview.json    # 采样 120 秒，每 2 秒一次

输出 JSON（逐次采样）并在结束时打印各类别平均 CPU%（100% = 1 个核）与平均 RSS。
类别按命令行识别：预览 ffmpeg、录制/导出 ffmpeg、上游拉流 ffmpeg、Python 后端、Electron 各进程、测试流生成器。
默认输出到仓库内已被 .gitignore 忽略的 .runtime/cpu_samples.json（按脚本位置解析，与当前
工作目录无关）；第二个参数可覆盖为任意路径。
依赖：psutil（在 requirements.txt 中）。跨平台。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import psutil

# 脚本位于 <repo>/tools/e2e/ 下，parents[2] 即仓库根。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_OUT = str(_REPO_ROOT / ".runtime" / "cpu_samples.json")


def classify(p: psutil.Process) -> str | None:
    try:
        c = " ".join(p.cmdline()).replace("\\", "/").lower()
    except Exception:
        return None
    if "lavfi" in c or "make_test_streams" in c or "http.server" in c:
        return "test_generator"
    if "ffmpeg" in c:
        if "pipe:0" in c and ("libx264" in c or "nvenc" in c or "frag_keyframe" in c):
            return "ffmpeg_preview"
        if "-i http" in c or "-i rtmp" in c:
            return "ffmpeg_ingest"
        return "ffmpeg_record_or_export"
    if "python-backend/main.py" in c or "python-backend/start.py" in c:
        return "backend"
    if "electron" in c or p.name().lower().startswith("lsc"):
        if "--type=renderer" in c:
            return "electron_renderer"
        if "--type=gpu" in c:
            return "electron_gpu"
        return "electron_other"
    return None


def main() -> int:
    dur = float(sys.argv[1]) if len(sys.argv) > 1 else 60
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(_DEFAULT_OUT)
    out.parent.mkdir(parents=True, exist_ok=True)
    procs: dict[int, tuple[psutil.Process, str]] = {}
    rows = []
    psutil.cpu_percent(None)
    t0 = time.time()
    while time.time() - t0 < dur:
        for p in psutil.process_iter():
            if p.pid not in procs:
                k = classify(p)
                if k:
                    procs[p.pid] = (p, k)
                    try:
                        p.cpu_percent(None)
                    except Exception:
                        pass
        time.sleep(2)
        cpu: dict[str, float] = {}
        rss: dict[str, float] = {}
        for pid, (p, k) in list(procs.items()):
            try:
                cpu[k] = cpu.get(k, 0) + p.cpu_percent(None)
                rss[k] = rss.get(k, 0) + p.memory_info().rss / 2**20
            except Exception:
                procs.pop(pid, None)
        rows.append({"t": round(time.time() - t0, 1), "cpu": cpu, "rss_mb": rss,
                     "system_cpu": psutil.cpu_percent(None)})
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)
    keys = sorted({k for r in rows for k in r["cpu"]})
    print(f"{'类别':<26}{'平均CPU%':>10}{'平均RSS(MB)':>14}")
    for k in keys:
        c = sum(r["cpu"].get(k, 0) for r in rows) / len(rows)
        m = sum(r["rss_mb"].get(k, 0) for r in rows) / len(rows)
        print(f"{k:<26}{c:>10.1f}{m:>14.0f}")
    print(f"{'system (每核平均)':<26}{sum(r['system_cpu'] for r in rows) / len(rows):>10.1f}")
    print(f"原始采样：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
