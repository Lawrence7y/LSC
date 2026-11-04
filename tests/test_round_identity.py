"""回合身份键：收尾账本与 pending 合并队列**必须用同一套**。

## 为什么值得单独抽 + 测

同一个切片在两个地方被索引：

- `continuous_finalization._terminal_key` —— 收尾账本（accepted/rejected 投影）；
- `valorant_plugin._candidate_merge_key` —— pending 队列的合并键。

两者此前是**逐字相同的两份实现**。如果哪天只改了一边（比如一边去掉
`round_key` 前缀，或把 10 秒分桶改成 15 秒），同一条切片就会在两个账本里
得到**不同的身份** —— 表现为「同一条回合被当成两条」（重复入列、重复导出），
而这种漂移没有任何测试会发现。

抽到 `lsc/analyzer/round_identity.py` 后只有一处策略。
"""
from __future__ import annotations

import pytest

from lsc.analyzer.round_identity import ROUND_FALLBACK_BUCKET_SEC, resolve_round_identity


def test_prefers_explicit_round_key() -> None:
    assert resolve_round_identity({'round_key': 'r-42', 'start': 999.0}) == 'r-42'


def test_round_key_is_stripped() -> None:
    assert resolve_round_identity({'round_key': '  r-42  '}) == 'r-42'


def test_ignores_empty_round_key() -> None:
    """空串/纯空白要当作"没有"，不能返回空串让两个不同回合撞键。"""
    assert resolve_round_identity({'round_key': '', 'start': 0.0}) == 'round-000000'
    assert resolve_round_identity({'round_key': '   ', 'start': 0.0}) == 'round-000000'


def test_falls_back_to_ten_second_bucket() -> None:
    """没有 round_key 时按 10 秒分桶，兼容旧的在飞状态。"""
    assert resolve_round_identity({'start': 0.0}) == 'round-000000'
    assert resolve_round_identity({'start': 9.0}) == 'round-000001'
    assert resolve_round_identity({'start': 10.0}) == 'round-000001'
    assert resolve_round_identity({'start': 15.0}) == 'round-000002'   # round(1.5)=2
    assert resolve_round_identity({'start': 100.0}) == 'round-000010'


def test_bucket_size_is_locked() -> None:
    """10 秒分桶是兼容旧 in-flight 状态的约定，改它会让旧检查点全部错位。"""
    assert ROUND_FALLBACK_BUCKET_SEC == 10.0


def test_invalid_start_returns_empty() -> None:
    """拿不到可比信息时返回空串（调用方据此跳过，而不是编一个默认桶）。"""
    assert resolve_round_identity({'start': 'abc'}) == ''


def test_none_and_missing_are_equivalent() -> None:
    """`start: None` 与"没有 start"等价 —— 都落到 0 号桶（`or 0.0` 的效果）。

    这是**现状**：`None` 不报错也不跳过，按 0 秒处理。行为被锁住，
    不是因为它是理想设计，而是搬迁不得改变它。
    """
    assert resolve_round_identity({'start': None}) == resolve_round_identity({})
    assert resolve_round_identity({}) == 'round-000000'


def test_non_dict_input_is_tolerated() -> None:
    """防御：传进来不是 dict 时不能抛（上游可能直接透传解析结果）。"""
    assert resolve_round_identity(None) == ''      # type: ignore[arg-type]
    assert resolve_round_identity('x') == ''       # type: ignore[arg-type]


def test_both_call_sites_share_the_impl() -> None:
    """结构守卫：两处旧实现必须都改成 import，不得再各自定义一份。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    finalization = (root / 'python-backend/continuous_finalization.py').read_text(encoding='utf-8')
    plugin = (root / 'lsc/analyzer/valorant_plugin.py').read_text(encoding='utf-8')

    assert 'resolve_round_identity' in finalization, "收尾账本未使用共享实现"
    assert 'resolve_round_identity' in plugin, "pending 合并队列未使用共享实现"
    # 旧的分桶实现不得残留（`round-{...:06d}` 这种格式化）
    assert 'round-{int(round(start / 10.0)):06d}' not in finalization
    assert 'round-{int(round(start / 10.0)):06d}' not in plugin


@pytest.mark.parametrize('start,expected', [
    # 注意 round(0.5) 在 Python 里是**银行家舍入**取偶 ⇒ 0，不是 1
    (0.0, 'round-000000'), (4.9, 'round-000000'), (5.0, 'round-000000'),
    (5.1, 'round-000001'),
    (60.0, 'round-000006'), (3600.0, 'round-000360'),
])
def test_bucket_examples(start: float, expected: str) -> None:
    assert resolve_round_identity({'start': start}) == expected
