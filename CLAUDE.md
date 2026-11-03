# CLAUDE.md - 项目权威参考与设计规范文档

> **⚠️ 注意**：本文档为 LSC (Live Stream Clipper) 直播切片系统的权威参考。在进行任何代码修改、重构或升级前，必须完整阅读并遵守本文档中的设计意图和架构约束，以防止偏离核心功能或误改核心机制。

---

## 1. 项目概述与核心架构

LSC 是一个多直播间录制切片系统，支持最多 **12路并发录制** 和 **4路并发预览**。其核心定位是高效的**直播录制与快速切片工具**，专注于多路同步录制、跨房间同步预览与选区标记、一键导出片段。明确不做多轨道非线性编辑、特效/转场/调色、实时直播推流等复杂功能。

### 1.1 三层分层架构

系统采用三层分离架构设计，各层职责边界清晰：

```
+----------------------------------------------------------------------------------------+
| 1. 前端层 (Electron Render)                                                           |
|    - React + TypeScript + Vite + Ant Design + Zustand                                  |
|    - 职责：用户交互、多房间工作台 UI、MSE 预览播放器、快捷键分发、导出队列管理                 |
+----------------------------------------------------------------------------------------+
                                         │
                                   WebSocket
                                         │
+----------------------------------------------------------------------------------------+
| 2. 桥接与服务层 (Python Backend)                                                       |
|    - asyncio WebSocket 服务器 (工作线程) + BroadcastHub (线程安全 FIFO 广播队列)                                   |
|    - 职责：通过 RoomOrchestrator.call() 排队到编排线程，维护前后台通信及生命周期管理                 |
+----------------------------------------------------------------------------------------+
                                         │
                                     Orchestrator.call() / BroadcastHub
                                         │
+----------------------------------------------------------------------------------------+
| 3. 核心业务层 (lsc 核心 Python 包)                                                     |
|    - 业务逻辑、平台解析适配器、FFmpeg 录制/导出服务、音频对齐算法                      |
|    - 职责：底层录制进程的封装与控制、视频流剪辑与对齐处理、直播解析                    |
+----------------------------------------------------------------------------------------+
```

### 1.2 关键目录结构与职责说明

*   `python-backend/`：桥接服务，协调 asyncio WebSocket 工作线程与 RoomOrchestrator 编排线程。
    *   `main.py`：后端入口，管理进程初始化及双线程启动。
    *   `server.py`：基于 asyncio 的 WebSocket 服务器，处理来自前端的 JSON 指令。
    *   `broadcast_hub.py`：线程安全 FIFO 广播队列，替代旧 Qt 信号槽桥接。
    *   `persistence.py`：本地房间配置的持久化存储。
    *   `handlers/room_handler.py`：房间/录制/对齐/导出队列/持续分析等主 handler。
    *   `handlers/timeline_handlers.py`：`create_clip_snapshot` / `export_clip_by_id` 等时间线精确切片。
*   `lsc/`：核心 Python 包，提供业务逻辑与底层驱动。
    *   `analyzer/`：高光 / 回合检测、相位调度（Valorant）、OCR/onset 等分析管线。
    *   `core/models.py`：纯 dataclass 领域模型，定义 DTO 契约。
    *   `core/services/`：录制服务、导出服务、MSE 视频流分片转码服务、共享进样。
    *   `platforms/`：平台解析适配器层，负责从直播地址抓取原始视频流和元数据。
    *   `recorder/`：FFmpeg 录制控制与文件有效性验证。
    *   `exporter/`：FFmpeg 切片剪辑与直拷/转码导出。
    *   `editor/audio_aligner.py`：基于音频信号互相关的对齐补偿模块。
    *   `exporter/profile.py`：导出预设与编码参数的**唯一**构建入口（阶段 2）。
    *   `utils/encoder_caps.py`：编码器能力探测与统一回落（阶段 2）。
    *   `core/orchestrator.py`：`RoomOrchestrator` 纯 Python 编排核心（运行在独立编排线程）。
*   `lsc-electron/`：前端桌面包。
    *   `electron/main.ts`：Electron 主进程，控制窗口、系统托盘、自动启动、Python 进程检测与生命周期保护。
    *   `src/store/appStore.ts`：基于 Zustand 的全局前端状态管理。
    *   `src/services/mediaSourcePlayer.ts`：MSE 播放器核心，解析 fMP4 分片并送入 SourceBuffer 播放。
    *   `src/pages/Workbench/`：核心工作台界面，承载多房间同步预览、时间线、切片控制。
    *   `src/utils/timelineCoords.ts`：preview / common / recording 三轴换算（见 §8.7）。

---

## 2. 技术通信与数据流动

### 2.1 跨线程双层桥接机制

> [!NOTE]
> **架构现状（2026 已迁移）**：系统已从 PySide6 迁移为纯 Python 线程桥接。下述 Qt 信号槽描述为历史参考，实际实现为 `RoomOrchestrator.call()`（同步调用原语）+ `BroadcastHub`（线程安全 FIFO 广播队列）。`python-backend/message_bridge.py` 已不存在。

由于 `RoomOrchestrator` 运行在独立的编排线程，而 WebSocket 服务器运行在**工作线程**以避免网络阻塞编排，因此系统实现了 `Orchestrator.call` 作为桥梁：

```
[WebSocket Handler 线程]                                    [编排线程]
          │                                                    │
     1. orchestrator.call(fn, *args)                           │
          │ ─── 2. 入 _cmd_queue（线程安全队列）──────────────> │
          │                                                    │ 3. 执行核心逻辑 (fn)
          │ <── 5. 事件被唤醒 (req.event.set()) ───────────────│ 4. 处理完成/捕获异常
     6. 返回结果/抛出异常                                       │
```

*   **同步调用原语**：WebSocket 接收到前端请求后，调用 `orchestrator.call()`。该方法内部创建 `_CallRequest` 并通过线程安全队列投递，编排线程执行完毕后设置 `threading.Event` 唤醒工作线程。支持配置 `timeout`（默认 10.0 秒）。**超时语义**：超时仅标记 `cancelled` 并抛 `TimeoutError`，请求仍可能在编排线程执行——调用方必须把超时视为「结果未知」而非「未执行」，禁止盲目重试（重复副作用）。
*   **状态广播分发**：主线程/编排线程的状态更新不能直接调用 asyncio，需要调用 `bridge.queue_broadcast(msg)`，将其写入线程安全的 FIFO 队列中。WebSocket 服务线程中的广播协程从队列中读取并推送至前端（`BroadcastHub`，队列上限 1000，满时按类型驱逐/扩容）。
    *   **丢消息检测契约（2026-09-18 收口，见债务报告 §11.17）**：`_seq` **只发给关键消息**（不在 `_DROPPABLE_TYPES` 里的那些），且**发号与入队必须在同一把 `_seq_lock` 里完成** —— 两条不变式共同保证「队列内顺序 == 序列号顺序」，前端 `useWebSocket` 的 `_seq > last + 1` 缺号告警才有意义（否则倒序到达既不报警、还会把 `last` 拉低掩盖真缺口）。**新增广播类型时**：可丢弃的遥测类必须同时进 `_DROPPABLE_TYPES`，否则会占用号段并把设计内的丢弃放大成假告警。唤醒失败（asyncio loop 已关闭等）只计数 + 首次 WARN，快照经 `get_system_stats`/`low_tick` 的 `extra.broadcast` 出口可见。

### 2.2 WebSocket 协议规范

WebSocket 统一绑定在 `localhost`，主端口为 `9876`（`main.py` 显式传入 `LSCWebSocketServer(port=9876)`；注意 `server.py` 中类默认值为 `19876`，两处常量不一致，改动端口时需同步）。

> ⚠️ **三条并行的 WS 引导入口**（2026-09-18 审计）：`python-backend/main.py`（生产，端口 9876）、`server.py` 的 `__main__`/模块级 `server = LSCWebSocketServer()`（类默认 19876）、`python-backend/start.py`（第三入口，**零测试覆盖**）。前端靠后端 stdout 打印的端口动态连接（`websocketUrl.ts` 的 9876 只是兜底默认），所以生产可用；但"哪个入口在用"没有单一事实源，改端口必须三处同查。
*   **端口自动回退**：若主端口被占用，会自动依次尝试备用端口 `19877`, `19878`, `19879`, `19880`。
*   **高频消息优化**：
    *   在 Qt 主线程快速触发房间状态变更时，`rooms_updated` 消息会被连续合并（若队列里有连续的多条 `rooms_updated`，只广播最新的一条），以极大缓解前端 JSON 序列化与 React 重渲染的负载。
    *   高频消息（如 `mse_segment`、`mse_init`、`rooms_updated`、`export_progress`）在日志中会被降级为 DEBUG 级别，防止 backend 日志膨胀。
    *   对于大容量的传输数据字段，在 `server.py` 日志打印前会自动进行字符长度或数组大小截断，防御型打印。

---

## 3. 核心领域模型与持久化参数

### 3.1 核心 DTO 数据类 (`lsc/core/models.py`)

系统定义了 5 个核心 DTO（数据传输对象），除 `slots=True` 外不包含任何复杂方法：

1.  **StreamQuality**：表示单个流的画质和物理链接。
    *   `name`: str (例如 "原画", "高清")
    *   `url`: str (对应流地址)
2.  **RoomInfo**：适配器流解析后的完整元数据。
    *   `platform`: str, `room_url`: str, `stream_url`: str, `title`: str, `streamer`: str, `is_live`: bool, `qualities`: list[StreamQuality], `selected_quality`: str, `headers`: dict[str, str], `error`: str, `error_code`: str, `raw`: dict
3.  **RecordingSession**：一次完整的录制过程上下文快照。
    *   `session_id`: str, `room_url`: str, `output_dir`: str, `output_path`: str, `status`: RecordingStatus, `start_time`: datetime, `end_time`: datetime, `duration_sec`: float, `file_size_mb`: float, `encoder`: str, `crf`: int, `bitrate`: str, `last_error`: str, `reconnect_attempts`: int, `max_reconnect_attempts`: int
4.  **Clip**：视频片段，也是时间线高光与切片位置的核心定义。
    *   `clip_id`: str, `title`: str, `start_sec`: float, `end_sec`: float, `source_video`: str, `output_path`: str, `thumbnail_path`: str, `duration_sec`: float, `file_size_mb`: float, `score`: float, `exported`: bool, `error`: str
    *   `mark_in_wallclock`: float, `mark_out_wallclock`: float (墙钟时间，用于亚毫秒级无损裁剪定位)
    *   `content_offset`: float (内容偏移量，用于多房间多视角同步导出时的音轨物理对齐)
5.  **ExportOptions**：剪辑导出时的 FFmpeg 编码参数。
    *   `codec`: str, `crf`: int, `preset`: str, `audio_bitrate`: str, `rate_mode`: str, `video_bitrate`: str, `resolution`: str, `fps`: float, `vertical_crop`: bool, `generate_thumbnail`: bool

### 3.2 本地持久化与默认参数配置

后端通过本地 JSON 进行运行配置存储，路径定义在 `persistence.py` 中：
*   **持久化目录**：房间列表存放在项目根目录下的 `data/` 目录中；设置和历史记录存放在项目根目录。
*   **房间列表存储**：`data/rooms.json`，格式为 `{"rooms": [...]}`。采用临时文件写入 (`.tmp`) + 原子替换 (`replace`) 机制，防止断电导致文件损坏。
*   **设置持久化**：项目根目录 `settings.json` 保存录制和通用参数。
*   **录制历史**：项目根目录 `recording_history.json` 保存录制会话历史。

#### settings.json 默认及合法配置表：

| 配置键 | 默认值 | 可选范围 / 说明 |
| :--- | :--- | :--- |
| `output_dir` | `~/LSC/output` | 录制产物主目录。支持 Windows 绝对路径或带 `~` 的家目录。settings/handler 层与 `lsc/config.py` 的 `LscConfig` 默认值已统一为 `~/LSC/output`；orchestrator 预检失败的回退目录也已统一为 `~/LSC/output`（注意 `~/.lsc/cookies` 是 Cookie 存储，属另一机制，不冲突）。 |
| `encoder` | `copy`（录制）/ `auto`（导出） | `auto`（按本机能力探测选硬件编码，不可用则回落 CPU）, `copy` (直接拷贝), `libx264`/`libx265` (CPU), `h264_nvenc`/`hevc_nvenc` (Nvidia), `h264_qsv`/`hevc_qsv` (Intel), `h264_amf`/`hevc_amf` (AMD), `h264_videotoolbox` (macOS)。**所有入口统一经 `lsc.utils.encoder_caps.resolve_encoder()` 解析**，本机不可用时回落到同 codec 的软件编码器并给出理由（2026-11-03 阶段 2） |
| `crf` | `23` | `0` 到 `51`，越低画质越高。 |
| `param_mode` | `"CRF 质量"` | `"CRF 质量"` 或 `"自定义码率"` |
| `bitrate` | `"8000"` | 单位：kbps。在自定义码率模式下起效。 |
| `bitrate_unit`| `"kbps"` | 视频码率单位，一般为 `"kbps"` |
| `quality` | `"原画"` | 平台流抓取画质候选等级：`"原画"`、`"高清"`、`"流畅"` |
| `resolution` | `""` | e.g. `"1920x1080"`，留空表示不进行分辨率缩放。 |
| `framerate` | `"原画"` | 帧率。可选 `"60"`、`"30"`、`"24"` 或 `"原画"` (保持不变) |
| `audio_codec` | `"AAC 128k"` | 音频参数配置。 |
| `audio_bitrate`| `"128k"` | 导出音频码率：`"96k"`、`"128k"`、`"256k"` 等。 |
| `preview_quality`| `"高清"` | MSE 预览的转码分辨率参考预设。 |
| `timeline_replay_seconds` | `300` | 时间线直播 DVR 回放缓存时长；`0` 关闭历史回放但保留播放所需短缓存，可选 `120`/`300`/`600` 秒。 |
| `shared_ingest_enabled` | `False`（代码默认） / **`True`（生产实际）** | 是否启用共享进样模式（共享远端上游 FFmpeg，录制/预览各自独立 sink）。`lsc/config.py:210` 默认 `True`，`python-backend/settings.json` 亦为 `true`，且 `register_room_handlers` 启动时 `_apply_shared_ingest_from_settings(load_settings())`（`room_handler.py:4599`）会覆盖 `LscConfig` ⇒ **生产实际走共享进样**。根目录 `lsc_config.json` 的 `false` 只在无 `settings.json` 时生效。⚠️ 本节 §7.3.1 以下按"独立双进程"描述的时序/CRF/并发结论，在生产配置下需按共享进样重新核对（2026-09-18 审计确认，见 `docs/reports/debt-audit-20260918.md` §7.2）。 |
| `shared_ingest_preview_crf` | `23` | 预览软编**回退** CRF（0-51），越低画质越高。两种预览模式共用同一来源：`MseStreamer._fallback_crf` 与 `shared_ingest.start_preview` 都读本键（2026-09-18 前独立模式硬编码 28，与共享模式 23 构成双基线）。**正常路径的 CRF 由 `room_handler._PREVIEW_QUALITY_PRESETS` 按预览画质档位给出**（原画 20 / 高清 26 / 标清 30 / 流畅 32），本键只在调用方未传值时兜底。 |
| `shared_ingest_preview_preset`| `"veryfast"` | 共享进样模式下预览流的编码预设（仅共享进样路径读取；独立模式 `MseStreamer` 固定 `veryfast`）。可选 `ultrafast`/`superfast`/`veryfast`/`faster`/`fast`/`medium` 等。 |
| `export_max_concurrent` | `2` | 全局导出 FFmpeg 并发上限，合法值仅 `1` 或 `2`。由 `room_handler._export_semaphore` 限流。 |
| `ocr_accel` | `"dml"` | `"auto"` / `"dml"` / `"cuda"` / `"cpu"`。持续分析 OCR 加速；默认 DirectML（Windows GPU），auto 会探针选最快并缓存。 |

---

## 4. 平台适配系统

平台适配器采用 **Protocol + Registry (协议与注册中心) 模式**，具备高度的解耦与可扩展性。

### 4.1 协议规范与无状态约束 (`lsc/platforms/base.py`)

所有适配器必须实现 `PlatformAdapter` 协议（Python 3.10+ Protocol）：
*   `platform`: str - 唯一标识符（例如 `"bilibili"`）。
*   `display_name`: str - 面向用户的友好平台名。
*   `can_handle(self, url: str) -> bool` - 判识该 URL 是否属于此平台。
*   `parse(self, url: str) -> StreamInfo` - 解析直播间或流链接。

> [!IMPORTANT]
> **协议成员必须声明为只读 property**（`platform` / `display_name` / `capabilities`）。
> 把它们写成可变属性（`platform: str`）会让**所有**以 `@property` 实现的适配器都不满足
> `PlatformAdapter` —— 这条协议于是变成装饰性的：新写一个漏了 `parse()` 的适配器，
> 静态检查也不会拦（2026-09-18 实测：9 个内置适配器无一满足该协议）。
> 编译期守卫是 `registry._DEFAULT_ADAPTERS: tuple[PlatformAdapter, ...]` 这行标注，
> 且 `lsc.platforms.registry` 的 mypy 豁免表里**不含** `assignment`，改回去 CI 即红。

