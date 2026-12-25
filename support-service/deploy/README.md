# LSC 支持服务生产部署工具（Ubuntu 24.04 x64）

本目录提供面向 **Ubuntu 24.04 x64（2 核 2G / 5 Mbps 量级云主机）** 的最小可维护部署工具、systemd 单元、独立 Caddy 站点片段生成器、验收与回滚命令。
**范围**：仅本机文件与离线校验；不访问/登录任何服务器、不修改 DNS/防火墙/SSH、不覆盖既有 Caddy 站点、不联网/发布/提交。实际主机操作由操作员执行。

目标拓扑：**systemd 单进程非特权用户运行 uvicorn（Python venv）→ 仅监听 `127.0.0.1:8787`（端口可配）→ 可选 Caddy 自动 HTTPS 反向代理只暴露公开 API**。管理台 `/admin` 不对外暴露，仅通过 SSH 本地转发访问。

## 1. 交付文件

| 路径 | 作用 |
| :--- | :--- |
| `deploy/deploy.sh` | 目标机安装/升级/回滚/状态：幂等、保留配置与 DB、密钥仅目标机生成、失败自动回滚。 |
| `deploy/verify.sh` | 验收脚本：`--local` 本机检查；`--public --hostname <fqdn>` 检查公网暴露面（显式 hostname，不猜 IP）。 |
| `deploy/render-caddy.sh` | 显式传入 `--hostname` 后生成独立 Caddy 站点片段；不修改 `/etc/caddy`、不重载。 |
| `deploy/package-release.sh` | 本地打包：仅 `app/` 运行文件 + `requirements.txt`（排除测试、缓存、数据、密钥、仓库历史）。 |
| `deploy/lsc-support.service` | 加固后的 systemd 单元（非特权、只读系统、仅数据目录可写）。 |
| `deploy/helper.py` | 脚本共用标准库辅助（归档校验/解包、env 生成与校验、Caddy 渲染、健康检查等）。 |
| `deploy/tests/` | 离线静态/行为校验（不联网、不执行真实安装）。 |

## 2. 目标机布局（代码与数据分离）

| 路径 | 内容 / 权限 |
| :--- | :--- |
| `/opt/lsc-support/releases/<sha16>/` | 某个运行包版本的 `app/`、`requirements.txt`、独立 `venv/`；root 拥有、服务用户只读。 |
| `/opt/lsc-support/current` | 指向当前版本目录的软链。 |
| `/opt/lsc-support/previous` | 指向上一可用版本目录的软链（回滚/失败恢复用）。 |
| `/var/lib/lsc-support/` | 现有 SQLite（`support.db`）与 `attachments/`；归属 `lsc-support:lsc-support`，0700；部署不删除/覆盖。 |
| `/etc/lsc-support/support.env` | 目标机生成的运行配置；**`root:root` 0600**；包含随机管理密钥。已有文件保留、不改密钥。 |
| `/etc/lsc-support/caddy/lsc-support.caddy` | 仅当操作员显式传入 `--hostname` 时生成的 Caddy 片段；不自动应用。 |
| `/etc/systemd/system/lsc-support.service` | 本服务专用 unit（只覆盖同名文件，不碰其他服务）。 |

服务用户：`lsc-support`（系统用户，nologin）。systemd 单进程（无多 worker）：`ExecStart=/opt/lsc-support/current/venv/bin/python -m app`，`WorkingDirectory=/opt/lsc-support/current`，`EnvironmentFile=/etc/lsc-support/support.env`。`ProtectSystem=strict`、`NoNewPrivileges`、`PrivateTmp`、`CapabilityBoundingSet=`、`ReadWritePaths=/var/lib/lsc-support` 等最小权限。

## 3. 前置条件（操作员负责）

