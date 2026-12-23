"""轻量结构化 Trace 与脱敏检查（Jev 高光判决链路）。

本模块**不修改** ``lsc/analyzer/jev_judge.py`` 或任何生产接线，提供：

* ``traced_judge_round``：镜像 ``judge_round`` 的调用链，逐步记录
  ``request_id`` / 步骤名 / ``latency_ms`` / 模型名 / Token 用量 /
  脱敏后的输入输出摘要 / HTTP 重试摘要 / 错误信息；
* ``redact_trace_text`` / ``sanitize_trace_record``：在项目统一 ``redact_text``
  之上补齐 Bearer token、Cookie、邮箱、手机号、Windows 用户目录、内网 IP 等脱敏；
* ``find_sensitive_in_record`` / ``validate_trace_record`` / ``check_trace_file``：
  写盘前与事后扫描的检查逻辑（只报告敏感类型与字段路径，不回显敏感值）；
* ``write_trace_record``：JSONL 追加写，默认 fail-closed，校验不通过不落盘。

Trace 记录字段（schema_version=1）::

    {
      "schema_version": 1,
      "request_id": "jev-...",
      "timestamp": "2026-...",
      "mode": "live|mock|dry-run",
      "endpoint": "https://api.typesafe.ai/v1/systemone",
      "model": "jev-1.13.0",
      "model_alias": "jev-latest",
      "total_latency_ms": 412,
      "usage": {"input_tokens": 1041, "output_tokens": 52},
      "input_summary": {"state_keys": [...], "state_chars": 1800, ...},
      "http_summary": {"status": 200, "attempt_count": 1, "attempts": [...]},
      "output_summary": {"worth_clipping": true, "p_clip": 0.91, ...},
      "gate": {"min_confidence": 0.6, "gated": false, "reason": ""},
      "steps": [{"name": "build_payload", "latency_ms": 1, "status": "ok", ...}],
      "error": ""
    }

注意：调用方（eval / benchmark / postmortem 复现脚本）显式传入 ``trace_path``
才会落盘；生产默认不写任何文件。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeAlias

from lsc.analyzer import jev_judge as J
from lsc.platforms.redaction import redact_text
from lsc.utils.coerce import try_float, try_int

TRACE_SCHEMA_VERSION = 1
DEFAULT_TRACE_FILENAME = "jev_trace.jsonl"
_REDACTED = "<redacted>"
_TRACE_WRITE_LOCK = threading.Lock()

# ── 脱敏规则（在 lsc.platforms.redaction.redact_text 之上补齐）────────────────

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CN_MOBILE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+(?!<redacted>)[A-Za-z0-9._~+/=-]{6,}")
_CREDENTIAL_KV_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key|api[_-]?key|cookie|set-cookie|"
    r"token|secret|password)\b(\s*[:=]\s*)(?![\"']?<redacted>)(?:Bearer\s+)?[^\s,;\"'<>]+"
)
_API_KEY_PATTERN_RE = re.compile(
    r"\b(?:ts_live_|ts_test_|sk-|ghp_|gho_|xox[baprs]-)[A-Za-z0-9_\-]{6,}\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_WINDOWS_USER_PATH_RE = re.compile(r"(?i)([A-Za-z]:\\Users\\)(?!<redacted>)([^\\/:*?\"<>|\r\n]+)")
_POSIX_HOME_PATH_RE = re.compile(r"(?i)(/home/)(?!<redacted>)([^/\s\"'<>]+)")
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|127\.0\.0\.1)\b"
)


def _redact_literal_key(text: str) -> str:
    key = (os.environ.get(J.JEV_API_KEY_ENV) or "").strip()
    if len(key) >= 8 and key in text:
        text = text.replace(key, _REDACTED)
    return text


def redact_trace_text(value: object, *, max_chars: int = 500) -> str:
    """把任意文本脱敏并截断；先走项目统一 ``redact_text``，再补齐隐私规则。"""
    original = str(value or "")
    text = redact_text(original)
    text = _redact_literal_key(text)
    text = _CREDENTIAL_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    text = _BEARER_RE.sub("Bearer " + _REDACTED, text)
    text = _API_KEY_PATTERN_RE.sub(_REDACTED, text)
    text = _JWT_RE.sub(_REDACTED, text)
    text = _WINDOWS_USER_PATH_RE.sub(r"\1" + _REDACTED, text)
    text = _POSIX_HOME_PATH_RE.sub(r"\1" + _REDACTED, text)
    text = _EMAIL_RE.sub(_REDACTED, text)
    text = _CN_MOBILE_RE.sub(_REDACTED, text)
    text = _PRIVATE_IP_RE.sub("<internal-ip>", text)
    if max_chars > 0 and len(text) > max_chars:
        omitted = len(text) - max_chars
        text = text[:max_chars] + f"…(+{omitted})"
    return text


def _iter_string_values(value: object, path: str = "$") -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _iter_string_values(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _iter_string_values(item, f"{path}[{index}]")


def find_sensitive(text: object) -> list[str]:
    """返回文本中疑似敏感信息的**类型标签**（绝不回显匹配到的值）。"""
    raw = str(text or "")
    labels: list[str] = []
    if _EMAIL_RE.search(raw):
        labels.append("email")
    if _CN_MOBILE_RE.search(raw):
        labels.append("cn_mobile")
    if _BEARER_RE.search(raw):
        labels.append("bearer_token")
    if _API_KEY_PATTERN_RE.search(raw):
        labels.append("api_key_pattern")
    if _JWT_RE.search(raw):
        labels.append("jwt")
    if _CREDENTIAL_KV_RE.search(raw):
        labels.append("credential_kv")
    if _WINDOWS_USER_PATH_RE.search(raw):
        labels.append("windows_user_path")
    if _POSIX_HOME_PATH_RE.search(raw):
        labels.append("posix_home_path")
    if _PRIVATE_IP_RE.search(raw):
        labels.append("private_ip")
    key = (os.environ.get(J.JEV_API_KEY_ENV) or "").strip()
    if len(key) >= 8 and key in raw:
        labels.append("api_key_literal")
    return sorted(set(labels))


def find_sensitive_in_record(record: object) -> list[str]:
    """扫描记录里的所有字符串值；输出 ``字段路径: 类型标签``，不含敏感值。"""
    findings: list[str] = []
    for path, text in _iter_string_values(record):
        for label in find_sensitive(text):
            findings.append(f"{path}: {label}")
    return findings


def sanitize_trace_value(value: object, *, max_chars: int = 500) -> object:
    """递归脱敏任意 JSON 值；保持数字/布尔/None 原样。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_trace_text(value, max_chars=max_chars)
    if isinstance(value, Mapping):
        return {
            redact_trace_text(key, max_chars=80): sanitize_trace_value(item, max_chars=max_chars)
            for key, item in list(value.items())[:64]
        }
    if isinstance(value, (list, tuple)):
        items = [sanitize_trace_value(item, max_chars=max_chars) for item in list(value)[:64]]
        if len(value) > 64:
            items.append(f"…(+{len(value) - 64} items)")
        return items
    return redact_trace_text(value, max_chars=max_chars)


