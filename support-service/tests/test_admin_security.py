"""管理认证、越权、CSRF、XSS、附件受控下载与错误脱敏测试。"""

from __future__ import annotations

import re
import sqlite3

from app.main import STATIC_DIR
from app.security import safe_attachment_path
from fastapi.testclient import TestClient

from tests.conftest import (
    ADMIN_HEADERS,
    ADMIN_KEY,
    PNG_BYTES,
    create_release,
    feedback_payload,
    png_data_url,
)


def create_feedback(client: TestClient, **overrides) -> tuple[str, str]:
    payload = feedback_payload(**overrides)
    response = client.post("/api/v1/feedback", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    return str(body["id"]), str(body["token"])


def test_admin_endpoints_require_authentication(client: TestClient) -> None:
    feedback_id, feedback_token = create_feedback(client)
    release = create_release(client)
    attachment_id = "0" * 32
    protected = [
        ("GET", "/api/v1/admin/session", None),
        ("GET", "/api/v1/admin/feedback", None),
        ("GET", f"/api/v1/admin/feedback/{feedback_id}", None),
        ("PATCH", f"/api/v1/admin/feedback/{feedback_id}", {"status": "processing"}),
        ("DELETE", f"/api/v1/admin/feedback/{feedback_id}", None),
        ("GET", f"/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}", None),
        ("GET", "/api/v1/admin/releases", None),
        (
            "POST",
            "/api/v1/admin/releases",
            {"channel": "store", "version": "1.6.2", "status": "draft"},
        ),
        ("PATCH", f"/api/v1/admin/releases/{release['id']}", {"status": "draft"}),
        ("DELETE", f"/api/v1/admin/releases/{release['id']}", None),
        ("POST", "/api/v1/admin/maintenance/cleanup", {}),
    ]
    for method, path, body in protected:
        response = client.request(method, path, json=body)
        assert response.status_code == 401, (method, path)
        assert response.json()["error"]["code"] == "unauthorized"
        assert ADMIN_KEY not in response.text

        wrong = client.request(
            method, path, json=body, headers={"Authorization": "Bearer wrong-key"}
        )
        assert wrong.status_code == 401, (method, path)

        # 反馈查询凭证不能当管理员凭证用
        as_feedback_token = client.request(
            method, path, json=body, headers={"Authorization": f"Bearer {feedback_token}"}
        )
        assert as_feedback_token.status_code == 401, (method, path)

    # 未认证不得删除或修改已有资源
    check = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS)
    assert check.status_code == 200
    assert check.json()["status"] == "new"


def test_cookie_login_session_and_csrf(client: TestClient) -> None:
    feedback_id, _ = create_feedback(client)

    assert client.get("/api/v1/admin/session").status_code == 401
    bad = client.post("/api/v1/admin/login", json={"key": "wrong-admin-key"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_credentials"
    assert "set-cookie" not in bad.headers

    login = client.post("/api/v1/admin/login", json={"key": ADMIN_KEY})
    assert login.status_code == 200
    assert login.json()["authenticated"] is True
    set_cookie = login.headers.get("set-cookie", "")
    assert "lsc_admin_session=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie
    assert ADMIN_KEY not in set_cookie

    assert client.get("/api/v1/admin/session").status_code == 200
    assert client.get("/api/v1/admin/feedback").status_code == 200

    # Cookie 认证的写操作必须带自定义头（防 CSRF）
    no_header = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}", json={"status": "processing"}
    )
    assert no_header.status_code == 403
    assert no_header.json()["error"]["code"] == "csrf_rejected"
    with_header = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"status": "processing"},
        headers={"X-Requested-With": "lsc-admin"},
    )
    assert with_header.status_code == 200
    assert with_header.json()["status"] == "processing"

    # 篡改/伪造会话 Cookie 被拒绝
    client.cookies.set("lsc_admin_session", "9999999999." + "0" * 64)
    assert client.get("/api/v1/admin/session").status_code == 401
    client.cookies.delete("lsc_admin_session")

    relogin = client.post("/api/v1/admin/login", json={"key": ADMIN_KEY})
    assert relogin.status_code == 200
    logout = client.post("/api/v1/admin/logout")
    assert logout.status_code == 200
    assert logout.json()["authenticated"] is False
    assert client.get("/api/v1/admin/session").status_code == 401


def test_admin_login_rate_limit(make_config) -> None:
    from app.main import create_app

    config = make_config(rate_limit_admin_login_per_minute=2)
    app = create_app(config)
    with TestClient(app) as client:
        assert client.post("/api/v1/admin/login", json={"key": "wrong-key-1"}).status_code == 401
        assert client.post("/api/v1/admin/login", json={"key": "wrong-key-2"}).status_code == 401
        blocked = client.post("/api/v1/admin/login", json={"key": ADMIN_KEY})
        assert blocked.status_code == 429
        assert blocked.headers.get("retry-after") == "60"


