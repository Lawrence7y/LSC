import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python-backend"))

from ws_auth import (
    extract_token_from_path,
    is_origin_allowed,
    is_ws_token_required,
    validate_ws_token,
)


def test_origin_localhost_ok():
    assert is_origin_allowed("http://localhost:5173") is True
    assert is_origin_allowed("http://127.0.0.1:9876") is True
    assert is_origin_allowed("null") is True


def test_origin_prefix_bypass_rejected():
    assert is_origin_allowed("http://localhost.attacker.com") is False
    assert is_origin_allowed("http://127.0.0.1.evil.com") is False
    assert is_origin_allowed("https://example.com") is False
    assert is_origin_allowed("") is False


def test_extract_token_from_path():
    assert extract_token_from_path("/?token=abc") == "abc"
    assert extract_token_from_path("/?token=abc&x=1") == "abc"
    assert extract_token_from_path("/") is None


def test_validate_token(monkeypatch):
    monkeypatch.setenv("LSC_WS_TOKEN", "secret-token-value")
    monkeypatch.setenv("LSC_WS_TOKEN_REQUIRED", "1")
    assert validate_ws_token("secret-token-value") is True
    assert validate_ws_token("wrong") is False
    assert validate_ws_token("") is False


def test_token_not_required(monkeypatch):
    monkeypatch.setenv("LSC_WS_TOKEN_REQUIRED", "0")
    assert is_ws_token_required() is False
    assert validate_ws_token("") is True


def test_validate_token_required_but_unset(monkeypatch):
    monkeypatch.setenv("LSC_WS_TOKEN_REQUIRED", "1")
    monkeypatch.delenv("LSC_WS_TOKEN", raising=False)
    assert validate_ws_token("anything") is False


# ── SEC-04：file:// Origin 收紧 ──────────────────────────────────────


def test_file_origin_rejected_by_default(monkeypatch):
    """`file://` 来源默认拒绝（SEC-04）。

    旧实现对 `null` / `file://` **无条件放行**，于是任何本地 HTML 文件
    （双击打开即可）都能通过 Origin 检查。现在 `file://` 需显式开启。
    """
    monkeypatch.delenv("LSC_ALLOW_FILE_ORIGIN", raising=False)
    assert is_origin_allowed("file://") is False
    assert is_origin_allowed("file:///C:/Windows/evil.html") is False
    assert is_origin_allowed("file:///tmp/x.html") is False


def test_file_origin_can_be_explicitly_allowed(monkeypatch):
    """调试时可用环境变量放开 —— 但必须显式。"""
    monkeypatch.setenv("LSC_ALLOW_FILE_ORIGIN", "1")
    assert is_origin_allowed("file://") is True
    assert is_origin_allowed("file:///tmp/x.html") is True


def test_null_origin_still_allowed(monkeypatch):
    """`null` 必须保留：Electron `loadFile()` 的渲染器就是发 `null`。

    它无法区分"我们的界面"与"别的本地页面" —— 这正是为什么 **token 才是
    主防线**（首帧 auth + hmac.compare_digest + 仅绑定 loopback）。
    """
    monkeypatch.delenv("LSC_ALLOW_FILE_ORIGIN", raising=False)
    assert is_origin_allowed("null") is True


def test_dev_server_origins_still_work(monkeypatch):
    """收紧不影响开发：Vite 走 http，不是 file://。"""
    monkeypatch.delenv("LSC_ALLOW_FILE_ORIGIN", raising=False)
    assert is_origin_allowed("http://localhost:5173") is True
    assert is_origin_allowed("http://127.0.0.1:9876") is True
