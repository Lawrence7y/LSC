"""TimelineService 单元测试 — TDD 先行。"""
from __future__ import annotations

import pytest

from lsc.core.models import (
    RoomTimeSnapshot,
)
from lsc.core.services.timeline_service import TimelineService


@pytest.fixture
def service():
    return TimelineService()


@pytest.fixture
def valid_snapshots():
    """创建一组有效的房间快照（置信度 >= 0.3）。"""
    return {
        "room-1": RoomTimeSnapshot(
            room_id="room-1",
            preview_epoch_id="epoch-1",
            recording_id="rec-1",
            preview_to_common_delta=1.0,
            recording_to_common_delta=2.0,
            align_confidence=0.95,
            media_start_mono=100.0,
        ),
        "room-2": RoomTimeSnapshot(
            room_id="room-2",
            preview_epoch_id="epoch-2",
            recording_id="rec-2",
            preview_to_common_delta=3.0,
            recording_to_common_delta=4.0,
            align_confidence=0.85,
            media_start_mono=105.0,
        ),
    }


class TestTimelineServiceCreate:
    def test_create_timeline_success(self, service, valid_snapshots):
        """所有房间置信度 >= 0.3 时创建成功。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        assert ctx is not None
        assert ctx.reference_room_id == "room-1"
        assert len(ctx.room_snapshots) == 2
        assert ctx.timeline_id  # 非空 UUID

    def test_create_timeline_reference_missing_from_snapshots(self, service, valid_snapshots):
        """reference_room_id 不在 room_snapshots 中时返回 None。"""
        ctx = service.create_timeline("room-missing", valid_snapshots)
        assert ctx is None
        assert service.get_active_timeline_for_room("room-1") is None

    def test_create_timeline_low_confidence_fails(self, service):
        """任一路置信度 < 0.3 则整组失败。"""
        snapshots = {
            "room-1": RoomTimeSnapshot(
                room_id="room-1", align_confidence=0.95
            ),
            "room-2": RoomTimeSnapshot(
                room_id="room-2", align_confidence=0.1  # 太低
            ),
        }
        ctx = service.create_timeline("room-1", snapshots)
        assert ctx is None

    def test_create_timeline_missing_room_fails(self, service):
        """任一路缺失（空快照）则整组失败。"""
        snapshots = {
            "room-1": RoomTimeSnapshot(room_id="room-1", align_confidence=0.95),
            # room-2 缺失
        }
        ctx = service.create_timeline("room-1", snapshots, required_room_ids=["room-1", "room-2"])
        assert ctx is None

    def test_create_timeline_registers_mapping(self, service, valid_snapshots):
        """创建成功后可通过 room_id 查找 timeline。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        found = service.get_active_timeline_for_room("room-2")
        assert found is not None
        assert found.timeline_id == ctx.timeline_id


