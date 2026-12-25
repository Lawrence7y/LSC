# nginx Tunnel 回源配置检查说明（support-service）

`nginx-tunnel.conf` 是供后续 **Cloudflare Tunnel（cloudflared）** 使用的独立
`http {}` → `server` 片段：仅监听 `127.0.0.1:18787`，`server_name` 为
`api.lawrence7y.top`，把三个公开 API 路由代理到 `127.0.0.1:8787`，其余全部拒绝。
它不新增/修改公网 80 端口站点，不涉及 systemd 单元或 Caddy（由其他线程负责）。
域名实名、DNS、隧道路由与目标机操作均由协调者/操作员执行，本文件只作样例与本地检查依据。

## 边界与前提

- **只在 loopback + 受信 tunnel 下使用**：`127.0.0.1:18787` 只能由本机 cloudflared 访问；
  不要把 18787/8787 改成公网监听、端口转发或开放防火墙。任意本机进程仍可伪造
  `CF-Connecting-IP`，因此信任边界是“仅回环 + 仅受信 cloudflared”。
- tunnel ingress 仅将 `api.lawrence7y.top` 指向 `http://127.0.0.1:18787`（由协调者配置）。
- 仅允许 `GET /api/v1/version`、`POST /api/v1/feedback`、`GET /api/v1/feedback/{32位小写hex}`；
  `/admin`、`/api/v1/admin/*`、`/docs`、`/openapi.json`、`/healthz` 等一律 404，绝不转发。
- 非 `api.lawrence7y.top` 的 Host 直接断开（444）。location 匹配规范化 `$uri`，
  管理/状态路由用固定规范路径回源，不转发 `$request_uri`，避免上游二次解码路径变义。
- `client_max_body_size 12m` 对齐后端默认 `LSC_SUPPORT_MAX_BODY_BYTES`；若改后端上限需同步调整。
  `access_log off`，不记录查询串/反馈 id；请求体流式转发，不在 nginx 落盘。
- **无密钥**：本配置与文档不含 `LSC_SUPPORT_ADMIN_KEY`、Feedback token、cloudflared token、
  TLS 私钥或任何云厂商凭据；管理密钥只应留在 `/etc/lsc-support/support.env`（0600），
  tunnel/Cloudflare 凭据由协调者单独管理，不要写入 nginx 配置或仓库。

## 必要的后端环境变量

`/etc/lsc-support/support.env`（仅操作员维护，勿提交）：

```ini
LSC_SUPPORT_HOST=127.0.0.1
LSC_SUPPORT_PORT=8787
LSC_SUPPORT_TRUST_PROXY=1
LSC_SUPPORT_SECURE_COOKIES=always
```

`LSC_SUPPORT_TRUST_PROXY=1` 是必要的：nginx 用 tunnel 传入的 `CF-Connecting-IP` 覆盖
`X-Forwarded-For`，后端开启后才按真实客户端 IP 限流；后端会取最右项并做规范 IP 校验，
非法则回退到 socket 对端（127.0.0.1）。**仅在本配置的 loopback + 受信 tunnel 前提下开启**；
若 8787 可被公网或不可信代理直达，不得开启。未开启时所有请求会共享 `127.0.0.1` 限流桶。

## 安装后检查（操作员在目标机执行）

```bash
sudo install -m 0644 nginx-tunnel.conf /etc/nginx/conf.d/lsc-support-tunnel.conf
sudo nginx -t                      # 必须 syntax is ok / test is successful
sudo ss -ltn 'sport = :18787'      # 只应看到 127.0.0.1:18787，不能是 0.0.0.0 或 *
# 按现有 nginx 方式重载后（本样例本身不改配置、不执行 reload）：
H='Host: api.lawrence7y.top'
curl -sS -o /dev/null -w 'version %{http_code}\n' -H "$H" \
  'http://127.0.0.1:18787/api/v1/version?channel=standalone&current=0.0.0'   # 期望 200
curl -sS -o /dev/null -w 'feedback-post %{http_code}\n' -H "$H" \
  -H 'Content-Type: application/json' -X POST --data '{}' \
  'http://127.0.0.1:18787/api/v1/feedback'                                    # 期望 422，不落库
curl --path-as-is -sS -o /dev/null -w 'status %{http_code}\n' -H "$H" \
  'http://127.0.0.1:18787/api/v1/feedback/00000000000000000000000000000000'   # 后端 404 not_found
for p in /admin /api/v1/admin/feedback /docs /openapi.json /healthz \
         '/api/v1/feedback/..%2fadmin' '/api/v1/version%2f..%2fadmin'; do
  curl --path-as-is -sS -o /dev/null -w "$p %{http_code}\n" -H "$H" "http://127.0.0.1:18787$p"
done                                                                         # 全部期望 404（nginx）
curl -sS -o /dev/null -w 'bad-method %{http_code}\n' -H "$H" -X POST \
  'http://127.0.0.1:18787/api/v1/version'                                     # 期望 405
```

Host 不符时 nginx 返回 444（curl 表现为空响应/退出码 52），属预期。
以上检查仅在本机回环进行；域名实名/DNS/隧道与公网验收由协调者另行执行。