- Ubuntu 24.04 x64，systemd；root/sudo。
- 软件包：`python3`、`python3-venv`、`curl`、`util-linux`（`flock`/`runuser`）、`systemd`；安装运行包时目标机需能访问 PyPI（或通过 `PIP_INDEX_URL` 指定镜像）。
- 公网路径（可选，未开 443 时可跳过）：DNS A/AAAA 记录指向主机；云安全组/防火墙放通 TCP 80/443（HTTP-01 自动证书与 HTTPS）；**Caddy 2.10+**（`request_body` 指令需要）。这些均由操作员在云控制台/系统中自行配置，本工具不修改 DNS、防火墙、SSH 配置或任何已有站点。
- **不猜测公网 IP**：所有 `--resolve`、hostname 均由操作员显式传入。

## 4. 本地打包（在开发机上离线执行）

```bash
cd support-service
PYTHON=python3 ./deploy/package-release.sh --out /tmp/lsc-support-runtime.tar.gz
cat /tmp/lsc-support-runtime.tar.gz.sha256
```

产物仅包含 `app/` 与 `requirements.txt`（拒绝符号链接、路径穿越、测试、`__pycache__`/`.pyc`、`.venv`、`data`、数据库/日志/私钥/`.env` 等）。`helper.py validate-release` 会再校验。可先检查条目：

```bash
tar -tzf /tmp/lsc-support-runtime.tar.gz
```

把 `deploy/` 目录与运行包传到目标机（由操作员自行使用其 SSH/跳板机流程，本仓库不包含 SSH 配置）：

```bash
scp -r support-service/deploy <operator>@<server>:/tmp/lsc-support-deploy
scp /tmp/lsc-support-runtime.tar.gz <operator>@<server>:/tmp/
```

## 5. 目标机部署流程

### 5.1 先预演（无需 root，不改文件）

```bash
cd /tmp/lsc-support-deploy/deploy
./deploy.sh install --release /tmp/lsc-support-runtime.tar.gz --dry-run
```

### 5.2 仅本机安装（**未开 443 时走这里**）

```bash
sudo ./deploy.sh install --release /tmp/lsc-support-runtime.tar.gz --port 8787
```

- 首次自动创建 `lsc-support` 用户/数据目录、`/etc/lsc-support/support.env`（**管理密钥仅在目标机生成，写入 root:root 0600 文件；不打印到 stdout/stderr、不进入命令行参数/仓库/回执**）。
- 已有配置/DB 原样保留；**重复部署不会修改已有密钥**，并复用已完整准备的同哈希版本目录；同版本健康运行时不重启。
- 版本切换采用 `current` 软链原子替换；每个版本自带独立 venv（依赖与代码一起回滚）。
- 新版本重启后若本机健康检查失败：**自动切回上一版本并重启/复检**，随后以非零退出；配置、密钥、数据目录不动。
- 只启动本机 `127.0.0.1:8787`（可配端口；默认 `LSC_SUPPORT_TRUST_PROXY=1`、`LSC_SUPPORT_SECURE_COOKIES=auto`）。不安装/不修改 Caddy，不开放公网端口。
- 未传入 `--hostname` 时**不会**生成任何站点配置；只在显式传入 hostname 时额外写出片段到 `/etc/lsc-support/caddy/lsc-support.caddy`（仍不修改 `/etc/caddy`）。

验收（本机）：

```bash
sudo ./verify.sh --local
sudo ./deploy.sh status
sudo journalctl -u lsc-support -n 50 --no-pager
```

回滚/版本切换：

```bash
sudo ./deploy.sh rollback     # 切到 previous 并健康检查；失败自动恢复原版本
sudo ./verify.sh --local
```

升级：把新运行包传到目标机后重复执行 5.2 即可；失败自动回滚。

**备份（升级前建议，操作员自行执行，工具不自动覆盖/删除数据）**：

```bash
sudo systemctl stop lsc-support   # 或在线使用 sqlite3 .backup / Python sqlite3 backup API
sudo cp -a /var/lib/lsc-support /var/backups/lsc-support-$(date +%Y%m%dT%H%M%S)
sudo systemctl start lsc-support
```

### 5.3 SSH 本地转发访问管理台（不需要公网 443）

```bash
ssh -N -L 8787:127.0.0.1:8787 <operator>@<server>
# 本机浏览器打开 http://127.0.0.1:8787/admin
```

