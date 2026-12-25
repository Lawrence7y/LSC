import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 只为静态检查，运行时不导入内部路径
    from websockets.legacy.server import WebSocketServer

import websockets
from broadcast_hub import PreRedactedBroadcast
from websockets.exceptions import ConnectionClosed
from ws_auth import expected_ws_token, is_origin_allowed, validate_ws_token

from lsc.platforms.redaction import redact_mapping, redact_text

_log = logging.getLogger('lsc.server')


_LOG_MAX_DEPTH = 6  # 递归截断的深度上限：防超深/自引用结构把日志路径本身拖慢
_LOG_MAX_CHARS = 2000  # 单条 payload 的字符上限（结构截断兜底，见 _cap_log_size）


def _truncate_for_log(
    data: Any,
    str_limit: int = 200,
    list_limit: int = 10,
) -> Any:
    """截断超大日志字段，避免日志文件暴增（递归结构截断 + 体积兜底）。"""
    return _cap_log_size(_truncate_struct(data, str_limit, list_limit, 0))


def _truncate_struct(
    data: Any,
    str_limit: int,
    list_limit: int,
    depth: int,
) -> Any:
    """递归结构截断。

    现场（2026-09-14 10:31–10:37）：旧实现只处理顶层 key，嵌套 dict 原样返回，
    于是状态响应里的 ``listed_clips``（每条切片一个完整 dict，含 boundary_*/audit_*
    十几个字段）被整段打进 INFO——5 秒一次轮询，单行 >10KB，backend.log 迅速轮转，
    真实故障线索（扫描超时、收尾补扫）被淹没。

    统一语义：超长字符串→``<str of length N>``；超长列表→``<list of length N>``；
    嵌套 dict/list 逐层套用同一规则；深度超限→``<max depth>``。
    """
    if depth > _LOG_MAX_DEPTH:
        return "<max depth>"
    if isinstance(data, dict):
        data = redact_mapping(data)
        return {
            k: _truncate_struct(v, str_limit, list_limit, depth + 1)
            for k, v in data.items()
        }
    if isinstance(data, list):
        if len(data) > list_limit:
            return f"<list of length {len(data)}>"
        return [_truncate_struct(v, str_limit, list_limit, depth + 1) for v in data]
    if isinstance(data, str) and len(data) > str_limit:
        return f"<str of length {len(data)}>"
    return data


def _cap_log_size(data: Any, max_chars: int = _LOG_MAX_CHARS) -> Any:
    """体积兜底：结构截断挡不住「字段多、值都短」的 payload。

    实测（2026-09-14 现场状态响应）：结构截断后仍是 11743 字符——listed_clips 只有
    8 条（未超 list_limit）、每条内部字符串都不超 200，但 8×20+ 个字段照样堆出 10KB。
    故按渲染长度兜底：超限时降级为「顶层字段名 + 各自体积」，既压掉体积又保留
    「哪个字段变大了」这条线索。
    """
    if not isinstance(data, (dict, list)):
        return data
    try:
        text = str(data)
    except Exception:  # pragma: no cover - 防御：异常 repr 不得打断日志路径
        return "<unrenderable payload>"
    if len(text) <= max_chars:
        return data
    if isinstance(data, dict):
        sizes = {}
        for k, v in data.items():
            try:
                sizes[k] = len(str(v))
            except Exception:  # pragma: no cover
                sizes[k] = -1
        return f"<payload: {len(text)} chars, {len(data)} keys, sizes={sizes}>"
    return f"<payload: {len(text)} chars, list of {len(data)}>"


# 状态轮询响应的日志摘要字段：把「排查时真正要看的那几个数」从大 JSON 里挑出来。
# 完整 payload 仍照旧发给前端，只是不再整段进日志。
_STATUS_SUMMARY_FIELDS = (
    'phase', 'analysis_stage', 'progress', 'analysis_lag_phase',
    'analyzed_duration', 'recorded_duration',
    'analysis_lag_sec', 'analysis_backlog_sec', 'backlog_mode',
    'scan_reason', 'scan_throughput', 'scan_cycle_sec', 'scan_wall_sec',
    'confirmed_rounds', 'pending_rounds', 'listed_clip_count',
    'pending_review_count', 'audit_queue_depth', 'audit_delivered_total',
    'audit_terminal_total', 'finalizing', 'completed',
    'degraded_mode', 'consecutive_scan_timeouts', 'last_scan_error',
)


