# LSC 优化 · 本轮执行报告（2026-10-19）

> 依据：《LSC_优化计划与清单.md》+《LSC_Agent执行手册.md》
> 基准提交：`dbeb707`（计划书写作基准）→ 实际执行基线：`978a0370`（`sync/local-vs-github-20261018`，比计划书晚 12 个提交）
> 工作区：`D:\Project\直播切片多人`　|　**未执行任何 `git commit` / `git add`**，全部改动留在工作区待负责人审阅

---

## 0. 一句话结论

本轮把计划书 **阶段 0 全部 + 阶段 1 全部 + 阶段 2 的编码器/预设两条 + 阶段 3 的 BUG-10/SEC-04/SEC-05 + 阶段 5 的 ENG-06/ENG-07** 落地，
并修掉 **2 个计划书没写、但比计划书条目更严重的真实缺陷**（settings.json.bak 恢复路径从未生效；SSRF 修复会误杀所有代理用户）。
最终门禁：**pytest 2415 passed / vitest 582 passed / tsc×2 exit 0 / ruff 全仓通过 / mypy 105 文件 0 error / npm ci --dry-run exit 0**。

**同时发现：计划书有 7 处前提与实际代码不符**（见 §6），其中 3 处会直接误导执行（"npm ci 失败"、"本机无 N 卡"、"编码器映射两份"）。

---

## 1. 最终门禁（全部本机实测，改动全部落地后）

| 门禁 | 结果 | 备注 |
|---|---|---|
| `pytest -q`（全量） | **2,424 passed, 0 failed**，120.52s | 基线是 2,272 passed / 1 failed |
| `npx vitest run` | **51 files / 637 tests passed**，exit 0 | 基线 44 files / 557 tests |
| `npx tsc --noEmit` | **exit 0** | |
| `npx tsc --noEmit -p tsconfig.electron.json` | **exit 0** | CI 新增的门禁 |
| `ruff check . --no-cache` | **All checks passed!** | CI 改为阻塞式全仓 |
| `mypy --show-error-codes` | **Success, 102 source files**，exit 0（减少 3 个 = S-05 移出的调试脚本） | CI 由「静默放行」改为阻塞 |
| `npm ci --dry-run` | **exit 0** | |
| `npm audit --omit=dev` | **2 moderate**（react-router / react-router-dom），0 high / 0 critical | 计划书基线是 30 个漏洞（含 5 critical） |

> 测量陷阱与偶发项已写入 [docs/baseline.md](docs/baseline.md) §3.1：① 全量 pytest **不要**设 `PYTHONIOENCODING=utf-8`
> （会让 3 个 subprocess 用例误红）；② vitest 有既有 teardown 时序脆弱点（`websocket.ts` 重连定时器），本轮未改该文件。

---

## 2. 完成的条目

### 阶段 0 · 安全网

| PR | 条目 | 结果 |
|---|---|---|
| PR-0.1 | ENG-01 / D-11 | 删除 `pnpm-lock.yaml`(207 KB) + `pnpm-workspace.yaml`，统一 npm；`npm ci --dry-run` exit 0；**在 %TEMP% 副本里真跑 `npm ci`（615 包）+ tsc exit 0** |
| PR-0.2 | ENG-05 / BUG-17 | CI：ruff 全仓阻塞、mypy 阻塞、新增 frontend-tests job、覆盖率口径扩到 python-backend、Python 3.13 独立 experimental job（不卡 release）；**BUG-17 五条在真 Linux(WSL2/3.14.4) 上修复前 5 failed → 修复后 41 passed** |
| PR-0.3 | BUG-10 前置 | `tools/e2e/`（测试流/偏移测量/CPU 采样 + README）入仓，32 组输入与原版逐字节等价 |
| PR-0.4 | — | `docs/baseline.md`（全部数字本机实测，未测项显式标注） |

### 阶段 1 · P0 修复

