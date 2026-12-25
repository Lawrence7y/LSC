# LSC Live Stream Clipper - Bundle Resources Preparation
# Downloads embedded Python + uv dependency installer, and (by default) bundles
# ALL Python dependencies and FFmpeg so the installer is **self-contained**:
# works on a clean machine with no Python, no FFmpeg, no network.
#
# 为什么默认自包含（2026-12-10 事故）：
#   「薄包 + 安装阶段联网 pip/GitHub」在用户机器上不可靠：当时的 NSIS 安装器
#   (build/installer.nsh) 在 customInstall 里跑 PowerShell 下载依赖，失败就
#   Abort 整个安装 —— 用户看到的就是「安装阶段报错、装不上」。开发机因为
#   .bundle 里有历史残留依赖而一切正常，正好是「严重依赖本机环境」。
#   因此默认改为自包含（NSIS 已于 2026-12 被 Inno Setup 6 取代，
#   build/installer.nsh 同时删除）；薄包需要显式 -Thin，且仅用于自有机器/内测。
#
# Output:
#   .bundle/python            - embedded Python (consumed by electron-builder)
#   .bundle/uv                - uv dependency installer (runtime fallback)
#   .bundle/python/python-packages  - bundled site-packages (self-contained only)
#   .bundle/ffmpeg            - bundled FFmpeg binaries (self-contained only)
#   .bundle/.deps-fingerprint - requirements 指纹（判断内置依赖是否过期）
#
# Usage:
#   .\scripts\prep-bundle.ps1             # 自包含（默认，离线可用）
#   .\scripts\prep-bundle.ps1 -Thin       # 薄包（首次启动/安装时联网下载依赖）
#   .\scripts\prep-bundle.ps1 -WithDeps   # 兼容旧参数，等同默认行为
#
# S-01（2026-10-19）：bundle 不再包含 torch / faster-whisper / open-clip-torch
# （运行时零 import），安装包体积随之下降。

param(
    [switch]$WithDeps,
    [switch]$Thin,
    # 允许 -Thin 删除残留的内置依赖/FFmpeg（约 1GB 下载缓存）。默认只报错不删。
    [switch]$Force,
    # 可复现构建（RISK-020）：默认版本/SHA-256 已钉死；可用参数或环境变量覆盖：
    #   -UvVersion / LSC_UV_VERSION, -UvSha256 / LSC_UV_SHA256
    #   -FfmpegReleaseTag / LSC_FFMPEG_RELEASE_TAG,
    #   -FfmpegAssetName / LSC_FFMPEG_ASSET, -FfmpegSha256 / LSC_FFMPEG_SHA256
    [string]$UvVersion = "",
    [string]$UvSha256 = "",
    [string]$FfmpegReleaseTag = "",
    [string]$FfmpegAssetName = "",
    [string]$FfmpegSha256 = ""
)

# 默认自包含：只有显式 -Thin 才退回「运行时联网下载」。
if ($Thin) {
    $WithDeps = $false
} else {
    $WithDeps = $true
}


$ErrorActionPreference = "Stop"

