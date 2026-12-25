"""Persistence layer unit tests.

Covers room loading/saving (atomic write), analysis result persistence,
stale detection, and edge cases (missing files, malformed JSON).
"""
from __future__ import annotations

import importlib
import inspect
import json
import os
import sys
import threading
from pathlib import Path

# python-backend has hyphen in directory name — import via importlib
_backend_dir = os.path.join(os.path.dirname(__file__), '..', 'python-backend')
_persistence_mod = importlib.import_module('persistence', package=os.path.basename(_backend_dir) if False else '')
# Re-import properly: add dir to path and import directly
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from persistence import (  # noqa: E402
    _analysis_json_path,
    _analysis_lock,
    _ensure_dir,
    _history_lock,
    _rooms_lock,
    _settings_lock,
    is_analysis_stale,
    load_analysis_results,
    load_rooms,
    save_analysis_results,
    save_rooms,
    save_settings,
)


class TestPersistLockGuards:
    """RISK-016：持久化按目标文件拆分锁 —— 不同目标文件互不阻塞。"""

    def test_per_target_locks_exist(self):
        for lock in (_rooms_lock, _settings_lock, _analysis_lock, _history_lock):
            assert isinstance(lock, type(threading.Lock()))

    def test_save_functions_use_per_target_locks(self):
        mod = importlib.import_module("persistence")
        expected = {
            "save_rooms": "_rooms_lock",
            "save_settings": "_settings_lock",
            "save_analysis_results": "_analysis_lock",
            "save_recording_history": "_history_lock",
        }
        for name, lock_name in expected.items():
            source = inspect.getsource(getattr(mod, name))
            assert f"with {lock_name}" in source, f"{name} must hold {lock_name}"
        # 旧的单把全局锁必须已删除：任何函数再引用它都意味着拆分被回退
        for name in ("save_rooms", "save_settings", "save_analysis_results"):
            source = inspect.getsource(getattr(mod, name))
            assert "_persist_lock" not in source, f"{name} 仍在使用旧全局锁 _persist_lock"


class TestSaveSettings:
    """Test settings persistence with atomic write."""

    def test_save_and_load_roundtrip(self, tmp_path: Path):
        path = tmp_path / "settings.json"
        settings = {"output_dir": "/tmp/out", "encoder": "libx264", "crf": 23}
        assert save_settings(settings, path) is True
        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert loaded == settings

    def test_concurrent_save_settings_valid_json(self, tmp_path: Path):
        path = tmp_path / "settings.json"
        errors: list[Exception] = []

        def worker(i: int) -> None:
            try:
                for j in range(10):
                    save_settings({"thread": i, "seq": j}, path)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "thread" in data
        assert "seq" in data


class TestEnsureDir:
    """Test directory creation helper."""

    def test_creates_missing_dir(self, tmp_path: Path):
        target = tmp_path / "sub" / "dir"
        _ensure_dir(target)
        assert target.is_dir()

    def test_existing_dir_no_error(self, tmp_path: Path):
        target = tmp_path / "existing"
        target.mkdir()
        _ensure_dir(target)  # should not raise
        assert target.is_dir()


class TestLoadRooms:
    """Test room loading from JSON."""

    def test_file_not_exists(self, tmp_path: Path):
        result = load_rooms(tmp_path / "nonexistent.json")
        assert result == []

    def test_dict_format_with_rooms(self, tmp_path: Path):
        data = {"rooms": [{"url": "https://example.com", "platform": "bilibili"}]}
        path = tmp_path / "rooms.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        result = load_rooms(path)
        assert len(result) == 1
        assert result[0]["url"] == "https://example.com"

    def test_legacy_list_format(self, tmp_path: Path):
        data = [{"url": "https://a.com"}, {"url": "https://b.com"}]
        path = tmp_path / "rooms.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        result = load_rooms(path)
        assert len(result) == 2

    def test_malformed_json(self, tmp_path: Path):
        path = tmp_path / "rooms.json"
        path.write_text("{not valid json", encoding="utf-8")
        result = load_rooms(path)
        assert result == []

    def test_dict_without_rooms_key(self, tmp_path: Path):
        data = {"not_rooms": []}
        path = tmp_path / "rooms.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        result = load_rooms(path)
        assert result == []

    def test_rooms_not_list(self, tmp_path: Path):
        data = {"rooms": "not a list"}
        path = tmp_path / "rooms.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        result = load_rooms(path)
        assert result == []


