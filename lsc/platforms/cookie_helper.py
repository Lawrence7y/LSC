"""B站/抖音/虎牙/海外平台直播流 Cookie 认证支持。"""
import ctypes
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable

from .redaction import redact_text

_log = logging.getLogger(__name__)


def _is_http_header_safe(value: str) -> bool:
    """HTTP 头（含 Cookie）必须可被 latin-1 编码；含 \\ufffd 的脏值一律拒绝。"""
    if not value or "\ufffd" in value:
        return False
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _sanitize_cookie_map(cookies: dict[str, str]) -> dict[str, str]:
    """过滤无法写入 HTTP Cookie 头的键值，避免 urllib latin-1 编码崩溃。"""
    cleaned: dict[str, str] = {}
    dropped = 0
    for key, value in (cookies or {}).items():
        if not isinstance(key, str) or not isinstance(value, str):
            dropped += 1
            continue
        if _is_http_header_safe(key) and _is_http_header_safe(value):
            cleaned[key] = value
        else:
            dropped += 1
    if dropped:
        _log.warning(
            "已丢弃 %d 个无效 Cookie（含解密失败产生的 \\ufffd 或非 latin-1 字符）",
            dropped,
        )
    return cleaned


_DPAPI_PREFIX = b"ENC:DPAPI:"


# ── Windows DPAPI（ctypes 直调 crypt32，不依赖 pywin32）──────────────────
# 为什么不用 win32crypt：安装包里的 Python 是 embeddable 发行版，靠 `._pth`
# 静态指定 sys.path，**不会执行 site.py**，因此 pywin32 的 .pth/postinstall DLL
# 注册机制失效，`import win32crypt` 在成品包里极易失败。DPAPI 本身就是
# crypt32.dll 的两个导出函数，Windows 系统自带，用 ctypes 直接调，零依赖、
# 零安装，embedded Python 下同样可用。


class _DataBlob(ctypes.Structure):
    """与 Win32 `DATA_BLOB` 对齐的内存块描述。"""

    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _last_error() -> int:
    """取 Win32 最后错误码；非 Windows 返回 0（`ctypes.GetLastError` 是 Windows 专有）。

    mypy 在 Linux 上会对 `ctypes.GetLastError` 报 attr-defined（CI lint 就跑在 ubuntu），
    这次一起修掉：统一走 getattr 兜底。
    """
    getter = getattr(ctypes, "GetLastError", None)
    return int(getter()) if callable(getter) else 0


def _dpapi_libraries() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    """取 crypt32/kernel32 句柄；非 Windows 或库缺失时抛 OSError。"""
    if sys.platform != "win32":
        raise OSError("DPAPI 仅在 Windows 可用")
    windll = getattr(ctypes, "windll", None)
    if windll is None:  # pragma: no cover - 只在非 Windows 触发
        raise OSError("ctypes.windll 不可用")
    return windll.crypt32, windll.kernel32


