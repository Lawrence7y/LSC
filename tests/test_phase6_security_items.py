"""SEC-04 / SEC-05 / SEC-06 的守卫。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN_TS = (ROOT / "lsc-electron" / "electron" / "main.ts").read_text(encoding="utf-8")


# ── SEC-05：`_isSafePath` 扩展名白名单 ──────────────────────────────


def _is_safe_path_body() -> str:
    start = MAIN_TS.index("function _isSafePath(")
    end = MAIN_TS.index("\n}", start)
    return MAIN_TS[start:end]


def test_is_safe_path_uses_extension_whitelist() -> None:
    """必须是白名单，不能是黑名单。

    黑名单的出问题方式很糟：漏一个没想到的可执行后缀就漏一次，
    而漏一次的后果是 RCE。白名单反过来 —— 没想到的一律不放行。
    """
    body = _is_safe_path_body()
    assert "allowedExts" in body
    assert "blockedExts" not in body


def test_is_safe_path_allows_only_app_output_types() -> None:
    body = _is_safe_path_body()
    for ext in (".mp4", ".mkv", ".flv", ".png", ".log"):
        assert f"'{ext}'" in body, f"白名单缺少 {ext}"
    # 可执行类必须不在白名单里
    for ext in (".exe", ".bat", ".ps1", ".cmd", ".vbs", ".scr", ".lnk", ".msi"):
        assert f"'{ext}'" not in body, f"白名单不应包含 {ext}"


def test_is_safe_path_still_keeps_symlink_protection() -> None:
    """目录白名单 + 符号链接解析（AND 语义）不能被改回 OR。

    只看**代码行**：注释里会引用旧写法作对比，不能把注释当实现。
    """
    body = _is_safe_path_body()
    assert "realpathSync" in body
    code_lines = [ln for ln in body.splitlines() if not ln.strip().startswith("//")]
    joined = chr(10).join(code_lines)
    # AND 语义：任一条不通过即拒绝
    assert "!insideWhitelist(resolved) || !insideWhitelist(realResolved)" in joined
    # 且不能出现"任一条通过即放行"的旧 OR 写法
    assert "insideWhitelist(resolved) || insideWhitelist(realResolved)" not in joined


def test_is_safe_path_allows_directories() -> None:
    """「打开输出文件夹」传的是目录，没有扩展名 —— 必须放行。"""
    body = _is_safe_path_body()
    assert "isDirectory()" in body


def test_is_safe_path_strips_trailing_dots_and_spaces() -> None:
    """Win32 ShellExecute 会剥尾部的点与空格：`file.mp4.exe.` 按 .exe 执行。"""
    body = _is_safe_path_body()
    assert "replace(/[. ]+$/, '')" in body


# ── SEC-06：shim 已删除 ────────────────────────────────────────────


def test_electron_shim_is_removed() -> None:
    """`src/shims/electron.ts` 会在运行时重命名 node_modules 里的文件，脆弱且危险。"""
    assert not (ROOT / "lsc-electron" / "src" / "shims" / "electron.ts").exists()


def test_nothing_references_the_shim() -> None:
    for folder in ("src", "electron"):
        base = ROOT / "lsc-electron" / folder
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in {".ts", ".tsx", ".json", ".html"}:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            assert "shims/electron" not in text, f"{path} 仍引用已删除的 shim"


def test_renderer_gets_api_via_contextbridge() -> None:
    """渲染层的正规入口是 preload 的 contextBridge，不是运行时 hack。"""
    preload = (ROOT / "lsc-electron" / "electron" / "preload.ts").read_text(encoding="utf-8")
    assert "contextBridge.exposeInMainWorld('electronAPI'" in preload
