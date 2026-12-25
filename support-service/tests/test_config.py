"""配置与版本号比较测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.config import ConfigError, SupportConfig
from app.models import compare_versions, is_valid_version


def test_from_env_refuses_missing_admin_key() -> None:
    with pytest.raises(ConfigError):
        SupportConfig.from_env({})


def test_from_env_refuses_blank_and_short_admin_key() -> None:
    with pytest.raises(ConfigError):
        SupportConfig.from_env({"LSC_SUPPORT_ADMIN_KEY": "   "})
    with pytest.raises(ConfigError):
        SupportConfig.from_env({"LSC_SUPPORT_ADMIN_KEY": "short-key"})


def test_from_env_refuses_weak_admin_key() -> None:
    with pytest.raises(ConfigError):
        SupportConfig.from_env({"LSC_SUPPORT_ADMIN_KEY": "change-me-change-me"})


def test_from_env_reads_paths_and_limits(tmp_path) -> None:
    env = {
        "LSC_SUPPORT_ADMIN_KEY": "a-very-long-test-admin-key-0001",
        "LSC_SUPPORT_DATA_DIR": str(tmp_path / "data"),
        "LSC_SUPPORT_CONTENT_RETENTION_DAYS": "7",
        "LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS": "120",
        "LSC_SUPPORT_MAX_BODY_BYTES": str(2 * 1024 * 1024),
        "LSC_SUPPORT_RATE_LIMIT_FEEDBACK_PER_MINUTE": "3",
        "LSC_SUPPORT_SECURE_COOKIES": "always",
        "LSC_SUPPORT_DOWNLOAD_HOSTS": "downloads.example.com, cdn.example.com",
        "LSC_SUPPORT_PORT": "9999",
    }
    config = SupportConfig.from_env(env)
    assert config.db_path == tmp_path / "data" / "support.db"
    assert config.attachment_dir == tmp_path / "data" / "attachments"
    assert config.attachment_retention_days == 7
    assert config.cleanup_interval_seconds == 120.0
    assert config.max_body_bytes == 2 * 1024 * 1024
    assert config.rate_limit_feedback_per_minute == 3
    assert config.secure_cookies == "always"
    assert config.download_host_allowlist == ("downloads.example.com", "cdn.example.com")
    assert config.port == 9999


def test_from_env_supports_legacy_attachment_retention_alias() -> None:
    env = {
        "LSC_SUPPORT_ADMIN_KEY": "a-very-long-test-admin-key-0001",
        "LSC_SUPPORT_ATTACHMENT_RETENTION_DAYS": "9",
    }
    assert SupportConfig.from_env(env).attachment_retention_days == 9
    # 新变量优先于旧变量
    env["LSC_SUPPORT_CONTENT_RETENTION_DAYS"] = "5"
    assert SupportConfig.from_env(env).attachment_retention_days == 5


def test_config_refuses_invalid_cleanup_interval(tmp_path) -> None:
    with pytest.raises(ConfigError):
        SupportConfig(
            db_path=tmp_path / "x.db",
            attachment_dir=tmp_path / "att",
            admin_key="a-very-long-test-admin-key-0001",
            cleanup_interval_seconds=0,
        )


def test_from_env_refuses_invalid_numbers_and_half_tls_config(tmp_path) -> None:
    base = {"LSC_SUPPORT_ADMIN_KEY": "a-very-long-test-admin-key-0001"}
    with pytest.raises(ConfigError):
        SupportConfig.from_env({**base, "LSC_SUPPORT_PORT": "not-a-number"})
    with pytest.raises(ConfigError):
        SupportConfig.from_env({**base, "LSC_SUPPORT_SSL_CERTFILE": "cert.pem"})


def test_version_compare_matches_semver_core() -> None:
    assert compare_versions("1.6.2", "1.6.1") == 1
    assert compare_versions("1.6.1", "1.6.1") == 0
    assert compare_versions("1.6.0", "1.6.1") == -1
    assert compare_versions("2.0.0", "1.99.99") == 1
    assert compare_versions("1.6.2", "1.6.2-beta.1") == 1
    assert compare_versions("1.6.2-beta.2", "1.6.2-beta.1") == 1
    assert compare_versions("1.6.2-beta.1", "1.6.2-beta.2") == -1
    assert is_valid_version("1.6.2")
    assert is_valid_version("v1.6.2")
    assert not is_valid_version("1.6")
    assert not is_valid_version("1.6.2; drop table")


def test_admin_key_rejects_whitespace_and_stripped_short() -> None:
    """管理密钥拒绝纯空白、首尾空白去空格后长度不足、以及带填充空白的占位值。"""
    for value in (
        " " * 32,
        "\t\n " * 8,
        "   short-key   ",
        " " * 20 + "12345678",
        "   123456789012345   ",
    ):
        try:
            SupportConfig(db_path=Path("x.db"), attachment_dir=Path("att"), admin_key=value)
        except ConfigError:
            continue
        raise AssertionError(f"应拒绝管理密钥: {value!r}")
    # 去空格后足够长且非占位值：接受（保留原始值用于比较）
    ok = SupportConfig(
        db_path=Path("x.db"),
        attachment_dir=Path("att"),
        admin_key="  a-very-long-test-admin-key-0001  ",
    )
    assert ok.admin_key.strip() == "a-very-long-test-admin-key-0001"
    # from_env 同样拒绝纯空白与去空格后不足
    for raw in ("", "   ", " " * 40, "  short  "):
        try:
            SupportConfig.from_env({"LSC_SUPPORT_ADMIN_KEY": raw})
        except ConfigError:
            continue
        raise AssertionError(f"from_env 应拒绝管理密钥: {raw!r}")
