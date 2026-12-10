"""create_clip_snapshot handler 和 export_clip clip_id 模式测试 — TDD。"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

# 添加路径
_python_backend = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
if _python_backend not in sys.path:
    sys.path.insert(0, _python_backend)

from lsc.core.models import RoomTimeSnapshot
from lsc.core.services.timeline_service import TimelineService


class _FakeServer:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def decorator(fn):
            self.handlers[name] = fn
            return fn

        return decorator


class _FakeBridge:
    def __init__(self):
        self.broadcasts = []

    def queue_broadcast(self, payload):
        self.broadcasts.append(payload)


@pytest.fixture
def timeline_service():
    return TimelineService()


@pytest.fixture
def active_timeline(timeline_service):
    """创建一个活动的 TimelineContext。"""
    snapshots = {
        "room-1": RoomTimeSnapshot(
            room_id="room-1",
            preview_epoch_id="epoch-1",
            recording_id="rec-1",
            recording_to_common_delta=100.0,
            align_confidence=0.95,
            media_start_mono=100.0,
        ),
        "room-2": RoomTimeSnapshot(
            room_id="room-2",
            preview_epoch_id="epoch-2",
            recording_id="rec-2",
            recording_to_common_delta=105.0,
            align_confidence=0.85,
            media_start_mono=105.0,
        ),
    }
    return timeline_service.create_timeline("room-1", snapshots)


class TestCreateClipSnapshotLogic:
    def test_create_single_room_snapshot(self, timeline_service, active_timeline):
        """单房间创建 ClipSnapshot 成功。"""
        clip = timeline_service.create_clip_snapshot(
            active_timeline.timeline_id, "room-1", 10.0, 25.0, source="manual"
        )
        assert clip is not None
        assert clip.room_id == "room-1"
        assert clip.common_start == 10.0
        assert clip.common_end == 25.0
        assert clip.recording_id == "rec-1"

    def test_create_multi_room_snapshots(self, timeline_service, active_timeline):
        """多房间原子创建 ClipSnapshot。"""
        clips = []
        shared_group = "group_shared_test"
        for room_id in ["room-1", "room-2"]:
            clip = timeline_service.create_clip_snapshot(
                active_timeline.timeline_id, room_id, 10.0, 25.0,
                clip_group_id=shared_group,
            )
            assert clip is not None
            clips.append(clip)
        # 同一批创建的 clips 应有相同的 clip_group_id
        assert clips[0].clip_group_id == clips[1].clip_group_id
        assert clips[0].clip_group_id == shared_group

    def test_multi_room_create_rolls_back_partial_batch(self, timeline_service, active_timeline):
        """任一路失败时删除本批已创建的 clips（模拟 handler 原子语义）。"""
        shared_group = "group_rollback_test"
        created_ids: list[str] = []
        failed_room = None
        for room_id in ["room-1", "room-missing", "room-2"]:
            clip = timeline_service.create_clip_snapshot(
                active_timeline.timeline_id, room_id, 10.0, 25.0,
                clip_group_id=shared_group,
            )
            if clip is None:
                for cid in created_ids:
                    timeline_service.delete_clip_snapshot(cid)
                failed_room = room_id
                break
            created_ids.append(clip.clip_id)
        assert failed_room == "room-missing"
        assert len(created_ids) == 1
        assert timeline_service.get_clip_snapshot(created_ids[0]) is None

    def test_create_snapshot_invalid_time(self, timeline_service, active_timeline):
        """无效时间范围应失败。"""
        clip = timeline_service.create_clip_snapshot(
            active_timeline.timeline_id, "room-1", 25.0, 10.0
        )
        assert clip is None

    def test_create_snapshot_exports_to_recording_time(self, timeline_service, active_timeline):
        """验证 common 时间正确转换为录制文件时间。"""
        clip = timeline_service.create_clip_snapshot(
            active_timeline.timeline_id, "room-1", 120.0, 135.0
        )
        assert clip is not None
        # common=120 → recording = 120 - recording_to_common_delta(100) = 20
        ctx = timeline_service.get_timeline(active_timeline.timeline_id)
        rec_time = ctx.common_to_recording("room-1", 120.0)
        assert rec_time == pytest.approx(20.0)


class TestExportClipById:
    def test_export_by_clip_id_success(self, timeline_service, active_timeline):
        """通过 clip_id 查找受信任文件。"""
        # 创建 ClipSnapshot
        clip = timeline_service.create_clip_snapshot(
            active_timeline.timeline_id, "room-1", 120.0, 135.0
        )
        # 验证 recording_id 匹配
        stored = timeline_service.get_clip_snapshot(clip.clip_id)
        assert stored is not None
        assert stored.recording_id == "rec-1"

    def test_export_recording_id_changed(self, timeline_service, active_timeline):
        """recording_id 变化后 export 应失败（文件不可信）。"""
        clip = timeline_service.create_clip_snapshot(
            active_timeline.timeline_id, "room-1", 120.0, 135.0
        )
        # 模拟录制重连（recording_id 变化）
        timeline_service.on_recording_id_change("room-1", "rec-1-new")
        # clip 的 recording_id 应仍是旧的
        stored = timeline_service.get_clip_snapshot(clip.clip_id)
        assert stored.recording_id == "rec-1"  # 冻结的值
        # 验证 recording_id 不匹配
        assert stored.recording_id != "rec-1-new"

    def test_export_nonexistent_clip(self, timeline_service):
        """不存在的 clip_id 应返回 None。"""
        stored = timeline_service.get_clip_snapshot("nonexistent-clip")
        assert stored is None

    def test_export_by_id_does_not_map_recording_range_twice(self, timeline_service, tmp_path, monkeypatch):
        """ClipSnapshot 已是公共轴快照，入队时必须声明录制坐标已完成换算。"""
        recording = tmp_path / "recording.mp4"
        recording.write_bytes(b"media")
        snapshots = {
            "room-1": RoomTimeSnapshot(
                room_id="room-1",
                recording_id="rec-1",
                recording_to_common_delta=100.0,
                align_confidence=0.95,
                media_start_mono=100.0,
            ),
        }
        ctx = timeline_service.create_timeline("room-1", snapshots)
        clip = timeline_service.create_clip_snapshot(ctx.timeline_id, "room-1", 120.0, 135.0)

        room = SimpleNamespace(
            room_id="room-1",
            recording_id="rec-1",
            record_manifest_path="",
            record_output_path=str(recording),
            content_offset=1.5,
        )
        manager = SimpleNamespace(get_room=lambda room_id: room if room_id == "room-1" else None)
        server = _FakeServer()
        bridge = _FakeBridge()
        queued = {}

        async def fake_queue_export(*args, **kwargs):
            queued["args"] = args
            queued["kwargs"] = kwargs
            return {"success": True, "job_id": "job-1"}

        from handlers import timeline_handlers

        monkeypatch.setattr(timeline_handlers, "get_timeline_service", lambda: timeline_service)
        timeline_handlers.register_timeline_handlers(
            server,
            bridge=bridge,
            manager=manager,
            queue_export=fake_queue_export,
        )

        # 模拟预览重建/重新对齐导致 TimelineContext 失效；snapshot 自身仍应可精确导出。
        timeline_service.invalidate_timeline(ctx.timeline_id, "preview_epoch_change")
        result = asyncio.run(server.handlers["export_clip_by_id"]({"clip_id": clip.clip_id}))

        assert result["success"] is True
        assert queued["args"][1:3] == (20.0, 35.0)
        assert queued["kwargs"]["pre_mapped"] is True


class TestTimelineUpdatedBroadcast:
    """clip_ready 由 False 翻 True 时广播 timeline_updated（BUG-03 后端侧）。"""

    @staticmethod
    def _register(timeline_service, monkeypatch, times: int = 1):
        from handlers import timeline_handlers

        server = _FakeServer()
        bridge = _FakeBridge()
        manager = SimpleNamespace(get_room=lambda room_id: None)

        async def fake_queue_export(*args, **kwargs):
            return {"success": True, "job_id": "job-1"}

        monkeypatch.setattr(timeline_handlers, "get_timeline_service", lambda: timeline_service)
        for _ in range(times):
            timeline_handlers.register_timeline_handlers(
                server,
                bridge=bridge,
                manager=manager,
                queue_export=fake_queue_export,
            )
        return bridge

    @staticmethod
    def _timeline_updated(bridge: _FakeBridge) -> list[dict]:
        return [msg for msg in bridge.broadcasts if msg.get("type") == "timeline_updated"]

    def test_clip_ready_flip_broadcasts_timeline_updated(
        self, timeline_service, monkeypatch,
    ):
        bridge = self._register(timeline_service, monkeypatch)
        snapshots = {
            "room-1": RoomTimeSnapshot(room_id="room-1", align_confidence=0.9),
            "room-2": RoomTimeSnapshot(room_id="room-2", align_confidence=0.9),
        }
        ctx = timeline_service.create_timeline("room-1", snapshots)
        assert ctx is not None
        assert ctx.clip_ready is False
        bridge.broadcasts.clear()

        # 两路录制依次就绪：只有最后一路让 clip_ready False→True 才广播
        timeline_service.on_recording_id_change("room-1", "rec-1", media_start_mono=100.0)
        assert self._timeline_updated(bridge) == []
        timeline_service.on_recording_id_change("room-2", "rec-2", media_start_mono=105.0)

        updated = self._timeline_updated(bridge)
        assert len(updated) == 1
        # payload 与 timeline_ready 同构：整份 TimelineContext 包在 timeline 键下
        assert set(updated[0]["data"].keys()) == {"timeline"}
        payload = updated[0]["data"]["timeline"]
        from handlers import timeline_handlers

        assert payload == timeline_handlers.timeline_to_dict(ctx)
        assert payload["timeline_id"] == ctx.timeline_id
        assert payload["clip_ready"] is True
        assert payload["room_snapshots"]["room-1"]["recording_id"] == "rec-1"
        assert payload["room_snapshots"]["room-2"]["recording_id"] == "rec-2"

    def test_repeated_registration_broadcasts_once(self, timeline_service, monkeypatch):
        """register_timeline_handlers 被重复调用时监听器不得重复注册。"""
        bridge = self._register(timeline_service, monkeypatch, times=2)
        snapshots = {
            "room-1": RoomTimeSnapshot(room_id="room-1", align_confidence=0.9),
        }
        ctx = timeline_service.create_timeline("room-1", snapshots)
        assert ctx is not None
        bridge.broadcasts.clear()

        timeline_service.on_recording_id_change("room-1", "rec-1", media_start_mono=100.0)

        updated = self._timeline_updated(bridge)
        assert len(updated) == 1, f"重复注册导致广播了 {len(updated)} 次"

    def test_unchanged_clip_ready_does_not_broadcast(self, timeline_service, monkeypatch):
        """clip_ready 未变化（如首帧校正）时不得重复广播 timeline_updated。"""
        bridge = self._register(timeline_service, monkeypatch)
        snapshots = {
            "room-1": RoomTimeSnapshot(
                room_id="room-1", recording_id="rec-1", align_confidence=0.9,
            ),
        }
        ctx = timeline_service.create_timeline("room-1", snapshots)
        assert ctx is not None
        assert ctx.clip_ready is True
        bridge.broadcasts.clear()

        timeline_service.on_recording_id_change("room-1", "rec-1", media_start_mono=300.0)

        assert self._timeline_updated(bridge) == []