> **无状态约束**：为保证多线程环境下并发解析的安全，所有 PlatformAdapter 实例必须是**无状态**的。`parse()` 方法不得修改实例属性，且不能依赖跨调用共享的可变状态。所有的解析上下文（如 headers、临时 HTTP 响应）必须使用局部变量，并最终填充在 `StreamInfo` 返回。

### 4.2 缓存与性能控制

*   **TTL 缓存控制**：`registry.py` 内置线程安全的 `_ParseCache`，提供不同级别的生存时间 (TTL) 防御机制：
    *   **解析成功**：TTL = `30.0` 秒。防止高频轮询直播流导致平台 API 熔断。
    *   **解析失败**：TTL = `10.0` 秒。防止前端短时间内紧密重试压垮网络。
    *   **定时清理**：由 `__init__` 启动的单守护线程每 `60` 秒清理一次过期缓存（旧「每访问 20 次触发」机制已废弃）。
*   **平台快速路由**：内置 `_URL_ROUTER` 路由映射表。`parse_stream()` 会优先提取 URL 的 host 路由到特定适配器，跳过无关平台，避免盲目尝试网络请求。若路由未匹配，才会进行全局线性扫描。

### 4.3 平台支持列表与错误码

目前已实现的适配器有：
1.  `DirectAdapter` (直链解析)
2.  `DouyinAdapter` (调用 `scripts/douyin_record.py` 的精简签名机制)
3.  `BilibiliAdapter` (API 解析，支持带 Cookie/BiliSession 鉴权)
4.  `HuyaAdapter` (支持通过原始 JS 签名函数匹配生成流地址)
5.  `KuaishouAdapter`、`DouyuAdapter`、`XiaohongshuAdapter`、`WeiboAdapter`
6.  `GenericPageAdapter` (未知链接兜底，尝试匹配通用 HTML `<video>` 流标签)

**统一错误代码清单**（legacy `parse_stream` 路径）：
*   `unsupported_url`：无法识别的直播间链接或地址。
*   `offline`：未开播。
*   `restricted`：被平台限制访问（如地理围栏、禁播）。
*   `parse_failed`：解析逻辑异常。

> [!NOTE]
> **V2 解析管线（feature-gated）**：`lsc/platforms/` 另有一套候选/探测/租约模型（`resolver.py` + `models.py` + `probe.py` + `lease_manager.py`），使用完整 typed `FailureKind` 失败分类（`failure.py`）。由 `config.py: platform_pipeline_v2_enabled` 控制（**默认 `False`**，生产实际走 legacy `parse_stream`），启用 V2 时对外错误码仍归一化为上述四类。

---

## 5. 后端录制、导出与音频对齐技术

### 5.1 录制引擎 (`StreamCapture` & `RecordingService`)

录制服务以 `RecordingService` 作为门面，底层是对 FFmpeg 子进程进行生命周期维护的 `StreamCapture`：
*   **FFmpeg 参数控制**：通过 `LscConfig` 内的参数动态拼装命令：
    *   如果编码器为 `copy`，则使用 `-c:v copy -c:a copy` 直出。
    *   非 copy 模式下，注入 `-c:v {codec}`、恒定质量因子（NVENC 下为 `-rc vbr -cq {crf}`；CPU 下为 `-crf {crf}`）以及预设参数 `-preset {preset}`。
*   **磁盘满保护防线**：在录制状态轮询中（低频 tick，约每 12 秒 = 4 tick × 3s），系统会检测录制输出所在磁盘的可用空间，若**剩余空间低于 2GB** (`_MIN_FREE_BYTES_WHILE_RECORDING`)，则强制安全关停 FFmpeg 录制并抛出错误状态，确保操作系统及录制数据不损毁。

#### 5.1.1 录制文件三层验证机制 (`validate_recording`)

录制停止或发生重连时，必须通过三层严格的校验规则才会被判定为有效录制，否则会抛出错误状态：
1.  **路径验证**：目标路径不能为空且物理文件确实存在。
2.  **大小验证**：文件体积必须大于 **0.1MB**。小于此大小直接判定为录制失败。
3.  **格式特征验证**：读取文件头部的字节，检查特定平台的视频格式签名：
    *   **MP4**：偏移量 4 开始的 4 字节应为 `ftyp` 字符。
    *   **FLV**：前 3 字节应为 `FLV` 字符。
    *   **MKV**：前 4 字节应为 EBML 头签名 `0x1A45DFA3`。

### 5.2 视频导出与切片 (`ExportService` + 全局导出队列)

视频导出通过 `ClipExporter` 调用 FFmpeg 进行精确裁剪。业务入口统一为 `python-backend/handlers/room_handler.py` 的 `queue_export()`（手动 / AI / `export_clip_by_id` 均入同一队列）。

*   **并发控制**：
    *   核心 `ExportService` 线程池历史默认上限为 2（`_DEFAULT_MAX_CONCURRENT`）。
    *   WebSocket 路径另有**全局 asyncio 导出队列**：常驻 worker 池（`_MAX_EXPORT_WORKERS = 4`）+ `_export_semaphore` 限流，实际并发跟随 `settings.export_max_concurrent`（仅允许 1 或 2）。
*   **⚠️ Semaphore 热更新禁区**：`_ensure_export_queue` 调整并发上限时，**禁止**读取 `asyncio.Semaphore._waiters` 或调用 `_waiters.__len__()`。Python 3.10+ 在无等待者时 `_waiters` 为 `None`，会导致每次导出入队报 `'NoneType' object has no attribute '__len__'`。必须用模块级 `_export_semaphore_limit` 记录已配置上限，与 `desired` 比较后再替换 Semaphore。
*   **竖屏导出算法**：当选择“竖屏 (9:16)”时，FFmpeg 滤镜为 **letterbox 等比缩放 + 补黑边**（保留完整原画面，不再中心裁剪）：
    `scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black`
*   **错误友好转化**：后端内置了面向用户的友好错误友好化映射工具 (`utils/error_messages.py`)。它包含 23 组正则表达式（含 2 组保留原始路径的 `_PRESERVE_RAW_PATTERNS` 和 21 组 `_PATTERNS`，2026-09 新增 startup-probe/shared-ingest/refresh/rapidocr 四组），捕获 FFmpeg 的底层报错（如 "Server returned 403 Forbidden"、"Connection refused"、"磁盘空间不足" 等中英文错误）并自动转换为中文友好提示。同时提供 `is_recoverable_error()` 判断是否值得自动重连。

### 5.3 音频对齐技术 (`audio_aligner.py`)

多直播间录制时，不同房间的 CDN 拉流延迟不一致，直接裁切会导致各个房间的导出视频画面内容在时间轴上无法同步。LSC 提供了**音频互相关对齐算法**：

```
                    ┌───────────────┐
                    │  提取音频数据 │ (16kHz, mono, float32 PCM)
                    └───────┬───────┘
                            │
              ┌─────────────┴─────────────┐
              ▼                           ▼
      [房间 A 音频 (3.0s)]         [房间 B 音频 (3.0s)]
              │                           │
              └─────────────┬─────────────┘
                            ▼
                    ┌───────────────┐
                    │ 互相关(FFT)   │ np.correlate(A, B)
                    └───────┬───────┘
                            │
                            ▼
               找出互相关系数最大值的峰值位置
                 (抛物线插值实现亚毫秒精度)
```

*   **采样规范**：后端互相关算法读取的 PCM 信号采样率为 `16000Hz`（Mono，单声道，float32 编码）；窗口长度**由调用方决定** —— 运行时是前端采集的约 **8 秒**预览音频。旧文档写的「长度恒定 **3.0秒** (`AUDIO_DURATION`)」属录制文件提取路径的常量，该路径连同常量已于 2026-09-18 删除。
*   **⭐ 音频来源（关键澄清）**：实际运行时的音频数据来自**预览流**，而非录制文件。前端通过 Web Audio API（AudioWorklet）从 `<video>` 元素捕获约 **8 秒** 的预览音频（对齐采集窗口），base64 编码后通过 `align_preview_audio` WebSocket 消息发送给后端。后端解码后直接调用 `compute_offset` 计算互相关（实现只在 `handlers/alignment_handlers.py:103`。`room_handler.py` 内的旧版 `handle_align_preview_audio` / `set_content_offset` 副本**已彻底删除**（2026-09-18 复核）；旧文档所述"会被后注册的 `register_alignment_handlers` 覆盖、永不触发"这一机制本身也不存在 —— `server.on` 对重复注册直接抛 `ValueError`）。
    *   从录制文件用 FFmpeg 提取音频的旧路径（`align_rooms` / `extract_audio_pcm`）从未被业务代码调用，**已于 2026-09-18 删除**（连同 `AUDIO_DURATION` / `_SEEK_BUFFER` / `_MAX_EXTRACT_WORKERS` 三个只服务该路径的常量）。
    *   即：对齐算法的输入永远是**预览流的实时音频**，这与"预览流和录制流完全独立"的核心约束一致。
*   **对齐基准选择**：通过 FFT 互相关计算，以**拉流进度最慢（内容最新、延迟最大）**的房间作为基准房间。
*   **偏移量补偿公式**：
    计算各房间对于基准房间的相对偏移量 $content\_offset$ (秒)。
    *   正值表示该房间的视频内容处于“领先”（进度快于基准），导出时切片的 mark_in 时间需增加此偏移量；
    *   负值则反之。
    在导出时通过调整 FFmpeg `-ss` 参数，使多视角切片达到画面级严格对齐。
*   **置信度防线**：互相关计算的最大相似度必须大于 `0.3` 阈值（实现有意将文档旧值 0.1 收紧——环境噪声即可达到 0.1，0.3 才能过滤无关内容强行对齐），否则会被判定为内容不相关，自动降级至 0 偏移，防止无声视频或不同内容视频强行对齐导致错误。0.1 仍作为 pairwise 桥接阈值使用。
*   **跨语言解说 fallback**：原始波形低置信时，额外计算公共音量瞬态包络。只有“波形候选偏移”和“瞬态候选偏移”在 `60ms` 内一致，且两路最小证据均达标时，才允许将结果升格到可信阈值；禁止单纯降低相关阈值，以免把无关语言/无关直播误对齐。
*   **持续分析漂移复核**：多房持续分析每 `10` 分钟尝试重新采集 `8s` 预览音频。目标房未进入 DVR 深度回看时即运行（**不要求窗口失焦/隐藏**——旧实现要求前台交互时跳过，实测全程聚焦导致复核永不触发、偏移长期过期）；复核前各房独立回到自己的直播沿，完成后重新应用 offset。分析进入**收尾（finalizing）**阶段时还会立即触发一次复核，保证尾部回合入列即用最新偏移。
*   **预览轴锚点（公共轴一致性）**：`preview_to_common_delta = (align_mono - 预览 PTS currentTime) + 房间相对偏移`；`recording_to_common_delta = media_start_mono + 房间相对偏移`（**只含相对偏移，禁止叠加锚点**，否则录制轴双重偏移）。MSE 预览流 currentTime 基座是流相关任意值，与录制轴的 `media_start_mono` 基座通常相差数百~数千秒；不锚定会导致公共轴上播放头与切片错位、点击切片 seek 出缓冲范围。旧前端/旧数据缺 `preview_current_time` 时自动退化为纯相对偏移。
*   **录制 epoch 约束**：副房高光映射必须优先使用 `recording_media_start_mono`（首帧媒体起点），旧会话才回退 `recording_start_mono`。录制重启/重连生成新 `recording_id` 时，旧 TimelineContext 与 `align_group_id/content_offset` 必须失效，重新一键对齐后才能恢复副房映射。

## 6. 前端 UI 设计与设计系统

前端设计严格遵循 Apple Human Interface Guidelines (HIG) 规范，致力于提供精致的暗色调多屏监控台体验。

### 6.1 CSS 变量与设计令牌体系 (`tokens.css` & `global.css`)

系统定义了完备的语义设计令牌 (Design Tokens)：
*   **主色调与状态色**：
    *   主品牌色：`--brand-500` = `#007aff` (苹果蓝)，高亮态 `--brand-400` = `#2e8dff`。
    *   成功态：`--state-success-dark` = `#30d158` (绿)。
    *   错误/危险态：`--state-error-dark` = `#ff453a` (红)。
    *   警告态：`--state-warning-dark` = `#ff9f0a` (橙)。
*   **背景分层 (暗色模式)**：
    *   底座背景：`--bg-primary` = `#000000` (纯黑)。
    *   面板卡片：`--bg-secondary` = `#1c1c1e` (磨砂深灰)。
    *   弹出层/浮窗：`--bg-tertiary` = `#2c2c2e`。
*   **字体与圆角**：
    *   无衬线字体族：`'SF Pro Display', 'PingFang SC', system-ui, -apple-system, sans-serif`。
    *   圆角梯级：`--radius` = `14px` (卡片级)；`--radius-sm` = `10px`；`--radius-lg` = `18px`。
    *   过渡动画：切换暗/亮主题时，全局挂载 `.theme-transition` 类，在 `0.3s` 内使用 `ease` 曲线平滑过渡背景色、文字颜色、边框色与阴影。

> [!CAUTION]
> **Ant Design 强样式覆盖**：由于 Ant Design 的 CSS-in-JS 在运行时注入样式的优先级不稳定，全局 `global.css` 中对于 `.ant-card`, `.ant-btn-primary`, `.ant-input`, `.ant-select-selector` 等组件均使用了 `!important` 强制约束主题渲染。在后续优化中，若切换为 Antd `ConfigProvider` token，必须确保在亮暗主题下各组件对比度和边框过渡无断层。

### 6.2 底部时间线的房间绑定（P3-2，2026-09-18）

底部控制栏的时间线**始终绑定到一个具体房间**，不允许「没绑房间」这个状态：旧实现在未勾选任何卡片时
用 `room = selectedRoom`（undefined）驱动时间线，轴长恒为 `max(contentEnd,1)=1s`，点击/拖动落在这条 1s 空轴上
什么也不会发生（现场曾被误判为缺陷：远 seek 静默无效）。

*   **绑定优先级**：唯一勾选（`selectedRoomId`）> 多选时的首个勾选房间 > **自动跟随**那一路。
*   **自动跟随规则**（`utils/timelineCoords.pickAutoBindRoomId`）：候选唯一才绑 —— 优先「录制中的房间」，
    没有录制房时取「已开预览且已连接」的房间；**多个候选或无候选一律不猜**（返回 null）。
    猜错房间比空轴更糟：时间线轴、切片色带与 seek 落点会落到用户没在看的那一路。
*   **必须明示**：自动跟随时控制栏显示「未勾选房间：时间线自动跟随「{name}」，勾选卡片可切换」；
    无候选可绑时**置灰且不可交互**（`opacity .45 + pointer-events:none`）并提示「勾选任一房间以启用回放轴」。
*   **seek 与轴同源**：`resolveSeekTargets()` 在无勾选时优先返回自动绑定的房间（插在 `referenceRoomId` 之后、
    `rooms[0]` 兜底之前），保证「看到的轴」与「跳转的房间」一致。
*   只影响时间线的显示 / 寻道 / 提示，**不改变标记、切片与导出口径**。
*   守卫：`tests/test_frontend_stability_guards.py::test_timeline_binds_a_room_when_nothing_is_checked`；夹具
    `lsc-electron/src/utils/timelineCoords.test.ts`（唯一录制房 / 唯一预览房 / 多路不猜 / 录制优先 / 未连接不算 / 全空）。

---

## 7. 预览与播放器系统

系统对预览提供了两套实现方案，以自适应不同的运行环境：

### 7.1 原生桌面预览 (libmpv) — ⚠️ 已弃用

> [!CAUTION]
> PySide6 GUI 已弃用，Electron 为唯一前端。原 `lsc/gui/` Qt 组件（MultiRoomManager /
> RecordingController / 兼容层）已于 2026-09-10 删除。以下保留供历史参考。

针对 Python 原生 GUI 启动方式，曾采用 `python-mpv` 调用本地 `libmpv`，将其渲染句柄嵌入到 PySide6 的 `MpvWidget` 中。该方案具备极低延迟与对硬件解码的完美支持，但现已弃用。

### 7.2 前端 Electron 预览 (MSE fMP4 方案)

在打包后的 Electron 应用中，为了在 Web 环境无插件播放多路直播，设计了 **MSE (Media Source Extensions)** 流式分片转码方案：

```
[直播流 / 录制文件] ──> [FFmpeg 进程] ──(stdout)──> [MseStreamer (Python)]
                                                         │ (捕获 fMP4 原始 Box)
                                                         ▼
[React MSE 播放器] <──(WebSocket `mse_segment` 消息)── [WebSocket Server]
```

#### 7.2.1 fMP4 管道检测核心逻辑 (`lsc/core/services/mse_streamer.py`)

