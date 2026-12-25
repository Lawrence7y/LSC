# LSC Live Stream Clipper - Build the Microsoft Store (MSIX/AppX) package
#
# Native electron-builder AppX — NOT MSIX Packaging Tool conversion.
# Wrapping the NSIS "Setup.exe" with MSIX Packaging Tool is policy 10.2.5
# ("product is primarily an installer for another app") and will be rejected.
#
# Partner Center product: Live Stream Clipper (9NQWM5KPRWF1)
#
# Usage:
#   .\scripts\build-msix.ps1
#   .\scripts\build-msix.ps1 -SkipPrep
#   .\scripts\build-msix.ps1 -IdentityName "Lawrence7YY.LiveStreamClipper" -Publisher "CN=B2250643-15B9-4016-82B3-C97EAFA5DABD"

param(
    [switch]$SkipPrep,
    [string]$Certificate = "build\cert.pfx",
    [string]$Password = "lsc-store-test",
    [string]$IdentityName = "Lawrence7YY.LiveStreamClipper",
    [string]$Publisher = "CN=B2250643-15B9-4016-82B3-C97EAFA5DABD",
    [string]$PublisherDisplayName = "Lawrence7YY"
)

$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false

$ScriptDir = $PSScriptRoot
$AppDir = Resolve-Path (Join-Path $ScriptDir "..")

# ----- 0b. Windows 长路径提示（RISK-020，只读检查，不提权） -----
# 读取 HKLM 注册表不需要管理员权限；仅告警，不改变安装/打包行为。
$longPathsEnabled = 0
try {
    $fsProps = Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name 'LongPathsEnabled' -ErrorAction Stop
    if ($null -ne $fsProps.LongPathsEnabled) { $longPathsEnabled = [int]$fsProps.LongPathsEnabled }
} catch {
    $longPathsEnabled = 0
}
if ($longPathsEnabled -ne 1) {
    Write-Host "  WARNING: Windows LongPathsEnabled=0; 录制/导出目录超过 260 字符时 MSIX 沙箱内可能失败（可在系统策略中启用长路径，无需管理员运行本脚本）。" -ForegroundColor Yellow
}

# ----- 0a. PS 5.1 模块加载守卫（2026-12-14 实测） -----
# 本机 PSModulePath 若混入 PowerShell 7 的模块目录（Program Files\PowerShell\7\Modules），
# Windows PowerShell 5.1 的自动加载会失效，表现为：
#   ConvertTo-SecureString -> 「在模块 Microsoft.PowerShell.Security 中找到命令，但无法加载该模块」
#   New-SelfSignedCertificate -> 「找不到驱动器。名为 Cert 的驱动器不存在。」
# 后果是证书读不出来被当成损坏、重建证书又失败，构建在 [3/7] 就断。
# 这里把模块路径限定为 5.1 自带的两处原生目录。
$ps51Modules = @(
    (Join-Path $env:SystemRoot "system32\WindowsPowerShell\v1.0\Modules"),
    (Join-Path $env:ProgramFiles "WindowsPowerShell\Modules")
) | Where-Object { Test-Path $_ }
if ($ps51Modules.Count -gt 0) {
    $env:PSModulePath = ($ps51Modules -join ";")
}

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "LSC MSIX Build (Store, self-contained)" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  identityName: $IdentityName"
Write-Host "  publisher:    $Publisher"
Write-Host "  NEVER wrap NSIS Setup.exe with MSIX Packaging Tool." -ForegroundColor Yellow

# ----- 0. Regenerate high-quality tile logos (Store policy 10.1.1.11 "On Device Tiles") -----
# Rejected 1.0.1/1.0.2: incomplete tiles, ICO upscale, no HiDPI.
# 1.0.3 still used GDI+ (jagged 44px, no scale-400 / targetsize).
# This must run BEFORE electron-builder so build/appx/*.png are the crisp ones.
Write-Host "[1/7] Generate high-quality Store tile logos (policy 10.1.1.11)..." -ForegroundColor Cyan
& (Join-Path $ScriptDir "gen-appx-icons.ps1")
if (-not $?) {
    Write-Error "gen-appx-icons failed; MSIX tiles would be low-res"
    exit 1
}

