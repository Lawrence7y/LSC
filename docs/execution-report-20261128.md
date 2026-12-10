# LSC 优化续做记录 · 2026-11-28

依据《LSC_优化计划与清单》《LSC_Agent 执行手册》和深度分析报告。起点是 `sync/local-vs-github-20261018` 的 `978a0370` 和已有工作区改动。本轮由 DeepSeek V4.1 Flash 子代理参与实现与验证。

## 阶段 2

| 条目 | 实施结果 |
| :--- | :--- |
| PR-2.2 / S-06 | 手动、AI、按切片 ID 导出继续使用 WS 队列。`ClipExportService` 统一管理任务和子进程，覆盖取消发生在 FFmpeg 进程登记之前的情况。 |
| PR-2.3 / BUG-06、S-14 | 新安装录制默认直拷。已有编码器首选正常读取，旧配置缺少编码器时据已有转码字段确定默认值。共享和独立录制的直拷路径都忽略转码参数。 |
| PR-2.3 / UI-05、UI-18 | 设置、录制规格和导出预设显示解析后的编码器或缺少 FFmpeg 的状态。不可用的硬件选项置灰。新手引导说明首次录制默认直拷。 |
| PR-2.4 / EXP-01 | 导出预设和参数构建迁入统一模块。B 站横屏保持 720p 16:9 源尺寸，其他宽高比等比缩小并补边，高品质存档保留源帧率，小文件优先硬件 HEVC。 |
| 实测补充修复 | FFmpeg 无媒体包输出时，切片任务返回失败并清理临时文件。同步执行和带进度回调两条路径的真实回归均通过。同名并发导出取得不同文件名，并保留两份产物。 |

## 桌面实测发现并修好的缺陷

隔离 GUI 副本（独立 `userData`、独立端口回退到 19877、临时输出目录）实测录制界面，得到三条结论：

| 问题 | 处置 |
| :--- | :--- |
| 核心依赖就绪但安装标记缺失时，启动页停在 0% 且「跳过」按钮只在错误态渲染 | 该状态改为可选择的提示态，复用既有的「重试安装 / 跳过（部分功能不可用）」，跳过路径仍走降级启动 || 设置页「NVENC 硬件加速」读历史字段 `nvenc`，后端自 PR-2.3 起只发 `encoders` | 改为读逐编码器能力表，显示真实可用的硬编或「不可用（将使用 libx264）」 |
| 设置抽屉层级高于录制规格弹窗，先开设置再点「开始录制」时规格弹窗被整块盖住 | 规格弹窗显式提高层级 |

已确认正确的部分：录制规格弹窗默认「原画直拷」，分辨率/帧率/码率/CRF/音频五项全部置灰；切到软件编码后五项恢复可编辑；不可用的 NVIDIA / Intel / AMD 选项置灰并给出「实际将使用 libx264」；实际录制的 FFmpeg 实参含 `-c:v libx264 -crf 23 -preset medium -c:a aac -b:a 128k`。

CRF 滑块此前用 `aria-label` 挂在 Slider 上（antd 不认，实测 `ariaLabel: null`），已改用 `ariaLabelForHandle`。

**启动页这一项改了三轮才对，过程记下来**：

| 轮次 | 修法 | 结果 |
| :--- | :--- | :--- |
| 1 | 判定写在 `doCheck()` 里 | ❌ `App.tsx` 传 `autoCheck={false}`，那段代码在生产路径上永不执行 |
| 2 | 新增 effect，依赖 `[status, depResult]` | ❌ 与后面的 `[initialError, initialStatus]` effect 抢执行顺序，`status` 被写回 `installing` |
| 3 | 渲染期派生 `viewStatus` / `viewErrorMessage` | ✅ 四个渲染分支全改用它，无竞争 |

第三轮实测（全新 userData，条件 `core_ok=true, ai_ok=false, all_ok=true, deps_complete=false`）：`.error-area` 出现、文案逐字一致、`.error-area` 内「重试」81×32 与「跳过（部分功能不可用）」185×32 均可点（`elementFromPoint` 命中自身），真实 `button.click()` 点「跳过」后 `splashVisible=false`、`startupPhase=ready`、`degraded=true`、`missingOptionalModules=[PIL, rapidocr_onnxruntime, cv2]`、进入 `#/workbench` 且后端已连接 —— 没有走 `skipDependencyInstall()` IPC 兜底。