1.  **分片转码**：启动 FFmpeg 子进程，将输入流实时转码为 fragmented MP4 格式，命令参数关键：
    `-f mp4 -movflags empty_moov+default_base_moof+frag_keyframe`。
2.  **硬解加速检测**：在进程生命周期内执行一次 `_check_nvenc`，若显卡硬件支持 `h264_nvenc` 则优先调用，否则降级为 `libx264` 软件编码。
3.  **Box 分解与边界检测**：
    *   读取 stdout 字节流，定位 `ftyp` 和 `moov` 标签，合并生成 **初始化分片 (Init Segment)**，该片段只发送一次。
    *   实时检测 `moof`（Movie Fragment Header）和 `mdat`（Media Data）Box，根据特征拼接为单独的 **数据分片 (Media Segment)**。
    *   如果缓冲无法解析出完整 box 且累积超过解析缓冲上限（`_MAX_SEGMENT_BYTES` = 512KB 的 2 倍 = 1MB），解析器会**从最近的 `ftyp`/`moof` 标记处丢弃积压数据**（截断丢弃，不是"切分出合法分片"）；正常参数下每段约 300KB，该路径实战几乎不触发。
4.  **前端消费机制**：前端通过 `mediaSourcePlayer.ts` 接收 WebSocket 消息。首帧写入 `SourceBuffer.appendBuffer(initSegment)`，后续高频追加 `mediaSegment`，当缓冲区超出时间阈值时，自动执行清理以保证预览低延迟。

#### 7.2.2 预览自愈与 backpressure 收口（2026-09-15 现场事故）

现场（2026-09-15 11:52-12:06，长预览后报「预览恢复失败，请手动重新开启预览」）：

*   **现象**：预览跑了 ~8 分钟后画面冻结（`set_preview_clock` 在 11:52:34 后停发；期间后端无任何错误，
    连续分析仍在正常推进）；用户手动关/开预览后 12:06:24 恢复。
*   **不可恢复的成因（双端）**：
    1. 前端播放器在 `pending >= _backpressurePauseAt(10)` 时向后端发 `mse_backpressure pause`，而它的
       `resume` 只在队列排空到 `<= _backpressureResumeAt(3)` 时才发（`_maybeEmitBackpressure`）；管线一旦卡死，
       队列永远排不空 ⇒ **永远不发 resume**；
    2. 后端 `_mse_push_paused` 因此永久保留该房，`_push_mse_segment` 把该房后续**所有 media 段全部丢弃**
       （只放行 init）⇒ 前端重建播放器、重放 init 都拿不到 media，只有「重开预览」能清标记（现场 12:03:42
       pause 之后再无 resume，12:06:19 手动重开才恢复）。
*   **修复（三条硬约束）**：
    1. **后端暂停必须能自愈**：`mse_backpressure pause` 记录 `_mse_push_paused_at`，推送侧（`_push_mse_segment`，
       在分段流经时惰性检查）发现暂停超过 `_MSE_PUSH_PAUSE_MAX_SEC=20s` 即 `_clear_mse_push_paused` + WARNING
       日志（含暂停时长与被丢弃分段数）。前端若仍拥塞会按自己的 pending 重新 pause，因此最坏是周期抖动，
       绝不会再出现「永久只发 init」。**禁止**把「前端 resume 会来」当作不变量。
    2. **前端离开暂停态必须收口**：`_emitBackpressureResume()` 由 `stop()` 与 `_handleError()` 调用
       （旧实现只在正常排空与 `_setUserPaused(false)` 时发 resume）；错误态不得把后端留在暂停。
    3. **前端恢复阶梯**（不再直接终态报错）：stall 恢复预算（3 次）/ 强制 seek 预算（3 次）耗尽、或非配额类
       `appendBuffer` 失败（解码/时间戳跳变）时，先 `_tryHardResetRecovery()` → `_resetStreamPipeline()`
       （重建 MediaSource + 重新 append 缓存的 init + 清 pending，5 分钟冷却窗口内最多 2 次），只有重建预算也用尽
       才 `_handleError('预览恢复失败，请手动重新开启预览')`。
*   **诊断可见性**：`_handleError` 无条件 `console.error('[MsePlayer] ERROR: ... | <健康快照>')`
    （快照含 state/ct/readyState/pending/buffered/stall/forced/hardReset/quota/bpPaused/initAppended），
    且 `electron/main.ts` 的 `shouldSkipRendererConsole(message, level)` 对 `[MsePlayer]` 只过滤 INFO、放行
    WARN/ERROR 进 `debug.log`（旧实现把整个 `[MsePlayer]` 前缀过滤掉，而生产 `debug:false` 下 `_log` 本就是空操作
    ⇒ 这类事故现场零证据）。需要完整追踪时在 devtools 执行 `localStorage.setItem('lsc.mseDebug','1')` 后重开预览。
*   ✅ **已修（2026-09-18）：播放器自救耗尽后可自动重开后端 sink**。旧实现 `enable_preview` 在已推流时只回
    `already streaming, init replayed`（不重建 sink），前端没有任何手段强制重启后端预览，用户只能手动关/开预览。
    现在三层接通：① 后端 `handle_enable_preview` 接受 `restart: true`（`enabled=True` 时才生效）→
    `_handle_mse_preview(force_restart=True)` 重建 sink 并换 `preview_epoch_id`；② `MsePlayer._trySinkRestart()`
    在**硬重建预算用尽之后**有界地问一次（文件回看通道不问：没有后端 sink）；③ UI 层
    `src/utils/previewRecovery.ts` 持**房间级预算**（10 分钟窗口内最多 2 次）决定是否发出 —— 播放器实例会随 epoch
    重建而重置，只按实例计数会让「重建后再卡死」无限重启后端 FFmpeg。被拒、未接线、或后端重建失败时保持原口径报错
    （不承诺自动恢复）：此时旧播放器会在下一个卡死 tick 按原文案报错，而重建成功的话新 epoch 会在几秒内重建播放器并
    自动清掉错误遮罩 —— 即「先如实报错、再自愈」，不做静默挂起。
*   🔻 **根因仍未定论**：渲染端媒体时钟为何在长预览后冻结（现场预览滞后从 -113s 涨到 -158s/3min，疑似 GPU/CPU 与
    持续分析争抢导致的追赶失败）。
*   ✅ **可诊断性已补（2026-09-18）**：旧实现的健康快照**只在 `_handleError` 里构造一次**，而卡死检测与
    `updateend` 观测全走受 `_debug` 开关压制的 `_log` ⇒ 生产日志只有"死亡瞬间"，没有致死曲线，
    上一行所谓的"下一次定位依据"当时并不成立。现在 `_warnFrozenProgression()` 在时钟连续冻结时每 5s
    至多输出一条 `console.warn`（`main.ts` 放行 WARN 进 `debug.log`），带 **累计**冻结时长
    （`_frozenSinceMs` —— 旧代码每轮把 `_lastStallTime` 归零，所以增长曲线从未被记录过）、
    `mode=render-frozen|data-starved` 分型与完整健康快照。守卫：`mediaSourcePlayer.test.ts`。
    ⚠️ 仍缺的是**全局资源准入控制**（见 §7.4）：没有它，日志能证明"争抢"但改不掉。
*   守卫：`tests/test_preview_backpressure_watchdog.py`、`tests/test_frontend_stability_guards.py`
    （`test_preview_sink_restart_wired_end_to_end`）、`lsc-electron/src/services/mediaSourcePlayer.test.ts`、
    `lsc-electron/src/utils/previewRecovery.test.ts`。

### 7.3 预览流与录制流架构模式

系统支持两种预览/录制架构模式，通过 `LscConfig.shared_ingest_enabled` 配置开关控制：

#### 7.3.1 独立双进程模式（`shared_ingest_enabled=False`）

> [!NOTE]
> ⚠️ **这不是生产的实际形态**：`settings.json` 与 `lsc/config.py:210` 均为 `True`，启动时被
> `_apply_shared_ingest_from_settings` 覆盖进 `LscConfig`（见 §3.2）。本节描述**关掉共享进样时**的行为，
> 生产默认走 §7.3.2。独立模式下预览和录制是两条完全独立的 FFmpeg 进程和独立的直播流连接，互不干扰。

```
直播 CDN
    │
    ├── 连接 1 → FFmpeg 进程 A (StreamCapture)      → 写入本地磁盘录制文件
    │
    └── 连接 2 → FFmpeg 进程 B (MseStreamer, stdout 管道)
                   → fMP4 分片 → WebSocket → 前端 MSE 播放器 (<video>)
```

*   **录制进程**：由 `MultiRoomManager.start_recording()` 启动，输出到本地磁盘文件（MP4/FLV/MKV），使用 `-c copy` 直拷或选定硬件/软件编码器。
*   **预览进程**：由 `_handle_mse_preview()` → `MseStreamer.start()` 启动，**独立**从直播 CDN 拉流，转码为 fMP4 并通过 stdout 管道推送到 WebSocket，**完全不涉及录制文件**。

#### 7.3.2 共享进程模式（`shared_ingest_enabled=True`）

> 当前实现不是“单个 FFmpeg 双输出”：它是**单个远端上游 FFmpeg + 独立录制 sink + 独立预览 sink**。以下历史拓扑仅用于说明共享上游的设计意图，实际生命周期以 `SharedRoomIngest` 和 `IngestSupervisor` 代码为准。

> [!WARNING]
> 当前运行时不是单个 FFmpeg 双输出：预览和录制共享一个远端上游 FFmpeg，但各自使用独立 sink。录制 sink 故障不得停止预览，预览 sink 故障不得停止录制；旧版单进程双输出仅作为历史拓扑记录。

```
直播 CDN
    │
    └── 单个 FFmpeg 进程 (SharedRoomIngest)
         │
         ├── 输出1: -c copy → 录制文件（磁盘）
         │
         └── 输出2: libx264 -crf {shared_ingest_preview_crf} → pipe:1 → SharedPreviewHandle → WebSocket → MSE播放器
```

*   **核心实现**：`lsc/core/services/shared_ingest.py` — `SharedRoomIngest` 类，维护共享远端上游与独立录制/预览 sink。
*   **录制输出**：`-c copy` 直拷到磁盘文件，保证录制画质无损。
*   **预览输出**：`libx264` 软件编码，参数由 `shared_ingest_preview_crf`（默认 23）和 `shared_ingest_preview_preset`（默认 `veryfast`）控制。
*   **进程生命周期**：`start_recording()` 和 `start_preview()` 可独立启动；停止任一 sink 不会关闭仍在使用的上游或另一 sink；`IngestSupervisor` 负责统一恢复。
*   **错误检测**：`_read_preview_stdout_loop` 靠 **proc identity 校验**（停止路径先清 `_preview_process` 引用再终止进程）区分计划内关闭和意外退出，确保预览独享模式下进程死亡也能正确触发 `mse_error` 广播。（2026-09-24 更正：文档旧称的 `_planned_stop` 标志在全仓不存在，实际机制是 identity 校验，语义等价。）
*   **重连优化**：`_attempt_recording_reconnect` 对共享进程走快速路径（直接终止旧进程 + 创建新进程），避免 `stop_recording_sink` → preview-only → dual-output 的双重重启链。

#### 7.3.3 通用约束（两种模式均适用）

> 实现口径更新：`SharedRoomIngest` 复用的是一个远端上游 FFmpeg，录制和预览各自拥有独立的 sink FFmpeg/管道。上游断流由 `IngestSupervisor` 统一恢复；单个录制或预览 sink 故障不得直接停止另一个健康 sink。旧版“双输出单 FFmpeg”描述仅作为历史设计记录，不应作为当前运行时契约。

*   **独立启动时机**：用户点击"开始录制"触发 `start_recording`；用户点击"预览"触发 `enable_preview {mode: "mse"}`。两者完全解耦，可以只录不看、只看不录、或同时进行。
*   **并发上限**：
    *   预览最多 **4路**（`MAX_CONCURRENT_PREVIEWS`，MSE 路径硬上限，超限拒绝启动），≥3 路时动态降分辨率 ≤ 854×480@20fps，≥4 路时限制 ≤ 640×360@15fps（压力等级 critical/pressure 亦触发）。
    *   录制并发无独立符号上限（`MAX_CONCURRENT_RECORDINGS` 不存在；受房间数上限 `MAX_ROOMS = 12` 间接约束），启动并发用 `asyncio.Semaphore(2)` 限制，防止多路 HTTP 刷新同时阻塞。
*   **init 段竞态修复**：`mse_init` 消息可能早于 `rooms_updated` 到达前端（前端 VideoPreview 组件尚未挂载）。`SharedRoomIngest` 内部缓存最近一次 init 段（`last_init_segment`），前端挂载后主动发送 `request_mse_init`，后端通过 `replay_init()` 补发，解决竞态。
*   **MSE 事件契约**：`broadcast_mse(kind, ...)` 的 `kind` 统一使用 `init` / `segment`，禁止调用方重复传入 `mse_` 前缀。前端 `preview_phase` 等事件态须同时镜像到 `uiState` 与 `RoomSession`，`rooms_updated` 整表替换时必须保留，否则会导致 LIVE 状态丢失和 watchdog 在 `refreshing_url/probing` 阶段误重连。
*   **心跳隔离**：单房 controller 的 `tick()` / `watchdog_check()` 缺失或抛错不得终止 `RoomOrchestrator` 线程；必须记录告警并继续推进其它房间的录制、预览和重连。
*   **MSE 启动流程时序**：
    1.  前端发送 `enable_preview {mode: "mse"}`
    2.  后端 `_handle_mse_preview` 调用 `mgr.refresh_stream_url()` 刷新流地址（B站等平台耗时可达 10s+，在 `_recording_executor` 线程池执行，不阻塞 Qt 主线程）
    3.  创建 `MseStreamer` 并调用 `start()`，FFmpeg 启动探测超时 2~8 秒（B站更长）
    4.  FFmpeg 首先输出 init 段（`ftyp+moov`），后端通过 `asyncio.run_coroutine_threadsafe` 异步广播 `mse_init` WebSocket 消息
    5.  后续 media 段（`moof+mdat`）持续以 `mse_segment` 消息推送，帧率约 30fps，每个 Fragment Duration = 1000ms

### 7.4 资源并发预算与全局上界（2026-09-18 审计建档）

系统可同时在跑：最多 12 路录制 + 4 路预览 + 导出 + OCR 抽帧 + 各类 probe。**已存在的显式上界只有这些**：

| 上界 | 值 | 位置 |
| :--- | :--- | :--- |
| `MAX_ROOMS` | 12 | `orchestrator.py` 顶部常量（`config.py` 可覆盖），在 `add_room` 强制 |
| `MAX_CONCURRENT_PREVIEWS` | 4 | `orchestrator.py` 顶部常量，在 `start_preview` 强制（MSE 路径另有 handler 层硬上限） |
| 录制启动并发 | 2 | `room_handler.py:1205` `asyncio.Semaphore(2)` |
| 导出并发 | 1 或 2 | `export_handlers.py:39`，跟随 `settings.export_max_concurrent` |
| 录制盘预检 / 录制中底线 | 8 GiB / 2 GiB | `recording_service.py:770` / `orchestrator.py:71` |
| MSE 分片解析缓冲 | 512 KiB（溢出阈值 ×2） | `mse_streamer.py:47` |
| executor 线程 | rec 6 / bridge 8 / ai 2 / probe 4 | `room_handler.py:1196-1203` |

**关键缺口（事实）**：**FFmpeg 进程总数没有任何全局上界**。全仓 33 个 `Popen`/`create_subprocess` 调用点分布在
15 个文件；单房可同时持有上游 ingest + 录制 sink + 分段写 + 预览 muxer + 瞬时 probe + OCR 抽帧进程。
上表里的预算**互不乘算、互不记账**；所有信号量的取值都是 1 或 2，即"**串行化某一类操作**"，
而不是"**给总量封顶**"。probe 亦无全局闸：V2 的 `max_connect_concurrency` 是 per-room（12 房 × 2 = 24 路无协调并发连接）。

**为什么这很重要**：`CLAUDE.md` 已记录三次同形事故 —— §7.2.2（2026-09-15 长预览冻结，:385 点名"持续分析争抢
导致的追赶失败"）、§11.3（2026-09-01 22:56 全房断流）、§8.6.1（2026-09-11 20:45）。历次应对都是收紧一个
局部信号量，**代码里不存在中央准入控制器**（`runtime_health.build_room_health` 是 per-room 的，只有
`room_handler.py:4328/5097` 两个调用点）。§7.2.2 那条"根因仍未定论"最可能就落在这一层。

**约束**：新增任何 FFmpeg 派生点都必须先回答它计入哪个预算；不得再新增一个 `Semaphore(1)` 当作总量控制。

**中央派生闸（2026-09-18 落地）**：`lsc/utils/process_launcher.py` 的
`spawn_slot(category, timeout_sec, fail_open)` + `note_child` / `forget_child` / `budget_snapshot()`。
上限可由环境变量覆盖：`LSC_MAX_CONCURRENT_SPAWNS`（默认 2）、`LSC_MAX_LIVE_CHILDREN`（默认 48，只告警不强杀）。
四条不可破坏的设计边界：

