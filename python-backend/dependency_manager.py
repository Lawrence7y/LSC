"""LSC 运行时依赖管理器。

负责在应用安装后检测并下载缺失的依赖：
- Python 包依赖（requirements.txt + requirements-ai.txt）
- FFmpeg / FFprobe 二进制

输出 JSON 进度行到 stdout，供 Electron 主进程解析并推送到前端。
"""
from __future__ import annotations

import collections
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
import zipfile
from collections.abc import Sequence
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


def _default_user_packages_dir() -> Path:
    """联网安装版写入的依赖目录（用户数据目录，永远可写）。"""
    return Path(os.environ.get("LSC_PYTHON_PACKAGES", _RUNTIME_DIR / "python-packages"))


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
    return _default_user_packages_dir()


_SITE_PACKAGES = _resolve_site_packages()
_FFMPEG_DIR = _RUNTIME_DIR / "ffmpeg"
_FFMPEG_EXE = _FFMPEG_DIR / "ffmpeg.exe"
_FFPROBE_EXE = _FFMPEG_DIR / "ffprobe.exe"
_BUNDLED_FFMPEG_DIR = Path(os.environ.get("LSC_BUNDLED_FFMPEG_DIR", ""))
_INSTALL_LOG_PATH = _APPDATA_DIR / "logs" / "dependency-install.log"


def _is_writable_dir(path: Path) -> bool:
    """目录是否可写（在 Windows 上 `os.access` 不靠谱，直接探写一次）。"""
    probe = path / ".lsc-write-probe"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe.write_text("probe", encoding="utf-8")
    except OSError:
        return False
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            _log.debug("无法清理写入探针: %s", probe)
    return True


def _switch_to_writable_site_packages() -> bool:
    r"""内置依赖目录只读时，把安装目标切到用户数据目录。

    场景：用户把应用装到了 `Program Files`，`resources/python-packages` 对
    当前用户只读 —— 在那里 `pip install` 只会得到 PermissionError，用户看到
    的就是「依赖装不上」。内置目录只负责「可运行」，写入一律退回可写的
    `%APPDATA%\lsc-electron\runtime\python-packages`。

    返回 True 表示已切到可写目录。
    """
    global _SITE_PACKAGES
    if _SITE_PACKAGES != _BUNDLED_PACKAGES_DIR:
        return True
    if _is_writable_dir(_BUNDLED_PACKAGES_DIR):
        return True
    fallback = _default_user_packages_dir()
    if not _is_writable_dir(fallback):
        _log.warning("内置依赖目录与用户目录均不可写: %s / %s", _BUNDLED_PACKAGES_DIR, fallback)
        return False
    _log.warning(
        "内置依赖目录只读（%s），安装目标改为可写目录: %s", _BUNDLED_PACKAGES_DIR, fallback
    )
    _SITE_PACKAGES = fallback
    fallback_text = str(fallback)
    if fallback_text not in sys.path:
        sys.path.insert(0, fallback_text)
    return True


# NSIS 安装阶段直接执行本脚本，不会由 Electron 注入 PYTHONPATH。
# 让嵌入式 Python 与其启动的 pip 子进程都能发现用户目录中的运行时包。
#
# 这里**只能**用 `sys.path.insert`，不能靠 `os.environ["PYTHONPATH"]`：
# 嵌入式 Python 只要存在 `pythonXY._pth` 就进入 **isolated 模式**，该模式下
# `PYTHONPATH`（以及注册表/pth 之外的一切路径来源）都被忽略 —— 旧实现那行
# `os.environ["PYTHONPATH"] = ...` 是彻底无效的死代码，会让人误以为子进程
# 已经能看见运行时包。真正需要生效的路径一律显式插进 `sys.path`（子进程则
# 在 `-c` 引导串里自己 insert）。
_site_packages_text = str(_SITE_PACKAGES)
if _site_packages_text not in sys.path:
    sys.path.insert(0, _site_packages_text)