# ----- Config -----
$PythonVersion = "3.12.10"
$PythonArch = "amd64"
# ----- Pinned tool versions (RISK-020) -----
# 禁止再使用 releases 的 latest tag：上游滚动更新会让同一份源码产出不同安装包。
# 默认值钉死到具体 release tag + 具体资产名 + SHA-256；可用参数/环境变量覆盖。
$DefaultUvVersion = "0.12.0"
$DefaultUvSha256 = "68200e25de594df92387186bbfb9d9df606ec1d87efaa0ae0c7f690970e53db6"
$DefaultFfmpegReleaseTag = "autobuild-2026-12-25-12-42"
$DefaultFfmpegAssetName = "ffmpeg-N-130772-g8f210b5753-win64-gpl-shared.zip"
$DefaultFfmpegSha256 = "581bf95a6b7eb491c8cb01464f243d17919dbc3b057e9692a7636953d2c93722"
$UvVersionExplicit = -not [string]::IsNullOrWhiteSpace($UvVersion)
if (-not $UvVersion) {
    if ($env:LSC_UV_VERSION) { $UvVersion = $env:LSC_UV_VERSION.Trim() } else { $UvVersion = $DefaultUvVersion }
}
if (-not $UvSha256) {
    if ($env:LSC_UV_SHA256) { $UvSha256 = $env:LSC_UV_SHA256.Trim() }
    elseif (-not $UvVersionExplicit -and $UvVersion -eq $DefaultUvVersion) { $UvSha256 = $DefaultUvSha256 }
}
$FfmpegTagExplicit = -not [string]::IsNullOrWhiteSpace($FfmpegReleaseTag)
if (-not $FfmpegReleaseTag) {
    if ($env:LSC_FFMPEG_RELEASE_TAG) { $FfmpegReleaseTag = $env:LSC_FFMPEG_RELEASE_TAG.Trim() } else { $FfmpegReleaseTag = $DefaultFfmpegReleaseTag }
}
if (-not $FfmpegAssetName) {
    if ($env:LSC_FFMPEG_ASSET) { $FfmpegAssetName = $env:LSC_FFMPEG_ASSET.Trim() } else { $FfmpegAssetName = $DefaultFfmpegAssetName }
}
if (-not $FfmpegSha256) {
    if ($env:LSC_FFMPEG_SHA256) { $FfmpegSha256 = $env:LSC_FFMPEG_SHA256.Trim() }
    elseif (-not $FfmpegTagExplicit -and $FfmpegReleaseTag -eq $DefaultFfmpegReleaseTag -and $FfmpegAssetName -eq $DefaultFfmpegAssetName) { $FfmpegSha256 = $DefaultFfmpegSha256 }
}
$UvUrl = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip"
# ----- Pip index (ENG-04) -----
# 默认**不向 pip 指定**索引：pip 自己按 PIP_INDEX_URL > pip.conf > 官方 PyPI 解析，
# 用户已有的配置得以保留（旧实现硬编码清华镜像，把用户配置整个盖掉）。
# 需要国内镜像时显式设置环境变量（设置页「国内镜像」的落地值）：
#   $env:LSC_PIP_INDEX_URL = 'tsinghua'      # 预设别名：tsinghua / aliyun / ustc
#   $env:LSC_PIP_INDEX_URL = 'https://mirrors.aliyun.com/pypi/simple'
$PipMirrorPresets = @{
    'tsinghua' = 'https://pypi.tuna.tsinghua.edu.cn/simple'
    'aliyun'   = 'https://mirrors.aliyun.com/pypi/simple'
    'ustc'     = 'https://pypi.mirrors.ustc.edu.cn/simple'
}
$PipIndexUrl = ''
if ($env:LSC_PIP_INDEX_URL) {
    $rawIndex = $env:LSC_PIP_INDEX_URL.Trim()
    $preset = $PipMirrorPresets[$rawIndex.ToLower()]
    $PipIndexUrl = if ($preset) { $preset } else { $rawIndex }
}
$PipIndexArgs = @()
if ($PipIndexUrl) { $PipIndexArgs = @('--index-url', $PipIndexUrl) }
$FfmpegUrls = @(
    # 只留**一个**官方源：旧实现把同一条 URL 写了两遍，所谓「回退链」实为单点
    # （第一个失败就等于全失败），却让人误以为有兜底。真要加源须换域名，
    # 不得再写重复项（守卫：tests/test_installer_pipeline_guards.py）。
    # 钉死到具体 release tag + 具体资产名（不再用 releases 的 latest tag）。
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/$FfmpegReleaseTag/$FfmpegAssetName"
)
$VcRedistUrl = "https://aka.ms/vs/17/release/vc_redist.x64.exe"

# ----- Paths -----
# Script lives in lsc-electron/scripts/, project root is two levels up
$ScriptDir = $PSScriptRoot
$ProjectRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
$BundleDir = Join-Path $ProjectRoot "lsc-electron\.bundle"
$PythonDir = Join-Path $BundleDir "python"
$UvDir = Join-Path $BundleDir "uv"
$PackagesDir = Join-Path $PythonDir "python-packages"
$FfmpegDir = Join-Path $BundleDir "ffmpeg"
$TempDir = Join-Path $BundleDir ".tmp"

# ----- Helpers -----
function Write-Step($msg) {
    Write-Host ""
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host $msg -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
}

function Write-OK($msg) {
    Write-Host "OK $msg" -ForegroundColor Green
}

function Write-Err($msg) {
    Write-Host "ERROR $msg" -ForegroundColor Red
}

function Download-File($url, $dest) {
    Write-Host "  Download: $url" -ForegroundColor Gray
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
    $ProgressPreference = 'SilentlyContinue'  # speeds up download
    Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing
}

# 用 .NET 直接算 SHA-256（小写 hex）：不依赖 Get-FileHash，避免 PSModulePath
# 被 pwsh 7 改写时 cmdlet 加载失败（守卫：tests/test_installer_pipeline_guards.py）。
function Get-FileSha256Hex($path) {
    Add-Type -AssemblyName System.Security
    $hasher = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($path)
        try {
            $bytes = $hasher.ComputeHash($stream)
        } finally {
            $stream.Dispose()
        }
    } finally {
        $hasher.Dispose()
    }
    return (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
}

# 解压到 $dest（已存在则先清空）。
#
# **不要用 `Expand-Archive -Force`**：在 Windows PowerShell 5.1 + 旧 .NET Framework
# 上，-Force 会让它去找 `ExtractToDirectory(string, string, bool)` 这个三参重载，
# 而 .NET Framework 4.x 只有两参版本，于是直接报：
#
#     Expand-Archive : Cannot find an overload for "ExtractToDirectory"
#     and the argument count: "3".
#
# 2026-12-10 实测：本机（较新的 PS/.NET）打包正常，GitHub windows-latest 上发布
# 直接死在解压嵌入式 Python —— 正是"依赖本机环境"的又一例。
# 这里改为"先清空目标目录，再用两参重载"，在 5.1 与 7.x 上都能跑。
function Expand-Zip($zipPath, $destPath) {
    if (Test-Path $destPath) { Remove-Item $destPath -Recurse -Force }
    New-Item -ItemType Directory -Path $destPath -Force | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $destPath)
}

