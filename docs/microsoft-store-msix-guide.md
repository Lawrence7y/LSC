# Microsoft Store 上架指南（修复 10.2.5）

> 本指南解决认证报告中的 **10.2.5 Security - Installing and Updating Store Apps**：
> *"The product is primarily an installer for another app. Products distributed through the Store may only be installed through the Store."*

## 当前状态（2026-12-26，v1.7.1）

| 项 | 值 |
| :--- | :--- |
| 商店在架版本 | `1.7.0.0`（Submission 8，`12/25/2026`） |
| 待提交新版本 | `1.7.1.0`（Submission 9：`v1.7.1` 应用内更新裁剪与持续分析收尾修复，`12/26/2026`） |
| 包文件名 | `lsc-electron/release/LiveStreamClipper-1.7.1.appx` |
| 构建入口 | `cd lsc-electron && .\scripts\build-msix.ps1 -SkipPrep`（须先注入 `LSC_SUPPORT_API_URL` / `LSC_SUPPORT_DOWNLOAD_HOSTS`） |

> **双渠道发版要求（硬约束）**：每次程序版本更新后，**必须同时维护 GitHub Release（仅独立离线安装包）与 Microsoft Store（仅商店版），两个渠道保持相同的发版节奏/更新速度**，缺一不可；微软应用商店版（`.appx`）**不再上传到 GitHub Release**，仅在 Microsoft Store 渠道分发与更新：
> 1. GitHub Release：推送 `v<version>` tag（或手动 `gh release`）上传 `LSC.Setup.<version>.exe`（不上传 `.appx`/`.msix`）；官网 `website/index.html` 主推 Microsoft Store 跳转入口（`9NQWM5KPRWF1`）并同时保留独立离线安装包入口。
> 2. Microsoft Store：构建并校验 `LiveStreamClipper-<version>.appx` 后上传至 Partner Center（`9NQWM5KPRWF1`），同步更新 `en-US` 与 `zh-CN` 两个商店列表的 `Release notes`（写明更新建议与更新内容），并提交认证。
> 3. **构建期公开配置**：运行 `build-msix.ps1` 前必须设置与独立安装包一致的 `LSC_SUPPORT_API_URL` / `LSC_SUPPORT_DOWNLOAD_HOSTS`（脚本内 `npx vite build` 会重写 `dist-electron/main/main.js`，不设置会清空注入值）。
> 4. **构建顺序**：`electron-builder --win appx` 会用 Store 过滤配置覆盖 `release/win-unpacked`，请先完成 Inno Setup `.exe` 打包，再运行 `build-msix.ps1`。

2026-12 这版商店包与 Inno Setup `.exe` **同源于一份 `release\win-unpacked` 自包含载荷**，
只是构建时额外裁剪掉 `uv` / `install-runtime-dependencies.ps1` / `dependency_manager.py`（政策 10.2.5）。
`build.win.target` 仍为 `["dir"]`：商店包只能由 `build-msix.ps1` 显式构建，默认与 CI 发布路径仍是 Inno Setup。

### 应用内更新代码的构建期物理裁剪（政策 10.2.5）

商店包内不得包含下载/安装另一份程序的执行代码，因此 `build-msix.ps1` 在 `vite build` 前设置 `LSC_STORE_BUILD=1`（`finally` 中恢复原环境变量）：

- `vite.config.ts` 将 `__LSC_STORE_BUILD__` 烘培为 `true`，并把 `electron/standaloneUpdater.ts` 物理替换为 `electron/standaloneUpdater.storeStub.ts`（`IN_APP_UPDATE_SUPPORTED=false`，`createStandaloneUpdater()` 返回 `null`，不含任何网络/子进程/文件系统下载安装代码）；
- `supportIpc.ts` 不注册 4 个应用内更新 IPC（`support:start-update-download` / `support:cancel-update-download` / `support:install-downloaded-update` / `support:get-update-download-state`），`preload.ts` 仅暴露核心 6 方法；
- 脚本硬断言编译产物（`dist-electron\main\main.js`、`dist-electron\preload\preload.js`）与 `.appx` 内 `.js`/`.asar` 条目**不含** `support:start-update-download` / `support:install-downloaded-update` / `/LAUNCHAFTERUPDATE` / GitHub CDN 域名，命中任一即 `Write-Error` 并 `exit 1`。