def test_admin_page_csp_headers_and_static_safety(client: TestClient) -> None:
    page = client.get("/admin")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    csp = page.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert page.headers.get("x-content-type-options") == "nosniff"
    assert page.headers.get("x-frame-options") == "DENY"
    assert page.headers.get("referrer-policy") == "no-referrer"
    assert page.headers.get("cache-control") == "no-store"
    assert ADMIN_KEY not in page.text

    script = client.get("/admin/app.js")
    assert script.status_code == 200
    assert ADMIN_KEY not in script.text
    style = client.get("/admin/style.css")
    assert style.status_code == 200

    html = (STATIC_DIR / "admin.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "admin.js").read_text(encoding="utf-8")
    # 无内联脚本/事件处理器（CSP script-src 'self' 才能生效）
    assert not re.search(r"<script(?![^>]*\bsrc=)", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    assert "javascript:" not in html.lower()
    # 动态数据只用 textContent / DOM API，不使用任何 HTML 注入面
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert forbidden not in js, forbidden


def test_xss_payload_is_returned_as_plain_json_only(client: TestClient) -> None:
    payload = "<img src=x onerror=alert(1)><script>alert('xss')</script>"
    feedback_id, _ = create_feedback(client, description=payload, category="<b>x</b>")
    detail = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS)
    assert detail.status_code == 200
    assert detail.headers["content-type"].startswith("application/json")
    assert detail.json()["description"] == payload
    assert "<script>" not in client.get("/admin").text


def test_attachment_controlled_download_and_path_safety(
    client: TestClient, config
) -> None:
    feedback_id, token = create_feedback(client, screenshots=[png_data_url()])
    detail = client.get(f"/api/v1/admin/feedback/{feedback_id}", headers=ADMIN_HEADERS).json()
    attachment_id = detail["attachments"][0]["id"]

    assert (
        client.get(
            f"/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}"
        ).status_code
        == 401
    )
    download = client.get(
        f"/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}",
        headers=ADMIN_HEADERS,
    )
    assert download.status_code == 200
    assert download.content == PNG_BYTES
    assert download.headers["content-type"] == "application/octet-stream"
    disposition = download.headers.get("content-disposition", "")
    assert disposition.startswith("attachment;")
    assert attachment_id in disposition
    assert download.headers.get("x-content-type-options") == "nosniff"

    # 不匹配的 feedback id / attachment id / 路径穿越一律 404
    assert (
        client.get(
            f"/api/v1/admin/feedback/{'f' * 32}/attachments/{attachment_id}",
            headers=ADMIN_HEADERS,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/admin/feedback/{feedback_id}/attachments/{'a' * 32}",
            headers=ADMIN_HEADERS,
        ).status_code
        == 404
    )
    for bad in ("..%2F..%2Fetc%2Fpasswd", "..%5C..%5Csecret", "%2e%2e", "not-an-id"):
        traversal = client.get(
            f"/api/v1/admin/feedback/{feedback_id}/attachments/{bad}",
            headers=ADMIN_HEADERS,
        )
        assert traversal.status_code == 404

    # 即使数据库被篡改成越界文件名，下载也会被路径校验拦截
    conn = sqlite3.connect(str(config.db_path))
    conn.execute(
        "UPDATE attachments SET filename = ? WHERE id = ?",
        ("../escape.png", attachment_id),
    )
    conn.commit()
    conn.close()
    escaped = client.get(
        f"/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}",
        headers=ADMIN_HEADERS,
    )
    assert escaped.status_code == 404

    for bad_name in ("../x.png", "..\\x.png", "a/b.png", "..", "", "x\x00.png"):
        try:
            safe_attachment_path(config.attachment_dir, bad_name)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝非法附件名: {bad_name!r}")
    assert token


def test_admin_update_feedback_status_reply_and_fixed_version(client: TestClient) -> None:
    create_release(client, version="1.6.2")
    feedback_id, token = create_feedback(client)

    updated = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"status": "processing", "reply": "已收到，正在排查", "fixedVersion": "1.6.2"},
        headers=ADMIN_HEADERS,
    )
    assert updated.status_code == 200
    admin = updated.json()
    assert admin["status"] == "processing"
    assert admin["reply"] == "已收到，正在排查"
    assert admin["fixedVersion"] == "1.6.2"

    public = client.get(
        f"/api/v1/feedback/{feedback_id}", headers={"X-Feedback-Token": token}
    ).json()
    assert public["status"] == "processing"
    assert public["reply"] == "已收到，正在排查"
    assert public["fixedVersion"] == "1.6.2"
    assert public["updatedAt"]

    unknown = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"fixedVersion": "9.9.9"},
        headers=ADMIN_HEADERS,
    )
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "unknown_fixed_version"

    bad_status = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"status": "done"},
        headers=ADMIN_HEADERS,
    )
    assert bad_status.status_code == 422

    too_long_reply = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"reply": "r" * 2001},
        headers=ADMIN_HEADERS,
    )
    assert too_long_reply.status_code == 422

    cleared = client.patch(
        f"/api/v1/admin/feedback/{feedback_id}",
        json={"reply": "", "fixedVersion": None},
        headers=ADMIN_HEADERS,
    )
    assert cleared.status_code == 200
    assert cleared.json()["reply"] is None
    assert cleared.json()["fixedVersion"] is None

    # 筛选列表
    filtered = client.get(
        "/api/v1/admin/feedback", params={"status": "processing"}, headers=ADMIN_HEADERS
    ).json()
    assert filtered["total"] == 1
    assert filtered["items"][0]["id"] == feedback_id


