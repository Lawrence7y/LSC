# §8.6.1 Valorant 按来源分层检测架构（历史细节）

> 本文件原为 `CLAUDE.md` §8.6.1，2026-11 按计划 S-20 迁出。
> **CLAUDE.md 保留的是架构约束与当前口径；这里是历次修复的完整背景与实测数据**，
> 用于追溯「为什么这么写」。新增变更请写进 CLAUDE.md 的对应小节，不要继续堆在这里。

---

持续分析（valorant_round）与录制后全量分析以 `lsc/analyzer/valorant_ocr_rounds.py` 为粗定位基础，
再按 `valorant_profile` 分流：`pov`（主播/第一视角）保持纯 OCR 行为，`broadcast`（官方赛事/二路）
追加五分类视觉阶段审计和暂停计时器冻结检查。两条路径均不使用音频钟声作为 Valorant 边界主信号：

*   **扫描区域**（每帧 1fps 双区域 OCR）：顶部计分板 + 回合计时器（`_read_top_anchors`）、
    中央回合横幅竖带（`_read_center_banner`，准备/结算关键词）。
*   **POV 切片语义**：入点 = 交战阶段第一帧，出点 = 下回合准备阶段第一帧；保留原有
    `pending` 和跨窗口 FSM 行为。
*   **赛事切片语义**：OCR 只产生候选；候选必须通过 `valorant_broadcast.py` 的 `combat/result`
    视觉审计。稳定 Replay、非游戏、买枪或官方暂停在其开始前截断，`pending`、`next_combat`、
    `open_tail` 不得进入默认列表或剪映草稿。模型不可用时赛事候选安全拒绝，不回退为猜测切片。
    赛事候选结束点以 OCR 粗结束为起点向后审计最多 90 秒；交战钟仍递减时忽略短暂的
    `unknown/non_game` 误判。直播文件尚未写满后视窗口时保存在 `ocr_runtime_state`，不得提前发布粗结束点，
    录制完成的最终扫描再定稿。审计会缓存已检查的 PTS，后续窗口只补扫新增尾部；赛事审计定稿后跳过通用边界精修。
*   **OCR 先验**：
    *   相近相似原则：时间相近的两帧属性大致相同 → 计时器外推、两帧确认、冻结读数忽略（回放残留）；
    *   循环原则：POV = 准备→交战→结算，赛事 = 准备→交战→结算→回放；只有交战阶段确定
        （交战钟锚点），其余相位不确定但顺序固定；非游戏画面可任意穿插。
