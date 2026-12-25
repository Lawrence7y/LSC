"""服务配置：全部来自环境变量；管理密钥缺省即拒绝启动。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_RETENTION_DAYS = 30
DEFAULT_CLEANUP_INTERVAL_SECONDS = 3600.0
DEFAULT_MAX_BODY_BYTES = 12 * 1024 * 1024
MIN_ADMIN_KEY_LENGTH = 16

_WEAK_ADMIN_KEYS = {
    "changeme",
    "change-me",
    "change_me",
    "admin",
    "admin123",
    "password",
    "secret",
    "lsc-admin-key",
    "your-admin-key",
    "replace-me",
    "change-me-change-me",
    "test-admin-key",
}

_SECURE_COOKIE_MODES = {"auto", "always", "never"}


class ConfigError(RuntimeError):
    """配置不合法：服务必须拒绝启动。"""


def _parse_int(
    name: str,
    raw: str | None,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数") from exc
    if value < minimum or value > maximum:
        raise ConfigError(f"{name} 超出允许范围 {minimum}..{maximum}")
    return value


def _read_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    return _parse_int(name, env.get(name), default, minimum=minimum, maximum=maximum)


def _read_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} 必须是布尔值（1/0/true/false）")


def _read_hosts(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    raw = env.get(name, "")
    hosts: list[str] = []
    for part in raw.split(","):
        host = part.strip().lower().rstrip(".")
        if host:
            hosts.append(host)
    return tuple(hosts)


@dataclass(frozen=True)
class SupportConfig:
    """运行期配置。测试可直接构造，生产由 ``from_env`` 读取环境变量。"""

    db_path: Path
    attachment_dir: Path
    admin_key: str
    attachment_retention_days: int = DEFAULT_RETENTION_DAYS
    cleanup_interval_seconds: float = DEFAULT_CLEANUP_INTERVAL_SECONDS
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    rate_limit_version_per_minute: int = 120
    rate_limit_feedback_per_minute: int = 10
    rate_limit_status_per_minute: int = 120
    rate_limit_admin_login_per_minute: int = 10
    trust_proxy: bool = False
    secure_cookies: str = "auto"
    download_host_allowlist: tuple[str, ...] = ()
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    ssl_certfile: str = ""
    ssl_keyfile: str = ""

    def __post_init__(self) -> None:
        key = self.admin_key
        if not isinstance(key, str):
            raise ConfigError("LSC_SUPPORT_ADMIN_KEY 缺失：拒绝启动")
        stripped = key.strip()
        if len(stripped) < MIN_ADMIN_KEY_LENGTH:
            raise ConfigError(
                f"LSC_SUPPORT_ADMIN_KEY 缺失、仅空白或去空格后长度不足 {MIN_ADMIN_KEY_LENGTH} 字符：拒绝启动"
            )
        if stripped.lower() in _WEAK_ADMIN_KEYS:
            raise ConfigError("LSC_SUPPORT_ADMIN_KEY 使用了弱口令/占位值：拒绝启动")
        if self.secure_cookies not in _SECURE_COOKIE_MODES:
            raise ConfigError("LSC_SUPPORT_SECURE_COOKIES 只能是 auto/always/never")
        if bool(self.ssl_certfile) != bool(self.ssl_keyfile):
            raise ConfigError("LSC_SUPPORT_SSL_CERTFILE 与 LSC_SUPPORT_SSL_KEYFILE 必须同时提供")
        if not (isinstance(self.cleanup_interval_seconds, (int, float)) and self.cleanup_interval_seconds > 0):
            raise ConfigError("LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS 必须大于 0")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SupportConfig:
        source: Mapping[str, str] = os.environ if env is None else env

        admin_key = source.get("LSC_SUPPORT_ADMIN_KEY", "")
        if not admin_key:
            raise ConfigError("LSC_SUPPORT_ADMIN_KEY 未设置：拒绝启动管理服务")

        service_root = Path(__file__).resolve().parent.parent
        data_dir_raw = source.get("LSC_SUPPORT_DATA_DIR", "").strip()
        data_dir = Path(data_dir_raw) if data_dir_raw else service_root / "data"
        db_path_raw = source.get("LSC_SUPPORT_DB_PATH", "").strip()
        db_path = Path(db_path_raw) if db_path_raw else data_dir / "support.db"
        attachment_raw = source.get("LSC_SUPPORT_ATTACHMENT_DIR", "").strip()
        attachment_dir = (
            Path(attachment_raw) if attachment_raw else data_dir / "attachments"
        )

        secure_cookies = source.get("LSC_SUPPORT_SECURE_COOKIES", "auto").strip().lower()
        if not secure_cookies:
            secure_cookies = "auto"

        # 统一保留期：优先新变量 LSC_SUPPORT_CONTENT_RETENTION_DAYS，兼容旧变量
        retention_raw = source.get("LSC_SUPPORT_CONTENT_RETENTION_DAYS")
        if retention_raw is None or retention_raw.strip() == "":
            retention_raw = source.get("LSC_SUPPORT_ATTACHMENT_RETENTION_DAYS")

        return cls(
            db_path=db_path,
            attachment_dir=attachment_dir,
            admin_key=admin_key,
            attachment_retention_days=_parse_int(
                "LSC_SUPPORT_CONTENT_RETENTION_DAYS",
                retention_raw,
                DEFAULT_RETENTION_DAYS,
                minimum=1,
                maximum=3650,
            ),
            cleanup_interval_seconds=float(
                _read_int(
                    source,
                    "LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS",
                    int(DEFAULT_CLEANUP_INTERVAL_SECONDS),
                    minimum=1,
                    maximum=86400,
                )
            ),
            max_body_bytes=_read_int(
                source,
                "LSC_SUPPORT_MAX_BODY_BYTES",
                DEFAULT_MAX_BODY_BYTES,
                minimum=64 * 1024,
                maximum=32 * 1024 * 1024,
            ),
            rate_limit_version_per_minute=_read_int(
                source, "LSC_SUPPORT_RATE_LIMIT_VERSION_PER_MINUTE", 120, minimum=1, maximum=100000
            ),
            rate_limit_feedback_per_minute=_read_int(
                source,
                "LSC_SUPPORT_RATE_LIMIT_FEEDBACK_PER_MINUTE",
                10,
                minimum=1,
                maximum=100000,
            ),
            rate_limit_status_per_minute=_read_int(
                source, "LSC_SUPPORT_RATE_LIMIT_STATUS_PER_MINUTE", 120, minimum=1, maximum=100000
            ),
            rate_limit_admin_login_per_minute=_read_int(
                source,
                "LSC_SUPPORT_RATE_LIMIT_ADMIN_LOGIN_PER_MINUTE",
                10,
                minimum=1,
                maximum=100000,
            ),
            trust_proxy=_read_bool(source, "LSC_SUPPORT_TRUST_PROXY", False),
            secure_cookies=secure_cookies,
            download_host_allowlist=_read_hosts(source, "LSC_SUPPORT_DOWNLOAD_HOSTS"),
            host=source.get("LSC_SUPPORT_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST,
            port=_read_int(
                source, "LSC_SUPPORT_PORT", DEFAULT_PORT, minimum=1, maximum=65535
            ),
            ssl_certfile=source.get("LSC_SUPPORT_SSL_CERTFILE", "").strip(),
            ssl_keyfile=source.get("LSC_SUPPORT_SSL_KEYFILE", "").strip(),
        )
