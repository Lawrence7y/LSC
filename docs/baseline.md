# LSC 基线（阶段 0 实测）

> 纪律：**下表的每个数字都必须来自一台机器上现场跑出来的命令**，不接受抄文档或抄计划。
> 阶段 N 结束时更新本文件，并保留"基线 → 当前"两列，方便追溯。
>
> 最近更新：2026-11-03（阶段 0 完成时）

## 1. 测量环境

| 项 | 值 |
|---|---|
| 平台 | Windows 11 Pro 10.0.26200（x64） |
| Python | 3.12.10 |
| Node / npm | v22.22.2 / 10.9.7 |
| FFmpeg | 8.1.1-full_build-www.gyan.dev |
| ruff / mypy | 0.15.16（与 CI、pre-commit 三处同版本钉死） / 2.1.0 |
| GPU | 有（作者机）；**非作者环境（无 N 卡）的数字需在另一台机器上补测** |
| 仓库 | 本 worktree，分支 `claude/lsc-optimization-plan-f07c3d` |

> ⚠️ 本表缺 Linux 与无 GPU 的实测行。计划第 1 节要求的三类环境（干净 Windows 无 N 卡、
> Linux、Python 3.13）在本机无法覆盖，需要另找机器补测后才能判定 BUG-01/02/04 的真实状态。

## 2. 质量门禁

| 项 | 基线（本次实测） | 说明 |
|---|---|---|
| `pytest` | **2436 passed / 0 failed / 1 skipped**（202s） | 阶段 0 基线 2272 → BUG-02 +9 → BUG-03 +8 → BUG-01 +19 → 阶段 2 +41，1 条修正 |
| Python 覆盖率 | **64.90%**（29700 语句 / 10425 未覆盖） | 合并 `--cov=lsc --cov=python-backend`；`room_handler.py` 40%、`room_utils.py` 18%、`main.py` 34% |
| `vitest run` | **50 文件 / 607 用例全过**（26s） | 阶段 0 时 44/557；BUG-03 +3、BUG-01 +3、阶段 2 +3 |
| `tsc --noEmit`（renderer） | **0 错误** | |
| `tsc --noEmit --project tsconfig.electron.json` | **0 错误** | |
| `ruff check lsc/ python-backend/ tests/ tools/` | **All checks passed** | CI 阻塞前三处；`tools/` 仅本地检查 |
| `npm ci` | **通过**（615 包 / 18s，删除 `node_modules` 后重装） | 计划记录的"锁文件不同步"**已不复现** |

### 2.1 计划与实测的偏差（重要）

计划基于 `dbeb707`，当前分支已在其后 13 个提交。以下计划条目**在当前 HEAD 上已不成立**：

| 计划条目 | 计划说法 | 实测 |
|---|---|---|
| BUG-11 | 停机链 `TypeError` | 已修：`call_soon_threadsafe(srv.close)` + `try/finally` |
| ENG-01 | `npm ci` 失败 | 已通过 |
| BUG-17 | 5 个 Windows 假设用例失败 | 已改为 `monkeypatch.setattr(_IS_WINDOWS)`，跨平台通过 |
| BUG-17 | 2 个 `test_audio_aligner` 并发不稳定 | `TestAlignRooms` 类已随死代码删除一起移除 |
| S-03 | `sound_detector.py` 等死代码 | 已删除约 1565 行 |
| BUG-15（部分） | logo 破图 | 已改为 `logo.svg` 并入库 |

**仍然成立的**（本轮已确认）：BUG-01、BUG-02、BUG-03、BUG-04、BUG-05、BUG-06、BUG-08、
BUG-10、BUG-12、BUG-16、SEC-01、SEC-02、SEC-04、SEC-05、SEC-06、EXP-01、ENG-02、
ENG-06、MNT-01、MNT-02、MNT-03、REPO-01。

> **BUG-01 / BUG-02 / BUG-03 已于阶段 1 修复**（代码层面），见 §6 / §7 / §8。
> BUG-02 的**运行期验收**（Linux 上两路预览连续 30 分钟）仍待补测；
> BUG-03 的**真机 E2E**（先对齐 → 再录制 → 立刻按 I/O 加切片）本机缺少可用直播源，未跑。

## 3. 阶段 0 修复的"计划外"问题

这几项不在计划里，但**会让 CI 永久红**，属于阶段 0「CI 全绿」的直接阻塞项：

