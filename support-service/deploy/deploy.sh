#!/usr/bin/env bash
# LSC support-service 目标机部署脚本（Ubuntu 24.04 + systemd；仅本机操作，不访问网络配置/DNS/防火墙）。
# 首次/升级：sudo ./deploy.sh install --release <runtime.tar.gz> [--port 8787] [--hostname <fqdn>] [--dry-run]
# 回滚：      sudo ./deploy.sh rollback
# 状态：      ./deploy.sh status
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER="$SCRIPT_DIR/helper.py"
PYTHON_BIN="${PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON_BIN="python3"; else PYTHON_BIN="python"; fi
fi

APP_ROOT="/opt/lsc-support"
RELEASES_DIR="$APP_ROOT/releases"
CURRENT_LINK="$APP_ROOT/current"
PREVIOUS_LINK="$APP_ROOT/previous"
CONFIG_ROOT="/etc/lsc-support"
ENV_FILE="$CONFIG_ROOT/support.env"
CADDY_DIR="$CONFIG_ROOT/caddy"
UNIT_PATH="/etc/systemd/system/lsc-support.service"
SERVICE_NAME="lsc-support"
SERVICE_USER="lsc-support"
DEFAULT_DATA_DIR="/var/lib/lsc-support"
LOCK_FILE="/run/lock/lsc-support-deploy.lock"

die() { echo "ERROR: $*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
LSC support-service 部署脚本（仅本机操作；不修改 DNS/防火墙/其他 Caddy 站点）

用法：
  sudo ./deploy.sh install --release <lsc-support-runtime.tar.gz> [--port 8787] [--hostname <fqdn>]
  sudo ./deploy.sh install --release <lsc-support-runtime.tar.gz> --dry-run

  sudo ./deploy.sh rollback        # 切回上一版本并健康检查；失败自动切回原版本
  sudo ./deploy.sh status          # 查看当前/上一版本、服务状态、本机健康（不输出管理密钥）
  ./deploy.sh --help

说明：
  - 运行包由 deploy/package-release.sh 生成，仅包含 app/ 与 requirements.txt。
  - 首次安装在本机生成 /etc/lsc-support/support.env（root:root 0600，含随机管理密钥），
    绝不打印密钥、不写入仓库/回执；已有配置与数据库保留，重复部署不改密钥。
  - 安装路径：/opt/lsc-support/releases/<id>（代码+venv），/var/lib/lsc-support（数据），
    当前版本软链 /opt/lsc-support/current，上一版本软链 /opt/lsc-support/previous。
  - 默认只监听 127.0.0.1:8787；不自动安装/修改 Caddy。只有显式传入 --hostname <fqdn> 才
    生成 Caddy 片段到 /etc/lsc-support/caddy/lsc-support.caddy（不预设域名、不改现有站点）。
USAGE
}

helper() { "$PYTHON_BIN" "$HELPER" "$@"; }

require_root() {
  [ "$(id -u)" -eq 0 ] || die "该操作需要 root（请使用 sudo 运行）"
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "缺少必需命令: $1"
}

