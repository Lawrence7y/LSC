# `tools/dev/` —— 开发者调试 / 压测脚本（不进安装包）

这三个脚本原本放在 `python-backend/` 下，与后端运行时文件混在一起。
它们只用于对**本机真实录制文件**做一次性性能剖析/内存观察，
路径写死在脚本顶部（`VIDEO_PATH`），没有任何运行时 import 指向它们。

| 文件 | 用途 | 依赖 |
|---|---|---|
| `full_pipeline_test.py` | 单文件跑「OCR 回合检测 → FFmpeg 导出 → 产物核验」全链路，输出 manifest | `psutil`、`ffmpeg`/`ffprobe` |
| `profile_continuous_analysis.py` | cProfile + tracemalloc 剖析音频抽取 / 能量分析 / 全量检测三阶段耗时 | `numpy` |
| `monitor_continuous_analysis.py` | 按窗口模拟持续分析，逐轮采样 CPU/RSS/子进程并检查内存泄漏 | `psutil` |

## 用法

在**仓库根目录**执行（脚本自身会把仓库根插到 `sys.path`）：

```powershell
python tools/dev/full_pipeline_test.py
python tools/dev/profile_continuous_analysis.py
python tools/dev/monitor_continuous_analysis.py
```

## 注意

- **先改 `VIDEO_PATH`**：三个脚本顶部的路径是某台开发机上的绝对路径，仓库里没有对应文件，
  直接跑会打印 `[ERROR] Video file not found` 并以退出码 1 结束（这是预期行为，不是缺陷）。
- 这些脚本**不参与**默认的 `pytest` 运行（`pytest.ini` 的 `testpaths = tests` 把收集范围限死在
  `tests/`），也不参与打包（`lsc-electron/package.json` 的 `extraResources` 只带
  `lsc/`、`python-backend/`、`scripts/`）。
- `full_pipeline_test.py` 的文件名匹配 pytest 的 `*_test.py` 默认模式，但文件里
  **没有任何 `test_` 函数**，实测 `pytest tools/dev/full_pipeline_test.py --collect-only`
  输出 `no tests collected`，所以它既不会被默认运行收集，也不会被显式指向时执行。
