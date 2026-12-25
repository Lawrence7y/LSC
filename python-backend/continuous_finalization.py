"""持续分析收尾的可持久化状态和纯函数规则。

本模块不启动线程、不访问 WebSocket，也不触碰录制文件。它承载收尾流程
需要共享的覆盖账本、fresh rescan 判定和边界质量分级，便于后端与测试复用。
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

FINALIZATION_SCHEMA_VERSION = 3
DEFAULT_FULL_RESCAN_LAG_SEC = 30.0
DEFAULT_COVERAGE_EPSILON_SEC = 2.0
DEFAULT_PRECISE_BOUNDARY_DELTA_SEC = 1.0
# Broadcast 的粗 OCR 到视觉精修可能跨越多个 1fps 采样点；只要双边界
# 物理证据完整且审计通过，3s 内的修正仍属于可导出的精确边界。POV 继续
# 使用更严格的 1s 兼容门槛。
BROADCAST_PRECISE_BOUNDARY_DELTA_SEC = 3.0

# 长跑（4-8h 多房）内存上界：定稿/交付类候选队列不允许无界增长。
MAX_COMPLETED_CANDIDATES = 512
PRUNE_COMPLETED_TO = 256
MAX_REFINE_RESULT_QUEUE = 512
MAX_PENDING_CANDIDATES = 512
MAX_FAILED_RANGES = 256
MAX_SCAN_ATTEMPTS = 512


def merge_ranges(
    ranges: Iterable[tuple[float, float]],
    *,
    adjacency_epsilon: float = 0.001,
) -> list[tuple[float, float]]:
    """合并重叠或相邻的合法时间区间，并按起点排序。"""
    normalized: list[tuple[float, float]] = []
    for raw_start, raw_end in ranges:
        try:
            start = float(raw_start)
            end = float(raw_end)
        except (TypeError, ValueError):
            continue
        if start < 0.0 or end <= start:
            continue
        normalized.append((start, end))

    normalized.sort(key=lambda item: (item[0], item[1]))
    merged: list[tuple[float, float]] = []
    for start, end in normalized:
        if not merged or start > merged[-1][1] + max(0.0, adjacency_epsilon):
            merged.append((start, end))
            continue
        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return merged


def uncovered_ranges(
    ranges: Iterable[tuple[float, float]],
    start: float,
    end: float,
    *,
    epsilon: float = 0.001,
) -> list[tuple[float, float]]:
    """返回目标区间内没有被 coverage 覆盖的子区间。"""
    target_start = max(0.0, float(start))
    target_end = max(target_start, float(end))
    if target_end <= target_start:
        return []

    clipped: list[tuple[float, float]] = []
    for item_start, item_end in merge_ranges(ranges):
        clipped_start = max(target_start, item_start)
        clipped_end = min(target_end, item_end)
        if clipped_end > clipped_start:
            clipped.append((clipped_start, clipped_end))

    gaps: list[tuple[float, float]] = []
    cursor = target_start
    for covered_start, covered_end in clipped:
        if covered_start > cursor + max(0.0, epsilon):
            gaps.append((cursor, covered_start))
        cursor = max(cursor, covered_end)
    if target_end > cursor + max(0.0, epsilon):
        gaps.append((cursor, target_end))
    return gaps


def finalization_requires_full_rescan(
    *,
    final_duration: float,
    last_analyzed: float,
    coverage_ranges: Iterable[tuple[float, float]],
    force: bool = False,
    lag_threshold_sec: float = DEFAULT_FULL_RESCAN_LAG_SEC,
    coverage_epsilon_sec: float = DEFAULT_COVERAGE_EPSILON_SEC,
) -> bool:
    """判断停录后是否必须从零开始 fresh full rescan。

    ``coverage_ranges`` 是成功扫描的权威账本。只要账本连续覆盖到
    ``last_analyzed``，停录后只需从该游标附近补扫尾部，即使录制沿与分析沿
    相差超过 ``lag_threshold_sec`` 也不应重复扫描整段历史。延迟本身只代表
    尚未覆盖的尾部长度；是否存在历史缺口由 coverage 账本判断。
    """
    del lag_threshold_sec, coverage_epsilon_sec
    # force 仍保留给显式全量收尾。
    if force:
        return True
    ranges = [
        (float(start), float(end))
        for start, end in coverage_ranges
        if float(end) > float(start)
    ]
    # 从未成功覆盖任何区间时只能从 0 起扫。
    # 只要已有任意 coverage，收尾就应基于 coverage 账本补真实缺口 + 尾部，
    # 而不是因为某个中间缺口就把已扫过的历史整段重扫。
    # 单个窗口失败不算"没有 coverage"：失败窗口本身会作为 uncovered gap 被补扫，
    # 所以本函数**刻意不接收** scan_error 一类的一次性失败标志（旧参数已删除）。
    return not ranges


def classify_boundary_quality(
    *,
    confirm_status: str | None,
    end_by: str | None,
    boundary_refined: bool,
    start_confidence: float | None = None,
    end_confidence: float | None = None,
    start_delta: float | None = None,
    end_delta: float | None = None,
    precise_delta_sec: float = DEFAULT_PRECISE_BOUNDARY_DELTA_SEC,
    source_profile: str | None = None,
    broadcast_audit: str | None = None,
    broadcast_audit_reason: str | None = None,
) -> str:
    """将语义确认和物理边界精度分开分级。

    返回值为 ``precise``、``coarse``、``pending`` 或 ``invalid``。
    ``pending`` 优先于精度判定，因为缺少完整出点证据时不能自动导出。

    B-04 规则：
    1. POV / 历史数据保留 legacy 兼容规则；
    2. source_profile="broadcast" 采用严格门禁：
       - 必须已通过视觉审计 (broadcast_audit == "passed")；
       - next_combat / open_tail / reason_none 严禁进入 precise；
       - 必须具备完整的双向物理证据 (start/end confidence & delta 缺一不可)；
       - 缺少任一证据时最高评为 coarse/pending，严禁自动导出；
       - 回放/暂停截断（broadcast_exclusion + audit passed）的 end_delta 为
         结构性截断距离，豁免采样容差判定（终点由审计证据背书）。
    """
    status = str(confirm_status or "").strip().lower()
    boundary_end = str(end_by or "").strip().lower()
    is_broadcast = str(source_profile or "").strip().lower() == "broadcast"
    bcast_audit = str(broadcast_audit or "").strip().lower()
    bcast_reason = str(broadcast_audit_reason or "").strip().lower()

    if status != "vision_confirmed" or boundary_end in {"next_combat", "open_tail"}:
        return "pending"

    # broadcast 专有严格门禁
    if is_broadcast:
        if bcast_audit and bcast_audit not in {"passed"}:
            return "pending"
        if bcast_reason in {"none", "reason_none"}:
            return "pending" if boundary_end != "next_prep" else "coarse"
        if (
            start_confidence is None
            or end_confidence is None
            or start_delta is None
            or end_delta is None
        ):
            return "coarse"

    deltas = (start_delta, end_delta)
    if any(delta is not None and float(delta) < 0.0 for delta in deltas):
        return "invalid"
    delta_limit = (
        BROADCAST_PRECISE_BOUNDARY_DELTA_SEC
        if is_broadcast
        else precise_delta_sec
    )
    # 回放/暂停截断（broadcast_exclusion 且审计通过）是结构性修正而非采样
    # 漂移：粗 OCR 出点在回放/买枪之后，视觉审计把终点截回真实交战结束，
    # end_delta 可达数十秒（实测 15–65s）。终点证据由审计本身
    # （end_confidence + 截断帧 + 最短交战时长守卫）背书，不再套用 ±3s 采样
    # 容差，否则所有被回放过滤的正常回合都会被误判 invalid 并永久 pending。
    # 起点精修仍是细粒度密扫，继续受容差约束。
    _end_exempt = (
        is_broadcast
        and boundary_end == "broadcast_exclusion"
        and bcast_audit == "passed"
    )
    if (
        start_delta is not None
        and float(start_delta) > max(0.0, float(delta_limit))
    ):
        return "invalid"
    if (
        not _end_exempt
        and end_delta is not None
        and float(end_delta) > max(0.0, float(delta_limit))
    ):
        return "invalid"

    if not boundary_refined:
        return "coarse"

    confidence_values = (start_confidence, end_confidence)
    if any(
        value is not None and not 0.0 <= float(value) <= 1.0
        for value in confidence_values
    ):
        return "invalid"
    if any(value is not None and float(value) < 0.8 for value in confidence_values):
        return "coarse"
    # Legacy refined results do not carry confidence/delta fields. The
    # refinement pass itself is the available evidence until the richer audit
    # payload is populated; supplied evidence still tightens the decision.
    if any(delta is not None for delta in deltas) and any(delta is None for delta in deltas):
        return "coarse"
    return "precise"


def boundary_quality_reason_code(
    *,
    confirm_status: str | None,
    end_by: str | None,
    boundary_refined: bool,
    start_confidence: float | None = None,
    end_confidence: float | None = None,
    start_delta: float | None = None,
    end_delta: float | None = None,
    precise_delta_sec: float = DEFAULT_PRECISE_BOUNDARY_DELTA_SEC,
    source_profile: str | None = None,
    broadcast_audit: str | None = None,
    broadcast_audit_reason: str | None = None,
) -> str:
    """Return a stable machine-readable explanation for the quality grade."""
    status = str(confirm_status or "").strip().lower()
    boundary_end = str(end_by or "").strip().lower()
    is_broadcast = str(source_profile or "").strip().lower() == "broadcast"
    audit = str(broadcast_audit or "").strip().lower()
    reason = str(broadcast_audit_reason or "").strip().lower()
    if is_broadcast and (
        audit == "pending_no_exclusion" or reason in {"none", "reason_none"}
    ):
        return "broadcast_no_exclusion_evidence"
    if status != "vision_confirmed":
        return "confirm_status_not_vision_confirmed"
    if boundary_end in {"next_combat", "open_tail"}:
        return f"end_boundary_{boundary_end}"
    if is_broadcast:
        if audit and audit != "passed":
            return f"broadcast_audit_{audit}"
        if reason in {"none", "reason_none"}:
            return "broadcast_no_exclusion_evidence"
        if any(value is None for value in (
            start_confidence,
            end_confidence,
            start_delta,
            end_delta,
        )):
            return "missing_bidirectional_boundary_evidence"
    if any(delta is not None and float(delta) < 0.0 for delta in (start_delta, end_delta)):
        return "negative_boundary_delta"
    limit = BROADCAST_PRECISE_BOUNDARY_DELTA_SEC if is_broadcast else precise_delta_sec
    if start_delta is not None and float(start_delta) > max(0.0, float(limit)):
        return "start_delta_exceeds_tolerance"
    if not (
        is_broadcast
        and boundary_end == "broadcast_exclusion"
        and audit == "passed"
    ) and end_delta is not None and float(end_delta) > max(0.0, float(limit)):
        return "end_delta_exceeds_tolerance"
    if not boundary_refined:
        return "boundary_refinement_incomplete"
    if any(
        value is not None and not 0.0 <= float(value) <= 1.0
        for value in (start_confidence, end_confidence)
    ):
        return "boundary_confidence_out_of_range"
    if any(value is not None and float(value) < 0.8 for value in (start_confidence, end_confidence)):
        return "boundary_confidence_below_threshold"
    if any(delta is not None for delta in (start_delta, end_delta)) and any(
        delta is None for delta in (start_delta, end_delta)
    ):
        return "partial_boundary_delta_evidence"
    return "ok"


def _set_boundary_quality(round_dict: dict[str, Any]) -> str:
    """Convenience helper to classify and apply boundary_quality to a round dictionary."""
    quality = classify_boundary_quality(
        confirm_status=round_dict.get("confirm_status"),
        end_by=round_dict.get("end_by"),
        boundary_refined=bool(round_dict.get("boundary_refined")),
        start_confidence=round_dict.get("start_confidence"),
        end_confidence=round_dict.get("end_confidence"),
        start_delta=round_dict.get("start_delta"),
        end_delta=round_dict.get("end_delta"),
        source_profile=round_dict.get("source_profile"),
        broadcast_audit=round_dict.get("broadcast_audit"),
        broadcast_audit_reason=round_dict.get("broadcast_audit_reason"),
    )
    round_dict["boundary_quality"] = quality
    round_dict["boundary_review_required"] = (quality != "precise")
    return quality



@dataclass(slots=True)
class FinalizationJob:
    """可序列化的收尾任务状态。"""

    job_id: str
    room_id: str
    recording_id: str
    source_path: str
    final_duration: float
    valorant_profile: str = "pov"
    phase: str = "pending"
    scan_cursor: float = 0.0
    coverage_ranges: list[tuple[float, float]] = field(default_factory=list)
    scan_attempts: dict[str, int] = field(default_factory=dict)
    failed_ranges: list[dict[str, Any]] = field(default_factory=list)
    candidate_count: int = 0
    final_round_count: int = 0
    last_error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    pending_candidates: list[dict[str, Any]] = field(default_factory=list)
    # Accepted/manual-review results are kept in a durable delivery queue until
    # the main analysis loop has merged them into its authoritative result set.
    # This is deliberately separate from pending_candidates: an accepted result
    # must not disappear merely because a later audit candidate timed out.
    refine_result_queue: list[dict[str, Any]] = field(default_factory=list)
    # Schema v3: durable terminal projections. ``refine_result_queue`` is the
    # live delivery buffer (drained after merge); accepted/rejected candidates
    # remain here as the authoritative state projection across a crash/restart.
    accepted_candidates: list[dict[str, Any]] = field(default_factory=list)
    rejected_candidates: list[dict[str, Any]] = field(default_factory=list)
    # O(1) delivery-key index for enqueue_refine_result; rebuilt lazily if
    # callers assign refine_result_queue directly.
    _seen_refine_keys: set[str] = field(
        default_factory=set, init=False, repr=False, compare=False,
    )
    _refine_index_source_id: int = field(
        default=0, init=False, repr=False, compare=False,
    )
    _refine_index_len: int = field(
        default=0, init=False, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        # Enforce bounds on resume/deserialization so long sessions stay bounded.
        if len(self.accepted_candidates) > MAX_COMPLETED_CANDIDATES:
            del self.accepted_candidates[: len(self.accepted_candidates) - PRUNE_COMPLETED_TO]
        if len(self.rejected_candidates) > MAX_COMPLETED_CANDIDATES:
            del self.rejected_candidates[: len(self.rejected_candidates) - PRUNE_COMPLETED_TO]
        if len(self.pending_candidates) > MAX_PENDING_CANDIDATES:
            self.pending_candidates = self.pending_candidates[-MAX_PENDING_CANDIDATES:]
        if len(self.failed_ranges) > MAX_FAILED_RANGES:
            self.failed_ranges = self.failed_ranges[-MAX_FAILED_RANGES:]
        if len(self.scan_attempts) > MAX_SCAN_ATTEMPTS:
            overflow = len(self.scan_attempts) - MAX_SCAN_ATTEMPTS
            for key in list(self.scan_attempts)[:overflow]:
                self.scan_attempts.pop(key, None)
        if len(self.refine_result_queue) > MAX_REFINE_RESULT_QUEUE:
            del self.refine_result_queue[: len(self.refine_result_queue) - PRUNE_COMPLETED_TO]
        self._rebuild_refine_index()

    def _rebuild_refine_index(self) -> None:
        queue = self.refine_result_queue
        keys: set[str] = set()
        for item in queue:
            if isinstance(item, dict):
                key = str(item.get("delivery_key") or "")
                if key:
                    keys.add(key)
        self._seen_refine_keys = keys
        self._refine_index_source_id = id(queue)
        self._refine_index_len = len(queue)

    def _ensure_refine_index(self) -> None:
        queue = self.refine_result_queue
        if (
            self._refine_index_source_id != id(queue)
            or self._refine_index_len != len(queue)
        ):
            self._rebuild_refine_index()

    @classmethod
    def create(
        cls,
        *,
        job_id: str,
        room_id: str,
        recording_id: str,
        source_path: str,
        final_duration: float,
        valorant_profile: str = "pov",
    ) -> FinalizationJob:
        return cls(
            job_id=str(job_id),
            room_id=str(room_id),
            recording_id=str(recording_id),
            source_path=str(source_path),
            final_duration=max(0.0, float(final_duration)),
            valorant_profile=str(valorant_profile or "pov"),
        )

    def add_coverage(self, start: float, end: float) -> None:
        """登记成功完成的扫描范围，并移除已完全修复的失败窗口。"""
        self.coverage_ranges = merge_ranges([*self.coverage_ranges, (start, end)])
        self.scan_cursor = max(self.scan_cursor, float(end))
        active_failures: list[dict[str, Any]] = []
        for failure in self.failed_ranges:
            try:
                remaining = uncovered_ranges(
                    self.coverage_ranges,
                    float(failure["start"]),
                    float(failure["end"]),
                )
            except (KeyError, TypeError, ValueError):
                remaining = [(0.0, 1.0)]
            if remaining:
                active_failures.append(failure)
        self.failed_ranges = active_failures
        self.updated_at = time.time()

    def add_failure(
        self,
        start: float,
        end: float,
        error: str,
        *,
        attempt: int | None = None,
    ) -> None:
        """记录失败窗口，但不推进覆盖游标。"""
        key = _range_key(start, end)
        current_attempt = int(self.scan_attempts.get(key, 0) or 0) + 1
        self.scan_attempts[key] = max(current_attempt, int(attempt or 0))
        self.failed_ranges.append(
            {
                "start": float(start),
                "end": float(end),
                "error": str(error),
                "attempt": self.scan_attempts[key],
                "updated_at": time.time(),
            }
        )
        if len(self.failed_ranges) > MAX_FAILED_RANGES:
            del self.failed_ranges[: len(self.failed_ranges) - MAX_FAILED_RANGES]
        if len(self.scan_attempts) > MAX_SCAN_ATTEMPTS:
            overflow = len(self.scan_attempts) - MAX_SCAN_ATTEMPTS
            for old_key in list(self.scan_attempts)[:overflow]:
                self.scan_attempts.pop(old_key, None)
        self.last_error = str(error)
        self.updated_at = time.time()

    def update_pending_candidates(self, candidates: Iterable[dict[str, Any]]) -> None:
        """更新持久化的待审/候选回合列表（按 start 去重合并），防止收尾重试或异常退出时候选丢失。"""
        merged: dict[float, dict[str, Any]] = {}
        for item in self.pending_candidates:
            if isinstance(item, dict) and "start" in item:
                try:
                    merged[round(float(item["start"]), 3)] = dict(item)
                except (TypeError, ValueError):
                    continue
        for cand in candidates:
            if isinstance(cand, dict) and "start" in cand:
                try:
                    merged[round(float(cand["start"]), 3)] = dict(cand)
                except (TypeError, ValueError):
                    continue
        self.pending_candidates = list(merged.values())
        if len(self.pending_candidates) > MAX_PENDING_CANDIDATES:
            self.pending_candidates = self.pending_candidates[-MAX_PENDING_CANDIDATES:]
        self.candidate_count = max(self.candidate_count, len(self.pending_candidates))
        self.updated_at = time.time()

    def replace_pending_candidates(self, candidates: Iterable[dict[str, Any]]) -> None:
        """Replace the current recoverable queue while keeping total count."""
        historical_count = int(self.candidate_count or 0)
        self.pending_candidates = []
        self.update_pending_candidates(candidates)
        self.candidate_count = max(historical_count, self.candidate_count)

    def enqueue_refine_result(
        self,
        candidate: dict[str, Any],
        delivery_key: str,
        *,
        outcome: str = "accepted",
    ) -> bool:
        """Append one idempotent refine result to the durable delivery queue."""
        key = str(delivery_key or "").strip()
        if not key or not isinstance(candidate, dict):
            return False
        self._ensure_refine_index()
        if key in self._seen_refine_keys:
            return False
        self.refine_result_queue.append(
            {
                "delivery_key": key,
                "outcome": str(outcome or "accepted"),
                "candidate": dict(candidate),
            }
        )
        self._seen_refine_keys.add(key)
        if len(self.refine_result_queue) > MAX_REFINE_RESULT_QUEUE:
            del self.refine_result_queue[: len(self.refine_result_queue) - PRUNE_COMPLETED_TO]
            self._rebuild_refine_index()
        else:
            self._refine_index_len = len(self.refine_result_queue)
        self.updated_at = time.time()
        return True

    @staticmethod
    def _terminal_key(candidate: dict[str, Any]) -> str:
        """Return the stable round identity used by accepted/rejected projections."""
        key = str(candidate.get("round_key") or "").strip()
        if key:
            return key
        try:
            start = float(candidate.get("start", 0.0) or 0.0)
        except (TypeError, ValueError):
            return ""
        return f"round-{int(round(start / 10.0)):06d}"

    def record_terminal_candidate(
        self,
        candidate: dict[str, Any],
        outcome: str,
    ) -> bool:
        """Persist one terminal candidate into the accepted or rejected projection."""
        if not isinstance(candidate, dict):
            return False
        normalized = str(outcome or "").strip().lower()
        if normalized not in {"accepted", "manual_review", "rejected"}:
            return False
        target = (
            self.accepted_candidates
            if normalized in {"accepted", "manual_review"}
            else self.rejected_candidates
        )
        key = self._terminal_key(candidate)
        for index, item in enumerate(target):
            if isinstance(item, dict) and key and self._terminal_key(item) == key:
                target[index] = dict(candidate)
                self.updated_at = time.time()
                return True
        target.append(dict(candidate))
        if len(target) > MAX_COMPLETED_CANDIDATES:
            del target[:PRUNE_COMPLETED_TO]
        self.updated_at = time.time()
        return True

    def ack_refine_results(self, delivery_keys: Iterable[str]) -> int:
        """Remove results successfully consumed by the main loop."""
        keys = {str(key) for key in delivery_keys if str(key).strip()}
        if not keys:
            return 0
        before = len(self.refine_result_queue)
        self.refine_result_queue = [
            item
            for item in self.refine_result_queue
            if not isinstance(item, dict)
            or str(item.get("delivery_key") or "") not in keys
        ]
        removed = before - len(self.refine_result_queue)
        if removed:
            self._rebuild_refine_index()
            self.updated_at = time.time()
        return removed

    def is_fully_covered(self, *, epsilon: float = DEFAULT_COVERAGE_EPSILON_SEC) -> bool:
        """判断 coverage 是否覆盖到最终文件尾。"""
        return not uncovered_ranges(
            self.coverage_ranges,
            0.0,
            self.final_duration,
            epsilon=max(0.0, float(epsilon)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": FINALIZATION_SCHEMA_VERSION,
            "job_id": self.job_id,
            "room_id": self.room_id,
            "recording_id": self.recording_id,
            "source_path": self.source_path,
            "final_duration": self.final_duration,
            "valorant_profile": self.valorant_profile,
            "phase": self.phase,
            "scan_cursor": self.scan_cursor,
            "coverage_ranges": [list(item) for item in self.coverage_ranges],
            "scan_attempts": dict(self.scan_attempts),
            "failed_ranges": [dict(item) for item in self.failed_ranges],
            "candidate_count": self.candidate_count,
            "final_round_count": self.final_round_count,
            "last_error": self.last_error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pending_candidates": [
                dict(item) for item in self.pending_candidates if isinstance(item, dict)
            ],
            "refine_result_queue": [
                dict(item)
                for item in self.refine_result_queue
                if isinstance(item, dict)
            ],
            "accepted_candidates": [
                dict(item) for item in self.accepted_candidates if isinstance(item, dict)
            ],
            "rejected_candidates": [
                dict(item) for item in self.rejected_candidates if isinstance(item, dict)
            ],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> FinalizationJob:
        if not isinstance(payload, dict):
            raise ValueError("finalization job payload must be a mapping")
        ranges = payload.get("coverage_ranges") or []
        parsed_ranges: list[tuple[float, float]] = []
        for item in ranges:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                parsed_ranges.append((float(item[0]), float(item[1])))
        return cls(
            job_id=str(payload.get("job_id") or ""),
            room_id=str(payload.get("room_id") or ""),
            recording_id=str(payload.get("recording_id") or ""),
            source_path=str(payload.get("source_path") or ""),
            final_duration=max(0.0, float(payload.get("final_duration", 0.0) or 0.0)),
            valorant_profile=str(payload.get("valorant_profile") or "pov"),
            phase=str(payload.get("phase") or "pending"),
            scan_cursor=max(0.0, float(payload.get("scan_cursor", 0.0) or 0.0)),
            coverage_ranges=merge_ranges(parsed_ranges),
            scan_attempts={
                str(key): int(value or 0)
                for key, value in (payload.get("scan_attempts") or {}).items()
            },
            failed_ranges=[
                dict(item)
                for item in (payload.get("failed_ranges") or [])
                if isinstance(item, dict)
            ],
            candidate_count=int(payload.get("candidate_count", 0) or 0),
            final_round_count=int(payload.get("final_round_count", 0) or 0),
            last_error=str(payload.get("last_error") or ""),
            created_at=float(payload.get("created_at", time.time()) or time.time()),
            updated_at=float(payload.get("updated_at", time.time()) or time.time()),
            pending_candidates=[
                dict(item)
                for item in (payload.get("pending_candidates") or [])
                if isinstance(item, dict)
            ],
            refine_result_queue=[
                dict(item)
                for item in (payload.get("refine_result_queue") or [])
                if isinstance(item, dict)
            ],
            accepted_candidates=[
                dict(item)
                for item in (payload.get("accepted_candidates") or [])
                if isinstance(item, dict)
            ],
            rejected_candidates=[
                dict(item)
                for item in (payload.get("rejected_candidates") or [])
                if isinstance(item, dict)
            ],
        )


def _range_key(start: float, end: float) -> str:
    return f"{float(start):.3f}:{float(end):.3f}"


def ocr_fsm_has_open_round(fsm: Any) -> bool:
    """判断 OCR 相位 FSM 是否携带未闭合的活跃回合（COMBAT / SETTLE）。"""
    if fsm is None:
        return False
    raw_state = getattr(fsm, "_state", None)
    if raw_state is None:
        raw_state = getattr(fsm, "state", None)
    if raw_state is not None:
        token = str(
            getattr(raw_state, "name", None)
            or getattr(raw_state, "value", None)
            or raw_state
        ).strip().lower()
        return token in ("combat", "settle")
    combat_start = getattr(fsm, "_combat_start", None)
    if combat_start is None:
        combat_start = getattr(fsm, "combat_start", None)
    return combat_start is not None


def prepare_ocr_runtime_for_finalize_tail(
    state: dict[str, Any] | None,
    fin_start: float,
    fin_end: float,
) -> bool:
    """收尾尾窗开始前整理 OCR 运行态。

    若本次 `finalize_tail` 紧接上一段实时增量游标（连续尾窗）且 FSM 仍处于
    COMBAT/SETTLE 携带未闭合活跃回合，则保留 FSM、游标、交战锚点与计时器
    状态，避免把已处理帧重复喂入，也避免把跨尾窗的活跃回合静默清零。
    否则按原有非连续/空闲语义重置，使重叠区间可以重新确认。
    返回是否保留了连续活跃 FSM。
    """
    if not isinstance(state, dict):
        return False
    rs = state.get("ocr_runtime_state")
    if not isinstance(rs, dict):
        return False
    try:
        start_val = float(fin_start)
        end_val = float(fin_end)
    except (TypeError, ValueError):
        return False

    last_ts = rs.get("last_processed_ts")
    last_ts_val: float | None = (
        float(last_ts)
        if isinstance(last_ts, (int, float)) and not isinstance(last_ts, bool)
        else None
    )
    cursor_contiguous = (
        last_ts_val is not None
        and (start_val - 1.0) <= last_ts_val <= (end_val + 1.0)
    )
    if cursor_contiguous and last_ts_val is not None and ocr_fsm_has_open_round(rs.get("ocr_fsm")):
        return True

    rs["last_processed_ts"] = start_val
    rs.pop("combat_anchor", None)
    rs.pop("combat_cand_ts", None)
    rs.pop("last_timer", None)
    rs.pop("last_timer_ts", None)
    rs.pop("last_raw_timer", None)
    rs.pop("last_raw_ts", None)
    rs.pop("ocr_fsm", None)
    return False


__all__ = [
    "BROADCAST_PRECISE_BOUNDARY_DELTA_SEC",
    "DEFAULT_COVERAGE_EPSILON_SEC",
    "DEFAULT_FULL_RESCAN_LAG_SEC",
    "DEFAULT_PRECISE_BOUNDARY_DELTA_SEC",
    "FINALIZATION_SCHEMA_VERSION",
    "FinalizationJob",
    "boundary_quality_reason_code",
    "classify_boundary_quality",
    "finalization_requires_full_rescan",
    "merge_ranges",
    "ocr_fsm_has_open_round",
    "prepare_ocr_runtime_for_finalize_tail",
    "uncovered_ranges",
]
