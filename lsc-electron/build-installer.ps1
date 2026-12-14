# LSC 直播切片系统 - PowerShell 安装包构建脚本
#
# 产出**自包含离线安装包**（Inno Setup 6 `.exe`）：内置 Python 运行时、全部
# Python 依赖（含 AI/OCR + DirectML）、FFmpeg/FFprobe、VC++ 运行库、uv 与
# 后端代码。在干净机器上无需预装 Python、安装阶段也**不联网**。
#
# 链路（每一步失败都硬停，绝不产出「装不上」的包）：
#   prep-bundle.ps1      → .bundle/（嵌入式 Python + 依赖 + FFmpeg + VC++ DLL）
#   verify-bundle.mjs    → 输入预检（缺件、cv2 混合体、onnx directml 发行版）
#   npm install          → 前端依赖
#   tsc --noEmit ×2      → renderer + Electron 主进程类型检查
#   vite build           → 前端产物
#   electron-builder --win dir → release/win-unpacked/（含全部 extraResources）
#   verify-artifact.mjs  → 产物验收（剥离 PATH 的真 import，缺件当场炸）
#   build-inno.ps1       → ISCC.exe 编译 → release\LSC 直播切片系统 Setup <ver>.exe
#
# Usage:
#   .\build-installer.ps1              # 完整自包含构建（推荐）
#   .\build-installer.ps1 -SkipPrep    # 复用已有 .bundle（仍做打包前预检）
#   .\build-installer.ps1 -NoPause     # 无人值守（CI / 自动化，结束时不等回车）

