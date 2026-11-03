"""LSC 运行时依赖管理器。

负责在应用安装后检测并下载缺失的依赖：
- Python 包依赖（requirements.txt + requirements-ai.txt）
- FFmpeg / FFprobe 二进制

输出 JSON 进度行到 stdout，供 Electron 主进程解析并推送到前端。
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
import zipfile
from pathlib import Path
from types import TracebackType

_log = logging.getLogger("lsc.dependency_manager")


def _hidden_subprocess_kwargs(**extra):
    """独立脚本可用的 Windows 隐藏进程参数（不能依赖项目包导入路径）。"""
    kwargs = dict(extra)
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs.setdefault("startupinfo", startupinfo)
    return kwargs

# ──────────────────────────────────────────────────────────────────────
# 路径常量
# ──────────────────────────────────────────────────────────────────────

_HERE = Path(__file__).resolve().parent
_PROJECT_ROOT = _HERE.parent
_REQUIREMENTS_DIR = Path(os.environ.get("LSC_REQUIREMENTS_DIR", _PROJECT_ROOT))
_REQUIREMENTS_PATH = _REQUIREMENTS_DIR / "requirements.txt"
_REQUIREMENTS_AI_PATH = _REQUIREMENTS_DIR / "requirements-ai.txt"

# 运行时资源必须写入用户数据目录；安装目录在 Program Files 时不可写。
_APPDATA_DIR = Path(os.environ.get("APPDATA", _PROJECT_ROOT)) / "lsc-electron"
_RUNTIME_DIR = Path(os.environ.get("LSC_RUNTIME_DIR", _APPDATA_DIR / "runtime"))

# 打包内置的 Python 依赖目录（MSIX / 内置依赖版安装包）：
# electron-builder extraResources 将 .bundle/python-packages 放到 resources/python-packages，
# 本脚本位于 resources/python-backend/，因此 _HERE.parent 即 resources。
_BUNDLED_PACKAGES_DIR = _HERE.parent / "python-packages"


def _resolve_site_packages() -> Path:
    """优先使用打包内置的 Python 依赖目录（Store 版无需联网安装）。

    内置目录包含核心包时直接使用（只读也可运行）；否则回退到
    LSC_PYTHON_PACKAGES 指定的用户数据目录（联网下载安装版）。
    """
    try:
        if _BUNDLED_PACKAGES_DIR.is_dir() and (_BUNDLED_PACKAGES_DIR / "numpy").is_dir():
            return _BUNDLED_PACKAGES_DIR
    except OSError:
        pass
    return Path(os.environ.get("LSC_PYTHON_PACKAGES", _RUNTIME_DIR / "python-packages"))


_SITE_PACKAGES = _resolve_site_packages()
_FFMPEG_DIR = _RUNTIME_DIR / "ffmpeg"
_FFMPEG_EXE = _FFMPEG_DIR / "ffmpeg.exe"
_FFPROBE_EXE = _FFMPEG_DIR / "ffprobe.exe"
_BUNDLED_FFMPEG_DIR = Path(os.environ.get("LSC_BUNDLED_FFMPEG_DIR", ""))
_INSTALL_LOG_PATH = _APPDATA_DIR / "logs" / "dependency-install.log"

# NSIS 安装阶段直接执行本脚本，不会由 Electron 注入 PYTHONPATH。
# 让嵌入式 Python 与其启动的 pip 子进程都能发现用户目录中的运行时包。
_site_packages_text = str(_SITE_PACKAGES)
if _site_packages_text not in sys.path:
    sys.path.insert(0, _site_packages_text)
_existing_pythonpath = os.environ.get("PYTHONPATH", "")
os.environ["PYTHONPATH"] = os.pathsep.join(
    part for part in (_site_packages_text, _existing_pythonpath) if part
)

# FFmpeg 下载源：默认只走 GitHub 官方 BtbN 构建。
# 第三方加速代理（ghfast / gh-proxy）仅在显式设置 LSC_FFMPEG_ALLOW_MIRRORS=1 时启用，
# 且仍强制 SHA-256 钉死（LSC_FFMPEG_SHA256），禁止默认信任加速链。
_FFMPEG_OFFICIAL_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "latest/ffmpeg-master-latest-win64-gpl-shared.zip"
)
_FFMPEG_MIRROR_URLS = [
    "https://ghfast.top/https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "latest/ffmpeg-master-latest-win64-gpl-shared.zip",
    "https://gh-proxy.com/https://github.com/BtbN/FFmpeg-Builds/releases/download/"
    "latest/ffmpeg-master-latest-win64-gpl-shared.zip",
]


def _ffmpeg_download_urls() -> list[str]:
    """官方优先；加速代理仅 opt-in，且永远排在官方之后作为回退。"""
    urls = [_FFMPEG_OFFICIAL_URL]
    if os.environ.get("LSC_FFMPEG_ALLOW_MIRRORS", "").strip().lower() in ("1", "true", "yes"):
        urls.extend(_FFMPEG_MIRROR_URLS)
    return urls


# 兼容旧引用（单 URL）
_FFMPEG_URLS = [_FFMPEG_OFFICIAL_URL]
_FFMPEG_URL = _FFMPEG_OFFICIAL_URL

# Python 包索引：默认官方 PyPI；国内镜像需 LSC_PIP_INDEX_URL 显式指定
_PIP_INDEX_URL = os.environ.get(
    "LSC_PIP_INDEX_URL", "https://pypi.org/simple"
).strip() or "https://pypi.org/simple"

# ──────────────────────────────────────────────────────────────────────
# 进度报告
# ──────────────────────────────────────────────────────────────────────


def _emit(event: str, **kwargs: object) -> None:
    """输出一行 JSON 进度事件到 stdout。"""
    payload = {"event": event, "ts": time.time(), **kwargs}
    # 安装器的 nsExec 使用系统控制台编码（例如 GBK）。pip 输出可能包含
    # 该编码不支持的字符，使用 ASCII 转义能保证进度协议永不因编码而中断。
    line = json.dumps(payload, ensure_ascii=True)
    print(line, flush=True)
    try:
        _INSTALL_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _INSTALL_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        # 日志记录失败不能妨碍安装流程。
        pass


def _log_unhandled_exception(
    exc_type: type[BaseException],
    exc: BaseException,
    tb: TracebackType | None,
) -> None:
    """将启动级异常写入安装日志，供 NSIS 失败提示后的人工排查。"""
    try:
        _INSTALL_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _INSTALL_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write("\n--- 未处理异常 ---\n")
            traceback.print_exception(exc_type, exc, tb, file=handle)
    finally:
        sys.__excepthook__(exc_type, exc, tb)


sys.excepthook = _log_unhandled_exception


def _emit_progress(phase: str, current: int, total: int, detail: str = "") -> None:
    """输出进度事件。"""
    _emit(
        "progress",
        phase=phase,
        current=current,
        total=total,
        percent=round(current / total * 100, 1) if total > 0 else 0,
        detail=detail,
    )


def _emit_done(phase: str, success: bool, message: str = "") -> None:
    """输出阶段完成事件。"""
    _emit("done", phase=phase, success=success, message=message)


def _emit_error(phase: str, message: str, *, reason: str = "", hint: str = "") -> None:
    """输出错误事件。

    ``reason`` 是机器可读的分类码，供前端按类别给提示（BUG-01）：
    ``python_version`` / ``network`` / ``disk_space`` / ``permission`` /
    ``no_matching_distribution`` / ``unknown``。
    """
    payload: dict[str, object] = {"phase": phase, "message": message}
    if reason:
        payload["reason"] = reason
    if hint:
        payload["hint"] = hint
    _emit("error", **payload)


# ──────────────────────────────────────────────────────────────────────
# Python 版本约束（BUG-01 / D-05 / ENG-03）
# ──────────────────────────────────────────────────────────────────────

# 与 pyproject.toml 的 requires-python 必须一致。上界 3.13 的来源：
# `rapidocr-onnxruntime` 没有 3.13 的发行版，pip 会报
# "No matching distribution found" —— 用户看到的却是「请检查网络」。
PYTHON_MIN = (3, 10)

# 上界存在的前提是「某个依赖没有更高版本的发行版」时会失败得难以诊断。
# **2026-11-03 实测推翻了原计划的前提**（计划 D-05 称 rapidocr-onnxruntime
# 没有 3.13 发行版）：在 CPython 3.13.15 上 `rapidocr-onnxruntime>=1.3,<2`
# 解析到 1.4.4 并成功安装、可导入；requirements-ai.txt 的其余四项
# （Pillow / opencv-python-headless / onnxruntime）同样可导入；
# 全量 pytest 在 3.13 上 **2306 passed / 0 failed**。
# 因此不再设上界 —— 人为封顶只会把能跑的版本拒之门外。
# 若要重新引入上界，必须先有「某依赖在某个版本上确实装不上」的可复现证据，
# 并同步修改 pyproject.toml 的 requires-python（守卫测试会检查两者一致）。
PYTHON_MAX_EXCLUSIVE: tuple[int, ...] | None = None


def python_version_supported(version_info: tuple[int, ...] | None = None) -> tuple[bool, str]:
    """当前解释器是否在受支持范围内。返回 (ok, 人类可读说明)。"""
    info = tuple(version_info or sys.version_info[:3])
    cur = info[:3]
    minimum = PYTHON_MIN + (0,)
    if cur < minimum:
        return False, (
            f"当前 Python {'.'.join(map(str, cur))} 版本过低，"
            f"请使用 {PYTHON_MIN[0]}.{PYTHON_MIN[1]} 或更高版本"
        )
    if PYTHON_MAX_EXCLUSIVE is not None and cur >= PYTHON_MAX_EXCLUSIVE + (0,):
        upper_inclusive = PYTHON_MAX_EXCLUSIVE[1] - 1
        return False, (
            f"当前 Python {'.'.join(map(str, cur))} 暂不支持，"
            f"请使用 {PYTHON_MIN[0]}.{PYTHON_MIN[1]}–{PYTHON_MAX_EXCLUSIVE[0]}.{upper_inclusive}"
        )
    return True, ""


def classify_pip_failure(output: str) -> tuple[str, str]:
    """把 pip 输出归类成 (reason, 中文提示)。

    分类顺序按「用户最可能因此卡住」排列。只有全部不匹配才落到 ``unknown``，
    且此时提示里会附带原始输出尾部，便于排查。
    """
    text = (output or "").lower()

    # 版本不兼容优先判定：它的症状最容易被误读成网络问题。
    if (
        "no matching distribution" in text
        or "requires-python" in text
        or "could not find a version that satisfies" in text
    ):
        supported, why = python_version_supported()
        if not supported:
            return "python_version", why
        return (
            "no_matching_distribution",
            "依赖没有与当前 Python 版本匹配的发行版，请检查依赖清单或改用受支持的 Python 版本",
        )

    if any(k in text for k in ("no space left", "disk full", "errno 28", "磁盘空间不足", "not enough space")):
        return "disk_space", "磁盘空间不足，请清理磁盘后重试"

    if any(k in text for k in ("permission denied", "access is denied", "errno 13", "拒绝访问", "winerror 5")):
        return "permission", "没有写入权限，请检查目标目录或改用有权限的位置"

    if any(
        k in text
        for k in (
            "connection", "timed out", "timeout", "temporary failure",
            "ssl", "proxy", "failed to establish", "max retries",
            "network is unreachable", "name or service not known",
            "连接超时", "网络不可达",
        )
    ):
        return "network", "网络连接失败，请检查网络、代理或稍后重试"

    return "unknown", "依赖安装失败，请查看安装日志了解详情"


# ──────────────────────────────────────────────────────────────────────
# Python 依赖检测
# ──────────────────────────────────────────────────────────────────────

# 核心依赖（必须安装）
# 注：PySide6 已移除；原 Qt 前端组件（lsc/gui/）已删除，核心依赖不需要 Qt。
_CORE_DEPS = [
    ("numpy", "numpy"),
    ("websockets", "websockets"),
    ("psutil", "psutil"),
]

# AI 依赖（**可选**，缺省不影响录制/预览/对齐/切片/导出）
#
# 2026-11-03（BUG-01 / S-01）：删除 faster-whisper / torch / open-clip-torch。
# 实测证据：`import torch` / `import faster_whisper` / `import open_clip` 在
# lsc/ 与 python-backend/ 命中数为 0；用空占位包替换后全流程正常。它们却被打进
# 安装包、被启动门禁强制检查、首次启动自动下载约 1.5 GB。
#
# 注意：本列表仍用于「分析组件是否可用」的**信息性**检测，但**不再参与启动门禁**。
# 缺它们时后端必须以降级模式启动（见 check_all 的 core_ok / all_ok 口径）。
_AI_DEPS = [
    ("PIL", "Pillow"),
    ("rapidocr_onnxruntime", "rapidocr-onnxruntime"),
    ("cv2", "opencv-python-headless"),
]


def _is_package_importable(module_name: str) -> bool:
    """检测单个包是否可发现，避免启动时真实导入 torch/cv2 等大型模块。"""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def check_python_deps() -> dict[str, bool]:
    """检测所有 Python 依赖的安装状态。"""
    result: dict[str, bool] = {}
    for import_name, _ in _CORE_DEPS + _AI_DEPS:
        result[import_name] = _is_package_importable(import_name)
    result["onnx_accel"] = _has_windows_onnx_accel()
    return result


def check_core_deps_ok() -> bool:
    """核心依赖是否全部就绪。"""
    return all(_is_package_importable(name) for name, _ in _CORE_DEPS)


def check_ai_deps_ok() -> bool:
    """AI 依赖是否全部就绪。"""
    return (
        all(_is_package_importable(name) for name, _ in _AI_DEPS)
        and _has_windows_onnx_accel()
    )


def _has_windows_onnx_accel() -> bool:
    """Windows 必须具备 DirectML/CUDA Provider，避免持续分析静默退回 CPU。"""
    if sys.platform != "win32":
        return True
    try:
        import onnxruntime as ort

        providers = set(ort.get_available_providers())
        return bool({"DmlExecutionProvider", "CUDAExecutionProvider"} & providers)
    except (ImportError, OSError, RuntimeError):
        return False


# ──────────────────────────────────────────────────────────────────────
# Python 依赖安装
# ──────────────────────────────────────────────────────────────────────


def _get_python_exe() -> str:
    """获取当前运行的 Python 解释器路径。"""
    return sys.executable


def _ensure_pip(phase_name: str) -> bool:
    """为嵌入式 Python 安装 pip 到运行时包目录。"""
    try:
        __import__("pip")
        return True
    except ImportError:
        pass

    _SITE_PACKAGES.mkdir(parents=True, exist_ok=True)
    get_pip = Path(tempfile.gettempdir()) / "lsc-get-pip.py"
    _emit("start", phase=phase_name, message="正在初始化 pip 安装工具")
    try:
        # 嵌入式 Python 的证书库不包含部分企业/虚拟机网络的根证书。
        # 使用 PowerShell（Windows 证书库）下载引导脚本，避免 SSL 验证失败。
        get_pip_path = str(get_pip).replace("'", "''")
        download = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                (
                    "Invoke-WebRequest -UseBasicParsing "
                    "-Uri 'https://bootstrap.pypa.io/get-pip.py' "
                    f"-OutFile '{get_pip_path}'"
                ),
            ],
            **_hidden_subprocess_kwargs(
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            ),
        )
        if download.returncode != 0:
            raise OSError(download.stderr.strip() or "PowerShell 下载 get-pip.py 失败")
        completed = subprocess.run(
            [sys.executable, str(get_pip), "--target", str(_SITE_PACKAGES)],
            **_hidden_subprocess_kwargs(
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            ),
        )
    except OSError as exc:
        _emit_error(phase_name, f"安装 pip 失败: {exc}")
        return False
    finally:
        try:
            get_pip.unlink(missing_ok=True)
        except OSError:
            _log.debug("无法清理临时 get-pip 文件: %s", get_pip)

    if completed.returncode != 0:
        _emit_error(phase_name, f"安装 pip 失败: {completed.stderr[-500:]}")
        return False
    return True


def _pip_install_requirements(requirements_path: Path, phase_name: str) -> bool:
    """使用 pip 安装 requirements 文件中的依赖。

    通过解析 pip 输出估算进度。
    """
    if not requirements_path.exists():
        _emit_error(phase_name, f"requirements 文件不存在: {requirements_path}", reason="unknown")
        return False

    # 版本预检：在启动 pip 之前就把不兼容的 Python 挡下来。
    # 否则用户要等 pip 下载/解析完才看到 "No matching distribution"，
    # 而 UI 会把它误报成「请检查网络」。
    supported, version_reason = python_version_supported()
    if not supported:
        _emit_error(phase_name, version_reason, reason="python_version", hint=version_reason)
        return False

    if not _ensure_pip(phase_name):
        return False

    _SITE_PACKAGES.mkdir(parents=True, exist_ok=True)

    python_exe = _get_python_exe()
    # Windows embeddable Python 的 ._pth 配置会忽略 PYTHONPATH，
    # 因此不能使用 ``python -m pip``。显式插入运行时包目录后加载 pip。
    pip_runner = (
        "import sys;"
        f"sys.path.insert(0, {str(_SITE_PACKAGES)!r});"
        "from pip._internal.cli.main import main;"
        "raise SystemExit(main(sys.argv[1:]))"
    )
    cmd = [
        python_exe, "-c", pip_runner, "install",
        "--no-warn-script-location",
        "--use-feature=truststore",
        "--index-url", _PIP_INDEX_URL,
        "--target", str(_SITE_PACKAGES),
        "-r", str(requirements_path),
    ]

    _emit("start", phase=phase_name, message=f"开始安装 {requirements_path.name}")

    try:
        proc = subprocess.Popen(
            cmd,
            **_hidden_subprocess_kwargs(
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(_PROJECT_ROOT),
            ),
        )
    except OSError as exc:
        _emit_error(phase_name, f"启动 pip 失败: {exc}")
        return False

    if proc.stdout is None:
        # 用显式判断而非 assert：`python -O` 会整条移除 assert（CLAUDE.md §11.4）。
        _emit_error(phase_name, "pip 子进程未提供 stdout 管道，无法跟踪安装进度")
        return False
    installed_count = 0
    total_packages = _count_requirements(requirements_path)
    # 只保留末尾一段用于失败分类：pip 的真实原因（No matching distribution /
    # permission denied …）通常出现在最后几行，前面全是下载进度。
    output_tail: list[str] = []

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        # 完整保留 pip 输出。安装器环境下的最终错误通常只出现在末尾数行，
        # 不能仅记录下载进度，否则无法诊断退出码。
        _emit("log", phase=phase_name, level="info", message=line)
        output_tail.append(line)
        if len(output_tail) > 200:
            del output_tail[:100]
        # pip 安装成功时会输出 "Successfully installed ..."
        if line.startswith("Successfully installed") or "already satisfied" in line.lower():
            installed_count += 1
            _emit_progress(phase_name, installed_count, max(total_packages, 1), line)

    retcode = proc.wait()
    if retcode != 0:
        reason, hint = classify_pip_failure("\n".join(output_tail))
        _emit_error(
            phase_name,
            f"pip install 退出码 {retcode}",
            reason=reason,
            hint=hint,
        )
        return False

    _emit_done(phase_name, True, f"{requirements_path.name} 安装完成")
    return True


def _count_requirements(path: Path) -> int:
    """统计 requirements 文件中的包数量（粗略估计）。"""
    if not path.exists():
        return 0
    count = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("-"):
            count += 1
    return count


def _install_windows_directml(phase_name: str) -> bool:
    """用 DirectML 发行版替换 rapidocr 拉取的 CPU onnxruntime。

    新版 onnxruntime-directml（1.24.x）在部分旧环境 DLL 加载失败（缺系统
    DirectML 组件/VC++ 运行库较旧）→ 回退旧版 1.21.1 再校验；仍失败则
    降级 CPU onnxruntime 并返回 True（分析降速但应用可用，不阻塞安装/启动）。
    """
    if sys.platform != "win32":
        return True
    if not _ensure_pip(phase_name):
        return False

    def _remove_onnxruntime() -> None:
        # 两个发行版都提供 onnxruntime 包，必须先删除旧文件再装新版本，
        # 否则 target 模式会保留旧 DLL，最终仍只有 CPUExecutionProvider。
        for candidate in (
            _SITE_PACKAGES / "onnxruntime",
            *_SITE_PACKAGES.glob("onnxruntime-*.dist-info"),
            *_SITE_PACKAGES.glob("onnxruntime_directml-*.dist-info"),
        ):
            try:
                if candidate.is_dir():
                    shutil.rmtree(candidate, ignore_errors=True)
                elif candidate.exists():
                    candidate.unlink()
            except OSError:
                _log.warning("无法清理旧 ONNX Runtime: %s", candidate)

    def _probe_dml() -> bool:
        # 当前进程可能缓存过 CPU 模块，用独立解释器校验最终落盘结果。
        probe = (
            "import sys;"
            f"sys.path.insert(0, {str(_SITE_PACKAGES)!r});"
            "import onnxruntime as ort;"
            "p=ort.get_available_providers();"
            "print(p);"
            "raise SystemExit(0 if ('DmlExecutionProvider' in p or 'CUDAExecutionProvider' in p) else 42)"
        )
        verified = subprocess.run(
            [_get_python_exe(), "-c", probe],
            **_hidden_subprocess_kwargs(
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            ),
        )
        if verified.returncode != 0:
            _log.warning("DirectML probe failed: %s", (verified.stdout or verified.stderr)[-300:])
            return False
        _emit_progress(phase_name, 100, 100, f"推理加速已启用: {verified.stdout.strip()}")
        return True

    pip_runner = (
        "import sys;"
        f"sys.path.insert(0, {str(_SITE_PACKAGES)!r});"
        "from pip._internal.cli.main import main;"
        "raise SystemExit(main(sys.argv[1:]))"
    )

    _emit("start", phase=phase_name, message="正在启用 Windows DirectML 分析加速")
    for dml_spec in ("onnxruntime-directml>=1.18,<2", "onnxruntime-directml==1.21.1"):
        _remove_onnxruntime()
        cmd = [
            _get_python_exe(), "-c", pip_runner, "install",
            "--no-warn-script-location",
            "--use-feature=truststore",
            "--index-url", _PIP_INDEX_URL,
            "--target", str(_SITE_PACKAGES),
            "--upgrade",
            "--force-reinstall",
            dml_spec,
        ]
        completed = subprocess.run(
            cmd,
            **_hidden_subprocess_kwargs(
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(_PROJECT_ROOT),
                check=False,
            ),
        )
        if completed.returncode != 0:
            _log.warning("DirectML install failed (%s): %s", dml_spec, (completed.stdout or completed.stderr)[-300:])
            continue
        if _probe_dml():
            return True
        _log.warning("DirectML 校验失败（%s），尝试旧版", dml_spec)

    # 降级 CPU：恢复 rapidocr 可用的 CPU onnxruntime，不阻塞安装/启动
    _log.warning("DirectML 在此环境不可用，降级 CPU onnxruntime（分析将运行在 CPU）")
    _remove_onnxruntime()
    cmd = [
        _get_python_exe(), "-c", pip_runner, "install",
        "--no-warn-script-location",
        "--use-feature=truststore",
        "--index-url", _PIP_INDEX_URL,
        "--target", str(_SITE_PACKAGES),
        "onnxruntime>=1.18,<2",
    ]
    subprocess.run(
        cmd,
        **_hidden_subprocess_kwargs(
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(_PROJECT_ROOT),
            check=False,
        ),
    )
    _emit_progress(phase_name, 100, 100, "DirectML 不可用，已降级 CPU 推理")
    return True


def install_python_deps(include_ai: bool = True) -> bool:
    """安装 Python 依赖。

    Store / 内置依赖版：打包内置目录已就绪时直接使用，不发起任何联网安装
    （符合 Microsoft Store 政策 10.2.5：产品不得在运行时下载安装其他软件）。
    """
    # 打包内置核心依赖：直接使用，跳过联网安装
    if _is_package_importable("numpy") and _SITE_PACKAGES == _BUNDLED_PACKAGES_DIR:
        _emit_done("python_core", True, "使用打包内置依赖，无需联网安装")

        # AI 依赖：内置版打包时已装好（含 DirectML），直接确认
        if include_ai and _REQUIREMENTS_AI_PATH.exists():
            ai_modules_ready = all(
                _is_package_importable(name)
                for name, _ in _AI_DEPS
            )
            if ai_modules_ready:
                _emit_done("python_ai", True, "打包内置 AI 依赖已就绪")
                if not _has_windows_onnx_accel():
                    _log.warning("打包内置 onnxruntime 未启用 DirectML/CUDA，分析将运行在 CPU")
                return True
            _log.warning("打包内置目录缺少 AI 依赖，回退到联网安装路径")
        else:
            return True

    # 核心依赖
    if check_core_deps_ok():
        _emit_done("python_core", True, "核心依赖已存在，跳过重复安装")
    elif not _pip_install_requirements(_REQUIREMENTS_PATH, "python_core"):
        return False

    # AI 依赖（**可选**）：失败不得阻断核心功能启动（BUG-01）。
    # 返回 True 但通过 _emit_done(success=False) 让 UI 知道分析组件不可用。
    if include_ai and _REQUIREMENTS_AI_PATH.exists():
        ai_modules_ready = all(
            _is_package_importable(name)
            for name, _ in _AI_DEPS
        )
        ai_ok = True
        if ai_modules_ready:
            _emit_done("python_ai", True, "AI 基础依赖已存在，仅检查推理加速")
        else:
            ai_ok = _pip_install_requirements(_REQUIREMENTS_AI_PATH, "python_ai")
        if ai_ok and not _has_windows_onnx_accel():
            ai_ok = _install_windows_directml("python_ai")
        if not ai_ok:
            # 关键：这里**不再** return False。核心依赖已就绪，后端必须能起来，
            # 只是分析功能显示「未安装」。
            _emit_done("python_ai", False, "AI 分析组件未安装；核心功能可正常使用")
            _log.warning("AI 组件安装失败，以降级模式继续（核心功能不受影响）")

    return True


# ──────────────────────────────────────────────────────────────────────
# FFmpeg 下载
# ──────────────────────────────────────────────────────────────────────


def check_ffmpeg_ok() -> bool:
    """检测 FFmpeg 是否可用。"""
    # 1. 检查打包内目录
    if _FFMPEG_EXE.exists() and _FFPROBE_EXE.exists():
        return True
    # 2. 检查随单文件安装包携带的离线 FFmpeg
    if _BUNDLED_FFMPEG_DIR and (_BUNDLED_FFMPEG_DIR / "ffmpeg.exe").exists() and (
        _BUNDLED_FFMPEG_DIR / "ffprobe.exe"
    ).exists():
        return True
    # 3. 检查系统 PATH
    return bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))


def download_ffmpeg() -> bool:
    """下载并解压 FFmpeg。"""
    phase = "ffmpeg"

    if check_ffmpeg_ok():
        _emit_done(phase, True, "FFmpeg 已存在，跳过下载")
        return True

    _emit("start", phase=phase, message="开始下载 FFmpeg")

    tmp_dir = Path(tempfile.mkdtemp(prefix="lsc_ffmpeg_"))
    zip_path = tmp_dir / "ffmpeg.zip"

    try:
        # 下载（镜像回退链）
        _emit_progress(phase, 0, 100, "正在下载 FFmpeg...")

        def _progress_hook(block_num: int, block_size: int, total_size: int) -> None:
            if total_size > 0:
                percent = min(block_num * block_size / total_size * 100, 99)
                _emit_progress(phase, int(percent), 100, f"下载中... {percent:.0f}%")

        last_error: Exception | None = None
        for url in _ffmpeg_download_urls():
            try:
                urllib.request.urlretrieve(url, zip_path, reporthook=_progress_hook)
                if zip_path.stat().st_size > 1024 * 1024:  # 至少 1MB，过滤错误页
                    break
                last_error = RuntimeError(f"下载内容过小: {zip_path.stat().st_size} bytes")
                zip_path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                _emit_progress(phase, 0, 100, f"镜像不可用，尝试下一个源: {url}")
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError:
                    pass
        else:
            raise RuntimeError(f"全部下载源失败: {last_error}")

        # 计算并校验 SHA-256 摘要（默认强制；LSC_FFMPEG_SHA256 钉死具体产物）
        import hashlib
        hasher = hashlib.sha256()
        with open(zip_path, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        calc_sha256 = hasher.hexdigest()
        expected_sha256 = os.environ.get("LSC_FFMPEG_SHA256", "").strip().lower()
        allow_unverified = os.environ.get("LSC_ALLOW_UNVERIFIED_FFMPEG", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if expected_sha256:
            if calc_sha256.lower() != expected_sha256:
                raise RuntimeError(
                    f"FFmpeg SHA-256 校验失败: 期望 {expected_sha256}, 实际 {calc_sha256}"
                )
        elif not allow_unverified:
            raise RuntimeError(
                "拒绝安装未钉死哈希的 FFmpeg：请设置 LSC_FFMPEG_SHA256"
                "（或调试环境设 LSC_ALLOW_UNVERIFIED_FFMPEG=1 跳过）"
            )

        if expected_sha256:
            _emit_progress(phase, 99, 100, f"校验成功 ({calc_sha256[:12]}...)，正在安全解压...")
        else:
            _emit_progress(
                phase, 99, 100,
                f"未校验哈希（LSC_ALLOW_UNVERIFIED_FFMPEG）({calc_sha256[:12]}...)，正在安全解压...",
            )

        # 安全解压（防御 Zip Slip 路径穿越漏洞）
        extracted_root = (tmp_dir / "extracted").resolve()
        extracted_root.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                member_path = (extracted_root / member.filename).resolve()
                try:
                    member_path.relative_to(extracted_root)
                except ValueError as err:
                    raise RuntimeError(
                        f"Zip Slip 安全告警：非法文件路径 {member.filename}"
                    ) from err
            zf.extractall(extracted_root)

        # 查找 bin 目录
        extracted_root = tmp_dir / "extracted"
        bin_dir = None
        for d in extracted_root.rglob("bin"):
            if (d / "ffmpeg.exe").exists():
                bin_dir = d
                break

        if not bin_dir:
            _emit_error(phase, "FFmpeg 压缩包结构异常，未找到 bin/ffmpeg.exe")
            return False

        # 复制到目标目录
        _FFMPEG_DIR.mkdir(parents=True, exist_ok=True)
        for name in ("ffmpeg.exe", "ffprobe.exe"):
            src = bin_dir / name
            if src.exists():
                shutil.copy2(src, _FFMPEG_DIR / name)

        # 复制 DLL（shared build 需要）
        for dll in bin_dir.glob("*.dll"):
            shutil.copy2(dll, _FFMPEG_DIR / dll.name)

        _emit_progress(phase, 100, 100, "FFmpeg 安装完成")
        _emit_done(phase, True, f"FFmpeg 已安装到 {_FFMPEG_DIR}")
        return True

    except Exception as exc:
        _emit_error(phase, f"FFmpeg 下载失败: {exc}")
        return False
    finally:
        # 清理临时文件
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception as exc:
            # ignore_errors 下 rmtree 正常不抛；真抛了说明环境异常，留痕
            _log.debug("ffmpeg tmp cleanup failed %s: %s", tmp_dir, exc)


# ──────────────────────────────────────────────────────────────────────
# 主流程
# ──────────────────────────────────────────────────────────────────────


def check_all() -> dict:
    """检测所有依赖状态，返回结构化结果。

    **启动门禁口径（BUG-01）**：`all_ok` 只要求「核心 Python 依赖 + FFmpeg」。
    AI/OCR 组件是可选功能，缺失时后端必须以**降级模式**启动 —— 录制、预览、
    对齐、切片、导出全部可用，只有分析功能不可用并在 UI 上显示「未安装」。

    旧口径是 `core_ok and ai_ok and ffmpeg_ok`，于是缺 AI 包会拦住整个后端启动，
    用户点「跳过（部分功能不可用）」后拿到的实际是「全部功能不可用」。
    `ai_ok` 仍照常返回，供 UI 显示分析组件状态。
    """
    py_status = check_python_deps()
    ffmpeg_ok = check_ffmpeg_ok()

    core_ok = all(py_status.get(name, False) for name, _ in _CORE_DEPS)
    ai_ok = (
        all(py_status.get(name, False) for name, _ in _AI_DEPS)
        and py_status.get("onnx_accel", False)
    )

    return {
        "python": py_status,
        "core_ok": core_ok,
        "ai_ok": ai_ok,
        "ffmpeg_ok": ffmpeg_ok,
        # 启动门禁：AI 组件**不在**其中。
        "all_ok": core_ok and ffmpeg_ok,
        "ai_optional": True,
    }


def install_all(include_ai: bool = True) -> bool:
    """安装所有缺失的依赖。"""
    _emit("start", phase="all", message="开始依赖安装流程")

    # 1. Python 核心依赖
    if not install_python_deps(include_ai=include_ai):
        _emit_error("all", "Python 依赖安装失败")
        return False

    # 2. FFmpeg
    if not download_ffmpeg():
        _emit_error("all", "FFmpeg 安装失败")
        return False

    _emit_done("all", True, "所有依赖安装完成")
    return True


# ──────────────────────────────────────────────────────────────────────
# CLI 入口
# ──────────────────────────────────────────────────────────────────────


def main(argv: list[str]) -> int:
    """CLI 入口。

    用法:
        python dependency_manager.py check     # 检测依赖状态
        python dependency_manager.py install   # 安装所有依赖
        python dependency_manager.py install --no-ai  # 不安装 AI 依赖
    """
    if len(argv) < 2:
        print("用法: python dependency_manager.py [check|install]", file=sys.stderr)
        return 1

    command = argv[1]

    if command == "check":
        result = check_all()
        _emit("result", **result)
        return 0 if result["all_ok"] else 2

    if command == "install":
        include_ai = "--no-ai" not in argv
        success = install_all(include_ai=include_ai)
        return 0 if success else 1

    _emit_error("cli", f"未知命令: {command}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
