"""BUG-04 / BUG-05 回归：编码器能力探测与 codec 映射合一（lsc/utils/encoder_caps.py）。

守护三件事：

1. **不再静默回落**：设置里选了 `h264_qsv` / `h264_amf`（旧的两份 codec_map 都缺）
   这类编码器时，要么真的用上，要么给出一句人话说明为什么换了 —— 不允许无声无息变 libx264；
2. **本机没有的编码器不许进 FFmpeg 命令**：`h264_nvenc` 在无 N 卡的机器上"列在
   `ffmpeg -encoders` 里但初始化即失败"，必须靠试编码识破并回落；
3. **探测本身不许把事情搞坏**：ffmpeg 缺失/超时/解析失败都不抛异常，按"只有软件
   编码器"兜底，且结果缓存（`-encoders` 与试编码各只派生一次）。

这些用例**不 patch `resolve_encoder` 本身**（要守护的正是它的判定逻辑）；
构造失败场景一律 patch 子进程入口（`encoder_caps.run_hidden`）或探测函数。
"""
from __future__ import annotations

import logging
import subprocess

import pytest

from lsc.utils import encoder_caps


@pytest.fixture(autouse=True)
def _clean_cache():
    """每个用例都从「未探测」开始，避免进程级缓存把用例串起来。"""
    encoder_caps.reset_cache()
    yield
    encoder_caps.reset_cache()


def _listed_encoders_or_skip() -> frozenset[str]:
    listed = encoder_caps.available_encoders()
    if not listed:
        pytest.skip("本机没有可用的 ffmpeg（-encoders 解析为空），无法验证真实取值")
    return listed


def test_auto_returns_encoder_that_ffmpeg_really_lists():
    listed = _listed_encoders_or_skip()
    codec, reason = encoder_caps.resolve_encoder("auto")
    assert codec in listed
    # auto 永远给一句解释：选了硬件还是"本机没有可用硬件"
    assert reason


def test_empty_and_none_are_treated_as_auto():
    listed = _listed_encoders_or_skip()
    for raw in ("", None, "   "):
        codec, reason = encoder_caps.resolve_encoder(raw)
        assert codec in listed
        assert reason


def test_copy_is_returned_verbatim_without_probing(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("copy 是直拷，不该触发任何编码器探测")

    monkeypatch.setattr(encoder_caps, "available_encoders", _boom)
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", _boom)
    assert encoder_caps.resolve_encoder("copy") == ("copy", "")


def test_hardware_probe_failure_falls_back_to_software_with_readable_reason(monkeypatch):
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda _enc: False)
    codec, reason = encoder_caps.resolve_encoder("h264_nvenc")
    assert codec == "libx264"
    assert "h264_nvenc" in reason and "libx264" in reason


@pytest.mark.parametrize("encoder_id", ["h264_qsv", "h264_amf", "hevc_qsv", "hevc_amf"])
def test_hardware_ids_are_never_silently_replaced(encoder_id):
    """旧实现：这两族编码器根本不在 codec_map 里 ⇒ 设置里选了也静默变 libx264。"""
    codec, reason = encoder_caps.resolve_encoder(encoder_id)
    if codec == encoder_id:
        assert reason == ""
    else:
        assert encoder_id in reason, f"{encoder_id} 变成了 {codec}，却没说明原因"
        assert reason


def test_unknown_value_falls_back_to_software_with_reason():
    codec, reason = encoder_caps.resolve_encoder("完全不是编码器")
    assert codec == "libx264"
    assert "无法识别" in reason


def test_encoder_list_timeout_does_not_raise_and_uses_software(monkeypatch):
    def _timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=encoder_caps.ENCODERS_TIMEOUT_SEC)

    monkeypatch.setattr(encoder_caps, "run_hidden", _timeout)
    assert encoder_caps.available_encoders() == frozenset()
    codec, reason = encoder_caps.resolve_encoder("h264_nvenc")
    assert codec == "libx264"
    assert "无法探测本机编码器" in reason
    assert encoder_caps.resolve_encoder("auto")[0] == "libx264"