| PR | 条目 | 结果 |
|---|---|---|
| PR-1.1 | **BUG-02** | `_write_all` 收口 `characters_written`（部分写入）+ `flush()` EAGAIN 重试；新增 8 条用例；**修复前 6 failed / 修复后 8 passed**，真实非阻塞管道复现"数据重复 262144→331776/811008" |
| PR-1.2 | **BUG-03 + UI-04** | `clip_ready` False→True 时广播 `timeline_updated`（幂等注册、仅真变化、payload 与 `timeline_ready` 同构）；前端删除本地旧值预检、按后端 `CLIP_NOT_READY` 给可操作提示 + 一键对齐入口 |
| PR-1.3 | **BUG-01 + S-01 + ENG-03/04 + UI-19** | 删 torch/faster-whisper/open-clip-torch（门禁+依赖+打包脚本+文案）；门禁改「版本+核心+FFmpeg」；**跳过后降级启动**（preload+1 行 IPC）；pip 镜像默认官方源、尊重 `pip.conf`；`requires-python >=3.10,<3.13`；失败分类（网络/版本/磁盘/权限） |
| PR-1.4 | **BUG-11** | 已在上游提交修复，本轮补 6 条关闭链测试并复核（`call_soon_threadsafe` + try/finally 保 `_main_stop.set()`） |

### 阶段 2 · 编码器与导出

| PR | 条目 | 结果 |
|---|---|---|
| PR-2.1a | **BUG-04/05 + S-07（导出侧）** | 新建 `lsc/utils/encoder_caps.py`（`-encoders` 解析 + 试编码 + 进程级缓存 + `resolve_encoder`）；删除导出侧本地 `codec_map`；`config.py`/`models.py` 默认 `auto`、新增 `resolved_codec()`/`codec_reason` |
| PR-2.1b | **S-06/MNT-04 部分** | 删除 `room_handler.py` 里**零调用**的死副本 `_get_export_preset`/`_build_export_profile`/`_parse_fps`（附全仓 rg 删除证据） |
| PR-2.4 | **EXP-01** | 预设 codec 统一 `auto`（original 保持 copy）；B站横屏 `resolution_mode='max'` **不再把 720p 放大到 1080p**；高品质存档 fps 60→原画（实测 30fps 源 nb_frames 60→120 是重复帧）；small_file HEVC 优先 / **H.264 兜底**（非 libx265）；前端 `exportPresets.ts` 对齐并删除第四份事实源 |

### 阶段 3 · 安全

| 条目 | 结果 |
|---|---|
| **BUG-10 SSRF** | `validate_public_url` 域名做 `getaddrinfo` 逐条校验（所有 A/AAAA 必须公网）、重定向逐跳校验、`LSC_DEV_ALLOW_PRIVATE_URLS` 仅非打包生效、**`LSC_PACKAGED=1` 时开关失效**；32 条用例（离线 monkeypatch，不依赖外网） |
| **SEC-04** | `ws_auth.is_origin_allowed` 前提写入 docstring + `CLAUDE.md` §2.2（Origin 不是安全边界，主防线是 token）；**逻辑未改** |
| **SEC-05** | `_isSafePath` 黑名单 → 白名单：新增 `electron/safePath.ts` 纯函数（`path.resolve`+`path.relative` 前缀校验）；**修复前后 20 例对照，10 例"旧放行、新拒绝"**（`.js/.wsf/.psm1/.cpl/.jar/.url`、`<out>-evil/x.mp4`、`../` 穿越、`userData` 越界）；14 条 vitest 真跑 |

### 阶段 5 · 精简与工程

| 条目 | 结果 |
|---|---|
| **ENG-06** | 打包排除 `scripts/valorant_vision/**`(108 文件/18.71 MB)、Figma 脚本、3 个调试脚本；**真机 `electron-builder --dir` 验证**：排除项全 ABSENT、运行时硬依赖 `scripts/douyin_record.py` PRESENT |
| **ENG-07** | `CLAUDE.md` 11 处与代码不一致的默认值/行号修正（`shared_ingest_enabled` True、`resolution` 原画、`bitrate` int、`export_max_concurrent` 位置、`run_hidden` 不占名额等），每条附代码事实行号 |

