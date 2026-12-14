# LSC 直播切片系统 - Inno Setup 6 安装包构建脚本（自包含离线安装包）
#
# 这条链路只做一件事：把 electron-builder 的 unpacked 产物（release\win-unpacked）
# 用 Inno Setup 6 打成标准的离线 `.exe` 安装包。
#
# 为什么不用 NSIS / Microsoft Store（2026-12 决策）：
#   NSIS 侧要靠 build/installer.nsh 里的 customInstall 在**安装期**联网装依赖，
#   失败就 Abort 整个安装 —— 用户看到的是「安装阶段报错、装不上」。
#   Store（appx/MSIX）侧要维护 identity/签名/证书与商店政策，且包内必须剔除
#   uv / 依赖安装脚本，与自包含口径冲突。
#   统一改为 Inno Setup 6：载荷 = unpacked 目录（已含全部运行时），安装期不联网、
#   不提权、不做任何下载。
#
# 前置（缺一不可，脚本会硬失败而不是产出装不上的包）：
#   1. .bundle/ 已就绪           → npm run prep-bundle
#   2. release\win-unpacked 已产出 → electron-builder --win dir
#   3. 产物验收通过               → node scripts/verify-artifact.mjs
#   4. Inno Setup 6 已安装（ISCC.exe 可定位，见 Find-InnoCompiler）
#
# Usage:
#   cd lsc-electron
#   .\scripts\build-inno.ps1
#
#   # 编译器不在默认位置时显式指定：
#   $env:ISCC_PATH = "D:\Inno Setup 6\ISCC.exe"; .\scripts\build-inno.ps1
#
# 产物：release\LSC 直播切片系统 Setup <version>.exe

param()

$ErrorActionPreference = "Stop"

