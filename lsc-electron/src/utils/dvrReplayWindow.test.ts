import { describe, expect, it } from 'vitest'

import {
  buildDvrReplayWindow,
  resolveDvrSourceRoomId,
  type DvrSourceCandidate,
} from './dvrReplayWindow'
import type { TimelineContext } from '@/types'

/**
 * DVR 回放窗口（MNT-03 从 `Workbench` 抽出）。
 *
 * 口径来自 CLAUDE.md §8.9 的一次真机排查：紫标必须画在**真实缓冲起点**上，
 * 而不是「liveEdge − 用户配置时长」—— 后者在缓冲深度不足时会承诺一个
 * 点进去放不了的范围（实测设置 300s、真实缓冲 157s）。
 */

const room = (over: Partial<DvrSourceCandidate> & { room_id: string }): DvrSourceCandidate & any => ({
  preview_enabled: true,
  preview_phase: 'streaming',
  preview_mode: 'live_mse',
  ...over,
})

const range = (start: number, end: number) => ({ start, end })

const ctx = {
  timeline_id: 'tl',
  room_snapshots: { r1: {} },
} as unknown as TimelineContext

const previewToCommon = (_c: TimelineContext, _r: string, t: number) => t + 1000

const build = (over: Partial<Parameters<typeof buildDvrReplayWindow>[0]> = {}) =>
  buildDvrReplayWindow({
    referenceRoomId: 'r1',
    selectedRoomId: null,
    selectedRoomIds: [],
    rooms: [room({ room_id: 'r1' })],
    commonMode: false,
    timelineContext: null,
    timelineReplaySeconds: 300,
    previewToCommon,
    readBufferedRange: () => range(100, 400),
    readReplayStatus: () => null,
    ...over,
  })

describe('resolveDvrSourceRoomId', () => {
  it('优先参考房', () => {
    const rooms = [room({ room_id: 'a' }), room({ room_id: 'b' })]
    expect(resolveDvrSourceRoomId('b', 'a', [], rooms, () => range(0, 10))).toBe('b')
  })

  it('参考房没有缓冲时退到下一个候选', () => {
    const rooms = [room({ room_id: 'a' }), room({ room_id: 'b' })]
    const buffered = new Map([['a', null], ['b', range(0, 10)]])
    expect(resolveDvrSourceRoomId('a', 'b', [], rooms, id => buffered.get(id) ?? null)).toBe('b')
  })

  it('跳过没有开预览的房间', () => {
    const rooms = [room({ room_id: 'a', preview_enabled: false }), room({ room_id: 'b' })]
    expect(resolveDvrSourceRoomId('a', 'b', [], rooms, () => range(0, 10))).toBe('b')
  })

  it('跳过 recording_review / degraded 模式', () => {
    for (const mode of ['recording_review', 'degraded']) {
      const rooms = [room({ room_id: 'a', preview_mode: mode }), room({ room_id: 'b' })]
      expect(
        resolveDvrSourceRoomId('a', 'b', [], rooms, () => range(0, 10)),
        `mode=${mode}`,
      ).toBe('b')
    }
  })

  it('跳过 error / idle / refreshing_url / probing 阶段', () => {
    for (const phase of ['error', 'idle', 'refreshing_url', 'probing']) {
      const rooms = [room({ room_id: 'a', preview_phase: phase }), room({ room_id: 'b' })]
      expect(
        resolveDvrSourceRoomId('a', 'b', [], rooms, () => range(0, 10)),
        `phase=${phase}`,
      ).toBe('b')
    }
  })

  it('没有缓冲的房间不作为来源（phase 可能被 rooms_updated 冲掉）', () => {
    const rooms = [room({ room_id: 'a' }), room({ room_id: 'b' })]
    expect(resolveDvrSourceRoomId('a', 'b', [], rooms, id => (id === 'b' ? range(0, 5) : null))).toBe('b')
  })

  it('全部不可用返回 null', () => {
    const rooms = [room({ room_id: 'a', preview_enabled: false })]
    expect(resolveDvrSourceRoomId('a', null, [], rooms, () => null)).toBeNull()
  })

  it('候选去重（参考房同时出现在多选与全部房间里）', () => {
    const rooms = [room({ room_id: 'a' })]
    let calls = 0
    resolveDvrSourceRoomId('a', 'a', ['a'], rooms, () => { calls += 1; return range(0, 1) })
    expect(calls).toBe(1)
  })
})

describe('buildDvrReplayWindow', () => {
  it('start = 真实缓冲起点（不是 liveEdge − 配置时长）', () => {
    const w = build({ readBufferedRange: () => range(157, 465) })
    // 若按"设置窗口"算会是 465-300=165，而真实起点是 157
    expect(w?.start).toBe(157)
    expect(w?.availableSeconds).toBe(308)
  })

  it('configuredStart = liveEdge − 配置时长（另画淡虚线）', () => {
    const w = build({ timelineReplaySeconds: 300, readBufferedRange: () => range(157, 465) })
    expect(w?.configuredStart).toBe(165)
    expect(w?.configuredSeconds).toBe(300)
  })

  it('关闭回放档位（0）时不画设置窗口线', () => {
    const w = build({ timelineReplaySeconds: 0, readBufferedRange: () => range(10, 30) })
    expect(w?.configuredStart).toBeNull()
    expect(w?.start).toBe(10)
  })

  it('非法配置值回落到默认 300', () => {
    const w = build({ timelineReplaySeconds: 'bogus' })
    expect(w?.configuredSeconds).toBe(300)
  })

  it('如实反映播放器的 effectiveSeconds / degraded', () => {
    const w = build({
      readReplayStatus: () => ({ configuredSeconds: 300, effectiveSeconds: 157, degraded: true }),
    })
    expect(w?.effectiveSeconds).toBe(157)
    expect(w?.degraded).toBe(true)
    expect(w?.configuredSeconds).toBe(300)
  })

  it('没有播放器状态时 effective 退化为配置值', () => {
    const w = build({ readReplayStatus: () => null })
    expect(w?.effectiveSeconds).toBe(300)
    expect(w?.degraded).toBe(false)
  })

  it('对齐模式下换算到公共轴', () => {
    const w = build({
      commonMode: true,
      timelineContext: ctx,
      readBufferedRange: () => range(157, 465),
    })
    expect(w?.start).toBe(1157)          // 157 + 1000
    expect(w?.configuredStart).toBe(1165)
  })

  it('对齐快照瞬时不可用时回退 preview 轴（紫标不能整段消失）', () => {
    const w = build({
      commonMode: true,
      timelineContext: ctx,
      readBufferedRange: () => range(157, 465),
      previewToCommon: () => { throw new Error('snapshot gone') },
    })
    expect(w?.start).toBe(157)           // 原样保留，不是 null
  })

  it('commonMode 但该房不在快照里 → 不换算', () => {
    const w = build({
      commonMode: true,
      timelineContext: { room_snapshots: {} } as unknown as TimelineContext,
      readBufferedRange: () => range(157, 465),
    })
    expect(w?.start).toBe(157)
  })

  it('不该显示时返回 null', () => {
    expect(build({ referenceRoomId: null, selectedRoomId: null, selectedRoomIds: [], rooms: [] })).toBeNull()
    expect(build({ rooms: [room({ room_id: 'r1', preview_mode: 'degraded' })] })).toBeNull()
    expect(build({ readBufferedRange: () => null })).toBeNull()
  })

  it('缓冲起点为负时夹到 0', () => {
    const w = build({ readBufferedRange: () => range(-5, 20) })
    expect(w?.start).toBe(0)
  })
})