这条的教训：**判定要放在渲染期或纯函数里，不要放在会被其它 effect 覆盖的 state 上**；而且必须先确认那段代码在真实入口上可达。

## 运行证据

- Windows 改动前全量 `pytest` 为 2,424 项通过。临时目录安装锁定的 615 个前端依赖，复测两套 TypeScript 检查和 Vitest 642 项通过。重连测试改为显式推进计时器并等待新连接，修正了旧定时器在测试退出后抛错的问题。
- 五个内置预设均用真实 FFmpeg 导出并由 ffprobe 检查。软件编码场景由禁用硬件探测模拟。B 站横屏保留 1280×720 输入尺寸，640×480 源补边至 1920×1080。存档保留 30 fps（2 秒 60 帧），小文件在硬件 HEVC 缺失时用 H.264 输出 24 fps（2 秒 48 帧）。
- Ubuntu WSL / Python 3.12.15 复跑 POSIX 部分写入回归为 8 项通过。初次前置依赖只安装了这组测试所需包，pytest 对缺少 `pytest-asyncio` 配置项给出一条警告。
- Windows 第一轮后端 WS 验收完成双路连接、MSE 片段接收、先对齐后录制的 `clip_ready` 更新和同组快照。非周期合成 PCM 对齐返回 `2.000s` / `0.000s`，仅用于验证协议和对齐归一。第一轮录制产物只有开头几帧，切片精度指标待有效产物重测。第一轮批量停录触发控制器返回值解包错误。日志见 [后端实测记录](../.runtime/e2e-20261128-130954-eaac3b/logs/backend.log)。
- 第三轮（run3，共享进样 + 隔离 `output_dir` + 独立 `LSC_CONFIG_PATH`）实测共享拉流双预览在默认「高清」档产出真实 MSE 帧（30 秒 63 帧 / 19.9 MB，未降级），并录出有效文件 `2026-11-28_13-56-26_至_2026-11-28_13-57-11.mp4`（h264 854×480 + aac 48 kHz、45.088 秒、1,091,892 字节，`finalization_state=completed`）。
  ⚠️ **这次录制成功不能当作"生产没问题"**：它用的是 PATH 上的 gyan ffmpeg 8.1.1，该构建会**自动插入** `aac_adtstoasc`；生产捆绑的是 BtbN 构建（`dependency_manager.py`），在同样命令下不插，`empty_moov` 对 ADTS AAC 直接失败（见下一节）。

## 录制产物只有开头几帧：根因是 `empty_moov`，不是缺 bitstream filter

用**生产捆绑的 BtbN ffmpeg** 跑真实 argv 做 A/B（上游 mpegts 管道）：

| 命令组合 | 结果 |
| :--- | :--- |
| 共享录制 sink，`frag_keyframe+empty_moov+default_base_moof` | rc=4294967295，`Malformed AAC bitstream detected`，产物 0.280 s / 16,045 B |
| 共享录制 sink，`frag_keyframe+default_base_moof` | rc=0，产物 10.088 s / 458,612 B，全轨解码干净 |
| `StreamCapture` 双输出（主 + `-c copy` 镜像）旧配方 | 主 18,607 B / 镜像 16,025 B，约 0.3 s 即停 |
| 同上新配方 | 主 458,996 B 10.09 s + 镜像 458,924 B 10.09 s |

结论：把录制输出里的 `empty_moov` 去掉即可（`capture.py` 的镜像输出与 `shared_ingest.py` 的录制 sink），主输出的 `frag_keyframe+faststart` 不动。**不加** `-bsf:a aac_adtstoasc`：去掉 `empty_moov` 后 FFmpeg 的 `autobsf` 会按实际编解码器自动插入，而写死该 filter 在 MP3 源上直接报 `Codec 'mp3' is not supported`、主输出与镜像都变 0 字节；AC3 源在旧配方下报 `Cannot write moov atom before AC3 packets`，新配方正常。

