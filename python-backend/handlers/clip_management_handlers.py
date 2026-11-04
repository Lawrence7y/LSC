"""删除已入列切片 WebSocket handler（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。**

## 这条消息要同时处理四件事

删除一条切片不只是"从列表里去掉"，它要让四个地方都不再引用它：

1. **入列账本**（`_listed_clip_ids`）—— 权威快照，`clip_queued` 去重的依据；
2. **边界账本**（`_listed_clip_bounds`）—— 排行榜/审计读的边界；
3. **tombstone**（`_deleted_clip_keys`）—— 防止 OCR upsert 把已删切片**复活**；
4. **精修状态**（`_refined_round_keys` / `_clip_refine_state`）—— 解除冻结，
   否则前端会拿着一个已删切片的精修态继续发请求。

以及持续分析任务/作业快照里的 `listed_clips`（同一份数据的两处副本）。

漏掉第 3 条会看到「删了又回来了」；漏掉第 4 条会看到「删了但精修面板还在」。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

_log = logging.getLogger('lsc.handlers')


def register_clip_management_handlers(
    server,
    *,
    analysis_jobs_lock,
    listed_clip_ids: dict,
    listed_clip_bounds: dict,
    deleted_clip_keys: Any,
    bounded_clip_key_add: Callable[[Any, str], None],
    continuous_tasks: dict,
    analysis_jobs: dict,
    refined_round_keys_lock,
    refined_round_keys: set,
    clip_refine_state: dict,
) -> None:
    """注册 `delete_clip`。

    所有状态都由调用方传入 —— 它们与持续分析共用，搬不走。
    注入（而不是在子模块里再 import 一份）保证**全进程只有一份**。

    Args:
        server: WebSocket server（提供 `.on`）。
        analysis_jobs_lock: 保护 `continuous_tasks` / `analysis_jobs` 的锁。
        listed_clip_ids: 入列账本（`room:round_key` → 快照）。
        listed_clip_bounds: 边界账本。
        deleted_clip_keys: tombstone 容器（有界，由 `bounded_clip_key_add` 维护）。
        bounded_clip_key_add: 往 tombstone 里加键，超限时淘汰最旧。
        continuous_tasks: 持续分析任务状态表。
        analysis_jobs: 分析作业状态表。
        refined_round_keys_lock: 保护 `refined_round_keys` 的锁。
        refined_round_keys: 已冻结精修的键集合。
        clip_refine_state: 精修状态（按裸 `round_key` 索引）。
    """

    @server.on('delete_clip')
    async def handle_delete_clip(data):
        """删除已入列切片：从权威快照移除并记 tombstone，防止 OCR upsert 复活。"""
        room_id = data.get('room_id', '')
        round_key = data.get('round_key', '') or data.get('clip_id', '')
        if not room_id or not round_key:
            return {'success': False, 'error': 'room_id 与 round_key 均不能为空'}
        listed_key = f"{room_id}:{round_key}"
        removed = False

        with analysis_jobs_lock:
            if listed_key in listed_clip_ids:
                listed_clip_ids.pop(listed_key, None)
                removed = True
            listed_clip_bounds.pop(listed_key, None)
            # tombstone：防止 OCR upsert 把已删切片复活
            bounded_clip_key_add(deleted_clip_keys, listed_key)
            for task_state in continuous_tasks.values():
                snapshots = task_state.get("listed_clips")
                if snapshots and listed_key in snapshots:
                    snapshots.pop(listed_key, None)
            for job_state in analysis_jobs.values():
                snapshots = job_state.get("listed_clips")
                if snapshots and listed_key in snapshots:
                    snapshots.pop(listed_key, None)

        # 解除精修冻结与残留状态，避免引用已删切片（room 作用域 + 裸键兼容）
        with refined_round_keys_lock:
            refined_round_keys.discard(f"{room_id}:{round_key}")
            refined_round_keys.discard(round_key)
        clip_refine_state.pop(round_key, None)

        _log.info("删除切片: room=%s, round_key=%s, removed=%s", room_id, round_key, removed)
        return {'success': True, 'removed': removed}