def _dpapi_protect(data: bytes, description: str = "LSC_COOKIE") -> bytes:
    """用当前登录用户的 DPAPI 主密钥加密。失败抛 OSError。"""
    crypt32, kernel32 = _dpapi_libraries()
    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        ctypes.c_wchar_p(description),
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptProtectData failed (err={_last_error()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    """DPAPI 解密。失败抛 OSError（调用方决定如何降级）。"""
    crypt32, kernel32 = _dpapi_libraries()
    buffer = ctypes.create_string_buffer(blob, len(blob))
    blob_in = _DataBlob(len(blob), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData failed (err={_last_error()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _encrypt_dpapi(data: bytes) -> tuple[bytes, str]:
    """用 Windows DPAPI 加密凭据（绑定当前 Windows 登录用户）。

    返回 ``(payload, reason)``：

    - ``reason == ""``：**确实加密了**，payload 以 ``ENC:DPAPI:`` 开头；
    - ``reason != ""``：**没有加密**，payload 就是原始明文，reason 写明原因
      （非 Windows / DPAPI 调用失败），由调用方如实告警，禁止再声称已加密。
    """
    try:
        encrypted = _dpapi_protect(data)
    except Exception as exc:
        return data, f"DPAPI 加密不可用: {redact_text(exc)}"
    return _DPAPI_PREFIX + bytes(encrypted), ""


def _decrypt_dpapi(data: bytes) -> bytes:
    """解密经 Windows DPAPI 加密的凭据。"""
    if data.startswith(_DPAPI_PREFIX):
        try:
            return _dpapi_unprotect(data[len(_DPAPI_PREFIX):])
        except Exception as exc:
            _log.warning("DPAPI 凭据解密失败: %s", redact_text(exc))
            return b"{}"
    return data


def _decrypt_chrome_value(encrypted_value: bytes) -> str:
    """解密 Chrome/Edge 在 Windows 上加密的 Cookie 值。

    Chrome 80+ 使用 DPAPI / AES-GCM 加密 Cookie 值。
    前缀标识加密版本：v10 (Chrome 80-103)、v11 (Chrome 104-119)、
    v20 (Chrome 120+，含 App-Bound Encryption)。

    解密失败时必须返回空字符串，禁止把密文字节用 errors='replace'
    解码成含 \\ufffd 的伪明文——那样会污染 Cookie 头并触发
    ``latin-1 codec can't encode character '\\ufffd'``。
    """
    if not encrypted_value:
        return ""
    # 检测 Chrome 加密前缀 (v10/v11/v20 等 vNN 格式)
    if len(encrypted_value) > 3 and encrypted_value[:1] == b"v" and encrypted_value[1:3].isdigit():
        try:
            # 旧版 Chrome 可能整段走 DPAPI；新版 v20 通常会失败，交由上层回退到文件 Cookie
            text = _dpapi_unprotect(encrypted_value).decode("utf-8")
            return text if _is_http_header_safe(text) else ""
        except Exception as exc:
            _log.debug("DPAPI 解密失败（可忽略，请改用导出的 Cookie 文件）: %s", redact_text(exc))
        return ""
    # 无加密前缀：仅接受干净的 UTF-8/latin-1 明文，绝不 errors='replace'
    try:
        text = encrypted_value.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = encrypted_value.decode("latin-1")
        except Exception:
            return ""
    return text if _is_http_header_safe(text) else ""


def _query_cookie_db(db_path: str, domain: str) -> dict[str, str]:
    """Copy the browser cookie DB and query only the requested domain.

    Uses an exact-match query (``host_key IN (domain, .domain)``) instead
    of a wildcard LIKE to avoid scanning the whole table. The temporary
    copy is always removed in ``finally``.

    在 Windows 上会自动解密 Chrome/Edge 使用 DPAPI 加密的 Cookie 值。
    """
    cookies: dict[str, str] = {}
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
            shutil.copy2(db_path, tmp_path)

        conn = sqlite3.connect(tmp_path)
        try:
            cursor = conn.cursor()
            # 同时查询 value（明文）和 encrypted_value（DPAPI 加密）
            cursor.execute(
                "SELECT name, value, encrypted_value FROM cookies WHERE host_key IN (?, ?)",
                (domain, f".{domain}"),
            )
            for name, value, encrypted_value in cursor.fetchall():
                # 优先使用明文 value；若为空则尝试解密 encrypted_value
                candidate = ""
                if value:
                    candidate = value
                elif encrypted_value:
                    candidate = _decrypt_chrome_value(encrypted_value)
                if (
                    isinstance(name, str)
                    and isinstance(candidate, str)
                    and _is_http_header_safe(name)
                    and _is_http_header_safe(candidate)
                ):
                    cookies[name] = candidate
        finally:
            conn.close()
    except Exception as exc:
        _log.debug("Failed to query cookie DB %s: %s", db_path, redact_text(exc))
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception as exc:
                _log.debug("操作异常（已忽略）: %s", redact_text(exc))
    return cookies


def get_chrome_cookies_for_domain(domain: str) -> dict[str, str]:
    """从Chrome浏览器获取指定域名的cookies。

    注意: 这需要Chrome已关闭，或者使用复制数据库的方式。
    """
    cookies = {}

    # Chrome cookie数据库路径
    chrome_paths = [
        os.path.expanduser(r"~\AppData\Local\Google\Chrome\User Data\Default\Cookies"),
        os.path.expanduser(r"~\AppData\Local\Google\Chrome\User Data\Default\Network\Cookies"),
    ]

    for chrome_path in chrome_paths:
        if not os.path.exists(chrome_path):
            continue
        cookies = _query_cookie_db(chrome_path, domain)
        if cookies:
            break

    return cookies


def get_edge_cookies_for_domain(domain: str) -> dict[str, str]:
    """从Edge浏览器获取指定域名的cookies。"""
    cookies = {}

    edge_paths = [
        os.path.expanduser(r"~\AppData\Local\Microsoft\Edge\User Data\Default\Cookies"),
        os.path.expanduser(r"~\AppData\Local\Microsoft\Edge\User Data\Default\Network\Cookies"),
    ]

    for edge_path in edge_paths:
        if not os.path.exists(edge_path):
            continue
        cookies = _query_cookie_db(edge_path, domain)
        if cookies:
            break

    return cookies


def load_cookies_from_file(cookie_file: str) -> dict[str, str]:
    """从cookie文件加载cookies。

    支持格式:
    - Netscape/Mozilla cookie jar格式
    - JSON格式
    """
    cookies: dict[str, str] = {}

    if not os.path.exists(cookie_file):
        return cookies

    try:
        with open(cookie_file, "rb") as f:
            raw_bytes = f.read()
        decrypted_bytes = _decrypt_dpapi(raw_bytes)
        content = decrypted_bytes.decode("utf-8", errors="ignore")

        # 尝试JSON格式
        stripped = content.strip()
        if stripped.startswith("{"):
            data = json.loads(content)
            if isinstance(data, dict):
                return _sanitize_cookie_map(
                    {str(k): str(v) for k, v in data.items() if v is not None}
                )
            return {}
        # #37: JSON array format (browser extension export)
        if stripped.startswith("["):
            arr = json.loads(content)
            if isinstance(arr, list):
                result = {}
                for entry in arr:
                    if isinstance(entry, dict):
                        name = entry.get("name")
                        value = entry.get("value")
                        if name and value is not None:
                            result[str(name)] = str(value)
                _log.info("loaded %d cookies from JSON array", len(result))
                return _sanitize_cookie_map(result)
            return {}

        # 尝试Netscape格式
        for line in content.split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                name = parts[5]
                value = parts[6]
                cookies[name] = value

    except Exception as e:
        _log.warning("读取cookie文件失败: %s", e)

    return _sanitize_cookie_map(cookies)


def get_bilibili_cookies() -> dict[str, str]:
    """获取B站的cookies。

    优先级:
    1. 环境变量 LSC_BILIBILI_COOKIES (JSON格式)
    2. 配置文件 ~/.lsc/cookies/bilibili.json
    3. 浏览器cookies (Chrome/Edge)
    """
    # 1. 环境变量
    env_cookies = os.environ.get("LSC_BILIBILI_COOKIES")
    if env_cookies:
        try:
            data = json.loads(env_cookies)
            if isinstance(data, dict):
                cleaned = _sanitize_cookie_map(
                    {str(k): str(v) for k, v in data.items() if v is not None}
                )
                if cleaned:
                    return cleaned
        except Exception as exc:
            _log.warning("LSC_BILIBILI_COOKIES 环境变量 JSON 解析失败: %s", redact_text(exc))

    # 2. 配置文件
    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, "bilibili.json")
    if os.path.exists(cookie_file):
        cookies = load_cookies_from_file(cookie_file)
        if cookies:
            return cookies

    # 3. 浏览器cookies
    import sys
    cookies = get_chrome_cookies_for_domain("bilibili.com")
    if not cookies:
        cookies = get_edge_cookies_for_domain("bilibili.com")
    cookies = _sanitize_cookie_map(cookies)

    if sys.platform == "win32":
        if not cookies:
            _log.warning(
                "未找到有效的B站Cookie。在Windows平台下由于浏览器加密与文件共享锁定限制，"
                "自动提取可能失效。建议手动登录B站并使用浏览器插件导出Cookie文件到 ~/.lsc/cookies/bilibili.json"
            )
        elif not cookies.get("SESSDATA"):
            _log.warning(
                "检测到浏览器中的B站Cookie值（如 SESSDATA）为空（受Windows浏览器安全加密限制）。"
                "如需录制高画质流，请使用浏览器插件将Cookie导出为JSON，并保存到 ~/.lsc/cookies/bilibili.json"
            )

    return cookies


def get_douyin_cookies() -> dict[str, str]:
    """获取抖音的cookies。

    抖音反爬系统（验证中间页/CAPTCHA）会在请求没有登录态时拦截，
    返回验证页面而非直播间数据，导致SSR解析失败、所有房间显示"未开播"。

    优先级:
    1. 环境变量 LSC_DOUYIN_COOKIES (JSON格式)
    2. 配置文件 ~/.lsc/cookies/douyin.json
    3. 浏览器cookies (Chrome/Edge，域名 douyin.com / live.douyin.com)
    """
    # 1. 环境变量
    env_cookies = os.environ.get("LSC_DOUYIN_COOKIES")
    if env_cookies:
        try:
            data = json.loads(env_cookies)
            if isinstance(data, dict):
                cleaned = _sanitize_cookie_map(
                    {str(k): str(v) for k, v in data.items() if v is not None}
                )
                if cleaned:
                    return cleaned
        except Exception as exc:
            _log.warning("LSC_DOUYIN_COOKIES 环境变量 JSON 解析失败: %s", redact_text(exc))

    # 2. 配置文件
    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, "douyin.json")
    if os.path.exists(cookie_file):
        cookies = load_cookies_from_file(cookie_file)
        if cookies:
            return cookies

    # 3. 浏览器cookies — 依次尝试 douyin.com 和 live.douyin.com 两个域名
    cookies = get_chrome_cookies_for_domain("douyin.com")
    if not cookies:
        cookies = get_chrome_cookies_for_domain("live.douyin.com")
    if not cookies:
        cookies = get_edge_cookies_for_domain("douyin.com")
    if not cookies:
        cookies = get_edge_cookies_for_domain("live.douyin.com")
    cookies = _sanitize_cookie_map(cookies)

    if not cookies:
        _log.warning(
            "未找到抖音Cookie。抖音反爬系统会在无登录态时返回验证页面（而非直播数据），"
            "导致所有房间显示\"未开播\"。建议：在浏览器登录抖音后，"
            "使用插件导出Cookie为JSON保存到 ~/.lsc/cookies/douyin.json，"
            "或设置环境变量 LSC_DOUYIN_COOKIES。"
        )

    return cookies


def get_huya_cookies() -> dict[str, str]:
    """获取虎牙 cookies。

    虎牙公开房间可匿名解析；登录 Cookie 用于页面鉴权，可能拿到更稳的线路。
    优先级:
    1. 环境变量 LSC_HUYA_COOKIES (JSON格式)
    2. 配置文件 ~/.lsc/cookies/huya.json
    3. 浏览器cookies (Chrome/Edge，域名 huya.com)
    """
    env_cookies = os.environ.get("LSC_HUYA_COOKIES")
    if env_cookies:
        try:
            data = json.loads(env_cookies)
            if isinstance(data, dict):
                cleaned = _sanitize_cookie_map(
                    {str(k): str(v) for k, v in data.items() if v is not None}
                )
                if cleaned:
                    return cleaned
        except Exception as exc:
            _log.warning("LSC_HUYA_COOKIES 环境变量 JSON 解析失败: %s", redact_text(exc))

    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, "huya.json")
    if os.path.exists(cookie_file):
        cookies = load_cookies_from_file(cookie_file)
        if cookies:
            return cookies

    cookies = get_chrome_cookies_for_domain("huya.com")
    if not cookies:
        cookies = get_edge_cookies_for_domain("huya.com")
    return _sanitize_cookie_map(cookies)


def _get_platform_cookies(platform: str, env_var: str) -> dict[str, str]:
    """读取海外平台 Cookie：环境变量 JSON 优先，其次 ~/.lsc/cookies/<platform>.json。"""
    env_cookies = os.environ.get(env_var)
    if env_cookies:
        try:
            data = json.loads(env_cookies)
            if isinstance(data, dict):
                cleaned = _sanitize_cookie_map(
                    {str(k): str(v) for k, v in data.items() if v is not None}
                )
                if cleaned:
                    return cleaned
        except Exception as exc:
            _log.warning("%s 环境变量 JSON 解析失败: %s", env_var, redact_text(exc))
    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, f"{platform}.json")
    if os.path.exists(cookie_file):
        cookies = load_cookies_from_file(cookie_file)
        if cookies:
            return cookies
    return {}


def get_twitch_cookies() -> dict[str, str]:
    """获取 Twitch Cookie（可选登录态，用于订阅/受限画质）。"""
    return _get_platform_cookies("twitch", "LSC_TWITCH_COOKIES")


def get_kick_cookies() -> dict[str, str]:
    """获取 Kick Cookie（可选登录态）。"""
    return _get_platform_cookies("kick", "LSC_KICK_COOKIES")


def _overseas_cookie_status(platform: str, env_var: str, cookies: dict[str, str]) -> dict[str, object]:
    cookie_file = os.path.join(os.path.expanduser("~/.lsc/cookies"), f"{platform}.json")
    return {
        "configured": bool(cookies),
        "count": len(cookies),
        "keys": sorted(cookies.keys())[:20],
        "source_file": cookie_file if os.path.exists(cookie_file) else "",
        "has_env": bool(os.environ.get(env_var)),
    }


def get_twitch_cookie_status() -> dict[str, object]:
    """返回 Twitch Cookie 状态，供设置页展示。"""
    return _overseas_cookie_status("twitch", "LSC_TWITCH_COOKIES", get_twitch_cookies())


def get_kick_cookie_status() -> dict[str, object]:
    """返回 Kick Cookie 状态，供设置页展示。"""
    return _overseas_cookie_status("kick", "LSC_KICK_COOKIES", get_kick_cookies())


def _save_overseas_cookies(
    platform: str,
    raw: str,
    status_fn: Callable[[], dict[str, object]],
) -> dict[str, object]:
    cookies = parse_cookie_input(raw)
    if not cookies:
        raise ValueError("未解析到有效 Cookie，请确认格式（JSON 或 name=value; ...）")
    saved = save_cookies(cookies, platform=platform)
    status = status_fn()
    status["encrypted"] = saved["encrypted"]
    status["encryption_reason"] = saved["reason"]
    return status


def save_twitch_cookies_from_text(raw: str) -> dict[str, object]:
    """解析并保存 Twitch Cookie，返回状态。"""
    return _save_overseas_cookies("twitch", raw, get_twitch_cookie_status)


def save_kick_cookies_from_text(raw: str) -> dict[str, object]:
    """解析并保存 Kick Cookie，返回状态。"""
    return _save_overseas_cookies("kick", raw, get_kick_cookie_status)


def parse_cookie_input(raw: str) -> dict[str, str]:
    """解析用户粘贴的 Cookie 文本。

    支持：
    - JSON 对象 ``{"ttwid":"..."}``
    - Cookie Editor / EditThisCookie 数组 ``[{"name":"ttwid","value":"..."}]``
    - 请求头字符串 ``ttwid=...; sessionid=...``
    """
    text = (raw or "").strip()
    if not text:
        return {}

    if text.startswith("{") or text.startswith("["):
        data = json.loads(text)
        if isinstance(data, dict):
            # 兼容 {"cookies":[...]} 包装
            if "cookies" in data and isinstance(data["cookies"], list):
                data = data["cookies"]
            else:
                return _sanitize_cookie_map(
                    {str(k): str(v) for k, v in data.items() if v is not None}
                )
        if isinstance(data, list):
            out: dict[str, str] = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("Name")
                value = item.get("value") if "value" in item else item.get("Value")
                if name is None or value is None:
                    continue
                out[str(name)] = str(value)
            return _sanitize_cookie_map(out)
        raise ValueError("Cookie JSON 格式无效，期望对象或数组")

    # Cookie 头：a=b; c=d
    out = {}
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            out[name] = value
    return _sanitize_cookie_map(out)


def get_douyin_cookie_status() -> dict[str, object]:
    """返回抖音 Cookie 状态，供设置页展示。"""
    cookies = get_douyin_cookies()
    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, "douyin.json")
    return {
        "configured": bool(cookies),
        "count": len(cookies),
        "keys": sorted(cookies.keys())[:20],
        "source_file": cookie_file if os.path.exists(cookie_file) else "",
        "has_env": bool(os.environ.get("LSC_DOUYIN_COOKIES")),
    }


