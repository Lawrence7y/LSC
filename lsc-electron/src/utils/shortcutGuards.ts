/**
 * 工作台快捷键的前置判据（MNT-03 从 `Workbench` 抽出）。
 *
 * ## 为什么值得单独抽
 *
 * 这里有一条被反复修错过的判据（UI-09 / BUG-12）：
 *
 * - 旧实现只在 `selectedRoomIds.size === 1` 时取房间，于是**多选但没点过
 *   任何卡片**（`selectedRoomId` 为空）时按 `i`/`o` 会报「请先选择房间」，
 *   而 Dock 上同样的按钮是可用的 —— 同一件事两套行为；
 * - 现在与 Dock 一致：**只要有任何选中房间**就算有目标。
 *
 * 另一类是「不需要房间」的动作：批量录制/停止、全选、导出选中。它们即使
 * 一个房间都没选也必须放行（否则用户按 Ctrl+Shift+A 想全选时反被拦）。
 *
 * 这段判据此前只能靠"多选后按 i 试试"验证，抽出来才测得动。
 */

/** 这些动作在没有房间选中时仍然可用。 */
export const SHORTCUT_ACTIONS_WITHOUT_ROOM: readonly string[] = [
  'batch:record',
  'batch:stop',
  'select:all',
  'export:clip',
]

/** 取本次快捷键的作用目标房间（`selectedRoomId` 作为多选的兜底）。 */
export function resolveShortcutTargetRoom(
  selectedRoomIds: ReadonlySet<string>,
  selectedRoomId: string | null | undefined,
): string | null {
  if (selectedRoomIds.size > 0) {
    const first = [...selectedRoomIds][0]
    return first ?? null
  }
  return selectedRoomId ?? null
}

/**
 * 该动作是否允许执行（不需要房间的动作一律放行）。
 *
 * 返回 `false` 时调用方应提示「请先选择房间」。
 */
export function canRunShortcut(
  actionId: string,
  selectedRoomIds: ReadonlySet<string>,
  selectedRoomId: string | null | undefined,
): boolean {
  if (SHORTCUT_ACTIONS_WITHOUT_ROOM.includes(actionId)) return true
  return resolveShortcutTargetRoom(selectedRoomIds, selectedRoomId) !== null
}