---

## 2.5 本轮新增范围（第二轮）

在 §2 的基础上追加完成：

| 条目 | 结果 |
|---|---|
| **S-03/S-04/S-05** | 移出 `scripts/platform_acceptance.py` + 3 个 python-backend 调试脚本到 `tools/`；删 pyproject/package.json 里**永不匹配**的死规则；`vulture_whitelist.py` 并注明原因（`exc_info` 是 `__exit__` 协议签名，属误报） |
| **S-20** | `CLAUDE.md` **128,229 B → 20,280 B**（−84%），4 篇历史事故迁入 `docs/incidents/`，主文档只留索引行 + 守卫测试名；16 条跨语言契约逐条核对未丢 |
| **REC-01** | 批量停止：**594ms → 203ms**（6 房 × 注入 100ms）；服务端 6 条单路消息 → 1 条 `stop_recordings`，端到端 **3.0x** |
| **ENG-08** | 启动期 WS 回退告警 6 行 → 1 行（其余降 debug）；证伪旧实现：地址第 3 次轮询才就绪时，旧代码**只问 1 次**就回退到默认地址 |
| **UI-06/07/15/16** | 时长 0.01s 精度（`formatDuration`）、中央时钟「已录」标签、15 个图标按钮补 aria-label + 修 `<html lang>` 永停 en 的真实缺陷、最小窗口 1280×720 且取消 `setAspectRatio` |

## 2.6 ⚠️ 本轮发生的一次数据事故（必须记录）

**事件**：一名成员用 `read`（默认 limit 2000 行）读取 2,186 行的 `lsc-electron/electron/main.ts`，
拿到**截断内容**后为构造"修复前失败"证据把它 **write 回原文件**，导致该文件降为 1,442 行残片，
**其他成员在 main.ts 上的未提交改动一度丢失**。

**恢复过程（Lead 执行）**：
1. 先备份残片；定位截断点 = 残片最后一行是 HEAD 第 1337 行的**半行**；
2. 拼接：残片前 1,441 行（**保留 SEC-05 的 `evaluateOpenPath` 等改动**）+ HEAD 第 1338 行至末尾；
3. 手工补回丢失尾段里的三块：两处 `_evaluateOpenPathFor*` handler 调用、
   `skip-dependency-install` handler + `startBackendInDegradedMode()`、`declaredComplete` 门禁拆分；
4. 验收：`tsc -p tsconfig.electron.json` exit 0，`test_dependency_manager_supply_chain.py` **38 passed**。

**教训（写进流程）**：
- `read` 的默认 limit 会**静默截断**；对 >2,000 行的文件必须先看 `totalLines` 再决定 limit，
  **绝不允许把 read 结果直接 write 回去**；
- 恢复前必须先 `git diff --numstat` 量化损失、先备份残片，再动手；
- 已验证"消失"的改动要按**契约测试**反推（本例：`test_dependency_manager_supply_chain.py` 的 2 条
  精确断言了 handler 名、函数体内容与顺序，直接给出了恢复清单），而不是凭记忆重写。

## 2.7 S-20 精简踩到的两个"文档守卫"（已修）

`CLAUDE.md` 被两个测试当**数据源**读取，精简时一度打破：

| 守卫 | 要求 | 处置 |
|---|---|---|
| `test_ux_habit_guards.py::test_claude_md_preview_align_capture_is_eight_seconds` | 全文必须含「约 8 秒」，且**不得**含已删除的「3.0 秒 PCM」常量名 | 恢复「约 8 秒」表述；另发现**注释里写那个禁用字面量也会触发**，改为描述性说法 |
| `test_preview_quality_degradation.py::test_claude_select_all_shortcut_is_ctrl_shift_a` | 快捷键表必须写 `Ctrl + Shift + A`（带空格） | 恢复空格写法；**并修正测试对章节号的硬编码**（原 `split("## 12.")` —— S-20 重排章节后失效），改为按标题定位，**断言一字未改** |

