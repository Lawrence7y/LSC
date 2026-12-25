"""SQLite 存储层：版本发布、反馈、附件元数据与到期清理。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .security import safe_attachment_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL CHECK (channel IN ('store', 'standalone')),
    version TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    highlights TEXT NOT NULL DEFAULT '[]',
    priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('normal', 'recommended', 'important')),
    download_url TEXT,
    installer_url TEXT,
    installer_sha256 TEXT,
    installer_size INTEGER,
    store_tested INTEGER NOT NULL DEFAULT 0 CHECK (store_tested IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'published', 'archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT,
    UNIQUE (channel, version)
);

CREATE TABLE IF NOT EXISTS feedback (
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

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    feedback_id TEXT NOT NULL REFERENCES feedback(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_created_at ON feedback(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback(status);
CREATE INDEX IF NOT EXISTS idx_attachments_feedback ON attachments(feedback_id);
CREATE INDEX IF NOT EXISTS idx_attachments_expires ON attachments(expires_at);
"""


def utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def utc_now_iso(now: datetime | None = None) -> str:
    """UTC 时间戳（秒级）。仅用于创建时间/到期等展示字段。"""
    return utc_now(now).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_precise_iso(now: datetime | None = None) -> str:
    """UTC 时间戳（微秒精度）。用于 updated_at，避免同一秒内两次更新得到相同签名。"""
    return utc_now(now).isoformat(timespec="microseconds").replace("+00:00", "Z")


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_session(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_RELEASES_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("installer_url", "TEXT"),
    ("installer_sha256", "TEXT"),
    ("installer_size", "INTEGER"),
)


def _migrate_releases_columns(conn: sqlite3.Connection) -> None:
    """幂等补齐 releases 表后加的安装包直链相关列，兼容已有线上数据库。"""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(releases)").fetchall()}
    for column, column_type in _RELEASES_MIGRATION_COLUMNS:
        if column not in existing:
            conn.execute(f"ALTER TABLE releases ADD COLUMN {column} {column_type}")


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate_releases_columns(conn)
        conn.commit()
    finally:
        conn.close()


def ensure_storage_dirs(attachment_dir: Path) -> None:
    attachment_dir.mkdir(parents=True, exist_ok=True)


def _next_updated_at(now_iso: str) -> str:
    """更新时间戳：若调用方给的是秒级时间戳，则自动提升为微秒精度，保证每次更新签名变化。"""
    return now_iso if "." in now_iso else utc_now_precise_iso()


# ---------------------------------------------------------------------------
# Releases
# ---------------------------------------------------------------------------


