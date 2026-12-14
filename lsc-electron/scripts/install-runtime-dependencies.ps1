param(
    [Parameter(Mandatory = $true)]
    [string]$UvExe,
    [Parameter(Mandatory = $true)]
    [string]$PythonExe,
    [Parameter(Mandatory = $true)]
    [string]$Requirements,
    [Parameter(Mandatory = $true)]
    [string]$RequirementsAi,
    # 可选：pip 索引（预设别名 tsinghua/aliyun/ustc 或完整 URL）。默认留空 =
    # 交给 pip 解析用户的 PIP_INDEX_URL / pip.conf / 官方 PyPI（ENG-04）。
    [string]$PipIndexUrl = '',
    # 可选：运行时根目录（其下建 python-packages / ffmpeg）。
    # 后端首次启动（以及手动调用）会显式传入 `$APPDATA\lsc-electron\runtime`，
    # 因为调用方的 $APPDATA 与 [Environment]::GetFolderPath 可能指向不同目录
    # （历史上 perMachine NSIS 安装 + SetShellVarContext 默认 all 时 $APPDATA 是 AllUsers）。
    # 自包含安装包（Inno Setup）**不再**在安装阶段调用本脚本：依赖已在包内。
    # 留空则沿用原有推导（首次启动/手动调用）。
    [string]$RuntimeDir = ''
)

$ErrorActionPreference = 'Stop'

# PS 5.1 在旧版 Windows 上默认协议可能仍停在 TLS 1.0/1.1 ⇒ 所有 HTTPS 下载直接
# 失败，表现就是「安装阶段报错」。这里与 prep-bundle.ps1 同口径钉到 TLS 1.2。
try {
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
} catch {
    # 老系统缺少该枚举值时忽略：让后续下载自己报错，至少日志里能看到原因。
}

# 先确认两个可执行前提，避免拿空路径一直跑到最后只留下一个无意义的退出码。
foreach ($requiredExe in @($UvExe, $PythonExe)) {
    if (-not (Test-Path -LiteralPath $requiredExe)) {
        Write-Host "Required executable not found: $requiredExe"
        exit 1
    }
}

# ── 内置依赖检测 ──────────────────────────────────────────────────────
# 若安装包内置了完整 Python 依赖（自包含构建，resources/python-packages），
# 则无需联网安装：直接返回成功（应用运行时使用包内目录，见 dependency_manager.py）。
$bundledPackagesDir = Join-Path $PSScriptRoot 'python-packages'
if (Test-Path (Join-Path $bundledPackagesDir 'numpy')) {
    "=== $(Get-Date -Format o) Bundled dependencies detected, skipping network install ===" |
        Out-File -FilePath (Join-Path $env:TEMP 'lsc-deps-skip.log') -Encoding utf8 -Append -ErrorAction SilentlyContinue
    Write-Host 'Bundled dependencies detected (resources/python-packages), skipping network install.'
    exit 0
}

# ── Pip 索引（ENG-04）─────────────────────────────────────────────────
# 默认**不指定**索引：pip 自己按 PIP_INDEX_URL > pip.conf > 官方 PyPI 解析，
# 用户已有配置得以保留。需要国内镜像时由安装器/用户显式给出：
#   -PipIndexUrl 'tsinghua'            预设别名：tsinghua / aliyun / ustc
#   -PipIndexUrl 'https://.../simple'  完整 URL
# 环境变量 LSC_PIP_INDEX_URL 亦可（参数优先）。
$PipMirrorPresets = @{
    'tsinghua' = 'https://pypi.tuna.tsinghua.edu.cn/simple'
    'aliyun'   = 'https://mirrors.aliyun.com/pypi/simple'
    'ustc'     = 'https://pypi.mirrors.ustc.edu.cn/simple'
}
$RawIndexUrl = if ($PipIndexUrl) { $PipIndexUrl } elseif ($env:LSC_PIP_INDEX_URL) { $env:LSC_PIP_INDEX_URL } else { '' }
$RawIndexUrl = $RawIndexUrl.Trim()
$presetUrl = $PipMirrorPresets[$RawIndexUrl.ToLower()]
$EffectivePipIndexUrl = if ($presetUrl) { $presetUrl } else { $RawIndexUrl }
$PipIndexArgs = @()
if ($EffectivePipIndexUrl) { $PipIndexArgs = @('--index-url', $EffectivePipIndexUrl) }
# FFmpeg 只走官方 GitHub 源（与 python-backend/dependency_manager.py 的供应链口径一致：
# 第三方加速代理默认不信任，需显式 LSC_FFMPEG_ALLOW_MIRRORS=1 才启用）。
# 旧实现这里写了**两个完全相同的 URL**，所谓「回退链」实为单点：第一个失败就等于全失败。
$FfmpegUrls = @(
    'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl-shared.zip'
)

