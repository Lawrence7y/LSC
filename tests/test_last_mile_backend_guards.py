"""Last-mile parity and bundled FFmpeg path regressions."""
from __future__ import annotations

from itertools import product
from pathlib import Path

import pytest

from lsc import config
from lsc.exporter.jianying_draft import clip_allowed_for_draft

_CLIP_EXPORT_POLICY = (
    Path(__file__).parents[1] / "lsc-electron" / "src" / "utils" / "clipExportPolicy.ts"
).read_text(encoding="utf-8")


def _frontend_broadcast_rule(
    *, status: str | None, audit: str, end_finalized: bool,
) -> bool:
    """Test oracle copied from clipExportPolicy.ts's documented gate rules."""
    if status in {"rejected", "queued", "exporting"} or audit.lower().startswith("rejected"):
        return False
    if status == "user_confirmed":
        return True
    if status in {"pending", "refining", "vision_confirmed"} and end_finalized:
        return True
    if status != "vision_confirmed":
        return False
    return audit.lower() == "passed"


def test_backend_broadcast_draft_gate_matches_frontend_status_finality_and_audit_matrix():
    # These source assertions tie the matrix below to canExportClip's contract,
    # including queued/exporting suppression and finalized pending/refining.
    assert "clip.export_status === 'queued' || clip.export_status === 'exporting'" in _CLIP_EXPORT_POLICY
    assert "status === 'pending' || status === 'refining' || status === 'vision_confirmed'" in _CLIP_EXPORT_POLICY
    assert "status === 'user_confirmed'" in _CLIP_EXPORT_POLICY
    assert "if (audit !== 'passed') return false" in _CLIP_EXPORT_POLICY

    statuses = (
        None, "", "pending", "user_confirmed", "ocr_confirmed", "vision_confirmed",
        "audio_pending", "refining", "queued", "exporting", "rejected", "unknown",
    )
    audits = ("passed", "pending_lookahead", "pending_no_exclusion", "rejected_no_stable_combat")
    for status, audit, end_finalized in product(statuses, audits, (False, True)):
        is_authoritative = end_finalized and audit == "passed"
        clip = {
            "source_profile": "broadcast",
            "confirm_status": status,
            "broadcast_audit": audit,
            "end_quality": "precise" if is_authoritative else "coarse",
            "end_review_required": False,
            "duration_anomaly": False,
            "end_by": "broadcast_exclusion" if is_authoritative else "next_prep",
            "broadcast_review_required": False,
            "boundary_review_required": False,
            "export_status": status if status in {"queued", "exporting"} else None,
        }
        expected = _frontend_broadcast_rule(
            status=status, audit=audit, end_finalized=is_authoritative,
        )
        assert clip_allowed_for_draft(clip) is expected, (status, audit, end_finalized)


@pytest.mark.parametrize("name", ["ffmpeg", "ffprobe"])
def test_bundled_ffmpeg_executable_is_used_when_present(tmp_path: Path, monkeypatch, name: str):
    bundled_dir = tmp_path / "bundle"
    bundled_dir.mkdir()
    executable = bundled_dir / f"{name}.exe"
    executable.write_bytes(b"stub")
    monkeypatch.setenv("LSC_BUNDLED_FFMPEG_DIR", str(bundled_dir))
    monkeypatch.setattr(config.os, "name", "nt")
    monkeypatch.setattr(config.shutil, "which", lambda _name: pytest.fail("unexpected PATH fallback"))

    assert config._find_executable(name) == str(executable)


@pytest.mark.parametrize("name", ["ffmpeg", "ffprobe"])
def test_missing_bundled_ffmpeg_executable_falls_back_to_path(tmp_path: Path, monkeypatch, name: str):
    bundled_dir = tmp_path / "thin-bundle"
    bundled_dir.mkdir()
    fallback = f"C:/tools/{name}.exe"
    monkeypatch.setenv("LSC_BUNDLED_FFMPEG_DIR", str(bundled_dir))
    monkeypatch.setattr(config.os, "name", "nt")
    monkeypatch.setattr(config.shutil, "which", lambda requested: fallback if requested == name else None)

    assert config._find_executable(name) == fallback


def test_missing_bundled_ffmpeg_executable_returns_empty_when_path_lookup_fails(
    tmp_path: Path, monkeypatch,
):
    bundled_dir = tmp_path / "thin-bundle"
    bundled_dir.mkdir()
    monkeypatch.setenv("LSC_BUNDLED_FFMPEG_DIR", str(bundled_dir))
    monkeypatch.setattr(config.os, "name", "nt")
    monkeypatch.setattr(config.shutil, "which", lambda _name: None)

    assert config._find_executable("ffmpeg") == ""