class TestTimelineServiceGet:
    def test_get_timeline_by_id(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        found = service.get_timeline(ctx.timeline_id)
        assert found is not None
        assert found.timeline_id == ctx.timeline_id

    def test_get_nonexistent_returns_none(self, service):
        assert service.get_timeline("nonexistent") is None

    def test_get_active_timeline_for_room(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        found = service.get_active_timeline_for_room("room-1")
        assert found is not None
        assert found.timeline_id == ctx.timeline_id

    def test_get_active_timeline_no_room(self, service):
        assert service.get_active_timeline_for_room("nonexistent") is None


class TestTimelineServiceInvalidate:
    def test_invalidate_timeline(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        service.invalidate_timeline(ctx.timeline_id, "test invalidation")
        assert service.get_timeline(ctx.timeline_id) is None
        assert service.get_active_timeline_for_room("room-1") is None

    def test_invalidate_nonexistent_no_error(self, service):
        service.invalidate_timeline("nonexistent", "no crash")

    def test_invalidate_preserves_clip_snapshots(self, service, valid_snapshots):
        """invalidate 后 ClipSnapshot 仍可查询（设计 §5.1）。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        clip = service.create_clip_snapshot(
            ctx.timeline_id, "room-1", 10.0, 25.0, source="manual"
        )
        assert clip is not None
        service.invalidate_timeline(ctx.timeline_id, "context expired")
        assert service.get_timeline(ctx.timeline_id) is None
        found = service.get_clip_snapshot(clip.clip_id)
        assert found is not None
        assert found.clip_id == clip.clip_id
        assert found.recording_id == "rec-1"
        assert found.timeline_id == ctx.timeline_id


class TestTimelineServiceClipSnapshot:
    def test_create_clip_snapshot_success(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        snap = service.create_clip_snapshot(
            ctx.timeline_id, "room-1", 10.0, 25.0, source="manual"
        )
        assert snap is not None
        assert snap.room_id == "room-1"
        assert snap.common_start == 10.0
        assert snap.common_end == 25.0
        assert snap.source == "manual"
        assert snap.clip_id  # 非空 UUID

    def test_create_clip_snapshot_invalid_timeline(self, service):
        snap = service.create_clip_snapshot("nonexistent", "room-1", 10.0, 25.0)
        assert snap is None

    def test_create_clip_snapshot_missing_room(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        snap = service.create_clip_snapshot(ctx.timeline_id, "room-99", 10.0, 25.0)
        assert snap is None

    def test_create_clip_snapshot_negative_time_fails(self, service, valid_snapshots):
        """common_start < 0 应失败。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        snap = service.create_clip_snapshot(ctx.timeline_id, "room-1", -5.0, 25.0)
        assert snap is None

    def test_create_clip_snapshot_inverted_range_fails(self, service, valid_snapshots):
        """common_start >= common_end 应失败。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        snap = service.create_clip_snapshot(ctx.timeline_id, "room-1", 30.0, 25.0)
        assert snap is None

    def test_get_clip_snapshot(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        snap = service.create_clip_snapshot(ctx.timeline_id, "room-1", 10.0, 25.0)
        found = service.get_clip_snapshot(snap.clip_id)
        assert found is not None
        assert found.clip_id == snap.clip_id

    def test_get_nonexistent_clip_snapshot(self, service):
        assert service.get_clip_snapshot("nonexistent") is None

    def test_delete_clip_snapshot(self, service, valid_snapshots):
        ctx = service.create_timeline("room-1", valid_snapshots)
        snap = service.create_clip_snapshot(ctx.timeline_id, "room-1", 10.0, 25.0)
        assert service.delete_clip_snapshot(snap.clip_id) is True
        assert service.get_clip_snapshot(snap.clip_id) is None
        assert service.delete_clip_snapshot(snap.clip_id) is False

    def test_multi_room_create_rolls_back_on_failure(self, service, valid_snapshots):
        """多房间创建时任一路失败应删除本批已创建的 clips。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        shared_group = "group_atomic_test"
        created_ids: list[str] = []
        room_ids = ["room-1", "room-2", "room-missing"]
        failed = False
        for room_id in room_ids:
            clip = service.create_clip_snapshot(
                ctx.timeline_id, room_id, 10.0, 25.0, clip_group_id=shared_group,
            )
            if clip is None:
                for cid in created_ids:
                    service.delete_clip_snapshot(cid)
                failed = True
                break
            created_ids.append(clip.clip_id)
        assert failed is True
        assert created_ids  # room-1 / room-2 曾成功
        for cid in created_ids:
            assert service.get_clip_snapshot(cid) is None


class TestTimelineServiceEpochChange:
    def test_preview_epoch_change_invalidates(self, service, valid_snapshots):
        """预览重建/断线时生成新 epoch_id，旧 TimelineContext 失效。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        old_tid = ctx.timeline_id
        service.on_preview_epoch_change("room-1", "new-epoch")
        assert service.get_timeline(old_tid) is None

    def test_invalidate_preserves_clip_snapshots(self, service, valid_snapshots):
        """Timeline 失效后 ClipSnapshot 仍保留，供 export_clip_by_id 使用。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        clip = service.create_clip_snapshot(ctx.timeline_id, "room-1", 10.0, 25.0)
        assert clip is not None
        service.invalidate_timeline(ctx.timeline_id, "test")
        assert service.get_timeline(ctx.timeline_id) is None
        assert service.get_clip_snapshot(clip.clip_id) is not None

    def test_recording_id_change_invalidates_existing_epoch(self, service, valid_snapshots):
        """已有录制重连后媒体起点失效，旧 TimelineContext 必须失效。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        service.on_recording_id_change("room-1", "new-rec-id", media_start_mono=200.0)
        updated = service.get_timeline(ctx.timeline_id)
        assert updated is None

    def test_first_recording_epoch_updates_media_start(self, service, valid_snapshots):
        """预览先对齐、随后首次录制时，可原子补齐 recording ID 与媒体起点。"""
        valid_snapshots["room-1"].recording_id = ""
        valid_snapshots["room-1"].media_start_mono = 0.0
        valid_snapshots["room-1"].recording_to_common_delta = 1.0
        ctx = service.create_timeline("room-1", valid_snapshots)

        service.on_recording_id_change(
            "room-1",
            "first-rec-id",
            media_start_mono=200.0,
        )

        updated = service.get_timeline(ctx.timeline_id)
        assert updated is not None
        snap = updated.room_snapshots["room-1"]
        assert snap.recording_id == "first-rec-id"
        assert snap.media_start_mono == 200.0
        assert snap.recording_to_common_delta == 201.0


class TestTimelineServiceAtomicAlignment:
    def test_atomic_alignment_all_or_nothing(self, service):
        """原子对齐：任一路缺失或低置信则整组失败，不部分写入。"""
        snapshots = {
            "room-1": RoomTimeSnapshot(room_id="room-1", align_confidence=0.95),
            "room-2": RoomTimeSnapshot(room_id="room-2", align_confidence=0.2),  # 太低
        }
        ctx = service.create_timeline("room-1", snapshots)
        assert ctx is None
        # 确认没有任何 timeline 被创建
        assert service.get_active_timeline_for_room("room-1") is None
        assert service.get_active_timeline_for_room("room-2") is None

    def test_atomic_alignment_success_registers_all(self, service, valid_snapshots):
        """原子对齐成功后所有房间都注册到 timeline。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        assert ctx is not None
        for rid in valid_snapshots:
            found = service.get_active_timeline_for_room(rid)
            assert found is not None
            assert found.timeline_id == ctx.timeline_id


def test_invalidate_listener_registration_is_idempotent() -> None:
    """同一 callback 重复注册必须只投递一次。

    `add_invalidate_listener` 此前是纯 append 且无注销路径，而 invalidate_timeline
    遍历整张表逐个调用：注册方在重连/重建时被再次装配，同一失效事件就会被投递多次。
    """
    svc = TimelineService()
    seen: list[tuple[str, str]] = []

    def listener(timeline_id: str, reason: str) -> None:
        seen.append((timeline_id, reason))

    svc.add_invalidate_listener(listener)
    svc.add_invalidate_listener(listener)
    svc.add_invalidate_listener(listener)

    ctx = svc.create_timeline(
        "room-a",
        {"room-a": RoomTimeSnapshot(room_id="room-a", align_confidence=0.9)},
        ["room-a"],
    )
    assert ctx is not None
    svc.invalidate_timeline(ctx.timeline_id, "epoch_reset")
    assert len(seen) == 1, f"回调被重复投递 {len(seen)} 次"


class TestTimelineServiceContextListener:
    """clip_ready 变化必须通知 context listener（BUG-03 后端侧）。"""

    def test_context_listener_registration_is_idempotent(self) -> None:
        """同一 callback 重复注册只投递一次（与 invalidate listener 同构）。"""
        svc = TimelineService()
        seen: list[str] = []

        def listener(ctx) -> None:
            seen.append(ctx.timeline_id)

        svc.add_context_listener(listener)
        svc.add_context_listener(listener)
        svc.add_context_listener(listener)

        ctx = svc.create_timeline(
            "room-a",
            {"room-a": RoomTimeSnapshot(room_id="room-a", align_confidence=0.9)},
            ["room-a"],
        )
        assert ctx is not None
        assert ctx.clip_ready is False
        svc.on_recording_id_change("room-a", "rec-a", media_start_mono=100.0)
        assert len(seen) == 1, f"callback 被重复投递 {len(seen)} 次"

    def test_context_listener_fires_only_when_clip_ready_flips(self) -> None:
        """仅在 clip_ready 真正翻转时通知；不变化时不得刷屏。"""
        svc = TimelineService()
        snapshots = {
            "room-1": RoomTimeSnapshot(room_id="room-1", align_confidence=0.9),
            "room-2": RoomTimeSnapshot(room_id="room-2", align_confidence=0.9),
        }
        ctx = svc.create_timeline("room-1", snapshots)
        assert ctx is not None
        assert ctx.clip_ready is False

        seen: list[object] = []
        svc.add_context_listener(seen.append)

        # 第一路录制就绪，但还差第二路：clip_ready 仍为 False，不应通知
        svc.on_recording_id_change("room-1", "rec-1", media_start_mono=100.0)
        assert ctx.clip_ready is False
        assert seen == []

        # 第二路就绪：False → True，通知一次
        svc.on_recording_id_change("room-2", "rec-2", media_start_mono=105.0)
        assert len(seen) == 1
        assert seen[0] is ctx
        assert ctx.clip_ready is True

        # 首帧校正路径会带同一 recording_id 再次调用：clip_ready 不变，不得重复通知
        svc.on_recording_id_change("room-2", "rec-2", media_start_mono=205.0)
        assert len(seen) == 1

    def test_context_listener_silent_when_recording_epoch_invalidates(
        self, service, valid_snapshots,
    ) -> None:
        """录制重连走 invalidate_timeline（timeline_invalidated），不得再发 context 通知。"""
        ctx = service.create_timeline("room-1", valid_snapshots)
        assert ctx is not None
        assert ctx.clip_ready is True
        seen: list[object] = []
        service.add_context_listener(seen.append)

        service.on_recording_id_change("room-1", "rec-new", media_start_mono=300.0)

        assert service.get_timeline(ctx.timeline_id) is None
        assert seen == []