独立版（非 Store 构建）则保留完整应用内下载校验更新（进度条、受控重定向白名单、PE 魔数与 SHA-256 强制校验、忙碌防中断、静默安装重启 `/LAUNCHAFTERUPDATE`）与可信官网下载页 `https://lsc.lawrence7y.top/#download` 兜底；两个渠道保持相同的发版节奏。

## 构建环境常见坑（2026-12-14 实测）

| 现象 | 根因 | 已固化处理 |
| :--- | :--- | :--- |
| `ConvertTo-SecureString` 报「在模块中找到命令但无法加载该模块」；`New-SelfSignedCertificate` 报「名为 Cert 的驱动器不存在」 | 本机 `PSModulePath` 混入了 PowerShell 7 模块目录，Windows PowerShell 5.1 自动加载失效 | 脚本开头把 `PSModulePath` 限定为 PS 5.1 原生两目录 |
| `vite build` 报 `remove ...\Temp\esbuild-xxx: Access is denied.` | esbuild 清理默认 `%TEMP%` 临时目录被拒（安全软件持有句柄/权限回收） | 脚本把 `TEMP/TMP` 指向包内 `.tmp` |
| `Add-Member : 无法将参数绑定到参数“InputObject”，因为该参数是空值` | `package.json` 里 `build.appx` 块被删，`Set-Prop $build.appx` 对 null 操作 | `build.appx` 已重新声明（身份 + artifactName + tiles） |

> 证书 `build\cert.pfx` 仅用于本机侧载自测；商店入库时会用微软自己的证书重新签名并补时间戳，
> 所以「时间戳服务器不可达」不影响提交（`sign-no-timestamp.js` 就是为此存在）。

## 禁止用 MSIX Packaging Tool 包装 NSIS Setup.exe

2026-08-17 被拒的包 `Lawrence7YY.LiveStreamClipper_1.0.0.0_x64__9nqdfk2wdejvt.msix`
是 **MSIX Packaging Tool 把 NSIS 安装器包进去** 的结果，不是可运行的应用：

| 字段 | 被拒包里的实际值 |
| :--- | :--- |
| 工具注释 | `Package created by MSIX Packaging Tool version: 1.2024.405.0` |
| 入口 Executable | `VFS\LSC 直播切片系统 Setup 1.0.0.exe` |
| Application Id | `LSCSETUPOne` |
| 开始菜单显示名 | `LSC 直播切片系统 Setup 1.0.0` |
| 模板 `<Installer>` | `lsc-electron\release\LSC 直播切片系统 Setup 1.0.0.zip` |

审核员从商店启动应用，看到的就是安装向导 → 直接判 10.2.5。

**正确提交物**：`electron-builder --win appx` 打出的原生 `.appx`（入口是 Electron 主程序，不是 Setup.exe）。
把 `.appx` **直接上传 Partner Center**。不要再对该文件、对 NSIS Setup.exe、对 Setup.zip 运行 MSIX Packaging Tool。

## 修复方案

1. **改 Store 打包**：产品通过 Store 的 AppX/MSIX 容器机制安装（`electron-builder --win appx`，
   .appx 与 .msix 同源容器格式，Partner Center 均接受）
2. **依赖全内置**：Python 依赖（含 AI 推理）与 FFmpeg 打包进应用内（`prep-bundle.ps1 -WithDeps`），
   运行时直接使用包内资源，**零联网安装**；联网下载路径仅保留给开发模式/旧版安装包兜底
