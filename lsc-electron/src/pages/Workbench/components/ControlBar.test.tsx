import { describe, expect, it, vi } from 'vitest'
import { render } from '@testing-library/react'
import { ControlBar } from './ControlBar'
import type { RoomSession, ClipSegment } from '@/types'

const dummyRoom: RoomSession = {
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
  mark_in: null,
  mark_out: null,
  record_size_mb: 0,
  last_error: '',
  preview_muted: false,
  stream_url: '',
  content_offset: 0,
}

const dummyClips: ClipSegment[] = [
  {
    room_id: 'r1',
    start: 10,
    end: 20,
    label: 'AI Clip 1',
    is_ai_highlight: true,
    confirm_status: 'pending',
  },
]

describe('ControlBar AI色带与时间线上方提示', () => {
  it('未对齐时不再显示「AI色带暂不上时间线」标签条', () => {
    const { container } = render(
      <ControlBar
        room={dummyRoom}
        clips={dummyClips}
        alignStatus="invalidated"
        onSeek={vi.fn()}
        onPlayPause={vi.fn()}
        onSeekBack={vi.fn()}
        onSeekFwd={vi.fn()}
        onMarkIn={vi.fn()}
        onMarkOut={vi.fn()}
        onAddClip={vi.fn()}
      />
    )

    // 验证：不会渲染任何带有「暂不上时间线」或「暂停显示」文案的标签
    expect(container.textContent).not.toContain('暂不上时间线')
    expect(container.textContent).not.toContain('暂停显示')
    expect(container.querySelector('.control-bar__meta-row')).toBeNull()
  })

  it('多选房间时正常展示多选提示', () => {
    const { container } = render(
      <ControlBar
        room={dummyRoom}
        multiSelectCount={3}
        alignStatus="ready"
        onSeek={vi.fn()}
        onPlayPause={vi.fn()}
        onSeekBack={vi.fn()}
        onSeekFwd={vi.fn()}
        onMarkIn={vi.fn()}
        onMarkOut={vi.fn()}
        onAddClip={vi.fn()}
      />
    )

    expect(container.querySelector('.control-bar__meta-row')).toBeTruthy()
    expect(container.textContent).toContain('3 房间 · 全局控制')
  })

  it('正在录制当前房间时，时间轴徽章正确显示为录制轴且具有 recording 类', () => {
    const recordingRoom = {
      ...dummyRoom,
      is_recording: true,
      record_started_at: new Date().toISOString(),
    }
    const { container } = render(
      <ControlBar
        room={recordingRoom}
        multiSelectCount={0}
        alignStatus="local"
        onSeek={vi.fn()}
        onPlayPause={vi.fn()}
        onSeekBack={vi.fn()}
        onSeekFwd={vi.fn()}
        onMarkIn={vi.fn()}
        onMarkOut={vi.fn()}
        onAddClip={vi.fn()}
      />
    )

    const badge = container.querySelector('.control-bar__align-badge')
    expect(badge).toBeTruthy()
    expect(badge?.textContent).toBe('录制轴')
    expect(badge?.className).toContain('control-bar__align-badge--recording')
  })
})

// ─── UI-07：中央时钟加语义标签 ──────────────────────────────────────
//
// 中央那块等宽大字时间码此前没有任何标签，用户会把它当成「播放头位置」。
// 它实际有两种口径：录制中贴直播沿 = 已录墙钟时长；其余 = 当前播放位置。
// 标签必须跟着口径走 —— 在预览轴上写「已录」等于新造一个谎。

describe('ControlBar 中央时钟语义标签（UI-07）', () => {
  const baseProps = {
    onSeek: vi.fn(),
    onPlayPause: vi.fn(),
    onSeekBack: vi.fn(),
    onSeekFwd: vi.fn(),
    onMarkIn: vi.fn(),
    onMarkOut: vi.fn(),
    onAddClip: vi.fn(),
  }

  it('录制中且跟随直播沿：标签是「已录」', () => {
    const recordingRoom = {
      ...dummyRoom,
      is_recording: true,
      record_started_at: new Date(Date.now() - 30_000).toISOString(),
    }
    const { container } = render(
      <ControlBar {...baseProps} room={recordingRoom} followLive alignStatus="local" />,
    )
    expect(container.querySelector('.control-bar__clock-label')?.textContent).toBe('已录')
  })

  it('非录制（纯预览）：标签是「播放位置」，不能谎称「已录」', () => {
    const { container } = render(
      <ControlBar {...baseProps} room={dummyRoom} followLive alignStatus="local" />,
    )
    expect(container.querySelector('.control-bar__clock-label')?.textContent).toBe('播放位置')
  })

  it('录制中但用户在回看（followLive=false）：标签退回「播放位置」', () => {
    const recordingRoom = {
      ...dummyRoom,
      is_recording: true,
      record_started_at: new Date(Date.now() - 30_000).toISOString(),
    }
    const { container } = render(
      <ControlBar {...baseProps} room={recordingRoom} followLive={false} alignStatus="local" />,
    )
    expect(container.querySelector('.control-bar__clock-label')?.textContent).toBe('播放位置')
  })

  it('标签不覆盖时钟文案：时钟仍由 rAF 直写 DOM（兄弟节点，不是同一元素）', () => {
    const { container } = render(
      <ControlBar {...baseProps} room={dummyRoom} followLive alignStatus="local" />,
    )
    const label = container.querySelector('.control-bar__clock-label')
    expect(label).toBeTruthy()
    // 时钟 span 与标签是兄弟：写进同一个节点会被每帧 textContent 覆盖掉
    expect(label?.children.length).toBe(0)
    expect(label?.nextElementSibling?.tagName.toLowerCase()).toBe('span')
  })
})