# ----- 1. Bundle all dependencies -----
if (-not $SkipPrep) {
    Write-Host "[2/7] prep-bundle.ps1 -WithDeps (downloads ~1.5GB on first run)..." -ForegroundColor Cyan
    & (Join-Path $ScriptDir "prep-bundle.ps1") -WithDeps
    if (-not $?) {
        Write-Error "prep-bundle failed"
        exit 1
    }
} else {
    Write-Host "[2/7] Skip prep-bundle (-SkipPrep)" -ForegroundColor Cyan
}

$packagesDir = Join-Path $AppDir ".bundle\python\python-packages"
$ffmpegExe = Join-Path $AppDir ".bundle\ffmpeg\ffmpeg.exe"
if (-not (Test-Path (Join-Path $packagesDir "numpy"))) {
    Write-Error "Bundled python-packages missing numpy. Run without -SkipPrep, or: .\scripts\prep-bundle.ps1 -WithDeps"
    exit 1
}
if (-not (Test-Path $ffmpegExe)) {
    Write-Error "Bundled ffmpeg.exe missing. Run without -SkipPrep, or: .\scripts\prep-bundle.ps1 -WithDeps"
    exit 1
}

# ----- 2. Code-signing certificate (Subject must match Publisher) -----
Write-Host "[3/7] Ensure code-signing certificate matches Publisher..." -ForegroundColor Cyan
$CertFull = Join-Path $AppDir $Certificate
$needNewCert = $true
if (Test-Path $CertFull) {
    try {
        $secure = ConvertTo-SecureString $Password -AsPlainText -Force
        $existing = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $CertFull, $secure, 'Exportable'
        if ($existing.Subject -eq $Publisher) {
            $needNewCert = $false
            Write-Host "  Using certificate: $CertFull ($($existing.Subject))" -ForegroundColor Gray
        } else {
            Write-Host "  Certificate subject '$($existing.Subject)' != Publisher '$Publisher'; regenerating." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "  Existing certificate unreadable; regenerating. $_" -ForegroundColor Yellow
    }
}
if ($needNewCert) {
    & (Join-Path $ScriptDir "create-test-cert.ps1") -Password $Password -Subject $Publisher -Force
    if (-not $?) {
        Write-Error "create-test-cert failed"
        exit 1
    }
}

# ----- 2b. 隔离 esbuild 临时目录（2026-12-14 实测） -----
# vite build 末期 esbuild 清理 %TEMP% 下的临时目录会报
#   error during build: remove C:\Users\<user>\AppData\Local\Temp\esbuild-xxxx: Access is denied.
# （安全软件持有句柄 / 权限回收）。把 TEMP/TMP 指到包内可写目录即可。
$isolatedTemp = Join-Path $AppDir ".tmp"
if (-not (Test-Path $isolatedTemp)) {
    New-Item -ItemType Directory -Path $isolatedTemp -Force | Out-Null
}
$env:TEMP = $isolatedTemp
$env:TMP = $isolatedTemp

# ----- 3. TypeScript check + renderer build -----
# Store 构建：LSC_STORE_BUILD=1 让 Vite 在构建期物理裁剪应用内更新代码并注入
# __LSC_STORE_BUILD__=true；finally 恢复原环境变量，避免污染调用者壳层。
Write-Host "[4/7] tsc --noEmit + vite build..." -ForegroundColor Cyan
$prevStoreBuild = $env:LSC_STORE_BUILD
$env:LSC_STORE_BUILD = "1"
Push-Location $AppDir
try {
    npx tsc --noEmit
    if ($LASTEXITCODE -ne 0) { throw "tsc failed" }
    npx vite build
    if ($LASTEXITCODE -ne 0) { throw "vite build failed" }
} finally {
    Pop-Location
    if ($null -eq $prevStoreBuild) {
        Remove-Item Env:\LSC_STORE_BUILD -ErrorAction SilentlyContinue
    } else {
        $env:LSC_STORE_BUILD = $prevStoreBuild
    }
}

# ----- 4. electron-builder AppX (native container, not a converted installer) -----
Write-Host "[5/7] electron-builder --win appx (native Store package)..." -ForegroundColor Cyan
Push-Location $AppDir
try {
    $pkgPath = Join-Path $AppDir "package.json"
    $pkg = [System.IO.File]::ReadAllText($pkgPath, $Utf8NoBom) | ConvertFrom-Json
    $build = $pkg.build | ConvertTo-Json -Depth 30 | ConvertFrom-Json

    function Set-Prop($obj, [string]$name, $value) {
        if ($obj.PSObject.Properties.Name -contains $name) {
            $obj.$name = $value
        } else {
            $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value -Force
        }
    }

    Set-Prop $build.win "certificateFile" $Certificate
    Set-Prop $build.win "certificatePassword" $Password
    Set-Prop $build.win "sign" "scripts\sign-no-timestamp.js"
    # Only AppX — do not also emit the NSIS Setup.exe that caused 10.2.5.
    Set-Prop $build.win "target" @("appx")

    Set-Prop $build.appx "identityName" $IdentityName
    Set-Prop $build.appx "publisher" $Publisher
    Set-Prop $build.appx "publisherDisplayName" $PublisherDisplayName
    Set-Prop $build.appx "displayName" "Live Stream Clipper"
    Set-Prop $build.appx "applicationId" "LiveStreamClipper"

    # Store package must not ship a second installer / package manager.
    $filtered = @($build.extraResources | Where-Object {
        $_.to -ne "uv" -and $_.to -ne "install-runtime-dependencies.ps1"
    })
    # RISK-012：Store 包必须保留 5 文件模型白名单（extraResources 里独立的
    # lsc/analyzer/models 条目）；裁剪 uv/安装器时不得误删它。
    $modelsResources = @($filtered | Where-Object { $_.to -eq "lsc/analyzer/models" })
    if ($modelsResources.Count -eq 0) {
        throw "package.json extraResources missing lsc/analyzer/models whitelist entry (RISK-012)"
    }
    # python-backend 里的 dependency_manager.py 是运行时依赖安装器（政策 10.2.5），
    # 自包含 Store 包不应携带它；同时剔除 __pycache__ / *.pyc。
    foreach ($res in $filtered) {
        if ($res.to -eq "python-backend") {
            $res | Add-Member -NotePropertyName filter -NotePropertyValue @(
                "**/*",
                "!dependency_manager.py",
                "!**/__pycache__/**",
                "!**/*.pyc"
            ) -Force
        }
    }
    $build.extraResources = $filtered

    $configOverride = Join-Path $AppDir "build\msix.config.json"
    $json = $build | ConvertTo-Json -Depth 30
    [System.IO.File]::WriteAllText($configOverride, $json, $Utf8NoBom)

    $env:LSC_CERT_FILE = $CertFull
    $env:LSC_CERT_PASSWORD = $Password

    npx electron-builder --win appx -c $configOverride
    if ($LASTEXITCODE -ne 0) { throw "electron-builder appx/msix failed" }
} finally {
    Pop-Location
}

# ----- 5. Reject converted-installer packages (the 10.2.5 failure mode) -----
Write-Host "[6/7] Verify AppxManifest is a native app, not a Setup wrapper..." -ForegroundColor Cyan
$pkgFile = Get-ChildItem -Path (Join-Path $AppDir "release") -Include "*.appx","*.msix" -File -Recurse -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -notmatch 'blockmap' } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
if (-not $pkgFile) {
    Write-Error "No .appx/.msix found in release\"
    exit 1
}

