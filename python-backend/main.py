"""LSC Electron 后端入口。

同时启动：
- RoomOrchestrator（编排线程，无 Qt）
- WebSocket 服务器（运行在工作线程，与前端通信）

全局异常处理（项目记忆硬约束）：
- sys.excepthook 捕获未处理异常
- RotatingFileHandler 滚动文件日志
"""
from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import shutil
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path

# 路径设置
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HERE = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# Windows embeddable Python 的 ._pth 会忽略 PYTHONPATH；显式加载安装器写入
# 当前用户目录的运行时依赖。
_RUNTIME_PACKAGES = os.environ.get('LSC_PYTHON_PACKAGES')
if _RUNTIME_PACKAGES and _RUNTIME_PACKAGES not in sys.path:
    sys.path.insert(0, _RUNTIME_PACKAGES)


def _get_log_dir() -> str:
    """日志目录：优先 userData/logs（Electron 提供），回退到 ~/.lsc/LiveStreamClipper/logs。"""
    candidates = [
        os.environ.get('LSC_LOG_DIR'),
        os.path.join(os.path.expanduser('~'), '.lsc', 'LiveStreamClipper', 'logs'),
        os.path.join(_HERE, 'logs'),
    ]
    for d in candidates:
        if d:
            try:
                os.makedirs(d, exist_ok=True)
                if os.access(d, os.W_OK):
                    return d
            except OSError:
                continue
    return os.path.join(_HERE, 'logs')


class _CompressedRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """带压缩的滚动文件日志处理器（P3-3: 日志压缩和清理）。

    轮转时将旧日志压缩为 .gz 格式，节省约 80% 磁盘空间。
    """

    def doRollover(self) -> None:
        """执行轮转并压缩旧日志"""
        import gzip
        super().doRollover()
        # 压缩轮转后的旧日志
        for i in range(self.backupCount, 0, -1):
            sfn = f"{self.baseFilename}.{i}"
            dfn = f"{self.baseFilename}.{i}.gz"
            if os.path.exists(sfn) and not os.path.exists(dfn):
                try:
                    with open(sfn, 'rb') as f_in, gzip.open(dfn, 'wb') as f_out:
                        shutil.copyfileobj(f_in, f_out)
                    os.remove(sfn)
                except OSError as exc:
                    # 轮转压缩失败会让旧日志以未压缩形态残留：不影响运行，但吃掉
                    # 备份配额时等于静默丢历史日志，留 debug 便于对账。
                    logging.getLogger(__name__).debug("log rotation compress failed %s: %s", sfn, exc)


