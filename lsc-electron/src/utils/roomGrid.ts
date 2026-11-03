/**
 * 工作台房间网格的列数计算（UI-14）。
 *
 * 旧实现是固定的 antd 栅格断点（`xs=24 sm=12 lg=12 xl=8`），与房间数无关：
 * 2 个房间时只占左侧两张小卡片、右侧大片空白；10 个房间时每张又挤成
 * 1/3 宽度。这里改成按房间数选列数 —— **只调整列数，不改卡片结构**。
 *
 * 取值理由：
 * - 1 路：铺满整宽（单路监看最需要画面大）；
 * - 2 路：左右各半；
 * - 3–4 路：两列两行（3 路时最后一张占半宽，不拉伸）；
 * - 5–6 路：三列两行；
 * - 7–9 路：三列三行；
 * - 10–12 路：四列三行（`MAX_ROOMS = 12`）。
 *
 * 上限 4 列：再多每张卡片的控制条会挤到无法操作，与"6 路 1080p 同屏"的
 * 产品目标也不冲突。
 */
export function computeRoomGridColumns(roomCount: number): number {
  if (!Number.isFinite(roomCount) || roomCount <= 0) return 1
  if (roomCount === 1) return 1
  if (roomCount === 2) return 2
  if (roomCount <= 4) return 2
  if (roomCount <= 9) return 3
  return 4
}

/** 把列数换算成 antd 栅格跨度（24 / columns）。 */
export function roomGridSpan(roomCount: number): number {
  return Math.floor(24 / computeRoomGridColumns(roomCount))
}

/**
 * 紧凑模式：按**可用高度**反推列数，保证所有卡片一屏放下（`workbenchViewMode='compact'`）。
 *
 * 背景（2026-11-04 浏览器实测）：设置页有「工作台默认视图：紧凑无滚动模式
 * （推荐）」，描述写着「6 路画面 100% 满屏无纵向滚动条」——但**工作台从不读
 * 这个值**，是个空开关。实测 1280×768 下 6 路卡片
 * `scrollHeight 582 > clientHeight 501`，需要内部滚动才能看全。
 *
 * 算法：卡片高度 = 宽度 / 16:9 + 控制条高度。已知可用宽高与房间数，
 * 从 `preferredColumns` 起往上试，取第一个「行数 × 卡片高度 ≤ 可用高度」的列数。
 * 找不到就在 `maxColumns` 处停 —— 宁可有滚动，也不把卡片压到无法操作。
 */
export const CARD_CHROME_HEIGHT_PX = 96
export const CARD_GAP_PX = 16
export const MAX_GRID_COLUMNS = 6
/** 卡片最小宽度。低于它，卡片底部的「开始录制 / 断开 / 删除」会挤到无法点击
 *  （实测 6 列 × 1280 宽时只有 155px，按钮几乎并到一起）。 */
export const MIN_CARD_WIDTH_PX = 200

export interface CompactColumnsInput {
  roomCount: number
  /** 网格可用宽度（px，已扣 padding） */
  availableWidth: number
  /** 网格可用高度（px，已扣 padding） */
  availableHeight: number
  /** 下限：常规断点给出的列数，紧凑模式不会比它更少 */
  preferredColumns: number
  maxColumns?: number
}

export function computeCompactColumns(input: CompactColumnsInput): number {
  const { roomCount, availableWidth, availableHeight, preferredColumns } = input
  const maxColumns = input.maxColumns ?? MAX_GRID_COLUMNS
  if (!Number.isFinite(roomCount) || roomCount <= 0) return 1
  if (!(availableWidth > 0) || !(availableHeight > 0)) return preferredColumns

  const start = Math.max(1, Math.min(preferredColumns, maxColumns))
  // 先按最小宽度算出「最多能排几列」，再在这个范围内找一屏放得下的最大值。
  const widthLimit = Math.max(1, Math.floor((availableWidth + CARD_GAP_PX) / (MIN_CARD_WIDTH_PX + CARD_GAP_PX)))
  const hardMax = Math.max(start, Math.min(roomCount, maxColumns, widthLimit))
  for (let cols = start; cols <= hardMax; cols++) {
    const rows = Math.ceil(roomCount / cols)
    const cardWidth = (availableWidth - CARD_GAP_PX * (cols - 1)) / cols
    const cardHeight = (cardWidth * 9) / 16 + CARD_CHROME_HEIGHT_PX
    const totalHeight = rows * cardHeight + CARD_GAP_PX * (rows - 1)
    if (totalHeight <= availableHeight) return cols
  }
  // 一屏放不下时退回宽度上限 —— 宁可有滚动，也不让按钮挤到点不了。
  return hardMax
}
