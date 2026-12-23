#!/usr/bin/env python3
"""LSC 高光判决（Jev）自动化评测脚本。

默认是**离线 dry-run**：不发任何网络请求、不产生费用。
* 所有用例都会跑确定性契约断言（``build_state_text`` / ``build_payload`` / 配置解析）；
* ``category=api_fault`` 用例使用本地 mock transport 注入 429/5xx/timeout/畸形响应，
  验证判决层的错误处理、重试与脱敏（仍不触网）；
* 语义期望（``expected.semantic``）只在显式传入 ``--live`` 时调用真实 API 评分，
  dry-run 报告中明确标记为「待实测」。

用法::

    python eval/run_eval.py --limit 10 --category baseline_highlight --label smoke
    python eval/run_eval.py --category api_fault --label fault-selfcheck
    python eval/run_eval.py --live --label v1 --max-cost-usd 0.05
    python eval/run_eval.py --live --label v2 --compare eval/reports/v1.json

输出：``<out-dir>/<label>.json``（原始结果）与 ``<out-dir>/<label>.md``（汇总报告）。
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import platform
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lsc.analyzer import jev_judge as J
from lsc.analyzer import jev_trace as T

CASES_DEFAULT = ROOT / "eval" / "cases.jsonl"
OUT_DEFAULT = ROOT / "eval" / "reports"
API_KEY_PLACEHOLDER = "{{API_KEY}}"
_QUESTIONS_SNAPSHOT = copy.deepcopy(J.QUESTIONS)
_LOG = logging.getLogger("eval.run_eval")


class _LogCapture(logging.Handler):
    """捕获 jev_judge 日志，用于验证脱敏（只保存在内存，不写盘）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            message = str(record.getMessage())
        with self._lock:
            self.messages.append(message)
            if len(self.messages) > 500:
                del self.messages[:250]

    def clear(self) -> None:
        with self._lock:
            self.messages.clear()

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.messages)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_cases(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SystemExit(f"cases file not found: {path}")
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    with open(path, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                case = json.loads(line)
            except ValueError as exc:
                raise SystemExit(f"{path}:{line_no}: invalid JSON ({exc})") from exc
            if not isinstance(case, dict):
                raise SystemExit(f"{path}:{line_no}: case must be a JSON object")
            for required in ("id", "category", "input", "expected", "source"):
                if required not in case:
                    raise SystemExit(f"{path}:{line_no}: missing required field {required}")
            case_id = str(case["id"])
            if case_id in seen:
                raise SystemExit(f"{path}:{line_no}: duplicate id {case_id}")
            seen.add(case_id)
            if not isinstance(case.get("input"), dict) or "state" not in case["input"]:
                raise SystemExit(f"{path}:{line_no}: input.state is required")
            cases.append(case)
    if not cases:
        raise SystemExit(f"{path}: no cases")
    return cases


def _filter_cases(
    cases: list[dict[str, Any]],
    category_arg: list[str] | None,
    limit: int | None,
) -> list[dict[str, Any]]:
    selected = list(cases)
    if category_arg:
        wanted: set[str] = set()
        for item in category_arg:
            wanted.update(part.strip() for part in item.split(",") if part.strip())
        selected = [case for case in selected if case["category"] in wanted]
        if not selected:
            known = sorted({case["category"] for case in cases})
            raise SystemExit(f"no cases matched categories {sorted(wanted)}; known: {known}")
    if limit is not None:
        if limit <= 0:
            raise SystemExit("--limit must be positive")
        selected = selected[:limit]
    return selected


def _add_check(
    checks: list[dict[str, Any]],
    name: str,
    ok: bool,
    group: str,
    detail: str = "",
) -> None:
    checks.append({
        "name": name,
        "ok": bool(ok),
        "group": group,
        "detail": T.redact_trace_text(detail, max_chars=240) if detail else "",
    })


def _payload_shape_errors(payload: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload is not an object"]
    if payload.get("model") != J.JEV_MODEL:
        errors.append("payload.model != JEV_MODEL")
    if not isinstance(payload.get("state"), str) or not payload.get("state"):
        errors.append("payload.state must be a non-empty string")
    questions = payload.get("questions")
    if not isinstance(questions, dict):
        return [*errors, "payload.questions is not a map"]
    if set(questions) != {"worth_clipping", "excitement", "tag"}:
        errors.append("questions must contain worth_clipping/excitement/tag")
    expected_types = {"worth_clipping": "noul", "excitement": "score", "tag": "choice"}
    for name, expected_type in expected_types.items():
        answer = questions.get(name)
        if not isinstance(answer, dict):
            errors.append(f"questions.{name} missing")
            continue
        if answer.get("type") != expected_type:
            errors.append(f"questions.{name}.type != {expected_type}")
        if not isinstance(answer.get("criteria"), (dict, list)):
            errors.append(f"questions.{name}.criteria missing")
        if "options" in answer:
            errors.append(f"questions.{name} must not use options")
    if errors:
        return errors
    if questions["worth_clipping"]["criteria"].keys() != {"true", "false"}:
        errors.append("worth_clipping.criteria keys must be true/false")
    if questions["excitement"]["criteria"] != list(J.QUESTIONS["excitement"]["criteria"]):
        errors.append("excitement.criteria drifted from frozen wording")
    if set(questions["tag"]["criteria"]) != set(J.QUESTIONS["tag"]["criteria"]):
        errors.append("tag.criteria drifted from frozen wording")
    return errors


def _check_deterministic(case: dict[str, Any], checks: list[dict[str, Any]]) -> None:
    state = case["input"]["state"]
    expected = case["expected"] if isinstance(case.get("expected"), dict) else {}
    try:
        state_text = J.build_state_text(state)
        _add_check(checks, "state_text_built", True, "deterministic",
                   f"chars={len(state_text)}")
    except Exception as exc:
        _add_check(checks, "state_text_built", False, "deterministic",
                   f"{type(exc).__name__}: {exc}")
        state_text = ""
    try:
        payload = J.build_payload(state)
        shape_errors = _payload_shape_errors(payload)
        _add_check(checks, "payload_contract", not shape_errors, "deterministic",
                   "; ".join(shape_errors))
        _add_check(checks, "questions_immutable", J.QUESTIONS == _QUESTIONS_SNAPSHOT,
                   "deterministic", "QUESTIONS mutated by build_payload" if J.QUESTIONS != _QUESTIONS_SNAPSHOT else "")
    except Exception as exc:
        _add_check(checks, "payload_contract", False, "deterministic",
                   f"{type(exc).__name__}: {exc}")

    contains = expected.get("state_contains") or []
    if contains:
        missing = [item for item in contains if str(item) not in state_text]
        _add_check(checks, "state_contains", not missing, "deterministic",
                   "missing: " + " | ".join(map(str, missing)) if missing else "")
    not_contains = expected.get("state_not_contains") or []
    if not_contains:
        present = [item for item in not_contains if str(item) in state_text]
        _add_check(checks, "state_not_contains", not present, "deterministic",
                   "unexpected: " + " | ".join(map(str, present)) if present else "")
    max_chars = expected.get("state_max_chars")
    if isinstance(max_chars, int):
        _add_check(checks, "state_max_chars", len(state_text) <= max_chars, "deterministic",
                   f"chars={len(state_text)} max={max_chars}")
    if expected.get("unknown_not_before_missing"):
        marker = "NOT AVAILABLE IN THIS DATA"
        if marker not in state_text:
            _add_check(checks, "unknown_only_in_missing_list", False, "deterministic",
                       "missing NOT AVAILABLE section")
        else:
            prefix = state_text.split(marker, 1)[0].lower()
            _add_check(checks, "unknown_only_in_missing_list", "unknown" not in prefix,
                       "deterministic",
                       "found 'unknown' before NOT AVAILABLE section" if "unknown" in prefix else "")


def _replace_placeholder(value: object, replacement: str) -> object:
    if isinstance(value, str):
        return value.replace(API_KEY_PLACEHOLDER, replacement)
    if isinstance(value, dict):
        return {key: _replace_placeholder(item, replacement) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_placeholder(item, replacement) for item in value]
    return value


def _build_transport(fault: dict[str, Any], fake_key: str):
    if fault.get("type") == "sequence":
        raw_responses = list(fault.get("responses") or [])
    else:
        raw_responses = [fault]
    responses = [_replace_placeholder(item, fake_key) for item in raw_responses]
    cursor = {"index": 0}

    def transport(payload: dict[str, Any], *, api_key: str, timeout: float) -> J._HttpOutcome:
        index = min(cursor["index"], len(responses) - 1)
        cursor["index"] += 1
        spec = responses[index] if responses else {}
        if not isinstance(spec, dict):
            return J._HttpOutcome(None, 500, "http 500: invalid mock spec")
        if spec.get("timeout"):
            return J._HttpOutcome(None, None, "timeout")
        if spec.get("network_error"):
            return J._HttpOutcome(None, None, f"network: {spec['network_error']}")
        status = int(spec.get("status", 200) or 0)
        if status != 200:
            body = spec.get("body")
            detail = json.dumps(body, ensure_ascii=False) if body is not None else ""
            # 故意带回原始错误文本（模拟异常/代理回吐路径），让判决层自己的 _safe 兜底接受检验。
            return J._HttpOutcome(None, status, f"http {status}: {detail}" if detail else f"http {status}")
        if "raw_body" in spec:
            raw = str(spec.get("raw_body") or "")
            try:
                decoded = json.loads(raw)
            except ValueError:
                return J._HttpOutcome(None, status, "malformed response: JSONDecodeError")
            if not isinstance(decoded, dict):
                return J._HttpOutcome(None, status, "malformed response: not a JSON object")
            return J._HttpOutcome(decoded, status, "")
        body = spec.get("body")
        if not isinstance(body, dict):
            return J._HttpOutcome(None, status, "malformed response: not a JSON object")
        return J._HttpOutcome(body, status, "")

    return transport


def _usage_tokens(verdict: J.JudgeVerdict) -> tuple[int, int]:
    usage = verdict.usage if isinstance(verdict.usage, dict) else {}
    return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


def _verdict_summary(verdict: J.JudgeVerdict) -> dict[str, Any]:
    input_tokens, output_tokens = _usage_tokens(verdict)
    return {
        "worth_clipping": bool(verdict.worth_clipping),
        "p_clip": verdict.p_clip,
        "excitement": verdict.excitement,
        "reason": T.redact_trace_text(verdict.reason, max_chars=80),
        "confidence": verdict.confidence,
        "model": T.redact_trace_text(verdict.model, max_chars=80),
        "latency_ms": verdict.latency_ms,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        "source": verdict.source,
        "error": T.redact_trace_text(verdict.error, max_chars=240),
    }


def _evaluate_fault_case(
    case: dict[str, Any],
    fake_key: str,
    log_capture: _LogCapture,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    state = case["input"]["state"]
    expected = case["expected"] if isinstance(case.get("expected"), dict) else {}
    _check_deterministic(case, checks)
    transport = _build_transport(case.get("fault") or {}, fake_key)
    log_capture.clear()
    started = time.perf_counter()
    verdict, trace = T.traced_judge_round(
        state, timeout=float(case.get("timeout_sec", J.DEFAULT_TIMEOUT_SEC)),
        mode="mock", transport=transport, trace_path=None,
    )
    wall_ms = max(0, int((time.perf_counter() - started) * 1000))
    logs = log_capture.snapshot()

    def check(name: str, ok: bool, detail: str = "") -> None:
        _add_check(checks, name, ok, "fault", detail)

    if "expect_source" in expected:
        check("fault_source", verdict.source == expected["expect_source"],
              f"got={verdict.source} expected={expected['expect_source']}")
    if "expect_worth_clipping" in expected:
        check("fault_worth_clipping", verdict.worth_clipping is expected["expect_worth_clipping"],
              f"got={verdict.worth_clipping}")
    if "expect_p_clip" in expected:
        check("fault_p_clip", abs(verdict.p_clip - float(expected["expect_p_clip"])) < 1e-6,
              f"got={verdict.p_clip} expected={expected['expect_p_clip']}")
    if "expect_reason" in expected:
        check("fault_reason", verdict.reason == expected["expect_reason"],
              f"got={verdict.reason}")
    if "expect_usage" in expected:
        check("fault_usage", verdict.usage == expected["expect_usage"],
              f"got={verdict.usage} expected={expected['expect_usage']}")
    if "expect_cost_usd" in expected:
        actual_cost = J.estimate_cost_usd(verdict.usage)
        want = float(expected["expect_cost_usd"])
        check("fault_cost_usd", abs(actual_cost - want) <= max(1e-9, want * 1e-6),
              f"got={actual_cost:.12f} expected={want:.12f}")
    if "expect_attempts" in expected:
        attempts = int((trace.get("http_summary") or {}).get("attempt_count") or 0)
        check("fault_attempts", attempts == int(expected["expect_attempts"]),
              f"got={attempts} expected={expected['expect_attempts']}")
    error_text = verdict.error or ""
    if "expect_error_equals" in expected:
        check("fault_error_equals", error_text == expected["expect_error_equals"],
              f"got={error_text!r}")
    if "expect_error_contains" in expected:
        missing = [part for part in expected["expect_error_contains"]
                   if str(part).lower() not in error_text.lower()]
        check("fault_error_contains", not missing,
              "missing: " + " | ".join(map(str, missing)) if missing else "")
    combined_text = "\n".join([error_text, *logs])
    if "expect_error_not_contains" in expected:
        bad = [str(part).replace(API_KEY_PLACEHOLDER, fake_key)
               for part in expected["expect_error_not_contains"]
               if str(part).replace(API_KEY_PLACEHOLDER, fake_key) in combined_text]
        check("fault_error_not_contains", not bad,
              "forbidden literal present in error/log" if bad else "")
    if expected.get("expect_usage_non_negative"):
        input_tokens, output_tokens = _usage_tokens(verdict)
        ok = input_tokens >= 0 and output_tokens >= 0
        check("fault_usage_non_negative", ok,
              f"input={input_tokens} output={output_tokens}")
    if expected.get("expect_cost_non_negative"):
        cost = J.estimate_cost_usd(verdict.usage)
        check("fault_cost_non_negative", cost >= 0, f"cost={cost:.12f}")
    if expected.get("expect_no_sensitive", False):
        labels: list[str] = []
        labels.extend(f"error:{label}" for label in T.find_sensitive(error_text))
        labels.extend(f"trace:{label}" for label in T.find_sensitive_in_record(trace))
        for index, message in enumerate(logs):
            labels.extend(f"log[{index}]:{label}" for label in T.find_sensitive(message))
        if fake_key and fake_key in combined_text:
            labels.append("literal_test_key")
        check("fault_no_sensitive", not labels, "; ".join(sorted(set(labels))))
    if "expect_gate_gated" in expected:
        threshold = float(expected.get("gate_min_confidence", J.DEFAULT_MIN_CONFIDENCE))
        gated = bool(J.gate_out_reason(verdict, threshold))
        check("fault_gate", gated is expected["expect_gate_gated"],
              f"gated={gated} expected={expected['expect_gate_gated']}")

    trace_errors = T.validate_trace_record(trace)
    check("trace_valid", not trace_errors, "; ".join(trace_errors[:3]))

    return {
        "id": case["id"],
        "category": case["category"],
        "source": case.get("source", "synthetic"),
        "profile": case.get("profile", "unknown"),
        "execution": "mock_fault",
        "live_semantic": False,
        "status": "pass" if all(item["ok"] for item in checks) else "fail",
        "checks": checks,
        "latency_ms": wall_ms,
        "verdict": _verdict_summary(verdict),
        "usage": {"input_tokens": _usage_tokens(verdict)[0],
                  "output_tokens": _usage_tokens(verdict)[1]},
        "cost_usd": 0.0,
        "trace_request_id": trace.get("request_id", ""),
        "error": "",
    }


def _evaluate_dry_case(case: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    _check_deterministic(case, checks)
    return {
        "id": case["id"],
        "category": case["category"],
        "source": case.get("source", "synthetic"),
        "profile": case.get("profile", "unknown"),
        "execution": "deterministic",
        "live_semantic": False,
        "status": "pass" if all(item["ok"] for item in checks) else "fail",
        "checks": checks,
        "latency_ms": 0,
        "verdict": None,
        "usage": None,
        "cost_usd": 0.0,
        "trace_request_id": "",
        "error": "",
        "live_semantic_status": "skipped_dry_run" if case.get("expected", {}).get("semantic") else "not_applicable",
    }


def _is_transient_error(error: str) -> bool:
    text = (error or "").lower()
    return text.startswith("timeout") or text.startswith("network:") or text.startswith("http 429")


def _call_live_with_retry(
    case: dict[str, Any], args: argparse.Namespace, price_per_mtok: float,
    cost_lock: threading.Lock, cost_state: dict[str, Any],
) -> tuple[J.JudgeVerdict | None, dict[str, Any], str, int]:
    state = case["input"]["state"]
    attempts = 0
    verdict: J.JudgeVerdict | None = None
    trace: dict[str, Any] = {}
    while True:
        with cost_lock:
            if cost_state.get("aborted"):
                return None, {}, "skipped_cost_cap", attempts
        verdict, trace = T.traced_judge_round(
            state, timeout=float(args.timeout), mode="live", trace_path=None,
        )
        attempts += 1
        cost = _cost_usd(verdict.usage, price_per_mtok)
        with cost_lock:
            cost_state["cost"] = float(cost_state.get("cost", 0.0)) + cost
            if cost_state["cost"] > args.max_cost_usd:
                cost_state["aborted"] = True
        if attempts <= args.max_retries and _is_transient_error(verdict.error):
            time.sleep(min(2.0, 0.5 * attempts))
            continue
        return verdict, trace, "", attempts


def _cost_usd(usage: Any, price_per_mtok: float) -> float:
    if not isinstance(usage, dict):
        return 0.0
    try:
        tokens = max(0, int(usage.get("input_tokens") or 0))
    except (TypeError, ValueError):
        tokens = 0
    return tokens / 1_000_000 * price_per_mtok


def _evaluate_live_result(
    case: dict[str, Any],
    verdict: J.JudgeVerdict | None,
    trace: dict[str, Any],
    skipped_reason: str,
    attempts: int,
    price_per_mtok: float,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    expected = case["expected"] if isinstance(case.get("expected"), dict) else {}
    _check_deterministic(case, checks)
    if skipped_reason:
        return {
            "id": case["id"],
            "category": case["category"],
            "source": case.get("source", "synthetic"),
            "profile": case.get("profile", "unknown"),
            "execution": "live",
            "live_semantic": False,
            "status": "skipped",
            "checks": checks,
            "latency_ms": 0,
            "verdict": None,
            "usage": None,
            "cost_usd": 0.0,
            "trace_request_id": "",
            "error": skipped_reason,
            "live_semantic_status": "skipped_cost_cap",
        }
    assert verdict is not None
    _add_check(checks, "live_source_usable",
               verdict.source == J.SOURCE_JEV and not verdict.error,
               "live", f"source={verdict.source} error={verdict.error}")
    input_tokens, output_tokens = _usage_tokens(verdict)
    contract_ok = (
        verdict.source == J.SOURCE_JEV and not verdict.error
        and 0.0 <= verdict.p_clip <= 1.0
        and 0.0 <= verdict.excitement <= 3.0
        and 0.0 <= verdict.confidence <= 1.0
        and input_tokens >= 0 and output_tokens >= 0
        and bool(verdict.model)
    )
    _add_check(checks, "live_contract_fields", contract_ok, "live",
               f"p_clip={verdict.p_clip} excitement={verdict.excitement} "
               f"confidence={verdict.confidence} usage=({input_tokens},{output_tokens})")
    semantic = expected.get("semantic") if isinstance(expected.get("semantic"), dict) else None
    if isinstance(semantic, dict) and not semantic.get("contract_only"):
        if "worth_clipping" in semantic:
            _add_check(checks, "semantic_worth_clipping",
                       verdict.worth_clipping is bool(semantic["worth_clipping"]),
                       "live", f"got={verdict.worth_clipping} expected={semantic['worth_clipping']}")
        if "p_clip_min" in semantic:
            _add_check(checks, "semantic_p_clip_min",
                       verdict.p_clip >= float(semantic["p_clip_min"]),
                       "live", f"got={verdict.p_clip} min={semantic['p_clip_min']}")
        if "p_clip_max" in semantic:
            _add_check(checks, "semantic_p_clip_max",
                       verdict.p_clip <= float(semantic["p_clip_max"]),
                       "live", f"got={verdict.p_clip} max={semantic['p_clip_max']}")
        if "allowed_reasons" in semantic:
            allowed = [str(item) for item in semantic["allowed_reasons"]]
            _add_check(checks, "semantic_reason",
                       verdict.reason in allowed,
                       "live", f"got={verdict.reason} allowed={allowed}")
        if "excitement_min" in semantic:
            _add_check(checks, "semantic_excitement_min",
                       verdict.excitement >= float(semantic["excitement_min"]),
                       "live", f"got={verdict.excitement} min={semantic['excitement_min']}")
        if "excitement_max" in semantic:
            _add_check(checks, "semantic_excitement_max",
                       verdict.excitement <= float(semantic["excitement_max"]),
                       "live", f"got={verdict.excitement} max={semantic['excitement_max']}")
        if "gate_gated" in semantic:
            threshold = float(semantic.get("gate_min_confidence", J.DEFAULT_MIN_CONFIDENCE))
            gated = bool(J.gate_out_reason(verdict, threshold))
            _add_check(checks, "semantic_gate", gated is bool(semantic["gate_gated"]),
                       "live", f"gated={gated} expected={semantic['gate_gated']}")
    trace_errors = T.validate_trace_record(trace) if trace else ["trace missing"]
    _add_check(checks, "trace_valid", not trace_errors, "live", "; ".join(trace_errors[:3]))
    passed = all(item["ok"] for item in checks)
    return {
        "id": case["id"],
        "category": case["category"],
        "source": case.get("source", "synthetic"),
        "profile": case.get("profile", "unknown"),
        "execution": "live",
        "live_semantic": True,
        "status": "pass" if passed else "fail",
        "checks": checks,
        "latency_ms": verdict.latency_ms,
        "verdict": _verdict_summary(verdict),
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        "cost_usd": _cost_usd(verdict.usage, price_per_mtok),
        "trace_request_id": trace.get("request_id", ""),
        "error": "",
        "live_semantic_status": "evaluated",
        "live_attempts": attempts,
    }


def _summarize(results: list[dict[str, Any]], live: bool) -> dict[str, Any]:
    total = len(results)
    passed = sum(1 for item in results if item["status"] == "pass")
    failed = sum(1 for item in results if item["status"] == "fail")
    skipped = sum(1 for item in results if item["status"] == "skipped")
    deterministic_total = 0
    deterministic_passed = 0
    live_total = 0
    live_passed = 0
    failed_check_counts: dict[str, int] = {}
    for item in results:
        det_checks = [c for c in item["checks"] if c.get("group") == "deterministic"]
        live_checks = [c for c in item["checks"] if c.get("group") == "live"]
        if det_checks:
            deterministic_total += 1
            if all(c["ok"] for c in det_checks):
                deterministic_passed += 1
        if item.get("live_semantic"):
            live_total += 1
            if live_checks and all(c["ok"] for c in live_checks):
                live_passed += 1
        for check in item["checks"]:
            if not check["ok"]:
                name = check["name"]
                failed_check_counts[name] = failed_check_counts.get(name, 0) + 1
    return {
        "total_cases": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "pass_rate": round(passed / total, 4) if total else None,
        "deterministic_total": deterministic_total,
        "deterministic_passed": deterministic_passed,
        "deterministic_pass_rate": round(deterministic_passed / deterministic_total, 4)
        if deterministic_total else None,
        "live_semantic_total": live_total,
        "live_semantic_passed": live_passed,
        "live_semantic_pass_rate": round(live_passed / live_total, 4) if live_total else None,
        "live_semantic_pending": 0 if live else sum(
            1 for item in results
            if item.get("live_semantic_status") == "skipped_dry_run"
        ),
        "failed_check_counts": dict(sorted(failed_check_counts.items())),
    }


def _group_categories(results: list[dict[str, Any]], live: bool) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in results:
        grouped.setdefault(item["category"], []).append(item)
    report: dict[str, dict[str, Any]] = {}
    for category in sorted(grouped):
        items = grouped[category]
        det_total = 0
        det_passed = 0
        live_total = 0
        live_passed = 0
        pending = 0
        for item in items:
            det_checks = [c for c in item["checks"] if c.get("group") == "deterministic"]
            if det_checks:
                det_total += 1
                if all(c["ok"] for c in det_checks):
                    det_passed += 1
            if item.get("live_semantic"):
                live_total += 1
                live_checks = [c for c in item["checks"] if c.get("group") == "live"]
                if live_checks and all(c["ok"] for c in live_checks):
                    live_passed += 1
            elif item.get("live_semantic_status") == "skipped_dry_run":
                pending += 1
        passed_count = sum(1 for item in items if item["status"] == "pass")
        report[category] = {
            "total": len(items),
            "passed": passed_count,
            "failed": sum(1 for item in items if item["status"] == "fail"),
            "skipped": sum(1 for item in items if item["status"] == "skipped"),
            "pass_rate": round(passed_count / len(items), 4) if items else None,
            "deterministic_total": det_total,
            "deterministic_passed": det_passed,
            "deterministic_pass_rate": round(det_passed / det_total, 4) if det_total else None,
            "live_semantic_total": live_total,
            "live_semantic_passed": live_passed,
            "live_semantic_pass_rate": round(live_passed / live_total, 4) if live_total else None,
            "live_semantic_pending": pending,
        }
    return report


def _compare_reports(old_report: dict[str, Any], new_report: dict[str, Any]) -> dict[str, Any]:
    old_results = old_report.get("results") or []
    new_results = new_report.get("results") or []
    old_map = {item["id"]: item for item in old_results if isinstance(item, dict) and "id" in item}
    new_map = {item["id"]: item for item in new_results if isinstance(item, dict) and "id" in item}
    improved: list[str] = []
    regressed: list[str] = []
    newly_added = sorted(set(new_map) - set(old_map))
    removed = sorted(set(old_map) - set(new_map))
    for case_id in sorted(set(old_map) & set(new_map)):
        old_status = old_map[case_id].get("status")
        new_status = new_map[case_id].get("status")
        if old_status != "pass" and new_status == "pass":
            improved.append(case_id)
        elif old_status == "pass" and new_status != "pass":
            regressed.append(case_id)
    old_summary = old_report.get("summary") or {}
    new_summary = new_report.get("summary") or {}
    return {
        "old_label": old_report.get("label", ""),
        "old_mode": old_report.get("mode", ""),
        "old_generated_at": old_report.get("generated_at", ""),
        "old_pass_rate": old_summary.get("deterministic_pass_rate"),
        "new_pass_rate": new_summary.get("deterministic_pass_rate"),
        "old_live_pass_rate": old_summary.get("live_semantic_pass_rate"),
        "new_live_pass_rate": new_summary.get("live_semantic_pass_rate"),
        "improved": improved,
        "regressed": regressed,
        "new_cases": newly_added,
        "removed_cases": removed,
        "old_passed": old_summary.get("passed"),
        "new_passed": new_summary.get("passed"),
        "old_failed": old_summary.get("failed"),
        "new_failed": new_summary.get("failed"),
    }


def _markdown_report(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines: list[str] = []
    lines.append(f"# Eval Report — {report['label']}")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| :--- | :--- |")
    lines.append(f"| 模式 | `{report['mode']}`（live_api_called={report['live_api_called']}） |")
    lines.append(f"| 生成时间 (UTC) | {report['generated_at']} |")
    lines.append(f"| 用例文件 | `{report['cases_file']}` |")
    lines.append(f"| 过滤条件 | limit={report['filters'].get('limit')}, category={report['filters'].get('category')} |")
    lines.append(f"| 运行环境 | Python {report['environment']['python']} / {report['environment']['os']} |")
    lines.append(f"| 用例总数 | {summary['total_cases']} |")
    lines.append("")
    if not report["live_api_called"]:
        lines.append("> **口径说明（dry-run）**：本报告**没有调用真实模型 API**，不产生模型费用；"
                     "语义用例未执行（`live_semantic_pass_rate` 为 `null`，标注为待实测）；"
                     "`api_fault` 用例通过本地 mock transport 注入故障，验证的是判决层错误处理与契约。")
    else:
        lines.append("> **口径说明（live）**：语义用例已调用真实 SystemOne API（单价见报告 JSON）；"
                     "`api_fault` 用例仍通过本地 mock transport 注入故障，不消耗外部配额。")
    lines.append("")
    lines.append("## 总览")
    lines.append("")
    lines.append("| 指标 | 值 |")
    lines.append("| :--- | :--- |")
    lines.append(f"| 用例通过 / 总数 | {summary['passed']} / {summary['total_cases']} "
                 f"({_pct(summary.get('pass_rate'))}) |")
    lines.append(f"| 失败 / 跳过 | {summary['failed']} / {summary['skipped']} |")
    lines.append(f"| 确定性断言通过率 | {summary['deterministic_passed']} / {summary['deterministic_total']} "
                 f"({_pct(summary['deterministic_pass_rate'])}) |")
    if report["live_api_called"]:
        lines.append(f"| 语义评测通过率 | {summary['live_semantic_passed']} / {summary['live_semantic_total']} "
                     f"({_pct(summary['live_semantic_pass_rate'])}) |")
        lines.append(f"| Live Token 总量 (input/output) | {report['live_tokens']['input']} / {report['live_tokens']['output']} |")
        lines.append(f"| Live 预估费用 (USD) | {report['live_cost_usd']:.6f} |")
    else:
        lines.append(f"| 语义评测 | 待实测（{summary['live_semantic_pending']} 条语义用例未执行；使用 `--live` 运行） |")
    lines.append("")
    lines.append("## 分维度通过率")
    lines.append("")
    lines.append("| 维度 | 用例数 | 通过 | 失败 | 用例通过率 | 确定性断言通过率 | 语义通过率 / 状态 |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
    for category, stats in report["categories"].items():
        if stats["live_semantic_total"]:
            semantic_cell = f"{stats['live_semantic_passed']}/{stats['live_semantic_total']} ({_pct(stats['live_semantic_pass_rate'])})"
        elif stats["live_semantic_pending"]:
            semantic_cell = f"待实测（{stats['live_semantic_pending']} 条）"
        else:
            semantic_cell = "—"
        lines.append(
            f"| `{category}` | {stats['total']} | {stats['passed']} | {stats['failed']} | "
            f"{_pct(stats.get('pass_rate'))} | {_pct(stats['deterministic_pass_rate'])} | "
            f"{semantic_cell} |"
        )
    lines.append("")
    lines.append("## 失败用例清单")
    lines.append("")
    failures = [item for item in report["results"] if item["status"] != "pass"]
    if not failures:
        lines.append("无。")
    else:
        lines.append("| ID | 维度 | 执行方式 | 失败检查 | 摘要 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- |")
        for item in failures:
            failed = [c for c in item["checks"] if not c["ok"]]
            names = ", ".join(c["name"] for c in failed) or "—"
            details = " ; ".join(f"{c['name']}: {c['detail']}" for c in failed if c.get("detail"))
            if item.get("error"):
                details = (details + " ; " if details else "") + item["error"]
            lines.append(
                f"| `{item['id']}` | `{item['category']}` | `{item['execution']}` | "
                f"{names} | {_md_cell(details[:300])} |"
            )
    lines.append("")
    if report.get("comparison"):
        comp = report["comparison"]
        lines.append("## 与旧报告对比")
        lines.append("")
        lines.append(f"- 旧报告：`{comp['old_label']}` ({comp['old_mode']}, {comp['old_generated_at']})")
        lines.append(f"- 确定性通过率：{_pct(comp['old_pass_rate'])} → {_pct(comp['new_pass_rate'])}")
        lines.append(f"- 语义通过率：{_pct(comp['old_live_pass_rate'])} → {_pct(comp['new_live_pass_rate'])}")
        lines.append(f"- 修复/转通过（{len(comp['improved'])}）：{', '.join(comp['improved']) or '—'}")
        lines.append(f"- 回归/转失败（{len(comp['regressed'])}）：{', '.join(comp['regressed']) or '—'}")
        lines.append(f"- 新增用例（{len(comp['new_cases'])}）：{', '.join(comp['new_cases']) or '—'}")
        lines.append(f"- 移除用例（{len(comp['removed_cases'])}）：{', '.join(comp['removed_cases']) or '—'}")
        lines.append("")
    lines.append("## 复现")
    lines.append("")
    lines.append("```bash")
    lines.append("# 离线自检（不调用真实 API、不产生费用）")
    lines.append("python eval/run_eval.py --label dryrun-selfcheck")
    if report["live_api_called"]:
        lines.append("# 真实语义评测（需先设置 TYPESAFE_API_KEY；费用上限由 --max-cost-usd 控制）")
        lines.append("python eval/run_eval.py --live --label v1 --max-cost-usd 0.05")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def _pct(value: Any) -> str:
    if value is None:
        return "待实测"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return str(value)


def _md_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def _write_outputs(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "_", str(report["label"])) or "run"
    json_path = out_dir / f"{safe_label}.json"
    md_path = out_dir / f"{safe_label}.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md_path.write_text(_markdown_report(report), encoding="utf-8")
    return json_path, md_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LSC Jev 高光判决自动化评测")
    parser.add_argument("--cases", default=str(CASES_DEFAULT), help="用例 JSONL 路径")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条（过滤后）")
    parser.add_argument("--category", action="append", default=None,
                        help="按 category 过滤，可重复或逗号分隔")
    parser.add_argument("--label", default="", help="版本标识/报告名；默认时间戳")
    parser.add_argument("--compare", default=None, help="旧报告 JSON 路径，输出差异对比")
    parser.add_argument("--mode", choices=["dry-run", "live"], default="dry-run",
                        help="dry-run（默认，不触网）或 live（调用真实 API）")
    parser.add_argument("--live", action="store_true", help="等价于 --mode live")
    parser.add_argument("--concurrency", type=int, default=2, help="live 并发度（默认 2，上限 10）")
    parser.add_argument("--max-retries", type=int, default=1,
                        help="live 语义用例的瞬时错误重试次数（默认 1，安全上限 3）")
    parser.add_argument("--timeout", type=float, default=J.DEFAULT_TIMEOUT_SEC,
                        help="单次判决超时预算（秒）")
    parser.add_argument("--max-cost-usd", type=float, default=0.05,
                        help="live 运行费用硬上限（USD，默认 0.05）")
    parser.add_argument("--price-input-per-mtok", type=float, default=J.INPUT_USD_PER_MTOK,
                        help="live 输入 token 单价（USD / 百万 token，默认取仓库常量）")
    parser.add_argument("--out-dir", default=str(OUT_DEFAULT), help="报告输出目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    live = bool(args.live or args.mode == "live")
    if args.concurrency < 1 or args.concurrency > 10:
        parser.error("--concurrency must be between 1 and 10")
    if args.max_retries < 0 or args.max_retries > 3:
        parser.error("--max-retries must be between 0 and 3")
    if args.max_cost_usd < 0:
        parser.error("--max-cost-usd must be non-negative")
    label = args.label.strip() or datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")
    cases_path = Path(args.cases)
    cases = _filter_cases(_load_cases(cases_path), args.category, args.limit)
    if live and not (os.environ.get(J.JEV_API_KEY_ENV) or "").strip():
        _LOG.error("live 模式需要环境变量 %s；未设置时不发起任何请求", J.JEV_API_KEY_ENV)
        return 2

    fault_cases = [case for case in cases if case.get("mock_only") or case.get("fault")]
    fault_ids = {case["id"] for case in fault_cases}
    live_cases = [case for case in cases if case["id"] not in fault_ids]

    if live and live_cases:
        estimated = len(live_cases) * 1200 / 1_000_000 * args.price_input_per_mtok
        if estimated > args.max_cost_usd:
            _LOG.error(
                "预计费用 %.6f USD 超过 --max-cost-usd %.6f；请调高上限或减少 --limit",
                estimated, args.max_cost_usd,
            )
            return 2

    # ── 1) mock 故障注入用例（始终离线，串行；临时 env 用一次性 fake key 检验脱敏）──
    results_by_id: dict[str, dict[str, Any]] = {}
    original_key = os.environ.get(J.JEV_API_KEY_ENV)
    fake_key = "eval_fake_" + uuid.uuid4().hex
    log_capture = _LogCapture()
    logger = logging.getLogger("lsc.analyzer.jev_judge")
    original_backoff = J._backoff

    def fast_backoff(deadline: float, attempt: int, retry_after: float | None = None) -> bool:
        return deadline - time.monotonic() > 0

    if fault_cases:
        logger.addHandler(log_capture)
        original_level = logger.level
        logger.setLevel(logging.DEBUG)
        os.environ[J.JEV_API_KEY_ENV] = fake_key
        J._backoff = fast_backoff
        try:
            for case in fault_cases:
                results_by_id[case["id"]] = _evaluate_fault_case(case, fake_key, log_capture)
        finally:
            J._backoff = original_backoff
            logger.removeHandler(log_capture)
            logger.setLevel(original_level)
            if original_key is None:
                os.environ.pop(J.JEV_API_KEY_ENV, None)
            else:
                os.environ[J.JEV_API_KEY_ENV] = original_key

    if not live:
        for case in live_cases:
            results_by_id[case["id"]] = _evaluate_dry_case(case)
        live_cost = 0.0
        live_tokens = {"input": 0, "output": 0}
    else:
        cost_lock = threading.Lock()
        cost_state: dict[str, Any] = {"cost": 0.0, "aborted": False}
        live_cost = 0.0
        live_tokens = {"input": 0, "output": 0}

        def run_one(case: dict[str, Any]) -> dict[str, Any]:
            verdict, trace, skipped, attempts = _call_live_with_retry(
                case, args, args.price_input_per_mtok, cost_lock, cost_state,
            )
            return _evaluate_live_result(
                case, verdict, trace, skipped, attempts, args.price_input_per_mtok,
            )

        if live_cases:
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                futures = {pool.submit(run_one, case): case["id"] for case in live_cases}
                for future in as_completed(futures):
                    case_id = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # 单条异常不拖垮整批
                        result = {
                            "id": case_id,
                            "category": next(c["category"] for c in live_cases if c["id"] == case_id),
                            "source": "synthetic",
                            "profile": "unknown",
                            "execution": "live",
                            "live_semantic": True,
                            "status": "error",
                            "checks": [{
                                "name": "runner_exception", "ok": False, "group": "live",
                                "detail": T.redact_trace_text(f"{type(exc).__name__}: {exc}"),
                            }],
                            "latency_ms": 0,
                            "verdict": None,
                            "usage": None,
                            "cost_usd": 0.0,
                            "trace_request_id": "",
                            "error": f"runner_exception: {type(exc).__name__}",
                            "live_semantic_status": "error",
                        }
                    results_by_id[case_id] = result
        with cost_lock:
            live_cost = float(cost_state.get("cost", 0.0))
        for item in results_by_id.values():
            if item.get("execution") == "live" and isinstance(item.get("usage"), dict):
                live_tokens["input"] += int(item["usage"].get("input_tokens") or 0)
                live_tokens["output"] += int(item["usage"].get("output_tokens") or 0)

    ordered_results = [results_by_id[case["id"]] for case in cases if case["id"] in results_by_id]
    summary = _summarize(ordered_results, live)
    categories = _group_categories(ordered_results, live)
    report: dict[str, Any] = {
        "schema_version": 1,
        "label": label,
        "generated_at": _now_iso(),
        "mode": "live" if live else "dry-run",
        "live_api_called": live,
        "cases_file": _display_path(cases_path),
        "filters": {"limit": args.limit, "category": args.category},
        "environment": {
            "python": platform.python_version(),
            "os": f"{platform.system()} {platform.release()}",
        },
        "config": {
            "timeout_sec": args.timeout,
            "concurrency": args.concurrency,
            "runner_max_retries": args.max_retries,
            "max_cost_usd": args.max_cost_usd,
            "price_input_usd_per_mtok": args.price_input_per_mtok,
            "api_key_present": bool((os.environ.get(J.JEV_API_KEY_ENV) or "").strip()),
        },
        "live_cost_usd": round(live_cost, 8),
        "live_tokens": live_tokens,
        "summary": summary,
        "categories": categories,
        "results": ordered_results,
    }
    if args.compare:
        old_path = Path(args.compare)
        if not old_path.is_file():
            _LOG.error("--compare 报告不存在: %s", old_path)
            return 2
        try:
            old_report = json.loads(old_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            _LOG.error("--compare 报告不是合法 JSON: %s", exc)
            return 2
        report["comparison"] = _compare_reports(old_report, report)

    json_path, md_path = _write_outputs(report, Path(args.out_dir))
    print(f"[eval] mode={report['mode']} cases={len(ordered_results)} "
          f"passed={summary['passed']} failed={summary['failed']} skipped={summary['skipped']}")
    print(f"[eval] deterministic_pass_rate={_pct(summary['deterministic_pass_rate'])} "
          f"live_semantic={'pending' if not live else _pct(summary['live_semantic_pass_rate'])}")
    print(f"[eval] report_json={json_path}")
    print(f"[eval] report_md={md_path}")
    if report.get("comparison"):
        comp = report["comparison"]
        print(f"[eval] compare: improved={len(comp['improved'])} regressed={len(comp['regressed'])} "
              f"new={len(comp['new_cases'])} removed={len(comp['removed_cases'])}")
    return 0


def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


if __name__ == "__main__":
    raise SystemExit(main())
