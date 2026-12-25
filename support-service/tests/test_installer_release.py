"""独立版安装包直链与 SHA-256 校验字段：老库迁移、公开响应、校验规则与 PATCH 合并。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from app.db import connect, db_session, init_db, list_releases, update_release
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_HEADERS, SYNTHETIC_DOWNLOAD_URL, create_release

INSTALLER_URL = "https://downloads.example.com/lsc-setup-1.6.2-installer.exe"
INSTALLER_SHA256 = "a" * 64
INSTALLER_SIZE = 104857600

LEGACY_RELEASES_SCHEMA = """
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
"""


def test_init_db_migrates_legacy_releases_table(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(db_path))
    raw.executescript(LEGACY_RELEASES_SCHEMA)
    raw.execute(
        "INSERT INTO releases (id, channel, version, title, highlights, priority, download_url, "
        "store_tested, status, created_at, updated_at, published_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "a" * 32,
            "standalone",
            "1.6.1",
            "旧版本",
            '["旧要点"]',
            "normal",
            SYNTHETIC_DOWNLOAD_URL,
            0,
            "published",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
        ),
    )
    raw.commit()
    raw.close()

    # 自动迁移且幂等：重复调用不报错
    init_db(db_path)
    init_db(db_path)

    conn = connect(db_path)
    try:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(releases)").fetchall()}
        assert {"installer_url", "installer_sha256", "installer_size"} <= columns
        releases = list_releases(conn)
        assert len(releases) == 1
        legacy = releases[0]
        assert legacy["version"] == "1.6.1"
        assert legacy["title"] == "旧版本"
        assert legacy["highlights"] == ["旧要点"]
        assert legacy["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL
        assert legacy["installerUrl"] is None
        assert legacy["installerSha256"] is None
        assert legacy["installerSize"] is None
    finally:
        conn.close()

    # 迁移后的旧记录可以通过 update_release 写入新列
    with db_session(db_path) as conn:
        updated = update_release(
            conn,
            "a" * 32,
            {
                "installerUrl": INSTALLER_URL,
                "installerSha256": INSTALLER_SHA256,
                "installerSize": INSTALLER_SIZE,
            },
            "2026-01-02T00:00:00Z",
        )
        assert updated is not None
        assert updated["installerUrl"] == INSTALLER_URL
        assert updated["installerSha256"] == INSTALLER_SHA256
        assert updated["installerSize"] == INSTALLER_SIZE


def test_public_response_includes_null_installer_fields_without_release(
    client: TestClient,
) -> None:
    for channel in ("standalone", "store"):
        body = client.get(
            "/api/v1/version", params={"channel": channel, "current": "1.6.1"}
        ).json()
        assert body["published"] is False
        assert body["downloadUrl"] is None
        assert body["installerUrl"] is None
        assert body["installerSha256"] is None
        assert body["installerSize"] is None


def test_standalone_published_installer_fields_exposed(client: TestClient) -> None:
    created = create_release(
        client,
        installerUrl=INSTALLER_URL,
        installerSha256=INSTALLER_SHA256.upper(),
        installerSize=INSTALLER_SIZE,
    )
    assert created["installerUrl"] == INSTALLER_URL
    # SHA-256 自动去空白并归一化为小写
    assert created["installerSha256"] == INSTALLER_SHA256
    assert created["installerSize"] == INSTALLER_SIZE

    body = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert body["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL
    assert body["installerUrl"] == INSTALLER_URL
    assert body["installerSha256"] == INSTALLER_SHA256
    assert body["installerSize"] == INSTALLER_SIZE


def test_standalone_download_url_only_still_compatible(client: TestClient) -> None:
    created = create_release(client)
    assert created["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL
    assert created["installerUrl"] is None
    assert created["installerSha256"] is None
    assert created["installerSize"] is None

    body = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert body["published"] is True
    assert body["available"] is True
    assert body["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL
    assert body["installerUrl"] is None
    assert body["installerSha256"] is None
    assert body["installerSize"] is None


def test_standalone_published_installer_url_requires_sha256(client: TestClient) -> None:
    response = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "standalone",
            "version": "1.6.2",
            "status": "published",
            "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
            "installerUrl": INSTALLER_URL,
        },
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "installer_sha256_required"

    # 草稿可先填直链，发布时仍必须补 SHA-256
    draft = create_release(
        client,
        version="1.6.3",
        status="draft",
        installerUrl=INSTALLER_URL,
        installerSha256=None,
    )
    assert draft["installerUrl"] == INSTALLER_URL
    assert draft["installerSha256"] is None
    publish = client.patch(
        f"/api/v1/admin/releases/{draft['id']}",
        json={"status": "published"},
        headers=ADMIN_HEADERS,
    )
    assert publish.status_code == 422
    assert publish.json()["error"]["code"] == "installer_sha256_required"


@pytest.mark.parametrize(
    "extra",
    [
        {"installerSha256": INSTALLER_SHA256},
        {"installerSize": INSTALLER_SIZE},
        {"installerSha256": INSTALLER_SHA256, "installerSize": INSTALLER_SIZE},
    ],
)
def test_installer_checks_require_installer_url(
    client: TestClient, extra: dict[str, object]
) -> None:
    payload: dict[str, object] = {
        "channel": "standalone",
        "version": "1.6.2",
        "status": "draft",
        "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
        **extra,
    }
    response = client.post("/api/v1/admin/releases", json=payload, headers=ADMIN_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "installer_url_required"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://downloads.example.com/lsc-installer.exe",
        "https://127.0.0.1/lsc-installer.exe",
        "javascript:alert(1)",
    ],
)
def test_installer_url_uses_same_validation(client: TestClient, bad_url: str) -> None:
    response = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "standalone",
            "version": "1.6.2",
            "status": "draft",
            "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
            "installerUrl": bad_url,
            "installerSha256": INSTALLER_SHA256,
        },
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_download_url"


def test_installer_url_respects_download_host_allowlist(make_config) -> None:
    from app.main import create_app

    config = make_config(download_host_allowlist=("downloads.example.com",))
    app = create_app(config)
    with TestClient(app) as client:
        blocked = client.post(
            "/api/v1/admin/releases",
            json={
                "channel": "standalone",
                "version": "1.6.2",
                "status": "draft",
                "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
                "installerUrl": "https://other.example.net/lsc-installer.exe",
                "installerSha256": INSTALLER_SHA256,
            },
            headers=ADMIN_HEADERS,
        )
        assert blocked.status_code == 422
        assert blocked.json()["error"]["code"] == "invalid_download_url"

        allowed = client.post(
            "/api/v1/admin/releases",
            json={
                "channel": "standalone",
                "version": "1.6.3",
                "status": "draft",
                "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
                "installerUrl": INSTALLER_URL,
                "installerSha256": INSTALLER_SHA256,
            },
            headers=ADMIN_HEADERS,
        )
        assert allowed.status_code == 201
        assert allowed.json()["installerUrl"] == INSTALLER_URL


@pytest.mark.parametrize(
    "bad_sha",
    [
        "abc",
        "a" * 63,
        "a" * 65,
        "g" * 64,
        "A" * 63 + "-",
        "a" * 32 + " " + "b" * 31,
    ],
)
def test_invalid_installer_sha256_rejected(client: TestClient, bad_sha: str) -> None:
    response = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "standalone",
            "version": "1.6.2",
            "status": "draft",
            "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
            "installerUrl": INSTALLER_URL,
            "installerSha256": bad_sha,
        },
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_blank_installer_fields_normalize_to_none(client: TestClient) -> None:
    draft = create_release(
        client,
        status="draft",
        installerUrl="   ",
        installerSha256="   ",
        installerSize=None,
    )
    assert draft["installerUrl"] is None
    assert draft["installerSha256"] is None
    assert draft["installerSize"] is None

    draft_with_url = create_release(
        client,
        version="1.6.3",
        status="draft",
        installerUrl=INSTALLER_URL,
        installerSha256="   ",
    )
    assert draft_with_url["installerUrl"] == INSTALLER_URL
    assert draft_with_url["installerSha256"] is None


def test_installer_size_bounds(client: TestClient) -> None:
    for bad_size in (0, -1, 2 * 1024 * 1024 * 1024 + 1):
        response = client.post(
            "/api/v1/admin/releases",
            json={
                "channel": "standalone",
                "version": "1.6.2",
                "status": "draft",
                "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
                "installerUrl": INSTALLER_URL,
                "installerSha256": INSTALLER_SHA256,
                "installerSize": bad_size,
            },
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 422, bad_size
        assert response.json()["error"]["code"] == "validation_error"

    max_size = 2 * 1024 * 1024 * 1024
    created = create_release(
        client,
        installerUrl=INSTALLER_URL,
        installerSha256=INSTALLER_SHA256,
        installerSize=max_size,
    )
    assert created["installerSize"] == max_size


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("installerUrl", INSTALLER_URL),
        ("installerSha256", INSTALLER_SHA256),
        ("installerSize", INSTALLER_SIZE),
    ],
)
def test_store_rejects_installer_fields(client: TestClient, field: str, value: object) -> None:
    response = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "store",
            "version": "1.6.2",
            "status": "draft",
            field: value,
        },
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "store_download_not_allowed"


def test_store_explicit_null_installer_fields_allowed(client: TestClient) -> None:
    response = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "store",
            "version": "1.6.2",
            "status": "published",
            "storeTested": True,
            "downloadUrl": None,
            "installerUrl": None,
            "installerSha256": None,
            "installerSize": None,
        },
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 201
    created = response.json()
    assert created["downloadUrl"] is None
    assert created["installerUrl"] is None
    assert created["installerSha256"] is None
    assert created["installerSize"] is None

    body = client.get(
        "/api/v1/version", params={"channel": "store", "current": "1.6.1"}
    ).json()
    assert body["available"] is True
    assert body["downloadUrl"] is None
    assert body["installerUrl"] is None
    assert body["installerSha256"] is None
    assert body["installerSize"] is None


def test_patch_installer_fields_preserves_on_metadata_edit_and_clears(client: TestClient) -> None:
    created = create_release(
        client,
        installerUrl=INSTALLER_URL,
        installerSha256=INSTALLER_SHA256,
        installerSize=INSTALLER_SIZE,
    )
    release_id = created["id"]

    # 仅修改标题：安装包字段与 publishedAt 原样保留
    meta = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"title": "只改标题"},
        headers=ADMIN_HEADERS,
    )
    assert meta.status_code == 200
    body = meta.json()
    assert body["title"] == "只改标题"
    assert body["installerUrl"] == INSTALLER_URL
    assert body["installerSha256"] == INSTALLER_SHA256
    assert body["installerSize"] == INSTALLER_SIZE
    assert body["publishedAt"] == created["publishedAt"]

    # 编辑安装包字段：URL 去空白、SHA 大写归一化、大小更新
    new_url = "https://downloads.example.com/lsc-setup-1.6.2-hotfix.exe"
    new_sha = "b" * 64
    edited = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={
            "installerUrl": f"  {new_url}  ",
            "installerSha256": f"  {new_sha.upper()}  ",
            "installerSize": 2048,
        },
        headers=ADMIN_HEADERS,
    )
    assert edited.status_code == 200
    edited_body = edited.json()
    assert edited_body["installerUrl"] == new_url
    assert edited_body["installerSha256"] == new_sha
    assert edited_body["installerSize"] == 2048
    assert edited_body["publishedAt"] == created["publishedAt"]

    public = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert public["installerUrl"] == new_url
    assert public["installerSha256"] == new_sha
    assert public["installerSize"] == 2048

    # 原地清空：三项显式 null 后全部归零，downloadUrl 仍保留
    cleared = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"installerUrl": None, "installerSha256": None, "installerSize": None},
        headers=ADMIN_HEADERS,
    )
    assert cleared.status_code == 200
    cleared_body = cleared.json()
    assert cleared_body["installerUrl"] is None
    assert cleared_body["installerSha256"] is None
    assert cleared_body["installerSize"] is None
    assert cleared_body["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL

    public_cleared = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert public_cleared["installerUrl"] is None
    assert public_cleared["installerSha256"] is None
    assert public_cleared["installerSize"] is None
    assert public_cleared["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL

    # 再次只填 installerSize 而无 URL：拒绝
    size_only = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"installerSize": 1024},
        headers=ADMIN_HEADERS,
    )
    assert size_only.status_code == 422
    assert size_only.json()["error"]["code"] == "installer_url_required"


def test_patch_installer_validation_errors(client: TestClient) -> None:
    created = create_release(
        client,
        installerUrl=INSTALLER_URL,
        installerSha256=INSTALLER_SHA256,
        installerSize=INSTALLER_SIZE,
    )
    release_id = created["id"]

    # 只清 installerUrl 但保留 SHA-256：违反“校验信息必须配合直链”
    url_only_clear = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"installerUrl": None},
        headers=ADMIN_HEADERS,
    )
    assert url_only_clear.status_code == 422
    assert url_only_clear.json()["error"]["code"] == "installer_url_required"

    # 已发布且仍有 installerUrl，尝试清空 SHA-256：拒绝
    sha_only_clear = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"installerSha256": None},
        headers=ADMIN_HEADERS,
    )
    assert sha_only_clear.status_code == 422
    assert sha_only_clear.json()["error"]["code"] == "installer_sha256_required"

    # PATCH 传入非法 SHA-256：请求模型校验拒绝
    bad_sha = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"installerSha256": "not-a-sha"},
        headers=ADMIN_HEADERS,
    )
    assert bad_sha.status_code == 422
    assert bad_sha.json()["error"]["code"] == "validation_error"

    # PATCH 传入非法 installerUrl：复用 HTTPS + 白名单校验
    bad_url = client.patch(
        f"/api/v1/admin/releases/{release_id}",
        json={"installerUrl": "http://downloads.example.com/installer.exe"},
        headers=ADMIN_HEADERS,
    )
    assert bad_url.status_code == 422
    assert bad_url.json()["error"]["code"] == "invalid_download_url"

    # 失败请求不得改动原记录
    unchanged = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert unchanged["installerUrl"] == INSTALLER_URL
    assert unchanged["installerSha256"] == INSTALLER_SHA256
    assert unchanged["installerSize"] == INSTALLER_SIZE

    # store 渠道 PATCH 携带安装包字段：拒绝
    store = create_release(
        client,
        channel="store",
        version="1.6.4",
        downloadUrl=None,
        storeTested=True,
        installerUrl=None,
        installerSha256=None,
        installerSize=None,
    )
    store_patch = client.patch(
        f"/api/v1/admin/releases/{store['id']}",
        json={"installerUrl": INSTALLER_URL},
        headers=ADMIN_HEADERS,
    )
    assert store_patch.status_code == 422
    assert store_patch.json()["error"]["code"] == "store_download_not_allowed"
