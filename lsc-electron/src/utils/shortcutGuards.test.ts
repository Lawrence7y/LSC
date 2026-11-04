import { describe, expect, it } from 'vitest'

import {
  SHORTCUT_ACTIONS_WITHOUT_ROOM,
  canRunShortcut,
  resolveShortcutTargetRoom,
} from './shortcutGuards'

/**
 * 工作台快捷键的前置判据（MNT-03 从 `Workbench` 抽出）。
 *
 * 这里的判据被修错过一次（UI-09 / BUG-12）：多选但没点过卡片时按 `i`/`o`
 * 会报「请先选择房间」，而 Dock 上同样的按钮是可用的。
 */

const sel = (...ids: string[]) => new Set(ids)

describe('resolveShortcutTargetRoom', () => {
  it('多选时取第一个选中房间', () => {
    expect(resolveShortcutTargetRoom(sel('a', 'b'), null)).toBe('a')
  })

  it('多选时忽略 selectedRoomId（以勾选为准）', () => {
    expect(resolveShortcutTargetRoom(sel('a', 'b'), 'z')).toBe('a')
  })

  it('没勾选时退回 selectedRoomId', () => {
    expect(resolveShortcutTargetRoom(sel(), 'z')).toBe('z')
  })

  it('全空返回 null', () => {
    expect(resolveShortcutTargetRoom(sel(), null)).toBeNull()
    expect(resolveShortcutTargetRoom(sel(), undefined)).toBeNull()
  })
})

describe('canRunShortcut', () => {
  it('有多选房间时普通动作可执行', () => {
    expect(canRunShortcut('mark:in', sel('a', 'b'), null)).toBe(true)
  })

  it('只有 selectedRoomId 时普通动作也可执行', () => {
    expect(canRunShortcut('mark:in', sel(), 'z')).toBe(true)
  })

  it('完全没选中时普通动作被拦', () => {
    expect(canRunShortcut('mark:in', sel(), null)).toBe(false)
    expect(canRunShortcut('play:toggle', sel(), null)).toBe(false)
  })

  it('不需要房间的动作一律放行', () => {
    for (const action of SHORTCUT_ACTIONS_WITHOUT_ROOM) {
      expect(canRunShortcut(action, sel(), null), action).toBe(true)
    }
  })

  it('放行列表与快捷键表同源（含批量录制/停止、全选、导出）', () => {
    expect([...SHORTCUT_ACTIONS_WITHOUT_ROOM].sort()).toEqual(
      ['batch:record', 'batch:stop', 'export:clip', 'select:all'],
    )
  })

  it('未知动作按"需要房间"处理（默认从严）', () => {
    expect(canRunShortcut('some:new-action', sel(), null)).toBe(false)
  })
})