1. **名额只覆盖启动瞬间**：长驻进程 `Popen` 返回后立即记账并释放，否则一个录制进程永久占闸会让 12 房死锁。
2. **存活超限只 WARNING，不强杀**：杀掉正在录制的进程比争抢更糟。
3. **`fail_open=True` 用于「拒绝即丢数据」的路径**（录制启动、短命令探测）：等不到名额就 WARNING + 计数后
   照常放行，**绝不因我们自己的闸丢一场录制**；只有可重试的预览才用硬拒绝。
4. **fail_open 路径绝不 release 未获取的名额**，否则闸会越放越宽（与 `capture.py:269`
   「从未成功 acquire 过不得 release」是同一类错误）。已由用例锁住。

当前覆盖面（`budget_snapshot()` 已挂进 `get_system_stats` 与 `low_tick` 系统快照广播）：

| 站点 | 闸 | 形态 |
| :--- | :--- | :--- |
| `run_hidden`（短命令统一入口，覆盖 OCR 抽帧 / ffprobe / gpu 探测 / 修复等 6 个模块） | ✅ | fail-open，5s |
| `MseStreamer`（预览） | ✅ | 硬拒绝；含存活记账与两条 teardown 注销 |
| `shared_ingest._launch_process`（上游 + 录制/预览 sink + 换源，4 个调用点） | ✅ | **fail-open**，6s（须小于 `orchestrator.call` 的 10s 预算）。硬拒会丢一整场录制（实测落成 `upstream ffmpeg start failed` + `failure=TIMESTAMP_DISCONTINUITY`），按边界 #3 只削峰不否决 |
| `recorder/capture.py`（独立录制 FFmpeg） | ✅ | fail-open，8s |
| `exporter/clip.py` | ➖ 不需要 | 已被 `export_handlers._export_semaphore`(1-2) 限住 |
| `platforms/probe.py` | ➖ 非生产路径 | 属 V2 暗发布（组件默认关）。同类的 `recorder/segmented.py` 已于 2026-09-18 删除：`SegmentedRecorder` 无任何生产 import，生产分段写走 `shared_ingest.build_segmented_recording_command` |
| `handlers/room_utils.py` | ➖ 无派生点 | 只有 `safe_terminate` 的 `Popen` 类型注解 |

### 7.5 平台降级可观测性与平台自检（2026-09-18）

平台接入层是产品唯一入口，但它过去的失效**只写日志、不进任何聚合出口**：解析器被
改版打掉、虎牙 SDK 链接改写回退、Cookie 实测失效，用户侧都表现为"房间转圈/预览黑屏"。

| 出口 | 内容 | 位置 |
| :--- | :--- | :--- |
| `get_system_stats` / `low_tick` 广播的 `platform_degradation` | `{platform: {kind: count}}`，由 `lsc/platforms/diagnostics.py` 累计 | 构造点唯一：`room_handler._system_stats_extra()`（周期广播与按需查询共用，**不要**再各写一份 dict） |
| 降级源 1 `parser_stale` | 适配器抛 `KeyError/IndexError/TypeError/AttributeError` ⇒ 结构性失效，与网络故障分开定性（`base.ERROR_PARSER_STALE`） | `registry.parse_stream` 唯一分类点，9 个适配器共用 |
| 降级源 2 `sdk_query_fallback` | 虎牙直播链接改写未生效 ⇒ 回退到"只推一段 GOP 就 EOF"的网页 token；按原因各告警一次 | `huya._fallback_to_web_token` |
| 降级源 3 `credential_auth_failure` | **实测**登录态被拒/过期 | 唯一入口 `credentials.invalidate_credentials_on_auth_failure`；两个观测期共用：resolve 期（`resolver`）与 ingest 期（`recovery_policy.mark_failed_candidate`，10 个调用方的收口） |

**凭据的两种状态必须分开表述**：`get_*_cookie_status()` 的 `configured/count/keys` 只读
文件，回答"用户贴过没有"；`credential_status` / `credential_invalidated_at` /
`credential_invalidated_reason` 来自运行时观测，回答"这份 Cookie 还算不算数"。
**贴过 ≠ 有效**。展示层（`Settings/CookieStatusLine`）只在 `configured` 为真时把 INVALID
显示成"实测已失效"，避免给不需要凭据的平台报假信号。

**平台自检**：`run_platform_self_check {source_url, quality?}` →
`{success, report}`，复用 `lsc/platforms/acceptance.py` 那套控制面验收
（resolve → probe → lease）。安全边界是硬约束：`record_dir=""` +
`recording=False` + `preview=False`（不启 FFmpeg、不落盘，即 acceptance 文档里的
"CI 可安全执行"档）；跑在 `run_in_executor(None, …)`；同一时刻只允许一个在飞；
URL 判据由 `room_handler` **注入** `_room_url_shape`，与添加房间同源，不允许自检
成为绕过校验的第二入口。设置页「平台凭证 Cookie」卡片底部有对应面板。

**停机链的不变量**（`main.stop()`）：放行主线程的 `self._main_stop.set()` 必须在
`try/finally` 里，任何前置清理步骤（含 `WebSocketServer.close()`、
`flush_pending_room_saves`）抛什么都不能阻止它 —— 否则主线程停在 `wait()` 上，
表现就是"退出应用后 python 后端进程残留"。注意 `WebSocketServer.close()` 是**同步**
方法，不能塞进 `run_coroutine_threadsafe`（会抛 `TypeError`）。

---

## 8. 切片系统完整运行机制

切片（Clip）是 LSC 的核心生产工具。其完整流程分为「标记」、「映射」、「导出」三个阶段，涉及两条独立时间轴的对齐计算。

### 8.0 三流汇合数据流总览

切片系统的准确性依赖**三条独立路径的精确汇合**：预览流（音频对齐用）、标记路径（墙钟基准）、录制流（切片导出用）。三者通过 `time.monotonic()` 单调时钟统一对齐。

```
┌─────────────────────────────────────────────────────────────────┐
│ 路径 1：预览流（用于音频对齐）                                    │
│                                                                  │
│  直播 CDN ──> FFmpeg B (MseStreamer) ──> <video> ──> Web Audio   │
│                                            │                     │
│                                            └─> 3s PCM (base64)   │
│                                                  │               │
│                          后端 compute_offset <──┘               │
│                                  │                               │
│                                  └─> content_offset               │
└──────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│ 路径 2：标记路径（墙钟基准）                                      │
│                                                                  │
│  用户按 i/o 键 ──> mark_in_wallclock  = time.monotonic()        │
│                   mark_out_wallclock = time.monotonic()          │
│                                                                  │
│  ⚠️ 基准时间是「按下 i/o 键标记入出点的墙钟时间」                  │
│     而非「点击添加到切片列表的时间」                               │
└──────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│ 路径 3：录制流（用于切片导出）                                    │
│                                                                  │
│  直播 CDN ──> FFmpeg A (StreamCapture) ──> 磁盘录制文件           │
│  录制启动时记录 recording_start_mono = time.monotonic()          │
└──────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│ 导出映射（三条路径汇合）                                          │
│                                                                  │
│  export_start = mark_in_wallclock                                │
│               - recording_start_mono   ← 路径 3 录制流基准       │
│               - content_offset          ← 路径 1 预览流对齐结果   │
│                                                                  │
│  FFmpeg -ss {export_start} -to {export_end} -i 录制文件 → 切片    │
└──────────────────────────────────────────────────────────────────┘
```

> [!IMPORTANT]
> 三条路径的关联点全部是 `time.monotonic()` 单调时钟时间戳。预览流提供 `content_offset`（多房间对齐补偿），标记路径提供 `mark_in/out_wallclock`（用户操作时刻），录制流提供 `recording_start_mono`（录制起点）。三者做差即可将预览标记精确映射到录制文件的物理位置。

### 8.1 切片标记阶段（mark_in / mark_out）

用户按 `i` / `o` 键（或前端按钮）分别触发 `set_mark_in` / `set_mark_out` WebSocket 消息，后端 handler 将入/出点信息写入 `RoomSession`：

```python
# room_handler.py 核心写入逻辑
room.mark_in = float(time_value)            # MSE 播放器 currentTime（预览时间轴秒位置）
room.mark_in_wallclock = time.monotonic()   # 标记时刻的单调时钟绝对时间戳（桥接关键）

room.mark_out = float(time_value)
room.mark_out_wallclock = time.monotonic()
```

*   `mark_in/mark_out`：对应 MSE 播放器的 `currentTime`，是**预览时间轴**上的位置，与录制文件的物理时间轴不直接同步（因为预览流有独立的启动时间 + CDN 拉流抖动）。
*   `mark_in_wallclock/mark_out_wallclock`：关键桥接值，使用 `time.monotonic()` 单调时钟记录用户标记时刻的绝对物理时间，用于跨时间轴精确对齐。

### 8.2 时间轴对齐映射（导出前核心计算）

触发 `export_clip` 时，后端通过**墙钟差映射**（Wallclock Mapping）将预览标记时间转换为录制文件中的精确位置：

```
export_start = mark_in_wallclock  - recording_start_mono - content_offset
export_end   = mark_out_wallclock - recording_start_mono - content_offset
```

*   `recording_start_mono`：录制进程启动时记录的 `time.monotonic()` 时间戳（存储在 `room.recording_start_mono`）。
*   `content_offset`：由**音频互相关对齐算法**（`audio_aligner.py`）计算的多房间内容偏移，单位秒。正值表示该房间领先基准房间，导出时相应调整 `-ss` 参数使多视角对齐。
*   **降级方案**：若墙钟时间戳不可用（旧版本数据），降级使用固定 `preview_latency` 偏移（默认 2.0 秒）补偿延迟。

> [!CAUTION]
> `mark_in/mark_out`（前端 MSE `currentTime`）**不能**直接作为 FFmpeg `-ss` 参数，因为预览流是独立 FFmpeg 进程，其时间轴与录制文件的物理时间轴存在不定延迟。**必须**通过墙钟时间戳差值映射，否则导出片段会有几秒的系统性偏移。

### 8.3 导出阶段（FFmpeg 精确裁切）

`queue_export` → `_process_export_job` → `manager.start_export()` → `ClipExporter` 执行 FFmpeg 精确裁切（全局并发见 §5.2）：

```
[录制文件 (.mp4/.flv)] ──FFmpeg -ss {start} -to {end}──> [导出文件]
```

*   进度回调通过 `asyncio.run_coroutine_threadsafe` 异步广播 `export_progress` WebSocket 消息，前端实时更新进度条。
*   导出完成后广播 `clip_completed`，包含 `output_path`、`thumbnail_path`（若启用缩略图）、`job_id` 等字段，前端据此完成队列状态更新。
*   用户可随时发送 `cancel_export {job_id}` 中止进行中的导出任务，后端通过 `manager.cancel_export(clip_id)` 强杀对应的 FFmpeg 进程。
*   **前端提交响应**：必须同时监听 `export_clip_response` 与 `export_clip_by_id_response`。`success === false`（含仅有 `error`、无 `job_id`）时 toast 提示，并用乐观入队时记录的 `job_id` 回滚 `export_status`，避免切片永久卡在「排队中」导致导出按钮灰掉。

### 8.4 AI 高光切片精修与「确认并导出」

持续分析检出的 AI 回合（纯 OCR 确认，入点+出点齐备）`confirm_status='vision_confirmed'`，经 `clip_queued` 入切片列表并直接自动导出；用户手动标记的切片以 `user_confirmed` 计。

*   **导出门禁**（2026-09 产品变更，以 `lsc-electron/src/utils/clipExportPolicy.ts` 的 `canExportClip` 为唯一判定入口，列表页按钮、批量导出、Ctrl+E 快捷键共用）：`pending`（OCR 已识别、等待确认）可直接导出；`user_confirmed` / `ocr_confirmed` / `vision_confirmed` 及无 `confirm_status` 的手动切片可导出；`audio_pending` / `refining` 不可导出；`export_status` 为 `queued`/`exporting` 时不可重复导出。
*   **交互**：用户可点选切片进入精修（拖时间线调入出点 →「确认」），或直接点「确认并导出」（`handleConfirmClip` 后立即打开导出预览弹窗）。
*   **涉及文件**：`ClipList.tsx`（`canExportClip` / `onConfirmAndExport`）、`Workbench/index.tsx`（`handleConfirmClip`、`handleConfirmAndExport`）、后端 `confirm_highlight_clip`。

### 8.5 多房间批量切片与对齐

当用户同时对多个房间标记相同事件（如同一精彩片段的多视角），系统通过以下方式实现对齐批量导出：

1.  用户点击工作台"一键对齐"按钮，前端通过 Web Audio API 从各房间的 `<video>` 元素（**预览流**）捕获约 **8 秒** 预览音频，base64 编码后发送 `align_preview_audio` 消息到后端。
2.  后端 `handle_align_preview_audio` 调用 `audio_aligner.py` 的 `align_audio_map`（内部两两 `compute_offset`）计算各房间相对于"进度最慢"基准房间的 `content_offset`，返回给前端。**出口做 `max(0.0, raw - slowest)` 归一，因此返回的 offsets 恒 ≥ 0，最慢房间为 0** —— 这条跨语言约定是前端"要不要动播放头"判断的依据。
3.  前端将 `content_offset` 通过 `set_content_offset` 消息回传后端，存入 `room.content_offset` 字段；同时把偏移落到预览播放头，**唯一入口是 `lsc-electron/src/utils/previewAlignment.ts` 的 `applyAlignmentSeek(video, offset)`**（`|offset| < 0.05` 判为已对齐不动播放头；否则 `currentTime - offset` 夹在已缓冲区间内；用例 `previewAlignment.test.ts`）。禁止在组件里再内联一份 seek —— 内联版本曾长期是"跑不到任何测试"的死区。
4.  导出时，每个房间使用各自的 `content_offset` 调整导出入/出点（通过墙钟映射公式 + FFmpeg `-ss` 参数），使导出的多路视频在画面内容层面完全对齐。
5.  所有房间并行提交导出任务，受全局导出 semaphore（§5.2）限制自动排队。

> [!NOTE]
> 对齐算法的音频输入**始终来自预览流**（前端 `<video>`），而非录制文件。从录制文件提取音频的旧路径（`align_rooms` / `extract_audio_pcm`）从未被业务代码调用，已于 2026-09-18 删除。这与"预览流和录制流完全独立"的核心约束一致。

> [!NOTE]
> **预览的对齐精度 = 一次 seek 的落地精度**（浏览器会吸附到可解码点，误差几十到几百毫秒）。
> 旧文档所列的"seek 后量残余差、用 `playbackRate ±5%` 平滑追赶"（`applyOffsetWithDriftCorrection`）
> 自写入起从未被调用，2026-09-18 已连同其 `WeakMap` 定时器删除。**导出不受影响**：导出补偿用的是
> `room.content_offset` 数值，不经过播放头。若将来要补残余差，接在 `applyAlignmentSeek` 之后，
> 且必须先有多房间真机验证（速率微调观感、与 §7.2.2 停滞强扫的相互作用）。

### 8.6 持续分析（多房间同步）

*   **模式能力约束（2026-09-18 收口，债务报告 §11.18-D）**：粗扫分支只覆盖 `game='valorant' + mode='valorant_round'`，且 `GenericAnalyzerPlugin` 声明 `realtime_continuous=False`（它只有 `analyze_file` 的录制后路径）。因此 `start_continuous_analysis` **启动侧有能力闸**：其它组合直接返回 `{'success': False, 'error': '当前只有「无畏契约 · 回合」模式支持直播中持续分析…'}`。修前它会照常启动循环，每轮落到恒返回 `[]` 的废弃兼容包装 —— UI 进度在走、日志每轮 WARN、结果永远 0 条。用例：`tests/test_continuous_analysis_capability_gate.py`。给新 analyzer 加持续分析时必须同时把 `_do_scan` 的分支与 `realtime_continuous` 打开。**遗留（产品决定）**：前端「通用」档在持续分析入口仍可选，只是会被后端拒绝并提示；要在 UI 上禁用该选项需产品确认。

*   **只分析主房录制文件**；副房通过 `_map_highlight_to_room`（`recording_start_mono` + `content_offset` 差值）映射后 `clip_queued`。
*   **分析导出 Modal**：打开期间 `continuousTargetRoomIds` **持续跟随当前多选/单选**（`selectedRoomIds` 变化即重写，守卫测试 `test_continuous_modal_syncs_target_rooms_while_open` 固化该契约；旧「打开时快照冻结」语义已废弃）。主房 Radio 与确认启动时的 `target_room_ids` **必须同源**（一律用 `continuousTargetRooms` / `continuousTargetRoomIds`），禁止在 `selectedRoomList` 与该列表间切换导致「只能选一间 / 只分析一间」。
*   若打开 Modal 时已多选 ≥2 房，但确认时 `target_room_ids.length < 2`，须拦截并提示保持多选。
*   映射校验失败回退仅主房时，广播 `continuous_highlights` 须带 `mapping_fallback: true` + `error`，前端 toast「副房间映射失败」。
*   录制重连导致对齐 epoch 失效时，主房检测结果继续正常入列；副房映射暂停，不得复用旧 `content_offset`。用户重新一键对齐后恢复多房同步。
*   “停止录制并收尾”只允许停止当前分析快照 `target_room_ids` 中仍在录制的房间，禁止停止未参与本次分析的其它独立录制任务；每次打开确认框必须重置停止模式，不能复用上次选择。
*   直播跟进没有固定终点，运行中即使 `analyzed_duration == recorded_duration`，进度展示也不得冒充任务已 100% 完成；须标记为“实时跟进”，固定范围只用于停录收尾/已完成阶段。