管理密钥保存在服务器 `/etc/lsc-support/support.env`（root 0600）；请只在本机安全渠道查看，不要粘贴到工单/回执/聊天记录，本工具不会输出它。

**本机 HTTP 管理会话与 Secure Cookie 的实际行为（重要）**：

- 登录成功后设置 `lsc_admin_session` Cookie（`HttpOnly`、`SameSite=Strict`、8 小时）。
- 部署默认 `LSC_SUPPORT_SECURE_COOKIES=auto`：
  - 通过 SSH 隧道访问 `http://127.0.0.1:8787/admin` 时，后端看到的协议是 `http`，Cookie **不带 `Secure`**，浏览器会正常保存并随本机回环 HTTP 请求发送 → 管理台可登录使用；流量本身经 SSH 加密，且只走回环。
  - 经 Caddy HTTPS 反向代理时，Caddy 覆盖设置 `X-Forwarded-Proto: https`，uvicorn 仅信任来自回环代理的该头（`proxy_headers=True` + `LSC_SUPPORT_TRUST_PROXY=1`），后端看到 `https`，此时 `auto` 会为 Cookie 加上 `Secure`。本工具默认不在公网暴露 `/admin`，因此公开请求不会进入管理台。
- 若手动改成 `LSC_SUPPORT_SECURE_COOKIES=always`：即使经本机 `http://127.0.0.1:8787` 访问，Cookie 也带 `Secure`；不同浏览器对 `http://127.0.0.1`/`localhost` 是否接受 `Secure` Cookie 行为不一致（部分会丢弃导致登录循环）。因此 SSH 隧道 HTTP 管理台建议保持 `auto`；若坚持 `always`，请自行确认浏览器行为或始终经 HTTPS 入口访问。
- 不要把 `/admin` 加进公网 Caddy 允许路径；管理 API 的 CSRF/鉴权逻辑保持原样。

## 6. 公网 HTTPS（可选；仅在操作员已配置 DNS 且放通 80/443 后）

不预设域名：生成站点配置必须由操作员显式传入 hostname（本次交接由操作员确认的域名为 `api.lawrence7y.top`，命令中显式传入即可；脚本/模板不写死）：

```bash
cd /tmp/lsc-support-deploy/deploy
./render-caddy.sh --hostname api.lawrence7y.top --port 8787 --out /tmp/lsc-support.caddy
```

或安装时附带 `--hostname api.lawrence7y.top`（同样只生成片段文件）。

**独立站点片段，不覆盖其他站点**：

- 如果目标机没有既有 Caddy 站点：备份/确认后，由操作员把片段安装为 `/etc/caddy/Caddyfile`（或直接 `caddy run --config /tmp/lsc-support.caddy` 验证），执行 `caddy validate --config <file> --adapter caddyfile` 后再 `systemctl reload caddy`。
- 如果已有 Caddy 站点/配置：**不要覆盖 `/etc/caddy/Caddyfile`**。先备份，确认现有 Caddyfile 是否包含 `import` 目录（如 `import /etc/caddy/sites/*.caddy`）；把片段复制到被 import 的独立文件并按需调整/验证；或由操作员手工合并该 site block。所有 Caddy 改动由操作员执行并 `caddy validate` 通过后再 reload。
- 片段要求 **Caddy 2.10+**（`request_body` 指令限制请求体 12MB，与后端请求体上限配套）；更旧版本需先由操作员升级 Caddy。自动 HTTPS 证书由 Caddy 为显式 hostname 申请（需 DNS 指向目标机且 80/443 可达）。

片段安全约束（生成器输出）：

- 仅允许三条路由：`GET /api/v1/version`、`POST /api/v1/feedback`、`GET /api/v1/feedback/<32 位小写十六进制 id>`（与后端 `^[0-9a-f]{32}$` 完全一致）。
- 默认 `handle { respond "Not Found" 404 }` 拒绝一切其他路径/方法，包括 `/admin`、`/api/v1/admin/*`、`/healthz`、`/docs`、`/openapi.json`、`/api/v1/feedback` 集合、错误 id 大小写/长度等。
- 代理头安全覆盖：`header_up X-Forwarded-For {remote_host}` / `X-Forwarded-Proto {scheme}` / `X-Real-IP {remote_host}` 覆盖客户端传入值；后端仅信任回环代理传来的最右规范 IP（标准 `ipaddress` 校验）。
- `request_body { max_size 12MB }` 限制请求体；不启用 header 日志，避免记录 `X-Feedback-Token` 等敏感请求头。

