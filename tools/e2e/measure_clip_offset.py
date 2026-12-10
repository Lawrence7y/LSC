#!/usr/bin/env python3
"""测量同组多机位切片之间的残余时间偏移（音频互相关）。

用法（在仓库根目录执行）：
    python tools/e2e/measure_clip_offset.py ref.mp4 other1.mp4 [other2.mp4 ...] \
        [--max-lag 5] [--threshold 0.1]

输出每个文件相对 ref 的偏移（秒）：正数 = 该文件内容比 ref 滞后。
任一 |偏移| > threshold（默认 0.1 s）或峰值相关度过低时，退出码为 1，可直接用作 E2E 断言。
依赖：ffmpeg（PATH 中）、numpy。不依赖仓库代码，可在任意目录对任意切片文件运行。

背景：LSC 的录像是「每路独立的 FFmpeg + 各平台 CDN 拉流延迟」，所以即使前端显示已对齐，
导出的同组切片之间仍可能有秒级残余偏移（BUG-08 修复前实测 1.463 s）。本脚本是端到端
验收指标「同组切片残余偏移 ≤ 100 ms」的测量工具（优化计划 §9）。
"""
from __future__ import annotations

import argparse
import subprocess
import sys

import numpy as np

SR = 8000


def load_audio(path: str, seconds: float | None) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-i", path]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float64)
    if x.size == 0:
        raise SystemExit(f"{path}: 没有音频轨")
    x -= x.mean()
    std = x.std()
    return x / std if std > 0 else x


def xcorr_offset(ref: np.ndarray, sig: np.ndarray, max_lag_s: float) -> tuple[float, float]:
    n = len(ref) + len(sig) - 1
    nfft = 1 << (n - 1).bit_length()
    c = np.fft.irfft(np.fft.rfft(sig, nfft) * np.conj(np.fft.rfft(ref, nfft)), nfft)
    max_lag = int(max_lag_s * SR)
    lags = np.concatenate([np.arange(0, max_lag + 1), np.arange(-max_lag, 0)])
    vals = np.concatenate([c[: max_lag + 1], c[-max_lag:]])
    i = int(np.argmax(vals))
    # 抛物线插值求亚样本峰值
    k = (i + np.arange(-1, 2)) % len(vals)
    y0, y1, y2 = vals[k]
    denom = y0 - 2 * y1 + y2
    frac = 0.5 * (y0 - y2) / denom if denom else 0.0
    lag = lags[i] + frac
    score = float(vals[i] / min(len(ref), len(sig)))
    # c[k] = Σ sig[n+k]·ref[n]：峰值在正 k 表示同一内容在 sig 中晚出现 k 个采样 → sig 滞后
    return lag / SR, score


def main() -> int:
    ap = argparse.ArgumentParser(description="互相关测量同组切片相对参考切片的残余偏移")
    ap.add_argument("ref")
    ap.add_argument("others", nargs="+")
    ap.add_argument("--max-lag", type=float, default=5.0, help="最大搜索偏移（秒）")
    ap.add_argument("--threshold", type=float, default=0.1, help="允许的残余偏移（秒）")
    ap.add_argument("--min-score", type=float, default=0.3, help="最低归一化相关度")
    ap.add_argument("--seconds", type=float, default=None, help="只取前 N 秒")
    a = ap.parse_args()

    ref = load_audio(a.ref, a.seconds)
    ok = True
    for p in a.others:
        sig = load_audio(p, a.seconds)
        off, score = xcorr_offset(ref, sig, a.max_lag)
        bad = abs(off) > a.threshold or score < a.min_score
        ok &= not bad
        print(f"{p}: offset={off:+.3f}s (正数=比参考滞后) score={score:.2f} {'FAIL' if bad else 'OK'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