class TestSaveRooms:
    """Test room saving with atomic write."""

    def test_save_and_load_roundtrip(self, tmp_path: Path):
        rooms = [{"url": "https://test.com", "platform": "direct"}]
        path = tmp_path / "rooms.json"
        assert save_rooms(rooms, path) is True
        loaded = load_rooms(path)
        assert loaded == rooms

    def test_atomic_no_tmp_file_left(self, tmp_path: Path):
        rooms = [{"url": "https://example.com"}]
        path = tmp_path / "rooms.json"
        save_rooms(rooms, path)
        # No leftover .tmp files
        assert not path.with_suffix(".json.tmp").exists()

    def test_save_empty_list(self, tmp_path: Path):
        path = tmp_path / "rooms.json"
        assert save_rooms([], path) is True
        loaded = load_rooms(path)
        assert loaded == []

    def test_save_unicode_content(self, tmp_path: Path):
        rooms = [{"name": "测试房间", "url": "https://bilibili.com/123"}]
        path = tmp_path / "rooms.json"
        assert save_rooms(rooms, path) is True
        loaded = load_rooms(path)
        assert loaded[0]["name"] == "测试房间"


class TestAnalysisPersistence:
    """Test analysis results save/load/stale detection."""

    def _make_video(self, tmp_path: Path) -> str:
        """Create a fake video file and return its path."""
        video = tmp_path / "recording.mp4"
        video.write_bytes(b"fake video data")
        return str(video)

    def test_analysis_json_path(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        path = _analysis_json_path(video)
        assert path.name == "recording.analysis.json"
        assert path.parent == tmp_path

    def test_save_and_load_analysis(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        highlights = [{"start": 0.0, "end": 10.0, "score": 0.8}]
        assert save_analysis_results(video, "room1", "combined", highlights, 5.2, {"audio": 0.5}) is True

        loaded = load_analysis_results(video)
        assert loaded is not None
        assert loaded["room_id"] == "room1"
        assert loaded["mode"] == "combined"
        assert loaded["analysis_time_sec"] == 5.2
        assert len(loaded["highlights"]) == 1
        assert loaded["video_mtime"] > 0

    def test_load_nonexistent_analysis(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        assert load_analysis_results(video) is None

    def test_is_stale_file_removed(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        highlights = []
        save_analysis_results(video, "room1", "combined", highlights)
        loaded = load_analysis_results(video)

        # Remove the video file
        os.remove(video)
        assert is_analysis_stale(video, loaded) is True

    def test_is_not_stale_when_only_mtime_changed(self, tmp_path: Path):
        """只改 mtime、体积未变 ⇒ 仍算有效（2026-09-18 契约变更）。

        旧断言在这里期望 True，但那正是被修掉的缺陷：复制录像、搬目录、
        moov 修复后重写容器都会推进 mtime 而内容未变，单 mtime 判据会静默
        丢掉数小时的分析结果。现在要求 mtime + 体积两个证据同时变化。
        """
        video = self._make_video(tmp_path)
        save_analysis_results(video, "room1", "combined", [])
        loaded = load_analysis_results(video)

        old_mtime = os.path.getmtime(video) - 5.0
        os.utime(video, (old_mtime, old_mtime))
        assert is_analysis_stale(video, loaded) is False

    def test_is_stale_when_mtime_and_size_changed(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        save_analysis_results(video, "room1", "combined", [])
        loaded = load_analysis_results(video)

        with open(video, "ab") as fh:
            fh.write(b"additional-recording-bytes")
        future = os.path.getmtime(video) + 5.0
        os.utime(video, (future, future))
        assert is_analysis_stale(video, loaded) is True

    def test_is_stale_mtime_changed_without_size_evidence(self, tmp_path: Path):
        """老 sidecar 没有 video_size ⇒ 保持原来的严格判据，不因升级而放宽。"""
        video = self._make_video(tmp_path)
        save_analysis_results(video, "room1", "combined", [])
        loaded = load_analysis_results(video)
        legacy = {k: v for k, v in loaded.items() if k != "video_size"}

        future = os.path.getmtime(video) + 5.0
        os.utime(video, (future, future))
        assert is_analysis_stale(video, legacy) is True

    def test_is_not_stale_when_mtime_same(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        save_analysis_results(video, "room1", "combined", [])
        loaded = load_analysis_results(video)

        assert is_analysis_stale(video, loaded) is False

    def test_is_stale_no_mtime_field(self, tmp_path: Path):
        video = self._make_video(tmp_path)
        stored = {"room_id": "room1"}  # no video_mtime
        assert is_analysis_stale(video, stored) is True

    def test_save_analysis_malformed_path(self, tmp_path: Path):
        # Save to a directory that can't be created (invalid)
        highlights = [{"start": 0.0, "end": 5.0}]
        # Should not raise, just return False or True depending on OS
        result = save_analysis_results(str(tmp_path / "nonexistent" / "vid.mp4"), "r1", "ai", highlights)
        # Either True (if dir created) or False — just verify no crash
        assert isinstance(result, bool)
