import { describe, expect, it } from 'vitest'

import {
  CARD_CHROME_HEIGHT_PX,
  CARD_GAP_PX,
  MIN_CARD_WIDTH_PX,
  computeCompactColumns,
} from './roomGrid'

/**
 * 紧凑模式列数（设置页「工作台默认视图：紧凑无滚动模式」）。
 *
 * 背景：这个设置项此前**完全没有被消费** —— 空开关。浏览器实测 1280×768 下
 * 6 路卡片 `scrollHeight 582 > clientHeight 501`，与描述里的「6 路 100% 满屏
 * 无纵向滚动条」不符。
 */

const base = { roomCount: 6, preferredColumns: 3 }

describe('computeCompactColumns', () => {
  it('足够高时返回能一屏放下的最大列数', () => {
    // 1280 宽 / 900 高：6 列一行放得下
    const cols = computeCompactColumns({ ...base, availableWidth: 1232, availableHeight: 820 })
    expect(cols).toBeGreaterThanOrEqual(3)
    // 验证按该列数真的放得下
    const rows = Math.ceil(6 / cols)
    const cw = (1232 - CARD_GAP_PX * (cols - 1)) / cols
    const ch = (cw * 9) / 16 + CARD_CHROME_HEIGHT_PX
    expect(rows * ch + CARD_GAP_PX * (rows - 1)).toBeLessThanOrEqual(820)
  })

  it('高度不足时不把卡片压到最小宽度以下（宁可滚动）', () => {
    // 1280×768 实测的场景：可用高度只有 ~431
    const cols = computeCompactColumns({ ...base, availableWidth: 1232, availableHeight: 431 })
    const cw = (1232 - CARD_GAP_PX * (cols - 1)) / cols
    expect(cw).toBeGreaterThanOrEqual(MIN_CARD_WIDTH_PX - 1)
  })

  it('宽度不够时不会硬塞更多列', () => {
    // 只有 700px 宽：最多 3 列（700 / 200 ≈ 3.5）
    const cols = computeCompactColumns({ ...base, availableWidth: 700, availableHeight: 2000 })
    expect(cols).toBeLessThanOrEqual(3)
  })

  it('单房 / 双房保持原有列数', () => {
    expect(computeCompactColumns({ roomCount: 1, availableWidth: 1232, availableHeight: 800, preferredColumns: 1 })).toBe(1)
    expect(computeCompactColumns({ roomCount: 2, availableWidth: 1232, availableHeight: 800, preferredColumns: 2 })).toBe(2)
  })

  it('尺寸未知时退回 preferredColumns（不猜）', () => {
    expect(computeCompactColumns({ ...base, availableWidth: 0, availableHeight: 0 })).toBe(3)
  })

  it('永远不少于 preferredColumns', () => {
    // 极矮时也不能少于断点给的列数 —— 否则卡片反而变大、更放不下
    const cols = computeCompactColumns({ ...base, availableWidth: 1232, availableHeight: 100 })
    expect(cols).toBeGreaterThanOrEqual(base.preferredColumns)
  })
})
