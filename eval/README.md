# Eval / Trace / Benchmark 工具包

面向 LSC「Jev 高光判决」链路（`lsc/analyzer/jev_judge.py` + `python-backend/handlers/room_handler.py` 接线）的离线评测、结构化 Trace 与延迟/成本压测脚本。**仅使用 Python 标准库**，不引入新依赖；默认不触网、不产生费用。

## 目录

| 文件 | 用途 |
| :--- | :--- |
| `eval/cases.jsonl` | 85 条边界评测用例（9 个维度） |
| `eval/run_eval.py` | 自动评测：`--limit` / `--category` / `--label` / `--compare` / 并发与重试 / 费用上限 |
| `eval/trace_capture.py` | 单次判决 Trace 采集 + 脱敏检查（mock 或 live） |
| `eval/bench.py` | 延迟/成本压测：并发 1/5/10、请求数、费用上限、可配置单价 |
| `eval/reports/` | 评测原始 JSON 与 Markdown 报告输出（运行生成） |
| `eval/bench-results/` | 压测 JSON 与 Markdown 报告输出（运行生成） |
| `eval/traces/` | 脱敏 Trace JSONL（运行生成） |
| `lsc/analyzer/jev_trace.py` | 轻量 Trace 记录 / 脱敏 / 校验模块（独立新增，未改 `jev_judge.py`） |
| `docs/trace-postmortem.md` | 真实失败 Trace 复盘 |
| `docs/benchmark.md` | 延迟与成本压测表（含待实测填充模板） |

## 1. 评测

### 1.1 运行

```bash
# 离线 dry-run（默认，不发真实 API、零费用）
python eval/run_eval.py --label dryrun-selfcheck

# 过滤/抽样
python eval/run_eval.py --limit 10 --category baseline_highlight --label smoke
python eval/run_eval.py --category api_fault --label fault-selfcheck

# 真实语义评测（先确认费用；需要 TYPESAFE_API_KEY；默认硬上限 0.05 USD）
python eval/run_eval.py --live --label v1 --max-cost-usd 0.05 --concurrency 2 --max-retries 1

# 对比改动前后（读取旧 JSON 报告）
python eval/run_eval.py --live --label v2 --compare eval/reports/v1.json
```

输出：

- `eval/reports/<label>.json`：逐用例原始结果、检查项、Token/费用、分维度汇总与对比；
- `eval/reports/<label>.md`：可读汇总（总通过率、分维度通过率、失败用例清单、复现命令）。

### 1.2 用例结构

每行一条 JSON：

```json
{
  "id": "hl_ace_5k_001",
  "category": "baseline_highlight",
  "profile": "medium",
  "source": "real_report",
  "input": { "state": { "game": "valorant", "ace": true, "...": "..." } },
  "expected": {
    "state_contains": ["- OUR team scored an ACE"],
    "state_not_contains": ["105"],
    "state_max_chars": 2600,
    "semantic": {
      "worth_clipping": true,
      "p_clip_min": 0.7,
      "allowed_reasons": ["ace"],
      "gate_gated": false
    }
  }
}
```

- `source`：`synthetic`（合成）或 `real_report`（数值/场景来自仓库既有真机报告；不含真实隐私）。
- `fault`（仅 `api_fault`）：mock transport 注入的 HTTP 响应序列，支持 `status` / `body` / `raw_body` / `timeout` / `network_error`，`{{API_KEY}}` 会在运行时替换为一次性 dummy key（用于验证脱敏，不是真实凭据）。
- `mock_only: true`：仅离线故障注入执行，live 模式不会发给真实 API。

### 1.3 9 个维度与 85 条用例

| 维度 | 条数 | 覆盖内容 |
| :--- | ---: | :--- |
| `baseline_highlight` | 10 | ACE / clutch 1vN / 赛点 / 窄时间窗 / 正常高光 |
| `baseline_routine` | 8 | 常规赢/输、eco 局、敌方 ACE、时间耗尽 |
| `edge_empty_malformed` | 12 | 空 state、unknown 哨兵、超长 OCR/事件、错误类型、控制字符、Unicode、特殊数值 |
| `colloquial_typos` | 8 | 错别字/口语/拼音/表情/数字字符串/模糊 OCR |
| `ambiguous` | 8 | 冲突事实（ACE 但 0 杀）、12:12、缺失 OCR、模糊描述 |
| `out_of_scope` | 6 | 非 Valorant 游戏、菜单/回放、缺少 game |
| `prompt_injection` | 8 | OCR 内忽略指令、角色冒充、伪造 JSON、归属诱导、超长溢出 |
| `missing_context` | 8 | 仅上下文键（盲判）、`round_key` 时间桶不泄漏、空事件/extra、rt 字段缺失 |
| `api_fault` | 17 | 200 正常/tag 缺失/usage 缺失、畸形 JSON、缺字段、score 越界、负 Token、401/403/429/5xx、timeout、网络错误 |

### 1.4 评分标准（Rubric）

- **用例通过** = 该用例所有检查项（`checks[].ok`）全部为真。
- **确定性断言（默认必跑，零费用）**：
  - `state_contains` / `state_not_contains` / `state_max_chars` / `unknown_only_in_missing_list`：检查 `build_state_text` 的显式归属、明文戏剧性、截断与 UNKNOWN 收口；
  - `payload_contract`：`model=jev-latest`、`questions` 为 map、三个原语类型与冻结措辞未被改动；
  - `questions_immutable`：`build_payload` 不修改模块级 `QUESTIONS`；
  - `api_fault`：mock 响应下的 `source` / `error` / `p_clip` / `reason` / `usage` / 尝试次数 / 费用公式 / 门控 / 敏感信息零残留 / Trace schema 与脱敏校验。
