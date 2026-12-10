# LSC 功能验证报告

- 日期：2026-12-10
- 环境：Windows 10.0.26300 / 16 核 / 15.2 GB / NVIDIA（h264_nvenc 可用）/ Python 3.12.10 / FFmpeg 8.1.1
- 被验证版本：工作树 HEAD（含本次全部修复）

## 1. 结论

| 层面 | 结果 |
| :--- | :--- |
| Python 单测（全仓） | **2541 passed / 0 failed** |
| 前端单测（vitest） | **644 passed / 52 files** |
| 类型检查（渲染层 + Electron 主进程） | 0 error |
| ruff / mypy（CI 阻塞项） | 通过 / 104 文件无错 |
| 后端功能端到端（自建本地测试流） | **71 项检查全部通过**（含录制→对齐→切片→导出） |
| 安装包（自包含 + 静默安装 + 剥净环境运行） | 通过（安装 172 s，无联网依赖） |
| **真实抖音直播间** | 解析 / 连接 / 录制 **通过**：44.5 s、105.7 MB、h264 1920×1080 + AAC，抽帧解码正常 |
| 真实抖音**分享短链** | 路由缺陷已修；但短链跳到抖音分享落地页 `webcast.amemv.com` 后仍无法定位直播间 —— **未完全解决**，见 §5 |

## 2. 端到端功能检查（71 项，全部 PASS）

脚本：`tools/e2e/run_functional_check.py`（可重复执行，退出码 0/1）。

### 阶段 A：核心链路（本地 2 路 HLS，内容偏移 3.4 s）
- SSRF 拦截云元数据地址；本地测试流 URL 校验（开发放行开关）通过
- 添加 2 房间 → `connect_room` 受理 → 解析出 `stream_url` → 收到 `room_connect_finished`；重复 URL 被拒
- MSE 预览：`init=4`、`segment=36`（共享进样 preview-only）
- 2 路录制：文件落盘并持续增长（45 s）
**音频对齐：测得偏移 3.400 s（喂入 3.4 s，误差 < 0.001 s）**，归一化后最慢房 = 0
- 时间轴创建、`clip_ready=True`
- `create_clip_snapshot` 生成 2 条切片 → 导出 → `clip_completed` 2/2
- 导出切片时长 8.00 s ×2；录制产物签名校验通过；批量停止生效

> 说明：该阶段的对齐用**合成瞬态音频**（唯一峰值）而不是测试流音频 ——
> `make_test_streams.py` 的音频是平稳粉噪声 + 1.7 s 周期包络，延迟后仍与自身相关，
> 用它测偏移会把 2.0 s 测成 0.326 s（= 2.0 − 1.7）。这是**测量素材局限**，不是产品缺陷。

### 阶段 B：消息面冒烟与错误路径（23 项）
只读类消息全部有结构化响应；`start_recording / stop_recording / enable_preview / remove_room / delete_clip`
对无效 id 均返回错误而非崩溃；设置保存与往返一致；平台自检返回结构化结果。

### 阶段 C：其余功能面（19 项）
预览画质/静音/播放暂停/seek/背压、`set_preview_clock`（录制中 live 预览，accepted）、
场景分析（受理、结果可查、可取消）、持续分析（能力闸如实拒绝非赛事房）、
剪映草稿（结构化拒绝：多房需先对齐）、`cancel_export`、单路/批量录制与停止、
录制停止后时间轴按契约失效、后端无回看会话字段（方案 A 契约）。

## 3. 真实抖音直播间验证

| 项目 | 结果 |
| :--- | :--- |
| `validate_room_url`（直链） | `platform=douyin`、主播「月子（无畏契约解说）」、标题「TEvsLEV，BO5」、`is_live=true`，~1 s |
| `connect_room` → 拉流 | `platform=READY resolver=READY ingest=RUNNING`，1 s 内建立上游 |
| 解析出的流地址 | `http://pull-q3.douyincdn.com/thirdgame/stream-****_or4.flv`（真实 CDN，FLV） |
| 录制 42 s | **成功**：105.71 MB，`ftyp` 有效 |
| 产物校验（ffprobe） | h264 1920×1080 + aac，44.53 s，19.9 Mbps，~60 fps；`-ss 10` 抽帧解码成功 |

产物已复制到下载目录：`2026-12-10_18-18-10_至_2026-12-10_18-18-52.mp4`

## 4. 本轮发现并修复的真实缺陷

### 4.1 抖音分享短链被通用适配器接管（已修）
- **现象**：`v.douyin.com/xxxx` 与 `live.douyin.com/房间号` 指向同一场直播，前者自检 `passed=false`，探测报 `CDN_FORBIDDEN / 403`。
- **根因**：`DouyinAdapter._LIVE_HOSTS` 只有 `live.douyin.com`，`_URL_ROUTER` 也没有 `v.douyin.com` ⇒ 短链落到 `GenericPage`，探测不带抖音 `Referer`/`UA` ⇒ CDN 403。
- **修复**：`url_policy.resolve_redirect_target()`（逐跳 SSRF 校验的安全重定向解析）+ `DouyinAdapter` 接管 `v.douyin.com / *.iesdouyin.com` 并在 `_parse` 前解析短链 + 路由表补三条 host。
- **验证**：`tests/test_douyin_short_link.py` 5 条用例；真实直链解析/录制均通过。

