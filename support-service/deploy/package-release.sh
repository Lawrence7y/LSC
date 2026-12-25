#!/usr/bin/env bash
# 生成精简运行包：仅 app/ 运行文件 + requirements.txt，不含测试/缓存/数据/私钥/历史。
# 输出 tarball 与同名 .sha256；不联网、不提交。
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON_BIN="python3"; else PYTHON_BIN="python"; fi
fi
if [ "$#" -eq 0 ]; then
  echo "用法: $0 --out <lsc-support-runtime.tar.gz>" >&2
  exit 2
fi
exec "$PYTHON_BIN" "$HERE/helper.py" package-release --source "$HERE/.." "$@"
