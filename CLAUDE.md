# CLAUDE.md — 项目权威参考

> LSC (Live Stream Clipper) 多直播间录制切片系统。修改代码前必读对应章节。
> 历史事故详情已迁至 `docs/incidents/`，主文档只留索引行 + 守卫测试名。

---

## 0. 本文档怎么用（Agent 先读这 5 条）

1. **这是唯一权威参考**；`AGENTS.md` 为兼容壳，指向本文档。
2. **修改前定位对应章节**：架构→§1、WS 协议→§2、数据模型/settings→§3、平台→§4、录制/预览/导出→§5、前端→§6、时间坐标→§7、资源预算→§8、构建命令→§9、禁止事项→§10、事故索引→§11。
3. **跨语言契约一条不能丢**：WS 消息形状、`_seq` 发号、`content_offset ≥ 0`、`timeline_updated`/`timeline_ready` 同构、`spawn_slot` 四边界、时间坐标三轴换算、DTO 不探测、`all_ok`/`deps_complete` 分离。
4. **settings 合法值表（§3.2）是唯一事实源**，改配置前先查表。
5. **新增 FFmpeg 派生点必须先回答它计入哪个预算**（§8）。

---

## 1. 分层架构与目录职责

### 1.1 三层架构

```
前端层 (Electron Render)  ←React+TS+Vite+Antd+Zustand→
    ↕ WebSocket (localhost:9876)
桥接服务层 (Python Backend)  ←asyncio WS + BroadcastHub FIFO→
    ↕ Orchestrator.call() / BroadcastHub
核心业务层 (lsc 包)  ←录制/导出/对齐/平台解析/分析→
```

**定位**：高效直播录制与快速切片工具，最多 **12 路并发录制** + **4 路并发预览**。明确不做非线性编辑、特效/转场/调色、实时推流。

### 1.2 关键目录

- `python-backend/`：桥接服务。`main.py`（入口）、`server.py`（WS 服务器）、`broadcast_hub.py`（FIFO 广播）、`persistence.py`（持久化）、`handlers/room_handler.py`（主 handler）、`handlers/timeline_handlers.py`（精确切片）。
- `lsc/`：核心包。`analyzer/`（分析管线）、`core/models.py`（DTO）、`core/services/`（录制/导出/MSE/共享进样）、`platforms/`（平台适配器）、`recorder/`（FFmpeg 录制）、`exporter/`（切片导出）、`editor/audio_aligner.py`（音频对齐）、`core/orchestrator.py`（`RoomOrchestrator` 编排线程）。
- `lsc-electron/`：前端桌面。`electron/main.ts`（主进程）、`electron/support*.ts`（支持服务主进程适配：`supportConfig`/`supportLogs`/`supportValidation`/`supportClient`/`supportCredentials`/`supportController`/`supportIpc`）、`src/store/appStore.ts`（Zustand 状态）、`src/services/mediaSourcePlayer.ts`（MSE 播放器）、`src/pages/Workbench/`（工作台）、`src/utils/timelineCoords.ts`（三轴换算）。
- `support-service/`：**独立**的版本信息与反馈后端（FastAPI + SQLite，自带轻量管理台 `/admin`）。独立 venv/依赖/进程/端口（默认 `127.0.0.1:8787`），不被 `python-backend/` 或 `lsc/` 加载，不影响录制。管理密钥只从 `LSC_SUPPORT_ADMIN_KEY` 环境变量读取，缺失/过短/弱口令拒绝启动。详见 `support-service/README.md`。

---

## 2. 跨线程通信与 WS 协议契约

### 2.1 双层桥接

`RoomOrchestrator` 运行在独立编排线程，WS 服务器在工作线程。`Orchestrator.call(fn, *args)` 通过线程安全队列投递，编排线程执行后 `Event.set()` 唤醒。默认超时 10s。

- **超时语义**：超时 = 「结果未知」≠「未执行」，**禁止盲目重试**。
- **广播**：`BroadcastHub`（FIFO，上限 1000，满时按类型驱逐/扩容）。
- **`_seq` 发号契约**（2026-09-18 收口）：`_seq` **只发给关键消息**（不在 `_DROPPABLE_TYPES` 里的），**发号与入队必须在同一把 `_seq_lock` 里完成** ⇒ 队列内顺序 == 序列号顺序。前端 `_seq > last + 1` 缺号告警才有意义。新增广播类型时：可丢弃遥测类必须同时进 `_DROPPABLE_TYPES`。

### 2.2 WS 协议

- 绑定 `localhost`，主端口 `9876`（`main.py`；`server.py` 类默认 `19876`，不一致）。**三个引导入口**：`main.py`（生产）、`server.py __main__`、`start.py`（零测试覆盖）。前端靠后端 stdout 动态连接。
- **端口自动回退**：`19877-19880`。
- **高频优化**：`rooms_updated` 连续合并只广播最新；高频消息日志降级 DEBUG；大字段打印前截断。
- **Origin 与 token 分工**（SEC-04）：`ws_auth.is_origin_allowed()` 放行 `null`/`file://`（打包版 `loadFile()` 需要）。**Origin 不是安全边界，主防线是 token**（`LSC_WS_TOKEN` + `validate_ws_token()`，`LSC_WS_TOKEN_REQUIRED` 默认 1）。

### 2.3 MSE 事件契约

- `broadcast_mse(kind, ...)` 的 `kind` 统一用 `init`/`segment`，**禁止**调用方重复传 `mse_` 前缀。
- `preview_phase` 等事件态须同时镜像到 `uiState` 与 `RoomSession`，`rooms_updated` 整表替换时必须保留。
- 心跳隔离：单房 `tick()`/`watchdog_check()` 缺失或抛错**不得终止**编排线程。

---

## 3. 领域模型与 settings 合法值

### 3.1 核心 DTO（`lsc/core/models.py`）

5 个纯 dataclass（`slots=True`，无复杂方法）：

1. **StreamQuality**：`name: str`, `url: str`
2. **RoomInfo**：`platform`, `room_url`, `stream_url`, `title`, `streamer`, `is_live`, `qualities`, `selected_quality`, `headers`, `error`, `error_code`, `raw`
3. **RecordingSession**：`session_id`, `room_url`, `output_dir`, `output_path`, `status`, `start_time`, `end_time`, `duration_sec`, `file_size_mb`, `encoder`, `crf`, `bitrate`, `last_error`, `reconnect_attempts`, `max_reconnect_attempts`
4. **Clip**：`clip_id`, `title`, `start_sec`, `end_sec`, `source_video`, `output_path`, `thumbnail_path`, `duration_sec`, `file_size_mb`, `score`, `exported`, `error`, `mark_in_wallclock`, `mark_out_wallclock`, `content_offset`
5. **ExportOptions**：`codec`, `crf`, `preset`, `audio_bitrate`, `rate_mode`, `video_bitrate`, `resolution`, `fps`, `vertical_crop`, `generate_thumbnail`

**DTO 不探测**：DTO 只承载数据，不包含业务判断逻辑。

