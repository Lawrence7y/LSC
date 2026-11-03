import { describe, expect, it } from 'vitest'

import { compareRooms, roomStatusRank, sortRooms, type SortableRoom } from './roomSort'

/**
 * 房间排序（MNT-03 从 `Workbench` 抽出的既有逻辑）。
 *
 * 抽出的动机是原写法读不出语义：
 * `(a.is_recording ? -1 : 1) - (b.is_recording ? -1 : 1)`。
 * 用例要锁住的正是这套优先级，而不是实现形式。
 */

const room = (over: Partial<SortableRoom> & { room_id: string }): SortableRoom => ({
  is_recording: false,
  is_connected: false,
  platform_name: 'bilibili',
  streamer_name: '主播',
  ...over,
})

describe('roomStatusRank', () => {
  it('录制中排最前，其次已连接，最后其它', () => {
    expect(roomStatusRank(room({ room_id: 'a', is_recording: true }))).toBe(0)
    expect(roomStatusRank(room({ room_id: 'b', is_connected: true }))).toBe(1)
    expect(roomStatusRank(room({ room_id: 'c' }))).toBe(2)
  })

  it('录制中且已连接仍是最高优先（不叠加）', () => {
    expect(roomStatusRank(room({ room_id: 'a', is_recording: true, is_connected: true }))).toBe(0)
  })
})

describe('compareRooms / status 档', () => {
  it('录制中 → 已连接 → 离线', () => {
    const list = [
      room({ room_id: 'offline' }),
      room({ room_id: 'online', is_connected: true }),
      room({ room_id: 'rec', is_recording: true }),
    ]
    expect(sortRooms(list, 'status').map(r => r.room_id)).toEqual(['rec', 'online', 'offline'])
  })

  it('同级之间保持原顺序（stable）', () => {
    const list = [
      room({ room_id: 'r1', is_recording: true }),
      room({ room_id: 'r2', is_recording: true }),
      room({ room_id: 'r3', is_recording: true }),
    ]
    expect(sortRooms(list, 'status').map(r => r.room_id)).toEqual(['r1', 'r2', 'r3'])
  })

  it('比较函数对同优先级返回 0', () => {
    const a = room({ room_id: 'a', is_connected: true })
    const b = room({ room_id: 'b', is_connected: true })
    expect(compareRooms(a, b, 'status')).toBe(0)
  })
})

describe('platform / name 档', () => {
  it('按平台名字典序', () => {
    const list = [
      room({ room_id: 'x', platform_name: '抖音' }),
      room({ room_id: 'y', platform_name: 'bilibili' }),
      room({ room_id: 'z', platform_name: '虎牙' }),
    ]
    const sorted = sortRooms(list, 'platform').map(r => r.room_id)
    // localeCompare 的具体顺序取决于 ICU 版本，只断言「稳定 + 不丢项」
    expect(sorted).toHaveLength(3)
    expect(new Set(sorted)).toEqual(new Set(['x', 'y', 'z']))
    expect(sortRooms(list, 'platform').map(r => r.room_id)).toEqual(sorted)
  })

  it('缺字段按空串参与比较，不抛异常', () => {
    const list = [
      room({ room_id: 'a', platform_name: null }),
      room({ room_id: 'b', platform_name: undefined }),
      room({ room_id: 'c', platform_name: 'x' }),
    ]
    expect(() => sortRooms(list, 'platform')).not.toThrow()
    expect(sortRooms(list, 'platform')).toHaveLength(3)
  })

  it('name 档按主播名字典序', () => {
    const list = [
      room({ room_id: '1', streamer_name: 'z' }),
      room({ room_id: '2', streamer_name: 'a' }),
    ]
    expect(sortRooms(list, 'name').map(r => r.room_id)).toEqual(['2', '1'])
  })
})

describe('default / 未知档', () => {
  it('保持原顺序', () => {
    const list = [room({ room_id: 'c' }), room({ room_id: 'a' }), room({ room_id: 'b' })]
    expect(sortRooms(list, 'default').map(r => r.room_id)).toEqual(['c', 'a', 'b'])
  })

  it('未知 sortBy 也保持原顺序（前端的排序下拉可能传新值）', () => {
    const list = [room({ room_id: 'c' }), room({ room_id: 'a' })]
    expect(sortRooms(list, 'something-new').map(r => r.room_id)).toEqual(['c', 'a'])
  })
})

describe('不修改入参', () => {
  it('返回新数组，原数组顺序不变', () => {
    const list = [
      room({ room_id: 'offline' }),
      room({ room_id: 'rec', is_recording: true }),
    ]
    const before = list.map(r => r.room_id)
    const sorted = sortRooms(list, 'status')

    expect(sorted).not.toBe(list)
    expect(list.map(r => r.room_id)).toEqual(before)
    expect(sorted[0].room_id).toBe('rec')
  })

  it('原地 sort 会改到 store 的 rooms —— 这是不能用 sort() 的原因', () => {
    // 对照：证明为什么必须复制
    const list = [room({ room_id: 'b' }), room({ room_id: 'a' })]
    const copy = [...list]
    copy.sort((x, y) => x.room_id.localeCompare(y.room_id))
    expect(list.map(r => r.room_id)).toEqual(['b', 'a'])
    expect(copy.map(r => r.room_id)).toEqual(['a', 'b'])
  })
})