def _scrub_all_strings(value: object, *, max_depth: int = 8) -> object:
    """校验失败时的兜底：把记录里所有字符串替换为占位符，防止敏感值被带出。"""
    if max_depth <= 0:
        return _REDACTED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _REDACTED
    if isinstance(value, Mapping):
        return {str(key): _scrub_all_strings(item, max_depth=max_depth - 1)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_all_strings(item, max_depth=max_depth - 1) for item in value]
    return _REDACTED


def sanitize_trace_record(record: Mapping[str, Any]) -> dict[str, Any]:
    sanitized = sanitize_trace_value(dict(record), max_chars=800)
    if not isinstance(sanitized, dict):
        return {"value": sanitized}
    return sanitized


# ── Trace 数据结构 ──────────────────────────────────────────────────────────


@dataclass(slots=True)
class TraceStep:
    name: str
    latency_ms: int
    status: str = "ok"
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "latency_ms": self.latency_ms,
            "status": self.status,
            "detail": dict(self.detail),
        }


class TraceValidationError(ValueError):
    """Trace 记录不符合 schema 或脱敏检查未通过。"""


TraceFieldType: TypeAlias = type | tuple[type, ...]
REQUIRED_TRACE_FIELDS: tuple[tuple[str, TraceFieldType], ...] = (
    ("schema_version", int),
    ("request_id", str),
    ("timestamp", str),
    ("mode", str),
    ("endpoint", str),
    ("model", str),
    ("model_alias", str),
    ("total_latency_ms", (int, float)),
    ("usage", dict),
    ("input_summary", dict),
    ("http_summary", dict),
    ("output_summary", dict),
    ("gate", dict),
    ("steps", list),
    ("error", str),
)