边录边读语义未变：首个 moof+mdat 完整可读的时刻两种配方都是 5.69 s；`Fmp4BoxSplitter` 的 init 段仍是 ftyp+moov，前缀 mdat 会被正确吞掉；`default_base_moof` 保留，从任意 moof 边界续读不依赖文件绝对偏移。唯一差异是首个索引条目的 `tPtsSec` 从 `0.0` 变 `null`，轴偏移推迟一个 fragment 发出，首播落点不受影响。
- 第一轮临时实例启动前遗漏显式录制目录。产品自愈扫描了默认目录，并记录一段旧录像及其 DVR 镜像的改名。自愈日志只记录文件名，后续只读核对发现定稿文件，未独立核实改名前内容。后续实例都在启动前设置临时 `output_dir`。
- E2E 测试流生成器现在为每次测试创建独立目录。对已有目录实测退出码 2，原文件保留。Electron 开发模式下可显式放行本地测试流，并有后端环境白名单契约回归。

## 依赖升级（PR-3.3 / SEC-03、SEC-06）已在隔离目录验证，尚未落到工作区

在全新临时副本里完成，仓库依赖树与锁文件未改：

| 项 | 结果 |
| :--- | :--- |
| 目标版本 | electron 44.11.6、electron-builder 26.18.0、vite 6.4.6、vitest 与 coverage 4.1.12、happy-dom 21.0.4、sharp 0.35.5、plugin-react 5.2.0、react-router-dom 7.18.7、@types/node 22 |
| 安装 | `npm ci` 通过，559 包。npm 10.9.7 无法解析新依赖树（arborist `edgesOut` 递归溢出），改用**临时目录内的 npm 11.21.3**，不装全局、不改 `.npmrc` |
| 漏洞 | `npm audit --omit=dev` 0 项；全量 0 high / 0 critical，剩 6 moderate 全在 electron-builder 链且不进运行时 |
| 门禁 | 两套 TypeScript 检查、Vitest 645 项、`vite build`、`electron-builder --dir` 全部通过；产物含全部 extraResources，未签名 |
| 迁移 | `App.tsx` 删除 v7 已默认的 `future` 属性；`src/services/fmp4Box.js`（与 `.ts` 同名的编译产物）移出，否则 Vite 6 优先解析 `.js` 导致 `readBoxHeader` 导出丢失；新增 3 条路由守卫 |
| Electron 二进制 | v44 无 postinstall，改为惰性下载，`npm ci` 后零脚本即可用；npm 11 需要 `allowScripts` 放行 `esbuild` 与 `electron-winstaller` |

仓库侧的 `src/services/fmp4Box.js` 也按同一结论移出到 `.runtime/artifacts/`（保留原件）。移出后仓库内 `vite build` 由失败转为通过。

**未做**：Electron 44 的运行时 E2E（预览/录制/回看）与 NSIS 安装包实测。计划把这项列为独立 PR 且要求完整 E2E，因此本轮不把版本升级落到工作区，只保留已验证的清单与锁文件在 `.runtime/artifacts/pr-3.3/`。

## 本轮发生的两次误启动（如实记录）

1. 第一轮临时实例启动前没有预写隔离 `output_dir`，产品启动自愈扫描了默认录制目录，并记录一段旧录像及其 DVR 镜像的改名。自愈日志只有文件名，事后只读核对到定稿文件存在，**无法证明改名前的内容与现在一致**。之后的实例全部预写临时目录。
2. 验证打包产物时执行了 `release\win-unpacked\LSC 直播切片系统.exe --version`。该参数在打包产物上不进入 CLI 分支，直接拉起了 GUI 与后端约 27 秒。影响：`%APPDATA%\lsc-electron\app-settings.json` 被重写为默认值（`autoLaunch: false`、`minimizeToTray: false`、`locale: zh-CN`），Chromium 缓存与 `Preferences` 时间戳更新。**未**产生录制、预览、房间、导出，`settings.json`（9 月 19 日）与 `recording_history.json`（9 月 24 日）时间戳未变。若要复核，请检查「开机自启 / 最小化到托盘 / 语言」三项是否被重置。

## 批量停止与收尾（REC-01 收口）

第一轮 WS 实测暴露三条真实缺陷，均已修复并有回归：

