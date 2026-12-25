"""管理台静态页集成测试：happy-dom 加载真实 admin.html + admin.js，对接真实本地服务。

只使用临时 SQLite 与合成数据；验证分页、筛选、删除后页码修正、快速切换详情防旧覆盖、
PATCH 发布编辑（不删重建）与文案安全渲染。
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from app.config import SupportConfig
from app.main import STATIC_DIR, create_app

ROOT = Path(__file__).resolve().parents[2]
LSC_ELECTRON = ROOT / "lsc-electron"
HARNESS = Path(__file__).resolve().parent / "admin_ui_harness.cjs"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def live_server(make_config):
    config: SupportConfig = make_config()
    app = create_app(config)
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    try:
        yield f"http://127.0.0.1:{port}", config
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_admin_ui_pagination_edit_and_safety_with_real_service(live_server) -> None:
    node = shutil.which("node")
    assert node, "需要 Node.js 运行管理台集成测试"
    happy_dom = LSC_ELECTRON / "node_modules" / "happy-dom"
    assert happy_dom.exists(), "缺少 happy-dom（lsc-electron devDependencies）"
    base_url, config = live_server
    env = os.environ.copy()
    env.update(
        {
            "ADMIN_STATIC_DIR": str(STATIC_DIR),
            "ADMIN_BASE_URL": base_url,
            "ADMIN_KEY": config.admin_key,
            "ADMIN_NODE_MODULES": str(LSC_ELECTRON / "node_modules"),
        }
    )
    result = subprocess.run(
        [node, str(HARNESS)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=str(ROOT),
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "ADMIN_UI_HARNESS_OK" in result.stdout


def test_admin_ui_static_no_html_injection_and_edit_form_present() -> None:
    html = (STATIC_DIR / "admin.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "admin.js").read_text(encoding="utf-8")
    assert 'id="release-edit-form"' in html
    for field_id in (
        "release-installer-url",
        "release-installer-sha256",
        "release-installer-size",
        "release-edit-installer-url",
        "release-edit-installer-sha256",
        "release-edit-installer-size",
    ):
        assert f'id="{field_id}"' in html, field_id
        assert field_id in js, field_id
    assert 'id="feedback-prev"' in html and 'id="feedback-next"' in html
    assert 'id="feedback-page-info"' in html
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in js, forbidden
    # 管理台 PATCH 调用（发布编辑与反馈更新）
    assert "method: 'PATCH'" in js
    assert "'/api/v1/admin/releases/'" in js
    # 防止旧详情响应覆盖：请求序号比对
    assert "detailRequestSeq" in js
    assert "feedbackRequestSeq" in js
    # 分页参数带 offset/total
    assert "offset=" in js
    assert "feedbackTotal" in js