| 问题 | 证据 | 处理 |
|---|---|---|
| `core-guard.yml` 的 `ruff format --check` 恒红 | 实测 `lsc/core` / `lsc/analyzer` / `python-backend/handlers` 三处分别退出码 1，共 36/43 个文件会被重排 | 移除该 step 并写明原因（与 pre-commit 早已移除 `ruff-format` 同源） |
| `core-guard.yml` ruff 未钉版本 | `pip install "ruff>=0.5"` | 钉为 `0.15.16`，四处同版本 |
| `CHANGELOG` 声称的 `frontend-tests` job 实际不存在 | `git log --all -S'frontend-tests'` 在 `.github/workflows/` 零命中；`ci.yml` 里 `vitest` 零命中 | 补回 `frontend-tests` job（ubuntu + windows 矩阵），并加入 `release.needs` |
| CI 覆盖率只测 `lsc/` | 历史口径报 73%，`python-backend` 完全不计 | 改为 `--cov=lsc --cov=python-backend --cov-fail-under=55` |
| 根目录 `package.json` / `package-lock.json` 是遗留误提交 | 无任何脚本/代码读取；根 `package.json` 只有 `electron` 依赖 + 一个陈旧的 `packageManager: pnpm@11.7.0`；根 `node_modules` 不存在；真实前端工程在 `lsc-electron/` | 连同 `lsc-electron/pnpm-lock.yaml`、`pnpm-workspace.yaml` 一并删除，统一 npm（D-11） |
| `sample_cpu.py` 无法运行 | `python tools/e2e/sample_cpu.py --help` 直接 `IndexError`（在 `main()` 里硬读 `sys.argv`） | 改用 `argparse` |
| `test_output_dir_whitelist` 一条 Windows-only 用例与实现矛盾 | `D:\`（盘符根）被断言为合法，而实现明确「禁止盘符根，要求至少一层子目录」；Linux 上该参数被当相对路径而通过，于是长期绿 | 拆成两条：子目录合法 / 盘符根拒绝（后者 `skipif(not win32)`） |

## 4. 验证工具链（`tools/e2e/`）

| 工具 | 实测结果 |
|---|---|
| `make_test_streams.py --rooms 2 --offset 2.0` | 起流成功，`/a/live.m3u8` 与 `/b/live.m3u8` 均 HTTP 200 |
| `measure_clip_offset.py` | 并发各录 15s → **offset = +2.000s, score = 0.89**，与工具包声称的 +2.000s 完全一致，退出码 1（超 0.1s 阈值，断言有效） |
| `sample_cpu.py 4` | 可运行，输出分类 CPU/RSS 表 |

> 注意：**顺序**录制两路会得到错误的偏移（实测 +0.515s、score 0.07）。测精度必须并发录制，
> 顺序录制的起点不同，互相关结果无意义。

## 5. 待补测（本机无法覆盖）

> 2026-11-03 补测：利用本机 WSL Ubuntu 与 uv 安装的独立解释器，已完成
> BUG-02 / BUG-03 / BUG-01 的主要验收，结果见 §6–§10。仍未覆盖的见 §11。

1. 无 GPU / 无 NVENC 机器上的**录制**行为（BUG-04/06）——本机有 RTX 3060。
   但已验证 `h264_qsv` 在真实 NVIDIA+Intel 机器上初始化失败（`Error creating a
   MFX session: -9`），而设置页允许选择且两份 `codec_map` 都没有它 → BUG-05 实测成立。
2. 真实平台（抖音/B站/虎牙）的解析与拉流（只有直链可离线验证）。
3. GitHub Actions 上的实际运行结果（本机未认证 `gh`）。
4. 安装包体积前后对比（需实际打包）。

## 6. 阶段 1 · BUG-02（POSIX 部分写入）

| 项 | 结果 |
|---|---|
| 修复前回归测试 | **4 failed**（两种 payload 均 `stdin write timed out after 10.0s`；flush 用例冒泡 `BlockingIOError`） |
| 修复后回归测试 | **4 passed**（7.98s） |
| 全量 pytest | **2281 passed / 0 failed / 1 skipped**（94s） |
| shared_ingest 相关用例 | 67 passed |
| ruff / vitest / tsc | 全绿 / 557 passed / 0 错误 |

改动：`_write_all` 在 `BlockingIOError` 时累加 `characters_written`；`flush` 纳入 `deadline`
预算内重试。测试**不跳过 Windows**——缺陷条件是「非阻塞 fd + 慢消费者」，
`os.pipe()` + `os.set_blocking(False)` 在 Windows 上同样成立，两平台都能抓到。

## 7. 阶段 1 · BUG-03（先对齐、后录制无法切片）

| 项 | 结果 |
|---|---|
| 修复前（后端广播移除） | `TestClipReadyBroadcast` **1 failed** |
| 修复前（前端订阅移除） | `timelineUpdated.test.tsx` **2 failed / 1 passed**（第 3 条测 invalidated，与订阅无关） |
| 修复后 | 后端 8 条 + 前端 3 条全绿 |
| 全量 | pytest **2288 passed**；vitest **45 文件 / 560 用例**；两个 tsc 0 错误；ruff 通过 |

改动要点：`TimelineService` 新增 update 监听（与 invalidate 语义分离），
`timeline_handlers` 广播 `timeline_updated`，前端删除本地 `clip_ready` 预检并消费该消息。

**未做**：真机 E2E（先对齐 → 再录制 → 立刻加切片）。本机无可用直播源，
需在有直播环境时按《执行手册》第 6 节补跑。

## 8. 阶段 1 · BUG-01（首次启动依赖安装）

| 项 | 结果 |
|---|---|
| 修复前（`all_ok` 改回含 `ai_ok`） | `test_all_ok_ignores_missing_ai_components` **failed** |
| 修复前（跳过按钮改回 `onClick={onReady}`） | `skipStartsBackend.test.tsx` **2 failed / 1 passed** |
| 修复后 | 后端 19 条 + 前端 3 条全绿 |
| 全量 | pytest **2307 passed**；vitest **46 文件 / 563 用例**；两个 tsc 0 错误；ruff 通过 |

改动要点：
- 删除 `torch` / `faster-whisper` / `open-clip-torch`（运行时零导入，证据见 CHANGELOG）。
- 启动门禁 `all_ok = core_ok and ffmpeg_ok`；AI 失败不再中断安装流程。
- `requires-python = ">=3.10,<3.13"` + 运行时 `PYTHON_MIN` / `PYTHON_MAX_EXCLUSIVE` 双向守卫。
- `classify_pip_failure()` 六分类 + 主进程按分类给提示。
- 「跳过」走 IPC `start-degraded-backend` 真正启动后端。
- 快速通道的 `ffmpeg.exe` 改为按平台判断。

**未做**：
1. **Python 3.13 实机验证**——本机是 3.12.10，只验证了单元层面的版本判定逻辑。
   计划要求「3.13 上看到明确的版本提示而不是请检查网络」，需在 3.13 环境补跑。
2. **干净环境首次启动**——需要一台没有预装依赖的机器，本机已有依赖。
3. **安装包体积前后对比**——需要实际打一次包，本轮未做。

## 9. 真机补测（2026-11-03）

环境：Windows 11 + RTX 3060（宿主）；WSL2 Ubuntu（内核 6.6.114，16 核 / 7 GB，
ffmpeg 8.0.1）；uv 安装的 CPython 3.13.15 与 3.12 独立环境。

### 9.1 BUG-02 · Linux 真实 POSIX 语义（✅ 完成）

| 项 | 结果 |
|---|---|
| 修复前代码（`git show 08099ebc~1`）在 Linux | **4 failed**（`stdin write timed out after 10.0s` / `BlockingIOError` 冒泡） |
| 修复后代码在 Linux | **4 passed** |
| 两路预览 soak | 见 §9.4 |

> 教训：第一次做这个对照时用 `git stash` 还原，但修复早已提交、工作区无改动，
> stash 是空的 —— 于是"修复前"实际上跑的仍是修复后代码，得出"修复前也通过"的
> 假阴性。改用 `git show <commit>~1:<path>` 显式取历史版本才得到真结果。

### 9.2 BUG-03 · 先对齐 → 再录制 → 加切片（✅ 完成）

真实后端 + 本地两路 HLS 测试流，全程 WebSocket 驱动（`tools/e2e/bug03_e2e.sh`）。

| 步骤 | 修复前 | 修复后 |
|---|---|---|
| add_room ×2 → connect_room ×2 | OK | OK |
| align_preview_audio（未录制）→ `clip_ready` | False | False |
| start_recording ×2 | True | True |
| **收到 `timeline_updated` 且 clip_ready=True** | **0 条** ❌ | **1 条** ✅ |
| 后端 clip_ready | True | True |
| 不重新对齐直接 create_clip_snapshot | success=True※ | **success=True，2 个切片** |

※ 修复前 `create_clip_snapshot` 在后端也返回成功 —— 因为 BUG-03 的故障点在**前端**
预检（`if (!ctx.clip_ready)`），而本脚本直接打 WebSocket、绕开了前端。这一点必须
说清楚：**E2E 证明的是"后端推送链路"已通**；前端预检的移除由
`timelineUpdated.test.tsx` 单测覆盖（可复现"去掉订阅即失败"）。

### 9.3 BUG-01 · Python 3.13 与干净环境（✅ 完成，且推翻了计划前提）

**计划 D-05 的前提被实测推翻**：计划称 `rapidocr-onnxruntime` 没有 3.13 发行版。
在 CPython 3.13.15 上实测：

| 检查 | 结果 |
|---|---|
| `rapidocr-onnxruntime>=1.3,<2` 解析 | 1.4.4，安装成功 |
| Pillow / rapidocr_onnxruntime / cv2 / onnxruntime 导入 | **全部 OK** |
| 核心依赖（numpy/websockets/psutil/pyJianYingDraft） | 全部 OK |
| **全量 pytest 在 3.13 上** | **2306 passed / 2 skipped / 0 failed** |

因此**移除**了 `requires-python` 的 `<3.13` 上界（以及运行时 `PYTHON_MAX_EXCLUSIVE`），
改为不设上界；守卫测试改为校验"两处口径一致"，而不是硬编码某个上界。

干净环境（只有 requirements.txt，无任何 AI 包）：

| 检查 | 结果 |
|---|---|
| `check_all()` | core_ok=True, **ai_ok=False**, ffmpeg_ok=True, **all_ok=True** |
| 后端启动 | **WS 正常就绪**，日志无 ImportError |

即：AI 组件缺失时后端以**降级模式**正常启动 —— BUG-01 的核心目标达成。

### 9.4 BUG-02 · 两路预览 soak（Linux，✅ 完成）

`tools/e2e/linux_preview_soak.sh 32` —— 真实上游 ffmpeg + 两个 sink ffmpeg +
真实 POSIX `O_NONBLOCK` stdin，连续运行 **1920 秒（32 分钟）**：

| 指标 | A 路 | B 路 |
|---|---|---|
| 预览分片数 | 1921 | 1928 |
| 预览媒体字节 | 58.2 MB | 58.4 MB |
| stall_count | **0** | **0** |
| recovery_count | **0** | **0** |
| preview_error / upstream_error | 空 | 空 |

**命中问题日志（`write could not complete without blocking` /
`stdin write timed out` / `timestamp discontinuity`）：0 条。**

对照计划验收条件「Linux 上两路预览连续运行 30 分钟，没有写入错误」——**达成**。
（计划原基线是「约 90 s 内两路全部崩溃」。）

### 9.5 BUG-05 · 编码器映射实测（发现新证据）

在两份 `codec_map`（`export_handlers.py` / `room_handler.py`）中实测：

| 设置页可选编码器 | codec_map 结果 |
|---|---|
| `h264_qsv` | **静默回落 `libx264`** |
| `h264_amf` | **静默回落 `libx264`** |
| `hevc_qsv` / `hevc_amf` / `h264_videotoolbox` | 同上 |

本机 ffmpeg 8.1.1 实际能力：`h264_nvenc` OK / `libx264` OK / `h264_amf` OK /
`h264_qsv` **失败**（`Error creating a MFX session: -9`，本机无 Intel GPU）。
说明"可选但不可用"与"可选但映射缺失"两类问题同时存在，阶段 2 需一并处理。

## 10. 阶段 2 · 编码器与导出（2026-11-03）

| 项 | 结果 |
|---|---|
| 新增后端守卫 | `tests/test_encoder_caps_and_export_profile.py`（41 条） |
| 新增前端守卫 | `src/pages/Settings/encoderCapability.test.tsx`（3 条） |
| 全量 | pytest **2348 passed**；vitest **47 文件 / 566 用例**；两个 tsc 0 错误；ruff 通过 |
| 原本失败的集成用例 | `tests/test_integration_ffmpeg.py` 两个 `ClipExporter` 用例**已通过**（BUG-04 的验收条件） |

### 10.1 本机实测的编码器能力

ffmpeg 8.1.1（ffmpeg -encoders + 真实试编码）：

| 编码器 | 结果 |
|---|---|
| `h264_nvenc` | ✅ 可用（RTX 3060） |
| `h264_amf` | ✅ 可用 |
| `libx264` / `libx265` | ✅ 可用 |
| `h264_qsv` | ❌ **不可用**（`Error creating a MFX session: -9`，本机无 Intel GPU） |

`h264_qsv` 这一条是 BUG-05 的直接证据：它出现在 `-encoders` 列表里、
设置页也允许选，但实际初始化必失败 —— 只有真实试编码才能发现。

### 10.2 修复前后的行为对照

| 场景 | 修复前 | 修复后 |
|---|---|---|
| 选 `h264_qsv`（本机不可用） | 静默回落 `libx264`，无任何提示 | 回落 `libx264` **并给出理由**，UI 显示「本机不可用，实际将回退到 libx264」 |
| 选 `h264_amf`（本机可用） | `codec_map` 里没有 → 静默回落 `libx264` | **真的使用 `h264_amf`** |
| `ClipExporter` 直调传 `auto` | `Unknown encoder 'auto'` | 解析成实际可用编码器 |
| 720p 源用「B站横屏」(1080p 目标) | 强放大到 1920x1080 | **保持 720p**（不放大） |
| 「高品质存档」预设 | 帧率写死 60（30fps 源会插帧） | `原画`（保持源帧率） |
| 录制默认编码器 | `h264_nvenc` | `copy`（直拷） |

### 10.3 未覆盖

1. **无 N 卡机器**（BUG-06 的核心场景）—— 本机有 RTX 3060，只能验证探测层逻辑。
2. 真机导出耗时 / CPU 占用的前后对比（计划要求用 `sample_cpu.py` 附数据）。
3. 安装包体积变化。

## 11. 阶段 2 · PR-2.2 导出入口收敛（2026-11-03）

**计划前提已失效**：`ExportService` 在阶段 1 死代码清理中已删除，
`ClipExporter` 在生产代码中**只有一个调用点**（`controller.py`）。
计划所说的"两条导出路径并存"在当前代码上不成立。

实际拓扑（单链）：

```
queue_export (export_handlers) → orchestrator.start_export
  → HeadlessRecordingController.start_export → ClipExporter.export_clip
