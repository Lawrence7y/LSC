"""MNT-01 总守卫：`register_room_handlers` 的路由完整性。

`room_handler.py` 的 `@server.on` 从 29 降到 2，期间把 20+ 条消息迁到
11 个子模块。这种规模的重排最容易出两类事故：

1. **漏注册** —— 某个消息搬过去了但忘了调用 `register_*_handlers`，
   前端发过去得到 `Unknown message type`（用户侧表现为「按钮没反应」）；
2. **重复注册** —— 新旧两处都还在，`server.on` 会抛 `ValueError`，
   后端**整个起不来**。

本用例把这两条都钉住：真实调用一次 `register_room_handlers`，
用拒绝重复注册的假 server 收集全部路由，然后核对清单。
"""
from __future__ import annotations

import asyncio
import os
import sys
from unittest.mock import MagicMock

import pytest

_python_backend = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)


class _StrictServer:
    """拒绝重复注册的假 server —— 与真实 `server.on` 语义一致。"""

    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}
        self.has_connect = False

    def on(self, name):
        def decorator(fn):
            if name in self.handlers:
                raise ValueError(f"duplicate registration: {name}")
            self.handlers[name] = fn
            return fn
        return decorator

    def on_connect(self, fn):
        self.has_connect = True
        return fn


@pytest.fixture(scope="module")
def registered():
    from handlers import room_handler as rh

    server = _StrictServer()
    bridge = MagicMock()
    bridge.manager = MagicMock()
    # 真实注册一次；任何重复注册都会在这里抛 ValueError
    rh.register_room_handlers(server, bridge)
    return server


# 本轮 MNT-01 迁出的消息（分布在 11 个子模块里）
EXTRACTED_MESSAGES = (
    # room_ops_handlers
    'set_mark_in', 'set_mark_out', 'toggle_play_pause', 'get_disk_usage',
    'get_system_stats', 'start_recording_review', 'close_recording_review',
    'set_preview_muted',
    # settings_handlers
    'get_settings', 'save_settings',
    # dependency_handlers
    'check_dependencies',
    # room_list_handlers
    'get_rooms', 'refresh_room_status', 'validate_room_url', 'validate_room_urls',
    # preview_clock_handlers
    'seek', 'set_preview_clock',
    # clip_preview_handlers
    'render_clip_preview',
    # mse_init_handlers
    'request_mse_init',
    # room_lifecycle_handlers
    'add_room', 'connect_room', 'disconnect_room', 'remove_room', 'save_rooms',
    # mse_backpressure_handlers
    'mse_backpressure',
    # clip_management_handlers
    'delete_clip',
    # preview_quality_handlers
    'set_preview_quality',
)


def test_no_duplicate_registration(registered) -> None:
    """`_StrictServer` 在重复注册时抛异常 —— 能跑到这里就说明没有重复。"""
    assert len(registered.handlers) > 0


def test_all_extracted_messages_still_registered(registered) -> None:
    missing = [m for m in EXTRACTED_MESSAGES if m not in registered.handlers]
    assert not missing, f"以下消息搬走后忘了注册: {missing}"


def test_handlers_are_callable(registered) -> None:
    for name, fn in registered.handlers.items():
        assert asyncio.iscoroutinefunction(fn), f"{name} 不是 async handler"


def test_on_connect_still_registered(registered) -> None:
    """`on_connect` 是唯一还留在 room_handler 的注册点（推送初始房间快照）。"""
    assert registered.has_connect is True


def test_route_count_is_stable(registered) -> None:
    """路由总数锁定 —— 大幅变动应当是有意的（新增/删除消息），不是搬迁漏项。

    改这个数字时请同时确认：新消息是否也需要一条特征测试？
    """
    assert len(registered.handlers) == 62, (
        f"路由数从 62 变到 {len(registered.handlers)}；"
        "若是有意增删消息请更新本断言，否则说明搬迁漏了/多了注册"
    )


def test_room_handler_keeps_only_two_server_decorators() -> None:
    """结构守卫：`room_handler` 里应只剩 `on_connect` 与 `enable_preview`。

    `enable_preview`（913 行，约 50 个闭包依赖）是**明确不拆**的，
    不是遗漏 —— 见 docs/baseline.md §21.15。
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1]
           / "python-backend" / "handlers" / "room_handler.py").read_text(encoding="utf-8")
    assert src.count("@server.on(") == 1, "`enable_preview` 之外不应再有 @server.on"
    assert src.count("@server.on_connect") == 1
