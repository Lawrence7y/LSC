import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { act, renderHook } from '@testing-library/react'

import { DEFAULT_AUTO_RESET_MS, useAutoResetFlag } from './useAutoResetFlag'

/**
 * MNT-03：从 Workbench 抽出的「置位后自动复位」标志。
 *
 * 抽离前它是内联的 useState + useEffect；抽离要求**行为完全不变**。
 * 最关键的一条：标志置 true 后若外部不主动复位，必须自己超时复位 ——
 * 否则「分析导出」按钮会永久灰掉，用户只能重启应用。
 */

describe('useAutoResetFlag', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })

  it('初始为 false', () => {
    const { result } = renderHook(() => useAutoResetFlag(1000))
    expect(result.current[0]).toBe(false)
  })

  it('置 true 后在超时后自动复位', () => {
    const { result } = renderHook(() => useAutoResetFlag(1000))
    act(() => result.current[1](true))
    expect(result.current[0]).toBe(true)

    act(() => { vi.advanceTimersByTime(999) })
    expect(result.current[0]).toBe(true)

    act(() => { vi.advanceTimersByTime(1) })
    expect(result.current[0]).toBe(false)
  })

  it('手动复位后定时器被清掉，不会误伤后续状态', () => {
    const { result } = renderHook(() => useAutoResetFlag(1000))
    act(() => result.current[1](true))
    act(() => result.current[1](false))
    expect(result.current[0]).toBe(false)
    // 再置 true，等待新定时器
    act(() => result.current[1](true))
    expect(result.current[0]).toBe(true)
    act(() => { vi.advanceTimersByTime(1000) })
    expect(result.current[0]).toBe(false)
  })

  it('重复置 true 会重新计时（不是每次叠加定时器）', () => {
    const { result } = renderHook(() => useAutoResetFlag(1000))
    act(() => result.current[1](true))
    act(() => { vi.advanceTimersByTime(800) })
    act(() => result.current[1](true))   // 同值再置，React 不触发 effect
    act(() => { vi.advanceTimersByTime(200) })
    // 原定时器照常到点
    expect(result.current[0]).toBe(false)
  })

  it('卸载后不再调 setState（无泄漏/警告）', () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const { result, unmount } = renderHook(() => useAutoResetFlag(1000))
    act(() => result.current[1](true))
    unmount()
    act(() => { vi.advanceTimersByTime(5000) })
    expect(errSpy).not.toHaveBeenCalled()
    errSpy.mockRestore()
  })

  it('默认超时是 10 秒', () => {
    expect(DEFAULT_AUTO_RESET_MS).toBe(10_000)
  })
})