# FFmpeg 下载源：默认只走 GitHub 官方 BtbN 构建。
# 第三方加速代理（ghfast / gh-proxy）仅在显式设置 LSC_FFMPEG_ALLOW_MIRRORS=1 时启用，
# 且仍强制 SHA-256 钉死（LSC_FFMPEG_SHA256），禁止默认信任加速链。
_PINNED_SHA256_FILENAME = "ffmpeg.sha256"
_SHA256_HEX_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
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


def _pinned_sha256_file_candidates() -> list[Path]:
    """钉死哈希文件的候选路径（按优先级）。

    不要直接用 `_BUNDLED_FFMPEG_DIR`：它在未设环境变量时是 `Path("")`，
    追加文件名会得到一个**相对当前工作目录**的路径，等于把 cwd 里的同名
    文件当成信任根。因此这里只看环境变量的原始值。
    """
    candidates: list[Path] = []
    explicit = os.environ.get("LSC_FFMPEG_SHA256_FILE", "").strip()
    if explicit:
        candidates.append(Path(explicit))
    bundled_raw = os.environ.get("LSC_BUNDLED_FFMPEG_DIR", "").strip()
    if bundled_raw:
        candidates.append(Path(bundled_raw) / _PINNED_SHA256_FILENAME)
    # resources_root：本脚本位于 resources/python-backend/
    candidates.append(_HERE.parent / _PINNED_SHA256_FILENAME)
    return candidates


def _read_pinned_ffmpeg_sha256() -> str:
    """读取钉死的 FFmpeg zip SHA-256（P0-2 死锁修复）。

    旧实现只认 `LSC_FFMPEG_SHA256` 环境变量：没人设它就永远拒绝下载，
    「拒绝安装未钉死哈希的 FFmpeg」于是把一个安全策略变成了功能死锁。
    现在额外支持随包/随仓库下发的 `ffmpeg.sha256`（prep-bundle 下载完
    就会把它写到 `.bundle/ffmpeg/ffmpeg.sha256`）。环境变量仍保持最高
    优先级，其次 `LSC_FFMPEG_SHA256_FILE`，最后两个内置位置。

    找不到、或文件里没有合法的 64 位十六进制时返回空字符串，调用方
    继续走「拒绝未验证下载」的旧口径。
    """
    for path in _pinned_sha256_file_candidates():
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _log.debug("读取 FFmpeg 钉死哈希失败 %s: %s", path, exc)
            continue
        match = _SHA256_HEX_RE.search(text)
        if match:
            return match.group(0).lower()
        _log.warning("忽略无效的 FFmpeg 钉死哈希文件（无 64 位十六进制）: %s", path)
    return ""


# 兼容旧引用（单 URL）
_FFMPEG_URLS = [_FFMPEG_OFFICIAL_URL]
_FFMPEG_URL = _FFMPEG_OFFICIAL_URL

# Python 包索引（ENG-04）：默认**不向 pip 指定**索引，由 pip 自己按
# 「命令行 > 环境变量 PIP_INDEX_URL > pip.conf > 官方 PyPI」的顺序解析 ——
# 这样用户自己的 pip.conf / PIP_INDEX_URL 会被尊重（旧实现硬编码清华镜像，
# 把用户的配置整个盖掉）。
# 只有显式设置 LSC_PIP_INDEX_URL（设置页「国内镜像」开关的落地值）时才覆盖，
# 且那时把覆盖值交给 pip 命令行（命令行优先级最高，覆盖 pip.conf）。
_OFFICIAL_PYPI_URL = "https://pypi.org/simple"

# 「可选国内镜像」预设：LSC_PIP_INDEX_URL 可直接写预设别名，避免各调用点各写一份 URL。
_PIP_MIRROR_PRESETS = {
    "tsinghua": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "aliyun": "https://mirrors.aliyun.com/pypi/simple",
    "ustc": "https://pypi.mirrors.ustc.edu.cn/simple",
}


def _resolve_pip_index_override(raw: str) -> str:
    """把 LSC_PIP_INDEX_URL 解析为 URL；支持预设别名（tsinghua/aliyun/ustc）。"""
    value = (raw or "").strip()
    if not value:
        return ""
    return _PIP_MIRROR_PRESETS.get(value.lower(), value)