### 3.2 settings.json 合法配置表（唯一事实源）

| 配置键 | 默认值 | 可选范围 / 说明 |
| :--- | :--- | :--- |
| `output_dir` | `~/LSC/output` | Windows 绝对路径或 `~` 家目录。handler 层与 `LscConfig` 已统一；orchestrator 预检回退也已统一。`~/.lsc/cookies` 是 Cookie 存储，不冲突。 |
| `encoder` | `copy` | `copy`/`auto`/`libx264`/`libx265`/`h264_nvenc`/`hevc_nvenc`/`h264_qsv`/`h264_amf`。保留已有编码器首选，运行时按本机能力解析。 |
| `crf` | `23` | `0`-`51`，越低画质越高 |
| `param_mode` | `"CRF 质量"` | `"CRF 质量"` / `"自定义码率"` |
| `bitrate` | `8000` | kps，int（`room_handler.py:4309`）。自定义码率模式下起效 |
| `bitrate_unit` | `"kbps"` | 视频码率单位 |
| `quality` | `"原画"` | `"原画"`/`"高清"`/`"流畅"` |
| `resolution` | `"原画"` | `"1920x1080"` / `"原画"` 不缩放（`room_handler.py:4311`） |
| `framerate` | `"原画"` | `"60"`/`"30"`/`"24"`/`"原画"` |
| `audio_codec` | `"AAC 128k"` | 音频参数 |
| `audio_bitrate` | `"128k"` | `"96k"`/`"128k"`/`"256k"` |
| `preview_quality` | `"高清"` | MSE 预览转码分辨率预设 |
| `timeline_replay_seconds` | `300` | `0` 关闭历史回放但保留短缓存；可选 `120`/`300`/`600` |
| `shared_ingest_enabled` | `True` | 生产实际走共享进样。`config.py:210` 默认 True，启动时 `_apply_shared_ingest_from_settings` 覆盖 `LscConfig`。根目录 `lsc_config.json` 的 `false` 只在无 `settings.json` 时生效。 |
| `shared_ingest_preview_crf` | `23` | 预览软编回退 CRF（0-51）。正常路径由 `_PREVIEW_QUALITY_PRESETS` 按档位给出（原画 20/高清 26/标清 30/流畅 32），本键只在未传值时兜底 |
| `shared_ingest_preview_preset` | `"veryfast"` | 共享进样预览编码预设 |
| `export_max_concurrent` | `2` | 仅 `1` 或 `2`。`export_handlers._export_semaphore` 限流 |
| `ocr_accel` | `"dml"` | `"auto"`/`"dml"`/`"cuda"`/`"cpu"` |

### 3.3 持久化

- `data/rooms.json`：`{"rooms": [...]}`，临时文件 + 原子替换防损坏。
- `settings.json`、`recording_history.json`：项目根目录。
- `all_ok` / `deps_complete` 分离：依赖检测的 `all_ok`（当前状态）与 `deps_complete`（安装流程已完成）是**两个独立字段**，不得合并。

---

## 4. 平台适配层

### 4.1 协议约束（`lsc/platforms/base.py`）

`PlatformAdapter` Protocol：`platform: str`、`display_name: str`、`can_handle(url) -> bool`、`parse(url) -> StreamInfo`。

- **协议成员必须声明为只读 property**（`platform`/`display_name`/`capabilities`）。写成可变属性会让所有 `@property` 适配器不满足协议 → 编译期守卫失效。守卫：`registry._DEFAULT_ADAPTERS: tuple[PlatformAdapter, ...]` 标注 + mypy 豁免表不含 `assignment`。
- **无状态**：实例不得有可变状态，`parse()` 不得修改实例属性。所有上下文用局部变量，填充 `StreamInfo` 返回。

### 4.2 缓存与路由

- TTL 缓存（`_ParseCache`）：成功 30s、失败 10s，单守护线程 60s 清理。
- `_URL_ROUTER` 快速路由：按 host 匹配跳过无关平台，未匹配才全局扫描。

### 4.3 平台列表与错误码

适配器：Direct / Twitch / Kick / Douyin / Bilibili / Huya / Kuaishou / Douyu / Xiaohongshu / Weibo / GenericPage（兜底）。

**Legacy 错误码**：`unsupported_url` / `offline` / `restricted` / `parse_failed`。V2 管线（`config.py: platform_pipeline_v2_enabled`，默认 `False`）用 typed `FailureKind`，对外归一化为上述四类。

---

## 5. 录制 / 预览 / 导出 / 对齐约束

### 5.1 录制

- FFmpeg 参数：`copy` → `-c:v copy -c:a copy`；非 copy → 按编码器族给质量参数（NVENC `-rc vbr -cq {crf}`、QSV `-global_quality`、AMF `-rc cqp -qp_i/-qp_p`、CPU `-crf`）+ `-preset {preset}`。唯一口径在 `ExportProfile.ffmpeg_video_args`，录制回退路径也复用它。
- **录制输出的 `-movflags` 禁止 `empty_moov`**（`capture.py` 的 `DVR_MIRROR_MOVFLAGS`、`shared_ingest.py` 的 `RECORDING_MOVFLAGS`）：`empty_moov` 对 ADTS AAC 会报 `Malformed AAC bitstream` 并让整个 muxer 退出，实测产物只剩 0.1~0.4 s。去掉后由 `autobsf` 按实际编解码器自动插 `aac_adtstoasc`；**禁止**写死 `-bsf:a aac_adtstoasc`（MP3/AC3 源会直接失败）。主输出仍是 `frag_keyframe+faststart`。
- **磁盘满保护**：低频 tick（~12s）检测剩余空间 < 2GB（`_MIN_FREE_BYTES_WHILE_RECORDING`）→ 强制停录。
- **三层验证**（`validate_recording`）：① 路径存在 ② > 0.1MB ③ 格式签名（MP4: offset 4 = `ftyp`；FLV: 前 3B = `FLV`；MKV: 前 4B = EBML `0x1A45DFA3`）。

### 5.2 导出

- 手动、AI 和 `export_clip_by_id` 统一进入 `queue_export()`。控制器把媒体任务交给 `ClipExportService`，由服务跟踪线程、FFmpeg 子进程、取消和完成回调。
- WS 导出并发由 `_export_semaphore` 限制为 1 或 2，取自 `settings.export_max_concurrent`。
- **Semaphore 热更新禁区**：**禁止**读 `_waiters` 或 `_waiters.__len__()`（Python 3.10+ 无等待者时为 None）。用模块级 `_export_semaphore_limit` 比较后替换。
- 竖屏 9:16：letterbox 等比缩放 + 补黑边（不中心裁剪）。
- 错误友好化：`utils/error_messages.py`，23 组正则（含 2 组 `_PRESERVE_RAW_PATTERNS`），中英文覆盖。`is_recoverable_error()` 判断是否值得自动重连。

### 5.3 音频对齐