### 8.6.1 Valorant 按来源分层检测架构（2026-09）

持续分析（valorant_round）与录制后全量分析以 `lsc/analyzer/valorant_ocr_rounds.py` 为粗定位基础，
再按 `valorant_profile` 分流：`pov`（主播/第一视角）保持纯 OCR 行为，`broadcast`（官方赛事/二路）
追加五分类视觉阶段审计和暂停计时器冻结检查。两条路径均不使用音频钟声作为 Valorant 边界主信号：

*   **扫描区域**（每帧 1fps 双区域 OCR）：顶部计分板 + 回合计时器（`_read_top_anchors`）、
    中央回合横幅竖带（`_read_center_banner`，准备/结算关键词）。
*   **POV 切片语义**：入点 = 交战阶段第一帧，出点 = 下回合准备阶段第一帧；保留原有
    `pending` 和跨窗口 FSM 行为。
*   **赛事切片语义**：OCR 只产生候选；候选必须通过 `valorant_broadcast.py` 的 `combat/result`
    视觉审计。稳定 Replay、非游戏、买枪或官方暂停在其开始前截断，`pending`、`next_combat`、
    `open_tail` 不得进入默认列表或剪映草稿。模型不可用时赛事候选安全拒绝，不回退为猜测切片。
    赛事候选结束点以 OCR 粗结束为起点向后审计最多 90 秒；交战钟仍递减时忽略短暂的
    `unknown/non_game` 误判。直播文件尚未写满后视窗口时保存在 `ocr_runtime_state`，不得提前发布粗结束点，
    录制完成的最终扫描再定稿。审计会缓存已检查的 PTS，后续窗口只补扫新增尾部；赛事审计定稿后跳过通用边界精修。
*   **OCR 先验**：
    *   相近相似原则：时间相近的两帧属性大致相同 → 计时器外推、两帧确认、冻结读数忽略（回放残留）；
    *   循环原则：POV = 准备→交战→结算，赛事 = 准备→交战→结算→回放；只有交战阶段确定
        （交战钟锚点），其余相位不确定但顺序固定；非游戏画面可任意穿插。
*   **防误判窗口**：结算画面 5s 倒计时不得当准备（距 result <6s 忽略）；无结算信号的 prep 需
    连续 ≥4 帧且距交战 ≥30s；交战尾段残余钟（锚点 stale 后）不得开新回合。
    *   **增量扫描与解耦（2026-09-06）**：通过纯函数 `_select_scan_window` 统一计算预算，消除兼容覆盖；
        粗扫推进 coverage 与 broadcast 深度视觉审计解耦，粗扫每周期推进，审计按有界 quota (<=1~2)
        消费，严禁在单次 kick 中全量阻塞审计导致滞后发散。
        `broadcast` 严格证据驱动：仅当检出真实 replay/pause 截断或强 next_prep 局部复核通过才标通过，
        `reason=none` 保持 `pending_no_exclusion` 并进入已审计待人工确认终态，严禁伪造
        `broadcast_exclusion` 或假 `precise`。
    *   **审计调度解耦（A-05，2026-09-08）**：审计改用独立 `_refine_semaphore`，不再与粗扫共享
        asyncio semaphore。粗扫 kick 时按实时 backlog 决定是否抢占审计：
        `backlog > _REFINE_PREEMPT_BACKLOG_SEC(60s)` 或审计超预算（`_BCAST_REFINE_KEEP_MAX_SEC`）
        时置 `refine_abort`，审计经 cancel_check 数秒内释放线程 semaphore；低滞后窗口内粗扫等待
        审计跑完一个批次（有界），保证审计能完整定稿（工作缓存于 audit_cache，抢占后廉价续扫）。
        旧实现审计与粗扫共享唯一 semaphore，一次审计批可让覆盖停滞 60–90s，滞后永远追不平。
    *   **回放截断边界门禁（2026-09-08）**：`classify_boundary_quality` 对 `end_by=broadcast_exclusion`
        且 `broadcast_audit=passed` 的回合免除 end_delta 的 ±3s 采样容差——回放/暂停截断是结构性修正
        （粗 OCR 出点在回放/买枪之后，视觉审计把终点截回真实交战结束，实测截断 15–65s），
        终点证据由审计本身背书；起点精修仍受 3s 容差约束。旧实现把这类正常回合全部判 invalid，
        导致 0 自动导出、全部永久 pending。
    *   **超长候选分裂（2026-09-08）**：粗 FSM 漏检 prep 横幅合并出的 >150s 候选不再整条
        `rejected_long_or_invalid`（内部真实回合全部丢失），由 `_expand_oversize_candidates`
        按 ≤150s 切块后每块独立走视觉审计，`round_key` 追加 `-sN` 去重。
    *   **审计结果永不丢失（2026-09-08）**：后台审计批超预算（`_BCAST_REFINE_KEEP_MAX_SEC`）
        中止、被粗扫抢占或抽帧异常时，已定稿回合必须随 `_publish_refine_results` 发布，
        不得随 executor 线程丢弃（实测：120s 预算中止整批 `vision_confirmed` 丢失，列表
        永久停在 `pending_lookahead`）；`refine_abort` 只中止未完成部分。发布时
        `current_dur` 以 `max(_dur, recorded_duration)` 兜底，防止主循环游标回退重扫。
    *   **在线审计存活性（2026-09-11）**：超长候选（>150s）分裂后**一轮只推进一个子块**
        （`max_media_step_sec` 非空时其余子块以 `pending` 交回队列）；分裂块门禁预取窗口
        同样受 `max_media_step_sec` 约束（旧实现一次预取 150s 门禁窗 ≈514 帧 ≈23s，
        叠加块内判定后单步 21–42s，每轮都在 20s 墙钟预算处被腰斩）；
        `audit_broadcast_rounds_with_outcomes(outcome_sink=…)` 暴露 outcome 列表：被
        `cancel_check` 中断时**已定稿的拒绝结论照常交付**、未判定候选补发 `pending`
        保持批次完整；`accepted/manual_review` 在预算耗尽时降级留队（下一轮带密扫）。
        实测同一 551.8s 候选 4 轮收敛（9.2/8.4/8.3/6.0s），此前 32 分钟内 12 次超预算、
        0 条交付。守卫：`tests/test_broadcast_audit_liveness.py`。
    *   **分裂块整段起扫（2026-09-11）**：`split_from_oversize` 固定切块没有真实 OCR 出点，
        尾部 30s 扫描看不到块中部的回合边界（实测：块内 22s 回放未被发现，切片跨两个回合）。
        现从块头整段起扫（单次仍受 18s 微步骤预算）；块内「回放后再接下一回合满钟」不再触发
        `_has_decreasing_combat_after` 硬否决（`FRESH_ROUND_CLOCK_MIN=85`），块头静态画面也不得
        触发逐帧冻结兜底。**A5 回放终点排除（2026-09-15 收口）**：`replay_segments` 是启发式
        产物（「计时器不可读」≠ 回放，实测有成片误标与 ~17s 时间戳偏差），凡**已定稿**出点
        （`end_refined` 已存在，且 `end_by ∈ {broadcast_exclusion, next_prep}` 或
        `broadcast_audit=passed` 或 `confirm_status=vision_confirmed`）一律不得被它裁早：只写
        `replay_end_exclusion_skipped=visual_end_authoritative` 留痕，不改终点。旧判据只认
        `broadcast_exclusion`，于是审计 passed 的 `next_prep` 出点仍被裁早（实测 196.25 → 185.92
        白丢 10.3s 真实交战）。未定稿路径（无 `end_refined` / 审计未 passed）语义不变 —— 那正是
        A5 要兜的「模型漏掉的实战镜头回放」。守卫：`tests/test_valorant_ocr_rounds.py`。
    *   **停止补扫尾部（2026-09-08）**：录制中停止持续分析不再立即 `cancelled`，先进入
        `stop_tail_scan`（target 冻结在停止时刻，最多 `_STOP_TAIL_MAX_WINDOWS` 窗）补扫未覆盖
        尾部后自行退出；补扫期间审计中止（refine_abort）且不再启动新审计。
        补扫窗口定向瞄准 target（单窗 `_STOP_TAIL_WINDOW_CAP_SEC=120s`），不套用 90s
        自适应预算，缩短停止收尾时长；停止路径与“停止录制并收尾”互斥：补扫仅在无收尾
        任务时生效。
    *   **弱出点候选的向前回扫取证（2026-09-15，P0）**：OCR 以 `next_combat`/`open_tail` 闭合时
        出点常比真出点晚 30–80s（赛后回放 + 买枪都很长）。尾窗只从 `end-60` 开始，真出点那次
        `combat→replay/result/non_game` 转场若早于该点就完全落在窗外，`_first_stable_exclusion`
        因「样本里先有 replay、没有 combat 前缀」认不出边界 ⇒ `reason=none` ⇒ 过晚的粗出点被
        `pending_no_exclusion` 盖成终态（切片尾部带整段回放与买枪，且此后无人再审）。现在
        **定稿前必须先做一次有界向前回扫**：`BROADCAST_AUDIT_BACKWARD_SWEEP_MAX_SEC=150s`、
        `broadcast_audit_step="backward_sweep"`，复用 `fallback_full_*` 游标、单步仍受
        `max_media_step_sec` 约束，扫到候选起点才允许盖章。回扫锚点必须取**尾窗左界**
        （`backward_sweep_anchor`）：微步骤下 `extract_start` 会漂到 `scanned_end` 附近，用它
        当起点会把已扫尾部重扫一遍（实测多花 9 个微步骤）。只对缺强证据的出点触发 ——
        `result_ts` 存在时尾窗已按 `result_ts-10` 锚定，`next_prep`/`buy_phase` 走 90s 扩窗路径，
        都不回扫。守卫：`tests/test_valorant_broadcast.py::test_weak_end_candidate_backward_sweeps_to_real_end`。
    *   **后台审计批次吞吐（2026-09-15，P1-6）**：吞吐 = 步数 × 步长 × 配额，旧口径三项全是
        `1 × 18s × 1` ⇒ 一条 150s 窗口的候选要 9 个扫描周期（10–19 分钟）才定稿，而回合约
        2 分钟一个，容量只有需求 1/5–1/8（现场表现：切片列表长期停在「待审计/待确认」）。
        现改为**有界批次**：`_BCAST_REFINE_BATCH_MAX_SEC=40s`、`_BCAST_REFINE_MAX_STEPS=3`；
        步长随滞后自适应（滞后 ≤15s 用 30s，否则 18s），配额按滞后分层（>60s→1，30–60s→2，
        ≤30s→3，且必须有「就绪候选」才放量）；是否再放一步由**实测步耗时 EMA**
        （`audit_step_elapsed_ema`，种子 12s）判断 ⇒ 慢机自动退回 1 步（= 旧行为），
        不会回到「20s 死线前抢跑下一步、内部 FFmpeg/OCR 又不可硬中断 ⇒ 持锁数分钟」的老形态。
        单步墙钟上限 `_BCAST_REFINE_STEP_MAX_SEC=20s`、抢占阈值 `_REFINE_PREEMPT_BACKLOG_SEC=60s`、
        取消交付契约（`_deliver_audit_outcomes_on_cancel`）均不变；批次兜底死线 = 批次预算 + 一步余量。
        2026-09-10 的两条硬边界也不变：在线计时器 OCR 每微步骤最多 1 个排除帧；每帧完成后持久化
        cache 游标，取消/超时后不得重扫已完成证据。守卫：
        `tests/test_broadcast_audit_batch_throughput.py`、`tests/test_continuous_analysis_guards.py`。
    *   **审计批配额历史（2026-09-08 → 2026-09-15 取代）**：早期为「每批一个候选一个微步骤」
        （`max_audit_quota=1`）以避免批次撑满 `_BCAST_REFINE_KEEP_MAX_SEC=120s` 预算被中止
        （实测 5 候选批让单窗滞后 +107s）；有界性现由步数上限 + 批次墙钟 + 步耗时 EMA 承担，
        配额只决定「一批可定稿几条」。
    *   **入点门禁：区分「有证据的否定」与「模型不确定」（2026-09-15，P1-4）**：
        门禁窗（`START_GATE_SCAN_LIMIT_SEC=15s`）里找不到稳定 combat 锚点时有**两种**成因，
        旧实现一律 `rejected_no_stable_combat_start`（终态、人工确认也不复活）⇒ 真实回合被永久
        丢弃。现按证据分流：① 窗内有连续 ≥2 帧 `replay`/`non_game`/`result`（`_start_window_evidence`，
        `_TERMINAL_LABELS`）⇒ 起点确实在回放/结算里，立即拒绝（不做扩展，省掉解说流 20s 额外抽帧）；
        ② 只有 `unknown`/`buy` 这类非终态标签 ⇒ 先把门禁窗 15s→`START_GATE_EXTENDED_SCAN_LIMIT_SEC(35s)`
        复判一次（在线=独立微步骤 `broadcast_audit_step="start_gate_extend"`；离线/收尾单发调用=`while`
        循环内就地扩窗，样本续存 `start_gate_samples`）；③ 扩窗后仍无 combat 锚点、也无结构性证据
        ⇒ 标 `broadcast_start_gate="inconclusive"`（`cache_item["start_gate_inconclusive"]`），**保留候选**：
        出点审计照常定稿（`end_by`/`end_quality` 保留审计结论），但强制 `confirm_status=pending` +
        `start_quality=coarse` + `start_review_required=True`，交付态 `manual_review` —— 自动导出路径要求
        `confirm_status==vision_confirmed`，故被挡住；人工确认后可导出（与「入点 coarse 只是起得略早」
        的既有产品规则一致）。**禁止**把「模型不确定」写成拒绝终态。守卫：
        `tests/test_valorant_broadcast.py::test_start_gate_uncertain_head_keeps_round_for_manual_review`、
        `::test_start_gate_extends_window_then_rejects_on_replay_evidence`。
    *   **直播沿优先（2026-09-15，P1-5）**：中途开分析时游标从 0 起爬（首窗强制
        `[0, MIN_CATCHUP_SEC]`），而增量窗上限只有 `MAX_CATCHUP_SEC=90s/窗`、单窗墙钟常大于
        窗口媒体（实测 OCR 0.78x 实时）⇒ 净推进可能为负、backlog 单调增长：最新回合要等整段
        历史爬完才出现。现策略：只要「已覆盖到的最右端」（coverage 账本 `max(end)`，
        `_continuous_tail_lag_sec`）落后文件尾超过 `LIVE_FIRST_MAX_TAIL_LAG_SEC=240s`，本窗就让给
        直播沿窗口 `[dur - catchup_cap, dur]`（`live_first_scan_window`），否则继续按游标回填。
        三条硬约束：① **插队窗不推进主游标**（`scan_result_container['live_first']` →
        `if not _scan_was_live_first:`）——推进等于宣称中间缺口已分析（进度假跳 100%、收尾不再补）；
        ② 窗口不连续时必须重置 OCR 跨窗状态（`_reset_ocr_runtime_for_noncontiguous_window`：
        `last_processed_ts` 只增不减会把回填窗整段过滤成「成功但零回合」，残留开回合还会把缺口
        两头拼成几千秒假回合），插队窗与插队后的第一个回填窗都要重置；③ 只对**是否已连续分析**无
        影响的路径启用：收尾 / 停止补扫（`stop_tail_scan`）传 `tail_lag_sec=None`，它们各有定向窗口
        与自己的重置（`_rs['last_processed_ts'] = _fin_start`）。完整性的兜底是既有的收尾缺口补扫
        （`uncovered_ranges_for_state` 逐片扫）——中间缺口不算「已覆盖」。首窗语义不变（先给文件头
        基线）。总开关 `LSC_VALORANT_LIVE_FIRST=0/false/off/no` 可退回旧口径。
        守卫：`tests/test_continuous_live_first_priority.py`。
    *   **官方 HUD 宽 ROI 哨兵（2026-09-10）**：赛事粗扫逐帧仅跑紧顶部 ROI，
        宽 ROI 作为包装/黑边偏移容错每 `4s` 探测一次；禁止因紧 ROI 未同时读全
        计时器+双比分而在每帧重复执行宽 ROI OCR。收尾仍可逐帧使用宽 ROI 保证证据完整。
    *   **赛事假 next_prep 出点否决（2026-09-10）**：OCR 粗出点标记为 `next_prep`
        后，视觉审计必须检查紧随其后的画面；若出点后 `8s` 内存在连续至少 `3` 帧
        `combat`，证明 OCR 把交战中的计时器/包装误读为准备阶段，必须将该出点作废并把
        后视范围从强证据的 `45s` 扩展到 `90s`/回合上限，直到找到真实
        Replay、result 或 non-game 转场。禁止对仍持续交战的 `next_prep` 无条件盖章
        `broadcast_audit=passed`。
    *   **导出/草稿门禁同源（2026-09-11）**：赛事切片「出点已定稿」的判据
        （`broadcast_audit=passed` + `end_quality=precise` + `end_review_required≠true`
        + 无 `duration_anomaly` + `end_by ∈ {next_prep, broadcast_exclusion}`）在后端
        `jianying_draft._broadcast_gate_passed` 与前端 `utils/clipExportPolicy.canExportClip`
        必须一致；出点定稿即可直接导出/入草稿（`pending` / `refining` / `vision_confirmed`
        三种会话态同等对待，`refining` 只是用户点开切片进入精修、不代表边界不可信），
        禁止因入点仍是 coarse 而必然为 true 的聚合标记
        （`broadcast_review_required` / `boundary_review_required`）把整条切片锁成
        「必须逐条人工确认才能导出」。被拒终态人工确认也不复活；未定稿出点仍需确认。
        守卫：`tests/test_broadcast_export_gate_parity.py`（两端 `_BROADCAST_VALID_END_BY` 集合相等）。
    *   **导出权威的寿命与可辨性（2026-09-11，现场 20:45 事故）**：任务态 pop 与用户导出
        相隔 1 秒时，权威会回落到可能更旧的分析 sidecar，把已定稿切片改回 `pending_lookahead`
        后按「未确认」跳过。三条硬约束：① 收尾任务态 pop 前必须 `_preserve_authority_snapshot()`
        留下 `listed_clips + rejected_round_keys + recording_id`（新 epoch / 删房清除）；
        ② 扫描通路的审计终态必须经 `_project_scan_audit_terminals()` 补进 durable 账本
        （否则 `accepted/rejected` 与收尾 sidecar 缺条目）；③ 跳过必须带结构化 `reason_code`
        （`END_NOT_FINAL` / `NEVER_AUDITED` / `NO_EXCLUSION_EVIDENCE` / `NOT_IN_AUTHORITY` / `REJECTED`），
        响应给逐条 `skipped` 明细。⚠️ `register_jianying_handlers` 必须注入三个注册表
        （`continuous_tasks` / `analysis_jobs` / `authority_snapshots`）——不注入时它们是各模块的
        空 dict，权威补全静默失效（历史上一直如此）。夹具与改前/改后对照：
        `tests/fixtures/broadcast_export_case_20260911_2045/`、`tests/test_broadcast_export_authority_lifetime.py`、
        `docs/reports/broadcast-draft-silent-drop-plan-20260911.md`。
    *   **结算横幅保留（2026-09-10）**：常规赛事候选的视觉审计若将出点从 OCR 粗边界
        向前截回至 Replay/non-game 转场首帧，须保留 `2.5s` 的 ROUND WIN/THRIFTY
        结算展示尾巴。只有“假 `next_prep` 被否决后向后延长”的候选不加此尾巴，
        避免带入真实选手席或 Replay。候选必须分别输出 `start_quality/end_quality`
        与 `start_review_required/end_review_required`，禁止只用一个聚合布尔值删除整条切片。
    *   **精修结果可靠交付（2026-09-08）**：`accepted` / `manual_review` 终态必须先
        写入 `refine_result_queue`（以 `room_id + recording_id + round_key` 幂等），再从
        `broadcast_pending_rounds` 删除；收尾 sidecar 同步持久化该队列。主循环消费并合并
        后才确认 delivery，`audit_delivery_gap != 0` 必须记录 ERROR。禁止用单个
        `scan_result_container` 或审计线程局部列表承载终态结果。
    *   **收尾状态协议（2026-09-08）**：`finalization_state` 只有
        `checkpoint_saved`（可恢复，不代表完成）、`finalizing`（后端正在执行）和
        `completed`（coverage、审计和结果交付均完成）三类业务态；退出握手采用有界等待，
        超预算必须保留 checkpoint。应用启动查询房间对应 sidecar，Workbench 必须提供
        `resume_continuous_finalization` 恢复入口，并在恢复前校验源文件、录制 epoch、时长
        未回退及 broadcast 模型契约。

