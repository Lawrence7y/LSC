# 真实失败 Trace 排查复盘（LSC × Jev 高光判决）

- **复盘日期**：2026-12-23（Asia/Shanghai）
- **范围**：`lsc/analyzer/jev_judge.py` 外部结构化判决链、`python-backend/handlers/room_handler.py` 接线、新增 `lsc/analyzer/jev_trace.py` 轻量 Trace 与脱敏检查
- **证据标记**：
  - **【本次实测】**：本次在当前工作区实际执行代码/API 得到的结果（含一个 live 单次探活）；
  - **【仓库既有实测】**：仓库已有报告记录的真机结果（`docs/reports/jev-integration.md`、`docs/reports/jev-baseline-audit.md`），本次未重跑；
  - **【推断】**：尚未验证的解释或建议，文中明确标注。
- **脱敏声明**：本文所有 Trace 均通过 `lsc/analyzer/jev_trace.py` 脱敏并经 `validate_trace_record()` 检查；不包含 API Key、Token、姓名、手机号、邮箱、内网地址或真实房间路径。引用的 `room_id` 为合成值 `room-demo-01`，`request_id` 为运行时随机值。

---

## 0. 结论摘要

| # | 失败案例 | 状态 | 关键证据 | 根因位置 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | live 判决输入只有 5 个上下文键、无任何回合语义 → 模型盲判 | **未修复**（上游数据缺口） | 本次 live 单次 trace：`p_clip=0.13`、`routine`、`input_tokens=846`、`total_latency_ms=8171`；与仓库既有 20 条真实回合全部 False / P 0.150–0.190 一致 | `python-backend/handlers/room_handler.py:1736` `_jev_round_state` 只透传；上游 `valorant_ocr_rounds.py` 不落盘 `ocr_text`/击杀/比分/ace/clutch |
| 2 | 响应契约校验缺口：`excitement.score=9.5` 被当成有效判决；负 Token 产生负成本 | **已由 Eval 检出，修复待确认** | `python eval/run_eval.py --label dryrun-selfcheck` → 83/85；失败 `api_fault_score_out_of_range_009`、`api_fault_negative_usage_010` | `lsc/analyzer/jev_judge.py:733-735` 只检查 `try_float` 不做 `0..3` 范围校验；`751-754` 未拒绝负 Token |
| 3 | 历史案例：`confidence` 门控误杀高价值回合（已修复） | **已修复（既有记录）** | 真机 13 次调用记录：`matchpoint p_clip=0.87 / confidence=0.00` 被门控；`clutch_1v3 p_clip=0.92 / confidence=0.58` 被门控 | 旧 `gate_out_reason` 用 score-confidence 门控；现行 `jev_judge.py:846-878` 改为只看 `p_clip` |

核心结论：**当前链路的确定性错误处理整体可靠，但 live 判决仍受制于上游输入空洞（无法驱动真实门控）；同时响应解析缺少对 `score` 范围与负 Token 的契约校验，畸形响应会被静默当成有效判决。** 两个问题分别对应评测维度 `missing_context` / `api_fault`。

---

## 1. 核心调用链路与失败模式

### 1.1 调用链路（无 RAG / 多轮 / 工具循环）

```text
room_handler._jev_round_state()             # python-backend/handlers/room_handler.py:1736
  └─ 从 round_data 仅透传 _JEV_PASSTHROUGH_KEYS（1701-1717）
       │
       ▼
jev_judge.build_state_text(state)           # lsc/analyzer/jev_judge.py:355
  └─ 显式归属 + 明文戏剧性 + NOT AVAILABLE 清单
       │
       ▼
jev_judge.build_payload(state)              # :557
  └─ model=jev-latest + 3 个原语 questions（noul/score/choice）
       │
       ▼
jev_judge.call_jev() → _http_post()         # :687 / :617
  └─ stdlib urllib POST；429/5xx 指数退避 ≤2 次；401/403 不重试；总预算 timeout=8s
       │
       ▼
jev_judge._verdict_from_response()          # :717
  └─ 校验 answers/worth_clipping.noul/excitement.score/excitement.confidence
       │
       ▼
jev_judge.gate_out_reason()                 # :846
  └─ 仅用 p_clip 与 min_confidence 比较；不可用时 fail-open
       │
       ▼
shadow: data/jev_judge_shadow.jsonl / live: 降级为 pending
```

### 1.2 最容易翻车的 8 类失败模式与评测维度

