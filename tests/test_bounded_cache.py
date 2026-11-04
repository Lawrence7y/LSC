"""有界缓存工具（合并两份重复实现）。

此前 `handlers/analysis_handlers.py` 与 `handlers/room_handler.py` 各有一份
**逐字相同**的 `_bounded_clip_key_add`，常量 `_CLIP_KEY_CACHE_MAX = 20000`
也各写一遍。合并后只有一处策略。
"""
from __future__ import annotations

import pytest

from lsc.utils.bounded_cache import CLIP_KEY_CACHE_MAX, bounded_clip_key_add


def test_default_limit_is_20000() -> None:
    """两处旧实现都是 20000；改这个值会让长挂机内存曲线变化。"""
    assert CLIP_KEY_CACHE_MAX == 20000


def test_writes_key_and_value() -> None:
    cache: dict = {}
    bounded_clip_key_add(cache, 'a', 1)
    assert cache == {'a': 1}


def test_value_defaults_to_none() -> None:
    cache: dict = {}
    bounded_clip_key_add(cache, 'a')
    assert cache == {'a': None}


def test_preserves_insertion_order() -> None:
    """底层靠 dict 保序，裁"最旧"才成立。"""
    cache: dict = {}
    for i in range(5):
        bounded_clip_key_add(cache, f'k{i}')
    assert list(cache) == ['k0', 'k1', 'k2', 'k3', 'k4']


def test_trims_oldest_half_when_full() -> None:
    cache: dict = {}
    for i in range(4):
        bounded_clip_key_add(cache, f'k{i}', max_size=4)
    # 第 5 次写入触发裁剪：此时 len==4 >= 4，裁掉前 2 条
    bounded_clip_key_add(cache, 'k4', max_size=4)
    assert list(cache) == ['k2', 'k3', 'k4']


def test_overshoot_is_bounded() -> None:
    """反复写入时长度不会无限增长（否则长挂机 OOM）。"""
    cache: dict = {}
    for i in range(1000):
        bounded_clip_key_add(cache, f'k{i}', max_size=10)
    assert len(cache) < 10 + 1


def test_never_exceeds_limit_after_trim() -> None:
    cache: dict = {}
    for i in range(50):
        bounded_clip_key_add(cache, f'k{i}', max_size=8)
        assert len(cache) <= 8, f"第 {i} 次写入后超限: {len(cache)}"


def test_reinserting_existing_key_does_not_grow() -> None:
    cache: dict = {}
    bounded_clip_key_add(cache, 'a', max_size=2)
    bounded_clip_key_add(cache, 'a', max_size=2)
    assert list(cache) == ['a']


def test_max_size_one_still_works() -> None:
    """`max_size // 2` 为 0 时不能死循环；这里保证至少能写入一条。"""
    cache: dict = {}
    bounded_clip_key_add(cache, 'a', max_size=1)
    bounded_clip_key_add(cache, 'b', max_size=1)
    assert list(cache) == ['b']


def test_zero_or_negative_max_size_is_clamped() -> None:
    """防御：传 0/负数时按 1 处理，不能抛异常或死循环。"""
    for bad in (0, -5):
        cache: dict = {}
        bounded_clip_key_add(cache, 'a', max_size=bad)
        assert cache == {'a': None}


def test_both_call_sites_use_the_shared_impl() -> None:
    """结构守卫：两处旧实现必须都改成 import，不得再各自定义一份。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for rel in ('python-backend/handlers/room_handler.py',
                'python-backend/handlers/analysis_handlers.py'):
        src = (root / rel).read_text(encoding='utf-8')
        assert 'def _bounded_clip_key_add(' not in src, f"{rel} 仍保留本地实现"
        assert 'bounded_clip_key_add' in src, f"{rel} 未使用共享实现"


@pytest.mark.parametrize('size', [2, 4, 10, 100])
def test_trim_ratio_is_half(size: int) -> None:
    """统一策略：超限时裁掉一半。改比例会让两边内存曲线不一致。"""
    cache: dict = {}
    for i in range(size):
        bounded_clip_key_add(cache, f'k{i}', max_size=size)
    bounded_clip_key_add(cache, 'trigger', max_size=size)
    # 裁掉 size//2 条旧的，再加 1 条新的
    assert len(cache) == size - size // 2 + 1