def _status_summary_for_log(data: Any) -> Any:
    """状态轮询响应的压缩日志形态（保留诊断关键字段 + 切片数）。"""
    if not isinstance(data, dict):
        return _truncate_for_log(data)
    summary = {key: data[key] for key in _STATUS_SUMMARY_FIELDS if key in data}
    listed = data.get('listed_clips')
    if isinstance(listed, list):
        summary['listed_clips'] = f"<{len(listed)} clips>"
    # 摘要白名单之外的字段只报数量，便于发现"哪天又多了个大字段"。
    extra = [
        k for k in data
        if k not in _STATUS_SUMMARY_FIELDS and k != 'listed_clips'
    ]
    if extra:
        summary['_other_keys'] = f"<{len(extra)} keys>"
    # 摘要是从原始 payload 里挑出来的，仍须过一遍脱敏 + 长度截断。
    return _truncate_for_log(summary)


def _redact_public_payload(data: Any) -> Any:
    """Redact values before they cross the WebSocket boundary.

    OPT-02 单次脱敏快路径：`PreRedactedBroadcast` 标记的载荷已由构造方
    （room_handler 的 rooms_updated 构造）完成整棵树脱敏，这里只浅拷贝一次、
    绝不二次遍历。任何未打标的消息仍走全量 redact_mapping —— 零脱敏缺口。
    """
    if isinstance(data, PreRedactedBroadcast):
        return dict(data)
    if isinstance(data, dict):
        return redact_mapping(data)
    if isinstance(data, list):
        return [
            _redact_public_payload(item) if isinstance(item, (dict, list))
            else redact_text(item) if isinstance(item, str) else item
            for item in data
        ]
    return redact_text(data) if isinstance(data, str) else data


class _NumpyJSONEncoder(json.JSONEncoder):
    """自定义 JSON encoder，处理 numpy 数值类型。"""

    def default(self, obj):
        try:
            import numpy as np
            if isinstance(obj, np.integer):
                return int(obj)
            if isinstance(obj, np.floating):
                if math.isnan(obj) or math.isinf(obj):
                    return None
                return float(obj)
            if isinstance(obj, np.ndarray):
                return obj.tolist()
        except ImportError:
            pass
        return super().default(obj)


def _json_dumps(obj) -> str:
    """带 numpy 兼容的紧凑 JSON 序列化（OPT-02）。

    `ensure_ascii=False`（中文直出 UTF-8，省去 Unicode 转义序列）+ 紧凑分隔符
    （无空格），12 房 rooms_updated 序列化开销显著下降；websockets 以 UTF-8
    文本帧发送，前端 `JSON.parse` 对两种形态无感。
    """
    return json.dumps(obj, cls=_NumpyJSONEncoder, ensure_ascii=False, separators=(",", ":"))


def _port_occupier_info(port: int) -> str:
    """尽力识别占用端口的进程（RISK-016：端口回退时给出现场证据）。

    psutil 的 net_connections 在部分系统需要提权/可能超时：任何失败都降级为
    空串，绝不影响端口回退主流程。
    """
    try:
        import psutil

        for conn in psutil.net_connections(kind="inet"):
            laddr = getattr(conn, "laddr", None)
            if laddr is None or getattr(laddr, "port", None) != port:
                continue
            if getattr(conn, "status", "") != psutil.CONN_LISTEN:
                continue
            pid = getattr(conn, "pid", None) or 0
            if pid <= 0:
                return "occupier=<unknown pid>"
            try:
                proc = psutil.Process(pid)
                return f"occupier pid={pid} name={proc.name()}"
            except Exception:
                return f"occupier pid={pid}"
    except Exception:
        return ""
    return ""