$inspectRoot = Join-Path $env:TEMP "lsc-msix-verify"
if (Test-Path $inspectRoot) { Remove-Item $inspectRoot -Recurse -Force }
New-Item -ItemType Directory -Path $inspectRoot | Out-Null

# 政策 10.2.5：Store 包内不得残留程序内下载/安装执行代码（构建期物理裁剪后应完全不存在）
$storeForbiddenMarkers = @(
    'support:start-update-download',
    'support:install-downloaded-update',
    '/LAUNCHAFTERUPDATE',
    'objects.githubusercontent.com',
    'release-assets.githubusercontent.com',
    'STANDALONE_UPDATER_ACTIVE'
)
$storeLeaks = @()

Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::OpenRead($pkgFile.FullName)
try {
    $manifestEntry = $zip.Entries | Where-Object { $_.FullName -eq "AppxManifest.xml" } | Select-Object -First 1
    if (-not $manifestEntry) {
        Write-Error "AppxManifest.xml missing inside $($pkgFile.Name)"
        exit 1
    }
    $reader = New-Object System.IO.StreamReader($manifestEntry.Open())
    try { $manifest = $reader.ReadToEnd() } finally { $reader.Close() }
    $exeEntries = @($zip.Entries | Where-Object { $_.FullName -match '\.exe$' } | ForEach-Object { $_.FullName })
    $installerEntries = @($zip.Entries | Where-Object {
        $_.FullName -match '(?i)dependency_manager\.(py|pyc)$' -or
        $_.FullName -match '(?i)(^|/)uv\.exe$' -or
        $_.FullName -match '(?i)install-runtime-dependencies\.ps1$'
    } | ForEach-Object { $_.FullName })
    # RISK-012：Store 包同样只允许 5 个运行时模型文件，且总量 <= 20 MiB。
    # electron-builder AppX 容器把 extraResources 放在 app/resources/ 之下。
    $requiredModelEntries = @(
        'app/resources/lsc/analyzer/models/valorant_phase_v1.onnx',
        'app/resources/lsc/analyzer/models/valorant_phase_v1.json',
        'app/resources/lsc/analyzer/models/valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_phase_v1.onnx',
        'app/resources/lsc/analyzer/models/valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_phase_v1.json',
        'app/resources/lsc/analyzer/models/valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_marker_v1.onnx'
    )
    $modelEntries = @($zip.Entries | Where-Object {
        $normalized = $_.FullName -replace '\\', '/'
        $normalized -like 'app/resources/lsc/analyzer/models/*' -and -not $normalized.EndsWith('/')
    })
    $modelEntryNames = @($modelEntries | ForEach-Object { $_.FullName -replace '\\', '/' })
    $missingModelEntries = @($requiredModelEntries | Where-Object { $_ -notin $modelEntryNames })
    $unexpectedModelEntries = @($modelEntryNames | Where-Object { $_ -notin $requiredModelEntries })
    $modelsTotalBytes = 0
    foreach ($entry in $modelEntries) { $modelsTotalBytes += [int64]$entry.Length }
    # 扫描 .appx 内的可执行产物（编译后的 js 与 app.asar）是否残留独立版更新代码
    foreach ($entry in $zip.Entries) {
        $normalizedEntry = $entry.FullName -replace '\\', '/'
        if ($normalizedEntry -notmatch '\.(js|asar)$') { continue }
        if ($entry.Length -le 0 -or $entry.Length -gt 512MB) { continue }
        $entryReader = New-Object System.IO.StreamReader($entry.Open())
        try { $entryText = $entryReader.ReadToEnd() } finally { $entryReader.Close() }
        foreach ($marker in $storeForbiddenMarkers) {
            if ($entryText.Contains($marker)) {
                $storeLeaks += "$normalizedEntry contains $marker"
            }
        }
    }
} finally {
    $zip.Dispose()
}

