"""MNT-01 特征测试：`get_settings` / `save_settings` 的**当前行为**。

拆前先锁行为，拆后原样通过。这两条 direct 决定「设置页显示什么」与
「录制能不能写进系统目录」，是最容易在搬迁中悄悄改坏的两类。
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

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


def _register(*, settings=None, allowed=None, save_raises=None, cfg=None):
    from handlers import settings_handlers as sh

    server = _FakeServer()
    state = {'settings': dict(settings or {}), 'saved': None, 'invalidated': 0}

    def _save(data):
        if save_raises is not None:
            raise save_raises
        state['saved'] = dict(data)

    sh.register_settings_handlers(
        server,
        load_settings=lambda: dict(state['settings']),
        save_settings=_save,
        invalidate_settings_cache=lambda: state.__setitem__('invalidated', state['invalidated'] + 1),
        is_allowed_output_dir=lambda p: (p in allowed) if allowed is not None else True,
        load_config=lambda: cfg or SimpleNamespace(shared_ingest_enabled=False),
        normalize_timeline_replay_seconds=lambda v: 300 if v is None else int(v),
    )
    return server, state


def _run(coro):
    return asyncio.run(coro)


# ── get_settings ────────────────────────────────────────────────────


def test_get_settings_backfills_shared_ingest_from_runtime() -> None:
    """settings.json 没有该键时，回填**运行时**真值。

    少了这段，设置页会显示「关闭」，而生产实际是共享进样 —— 用户照着
    设置页排查会得出完全相反的结论（CLAUDE.md §3.2 记录过同类事故）。
    """
    server, _ = _register(
        settings={}, cfg=SimpleNamespace(shared_ingest_enabled=True),
    )
    out = _run(server.handlers['get_settings']({}))
    assert out['shared_ingest_enabled'] is True


def test_get_settings_keeps_explicit_value() -> None:
    """文件里**有**该键时不得覆盖用户设置。"""
    server, _ = _register(
        settings={'shared_ingest_enabled': False},
        cfg=SimpleNamespace(shared_ingest_enabled=True),
    )
    out = _run(server.handlers['get_settings']({}))
    assert out['shared_ingest_enabled'] is False


def test_get_settings_fills_other_defaults() -> None:
    server, _ = _register(settings={})
    out = _run(server.handlers['get_settings']({}))
    assert out['ocr_accel'] == 'auto'
    assert out['jianying_draft_dir'] == ''
    assert out['timeline_replay_seconds'] == 300


def test_get_settings_normalizes_replay_seconds() -> None:
    server, _ = _register(settings={'timeline_replay_seconds': '600'})
    out = _run(server.handlers['get_settings']({}))
    assert out['timeline_replay_seconds'] == 600


def test_get_settings_returns_a_copy() -> None:
    """必须返回副本：直接返回缓存 dict 会让调用方改到 `load_settings` 的内部状态。"""
    server, state = _register(settings={'output_dir': '/tmp/a'})
    out = _run(server.handlers['get_settings']({}))
    out['output_dir'] = '/tmp/hacked'
    assert state['settings']['output_dir'] == '/tmp/a'


# ── save_settings 校验 ──────────────────────────────────────────────


def test_save_settings_rejects_non_dict() -> None:
    server, _ = _register()
    out = _run(server.handlers['save_settings'](['not', 'a', 'dict']))
    assert out == {'success': False, 'error': '设置数据必须是对象'}


def test_save_settings_requires_string_output_dir() -> None:
    server, _ = _register()
    out = _run(server.handlers['save_settings']({'output_dir': 123}))
    assert out['success'] is False
    assert 'output_dir 必须是字符串' in out['error']


def test_save_settings_rejects_disallowed_output_dir() -> None:
    """白名单是唯一阻止把录制写进 `C:\\Windows` 的闸。"""
    server, state = _register(allowed={'/tmp/ok'})
    out = _run(server.handlers['save_settings']({'output_dir': 'C:/Windows/System32'}))
    assert out == {'success': False, 'error': '导出目录不在允许范围内'}
    assert state['saved'] is None, "被拒绝的目录绝不能落盘"


def test_save_settings_accepts_allowed_dir_and_invalidates_cache() -> None:
    server, state = _register(allowed={'/tmp/ok'})
    out = _run(server.handlers['save_settings']({'output_dir': '/tmp/ok'}))
    assert out == {'success': True}
    assert state['saved']['output_dir'] == '/tmp/ok'
    assert state['invalidated'] == 1, "保存后必须作废 load_settings 缓存"


def test_save_settings_rejects_non_string_jianying_dir() -> None:
    server, _ = _register()
    out = _run(server.handlers['save_settings'](
        {'output_dir': '/tmp/ok', 'jianying_draft_dir': 5},
    ))
    assert out['success'] is False
    assert 'jianying_draft_dir 必须是字符串' in out['error']


def test_save_settings_allows_missing_jianying_dir() -> None:
    """`None`/缺省是合法的（表示"自动探测"）。"""
    server, _ = _register()
    out = _run(server.handlers['save_settings']({'output_dir': '/tmp/ok'}))
    assert out['success'] is True

    out2 = _run(server.handlers['save_settings'](
        {'output_dir': '/tmp/ok', 'jianying_draft_dir': None},
    ))
    assert out2['success'] is True


def test_save_settings_maps_value_error_to_message() -> None:
    server, _ = _register(save_raises=ValueError('非法配置'))
    out = _run(server.handlers['save_settings']({'output_dir': '/tmp/ok'}))
    assert out == {'success': False, 'error': '非法配置'}


def test_save_settings_humanizes_os_error() -> None:
    """OSError 走 `humanize_error`，不能把原始 errno 直接丢给用户。"""
    server, _ = _register(save_raises=OSError('磁盘空间不足'))
    out = _run(server.handlers['save_settings']({'output_dir': '/tmp/ok'}))
    assert out['success'] is False
    assert out['error']
