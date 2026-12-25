# LSC 支持服务（support-service）

独立运行的版本信息与用户反馈后端：**FastAPI + SQLite**，自带轻量 Web 管理台。
与录制主程序完全隔离：

- 独立目录、独立 Python 虚拟环境与依赖（`support-service/requirements*.txt`），不修改根目录 `requirements.txt`，也不被录制进程（`python-backend/`、`lsc/`）加载。
- 独立进程与端口（默认 `127.0.0.1:8787`），独立 SQLite 文件与附件目录。
- 桌面端只在用户主动操作时经主进程访问它；服务不可用/超时不会影响录制。

## 1. 本地启动

```bash
cd support-service

# 1) 隔离依赖（建议始终使用独立 venv）
python -m venv .venv
# Windows:
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
# Linux/macOS:
# .venv/bin/python -m pip install -r requirements-dev.txt

# 2) 管理密钥只从服务端环境变量读取，缺省/过短/弱口令会拒绝启动
# Windows PowerShell:
$env:LSC_SUPPORT_ADMIN_KEY = "请替换为至少16字符的随机强密钥"
# Windows cmd:
# set "LSC_SUPPORT_ADMIN_KEY=请替换为至少16字符的随机强密钥"
# bash:
# export LSC_SUPPORT_ADMIN_KEY='请替换为至少16字符的随机强密钥'

# 3) 启动（默认 http://127.0.0.1:8787）
.venv\Scripts\python.exe -m app
# 或：.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787
```

- 管理台：<http://127.0.0.1:8787/admin>（输入同一个管理密钥登录；会话 Cookie 为 HttpOnly + SameSite=Strict，8 小时过期）。
- 健康检查：`GET /healthz`。
- 本地测试（临时数据库 + 合成数据，不发送真实信息）：

```bash
cd support-service
.venv\Scripts\python.exe -m pytest -q
```

### 环境变量

| 变量 | 默认 | 说明 |
| :--- | :--- | :--- |
| `LSC_SUPPORT_ADMIN_KEY` | **无（必填）** | 管理密钥；只从环境变量读取。缺失、仅空白、**去首尾空白后**少于 16 字符或常见占位值直接拒绝启动。 |
| `LSC_SUPPORT_DATA_DIR` | `support-service/data` | 默认数据根目录（DB 与附件）。 |
| `LSC_SUPPORT_DB_PATH` | `<data>/support.db` | SQLite 文件路径。 |
| `LSC_SUPPORT_ATTACHMENT_DIR` | `<data>/attachments` | 附件私有存储目录（不对外静态托管）。 |
| `LSC_SUPPORT_CONTENT_RETENTION_DAYS` | `30` | 内容保留天数：到期的反馈日志正文与截图附件均会被自动删除（反馈文本与进度保留，详见第 4 节）。兼容旧变量 `LSC_SUPPORT_ATTACHMENT_RETENTION_DAYS`（新变量优先）。 |
| `LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS` | `3600` | 长驻进程后台自动清理周期（秒）；启动时先清理一次，之后在后台线程周期执行，正常退出时取消并回收任务。 |
| `LSC_SUPPORT_MAX_BODY_BYTES` | `12582912`（12 MiB） | 请求体上限（含分块流式计数）。 |
| `LSC_SUPPORT_RATE_LIMIT_VERSION_PER_MINUTE` | `120` | 版本查询每 IP 每分钟上限。 |
| `LSC_SUPPORT_RATE_LIMIT_FEEDBACK_PER_MINUTE` | `10` | 反馈提交每 IP 每分钟上限。 |
| `LSC_SUPPORT_RATE_LIMIT_STATUS_PER_MINUTE` | `120` | 反馈进度查询每 IP 每分钟上限。 |
| `LSC_SUPPORT_RATE_LIMIT_ADMIN_LOGIN_PER_MINUTE` | `10` | 管理登录每 IP 每分钟上限。 |
| `LSC_SUPPORT_TRUST_PROXY` | `0` | 是否信任反向代理的 `X-Forwarded-For`（默认 `0` 不信任）。**仅当服务隔离部署在受信反向代理之后、且该代理会覆盖/清洗 `X-Forwarded-For`（而不是透传客户端值）时**才可开启；直连或代理未覆盖该头时开启会让用户输入决定限流身份。开启后取最右侧条目并用标准 `ipaddress` 校验为规范 IP，非法值回退 socket 对端地址。 |
| `LSC_SUPPORT_SECURE_COOKIES` | `auto` | `auto`/`always`/`never`。`auto`：经 HTTPS 反向代理（`X-Forwarded-Proto: https`）时加 `Secure`，SSH 本地转发 HTTP 管理台时不加（浏览器可正常登录）；`always` 会让本机 HTTP 管理台也带 `Secure`（部分浏览器可能丢弃 Cookie）；`never` 不推荐。 |
| `LSC_SUPPORT_DOWNLOAD_HOSTS` | 空 | 可选，逗号分隔的下载链接主机允许列表（含子域名）。 |
| `LSC_SUPPORT_HOST` / `LSC_SUPPORT_PORT` | `127.0.0.1` / `8787` | 监听地址与端口。 |
| `LSC_SUPPORT_SSL_CERTFILE` / `LSC_SUPPORT_SSL_KEYFILE` | 空 | 直接由 uvicorn 终止 TLS 时同时提供。 |

