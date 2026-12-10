"""可维护性棘轮（MNT-01/02/03/05，2026-12-10）。

审计把这四项列为「持续进行」。它们的正解是分模块重构 + 把每处事故注释都变成
回归测试 —— 那是多天的工作，不是一次 PR 能安全交付的。这里做的是**棘轮**：
把当前规模钉住，只能降不能涨。

为什么值得有：代码库在 2026-09→12 之间，`room_handler.py` 从 10,961 行涨到
11,088 行、日期式事故注释从 76 处涨到 170+ 处 —— 说明「以后再说」在事实上
等于「继续变差」。棘轮把「以后再说」变成「先别变差」。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 上限 = 2026-12-10 实测值（留少量余量给格式化/导入重排）。
LIMITS = {
    "python-backend/handlers/room_handler.py": 11_150,
    "lsc-electron/src/pages/Workbench/index.tsx": 5_300,
    "lsc/core/orchestrator.py": 5_400,
}
# 日期式事故注释（MNT-05）当前实测值；只许降不许涨。
DATE_STAMP_COMMENT_LIMIT = 200


def _line_count(relative_path: str) -> int:
    return len((ROOT / relative_path).read_text(encoding="utf-8").splitlines())


def test_giant_files_do_not_grow() -> None:
    """MNT-01/02/03：超长文件不得继续变大（要变大就先拆分）。"""
    offenders = {
        path: (_line_count(path), limit)
        for path, limit in LIMITS.items()
        if _line_count(path) > limit
    }
    assert not offenders, (
        "以下文件超过棘轮上限，请先拆分再继续加功能（MNT-01/02/03）："
        + ", ".join(f"{p} {n}>{limit}" for p, (n, limit) in offenders.items())
    )


def test_registered_room_handlers_function_is_not_growing() -> None:
    """MNT-01 的核心：`register_room_handlers()` 单函数体量不得继续增长。"""
    source = (ROOT / "python-backend/handlers/room_handler.py").read_text(encoding="utf-8")
    start = source.index("def register_room_handlers(")
    body = source[start:]
    # 该函数的结束位置：下一个顶格 def/class 或文件尾
    match = re.search(r"\n(def |class )", body[1:])
    func_body = body if match is None else body[: match.start() + 1]
    lines = len(func_body.splitlines())
    assert lines <= 6_450, (
        f"register_room_handlers() 体量 {lines} 行，超过棘轮上限 6,450 行；"
        "拆分领域模块（房间/预览/录制/时间轴/导出/持续分析/设置）再继续加功能"
    )


def test_date_stamp_comments_do_not_keep_multiplying() -> None:
    """MNT-05：新事故必须落成回归测试，而不是又一条「2026-xx-xx 事故」注释。

    只拦**增长**，不要求一次性清完存量（存量 170+ 处集中在 room_handler 等文件，
    一次清完会把有意义的「为什么」也删掉）。
    """
    pattern = re.compile(r"20\d{2}-\d{2}-\d{2}")
    total = 0
    for root in (ROOT / "lsc", ROOT / "python-backend", ROOT / "lsc-electron" / "electron"):
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix not in {".py", ".ts", ".tsx"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            total += sum(1 for line in text.splitlines() if pattern.search(line))
    assert total <= DATE_STAMP_COMMENT_LIMIT, (
        f"日期式事故注释共 {total} 处，超过棘轮上限 {DATE_STAMP_COMMENT_LIMIT}。"
        "新修的事故请补回归测试并在注释里写测试名，不要再堆注释。"
    )