| 缺陷 | 修复 |
| :--- | :--- |
| `stop_recordings` 与单路 `stop_recording(wait_for_finalize=True)` 都抛 `cannot unpack non-iterable bool object`，两路全失败、`recording_stopped` 零广播、`is_recording` 收不回来 | 停止结果收归一处归一化：bool 直接取，历史三元组取首项。回滚到改动前可 6 房全部复现，修复后 0 次 |
| 管理端停录从不广播 `recording_stopped`，前端 `useWebSocket` 只在该事件里收回 `is_recording` | 现在恰好广播一次，`reason=manager_stop`；守卫从「0 次」升级为「恰好一次 + reason + 空 message」 |
| worker 线程里直接 `EventBus.emit` 被线程门禁静默吞掉（无日志） | 广播经 `submit` 投回编排线程；三条停止路径共用同一个收尾函数，避免口径漂移 |

并发判据改为同步原语（在场计数 + Event + 观察线程），整个测试文件不再有 `elapsed <` 之类的计时阈值 —— 同一实现全量并发实测在 219~664 ms 间浮动，阈值化必然误报。

## 双路预览 30 分钟稳定性（BUG-02 验收）

WSL Ubuntu 26.04 / Python 3.12.15 / ffmpeg 8.0.1，共享进样双路 MSE 预览，隔离 `LSC_DATA_DIR`、`LSC_CONFIG_PATH` 与临时 `output_dir`，单次 WS 连接持续 1800 秒：

| 指标 | 房 a | 房 b |
| :--- | :--- | :--- |
| 片段数 / 字节 | 1,801 / 583,479,573 | 3,001 / 583,827,825 |
| 墙钟跨度 | 1,800.02 s | 1,799.28 s |
| 最大到达间隔 | 2.93 s | 2.13 s |
| 超过 5 s 的间隔 | 0 | 0 |
| 重连 / MSE 错误 / WS 掉线 | 0 / 0 / 0 | 0 / 0 / 0 |
| 静默时长 | 0.03 s | 0.85 s |

基线是 POSIX 上约 90 秒崩溃，此处 30 分钟零写入错误、零重连。证据：`.runtime/soak-wsl-20261128/evidence/{checkpoint,final,events}.json*`。

**测量口径警示**：采集脚本早期输出的 `media_avail_sec`（a 24.57 s / b 19.7 s）**不可信**，它把跨归一化周期的 `bmd` 累加当成了媒体时长；本表**没有引用**该字段。可信的是 `seg_count / wall_span`（a 1.001 段/秒、b 1.668 段/秒，后者是音频与视频各出一片导致的合法密度差异）、`max_gap`、`silence` 与 `reconnect=0`。

## 导出被 cuvid 色度限制吞掉（本轮新发现）

产品导出在 4:4:4 录制文件上整体失败：

```
[h264_cuvid] Codec h264_cuvid is not supported with this chroma format.
[dec:h264_cuvid] Error while opening decoder: Invalid argument
```

原因是 `input_hwaccel_args(prefer_cuvid=True)` 无条件给 `-c:v h264_cuvid`，而这条失败出现在**无 GPU 滤镜**的分支上，不会触发既有的 `_export_cpu_fallback`（它只挂在滤镜分支）⇒ 每次导出都失败。同一文件上 `-hwaccel cuda`（不带 cuvid）与纯软解都 exit=0。

修复：`probe_video_stream` 增加 `pix_fmt`；`input_hwaccel_args` 新增 `pix_fmt` 形参，只有 4:2:0 族（`yuv420p`/`nv12`/`yuv420p10le`/`p010le`/`p016le`/`yuv420p12le`）才加 `-c:v *_cuvid`，4:4:4 / 4:2:2 / 未知一律只留 `-hwaccel cuda`（FFmpeg 自己回落软解）。`ClipExporter` 新增 `_probe_source_pix_fmt` 并在两处调用点传入。守卫用例覆盖 3 种会被拒的色度与 3 种可用的色度。

**修复后产品导出路径实测通过**（同一 run3 实例、捆绑 ffmpeg、重启加载新代码）：导出日志变为 `hwaccel=-hwaccel cuda`（不再带 `-c:v h264_cuvid`），两次 `export_clip_by_id` 均 `success / precision=exact`，产物 208,483 B 与 206,660 B、时长均精确 8.000000 s、854×480，无 `clip_failed`、无 GPU→CPU 回退。同轮对齐仍为 `a=2.0000000524 / b=0`、score 0.935、`clip_ready=true`。

