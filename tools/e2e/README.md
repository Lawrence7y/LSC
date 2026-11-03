# tools/e2e — 端到端验证工具（仅开发使用，不进安装包）

配合《LSC 优化计划与清单》的 E2E 验收使用。所有脚本跨平台（Windows / macOS / Linux），
需要 Python 3.10+；用到 ffmpeg 的脚本要求 `ffmpeg` 在 PATH 中。

> **不要**把本目录打包进安装包：`lsc-electron/package.json` 的 `build.extraResources`
> 里没有它（只映射了 `python-backend` / `lsc` / `scripts`），新增打包规则时请保持这一点。

| 文件 | 用途 | 依赖 |
|---|---|---|
| `make_test_streams.py` | 生成 N 路「已知偏移」的本地 HLS 测试直播流并起 HTTP 服务 | ffmpeg |
| `measure_clip_offset.py` | 用音频互相关测同组多机位切片的残余偏移；超阈值退出码 1 | ffmpeg、numpy |
| `sample_cpu.py` | 按进程类别采样 CPU / RSS，用于优化前后对比 | psutil |
| `linux_preview_soak.py` + `.sh` | **BUG-02 运行期验收**：真实驱动 `SharedRoomIngest` 两路预览 N 分钟，检查写入/时间戳类错误 | Linux + ffmpeg |
| `bug03_alignment_then_record_e2e.py` + `bug03_e2e.sh` | **BUG-03 端到端**：起流+后端，跑「先对齐 → 再录制 → 立刻加切片」，断言收到 `timeline_updated` | Linux + ffmpeg + websockets |

| `bug08_offset_e2e.py` | **无浏览器**跑完整链路：起测试流+后端 → 共享进样录制 → 同组切片导出 → 测残余偏移 | ffmpeg、numpy、websockets |

> BUG-02 回归测试已随修复移入 `tests/test_shared_ingest_posix_partial_write.py`。

### Linux 侧运行（WSL 亦可）

```bash
# 一次性的解释器与依赖
uv venv ~/lscvenv --python 3.14 && uv pip install --python ~/lscvenv/bin/python \
    numpy pytest psutil websockets

# 两路预览 soak（分钟数）
bash tools/e2e/linux_preview_soak.sh 30

# 「先对齐 → 再录制 → 加切片」
bash tools/e2e/bug03_e2e.sh
```

> 这两个脚本在 Windows 上被 CRLF 换行破坏过（`set: -: invalid option`），
> `.gitattributes` 已为 `tools/e2e/*.sh` 固定 `eol=lf`。
> 产物写在 `$HOME/lsc_soak` / `$HOME/lsc_bug03`（**不要用 `/tmp`**：WSL 会话间会被清掉）。

## 快速上手

```bash
# 1) 起两路测试流（b 路比 a 路晚 2 秒）
python tools/e2e/make_test_streams.py --out ./tmp/hls --rooms 2 --offset 2.0 --port 8080
#    http://127.0.0.1:8080/a/live.m3u8  /  http://127.0.0.1:8080/b/live.m3u8

# 2) 在 LSC 里录制并导出同一时间段的切片后：
python tools/e2e/measure_clip_offset.py clip_a.mp4 clip_b.mp4 --threshold 0.1

# 3) 运行期间采样性能（120 秒）
python tools/e2e/sample_cpu.py 120 cpu_before.json
```

## 本地地址放行（重要）

SSRF 防线默认拒绝 `127.0.0.1` 等回环/私网地址，本地测试流会被拦。**不要**用
`*.127.0.0.1.nip.io` 之类的 DNS 绕过，改用开发放行开关：

```bash
LSC_DEV_ALLOW_PRIVATE_URLS=1 npm run dev
```

**安全边界（硬性）**：该开关只在**非打包**构建里生效。Electron 主进程会向后端注入
`LSC_PACKAGED`（取 `app.isPackaged`），打包版即使环境变量为 `1` 也一律拒绝私网地址。
实现见 `lsc/platforms/url_policy.py::dev_private_urls_allowed`，守卫见
`tests/test_platform_url_policy.py::TestDevPrivateUrlEscapeHatch`。

## 注意

- 测试流会占用 1 个 ffmpeg 进程，`sample_cpu.py` 把它归为 `test_generator`，对比时请排除。
- CPU 核数少（≤ 4 核）时用 `--size 854x480` 且只开 2 路，否则测试源自身会降速，
  「墙钟时间 ≠ 内容时间」会干扰精度测量。截取预览画面看秒计数器是否按实时增长即可判断。

### `bug08_offset_e2e.py` 的能力边界（务必先读）

它**不能**替代浏览器做对齐验收：`align_preview_audio` 吃的是前端从 `<video>`
用 Web Audio 采集的真实 PCM，没有浏览器就没有真实音频。脚本里对这一步
**不伪造**（`content_offset` 保持空，会打印 `没有 timeline（未对齐）`）。

它能可靠验证的是：

- 共享进样是否真的起来（`shared_ingests / recording_sinks / preview_subscribers`）；
- 同组多条切片导出是否**各自产出文件**（并发覆盖回归）；
- 用 `content_offset` 已在浏览器侧算好的前提下，测量导出切片的残余偏移。

用法：

```bash
python tools/e2e/bug08_offset_e2e.py --rooms 2 --offset 2.0     --common-start 40 --common-end 55
```