def test_probe_oserror_is_swallowed(monkeypatch):
    def _oserror(*_args, **_kwargs):
        raise OSError("ffmpeg 不存在")

    monkeypatch.setattr(encoder_caps, "run_hidden", _oserror)
    assert encoder_caps.available_encoders() == frozenset()
    assert encoder_caps.resolve_encoder("auto")[0] == "libx264"


def test_encoder_list_is_probed_once(monkeypatch):
    calls: list[list[str]] = []
    real_run_hidden = encoder_caps.run_hidden

    def _counting(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real_run_hidden(cmd, *args, **kwargs)

    monkeypatch.setattr(encoder_caps, "run_hidden", _counting)
    listed = _listed_encoders_or_skip()
    assert encoder_caps.available_encoders() == listed
    assert len(calls) == 1, "第二次调用命中缓存，不该再派生 ffmpeg"


def test_hardware_probe_runs_once(monkeypatch):
    seen: list[str] = []

    def _probe(encoder: str) -> bool:
        seen.append(encoder)
        return False

    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", _probe)
    assert encoder_caps._hardware_available("h264_nvenc") is False
    assert encoder_caps._hardware_available("h264_nvenc") is False
    assert seen == ["h264_nvenc"]


def test_resolve_is_stable_across_calls():
    _listed_encoders_or_skip()
    assert encoder_caps.resolve_encoder("auto") == encoder_caps.resolve_encoder("auto")
    assert encoder_caps.resolve_encoder("h264_nvenc") == encoder_caps.resolve_encoder("h264_nvenc")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("H.264 NVENC", "h264_nvenc"),
        ("H.265 CPU", "libx265"),
        ("  h264_qsv  ", "h264_qsv"),
        ("hevc_amf", "hevc_amf"),
        ("copy", "copy"),
        ("AUTO", "auto"),
        ("", None),
        (None, None),
        ("h264 nvenc!", None),
    ],
)
def test_normalize_codec(raw, expected):
    assert encoder_caps.normalize_codec(raw) == expected


def test_build_export_codec_args_matches_c_v_spelling(monkeypatch):
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda _enc: False)
    args, codec, reason = encoder_caps.build_export_codec_args("h264_nvenc")
    assert args == ["-c:v", codec]
    assert codec == "libx264"
    assert reason


def test_diagnose_reports_availability_and_reasons():
    report = encoder_caps.diagnose()
    assert {"ffmpeg", "encoders_listed", "auto", "availability"} <= set(report)
    assert "libx264" in report["availability"]


def test_diagnose_lists_hevc_candidates():
    report = encoder_caps.diagnose()
    assert "auto_hevc" in report
    assert {"hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_videotoolbox"} <= set(
        report["availability"]
    )


# ── codec_preference：HEVC 优先 / H.264 兜底（PR-2.4 / EXP-01「小文件快速」）─────


def test_hevc_preference_picks_hevc_hardware(monkeypatch):
    """auto + hevc：按 HEVC 候选序挑第一个可用的。"""
    listed = _listed_encoders_or_skip()
    target = next(
        (c for c in ("hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_videotoolbox") if c in listed),
        None,
    )
    if target is None:
        pytest.skip("本机 FFmpeg 没有任何 HEVC 硬件编码器")
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda enc: enc == target)
    codec, reason = encoder_caps.resolve_encoder("auto", codec_preference="hevc")
    assert codec == target
    assert "HEVC" in reason


def test_hevc_real_probe_selects_hevc_when_this_machine_has_it():
    """本机真有可用 HEVC 硬件时（不做任何 patch），auto+hevc 必须真的选到它。"""
    listed = _listed_encoders_or_skip()
    if "hevc_nvenc" not in listed or not encoder_caps._hardware_available("hevc_nvenc"):
        pytest.skip("本机没有可用的 hevc_nvenc（无 N 卡或驱动不可用）")
    codec, reason = encoder_caps.resolve_encoder("auto", codec_preference="hevc")
    assert codec == "hevc_nvenc"
    assert "HEVC" in reason


def test_hevc_all_unavailable_falls_back_to_libx264_not_libx265(monkeypatch):
    """EXP-01 硬要求：HEVC 全不可用时落 libx264（软编 HEVC 太慢，不落 libx265）。"""
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda _enc: False)
    codec, reason = encoder_caps.resolve_encoder("auto", codec_preference="hevc")
    assert codec == "libx264"
    assert "回落" in reason and "HEVC" in reason