def row_to_release(row: sqlite3.Row) -> dict[str, Any]:
    try:
        highlights = json.loads(row["highlights"] or "[]")
    except (TypeError, ValueError):
        highlights = []
    if not isinstance(highlights, list):
        highlights = []
    return {
        "id": row["id"],
        "channel": row["channel"],
        "version": row["version"],
        "title": row["title"],
        "highlights": [str(item) for item in highlights],
        "priority": row["priority"],
        "downloadUrl": row["download_url"],
        "installerUrl": row["installer_url"],
        "installerSha256": row["installer_sha256"],
        "installerSize": row["installer_size"],
        "storeTested": bool(row["store_tested"]),
        "status": row["status"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "publishedAt": row["published_at"],
    }


def list_releases(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM releases ORDER BY created_at DESC, id DESC").fetchall()
    return [row_to_release(row) for row in rows]


def get_release(conn: sqlite3.Connection, release_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone()


def get_published_release(conn: sqlite3.Connection, channel: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM releases WHERE channel = ? AND status = 'published' "
        "ORDER BY published_at DESC, updated_at DESC LIMIT 1",
        (channel,),
    ).fetchone()


def release_version_exists(conn: sqlite3.Connection, version: str) -> bool:
    row = conn.execute("SELECT 1 FROM releases WHERE version = ? LIMIT 1", (version,)).fetchone()
    return row is not None


def _demote_published(conn: sqlite3.Connection, channel: str, keep_id: str, now_iso: str) -> None:
    conn.execute(
        "UPDATE releases SET status = 'archived', updated_at = ? "
        "WHERE channel = ? AND status = 'published' AND id != ?",
        (now_iso, channel, keep_id),
    )


def create_release(conn: sqlite3.Connection, data: dict[str, Any], now_iso: str) -> dict[str, Any]:
    release_id = uuid.uuid4().hex
    status = data["status"]
    published_at = now_iso if status == "published" else None
    conn.execute(
        "INSERT INTO releases (id, channel, version, title, highlights, priority, "
        "download_url, installer_url, installer_sha256, installer_size, "
        "store_tested, status, created_at, updated_at, published_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            release_id,
            data["channel"],
            data["version"],
            data["title"],
            json.dumps(data["highlights"], ensure_ascii=False),
            data["priority"],
            data.get("downloadUrl"),
            data.get("installerUrl"),
            data.get("installerSha256"),
            data.get("installerSize"),
            1 if data.get("storeTested") else 0,
            status,
            now_iso,
            now_iso,
            published_at,
        ),
    )
    if status == "published":
        _demote_published(conn, data["channel"], release_id, now_iso)
    row = get_release(conn, release_id)
    if row is None:  # pragma: no cover - 插入后必存在
        raise RuntimeError("release_insert_failed")
    return row_to_release(row)


def update_release(
    conn: sqlite3.Connection, release_id: str, patch: dict[str, Any], now_iso: str
) -> dict[str, Any] | None:
    row = get_release(conn, release_id)
    if row is None:
        return None
    fields: list[str] = []
    values: list[Any] = []
    column_map = {
        "version": "version",
        "title": "title",
        "priority": "priority",
        "downloadUrl": "download_url",
        "installerUrl": "installer_url",
        "installerSha256": "installer_sha256",
        "installerSize": "installer_size",
        "status": "status",
    }
    for key, column in column_map.items():
        if key in patch:
            fields.append(f"{column} = ?")
            values.append(patch[key])
    if "highlights" in patch:
        fields.append("highlights = ?")
        values.append(json.dumps(patch["highlights"], ensure_ascii=False))
    if "storeTested" in patch:
        fields.append("store_tested = ?")
        values.append(1 if patch["storeTested"] else 0)
    # 仅当从未发布状态首次转为 published 时才写 published_at；
    # 已发布条目编辑元数据（即使请求里带着 status=published）不得重写首次发布时间。
    publishing_now = patch.get("status") == "published" and row["status"] != "published"
    if publishing_now:
        fields.append("published_at = ?")
        values.append(now_iso)
    if not fields:
        return row_to_release(row)
    fields.append("updated_at = ?")
    values.append(_next_updated_at(now_iso))
    values.append(release_id)
    conn.execute(f"UPDATE releases SET {', '.join(fields)} WHERE id = ?", values)
    if publishing_now:
        channel = patch.get("channel", row["channel"])
        _demote_published(conn, channel, release_id, now_iso)
    updated = get_release(conn, release_id)
    return row_to_release(updated) if updated is not None else None


def delete_release(conn: sqlite3.Connection, release_id: str) -> bool:
    cursor = conn.execute("DELETE FROM releases WHERE id = ?", (release_id,))
    return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# Feedback + attachments
# ---------------------------------------------------------------------------


def make_summary(description: str, limit: int = 80) -> str:
    collapsed = " ".join(description.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + "…"


def write_attachment_file(attachment_dir: Path, filename: str, data: bytes) -> Path:
    path = safe_attachment_path(attachment_dir, filename)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(str(path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


def create_feedback(
    conn: sqlite3.Connection,
    *,
    feedback_id: str,
    token_hash: str,
    kind: str,
    category: str | None,
    description: str,
    summary: str,
    contact: str | None,
    logs: str | None,
    version: str,
    platform: str,
    channel: str,
    attachments: list[dict[str, Any]],
    now_iso: str,
) -> None:
    conn.execute(
        "INSERT INTO feedback (id, token_hash, kind, category, description, summary, contact, "
        "logs, version, platform, channel, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)",
        (
            feedback_id,
            token_hash,
            kind,
            category,
            description,
            summary,
            contact,
            logs,
            version,
            platform,
            channel,
            now_iso,
            now_iso,
        ),
    )
    for item in attachments:
        conn.execute(
            "INSERT INTO attachments (id, feedback_id, filename, mime, size, sha256, "
            "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["id"],
                feedback_id,
                item["filename"],
                item["mime"],
                item["size"],
                item["sha256"],
                now_iso,
                item["expiresAt"],
            ),
        )


def get_feedback_by_token(
    conn: sqlite3.Connection, feedback_id: str, token_hash: str
) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()
    if row is None:
        return None
    if not hmac_compare(row["token_hash"], token_hash):
        return None
    return row


def hmac_compare(left: str, right: str) -> bool:
    return hmac.compare_digest(str(left), str(right))


def get_feedback(conn: sqlite3.Connection, feedback_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()


def list_feedback(
    conn: sqlite3.Connection,
    *,
    status: str | None,
    limit: int,
    offset: int,
) -> tuple[list[sqlite3.Row], int]:
    where = ""
    params: list[Any] = []
    if status:
        where = " WHERE status = ?"
        params.append(status)
    total = conn.execute(f"SELECT COUNT(*) AS n FROM feedback{where}", params).fetchone()["n"]
    rows = conn.execute(
        f"SELECT * FROM feedback{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return list(rows), int(total)


def list_attachments(conn: sqlite3.Connection, feedback_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM attachments WHERE feedback_id = ? ORDER BY created_at ASC, id ASC",
            (feedback_id,),
        ).fetchall()
    )


def get_attachment(
    conn: sqlite3.Connection, feedback_id: str, attachment_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM attachments WHERE id = ? AND feedback_id = ?",
        (attachment_id, feedback_id),
    ).fetchone()


def update_feedback(
    conn: sqlite3.Connection,
    feedback_id: str,
    patch: dict[str, Any],
    now_iso: str,
) -> sqlite3.Row | None:
    if get_feedback(conn, feedback_id) is None:
        return None
    fields: list[str] = []
    values: list[Any] = []
    for key in ("status", "reply", "fixed_version"):
        if key in patch:
            fields.append(f"{key} = ?")
            values.append(patch[key])
    if not fields:
        return get_feedback(conn, feedback_id)
    fields.append("updated_at = ?")
    values.append(_next_updated_at(now_iso))
    values.append(feedback_id)
    conn.execute(f"UPDATE feedback SET {', '.join(fields)} WHERE id = ?", values)
    return get_feedback(conn, feedback_id)


def delete_feedback(conn: sqlite3.Connection, feedback_id: str) -> list[str] | None:
    row = get_feedback(conn, feedback_id)
    if row is None:
        return None
    files = [item["filename"] for item in list_attachments(conn, feedback_id)]
    conn.execute("DELETE FROM feedback WHERE id = ?", (feedback_id,))
    return files


def remove_attachment_files(attachment_dir: Path, filenames: list[str]) -> int:
    removed = 0
    for filename in filenames:
        try:
            path = safe_attachment_path(attachment_dir, filename)
        except ValueError:
            continue
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return removed


def cleanup_expired_content(
    db_path: Path,
    attachment_dir: Path,
    retention_days: int,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """按服务端保留期删除到期附件（截图）与日志正文，保留反馈文本与进度。

    - 截图/附件：按 attachments.expires_at 到期，先删私有文件再删元数据记录；
      文件删除失败时保留记录，下次清理重试。
    - 日志：按 feedback.created_at + retention_days 到期，到期后把 feedback.logs 置空，
      反馈的描述、联系方式、状态/回复/修复版本等文本与进度保持不变。
    - 旧库无需迁移：旧版本已存有 created_at 与 attachments.expires_at，清理直接生效。
    """
    current = utc_now(now)
    now_iso = utc_now_iso(current)
    logs_cutoff_iso = utc_now_iso(current - timedelta(days=max(1, retention_days)))
    attachments_deleted = 0
    logs_cleared = 0
    with db_session(db_path) as conn:
        # 附件既按自身 expires_at 到期，也按所属反馈/附件的 created_at + 当前保留期到期：
        # 覆盖旧库中按旧保留期写入的 expires_at 与运营方调整保留期的场景。
        rows = conn.execute(
            "SELECT a.id, a.filename FROM attachments a "
            "LEFT JOIN feedback f ON f.id = a.feedback_id "
            "WHERE a.expires_at <= ? OR julianday(a.created_at) <= julianday(?) "
            "OR (f.created_at IS NOT NULL AND julianday(f.created_at) <= julianday(?))",
            (now_iso, logs_cutoff_iso, logs_cutoff_iso),
        ).fetchall()
        for row in rows:
            try:
                path = safe_attachment_path(attachment_dir, row["filename"])
                path.unlink(missing_ok=True)
            except (OSError, ValueError):
                continue
            conn.execute("DELETE FROM attachments WHERE id = ?", (row["id"],))
            attachments_deleted += 1
        cursor = conn.execute(
            "UPDATE feedback SET logs = NULL "
            "WHERE logs IS NOT NULL AND julianday(created_at) <= julianday(?)",
            (logs_cutoff_iso,),
        )
        logs_cleared = max(0, int(cursor.rowcount))
    return {
        "attachmentsDeleted": attachments_deleted,
        "logsCleared": logs_cleared,
        "deleted": attachments_deleted + logs_cleared,
    }


def attachment_expiry_iso(now: datetime | None, retention_days: int) -> str:
    return utc_now_iso(utc_now(now) + timedelta(days=retention_days))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
