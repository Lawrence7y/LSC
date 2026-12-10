"""AI 高光分析模块。

提供基于 OCR / 视觉 / 场景的直播高光片段自动识别能力。
Valorant 回合检测走 OCR（rapidocr-onnxruntime）与规则评分融合，
不依赖 faster-whisper / open-clip-torch（这两个包已于 2026-10-19 从依赖清单中移除，
运行时代码零导入）。

主要入口::

    from lsc.analyzer import HighlightAnalyzer

    analyzer = HighlightAnalyzer()
    highlights = analyzer.analyze("recording.mp4")
"""
from __future__ import annotations

from lsc.analyzer.pipeline import HighlightAnalyzer

__all__ = ["HighlightAnalyzer"]
