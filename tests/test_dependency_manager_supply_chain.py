"""批次2：dependency_manager 供应链真行为测试（非源码子串门禁）。"""
from __future__ import annotations

import hashlib
import importlib
import io
import re
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python-backend"))

ELECTRON_MAIN = ROOT / "lsc-electron/electron/main.ts"
ELECTRON_PRELOAD = ROOT / "lsc-electron/electron/preload.ts"


@pytest.fixture()
def dm(monkeypatch):
    monkeypatch.delenv("LSC_FFMPEG_ALLOW_MIRRORS", raising=False)
    monkeypatch.delenv("LSC_FFMPEG_SHA256", raising=False)
    monkeypatch.delenv("LSC_ALLOW_UNVERIFIED_FFMPEG", raising=False)
    monkeypatch.delenv("LSC_PIP_INDEX_URL", raising=False)
    mod = importlib.import_module("dependency_manager")
    importlib.reload(mod)
    return mod


def test_ffmpeg_urls_default_official_only(dm) -> None:
    urls = dm._ffmpeg_download_urls()
    assert urls == [dm._FFMPEG_OFFICIAL_URL]
    assert not any("ghfast" in u or "gh-proxy" in u for u in urls)


def test_ffmpeg_mirrors_require_explicit_opt_in(dm, monkeypatch) -> None:
    monkeypatch.setenv("LSC_FFMPEG_ALLOW_MIRRORS", "1")
    urls = dm._ffmpeg_download_urls()
    assert urls[0] == dm._FFMPEG_OFFICIAL_URL
    assert any("ghfast" in u or "gh-proxy" in u for u in urls[1:])


def test_pip_index_defaults_to_pypi(dm) -> None:
    assert dm._PIP_INDEX_URL == "https://pypi.org/simple"


def test_download_ffmpeg_rejects_unverified_without_hash(dm, monkeypatch, tmp_path) -> None:
    payload = b"z" * (1024 * 1024 + 32)
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: False)
    monkeypatch.setattr(
        dm.urllib.request,
        "urlretrieve",
        lambda url, filename, reporthook=None: Path(filename).write_bytes(payload),
    )
    def _mkdtemp(**kwargs):
        d = tmp_path / "ff"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(dm.tempfile, "mkdtemp", _mkdtemp)
    monkeypatch.setattr(dm, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_progress", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_done", lambda *a, **k: None)
    errors: list[str] = []
    monkeypatch.setattr(dm, "_emit_error", lambda phase, msg: errors.append(str(msg)))
    assert dm.download_ffmpeg() is False
    assert any("LSC_FFMPEG_SHA256" in e for e in errors)


def test_download_ffmpeg_enforces_sha256_mismatch(dm, monkeypatch, tmp_path) -> None:
    payload = b"x" * (1024 * 1024 + 32)
    monkeypatch.setenv("LSC_FFMPEG_SHA256", "0" * 64)
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: False)
    monkeypatch.setattr(
        dm.urllib.request,
        "urlretrieve",
        lambda url, filename, reporthook=None: Path(filename).write_bytes(payload),
    )
    def _mkdtemp2(**kwargs):
        d = tmp_path / "ffX"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(dm.tempfile, "mkdtemp", _mkdtemp2)
    monkeypatch.setattr(dm, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_progress", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_done", lambda *a, **k: None)
    errors: list[str] = []
    monkeypatch.setattr(dm, "_emit_error", lambda phase, msg: errors.append(str(msg)))
    assert dm.download_ffmpeg() is False
    assert any("SHA-256" in e or "校验失败" in e for e in errors)


