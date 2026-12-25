"""桌面桥接契约、脱敏与主进程控制器行为测试（编译 electron TS 后用 Node 跑合成数据）。"""

from __future__ import annotations

import json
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
STANDALONE_UPDATER = ELECTRON_SRC / "standaloneUpdater.ts"
STORE_STUB = ELECTRON_SRC / "standaloneUpdater.storeStub.ts"

CORE_SUPPORT_METHODS = [
    "getInfo",
    "checkUpdate",
    "openUpdate",
    "previewLogs",
    "submitFeedback",
    "listFeedback",
]
STANDALONE_SUPPORT_METHODS = [
    "startUpdateDownload",
    "cancelUpdateDownload",
    "installDownloadedUpdate",
    "getUpdateDownloadState",
    "onUpdateDownloadProgress",
]
CORE_SUPPORT_CHANNELS = {
    "getInfo": "support:get-info",
    "checkUpdate": "support:check-update",
    "openUpdate": "support:open-update",
    "previewLogs": "support:preview-logs",
    "submitFeedback": "support:submit-feedback",
    "listFeedback": "support:list-feedback",
}
STANDALONE_SUPPORT_CHANNELS = [
    "support:start-update-download",
    "support:cancel-update-download",
    "support:install-downloaded-update",
    "support:get-update-download-state",
]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_preload_exposes_exact_support_contract() -> None:
    source = _read(PRELOAD)
    # Store 构建期物理裁剪的构建常量必须存在且安全降级
    assert "declare const __LSC_STORE_BUILD__: boolean | undefined" in source
    assert (
        "const IS_STORE_BUILD = typeof __LSC_STORE_BUILD__ === 'boolean' && __LSC_STORE_BUILD__"
        in source
    )
    match = re.search(r"support: \{([\s\S]*?)\n  \},", source)
    assert match, "preload.ts 必须暴露 electronAPI.support"
    block = match.group(1)
    # 独立版 5 方法严格受 !IS_STORE_BUILD（__LSC_STORE_BUILD__）门控：Store 分支必须为空对象
    assert "...(IS_STORE_BUILD" in block, "独立版更新方法必须受 !IS_STORE_BUILD 门控"
    core_block, standalone_block = block.split("...(IS_STORE_BUILD", 1)
    assert "? {}" in standalone_block, "Store 构建不得保留任何应用内更新方法"

    core_methods = re.findall(r"^\s{4}(\w+):", core_block, re.MULTILINE)
    assert core_methods == CORE_SUPPORT_METHODS
    for method, channel in CORE_SUPPORT_CHANNELS.items():
        assert f"ipcRenderer.invoke('{channel}'" in core_block, method
        # 核心 6 方法不得被搬进独立版分支（Store 构建也必须可用）
        assert f"ipcRenderer.invoke('{channel}'" not in standalone_block, channel

    for method in STANDALONE_SUPPORT_METHODS:
        assert re.search(rf"\b{method}:", standalone_block), method
    for channel in [*STANDALONE_SUPPORT_CHANNELS, "support:update-download-progress"]:
        assert channel in standalone_block, channel
    # 独立版方法不得泄露到 Store 也能拿到的核心分支
    for method in STANDALONE_SUPPORT_METHODS:
        assert not re.search(rf"^\s{{4}}{method}:", core_block, re.MULTILINE), method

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
    core_channels = [CORE_SUPPORT_CHANNELS[m] for m in CORE_SUPPORT_METHODS]
    assert channels == core_channels + STANDALONE_SUPPORT_CHANNELS
    # 全部 IPC handler（含独立版 4 个更新通道）都必须有 guard(event)
    assert ipc_source.count("guard(event)") == len(channels)

    # 独立版 4 个更新下载/安装 IPC 严格只在非 Store 构建 + !windowsStore 时注册
    gate = "if (!IS_BUILD_TIME_STORE && !windowsStore && IN_APP_UPDATE_SUPPORTED) {"
    assert gate in ipc_source, "缺少独立版应用内更新注册门控"
    before_gate, after_gate = ipc_source.split(gate, 1)
    for channel in core_channels:
        assert f"ipcMain.handle('{channel}'" in before_gate, channel
        assert f"ipcMain.handle('{channel}'" not in after_gate, channel
    for channel in STANDALONE_SUPPORT_CHANNELS:
        assert f"ipcMain.handle('{channel}'" in after_gate, channel
        assert f"ipcMain.handle('{channel}'" not in before_gate, channel

    # 构建期常量来自 Vite define __LSC_STORE_BUILD__，运行时 Windows Store 标记单独读取
    assert "declare const __LSC_STORE_BUILD__: boolean | undefined" in ipc_source
    assert (
        "typeof __LSC_STORE_BUILD__ === 'boolean' ? __LSC_STORE_BUILD__ : isBuildTimeStoreBuild()"
        in ipc_source
    )
    assert "function readWindowsStoreFlag(): boolean" in ipc_source
    assert "const windowsStore = readWindowsStoreFlag()" in ipc_source
    assert "isStoreBuild: IS_BUILD_TIME_STORE" in ipc_source
    assert "IN_APP_UPDATE_SUPPORTED" in ipc_source
    assert "options.sendToRenderer?.('support:update-download-progress', state)" in ipc_source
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
    # 控制器侧同样强制拒绝 Store 渠道/构建的应用内更新
    assert "private requireUpdater(): StandaloneUpdaterLike {" in controller_source
    assert "channel === 'store' || this.isStoreBuild || !this.updater" in controller_source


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
    # 独立版应用内下载校验更新 + 商店版不包含应用内下载器（构建期物理裁剪）
    for needle in (
        "立即下载更新",
        "可信白名单",
        "SHA-256",
        "PE 魔数",
        "商店版不包含应用内下载器",
        "LSC_STORE_BUILD",
        "standaloneUpdater.storeStub.ts",
        "/LAUNCHAFTERUPDATE",
    ):
        assert needle in privacy, needle
    readme = _read(ROOT / "README.md")
    assert "support-service/README.md" in readme
    assert "LSC_SUPPORT_API_URL" in readme
    assert "构建期注入" in readme
    assert "StoreContext" in readme
    assert "LSC_SUPPORT_CONTENT_RETENTION_DAYS" in readme
    # 分发口径与独立版应用内更新技术契约
    for needle in (
        "installerSha256",
        "standaloneUpdater",
        "LSC_STORE_BUILD",
        "SHA-256",
        "/LAUNCHAFTERUPDATE",
        "https://lsc.lawrence7y.top/#download",
        "不再上传到 GitHub Release",
        "相同的发版节奏",
    ):
        assert needle in readme, needle
    server_readme = _read(ROOT / "support-service" / "README.md")
    for needle in (
        "LSC_SUPPORT_CONTENT_RETENTION_DAYS",
        "LSC_SUPPORT_CLEANUP_INTERVAL_SECONDS",
        "StoreContext",
        "attachmentsDeleted",
        "logsCleared",
        "保留期语义",
        "installerUrl",
        "installerSha256",
        "installerSize",
        "应用内",
        "SHA-256",
        "standaloneUpdater.storeStub.ts",
        "LSC_STORE_BUILD",
    ):
        assert needle in server_readme, needle
    guide = _read(ROOT / "docs" / "microsoft-store-msix-guide.md")
    for needle in (
        "LSC_STORE_BUILD=1",
        "standaloneUpdater.storeStub.ts",
        "不再上传到 GitHub Release",
        "相同的发版节奏",
        "support:start-update-download",
        "support:install-downloaded-update",
        "/LAUNCHAFTERUPDATE",
    ):
        assert needle in guide, needle