桌面端配置（运行时可从主进程环境变量读取；分发者也可在**构建期注入**，终端用户无需逐个配置）：

| 变量 | 说明 |
| :--- | :--- |
| `LSC_SUPPORT_API_URL` | 支持服务基地址。生产必须是 `https://` 域名（例如 `https://support.example.com`，此处仅为占位示例，项目未提供真实域名）；仅开发模式允许 `http://127.0.0.1:<端口>` / `http://localhost:<端口>` 回环地址。未配置时：禁用反馈提交、无法检查更新，但商店版仍可打开固定商店页，独立版不能打开未知下载链接。 |
| `LSC_SUPPORT_DOWNLOAD_HOSTS` | 可选，逗号分隔的下载链接主机允许列表；桌面端会再叠加自身公网 HTTPS 校验（主机/端口/凭证/片段），不配置时仅要求服务端返回公网 HTTPS 地址。独立版应用内下载的重定向每跳都需命中该白名单，仅额外放行 `github.com` 初跳→ GitHub 官方发布资产域名（`objects.githubusercontent.com` / `release-assets.githubusercontent.com` / `github-releases.githubusercontent.com`），最多 3 跳。 |

**构建期注入（无真实用户参数的打包）**：在打包环境（CI 或本机）设置上述 `LSC_SUPPORT_API_URL` / `LSC_SUPPORT_DOWNLOAD_HOSTS` 后运行 `npm run build` / `npm run electron:build` / `npm run release`（即 Vite 构建 Electron 主进程）。**CI 发布**：`.github/workflows/ci.yml` 的 `release` job 只在 `Build unpacked app` 这一步的 `env` 中透传仓库变量 `vars.LSC_SUPPORT_API_URL` 与 `vars.LSC_SUPPORT_DOWNLOAD_HOSTS`（公开配置；未设置时为空串、沿用禁用行为）；部署者需在 GitHub 仓库 Settings → Variables 里设置这两个变量（值由部署方提供，项目未提供真实域名），**绝不**通过 Variables/Secrets 注入 `LSC_SUPPORT_ADMIN_KEY` 或任何令牌（管理密钥只存在于服务端部署环境）：

```powershell
$env:LSC_SUPPORT_API_URL = 'https://support.example.com'
$env:LSC_SUPPORT_DOWNLOAD_HOSTS = 'downloads.example.com,cdn.example.com'
cd lsc-electron && npm run build
```

`vite.config.ts` 通过 `electron/supportBuildConfig.ts` 生成 `define` 常量 `__LSC_SUPPORT_API_URL__`、`__LSC_SUPPORT_DOWNLOAD_HOSTS__` 与 `__LSC_STORE_BUILD__` 注入主进程产物（preload 只注入 `__LSC_STORE_BUILD__`）；主进程代码用 `typeof __LSC_SUPPORT_API_URL__ === 'string'` 安全降级（未经 Vite 注入的 raw tsc 构建/测试视为未配置）。仅注入这些公开配置，**绝不注入 `LSC_SUPPORT_ADMIN_KEY` 或任何令牌**；运行时环境变量仍可覆盖构建期默认值。未设置时注入空串，沿用禁用行为。