def test_internal_error_does_not_leak_details(make_config) -> None:
    from app.main import create_app

    config = make_config()
    app = create_app(config)
    config.db_path.unlink()
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(
            "/api/v1/version", params={"channel": "standalone", "current": "1.6.1"}
        )
        assert response.status_code == 500
        body = response.json()
        assert body == {"error": {"code": "internal_error", "message": "服务内部错误"}}
        assert "sqlite" not in response.text.lower()
        assert "no such table" not in response.text.lower()
        assert str(config.db_path) not in response.text
        assert response.headers.get("x-content-type-options") == "nosniff"


def test_public_hostname_rejects_nonstandard_numeric_ips_and_bad_labels() -> None:
    from app.security import is_public_hostname, validate_download_url

    # 正常 HTTPS 域名不被误拒
    for ok in (
        "downloads.example.com",
        "cdn.example.co.uk",
        "a-b.example.com",
        "xn--fsqu00a.example.com",
        "8.8.8.8",
        "1.1.1.1",
        "2606:4700:4700::1111",
    ):
        assert is_public_hostname(ok), ok

    for bad in (
        "",
        "localhost",
        "foo.local",
        "service.internal",
        "x.lan",
        "printer.home",
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.10",
        "169.254.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "010.0.0.1",          # 前导零八进制歧义
        "0x7f000001",         # 十六进制整数 IP
        "2130706433",         # 单整数 IP
        "134744072",          # 整数 IP（会解析到公网 8.8.8.8）
        "0x08080808",         # 十六进制（会解析到公网 8.8.8.8）
        "010.010.010.010",    # 前导零（会解析到公网 8.8.8.8）
        "0177.0.0.1",         # 八进制
        "127.1",              # 简写 IPv4
        "8.8.8.8.5",          # 五段数字
        "foo.in-addr.arpa",   # 反向 DNS 保留域
        "in-addr.arpa",
        "[::1]",
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "bad host.example.com",
        "bad_host.example.com",
        "a..b.example.com",
        "-bad.example.com",
        "example",
    ):
        assert not is_public_hostname(bad), bad

    for bad_url in (
        "https://010.0.0.1/lsc.exe",
        "https://0x7f000001/lsc.exe",
        "https://2130706433/lsc.exe",
        "https://127.1/lsc.exe",
        "https://134744072/lsc.exe",
        "https://0x08080808/lsc.exe",
        "https://010.010.010.010/lsc.exe",
        "https://foo.in-addr.arpa/lsc.exe",
        "https://bad_host.example.com/lsc.exe",
    ):
        try:
            validate_download_url(bad_url)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝: {bad_url}")
    assert validate_download_url("https://downloads.example.com/lsc.exe")
    assert validate_download_url("https://8.8.8.8/lsc.exe") == "https://8.8.8.8/lsc.exe"


def test_client_identity_trust_proxy_boundary() -> None:
    from types import SimpleNamespace

    from app.security import client_identity

    def fake_request(headers: dict[str, str], client_host: str = "203.0.113.9"):
        return SimpleNamespace(headers=headers, client=SimpleNamespace(host=client_host))

    # 默认不信任代理头：客户端伪造 X-Forwarded-For 不能改变限流身份
    request = fake_request({"x-forwarded-for": "1.2.3.4"})
    assert client_identity(request, trust_proxy=False) == "203.0.113.9"

    # 显式 trust_proxy（隔离在受信代理之后）：取代理写入的最右侧条目
    request = fake_request({"x-forwarded-for": "9.9.9.9, 198.51.100.7"})
    assert client_identity(request, trust_proxy=True) == "198.51.100.7"
    assert client_identity(fake_request({"x-forwarded-for": "198.51.100.7"}), trust_proxy=True) == "198.51.100.7"
    assert client_identity(fake_request({"x-forwarded-for": "[2001:db8::1]:443"}), trust_proxy=True) == "2001:db8::1"
    # 非法/超长/注入的转发值不被接受（标准 ipaddress 校验），回退 socket 对端
    for bad in (
        "",
        "   ",
        "not an ip<script>",
        "a" * 100,
        "1.2.3.4:port",
        "x" * 70,
        "999.999.999.999",
        "1.2.3",
        "010.0.0.1",
        "1.2.3.4.5",
        "0x7f000001",
        "client.example",
    ):
        request = fake_request({"x-forwarded-for": bad})
        assert client_identity(request, trust_proxy=True) == "203.0.113.9"
    # 即使 trust_proxy=True，用户输入也只影响自己那一跳；无法凭空指定任意字符串
    assert client_identity(fake_request({"x-forwarded-for": "1.2.3.4; drop"}), trust_proxy=True) == "203.0.113.9"