def test_download_ffmpeg_blocks_zip_slip(dm, monkeypatch, tmp_path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.txt", "pwn")
        zf.writestr("pad.bin", "A" * (1024 * 1024))
    payload = buf.getvalue()
    monkeypatch.setenv("LSC_FFMPEG_SHA256", hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: False)
    monkeypatch.setattr(
        dm.urllib.request,
        "urlretrieve",
        lambda url, filename, reporthook=None: Path(filename).write_bytes(payload),
    )
    def _mkdtemp3(**kwargs):
        d = tmp_path / "ffY"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(dm.tempfile, "mkdtemp", _mkdtemp3)
    monkeypatch.setattr(dm, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_progress", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_done", lambda *a, **k: None)
    errors: list[str] = []
    monkeypatch.setattr(dm, "_emit_error", lambda phase, msg: errors.append(str(msg)))
    assert dm.download_ffmpeg() is False
    assert any("Zip Slip" in e or "非法文件路径" in e for e in errors)


# ──────────────────────────────────────────────────────────────────────
# S-01：torch / faster-whisper / open-clip-torch 彻底离开依赖面
# ──────────────────────────────────────────────────────────────────────


def test_ai_deps_exclude_removed_packages(dm) -> None:
    """门禁清单不得再要求这三个包（它们运行时零 import，却拦住过整个启动）。"""
    module_names = {name for name, _ in dm._AI_DEPS}
    distribution_names = {dist for _, dist in dm._AI_DEPS}
    for banned_module in ("faster_whisper", "torch", "open_clip"):
        assert banned_module not in module_names
    for banned_dist in ("faster-whisper", "torch", "open-clip-torch"):
        assert banned_dist not in distribution_names
    # OCR 仍然需要，不能顺手删掉
    assert {"rapidocr_onnxruntime", "cv2", "PIL"} <= module_names


def test_requirements_ai_keeps_only_ocr_packages() -> None:
    text = (ROOT / "requirements-ai.txt").read_text(encoding="utf-8")
    active = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert active, "requirements-ai.txt 仍应保留 OCR 依赖"
    for line in active:
        lowered = line.lower()
        assert "torch" not in lowered, line
        assert "faster-whisper" not in lowered, line
        assert "open-clip" not in lowered, line
    assert any("rapidocr-onnxruntime" in line.lower() for line in active)


def test_runtime_code_has_zero_removed_imports() -> None:
    """运行时代码（lsc / python-backend）零 import。

    scripts/valorant_vision/ 的训练脚本确实 import torch，但那是开发工具链，
    不在运行时路径上（随 S-12 迁出，本 PR 不处理）。
    """
    offenders: list[str] = []
    pattern = re.compile(r"^\s*(import|from)\s+(torch|faster_whisper|open_clip)\b")
    for directory in ("lsc", "python-backend"):
        for path in (ROOT / directory).rglob("*.py"):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.match(line):
                    offenders.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
    assert offenders == [], offenders


# ──────────────────────────────────────────────────────────────────────
# BUG-01：缺 OCR/AI 包不得拦住后端启动（降级模式的判据）
# ──────────────────────────────────────────────────────────────────────


def test_all_ok_ignores_missing_ocr_deps(dm, monkeypatch) -> None:
    """只装核心依赖时门禁必须判"可启动"——旧实现这里是 False，后端起不来。"""
    present = {"numpy", "websockets", "psutil"}
    monkeypatch.setattr(dm, "_is_package_importable", lambda name: name in present)
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: True)
    monkeypatch.setattr(dm, "_has_windows_onnx_accel", lambda: False)

    result = dm.check_all()

    assert result["core_ok"] is True
    assert result["all_ok"] is True
    # 但缺失必须如实上报，UI 靠它显示「未安装」
    assert result["ai_ok"] is False
    assert result["python"]["rapidocr_onnxruntime"] is False
    assert result["python"]["cv2"] is False
    assert result["python"]["PIL"] is False


def test_deps_complete_is_separate_from_startup_gate(dm, monkeypatch) -> None:
    """门禁（all_ok）与"装齐了没有"（deps_complete）必须是两个概念。

    只留 all_ok 会让"门禁通过 + OCR 缺失"的新机器直接跳过安装界面，
    可选依赖永远不会被装上；反之用 deps_complete 当门禁又会拦住启动。
    """
    monkeypatch.setattr(dm, "_has_windows_onnx_accel", lambda: False)
    monkeypatch.setattr(dm, "_is_package_importable", lambda name: name in {"numpy", "websockets", "psutil"})
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: True)

    result = dm.check_all()

    assert result["all_ok"] is True          # 可以启动（降级）
    assert result["deps_complete"] is False  # 但还没装齐 → 仍应进安装界面


def test_all_ok_still_requires_core_deps_and_ffmpeg(dm, monkeypatch) -> None:
    """降级不等于"什么都放行"：核心依赖或 FFmpeg 缺失时仍必须拦住。"""
    monkeypatch.setattr(dm, "_has_windows_onnx_accel", lambda: True)

    monkeypatch.setattr(dm, "_is_package_importable", lambda name: name in {"websockets", "psutil"})
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: True)
    assert dm.check_all()["all_ok"] is False  # 缺 numpy

    monkeypatch.setattr(
        dm, "_is_package_importable", lambda name: name in {"numpy", "websockets", "psutil"}
    )
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: False)
    assert dm.check_all()["all_ok"] is False  # 缺 FFmpeg