### 8.7 时间线坐标系契约（进度条 / windowStart）

前端存在三套时间轴，**禁止混用**撑开可视窗口：

| 坐标系 | 典型来源 | 用途 |
| :--- | :--- | :--- |
| `preview_local` | MSE `currentTime` / `previewPositions` | 单房预览播放头 |
| `common` | `previewToCommon` / `commonMark*` | 对齐后公共轴 |
| `recording_local` | 录制文件秒、`record_started_at` 墙钟差、`recorded_duration` | 导出映射 / 分析进度 |

*   `ControlBar` / `timelineView` 计算 `windowStart`、`displayCurrent`、进度条位置时，`elapsed` **只**允许使用与播放头同一轴的时间（common 或 preview）。
*   **禁止**用 `record_started_at` 墙钟差或 `recorded_duration` 直接参与 `windowStart`（会导致录制已久、预览较晚时播放头被钳到 0%）。
*   高频播放头同步也必须遵守同一轴契约：`preview_local` 写入时间线前，单房录制轴须先经 `previewToRecordingLocal` 转换；`recording_review`（本地文件回看）则使用"文件原始 PTS + 带符号轴偏移"（`review_offset_sec`，通常为负）换算到录制轴，禁止把原始 MSE `currentTime` 覆盖回显示轴（详见 §8.8）。
*   **单房 AI 切片轴一致性（2026-09-10）**：没有 `TimelineContext` 时，只要房间正在录制或已有
    录制文件，控制栏统一显示 `recording_local`。AI 切片 `start/end`、时间线块和导出参数均保持
    录制轴；点击、拖动和播放器 seek 必须分别通过 `recordingToPreviewLocal` /
    `previewToRecordingLocal` 往返转换，禁止将录制秒直接写入 MSE `currentTime`。赛事 provisional
    候选在后台仍可能 upsert，未完成视觉审计或仍要求复核时不得直接导出；导出确认必须按
    `room_id + round_key` 重新读取最新边界，禁止提交弹窗打开时冻结的旧版本。
*   **剪映草稿终态门禁（2026-09-10）**：草稿必须等所有目标房间停止录制并取得
    最终 `output_path` 后才可生成；房间仍在录制或路径含 `_录制中` / `_in_progress`
    时返回 `recording_not_finalized`，禁止生成随后素材离线的草稿。请求 `include_clips=true`
    且实际可用切片为 0 时必须返回 `no_usable_clips`，不得将仅有整段录像轨的
    草稿伪报为切片草稿成功。已具备 `end_quality=precise` 且通过赛事视觉审计的
    候选可携带 coarse 入点进入自动草稿，但不因此放宽 MP4 自动导出门禁。

### 8.8 本地文件回看与回到直播契约（方案 A，2026-09-11 取代 2026-09-06 双通道方案）

> 旧实现（后端 `_review_streamers` + `review_session_id` + 按需 FFmpeg 转码 + 全局 2 路名额）已整体删除。
> 它用「直播流的机制」承载「本地文件回看」（`-re` 读到 EOF、每次点击新起进程、状态三方共管无单一收口），
> 直接导致「点回看卡一次、之后回不去直播」。现方案见 `docs/plans/scheme-a-local-file-review-20260911.md`。

1.  **回看 = 本地文件播放，不经后端流**：
    *   渲染进程按字节读取录制文件（`local-media:info/read` IPC + 主进程白名单/扩展名校验），
      用 `Fmp4BoxSplitter` 切成 init/media 段后直喂 `MsePlayer`。**不启动任何 FFmpeg**，
      无 review 会话/epoch/窗口/并发名额 ⇒ 不存在驱逐、EOF 常驻进程与"回不去"的残留状态。
    *   数据源：`dvr_output_path`（`.dvr.mp4` 镜像）优先，缺失时回退 `record_output_path`。
      **⚠️ 实测现状（2026-09-18 更正）**：旧表述"`dvr_output_path` 恒为空串"**不成立** ——
      `lsc/recorder/capture.py:333-359` 在 `dvr_mirror_enabled`（`lsc/config.py:213 = True`）时会预检可写并
      追加 `.dvr.mp4` 镜像，`orchestrator.py:2615` 经 `_present_dvr_mirror`（:2889，磁盘存在才返回）读回，
      定稿改名在 :2922/2930 同步。但**共享进样路径（`shared_ingest.py`）不产出镜像**，而生产默认正是共享进样
      （§3.2）⇒ 本机 `dvr_output_path` 通常为空、回看实际读 `record_output_path`；非共享路径下可以非空。
      守卫：`tests/test_dvr_mirror_and_review_removal.py`。这仍然可用：V2 主录制本身就是
      `frag_keyframe+empty_moov+default_base_moof`（moov 一次写定、边录边可解析），
      与镜像格式一致。改 V2 主输出的 `-movflags` 前必须重新评估回看与 OCR 抽帧。
    *   白名单：主进程启动读 `settings.json.output_dir`；全新环境无该文件时，前端用**后端下发的
      房间录制路径所在目录**调 `local-media:allow-root` 自举（`ensureLocalMediaRoot`）。
2.  **通道状态单一权威（前端 store）**：`uiState[roomId]` 持有
    `preview_channel / review_path / review_seek_sec / review_offset_sec / review_feeding / review_error`；
    `rooms_updated` 整表替换**禁止覆盖**，本地回看激活期间 `setRooms` 强制
    `preview_mode='recording_review'` + `preview_review_start_sec=review_offset_sec`。
    后端**不得**再引入任何 review 会话字段（`RoomSession` 已删 `active_preview_channel /
    review_session_id / review_start_sec / review_window_end_sec / preview_review_start_sec`）。
3.  **轴语义（关键）**：回看播放器喂入**文件原始 PTS**（无 `-start_at_zero` 归一化），故
    `review_offset_sec` 通常为**负值**（流基座很大）：
    `recordingAxis = reviewPlayer.currentTime + review_offset_sec`，**禁止 `Math.max(0, …)`**。
    消费方：`ControlBar/RoomCard.reviewStartSec`、`usePlayheadSampling`、`timelineViewModel`、
    `resolveReviewSeekEdge`，以及 `handleTimelineSeek/ScrubEnd/SeekByDelta/拖拽标记`
    （统一走 `reviewPlayerTimeFor(rid, 录制轴秒)` 换算）。
    **播放头 scrubOverride 也必须同轴**：`mseSeek` 进回看时写的是**录制轴**目标
    （不是调用方给的预览轴值），`usePlayheadSampling` 比较前把播放器时间换算到录制轴
    （`t + preview_review_start_sec`）。两处不同轴会让 `|t - override| < 0.35s` 的释放条件
    永不满足，播放头被钉死在进入位置（实测 9 分钟不动、画面却在前进而时间线不动）。
    对齐（`commonMode`）下的回看还要走 `recordingToCommon`，不得直接 `previewToCommon`。
4.  **预热切换**：`reviewVisible = isReviewActive && (review_feeding || 播放/暂停态)`；
    首帧到达前 live 画面保持可见，仅显示「正在准备回看…」轻提示 ⇒ 消除点击回看的黑屏空窗。
    `window.__msePlayers[roomId]` 的 `player` 指向**当前通道**播放器、`live` 恒为直播播放器；
    WebSocket 分片只投 `live`，回看数据由本地读取器直喂。
5.  **回到直播单一收口**：`enterTimelineLive` —— 回看房间执行 `exitReview`（纯前端复位）后对
    `registry[roomId].live` 调 `goLive()`；live sink 在回看期间保持运行，故**零 `enable_preview`** 回直播沿。
    `handleGoLive` 不得对回看房间提前 return；`ControlBar.goLiveDisabled` 仅
    `preview_mode==='degraded' && !is_recording` 时为真。关闭预览/删除/断开/刷新预览都必须显式 `exitReview`。
6.  **离线退化（degraded）**：主播下线或录制文件无效时只做「停直播 sink + `preview_mode='degraded'` + 广播」，
    **不启动任何文件流**；前端凭 `degraded` + 本地录制路径改走本地回看。
7.  **回看失败出口与 EOF 语义（2026-09-11 补）**：
    *   回看失败用底部「回看不可用 + 原因 + 回到直播」条，**不得**复用直播的全屏错误遮罩
      （遮罩取的是直播侧错误槽，实测显示无信息量的「预览不可用」并盖住仍在正常播放的直播画面）；
      播放器与回看源的错误都必须写进 `uiState[roomId].review_error`（只写组件本地 state 会不可见）。
    *   回看通道必须在生命周期点留日志（启动/首帧/播放器错误/源错误/读到末尾）：此前
      `debug:false` 的 `MsePlayer` 与回看源几乎不输出，故障现场无法还原。
    *   文件源读到末尾时调 `MsePlayer.markEndOfStream()`：之后缓冲不再增长属**正常结束**，
      停在末尾等待用户操作，禁止判成「直播流连接中断」或强制 seek 回缓冲起点重播
      （`_bufferStallTimeoutMs` 的 8s 饥饿判定只对直播流成立）。
8.  **禁止项**：不得恢复 `_review_streamers`/`start_recording_review` 语义（这两个 WS 消息保留为返回
    `deprecated: use local file playback` 的声明式桩）；不得让 `registry.player` 承担通道切换以外的语义；
    不得在前端为回看再引入任何需要后端复位的状态。

### 8.9 回放窗口口径：能点的范围 = 真能回放的范围（2026-09-15）

真机日志（`[Workbench] seek 283.1s 超出直播缓冲 [308.1, 465.2] → 切换到本地文件回看`）暴露的
叠加问题：设置 `timeline_replay_seconds=300` 时真实 MSE 连续缓冲只有 157s，而放大预览条把
「设置窗口」（`liveEdge − 设置时长`）整段画成可点区域 ⇒ 点在画出来的窗口内、真实缓冲外的位置被
`mseSeek` 判成缓冲外、切到本地文件回看通道，预览区一直显示「正在准备回看…」（一次普通点击白等数秒）；
条上还同时印着「回看设置 X · 实际可回放 Y」两个时长，与实际能点的范围并不一致。

1.  **放大预览条**（`computeExpandedPreviewWindow`）：左端 = `max(真实缓冲起点 buf.start,
    liveEdge − 用户设置时长)` —— 用户设置**只作上限**，绝不把未缓冲的历史画成可点区域；右端 =
    `liveEdge`（无缓冲时退化为播放位置）。指针拖动与方向键两处落点统一过 `clampSeekToRange`
    收进缓冲内侧。
2.  **`mseSeek` 边界容差**：`isWithinSeekRange`（`DVR_BUFFER_EDGE_TOLERANCE_SEC = 2s`）内的落点按
    缓冲内处理并 `clampSeekToRange` 收进缓冲内侧；分片边界/浮点误差不得再把一次普通点击推给重量级的
    回看通道。更早内容仍走本地文件回看（主时间线 hover 照旧提示「缓冲外·将从录制文件回看，可能需要加载」）。
3.  **放大预览区不再显示回放时长文案**：删掉「回看设置 {configured} · 实际可回放 {available}」及其降级
    后缀（含 `room-card__expanded-replay-info` / `expanded-unavailable` 死样式）；窗口计算不再返回
    `configuredReplaySeconds` / `availableReplaySeconds`。**主时间线**紫标/文案不变：起点 = 真实缓冲
    起点、时长 = 真实可回放量，设置承诺窗口另画一条淡虚线（`configuredStart`）。
4.  **守卫**：`tests/test_frontend_stability_guards.py::test_preview_bar_seekable_range_equals_replayable_range`、
    `lsc-electron/src/utils/timelineWindow.test.ts`（窗口口径 + `isWithinSeekRange`/`clampSeekToRange`）。
5.  **放大预览底部控制条（时间线 + 走带按键）= 同一块面板，默认向下隐藏**：合并为一块玻璃面板
    （时间线行与按键行不再各自留白/底色），默认 `translateY(100%)` + `opacity:0` +
    `pointer-events:none` 三重收口（不可见/不可点/不挡画面，卡片 `overflow:hidden` 裁掉滑出部分）；
    鼠标经过或移动滑出，静止 `EXPANDED_CONTROLS_IDLE_MS(2500ms)` 自动收起，显隐状态机统一走
    `src/hooks/useAutoHideControls.ts`（拖动时间线、画质下拉打开期间 `pinned` 钉住；键盘焦点在条内
    由 CSS `:focus-within` 兜底）。**显隐信号必须挂在 `<Card>`**（预览画面 + 控制条的公共祖先）上：
    挂在预览容器上时，指针从画面移向控制条会先触发 `pointerleave`，把条在用户伸手去点的那一刻藏掉。
