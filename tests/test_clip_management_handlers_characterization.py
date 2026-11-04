"""MNT-01 特征测试：`delete_clip` 的**当前行为**。

删除一条切片要让**四处**都不再引用它，漏一处就有一个用户可见的症状：

| 漏掉 | 症状 |
|---|---|
| `listed_clip_ids` | 列表里删了，但去重账本还在，重新检出时被当成"已入列"跳过 |
| `listed_clip_bounds` | 排行榜/审计读到已删切片的边界 |
| tombstone（`deleted_clip_keys`） | **删了又回来了**（OCR upsert 复活） |
| `refined_round_keys` / `clip_refine_state` | 删了但精修面板还在 |
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading

_python_backend = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)


class _FakeServer:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def decorator(fn):
            self.handlers[name] = fn
            return fn
        return decorator


class _State:
    """一套与被测 handler 共享的状态（模拟 room_handler 模块级变量）。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.listed_clip_ids: dict = {}
        self.listed_clip_bounds: dict = {}
        self.deleted: list = []
        self.continuous_tasks: dict = {}
        self.analysis_jobs: dict = {}
        self.refined_lock = threading.Lock()
        self.refined: set = set()
        self.refine_state: dict = {}


def _register(state=None):
    from handlers import clip_management_handlers as cmh

    st = state or _State()
    server = _FakeServer()

    def _bounded(container, key):
        # 模仿真实的有界容器：只保留最近 N 条
        container.append(key)
        if len(container) > 3:
            container.pop(0)

    cmh.register_clip_management_handlers(
        server,
        analysis_jobs_lock=st.lock,
        listed_clip_ids=st.listed_clip_ids,
        listed_clip_bounds=st.listed_clip_bounds,
        deleted_clip_keys=st.deleted,
        bounded_clip_key_add=_bounded,
        continuous_tasks=st.continuous_tasks,
        analysis_jobs=st.analysis_jobs,
        refined_round_keys_lock=st.refined_lock,
        refined_round_keys=st.refined,
        clip_refine_state=st.refine_state,
    )
    return server, st


def _run(coro):
    return asyncio.run(coro)


def test_requires_room_id_and_round_key() -> None:
    server, _ = _register()
    assert _run(server.handlers['delete_clip']({})) == {
        'success': False, 'error': 'room_id 与 round_key 均不能为空'}
    assert _run(server.handlers['delete_clip']({'room_id': 'r'}))['success'] is False


def test_clip_id_works_as_round_key_fallback() -> None:
    """前端两种字段都可能传；`clip_id` 是 `round_key` 的兼容回退。"""
    server, st = _register()
    st.listed_clip_ids['r:ck1'] = {'x': 1}
    out = _run(server.handlers['delete_clip']({'room_id': 'r', 'clip_id': 'ck1'}))
    assert out == {'success': True, 'removed': True}


def test_removes_from_listed_ledger_and_bounds() -> None:
    server, st = _register()
    st.listed_clip_ids['r:k1'] = {'snap': True}
    st.listed_clip_bounds['r:k1'] = (1.0, 2.0)

    out = _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))
    assert out == {'success': True, 'removed': True}
    assert 'r:k1' not in st.listed_clip_ids
    assert 'r:k1' not in st.listed_clip_bounds


def test_unknown_key_reports_not_removed_but_still_tombstones() -> None:
    """没在账本里也要记 tombstone —— 否则后到的 OCR 结果会把它加进来。"""
    server, st = _register()
    out = _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'ghost'}))
    assert out == {'success': True, 'removed': False}
    assert 'r:ghost' in st.deleted


def test_writes_tombstone() -> None:
    server, st = _register()
    st.listed_clip_ids['r:k1'] = {}
    _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))
    assert 'r:k1' in st.deleted


def test_removes_from_continuous_task_and_job_snapshots() -> None:
    """同一份数据在 `continuous_tasks` 与 `analysis_jobs` 里各有一份副本。"""
    server, st = _register()
    st.listed_clip_ids['r:k1'] = {}
    st.continuous_tasks['room'] = {'listed_clips': {'r:k1': {}, 'r:keep': {}}}
    st.analysis_jobs['job'] = {'listed_clips': {'r:k1': {}}}

    _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))

    assert st.continuous_tasks['room']['listed_clips'] == {'r:keep': {}}
    assert st.analysis_jobs['job']['listed_clips'] == {}


def test_clears_both_refined_key_forms() -> None:
    """精修冻结键有 room 作用域和裸键两种历史写法，必须都清。"""
    server, st = _register()
    st.refined.add('r:k1')
    st.refined.add('k1')
    st.refined.add('other')

    _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))

    assert 'r:k1' not in st.refined
    assert 'k1' not in st.refined
    assert 'other' in st.refined, "别的切片的冻结不能被动到"


def test_clears_refine_state() -> None:
    server, st = _register()
    st.refine_state['k1'] = {'refining': True}
    _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))
    assert 'k1' not in st.refine_state


def test_tombstone_is_bounded() -> None:
    """tombstone 必须有界，否则长挂机下只增不减。"""
    server, st = _register()
    for i in range(6):
        _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': f'k{i}'}))
    assert len(st.deleted) <= 3
    assert 'r:k5' in st.deleted, "最新的必须保留"


def test_repeat_delete_is_idempotent() -> None:
    server, st = _register()
    st.listed_clip_ids['r:k1'] = {}
    first = _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))
    second = _run(server.handlers['delete_clip']({'room_id': 'r', 'round_key': 'k1'}))
    assert first['removed'] is True
    assert second['removed'] is False
