"""WebSocket Origin + token helpers for LSC backend."""
from __future__ import annotations

import hmac
import os
from urllib.parse import parse_qs, urlparse

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _packaged() -> bool:
    """是否运行在打包版（Electron 主进程注入 LSC_PACKAGED，取 app.isPackaged）。"""
    return os.environ.get("LSC_PACKAGED", "").strip() == "1"


def is_origin_allowed(origin: str) -> bool:
    """Origin 白名单（SEC-04）。

    **Token 才是主防线**：首帧 `auth` 消息必须携带主进程生成的随机 token
    （`hmac.compare_digest`）。Origin 校验是**纵深防御**，用于挡掉
    "本机其它网页/脚本误连"这一类，不承担鉴权职责。

    收紧点（2026-11）：旧实现对 ``null`` / ``file://`` **无条件放行**，
    于是任何本地 HTML 文件（双击打开即可）都能通过 Origin 检查 —— 只要它
    拿到 token（例如从日志/环境变量泄露）。现在：

    - ``file://`` / ``null``：**打包版只放行 ``null``**（Electron `loadFile()`
      在部分 Chromium 版本下发送 `null`，见 `server.py` 的注释），
      `file://` 这种带路径的来源一律拒绝 —— 真正需要它的是开发用 Vite，
      而 Vite 走的是 http，不是 file://。
    - http/https 仍只允许 loopback（开发服务器）。

    环境变量 ``LSC_ALLOW_FILE_ORIGIN=1`` 可放开 `file://`（仅调试用）。
    """
    if not origin:
        return False
    allow_file = os.environ.get("LSC_ALLOW_FILE_ORIGIN", "").strip() == "1"
    if origin == "null":
        # 打包版与开发版都接受：Chromium 对 file:// 文档的 Origin 就是 null，
        # 且无法从中区分"我们的界面"与"别的本地页面" —— 这正是为什么
        # token 才是主防线。
        return True
    if origin == "file://" or origin.startswith("file://"):
        return allow_file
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