_PIP_INDEX_OVERRIDE = _resolve_pip_index_override(os.environ.get("LSC_PIP_INDEX_URL", ""))

# 兼容旧引用：表示「当前生效的索引」，未显式配置时即官方 PyPI 默认值。
_PIP_INDEX_URL = _PIP_INDEX_OVERRIDE or _OFFICIAL_PYPI_URL


def _pip_index_args() -> list[str]:
    """仅当用户显式配置镜像时才传 --index-url。

    不传时 pip 会走 PIP_INDEX_URL / pip.conf / 官方源，用户的配置得以保留。
    """
    return ["--index-url", _PIP_INDEX_OVERRIDE] if _PIP_INDEX_OVERRIDE else []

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


def _emit_error(phase: str, message: str) -> None:
    """输出错误事件。"""
    _emit("error", phase=phase, message=message)


# ──────────────────────────────────────────────────────────────────────
# Python 依赖检测
# ──────────────────────────────────────────────────────────────────────

# 核心依赖（**启动门禁**：缺失会拦住后端启动）
# 注：PySide6 已移除；原 Qt 前端组件（lsc/gui/）已删除，核心依赖不需要 Qt。
_CORE_DEPS = [
    ("numpy", "numpy"),
    ("websockets", "websockets"),
    ("psutil", "psutil"),
]

# OCR / AI 分析依赖（**可选**：不进启动门禁）
# S-01（2026-10-19）：删除 faster_whisper / torch / open_clip —— 运行时代码零 import，
# 却曾被 all(...) 当成启动门禁，缺这三个包时后端**根本不启动**（全功能不可用）。
# 保留的三个是 OCR 真正用到的（lsc/analyzer/ocr_detector.py 等按需 import 且已做
# ImportError 降级），缺失时后端以降级模式启动，UI 显示「未安装」。
_AI_DEPS = [
    ("PIL", "Pillow"),
    ("rapidocr_onnxruntime", "rapidocr-onnxruntime"),
    ("cv2", "opencv-python-headless"),
]

# 解释器版本窗口（D-05 / ENG-03），与 pyproject.toml 的 requires-python 同源。
# 上界存在的理由：rapidocr-onnxruntime 目前没有 3.13 发行版，3.13 上安装必然失败。
_SUPPORTED_PYTHON_MIN = (3, 10)
_SUPPORTED_PYTHON_MAX_EXCLUSIVE = (3, 13)


def _version_tuple(version_info: Sequence[int] | None) -> tuple[int, ...]:
    """归一化版本输入：None 表示取当前解释器。

    当前解释器走 major/minor/micro 三个属性而不是迭代 sys.version_info ——
    mypy 把后者建模成专用类型，直接迭代会被判为不可迭代。
    """
    if version_info is not None:
        return tuple(version_info)
    current = sys.version_info
    return (current.major, current.minor, current.micro)


def _format_python_version(version_info: Sequence[int] | None = None) -> str:
    """把 sys.version_info 渲染成 "3.12.10" 形式。"""
    return ".".join(str(part) for part in _version_tuple(version_info)[:3])


def python_version_supported(version_info: Sequence[int] | None = None) -> bool:
    """当前解释器是否在支持窗口内（默认取 sys.version_info）。"""
    return _SUPPORTED_PYTHON_MIN <= _version_tuple(version_info)[:2] < _SUPPORTED_PYTHON_MAX_EXCLUSIVE


def python_version_error_message(version_info: Sequence[int] | None = None) -> str:
    """版本不兼容时的**明确**提示（BUG-01：不能再笼统说「请检查网络」）。"""
    low = f"{_SUPPORTED_PYTHON_MIN[0]}.{_SUPPORTED_PYTHON_MIN[1]}"
    high = f"{_SUPPORTED_PYTHON_MAX_EXCLUSIVE[0]}.{_SUPPORTED_PYTHON_MAX_EXCLUSIVE[1] - 1}"
    current = _format_python_version(version_info)
    return f"当前 Python {current} 暂不支持，请使用 {low}–{high}"