**需要负责人拍板的后续项（本轮未改）**：共享 sink 与 `.dvr.mp4` 镜像录出的是 `yuv444p`（High 4:4:4 Predictive），而 legacy 主输出是 `yuv420p`（High）。原因是 legacy 的 `_build_encoder_args` 钉了 `-pix_fmt yuv420p`，而 `ExportProfile.ffmpeg_video_args`（共享 sink 走这条）**完全没有 `-pix_fmt`**，镜像又是 `-c copy` 所以跟着变 4:4:4。实测后果：legacy 的 yuv420p 产物配 `-hwaccel cuda -c:v h264_cuvid` 正常（8.000 s / 210,689 B），共享 sink 的 yuv444p 产物同命令 exit=−22 / 0 字节。也就是说 cuvid 门禁只是止血，**根因是录制侧没有统一钉 `yuv420p`**。

只读单变量对照（同一源、同一编码参数、唯一差异是 `-pix_fmt`，各 20 s）：

| | 现状（无 `-pix_fmt`） | 加 `-pix_fmt yuv420p` |
| :--- | :--- | :--- |
| 产物 pix_fmt | yuv444p（High 4:4:4 Predictive） | yuv420p（High） |
| 大小 | 495,578 B | 510,076 B（+2.9%） |
| 同命令 + `-c:v h264_cuvid` | exit=−22 / 0 字节 | exit=0 / 138,373 B |
| SSIM / PSNR（对 crf 0 参考） | 0.795480 / 16.59 dB | **0.797646 / 16.73 dB** |

即补 `-pix_fmt yuv420p` 后体积 +2.9%、客观画质略升、硬解恢复可用（对照组是合成 `testsrc` 图案，真实内容差异可能更大）。这会改变录制产物的编码参数，按计划要求先由负责人决定，本轮不动。

## 残余偏移：本轮**未能验收**

`tools/e2e/measure_clip_offset.py` 未通过校准，因此「同组切片残余偏移 ≤100ms」这一项本轮**没有可信数据**：

| 校准样本 | 期望 | 工具读数 |
| :--- | :--- | :--- |
| 同一文件自比 | 0 | −0.000 s，score 1.00，OK |
| 切片延迟 0.2 / 0.5 / 1.0 s | +0.2 / +0.5 / +1.0 | **三档同为 −0.638 s** |
| `adelay=500` | +0.5 s | −0.159 s（独立 numpy 互相关为 +159.3 ms） |

已排除窗口构造（5 s 与 8 s 窗口同读数）与搜索范围（`--max-lag` 0.8 与 2.0 同值）。真实测得的两条切片差值为 −0.659 s，但同一批校准证明该读数不可采信，**不作为缺陷证据**。

另外，`tools/e2e/make_test_streams.py` 注入的 2 s 偏移在本机复现不出来：对同一内容窗口的两路真实音频做直接互相关，最强峰 lag = −147 samples（−0.0092 s）、score 0.07。这套夹具与测量工具都需要单独修，`tools/e2e/README.md` 里「两路偏移 2.0 s → 测得 +2.000 s」的历史记录在本机不成立。

**对齐本身是准的**：两路真实 MSE 音频（各 8.000 s PCM）算出 `offsets a=1.9999998770 s / b=0`（预期 2.0 s，差 1.2×10⁻⁷ s）、score 0.9667、reference=b；录制后复核同一组 offsets，`clip_ready=true`，同组快照的两个 `recording_to_common_delta` 差值 1.2659999 s 与两条录制起点差 1.266 s 自洽。`request_mse_init` 补发也验证通过（第二路开启后对第一路补发，收到 1,290 字节新 init）。

## 完整链路留档（shared=true，产品导出路径）

同一实例、捆绑 ffmpeg、`settings.json` 与 `lsc_config.json` 都显式 `shared_ingest_enabled=true`：

