"""SEC-01：Cookie 加密诚实性测试。

背景（2026-12-10）：旧实现靠 pywin32 的 `win32crypt`，但安装包内置的是
embeddable Python（`._pth` 静态 sys.path、不执行 site.py），pywin32
的 .pth/DLL 注册失效 ⇒ 成品包里「默认加密」实际退化成明文，而日志打印的
是**意图**（`encrypted=True`）。现在改成 ctypes 直调系统 crypt32.dll，
并用本文件锁住三条行为：

1. DPAPI 不可用时：保存成功、落盘是明文，且日志与返回值都明确写「未加密」；
2. DPAPI 可用时：落盘带 `ENC:DPAPI:` 前缀，读回可还原；
3. 兼容与降级：旧明文文件仍可读；`ENC:DPAPI:` 解不开时返回空 map 而不抛错。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

import pytest

from lsc.platforms import cookie_helper

_FAKE_MAGIC = b"FAKE-CIPHER:"


def _patch_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """把 ~/.lsc/cookies 重定向到 tmp_path（沿用既有测试的写法）。"""

    def _expand(path: str) -> str:
        if path.startswith("~"):
            return str(tmp_path / path[2:].lstrip("/\\").replace("/", os.sep))
        return path

    monkeypatch.setattr(cookie_helper.os.path, "expanduser", _expand)


def _cookie_file(tmp_path: Path, platform: str = "bilibili") -> Path:
    return tmp_path / ".lsc" / "cookies" / f"{platform}.json"


def _fake_dpapi(monkeypatch: pytest.MonkeyPatch, *, mode: str = "ok") -> None:
    """把 ctypes DPAPI 换成可逆的字节前缀变换，便于断言加密形态。

    mode: "ok"（可加密） / "broken"（调用抛错） / "missing"（系统能力不可用）
    """

    def _protect(data: bytes, description: str = "LSC_COOKIE") -> bytes:
        if mode == "missing":
            raise OSError("DPAPI 仅在 Windows 可用")
        if mode == "broken":
            raise OSError("CryptProtectData failed (err=87)")
        return _FAKE_MAGIC + bytes(data)

    def _unprotect(blob: bytes) -> bytes:
        if mode in ("missing", "broken") or not bytes(blob).startswith(_FAKE_MAGIC):
            raise OSError("CryptUnprotectData failed (err=13)")
        return bytes(blob)[len(_FAKE_MAGIC):]

    monkeypatch.setattr(cookie_helper, "_dpapi_protect", _protect)
    monkeypatch.setattr(cookie_helper, "_dpapi_unprotect", _unprotect)


def test_save_without_dpapi_writes_plaintext_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """系统 DPAPI 不可用时：明文落盘 + WARNING 说明原因，禁止谎称加密。"""
    _patch_home(monkeypatch, tmp_path)
    _fake_dpapi(monkeypatch, mode="missing")
    monkeypatch.delenv("LSC_ENCRYPT_COOKIES", raising=False)
    caplog.set_level(logging.DEBUG, logger="lsc.platforms.cookie_helper")

    result = cookie_helper.save_cookies({"SESSDATA": "s1", "bili_jct": "j1"}, platform="bilibili")

    saved = _cookie_file(tmp_path)
    payload = saved.read_bytes()
    assert not payload.startswith(cookie_helper._DPAPI_PREFIX), "未加密能力下不得出现 DPAPI 前缀"
    assert json.loads(payload.decode("utf-8")) == {"SESSDATA": "s1", "bili_jct": "j1"}

    assert result["encrypted"] is False
    assert "DPAPI" in str(result["reason"])
    warning = [r for r in caplog.records if r.levelno == logging.WARNING and "明文" in r.getMessage()]
    assert warning, caplog.text
    assert "DPAPI" in warning[0].getMessage()
    assert "已用 DPAPI 加密保存" not in caplog.text
    assert cookie_helper.load_cookies_from_file(str(saved)) == {"SESSDATA": "s1", "bili_jct": "j1"}


def test_save_with_dpapi_writes_prefix_and_roundtrips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """有 DPAPI 能力时：落盘带 ENC:DPAPI: 前缀，只在这时记录加密。"""
    _patch_home(monkeypatch, tmp_path)
    _fake_dpapi(monkeypatch, mode="ok")
    monkeypatch.setenv("LSC_ENCRYPT_COOKIES", "1")
    caplog.set_level(logging.DEBUG, logger="lsc.platforms.cookie_helper")

    result = cookie_helper.save_cookies({"udb_uid": "1"}, platform="huya")

    payload = _cookie_file(tmp_path, "huya").read_bytes()
    assert payload.startswith(cookie_helper._DPAPI_PREFIX)
    assert not payload[len(cookie_helper._DPAPI_PREFIX):].startswith(b"{"), "落盘不得是明文 JSON"
    assert result["encrypted"] is True
    assert result["reason"] == ""
    assert "DPAPI 加密保存" in caplog.text
    assert cookie_helper.load_cookies_from_file(str(_cookie_file(tmp_path, "huya"))) == {"udb_uid": "1"}


def test_broken_dpapi_call_falls_back_to_plaintext_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """DPAPI 调用抛错：同样必须明文 + WARNING，而不是静默当成功。"""
    _patch_home(monkeypatch, tmp_path)
    _fake_dpapi(monkeypatch, mode="broken")
    monkeypatch.setenv("LSC_ENCRYPT_COOKIES", "1")
    caplog.set_level(logging.DEBUG, logger="lsc.platforms.cookie_helper")

    result = cookie_helper.save_cookies({"ttwid": "t1"}, platform="douyin")

    payload = _cookie_file(tmp_path, "douyin").read_bytes()
    assert json.loads(payload.decode("utf-8")) == {"ttwid": "t1"}
    assert result["encrypted"] is False
    warning = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning and "明文" in warning[0].getMessage()
    assert "DPAPI" in warning[0].getMessage()


def test_explicit_plaintext_opt_out_is_not_reported_as_encrypted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """encrypt=False / LSC_ENCRYPT_COOKIES=0 是用户显式选择：明文且如实回报。"""
    _patch_home(monkeypatch, tmp_path)
    _fake_dpapi(monkeypatch, mode="ok")
    caplog.set_level(logging.DEBUG, logger="lsc.platforms.cookie_helper")

    result = cookie_helper.save_cookies({"a": "1"}, platform="bilibili", encrypt=False)

    payload = _cookie_file(tmp_path).read_bytes()
    assert not payload.startswith(cookie_helper._DPAPI_PREFIX)
    assert result["encrypted"] is False
    assert "已显式关闭加密" in str(result["reason"])


def test_legacy_plaintext_file_still_readable(tmp_path: Path) -> None:
    """历史明文文件（无前缀）必须继续可读。"""
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"SESSDATA": "old"}, ensure_ascii=False), encoding="utf-8")
    assert cookie_helper.load_cookies_from_file(str(path)) == {"SESSDATA": "old"}


def test_corrupt_dpapi_payload_returns_empty_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ENC:DPAPI: 解不开时返回空 map（调用方按「没配凭据」降级），不得抛错。"""
    path = tmp_path / "broken.json"
    path.write_bytes(cookie_helper._DPAPI_PREFIX + b"not-a-valid-ciphertext")
    _fake_dpapi(monkeypatch, mode="broken")
    caplog.set_level(logging.DEBUG, logger="lsc.platforms.cookie_helper")

    assert cookie_helper.load_cookies_from_file(str(path)) == {}
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_save_wrapper_surfaces_encryption_state_to_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WS 响应里的 status 要带上加密真实状态（UI 不靠日志猜）。"""
    _patch_home(monkeypatch, tmp_path)
    _fake_dpapi(monkeypatch, mode="missing")
    monkeypatch.delenv("LSC_ENCRYPT_COOKIES", raising=False)
    monkeypatch.delenv("LSC_HUYA_COOKIES", raising=False)
    # 避免读到本机真实浏览器 Cookie
    monkeypatch.setattr(cookie_helper, "get_chrome_cookies_for_domain", lambda _d: {})
    monkeypatch.setattr(cookie_helper, "get_edge_cookies_for_domain", lambda _d: {})

    status = cookie_helper.save_huya_cookies_from_text('{"udb_uid":"1","udb_guid":"g1"}')

    assert status["configured"] is True
    assert status["encrypted"] is False
    assert "DPAPI" in str(status["encryption_reason"])


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 仅在 Windows 可用")
def test_real_dpapi_roundtrip_on_windows(tmp_path: Path) -> None:
    """真实 crypt32 往返：证明**不依赖 pywin32**也能加密（旧实现会在此失败）。

    这条用例在成品包里同样成立：ctypes + 系统 crypt32，无需任何 pip 包。
    """
    payload = b'{"SESSDATA":"real-dpapi-check"}'
    encrypted = cookie_helper._dpapi_protect(payload)
    assert encrypted != payload
    assert cookie_helper._dpapi_unprotect(encrypted) == payload

    sealed, reason = cookie_helper._encrypt_dpapi(payload)
    assert reason == "", f"真实 DPAPI 应可用，实际原因: {reason}"
    assert sealed.startswith(cookie_helper._DPAPI_PREFIX)
    assert cookie_helper._decrypt_dpapi(sealed) == payload


def test_dpapi_has_no_pywin32_dependency() -> None:
    """守卫：加密路径不得再 import win32crypt（那是 embeddable Python 的死路）。"""
    source = (
        Path(cookie_helper.__file__).read_text(encoding="utf-8")
    )
    code_lines = [
        line for line in source.splitlines()
        if not line.lstrip().startswith("#") and "win32crypt" in line
    ]
    # 只允许出现在注释里解释历史；真实代码里不能有 import
    assert not [line for line in code_lines if line.strip().startswith(("import ", "from "))], (
        f"cookie_helper 不得再依赖 win32crypt: {code_lines}"
    )