def validate_trace_record(record: Mapping[str, Any]) -> list[str]:
    """校验 schema 与脱敏结果；返回错误标签列表（不含敏感值）。"""
    errors: list[str] = []
    if not isinstance(record, Mapping):
        return ["record: not a mapping"]
    for name, expected in REQUIRED_TRACE_FIELDS:
        if name not in record:
            errors.append(f"schema: missing {name}")
            continue
        value = record[name]
        if not isinstance(value, expected):
            errors.append(f"schema: {name} has wrong type {type(value).__name__}")
    if isinstance(record.get("total_latency_ms"), (int, float)) and record["total_latency_ms"] < 0:
        errors.append("schema: negative total_latency_ms")
    steps = record.get("steps")
    if isinstance(steps, list):
        for index, step in enumerate(steps):
            if not isinstance(step, Mapping):
                errors.append(f"schema: steps[{index}] not an object")
                continue
            if not isinstance(step.get("name"), str) or not step.get("name"):
                errors.append(f"schema: steps[{index}].name missing")
            latency = step.get("latency_ms")
            if not isinstance(latency, (int, float)) or latency < 0:
                errors.append(f"schema: steps[{index}].latency_ms invalid")
            if not isinstance(step.get("status"), str):
                errors.append(f"schema: steps[{index}].status missing")
    usage = record.get("usage")
    if isinstance(usage, Mapping):
        for key, value in usage.items():
            if not isinstance(value, int) or value < 0:
                errors.append(f"schema: usage.{key} must be a non-negative int")
    for finding in find_sensitive_in_record(record):
        errors.append(f"sensitive: {finding}")
    return errors


