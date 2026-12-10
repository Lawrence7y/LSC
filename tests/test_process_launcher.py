"""kill_process_tree 统一强杀入口单测（T-401）。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lsc.utils import process_launcher as pl


class _FakeProc:
    def __init__(self) -> None:
        self.pid = 4242
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


def test_kill_process_tree_windows_uses_taskkill(monkeypatch):
    """Windows 分支必须走 `taskkill /T /F`（树杀），而不是 proc.kill()。

    跨平台做法：用例本身就在模拟 Windows（monkeypatch _IS_WINDOWS），真正平台专有的
    只有 taskkill 用的 subprocess.STARTUPINFO —— POSIX 上该属性不存在，旧写法会让
    hidden_run_kwargs() 抛 AttributeError，而 kill_process_tree 的 except Exception
    把它吞掉 ⇒ run 从未被调用，用例在 Linux 上必红。这里用等价假类替代 STARTUPINFO，
    两个平台跑同一条路径、断言完全相同（不是放宽）。
    """

    class _FakeStartupInfo:
        def __init__(self) -> None:
            self.dwFlags = 0
            self.wShowWindow = None

    monkeypatch.setattr(pl, "_IS_WINDOWS", True)
    monkeypatch.setattr(pl.subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)
    run = MagicMock()
    monkeypatch.setattr(pl.subprocess, "run", run)
    pl.kill_process_tree(SimpleNamespace(pid=99))
    run.assert_called_once()
    assert run.call_args.args[0] == ["taskkill", "/T", "/F", "/PID", "99"]
    # 树杀必须同时隐藏控制台窗口，否则每次强杀都会闪一个 cmd 黑框。
    assert isinstance(run.call_args.kwargs.get("startupinfo"), _FakeStartupInfo)


def test_kill_process_tree_posix_exits_within_grace(monkeypatch):
    """SIGTERM 后进程在宽限期内退出 → 不得升级 SIGKILL。"""
    monkeypatch.setattr(pl, "_IS_WINDOWS", False)
    proc = _FakeProc()
    polls = iter([None, 0])
    monkeypatch.setattr(proc, "poll", lambda: next(polls))
    monkeypatch.setattr(pl.time, "sleep", lambda s: None)
    pl.kill_process_tree(proc, grace_sec=1.0)
    assert proc.terminated and not proc.killed


def test_kill_process_tree_posix_escalates_to_kill(monkeypatch):
    monkeypatch.setattr(pl, "_IS_WINDOWS", False)
    proc = _FakeProc()
    monkeypatch.setattr(pl.time, "sleep", lambda s: None)
    pl.kill_process_tree(proc, grace_sec=0.02)
    assert proc.terminated and proc.killed


def test_kill_process_tree_noop_without_pid():
    run = MagicMock()
    with patch.object(pl.subprocess, "run", run):
        pl.kill_process_tree(SimpleNamespace(pid=None))
    run.assert_not_called()


def test_kill_process_tree_tolerates_taskkill_failure(monkeypatch):
    """taskkill 失败（进程已退出竞态）必须静默，不得抛异常打断停机路径。"""

    class _FakeStartupInfo:
        def __init__(self) -> None:
            self.dwFlags = 0
            self.wShowWindow = None

    monkeypatch.setattr(pl, "_IS_WINDOWS", True)
    # 同上：POSIX 上没有 subprocess.STARTUPINFO，不替换会让本用例在 Linux 上
    # 因为「构造 kwargs 时先抛 AttributeError」而根本没走到 taskkill 失败路径。
    monkeypatch.setattr(pl.subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)
    monkeypatch.setattr(
        pl.subprocess, "run", MagicMock(side_effect=OSError("process not found"))
    )
    pl.kill_process_tree(SimpleNamespace(pid=7))