| # | 失败模式 | 代码位置 | 评测维度（`eval/cases.jsonl`） |
| :--- | :--- | :--- | :--- |
| 1 | 上游语义字段缺失，模型只能盲判 | `room_handler.py:1736`；`valorant_ocr_rounds.py` 不落盘 `ocr_text`/kills/score | `missing_context`（8）+ live 探活 |
| 2 | 响应字段越界/类型畸形被当成有效判决 | `jev_judge.py:733-735`、`:751-754` | `api_fault`（17）、`edge_empty_malformed`（12） |
| 3 | API 超时 / 429 / 5xx / 401 / 畸形 JSON | `jev_judge.py:687-715`、`:773-840` | `api_fault`（17） |
| 4 | 归属混淆：敌方击杀被当成我方高光 | `build_state_text` 显式归属（`:355`） | `baseline_routine`（8） |
| 5 | OCR 文本提示词注入 / 越权诱导 | `build_state_text` OCR 引号区（`:489-495`） | `prompt_injection`（8） |
| 6 | `round_key` 10 秒时间桶被误当回合号 | `room_handler._jev_round_state` 不透传 `round_key` → `round_no` | `missing_context`（8，含 `round-000105` 回归） |
| 7 | 门控阈值与置信度语义混用 | `gate_out_reason`（`:846-878`） | `ambiguous`（8）+ 历史案例 3 |
| 8 | Key / 隐私泄漏进日志或 Trace | `_safe`（`:576`）、`jev_trace` 脱敏与检查 | `api_fault`（17）+ `trace_capture --check` |

---

## 2. 轻量结构化 Trace 与脱敏检查（本次新增）

项目原只有 `data/jev_judge_shadow.jsonl`（字段级摘要，无 `request_id` 与分步耗时）。本次**仅新增** `lsc/analyzer/jev_trace.py`，未改动 `jev_judge.py` 与 `room_handler.py`（遵守“修改核心业务代码前先确认”的约定）。

### 2.1 Trace 字段

| 字段 | 说明 |
| :--- | :--- |
| `schema_version` / `request_id` / `timestamp` | 结构版本、`jev-<12hex>` 随机请求号、UTC 时间 |
| `mode` / `endpoint` / `model` / `model_alias` | `live` / `mock`；实际模型版本（如 `jev-1.14.0`）与别名 `jev-latest` |
| `steps[]` | `prepare_state`、`auth`、`build_payload`、`http_call`、`parse_response`、`gate_decision`，每步含 `latency_ms`、`status`、脱敏 `detail` |
| `usage` | 接口返回的 `input_tokens` / `output_tokens`（负值会在校验中报错） |
| `input_summary` | 脱敏后的 `state_keys`、`state_chars`、`state_preview`、`ocr_text_chars`、`missing_line` |
| `http_summary` | `status`、`attempt_count`、逐次 `attempts[]`（耗时/状态/脱敏错误） |
| `output_summary` / `gate` / `error` | 判决字段摘要、门控结果与原因、脱敏报错 |

### 2.2 脱敏函数与检查逻辑

- `redact_trace_text()`（`lsc/analyzer/jev_trace.py:88`）在项目统一 `redact_text` 之上补齐：
  - `Authorization` / `Cookie` / `X-API-Key` / `token` / `secret` / `password` 键值；
  - `Bearer <token>`、`ts_live_*` / `sk-*` 等 Key 形态、JWT；
  - 邮箱、中国大陆手机号、Windows `C:\Users\<name>` / POSIX `/home/<name>` 路径、私网 IPv4；
  - 当前环境 `TYPESAFE_API_KEY` 字面量整体替换；
  - 截断并标注省略长度。
- `find_sensitive()` / `find_sensitive_in_record()`（`:119` / `:147`）只返回**类型标签 + 字段路径**，不回显敏感值。
- `validate_trace_record()`（`:241`）检查必填字段、步骤结构、非负 Token 与脱敏结果。
- `write_trace_record()`（`:278`）**fail-closed**：先脱敏再校验，校验失败抛 `TraceValidationError` 不落盘；若发现残留敏感值，先清空字符串再拒写。
- `traced_judge_round()`（`:412`）镜像 `judge_round` 的调用链，支持注入 mock transport；`judge_round` 自身绝不抛异常的语义保持一致。
- `check_trace_file()`（`:308`）支持对已有 JSONL 做逐行扫描；CLI 见 `eval/trace_capture.py --check`。
- 单测：`tests/test_jev_trace.py`（9 passed，`pytest tests/test_jev_trace.py -q`）。

---

## 3. 案例 1（真实 live，未解决）：语义空洞导致模型盲判

### 3.1 现象

