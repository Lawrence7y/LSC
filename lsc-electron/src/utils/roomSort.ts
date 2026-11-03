/**
 * 工作台房间排序（UI-14 附近的既有功能，MNT-03 从 `Workbench` 抽出）。
 *
 * 抽出的理由：`status` 档的判断写成了
 * `(a.is_recording ? -1 : 1) - (b.is_recording ? -1 : 1)` ——
 * 靠"布尔映射成 ±1 再相减"来表达优先级。这种写法**看不出**到底谁排前面，
 * 而且 `||` 串联两级的语义也容易被后续修改破坏（改成 `&&` 或调换顺序都不报错，
 * 只是排序悄悄变错）。抽成有名字的比较函数 + 用例才守得住。
 */

/** 房间排序可用的字段。只取排序需要的字段，避免 util 依赖整个房间类型。 */
export interface SortableRoom {
  room_id: string
  is_recording?: boolean
  is_connected?: boolean
  platform_name?: string | null
  streamer_name?: string | null
}

export type RoomSortBy = 'default' | 'status' | 'platform' | 'name' | string

/**
 * 状态优先级：录制中 > 已连接 > 其它。
 *
 * 数值越小越靠前。抽成具名函数而不是内联三元，是为了让
 * "录制中排最前、其次是已连接但在待机的"这件事**读得出来**。
 */
export function roomStatusRank(room: SortableRoom): number {
  if (room.is_recording) return 0
  if (room.is_connected) return 1
  return 2
}

/** 单个房间对之间的比较（稳定排序由调用方保证：这里只返回符号）。 */
export function compareRooms(
  a: SortableRoom,
  b: SortableRoom,
  sortBy: RoomSortBy,
): number {
  switch (sortBy) {
    case 'status':
      return roomStatusRank(a) - roomStatusRank(b)
    case 'platform':
      return (a.platform_name || '').localeCompare(b.platform_name || '')
    case 'name':
      return (a.streamer_name || '').localeCompare(b.streamer_name || '')
    default:
      // `default` 与未知值都保持原顺序（由调用方传入原数组顺序）
      return 0
  }
}

/**
 * 返回排序后的**新数组**（不改入参）。
 *
 * 一定要返回新引用：`sortedRooms` 直接作为 `useMemo` 的返回值参与渲染，
 * 原地 `sort()` 会改到 store 里的 `rooms` 数组，导致其它按原序消费的地方
 * （时间线、导出队列）房间顺序被意外改变。
 */
export function sortRooms<T extends SortableRoom>(
  rooms: readonly T[],
  sortBy: RoomSortBy,
): T[] {
  return [...rooms].sort((a, b) => compareRooms(a, b, sortBy))
}