# Use the interactive user's Roaming AppData, matching Electron userData.
$appData = [Environment]::GetFolderPath([Environment+SpecialFolder]::ApplicationData)
if ($RuntimeDir) {
    # 调用方（NSIS 安装器）已经知道真正的用户 AppData：直接用它，
    # 不再自己推导，避开 perMachine 安装下的 APPDATA 歧义（P1-5）。
    $runtimeDir = $RuntimeDir
    $runtimeHome = Split-Path -Path $runtimeDir -Parent
} else {
    $runtimeHome = Join-Path $appData 'lsc-electron'
    $runtimeDir = Join-Path $runtimeHome 'runtime'
}
$packageDir = Join-Path $runtimeDir 'python-packages'
$ffmpegDir = Join-Path $runtimeDir 'ffmpeg'
$runtimeTmp = Join-Path $runtimeDir 'tmp'
$logDir = Join-Path $runtimeHome 'logs'
$logPath = Join-Path $logDir 'dependency-install.log'
New-Item -ItemType Directory -Path $logDir,$packageDir,$ffmpegDir,$runtimeTmp -Force | Out-Null

# ── opencv 双发行版防护（P1-1）──────────────────────────────────────
# rapidocr-onnxruntime 依赖 opencv-python(5.x)，与 requirements-ai.txt 的
# opencv-python-headless>=4.8,<5 在 `--target` 安装里同时落盘 —— 两个发行版写
# **同一个** cv2/ 目录，同名 .pyd/.dll 互相覆盖，最终 cv2/ 长成 165MB 混合体，
# import cv2 随机崩。`opencv-python; python_version < '0'` 等于「任何解释器都不
# 满足」，uv 解析阶段直接把 opencv-python 剔除。
$openCvOverrideFile = Join-Path $runtimeTmp 'lsc-opencv-override.txt'
$openCvOverrideLines = @(
    "# keep opencv-python out: it overwrites opencv-python-headless' cv2/ directory",
    "opencv-python; python_version < '0'"
)
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText($openCvOverrideFile, (($openCvOverrideLines -join "`n") + "`n"), $utf8NoBom)

function Get-OpenCvDistInfoCount {
    param([string]$Dir)
    if (-not (Test-Path $Dir)) { return 0 }
    return @(Get-ChildItem -LiteralPath $Dir -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like 'opencv[_-]python*.dist-info' }).Count
}

function Remove-DuplicateOpenCv {
    param([string]$Dir)
    $removed = 0
    Get-ChildItem -LiteralPath $Dir -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like 'opencv[_-]python*.dist-info' } |
        Where-Object { $_.Name -notlike '*headless*' } |
        ForEach-Object {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
            $removed++
        }
    return $removed
}

$env:APPDATA = $appData
$env:UV_SYSTEM_CERTS = 'true'
$env:UV_NO_PROGRESS = 'true'
$env:UV_LINK_MODE = 'copy'
$env:TEMP = $runtimeTmp
$env:TMP = $runtimeTmp
if (-not $env:UV_CACHE_DIR) {
    $env:UV_CACHE_DIR = Join-Path $runtimeDir 'uv-cache'
}
"=== $(Get-Date -Format o) Runtime dependency installation started ===" | Out-File -FilePath $logPath -Encoding utf8 -Append
"uv: $UvExe" | Out-File -FilePath $logPath -Encoding utf8 -Append
"Python: $PythonExe" | Out-File -FilePath $logPath -Encoding utf8 -Append
"Packages: $packageDir" | Out-File -FilePath $logPath -Encoding utf8 -Append

