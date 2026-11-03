# S-09 · 平台媒体管线 legacy / V2 评估报告

> 计划 S-09「第一步：评估报告」。**第二步（二选一执行）需要 D-03 决策，本轮不做。**

## 1. 关键事实：V2 不是「默认关闭」

计划与 `CLAUDE.md §4.3` 都写「`platform_pipeline_v2_enabled=False` 默认关闭，
生产走 legacy」。**这句话只对总闸成立，对子开关是反的**：

| 开关 | 默认值 | 读取点 |
|---|---|---|
| `platform_pipeline_v2_enabled`（总闸） | **False** | 双闸判定 |
| `unified_resolver_v2` | **True** | 7 |
| `media_probe_v2` | **True** | 7 |
| `stream_lease_v2` | **True** | 9 |
| `ingest_supervisor_v2` | **True** | 8 |
| `segmented_recording_v2` | **True** | 1 |
| `runtime_events_v2` | **True** | 2 |

`is_platform_pipeline_v2_enabled()` 是**双闸**：总闸 + allowlist 必须同时满足。
所以"V2 关闭"指的是**解析/候选/租约那条链**（`resolver` + `probe` + `lease_manager`）。

**但 `ingest_supervisor_v2` 走的是另一套判定** `_pipeline_component_enabled(...)`，
它默认 True 且不受总闸约束 —— 也就是说**进样监督器在生产里是开着的**。
把它和"V2 解析管线"混为一谈是这份评估最需要澄清的一点。

## 2. 两条管线各自的边界

### legacy `parse_stream`（生产在用）
- 入口：`registry.parse_stream()`，走 `_URL_ROUTER` 快速路由 + 适配器 `parse()`。
- 错误码四类：`unsupported_url` / `offline` / `restricted` / `parse_failed`。
- 带 `_ParseCache`（成功 30s / 失败 10s）与 `parser_stale` 降级分类。

### V2（`platform_pipeline_v2_enabled=True` + allowlist 时才启用）
| 模块 | 行数 | 职责 |
|---|---|---|
| `platforms/resolver.py` | 927 | 候选解析（多画质候选） |
| `platforms/probe.py` | 560 | 候选探测 |
| `platforms/lease_manager.py` | 284 | 流租约（TTL / 续约） |
| `platforms/candidate_health.py` | 192 | 候选健康度 |
| `platforms/recovery_policy.py` | 223 | 失败恢复策略 |
| `platforms/stream_expiry.py` | 87 | 过期判定 |
| `platforms/signature_family.py` | 37 | 签名族识别 |
| **合计** | **≈2,310 行** | |

### 与之解耦、**生产开着**的 V2 组件
- `core/services/ingest_supervisor.py` —— 进样监督与恢复（`ingest_supervisor_v2=True`）。
  `orchestrator.py` 有 4 处 `_pipeline_component_enabled("ingest_supervisor_v2", ...)`。
- `segmented_recording_v2`（1 处读取）—— 分段录制。
- `runtime_events_v2`（2 处读取）。

**这三者删除会影响生产；上面 2,310 行那条链删除才对应计划说的「V2 管线」。**

## 3. 为什么本轮不做二选一

计划的决策 D-03 要求「先用 E2E 和平台验收对比两条管线，选一条删另一条」。
对比所需的条件本机都不具备：

1. **真实平台**——V2 的价值在候选/租约/过期处理，只有真实平台（抖音/B站/虎牙的签名
   URL 时效性）才能体现差异。本机只能测直链，两条管线在直链上行为几乎相同。
2. **平台验收脚本**——`tools/dev/platform_acceptance.py` 需要真实平台 Cookie 与网络。
3. **E2E 稳定性对比**——需要多路真机录制跑足够长时间。

在没有这些数据的情况下删 2,310 行，风险是把「未验证的 legacy」换成「未验证的 V2」。

## 4. 建议（供 D-03 决策时参考）

**倾向保留 V2，删 legacy**，理由：

- V2 解决的是 legacy 的真实短板：候选不足、租约过期、恢复策略笼统。
  `CLAUDE.md §7.5` 记录的三个降级源（`parser_stale` / `sdk_query_fallback` /
  `credential_auth_failure`）中有两个的观测点就建在 V2 侧
  （`resolver` 与 `recovery_policy.mark_failed_candidate`）。
- `ingest_supervisor_v2` 已经在生产跑着，说明这条链的基础设施并非未经检验。
- legacy 的 `_ParseCache`（成功 30s / 失败 10s）与 `_URL_ROUTER` 在 V2 里都有对应实现。

**但执行前必须先做**：打开总闸 + allowlist 指向全部平台，用真机跑一轮验收，
确认错误码归一化、缓存行为、与 `ingest_supervisor` 的交互都符合预期。

## 5. 本轮实际交付

- 本文档（事实 + 边界 + 建议）。
- **未改任何 `_v2` 开关、未删任何模块。**
- 顺带修正一处文档表述：`CLAUDE.md §4.3` 的「V2 默认关闭」需要限定为
  「解析/候选/租约链默认关闭；进样监督器等子组件默认开启」（已在本报告 §1 澄清，
  CLAUDE.md 侧待 S-20 后续批次同步）。
