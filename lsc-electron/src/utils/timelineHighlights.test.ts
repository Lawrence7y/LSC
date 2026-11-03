import { describe, expect, it } from 'vitest'

import { buildTimelineHighlights } from './timelineHighlights'
import type { ClipSegment, TimelineContext } from '@/types'

/**
 * 时间线高光色带（MNT-03 从 `Workbench` 抽出的既有逻辑）。
 *
 * 用户可见的失败现象是「时间线回放不能用」—— 色带画在了与当前预览轴
 * 错位的坐标上。这三条判据正是防止它出现的，必须有用例守着。
 */

const ctx = {} as TimelineContext

const clip = (over: Partial<ClipSegment>): ClipSegment => ({
  start: 100,
  end: 110,
  label: 'AI 回合',
  is_ai_highlight: true,
  ...over,
})

const build = (
  clips: ClipSegment[],
  over: Partial<Parameters<typeof buildTimelineHighlights>[0]> = {},
) => buildTimelineHighlights({
  clips,
  commonMode: true,
  timelineContext: ctx,
  recordingToCommon: (_c, _r, sec) => sec - 50,
  ...over,
})

describe('只画 AI 高光', () => {
  it('手动切片不进入色带', () => {
    const out = build([
      clip({ is_ai_highlight: false }),
      clip({ clip_id: 'ai-1', is_ai_highlight: true }),
    ])
    expect(out).toHaveLength(1)
    expect(out[0].id).toBe('ai-1')
  })

  it('空列表返回空数组', () => {
    expect(build([])).toEqual([])
  })
})

describe('无公共轴时整条跳过', () => {
  it('commonMode=false 时一条都不画', () => {
    // 画上去会让点击回放 seek 出缓冲（实测「时间线回放不能用」）
    expect(build([clip({})], { commonMode: false })).toEqual([])
  })

  it('timelineContext 为 null 时一条都不画', () => {
    expect(build([clip({})], { timelineContext: null })).toEqual([])
  })

  it('即使切片自带 common_start 也不画', () => {
    expect(build([clip({ common_start: 1, common_end: 2 })], { commonMode: false })).toEqual([])
  })
})

describe('坐标来源', () => {
  it('有 common_start 时直接使用，不做换算', () => {
    let called = 0
    const out = build(
      [clip({ common_start: 200, common_end: 210 })],
      { recordingToCommon: () => { called += 1; return 0 } },
    )
    expect(out[0].start).toBe(200)
    expect(out[0].end).toBe(210)
    expect(called).toBe(0)
  })

  it('无 common_start 时用录制轴换算', () => {
    const out = build([clip({ room_id: 'r1', start: 100, end: 110 })])
    expect(out[0].start).toBe(50)   // 100 - 50
    expect(out[0].end).toBe(60)
  })

  it('换算抛错时跳过该条（不塞 0）', () => {
    const out = build(
      [clip({ clip_id: 'bad', room_id: 'missing' }), clip({ clip_id: 'ok', room_id: 'r1' })],
      {
        recordingToCommon: (_c, roomId, sec) => {
          if (roomId === 'missing') throw new Error('room not in snapshot')
          return sec - 50
        },
      },
    )
    expect(out.map(b => b.id)).toEqual(['ok'])
  })

  it('无 room_id 时不做换算（用原值）', () => {
    const out = build([clip({ room_id: undefined, start: 100, end: 110 })])
    expect(out[0].start).toBe(100)
  })

  it('换算结果是 NaN/Infinity 时跳过', () => {
    const out = build([clip({ room_id: 'r1' })], {
      recordingToCommon: () => Number.NaN,
    })
    expect(out).toEqual([])
  })
})

describe('边界精度推断', () => {
  it('audio_pending → audio_approximate', () => {
    const out = build([clip({ common_start: 1, common_end: 2, confirm_status: 'audio_pending' })])
    expect(out[0].boundary_precision).toBe('audio_approximate')
  })

  it('其它状态 → ocr_exact', () => {
    const statuses: Array<ClipSegment['confirm_status']> = [
      'ocr_confirmed', 'vision_confirmed', 'pending', undefined,
    ]
    for (const status of statuses) {
      const out = build([clip({ common_start: 1, common_end: 2, confirm_status: status })])
      expect(out[0].boundary_precision, `status=${status}`).toBe('ocr_exact')
    }
  })
})

describe('字段透传', () => {
  it('label / reason / score / confirm_status / room_id 都带过去', () => {
    const out = build([clip({
      clip_id: 'c1', room_id: 'r1', common_start: 5, common_end: 9,
      label: '精彩回合', highlight_reason: 'double kill', highlight_score: 0.87,
      confirm_status: 'vision_confirmed',
    })])
    expect(out[0]).toMatchObject({
      id: 'c1', label: '精彩回合', reason: 'double kill',
      score: 0.87, confirm_status: 'vision_confirmed', room_id: 'r1',
    })
  })

  it('无 clip_id 时用 room_id + start 合成稳定 id', () => {
    const out = build([clip({ clip_id: undefined, room_id: 'r9', common_start: 7, common_end: 8 })])
    expect(out[0].id).toBe('r9-7')
  })
})
