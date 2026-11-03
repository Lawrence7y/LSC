"""编码器能力探测与统一回落（唯一事实源）。

**为什么存在这个模块**（计划 PR-2.1 / BUG-04 / BUG-05 / S-07）：

在它之前，编码器口径散落在至少 6 处，且互相漂移：

- 默认值硬编码 `h264_nvenc`：`lsc/config.py`、`lsc/core/models.py`、
  `shared_ingest.py`、导出预设、`settings.json`。
- 两份内容已漂移的 `codec_map`（`export_handlers.py` 与 `room_handler.py`），
  **都缺** `h264_qsv` / `h264_amf` / `hevc_*` / `h264_videotoolbox`。
  设置页允许选这些值，但到了导出就 `codec_map.get(encoder, 'libx264')`
  静默回落 —— 用户以为在用硬件编码，实际在跑 CPU。
  2026-11-03 实测：`h264_qsv` 在真实 NVIDIA+Intel 机器上 `Error creating a
  MFX session: -9`（没有 Intel GPU），而它仍出现在设置页的可选项里。
- `ClipExporter` 直调路径完全没有可用性检查，喂 `h264_nvenc` 给无 N 卡的
  机器会得到 `Unrecognized option 'rc'`。

**本模块的契约**：

``resolve_encoder(preferred) -> EncoderResolution``
    给定用户"首选"，返回**本机实际可用**的编码器与回落理由。
    所有编码入口（录制 / 预览 / 导出 / ClipExporter）都必须走它。

探测器分两级，代价从低到高：
1. ``ffmpeg -encoders`` 里有没有这个编码器（毫秒级）；
2. 真实试编码一帧 256x256（约 0.1–0.5s，仅硬件编码器需要）。

结果进程级缓存。**缓存失败也要缓存**：否则每路导出都要重试一次注定失败的
硬件初始化（NVENC 失败一次约 1s，12 路就是 12s）。
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from dataclasses import dataclass

from lsc.utils.process_launcher import prepare_launch

_log = logging.getLogger(__name__)

# ── 编码器目录 ────────────────────────────────────────────────────────
#
# ``family``：同族之间可以互相回落（h264_nvenc → hevc_nvenc 是有损的，不做）。
# ``hardware``：需要真实试编码才能确认可用（有 -encoders 条目 ≠ 能用）。
# ``replaces``：libx265 是 hevc 的软件实现，用于 hevc_* 回落。

COPY = "copy"
LIBX264 = "libx264"
LIBX265 = "libx265"

#: 本机可用性已知的编码器清单。键是 FFmpeg 的编码器名。
KNOWN_ENCODERS: dict[str, dict[str, object]] = {
    LIBX264: {"label": "H.264 CPU", "hardware": False, "codec": "h264"},
    LIBX265: {"label": "H.265 CPU", "hardware": False, "codec": "hevc"},
    "h264_nvenc": {"label": "H.264 NVENC", "hardware": True, "codec": "h264"},
    "hevc_nvenc": {"label": "H.265 NVENC", "hardware": True, "codec": "hevc"},
    "h264_qsv": {"label": "H.264 QSV", "hardware": True, "codec": "h264"},
    "hevc_qsv": {"label": "H.265 QSV", "hardware": True, "codec": "hevc"},
    "h264_amf": {"label": "H.264 AMF", "hardware": True, "codec": "h264"},
    "hevc_amf": {"label": "H.265 AMF", "hardware": True, "codec": "hevc"},
    "h264_videotoolbox": {"label": "H.264 VideoToolbox", "hardware": True, "codec": "h264"},
    "hevc_videotoolbox": {"label": "H.265 VideoToolbox", "hardware": True, "codec": "hevc"},
}

#: 用户/旧数据里可能出现的"友好名"，以及前后端历史沿用的中英文标签。
_ALIASES: dict[str, str] = {
    "H.264 NVENC": "h264_nvenc",
    "H.265 NVENC": "hevc_nvenc",
    "H.264 CPU": LIBX264,
    "H.265 CPU": LIBX265,
    "H.264 QSV": "h264_qsv",
    "H.265 QSV": "hevc_qsv",
    "H.264 AMF": "h264_amf",
    "H.265 AMF": "hevc_amf",
    "Copy": COPY,
    "copy": COPY,
    "auto": "auto",
    "Auto": "auto",
    "自动": "auto",
    "": "auto",
}

#: 软件回落地板（按目标编解码器）。
_SOFTWARE_FALLBACK = {"h264": LIBX264, "hevc": LIBX265}

_lock = threading.RLock()
_available_cache: dict[str, bool] = {}
_encoders_listed: set[str] | None = None


@dataclass(frozen=True)
class EncoderResolution:
    """``resolve_encoder`` 的结果。

    ``actual`` 永远是**本机确认可用**的编码器名（或 ``copy``）。
    ``requested`` 是用户要的（归一化后）。两者不同即发生了回落，
    ``reason`` 说明为什么 —— UI 必须把这条理由显示出来，否则又是
    "UI 说 NVIDIA、实际跑 CPU" 的老问题。

    ``auto`` 是"让系统选"，解析出任何结果都**不算回落**：见 ``fell_back``。
    """

    requested: str
    actual: str
    reason: str = ""

    @property
    def fell_back(self) -> bool:
        # auto 的含义就是"由探测结果决定"，落到 libx264 也是正常结果而非回落。
        if self.requested == "auto":
            return False
        return self.actual != self.requested


def _ffmpeg_path() -> str:
    try:
        from lsc.config import load_config

        cfg = load_config()
        path = getattr(cfg, "ffmpeg_path", "") or ""
        if path:
            return path
    except Exception as exc:  # noqa: BLE001 - 配置不可用时退回 PATH
        _log.debug("读取 ffmpeg 配置失败，回退 PATH: %s", exc)
    return shutil.which("ffmpeg") or "ffmpeg"


def _list_encoders(ffmpeg: str) -> set[str]:
    """解析 ``ffmpeg -encoders``，返回编码器名集合。失败返回空集合。"""
    global _encoders_listed
    with _lock:
        if _encoders_listed is not None:
            return _encoders_listed
        names: set[str] = set()
        try:
            env, creation_flags, cwd = prepare_launch(ffmpeg)
            kwargs: dict = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 15,
                "env": env,
            }
            if cwd:
                kwargs["cwd"] = cwd
            if creation_flags:
                kwargs["creationflags"] = creation_flags
            result = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], **kwargs)
            for line in (result.stdout or "").splitlines():
                # 形如 " V....D h264_nvenc   NVIDIA NVENC H.264 encoder (codec h264)"
                parts = line.split()
                if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in "VAS":
                    names.add(parts[1])
        except (OSError, subprocess.SubprocessError) as exc:
            _log.warning("枚举 ffmpeg 编码器失败: %s", exc)
        _encoders_listed = names
        return names


def _probe_hardware_encoder(ffmpeg: str, encoder: str) -> bool:
    """真实试编码一帧。只有这一步能证明硬件编码器**真的**能用。

    实测反例：`h264_qsv` 会出现在 `-encoders` 里（ffmpeg 编译时带了这个
    编码器），但在没有 Intel GPU 的机器上初始化必失败
    （`Error creating a MFX session: -9`）。
    """
    try:
        env, creation_flags, cwd = prepare_launch(ffmpeg)
        kwargs: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 15,
            "env": env,
        }
        if cwd:
            kwargs["cwd"] = cwd
        if creation_flags:
            kwargs["creationflags"] = creation_flags
        result = subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error",
                # 256x256 是 NVENC 的最小合法尺寸：更小会得到
                # "Frame Dimension less than the minimum supported value"，
                # 那是参数错误而不是"编码器不可用"，会误判成不可用。
                "-f", "lavfi", "-i", "testsrc=duration=1:size=256x256:rate=1",
                "-c:v", encoder, "-frames:v", "1", "-f", "null", "-",
            ],
            **kwargs,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("编码器 %s 试编码失败: %s", encoder, exc)
        return False


def is_encoder_available(encoder: str, *, use_cache: bool = True) -> bool:
    """本机能否**真的**用这个编码器。``copy`` 恒为 True。"""
    name = normalize_encoder_name(encoder)
    if name in (COPY, "auto"):
        return True
    if name not in KNOWN_ENCODERS:
        return False

    with _lock:
        if use_cache and name in _available_cache:
            return _available_cache[name]

    ffmpeg = _ffmpeg_path()
    listed = _list_encoders(ffmpeg)
    if listed and name not in listed:
        # ffmpeg 根本没编译进这个编码器 —— 无需试编码。
        available = False
    elif KNOWN_ENCODERS[name]["hardware"]:
        available = _probe_hardware_encoder(ffmpeg, name)
    else:
        available = bool(listed) or True

    with _lock:
        _available_cache[name] = available
    if not available:
        _log.info("编码器不可用: %s（%s）", name, KNOWN_ENCODERS[name]["label"])
    return available


def normalize_encoder_name(encoder: str | None) -> str:
    """把友好名/旧别名归一成 FFmpeg 编码器名。``None``/空串 → ``auto``。"""
    raw = (encoder or "").strip()
    if not raw:
        return "auto"
    if raw in KNOWN_ENCODERS:
        return raw
    if raw in _ALIASES:
        return _ALIASES[raw]
    lowered = raw.lower()
    if lowered in KNOWN_ENCODERS:
        return lowered
    return raw


def _software_fallback_for(encoder: str) -> str:
    meta = KNOWN_ENCODERS.get(encoder)
    codec = str(meta["codec"]) if meta else "h264"
    return _SOFTWARE_FALLBACK.get(codec, LIBX264)


def preferred_hardware_encoder() -> str:
    """``auto`` 时选哪个硬件编码器：按平台惯例排序，取第一个**实测可用**的。"""
    import sys

    if sys.platform == "win32":
        order = ["h264_nvenc", "hevc_nvenc", "h264_amf", "h264_qsv"]
    elif sys.platform == "darwin":
        order = ["h264_videotoolbox", "hevc_videotoolbox"]
    else:
        order = ["h264_nvenc", "h264_qsv", "h264_amf"]
    for name in order:
        if is_encoder_available(name):
            return name
    return LIBX264


def resolve_encoder(preferred: str | None) -> EncoderResolution:
    """把"用户首选"解析成"本机实际可用"，并给出回落理由。

    这是所有编码入口的**唯一**取编码器的途径。
    """
    requested = normalize_encoder_name(preferred)

    if requested in (COPY,):
        return EncoderResolution(requested=requested, actual=COPY)

    if requested == "auto":
        actual = preferred_hardware_encoder()
        reason = "" if actual != LIBX264 else "本机没有可用的硬件编码器，使用 CPU 编码"
        return EncoderResolution(requested="auto", actual=actual, reason=reason)

    if requested not in KNOWN_ENCODERS:
        # 未知名字（旧配置、拼写错误）：回落到 CPU，并说清楚。
        fallback = LIBX264
        return EncoderResolution(
            requested=requested,
            actual=fallback,
            reason=f"未知编码器 {requested!r}，已回退到 {fallback}",
        )

    if is_encoder_available(requested):
        return EncoderResolution(requested=requested, actual=requested)

    fallback = _software_fallback_for(requested)
    label = KNOWN_ENCODERS[requested]["label"]
    return EncoderResolution(
        requested=requested,
        actual=fallback,
        reason=f"{label} 在本机不可用，已回退到 {fallback}",
    )


def describe_capabilities() -> dict[str, object]:
    """给设置页 / 诊断用的能力快照（会触发一次完整探测，调用方自行控制频率）。"""
    encoders = {
        name: {
            "label": meta["label"],
            "hardware": meta["hardware"],
            "available": is_encoder_available(name),
        }
        for name, meta in KNOWN_ENCODERS.items()
    }
    return {
        "encoders": encoders,
        "auto_resolves_to": preferred_hardware_encoder(),
        "software_fallback": LIBX264,
    }


def reset_probe_cache() -> None:
    """清空探测缓存（测试用；也供"重新检测环境"按钮使用）。"""
    global _encoders_listed
    with _lock:
        _available_cache.clear()
        _encoders_listed = None


__all__ = [
    "COPY",
    "KNOWN_ENCODERS",
    "LIBX264",
    "LIBX265",
    "EncoderResolution",
    "describe_capabilities",
    "is_encoder_available",
    "normalize_encoder_name",
    "preferred_hardware_encoder",
    "reset_probe_cache",
    "resolve_encoder",
]
