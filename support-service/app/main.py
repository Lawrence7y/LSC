"""FastAPI 应用：版本信息、反馈收集、附件私有存储与轻量管理台。

安全基线：
- 管理密钥只从服务端环境变量读取，缺失/过短/弱口令直接拒绝启动。
- 所有公开接口限流；请求体与附件大小/类型严格校验；错误响应不回显用户输入。
- 附件存放于私有目录，只能经管理员认证下载；到期由清理任务删除。
- 管理台静态页使用严格 CSP 与纯 DOM API 渲染（无 innerHTML），防 XSS。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .config import SupportConfig
from .db import (
    attachment_expiry_iso,
    cleanup_expired_content,
    create_feedback,
    create_release,
    db_session,
    delete_feedback,
    delete_release,
    ensure_storage_dirs,
    get_attachment,
    get_feedback,
    get_feedback_by_token,
    get_published_release,
    get_release,
    init_db,
    list_attachments,
    list_feedback,
    list_releases,
    make_summary,
    release_version_exists,
    remove_attachment_files,
    row_to_release,
    sha256_hex,
    update_feedback,
    update_release,
    utc_now_iso,
    utc_now_precise_iso,
    write_attachment_file,
)
from .models import (
    AdminLoginRequest,
    FeedbackAdminUpdate,
    FeedbackCreate,
    ReleaseCreate,
    ReleaseUpdate,
    compare_versions,
    is_valid_version,
)
from .security import (
    CSRF_HEADER,
    CSRF_HEADER_VALUE,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    RateLimiter,
    client_identity,
    generate_token,
    hash_token,
    safe_attachment_path,
    sign_session,
    validate_download_url,
    verify_admin_key,
    verify_session,
    verify_token_hash,
)

logger = logging.getLogger("lsc.support")

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
MAX_SCREENSHOT_BASE64_CHARS = 3_000_000
_HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_DATA_URL_RE = re.compile(
    r"^data:(image/(?:png|jpeg));base64,([A-Za-z0-9+/=\r\n]+)$"
)
ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


def _api_error(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
        headers=headers,
    )


def _default_http_error(status_code: int) -> tuple[str, str]:
    mapping = {
        400: ("bad_request", "请求格式不合法"),
        401: ("unauthorized", "需要管理员认证"),
        403: ("forbidden", "请求被拒绝"),
        404: ("not_found", "资源不存在"),
        405: ("method_not_allowed", "方法不允许"),
        409: ("conflict", "资源冲突"),
        413: ("payload_too_large", "请求体过大"),
        422: ("validation_error", "请求参数不合法"),
        429: ("rate_limited", "请求过于频繁，请稍后再试"),
    }
    return mapping.get(status_code, ("error", "请求失败"))


def _error_body(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


async def _send_json_message(send: Send, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"x-content-type-options", b"nosniff"),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    """限制请求体大小：先看 Content-Length，再对流式读取计数，防止分块绕过。"""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        content_length = headers.get("content-length")
        if content_length is not None:
            try:
                length = int(content_length)
            except ValueError:
                await _send_json_message(
                    send, 400, _error_body("bad_request", "请求格式不合法")
                )
                return
            if length < 0 or length > self.max_bytes:
                await _send_json_message(
                    send, 413, _error_body("payload_too_large", "请求体过大")
                )
                return

        received = 0
        too_large = False

        async def limited_receive() -> Message:
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    too_large = True
                    # 截断后续读取，让下游尽快结束；最终响应由外层统一改写为 413
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        async def tracking_send(message: Message) -> None:
            if too_large:
                # 吞掉下游因截断产生的 400/500，稍后统一返回 413
                return
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except Exception:
            if not too_large:
                raise
        if too_large:
            await _send_json_message(
                send, 413, _error_body("payload_too_large", "请求体过大")
            )


class SecurityHeadersMiddleware:
    """统一安全响应头；管理台 HTML 追加严格 CSP。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", ""))

        async def wrapped_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
                headers.setdefault("Cache-Control", "no-store")
                if path in {"/admin", "/admin/"}:
                    headers.setdefault("Content-Security-Policy", ADMIN_CSP)
                if scope.get("scheme") == "https":
                    headers.setdefault(
                        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
                    )
            await send(message)

        await self.app(scope, receive, wrapped_send)