validate_port() {
  local port="$1"
  [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] || die "端口不合法: $port"
  [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || die "端口超出范围: $port"
}

env_get_or() {
  local key="$1" fallback="$2" value=""
  if [ -f "$ENV_FILE" ]; then
    value="$(helper env-get "$ENV_FILE" "$key" 2>/dev/null || true)"
  fi
  if [ -n "$value" ]; then printf '%s' "$value"; else printf '%s' "$fallback"; fi
}

set_symlink() {
  local target="$1" link="$2" tmp
  tmp="${link}.tmp.$$"
  ln -s "$target" "$tmp"
  mv -Tf "$tmp" "$link"
}

wait_health() {
  local host="$1" port="$2" i
  for i in $(seq 1 40); do
    if helper health-check "$host" "$port" >/dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  return 1
}

render_site_if_requested() {
  local hostname_arg="$1" port="$2"
  if [ -z "$hostname_arg" ]; then
    echo "提示：未传入 --hostname，未生成 Caddy 站点片段（不预设/猜测域名）。"
    echo "      需要公网 HTTPS 时，由操作员显式运行: ./render-caddy.sh --hostname <your-hostname> --port $port --out <file>"
    return 0
  fi
  install -d -m 0700 -o root -g root "$CADDY_DIR"
  helper render-caddy --hostname "$hostname_arg" --port "$port" --out "$CADDY_DIR/lsc-support.caddy" >/dev/null
  chmod 0644 "$CADDY_DIR/lsc-support.caddy"
  echo "Caddy 站点片段已生成（未修改 /etc/caddy 或重载服务）: $CADDY_DIR/lsc-support.caddy"
}

cmd_install() {
  local release_archive="" port="8787" hostname_arg="" dry_run=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --release)
        [ "$#" -ge 2 ] || die "--release 需要参数"
        release_archive="$2"; shift 2 ;;
      --port)
        [ "$#" -ge 2 ] || die "--port 需要参数"
        port="$2"; shift 2 ;;
      --hostname)
        [ "$#" -ge 2 ] || die "--hostname 需要参数"
        hostname_arg="$2"; shift 2 ;;
      --dry-run)
        dry_run=1; shift ;;
      -h|--help) usage; exit 0 ;;
      *) die "未知参数: $1" ;;
    esac
  done
  [ -n "$release_archive" ] || die "缺少 --release <tar.gz>"
  validate_port "$port"
  [ -f "$release_archive" ] || die "运行包不存在: $release_archive"
  helper validate-release "$release_archive" >/dev/null || die "运行包校验失败"

  local validated_host=""
  if [ -n "$hostname_arg" ]; then
    validated_host="$(helper validate-hostname "$hostname_arg")" || die "hostname 不合法"
  fi
  local sha release_id release_dir
  sha="$(helper sha256 "$release_archive")" || die "无法计算运行包 sha256"
  release_id="${sha:0:16}"
  release_dir="$RELEASES_DIR/$release_id"

  if [ "$dry_run" -eq 1 ]; then
    echo "DRY-RUN 计划（不修改任何文件）:"
    echo "  release: $release_archive (id=$release_id)"
    echo "  code: $APP_ROOT/current -> $release_dir"
    echo "  data: $DEFAULT_DATA_DIR (existing DB/attachments preserved)"
    echo "  config: $ENV_FILE (only create if missing; existing file/key untouched)"
    echo "  service: $SERVICE_NAME (user=$SERVICE_USER, listen=127.0.0.1:$port)"
    echo "  unit: $UNIT_PATH"
    if [ -n "$validated_host" ]; then
      echo "  caddy snippet: $CADDY_DIR/lsc-support.caddy (hostname=$validated_host)"
    else
      echo "  caddy snippet: skipped (no --hostname supplied)"
    fi
    return 0
  fi

  require_root
  for cmd in systemctl groupadd useradd runuser install ln mv readlink flock stat; do
    require_cmd "$cmd"
  done
  mkdir -p /run/lock
  exec 9>"$LOCK_FILE"
  flock -n 9 || die "另一个部署任务正在运行"

  # 1) 配置与密钥：已有文件绝不覆盖/改写管理密钥；缺失时仅在目标机生成（0600 root:root）
  local effective_host effective_port data_dir
  if [ -e "$ENV_FILE" ]; then
    chown root:root "$ENV_FILE"
    chmod 0600 "$ENV_FILE"
    chmod 0700 "$CONFIG_ROOT"
    helper validate-env "$ENV_FILE" >/dev/null || die "已有 $ENV_FILE 中管理密钥缺失/不合法；拒绝覆盖，请人工检查"
    effective_host="$(env_get_or LSC_SUPPORT_HOST 127.0.0.1)"
    effective_port="$(env_get_or LSC_SUPPORT_PORT 8787)"
    data_dir="$(env_get_or LSC_SUPPORT_DATA_DIR "$DEFAULT_DATA_DIR")"
    echo "保留已有配置: $ENV_FILE（管理密钥不显示、不修改；port=$effective_port）"
    if [ "$effective_port" != "$port" ]; then
      echo "提示：已有配置端口为 $effective_port（忽略本次 --port $port；如需修改请手动编辑 $ENV_FILE 后重启服务）。"
    fi
  else
    install -d -m 0700 -o root -g root "$CONFIG_ROOT"
    helper create-env "$ENV_FILE" "$port" "$DEFAULT_DATA_DIR" >/dev/null || die "创建 $ENV_FILE 失败"
    chown root:root "$ENV_FILE"
    chmod 0600 "$ENV_FILE"
    helper validate-env "$ENV_FILE" >/dev/null || die "$ENV_FILE 校验失败"
    if [ "$(stat -c '%a' "$ENV_FILE")" != "600" ]; then
      die "$ENV_FILE 权限不是 600，拒绝继续"
    fi
    effective_host="127.0.0.1"
    effective_port="$port"
    data_dir="$DEFAULT_DATA_DIR"
    echo "已在本机生成配置: $ENV_FILE（root:root 0600；管理密钥仅在目标机生成，未输出）"
  fi
  if [ "$data_dir" != "$DEFAULT_DATA_DIR" ]; then
    echo "警告：已有配置数据目录为 $data_dir；systemd 单元 ReadWritePaths 默认仅 /var/lib/lsc-support，请自行确认权限/沙箱路径。" >&2
  fi

  # 2) 非特权服务用户与数据目录（代码/数据分离；保留已有 DB/附件内容）
  if ! getent group "$SERVICE_USER" >/dev/null 2>&1; then
    groupadd --system "$SERVICE_USER"
  fi
  if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --gid "$SERVICE_USER" --home-dir "$data_dir" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  fi
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$data_dir"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$data_dir/attachments"
  chown -R "$SERVICE_USER:$SERVICE_USER" "$data_dir"

  # 3) 代码版本目录（按运行包内容哈希幂等复用）与独立 venv
  install -d -m 0755 -o root -g root "$APP_ROOT" "$RELEASES_DIR"
  local current_target=""
  if [ -L "$CURRENT_LINK" ]; then
    current_target="$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)"
  fi
  if [ -d "$release_dir" ] && [ -f "$release_dir/.lsc-release-complete" ] && \
     [ "$(cat "$release_dir/.lsc-release-complete")" = "$sha" ] && \
     [ -x "$release_dir/venv/bin/python" ]; then
    echo "版本目录已存在且完整，复用: $release_dir"
  else
    if [ "$current_target" = "$release_dir" ]; then
      die "当前运行版本目录不完整或哈希不匹配，拒绝原地修改: $release_dir"
    fi
    rm -rf "$release_dir"
    install -d -m 0755 -o root -g root "$release_dir"
    if ! helper extract-release "$release_archive" "$release_dir" >/dev/null; then
      rm -rf "$release_dir"
      die "解包失败"
    fi
    chown -R root:root "$release_dir"
    chmod -R u=rwX,go=rX "$release_dir"
    if ! "$PYTHON_BIN" -m venv "$release_dir/venv"; then
      rm -rf "$release_dir"
      die "创建 Python venv 失败（请确认已安装 python3-venv）"
    fi
    if ! "$release_dir/venv/bin/python" -m pip install --disable-pip-version-check --no-cache-dir -r "$release_dir/requirements.txt"; then
      rm -rf "$release_dir"
      die "安装 Python 依赖失败（检查目标机出网/PyPI 镜像或 PIP_INDEX_URL）"
    fi
    if ! ( cd "$release_dir" && runuser -u "$SERVICE_USER" -- env PYTHONDONTWRITEBYTECODE=1 "$release_dir/venv/bin/python" -c 'import app, app.main' ); then
      rm -rf "$release_dir"
      die "版本导入自检失败（未切换当前版本）"
    fi
    printf '%s\n' "$sha" > "$release_dir/.lsc-release-complete"
    chmod 0644 "$release_dir/.lsc-release-complete"
    chown root:root "$release_dir/.lsc-release-complete"
  fi

  # 4) systemd 单元（仅覆盖本项目自己的 lsc-support.service）
  [ -f "$SCRIPT_DIR/lsc-support.service" ] || die "缺少 systemd 单元: $SCRIPT_DIR/lsc-support.service"
  install -m 0644 -o root -g root "$SCRIPT_DIR/lsc-support.service" "$UNIT_PATH"
  systemctl daemon-reload

  # 幂等：同版本已运行且健康则不重启、不动任何文件
  if [ "$current_target" = "$release_dir" ] && systemctl is-active --quiet "$SERVICE_NAME"; then
    if wait_health "$effective_host" "$effective_port"; then
      echo "已是当前版本且健康，无需重启: $release_id"
      render_site_if_requested "$validated_host" "$effective_port"
      return 0
    fi
  fi

  # 5) 记录回滚目标，原子切换 current，重启并等待本机健康检查
  local rollback_target="" old_previous_target=""
  if [ -L "$PREVIOUS_LINK" ]; then
    old_previous_target="$(readlink -f "$PREVIOUS_LINK" 2>/dev/null || true)"
  fi
  if [ -n "$current_target" ] && [ "$current_target" != "$release_dir" ] && [ -d "$current_target" ]; then
    rollback_target="$current_target"
  fi
  if [ -z "$rollback_target" ] && [ -L "$PREVIOUS_LINK" ]; then
    local prev_old
    prev_old="$(readlink -f "$PREVIOUS_LINK" 2>/dev/null || true)"
    if [ -n "$prev_old" ] && [ "$prev_old" != "$release_dir" ] && [ -d "$prev_old" ]; then
      rollback_target="$prev_old"
    fi
  fi
  if [ -n "$rollback_target" ]; then
    set_symlink "$rollback_target" "$PREVIOUS_LINK"
  fi
  set_symlink "$release_dir" "$CURRENT_LINK"
  systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
  systemctl restart "$SERVICE_NAME" >/dev/null 2>&1 || true

  if ! wait_health "$effective_host" "$effective_port"; then
    echo "ERROR: 新版本未通过本机健康检查: $release_id" >&2
    if [ -n "$rollback_target" ]; then
      echo "尝试自动回滚到上一版本: $rollback_target" >&2
      set_symlink "$rollback_target" "$CURRENT_LINK"
      systemctl restart "$SERVICE_NAME" >/dev/null 2>&1 || true
      if wait_health "$effective_host" "$effective_port"; then
        if [ -n "$old_previous_target" ] && [ "$old_previous_target" != "$rollback_target" ] && [ -d "$old_previous_target" ]; then
          set_symlink "$old_previous_target" "$PREVIOUS_LINK"
        elif [ -z "$old_previous_target" ]; then
          rm -f "$PREVIOUS_LINK"
        fi
        echo "已回滚到上一版本且健康检查通过: $(basename "$rollback_target")" >&2
        exit 1
      fi
      echo "ERROR: 自动回滚后仍未通过健康检查，请人工介入并查看 journalctl -u $SERVICE_NAME" >&2
      exit 2
    fi
    systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl disable "$SERVICE_NAME" >/dev/null 2>&1 || true
    rm -f "$CURRENT_LINK"
    echo "ERROR: 首次安装失败，已停止并禁用服务（未触碰配置/数据）；可修复后重试。" >&2
    exit 1
  fi

  echo "部署成功: release=$release_id current=$CURRENT_LINK listen=$effective_host:$effective_port"
  echo "数据目录（保留现有 DB/附件）: $data_dir"
  echo "配置文件（不显示密钥）: $ENV_FILE"
  echo "验收: sudo $SCRIPT_DIR/verify.sh --local"
  echo "管理台: ssh -N -L $effective_port:127.0.0.1:$effective_port <operator>@<server> 后打开 http://127.0.0.1:$effective_port/admin"
  render_site_if_requested "$validated_host" "$effective_port"
}

