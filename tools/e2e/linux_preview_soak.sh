#!/usr/bin/env bash
# BUG-02 运行期验收（Linux/WSL）：真实起两路测试流 → 驱动 SharedRoomIngest
# 两路预览 → 跑 N 分钟 → 检查是否出现写入/时间戳类错误。
#
# 用法: bash tools/e2e/linux_preview_soak.sh [分钟数] [尺寸]
set -u
MINUTES="${1:-30}"
SIZE="${2:-854x480}"
REPO="/mnt/d/Project/直播切片多人/.claude/worktrees/lsc-optimization-plan-f07c3d"
PY="$HOME/lscvenv/bin/python"
cd "$REPO" || { echo "repo not found"; exit 1; }
OUT="${LSC_SOAK_OUT:-$HOME/lsc_soak}"
rm -rf "$OUT"; mkdir -p "$OUT"

cleanup() {
  [ -n "${SOAK_PID:-}" ] && kill "$SOAK_PID" 2>/dev/null
  [ -n "${STREAM_PID:-}" ] && kill "$STREAM_PID" 2>/dev/null
  sleep 1
  pkill -f "make_test_streams" 2>/dev/null
  pkill -f "live.m3u8" 2>/dev/null
}
trap cleanup EXIT INT TERM

echo "== 1. 起两路测试流 =="
"$PY" tools/e2e/make_test_streams.py --out "$OUT/hls" --rooms 2 --offset 2.0 \
      --port 18080 --size "$SIZE" > "$OUT/streams.log" 2>&1 &
STREAM_PID=$!
for _ in $(seq 1 40); do
  sleep 2
  if curl -sf -o /dev/null "http://127.0.0.1:18080/a/live.m3u8" \
     && curl -sf -o /dev/null "http://127.0.0.1:18080/b/live.m3u8"; then
    echo "   测试流就绪 (pid=$STREAM_PID)"
    break
  fi
done
curl -sf -o /dev/null "http://127.0.0.1:18080/a/live.m3u8" || { echo "测试流不可用"; exit 1; }

echo "== 2. 驱动两路共享进样预览，$MINUTES 分钟 =="
export LSC_DEV_ALLOW_PRIVATE_URLS=1
export LSC_PACKAGED=0
"$PY" tools/e2e/linux_preview_soak.py \
      --url-a "http://127.0.0.1:18080/a/live.m3u8" \
      --url-b "http://127.0.0.1:18080/b/live.m3u8" \
      --minutes "$MINUTES" \
      --out "$OUT/preview.json" &
SOAK_PID=$!
wait "$SOAK_PID"
RC=$?
echo "== 结果: $OUT/preview.json (rc=$RC) =="
exit $RC
