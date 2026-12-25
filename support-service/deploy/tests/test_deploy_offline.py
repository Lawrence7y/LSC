"""部署工具离线校验：不联网、不执行真实安装、不访问任何服务器。

覆盖：打包内容与路径校验、目标机 env 生成/幂等/密钥不泄漏、Caddy 片段生成与
路由/主机名校验、systemd 单元静态约束、脚本语法与 deploy --dry-run。
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

DEPLOY_DIR = Path(__file__).resolve().parents[1]
SUPPORT_DIR = DEPLOY_DIR.parent
HELPER = DEPLOY_DIR / "helper.py"
BASH = shutil.which("bash")


def run_helper(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged["PYTHON"] = Path(sys.executable).as_posix()
    merged["PYTHONUTF8"] = "1"
    merged["PYTHONIOENCODING"] = "utf-8"
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(HELPER), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=merged,
    )


def test_shell_scripts_pass_bash_syntax_check() -> None:
    if not BASH:
        pytest.skip("bash not available")
    scripts = [
        DEPLOY_DIR / "deploy.sh",
        DEPLOY_DIR / "verify.sh",
        DEPLOY_DIR / "render-caddy.sh",
        DEPLOY_DIR / "package-release.sh",
    ]
    for script in scripts:
        result = subprocess.run(
            [BASH, "-n", script.as_posix()],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert result.returncode == 0, f"{script.name}: {result.stderr}"
    assert os.access(DEPLOY_DIR / "deploy.sh", os.X_OK) or os.name == "nt"


def test_package_release_contains_only_runtime_files_and_validates(tmp_path: Path) -> None:
    # 模拟源目录里的缓存/私有内容不应进入运行包
    source = tmp_path / "source"
    shutil.copytree(SUPPORT_DIR / "app", source / "app")
    shutil.copy2(SUPPORT_DIR / "requirements.txt", source / "requirements.txt")
    (source / "app" / "__pycache__").mkdir(exist_ok=True)
    (source / "app" / "__pycache__" / "x.pyc").write_bytes(b"cache")
    (source / "app" / "tests").mkdir(exist_ok=True)
    (source / "app" / "tests" / "test_x.py").write_text("x=1\n", encoding="utf-8")
    (source / "app" / "leak.key").write_text("PRIVATE", encoding="utf-8")
    (source / "app" / "data").mkdir(exist_ok=True)
    (source / "app" / "data" / "support.db").write_bytes(b"db")
    (source / "tests").mkdir(exist_ok=True)
    (source / "tests" / "test_secret.py").write_text("x=1\n", encoding="utf-8")
    (source / "deploy").mkdir(exist_ok=True)
    (source / "deploy" / "deploy.sh").write_text("x\n", encoding="utf-8")

    out = tmp_path / "lsc-support-runtime.tar.gz"
    result = run_helper("package-release", "--source", str(source), "--out", str(out))
    assert result.returncode == 0, result.stderr
    assert out.is_file()
    sidecar = out.with_name(out.name + ".sha256")
    assert sidecar.read_text(encoding="utf-8").split()[0] == hashlib.sha256(out.read_bytes()).hexdigest()

    with tarfile.open(out, "r:gz") as tar:
        names = sorted(member.name for member in tar.getmembers())
        for member in tar.getmembers():
            assert member.isfile(), member.name
            assert not member.issym() and not member.islnk()
    assert "requirements.txt" in names
    assert "app/main.py" in names
    assert all(name == "requirements.txt" or name.startswith("app/") for name in names)
    for forbidden in ("__pycache__", ".pyc", "tests", "leak.key", "support.db", "deploy"):
        assert not any(forbidden in name for name in names), (forbidden, names)

    validate = run_helper("validate-release", str(out))
    assert validate.returncode == 0, validate.stderr
    extracted = tmp_path / "extracted"
    extract = run_helper("extract-release", str(out), str(extracted))
    assert extract.returncode == 0, extract.stderr
    assert (extracted / "app" / "main.py").is_file()
    assert (extracted / "requirements.txt").is_file()


def test_validate_release_rejects_traversal_links_and_extra_files(tmp_path: Path) -> None:
    def build(name: str, entries: list[tuple[str, bytes | None]]) -> Path:
        path = tmp_path / name
        with tarfile.open(path, "w:gz") as tar:
            for member_name, data in entries:
                if data is None:
                    # 符号链接
                    info = tarfile.TarInfo(member_name)
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/etc/passwd"
                    tar.addfile(info)
                else:
                    info = tarfile.TarInfo(member_name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        return path

    base = [("requirements.txt", b"fastapi\n"), ("app/main.py", b"x"), ("app/__main__.py", b"x"), ("app/__init__.py", b"x"), ("app/config.py", b"x")]
    ok_archive = build("ok.tar.gz", base)
    assert run_helper("validate-release", str(ok_archive)).returncode == 0

    for bad_name, entries in (
        ("traversal.tar.gz", base + [("../../etc/cron.d/x", b"bad")]),
        ("abs.tar.gz", base + [("/etc/passwd", b"bad")]),
        ("tests.tar.gz", base + [("app/tests/test_x.py", b"bad")]),
        ("cache.tar.gz", base + [("app/__pycache__/x.pyc", b"bad")]),
        ("key.tar.gz", base + [("app/server.key", b"bad")]),
        ("outsider.tar.gz", base + [("deploy/deploy.sh", b"bad")]),
        ("symlink.tar.gz", base + [("app/link.py", None)]),
    ):
        bad = build(bad_name, entries)
        result = run_helper("validate-release", str(bad))
        assert result.returncode != 0, bad_name
        dest = tmp_path / ("extract-" + bad_name)
        assert run_helper("extract-release", str(bad), str(dest)).returncode != 0
        if bad_name == "traversal.tar.gz":
            assert not (tmp_path / "etc" / "cron.d").exists()


def test_env_generation_is_idempotent_secret_never_printed_and_permissions(tmp_path: Path) -> None:
    env_file = tmp_path / "etc" / "lsc-support" / "support.env"
    data_dir = tmp_path / "data"
    result = run_helper("create-env", str(env_file), "8787", str(data_dir))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "created"
    assert env_file.is_file()
    content = env_file.read_text(encoding="utf-8")
    match = re.search(r"^LSC_SUPPORT_ADMIN_KEY=(.+)$", content, re.MULTILINE)
    assert match
    key = match.group(1).strip()
    assert len(key) >= 32
    assert key not in result.stdout and key not in result.stderr
    assert "LSC_SUPPORT_HOST=127.0.0.1" in content
    assert "LSC_SUPPORT_PORT=8787" in content
    assert "LSC_SUPPORT_SECURE_COOKIES=auto" in content
    assert "LSC_SUPPORT_TRUST_PROXY=1" in content
    if os.name != "nt":
        assert (env_file.stat().st_mode & 0o777) == 0o600
        assert (env_file.parent.stat().st_mode & 0o777) == 0o700

    # 第二次带不同端口：已有文件原样保留，密钥不变、不输出
    second = run_helper("create-env", str(env_file), "9999", str(tmp_path / "other"))
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "existing"
    assert env_file.read_text(encoding="utf-8") == content
    assert key not in second.stdout and key not in second.stderr

    assert run_helper("validate-env", str(env_file)).returncode == 0
    port = run_helper("env-get", str(env_file), "LSC_SUPPORT_PORT")
    assert port.returncode == 0 and port.stdout.strip() == "8787"
    host = run_helper("env-get", str(env_file), "LSC_SUPPORT_HOST")
    assert host.stdout.strip() == "127.0.0.1"
    # 管理密钥永不允许从 helper 导出
    leaked = run_helper("env-get", str(env_file), "LSC_SUPPORT_ADMIN_KEY")
    assert leaked.returncode != 0
    assert key not in leaked.stdout and key not in leaked.stderr

    # 已有无效配置：拒绝覆盖，不改内容
    bad_env = tmp_path / "bad.env"
    bad_env.write_text("LSC_SUPPORT_ADMIN_KEY=short\n", encoding="utf-8")
    before = bad_env.read_text(encoding="utf-8")
    bad_result = run_helper("create-env", str(bad_env), "8787", str(data_dir))
    assert bad_result.returncode != 0
    assert bad_env.read_text(encoding="utf-8") == before
    assert "short" not in bad_result.stderr


def test_render_caddy_requires_explicit_hostname_and_restricts_routes(tmp_path: Path) -> None:
    no_host = run_helper("render-caddy")
    assert no_host.returncode != 0

    invalid_hosts = [
        "http://support.example.invalid",
        "support.example.invalid/path",
        "localhost",
        "foo.local",
        "127.0.0.1",
        "singlelabel",
        "bad_host.example.invalid",
        "bad-.example.invalid",
        "* .example.invalid",
        "support.example.invalid;rm -rf /",
        "support.example.invalid\nfoo",
    ]
    for host in invalid_hosts:
        assert run_helper("render-caddy", "--hostname", host).returncode != 0, host
    assert run_helper("render-caddy", "--hostname", "support.example.invalid", "--port", "99999").returncode != 0
    assert run_helper("render-caddy", "--hostname", "support.example.invalid", "--max-body", "12MB; evil").returncode != 0

    out = tmp_path / "site.caddy"
    result = run_helper(
        "render-caddy",
        "--hostname",
        "Support.Example.INVALID",
        "--port",
        "8788",
        "--max-body",
        "10MB",
        "--out",
        str(out),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(out)
    snippet = out.read_text(encoding="utf-8")
    # 显式 hostname 小写落盘，未预设任何默认/真实域名
    assert "\nsupport.example.invalid {\n" in snippet
    assert "lawrence7y" not in snippet and "example.com" not in snippet
    assert "request_body {" in snippet and "max_size 10MB" in snippet
    assert "reverse_proxy 127.0.0.1:8788 {" in snippet
    assert "header_up X-Forwarded-For {remote_host}" in snippet
    assert "header_up X-Forwarded-Proto {scheme}" in snippet
    assert "header_up X-Real-IP {remote_host}" in snippet
    assert "method GET\n        path /api/v1/version" in snippet
    assert "method POST\n        path /api/v1/feedback" in snippet
    assert "method GET\n        path_regexp feedback_id" in snippet
    assert 'respond "Not Found" 404' in snippet
    # 只允许 3 条反向代理路由，不包含 admin/docs/healthz 的放行
    assert snippet.count("reverse_proxy 127.0.0.1:8788") == 3
    for forbidden in ("/admin", "/api/v1/admin", "/healthz", "/docs", "/openapi.json"):
        # 仅在注释/deny 说明中也不能出现放行 path 行
        assert f"path {forbidden}" not in snippet, forbidden
    # 提取 32 位小写 hex 的 id regex 并验证
    m = re.search(r'path_regexp feedback_id "([^"]+)"', snippet)
    assert m
    pattern = re.compile(m.group(1))
    assert pattern.match("/api/v1/feedback/" + "a" * 32)
    assert pattern.match("/api/v1/feedback/" + "0123456789abcdef" * 2)
    for bad_id in ("A" * 32, "a" * 31, "a" * 33, "g" * 32, "a" * 31 + "G"):
        assert not pattern.match("/api/v1/feedback/" + bad_id), bad_id


def test_systemd_unit_is_hardened_single_process_and_has_no_secrets() -> None:
    unit = (DEPLOY_DIR / "lsc-support.service").read_text(encoding="utf-8")
    for needle in (
        "User=lsc-support",
        "Group=lsc-support",
        "WorkingDirectory=/opt/lsc-support/current",
        "EnvironmentFile=/etc/lsc-support/support.env",
        "ExecStart=/opt/lsc-support/current/venv/bin/python -m app",
        "Restart=on-failure",
        "NoNewPrivileges=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "ReadWritePaths=/var/lib/lsc-support",
        "PrivateTmp=true",
        "CapabilityBoundingSet=",
        "UMask=0077",
    ):
        assert needle in unit, needle
    assert "LSC_SUPPORT_ADMIN_KEY" not in unit
    assert "--workers" not in unit and "uvicorn" not in unit.lower()
    assert not re.search(r"ExecStart=.*\s--", unit), "ExecStart 不应携带密钥参数"


def test_deploy_scripts_static_contracts_and_no_key_echo() -> None:
    deploy = (DEPLOY_DIR / "deploy.sh").read_text(encoding="utf-8")
    verify = (DEPLOY_DIR / "verify.sh").read_text(encoding="utf-8")
    for needle in (
        "create-env",
        "validate-env",
        "chmod 0600",
        "chown root:root",
        "flock -n",
        "set_symlink",
        "rollback",
        "health-check",
        "wait_health",
        "systemctl restart",
        "systemctl daemon-reload",
        "render-caddy",
        "--dry-run",
    ):
        assert needle in deploy, needle
    assert "set -x" not in deploy
    # 不允许把密钥 cat/echo 到 stdout（变量名只出现在说明/路径/helper 调用中）
    assert not re.search(r"(^|\s)(echo|printf|cat)\b[^\n]*LSC_SUPPORT_ADMIN_KEY", deploy)
    assert "support.env" in deploy and "/etc/lsc-support/support.env" in deploy
    assert "lsc-support.service" in deploy
    assert "/var/lib/lsc-support" in deploy
    # 只操作自己的 unit：不写 /etc/caddy、不重载 Caddy、不碰防火墙/SSH
    assert not re.search(r"(?:>|\bcp\s+\S+\s+|\binstall\s+\S+\s+\S+\s+|\btee\s+)/etc/caddy", deploy)
    assert "systemctl reload caddy" not in deploy and "systemctl restart caddy" not in deploy
    for forbidden in ("ufw ", "iptables", "sshd", "/etc/ssh", "systemctl reload caddy"):
        assert forbidden not in deploy, forbidden
    # verify 覆盖关键默认拒绝路径与 32 位 hex 路由检查
    for needle in (
        "/admin",
        "/api/v1/admin/session",
        "/api/v1/admin/feedback",
        "/healthz",
        "/docs",
        "/openapi.json",
        "00000000000000000000000000000000",
        "ABCDEF",
        "verify.sh --public",
    ):
        assert needle in verify, needle
    # 不硬编码任何真实域名/公网 IP
    for script in ("deploy.sh", "verify.sh", "render-caddy.sh", "package-release.sh", "helper.py", "lsc-support.service"):
        text = (DEPLOY_DIR / script).read_text(encoding="utf-8")
        assert "lawrence7y" not in text.lower(), script


def test_deploy_dry_run_validates_and_does_not_require_root_or_modify(tmp_path: Path) -> None:
    if not BASH:
        pytest.skip("bash not available")
    tmp_archive = tmp_path / "lsc-support-runtime.tar.gz"
    try:
        pack = run_helper("package-release", "--source", str(SUPPORT_DIR), "--out", str(tmp_archive))
        assert pack.returncode == 0, pack.stderr
        env = os.environ.copy()
        env["PYTHON"] = Path(sys.executable).as_posix()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        dry = subprocess.run(
            [
                BASH,
                (DEPLOY_DIR / "deploy.sh").as_posix(),
                "install",
                "--release",
                tmp_archive.as_posix(),
                "--port",
                "18787",
                "--hostname",
                "support.example.invalid",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
        )
        assert dry.returncode == 0, dry.stderr
        assert "DRY-RUN" in dry.stdout
        assert "127.0.0.1:18787" in dry.stdout
        assert "support.example.invalid" in dry.stdout
        assert "/etc/lsc-support/support.env" in dry.stdout
        assert "LSC_SUPPORT_ADMIN_KEY" not in dry.stdout

        bad_host = subprocess.run(
            [BASH, (DEPLOY_DIR / "deploy.sh").as_posix(), "install", "--release", tmp_archive.as_posix(), "--hostname", "bad host", "--dry-run"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, env=env,
        )
        assert bad_host.returncode != 0

        help_result = subprocess.run(
            [BASH, (DEPLOY_DIR / "deploy.sh").as_posix(), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, env=env,
        )
        assert help_result.returncode == 0
        assert "install" in help_result.stdout and "rollback" in help_result.stdout
    finally:
        for p in (tmp_archive, tmp_archive.with_name(tmp_archive.name + ".sha256")):
            try:
                p.unlink()
            except OSError:
                pass


def test_readme_documents_local_only_ssh_tunnel_cookie_and_cloudflare() -> None:
    doc = (DEPLOY_DIR / "README.md").read_text(encoding="utf-8")
    for needle in (
        "Ubuntu 24.04",
        "--hostname",
        "SSH",
        "X-Forwarded-For",
        "SECURE_COOKIES",
        "Cloudflare",
        "443",
        "verify.sh --local",
        "verify.sh --public",
        "rollback",
        "package-release.sh",
        "Caddy 2.10+",
        "未在真实 Ubuntu 24.04",
    ):
        assert needle in doc, needle
    assert "api.lawrence7y.top" in doc  # 仅作为本次操作员确认域名的显式示例，脚本无默认值
    # 主 README 部署章节同步
    root_readme = (SUPPORT_DIR / "README.md").read_text(encoding="utf-8")
    for needle in ("deploy/README.md", "package-release.sh", "render-caddy.sh", "verify.sh --local", "Cloudflare", "LSC_SUPPORT_SECURE_COOKIES"):
        assert needle in root_readme, needle