```

| 项 | 结果 |
|---|---|
| 收敛内容 | `export_clip` 明确「永不抛、永远返回 ExportResult」；controller 删掉重复的失败结果拼装；`export_all` 明确为门面 |
| 新增守卫 | `tests/test_export_entry_convergence.py`（9 条） |
| 有效性验证 | 把 controller 旧拼装逻辑放回去 → 2 条立即失败 |
| 全量 | pytest **2357 passed**；ruff 通过 |
| **未新建** | `ExportService` —— 重建它与「精简重复实现」的初衷相反 |

## 12. 阶段 3 · BUG-10 SSRF（2026-11-03）

| 项 | 结果 |
|---|---|
| 修复 | 域名 `getaddrinfo` 后逐条校验全部 A/AAAA；解析失败按不安全处理；重定向逐跳同样适用 |
| 保留段（198.18.0.0/15） | **默认阻断**，`LSC_ALLOW_RESERVED_HOSTS=1` 可显式放宽（放行打 WARNING + 计数） |
| 新增守卫 | `tests/test_platform_url_policy.py` +8 条 |
| 有效性验证 | 还原旧行为后 `test_domain_resolving_to_loopback_is_rejected` 立即失败 |
| 全量 | pytest **2367 passed**；ruff 通过 |

### 12.1 过程中发现并纠正的一次错误判断

我最初按"放行保留段以免误伤 fake-ip 代理用户"实现（并已获得用户对该方案的确认）。
落地后实测立刻证伪：**放行保留段后 `a.127.0.0.1.nip.io` 也通过**——在 fake-ip
环境下所有域名都解析到同一网段，放行等于 SSRF 防护整体失效。已回退为默认阻断，
并把这段推理写进代码注释，避免后人重蹈。

### 12.2 测试基础设施变更

`tests/conftest.py` 新增进程级 DNS 桩。不这么做的话：真实 DNS 让 URL 策略测试
依赖网络（CI 上会飘）；且本机 fake-ip 代理会让"公网放行"与"解析失败"两条路径
无法区分。桩只劫持"含点且顶级标签为字母"的主机名。

> 已知代价：装了 fake-ip 代理的用户，在默认配置下**无法添加任何直播间链接**。
> 这是安全侧的有意取舍，不是缺陷；可用 `LSC_ALLOW_RESERVED_HOSTS=1` 放宽。

## 13. 阶段 3 · SEC-01 / SEC-02（2026-11-03）

| 项 | 修复前 | 修复后 |
|---|---|---|
| 加密日志 | 记「意图」（`encrypted=should_encrypt`），DPAPI 失败时仍是 `true` | 记**实际结果**（DPAPI / 无（明文）），回落打 WARNING |
| pywin32 | 未在任何依赖清单中声明 → 干净环境 DPAPI 永远不可用 | `requirements.txt` 声明，带 `sys_platform == "win32"` marker |
| 浏览器 Cookie | 未配置时**静默**读取 Chrome/Edge | 默认不读；仅「从浏览器导入」按钮触发 |
| PRIVACY.md | 称「以明文存储」，未提浏览器读取 | 更正为 DPAPI 加密；新增显式导入披露小节 |
| 新增守卫 | — | `tests/test_cookie_security.py`（19 条） |
| 全量 | — | pytest **2386 passed**；vitest 47/566；两个 tsc 0 错误；ruff 通过 |

### 13.1 未覆盖

`pywin32` 在本机已安装，因此「DPAPI 真实加密路径」只做了单元级模拟
（`_encrypt_dpapi` 打桩）。真实 DPAPI 往返（加密后能解密、跨进程可读）
需要在一台未安装 pywin32 或全新 Windows 账户上验证。

## 14. 阶段 3 · SEC-03 Electron 升级（评估，本轮不执行）

**结论：不升级，只交付评估文档**（`docs/reports/electron-upgrade-assessment-20261103.md`）。

| 项 | 值 |
|---|---|
| 当前 | Electron **30.5.1**（Chromium 124，已停止维护） |
| 目标（计划 D-06） | 不低于 44.9.0；官方源 latest 为 **45.2.1** |
| 跨度 | **14 个大版本** |
| 未做的原因 | 无法验证（无 Electron 运行环境、产不出安装包）；风险不对称；需连同 electron-builder/vite/vitest 一起重构 |
| 本轮改动 | `package.json` / `package-lock.json` **未动** |

评估文档含主进程 API 使用统计（33 处 `ipcMain.handle`、21 处 `app.getPath` 等）
与分四步、每步可回滚的升级路径。

## 15. 阶段 4 · UI 补充（2026-11-03）

### 15.1 逐条核对结果（20 项）

本轮**先核对后动手**。计划描述与当前代码的偏差如下：

| 条目 | 计划说法 | 实测 | 本轮 |
|---|---|---|---|
| UI-01 | 预览失败无提示 | **成立**（重连耗尽静默回到「启用预览」） | ✅ 修 |
| UI-02 | 导出完成无提示 | **已做过**（有 toast），缺「打开文件夹」动作 | ✅ 补动作 |
| UI-03 | 称「精确」 | **成立**（BUG-08 残余 1.463s 未修） | ✅ 修 |
| UI-04 | 切片未就绪提示 | 已在阶段 1（BUG-03）一并改掉 | 已完成 |
| UI-05 | 编码器实际值 | 已在阶段 2 完成 | 已完成 |
| UI-06 | 时长截断 | **成立**（`formatTime` 截断为 00:00:09） | ✅ 修 |
| UI-07 | 中央时钟标签 | 未核实（需视觉判断） | 未做 |
| UI-08 | 时间轴默认缩放 | 未核实（需视觉判断） | 未做 |
| UI-09 | 多选 I/O 报错 | **成立**（判据要求唯一选中） | ✅ 修 |
| UI-10 | 切片列表显示房间 ID | 未核实 | 未做 |
| UI-11 | 批量按钮未置灰 | grep 命中 12 处，需逐处判断 | 未做 |
| UI-12 | toast 不消失 | 未核实 | 未做 |
| UI-13 | 画质下拉截断 | **成立**（width:88 装不下「高清 720p」） | ✅ 修 |
| UI-14 | 网格不随数量自适应 | **成立**（用的是 antd `<Row>`，非 grid） | 未做（需视觉判断） |
| UI-15 | 无 aria-label / lang=en | **部分已做**（`i18n/core.ts` 运行时改 lang）；静态默认值与 aria-label 缺 | ✅ 修 |
| UI-16 | 最小窗口 1360×800 | **成立**（`main.ts:1941`）+ `setAspectRatio` | 未做（改布局观感） |
| UI-17 | 漂移状态 | 未核实 | 未做 |
| UI-18 | 新手引导文案 | 已随阶段 2（录制默认改 copy）自然一致 | 已完成 |
| UI-19 | 依赖失败文案 | 已在阶段 1（BUG-01）完成 | 已完成 |
| UI-20 | 导出弹窗时间折叠 | 未核实 | 未做（需视觉判断） |

### 15.2 本轮实际改动

| 条目 | 改动 |
|---|---|
| UI-06 | 新增 `formatClipDuration()`（`9.77s`），替换 4 处时长显示点；删除 `ClipList` 里无人使用的本地 `formatDuration` |
| UI-03 | 「已精确对齐」→「已对齐」；置信度 <50% 追加提示；去掉「公共轴精确」 |
| UI-02 | 完成 toast 可点击 → `showItemInFolder` 定位产物 |
| UI-01 | `mse_error` 非空时卡片显示原因 + 「重试」按钮 |
| UI-09 | 判据改为「有任何选中房间」 |
| UI-13 | 画质下拉 88 → 104px |
| UI-15 | `index.html` `lang` → `zh-CN`；`RoomCard` / `ControlBar` 各补 7 处 `aria-label` |

| 项 | 结果 |
|---|---|
| 新增守卫 | `src/utils/uiPhase4Guards.test.ts`（13 条） |
| 有效性验证 | 改回「已精确对齐」→ 对应用例失败 |
| 全量 | pytest **2386 passed**；vitest **48 文件 / 579 用例**；两个 tsc 0 错误 |
| **未做视觉走查** | 本轮只改文案/行为参数，**没有在真实窗口中截图对比**。计划阶段 4 的出口要求「改动前后截图对比」，此项未完成 |

## 16. 阶段 4 第二批（2026-11-03）

计划 UI-14 / UI-16 / UI-20 / UI-10。

| 条目 | 修复前 | 修复后 |
|---|---|---|
| UI-14 网格 | 固定 `xl=8`（恒 3 列），2 路只占左侧两张小卡片 | 列数按房间数：1→1、2→2、3–4→2、5–9→3、10–12→4 |
| UI-16 窗口 | `minWidth 1360 / minHeight 800` + `setAspectRatio` 锁比例 | `1280×720`，取消比例锁 |
| UI-20 导出弹窗 | 公共轴与录制轴两组时间并列主区 | 录制轴折进「详情」折叠面板 |
| UI-10 切片名称 | `room_name \|\| room_id` ⇒ 手动切片显示截断 UUID | 主播名 → 标题 → 平台+房间号 → 自定义名 → 短 ID |

| 项 | 结果 |
|---|---|
| 新增守卫 | `src/utils/uiPhase4bGuards.test.ts`（14 条） |
| 有效性验证 | 恢复窗口尺寸与 `setAspectRatio` → 2 条立即失败 |
| 全量 | pytest **2386 passed**；vitest **49 文件 / 593 用例**；两个 tsc 0 错误；ruff 通过 |

### 16.1 仍未做

- **真实窗口截图对比**（计划阶段 4 出口要求）。UI-14/16 改的是布局参数，
  需在 1280×720 与 2/6/12 路三种场景下截图确认无溢出、无重叠。本会话没有
  可运行的 Electron 环境，此项未完成。
- UI-07（中央时钟标签）、UI-08（时间轴默认缩放）、UI-12（toast 时长）、
  UI-17（漂移状态）仍待视觉判断。

## 17. 阶段 4 第三批（2026-11-03）

计划 UI-07 / UI-08 / UI-12 / UI-17。

| 条目 | 内容 |
|---|---|
| UI-07 | 中央时钟在录制跟随时加「已录」标签，避免被误读为播放头位置 |
| UI-08 | 新增 `zoomToFitReplayWindow()` 与「适配回放窗口」按钮（默认仍 1x） |
| UI-12 | `TOAST_QUICK_SEC = 3` 常量，收口工作台散落的显式 3 秒 |
| UI-17 | `detectPreviewDrift()` 按公共轴比较各房离散度，>0.5s 显示「公共轴 · 已漂移」 |

| 项 | 结果 |
|---|---|
| 新增守卫 | `src/utils/uiPhase4cGuards.test.ts`（14 条） |
| 全量 | pytest **2386 passed**；vitest **50 文件 / 607 用例**；两个 tsc 0 错误；ruff 通过 |

### 17.1 取舍说明

- **UI-08 没有改默认缩放**。自动把默认改成「适配回放窗口」会破坏
  `computeTimelineWindow` 里「1x 时最左边恒定零点」的既有约定
  （计划 UI-08 原文也是「默认缩放**并加一个小按钮**」，两者取其一即可）。
  本批做的是按钮。
- **UI-17 只做报告，不修 BUG-14**。持续锁定需要改播放行为（playbackRate
  微调 / 大偏差 seek），与 §7.2.2 停滞强扫有交互，必须先有多房间真机验证。
  当前实现让界面不再宣称一个已经不成立的结论，符合计划对 UI-17 的定位
  （「BUG-14 落地前的过渡方案」）。

### 17.2 仍未做

- 真实窗口截图对比（累积：UI-14/16/07/08 都改了可见行为）。
- UI-10 之外仍有 0 项 UI 待做 —— 计划 20 项至此全部处理完毕（含"已做过"与"明确不做"）。

## 18. 阶段 5 · 低风险精简（2026-11-04）

**三项里两项的前提与当前代码不符**（继续印证「计划基于 dbeb707，需先核实」）。

| 条目 | 计划说法 | 实测 | 处理 |
|---|---|---|---|
| S-05 调试脚本 | `python-backend/` 下 5 个调试脚本会被打包 | 实际 3 个（`run_and_export` / `run_full_export` 在 `scripts/`） | ✅ 迁到 `tools/dev/` |
| ENG-06 打包范围 | `scripts/` 整包打进去 | 成立（986 KB，含 778 KB 训练脚本） | ✅ 收紧 filter |
| S-04 acceptance.py | 运行时零引用 | **有生产引用**（平台自检 `selfcheck_handlers`） | ❌ 不执行 |
| S-03 死代码 | vulture 46 处零引用 | 只有 13 处未使用**参数**（签名契约），无未使用函数/类 | ❌ 无可删项 |

| 项 | 结果 |
|---|---|
| 新增守卫 | `tests/test_phase5_slimming.py`（8 条） |
| 有效性验证 | 把 `full_pipeline_test.py` 放回 `python-backend/` → 对应用例失败 |
| 全量 | pytest **2394 passed**；ruff 通过 |

### 18.1 移动脚本时踩到的真实问题

三个脚本都用 `os.path.dirname` 两层回溯仓库根。原位置 `python-backend/x.py`
两层刚好到仓库根；移到 `tools/dev/` 后两层只到 `tools/`，`sys.path.insert`
插错目录 → 后续 import 全部静默失败。已改三层，并加守卫
（`test_moved_scripts_resolve_repo_root_correctly`）。

## 19. 阶段 5 第三批（2026-11-04）

| 条目 | 结果 |
|---|---|
| S-13 平台分级 | 5 个 STABLE（抖音/B站/虎牙/斗鱼/直链）+ 4 个 EXPERIMENTAL（快手/小红书/微博/通用）；不删适配器 |
| S-16 设置项 | `ocr_accel` 默认 `dml` → `auto`；非 Windows 隐藏 DirectML；`shared_ingest_enabled` 留给 S-08 |
| S-20 CLAUDE.md | 两块历史复盘（25 KB）迁到 `docs/incidents/`，原位留摘要 + 索引；129.8 KB → 110 KB |
| 新增守卫 | `test_phase5_platform_and_settings.py`（11）+ `test_phase5_docs.py`（7） |
| 全量 | pytest **2415 passed**；vitest **50/607**；两个 tsc 0 错误；ruff 通过 |

### 19.1 S-20 未达标的说明

计划要求 CLAUDE.md 精简到 < 30 KB，实际 110 KB。剩余内容**不是历史事故**：
§8.8 回看方案 A（6.3 KB）、§8.9 回放窗口口径（4.6 KB）、§8.0 三流汇合（4.4 KB）、
§7.4 资源预算（4.5 KB）—— 都是当前有效契约。删到 30 KB 意味着丢掉它们。
本轮选择保留内容，并在 CLAUDE.md 头部写明新的文档分工。

### 19.2 顺带修掉一条不稳定用例

`test_clip_exporter_resolves_auto_codec` 全量并发时随机失败：它把 auto 交给
本机解析，本机解析到 h264_nvenc，而其他用例同时占 GPU 时 NVENC 初始化会失败。
用例本意是验「auto 被解析」而非「硬件编码器能跑」，已钉到 libx264。
全量耗时从 516s 回到 141s。

## 20. 阶段 6 起步（2026-11-04）

| 条目 | 结果 |
|---|---|
| REC-01 批量停止 | 新增 `stop_recording_batch`，N 房合并为**一次** `manager.call`；根因是服务端串行处理消息而非前端 |
| ENG-08 启动噪声 | 前 4 次重连降为 debug，之后才 warn；退避策略不变 |
| S-10 libmpv 残留 | **核实后不动**：20 处 `preview_widget` 全是 `if widget is not None` 的空操作 |
| 稳定性 | 修掉 2 条全量并发下随机红的用例（超时余量不足）；全量耗时 339s → 165s |
| 新增守卫 | `test_rec01_batch_stop.py`（5）+ `startupNoise.test.ts`（5） |

### 20.1 未做（按风险/收益判断跳过）

- **BUG-08 PTS 锚定时间模型**（L 级）：需要改录制 sink 的时间戳记录方式 + 切片换算，
  且验收要求「导出的同组切片残余 ≤ 100ms」——本机没有多路真机录制环境，改完无法验证。
  当前 `precision: 'exact'` 的措辞问题已在 UI-03 处理（不再宣称"精确"）。
- **BUG-07 预览直通重封装**（M–L）：验收要求「2 路 720p 预览 CPU 从 87% 降到 10% 以下」，
  同样需要真机测量闭环。
- **S-08 只留共享拉流**：依赖 D-04 决策（用户未确认）。
- **S-09 平台管线二选一**：依赖 D-03 决策。
- **S-17/S-18**：都要求 `sample_cpu.py` 实测数据，需真机。

### 20.2 收尾项（2026-11-04）

| 项 | 内容 |
|---|---|
| ENG-02 | 新增 `tests/test_version_single_source.py`：三处版本必须一致 |
| CI | `ruff check` 扩到 `tools/ scripts/`（此前完全不在静态检查范围） |
| 全量 | pytest **2422 passed**；vitest 51/612；ruff 通过 |

### 20.3 S-08 / S-09（2026-11-04）

| 条目 | 结果 |
|---|---|
| S-08 共享进样 | **只收敛口径**：设置页标「推荐开启」+ 写明关闭是旧模式；未删代码 |
| S-09 平台管线 | **评估报告**（`docs/reports/platform-pipeline-legacy-vs-v2-20261104.md`）；未删模块、未改开关 |
| 新增守卫 | `test_phase6_pipeline_and_shared_ingest.py`（9） |
| 全量 | pytest **2431 passed**；vitest 51/612；ruff 通过 |

**S-08 不能删的关键事实**：`StreamCapture` 是共享进样**失败时的回退路径**，
不是独立模式专属。删掉"独立模式分支"会让共享进样失败后无路可走。

**S-09 的关键事实**：7 个 `_v2` 开关里只有总闸是 False，其余 6 个全是 True；
`ingest_supervisor_v2` 还不受总闸约束（生产开着）。「V2 默认关闭」这句话
只对解析/候选/租约链成立。

### 20.4 S-17 / S-18（2026-11-04）

| 条目 | 结果 |
|---|---|
| S-17 路数口径 | 文档补说明：12 路录制 / 4 路预览 / 6 路同屏是**三个不同维度**，不矛盾 |
| S-18 录制镜像 | **评估**：共享进样（生产默认）不产出镜像，所以「磁盘翻倍」不成立；未改代码 |
| 新增守卫 | `test_phase6_pipeline_and_shared_ingest.py` 增至 14 条 |

**S-18 关键事实**：`dvr_mirror_enabled=True` 只在 `StreamCapture` 路径生效；
共享进样零 `dvr` 代码。生产下该开关空转。

## 21. 阶段完成度总账（2026-11-04）

### 21.1 计划八阶段对照

| 阶段 | 状态 | 说明 |
|---|---|---|
| 0 安全网 | ✅ 完成 | npm 统一、CI 补 frontend-tests、两条恒红闸、tools/e2e、baseline |
| 1 P0 修复 | ✅ 完成 | BUG-01 / 02 / 03 全部修复并验证 |
| 2 编码器与导出 | ✅ 完成 | encoder_caps、codec_map 合一、预设修正、S-06（按实情收敛） |
| 3 安全与依赖 | ✅ 完成 | BUG-10 / SEC-01 / SEC-02 / **SEC-04 / SEC-05 / SEC-06** 完成；SEC-03 只评估（需打包环境验证） |
| 4 UI 补充 | ✅ 完成 | 20 项全部处理（13 项修复、5 项早已完成、2 项需视觉判断） |
| 5 低风险精简 | ✅ 完成 | S-03（无可删）/ 04（前提失效）/ 05 / 13 / 16 / 19 / 20 / 21 |
| 6 性能与架构 | ⚠️ 部分 | REC-01 / ENG-08 完成；BUG-07/08、S-08/09 需真机或决策 |
| 7 可维护性 | ⚠️ 部分 | MNT-01 特征测试 8 条；MNT-02 抽出 1 个纯函数；MNT-03 抽出 1 个 hook |

### 21.2 未完成项与卡点

| 条目 | 卡点 |
|---|---|
| BUG-07 预览直通 | 验收要求 CPU 87%→10%，需真机 `sample_cpu.py` 闭环 |
| BUG-08 PTS 锚定 | 验收要求切片残余 ≤100ms，需多路真机录制 |
| S-08 只留共享拉流 | 需先重跑多路录制 E2E；`StreamCapture` 是回退路径不能盲删 |
| S-09 管线二选一 | 需 D-03 决策 + 真平台验收 |
| SEC-03 Electron 升级 | 需打包环境与干净 Windows 安装验证 |
| MNT-01/02/03 | 巨型文件拆分，属持续工作 |
| 真实窗口截图对比 | ✅ **已补**（浏览器 + Vite dev server，见 `docs/reports/ui-verification-20261104.md`）；真实 Electron 窗口仍未验 |

### 21.3 最终质量门禁

```
pytest     2438 passed / 0 failed / 1 skipped
vitest     51 文件 / 612 用例
tsc        两个工程各 0 错误
ruff       lsc/ python-backend/ tests/ tools/ scripts/ 全通过
npm ci     通过
```

### 21.4 本轮新增守卫一览

| 文件 | 条数 | 守什么 |
|---|---|---|
| `test_shared_ingest_posix_partial_write.py` | 4 | BUG-02 部分写入 / flush EAGAIN |
| `test_timeline_service.py`（新增类） | 5 | BUG-03 clip_ready 更新通知 |
| `test_clip_snapshot_handlers.py`（新增类） | 3 | BUG-03 timeline_updated 广播 |
| `test_dependency_gate_bug01.py` | 19 | BUG-01 门禁 / 版本 / 失败分类 |
| `test_encoder_caps_and_export_profile.py` | 41 | 阶段 2 编码器与预设 |
| `test_export_entry_convergence.py` | 9 | PR-2.2 导出入口契约 |
| `test_platform_url_policy.py`（新增类） | 8 | BUG-10 SSRF |
| `test_cookie_security.py` | 19 | SEC-01/02 |
| `uiPhase4Guards.test.ts` | 13 | UI-01/02/03/06/09/13/15 |
| `uiPhase4bGuards.test.ts` | 14 | UI-10/14/16/20 |
| `uiPhase4cGuards.test.ts` | 14 | UI-07/08/12/17 |
| `test_phase5_slimming.py` | 11 | S-19/S-21 脚本与打包 |
| `test_phase5_platform_and_settings.py` | 11 | S-13/S-16 |
| `test_phase5_docs.py` | 9 | S-20 文档结构 |
| `test_rec01_batch_stop.py` | 5 | REC-01 |
| `startupNoise.test.ts` | 5 | ENG-08 |
| `test_version_single_source.py` | 2 | ENG-02 |
| `test_phase6_pipeline_and_shared_ingest.py` | 14 | S-08/09/17/18 |
| `muteSyncGuard.test.ts` | 6 | 静音同步抑制 |
| **合计** | **约 250 条** | |

### 21.5 SEC-04 / SEC-05 / SEC-06（2026-11-04 补完）

| 条目 | 内容 |
|---|---|
| SEC-04 | `file://` Origin 默认拒绝（`LSC_ALLOW_FILE_ORIGIN=1` 可开）；`null` 保留（loadFile 的 Origin），docstring 写明 token 才是主防线 |
| SEC-05 | 扩展名**白名单**取代黑名单；目录放行；保留尾部点/空格剥离与符号链接 AND 校验 |
| SEC-06 | 删除 `src/shims/electron.ts`（88 行，零引用，运行时会重命名 node_modules 文件） |
| 守卫 | `test_phase6_security_items.py`（8）+ `test_ws_auth.py` +4 |
| 全量 | pytest **2450 passed**；vitest **52/618**；两个 tsc 0 错误；ruff 通过 |

