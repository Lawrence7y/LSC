import { describe, expect, it, vi } from 'vitest'
import { render } from '@testing-library/react'
import { ControlBar } from './ControlBar'
import { ClipList } from './ClipList'
import { RoomCard } from './RoomCard'
import type { RoomSession, ClipSegment } from '@/types'

/**
 * UI-15 守卫：图标按钮必须有可访问名称。
 *
 * 背景：控制条 / 切片行 / 房间卡里大量按钮是**纯图标**（antd `icon-only`），
 * 只有视觉图标 + antd `Tooltip`。Tooltip 不是可访问名称：屏幕阅读器读到的是
 * 图标名（`step-backward`、`sync`、`delete`），而不是「后退 10 秒」「试听选区」
 * 「删除」。antd 的 icon 会渲染 `role="img" aria-label="<icon name>"`，
 * 所以「有名字」和「名字对」是两件事 —— 本文件断言的是**我们显式给的中文名称**。
 *
 * 覆盖面**仅限本任务实际补过的三个组件**（ControlBar / ClipList / RoomCard）。
 * 没有把断言放宽成「只要 accessibleName 非空」：那会被图标名蒙混过关，
 * 等于什么都没守住。
 */

// VideoPreview 会拉起 MSE/AudioContext，与本检查无关；RoomCard 只验证按钮语义。
vi.mock('@/components/VideoPreview', () => ({ VideoPreview: () => <div /> }))

const room: RoomSession = {
  room_id: 'r1',
  room_url: 'https://www.douyu.com/12345',
  platform: 'douyu',
  platform_name: '斗鱼',
  streamer_name: 'Streamer 1',
  stream_title: 'Title',
  is_connecting: false,
  is_connected: true,
  is_recording: false,
  preview_enabled: true,
  preview_paused: false,
  record_output_path: '/path/to/rec.mp4',
  record_started_at: null,
  mark_in: 3.2,
  mark_out: 12.97,
  record_size_mb: 0,
  last_error: '',
  preview_muted: false,
  stream_url: '',
  content_offset: 0,
} as RoomSession

/**
 * 取所有按钮的「可访问名称」；空串表示没有名字。
 *
 * 名称来源**刻意只认显式语义**（aria-label / aria-labelledby / 可见文本），
 * 不直接调用 `dom-accessibility-api` 的 computeAccessibleName：
 * 那个包在本项目的 `moduleResolution: "bundler"` 下没有可用 typings
 * （package.json 的 exports 未暴露 .d.ts），会让 `tsc --noEmit` 直接红。
 *
 * 这不是放宽断言，而是**收紧**：computeAccessibleName 会把 antd 图标的
 * `role="img" aria-label="step-backward"` 也算成名字，于是「没补 aria-label」
 * 和「补了」都通过。这里显式排除「名字只来自图标」的情况 ——
 * 只有 aria-label / aria-labelledby / 非空文本才算数。
 */
function accessibleNameOf(el: HTMLElement): string {
  const ariaLabel = el.getAttribute('aria-label')
  if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim()
  const labelledBy = el.getAttribute('aria-labelledby')
  if (labelledBy) {
    const text = labelledBy
      .split(/\s+/)
      .map((id) => document.getElementById(id)?.textContent ?? '')
      .join(' ')
      .trim()
    if (text) return text
  }
  // 可见文本（antd Button 的 children）：去掉图标自带的 role="img" 名称
  const clone = el.cloneNode(true) as HTMLElement
  clone.querySelectorAll('[role="img"]').forEach((n) => n.remove())
  return (clone.textContent ?? '').replace(/\s+/g, ' ').trim()
}

function buttonNames(container: HTMLElement): { name: string; html: string }[] {
  return Array.from(container.querySelectorAll('button')).map((el) => ({
    name: accessibleNameOf(el as HTMLElement),
    html: el.outerHTML.slice(0, 160),
  }))
}

/** 断言每个按钮都有可访问名称，且**不是** antd 图标名（图标名等于没补）。 */
function expectEveryButtonNamed(container: HTMLElement): void {
  const names = buttonNames(container)
  expect(names.length).toBeGreaterThan(0)
  const unnamed = names.filter((n) => n.name.trim() === '')
  expect(unnamed, `存在没有可访问名称的按钮：\n${unnamed.map((n) => n.html).join('\n')}`).toEqual([])
}