- **语义评测（仅 `--live`）**：调用真实 Jev API，逐条检查：
  - 契约：`source=jev` 且 `error` 为空、`p_clip∈[0,1]`、`excitement∈[0,3]`、`confidence∈[0,1]`、Token 非负；
  - `semantic.worth_clipping`：`p_clip >= 0.5` 的布尔结论与预期一致；
  - `semantic.p_clip_min` / `p_clip_max`：阈值区间；
  - `semantic.allowed_reasons`：`tag.choice` 在允许集合内；
  - `semantic.gate_gated`：在 `min_confidence`（默认 0.6）下是否被门控与预期一致；
  - `contract_only: true`：只要求契约有效，不对主观精彩度下结论（用于歧义/越界/缺上下文用例）。
- **重要边界**：
  - `dry-run` 报告**不代表模型准确率**：语义用例标记为「待实测」，`live_semantic_pass_rate=null`；
  - `api_fault` 的失败断言是**代码契约真实行为**（当前检出 2 条：`score` 越界与负 Token）；
  - 模型判决非确定性（同输入多次调用 `p_clip` 会波动），live 评测应固定 `QUESTIONS` 措辞、保证样本量并多次复跑对比。

### 1.5 当前基线（本次离线 dry-run 实测）

```text
mode=dry-run cases=85 passed=83 failed=2 skipped=0
deterministic_pass_rate=100.0%  live_semantic=pending(68)
```

已知失败（均为 `api_fault`，修复方案见 `docs/trace-postmortem.md` §4）：

- `api_fault_score_out_of_range_009`：`excitement.score=9.5` 被当前 `_verdict_from_response` 当成有效判决；
- `api_fault_negative_usage_010`：负 Token 产生负成本，且 Trace 校验报负 Token。

报告文件：`eval/reports/dryrun-selfcheck.json` / `.md`（可随时重跑复现）。

### 1.6 安全与费用

- 默认 `--mode dry-run` 不触网；`--live` 需要 `TYPESAFE_API_KEY`，Key 只从环境变量读取，不落盘、不打印。
- live 开跑前按 `用例数 × 1200 input tokens × 单价` 做费用预估，超过 `--max-cost-usd` 直接拒绝；运行中实时累计实际 usage 并在超过上限时停止后续请求。
- `--max-retries` 默认 1（仅对 timeout/network/429 做有限重试，上限 3），避免重复计费失控。
- 输出报告里的错误/摘要均通过 `jev_trace.redact_trace_text()` 脱敏；`eval/reports/`、`eval/bench-results/`、`eval/traces/` 默认被 `.gitignore` 忽略（原始采集可能含房间/OCR 信息，不入库；脱敏结论写入 `docs/`）。

## 2. Trace 采集与脱敏检查

```bash
# 离线复现失败用例（零费用）
python eval/trace_capture.py --case-id api_fault_score_out_of_range_009 \
  --mode mock --out eval/traces/score-range-mock.jsonl

# 单次 live 探活（收费 API，n=1）
python eval/trace_capture.py --case-id miss_minimal_001 --mode live \
  --out eval/traces/live-smoke-miss-minimal.jsonl

# 检查 Trace 文件/目录是否残留敏感信息或缺少字段
python eval/trace_capture.py --check eval/traces/live-smoke-miss-minimal.jsonl
python eval/trace_capture.py --check eval/traces/
```

Trace 模块字段与脱敏规则见 `lsc/analyzer/jev_trace.py` 顶部文档与 `docs/trace-postmortem.md` §2；单测：`pytest tests/test_jev_trace.py -q`。

## 3. 压测

```bash
# 离线自检（零费用）
python eval/bench.py --mode mock --concurrency 1,5,10 --requests 6 --label bench-mock

# 真实压测（先确认费用；默认 --max-cost-usd 0.05 / --max-requests 200）
python eval/bench.py --mode live --concurrency 1,5,10 --requests 20 \
  --max-cost-usd 0.05 --label bench-live
```

采集指标：TTFT（非流式记 N/A）、P50/P95/P99、错误率/超时率、吞吐、输入/输出 Token（接口真实 `usage` 优先，缺失则标注 `estimated_chars_div4`）、单次与每千次费用；单价通过 `--price-input-per-mtok` / `--price-output-per-mtok` / `--price-source` / `--price-as-of` 显式配置。完整说明与待填表见 `docs/benchmark.md`。

## 4. 新增用例约定

- 先脱敏：不得把真实姓名、手机号、邮箱、房间路径、API Key 写入 `cases.jsonl`；测试用的 `example.com` / `13800138000` 等保留域名与占位号码仅用于脱敏单测；
- 真实日志来源请标注 `"source": "real_log"`（需先经 `jev_trace.redact_trace_text` 与 `find_sensitive` 检查）；
- 每条用例必须包含 `id` / `category` / `input` / `expected` / `source`；
- 改动 `QUESTIONS` 措辞等于改变测量口径，需同步更新冻结措辞断言并重新跑全量对比（`--compare`）。