class LSCWebSocketServer:
    # 单次 send 超时只记为「变慢起点」，持续慢超 _SLOW_KICK_AFTER_SEC 才剔除。
    # 渲染进程单次卡顿（React 大快照重渲染 / GC）会让 send 短暂超时——
    # 2026-09-01 22:56 一次踢出导致唯一客户端断连、全部房间预览同时停滞，
    # 因此禁止单次超时直接踢人；真正死连接由硬异常或 ping_timeout 兜底。
    _SEND_TIMEOUT_SEC = 2.0
    _SLOW_KICK_AFTER_SEC = 15.0

    def __init__(self, host: str = 'localhost', port: int = 19876, fallback_ports: list[int] | None = None):
        self.host = host
        self.port = port
        self.fallback_ports = fallback_ports or [19877, 19878, 19879, 19880]
        self.clients: set = set()
        self.handlers: dict[str, Callable] = {}
        self.connect_handlers: list[Callable] = []
        # 只给类型检查用：`WebSocketServer` 走 TYPE_CHECKING 导入（它在 websockets
        # 12.x 是顶层导出、在别的版本里只剩 legacy.server 路径）。属性目标的注解
        # CPython 不在运行时求值，实测 `self.x: Undefined | None = None` 不报错，
        # 因此无需引号（引号会被 ruff UP037 判成冗余）。
        self._server: WebSocketServer | None = None
        self._bound_port: int | None = None
        # client -> 首次发送超时的 monotonic 时刻；发送成功即清除
        self._slow_since: dict[Any, float] = {}

    @property
    def bound_port(self) -> int | None:
        """返回实际绑定的端口（可能与配置的 port 不同，因端口回退）。"""
        return self._bound_port

    def on(self, message_type: str, handler: Callable | None = None):
        """注册消息处理器，支持装饰器用法：@server.on('type')"""
        def decorator(fn: Callable) -> Callable:
            if message_type in self.handlers:
                prev = self.handlers[message_type]
                raise ValueError(
                    f"Duplicate handler registration for '{message_type}': "
                    f"already registered to {getattr(prev, '__name__', '?')} in {getattr(prev, '__module__', '?')}, "
                    f"attempted override by {getattr(fn, '__name__', '?')} in {getattr(fn, '__module__', '?')}"
                )
            self.handlers[message_type] = fn
            _log.debug("registered handler: %s -> %s", message_type, getattr(fn, '__name__', '?'))
            return fn

        if handler is None:
            return decorator
        return decorator(handler)

    def on_connect(self, handler: Callable | None = None):
        """注册客户端连接成功后的回调，支持装饰器用法。"""
        def decorator(fn: Callable) -> Callable:
            self.connect_handlers.append(fn)
            return fn

        if handler is None:
            return decorator
        return decorator(handler)

    async def handle_client(self, websocket):
        """处理客户端连接 — 握手后首帧认证（Token 不再通过 URL 传递）"""
        # S-4: Origin 校验 - 仅允许 Electron (file://) 和本地开发服务器
        origin = ''
        if hasattr(websocket, 'request_headers'):
            headers = websocket.request_headers
            getter = getattr(headers, 'get', None)
            if callable(getter):
                origin = getter('origin') or getter('Origin') or ''
            elif isinstance(headers, dict):
                origin = headers.get('origin') or headers.get('Origin') or ''
        # 打包后的 Electron ``file://`` 渲染器在部分 Chromium 版本中不会
        # 发送 Origin。后续首帧仍强制校验由主进程注入的随机 Token，且服务
        # 仅绑定到 loopback，因此可安全兼容这种本地受信调用。
        if origin and not is_origin_allowed(origin):
            _log.warning("Rejected WebSocket connection from origin: %s", origin)
            close_fn = getattr(websocket, 'close', None)
            if callable(close_fn):
                await close_fn(code=1008, reason='Origin not allowed')
            return

        # 握手后首帧认证：等待客户端发送 auth 消息，Token 不再出现在 URL 中
        authenticated = False
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=5.0)
            try:
                data = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                data = {}
            token = data.get('token')
            if data.get('type') == 'auth' and validate_ws_token(token):
                authenticated = True
            elif data.get('type') == 'auth':
                _log.warning(
                    "Rejected WebSocket auth: provided token length=%d, expected token configured=%s",
                    len(token) if isinstance(token, str) else 0,
                    bool(expected_ws_token()),
                )
        except asyncio.TimeoutError:
            pass
        except websockets.ConnectionClosed:
            return

        if not authenticated:
            _log.warning("Rejected WebSocket connection: auth failed or timeout")
            close_fn = getattr(websocket, 'close', None)
            if callable(close_fn):
                await close_fn(code=1008, reason='Auth required')
            return

        self.clients.add(websocket)
        _log.info(f"Client connected (auth OK). Total: {len(self.clients)}")

        for handler in self.connect_handlers:
            try:
                await handler(websocket)
            except websockets.ConnectionClosed:
                _log.info("Client disconnected during connect handler")
                return
            except Exception as exc:
                _log.error(f"Connect handler error: {exc}", exc_info=True)

        pending: set[asyncio.Task] = set()

        # 令牌桶速率限制：每连接每秒最多 100 条消息
        _rate_limit_tokens = 100
        _rate_limit_refill_at = time.monotonic() + 1.0

        async def _check_rate_limit() -> bool:
            nonlocal _rate_limit_tokens, _rate_limit_refill_at
            now = time.monotonic()
            if now >= _rate_limit_refill_at:
                _rate_limit_tokens = 100
                _rate_limit_refill_at = now + 1.0
            if _rate_limit_tokens > 0:
                _rate_limit_tokens -= 1
                return True
            return False

        async def dispatch(message: str):
            msg_type = None
            request_id = None
            # 速率限制检查
            if not await _check_rate_limit():
                _log.warning("Rate limit exceeded, rejecting message with error frame")
                try:
                    data = json.loads(message)
                    request_id = data.get('request_id')
                    msg_type = data.get('type')
                except Exception:
                    request_id = None
                    msg_type = None
                try:
                    await websocket.send(json.dumps({
                        'type': 'error',
                        'request_id': request_id,
                        'data': {
                            'error': 'rate_limited',
                            'message': '消息过于频繁，已被限流，请稍后重试',
                            'original_type': msg_type,
                        },
                    }, ensure_ascii=False))
                except Exception:
                    pass
                return
            try:
                data = json.loads(message)
                msg_type = data.get('type')
                msg_data = data.get('data', {})
                log_data = _truncate_for_log(msg_data)
                high_freq_types = frozenset({
                    'mse_segment', 'mse_init', 'rooms_updated',
                    'export_progress', 'get_export_job_status', 'medium_tick',
                })
                if msg_type in high_freq_types:
                    _log.debug("Received WS message: type=%s", msg_type)
                else:
                    _log.info("Received WS message: type=%s, data=%s", msg_type, log_data)

                handler = self.handlers.get(msg_type)
                if handler is None:
                    _log.warning("Unknown message type: %s", msg_type)
                    if isinstance(msg_type, str) and msg_type:
                        error_payload: dict[str, Any] = {
                            "type": f"{msg_type}_response",
                            "success": False,
                            "error": f"Unknown action: {msg_type}",
                        }
                        unknown_data = data.get('data')
                        unknown_request_id = data.get('request_id')
                        if unknown_request_id is None and isinstance(unknown_data, dict):
                            unknown_request_id = unknown_data.get('request_id')
                        if unknown_request_id is not None:
                            error_payload["request_id"] = unknown_request_id
                        try:
                            await websocket.send(_json_dumps(error_payload))
                        except websockets.ConnectionClosed as send_exc:
                            _log.debug(
                                "Client disconnected before unknown-action response for %s: %s",
                                msg_type,
                                redact_text(str(send_exc)),
                            )
                    return
                request_id = msg_data.pop('request_id', None) if isinstance(msg_data, dict) else None
                result = await handler(msg_data)
                if result is None:
                    return
                if request_id is not None and isinstance(result, dict):
                    result['request_id'] = request_id
                if msg_type not in high_freq_types:
                    if msg_type == 'get_continuous_analysis_status':
                        # 状态轮询是 5s 级高频，且 payload 里含完整 listed_clips：
                        # 只记诊断摘要，避免单行 >10KB 把故障线索淹掉。
                        _log.info(
                            "Sending WS response: type=%s_response, data=%s",
                            msg_type,
                            _status_summary_for_log(result),
                        )
                    else:
                        _log.info("Sending WS response: type=%s_response, data=%s", msg_type, _truncate_for_log(result))
                await websocket.send(_json_dumps({
                    'type': f'{msg_type}_response',
                    'data': _redact_public_payload(result),
                }))
            except json.JSONDecodeError:
                _log.warning(
                    "Invalid JSON format received (truncated): %s",
                    redact_text(message[:500]),
                )
            except websockets.ConnectionClosedOK as exc:
                # 客户端在 handler 执行/响应发送期间正常关闭（1000 OK），
                # 属于连接生命周期的一部分，不是后端异常，不得记 ERROR。
                _log.debug("Client disconnected during %s: %s", msg_type, redact_text(str(exc)))
                return
            except Exception as exc:
                _log.error("Error handling message: %s", redact_text(exc), exc_info=True)
                if msg_type is not None:
                    try:
                        error_data: dict[str, Any] = {
                            'success': False,
                            'error': redact_text(exc),
                        }
                        if request_id is not None:
                            error_data['request_id'] = request_id
                        await websocket.send(_json_dumps({
                            'type': f'{msg_type}_response',
                            'data': error_data,
                        }))
                    except Exception as send_exc:
                        _log.debug("Failed to send error response: %s", redact_text(send_exc))

        # Process messages sequentially per connection to guarantee in-order
        # handler execution. Previously each message spawned an independent
        # asyncio.create_task, so a later message (e.g. export_clip) could
        # complete before an earlier one (e.g. set_mark_in) whose state it
        # depends on. Handlers are non-blocking (long work is queued), so
        # serialization does not stall the connection.
        try:
            async for message in websocket:
                await dispatch(message)
        except ConnectionClosed:
            pass
        finally:
            # `pending` is kept for backward compatibility but is no longer
            # populated under sequential processing. If any stray tasks exist
            # (e.g. from connect handlers), bound the wait so a slow/stuck
            # task cannot block disconnect cleanup indefinitely.
            if pending:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True),
                        timeout=3.0,
                    )
                except asyncio.TimeoutError:
                    for t in pending:
                        t.cancel()
            self.clients.discard(websocket)
            self._slow_since.pop(websocket, None)
            _log.info(f"Client disconnected. Total: {len(self.clients)}")

    def _on_send_success(self, client) -> None:
        """发送成功即清除变慢标记，避免历史卡顿累积误踢。"""
        self._slow_since.pop(client, None)

    def _on_send_timeout(self, client, label: str) -> None:
        """超时只标记变慢起点；持续慢才剔除（见类常量注释）。"""
        now = time.monotonic()
        first = self._slow_since.setdefault(client, now)
        if now - first < self._SLOW_KICK_AFTER_SEC:
            _log.debug("Slow WebSocket client send (%s): stalled %.1fs, keeping connection",
                       label, now - first)
            return
        self._slow_since.pop(client, None)
        self.clients.discard(client)
        _log.warning(
            "Removed slow WebSocket client (%s): send stalled %.1fs > %ds",
            label, now - first, self._SLOW_KICK_AFTER_SEC,
        )

    def _on_send_error(self, client, label: str) -> None:
        """硬异常（连接已关闭/协议损坏）立即剔除。"""
        self._slow_since.pop(client, None)
        self.clients.discard(client)
        _log.debug("Removed dead WebSocket client (%s)", label)

    async def _send_all(self, message: str | bytes, label: str) -> None:
        """向所有客户端发送一帧，并按超时/异常分类处理慢客户端。"""
        if not self.clients:
            return

        async def _send_one(client):
            try:
                await asyncio.wait_for(client.send(message), timeout=self._SEND_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                self._on_send_timeout(client, label)
            except Exception:
                self._on_send_error(client, label)
            else:
                self._on_send_success(client)

        await asyncio.gather(
            *[_send_one(client) for client in list(self.clients)],
            return_exceptions=True,
        )

    async def broadcast(self, message_type: str, data: Any, seq: int | None = None, coalesced: int | None = None):
        """广播消息给所有客户端。

        高频消息（mse_segment/mse_init/rooms_updated/export_progress）不记录 INFO，
        避免日志文件被淹没。确保 INFO 中 MSE 分片记录为 0。

        ``seq``：CLAUDE.md §2.1 的广播序列号（BroadcastHub 在队列入队时分配），
        注入 ``data._seq`` 供前端缺号检测消费；``coalesced``：drain 合并时该
        消息所在桶被合并掉的条数，前端据此把「设计内塌号」与「真丢消息」
        区分开（只有无法解释的缺口才触发全量同步）。
        """
        if not self.clients:
            return

        safe_data = _redact_public_payload(data)
        if isinstance(safe_data, dict) and (seq is not None or coalesced is not None):
            # 注入到脱敏后的新 dict，不改动调用方传入的对象
            safe_data = dict(safe_data)
            if seq is not None:
                safe_data['_seq'] = int(seq)
            if coalesced is not None:
                safe_data['_coalesced'] = int(coalesced)
        message = _json_dumps({
            'type': message_type,
            'data': safe_data
        })

        await self._send_all(message, 'broadcast')

        # 高频消息不记录 INFO，确保 INFO 中 MSE 记录为 0
        _HIGH_FREQ_BROADCASTS = frozenset({
            'mse_segment', 'mse_init', 'rooms_updated',
            'export_progress', 'medium_tick',
        })
        if message_type not in _HIGH_FREQ_BROADCASTS:
            log_data = _truncate_for_log(safe_data)
            _log.debug(f"Broadcasted WS message: type={message_type}, data={log_data}")

    async def broadcast_bytes(self, payload: bytes) -> None:
        """广播原始二进制帧（用于 MSE fMP4，避免 base64）。"""
        await self._send_all(payload, 'bytes')

    async def broadcast_mse(
        self,
        kind: str,
        room_id: str,
        payload: bytes,
        *,
        channel: str = "live",
        stream_id: str = "",
    ) -> None:
        """广播 MSE init/segment 为二进制帧（支持 channel 与 stream_id 路由）。"""
        from mse_ws_frames import pack_mse_frame
        await self.broadcast_bytes(
            pack_mse_frame(kind, room_id, payload, channel=channel, stream_id=stream_id)
        )

    async def _heartbeat_loop(self):
        """定期广播心跳（P3-2: 后端心跳检测）。"""
        while True:
            try:
                await asyncio.sleep(5)
                if self.clients:
                    await self.broadcast('heartbeat', {'ts': time.time()})
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _log.debug("heartbeat broadcast error: %s", exc)

    async def start(self):
        """启动服务器，支持端口回退（主端口被占用时尝试备用端口）。"""
        ports_to_try = [self.port] + [p for p in self.fallback_ports if p != self.port]
        last_error = None

        for port in ports_to_try:
            try:
                if port != self.port:
                    _log.warning(f"Port {self.port} unavailable, trying fallback port {port}...")
                async with websockets.serve(
                    self.handle_client, self.host, port,
                    # 对齐 payload：单房 8s@16kHz float32 的 base64 ≈ 683KB，多房累计可达数 MB。
                    # legacy websockets 对超 max_size 的消息直接关闭连接（1009 message too big），
                    # 导致 align_preview_audio 整帧被拒 + 前端 WS 重连重建预览。
                    max_size=16 * 1024 * 1024,
                    # Detect silent TCP drops (network partition, killed
                    # client). Without keepalive pings, a half-open socket
                    # stays in self.clients indefinitely (#98).
                    ping_interval=20, ping_timeout=20,
                ) as srv:
                    self._server = srv
                    self._bound_port = port
                    _log.info(f"WebSocket server listening on ws://{self.host}:{port}")
                    # 启动心跳任务
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop())
                    try:
                        await asyncio.Future()  # 永远运行
                        return  # 正常退出时返回
                    finally:
                        heartbeat_task.cancel()
            except OSError as e:
                # RISK-016：端口回退时尽力报出占用者身份（PID/进程名），
                # 排查「为什么后端换了端口」不用再猜。
                occupier = _port_occupier_info(port)
                _log.warning(
                    "Port %s unavailable (%s)%s",
                    port,
                    e,
                    f": {occupier}" if occupier else " (occupier not inspectable)",
                )
                last_error = e
                continue

        # 所有端口都失败
        raise RuntimeError(f"Failed to bind WebSocket server on any port ({ports_to_try}): {last_error}")


