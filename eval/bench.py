#!/usr/bin/env python3
"""LSC 高光判决（Jev）端到端延迟与成本压测脚本。

默认 ``--mode mock`` 是**离线脚本自检**：本地合成桩返回固定 200 响应（0 token、
不发网络请求），只验证采样、并发、分位数与报告生成，**不是真实模型测量**。
真实压测必须显式传 ``--mode live``，并受 ``--max-cost-usd`` / ``--max-requests``
双重硬上限保护；API key 只从环境变量 ``TYPESAFE_API_KEY`` 读取，绝不写入报告。

用法::

    # 离线自检（不产生费用）
    python eval/bench.py --mode mock --requests 6 --concurrency 1

    # 真实压测（确认费用上限后）
    python eval/bench.py --mode live --concurrency 1,5,10 --requests 20 \
        --max-cost-usd 0.05 --label bench-v1

输出：``<out-dir>/<label>.json`` 与 ``<out-dir>/<label>.md``。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import platform
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lsc.analyzer import jev_judge as J
from lsc.analyzer import jev_trace as T

CASES_DEFAULT = ROOT / "eval" / "cases.jsonl"
OUT_DEFAULT = ROOT / "eval" / "bench-results"
_LOG = logging.getLogger("eval.bench")

DEFAULT_PRICE_SOURCE = (
    "TypeSafe SystemOne 官方 openapi Usage 口径：按 input token 计费，output 免费；"
    "仓库 docs/reports/jev-integration.md §5 记录 input 单价 0.042 USD / 百万 token"
)
DEFAULT_PRICE_AS_OF = "2026-09-20"
MOCK_BODY = {
    "model": "mock-stub",
    "answers": {
        "worth_clipping": {"type": "noul", "noul": 0.91},
        "excitement": {"type": "score", "score": 2.86, "confidence": 0.86},
        "tag": {"type": "choice", "choice": "clutch"},
    },
    "usage": {"input_tokens": 0, "output_tokens": 0},
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_cases(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SystemExit(f"cases file not found: {path}")
    cases: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            case = json.loads(line)
            if not isinstance(case, dict):
                continue
            if case.get("fault") or case.get("mock_only"):
                continue
            if not isinstance(case.get("input"), dict) or "state" not in case["input"]:
                continue
            cases.append(case)
    if not cases:
        raise SystemExit(f"{path}: no live-eligible cases")
    return cases


def _profile_of(case: dict[str, Any]) -> str:
    profile = str(case.get("profile") or "").strip().lower()
    if profile in {"short", "medium", "long"}:
        return profile
    state_text = J.build_state_text(case["input"]["state"])
    if len(state_text) < 900:
        return "short"
    if len(state_text) < 1600:
        return "medium"
    return "long"


def _select_sample(
    cases: list[dict[str, Any]],
    requests: int,
    seed: int,
    category: str | None,
    profile: str | None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    filtered = cases
    if category:
        wanted = {part.strip() for part in category.split(",") if part.strip()}
        filtered = [case for case in filtered if case.get("category") in wanted]
    if profile:
        filtered = [case for case in filtered if _profile_of(case) == profile]
    if not filtered:
        raise SystemExit("no cases left after --category/--profile filter")
    groups: dict[str, list[dict[str, Any]]] = {}
    for case in filtered:
        groups.setdefault(_profile_of(case), []).append(case)
    rng = random.Random(seed)
    for items in groups.values():
        rng.shuffle(items)
    ordered_profiles = [name for name in ("short", "medium", "long") if name in groups]
    sequence: list[dict[str, Any]] = []
    cursors = {name: 0 for name in ordered_profiles}
    while len(sequence) < requests:
        for name in ordered_profiles:
            if len(sequence) >= requests:
                break
            items = groups[name]
            sequence.append(items[cursors[name] % len(items)])
            cursors[name] += 1
    counts: dict[str, int] = {}
    for case in sequence:
        key = _profile_of(case)
        counts[key] = counts.get(key, 0) + 1
    return sequence, counts


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        value = ordered[int(rank)]
    else:
        value = ordered[low] * (high - rank) + ordered[high] * (rank - low)
    return round(float(value), 2)


def _parse_concurrency(value: str) -> list[int]:
    values: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parsed = int(part)
        except ValueError as exc:
            raise SystemExit(f"invalid --concurrency value: {part}") from exc
        if parsed < 1 or parsed > 20:
            raise SystemExit("--concurrency values must be in 1..20")
        if parsed not in values:
            values.append(parsed)
    if not values:
        raise SystemExit("--concurrency must contain at least one value")
    return values


def _estimate_tokens_from_state(case: dict[str, Any]) -> int:
    try:
        text = J.build_state_text(case["input"]["state"])
    except Exception:
        text = ""
    # 仅当接口未返回 usage 时使用，明确标注 estimated_chars_div4。
    return max(0, len(text) // 4)


def _tokens_and_source(
    verdict: J.JudgeVerdict, case: dict[str, Any]
) -> tuple[int, int, str]:
    usage = verdict.usage if isinstance(verdict.usage, dict) else {}
    has_usage = "input_tokens" in usage or "output_tokens" in usage
    if verdict.source == J.SOURCE_JEV and not verdict.error and has_usage:
        try:
            return max(0, int(usage.get("input_tokens") or 0)), max(
                0, int(usage.get("output_tokens") or 0)
            ), "api_usage"
        except (TypeError, ValueError):
            pass
    if verdict.error or verdict.source != J.SOURCE_JEV:
        return 0, 0, "none_error"
    return _estimate_tokens_from_state(case), 0, "estimated_chars_div4"


def _mock_transport(payload: dict[str, Any], *, api_key: str, timeout: float) -> J._HttpOutcome:
    return J._HttpOutcome(MOCK_BODY, 200, "")


def _run_one_request(
    case: dict[str, Any],
    args: argparse.Namespace,
    price_input: float,
    price_output: float,
    cost_lock: threading.Lock,
    cost_state: dict[str, Any],
) -> dict[str, Any]:
    with cost_lock:
        if cost_state.get("aborted"):
            return {"status": "skipped_cost_cap", "latency_ms": 0.0, "error": "cost_cap",
                    "timeout": False, "input_tokens": 0, "output_tokens": 0,
                    "usage_source": "none_error", "cost_usd": 0.0, "model": ""}
    state = case["input"]["state"]
    started = time.perf_counter()
    if args.mode == "mock":
        verdict, trace = T.traced_judge_round(
            state, timeout=args.timeout, mode="mock", transport=_mock_transport,
            api_key_override="bench-mock-dummy-key",
        )
        wall_ms = (time.perf_counter() - started) * 1000.0
        model = trace.get("model", "")
    else:
        attempts = 0
        while True:
            verdict = J.judge_round(state, timeout=args.timeout)
            attempts += 1
            if attempts > args.retries or not (
                verdict.error.startswith("timeout") or verdict.error.startswith("network:")
            ):
                break
            time.sleep(min(2.0, 0.5 * attempts))
        wall_ms = (time.perf_counter() - started) * 1000.0
        model = verdict.model
    if args.mode == "mock":
        input_tokens, output_tokens, usage_source = 0, 0, "mock_stub_zero"
    else:
        input_tokens, output_tokens, usage_source = _tokens_and_source(verdict, case)
    cost = input_tokens / 1_000_000 * price_input + output_tokens / 1_000_000 * price_output
    with cost_lock:
        cost_state["cost"] = float(cost_state.get("cost", 0.0)) + cost
        if cost_state["cost"] > args.max_cost_usd:
            cost_state["aborted"] = True
    error = verdict.error or ""
    is_error = verdict.source != J.SOURCE_JEV or bool(verdict.error)
    is_timeout = "timeout" in error.lower()
    return {
        "status": "error" if is_error else "ok",
        "latency_ms": round(wall_ms, 2),
        "error": T.redact_trace_text(error, max_chars=160),
        "timeout": is_timeout,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "usage_source": usage_source,
        "cost_usd": cost,
        "model": T.redact_trace_text(model, max_chars=80),
        "error_kind": verdict.source if is_error else "",
    }


def _run_phase(
    concurrency: int,
    sample: list[dict[str, Any]],
    args: argparse.Namespace,
    price_input: float,
    price_output: float,
    cost_lock: threading.Lock,
    cost_state: dict[str, Any],
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    results_lock = threading.Lock()
    next_index = {"value": 0}
    index_lock = threading.Lock()

    def warmup_once() -> None:
        if args.warmup <= 0:
            return
        for i in range(args.warmup):
            case = sample[i % len(sample)]
            _run_one_request(case, args, price_input, price_output, cost_lock, cost_state)

    warmup_once()
    wall_started = time.perf_counter()

    def worker() -> None:
        while True:
            with index_lock:
                if next_index["value"] >= args.requests:
                    return
                index = next_index["value"]
                next_index["value"] += 1
            case = sample[index % len(sample)]
            result = _run_one_request(
                case, args, price_input, price_output, cost_lock, cost_state,
            )
            with results_lock:
                results.append(result)

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker) for _ in range(concurrency)]
        for future in futures:
            future.result()
    wall_time = max(1e-9, time.perf_counter() - wall_started)

    completed = [item for item in results if item["status"] != "skipped_cost_cap"]
    skipped = len(results) - len(completed)
    errors = [item for item in completed if item["status"] == "error"]
    timeouts = [item for item in completed if item["timeout"]]
    successes = [item for item in completed if item["status"] == "ok"]
    latencies_all = [float(item["latency_ms"]) for item in completed]
    latencies_success = [float(item["latency_ms"]) for item in successes]
    input_total = sum(int(item["input_tokens"]) for item in completed)
    output_total = sum(int(item["output_tokens"]) for item in completed)
    usage_sources = {item["usage_source"] for item in completed}
    if not completed:
        usage_source = "none"
    elif usage_sources == {"api_usage"}:
        usage_source = "api_usage"
    elif "api_usage" in usage_sources and len(usage_sources) > 1:
        usage_source = "mixed"
    elif usage_sources == {"estimated_chars_div4"}:
        usage_source = "estimated_chars_div4"
    else:
        usage_source = ",".join(sorted(usage_sources))
    cost_total = sum(float(item["cost_usd"]) for item in completed)
    models = sorted({item["model"] for item in successes if item.get("model")})
    return {
        "concurrency": concurrency,
        "warmup": args.warmup,
        "requested": args.requests,
        "completed": len(completed),
        "skipped_cost_cap": skipped,
        "ok": len(successes),
        "errors": len(errors),
        "timeouts": len(timeouts),
        "success_rate": round(len(successes) / len(completed), 4) if completed else None,
        "error_rate": round(len(errors) / len(completed), 4) if completed else None,
        "timeout_rate": round(len(timeouts) / len(completed), 4) if completed else None,
        "ttft_ms": None,
        "ttft_note": "non-streaming JSON endpoint; TTFT not applicable",
        "latency_all_ms": {
            "p50": _percentile(latencies_all, 50),
            "p95": _percentile(latencies_all, 95),
            "p99": _percentile(latencies_all, 99),
            "min": round(min(latencies_all), 2) if latencies_all else None,
            "max": round(max(latencies_all), 2) if latencies_all else None,
        },
        "latency_success_ms": {
            "p50": _percentile(latencies_success, 50),
            "p95": _percentile(latencies_success, 95),
            "p99": _percentile(latencies_success, 99),
        },
        "throughput_rps": round(len(completed) / wall_time, 4) if completed else 0.0,
        "wall_time_sec": round(wall_time, 4),
        "input_tokens": {
            "total": input_total,
            "mean": round(input_total / len(completed), 2) if completed else None,
        },
        "output_tokens": {
            "total": output_total,
            "mean": round(output_total / len(completed), 2) if completed else None,
        },
        "usage_source": usage_source,
        "cost_usd": round(cost_total, 8),
        "cost_per_request_usd": round(cost_total / len(completed), 8) if completed else None,
        "cost_per_1000_requests_usd": round(cost_total / len(completed) * 1000, 6)
        if completed else None,
        "models_observed": models,
        "errors_preview": [item["error"] for item in errors[:5] if item.get("error")],
    }


def _markdown_report(report: dict[str, Any]) -> str:
    lines: list[str] = [f"# Benchmark Report — {report['label']}", ""]
    if not report["is_real_measurement"]:
        lines.append("> **口径说明（mock 自检）**：本报告使用本地合成桩（0 token、无真实网络），"
                     "**不是真实模型延迟或成本测量**；仅用于验证压测脚本、并发控制与统计口径。"
                     "真实压测请使用 `--mode live` 重新生成。")
    else:
        lines.append("> **口径说明（live）**：本报告来自真实 SystemOne API 调用；Token 用量来自接口 "
                     "`usage` 字段（若缺失会标注估算口径）；费用按下方可配置单价计算。")
    lines.append("")
    lines.append("## 测试环境与配置")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| :--- | :--- |")
    lines.append(f"| 生成时间 (UTC) | {report['generated_at']} |")
    lines.append(f"| 模式 | `{report['mode']}`（真实测量={report['is_real_measurement']}） |")
    lines.append(f"| 端点 / 模型别名 | `{report['environment']['endpoint']}` / `{report['environment']['model_alias']}` |")
    lines.append(f"| 观测到的模型版本 | {', '.join(report['environment']['models_observed']) or '—'} |")
    lines.append(f"| 并发度 | {report['environment']['concurrency_list']} |")
    lines.append(f"| 每并发度请求数 / warmup | {report['environment']['requests_per_concurrency']} / {report['environment']['warmup_per_concurrency']} |")
    lines.append(f"| 缓存状态 | {report['environment']['cache_state']} |")
    lines.append(f"| 流式 / TTFT | 非流式；{report['environment']['ttft_note']} |")
    lines.append(f"| 运行环境 | Python {report['environment']['python']} / {report['environment']['os']} |")
    lines.append(f"| 样本来源 | `{report['samples']['cases_file']}`；profile 分布 {report['samples']['sample_profile_counts']}；seed={report['samples']['seed']} |")
    lines.append(f"| 单价（input / output） | {report['pricing']['input_usd_per_mtok']} / {report['pricing']['output_usd_per_mtok']} USD per 1M tokens |")
    lines.append(f"| 价格来源 / 日期 | {report['pricing']['price_source']} / {report['pricing']['price_as_of']} |")
    lines.append("")
    lines.append("## 延迟与成本")
    lines.append("")
    lines.append("| 并发度 | 完成/请求 | 成功率 | 错误率 | 超时率 | TTFT | P50 (ms) | P95 (ms) | P99 (ms) | 吞吐 (req/s) | 输入Token均值 | 输出Token均值 | Token来源 | 单次成本 (USD) | 每千次成本 (USD) |")
    lines.append("| ---: | :---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | ---: | ---: |")
    for phase in report["phases"]:
        lat = phase["latency_all_ms"]
        lines.append(
            f"| {phase['concurrency']} | {phase['completed']}/{phase['requested']} | "
            f"{_pct(phase['success_rate'])} | {_pct(phase['error_rate'])} | "
            f"{_pct(phase['timeout_rate'])} | N/A | {_num(lat['p50'])} | {_num(lat['p95'])} | "
            f"{_num(lat['p99'])} | {phase['throughput_rps']} | "
            f"{_num(phase['input_tokens']['mean'])} | {_num(phase['output_tokens']['mean'])} | "
            f"`{phase['usage_source']}` | {_num(phase['cost_per_request_usd'], 6)} | "
            f"{_num(phase['cost_per_1000_requests_usd'], 4)} |"
        )
    lines.append("")
    lines.append("- 延迟分位基于**全部已完成请求**（含错误响应）；仅成功请求的 P50/P95/P99 见 JSON `latency_success_ms`。")
    totals = report["totals"]
    lines.append(
        f"- 总费用（本次运行，含 warmup）：`{totals['cost_usd']:.8f} USD`；"
        f"总完成请求：{totals['completed']}；错误：{totals['errors']}；超时：{totals['timeouts']}。"
    )
    if report["mode"] == "mock":
        lines.append("- mock 模式使用 0 token 合成桩，费用恒为 0，延迟仅为本地函数开销。")
    lines.append("")
    lines.append("## 复现")
    lines.append("")
    lines.append("```bash")
    lines.append("# 离线自检（零费用）")
    lines.append("python eval/bench.py --mode mock --concurrency 1,5,10 --requests 6 --label bench-mock")
    lines.append("# 真实压测（先确认费用上限；需要 TYPESAFE_API_KEY）")
    lines.append("python eval/bench.py --mode live --concurrency 1,5,10 --requests 20 --max-cost-usd 0.05 --label bench-live")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return str(value)


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LSC Jev 判决延迟与成本压测")
    parser.add_argument("--cases", default=str(CASES_DEFAULT), help="用例 JSONL 路径")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock",
                        help="mock（默认，离线自检）或 live（真实 API）")
    parser.add_argument("--concurrency", default="1",
                        help="并发度，可逗号分隔多个阶段，例如 1,5,10；默认 1")
    parser.add_argument("--requests", type=int, default=10, help="每个并发阶段的请求数（默认 10）")
    parser.add_argument("--warmup", type=int, default=0, help="每个并发阶段的 warmup 请求数（默认 0）")
    parser.add_argument("--retries", type=int, default=0,
                        help="单请求瞬时错误重试次数（默认 0，避免额外费用；上限 2）")
    parser.add_argument("--timeout", type=float, default=J.DEFAULT_TIMEOUT_SEC,
                        help="单次判决超时预算（秒）")
    parser.add_argument("--max-cost-usd", type=float, default=0.05,
                        help="整次运行费用硬上限 USD（默认 0.05）")
    parser.add_argument("--max-requests", type=int, default=200,
                        help="整次运行请求总数硬上限（默认 200，含 warmup）")
    parser.add_argument("--price-input-per-mtok", type=float, default=J.INPUT_USD_PER_MTOK,
                        help="input token 单价 USD / 百万 token（可配置）")
    parser.add_argument("--price-output-per-mtok", type=float, default=0.0,
                        help="output token 单价 USD / 百万 token（默认 0，按官方口径 output 免费）")
    parser.add_argument("--price-source", default=DEFAULT_PRICE_SOURCE, help="价格来源说明")
    parser.add_argument("--price-as-of", default=DEFAULT_PRICE_AS_OF, help="价格日期")
    parser.add_argument("--category", default=None, help="按 category 过滤样本（逗号分隔）")
    parser.add_argument("--profile", choices=["short", "medium", "long"], default=None,
                        help="只压测某一长度档")
    parser.add_argument("--seed", type=int, default=42, help="采样随机种子")
    parser.add_argument("--label", default="", help="版本标识/报告名；默认时间戳")
    parser.add_argument("--out-dir", default=str(OUT_DEFAULT), help="报告输出目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    concurrencies = _parse_concurrency(args.concurrency)
    if args.requests < 1:
        parser.error("--requests must be positive")
    if args.warmup < 0:
        parser.error("--warmup must be non-negative")
    if args.retries < 0 or args.retries > 2:
        parser.error("--retries must be between 0 and 2")
    if args.max_cost_usd < 0:
        parser.error("--max-cost-usd must be non-negative")
    if args.max_requests < 1:
        parser.error("--max-requests must be positive")
    total_requests = len(concurrencies) * (args.requests + args.warmup)
    if total_requests > args.max_requests:
        parser.error(f"total requests {total_requests} exceeds --max-requests {args.max_requests}")
    if args.mode == "live" and not (os.environ.get(J.JEV_API_KEY_ENV) or "").strip():
        _LOG.error("live 模式需要环境变量 %s；未设置时不发起任何请求", J.JEV_API_KEY_ENV)
        return 2
    # 保守预估（2000 input tokens/req），只用于开跑前费用门禁；实际以 usage 为准。
    estimated_max_cost = total_requests * 2000 / 1_000_000 * args.price_input_per_mtok
    if args.mode == "live" and estimated_max_cost > args.max_cost_usd:
        _LOG.error(
            "预计费用上限 %.6f USD 超过 --max-cost-usd %.6f；请调高上限或减少请求数",
            estimated_max_cost, args.max_cost_usd,
        )
        return 2

    label = args.label.strip() or datetime.now(timezone.utc).strftime("bench-%Y%m%d-%H%M%S")
    cases = _load_cases(Path(args.cases))
    sample, profile_counts = _select_sample(
        cases, args.requests, args.seed, args.category, args.profile,
    )
    cost_lock = threading.Lock()
    cost_state: dict[str, Any] = {"cost": 0.0, "aborted": False}
    phases: list[dict[str, Any]] = []
    observed_models: set[str] = set()
    for concurrency in concurrencies:
        phase = _run_phase(
            concurrency, sample, args, args.price_input_per_mtok,
            args.price_output_per_mtok, cost_lock, cost_state,
        )
        phases.append(phase)
        observed_models.update(phase.get("models_observed") or [])
    with cost_lock:
        total_cost = float(cost_state.get("cost", 0.0))
    totals = {
        "requests": sum(phase["requested"] for phase in phases) + args.warmup * len(phases),
        "completed": sum(phase["completed"] for phase in phases),
        "errors": sum(phase["errors"] for phase in phases),
        "timeouts": sum(phase["timeouts"] for phase in phases),
        "cost_usd": round(total_cost, 8),
    }
    report: dict[str, Any] = {
        "schema_version": 1,
        "label": label,
        "generated_at": _now_iso(),
        "mode": args.mode,
        "is_real_measurement": args.mode == "live",
        "environment": {
            "python": platform.python_version(),
            "os": f"{platform.system()} {platform.release()}",
            "endpoint": J.JEV_ENDPOINT,
            "model_alias": J.JEV_MODEL,
            "models_observed": sorted(observed_models),
            "streaming": False,
            "ttft_note": "non-streaming JSON endpoint; TTFT not applicable",
            "cache_state": "none (no client cache; each request is an independent HTTP POST)",
            "concurrency_list": concurrencies,
            "requests_per_concurrency": args.requests,
            "warmup_per_concurrency": args.warmup,
            "api_key_present": bool((os.environ.get(J.JEV_API_KEY_ENV) or "").strip()),
        },
        "pricing": {
            "input_usd_per_mtok": args.price_input_per_mtok,
            "output_usd_per_mtok": args.price_output_per_mtok,
            "price_source": args.price_source,
            "price_as_of": args.price_as_of,
        },
        "samples": {
            "cases_file": _display_path(Path(args.cases)),
            "sample_profile_counts": profile_counts,
            "seed": args.seed,
            "category_filter": args.category,
            "profile_filter": args.profile,
        },
        "phases": phases,
        "totals": totals,
    }
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "_", label) or "bench"
    json_path = out_dir / f"{safe_label}.json"
    md_path = out_dir / f"{safe_label}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(_markdown_report(report), encoding="utf-8")
    print(f"[bench] mode={args.mode} concurrency={concurrencies} requests={args.requests} "
          f"completed={totals['completed']} errors={totals['errors']} "
          f"cost_usd={totals['cost_usd']:.8f}")
    print(f"[bench] report_json={json_path}")
    print(f"[bench] report_md={md_path}")
    return 0


def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


if __name__ == "__main__":
    raise SystemExit(main())
