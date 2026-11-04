"""有界的有序 dict 缓存（"近似 LRU"，超限裁掉最旧一半）。

## 为什么单独成模块

这段逻辑此前有**两份逐字相同的实现**：`handlers/analysis_handlers.py` 与
`handlers/room_handler.py` 各一份，常量 `_CLIP_KEY_CACHE_MAX = 20000` 也各写
一遍。两处必须保持一致的"裁一半"策略 —— 任何一边改了阈值或改裁 1/4，
另一边的长挂机内存曲线就和它不一致了，而这种漂移没有任何测试会发现。

## 为什么裁一半而不是裁一条

`dict` 在 Python 3.7+ 保序，`list(cache)` 是 O(n)。如果每次超限只裁 1 条，
那么每次写入都要做一次 O(n) 的 `list()`，长挂机下总成本 O(n²)。
裁掉一半把摊销成本压到每次写入 O(1)。

## 语义边界

- 只是"有界"，**不是**真正的 LRU：读取不会刷新顺序（不维护访问时间）。
  对本用途（`room:round_key` 这类去重账本）足够 —— 旧键被裁掉只会让
  极旧的一条记录可能被重新广播一次，不会丢数据。
- `value` 默认 `None`，用于只需要键集合的场景（`dict[str, None]` 当 set 用且保序）。
"""
from __future__ import annotations

from typing import Any

# clip key 缓存上限：超限裁掉最旧一半，防长期运行无限增长
CLIP_KEY_CACHE_MAX = 20000


def bounded_clip_key_add(
    cache: dict,
    key: str,
    value: Any = None,
    *,
    max_size: int = CLIP_KEY_CACHE_MAX,
) -> None:
    """向保序 dict 缓存写入 key；超上限时裁掉最旧一半。

    Args:
        cache: 目标 dict（原地修改）。
        key: 要写入的键。
        value: 值，默认 `None`（当保序 set 用）。
        max_size: 上限，默认 20000。测试可传小值。
    """
    limit = max(1, int(max_size))
    if len(cache) >= limit:
        # 至少裁 1 条：`limit // 2` 在 limit==1 时是 0，会"裁了个空"导致超限
        trim_count = max(1, limit // 2)
        for old_key in list(cache)[:trim_count]:
            cache.pop(old_key, None)
    cache[key] = value
