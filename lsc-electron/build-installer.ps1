# LSC 直播切片系统 - PowerShell 安装包构建脚本
#
# 默认产出**自包含**安装包（内置 Python / uv / 依赖包 / FFmpeg），在干净机器上
# 无需预装 Python、无需联网即可安装。薄包（安装阶段联网下载依赖）需显式 -Thin，
# 那条路依赖 PyPI/GitHub 可达，用户侧极易失败，仅用于自有机器/内测。
#
# Usage:
#   .\build-installer.ps1            # 自包含（默认，推荐）
#   .\build-installer.ps1 -Thin     # 薄包（安装阶段联网下载依赖，易失败）
#   .\build-installer.ps1 -SkipPrep # 复用已有 .bundle（仍会做打包前预检）

param(
    [switch]$Thin,
    [switch]$SkipPrep
)

$ErrorActionPreference = "Stop"

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "LSC Live Stream Clipper - Build Installer" -ForegroundColor Cyan
Write-Host "  mode: $(if ($Thin) { 'thin (runtime download)' } else { 'self-contained (offline)' })" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

Set-Location $PSScriptRoot

# [1/7] Check Node.js environment
Write-Host "[1/7] Checking Node.js environment..." -ForegroundColor Yellow
try {
    $nodeVersion = node --version
    Write-Host "OK Node.js installed ($nodeVersion)" -ForegroundColor Green
} catch {
    Write-Host "ERROR: Node.js not found, please install Node.js first" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

# [2/7] Prepare bundled runtime resources
# 默认自包含：prep-bundle.ps1 会把全部 Python 依赖与 FFmpeg 打进安装包。
Write-Host ""
Write-Host "[2/7] Preparing bundled runtime resources..." -ForegroundColor Yellow
if ($SkipPrep) {
    Write-Host "SKIP prep-bundle (-SkipPrep): reuse existing .bundle" -ForegroundColor Yellow
} else {
    $PrepScript = Join-Path $PSScriptRoot "scripts\prep-bundle.ps1"
    if (-not (Test-Path $PrepScript)) {
        Write-Host "ERROR: prep-bundle.ps1 not found at $PrepScript" -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
    $prepArgs = @()
    if ($Thin) { $prepArgs += "-Thin" }
    & powershell -ExecutionPolicy Bypass -File $PrepScript @prepArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: prep-bundle.ps1 failed (exit code $LASTEXITCODE)" -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
    Write-Host "OK Runtime resources ready" -ForegroundColor Green
}

# [3/7] Verify bundle BEFORE packaging
# electron-builder 对缺失的 extraResources 源目录只打一条警告就继续，会静默产出
# 「不含嵌入式 Python/依赖」的安装包 —— 那种包在用户机器上装不上。这里硬拦。
Write-Host ""
Write-Host "[3/7] Verifying bundled resources (fail-fast)..." -ForegroundColor Yellow
$verifyArgs = @("scripts/verify-bundle.mjs")
if ($Thin) { $verifyArgs += "--thin" }
node @verifyArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: bundle verification failed. Fix the bundle (or rerun prep-bundle) before packaging." -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

# [4/7] Install dependencies
Write-Host ""
Write-Host "[4/7] Installing dependencies..." -ForegroundColor Yellow
try {
    npm install
    Write-Host "OK Dependencies installed" -ForegroundColor Green
} catch {
    Write-Host "ERROR: npm install failed" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

# [5/7] Compile TypeScript
Write-Host ""
Write-Host "[5/7] Compiling TypeScript..." -ForegroundColor Yellow
try {
    npx tsc --noEmit
    Write-Host "OK TypeScript compiled" -ForegroundColor Green
} catch {
    Write-Host "WARNING: TypeScript has warnings, continuing build..." -ForegroundColor Yellow
}

# [6/7] Build frontend resources
Write-Host ""
Write-Host "[6/7] Building frontend resources..." -ForegroundColor Yellow
try {
    npx vite build
    Write-Host "OK Frontend built" -ForegroundColor Green
} catch {
    Write-Host "ERROR: Vite build failed" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

# [7/7] Build Electron installer
Write-Host ""
Write-Host "[7/7] Building Electron installer..." -ForegroundColor Yellow
try {
    npx electron-builder
    Write-Host "OK Installer built" -ForegroundColor Green
} catch {
    Write-Host "ERROR: electron-builder failed" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

# Show results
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
    Write-Host "  No installer found" -ForegroundColor Red
}

Write-Host ""
Read-Host "Press Enter to exit"