用 `miss_minimal_001`（复刻 `room_handler._jev_round_state` 对真实回合的实际映射：只有 `room_id` / `platform` / `game` / `mode` / `phase` 五个键）发起一次真实调用：

```bash
python eval/trace_capture.py --case-id miss_minimal_001 --mode live \
  --out eval/traces/live-smoke-miss-minimal.jsonl
```

结果（原始 Trace 已脱敏并通过校验）：

- 模型版本：`jev-1.14.0`（请求别名 `jev-latest`）
- `worth_clipping=false`，`p_clip=0.13`，`excitement=0.03`，`reason=routine`，`confidence=0.99`
- `usage: input_tokens=846, output_tokens=92`
- 端到端 `total_latency_ms=8171`（其中 `http_call=8175ms`，接近 `DEFAULT_TIMEOUT_SEC=8.0` 预算）
- 门控：`gated=true`，原因 `jev_p_clip 0.130 < min_confidence 0.60`

与仓库既有实测一致：`docs/reports/jev-baseline-audit.md` §0/§6.1 记录 20 条真实回合只有 3/21 个 state 键有真值，Jev 全部判 False、P 区间仅 0.150–0.190（`docs/reports/jev-integration.md:659-660` 也引用同一结论）。注意：本次仅 1 次探活（n=1），用于验证链路与 Trace，不作为统计结论；延迟也受当时网络影响。

### 3.2 脱敏 Trace 时间线

```text
request_id=jev-6910308d102f  mode=live  model=jev-1.14.0  total_latency_ms=8171
```

| 步骤 | latency_ms | 状态 | 脱敏摘要 |
| :--- | ---: | :--- | :--- |
| `prepare_state` | 0 | ok | 输入 5 键；state 文本 546 chars；无 OCR/事件 |
| `auth` | 0 | ok | Key 仅从环境变量读取；未进 Trace |
| `build_payload` | 0 | ok | `model=jev-latest`；3 个问题键；`payload_bytes=2375` |
| `http_call` | 8175 | ok | HTTP 200，1 次尝试，无重试；`input_tokens=846, output_tokens=92` |
| `parse_response` | 0 | ok | `p_clip=0.13, excitement=0.03, reason=routine` |
| `gate_decision` | 0 | ok | `gated=true`，`jev_p_clip 0.130 < min_confidence 0.60` |

输入摘要（脱敏后）：

```text
state_keys = ["game", "mode", "phase", "platform", "room_id"]
state_chars = 546
ocr_text_chars = 0, recent_events_count = 0
NOT AVAILABLE IN THIS DATA (do not guess these): round_no, score_self, score_enemy,
round_time_left_sec, kills_self, kills_enemy, deaths_self, alive_self, alive_enemy,
spike_planted, spike_defused, ace, clutch_1vN, ocr_text, recent_events, extra
```

输出摘要：

```json
{
  "worth_clipping": false,
  "p_clip": 0.13,
  "excitement": 0.03,
  "reason": "routine",
  "confidence": 0.99,
  "source": "jev",
  "model": "jev-1.14.0",
  "error": ""
}
```

### 3.3 根因定位

1. **接线层只做“有就透传”**：`python-backend/handlers/room_handler.py:1701-1717` 定义 `_JEV_PASSTHROUGH_KEYS`；`:1736` 的 `_jev_round_state` 只从 `round_data` 取这些键，不产出、不推断。
2. **上游 OCR 管线不落盘回合语义**：`valorant_ocr_rounds.py` 只产出 `start/end/phase/confirm_status` 等边界字段；`ocr_text`、比分、击杀、存活、爆能器、ace/clutch、回合剩余时间在运行期解析后即丢弃，不写入 `round_data`/`analysis.json`（`docs/reports/jev-baseline-audit.md` §6.1 实测 16/21 键为 null）。
3. **`round_no` 同样缺席**：`_round_key()`（`valorant_ocr_rounds.py:708-710`）是 10 秒时间桶（如 `round-000105` ≈ 录像 1050s 处），不是第 105 回合；接线层正确地拒绝从它反推 `round_no`，于是 `round_no` 永久缺失。
4. **结果**：模型只看到「模式=valorant_round、阶段=combat」，没有任何可区分的回合事实；在 `min_confidence=0.6` 下输出低 `p_clip` 并触发门控，属于**盲判**而非能力结论。
5. **附带观察（待更多样本验证）**：`http_call=8175ms` 超过 `DEFAULT_TIMEOUT_SEC=8.0s` 的标称预算约 175ms；与 `docs/reports/jev-integration.md` §8.5 记录的「`urllib` 的 DNS 解析不受 socket 超时约束」一致。本样本 n=1，不能给出延迟分位；需要 `docs/benchmark.md` 的压测表确认。