3. **身份必须与商店一致**（产品 **9NQWM5KPRWF1** / Live Stream Clipper）：
   - identityName：`Lawrence7YY.LiveStreamClipper`
   - publisher：`CN=B2250643-15B9-4016-82B3-C97EAFA5DABD`
   - publisherDisplayName：`Lawrence7YY`
   - 每次重新提交必须升高版本号（已用过 `1.0.0.0`，本次起用 `1.0.1.0`）

## 一键构建

```powershell
cd lsc-electron
.\scripts\build-msix.ps1
```

脚本流程：`prep-bundle.ps1 -WithDeps`（下载内置 ~1.5GB 依赖，仅首次）→ 生成与商店 Publisher 一致的测试证书
→ `LSC_STORE_BUILD=1` + `tsc --noEmit` → `vite build`（`standaloneUpdater.ts` 物理替换为 `standaloneUpdater.storeStub.ts`）→ `electron-builder --win appx` → 校验 AppxManifest 不是 Setup 包装，并硬断言产物不含应用内更新代码。
产物：`release\LiveStreamClipper-<version>.appx`。

身份已写进 `package.json` / `build-msix.ps1` 默认值。若 Partner Center 产品标识变更：

```powershell
.\scripts\build-msix.ps1 -IdentityName "{商店 identityName}" -Publisher "{商店 CN=...}"
```

## 本地安装验证（可选）

```powershell
# 管理员 PowerShell：信任测试证书（自签名）
Import-Certificate -FilePath "lsc-electron\build\cert.cer" -CertStoreLocation Cert:\LocalMachine\Root

# 安装包
Add-AppxPackage -Path "lsc-electron\release\Live Stream Clipper-<version>.appx"

# 启动后验证：首次启动不联网、不出现"下载依赖"界面，直接进入主界面
# 卸载：Get-AppxPackage *LiveStreamClipper* | Remove-AppxPackage
```

## Partner Center 提交步骤

1. **创建产品**：Partner Center → 应用和游戏 → 创建新应用 → 保留名称 **Live Stream Clipper**
2. **获取 Product identity**：产品页 → 产品管理 → 产品标识（Product identity），记下：
   - **Package family name**（如 `LiveStreamClipper.LSC_xxxxxxxxxxxxx`）
   - **Publisher ID**（如 `CN=...` 对应的发布者 ID，形如 `9xxxxxxxxxxx` 或自定义值）
   - 页面会给出 **identityName**（形如 `{PublisherId}.LiveStreamClipper`）
3. **用商店标识重新打包**（当前产品已填好默认值，一般直接 `.\scripts\build-msix.ps1` 即可）：
   ```powershell
   .\scripts\build-msix.ps1 -IdentityName "Lawrence7YY.LiveStreamClipper" -Publisher "CN=B2250643-15B9-4016-82B3-C97EAFA5DABD"
   ```
   > 注意：商店最终会用自己的证书重新签名包，本地证书仅用于构建/自测；
   > identityName/publisher 必须与 Partner Center 一致，否则提交被拒。
4. **准备提交**：Partner Center → 你的产品 → 提交 → 应用包，上传 `release\LiveStreamClipper-*.appx`
   （不要上传 NSIS Setup.exe，也不要上传 MSIX Packaging Tool 转出来的 .msix）
   （如 Partner Center 要求 `.appxupload`：可用 `MakeAppx.exe pack` 生成或改用商店工具链）
   - 商店列表（**10.7 本地化**）：en-US 使用 `docs/microsoft-store-listing-en.md` 文案，
     zh-CN 保留中文；截图建议英文界面
5. **提交后**：等待认证（通常 1-3 天）。10.2.5 与 10.7 均应在本次提交中通过。

## 技术说明

### 内置依赖如何工作

