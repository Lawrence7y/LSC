<div align="center">

# 🎬 Live Stream Clipper（LSC 直播切片）

**在 Windows 上同时录制多路直播，自动对齐跨视角时间差，选中精彩回合即可从各视角批量导出切片或剪映草稿。**

<br>

<a href="https://apps.microsoft.com/detail/9NQWM5KPRWF1?mode=direct">
  <img src="https://get.microsoft.com/images/zh-cn%20dark.svg" width="200" alt="从 Microsoft Store 下载 Live Stream Clipper"/>
</a>

<br>

[![CI](https://github.com/Lawrence7y/LSC/actions/workflows/ci.yml/badge.svg)](https://github.com/Lawrence7y/LSC/actions/workflows/ci.yml)
[![Core Guard](https://github.com/Lawrence7y/LSC/actions/workflows/core-guard.yml/badge.svg)](https://github.com/Lawrence7y/LSC/actions/workflows/core-guard.yml)
[![Microsoft Store](https://img.shields.io/badge/Microsoft%20Store-5.0★%20·%20153%20Installs-0078D4?style=flat-square&logo=microsoft&logoColor=white)](https://apps.microsoft.com/detail/9NQWM5KPRWF1)
[![Version](https://img.shields.io/badge/Version-v1.7.1-31B3AE?style=flat-square)](https://github.com/Lawrence7y/LSC/releases/latest)
[![Website](https://img.shields.io/badge/Website-%E4%BA%A7%E5%93%81%E5%AE%98%E7%BD%91-31B3AE?style=flat-square&logo=cloudflare&logoColor=white)](https://lsc.lawrence7y.top/)
[![Platform](https://img.shields.io/badge/Windows-10%20%2F%2011%20x64-0078D4?style=flat-square&logo=windows11&logoColor=white)](#-系统要求)
[![Frontend](https://img.shields.io/badge/Frontend-Electron%20%2B%20React%20%2B%20TS-61DAFB?style=flat-square&logo=electron&logoColor=white)](#-技术架构)
[![Backend](https://img.shields.io/badge/Backend-Python%20%2B%20FFmpeg-3776AB?style=flat-square&logo=python&logoColor=white)](#-技术架构)
[![License](https://img.shields.io/badge/License-GPL%20v2-3B82F6?style=flat-square)](#-隐私与许可)
[![Stars](https://img.shields.io/github/stars/Lawrence7y/LSC?style=flat-square&color=f5c518)](https://github.com/Lawrence7y/LSC/stargazers)

[**产品官网**](https://lsc.lawrence7y.top/) · [**从 Microsoft Store 安装**](https://apps.microsoft.com/detail/9NQWM5KPRWF1) · [下载离线安装包](https://github.com/Lawrence7y/LSC/releases/latest) · [产品取舍](#为什么这样设计产品取舍与分发验证) · [操作指南](#-使用指南) · [隐私说明](./PRIVACY.md)

</div>

---

适用于 Windows 10 / 11 x64。最多同时录制 **12 路**、低延迟预览 **4 路**（实际负载取决于码率、编码方式与硬件）。

> **强烈建议更新至 `v1.7.1`（百倍优化计划 + 独立版应用内更新）**：在 `v1.7.0` 全链路 3×～759× 性能优化与 21 项隐患清零基础上，新增**独立版应用内一键下载 + SHA-256 强制校验 + 静默升级重启**（商店版通过 `LSC_STORE_BUILD=1` 物理裁剪严守 10.2.5），并修复持续分析收尾清零活跃回合 FSM 与赛事标题 `auto` 档识别缺陷。

## 一个回合，四路视角

[![LSC 动态预览，点击下载高清演示片](./docs/images/lsc-four-views.webp)](https://github.com/Lawrence7y/LSC/releases/download/v1.5.3/LSC-Four-Views-1080p60.mp4)

[**下载完整演示片**](https://github.com/Lawrence7y/LSC/releases/download/v1.5.3/LSC-Four-Views-1080p60.mp4) · 45 秒 · 1080p 60 帧 · MP4 · 160 MiB

看 LSC 如何把 2024 首尔全球冠军赛决赛的官方转播和三路主播解说对齐，从决胜图中找出第 21 回合，再批量导出四条切片。

<details>
<summary>演示说明与素材来源</summary>

工作台使用赛事回放和演示数据，操作时间经过剪辑。第 19 秒起，比赛画面从开局倒计时开始原速播放。

- 赛事画面来自[虎牙无畏契约赛事](https://www.huya.com/video/play/1008913270.html)和[无畏契约赛事](https://www.bilibili.com/video/BV1d2421d7BX/?p=6)。
- 二路回放来自野猫渡河整理的 [DANK1NG](https://www.bilibili.com/video/BV1FeWreNEcd/?p=5)、[水晶哥](https://www.bilibili.com/video/BV1FeWreNEcd/?p=20)和 [TheShy](https://www.bilibili.com/video/BV1FeWreNEcd/?p=37) 解说。
- 配乐为 VALORANT 与 Grabbitz 的 [《Die For You》](https://www.bilibili.com/video/BV1SP4y1G7x3/)。

</details>

## 第一次剪辑

1. **添加直播间**。粘贴链接，选择画质，开启预览和录制。
2. **对齐视角**。不同直播间往往有延迟。选择「一键对齐」，LSC 会比较约 8 秒的音频，估算时间差。各路音频差异较大时，请先核对画面。
3. **选择片段**。按 `i` 和 `o` 标记起止点。《无畏契约》录像还可以通过 OCR 读取计分板和计时器，在主视角识别回合，再同步到其他视角。
4. **确认后导出**。自动识别的回合默认待确认。微调边界后，批量导出视频或生成剪映草稿继续剪辑。

![多房间工作台](./docs/images/lsc-v3-workbench.png)

## 为什么这样设计（产品取舍与分发验证）

- **架构重构**：早期 PySide6 原型在多路视频时间轴交互与视觉表达上受限，重构为 **Electron + React + TypeScript + Python** 三层分离架构，支撑 12 路录制与 4 路 MSE 低延迟预览。
- **克制的 AI 落地路线**：放弃高延迟、高成本且易幻觉的“多模态大模型逐帧看直播找高光”方案，改用 **音频 FFT 互相关对齐（亚毫秒级） + 轻量 OCR 权威锚点 + 人工待确认队列（Human-in-the-loop）**，在普通消费级 PC 上即可稳定跑通并支持人工低成本纠错。
- **分发转化闭环与商店表现**（2026-08-24 上架至 2026-12，Partner Center 后台实测）：
  - 针对早期在线安装器受网络波动导致安装失败的痛点，v1.5.3 改版为 **Inno Setup 6 全离线自包含安装包**（零联网、免提权），并按微软商店 10.2.5 政策裁剪恢复商店渠道；
  - Microsoft Store 累计获得 **21.5K** 页面曝光、**153** 次安装，覆盖美/印/中/英/俄等多国市场；近 30 天安装成功率由 **98.71% 提至 100%**，转化率由 **0.72% 提至 2.50%**（峰值周单周 90 次安装、转化率 **6.89%**），近 30 天 **0 挂起**、商店评分 **5.0**。

<details>
<summary>📑 目录</summary>

- [一个回合，四路视角](#一个回合四路视角)
- [界面预览](#-界面预览)
- [项目状态](#-项目状态2026-12-14)
- [特性总览](#-特性总览)
- [轻量分支：LSC Lite（录像回放专用）](#-轻量分支lsc-lite录像回放专用)
- [系统要求](#-系统要求)
- [快速开始](#-快速开始)
- [使用指南](#-使用指南)
- [核心功能详解](#-核心功能详解)
- [技术架构](#-技术架构)
- [配置与数据](#️-配置与数据)
- [构建打包](#-构建打包)
- [版本历史](#-版本历史)
- [常见问题](#-常见问题)
- [贡献](#-贡献)
- [隐私与许可](#-隐私与许可)

</details>

<details>
<summary>录制、设置和全屏预览截图</summary>

## 📸 界面预览

### 录制中状态

房间连接直播流后实时预览（MSE 低延迟），一键开始录制（已录时长实时统计）、启动 AI 持续分析（顶部"停止持续分析"按钮）：

![录制中状态](./docs/images/lsc-v3-recording.png)

### 设置中心

系统环境检测（FFmpeg / FFprobe / NVENC / Python 全绿可用）、通用 / 预览体验 / 录制与编码 / AI 分析 / 存储与草稿 / 平台账号 / 快捷键 / 关于与更新 / 日志，全部可视化配置：

![设置中心](./docs/images/lsc-v3-settings.png)

### 全屏预览

沉浸式全屏观看直播（支持暂停 / 进度 / 音量 / 画质切换）：

![全屏预览](./docs/images/lsc-v3-preview.jpg)

</details>

<details>
<summary>版本验证与测试环境</summary>

## 📊 项目状态（2026-12-26）

> 下列数字来自本仓库的真实执行记录，不是估算。复跑方法见文末「构建打包 / 测试」。

| 验证项 | 结果 |
| :--- | :--- |
| Python 测试套件 | **2,756 passed / 0 failed**（含 6 套百倍优化与隐患回归守卫、打包供应链与跨语言导出门禁） |
| 前端单测（vitest） | **745 passed / 64 个文件**（含 `i18n/coverage`、`optFrontendResilience`、`localMedia`、`backendUrl`） |
| 类型检查（渲染层 + Electron 主进程） | **0 error** |
| 静态检查（ruff / mypy） | 全仓通过 / 109 源文件 0 错误 |
| 真机性能验收（RTX 3060 / 16 核） | 编排读快照 **0.4 µs**、MSE 解析 **759×**（1.46 ms）、4 路预览直通 **29.7× 降 CPU / -900 MiB**、MSE 封帧 **20.4×**、广播序列化 **18.7×**、全 CUDA 9:16 零 `hwdownload`（SAR 1:1 / DAR 9:16）、12 房对齐 **3.38×**（272.6 ms，误差 0.00015 ms）、模型包体 **-40.25 MB（-68.6%）** |

最近一轮升级（**v1.7.1 / v1.7.0 — 百倍优化计划**）：

- **独立版应用内一键下载校验升级与持续分析收尾修复（v1.7.1）**：独立安装版支持程序内带进度条下载 + 受控重定向白名单 + PE 魔数与 SHA-256 强制校验 + 忙碌防中断 + 优雅停机静默安装重启，保留官网下载页兜底；商店版通过 `LSC_STORE_BUILD=1` 构建期物理裁剪自更新模块（严守 10.2.5）；修复持续分析连续 `finalize_tail` 尾窗清空活跃回合 FSM 导致 0 切片的缺陷并补充赛事标题 `auto` 提示词。

- **全链路性能与内存极限优化**：编排线程 COW 只读快照 + 6s 磁盘空间 TTL 缓存；前端 MSE 零拷贝 `Uint8Array` 视图与主进程 `FileHandle` LRU 池；4 路预览优先 H.264 `-c:v copy` 免转码；单次脱敏 + 紧凑 JSON 广播与单次 `b"".join` MSE 帧打包；导出 Smart Rendering 精确直拷 + 全 CUDA 9:16 竖屏 + 缓存单次 `ffprobe`；12 房音频对齐 `rfft` 预计算缓存；打包模型 5 文件白名单瘦身 40.25 MB。
- **全量隐患与兼容边界清零（`RISK-001` ~ `RISK-021`）**：根治录制 9s 重连风暴、MSE 300s 区间断裂冻结死锁、并发 `start_preview` 孤儿进程、`Fmp4SegmentParser` 假 `mdat` 截断、OCR DirectML 静默回退不可观测与多房显存 OOM、截断帧静默接受、剪映草稿 UUID 冲突、Chrome v20 加密识别、流过期 hex 误杀以及 Windows `onnxruntime-directml` 包冲突。

上一轮升级（v1.5.3）：

- **安装包全面升级为 Inno Setup 6 全离线自包含版**：内置嵌入式 Python 3.12、全部核心与 AI/OCR 依赖（单版 `opencv-python-headless` + DirectML）、FFmpeg/FFprobe 与 VC++ 运行库；安装阶段零联网、免 UAC、自动关闭旧实例（NSIS 已下线）。同时**重新启用 Microsoft Store（MSIX/AppX）渠道**：商店版与 `.exe` 同源于 `release\win-unpacked`，包内额外剔除 `uv` 与运行时依赖安装器，并通过 `LSC_STORE_BUILD=1` 在构建期物理裁剪独立版更新器，以符合商店政策 10.2.5。商店 `.appx` 安装包仅在 Microsoft Store 渠道分发与更新，不再上传到 GitHub Release；官网主推 Microsoft Store 下载入口，两个渠道保持相同的发版节奏。
- **彻底解决用户侧依赖安装失败与最后一公里问题**：修复简体中文 Windows PowerShell 5.1 解析无 BOM 脚本报错、消除 `opencv-python` 双版本混合覆盖（安装包瘦身 ~40 MB）、隔离 `uv` 缓存与临时目录、新增打包后产物隔离校验 `verify-artifact.mjs`、接线设置页国内镜像与依赖修复入口，并修复后端崩溃即时感知、加房验证超时保护、打开文件错误提示与剪映草稿门禁一致性。

</details>

## 💻 系统要求

| 项 | 要求 |
| :--- | :--- |
| 操作系统 | Windows 10 / 11（x64） |
| 安装包版 | **无需预装 Python / FFmpeg**，所有运行组件已内置 |
| 源码开发 | Python 3.10–3.12、Node.js 18+、FFmpeg（PATH 中） |
| 硬件 | 录制/预览为 CPU 或 GPU 编码均可；AI 分析推荐支持 DirectML 的 GPU（无则自动降级 CPU） |
| 磁盘 | 按 12 路 `copy` 录制估算，每路约 0.5–2 GB/小时，请预留足够空间 |

<details>
<summary>功能对比与轻量版说明</summary>

## ✨ 特性总览

| 特性 | 说明 |
| :--- | :--- |
| 🎥 **多路并发录制** | 最多 **12 路** 同时录制；`copy` 直拷或 libx264 / NVENC / QSV / AMF 编码；断流自动重连 |
| 📺 **低延迟预览** | 最多 **4 路** MSE（fMP4）并发预览，压力升高自动降分辨率 / 帧率 |
| ⚡ **预览直通** | 源为 H.264 且不缩放时预览 sink 直接 `-c:v copy`（免转码，省一个编码进程）；异常自动降级 |
| 🎯 **精确切片** | 按 `i` / `o` 标记入出点，墙钟时间映射录制文件，亚毫秒级对齐能力 |
| 🔀 **多视角一键对齐** | 预览流音频 FFT 互相关对齐，批量导出画面内容同步的多视角切片 |
| 🤖 **AI 持续高光分析** | Valorant 回合自动切割（OCR 权威边界），副房时间映射，人工确认后导出 |
| ✂️ **剪映衔接** | 一键生成剪映草稿（.draft），无缝继续精剪 |
| 📱 **竖屏导出** | 9:16 letterbox 等比缩放 + 补黑边，保留完整画面 |
| 🌐 **多平台支持** | 抖音 / B站 / 虎牙 / 斗鱼 / 快手 / 小红书 / 微博 / **Twitch / Kick** / 直链 / 通用页面 |
| 🔐 **本地优先** | 无账户、无遥测，本机数据本地存储，敏感信息自动脱敏；反馈仅在主动提交时发送到已配置的支持服务 |

---

## 🪶 轻量分支：LSC Lite（录像回放专用）

如果你的素材是**已经录制好的本地直播回放视频**，不需要直播拉流、实时录制与多路预览，可以直接使用本项目抽离出的轻量分支 —— **LSC Lite**（独立仓库整理中，即将开源）：

- **只保留录像后处理核心**：多视角音频互相关对齐（`align`）+ 视觉分段跳变修正（`probe-lag`）、Valorant AI 高光分析（`analyze`）与 `REPLAY` 回放自动扣除（`trim`）、多视角同步切片导出（`export`），以及一键生成**剪映多轨同步草稿**（`draft`）。
- **无 Electron、更轻更快**：提供 **PySide6 桌面界面**、**本地 Web UI** 与 **CLI** 三种形态；同样提供 Inno Setup 6 全离线自包含安装包（~210 MB，零联网、免管理员权限）。

| 对比维度 | LSC 完整版（本仓库） | LSC Lite（即将开源） |
| :--- | :--- | :--- |
| 适用场景 | **直播中**多路实时录制 + 同步预览 + 边录边切 | **已有录像回放**的离线对齐 + 智能切片 + 剪映草稿 |
| 界面形态 | Electron + React 多房间工作台 | PySide6 桌面界面 + 本地 Web UI + CLI |
| 离线安装包 | ~293 MB（[Releases](https://github.com/Lawrence7y/LSC/releases)） | ~210 MB（开源后提供） |
| 直播拉流 / 录制 / MSE 预览 | ✅ 支持（最多 12 路录 / 4 路看） | ❌ 不包含（纯本地文件处理） |
| 多视角对齐 / Valorant AI / 同步导出 / 剪映草稿 | ✅ 支持 | ✅ 支持 |

---

</details>

## 🚀 快速开始

### 方式一：安装包（推荐）

- **Microsoft Store（推荐）**：[从 Microsoft Store 安装 Live Stream Clipper](https://apps.microsoft.com/detail/9NQWM5KPRWF1) —— 官方签名、自动更新、一键安装卸载，官网同样主推 Microsoft Store 入口。**商店 `.appx` 包仅在 Microsoft Store 渠道分发与更新，不再上传到 GitHub Release**；每次发版均通过 Partner Center 同步提交，与独立版保持**相同的发版节奏**。商店版（MSIX）与 `.exe` 同一份自包含载荷，装完即用；包内不含 `uv` 与运行时依赖安装器，并通过 `LSC_STORE_BUILD=1` 在构建期物理裁剪 `standaloneUpdater`（替换为 `standaloneUpdater.storeStub.ts`，`IN_APP_UPDATE_SUPPORTED=false`），严格遵守 Microsoft Store 政策 10.2.5。
- **独立离线安装包（无商店环境 / 离线部署）**：从 [Releases](https://github.com/Lawrence7y/LSC/releases) 或 [官网下载页](https://lsc.lawrence7y.top/#download) 下载对应版本的 EXE，例如 `LSC.Setup.1.7.1.exe`（Inno Setup 6 自包含安装包）。独立版支持**应用内一键下载并校验升级**：进度条下载、受控重定向白名单、Windows PE 魔数与 SHA-256 强制校验，校验通过后优雅停机并静默安装重启（`/LAUNCHAFTERUPDATE`）；下载失败/不可用时保留可信官网下载页 `https://lsc.lawrence7y.top/#download` 兜底。
- **一次装完，安装阶段不联网**：包内已内置嵌入式 Python 3.12、全部核心与 AI/OCR 依赖（含 DirectML）、FFmpeg/FFprobe、VC++ 运行库 —— 既不需要预装 Python，也不需要联网拉依赖。
- **不需要管理员权限**：默认装到用户目录（`%LOCALAPPDATA%\Programs`），不弹 UAC；需要装到 Program Files 可在向导里选择“为所有用户安装”。

无论哪种方式，首次启动均可直接使用；若机器不支持 DirectML（如虚拟机），AI 分析自动降级 CPU，不影响录制。

<details>
<summary>开发环境与测试命令</summary>

### 方式二：开发模式

前置要求：**Python 3.10+**、**Node.js 18+**、FFmpeg（PATH 中）。

```bash
# 1. 后端依赖
pip install -r requirements.txt

# 2. 前端依赖
cd lsc-electron && npm install
```

```bash
# 一键拉起后端 + Electron
cd lsc-electron && npm run dev
```

仅调试后端 / 仅调试前端：

```bash
# 仅 Python 后端（WebSocket 服务，端口 9876）
cd python-backend && python main.py

# 仅前端 Vite（纯 UI 页面）
cd lsc-electron && npx vite --config vite.dev.config.ts
```

### 测试与代码检查

```bash
set QT_QPA_PLATFORM=offscreen
pytest -v                        # Python 测试套件
ruff check lsc/                  # Python 静态检查
cd lsc-electron && npx tsc --noEmit   # TypeScript 类型检查
cd lsc-electron && npx tsc -p tsconfig.electron.json --noEmit   # Electron 主进程类型检查

# 桌面桥接契约 / 脱敏 / 主进程控制器行为测试（编译 electron TS 后用 Node 跑合成数据）
pytest -v tests/test_support_desktop_bridge.py

# 独立支持服务测试（隔离 venv + 临时 SQLite + 合成数据）
cd support-service && python -m venv .venv && .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q
```

---

</details>

<details>
<summary>版本检测与反馈（独立支持服务）</summary>

## 🛰 版本检测与反馈

自本版本起，**默认的 GitHub 检查更新流程已移除**，改为可配置的独立支持服务（`support-service/`，FastAPI + SQLite，独立依赖与进程，不进入录制进程）：

- **服务地址**：运行时可从主进程环境变量 `LSC_SUPPORT_API_URL` 覆盖，也可由分发者在**构建期注入**（Vite 主进程 `define` 常量 `__LSC_SUPPORT_API_URL__` / `__LSC_SUPPORT_DOWNLOAD_HOSTS__`，终端用户无需配置环境变量；仅注入服务地址与可信下载域名，不注入任何密钥；未设置时注入空串并沿用禁用行为）。生产必须是 HTTPS 域名（如 `https://support.example.com`，仅为占位示例，项目未内置真实域名）；仅开发模式允许 `http://127.0.0.1:<端口>` / `http://localhost:<端口>`。未配置时：反馈提交禁用并明确告知，独立版无法检查更新；商店版仍可直接打开固定商店页。
- **构建期注入示例**（在打包命令的环境里设置；CI 同样适用）：

```powershell
$env:LSC_SUPPORT_API_URL = 'https://support.example.com'
$env:LSC_SUPPORT_DOWNLOAD_HOSTS = 'downloads.example.com,cdn.example.com'  # 可选：可信下载域名允许列表
cd lsc-electron && npm run build
```

  `vite.config.ts` 只读取这两个公开变量并写入 Electron 主进程产物；运行期环境变量仍可覆盖构建期默认值，`LSC_SUPPORT_ADMIN_KEY` 等管理密钥永远不会被注入前端/主进程产物，只配置在支持服务端。**CI 发布**：`.github/workflows/ci.yml` 的 `release` job 只在 `Build unpacked app` 这一步透传仓库变量 `vars.LSC_SUPPORT_API_URL` 与 `vars.LSC_SUPPORT_DOWNLOAD_HOSTS`（未设置时为空串、沿用禁用行为），部署者需在 GitHub 仓库 Settings → Variables 设置（项目未提供真实域名）；绝不通过 Variables/Secrets 注入管理密钥或令牌。
- **版本渠道**：桌面端自动区分 Microsoft Store 版（`process.windowsStore`）与独立安装包。商店渠道只有服务端发布记录勾选「商店渠道已实测」且版本高于当前版本时才推荐更新；无法确认（无已发布版本/未标记实测）时不误报已最新，而是给出可理解提示，用户仍可打开固定深链 `ms-windows-store://pdp/?productid=9NQWM5KPRWF1`。商店渠道**不抓取商店网页、不调用非官方接口**，当前打包约束下也未接入需原生扩展或运行期外部工具的 StoreContext 只读更新检测，故保留人工渠道兜底（`storeTested`）。独立版保留可信官网下载页（`https://lsc.lawrence7y.top/#download`）兜底，`openUpdate()` 只打开主进程校验并缓存、绑定当前受信服务地址的公网 HTTPS 下载页，渲染界面不能传入网址，主进程不跟随不可信重定向；每次检查先失效旧缓存，检查失败/版本撤回后不能再打开旧链接。
- **独立版应用内下载校验更新**：独立版在用户主动点击「立即下载更新」时由主进程从可信白名单下载源拉取安装包（服务端返回 `installerUrl` / `installerSha256` / `installerSize`，仅 `standalone` 可用，`store` 严拒；直链与摘要仅存主进程内存，不返回渲染层）。下载带进度条与状态回调（`support:update-download-progress`）；受控重定向每跳校验，最多 3 跳，放行 `github.com` 初跳 → `objects.githubusercontent.com` / `release-assets.githubusercontent.com` 等 GitHub 官方发布资产域名，其余重定向主机需命中 `LSC_SUPPORT_DOWNLOAD_HOSTS` 白名单，内网/回环/明文 HTTP/未知第三方一律拒绝；响应体有大小上限与 30 秒无数据超时；落盘前强制校验文件大小、Windows PE 魔数（`MZ`）与 SHA-256（timingSafeEqual），失败即拒绝并删除临时 `.part`；安装前二次重算 SHA-256 并以 `/SP- /SILENT /CLOSEAPPLICATIONS /NORESTART /LAUNCHAFTERUPDATE` 优雅停机静默升级重启；忙碌门禁阻止中断录制。
- **Store 构建物理裁剪**：`LSC_STORE_BUILD=1` 时 Vite 注入 `__LSC_STORE_BUILD__=true` 并把 `standaloneUpdater.ts` 物理替换为 `standaloneUpdater.storeStub.ts`（`IN_APP_UPDATE_SUPPORTED=false`，`createStandaloneUpdater()` 返回 `null`，不含任何下载/安装执行代码）；Store 构建下 `supportIpc.ts` 不注册 4 个应用内更新 IPC，`preload.ts` 仅暴露核心 6 方法，`build-msix.ps1` 硬断言产物不含 `support:start-update-download` / `support:install-downloaded-update` / `/LAUNCHAFTERUPDATE`，严格遵守 Microsoft Store 政策 10.2.5。微软应用商店版仅在 Microsoft Store 渠道分发与更新，不再在官网和 GitHub Release 提供下载，但与独立版保持相同的发版节奏。
- **反馈与进度**：反馈内容由用户主动填写；日志仅在界面勾选「预览日志」后附带，且必须是本次纯本地脱敏预览（白名单日志文件尾部 512 KiB 读窗、每文件最多 400 行、允许列表行过滤、去凭证/带引号 JSON 凭证/URL/含空格路径与用户名/房间主播昵称标识/长 ID 与 token，不适合安全脱敏的行直接丢弃，UTF-8 ≤ 256 KiB）的相同内容；截图最多 3 张 PNG/JPEG（每张 ≤ 2 MiB，客户端与服务端均校验魔数）。查询凭证只在主进程用系统 `safeStorage` 加密保存，不传给渲染界面；凭证**按受信服务地址分作用域隔离**，切换服务地址不会把旧 token 发给新服务，刷新时按 id 合并并发记录。自动检查更新与进度提醒默认关闭；用户知情开启后，界面按本机定时策略（自动检查最小间隔 24 小时；进度网络查询约每 4 小时最多一次）发起检查/进度查询，失败不当作已是最新。
- **服务端保留期**：支持服务启动时与长驻期间（默认每小时后台周期清理，非阻塞、正常退出回收任务）自动删除到期日志正文与截图附件（默认 30 天，可用 `LSC_SUPPORT_CONTENT_RETENTION_DAYS` 配置，兼容旧变量 `LSC_SUPPORT_ATTACHMENT_RETENTION_DAYS`）；反馈描述/联系方式/状态/回复/修复版本等文本与进度保留至管理员删除反馈。
- **管理台**：`/admin` 提供带管理员认证的轻量页面，用于分页/筛选查阅反馈、受控下载附件、更新状态/回复、关联修复版本、管理各渠道发布（已有记录可直接编辑标题/要点/优先级/下载链接/商店已实测，无需删除重建）、受控编辑发布与手动触发到期内容清理；管理密钥只从服务端环境变量 `LSC_SUPPORT_ADMIN_KEY` 读取（缺失、仅空白或去空格后不足 16 字符即拒绝启动）。管理员代理头 `X-Forwarded-For` 默认不信任，仅在隔离于会覆盖该头的受信代理后开启 `LSC_SUPPORT_TRUST_PROXY=1`（详见 `support-service/README.md`）。
- **本地联调**（详细部署与生产 HTTPS 配置见 [support-service/README.md](./support-service/README.md)）：

```bash
cd support-service
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
# 设置至少 16 字符的随机管理密钥（占位示例，请自行生成强密钥）
# PowerShell: $env:LSC_SUPPORT_ADMIN_KEY = '请替换为随机强密钥'
set "LSC_SUPPORT_ADMIN_KEY=请替换为随机强密钥"
.venv\Scripts\python.exe -m app
# 管理台: http://127.0.0.1:8787/admin

# 另开终端启动桌面端（开发模式允许本机回环 HTTP）
set LSC_SUPPORT_API_URL=http://127.0.0.1:8787
cd lsc-electron && npm run dev
```

本地诊断包导出仍保留（仅本机生成、手动保存，不上传）。隐私说明见 [PRIVACY.md](./PRIVACY.md)。

---

</details>

<details>
<summary>使用指南与快捷键</summary>

## 🧭 使用指南

### 新手四步（应用内有引导）

| 步骤 | 操作 | 快捷键 |
| :--- | :--- | :--- |
| ① 添加房间 | 输入直播间链接，自动解析平台与画质 | — |
| ② 预览 / 录制 | 点击「预览」低延迟观看；点击「录制」落盘保存 | `r` 切换录制 |
| ③ 标记切片 | 播放到精彩处按 `i` / `o` 标记入出点，加入切片列表 | `i` / `o` |
| ④ 导出片段 | 选择切片点击「导出」（可先「一键对齐」多视角） | `Ctrl + e` |

### 全局快捷键

| 功能 | 快捷键 | 功能 | 快捷键 |
| :--- | :--- | :--- | :--- |
| 切换页面：工作台 / 设置 | `Ctrl+1` / `Ctrl+2` | 标记入点 / 出点 | `i` / `o` |
| 播放 / 暂停 | `Space` | 切换录制状态 | `r` |
| 静音 / 取消静音 | `m` | 全屏预览 | `f` |
| 批量开始录制 | `Ctrl+r` | 批量停止录制 | `Ctrl+Shift+r` |
| 多房间卡片全选 | `Ctrl+Shift+A` | 触发当前导出 | `Ctrl+e` |
| 刷新页面 | `F5` | | |

> 输入框聚焦时快捷键自动释放，不会误触发切片操作；`Ctrl` 组合键均不影响浏览器系统快捷键。

### 多视角对齐导出流程

```text
各房间预览 <video> ──► 捕获 8s 音频 (16kHz PCM)
        │
        ▼
后端 FFT 互相关 ──► 各房 content_offset（以进度最慢房间为基准）
        │
        ▼
公共时间轴建立 ──► 同时标记 i/o ──► 批量导出（墙钟映射 + offset）
```

---

</details>

<details>
<summary>录制、预览、对齐与识别原理</summary>

## 🛠 核心功能详解

### 1. 录制引擎

- **编码**：新安装默认 `copy`，直接保存音视频流。也可自动选择本机可用的编码器，或指定软件、NVIDIA、Intel、AMD 编码器。录制规格会显示实际选用的编码器。
- **磁盘满保护**：剩余空间 < 2GB 自动安全停录，防止系统与录制文件损毁
- **三层校验**：录制停止 / 重连时验证 路径存在 → 体积 > 0.1MB → 格式头（MP4 `ftyp` / FLV / MKV EBML）
- **智能重连**：网络抖动类错误自动重连，权限 / 磁盘类错误不重连并给出中文提示

### 2. 实时预览（MSE fMP4）

- 独立 FFmpeg 转码输出 fragmented MP4，WebSocket 分片推送，浏览器原生 `<video>` 播放
- 每片段约 1s，30fps 推送节奏；首帧 `init` 段 + 后续 `media` 段
- ≥3 路预览自动降为 ≤854×480@20fps，≥4 路降为 ≤640×360@15fps
- 断流自动重连（最多 3 次，指数退避），10s 无数据触发前端 watchdog

### 3. 切片与导出

- **墙钟映射**：`export_start = mark_in_wallclock - recording_start_mono - content_offset`，杜绝预览 / 录制双流延迟造成的偏移
- **全局导出队列**：并发上限 1 或 2，超限自动排队；随时可取消
- **导出选项**：转码 / 直拷、分辨率缩放、帧率、码率、竖屏 9:16、缩略图
- **失败兜底**：FFmpeg 底层报错自动转中文友好提示；提交失败回滚「排队中」状态

### 4. 多房间音频对齐

- 前端 Web Audio（AudioWorklet）从各房预览流捕获 **8 秒** PCM（16kHz mono float32）
- 后端 FFT 互相关（抛物线插值，亚毫秒精度）计算各房相对基准房的 `content_offset`
- **置信度防线**：相似度 < 0.3 判定内容不相关，自动降级 0 偏移，防止误对齐
- 对齐成功后建立公共时间轴，播放头 / 切片 / 进度条在同一坐标系

### 5. AI 持续高光分析（Valorant）

- **纯 OCR 架构**：顶部计分板 + 回合计时器 + 中央回合横幅（准备 / 结算关键词），1fps 双区域扫描
- **切片语义**：入点 = 交战阶段第一帧（交战钟 >45s 连续确认）；出点 = 下回合购买阶段第一帧
- **主房分析 → 副房映射**：只分析主房录制文件，副房按时间差映射入列
- **待确认机制**：AI 回合默认 `pending`，人工确认或精修后才导出，防止误检污染成品
- **功耗控制**：OCR 采样间隔与预算调度、预览路数压力降级、DirectML 加速（无 GPU 自动降 CPU）

### 6. 剪映草稿导出

- 分析完成 / 切片确认后一键生成**剪映草稿**（`pyJianYingDraft`），打开剪映即可继续精剪
- 草稿目录白名单安全校验，防止路径穿越

### 7. 平台支持

| 平台 | 说明 |
| :--- | :--- |
| 抖音 | 签名拉流；支持 `live.douyin.com/房间号` 直链与 `v.douyin.com/xxx` 分享短链（自动解析落地页 `webRid`） |
| B站 | API 解析 + Cookie / BiliSession 鉴权 |
| 虎牙 | 原始 JS 签名函数匹配生成流地址 |
| 斗鱼 / 快手 / 小红书 / 微博 | 平台 API / 页面解析 |
| Twitch | 公共 GQL 获取播放令牌 + usher HLS 主播放列表（`twitch.tv/<频道>`、`player.twitch.tv/?channel=<频道>`），支持画质档位映射；可选 Cookie（`auth-token`）提升订阅/受限画质可用性 |
| Kick | 频道 API 解析 `playback_url`（`kick.com/<频道>`）；可选 Cookie |
| 直链 | 直接媒体 URL |
| 通用页面 | HTML `<video>` 标签兜底 |

解析缓存：成功 30s / 失败 10s，防止高频轮询触发平台熔断。

---

</details>

<details>
<summary>技术架构、配置和打包</summary>

## 🏗 技术架构

### 三层分离

```text
┌────────────────────────────────────────────────────────────┐
│ ① 前端层 (Electron Render)                                  │
│    React + TypeScript + Vite + Ant Design + Zustand         │
│    工作台 UI · MSE 播放器 · 快捷键 · 切片列表 · 导出队列      │
└──────────────────────────┬─────────────────────────────────┘
                           │ WebSocket (localhost:9876，端口可回退)
┌──────────────────────────┴─────────────────────────────────┐
│ ② 桥接服务层 (Python Backend)                               │
│    RoomOrchestrator 编排线程 + WebSocket 工作线程            │
│    orchestrator.call 同步调用 · BroadcastHub 线程安全广播    │
└──────────────────────────┬─────────────────────────────────┘
                           │ 线程安全队列 / 广播
┌──────────────────────────┴─────────────────────────────────┐
│ ③ 核心业务层 (lsc Python 包)                                │
│    平台解析 · FFmpeg 录制/导出 · MSE 转码 · 音频对齐 · OCR   │
└────────────────────────────────────────────────────────────┘
```

### 切片精度原理：三条时间路径汇合

| 路径 | 数据流 | 产出 |
| :--- | :--- | :--- |
| ① 预览流 | CDN → FFmpeg → MSE → `<video>` | 观看 + 音频对齐 `content_offset` |
| ② 标记路径 | 用户按 `i`/`o` 时刻 | `mark_in/out_wallclock`（单调时钟） |
| ③ 录制流 | CDN → FFmpeg → 磁盘文件 | `recording_start_mono` |

三条路径通过 `time.monotonic()` 统一锚定，导出时做差即可将预览标记精确映射到录制文件物理位置。自旧版 v3.0.22（已归档）起支持 **预览 PTS 锚点**：公共轴零点取最早录制起点，播放头与切片不再错位，时间线最大值为真实会话时长。

### 目录结构

```text
├── lsc/                       # 核心 Python 包
│   ├── analyzer/              # 持续分析：OCR 回合检测、相位调度
│   ├── core/models.py         # 领域 DTO（RoomInfo/Clip/ExportOptions...）
│   ├── core/services/         # 录制 / 导出 / MSE / 共享进样 / 时间线
│   ├── platforms/             # 平台适配器（Protocol + Registry）
│   ├── recorder/ · exporter/  # FFmpeg 控制
│   └── editor/audio_aligner.py# 音频互相关对齐
├── python-backend/            # WebSocket 桥接服务
│   ├── main.py · server.py    # 入口 / WS 服务器
│   └── handlers/              # 房间 / 时间线 / 分析 / 导出 / 对齐 / 剪映
├── lsc-electron/              # Electron 前端
│   ├── electron/              # 主进程 / preload
│   └── src/                   # 工作台 / 预览 / 时间线 / 设置
├── tests/                     # pytest 测试套件
├── data/                      # rooms.json 等运行时数据
└── docs/                      # 设计文档与提示词
```

---

## ⚙️ 配置与数据

| 项 | 位置 | 说明 |
| :--- | :--- | :--- |
| 录制 / 编码 / 预览 / OCR 设置 | 根目录 `settings.json` | GUI 设置页可视化修改 |
| 房间列表 | `data/rooms.json` | 原子写入（`.tmp` + replace）防损坏 |
| 录制历史 | `recording_history.json` | 会话历史记录 |
| 日志 | `%APPDATA%\lsc-electron\logs\` | 单文件 ~2MB × 5 自动滚动 |
| 日志级别 | 环境变量 `LSC_LOG_LEVEL` | 默认 `INFO` |

常用设置键：`encoder`（编码器）、`crf`（质量）、`bitrate`（码率）、`quality`（画质）、`shared_ingest_enabled`（共享进样）、`export_max_concurrent`（导出并发 1/2）、`ocr_accel`（OCR 加速 auto/dml/cuda/cpu）、`preview_quality`（预览画质）、`timeline_replay_seconds`（时间线回放 0/120/300/600 秒）。

---

## 📦 构建打包

### 自包含安装包（Inno Setup 6）

```powershell
cd lsc-electron
.\build-installer.ps1
```

流程：`prep-bundle.ps1`（下载约 1.5GB 依赖并打进包）→ `verify-bundle.mjs` → `npm install` → `tsc --noEmit`（renderer + Electron 主进程）→ `vite build` → `electron-builder --win dir` → `verify-artifact.mjs` → `scripts\build-inno.ps1`。

产物位于 `lsc-electron/release/`：`LSC 直播切片系统 Setup x.y.z.exe`。该包为**自包含离线安装包**：载荷就是 `release\win-unpacked`（已含 Python / 依赖 / FFmpeg / VC++ 运行库），安装期只做「拷文件 + 建快捷方式」，**不联网、不提权、不跑任何脚本**。

只编安装包（已有 `release\win-unpacked` 时）：`npm run build:inno`。编译器定位顺序：`$env:ISCC_PATH` → PATH 里的 `iscc` → 注册表卸载项 → 常见安装目录；找不到会直接给出安装命令（`winget install --id JRSoftware.InnoSetup`）。

> 2026-12 决策：**NSIS 安装包已下线**（旧钩子在依赖安装失败时会 `Abort` 整个安装，用户彻底装不上），交付改以 Inno Setup 6 自包含 `.exe` 为主。
> **Microsoft Store（MSIX/AppX）渠道已于 2026-12-14 重新启用**：商店包仍要求剔除 `uv` / 运行时依赖安装器（政策 10.2.5），因此它是从同一份 `release\win-unpacked` 载荷上**单独裁剪**出来的产物，不影响 `.exe` 口径；产物仅在 Microsoft Store 渠道分发与更新，不再在官网和 GitHub Release 提供下载，每次发版仍通过 Partner Center 同步提交，与独立版保持相同的发版节奏。
>
> 打商店包（需先有 `.bundle` 自包含运行时）：`cd lsc-electron && .\scripts\build-msix.ps1`（首次加 `prep-bundle -WithDeps`），产物 `release\LiveStreamClipper-<version>.appx`。脚本会设置 `LSC_STORE_BUILD=1`（Vite 将 `standaloneUpdater.ts` 替换为 `standaloneUpdater.storeStub.ts`，物理裁剪应用内下载/安装代码）、自检清单身份（`identityName` / `publisher` 必须与 Partner Center 一致）、拒绝任何 Setup.exe 包装式产物，并硬断言产物不含 `support:start-update-download` / `support:install-downloaded-update` / `/LAUNCHAFTERUPDATE`。

> **默认自包含**：安装包内置 Python 运行时、全部 Python 依赖与 FFmpeg，安装阶段**不联网**。
> 需要小体积包时可显式构建薄包（仅用于自有机器/内测）：`npm run prep-bundle:thin` + `electron-builder --win dir`。
> 薄包依赖首次启动时联网获取，失败不再中断安装，应用内会提示重试或降级。

### 打包前预检（强烈建议）

```powershell
cd lsc-electron
npm run prep-bundle      # 准备自包含运行时（依赖指纹未变则秒级跳过）
npm run verify-bundle    # 缺 python/uv/numpy/ffmpeg 直接失败，避免产出装不上的包
```

> 背景：electron-builder 对缺失的 `extraResources` 源目录只打警告继续，会静默产出
> 「不含嵌入式运行时的安装包」——用户侧表现为安装阶段报错、装不上。预检把这类问题
> 提前到构建期。守卫测试：`tests/test_installer_pipeline_guards.py`。

---

</details>

<details>
<summary>查看版本历史</summary>

## 📜 版本历史

### v1.7.1（2026-12-26）— 建议立即更新

- **独立版应用内一键下载校验升级**：新增程序内带进度条下载、受控重定向白名单、Windows PE 魔数与 SHA-256 强制校验、忙碌门禁防中断录制及优雅停机静默重启（`/LAUNCHAFTERUPDATE`）；保留可信官网下载页（`https://lsc.lawrence7y.top/#download`）兜底；Store 版构建期物理裁剪自更新模块（政策 10.2.5）
- **修复持续分析收尾偶发 0 切片缺陷**：连续 `finalize_tail` 尾窗保留活跃 `COMBAT`/`SETTLE` OCR FSM 与游标，不再静默清零进行中回合；`auto` 档补充赛事/夺冠/全球冠军赛/总决赛/大师赛关键词
- **分发渠道分流**：微软应用商店版仅在 Microsoft Store 渠道分发与更新，不再在官网和 GitHub Release 放出下载，双渠道保持相同发版节奏

### v1.7.0 — 百倍优化计划（2026-12-26）

- **性能与内存大幅跃升（真机实测）**：编排 COW 只读快照 **0.4 µs** 消除 10s 排队超时；前端 MSE 零拷贝视图解析 **759× 加速**；4 路 1080p60 预览 H.264 直通 **CPU 降 96.6%（29.7×）且省 900 MiB 内存**；MSE 封帧 **20.4×**；广播序列化 **18.7×**；非关键帧 `copy` 导出支持 **Smart Rendering**（中段无损直拷 5×～25× 提速）；全 CUDA 9:16 竖屏零 `hwdownload`（CPU -83%、SAR 1:1 / DAR 9:16）；12 房音频对齐 **3.38× 加速**（272.6 ms）；运行时 5 文件模型白名单让安装包模型直降 **40.25 MB（-68.6%）**
- **21 项已知隐患与外部兼容风险全面治理（`RISK-001` ~ `RISK-021`）**：彻底消除录制 9s 重连风暴、MSE 300s 断裂假死、`QuotaExceededError` 左缘删未来帧、并发预览孤儿进程、`Fmp4SegmentParser` 假 `mdat` 截断、截断抽帧静默接受、OCR DirectML 静默退化不可观测、多房 ORT 显存 OOM、剪映多草稿 UUID 冲突、斗鱼固定 `did` / 抖音 86s 超时、Chrome v20 加密识别、流过期 hex 误杀、Windows ORT/DML 包覆盖冲突及多实例并发写盘风险
- **升级建议**：全面提升多路录制/预览流畅度、导出速度与长跑稳定性，强烈建议所有用户升级至 **`v1.7.0`**

### v1.6.2（2026-12-25）— 建议升级

- **全新版本检测与更新中心**：接入独立支持服务（不再默认请求 GitHub 检查更新），彻底改善国内网络下检查更新易受限/失败的问题；自动区分独立安装包与 Microsoft Store 双渠道更新指引
- **内置用户反馈与进度查询**：支持在应用内直接提交 Bug/功能建议、预览脱敏日志与附带截图（PNG/JPEG），并实时查询处理进度与回复
- **升级建议**：建议所有 `v1.6.1` 及以下版本用户升级至 **`v1.6.2` 及以上版本**，以获得后续稳定的版本推送与问题反馈服务

### v1.6.1（2026-12-22）

- **修复检查更新报「GitHub API 请求过多」**：API 限流时自动回退到 GitHub Releases Atom 订阅

### v1.6.0（2026-12-22）

- **新增海外平台支持：Twitch、Kick**（频道链接解析、画质映射、可选 Cookie）
- **首次使用引导更新**，并新增设置页「查看新手引导」入口
- **图标统一**：窗口、系统托盘、托盘菜单、任务栏、商店磁贴统一为同一应用图标

### v1.5.3（2026-12-14）

- **打包体系切换为 Inno Setup 6 全离线安装包**：下线 NSIS，内置嵌入式 Python 3.12、全部核心与 AI/OCR 依赖、FFmpeg/FFprobe 与 VC++ 运行库，安装期不联网、不提权、自动关闭运行中的旧实例；同期商店（AppX/MSIX）构建链路一度下线，**2026-12-14 已按商店政策（剪辑运行时依赖安装器）恢复并提交 v1.5.3.0**
- **依赖链深度修复**：消除 `opencv-python` 与 `opencv-python-headless` 双版本覆盖污染（包体显著瘦身）、修复简体中文 Windows PowerShell 5.1 无 BOM 解析报错、解决运行时 FFmpeg 哈希死锁与 `uv` 临时目录权限冲突、新增打包后隔离产物验收 `verify-artifact.mjs`
- **最后一公里体验与稳定性补完**：启动页自包含降级入口完善、设置页新增国内镜像切换与依赖修复入口、后端退出即时通知（`backend-exited`）与启动错误主动拉取、加房校验 15s 超时防锁死、`openPath` 失败显式提示、200 切片截断提醒、未知 WS action 即时错误帧，以及剪映草稿与前端 `refining` 定稿门禁对齐

### v1.5.2（2026-12-10）

- CI 全矩阵修绿（Linux/Windows × Python 3.10–3.12 + 前端三线），修复无 D3D11 设备导出失败、导出启动失败悬挂、FFmpeg 9 `-thread_queue_size` 兼容与 DNS 抖动误判

### v1.5.1（2026-12-10）

- 推出自包含安装包与打包前预检（`verify-bundle`）、预览直通 `-c:v copy`、`crypt32` DPAPI Cookie 加密、抖音短链解析与平台自检修复

### v1.0.17（2026-09-16）

- **放大预览控制条一体化 + 自动隐藏**：时间线与走带按键合成同一块玻璃面板；默认向下隐藏，鼠标经过滑出、静止 2.5s 自动收起（拖动时间线 / 画质下拉打开期间钉住，键盘焦点由 `:focus-within` 兜底）
- **窗口播放（原生画中画）**：放大态控制条新增「窗口播放」按钮，一次点击 = 缩小回网格 + 进入系统原生画中画小窗，可跨应用常驻，退出小窗不重新放大
- **回放交互口径对齐（能点的范围 = 真能回放的范围）**：放大预览条可点/可拖范围改为真实缓冲范围，回放设置只作上限；新增 2s 边界容差，分片边界/浮点误差不再把一次普通点击推给重量级的本地文件回看通道
- **移除放大预览区误导性时长文案**：删除「回看设置 X · 实际可回放 Y」，主时间线紫标（真实起点 / 真实可回放量）不变

### v1.0.16（2026-09-13）

- **界面重设计**：工作台浅色 + 品牌色 `#31B3AE` 主题统一，房间卡片布局简化（徽章归入头部与元数据行），新增通知岛与状态标签体系，分析进度与导出摘要一目了然
- **官方解说分支性能增强**：在线微步骤与媒体预算约束优化；标记支路推理异常自动隔离（DML OOM 不再拖垮主链路）；A5 幅度上限按实测放宽，修复误裁
- **设置缓存毒化（P0）**：修复保存设置后所有连接失效的崩溃
- **本地文件回看**：定位死线改为停滞看门狗，出画前读取块放大 4× 加速追赶
- **切片标签撞号**：改用 per-room 单调计数器，跨回合不再撞号
- **草稿重叠对账**：收尾补扫的重叠候选进 `excluded_clips`，`skipped_unaccounted` 恢复恒等 0
- **平台抓取**：统一默认直连，死代理不再阻断解析
- **安装包隐私加固**：打包不再携带任何本地配置、录制历史与日志

### v1.0.15（2026-09-11）

- **草稿静默丢弃清零**：终态权威快照跨会话保留、扫描通路终态补投影、权威注册表接线修复，已定稿切片不再丢失
- **跳过原因可辨**：结构化 `reason_code`（`END_NOT_FINAL` / `NEVER_AUDITED` / `OVERLAP_DEDUP` 等），切片列表逐条标注「为什么没进草稿」
- 同名草稿不再互相覆盖；收尾完成判定收紧（C6）；新增离线复算工具与 L3 真实环境验收全绿

### v1.0.14（2026-09-11）

- **导出门禁对齐后端**：赛事切片导出不再被「必须人工确认」多余拦截（两端判据钉死，回归夹具保护）

### v1.0.13（2026-09-11）

- **官方解说分支审计存活**：取消路径结论不丢、预算耗尽降级留队不交半成品、超长候选分裂推进与在线预取媒体预算约束、审计任务卡死可观测

### v1.0.12（2026-09-10）

- **持续分析 → 剪映草稿链路修复**：新录制 epoch 隔离（旧会话切片不再混入）、审计拒绝终态同步清理（被拒回合不再混入草稿）、草稿生成三重权威校验

### v1.0.11（2026-09-01）

- **稳定性修复**：对齐锚点按每路音频捕获结束时刻修正，修复时间线 / 导出 / 剪映 6–7 秒错位
- **录制回看**：时间线拖出直播 MSE 缓冲后自动切换到本地录制文件回放，支持按需 seek
- **时间线**：1x 视图最左端恒定 00:00，不再因拖拽/精修右移
- **持续分析**：OCR 边界精修、回合合并保护、收尾扫描锚定优化
- **Microsoft Store**：添加商店徽章与自包含 AppX 构建说明（该渠道在 2026-12 一度下线，**已于 2026-12-14 恢复并提交 v1.5.3.0**；商店包与 Inno Setup `.exe` 同源于一份自包含载荷）

### 旧版 v3.0.22（已降级存档，不再作为当前版本号）

- **时间线锚点系统**：公共轴零点取最早录制起点，MSE 预览 PTS 与录制媒体起点统一锚定，修复播放头与切片错位、时间线默认最大值异常
- **剪映草稿增强**：草稿生成与校验逻辑重构，支持更多切片场景
- **前端稳定性**：刷新按钮防误触重构、房间卡片增强（竖屏/对齐状态）、批量操作体验优化
- **对齐链路**：`preview_current_time` 元数据随对齐请求上报，旧数据自动退化兼容
- 新增 `docs/CERTIFICATION_DESCRIPTION.md` 认证说明

### 旧版 v3.0.21（已降级存档，不再作为当前版本号）

- **稳定性（长期挂机）**：录制重连后台化、编排线程防死亡、导出防挂死（终态必达 + 6h 兜底）、OCR 抽帧子窗化（内存尖峰 330MB → 40MB）、MSE watchdog 恢复上限、心跳定时器泄漏修复、广播超时剔除、日志轮转、FFmpeg `-headers` 超长防御
- **功能**：新手引导、设置页检查更新显示发布说明
- **安装体验**：安装期依赖国内镜像、VC++ 运行库自动检测 / 升级、DirectML 不可用自动降级 CPU

### 旧版 v3.0.0（已降级存档，不再作为当前版本号）

- **持续分析**：Valorant OCR 权威边界、相位调度、副房映射、待确认再导出
- **页面优化**：工作台 UI 统一、Modal / 设置抽屉溢出修复、分析进度与导出摘要
- **功耗优化**：OCR / 预览压力调度、共享进样可选、DirectML 加速

完整更新说明见 [CHANGELOG.md](./CHANGELOG.md)。

---

</details>

## ❓ 常见问题

**Q：安装后首次启动需要联网吗？**
不需要——所有运行组件（Python / 依赖 / FFmpeg / VC++ 运行库）已内置在 Inno Setup 自包含安装包里，一次装完；录制 / 分析本身仅需能访问直播间。

**Q：虚拟机 / 无 GPU 机器能用 AI 分析吗？**
可以。DirectML 不可用时自动降级 CPU，仅分析速度变慢，录制功能不受影响。

**Q：预览与录制的画质一致吗？**
录制是独立 FFmpeg 进程，按设置参数（`copy` 直拷或指定编码器）落盘，**画质无损**；预览是为低延迟转码的 MSE 流，两者互不影响。

**Q：导出片段时间不准怎么办？**
确认已执行「一键对齐」（多房场景）；单房场景墙钟映射自动补偿预览延迟，若仍偏移可检查录制是否发生过重连（重连会生成新的录制段）。

**Q：数据存哪里？会上传吗？**
本机数据本地存储，无遥测、无上报。网络仅用于：拉取直播流；在您手动操作或知情开启自动检查更新/反馈进度提醒后访问所配置的 LSC 支持服务（检查更新只发送当前版本号与渠道；提交反馈发送您填写/勾选的内容，日志需勾选预览且已脱敏，截图会校验；查询进度只发送反馈 ID 与私密凭证请求头）；独立版在您主动点击「立即下载更新」时从可信白名单下载源拉取安装包并做 PE 魔数与 SHA-256 校验；或打开 Microsoft Store 固定页面 / 主进程校验过的 HTTPS 下载页。未配置支持服务地址时不会发起任何支持服务请求，也不会再默认访问 GitHub 检查更新。您提交的反馈内容保存在所配置支持服务端：日志与截图默认 30 天后自动删除，反馈文本与进度保留至管理员删除。自包含安装包不下载运行依赖（已内置）；若使用薄包构建，则只在首次启动时联网一次。Microsoft Store 版在构建期物理裁剪独立版更新器（`standaloneUpdater.storeStub.ts`），不含应用内下载器。

---

## 🤝 贡献

这是一个以「单人维护 + AI 辅助」为主的项目，欢迎 issue 与 PR。提交前请先跑通门禁：

```bash
pytest -q && ruff check . && mypy --show-error-codes
cd lsc-electron && npx tsc --noEmit && npx tsc --noEmit --project tsconfig.electron.json && npx vitest run
```

约定：

- **一个 PR 只做一件事**（修复与重构分开），并在描述里给出根因与验证方式；
- 涉及录制/预览/导出/时间轴的改动，请附带 `tools/e2e/run_functional_check.py` 的结果；
- 不要提交本机配置、录制产物、日志与设计素材（已由 `.gitignore` 覆盖）；
- 详细工程约束见 [CLAUDE.md](./CLAUDE.md)（架构契约、禁止事项与守卫测试名）。

## 🔒 隐私与许可

- **隐私**：本机数据本地存储、无遥测、敏感信息脱敏；仅在您手动操作或知情开启自动检查/进度提醒后访问所配置的支持服务（日志与截图按保留期自动删除，反馈文本与进度保留至管理员删除），详见 [PRIVACY.md](./PRIVACY.md)
- **许可证**：本项目基于 **GPL v2** 发布
- **技术栈**：Electron · React · TypeScript · Vite · Ant Design · Zustand · Python · FFmpeg · WebSocket

---

## 🧪 工程化交付：评测 / 排障复盘 / 压测

> 面向项目唯一外部大模型链路 —— **Jev 高光判决**（`lsc/analyzer/jev_judge.py`：回合语义 state → SystemOne 结构化判决 → 门控）。脚本仅依赖 Python 标准库，**默认离线零费用**；任何真实收费调用都必须显式开启并受费用上限保护（Key 只从环境变量 `TYPESAFE_API_KEY` 读取）。

### 自动化评测（Eval）

- **85 条边界用例 / 9 个维度**：常规高光与常规局、空/畸形/超长输入、口语错别字、歧义、超出能力范围、提示词注入、缺失上下文（含 `round_key` 时间桶回归）、API 故障注入（401/403/429/5xx/timeout/畸形响应）。
- **本次离线 dry-run 实测**：`83 / 85` 通过；确定性契约断言 `100%`；真实检出 2 个响应解析缺口（`excitement.score=9.5` 越界被接受、负 Token 产生负成本）；68 条语义用例尚未调用真实模型，报告明确标注「待实测」。
- 支持 `--limit` / `--category` / `--label` / `--compare <旧报告>`、并发与安全重试、费用硬上限；输出原始 JSON + Markdown 汇总。
- 复现（零费用）：

```bash
python eval/run_eval.py --label dryrun-selfcheck
```

- 文档与用例：[`eval/README.md`](./eval/README.md) · [`eval/cases.jsonl`](./eval/cases.jsonl) · 脚本 [`eval/run_eval.py`](./eval/run_eval.py)

### 脱敏真实失败 Trace 复盘

- 新增轻量 Trace 模块 [`lsc/analyzer/jev_trace.py`](./lsc/analyzer/jev_trace.py)：记录 `request_id`、分步 `latency_ms`、模型版本、Token 用量、脱敏输入/输出摘要、HTTP 重试与门控结果；内置 Bearer/API Key/邮箱/手机号/用户目录/内网 IP 脱敏与写前 fail-closed 检查（`eval/trace_capture.py --check`）。
- **真实 live 单次探活**（2026-12-23，`jev-1.14.0`）：只带 5 个上下文键的回合输入得到 `p_clip=0.13 / routine`，`total_latency_ms=8171`、`846 in / 92 out tokens`，被 0.6 门控拒绝 —— 与仓库既有 20 条真实回合「全部 False、P 0.150–0.190」的盲判结论一致（n=1，仅验证链路）。
- 另一个由 Eval 确定性检出的真实失败：畸形响应 `score=9.5` 被当成有效判决 / 负 Token 产生负成本，根因定位到 `jev_judge.py:733-735` 与 `:751-754`，修复方案待确认（本次未改核心业务代码）。
- 完整复盘：[`docs/trace-postmortem.md`](./docs/trace-postmortem.md)

### 端到端延迟与成本压测

- [`eval/bench.py`](./eval/bench.py)：支持并发 `1/5/10`（可逗号配置多阶段）、每阶段请求数、`--max-cost-usd` / `--max-requests` 硬上限、可配置单价与价格来源日期；采集 P50/P95/P99、错误率/超时率、吞吐、输入/输出 Token（接口真实 `usage` 优先）、单次与每千次预估成本。该接口为非流式 JSON，TTFT 记为 `N/A`。
- **压测主表待实测填充**（遵循「大批量调用收费 API 前先确认」原则，本次未跑批量）；仓库既有 13 次真机记录仅作参考：input 均值约 1050 tokens/次，单次约 `$0.000044`，12 路 × 8h（3840 次）约 `$0.17 / 场`（`docs/reports/jev-integration.md`，2026-09-20）。
- 表格、环境元信息、费用预估与复现命令：[`docs/benchmark.md`](./docs/benchmark.md)

```bash
# 离线自检（零费用）
python eval/bench.py --mode mock --concurrency 1,5,10 --requests 6 --label bench-mock
# 真实压测（确认费用后执行；60 次请求预计 < $0.01）
python eval/bench.py --mode live --concurrency 1,5,10 --requests 20 --max-cost-usd 0.05 --label bench-live
```