> 结论：把文档当测试数据源时，**测试应锚定语义而非章节编号**；同时"说明性注释"里不能复现被禁的字面量。

---

## 3. 计划书之外修掉的 2 个真实缺陷（**优先级高于计划书里多条 P1**）

### NEW-02 · `settings.json` 的 `.bak` 恢复路径从未生效（🟠 P1，静默丢用户设置）

- **位置**：`python-backend/handlers/room_handler.py:4292`
- **缺陷**：`SETTINGS_FILE` 是 **str**（`os.path.join`），却调用 pathlib 的 `.with_suffix()`/`.suffix` ⇒ 必然 `AttributeError`；
  异常被下层 `except Exception` 吞掉 ⇒ 日志永远显示"settings.json.bak 也不可用，使用默认值"。
- **后果**：**settings.json 损坏时 .bak 恢复从未成功，用户设置被静默丢弃并回落默认值** —— 正是 `load_settings` 上方注释所声明防护的反面。
- **怎么发现的**：ci-tests 为落地"mypy 阻塞"跑 `mypy --show-error-codes`，报 `"str" has no attribute "with_suffix"`；本可加豁免了事，选择查根因。
- **修复**：改为 `SETTINGS_FILE + '.bak'`；`_settings_cache_mtime` 放宽为 `float | None`（`None` 是有意哨兵）；新增 `tests/test_settings_bak_recovery.py` 2 条（修复前必失败）。

### NEW-03 · SSRF 修复会误杀所有使用代理 fake-ip 的用户（🔴 P0 级回归）

- **背景**：BUG-10 要求"域名解析后校验所有地址"。实现完成后 Lead 独立复现发现：本机 DNS 是**代理 fake-ip 模式**
  （Clash/Surge 默认 `fake-ip-range: 198.18.0.0/15`），**所有域名都解析到 `198.18.x.x`**，而 Python 把该段归为 `is_private`。
- **实测**：`http://example.com/x`、`https://live.bilibili.com/123` **全部 REJECT**，提示"禁止访问本地、内网…"。
- **后果**：按原样发布 ⇒ **大量国内代理用户所有平台链接都加不进来**，且提示完全误导（用户会以为自己的链接有问题）。
- **为什么放行该段是安全的**（已写入代码注释）：SSRF 的威胁模型是"让本应用访问本机/内网"。198.18.0.0/15 既非回环也非内网：
  无代理时操作系统对该段无路由、连接直接失败；有代理时流量被转发到公网。放行它**不越过原有边界**。
- **修复**：`_PROXY_FAKE_IP_NET = 198.18.0.0/15` 显式例外 + 一次性 WARNING；**其余私网（10/8、172.16/12、192.168/16、127/8、
  169.254/16、::1、fc00::/7、fe80::/10）仍然一律拒绝**；混合解析（一个 fake-ip + 一个 10.x）仍**拒绝**。
- **同时**把"靠中文字符串匹配控制流"的脆弱耦合改成结构化 `kind` 分支（`ok/private/dns_error/bad_address`），
  避免"改一个字导致开发放行开关静默失效"。
- **独立验收**（Lead 亲自跑）：`example.com`/`live.bilibili.com` → `(True,'')`；`127.0.0.1`/`10.1.2.3`/`169.254.169.254` → `(False,...)`；
  混合地址 → `(False,...)`；`LSC_PACKAGED=1` 时开关失效。

---

## 4. 过程中发现并归档的其他缺陷（未在本轮修）