| 环节 | 结果 |
| :--- | :--- |
| 预览 | 两路 `shared ingest preview-only started`，1280×720，`degraded=false` |
| MSE 音频 | a `init=1/seg=16/5,200,628 B`、b `init=1/seg=17/5,529,799 B`，各 8.000 s PCM |
| 对齐 | `offsets {a: 1.9999999675, b: 0.0}`，score 0.948，reference=b（注入真值 2.0，差 3.3×10⁻⁸ s） |
| 录制 | 20 秒内 28 B → 786,460 B，持续增长；stop 后 39.900 s / 968,028 B，`finalization_state=completed` |
| init 重放 | `request_mse_init` 补发成功，收到 1,290 B 新 init |
| 快照 | `group_81726c9c_95001018`，a[3.0000000325, 11.0000000325] / b[0.9689999999, 8.9689999999] |
| 导出 | 两条均 `success / precision=exact`，命令已不含 `-c:v h264_cuvid`，产物 206,219 B 与 203,702 B、时长精确 8.000000 s |

## 配置优先级坑（实测）

`settings.json` 的 `shared_ingest_enabled` 会在启动时覆盖 `lsc_config.json` 的同名键（`room_handler._apply_shared_ingest_from_settings`）。要真正走 legacy 录制，必须**两个文件都**设为 `false`；只改 `lsc_config.json` 时日志会打出「运行时 shared_ingest_enabled 已同步为 True」。这条曾导致一次实验被误判成 legacy 路径。

## 尚待验收与遗留

**已完成并有实测证据**

- 双路共享预览 30 分钟稳定（1800 s、零错误零重连零掉线，基线约 90 s 崩溃）
- 共享 sink 录制出可播放文件（39.900 s / 968,028 B，`finalization_state=completed`）
- 产品导出路径通（两条 8.000000 s 切片，`precision=exact`）
- 对齐精度（对注入真值 2.0 s 差 3×10⁻⁸ s，score 0.93~0.97，reference=最慢房）
- `request_mse_init` 补发、批量停止与 `recording_stopped` 广播、空产物拦截、并发同名导出

**本轮明确未通过 / 不能作为验收**

- 同组切片残余偏移：`measure_clip_offset.py` 与 `make_test_streams.py` 夹具均未通过校准，数据缺失
- 2 路预览 CPU 采样（`sample_cpu.py` 未跑）
- Electron 44 运行时 E2E 与 NSIS 安装包（升级只在隔离目录验证，未落工作区）
- 无独显 Windows 上的真实录制/导出实测（本机 `h264_cuvid` 可用，属于有 GPU 环境）

**需要负责人拍板**

| 事项 | 依据 |
| :--- | :--- |
| 是否给共享 sink 补 `-pix_fmt yuv420p` | 单变量对照：体积 +2.9%、SSIM/PSNR 略升、硬解恢复可用；但改变录制产物参数 |
| 是否落地 Electron 44 升级（SEC-03） | 隔离目录全绿、audit 0 high/critical，但缺运行时 E2E 与安装包实测 |
| D-01 / D-02 / D-03 / D-07 / D-08 / D-09 | 计划书标注「必须确认」，本轮未触碰 |

**过程中修掉的计划外缺陷**（都已补回归）

| 缺陷 | 影响 |
| :--- | :--- |
| 录制输出 `empty_moov` + ADTS AAC，muxer 直接退出 | 生产默认路径录出的文件只有 0.1~0.4 s |
| `h264_cuvid` 不支持 4:4:4，且该失败不触发 CPU 回退 | 4:4:4 录制文件的**每次导出**都失败 |
| 空媒体包时 FFmpeg 退出码为 0，切片被判成功 | 界面显示"导出完成"，产物不可播放 |
| 并发导出同名切片互相覆盖 | 目录里只剩一份产物 |
| 停止结果被当成元组解包 | 批量/单路停止全失败，`is_recording` 收不回来 |
| worker 线程直接 `EventBus.emit` 被静默吞掉 | 停止广播丢失且无日志 |
| 启动页在「核心依赖就绪但安装标记缺失」时卡死 | 用户被彻底挡住，只能调 IPC 才能进主界面 |
| 设置页读已不存在的 `nvenc` 字段 | 显示与真实探测相反的编码器状态 |
| 录制心跳缺失（`controller.tick`） | FFmpeg 崩溃后界面仍显示录制中 |
| `src/services/fmp4Box.js` 同名编译产物 | Vite 6 优先解析 `.js`，构建直接失败 |

