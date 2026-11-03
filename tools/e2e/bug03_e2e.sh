#!/usr/bin/env bash
# BUG-03 端到端：起测试流 + 后端 + 跑「先对齐→再录制→加切片」。
set -u
REPO="/mnt/d/Project/直播切片多人/.claude/worktrees/lsc-optimization-plan-f07c3d"
PY="$HOME/lscvenv/bin/python"
cd "$REPO" || exit 1
OUT=${LSC_BUG03_OUT:-$HOME/lsc_bug03}
rm -rf "$OUT"; mkdir -p "$OUT"
RUNDIR="$OUT/run"; mkdir -p "$RUNDIR"

cleanup() {
  [ -n "${BACKEND_PID:-}" ] && kill "$BACKEND_PID" 2>/dev/null
  [ -n "${STREAM_PID:-}" ] && kill "$STREAM_PID" 2>/dev/null
  sleep 1
  pkill -f "make_test_streams" 2>/dev/null
  pkill -f "live.m3u8" 2>/dev/null
}
trap cleanup EXIT INT TERM

echo "== 1. 测试流 =="
"$PY" tools/e2e/make_test_streams.py --out "$OUT/hls" --rooms 2 --offset 2.0 \
      --port 18081 --size 854x480 > "$OUT/streams.log" 2>&1 &
STREAM_PID=$!
for _ in $(seq 1 40); do
  sleep 2
  if curl -sf -o /dev/null "http://127.0.0.1:18081/a/live.m3u8" \
     && curl -sf -o /dev/null "http://127.0.0.1:18081/b/live.m3u8"; then break; fi
done
curl -sf -o /dev/null "http://127.0.0.1:18081/a/live.m3u8" || { echo "测试流不可用"; exit 1; }
echo "   就绪"

echo "== 2. 后端 =="
echo "   日志: $OUT/backend.log"
export LSC_DATA_DIR="$OUT/data"
export LSC_DEV_ALLOW_PRIVATE_URLS=1
export LSC_PACKAGED=0
export LSC_WS_TOKEN_REQUIRED=0
mkdir -p "$OUT/data"
"$PY" python-backend/main.py > "$OUT/backend.log" 2>&1 &
BACKEND_PID=$!
for _ in $(seq 1 30); do
  sleep 1
  grep -q "WebSocket server ready" "$OUT/backend.log" 2>/dev/null && break
done
grep -q "WebSocket server ready" "$OUT/backend.log" || { echo "后端未就绪:"; tail -20 "$OUT/backend.log"; exit 1; }
WS_PORT=$(grep -oE "ws://127.0.0.1:[0-9]+" "$OUT/backend.log" | head -1 | grep -oE "[0-9]+$")
echo "   后端就绪 ws_port=$WS_PORT"

echo "== 3. 跑 BUG-03 E2E =="
cd "$RUNDIR"
"$PY" "$REPO/tools/e2e/bug03_alignment_then_record_e2e.py" \
      --port 18081 --ws "ws://127.0.0.1:${WS_PORT:-9876}"
RC=$?
echo "== rc=$RC, 结果 $OUT/bug03_e2e_result.json =="
[ -f "$RUNDIR/bug03_e2e_result.json" ] && cp "$RUNDIR/bug03_e2e_result.json" "$OUT/" && cat "$OUT/bug03_e2e_result.json"
exit $RC
