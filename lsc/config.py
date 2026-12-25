"""LSC 配置模块。"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from dataclasses import dataclass, field
from typing import Any, get_args, get_origin

_log = logging.getLogger(__name__)


@dataclass
class ExportProfile:
    """导出配置。

    编码器选择：
      - "auto"（默认）/ 空: 由 lsc.utils.encoder_caps 按本机能力选出可用编码器
      - "libx264" / "libx265": 软件编码（CPU，兼容性最好）
      - "h264_nvenc" / "hevc_nvenc": NVIDIA 硬件编码
      - "h264_qsv" / "hevc_qsv": Intel QuickSync 硬件编码
      - "h264_amf" / "hevc_amf": AMD AMF 硬件编码
      - "copy": 直接流拷贝（不重编码，最快但切口不精确）

    显式 id 视为用户意图，**本类不做可用性改写**；回落与提示发生在构造点
    （那里能拿到 reason 并透给 UI），解析结果记在 `codec_reason`。

    质量模式：
      - rate_mode="crf": 使用 crf 值（18-28，越小质量越高）
      - rate_mode="bitrate": 使用 video_bitrate 限制码率
      - rate_mode="unrestricted": 不限制质量
    """
    crf: int = 23
    codec: str = "auto"
    preset: str = "medium"
    audio_bitrate: str = "128k"
    vertical_crop: bool = False
    # 码率控制
    rate_mode: str = "crf"  # "crf" | "bitrate" | "unrestricted"
    video_bitrate: str = "8000k"  # 仅 rate_mode="bitrate" 时生效
    # 分辨率缩放（空字符串=不缩放）
    resolution: str = ""  # e.g. "1920x1080", "1080x1920", ""
    # 分辨率语义（纯字段，不探测）：
    #   "exact" = 严格输出 resolution 指定尺寸（默认；抖音竖屏等既定输出尺寸）；
    #   "max"   = resolution 视为**上界**：源两维都不大于目标时绝不放大。
    #             "不放大"由 exporter/clip.py 的 _optimize_profile_filters 在探测到源
    #             尺寸后移除 scale 实现 —— 探测只发生在使用点，构造期严禁探测（见 __post_init__）。
    resolution_mode: str = "exact"
    # 帧率（0=保持源帧率）
    fps: float = 0.0
    generate_thumbnail: bool = False
    #: 编码器回落原因（人话）。空串表示"选的就是实际用的那个"；由构造点写入。
    codec_reason: str = ""

    def __post_init__(self) -> None:
        """验证参数范围。"""
        # ⚠️ 本类**刻意不做编码器探测**：LscConfig 的字段里就有一个 ExportProfile
        # （本文件 export: ExportProfile = field(default_factory=ExportProfile)），
        # 而探测要读 LscConfig 拿 ffmpeg 路径 ⇒ 在 load_config() 的**不可重入锁**里自锁。
        # 2026-10-19 实测过一次：构造期探测让整条导出链永久挂起（pytest-timeout 抓到
        # load_config → ExportProfile.__post_init__ → encoder_caps → load_config 的环）。
        # "auto" 的落地放在**使用点** resolved_codec()。
        # CRF 范围验证 (0-51)
        if not 0 <= self.crf <= 51:
            _log.debug("CRF %d out of range [0,51], clamping", self.crf)
        self.crf = max(0, min(51, self.crf))

        # 帧率验证 (非负)
        if self.fps < 0:
            _log.debug("FPS %.1f negative, resetting to 0", self.fps)
            self.fps = 0.0

        # 分辨率格式验证（兼容 "1920x1080" 和 "1920:1080" 两种分隔符）
        if self.resolution:
            normalized = self.resolution.replace(":", "x")
            parts = normalized.split("x", 1)
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                _log.warning("Invalid resolution format: %s, clearing", self.resolution)
                self.resolution = ""
            else:
                w, h = int(parts[0]), int(parts[1])
                if w <= 0 or h <= 0 or w > 7680 or h > 4320:
                    _log.warning("Resolution out of range: %s, clearing", self.resolution)
                    self.resolution = ""
                else:
                    self.resolution = normalized
        # 分辨率语义验证（只做字段合法性；不探测编码器/源视频）
        if self.resolution_mode not in ("exact", "max"):
            _log.warning(
                "Invalid resolution_mode %r, resetting to 'exact'", self.resolution_mode,
            )
            self.resolution_mode = "exact"
        _log.debug("ExportProfile created: codec=%s crf=%d rate_mode=%s", self.codec, self.crf, self.rate_mode)

    # ── 硬件编码预设 ──
    # 常用硬件编码器快速选择
    HARDWARE_ENCODERS = {
        "nvenc": "h264_nvenc",
        "qsv": "h264_qsv",
        "amf": "h264_amf",
    }

    def resolved_codec(self) -> str:
        """实际会写进 FFmpeg 命令的编码器 id。

        * 显式 id 原样返回 —— 显式选择是**用户意图**，DTO 不做可用性改写；
          回落与提示发生在构造点/调用点（那里能拿到 reason 并透给 UI）。
        * `"auto"` / 空 → 交给 lsc.utils.encoder_caps 按本机能力选（进程级缓存）。

        ⚠️ 只在**使用点**调用：它会（经 encoder_caps）读 LscConfig 取 ffmpeg 路径，
        而 LscConfig 内部又持有 ExportProfile，构造期调用会自锁（见 __post_init__）。
        """
        codec = (self.codec or "").strip()
        if codec and codec.lower() != "auto":
            return codec
        from lsc.utils.encoder_caps import resolve_encoder

        return resolve_encoder("auto")[0]

    @property
    def is_hardware(self) -> bool:
        """是否使用硬件编码器。"""
        return self.resolved_codec() in (
            "h264_nvenc", "hevc_nvenc",
            "h264_qsv", "hevc_qsv",
            "h264_amf", "hevc_amf",
        )

    @property
    def is_copy(self) -> bool:
        """是否为流拷贝模式。"""
        return self.codec == "copy"

    def ffmpeg_video_args(self) -> list[str]:
        """构建 FFmpeg 视频编码参数列表。

        返回 ``-c:v`` 及其后续参数，调用方负责处理流拷贝和视频滤镜的
        互斥关系。
        """
        if self.is_copy:
            _log.debug("ffmpeg_video_args: copy mode")
            return ["-c:v", "copy"]

        args = ["-c:v", self.resolved_codec()]

        # 码率控制
        if self.rate_mode == "crf":
            # NVENC 使用 -cq 而非 -crf，且必须配合 -rc vbr 才生效
            codec = args[1]
            quality = str(self.crf)
            if codec.endswith("_nvenc"):
                args += ["-rc", "vbr", "-cq", quality]
            elif codec.endswith("_qsv"):
                args += ["-global_quality", quality]
            elif codec.endswith("_amf"):
                args += ["-rc", "cqp", "-qp_i", quality, "-qp_p", quality]
            elif codec.endswith("_videotoolbox"):
                args += ["-q:v", str(max(1, round(100 * (51 - self.crf) / 51)))]
            else:
                args += ["-crf", quality]
        elif self.rate_mode == "bitrate":
            args += ["-b:v", self.video_bitrate]
        else:
            _log.debug("ffmpeg_video_args: unrestricted quality mode")

        # preset（硬件编码器使用不同的 preset 名称）
        if self.preset and not args[1].endswith("_videotoolbox"):
            preset = self._hardware_preset() if self.is_hardware else self.preset
            args += ["-preset", preset]

        _log.debug("ffmpeg_video_args: %s", args)
        return args

    def _hardware_preset(self) -> str:
        """将 libx264 preset 映射到硬件编码器的 preset。"""
        codec = self.resolved_codec()
        # NVENC presets: fast, medium, slow, p1-p7
        if codec.endswith("_nvenc"):
            mapping = {
                "ultrafast": "p1", "superfast": "p2", "veryfast": "p3",
                "faster": "p4", "fast": "p4", "medium": "p4", "slow": "p5",
            }
            result = mapping.get(self.preset, "p4")
            _log.debug("NVENC preset mapping: %s -> %s", self.preset, result)
            return result
        # QSV presets: veryfast, faster, fast, medium, slow, slower, veryslow
        if codec.endswith("_qsv"):
            valid = ("veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow")
            result = self.preset if self.preset in valid else "medium"
            if result != self.preset:
                _log.debug("QSV preset %r unknown, fallback to medium", self.preset)
            return result
        # AMF presets: speed, balanced, quality
        if codec.endswith("_amf"):
            mapping = {"ultrafast": "speed", "fast": "speed",
                       "medium": "balanced", "slow": "quality", "slower": "quality"}
            result = mapping.get(self.preset, "balanced")
            _log.debug("AMF preset mapping: %s -> %s", self.preset, result)
            return result
        _log.debug("Unknown hardware codec %s, using preset as-is", codec)
        return self.preset

    def ffmpeg_audio_args(self) -> list[str]:
        """构建 FFmpeg 音频编码参数列表。"""
        if self.is_copy:
            _log.debug("ffmpeg_audio_args: copy mode")
            return ["-c:a", "copy"]
        _log.debug("ffmpeg_audio_args: aac %s", self.audio_bitrate)
        return ["-c:a", "aac", "-b:a", self.audio_bitrate]

    def ffmpeg_filter_args(self, force_reencode: bool = False) -> list[str]:
        """构建视频滤镜参数（分辨率缩放、帧率、竖屏补边）。

        返回空列表表示无需滤镜。当 codec=copy 但 force_reencode=True 时
        调用方应切换到软件编码。

        ``vertical_crop=True``（抖音竖屏）保留完整原画面，等比缩放入
        1080x1920 画布后上下（或左右）补黑边，不再中心裁剪。
        """
        filters: list[str] = []
        # 竖屏补边已固定输出 1080x1920，勿再叠加 resolution scale
        if self.resolution and not self.vertical_crop:
            w, h = self.resolution.split("x", 1)
            if self.resolution_mode == "max":
                filters.extend([
                    f"scale='min(iw,{w})':'min(ih,{h})':force_original_aspect_ratio=decrease:force_divisible_by=2",
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black",
                    "setsar=1",
                ])
            else:
                filters.append(f"scale={w}:{h}")
        if self.fps > 0:
            filters.append(f"fps={self.fps}")
        if self.vertical_crop:
            # 等比放入竖屏画布 + 上下/左右黑边（非裁剪）
            filters.append(
                "scale=1080:1920:force_original_aspect_ratio=decrease,"
                "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black"
            )
        if not filters:
            _log.debug("ffmpeg_filter_args: no filters")
            return []
        _log.debug("ffmpeg_filter_args: %s", filters)
        return ["-vf", ",".join(filters)]


@dataclass
class Profile:
    """编码配置 profile。"""
    export: ExportProfile = field(default_factory=ExportProfile)


@dataclass
class LscConfig:
    """LSC 全局配置。"""
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    output_path: str = ""
    output_dir: str = ""
    shared_ingest_enabled: bool = True
    # 录制镜像（<录制路径去扩展名>.dvr.mp4）：录制中前端本地回看的数据源。
    # 缺省开；关闭后录制只产出主输出，回看退化为直接播主录制文件。
    dvr_mirror_enabled: bool = True
    shared_ingest_preview_queue_bytes: int = 8 * 1024 * 1024
    shared_ingest_preview_drop_policy: str = "drop_oldest"
    shared_ingest_preview_crf: int = 23
    shared_ingest_preview_preset: str = "veryfast"
    # 预览视频直通：源已确认 H.264 且本次预览不缩放时用 -c:v copy 免转码（BUG-07）。
    # 默认开；某平台怪流出不了首帧时置 false 即回退到原转码路径。
    shared_ingest_preview_copy: bool = True
    # 预览 H.264 直通升级：即使请求「高清」等标准画质预设，只要源确认是 H.264
    # 且未被多路压力降分辨率，也允许 -c:v copy 免转码。受 shared_ingest_preview_copy
    # 总开关约束。
    shared_ingest_preview_prefer_copy: bool = True
    # 录制 TS 队列缓冲：2 MiB 在 8 Mbps 下仅约 2s，磁盘短暂抖动就会丢包。
    shared_ingest_recording_queue_bytes: int = 4 * 1024 * 1024
    # V2 管线为双闸启用：platform_pipeline_v2_enabled 与 allowlist 必须
    # 同时满足（见 is_platform_pipeline_v2_enabled）。默认双关，生产走
    # legacy parse_stream；开启灰度时同时配置 allowlist。
    platform_pipeline_v2_enabled: bool = False
    platform_pipeline_v2_allowlist: list[str] = field(default_factory=list)
    # Optional rollout dimensions. Empty means unrestricted for that
    # dimension; once configured, a caller must provide a matching context.
    platform_pipeline_v2_room_allowlist: list[str] = field(default_factory=list)
    platform_pipeline_v2_user_allowlist: list[str] = field(default_factory=list)
    platform_pipeline_v2_account_allowlist: list[str] = field(default_factory=list)
    platform_pipeline_v2_app_version_allowlist: list[str] = field(default_factory=list)
    segmented_recording_enabled: bool = True
    # 子能力开关默认开启，但仍受上面的全局开关与平台 allowlist 约束。
    unified_resolver_v2: bool = True
    media_probe_v2: bool = True
    stream_lease_v2: bool = True
    ingest_supervisor_v2: bool = True
    segmented_recording_v2: bool = True
    runtime_events_v2: bool = True
    # 资源限制（可通过 settings.json 覆盖）
    max_rooms: int = 12
    max_concurrent_previews: int = 4
    profile: Profile = field(default_factory=Profile)

    def __post_init__(self) -> None:
        if not self.ffmpeg_path:
            self.ffmpeg_path = _find_executable("ffmpeg")
        if not self.ffprobe_path:
            self.ffprobe_path = _find_executable("ffprobe")
        if not self.output_path:
            self.output_path = os.path.join(os.path.expanduser("~"), "LSC", "output")
        if not self.output_dir:
            self.output_dir = self.output_path
        _log.debug("LscConfig initialized: ffmpeg=%s ffprobe=%s output=%s",
                   self.ffmpeg_path or "(not found)", self.ffprobe_path or "(not found)", self.output_dir)


def _find_executable(name: str) -> str:
    """查找可执行文件。

    查找优先级:
      1. LSC_BUNDLED_FFMPEG_DIR 环境变量(Electron 打包模式注入)
      2. 系统 PATH(shutil.which)
    未找到时返回空字符串，与 LscConfig 缺省契约一致。
    """
    # 1. 打包内 FFmpeg 目录(Electron 通过环境变量注入)
    bundled_dir = os.environ.get("LSC_BUNDLED_FFMPEG_DIR", "")
    if bundled_dir:
        candidate = os.path.join(bundled_dir, f"{name}.exe" if os.name == "nt" else name)
        if os.path.isfile(candidate):
            _log.info("Found %s in bundled dir: %s", name, candidate)
            return candidate
        _log.debug("Bundled dir set but %s not found in %s", name, bundled_dir)
    # 2. PATH 查找
    path = shutil.which(name)
    if path:
        _log.info("Found %s in PATH: %s", name, path)
    else:
        _log.warning("%s not found in PATH or bundled dir", name)
    return path or ""


_config_instance: LscConfig | None = None
_config_lock = threading.Lock()  # #109


def _load_config_overrides() -> dict:
    path = os.environ.get("LSC_CONFIG_PATH", "")
    if not path:
        # 自动发现：项目根目录下的 lsc_config.json
        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        auto_path = os.path.join(_root, "lsc_config.json")
        if os.path.isfile(auto_path):
            path = auto_path
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        _log.warning("Failed to load config file %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        _log.warning("Config file %s did not contain an object", path)
        return {}
    allowed = {
        "ffmpeg_path",
        "ffprobe_path",
        "output_path",
        "output_dir",
        "shared_ingest_enabled",
        "dvr_mirror_enabled",
        "shared_ingest_preview_queue_bytes",
        "shared_ingest_preview_drop_policy",
        "shared_ingest_preview_crf",
        "shared_ingest_preview_preset",
        "shared_ingest_preview_copy",
        "shared_ingest_preview_prefer_copy",
        "shared_ingest_recording_queue_bytes",
        "platform_pipeline_v2_enabled",
        "platform_pipeline_v2_allowlist",
        "platform_pipeline_v2_room_allowlist",
        "platform_pipeline_v2_user_allowlist",
        "platform_pipeline_v2_account_allowlist",
        "platform_pipeline_v2_app_version_allowlist",
        "segmented_recording_enabled",
        "unified_resolver_v2",
        "media_probe_v2",
        "stream_lease_v2",
        "ingest_supervisor_v2",
        "segmented_recording_v2",
        "runtime_events_v2",
        "max_rooms",
        "max_concurrent_previews",
    }
    return {key: data[key] for key in allowed if key in data}


_V2_PLATFORM_HARD_BLOCKLIST: frozenset[str] = frozenset()


def is_platform_v2_hard_blocked(platform: str) -> bool:
    """Return True when a platform must not enter the V2 media pipeline.

    This is stronger than the allowlist: operators cannot re-enable a blocked
    platform by editing ``platform_pipeline_v2_allowlist`` or turning on
    ``shared_ingest_enabled``.
    """
    key = str(platform or "").strip().lower()
    if not key:
        return False
    if key in _V2_PLATFORM_HARD_BLOCKLIST:
        return True
    try:
        from lsc.platforms.capabilities import all_platform_capabilities
        from lsc.platforms.registry import get_display_name

        return any(
            platform_id in _V2_PLATFORM_HARD_BLOCKLIST
            and get_display_name(platform_id).strip().lower() == key
            for platform_id in all_platform_capabilities()
        )
    except Exception:
        return False


def is_platform_pipeline_v2_enabled(
    platform: str,
    config: LscConfig | None = None,
    *,
    room_id: str | None = None,
    user_id: str | None = None,
    account_ref: str | None = None,
    app_version: str | None = None,
) -> bool:
    """Return whether a platform is allowed to use the V2 media pipeline.

    The global switch is intentionally required even when the allowlist
    contains a platform.  This gives operators one safe kill switch while
    preserving per-platform rollback.
    """
    cfg = config or load_config()
    if is_platform_v2_hard_blocked(platform):
        return False
    if not bool(getattr(cfg, "platform_pipeline_v2_enabled", False)):
        return False
    normalized = str(platform or "").strip().lower()
    if not normalized:
        return False
    allowlist = {
        str(item or "").strip().lower()
        for item in getattr(cfg, "platform_pipeline_v2_allowlist", [])
        if str(item or "").strip()
    }
    if normalized in allowlist:
        platform_allowed = True
    else:
        # Callers may only have the user-facing display name (e.g. "B站").
        # Resolve it back to the canonical adapter id without importing the
        # registry at module import time, avoiding a config/registry cycle.
        try:
            from lsc.platforms.capabilities import all_platform_capabilities
            from lsc.platforms.registry import get_display_name

            platform_allowed = any(
                get_display_name(platform_id).strip().lower() == normalized
                and platform_id in allowlist
                for platform_id in all_platform_capabilities()
            )
        except Exception:
            platform_allowed = False
    if not platform_allowed:
        return False

    def matches(attribute: str, value: str | None) -> bool:
        configured = {
            str(item or "").strip().lower()
            for item in getattr(cfg, attribute, [])
            if str(item or "").strip()
        }
        if not configured:
            return True
        return bool(value) and str(value).strip().lower() in configured

    return (
        matches("platform_pipeline_v2_room_allowlist", room_id)
        and matches("platform_pipeline_v2_user_allowlist", user_id)
        and matches("platform_pipeline_v2_account_allowlist", account_ref)
        and matches("platform_pipeline_v2_app_version_allowlist", app_version)
    )


def is_platform_pipeline_component_enabled(
    component: str,
    platform: str,
    config: LscConfig | None = None,
    *,
    room_id: str | None = None,
    user_id: str | None = None,
    account_ref: str | None = None,
    app_version: str | None = None,
) -> bool:
    """Gate a V2 sub-capability while retaining the global kill switch."""
    cfg = config or load_config()
    if not is_platform_pipeline_v2_enabled(
        platform,
        cfg,
        room_id=room_id,
        user_id=user_id,
        account_ref=account_ref,
        app_version=app_version,
    ):
        return False
    normalized = str(component or "").strip().lower()
    attribute = normalized if normalized.endswith("_v2") else f"{normalized}_v2"
    if not bool(getattr(cfg, attribute, True)):
        return False
    # Segmented recording has a legacy top-level switch as well as the V2
    # component switch.  Both must be enabled before any recorder can create
    # segment files, which keeps the feature opt-in and easy to roll back.
    if attribute == "segmented_recording_v2":
        return bool(getattr(cfg, "segmented_recording_enabled", False))
    return True


def preferred_hw_video_codec() -> str:
    """返回当前机器优先的视频编码器：NVENC > libx264。

    用于「必须重编码」的回退路径（共享进样 copy+滤镜、导出 copy 精确裁切等），
    避免默认落到 CPU 软编。

    契约刻意保持"**只可能返回 h264_nvenc 或 libx264**"：调用方
    （`recorder/capture.py`、`exporter/clip.py`）按 `.endswith("_nvenc")` 二选一地
    拼 NVENC/QSV 专属参数，返回第三种编码器会让它们拼出非法命令。
    可用性判定收敛到 :func:`lsc.utils.encoder_caps.resolve_encoder`（BUG-04/05 去重）。
    """
    try:
        from lsc.utils.encoder_caps import resolve_encoder

        return resolve_encoder("h264_nvenc")[0]
    except Exception as exc:
        _log.debug("preferred_hw_video_codec: 编码器探测失败，回落 libx264: %s", exc)
    return "libx264"


def export_decode_hwaccel_args(codec: str | None = None) -> list[str]:
    """导出时的解码硬解参数（降低 CPU）。

    NVENC 只加速**编码**；抖音竖屏等路径仍有 crop/scale/fps，解码默认走 CPU
    时整机 CPU 仍会冲高。有 NVENC 时优先 ``cuda`` 硬解，否则 Windows 用 ``d3d11va``。
    流拷贝模式不需要硬解。
    """
    if codec == "copy":
        return []
    try:
        from lsc.core.services.mse_streamer import _check_nvenc

        if _check_nvenc():
            return ["-hwaccel", "cuda"]
    except Exception as exc:
        _log.debug("export_decode_hwaccel cuda probe failed: %s", exc)
    import platform

    if platform.system() == "Windows":
        # 与 gpu_ffmpeg.input_hwaccel_args 同一口径：设备真的存在才发。
        # 无 D3D11 设备的 Windows（核显机/远程桌面/虚拟机/驱动异常）拿到
        # `-hwaccel d3d11va` 会直接解码失败，而这里只是"省点 CPU"的优化项。
        from lsc.utils.gpu_ffmpeg import d3d11va_available

        if d3d11va_available():
            return ["-hwaccel", "d3d11va"]
    return []


def _load_config_unlocked(force_reload: bool = False) -> LscConfig:
    global _config_instance
    if force_reload or _config_instance is None:
        from typing import get_type_hints
        overrides = _load_config_overrides()
        validated: dict[str, Any] = {}
        field_map = get_type_hints(LscConfig)
        for key, val in overrides.items():
            expected = field_map.get(key)
            if expected is None:
                continue
            if expected is int and isinstance(val, str):
                if val.isdigit():
                    validated[key] = int(val)
                else:
                    _log.warning("config type mismatch: %s=%r expected %s, skipped", key, val, expected.__name__)
                continue
            origin = get_origin(expected)
            if origin is list:
                item_type = get_args(expected)[0] if get_args(expected) else object
                if not isinstance(val, list) or not all(
                    isinstance(item, item_type) for item in val
                ):
                    _log.warning(
                        "config type mismatch: %s=%r expected list[%s], skipped",
                        key,
                        val,
                        getattr(item_type, "__name__", item_type),
                    )
                    continue
            elif not isinstance(val, expected):
                _log.warning("config type mismatch: %s=%r expected %s, skipped", key, val, expected.__name__)
                continue
            validated[key] = val
        _config_instance = LscConfig(**validated)
        _log.info("LSC config loaded (singleton created)")
    return _config_instance


def load_config(force_reload: bool = False) -> LscConfig:
    """加载 LSC 配置。

    返回单例实例，避免多房间场景下反复创建 LscConfig。
    """
    with _config_lock:
        return _load_config_unlocked(force_reload)


def reload_config() -> LscConfig:
    """重新加载 LSC 配置。

    当 FFmpeg 路径或其他关键配置变化时调用，强制重新创建单例。
    """
    with _config_lock:
        result = _load_config_unlocked(force_reload=True)
        _log.info("LSC config reloaded")
        return result


def reset_config() -> None:
    """重置配置单例。

    下次调用 load_config() 时会重新创建实例。
    """
    global _config_instance
    with _config_lock:
        _config_instance = None
        _log.debug("LSC config singleton reset")


__all__ = ["LscConfig", "load_config", "reload_config", "reset_config", "Profile", "ExportProfile"]
