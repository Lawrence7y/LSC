"""安装/打包链路守卫（2026-12-10 建，2026-12 重构）。

事故背景：安装包在用户机器上「安装阶段报错、装不上」。根因不是用户环境，
而是打包链路可以在**缺件状态下静默成功**：

1. `release` CI job 从不跑 prep-bundle，而 `.bundle/` 是 gitignored
   ⇒ CI 产出的安装包不含嵌入式 Python / uv / 依赖包 / FFmpeg。
2. electron-builder 对不存在的 extraResources `from` 只打警告
   （app-builder-lib 的 copyFiles），构建照样绿。
3. `build/installer.nsh` 的 customInstall 在依赖安装失败时 `Abort`
   ⇒ 整个安装回滚，用户彻底装不上。
4. `build-installer.bat` 自己实现了一遍构建流程，且没有 prep-bundle 这一步
   （.ps1 有），两份逻辑靠人记同步。

**2026-12 用户决策**：整条「安装期联网装依赖」的路线被放弃 ——
NSIS（`build/installer.nsh`）全部下线；Microsoft Store（`appx` / `build-msix.ps1`）
于 2026-12-14 **重新启用**（商店版 1.5.3.0 与 `.exe` 同源于一份自包含载荷，包内裁剪掉
`uv` / 运行时依赖安装器以满足政策 10.2.5）。主交付仍是 **Inno Setup 6 + 自包含离线包**
（`build/installer.iss` + `scripts/build-inno.ps1`）：electron-builder 默认只产 `--win dir`
的 unpacked 目录，安装包只是「拷文件 + 建快捷方式」，安装期不联网、不提权。
本文件锁住三条不变：**NSIS 不得复活**、**商店包只能显式手动构建**、**商店包里不得再有装依赖的能力**。

这些用例锁住修复后的不变量；改打包链路时如果把它们改红，等于把上面四条
事故重新打开。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ELECTRON = ROOT / "lsc-electron"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_release_job_prepares_and_verifies_bundle_before_packaging() -> None:
    """CI 发布必须自带 prep-bundle + 打包前预检，不能依赖 runner 里的历史残留。"""
    workflow = _read(ROOT / ".github/workflows/ci.yml")
    release = workflow.split("\n  release:", 1)[1] if "\n  release:" in workflow else ""
    assert release, "找不到 release job"

    assert "npm run prep-bundle" in release
    assert "npm run verify-bundle" in release
    # 顺序：先产出 bundle，再预检，最后才打包。
    assert release.index("npm run prep-bundle") < release.index("npm run verify-bundle")
    assert release.index("npm run verify-bundle") < release.index("npx electron-builder")


def test_release_job_builds_inno_setup_installer_after_artifact_verification() -> None:
    """2026-12 迁移：CI 发布链 = prep → verify → dir 打包 → 产物验收 → Inno 安装包 → gh 上传。"""
    workflow = _read(ROOT / ".github/workflows/ci.yml")
    release = workflow.split("\n  release:", 1)[1]

    steps = (
        "npm run prep-bundle",
        "npm run verify-bundle",
        "npx electron-builder --win dir",
        "npm run verify-artifact",
        "npm run build:inno",
        "gh release",
    )
    for needle in steps:
        assert needle in release, f"release job 缺少：{needle}"
    positions = [release.index(needle) for needle in steps]
    assert positions == sorted(positions), (
        "release 顺序必须是 prep-bundle → verify-bundle → electron-builder --win dir "
        "→ verify-artifact → build:inno → gh release"
    )

    # 发布走 gh（不再让 electron-builder --publish 上传：它只认 nsis/appx 产物名）。
    assert "--publish always" not in release
    assert "--win nsis" not in release.lower()
    assert "--win appx" not in release.lower()
    # 上传失败要能看出来：缺产物必须硬失败，不能“发个空 release”。
    assert "::error::" in release


def test_nsis_install_hook_never_aborts_the_installation() -> None:
    """旧 NSIS 钩子已删除：它正是「依赖装失败 → Abort → 用户彻底装不上」的来源。"""
    assert not (ELECTRON / "build/installer.nsh").exists(), (
        "build/installer.nsh 应已删除（2026-12：NSIS 被 Inno Setup 6 取代）"
    )


def test_inno_installer_script_is_per_user_self_contained_and_offline() -> None:
    """安装包载荷只有一个来源：unpacked 产物；安装期不联网、不提权。"""
    iss_path = ELECTRON / "build/installer.iss"
    assert iss_path.exists(), "缺少 build/installer.iss：这是安装包的唯一事实源"
    assert iss_path.read_bytes().startswith(b"\xef\xbb\xbf"), (
        "installer.iss 必须带 UTF-8 BOM，否则 ISCC 在简体中文环境下读不对中文串"
    )
    iss = _read(iss_path)

    # 唯一载荷来源：electron-builder --win dir 的产物（已含全部 extraResources）。
    assert 'Source: "..\\release\\win-unpacked\\*"; DestDir: "{app}"' in iss
    assert "recursesubdirs createallsubdirs" in iss
    # 免管理员：自包含包不含任何系统级组件，装到用户 Program Files 就够。
    assert "PrivilegesRequired=lowest" in iss
    assert "PrivilegesRequiredOverridesAllowed=dialog" in iss
    # 「升级时装不上」的头号原因是旧实例占着 exe/dll，让安装器先请它退出。
    assert "CloseApplications=yes" in iss
    assert "CloseApplicationsFilter=*.exe" in iss
    assert "RestartApplications=no" in iss
    # 版本号单一事实源：iss 里给默认值，build-inno.ps1 用 /DMyAppVersion 覆盖。
    assert "#ifndef MyAppVersion" in iss
    assert '#define MyAppVersion "' in iss
    # 简体中文语言包不是每个 Inno Setup 安装都有，缺了不能让编译失败。
    assert 'FileExists(CompilerPath + "Languages\\ChineseSimplified.isl")' in iss
    # 安装阶段不得再调 PowerShell 下载任何东西（旧 NSIS 事故的根因）。
    assert "install-runtime-dependencies" not in iss
    assert "powershell" not in iss.lower()


def test_build_inno_script_verifies_artifact_before_invoking_the_compiler() -> None:
    """先验收产物再编安装包：半截载荷也能编译成功，装出来却是坏的。"""
    script_path = ELECTRON / "scripts/build-inno.ps1"
    assert script_path.exists(), "缺少 scripts/build-inno.ps1：Inno 编译入口"
    assert script_path.read_bytes().startswith(b"\xef\xbb\xbf"), (
        "build-inno.ps1 必须带 UTF-8 BOM（简体中文 PS 5.1 否则 ParserError）"
    )
    script = _read(script_path)

    assert "verify-artifact.mjs" in script
    assert script.index("verify-artifact.mjs") < script.index("& $IsccExe"), (
        "产物验收必须排在 ISCC 编译之前"
    )
    # 版本号从 package.json 读，绝不在这里再写一份。
    assert "package.json" in script
    assert '"/DMyAppVersion=$version"' in script
    # 编译器定位：ISCC_PATH → PATH → 注册表卸载项 → 常见目录（含本机实测的 D:\）。
    assert "$env:ISCC_PATH" in script
    assert "Get-Command iscc" in script
    assert "InstallLocation" in script
    assert "C:\\Program Files (x86)\\Inno Setup 6" in script
    assert "D:\\Inno Setup 6" in script
    # 找不到要给能直接粘贴执行的安装命令，而不是一句「请安装」。
    assert "winget install --id JRSoftware.InnoSetup" in script
    # 体积兜底：几十 MB 的 setup 说明自包含载荷没进去。
    assert "win-unpacked" in script
    assert "50MB" in script


def test_package_json_defaults_to_unpacked_dir_and_never_nsis() -> None:
    """默认目标只能是 dir；NSIS 不得复活；appx 仅作为商店包的声明式身份。"""
    pkg = json.loads(_read(ELECTRON / "package.json"))
    build = pkg["build"]
    assert build["win"]["target"] == ["dir"], (
        "默认目标必须只有 dir：安装包由 Inno Setup 打"
    )
    assert "nsis" not in build, "build.nsis 不得复活（2026-12：NSIS 已下线）"

    # 商店包（2026-12-14 恢复）只能由 build-msix.ps1 显式构建。
    # 这里锁住两件事：① 身份必须与 Partner Center 一致；② 默认/发布路径不得产出 appx
    #（否则 10.2.5「产品只是另一个应用的安装器」事故会重演）。
    appx = build.get("appx")
    assert appx is not None, (
        "build.appx 是商店包的身份来源；删掉它 build-msix.ps1 会在 Set-Prop 处对 null 崩溃"
    )
    assert appx["identityName"] == "Lawrence7YY.LiveStreamClipper"
    assert appx["publisher"] == "CN=B2250643-15B9-4016-82B3-C97EAFA5DABD"

    scripts = pkg["scripts"]
    assert "build:inno" in scripts
    assert "build-msix.ps1" in scripts["build:msix"]
    for name in ("build", "electron:build", "release"):
        assert "appx" not in scripts[name], f"{name} 不得产出 AppX（商店包只能手动构建）"


def test_store_package_entrypoint_strips_runtime_dependency_installers() -> None:
    """商店链路（2026-12-14 恢复）必须裁剪运行时依赖安装器，并自检清单身份。"""
    script_path = ELECTRON / "scripts" / "build-msix.ps1"
    assert script_path.exists(), "商店包入口缺失，商店发布无法复现"
    script = _read(script_path)

    # 政策 10.2.5：商店包里不得再具备运行时装依赖的能力
    for needle in ("install-runtime-dependencies.ps1", "dependency_manager.py", '"uv"'):
        assert needle in script, needle
    # 必须自检清单，拒收 Setup.exe 包装产物与错误身份
    for needle in ("AppxManifest", "MSIX Packaging Tool", "IdentityName", "Publisher"):
        assert needle in script, needle
    assert "Lawrence7YY.LiveStreamClipper" in script
    # 构建环境加固（2026-12-14 实测的两个坑，改回裸环境会再现）
    assert "PSModulePath" in script, "PS 5.1 模块路径未限定：证书步骤会因 Cert: 驱动器不存在而断"
    assert "TEMP" in script and "TMP" in script, "esbuild 临时目录未隔离：vite build 会 Access denied"


def test_store_build_sets_lsc_store_build_and_rejects_in_app_update_artifacts() -> None:
    """Store 构建必须置 LSC_STORE_BUILD=1 并硬断言产物不含应用内更新代码（政策 10.2.5）。"""
    script = _read(ELECTRON / "scripts" / "build-msix.ps1")
    # 构建期标记：vite define 注入 __LSC_STORE_BUILD__=true，并把 standaloneUpdater 替换为 stub
    assert '$env:LSC_STORE_BUILD = "1"' in script
    # finally 恢复上游环境变量，避免污染调用者壳层
    assert "$prevStoreBuild = $env:LSC_STORE_BUILD" in script
    assert "Remove-Item Env:\\LSC_STORE_BUILD" in script
    # Store 产物禁止残留的独立版应用内更新标记（编译产物与 .appx 内条目均扫描）
    forbidden_markers = (
        "support:start-update-download",
        "support:install-downloaded-update",
        "/LAUNCHAFTERUPDATE",
    )
    for needle in forbidden_markers:
        assert needle in script, needle
    assert "$storeForbiddenMarkers" in script
    assert "dist-electron\\main\\main.js" in script
    assert "dist-electron\\preload\\preload.js" in script
    assert "Store build artifact" in script
    assert "Store build failed 10.2.5 in-app update strip check" in script
    # 任一标记命中必须硬失败而不是警告
    leak_block = script.split("$storeLeaks", 1)[1]
    assert "Write-Error" in leak_block
    assert "exit 1" in leak_block


def test_inno_installer_supports_silent_update_restart_guards() -> None:
    """应用内静默升级重启守卫：WizardSilent + /LAUNCHAFTERUPDATE 专用 Check。"""
    iss_path = ELECTRON / "build" / "installer.iss"
    assert iss_path.read_bytes().startswith(b"\xef\xbb\xbf")
    iss = _read(iss_path)
    assert "PrivilegesRequired=lowest" in iss
    assert "CloseApplications=yes" in iss
    assert "RestartApplications=no" in iss
    # 静默模式不弹长路径提示（WizardSilent），仅在带 /LAUNCHAFTERUPDATE 的静默升级时重拉新版
    assert "WizardSilent" in iss
    assert "function ShouldLaunchAfterSilentUpdate(): Boolean;" in iss
    assert "/LAUNCHAFTERUPDATE" in iss
    assert "Pos('/LAUNCHAFTERUPDATE', Uppercase(ParamStr(I))) > 0" in iss
    assert "skipifnotsilent" in iss
    assert "Check: ShouldLaunchAfterSilentUpdate" in iss
    # 普通交互式安装的 postinstall 入口保留，不被更新静默拉起逻辑替代
    assert "skipifsilent" in iss


def test_build_entrypoints_verify_bundle_before_electron_builder() -> None:
    """npm 构建入口必须先校验 .bundle，避免产出装不上的安装包。"""
    pkg = json.loads(_read(ELECTRON / "package.json"))
    scripts = pkg["scripts"]
    for name in ("build", "electron:build", "release"):
        command = scripts[name]
        assert "verify-bundle.mjs" in command, f"{name} 缺少打包前预检"
        assert command.index("verify-bundle.mjs") < command.index("electron-builder"), (
            f"{name} 的预检必须排在 electron-builder 之前"
        )


def test_bat_installer_delegates_to_ps1_instead_of_duplicating_the_flow() -> None:
    """.bat 只能委派：两份构建流程必然分叉（本次事故就是 .bat 漏了 prep-bundle）。"""
    batch = _read(ELECTRON / "build-installer.bat")
    assert "build-installer.ps1" in batch
    assert "npx electron-builder" not in batch, ".bat 不要再自己实现一遍构建"
    assert "npx vite build" not in batch


def test_prep_bundle_defaults_to_self_contained() -> None:
    """默认自包含：薄包（运行时联网下载）必须显式 -Thin。"""
    script = _read(ELECTRON / "scripts/prep-bundle.ps1")
    assert "[switch]$Thin" in script
    assert "if ($Thin) {" in script
    # 默认分支把 WithDeps 置真，否则「什么都没传」会退回薄包。
    default_branch = script.split("if ($Thin) {", 1)[1].split("}", 2)[1]
    assert "$WithDeps = $true" in default_branch
    # 薄包要清掉陈旧的 ~1GB 内置依赖才安全，但删除是破坏性操作：
    # 默认必须硬失败并给出命令，只有显式 -Force 才删。
    assert "[switch]$Force" in script
    assert "$stalePackages -and -not $Force" in script


def test_verify_bundle_checks_the_things_that_actually_break_at_install_time() -> None:
    verify = _read(ELECTRON / "scripts/verify-bundle.mjs")
    # 解释器 / uv / FFmpeg 三件套缺一不可（缺了就是安装阶段 Abort 或起不来）。
    assert "'python.exe'" in verify
    assert "'uv.exe'" in verify
    assert "'ffmpeg.exe'" in verify
    assert "'ffprobe.exe'" in verify
    # 只看目录存在发现不了半截解压 / VC++ 运行库缺失 —— 必须真 import 一次。
    assert "imports-ok" in verify
    # 自包含包启动门禁要求 onnxruntime directml/gpu 发行版存在。
    assert "onnxruntime_(directml|gpu)" in verify
    assert "process.exit(1)" in verify


def test_packaged_app_never_falls_back_to_system_python() -> None:
    """打包版只能用包内 Python；回退系统解释器会把「缺件」伪装成运行期 import 失败。"""
    source = _read(ELECTRON / "electron/main.ts")
    detect = source.split("function detectPython(): string | null {", 1)[1].split(
        "// 2. 开发模式才回退系统 PATH", 1
    )[0]
    assert "if (app.isPackaged) {" in detect
    assert "return null" in detect
    # 系统 PATH 探测必须留在 isPackaged 早返回之后。
    assert "execSync" not in detect


def test_runtime_installer_pins_tls12_and_avoids_uac_inside_installer() -> None:
    script = _read(ELECTRON / "scripts/install-runtime-dependencies.ps1")
    # PS 5.1 默认协议可能仍是 TLS 1.0/1.1 ⇒ 所有 HTTPS 下载失败。
    assert "SecurityProtocolType]::Tls12" in script
    # -Verb RunAs 会在安装向导之上弹 UAC，未提权的静默安装里等于卡死。
    # 注释里提到它（解释历史）不算违规，只查真正的命令行。
    code_lines = [
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    ]
    assert all("-Verb RunAs" not in line for line in code_lines)
    assert "IsInRole" in script
    # 「回退链」不能是同一个 URL 写两遍。
    ffmpeg_urls = re.findall(r"https://github\.com/BtbN/FFmpeg-Builds[^'\"]*", script)
    assert len(ffmpeg_urls) == len(set(ffmpeg_urls)), "FFmpeg 下载源出现重复项（伪回退链）"


# ── P1-5：每用户 AppData 对齐 ─────────────────────────────────────────


def test_runtime_installer_accepts_explicit_runtime_dir() -> None:
    """安装器必须能把「它认为的 APPDATA」传给脚本，否则依赖写进 AllUsers。"""
    script = _read(ELECTRON / "scripts/install-runtime-dependencies.ps1")
    assert "[string]$RuntimeDir = ''" in script
    # 传了就用调用方的值，未传仍回退原推导（首次启动/手动调用）。
    explicit = script.split("if ($RuntimeDir) {", 1)[1].split("}", 1)[0]
    assert "$runtimeDir = $RuntimeDir" in explicit
    assert "Split-Path -Path $runtimeDir -Parent" in explicit
    assert "Join-Path $appData 'lsc-electron'" in script


def test_install_runtime_dependencies_is_only_a_first_run_fallback() -> None:
    """P1-5：依赖安装脚本降级为「首次启动/手动」兑底，安装期不再被调用。

    旧 NSIS 安装器会在 customInstall 里调它（perMachine 下 $APPDATA=AllUsers，
    安装期写的依赖没人读）。现在 Inno 安装包只拷文件，不跑任何脚本，因此：
    ① 脚本必须保留 -RuntimeDir，供后端首次启动显式传入用户级 APPDATA；
    ② 安装脚本里不得再出现调用它的痕迹。
    """
    inno = _read(ELECTRON / "build/installer.iss")
    assert "install-runtime-dependencies" not in inno
    assert "CustomInstall" not in inno


# ── P1-6：打包产物验收（verify-bundle 只看输入）───────────────────────


def test_verify_artifact_script_exists_and_checks_the_packaged_output() -> None:
    """verify-bundle 校验 `.bundle/`；这里锁住「产物里到底有没有」。"""
    script_path = ELECTRON / "scripts/verify-artifact.mjs"
    assert script_path.exists(), (
        "缺少 verify-artifact.mjs：extraResources filter 写错时只有 unpacked 目录能看出来"
    )
    script = _read(script_path)

    for required in (
        "python/python.exe",
        "uv/uv.exe",
        "python-backend/main.py",
        "scripts/douyin_record.py",
        "lsc/__init__.py",
        "requirements.txt",
        "requirements-ai.txt",
        "install-runtime-dependencies.ps1",
        "ffmpeg/ffmpeg.exe",
        "ffmpeg/ffprobe.exe",
        "python-packages/numpy",
        "onnxruntime_(directml|gpu)",
    ):
        assert required in script, f"verify-artifact.mjs 没有校验 {required}"

    # 8 个三方包 + lsc + server 必须真 import 一次。
    for module in (
        "numpy",
        "websockets",
        "psutil",
        "pyJianYingDraft",
        "PIL",
        "cv2",
        "rapidocr_onnxruntime",
        "onnxruntime",
    ):
        assert f"'{module}'," in script, module
    assert "import lsc" in script
    assert "import server" in script

    # 隔离环境：不剥离 PATH 的话 runner 上的系统 python / Chocolatey ffmpeg 会掩盖缺件。
    assert "C:\\\\Windows\\\\System32;C:\\\\Windows" in script
    assert "PYTHONNOUSERSITE" in script
    assert "delete env.PYTHONPATH" in script
    assert "delete env.PYTHONHOME" in script

    # 双 opencv 发行版 = cv2/ 混合体（P1-1），必须能拦。
    assert "opencv[_-]python" in script
    assert "--thin" in script
    assert "process.exit(1)" in script


def test_verify_artifact_is_wired_into_scripts_build_and_ci() -> None:
    pkg = json.loads(_read(ELECTRON / "package.json"))
    scripts = pkg["scripts"]
    assert "verify-artifact.mjs" in scripts["verify-artifact"]
    assert "--thin" in scripts["verify-artifact:thin"]

    installer = _read(ELECTRON / "build-installer.ps1")
    # 用「实际调用串」而不是裸文件名：文件头部的流水线注释里也会出现这些名字。
    builder_at = installer.index("npx electron-builder --win dir")
    artifact_at = installer.index("node scripts/verify-artifact.mjs")
    inno_at = installer.index('scripts\\build-inno.ps1')
    assert builder_at < artifact_at, (
        "产物验收必须排在 electron-builder 之后（它校验的是产物）"
    )
    assert artifact_at < inno_at, "安装包（Inno Setup）必须在产物验收通过之后才编"
    # 只产 unpacked（--win dir）；不再有 NSIS/AppX 目标，也不再提供薄包开关。
    assert '"appx"' not in installer.lower()
    assert '"nsis"' not in installer.lower()
    assert "--thin" not in installer.lower()

    workflow = _read(ROOT / ".github/workflows/ci.yml")
    release = workflow.split("\n  release:", 1)[1]
    assert "npm run verify-artifact" in release
    # 仍保持 prep-bundle → verify-bundle → 打包 → 产物验收 的顺序。
    assert release.index("npx electron-builder") < release.index("npm run verify-artifact")


# ── P1-1：cv2 双发行版与 FFmpeg 哈希文件 ───────────────────────────────


def test_bundle_scripts_block_duplicate_opencv_distributions() -> None:
    """rapidocr 拉的 opencv-python(5.x) 会把 headless 的 cv2/ 覆盖成混合体。"""
    prep = _read(ELECTRON / "scripts/prep-bundle.ps1")
    installer = _read(ELECTRON / "scripts/install-runtime-dependencies.ps1")
    for name, script in (("prep-bundle", prep), ("install-runtime-dependencies", installer)):
        assert "opencv-python; python_version < '0'" in script, name
        assert "--overrides" in script, name
        assert "opencv[_-]python*.dist-info" in script, name

    verify = _read(ELECTRON / "scripts/verify-bundle.mjs")
    assert "opencv[_-]python" in verify
    # 自包含预检也要覆盖 OCR/AI 五个运行时包（只看目录存在挡不住混合体）。
    for module in ("PIL", "cv2", "rapidocr_onnxruntime", "onnxruntime", "pyJianYingDraft"):
        assert f"'{module}'," in verify, module


def test_prep_bundle_forces_a_rebuild_and_records_ffmpeg_sha256() -> None:
    script = _read(ELECTRON / "scripts/prep-bundle.ps1")
    # 已有 .bundle 的 cv2/ 是损坏的混合体：必须靠 tag 变更强制重建。
    assert '$DepsFingerprintTag = "bundle-deps-v3"' in script
    # 运行时 download_ffmpeg() 在 LSC_FFMPEG_SHA256 未设时读这个文件。
    assert "ffmpeg.sha256" in script
    # 必须用 .NET，不能在**代码里**调 Get-FileHash
    # （pwsh→5.1 继承坏 PSModulePath 时该 cmdlet 加载不出来，注释里提到它不算违规）。
    assert "System.Security.Cryptography.SHA256" in script
    code_lines = [
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    ]
    assert all("Get-FileHash" not in line for line in code_lines)
    # 下载源不能是同一条 URL 写两遍。
    urls = re.findall(r"https://github\.com/BtbN/FFmpeg-Builds[^'\"\r\n]*", script)
    assert len(urls) == len(set(urls)), f"FFmpeg 下载源出现重复项（伪回退链）：{urls}"


def test_onnx_provider_dist_info_is_guarded_by_bundle_checks() -> None:
    """商店包复用同一份自包含载荷：ONNX/DirectML 校验责任落在 prep/verify 两侧。"""
    msix = ELECTRON / "scripts" / "build-msix.ps1"
    assert msix.exists(), "商店链路已恢复（2026-12-14），入口脚本必须在位"
    # 商店包不得自己另建一套载荷：必须复用 prep-bundle 的 .bundle
    assert "prep-bundle.ps1" in _read(msix)
    # 输入侧：预检必须有 directml/gpu 发行版正则（CPU 包会让 AI 分析静默降级）。
    verify = _read(ELECTRON / "scripts/verify-bundle.mjs")
    assert "onnxruntime_(directml|gpu)" in verify
    # 装包侧：prep-bundle 必须用 onnxruntime-directml 替掉 CPU 版并真探一次 provider。
    prep = _read(ELECTRON / "scripts/prep-bundle.ps1")
    assert "onnxruntime_directml-*.dist-info" in prep
    assert "DmlExecutionProvider" in prep


def test_pyproject_pins_websockets_upper_bound() -> None:
    """与 requirements.txt 同口径：websockets 13+ 的 API 有变更。"""
    text = _read(ROOT / "pyproject.toml")
    project = text.split("[project]", 1)[1].split("[project.optional-dependencies]", 1)[0]
    assert '"websockets>=12.0,<13"' in project
    assert 'requires-python = ">=3.10,<3.13"' in text


def test_extra_resources_exclude_model_backups_and_nvidia_dirt() -> None:
    resources = {
        item["to"]: item
        for item in json.loads(_read(ELECTRON / "package.json"))["build"]["extraResources"]
    }
    # RISK-012：../lsc 整目录排除 analyzer/models/**，再由独立条目按 5 文件白名单重新包含。
    assert "!analyzer/models/**" in resources["lsc"]["filter"]
    assert "!analyzer/models/backups/**" not in resources["lsc"]["filter"]
    assert all("backups" not in item for item in resources["lsc"]["filter"] if not item.startswith("!"))
    models_entry = resources.get("lsc/analyzer/models")
    assert models_entry is not None, "缺少 lsc/analyzer/models 5 文件白名单条目"
    assert models_entry["from"] == "../lsc/analyzer/models"
    assert all(not item.startswith("!") and "**/*" not in item for item in models_entry["filter"])
    assert "!NVIDIA Corporation/**" in resources["ffmpeg"]["filter"]


def test_powershell_installer_scripts_keep_utf8_bom_for_zh_cn_ps51() -> None:
    """Windows PowerShell 5.1 在简体中文系统默认用 GB2312 解析无 BOM 脚本，
    含中文注释/引号的 .ps1 没 BOM 会在解析阶段直接 ParserError 崩掉。"""
    ps_scripts = (
        ELECTRON / "build-installer.ps1",
        ELECTRON / "scripts/prep-bundle.ps1",
        ELECTRON / "scripts/install-runtime-dependencies.ps1",
        ELECTRON / "scripts/build-inno.ps1",
    )
    missing_bom = [
        str(path.relative_to(ROOT))
        for path in ps_scripts
        if not path.read_bytes().startswith(b"\xef\xbb\xbf")
    ]
    assert missing_bom == [], (
        f"下列 PowerShell 脚本缺少 UTF-8 BOM（简体中文 PS 5.1 会 ParserError）：{missing_bom}"
    )


def test_release_job_passes_public_support_service_vars_only_to_vite_build() -> None:
    """release job 的 vite build 步骤透传公开的仓库变量；不注入任何密钥，其他 job 不写死。"""
    workflow = _read(ROOT / ".github/workflows/ci.yml")
    release = workflow.split("\n  release:", 1)[1]
    step_start = release.index("- name: Build unpacked app (electron-builder --win dir)")
    step_end = release.index("- name: Verify packaged artifact")
    step = release[step_start:step_end]
    assert "LSC_SUPPORT_API_URL: ${{ vars.LSC_SUPPORT_API_URL }}" in step
    assert "LSC_SUPPORT_DOWNLOAD_HOSTS: ${{ vars.LSC_SUPPORT_DOWNLOAD_HOSTS }}" in step
    # 注释可以提到“不注入管理密钥”，但 env 值里绝不能出现密钥变量或 secrets 引用
    assert "LSC_SUPPORT_ADMIN_KEY:" not in step
    assert "LSC_SUPPORT_ADMIN_KEY: $" not in step
    assert "secrets." not in step
    # 仅 release job 的 build 步骤 env 里透传（注释里的变量名不计）
    env_lines = [line.strip() for line in step.splitlines() if line.strip().startswith(("LSC_SUPPORT_", "VAR"))]
    assert env_lines.count("LSC_SUPPORT_API_URL: ${{ vars.LSC_SUPPORT_API_URL }}") == 1
    assert env_lines.count("LSC_SUPPORT_DOWNLOAD_HOSTS: ${{ vars.LSC_SUPPORT_DOWNLOAD_HOSTS }}") == 1
    workflow_env_lines = [
        line.strip() for line in workflow.splitlines()
        if line.strip().startswith(("LSC_SUPPORT_API_URL:", "LSC_SUPPORT_DOWNLOAD_HOSTS:"))
    ]
    assert len(workflow_env_lines) == 2
    # 未配置仓库变量时为空的 env 不会让 vite define 报错（构建助手对空串有单测）
    assert "npx vite build" in step