def get_bilibili_cookie_status() -> dict[str, object]:
    """返回 B 站 Cookie 状态，供设置页展示。"""
    cookies = get_bilibili_cookies()
    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, "bilibili.json")
    return {
        "configured": bool(cookies),
        "count": len(cookies),
        "keys": sorted(cookies.keys())[:20],
        "source_file": cookie_file if os.path.exists(cookie_file) else "",
        "has_env": bool(os.environ.get("LSC_BILIBILI_COOKIES")),
    }


def save_douyin_cookies_from_text(raw: str) -> dict[str, object]:
    """解析并保存抖音 Cookie，返回状态。"""
    cookies = parse_cookie_input(raw)
    if not cookies:
        raise ValueError("未解析到有效 Cookie，请确认格式（JSON 或 name=value; ...）")
    # 关键登录态字段提示（不强制，避免插件命名差异误杀）
    important = ("ttwid", "sessionid", "sessionid_ss", "sid_guard", "uid_tt")
    if not any(k in cookies for k in important):
        _log.warning(
            "抖音 Cookie 已保存，但未发现常见登录字段 %s，可能仍会被反爬拦截",
            "/".join(important),
        )
    saved = save_cookies(cookies, platform="douyin")
    status = get_douyin_cookie_status()
    # 明文回退必须让上层（WS 响应）看得见，不能只留在日志里
    status["encrypted"] = saved["encrypted"]
    status["encryption_reason"] = saved["reason"]
    return status


