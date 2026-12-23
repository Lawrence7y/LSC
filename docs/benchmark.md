# 端到端延迟与成本压测表（Jev 高光判决）

- **状态**：脚本与报告模板已就绪；**1 / 5 / 10 并发压测表待实测填充**（按约定，批量调用收费 API 前需确认费用上限，本次未执行批量压测）。
- **压测对象**：`lsc/analyzer/jev_judge.judge_round` → `POST https://api.typesafe.ai/v1/systemone`（非流式结构化 JSON，单次请求 3 个原语问题 `worth_clipping`/`excitement`/`tag`）。
- **脚本**：`eval/bench.py`（标准库实现，无新增依赖）；输出 `<out-dir>/<label>.json` 与 `.md`。
- **证据分级**：
  - **待实测填充**：本文主表（并发 1/5/10）；
  - **【本次实测，n=1】**：一次 live 探活（仅验证链路/Trace，不构成压测）；
  - **【仓库既有实测】**：`docs/reports/jev-integration.md`（2026-09-20）的 13 次真机调用记录，通道与样本不同，仅作量级参考。

---

## 1. 压测表（待实测填充）

> 运行下面的 live 命令后，`eval/bench.py` 会自动生成同结构的 Markdown 表格（`eval/bench-results/<label>.md`），可整体替换本节。

| 并发度 | 完成/请求 | 成功率 | 错误率 | 超时率 | TTFT | P50 (ms) | P95 (ms) | P99 (ms) | 吞吐 (req/s) | 输入Token均值 | 输出Token均值 | Token来源 | 单次成本 (USD) | 每千次成本 (USD) |
| ---: | :---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | ---: | ---: |
| 1 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | N/A | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 |
| 5 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | N/A | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 |
| 10 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | N/A | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 | 待实测填充 |

**口径说明**

- **TTFT**：该接口为非流式 JSON（一次性返回完整判决），首字延迟不适用，记为 `N/A`；如未来支持流式，再在脚本中采集首 token 时间。
- **端到端延迟**：从调用 `judge_round` 前到返回/解析完成；P50/P95/P99 基于全部已完成请求（含错误响应，体现长尾）；仅成功请求分位见 JSON `latency_success_ms`。
- **错误率 / 超时率**：`source != "jev"` 或 `error` 非空计错误；`error` 含 `timeout` 计超时（单次预算默认 `timeout=8.0s`）。
- **吞吐**：`completed / wall_time_sec`（仅计 measured 阶段，不含 warmup）。
- **Token 来源**：`api_usage` = 接口返回的 `usage.input_tokens/output_tokens`（真实用量）；若接口缺失则脚本回退为 `estimated_chars_div4` 并明确标注；mock 自检固定标 `mock_stub_zero`。
- **成本公式**：`input_tokens / 1_000_000 × 单价_input + output_tokens / 1_000_000 × 单价_output`；单价通过 `--price-input-per-mtok` / `--price-output-per-mtok` 配置，**不写死猜测值**。
- **缓存状态**：无客户端缓存，每次请求独立 HTTP POST（`cache_state=none`）。

---

## 2. 测试环境元信息（待实测时补齐）

| 项 | 值 |
| :--- | :--- |
| 测试日期 | 待实测填充 |
| 模型别名 / 实际版本 | `jev-latest` / 待实测（本次单次探活观测到 `jev-1.14.0`，2026-12-23） |
| 端点 | `https://api.typesafe.ai/v1/systemone` |
| 客户端运行环境 | Python 3.12.10 / Windows 11（本次探活环境；压测时由脚本自动记录） |
| 并发度 | 1 / 5 / 10（`--concurrency 1,5,10`） |
| 每并发请求数 | 建议 20（`--requests 20`，合计 60 次；可按费用上限调整） |
| warmup | 建议 0–2（默认 0，保守防爆配额） |
| 样本来源 | `eval/cases.jsonl` 中非故障用例，按 `short/medium/long` 三档轮转抽样（`--seed 42`） |
| 缓存状态 | 无缓存，每次独立 POST |
| 流式 / TTFT | 非流式，TTFT = N/A |
| 单价（input / output） | 0.042 / 0.0 USD per 1M tokens（可配置，见下） |
| 价格来源 / 日期 | TypeSafe SystemOne 官方 openapi `Usage` 口径：按 input token 计费、output 免费；仓库 `docs/reports/jev-integration.md` §5 记录（2026-09-20） |
| 运行位置 / 网络 | 待实测填充（直连 vs 代理会显著影响延迟） |

> 价格是可配置参数：如官方调整，请用 `--price-input-per-mtok <新单价> --price-as-of <日期> --price-source <来源>` 重跑并在报告中保留来源日期。

---

## 3. 已知真实样本（非压测）

### 3.1 本次 live 单次探活（n=1，2026-12-23）

来源：`eval/traces/live-smoke-miss-minimal.jsonl`（`python eval/trace_capture.py --case-id miss_minimal_001 --mode live`）。

