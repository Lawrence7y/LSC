# tools/dev — 开发者工具（不进安装包）

这些脚本**不属于运行时**。2026-11 从 `python-backend/` 与 `scripts/` 迁到这里
（计划 S-05 / S-21 / ENG-06），并在 `electron-builder` 的 `extraResources` 里加了
兜底排除。

`scripts/` 现在只剩运行时真正需要的 `douyin_record.py`（抖音适配器
`spec_from_file_location` 动态加载）与两个用户运维脚本。

## 排查 / 性能

| 脚本 | 用途 |
|---|---|
| `full_pipeline_test.py` | 跑完整分析 → 导出流水线 |
| `monitor_continuous_analysis.py` | 跑持续分析并监控资源占用 |
| `profile_continuous_analysis.py` | 对真实录制文件做 cProfile |
| `audit_continuous_analysis.py` | 审计持久化日志里的回合/backlog/coverage 时间线 |

## 导出 / 数据修复

| 脚本 | 用途 |
|---|---|
| `run_and_export.py` | 对测试视频跑回合检测并导出 |
| `run_full_export.py` | 同上，全量导出 |
| `rebuild_draft_from_finalization.py` | 从收尾 sidecar 重建剪映草稿 |
| `recover_and_backfill_broadcast.py` | EDG 决赛回放录制修复/画线补全（2026-09-08 事故） |

## 平台

| 脚本 | 用途 |
|---|---|
| `platform_acceptance.py` | 真平台 resolve → probe → lease 验收 |
| `check_deps.py` | 一键检查 LSC 运行依赖是否齐全 |

## ⚠️ 移动脚本时必须改 `_ROOT`

这些脚本靠目录回溯定位仓库根：

- `python-backend/x.py` 用 **两层** `dirname` → 仓库根
- `scripts/x.py` 用 **`parents[1]`** / 两层 `dirname` → 仓库根
- `tools/dev/x.py` 需要 **三层** `dirname` / **`parents[2]`**

改错的话 `sys.path.insert` 会插到错误目录，**脚本静默 import 失败**（看起来像
"模块不存在"，实际是路径算错）。守卫：
`tests/test_phase5_slimming.py::test_moved_scripts_resolve_repo_root_correctly`。

## 与 `tools/e2e/` 的区别

`tools/e2e/` 是**验收工具**（测试流生成、偏移测量、soak），有明确的通过/失败判据；
这里是**排查工具**，输出供人阅读。