def save_bilibili_cookies_from_text(raw: str) -> dict[str, object]:
    """解析并保存 B 站 Cookie，返回状态。"""
    cookies = parse_cookie_input(raw)
    if not cookies:
        raise ValueError("未解析到有效 Cookie，请确认格式（JSON 或 name=value; ...）")
    important = ("SESSDATA", "bili_jct", "DedeUserID")
    if not any(k in cookies for k in important):
        _log.warning(
            "B站 Cookie 已保存，但未发现常见登录字段 %s，高画质流可能仍受限",
            "/".join(important),
        )
    saved = save_cookies(cookies, platform="bilibili")
    status = get_bilibili_cookie_status()
    # 明文回退必须让上层（WS 响应）看得见，不能只留在日志里
    status["encrypted"] = saved["encrypted"]
    status["encryption_reason"] = saved["reason"]
    return status


def get_huya_cookie_status() -> dict[str, object]:
    """返回虎牙 Cookie 状态，供设置页展示。"""
    cookies = get_huya_cookies()
    config_dir = os.path.expanduser("~/.lsc/cookies")
    cookie_file = os.path.join(config_dir, "huya.json")
    return {
        "configured": bool(cookies),
        "count": len(cookies),
        "keys": sorted(cookies.keys())[:20],
        "source_file": cookie_file if os.path.exists(cookie_file) else "",
        "has_env": bool(os.environ.get("LSC_HUYA_COOKIES")),
    }