公网验收（在 DNS/防火墙/Caddy 就绪后由操作员执行；未开 443 时不要执行）：

```bash
./verify.sh --public --hostname api.lawrence7y.top
# 若本机 Caddy 已起但 DNS 未切换，可显式指定：
# ./verify.sh --public --hostname api.lawrence7y.top --resolve 127.0.0.1
```

`verify.sh --public` 检查：GET version 200、POST feedback 空 JSON 422（不落库）、进度路由 32 位小写 hex 404 `not_found`、所有非允许路径/方法 404、HTTP 自动跳转 HTTPS。**若 443 未开/无法申请证书**：停留在 5.2 仅本机安装、`verify.sh --local` 与 SSH 管理台路径；不要应用 Caddy 片段，也不要改防火墙。

**Cloudflare 代理时限流身份说明**：

- 本方案的限流按客户端 IP 分桶；默认片段将 `X-Forwarded-For` 覆盖为 Caddy 看到的直连对端 `{remote_host}`。
- 若域名开启 Cloudflare 橙云代理（Proxied），Caddy 的 `{remote_host}` 是 Cloudflare 边缘 IP 而不是真实用户 IP，所有用户可能共享边缘 IP 的限流桶（相互影响/绕过弱化）。此时必须由操作员二选一：
  1. 推荐：将 DNS 记录设为 **DNS only（灰云）**，让 Caddy 直接看到真实客户端 IP（自动证书仍由 Caddy 处理；需 80/443 对公网可达）。
  2. 保持橙云：将源站 80/443 防火墙仅允许 Cloudflare 官方 IP 段，并在 Caddy 上使用可信的 Cloudflare 真实 IP 方案（如带 real-IP/Cloudflare IP 模块的 Caddy 构建或受支持的 trusted proxies 配置）校验来源后从 `CF-Connecting-IP` 还原客户端 IP，再覆盖传给后端的 `X-Forwarded-For`；**不要**在源站可被直连时盲目信任 `CF-Connecting-IP`（可被伪造）。同时在 Cloudflare 侧设置 SSL/TLS 模式为 Full (strict) 并确认自动证书链路（HTTP-01 经代理或 DNS-01）可用。
- 本仓库脚本不修改 DNS/防火墙，也不会自动配置 Cloudflare；上述由操作员按其环境执行并重新运行 `verify.sh --public`。

## 7. 管理密钥、幂等与回滚要点

- 密钥只在目标机首次生成（`secrets.token_urlsafe(48)`），写入 `/etc/lsc-support/support.env`（root:root 0600），不写仓库、不打印、不进命令行参数/进程参数、不写入部署回执。已有配置文件存在时部署只校验权限与密钥有效性，不改写、不重新生成。
- 重复部署同一运行包：复用同哈希版本目录与 venv；同版本运行健康时直接返回，不重启、不改配置/密钥/DB。
- 版本切换/失败回滚：每个版本独立目录与 venv；`current`/`previous` 软链原子切换；新版本健康检查失败自动切回旧版本并检验；`deploy.sh rollback` 手动切回并验证，失败自动恢复原版本。
- 数据保留：`/var/lib/lsc-support` 下的 SQLite 与附件不删除、不重建；现有配置键不被覆盖；部署脚本不放宽目录权限（数据目录 0700 归属服务用户，配置 0600 root）。
- 限制：本仓库仅做了本地离线静态/辅助校验（脚本语法、打包、Caddy 片段、env 生成/保留、helper 行为）；**尚未在真实 Ubuntu 24.04 云主机执行安装/Caddy/SSH/Cloudflare 实测**，上述主机侧步骤需由协调者/操作员执行并复跑 `verify.sh` 验收。
