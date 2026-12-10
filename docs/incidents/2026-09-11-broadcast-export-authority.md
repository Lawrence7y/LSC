# 2026-09-11 20:45 导出权威寿命事故

> 从 `CLAUDE.md §8.6.1` 迁出。

## 事故

任务态 pop 与用户导出相隔 1 秒时，权威会回落到可能更旧的分析 sidecar，把已定稿切片改回 `pending_lookahead` 后按「未确认」跳过。

## 三条硬约束

1. 收尾任务态 pop 前必须 `_preserve_authority_snapshot()` 留下 `listed_clips + rejected_round_keys + recording_id`（新 epoch / 删房清除）；
2. 扫描通路的审计终态必须经 `_project_scan_audit_terminals()` 补进 durable 账本（否则 `accepted/rejected` 与收尾 sidecar 缺条目）；
3. 跳过必须带结构化 `reason_code`（`END_NOT_FINAL` / `NEVER_AUDITED` / `NO_EXCLUSION_EVIDENCE` / `NOT_IN_AUTHORITY` / `REJECTED`），响应给逐条 `skipped` 明细。

## 注入依赖

`register_jianying_handlers` 必须注入三个注册表（`continuous_tasks` / `analysis_jobs` / `authority_snapshots`）——不注入时它们是各模块的空 dict，权威补全静默失效（历史上一直如此）。

## 参考

- 夹具：`tests/fixtures/broadcast_export_case_20260911_2045/`
- 计划：`docs/reports/broadcast-draft-silent-drop-plan-20260911.md`

## 守卫测试

- `tests/test_broadcast_export_authority_lifetime.py::test_not_in_authority_reason_code`
- `tests/test_broadcast_export_authority_lifetime.py::test_authority_snapshot_survives_task_pop`
- `tests/test_broadcast_draft_silent_drop.py::test_clip_id_refined_by_authority_is_not_dropped`
