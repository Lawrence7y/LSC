export const DEFAULT_WS_URL = 'ws://127.0.0.1:9876'

/**
 * ENG-08：启动阶段等主进程通过 IPC 交出后端地址的上限。
 *
 * 后端启动后要先把监听端口打印到 stdout，主进程从 stdout 里正则提取
 * （``electron/main.ts:consumeBackendOutput``），再经 ``get-backend-ws-url```
 * IPC 交给渲染层。这个窗口在冷启动/依赖检查时可达数秒；旧实现在
 * ``getBackendWsUrl()`` 一返回 null 就立刻回退默认地址并发起连接，于是
 * ``backend.log``/``debug.log`` 里出现成片的 "fallback to default" 与连接失败。
 *
 * 这里改为**有界轮询**：拿到地址就连，超时才回退默认地址（兜底保留）。
 */
export const BACKEND_URL_WAIT_TIMEOUT_MS = 10_000
/** 轮询间隔：足够小以保证拿到地址后立刻连上，又不会把 IPC 打满。 */
export const BACKEND_URL_POLL_INTERVAL_MS = 200

export interface WebSocketEnv {
  VITE_WS_URL?: string
}

export interface BackendElectronApi {
  getBackendWsUrl?: () => Promise<string | null>
  getBackendWsToken?: () => Promise<string | null>
}

export interface ResolveWebSocketUrlOptions {
  /** 等待后端地址的上限（毫秒）。默认 {@link BACKEND_URL_WAIT_TIMEOUT_MS}。 */
  waitTimeoutMs?: number
  /** 轮询间隔（毫秒）。默认 {@link BACKEND_URL_POLL_INTERVAL_MS}。 */
  pollIntervalMs?: number
}

export interface ResolvedWebSocketUrl {
  url: string
  /**
   * 地址来源：
   * - ``env``：VITE_WS_URL 显式指定；
   * - ``ipc``：等到了主进程交出的真实后端地址；
   * - ``default``：等待超时/无 IPC 通道，回退默认地址（兜底）。
   */
  source: 'env' | 'ipc' | 'default'
  /** 为拿到地址实际等待的毫秒数（env 分支恒为 0）。 */
  waitedMs: number
}

/** ``fallback to default`` 只在首次出现时 WARN，避免每次重连都刷一行。 */
let _fallbackWarned = false

/** 仅供测试：复位"已告警过"的一次性标记。 */
export function _resetWebSocketUrlWarnState(): void {
  _fallbackWarned = false
}

function _sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function _now(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now()
}

/**
 * 有界轮询主进程，直到它交出后端 WS 地址或超时。
 *
 * 返回 ``null`` 表示"在预算内没等到"——调用方据此回退默认地址。
 * 任何 IPC 异常都按"这一轮没拿到"处理（不能因为一次 IPC 抖动就放弃整个等待，
 * 也不能把异常抛给连接路径）。
 */
export async function waitForBackendWsUrl(
  electronAPI?: BackendElectronApi,
  options: ResolveWebSocketUrlOptions = {},
): Promise<{ url: string | null; waitedMs: number }> {
  const timeoutMs = Math.max(0, options.waitTimeoutMs ?? BACKEND_URL_WAIT_TIMEOUT_MS)
  const pollIntervalMs = Math.max(1, options.pollIntervalMs ?? BACKEND_URL_POLL_INTERVAL_MS)
  const getter = electronAPI?.getBackendWsUrl
  if (!getter) return { url: null, waitedMs: 0 }

  const startedAt = _now()
  const deadline = startedAt + timeoutMs
  for (;;) {
    try {
      const candidate = await getter()
      const trimmed = typeof candidate === 'string' ? candidate.trim() : ''
      if (trimmed) {
        return { url: trimmed, waitedMs: Math.max(0, _now() - startedAt) }
      }
    } catch {
      // IPC 偶发失败：继续等，不把异常抛给连接路径
    }
    const remaining = deadline - _now()
    if (remaining <= 0) {
      return { url: null, waitedMs: Math.max(0, _now() - startedAt) }
    }
    await _sleep(Math.min(pollIntervalMs, remaining))
  }
}

/**
 * 解析要连接的 WebSocket 地址，并说明来源与等待代价。
 *
 * 顺序：``VITE_WS_URL``（显式覆盖）→ 等 IPC 交出后端地址 → 超时回退默认地址。
 * 默认地址这条兜底**必须保留**：非 Electron 环境（纯 Vite/浏览器）没有
 * ``getBackendWsUrl``，以及主进程始终没吐出地址时，都得有东西可连。
 */
export async function resolveWebSocketUrlDetailed(
  env: WebSocketEnv = {},
  electronAPI?: BackendElectronApi,
  options: ResolveWebSocketUrlOptions = {},
): Promise<ResolvedWebSocketUrl> {
  const envUrl = env.VITE_WS_URL?.trim()
  if (envUrl) {
    return { url: envUrl, source: 'env', waitedMs: 0 }
  }

  const waited = await waitForBackendWsUrl(electronAPI, options)
  if (waited.url) {
    return { url: waited.url, source: 'ipc', waitedMs: waited.waitedMs }
  }

  if (electronAPI?.getBackendWsUrl) {
    // 只在**首次**回退时 WARN：每次重连都刷一行会把真正的故障线索淹掉
    // （ENG-08 的现场日志就是这么被"fallback to default"占满的）。
    if (!_fallbackWarned) {
      _fallbackWarned = true
      if (typeof console !== 'undefined' && console.warn) {
        console.warn(
          `[resolveWebSocketUrl] Backend WS URL not ready via IPC after `
          + `${Math.round(waited.waitedMs)}ms, fallback to default: ${DEFAULT_WS_URL}`,
        )
      }
    } else if (typeof console !== 'undefined' && console.debug) {
      console.debug('[resolveWebSocketUrl] still waiting for backend WS URL, fallback to default')
    }
  }

  return { url: DEFAULT_WS_URL, source: 'default', waitedMs: waited.waitedMs }
}

/**
 * 兼容旧签名：只要地址字符串。
 *
 * @deprecated 新代码请用 {@link resolveWebSocketUrlDetailed}，它会同时给出
 * 地址来源，便于把"等到了"与"回退了"分开记日志。
 */
export async function resolveWebSocketUrl(
  env: WebSocketEnv = {},
  electronAPI?: BackendElectronApi,
  options: ResolveWebSocketUrlOptions = {},
): Promise<string> {
  const resolved = await resolveWebSocketUrlDetailed(env, electronAPI, options)
  return resolved.url
}
