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
| `pytest` | **2307 passed / 0 failed / 1 skipped**（100s） | 阶段 0 基线 2272 → BUG-02 +9 → BUG-03 +8 → BUG-01 +19，1 条修正 |
| Python 覆盖率 | **64.90%**（29700 语句 / 10425 未覆盖） | 合并 `--cov=lsc --cov=python-backend`；`room_handler.py` 40%、`room_utils.py` 18%、`main.py` 34% |
| `vitest run` | **46 文件 / 563 用例全过**（27s） | 阶段 0 时 44/557；BUG-03 +3、BUG-01 +3 |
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

1. 无 GPU / 无 NVENC 机器上的编码器行为（BUG-04/05/06/EXP-01）。
2. **Linux 上 BUG-02 的运行期验收**：两路预览连续 30 分钟无
   `write could not complete without blocking` / `timestamp discontinuity`。
   代码修复与单元回归已完成（§6），但本机是 Windows，只验证了函数语义。
3. Python 3.13（BUG-01）与干净环境首次启动（依赖安装）。
4. 真实平台（抖音/B站/虎牙）的解析与拉流（只有直链可离线验证）。
5. GitHub Actions 上的实际运行结果（本机未认证 `gh`）。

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