cmd_rollback() {
  if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then usage; exit 0; fi
  [ "$#" -eq 0 ] || die "rollback 不接受参数"
  require_root
  for cmd in systemctl flock readlink ln mv; do require_cmd "$cmd"; done
  [ -f "$ENV_FILE" ] || die "缺少配置: $ENV_FILE"
  helper validate-env "$ENV_FILE" >/dev/null || die "配置校验失败，拒绝操作"
  local host port current_target rollback_target
  host="$(env_get_or LSC_SUPPORT_HOST 127.0.0.1)"
  port="$(env_get_or LSC_SUPPORT_PORT 8787)"
  [ -L "$CURRENT_LINK" ] || die "当前没有已安装版本"
  current_target="$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)"
  [ -L "$PREVIOUS_LINK" ] || die "没有可回滚的上一版本"
  rollback_target="$(readlink -f "$PREVIOUS_LINK" 2>/dev/null || true)"
  [ -n "$rollback_target" ] && [ -d "$rollback_target" ] || die "上一版本目录不存在"
  [ "$rollback_target" != "$current_target" ] || die "上一版本与当前版本相同，无需回滚"
  mkdir -p /run/lock
  exec 9>"$LOCK_FILE"
  flock -n 9 || die "另一个部署任务正在运行"
  set_symlink "$rollback_target" "$CURRENT_LINK"
  systemctl restart "$SERVICE_NAME" >/dev/null 2>&1 || true
  if wait_health "$host" "$port"; then
    if [ -n "$current_target" ] && [ -d "$current_target" ]; then
      set_symlink "$current_target" "$PREVIOUS_LINK"
    fi
    echo "回滚成功: 当前版本 $(basename "$rollback_target")（原版本 $(basename "${current_target:-none}") 保留为 previous）"
    return 0
  fi
  echo "ERROR: 回滚版本未通过健康检查，恢复原版本" >&2
  if [ -n "$current_target" ] && [ -d "$current_target" ]; then
    set_symlink "$current_target" "$CURRENT_LINK"
    systemctl restart "$SERVICE_NAME" >/dev/null 2>&1 || true
    wait_health "$host" "$port" || echo "ERROR: 恢复原版本后仍未通过健康检查，请人工介入" >&2
  fi
  exit 1
}

