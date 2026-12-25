"""版本信息接口与发布管理测试：渠道隔离、分级推荐、无已发布版本、商店实测标记。"""

from __future__ import annotations

from app.security import validate_download_url
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_HEADERS, SYNTHETIC_DOWNLOAD_URL, create_release


def test_no_published_release_is_allowed(client: TestClient) -> None:
    for channel in ("standalone", "store"):
        response = client.get(
            "/api/v1/version", params={"channel": channel, "current": "1.6.1"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["published"] is False
        assert body["available"] is False
        assert body["version"] is None
        assert body["downloadUrl"] is None


def test_draft_release_is_not_public(client: TestClient) -> None:
    create_release(client, status="draft")
    body = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert body["published"] is False
    assert body["available"] is False


def test_standalone_published_release_recommends_only_newer(client: TestClient) -> None:
    created = create_release(client)
    assert created["channel"] == "standalone"
    assert created["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL

    newer = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert newer["published"] is True
    assert newer["available"] is True
    assert newer["version"] == "1.6.2"
    assert newer["title"] == "LSC 1.6.2"
    assert newer["highlights"] == ["修复导出卡顿", "优化更新提示"]
    assert newer["priority"] == "recommended"
    assert newer["downloadUrl"] == SYNTHETIC_DOWNLOAD_URL
    assert newer["publishedAt"]

    equal = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.2"}
    ).json()
    assert equal["published"] is True
    assert equal["available"] is False

    older = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.7.0"}
    ).json()
    assert older["available"] is False

    # 渠道隔离：商店渠道没有发布记录
    store = client.get(
        "/api/v1/version", params={"channel": "store", "current": "1.6.1"}
    ).json()
    assert store["published"] is False


def test_store_channel_requires_tested_flag_before_recommending(client: TestClient) -> None:
    release = create_release(
        client,
        channel="store",
        version="1.6.3",
        downloadUrl=None,
        storeTested=False,
    )
    untested = client.get(
        "/api/v1/version", params={"channel": "store", "current": "1.6.1"}
    ).json()
    assert untested["published"] is True
    assert untested["storeTested"] is False
    assert untested["available"] is False
    assert untested["downloadUrl"] is None

    patched = client.patch(
        f"/api/v1/admin/releases/{release['id']}",
        json={"storeTested": True, "priority": "important"},
        headers=ADMIN_HEADERS,
    )
    assert patched.status_code == 200
    tested = client.get(
        "/api/v1/version", params={"channel": "store", "current": "1.6.1"}
    ).json()
    assert tested["storeTested"] is True
    assert tested["available"] is True
    assert tested["priority"] == "important"
    assert tested["downloadUrl"] is None

    # 独立版渠道仍无发布记录，不受商店记录影响
    standalone = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert standalone["published"] is False


def test_publishing_new_version_archives_previous_and_unpublish_clears(client: TestClient) -> None:
    first = create_release(client, version="1.6.2")
    second = create_release(client, version="1.6.3", priority="important")

    current = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert current["version"] == "1.6.3"
    assert current["priority"] == "important"

    releases = client.get("/api/v1/admin/releases", headers=ADMIN_HEADERS).json()["items"]
    statuses = {item["id"]: item["status"] for item in releases}
    assert statuses[first["id"]] == "archived"
    assert statuses[second["id"]] == "published"

    unpublish = client.patch(
        f"/api/v1/admin/releases/{second['id']}",
        json={"status": "draft"},
        headers=ADMIN_HEADERS,
    )
    assert unpublish.status_code == 200
    after = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert after["published"] is False
    assert after["available"] is False


def test_release_validation_and_conflict(client: TestClient) -> None:
    # 发布独立版必须带 HTTPS 下载链接
    missing = client.post(
        "/api/v1/admin/releases",
        json={"channel": "standalone", "version": "1.6.2", "status": "published"},
        headers=ADMIN_HEADERS,
    )
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "download_url_required"

    for bad_url in (
        "http://downloads.example.com/lsc.exe",
        "https://localhost/lsc.exe",
        "https://127.0.0.1/lsc.exe",
        "https://10.0.0.5/lsc.exe",
        "https://user:pass@downloads.example.com/lsc.exe",
        "https://downloads.example.com/lsc.exe#frag",
        "javascript:alert(1)",
    ):
        response = client.post(
            "/api/v1/admin/releases",
            json={
                "channel": "standalone",
                "version": "1.6.9",
                "status": "draft",
                "downloadUrl": bad_url,
            },
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 422, bad_url

    # 商店渠道不允许直接下载链接
    store_download = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "store",
            "version": "1.6.2",
            "status": "draft",
            "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
        },
        headers=ADMIN_HEADERS,
    )
    assert store_download.status_code == 422
    assert store_download.json()["error"]["code"] == "store_download_not_allowed"

    create_release(client, version="1.6.2")
    duplicate = client.post(
        "/api/v1/admin/releases",
        json={
            "channel": "standalone",
            "version": "1.6.2",
            "status": "draft",
            "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
        },
        headers=ADMIN_HEADERS,
    )
    assert duplicate.status_code == 409

    bad_version = client.post(
        "/api/v1/admin/releases",
        json={"channel": "store", "version": "not-a-version"},
        headers=ADMIN_HEADERS,
    )
    assert bad_version.status_code == 422

    # 草稿可以不填下载链接，但发布前必须补上
    draft = create_release(client, version="1.6.4", status="draft", downloadUrl=None)
    publish = client.patch(
        f"/api/v1/admin/releases/{draft['id']}",
        json={"status": "published"},
        headers=ADMIN_HEADERS,
    )
    assert publish.status_code == 422
    assert publish.json()["error"]["code"] == "download_url_required"