6.  **「缩小为窗口播放」= 原生画中画（PiP）**：放大态控制条内，紧挨「缩小回网格」之后（顺序 =
    静音 → 缩小回网格 → 窗口播放 → 全屏 → 停止预览），与其它覆盖层玻璃按钮**同一设计语言**
    （同为 small / 圆角令牌 / 毛玻璃），差异化为：画中画图标（外框 + 右下角实心小窗，
    刻意不用 `ShrinkOutlined`/`FullscreenOutlined` 的箭头语汇）+ 文字标签「窗口播放」+ 品牌青描边
    淡青底，激活后整块转品牌色。状态机在 `src/hooks/usePictureInPicture.ts`：
    **画中画是 document 级单例**，故状态按 `document.pictureInPictureElement === 本房 video` 判定、
    监听 document 的 `enter/leavepictureinpicture`（绑在 video 上会在播放器重建后失效），
    取的是**当前通道**的 `registry.player.videoElement`（回看时跟随回看播放器）；
    卡片卸载时若本房仍在小窗里必须 `exitPictureInPicture()` 收口。进入成功后**顺带收起区域放大**
    （一次点击 = 缩小 + 窗口播放，避免同一路画面在卡片与小窗里各播一份）；`requestPictureInPicture()`
    需要用户手势且视频须已有画面，失败必须提示用户而不是静默。守卫：
    `tests/test_frontend_stability_guards.py::test_window_playback_button_uses_native_pip`、
    夹具 `lsc-electron/src/hooks/usePictureInPicture.test.ts`。

---

## 9. 版本检测与更新机制

LSC 实现了**手动触发的轻量更新检测**，通过直接调用 GitHub API 比较版本号，无需 `electron-updater`。