try {
    # ── VC++ 2015-2022 运行库检测与安装 ────────────────────────────────
    # numpy / onnxruntime / opencv 的 C 扩展 DLL 都依赖 msvcp140/vcruntime140。
    # 干净/精简的 Windows（尤其是虚拟机）通常没有 → DLL load failed；
    # 版本过旧（< 14.40，2024 年中）时新版 onnxruntime（1.24+）的 DLL 也可能
    # 加载失败（缺新导出符号）。检测注册表，缺失或过旧则静默升级 vc_redist。
    $vcKey = 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64'
    $vcNeedInstall = $false
    $vcInstalledVersion = ''
    try {
        $vcInfo = Get-ItemProperty -Path $vcKey -ErrorAction Stop
        if ($vcInfo.Version) {
            $vcInstalledVersion = $vcInfo.Version
            try {
                $vcVer = [version]($vcInstalledVersion.TrimStart('v'))
                $vcNeedInstall = ($vcVer -lt [version]'14.40.30817')
            } catch {
                $vcNeedInstall = $false
            }
        } else {
            $vcNeedInstall = $true
        }
    } catch {
        $vcNeedInstall = $true
    }
    if ($vcNeedInstall) {
        $reason = if ($vcInstalledVersion) { "too old ($vcInstalledVersion < 14.40)" } else { 'missing' }
        "VC++ 2015-2022 runtime $reason, installing/upgrading..." | Out-File -FilePath $logPath -Encoding utf8 -Append
        Write-Host "VC++ runtime $reason, installing..."
        $vcRedist = Join-Path $env:TEMP 'lsc-vc_redist.x64.exe'
        # -Verb RunAs 会在安装向导之上再弹一次 UAC：未提权的安装里这等于卡住/失败，
        # 而这只是「AI 分析降级」的问题，不该拖垮安装。因此仅在进程已提权时安装
        # （子进程继承提权，不再弹窗），否则跳过并写日志。
        $isElevated = $false
        try {
            $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
            $isElevated = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
        } catch {
            $isElevated = $false
        }
        if (-not $isElevated) {
            "VC++ runtime $reason, but process is not elevated: skip vc_redist (avoids a UAC prompt inside the installer)" | Out-File -FilePath $logPath -Encoding utf8 -Append
        } else {
            try {
                Invoke-WebRequest -UseBasicParsing -Uri 'https://aka.ms/vs/17/release/vc_redist.x64.exe' -OutFile $vcRedist -TimeoutSec 300
                $vcProc = Start-Process -FilePath $vcRedist -ArgumentList '/install','/quiet','/norestart' -Wait -PassThru
                $vcExit = $vcProc.ExitCode
                # 3010 = 安装成功需重启；0 = 成功
                if ($vcExit -eq 0 -or $vcExit -eq 3010) {
                    "VC++ runtime installed/upgraded (exit $vcExit)" | Out-File -FilePath $logPath -Encoding utf8 -Append
                } else {
                    "VC++ runtime install failed (exit $vcExit), continuing anyway" | Out-File -FilePath $logPath -Encoding utf8 -Append
                }
            } catch {
                "VC++ runtime install error: $_" | Out-File -FilePath $logPath -Encoding utf8 -Append
            }
        }
    } else {
        "VC++ 2015-2022 runtime already up-to-date: $vcInstalledVersion" | Out-File -FilePath $logPath -Encoding utf8 -Append
    }

    # uv writes normal status output to stderr. PowerShell 5.1 must not promote
    # those lines to terminating NativeCommandError exceptions.
    $ErrorActionPreference = 'Continue'
    & $UvExe pip install `
        --system-certs `
        --no-python-downloads `
        --python $PythonExe `
        --target $packageDir `
        @PipIndexArgs `
        --overrides $openCvOverrideFile `
        --requirements $Requirements `
        --requirements $RequirementsAi 2>&1 | ForEach-Object {
            $_ | Out-File -FilePath $logPath -Encoding utf8 -Append
            Write-Host $_
        }
    $uvExitCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($uvExitCode -ne 0) {
        # 退路：uv 版本不支持 --overrides 时先做普通安装，再清掉 opencv-python
        # 的 dist-info 与 cv2/ 目录，用 --reinstall-package 重建 headless。
        "uv install with --overrides failed (exit $uvExitCode); retrying with post-install cleanup" |
            Out-File -FilePath $logPath -Encoding utf8 -Append
        $ErrorActionPreference = 'Continue'
        & $UvExe pip install `
            --system-certs `
            --no-python-downloads `
            --python $PythonExe `
            --target $packageDir `
            @PipIndexArgs `
            --requirements $Requirements `
            --requirements $RequirementsAi 2>&1 | ForEach-Object {
                $_ | Out-File -FilePath $logPath -Encoding utf8 -Append
                Write-Host $_
            }
        $uvExitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($uvExitCode -ne 0) {
            exit $uvExitCode
        }
        $removedCv = Remove-DuplicateOpenCv -Dir $packageDir
        "Removed $removedCv duplicate opencv dist-info entries" | Out-File -FilePath $logPath -Encoding utf8 -Append
        if (Test-Path (Join-Path $packageDir 'cv2')) {
            Remove-Item -LiteralPath (Join-Path $packageDir 'cv2') -Recurse -Force -ErrorAction SilentlyContinue
        }
        $ErrorActionPreference = 'Continue'
        & $UvExe pip install `
            --system-certs `
            --no-python-downloads `
            --python $PythonExe `
            --target $packageDir `
            @PipIndexArgs `
            --reinstall-package opencv-python-headless `
            'opencv-python-headless>=4.8,<5' 2>&1 | ForEach-Object {
                $_ | Out-File -FilePath $logPath -Encoding utf8 -Append
                Write-Host $_
            }
        $cvExitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($cvExitCode -ne 0) {
            exit $cvExitCode
        }
        Remove-DuplicateOpenCv -Dir $packageDir | Out-Null
    }

    # 硬校验：cv2 只能有一个发行版，否则 cv2/ 已被覆盖成混合体。
    $cvDistCount = Get-OpenCvDistInfoCount -Dir $packageDir
    "opencv dist-info count: $cvDistCount" | Out-File -FilePath $logPath -Encoding utf8 -Append
    if ($cvDistCount -gt 1) {
        "ERROR: $cvDistCount opencv distributions in $packageDir; cv2/ is corrupted" |
            Out-File -FilePath $logPath -Encoding utf8 -Append
        exit 1
    }

    # rapidocr-onnxruntime 会拉取仅 CPU 的 onnxruntime。Windows 持续分析需要
    # DirectML，否则视觉分类器会退回 CPU 并在录制增长时不断超时。
    # 新版 onnxruntime-directml（1.24.x）在部分旧环境 DLL 加载失败（缺系统
    # DirectML 组件/VC++ 运行库较旧）→ 回退旧版 1.21.1 再校验；
    # 仍失败则降级 CPU onnxruntime 并继续安装（分析降速但应用可用，不中止安装）。
    $directmlOk = $false
    foreach ($dmlSpec in @('onnxruntime-directml>=1.18,<2', 'onnxruntime-directml==1.21.1')) {
        $ErrorActionPreference = 'Continue'
        Get-ChildItem -LiteralPath $packageDir -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -eq 'onnxruntime' -or
                $_.Name -like 'onnxruntime-*.dist-info' -or
                $_.Name -like 'onnxruntime_directml-*.dist-info'
            } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        "Installing DirectML: $dmlSpec" | Out-File -FilePath $logPath -Encoding utf8 -Append
        & $UvExe pip install `
            --system-certs `
            --no-python-downloads `
            --python $PythonExe `
            --target $packageDir `
            --upgrade `
            @PipIndexArgs `
            --reinstall-package onnxruntime-directml `
            $dmlSpec 2>&1 | ForEach-Object {
                $_ | Out-File -FilePath $logPath -Encoding utf8 -Append
                Write-Host $_
            }
        $dmlExitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($dmlExitCode -ne 0) {
            "uv install failed for $dmlSpec (exit $dmlExitCode), trying next..." | Out-File -FilePath $logPath -Encoding utf8 -Append
            continue
        }
        # probe 前必须切回 Continue：PS 5.1 在 Stop 模式下会把外部命令的
        # stderr 行（Python traceback）提升为终止性错误，导致降级链不执行
        $ErrorActionPreference = 'Continue'
        $packageDirLiteral = $packageDir.Replace("'", "''")
        $providerProbe = "import sys; sys.path.insert(0, r'$packageDirLiteral'); import onnxruntime as ort; providers=ort.get_available_providers(); print(providers); raise SystemExit(0 if 'DmlExecutionProvider' in providers or 'CUDAExecutionProvider' in providers else 42)"
        $providerOutput = & $PythonExe -c $providerProbe 2>&1
        $providerOutput | Out-File -FilePath $logPath -Encoding utf8 -Append
        $probeExit = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($probeExit -eq 0) {
            $directmlOk = $true
            break
        }
        "DirectML probe failed for $dmlSpec, trying next..." | Out-File -FilePath $logPath -Encoding utf8 -Append
    }
    if (-not $directmlOk) {
        # 降级 CPU：恢复 CPU onnxruntime（rapidocr 可用），安装继续。
        "WARNING: DirectML unavailable on this machine, falling back to CPU onnxruntime. AI analysis will run on CPU (slower)." | Out-File -FilePath $logPath -Encoding utf8 -Append
        Write-Host "WARNING: DirectML unavailable, falling back to CPU onnxruntime..."
        $ErrorActionPreference = 'Continue'
        Get-ChildItem -LiteralPath $packageDir -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -eq 'onnxruntime' -or
                $_.Name -like 'onnxruntime-*.dist-info' -or
                $_.Name -like 'onnxruntime_directml-*.dist-info'
            } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        & $UvExe pip install `
            --system-certs `
            --no-python-downloads `
            --python $PythonExe `
            --target $packageDir `
            @PipIndexArgs `
            'onnxruntime>=1.18,<2' 2>&1 | ForEach-Object {
                $_ | Out-File -FilePath $logPath -Encoding utf8 -Append
                Write-Host $_
            }
        $cpuExitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($cpuExitCode -ne 0) {
            exit $cpuExitCode
        }
    }

    $ffmpegExe = Join-Path $ffmpegDir 'ffmpeg.exe'
    $ffprobeExe = Join-Path $ffmpegDir 'ffprobe.exe'
    if (-not (Test-Path $ffmpegExe) -or -not (Test-Path $ffprobeExe)) {
        $ffmpegZip = Join-Path $env:TEMP 'lsc-ffmpeg.zip'
        $ffmpegExtract = Join-Path $env:TEMP 'lsc-ffmpeg-extract'
        # 国内镜像链下载：加速代理优先，GitHub 直连兜底
        $downloaded = $false
        foreach ($ffUrl in $FfmpegUrls) {
            try {
                "Downloading FFmpeg from: $ffUrl" | Out-File -FilePath $logPath -Encoding utf8 -Append
                Invoke-WebRequest -UseBasicParsing -Uri $ffUrl -OutFile $ffmpegZip -TimeoutSec 300
                if ((Get-Item -LiteralPath $ffmpegZip).Length -gt 1MB) {
                    $downloaded = $true
                    break
                }
                "FFmpeg download too small, trying next mirror..." | Out-File -FilePath $logPath -Encoding utf8 -Append
            } catch {
                "FFmpeg mirror failed ($ffUrl): $_" | Out-File -FilePath $logPath -Encoding utf8 -Append
            }
        }
        if (-not $downloaded) {
            throw 'FFmpeg download failed (all mirrors and official source tried)'
        }
        if (Test-Path $ffmpegExtract) {
            Remove-Item -LiteralPath $ffmpegExtract -Recurse -Force
        }
        # 同 prep-bundle：不能对 `Expand-Archive` 用 -Force（PS 5.1 + .NET Framework 上
# 会去找不存在的三参 ExtractToDirectory 重载，直接抛 MethodException）。
if (Test-Path $ffmpegExtract) { Remove-Item $ffmpegExtract -Recurse -Force }
New-Item -ItemType Directory -Path $ffmpegExtract -Force | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::ExtractToDirectory($ffmpegZip, $ffmpegExtract)
        $binDir = Get-ChildItem -LiteralPath $ffmpegExtract -Recurse -Directory |
            Where-Object { Test-Path (Join-Path $_.FullName 'ffmpeg.exe') } |
            Select-Object -First 1
        if (-not $binDir) {
            throw 'ffmpeg.exe was not found in the downloaded archive'
        }
        Copy-Item -LiteralPath (Join-Path $binDir.FullName 'ffmpeg.exe') -Destination $ffmpegExe -Force
        Copy-Item -LiteralPath (Join-Path $binDir.FullName 'ffprobe.exe') -Destination $ffprobeExe -Force
        Get-ChildItem -LiteralPath $binDir.FullName -Filter '*.dll' | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $ffmpegDir -Force
        }
    }

    "Runtime dependencies and FFmpeg installed successfully." | Out-File -FilePath $logPath -Encoding utf8 -Append
    exit 0
}
catch {
    $_ | Out-String | Out-File -FilePath $logPath -Encoding utf8 -Append
    exit 1
}