- 采样：16kHz mono float32。窗口由调用方决定（运行时**约 8 秒**预览音频；前端 AudioWorklet 采集 → base64 → `align_preview_audio`）。
  > ⚠️ 守卫用例 `tests/test_ux_habit_guards.py::test_claude_md_preview_align_capture_is_eight_seconds`：
  > 本行必须保留「约 8 秒」这一表述；同时**不得**再出现旧文档里那个「3.0 秒 + PCM」的录制文件提音频常量名
  > （该路径已于 2026-09-18 删除）。改写本节时两个约束都要满足。
- **音频来源**：**始终来自预览流**（前端 Web Audio API 从 `<video>` 捕获 → base64 → `align_preview_audio` WS）。从录制文件提音频的旧路径已删除（2026-09-18）。
- 基准：以拉流最慢（延迟最大）房间为基准。`content_offset` 正值 = 领先，导出时 `-ss` 增加偏移。
- **输出归一**：`max(0.0, raw - slowest)` ⇒ **offsets 恒 ≥ 0**，最慢房间为 0。跨语言约定。
- 置信度阈值 0.3（0.1 仅 pairwise 桥接）。低置信时 fallback 公共音量瞬态包络，60ms 内一致才升格。
- 持续分析每 10 分钟重新采集 8s 预览音频复核。**不要求窗口失焦**（旧实现导致复核永不触发）。收尾阶段立即触发一次。
- **预览轴锚点**：`preview_to_common_delta = (align_mono - 预览 PTS currentTime) + 房间相对偏移`；`recording_to_common_delta = media_start_mono + 房间相对偏移`（**只含相对偏移，禁止叠加锚点**）。
- **录制 epoch**：录制重启/重连生成新 `recording_id` 时，旧 `TimelineContext` 与 `align_group_id/content_offset` 必须失效。

### 5.4 预览架构

**生产默认共享进样**（`shared_ingest_enabled=True`）：单个远端上游 FFmpeg + 独立录制 sink + 独立预览 sink。录制 sink 故障不停预览，反之亦然。`IngestSupervisor` 统一恢复。

- 预览最多 4 路，≥3 路降 ≤ 854×480@20fps，≥4 路 ≤ 640×360@15fps。
- **预览视频直通**（`shared_ingest_preview_copy`，默认 true）：上游 TS PMT 确认源是 H.264 **且**本次不缩放时，预览 sink 用 `-c:v copy` 免转码（否则每路白烧一个编码线程）。copy sink 退出/停滞会自动降级为转码，本 ingest 生命周期内不回切。封装/音频尾参数两条分支共用，动它等于动 MSE init 段结构。
- 录制启动并发 `asyncio.Semaphore(2)`。
- `init` 段竞态：`SharedRoomIngest` 缓存 `last_init_segment`，前端挂载后 `request_mse_init` → `replay_init()` 补发。
- 共享进样错误检测靠 **proc identity 校验**（停止路径先清引用再终止进程）。
- **LSC_PACKAGED 边界**：打包后 `__dirname` 在 app.asar 内，`loadFile` 路径不分支 isPackaged。

### 5.5 平台降级可观测性

| 出口 | 内容 | 位置 |
| :--- | :--- | :--- |
| `platform_degradation` | `{platform: {kind: count}}` | `room_handler._system_stats_extra()`（唯一构造点） |
| `parser_stale` | 适配器结构性失效 | `registry.parse_stream` |
| `sdk_query_fallback` | 虎牙链接改写未生效 | `huya._fallback_to_web_token` |
| `credential_auth_failure` | 登录态被拒/过期 | `credentials.invalidate_credentials_on_auth_failure` |

凭据两种状态：**贴过**（`get_*_cookie_status` 读文件）≠ **有效**（`credential_status` 运行时观测）。

**平台自检**：`run_platform_self_check` → 复用 acceptance 验收，安全边界 `record_dir=""` + `recording=False` + `preview=False`。

**停机链**：`main.stop()` 的 `self._main_stop.set()` 必须在 `try/finally` 里，任何前置清理抛什么都不能阻止。`WebSocketServer.close()` 是同步方法，不能塞 `run_coroutine_threadsafe`。

---

## 6. 前端约束与设计令牌

### 6.1 设计令牌（`tokens.css` & `global.css`）

- 品牌色 `--brand-500 = #007aff`，高亮 `--brand-400 = #2e8dff`。状态色：success `#30d158`、error `#ff453a`、warning `#ff9f0a`。
- 背景：primary `#000000`、secondary `#1c1c1e`、tertiary `#2c2c2e`。
- 字体 `'SF Pro Display', 'PingFang SC', system-ui`。圆角 14/10/18px。
- **Ant Design 强样式覆盖**：`global.css` 对 `.ant-card` 等用 `!important`。切 ConfigProvider 前须确保亮暗过渡无断层。

### 6.2 底部时间线房间绑定（P3-2）

时间线**始终绑定一个具体房间**。绑定优先级：唯一勾选 > 多选首个 > 自动跟随。

- **自动跟随**（`pickAutoBindRoomId`）：候选唯一才绑——优先录制中房，无则已开预览且已连接房；多候选/无候选不猜（返回 null）。
- 无候选时置灰（`opacity .45 + pointer-events:none`）+ 提示「勾选任一房间以启用回放轴」。
- `resolveSeekTargets()` 无勾选时优先返回自动绑定房间。
- 只影响显示/寻道/提示，**不改变标记、切片与导出口径**。

### 6.3 交互与快捷键（原 §12.1，编号保留供文档引用）

> 守卫：`tests/test_preview_quality_degradation.py::test_claude_select_all_shortcut_is_ctrl_shift_a`。
> 本表「全选」一行必须写成带空格的 `Ctrl + Shift + A`；**不得**改写成小写 a 的 Ctrl 组合
> （那是浏览器「全选页面」的原生快捷键，与本应用的全选语义冲突）。改表时保持此写法。

焦点在 `input`/`textarea`/`select` 时自动拦截。未声明 Ctrl 的快捷键**必须**在 Ctrl/Cmd 组合下失效。

| 功能 | 快捷键 | 动作 ID |
| :--- | :--- | :--- |
| 工作台 / 设置 | `Ctrl+1` / `Ctrl+2` | `page:workbench` / `page:settings` |
| 播放/暂停 | `Space` | `play:toggle` |
| 入点 / 出点 | `i` / `o` | `mark:in` / `mark:out` |
| 录制切换 | `r` | `record:toggle` |
| 静音 | `m` | `mute:toggle` |
| 全屏 | `f` | `fullscreen` |
| 批量录制/停止 | `Ctrl+r` / `Ctrl+Shift+r` | `batch:record` / `batch:stop` |
| 全选 | `Ctrl + Shift + A` | `select:all` |
| 导出 | `Ctrl+e` | `export:clip` |
| 刷新 | `F5` | `page:reload` |

### 6.4 本地文件回看（方案 A）

回看 = 本地文件播放，**不经后端流**、不启动 FFmpeg。渲染进程按字节读文件 → `Fmp4BoxSplitter` → `MsePlayer`。

