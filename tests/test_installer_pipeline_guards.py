"""安装/打包链路守卫（2026-12-10）。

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


def test_nsis_install_hook_never_aborts_the_installation() -> None:
    """依赖安装失败不得 Abort 安装：应用内有安装界面 + 降级模式，能自愈。"""
    nsh = _read(ELECTRON / "build/installer.nsh")
    macro = nsh.split("!macro customInstall", 1)[1]
    assert re.search(r"^\s*Abort\s*$", macro, re.MULTILINE) is None, (
        "customInstall 里又出现 Abort：依赖装失败会把整个安装回滚，用户彻底装不上"
    )
    # 缺运行时/缺 uv 时不要在空路径上跑 PowerShell（只会得到一个无意义的退出码）。
    assert 'resources\\python\\python.exe' in macro
    assert 'resources\\uv\\uv.exe' in macro
    assert "MB_ICONEXCLAMATION" in macro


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
