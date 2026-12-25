"""Regression tests for AI analyzer reliability fixes (RISK-010/011/012)."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

import lsc.analyzer.ocr_accel as ocr_accel
import lsc.analyzer.ocr_detector as ocr_detector
import lsc.analyzer.valorant_broadcast as valorant_broadcast
import lsc.analyzer.valorant_frame_classifier as frame_classifier
import lsc.analyzer.valorant_ocr_rounds as ocr_rounds
from lsc.analyzer.frame_provider import FrameProvider
from lsc.analyzer.valorant_ocr_rounds import (
    FrameExtractionTruncatedError,
    extract_frames_cancellable,
)

# ── RISK-010: truncated / non-zero exit partial frame extraction ──────────────


class _FakeProc:
    def __init__(
        self,
        cmd: list[str],
        stdout_bytes: bytes,
        stderr_bytes: bytes,
        returncode: int,
    ) -> None:
        self.cmd = cmd
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO(stderr_bytes)
        self.returncode = returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


def _install_fake_extract_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    frame_count: int,
    stderr_text: str,
    returncode: int,
    hwaccel_args: list[str],
) -> list[list[str]]:
    monkeypatch.setattr(ocr_rounds, "_HYBRID_EXTRACT_MAX_WIDTH", 4)
    monkeypatch.setattr(
        ocr_rounds,
        "build_hwaccel_vf",
        lambda cpu_vf, **kwargs: ([], cpu_vf),
    )
    monkeypatch.setattr(
        ocr_rounds,
        "ffmpeg_hwaccel_args",
        lambda mode: list(hwaccel_args),
    )
    import lsc.utils.process_launcher as process_launcher

    monkeypatch.setattr(
        process_launcher,
        "prepare_launch",
        lambda path: ({}, 0, None),
    )
    frame_bytes = 4 * 360 * 3
    calls: list[list[str]] = []

    def fake_popen(cmd, **kwargs):
        calls.append(list(cmd))
        if "rawvideo" in cmd:
            stdout_bytes = b"\x00" * (frame_bytes * frame_count)
        else:
            stdout_bytes = b""
        return _FakeProc(cmd, stdout_bytes, stderr_text.encode("utf-8"), returncode)

    monkeypatch.setattr(ocr_rounds.subprocess, "Popen", fake_popen)
    return calls


def test_extract_frames_rc0_decode_error_partial_triggers_fallback_and_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "\n".join(
        [f"[Parsed_showinfo_0] n:{i} pts_time:{i}.000" for i in range(7)]
        + ["[h264] Invalid NAL unit size (123 > 45)", "Error splitting the input into NAL units"]
    )
    calls = _install_fake_extract_env(
        monkeypatch,
        frame_count=7,
        stderr_text=stderr,
        returncode=0,
        hwaccel_args=["-hwaccel", "d3d11va"],
    )

    with pytest.raises(FrameExtractionTruncatedError):
        extract_frames_cancellable(
            "unused.mp4",
            start_sec=0.0,
            end_sec=10.0,
            fps=1.0,
            ffmpeg_path="ffmpeg",
            overlap_sec=0.0,
        )
    # hwaccel attempt first, then CPU software retry; must not accept 7/10 frames.
    assert len(calls) >= 2
    assert any("rawvideo" in cmd for cmd in calls)


def test_extract_frames_nonzero_exit_with_partial_frames_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "\n".join(
        [f"[Parsed_showinfo_0] n:{i} pts_time:{i}.000" for i in range(7)]
    )
    _install_fake_extract_env(
        monkeypatch,
        frame_count=7,
        stderr_text=stderr,
        returncode=1,
        hwaccel_args=[],
    )

    with pytest.raises(FrameExtractionTruncatedError):
        extract_frames_cancellable(
            "unused.mp4",
            start_sec=0.0,
            end_sec=10.0,
            fps=1.0,
            ffmpeg_path="ffmpeg",
            overlap_sec=0.0,
        )


def test_extract_frames_clean_eof_window_still_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "\n".join(
        [f"[Parsed_showinfo_0] n:{i} pts_time:{i}.000" for i in range(3)]
    )
    _install_fake_extract_env(
        monkeypatch,
        frame_count=3,
        stderr_text=stderr,
        returncode=0,
        hwaccel_args=[],
    )

    frames = extract_frames_cancellable(
        "unused.mp4",
        start_sec=0.0,
        end_sec=10.0,
        fps=1.0,
        ffmpeg_path="ffmpeg",
        overlap_sec=0.0,
    )
    assert len(frames) == 3


def test_extract_frames_clean_eof_window_empty_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_extract_env(
        monkeypatch,
        frame_count=0,
        stderr_text="",
        returncode=0,
        hwaccel_args=[],
    )
    frames = extract_frames_cancellable(
        "unused.mp4",
        start_sec=100.0,
        end_sec=110.0,
        fps=1.0,
        ffmpeg_path="ffmpeg",
        overlap_sec=0.0,
    )
    assert frames == []


def test_extract_frames_real_truncated_mp4_raises(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")
    source = tmp_path / "source.mp4"
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=10",
            "-t",
            "10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(source),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=60,
    )
    if proc.returncode != 0 or not source.is_file():
        pytest.skip(f"ffmpeg fixture generation failed: {proc.stderr[-200:]}")
    raw = source.read_bytes()
    truncated = tmp_path / "truncated.mp4"
    truncated.write_bytes(raw[: int(len(raw) * 0.75)])

    with pytest.raises(FrameExtractionTruncatedError):
        extract_frames_cancellable(
            str(truncated),
            start_sec=0.0,
            end_sec=10.0,
            fps=1.0,
            ffmpeg_path=ffmpeg,
            overlap_sec=0.0,
        )


def test_frame_provider_does_not_register_coverage_on_truncated_extraction() -> None:
    calls: list[tuple[float, float]] = []

    def truncated_extractor(video_path, *, start_sec, end_sec, fps, **kwargs):
        calls.append((float(start_sec), float(end_sec)))
        raise FrameExtractionTruncatedError("truncated")

    provider = FrameProvider(max_frames=100)
    frames = provider.get_frames(
        "D:/rec.mp4",
        start_sec=0.0,
        end_sec=10.0,
        fps=1.0,
        extractor=truncated_extractor,
    )
    assert frames == []
    assert provider._coverage == {}

    def good_extractor(video_path, *, start_sec, end_sec, fps, **kwargs):
        calls.append((float(start_sec), float(end_sec)))
        return [(float(ts), f"img-{ts}") for ts in np.arange(start_sec, end_sec + 0.01, 1.0)]

    recovered = provider.get_frames(
        "D:/rec.mp4",
        start_sec=0.0,
        end_sec=10.0,
        fps=1.0,
        extractor=good_extractor,
    )
    assert calls[-1] == (0.0, 10.0)
    assert len(recovered) == 11


# ── RISK-011: OCR DirectML observability, shared classifier sessions ─────────


class _FakeRapidOCR:
    instances: list[_FakeRapidOCR] = []
    dml_raises = False

    def __init__(self, **kwargs) -> None:
        if self.dml_raises and kwargs.get("det_use_dml"):
            raise RuntimeError("DML session init failed")
        self.kwargs = kwargs
        _FakeRapidOCR.instances.append(self)


def test_create_ocr_dml_init_failure_reports_cpu_fallback(monkeypatch) -> None:
    rapidocr = pytest.importorskip("rapidocr_onnxruntime")
    monkeypatch.setattr(rapidocr, "RapidOCR", _FakeRapidOCR)
    _FakeRapidOCR.instances = []
    _FakeRapidOCR.dml_raises = True
    monkeypatch.setattr(
        ocr_accel,
        "_onnx_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    monkeypatch.setattr(ocr_accel, "_is_windows_dml_capable", lambda: True)
    monkeypatch.setattr(ocr_accel, "run_probe_if_needed", lambda mode: "dml")
    ocr_accel._reset_ocr_accel_status()
    try:
        inst = ocr_accel.create_ocr("dml")
        assert isinstance(inst, _FakeRapidOCR)
        assert inst.kwargs == {}
        status = ocr_accel.get_ocr_accel_status()
        assert status["requested_accel"] == "dml"
        assert status["effective_accel"] == "cpu"
        assert status["fallback_active"] is True
        assert status["dml_available"] is True
        assert "DmlExecutionProvider" in status["available_providers"]
        assert status["fallback_reason"]
        assert "DML session init failed" in status["fallback_reason"]
        assert status["fallback_at_mono"] is not None
    finally:
        _FakeRapidOCR.dml_raises = False
        ocr_accel._reset_ocr_accel_status()


def test_create_ocr_dml_unavailable_reports_conflict_reason(monkeypatch) -> None:
    rapidocr = pytest.importorskip("rapidocr_onnxruntime")
    monkeypatch.setattr(rapidocr, "RapidOCR", _FakeRapidOCR)
    _FakeRapidOCR.instances = []
    _FakeRapidOCR.dml_raises = False
    monkeypatch.setattr(ocr_accel, "_onnx_providers", lambda: ["CPUExecutionProvider"])
    monkeypatch.setattr(ocr_accel, "_is_windows_dml_capable", lambda: True)
    monkeypatch.setattr(ocr_accel, "_process_probe", None)
    ocr_accel._reset_ocr_accel_status()
    try:
        ocr_accel.create_ocr("dml")
        status = ocr_accel.get_ocr_accel_status()
        assert status["requested_accel"] == "dml"
        assert status["effective_accel"] == "cpu"
        assert status["fallback_active"] is True
        assert status["dml_available"] is False
        assert "DmlExecutionProvider unavailable" in status["fallback_reason"]
    finally:
        ocr_accel._reset_ocr_accel_status()


def test_room_handler_status_surfaces_ocr_fallback_warning(monkeypatch) -> None:
    rapidocr = pytest.importorskip("rapidocr_onnxruntime")
    monkeypatch.setattr(rapidocr, "RapidOCR", _FakeRapidOCR)
    _FakeRapidOCR.instances = []
    _FakeRapidOCR.dml_raises = True
    monkeypatch.setattr(
        ocr_accel,
        "_onnx_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    monkeypatch.setattr(ocr_accel, "_is_windows_dml_capable", lambda: True)
    monkeypatch.setattr(ocr_accel, "run_probe_if_needed", lambda mode: "dml")
    ocr_accel._reset_ocr_accel_status()
    try:
        ocr_accel.create_ocr("dml")
        import handlers.room_handler as room_handler

        payload = room_handler._build_continuous_status_payload({}, room_id="room-1")
        assert "OCR accel fallback" in str(payload.get("provider_warning"))
        assert "cpu" in str(payload.get("provider_warning"))
        assert payload["ocr_accel_status"]["fallback_active"] is True
        assert payload["ocr_accel_status"]["effective_accel"] == "cpu"
    finally:
        _FakeRapidOCR.dml_raises = False
        ocr_accel._reset_ocr_accel_status()


def test_should_retry_ocr_fallback_after_backoff() -> None:
    ocr_accel._reset_ocr_accel_status()
    try:
        ocr_accel._update_ocr_accel_status(
            fallback_active=True,
            fallback_at_mono=100.0,
        )
        assert ocr_accel.should_retry_ocr_fallback(now_mono=200.0) is False
        assert (
            ocr_accel.should_retry_ocr_fallback(
                now_mono=100.0 + ocr_accel.FALLBACK_RETRY_BACKOFF_SEC + 1.0
            )
            is True
        )
        ocr_accel._update_ocr_accel_status(fallback_active=False)
        assert ocr_accel.should_retry_ocr_fallback(now_mono=9999.0) is False
    finally:
        ocr_accel._reset_ocr_accel_status()


def _write_fake_model_dir(root: Path) -> Path:
    onnx_bytes = b"fake-onnx-model"
    metadata = {
        "model_version": "test-shared",
        "class_names": ["non_game", "buy", "combat", "result", "replay"],
        "input_size": [224, 224],
        "color_order": "RGB",
        "normalize_mean": [0.485, 0.456, 0.406],
        "normalize_std": [0.229, 0.224, 0.225],
        "threshold_version": "v1",
        "sha256": hashlib.sha256(onnx_bytes).hexdigest(),
        "dataset_version": "test",
        "thresholds": {"stable_prob": 0.55, "high_prob": 0.8},
    }
    (root / "valorant_phase_v1.onnx").write_bytes(onnx_bytes)
    (root / "valorant_phase_v1.json").write_text(
        json.dumps(metadata),
        encoding="utf-8",
    )
    return root


def test_classifier_shares_ort_session_across_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    onnxruntime = pytest.importorskip("onnxruntime")
    model_dir = _write_fake_model_dir(tmp_path)
    created: list[tuple[str, tuple[str, ...]]] = []

    class _FakeSession:
        def __init__(self, path: str, providers: list[str] | None = None) -> None:
            created.append((str(path), tuple(providers or ())))

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

    monkeypatch.setattr(onnxruntime, "InferenceSession", _FakeSession)
    monkeypatch.setattr(frame_classifier, "list_accel_candidates", lambda: ["cpu"])

    first = frame_classifier.ValorantFrameClassifier(model_dir)
    second = frame_classifier.ValorantFrameClassifier(model_dir)
    first.load()
    second.load()

    assert len(created) == 1
    assert first._session is second._session
    assert first._inference_lock is second._inference_lock
    assert first.provider == "CPUExecutionProvider"
    assert first.model_version == "test-shared"

    key = (str((model_dir / "valorant_phase_v1.onnx").resolve()), ("cpu",))
    assert key in frame_classifier._session_cache
    first.close()
    assert key in frame_classifier._session_cache
    assert second._session is not None
    second.close()
    assert key not in frame_classifier._session_cache
    # close() must be idempotent.
    second.close()


def test_invalidate_ocr_clears_instance_and_collects(monkeypatch) -> None:
    monkeypatch.setattr(ocr_detector, "_ocr_instance", object())
    collected: list[int] = []
    monkeypatch.setattr(ocr_detector.gc, "collect", lambda: collected.append(1) or 0)
    ocr_detector.invalidate_ocr()
    assert ocr_detector._ocr_instance is None
    assert collected == [1]


# ── RISK-012: runtime memory bounds ──────────────────────────────────────────


def test_evict_finalized_audit_cache_entries_and_cap() -> None:
    cache: dict = {
        valorant_broadcast._SPLIT_FAMILY_CACHE_KEY: {},
        valorant_broadcast._FINALIZED_SPANS_CACHE_KEY: [[0.0, 10.0]],
    }
    cache["done-1"] = {"completed": True, "samples": []}
    cache["pending-1"] = {"samples": [(1.0, "combat", 0.9)]}
    valorant_broadcast._evict_finalized_audit_cache_entries(cache)
    assert "done-1" not in cache
    assert "pending-1" in cache
    assert valorant_broadcast._SPLIT_FAMILY_CACHE_KEY in cache
    assert valorant_broadcast._FINALIZED_SPANS_CACHE_KEY in cache

    cap = valorant_broadcast.BROADCAST_AUDIT_CACHE_MAX_ENTRIES
    for index in range(cap + 10):
        cache[f"extra-{index}"] = {"samples": []}
    valorant_broadcast._evict_finalized_audit_cache_entries(cache)
    assert len(cache) <= cap
    assert valorant_broadcast._SPLIT_FAMILY_CACHE_KEY in cache
    assert valorant_broadcast._FINALIZED_SPANS_CACHE_KEY in cache
    assert "extra-0" not in cache
    assert f"extra-{cap + 9}" in cache


class _PixelLabelClassifier:
    thresholds = {"stable_prob": 0.55}
    model_version = "test"
    provider = "cpu"

    def load(self) -> None:
        return None

    def predict_batch(self, images):
        rows = []
        for image in images:
            ts = float(image[0, 0, 0]) / 10.0
            row = np.full(5, 0.01, dtype=np.float32)
            row[2 if ts < 20.0 else 4] = 0.97
            rows.append(row)
        return np.asarray(rows, dtype=np.float32)


def _install_broadcast_fakes(monkeypatch) -> None:
    def fake_extract(*args, **kwargs):
        start = float(kwargs["start_sec"])
        end = float(kwargs["end_sec"])
        fps = float(kwargs.get("fps", 1.0))
        frames = []
        for ts in np.arange(start, end + 0.01, 1.0 / fps):
            value = int(round(float(ts) * 10)) % 255
            frames.append((float(ts), np.full((8, 8, 3), value, dtype=np.uint8)))
        return frames

    monkeypatch.setattr(ocr_rounds, "extract_frames_cancellable", fake_extract)
    monkeypatch.setattr(ocr_rounds, "_read_top_anchors", lambda image: (None, None, None))


def test_broadcast_audit_evicts_finalized_candidate_after_delivery(monkeypatch) -> None:
    _install_broadcast_fakes(monkeypatch)
    cache: dict = {}
    outcomes = valorant_broadcast.audit_broadcast_rounds_with_outcomes(
        [
            {
                "round_key": "round-evict",
                "start": 0.0,
                "end": 30.0,
                "start_delta": 0.2,
                "start_confidence": 0.95,
                "end_by": "next_combat",
            }
        ],
        "unused.mp4",
        classifier=_PixelLabelClassifier(),
        finalize=True,
        audit_cache=cache,
    )
    assert outcomes and outcomes[0].status == "accepted", outcomes
    assert "round-evict" not in cache
    assert valorant_broadcast._FINALIZED_SPANS_CACHE_KEY in cache


class _CountingCacheItem(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.samples_assignments = 0

    def __setitem__(self, key, value) -> None:
        if key == "samples":
            self.samples_assignments += 1
        super().__setitem__(key, value)


class _CombatOnlyClassifier:
    thresholds = {"stable_prob": 0.55}
    model_version = "test"
    provider = "cpu"

    def load(self) -> None:
        return None

    def predict_batch(self, images):
        rows = np.full((len(images), 5), 0.01, dtype=np.float32)
        rows[:, 2] = 0.97
        return rows


def test_broadcast_micro_step_appends_samples_incrementally(monkeypatch) -> None:
    _install_broadcast_fakes(monkeypatch)
    cache_item = _CountingCacheItem(
        samples=[],
        timer_samples=[],
        freeze_samples=[],
        scanned_end=0.0,
    )
    cache = {"round-inc": cache_item}
    outcomes = valorant_broadcast.audit_broadcast_rounds_with_outcomes(
        [
            {
                "round_key": "round-inc",
                "start": 0.0,
                "end": 10.0,
                "start_delta": 0.2,
                "start_confidence": 0.95,
                "end_by": "next_combat",
            }
        ],
        "unused.mp4",
        classifier=_CombatOnlyClassifier(),
        available_end=200.0,
        audit_cache=cache,
        max_media_step_sec=8.0,
    )
    assert outcomes and outcomes[0].status == "pending"
    assert len(cache_item["samples"]) == 9
    # New implementation assigns the list once before the loop and once after
    # dedupe; the old per-frame list(samples) copy would assign ~9 times.
    assert cache_item.samples_assignments <= 3


def test_finalization_job_enqueue_refine_result_uses_o1_index_and_bounds() -> None:
    from continuous_finalization import MAX_REFINE_RESULT_QUEUE, FinalizationJob

    job = FinalizationJob.create(
        job_id="job-index",
        room_id="room-r",
        recording_id="rec-r",
        source_path="D:/rec-r.mp4",
        final_duration=1000.0,
    )
    for index in range(MAX_REFINE_RESULT_QUEUE):
        assert job.enqueue_refine_result(
            {"start": float(index), "round_key": f"r{index}"},
            f"key-{index}",
        ) is True
    assert len(job.refine_result_queue) == MAX_REFINE_RESULT_QUEUE
    assert "key-511" in job._seen_refine_keys
    assert job.enqueue_refine_result(
        {"start": 511.0, "round_key": "r511"},
        "key-511",
    ) is False

    assert job.enqueue_refine_result({"start": 512.0}, "key-512") is True
    assert len(job.refine_result_queue) <= MAX_REFINE_RESULT_QUEUE
    assert len(job._seen_refine_keys) == len(job.refine_result_queue)

    last_key = str(job.refine_result_queue[-1]["delivery_key"])
    assert job.ack_refine_results([last_key]) == 1
    assert last_key not in job._seen_refine_keys
    assert job.enqueue_refine_result({"start": 999.0}, last_key) is True

    # Direct assignment (used by room_handler persistence) must resync index.
    job.refine_result_queue = [
        {"delivery_key": "direct", "outcome": "accepted", "candidate": {}},
    ]
    assert job.enqueue_refine_result({"start": 1.0}, "direct") is False
    assert job.enqueue_refine_result({"start": 2.0}, "other") is True


def test_finalization_job_bounds_long_run_queues() -> None:
    from continuous_finalization import (
        MAX_COMPLETED_CANDIDATES,
        MAX_FAILED_RANGES,
        MAX_PENDING_CANDIDATES,
        MAX_SCAN_ATTEMPTS,
        FinalizationJob,
    )

    job = FinalizationJob.create(
        job_id="job-bounds",
        room_id="room-r",
        recording_id="rec-r",
        source_path="D:/rec-r.mp4",
        final_duration=10000.0,
    )
    job.update_pending_candidates(
        [
            {"start": float(index), "end": float(index) + 1.0, "round_key": f"p{index}"}
            for index in range(MAX_PENDING_CANDIDATES + 80)
        ]
    )
    assert len(job.pending_candidates) <= MAX_PENDING_CANDIDATES

    for index in range(MAX_COMPLETED_CANDIDATES + 100):
        job.record_terminal_candidate(
            {"start": float(index), "end": float(index) + 1.0, "round_key": f"a{index}"},
            "accepted",
        )
        job.record_terminal_candidate(
            {"start": float(index), "end": float(index) + 1.0, "round_key": f"j{index}"},
            "rejected",
        )
    assert len(job.accepted_candidates) <= MAX_COMPLETED_CANDIDATES
    assert len(job.rejected_candidates) <= MAX_COMPLETED_CANDIDATES

    for index in range(MAX_FAILED_RANGES + 60):
        job.add_failure(float(index), float(index) + 1.0, "err")
    assert len(job.failed_ranges) <= MAX_FAILED_RANGES
    assert len(job.scan_attempts) <= MAX_SCAN_ATTEMPTS

    payload = job.to_dict()
    payload["accepted_candidates"] = [
        {"start": float(index), "round_key": f"restored-{index}"}
        for index in range(MAX_COMPLETED_CANDIDATES + 50)
    ]
    restored = FinalizationJob.from_dict(payload)
    assert len(restored.accepted_candidates) <= MAX_COMPLETED_CANDIDATES


def test_finalization_job_from_dict_restores_refine_dedupe_index() -> None:
    from continuous_finalization import FinalizationJob

    job = FinalizationJob.create(
        job_id="job-restore",
        room_id="room-r",
        recording_id="rec-r",
        source_path="D:/rec-r.mp4",
        final_duration=100.0,
    )
    assert job.enqueue_refine_result({"start": 10.0}, "delivery-1") is True
    restored = FinalizationJob.from_dict(job.to_dict())
    assert "delivery-1" in restored._seen_refine_keys
    assert restored.enqueue_refine_result({"start": 10.0}, "delivery-1") is False
