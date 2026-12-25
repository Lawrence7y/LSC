"""保留期清理测试：日志与截图到期删除、自动周期清理、旧库兼容、反馈文本与进度保留。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from app.config import SupportConfig
from app.db import utc_now_iso
from app.main import create_app
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_HEADERS, create_release, feedback_payload, png_data_url


def create_with_content(client: TestClient) -> tuple[str, str, list[str]]:
    response = client.post(
        "/api/v1/feedback",
        json=feedback_payload(
            description="保留期测试反馈正文",
            contact="tester@example.com",
            logs="2026-12-14 10:00:00 [INFO] lsc.test: synthetic log line",
            screenshots=[png_data_url(), png_data_url()],
        ),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    detail = client.get(
        f"/api/v1/admin/feedback/{body['id']}", headers=ADMIN_HEADERS
    ).json()
    attachment_ids = [item["id"] for item in detail["attachments"]]
    return str(body["id"]), str(body["token"]), attachment_ids


def stored_files(config: SupportConfig) -> list[str]:
    if not config.attachment_dir.exists():
        return []
    return sorted(path.name for path in config.attachment_dir.iterdir())


def backdate_feedback(db_path: Path, feedback_id: str, created_at: str = "2000-01-01T00:00:00Z") -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE feedback SET created_at = ? WHERE id = ?", (created_at, feedback_id)
    )
    conn.commit()
    conn.close()


def test_expired_logs_and_attachments_cleaned_but_feedback_text_kept(
    client: TestClient, config: SupportConfig
) -> None:
    feedback_id, token, attachment_ids = create_with_content(client)
    create_release(client, version="1.6.2")
    # 管理员回复与修复版本先写入，清理后必须保留
    updated = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"status": "resolved", "reply": "已修复", "fixedVersion": "1.6.2"},
        headers=ADMIN_HEADERS,
    )
    assert updated.status_code == 200
    files = stored_files(config)
    assert len(files) == 2

    # 未到期时清理不删除任何内容
    noop = client.post("/api/v1/admin/maintenance/cleanup", headers=ADMIN_HEADERS)
    assert noop.status_code == 200
    assert noop.json() == {"attachmentsDeleted": 0, "logsCleared": 0, "deleted": 0}
    assert len(stored_files(config)) == 2
    detail = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS).json()
    assert detail["logs"] is not None

    # 只把一条附件改为到期：该附件文件被删，日志（反馈仍新）保留
    conn = sqlite3.connect(str(config.db_path))
    conn.execute(
        "UPDATE attachments SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?",
        (attachment_ids[0],),
    )
    conn.commit()
    conn.close()
    cleaned = client.post("/api/v1/admin/maintenance/cleanup", headers=ADMIN_HEADERS)
    assert cleaned.status_code == 200
    assert cleaned.json() == {"attachmentsDeleted": 1, "logsCleared": 0, "deleted": 1}
    assert len(stored_files(config)) == 1
    detail = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS).json()
    assert [item["id"] for item in detail["attachments"]] == [attachment_ids[1]]
    assert detail["logs"] is not None

    # 把反馈创建时间回拨到保留期前：日志正文被清空，另一条到期附件也删除
    backdate_feedback(config.db_path, feedback_id)
    conn = sqlite3.connect(str(config.db_path))
    conn.execute(
        "UPDATE attachments SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?",
        (attachment_ids[1],),
    )
    conn.commit()
    conn.close()
    cleaned = client.post("/api/v1/admin/maintenance/cleanup", headers=ADMIN_HEADERS)
    assert cleaned.status_code == 200
    assert cleaned.json() == {"attachmentsDeleted": 1, "logsCleared": 1, "deleted": 2}
    assert stored_files(config) == []

    detail = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS).json()
    assert detail["logs"] is None
    assert detail["attachments"] == []
    # 反馈文本与进度保留
    assert detail["description"] == "保留期测试反馈正文"
    assert detail["contact"] == "tester@example.com"
    assert detail["status"] == "resolved"
    assert detail["reply"] == "已修复"
    assert detail["fixedVersion"] == "1.6.2"
    assert detail["summary"] == "保留期测试反馈正文"
    # 私密凭证仍可查进度
    public = client.get(f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": token})
    assert public.status_code == 200
    assert public.json()["status"] == "resolved"
    assert public.json()["reply"] == "已修复"
    # 再次清理幂等
    again = client.post("/api/v1/admin/maintenance/cleanup", headers=ADMIN_HEADERS).json()
    assert again == {"attachmentsDeleted": 0, "logsCleared": 0, "deleted": 0}
    # 清理需要管理员认证
    assert client.post("/api/v1/admin/maintenance/cleanup").status_code == 401


def test_startup_cleanup_handles_existing_database(make_config) -> None:
    """已有旧库（旧版本 schema/数据）启动即清理到期日志与截图，且保留文本与进度。"""
    config = make_config()
    config.attachment_dir.mkdir(parents=True, exist_ok=True)
    old_file = config.attachment_dir / "old.png"
    old_file.write_bytes(b"\x89PNG\r\n\x1a\nold")
    recent_file = config.attachment_dir / "recent.png"
    recent_file.write_bytes(b"\x89PNG\r\n\x1a\nrecent")

    # 手工构造上一版本 schema 的库（无任何新列），模拟已有数据库升级
    conn = sqlite3.connect(str(config.db_path))
    conn.executescript(
        """
        CREATE TABLE releases (
            id TEXT PRIMARY KEY,
            channel TEXT NOT NULL CHECK (channel IN ('store', 'standalone')),
            version TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            highlights TEXT NOT NULL DEFAULT '[]',
            priority TEXT NOT NULL DEFAULT 'normal'
                CHECK (priority IN ('normal', 'recommended', 'important')),
            download_url TEXT,
            store_tested INTEGER NOT NULL DEFAULT 0 CHECK (store_tested IN (0, 1)),
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'published', 'archived')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            published_at TEXT,
            UNIQUE (channel, version)
        );
        CREATE TABLE feedback (
            id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('bug', 'suggestion', 'other')),
            category TEXT,
            description TEXT NOT NULL,
            summary TEXT NOT NULL,
            contact TEXT,
            logs TEXT,
            version TEXT NOT NULL,
            platform TEXT NOT NULL,
            channel TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ('new', 'processing', 'accepted', 'resolved', 'closed')),
            reply TEXT,
            fixed_version TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE attachments (
            id TEXT PRIMARY KEY,
            feedback_id TEXT NOT NULL REFERENCES feedback(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            mime TEXT NOT NULL,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        """
    )
    old_id = "a" * 32
    recent_id = "b" * 32
    for fid, created, logs in (
        (old_id, "2000-01-01T00:00:00Z", "old log line"),
        (recent_id, utc_now_iso(), "recent log line"),
    ):
        conn.execute(
            "INSERT INTO feedback (id, token_hash, kind, description, summary, contact, logs, "
            "version, platform, channel, status, reply, fixed_version, created_at, updated_at) "
            "VALUES (?, 'hash', 'bug', '旧库反馈正文', '旧库反馈正文', 'tester@example.com', ?, "
            "'1.6.1', 'win32', 'standalone', 'accepted', '已处理', '1.6.2', ?, ?)",
            (fid, logs, created, created),
        )
    conn.execute(
        "INSERT INTO attachments (id, feedback_id, filename, mime, size, sha256, created_at, expires_at) "
        "VALUES ('att-old', ?, 'old.png', 'image/png', 10, 'x', '2000-01-01T00:00:00Z', '2000-01-01T00:00:00Z')",
        (old_id,),
    )
    conn.execute(
        "INSERT INTO attachments (id, feedback_id, filename, mime, size, sha256, created_at, expires_at) "
        "VALUES ('att-recent', ?, 'recent.png', 'image/png', 10, 'x', ?, '2999-01-01T00:00:00Z')",
        (recent_id, utc_now_iso()),
    )
    conn.commit()
    conn.close()

    # 再次创建应用（启动清理）即可生效，无需人工操作
    app = create_app(config)
    assert old_file.exists() is False
    assert recent_file.exists() is True

    conn = sqlite3.connect(str(config.db_path))
    conn.row_factory = sqlite3.Row
    old_row = conn.execute("SELECT * FROM feedback WHERE id = ?", (old_id,)).fetchone()
    recent_row = conn.execute("SELECT * FROM feedback WHERE id = ?", (recent_id,)).fetchone()
    att_rows = [row["id"] for row in conn.execute("SELECT id FROM attachments").fetchall()]
    conn.close()
    assert old_row["logs"] is None
    assert old_row["description"] == "旧库反馈正文"
    assert old_row["status"] == "accepted"
    assert old_row["reply"] == "已处理"
    assert old_row["fixed_version"] == "1.6.2"
    assert recent_row["logs"] == "recent log line"
    assert att_rows == ["att-recent"]

    with TestClient(app) as client:
        detail = client.get(f"/api/v1/admin/feedback/{old_id}", headers=ADMIN_HEADERS)
        assert detail.status_code == 200
        assert detail.json()["logs"] is None
        assert detail.json()["description"] == "旧库反馈正文"


def test_periodic_cleanup_runs_automatically_and_shuts_down_cleanly(make_config) -> None:
    config = make_config(cleanup_interval_seconds=0.05)
    app = create_app(config)
    with TestClient(app) as client:
        feedback_id, token, attachment_ids = create_with_content(client)
        assert len(stored_files(config)) == 2
        assert app.state.cleanup_task is not None
        assert app.state.cleanup_task.done() is False

        # 回拨反馈创建时间与附件到期时间，等待后台周期任务自动清理（不调用管理接口）
        backdate_feedback(config.db_path, feedback_id)
        conn = sqlite3.connect(str(config.db_path))
        conn.execute("UPDATE attachments SET expires_at = '2000-01-01T00:00:00Z'")
        conn.commit()
        conn.close()

        deadline = time.time() + 5.0
        detail = None
        while time.time() < deadline:
            detail = client.get(
                f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS
            ).json()
            if detail["logs"] is None and detail["attachments"] == [] and not stored_files(config):
                break
            time.sleep(0.05)
        assert detail is not None
        assert detail["logs"] is None
        assert detail["attachments"] == []
        assert stored_files(config) == []
        # 反馈文本、进度与健康检查仍正常（清理不阻塞服务）
        assert detail["description"] == "保留期测试反馈正文"
        assert client.get("/healthz").status_code == 200
        public = client.get(f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": token})
        assert public.status_code == 200

    # 正常退出后后台任务已取消并完成回收
    assert app.state.cleanup_task is None


def test_delete_feedback_removes_metadata_and_files(
    client: TestClient, config: SupportConfig
) -> None:
    feedback_id, token, attachment_ids = create_with_content(client)
    assert len(stored_files(config)) == 2

    deleted = client.delete(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS)
    assert deleted.status_code == 204
    assert stored_files(config) == []

    assert client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS).status_code == 404
    assert (
        client.get(f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": token}).status_code
        == 404
    )
    for attachment_id in attachment_ids:
        assert (
            client.get(
                f"/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}",
                headers=ADMIN_HEADERS,
            ).status_code
            == 404
        )
    assert client.delete(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS).status_code == 404