*   **监测仓库**：[https://github.com/Lawrence7y/LSC](https://github.com/Lawrence7y/LSC)
*   **API 端点**：`https://api.github.com/repos/Lawrence7y/LSC/releases/latest`

### 9.1 实现架构

```
[设置页 "检查更新" 按钮]
        │
        │ ipcRenderer.invoke('check-for-update')
        ▼
[electron/main.ts — registerWindowIpc()]
        │
        │ Node.js https.request (User-Agent: LSC-App/x.x.x)
        ▼
[api.github.com/repos/Lawrence7y/LSC/releases/latest]
        │
        │ 返回 release.tag_name (e.g. "v1.2.0")
        ▼
[compareVersions(localVersion, remoteVersion)]
        │
        ├── 有新版本 → send('update-status', { type: 'available', version, releaseUrl })
        ├── 已最新   → send('update-status', { type: 'not-available', version })
        └── 出错     → send('update-status', { type: 'error', message })
```

### 9.2 关键实现细节

*   **触发方式**：纯手动——用户在设置页点击"检查更新"按钮。应用启动时**不**自动检测，避免拖慢启动速度或消耗流量。
*   **版本比较**：`compareVersions(local, remote)` 将版本号（去除前缀 `v`）拆分为 `[major, minor, patch]` 三元组逐段比较，支持标准 semver 格式（`v1.2.3` / `1.2.3`）。
*   **结果缓存**：`_lastUpdateCheck` 缓存最近一次检测结果（TTL = **5 分钟**），同一会话内短时间多次点击直接命中缓存，避免频繁触发 GitHub API 限流（未认证 IP 限速 60 次/小时）。
*   **超时保护**：HTTP 请求超时 **10 秒**（`timeout: 10000`）。超时时 `req.destroy()` 中断连接，向前端推送友好中文错误提示。
*   **网络错误分类**：
    *   `ENOTFOUND` → "无法连接到 GitHub，请检查网络连接"
    *   HTTP 403/429 → "GitHub API 请求过于频繁，请稍后重试"
    *   HTTP 404 → "未找到发布版本（仓库可能尚未发布 Release）"
    *   超时 → "检查更新超时（可能是网络问题或 GitHub 访问受限），请稍后重试"
*   **下载方式**：发现新版本后，"前往下载"按钮调用 `shell.openExternal(releaseUrl)` 跳转浏览器打开对应 GitHub Release 页，由用户手动下载安装包。**不实现自动下载/自动安装**，避免未签名安装包触发系统安全拦截。

### 9.3 WebSocket 状态消息格式

持续分析状态补充约束：`continuous_analysis_status` / `get_continuous_analysis_status_response`
必须携带 `phase` 与 `finalization_state`；`phase=checkpoint_saved` 只表示已保存检查点，
不得渲染为“已完成”。可观测字段 `audit_terminal_total`、`audit_delivered_total`、
`audit_delivery_gap`、`pending_queue_depth`、`refine_result_queue_depth` 用于对账。

主进程通过 `mainWindow.webContents.send('update-status', payload)` 推送更新状态，preload.ts 通过 `onUpdateStatus` 回调转发到 React 组件：

| `type` | 附加字段 | 含义 |
| :--- | :--- | :--- |
| `checking` | — | 正在向 GitHub API 发起请求 |
| `available` | `version`, `releaseUrl`, `releaseNotes`, `assets` | 发现新版本 |
| `not-available` | `version` | 已是最新版本 |
| `error` | `message` | 检测失败，附带中文错误原因 |

### 9.4 涉及文件

| 文件 | 作用 |
| :--- | :--- |
| [`electron/main.ts`](file:///d:/Project/直播切片多人/lsc-electron/electron/main.ts) | `fetchGitHubLatestRelease()`、`compareVersions()`、三个 IPC handler |
| [`electron/preload.ts`](file:///d:/Project/直播切片多人/lsc-electron/electron/preload.ts) | `checkForUpdate`、`downloadUpdate`、`onUpdateStatus` 等 IPC 桥接 |
| [`src/pages/Settings/index.tsx`](file:///d:/Project/直播切片多人/lsc-electron/src/pages/Settings/index.tsx) | "关于"卡片内的检查更新 UI + 状态展示 |

### 9.5 核心实现代码与算法逻辑

#### 9.5.1 API 请求构造 (`main.ts`)
使用 Node.js 原生 `https` 发起 GET 请求以保证打包后体积最小，并显式配置 `User-Agent` 与 `Accept` 头，避免由于空 User-Agent 遭到 GitHub CDN 拒绝访问：
```typescript
const options = {
  hostname: 'api.github.com',
  path: '/repos/Lawrence7y/LSC/releases/latest',
  method: 'GET',
  headers: {
    'User-Agent': `LSC-App/${app.getVersion()}`,
    'Accept': 'application/vnd.github+json',
  },
  timeout: 10000, // 10秒超时
}
```

#### 9.5.2 Semver 版本号比对算法 (`main.ts`)
通过过滤掉非数字符号和 `v` 前缀，使用三元组 `[major, minor, patch]` 逐位进行数值比较：
```typescript
function compareVersions(local: string, remote: string): number {
  const normalize = (v: string) => v.replace(/^v/, '').split('.').map(Number)
  const [la, lb, lc] = normalize(local)
  const [ra, rb, rc] = normalize(remote)
  if (ra !== la) return ra > la ? 1 : -1
  if (rb !== lb) return rb > lb ? 1 : -1
  if (rc !== lc) return rc > lc ? 1 : -1
  return 0
}
```

#### 9.5.3 5分钟短周期内存防抖缓存 (`main.ts`)
使用全局变量记录上一次请求的时间戳，避免快速重复点击产生大量无用 GitHub 请求被限制 IP：
```typescript
let _lastUpdateCheck: { time: number; result: object } | null = null
const _UPDATE_CACHE_MS = 5 * 60 * 1000 // 5分钟

// check-for-update 内部判断：
if (_lastUpdateCheck && Date.now() - _lastUpdateCheck.time < _UPDATE_CACHE_MS) {
  mainWindow.webContents.send('update-status', _lastUpdateCheck.result)
  return { success: true }
}
```

---

## 10. 运行与构建命令指南

### 10.1 依赖安装

```bash
# Python 依赖安装
pip install -r requirements.txt

# Electron 前端依赖安装
cd lsc-electron && npm install
```

### 10.2 开发启动方式

1.  **纯 Python 后端开发调试**（无 GUI，仅启动 WebSocket 服务与 RoomOrchestrator 编排线程）：
    ```bash
    cd python-backend && python main.py
    ```
2.  **前端 Vite 开发服务独立启动** (无 Electron 壳，常用于纯 UI 页面调整)：
    ```bash
    cd lsc-electron && npx vite --config vite.dev.config.ts
    ```
3.  **Electron 开发模式** (一键拉起后端与前端)：
    ```bash
    cd lsc-electron && npm run dev
    ```

### 10.3 打包构建系统

Electron 应用使用 `electron-builder` 进行打包：
*   **PowerShell 自动化打包**（首选，带状态提示与编码净化）：
    ```powershell
    cd lsc-electron
    .\build-installer.ps1
    ```
*   **生产构建三步命令**：
    ```bash
    npx tsc --noEmit
    npx vite build
    npx electron-builder
    ```

#### 10.3.1 打包资源路径映射规则

生产环境下，Electron 使用 `asar` 格式归档。资源提取和 Python 后端运行路径必须严格遵守以下条件：
*   `lsc/`、`python-backend/` 和 `scripts/` 打入 `extraResources`。
*   路径检测判断：
    ```typescript
    const isPackaged = process.resourcesPath !== undefined;
    const backendDir = isPackaged
      ? path.join(process.resourcesPath, 'python-backend')
      : path.join(__dirname, '../../../python-backend');
    ```
*   HTML 入口加载判定（2026-09-24 更正：实际实现**不分支** isPackaged，两条路径都解析到同一个 `__dirname/../../dist/index.html`；打包后 `__dirname` 已在 app.asar 内，与旧文档的 `resourcesPath/app.asar/...` 写法等价但只有一处事实源）：
    ```typescript
    mainWindow.loadFile(path.join(__dirname, '../../dist/index.html'));
    ```

#### 10.3.2 依赖安装后下载机制（运行时下载）

为减小安装包体积（从 ~530MB 降至 ~60-80MB），Python 依赖和 FFmpeg 改为首次启动时下载：

*   **安装包内容**：仅包含 Electron 壳 + Python 嵌入版（~15MB）+ lsc/python-backend/scripts 源码
*   **运行时下载**：首次启动时通过 `dependency_manager.py` 检测并安装缺失依赖：
    1.  Python 核心依赖（numpy、websockets、psutil）— **启动门禁只要求这一层**
    2.  AI/OCR 组件（Pillow、rapidocr-onnxruntime、opencv-python-headless）— **可选**；
        缺省时后端以降级模式启动，仅分析功能不可用（2026-11-03，BUG-01）
    3.  FFmpeg + FFprobe — 约 170MB
*   **已移除的无用依赖**：`torch` / `faster-whisper` / `open-clip-torch` 运行时零导入
    （`import torch|faster_whisper|open_clip` 在 `lsc/` 与 `python-backend/` 命中数为 0），
    2026-11-03 从 `requirements-ai.txt`、启动门禁与打包脚本中删除。训练脚本
    `scripts/valorant_vision/` 仍需 torch，那是离线工具，不进运行时。
*   **Python 版本**：`requires-python = ">=3.10"`，**不设上界**。2026-11-03 在 CPython
    3.13.15 上实测：全部 AI 依赖可安装并导入，全量 pytest 2306 passed / 0 failed，
    因此推翻了「rapidocr-onnxruntime 没有 3.13 发行版」的旧假设。
*   **失败原因分类**：`classify_pip_failure()` 归为 `python_version` /
    `no_matching_distribution` / `network` / `disk_space` / `permission` / `unknown`，
    经 `_emit_error(reason=, hint=)` 上报，主进程 `dependencyErrorMessage()` 按类给提示。
    旧实现所有失败都写死「请检查网络」，而版本不兼容时用户照着提示永远修不好。
*   **下载流程**：
    1.  Electron 主进程调用 `checkDependencies()` 检测依赖状态
    2. 缺失时自动启动 `installDependencies()`，通过 `dependency-progress` IPC 事件报告进度
    3. 前端 `SplashScreen` 组件显示实时进度（总进度条 + 各阶段状态）
    4. 安装完成后自动启动 Python 后端
*   **「跳过」（BUG-01 修复）**：启动页「跳过（仅分析功能不可用）」经 IPC
    `start-degraded-backend` → 主进程 `startBackendAfterSkip()`。**只有核心依赖 + FFmpeg
    就绪时才真的 `spawnBackend()`**；否则留在启动页如实说明缺什么。旧实现只收起遮罩、
    后端根本没启动，用户看到的是「无法连接到后端服务」——「部分功能不可用」实际是全部不可用。
*   **快速通道**：`hasRequiredRuntimeFiles()` 的可执行文件名必须按平台判断
    （Windows `ffmpeg.exe`，其他平台 `ffmpeg`）。旧实现硬编码 `ffmpeg.exe`，
    非 Windows 平台**永远走不了快速通道**。
*   **相关文件**：
    *   `python-backend/dependency_manager.py` — 依赖检测与安装核心模块
    *   `lsc-electron/electron/main.ts` — `checkDependencies` / `installDependencies` / `ensureDependenciesThenStartBackend` / `startBackendAfterSkip`
    *   `lsc-electron/src/pages/SplashScreen/` — 前端启动/安装进度页
    *   `lsc-electron/scripts/prep-bundle.ps1` — 仅下载 Python 嵌入版（不再打包依赖和 FFmpeg）

## 11. 安全防御与防御性工程设计

为防止在后续代码修改中引入安全漏洞或引发进程崩溃，系统实现了一整套防御性策略：

### 11.1 文件系统安全屏障 (`_isSafePath`)

主进程在执行 `open-path` (打开文件) 和 `show-item-in-folder` (在资源管理器中定位文件) 时，必须强制调用安全沙箱检验函数 `_isSafePath(p)`。任何文件操作修改必须通过该防线：
1.  **路径白名单**：目标路径解析 (`path.resolve`) 后的根目录必须在允许的范围内：
    *   Electron 数据目录：`app.getPath('userData')`
    *   用户家目录下的 LSC 目录：`~/LSC`
2.  **可执行黑名单**：严禁打开包含可执行后缀的文件，防范 RCE（远程代码执行）漏洞。黑名单为：
    `['.exe', '.bat', '.ps1', '.cmd', '.vbs', '.scr']`。

### 11.2 子进程运行安全设计

*   **进程环境变量白名单**：启动 Python 后端子进程时，严禁污染或直接透传全部父进程环境变量。只透传精简的安全环境变量：
    `PATH`、`USERPROFILE`、`APPDATA`、`LOCALAPPDATA`、`TEMP`、`TMP`、`HOME`、`SYSTEMROOT`、`PATHEXT`、`PYTHONUNBUFFERED=1`（另加 `LSC_*` 必要项）。⚠️ `PYTHONPATH` **不在**白名单内——后端 spawn 仅注入打包 runtime packages 目录，禁止透传父进程 `PYTHONPATH`（防止环境变量注入恶意 Python 模块路径）。**文档化例外**：`getDependencyEnv()`（Electron 主进程的依赖安装子进程）为完成 pip/git/FFmpeg 下载需继承用户完整环境（代理/PATH 等），由主进程直接发起、不触达后端运行时，风险接受。
*   **非阻塞管道防死锁**：在 MSE 转码或录制捕获子进程读取数据时，必须对 stdout/stderr 描述符调用 `_set_stream_nonblocking()`（POSIX 下使用 `fcntl` 接口设置 `O_NONBLOCK`）。**Windows 下读侧保持阻塞 no-op**（实测非阻塞 fd 上 `BufferedReader.readline` 无数据时返回 `b''`，会把逐行迭代误判为 EOF 提前退出读线程，导致管道积压）；写侧（共享进样 stdin）由 `shared_ingest` 的 `_write_all` 捕获 `BlockingIOError` / `write() → None` 并重试至 deadline（`_WRITE_RETRY_INTERVAL_SEC`）——**deadline 保护在 POSIX（非阻塞写）上生效；Windows 的 stdin 为阻塞写，单次 write 可超过 deadline，依赖下游 `_RECORDING_OVERFLOW_SEC` 队列溢出强杀兜底**。瞬时背压重试不得把 BlockingIOError 抛给写循环（会误杀健康录制 sink）。
*   **Windows 权限防御**：后端可写目录已统一指向 userData（`LSC_DATA_DIR`），`detached` 恒为 `false` 使后端跟随 Electron 生命周期（防孤儿分析进程），不再依赖 detached 绕过 WinError 5。

### 11.3 崩溃容错与日志滚动体系

*   **未处理异常捕获**：后端入口 `main.py` 安装了 `sys.excepthook`（含 `threading.excepthook`），任何后台线程或主线程发生的未捕获异常，都会完整格式化 traceback 写入日志，防止服务瞬时悄无声息崩溃退出。
*   **Qt 消息重定向**：~~`qInstallMessageHandler`~~ —— 系统已全面迁离 PySide6（python-backend 无 Qt 导入），该条不再适用。
*   **日志轮转机制**：日志文件大小限制为 **2MB**，最大备份数为 **5个**，采用 `RotatingFileHandler` 滚动覆盖（另带 gzip 压缩），确保不会因长期挂机导致磁盘爆满。
*   **优雅停机保护**（2026-08 子系统审查核实：`stop.signal` 信号文件机制已不存在，以下为当前实际实现）：
    *   **父进程存活 watchdog**：Electron 以 `LSC_PARENT_PID` 环境变量注入后端；`main.py` 主循环轮询父进程存活，父进程退出即触发 `stop()`（flush rooms.json 未落盘写入 + 正常停 FFmpeg）。Electron 侧 `killBackendAndWait` 优雅退出等待 **5s**、`restart-backend` 路径 **8s**（2026-09-24 更正：旧文档的"≤4s"已不符）；Windows 上**先** `taskkill /T /F` 再轮询等待（比"先等再强杀"更稳，但顺序与旧文档相反）。
    *   POSIX 环境下先发 `SIGTERM`，如果 3 秒内未退出再调度 `SIGKILL`，采用非阻塞的轮询检测，防止同步忙等待阻塞 Electron UI 主线程。
    *   导出取消/录制停止等强杀 FFmpeg 的统一入口为 `lsc/utils/process_launcher.py: kill_process_tree()`（Windows `taskkill /T /F`；POSIX `SIGTERM → 3s → SIGKILL`），禁止直接 `proc.kill()`。
*   **WS 慢客户端剔除契约**（2026-09-01 22:56 全房断流事故后收紧）：`server.py` 广播单次 send 超时（2s）**只记录变慢起点，禁止踢人**；持续慢超过 **15s** 才剔除，发送成功即清除标记，硬异常（连接已关）立即剔除。渲染进程单次卡顿（React 大快照重渲染/GC）曾致唯一客户端被 1s 超时踢出 → 全部房间预览同时停滞且恢复失败。
*   **主动重连整链禁止占用编排线程**：`_do_proactive_reconnect`（URL 过期主动刷新）的**停止段 + 重启段**（停止旧进样 ≈16s、URL 刷新 + FFmpeg 首帧探测可达 10-30s）必须整体投递 `self._worker_pool` 并内部以 `_run_in_background=True` 执行，与常规重连线程路径一致；编排线程内联执行会冻结全部 `orchestrator.call`（含预览恢复）直至 10s 超时。2026-09-24 修复：此前停止段是内联的（最坏 ~16s 冻结）。V2 监督恢复的 `recover` 回调同样传 `_background=True`（`run_recovery` 在调用方线程同步执行回调）。
*   **subprocess 文本模式强制 UTF-8**：`hidden_run_kwargs` 对 text 模式自动注入 `encoding="utf-8", errors="replace"`；绕过该 helper 的 `subprocess.run(text=True)` 调用必须显式传 encoding，否则中文 Windows GBK locale 下 `_readerthread` 抛 `UnicodeDecodeError` 且 `communicate()` 拿不到输出。

### 11.4 错误处理与异常捕获规范

> [!IMPORTANT]
> 本节为 2026-07-05 错误处理全面审查后确立的规范。所有新增代码必须遵守。

#### 核心原则

1.  **禁止静默吞异常**：`except Exception: pass` 是**禁止**的，除非是资源清理路径（如 `streamer.stop()`），且必须添加 `_log.debug` 日志。
2.  **禁止 `assert` 用于运行时校验**：`assert` 在 Python `-O` 模式下会被移除。运行时类型检查必须使用显式 `if` + `raise ValueError` 或返回错误结果。
3.  **异常分类捕获**：避免过宽的 `except Exception`。应优先捕获具体异常类型（如 `HTTPError`、`OSError`、`JSONDecodeError`），对可区分的错误给出精确提示。

#### 日志级别规范

| 级别 | 适用场景 | 示例 |
| :--- | :--- | :--- |
| `DEBUG` | 高频消息、清理路径异常、可忽略的失败 | `streamer.stop()` 失败、进度回调异常 |
| `INFO` | 业务关键节点、重连尝试 | 房间添加、录制启动、MSE 重连尝试 N/M |
| `WARNING` | 可恢复异常、配置回退、降级操作 | settings.json 损坏回退默认值、API 超时 |
| `ERROR` | 不可恢复异常、handler 崩溃（需 traceback 时加 `exc_info=True`） | 保存设置失败、MSE 重连耗尽 |

#### import 规范

*   **统一顶部 import**：标准库 `import`（如 `subprocess`、`json`、`os`）必须在文件顶部统一导入。禁止在函数内使用局部 `import` 来规避命名问题——这正是 `handle_check_dependencies` P0 BUG 的根因。
*   **例外**：重量级或可能不可用的第三方库（如 `numpy`、`PySide6`）可以延迟到函数内 import，但必须在文档中注明原因。

#### WebSocket Handler 错误响应

*   handler 抛异常时，`server.py` 自动发送 `{success: False, error: str(e)}` 响应。
*   对于可预见的错误（如磁盘满、权限不足），handler 应主动 try/except 并通过 `humanize_error()` 转化为友好提示：
    ```python
    try:
        save_settings(data)
    except OSError as exc:
        _log.error("保存设置失败: %s", exc)
        return {'success': False, 'error': humanize_error(str(exc))}
    ```

#### 错误友好化系统 (`lsc/utils/error_messages.py`)

*   `humanize_error(raw)` — 将原始错误字符串映射为中文友好提示。
*   `is_recoverable_error(raw)` — 判断是否值得自动重连（网络抖动=True，权限/磁盘=False）。
*   `_PRESERVE_RAW_PATTERNS` — 权限/磁盘类错误，追加原始信息便于定位路径。
*   **中文 Windows 错误覆盖**：正则必须同时覆盖中英文错误信息（如 "磁盘空间不足" / "disk full"、"连接超时" / "Connection timed out"）。

#### MSE 重连控制流

*   `_on_mse_error` 采用 **while 循环**（非递归）实现重连控制，避免异步递归控制流难以推理。
*   最大重连次数 `_MSE_MAX_RECONNECT = 3`，指数退避 `2s → 4s → 8s`（上限 30s）。
*   on_error 回调仍可调用 `_on_mse_error`，但首次进入即开始循环，不形成递归链。

#### 前端通知策略

*   窗口聚焦时跳过非关键通知（如"录制已开始"）。
*   **关键错误事件**（`clip_failed`、`recording_started` 失败、`room_connect_finished` 失败、`reconnect_failed`、导出提交失败的 `export_clip*_response`）始终通知，即使窗口聚焦。
*   MSE segment watchdog：前端检测到预览流超过 10s 无数据时自动触发 WebSocket 重连。
*   持续分析 `continuous_highlights.mapping_fallback === true` 时须 toast 提示副房映射失败。

### 11.5 已知死代码 / 冗余实现清单（2026-08 全子系统审查）

> [!WARNING]
> 以下条目经代码交叉验证确认：**仅测试引用或已被覆盖注册，永不进入生产运行路径**。清理前须先删除/迁移其测试用例；新代码禁止复用或依赖这些符号。

| 符号 / 位置 | 状态 | 说明 |
| :--- | :--- | :--- |
| ~~`audio_aligner.py: align_rooms`~~ | ✅ **已删除（2026-09-18）** | 从录制文件提音频的路径，业务全走预览流 `align_audio_map`（见 §5.3）。连同 `extract_audio_pcm`、`_is_network_source` 与三个专属常量一并移除，测试同步删除 6 条。 |
| ~~`core/services/mse_sender.py: MseSender`~~ | ✅ **已删除（2026-09-18）** | 96 行。生产 MSE 走二进制帧（`python-backend/mse_ws_frames.py` + `broadcast_bytes`），该类只被自己的测试引用。 |
| ~~`core/services/export_service.py: ExportService`~~ | ✅ **已删除（2026-09-18）** | 449 行。真实导出统一走 `export_handlers` 的 asyncio 全局队列。同批把 `lsc/core/__init__.py` 收敛为纯包声明（它 re-export 的 8 个名字全仓 `from lsc.core import X` 命中数为 0）。 |
| ~~`utils/cancellable_ffmpeg.py: CancellableFFmpeg`~~ | ✅ **已删除（2026-09-18）** | 93 行。产品导出仍用裸 `subprocess.Popen` + 自绘 watchdog。**同文件的 `FFmpegCancelled` 是活异常类型**（`frame_provider.py` / `valorant_broadcast.py` / `valorant_ocr_rounds.py` 均在抛），模块保留。 |
| ~~`utils/error_stats.py: ErrorStats`~~ | ✅ **已删除（2026-09-18）** | 106 行预留模块，零业务调用。 |
| ~~`core/services/frame_capture.py`~~ | ✅ **已删除（2026-09-18）** | 262 行，**原清单未收录**：`FrameCaptureWorker` 生产零 import，仅 `test_resource_caps.py` 一条用例引用。 |
| ~~`analyzer/valorant_observer_scoreboard.py`~~ | ✅ **已删除（2026-09-18）** | 224 行，**原清单未收录**：生产零 import，仅自身测试文件引用。 |
| ~~`analyzer/sound_detector.py`~~ | ✅ **已删除（2026-09-18）** | 299 行。生产零引用；唯一"引用"是 `test_continuous_analysis_guards.py` 里一条把它当文本读的用例 + 一条直接测其私有函数的用例，两条一并删除。 |
| `analyzer/generic_plugin.py: scan_window` | 恒返回空 | 只更新扫描游标，持续分析主路径不再使用。⚠️ 原清单把 `scene_analysis` 与 `sound_detector` 并列为"遗留分支（约 900 行）"，**其中 `scene_analysis` 的判断是错的**：它有 14 处生产引用（`generic_plugin.py:32` 与 `room_handler.py:1428/3807/3811` 的兼容包装），**不得删除**（实测覆盖率仅 6%，是覆盖问题不是死活问题）。 |
| ~~`room_handler.py` 的 `start_continuous_analysis` / `stop_continuous_analysis` 等 8 个覆盖死 handler~~ | **条目已失效（2026-09-05 核实）** | `server.on()` 现对重复注册抛 `ValueError`（server.py:102-108），覆盖注册在语义上已不可能；相关 handler 已全部迁至子模块（analysis/alignment/recording/export/timeline/jianying_handlers），room_handler 内 41 个 `@server.on` 无重复。 |
| `export_handlers._deferred_export_jobs` | **条目已失效** | 队列现位于 `room_handler.py`（`_deferred_export_jobs`），有活的生产者与消费者 `_flush_deferred_exports`（逐项容错：单项异常上报失败并回滚去重标记，不丢剩余任务）。2026-09-18 复核：:556 定义、:7517 入队、:7590/:7598 消费、:7636 回队，**确为活代码**。 |

**另注（文档≠代码，均已在上文相关章节标注）**：`stop.signal` 优雅停机机制不存在（实为 `LSC_PARENT_PID` watchdog，§11.3）；`PYTHONPATH` 已移出环境白名单（§11.2）；`output_dir` 默认值已全仓统一为 `~/LSC/output`（8 处默认实测一致，`~/LSC/recordings` 仅存在于过期文档自述）；WS 端口除 `9876`（main.py）/ `19876`（server.py 类默认）外还有**第三个引导入口** `python-backend/start.py`（§2.2）。

---

## 12. 交互设计与辅助特性

### 12.0 工作台预览交互约束

*   **放大 / 全屏预览**：可启用原生 `<video controls>` 与底部渐变栏静音按钮；**不要**再叠加自定义右侧竖向音量滑块（已从 `RoomCard.tsx` 移除）。
*   多房间卡片静音仍用底部工具栏 / 全局静音（快捷键 `m`）。

### 12.1 全局快捷键约束表 (`useKeyboardShortcuts.ts`)

为了提升多视角的剪辑效率，系统注册了键盘快捷键：
*   **焦点判定原则**：当输入焦点在 `input`、`textarea` 或 `select` 等交互控件上时，必须被自动拦截释放，避免用户打字搜索时误触发切片操作（Ctrl+1/2 页面导航及 F5 刷新不受此限制）。
*   **无修饰键约束**：未声明 Ctrl 的快捷键（如 `i`/`o`/`m`/`f`/空格）**必须**在 Ctrl/Cmd 组合按下时失效——否则 Ctrl+F（浏览器查找）、Ctrl+O（打开文件）等系统快捷键会被误触发（`matchesShortcut` 将 `ctrl === undefined` 视为「必须无修饰键」）。
*   **快捷键对照表**：

| 功能 | 快捷键 | 动作 ID |
| :--- | :--- | :--- |
| **切换页面：工作台** | `Ctrl + 1` | `page:workbench` |
| **切换页面：设置** | `Ctrl + 2` | `page:settings` |
| **播放 / 暂停** | `Space` (空格) | `play:toggle` |
| **标记时间轴入点** | `i` | `mark:in` |
| **标记时间轴出点** | `o` | `mark:out` |
| **切换当前录制状态** | `r` | `record:toggle` |
| **静音 / 取消静音** | `m` | `mute:toggle` |
| **全屏预览** | `f` | `fullscreen` |
| **一键批量启动录制** | `Ctrl + r` | `batch:record` |
| **一键批量停止录制** | `Ctrl + Shift + r` | `batch:stop` |
| **多房间卡片全选** | `Ctrl + Shift + A` | `select:all` |
| **触发当前导出** | `Ctrl + e` | `export:clip` |
| **刷新页面** | `F5` | `page:reload` |

---

## 13. 开发者常用维护指令清单

### 13.1 Python 测试与代码检查
```bash
# 执行完整测试套件（测试时需在 CI/本地设置 QT_QPA_PLATFORM=offscreen）
pytest -v

# 覆盖率口径 = CI 同源（lsc + python-backend 一起测，地板 55%）
pytest -v --cov=lsc --cov=python-backend --cov-report=term --cov-fail-under=55

# Ruff 代码静态检查（口径 = CI 阻塞项：lsc / python-backend / tests 三处）
ruff check lsc/ python-backend/ tests/

# Mypy 静态类型校验（CI 中仍为 advisory，未阻塞）
mypy --show-error-codes
```

> ⚠️ `ruff format --check` **不是**门禁项，也不应加回：本仓库从未被 ruff format 过，
> 实测 `lsc/core` / `lsc/analyzer` / `python-backend/handlers` 三处共 36/43 个文件会被重排。
> `core-guard.yml` 里曾有一条该检查，自写入起恒红（2026-11-03 移除）。要引入必须先单独提一次
> 全量格式化 commit。

> 本地跑这两条与 CI 必须同版本：`ruff==0.15.16`、`mypy==2.1.0`（四处钉死：
> `ci.yml`、`core-guard.yml`、`.pre-commit-config.yaml`、本地）。mypy 的存量债务以
> `pyproject.toml` 的"模块 × 错误码"棘轮豁免，**新代码不在豁免名单内**；
> 清完一种就把该码从豁免里删掉。

### 13.2 前端类型与测试检查
```bash
# 包管理器只允许 npm（pnpm 锁文件已于 2026-11-03 删除，D-11）
npm ci

# 静态类型非编译校验（两个工程都要过）
npx tsc --noEmit
npx tsc --noEmit --project tsconfig.electron.json

# 前端单测 + 守卫（CI 的 frontend-tests job 跑的就是这条，ubuntu/windows 双矩阵）
npm test
```

> `src/i18n/coverage.test.ts` 是硬约束：源码里每个中文 `t('…')` 文案都必须在
> `en.part.*.ts` 里有键，否则英文界面会漏出中文。**新增文案必须同时补词典**。
> （2026-11-03 起该守卫真正在 CI 执行：`frontend-tests` job 此前声称存在但实际未写入
> `ci.yml`，557 条用例从不运行。）

### 13.3 E2E 验证工具（`tools/e2e/`）

| 脚本 | 用途 |
| :--- | :--- |
| `make_test_streams.py` | 生成 N 路「已知偏移」本地 HLS 测试流并起 HTTP 服务 |
| `measure_clip_offset.py` | 音频互相关测同组切片残余偏移，超阈值退出码 1 |
| `sample_cpu.py` | 按进程类别采样 CPU / RSS，用于优化前后对比 |

本地测试流走回环地址，会被 SSRF 防线拦下。**用放行开关，不要用 nip.io 绕过**：

```bash
LSC_DEV_ALLOW_PRIVATE_URLS=1 npm run dev
```

该开关**只在非打包构建生效**：Electron 主进程向后端注入 `LSC_PACKAGED`（取 `app.isPackaged`），
打包版一律忽略。实现 `lsc/platforms/url_policy.py::dev_private_urls_allowed`；
守卫 `tests/test_platform_url_policy.py::TestDevPrivateUrlEscapeHatch`。
`tools/e2e/` **不打包**（`build.extraResources` 未映射它）。

### 13.4 本地调试与日志定位
*   **前端渲染进程控制台**：`Ctrl + Shift + I` 唤出 Chrome DevTools。
*   **本地日志存储绝对路径**：
    *   Windows 后端：`%APPDATA%\lsc-electron\logs\backend.log` 滚动日志。
    *   主进程与日志记录器：`%APPDATA%\lsc-electron\logs\debug.log`。