def _setup_logging() -> logging.Logger:
    """配置根 logger：控制台 + 滚动文件日志（2MB × 5）。

    环境变量：
    - LSC_LOG_LEVEL: 设置根日志级别（DEBUG/INFO/WARNING/ERROR），默认 INFO
    - LSC_LOG_DEBUG_LOGGERS: 逗号分隔的 logger 名，强制设为 DEBUG（如 'lsc.analyzer'）
      例：LSC_LOG_DEBUG_LOGGERS=lsc.analyzer,lsc.handlers
    """
    log_dir = _get_log_dir()
    log_file = os.path.join(log_dir, 'backend.log')

    # 根级别：默认 INFO，可通过环境变量覆盖
    root_level_name = os.environ.get('LSC_LOG_LEVEL', 'INFO').upper()
    root_level = getattr(logging, root_level_name, logging.INFO)

    root = logging.getLogger()
    root.setLevel(root_level)
    # 清理可能存在的 handlers（避免重复添加）
    root.handlers.clear()

    fmt = logging.Formatter(
        '%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )

    # 控制台输出（Electron 会捕获 stdout/stderr 写入 userData/logs/backend.log）
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)

    # 滚动文件日志：单文件 2MB，保留 5 个备份，压缩旧日志（P3-3: 日志压缩和清理）
    try:
        file_handler = _CompressedRotatingFileHandler(
            log_file, maxBytes=2 * 1024 * 1024, backupCount=5, encoding='utf-8',
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError as exc:
        # 日志目录不可写时仅用控制台
        print(f"[warn] failed to create file log handler at {log_file}: {exc}", file=sys.stderr)

    # P0/P1: 允许通过环境变量强制指定 logger 为 DEBUG 级别
    # 用法：LSC_LOG_DEBUG_LOGGERS=lsc.analyzer
    debug_loggers = os.environ.get('LSC_LOG_DEBUG_LOGGERS', '').strip()
    backend_log = logging.getLogger('lsc.backend')
    if debug_loggers:
        for name in debug_loggers.split(','):
            name = name.strip()
            if name:
                logging.getLogger(name).setLevel(logging.DEBUG)
                backend_log.info("强制 DEBUG 级别: %s (via LSC_LOG_DEBUG_LOGGERS)", name)

    return backend_log


def _install_exception_hook(log: logging.Logger) -> None:
    """安装 sys.excepthook + threading.excepthook，将未捕获异常桥接到 logging。"""
    def _hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        log.error("Unhandled exception: %s", ''.join(traceback.format_exception(exc_type, exc_value, exc_tb)))
        # 同步打到 stderr 供 Electron 捕获
        traceback.print_exception(exc_type, exc_value, exc_tb, file=sys.stderr)

    def _thread_hook(args):
        # threading.ExceptHookArgs 字段名为 exc_traceback（非 exc_tb）
        tb = getattr(args, 'exc_traceback', None) or getattr(args, 'exc_tb', None)
        log.error(
            "Unhandled exception in thread %s: %s",
            args.thread.name,
            ''.join(traceback.format_exception(args.exc_type, args.exc_value, tb)),
        )

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


def _heal_orphan_recordings(manager) -> list[str]:
    """启动期自愈：把「已停写但仍是 `_录制中` 名」的录像补齐收尾。

    为什么必须在启动期做：`_finalize_and_commit_recording` 的 P1 契约规定"源被占用时
    宁可没改名也绝不留重复副本"，于是改名失败会**保留 `_录制中` 名**；而剪映草稿的
    守卫（`python-backend/handlers/jianying_handlers.py`）只按**文件名**判"仍在录制"，
    于是这段录像**永远导不出草稿**，且 `is_recording` 已是 False、用户也无法靠
    "停止录制"再触发一次（2026-09-11 实测现场：录制已结束，两次生成草稿都被拒）。

    根目录取 `RoomOrchestrator._output_dir` 与各房间的已知目录；仍在录的房间路径
    通过 `active_paths` 排除。任何异常都不得拦住启动。
    """
    from lsc.core.recording_layout import heal_stale_in_progress_recordings

    roots: list[str] = []
    active: list[str] = []
    for attr in ("_output_dir", "output_dir"):
        value = getattr(manager, attr, "")
        if value:
            roots.append(str(value))
    try:
        # 后端是用 `RoomOrchestrator()` 无参构造的，`_output_dir` 可能为空；
        # 配置里的 output_dir 才是真实录制根（实测默认 ~/LSC/output）。
        from handlers.room_handler import load_settings  # 定义在 room_handler，不在 lsc.config

        settings_dir = (load_settings() or {}).get("output_dir")
        if settings_dir:
            roots.append(str(settings_dir))
    except Exception as exc:  # noqa: BLE001 - 读不到配置不影响"用房间目录自愈"这条路
        # 自愈路径会退化成只用房间目录：不致命，但本地媒体白名单可能漏掉
        # 配置里的 output_dir 根，留 debug 便于解释"回看偶发不可用"。
        _log.debug("local media root bootstrap from settings failed: %s", exc)
    try:
        rooms = manager.list_rooms()
    except Exception:  # noqa: BLE001 - 房间枚举失败不影响自愈以外的启动流程
        rooms = []
    for room in rooms or []:
        current = str(getattr(room, "record_output_path", "") or "")
        if current:
            if getattr(room, "is_recording", False):
                active.append(current)
            roots.append(str(Path(current).parent))
        for attr in ("reconnect_output_dir", "output_bundle_dir"):
            value = getattr(room, attr, "")
            if value:
                roots.append(str(value))
    return heal_stale_in_progress_recordings(roots, active_paths=active)


def start_parent_watchdog(
    *,
    stop_event: threading.Event,
    log: logging.Logger,
    request_stop: Callable[[], None],
) -> threading.Thread | None:
    """启动 LSC_PARENT_PID 看门狗：Electron 异常退出时回调 request_stop。

    三个引导入口共用（RISK-016）。未设置 LSC_PARENT_PID 时返回 None。
    """
    try:
        parent_pid = int(os.environ.get("LSC_PARENT_PID", "0") or 0)
    except ValueError:
        parent_pid = 0
    if parent_pid <= 0:
        return None

    def _watch() -> None:
        try:
            import psutil
        except ImportError:
            return
        while not stop_event.wait(2.0):
            if psutil.pid_exists(parent_pid):
                continue
            log.warning("Electron parent process exited; stopping backend (parent_pid=%s)", parent_pid)
            request_stop()
            return

    thread = threading.Thread(
        target=_watch,
        name="electron-parent-watchdog",
        daemon=True,
    )
    thread.start()
    return thread


def bootstrap_runtime(
    manager,
    *,
    log: logging.Logger | None = None,
    stop_event: threading.Event | None = None,
    request_stop: Callable[[], None] | None = None,
) -> bool:
    """三个引导入口（main.py / server.py __main__ / start.py）共用的启动期基建。

    RISK-016：此前 server.py __main__ 与 start.py 两个次入口缺失房间恢复、
    录像自愈与父进程看门狗，行为与主入口漂移。

    步骤：
    1. 数据目录实例锁（`.lsc-backend.lock`，PID + 时间戳；另一活后端占用时
       拒绝启动，陈旧锁按死 PID 自动回收）；
    2. ``restore_persisted_rooms``：从 rooms.json 恢复房间（重启恢复唯一来源）；
    3. ``_heal_orphan_recordings``：补齐「已停写但仍 ``_录制中``」的录像收尾；
    4. LSC_PARENT_PID 看门狗（提供 stop_event 时启动）。

    Returns:
        False = 启动必须中止（数据目录被另一个活实例占用，且未设
        ``LSC_ALLOW_MULTI_INSTANCE=1``）。
    """
    logger = log if log is not None else _log
    lock_ok, lock_message = acquire_instance_lock()
    if not lock_ok:
        logger.error("%s", lock_message)
        return False
    from handlers.room_handler import restore_persisted_rooms

    try:
        restored = restore_persisted_rooms(manager)
        logger.info("Restored %d persisted room(s) before WebSocket startup", restored)
    except Exception:
        # 房间恢复失败不应阻止后端启动；连接后仍可手动重新添加。
        logger.exception("Failed to restore persisted rooms")

    # 启动期自愈：补齐"录制已停、但收尾改名失败"留下的 `_录制中` 录像。
    # 不做的话这类录像会永久挡住剪映草稿导出（详见 _heal_orphan_recordings 文档）。
    try:
        healed = _heal_orphan_recordings(manager)
        if healed:
            logger.warning(
                "启动自愈：已补齐 %d 个未收尾录像（原名含 '_录制中' 会挡住草稿导出）: %s",
                len(healed), ", ".join(os.path.basename(p) for p in healed),
            )
        else:
            logger.info("启动自愈：无未收尾录像")
    except Exception:
        logger.exception("启动自愈未收尾录像失败（不影响启动）")

    if stop_event is not None:
        start_parent_watchdog(
            stop_event=stop_event,
            log=logger,
            request_stop=request_stop or (lambda: stop_event.set()),
        )
    return True


def _close_ws_loop(broadcaster: asyncio.Future | None, loop: asyncio.AbstractEventLoop) -> None:
    """ws 线程停机收尾：取消 broadcaster 并关闭事件循环。

    RISK-016：``asyncio.CancelledError`` 自 Python 3.8 起继承 **BaseException**，
    只捕 ``Exception`` 会让 ``loop.close()`` 被跳过（停机链中断，线程带着活
    loop 退出）。
    """
    if broadcaster is not None:
        broadcaster.cancel()
        try:
            loop.run_until_complete(asyncio.gather(broadcaster, return_exceptions=True))
        except BaseException as exc:  # noqa: BLE001 - CancelledError/SystemExit 都不能跳过 close
            _log.debug("broadcaster cleanup raised (ignored): %r", exc)
    try:
        loop.close()
    except Exception as exc:
        _log.debug("loop.close failed (ignored): %s", exc)


_log = _setup_logging()
_install_exception_hook(_log)


from broadcast_hub import BroadcastHub
from persistence import (
    acquire_instance_lock,
    flush_pending_room_saves,
    release_instance_lock,
)
from server import LSCWebSocketServer

from lsc.core.orchestrator import RoomOrchestrator


class LSCWebSocketBackend:
    def __init__(self):
        self.manager = RoomOrchestrator()
        self.manager.start()
        self.bridge = BroadcastHub(self.manager)
        self.server = LSCWebSocketServer(host="127.0.0.1", port=9876)
        self._ws_thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shutdown = False
        # 用于解除 server.start() 中 `await asyncio.Future()` 的阻塞。
        # stop() 时 set 此 event，run_until_complete 会正常返回。
        self._stop_event: asyncio.Event | None = None
        self._main_stop = threading.Event()
        self._stop_lock = threading.Lock()
        self._parent_watch_thread: threading.Thread | None = None

    def _start_parent_watchdog(self) -> None:
        """Electron 异常退出时主动清理录制/预览/分析及 FFmpeg 子进程。

        实现已抽到模块级 `start_parent_watchdog`（RISK-016：三个引导入口共用）。
        """
        self._parent_watch_thread = start_parent_watchdog(
            stop_event=self._main_stop,
            log=_log,
            request_stop=self.stop,
        )

    def _run_ws_server(self):
        """在工作线程中运行 WebSocket 服务器。"""
        from handlers.room_handler import register_room_handlers

        # 用局部变量持有 loop/event：`self._loop` / `self._stop_event` 的类型是
        # 「可空」（在 __init__ 里先置 None），本函数之外没人再改赋值，但 mypy 无法
        # 从"三行之前刚 new 出来"推出非 None，于是每个用法点都报 union-attr。
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        stop_event = asyncio.Event()
        self._stop_event = stop_event

        # 房间恢复 / 录像自愈 / 实例锁已上移到 start() 里的 bootstrap_runtime
        # （RISK-016：三个入口共用同一套启动基建；本线程启动时它们已全部完成）。

        register_room_handlers(self.server, self.bridge)

        # 启动广播推送任务
        broadcaster = loop.create_task(self._broadcast_coroutine())

        async def _serve():
            """包装 server.start()，附加 stop_event 等待，使其可被停止。"""
            serve_task = loop.create_task(self.server.start())
            stop_task = loop.create_task(stop_event.wait())
            try:
                # 哪个先完成都触发停止：server.start 异常退出 或 stop_event 被 set
                await asyncio.wait({serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                # 取消未完成的任务
                for t in (serve_task, stop_task):
                    if not t.done():
                        t.cancel()
                        try:
                            await t
                        except asyncio.CancelledError:
                            pass  # 主动取消：控制流，非错误
                        except Exception as exc:
                            # 被取消的任务自身抛错：照常放行停机，但留痕
                            _log.debug("cancelled task raised: %s", exc)

        try:
            loop.run_until_complete(_serve())
        except asyncio.CancelledError:
            pass
        except Exception:
            _log.exception("WebSocket server thread crashed")
        finally:
            # RISK-016：CancelledError 继承 BaseException，不能让它跳过 loop.close()
            _close_ws_loop(broadcaster, loop)
            _log.info("WebSocket server thread exited")

    async def _broadcast_coroutine(self):
        """协程版广播循环：从 bridge 队列取消息并发送（事件驱动唤醒）。
        Note: server.broadcast uses _json_dumps internally.
        """
        from server import drain_merge_broadcasts
        wake = asyncio.Event()
        self.bridge.bind_async_wake(asyncio.get_running_loop(), wake)
        while not self._shutdown:
            try:
                merged = drain_merge_broadcasts(self.bridge)
                if not merged:
                    wake.clear()
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        pass
                    continue
                for msg in merged:
                    # 统一委托 server.broadcast：复用其 _redact_public_payload
                    # 脱敏边界与 2s/15s 慢客户端契约（单次超时只标记、持续慢才剔除、
                    # 硬异常立即剔除）。旧本地实现是 1s 超时 + 单次异常立即踢人，
                    # 违反 2026-09 收紧契约（渲染进程单次卡顿被踢 → 全房预览停摆）。
                    # _seq/_coalesced 必须一并透传：§2.1 的缺号告警此前因
                    # 只转发 type/data 而整体空转（顶层序列号被丢弃）。
                    await self.server.broadcast(
                        str(msg.get('type', '')),
                        msg.get('data'),
                        seq=msg.get('_seq'),
                        coalesced=msg.get('_coalesced'),
                    )
            except Exception:
                _log.exception("broadcast error, retrying in 1s")
                await asyncio.sleep(1)

    def start(self):
        _log.info("Starting LSC Electron backend...")
        # 赛事回放保护影子模式（切换前取数，见
        # docs/plans/valorant-broadcast-inpoint-workstream-20260910.md §3 第 1 步）。
        # 启动即自证开关是否真的透传到了后端：Electron 侧对后端子进程使用环境变量
        # 白名单（CLAUDE.md §11.2），漏配会被静默丢弃，导致「以为开了」却录完整场
        # 也拿不到影子统计。此处只打印原始值，判定逻辑仍以
        # valorant_ocr_rounds.broadcast_mode_shadow_enabled() 为唯一权威。
        _log.info(
            "broadcast_mode 影子开关 %s=%r",
            "LSC_VALORANT_BROADCAST_MODE_SHADOW",
            os.environ.get("LSC_VALORANT_BROADCAST_MODE_SHADOW", ""),
        )
        # RISK-016：数据目录实例锁 + 房间恢复 + 录像自愈 + 父进程看门狗，
        # 三个引导入口共用同一套顺序。数据目录被另一个活后端占用时拒绝启动
        # （rooms.json 会被互相覆盖；LSC_ALLOW_MULTI_INSTANCE=1 可强制多开）。
        if not bootstrap_runtime(
            self.manager,
            log=_log,
            stop_event=self._main_stop,
            request_stop=self.stop,
        ):
            raise SystemExit("LSC backend bootstrap failed: data dir owned by another live instance")

        self._ws_thread = threading.Thread(target=self._run_ws_server, daemon=True)
        self._ws_thread.start()

        # 等待 WebSocket 线程完成端口绑定（最多 5 秒）
        for _ in range(50):
            if self.server._server is not None:
                port = self.server._bound_port or self.server.port
                _log.info("WebSocket server ready at ws://127.0.0.1:%s", port)
                # 同时打到 stdout 供 Electron 主进程正则匹配
                print(f"WebSocket server ready at ws://127.0.0.1:{port}", flush=True)
                break
            time.sleep(0.1)

        # 主线程阻塞等待停止信号（不再使用 QApplication.exec）
        self._main_stop.wait()

    def stop(self):
        """优雅停止后端。

        通过 set _stop_event 解除 server.start() 中 `await asyncio.Future()`
        的阻塞（旧实现仅设 _shutdown 标志但未调度 loop.stop，导致 ws 线程
        超时被强杀）。
        """
        with self._stop_lock:
            if self._shutdown:
                self._main_stop.set()
                return
            self._shutdown = True
        try:
            from handlers.room_handler import shutdown_room_handlers
            shutdown_room_handlers(timeout_sec=10.0)
        except Exception as exc:
            _log.warning("room handler shutdown failed: %s", exc, exc_info=True)
        try:
            self.manager.shutdown(timeout_sec=10.0)
        except Exception as exc:
            _log.warning("manager shutdown failed: %s", exc, exc_info=True)
        # 1)/2) 通知 ws 层停机。**这两步绝不能挡住第 3 步**：
        #    旧写法把同步的 `WebSocketServer.close()` 塞进
        #    `run_coroutine_threadsafe`（实测 `iscoroutinefunction(close) is False`），
        #    于是每次退出都抛 `TypeError: A coroutine object is required`，而下面
        #    只 `except RuntimeError` —— 异常冲出 stop()，第 3 步的
        #    `_main_stop.set()` 永远不执行，主线程永久卡在 `wait()` 上。
        #    表现就是"退出应用后 python 后端进程残留"。
        #    现在：改用 `call_soon_threadsafe` 在循环线程上调 close()，并把
        #    1)/2) 整体放进 try/finally —— 清理链的后半段必须无条件执行。
        try:
            srv = self.server._server
            if srv is not None and self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(srv.close)
                except Exception as exc:
                    # 不只抓 RuntimeError：停机路径上任何异常都不能往上逃，
                    # 否则后面的 join / 落盘都要少做一步。
                    _log.warning("通知 WebSocket server 关闭失败: %s", exc)
            # 2) set stop_event 让 _serve() 的 await 返回，run_until_complete 正常退出
            if self._stop_event is not None and self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(self._stop_event.set)
                except Exception as exc:
                    _log.warning("set stop_event 失败: %s", exc)
        finally:
            # 3) 解除主线程 wait —— 无条件
            self._main_stop.set()
        # 4) 等待 ws 线程结束（最多 3 秒）；超时未退出必须升级告警而不是静默放弃
        #    （daemon 线程会被强杀，活 loop 上的清理逻辑全部丢失，RISK-016）。
        if self._ws_thread is not None:
            self._ws_thread.join(timeout=3.0)
            if self._ws_thread.is_alive():
                _log.warning(
                    "WebSocket server thread still alive after %.1fs join; "
                    "abandoning daemon thread (cleanup may be incomplete)",
                    3.0,
                )
        # 5) 落盘合并窗口里尚未写出的房间配置。schedule_save_rooms 有 1s 去抖，
        #    关停前 1s 内的增删/排序若不冲刷就静默丢失（rooms.json 是 P0 持久化）。
        #    放在 handler/manager 关停之后：此时不会再有新的 schedule 投递。
        try:
            if not flush_pending_room_saves(fsync=True):
                _log.error("房间配置最终落盘失败（rooms.json 可能落后于内存状态）")
        except Exception as exc:
            # 捕获面刻意宽于 OSError：这是 stop() 的最后一步，抛出去只会把
            # "退出"变成"退出 + 一条看不懂的 traceback"，落盘结果并不会更好。
            _log.error("房间配置最终落盘异常: %s", exc, exc_info=True)
        # 6) 释放数据目录实例锁（崩溃残留由下一轮 acquire 的死 PID 检测回收）
        try:
            release_instance_lock()
        except Exception as exc:
            _log.debug("release_instance_lock failed: %s", exc)
        _log.info("LSC Electron backend stopped")


def main():
    backend = LSCWebSocketBackend()
    try:
        backend.start()
    except KeyboardInterrupt:
        _log.info("Shutting down (KeyboardInterrupt)...")
    except Exception:
        _log.exception("Backend crashed")
        raise
    finally:
        backend.stop()


if __name__ == '__main__':
    main()