**Store 构建物理裁剪（政策 10.2.5）**：设置 `LSC_STORE_BUILD=1` 打包时，`__LSC_STORE_BUILD__` 烘培为 `true`，`vite.config.ts` 将 `electron/standaloneUpdater.ts` 别名替换为 `electron/standaloneUpdater.storeStub.ts`（`IN_APP_UPDATE_SUPPORTED=false`，工厂返回 `null`，不含任何下载/安装执行代码）；`build-msix.ps1` 同时把 `LSC_STORE_BUILD = "1"` 传入构建环境并硬断言 Store 产物不含 `support:start-update-download` / `support:install-downloaded-update` / `/LAUNCHAFTERUPDATE`。

**独立版应用内下载校验更新**：独立安装包在用户主动点击「立即下载更新」时由主进程从可信白名单下载源拉取安装包，进度回调经 `support:update-download-progress` 推送；落盘前强制校验文件大小、Windows PE 魔数（`MZ`）与 SHA-256，任一不符即拒绝并删除临时 `.part`；安装前二次重算 SHA-256 并以 `/SP- /SILENT /CLOSEAPPLICATIONS /NORESTART /LAUNCHAFTERUPDATE` 优雅停机静默升级重启；下载失败/不可用时保留可信官网下载页 `https://lsc.lawrence7y.top/#download` 兜底。Microsoft Store 版仅在 Microsoft Store 渠道分发与更新，不再在官网和 GitHub Release 提供下载，但与独立版保持相同的发版节奏。

## 2. 生产部署（Ubuntu 24.04 专用工具链，HTTPS 可选）

推荐拓扑：**Python venv + systemd 单进程非特权用户（`lsc-support`）→ uvicorn 仅监听 `127.0.0.1:8787`（可配端口）→ 可选 Caddy 自动 HTTPS 反向代理（只暴露公开 API）**。完整可交接操作手册见 [deploy/README.md](./deploy/README.md)，本节为概要。

### 2.1 交付工具（`support-service/deploy/`）

| 文件 | 说明 |
| :--- | :--- |
| `package-release.sh` | 本地精简打包：仅 `app/` 运行文件 + `requirements.txt`，拒绝测试/缓存/数据/密钥/仓库历史；输出 `.tar.gz` 与 `.sha256`。 |
| `deploy.sh` | 目标机安装/升级/回滚/状态：`install --release <tar.gz> [--port 8787] [--hostname <fqdn>] [--dry-run]`、`rollback`、`status`。 |
| `lsc-support.service` | 加固 systemd 单元（非特权、只读系统、仅 `/var/lib/lsc-support` 可写、无额外 capability）。 |
| `render-caddy.sh` | 操作员显式传入 `--hostname` 后生成独立 Caddy 站点片段；无默认域名、不改 `/etc/caddy`。 |
| `verify.sh` | 验收：`--local` 本机检查；`--public --hostname <fqdn> [--resolve <ip>]` 检查公网暴露面。 |
| `helper.py` / `tests/` | 标准库辅助（归档安全校验/解包、env 生成/校验、Caddy 渲染、健康检查）与本地离线校验。 |

### 2.2 目录与幂等要点

- 代码：`/opt/lsc-support/releases/<sha16>/{app,requirements.txt,venv}`；软链 `/opt/lsc-support/current` 与 `/opt/lsc-support/previous`。每个版本独立 venv，支持版本切换与失败自动回滚。
- 数据：`/var/lib/lsc-support/`（`support.db`、`attachments/`，归属 `lsc-support` 0700）；**部署保留现有配置与 DB/附件，不删除、不重建**。
- 配置与密钥：`/etc/lsc-support/support.env`（**root:root 0600**）；首次在目标机生成随机管理密钥与默认配置，已有文件校验但不覆盖、不改密钥。密钥不写仓库、不输出到 stdout/stderr、不进入命令行/进程参数/回执。
- 默认配置：`LSC_SUPPORT_HOST=127.0.0.1`、`LSC_SUPPORT_PORT=8787`（可配）、`LSC_SUPPORT_TRUST_PROXY=1`、`LSC_SUPPORT_SECURE_COOKIES=auto`、`LSC_SUPPORT_DATA_DIR=/var/lib/lsc-support`；重复部署同版本且健康时直接返回，同运行包幂等复用。新版本启动健康检查失败自动切回 `previous` 并复检。升级前建议按 deploy/README 手动备份数据目录（工具不自动覆盖数据）。

