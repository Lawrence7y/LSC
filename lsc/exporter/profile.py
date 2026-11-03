"""导出预设与编码参数的**唯一**构建逻辑（计划 PR-2.1/2.2/2.4、EXP-01、S-06、S-07）。

在它之前，同一套逻辑存在**两份且已漂移**：

- `python-backend/handlers/export_handlers.py`
- `python-backend/handlers/room_handler.py`

两份 `codec_map` 都缺 `h264_qsv` / `h264_amf` / `hevc_*` / `h264_videotoolbox`，
而设置页允许选这些值 ⇒ `codec_map.get(encoder, 'libx264')` 静默回落，
用户以为在用硬件编码，实际在跑 CPU（2026-11-03 实测确认）。

两份内置导出预设也完全重复，且每个预设都写死 `h264_nvenc`，在无 N 卡的
机器上只能靠"能不能跑起来"来发现，UI 不会有任何提示。

本模块把这些收敛到一处，并统一走 `lsc.utils.encoder_caps.resolve_encoder`。
"""
from __future__ import annotations

from typing import Any

from lsc.config import ExportProfile
from lsc.utils.encoder_caps import COPY, LIBX264, resolve_encoder

# ── 内置导出预设 ──────────────────────────────────────────────────────
#
# 参数取舍（EXP-01）：
# - `codec` 一律用 `auto`，由 resolve_encoder 决定实际编码器。
#   `original` 保持 `copy`（原画直出，不重编码）。
# - `resolution` 用 `宽x高` 且**只做缩放上限**：源比目标小时不放大
#   （旧实现把 720p 源强放大到 1920x1080，白白增加体积与耗时）。
# - `framerate` 一律 `原画`：旧 `high_quality` 写死 60，对 30fps 源会插帧。
#   真要改帧率应当由用户显式选择，不该是预设的隐含副作用。

_BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "douyin_vertical": {
        "label": "抖音竖屏",
        "codec": "auto",
        "crf": 23,
        "resolution": "1080x1920",
        "framerate": "原画",
        "audio_bitrate": "128k",
        "vertical_crop": True,
    },
    "bilibili_horizontal": {
        "label": "B站横屏",
        "codec": "auto",
        "crf": 23,
        "resolution": "1920x1080",
        "framerate": "原画",
        "audio_bitrate": "128k",
        "vertical_crop": False,
    },
    "original": {
        "label": "原画直出",
        "codec": COPY,
        "crf": 0,
        "resolution": "",
        "framerate": "原画",
        "audio_bitrate": "128k",
        "vertical_crop": False,
    },
    "high_quality": {
        "label": "高品质存档",
        "codec": "auto",
        "crf": 18,
        "resolution": "",
        # 旧值 "60"：对 30fps 源会插帧，且没人要求过。改为保持原帧率。
        "framerate": "原画",
        "audio_bitrate": "256k",
        "vertical_crop": False,
    },
    "small_file": {
        "label": "小文件快速",
        # 旧值 hevc_nvenc：无 N 卡必失败，且 codec_map 里压根没有它。
        "codec": "auto",
        "crf": 28,
        "resolution": "1280x720",
        "framerate": "原画",
        "audio_bitrate": "96k",
        "vertical_crop": False,
    },
}

#: 内置预设的公开顺序（下拉列表用）。
BUILTIN_PRESET_ORDER = (
    "douyin_vertical",
    "bilibili_horizontal",
    "original",
    "high_quality",
    "small_file",
)

_RATE_MODE_MAP = {
    "CRF 质量": "crf",
    "码率限制": "bitrate",
    "不限制": "unrestricted",
}


def builtin_presets() -> dict[str, dict[str, Any]]:
    """内置预设的浅拷贝（调用方可能就地修改，不要共享可变状态）。"""
    return {pid: dict(cfg) for pid, cfg in _BUILTIN_PRESETS.items()}


