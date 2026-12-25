# Microsoft Store 英文列表文案（用于修复 10.7 Localization）

> 提交到 Partner Center 时，请在 **en-US** 语言下使用以下文案；**zh-CN** 语言下保留现有中文文案。
> 当前应用版本：**1.7.0 (100x Optimization Plan)**。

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
v1.7.0 — 100x Optimization Plan (Recommended Update)

[Performance & Memory Breakthroughs (Verified on Real Hardware)]
• 4-Stream Preview Pass-Through: Prefers H.264 stream copy without transcoding, cutting preview CPU usage by 96.6% (29.7x) and saving ~900 MiB RAM (8.0x)
• Zero-Copy MSE Playback: Eliminates redundant ArrayBuffer copies on binary video frames (759x faster parsing, 0 extra allocations)
• Ultra-Low-Latency Orchestration & Messaging: Lock-free COW read snapshots (0.4 µs) eliminate 10s timeouts; 20.4x faster MSE framing; 18.7x faster state broadcast serialization
• Faster Precision Exports: Smart Rendering for non-keyframe copy cuts (lossless middle copy, 5x–25x faster); full-CUDA zero-copy 9:16 vertical export (-83% CPU, exact 1:1 SAR / 9:16 DAR); 3.4x faster cached source probing
• Faster Multi-Angle Sync & Smaller Package: 3.38x faster 12-room audio alignment (sub-ms accuracy); removed 40.25 MB (-68.6%) of unused experimental model weights

[21 Reliability & Compatibility Fixes]
• Eliminated 9s recording reconnect storms, 300s MSE buffer-gap freeze deadlocks, and background-tab false stall resets
• Fixed concurrent preview orphan processes, strict ISO BMFF box parsing, truncated frame detection, and shared ONNX session VRAM usage
• Made DirectML-to-CPU OCR fallback observable and prevented Windows ONNX Runtime package conflicts
• Generated unique UUIDs & non-overlapping microsecond timing for JianYing drafts; hardened platform adapters, Chrome v20 cookie detection, and stream expiry parsing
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
