"""SEC-01 / SEC-02：Cookie 存储与浏览器导入。

两条不变量：

1. **日志记录实际结果，不是意图**。旧实现打的是 ``encrypted=should_encrypt``，
   而 `_encrypt_dpapi` 在 pywin32 缺失/DPAPI 失败时静默返回明文 ——
   于是"日志说加密了、磁盘上是明文"（SEC-01）。
2. **浏览器 Cookie 只在用户显式触发时读取**（SEC-02 / 决策 D-09）。
   旧行为是未配置时静默读取 Chrome/Edge，且 PRIVACY.md 从未披露。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lsc.platforms import cookie_helper as ch

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cookie_dir(tmp_path, monkeypatch):
    """把 ~/.lsc/cookies 重定向到临时目录，避免污染真实用户数据。"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    # expanduser 在 Windows 上读 USERPROFILE，POSIX 读 HOME；两者都设。
    return fake_home / ".lsc" / "cookies"


# ── 1. 日志记录实际加密结果（SEC-01）────────────────────────────────


def test_log_reports_plaintext_when_dpapi_unavailable(tmp_path, monkeypatch, caplog) -> None:
    """DPAPI 不可用时，日志必须如实说"明文"，不能说"加密"。"""
    monkeypatch.setenv("LSC_ENCRYPT_COOKIES", "1")
    # 模拟 pywin32 缺失：_encrypt_dpapi 原样返回明文
    monkeypatch.setattr(ch, "_encrypt_dpapi", lambda data: data)

    cookie_file = tmp_path / "bilibili.json"
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))

    with caplog.at_level("INFO", logger=ch.__name__):
        ch.save_cookies({"SESSDATA": "abc"}, "bilibili")

    contents = cookie_file.read_bytes()
    assert contents.startswith(b"{"), "未加密时文件应是明文 JSON"
    joined = " ".join(r.getMessage() for r in caplog.records)
    assert "无（明文）" in joined or "明文" in joined, joined
    assert "DPAPI" not in joined.split("加密=")[-1][:6], joined


def test_log_reports_dpapi_when_encryption_succeeds(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("LSC_ENCRYPT_COOKIES", "1")
    monkeypatch.setattr(ch, "_encrypt_dpapi", lambda data: ch._DPAPI_PREFIX + b"ciphertext")
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))

    with caplog.at_level("INFO", logger=ch.__name__):
        ch.save_cookies({"SESSDATA": "abc"}, "bilibili")

    joined = " ".join(r.getMessage() for r in caplog.records)
    assert "DPAPI" in joined, joined


def test_plaintext_fallback_emits_warning(tmp_path, monkeypatch, caplog) -> None:
    """回落到明文必须有 WARNING —— 静默降级是 SEC-01 的另一半。"""
    monkeypatch.setenv("LSC_ENCRYPT_COOKIES", "1")
    monkeypatch.setattr(ch, "_encrypt_dpapi", lambda data: data)
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))

    with caplog.at_level("WARNING", logger=ch.__name__):
        ch.save_cookies({"SESSDATA": "abc"}, "bilibili")

    assert any("明文" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


def test_pywin32_is_declared_for_windows() -> None:
    """加密依赖必须写进依赖清单，否则永远是静默明文。"""
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    active = [
        ln.strip() for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    win_dep = [ln for ln in active if ln.startswith("pywin32")]
    assert win_dep, "requirements.txt 未声明 pywin32，DPAPI 加密在干净环境不可用"
    assert "sys_platform" in win_dep[0], "应带平台 marker，避免非 Windows 安装失败"


# ── 2. 浏览器 Cookie 默认不读（SEC-02）──────────────────────────────


def test_browser_import_is_disabled_by_default(monkeypatch) -> None:
    monkeypatch.delenv("LSC_BROWSER_COOKIE_IMPORT", raising=False)
    assert ch.browser_cookie_import_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE"])
def test_browser_import_env_truthy(value, monkeypatch) -> None:
    monkeypatch.setenv("LSC_BROWSER_COOKIE_IMPORT", value)
    assert ch.browser_cookie_import_enabled() is True


def test_get_bilibili_cookies_does_not_touch_browser_by_default(monkeypatch, tmp_path) -> None:
    """默认路径**不得**调用浏览器读取。

    这是 SEC-02 的核心：旧实现第三步就是静默读 Chrome/Edge。
    """
    monkeypatch.delenv("LSC_BROWSER_COOKIE_IMPORT", raising=False)
    monkeypatch.delenv("LSC_BILIBILI_COOKIES", raising=False)
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))

    calls: list[str] = []
    monkeypatch.setattr(ch, "get_chrome_cookies_for_domain", lambda d: calls.append(f"chrome:{d}") or {})
    monkeypatch.setattr(ch, "get_edge_cookies_for_domain", lambda d: calls.append(f"edge:{d}") or {})

    result = ch.get_bilibili_cookies()

    assert result == {}
    assert calls == [], f"默认路径不应读浏览器，实际调用了: {calls}"