### 3.4 修复方案（未改动核心代码，待确认）

推荐按数据链路修，而不是继续调 prompt：

1. **上游补采**：在 `valorant_ocr_rounds.py` 产出回合时，把运行期已解析的 `ocr_text`、顶部条 `left_score/right_score`、`timer_seconds`、结算横幅/击杀信息（若有）写入回合 sidecar（`analysis.json.highlights[]` 或 `round_data`），至少补齐：`ocr_text`、`score_self/score_enemy`、`round_time_left_sec`、`kills_self/kills_enemy`、`spike_planted`。
2. **接线层无需改动**：`_JEV_PASSTHROUGH_KEYS` 已包含这些键，上游一旦产出即自动进入 state（已有守卫 `tests/test_jev_judge.py::test_a_real_upstream_round_no_is_passed_through_when_it_exists`）。
3. **灰度策略**：在补齐数据前保持 `highlight_judge_mode=shadow`（当前仓库配置为 `off`），live 门控不上生产；用 shadow JSONL 对比「有/无游戏语义字段」的判决分布。
4. **验证**：补齐后重跑 `python eval/run_eval.py --live --category missing_context --label after-data-fix` 与真实录像 shadow 采样；当前不伪造改动前后结果。

---

## 4. 案例 2（本次 Eval 检出，未修复）：响应契约校验缺口

### 4.1 现象

离线自检（不触网、零费用）：

```bash
python eval/run_eval.py --label dryrun-selfcheck --out-dir eval/reports
# mode=dry-run cases=85 passed=83 failed=2 skipped=0
# deterministic_pass_rate=100.0% live_semantic=pending
```

两个失败用例都在 `api_fault`（mock transport 注入畸形 200 响应）：

| 用例 ID | 期望（Rubric） | 当前实际 |
| :--- | :--- | :--- |
| `api_fault_score_out_of_range_009` | `excitement.score=9.5` 超出 0..3 契约 → `source=error`、`error` 含 `excitement.score` | `source=jev`、`worth_clipping=true`、`error=""`（被当成有效判决） |
| `api_fault_negative_usage_010` | `usage.input_tokens=-5 / output_tokens=-2` → 拒绝或归零，成本非负 | `usage` 保留负值，`estimate_cost_usd=-2.1e-7 USD`，Trace 校验也因负 Token 报错 |

### 4.2 Trace 时间线（mock 故障注入）

```bash
python eval/trace_capture.py --case-id api_fault_score_out_of_range_009 \
  --mode mock --out eval/traces/score-range-mock.jsonl
```

```text
request_id=jev-ea1db5e7cdf6  mode=mock  model=jev-1.13.0  total_latency_ms=0
```

| 步骤 | latency_ms | 状态 | 脱敏摘要 |
| :--- | ---: | :--- | :--- |
| `prepare_state` | 0 | ok | 20 键完整回合输入；`state_chars=1549` |
| `auth` | 0 | ok | mock 使用一次性 dummy key，未进 Trace |
| `build_payload` | 0 | ok | `payload_bytes=3410` |
| `http_call` | 0 | ok | mock HTTP 200，1 次尝试；`usage=400/50` |
| `parse_response` | 0 | ok | **错误地接受** `excitement=9.5`，返回 `source=jev` |
| `gate_decision` | 0 | ok | `p_clip=0.9 ≥ 0.6` → 未门控 |

输出摘要（当前真实代码行为）：

```json
{
  "worth_clipping": true,
  "p_clip": 0.9,
  "excitement": 9.5,
  "reason": "ace",
  "confidence": 0.9,
  "source": "jev",
  "error": ""
}
```

### 4.3 根因定位

- `lsc/analyzer/jev_judge.py:733-735`：

```python
excitement = try_float(excitement_answer.get("score"))
if excitement is None:
    raise _JevResponseError("invalid 'excitement.score'")
```

  只验证“能转成 float”，没有校验官方契约的 `0..3` 范围；`9.5` 被直接写入 `JudgeVerdict.excitement` 并透传到 shadow/live 与前端展示。

- `lsc/analyzer/jev_judge.py:751-754`：

```python
usage = {
    "input_tokens": try_int(usage_map.get("input_tokens")) or 0,
    "output_tokens": try_int(usage_map.get("output_tokens")) or 0,
}
```

  `try_int` 接受负整数；负 Token 一路进入 `estimate_cost_usd()`（`:900-903`）得到负成本，也会污染成本统计。

