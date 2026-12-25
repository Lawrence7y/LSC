#!/usr/bin/env python3
"""LSC support-service 部署辅助（仅标准库；不读取/输出管理密钥内容）。

子命令：
  validate-release <tar.gz>                校验运行包只含 app/ 与 requirements.txt
  extract-release <tar.gz> <dest>          安全解包（仅普通文件，拒绝越界/链接）
  sha256 <file>                            输出 sha256
  create-env <envfile> <port> <data_dir>   首次在目标机生成 support.env（含随机管理密钥，0600）
  validate-env <envfile>                   校验已有配置含有效管理密钥（不输出值）
  env-get <envfile> <KEY>                  仅允许读取非敏感键（HOST/PORT/DATA_DIR）
  validate-hostname <hostname>             校验显式传入的站点主机名
  render-caddy --hostname H [--port P] [--max-body 12MB] [--out FILE]
  package-release --source DIR --out FILE   生成精简运行包（仅 app/ + requirements.txt）
  health-check <host> <port>                本机 GET /healthz 校验（不含管理密钥）
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

ADMIN_KEY_NAME = "LSC_SUPPORT_ADMIN_KEY"
ENV_ALLOWLIST = {"LSC_SUPPORT_HOST", "LSC_SUPPORT_PORT", "LSC_SUPPORT_DATA_DIR"}
FORBIDDEN_PARTS = {"tests", "__pycache__", ".venv", "venv", "data", ".git", ".pytest_cache"}
FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".db", ".sqlite", ".sqlite3", ".log", ".key", ".pem", ".env", ".tmp")
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_MEMBERS = 500
MAX_MEMBER_BYTES = 16 * 1024 * 1024
REQUIRED_MEMBERS = {
    "requirements.txt",
    "app/__init__.py",
    "app/__main__.py",
    "app/main.py",
    "app/config.py",
}
WEAK_KEYS = {
    "changeme", "change-me", "change_me", "admin", "admin123", "password", "secret",
    "lsc-admin-key", "your-admin-key", "replace-me", "change-me-change-me", "test-admin-key",
}
HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
MAX_BODY_RE = re.compile(r"^\d{1,4}(?:\.\d+)?(?:KB|MB|GB|KiB|MiB|GiB)$")


class HelperError(RuntimeError):
    pass


def _posix_parts(name: str) -> list[str]:
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or "\x00" in normalized:
        raise HelperError(f"非法归档路径: {name!r}")
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise HelperError(f"非法归档路径: {name!r}")
    return parts


def _validate_member_name(name: str) -> str:
    parts = _posix_parts(name)
    lowered = [part.lower() for part in parts]
    if any(part in FORBIDDEN_PARTS for part in lowered):
        raise HelperError(f"归档包含禁止内容: {name}")
    if any(part.endswith(FORBIDDEN_SUFFIXES) for part in lowered):
        raise HelperError(f"归档包含禁止后缀文件: {name}")
    if parts == ["requirements.txt"]:
        return "requirements.txt"
    if parts[0] == "app" and len(parts) >= 2:
        return "/".join(parts)
    raise HelperError(f"归档包含运行包之外的文件: {name}")


def validate_release_archive(archive: Path) -> list[str]:
    if not archive.is_file():
        raise HelperError(f"运行包不存在: {archive}")
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise HelperError("运行包过大（超过 64 MiB 上限）")
    names: list[str] = []
    total_size = 0
    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            members = tar.getmembers()
            if not members or len(members) > MAX_MEMBERS:
                raise HelperError("运行包条目数量异常")
            for member in members:
                if member.isdir():
                    _validate_member_name(member.name.rstrip("/"))
                    continue
                if not member.isfile():
                    raise HelperError(f"运行包只能包含普通文件: {member.name}")
                name = _validate_member_name(member.name)
                if name in names:
                    raise HelperError(f"运行包包含重复条目: {name}")
                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    raise HelperError(f"条目大小异常: {name}")
                total_size += member.size
                if total_size > MAX_ARCHIVE_BYTES:
                    raise HelperError("运行包解压后过大")
                names.append(name)
    except (tarfile.TarError, OSError) as exc:
        raise HelperError(f"无法读取运行包: {type(exc).__name__}") from exc
    missing = sorted(REQUIRED_MEMBERS - set(names))
    if missing:
        raise HelperError(f"运行包缺少必需文件: {', '.join(missing)}")
    return sorted(names)


def extract_release(archive: Path, dest: Path) -> list[str]:
    names = validate_release_archive(archive)
    root = dest.resolve()
    if dest.exists() and not dest.is_dir():
        raise HelperError("解包目标不是目录")
    root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            rel = _validate_member_name(member.name)
            payload_file = tar.extractfile(member)
            if payload_file is None:
                raise HelperError("无法读取归档条目")
            target = (root / rel).resolve()
            if root not in target.parents:
                raise HelperError("解包路径越界")
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as out:
                out.write(payload_file.read())
            try:
                os.chmod(target, 0o644)
            except OSError:
                pass
    return names


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_env_lines(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise HelperError("support.env 格式不合法")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise HelperError("support.env 包含非法键名")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def read_env_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HelperError("无法读取 support.env") from exc
    return _parse_env_lines(text)


def validate_admin_key(value: str | None) -> None:
    if not isinstance(value, str):
        raise HelperError("support.env 缺少管理密钥")
    stripped = value.strip()
    if len(stripped) < 16 or any(ch.isspace() for ch in stripped):
        raise HelperError("support.env 管理密钥去空白后不足 16 字符或包含空白")
    if stripped.lower() in WEAK_KEYS:
        raise HelperError("support.env 管理密钥为弱口令/占位值")


def validate_env_file(path: Path) -> None:
    if not path.is_file():
        raise HelperError("support.env 不存在")
    values = read_env_file(path)
    validate_admin_key(values.get(ADMIN_KEY_NAME))


def create_env_if_missing(envfile: Path, port: int, data_dir: str) -> str:
    if not (1 <= port <= 65535):
        raise HelperError("端口不合法")
    if not data_dir or any(ch in data_dir for ch in "\r\n\x00"):
        raise HelperError("数据目录不合法")
    if envfile.exists() or envfile.is_symlink():
        validate_env_file(envfile)
        return "existing"
    config_dir = envfile.parent
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(config_dir, 0o700)
    except OSError:
        pass
    key = secrets.token_urlsafe(48)
    data_root = data_dir.rstrip("/\\")
    content = "\n".join(
        [
            "# LSC support service environment (generated on target host).",
            "# Keep this file on the server only (root:root, mode 0600); never copy to repo/tickets.",
            f"{ADMIN_KEY_NAME}={key}",
            "LSC_SUPPORT_HOST=127.0.0.1",
            f"LSC_SUPPORT_PORT={port}",
            f"LSC_SUPPORT_DATA_DIR={data_root}",
            f"LSC_SUPPORT_DB_PATH={data_root}/support.db",
            f"LSC_SUPPORT_ATTACHMENT_DIR={data_root}/attachments",
            "LSC_SUPPORT_TRUST_PROXY=1",
            "LSC_SUPPORT_SECURE_COOKIES=auto",
            "LSC_SUPPORT_CONTENT_RETENTION_DAYS=30",
            "LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS=3600",
            "",
        ]
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(str(envfile), flags, 0o600)
    except FileExistsError as exc:
        raise HelperError("support.env 已存在但并发创建冲突") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(envfile, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            envfile.unlink()
        except OSError:
            pass
        raise
    return "created"


def validate_hostname(raw: str) -> str:
    host = (raw or "").strip().lower()
    if not host or len(host) > 253 or any(ch.isspace() for ch in host) or any(ch in host for ch in "/:@?#[]*{}"):
        raise HelperError("hostname 不合法（必须是显式传入的 FQDN 主机名）")
    if host.endswith("."):
        host = host[:-1]
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".localhost", ".internal", ".arpa")):
        raise HelperError("hostname 不能是本地/内网/保留域")
    if host.count(".") < 1:
        raise HelperError("hostname 必须包含至少一个点（FQDN）")
    labels = host.split(".")
    if any(not HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise HelperError("hostname 标签不合法")
    if labels[-1].isdigit():
        raise HelperError("hostname 顶级域不能为纯数字")
    return host


def render_caddy_snippet(hostname: str, port: int, max_body: str) -> str:
    host = validate_hostname(hostname)
    if not (1 <= port <= 65535):
        raise HelperError("端口不合法")
    if not MAX_BODY_RE.match(max_body):
        raise HelperError("max-body 格式不合法（例如 12MB）")
    template_path = Path(__file__).resolve().parent / "caddy-site.template.caddy"
    try:
        template = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HelperError("缺少 Caddy 站点模板 caddy-site.template.caddy") from exc
    hex_id_pattern = "[0-9a-f]" * 32
    snippet = (
        template.replace("@@HOSTNAME@@", host)
        .replace("@@PORT@@", str(port))
        .replace("@@MAX_BODY@@", max_body)
        .replace("@@ID_PATTERN@@", hex_id_pattern)
    )
    if "@@" in snippet:
        raise HelperError("Caddy 模板替换不完整")
    return snippet


def package_release(source: Path, out_file: Path) -> dict[str, object]:
    app_dir = source / "app"
    req = source / "requirements.txt"
    if not app_dir.is_dir() or not req.is_file():
        raise HelperError("源目录缺少 app/ 或 requirements.txt")
    entries: list[tuple[str, bytes]] = []
    for path in sorted(app_dir.rglob("*")):
        if path.is_dir():
            continue
        if path.is_symlink() or not path.is_file():
            raise HelperError(f"app 下存在非法文件: {path}")
        rel = path.relative_to(source).as_posix()
        parts = rel.split("/")
        if any(part in FORBIDDEN_PARTS for part in parts):
            continue
        if rel.endswith(FORBIDDEN_SUFFIXES):
            continue
        _validate_member_name(rel)
        entries.append((rel, path.read_bytes()))
    _validate_member_name("requirements.txt")
    entries.append(("requirements.txt", req.read_bytes()))
    entries.sort(key=lambda item: item[0])
    names = {name for name, _ in entries}
    missing = REQUIRED_MEMBERS - names
    if missing:
        raise HelperError(f"源目录缺少必需文件: {', '.join(sorted(missing))}")

    out_file = out_file.resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_name(out_file.name + ".tmp")
    try:
        with (
            open(tmp, "wb") as raw,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as tar,
        ):
            for name, data in entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                info.mode = 0o644
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tar.addfile(info, io.BytesIO(data))
        os.replace(tmp, out_file)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    validate_release_archive(out_file)
    digest = sha256_file(out_file)
    checksum_file = out_file.with_name(out_file.name + ".sha256")
    checksum_file.write_text(f"{digest}  {out_file.name}\n", encoding="utf-8")
    return {
        "out": str(out_file),
        "sha256": digest,
        "files": len(entries),
        "bytes": out_file.stat().st_size,
    }


def health_check(host: str, port: int) -> None:
    if host not in {"127.0.0.1", "localhost"}:
        raise HelperError("health-check 仅用于本机回环地址")
    if not (1 <= port <= 65535):
        raise HelperError("端口不合法")
    url = f"http://{host}:{int(port)}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as response:
            if response.status != 200:
                raise HelperError("健康检查返回非 200")
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        raise HelperError(f"健康检查失败: {type(exc).__name__}") from exc
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raise HelperError("健康检查返回内容不符合预期")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lsc-support-deploy-helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-release")
    p.add_argument("archive", type=Path)

    p = sub.add_parser("extract-release")
    p.add_argument("archive", type=Path)
    p.add_argument("dest", type=Path)

    p = sub.add_parser("sha256")
    p.add_argument("file", type=Path)

    p = sub.add_parser("create-env")
    p.add_argument("envfile", type=Path)
    p.add_argument("port", type=int)
    p.add_argument("data_dir")

    p = sub.add_parser("validate-env")
    p.add_argument("envfile", type=Path)

    p = sub.add_parser("env-get")
    p.add_argument("envfile", type=Path)
    p.add_argument("key")

    p = sub.add_parser("validate-hostname")
    p.add_argument("hostname")

    p = sub.add_parser("render-caddy")
    p.add_argument("--hostname", required=True)
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--max-body", default="12MB")
    p.add_argument("--out", type=Path)

    p = sub.add_parser("package-release")
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("health-check")
    p.add_argument("host")
    p.add_argument("port", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "validate-release":
            names = validate_release_archive(args.archive)
            print(f"valid {len(names)} files")
        elif args.command == "extract-release":
            names = extract_release(args.archive, args.dest)
            print(f"extracted {len(names)} files")
        elif args.command == "sha256":
            print(sha256_file(args.file))
        elif args.command == "create-env":
            print(create_env_if_missing(args.envfile, args.port, args.data_dir))
        elif args.command == "validate-env":
            validate_env_file(args.envfile)
            print("valid")
        elif args.command == "env-get":
            if args.key not in ENV_ALLOWLIST:
                raise HelperError("该环境变量不允许导出")
            values = read_env_file(args.envfile)
            if args.key not in values:
                return 1
            print(values[args.key])
        elif args.command == "validate-hostname":
            print(validate_hostname(args.hostname))
        elif args.command == "render-caddy":
            snippet = render_caddy_snippet(args.hostname, args.port, args.max_body)
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                tmp = args.out.with_name(args.out.name + ".tmp")
                try:
                    tmp.write_text(snippet, encoding="utf-8", newline="\n")
                    os.chmod(tmp, 0o644)
                    os.replace(tmp, args.out)
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
                print(str(args.out))
            else:
                sys.stdout.write(snippet)
        elif args.command == "package-release":
            summary = package_release(args.source, args.out)
            print(
                "packaged out={out} files={files} bytes={bytes} sha256={sha256}".format(
                    **summary
                )
            )
        elif args.command == "health-check":
            health_check(args.host, args.port)
            print("healthy")
        return 0
    except HelperError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