### 2.3 仅本机安装（**未开 443 时走这里**）

```bash
# 本地打包
cd support-service && PYTHON=python3 ./deploy/package-release.sh --out /tmp/lsc-support-runtime.tar.gz
# 目标机（root）
sudo ./deploy.sh install --release /tmp/lsc-support-runtime.tar.gz --port 8787
sudo ./verify.sh --local
```

本步骤不安装/修改 Caddy、不修改防火墙/DNS/SSH、不对外监听；仅 systemd 服务在本机回环提供 `GET /api/v1/version`、`POST /api/v1/feedback`、`GET /api/v1/feedback/{id}`、管理台与 `/healthz`。管理台经 SSH 本地转发访问：

```bash
ssh -N -L 8787:127.0.0.1:8787 <operator>@<server>
# 浏览器打开 http://127.0.0.1:8787/admin
```

**Secure Cookie 实际行为**：登录 Cookie 为 `HttpOnly + SameSite=Strict`（8 小时）。部署默认 `LSC_SUPPORT_SECURE_COOKIES=auto`：
- SSH 隧道直连 `http://127.0.0.1:8787` 时后端看到 `http`，Cookie **不带 `Secure`**，本机浏览器可正常保存/登录（回环 + SSH 加密）；
- 经 Caddy HTTPS 时（Caddy 覆盖 `X-Forwarded-Proto: https`，uvicorn 仅信任回环代理头），`auto` 会为 Cookie 加上 `Secure`；
- 若改成 `always`，本机 HTTP 管理台也会带 `Secure`，部分浏览器对 `http://127.0.0.1` 的 Secure Cookie 行为不一致可能导致登录循环，SSH HTTP 隧道建议保持 `auto`。

### 2.4 公网 HTTPS（可选，需操作员已配置 DNS 且放通 80/443）

由操作员显式传入 hostname 生成**独立 Caddy 站点片段**（不预设真实域名；本次交接操作员提供的域名为 `api.lawrence7y.top`，命令中显式传入）：

```bash
./render-caddy.sh --hostname <your-hostname> --port 8787 --out /tmp/lsc-support.caddy
# 操作员审核后：无既有站点才可直接使用；已有站点不要覆盖 Caddyfile，按现有 import/站点结构独立引入
caddy validate --config <merged-Caddyfile> --adapter caddyfile
sudo systemctl reload caddy
./verify.sh --public --hostname <your-hostname>
```

- **Caddy 2.10+**（`request_body { max_size 12MB }` 限制请求体），自动 HTTPS 证书需 80/443 可达且 DNS 指向主机。**未开 443 时不要应用 Caddy**，只做 2.3 本机安装/本机验收/SSH 管理台。
- 片段仅放行 `GET /api/v1/version`、`POST /api/v1/feedback`、`GET /api/v1/feedback/<32 位小写 hex id>`（匹配后端 `^[0-9a-f]{32}$`）；其余路径/方法（`/admin`、`/api/v1/admin/*`、`/healthz`、`/docs`、`/openapi.json`、错误 id 等）默认 `404`。
- 代理安全：`header_up X-Forwarded-For {remote_host}` / `X-Forwarded-Proto {scheme}` / `X-Real-IP {remote_host}` **覆盖**客户端传入头；后端限流默认不信任客户端 `X-Forwarded-For`，仅在隔离于受信代理且覆盖该头时启用 `LSC_SUPPORT_TRUST_PROXY=1`（取最右项并用标准 `ipaddress` 校验为规范 IP）。
- **Cloudflare 代理注意**：开启橙云代理时 Caddy 看到的直连对端是 Cloudflare 边缘 IP，按 IP 限流会退化为按边缘共享；推荐 DNS-only（灰云），或在源站仅允许 Cloudflare IP 段并配置可信 real-IP 模块从 `CF-Connecting-IP` 还原真实客户端后再覆盖 `X-Forwarded-For`（不要在源站可直连时盲信 `CF-Connecting-IP`）。Cloudflare SSL/TLS 使用 Full (strict) 并确认证书链路。详见 `deploy/README.md`。
- 不覆盖其他站点：脚本只输出片段到指定文件，不修改 `/etc/caddy` 或重载服务；合并/校验/reload 由操作员执行。

