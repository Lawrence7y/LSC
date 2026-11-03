import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render } from '@testing-library/react'

/**
 * BUG-03 前端守卫：`timeline_updated` 必须覆盖缓存的 TimelineContext。
 *
 * 背景：录制开始后后端会就地更新 `clip_ready`，但此前只广播 `timeline_invalidated`。
 * 前端于是永远拿着「对齐那一刻」缓存的 `clip_ready=false`，在
 * `handleControlAddClip` 里用本地预检把请求拦下来（提示「请确认各房间正在录制」，
 * 而各房间实际都在录制），用户必须重新对齐一次才能加切片。
 *
 * 这条守卫锁两件事：
 * 1. 收到 `timeline_updated` 后 store 里的 clip_ready 变成新值；
 * 2. 该消息**不清空**对齐状态（不做成 invalidated 的语义），且不同 timeline 的
 *    陈旧更新不会覆盖当前上下文。
 */

// ─── 捕获 on() 注册的 handler，供测试直接驱动 ──────────────────────
const handlers = new Map<string, (data: unknown) => void>()
const unsubscribers: Array<() => void> = []

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({
    isConnected: true,
    connectionStatus: 'connected',
    send: vi.fn(),
    on: vi.fn((event: string, fn: (data: unknown) => void) => {
      handlers.set(event, fn)
      const unsub = () => handlers.delete(event)
      unsubscribers.push(unsub)
      return unsub
    }),
    reconnect: vi.fn(),
  }),
  wsClient: { on: vi.fn(() => () => {}), send: vi.fn() },
}))

vi.mock('@/hooks/useExportProgressListeners', () => ({ useExportProgressListeners: vi.fn() }))
vi.mock('@/hooks/usePlayheadSampling', () => ({ usePlayheadSampling: vi.fn() }))
vi.mock('@/hooks/useRoomActions', () => ({
  useRoomActions: () => ({
    handleToggleMute: vi.fn(), handleStartRecord: vi.fn(), handleStopRecord: vi.fn(),
    requestStopRecord: vi.fn(), handleTogglePreview: vi.fn(), handleFullscreen: vi.fn(),
    handleCollapse: vi.fn(), handleRemove: vi.fn(), handleConnect: vi.fn(), handleDisconnect: vi.fn(),
  }),
}))
vi.mock('@/hooks/useKeyboardShortcuts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useKeyboardShortcuts')>()
  return { ...actual, useKeyboardShortcuts: vi.fn() }
})
vi.mock('@/hooks/useTimelineViewModel', () => ({ useTimelineViewModel: () => null }))
vi.mock('@/hooks/useAddRoom', () => ({
  useAddRoom: () => ({
    url: '', setUrl: vi.fn(), loading: false,
    roomUrlValidation: { status: 'idle', message: '' },
    setRoomUrlValidation: vi.fn(), handleAddRoom: vi.fn(),
  }),
}))
vi.mock('@/hooks/useClipDelete', () => ({ useClipDelete: () => ({ handleDeleteClip: vi.fn() }) }))
vi.mock('@/utils/wsRequest', () => ({ sendRequest: vi.fn(() => Promise.resolve({ success: true })) }))
vi.mock('@/utils/previewAudioAligner', () => ({ getAligner: vi.fn(() => null) }))
vi.mock('@/utils/playheadStore', () => ({
  writePlayhead: vi.fn(), writeDisplayPlayhead: vi.fn(),
  subscribeDisplayPlayhead: vi.fn(() => () => {}), removePlayhead: vi.fn(),
}))
vi.mock('@/utils/toastBatch', () => ({ scheduleBatchedToast: vi.fn() }))
vi.mock('./components/RoomCard', () => ({ RoomCard: () => <div /> }))
vi.mock('./components/ControlBar', () => ({ ControlBar: () => <div /> }))
vi.mock('./components/Onboarding', () => ({ Onboarding: () => null }))
vi.mock('./components/RefreshButton', () => ({ RefreshButton: () => <button /> }))
vi.mock('@/components/AnalysisProgress', () => ({ AnalysisProgress: () => <div /> }))
vi.mock('@/components/RecordingSpecSelector', () => ({
  RecordingSpecSelector: () => <div />,
  recordingSpecFromSettings: vi.fn(() => ({})),
}))

import Workbench from './index'
import { useAppStore } from '@/store/appStore'

function makeTimeline(timelineId: string, clipReady: boolean) {
  return {
    timeline_id: timelineId,
    reference_room_id: 'room-1',
    preview_ready: true,
    clip_ready: clipReady,
    created_at: 0,
    room_snapshots: {
      'room-1': {
        room_id: 'room-1',
        preview_epoch_id: 'e1',
        recording_id: clipReady ? 'rec-1' : '',
        preview_to_common_delta: 0,
        recording_to_common_delta: 0,
        align_confidence: 0.9,
        media_start_mono: 0,
      },
    },
  }
}

describe('BUG-03 timeline_updated', () => {
  beforeEach(() => {
    useAppStore.setState({
      rooms: [],
      clips: [],
      timelineContext: null as never,
      timelineInvalidated: false,
    })
  })

  it('收到 timeline_updated 后 clip_ready 被刷新为后端的新值', () => {
    render(<Workbench />)

    // 先进入「已对齐但未录制」状态
    const ctx = makeTimeline('tl-1', false)
    useAppStore.setState({ timelineContext: ctx as never, timelineInvalidated: false })

    const onUpdated = handlers.get('timeline_updated')
    expect(onUpdated, 'timeline_updated 必须被订阅').toBeTruthy()

    onUpdated!({ timeline: makeTimeline('tl-1', true), reason: 'clip_ready:True' })

    const st = useAppStore.getState()
    expect(st.timelineContext?.clip_ready).toBe(true)
    // 关键：这**不是**失效，公共轴仍然可用
    expect(st.timelineInvalidated).toBe(false)
  })

  it('不同 timeline_id 的陈旧更新不得覆盖当前上下文', () => {
    render(<Workbench />)

    useAppStore.setState({
      timelineContext: makeTimeline('tl-new', false) as never,
      timelineInvalidated: false,
    })

    handlers.get('timeline_updated')!({
      timeline: makeTimeline('tl-old', true),
      reason: 'clip_ready:True',
    })

    const st = useAppStore.getState()
    expect(st.timelineContext?.timeline_id).toBe('tl-new')
    expect(st.timelineContext?.clip_ready).toBe(false)
  })

  it('timeline_invalidated 仍然清空上下文（两种消息语义不能混用）', () => {
    render(<Workbench />)

    useAppStore.setState({
      timelineContext: makeTimeline('tl-1', true) as never,
      timelineInvalidated: false,
    })

    handlers.get('timeline_invalidated')!({ timeline_id: 'tl-1', reason: 'preview_epoch_change' })

    const st = useAppStore.getState()
    expect(st.timelineContext).toBeNull()
    expect(st.timelineInvalidated).toBe(true)
  })
})
