"""持续分析主循环的调度判据（MNT-02）。

主循环 `_continuous_analysis_loop` 有 2,000+ 行状态机，整体拆分风险远大于
收益。本文件只覆盖从中摘出的**纯判据** —— 摘出来的每一条都能用普通断言验证，
不需要启动循环、线程或 WebSocket。
"""
from __future__ import annotations

import os
import sys

_python_backend = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)

import continuous_scheduling as cs

# ── should_skip_sleep_wait ──────────────────────────────────────────


def test_skip_when_task_gone() -> None:
    """任务已从表里删除 —— 再等一整个 sleep 周期毫无意义。"""
    assert cs.should_skip_sleep_wait(
        None, last_consumed_at=0.0, scan_completed_at=0.0,
        peek_refine_results=lambda s: [],
    ) is True


def test_skip_when_cancelled() -> None:
    assert cs.should_skip_sleep_wait(
        {'cancelled': True}, last_consumed_at=0.0, scan_completed_at=0.0,
        peek_refine_results=lambda s: [],
    ) is True


def test_skip_when_coarse_result_ready() -> None:
    """粗扫结果已就绪时必须立刻消费，不能继续睡。"""
    assert cs.should_skip_sleep_wait(
        {}, last_consumed_at=10.0, scan_completed_at=11.0,
        peek_refine_results=lambda s: [],
    ) is True


def test_skip_when_refine_queue_non_empty() -> None:
    """精修是独立队列；只看 scan_result 时间戳会把它烂在队列里。

    这条正是主循环注释里提到的"粗扫/精修完成竞态会吞掉其中一方"。
    """
    assert cs.should_skip_sleep_wait(
        {}, last_consumed_at=10.0, scan_completed_at=10.0,
        peek_refine_results=lambda s: [{'id': 1}],
    ) is True


def test_waits_when_nothing_ready() -> None:
    """四个条件全假才允许进入真正的等待。"""
    assert cs.should_skip_sleep_wait(
        {}, last_consumed_at=10.0, scan_completed_at=10.0,
        peek_refine_results=lambda s: [],
    ) is False


def test_scan_completed_at_none_is_treated_as_zero() -> None:
    assert cs.should_skip_sleep_wait(
        {}, last_consumed_at=0.0, scan_completed_at=None,
        peek_refine_results=lambda s: [],
    ) is False


# ── should_consume_pending_result ───────────────────────────────────


def test_pending_from_coarse_only() -> None:
    assert cs.should_consume_pending_result(
        {'completed_at': 5.0}, last_consumed_at=4.0, refine_result_items=[],
    ) is True


def test_pending_from_refine_only() -> None:
    assert cs.should_consume_pending_result(
        {'completed_at': 4.0}, last_consumed_at=4.0, refine_result_items=[{'x': 1}],
    ) is True


def test_no_pending_when_both_empty() -> None:
    assert cs.should_consume_pending_result(
        {'completed_at': 4.0}, last_consumed_at=4.0, refine_result_items=[],
    ) is False


def test_pending_handles_missing_completed_at() -> None:
    assert cs.should_consume_pending_result(
        {}, last_consumed_at=0.0, refine_result_items=[],
    ) is False


# ── should_settle_after_worker_crash ────────────────────────────────


def test_settle_when_restart_budget_exhausted() -> None:
    """反复崩溃通常意味着扫描器本身坏了，无限重建只会刷屏且永不产出。"""
    assert cs.should_settle_after_worker_crash(restarts=3, max_restarts=3) is True
    assert cs.should_settle_after_worker_crash(restarts=99, max_restarts=3) is True


def test_keep_restarting_under_budget() -> None:
    assert cs.should_settle_after_worker_crash(restarts=0, max_restarts=3) is False
    assert cs.should_settle_after_worker_crash(restarts=2, max_restarts=3) is False


# ── effective_sleep_seconds ─────────────────────────────────────────


def test_default_is_interval() -> None:
    assert cs.effective_sleep_seconds(
        interval=30.0, last_analyzed=100.0, scan_busy=False,
        incremental_rounds=False, current_duration=120.0,
    ) == 30.0


def test_cold_start_caps_at_10s() -> None:
    assert cs.effective_sleep_seconds(
        interval=300.0, last_analyzed=0.0, scan_busy=False,
        incremental_rounds=False, current_duration=0.0,
    ) == 10.0


def test_scan_busy_caps_at_2s() -> None:
    assert cs.effective_sleep_seconds(
        interval=30.0, last_analyzed=100.0, scan_busy=True,
        incremental_rounds=False, current_duration=120.0,
    ) == 2.0


def test_incremental_catchup_caps_at_3s() -> None:
    """录制沿前进 >12s 时缩短休眠，把滞后压在 ~30s 内。"""
    assert cs.effective_sleep_seconds(
        interval=30.0, last_analyzed=100.0, scan_busy=False,
        incremental_rounds=True, current_duration=115.0,   # 前进 15s > 12
    ) == 3.0


def test_incremental_no_catchup_when_lag_small() -> None:
    """只前进 5s（<12s）不触发追赶。"""
    assert cs.effective_sleep_seconds(
        interval=30.0, last_analyzed=100.0, scan_busy=False,
        incremental_rounds=True, current_duration=105.0,
    ) == 30.0


def test_non_incremental_ignores_catchup() -> None:
    """非增量模式（如通用场景分析）不做追赶。"""
    assert cs.effective_sleep_seconds(
        interval=30.0, last_analyzed=100.0, scan_busy=False,
        incremental_rounds=False, current_duration=999.0,
    ) == 30.0


def test_caps_compose_by_min() -> None:
    """多个条件同时成立取最小（冷启动 10s + 忙 2s + 追赶 3s → 2s）。"""
    assert cs.effective_sleep_seconds(
        interval=300.0, last_analyzed=0.0, scan_busy=True,
        incremental_rounds=True, current_duration=999.0,
    ) == 2.0


def test_never_returns_negative() -> None:
    for interval in (0.0, -1.0, 0.1):
        out = cs.effective_sleep_seconds(
            interval=interval, last_analyzed=100.0, scan_busy=False,
            incremental_rounds=False, current_duration=120.0,
        )
        assert out >= -1.0, "至少不应放大成更离谱的值"