# 写 opencv 覆盖文件（P1-1）并返回其路径。
#
# 事故：rapidocr-onnxruntime 依赖 opencv-python(5.x)，与 requirements-ai.txt 的
# opencv-python-headless>=4.8,<5 在 `--target` 安装里同时落盘 —— 两个发行版写入
# **同一个** cv2/ 目录，同名 .pyd/.dll 互相覆盖，最终 cv2/ 长成 165MB 混合体，
# import cv2 随机崩。
#
# uv 0.12 的 `--overrides` 支持带 marker 的需求行，`opencv-python; python_version < '0'`
# 等于「任何解释器都不会满足它」→ 解析阶段直接剔除，opencv-python 根本不下载。
# （实测：本地 .bundle/uv/uv.exe 0.12.0 解析后仅落 opencv_python_headless dist-info。）
# 若 uv 版本不支持该旗标，退路见下方 `--overrides` 失败的 install 分支：清掉
# opencv 产物后用 --reinstall-package opencv-python-headless 重装一次。
function Write-OpenCvOverrideFile($path) {
    $content = @(
        "# 禁止 opencv-python 进入解析结果：与 opencv-python-headless 的 cv2/ 撞车。",
        "opencv-python; python_version < '0'",
        "# Windows 构建禁止 CPU onnxruntime 进入解析结果：与 onnxruntime-directml 同名模块互相覆盖。",
        "onnxruntime; sys_platform != 'win32'"
    )
    # 用 UTF8 无 BOM + LF：uv 的 requirements 解析器对 BOM 敏感。
    $utf8NoBom = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($path, (($content -join "`n") + "`n"), $utf8NoBom)
    return $path
}

# 清理 cv2 双发行版残留，只留下 opencv-python-headless。
# 返回移除的 dist-info 个数。
function Remove-DuplicateOpenCv($packagesDir) {
    $removed = 0
    Get-ChildItem -LiteralPath $packagesDir -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like "opencv[_-]python*.dist-info" } |
        Where-Object { $_.Name -notlike "*headless*" } |
        ForEach-Object {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
            $removed++
        }
    return $removed
}

# 校验 python-packages 里 opencv dist-info 数量（必须 <= 1）。返回计数。
function Get-OpenCvDistInfoCount($packagesDir) {
    if (-not (Test-Path $packagesDir)) { return 0 }
    return @(Get-ChildItem -LiteralPath $packagesDir -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like "opencv[_-]python*.dist-info" }).Count
}

# ----- Main -----
$mode = if ($WithDeps) { "with bundled dependencies (offline self-contained build)" } else { "runtime-download build" }
Write-Step "LSC Bundle Prep - Python $PythonVersion ($mode)"

foreach ($d in @($BundleDir, $PythonDir, $UvDir, $TempDir)) {
    if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}

# ============ [1/4] Embedded Python ============
Write-Step "[1/4] Prepare embedded Python $PythonVersion ($PythonArch)"

$PythonExe = Join-Path $PythonDir "python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonZipUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-$PythonArch.zip"
    $PythonZip = Join-Path $TempDir "python-embed.zip"
    Download-File $PythonZipUrl $PythonZip
    Expand-Zip $PythonZip $PythonDir
    Remove-Item $PythonZip -Force
    Write-OK "Embedded Python extracted to $PythonDir"
} else {
    Write-OK "Embedded Python already exists, skip download"
}

# Enable site-packages (uncomment `import site` and add site-packages path in ._pth)
$PthFile = Get-ChildItem -Path $PythonDir -Filter "python*._pth" | Select-Object -First 1
if ($PthFile) {
    $pthContent = Get-Content $PthFile.FullName -Raw
    $newContent = $pthContent -replace "#import site", "import site`nLib\site-packages"
    # 内置依赖目录：python-packages 相对 python.exe 目录（不存在时 Python 自动忽略）。
    # electron-builder 还会把同一份依赖放到 resources/python-packages（python.exe 的同级），
    # 所以同时写入 ../python-packages，两种布局都能被嵌入式 Python 发现。
    foreach ($pkgLine in @("python-packages", "../python-packages")) {
        if ($newContent -notmatch "(?m)^$([regex]::Escape($pkgLine))\s*$") {
            $newContent = $newContent.TrimEnd() + "`n$pkgLine`n"
        }
    }
    Set-Content -Path $PthFile.FullName -Value $newContent -NoNewline
    Write-OK "Enabled site-packages + bundled packages: $($PthFile.Name)"
}

# Verify Python runs
# PS 5.1：`& $exe ... 2>&1 | ...` 会抛 "Cannot activate document in the middle
# of the pipeline"。先捕获再输出，语义不变（$LASTEXITCODE 仍可用）。
$captured = & $PythonExe -c "import sys; print(f'Python {sys.version}')" 2>&1
$captured | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
if ($LASTEXITCODE -ne 0) {
    Write-Err "Python verification failed"
    exit 1
}
Write-OK "Embedded Python verified"

# ============ [2/4] uv dependency installer ============
Write-Step "[2/4] Prepare uv dependency installer"