| 编号 | 内容 | 证据 | 建议 |
|---|---|---|---|
| NEW-01 | 测试期望过期：`test_output_dir_whitelist` 允许 `D:\`（盘符根），但 2026-09-22 的守卫明确禁止盘符根/UNC 根 | git blame：用例 `284151a4f(2026-07-29)` vs 守卫 `6529bd49d(2026-09-22)` | 已修（用例改为拒绝 + 新增拒绝用例） |
| NEW-04 | `radon cc` 默认**不展开嵌套函数** ⇒ `_continuous_analysis_loop()`（`register_room_handlers` 内部函数）真实 CC **521**，直接跑只看到 CC 3。计划书 §9「最大 CC < 50」按默认口径会**假通过** | `cc_visit_ast` 逐节点 | 若加 CI 复杂度门禁，必须用能展开嵌套的口径 |
| NEW-05 | `build_cuda_vf` 在 fps + resolution 同时存在时拼出 `hwdownload,format=nv12,fps=30,scale_cuda=...`（CPU 帧喂 scale_cuda），实测 rc=-22 | 本机实测 | 影响"NVENC 机器 + 60fps 源 + 需缩放"，当前静默走 CPU 回退（慢但成）；建议单独立项 |
| NEW-06 | 交叉维度源（如 2560x720）现状是**拉伸不是补边**（存量限制，非本轮引入） | clip.py `_optimize_profile_filters` | 与"不做补边"的取舍一并记录 |
| NEW-07 | vitest 偶发 unhandled error：`websocket.ts` 重连定时器在 teardown 后触发 `WebSocket.OPEN` | 全量首跑 exit 1，单跑/重跑 exit 0 | 既有测试基建时序脆弱点；建议 `afterEach` 清理 reconnectTimer 或改用 fake timers |
| NEW-08 | `lsc-electron/release/win-unpacked/`（2026-09-16 旧构建残留）里有开发机的 `settings.json` 与 `recording_history.json` | 对比新旧产物 | 若被直接压缩分发会带出开发机设置；建议发布脚本先清空输出目录 |

---

## 5. 关键设计决策与取舍（负责人需要知道的）

1. **`all_ok`（门禁）与 `deps_complete`（是否装齐）必须分开**：合并任一边都会引入真实缺陷 ——
   取门禁语义 ⇒ 新机器跳过安装界面、可选 OCR/AI 依赖永远装不上；取装齐语义 ⇒ 少一个可选包就把整个应用拦死（**这正是 BUG-01 本身**）。
2. **DTO 不许在构造期探测**：`ExportProfile.__post_init__` 里探测会与 `LscConfig`（字段含 `ExportProfile`）在
   `load_config()` 的不可重入锁上**自锁**，现象是**永久挂起而非报错**（抓法：`--timeout=15 --timeout-method=thread`）。
   结论：DTO 不探测，只在使用点 `resolved_codec()` 解析；显式 id 永不被改写。
3. **试编码预算 2.0s（不是计划书说的 0.2s）**：本机一次**成功**的 `h264_nvenc` 试编码实测 0.31s（进程启动+CUDA 初始化），
   0.2s 会把可用硬件判成不可用 ⇒ 整机静默回落 CPU。另：试编码分辨率不能低于 320x240（64x64 会被 NVENC 以
   "Frame Dimension less than the minimum supported value" 拒绝）。
4. **"B站横屏不放大"用简法**：只在 `_optimize_profile_filters` 加"源两维 ≤ 目标 ⇒ 移除 scale"，**不实现补边**
   （避免 CUDA 链 hwdownload/pad/hwupload 往返 + CPU/GPU 输出尺寸不一致）。代价：4:3 源保持原生尺寸。
5. **SEC-05 通道分级**：`open-path` 只允许输出目录；`show-item-in-folder` 额外允许**剪映草稿目录**
   （否则工作台"打开草稿目录"按钮会静默失效；该通道只开资源管理器、不执行程序）。
6. **前端不做编码器探测**：`resolveExportCodec`（第 4 份事实源）已删；真正的"实际将使用：libx264"展示属 UI-05，本轮未做。

---

## 6. 计划书前提纠错（7 处，均附实测证据）

| # | 计划书原文 | 实际 | 影响 |
|---|---|---|---|
| 1 | 「`npm ci` 失败，`package-lock.json` 与 `package.json` 不同步」 | 在 `978a0370` **不可复现**（`up to date`、哈希未变、`npm ci --dry-run` 动手前已 exit 0），最后动锁文件的 `0e06c345` 已修 | ENG-01 实际只剩"删双锁" |
| 2 | 「本机无 N 卡，正好是回落场景的天然测试场」 | 本机是 **RTX 3060 Laptop**（`nvidia-smi -L`）+ AMD 核显，`h264_amf` 也可用，只有 `h264_qsv` 不可用 | 验收改成"请求即所得 + 回落路径"双向证明 |
| 3 | 「编码器映射两份」 | **三份后端 + 一份前端事实源**：export_handlers（活）/ room_handler（死副本，已删）/ orchestrator:2763（录制侧）/ exportPresets.ts（已删） | S-07 口径应改为"三份" |
| 4 | 「`python-backend/` 下 5 个调试脚本」 | **只有 3 个**；`run_and_export.py`/`run_full_export.py` 只在 `scripts/`，且早已被排除 | 未加两条永不匹配的死规则 |
| 5 | 「`.bat/.ps1/.exe/.lnk` 旧黑名单会放行」 | 这四种旧黑名单**都有**，实测两边都拒绝；真实缺口是**未列出的扩展名一律放行** + **根覆盖到输出目录父目录** | SEC-05 缺陷面被重新定性 |
| 6 | 「`test_audio_aligner` 有 2 条并发不稳定用例」 | 在 HEAD 与全部 6 个历史提交中**都不存在**；被删的 8 条属已删除的"录制文件提取音频"路径 | BUG-17 该项无需修 |
| 7 | 「`radon` 最大圈复杂度 517」 | 真实 **521**，且默认 `radon cc` 会**假通过**（嵌套函数不展开） | 见 NEW-04 |

---

## 7. 未完成 / 需要负责人拍板

### 7.1 必须确认的决策（计划书 §2，本轮未触碰）

| ID | 决策 | 推荐 | 阻塞了什么 |
|---|---|---|---|
| **D-01** | Valorant AI 分析去留 | A：保留但按需加载、不进启动门禁 | S-11、S-12、MNT-02（本轮已先把 AI 包移出启动门禁，方向一致） |
| **D-02** | 平台分级 | 抖音/B站/虎牙/斗鱼/直链正式，快手/小红书/微博/通用页面实验性 | S-13 |
| **D-03** | legacy vs V2 管线 | 先 E2E 对比，选一条删另一条 | S-09（L 级，需实测数据） |
| **D-07** | 许可证 | 按 README 补 GPL-2.0 | REPO-01 |
| **D-08** | 数据集/训练脚本迁出后是否改写 git 历史 | 先只从 HEAD 迁出 | S-12、REPO-04 |
| **D-09** | 浏览器 Cookie 自动读取 | 改为显式"从浏览器导入" | SEC-01、SEC-02 |

> 已按推荐值执行、未阻塞的：D-04（只留共享拉流，待 BUG-02 在 Linux 验证后）、D-05（`<3.13` 已落地）、
> D-06（Electron 升级未做）、D-10（只修参数、未精简预设）、D-11（已统一 npm）。

### 7.2 本轮明确未做的条目

| 阶段 | 条目 | 为什么 |
|---|---|---|
| 3 | **SEC-01/SEC-02**（Cookie 加密 + 显式浏览器导入） | 需 D-09 确认；且涉及用户数据迁移，按计划书 §0.3 必须先请示 |
| 3 | **SEC-03**（Electron 30 升级） | 需 D-06；大版本升级要完整 E2E + 打包安装验证，本轮无该窗口 |
| 4 | **UI-01…UI-20 全部** | 计划书要求"改动前后同场景截图对比"；本轮无 GUI 真机运行环境（无桌面会话），做 UI 改动无法给出该证据 |
| 2 | **PR-2.2（S-06 导出路径合一）、PR-2.3（BUG-06 录制默认直拷 + UI-05/S-14）** | 依赖 UI-05 与录制侧改动，与 UI 阶段绑定 |
| 5 | S-02/S-03/S-04/S-05/S-08…S-21 大部分 | 阶段 5 只做了 ENG-06/ENG-07；其余待决策或待前序完成 |
| 6 | **BUG-07（预览直通）、BUG-08（PTS 锚定）、BUG-14（对齐持续锁定）** | 均为 L 级，且 BUG-07/08 必须有 Linux 30 分钟 E2E 与真机测量才有意义 |
| 6 | REC-01、ENG-08、S-17/S-18/S-10 | 阶段 6 未启动 |
| 7 | MNT-01/02/03/05 | 阶段 7 持续项，未启动 |

### 7.3 需要真机 E2E 才能闭合的验收（本轮无桌面会话，**未做，不冒充**）

计划书 §9 的这几条**必须**在真机跑，本轮只准备了工具与前置：
- POSIX 预览稳定性 ≥30 分钟（BUG-02 的最终验收）—— 单测已闭环，但 Linux 真机 30 分钟未跑；
- 先对齐后录制再切片（BUG-03 E2E）—— 单测与前端行为用例已闭环；
- 同组切片残余偏移 ≤100 ms（BUG-08）—— 需 `tools/e2e/measure_clip_offset.py`；
- 对齐误差、2 路预览 CPU、录制 CPU（BUG-07/08 的前置测量）—— 需 `tools/e2e/sample_cpu.py`；
- 干净环境首次启动到可用（S-02/BUG-13）—— 需干净虚拟机 + 断网安装。

---

## 8. 交付物清单

**新增（13 个文件）**
- `docs/baseline.md`（314+ 行，全部本机实测）
- `tools/e2e/{make_test_streams.py, measure_clip_offset.py, sample_cpu.py, README.md}`
- `lsc/utils/encoder_caps.py`（编码器能力探测 + 唯一 codec 映射）
- `lsc-electron/electron/safePath.ts` + `lsc-electron/src/utils/safePath.test.ts`
- `lsc-electron/src/pages/SplashScreen/degradedMode.ts` + `.test.ts`
- `tests/{test_encoder_caps, test_export_preset_params, test_export_presets_parity, test_safe_path_whitelist, test_settings_bak_recovery, test_shared_ingest_posix_partial_write}.py`

**修改（42 个文件，+2,478 / −6,729 行）**
- 主要：`shared_ingest.py`、`timeline_service.py`、`timeline_handlers.py`、`config.py`、`clip.py`、`url_policy.py`、
  `dependency_manager.py`、`export_handlers.py`、`room_handler.py`、`ws_auth.py`、`main.ts`、`Workbench/index.tsx`、
  `SplashScreen/index.tsx`、`exportPresets.ts`、`ci.yml`、`core-guard.yml`、`package.json`、`pyproject.toml`、`CLAUDE.md`
- 删除：`lsc-electron/pnpm-lock.yaml`（6,330 行）、`pnpm-workspace.yaml`

**所有改动均未 commit**，留待负责人审阅后按 PR 拆分（每个条目对应一个 PR，见 §2 表格）。

---

## 9. 建议的下一步顺序

1. **先审 NEW-02 / NEW-03**（这两个不在计划书里，但一个是静默丢用户设置、一个是发布即误杀代理用户）；
2. 按 §2 的 PR 表拆分提交，**PR-0.x → PR-1.x → PR-2.x → PR-3.x → PR-5.x**（本轮已按此依赖顺序做）；
3. 在真机跑 §7.3 的 E2E，把数字回填 `docs/baseline.md`；
4. 回答 §7.1 的 6 个决策，才能启动阶段 3 剩余（SEC-01/02/03）与阶段 6（BUG-07/08/14）。