### 4.2 打包目录映射缺失（已修，前序）
`scripts/` 从全量打包改为显式白名单（只含抖音运行时依赖 `douyin_record.py`），守卫测试会扫描代码里所有 `scripts/<name>.py` 引用。

## 5. 仍未解决 / 未覆盖（如实说明）

1. **抖音短链只解决了一半**：短链会 302 到 `webcast.amemv.com/douyin/webcast/reflow/<id>?u_code=…`，这是分享落地页，不是直播间地址。要真正拿到房间号需解析该落地页（或调用 `u_code` 相关接口）。目前该短链仍报「直播间未开播」。**绕过**：贴 `live.douyin.com/房间号` 直链。
2. **平台自检（V2 acceptance）与旧解析路径不一致**：同一房间，`validate_room_url` 1 s 成功，而 `run_platform_self_check` 22 s 超时且 `credential_status=NOT_CONFIGURED`（自检路径没带上已配置的抖音 Cookie）。录制走旧路径所以不受影响，但「一键自检」对抖音会给出错误结论 —— 建议后续统一两条路径的凭据解析。
3. **未覆盖**：B站/虎牙/斗鱼/快手/小红书/微博的**真实直播间**（无可用链接；仅验证了离线/异常分类正确性，9/9 无崩溃）；Electron 渲染层的鼠标键盘交互（由 644 条 vitest + tsc 覆盖）；Valorant AI 真模型精度（需 GPU 与比赛素材）；无 DirectML 的机器。
4. **沙箱限制**：本次验证中 FFmpeg 子进程无法写入 `C:\Users\Administrator\Downloads`，故先录到仓库内再复制。产品侧无此限制；若在我的环境复现测试，请把 `output_dir` 指到仓库内。

## 6. 复跑方式

```powershell
python tools/e2e/run_functional_check.py     # 后端功能端到端（约 5 分钟）
python -m pytest -q                          # 全仓单测
python -m ruff check . && python -m mypy --show-error-codes
cd lsc-electron
npx tsc --noEmit
npx tsc --noEmit --project tsconfig.electron.json
npx vitest run
```

## 7. 补充修复（本轮新增）

### 7.1 自检路径的凭据状态与超时（已修）
- **现象**：同一抖音房间，`validate_room_url` 1 秒成功，`run_platform_self_check` 22 秒超时且报
  `credential_status=NOT_CONFIGURED` —— Cookie 明明是 AVAILABLE。
- **根因 1（报告口径）**：resolve 在 deadline 早退分支构造 `ResolveResult` 时没有填
  `credential_status`，acceptance 报告回落到默认值 `NOT_CONFIGURED`，把「网络超时」
  谎报成「未配 Cookie」。
- **根因 2（预算过紧）**：`AcceptanceOptions.resolve_timeout_sec` 默认 20 s，而实测抖音单次解析
  **偶发尖峰 22 s**（同一房间，紧邻的两次调用分别 1.0 s / 22.2 s）⇒ 一次抖动就误判失败。
- **修复**：早退分支如实填 `credential_status`（并保留识别到的 platform）；
  `resolve_timeout_sec` 20 → 35 s（外层 `_SELF_CHECK_TIMEOUT_SEC=90 s` 仍是总兜底）。
- **验证**：真实房间重跑自检 → 直链 1.1 s、短链 1.5 s，**均 `passed=True`、`cred=AVAILABLE`、6 个候选**。
  守卫：`tests/test_selfcheck_credential_status.py`（3 条）。

### 7.2 抖音分享短链彻底打通（已修）
- **原状**：短链 302 到 `webcast.amemv.com/douyin/webcast/reflow/<share_id>`（分享落地页），
  只跟随重定向拿到的是落地页 ⇒ 报「直播间未开播」。
- **实测发现**：落地页 HTML 里带 `webRid`（真实直播间号，样本：`\"webRid\":\"59475730286\"`），
  同时还能拿到标题与主播名。
- **修复**：`DouyinAdapter._resolve_short_link` 在落到分享页时抓 HTML 提取 `webRid`
  （兼容多重转义，并有 `live.douyin.com/<数字>` 兜底），拼回 `live.douyin.com/<webRid>`。
- **验证（真实短链全链路）**：`v.douyin.com/XGRtmKj1LXA` → 解析出「月子（无畏契约解说）」/「TEvsLEV，BO5」
  → 连接 → **录制 42 s / 109.44 MB / ftyp 有效**。产物已放入本目录：`短链录制_*.mp4`。
  守卫：`tests/test_douyin_short_link.py`（9 条）。

### 7.3 当前门禁
`pytest` **2548 passed**；`ruff check .` 全通过；`mypy` 104 文件无错。