- 数据源：`dvr_output_path`（`.dvr.mp4`）优先，缺失回退 `record_output_path`。共享进样路径不产出镜像 ⇒ 通常为空。
- 通道状态单一权威（前端 `uiState[roomId]`）：`rooms_updated` 整表替换**禁止覆盖**回看字段。后端**不得**引入 review 会话字段。
- **轴语义**：`review_offset_sec` 通常为**负值**（流基座大），`recordingAxis = reviewPlayer.currentTime + review_offset_sec`，**禁止 `Math.max(0, …)`**。
- 回到直播单一收口：`enterTimelineLive` → `exitReview` + `goLive()`。live sink 保持运行，零 `enable_preview`。
- 文件源 EOF 时调 `markEndOfStream()`，禁止判成「直播流中断」或强制 seek 重播。
- **禁止**恢复 `_review_streamers`/`start_recording_review` 语义。

### 6.5 回放窗口口径

放大预览条左端 = `max(真实缓冲起点, liveEdge − 设置时长)`——设置**只作上限**。`isWithinSeekRange`（`DVR_BUFFER_EDGE_TOLERANCE_SEC = 2s`）内按缓冲内处理。不再显示「回看设置 X · 实际可回放 Y」文案。

### 6.6 放大预览底部控制条

时间线 + 走带按键合并为一块玻璃面板，默认 `translateY(100%) + opacity:0 + pointer-events:none`。静止 2500ms 自动收起（`useAutoHideControls`）。**显隐信号必须挂在 `<Card>`**（挂在预览容器会 pointerleave 藏掉）。

### 6.7 窗口播放 = 原生画中画

`usePictureInPicture`：按 `document.pictureInPictureElement === 本房 video` 判定，监听 document 的 `enter/leavepictureinpicture`。取当前通道播放器。卡片卸载时 `exitPictureInPicture()` 收口。进入成功后顺带收起区域放大。

---

## 7. 时间坐标系契约

### 7.1 三轴定义

| 坐标系 | 来源 | 用途 |
| :--- | :--- | :--- |
| `preview_local` | MSE `currentTime` / `previewPositions` | 单房预览播放头 |
| `common` | `previewToCommon` / `commonMark*` | 对齐后公共轴 |
| `recording_local` | 录制文件秒、`record_started_at` 墙钟差 | 导出映射 / 分析进度 |

- **禁止**用 `record_started_at` 墙钟差或 `recorded_duration` 直接参与 `windowStart`。
- `preview_local` 写入时间线前须先经 `previewToRecordingLocal` 转换。
- `recording_review` 用"文件原始 PTS + `review_offset_sec`"（通常负）换算到录制轴，**禁止**把原始 MSE `currentTime` 覆盖回显示轴。

### 7.2 切片三流汇合

```
路径 1 预览流：直播 CDN → MseStreamer → <video> → Web Audio → compute_offset → content_offset
路径 2 标记路径：按 i/o → mark_in/out_wallclock = time.monotonic()
路径 3 录制流：直播 CDN → StreamCapture → 磁盘文件，记录 recording_start_mono

导出映射：export_start = mark_in_wallclock - recording_start_mono - content_offset
FFmpeg -ss {export_start} -to {export_end} -i 录制文件 → 切片
```

**关键**：`mark_in/mark_out`（MSE `currentTime`）**不能**直接作为 FFmpeg `-ss`，**必须**通过墙钟差映射。降级：墙钟不可用时用固定 `preview_latency`（2.0s）。

### 7.3 导出阶段

`queue_export` → `_process_export_job_impl` → `ClipExportService` → `ClipExporter`。进度广播 `export_progress`，完成广播 `clip_completed`。可用 `cancel_export` 中止。

前端提交响应：同时监听 `export_clip_response` 与 `export_clip_by_id_response`。`success === false` 时 toast + 乐观入队回滚。

### 7.4 AI 高光与导出门禁

- 导出门禁（`clipExportPolicy.ts` 的 `canExportClip` 唯一入口）：`pending` 可直接导出；`user_confirmed`/`ocr_confirmed`/`vision_confirmed` 可导出；`audio_pending`/`refining` 不可；`queued`/`exporting` 不可重复。
- 赛事切片出点定稿判据后端 `_broadcast_gate_passed` 与前端 `canExportClip` **必须一致**。

---

## 8. 资源预算与中央派生闸

→ 详情 [docs/incidents/2026-09-18-resource-budget-audit.md](docs/incidents/2026-09-18-resource-budget-audit.md)

**核心约束**：新增任何 FFmpeg 派生点必须先回答它计入哪个预算；不得再新增 `Semaphore(1)` 当总量控制。

中央派生闸 `lsc/utils/process_launcher.py`：`spawn_slot(category, timeout_sec, fail_open)` + `note_child`/`forget_child`/`budget_snapshot()`。环境变量 `LSC_MAX_CONCURRENT_SPAWNS`（默认 2）、`LSC_MAX_LIVE_CHILDREN`（默认 48，只告警）。

**四条设计边界**：① 名额只覆盖启动瞬间（长驻进程 Popen 后立即释放）② 存活超限只 WARNING 不强杀 ③ `fail_open=True` 用于「拒绝即丢数据」路径 ④ fail_open 路径绝不 release 未获取名额。

---

## 9. 构建、测试、验证命令

### 9.1 依赖安装与开发启动

```bash
pip install -r requirements.txt          # Python 依赖
cd lsc-electron && npm install           # 前端依赖
cd python-backend && python main.py      # 纯后端开发
cd lsc-electron && npx vite --config vite.dev.config.ts  # 前端 Vite
cd lsc-electron && npm run dev           # Electron 开发模式
```

### 9.2 打包

```powershell
cd lsc-electron && .\build-installer.ps1           # 自包含安装包（推荐，离线可用）
cd lsc-electron && .\build-installer.ps1 -SkipPrep  # 复用已有 .bundle（仍做打包前预检）
cd lsc-electron && .\build-installer.ps1 -NoPause   # 无人值守（CI / 自动化，结束不等回车）
npm run prep-bundle                               # 只准备 .bundle（默认自包含）
npm run verify-bundle                             # 打包前预检（缺件硬失败）
npm run build:inno                                # 只编 Inno Setup 安装包（需已有 release/win-unpacked）
```

链路：`prep-bundle.ps1` → `verify-bundle.mjs` → `tsc --noEmit`（renderer + Electron 主进程）→ `vite build` → `electron-builder --win dir` → `verify-artifact.mjs` → `build-inno.ps1`。

