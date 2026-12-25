#!/usr/bin/env bash
# LSC support-service 验收脚本（不修改任何配置，不输出管理密钥）。
# 本机检查：sudo ./verify.sh --local
# 公网检查（需操作员先完成 DNS/防火墙/Caddy）：./verify.sh --public --hostname <fqdn> [--resolve <ip>] [--port 8787]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER="$HERE/helper.py"
PYTHON_BIN="${PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON_BIN="python3"; else PYTHON_BIN="python"; fi
fi
helper() { "$PYTHON_BIN" "$HELPER" "$@"; }

ENV_FILE="/etc/lsc-support/support.env"
SERVICE_NAME="lsc-support"
SERVICE_USER="lsc-support"

usage() {
  cat <<'USAGE'
用法：
  sudo ./verify.sh --local [--port 8787]
  ./verify.sh --public --hostname <fqdn> [--resolve <ip>] [--port 8787]

  --local   仅检查本机：systemd 状态、配置权限、健康检查、公开路由是否可用、管理台仅回环且需鉴权。
  --public  通过 HTTPS 检查公网暴露面：只允许 GET /api/v1/version、POST /api/v1/feedback、
            GET /api/v1/feedback/<32位小写十六进制id>；其余（/admin、/api/v1/admin、/healthz、
            /docs 等）必须由代理默认拒绝返回 404。
  --resolve 可选：测试本机 Caddy 尚未切 DNS 时，把 hostname 强制解析到指定本机/目标 IP
            （仅由操作员显式传入，不猜测公网 IP）。
USAGE
}

MODE=""
HOSTNAME_ARG=""
RESOLVE_IP=""
PORT="8787"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --local) MODE="local"; shift ;;
    --public) MODE="public"; shift ;;
    --hostname) [ "$#" -ge 2 ] || { echo "ERROR: --hostname 需要参数" >&2; exit 2; }; HOSTNAME_ARG="$2"; shift 2 ;;
    --resolve) [ "$#" -ge 2 ] || { echo "ERROR: --resolve 需要参数" >&2; exit 2; }; RESOLVE_IP="$2"; shift 2 ;;
    --port) [ "$#" -ge 2 ] || { echo "ERROR: --port 需要参数" >&2; exit 2; }; PORT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: 未知参数: $1" >&2; usage >&2; exit 2 ;;
  esac
done
[ -n "$MODE" ] || { usage >&2; exit 2; }
[[ "$PORT" =~ ^[1-9][0-9]{0,4}$ ]] || { echo "ERROR: 端口不合法" >&2; exit 2; }
command -v curl >/dev/null 2>&1 || { echo "ERROR: 缺少 curl" >&2; exit 1; }

FAILURES=0
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; FAILURES=$((FAILURES + 1)); }
expect_eq() { # actual expected label
  if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (期望 $2，实际 $1)"; fi
}

run_local() {
  local host port data_dir current_target
  [ -r "$ENV_FILE" ] || { echo "ERROR: 需要 root 读取 $ENV_FILE 做本地校验（使用 sudo）" >&2; exit 1; }
  helper validate-env "$ENV_FILE" >/dev/null || { echo "ERROR: $ENV_FILE 管理密钥校验失败" >&2; exit 1; }
  local file_mode
  file_mode="$(stat -c '%a %U:%G' "$ENV_FILE" 2>/dev/null || true)"
  expect_eq "$file_mode" "600 root:root" "配置权限为 600 root:root（不读取、不输出密钥）"
  host="$(helper env-get "$ENV_FILE" LSC_SUPPORT_HOST 2>/dev/null || true)"
  port="$(helper env-get "$ENV_FILE" LSC_SUPPORT_PORT 2>/dev/null || true)"
  host="${host:-127.0.0.1}"
  port="${port:-$PORT}"
  data_dir="$(helper env-get "$ENV_FILE" LSC_SUPPORT_DATA_DIR 2>/dev/null || true)"
  data_dir="${data_dir:-/var/lib/lsc-support}"
  expect_eq "$host" "127.0.0.1" "服务监听地址为回环 127.0.0.1"

  if command -v systemctl >/dev/null 2>&1; then
    local state
    state="$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)"
    expect_eq "${state:-inactive}" "active" "systemd 服务 $SERVICE_NAME 运行中"
    local uid
    uid="$(systemctl show -p User --value "$SERVICE_NAME" 2>/dev/null || true)"
    expect_eq "${uid:-$SERVICE_USER}" "$SERVICE_USER" "systemd 以非特权用户 $SERVICE_USER 运行"
  else
    fail "缺少 systemctl"
  fi

  current_target="$(readlink -f /opt/lsc-support/current 2>/dev/null || true)"
  if [ -n "$current_target" ] && [ -x "$current_target/venv/bin/python" ]; then
    pass "当前版本软链有效: $(basename "$current_target")"
  else
    fail "当前版本软链缺失或无效"
  fi

  local base="http://$host:$port"
  local body code
  body="$(curl -sS --max-time 5 "$base/healthz" 2>/dev/null || true)"
  if printf '%s' "$body" | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then pass "本机 /healthz 返回 ok"; else fail "本机 /healthz 健康检查失败"; fi

  body="$(curl -sS --max-time 5 "$base/api/v1/version?channel=standalone&current=1.6.1" 2>/dev/null || true)"
  if printf '%s' "$body" | grep -q '"channel"[[:space:]]*:[[:space:]]*"standalone"' && printf '%s' "$body" | grep -q '"published"'; then
    pass "本机版本接口 GET /api/v1/version 可用"
  else
    fail "本机版本接口异常"
  fi

  code="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$base/api/v1/feedback" 2>/dev/null || true)"
  expect_eq "$code" "422" "本机反馈接口 POST /api/v1/feedback 可用（空 json 被校验拒绝、不落库）"

  code="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$base/api/v1/admin/session" 2>/dev/null || true)"
  expect_eq "$code" "401" "本机管理 API 未认证被拒绝（401）"

  code="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$base/admin" 2>/dev/null || true)"
  expect_eq "$code" "200" "本机管理台页面可访问（仅回环/SSH 隧道）"

  if [ -d "$data_dir" ] && [ "$(stat -c '%U' "$data_dir" 2>/dev/null || true)" = "$SERVICE_USER" ]; then
    pass "数据目录存在且归属 $SERVICE_USER: $data_dir"
  else
    fail "数据目录归属异常: $data_dir"
  fi
}