# pip 失败分类（BUG-01 / UI-19）：不同原因给不同提示。
# 顺序有语义，不要随意重排：
#   1) 显式版本不兼容关键词先判（pip 会打 Requires-Python / requires a different Python）；
#   2) 网络关键词必须排在「Could not find a version that satisfies」**之前** —— 索引不可达时
#      pip 同样会打这句话，若先判兼容性会把断网误报成「版本不兼容」；
#   3) 无网络特征时才用通用兼容性关键词兜底。
_FAILURE_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "incompatible",
        (
            "requires-python",
            "requires a different python",
            "require a different python version",
            "requires a different python version",
        ),
    ),
    (
        "network",
        (
            "read timed out",
            "connecttimeout",
            "connection reset",
            "connection aborted",
            "connection refused",
            "failed to establish a new connection",
            "temporary failure in name resolution",
            "name or service not known",
            "getaddrinfo failed",
            "nodename nor servname",
            "certificate verify failed",
            "sslerror",
            "proxyerror",
            "winerror 10054",
            "winerror 10060",
            "network is unreachable",
            "could not fetch url",
            "timed out",
        ),
    ),
    ("incompatible", ("no matching distribution", "could not find a version that satisfies")),
    (
        "disk_space",
        (
            "no space left on device",
            "errno 28",
            "winerror 112",
            "not enough space on the disk",
            "disk quota exceeded",
        ),
    ),
    (
        "permission",
        (
            "permission denied",
            "errno 13",
            "winerror 5",
            "access is denied",
            "read-only file system",
        ),
    ),
)

_FAILURE_MESSAGES = {
    "network": "依赖下载失败：网络连接超时或被阻断，请检查网络或代理后重试",
    "incompatible": "依赖与当前 Python 版本不兼容，请改用 Python 3.10–3.12",
    "disk_space": "依赖安装失败：磁盘空间不足，请清理磁盘后重试",
    "permission": "依赖安装失败：没有写入权限，请检查杀毒软件或安装目录权限后重试",
    "unknown": "依赖安装失败，请重试或查看依赖安装日志",
}


def classify_pip_failure(output: str) -> str:
    """把 pip 输出归类：network / incompatible / disk_space / permission / unknown。"""
    text = (output or "").lower()
    for kind, needles in _FAILURE_HINTS:
        if any(needle in text for needle in needles):
            return kind
    return "unknown"


