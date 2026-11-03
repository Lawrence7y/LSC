# tools/dev — 开发者工具（不进安装包）

这些脚本**不属于运行时**。它们原本放在 `python-backend/` 下，会被
`electron-builder` 的 `extraResources` 打进安装包（ENG-06）。2026-11 迁到这里，
并在打包过滤里加了 `!<文件名>` 兜底。

| 脚本 | 用途 |
|---|---|
| `full_pipeline_test.py` | 跑完整分析 → 导出流水线，验证端到端 |
| `monitor_continuous_analysis.py` | 跑持续分析并监控资源占用 |
| `profile_continuous_analysis.py` | 对真实录制文件做 cProfile |

## 注意

这几个脚本用 `os.path.dirname` 三层回溯到仓库根来 `sys.path.insert`。
**移动位置时必须同步改层数** —— 原在 `python-backend/`（两层），
现在在 `tools/dev/`（三层）。改错的话脚本会静默 import 失败。
守卫：`tests/test_phase5_slimming.py::test_moved_scripts_resolve_repo_root_correctly`。

## 与 `tools/e2e/` 的区别

`tools/e2e/` 是**验收工具**（测试流生成、偏移测量、soak），有明确的通过/失败判据；
这里是**排查工具**，输出供人阅读。
