"""FFmpeg GPU 辅助：CUVID 硬解、scale_cuda 滤镜、导出/预览共用。

本机实测：仅 ``-hwaccel cuda`` 在带 CPU 滤镜时仍可能走 ``h264 (native)`` 软解；
配合 ``-c:v h264_cuvid`` + ``scale_cuda`` 才能真正把解码/缩放留在 GPU。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any

from lsc.utils.process_launcher import run_hidden

_log = logging.getLogger(__name__)

_CUVID_BY_CODEC = {
    "h264": "h264_cuvid",
    "hevc": "hevc_cuvid",
    "h265": "hevc_cuvid",
    "av1": "av1_cuvid",
    "mpeg2video": "mpeg2_cuvid",
    "mpeg1video": "mpeg1_cuvid",
    "vp8": "vp8_cuvid",
    "vp9": "vp9_cuvid",
    "mjpeg": "mjpeg_cuvid",
}

_nvenc_ok: bool | None = None
_scale_cuda_ok: bool | None = None
#: d3d11va 可用性按 ffmpeg 路径缓存（不同构建可能一个带 D3D11 一个不带）。
_d3d11va_ok: dict[str, bool] = {}
#: Full-CUDA 竖屏滤镜（scale_cuda + pad_cuda）可用性按 ffmpeg 路径缓存。
_cuda_vertical_filters_ok: dict[str, bool] = {}
_cuda_vertical_lock = threading.Lock()
_FILTER_NAME_RE = re.compile(r"\b(scale_cuda|pad_cuda)\b")


def nvenc_available() -> bool:
    global _nvenc_ok
    if _nvenc_ok is None:
        try:
            from lsc.core.services.mse_streamer import _check_nvenc

            _nvenc_ok = bool(_check_nvenc())
        except Exception as exc:
            _log.debug("nvenc probe failed: %s", exc)
            _nvenc_ok = False
    return _nvenc_ok


def scale_cuda_available(ffmpeg_path: str = "ffmpeg") -> bool:
    """检测 scale_cuda 滤镜是否可用（缓存进程级结果）。"""
    global _scale_cuda_ok
    if _scale_cuda_ok is not None:
        return _scale_cuda_ok
    try:
        result = run_hidden(
            [ffmpeg_path, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
        _scale_cuda_ok = "scale_cuda" in (result.stdout or "")
    except Exception as exc:
        _log.debug("scale_cuda probe failed: %s", exc)
        _scale_cuda_ok = False
    return _scale_cuda_ok


def d3d11va_available(ffmpeg_path: str = "ffmpeg") -> bool:
    """本机能否真的创建 D3D11 解码设备（缓存进程级结果）。

    事故（2026-12-10 CI，Windows runner）：没有 NVENC 时 `input_hwaccel_args`
    无条件返回 `-hwaccel d3d11va`，而那台机器根本没有可用的 D3D11 设备，
    FFmpeg 直接退：

        No device available for decoder: device type d3d11va needed for codec h264
        Hardware device setup failed for decoder: Unknown error occurred
        Error opening output files: Unknown error occurred

    后果是**切片导出 100% 失败**（返回给用户的是这串英文），而"没有 NVENC"
    在真实用户里非常常见：核显机器、远程桌面会话、虚拟机、驱动异常。
    d3d11va 的收益只是省一点 CPU，拿"导出能不能用"去换它不值。

    探测内容就是建一个 D3D11 设备（`-init_hw_device d3d11va`）后跑一帧，
    这与解码时那次失败同源；失败即视为不可用，退回纯 CPU 解码。
    """
    cached = _d3d11va_ok.get(ffmpeg_path)
    if cached is not None:
        return cached
    try:
        result = run_hidden(
            [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel", "error",
                "-init_hw_device", "d3d11va",
                "-f", "lavfi",
                "-i", "color=black:s=32x32:d=0.04",
                "-frames:v", "1",
                "-f", "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=10,
        )
        ok = result.returncode == 0
        if not ok:
            _log.info(
                "d3d11va 设备不可用，导出/取帧退回 CPU 解码: %s",
                (result.stderr or "").strip()[:200],
            )
        _d3d11va_ok[ffmpeg_path] = ok
        return ok
    except Exception as exc:
        _log.debug("d3d11va probe failed: %s", exc)
        _d3d11va_ok[ffmpeg_path] = False
        return False


def probe_video_stream(
    video_path: str,
    ffprobe_path: str = "ffprobe",
) -> dict[str, Any]:
    """探测视频流 width/height/fps/codec_name。失败返回空 dict。"""
    if not video_path:
        return {}
    try:
        result = run_hidden(
            [
                ffprobe_path,
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,codec_name,pix_fmt",
                "-of", "json",
                video_path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=10,
        )
        if result.returncode != 0:
            return {}
        streams = json.loads(result.stdout or "{}").get("streams") or []
        if not streams:
            return {}
        s = streams[0]
        out: dict[str, Any] = {"codec_name": (s.get("codec_name") or "").lower()}
        if s.get("pix_fmt"):
            out["pix_fmt"] = str(s["pix_fmt"]).lower()
        if s.get("width") and s.get("height"):
            out["width"] = int(s["width"])
            out["height"] = int(s["height"])
        rate = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1"
        if isinstance(rate, str) and "/" in rate:
            num, den = rate.split("/", 1)
            den_f = float(den) if float(den) else 1.0
            out["fps"] = float(num) / den_f
        return out
    except Exception as exc:
        _log.debug("probe_video_stream failed: %s", exc)
        return {}


def cuvid_decoder_name(codec_name: str | None) -> str | None:
    if not codec_name:
        return None
    return _CUVID_BY_CODEC.get(codec_name.lower())


#: CUVID/NVDEC 能吃下的像素格式。**不在这张表里的绝不交给 `-c:v *_cuvid`**：
#: 实测 yuv444p 源上 `h264_cuvid` 直接报
#: `Codec h264_cuvid is not supported with this chroma format` 并以 -22 退出，
#: 而导出链路把这种失败当成"FFmpeg 导出失败"整体返回（不会触发滤镜 CPU 回退，
#: 因为那条回退只挂在 GPU 滤镜分支上）⇒ **所有 4:4:4 源的切片导出全灭**。
#: 保留通用 `-hwaccel cuda` 即可：它遇到不支持的格式会自己回落软解（实测 exit=0）。
_CUVID_PIX_FMTS = frozenset({
    "yuv420p", "nv12", "yuv420p10le", "p010le", "p016le", "yuv420p12le",
})


def cuvid_supports_pix_fmt(pix_fmt: str | None) -> bool:
    """该像素格式能不能交给 CUVID 解码器；未知格式按**不支持**处理（保守）。"""
    if not pix_fmt:
        return False
    return pix_fmt.lower() in _CUVID_PIX_FMTS


def input_hwaccel_args(
    *,
    codec_name: str | None = None,
    prefer_cuvid: bool = True,
    output_format_cuda: bool = True,
    pix_fmt: str | None = None,
    ffmpeg_path: str = "ffmpeg",
) -> list[str]:
    """输入侧硬解参数（插在 ``-i`` 之前）。

    优先 CUVID 解码器；无匹配时回退 ``-hwaccel cuda``。

    ``pix_fmt`` 给了且不是 CUVID 支持的色度格式时**只用通用 ``-hwaccel cuda``**：
    它遇到不支持的格式会自己回落软解，而 ``-c:v *_cuvid`` 会直接报
    `not supported with this chroma format` 并整条命令失败。
    """
    if not nvenc_available():
        import platform
        if platform.system() == "Windows" and d3d11va_available(ffmpeg_path):
            return ["-hwaccel", "d3d11va"]
        # 不可用时**不硬塞** -hwaccel：没有 D3D11 设备的 Windows（核显机、
        # 远程桌面、虚拟机、驱动异常）会因此整条导出失败，代价远高于省下的 CPU。
        return []

    args = ["-hwaccel", "cuda"]
    if output_format_cuda:
        args += ["-hwaccel_output_format", "cuda"]
    if prefer_cuvid and (pix_fmt is None or cuvid_supports_pix_fmt(pix_fmt)):
        cuvid = cuvid_decoder_name(codec_name)
        if cuvid:
            # -c:v 在 -i 之前指定输入解码器
            args += ["-c:v", cuvid]
    return args


# 抖音竖屏：原画等比装入 1080x1920，上下/左右补黑边（不裁剪内容）
VERTICAL_LETTERBOX_VF = (
    "scale=1080:1920:force_original_aspect_ratio=decrease,"
    "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black"
)

# Full-CUDA 零拷贝竖屏链：setsar=1 必须保留，否则 SAR 被继承成非 1:1（DAR 偏离 9:16）。
CUDA_VERTICAL_LETTERBOX_CHAIN = (
    "scale_cuda=1080:1920:force_original_aspect_ratio=decrease,"
    "pad_cuda=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
)


def probe_cuda_vertical_filters(ffmpeg_path: str = "ffmpeg") -> bool:
    """检测 ``scale_cuda`` 与 ``pad_cuda`` 是否可用且 CUDA/NVENC 处于激活状态（按路径缓存）。"""
    key = ffmpeg_path or "ffmpeg"
    with _cuda_vertical_lock:
        if key in _cuda_vertical_filters_ok:
            return _cuda_vertical_filters_ok[key]
    ok = False
    try:
        if nvenc_available():
            result = run_hidden(
                [key, "-hide_banner", "-filters"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=8,
            )
            found = set(_FILTER_NAME_RE.findall(result.stdout or "")) if result.returncode == 0 else set()
            ok = "scale_cuda" in found and "pad_cuda" in found
    except Exception as exc:
        _log.debug("probe_cuda_vertical_filters failed: %s", exc)
        ok = False
    with _cuda_vertical_lock:
        _cuda_vertical_filters_ok[key] = ok
    return ok


def build_cuda_vertical_vf(*, fps: float = 0.0) -> list[str]:
    """Full-CUDA 零拷贝 9:16 letterbox 链（无 hwdownload/hwupload，SAR=1:1）。

    若调用方额外指定了 ``fps``，在 CUDA 链后无法直接挂 CPU ``fps`` 滤镜而不触发下载，
    此处保持纯 GPU 链（帧率由编码端/源帧率保持），由上层决定是否退回普通滤镜链。
    """
    return ["-vf", CUDA_VERTICAL_LETTERBOX_CHAIN]


def build_cuda_vf(
    *,
    vertical_crop: bool = False,
    resolution: str = "",
    fps: float = 0.0,
    force_original_aspect_ratio: str = "",
    full_cuda: bool = False,
) -> list[str]:
    """构建尽量留在 GPU 的 ``-vf`` 链。

    ``full_cuda=True`` 且 ``vertical_crop=True`` 时返回零拷贝
    ``scale_cuda + pad_cuda + setsar=1`` 链（不含 hwdownload）；否则竖屏补边在
    硬解 → hwdownload → scale/pad/fps → hwupload_cuda → NVENC 之间转换。
    """
    if full_cuda and vertical_crop and not (fps and fps > 0):
        return build_cuda_vertical_vf()

    filters: list[str] = []
    need_download = False

    if vertical_crop:
        need_download = True
        if fps and fps > 0:
            filters.append(f"fps={fps:g}")
        filters.append(VERTICAL_LETTERBOX_VF)
        filters.append("hwupload_cuda")
    else:
        if fps and fps > 0:
            need_download = True
            filters.append(f"fps={fps:g}")
            filters.append("hwupload_cuda")
        if resolution:
            w, h = resolution.replace("x", ":").split(":", 1)
            scale = f"scale_cuda={w}:{h}"
            if force_original_aspect_ratio:
                scale += f":force_original_aspect_ratio={force_original_aspect_ratio}"
            filters.append(scale)
        elif need_download and not filters:
            pass

    if not filters:
        return []

    if need_download:
        filters = ["hwdownload", "format=nv12", *filters]
    return ["-vf", ",".join(filters)]


def build_cpu_vf(
    *,
    vertical_crop: bool = False,
    resolution: str = "",
    fps: float = 0.0,
    force_original_aspect_ratio: str = "",
) -> list[str]:
    """CPU 滤镜回退（与 ExportProfile.ffmpeg_filter_args 行为对齐）。"""
    parts: list[str] = []
    if resolution and not vertical_crop:
        w, h = resolution.replace(":", "x").split("x", 1)
        scale = f"scale={w}:{h}"
        if force_original_aspect_ratio:
            scale += f":force_original_aspect_ratio={force_original_aspect_ratio}"
        parts.append(scale)
    if fps and fps > 0:
        parts.append(f"fps={fps:g}")
    if vertical_crop:
        parts.append(VERTICAL_LETTERBOX_VF)
    if not parts:
        return []
    return ["-vf", ",".join(parts)]


def prefer_gpu_filters(ffmpeg_path: str = "ffmpeg") -> bool:
    return nvenc_available() and scale_cuda_available(ffmpeg_path)