param(
    [switch]$SkipPrep,
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"

function Wait-BeforeExit {
    # CI / 自动化里 Read-Host 会一直阻塞（看起来像挂死）⇒ 显式 -NoPause 时直接返回。
    if ($NoPause) { return }
    Write-Host ""
    Read-Host "Press Enter to exit"
}

function Fail {
    param([string]$Message)
    Write-Host ""
    Write-Host "ERROR: $Message" -ForegroundColor Red
    Wait-BeforeExit
    exit 1
}

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "LSC Live Stream Clipper - Build Installer" -ForegroundColor Cyan
Write-Host "  installer: Inno Setup 6 (.exe, self-contained, offline)" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

Set-Location $PSScriptRoot

# [1/9] Node.js + 编译器预检
Write-Host "[1/9] Checking build prerequisites..." -ForegroundColor Yellow
try {
    $nodeVersion = node --version
    Write-Host "OK Node.js installed ($nodeVersion)" -ForegroundColor Green
} catch {
    Fail "Node.js not found, please install Node.js first"
}

# Inno Setup 6 的权威定位在 build-inno.ps1（含注册表探测）；这里只做一次廉价
# 预检，好在花十几分钟构建**之前**就发现编译器没装。找不到只警告不失败，
# 避免与 build-inno.ps1 的探测逻辑形成两份互相分叉的事实源。
$isccHint = $null
if ($env:ISCC_PATH -and (Test-Path -LiteralPath $env:ISCC_PATH)) {
    $isccHint = $env:ISCC_PATH
}
if (-not $isccHint) {
    $isccCommand = Get-Command iscc -ErrorAction SilentlyContinue
    if ($isccCommand -and $isccCommand.CommandType -eq 'Application') { $isccHint = $isccCommand.Source }
}
if (-not $isccHint) {
    foreach ($dir in @('C:\Program Files (x86)\Inno Setup 6', 'C:\Program Files\Inno Setup 6', 'D:\Inno Setup 6')) {
        $probe = Join-Path $dir 'ISCC.exe'
        if (Test-Path -LiteralPath $probe -PathType Leaf) {
            $isccHint = $probe
            break
        }
    }
}
if ($isccHint) {
    Write-Host "OK Inno Setup 6 detected ($isccHint)" -ForegroundColor Green
} else {
    Write-Host "WARNING: Inno Setup 6 (ISCC.exe) not detected — the final step will fail." -ForegroundColor Yellow
    Write-Host "  install it with: winget install --id JRSoftware.InnoSetup" -ForegroundColor Yellow
}

# [2/9] 准备自包含运行时资源
Write-Host ""
Write-Host "[2/9] Preparing bundled runtime resources (self-contained)..." -ForegroundColor Yellow
if ($SkipPrep) {
    Write-Host "SKIP prep-bundle (-SkipPrep): reuse existing .bundle" -ForegroundColor Yellow
} else {
    $PrepScript = Join-Path $PSScriptRoot "scripts\prep-bundle.ps1"
    if (-not (Test-Path $PrepScript)) {
        Fail "prep-bundle.ps1 not found at $PrepScript"
    }
    & powershell -ExecutionPolicy Bypass -File $PrepScript
    if ($LASTEXITCODE -ne 0) {
        Fail "prep-bundle.ps1 failed (exit code $LASTEXITCODE)"
    }
    Write-Host "OK Runtime resources ready" -ForegroundColor Green
}

# [3/9] 打包前预检（输入侧）
# electron-builder 对缺失的 extraResources 源目录只打一条警告就继续，会静默产出
# 「不含嵌入式 Python/依赖」的安装包 —— 那种包在用户机器上装不上。这里硬拦。
Write-Host ""
Write-Host "[3/9] Verifying bundled resources (fail-fast)..." -ForegroundColor Yellow
node scripts/verify-bundle.mjs
if ($LASTEXITCODE -ne 0) {
    Fail "bundle verification failed. Fix the bundle (or rerun prep-bundle) before packaging."
}

# [4/9] 前端依赖
Write-Host ""
Write-Host "[4/9] Installing dependencies..." -ForegroundColor Yellow
try {
    npm install
    Write-Host "OK Dependencies installed" -ForegroundColor Green
} catch {
    Fail "npm install failed"
}

# [5/9] 类型检查（renderer + Electron 主进程两条工程）
Write-Host ""
Write-Host "[5/9] Type-checking (renderer + Electron main)..." -ForegroundColor Yellow
npx tsc --noEmit
if ($LASTEXITCODE -ne 0) {
    Fail "renderer type check failed (npx tsc --noEmit)"
}
npx tsc --noEmit --project tsconfig.electron.json
if ($LASTEXITCODE -ne 0) {
    Fail "Electron main type check failed (npx tsc --noEmit --project tsconfig.electron.json)"
}
Write-Host "OK TypeScript clean" -ForegroundColor Green

# [6/9] 前端产物
Write-Host ""
Write-Host "[6/9] Building frontend resources..." -ForegroundColor Yellow
npx vite build
if ($LASTEXITCODE -ne 0) {
    Fail "vite build failed"
}
Write-Host "OK Frontend built" -ForegroundColor Green

# [7/9] Electron unpacked 产物（安装包的唯一载荷来源）
# 只打 dir：不再有 NSIS/AppX 目标，安装包由 Inno Setup 在第 9 步产出。
Write-Host ""
Write-Host "[7/9] Packaging unpacked app (electron-builder --win dir)..." -ForegroundColor Yellow
npx electron-builder --win dir
if ($LASTEXITCODE -ne 0) {
    Fail "electron-builder failed"
}
if (-not (Test-Path "release\win-unpacked")) {
    Fail "release\win-unpacked not produced by electron-builder"
}
Write-Host "OK Unpacked app ready" -ForegroundColor Green

# [8/9] 产物验收（输出侧）
# verify-bundle 只校验输入（.bundle）；extraResources 的 filter 写错或依赖目录
# 没被带上，只有 unpacked 产物里才能看见。这里拉一次裸环境 import，
# 缺件就在打包机上炸，而不是在用户机器上。
Write-Host ""
Write-Host "[8/9] Verifying packaged artifact (isolated PATH)..." -ForegroundColor Yellow
node scripts/verify-artifact.mjs
if ($LASTEXITCODE -ne 0) {
    Fail "packaged artifact verification failed. The installer would ship missing/broken runtime files."
}

# [9/9] Inno Setup 6 安装包
Write-Host ""
Write-Host "[9/9] Building installer (Inno Setup 6)..." -ForegroundColor Yellow
$InnoScript = Join-Path $PSScriptRoot "scripts\build-inno.ps1"
if (-not (Test-Path $InnoScript)) {
    Fail "build-inno.ps1 not found at $InnoScript"
}
& powershell -ExecutionPolicy Bypass -File $InnoScript
if ($LASTEXITCODE -ne 0) {
    Fail "build-inno.ps1 failed (exit code $LASTEXITCODE)"
}

# 结果汇总
Write-Host ""
Write-Host "========================================" -ForegroundColor Green
Write-Host "Build Successful!" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Green
Write-Host ""
Write-Host "Installer location: release\" -ForegroundColor Cyan

if (Test-Path "release\*.exe") {
    Get-ChildItem -Path "release\*.exe" | ForEach-Object {
        $sizeMB = [math]::Round($_.Length / 1MB, 2)
        Write-Host "  - $($_.Name) ($sizeMB MB)" -ForegroundColor White
    }
} else {
    Fail "No installer found in release\"
}

Wait-BeforeExit