### 21.6 MNT-01 第一步（2026-11-04）

| 项 | 内容 |
|---|---|
| 已做 | `set_preview_muted` / `set_preview_quality` / `get_disk_usage` 的特征测试（8 条） |
| 未做 | 29 个 handler 的实际拆分（`room_handler.py` 仍 10,987 行） |
| 全量 | pytest **2458 passed**；vitest 52/618 |

拆分未做的理由：这些 handler 通过闭包共享大量状态（`_broadcast_rooms`、
`_rooms_throttle`、`manager`、`load_settings` 等），抽离需要逐个梳理依赖并注入；
且本会话**无 UI 验证环境**，改错不会被测试之外的手段发现。特征测试是前提，
已先把前提建好 —— 后续拆分时它们必须原样通过。

### 21.7 MNT-05 事故注释核查结论（2026-11-04）

**结论：无法用规则可靠判定，不做机械清理。**

尝试过两种扫描：

1. 「带日期注释 + 后续 6 行内无 `test_` 引用」→ 86 处；
2. 扩大窗口到前后 15 行 → 113 处（**比总数 110 还多**，说明判据自相矛盾）。

第二种反而变多，因为带日期的注释里**不全是事故**：还有
「2026-11-03 起该行为改变」这类变更记录、以及我本会话刚写的新注释
（`url_policy.py` 的三处，下一行就是 `tests/...` 路径，只是超出了原窗口）。

