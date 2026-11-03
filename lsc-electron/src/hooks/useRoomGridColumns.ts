import { useEffect, useMemo, useRef, useState } from 'react'

import { computeCompactColumns, roomGridSpan } from '@/utils/roomGrid'

/**
 * 工作台房间网格的列跨度（UI-14 常规断点 + 紧凑模式反推）。
 *
 * 从 `Workbench/index.tsx` 抽出（MNT-03）。抽的理由不是"行数好看"，而是
 * 这里有一个**只有实测才会发现**的时序细节：
 *
 * `ResizeObserver` 只在尺寸**变化**时回调，首帧挂载不保证触发一次。
 * 而 `gridBox` 初值是 0 ⇒ `computeCompactColumns` 拿到 0 会直接返回
 * fallback 列数，紧凑模式形同虚设（实测 6 路仍是 3 列、照样滚动）。
 * 所以必须在 `observe()` 之后补一次**同步** `getBoundingClientRect()` 测量。
 *
 * 这段判据原来只能靠"打开浏览器看 6 路排几列"验证，抽出来之后
 * `useRoomGridColumns.test.ts` 可以锁住：首帧同步测量、微小抖动不重渲染。
 */

/** 容器 padding：横向 24×2、纵向 16×2（与 Workbench.css 的 .room-grid 一致）。 */
const GRID_PADDING_X = 48
const GRID_PADDING_Y = 32
/** 尺寸变化小于这个值视为抖动（滚动条出现/消失会引起 1px 抖动）。 */
const SIZE_EPSILON_PX = 2

export interface GridBox {
  width: number
  height: number
}

export interface UseRoomGridColumnsOptions {
  roomCount: number
  /** `'compact'` 时按可用高度反推列数；其它值走常规断点。 */
  viewMode?: string
}

export interface UseRoomGridColumnsResult {
  /** 挂在网格容器上（`<div ref={gridContainerRef}>`）。 */
  containerRef: React.RefObject<HTMLDivElement>
  /** antd 栅格跨度（24 / 列数）。 */
  span: number
  /** 实测容器尺寸（0 表示尚未测量）。导出仅为可观测性。 */
  box: GridBox
}

export function useRoomGridColumns({
  roomCount,
  viewMode,
}: UseRoomGridColumnsOptions): UseRoomGridColumnsResult {
  const containerRef = useRef<HTMLDivElement>(null)
  const [box, setBox] = useState<GridBox>({ width: 0, height: 0 })

  useEffect(() => {
    const el = containerRef.current
    if (!el) return

    // 首帧同步测量：ResizeObserver 不保证挂载时触发一次，
    // 缺了这一步紧凑模式会一直用 fallback 列数。
    const rect = el.getBoundingClientRect()
    if (rect.width > 0 && rect.height > 0) {
      setBox({ width: rect.width, height: rect.height })
    }

    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const r = entries[0]?.contentRect
      if (!r) return
      setBox(prev => (
        Math.abs(prev.width - r.width) < SIZE_EPSILON_PX
        && Math.abs(prev.height - r.height) < SIZE_EPSILON_PX
          ? prev
          : { width: r.width, height: r.height }
      ))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  const span = useMemo(() => {
    const base = roomGridSpan(roomCount)
    if ((viewMode ?? 'compact') !== 'compact') return base
    const cols = computeCompactColumns({
      roomCount,
      availableWidth: Math.max(0, box.width - GRID_PADDING_X),
      availableHeight: Math.max(0, box.height - GRID_PADDING_Y),
      preferredColumns: Math.floor(24 / base),
    })
    return Math.floor(24 / cols)
  }, [roomCount, viewMode, box.width, box.height])

  return { containerRef, span, box }
}