cmd_status() {
  if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then usage; exit 0; fi
  local cur="none" prev="none" state="unknown" health="no" host port
  if [ -L "$CURRENT_LINK" ]; then cur="$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)"; [ -n "$cur" ] && cur="$(basename "$cur")"; fi
  if [ -L "$PREVIOUS_LINK" ]; then prev="$(readlink -f "$PREVIOUS_LINK" 2>/dev/null || true)"; [ -n "$prev" ] && prev="$(basename "$prev")"; fi
  if command -v systemctl >/dev/null 2>&1; then
    state="$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)"
    [ -n "$state" ] || state="inactive"
  fi
  host="$(env_get_or LSC_SUPPORT_HOST 127.0.0.1)"
  port="$(env_get_or LSC_SUPPORT_PORT 8787)"
  if helper health-check "$host" "$port" >/dev/null 2>&1; then health="ok"; else health="failed"; fi
  echo "service=$SERVICE_NAME state=$state current=${cur:-none} previous=${prev:-none} health=$health listen=$host:$port"
  if [ -e "$ENV_FILE" ]; then
    echo "config=$ENV_FILE mode=$(stat -c '%a %U:%G' "$ENV_FILE" 2>/dev/null || echo unknown)"
  else
    echo "config=missing path=$ENV_FILE"
  fi
}

cmd="${1:-}"
[ "$#" -gt 0 ] && shift
case "$cmd" in
  install|deploy) cmd_install "$@" ;;
  rollback) cmd_rollback "$@" ;;
  status) cmd_status "$@" ;;
  -h|--help|help|"") usage ;;
  *) die "未知命令: $cmd（使用 --help 查看用法）" ;;
esac