def test_get_douyin_cookies_does_not_touch_browser_by_default(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("LSC_BROWSER_COOKIE_IMPORT", raising=False)
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))
    calls: list[str] = []
    monkeypatch.setattr(ch, "get_chrome_cookies_for_domain", lambda d: calls.append(d) or {})
    monkeypatch.setattr(ch, "get_edge_cookies_for_domain", lambda d: calls.append(d) or {})
    ch.get_douyin_cookies()
    assert calls == []


def test_get_huya_cookies_does_not_touch_browser_by_default(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("LSC_BROWSER_COOKIE_IMPORT", raising=False)
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))
    calls: list[str] = []
    monkeypatch.setattr(ch, "get_chrome_cookies_for_domain", lambda d: calls.append(d) or {})
    monkeypatch.setattr(ch, "get_edge_cookies_for_domain", lambda d: calls.append(d) or {})
    ch.get_huya_cookies()
    assert calls == []


def test_explicit_import_reads_browser_and_persists(monkeypatch, tmp_path) -> None:
    """用户点击「从浏览器导入」时：读浏览器 → 落盘 → 返回数量。"""
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))
    monkeypatch.setattr(ch, "_encrypt_dpapi", lambda data: data)  # 测试环境无 DPAPI
    monkeypatch.setattr(
        ch, "get_chrome_cookies_for_domain",
        lambda d: {"SESSDATA": "abc"} if d == "bilibili.com" else {},
    )
    monkeypatch.setattr(ch, "get_edge_cookies_for_domain", lambda d: {})

    result = ch.save_browser_cookies_for_platform("bilibili")

    assert result["success"] is True
    assert result["count"] == 1
    # expanduser 被桩成 tmp_path，故文件直接落在 tmp_path 下
    saved = json.loads((tmp_path / "bilibili.json").read_text(encoding="utf-8"))
    assert saved["SESSDATA"] == "abc"


def test_explicit_import_unknown_platform(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))
    result = ch.save_browser_cookies_for_platform("nope")
    assert result["success"] is False


def test_explicit_import_reports_when_nothing_found(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(ch.os.path, "expanduser", lambda p: str(tmp_path))
    monkeypatch.setattr(ch, "get_chrome_cookies_for_domain", lambda d: {})
    monkeypatch.setattr(ch, "get_edge_cookies_for_domain", lambda d: {})
    result = ch.save_browser_cookies_for_platform("huya")
    assert result["success"] is False
    assert "未能" in result["error"]


# ── 3. Handler 与隐私披露 ───────────────────────────────────────────


def test_handler_registered_and_calls_explicit_import() -> None:
    text = (ROOT / "python-backend/handlers/credential_handlers.py").read_text(encoding="utf-8")
    assert "@server.on('import_cookies_from_browser')" in text
    assert "save_browser_cookies_for_platform" in text


def test_privacy_discloses_browser_knowledge() -> None:
    """PRIVACY 必须写明"从浏览器导入"读取了什么、以及是显式触发。"""
    text = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    assert "从浏览器导入" in text
    assert "不会" in text and "自动读取" in text
    # 列出读取的域名
    for domain in ("douyin.com", "bilibili.com", "huya.com"):
        assert domain in text, f"PRIVACY 未列出声明的读取范围: {domain}"


def test_privacy_no_longer_claims_plaintext_only() -> None:
    """旧文档写死"Cookie 以明文文件存储"，默认已是 DPAPI 加密。"""
    text = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    assert "**Cookie 以明文文件存储于本机**" not in text
    assert "DPAPI" in text