function Exit-WithError {
    param([string]$Message)
    Write-Host ""
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

# 在注册表 / PATH / 常见安装目录里定位 ISCC.exe。
# 顺序：显式环境变量 → PATH → 卸载项（Inno Setup 6 写入 InstallLocation）
#       → 常见目录（含本机实测的 D:\Inno Setup 6）。
function Find-InnoCompiler {
    $candidates = New-Object System.Collections.Generic.List[string]

    if ($env:ISCC_PATH) {
        $candidates.Add($env:ISCC_PATH)
    }

    $command = Get-Command iscc -ErrorAction SilentlyContinue
    if ($command -and $command.CommandType -eq 'Application' -and $command.Source) {
        $candidates.Add($command.Source)
    }

    $uninstallRoots = @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall',
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'
    )
    foreach ($root in $uninstallRoots) {
        if (-not (Test-Path -LiteralPath $root)) { continue }
        $entries = Get-ChildItem -LiteralPath $root -ErrorAction SilentlyContinue |
            Where-Object { $_.PSChildName -like '*Inno Setup*' }
        foreach ($entry in $entries) {
            $props = Get-ItemProperty -LiteralPath $entry.PSPath -ErrorAction SilentlyContinue
            if (-not $props) { continue }
            $installLocation = $props.InstallLocation
            if ($installLocation -and $installLocation.Trim()) {
                $candidates.Add((Join-Path $installLocation.Trim() 'ISCC.exe'))
            }
        }
    }

    $commonDirs = @(
        'C:\Program Files (x86)\Inno Setup 6',
        'C:\Program Files\Inno Setup 6',
        'D:\Inno Setup 6'
    )
    if ($env:LOCALAPPDATA) {
        $commonDirs += (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6')
    }
    foreach ($dir in $commonDirs) {
        $candidates.Add((Join-Path $dir 'ISCC.exe'))
    }

    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    return $null
}

$AppDir = Split-Path -Path $PSScriptRoot -Parent
Set-Location $AppDir

$IssFile = Join-Path $AppDir 'build\installer.iss'
$UnpackedDir = Join-Path $AppDir 'release\win-unpacked'

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "LSC Live Stream Clipper - Build Inno Setup Installer" -ForegroundColor Cyan
Write-Host "  mode: self-contained (offline, no admin rights)" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# [1/5] 版本号（唯一事实源：package.json）
Write-Host ""
Write-Host "[1/5] Reading version from package.json..." -ForegroundColor Yellow
$PackageJson = Join-Path $AppDir 'package.json'
if (-not (Test-Path -LiteralPath $PackageJson)) {
    Exit-WithError "package.json not found at $PackageJson"
}
$version = (Get-Content -LiteralPath $PackageJson -Raw -Encoding UTF8 | ConvertFrom-Json).version
if (-not $version) {
    Exit-WithError "package.json has no version field"
}
Write-Host "OK version = $version" -ForegroundColor Green

# [2/5] 产物目录必须存在（ISCC 的 [Files] 只有一个载荷来源）
Write-Host ""
Write-Host "[2/5] Checking unpacked app (release\win-unpacked)..." -ForegroundColor Yellow
if (-not (Test-Path -LiteralPath $UnpackedDir -PathType Container)) {
    Exit-WithError ("release\win-unpacked not found. Build it first:`n" +
        "  npm run verify-bundle`n" +
        "  npx electron-builder --win dir")
}
if (-not (Test-Path -LiteralPath $IssFile -PathType Leaf)) {
    Exit-WithError "build\installer.iss not found at $IssFile"
}
Write-Host "OK unpacked dir + installer.iss present" -ForegroundColor Green

# [3/5] 产物验收（fail-fast）：这一步必须在调用编译器之前。
# electron-builder 对缺失的 extraResources 源目录只打警告就继续；extraResources
# 的 filter 写错、python-packages 没带上、cv2 被两个 opencv 发行版覆盖成混合体
# —— 这些只有 unpacked 产物里才能看见。这里在剥离 PATH 的隔离环境里跑真 import，
# 缺件就在构建机上炸，而不是用户装完才发现用不了。
Write-Host ""
Write-Host "[3/5] Verifying packaged artifact (isolated PATH)..." -ForegroundColor Yellow
node scripts/verify-artifact.mjs
if ($LASTEXITCODE -ne 0) {
    Exit-WithError "artifact verification failed; refusing to build an installer from a broken payload"
}
Write-Host "OK artifact verified" -ForegroundColor Green

# [4/5] 定位 Inno Setup 6 编译器
Write-Host ""
Write-Host "[4/5] Locating Inno Setup 6 compiler (ISCC)..." -ForegroundColor Yellow
$IsccExe = Find-InnoCompiler
if (-not $IsccExe) {
    Write-Host ""
    Write-Host "Inno Setup 6 is NOT installed (ISCC.exe not found)." -ForegroundColor Red
    Write-Host "Install it, then rerun this script:" -ForegroundColor Yellow
    Write-Host "  winget install --id JRSoftware.InnoSetup --accept-source-agreements --accept-package-agreements" -ForegroundColor White
    Write-Host "  # or download from https://jrsoftware.org/isdl.php" -ForegroundColor White
    Write-Host "  # or point at an existing install:  `$env:ISCC_PATH = 'D:\Inno Setup 6\ISCC.exe'" -ForegroundColor White
    exit 1
}
Write-Host "OK compiler: $IsccExe" -ForegroundColor Green

# [5/5] 编译安装包
# /DMyAppVersion 覆盖 installer.iss 里的 #ifndef 默认值：版本号只在 package.json 里写一次。
Write-Host ""
Write-Host "[5/5] Compiling installer (ISCC)..." -ForegroundColor Yellow
& $IsccExe "/DMyAppVersion=$version" $IssFile
if ($LASTEXITCODE -ne 0) {
    Exit-WithError "ISCC failed (exit code $LASTEXITCODE); see compiler output above"
}

$InstallerPath = Join-Path (Join-Path $AppDir 'release') ("LSC 直播切片系统 Setup $version.exe")
if (-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) {
    Exit-WithError ("ISCC reported success but the installer is missing: $InstallerPath`n" +
        "Check OutputDir/OutputBaseFilename in build\installer.iss")
}
$installerInfo = Get-Item -LiteralPath $InstallerPath
$installerMB = [math]::Round($installerInfo.Length / 1MB, 1)
if ($installerInfo.Length -le (50MB)) {
    Exit-WithError ("installer is only $installerMB MB (expected > 50 MB).`n" +
        "A too-small setup means the self-contained payload did not get packaged:`n" +
        "  python\ + python-packages\ + ffmpeg\ should be inside release\win-unpacked\resources.")
}

Write-Host ""
Write-Host "========================================" -ForegroundColor Green
Write-Host "Installer built successfully" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Green
Write-Host "  $InstallerPath ($installerMB MB)" -ForegroundColor White
