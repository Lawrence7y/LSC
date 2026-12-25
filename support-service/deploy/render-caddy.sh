#!/usr/bin/env bash
# 生成独立 Caddy 站点片段：必须由操作员显式传入 --hostname，不预设/猜测域名。
# 本脚本不修改 /etc/caddy、不重载 Caddy、不访问网络。
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON_BIN="python3"; else PYTHON_BIN="python"; fi
fi
exec "$PYTHON_BIN" "$HERE/helper.py" render-caddy "$@"