def test_download_host_allowlist(make_config, tmp_path) -> None:
    from app.main import create_app

    config = make_config(download_host_allowlist=("downloads.example.com",))
    app = create_app(config)
    with TestClient(app) as client:
        ok = client.post(
            "/api/v1/admin/releases",
            json={
                "channel": "standalone",
                "version": "1.6.2",
                "status": "draft",
                "downloadUrl": SYNTHETIC_DOWNLOAD_URL,
            },
            headers=ADMIN_HEADERS,
        )
        assert ok.status_code == 201
        blocked = client.post(
            "/api/v1/admin/releases",
            json={
                "channel": "standalone",
                "version": "1.6.3",
                "status": "draft",
                "downloadUrl": "https://other.example.net/lsc.exe",
            },
            headers=ADMIN_HEADERS,
        )
        assert blocked.status_code == 422
        assert blocked.json()["error"]["code"] == "invalid_download_url"


def test_validate_download_url_helper() -> None:
    assert (
        validate_download_url("https://downloads.example.com/lsc.exe")
        == "https://downloads.example.com/lsc.exe"
    )
    for bad in (
        "",
        "http://downloads.example.com/x",
        "https://192.168.1.10/x",
        "https://[::1]/x",
        "https://downloads.example.com:1234/x",
        "https://downloads.example.com/x#y",
        "https://u:p@downloads.example.com/x",
    ):
        try:
            validate_download_url(bad)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝下载链接: {bad}")


def test_version_query_validation_and_delete(client: TestClient) -> None:
    bad_channel = client.get(
        "/api/v1/version", params={"channel": "beta", "current": "1.6.1"}
    )
    assert bad_channel.status_code == 422
    bad_current = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "x.y"}
    )
    assert bad_current.status_code == 422

    release = create_release(client)
    deleted = client.delete(
        f"/api/v1/admin/releases/{release['id']}", headers=ADMIN_HEADERS
    )
    assert deleted.status_code == 204
    body = client.get(
        "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
    ).json()
    assert body["published"] is False


def test_editing_published_release_metadata_preserves_published_at(client: TestClient) -> None:
    """已发布条目编辑元数据（含 PATCH 中携带 status=published）不得重写 published_at。"""
    created = create_release(client, status="published")
    original_published_at = created["publishedAt"]
    assert original_published_at

    updated = client.patch(
        f"/api/v1/admin/releases/{created['id']}",
        json={
            "title": "已编辑标题",
            "highlights": ["新要点"],
            "priority": "important",
            "downloadUrl": "https://downloads.example.com/lsc-1.6.2-new.exe",
            "status": "published",
        },
        headers=ADMIN_HEADERS,
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["title"] == "已编辑标题"
    assert body["priority"] == "important"
    assert body["highlights"] == ["新要点"]
    assert body["downloadUrl"] == "https://downloads.example.com/lsc-1.6.2-new.exe"
    assert body["publishedAt"] == original_published_at
    assert body["status"] == "published"

    # 草稿首次发布才设置/更新 published_at；下架再发布会重新设置
    draft = create_release(client, version="1.6.5", status="draft")
    assert draft["publishedAt"] is None
    published = client.patch(
        f"/api/v1/admin/releases/{draft['id']}",
        json={"status": "published"},
        headers=ADMIN_HEADERS,
    )
    assert published.status_code == 200
    first_published_at = published.json()["publishedAt"]
    assert first_published_at is not None
    edited = client.patch(
        f"/api/v1/admin/releases/{draft['id']}",
        json={"title": "再编辑", "status": "published"},
        headers=ADMIN_HEADERS,
    )
    assert edited.json()["publishedAt"] == first_published_at