def test_preference_does_not_override_explicit_id(monkeypatch):
    """显式 id 是用户意图：preference 只影响 auto，不改变显式声明的解析结果。"""
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda _enc: False)
    # 显式软编 H.264 + 想要 HEVC ⇒ 仍然听显式的
    assert encoder_caps.resolve_encoder("libx264", "hevc") == ("libx264", "")
    # 显式 hevc_nvenc + 想要 H.264 ⇒ 仍按 hevc_nvenc 解析（不可用 ⇒ 回落同族软编 libx265）
    codec, reason = encoder_caps.resolve_encoder("hevc_nvenc", "h264")
    assert codec == "libx265"
    assert "hevc_nvenc" in reason


def test_default_preference_is_byte_identical():
    """回归锁：不传 codec_preference 与传 None / "h264" 必须给出完全相同的结果。"""
    _listed_encoders_or_skip()
    for value in ("auto", "", None, "copy", "libx264", "h264_nvenc", "h264_qsv",
                  "H.264 CPU", "bogus!"):
        baseline = encoder_caps.resolve_encoder(value)
        assert encoder_caps.resolve_encoder(value, None) == baseline
        assert encoder_caps.resolve_encoder(value, "h264") == baseline


def test_default_auto_reason_wording_is_locked():
    """auto（默认档）的两种文案逐字锁定：改文案等于改 UI/日志口径。"""
    _listed_encoders_or_skip()
    codec, reason = encoder_caps.resolve_encoder("auto")
    assert reason in {
        f"自动选择本机可用的硬件编码器 {codec}",
        "自动选择 CPU 软件编码（本机没有可用硬件编码器）",
    }


def test_unknown_preference_value_behaves_like_default():
    _listed_encoders_or_skip()
    assert encoder_caps.resolve_encoder("auto", "vp9") == encoder_caps.resolve_encoder("auto")
    assert encoder_caps.resolve_encoder("auto", "HEVC") == encoder_caps.resolve_encoder(
        "auto", "hevc"
    )


def test_family_token_as_preferred_gets_actionable_reason():
    """族名当编码器 id 传进来时，reason 要指路，而不是误导性的「未编译该编码器」。"""
    codec, reason = encoder_caps.resolve_encoder("hevc")
    assert codec == "libx264"
    assert "codec_preference" in reason


def test_unknown_preference_warns_once_with_actionable_text(caplog):
    """拼错 preference 不能静默：告警一次、文案给出合法取值；合法值不告警。"""
    with caplog.at_level(logging.WARNING, logger="lsc.utils.encoder_caps"):
        for _ in range(3):
            encoder_caps.resolve_encoder("auto", "hvec")
        for value in ("hevc", "h264", None, "", "HEVC"):
            encoder_caps.resolve_encoder("auto", value)

    warnings = [r.getMessage() for r in caplog.records if "codec_preference" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert "hvec" in warnings[0]
    assert "hevc / h264 / 不传" in warnings[0]


def test_each_distinct_bad_preference_warns_once(caplog):
    """按"写成什么"各记一次：第二个不同的错拼同样要看得见（不是只报第一个）。"""
    with caplog.at_level(logging.WARNING, logger="lsc.utils.encoder_caps"):
        encoder_caps.resolve_encoder("auto", "hvec")
        encoder_caps.resolve_encoder("auto", "hvec")
        encoder_caps.resolve_encoder("auto", "h265x")

    warnings = [r.getMessage() for r in caplog.records if "codec_preference" in r.getMessage()]
    assert len(warnings) == 2, warnings
    assert any("hvec" in w for w in warnings)
    assert any("h265x" in w for w in warnings)


def test_build_export_codec_args_forwards_preference(monkeypatch):
    monkeypatch.setattr(encoder_caps, "_probe_hardware_encoder", lambda _enc: False)
    args, codec, reason = encoder_caps.build_export_codec_args("auto", "hevc")
    assert args == ["-c:v", codec]
    assert codec == "libx264"
    assert "HEVC" in reason