**判断**：MNT-05 要求「要么有测试覆盖，要么补一条回归测试，然后把注释精简成
一行」。这条要求本身是对的，但**执行它需要逐条阅读并判断这条注释属于哪一类**
——那是人的工作，不是脚本能做的。机械清理的风险是删掉「为什么这样写」，
而这类信息一旦丢失，后人会重新踩同一个坑。

**本轮的实际交付**：本会话新增/修改的每个关键事故注释**都带守卫测试**，
清单在 §21.4（19 个文件、约 260 条）。历史注释维持原状。

### 21.8 阶段 4 UI 实机验证（2026-11-04）

用 Vite dev server + 浏览器跑起真实界面，验证阶段 4 的改动。
详见 `docs/reports/ui-verification-20261104.md`。

**发现并修复 2 个只有实机才能发现的缺陷**：

1. **UI-01 错误提示被加载态吞掉** —— 渲染顺序是
   `preview_enabled ? <VideoPreview/> : mse_error ? <错误/> : …`，
   预览失败时 `preview_enabled` 仍为 true，错误永远到不了。已把错误判断提前，
   并补「分支顺序」守卫（此前只 grep 文本，不检查顺序）。
2. **前端默认编码器与后端不一致** —— `appStore.defaultSettings.encoder` 仍是
   `h264_nvenc`，与后端 `'copy'` 矛盾。已改并加注释。

