"""WebSocket Origin + token helpers for LSC backend."""
from __future__ import annotations

import hmac
import os
from urllib.parse import parse_qs, urlparse

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def is_origin_allowed(origin: str) -> bool:
    """Origin 白名单（SEC-04）。

    **为什么 ``null`` / ``file://`` 必须放行**：打包版 Electron 用 ``loadFile()``
    （file:// 页面）加载渲染层，Chromium 对这类页面的跨源请求发 ``Origin: null``
    （沙箱化 iframe / data: / file: 文档），不同 Electron 版本与场景下也可能是
    ``file://``。把它们判成非法会让**打包版直接连不上后端**（现场表现是界面全灰、
    房间转圈），而它们与本地回环 http 来源在威胁模型上等价：都是本机进程。

    **代价与主防线**：Origin 因此**不是**安全边界 —— 本机任意 HTML 文件都能通过这一层。
    真正的门是 token：握手后必须发 ``auth`` 且 ``validate_ws_token()`` 通过
    （``LSC_WS_TOKEN``，``LSC_WS_TOKEN_REQUIRED`` 默认 1；调用点见 server.py 的
    ``is_origin_allowed(origin)`` 与 ``validate_ws_token(token)``）。
    **不要为了"更安全"收紧这两项**：收紧等于同时打断打包版与开发版，而真正的
    访问控制仍在 token 上。见 CLAUDE.md §2.2。
    """
    if not origin:
        return False
    if origin in {"null", "file://"}:
        return True
    try:
        parsed = urlparse(origin)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOCAL_HOSTS


def is_ws_token_required() -> bool:
    return os.environ.get("LSC_WS_TOKEN_REQUIRED", "1").strip() not in ("0", "false", "False", "no")


def expected_ws_token() -> str:
    return os.environ.get("LSC_WS_TOKEN", "") or ""


def extract_token_from_path(path: str | None) -> str | None:
    if not path:
        return None
    if "://" in path:
        query = urlparse(path).query
    elif "?" in path:
        query = path.split("?", 1)[1]
    else:
        query = urlparse(f"ws://x{path}").query
    vals = parse_qs(query).get("token") or []
    return vals[0] if vals else None


def validate_ws_token(provided: str | None) -> bool:
    if not is_ws_token_required():
        return True
    expected = expected_ws_token()
    if not expected:
        return False
    return hmac.compare_digest(provided or "", expected)
