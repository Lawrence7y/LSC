import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ClipList, getClipStableId } from './ClipList'
import type { ClipSegment } from '@/types'

// ─── 测试数据 ────────────────────────────────────────────────────────

function makeClip(overrides: Partial<ClipSegment> = {}): ClipSegment {
  return {
    start: 100,
    end: 130,
    label: '回合 1 高光',
    room_id: 'room-1',
    room_name: '主播A',
    clip_id: 'clip-001',
    confirm_status: 'user_confirmed',
    ...overrides,
  }
}

const defaultProps = {
  clips: [] as ClipSegment[],
  onDelete: vi.fn(),
  onExport: vi.fn(),
}

beforeEach(() => {
  vi.clearAllMocks()
  // ClipThumbnail 依赖 electronAPI
  ;(window as any).electronAPI = undefined
})

// ─── getClipStableId ─────────────────────────────────────────────────

describe('getClipStableId', () => {
  it('优先使用 clip_id', () => {
    expect(getClipStableId(makeClip({ clip_id: 'abc', round_key: 'rk' }))).toBe('abc')
  })
  it('无 clip_id 时用 round_key', () => {
    expect(getClipStableId(makeClip({ clip_id: undefined, round_key: 'rk-1' }))).toBe('rk-1')
  })
  it('兜底使用组合键', () => {
    expect(getClipStableId(makeClip({ clip_id: undefined, round_key: undefined }))).toBe('room-1-100-130')
  })
})

// ─── 渲染 ────────────────────────────────────────────────────────────

describe('ClipList 渲染', () => {
  it('空列表显示「暂无切片」', () => {
    render(<ClipList {...defaultProps} />)
    expect(screen.getByText('暂无切片')).toBeTruthy()
  })

  it('渲染切片标签与数量', () => {
    const clips = [makeClip(), makeClip({ clip_id: 'clip-002', label: '回合 2 高光', start: 200, end: 240 })]
    render(<ClipList {...defaultProps} clips={clips} />)
    expect(screen.getByText('回合 1 高光')).toBeTruthy()
    expect(screen.getByText('回合 2 高光')).toBeTruthy()
    // 标题计数
    expect(screen.getByText('· 2')).toBeTruthy()
  })

  it('全部切片直接展示在列表中', () => {
    const clips = [
      makeClip({ confirm_status: 'pending' }),
      makeClip({ clip_id: 'clip-002', confirm_status: 'user_confirmed' }),
    ]
    render(<ClipList {...defaultProps} clips={clips} />)
    expect(screen.getByText('· 2')).toBeTruthy()
  })

  it('持续分析产出的切片显示「持续分析」标签', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ source: 'ai_highlight' })]} />)
    expect(screen.getByText('持续分析')).toBeTruthy()
  })

  it('手动切片显示「手动切片」标签', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ source: 'manual' })]} />)
    expect(screen.getByText('手动切片')).toBeTruthy()
  })

  it('时间直接展示，取消「实际/预估」等状态标记', () => {
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip({ start: 100, end: 130, recording_start_sec: 94, recording_end_sec: 124 })]}
      />,
    )
    const time = document.querySelector('.clip-row-v2__time')
    expect(time?.textContent).toContain('00:01:34→00:02:04')
    expect(document.querySelector('.clip-row-v2__axis')).toBeNull()
  })
})

// ─── UI-06：时长精确到 0.01s ────────────────────────────────────────
//
// 起点/终点是「时间点」，仍用 formatTime（00:01:34 这种按秒取整的形态）；
// 时长是「差值」，必须用 formatDuration —— 旧实现复用 formatTime，
// 9.77s 的切片在列表里显示成 00:00:09，丢掉了用户打点时的精度。

describe('ClipList 时长精度（UI-06）', () => {
  it('9.77s 的切片时长显示为 9.77 s，而不是 00:00:09', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ start: 100, end: 109.77 })]} />)
    const dur = document.querySelector('.clip-row-v2__time .dur')
    expect(dur?.textContent).toBe('9.77 s')
    // 时间点仍是按秒取整的 HH:MM:SS 形态
    const time = document.querySelector('.clip-row-v2__time')
    expect(time?.textContent).toContain('00:01:40→00:01:49')
    expect(time?.textContent).not.toContain('00:00:09')
  })

  it('0.01s 级差值不被吞掉：100.00→100.05 显示 0.05 s', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ start: 100, end: 100.05 })]} />)
    expect(document.querySelector('.clip-row-v2__time .dur')?.textContent).toBe('0.05 s')
  })

  it('超过 1 分钟的时长保留两位小数：83.45s → 1:23.45', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ start: 10, end: 93.45 })]} />)
    expect(document.querySelector('.clip-row-v2__time .dur')?.textContent).toBe('1:23.45')
  })

  it('超过 1 小时的时长保留两位小数：3661.25s → 1:01:01.25', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ start: 0, end: 3661.25 })]} />)
    expect(document.querySelector('.clip-row-v2__time .dur')?.textContent).toBe('1:01:01.25')
  })

  it('零长度切片显示 0.00 s', () => {
    render(<ClipList {...defaultProps} clips={[makeClip({ start: 100, end: 100 })]} />)
    expect(document.querySelector('.clip-row-v2__time .dur')?.textContent).toBe('0.00 s')
  })

  it('导出中不渲染时长（进度条占位），但时间点/时长口径不受影响', () => {
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip({ start: 100, end: 109.77, export_status: 'exporting', job_id: 'j1' })]}
        exportProgress={{ j1: { percent: 40, elapsed: 1, total: 3 } }}
      />,
    )
    expect(document.querySelector('.clip-row-v2__time .dur')).toBeNull()
    expect(document.querySelector('.clip-row-v2__prog')).toBeTruthy()
  })
})

