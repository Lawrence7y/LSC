"""回合身份键（同一回合在各账本里的唯一标识）。

## 为什么单独成模块

这个键在两个地方被用来索引同一个切片：

- `continuous_finalization` 的收尾账本（accepted/rejected 投影）；
- `valorant_plugin` 的 pending 队列合并。

两者此前是**逐字相同的两份实现**。任何一边改了策略（比如一边去掉前缀、
或把 10 秒分桶改成 15 秒），同一条切片就会在两个账本里得到**不同的身份**
—— 表现为「同一条回合被当成两条」（重复入列、重复导出），且没有任何测试
会发现漂移。

## 两种来源

1. **优先用显式 `round_key`**：OCR 产出的那条回合在出生时就被赋了稳定键；
2. **回退到 10 秒分桶**：兼容旧的在飞状态（那时还没有 `round_key`）。

分桶用 `round(start / 10)`（四舍五入）而不是 `int(start / 10)`（截断），
两者只差半桶，但旧数据是按四舍五入落盘的 —— 改成截断会让所有旧检查点
的键错位，已入列的回合被重新广播一次。
"""
from __future__ import annotations

from typing import Any

# 回退分桶宽度（秒）。**改它会让旧 in-flight 状态的键全部错位。**
ROUND_FALLBACK_BUCKET_SEC = 10.0


def resolve_round_identity(candidate: Any) -> str:
    """返回一个回合的稳定身份键；拿不到可比信息时返回空串。

    Args:
        candidate: 回合候选（通常是 dict）。可以缺 `round_key` / `start`。

    Returns:
        `round_key` 原值（已 strip） → `round-{桶号:06d}` → `''`。
        调用方见到空串应当**跳过**该候选，而不是编一个默认桶。
    """
    if not isinstance(candidate, dict):
        return ''
    key = str(candidate.get('round_key') or '').strip()
    if key:
        return key
    try:
        start = float(candidate.get('start', 0.0) or 0.0)
    except (TypeError, ValueError):
        return ''
    return f'round-{int(round(start / ROUND_FALLBACK_BUCKET_SEC)):06d}'