def save_huya_cookies_from_text(raw: str) -> dict[str, object]:
    """解析并保存虎牙 Cookie，返回状态。"""
    cookies = parse_cookie_input(raw)
    if not cookies:
        raise ValueError("未解析到有效 Cookie，请确认格式（JSON 或 name=value; ...）")
    important = ("udb_uid", "udb_guid", "udb_oar", "yyuid", "guid")
    if not any(k in cookies for k in important):
        _log.warning(
            "虎牙 Cookie 已保存，但未发现常见登录字段 %s，页面鉴权可能仍受限",
            "/".join(important),
        )
    saved = save_cookies(cookies, platform="huya")
    status = get_huya_cookie_status()
    # 明文回退必须让上层（WS 响应）看得见，不能只留在日志里
    status["encrypted"] = saved["encrypted"]
    status["encryption_reason"] = saved["reason"]
    return status


def cookies_to_header(cookies: dict[str, str]) -> str:
    """将cookies字典转换为HTTP header字符串。"""
    cleaned = _sanitize_cookie_map(cookies)
    return "; ".join(f"{k}={v}" for k, v in cleaned.items())


def save_cookies(
    cookies: dict[str, str],
    platform: str = "bilibili",
    *,
    encrypt: bool | None = None,
) -> dict[str, object]:
    """保存cookies到配置文件（原子写入 + 权限保护 + 可选DPAPI加密）。

    返回实际落盘结果 ``{"encrypted": bool, "reason": str, "path": str}``。
    ``encrypted`` 只在**确实**用 DPAPI 加密时为 True：加密不可用（缺 pywin32 /
    DPAPI 调用失败）时按明文写入并 WARNING 说明原因 —— 意图不再当结果打印。
    读侧保持兼容：明文文件与 ``ENC:DPAPI:`` 前缀文件都能读。
    """
    config_dir = os.path.expanduser("~/.lsc/cookies")
    os.makedirs(config_dir, exist_ok=True)

    cookie_file = os.path.join(config_dir, f"{platform}.json")
    tmp_file = cookie_file + ".tmp"
    should_encrypt = (
        encrypt
        if encrypt is not None
        else os.environ.get("LSC_ENCRYPT_COOKIES", "1").strip().lower() not in ("0", "false", "no")
    )
    encrypted = False
    reason = ""
    if should_encrypt:
        raw_payload = json.dumps(cookies, indent=2, ensure_ascii=False).encode("utf-8")
        payload, reason = _encrypt_dpapi(raw_payload)
        encrypted = not reason
        with open(tmp_file, "wb") as f:
            f.write(payload)
    else:
        reason = "已显式关闭加密（encrypt=False 或 LSC_ENCRYPT_COOKIES=0）"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(cookies, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(tmp_file, 0o600)
    except OSError:
        pass
    os.replace(tmp_file, cookie_file)
    try:
        os.chmod(cookie_file, 0o600)
    except OSError:
        pass

    if encrypted:
        _log.info("Cookies 已用 DPAPI 加密保存到: %s", cookie_file)
    elif should_encrypt:
        _log.warning(
            "DPAPI 加密不可用，Cookies 将以明文保存到: %s（原因: %s）。"
            "DPAPI 依赖系统 crypt32.dll，Windows 上通常可用；若持续失败请检查系统组件。",
            cookie_file,
            reason,
        )
    else:
        _log.info("Cookies 以明文保存到: %s（%s）", cookie_file, reason)
    return {"encrypted": encrypted, "reason": reason, "path": cookie_file}


def clear_cookies(platform: str | None = None) -> bool:
    """安全清除已保存的 Cookie 凭据。"""
    config_dir = os.path.expanduser("~/.lsc/cookies")
    if not os.path.isdir(config_dir):
        return True
    if platform:
        p = os.path.join(config_dir, f"{platform}.json")
        if os.path.isfile(p):
            try:
                os.remove(p)
                _log.info("已删除 %s Cookie 凭据", platform)
            except OSError as e:
                _log.warning("删除 %s Cookie 失败: %s", platform, e)
                return False
        return True
    for fn in os.listdir(config_dir):
        if fn.endswith(".json"):
            try:
                os.remove(os.path.join(config_dir, fn))
            except OSError:
                pass
    _log.info("已清空所有已保存的 Cookie 凭据")
    return True


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG, format="%(message)s")
    _log.info("获取B站cookies...")
    cookies = get_bilibili_cookies()
    _log.info("找到 %d 个cookies", len(cookies))
    if cookies:
        _log.info("Cookies: %s...", list(cookies.keys())[:5])
    else:
        _log.warning("未找到cookies，请手动设置:")
        _log.warning("1. 在浏览器中登录B站")
        _log.warning("2. 按F12打开开发者工具")
        _log.warning("3. 切换到Application/存储标签")
        _log.warning("4. 复制cookies并保存到 ~/.lsc/cookies/bilibili.json")
