"""请求/响应模型与版本号比较。"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

FeedbackKind = Literal["bug", "suggestion", "other"]
FeedbackStatus = Literal["new", "processing", "accepted", "resolved", "closed"]
ReleaseChannel = Literal["store", "standalone"]
ReleasePriority = Literal["normal", "recommended", "important"]
ReleaseStatus = Literal["draft", "published", "archived"]

ShortText = Annotated[str, StringConstraints(max_length=80)]
ContactText = Annotated[str, StringConstraints(max_length=120)]
HighlightText = Annotated[str, StringConstraints(max_length=200)]


def normalize_version(raw: str) -> str:
    value = raw.strip()
    if value.startswith(("v", "V")):
        value = value[1:]
    return value


def is_valid_version(raw: str) -> bool:
    return bool(VERSION_RE.match(raw.strip())) and len(raw.strip()) <= 64


def compare_versions(left: str, right: str) -> int:
    """比较版本号：返回 1/0/-1（left 大于/等于/小于 right）。

    与 Electron 端 supportConfig.compareVersions 保持同一口径：
    三元组数值比较；同主版本时正式版大于预发布版；预发布标识按段比较。
    """
    left_match = VERSION_RE.match(left.strip())
    right_match = VERSION_RE.match(right.strip())
    if not left_match or not right_match:
        # 非法版本号按 0 处理：调用方在入口已做格式校验
        return 0
    left_tuple = (int(left_match.group(1)), int(left_match.group(2)), int(left_match.group(3)))
    right_tuple = (int(right_match.group(1)), int(right_match.group(2)), int(right_match.group(3)))
    if left_tuple != right_tuple:
        return 1 if left_tuple > right_tuple else -1
    left_pre = left_match.group(4)
    right_pre = right_match.group(4)
    if left_pre is None and right_pre is None:
        return 0
    if left_pre is None:
        return 1
    if right_pre is None:
        return -1
    return _compare_prerelease(left_pre, right_pre)


def _compare_prerelease(left: str, right: str) -> int:
    left_parts = left.split(".")
    right_parts = right.split(".")
    for index in range(max(len(left_parts), len(right_parts))):
        if index >= len(left_parts):
            return -1
        if index >= len(right_parts):
            return 1
        a = left_parts[index]
        b = right_parts[index]
        if a == b:
            continue
        a_num = a.isdigit()
        b_num = b.isdigit()
        if a_num and b_num:
            return 1 if int(a) > int(b) else -1
        if a_num != b_num:
            return -1 if a_num else 1
        return 1 if a > b else -1
    return 0


class FeedbackCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: FeedbackKind
    category: ShortText | None = None
    description: str = Field(min_length=1, max_length=2000)
    contact: ContactText | None = None
    logs: str | None = None
    screenshots: list[str] = Field(default_factory=list, max_length=3)
    version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    platform: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    channel: ReleaseChannel

    @field_validator("description")
    @classmethod
    def _description_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("blank")
        return value

    @field_validator("version")
    @classmethod
    def _version_shape(cls, value: str) -> str:
        if not is_valid_version(value):
            raise ValueError("invalid_version")
        return normalize_version(value)

    @field_validator("category", "contact")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("logs")
    @classmethod
    def _logs_length(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value.encode("utf-8")) > 256 * 1024:
            raise ValueError("logs_too_large")
        return value


class AdminLoginRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)


class FeedbackAdminUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    status: FeedbackStatus | None = None
    reply: Annotated[str, StringConstraints(max_length=2000)] | None = None
    fixedVersion: Annotated[str, StringConstraints(max_length=64)] | None = None

    @field_validator("fixedVersion")
    @classmethod
    def _fixed_version_shape(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if not is_valid_version(stripped):
            raise ValueError("invalid_version")
        return normalize_version(stripped)


class ReleaseCreate(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    channel: ReleaseChannel
    version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    title: Annotated[str, StringConstraints(max_length=120)] = ""
    highlights: list[HighlightText] = Field(default_factory=list, max_length=10)
    priority: ReleasePriority = "normal"
    downloadUrl: Annotated[str, StringConstraints(max_length=2048)] | None = None
    installerUrl: Annotated[str, StringConstraints(max_length=2048)] | None = None
    installerSha256: Annotated[str, StringConstraints(max_length=128)] | None = None
    installerSize: int | None = Field(default=None, ge=1, le=2 * 1024 * 1024 * 1024)
    storeTested: bool = False
    status: Literal["draft", "published"] = "draft"

    @field_validator("version")
    @classmethod
    def _version_shape(cls, value: str) -> str:
        if not is_valid_version(value):
            raise ValueError("invalid_version")
        return normalize_version(value)

    @field_validator("title")
    @classmethod
    def _title_trim(cls, value: str) -> str:
        return value.strip()

    @field_validator("installerUrl")
    @classmethod
    def _installer_url_trim(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("installerSha256")
    @classmethod
    def _installer_sha256_shape(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if not normalized:
            return None
        if not SHA256_RE.fullmatch(normalized):
            raise ValueError("invalid_sha256")
        return normalized

    @field_validator("highlights")
    @classmethod
    def _highlights_trim(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if len(cleaned) > 10:
            raise ValueError("too_many_highlights")
        return cleaned


class ReleaseUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    version: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    title: Annotated[str, StringConstraints(max_length=120)] | None = None
    highlights: list[HighlightText] | None = Field(default=None, max_length=10)
    priority: ReleasePriority | None = None
    downloadUrl: Annotated[str, StringConstraints(max_length=2048)] | None = None
    installerUrl: Annotated[str, StringConstraints(max_length=2048)] | None = None
    installerSha256: Annotated[str, StringConstraints(max_length=128)] | None = None
    installerSize: int | None = Field(default=None, ge=1, le=2 * 1024 * 1024 * 1024)
    storeTested: bool | None = None
    status: ReleaseStatus | None = None

    @field_validator("version")
    @classmethod
    def _version_shape(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_version(value):
            raise ValueError("invalid_version")
        return normalize_version(value)

    @field_validator("title")
    @classmethod
    def _title_trim(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("installerUrl")
    @classmethod
    def _installer_url_trim(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("installerSha256")
    @classmethod
    def _installer_sha256_shape(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if not normalized:
            return None
        if not SHA256_RE.fullmatch(normalized):
            raise ValueError("invalid_sha256")
        return normalized

    @field_validator("highlights")
    @classmethod
    def _highlights_trim(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return [item.strip() for item in value if item.strip()]
