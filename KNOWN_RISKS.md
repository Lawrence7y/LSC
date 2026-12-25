# KNOWN_RISKS.md — 项目已知隐患与外部兼容风险台账

> 本文档专门记录**尚未演变为线上故障、但已在源码或依赖层面识别出的技术隐患、外部软件版本兼容边界与远期风险**。
>
> - 已发生的真实故障与复盘归档在 `docs/incidents/`；
> - 架构约束与开发规范见 [CLAUDE.md](./CLAUDE.md)；
> - 凡属「推断 / 待实测」的内容必须显式标注，不得与已验证事实混写。

---

## 风险总览

| 编号 | 模块 | 隐患标题 | 性质 | 严重度 | 状态 | 登记日期 |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: |
| [RISK-001](#risk-001-剪映草稿模板写死固定-draft_id--id存在多草稿索引冲突隐患) | 剪映草稿导出 | `pyJianYingDraft` 模板写死固定 `draft_id` / `id`，连续生成多草稿存在冲突隐患 | 代码级隐患（已核实） | 中 | 已修复（v1.7.0） | 2026-12-25 |
| [RISK-002](#risk-002-剪映专业版未来高版本可能取消对明文-59-草稿格式的向下兼容) | 剪映草稿导出 | 剪映未来更高版本（12.x+）可能取消对明文旧版 `draft_content.json` 的向下兼容 | 外部生态远期风险 | 中 | 已加固 / 观察中（v1.7.0） | 2026-12-25 |
| [RISK-003](#risk-003-剪映运行中生成草稿不会自动刷新列表未写-root_meta_infojson) | 剪映草稿导出 | 新生成草稿不更新 `root_meta_info.json`，剪映打开状态下列表不实时刷新 | 已知设计边界 | 低 | 已接受（文案提示） | 2026-12-25 |
| [RISK-004](#risk-004-录制停滞原地恢复清零重连计数且不重置停滞计数引发每-9s-一次的永久重连风暴) | 共享进样 / 编排 | 录制停滞原地恢复清零 `reconnect_attempts` 且不复位停滞计数，引发每 9s 一次的永久重连风暴（日志已实证） | 代码级隐患（已核实） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-005](#risk-005-mseplayer-缓冲区间断裂且播放头钉死旧-range-末端时trim-与-stall-恢复全失效) | 前端 MSE 播放器 | 缓冲区间断裂且播放头钉死旧 range 末端时，trim 与 stall 恢复全失效（日志实证 308.5s 冻结 + 真机复现） | 代码级隐患（已实证复现） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-006](#risk-006-orchestratorcall-10s-超时后延迟执行致副作用分裂且-_broadcast_rooms-异常逃逸事件循环) | 编排 / 桥接 | `Orchestrator.call()` 10s 超时后延迟执行致副作用分裂，且 `_broadcast_rooms` 超时异常逃逸事件循环（日志 3 次 + 真机复现） | 代码级隐患（已实证复现） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-007](#risk-007-录制-ts-队列溢出静默丢包-5s-后强杀录制-sink丢包计数全仓无消费出口) | 共享进样 | 录制 TS 队列（默认 2 MiB / ~2s）溢出静默丢包 5s 后强杀录制 sink，丢包计数全仓无消费出口 | 代码级隐患（已核实） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-008](#risk-008-并发-start_preview-在锁外启动-ffmpeg-可产孤儿进程且上游换线不刷新编码探测) | 共享进样 | 并发 `start_preview` 在锁外启 FFmpeg 可致孤儿预览进程；上游换线不重置源编码探测可误直通 HEVC | 代码级竞态（已核实） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-009](#risk-009-copy-预设因-start_sec--0-强制全段重编且导出与热备合并未纳入中央派生闸) | 导出 / 共享进样 | `copy` 预设因 `start_sec > 0` 强制全段重编，且导出/热备合并（最长 1800s）均未纳入中央派生闸 `spawn_slot` | 代码级隐患（已核实） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-010](#risk-010-extract_frames_cancellable-在-ffmpeg-截断或非零退出但有部分帧时静默接受残缺结果) | AI 分析 | `extract_frames_cancellable` 对尾截断或非零退出但已有部分帧的样本静默接受残缺结果，造成分析空洞（已真机复现） | 代码级隐患（已实证复现） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-011](#risk-011-ocr-directml-初始化失败静默回退-cpu-且不可观测多房-ort-session-无显存预算) | AI 分析 / OCR | OCR DirectML 不可用或初始化失败静默回退 CPU 且无健康告警（本机已因 ORT 包冲突活体触发），多房 ORT Session 无显存预算 | 代码级隐患（本机已爆发） | 高 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-012](#risk-012-lscanalyzermodels-4025-mb-历史实验权重污染安装包且-finalizationjobaudit_cache-长跑无上界) | AI 分析 / 打包 | `lsc/analyzer/models/` 漏排除 40.25 MB（占打包 68.59%）实验权重，且 `FinalizationJob`/`audit_cache` 长跑无上界与 O(N²) 复制 | 打包与长跑隐患（已核实） | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-013](#risk-013-broadcasthub-可丢弃驱逐漏计数与-5000-封顶无-_seq-丢弃align_preview_audio-帧上限与同步解码冲突) | 后端广播 / WS | `BroadcastHub` 驱逐可丢弃消息漏计数、达 5000 封顶阻塞 10.16s 无 `_seq` 丢弃关键消息；`align_preview_audio` 16 MB 帧上限与同步解码冲突 | 代码级隐患（已实证复现） | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-014](#risk-014-fmp4segmentparser-盲搜标记缺箱长边界校验moof-内假-mdat-腰斩媒体段taskkill-先-forget-后杀无-pid-身份核验) | 共享进样 / 进程管理 | `Fmp4SegmentParser` 盲搜标记遇 `moof` 内假 `mdat` 将媒体段腰斩静默跳字节（已复现）；`taskkill /T /F` 先 forget 后杀无 PID 身份核验 | 代码级隐患（已实证复现） | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-015](#risk-015-签名-http-租约-85s-preflight-同步阻塞与-ts-弱校验磁盘满保护优先读可能过期的-controlleroutput_dir) | 共享进样 / 磁盘 | 签名 HTTP 租约 8.5s preflight 同步阻塞 + TS 弱校验；磁盘满保护优先读可能过期的 `controller.output_dir` | 代码级隐患（已核实） | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-016](#risk-016-三引导入口行为漂移停机链-cancellederror-绕过-loopclose-与多实例端口回退持久化单锁竞争) | 后端入口 / 停机 / 持久化 | 三引导入口行为漂移；停机链 `CancelledError` 可绕过 `loop.close()`；多实例端口回退缺身份校验与持久化单锁竞争 | 代码级隐患（已核实） | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-017](#risk-017-前端-sourcebufferupdating-竞态与左缘删未来帧增量更新绕过回看保护音频回退泄漏与背压跨-epoch) | 前端 MSE / 状态 / 音频 | `QuotaExceededError+updating` 吞驱逐且左缘删未来帧、`updateRoomIncremental` 绕过回看保护（均已复现）；音频回退泄漏音轨与背压跨 epoch | 代码级隐患（已实证复现） | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-018](#risk-018-直播平台反爬与非公开协议强耦合虎牙--斗鱼--twitch--kick--抖音外置脚本) | 平台适配 | 虎牙 SDK 常量 / 斗鱼固定 `did`+MD5 / Twitch GQL Hash / Kick v2 API / 抖音外置脚本强耦合（86s 超时分裂） | 外部生态兼容风险 | 中 | 已加固 / 持续观察（v1.7.0） | 2026-12-26 |
| [RISK-019](#risk-019-chrome-v20-加密阻断自动-cookie-读取流过期多时钟-hex-误杀与-cookie-头裁剪口径分裂) | 平台凭据 / 续期 | Chrome v20 App-Bound Encryption 致自动 Cookie 失效；流过期多时钟+hex 启发式误杀有效候选；probe 与 ingest Cookie 头裁剪分裂 | 外部兼容与逻辑隐患 | 中 | 已修复（v1.7.0） | 2026-12-26 |
| [RISK-020](#risk-020-依赖范围漂移numpy3--latest-ffmpeg--uv与-windows-长路径--msix-沙箱边界) | 依赖 / 打包 / Windows | `numpy>=1.24,<3` 跨主版本、ORT/DML 包冲突与 FFmpeg/uv `latest` 漂移；Windows 长路径（>260）与 MSIX 沙箱阻断包外目录 | 构建与平台兼容风险 | 中 | 已修复 / 持续观察（v1.7.0） | 2026-12-26 |
| [RISK-021](#risk-021-后台标签节流误报_seq-缺号补同步不完整与导出草稿亚毫秒舍入错位) | 前端长跑 / 导出精度 | 后台标签节流致 MSE watchdog 误报叠加；`_seq` 缺号仅补 `get_rooms` 丢非房间终态；`.3f` 独立舍入与 VFR/负 DTS 亚毫秒错位 | 边界隐患（已核实） | 低 | 已修复（v1.7.0） | 2026-12-26 |

---

## 隐患详情

### RISK-001: 剪映草稿模板写死固定 `draft_id` / `id`，存在多草稿索引冲突隐患

- **登记日期**：2026-12-25
- **涉及范围**：
  - `lsc/exporter/jianying_draft.py`（`build_session_draft` 调用 `folder.create_draft(...)`）
  - 依赖包 `pyJianYingDraft==0.3.0`（`requirements.txt`）：
    - `pyJianYingDraft/draft_folder.py`：`create_draft()` 直接 `shutil.copy` 静态模板 `draft_meta_info.json`
    - `pyJianYingDraft/assets/draft_meta_info.json`（L21）：写死 `"draft_id": "BC69C7CD-7C5E-4185-B284-AF3E1047A664"`
    - `pyJianYingDraft/assets/draft_content_template.json`（L41）：写死 `"id": "91E08AC5-22FB-47e2-9AA0-7DC300FAEA2B"`
- **已核实事实**：
  - 每次生成新草稿时，`draft_meta_info.json` 的 `draft_id` 与 `draft_content.json` 的 `id` 均未重新生成随机 UUID，且 `draft_name` / `draft_fold_path` / `draft_root_path` 为模板空串。
- **潜在影响（待在高版本实测）**：
  - 当用户连续自动生成 2 份及以上草稿且尚未在剪映里打开过它们时，若剪映专业版高版本（如 9.x / 10.x / 11.x+）强化了按 `draft_id` 建立本地索引或去重逻辑，可能导致草稿列表仅显示其中一份、草稿互相覆盖或识别异常。
- **建议缓解方案**：
  - 在 `lsc/exporter/jianying_draft.py` 完成 `script.save()` 前后，为每个新建草稿生成新的大写 UUID，分别写入 `script.content["id"]` 与草稿目录下 `draft_meta_info.json` 的 `draft_id`（并同步补充单测校验两次生成的 ID 不重复）。
- **验证方式**：
  - 在目标高版本剪映中，连续自动生成 2 份不同名的草稿后重启剪映，确认列表同时显示 2 份草稿且各自多轨内容完整、互不串扰。

---

### RISK-002: 剪映专业版未来高版本可能取消对明文 5.9 草稿格式的向下兼容

- **登记日期**：2026-12-25
- **涉及范围**：
  - `requirements.txt`：`pyJianYingDraft==0.3.0`
  - `lsc/exporter/jianying_draft.py`
  - `docs/spec-jianying-draft-export.md`
- **当前已确认的兼容基线**：
  - **为什么 6.x ～ 10.8（及社区反馈的 11.x）当前可用**：
    1. 本项目仅使用 **从零单向创建草稿**（`DraftFolder.create_draft()` → `script.save()`），不使用会受剪映 6.0+ 加密阻断的“模板模式”（`load_template` 读取已有加密草稿）；
    2. 本项目不使用受剪映 7.0+ UI 控件隐藏阻断的 `JianyingController` / `uiautomation` 自动导出；
    3. 轨道与片段仅使用 `pyJianYingDraft 0.3.0` 重写过的 `append_tracks()`、`VideoSegment`（含 `source_timerange`、`CropSettings`）与 `TextSegment`，均在官方兼容矩阵中标为 **剪映 5.9 ✅ / 10.8 ✅**；
    4. 默认草稿根目录 `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft` 在 8.x/10.x/11.x 未变更，且支持用户在设置页自定义 `jianying_draft_dir`。
- **隐患与触发条件（远期推测，无法提前保证）**：
  - 当前输出的 `draft_content.json` 模板中声明 `"app_version": "5.9.0"`，依赖剪映专业版客户端对旧版明文草稿的**向下兼容自动加载**机制。
  - 若字节跳动在未来更高版本（如 12.x+ 或某次安全策略调整）中**彻底废除明文旧版 `draft_content.json` 读取**，强制要求仅接受本地 `videoeditor.dll` 加密格式的草稿，则当前纯 JSON 生成链路将直接失效（表现为剪映提示“草稿已损坏”或无法打开）。
- **依赖追踪备忘**：
  - 上游 `pyJianYingDraft` 已发布 `0.3.1`（新增 `trange_seconds` 减少微秒舍入重叠，修复 10.8 视频蒙版兼容）；本项目当前锁定 `0.3.0`，升级前需跑完整 `tests/test_jianying_draft.py` 及相关 guard 测试。
- **应对预案**：
  - 每次升级主力剪映版本前先做真机冒烟（生成 2 份多机位草稿并打开验证）；
  - 若未来剪映某版本破坏明文兼容，第一时间检查 `pyJianYingDraft` 上游更新或评估引导用户保留兼容版本 / 导出通用工程格式（如 FCPXML / EDL）。

---

### RISK-003: 剪映运行中生成草稿不会自动刷新列表（未写 `root_meta_info.json`）

- **登记日期**：2026-12-25
- **涉及范围**：
  - `lsc/exporter/jianying_draft.py`
  - `lsc-electron/src/pages/Workbench/index.tsx`
- **已核实事实**：
  - 生成草稿仅在草稿目录下创建 `<draft_name>/draft_content.json` 与 `draft_meta_info.json`，不修改上层 `root_meta_info.json`（主动避免并发写损用户自己的剪映索引）。
  - 剪映专业版已打开时不会热加载新增文件夹，用户可能误以为“生成没生效”。
- **当前处理**：
  - 前端生成成功提示固定引导「需重启剪映或进出一次任意草稿刷新列表」（与 `docs/spec-jianying-draft-export.md` §H13 一致）。
  - 若未来剪映高版本不再自动扫描未登记在 `root_meta_info.json` 中的子目录，本条将从“低风险体验边界”升级为**高优先级阻断问题**，需重新评估注册机制。

---

### RISK-004: 录制停滞原地恢复清零重连计数且不重置停滞计数，引发每 9s 一次的永久重连风暴

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/core/orchestrator.py`（`_check_shared_ingest_file_stall` L4021-4039、`_run_reconnect_landing` L4295-4311、`_start_recording_reconnect_thread` L4568-4593）
- **已核实事实**：
  - `_run_reconnect_landing` 在 `_recover_shared_upstream_in_place()` 返回 True 时无条件清零 `room.reconnect_attempts = 0`（L4306）。
  - `_check_shared_ingest_file_stall` 命中停滞阈值返回错误后不重置 `_shared_ingest_stall_checks`（L4035-4039）。
  - 现场日志 `%APPDATA%\lsc-electron\logs\backend.log.1:2425-2905`（2026-09-19 16:12:43~16:17:13）实证：4.5 分钟内连续爆发 **33 次 `attempting reconnect 1/3`**，间隔严格 9s，每次均只原地换上游不重启录制 sink，随后触发 `停止录制异常: orchestrator call timed out`（`backend.log.1:2929`）。
- **隐患与触发条件**：**已确认（现场日志已发生，尚未单独建档修复）**。当录制 sink 内部写盘卡死/NVENC 驱动挂起而上游进程仍存活时，会陷入每 9s 一次的无限换上游风暴，持续拉起 preflight 候选上游进程并拖垮编排线程。
- **建议缓解方案**：
  - 对原地换上游增加 60s 滑动窗节流与连续次数上限（超限升级为重启录制 sink 或进入 `FAILED`）；
  - 停滞触发前检查录制写线程是否阻塞在 `_write_all`（若是则直接判录制 sink 故障）；
  - 触发停滞恢复后立即复位 `_shared_ingest_stall_checks = 0`。
- **验证方式**：注入「上游 live + 录制文件 60s 不增长」集成场景，断言 5 分钟内 `switch_upstream` ≤ 5 次且最终升级重启录制 sink 或报明确错误态。

---

### RISK-005: `MsePlayer` 缓冲区间断裂且播放头钉死旧 range 末端时，trim 与 stall 恢复全失效

- **登记日期**：2026-12-26
- **涉及范围**：`lsc-electron/src/services/mediaSourcePlayer.ts`（`_flushPending` L748-776、`_startStallDetection` L1328-1449）
- **已核实事实**：
  - 现场日志 `%APPDATA%\lsc-electron\logs\debug.log:2688-2736`（2026-12-14）实证：单房连续 49 条 `clock frozen`、累计冻结 **308.5s**，`buffered` 演化为 `[373.8-374.2, 672.6-848.3]`、`ct=374.19` 恒定、`stall=0/3`、`forced=0`、`hardReset=0/2`。
  - 2026-12-26 真机独立加载真实 `mediaSourcePlayer.ts` 复现确认：20 tick / 10s 内 `ct=374.19` 恒定，因 `bufEnd` 每次增长均将 `_stallRecoveryCount` 清零（L1344-1347）、`currentRange` 仍存在且 `bufEnd - ct > 3.0` 判为 `isReviewing=true`，导致 `seek=0 / hardReset=0 / error=0`、`play()` 重触发 20 次；即使强制耗尽 `_playExhausted`，3 次强制 seek 仍全部原地自跳 `374.19 → 374.19`。
- **隐患与触发条件**：**已确认并真机复现**。上游 PTS 跳变或 `SourceBuffer.remove()` 制造区间空洞且播放头恰好停在左段末端时，播放器进入「新段持续 append 涨内存 + 画面永久冻结」死锁。
- **建议缓解方案**：
  - `_flushPending` 增加区间断裂检测：若 `buffered.length >= 2` 且 `curTime` 落在非末尾 range 且 `bufEnd - curTime > 30s`，主动 seek 至最新 range 起点（或触发管道重建）；
  - `_stallRecoveryCount` 仅在 `currentTime` 真实前进时清零（与 `_forcedSeekRecoveryCount` 同口径）。
- **验证方式**：Vitest 构造 `buffered=[[373.8,374.2],[672.6,848.3]], currentTime=374.19` 且末端持续增长的 mock `<video>`，断言 1.5s 内触发跨空洞 seek 或重建，`_stallRecoveryCount` 单调不降。

---

### RISK-006: `Orchestrator.call()` 10s 超时后延迟执行致副作用分裂，且 `_broadcast_rooms` 异常逃逸事件循环

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/core/orchestrator.py`（`_dispatch_request` L780-792、`call` L794-815、`list_rooms` L1023-1028）、`python-backend/handlers/room_handler.py`（`_broadcast_rooms` L4860-4900）、`python-backend/handlers/recording_handlers.py`（`handle_stop_recording` L302-323）
- **已核实事实**：
  - `call()` 超时仅设 `req.cancelled = True` 并抛 `TimeoutError`，已在编排线程上执行的函数不会中断，未开始执行的则被静默丢弃无日志；同时 `_broadcast_rooms` 作为 `loop.call_soon_threadsafe` 回调在 asyncio 线程同步调用 `manager.list_rooms()` → `call()`。
  - 生产日志 3 次实证：`backend.log:949-965`（`Exception in callback _broadcast_rooms() TimeoutError`）、`backend.log.1:2929-2935`（`stop_recording` 报超时失败 2s 后热备合并定稿）、`backend.log.4:2394-2433`（异常处理分支二次超时覆盖原异常）。
  - 2026-12-26 真机独立实例 `RoomOrchestrator` 注入 10.5s/12.0s 阻塞复现：`list_rooms()` 实测抛 `TimeoutError: orchestrator call timed out`（耗时 **10008.4 ms / 10000.2 ms**），而同一阻塞窗内 COW 只读快照延迟仅 **0.1 µs**。
- **隐患与触发条件**：**已确认并真机复现**。当编排线程被同步解析、热备合并、慢盘 `shutil.disk_usage`（L5051）或 `EventBus.emit` 同步磁盘 I/O 阻塞超过 10s 时，前后端状态分裂、状态广播丢失，用户重复点击可能诱发二次写副作用。
- **建议缓解方案**：
  - 实施编排线程读写分离：`list_rooms`/`get_room`/`room_count` 改读不可变 `RoomView` COW 快照，不再进 `_cmd_queue`；
  - `_broadcast_rooms` 增加 `try/except` 兜底；`_dispatch_request` 跳过 `req.cancelled` 时打 WARNING；
  - 写操作引入 `operation_id` 幂等键，超时返回 `{pending: true, operation_id}` 而非伪造失败；同步磁盘 I/O 迁入专用 `io_executor` 并对 `shutil.disk_usage` 按目录缓存 5~10s。
- **验证方式**：向编排线程注入 12s 阻塞，并发触发 `_queue_rooms_update`、`list_rooms` 与 `stop_recording`，断言读路径 <5 ms、无 `Exception in callback` 且状态最终一致。

---

### RISK-007: 录制 TS 队列溢出静默丢包 5s 后强杀录制 sink，丢包计数全仓无消费出口

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/core/services/shared_ingest.py`（`_RECORDING_OVERFLOW_SEC=5.0` L47、`_enqueue_recording_ts` L2095-2131、`_record_recording_drop` L2133-2135）、`lsc/config.py:273`、`lsc/core/services/ingest_registry.py`（`snapshot_counts` L204-213）
- **已核实事实**：
  - `shared_ingest_recording_queue_bytes` 默认仅 **2 MiB**（8 Mbps 下仅 ~2s 缓冲）。
  - 队列满时 `_record_recording_drop` 仅累加 `recording_dropped_bytes`/`recording_dropped_batches` 而无任何日志，连续溢出 ≥5s 才强杀录制 sink；全仓检索确认这两个计数从未被 `snapshot_counts()`、`IngestSupervisor.health()` 或 `system_stats` 消费输出。
- **隐患与触发条件**：**已确认（代码级）**。磁盘偶发 2~5s 写入抖动（杀软扫描、导出并发、热备合并）会先静默丢 TS 包 3s（引发 H.264 参考链断裂与 `Non-monotonic DTS`）再强杀录制进程，事后日志与监控均无丢包字节归因。
- **建议缓解方案**：`_record_recording_drop` 节流打 WARNING（至多 1 条/s）；将 `recording_dropped_bytes`/`recording_dropped_batches` 纳入 `snapshot_counts()` 与 `IngestSupervisor.health()`；评估将默认录制队列提升至 4~8 MiB。
- **验证方式**：mock `_write_all` 人为阻塞 3s，断言触发节流 WARNING 且 `system_stats` 可见非零录制丢包计数。

---

### RISK-008: 并发 `start_preview` 在锁外启动 FFmpeg 可产孤儿进程，且上游换线不刷新编码探测

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/core/services/shared_ingest.py`（`start_preview` L1410-1516、`_detect_upstream_video_codec` L1898-1900、`replace_upstream` L1585-1668）
- **已核实事实**：
  - `start_preview` 检查已有活进程在 `_lock` 内（L1437），但 `_wait_for_upstream_codec` 与 `_launch_process` 位于锁外（L1459-1462）；两路并发调用（如预览自动恢复、录制后 reattach、`force_restart`）可同时穿透活进程检查并各自拉起一个预览 FFmpeg，后写入者覆盖 `self._preview_process`，先启动者成为无引用孤儿进程（`note_child` 已记账而 `forget_child` 永不调用）。
  - `start_preview` 与 `replace_upstream` 未清空 `_upstream_video_codec` 与 `_upstream_pmt_pid`，上游换线后若视频编码由 H.264 变为 HEVC，`_detect_upstream_video_codec` 因非空不再重扫，导致 `_preview_video_copy_allowed` 误以 `-c:v copy` 直通 HEVC 到 H.264 MSE。
- **隐患与触发条件**：**已确认（代码级竞态，实际触发需并发时序或换线编码变化）**。
- **建议缓解方案**：新增 `_preview_start_lock` 串行化 `start_preview` 全流程；上游 generation 变更时清空 `_upstream_video_codec`、`_upstream_pmt_pid` 并重置探测批数。
- **验证方式**：并发 20 轮同时触发 `attach_preview` + `start_preview(force_restart)` 断言无孤儿 PID；模拟上游切 HEVC 断言 `_preview_video_copy_allowed() is False`。

---

### RISK-009: `copy` 预设因 `start_sec > 0` 强制全段重编，且导出与热备合并未纳入中央派生闸

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/exporter/clip.py`（`export_clip` L502-522, L627, L745、`_export_cpu_fallback` L257、`_generate_thumbnail` L954）、`lsc/core/services/shared_ingest.py`（`_merge_hot_failover_recording` L2500-2635）、`lsc/utils/process_launcher.py`（L169-255, L311-327）
- **已核实事实**：
  - `clip.py:503` 因 `profile.is_copy and start_sec > 0` 将 `original`/`copy` 预设几乎 100% 强制退化为 NVENC/libx264 全段重编码 + AAC 重编码（真机 60s 1080p60 实测：现状 NVENC **8.835s** / libx264 **45.909s** vs 三段 Smart Rendering **1.778s**，且单次导出 4 次独立 `ffprobe` 多耗 **287.74 ms**）。
  - `clip.py:627`、`_export_cpu_fallback`、`_generate_thumbnail` 与 `shared_ingest.py:2585`（裸 `subprocess.run(timeout=1800)`，无 deadline 时最坏两次 1800s）均未纳入 `spawn_slot` / `note_child`，`budget_snapshot()["live_by_category"]` 完全盲区。
  - `clip.py:745` 无进度分支超时硬编码 `300s`，与 `compute_export_watchdog_timeout`（450~900s）不一致；`MAX_CONCURRENT_SPAWNS=2` 配合全链路 `fail_open=True` 及未记账的 `run_hidden` 短命令在 12 房并发重连时削峰能力不足。
- **隐患与触发条件**：**已确认（代码级 + 真机基准；热备合并跨 10s 超时已有 `backend.log.1:2929-2930` 实证）**。
- **建议缓解方案**：导出子进程接入 `spawn_slot("export")` 与 `note_child`/`forget_child`，合并 4 次 ffprobe 为 1 次，并按 Smart Rendering（须用 `packet flags=K`、`-bf 0 -video_track_timescale 90000` 并排除重复 `K_out`）优化精确 copy 导出；热备合并强制传 `deadline_monotonic` 并改走 `run_hidden(spawn_category="recording_merge")`。
- **验证方式**：导出/合并期间验证 `budget_snapshot()["live_by_category"]` 准确计入；注入 5s deadline 验证热备合并准时返回且保留两段源文件。

---

### RISK-010: `extract_frames_cancellable` 在 FFmpeg 截断或非零退出但有部分帧时静默接受残缺结果

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/analyzer/valorant_ocr_rounds.py`（`extract_frames_cancellable` L1863-1991，尤其 L1963）、`lsc/analyzer/frame_provider.py`（`get_frames` L215-221）
- **已核实事实**：
  - L1963 判据为 `if proc.returncode != 0 and not frames:`，仅当 0 帧时才触发软解回退或抛错；一旦 `frames` 非空，即使 `proc.returncode != 0` 或 stderr 出现解码错误，也直接返回残缺帧集，`FrameProvider` 据此登记覆盖区间。
  - 2026-12-26 真机实测复现：对 10s faststart MP4 截断尾部 25% 字节调用 `extract_frames_cancellable(0, 10, fps=1.0)`，FFmpeg stderr 报 `Invalid NAL unit size` / `Decoding error` 但 `rc=0` 返回 **7 帧**，无异常无回退；同样本注入 `returncode=1` 仍静默返回 **7 帧**、0 回退；仅无 faststart 导致 `moov` 丢失（0 帧、`rc=3199971767`）时才 fail-closed。
- **隐患与触发条件**：**已确认并真机复现**。触发于实时录制尾部未 flush 窗口扫描、磁盘短暂错误或硬解中途失败，下游 FSM 会漏掉尾部回合边界或将截断误判为终态出点。
- **建议缓解方案**：检测 `proc.returncode != 0`、stderr 解码错误关键字或返回帧数显著低于预期（如 `<80%`）时标记 `truncated=True` 并触发软解重试；仍失败则抛可分类异常，禁止登记完整 coverage。
- **验证方式**：构造 25% 尾截断 faststart MP4 单测，断言不返回静默截断的成功结果。

---

### RISK-011: OCR DirectML 初始化失败静默回退 CPU 且不可观测，多房 ORT Session 无显存预算

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/analyzer/ocr_accel.py`（`create_ocr` L321-333、`run_micro_benchmark` L247-273）、`lsc/analyzer/ocr_detector.py`（`_get_ocr` / `invalidate_ocr` L85-103）、`lsc/analyzer/valorant_frame_classifier.py`（L38-40, L142-171, L307-337）、`python-backend/handlers/room_handler.py`（L607-615, L2933）
- **已核实事实**：
  - `create_ocr()` 在 `RapidOCR(**kwargs)` 抛错时仅打 WARNING 即永久缓存 CPU 实例；`get_continuous_analysis_status_response` 的 `provider_warning` 未接入 OCR 侧状态。
  - **2026-12-26 本机已活体爆发并实证**：本机 site-packages 中 `onnxruntime 1.31.0` 覆盖了 `onnxruntime-directml 1.24.4`，`get_available_providers()` 丢失 `DmlExecutionProvider`；尽管 `settings.json` 配 `ocr_accel="dml"`，全部 RapidOCR 与 ONNX 均静默退化到 CPU，60s 实测 `_read_top_anchors` 耗时 **909–1096 ms/帧（占总时间 74–76%）**；mock `det_use_dml=True` 抛错验证返回 CPU 实例且 15 个候选健康属性全部缺失。
  - 每房间 `ocr_runtime_state` 独立持有 `ValorantFrameClassifier`（2 个 ORT Session），多房并发无全局显存预算（源码注释已记历史 DML `E_OUTOFMEMORY` + `UnicodeDecodeError`）；`_analysis_thread_semaphore = Semaphore(1)` 令粗扫与审计线程层全局串行（日志 `backend.log.1` 18:39/18:41 实证「边界审计中止后仍未退出」锁死槽位）。
- **隐患与触发条件**：**已确认且本机已触发**。驱动抖动、包冲突或打包 DLL 异常致吞吐静默塌缩 >10×，多房并发分析可触发 6 GB 显存 OOM。
- **建议缓解方案**：将 OCR 实际生效 backend 与回退原因并入 `provider_warning`（并允许退避重建）；`ValorantFrameClassifier` 按模型路径改为进程级共享单例；`invalidate_ocr()` 显式清理并 `gc.collect()`；细化帧级 `cancel_check` 并拆分解码/推理池。
- **验证方式**：monkeypatch DML 初始化抛错断言 `provider_warning` 可见；修复本机 `onnxruntime-directml` 冲突后复测 6 房并发显存水位与单帧 OCR 耗时。

---

### RISK-012: `lsc/analyzer/models/` 40.25 MB 历史实验权重污染安装包，且 `FinalizationJob`/`audit_cache` 长跑无上界

- **登记日期**：2026-12-26
- **涉及范围**：`lsc-electron/package.json`（`extraResources` L87-97）、`lsc/analyzer/models/`、`python-backend/continuous_finalization.py`（L323-333, L398-503）、`lsc/analyzer/valorant_broadcast.py`（L1950-1958, L2453-2454）
- **已核实事实**：
  - 2026-12-26 精确字节核账：`lsc/analyzer/models/` 总计 **70,952,616 B**（28 文件）；`package.json:95` 仅排除 `backups/**`（12,268,278 B），实际打包 **58,684,338 B**，而运行时仅加载 5 个文件合计 **18,431,894 B**（占打包 31.41%），**40,252,444 B（占打包 68.59%，19 文件）为历史实验权重、`teacher_targets.json` 与 `.bak` 冗余文件**，且未过门禁的实验目录可通过 `LSC_VALORANT_MODEL_DIR` 被误载。
  - `FinalizationJob` 的 4 个候选列表无长度上限，`enqueue_refine_result` 逐轮全表查重；`broadcast_audit_cache` 在整个录制 epoch 内不淘汰已定稿项，且在线微步骤每步执行 `cache_item["samples"] = list(samples)`（L2453-2454）引发 O(N²) 复制。
- **隐患与触发条件**：**已确认（打包与代码事实）**。安装包无谓膨胀 ~38.4 MiB；4~8h 多房长跑下 `audit_cache` 内存与 GC 压力持续累积。
- **建议缓解方案**：`package.json` 改运行时 5 文件白名单并在 `verify-artifact.mjs` 断言 `models` 总量 ≤19 MB；候选定稿交付后即刻从 `broadcast_audit_cache` 淘汰并改原地 `append`。
- **验证方式**：打包后核查 `resources/lsc/analyzer/models` 清单；8h 长跑每 30min 采样 `len(audit_cache)` 与 `tracemalloc`。

---

### RISK-013: `BroadcastHub` 可丢弃驱逐漏计数与 5000 封顶无 `_seq` 丢弃；`align_preview_audio` 帧上限与同步解码冲突

- **登记日期**：2026-12-26
- **涉及范围**：`python-backend/broadcast_hub.py`（`_enqueue_preserving_terminal` L213-275、`_expand_broadcast_queue` L277-310）、`python-backend/server.py`（`max_size=16*1024*1024` L567-569）、`python-backend/handlers/alignment_handlers.py`（L129-133, L188-191）
- **已核实事实**：
  - 2026-12-26 真机实例化 `BroadcastHub(maxsize=1000)` 实测澄清：1000 条关键消息 + 第 1001 条**未丢消息**（正常扩容 1000→1250、`_seq` 1..1001 连续、`_terminal_drops=0`）。真实缺陷为：① `_enqueue_preserving_terminal` 排空驱逐可丢弃消息时**不递增 `_dropped_droppable`**（995 关键 + 5 可丢弃 + 1 关键实测计数为 0）；② 达 **5000 队列硬上限**后，关键消息阻塞生产者 **10.16s** 后执行 `msg.pop('_seq')` 丢弃，前端缺号检测完全不可见；③ 满队重放发生 `queue.Full` 竞态时 `break` 丢弃剩余幸存者且不计 `_terminal_drops`。
  - `alignment_handlers.py` 允许 `_MAX_ALIGN_ROOMS=64`、单房 `20 MB`，与 `server.py:567` WS `max_size=16 MB` 矛盾（超限直接 1009 断连），且 12 房 ≈ 8.2 MB 的 `base64.b64decode` 在 asyncio 事件循环内同步执行。
- **隐患与触发条件**：**已确认并真机复现（生产日志暂 0 命中，属未爆发隐患）**。
- **建议缓解方案**：生产者侧对 `_LAST_VALUE_TYPES` 做 O(1) last-value 覆盖，补齐 `_dropped_droppable` 与 `_terminal_drops` / `seq_gap_credit` 记账；收紧 `_MAX_ALIGN_ROOMS<=16`、单房 ≤2 MB，并将 `b64decode` 卸载到 `recording_executor`（或切换 WS 二进制音频帧）。
- **验证方式**：单测覆盖 995+5+1 驱逐计数、5000 封顶丢弃告警与 12 房并发对齐事件循环 p99 延迟。

---

### RISK-014: `Fmp4SegmentParser` 盲搜标记缺箱长边界校验（`moof` 内假 `mdat` 腰斩媒体段）；`taskkill` 先 forget 后杀无 PID 身份核验

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/core/services/fmp4_segments.py`（`_extract_box_pair` L51-67、`_trim_oversized_buffer` L69-76）、`lsc/utils/process_launcher.py`（`kill_process_tree` L330-365）、`lsc/core/services/shared_ingest.py:2915`、`lsc/recorder/capture.py:677`、`lsc/core/services/mse_streamer.py:606`
- **已核实事实**：
  - `_extract_box_pair` 用 `find(b"moof")`/`find(b"mdat")` 盲搜而不按 4 字节 box size 顺序遍历。2026-12-26 真机实测修正边界：`mdat` 负载内嵌假 `moof` 不会错位（7 种切分均逐字节一致）；但 **`moof` 负载内嵌假 `b"\x00\x00\x00\x10mdat"` 会将 336 B 媒体段腰斩为 40 B 并静默跳过 296 B**，无异常抛出，等价于静默丢段。
  - 三个停机路径均在 `terminate()`/`kill_process_tree()` **之前**调用 `forget_child(proc)`；`kill_process_tree` 忽略 `taskkill /T /F` 返回码，且不校验目标 PID 的 `create_time()`。
- **隐患与触发条件**：**`Fmp4SegmentParser` 缺边界校验已实证复现；Windows PID 复用误杀属低概率长跑隐患（推断）**。
- **建议缓解方案**：`Fmp4SegmentParser` 改为严格按 ISO BMFF box `size` 步进解析（含 64-bit largesize）；`kill_process_tree` 先校验 `proc.poll()` 与 `create_time()` 并检查 `taskkill` 返回码，`forget_child` 移至确认退出后。
- **验证方式**：单测 `moof` 内含假 `mdat` 的字节流解析与 mock PID 复用不误杀。

---

### RISK-015: 签名 HTTP 租约 8.5s preflight 同步阻塞与 TS 弱校验；磁盘满保护优先读可能过期的 `controller.output_dir`

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/core/services/shared_ingest.py`（`_preflight_upstream` L1670-1746、`replace_upstream` L1585-1668）、`lsc/core/orchestrator.py`（`_enforce_recording_disk_floor` L5035-5075）
- **已核实事实**：
  - `replace_upstream(preflight=True)` 阻塞等待 `8.5s`（`backend.log:949` 关联 `orchestrator call timed out`），12 房同步轮换触发双倍拉流尖峰；`_contains_ts_packet` 仅查单个 `0x47` 字节，假阳性会把未对齐首块塞入 `pending` 引发 188B TS 错位。
  - `_enforce_recording_disk_floor` 优先取 `controller.output_dir` 而非 `os.path.dirname(room.record_output_path)`，复用的旧 controller 跨盘切换时会检查错盘。
- **隐患与触发条件**：**已确认（代码级 + 日志佐证；跨盘错判属推断/待验证）**。
- **建议缓解方案**：preflight 并发限流 ≤2、超时缩至 4~5s、校验连续 `raw[i]==0x47 and raw[i+188]==0x47`；磁盘保护改为优先取 `room.record_output_path` 所在目录并每 6s 检测。
- **验证方式**：构造含随机 `0x47` 的非 TS 流验证 preflight 拒绝；跨盘切换输出目录验证 1 GiB 小盘触发强制停录。

---

### RISK-016: 三引导入口行为漂移、停机链 `CancelledError` 绕过 `loop.close()` 与多实例端口回退/持久化单锁竞争

- **登记日期**：2026-12-26
- **涉及范围**：`python-backend/main.py`（L329-337, L404-465）、`python-backend/server.py`（L555-590, L674-768）、`python-backend/start.py`（L22-126）、`python-backend/persistence.py`（L17, L174, L228, L328）
- **已核实事实**：
  - `server.py __main__` 与 `start.py` 缺失 `restore_persisted_rooms`、`_heal_orphan_recordings` 和 `LSC_PARENT_PID` 看门狗；
  - `main.py:333-336` 仅 `except Exception`，Python 3.8+ `CancelledError` 继承自 `BaseException`，可跳过 `loop.close()`；`_ws_thread.join(timeout=3.0)` 超时后无告警升级；
  - 端口 9876 回退 19877~19880 不检验占用者，双实例共享 `LSC_DATA_DIR` 会互相覆盖 `rooms.json`；
  - `persistence.py` 全部落盘共用 `_persist_lock`（`save_analysis_results` 带 `os.fsync` 阻塞 `save_rooms`），`_rooms_write_count` 跨锁读取，`recording_history.json` 无 `.bak` 保护且在事件循环内同步 `json.dump`。
- **隐患与触发条件**：**已确认（代码级，生产暂未见停机死锁日志）**。
- **建议缓解方案**：抽取公共 bootstrap；`loop.close()` 放内层 `try/finally`；启动写 PID 独占锁并记录端口占用者；按目标文件拆分持久化锁并将 `recording_history` 写盘卸载至 `io_executor`。
- **验证方式**：双实例同 `LSC_DATA_DIR` 启动测试；注入停机 `CancelledError` 验证 `loop.is_closed() is True`。

---

### RISK-017: 前端 `SourceBuffer.updating` 竞态与左缘删未来帧、增量更新绕过回看保护、音频回退泄漏与背压跨 epoch

- **登记日期**：2026-12-26
- **涉及范围**：`lsc-electron/src/services/mediaSourcePlayer.ts`（L714-782, L1053-1125）、`lsc-electron/src/store/appStore.ts`（L266-278, L313-336）、`lsc-electron/src/utils/previewAudioAligner.ts`（L101-112, L345-386）、`python-backend/handlers/room_handler.py`（L839-844, L1166-1170）
- **已核实事实**：
  - **2026-12-26 真机实证复现**：① `appendBuffer` 抛 `QuotaExceededError` 且同时 `updating=true` 时，`_emergencyEvict()` 返回 `false`、`removeCalls=0`、`_replayBufferSeconds` 被缩容 `300→180` 且失败段回插队头；播放头在左缘 `ct=100`（`buffered=[100,400]`）时触发 `remove(115, 400)` **删除前方未来帧**；`_isTrimming` 在 MediaSource close 时未复位。② `enterReview` 后调用 `updateRoomIncremental(rid, {preview_mode:'live_mse'})`，真实 `useAppStore` 将 `preview_mode` 覆为 `'live_mse'`，而 `uiState.preview_channel` 仍为 `'review'`（双状态撕裂）；`enterReview` 缺省将 `review_offset_sec` 置 `0`（实值常为负）。
  - `PreviewAudioAligner` 的 `loadWorklet` 异常分支未 `revokeObjectURL`，`captureStream()` 回退分支未停 `MediaStream` 音轨且未断 `MediaStreamAudioSourceNode`；后端 `_mse_push_paused` 仅按 `room_id` 索引，录制换 `recording_id` epoch 时未清理，可致新流丢片最多 20s。
- **隐患与触发条件**：**部分已真机复现，其余为已确认代码级隐患**。
- **建议缓解方案**：收敛 `MsePlayer` 为单一 `updateend` 串行状态机并检查 `_emergencyEvict` 返回值、禁止删除播放头前方未来帧；`updateRoomIncremental` 复用 `setRooms` 回看保护、`review_offset_sec` 初值用 `null`；`PreviewAudioAligner` 用 `try/finally` 释放 Blob URL 与音轨；epoch 轮换同步 `_clear_mse_push_paused`。
- **验证方式**：Vitest 回归 `QuotaExceededError+updating`、回看态收 `room_updated`、100 次 `captureStream` 回退 `AudioNode` 计数及后端 epoch 轮换单测。

---

### RISK-018: 直播平台反爬与非公开协议强耦合（虎牙 / 斗鱼 / Twitch / Kick / 抖音外置脚本）

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/platforms/huya.py`（L78-155）、`lsc/platforms/douyu.py`（L41, L275-324）、`lsc/platforms/twitch.py`（L37, L330-345）、`lsc/platforms/kick.py`（L28, L47）、`lsc/platforms/douyin.py`（L617-632）、`scripts/douyin_record.py`（L27-28, L196, L462）
- **已核实事实**：
  - 虎牙硬编码 `_HUYA_SDK_CONSTANTS`（`sv=2401090219`），回退网页 token 大概率播一段 GOP 后 EOF；
  - 斗鱼写死 `did="10000000000000000000000000001501"` + `md5(rid+t13)`；
  - Twitch 写死 GQL `persistedQuery.sha256Hash`；Kick 依赖非公开 v2 REST API；
  - 抖音通过 `importlib` 动态加载包外白名单脚本 `scripts/douyin_record.py`，其 HTTP 超时最坏 **86s**（与 `base.py` 37.5s 分裂），且强依赖 `pace_f` 与 `pull-hls` 正则；此外 `resolve_stream_v2` 绕过 `_parse_cache`，`backend.log:2117/2130` 实证连接与录制启动 2s 内重复解析同一房间。
- **隐患与触发条件**：**已确认脆弱点；具体失效时机属外部生态风险（推断）**。任一平台变更签名/版本戳或 SSR 模板将致全平台退化为「未开播」或 `parse_failed`。
- **建议缓解方案**：将 `douyin_record.py` 核心迁回 `lsc/platforms` 统一超时；斗鱼随机化 `did`；各平台识别 401/403/特征错误并归一为 `PLATFORM_SCHEMA_CHANGED` 接入 `platform_degradation`；定期跑 `platform_acceptance.py` 巡检。
- **验证方式**：对目标活跃房间定期跑 `lsc/platforms/acceptance.py` 与 ≥5min 持续拉流冒烟。

---

### RISK-019: Chrome v20 加密阻断自动 Cookie 读取、流过期多时钟 hex 误杀与 Cookie 头裁剪口径分裂

- **登记日期**：2026-12-26
- **涉及范围**：`lsc/platforms/cookie_helper.py`（L163-244）、`lsc/platforms/stream_expiry.py`（L13-87）、`lsc/platforms/resolver.py`（L225-266, L358-374）、`lsc/platforms/base.py`（L357-358）
- **已核实事实**：
  - Chrome 120+ v20 App-Bound Encryption 无法经 DPAPI 解密，自动读取静默返回空（`backend.log:759/828/1806` 证实生产三平台全依赖手动 `~/.lsc/cookies/*.json`）；
  - `_extract_expiry` 对 6 位以上纯十六进制串启发式按时间戳解析，可能将普通 hex 签名误判为已过期并丢弃有效候选；
  - `headers_to_ffmpeg_input_args` 无条件剔除 `Cookie`，导致 `probe`（无 Cookie）与 `ingest`（带 Cookie）请求头口径分裂。
- **隐患与触发条件**：**已确认代码边界；CDN 强制 Cookie 鉴权或 hex 碰撞属推测/待验证**。
- **建议缓解方案**：在状态接口明确区分「浏览器加密不可解」与「未贴 Cookie」；过期解析限定参数名白名单并校验 `[now-300, now+86400]` 窗口；按平台 `capabilities.auth_mode` 统一 probe 与 ingest 的 header 规范化。
- **验证方式**：构造含 8 位 hex 签名的 URL 注入 `resolve_stream_v2` 验证候选不被误弃；对比 B 站高画质 probe 与 ingest 请求头一致性。

---

### RISK-020: 依赖范围漂移（`numpy<3` / `latest` FFmpeg & uv）与 Windows 长路径 / MSIX 沙箱边界

- **登记日期**：2026-12-26
- **涉及范围**：`requirements.txt`（L14-20）、`requirements-ai.txt`、`lsc-electron/package.json`（L31-59）、`lsc-electron/scripts/prep-bundle.ps1`（L49, L73）、`lsc-electron/build/installer.iss`（L42-49）、`lsc-electron/scripts/build-msix.ps1`（L155-185）
- **已核实事实**：
  - `numpy>=1.24,<3` 跨 1.x→2.x 主版本（本机实测 `numpy 2.4.6`）；本机已实际发生 `onnxruntime 1.31.0` 覆盖 `onnxruntime-directml 1.24.4` 致 DML 失效（见 RISK-011）；
  - `prep-bundle.ps1` 直接拉取 GitHub `releases/latest` 的 FFmpeg 与 `uv`（仅事后记录 SHA 而无期望 SHA 硬校验）；npm 依赖全用 `^`；
  - 生产日志证实真实路径含中文空格括号，但 Inno/MSIX 均未配置 >260 字符长路径感知，且 MSIX AppContainer 对包外剪映草稿目录/自定义输出目录存在沙箱限制。
- **隐患与触发条件**：**依赖漂移与 ORT 冲突已在本机发生；MSIX 包外路径与 >260 字符长路径属环境兼容风险（待验证）**。
- **建议缓解方案**：精确钉死核心 Python 依赖与 FFmpeg/uv release tag + 期望 SHA-256，CI 强制 `npm ci`；启动期探测长路径与 ORT DML 可用性；MSIX 核对文件系统访问能力并在 UI 引导授权。
- **验证方式**：干净 venv 对比 `numpy 1.26` vs `2.4.6` 回归；构造 >260 字符中文输出路径与 MSIX 包外目录冒烟。

---

### RISK-021: 后台标签节流误报、`_seq` 缺号补同步不完整与导出/草稿亚毫秒舍入错位

- **登记日期**：2026-12-26
- **涉及范围**：`lsc-electron/src/services/websocket.ts`（`_noteBroadcastSeq` L540-564）、`lsc-electron/src/hooks/useWebSocket.ts`（L669-718）、`lsc/exporter/clip.py:571`、`lsc/exporter/jianying_draft.py`（L334-338, L685-727）
- **已核实事实**：
  - 窗口最小化/休眠时 Chromium 节流 `setInterval`，而 `MsePlayer`（8s）与 watchdog（10s）按墙钟计时，恢复前台瞬间易叠加误报断流并触发后端 sink 重建；
  - `_noteBroadcastSeq` 发现无法解释的缺号时仅补发 `get_rooms`，若缺失的是 `clip_completed`、`settings_loaded` 或 `timeline_ready`，前端不会收敛；
  - 导出命令 `start_sec`/`end_sec` 独立 `.3f` 舍入引入 ±1ms 偏差；`pyJianYingDraft 0.3.0` 缺少 0.3.1 的 `trange_seconds` 微秒防重叠增强；实测 3 份 1080p60 素材全含 B 帧与负 DTS，非关键帧切点若不统一 timebase 易出现时间戳告警。
- **隐患与触发条件**：**推断/待压测**（低频但客观存在的状态漂移与体验边界）。
- **建议缓解方案**：stall/watchdog 结合 `document.visibilityState` + `performance.now()` 暂停后台倒计时；`_seq` 缺号同步补发 `get_clips`/`get_settings`；导出统一 `round(end,3) - round(start,3)` 并评估升级 `pyJianYingDraft==0.3.1`。
- **验证方式**：8h 长跑含 3 次最小化 10min 恢复；WS 代理丢弃 1 条带 `_seq` 的 `clip_completed` 验证收敛；生成 20 条首尾相接切片草稿校验 0 gap/overlap。

---

## 新增条目模板

追加新隐患时请复制以下结构，并同步更新顶部「风险总览」表格：

```markdown
### RISK-XXX: <简明标题>

- **登记日期**：YYYY-MM-DD
- **涉及范围**：`path/to/file.py`（行号或函数名）
- **已核实事实**：基于代码/日志/实测确认的客观现状
- **隐患与触发条件**：明确标注「已确认」或「推测/待验证」
- **建议缓解方案**：最小改动方向或替代预案
- **验证方式**：如何确认问题已复现或已消除
```