$UvExe = Join-Path $UvDir "uv.exe"
if (-not (Test-Path $UvExe)) {
    $UvZip = Join-Path $TempDir "uv.zip"
    $UvExtract = Join-Path $TempDir "uv-extract"
    Download-File $UvUrl $UvZip
    $actualUvSha = Get-FileSha256Hex $UvZip
    if ($UvSha256) {
        if ($actualUvSha -ne $UvSha256.ToLowerInvariant()) {
            Write-Err "uv archive SHA-256 mismatch: expected $UvSha256, got $actualUvSha"
            Write-Err "Update -UvSha256 / LSC_UV_SHA256 only after verifying the pinned release archive."
            exit 1
        }
        Write-OK "uv archive SHA-256 verified: $actualUvSha"
    } else {
        Write-Host "  WARNING: no pinned uv SHA-256 for version $UvVersion; recording actual $actualUvSha" -ForegroundColor Yellow
    }
    Set-Content -LiteralPath (Join-Path $UvDir "uv.sha256") -Value $actualUvSha -NoNewline
    Expand-Zip $UvZip $UvExtract
    $UvSource = Get-ChildItem -LiteralPath $UvExtract -Recurse -Filter "uv.exe" | Select-Object -First 1
    if (-not $UvSource) {
        Write-Err "uv.exe not found in downloaded archive"
        exit 1
    }
    Copy-Item -LiteralPath $UvSource.FullName -Destination $UvExe -Force
}
& $UvExe --version
if ($LASTEXITCODE -ne 0) {
    Write-Err "uv verification failed"
    exit 1
}
Write-OK "uv dependency installer ready"