def describe_pip_failure(kind: str) -> str:
    """失败类型 → 面向用户的中文提示（UI-19）。"""
    return _FAILURE_MESSAGES.get(kind, _FAILURE_MESSAGES["unknown"])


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
        _emit_error(phase_name, f"requirements 文件不存在: {requirements_path}")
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
        # ENG-04：只有用户显式配置镜像时才覆盖索引；否则交给 pip 解析
        # PIP_INDEX_URL / pip.conf / 官方源。
        *_pip_index_args(),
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
    # 只留尾部若干行用于失败分类：pip 的致命原因总在最后几行，全量留存会
    # 让 10 分钟的安装日志常驻内存（这里只要分类，不要归档）。
    tail: collections.deque[str] = collections.deque(maxlen=120)

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        tail.append(line)
        # 完整保留 pip 输出。安装器环境下的最终错误通常只出现在末尾数行，
        # 不能仅记录下载进度，否则无法诊断退出码。
        _emit("log", phase=phase_name, level="info", message=line)
        # pip 安装成功时会输出 "Successfully installed ..."
        if line.startswith("Successfully installed") or "already satisfied" in line.lower():
            installed_count += 1
            _emit_progress(phase_name, installed_count, max(total_packages, 1), line)

    retcode = proc.wait()
    if retcode != 0:
        # BUG-01 / UI-19：按原因分类后再给提示，不再一律「请检查网络」。
        failure = classify_pip_failure("\n".join(tail))
        _emit_error(
            phase_name,
            f"{describe_pip_failure(failure)}（failure={failure}, pip 退出码 {retcode}）",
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
            *_pip_index_args(),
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
        # ENG-04：不得硬编码 pypi.org —— 必须与主安装路径同口径，尊重用户的
        # PIP_INDEX_URL / pip.conf / LSC_PIP_INDEX_URL。旧实现写死官方源，
        # 让「国内镜像」设置在这条降级路径上失效（直连 pypi.org 直接超时）。
        *_pip_index_args(),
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
    # D-05 / ENG-03：解释器不在支持窗口内时**不发起**注定失败的下载，
    # 并给出明确提示（旧实现会先跑几分钟 pip，最后报「请检查网络」）。
    if not python_version_supported():
        _emit_error("python_core", python_version_error_message())
        return False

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
            # 内置目录可能是只读的（装在 Program Files）：不切目标就会在
            # resources/python-packages 上 pip install 到 PermissionError。
            if not _switch_to_writable_site_packages():
                _emit_error(
                    "python_ai",
                    f"内置依赖目录与用户目录均不可写，无法安装 OCR/AI 依赖: {_SITE_PACKAGES}",
                )
                return False
        else:
            return True

    # 核心依赖
    if check_core_deps_ok():
        _emit_done("python_core", True, "核心依赖已存在，跳过重复安装")
    elif not _pip_install_requirements(_REQUIREMENTS_PATH, "python_core"):
        return False

    # OCR / AI 分析依赖（可选；失败不改变"核心可用"这一结论）
    if include_ai and _REQUIREMENTS_AI_PATH.exists():
        ai_modules_ready = all(
            _is_package_importable(name)
            for name, _ in _AI_DEPS
        )
        if ai_modules_ready:
            _emit_done("python_ai", True, "OCR/AI 基础依赖已存在，仅检查推理加速")
        elif not _pip_install_requirements(_REQUIREMENTS_AI_PATH, "python_ai"):
            return False
        if not _has_windows_onnx_accel() and not _install_windows_directml("python_ai"):
            return False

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

        # 计算并校验 SHA-256 摘要（默认强制）：LSC_FFMPEG_SHA256 环境变量最高
        # 优先级，其次随包下发的 ffmpeg.sha256 钉死文件。
        import hashlib
        hasher = hashlib.sha256()
        with open(zip_path, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        calc_sha256 = hasher.hexdigest()
        expected_sha256 = (
            os.environ.get("LSC_FFMPEG_SHA256", "").strip().lower()
            or _read_pinned_ffmpeg_sha256()
        )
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

    BUG-01：启动门禁 = 解释器版本 + 核心依赖 + FFmpeg。
    OCR/AI 包（ai_ok / python 里的 PIL、rapidocr_onnxruntime、cv2）只作为
    「哪些功能可用」的信息上报，缺失时后端以降级模式启动，不再拦住启动。
    """
    py_status = check_python_deps()
    ffmpeg_ok = check_ffmpeg_ok()
    python_version_ok = python_version_supported()

    core_ok = all(py_status.get(name, False) for name, _ in _CORE_DEPS)
    ai_ok = (
        all(py_status.get(name, False) for name, _ in _AI_DEPS)
        and py_status.get("onnx_accel", False)
    )

    return {
        "python": py_status,
        "core_ok": core_ok,
        # ai_ok 仅供参考（UI 显示「未安装」），**不参与** all_ok。
        "ai_ok": ai_ok,
        "python_version_ok": python_version_ok,
        "python_version": _format_python_version(),
        "ffmpeg_ok": ffmpeg_ok,
        # all_ok 是**启动门禁**（版本 + 核心 + FFmpeg）：它回答"缺依赖时后端能不能起来"。
        "all_ok": python_version_ok and core_ok and ffmpeg_ok,
        # deps_complete 是"声明的依赖是否装齐"（含可选 OCR/AI）：它回答"还要不要进安装界面"。
        # 两者必须分开 —— 只留 all_ok 会让"门禁通过 + OCR 缺失"的新机器直接跳过安装，
        # 于是可选依赖永远不会被装上。
        "deps_complete": core_ok and ai_ok and ffmpeg_ok,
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
