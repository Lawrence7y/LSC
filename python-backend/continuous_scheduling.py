"""持续分析主循环的**纯判据**（MNT-02）。

主循环 `_continuous_analysis_loop` 有 2,000+ 行状态机，几乎全部状态都是闭包
变量，整体拆分风险远大于收益。本模块只承载其中**可以从循环里摘出来、且
带明确不变量**的判定 —— 摘出来的每一条都必须能用普通断言验证，不需要
启动循环、线程或 WebSocket。

与 `continuous_finalization.py` 的分工：那边管收尾账本（覆盖区间、
fresh rescan、边界质量分级），这边管主循环每 tick 的调度决策。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def should_skip_sleep_wait(
    pre_sleep_state: dict[str, Any] | None,
    *,
    last_consumed_at: float,
    scan_completed_at: float,
    peek_refine_results: Callable[[dict[str, Any]], list],
) -> bool:
    """这一 tick 是否应当**跳过** `scan_done_event.wait()` 直接进入下一轮。

    这段判据此前内联在主循环里，`or` 串联四个条件，且紧邻一段竞态注释
    （"stop / worker 完成可能在 clear 前已 set event，set 会被 clear 吞掉"），
    却没有任何测试。

    四个跳过理由：

    1. 任务已不在表里（被删除）—— 再等一整个 sleep 周期毫无意义；
    2. 已取消 —— 等下去只会延迟退出；
    3. 粗扫结果已就绪（`scan_completed_at > last_consumed_at`）—— 应当立刻
       消费；
    4. 精修结果队列非空 —— 精修是独立可靠队列，只看 `scan_result` 时间戳
       会漏掉它（粗扫/精修完成竞态会吞掉其中一方）。

    任一条为真都必须跳过等待，否则会出现"结果已经在那儿了，循环还在睡"，
    表现为时间线迟迟不出色带。
    """
    if pre_sleep_state is None:
        return True
    if pre_sleep_state.get('cancelled'):
        return True
    if float(scan_completed_at or 0.0) > float(last_consumed_at or 0.0):
        return True
    return bool(peek_refine_results(pre_sleep_state))


def should_consume_pending_result(
    scan_result: dict[str, Any],
    *,
    last_consumed_at: float,
    refine_result_items: list,
) -> bool:
    """本 tick 是否有待消费的结果（粗扫或精修任一）。

    主循环用这个决定"消费结果"还是"去等待"。两个来源必须**都看**：
    只看 `scan_result.completed_at` 会让精修结果烂在队列里，
    只看精修队列会漏掉粗扫。
    """
    completed_at = float(scan_result.get('completed_at', 0.0) or 0.0)
    return completed_at > float(last_consumed_at or 0.0) or bool(refine_result_items)


def should_settle_after_worker_crash(
    *,
    restarts: int,
    max_restarts: int,
) -> bool:
    """Worker 崩溃后是否应当**终止任务**（而不是重建）。

    `_wt.done()` 且非 cancelled 视为崩溃。重建有次数上限：
    反复崩溃通常意味着扫描器本身坏了（如依赖缺失、模型加载失败），
    无限重建只会让日志刷屏且永远不产出结果。
    """
    return int(restarts or 0) >= int(max_restarts)


def effective_sleep_seconds(
    *,
    interval: float,
    last_analyzed: float,
    scan_busy: bool,
    incremental_rounds: bool,
    current_duration: float,
    pending_new_media_sec: float = 12.0,
    wait_cap_sec: float = 2.0,
    catchup_cap_sec: float = 3.0,
    cold_start_cap_sec: float = 10.0,
) -> float:
    """这一 tick 的等待上限（秒）。

    四条收缩理由（取最小值）：

    - **冷启动**（`last_analyzed <= 0`）：首次还没扫过，最多等 10s；
    - **有扫描在跑/已排队**：最多等 2s，好尽快接手结果；
    - **增量回合模式且录制沿又前进了 >12s**：最多等 3s，把滞后压在 ~30s 内；
    - 其余情况按配置的 `interval`。

    参数化（而不是写死常量）是为了让调用方传自己的阈值，
    同时让测试能覆盖每个分支而不必 mock 整个循环。
    """
    sleep_time = float(interval)
    if float(last_analyzed) <= 0.0:
        sleep_time = min(sleep_time, cold_start_cap_sec)
    if scan_busy:
        sleep_time = min(sleep_time, wait_cap_sec)
    if incremental_rounds and float(current_duration) > float(last_analyzed) + float(pending_new_media_sec):
        sleep_time = min(sleep_time, catchup_cap_sec)
    return sleep_time