$failures = @()
if ($manifest -match "MSIX Packaging Tool") {
    $failures += "Manifest was produced by MSIX Packaging Tool (converted installer)."
}
if ($manifest -match "(?i)Setup\.exe|LSCSETUP|Application Id=`"LSCSETUP") {
    $failures += "Entry point is still an installer (Setup.exe / LSCSETUPOne)."
}
if ($manifest -notmatch [regex]::Escape($IdentityName)) {
    $failures += "Identity Name is not $IdentityName"
}
if ($manifest -notmatch [regex]::Escape($Publisher)) {
    $failures += "Identity Publisher is not $Publisher"
}

$setupExes = @($exeEntries | Where-Object {
    $_ -match '(?i)(^|/)[^/]*Setup[^/]*\.exe$' -and $_ -notmatch '(?i)setuptools'
})
if ($setupExes) {
    $failures += ("Package still contains installer EXE: " + ($setupExes -join ", "))
}

# dependency_manager.py / uv / install-runtime-dependencies.ps1 are runtime
# dependency installers that violate policy 10.2.5.
if ($installerEntries) {
    $failures += ("Package still contains runtime dependency installer: " + ($installerEntries -join ", "))
}
if ($missingModelEntries.Count -gt 0) {
    $failures += ("Store package missing runtime model files: " + ($missingModelEntries -join ", "))
}
if ($unexpectedModelEntries.Count -gt 0) {
    $failures += ("Store package contains non-whitelisted model files: " + ($unexpectedModelEntries -join ", "))
}
if ($modelsTotalBytes -gt 20MB) {
    $failures += ("Store package lsc/analyzer/models exceeds 20 MiB budget: $modelsTotalBytes bytes")
}

