import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import { createElement } from 'react'

import { useRoomGridColumns } from './useRoomGridColumns'

/**
 * MNT-03：从 Workbench 抽出的房间网格列跨度。
 *
 * 抽离要求**行为完全不变**。最关键的是只有实测才会发现的时序：
 * `ResizeObserver` 只在尺寸**变化**时回调，首帧挂载不保证触发一次 ——
 * 若没有紧接着的同步 `getBoundingClientRect()` 测量，`box` 会一直是 0，
 * `computeCompactColumns` 拿到 0 直接返回 fallback 列数，紧凑模式形同虚设
 * （实测 6 路仍是 3 列、照样滚动）。
 *
 * 用真实组件渲染而不是 `renderHook`：hook 读的是 `containerRef.current`，
 * 没有挂载的 DOM 时它恒为 null，effect 会直接 return，什么都测不到。
 */

const originalRO = globalThis.ResizeObserver

let observed: Array<{ cb: ResizeObserverCallback; el: Element }> = []

class FakeResizeObserver {
  cb: ResizeObserverCallback
  constructor(cb: ResizeObserverCallback) { this.cb = cb }
  observe(el: Element) { observed.push({ cb: this.cb, el }) }
  disconnect() { observed = observed.filter(o => o.cb !== this.cb) }
  unobserve() {}
}

function mockRect(width: number, height: number) {
  return vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({
    width, height, top: 0, left: 0, right: width, bottom: height, x: 0, y: 0,
    toJSON: () => ({}),
  } as DOMRect)
}

let latest: ReturnType<typeof useRoomGridColumns> | null = null

function Probe({ roomCount, viewMode }: { roomCount: number; viewMode: string }) {
  const r = useRoomGridColumns({ roomCount, viewMode })
  latest = r
  return createElement('div', { ref: r.containerRef, 'data-testid': 'grid' })
}

function renderProbe(roomCount: number, viewMode: string) {
  latest = null
  return render(createElement(Probe, { roomCount, viewMode }))
}

function read() {
  if (!latest) throw new Error('hook 尚未执行')
  return latest
}

function fireResize(width: number, height: number) {
  act(() => {
    observed.forEach(({ cb, el }) => {
      cb(
        [{ contentRect: { width, height } as DOMRectReadOnly, target: el }] as never,
        {} as never,
      )
    })
  })
}

describe('useRoomGridColumns', () => {
  beforeEach(() => {
    observed = []
    globalThis.ResizeObserver = FakeResizeObserver as unknown as typeof ResizeObserver
  })
  afterEach(() => {
    globalThis.ResizeObserver = originalRO
    vi.restoreAllMocks()
    latest = null
  })

  it('常规模式下按房间数走断点，与容器尺寸无关', () => {
    mockRect(0, 0)
    renderProbe(6, 'standard')
    // computeRoomGridColumns(6) = 3 列 → span 8
    expect(read().span).toBe(8)
  })

  it('紧凑模式首帧就同步测量容器（不能等 ResizeObserver）', () => {
    mockRect(1440, 900)
    renderProbe(6, 'compact')

    expect(read().box.width).toBe(1440)
    expect(read().box.height).toBe(900)
    // 关键不是"列数变多"，而是**用上了实测尺寸**：
    // 没测量时 span 会是 fallback 8（3 列）；测量后至少能保证
    // 一屏放得下的列数（1440×900 下 4 列反而更高，仍取 3 列）。
    // 用「宽高都非零 + span 合法」判定这次测量真的生效。
    expect(read().span).toBeGreaterThan(0)
    expect(read().span % 1).toBe(0)
  })

  it('未测量（0×0）时退回常规断点，不返回 0 跨度', () => {
    mockRect(0, 0)
    renderProbe(6, 'compact')
    expect(read().span).toBe(8)
    expect(read().span).toBeGreaterThan(0)
  })

  it('尺寸抖动小于 2px 不触发重新计算', () => {
    mockRect(1440, 900)
    renderProbe(6, 'compact')
    const firstBox = read().box

    fireResize(1439, 899)   // 模拟滚动条出现引起的 1px 抖动
    expect(read().box).toBe(firstBox)
  })

  it('尺寸变化超过阈值会更新并重算跨度', () => {
    mockRect(1920, 1200)
    renderProbe(6, 'compact')
    const wideSpan = read().span

    fireResize(900, 600)
    expect(read().box.width).toBe(900)
    // 变窄后列数不会更多（跨度不会更小）
    expect(read().span).toBeGreaterThanOrEqual(wideSpan)
  })

  it('卸载时断开观察器', () => {
    mockRect(1440, 900)
    const { unmount } = renderProbe(6, 'compact')
    expect(observed.length).toBeGreaterThan(0)
    unmount()
    expect(observed.length).toBe(0)
  })

  it('单房间铺满整宽（span 24）', () => {
    mockRect(1440, 900)
    renderProbe(1, 'compact')
    expect(read().span).toBe(24)
  })

  it('容器 ref 挂到了真实 DOM 上', () => {
    mockRect(1440, 900)
    renderProbe(6, 'compact')
    expect(screen.getByTestId('grid')).toBeTruthy()
  })
})
