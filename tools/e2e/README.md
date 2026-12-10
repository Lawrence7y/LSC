# LSC E2E 验证工具包（`tools/e2e/`）

配合《LSC 优化计划与清单》与《LSC_Agent执行手册》§6 的 E2E 手动验证流程使用。
这三个脚本由计划 **PR-0.3** 从 `lsc_verify_kit.zip` 收进仓库，用于本地端到端验收
「录制 → 对齐 → 切片 → 导出」链路与资源占用基线。

目录内**不含测试用例**：`pytest.ini` 的 `testpaths = tests` 只收集 `tests/`，
文件名也不匹配 `test_*.py`，因此不会被 `pytest` / `vitest` 收走。

## 依赖

| 依赖 | 用于 | 本机实测版本 | 备注 |
|---|---|---|---|
| Python ≥ 3.10 | 全部 | 3.12.10 | 与 `pyproject.toml` 的 `requires-python = ">=3.10"` 一致 |
| `ffmpeg`（PATH 中） | `make_test_streams.py`、`measure_clip_offset.py` | 8.1.1 | 缺失时 `make_test_streams.py` 打印提示并以退出码 2 结束 |
| `numpy` | `measure_clip_offset.py` | 2.4.6 | 已在 `requirements.txt` / `pyproject.toml` 的 dependencies |
| `psutil` | `sample_cpu.py` | 7.2.2 | 同上 |

后两个依赖**不需要额外安装**，`pip install -r requirements.txt` 已覆盖。

## 三个脚本

| 文件 | 用途 |
|---|---|
| [`make_test_streams.py`](make_test_streams.py) | 生成 N 路「已知偏移」的本地 HLS 测试直播流（单个 ffmpeg 进程，第 k 路的内容比第 0 路晚 k×offset 秒；画面带秒计数器，音频是带 1.7 s 周期脉冲的粉噪声），并在 `127.0.0.1:<port>` 起 http 服务 |
| [`measure_clip_offset.py`](measure_clip_offset.py) | 用音频互相关测量同组多机位切片之间的残余偏移；任一绝对偏移 > `--threshold`（默认 0.1 s）或峰值相关度过低时**退出码 1**，可直接当 E2E 断言 |
| [`sample_cpu.py`](sample_cpu.py) | 按进程类别（预览 / 录制导出 / 上游拉流 ffmpeg、Python 后端、Electron 各进程、测试流生成器）每 2 s 采样 CPU 与 RSS，用于优化前后对比 |

## 用法（三条命令）

在**仓库根目录**执行。

### 1) 起测试流

```bash
# 两路，目标偏移 2.000 s。Ctrl+C 结束。
# 每次自动创建独立输出目录，启动时会打印完整路径。
python tools/e2e/make_test_streams.py --rooms 2 --offset 2.0 --port 8080
```

访问地址：`http://127.0.0.1:8080/a/live.m3u8`、`http://127.0.0.1:8080/b/live.m3u8`。

CPU 核数 ≤ 4 时请加 `--size 854x480` 且只开 2 路：测试源自身会因 CPU 饱和降到约
0.75 倍实时，导致「墙钟时间 ≠ 内容时间」，污染精度测量（手册 §6.1、§9.11）。

### 2) 测切片残余偏移

```bash
python tools/e2e/measure_clip_offset.py <房间A切片>.mp4 <房间B切片>.mp4 --threshold 0.1
```

输出形如 `b.mp4: offset=+1.463s (正数=比参考滞后) score=0.87 FAIL`；
退出码 0 = 通过，1 = 不通过。验收指标为同组切片残余偏移 ≤ 100 ms（优化计划 §9）。

### 3) 采资源占用

```bash
python tools/e2e/sample_cpu.py 120 .runtime/cpu_preview.json   # 采样 120 秒
```

打印各类别平均 CPU%（100% = 1 个核）与平均 RSS，并把逐次采样写入 JSON。
对比时请排除 `test_generator` 类别 —— 那是测试流自己的 ffmpeg 进程。

## ⚠️ 本地回环地址会被 SSRF 校验拒绝

LSC 的安全校验默认拒绝本机 / 内网地址。**本机实测**（`lsc/platforms/url_policy.py` 的
`validate_public_url`）：

| 输入 | 结果 |
|---|---|
| `http://127.0.0.1:8080/a/live.m3u8` | ❌ 拒绝 —— `禁止访问本地、内网、链路本地或云元数据地址` |
| `http://localhost:8080/a/live.m3u8` | ❌ 拒绝 —— `禁止访问本机或云元数据地址` |
| `http://example.com/a.m3u8` | ✅ 放行 |

所以跑 E2E 时需要在**开发/测试环境**打开私网地址放行开关：

```powershell
# Windows PowerShell
$env:LSC_DEV_ALLOW_PRIVATE_URLS = "1"; python python-backend/main.py
```