# 全局服务器实例
server = LSCWebSocketServer()


def drain_merge_broadcasts(bridge):
    """从 bridge 队列消费所有待发消息，按规则做 last-value coalesce。

    - rooms_updated / system_stats / continuous_analysis_status：按 type 合并
    - recording_stopped / clip_* / mse_* / export_progress：按 type + room_id/job_id 分桶
    - 其余消息：不合并（每条保留）

    返回保序的消息列表，供 _broadcast_coroutine 发送。
    """
    _LAST_VALUE_TYPES = frozenset({
        'rooms_updated',
        'system_stats',
        'continuous_analysis_status',
        'analysis_progress',
    })

    def _keyed(msg_type: str, data: dict[str, Any]) -> str | None:
        if msg_type == 'recording_stopped':
            return f"{msg_type}:{data.get('room_id', '')}"
        if msg_type == 'room_updated':
            return f"{msg_type}:{data.get('room_id', '')}"
        if msg_type in ('clip_completed', 'clip_failed', 'export_progress', 'clip_export_started'):
            return f"{msg_type}:{data.get('job_id') or data.get('clip_id', '')}"
        if msg_type in ('mse_error', 'mse_reconnecting', 'mse_reconnected', 'mse_init'):
            return f"{msg_type}:{data.get('room_id', '')}"
        if msg_type == 'clip_queued':
            return f"{msg_type}:{data.get('room_id', '')}:{data.get('clip_id') or data.get('round_key', '')}"
        if msg_type == 'highlight_stream':
            return f"{msg_type}:{data.get('room_id', '')}:{data.get('start', '')}"
        if msg_type in ('timeline_invalidated', 'timeline_invalidated_broadcast'):
            return f"{msg_type}:{data.get('timeline_id') or data.get('reason', '')}"
        if msg_type == 'timeline_ready':
            return msg_type
        if msg_type == 'continuous_highlights':
            return f"{msg_type}:{data.get('room_id', '')}"
        if msg_type == 'clip_confirm_status':
            return f"{msg_type}:{data.get('room_id', '')}:{data.get('round_key', '')}"
        return None

    messages: list[dict[str, Any]] = []
    while True:
        msg = bridge.get_broadcast(block=False)
        if msg is None:
            break
        messages.append(msg)

    # RISK-013：生产者侧 last-value 槽位（BroadcastHub._pending_last_value）里的
    # 最新样本也要取走，否则高频遥测只写槽不入队时永远没人投递。槽位在队列
    # 之后拉取：槽内样本是 drain 开始后仍可能被新值覆盖的最新态，最终状态
    # 以最后投递的这份为准；与队列消息之间的微秒级交错窗口最多造成一次
    # 无害的旧态后置（rooms_updated 是全表替换、与其它事件互不覆盖，且下一轮
    # drain 自愈），不引入票据/重排序的复杂度。
    pull_pending = getattr(bridge, "pull_pending_last_value", None)
    if callable(pull_pending):
        messages.extend(pull_pending())

    coalesced: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    dropped: dict[str, int] = {}
    for msg in messages:
        msg_type = msg.get('type', '')
        data = msg.get('data') if isinstance(msg.get('data'), dict) else {}
        if msg_type in _LAST_VALUE_TYPES:
            key = msg_type
        else:
            keyed = _keyed(msg_type, data or {})
            key = keyed if keyed is not None else f"{msg_type}:{id(msg)}"
        if key not in coalesced:
            order.append(key)
            coalesced[key] = msg
        else:
            # last-value 合并：被合并掉的旧消息其顶层 _seq 随之消失 ⇒ 前端
            # 按原始序列号看会出现"设计内塌号"。在幸存消息上记账
            # （_coalesced = 本桶合并掉几条），前端按此预算解释缺口，
            # 只对无法解释的塌号报警（CLAUDE.md §2.1）。
            dropped[key] = dropped.get(key, 0) + 1
            coalesced[key] = msg
    result: list[dict[str, Any]] = []
    for key in order:
        msg = coalesced[key]
        if dropped.get(key):
            msg = dict(msg)
            msg['_coalesced'] = dropped[key]
        result.append(msg)
    return result


