# 阶段 4 UI 改动的实机验证（2026-11-04）

> 前几轮一直缺「真实窗口截图对比」。本轮用 Vite dev server + 浏览器把界面真跑起来，
> 逐项验证了阶段 4 的改动。**发现并修复了 2 个只有实机才能发现的缺陷。**

## 0. 方法

```bash
# 1. 起 Vite dev server（.claude/launch.json 的 vite-dev，端口 5300）
# 2. 起后端（LSC_DATA_DIR 指向临时目录）
LSC_DATA_DIR=/tmp/ui_backend LSC_WS_TOKEN_REQUIRED=0 python python-backend/main.py
# 3. 浏览器打开 http://localhost:5300，用 __appStore__ 注入测试数据
```

视口按需切到 **1280×720 / 1280×768**（bug 16 的目标尺寸）。

**局限**：这是浏览器 + Vite，不是打包后的 Electron 窗口。
`dependencyStatus`（编码器能力探测）走 Electron IPC，浏览器里拿不到 ——
所以 UI-05 的「实际将使用 X」提示未能在本环境验证。

## 1. 验证结果

| 条目 | 实测 | 结论 |
|---|---|---|
| UI-14 网格列数 | 2 房 → 2 列铺满；6 房 → 3 列 × 2 行 | ✅ 与 `computeRoomGridColumns` 一致 |
| UI-16 最小窗口 | 1280×720 下 body 无溢出（768 = 768） | ✅ 布局完整 |
| UI-07 已录标签 | 录制中房间底部显示 `00:00:14 已录` | ✅ |
| UI-13 画质下拉 | 完整显示「高清 720p」 | ✅ 不再截断 |
| UI-01 预览失败 | 显示红图标 + 原因 + 「重试」 | ⚠️ **修后**才成立，见 §2 |
| 编码器默认值 | 显示 `copy（直拷，最省）` | ⚠️ **修后**才成立，见 §2 |

## 2. 实机发现的两个缺陷

### 2.1 UI-01：错误提示被加载态吞掉

**现象**：注入 `mse_error` 后界面上完全看不见，仍显示「正在拉流/转码…」。

**原因**：渲染顺序是

```
room.preview_enabled ? <VideoPreview/> : room.mse_error ? <错误/> : <启用预览/>
                                      ↑ 这个分支永远到不了
```

预览失败时后端还没清 `preview_enabled`（仍为 true），于是落进 `VideoPreview` 分支，
错误被它内部的加载态盖住。

**修复**：把错误判断提到前面 —— `room.preview_enabled && room.mse_error ? <错误/> : ...`

**为什么之前没发现**：单测断言的是「`mse_error` 时有渲染原因 + 重试」，
只 grep 源码文本；**没有任何测试检查分支顺序**。

**新增守卫**：`uiPhase4Guards.test.ts::错误分支必须优先于 preview_enabled 分支`，
断言 `room.preview_enabled && room.mse_error` 的出现位置早于 `: room.preview_enabled ? (`。
已用「把分支改回去 → 用例失败」验证有效。

### 2.2 前端默认编码器与后端不一致

**现象**：设置页「默认编码器」显示 `h264_nvenc (NVIDIA，推荐)`，而后端
`load_settings()` 的默认块是 `'encoder': 'copy'`。

**原因**：`appStore.ts` 的 `defaultSettings.encoder` 仍是 `h264_nvenc`。
后端返回前 UI 先用自己的默认值，于是启动瞬间显示 NVIDIA ——
与阶段 2 定下的「录制默认直拷」矛盾。

**修复**：`defaultSettings.encoder` 改为 `'copy'`，并在注释里写明
「必须与后端 `room_handler.load_settings()` 的默认块保持一致」。

**为什么之前没发现**：阶段 2 只改了后端默认值与 `ExportProfile` 默认值，
前端 store 的镜像默认值漏了。类型系统不会发现（都是合法字符串）。

## 3. 仍未验证的

| 项 | 原因 |
|---|---|
| UI-05「实际将使用 X」 | 依赖 `dependencyStatus`（Electron IPC），浏览器环境拿不到 |
| UI-02 导出完成 toast | 需要真实导出流程 |
| UI-08 适配回放窗口按钮 | 需要真实录制 + DVR 缓冲 |
| UI-17 漂移状态 | 需要两个房间的真实预览流 |
| 深浅主题切换 | 未测 |
| 真实 Electron 窗口（含系统边框/DPI 缩放） | 需打包运行 |

## 4. 一个实测发现的产品问题（未修）

1280×768 下 **6 路卡片需要内部滚动**才能看全（网格容器 `scrollHeight 582 > clientHeight 501`），
与 `PRODUCT.md` 的「6 路画面在标准 1080p 屏幕下同屏无滚动展示」有出入。

这不是阶段 4 引入的（网格列数与卡片高度都没改），是**既有问题**：
卡片高度由预览 `aspect-ratio` 决定，在 720p 高度下 2 行放不下。
修它需要调卡片高度或紧凑模式密度，属于视觉设计改动，记录待产品决定。
