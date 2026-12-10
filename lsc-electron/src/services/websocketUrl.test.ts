import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  BACKEND_URL_POLL_INTERVAL_MS,
  BACKEND_URL_WAIT_TIMEOUT_MS,
  DEFAULT_WS_URL,
  _resetWebSocketUrlWarnState,
  resolveWebSocketUrl,
  resolveWebSocketUrlDetailed,
  waitForBackendWsUrl,
} from './websocketUrl'

/**
 * ENG-08：启动阶段的 WS 连接噪声。
 *
 * 修复前：``getBackendWsUrl()`` 返回 null 就**立刻**回退默认地址并发起连接，
 * 于是后端还没监听时每次重连都产生一条 "fallback to default" + 一条连接失败。
 * 修复后：先在预算内等 IPC 交出真实地址，超时才回退（兜底保留）。
 */

const FAST = { waitTimeoutMs: 120, pollIntervalMs: 5 }

beforeEach(() => {
  _resetWebSocketUrlWarnState()
  vi.restoreAllMocks()
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('waitForBackendWsUrl：有界等待主进程交出后端地址', () => {
  it('拿到地址立即返回，不把预算耗尽', async () => {
    const getBackendWsUrl = vi.fn().mockResolvedValue('ws://127.0.0.1:19877')

    const result = await waitForBackendWsUrl({ getBackendWsUrl }, FAST)

    expect(result.url).toBe('ws://127.0.0.1:19877')
    expect(getBackendWsUrl).toHaveBeenCalledTimes(1)
    expect(result.waitedMs).toBeLessThan(FAST.waitTimeoutMs)
  })

  it('先返回 null、稍后才就绪 ⇒ 轮询等到真实地址（不再一上来就回退）', async () => {
    const getBackendWsUrl = vi
      .fn()
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce(null)
      .mockResolvedValue('ws://127.0.0.1:19878')

    const result = await waitForBackendWsUrl({ getBackendWsUrl }, FAST)

    expect(result.url).toBe('ws://127.0.0.1:19878')
    expect(getBackendWsUrl.mock.calls.length).toBeGreaterThanOrEqual(3)
  })

  it('预算内始终 null ⇒ 返回 null（调用方据此回退默认地址）', async () => {
    const getBackendWsUrl = vi.fn().mockResolvedValue(null)

    const result = await waitForBackendWsUrl({ getBackendWsUrl }, FAST)

    expect(result.url).toBeNull()
    expect(getBackendWsUrl.mock.calls.length).toBeGreaterThan(1)
  })

  it('空白字符串不算拿到地址', async () => {
    const getBackendWsUrl = vi.fn().mockResolvedValue('   ')

    expect((await waitForBackendWsUrl({ getBackendWsUrl }, FAST)).url).toBeNull()
  })

  it('IPC 偶发抛错不中断等待，后续成功仍能拿到地址', async () => {
    const getBackendWsUrl = vi
      .fn()
      .mockRejectedValueOnce(new Error('ipc hiccup'))
      .mockResolvedValue('ws://127.0.0.1:19879')

    expect((await waitForBackendWsUrl({ getBackendWsUrl }, FAST)).url)
      .toBe('ws://127.0.0.1:19879')
  })

  it('没有 IPC 通道时立即返回 null，不空等', async () => {
    const startedAt = Date.now()
    const result = await waitForBackendWsUrl(undefined, { waitTimeoutMs: 5_000 })

    expect(result.url).toBeNull()
    expect(Date.now() - startedAt).toBeLessThan(1_000)
  })

  it('默认预算与轮询间隔是可解释的常量', () => {
    expect(BACKEND_URL_WAIT_TIMEOUT_MS).toBe(10_000)
    expect(BACKEND_URL_POLL_INTERVAL_MS).toBe(200)
  })
})

describe('resolveWebSocketUrlDetailed：地址来源可区分', () => {
  it('VITE_WS_URL 显式指定优先，且不等待 IPC', async () => {
    const getBackendWsUrl = vi.fn()

    const resolved = await resolveWebSocketUrlDetailed(
      { VITE_WS_URL: 'ws://env-host:1234' },
      { getBackendWsUrl },
      FAST,
    )

    expect(resolved).toEqual({ url: 'ws://env-host:1234', source: 'env', waitedMs: 0 })
    expect(getBackendWsUrl).not.toHaveBeenCalled()
  })

  it('等到 IPC 地址 ⇒ source=ipc（不是回退）', async () => {
    const getBackendWsUrl = vi.fn().mockResolvedValue('ws://127.0.0.1:19880')

    const resolved = await resolveWebSocketUrlDetailed({}, { getBackendWsUrl }, FAST)

    expect(resolved.url).toBe('ws://127.0.0.1:19880')
    expect(resolved.source).toBe('ipc')
  })

  it('超时后才回退默认地址，且兜底地址保留', async () => {
    const getBackendWsUrl = vi.fn().mockResolvedValue(null)

    const resolved = await resolveWebSocketUrlDetailed({}, { getBackendWsUrl }, FAST)

    expect(resolved.url).toBe(DEFAULT_WS_URL)
    expect(resolved.source).toBe('default')
    expect(resolved.waitedMs).toBeGreaterThan(0)
  })

  it('完全无 Electron API ⇒ 直接默认地址（非 Electron 环境兜底）', async () => {
    const resolved = await resolveWebSocketUrlDetailed({}, undefined, FAST)

    expect(resolved).toEqual({ url: DEFAULT_WS_URL, source: 'default', waitedMs: 0 })
  })
})

describe('ENG-08 日志降噪：fallback 只 WARN 一次', () => {
  it('反复回退时 WARN 只出现一次，其余降为 debug', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const debug = vi.spyOn(console, 'debug').mockImplementation(() => {})
    const getBackendWsUrl = vi.fn().mockResolvedValue(null)

    for (let i = 0; i < 5; i += 1) {
      await resolveWebSocketUrlDetailed({}, { getBackendWsUrl }, FAST)
    }

    const fallbackWarns = warn.mock.calls.filter((args) =>
      String(args[0]).includes('fallback to default'),
    )
    expect(fallbackWarns).toHaveLength(1)
    // 其余 4 次降级为 debug，仍然可诊断（不是静默）
    expect(debug.mock.calls.length).toBeGreaterThanOrEqual(4)
  })
})

describe('兼容旧签名', () => {
  it('resolveWebSocketUrl 仍只返回字符串', async () => {
    const getBackendWsUrl = vi.fn().mockResolvedValue('ws://127.0.0.1:19999')

    expect(await resolveWebSocketUrl({}, { getBackendWsUrl }, FAST))
      .toBe('ws://127.0.0.1:19999')
  })
})
