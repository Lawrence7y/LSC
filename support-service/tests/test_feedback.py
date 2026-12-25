"""反馈提交、附件私有存储、凭证查询与输入限制测试。"""

from __future__ import annotations

import base64
import hashlib
import sqlite3
from pathlib import Path

import pytest
from app.config import SupportConfig
from app.main import create_app
from fastapi.testclient import TestClient

from tests.conftest import (
    ADMIN_HEADERS,
    ADMIN_KEY,
    JPEG_BYTES,
    PNG_BYTES,
    feedback_payload,
    jpeg_data_url,
    make_data_url,
    png_data_url,
)


def submit(client: TestClient, **overrides):
    return client.post("/api/v1/feedback", json=feedback_payload(**overrides))


def test_submit_query_and_admin_detail_flow(client: TestClient, config: SupportConfig) -> None:
    response = submit(
        client,
        logs="2026-12-14 10:00:00 [INFO] lsc.test: synthetic line\n"
        "token=inline-secret-value",
        screenshots=[png_data_url(), jpeg_data_url()],
    )
    assert response.status_code == 201, response.text
    body = response.json()
    feedback_id = body["id"]
    token = body["token"]
    assert len(feedback_id) == 32
    assert len(token) >= 32
    assert body["status"] == "new"
    assert body["createdAt"].endswith("Z")

    # 凭证只存哈希，不存明文
    conn = sqlite3.connect(str(config.db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()
    assert row is not None
    assert row["token_hash"] == hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert row["token_hash"] != token
    assert token not in str(dict(row))
    attachment_rows = conn.execute(
        "SELECT * FROM attachments WHERE feedback_id = ? ORDER BY mime", (feedback_id,)
    ).fetchall()
    conn.close()
    assert len(attachment_rows) == 2
    assert {item["mime"] for item in attachment_rows} == {"image/png", "image/jpeg"}
    stored_names = [item["filename"] for item in attachment_rows]
    assert all(name.split(".")[0].isalnum() and len(name.split(".")[0]) == 32 for name in stored_names)
    # 文件落在私有目录，内容与上传一致
    stored_bytes = {(config.attachment_dir / name).read_bytes() for name in stored_names}
    assert stored_bytes == {PNG_BYTES, JPEG_BYTES}

    # 私密凭证查进度
    status_response = client.get(
        f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": token}
    )
    assert status_response.status_code == 200
    public = status_response.json()
    assert public["id"] == feedback_id
    assert public["kind"] == "bug"
    assert public["status"] == "new"
    assert public["summary"].startswith("合成测试反馈")
    assert public["createdAt"] == body["createdAt"]
    assert public["updatedAt"]
    assert token not in status_response.text
    assert "tester@example.com" not in status_response.text
    assert "synthetic line" not in status_response.text

    # 越权：缺失/错误/别人的凭证一律 404（不暴露反馈是否存在）
    assert client.get(f"/api/v1/feedback/{feedback_id}").status_code == 404
    assert (
        client.get(
            f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": "wrong-token"}
        ).status_code
        == 404
    )
    other = submit(client, description="另一条反馈").json()
    assert (
        client.get(
            f"/api/v1/feedback/{feedback_id}",
            headers={"X-Feedback-Token": other["token"]},
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/feedback/{other['id']}",
            headers={"X-Feedback-Token": token},
        ).status_code
        == 404
    )

    # 管理员可见完整信息与附件元数据（不含存储文件名/token）
    detail = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS)
    assert detail.status_code == 200
    admin = detail.json()
    assert admin["description"] == feedback_payload()["description"]
    assert admin["contact"] == "tester@example.com"
    assert admin["logs"].startswith("2026-12-14")
    assert len(admin["attachments"]) == 2
    assert all("filename" not in item for item in admin["attachments"])
    assert token not in detail.text
    assert "token_hash" not in detail.text

    listing = client.get("/api/v1/admin/feedback", headers=ADMIN_HEADERS)
    assert listing.status_code == 200
    listed = listing.json()
    assert listed["total"] == 2
    first = next(item for item in listed["items"] if item["id"] == feedback_id)
    assert "logs" not in first
    assert len(first["attachments"]) == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"description": ""},
        {"description": "   "},
        {"description": "x" * 2001},
        {"category": "c" * 81},
        {"contact": "c" * 121},
        {"kind": "spam"},
        {"version": "not-a-version"},
        {"channel": "beta"},
        {"logs": "字" * (256 * 1024 // 3 + 1)},
    ],
)
def test_feedback_field_limits(client: TestClient, overrides: dict) -> None:
    response = submit(client, **overrides)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


