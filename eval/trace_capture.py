#!/usr/bin/env python3
"""采集一条脱敏 Trace（单次判决）并检查 Trace 文件脱敏结果。

用于 ``docs/trace-postmortem.md`` 的真实失败复现与复测::

    # 离线复现（mock transport，不触网、零费用）
    python eval/trace_capture.py --case-id api_fault_score_out_of_range_009 \
        --mode mock --out eval/traces/score-range.jsonl

    # 单次真实调用（n=1 探活；仍属于收费 API，按需执行）
    python eval/trace_capture.py --case-id miss_minimal_001 --mode live \
        --out eval/traces/live-smoke.jsonl

    # 检查 Trace 文件是否残留敏感信息 / 缺少字段
    python eval/trace_capture.py --check eval/traces/score-range.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lsc.analyzer import jev_judge as J
from lsc.analyzer import jev_trace as T

CASES_DEFAULT = ROOT / "eval" / "cases.jsonl"
TRACES_DEFAULT = ROOT / "eval" / "traces"
API_KEY_PLACEHOLDER = "{{API_KEY}}"
MOCK_BODY = {
    "model": "jev-mock-stub",
    "answers": {
        "worth_clipping": {"type": "noul", "noul": 0.91},
        "excitement": {"type": "score", "score": 2.86, "confidence": 0.86},
        "tag": {"type": "choice", "choice": "clutch"},
    },
    "usage": {"input_tokens": 0, "output_tokens": 0},
}


def _load_case(path: Path, case_id: str) -> dict[str, Any]:
    if not path.is_file():
        raise SystemExit(f"cases file not found: {path}")
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            case = json.loads(line)
            if isinstance(case, dict) and case.get("id") == case_id:
                return case
    raise SystemExit(f"case id not found: {case_id}")


def _replace_placeholder(value: object, replacement: str) -> object:
    if isinstance(value, str):
        return value.replace(API_KEY_PLACEHOLDER, replacement)
    if isinstance(value, dict):
        return {key: _replace_placeholder(item, replacement) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_placeholder(item, replacement) for item in value]
    return value


def _build_transport(case: dict[str, Any], fake_key: str):
    fault = case.get("fault")
    if not isinstance(fault, dict):
        def ok_transport(payload: dict[str, Any], *, api_key: str, timeout: float):
            return J._HttpOutcome(MOCK_BODY, 200, "")
        return ok_transport
    raw_responses = (
        list(fault.get("responses") or []) if fault.get("type") == "sequence" else [fault]
    )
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


def _print_timeline(trace: dict[str, Any], path: Path | None) -> None:
    print(f"request_id={trace.get('request_id')} mode={trace.get('mode')} "
          f"model={trace.get('model')} total_latency_ms={trace.get('total_latency_ms')}")
    for step in trace.get("steps") or []:
        print(f"  - {step.get('name')}: {step.get('latency_ms')}ms [{step.get('status')}]")
    http = trace.get("http_summary") or {}
    print(f"http: status={http.get('status')} attempts={http.get('attempt_count')}")
    usage = trace.get("usage") or {}
    print(f"usage: input_tokens={usage.get('input_tokens')} output_tokens={usage.get('output_tokens')}")
    out = trace.get("output_summary") or {}
    print(f"output: worth_clipping={out.get('worth_clipping')} p_clip={out.get('p_clip')} "
          f"excitement={out.get('excitement')} reason={out.get('reason')} "
          f"confidence={out.get('confidence')} source={out.get('source')} error={out.get('error')}")
    gate = trace.get("gate") or {}
    print(f"gate: gated={gate.get('gated')} min_confidence={gate.get('min_confidence')} "
          f"reason={gate.get('reason')}")
    if trace.get("trace_error"):
        print(f"trace_error={trace['trace_error']}")
    if path is not None:
        print(f"trace_file={path}")


def _capture(args: argparse.Namespace) -> int:
    cases_path = Path(args.cases)
    case = _load_case(cases_path, args.case_id)
    state = case.get("input", {}).get("state", {})
    if not isinstance(state, dict):
        raise SystemExit(f"case {args.case_id} has no state object")
    out_path = Path(args.out) if args.out else (
        TRACES_DEFAULT / f"{args.case_id}-{args.mode}.jsonl"
    )
    if args.mode == "live":
        if not (os.environ.get(J.JEV_API_KEY_ENV) or "").strip():
            print(f"live 模式需要环境变量 {J.JEV_API_KEY_ENV}", file=sys.stderr)
            return 2
        verdict, trace = T.traced_judge_round(
            state, timeout=args.timeout, min_confidence=args.min_confidence,
            mode="live", trace_path=None,
        )
    else:
        fake_key = "trace_fake_" + uuid.uuid4().hex
        original_key = os.environ.get(J.JEV_API_KEY_ENV)
        original_backoff = J._backoff

        def fast_backoff(deadline: float, attempt: int, retry_after: float | None = None) -> bool:
            return deadline - time.monotonic() > 0

        os.environ[J.JEV_API_KEY_ENV] = fake_key
        J._backoff = fast_backoff
        try:
            transport = _build_transport(case, fake_key)
            verdict, trace = T.traced_judge_round(
                state, timeout=args.timeout, min_confidence=args.min_confidence,
                mode="mock", transport=transport, trace_path=None,
            )
        finally:
            J._backoff = original_backoff
            if original_key is None:
                os.environ.pop(J.JEV_API_KEY_ENV, None)
            else:
                os.environ[J.JEV_API_KEY_ENV] = original_key
    try:
        T.write_trace_record(trace, out_path)
    except T.TraceValidationError as exc:
        print(f"trace validation failed: {exc}", file=sys.stderr)
        _print_timeline(trace, None)
        return 1
    trace = T.sanitize_trace_record(trace)
    if args.print_json:
        print(json.dumps(trace, ensure_ascii=False, indent=2))
    _print_timeline(trace, out_path)
    return 0


def _check(paths: list[str]) -> int:
    failed = False
    for raw_path in paths:
        path = Path(raw_path)
        targets = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
        if not targets:
            print(f"[check] no trace files under {path}")
            failed = True
            continue
        for target in targets:
            count, errors = T.check_trace_file(target)
            if errors:
                failed = True
                print(f"[check] {target}: {count} line(s), {len(errors)} error(s)")
                for error in errors:
                    print(f"  - {error}")
            else:
                print(f"[check] {target}: {count} line(s), OK (schema + redaction passed)")
    return 1 if failed else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="采集/检查 Jev 判决脱敏 Trace")
    parser.add_argument("--check", nargs="+", default=None, metavar="PATH",
                        help="检查一个或多个 Trace JSONL 文件/目录（不采集）")
    parser.add_argument("--cases", default=str(CASES_DEFAULT), help="用例 JSONL 路径")
    parser.add_argument("--case-id", default="miss_minimal_001", help="用例 id")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock",
                        help="mock（离线，默认）或 live（单次真实调用）")
    parser.add_argument("--out", default="", help="输出 JSONL 路径")
    parser.add_argument("--timeout", type=float, default=J.DEFAULT_TIMEOUT_SEC)
    parser.add_argument("--min-confidence", type=float, default=J.DEFAULT_MIN_CONFIDENCE)
    parser.add_argument("--print-json", action="store_true", help="打印脱敏后的 Trace JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.check:
        return _check(args.check)
    return _capture(args)


if __name__ == "__main__":
    raise SystemExit(main())