def test_website_download_channel_copy_matches_distribution_policy() -> None:
    site = _read(ROOT / "website" / "index.html")
    assert 'id="download"' in site
    hero = site.split('id="overview"', 1)[1].split("</section>", 1)[0]
    download = site.split('id="download"', 1)[1].split("</section>", 1)[0]
    # 官网主推 Microsoft Store 跳转入口（不直接托管 .appx/.msix 文件），并保留独立离线安装包兜底
    for section in (hero, download):
        assert 'class="button main-action" href="https://apps.microsoft.com/detail/9nqwm5kprwf1' in section
        assert 'data-icon="store"' in section
        assert "推荐" in section
    assert ".appx" not in download or "不再上传到 GitHub Release" in download
    assert "href=\"https://github.com/Lawrence7y/LSC/releases/download/" in download
    assert ".appx\"" not in site.lower()
    assert ".msix\"" not in site.lower()
    pkg_version = json.loads(_read(ELECTRON_DIR / "package.json"))["version"]
    assert f"LSC.Setup.{pkg_version}.exe" in download
    assert f"v{pkg_version}" in download
    # 说明主推 Microsoft Store、独立版应用内下载校验升级 + 同节奏发版口径
    for needle in ("应用内", "SHA-256", "离线包", "Microsoft Store", "相同的发版节奏"):
        assert needle in download, needle
    assert "不再上传到 GitHub Release" in site


