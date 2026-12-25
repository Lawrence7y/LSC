"""房间配置持久化。

将前端传入的房间列表以 JSON 形式保存到本地，程序启动时读取并推送给前端。
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

# RISK-016：按目标文件拆分持久化锁。原先全仓共用一把 _persist_lock，
# save_analysis_results 的 os.fsync 会把 save_rooms / save_settings 一起堵住
# （高频房间快照被分析侧车写盘阻塞 → schedule 窗口越积越大）。
# 同一目标文件的所有读写互斥；不同目标文件互不阻塞。
_rooms_lock = threading.Lock()
_settings_lock = threading.Lock()
_analysis_lock = threading.Lock()
_history_lock = threading.Lock()

# 打包后的项目根目录在安装路径中（通常是 Program Files），不能写入。
# Electron 会将 LSC_DATA_DIR 指向 userData；未设置时保留开发模式的项目内位置。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_PERSISTENCE_ROOT = Path(os.environ.get("LSC_DATA_DIR", _PROJECT_ROOT))
DEFAULT_DATA_DIR = _PERSISTENCE_ROOT / "data"
ROOMS_FILE = DEFAULT_DATA_DIR / "rooms.json"
SETTINGS_FILE = _PERSISTENCE_ROOT / "settings.json"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _log.debug("目录已确保存在: %s", path)


def load_rooms(path: Path | str | None = None) -> list[dict[str, Any]]:
    """从 JSON 文件读取已保存的房间列表。

    支持两种格式：
    - {"rooms": [...]}
    - [...]

    文件不存在时返回空列表；解析失败时尝试从 .bak 备份恢复。
    """
    file_path = Path(path) if path else ROOMS_FILE
    if not file_path.exists():
        _log.info("房间配置文件不存在，使用空列表: %s", file_path)
        return []

    data = _load_json_with_backup(file_path)
    if data is None:
        return []

    if isinstance(data, dict):
        rooms = data.get("rooms", [])
        if not isinstance(rooms, list):
            _log.warning("房间配置格式错误: rooms 字段不是列表")
            return []
        _log.info("已加载 %d 个房间", len(rooms))
        return rooms
    if isinstance(data, list):
        _log.info("已加载 %d 个房间 (legacy list format)", len(data))
        return data
    _log.warning("房间配置格式错误: 未知数据结构 %s", type(data).__name__)
    return []


def _backup_path(file_path: Path) -> Path:
    """配置文件对应的备份路径：{name}.bak。"""
    return file_path.with_suffix(file_path.suffix + ".bak")


def _load_json_with_backup(file_path: Path) -> Any | None:
    """读取 JSON；主文件损坏时尝试从 .bak 备份恢复。

    Returns:
        解析后的数据；主文件与备份均不可用时返回 None。
    """
    try:
        with open(file_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        _log.warning("加载 %s 失败: %s，尝试从备份恢复", file_path.name, exc)

    backup = _backup_path(file_path)
    if not backup.exists():
        _log.warning("无可用备份: %s", backup)
        return None
    try:
        with open(backup, encoding="utf-8") as f:
            data = json.load(f)
        _log.info("已从备份恢复配置: %s", backup.name)
        return data
    except Exception as exc:
        _log.error("备份文件也损坏，放弃恢复: %s", exc)
        return None


def _backup_existing(file_path: Path) -> None:
    """覆盖前将当前文件备份为 .bak（best-effort，失败仅记日志）。"""
    if not file_path.exists():
        return
    try:
        import shutil
        shutil.copy2(file_path, _backup_path(file_path))
    except OSError as exc:
        _log.warning("备份 %s 失败（继续保存）: %s", file_path.name, exc)


def room_payload_violation(rooms: object) -> str | None:
    """返回房间列表的形状违规描述；None 表示可安全落盘。

    `rooms.json` 是重启后恢复房间的**唯一**来源（P0 持久化文件）。WebSocket 入口
    `handle_save_rooms` 已有自己的严格校验，但内部自动保存路径（controller 状态变化 ⇒
    `schedule_save_rooms`）此前**不做任何形状检查**：一旦 controller 出 bug 吐出
    非 dict 条目或缺 `room_id` 的条目，就会被原样写进文件，下次启动直接读不回房间。
    这里刻意**只拒绝、不静默过滤** —— 丢掉条目本身就是数据丢失，宁可整次写入失败并留日志。
    """
    if not isinstance(rooms, list):
        return f"顶层必须是列表，实际 {type(rooms).__name__}"
    for index, room in enumerate(rooms):
        if not isinstance(room, dict):
            return f"第 {index} 个条目不是对象，实际 {type(room).__name__}"
        # 持久层的身份判据比 WebSocket 入口宽松：老文件里 orchestrator 写的是
        # `url`，handler 快照写的是 `room_url`，重启恢复只认这两个字段
        # （room_handler._restore_rooms_from_disk）。这里只要三键之一为非空字符串，
        # 否则拒绝整次写入 —— 一个连地址都没有的条目落盘 = 下次启动凭空少房间。
        identity = room.get("room_id") or room.get("room_url") or room.get("url")
        if not isinstance(identity, str) or not identity.strip():
            return f"第 {index} 个条目既无 room_id 也无 room_url/url"
    return None


def save_rooms(
    rooms: list[dict[str, Any]],
    path: Path | str | None = None,
    *,
    fsync: bool = False,
    save_seq: int | None = None,
) -> bool:
    """将房间列表写入 JSON 文件。

    使用临时文件 + 替换的方式尽量减少写坏文件的概率；
    替换前将上一版好文件备份为 .bak，供损坏时恢复。
    默认不 fsync（高频写合并场景）；flush_pending_saves / 显式 fsync=True 才刷盘。

    ``save_seq``：schedule_save_rooms 分配的单调序号。两个 flush 线程可能
    以旧 payload 后写（Timer 已触发时 cancel() 失效 + 写盘慢），把
    rooms.json 退回旧快照——丢一次房间增删。带序号时在 ``_rooms_lock``
    内做"跳过过期"判定，保证落盘的永远是已调度序列里的最新快照
    （2026-09-24 修复）。
    """
    violation = room_payload_violation(rooms)
    if violation is not None:
        _log.error("拒绝保存房间配置（形状违规）: %s", violation)
        return False
    global _rooms_write_count, _rooms_saved_seq
    file_path = Path(path) if path else ROOMS_FILE
    try:
        with _rooms_lock:
            if save_seq is not None and save_seq < _rooms_saved_seq:
                # 更新的快照已落盘（或正在落盘）：这一份是过期的，跳过
                _log.debug(
                    "跳过过期房间快照 seq=%s（已落盘 seq=%s）", save_seq, _rooms_saved_seq
                )
                return True
            _ensure_dir(file_path.parent)
            tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
            payload = {"rooms": rooms}
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
            _backup_existing(file_path)
            tmp_path.replace(file_path)
            _rooms_write_count += 1
            if save_seq is not None and save_seq > _rooms_saved_seq:
                _rooms_saved_seq = save_seq
        _log.info("已保存 %d 个房间到 %s", len(rooms), file_path.name)
        return True
    except Exception as exc:
        _log.error("保存房间配置失败: %s", exc, exc_info=True)
        return False


_rooms_write_count = 0
_FSYNC_EVERY_N_WRITES = 5
# 单调保存序号：schedule 时分配、落盘时在 _rooms_lock 内比对。
# 只由 _rooms_lock 保护（读写都在 save_rooms 的锁内）。
_rooms_saved_seq = 0
# 已分配（不一定已落盘）的序号：schedule 侧单调递增
_rooms_save_seq = 0
_save_rooms_timer: threading.Timer | None = None
# payload: (rooms 快照, 路径, 单调序号)
_pending_rooms_payload: tuple[list[dict[str, Any]], Path, int] | None = None
_schedule_lock = threading.Lock()


def schedule_save_rooms(
    rooms: list[dict[str, Any]],
    path: Path | str | None = None,
    *,
    delay_sec: float = 1.0,
) -> None:
    """1 秒内多次保存合并为一次；到期后写入，每 N 次才 fsync。"""
    global _save_rooms_timer, _pending_rooms_payload, _rooms_save_seq
    file_path = Path(path) if path else ROOMS_FILE
    # 拷贝列表，避免调用方后续原地改动污染待写快照
    snapshot = [dict(r) for r in rooms]
    with _schedule_lock:
        _rooms_save_seq += 1
        _pending_rooms_payload = (snapshot, file_path, _rooms_save_seq)
        if _save_rooms_timer is not None:
            _save_rooms_timer.cancel()
        timer = threading.Timer(delay_sec, _flush_scheduled_rooms)
        timer.daemon = True
        _save_rooms_timer = timer
        timer.start()


def _flush_scheduled_rooms() -> None:
    global _save_rooms_timer, _pending_rooms_payload
    with _schedule_lock:
        pending = _pending_rooms_payload
        _pending_rooms_payload = None
        _save_rooms_timer = None
    if pending is None:
        return
    rooms, file_path, save_seq = pending
    # RISK-016：_rooms_write_count 的读/写都必须在 _rooms_lock 内（原先锁外读，
    # 与 save_rooms 的锁内写竞争，fsync 周期判定可能错位）。
    with _rooms_lock:
        do_fsync = (_rooms_write_count + 1) % _FSYNC_EVERY_N_WRITES == 0
    save_rooms(rooms, file_path, fsync=do_fsync, save_seq=save_seq)


def flush_pending_room_saves(*, fsync: bool = True) -> bool:
    """立即写出合并队列中的房间配置（关机/测试用）。"""
    global _save_rooms_timer, _pending_rooms_payload
    with _schedule_lock:
        if _save_rooms_timer is not None:
            _save_rooms_timer.cancel()
            _save_rooms_timer = None
        pending = _pending_rooms_payload
        _pending_rooms_payload = None
    if pending is None:
        return True
    rooms, file_path, save_seq = pending
    return save_rooms(rooms, file_path, fsync=fsync, save_seq=save_seq)


def save_settings(
    settings: dict[str, Any],
    path: Path | str | None = None,
    *,
    fsync: bool = False,
) -> bool:
    """将应用设置写入 JSON 文件（原子写入 + 覆盖前 .bak，进程内互斥）。"""
    file_path = Path(path) if path else SETTINGS_FILE
    try:
        with _settings_lock:
            _ensure_dir(file_path.parent)
            tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
            # 与 save_rooms 同口径：覆盖前把上一版好文件备份为 .bak
            if file_path.exists():
                _backup_existing(file_path)
            tmp_path.replace(file_path)
        _log.info("已保存设置到 %s", file_path.name)
        return True
    except Exception as exc:
        _log.error("保存设置失败: %s", exc, exc_info=True)
        return False


# ── 录制历史持久化（RISK-016：与 rooms.json 同口径的耐久度）─────────────
# room_handler 的 RECORDING_HISTORY_FILE 指向 LSC_DATA_DIR（或开发回退目录），
# 调用时显式传 path；这里的默认值只是自检/工具场景的兜底。
HISTORY_FILE = _PERSISTENCE_ROOT / "recording_history.json"


def load_recording_history(
    path: Path | str | None = None,
    *,
    max_entries: int = 500,
) -> list[dict[str, Any]]:
    """读取录制历史；主文件损坏时尝试 .bak 恢复，失败返回空列表。"""
    file_path = Path(path) if path else HISTORY_FILE
    if not file_path.exists():
        return []
    data = _load_json_with_backup(file_path)
    if data is None:
        return []
    if not isinstance(data, list):
        _log.warning("录制历史文件格式错误（顶层不是列表），忽略: %s", file_path.name)
        return []
    # 裁剪至上限，防止历史文件已膨胀（#18）
    return data[-max_entries:]


def save_recording_history(
    history: list[dict[str, Any]],
    path: Path | str | None = None,
    *,
    fsync: bool = False,
) -> bool:
    """原子写入录制历史（tmp + .bak + replace，独立 _history_lock 互斥）。

    RISK-016：与 rooms.json 同口径 —— 覆盖前把上一版好文件备份为 .bak，
    写坏可恢复。调用方（recording_handlers）应经 executor 调本函数，
    不要在 asyncio 事件循环内同步 json.dump（500 条历史可阻塞数十毫秒）。
    失败仅记日志返回 False，不抛异常。
    """
    file_path = Path(path) if path else HISTORY_FILE
    try:
        with _history_lock:
            _ensure_dir(file_path.parent)
            tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(list(history), f, ensure_ascii=False, indent=2)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
            _backup_existing(file_path)
            tmp_path.replace(file_path)
        return True
    except Exception as exc:
        _log.error("保存录制历史失败: %s", exc, exc_info=True)
        return False


# ── 数据目录实例锁（RISK-016：双实例共享 LSC_DATA_DIR 会互相覆盖 rooms.json）─

INSTANCE_LOCK_FILENAME = ".lsc-backend.lock"
_ALLOW_MULTI_INSTANCE_ENV = "LSC_ALLOW_MULTI_INSTANCE"
# 保持打开的锁文件句柄：Windows 上打开中的文件不可被其它进程删除/重建，
# 天然加固互斥；进程退出时由 OS 回收，崩溃残留由死 PID 检测回收。
_instance_lock_fh = None


def _pid_alive(pid: int) -> bool:
    """活 PID 检测；无法验证（无 psutil / 调用失败）时按存活处理（宁可拒绝多开）。"""
    try:
        import psutil
    except ImportError:
        return True
    try:
        return bool(psutil.pid_exists(int(pid)))
    except Exception:
        return True


def acquire_instance_lock(
    data_dir: Path | str | None = None,
    *,
    allow_multi: bool | None = None,
) -> tuple[bool, str]:
    """获取数据目录实例锁（``.lsc-backend.lock``，内容 = PID + 时间戳）。

    - 另一个**活**后端持有 → 拒绝（返回 False，调用方必须中止启动）；
    - 持有者 PID 已死 → 陈旧锁自动回收后重试；
    - 本进程重复调用 → 幂等放行；
    - ``LSC_ALLOW_MULTI_INSTANCE=1`` → 显式跳过（多开自担风险）；
    - 锁文件不可写（只读盘/权限）→ 放行但留 WARNING（数据目录不可写时
      rooms.json 本来也落不了盘，额外的硬失败只会让诊断更难）。

    Returns:
        (是否获得锁, 人类可读说明)。
    """
    global _instance_lock_fh
    if allow_multi is None:
        allow_multi = os.environ.get(_ALLOW_MULTI_INSTANCE_ENV, "").strip() in (
            "1", "true", "True", "yes",
        )
    root = Path(data_dir) if data_dir else _PERSISTENCE_ROOT
    lock_path = root / INSTANCE_LOCK_FILENAME
    if allow_multi:
        return True, f"{_ALLOW_MULTI_INSTANCE_ENV}=1: instance lock skipped ({lock_path})"
    for _attempt in range(2):
        try:
            root.mkdir(parents=True, exist_ok=True)
            # 刻意不用 with：句柄需保持打开 —— Windows 上打开中的文件不可被其它
            # 进程删除/重建，天然加固互斥（release 时才关闭）。SIM115 豁免。
            fh = open(lock_path, "x", encoding="utf-8")  # noqa: SIM115
        except FileExistsError:
            pass
        except OSError as exc:
            _log.warning("实例锁不可用（放行启动）: %s: %s", lock_path, exc)
            return True, f"instance lock unavailable: {exc}"
        else:
            try:
                fh.write(
                    f"{os.getpid()} {datetime.datetime.now().isoformat(timespec='seconds')}\n"
                )
                fh.flush()
            except OSError:
                fh.close()
                raise
            # 保持句柄打开直到 release_instance_lock / 进程退出
            _instance_lock_fh = fh
            return True, f"instance lock acquired: {lock_path} (pid={os.getpid()})"
        # 锁已存在：检查持有者是否还活着
        occupier_pid = 0
        try:
            content = lock_path.read_text(encoding="utf-8").strip()
            occupier_pid = int(content.split()[0])
        except (OSError, ValueError, IndexError):
            occupier_pid = 0
        if occupier_pid == os.getpid():
            return True, "instance lock already owned by this process"
        if _pid_alive(occupier_pid):
            message = (
                f"另一个 LSC 后端实例 (pid={occupier_pid}) 正在使用同一数据目录 ({root})；"
                f"rooms.json/settings.json 会被互相覆盖，拒绝启动。"
                f"如确需多开请设置 {_ALLOW_MULTI_INSTANCE_ENV}=1，"
                f"独立实例请改用 LSC_DATA_DIR 指向不同目录。"
            )
            _log.error("%s", message)
            return False, message
        # 陈旧锁：持有者已死，回收后重试一次
        _log.warning(
            "回收陈旧实例锁（记录 pid=%d 已不存在）: %s", occupier_pid, lock_path,
        )
        try:
            lock_path.unlink()
        except OSError as exc:
            message = f"stale instance lock could not be removed: {exc}"
            _log.error("%s", message)
            return False, message
    return False, f"instance lock contention failed after retries: {lock_path}"


def release_instance_lock(data_dir: Path | str | None = None) -> None:
    """释放实例锁（停机时调用；崩溃残留由下一轮 acquire 的死 PID 检测回收）。"""
    global _instance_lock_fh
    fh, _instance_lock_fh = _instance_lock_fh, None
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass
    root = Path(data_dir) if data_dir else _PERSISTENCE_ROOT
    lock_path = root / INSTANCE_LOCK_FILENAME
    try:
        content = lock_path.read_text(encoding="utf-8").strip()
        owner = int(content.split()[0]) if content else 0
    except (OSError, ValueError, IndexError):
        return
    if owner == os.getpid():
        try:
            lock_path.unlink()
        except OSError as exc:
            _log.debug("实例锁文件删除失败（留待下轮回收）: %s", exc)


# ── 高光分析结果持久化 ──────────────────────────────────────
# 存储位置：录制文件同目录 {basename}.analysis.json
# 与录制文件生命周期绑定，删除录制时分析结果自然清理，无需额外管理

_ANALYSIS_SCHEMA_VERSION = 1


def _analysis_json_path(video_path: str) -> Path:
    """录制文件同目录的分析结果 JSON 路径：{basename}.analysis.json。"""
    p = Path(video_path)
    return p.with_name(p.stem + ".analysis.json")


def save_analysis_results(
    video_path: str,
    room_id: str,
    mode: str,
    highlights: list[dict[str, Any]],
    analysis_time_sec: float = 0.0,
    weights: dict[str, float] | None = None,
) -> bool:
    """保存高光分析结果到录制文件同目录。

    与录制文件生命周期绑定，删除录制时分析结果自然清理。
    ``video_mtime`` 用于校验：录制文件被覆盖重录时 mtime 变化，旧结果失效。

    Returns:
        True 保存成功，False 失败（仅记日志，不抛异常）。
    """
    file_path = _analysis_json_path(video_path)
    try:
        with _analysis_lock:
            mtime = os.path.getmtime(video_path) if os.path.isfile(video_path) else 0.0
            size = os.path.getsize(video_path) if os.path.isfile(video_path) else 0
            payload = {
                "schema_version": _ANALYSIS_SCHEMA_VERSION,
                "room_id": room_id,
                "video_path": video_path,
                "video_mtime": mtime,
                # 第二证据：只看 mtime 会把"复制 / 搬目录 / 改名后 touch"这类
                # 内容未变的触碰也判为过期，等于静默丢弃数小时的分析结果。
                "video_size": size,
                "mode": mode,
                "analyzed_at": _now_iso(),
                "analysis_time_sec": round(analysis_time_sec, 2),
                "weights": weights or {},
                "highlights": highlights,
            }
            _ensure_dir(file_path.parent)
            tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            tmp_path.replace(file_path)
        _log.info("分析结果已保存: %s (%d 段高光, 耗时=%.1fs)", file_path.name, len(highlights), analysis_time_sec)
        return True
    except Exception as exc:
        _log.error("保存分析结果失败: %s", exc, exc_info=True)
        return False


def _finalization_json_path(video_path: str) -> Path:
    """收尾任务状态与录制文件绑定，避免依赖内存或 WebSocket。"""
    p = Path(video_path)
    return p.with_name(p.stem + ".finalization.json")


def save_finalization_job(video_path: str, job: dict[str, Any]) -> bool:
    """原子保存持续分析收尾任务状态。"""
    file_path = _finalization_json_path(video_path)
    try:
        with _analysis_lock:
            _ensure_dir(file_path.parent)
            tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(job, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            tmp_path.replace(file_path)
        _log.info("收尾任务已保存: %s", file_path.name)
        return True
    except (OSError, TypeError, ValueError) as exc:
        _log.error("保存收尾任务失败: %s", exc, exc_info=True)
        return False


def archive_finalization_job(video_path: str) -> bool:
    """归档旧录制路径对应的收尾 sidecar。

    录制停止改名（``*_录制中.mp4 -> *_至_*.mp4``）后调用：新 sidecar 已写入
    新路径时，把旧 sidecar 改名归档，避免恢复扫描时同时读到两份 checkpoint。
    """
    file_path = _finalization_json_path(video_path)
    if not file_path.exists():
        return True
    backup_path = file_path.with_name(file_path.name + ".bak")
    try:
        with _analysis_lock:
            if backup_path.exists():
                backup_path.unlink()
            file_path.rename(backup_path)
        _log.info("已归档收尾 sidecar: %s -> %s", file_path.name, backup_path.name)
        return True
    except OSError as exc:
        _log.warning("归档收尾 sidecar 失败: %s", exc)
        return False


def load_finalization_job(video_path: str) -> dict[str, Any] | None:
    """读取可恢复的收尾任务状态；文件缺失或损坏时返回 None。"""
    file_path = _finalization_json_path(video_path)
    if not file_path.exists():
        return None
    try:
        with open(file_path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError) as exc:
        _log.warning("加载收尾任务失败: %s", exc)
        return None


def load_analysis_results(video_path: str) -> dict[str, Any] | None:
    """读取录制文件同目录的分析结果 JSON。

    Returns:
        完整 dict（含 schema_version/video_mtime/mode/highlights 等），
        文件不存在或解析失败返回 None。调用方应校验 ``video_mtime`` 是否
        匹配当前录制文件（不匹配则视为过期，需重新分析）。
    """
    file_path = _analysis_json_path(video_path)
    if not file_path.exists():
        _log.debug("分析结果文件不存在: %s", file_path)
        return None
    try:
        with open(file_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            # 侧车文件可能被旧版本写坏或被手工编辑过；顶层不是对象时后面所有
            # `.get("highlights")` 都会 AttributeError，在这里就判它无效。
            _log.warning("分析结果文件顶层不是对象，忽略: %s", file_path.name)
            return None
        _log.info("已加载分析结果: %s (%d 段高光)", file_path.name, len(data.get("highlights", [])))
        return data
    except Exception as exc:
        _log.warning("加载分析结果失败: %s", exc)
        return None


def is_analysis_stale(video_path: str, stored: dict[str, Any]) -> bool:
    """校验已存分析结果是否过期。

    判据是 **mtime 变化 + 体积变化 两个证据**，而不是单看 mtime：
    复制录像、搬目录、moov 修复后重写容器都会推进 mtime 而内容（时长/帧）未变，
    单 mtime 判据会把这些情况误判为"分析过期"，静默丢掉数小时的分析成果。
    旧 sidecar 没有 `video_size` 字段时**保持原来的严格判据**，不因升级而放宽。

    录制文件不存在、stored 缺 `video_mtime` 时返回 True。
    """
    if not os.path.isfile(video_path):
        _log.debug("分析结果过期: 录制文件不存在 %s", video_path)
        return True
    stored_mtime = stored.get("video_mtime", 0.0)
    if not stored_mtime:
        _log.debug("分析结果过期: stored 缺少 video_mtime")
        return True
    try:
        current_mtime = os.path.getmtime(video_path)
        if abs(current_mtime - stored_mtime) <= 0.5:
            return False
        stored_size = stored.get("video_size")
        if stored_size is None:
            _log.info("分析结果已过期: mtime 变化且 sidecar 无 video_size 可比对")
            return True
        current_size = os.path.getsize(video_path)
        if current_size == int(stored_size):
            # 内容长度没变 ⇒ 只是被无害触碰（复制/搬移/touch），保留分析结果
            _log.info(
                "mtime 变化 %.1fs 但体积未变(%d B)，判定分析结果仍有效",
                abs(current_mtime - stored_mtime), current_size,
            )
            return False
        _log.info(
            "分析结果已过期: mtime 变化且体积 %d -> %d",
            int(stored_size), current_size,
        )
        return True
    except (OSError, ValueError, TypeError) as exc:
        _log.warning("分析结果过期检查失败: %s", exc)
        return True


def _now_iso() -> str:
    """当前时间的 ISO 8601 字符串（本地时区）。"""
    return datetime.datetime.now().isoformat(timespec="seconds")


# ── P3-1: 配置热更新 ───────────────────────────────────────────────

_settings_watcher = None


def watch_settings(callback: Callable[[dict], None]) -> None:
    """监听 settings.json 文件变化，变化时调用 callback。

    使用轮询方式检测文件修改时间变化（跨平台兼容）。
    """
    global _settings_watcher
    if _settings_watcher is not None:
        return  # 已在监听

    import asyncio

    last_mtime = 0.0
    if SETTINGS_FILE.exists():
        last_mtime = SETTINGS_FILE.stat().st_mtime

    async def _poll():
        nonlocal last_mtime
        while True:
            await asyncio.sleep(3)  # 每 3 秒检查一次
            try:
                if SETTINGS_FILE.exists():
                    current_mtime = SETTINGS_FILE.stat().st_mtime
                    if current_mtime != last_mtime:
                        last_mtime = current_mtime
                        # 局部导入避免与 room_handler 循环依赖
                        from handlers.room_handler import load_settings
                        settings = load_settings()
                        callback(settings)
                        _log.info("配置热更新: settings.json 已变更")
            except Exception as exc:
                _log.debug("配置监听异常: %s", exc)

    loop = asyncio.get_event_loop()
    _settings_watcher = loop.create_task(_poll())


def stop_watch_settings() -> None:
    """停止监听配置文件。"""
    global _settings_watcher
    if _settings_watcher is not None:
        _settings_watcher.cancel()
        _settings_watcher = None