*   **防误判窗口**：结算画面 5s 倒计时不得当准备（距 result <6s 忽略）；无结算信号的 prep 需
    连续 ≥4 帧且距交战 ≥30s；交战尾段残余钟（锚点 stale 后）不得开新回合。
    *   **增量扫描与解耦（2026-09-06）**：通过纯函数 `_select_scan_window` 统一计算预算，消除兼容覆盖；
        粗扫推进 coverage 与 broadcast 深度视觉审计解耦，粗扫每周期推进，审计按有界 quota (<=1~2)
        消费，严禁在单次 kick 中全量阻塞审计导致滞后发散。
        `broadcast` 严格证据驱动：仅当检出真实 replay/pause 截断或强 next_prep 局部复核通过才标通过，
        `reason=none` 保持 `pending_no_exclusion` 并进入已审计待人工确认终态，严禁伪造
        `broadcast_exclusion` 或假 `precise`。
    *   **审计调度解耦（A-05，2026-09-08）**：审计改用独立 `_refine_semaphore`，不再与粗扫共享
        asyncio semaphore。粗扫 kick 时按实时 backlog 决定是否抢占审计：
        `backlog > _REFINE_PREEMPT_BACKLOG_SEC(60s)` 或审计超预算（`_BCAST_REFINE_KEEP_MAX_SEC`）
        时置 `refine_abort`，审计经 cancel_check 数秒内释放线程 semaphore；低滞后窗口内粗扫等待
        审计跑完一个批次（有界），保证审计能完整定稿（工作缓存于 audit_cache，抢占后廉价续扫）。
        旧实现审计与粗扫共享唯一 semaphore，一次审计批可让覆盖停滞 60–90s，滞后永远追不平。
    *   **回放截断边界门禁（2026-09-08）**：`classify_boundary_quality` 对 `end_by=broadcast_exclusion`
        且 `broadcast_audit=passed` 的回合免除 end_delta 的 ±3s 采样容差——回放/暂停截断是结构性修正
        （粗 OCR 出点在回放/买枪之后，视觉审计把终点截回真实交战结束，实测截断 15–65s），
        终点证据由审计本身背书；起点精修仍受 3s 容差约束。旧实现把这类正常回合全部判 invalid，
        导致 0 自动导出、全部永久 pending。
    *   **超长候选分裂（2026-09-08）**：粗 FSM 漏检 prep 横幅合并出的 >150s 候选不再整条
        `rejected_long_or_invalid`（内部真实回合全部丢失），由 `_expand_oversize_candidates`
        按 ≤150s 切块后每块独立走视觉审计，`round_key` 追加 `-sN` 去重。
    *   **审计结果永不丢失（2026-09-08）**：后台审计批超预算（`_BCAST_REFINE_KEEP_MAX_SEC`）
        中止、被粗扫抢占或抽帧异常时，已定稿回合必须随 `_publish_refine_results` 发布，
        不得随 executor 线程丢弃（实测：120s 预算中止整批 `vision_confirmed` 丢失，列表
        永久停在 `pending_lookahead`）；`refine_abort` 只中止未完成部分。发布时
        `current_dur` 以 `max(_dur, recorded_duration)` 兜底，防止主循环游标回退重扫。
    *   **在线审计存活性（2026-09-11）**：超长候选（>150s）分裂后**一轮只推进一个子块**
        （`max_media_step_sec` 非空时其余子块以 `pending` 交回队列）；分裂块门禁预取窗口
        同样受 `max_media_step_sec` 约束（旧实现一次预取 150s 门禁窗 ≈514 帧 ≈23s，
        叠加块内判定后单步 21–42s，每轮都在 20s 墙钟预算处被腰斩）；
        `audit_broadcast_rounds_with_outcomes(outcome_sink=…)` 暴露 outcome 列表：被
        `cancel_check` 中断时**已定稿的拒绝结论照常交付**、未判定候选补发 `pending`
        保持批次完整；`accepted/manual_review` 在预算耗尽时降级留队（下一轮带密扫）。
        实测同一 551.8s 候选 4 轮收敛（9.2/8.4/8.3/6.0s），此前 32 分钟内 12 次超预算、
        0 条交付。守卫：`tests/test_broadcast_audit_liveness.py`。
    *   **分裂块整段起扫（2026-09-11）**：`split_from_oversize` 固定切块没有真实 OCR 出点，
        尾部 30s 扫描看不到块中部的回合边界（实测：块内 22s 回放未被发现，切片跨两个回合）。
        现从块头整段起扫（单次仍受 18s 微步骤预算）；块内「回放后再接下一回合满钟」不再触发
        `_has_decreasing_combat_after` 硬否决（`FRESH_ROUND_CLOCK_MIN=85`），块头静态画面也不得
        触发逐帧冻结兜底。**A5 回放终点排除（2026-09-15 收口）**：`replay_segments` 是启发式
        产物（「计时器不可读」≠ 回放，实测有成片误标与 ~17s 时间戳偏差），凡**已定稿**出点
        （`end_refined` 已存在，且 `end_by ∈ {broadcast_exclusion, next_prep}` 或
        `broadcast_audit=passed` 或 `confirm_status=vision_confirmed`）一律不得被它裁早：只写
        `replay_end_exclusion_skipped=visual_end_authoritative` 留痕，不改终点。旧判据只认
        `broadcast_exclusion`，于是审计 passed 的 `next_prep` 出点仍被裁早（实测 196.25 → 185.92
        白丢 10.3s 真实交战）。未定稿路径（无 `end_refined` / 审计未 passed）语义不变 —— 那正是
        A5 要兜的「模型漏掉的实战镜头回放」。守卫：`tests/test_valorant_ocr_rounds.py`。
    *   **停止补扫尾部（2026-09-08）**：录制中停止持续分析不再立即 `cancelled`，先进入
        `stop_tail_scan`（target 冻结在停止时刻，最多 `_STOP_TAIL_MAX_WINDOWS` 窗）补扫未覆盖
        尾部后自行退出；补扫期间审计中止（refine_abort）且不再启动新审计。
        补扫窗口定向瞄准 target（单窗 `_STOP_TAIL_WINDOW_CAP_SEC=120s`），不套用 90s
        自适应预算，缩短停止收尾时长；停止路径与“停止录制并收尾”互斥：补扫仅在无收尾
        任务时生效。
    *   **弱出点候选的向前回扫取证（2026-09-15，P0）**：OCR 以 `next_combat`/`open_tail` 闭合时
        出点常比真出点晚 30–80s（赛后回放 + 买枪都很长）。尾窗只从 `end-60` 开始，真出点那次
        `combat→replay/result/non_game` 转场若早于该点就完全落在窗外，`_first_stable_exclusion`
        因「样本里先有 replay、没有 combat 前缀」认不出边界 ⇒ `reason=none` ⇒ 过晚的粗出点被
        `pending_no_exclusion` 盖成终态（切片尾部带整段回放与买枪，且此后无人再审）。现在
        **定稿前必须先做一次有界向前回扫**：`BROADCAST_AUDIT_BACKWARD_SWEEP_MAX_SEC=150s`、
        `broadcast_audit_step="backward_sweep"`，复用 `fallback_full_*` 游标、单步仍受
        `max_media_step_sec` 约束，扫到候选起点才允许盖章。回扫锚点必须取**尾窗左界**
        （`backward_sweep_anchor`）：微步骤下 `extract_start` 会漂到 `scanned_end` 附近，用它
        当起点会把已扫尾部重扫一遍（实测多花 9 个微步骤）。只对缺强证据的出点触发 ——
        `result_ts` 存在时尾窗已按 `result_ts-10` 锚定，`next_prep`/`buy_phase` 走 90s 扩窗路径，
        都不回扫。守卫：`tests/test_valorant_broadcast.py::test_weak_end_candidate_backward_sweeps_to_real_end`。
    *   **后台审计批次吞吐（2026-09-15，P1-6）**：吞吐 = 步数 × 步长 × 配额，旧口径三项全是
        `1 × 18s × 1` ⇒ 一条 150s 窗口的候选要 9 个扫描周期（10–19 分钟）才定稿，而回合约
        2 分钟一个，容量只有需求 1/5–1/8（现场表现：切片列表长期停在「待审计/待确认」）。
        现改为**有界批次**：`_BCAST_REFINE_BATCH_MAX_SEC=40s`、`_BCAST_REFINE_MAX_STEPS=3`；
        步长随滞后自适应（滞后 ≤15s 用 30s，否则 18s），配额按滞后分层（>60s→1，30–60s→2，
        ≤30s→3，且必须有「就绪候选」才放量）；是否再放一步由**实测步耗时 EMA**
        （`audit_step_elapsed_ema`，种子 12s）判断 ⇒ 慢机自动退回 1 步（= 旧行为），
        不会回到「20s 死线前抢跑下一步、内部 FFmpeg/OCR 又不可硬中断 ⇒ 持锁数分钟」的老形态。
        单步墙钟上限 `_BCAST_REFINE_STEP_MAX_SEC=20s`、抢占阈值 `_REFINE_PREEMPT_BACKLOG_SEC=60s`、
        取消交付契约（`_deliver_audit_outcomes_on_cancel`）均不变；批次兜底死线 = 批次预算 + 一步余量。
        2026-09-10 的两条硬边界也不变：在线计时器 OCR 每微步骤最多 1 个排除帧；每帧完成后持久化
        cache 游标，取消/超时后不得重扫已完成证据。守卫：
        `tests/test_broadcast_audit_batch_throughput.py`、`tests/test_continuous_analysis_guards.py`。
    *   **审计批配额历史（2026-09-08 → 2026-09-15 取代）**：早期为「每批一个候选一个微步骤」
        （`max_audit_quota=1`）以避免批次撑满 `_BCAST_REFINE_KEEP_MAX_SEC=120s` 预算被中止
        （实测 5 候选批让单窗滞后 +107s）；有界性现由步数上限 + 批次墙钟 + 步耗时 EMA 承担，
        配额只决定「一批可定稿几条」。
    *   **入点门禁：区分「有证据的否定」与「模型不确定」（2026-09-15，P1-4）**：
        门禁窗（`START_GATE_SCAN_LIMIT_SEC=15s`）里找不到稳定 combat 锚点时有**两种**成因，
        旧实现一律 `rejected_no_stable_combat_start`（终态、人工确认也不复活）⇒ 真实回合被永久
        丢弃。现按证据分流：① 窗内有连续 ≥2 帧 `replay`/`non_game`/`result`（`_start_window_evidence`，
        `_TERMINAL_LABELS`）⇒ 起点确实在回放/结算里，立即拒绝（不做扩展，省掉解说流 20s 额外抽帧）；
        ② 只有 `unknown`/`buy` 这类非终态标签 ⇒ 先把门禁窗 15s→`START_GATE_EXTENDED_SCAN_LIMIT_SEC(35s)`
        复判一次（在线=独立微步骤 `broadcast_audit_step="start_gate_extend"`；离线/收尾单发调用=`while`
        循环内就地扩窗，样本续存 `start_gate_samples`）；③ 扩窗后仍无 combat 锚点、也无结构性证据
        ⇒ 标 `broadcast_start_gate="inconclusive"`（`cache_item["start_gate_inconclusive"]`），**保留候选**：
        出点审计照常定稿（`end_by`/`end_quality` 保留审计结论），但强制 `confirm_status=pending` +
        `start_quality=coarse` + `start_review_required=True`，交付态 `manual_review` —— 自动导出路径要求
        `confirm_status==vision_confirmed`，故被挡住；人工确认后可导出（与「入点 coarse 只是起得略早」
        的既有产品规则一致）。**禁止**把「模型不确定」写成拒绝终态。守卫：
        `tests/test_valorant_broadcast.py::test_start_gate_uncertain_head_keeps_round_for_manual_review`、
        `::test_start_gate_extends_window_then_rejects_on_replay_evidence`。
    *   **直播沿优先（2026-09-15，P1-5）**：中途开分析时游标从 0 起爬（首窗强制
        `[0, MIN_CATCHUP_SEC]`），而增量窗上限只有 `MAX_CATCHUP_SEC=90s/窗`、单窗墙钟常大于
        窗口媒体（实测 OCR 0.78x 实时）⇒ 净推进可能为负、backlog 单调增长：最新回合要等整段
        历史爬完才出现。现策略：只要「已覆盖到的最右端」（coverage 账本 `max(end)`，
        `_continuous_tail_lag_sec`）落后文件尾超过 `LIVE_FIRST_MAX_TAIL_LAG_SEC=240s`，本窗就让给
        直播沿窗口 `[dur - catchup_cap, dur]`（`live_first_scan_window`），否则继续按游标回填。
        三条硬约束：① **插队窗不推进主游标**（`scan_result_container['live_first']` →
        `if not _scan_was_live_first:`）——推进等于宣称中间缺口已分析（进度假跳 100%、收尾不再补）；
        ② 窗口不连续时必须重置 OCR 跨窗状态（`_reset_ocr_runtime_for_noncontiguous_window`：
        `last_processed_ts` 只增不减会把回填窗整段过滤成「成功但零回合」，残留开回合还会把缺口
        两头拼成几千秒假回合），插队窗与插队后的第一个回填窗都要重置；③ 只对**是否已连续分析**无
        影响的路径启用：收尾 / 停止补扫（`stop_tail_scan`）传 `tail_lag_sec=None`，它们各有定向窗口
        与自己的重置（`_rs['last_processed_ts'] = _fin_start`）。完整性的兜底是既有的收尾缺口补扫
        （`uncovered_ranges_for_state` 逐片扫）——中间缺口不算「已覆盖」。首窗语义不变（先给文件头
        基线）。总开关 `LSC_VALORANT_LIVE_FIRST=0/false/off/no` 可退回旧口径。
        守卫：`tests/test_continuous_live_first_priority.py`。
    *   **官方 HUD 宽 ROI 哨兵（2026-09-10）**：赛事粗扫逐帧仅跑紧顶部 ROI，
        宽 ROI 作为包装/黑边偏移容错每 `4s` 探测一次；禁止因紧 ROI 未同时读全
        计时器+双比分而在每帧重复执行宽 ROI OCR。收尾仍可逐帧使用宽 ROI 保证证据完整。
    *   **赛事假 next_prep 出点否决（2026-09-10）**：OCR 粗出点标记为 `next_prep`
        后，视觉审计必须检查紧随其后的画面；若出点后 `8s` 内存在连续至少 `3` 帧
        `combat`，证明 OCR 把交战中的计时器/包装误读为准备阶段，必须将该出点作废并把
        后视范围从强证据的 `45s` 扩展到 `90s`/回合上限，直到找到真实
        Replay、result 或 non-game 转场。禁止对仍持续交战的 `next_prep` 无条件盖章
        `broadcast_audit=passed`。
    *   **导出/草稿门禁同源（2026-09-11）**：赛事切片「出点已定稿」的判据
        （`broadcast_audit=passed` + `end_quality=precise` + `end_review_required≠true`
        + 无 `duration_anomaly` + `end_by ∈ {next_prep, broadcast_exclusion}`）在后端
        `jianying_draft._broadcast_gate_passed` 与前端 `utils/clipExportPolicy.canExportClip`
        必须一致；出点定稿即可直接导出/入草稿（`pending` / `refining` / `vision_confirmed`
        三种会话态同等对待，`refining` 只是用户点开切片进入精修、不代表边界不可信），
        禁止因入点仍是 coarse 而必然为 true 的聚合标记
        （`broadcast_review_required` / `boundary_review_required`）把整条切片锁成
        「必须逐条人工确认才能导出」。被拒终态人工确认也不复活；未定稿出点仍需确认。
        守卫：`tests/test_broadcast_export_gate_parity.py`（两端 `_BROADCAST_VALID_END_BY` 集合相等）。
    *   **导出权威的寿命与可辨性（2026-09-11，现场 20:45 事故）**：任务态 pop 与用户导出
        相隔 1 秒时，权威会回落到可能更旧的分析 sidecar，把已定稿切片改回 `pending_lookahead`
        后按「未确认」跳过。三条硬约束：① 收尾任务态 pop 前必须 `_preserve_authority_snapshot()`
        留下 `listed_clips + rejected_round_keys + recording_id`（新 epoch / 删房清除）；
        ② 扫描通路的审计终态必须经 `_project_scan_audit_terminals()` 补进 durable 账本
        （否则 `accepted/rejected` 与收尾 sidecar 缺条目）；③ 跳过必须带结构化 `reason_code`
        （`END_NOT_FINAL` / `NEVER_AUDITED` / `NO_EXCLUSION_EVIDENCE` / `NOT_IN_AUTHORITY` / `REJECTED`），
        响应给逐条 `skipped` 明细。⚠️ `register_jianying_handlers` 必须注入三个注册表
        （`continuous_tasks` / `analysis_jobs` / `authority_snapshots`）——不注入时它们是各模块的
        空 dict，权威补全静默失效（历史上一直如此）。夹具与改前/改后对照：
        `tests/fixtures/broadcast_export_case_20260911_2045/`、`tests/test_broadcast_export_authority_lifetime.py`、
        `docs/reports/broadcast-draft-silent-drop-plan-20260911.md`。
    *   **结算横幅保留（2026-09-10）**：常规赛事候选的视觉审计若将出点从 OCR 粗边界
        向前截回至 Replay/non-game 转场首帧，须保留 `2.5s` 的 ROUND WIN/THRIFTY
        结算展示尾巴。只有“假 `next_prep` 被否决后向后延长”的候选不加此尾巴，
        避免带入真实选手席或 Replay。候选必须分别输出 `start_quality/end_quality`
        与 `start_review_required/end_review_required`，禁止只用一个聚合布尔值删除整条切片。
    *   **精修结果可靠交付（2026-09-08）**：`accepted` / `manual_review` 终态必须先
        写入 `refine_result_queue`（以 `room_id + recording_id + round_key` 幂等），再从
        `broadcast_pending_rounds` 删除；收尾 sidecar 同步持久化该队列。主循环消费并合并
        后才确认 delivery，`audit_delivery_gap != 0` 必须记录 ERROR。禁止用单个
        `scan_result_container` 或审计线程局部列表承载终态结果。
    *   **收尾状态协议（2026-09-08）**：`finalization_state` 只有
        `checkpoint_saved`（可恢复，不代表完成）、`finalizing`（后端正在执行）和
        `completed`（coverage、审计和结果交付均完成）三类业务态；退出握手采用有界等待，
        超预算必须保留 checkpoint。应用启动查询房间对应 sidecar，Workbench 必须提供
        `resume_continuous_finalization` 恢复入口，并在恢复前校验源文件、录制 epoch、时长
        未回退及 broadcast 模型契约。