def get_export_preset(preset_id: str, load_settings) -> dict[str, Any] | None:
    """按 ID 取预设：自定义优先，其次内置。返回 None 表示不存在。

    ``load_settings`` 由调用方注入（避免本模块反向依赖 backend 层）。
    """
    if not preset_id:
        return None
    try:
        custom = load_settings().get("appSettings", {}).get("custom_export_presets", [])
        if isinstance(custom, list):
            for cp in custom:
                if isinstance(cp, dict) and cp.get("id") == preset_id:
                    return {
                        "codec": cp.get("codec", "auto"),
                        "crf": cp.get("crf", 23),
                        "resolution": cp.get("resolution", ""),
                        "framerate": cp.get("framerate", "原画"),
                        "audio_bitrate": cp.get("audio_bitrate", "128k"),
                        "vertical_crop": bool(cp.get("vertical_crop", False)),
                    }
    except Exception as exc:  # noqa: BLE001 - 自定义预设损坏不能拖垮导出
        import logging

        logging.getLogger(__name__).warning(
            "读取自定义导出预设失败，回退内置预设: %s", exc
        )
    preset = _BUILTIN_PRESETS.get(preset_id)
    return dict(preset) if preset else None


def parse_fps(framerate: str) -> float:
    """``原画``/空 → 0.0（表示不改变帧率）。"""
    if not framerate or framerate == "原画":
        return 0.0
    try:
        return float(framerate)
    except (TypeError, ValueError):
        return 0.0


def normalize_resolution(resolution: str) -> str:
    """`1920:1080` → `1920x1080`；其余原样返回（FFmpeg 两种都接受，保留 x）。"""
    return resolution.replace(":", "x") if resolution and ":" in resolution else resolution


def build_export_profile(
    settings: dict[str, Any],
    preset_id: str | None = None,
    *,
    load_settings,
) -> tuple[ExportProfile, str]:
    """全系统唯一的 ExportProfile 构建入口。

    返回 ``(profile, fallback_reason)``：``fallback_reason`` 非空时表示
    首选编码器在本机不可用、已回落，**UI 应当把它显示出来**。
    """
    encoder = settings.get("encoder", "auto")
    try:
        crf_val = int(settings.get("crf", 23))
    except (TypeError, ValueError):
        crf_val = 23
    resolution = settings.get("resolution", "")
    framerate = settings.get("framerate", "原画")
    audio_br = settings.get("audio_bitrate", "128k")
    vertical_crop = False

    if preset_id:
        preset = get_export_preset(preset_id, load_settings)
        if preset:
            encoder = preset.get("codec", encoder)
            crf_val = preset.get("crf", crf_val)
            resolution = preset.get("resolution", resolution)
            framerate = preset.get("framerate", framerate)
            audio_br = preset.get("audio_bitrate", audio_br)
            vertical_crop = preset.get("vertical_crop", vertical_crop)

    bitrate = str(settings.get("bitrate", 8000))
    video_bitrate = bitrate if bitrate.endswith(("k", "M")) else f"{bitrate}k"

    resolution = normalize_resolution(resolution)
    enc_preset = settings.get("preset", "medium")

    resolution_obj = resolve_encoder(encoder)
    codec = resolution_obj.actual
    reason = resolution_obj.reason if resolution_obj.fell_back else ""
    if resolution_obj.fell_back:
        import logging

        logging.getLogger(__name__).warning(
            "导出编码器回落: %s -> %s (%s)", encoder, codec, reason
        )

    # copy 模式不带质量/帧率/缩放参数：FFmpeg 在 -c copy 下不接受它们。
    if codec == COPY:
        return (
            ExportProfile(
                codec=COPY,
                crf=0,
                preset=enc_preset,
                rate_mode="unrestricted",
                video_bitrate="",
                audio_bitrate="copy",
                resolution="",
                fps=0.0,
                vertical_crop=vertical_crop,
            ),
            reason,
        )

    return (
        ExportProfile(
            codec=codec,
            crf=crf_val,
            preset=enc_preset,
            rate_mode=_RATE_MODE_MAP.get(settings.get("param_mode", "CRF 质量"), "crf"),
            video_bitrate=video_bitrate,
            audio_bitrate=audio_br,
            resolution=resolution,
            fps=parse_fps(framerate),
            vertical_crop=vertical_crop,
        ),
        reason,
    )


__all__ = [
    "BUILTIN_PRESET_ORDER",
    "LIBX264",
    "build_export_profile",
    "builtin_presets",
    "get_export_preset",
    "normalize_resolution",
    "parse_fps",
]