**安装包 = Inno Setup 6 自包含离线包**（`build/installer.iss` + `scripts/build-inno.ps1`）：electron-builder 只产 `release/win-unpacked`，安装器载荷只有这一份目录（已含全部运行时），安装期不联网、不提权（`PrivilegesRequired=lowest`，默认用户级 Program Files）、不跑任何脚本；`CloseApplications=yes` 让占着 exe/dll 的旧实例先退出（否则就是「文件被占用，装不上」）；`RestartApplications=no` + `WizardSilent` + `ShouldLaunchAfterSilentUpdate` 仅在带 `/LAUNCHAFTERUPDATE` 的静默升级时重新拉起新版。版本号只在 `package.json` 写一次（`/DMyAppVersion` 注入）。**NSIS 已下线**；**Microsoft Store（AppX）链路于 2026-12-14 恢复**：`build-msix.ps1` 设置 `LSC_STORE_BUILD = "1"`，从同一份 `release/win-unpacked` 显式构建并裁剪 `uv`/运行时依赖安装器（政策 10.2.5），同时把 `standaloneUpdater` 物理替换为 `standaloneUpdater.storeStub.ts` 并硬断言产物不含 `support:start-update-download` / `support:install-downloaded-update` / `/LAUNCHAFTERUPDATE`；默认与 CI 发布路径仍是 Inno Setup。**渠道分流**：微软应用商店版（`.appx`）不再上传到 GitHub Release，仅在 Microsoft Store 渠道分发与更新，官网主推 Microsoft Store 跳转入口并保留独立离线安装包；每次发版通过 Partner Center 同步提交，与独立版保持相同的发版节奏。守卫见 `tests/test_installer_pipeline_guards.py`。

打包资源：`lsc/`/`python-backend/`/`scripts/` 入 `extraResources`；`.bundle/{python,uv,ffmpeg}` 与 `python-packages` 同样入包。其中 `scripts/` 是**显式白名单**（只含 `douyin_record.py`，抖音运行时兜底），其余开发脚本不进包；守卫 `tests/test_packaged_resources_guards.py`。
**默认必须自包含**：electron-builder 对缺失的 `extraResources` 源目录只打警告就继续，所以「忘了 prep-bundle」会静默产出不含 Python/依赖的安装包，用户侧装完直接起不来。`npm run build|electron:build|release` 已内建 `verify-bundle` / `verify-artifact` / `build:inno`；CI 的 `release` job 同样跑全套再用 `gh release` 上传。守卫：`tests/test_installer_pipeline_guards.py`。

**双渠道发版必做（硬约束）**：每次程序版本更新并完成验证后，**必须同时维护 GitHub Release（仅独立离线安装包）与 Microsoft Store（仅商店版），两个渠道保持相同的更新速度/发版节奏**，不得只发单一渠道；微软应用商店版（`.appx`）不再上传到 GitHub Release，仅在 Microsoft Store 渠道分发与更新：

1. **同步版本号与更新说明**：更新 `lsc-electron/package.json` 的 `version` 及 `CHANGELOG.md`（若为重要/破坏性/更新链路变更，明确标注「建议立即更新」及原因）。
2. **发布 GitHub Release（仅独立版）**：提交并推送 `v<version>` tag（触发 CI `release` job 构建并上传 `LSC.Setup.<version>.exe`，**不上传 `.appx`/`.msix`**），或手动通过 `gh release` 发布；构建须注入公开配置 `LSC_SUPPORT_API_URL` / `LSC_SUPPORT_DOWNLOAD_HOSTS`（绝不注入管理密钥/令牌）。同步维护官网下载入口（`website/index.html` 主推 Microsoft Store 跳转入口并保留独立离线安装包入口，不直接托管 `.appx`/`.msix`）。
3. **提交 Microsoft Store（Partner Center，`9NQWM5KPRWF1`）**：设置同一组 `LSC_SUPPORT_API_URL` / `LSC_SUPPORT_DOWNLOAD_HOSTS` 环境变量后，运行 `cd lsc-electron && .\scripts\build-msix.ps1 -SkipPrep` 构建 `LiveStreamClipper-<version>.appx`（脚本自动设置 `LSC_STORE_BUILD=1`，Vite 将 `standaloneUpdater.ts` 替换为 `standaloneUpdater.storeStub.ts` 物理裁剪应用内下载/安装代码；注意会以 Store 过滤配置覆盖 `release/win-unpacked`，应在 Inno `.exe` 打包完成后再执行，或之后重建 `win-unpacked`）；校验 `AppxManifest.xml` 版本号、商店身份与政策 10.2.5（无 `uv.exe` / `dependency_manager.py` / `install-runtime-dependencies.ps1` / 应用内更新标记）及注入配置后，上传至 Partner Center，同步更新 **en-US** 与 **zh-CN** 两个商店列表的 `Release notes`（写清更新建议与更新内容），并点击 **Submit for certification**。详见 [docs/microsoft-store-msix-guide.md](docs/microsoft-store-msix-guide.md)。
4. **更新支持服务状态**：在 `support-service` 发布对应版本记录（独立版需提供 `downloadUrl`，可选 `installerUrl`/`installerSha256`/`installerSize` 用于应用内下载校验；商店记录严禁填安装包字段）；商店版过审并在商店实测前保持 `storeTested=false`，验证通过后再标记为 `true`。

### 9.3 测试与检查

```bash
pytest -v                                    # Python 测试
pytest -v --cov=lsc --cov-report=term       # 覆盖率
ruff check .                                 # Ruff（CI 阻塞项，全仓）
mypy --show-error-codes                      # Mypy（CI 阻塞项，105 文件）
cd lsc-electron && npx tsc --noEmit          # 前端类型
cd lsc-electron && npx tsc --noEmit --project tsconfig.electron.json
cd lsc-electron && npm test                  # 前端单测
pytest -v tests/test_support_desktop_bridge.py  # 桌面桥接契约/脱敏/主进程控制器行为（编译 electron TS + Node 合成数据）
cd support-service && .venv\Scripts\python.exe -m pytest -q  # 支持服务（独立 venv、临时 DB、合成数据）
```

版本钉死：`ruff==0.15.16`、`mypy==2.1.0`（`ci.yml`/`.pre-commit-config.yaml`/本地三处同 pin）。`src/i18n/coverage.test.ts` 硬约束：每个中文 `t('…')` 必须在 `en.part.*.ts` 有键。

### 9.4 日志路径

- Windows 后端：`%APPDATA%\lsc-electron\logs\backend.log`
- 主进程：`%APPDATA%\lsc-electron\logs\debug.log`

### 9.5 版本检测与反馈（支持服务，已移除默认 GitHub 更新流）