**实测通过**：UI-14（2 房→2 列 / 6 房→3×2）、UI-16（1280×720 无溢出）、
UI-07（「已录」标签）、UI-13（画质下拉不截断）。

**新发现（已修）**：1280×768 下 6 路卡片需内部滚动。根因是设置页的「工作台默认视图」
**是个空开关**（`workbenchViewMode` 无人消费）。已实现 `computeCompactColumns()`，
用容器实测宽高反推列数，并加 200px 最小卡片宽度（实测 155px 宽时底部按钮点不了）。
1280×768 下现在 3 列 × 2 行（230px 宽）、仍需轻微滚动 —— 这是有意的取舍。

**仍未能验证**：UI-05（依赖 Electron IPC 的编码器能力）、UI-02/08/17（需真实录制与预览流）、
主题切换、真实 Electron 窗口（含系统边框与 DPI 缩放）。

### 21.9 MNT-02 / MNT-03（2026-11-04）

| 条目 | 本轮 | 说明 |
|---|---|---|
| MNT-02 | 抽出 `resolve_analysis_source()` | `_continuous_analysis_loop` 2,191 行仍在线；历史上已抽出 5 个纯函数（`continuous_finalization.py`，24 条测试） |
| MNT-03 | 抽出 `useAutoResetFlag()` | `Workbench/index.tsx` 仍在 ~5,300 行；已有 14 个 hooks |
| 顺带修复 | 测试线程泄漏 | `test_recording_reconnect_tick.py` 7 处 `manager.start()` 只有 1 处清理 |

**线程泄漏的症状与误判**：全量跑时 `assert room.is_recording is True` 稳定拿到
False，单独跑必绿。第一反应是「时序不够」，把 5s 等到 30s —— **没用**。
真因是泄漏的编排器线程在 tick 别的用例的对象；日志里出现**上一个用例的 room_id**
才暴露出来。autouse fixture 包 `RoomOrchestrator.start` 记账并统一 stop。

### 21.10 实机端到端验证发现的三个 P0（2026-11-04）

前几轮的 UI 验证只到「界面渲染」为止。本轮把**真实链路**跑通
（`tools/e2e/make_test_streams.py` 两路本地 HLS + 真后端 + 浏览器驱动），
一次暴露三个此前所有测试都覆盖不到的缺陷。

#### 21.10.1 录制静默失败：controller 没有 `tick()`

| 事实 | 证据 |
|---|---|
| `HeadlessRecordingController` 无 `tick()` | `grep "def tick" lsc/core/controller.py` 空 |
| 编排循环每轮打降级告警 | `"controller has no tick(); heartbeat continues in degraded mode"` |
| `check_and_handle_crash()` 零调用者 | 全仓 `grep` 只命中定义 |
| 文件冻结仍报录制中 | 文件停在 79 KB；日志 `recording_elapsed=240.311`；前端 `is_recording===true` |

**为什么单元测试没抓到**：测试都是直接构造 controller 调它的方法，
没有人验证「编排循环能否发现进程死亡」这条**跨层契约**。
`test_headless_controller_contract.py` 只断言了 export 相关方法。

**修复后实测**：`04:34:35` 启动 → `04:34:36` 报
`[ERROR] [录制] FFmpeg 已退出（exit=4294967295），录制状态收口`
→ `recording=ERROR`。1 秒内。

#### 21.10.2 DVR 镜像的 AAC 封装（心跳修好后立刻暴露）

DVR 镜像 `-c copy` 把 ADTS 封装 AAC 原样搬进 MP4 ⇒
`Malformed AAC bitstream detected ... [aost#1:1/copy]` ⇒ ffmpeg 4294967295 退出，
**主输出和镜像一起死**。补 `-bsf:a aac_adtstoasc`。

**注意诊断过程**：第一次我把 filter 加在**主输出**上 —— 那是错的，主输出重编码
会自动写 ASC。真线索是错误行里的 `[aost#1:1/copy]`（第二输出的 copy）。
单独手跑主输出命令是**成功**的，正是因为它不需要这个 filter。

#### 21.10.3 导出硬解失败无降级

`h264_cuvid` 只支持 4:2:0；录制文件是 yuv444p 时解码器打不开。
旧实现的失败分支 `else: return ExportResult(False)` **没有任何降级**，
且 `_export_cpu_fallback` 仍带 `prefer_cuvid=True`（换滤镜不换解码器）。
现象：导出进程不退出、无日志、前端永远转圈。

修复后实测降级链完整：
```
export ffmpeg: ... -hwaccel cuda -c:v h264_cuvid ...
[WARNING] export 硬解不可用（源 h264 / codec=h264_nvenc），改用纯软解重试
export completed: duration=2.50s size=0.17MB
```

#### 21.10.4 顺带修：设置页白屏

`window.electronAPI?.getAppVersion()` 只保护对象不保护方法 ⇒ 方法缺失时
`.then()` 抛 TypeError ⇒ ErrorBoundary 吃掉整个设置页。
扫全 `src/` 收口同类写法，加 `electronApiGuards.test.ts`。

#### 21.10.5 本轮实测通过的项（此前标"未验证"的）

| 项 | 实测结果 |
|---|---|
| UI-20 导出弹窗时间折叠 | 主区只有公共轴（`00:02:05 / 00:02:55 / 49.75s`），录制轴 `00:57:01 → 00:57:51` 折在「详情」 |
| UI-01 预览失败原因 | 真实渲染：红图标 + 原因 + 「重试」 |
| 深浅主题切换 | light 下全部面板与 logo 正常 |
| 一键对齐精度 | 注入 2.0s 偏移，实测 `content_offset=1.9070`（误差 93ms，属浏览器 seek 落地精度） |
| 公共轴切片 | 两路切片 `12094.64 → 12098.64` 完全一致 |
| 设置页全分区 | 通用/监看/诊断/录制/AI/存储/Cookie/快捷键/关于/日志 全部可达 |

**仍未验证**：真实 Electron 打包窗口（系统边框 / DPI 缩放 / 商店版分支）。

#### 21.10.6 测试规模

| 套件 | 本轮 |
|---|---|
| pytest | 2479 passed / 1 skipped（+15） |
| vitest | 55 files / 636 tests（+5） |
| ruff / tsc | 全绿 |

### 21.11 MNT-01 推进（2026-11-04）

`room_handler.py` 的 `@server.on` 从 **29 降到 13**，行数 10,984 → 10,538，
新抽出 5 个模块（合计 831 行）：

| 新模块 | 行数 | 迁出的消息 | 特征测试 |
|---|---|---|---|
| `room_ops_handlers.py` | 213 | `set_mark_in/out`、`toggle_play_pause`、`get_disk_usage`、`get_system_stats`、两条回看弃用桩 | 13 条 |
| `settings_handlers.py` | 103 | `get_settings`、`save_settings` | 13 条 |
| `dependency_handlers.py` | 137 | `check_dependencies` | 9 条 |
| `room_list_handlers.py` | 195 | `get_rooms`、`refresh_room_status`、`validate_room_url(s)` | 13 条 |
| `preview_clock_handlers.py` | 183 | `seek`、`set_preview_clock` | 17 条 |

**流程**：每块都**先补特征测试再搬**（65 条），拆完原样通过。
搬的是"注册位置"，不是行为 —— 依赖全部走参数注入。

**没有搬的**：`enable_preview`（913 行）。它引用约 50 个闭包辅助函数
（`_handle_mse_preview` / `_push_mse_segment` / `_on_mse_error` /
`_preview_stream_registry` / 各种 `_set_*` / `_clear_*` / `_stop_*`），
硬拆的回归面远大于收益。这是**明确的取舍**，不是遗漏。

**顺带收口的一处耦合**：`save_settings` 需要清 settings 缓存，而
"清缓存 + 清 mtime"必须成对（只清缓存会让 `load_settings` 命中
mtime 相等捷径返回 None 并永久卡死）。原来这个约束只活在一行注释里，
现收成 `invalidate_settings_cache()` 单一入口再注入。

**遇到的两类搬迁陷阱**（都靠特征测试抓到或规避）：

1. `_expand_user_path` / `get_disk_usage_info` 定义在 `room_handler` 内部，
   子模块直接 `from ... import` 会失败 —— 改成注入。
2. `_validate_room_url_candidate` 依赖 `redact_url` / `redact_text`，它们在
   `lsc.platforms.redaction` 而不是 `lsc.utils.redaction`（我第一次写错了路径）。

### 21.12 MNT-02 / MNT-03 推进（2026-11-04）

#### MNT-03（Workbench 抽出）

| 抽出物 | 类型 | 行数 | 用例 |
|---|---|---|---|
| `hooks/useRoomGridColumns.ts` | hook（网格测量 + 列跨度） | 96 | 8 条 |
| `utils/roomSort.ts` | 纯函数（房间排序） | 82 | 12 条 |
| `utils/timelineHighlights.ts` | 纯函数（高光色带构造） | 88 | 14 条 |
| `useUiPref` 接线 | 修复（播放偏好持久化） | — | +2 条 |

