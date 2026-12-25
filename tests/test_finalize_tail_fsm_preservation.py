"""收尾尾窗 FSM 保留与赛事标题 auto 档识别回归（W5）。

实战问题：录制虎牙「EDG夺冠回顾」（含真实赛事回合）后停录收尾时，
`finalize_tail` 无条件清空 `ocr_fsm` 并把 `last_processed_ts` 倒退回
`_fin_start`，而收尾尾窗恰是赛后胜利画面/选手离场，崭新的空 FSM 看不到
任何交战钟 → `force_close` 无回合可闭合，前 2.5 分钟追踪到的活跃回合
被静默清零成 0 切片；同时 `auto` 档未把「夺冠」等赛事回顾关键词识别为
broadcast，回落 pov 未走赛事转播审计。
"""

from __future__ import annotations

from lsc.analyzer.valorant_ocr_rounds import OcrRoundFSM
from lsc.analyzer.valorant_profile import inspect_valorant_profile


def _room_handler():
    import handlers.room_handler as room_handler

    return room_handler


def _active_fsm(state_name: str) -> OcrRoundFSM:
    """驱动真实 FSM 进入 COMBAT 或 SETTLE，携带未闭合活跃回合。"""
    fsm = OcrRoundFSM()
    fsm.feed("prep", 10.0, None)
    fsm.feed("combat", 14.4, 100.0)
    if state_name == "settle":
        fsm.feed("settle", 150.0, None)
    return fsm


def _runtime_with_fsm(fsm: OcrRoundFSM, last_processed_ts: float) -> dict:
    return {
        "ocr_fsm": fsm,
        "last_processed_ts": last_processed_ts,
        "combat_anchor": (14.4, 150.0),
        "combat_cand_ts": 14.4,
        "last_timer": 30.0,
        "last_timer_ts": 168.0,
        "last_raw_timer": 30.0,
        "last_raw_ts": 168.0,
    }


def test_contiguous_finalize_tail_preserves_active_combat_and_settle_fsm() -> None:
    rh = _room_handler()
    fin_start, fin_end = 160.1, 194.3

    for state_name in ("combat", "settle"):
        fsm = _active_fsm(state_name)
        state = {
            "ocr_runtime_state": _runtime_with_fsm(fsm, last_processed_ts=168.1),
        }
        runtime = state["ocr_runtime_state"]
        anchors_before = {
            key: runtime[key]
            for key in (
                "combat_anchor",
                "combat_cand_ts",
                "last_timer",
                "last_timer_ts",
                "last_raw_timer",
                "last_raw_ts",
            )
        }

        assert rh._prepare_ocr_runtime_for_finalize_tail(
            state, fin_start, fin_end
        ) is True, f"{state_name}: 连续尾窗 + 活跃 FSM 必须保留"
        assert runtime["ocr_fsm"] is fsm
        assert runtime["last_processed_ts"] == 168.1, "游标不得倒退回 _fin_start"
        for key, value in anchors_before.items():
            assert runtime[key] == value, f"{key} 必须保留"

        closed = fsm.force_close(fin_end)
        assert len(closed) == 1, f"{state_name}: 活跃回合计入收尾闭合"
        assert closed[0]["end_by"] == "open_tail"
        assert closed[0]["confirm_status"] == "pending"
        assert closed[0]["start"] == 14.4
        assert closed[0]["end"] == fin_end


def test_noncontiguous_finalize_tail_still_resets_active_fsm() -> None:
    rh = _room_handler()
    fin_start, fin_end = 160.1, 194.3

    for last_processed_ts in (500.0, 0.0):
        fsm = _active_fsm("combat")
        runtime = _runtime_with_fsm(fsm, last_processed_ts=last_processed_ts)
        state = {"ocr_runtime_state": runtime}

        assert rh._prepare_ocr_runtime_for_finalize_tail(
            state, fin_start, fin_end
        ) is False, "跨缺口尾窗不得保留活跃 FSM（防拼出假回合）"
        assert runtime["last_processed_ts"] == fin_start
        for key in (
            "ocr_fsm",
            "combat_anchor",
            "combat_cand_ts",
            "last_timer",
            "last_timer_ts",
            "last_raw_timer",
            "last_raw_ts",
        ):
            assert key not in runtime, f"{key} 必须重置掉"


def test_idle_or_missing_fsm_resets_runtime() -> None:
    rh = _room_handler()
    fin_start, fin_end = 160.1, 194.3

    idle_fsm = OcrRoundFSM()  # WAIT（空闲）状态
    runtime = _runtime_with_fsm(idle_fsm, last_processed_ts=168.1)
    state = {"ocr_runtime_state": runtime}
    assert rh._prepare_ocr_runtime_for_finalize_tail(
        state, fin_start, fin_end
    ) is False
    assert runtime["last_processed_ts"] == fin_start
    assert "ocr_fsm" not in runtime

    runtime_no_fsm = _runtime_with_fsm(idle_fsm, last_processed_ts=168.1)
    runtime_no_fsm.pop("ocr_fsm")
    state_no_fsm = {"ocr_runtime_state": runtime_no_fsm}
    assert rh._prepare_ocr_runtime_for_finalize_tail(
        state_no_fsm, fin_start, fin_end
    ) is False
    assert runtime_no_fsm["last_processed_ts"] == fin_start
    assert "ocr_fsm" not in runtime_no_fsm

    # 非 dict runtime_state 不得抛异常，直接返回 False
    assert rh._prepare_ocr_runtime_for_finalize_tail({}, fin_start, fin_end) is False
    assert rh._prepare_ocr_runtime_for_finalize_tail(
        {"ocr_runtime_state": None}, fin_start, fin_end
    ) is False


def test_auto_profile_recognizes_championship_titles_as_broadcast() -> None:
    for streamer_name, stream_title in (
        ("EDG夺冠回顾", ""),
        ("", "首尔全球冠军赛总决赛"),
    ):
        decision = inspect_valorant_profile(
            "auto", streamer_name=streamer_name, stream_title=stream_title
        )
        assert decision.resolved_profile == "broadcast"
        assert decision.profile_reason == "title_hint"

    for streamer_name, stream_title in (
        ("普通主播", "排位上分"),
        ("", "赋能排位上分"),
    ):
        decision = inspect_valorant_profile(
            "auto", streamer_name=streamer_name, stream_title=stream_title
        )
        assert decision.resolved_profile == "pov"
        assert decision.profile_reason == "fallback_pov"
