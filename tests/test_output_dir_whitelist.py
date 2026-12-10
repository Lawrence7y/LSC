from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import pytest

_backend_dir = os.path.join(os.path.dirname(__file__), "..", "python-backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from handlers import room_handler as rh

# 两个 save_settings 拒绝用例原先硬编码 r"C:\Windows\System32"：该路径只在 Windows 上
# 被 room_handler 的守卫拒绝，在 Linux 上会被当成普通相对路径而放行（实测允许），
# 用例于是在 Linux CI 上必红。取"两个平台都必然被拒"的路径，断言不变：
#   Windows → SYSTEMROOT\System32 命中系统根黑名单；
#   POSIX   → 模块级 /etc 前缀检查是无条件的（room_handler.py:4146-4148）。
_DISALLOWED_OUTPUT_DIR = (
    os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
    if sys.platform == "win32"
    else "/etc"
)


@pytest.mark.parametrize(
    "path",
    [
        os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32"),
        "/etc",
        "/etc/passwd",
        r"C:\Program Files",
    ],
)
def test_is_allowed_output_dir_rejects_system_paths(path: str) -> None:
    assert rh._is_allowed_output_dir(path) is False


def test_is_allowed_output_dir_allows_home_lsc_recordings() -> None:
    allowed = os.path.join(os.path.expanduser("~"), "LSC", "recordings")
    assert rh._is_allowed_output_dir(allowed) is True
    assert rh._is_allowed_output_dir("~/LSC/recordings") is True


@pytest.mark.parametrize(
    "path,allowed",
    [
        pytest.param("D:\\desktop\\新建文件夹 (2)", True, id="windows-subdir"),
        pytest.param("E:\\videos\\clips", True, id="windows-subdir-2"),
        # POSIX 把 "D:\\" 当普通相对路径（os.path.splitdrive("D:\\") == ("", "D:\\")），
        # 盘符根守卫自然不触发；盘符语义只在 win32 上存在，故拒绝行为放到
        # test_is_allowed_output_dir_rejects_drive_roots 里按平台断言。
        pytest.param("D:\\", sys.platform != "win32", id="drive-root"),
    ],
)
def test_is_allowed_output_dir_allows_user_data_drives(path: str, allowed: bool) -> None:
    """用户数据盘（非系统盘）的导出目录必须合法，不得误伤。

    2026-09-22 决策后 "D:\\"（盘符根）在 Windows 上改为**拒绝**（见下一个用例），
    仅当路径被解析为普通相对路径（POSIX）时才仍属允许——所以此处期望值随平台取反。
    """
    assert rh._is_allowed_output_dir(path) is allowed


@pytest.mark.skipif(
    sys.platform != "win32",
    reason=(
        "盘符根/UNC 共享根是 Windows 专有语义：POSIX 上 os.path.splitdrive() 恒为空，"
        "而 room_handler 的守卫正是靠 splitdrive 判定盘符根，'D:\\' 在 Linux 上"
        "只是普通相对路径（实测 _is_allowed_output_dir 返回 True）。"
        "该平台不适用本断言，故跳过而非放宽。"
    ),
)
@pytest.mark.parametrize(
    "path",
    [
        "D:\\",
        "C:/",
        "\\\\server\\share",
    ],
)
def test_is_allowed_output_dir_rejects_drive_roots(path: str) -> None:
    """盘符根与 UNC 共享根必须拒绝。

    依据 2026-09-22 决策（room_handler.py:4162-4165）："禁止盘符根与 UNC 共享根
    （C:\\ / D:/ / \\\\server\\share），要求至少一层子目录"。
    该守卫（6529bd49d / 2026-09-22）晚于本文件原始用例（284151a4f / 2026-07-29
    把 "D:\\" 列为允许档位），属有意收紧 —— 旧期望已过期，见 NEW-01。
    """
    assert rh._is_allowed_output_dir(path) is False


def test_is_allowed_output_dir_rejects_empty_and_non_string() -> None:
    assert rh._is_allowed_output_dir("") is False
    assert rh._is_allowed_output_dir("   ") is False
    assert rh._is_allowed_output_dir(None) is False  # type: ignore[arg-type]


def test_save_settings_rejects_disallowed_output_dir(monkeypatch, tmp_path) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(rh, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(rh, "_settings_cache", None)
    monkeypatch.setattr(rh, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(rh, "_settings_cache_time", 0.0)

    base = rh.load_settings()
    with pytest.raises(ValueError, match="导出目录不在允许范围内"):
        rh.save_settings({**base, "output_dir": _DISALLOWED_OUTPUT_DIR})

    assert not settings_file.exists()


def test_save_settings_allows_home_lsc_recordings(monkeypatch, tmp_path) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(rh, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(rh, "_settings_cache", None)
    monkeypatch.setattr(rh, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(rh, "_settings_cache_time", 0.0)

    allowed = os.path.join(os.path.expanduser("~"), "LSC", "recordings")
    base = rh.load_settings()
    rh.save_settings({**base, "output_dir": allowed})

    assert settings_file.is_file()
    assert rh.load_settings()["output_dir"] == allowed


@pytest.mark.asyncio
async def test_handle_save_settings_rejects_disallowed_without_writing(monkeypatch, tmp_path) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(rh, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(rh, "_settings_cache", None)
    monkeypatch.setattr(rh, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(rh, "_settings_cache_time", 0.0)

    server = MagicMock()
    bridge = MagicMock()
    handlers: dict = {}

    def on(event_name):
        def decorator(fn):
            handlers[event_name] = fn
            return fn
        return decorator

    server.on = on
    rh.register_room_handlers(server, bridge)

    base = rh.load_settings()
    result = await handlers["save_settings"]({**base, "output_dir": _DISALLOWED_OUTPUT_DIR})

    assert result == {"success": False, "error": "导出目录不在允许范围内"}
    assert not settings_file.exists()