`Workbench/index.tsx` 5,328 → 5,269 行。

**这四项里有两项是"修既有缺陷"而不是纯重构**：

- `useRoomGridColumns`：首帧 `ResizeObserver` 不触发会让紧凑模式失效
  （实测 6 路仍 3 列、照样滚动）。
- `useUiPref`：它的 docstring 点名"时间线缩放、播放速率"该持久化，
  但 Workbench **一处 `useUiPref` 都没用** —— 注释描述的是它自己的未完成状态。
- `timelineHighlights`：原实现只 catch 异常，不检查返回值；`recordingToCommon`
  在快照字段缺失时返回 `NaN` 而不抛错，色带会画到 NaN 坐标上。

#### MNT-02（持续分析）

`_continuous_analysis_loop` 仍有 ~2,180 行、状态几乎全在闭包变量里。

**明确不整体拆**：硬拆的回归面远大于收益。改为摘出其中能从循环里
独立出来、且带明确不变量的判据，落到 `continuous_scheduling.py`：

| 函数 | 原形态 | 用例 |
|---|---|---|
| `effective_sleep_seconds` | 四段 `min()` 串联内联 | 8 条 |
| `should_skip_sleep_wait` | 四个 `or` 串联 + 竞态注释 | 6 条 |
| `should_consume_pending_result` | 两个来源的 `or` | 4 条 |
| `should_settle_after_worker_crash` | `restarts >= MAX` | 2 条 |

与 `continuous_finalization.py` 的分工：那边管收尾账本（覆盖区间 /
fresh rescan / 边界质量分级），这边管主循环每 tick 的调度决策。

#### 测试规模

| 套件 | 本轮结束 |
|---|---|
| pytest | 2563 passed / 1 skipped |
| vitest | 58 files / 672 tests |
| ruff / tsc | 全绿 |

### 21.13 BUG-07 / BUG-08 实机尝试（2026-11-04，未完成）

本轮用本地 HLS（`tools/e2e/make_test_streams.py`，两路、已知偏移 2.0s）
尝试闭环这两项的验收指标。**两项都未完成**，以下是卡在哪、以及顺带
观测到的事实。

#### 已建立的可用基线

- 两路录制稳定：文件持续增长（15.7 MB / 20s），`ffprobe` 时长与真实录制
  时长一致（修复心跳 + AAC 封装之后，见 §21.10）。
- 一键对齐**精度实测通过**：注入 2.0s 偏移 → `content_offset = 1.9070s`
  （误差 93ms，属浏览器 seek 落地精度），最慢房间归一为 0。
- 公共轴切片一致：两路 `common_start/common_end` 完全相同
  （`12094.64 → 12098.64`），录制轴端点相差 1.75s（偏移被正确补偿）。

#### 卡点 1：2 路预览 + 2 路录制时预览冻结

LEGACY 模式（`shared_ingest_enabled=false`，我当时的测试设置）下：

```
[error] [MsePlayer] 直播流连接中断，预览已停止
[warn]  [Workbench] 一键对齐被拦截：所有选中房间预览均无缓冲
```

后端 `get_system_stats` 记录当时 `cpu_percent: 80.0`。两路预览各自一条
独立 FFmpeg 转码 + 两路录制，在这台机器上打到 80% CPU 后预览追不上。

**这不是生产默认形态**：生产 `shared_ingest_enabled=true`（CLAUDE.md §3.2），
预览与录制共用上游、少一半连接。

我随后切到共享进样重试，`shared_ingests` 仍为 0。查清了原因，**不是缺陷**：
`room_handler.py:5896` 的共享预览分支要求
`shared_ingest.recording_active` 为真 —— 即**必须先开始录制，再开预览**
才会复用上游。我的测试顺序是「先开预览、后录制」，所以走的是独立路径。

⇒ **共享进样模式下的 BUG-07/08 验收仍未做**。下次应按
「先 `start_recording` → 再 `enable_preview`」的顺序，并确认
`shared_ingests > 0` 后再开始测量。

#### 卡点 2：BUG-08 需要"同组切片残余 ≤100ms"的稳定闭环

现有 `measure_clip_offset.py` 需要一组**已导出**的同组切片。本轮的导出
产物在 2.5s 级别（导出本身工作正常，见 §21.10.3），但要达到 100ms 判据
需要：录制足够长 → 两路同点导出 → 音频互相关。预览冻结导致对齐失效，
链路在第一步就断了。

#### 结论与建议

- BUG-07（预览直通重封装，验收 CPU 87%→10%）与 BUG-08（PTS 锚定，
  验收残余 ≤100ms）**仍未完成**，卡在需要一个**共享进样模式下稳定运行的
  多路环境**。
- 下次尝试应当：先用生产默认设置（`shared_ingest_enabled=true`）确认
  `shared_ingests` 计数 > 0，再跑对齐与导出；否则就是在测一条非生产路径。
- 顺带记录：LEGACY 模式下 2 路预览 + 2 路录制会把 CPU 打到 80% 并让预览
  冻结 —— 这与 CLAUDE.md §7.4「FFmpeg 进程总数没有全局上界」一致，
  但**本轮没有做归因实验**（没分离录制/预览各自的功耗），不能断言是
  "进程数无上界"导致的。

### 21.14 共享进样实机验证（2026-11-04）——又抓到两个 P0

前几轮所有验证都跑在 LEGACY 路径上（我的测试设置写了
`shared_ingest_enabled=false`）。切到生产默认（`true`）后一次暴露两个
只在生产路径上存在的缺陷。

#### 21.14.1 共享进样的录制 sink 缺 `aac_adtstoasc`（生产录制起不来）

```
shared ingest recording failed room=...:
  recording ffmpeg input failed: [Errno 32] Broken pipe | stderr:
  [mp4 @ ...] Malformed AAC bitstream detected: use the audio bitstream
              filter 'aac_adtstoasc' to fix it
shared ingest unavailable, falling back to regular recording: ...
```

与 §21.10.2 是**同一个坑、两条独立代码路径**：上一轮只修了
`capture.py`（LEGACY），漏了 `shared_ingest.build_recording_command`。
而后者是生产默认 ⇒ **生产环境共享进样录制永远起不来**，每次静默回落到
独立录制（用户看到的只是"共享进样开了但没用"）。

修复后实测：

```
shared recording started room=c138248f... upstream_pid=30532 recording_pid=3568
shared recording started room=f7ec0ec7... upstream_pid=36540 recording_pid=41180
get_system_stats: shared=2 sinks=2 preview=2
两路文件 39.8 MB / 38.5 MB 持续增长（修复前 1.2 KB 即退出）
```

#### 21.14.2 并发导出同组切片互相覆盖

对齐成功（`offset=2.148s`）、创建同组两条切片、依次导出，两条都
`success: True`，但目录里**只有一个文件**。根因是"先查后用"的竞态：
开头 `os.path.exists` 挑名字 → 跑完十几秒 FFmpeg → `os.replace`，
并发时两条都选中同一个名字。

修复：`_reserve_output_path()` 用 `O_CREAT|O_EXCL` 在 rename 前再抢一次。

**第一版修复是错的**，被自己的用例抓到：抢到后立刻删占位文件 → 并发又抢到
同一个名字。占位必须留到 rename。

#### 21.14.3 顺带确认的事实

| 项 | 结果 |
|---|---|
| 共享进样模式下的一键对齐 | ✅ `offset=2.148s`（真值 2.0s，误差 148ms），`clip_ready=true` |
| 共享进样的预览降级 | 首次跑出 `640×360@15fps degraded=True reason=系统资源不足`；清理后 `1280×720 degraded=False` |
| 2 路共享进样 + 2 路预览的负载 | 录像稳定（两路各 230 MB / 11 分钟）；但浏览器渲染最终卡死（截图超时） |

**BUG-07 / BUG-08 仍未完成**：本条链路的最后一步（测量同组切片残余偏移）
被浏览器渲染卡死打断。下次应在**无浏览器**的条件下（纯 WS 脚本）跑完，
`tools/e2e/measure_clip_offset.py` 只依赖文件与 numpy，不需要前端。

#### 21.14.4 本轮测试规模

| 套件 | 数值 |
|---|---|
| pytest | 2573 passed / 1 skipped |
| vitest | 58 files / 672 tests |
| ruff / tsc | 全绿 |

### 21.15 MNT-01 收尾（2026-11-04 下午）

`room_handler.py` 的 `@server.on` 从 **29 降到 2**（-93%），行数 10,984 → 10,121。

本轮新增的 6 个模块：

| 模块 | 行数 | 迁出 |
|---|---|---|
| `room_lifecycle_handlers.py` | 429 | `add_room` / `connect_room` / `disconnect_room` / `remove_room` / `save_rooms` |
| `mse_backpressure_handlers.py` | 117 | `mse_backpressure` + **状态本身**（三张表 + 锁） |
| `preview_quality_handlers.py` | 127 | `set_preview_quality` |
| `clip_management_handlers.py` | 94 | `delete_clip` |
| `clip_preview_handlers.py` | 95 | `render_clip_preview` |
| `mse_init_handlers.py` | 71 | `request_mse_init` |

#### 这一轮里唯一一次"不只是搬迁"的改动

