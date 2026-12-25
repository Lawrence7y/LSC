"""支持服务测试夹具：临时数据库/附件目录 + 合成数据，不接触真实数据。"""

from __future__ import annotations

import base64
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import SupportConfig  # noqa: E402
from app.main import create_app  # noqa: E402

ADMIN_KEY = "unit-test-admin-key-0123456789abcdef"
ADMIN_HEADERS = {"Authorization": f"Bearer {ADMIN_KEY}"}
SYNTHETIC_DOWNLOAD_URL = "https://downloads.example.com/lsc-setup-1.6.2.exe"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def make_data_url(mime: str, data: bytes) -> str:
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def png_data_url() -> str:
    return make_data_url("image/png", PNG_BYTES)


def jpeg_data_url() -> str:
    return make_data_url("image/jpeg", JPEG_BYTES)


def feedback_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": "bug",
        "category": "录制",
        "description": "合成测试反馈：导出时界面卡住",
        "contact": "tester@example.com",
        "logs": "2026-12-14 10:00:00 [INFO] lsc.test: synthetic log line",
        "screenshots": [],
        "version": "1.6.1",
        "platform": "win32",
        "channel": "standalone",
    }
    payload.update(overrides)
    return payload


@pytest.fixture()
def make_config(tmp_path: Path) -> Callable[..., SupportConfig]:
    def _make(**overrides: Any) -> SupportConfig:
        params: dict[str, Any] = {
            "db_path": tmp_path / "support.db",
            "attachment_dir": tmp_path / "attachments",
            "admin_key": ADMIN_KEY,
            "rate_limit_version_per_minute": 1000,
            "rate_limit_feedback_per_minute": 1000,
            "rate_limit_status_per_minute": 1000,
            "rate_limit_admin_login_per_minute": 1000,
        }
        params.update(overrides)
        return SupportConfig(**params)

    return _make


@pytest.fixture()
def config(make_config: Callable[..., SupportConfig]) -> SupportConfig:
    return make_config()


@pytest.fixture()
def client(config: SupportConfig) -> Iterator[TestClient]:
    app = create_app(config)
    with TestClient(app) as test_client:
        yield test_client


def create_release(
    client: TestClient,
    *,
    headers: dict[str, str] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "channel": "standalone",
        "version": "1.6.2",
        "title": "LSC 1.6.2",
        "highlights": ["修复导出卡顿", "优化更新提示"],
        "priority": "recommended",
        "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
        "storeTested": False,
        "status": "published",
    }
    payload.update(overrides)
    response = client.post(
        "/api/v1/admin/releases",
        json=payload,
        headers=headers if headers is not None else ADMIN_HEADERS,
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body