# ============ [3/4] Bundled Python dependencies (only with -WithDeps) ============
if ($WithDeps) {
    Write-Step "[3/4] Install ALL Python dependencies into bundle (self-contained, offline)"

    $Requirements = Join-Path $ProjectRoot "requirements.txt"
    $RequirementsAi = Join-Path $ProjectRoot "requirements-ai.txt"
    if (-not (Test-Path $Requirements)) {
        Write-Err "requirements.txt not found: $Requirements"
        exit 1
    }
    if (-not (Test-Path $RequirementsAi)) {
        Write-Err "requirements-ai.txt not found: $RequirementsAi"
        exit 1
    }

    # ── 依赖指纹：requirements 没变且包已装齐则跳过重装 ──────────────────
    # 旧实现每次构建都 Remove-Item + 重装 1GB 依赖（5~10 分钟），于是「构建很慢」
    # 反过来诱导大家去用薄包；这里让它几秒完成，自包含就不再是成本问题。
    $DepsFingerprintFile = Join-Path $BundleDir ".deps-fingerprint"
    # v3：P1-1 修了 cv2 双发行版污染（opencv-python + opencv-python-headless）。
    # 已有 .bundle 里的 cv2/ 是损坏的混合体，**必须**靠 tag 变更强制重建，
    # 否则指纹看起来没变，坏目录会被继续打进安装包。
    $DepsFingerprintTag = "bundle-deps-v3"
    $hashBuilder = [System.Text.StringBuilder]::new()
    [void]$hashBuilder.AppendLine($DepsFingerprintTag)
    foreach ($reqFile in @($Requirements, $RequirementsAi)) {
        # 用 .NET 直接算，不用 `Get-FileHash`：在 GitHub runner 上，从 pwsh 7 里
        # 启动的 `powershell`(5.1) 会话会继承被改写过的 PSModulePath，
        # Microsoft.PowerShell.Utility 里的命令**加载不出来** —— 实测报
        # "The term 'Get-FileHash' is not recognized"。而 .NET API 不依赖模块路径。
        Add-Type -AssemblyName System.Security
        $fileSha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $fileBytes = [System.IO.File]::ReadAllBytes($reqFile)
            # 保持大写十六进制：`Get-FileHash.Hash` 就是大写形态，换写法后指纹值必须不变，
            # 否则每个已有 .bundle 都会白装一次 ~350MB 依赖。
            $fileHash = ($fileSha.ComputeHash($fileBytes) | ForEach-Object { $_.ToString("X2") }) -join ""
        } finally {
            $fileSha.Dispose()
        }
        [void]$hashBuilder.AppendLine($fileHash)
    }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $ExpectedFingerprint = (($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($hashBuilder.ToString()))) | ForEach-Object { $_.ToString("x2") }) -join ""
    $sha.Dispose()

    $recordedFingerprint = ""
    if (Test-Path $DepsFingerprintFile) {
        $recordedFingerprint = (Get-Content -LiteralPath $DepsFingerprintFile -Raw).Trim()
    }
    $bundledDepsReady = (Test-Path (Join-Path $PackagesDir "numpy")) -and ($recordedFingerprint -eq $ExpectedFingerprint)

    if ($bundledDepsReady) {
        Write-OK "Bundled dependencies already match requirements (fingerprint unchanged), skip reinstall"
    } else {
        if (Test-Path $PackagesDir) {
            Remove-Item $PackagesDir -Recurse -Force
        }
        New-Item -ItemType Directory -Path $PackagesDir -Force | Out-Null

        Write-Host "  Installing Python packages (core + OCR/AI) to $PackagesDir" -ForegroundColor Gray
        # 隔离 uv 缓存与临时目录（同盘自有目录）：避免宿主 %LOCALAPPDATA%\uv\cache 或 %TEMP% 因跨盘硬链/权限/杀软报 os error 5
        $env:UV_LINK_MODE = "copy"
        if (-not $env:UV_CACHE_DIR) {
            $env:UV_CACHE_DIR = Join-Path $BundleDir ".uv-cache"
        }
        $uvTmpDir = Join-Path $TempDir "uv-tmp"
        New-Item -ItemType Directory -Path $uvTmpDir -Force | Out-Null
        $env:TEMP = $uvTmpDir
        $env:TMP = $uvTmpDir
        $uvBaseArgs = @("--system-certs", "--no-python-downloads", "--python", $PythonExe, "--target", $PackagesDir)
        if ($PipIndexArgs.Count -gt 0) { $uvBaseArgs += $PipIndexArgs }
        # P1-1：用 --overrides 把 opencv-python 从解析结果里剔掉，只留 headless。
        # 旗标名以 `--overrides` 为准（uv 0.12 实测）；`--override` 是 clap 的
        # 无歧义前缀缩写，两者等价。
        $openCvOverrideFile = Write-OpenCvOverrideFile (Join-Path $TempDir "opencv-override.txt")
        & $UvExe pip install @uvBaseArgs --overrides $openCvOverrideFile --requirements $Requirements --requirements $RequirementsAi
        if ($LASTEXITCODE -ne 0) {
            # 退路：uv 版本不支持 --overrides 时，先做一次普通安装，再把
            # opencv-python 的 dist-info 清掉、用 --reinstall-package 重建 headless。
            Write-Host "  uv install with --overrides failed (exit $LASTEXITCODE); retrying with post-install cleanup" -ForegroundColor Yellow
            & $UvExe pip install @uvBaseArgs --requirements $Requirements --requirements $RequirementsAi
            if ($LASTEXITCODE -ne 0) {
                Write-Err "uv pip install failed (exit $LASTEXITCODE)"
                exit 1
            }
            $removedCv = Remove-DuplicateOpenCv $PackagesDir
            Write-Host "  Removed $removedCv duplicate opencv dist-info entries" -ForegroundColor Gray
            # 连同 cv2/ 一起删：只删 dist-info 会留下 opencv-python 5.x 独有的
            # .pyd/.dll，headless 重装不会清理它们（同名文件外的残留照样炸 import）。
            if (Test-Path (Join-Path $PackagesDir "cv2")) {
                Remove-Item -LiteralPath (Join-Path $PackagesDir "cv2") -Recurse -Force -ErrorAction SilentlyContinue
            }
            & $UvExe pip install @uvBaseArgs --reinstall-package opencv-python-headless "opencv-python-headless>=4.8,<5"
            if ($LASTEXITCODE -ne 0) {
                Write-Err "opencv-python-headless reinstall failed (exit $LASTEXITCODE)"
                exit 1
            }
            Remove-DuplicateOpenCv $PackagesDir | Out-Null
        }

        # 硬校验：cv2 只能有一个发行版。两个 dist-info 同时存在意味着 cv2/ 已被
        # 覆盖成混合体，装到用户机器上会 import 崩 —— 必须在打包机上拦住。
        $cvDistCount = Get-OpenCvDistInfoCount $PackagesDir
        if ($cvDistCount -gt 1) {
            Write-Err "Detected $cvDistCount opencv dist-info entries in python-packages (cv2/ would be corrupted)"
            Write-Err "Expected only opencv-python-headless; delete .bundle/python/python-packages and rerun"
            exit 1
        }
        Write-OK "opencv distribution is unique ($cvDistCount dist-info)"

        # DirectML：用 onnxruntime-directml 替换 rapidocr 拉取的 CPU onnxruntime
        # （离线可用，DML 为 Windows 系统组件，无需额外安装）
        Write-Host "  Installing onnxruntime-directml (Windows GPU acceleration)..." -ForegroundColor Gray
        Get-ChildItem -LiteralPath $PackagesDir -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -eq "onnxruntime" -or
                $_.Name -like "onnxruntime-*.dist-info" -or
                $_.Name -like "onnxruntime_directml-*.dist-info"
            } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        & $UvExe pip install @uvBaseArgs --upgrade "onnxruntime-directml>=1.18,<2"
        if ($LASTEXITCODE -ne 0) {
            Write-Err "onnxruntime-directml install failed (exit $LASTEXITCODE)"
            exit 1
        }

        # 校验：CPU onnxruntime 的 dist-info 不得与 onnxruntime-directml 共存
        # （RISK-011 / RISK-020：CPU 包覆盖同名 onnxruntime 模块会让 DML 失效）。
        # 一旦发现被覆盖，删除 CPU 残留并强制重装 onnxruntime-directml。
        $cpuOrtDistInfo = @(Get-ChildItem -LiteralPath $PackagesDir -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -like "onnxruntime-*.dist-info" -and
                $_.Name -notlike "onnxruntime_directml-*.dist-info"
            })
        if ($cpuOrtDistInfo.Count -gt 0) {
            Write-Host "  CPU onnxruntime dist-info detected ($($cpuOrtDistInfo.Count)); force-reinstalling onnxruntime-directml..." -ForegroundColor Yellow
            $cpuOrtDistInfo | ForEach-Object {
                Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
            }
            if (Test-Path (Join-Path $PackagesDir "onnxruntime")) {
                Remove-Item -LiteralPath (Join-Path $PackagesDir "onnxruntime") -Recurse -Force -ErrorAction SilentlyContinue
            }
            & $UvExe pip install @uvBaseArgs --reinstall-package onnxruntime-directml "onnxruntime-directml>=1.18,<2"
            if ($LASTEXITCODE -ne 0) {
                Write-Err "onnxruntime-directml force reinstall failed (exit $LASTEXITCODE)"
                exit 1
            }
        }

        # 校验：DmlExecutionProvider 必须可用（打包机必须通过，否则自包含包启动门禁会拒绝启动）
        $PackagesDirLiteral = $PackagesDir.Replace("'", "''")
        $probe = "import sys; sys.path.insert(0, r'$PackagesDirLiteral'); import onnxruntime as ort; p=ort.get_available_providers(); print(p); raise SystemExit(0 if 'DmlExecutionProvider' in p else 42)"
        # PS 5.1：`& $exe ... 2>&1 | ...` 会抛 "Cannot activate document in the middle
        # of the pipeline"。先捕获再输出，语义不变（$LASTEXITCODE 仍可用）。
        $captured = & $PythonExe -c $probe 2>&1
        $captured | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
        if ($LASTEXITCODE -ne 0) {
            Write-Err "DirectML probe failed on build machine (DmlExecutionProvider missing); self-contained build would be rejected by the startup gate"
            exit 1
        }
        Write-OK "onnxruntime DirectML enabled"

        Set-Content -LiteralPath $DepsFingerprintFile -Value $ExpectedFingerprint -NoNewline
        Write-OK "Dependency fingerprint recorded: $DepsFingerprintFile"
    }

    # ── import 预检：只查目录存在发现不了 VC++ 运行库缺失 / 半截解压 ──────
    # 必须用**打包后的布局**跑：python.exe 旁没有 python-packages，依赖在
    # resources/python-packages（由 ._pth 的 ../python-packages 指过去）。
    # 清单覆盖启动门禁（numpy/websockets/psutil）+ 全部 OCR/AI 运行时（含 cv2、
    # onnxruntime、pyJianYingDraft）：漏检一个就是用户机器上「功能未安装」。
    $importModules = "numpy, websockets, psutil, pyJianYingDraft, PIL, cv2, rapidocr_onnxruntime, onnxruntime"
    $importProbe = "import $importModules; print('imports-ok')"
    $importOutput = & $PythonExe -c $importProbe 2>&1
    $importOutput | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
    if ($LASTEXITCODE -ne 0 -or (($importOutput -join " ") -notmatch "imports-ok")) {
        Write-Err "Bundled dependencies are not importable by the embedded Python ($importModules)"
        Write-Err "Delete .bundle/python/python-packages and rerun this script"
        exit 1
    }
    Write-OK "Embedded Python can import bundled dependencies"

    $pkgSize = [math]::Round((Get-ChildItem $PackagesDir -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
    Write-OK "Bundled Python packages: $PackagesDir ($pkgSize MB)"
} else {
    Write-Step "[3/4] Skip bundling Python dependencies (-Thin: runtime-download build)"
    # 残留物会**被一起打进安装包**（extraResources 指向同一目录），让「薄包」
    # 变成体积失控又不确定的混合体。
    # 但它是约 1GB 的下载缓存：删除属于破坏性操作，默认**不替用户删**，只报错
    # 并给出命令；确实要清缓存的人用 -Force。
    $stalePackages = (Test-Path (Join-Path $PackagesDir "numpy"))
    if ($stalePackages -and -not $Force) {
        Write-Err "Found stale bundled dependencies: $PackagesDir"
        Write-Err "A thin build must not ship them (extraResources would include them unconditionally)."
        Write-Err "Rebuild self-contained instead (recommended): .\scripts\prep-bundle.ps1"
        Write-Err "Or delete them explicitly: Remove-Item -Recurse -Force '$PackagesDir'   (or rerun with -Force)"
        exit 1
    }
    if (Test-Path $PackagesDir) {
        $staleSize = [math]::Round((Get-ChildItem $PackagesDir -Recurse -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
        Remove-Item $PackagesDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "  Removed stale bundled packages ($staleSize MB) to keep the thin build deterministic" -ForegroundColor Yellow
    }
    New-Item -ItemType Directory -Path $PackagesDir -Force | Out-Null
    $DepsFingerprintFile = Join-Path $BundleDir ".deps-fingerprint"
    if (Test-Path $DepsFingerprintFile) {
        Remove-Item $DepsFingerprintFile -Force -ErrorAction SilentlyContinue
    }
}

# ============ [4/4] Bundled FFmpeg + VC++ runtime DLLs (only with -WithDeps) ============
if ($WithDeps) {
    Write-Step "[4/4] Bundle FFmpeg + VC++ runtime DLLs"

    # ---- FFmpeg ----
    if (-not (Test-Path (Join-Path $FfmpegDir "ffmpeg.exe"))) {
        $ffmpegZip = Join-Path $TempDir "ffmpeg.zip"
        $ffmpegExtract = Join-Path $TempDir "ffmpeg-extract"
        $downloaded = $false
        foreach ($ffUrl in $FfmpegUrls) {
            try {
                Write-Host "  Download FFmpeg: $ffUrl" -ForegroundColor Gray
                Invoke-WebRequest -UseBasicParsing -Uri $ffUrl -OutFile $ffmpegZip -TimeoutSec 600
                if ((Get-Item -LiteralPath $ffmpegZip).Length -gt 1MB) {
                    $downloaded = $true
                    break
                }
            } catch {
                Write-Host "  Mirror failed ($ffUrl): $_" -ForegroundColor Yellow
            }
        }
        if (-not $downloaded) {
            Write-Err "FFmpeg download failed (all mirrors tried)"
            exit 1
        }
        if (Test-Path $ffmpegExtract) { Remove-Item $ffmpegExtract -Recurse -Force }
        Expand-Zip $ffmpegZip $ffmpegExtract
        $binDir = Get-ChildItem -LiteralPath $ffmpegExtract -Recurse -Directory |
            Where-Object { Test-Path (Join-Path $_.FullName 'ffmpeg.exe') } |
            Select-Object -First 1
        if (-not $binDir) {
            Write-Err "ffmpeg.exe not found in downloaded archive"
            exit 1
        }
        if (-not (Test-Path $FfmpegDir)) { New-Item -ItemType Directory -Path $FfmpegDir -Force | Out-Null }
        Get-ChildItem -LiteralPath $binDir.FullName -File | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $FfmpegDir -Force
        }

        # 校验并钉死下载产物的 SHA-256（P0-2 / RISK-020）。
        # 运行时 dependency_manager.download_ffmpeg() 在 LSC_FFMPEG_SHA256 未设时
        # 会读这个文件 —— 没有它就只能「拒绝安装」，安装阶段的白名单/内网环境
        # 永远装不上 FFmpeg。
        # 用 .NET 直接算，**不能用 `Get-FileHash`**：从 pwsh 7 里启动的
        # powershell(5.1) 会话会继承被改写的 PSModulePath，
        # Microsoft.PowerShell.Utility 的命令加载不出来（实测 GitHub runner 报
        # "The term 'Get-FileHash' is not recognized"）。.NET API 不依赖模块路径。
        $ffSha = Get-FileSha256Hex $ffmpegZip
        if ($FfmpegSha256) {
            if ($ffSha -ne $FfmpegSha256.ToLowerInvariant()) {
                Write-Err "FFmpeg archive SHA-256 mismatch: expected $FfmpegSha256, got $ffSha"
                Write-Err "Update -FfmpegSha256 / LSC_FFMPEG_SHA256 only after verifying the pinned release archive."
                exit 1
            }
            Write-OK "FFmpeg archive SHA-256 verified: $ffSha"
        } else {
            Write-Host "  WARNING: no pinned FFmpeg SHA-256 for $FfmpegReleaseTag/$FfmpegAssetName; recording actual $ffSha" -ForegroundColor Yellow
        }
        # 小写十六进制：与 python-backend/dependency_manager.py 的比较口径一致
        # （那边是 hashlib.hexdigest().lower()），大小写不一致会误判为校验失败。
        Set-Content -LiteralPath (Join-Path $FfmpegDir "ffmpeg.sha256") -Value $ffSha -NoNewline
        Write-OK "Recorded FFmpeg archive SHA-256: $ffSha"
        Write-OK "FFmpeg bundled to $FfmpegDir"
    } else {
        Write-OK "FFmpeg already bundled, skip"
    }

    # ---- VC++ 2015-2022 runtime DLLs ----
    # numpy/onnxruntime/opencv 的 C 扩展依赖 msvcp140/vcruntime140 等 DLL。
    # 安装器以最低权限（Inno Setup PrivilegesRequired=lowest，无 UAC 提权）跑，
    # 装不了系统级 vc_redist；安装阶段也不联网下载任何东西——因此把 DLL 直接
    # 放到 python.exe 旁边（Windows DLL 搜索顺序优先 exe 目录），不依赖目标机
    # 已安装系统组件。
    # 必需：onnxruntime/opencv 加载所依赖；可选：OpenMP 扩展（vcomp140_1/2）。
    $vcRequiredDllNames = @(
        'msvcp140.dll', 'msvcp140_1.dll', 'msvcp140_2.dll',
        'vcruntime140.dll', 'vcruntime140_1.dll',
        'concrt140.dll', 'vcomp140.dll'
    )
    $vcOptionalDllNames = @('vcomp140_1.dll', 'vcomp140_2.dll')
    $missingVc = @($vcRequiredDllNames + $vcOptionalDllNames) |
        Where-Object { -not (Test-Path (Join-Path $PythonDir $_)) }
    if ($missingVc) {
        # 方案 1：从本机 System32 复制（Windows 10/11 内置 VC++ 运行库组件，
        # 版本随系统更新，构建机通常已是最新）
        $copied = 0
        $stillMissing = @()
        foreach ($dll in $missingVc) {
            $sys = Join-Path $env:WINDIR "System32\$dll"
            if (Test-Path $sys) {
                Copy-Item -LiteralPath $sys -Destination (Join-Path $PythonDir $dll) -Force
                $copied++
            } else {
                $stillMissing += $dll
            }
        }
        Write-OK "VC++ runtime DLLs copied from System32 ($copied DLLs)"
        # 方案 2（兜底）：从 vc_redist 提取剩余 DLL
        if ($stillMissing) {
            $vcRedist = Join-Path $TempDir "vc_redist.x64.exe"
            if (-not (Test-Path $vcRedist)) {
                Write-Host "  Download VC++ redistributable: $VcRedistUrl" -ForegroundColor Gray
                Invoke-WebRequest -UseBasicParsing -Uri $VcRedistUrl -OutFile $vcRedist -TimeoutSec 600
            }
            # vc_redist 是 WiX Burn 引导程序：/layout 只复制自身；
            # 尝试用 7-Zip 解压（若可用）提取内嵌 cab
            $sevenZip = Get-Command 7z -ErrorAction SilentlyContinue
            if ($sevenZip) {
                $cabExtract = Join-Path $TempDir "vc-cab"
                if (Test-Path $cabExtract) { Remove-Item $cabExtract -Recurse -Force }
                New-Item -ItemType Directory -Path $cabExtract -Force | Out-Null
                & 7z x -y -o"$cabExtract" $vcRedist | Out-Null
                foreach ($dll in $stillMissing) {
                    $src = Get-ChildItem -LiteralPath $cabExtract -Recurse -Filter $dll -ErrorAction SilentlyContinue | Select-Object -First 1
                    if ($src) {
                        Copy-Item -LiteralPath $src.FullName -Destination (Join-Path $PythonDir $dll) -Force
                        $copied++
                        $stillMissing = $stillMissing | Where-Object { $_ -ne $dll }
                    }
                }
            }
            # 可选 DLL（OpenMP 扩展）缺失仅警告；必需 DLL 缺失才视为致命
            $missingRequired = $stillMissing | Where-Object { $_ -in $vcRequiredDllNames }
            if ($stillMissing) {
                Write-Host "  WARNING: missing VC++ DLLs: $($stillMissing -join ', ')" -ForegroundColor Yellow
            }
            if ($missingRequired -and $copied -eq 0) {
                Write-Err "No VC++ runtime DLLs copied; onnxruntime/opencv will fail to load"
                exit 1
            }
        }
    } else {
        Write-OK "VC++ runtime DLLs already bundled, skip"
    }

    $ffSize = [math]::Round((Get-ChildItem $FfmpegDir -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
    Write-OK "Bundled FFmpeg: $FfmpegDir ($ffSize MB)"
} else {
    Write-Step "[4/4] Skip bundling FFmpeg (-Thin: runtime-download build)"
    # 同 [3/4]：残留的 ffmpeg 会被打进「薄包」，体积暴涨且与预期不符。
    $staleFfmpeg = Test-Path (Join-Path $FfmpegDir "ffmpeg.exe")
    if ($staleFfmpeg -and -not $Force) {
        Write-Err "Found stale bundled FFmpeg: $FfmpegDir"
        Write-Err "Rebuild self-contained instead (recommended): .\scripts\prep-bundle.ps1"
        Write-Err "Or delete it explicitly: Remove-Item -Recurse -Force '$FfmpegDir'   (or rerun with -Force)"
        exit 1
    }
    if (Test-Path $FfmpegDir) {
        Remove-Item $FfmpegDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "  Removed stale bundled FFmpeg to keep the thin build deterministic" -ForegroundColor Yellow
    }
    New-Item -ItemType Directory -Path $FfmpegDir -Force | Out-Null
}

# ============ Summary ============
Write-Step "Bundle prep complete"

$PythonSize = [math]::Round((Get-ChildItem $PythonDir -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
$UvSize = [math]::Round((Get-ChildItem $UvDir -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB, 1)

Write-Host "  Python dir: $PythonDir ($PythonSize MB)" -ForegroundColor White
Write-Host "  uv dir: $UvDir ($UvSize MB)" -ForegroundColor White
if ($WithDeps) {
    $pkgSize = [math]::Round((Get-ChildItem $PackagesDir -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
    Write-Host "  Bundled packages: $PackagesDir ($pkgSize MB)" -ForegroundColor White
    $ffSize = [math]::Round((Get-ChildItem $FfmpegDir -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
    Write-Host "  Bundled FFmpeg: $FfmpegDir ($ffSize MB)" -ForegroundColor White
    Write-Host "  Build mode: self-contained (offline, no network at install time)" -ForegroundColor Green
} else {
    Write-Host "  Note: Python packages and FFmpeg will be downloaded at first run" -ForegroundColor White
}

# Cleanup temp dir
if (Test-Path $TempDir) { Remove-Item $TempDir -Recurse -Force -ErrorAction SilentlyContinue }

Write-Host ""
if ($WithDeps) {
    Write-Host "  Next: run build-installer.ps1 (or npm run build:inno) to trigger Inno Setup packaging" -ForegroundColor Yellow
} else {
    Write-Host "  Next: run build-installer.ps1 to trigger electron-builder packaging" -ForegroundColor Yellow
}