def write_trace_record(
    record: Mapping[str, Any], path: str | Path | None = None
) -> Path:
    """脱敏 → 校验 → 追加写 JSONL。<b>校验失败抛 TraceValidationError，不落盘</b>。"""
    target = Path(path) if path is not None else default_trace_path()
    sanitized = sanitize_trace_record(record)
    errors = validate_trace_record(sanitized)
    if errors:
        # 兜底：若脱敏规则漏掉了敏感值，清空所有字符串后仍不写盘。
        scrubbed = _scrub_all_strings(sanitized)
        safe = scrubbed if isinstance(scrubbed, Mapping) else {"value": scrubbed}
        sanitized = sanitize_trace_record(safe)
        sanitized["validation_errors"] = errors
        raise TraceValidationError("; ".join(errors))
    sanitized["sensitive_check"] = "passed"
    line = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _TRACE_WRITE_LOCK, open(target, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError as exc:
        raise TraceValidationError(f"trace write failed: {type(exc).__name__}") from exc
    return target


def default_trace_path() -> Path:
    """默认 Trace 落盘位置：与 shadow 日志同目录（``<data>/jev_trace.jsonl``）。"""
    return J.shadow_log_path().parent / DEFAULT_TRACE_FILENAME


def check_trace_file(path: str | Path) -> tuple[int, list[str]]:
    """逐行检查已有 JSONL Trace 文件；返回 (总行数, 错误列表)。"""
    target = Path(path)
    if not target.is_file():
        return 0, [f"file not found: {target}"]
    count = 0
    errors: list[str] = []
    with open(target, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            count += 1
            try:
                record = json.loads(line)
            except ValueError:
                errors.append(f"line {line_no}: invalid JSON")
                continue
            if not isinstance(record, dict):
                errors.append(f"line {line_no}: not a JSON object")
                continue
            for error in validate_trace_record(record):
                errors.append(f"line {line_no}: {error}")
    return count, errors


# ── 判决链路 Trace 包装（不修改 jev_judge.py）────────────────────────────────


def _ms_since(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _elapsed_ms(t0: float) -> int:
    return max(0, int((time.perf_counter() - t0) * 1000))


def _summarize_state(state: Mapping[str, Any] | None, state_text: str) -> dict[str, Any]:
    src = state if isinstance(state, Mapping) else {}
    ocr = src.get("ocr_text")
    events = src.get("recent_events")
    missing_line = ""
    for line in state_text.splitlines():
        if line.startswith("NOT AVAILABLE IN THIS DATA"):
            missing_line = line
            break
    return {
        "state_keys": sorted(str(key) for key in src),
        "state_chars": len(state_text),
        "state_preview": redact_trace_text(state_text, max_chars=240),
        "ocr_text_chars": len(ocr) if isinstance(ocr, str) else 0,
        "recent_events_count": len(events) if isinstance(events, (list, tuple)) else 0,
        "missing_line": redact_trace_text(missing_line, max_chars=240),
    }


def _summarize_verdict(verdict: J.JudgeVerdict) -> dict[str, Any]:
    return {
        "worth_clipping": bool(verdict.worth_clipping),
        "p_clip": verdict.p_clip,
        "excitement": verdict.excitement,
        "reason": redact_trace_text(verdict.reason, max_chars=80),
        "confidence": verdict.confidence,
        "source": verdict.source,
        "model": redact_trace_text(verdict.model, max_chars=80),
        "error": redact_trace_text(verdict.error, max_chars=240),
    }


def _call_with_transport(
    payload: dict[str, Any],
    *,
    api_key: str,
    timeout: float,
    transport: Callable[..., J._HttpOutcome],
    attempts: list[dict[str, Any]],
) -> J._HttpOutcome:
    """与 ``jev_judge.call_jev`` 相同的重试策略，但允许注入 mock transport。"""
    deadline = time.monotonic() + max(0.0, timeout)
    attempt = 0
    outcome = J._HttpOutcome(None, None, "timeout")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return outcome if outcome.error else J._HttpOutcome(None, None, "timeout")
        t0 = time.perf_counter()
        outcome = transport(payload, api_key=api_key, timeout=remaining)
        attempts.append({
            "attempt": len(attempts) + 1,
            "latency_ms": _elapsed_ms(t0),
            "status": outcome.status,
            "error": redact_trace_text(outcome.error, max_chars=160),
        })
        if not outcome.error:
            return outcome
        status = outcome.status or 0
        if status in J._CONFIG_ERROR_STATUS or status not in J._RETRYABLE_STATUS:
            return outcome
        if attempt >= J._MAX_RETRIES:
            return outcome
        attempt += 1
        if not J._backoff(deadline, attempt):
            return outcome


def traced_judge_round(
    state: dict[str, Any],
    *,
    timeout: float = J.DEFAULT_TIMEOUT_SEC,
    min_confidence: float = J.DEFAULT_MIN_CONFIDENCE,
    mode: str = "live",
    trace_path: str | Path | None = None,
    transport: Callable[..., J._HttpOutcome] | None = None,
    api_key_override: str | None = None,
) -> tuple[J.JudgeVerdict, dict[str, Any]]:
    """镜像 ``judge_round`` 并产出结构化 Trace 记录。

    * ``transport`` 仅用于离线/故障注入自检；默认使用 ``jev_judge._http_post``。
    * 判决层异常语义与 ``judge_round`` 一致：**绝不抛异常**，失败折叠进 verdict。
    * Trace 写盘失败不会影响 verdict；返回记录的 ``trace_error`` 会标明原因。
    """
    started = time.monotonic()
    request_id = f"jev-{uuid.uuid4().hex[:12]}"
    steps: list[TraceStep] = []
    attempts: list[dict[str, Any]] = []
    state_text = ""
    payload: dict[str, Any] | None = None
    outcome: J._HttpOutcome | None = None
    verdict: J.JudgeVerdict
    gate_reason = ""
    trace_error = ""
    budget = try_float(timeout)
    if budget is None or budget <= 0:
        budget = J.DEFAULT_TIMEOUT_SEC

    try:
        t0 = time.perf_counter()
        state_text = J.build_state_text(state)
        steps.append(TraceStep("prepare_state", _elapsed_ms(t0), "ok"))

        t0 = time.perf_counter()
        api_key = api_key_override if api_key_override is not None else J._read_api_key()
        if not api_key:
            steps.append(TraceStep(
                "auth", _elapsed_ms(t0), "disabled",
                {"error": f"missing {J.JEV_API_KEY_ENV}"},
            ))
            verdict = J._failed_verdict(
                started, source=J.SOURCE_DISABLED, error=f"missing {J.JEV_API_KEY_ENV}"
            )
        else:
            steps.append(TraceStep("auth", _elapsed_ms(t0), "ok"))
            t0 = time.perf_counter()
            payload = J.build_payload(state)
            payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            steps.append(TraceStep(
                "build_payload", _elapsed_ms(t0), "ok",
                {
                    "model": payload.get("model", ""),
                    "question_keys": sorted(str(k) for k in dict(payload.get("questions") or {})),
                    "payload_bytes": payload_bytes,
                },
            ))

            t0 = time.perf_counter()
            post = transport if transport is not None else J._http_post
            outcome = _call_with_transport(
                payload, api_key=api_key, timeout=budget, transport=post, attempts=attempts,
            )
            http_latency = _elapsed_ms(t0)
            if outcome.error:
                redacted_error = J._safe(outcome.error)
                if outcome.status in J._CONFIG_ERROR_STATUS:
                    source = J.SOURCE_DISABLED
                else:
                    source = J.SOURCE_ERROR
                verdict = J._failed_verdict(started, source=source, error=redacted_error)
                steps.append(TraceStep(
                    "http_call", http_latency, "error",
                    {
                        "status": outcome.status,
                        "attempt_count": len(attempts),
                        "attempts": attempts,
                        "error": redact_trace_text(outcome.error, max_chars=160),
                    },
                ))
            else:
                steps.append(TraceStep(
                    "http_call", http_latency, "ok",
                    {
                        "status": outcome.status,
                        "attempt_count": len(attempts),
                        "attempts": attempts,
                    },
                ))
                t0 = time.perf_counter()
                try:
                    verdict = J._verdict_from_response(outcome.payload or {}, started=started)
                    steps.append(TraceStep(
                        "parse_response", _elapsed_ms(t0), "ok",
                        {
                            "model": verdict.model,
                            "p_clip": verdict.p_clip,
                            "excitement": verdict.excitement,
                            "reason": verdict.reason,
                        },
                    ))
                except J._JevResponseError as exc:
                    error_text = J._safe(exc)
                    verdict = J._failed_verdict(
                        started, source=J.SOURCE_ERROR, error=error_text,
                    )
                    steps.append(TraceStep(
                        "parse_response", _elapsed_ms(t0), "error",
                        {"error": redact_trace_text(error_text, max_chars=160)},
                    ))

        t0 = time.perf_counter()
        gate_reason = J.gate_out_reason(verdict, min_confidence)
        steps.append(TraceStep(
            "gate_decision", _elapsed_ms(t0), "ok",
            {"gated": bool(gate_reason), "min_confidence": min_confidence},
        ))
    except Exception as exc:  # 兜底：与 judge_round 一致，不向调用方抛异常
        escaped = J._safe(f"{type(exc).__name__}: {exc}")
        steps.append(TraceStep(
            "internal_error", _ms_since(started), "error",
            {"error": redact_trace_text(escaped, max_chars=160)},
        ))
        try:
            verdict = J._failed_verdict(started, source=J.SOURCE_ERROR, error=escaped)
            gate_reason = J.gate_out_reason(verdict, min_confidence)
        except Exception:
            verdict = J.JudgeVerdict(
                worth_clipping=False, p_clip=0.0, excitement=0.0, reason="",
                confidence=0.0, model=J.JEV_MODEL, latency_ms=_ms_since(started),
                usage={}, source=J.SOURCE_ERROR, error=redact_trace_text(escaped),
            )

    input_summary = _summarize_state(state, state_text) if state_text else {
        "state_keys": sorted(str(key) for key in (state or {})),
        "state_chars": 0,
        "state_preview": "",
        "ocr_text_chars": 0,
        "recent_events_count": 0,
        "missing_line": "",
    }
    http_summary = {
        "status": outcome.status if outcome is not None else None,
        "attempt_count": len(attempts),
        "attempts": attempts,
        "error": redact_trace_text(outcome.error, max_chars=160) if outcome else "",
    }
    usage = {
        "input_tokens": try_int((verdict.usage or {}).get("input_tokens")) or 0,
        "output_tokens": try_int((verdict.usage or {}).get("output_tokens")) or 0,
    }
    total_latency_ms = max(_ms_since(started), sum(step.latency_ms for step in steps))
    record: dict[str, Any] = {
        "schema_version": TRACE_SCHEMA_VERSION,
        "request_id": request_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "endpoint": J.JEV_ENDPOINT,
        "model": verdict.model or J.JEV_MODEL,
        "model_alias": J.JEV_MODEL,
        "total_latency_ms": total_latency_ms,
        "usage": usage,
        "input_summary": input_summary,
        "http_summary": http_summary,
        "output_summary": _summarize_verdict(verdict),
        "gate": {
            "min_confidence": min_confidence,
            "gated": bool(gate_reason),
            "reason": redact_trace_text(gate_reason, max_chars=160),
        },
        "steps": [step.as_dict() for step in steps],
        "error": redact_trace_text(verdict.error, max_chars=240),
    }
    sanitized = sanitize_trace_record(record)
    validation_errors = validate_trace_record(sanitized)
    if validation_errors:
        scrubbed = _scrub_all_strings(sanitized)
        safe = scrubbed if isinstance(scrubbed, Mapping) else {"value": scrubbed}
        sanitized = sanitize_trace_record(safe)
        sanitized["trace_error"] = "; ".join(validation_errors)
        trace_error = sanitized["trace_error"]
        return verdict, sanitized
    if trace_path is not None:
        try:
            write_trace_record(sanitized, trace_path)
        except TraceValidationError as exc:
            sanitized["trace_error"] = str(exc)
            trace_error = str(exc)
    if trace_error:
        sanitized["trace_error"] = trace_error
    return verdict, sanitized


__all__ = [
    "DEFAULT_TRACE_FILENAME",
    "REQUIRED_TRACE_FIELDS",
    "TRACE_SCHEMA_VERSION",
    "TraceStep",
    "TraceValidationError",
    "check_trace_file",
    "default_trace_path",
    "find_sensitive",
    "find_sensitive_in_record",
    "redact_trace_text",
    "sanitize_trace_record",
    "sanitize_trace_value",
    "traced_judge_round",
    "validate_trace_record",
    "write_trace_record",
]