def test_backend_imports_without_ocr_dependencies() -> None:
    """真行为：屏蔽 cv2/PIL/rapidocr 后，关键运行时模块仍必须能导入。

    这道用例替代"读源码找 import"的假测试——它证明的是"缺 OCR 包时后端进程
    仍能起来"，而不是"某行字还在"。
    """
    probe = textwrap.dedent(
        """
        import importlib
        import sys

        sys.path.insert(0, ".")
        sys.path.insert(0, "python-backend")

        BLOCKED = {"PIL", "cv2", "rapidocr_onnxruntime"}

        class Blocker:
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in BLOCKED:
                    raise ImportError("blocked optional module: " + name)
                return None

        sys.meta_path.insert(0, Blocker())

        modules = (
            "lsc.core.orchestrator",
            "lsc.core.services.shared_ingest",
            "lsc.core.services.mse_streamer",
            "lsc.exporter.clip",
            "lsc.analyzer.ocr_detector",
            "lsc.analyzer.scene_analysis",
        )
        for module in modules:
            importlib.import_module(module)
            print("imported", module)
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert completed.stdout.count("imported ") == 6


# ──────────────────────────────────────────────────────────────────────
# ENG-03 / D-05：解释器版本窗口与明确提示
# ──────────────────────────────────────────────────────────────────────


def test_pyproject_pins_python_upper_bound() -> None:
    """pyproject 与 dependency_manager 的窗口必须同源（改一个不改另一个就会飘）。

    2026-12-10：上界 3.13 → 3.14 —— BUG-01 的原理由（rapidocr 没有 3.13 发行版）
    已被上游修掉，实测 1.4.4 在 3.13.15 上可装可 import。
    """
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.10,<3.14"' in text


def test_python_version_window(dm) -> None:
    assert dm.python_version_supported((3, 10, 0))
    assert dm.python_version_supported((3, 12, 10))
    assert dm.python_version_supported((3, 13, 15)), "OCR 依赖已支持 3.13（BUG-01 关闭）"
    assert not dm.python_version_supported((3, 9, 18))
    assert not dm.python_version_supported((3, 14, 0)), "3.14 尚未验证"
    assert not dm.python_version_supported((4, 0, 0))


def test_python_version_message_is_explicit(dm) -> None:
    """BUG-01 的原始抱怨是「提示误导」：必须点名版本与可用区间。"""
    message = dm.python_version_error_message((3, 14, 1))
    assert "3.14.1" in message
    assert "3.10" in message
    assert "3.13" in message
    assert "网络" not in message


def test_install_refuses_unsupported_python_without_downloading(dm, monkeypatch) -> None:
    monkeypatch.setattr(dm, "python_version_supported", lambda version_info=None: False)
    errors: list[tuple[str, str]] = []
    pip_calls: list[tuple] = []
    monkeypatch.setattr(dm, "_emit_error", lambda phase, message: errors.append((phase, message)))
    monkeypatch.setattr(dm, "_pip_install_requirements", lambda *a, **k: pip_calls.append(a) or True)

    assert dm.install_python_deps(include_ai=True) is False
    assert pip_calls == [], "版本不兼容时不得发起注定失败的 pip 下载"
    assert errors and "3.10" in errors[0][1]


# ──────────────────────────────────────────────────────────────────────
# BUG-01 / UI-19：pip 失败分类
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            "ERROR: Could not find a version that satisfies the requirement rapidocr-onnxruntime",
            "incompatible",
        ),
        (
            "ERROR: Package 'rapidocr-onnxruntime' requires a different Python: 3.13.1 not in '<3.13'",
            "incompatible",
        ),
        ("ERROR: Ignored the following versions that require a different python version", "incompatible"),
        ("WARNING: Retrying (Retry(total=4, ...)) after connection broken: Read timed out.", "network"),
        ("ERROR: Could not fetch URL https://pypi.org/simple/pip/: connection error", "network"),
        ("ERROR: [WinError 10054] 远程主机强迫关闭了一个现有的连接", "network"),
        ("ERROR: Could not install packages due to an OSError: [Errno 28] No space left on device", "disk_space"),
        ("ERROR: [WinError 112] There is not enough space on the disk", "disk_space"),
        ("ERROR: [Errno 13] Permission denied: '/runtime/python-packages'", "permission"),
        ("ERROR: [WinError 5] Access is denied", "permission"),
        ("ERROR: something we have never seen before", "unknown"),
    ],
)
def test_classify_pip_failure(dm, output: str, expected: str) -> None:
    assert dm.classify_pip_failure(output) == expected


def test_network_wins_over_generic_incompatible_text(dm) -> None:
    """索引不可达时 pip 也会打「Could not find a version ...」，不能误报成版本不兼容。"""
    output = (
        "WARNING: Retrying (Retry(total=4)) after connection broken by 'ConnectTimeoutError'\n"
        "ERROR: Could not find a version that satisfies the requirement Pillow\n"
    )
    assert dm.classify_pip_failure(output) == "network"


def test_failure_messages_are_distinct_and_actionable(dm) -> None:
    kinds = ("network", "incompatible", "disk_space", "permission", "unknown")
    messages = [dm.describe_pip_failure(kind) for kind in kinds]
    assert len(set(messages)) == len(kinds)
    assert "网络" in dm.describe_pip_failure("network")
    assert "3.10" in dm.describe_pip_failure("incompatible")
    assert "磁盘" in dm.describe_pip_failure("disk_space")
    assert "权限" in dm.describe_pip_failure("permission")


# ──────────────────────────────────────────────────────────────────────
# ENG-04：pip 索引默认官方、尊重 pip.conf / PIP_INDEX_URL
# ──────────────────────────────────────────────────────────────────────


class _FakePipProcess:
    """伪 pip 子进程：stdout 给固定行，wait() 给固定退出码。"""

    def __init__(self, lines: list[str], returncode: int) -> None:
        self.stdout = iter(lines)
        self._returncode = returncode

    def wait(self) -> int:
        return self._returncode


def _patch_popen(monkeypatch, dm, recorded: list[list[str]], lines: list[str], returncode: int) -> None:
    def _fake_popen(cmd, **kwargs):  # noqa: ANN001, ANN003
        recorded.append(list(cmd))
        return _FakePipProcess(lines, returncode)

    monkeypatch.setattr(dm.subprocess, "Popen", _fake_popen)
    # 屏蔽进度事件（避免测试输出 JSON）并跳过 pip 引导
    monkeypatch.setattr(dm, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_progress", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_emit_done", lambda *a, **k: None)
    monkeypatch.setattr(dm, "_ensure_pip", lambda phase: True)


def test_pip_install_does_not_force_index_url_by_default(dm, monkeypatch, tmp_path) -> None:
    """不传 --index-url 才能让 pip 走 PIP_INDEX_URL / pip.conf / 官方源。"""
    requirements = tmp_path / "requirements-ai.txt"
    requirements.write_text("Pillow>=10.0,<12\n", encoding="utf-8")
    recorded: list[list[str]] = []
    _patch_popen(monkeypatch, dm, recorded, ["Successfully installed Pillow-10.4.0"], 0)

    assert dm._pip_install_requirements(requirements, "python_ai") is True
    assert recorded, "应调用 pip"
    assert "--index-url" not in recorded[0]
    assert dm._pip_index_args() == []


def test_pip_install_passes_mirror_only_when_explicitly_configured(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LSC_PIP_INDEX_URL", "tsinghua")
    mod = importlib.import_module("dependency_manager")
    importlib.reload(mod)

    assert mod._PIP_INDEX_URL == "https://pypi.tuna.tsinghua.edu.cn/simple"
    assert mod._pip_index_args() == [
        "--index-url",
        "https://pypi.tuna.tsinghua.edu.cn/simple",
    ]

    requirements = tmp_path / "requirements-ai.txt"
    requirements.write_text("Pillow>=10.0,<12\n", encoding="utf-8")
    recorded: list[list[str]] = []
    _patch_popen(monkeypatch, mod, recorded, ["Successfully installed Pillow-10.4.0"], 0)

    assert mod._pip_install_requirements(requirements, "python_ai") is True
    cmd = recorded[0]
    assert cmd[cmd.index("--index-url") + 1] == "https://pypi.tuna.tsinghua.edu.cn/simple"


def test_pip_install_emits_classified_failure(dm, monkeypatch, tmp_path) -> None:
    requirements = tmp_path / "requirements-ai.txt"
    requirements.write_text("Pillow>=10.0,<12\n", encoding="utf-8")
    errors: list[str] = []
    _patch_popen(
        monkeypatch,
        dm,
        [],
        ["WARNING: Retrying (Retry(total=4))", "ERROR: Read timed out."],
        1,
    )
    monkeypatch.setattr(dm, "_emit_error", lambda phase, message: errors.append(message))

    assert dm._pip_install_requirements(requirements, "python_ai") is False
    assert errors and "网络" in errors[0]
    assert "failure=network" in errors[0]


# ──────────────────────────────────────────────────────────────────────
# BUG-01：Electron 侧门禁 / 快速通道 / 降级启动接线（静态契约）
# ──────────────────────────────────────────────────────────────────────


def test_electron_gate_lists_only_core_modules() -> None:
    source = ELECTRON_MAIN.read_text(encoding="utf-8")
    required = source.split("const REQUIRED_RUNTIME_MODULES = [", 1)[1].split("]", 1)[0]
    for banned in ("'torch'", "'faster_whisper'", "'open_clip'"):
        assert banned not in required
    for kept in ("'numpy'", "'websockets'", "'psutil'"):
        assert kept in required

    optional = source.split("const OPTIONAL_AI_MODULES = [", 1)[1].split("]", 1)[0]
    for name in ("'PIL'", "'rapidocr_onnxruntime'", "'cv2'"):
        assert name in optional


def test_electron_fast_path_is_platform_aware() -> None:
    """非 Windows 上没有 ffmpeg.exe：按平台判断，否则每次启动都走慢检查。"""
    source = ELECTRON_MAIN.read_text(encoding="utf-8")
    assert "function ffmpegExecutableName()" in source
    assert "process.platform === 'win32' ? 'ffmpeg.exe' : 'ffmpeg'" in source

    core_gate = source.split("function hasCoreRuntimeFiles", 1)[1].split(
        "function missingOptionalModules", 1
    )[0]
    assert "ffmpegExecutableName()" in core_gate
    assert "'ffmpeg.exe'" not in core_gate

    marker = source.split("function hasValidDependencyMarker", 1)[1].split(
        "function writeDependencyMarker", 1
    )[0]
    # 快速通道只看核心依赖 + FFmpeg（OCR/AI 缺失不该让它失效）
    assert "hasCoreRuntimeFiles()" in marker
    assert "hasRequiredRuntimeFiles()" not in marker


def test_electron_separates_gate_from_declared_completeness() -> None:
    """all_ok（门禁）不能一个人同时当"装齐了没有"，否则可选依赖永远装不上。"""
    source = ELECTRON_MAIN.read_text(encoding="utf-8")
    startup = source.split("async function ensureDependenciesThenStartBackend", 1)[1].split(
        "app.whenReady()", 1
    )[0]
    assert "const declaredComplete = depResult.deps_complete" in startup
    assert "if (depResult.all_ok && declaredComplete)" in startup
    assert "if (depResult.all_ok) {" not in startup


def test_electron_skip_dependency_starts_backend_degraded() -> None:
    """「跳过」必须真的把后端拉起来 —— 这是 BUG-01 的核心验收项。"""
    source = ELECTRON_MAIN.read_text(encoding="utf-8")
    handler = source.split("ipcMain.handle('skip-dependency-install'", 1)[1].split(
        "// Store / 自包含包", 1
    )[0]
    assert "startBackendInDegradedMode()" in handler

    degraded = source.split("function startBackendInDegradedMode", 1)[1].split(
        "function registerDependencyIpc", 1
    )[0]
    assert "dependencyInstallSkipped = true" in degraded
    assert "spawnBackend()" in degraded
    assert "phase: 'ready'" in degraded
    assert "missingOptionalModules: missing" in degraded

    # 降级启动不得再过一遍依赖门禁
    assert "hasValidDependencyMarker" not in degraded
    assert "installDependencies(" not in degraded

    preload = ELECTRON_PRELOAD.read_text(encoding="utf-8")
    assert "skipDependencyInstall: () => ipcRenderer.invoke('skip-dependency-install')" in preload

    splash = (ROOT / "lsc-electron/src/pages/SplashScreen/index.tsx").read_text(encoding="utf-8")
    assert "skipDependencyInstall" in splash
    assert "handleSkip" in splash


def test_electron_passes_packaged_flag_to_backend() -> None:
    """BUG-10 的私网放行开关靠 LSC_PACKAGED 区分打包版。"""
    source = ELECTRON_MAIN.read_text(encoding="utf-8")
    safe_env = source.split("const safeEnv", 1)[1].split("backendProcess = spawn", 1)[0]
    assert "LSC_PACKAGED" in safe_env

    dep_env = source.split("function getDependencyEnv", 1)[1].split("function checkDependencies", 1)[0]
    assert "LSC_PACKAGED" in dep_env
