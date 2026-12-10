"""编码器能力探测与全仓唯一的 codec 映射表（BUG-04 / BUG-05 的**库层**部分）。

问题背景：全仓原有**三份**手抄的「用户选择 → FFmpeg 编码器 id」映射
（`export_handlers._build_export_profile`、`room_handler` 内的同形副本（PR-2.1b 已删除）、
`orchestrator` 的 ffmpeg_codec 表），且都缺 `h264_qsv` / `h264_amf` ——
设置页能选、导出时静默回落 `libx264`，用户看到的编码器和实际用的不是一个东西。
本模块把「选哪个编码器 + 本机到底能不能用 + 为什么」收敛到一处：

    actual, reason = resolve_encoder(preferred)

设计约束：

* 子进程一律走 :func:`lsc.utils.process_launcher.run_hidden`（CLAUDE.md §7.4 的中央派生出账点；
  它只计数、不阻塞，短探测不该占 `spawn_slot` 名额）。
* 探测不能拖慢启动：`-encoders` 解析与试编码都有超时，**任何失败都不抛异常**，
  一律按「只有软件编码器」兜底。
* 结果进程级缓存（`reset_cache()` 供测试清空）。
* **列表里存在 ≠ 能用**：FFmpeg 全量构建总是列出 `h264_nvenc`，没有对应硬件时它在初始化
  阶段就失败。所以硬件编码器必须真的试编一段（320x240 / 10 帧）才算可用；
  跑不完预算的一律当不可用 —— 宁可回落 CPU，也不要出现「设置里写着 NVENC、
  导出时炸在 FFmpeg」。试编码预算见 `PROBE_TIMEOUT_SEC` 的注释（为什么不是 0.2s）。

不在这里做的事：FFmpeg 命令拼装（`-crf/-cq/-preset` 等参数仍由
:meth:`lsc.config.ExportProfile.ffmpeg_video_args` 与各站点负责），
本模块只回答「用哪个编码器 + 为什么」。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
from typing import Any, Final

from lsc.utils.process_launcher import run_hidden

_log = logging.getLogger(__name__)

# `ffmpeg -encoders` 列表的解析预算（纯输出解析，正常 <100ms）
ENCODERS_TIMEOUT_SEC: Final[float] = 3.0
# 单次试编码预算。**刻意不是 0.2s**：本机实测（RTX 3060 Laptop）一次成功的
# h264_nvenc 试编码墙钟 0.31s（进程启动 + CUDA 初始化占大头），0.2s 会把**可用**的
# 硬件编码器判成不可用 —— 那是比"多等 0.3s"贵得多的错误（整机永久回落 CPU 软编）。
PROBE_TIMEOUT_SEC: Final[float] = 2.0

#: 用户可见标签 / 历史别名 → FFmpeg 编码器 id。**全仓唯一**的一份
#: （PR-2.1b 会把 room_handler 与 orchestrator 里那两份同内容的表并到这里）。
CODEC_ALIASES: Final[dict[str, str]] = {
    "h.264 nvenc": "h264_nvenc",
    "h.265 nvenc": "hevc_nvenc",
    "h.264 cpu": "libx264",
    "h.265 cpu": "libx265",
    "copy": "copy",
}

#: 需要「真的试一次」才能确认的硬件编码器 → 不可用时的软件兜底。
#: macOS 的 `h264_videotoolbox` 预留在此（本机/CI 不会命中，但表里先有位）。
_HARDWARE_FALLBACK: Final[dict[str, str]] = {
    "h264_nvenc": "libx264",
    "hevc_nvenc": "libx265",
    "h264_qsv": "libx264",
    "hevc_qsv": "libx265",
    "h264_amf": "libx264",
    "hevc_amf": "libx265",
    "h264_videotoolbox": "libx264",
    "hevc_videotoolbox": "libx265",
}

#: 纯软件编码器：`ffmpeg -encoders` 探测失败时仍按可用处理（保守但可用）。
_SOFTWARE_ENCODERS: Final[frozenset[str]] = frozenset(
    {"libx264", "libx265", "libvpx", "libvpx-vp9", "libaom-av1", "mpeg4"}
)

#: `preferred="auto"` 的候选顺序：硬件 H.264 优先（兼容性最好），最后软件。
#: 刻意不含 hevc_*：H.264 是 Electron MSE 播放器与各平台导出链的通用档。
_AUTO_CANDIDATES: Final[tuple[str, ...]] = (
    "h264_nvenc",
    "h264_qsv",
    "h264_amf",
    "h264_videotoolbox",
    "libx264",
)

#: `codec_preference` 支持的编码族 → auto 候选顺序。
#: * "h264"（默认档）：与历史行为逐字一致；
#: * "hevc"（EXP-01「小文件快速」）：**只认硬件 HEVC**，全不可用则回落 libx264 ——
#:   不是 libx265：软编 HEVC 慢得多、平台/播放器兼容性也差，预设承诺的是
#:   「自动选 HEVC，不行落 H.264」。
_AUTO_CANDIDATES_BY_PREFERENCE: Final[dict[str, tuple[str, ...]]] = {
    "h264": _AUTO_CANDIDATES,
    "hevc": (
        "hevc_nvenc",
        "hevc_qsv",
        "hevc_amf",
        "hevc_videotoolbox",
    ),
}

#: HEVC 候选全不可用时的回落目标（EXP-01 明确要求 H.264，而非软编 libx265）
_HEVC_FALLBACK: Final[str] = "libx264"

_DEFAULT_SOFTWARE: Final[str] = "libx264"

# `-encoders` 的行格式：` V....D libx264   libx264 H.264 ... (codec h264)`
_ENCODER_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*[VAS][A-Z.]{5}\s+(\S+)")
_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_]*$")
# 这些是**编码族**名而不是编码器 id（真实 id 形如 libx264 / h264_nvenc / h264_mf）。
# 有人把族名塞进 preferred 时给一条能指路的 reason，而不是误导性的"未编译该编码器"。
# 值是该族对应的 codec_preference（None = 本模块还没有这一档）。
_FAMILY_TO_PREFERENCE: Final[dict[str, str | None]] = {
    "h264": "h264",
    "h265": "hevc",
    "hevc": "hevc",
    "av1": None,
}

_lock = threading.RLock()
_encoders_cache: frozenset[str] | None = None
_probe_cache: dict[str, bool] = {}
#: 同一个回落原因只 WARNING 一次（导出是热路径，逐次刷屏没有信息量）
_warned_fallbacks: set[str] = set()
#: 未知 codec_preference 值只 WARNING 一次（与 url_policy._DEV_ALLOW_WARNED 同构的
#: "只打一次"机制；按**具体写成什么**记，两个不同的错拼各自告警一次 ——
#: 拼错一个字母会静默换掉整个编码器族，第二次拼错同样得看得见）。
_warned_preferences: set[str] = set()
_list_failure_warned = False


def reset_cache() -> None:
    """清空所有探测缓存（测试用；正常运行时不需要调用）。"""
    global _encoders_cache, _list_failure_warned
    with _lock:
        _encoders_cache = None
        _probe_cache.clear()
        _warned_fallbacks.clear()
        _warned_preferences.clear()
        _list_failure_warned = False


def _ffmpeg_path() -> str:
    """LscConfig 里配置的 ffmpeg 优先，其次 PATH（与 mse_streamer._check_nvenc 同源）。"""
    path = ""
    try:
        from lsc.config import load_config  # 延迟导入：避免 config ↔ encoder_caps 循环

        path = str(getattr(load_config(), "ffmpeg_path", "") or "")
    except Exception as exc:  # 配置未初始化/损坏都不该让探测炸掉
        _log.debug("encoder_caps: load_config 失败，回退 PATH: %s", exc)
    if path and os.path.isfile(path):
        return path
    return shutil.which("ffmpeg") or "ffmpeg"


def available_encoders(*, refresh: bool = False) -> frozenset[str]:
    """`ffmpeg -encoders` 列出的编码器 id 集合。

    探测失败（ffmpeg 缺失 / 超时 / 退出码非 0）返回**空集**，由调用方按
    「只有软件编码器」处理；失败结果不写缓存（一次偶发超时不该让整场运行都用不了硬编）。
    """
    global _encoders_cache, _list_failure_warned
    with _lock:
        if _encoders_cache is not None and not refresh:
            return _encoders_cache

    names: set[str] = set()
    try:
        proc = run_hidden(
            [_ffmpeg_path(), "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=ENCODERS_TIMEOUT_SEC,
            check=False,
            spawn_category="encoder_caps:list",
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                match = _ENCODER_LINE_RE.match(line)
                if match:
                    names.add(match.group(1))
        else:
            _log.warning("ffmpeg -encoders 退出码 %s，按「只有软件编码器」处理", proc.returncode)
    except subprocess.TimeoutExpired:
        _log.warning("ffmpeg -encoders 超时（>%.1fs），按「只有软件编码器」处理", ENCODERS_TIMEOUT_SEC)
    except OSError as exc:
        _log.warning("ffmpeg -encoders 无法启动（%s），按「只有软件编码器」处理", exc)
    except Exception as exc:  # 防御：探测永远不能把调用方拖下水
        _log.warning("ffmpeg -encoders 探测异常（%s），按「只有软件编码器」处理", exc)

    if not names:
        with _lock:
            if not _list_failure_warned:
                _list_failure_warned = True
                _log.warning("encoder_caps: 未解析到任何编码器，本次运行按纯软件编码处理")
        return frozenset()

    result = frozenset(names)
    with _lock:
        _encoders_cache = result
    return result


def _probe_hardware_encoder(encoder: str) -> bool:
    """0.2s 试编码：能编出 5 帧才算本机真的可用（测试可 monkeypatch 本函数）。"""
    cmd = [
        _ffmpeg_path(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        # 320x240 是**硬性下限**要求：NVENC 对帧尺寸有最小值，用 64x64 会得到
        # "InitializeEncoder failed: invalid param (8): Frame Dimension less than the
        # minimum supported value"（本机实测），于是可用硬件被误判成不可用。
        "-i",
        "testsrc=duration=1:size=320x240:rate=10",
        "-c:v",
        encoder,
        "-f",
        "null",
        "-",
    ]
    try:
        proc = run_hidden(
            cmd,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SEC,
            check=False,
            spawn_category="encoder_caps:probe",
        )
    except subprocess.TimeoutExpired:
        _log.debug("试编码超时（>%.1fs）: %s", PROBE_TIMEOUT_SEC, encoder)
        return False
    except OSError as exc:
        _log.debug("试编码无法启动: %s (%s)", encoder, exc)
        return False
    except Exception as exc:
        _log.debug("试编码异常: %s (%s)", encoder, exc)
        return False
    return proc.returncode == 0


def _hardware_available(encoder: str) -> bool:
    with _lock:
        cached = _probe_cache.get(encoder)
    if cached is not None:
        return cached
    ok = bool(_probe_hardware_encoder(encoder))
    with _lock:
        _probe_cache[encoder] = ok
    return ok


def normalize_codec(name: str | None) -> str | None:
    """用户可见标签 / 别名 / 编码器 id → FFmpeg 编码器 id；空或无法识别返回 None。

    `"auto"` 原样返回（由 :func:`resolve_encoder` 展开成具体编码器）。
    """
    raw = "" if name is None else str(name).strip()
    if not raw:
        return None
    key = raw.lower()
    if key in CODEC_ALIASES:
        return CODEC_ALIASES[key]
    if key == "auto":
        return "auto"
    # 形如 h264_nvenc / libx264 / hevc_qsv / h264_mf 的 id 直接认，
    # 免得每支持一个编码器就要改表；可用性仍以 `-encoders` 实测为准。
    if _ID_RE.match(key):
        return key
    return None


def encoder_available(codec: str) -> tuple[bool, str]:
    """`(本机是否真的能用, 不可用原因)`；可用时原因为空串。"""
    listed = available_encoders()
    if not listed:
        # 探测失败：按「只有软件编码器」处理（spec），硬件一律当不可用。
        if codec in _SOFTWARE_ENCODERS:
            return True, ""
        return False, "无法探测本机编码器（ffmpeg -encoders 不可用）"
    if codec not in listed:
        return False, "当前 FFmpeg 未编译该编码器"
    if codec in _HARDWARE_FALLBACK and not _hardware_available(codec):
        return False, "试编码失败（本机没有对应硬件，或驱动不可用）"
    return True, ""


def _pick_auto() -> str:
    for candidate in _AUTO_CANDIDATES:
        available, _why = encoder_available(candidate)
        if available:
            return candidate
    return _DEFAULT_SOFTWARE


def _pick_auto_with_reason() -> tuple[str, str]:
    actual = _pick_auto()
    if actual in _HARDWARE_FALLBACK:
        return actual, f"自动选择本机可用的硬件编码器 {actual}"
    return actual, "自动选择 CPU 软件编码（本机没有可用硬件编码器）"


def _normalize_preference(codec_preference: str | None) -> str | None:
    """把 codec_preference 归一化成 "hevc" / "h264" / None（未知值按默认档处理并告警一次）。

    未知值**不能静默**：这个值来自我们自己的预设表（以及未来的自定义预设），
    拼错一个字母（"hevc" → "hvec"）就会悄无声息地换掉整个编码器族 —— 正是本轮
    要消灭的"显示与实际脱钩"。文案给可执行信息（合法取值），并且只打一次。
    """
    raw = "" if codec_preference is None else str(codec_preference).strip().lower()
    if not raw:
        return None
    if raw in _AUTO_CANDIDATES_BY_PREFERENCE:
        return raw
    with _lock:
        first_time = raw not in _warned_preferences
        _warned_preferences.add(raw)
    if first_time:
        _log.warning(
            "未知的 codec_preference=%r，已按默认档（H.264）处理；合法取值：hevc / h264 / 不传",
            codec_preference,
        )
    return None


def _pick_by_preference(preference: str | None) -> tuple[str, str]:
    """auto / 空 时的选择；preference 只决定「按哪个族挑」，不覆盖显式 id。"""
    if preference == "hevc":
        for candidate in _AUTO_CANDIDATES_BY_PREFERENCE["hevc"]:
            available, _why = encoder_available(candidate)
            if available:
                return candidate, f"自动选择本机可用的 HEVC 硬件编码器 {candidate}"
        return _HEVC_FALLBACK, (
            "本机没有可用的 HEVC 硬件编码器（hevc_nvenc / hevc_qsv / hevc_amf / "
            "hevc_videotoolbox 均不可用），已回落 libx264（软编 HEVC 太慢，不采用 libx265）"
        )
    return _pick_auto_with_reason()


def resolve_encoder(
    preferred: str | None,
    codec_preference: str | None = None,
) -> tuple[str, str]:
    """把设置里的编码器值解析成「本机真实可用」的编码器 id。

    返回 `(actual, reason)`：`reason` 是给人看的中文短句，**没有发生替换时为空串**。

    * `"copy"` → 原样返回（直拷不经过编码器）；
    * `"auto"` / 空 → 按 `codec_preference` 选定的族挑本机可用编码器：
      `"hevc"` → hevc_nvenc → hevc_qsv → hevc_amf → hevc_videotoolbox，
      全不可用回落 **libx264**（EXP-01：不落软编 HEVC）；`None` / `"h264"` → 历史行为（硬件
      H.264 优先，其次 libx264），**逐字兼容**；
    * 显式 id / 标签 → 可用则原样返回，不可用则回落同族软件编码器并给出原因；
      **`codec_preference` 不改变显式 id 的语义**（显式声明是用户意图）。

    注意：`codec_preference` 只在 `preferred` 为 auto/空 时生效，且**不要**把它塞进
    `ExportProfile` 的构造期 —— DTO 不探测，解析只发生在使用点（见 config.py 的
    `__post_init__` 警告：构造期探测会撞 `load_config()` 的不可重入锁并永久挂起）。
    """
    raw = "" if preferred is None else str(preferred).strip()
    codec = normalize_codec(raw)

    if codec == "copy":
        return "copy", ""

    if codec == "auto" or (codec is None and not raw):
        # 未设置 / 显式 auto：由本机探测决定（族由 codec_preference 指定）
        return _pick_by_preference(_normalize_preference(codec_preference))

    family = raw.lower()
    if family in _FAMILY_TO_PREFERENCE:
        # 族名被当成编码器 id 传进来了（"hevc" 长得像 id，其实不是编码器）：
        # 说清楚该怎么写，别报误导性的"未编译该编码器"。
        hint = _FAMILY_TO_PREFERENCE[family]
        advice = (
            f"按族选择请改用 codec_preference={hint!r} 参数"
            if hint
            else "本模块还不支持按该族自动选择"
        )
        return _DEFAULT_SOFTWARE, (
            f"{raw!r} 是编码族名而不是编码器 id；{advice}，已回落 {_DEFAULT_SOFTWARE}"
        )

    if codec is None:
        # 有值但认不出来（例如把展示名写错、手改 settings）：不猜，回落软件编码并留痕
        return _DEFAULT_SOFTWARE, f"无法识别的编码器 {raw!r}，已回落 {_DEFAULT_SOFTWARE}"

    available, why = encoder_available(codec)
    if available:
        return codec, ""

    fallback = _HARDWARE_FALLBACK.get(codec, _DEFAULT_SOFTWARE)
    reason = f"{codec} 不可用（{why}），已回落 {fallback}"
    with _lock:
        first_time = reason not in _warned_fallbacks
        _warned_fallbacks.add(reason)
    if first_time:
        _log.warning("编码器回落: %s", reason)
    return fallback, reason


def build_export_codec_args(
    preferred: str | None,
    codec_preference: str | None = None,
) -> tuple[list[str], str, str]:
    """导出侧窄入口：`(ffmpeg 视频编码参数, 实际编码器, 回落原因)`。

    与 :meth:`lsc.config.ExportProfile.ffmpeg_video_args` 保持同一拼写
    （`-c:v <codec>`），区别是这里先做本机可用性解析。供后续 PR-2.1b/2.3 的
    命令拼装点复用，也是「显示的编码器 = 实际用的编码器」实机验收的入口。
    """
    codec, reason = resolve_encoder(preferred, codec_preference)
    return ["-c:v", codec], codec, reason


def diagnose() -> dict[str, Any]:
    """诊断出口（日志 / 诊断面板，**只读**）：候选编码器在本机的可用性与原因。

    覆盖两个编码族：H.264 默认档与 HEVC 档（`auto_hevc`）。会触发一次探测
    （含试编码），结果进程级缓存；本函数不接任何广播出口。
    """
    listed = available_encoders()
    candidates = list(
        dict.fromkeys((*_AUTO_CANDIDATES, *_AUTO_CANDIDATES_BY_PREFERENCE["hevc"]))
    )
    availability: dict[str, str] = {}
    for codec in candidates:
        ok, why = encoder_available(codec)
        availability[codec] = "可用" if ok else f"不可用：{why}"
    return {
        "ffmpeg": _ffmpeg_path(),
        "encoders_listed": len(listed),
        "auto": _pick_auto(),
        "auto_hevc": _pick_by_preference("hevc")[0],
        "availability": availability,
    }
