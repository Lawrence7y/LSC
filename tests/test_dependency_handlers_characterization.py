"""MNT-01 特征测试：`check_dependencies` 的**当前行为**。

这三条不变量是现场事故换来的：
- 缓存：不缓存会让 SplashScreen + Settings 各跑一次 `-version`（各 5s 超时）；
- executor：冷调用内联会冻结所有房间消息 10s+；
- `encoder_caps`：只报 NVENC 会让设置页出现「NVENC 不可用」与
  「默认编码器 h264_nvenc（推荐）」并存的矛盾（BUG-04/06）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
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


def _register(*, caps=None, caps_raises=None, ffmpeg_ok=True):
    from handlers import dependency_handlers as dh

    server = _FakeServer()
    calls = {'run_hidden': 0, 'executor': 0}
    # 探测逻辑用 `os.path.isfile` 判可用，所以路径必须真实存在。
    # 用一个稳定的临时文件（不是 NamedTemporaryFile 句柄），测试结束自然回收。
    real = os.path.join(tempfile.gettempdir(), 'lsc_fake_ffmpeg.exe')
    if not os.path.exists(real):
        with open(real, 'wb'):
            pass
    cfg = SimpleNamespace(
        ffmpeg_path=real if ffmpeg_ok else '',
        ffprobe_path=real if ffmpeg_ok else '',
    )

    class _Exec:
        """占位对象：真正的同步化由 `_call` 替换 `loop.run_in_executor` 完成。"""

    def _run_hidden(cmd, **kwargs):
        calls['run_hidden'] += 1
        return SimpleNamespace(returncode=0, stdout=f"{cmd[0]} version 6.1\nsecond line")

    dh.register_dependency_handlers(
        server,
        bridge_executor=_Exec(),
        load_config=lambda: cfg,
        run_hidden=_run_hidden,
        prepare_launch=lambda exe: ({}, 0, None),
    )
    # 编码器探测走真实模块，用 monkeypatch 替换 describe_capabilities
    if caps_raises is not None:
        import lsc.utils.encoder_caps as ec
        ec.describe_capabilities = lambda: (_ for _ in ()).throw(caps_raises)  # type: ignore[assignment]
    elif caps is not None:
        import lsc.utils.encoder_caps as ec
        ec.describe_capabilities = lambda: caps  # type: ignore[assignment]
    return server, calls


def _run(handler):
    """handler 内部用 run_in_executor；给它一个真正的 loop 会阻塞。
    用 asyncio.run 跑，并让 executor 同步返回。"""
    return asyncio.run(handler({}))


_EXECUTOR_CALLS = {'n': 0}


def _install_sync_executor():
    """把 run_in_executor 换成同步执行，避免 asyncio 默认线程池的时序问题。"""
    loop = asyncio.new_event_loop()

    async def _fake_run_in_executor(executor, func, *args):
        _EXECUTOR_CALLS['n'] += 1
        return func(*args)

    loop.run_in_executor = _fake_run_in_executor  # type: ignore[assignment]
    return loop


def _call(handler):
    _EXECUTOR_CALLS['n'] = 0
    loop = _install_sync_executor()
    try:
        return loop.run_until_complete(handler({}))
    finally:
        loop.close()


# ── 结构 ────────────────────────────────────────────────────────────


def test_check_dependencies_is_registered() -> None:
    server, _ = _register(caps={'encoders': {}, 'auto_resolves_to': 'libx264'})
    assert 'check_dependencies' in server.handlers


# ── 载荷形状 ────────────────────────────────────────────────────────


def test_reports_all_expected_components() -> None:
    server, _ = _register(caps={'encoders': {}, 'auto_resolves_to': 'libx264'})
    out = _call(server.handlers['check_dependencies'])

    assert out['success'] is True
    deps = out['dependencies']
    for key in ('ffmpeg', 'ffprobe', 'nvenc', 'encoder_caps', 'python'):
        assert key in deps, f"缺少 {key}"
    # run_hidden 的 stdout 首行被原样取用（只取第一行，不保留换行后的内容）
    assert deps['ffmpeg']['version'].endswith('version 6.1')
    assert deps['python']['available'] is True


def test_encoder_caps_is_passed_through() -> None:
    """设置页靠 `encoder_caps` 显示「实际将使用」并把不可用项置灰（UI-05）。"""
    caps = {'encoders': {'h264_nvenc': {'available': False}}, 'auto_resolves_to': 'libx264'}
    server, _ = _register(caps=caps)
    out = _call(server.handlers['check_dependencies'])
    assert out['dependencies']['encoder_caps'] == caps
    assert out['dependencies']['nvenc']['available'] is False


def test_nvenc_reflects_encoder_caps_not_a_separate_probe() -> None:
    """`nvenc.available` 必须来自 `encoder_caps`，不能另开一路探测。

    两路分开就会重演「NVENC 不可用 / 默认 h264_nvenc（推荐）」并存的矛盾。
    """
    caps = {'encoders': {'h264_nvenc': {'available': True}}, 'auto_resolves_to': 'h264_nvenc'}
    server, _ = _register(caps=caps)
    out = _call(server.handlers['check_dependencies'])
    assert out['dependencies']['nvenc']['available'] is True
    assert out['dependencies']['nvenc']['version'] == 'h264_nvenc'


def test_encoder_caps_failure_degrades_to_libx264() -> None:
    """探测抛异常时降级成 libx264，不得让整个 check_dependencies 失败。"""
    server, _ = _register(caps_raises=RuntimeError('no ffmpeg'))
    out = _call(server.handlers['check_dependencies'])
    assert out['success'] is True
    assert out['dependencies']['encoder_caps']['auto_resolves_to'] == 'libx264'


def test_ffmpeg_missing_still_returns_shape(monkeypatch) -> None:
    """没有 ffmpeg 时字段仍齐全（`available: False`），前端不必判空分支。"""
    # cfg 路径为空时会回落 `shutil.which('ffmpeg')`；本机装了 ffmpeg，
    # 不挡掉的话这条会走成"可用"分支。
    from handlers import dependency_handlers as dh
    monkeypatch.setattr(dh.shutil, 'which', lambda _name: None)
    server, _ = _register(caps={'encoders': {}, 'auto_resolves_to': 'libx264'}, ffmpeg_ok=False)
    out = _call(server.handlers['check_dependencies'])
    assert out['dependencies']['ffmpeg']['available'] is False
    assert out['dependencies']['ffmpeg']['version'] == ''


# ── 缓存 ────────────────────────────────────────────────────────────


def test_second_call_hits_cache() -> None:
    """30s 内重复调用不得再跑子进程（SplashScreen + Settings 各发一次）。"""
    server, calls = _register(caps={'encoders': {}, 'auto_resolves_to': 'libx264'})
    _call(server.handlers['check_dependencies'])
    first_round = calls['run_hidden']
    assert first_round >= 2, "首次应探测 ffmpeg + ffprobe"

    _call(server.handlers['check_dependencies'])
    assert calls['run_hidden'] == first_round, "命中缓存后不得再起子进程"


def test_cache_expires_after_ttl(monkeypatch) -> None:
    from handlers import dependency_handlers as dh

    server, calls = _register(caps={'encoders': {}, 'auto_resolves_to': 'libx264'})
    _call(server.handlers['check_dependencies'])
    first_round = calls['run_hidden']

    # 把"现在"推到 TTL 之后
    real_time = dh.time.time
    monkeypatch.setattr(dh.time, 'time', lambda: real_time() + dh.DEPS_CHECK_CACHE_TTL + 1)
    _call(server.handlers['check_dependencies'])
    assert calls['run_hidden'] > first_round, "过期后必须重新探测"


# ── executor ────────────────────────────────────────────────────────


def test_probe_runs_off_the_event_loop() -> None:
    """子进程探测必须在 executor 里跑，否则冷调用冻结所有房间消息 10s+。"""
    server, _ = _register(caps={'encoders': {}, 'auto_resolves_to': 'libx264'})
    _call(server.handlers['check_dependencies'])
    assert _EXECUTOR_CALLS['n'] >= 1, "探测未经 executor —— 会阻塞事件循环"