def main():
    """独立入口：参考 main.py 的两线程模型启动后端。

    RoomOrchestrator 在独立编排线程运行；WebSocket 在工作线程；
    BroadcastHub 负责事件→WS 广播队列。
    """
    import threading

    from broadcast_hub import BroadcastHub
    from handlers.room_handler import register_room_handlers

    # RISK-016：三个引导入口共用同一套启动期基建（实例锁 + 房间恢复 +
    # 录像自愈 + LSC_PARENT_PID 看门狗），次入口不再漂移。
    from main import bootstrap_runtime

    from lsc.core.orchestrator import RoomOrchestrator

    manager = RoomOrchestrator()
    manager.start()
    bridge = BroadcastHub(manager)

    loop = asyncio.new_event_loop()
    stop_event = threading.Event()
    if not bootstrap_runtime(
        manager,
        log=_log,
        stop_event=stop_event,
        request_stop=stop_event.set,
    ):
        # 数据目录被另一个活后端占用：拒绝双开（rooms.json 会被互相覆盖）。
        raise SystemExit("lsc backend bootstrap failed: data dir owned by another live instance")

    async def _drain_broadcasts():
        """从 bridge 队列消费广播消息并推送给 WebSocket 客户端（事件驱动）。"""
        wake = asyncio.Event()
        bridge.bind_async_wake(loop, wake)
        while True:
            try:
                merged = drain_merge_broadcasts(bridge)
                if not merged:
                    wake.clear()
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        pass
                    continue
                for msg in merged:
                    # _seq/_coalesced 透传：§2.1 缺号告警此前因只转发 type/data
                    # 而整体空转（顶层序列号在广播协程被丢弃）。
                    await server.broadcast(
                        msg.get('type'),
                        msg.get('data', {}),
                        seq=msg.get('_seq'),
                        coalesced=msg.get('_coalesced'),
                    )
            except Exception:
                # 广播循环不得因单条意外异常永久停播：不可序列化对象/网络抖动
                # 杀死协程后队列只进不出，前端停在旧状态且后端无恢复路径
                # （main.py 主入口的同款兜底，2026-09-24 补齐）。
                _log.exception("broadcast error in __main__ entry, retrying in 1s")
                await asyncio.sleep(1)

    async def _start_export_queue():
        """启动全局导出队列 worker。"""
        from handlers.room_handler import _ensure_export_queue
        await _ensure_export_queue()

    def _run_ws():
        asyncio.set_event_loop(loop)
        register_room_handlers(server, bridge)
        loop.create_task(_drain_broadcasts())
        loop.create_task(_start_export_queue())
        try:
            loop.run_until_complete(server.start())
        except asyncio.CancelledError:
            pass

    ws_thread = threading.Thread(target=_run_ws, daemon=True)
    ws_thread.start()

    try:
        stop_event.wait()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        try:
            manager.shutdown(timeout_sec=10.0)
        except Exception:
            _log.exception("manager shutdown failed")
        # 与 main.py.stop 同口径：冲刷 1s 去抖窗口内未落盘的 rooms.json
        try:
            from persistence import flush_pending_room_saves, release_instance_lock

            if not flush_pending_room_saves(fsync=True):
                print("[persistence] 房间配置最终落盘失败", flush=True)
                _log.error("flush_pending_room_saves returned False: rooms.json 未落盘")
            release_instance_lock()
        except Exception:
            # 房间配置丢失的最后一道防线：静默 pass 会让故障零证据
            _log.exception("flush_pending_room_saves raised: rooms.json 未落盘")
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception as exc:
            _log.debug("loop stop failed: %s", exc)


if __name__ == '__main__':
    main()