### 2.5 验收/回滚/限制

- 验收：`sudo ./verify.sh --local`（systemd 运行、非特权用户、配置 0600 root、本机健康/接口/管理鉴权）；`./verify.sh --public --hostname <fqdn>`（HTTPS 允许路由与默认拒绝、HTTP→HTTPS 跳转；未开 443 不执行）。
- 回滚：`sudo ./deploy.sh rollback`；状态：`sudo ./deploy.sh status`；升级失败自动切回上一版本并复检。
- 保留期语义（部署不改变）：日志正文与截图附件按服务端 `LSC_SUPPORT_CONTENT_RETENTION_DAYS`（默认 30 天）由服务自动清理；反馈文本与进度保留至管理员删除；部署脚本保留既有 `/var/lib/lsc-support` 中的 DB 与附件，不做迁移、不删除数据。
- 生产部署参数：HTTPS 反向代理或 uvicorn TLS、`LSC_SUPPORT_TRUST_PROXY=1`（仅受信代理覆盖 `X-Forwarded-For` 的隔离部署）、默认 `LSC_SUPPORT_SECURE_COOKIES=auto`（见上）、密钥由目标机生成并保存在服务端 0600 文件。完整手册、打包与主机操作步骤见 [deploy/README.md](./deploy/README.md)。

## 3. 接口契约（桌面端使用）