```bash
# bash
LSC_DEV_ALLOW_PRIVATE_URLS=1 python python-backend/main.py
```

Electron 开发模式也会将这个开关传给后端。启动隔离实例前，先在临时 `LSC_DATA_DIR` 内写入 `settings.json`，把 `output_dir` 指向本次测试的临时产物目录。后端启动时会自动补齐未收尾的录像，缺少该设置时会扫描默认录制目录。以 Electron 启动时，后端数据目录由 Electron 的 `userData` 决定。

## 输出目录

默认输出按脚本所在位置解析。`make_test_streams.py` 每次在 `.runtime/` 下新建一个 `e2e-hls-*` 目录，`sample_cpu.py` 默认写入 `.runtime/cpu_samples.json`。可以用 `--out` 为测试流指定尚不存在的输出目录。目标已存在时脚本退出，保留其中的文件。

## 打包排除（已核实，未改 `lsc-electron/package.json`）

这三个脚本**不会**进入安装包，因此 `package.json` 无需增加排除项：

- `build.files` 是白名单 `["dist-electron", "dist"]` —— 只有这两个目录进 asar，
  `tools/` 不在其中（electron-builder 的 `files` 一旦显式给出就不再取默认全量）。
- `build.extraResources` 各项的 `from` 只有 `../python-backend`、`../lsc`、`../scripts`、
  `../requirements.txt`、`../requirements-ai.txt`、`scripts/install-runtime-dependencies.ps1`
  与 `.bundle/{python,uv,python-packages,ffmpeg}` —— **没有 `../tools`**。
- `lsc-electron/scripts/` 下的 `prep-bundle.ps1` / `build-msix.ps1` 中没有任何对
  `tools` 的引用（`grep tools lsc-electron/scripts` 只命中一处 `setuptools` 正则）。

即：**结论是"不需要排除"，而不是"加了排除项"**。将来若把 `tools/` 加进
`extraResources`（例如做内置工具），必须同时加 `!e2e/**` 过滤。

## 收进仓库时做的改动（行为不变）

除下列两项外，脚本逻辑与 `lsc_verify_kit.zip` 原版一致：

1. **默认输出目录**：`--out` 默认值 `./hls` → `<repo>/.runtime/e2e-hls`；
   `sample_cpu.py` 的默认输出文件 `cpu_samples.json` → `<repo>/.runtime/cpu_samples.json`
   （并为其补了一次 `mkdir(parents=True)`）。原默认值会在仓库根目录生成未跟踪的 HLS
   分片 / JSON，而 `hls/` 与 `tmp/` 都不在 `.gitignore` 里。
2. **用法与文档字符串**：命令示例从裸文件名 `python make_test_streams.py ...` 改为仓库内
   相对路径 `python tools/e2e/<script>.py ...`（手册 §6 用的就是这个形态）；SSRF 说明从
   「计划中定义的开关」改为点名 `LSC_DEV_ALLOW_PRIVATE_URLS=1` 并附当前实测状态；
   `sample_cpu.py` 的 `open()` 改为 `with` 上下文并显式 `encoding="utf-8"`
   （`ruff check` 的 SIM115；Windows 下 `ensure_ascii=False` 写入需要确定编码）；
   为 `--out` 补了一句「会删除目录」的告警。

**等价性实测**：`build_cmd()` 在 rooms ∈ {1,2,3,4} × offset ∈ {0,1,2,2.5} × 2 组画面参数
共 **32 组输入下与原版逐字节相同**（0 处不一致）；除 `out` 外所有 CLI 默认值与原版相同。

**门禁**：CI 的 lint job 跑 `ruff check .`（`pyproject.toml` 的 exclude 不含 `tools`），
`ruff check tools/e2e` 实测通过。mypy 的 `files` 只含 `lsc`/`python-backend`，
pre-commit 的 ruff 钩子 `files` 只匹配 `^(lsc|python-backend|tests)/`，均不覆盖本目录。

## 历史实测结果（来自原工具包，**未在本机复测**）

| 文件 | 原工具包记录 |
|---|---|
| `make_test_streams.py` | 两路、偏移 2.0 s → 互相关测得 +2.000 s |
| `measure_clip_offset.py` | 修复前实测切片残余 **+1.463 s**（应 ≤ 0.1 s，对应 BUG-08）；对人为延迟 0.5 s 的样本测得 +0.500 s |
| `sample_cpu.py` | 原工具包未记录 |

本机复测记录见 [`docs/baseline.md`](../../docs/baseline.md)。

## 相关文件（不在本目录）

- `tests/test_shared_ingest_posix_partial_write.py` —— BUG-02 的回归测试，由另一个 PR
  放入 `tests/`（`testpaths = tests` 才会收集它）。
- `write_all_patch.diff` —— BUG-02 的最小修复补丁，仅作参考，不入库（计划 PR-0.3）。
