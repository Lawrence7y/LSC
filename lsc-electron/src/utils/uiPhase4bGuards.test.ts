import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { clipRoomLabel, roomNumberFromUrl } from '@/utils/clipRoomLabel'
import { computeRoomGridColumns, roomGridSpan } from '@/utils/roomGrid'

/** 阶段 4 第二批（UI-14 / UI-16 / UI-20 / UI-10）的守卫。 */

const ROOT = process.cwd()
const read = (rel: string) => readFileSync(join(ROOT, rel), 'utf8')

describe('UI-14 网格列数随房间数变化', () => {
  it('按房间数给出列数', () => {
    expect(computeRoomGridColumns(0)).toBe(1)
    expect(computeRoomGridColumns(1)).toBe(1)
    expect(computeRoomGridColumns(2)).toBe(2)
    expect(computeRoomGridColumns(3)).toBe(2)
    expect(computeRoomGridColumns(4)).toBe(2)
    expect(computeRoomGridColumns(5)).toBe(3)
    expect(computeRoomGridColumns(6)).toBe(3)
    expect(computeRoomGridColumns(9)).toBe(3)
    expect(computeRoomGridColumns(10)).toBe(4)
    expect(computeRoomGridColumns(12)).toBe(4)
  })

  it('跨度是 24 的整除（antd 栅格要求）', () => {
    for (const n of [1, 2, 4, 5, 10, 12]) {
      expect(24 % computeRoomGridColumns(n)).toBe(0)
      expect(roomGridSpan(n)).toBe(24 / computeRoomGridColumns(n))
    }
  })

  it('每多一档列数不减少（单调）', () => {
    let prev = 0
    for (let n = 1; n <= 12; n++) {
      const c = computeRoomGridColumns(n)
      expect(c).toBeGreaterThanOrEqual(prev)
      prev = c
    }
  })

  it('非法输入不崩', () => {
    expect(computeRoomGridColumns(Number.NaN)).toBe(1)
    expect(computeRoomGridColumns(-3)).toBe(1)
  })

  it('工作台不再使用固定 xl=8', () => {
    const wb = read('src/pages/Workbench/index.tsx')
    // MNT-03：网格列数计算连同首帧测量一起抽到 useRoomGridColumns，
    // **判据不变** —— 工作台仍按房间数算跨度、且不再写死 xl=8。
    // 调用关系在 Workbench，计算在 hook；两处都要查。
    const hook = read('src/hooks/useRoomGridColumns.ts')
    expect(wb).toContain('useRoomGridColumns(')
    expect(hook).toContain('roomGridSpan(roomCount)')
    expect(wb).not.toContain('xl={isExpanded ? 24 : 8}')
  })
})

describe('UI-16 最小窗口与比例锁', () => {
  const main = read('electron/main.ts')

  it('最小窗口放宽到 1280×720', () => {
    expect(main).toContain('minWidth: 1280')
    expect(main).toContain('minHeight: 720')
    expect(main).not.toContain('minWidth: 1360')
  })

  it('不再锁死宽高比', () => {
    // 锁比例会让 1366×768 / 150% 缩放的笔记本放不下，且与多房间网格诉求相反
    expect(main).not.toContain('mainWindow.setAspectRatio(')
  })
})

describe('UI-20 导出弹窗主区只有一套时间', () => {
  it('录制轴时间折进「详情」折叠面板', () => {
    const wb = read('src/pages/Workbench/index.tsx')
    expect(wb).toContain("t('详情')")
    expect(wb).toContain('实际导出（录制轴）：')
    // 折叠面板包住录制轴那一段
    const idx = wb.indexOf('实际导出（录制轴）：')
    const before = wb.slice(Math.max(0, idx - 1200), idx)
    expect(before).toContain('<Collapse')
  })
})

describe('UI-10 切片列表显示可读房间名', () => {
  it('回退顺序：room_name → 主播名 → 标题 → 平台+房间号', () => {
    expect(clipRoomLabel({ room_name: '自定义' })).toBe('自定义')
    expect(clipRoomLabel({ streamer_name: '某主播' })).toBe('某主播')
    expect(clipRoomLabel({ stream_title: '今晚八点' })).toBe('今晚八点')
    expect(clipRoomLabel({
      platform_name: '直链', room_url: 'https://cdn.example.com/live/room12345',
    })).toBe('直链 room12345')
  })

  it('直链房间也能给出可读名称（无主播名/标题）', () => {
    expect(clipRoomLabel({ room_url: 'http://127.0.0.1:8080/b/live.m3u8' })).toBe('b')
  })

  it('全都取不到时才退回短 ID，不是整串 UUID', () => {
    const label = clipRoomLabel({ room_id: 'fa3c9c42-1111-2222-3333-444455556666' })
    expect(label).toBe('fa3c9c…')
    expect(label.length).toBeLessThan(12)
  })

  it('roomNumberFromUrl 忽略媒体文件名末段', () => {
    expect(roomNumberFromUrl('https://x.com/a/live.m3u8')).toBe('a')
    expect(roomNumberFromUrl('https://x.com/room/987?k=1')).toBe('987')
    expect(roomNumberFromUrl('')).toBe('')
    expect(roomNumberFromUrl(null)).toBe('')
  })

  it('ClipList 使用统一解析而不是直接拼 room_id', () => {
    const list = read('src/pages/Workbench/components/ClipList.tsx')
    expect(list).toContain('clipRoomLabel')
    expect(list).toContain('roomsById')
  })

  it('Workbench 注入 roomsById', () => {
    const wb = read('src/pages/Workbench/index.tsx')
    expect(wb).toContain('roomsById={roomsById}')
  })
})