- **桌面契约**：`window.electronAPI.support` 始终暴露核心 6 方法：`getInfo()` / `checkUpdate()` / `openUpdate()` / `previewLogs()` / `submitFeedback(data)` / `listFeedback(refresh)`；独立版额外 5 方法：`startUpdateDownload()` / `cancelUpdateDownload()` / `installDownloadedUpdate()` / `getUpdateDownloadState()` / `onUpdateDownloadProgress(cb)`，严格受 `!IS_STORE_BUILD`（`__LSC_STORE_BUILD__`）门控（Store 构建分支为空对象、物理不暴露）。`supportIpc.ts` 的每个 IPC handler 都有 `guard(event)`，独立版 4 个更新下载/安装 IPC 只在非 Store 构建 + `!readWindowsStoreFlag()` + `IN_APP_UPDATE_SUPPORTED` 时注册（见 `electron/preload.ts` 与 `supportIpc.ts`）。失败 reject 简明脱敏 Error，不把失败当已是最新。
- **服务地址**：主进程运行时环境变量 `LSC_SUPPORT_API_URL` 优先，其次使用分发者构建期经 Vite `define` 注入的 `__LSC_SUPPORT_API_URL__` / `__LSC_SUPPORT_DOWNLOAD_HOSTS__`（`vite.config.ts` → `electron/supportBuildConfig.ts`；仅注入公开配置 `__LSC_SUPPORT_API_URL__` / `__LSC_SUPPORT_DOWNLOAD_HOSTS__` / `__LSC_STORE_BUILD__`，绝不注入管理密钥/令牌；主进程用 `typeof __LSC_SUPPORT_API_URL__ === 'string'` 安全降级，未注入/未设置沿用禁用行为）。生产必须 HTTPS；仅开发模式允许本机回环 HTTP；运行时可覆盖构建期默认值。未配置时反馈禁用并明确告知，商店版仍可打开固定商店页，独立版不能打开未知链接。主进程统一网络（`supportClient.ts`），不跟随重定向，限制响应大小/超时。
- **渠道与商店**：`process.windowsStore === true` 为 `store`，否则 `standalone`。商店版只有服务端发布记录 `storeTested=true` 且版本高于当前版本才推荐；**无已发布版本或未标记实测时不得返回 `{available:false}` 冒充已最新**，应 reject 可理解提示（UI 展示错误）；只有已发布且（商店）已实测且版本不高于当前版本才是真已最新。`openUpdate()` 商店版固定打开 `ms-windows-store://pdp/?productid=9NQWM5KPRWF1`（失败回退 `https://apps.microsoft.com/detail/9NQWM5KPRWF1`）；独立版只打开上次 `checkUpdate()` 校验并缓存、绑定当前受信服务地址的公网 HTTPS 下载页（无凭证/片段、仅 443/8443、拒绝私网/回环），渲染进程不能传网址；每次 `checkUpdate()` 开始即失效旧缓存与已下载安装包，失败/版本撤回/服务地址变更后禁止继续打开旧链接。
- **独立版应用内下载校验更新**：`support-service` 的版本接口新增 `installerUrl` / `installerSha256` / `installerSize`（仅 `standalone` 可用；`store` 记录严拒，`store` 响应恒为 `null`）。`standaloneUpdater.ts` 仅在用户主动点击「立即下载更新」时由主进程从可信白名单下载源拉取安装包：带进度条与状态回调（`support:update-download-progress`）；受控重定向 `validateInstallerRedirectUrl` 每跳校验（最多 3 跳，放行 `github.com` 初跳 → `objects.githubusercontent.com` / `release-assets.githubusercontent.com` / `github-releases.githubusercontent.com`，其余需命中 `LSC_SUPPORT_DOWNLOAD_HOSTS` 白名单；拒绝内网/回环/明文 HTTP/未知第三方）；响应体大小上限与 30 秒无数据超时；落盘前强制校验文件大小、Windows PE 魔数 `MZ` 与 SHA-256（timingSafeEqual），失败删除临时 `.part`；安装前二次重算 SHA-256 并校验路径位于 `updatesDir` 内，再以 `/SP- /SILENT /CLOSEAPPLICATIONS /NORESTART /LAUNCHAFTERUPDATE` 拉起安装器，主进程优雅停机并自动重启新版；忙碌门禁阻止中断录制。下载失败/不可用时保留可信官网下载页（`https://lsc.lawrence7y.top/#download`）兜底。守卫 `tests/support_desktop_bridge.cjs`。
- **Store 构建物理裁剪**：`LSC_STORE_BUILD=1` 时 Vite `define` 注入 `__LSC_STORE_BUILD__=true`，并把 `standaloneUpdater.ts` 别名物理替换为 `standaloneUpdater.storeStub.ts`（`IN_APP_UPDATE_SUPPORTED=false`，`createStandaloneUpdater()` 返回 `null`，不含任何下载/安装执行代码）；Store 构建下 `supportIpc.ts` 不注册 4 个应用内更新 IPC，`preload.ts` 仅保留核心 6 方法，`supportController.ts` 的 `requireUpdater()` 强制拒绝 Store 渠道/构建；`build-msix.ps1` 设置 `LSC_STORE_BUILD = "1"` 并硬断言 `dist-electron` 产物与 `.appx` 内不含 `support:start-update-download` / `support:install-downloaded-update` / `/LAUNCHAFTERUPDATE`。严格遵守 Microsoft Store 政策 10.2.5。
- **商店检测限制**：当前打包约束下未接入 Windows StoreContext 官方只读更新检测（Electron/Node 无内置 WinRT 投影，需原生扩展或运行期外部工具，均不允许）；不抓取商店网页、不调用非官方接口，保留 `storeTested` 人工渠道兜底。
- **反馈**：`description` 1..2000 字符、`category<=80`、`contact<=120`；`logs` 仅允许本次 `previewLogs()` 返回的相同内容（取消勾选必须省略）；截图最多 3 张 PNG/JPEG data URL，每张解码 <= 2 MiB 且校验魔数；版本/平台/渠道由主进程补充，忽略渲染层伪造字段。提交成功后查询凭证只在主进程用 `safeStorage` 加密落盘，**按受信服务地址作用域隔离**到 `userData/support/credentials/<sha256(baseUrl)前缀>.json`，不返回渲染进程；切换服务地址不显示/不向新服务发送旧作用域 token；无加密能力时仅内存保留、不写明文。
- **并发与持久化**：`listFeedback(true)` 不得用旧快照整表覆盖 `this.entries`——按 id 合并刷新结果，保留刷新期间并发提交的新凭证；并发刷新按 `updatedAt` 防旧响应覆盖新状态；`saveCredentialEntries` 采用临时文件 + 原子替换，任何失败都不得 unlink 旧凭证文件（仅清理临时文件并返回 false）。
- **日志预览**：纯本地，只读 `debug.log`/`backend.log`/`backend-stdout.log` 尾部（512 KiB 读窗、每文件最多 400 行、允许列表行过滤），额外脱敏 Cookie/Token/Authorization（含带引号 JSON 凭证与转义残留）、URL、邮箱、IP、含空格绝对路径/用户名、房间/主播/昵称标识（含带引号/中文键）、长数字 ID 与长 token；脱敏后安全闸发现未打码敏感键值/不适合安全脱敏的行直接丢弃，输出 UTF-8 <= 256 KiB。
- **本地诊断导出保留**：`export-diagnostic-pack` 仍仅本机手动保存（脱敏设置快照 + 日志尾部），不上传。
- **支持服务**（`support-service/`）：`GET /api/v1/version?channel=&current=`（无已发布版本允许：`published=false`、`available=false`、`version=null`；商店渠道需 `storeTested=true` 才 `available`；独立版可选返回 `installerUrl`/`installerSha256`/`installerSize` 用于应用内下载校验，商店渠道恒为 `null` 且服务端严拒商店记录填写安装包字段）；`POST /api/v1/feedback`（返回一次性 `id`+`token`，服务端只存 token 哈希）；`GET /api/v1/feedback/{id}`（`X-Feedback-Token` 查进度，错误统一 404）；管理接口 Bearer/登录 Cookie（写操作需 `X-Requested-With: lsc-admin`）管理反馈、受控下载附件、关联修复版本、发布管理（含独立版 `installerUrl`/`installerSha256`/`installerSize` 字段）、到期内容清理。
- **保留期与自动清理**：日志正文与截图附件均按服务端保留期（`LSC_SUPPORT_CONTENT_RETENTION_DAYS`，默认 30 天；兼容旧变量 `LSC_SUPPORT_ATTACHMENT_RETENTION_DAYS`）到期自动删除；反馈描述/联系方式/状态回复/修复版本等文本与进度保留至管理员删除反馈。启动时同步清理一次 + FastAPI lifespan 后台任务按 `LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS`（默认 3600）周期在线程中清理（非阻塞、正常退出 cancel/await 回收）+ 管理台/接口手动触发。旧库无需迁移（基于已有 `created_at`/`expires_at` 生效）。清理接口返回 `{attachmentsDeleted, logsCleared, deleted}`。
- **隐私文案**：PRIVACY/README 必须如实写明手动与用户授权后的周期检查（自动检查最小间隔 24h）/进度查询（约 4h）、日志与截图保留期、反馈文本保留至管理员删除、凭证分作用域存储、独立版在用户主动点击「立即下载更新」时从可信白名单下载源拉取安装包并做 PE 魔数与 SHA-256 校验、商店版不包含应用内下载器（`LSC_STORE_BUILD=1` 物理裁剪），不得出现“所有数据只存本地/仅用户点击才联网/无任何云端保留”等矛盾表述。
- **CI 发布注入**：`.github/workflows/ci.yml` 的 `release` job 只在 `Build unpacked app` 步骤 env 透传 `vars.LSC_SUPPORT_API_URL` / `vars.LSC_SUPPORT_DOWNLOAD_HOSTS`（公开配置，空串=禁用；**绝不**注入 `LSC_SUPPORT_ADMIN_KEY`/secrets）；守卫 `tests/test_installer_pipeline_guards.py::test_release_job_passes_public_support_service_vars_only_to_vite_build`。部署者需在仓库 Variables 设置，项目不提供真实域名。
- **上传预览脱敏强化**：`supportLogs.ts` 覆盖 `ttwid`/`sessionid(_ss)`/`odin_tt`/`msToken`/`a_bogus`/`DedeUserID`/`buvid*`/`passport_csrf_token`/`udb_uid`/`udb_guid`/`x-secsdk-csrf-token`、`auth_header`/`cookie_header` 等认证头（含空格值/混合大小写/带引号键）、带引号/转义 JSON、无 scheme 裸域直播路径（含无斜杠 `?query`/`#fragment`）；命中凭据后从敏感值起隐藏到行末（避免未闭合单引号/括号/分号等分隔歧义），未闭合双引号/结构异常行整行丢弃；安全诊断行保留原样。守卫 `tests/support_desktop_bridge.cjs`（合成结构化日志样本）。
- **管理密钥/主机校验**：`LSC_SUPPORT_ADMIN_KEY` 拒绝纯空白及去首尾空白后长度不足 16；`security.py` 的 `is_public_hostname` 与桌面端同口径，拒绝前导零八进制/十六进制/整数/简写数字 IP 与非法主机标签；默认不信任 `X-Forwarded-For`，`trust_proxy` 仅在受信代理覆盖该头时开启（取最右并通过规范 IP 校验）。守卫 `support-service/tests/test_config.py`、`test_admin_security.py`。
- **管理台交互**：`admin.js/html/css` 支持反馈 `limit/offset/total` 上下页、筛选回第 1 页、翻页失败不改 offset、total 缩水退回有效页、删除后页码修正、快速切换详情用请求序号丢弃旧响应（加载新详情前移除旧表单；保存/删除及后续 loadFeedback 必须校验选中 ID 与 detailRequestSeq，旧响应/旧错误/旧清空动作不得覆盖新选中条目及未保存输入）、已有发布记录原地 `PATCH` 编辑（不删除重建；已发布条目编辑不重写 `publishedAt`；防重复提交），保持 CSRF 头与 textContent 渲染。集成守卫 `support-service/tests/test_admin_ui.py`（happy-dom + 真实本地服务临时 DB）。
- **更新时间精度与刷新语义**：`updated_at` 在 PATCH 时用微秒精度（同秒更新也可区分提醒签名，历史秒级数据兼容）；`supportController.listFeedback(true)` 逐条串行，成功项合并、单条失败保留旧记录、全部失败才 reject（不无限制并发）。守卫 `tests/support_desktop_bridge.cjs`。
- **生产配置**：HTTPS 反向代理或 uvicorn TLS、`LSC_SUPPORT_TRUST_PROXY=1`（仅受信代理覆盖 `X-Forwarded-For` 的隔离部署）、`LSC_SUPPORT_SECURE_COOKIES=always`、密钥由部署平台注入，详见 `support-service/README.md`。

