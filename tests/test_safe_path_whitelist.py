"""SEC-04 / SEC-05 的跨语言静态契约守卫。

行为用例在 `lsc-electron/src/utils/safePath.test.ts`（vitest 真跑，含"修复前"对照表），
本文件只守两件 vitest 表达不了的事：

1. **IPC 装配**：两个通道必须都走白名单判定，且失败要把**可读原因**回给渲染层
   （旧实现是静默 false + 一句笼统文案，出问题无从定位）；
2. **旧黑名单不许复活**：`deny by default` 才是 SEC-05 的修复本体 —— 一旦有人把
   `blockedExts` 或 `allowedRootsNorm` 写回 main.ts，这条静态契约就会红。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MAIN_TS = ROOT / "lsc-electron/electron/main.ts"
SAFE_PATH_TS = ROOT / "lsc-electron/electron/safePath.ts"
WS_AUTH_PY = ROOT / "python-backend/ws_auth.py"


def _main() -> str:
    return MAIN_TS.read_text(encoding="utf-8")


def _safe_path() -> str:
    return SAFE_PATH_TS.read_text(encoding="utf-8")


def test_both_ipc_channels_use_the_whitelist_evaluator() -> None:
    """open-path / show-item-in-folder 都必须调用白名单判定，且把原因回给渲染层。"""
    src = _main()
    assert "_evaluateOpenPathForOpen(openPathStr)" in src
    assert "_evaluateOpenPathForReveal(filePath)" in src
    # 失败必须带原因（verdict.reason 同时进日志与 IPC 返回）
    assert src.count("error: verdict.reason") >= 2
    assert "[open-path-rejected]" in src and "[show-item-in-folder-rejected]" in src


def test_legacy_extension_blacklist_does_not_come_back() -> None:
    """SEC-05 的修复本体是 deny by default；黑名单/旧根变量复活即视为回退。"""
    src = _main()
    assert "blockedExts" not in src, "扩展名黑名单不得复活（.js/.wsf/.psm1 等会再次静默放行）"
    assert "allowedRootsNorm" not in src, "旧的宽泛允许根（userData / ~/LSC）不得复活"
    assert "_isSafePath" not in src, "旧判定入口已由 _evaluateOpenPath* 取代"


def test_path_ownership_uses_path_relative() -> None:
    """路径归属必须用 path.resolve + path.relative，而不是字符串前缀比较。"""
    src = _safe_path()
    assert "path.relative(" in src
    assert "path.resolve(" in src


def test_whitelist_covers_the_plan_extension_set() -> None:
    """计划书 SEC-05 明确列出的 8 种扩展名必须在白名单里（少一个就会打断正常打开）。"""
    src = _safe_path()
    for ext in (".mp4", ".mov", ".mkv", ".flv", ".ts", ".jpg", ".png", ".draft"):
        assert f"'{ext}'" in src, f"白名单缺少 {ext}"


def test_reveal_channel_keeps_jianying_draft_root() -> None:
    """「打开草稿目录」按钮传的是剪映草稿目录（不在输出目录下），不能被误杀。"""
    src = _main()
    reveal = src.split("function _evaluateOpenPathForReveal", 1)[1].split("\n}", 1)[0]
    assert "_readJianyingDraftDirFromSettings()" in reveal
    assert "_readOutputDirRoot()" in reveal


def test_origin_premise_is_documented_with_token_as_main_defense() -> None:
    """SEC-04：放行 null/file:// 的前提（loadFile）与"主防线是 token"必须写在代码里。"""
    src = WS_AUTH_PY.read_text(encoding="utf-8")
    body = src.split("def is_origin_allowed", 1)[1].split('if origin in {"null", "file://"}', 1)[0]
    assert "loadFile()" in body
    assert "token" in body
    assert "LSC_WS_TOKEN_REQUIRED" in body