run_public() {
  [ -n "$HOSTNAME_ARG" ] || { echo "ERROR: --public 必须显式提供 --hostname <fqdn>" >&2; exit 2; }
  local host
  host="$(helper validate-hostname "$HOSTNAME_ARG")" || { echo "ERROR: hostname 不合法" >&2; exit 2; }
  local base="https://$host"
  local -a curl_common
  # 未传 --resolve 时不做任何解析覆盖/猜测
  if [ -n "$RESOLVE_IP" ]; then
    curl_common=(-sS --max-time 10 --resolve "$host:443:$RESOLVE_IP" --resolve "$host:80:$RESOLVE_IP")
  else
    curl_common=(-sS --max-time 10)
  fi

  local body_file code body
  body_file="$(mktemp)"

  code="$(curl "${curl_common[@]}" -o "$body_file" -w '%{http_code}' "$base/api/v1/version?channel=standalone&current=1.6.1" 2>/dev/null || true)"
  body="$(cat "$body_file" 2>/dev/null || true)"
  if [ "$code" = "200" ] && printf '%s' "$body" | grep -q '"channel"[[:space:]]*:[[:space:]]*"standalone"'; then
    pass "公网 GET /api/v1/version 可用"
  else
    fail "公网 GET /api/v1/version 异常 (HTTP $code)"
  fi

  code="$(curl "${curl_common[@]}" -o "$body_file" -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$base/api/v1/feedback" 2>/dev/null || true)"
  expect_eq "$code" "422" "公网 POST /api/v1/feedback 已暴露且校验拒绝空 json（不落库）"

  code="$(curl "${curl_common[@]}" -o "$body_file" -w '%{http_code}' "$base/api/v1/feedback/00000000000000000000000000000000" 2>/dev/null || true)"
  body="$(cat "$body_file" 2>/dev/null || true)"
  if [ "$code" = "404" ] && printf '%s' "$body" | grep -q '"not_found"'; then
    pass "公网 GET /api/v1/feedback/<32位小写hex> 路由已暴露（后端 404 not_found）"
  else
    fail "公网反馈进度路由异常 (HTTP $code)"
  fi

  # 默认拒绝：以下路径必须由代理返回 404（特别是 /admin、/api/v1/admin、/healthz）
  local denied_paths=(
    "/admin"
    "/admin/"
    "/api/v1/admin/session"
    "/api/v1/admin/feedback"
    "/api/v1/admin/releases"
    "/healthz"
    "/docs"
    "/openapi.json"
    "/"
    "/api/v1/feedback"
    "/api/v1/feedback/123"
    "/api/v1/feedback/ABCDEF00000000000000000000000000"
    "/api/v1/feedback/0000000000000000000000000000000g"
  )
  local p
  for p in "${denied_paths[@]}"; do
    code="$(curl "${curl_common[@]}" --path-as-is -o "$body_file" -w '%{http_code}' "$base$p" 2>/dev/null || true)"
    if [ "$code" = "404" ]; then pass "公网默认拒绝 GET $p (404)"; else fail "公网路径未被拒绝 GET $p (HTTP $code)"; fi
  done

  code="$(curl "${curl_common[@]}" --path-as-is -o "$body_file" -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$base/api/v1/version" 2>/dev/null || true)"
  expect_eq "$code" "404" "公网拒绝 POST /api/v1/version (404)"
  code="$(curl "${curl_common[@]}" --path-as-is -o "$body_file" -w '%{http_code}' "$base/api/v1/feedback/../../../admin" 2>/dev/null || true)"
  expect_eq "$code" "404" "公网拒绝路径穿越尝试 (404)"

  # HTTP -> HTTPS 自动跳转（Caddy 自动 HTTPS；若未开 80/443 不要运行 --public）
  local http_code
  http_code="$(curl "${curl_common[@]}" -o /dev/null -w '%{http_code}' "http://$host/" 2>/dev/null || true)"
  case "$http_code" in
    301|302|307|308) pass "HTTP 自动跳转 HTTPS ($http_code)" ;;
    *) fail "HTTP 未自动跳转 HTTPS (HTTP $http_code)" ;;
  esac
  rm -f "$body_file"
}

case "$MODE" in
  local) run_local ;;
  public) run_public ;;
esac

if [ "$FAILURES" -gt 0 ]; then
  echo "验收失败: $FAILURES 项未通过" >&2
  exit 1
fi
echo "验收通过（$MODE）"
