"""导出预设与编码参数构建（S-06 / S-07 的唯一事实源）。

为什么单独成模块
----------------
预设表、自定义预设覆盖、``settings → ExportProfile`` 的映射此前内联在
``python-backend/handlers/export_handlers.py`` 的 ``register_export_handlers``
闭包里。那是桥接层：它应当只做「收请求 → 交给业务 → 入队」，不应持有导出
参数口径。搬到这里以后，任何导出入口（WS 队列、将来的 headless/CLI 路径）
都用同一份构建逻辑，也不会出现"第二份 codec 映射"。

编码器解析**不在这里重做**：``codec`` 字段只承载用户/预设的**意图**
（``copy`` / ``auto`` / 具体编码器 id / UI 展示名），真正的落地一律交给
:func:`lsc.utils.encoder_caps.resolve_encoder` —— 那是全仓唯一的探测与回落点。

不探测、不读盘
--------------
本模块只做纯数据变换：不读 ``settings.json``、不探测本机编码器、不改写传入的
``settings``。用户已保存的编码器偏好原样透传（运行时回落只发生在
``resolve_encoder`` 的返回值里，绝不回写配置）。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from lsc.config import ExportProfile
from lsc.utils.encoder_caps import resolve_encoder

_log = logging.getLogger(__name__)

#: 自定义预设未给出的字段回落到这些值（历史行为，勿改）。
_CUSTOM_PRESET_DEFAULTS: dict[str, Any] = {
    'codec': 'h264_nvenc',
    'crf': 23,
    'resolution': '',
    'framerate': '原画',
    'audio_bitrate': '128k',
    'vertical_crop': False,
}

#: 内置预设表。``codec`` 是**意图**而非最终 id（见模块 docstring）。
#: ``resolution_mode``/``codec_preference`` 是后端执行语义，前端不展示。
BUILTIN_EXPORT_PRESETS: dict[str, dict[str, Any]] = {
    'douyin_vertical': {
        # codec=auto：由 lsc.utils.encoder_caps.resolve_encoder 按本机能力落地
        # （显式写 h264_nvenc 会让无 N 卡机器在构造点之外多一份回落口径）。
        'codec': 'auto', 'crf': 23, 'resolution': '1080:1920',
        'framerate': '30', 'audio_bitrate': '128k', 'vertical_crop': True,
    },
    'bilibili_horizontal': {
        'codec': 'auto', 'crf': 23, 'resolution': '1920:1080',
        'framerate': '30', 'audio_bitrate': '128k', 'vertical_crop': False,
        # EXP-01：resolution 作为上界（只缩不放）。仅本预设启用；抖音竖屏的
        # 1080x1920 是既定产品输出尺寸，保持 exact 语义。
        'resolution_mode': 'max',
    },
    'original': {
        'codec': 'copy', 'crf': 0, 'resolution': '',
        'framerate': '原画', 'audio_bitrate': '128k', 'vertical_crop': False,
    },
    'high_quality': {
        # 帧率保持源：旧值 60 会把 30fps 源重复帧到 60（实测 nb_frames 60→120）。
        'codec': 'auto', 'crf': 18, 'resolution': '',
        'framerate': '原画', 'audio_bitrate': '256k', 'vertical_crop': False,
    },
    'small_file': {
        # auto + hevc 偏好：硬件 HEVC 可用则用；全不可用回落 libx264
        # （不是 libx265 —— 软编 HEVC 慢且兼容性差，EXP-01 明确要求 H.264 兜底）。
        'codec': 'auto', 'crf': 28, 'resolution': '1280:720',
        'framerate': '24', 'audio_bitrate': '96k', 'vertical_crop': False,
        'codec_preference': 'hevc',
    },
}

#: ``settings.param_mode`` → ``ExportProfile.rate_mode``。
_RATE_MODE_MAP: dict[str, str] = {
    'CRF 质量': 'crf',
    '码率限制': 'bitrate',
    '自定义码率': 'bitrate',
    '不限制': 'unrestricted',
}


def parse_fps(framerate: Any) -> float:
    """把帧率设置解析成 ``ExportProfile.fps``；``原画``/空/非法一律 0.0。"""
    if not framerate or framerate == '原画':
        return 0.0
    try:
        return float(framerate)
    except (TypeError, ValueError):
        return 0.0


def get_export_preset(
    preset_id: str,
    load_settings: Callable[[], dict[str, Any]],
) -> dict[str, Any] | None:
    """按 id 取导出预设：用户自定义优先，未命中回退内置表。

    Args:
        preset_id: 预设 id（前端只发这个字段）。
        load_settings: 设置读取函数（由 handler 注入，本模块自身不读盘）。

    Returns:
        预设字典；未知 id 返回 ``None``。``load_settings`` 抛异常时**回退内置表**
        （读取失败不得让导出整体失败，也不记成"预设不存在"）。
    """
    try:
        custom_presets = load_settings().get('appSettings', {}).get('custom_export_presets', [])
        if isinstance(custom_presets, list):
            for cp in custom_presets:
                if isinstance(cp, dict) and cp.get('id') == preset_id:
                    return {
                        'codec': cp.get('codec', _CUSTOM_PRESET_DEFAULTS['codec']),
                        'crf': cp.get('crf', _CUSTOM_PRESET_DEFAULTS['crf']),
                        'resolution': cp.get('resolution', _CUSTOM_PRESET_DEFAULTS['resolution']),
                        'framerate': cp.get('framerate', _CUSTOM_PRESET_DEFAULTS['framerate']),
                        'audio_bitrate': cp.get(
                            'audio_bitrate', _CUSTOM_PRESET_DEFAULTS['audio_bitrate'],
                        ),
                        'vertical_crop': bool(
                            cp.get('vertical_crop', _CUSTOM_PRESET_DEFAULTS['vertical_crop']),
                        ),
                    }
    except Exception as exc:
        _log.warning("读取自定义导出预设失败，回退内置预设: %s", exc)

    return BUILTIN_EXPORT_PRESETS.get(preset_id)


def build_export_profile(
    settings: dict[str, Any],
    preset_id: str = '',
    *,
    load_settings: Callable[[], dict[str, Any]],
) -> ExportProfile:
    """构建导出 ``ExportProfile`` —— 全系统唯一的导出参数构建入口。

    覆盖优先级：**预设显式字段 > settings 全局值 > 本函数默认值**。
    无 ``preset_id`` 时完全沿 settings 轨迹（历史行为，勿改默认值）。

    编码器只解析、不改写：``settings['encoder']`` 是用户意图，实际落地由
    :func:`resolve_encoder` 决定，原因写进 ``codec_reason``。
    """
    encoder = settings.get('encoder', 'h264_nvenc')
    try:
        crf_val = int(settings.get('crf', 23))
    except (TypeError, ValueError):
        _log.warning("settings.crf 非法（%r），回退默认 23", settings.get('crf'))
        crf_val = 23
    resolution = settings.get('resolution', '')
    framerate = settings.get('framerate', '原画')
    audio_br = settings.get('audio_bitrate', '128k')
    vertical_crop = False
    resolution_mode = 'exact'
    codec_preference = None

    if preset_id:
        preset = get_export_preset(preset_id, load_settings)
        if preset:
            encoder = preset.get('codec', encoder)
            crf_val = preset.get('crf', crf_val)
            resolution = preset.get('resolution', resolution)
            framerate = preset.get('framerate', framerate)
            audio_br = preset.get('audio_bitrate', audio_br)
            vertical_crop = preset.get('vertical_crop', vertical_crop)
            resolution_mode = preset.get('resolution_mode', 'exact')
            codec_preference = preset.get('codec_preference') or None

    bitrate = str(settings.get('bitrate', 8000))
    video_bitrate = f"{bitrate}k" if not bitrate.endswith(('k', 'M')) else bitrate
    if not isinstance(resolution, str) or resolution in ('', '原画', '原始', 'auto'):
        resolution = ''
    else:
        resolution = resolution.replace(':', 'x')
    enc_preset = settings.get('preset', 'medium')

    # 编码器解析收敛到 lsc.utils.encoder_caps（BUG-04/05）：标签→id、本机可用性、
    # 回落原因都在那一处；settings 里存的是用户意图，**不改写用户数据**，只在运行时回落。
    # codec_preference 只对预设声明的 auto 生效（如 small_file 的 hevc 优先）。
    codec, codec_reason = resolve_encoder(encoder, codec_preference)
    if codec_reason:
        _log.warning("导出编码器解析: %s (encoder=%r)", codec_reason, encoder)

    return ExportProfile(
        codec=codec,
        crf=crf_val, preset=enc_preset,
        rate_mode=_RATE_MODE_MAP.get(settings.get('param_mode', 'CRF 质量'), 'crf'),
        video_bitrate=video_bitrate, audio_bitrate=audio_br,
        resolution=resolution, fps=parse_fps(framerate),
        vertical_crop=vertical_crop,
        resolution_mode=resolution_mode,
        codec_reason=codec_reason,
    )
