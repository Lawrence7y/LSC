# Microsoft Store 英文列表文案（用于修复 10.7 Localization）

> 提交到 Partner Center 时，请在 **en-US** 语言下使用以下文案；**zh-CN** 语言下保留现有中文文案。
> 当前应用版本：**1.7.1 (100x Optimization Plan + Finalization Fix)**。

---

## 产品名称 / Name

```
LiveStreamClipper
```

> ⚠️ 当前已保留的产品名为 `LiveStreamClipper`（无空格）。若希望商店标题显示
> `Live Stream Clipper`（与 appx displayName 一致），请先用「保留更多名称」保留
> **Live Stream Clipper**，再在产品名称中选择；若该名称被占用，保持
> `LiveStreamClipper` 即可（appx 的 displayName 已设为 Live Stream Clipper，安装后显示不受影响）。

## 简短描述 / Short Description（约 100 字符，上限 270）

```
Record up to 12 live rooms at once, mark highlights on synchronized timelines and export clips in one click.
```

## 完整描述 / Description

```
Live Stream Clipper (LSC) is a multi-room live recording and clipping tool built for stream highlighters, esports fans and content creators.

RECORD UP TO 12 ROOMS AT ONCE
• Add Douyin, Bilibili, Huya, Kuaishou, Douyu, Xiaohongshu, Weibo or direct stream links
• Up to 12 concurrent recordings and 4 low-latency previews
• Hardware encoding (NVIDIA NVENC / Intel QSV / AMD AMF) or CPU encoding, plus lossless stream copy mode

CLIP IN ONE CLICK
• Watch synchronized multi-room previews on one screen
• Press I / O (or click) to mark clip in/out points on the shared timeline
• Add clips, review boundaries, then export — vertical 9:16 or horizontal

MULTI-ANGLE SYNCHRONIZED EXPORT
• One-click audio alignment across rooms using audio cross-correlation
• Export multiple camera angles of the same moment perfectly in sync

AI HIGHLIGHT DETECTION (VALORANT)
• Continuous analysis auto-detects combat rounds from the recording
• OCR-based round detection with round-by-round review and confirm workflow
• Post-recording final scan to capture trailing rounds

FAST EXPORT WORKFLOW
• Global export queue with progress and one-click cancel
• Optional JianYing (CapCut China) draft generation for further editing
• Open exported files or their folders directly after export

Stable, private and local: all recording, analysis and export runs on your own PC.
```

## 此版本的新增功能 / Release Notes

```
v1.7.1 — Continuous Analysis Finalization Fix & Store Hardening (Recommended Update)

[What's Fixed in v1.7.1]
• Fixed an issue where stopping continuous analysis could occasionally produce 0 rounds: contiguous tail finalization now preserves active in-progress round state instead of resetting the FSM before closing
• Improved automatic broadcast profile detection for official tournament replays and finals so tournament rounds split accurately
• Build-time Store channel isolation strictly ensures all Store updates remain managed exclusively by Microsoft Store (Policy 10.2.5)

[Includes Full v1.7.0 100x Optimization Plan]
• 4-Stream 1080p60 Preview Pass-Through: H.264 stream copy cuts preview CPU by 96.6% (29.7x) and saves ~900 MiB RAM (8.0x)
• Zero-Copy MSE Playback (759x faster parsing, 0 extra allocations), lock-free COW orchestration snapshots (0.4 µs), and 20.4x/18.7x faster MSE framing & state broadcasts
• Precision Exports: Smart Rendering for non-keyframe copy cuts (5x–25x faster), full-CUDA zero-copy 9:16 vertical export (-83% CPU, 1:1 SAR / 9:16 DAR), and 3.38x faster 12-room audio alignment
• Resolved 21 long-run reliability & compatibility issues (MSE freeze deadlocks, 9s reconnect storms, DirectML fallback observability, JianYing UUID collisions, and platform parsers)
```

## 短标题 / Short Title（可选）

```
Live Stream Clipper
```

## 语音标题 / Voice Title（可选）

```
Live Stream Clipper
```

## 关键字 / Search Terms（最多 7 个，每个 ≤40 字符）

```
live stream clipper
live stream recorder
highlight clips
valorant highlights
video clipping
screen recorder
clip maker
```

## 版权和商标信息（可选）

```
© Lawrence7Y. All product names and trademarks mentioned are the property of their respective owners.
```

---

## Partner Center 提交检查清单（10.7 相关）

- [ ] en-US 下填写：名称、简短描述、完整描述、关键字（上文文案）
- [ ] 截图至少 1 张（建议 4-8 张，使用英文界面）
- [ ] zh-CN 下保留中文列表，确保两个语言均有完整内容
- [ ] 确认「支持的显示语言」同时包含 English (United States) 和 中文（简体）
