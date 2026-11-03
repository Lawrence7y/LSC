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
