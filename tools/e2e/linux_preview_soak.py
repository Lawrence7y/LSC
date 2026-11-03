#!/usr/bin/env python3
"""BUG-02 运行期验收：真实驱动 SharedRoomIngest 两路预览，跑 N 分钟。

这不是单元测试的替身 —— 它走真实的上游 ffmpeg + 两个 sink ffmpeg + 真实
POSIX 非阻塞 stdin，检查目标是现场日志里那三类错误：

    write could not complete without blocking
    stdin write timed out
    timestamp discontinuity

用法（WSL/Linux）：
    python tools/e2e/linux_preview_soak.py --minutes 30 \
        --url-a http://127.0.0.1:18080/a/live.m3u8 \
        --url-b http://127.0.0.1:18080/b/live.m3u8
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lsc.core.services.shared_ingest import SharedRoomIngest  # noqa: E402

BAD_PATTERNS = (
    "write could not complete without blocking",
    "stdin write timed out",
    "timestamp discontinuity",
    "stdin flush timed out",
)


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[float, str, str]] = []
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        with self._lock:
            self.records.append((time.monotonic(), record.levelname, msg))

    def bad_hits(self) -> list[tuple[float, str, str]]:
        with self._lock:
            snapshot = list(self.records)
        return [r for r in snapshot if any(p in r[2].lower() for p in BAD_PATTERNS)]


def _make_ingest(tag: str, url: str) -> SharedRoomIngest:
    return SharedRoomIngest(
        room_id=f"soak-{tag}",
        url=url,
        headers={},
        network_context={},
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url-a", required=True)
    ap.add_argument("--url-b", required=True)
    ap.add_argument("--minutes", type=float, default=30.0)
    ap.add_argument("--out", default="preview_soak.json")
    args = ap.parse_args()

    collector = _Collector()
    root = logging.getLogger("lsc")
    root.addHandler(collector)
    root.setLevel(logging.DEBUG)

    duration = args.minutes * 60.0
    ingests: dict[str, SharedRoomIngest] = {}
    subscribers: dict[str, object] = {}
    errors: dict[str, str] = {}

    print(f"[soak] 启动两路预览，计划运行 {args.minutes:.1f} 分钟", flush=True)
    for tag, url in (("a", args.url_a), ("b", args.url_b)):
        ing = _make_ingest(tag, url)
        ing.add_error_callback(
            lambda reason, detail, _t=tag: errors.__setitem__(_t, f"{reason}: {detail}")
        )
        # 订阅者：不消费数据也要注册，start_preview 才会真正建 sink。
        # drain 必须有人做，否则队列按 drop_policy 丢弃（这也正是要压测的路径）。
        subscribers[tag] = ing.attach_preview_subscriber()
        res = ing.start_preview(width=854, height=480, use_nvenc=False)
        print(f"[soak] {tag}: accepted={getattr(res, 'accepted', None)} "
              f"media_ready={getattr(res, 'media_ready', None)}", flush=True)
        ingests[tag] = ing

    report: dict = {
        "planned_minutes": args.minutes,
        "started_at": time.time(),
        "samples": [],
        "errors": errors,
    }

    start = time.monotonic()
    try:
        while time.monotonic() - start < duration:
            elapsed = time.monotonic() - start
            for tag, ing in ingests.items():
                snapshot = {
                    "t": round(elapsed, 1),
                    "room": tag,
                    "preview_segments": ing.preview_segment_count,
                    "preview_media_bytes": ing.preview_media_bytes,
                    "preview_input_bytes": ing.preview_input_bytes,
                    "dropped_bytes": ing.preview_dropped_bytes,
                    "stall_count": ing.preview_stall_count,
                    "recovery_count": ing.preview_recovery_count,
                    "preview_error": ing.preview_error,
                    "upstream_error": ing.upstream_error,
                }
                report["samples"].append(snapshot)
            # 消费预览分片，模拟真实前端；顺带统计解码是否真的产出
            for sub in subscribers.values():
                try:
                    sub.drain()
                except Exception:
                    pass
            print(
                f"[soak] t={elapsed:6.0f}s "
                + " ".join(
                    f"{t}: seg={i.preview_segment_count} in={i.preview_input_bytes // 1024}KB"
                    for t, i in ingests.items()
                ),
                flush=True,
            )
            time.sleep(15)
    except KeyboardInterrupt:
        print("[soak] 中断", flush=True)
    finally:
        for ing in ingests.values():
            try:
                ing.stop_preview_sink("soak finished")
            except Exception as exc:  # noqa: BLE001
                print(f"[soak] stop_preview 异常: {exc}", flush=True)
        for ing in ingests.values():
            try:
                ing.stop()
            except Exception as exc:  # noqa: BLE001
                print(f"[soak] stop 异常: {exc}", flush=True)

    bad = collector.bad_hits()
    report["bad_log_hits"] = [
        {"t": round(ts - start, 1), "level": lvl, "message": msg} for ts, lvl, msg in bad
    ]
    report["final"] = {
        tag: {
            "preview_segments": ing.preview_segment_count,
            "preview_media_bytes": ing.preview_media_bytes,
            "stall_count": ing.preview_stall_count,
            "recovery_count": ing.preview_recovery_count,
            "preview_error": ing.preview_error,
            "upstream_error": ing.upstream_error,
        }
        for tag, ing in ingests.items()
    }
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n=== 结果 ===", flush=True)
    for tag, fin in report["final"].items():
        print(f"{tag}: {fin}", flush=True)
    print(f"命中问题日志 {len(bad)} 条", flush=True)
    for item in report["bad_log_hits"][:10]:
        print(f"  t={item['t']}s {item['level']} {item['message'][:160]}", flush=True)

    ok = not bad and not errors and all(
        fin["preview_segments"] > 0 for fin in report["final"].values()
    )
    print("VERDICT:", "PASS" if ok else "FAIL", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