// ─── 交互：删除 ──────────────────────────────────────────────────────

describe('ClipList 删除交互', () => {
  it('点击删除按钮回调 onDelete 并传入稳定 ID', async () => {
    const onDelete = vi.fn()
    render(<ClipList {...defaultProps} clips={[makeClip()]} onDelete={onDelete} />)
    // 删除按钮带 danger + DeleteOutlined，通过 tooltip title 定位
    const deleteBtn = document.querySelector('.clip-row-v2__acts button[aria-label="delete"], .clip-row-v2__acts .ant-btn-dangerous')

    expect(deleteBtn).toBeTruthy()
    fireEvent.click(deleteBtn!)
    expect(onDelete).toHaveBeenCalledWith('clip-001')
  })
})

// ─── 交互：选择 ──────────────────────────────────────────────────────

describe('ClipList 选择交互', () => {
  it('勾选 checkbox 后回调 onSelectedClipIdsChange', async () => {
    const onSelectedChange = vi.fn()
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip()]}
        onSelectedClipIdsChange={onSelectedChange}
      />,
    )
    const checkbox = document.querySelector('.clip-row-v2 input[type="checkbox"]') as HTMLInputElement
    expect(checkbox).toBeTruthy()
    // userEvent 完整模拟点击（happy-dom 中 fireEvent 不触发 checkbox 激活行为）
    await userEvent.click(checkbox)
    expect(onSelectedChange).toHaveBeenCalledTimes(1)
    const ids: Set<string> = onSelectedChange.mock.calls[0][0]
    expect(ids.has('clip-001')).toBe(true)
  })

  it('受控模式下外部 selectedClipIds 生效', () => {
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip()]}
        selectedClipIds={new Set(['clip-001'])}
      />,
    )
    const row = document.querySelector('.clip-row-v2')
    expect(row?.classList.contains('is-sel')).toBe(true)
  })
})

// ─── 交互：导出 ──────────────────────────────────────────────────────

describe('ClipList 导出交互', () => {
  it('切片可直接导出，点击导出按钮回调 onExport', () => {
    const onExport = vi.fn()
    render(<ClipList {...defaultProps} clips={[makeClip()]} onExport={onExport} />)
    const exportBtn = document.querySelector('.clip-row-v2__acts .act-primary')
    expect(exportBtn).toBeTruthy()
    fireEvent.click(exportBtn!)
    expect(onExport).toHaveBeenCalledWith(expect.objectContaining({ clip_id: 'clip-001' }))
  })

  it('未确认边界切片取消待确认状态，导出按钮立即可用', () => {
    const onExport = vi.fn()
    render(<ClipList {...defaultProps} clips={[makeClip({ confirm_status: 'pending' })]} onExport={onExport} />)
    const exportBtn = document.querySelector('.clip-row-v2__acts .act-primary') as HTMLButtonElement | null
    expect(exportBtn).toBeTruthy()
    expect(exportBtn?.disabled).toBe(false)
    fireEvent.click(exportBtn!)
    expect(onExport).toHaveBeenCalled()
  })

  it('导出中状态显示进度', () => {
    const clips = [makeClip({ export_status: 'exporting', job_id: 'job-1' })]
    render(
      <ClipList
        {...defaultProps}
        clips={clips}
        exportProgress={{ 'job-1': { percent: 45, elapsed: 2, total: 5 } }}
      />,
    )
    expect(screen.getByText('45%')).toBeTruthy()
  })
})

describe('切片导出状态标注（列表里就说清为什么没进草稿）', () => {
  it('待审计的赛事切片显示「待审计」，色轨同步为 pending', () => {
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip({
          source_profile: 'broadcast', is_ai_highlight: true, round_key: 'round-000001',
          confirm_status: 'pending', broadcast_audit: 'pending_lookahead',
        })]}
      />,
    )
    expect(screen.getByText('待审计')).toBeTruthy()
    // 色轨必须与标签一致（此前待审计切片照样亮"可导出"青色）
    expect(document.querySelector('.rail-pending')).toBeTruthy()
    expect(document.querySelector('.rail-ready')).toBeNull()
  })

  it('出点未定稿显示「需确认」，被拒显示「已排除」', () => {
    const { unmount } = render(
      <ClipList
        {...defaultProps}
        clips={[makeClip({
          source_profile: 'broadcast', is_ai_highlight: true, round_key: 'round-000002',
          confirm_status: 'pending', broadcast_audit: 'passed', end_by: 'next_prep',
          end_quality: 'coarse', end_review_required: true, broadcast_review_required: true,
        })]}
      />,
    )
    expect(screen.getByText('需确认')).toBeTruthy()
    unmount()
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip({
          source_profile: 'broadcast', is_ai_highlight: true, round_key: 'round-000003',
          confirm_status: 'pending', broadcast_audit: 'rejected_no_stable_combat_start',
        })]}
      />,
    )
    expect(screen.getByText('已排除')).toBeTruthy()
  })

  it('已定稿的切片不显示状态标签（列表保持干净）', () => {
    render(
      <ClipList
        {...defaultProps}
        clips={[makeClip({
          source_profile: 'broadcast', is_ai_highlight: true, round_key: 'round-000004',
          confirm_status: 'pending', broadcast_audit: 'passed', end_by: 'broadcast_exclusion',
          end_quality: 'precise', end_review_required: false,
        })]}
      />,
    )
    expect(screen.queryByText('待审计')).toBeNull()
    expect(screen.queryByText('需确认')).toBeNull()
    expect(document.querySelector('.rail-ready')).toBeTruthy()
  })
})
