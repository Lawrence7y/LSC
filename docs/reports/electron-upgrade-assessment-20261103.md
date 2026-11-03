# SEC-03 · Electron 升级评估（2026-11-03）

> **结论先行：本轮不升级，给出可执行的升级路径与风险清单。**
> 理由见 §3 —— 这是发布级改动，在没有打包/安装环境的情况下盲升只会把
> 风险从"已知的旧版本"换成"未知的新版本"。

## 1. 现状

| 项 | 值 |
|---|---|
| `electron`（package.json） | `^30.5.1`，实际安装 **30.5.1** |
| Electron 30 对应 Chromium | 124 |
| 维护状态 | **已停止维护**（Electron 只维护最近 3 个大版本） |
| `electron-builder` | `^24.9.1` |
| `vite` | `^5.0.8` |
| `vitest` | `^1.6.1` |

计划 D-06 的目标：升到「当前仍受支持的稳定大版本，且不低于 npm audit 给出的
修复版本（44.9.0）」。查询 npm 官方源（2026-11-03）：

```
latest:   45.2.1
44-x-y:   44.10.1
43-x-y:   43.8.6
42-x-y:   42.11.18
```

即 30 → 44/45，**跨 14 个大版本**。

## 2. 升级需要改动的面（已实测统计）

主进程 `electron/main.ts` 使用的 Electron 主进程 API（按调用次数）：

| API | 次数 | 升级风险 |
|---|---|---|
| `ipcMain.handle` / `ipcMain.on` | 33 + 2 | 低 —— 接口长期稳定 |
| `app.getPath` / `isPackaged` / `quit` / `getVersion` / `on` | 21 / 10 / 6 / 5 / 4 | 低 |
| `shell.openPath` / `openExternal` / `showItemInFolder` | 3 / 3 / 1 | 低 |
| `dialog.showSaveDialog` / `showOpenDialog` | 2 / 1 | 低 |
| `app.setLoginItemSettings` | 2 | **中** —— 各平台语义多次微调 |
| `session.defaultSession.webRequest.onHeadersReceived` | 1 | **中** —— CSP 注入点，行为需重验 |
| `nativeImage.createFromPath` / `createEmpty` | 1 / 1 | 低 |
| `app.requestSingleInstanceLock` | 1 | 低 |
| `Menu.setApplicationMenu` / `buildFromTemplate` | 1 / 1 | 低 |
| `mainWindow.setAspectRatio` | 1 | **中** —— BUG-16 已指出它与小屏冲突 |

`webPreferences`：`contextIsolation: true` / `nodeIntegration: false` /
`backgroundThrottling: false`。前两项在新版本上仍是最佳实践，**没有迁移负担**。

## 3. 为什么本轮不做

1. **无法验证**。升级的验收条件是「E2E 通过 + Windows 打包产物可安装运行」
   （计划 SEC-03 的验收）。本会话既没有可用的 Electron 运行环境（未打包、
   无 Xvfb/显示），也没法产出安装包 —— 升了等于交付一个**未经验证**的运行时。
2. **风险面不对称**。留在 30 的风险是"已知的旧 Chromium"；盲升到 45 的风险是
   "未知的 MSE / CSP / IPC / builder 行为变化"。后者一旦踩中，
   影响的是**全部核心功能**（预览、录制、导出），比漏洞本身更严重。
3. **它不是孤立的版本号改动**。`electron-builder` 24 → 26、`vite` 5 → 7、
   `vitest` 1 → 3 需要同批处理，否则打包链路会断；这是一次依赖矩阵重构。

## 4. 建议的升级路径（在有发布环境时执行）

按此顺序，**每步单独可回滚**：

1. **先升打包链**（不动 Electron）：`electron-builder` 24 → 26，
   `vite` 5 → 7，`vitest` 1 → 3。跑 `npm ci` + `npm test` + `tsc` ×2 +
   `vite build`。这一步能暴露大部分工具链问题，且不影响运行时。
2. **再升 Electron 到 44.x**（`44.10.1`，计划 D-06 的底线）。重点回归：
   - MSE 预览（`mediaSourcePlayer.ts` —— Chromium 媒体栈变化最频繁的地方）
   - CSP 注入是否仍生效（`onHeadersReceived`）
   - `setAspectRatio` 在小屏上的行为（与 BUG-16 一起改）
   - `setLoginItemSettings`（开机自启）
3. **产出安装包并在干净 Windows 上安装**，跑一遍《执行手册》第 6 节的 E2E。
4. 稳定后再考虑 45.x（当前 latest）。

## 5. 已知会同时受益的项

- BUG-16（最小窗口 1360×800 + 锁比例）在升级 `setAspectRatio` 时一并处理。
- SEC-06（`src/shims/electron.ts` 运行时重命名 `node_modules/electron/package.json`）
  建议在升级前先去掉 —— 它会在 `npm install` 阶段造成干扰，且升级后更难排查。

## 6. 本轮实际交付

- 本文档（评估结论 + 可执行路径）。
- **未改动任何版本号**。`package.json` 与 `package-lock.json` 保持原状，
  避免交付一个无法验证的运行时。