---

## 10. 禁止事项与踩坑清单

每条附守卫测试名。找不到守卫的标「⚠️ 无守卫」。

| # | 禁止事项 | 守卫测试 |
| :--- | :--- | :--- |
| 1 | `except Exception: pass`（清理路径除外，且须 `_log.debug`） | ⚠️ 无守卫 |
| 2 | `assert` 作运行时校验（`-O` 模式下移除） | ⚠️ 无守卫 |
| 3 | 函数内局部 `import` 规避命名问题（标准库必须顶部 import） | ⚠️ 无守卫 |
| 4 | 读 `asyncio.Semaphore._waiters`（Python 3.10+ 可为 None） | ⚠️ 无守卫 |
| 5 | `proc.kill()` 强杀 FFmpeg（统一用 `kill_process_tree()`） | `tests/test_process_launcher.py` |
| 6 | 把 `mark_in/mark_out` 直接当 FFmpeg `-ss`（必须墙钟差映射） | `tests/test_timeline_service.py` |
| 7 | 三套时间轴混用撑开可视窗口 | `lsc-electron/src/utils/timelineCoords.test.ts` |
| 8 | `broadcast_mse` kind 重复传 `mse_` 前缀 | `tests/test_frontend_stability_guards.py::test_shared_preview_keeps_mse_event_names` |
| 9 | `rooms_updated` 整表替换覆盖回看字段 | ⚠️ 无守卫 |
| 10 | 单房 tick/watchdog 抛错终止编排线程 | `tests/test_tick_per_room_isolation_guard.py` |
| 11 | 把「前端 resume 会来」当不变量（后端暂停必须有自愈超时） | `tests/test_preview_backpressure_watchdog.py` |
| 12 | 恢复 `_review_streamers`/`start_recording_review` 语义 | `tests/test_dvr_mirror_and_review_removal.py` |
| 13 | `Math.max(0, …)` 截断 `review_offset_sec`（通常负值） | ⚠️ 无守卫 |
| 14 | 新增 FFmpeg 派生点不计入预算 | `tests/test_process_spawn_budget.py` |
| 15 | `fail_open` 路径 release 未获取名额 | `tests/test_spawn_budget_pairing.py` |
| 16 | 把「模型不确定」写成拒绝终态（入点门禁） | `tests/test_valorant_broadcast.py::test_start_gate_uncertain_head_keeps_round_for_manual_review` |
| 17 | 已定稿出点被 `replay_segments` 裁早 | `tests/test_valorant_ocr_rounds.py` |
| 18 | 收尾任务态 pop 前不 `_preserve_authority_snapshot()` | `tests/test_broadcast_export_authority_lifetime.py` |
| 19 | `PYTHONPATH` 透传给后端子进程 | `tests/test_process_launcher.py` |
| 20 | `stop.signal` 优雅停机（已不存在，用 `LSC_PARENT_PID` watchdog） | `tests/test_hot_failover_merge_deferred_stop.py` |
| 21 | WS 广播 1s 超时踢人（必须 15s 持续慢才踢） | `tests/test_server.py::test_persistent_slow_client_kicked` |
| 22 | `WebSocketServer.close()` 塞 `run_coroutine_threadsafe`（同步方法） | ⚠️ 无守卫 |
| 23 | `subprocess.run(text=True)` 不显式传 `encoding="utf-8"` | ⚠️ 无守卫 |
| 24 | 把 `recorded_duration` 直接参与 `windowStart` 计算 | ⚠️ 无守卫 |
| 25 | 内联 `applyAlignmentSeek` 的 seek 逻辑（唯一入口 `previewAlignment.ts`） | `lsc-electron/src/utils/previewAlignment.test.ts` |
| 26 | 恢复默认 GitHub 检查更新/下载流，或让渲染进程传入下载网址/获取反馈 token | `tests/test_support_desktop_bridge.py` |
| 27 | 反馈日志全量读取/未脱敏/未预览就上传，或自动附带设置快照 | `tests/test_support_desktop_bridge.py` |
| 28 | 支持服务管理密钥写默认值/缺失仍启动，或附件可公开访问/路径穿越 | `support-service/tests/test_config.py`、`support-service/tests/test_admin_security.py` |
| 29 | 支持服务只清附件不清日志、清理依赖人工或阻塞事件循环/退出不回收任务 | `support-service/tests/test_retention.py` |
| 30 | 构建期注入管理密钥/令牌，或抓取商店网页/调用非官方接口检测商店更新 | `tests/test_support_desktop_bridge.py` |
| 31 | 独立版应用内更新跳过受控重定向白名单 / PE 魔数 / SHA-256 校验，或 Store 构建未物理裁剪 `standaloneUpdater`、或把商店版 `.appx` 发到 GitHub Release/官网 | `tests/test_support_desktop_bridge.py`、`tests/test_installer_pipeline_guards.py` |

