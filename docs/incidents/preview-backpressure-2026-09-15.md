# §7.2.2 预览自愈与 backpressure 收口（历史细节）

> 原为 `CLAUDE.md` §7.2.2，2026-11 按计划 S-20 迁出。
> **CLAUDE.md 保留的是当前不变量；这里是 2026-09-15 现场事故的完整复盘与实测数据。**

---

#### 7.2.2 预览自愈与 backpressure 收口（2026-09-15 现场事故）

现场（2026-09-15 11:52-12:06，长预览后报「预览恢复失败，请手动重新开启预览」）：

*   **现象**：预览跑了 ~8 分钟后画面冻结（`set_preview_clock` 在 11:52:34 后停发；期间后端无任何错误，
    连续分析仍在正常推进）；用户手动关/开预览后 12:06:24 恢复。
*   **不可恢复的成因（双端）**：
    1. 前端播放器在 `pending >= _backpressurePauseAt(10)` 时向后端发 `mse_backpressure pause`，而它的
       `resume` 只在队列排空到 `<= _backpressureResumeAt(3)` 时才发（`_maybeEmitBackpressure`）；管线一旦卡死，
       队列永远排不空 ⇒ **永远不发 resume**；
    2. 后端 `_mse_push_paused` 因此永久保留该房，`_push_mse_segment` 把该房后续**所有 media 段全部丢弃**
       （只放行 init）⇒ 前端重建播放器、重放 init 都拿不到 media，只有「重开预览」能清标记（现场 12:03:42
       pause 之后再无 resume，12:06:19 手动重开才恢复）。
*   **修复（三条硬约束）**：
    1. **后端暂停必须能自愈**：`mse_backpressure pause` 记录 `_mse_push_paused_at`，推送侧（`_push_mse_segment`，
       在分段流经时惰性检查）发现暂停超过 `_MSE_PUSH_PAUSE_MAX_SEC=20s` 即 `_clear_mse_push_paused` + WARNING
       日志（含暂停时长与被丢弃分段数）。前端若仍拥塞会按自己的 pending 重新 pause，因此最坏是周期抖动，
       绝不会再出现「永久只发 init」。**禁止**把「前端 resume 会来」当作不变量。
    2. **前端离开暂停态必须收口**：`_emitBackpressureResume()` 由 `stop()` 与 `_handleError()` 调用
       （旧实现只在正常排空与 `_setUserPaused(false)` 时发 resume）；错误态不得把后端留在暂停。
    3. **前端恢复阶梯**（不再直接终态报错）：stall 恢复预算（3 次）/ 强制 seek 预算（3 次）耗尽、或非配额类
       `appendBuffer` 失败（解码/时间戳跳变）时，先 `_tryHardResetRecovery()` → `_resetStreamPipeline()`
       （重建 MediaSource + 重新 append 缓存的 init + 清 pending，5 分钟冷却窗口内最多 2 次），只有重建预算也用尽
       才 `_handleError('预览恢复失败，请手动重新开启预览')`。
*   **诊断可见性**：`_handleError` 无条件 `console.error('[MsePlayer] ERROR: ... | <健康快照>')`
    （快照含 state/ct/readyState/pending/buffered/stall/forced/hardReset/quota/bpPaused/initAppended），
    且 `electron/main.ts` 的 `shouldSkipRendererConsole(message, level)` 对 `[MsePlayer]` 只过滤 INFO、放行
    WARN/ERROR 进 `debug.log`（旧实现把整个 `[MsePlayer]` 前缀过滤掉，而生产 `debug:false` 下 `_log` 本就是空操作
    ⇒ 这类事故现场零证据）。需要完整追踪时在 devtools 执行 `localStorage.setItem('lsc.mseDebug','1')` 后重开预览。
*   ✅ **已修（2026-09-18）：播放器自救耗尽后可自动重开后端 sink**。旧实现 `enable_preview` 在已推流时只回
    `already streaming, init replayed`（不重建 sink），前端没有任何手段强制重启后端预览，用户只能手动关/开预览。
    现在三层接通：① 后端 `handle_enable_preview` 接受 `restart: true`（`enabled=True` 时才生效）→
    `_handle_mse_preview(force_restart=True)` 重建 sink 并换 `preview_epoch_id`；② `MsePlayer._trySinkRestart()`
    在**硬重建预算用尽之后**有界地问一次（文件回看通道不问：没有后端 sink）；③ UI 层
    `src/utils/previewRecovery.ts` 持**房间级预算**（10 分钟窗口内最多 2 次）决定是否发出 —— 播放器实例会随 epoch
    重建而重置，只按实例计数会让「重建后再卡死」无限重启后端 FFmpeg。被拒、未接线、或后端重建失败时保持原口径报错
    （不承诺自动恢复）：此时旧播放器会在下一个卡死 tick 按原文案报错，而重建成功的话新 epoch 会在几秒内重建播放器并
    自动清掉错误遮罩 —— 即「先如实报错、再自愈」，不做静默挂起。
*   🔻 **根因仍未定论**：渲染端媒体时钟为何在长预览后冻结（现场预览滞后从 -113s 涨到 -158s/3min，疑似 GPU/CPU 与
    持续分析争抢导致的追赶失败）。
*   ✅ **可诊断性已补（2026-09-18）**：旧实现的健康快照**只在 `_handleError` 里构造一次**，而卡死检测与
    `updateend` 观测全走受 `_debug` 开关压制的 `_log` ⇒ 生产日志只有"死亡瞬间"，没有致死曲线，
    上一行所谓的"下一次定位依据"当时并不成立。现在 `_warnFrozenProgression()` 在时钟连续冻结时每 5s
    至多输出一条 `console.warn`（`main.ts` 放行 WARN 进 `debug.log`），带 **累计**冻结时长
    （`_frozenSinceMs` —— 旧代码每轮把 `_lastStallTime` 归零，所以增长曲线从未被记录过）、
    `mode=render-frozen|data-starved` 分型与完整健康快照。守卫：`mediaSourcePlayer.test.ts`。
    ⚠️ 仍缺的是**全局资源准入控制**（见 §7.4）：没有它，日志能证明"争抢"但改不掉。
*   守卫：`tests/test_preview_backpressure_watchdog.py`、`tests/test_frontend_stability_guards.py`
    （`test_preview_sink_restart_wired_end_to_end`）、`lsc-electron/src/services/mediaSourcePlayer.test.ts`、
    `lsc-electron/src/utils/previewRecovery.test.ts`。
