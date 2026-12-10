"""vulture 白名单：显式声明"看着没用但必须保留"的符号，并写明原因。

用法::

    python -m vulture lsc python-backend vulture_whitelist.py --min-confidence 80

vulture 把本文件里出现的名字视为"已使用"，因此下面每一项都必须带原因，
不允许只写符号名（否则后来人无法判断它是真需要还是懒得处理）。

登记口径（2026-10-19 S-03）：只登记"**协议/框架要求必须存在**、但本实现不读取"的符号。
凡是"曾经有用、现在没用了"的一律删除，不往这里塞 —— 白名单不是死代码的垃圾桶。
"""
from __future__ import annotations

# ── 上下文管理器协议签名（vulture 无法识别隐式调用约定）──────────────────
# lsc/utils/process_launcher.py:241 的 `def __exit__(self, *exc_info: object) -> None:`
# 是 `with` 语句协议规定的固定签名：解释器按 `__exit__(exc_type, exc, tb)` 传三个实参。
# 本实现只做名额归还、不读取这三个值，所以 vulture 判定参数未使用 —— 这是**误报**：
# 删掉 `*exc_info` 会让签名与协议不符（传参直接 TypeError），也过不了 mypy。
#
# ruff 的 B018/F821 是"裸名字"必然触发的两条：本文件只被 vulture 当符号表读取、
# 永远不会被 import，故就地豁免，而不是把整个文件塞进 ruff exclude（那会掩盖真实问题）。
exc_info  # noqa: B018, F821