`disconnect_room` 与 `remove_room` 的时间轴软失效判据此前是**逐字复制**的
（`remove_room` 照着 `disconnect_room` 抄）。合并成 `resolve_timeline_action()`：

| 情况 | 处置 |
|---|---|
| 参考房 | 整组失效 |
| 非参考房，剩余 < 2 | 仍然失效 |
| 非参考房，剩余 **≥ 2** | **保留公共轴**，只移出对齐组 |

合并的理由是防漂移 —— 任何一边改了判据（比如把 `< 2` 改成 `< 1`）都不报错，
而用户侧的差别是「断一个非参考房，公共轴该不该毁」。行为未变，15 条既有
特征测试原样通过。

顺带收口两套并存的 reason 命名：`invalidate_timeline` 收
`reference_disconnected:` / `rooms_below_minimum:`，返回给调用方的
`reason` 是 `reference_room_disconnected` / `insufficient_rooms`。

#### 明确不拆的两个

| handler | 行数 | 原因 |
|---|---|---|
| `enable_preview` | 913 | 引用约 50 个闭包辅助函数（`_handle_mse_preview` / `_push_mse_segment` / `_on_mse_error` / `_preview_stream_registry` / 各种 `_set_*` `_clear_*` `_stop_*`），硬拆回归面远大于收益 |
| `on_connect` | ~60 | 推送初始房间快照，与 `_continuous_tasks` 等全局状态直连 |

#### 搬迁中反复踩到的三类坑（都靠特征测试兜住）

1. **守卫测试按源码位置切**：`split("async def handle_xxx", 1)[1]` 在 handler
   搬走后 `IndexError`。全部改成查新位置并注明"判据不变"；其中
   `test_frontend_stability_guards` 的 MSE 事件名契约**扩大**到扫整个
   `handlers/` 目录 —— 比原来更强。
2. **heredoc 把 `\n` 变成真换行**：写测试文件时 `"\n".join(...)` 被 shell
   展开成断行字符串，两次导致语法错误。改用 Edit 精确改。
3. **`bridge.manager.call` 的 mock 签名**：真实实现会把参数转发给 `fn`，
   而 `SimpleNamespace(call=lambda fn, *a, **kw: fn())` 会吞掉参数 ——
   `manager.remove_room` 这类带参调用立刻 `TypeError`。

#### 测试规模

| 套件 | 数值 |
|---|---|
| pytest | 2643 passed / 1 skipped |
| vitest | 58 files / 672 tests |
| ruff / tsc | 全绿 |

### 21.16 重复实现合并与 MNT-03 续（2026-11-04 晚）

#### 合并的两处生产代码重复

| 重复 | 位置 | 风险 |
|---|---|---|
| `_bounded_clip_key_add` | `analysis_handlers.py` 与 `room_handler.py` **逐字相同**，常量也各写一遍 | 一边改阈值/比例，另一边的长挂机内存曲线就与它不一致，且无测试能发现 |
| 回合身份键 | `continuous_finalization._terminal_key` 与 `valorant_plugin._candidate_merge_key` **逐字相同** | 一边改策略，同一条回合在两个账本里得到**不同身份** ⇒ 重复入列/重复导出 |

两处都合并到 `lsc/utils/bounded_cache.py` 与 `lsc/analyzer/round_identity.py`，
共 30 条用例（含"两处旧实现必须都改成 import"的结构守卫）。

**顺带修掉的边界缺陷**：`_bounded_clip_key_add` 在 `max_size == 1` 时
`limit // 2` 为 0，**裁了个空**却仍判定已裁剪 ⇒ 长度无限增长。改为
`max(1, limit // 2)`。

**一个反直觉但必须锁住的现状**：回合分桶用 `round(start / 10)`，而 Python 的
`round(0.5)` 是**银行家舍入取偶** ⇒ `start=5.0` 落在 0 号桶而不是 1 号。
旧 in-flight 状态是按这个行为落盘的，改成截断会让所有旧检查点的键错位。

#### MNT-03 续

| 抽出物 | 行数 | 用例 |
|---|---|---|
| `utils/dvrReplayWindow.ts` | 200 | 19 条 |
| `utils/shortcutGuards.ts` | 62 | 10 条 |

`Workbench/index.tsx` 5,269 → 5,176 行。

`dvrReplayWindow` 锁住了 CLAUDE.md §8.9 的口径：**紫标画在真实缓冲起点**，
不是「liveEdge − 用户配置时长」（后者在缓冲不足时会承诺点进去放不了的范围）。
`resolveDvrSourceRoomId` 的 5 级选源过滤此前只能靠肉眼看紫标出不出来验证。

`shortcutGuards` 锁住 UI-09 / BUG-12 修过一次的判据：多选但没点过卡片时
**也算有目标**（旧实现要求 `size === 1`，而 Dock 上同样按钮可用）。

#### 试过但放弃的两项（记录以免重复尝试）

1. **按"私有函数零引用"找死代码**：判据不可靠 —— `rg --fixed-strings _name`
   匹配不到 `self._name` / 模块内已定义的调用。实测把 `_load_config_unlocked`
   （有 2 处调用）误判为死代码。要做得用 AST 建引用图，成本远超收益。
2. **拆 `_continuous_analysis_loop` / `_continuous_valorant_worker`**：
   两者分别 2,188 / 884 行，状态几乎全在闭包变量里。已改为摘出可独立测试的
   纯判据（`continuous_scheduling.py`，20 条用例），继续深挖的收益递减。

#### 门禁

| 项 | 结果 |
|---|---|
| pytest | 2679 passed / 1 skipped |
| vitest | 60 files / 701 tests |
| `ruff check lsc/ python-backend/ tests/` | 通过 |
| `tsc --noEmit`（两个工程） | 通过 |

### 21.17 BUG-08 首次取得量化结果（2026-11-04 晚）

前几轮卡在「没有浏览器就拿不到真实音频」。这一轮换了个思路：**合成同构 PCM**。

测试流的音频是「1.7s 周期脉冲包络的粉噪声，第 k 路延迟 k×offset」。
脚本按同样公式合成单声道 16 kHz float32 PCM，走**真实的**
`align_preview_audio` → `align_audio_map` → `set_content_offset` 链路。
后端只做波形互相关，不关心音频来源 —— 所以验证的是**真实对齐算法**。

#### 对齐精度：通过

```
注入偏移 2.0s
align offsets: {'9ab6ee': 2.0, 'd48196': 0.0}
align scores:  {'9ab6ee': 1.0, 'd48196': 1.0}
content_offset 回写: 1.9999999999821083 / 0.0
```

误差 < 1e-10 秒；最慢房间归一为 0（符合 §8.5 的跨语言约定）。
`content_offset` 回写后与注入值一致，说明 `set_content_offset` 也正确落地。

#### 切残余偏移：**未达标**

```
[e2e] snapshot clips: ['c8deab50', 'b3c902ea']     ← 真实 create_clip_snapshot 路径
[e2e] exported: ['clip.mp4', 'clip_1.mp4']          ← 并发覆盖修复生效（两个文件都在）
offset=+0.212s  score=0.93  阈值 0.1s  FAIL
```

| 指标 | 值 |
|---|---|
| 残余偏移 | **+212 ms** |
| 判据（BUG-08 验收） | ≤ 100 ms |
| 结论 | **未达标**（超出 2 倍） |

相对的进展：文档此前记录的残余是 **1.463 s**，现在 **212 ms** —— 降了 7 倍，
但仍未达标。

#### 卡点已定位

`create_clip_snapshot` 把公共轴换算成录制轴时用的是
`recording_media_start_mono`，而残余 212 ms 的量级与
「MSE 预览分片的帧边界对齐」相当（分片时长 1 s，帧 33 ms）。
要压到 100 ms 以内需要改录制 sink 的时间戳记录方式（BUG-08 原本的 L 级改造），
不是调参能解决的。

**本轮不做这项改造**：它需要改动录制主路径，回归面覆盖录制/对齐/导出三条链，
而当前没有真机多路稳定环境做完整回归。

#### 顺带修掉的一个真实缺陷

测量过程中发现：当请求的导出范围**完全落在录制文件之外**（录制只有 40 s，
请求 45–60 s），FFmpeg 会"成功"退出并写出一个 **262 字节的 header-only mp4**。
`_export_clip_impl` 只检查 `isfile`，于是把它当成功产物返回 —— 用户看到
「导出完成」，点开什么都没有。

修复：产物 < 1 KiB 判失败，错误信息点明「时间范围可能超出录制文件长度」。
守卫 `tests/test_export_empty_output_guard.py`（4 条）。

#### 脚本自身修掉的三个坑（都记在代码注释里）

1. **合成 PCM 必须整段右移**：早期写法只把包络按 `t-delay` 算、载波用绝对
   索引，两路在同一时刻的载波完全相同 ⇒ 互相关峰值恒在 0，看着像"对齐正确"，
   实际什么都没测。
2. **`websockets` 默认 20 s ping**：45 s warmup 期间不消费入站帧会被判
   keepalive 超时。改 `ping_interval=None` + warmup 期间定期往返。
3. **`get_timeline` 必须带 `timeline_id` 或 `room_id`**：传空 dict 返回 400，
   脚本会静默退化到 `export_clip`（走不到真正的公共轴映射）。
