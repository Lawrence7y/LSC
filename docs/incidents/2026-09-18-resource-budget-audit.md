# 2026-09-18 资源并发预算审计建档

> 从 `CLAUDE.md §7.4` 迁出。

## 已存在的显式上界

| 上界 | 值 | 位置 |
| :--- | :--- | :--- |
| `MAX_ROOMS` | 12 | `orchestrator.py` 顶部常量（`config.py` 可覆盖），在 `add_room` 强制 |
| `MAX_CONCURRENT_PREVIEWS` | 4 | `orchestrator.py` 顶部常量，在 `start_preview` 强制（MSE 路径另有 handler 层硬上限） |
| 录制启动并发 | 2 | `room_handler.py:1185` `asyncio.Semaphore(2)` |
| 导出并发 | 1 或 2 | `export_handlers.py:40` `_export_semaphore`，跟随 `settings.export_max_concurrent` |
| 录制盘预检 / 录制中底线 | 8 GiB / 2 GiB | `recording_service.py:770` / `orchestrator.py:72` |
| MSE 分片解析缓冲 | 512 KiB（溢出阈值 ×2） | `mse_streamer.py:53` |
| executor 线程 | rec 6 / bridge 8 / ai 2 / probe 4 / repair 1 | `room_handler.py:1172-1183` |

## 关键缺口

**FFmpeg 进程总数没有任何全局上界**。全仓 33 个 `Popen`/`create_subprocess` 调用点分布在 15 个文件；单房可同时持有上游 ingest + 录制 sink + 分段写 + 预览 muxer + 瞬时 probe + OCR 抽帧进程。上表里的预算**互不乘算、互不记账**；所有信号量的取值都是 1 或 2，即"串行化某一类操作"，而不是"给总量封顶"。

## 中央派生闸（2026-09-18 落地）

`lsc/utils/process_launcher.py` 的 `spawn_slot(category, timeout_sec, fail_open)` + `note_child` / `forget_child` / `budget_snapshot()`。上限可由环境变量覆盖：`LSC_MAX_CONCURRENT_SPAWNS`（默认 2）、`LSC_MAX_LIVE_CHILDREN`（默认 48，只告警不强杀）。

### 四条不可破坏的设计边界

1. **名额只覆盖启动瞬间**：长驻进程 `Popen` 返回后立即记账并释放，否则一个录制进程永久占闸会让 12 房死锁。
2. **存活超限只 WARNING，不强杀**：杀掉正在录制的进程比争抢更糟。
3. **`fail_open=True` 用于「拒绝即丢数据」的路径**（录制启动、短命令探测）：等不到名额就 WARNING + 计数后照常放行，**绝不因我们自己的闸丢一场录制**；只有可重试的预览才用硬拒绝。
4. **fail_open 路径绝不 release 未获取的名额**，否则闸会越放越宽。

### 覆盖面

| 站点 | 闸 | 形态 |
| :--- | :--- | :--- |
| `run_hidden`（短命令统一入口） | ➖ 不占名额 | 只计数、不阻塞 |
| `MseStreamer`（预览） | ✅ | 硬拒绝；含存活记账与两条 teardown 注销 |
| `shared_ingest._launch_process` | ✅ | **fail-open**，6s（须小于 `orchestrator.call` 的 10s 预算） |
| `recorder/capture.py` | ✅ | fail-open，8s |
| `exporter/clip.py` | ➖ 不需要 | 已被 `_export_semaphore`(1-2) 限住 |
| `platforms/probe.py` | ➖ 非生产路径 | 属 V2 暗发布 |

## 约束

新增任何 FFmpeg 派生点都必须先回答它计入哪个预算；不得再新增一个 `Semaphore(1)` 当作总量控制。

## 守卫测试

- `tests/test_process_spawn_budget.py`
- `tests/test_spawn_budget_pairing.py`
- `tests/test_process_launcher.py`