def test_feedback_screenshot_limits_and_magic(client: TestClient) -> None:
    def check(screenshots, expected_status=422):
        response = submit(client, screenshots=screenshots)
        assert response.status_code == expected_status, response.text
        if expected_status == 422:
            error = response.json()["error"]
            assert error["code"] in {"validation_error", "invalid_screenshot"}

    check([png_data_url()] * 4)
    check(["data:text/html;base64," + base64.b64encode(b"<script>").decode()])
    check([make_data_url("image/svg+xml", b"<svg></svg>")])
    check(["not-a-data-url"])
    check(["data:image/png;base64,@@@not-base64@@@"])
    check([make_data_url("image/png", JPEG_BYTES)])
    check([make_data_url("image/jpeg", PNG_BYTES)])
    check([make_data_url("image/png", b"\x00" * 32)])
    oversized = PNG_BYTES + b"\x00" * (2 * 1024 * 1024 + 1 - len(PNG_BYTES))
    check([make_data_url("image/png", oversized)])
    check([] , expected_status=201)


def test_validation_error_does_not_echo_user_input(client: TestClient) -> None:
    secret_marker = "SENSITIVE-MARKER-12345"
    response = submit(client, description=secret_marker * 200)
    assert response.status_code == 422
    assert secret_marker not in response.text
    assert "input" not in response.json()["error"]
    assert "SENSITIVE" not in response.text

    response2 = submit(client, contact=secret_marker * 20)
    assert response2.status_code == 422
    assert secret_marker not in response2.text


def test_request_body_size_limit(make_config) -> None:
    config = make_config(max_body_bytes=1024)
    app = create_app(config)
    with TestClient(app) as client:
        response = submit(client, description="x" * 1500)
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "payload_too_large"

        # 分块传输（无 Content-Length）同样被流式计数拦截
        chunks = iter([b"{" + b" " * 600, b" " * 600 + b"}"])
        chunked = client.post(
            "/api/v1/feedback",
            content=chunks,
            headers={"Content-Type": "application/json"},
        )
        assert chunked.status_code == 413


def test_feedback_rate_limit(make_config) -> None:
    config = make_config(rate_limit_feedback_per_minute=2)
    app = create_app(config)
    with TestClient(app) as client:
        assert submit(client).status_code == 201
        assert submit(client).status_code == 201
        blocked = submit(client)
        assert blocked.status_code == 429
        assert blocked.headers.get("retry-after") == "60"
        assert blocked.json()["error"]["code"] == "rate_limited"
        # 版本接口使用独立桶，不受反馈限流影响
        version = client.get(
            "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
        )
        assert version.status_code == 200


def test_feedback_id_validation(client: TestClient) -> None:
    response = client.get(
        "/api/v1/feedback/not-an-id", headers={"X-Feedback-Token": "anything"}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_admin_key_never_in_feedback_responses(client: TestClient) -> None:
    response = submit(client)
    assert ADMIN_KEY not in response.text
    feedback_id = response.json()["id"]
    token = response.json()["token"]
    status_response = client.get(
        f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": token}
    )
    assert ADMIN_KEY not in status_response.text
    attachment_dir = Path(str(client.app.state.config.attachment_dir))
    assert attachment_dir.is_dir()
