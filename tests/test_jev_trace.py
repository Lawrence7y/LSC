"""Jev 结构化 Trace / 脱敏 / 检查逻辑测试（不发真实网络请求）。"""
from __future__ import annotations

import copy
import json
import os

from lsc.analyzer import jev_judge as J
from lsc.analyzer import jev_trace as T

GOOD_BODY = {
    "model": "jev-test-1.0",
    "answers": {
        "worth_clipping": {"type": "noul", "noul": 0.91},
        "excitement": {"type": "score", "score": 2.86, "confidence": 0.86},
        "tag": {"type": "choice", "choice": "clutch"},
    },
    "usage": {"input_tokens": 414, "output_tokens": 77},
}


def _transport(body=None, status=200, error=""):
    def _fn(payload, *, api_key, timeout):
        if error:
            return J._HttpOutcome(None, status, error)
        return J._HttpOutcome(copy.deepcopy(body or GOOD_BODY), status, "")

    return _fn


def test_redact_trace_text_removes_tokens_and_pii():
    token = "b" * 28
    text = (
        f"Authorization: Bearer {token}; email alice@example.com; "
        "phone 13800138000; C:\\Users\\Alice\\secret.txt; 192.168.1.20"
    )
    redacted = T.redact_trace_text(text)
    for forbidden in (token, "alice@example.com", "13800138000", "Alice", "192.168.1.20"):
        assert forbidden not in redacted
    assert T.find_sensitive(redacted) == []


def test_find_sensitive_reports_labels_without_echoing_values():
    text = "Bearer abcdefghijklmnop alice@example.com 13900139000 10.0.0.8"
    labels = T.find_sensitive(text)
    assert {"bearer_token", "email", "cn_mobile", "private_ip"} <= set(labels)
    joined = json.dumps(labels)
    for value in ("abcdefghijklmnop", "alice@example.com", "13900139000", "10.0.0.8"):
        assert value not in joined


def test_traced_judge_round_emits_steps_and_valid_trace():
    state = {"game": "valorant", "mode": "valorant_round", "clutch_1vN": 3,
             "ocr_text": "contact alice@example.com"}
    verdict, trace = T.traced_judge_round(
        state, mode="mock", transport=_transport(), api_key_override="trace-dummy-key-123456",
    )
    assert verdict.source == J.SOURCE_JEV
    assert verdict.usage == {"input_tokens": 414, "output_tokens": 77}
    assert trace["schema_version"] == T.TRACE_SCHEMA_VERSION
    assert trace["request_id"].startswith("jev-")
    assert trace["usage"] == {"input_tokens": 414, "output_tokens": 77}
    steps = [step["name"] for step in trace["steps"]]
    assert steps == [
        "prepare_state", "auth", "build_payload", "http_call",
        "parse_response", "gate_decision",
    ]
    assert T.validate_trace_record(trace) == []
    assert T.find_sensitive_in_record(trace) == []
    assert "alice@example.com" not in json.dumps(trace, ensure_ascii=False)


def test_traced_judge_round_redacts_echoed_key_and_logs(monkeypatch, caplog):
    key = "trace-echo-key-abcdefgh"
    monkeypatch.setenv(J.JEV_API_KEY_ENV, key)
    transport = _transport(
        status=500, error=f"http 500: Authorization: Bearer {key}",
    )
    with caplog.at_level("WARNING", logger="lsc.analyzer.jev_judge"):
        verdict, trace = T.traced_judge_round(state={"game": "valorant"},
                                              mode="mock", transport=transport)
    assert verdict.source == J.SOURCE_ERROR
    assert "http 500" in verdict.error
    assert key not in verdict.error
    assert key not in json.dumps(trace, ensure_ascii=False)
    assert key not in caplog.text
    assert T.validate_trace_record(trace) == []


def test_traced_judge_round_matches_judge_round_fields(monkeypatch):
    monkeypatch.setenv(J.JEV_API_KEY_ENV, "trace-dummy-key-123456")
    monkeypatch.setattr(J, "_http_post", _transport())
    state = {"game": "valorant", "kills_self": 3, "kills_enemy": 2}
    direct = J.judge_round(state)
    traced, trace = T.traced_judge_round(state, mode="mock", transport=_transport())
    for field in ("worth_clipping", "p_clip", "excitement", "reason", "confidence",
                  "source", "error", "usage", "model"):
        assert getattr(traced, field) == getattr(direct, field)
    assert T.validate_trace_record(trace) == []


def test_write_and_check_trace_file(tmp_path):
    verdict, trace = T.traced_judge_round(
        {"game": "valorant"}, mode="mock", transport=_transport(),
        api_key_override="trace-dummy-key-123456",
    )
    path = tmp_path / "trace.jsonl"
    T.write_trace_record(trace, path)
    count, errors = T.check_trace_file(path)
    assert count == 1 and errors == []

    bad = dict(trace)
    bad["request_id"] = "jev-tampered"
    bad["input_summary"] = {"state_preview": "leak alice@example.com"}
    bad_line = json.dumps(bad, ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(bad_line + "\n")
    count, errors = T.check_trace_file(path)
    assert count == 2
    assert any("sensitive" in error and "email" in error for error in errors)
    assert all("alice@example.com" not in error for error in errors)


def test_validate_trace_record_rejects_negative_usage():
    verdict, trace = T.traced_judge_round(
        {"game": "valorant"}, mode="mock",
        transport=_transport(body={
            **GOOD_BODY,
            "usage": {"input_tokens": -5, "output_tokens": -2},
        }),
        api_key_override="trace-dummy-key-123456",
    )
    assert verdict.source == J.SOURCE_JEV
    assert T.validate_trace_record(trace)
    assert trace.get("trace_error")


def test_trace_never_raises_and_marks_missing_key(monkeypatch):
    monkeypatch.delenv(J.JEV_API_KEY_ENV, raising=False)
    verdict, trace = T.traced_judge_round({"game": "valorant"}, mode="mock")
    assert verdict.source == J.SOURCE_DISABLED
    assert "missing" in verdict.error
    names = [step["name"] for step in trace["steps"]]
    assert "auth" in names
    assert "http_call" not in names
    assert T.validate_trace_record(trace) == []


def test_trace_file_check_missing_file(tmp_path):
    count, errors = T.check_trace_file(tmp_path / "missing.jsonl")
    assert count == 0 and errors and "not found" in errors[0]
    assert os.path.exists(tmp_path)