公开接口（无需管理认证，按 IP 限流）：

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/v1/version?channel=store\|standalone&current=<版本>` | 返回该渠道当前已发布版本。无已发布版本时 `published=false`、`available=false`、`version=null`。`available` 仅在版本高于 `current` 时为 `true`；商店渠道还要求发布记录勾选 `storeTested=true`。独立版返回 `downloadUrl`（仅 HTTPS 公网地址），并可选返回 `installerUrl` / `installerSha256` / `installerSize`（仅 `standalone` 渠道可用，用于应用内下载校验更新；`store` 渠道恒为 `null`，服务端严拒商店记录填写安装包字段）；商店渠道 `downloadUrl` 恒为 `null`。 |
| `POST /api/v1/feedback` | 提交反馈（JSON）。字段：`kind`(`bug`/`suggestion`/`other`)、`category`(<=80)、`description`(1..2000 字符)、`contact`(<=120)、`logs`(UTF-8 <= 256 KiB)、`screenshots`(<=3 个 PNG/JPEG data URL，每张解码后 <= 2 MiB 且校验魔数)、`version`、`platform`、`channel`。返回 `{id, token, status, createdAt}`；`token` 仅返回一次，服务端只保存 SHA-256 哈希。 |
| `GET /api/v1/feedback/{id}` | 请求头 `X-Feedback-Token: <token>` 查询进度。返回 `id/kind/summary/status/createdAt/updatedAt`，可选 `reply/fixedVersion`。凭证错误或不存在统一 404。状态集合：`new`/`processing`/`accepted`/`resolved`/`closed`。 |

管理接口（`Authorization: Bearer <LSC_SUPPORT_ADMIN_KEY>`，或管理台登录 Cookie + 写操作请求头 `X-Requested-With: lsc-admin`）：

| 方法与路径 | 说明 |
| :--- | :--- |
| `POST /api/v1/admin/login` / `POST /api/v1/admin/logout` / `GET /api/v1/admin/session` | 管理台会话。 |
| `GET /api/v1/admin/feedback?status=&limit=&offset=` | 反馈列表（不含日志正文）。 |
| `GET /api/v1/admin/feedback/{id}` | 反馈详情（含描述、脱敏日志、附件元数据）。 |
| `PATCH /api/v1/admin/feedback/{id}` | 更新 `status`、`reply`(<=2000)、`fixedVersion`（必须关联已存在的发布版本，可传 `null`/空串解除）。 |
| `GET /api/v1/admin/feedback/{id}/attachments/{attachmentId}` | 受控下载附件：`Content-Disposition: attachment`、`application/octet-stream`、`nosniff`；需管理员认证。 |
| `DELETE /api/v1/admin/feedback/{id}` | 删除反馈及其全部附件文件。 |
| `GET/POST /api/v1/admin/releases`、`PATCH/DELETE /api/v1/admin/releases/{id}` | 发布管理：`channel`、`version`、`title`、`highlights`、`priority`(`normal`/`recommended`/`important`)、`downloadUrl`（独立版发布必填且为可信 HTTPS 公网地址；商店版禁止填）、`installerUrl` / `installerSha256` / `installerSize`（仅独立版可选的应用内安装包直链、64 位小写 SHA-256 与字节数；已发布状态填了直链则必须同时提供 SHA-256；商店渠道严禁填）、`storeTested`（商店渠道是否实测，默认 `false`）、`status`(`draft`/`published`/`archived`)。同一渠道发布新版本会自动下架旧的已发布记录；允许某渠道没有任何已发布版本。 |
| `POST /api/v1/admin/maintenance/cleanup` | 立即清理到期日志与截图附件，返回 `{attachmentsDeleted, logsCleared, deleted}`（`deleted` 为两者之和）。 |

补充约定：`feedback.updatedAt` / `releases.updatedAt` 在更新接口（`PATCH`）写入时使用**微秒精度** UTC ISO 字符串，避免同一秒内多次更新得到相同时间戳导致客户端进度提醒漏判；历史秒级数据保持原样（客户端读取时兼容两者）。桌面端 `listFeedback(true)` 逐条串行刷新：成功项合并、单条失败保留该条旧记录并在全部条目都失败时 reject；本地已有记录的合并仍按 `id` 与刷新序号/`updatedAt` 防过期覆盖。

## 4. 安全设计与已知限制

已实现：

- **管理密钥**：仅从服务端环境变量读取，缺失、仅空白、去首尾空白后长度不足 16 字符或弱口令/占位值拒绝启动；恒定时间比较；登录失败不区分原因且限流。
- **越权防护**：管理接口全部需认证；反馈查询凭证按反馈隔离，错误/缺失/他人凭证统一 404；管理台 Cookie 写操作需自定义请求头防 CSRF。
- **XSS 防护**：管理台 HTML 无内联脚本，动态内容全部通过 `textContent`/DOM API 渲染（无 `innerHTML`/`eval`）；严格 CSP（`script-src 'self'`、`frame-ancestors 'none'` 等）；所有响应带 `nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`。
- **路径穿越**：附件文件名由服务端随机生成，不含任何用户输入；下载按数据库记录定位并校验解析后路径必须位于附件根目录内。
- **下载链接/主机校验（与桌面端同口径）**：仅 HTTPS、公网主机、无凭证/片段、端口仅 443/8443；拒绝 localhost/内网后缀（含 `.arpa`）、私网/保留/回环 IP、IPv6 本地/映射地址，以及**非标准数字 IP 写法**（前导零八进制 `010.0.0.1`、十六进制 `0x7f000001`、整数 `2130706433`、简写 `127.1`）与非法主机标签（空格/下划线/空标签）。服务端 `is_public_hostname` 用标准 `ipaddress` 校验；桌面端 `validateDownloadUrl` 在 WHATWG URL 归一化**之前**拒绝上述非常规数字 IPv4（包括会被归一化到公网地址的 `134744072` / `0x08080808` / `010.010.010.010`）与 `.arpa`。正常公网域名/标准公网 HTTPS 与已有 allowlist 约束保留。
- **输入限制**：请求体 12 MiB（默认，含分块流式计数）；描述/分类/联系方式/日志长度限制；截图最多 3 张、每张解码 <= 2 MiB、仅 PNG/JPEG 且校验魔数与 MIME 一致。
- **限流与代理信任边界**：版本查询、反馈提交、进度查询、管理登录分别按 IP 滑动窗口限流，超限返回 429 + `Retry-After`。默认**不信任** `X-Forwarded-For`（用 socket 对端地址，客户端伪造头无法改变限流身份）；仅当 `LSC_SUPPORT_TRUST_PROXY=1` 且服务隔离在**会覆盖/清洗该头**的受信代理后时，才取最右侧条目并用标准 `ipaddress` 校验为规范 IP，非法值回退 socket 对端；最右项是直连受信代理最后追加/写入的地址（单级代理按文档覆盖该头时即真实客户端 IP，多级受信代理链需保证右侧均为受信代理）。
- **日志与附件到期清理**：截图附件按 `expiresAt`、日志正文按 `created_at + 保留期` 到期；启动时同步清理 + 长驻期间后台线程周期自动清理（非阻塞，退出时回收任务）+ 管理台/接口手动触发；到期后日志置空、附件文件与元数据删除，反馈文本与进度保留；删除反馈时同步删除全部附件文件。清理不依赖人工操作。
- **错误脱敏**：校验错误只返回字段位置与错误类型（不回显输入值）；未处理异常统一返回通用 500，不包含堆栈、路径或 SQL 细节；日志不记录用户正文与凭证。
- **应用内更新下载校验（独立版）**：主进程仅接受缓存且绑定当前受信服务地址的安装包直链；初始地址与每一跳重定向都做公网 HTTPS 校验（仅 443/8443、无凭证/片段、拒绝内网/回环/非常规数字 IP）、最多 3 跳，且重定向主机需命中 `LSC_SUPPORT_DOWNLOAD_HOSTS` 白名单或（`github.com` 初跳）GitHub 官方发布资产域名；响应体有大小上限与 30 秒无数据超时；落盘前强制校验文件大小、Windows PE 魔数 `MZ` 与 SHA-256（timingSafeEqual），失败删除临时 `.part`；安装前二次重算 SHA-256 并校验安装包位于更新目录内，然后以 `/SP- /SILENT /CLOSEAPPLICATIONS /NORESTART /LAUNCHAFTERUPDATE` 拉起安装器。
- **Store 构建物理裁剪**：`LSC_STORE_BUILD=1` 时 `standaloneUpdater.ts` 在构建期被替换为 `standaloneUpdater.storeStub.ts`（`IN_APP_UPDATE_SUPPORTED=false`，`createStandaloneUpdater()` 返回 `null`），商店构建不注册也不暴露应用内更新 IPC，严格遵守 Microsoft Store 政策 10.2.5；商店版不含应用内下载器。
- **数据最小化**：反馈查询凭证只存哈希；管理台/查询响应不回传 token、token 哈希或附件存储文件名。
- **管理台交互**：反馈列表支持 `limit`/`offset`/`total` 上下页与状态筛选（筛选变化回第 1 页；翻页失败不修改当前 offset；删除后 total 缩水时自动退回有效页）；快速切换详情用请求序号丢弃过期响应，加载新详情期间移除旧表单；保存/删除及其后的列表刷新校验选中 ID 与请求序号，旧响应/旧错误/旧清空动作不会覆盖新选中的详情和未保存输入；发布记录可在已有条目上直接 `PATCH` 编辑 `title`/`highlights`/`priority`/`downloadUrl`/`storeTested`（无需删除重建，已发布条目编辑不重写 `publishedAt`，并有防重复提交），全部动态内容以 `textContent` 渲染。

已知限制（如实说明）：

- 限流器为**单进程内存实现**：多 worker 或多实例部署时每个进程独立计数；如需严格全局限流，请使用单 worker 或在反向代理层叠加限流。SQLite 亦按单实例部署设计。
- 商店渠道是否已有更新**无法由本服务自动查询 Microsoft Store**：`storeTested` 是管理员人工确认标记，只有标记为已实测且版本高于客户端时桌面端才推荐；未标记或无已发布版本时桌面端不声称有更新、也不误报已是最新（给出可理解提示），仍允许用户打开固定商店页自行查看。
- 商店版**未接入 Windows StoreContext 官方只读更新检测**：当前 Electron/Node 没有内置 WinRT StoreContext 投影，使用它需要原生扩展或在运行期启动外部工具，均不符合当前“不绕过打包约束、不引入运行期外部工具”的限制；因此不抓取商店网页、不调用非官方接口，保留服务端人工标记 `storeTested` 作为渠道兜底（未实测不推荐，允许手动打开商店页）。未来若引入合规的原生只读检测，可替换该人工标记而保留兜底。
- 没有邮件/短信通知、账号体系、附件在线预览或病毒扫描；管理台定位为内网/受限来源使用的轻量工具。
- 服务不包含自动备份与日志轮转，生产需按上文自行配置。