if ($failures.Count -gt 0) {
    Write-Host $manifest
    Write-Error ("Store package failed 10.2.5 sanity check:`n  - " + ($failures -join "`n  - "))
    exit 1
}

# 硬断言：Store 构建产物（编译后的 main/preload 与 .appx 内条目）物理不含应用内更新代码
$storeArtifacts = @(
    (Join-Path $AppDir "dist-electron\main\main.js"),
    (Join-Path $AppDir "dist-electron\preload\preload.js")
)
foreach ($artifact in $storeArtifacts) {
    if (-not (Test-Path $artifact)) {
        $failures += "Store build artifact missing: $artifact"
        continue
    }
    $artifactText = [System.IO.File]::ReadAllText($artifact)
    foreach ($marker in $storeForbiddenMarkers) {
        if ($artifactText.Contains($marker)) {
            $failures += ("Store build artifact " + (Split-Path $artifact -Leaf) + " still contains in-app update code: " + $marker)
        }
    }
}
if ($storeLeaks.Count -gt 0) {
    $failures += ("Store package still contains in-app update code: " + ($storeLeaks -join "; "))
}
if ($failures.Count -gt 0) {
    Write-Error ("Store build failed 10.2.5 in-app update strip check:`n  - " + ($failures -join "`n  - "))
    exit 1
}

Write-Host "  AppxManifest OK (native Electron app, Store identity)." -ForegroundColor Green

# ----- 6. Result -----
Write-Host "[7/7] Build complete" -ForegroundColor Cyan
$sizeMB = [math]::Round($pkgFile.Length / 1MB, 1)
Write-Host ""
Write-Host "Package: $($pkgFile.FullName) ($sizeMB MB)" -ForegroundColor Green
Write-Host ""
Write-Host "Upload THIS file to Partner Center. Do not run MSIX Packaging Tool on it." -ForegroundColor Yellow
Write-Host "Local install (admin PowerShell, after trusting build\cert.cer):" -ForegroundColor Yellow
Write-Host "  Add-AppxPackage -Path `"$($pkgFile.FullName)`"" -ForegroundColor Yellow
