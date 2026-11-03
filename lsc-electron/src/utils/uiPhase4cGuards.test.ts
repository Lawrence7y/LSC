import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { DRIFT_THRESHOLD_SEC, detectPreviewDrift } from '@/utils/previewDrift'
import { zoomToFitReplayWindow } from '@/utils/timelineWindow'
import { TOAST_QUICK_SEC } from '@/utils/toast'

/** 阶段 4 第三批（UI-07 / UI-08 / UI-12 / UI-17）的守卫。 */

const ROOT = process.cwd()
const read = (rel: string) => readFileSync(join(ROOT, rel), 'utf8')

describe('UI-17 预览漂移检测', () => {
  it('公共轴位置相差超过阈值 → 漂移', () => {
    const r = detectPreviewDrift({
      a: { currentTime: 100, previewToCommonDelta: 0 },
      b: { currentTime: 102, previewToCommonDelta: 0 },
    })
    expect(r.drifted).toBe(true)
    expect(r.maxSpreadSec).toBeCloseTo(2, 5)
    expect(r.comparedRooms).toBe(2)
  })

  it('不同 PTS 基座不算漂移（先换算到公共轴）', () => {
    // currentTime 差很多，但换算到公共轴后一致 —— 这是最常见的情况，
    // 直接比 currentTime 会把所有房间都误判成漂移。
    const r = detectPreviewDrift({
      a: { currentTime: 500, previewToCommonDelta: -400 },
      b: { currentTime: 900, previewToCommonDelta: -800 },
    })
    expect(r.drifted).toBe(false)
  })

  it('阈值内的小抖动不算漂移', () => {
    const r = detectPreviewDrift({
      a: { currentTime: 100, previewToCommonDelta: 0 },
      b: { currentTime: 100 + DRIFT_THRESHOLD_SEC * 0.5, previewToCommonDelta: 0 },
    })
    expect(r.drifted).toBe(false)
  })

  it('少于 2 路时不判定（单路无从谈对齐）', () => {
    expect(detectPreviewDrift({}).drifted).toBe(false)
    expect(detectPreviewDrift({ a: { currentTime: 10, previewToCommonDelta: 0 } }).comparedRooms).toBe(1)
  })

  it('currentTime 为 0（未出画）的房间不参与比较', () => {
    const r = detectPreviewDrift({
      a: { currentTime: 100, previewToCommonDelta: 0 },
      notReady: { currentTime: 0, previewToCommonDelta: 0 },
    })
    expect(r.comparedRooms).toBe(1)
    expect(r.drifted).toBe(false)
  })

  it('ControlBar 在漂移时显示「已漂移」而不是「已对齐」', () => {
    const bar = read('src/pages/Workbench/components/ControlBar.tsx')
    expect(bar).toContain("t('公共轴 · 已漂移')")
    expect(bar).toContain('previewDrifted')
  })
})

describe('UI-08 适配回放窗口', () => {
  it('会话 55 分钟、可回放 5 分钟 → 约 11x', () => {
    expect(zoomToFitReplayWindow(55 * 60, 50 * 60)).toBeCloseTo(11, 0)
  })

  it('窗口覆盖全长时不放大', () => {
    expect(zoomToFitReplayWindow(600, 0)).toBe(1)
    expect(zoomToFitReplayWindow(600, null)).toBe(1)
    expect(zoomToFitReplayWindow(600, undefined)).toBe(1)
  })

  it('窗口极短时有上限，不会放大到无法拖动', () => {
    // 600 秒会话只回放最后 1.5 秒 → 理论上 400x，被 maxZoom 压住
    expect(zoomToFitReplayWindow(600, 598.5)).toBeLessThanOrEqual(60)
    expect(zoomToFitReplayWindow(600, 598.5, 20)).toBeLessThanOrEqual(20)
  })

  it('非法输入返回 1（保持现状，不猜）', () => {
    expect(zoomToFitReplayWindow(0, 0)).toBe(1)
    expect(zoomToFitReplayWindow(Number.NaN, 0)).toBe(1)
    expect(zoomToFitReplayWindow(-5, 0)).toBe(1)
  })

  it('ControlBar 提供了「适配回放窗口」按钮', () => {
    const bar = read('src/pages/Workbench/components/ControlBar.tsx')
    expect(bar).toContain("t('适配回放窗口')")
    expect(bar).toContain('zoomToFitReplayWindow(')
  })
})

describe('UI-07 中央时钟语义标签', () => {
  it('录制跟随时显示「已录」标签', () => {
    const bar = read('src/pages/Workbench/components/ControlBar.tsx')
    expect(bar).toContain("t('已录')")
    // 只在录制 + 跟随时出现，避免在其它状态下误导
    expect(bar).toMatch(/isRoomRecording && followLive && !isScrubbing/)
  })
})

describe('UI-12 toast 时长', () => {
  it('纯告知类统一 3 秒', () => {
    expect(TOAST_QUICK_SEC).toBe(3)
  })

  it('工作台的 AI 入列提示改用统一常量', () => {
    const wb = read('src/pages/Workbench/index.tsx')
    expect(wb).toContain('TOAST_QUICK_SEC')
    expect(wb).not.toMatch(/dur: formatClipDuration\(data\.end - data\.start\) \}\), 3\)/)
  })
})