def decode_screenshot(value: str) -> tuple[bytes, str, str]:
    """校验截图 data URL：仅 PNG/JPEG、大小 <= 2 MiB、魔数与 MIME 一致。"""
    match = _DATA_URL_RE.fullmatch(value)
    if not match:
        raise ValueError("invalid_screenshot")
    mime = match.group(1)
    encoded = re.sub(r"\s+", "", match.group(2))
    if not encoded or len(encoded) > MAX_SCREENSHOT_BASE64_CHARS:
        raise ValueError("screenshot_too_large")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid_screenshot") from exc
    if not data or len(data) > MAX_SCREENSHOT_BYTES:
        raise ValueError("screenshot_too_large")
    if mime == "image/png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("invalid_screenshot")
        return data, mime, "png"
    if not data.startswith(b"\xff\xd8\xff"):
        raise ValueError("invalid_screenshot")
    return data, mime, "jpg"


def _feedback_public_dict(row: sqlite3.Row) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "summary": row["summary"],
        "status": row["status"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if row["reply"]:
        result["reply"] = row["reply"]
    if row["fixed_version"]:
        result["fixedVersion"] = row["fixed_version"]
    return result


def _attachment_meta(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "mime": row["mime"],
        "size": row["size"],
        "createdAt": row["created_at"],
        "expiresAt": row["expires_at"],
    }


def _feedback_admin_dict(
    conn: sqlite3.Connection, row: sqlite3.Row, *, include_logs: bool
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "category": row["category"],
        "description": row["description"],
        "summary": row["summary"],
        "contact": row["contact"],
        "version": row["version"],
        "platform": row["platform"],
        "channel": row["channel"],
        "status": row["status"],
        "reply": row["reply"],
        "fixedVersion": row["fixed_version"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "attachments": [_attachment_meta(item) for item in list_attachments(conn, row["id"])],
    }
    if include_logs:
        result["logs"] = row["logs"]
    return result


def _public_version_response(
    channel: str, current: str, release: sqlite3.Row | None
) -> dict[str, Any]:
    if release is None:
        return {
            "channel": channel,
            "current": current,
            "published": False,
            "available": False,
            "version": None,
            "title": "",
            "highlights": [],
            "priority": "normal",
            "downloadUrl": None,
            "installerUrl": None,
            "installerSha256": None,
            "installerSize": None,
            "storeTested": False,
            "publishedAt": None,
        }
    info = row_to_release(release)
    newer = compare_versions(info["version"], current) > 0
    store_tested = bool(info["storeTested"])
    available = newer and (channel != "store" or store_tested)
    is_standalone = channel == "standalone"
    return {
        "channel": channel,
        "current": current,
        "published": True,
        "available": available,
        "version": info["version"],
        "title": info["title"],
        "highlights": info["highlights"],
        "priority": info["priority"],
        "downloadUrl": info["downloadUrl"] if is_standalone else None,
        "installerUrl": info["installerUrl"] if is_standalone else None,
        "installerSha256": info["installerSha256"] if is_standalone else None,
        "installerSize": info["installerSize"] if is_standalone else None,
        "storeTested": store_tested,
        "publishedAt": info["publishedAt"],
    }


def _validate_download_url_for_config(config: SupportConfig, raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        return validate_download_url(value, allowed_hosts=config.download_host_allowlist)
    except ValueError as exc:
        raise _api_error(
            422, "invalid_download_url", "下载链接必须为可信 HTTPS 公网地址"
        ) from exc


def _has_non_empty_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() != ""
    return True


def _normalize_installer_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _normalize_release_input(
    config: SupportConfig,
    *,
    channel: str,
    status: str,
    download_url: str | None,
    store_tested: bool,
    installer_url: str | None = None,
    installer_sha256: str | None = None,
    installer_size: int | None = None,
) -> tuple[str | None, str | None, str | None, int | None, bool]:
    if channel == "store":
        if any(
            _has_non_empty_value(value)
            for value in (download_url, installer_url, installer_sha256, installer_size)
        ):
            raise _api_error(422, "store_download_not_allowed", "商店渠道不提供直接下载链接")
        return None, None, None, None, bool(store_tested)
    normalized_url = _validate_download_url_for_config(config, download_url)
    if status == "published" and not normalized_url:
        raise _api_error(422, "download_url_required", "发布独立版必须提供 HTTPS 下载链接")
    normalized_installer_url = _validate_download_url_for_config(config, installer_url)
    normalized_installer_sha256 = _normalize_installer_sha256(installer_sha256)
    if (
        normalized_installer_sha256 is not None or installer_size is not None
    ) and not normalized_installer_url:
        raise _api_error(
            422, "installer_url_required", "填写安装包校验信息前请先提供安装包直链"
        )
    if status == "published" and normalized_installer_url and not normalized_installer_sha256:
        raise _api_error(
            422,
            "installer_sha256_required",
            "发布独立版安装包直链时必须提供 SHA-256 校验值",
        )
    return (
        normalized_url,
        normalized_installer_url,
        normalized_installer_sha256,
        installer_size,
        False,
    )


def create_app(config: SupportConfig | None = None) -> FastAPI:
    """创建应用。未传 config 时从环境变量读取；缺少管理密钥直接抛 ConfigError。"""
    resolved = SupportConfig.from_env() if config is None else config
    ensure_storage_dirs(resolved.attachment_dir)
    init_db(resolved.db_path)
    if os.name != "nt":
        # 尽力收紧私有数据权限（Windows 由部署 ACL 控制）
        for target, mode in ((resolved.attachment_dir, 0o700), (resolved.db_path, 0o600)):
            try:
                os.chmod(target, mode)
            except OSError:
                pass
    startup_cleanup = cleanup_expired_content(
        resolved.db_path,
        resolved.attachment_dir,
        resolved.attachment_retention_days,
    )
    if startup_cleanup["deleted"]:
        logger.info(
            "startup cleanup removed attachments=%d logs=%d",
            startup_cleanup["attachmentsDeleted"],
            startup_cleanup["logsCleared"],
        )

    async def _periodic_cleanup() -> None:
        """长驻进程的自动清理：定时在后台线程按保留期删除到期日志与截图。"""
        while True:
            await asyncio.sleep(resolved.cleanup_interval_seconds)
            try:
                result = await asyncio.to_thread(
                    cleanup_expired_content,
                    resolved.db_path,
                    resolved.attachment_dir,
                    resolved.attachment_retention_days,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("periodic cleanup failed: %s", type(exc).__name__)
                continue
            if result["deleted"]:
                logger.info(
                    "periodic cleanup removed attachments=%d logs=%d",
                    result["attachmentsDeleted"],
                    result["logsCleared"],
                )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        task = asyncio.create_task(_periodic_cleanup(), name="lsc-support-cleanup")
        application.state.cleanup_task = task
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
            application.state.cleanup_task = None

    app = FastAPI(
        title="LSC Support Service",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.config = resolved
    app.state.limiter = RateLimiter()
    app.state.cleanup_task = None

    app.add_middleware(BodySizeLimitMiddleware, max_bytes=resolved.max_body_bytes)
    app.add_middleware(SecurityHeadersMiddleware)

    # ------------------------------------------------------------------
    # 异常处理：不回显用户输入，不泄露内部细节
    # ------------------------------------------------------------------

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        fields: list[dict[str, Any]] = []
        for err in exc.errors()[:10]:
            loc = [str(part)[:64] for part in err.get("loc", ())][:6]
            fields.append({"loc": loc, "type": str(err.get("type", "invalid"))[:64]})
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "请求参数不合法",
                    "fields": fields,
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail and "message" in detail:
            code = str(detail["code"])
            message = str(detail["message"])
        else:
            code, message = _default_http_error(exc.status_code)
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(code, message),
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.error("internal error: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content=_error_body("internal_error", "服务内部错误"),
            headers={
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            },
        )

    # ------------------------------------------------------------------
    # 公共依赖
    # ------------------------------------------------------------------

    def _config(request: Request) -> SupportConfig:
        config_value: SupportConfig = request.app.state.config
        return config_value

    def _enforce_rate_limit(request: Request, bucket: str, limit: int) -> None:
        cfg = _config(request)
        limiter: RateLimiter = request.app.state.limiter
        identity = client_identity(request, trust_proxy=cfg.trust_proxy)
        if not limiter.allow(bucket, identity, limit):
            raise _api_error(
                429,
                "rate_limited",
                "请求过于频繁，请稍后再试",
                headers={"Retry-After": "60"},
            )

    def _is_valid_id(value: str) -> bool:
        return bool(_HEX_ID_RE.fullmatch(value))

    async def require_admin(request: Request) -> None:
        cfg = _config(request)
        auth_method = ""
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            candidate = authorization[7:].strip()
            if not verify_admin_key(candidate, cfg.admin_key):
                raise _api_error(401, "unauthorized", "需要管理员认证")
            auth_method = "bearer"
        else:
            cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
            if not cookie or not verify_session(cookie, cfg.admin_key, time.time()):
                raise _api_error(401, "unauthorized", "需要管理员认证")
            auth_method = "cookie"
        if (
            auth_method == "cookie"
            and request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.headers.get(CSRF_HEADER, "").strip() != CSRF_HEADER_VALUE
        ):
            raise _api_error(403, "csrf_rejected", "请求被拒绝")

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/version")
    def get_version(
        request: Request,
        channel: str = Query(...),
        current: str = Query("0.0.0"),
    ) -> dict[str, Any]:
        cfg = _config(request)
        _enforce_rate_limit(request, "version", cfg.rate_limit_version_per_minute)
        if channel not in {"store", "standalone"}:
            raise _api_error(422, "validation_error", "请求参数不合法")
        normalized_current = current.strip()
        if not is_valid_version(normalized_current):
            raise _api_error(422, "validation_error", "请求参数不合法")
        if normalized_current.startswith(("v", "V")):
            normalized_current = normalized_current[1:]
        with db_session(cfg.db_path) as conn:
            release = get_published_release(conn, channel)
        return _public_version_response(channel, normalized_current, release)

    @app.post("/api/v1/feedback", status_code=201)
    def submit_feedback(payload: FeedbackCreate, request: Request) -> JSONResponse:
        cfg = _config(request)
        _enforce_rate_limit(request, "feedback", cfg.rate_limit_feedback_per_minute)

        decoded: list[tuple[bytes, str, str]] = []
        for raw in payload.screenshots:
            try:
                decoded.append(decode_screenshot(raw))
            except ValueError as exc:
                raise _api_error(422, "invalid_screenshot", "截图格式或大小不合法") from exc

        now = datetime.now(timezone.utc)
        now_iso = utc_now_iso(now)
        expires_iso = attachment_expiry_iso(now, cfg.attachment_retention_days)
        feedback_id = uuid.uuid4().hex
        token = generate_token()
        token_hash = hash_token(token)

        written_names: list[str] = []
        attachments_meta: list[dict[str, Any]] = []
        try:
            for data, mime, ext in decoded:
                attachment_id = uuid.uuid4().hex
                filename = f"{uuid.uuid4().hex}.{ext}"
                write_attachment_file(cfg.attachment_dir, filename, data)
                written_names.append(filename)
                attachments_meta.append(
                    {
                        "id": attachment_id,
                        "filename": filename,
                        "mime": mime,
                        "size": len(data),
                        "sha256": sha256_hex(data),
                        "expiresAt": expires_iso,
                    }
                )
            with db_session(cfg.db_path) as conn:
                create_feedback(
                    conn,
                    feedback_id=feedback_id,
                    token_hash=token_hash,
                    kind=payload.kind,
                    category=payload.category,
                    description=payload.description,
                    summary=make_summary(payload.description),
                    contact=payload.contact,
                    logs=payload.logs,
                    version=payload.version,
                    platform=payload.platform,
                    channel=payload.channel,
                    attachments=attachments_meta,
                    now_iso=now_iso,
                )
        except Exception:
            remove_attachment_files(cfg.attachment_dir, written_names)
            raise
        logger.info("feedback accepted id=%s attachments=%d", feedback_id, len(decoded))
        return JSONResponse(
            status_code=201,
            content={
                "id": feedback_id,
                "token": token,
                "status": "new",
                "createdAt": now_iso,
            },
        )

    @app.get("/api/v1/feedback/{feedback_id}")
    def get_feedback_status(
        feedback_id: str,
        request: Request,
        x_feedback_token: str | None = Header(default=None, alias="X-Feedback-Token"),
    ) -> dict[str, Any]:
        cfg = _config(request)
        _enforce_rate_limit(request, "feedback_status", cfg.rate_limit_status_per_minute)
        if not _is_valid_id(feedback_id) or not x_feedback_token or len(x_feedback_token) > 256:
            raise _api_error(404, "not_found", "反馈不存在或凭证无效")
        with db_session(cfg.db_path) as conn:
            row = get_feedback_by_token(conn, feedback_id, hash_token(x_feedback_token))
            if row is None or not verify_token_hash(x_feedback_token, row["token_hash"]):
                raise _api_error(404, "not_found", "反馈不存在或凭证无效")
            return _feedback_public_dict(row)

    # ------------------------------------------------------------------
    # 管理台静态资源
    # ------------------------------------------------------------------

    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/", include_in_schema=False)
    def admin_page() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "admin.html",
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/admin/app.js", include_in_schema=False)
    def admin_script() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "admin.js",
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/admin/style.css", include_in_schema=False)
    def admin_style() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "style.css",
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------
    # 管理认证
    # ------------------------------------------------------------------

    @app.post("/api/v1/admin/login")
    def admin_login(payload: AdminLoginRequest, request: Request) -> JSONResponse:
        cfg = _config(request)
        _enforce_rate_limit(request, "admin_login", cfg.rate_limit_admin_login_per_minute)
        if not verify_admin_key(payload.key, cfg.admin_key):
            raise _api_error(401, "invalid_credentials", "管理凭证无效")
        expires_at = int(time.time()) + SESSION_TTL_SECONDS
        session_value = sign_session(cfg.admin_key, expires_at)
        response = JSONResponse(
            status_code=200,
            content={"authenticated": True, "expiresAt": expires_at},
        )
        secure = cfg.secure_cookies == "always" or (
            cfg.secure_cookies == "auto" and request.url.scheme == "https"
        )
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_value,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="strict",
            secure=secure,
            path="/",
        )
        return response

    @app.post("/api/v1/admin/logout")
    def admin_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return {"authenticated": False}

    @app.get("/api/v1/admin/session")
    def admin_session(_: None = Depends(require_admin)) -> dict[str, bool]:
        return {"authenticated": True}

    # ------------------------------------------------------------------
    # 管理接口：反馈
    # ------------------------------------------------------------------

    @app.get("/api/v1/admin/feedback")
    def admin_list_feedback(
        request: Request,
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=100000),
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        if status is not None and status not in {
            "new",
            "processing",
            "accepted",
            "resolved",
            "closed",
        }:
            raise _api_error(422, "validation_error", "请求参数不合法")
        cfg = _config(request)
        with db_session(cfg.db_path) as conn:
            rows, total = list_feedback(conn, status=status, limit=limit, offset=offset)
            items = [_feedback_admin_dict(conn, row, include_logs=False) for row in rows]
        return {"items": items, "total": total}

    @app.get("/api/v1/admin/feedback/{feedback_id}")
    def admin_get_feedback(
        feedback_id: str,
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        cfg = _config(request)
        if not _is_valid_id(feedback_id):
            raise _api_error(404, "not_found", "反馈不存在")
        with db_session(cfg.db_path) as conn:
            row = get_feedback(conn, feedback_id)
            if row is None:
                raise _api_error(404, "not_found", "反馈不存在")
            return _feedback_admin_dict(conn, row, include_logs=True)

    @app.patch("/api/v1/admin/feedback/{feedback_id}")
    def admin_update_feedback(
        feedback_id: str,
        payload: FeedbackAdminUpdate,
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        cfg = _config(request)
        if not _is_valid_id(feedback_id):
            raise _api_error(404, "not_found", "反馈不存在")
        provided = payload.model_fields_set
        with db_session(cfg.db_path) as conn:
            row = get_feedback(conn, feedback_id)
            if row is None:
                raise _api_error(404, "not_found", "反馈不存在")
            patch: dict[str, Any] = {}
            if "status" in provided and payload.status is not None:
                patch["status"] = payload.status
            if "reply" in provided:
                reply_text = (payload.reply or "").strip()
                patch["reply"] = reply_text or None
            if "fixedVersion" in provided:
                fixed = payload.fixedVersion
                if fixed is not None and not release_version_exists(conn, fixed):
                    raise _api_error(422, "unknown_fixed_version", "关联的修复版本不存在")
                patch["fixed_version"] = fixed
            updated = update_feedback(conn, feedback_id, patch, utc_now_precise_iso())
            if updated is None:
                raise _api_error(404, "not_found", "反馈不存在")
            return _feedback_admin_dict(conn, updated, include_logs=True)

    @app.get("/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}")
    def admin_download_attachment(
        feedback_id: str,
        attachment_id: str,
        request: Request,
        _: None = Depends(require_admin),
    ) -> Response:
        cfg = _config(request)
        if not _is_valid_id(feedback_id) or not _is_valid_id(attachment_id):
            raise _api_error(404, "not_found", "附件不存在")
        with db_session(cfg.db_path) as conn:
            row = get_attachment(conn, feedback_id, attachment_id)
        if row is None:
            raise _api_error(404, "not_found", "附件不存在")
        try:
            path = safe_attachment_path(cfg.attachment_dir, row["filename"])
        except ValueError as exc:
            raise _api_error(404, "not_found", "附件不存在") from exc
        if not path.is_file():
            raise _api_error(404, "not_found", "附件不存在")
        ext = "png" if row["mime"] == "image/png" else "jpg"
        filename = f"attachment-{attachment_id}.{ext}"
        return Response(
            content=path.read_bytes(),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.delete("/api/v1/admin/feedback/{feedback_id}", status_code=204)
    def admin_delete_feedback(
        feedback_id: str,
        request: Request,
        _: None = Depends(require_admin),
    ) -> Response:
        cfg = _config(request)
        if not _is_valid_id(feedback_id):
            raise _api_error(404, "not_found", "反馈不存在")
        with db_session(cfg.db_path) as conn:
            filenames = delete_feedback(conn, feedback_id)
        if filenames is None:
            raise _api_error(404, "not_found", "反馈不存在")
        remove_attachment_files(cfg.attachment_dir, filenames)
        return Response(status_code=204)

    # ------------------------------------------------------------------
    # 管理接口：发布管理
    # ------------------------------------------------------------------

    @app.get("/api/v1/admin/releases")
    def admin_list_releases(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        cfg = _config(request)
        with db_session(cfg.db_path) as conn:
            return {"items": list_releases(conn)}

    @app.post("/api/v1/admin/releases", status_code=201)
    def admin_create_release(
        payload: ReleaseCreate,
        request: Request,
        _: None = Depends(require_admin),
    ) -> JSONResponse:
        cfg = _config(request)
        (
            download_url,
            installer_url,
            installer_sha256,
            installer_size,
            store_tested,
        ) = _normalize_release_input(
            cfg,
            channel=payload.channel,
            status=payload.status,
            download_url=payload.downloadUrl,
            store_tested=payload.storeTested,
            installer_url=payload.installerUrl,
            installer_sha256=payload.installerSha256,
            installer_size=payload.installerSize,
        )
        data = {
            "channel": payload.channel,
            "version": payload.version,
            "title": payload.title,
            "highlights": payload.highlights,
            "priority": payload.priority,
            "downloadUrl": download_url,
            "installerUrl": installer_url,
            "installerSha256": installer_sha256,
            "installerSize": installer_size,
            "storeTested": store_tested,
            "status": payload.status,
        }
        try:
            with db_session(cfg.db_path) as conn:
                created = create_release(conn, data, utc_now_iso())
        except sqlite3.IntegrityError as exc:
            raise _api_error(409, "conflict", "该渠道已存在相同版本") from exc
        return JSONResponse(status_code=201, content=created)

    @app.patch("/api/v1/admin/releases/{release_id}")
    def admin_update_release(
        release_id: str,
        payload: ReleaseUpdate,
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        cfg = _config(request)
        if not _is_valid_id(release_id):
            raise _api_error(404, "not_found", "发布记录不存在")
        provided = payload.model_fields_set
        with db_session(cfg.db_path) as conn:
            row = get_release(conn, release_id)
            if row is None:
                raise _api_error(404, "not_found", "发布记录不存在")
            channel = row["channel"]
            merged_status = (
                payload.status if "status" in provided and payload.status is not None else row["status"]
            )
            merged_download = (
                payload.downloadUrl
                if "downloadUrl" in provided
                else row["download_url"]
            )
            merged_tested = (
                payload.storeTested
                if "storeTested" in provided and payload.storeTested is not None
                else bool(row["store_tested"])
            )
            merged_installer_url = (
                payload.installerUrl
                if "installerUrl" in provided
                else row["installer_url"]
            )
            merged_installer_sha256 = (
                payload.installerSha256
                if "installerSha256" in provided
                else row["installer_sha256"]
            )
            merged_installer_size = (
                payload.installerSize
                if "installerSize" in provided
                else row["installer_size"]
            )
            (
                normalized_url,
                normalized_installer_url,
                normalized_installer_sha256,
                normalized_installer_size,
                normalized_tested,
            ) = _normalize_release_input(
                cfg,
                channel=channel,
                status=merged_status,
                download_url=merged_download,
                store_tested=merged_tested,
                installer_url=merged_installer_url,
                installer_sha256=merged_installer_sha256,
                installer_size=merged_installer_size,
            )
            patch: dict[str, Any] = {}
            if "version" in provided and payload.version is not None:
                patch["version"] = payload.version
            if "title" in provided and payload.title is not None:
                patch["title"] = payload.title
            if "highlights" in provided and payload.highlights is not None:
                patch["highlights"] = payload.highlights
            if "priority" in provided and payload.priority is not None:
                patch["priority"] = payload.priority
            if "status" in provided and payload.status is not None:
                patch["status"] = payload.status
            if "downloadUrl" in provided:
                patch["downloadUrl"] = normalized_url
            if "installerUrl" in provided:
                patch["installerUrl"] = normalized_installer_url
            if "installerSha256" in provided:
                patch["installerSha256"] = normalized_installer_sha256
            if "installerSize" in provided:
                patch["installerSize"] = normalized_installer_size
            if "storeTested" in provided and payload.storeTested is not None:
                patch["storeTested"] = normalized_tested
            try:
                updated = update_release(conn, release_id, patch, utc_now_precise_iso())
            except sqlite3.IntegrityError as exc:
                raise _api_error(409, "conflict", "该渠道已存在相同版本") from exc
            if updated is None:
                raise _api_error(404, "not_found", "发布记录不存在")
            return updated

    @app.delete("/api/v1/admin/releases/{release_id}", status_code=204)
    def admin_delete_release(
        release_id: str,
        request: Request,
        _: None = Depends(require_admin),
    ) -> Response:
        cfg = _config(request)
        if not _is_valid_id(release_id):
            raise _api_error(404, "not_found", "发布记录不存在")
        with db_session(cfg.db_path) as conn:
            deleted = delete_release(conn, release_id)
        if not deleted:
            raise _api_error(404, "not_found", "发布记录不存在")
        return Response(status_code=204)

    @app.post("/api/v1/admin/maintenance/cleanup")
    def admin_cleanup(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, int]:
        cfg = _config(request)
        return cleanup_expired_content(
            cfg.db_path, cfg.attachment_dir, cfg.attachment_retention_days
        )

    logger.info(
        "support service initialized version=%s db=%s",
        __version__,
        resolved.db_path.name,
    )
    return app