| 项 | 值 |
| :--- | :--- |
| 模型版本 | `jev-1.14.0` |
| 请求 | 仅 5 个上下文键（无回合语义），`payload_bytes=2375` |
| 端到端延迟 | 8171 ms（其中 `http_call` 8175 ms，接近 `timeout=8.0s`） |
| 输入 / 输出 Token | 846 / 92（接口 `usage` 真实值） |
| 预估成本 | 846 / 1,000,000 × 0.042 = **0.0000355 USD** |
| 判决 | `worth_clipping=false`，`p_clip=0.13`，`reason=routine`，`confidence=0.99` |
| 门控 | 被门控（`0.130 < 0.60`） |

> 说明：n=1 只证明确实能连通、Trace 可用、以及语义空洞输入下的行为；**不能**作为延迟分位或成本基准。延迟接近 8s 预算，需用正式压测验证超时率。

### 3.2 仓库既有真机参考（2026-09-20，非本次复测）

来源：`docs/reports/jev-integration.md` §0 / §5 / §7.1（合成回合，非真实生产流量）：

| 口径 | 数值 | 备注 |
| :--- | :--- | :--- |
| 真机调用次数 | 13 次（两轮 7 + 6） | 经父级本地转发服务 `127.0.0.1:8795`；生产路径仍直连 |
| 中位延迟 | 本地转发 405 ms；直连 1229 ms（父级 6 次） | 跨境网络主导；与本机当前网络不可直接比较 |
| 输入 Token 均值 | ≈ 1050 tokens / 次（本实现） | 接口 `usage` 真实值；output 免费 |
| 单次成本 | ≈ 0.0000441 USD | 1050 / 1e6 × 0.042 |
| 单场成本（3840 次 = 12 路 × 8h × 每回合 1 次） | ≈ 0.17 USD / 场 | 仅为线性估算，不含重试/超时 |
| 非确定性 | ACE P(yes) 0.98→0.95→0.96；eco 局 0.08→0.38→0.41 | 同输入多次调用会有波动，压测需关注样本量与重复次数 |

> 历史数据来自合成用例与本机转发通道，**不能**直接当作当前版本的压测结论；保留仅用于量级参考与成本公式校验。

---

## 4. 复现命令

```bash
# 1) 离线自检（零费用、不触网；验证采样/并发/统计/报告结构）
python eval/bench.py --mode mock --concurrency 1,5,10 --requests 6 --label bench-mock

# 2) 真实压测（需要环境变量 TYPESAFE_API_KEY；--max-cost-usd 为硬上限）
#    开跑前脚本按 2000 input tokens/req 保守预估并拦截超限；实际费用以接口 usage 为准
python eval/bench.py --mode live --concurrency 1,5,10 --requests 20 \
  --max-cost-usd 0.05 --label bench-live

# 3) 只压测某一长度档 / 类别
python eval/bench.py --mode live --category baseline_highlight --requests 10 \
  --max-cost-usd 0.02 --label bench-highlight

# 4) 如果官方调价，显式传入新单价与来源日期
python eval/bench.py --mode live --concurrency 1,5,10 --requests 20 \
  --price-input-per-mtok 0.042 --price-output-per-mtok 0.0 \
  --price-source "官方报价页" --price-as-of 2026-12-23 --label bench-live-20261223
```

费用预估（按当前仓库记录的 0.042 USD / 1M input tokens、每次约 1050–2000 input tokens）：

| 方案 | 请求数 | 预估费用（下界 ~1050 tok） | 预估费用（保守 2000 tok） |
| :--- | ---: | ---: | ---: |
| 1/5/10 并发 × 20 次 | 60 | ≈ 0.00265 USD | ≈ 0.00504 USD |
| 单并发 20 次 | 20 | ≈ 0.00088 USD | ≈ 0.00168 USD |

> 实际费用以运行后 JSON 中 `totals.cost_usd` 与各阶段 `cost_usd` 为准；`--max-cost-usd 0.05` 足够覆盖上述方案，且脚本会在超出上限时停止后续请求。

---

## 5. 关键观察与待确认项

1. **当前唯一真实 live 样本（n=1）延迟 8171 ms，接近 8s 预算**：与 `docs/reports/jev-integration.md` §8.5 的 DNS/网络超时边界提示一致；正式压测需要重点看 P95/P99 与超时率。
2. **成本量级极低**：单次约 3.5e-5 ~ 4.4e-5 USD；单场 12 路 × 8h（3840 次）约 0.17 USD。成本不是引入门控的主要障碍，数据质量与判决稳定性才是。
3. **等待确认**：是否执行 `--mode live` 的 1/5/10 并发压测（预计 < 0.01 USD，远低于 0.05 USD 上限）。确认后把 `eval/bench-results/bench-live.md` 的结果替换本文第 1 节并补充实际环境元信息。