---

## 11. 历史事故索引与 Valorant 约束速查

### 11.1 事故索引

| 日期 | 事故 | 详情 | 守卫测试 |
| :--- | :--- | :--- | :--- |
| 2026-09-01 | 全房断流（WS 慢客户端踢出） | [→incidents](docs/incidents/2026-09-01-slow-client-disconnect.md) | `test_server.py::test_persistent_slow_client_kicked` |
| 2026-09-11 | 导出权威寿命（20:45） | [→incidents](docs/incidents/2026-09-11-broadcast-export-authority.md) | `test_broadcast_export_authority_lifetime.py` |
| 2026-09-15 | 长预览冻结 | [→incidents](docs/incidents/2026-09-15-preview-freeze.md) | `test_preview_backpressure_watchdog.py` |
| 2026-09-18 | 资源预算审计建档 | [→incidents](docs/incidents/2026-09-18-resource-budget-audit.md) | `test_process_spawn_budget.py` |

其余设计决策（2026-09-06 ~ 09-24，共 20+ 条持续分析/Valorant/前端约束）已压缩进 §11.2 速查表或主文档对应章节。

### 11.2 Valorant 持续分析约束速查

| 约束 | 要点 | 守卫 |
| :--- | :--- | :--- |
| 粗扫/审计解耦 | 审计独立 `_refine_semaphore` | `test_continuous_analysis_guards.py` |
| 回放截断门禁 | `broadcast_exclusion`+`passed` 免 ±3s | `test_valorant_broadcast.py` |
| 超长候选分裂 | >150s 切块，`-sN` 去重 | `test_broadcast_audit_liveness.py` |
| 审计结果不丢失 | `refine_abort` 只中止未完成 | `test_continuous_analysis_guards.py` |
| 在线存活性 | 一轮只推进一个子块 | `test_broadcast_audit_liveness.py` |
| 分裂块整段起扫 | 块头起扫，回放后不硬否决 | `test_valorant_ocr_rounds.py` |
| A5 回放终点排除 | 已定稿出点不被 `replay_segments` 裁早 | `test_valorant_ocr_rounds.py` |
| 弱出点回扫 | 向前 150s，锚点取尾窗左界 | `test_valorant_broadcast.py::test_weak_end_candidate_backward_sweeps_to_real_end` |
| 批次吞吐 | 40s/3 步/EMA 自适应 | `test_broadcast_audit_batch_throughput.py` |
| 入点门禁 | 终态拒→扩窗→`manual_review` | `test_valorant_broadcast.py::test_start_gate_uncertain_head_keeps_round_for_manual_review` |
| 直播沿优先 | 落后 >240s 跳直播沿，不推进主游标 | `test_continuous_live_first_priority.py` |
| 假 next_prep | 后 8s ≥3 帧 combat → 作废扩 90s | `test_valorant_broadcast.py` |
| 结算横幅 | 截回至 Replay 保留 2.5s | `test_valorant_broadcast.py` |
| 导出/草稿同源 | `_broadcast_gate_passed` = `canExportClip` | ⚠️ 无守卫 |
| 权威寿命 | pop 前 snapshot，跳过带 reason_code | `test_broadcast_export_authority_lifetime.py` |
| 停止补扫 | 120s 定向窗，与收尾互斥 | `test_continuous_analysis_guards.py::test_stop_tail_scan_targeted_window_and_audit_quota` |
| 精修交付 | `refine_result_queue` 幂等 | `test_continuous_analysis_guards.py` |
| 收尾协议 | `checkpoint_saved`/`finalizing`/`completed` | `test_continuous_analysis_guards.py` |
| 能力闸 | 只 `valorant+valorant_round` | `test_continuous_analysis_capability_gate.py` |
| Modal 跟随 | `continuousTargetRoomIds` 实时同步 | `test_ux_habit_guards.py::test_continuous_modal_syncs_target_rooms_while_open` |
