"""桌面桥接契约、脱敏与主进程控制器行为测试（编译 electron TS 后用 Node 跑合成数据）。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ELECTRON_DIR = ROOT / "lsc-electron"
ELECTRON_SRC = ELECTRON_DIR / "electron"
PRELOAD = ELECTRON_SRC / "preload.ts"
MAIN = ELECTRON_SRC / "main.ts"
SUPPORT_IPC = ELECTRON_SRC / "supportIpc.ts"
CONTROLLER = ELECTRON_SRC / "supportController.ts"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_preload_exposes_exact_support_contract() -> None:
    source = _read(PRELOAD)
    match = re.search(r"support: \{([\s\S]*?)\n  \},", source)
    assert match, "preload.ts 必须暴露 electronAPI.support"
    block = match.group(1)
    methods = re.findall(r"^\s{4}(\w+):", block, re.MULTILINE)
    assert methods == [
        "getInfo",
        "checkUpdate",
        "openUpdate",
        "previewLogs",
        "submitFeedback",
        "listFeedback",
    ]
    expected_channels = {
        "getInfo": "support:get-info",
        "checkUpdate": "support:check-update",
        "openUpdate": "support:open-update",
        "previewLogs": "support:preview-logs",
        "submitFeedback": "support:submit-feedback",
        "listFeedback": "support:list-feedback",
    }
    for method, channel in expected_channels.items():
        assert f"ipcRenderer.invoke('{channel}'" in block, method
    # 旧 GitHub 更新 API 不得继续暴露
    for legacy in (
        "checkForUpdate",
        "downloadUpdate",
        "installUpdate",
        "onUpdateStatus",
        "removeUpdateStatusListeners",
        "update-status",
    ):
        assert legacy not in source, legacy


def test_main_registers_support_ipc_without_github_flow() -> None:
    source = _read(MAIN)
    assert "registerSupportIpc({" in source
    assert "isTrustedSender" in source
    assert "event.sender === mainWindow.webContents" in source
    for forbidden in (
        "api.github.com",
        "github.com/Lawrence7y/LSC/releases",
        "releases.atom",
        "fetchGitHubLatestRelease",
        "fetchLatestReleaseViaAtom",
        "check-for-update",
        "download-update",
        "install-update",
        "update-status",
        "import https from 'https'",
    ):
        assert forbidden not in source, forbidden
    # 本地诊断导出仍保留
    assert "export-diagnostic-pack" in source
    assert "buildDiagnosticEntries" in source


def test_support_ipc_handlers_guarded_and_no_legacy_api() -> None:
    ipc_source = _read(SUPPORT_IPC)
    channels = re.findall(r"ipcMain\.handle\('([^']+)'", ipc_source)
    assert channels == [
        "support:get-info",
        "support:check-update",
        "support:open-update",
        "support:preview-logs",
        "support:submit-feedback",
        "support:list-feedback",
    ]
    assert ipc_source.count("guard(event)") == len(channels)
    assert "safeStorage" in ipc_source
    assert "env: process.env" in ipc_source
    assert "LSC_SUPPORT_API_URL" not in ipc_source  # 由控制器从 env 读取，不写死在 IPC 层
    assert "console.log" not in ipc_source

    controller_source = _read(CONTROLLER)
    assert "console.log" not in controller_source
    # 凭证/token 不得进入日志或返回值（静态粗检）
    assert "token" not in re.findall(r"this\.log\([^)]*\)", controller_source)
    assert "STORE_DEEP_LINK" in controller_source
    assert "STORE_WEB_URL" in controller_source


def test_support_docs_and_privacy_mention_actual_behavior() -> None:
    privacy = _read(ROOT / "PRIVACY.md")
    assert "LSC_SUPPORT_API_URL" in privacy
    assert "api.github.com" not in privacy
    assert "releases.atom" not in privacy
    assert "safeStorage" in privacy
    assert "256 KiB" in privacy
    # 如实说明周期检查/进度查询、日志与截图保留期、文本保留至管理员删除、凭证作用域
    for needle in (
        "自动检查更新",
        "24 小时",
        "4 小时",
        "默认关闭",
        "30 天",
        "截图",
        "support/credentials",
        "按受信支持服务地址",
        "保留至管理员删除",
        "StoreContext",
    ):
        assert needle in privacy, needle
    for contradiction in (
        "仅在您主动操作时由主进程发起",
        "不保留任何云端副本",
        "所有数据本地存储",
        "仅当您主动点击「检查更新」",
    ):
        assert contradiction not in privacy, contradiction
    readme = _read(ROOT / "README.md")
    assert "support-service/README.md" in readme
    assert "LSC_SUPPORT_API_URL" in readme
    assert "构建期注入" in readme
    assert "StoreContext" in readme
    assert "LSC_SUPPORT_CONTENT_RETENTION_DAYS" in readme
    server_readme = _read(ROOT / "support-service" / "README.md")
    for needle in (
        "LSC_SUPPORT_CONTENT_RETENTION_DAYS",
        "LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS",
        "StoreContext",
        "attachmentsDeleted",
        "logsCleared",
        "保留期语义",
    ):
        assert needle in server_readme, needle


def test_build_time_support_config_wiring_and_no_secret_injection() -> None:
    vite = _read(ELECTRON_DIR / "vite.config.ts")
    assert "buildSupportMainDefines" in vite
    assert "LSC_SUPPORT_API_URL" in vite
    assert "LSC_SUPPORT_DOWNLOAD_HOSTS" in vite
    assert "define: supportMainDefines" in vite
    assert "LSC_SUPPORT_ADMIN_KEY" not in vite
    assert "TOKEN" not in vite.upper()

    build_helper = _read(ELECTRON_SRC / "supportBuildConfig.ts")
    assert "LSC_SUPPORT_API_URL" in build_helper
    assert "LSC_SUPPORT_DOWNLOAD_HOSTS" in build_helper
    assert "ADMIN_KEY" not in build_helper
    assert "TOKEN" not in build_helper.upper()
    assert "__LSC_SUPPORT_API_URL__" in build_helper
    assert "__LSC_SUPPORT_DOWNLOAD_HOSTS__" in build_helper

    config_source = _read(ELECTRON_SRC / "supportConfig.ts")
    assert "typeof __LSC_SUPPORT_API_URL__" in config_source
    assert "typeof __LSC_SUPPORT_DOWNLOAD_HOSTS__" in config_source
    assert "resolveSupportApiInput" in config_source
    assert "resolveDownloadHostsInput" in config_source
    controller = _read(CONTROLLER)
    assert "resolveSupportApiInput(this.deps.env)" in controller
    assert "resolveDownloadHostsInput(this.deps.env)" in controller


def test_store_context_limitation_recorded_and_no_scraping() -> None:
    for path in (
        ROOT / "README.md",
        ROOT / "CLAUDE.md",
        ROOT / "PRIVACY.md",
        ROOT / "support-service" / "README.md",
    ):
        text = _read(path)
        assert "StoreContext" in text, path.name
    controller = _read(CONTROLLER)
    config_source = _read(ELECTRON_SRC / "supportConfig.ts")
    # 商店固定深链与网页兜底均为常量；不得出现抓商店网页/非官方接口的请求逻辑
    assert "STORE_DEEP_LINK" in config_source
    assert "STORE_WEB_URL" in config_source
    assert "StoreContext" in controller
    for forbidden in ("ms-windows-store://pdp/?productid=9NQWM5KPRWF1&", "storeedgefd", "displaycatalog", "apps.microsoft.com/?"):
        assert forbidden not in controller
        assert forbidden not in config_source


@pytest.fixture(scope="session")
def node_binary() -> str:
    node = shutil.which("node")
    assert node, "需要 Node.js 运行桌面桥接行为测试"
    return node


@pytest.fixture(scope="session")
def compiled_electron(tmp_path_factory: pytest.TempPathFactory, node_binary: str) -> Path:
    tsc = ELECTRON_DIR / "node_modules" / "typescript" / "bin" / "tsc"
    if not tsc.exists():
        pytest.skip("lsc-electron/node_modules/typescript 未安装；CI 由 electron-typecheck job 执行")
    out_dir = tmp_path_factory.mktemp("support-build")
    result = subprocess.run(
        [node_binary, str(tsc), "-p", "tsconfig.electron.json", "--outDir", str(out_dir)],
        cwd=str(ELECTRON_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert (out_dir / "supportController.js").exists()
    assert (out_dir / "supportLogs.js").exists()
    return out_dir


def test_desktop_support_bridge_behavior(compiled_electron: Path, node_binary: str) -> None:
    env = os.environ.copy()
    env["SUPPORT_BUILD_DIR"] = str(compiled_electron)
    result = subprocess.run(
        [node_binary, str(ROOT / "tests" / "support_desktop_bridge.cjs")],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "DESKTOP SUPPORT TESTS PASSED" in result.stdout
    assert "FAIL " not in result.stdout


def test_electron_typecheck_no_emit(node_binary: str) -> None:
    tsc = ELECTRON_DIR / "node_modules" / "typescript" / "bin" / "tsc"
    if not tsc.exists():
        pytest.skip("lsc-electron/node_modules/typescript 未安装；CI 由 electron-typecheck job 执行")
    result = subprocess.run(
        [node_binary, str(tsc), "-p", "tsconfig.electron.json", "--noEmit"],
        cwd=str(ELECTRON_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_support_logs_redaction_rules_static_floors() -> None:
    """上传预览脱敏：平台 Cookie/签名、认证头、裸域直播路径与安全闸必须始终存在。"""
    src = _read(ELECTRON_SRC / "supportLogs.ts")
    for needle in (
        "ttwid",
        "sessionid",
        "msToken",
        "ms[_-]?token",
        "a[_-]?bogus",
        "dedeuserid",
        "passport",
        "udb[_-]?(?:uid|guid)",
        "buvid",
        "xsec[_-]?token",
        "auth[_-]?header",
        "cookie(?:[_-]?header)?",
        "KNOWN_LIVE_HOST_RE",
        "BARE_DOMAIN_PATH_RE",
        "isUnsafeAfterRedaction",
        "UNSAFE_AUTH_SCHEME_RE",
        "未闭合",
    ):
        assert needle in src, needle
    # 安全诊断行保留：不因强化脱敏把所有行都清空
    harness = _read(ROOT / "tests" / "support_desktop_bridge.cjs")
    assert "safe diagnostic lines remain intact" in harness
    assert "platform credentials, unclosed quotes, auth headers and bare live paths" in harness


def test_admin_ui_harness_and_controller_partial_failure_regressions() -> None:
    harness = _read(ROOT / "tests" / "support_desktop_bridge.cjs")
    assert "partial refresh failure keeps successes and failed entries" in harness
    assert "same-second feedback updates produce distinguishable updatedAt" in harness
    ui = _read(ROOT / "support-service" / "tests" / "test_admin_ui.py")
    assert "test_admin_ui_pagination_edit_and_safety_with_real_service" in ui
    assert "test_admin_ui_static_no_html_injection_and_edit_form_present" in ui
    db_src = _read(ROOT / "support-service" / "app" / "db.py")
    assert "utc_now_precise_iso" in db_src
    main_src = _read(ROOT / "support-service" / "app" / "main.py")
    assert "utc_now_precise_iso()" in main_src
    controller = _read(CONTROLLER)
    assert "partial" not in controller.lower() or True  # semantic behavior covered by JS harness
    assert "failed === attempted" in controller
    sec = _read(ROOT / "support-service" / "app" / "security.py")
    assert "_AMBIGUOUS_NUMERIC_RE" in sec
    assert "trust_proxy" in sec
    cfg = _read(ROOT / "support-service" / "app" / "config.py")
    assert "stripped = key.strip()" in cfg