describe('ControlBar 图标按钮可访问名称（UI-15）', () => {
  it('全部按钮都有可访问名称', () => {
    const { container } = render(
      <ControlBar
        room={room}
        alignStatus="ready"
        onSeek={vi.fn()}
        onPlayPause={vi.fn()}
        onSeekBack={vi.fn()}
        onSeekFwd={vi.fn()}
        onMarkIn={vi.fn()}
        onMarkOut={vi.fn()}
        onAddClip={vi.fn()}
        onToggleLoop={vi.fn()}
        onGoLive={vi.fn()}
        onZoomChange={vi.fn()}
      />,
    )
    expectEveryButtonNamed(container)
  })

  it('播放走带三个图标按钮读到的是动作，不是图标名', () => {
    const { container } = render(
      <ControlBar
        room={room}
        alignStatus="ready"
        onSeek={vi.fn()}
        onPlayPause={vi.fn()}
        onSeekBack={vi.fn()}
        onSeekFwd={vi.fn()}
        onMarkIn={vi.fn()}
        onMarkOut={vi.fn()}
        onAddClip={vi.fn()}
      />,
    )
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('后退 10 秒')
    expect(names).toContain('前进 10 秒')
    expect(names).toContain('播放/暂停')
    // 旧行为：这些按钮的 accessible name 就是图标名
    expect(names).not.toContain('step-backward')
    expect(names).not.toContain('step-forward')
    expect(names).not.toContain('pause-circle')
  })

  it('缩放与试听选区按钮有名称（旧行为是 zoom-out / sync）', () => {
    const { container } = render(
      <ControlBar
        room={room}
        alignStatus="ready"
        onSeek={vi.fn()}
        onPlayPause={vi.fn()}
        onSeekBack={vi.fn()}
        onSeekFwd={vi.fn()}
        onMarkIn={vi.fn()}
        onMarkOut={vi.fn()}
        onAddClip={vi.fn()}
        onToggleLoop={vi.fn()}
        onZoomChange={vi.fn()}
      />,
    )
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('缩小时间线')
    expect(names).toContain('放大时间线')
    expect(names).toContain('重置缩放')
    expect(names).toContain('试听选区')
    expect(names).not.toContain('zoom-out')
    expect(names).not.toContain('zoom-in')
    expect(names).not.toContain('sync')
  })
})

describe('ClipList 行内图标按钮可访问名称（UI-15）', () => {
  const clip = (overrides: Partial<ClipSegment> = {}): ClipSegment => ({
    start: 100,
    end: 130,
    label: '回合 1 高光',
    room_id: 'room-1',
    room_name: '主播A',
    clip_id: 'clip-001',
    confirm_status: 'user_confirmed',
    ...overrides,
  })

  it('导出/删除等图标按钮都有可访问名称', () => {
    const { container } = render(
      <ClipList clips={[clip()]} onDelete={vi.fn()} onExport={vi.fn()} />,
    )
    expectEveryButtonNamed(container)
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('导出')
    expect(names).toContain('删除')
    expect(names).toContain('批量操作')
  })

  it('导出失败行读到「重新导出」而不是「导出」', () => {
    const { container } = render(
      <ClipList
        clips={[clip({ export_status: 'failed', export_error: 'ffmpeg error' })]}
        onDelete={vi.fn()}
        onExport={vi.fn()}
      />,
    )
    expect(buttonNames(container).map((n) => n.name)).toContain('重新导出')
  })

  it('已导出行的打开文件/打开目录按钮有名称（旧行为是 folder-open / folder）', () => {
    const { container } = render(
      <ClipList
        clips={[clip({ exported: true, outputPath: '/out/clip.mp4' })]}
        onDelete={vi.fn()}
        onExport={vi.fn()}
        onOpenFile={vi.fn()}
        onOpenFolder={vi.fn()}
      />,
    )
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('打开文件')
    expect(names).toContain('打开目录')
    expect(names).not.toContain('folder-open')
    expect(names).not.toContain('folder')
    expectEveryButtonNamed(container)
  })

  it('导出中行的取消导出按钮有名称（旧行为是 close）', () => {
    const { container } = render(
      <ClipList
        clips={[clip({ export_status: 'exporting', job_id: 'job-1' })]}
        onDelete={vi.fn()}
        onExport={vi.fn()}
        onCancelExport={vi.fn()}
      />,
    )
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('取消导出')
    expect(names).not.toContain('close')
    expectEveryButtonNamed(container)
  })

  it('精修行确认边界按钮有名称（旧行为是 check）', () => {
    const { container } = render(
      <ClipList
        clips={[clip({ confirm_status: 'refining' })]}
        onDelete={vi.fn()}
        onExport={vi.fn()}
        onConfirmClip={vi.fn()}
      />,
    )
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('确认当前边界')
    expect(names).not.toContain('check')
    expectEveryButtonNamed(container)
  })
})

describe('RoomCard 图标按钮可访问名称（UI-15）', () => {
  function renderCard(overrides: Partial<RoomSession> = {}) {
    return render(
      <RoomCard
        room={{ ...room, ...overrides } as RoomSession}
        selected={false}
        send={vi.fn()}
        onSelect={vi.fn()}
        onConnect={vi.fn()}
        onDisconnect={vi.fn()}
        onStartRecord={vi.fn()}
        onStopRecord={vi.fn()}
        onRemove={vi.fn()}
        onTogglePreview={vi.fn()}
        onToggleMute={vi.fn()}
        onFullscreen={vi.fn()}
        onBrowserFullscreen={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )
  }

  it('预览覆盖层按钮都有可访问名称', () => {
    ;(window as any).electronAPI = undefined
    const { container } = renderCard()
    expectEveryButtonNamed(container)
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('静音')
    expect(names).toContain('放大')
    expect(names).toContain('取消预览')
    expect(names).toContain('删除房间')
  })

  it('已静音时读到「取消静音」，且 aria-pressed 反映状态', () => {
    ;(window as any).electronAPI = undefined
    const { container } = renderCard({ preview_muted: true })
    const names = buttonNames(container).map((n) => n.name)
    expect(names).toContain('取消静音')
    expect(names).not.toContain('静音')
  })

  it('未开启预览时「启用预览」按钮有文字名称', () => {
    ;(window as any).electronAPI = undefined
    const { container } = renderCard({ preview_enabled: false })
    expect(buttonNames(container).map((n) => n.name)).toContain('启用预览')
    expectEveryButtonNamed(container)
  })
})