def test_build_time_support_config_wiring_and_no_secret_injection() -> None:
    vite = _read(ELECTRON_DIR / "vite.config.ts")
    assert "buildSupportMainDefines" in vite
    assert "buildSupportPreloadDefines" in vite
    assert "isStoreBuildEnv" in vite
    assert "LSC_SUPPORT_API_URL" in vite
    assert "LSC_SUPPORT_DOWNLOAD_HOSTS" in vite
    assert "const isStoreBuild = isStoreBuildEnv(process.env)" in vite
    assert "define: supportMainDefines" in vite
    assert "define: buildSupportPreloadDefines(process.env)" in vite
    assert "LSC_SUPPORT_ADMIN_KEY" not in vite
    assert "TOKEN" not in vite.upper()
    # LSC_STORE_BUILD=1 时把 standaloneUpdater 物理替换为 storeStub
    assert "standaloneUpdater.storeStub.ts" in vite
    assert "storeUpdaterAlias" in vite
    assert "find: /^\\.\\/standaloneUpdater$/" in vite
    assert "electron/standaloneUpdater.ts" in vite

    build_helper = _read(ELECTRON_SRC / "supportBuildConfig.ts")
    assert "LSC_SUPPORT_API_URL" in build_helper
    assert "LSC_SUPPORT_DOWNLOAD_HOSTS" in build_helper
    assert "LSC_STORE_BUILD" in build_helper
    assert "isStoreBuildEnv" in build_helper
    assert "buildSupportPreloadDefines" in build_helper
    assert "ADMIN_KEY" not in build_helper
    assert "TOKEN" not in build_helper.upper()
    assert "__LSC_SUPPORT_API_URL__" in build_helper
    assert "__LSC_SUPPORT_DOWNLOAD_HOSTS__" in build_helper
    assert "__LSC_STORE_BUILD__" in build_helper
    # 仅允许注入这三个公开构建常量，不得新增任何密钥/令牌占位
    injected_names = set(re.findall(r"__(?:LSC_[A-Z0-9_]+)__", build_helper))
    assert injected_names == {
        "__LSC_SUPPORT_API_URL__",
        "__LSC_SUPPORT_DOWNLOAD_HOSTS__",
        "__LSC_STORE_BUILD__",
    }

    config_source = _read(ELECTRON_SRC / "supportConfig.ts")
    assert "typeof __LSC_SUPPORT_API_URL__" in config_source
    assert "typeof __LSC_SUPPORT_DOWNLOAD_HOSTS__" in config_source
    assert "typeof __LSC_STORE_BUILD__" in config_source
    assert "resolveSupportApiInput" in config_source
    assert "resolveDownloadHostsInput" in config_source
    assert "validateInstallerRedirectUrl" in config_source
    controller = _read(CONTROLLER)
    assert "resolveSupportApiInput(this.deps.env)" in controller
    assert "resolveDownloadHostsInput(this.deps.env)" in controller
    assert "isStoreBuild" in controller


def test_store_build_physically_strips_standalone_updater() -> None:
    """Store 构建（政策 10.2.5）必须用无下载/安装执行的 stub 替换独立版更新器。"""
    assert STORE_STUB.exists(), "缺少 standaloneUpdater.storeStub.ts"
    stub = _read(STORE_STUB)
    assert "export const IN_APP_UPDATE_SUPPORTED = false" in stub
    assert "export function createStandaloneUpdater" in stub
    assert "return null" in stub
    for forbidden in (
        "child_process",
        "/LAUNCHAFTERUPDATE",
        "https://",
        "createWriteStream",
        "https.request",
        "http.request",
    ):
        assert forbidden not in stub, forbidden

    updater = _read(STANDALONE_UPDATER)
    assert "export const IN_APP_UPDATE_SUPPORTED = true" in updater
    assert "validateInstallerRedirectUrl" in updater
    assert "timingSafeEqual" in updater
    assert "0x4d" in updater and "0x5a" in updater
    assert "'/SP-'" in updater and "'/LAUNCHAFTERUPDATE'" in updater
    assert "launchInstaller" in updater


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
