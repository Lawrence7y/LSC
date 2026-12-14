import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { createElement, type ReactNode } from 'react'
import { renderHook, act } from '@testing-library/react'
import { App as AntdApp } from 'antd'
import { useAddRoom } from './useAddRoom'

/**
 * `useAddRoom` 的「验证超时逃生锁」回归测试。
 *
 * 事故形态：点「添加」后 `loading=true` 只在收到 `validate_room_urls_response`
 * 时才被清掉。后端卡死 / WS 假死时那条响应永远不会来 ⇒ 输入栏和按钮永久锁死，
 * 用户只能重启应用。修复后必须有 15s 超时兜底，并且响应正常到达时要撤销定时器
 * （否则成功之后还会突然弹一个「验证超时」）。
 */

// 用 createElement 而不是 JSX：本文件是 .ts（不能用 JSX 语法），
// 但 App.useApp() 必须在 AntdApp 上下文里才能拿到 message 实例。
const wrapper = ({ children }: { children: ReactNode }) =>
  createElement(AntdApp, null, children)

function makeHarness() {
  const handlers = new Map<string, (data: any) => void>()
  const on = vi.fn((type: string, handler: (data: any) => void) => {
    handlers.set(type, handler)
    return () => { handlers.delete(type) }
  })
  const send = vi.fn((_type: string, _data?: any) => true)
  const emit = (type: string, data: any) => {
    const handler = handlers.get(type)
    if (!handler) throw new Error(`没有注册 ${type} 的处理器`)
    handler(data)
  }
  return { on, send, emit }
}

function renderAddRoom() {
  const harness = makeHarness()
  const pendingRoomSavesRef = { current: 0 }
  const hook = renderHook(
    () => useAddRoom({ on: harness.on, send: harness.send, pendingRoomSavesRef }),
    { wrapper },
  )
  return { ...harness, ...hook, pendingRoomSavesRef }
}

const ROOM_URL = 'https://live.douyin.com/123456'

describe('useAddRoom 校验超时', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('后端始终不响应时，15s 后自动解锁并给出超时提示', async () => {
    const { result, send } = renderAddRoom()

    act(() => result.current.setUrl(ROOM_URL))
    await act(async () => { await result.current.handleAddRoom() })

    expect(send).toHaveBeenCalledWith('validate_room_urls', expect.objectContaining({
      urls: [ROOM_URL],
    }))
    expect(result.current.loading).toBe(true)

    // 14.9s：仍在等（还没到点，不能提前打断真实慢请求）
    act(() => { vi.advanceTimersByTime(14_900) })
    expect(result.current.loading).toBe(true)

    // 15s：必须自己解锁
    act(() => { vi.advanceTimersByTime(100) })
    expect(result.current.loading).toBe(false)
    expect(result.current.roomUrlValidation.status).toBe('error')
    expect(result.current.roomUrlValidation.message).toContain('验证超时')
  })

  it('超时后可以再次发起校验（输入栏没有永久锁死）', async () => {
    const { result, send } = renderAddRoom()

    act(() => result.current.setUrl(ROOM_URL))
    await act(async () => { await result.current.handleAddRoom() })
    act(() => { vi.advanceTimersByTime(15_000) })
    expect(result.current.loading).toBe(false)

    send.mockClear()
    await act(async () => { await result.current.handleAddRoom() })
    expect(send).toHaveBeenCalledTimes(1)
    expect(result.current.loading).toBe(true)
  })

  it('响应正常到达时不触发超时（定时器已撤销）', async () => {
    const { result, emit, send } = renderAddRoom()

    act(() => result.current.setUrl(ROOM_URL))
    await act(async () => { await result.current.handleAddRoom() })

    const requestId = (send.mock.calls[0][1] as { request_id: string }).request_id
    act(() => {
      emit('validate_room_urls_response', {
        valid: true,
        request_id: requestId,
        results: [{ valid: true, url: ROOM_URL, normalized_url: ROOM_URL }],
      })
    })

    expect(result.current.roomUrlValidation.status).toBe('success')

    // 成功之后再推进时间：不能冒出「验证超时」，也不能把状态改回 error
    act(() => { vi.advanceTimersByTime(20_000) })
    expect(result.current.roomUrlValidation.status).toBe('success')
  })

  it('卸载时清理定时器，不再调用 setState', async () => {
    const { result, unmount } = renderAddRoom()

    act(() => result.current.setUrl(ROOM_URL))
    await act(async () => { await result.current.handleAddRoom() })
    unmount()

    // 定时器已被清掉：推进时间不会触发「卸载后 setState」告警/异常
    expect(() => { vi.advanceTimersByTime(30_000) }).not.toThrow()
  })
})