```
打包机（prep-bundle.ps1 -WithDeps）
  uv pip install --target .bundle/python/python-packages   ← 全部 Python 依赖（torch CPU 等）
  onnxruntime-directml 替换 CPU onnxruntime                ← Windows GPU 加速
  FFmpeg 下载解压 → .bundle/ffmpeg                         ← ffmpeg.exe/ffprobe.exe + DLL
  VC++ 运行库 DLL → .bundle/python/（python.exe 旁边）      ← torch/onnxruntime C 扩展依赖

打包（electron-builder）
  .bundle/python/python-packages → resources/python-packages
  .bundle/ffmpeg                 → resources/ffmpeg
  python312._pth 追加 "python-packages" 行 → 嵌入版 Python 启动即发现内置依赖

运行时（零联网）
  dependency_manager.py：检测到 resources/python-packages 含 numpy → 直接使用，
    跳过 pip 安装；FFmpeg 经 LSC_BUNDLED_FFMPEG_DIR 直接使用包内目录
  electron/main.ts：getRuntimePackagesDir() 优先返回包内目录，依赖就绪校验直接通过
```

### 关键设计决策

| 决策 | 原因 |
| :--- | :--- |
| 依赖打进 `resources/`，运行时不复制到 userData | MSIX 安装目录只读；直接运行包内目录免去首次复制 1.5GB |
| 嵌入式 Python 的 `._pth` 加 `python-packages` 行 | 嵌入版忽略 PYTHONPATH，`_pth` 相对路径是唯一可靠的 sys.path 注入方式 |
| VC++ DLL 内置到 python.exe 旁边 | MSIX 应用（medium IL）无法提权安装 vc_redist；DLL 放 exe 目录即可被 C 扩展加载 |
| onnxruntime-directml 在打包机预装并探测 | Store 版离线；DML 是 Windows 10 1809+ 系统组件，无需额外安装 |
| 移除 PySide6 | 运行链路（python-backend + lsc.core）已无 Qt 导入，省 ~150MB |

### 签名方案

- `build-msix.ps1` 使用自定义签名脚本 `scripts/sign-no-timestamp.js`：
  1. **跳过时间戳服务器**：RFC3161 时间戳服务器（digicert 等）在本机网络不可达，
     不带时间戳的签名在证书有效期内有效；商店提交后微软重新签名并补时间戳
  2. **优先系统 Windows SDK 的 signtool**：electron-builder 缓存版 signtool
     （winCodeSign）在部分 Windows 11 版本上签名 .appx/.msix 报
     "SignTool Error: A required function is not present"（exe 签名正常，
     仅容器签名失败），Windows SDK 自带 signtool 无此问题
- 本地验证证书：`scripts/create-test-cert.ps1`（自签名 3 年，输出 build/cert.pfx + cert.cer）

### 包体积

- 内置依赖后 MSIX 约 **1.5–2GB**（torch/faster-whisper/rapidocr/opencv 为大头）。
  微软商店 .appxupload 上限 25GB、单包 10GB 级，远低于限制（以官方文档为准：
  [MSIX 应用包要求](https://learn.microsoft.com/zh-cn/windows/apps/publish/publish-your-app/msix/app-package-requirements)）。

### 已知边界

- **旧版 NSIS 用户不受影响**：NSIS 版仍走运行时下载（`build-installer.ps1` 不变），
  两套安装机制互不干扰；后续如需统一，可让 NSIS 版也用 `-WithDeps` 内置。
- **development 模式**：prep-bundle 不带 `-WithDeps` 时，依赖仍按原有联网方式
  下载到 `%APPDATA%\lsc-electron\runtime`，行为不变。
- **升级策略**：商店版（`.appx`）仅在 Microsoft Store 渠道分发与更新（不再上传到 GitHub Release），Store 自动更新；官网主推 Microsoft Store 跳转入口，每次发版均通过 Partner Center 同步提交，与独立版保持相同的发版节奏。独立版通过应用内下载校验更新或官网下载页手动升级。