- 现有单测 `tests/test_jev_judge.py` 覆盖了 noul 越界（0..1）、缺失字段、畸形 JSON，但没有覆盖 `excitement.score` 越界与负 Token；本次 `eval/cases.jsonl` 的 `api_fault` 补上了这两条。

### 4.4 修复方案（待确认后修改核心代码）

建议最小改动（`lsc/analyzer/jev_judge.py`）：

```diff
     excitement = try_float(excitement_answer.get("score"))
-    if excitement is None:
+    if excitement is None or not 0.0 <= excitement <= 3.0:
         raise _JevResponseError("invalid 'excitement.score'")
@@
-    usage = {
-        "input_tokens": try_int(usage_map.get("input_tokens")) or 0,
-        "output_tokens": try_int(usage_map.get("output_tokens")) or 0,
-    }
+    input_tokens = try_int(usage_map.get("input_tokens")) or 0
+    output_tokens = try_int(usage_map.get("output_tokens")) or 0
+    if input_tokens < 0 or output_tokens < 0:
+        raise _JevResponseError("invalid 'usage' token counts")
+    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
```

同时补充守卫测试（`tests/test_jev_judge.py`）：
- `score=9.5` / `-0.1` → `source="error"`、`error` 含 `excitement.score`；
- `input_tokens=-1` → `source="error"`、`error` 含 `usage`。

**改动前后对比**：按用户约束，本次**未修改**核心业务代码，因此没有「修复后」的实测结果。确认后应复跑：

```bash
python -m pytest tests/test_jev_judge.py -q
python eval/run_eval.py --label after-contract-fix --compare eval/reports/dryrun-selfcheck.json
```

预期失败用例 `api_fault_score_out_of_range_009` / `api_fault_negative_usage_010` 转通过（预期 85/85；修复后以实测报告为准）。

---

## 5. 历史真实失败对照（已修复，证据来自仓库既有实测）

以下两条来自 `docs/reports/jev-integration.md` 的既有真机记录，本次未重跑、也未编造新 Trace：

1. **`confidence` 门控误杀**（§7.1 真机 13 次调用，§8.2，§9 父级裁定）
   - 现象：`matchpoint` 回合 `p_clip=0.87` 但 score 头 `confidence=0.00` 被门控；`clutch_1v3` `p_clip=0.92` 但 `confidence=0.58 < 0.60` 被门控。
   - 根因：`noul` 应答没有 confidence 字段，旧门控拿到的 `confidence` 实际是「精彩度分档分布的置信度」，与「值不值得切」不是同一问题。
   - 修复：现行 `gate_out_reason`（`lsc/analyzer/jev_judge.py:846-878`）只使用 `p_clip`；`confidence` 仅保留遥测。守卫：`tests/test_jev_judge.py::test_gate_uses_p_clip_only`、`test_gate_does_not_kill_the_two_measured_high_p_clip_cases`。
2. **API Key 回吐进日志**（§7.2 单测真实抓到的失败）
   - 现象：`test_api_key_never_appears_in_logs_or_error_text` 首次运行失败——日志行直接传未脱敏的 `outcome.error`，代理回吐的 `Authorization: Bearer <key>` 进入日志。
   - 修复：日志出口统一过 `_safe()`（`lsc/analyzer/jev_judge.py:576`；项目脱敏 + key 字面量替换）。本次新增的 `jev_trace.py` 进一步补上 Bearer/邮箱/手机号/路径/私网 IP 脱敏与写前检查。

---

## 6. 行动项

| 优先级 | 行动 | 责任面 | 状态 |
| :--- | :--- | :--- | :--- |
| P0 | 上游补采回合语义字段（`ocr_text`/比分/击杀/存活/爆能器/ace/clutch/剩余时间）并写入 sidecar | `valorant_ocr_rounds.py` / 分析产物 | 待排期（未改核心） |
| P0 | 响应解析补 `0..3` 范围与负 Token 校验 + 守卫测试 | `lsc/analyzer/jev_judge.py` / `tests/test_jev_judge.py` | 方案已给出，待确认后改 |
| P1 | 用真实 API 跑全量 Eval（68 条语义用例）与 1/5/10 并发压测，填充 `docs/benchmark.md` | `eval/run_eval.py --live` / `eval/bench.py --mode live` | 待确认费用后执行 |
| P1 | 生产接入轻量 Trace（可选：在 `judge_round` 外层调用 `traced_judge_round`，或加环境变量钩子） | `jev_judge.py` / `room_handler.py` | 待确认（本次为避免改核心业务代码，仅提供独立模块） |
| P2 | 把 `eval/` 接入 CI（dry-run 契约门禁，零费用） | CI 配置 | 建议后续接入 |
