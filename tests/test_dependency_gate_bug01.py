"""BUG-01：启动依赖门禁、Python 版本约束与安装失败分类。

对应《LSC 优化计划与清单》PR-1.3。三条要守住的不变量：

1. **AI 组件不参与启动门禁** —— 缺 OCR/AI 包时后端必须能以降级模式启动，
   否则「跳过（部分功能不可用）」实际是「全部功能不可用」。
2. **Python 版本不兼容要在启动 pip 之前被识别** —— 否则用户等半天看到
   ``No matching distribution``，再被 UI 误导成「请检查网络」反复重试。
3. **失败原因可分类** —— 网络 / 版本 / 磁盘 / 权限各自给出可行动的提示。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_dependency_manager():
    module_path = ROOT / "python-backend" / "dependency_manager.py"
    spec = importlib.util.spec_from_file_location("lsc_dependency_manager_bug01", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── 1. 已删除的 AI 依赖 ─────────────────────────────────────────────


def test_removed_ai_packages_are_not_required() -> None:
    """torch / faster-whisper / open-clip 不得再出现在任何依赖清单里。

    证据基础：运行时 `import torch|faster_whisper|open_clip` 命中数为 0。
    只检查**非注释**的依赖行，注释里保留的历史说明不算。
    """
    dm = _load_dependency_manager()
    modules = {name for name, _ in dm._CORE_DEPS + dm._AI_DEPS}

    for gone in ("torch", "faster_whisper", "open_clip"):
        assert gone not in modules, f"{gone} 仍被登记为依赖"

    for name in ("requirements.txt", "requirements-ai.txt"):
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        active = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
        for gone in ("torch", "faster-whisper", "faster_whisper", "open-clip-torch", "open_clip"):
            assert not any(ln.lower().startswith(gone) for ln in active), (
                f"{gone} 仍在 {name} 的依赖行中: {active}"
            )


# ── 2. 启动门禁不含 AI ──────────────────────────────────────────────


def test_all_ok_ignores_missing_ai_components(monkeypatch) -> None:
    """核心 + FFmpeg 就绪时，AI 缺失不得让 all_ok 为 False。"""
    dm = _load_dependency_manager()
    monkeypatch.setattr(dm, "check_python_deps", lambda: {
        "numpy": True, "websockets": True, "psutil": True,
        "PIL": False, "rapidocr_onnxruntime": False, "cv2": False,
        "onnx_accel": False,
    })
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: True)

    result = dm.check_all()

    assert result["core_ok"] is True
    assert result["ai_ok"] is False, "ai_ok 仍应如实反映分析组件状态"
    assert result["all_ok"] is True, "AI 缺失不应阻断启动门禁"
    assert result["ai_optional"] is True


def test_all_ok_still_requires_core_and_ffmpeg(monkeypatch) -> None:
    """门禁放宽的只是 AI；核心依赖或 FFmpeg 缺失仍必须拦住。"""
    dm = _load_dependency_manager()
    monkeypatch.setattr(dm, "check_python_deps", lambda: {
        "numpy": True, "websockets": False, "psutil": True, "onnx_accel": True,
    })
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: True)
    assert dm.check_all()["all_ok"] is False

    monkeypatch.setattr(dm, "check_python_deps", lambda: {
        "numpy": True, "websockets": True, "psutil": True, "onnx_accel": True,
    })
    monkeypatch.setattr(dm, "check_ffmpeg_ok", lambda: False)
    assert dm.check_all()["all_ok"] is False


# ── 3. Python 版本约束 ─────────────────────────────────────────────


@pytest.mark.parametrize("version,expected_ok", [
    ((3, 10, 0), True),
    ((3, 12, 10), True),
    ((3, 13, 15), True),   # 2026-11-03 实测可用：依赖全装、全量测试通过
    ((3, 14, 4), True),
    ((3, 9, 18), False),
])
def test_python_version_supported(version, expected_ok) -> None:
    dm = _load_dependency_manager()
    ok, message = dm.python_version_supported(version)
    assert ok is expected_ok
    assert (message == "") is expected_ok
    if not expected_ok:
        assert "3.10" in message, message


def test_pyproject_requires_python_matches_runtime_guard() -> None:
    """pyproject 的 requires-python 必须与运行时守卫一致。

    两处不一致时，pip 会接受一个运行时守卫会拒绝的解释器（或反之）。
    上界为 ``None`` 表示刻意不设上界，此时 pyproject 也不得出现 ``<3.x``。
    """
    dm = _load_dependency_manager()
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    lower = f">={dm.PYTHON_MIN[0]}.{dm.PYTHON_MIN[1]}"
    assert lower in pyproject, f"pyproject 缺少下界 {lower}"

    if dm.PYTHON_MAX_EXCLUSIVE is None:
        requires_line = next(
            (ln for ln in pyproject.splitlines() if ln.strip().startswith("requires-python")),
            "",
        )
        assert "<" not in requires_line, f"运行时无上界，pyproject 却有: {requires_line}"
    else:
        upper = f"<{dm.PYTHON_MAX_EXCLUSIVE[0]}.{dm.PYTHON_MAX_EXCLUSIVE[1]}"
        assert upper in pyproject, f"pyproject 缺少上界 {upper}"


def test_pip_install_refuses_unsupported_python_before_spawning(monkeypatch, tmp_path) -> None:
    """版本不兼容时不得启动 pip 子进程，且 reason 必须是 python_version。"""
    dm = _load_dependency_manager()
    req = tmp_path / "requirements.txt"
    req.write_text("numpy\n", encoding="utf-8")

    events: list[dict] = []
    monkeypatch.setattr(dm, "_emit", lambda event, **kw: events.append({"event": event, **kw}))
    monkeypatch.setattr(dm, "python_version_supported", lambda *a: (False, "当前 Python 3.13 暂不支持"))

    spawned: list = []
    monkeypatch.setattr(dm.subprocess, "Popen", lambda *a, **kw: spawned.append((a, kw)))

    assert dm._pip_install_requirements(req, "python_core") is False
    assert spawned == [], "版本不兼容时不应启动 pip"
    errors = [e for e in events if e["event"] == "error"]
    assert errors and errors[0]["reason"] == "python_version"


# ── 4. 失败分类 ─────────────────────────────────────────────────────


@pytest.mark.parametrize("output,expected_reason", [
    ("ERROR: Could not find a version that satisfies the requirement rapidocr", "no_matching_distribution"),
    ("error: No space left on device", "disk_space"),
    ("[Errno 28] No space left on device", "disk_space"),
    ("PermissionError: [Errno 13] Permission denied", "permission"),
    ("ERROR: Could not install packages due to an OSError: Access is denied", "permission"),
    ("WARNING: Retrying after connection broken by 'ReadTimeoutError'", "network"),
    ("Could not fetch URL https://pypi.org/simple: timed out", "network"),
    ("something totally unexpected", "unknown"),
])
def test_classify_pip_failure(output, expected_reason, monkeypatch) -> None:
    dm = _load_dependency_manager()
    # 版本兼容时 no matching distribution 归到依赖问题而非版本问题
    monkeypatch.setattr(dm, "python_version_supported", lambda *a: (True, ""))
    reason, hint = dm.classify_pip_failure(output)
    assert reason == expected_reason, f"{output!r} -> {reason}"
    assert hint, "每个分类都必须给出可行动的中文提示"


def test_no_matching_distribution_on_unsupported_python_blames_version(monkeypatch) -> None:
    """同一条 pip 报错，在 3.13 上必须归因到版本而不是依赖清单。"""
    dm = _load_dependency_manager()
    monkeypatch.setattr(
        dm, "python_version_supported",
        lambda *a: (False, "当前 Python 3.13 暂不支持，请使用 3.10–3.12"),
    )
    reason, hint = dm.classify_pip_failure("ERROR: No matching distribution found for rapidocr-onnxruntime")
    assert reason == "python_version"
    assert "3.13" in hint
