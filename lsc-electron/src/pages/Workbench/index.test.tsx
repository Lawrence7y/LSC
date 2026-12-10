import { describe, expect, it, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

// ─── Mock 重依赖 hooks / 服务 ────────────────────────────────────────

// 捕获 useWebSocket().on 注册的后端推送处理器：timeline_updated 等广播需要主动触发。
const wsMock = vi.hoisted(() => ({
  handlers: new Map<string, (data: any) => void>(),
}))
// 捕获 ControlBar 收到的回调：直接驱动 handleControlAddClip 等真实交互。
const controlBarMock = vi.hoisted(() => ({
  props: null as Record<string, any> | null,
}))

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({
    isConnected: true,
    connectionStatus: 'connected',
    send: vi.fn(),
    on: (event: string, handler: (data: any) => void) => {
      wsMock.handlers.set(event, handler)
      return () => {
        wsMock.handlers.delete(event)
      }
    },
    reconnect: vi.fn(),
  }),
  wsClient: { on: vi.fn(() => () => {}), send: vi.fn() },
}))

vi.mock('@/hooks/useExportProgressListeners', () => ({
  useExportProgressListeners: vi.fn(),
}))

vi.mock('@/hooks/usePlayheadSampling', () => ({
  usePlayheadSampling: vi.fn(),
}))

vi.mock('@/hooks/useRoomActions', () => ({
  useRoomActions: () => ({
    handleToggleMute: vi.fn(),
    handleStartRecord: vi.fn(),
    handleStopRecord: vi.fn(),
    requestStopRecord: vi.fn(),
    handleTogglePreview: vi.fn(),
    handleFullscreen: vi.fn(),
    handleCollapse: vi.fn(),
    handleRemove: vi.fn(),
    handleConnect: vi.fn(),
    handleDisconnect: vi.fn(),
  }),
}))

vi.mock('@/hooks/useKeyboardShortcuts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useKeyboardShortcuts')>()
  return {
    ...actual,
    useKeyboardShortcuts: vi.fn(),
  }
})

vi.mock('@/hooks/useTimelineViewModel', () => ({
  useTimelineViewModel: () => null,
}))

vi.mock('@/hooks/useAddRoom', () => ({
  useAddRoom: () => ({
    url: '',
    setUrl: vi.fn(),
    loading: false,
    roomUrlValidation: { status: 'idle', message: '' },
    setRoomUrlValidation: vi.fn(),
    handleAddRoom: vi.fn(),
  }),
}))

vi.mock('@/hooks/useClipDelete', () => ({
  useClipDelete: () => ({ handleDeleteClip: vi.fn() }),
}))

vi.mock('@/utils/wsRequest', () => ({
  sendRequest: vi.fn(() => Promise.resolve({ success: true })),
}))

vi.mock('@/utils/previewAudioAligner', () => ({
  getAligner: vi.fn(() => null),
}))

vi.mock('@/utils/playheadStore', () => ({
  writePlayhead: vi.fn(),
  writeDisplayPlayhead: vi.fn(),
  subscribeDisplayPlayhead: vi.fn(() => () => {}),
  removePlayhead: vi.fn(),
}))

vi.mock('@/utils/toastBatch', () => ({
  scheduleBatchedToast: vi.fn(),
}))

// ─── Mock 子组件（隔离渲染，仅验证 Workbench 骨架） ──────────────────

vi.mock('./components/RoomCard', () => ({
  RoomCard: ({ room }: { room: { room_id: string; streamer_name: string } }) => (
    <div data-testid={`room-card-${room.room_id}`}>{room.streamer_name}</div>
  ),
}))

vi.mock('./components/ControlBar', () => ({
  ControlBar: (props: Record<string, any>) => {
    controlBarMock.props = props
    return <div data-testid="control-bar" />
  },
}))

vi.mock('./components/Onboarding', () => ({
  Onboarding: () => null,
}))

vi.mock('./components/RefreshButton', () => ({
  RefreshButton: () => <button data-testid="refresh-btn" />,
}))

vi.mock('@/components/AnalysisProgress', () => ({
  AnalysisProgress: () => <div data-testid="analysis-progress" />,
}))

vi.mock('@/components/RecordingSpecSelector', () => ({
  RecordingSpecSelector: () => <div data-testid="recording-spec" />,
  recordingSpecFromSettings: vi.fn(() => ({
    encoder: 'h264_nvenc',
    crf: 23,
    param_mode: 'crf',
    bitrate: '8000',
    bitrate_unit: 'kbps',
    quality: 'medium',
    resolution: '1920:1080',
    framerate: '30',
    audio_codec: 'aac',
    audio_bitrate: '128k',
  })),
}))

// ─── 测试 ────────────────────────────────────────────────────────────

import Workbench, { reconcileContinuousListedClips } from './index'
import { useAppStore } from '@/store/appStore'
import { sendRequest } from '@/utils/wsRequest'
import type { RoomSession, ClipSegment, TimelineContext } from '@/types'

describe('持续分析切片快照', () => {
  it('重连后补齐并按 room_id + round_key 更新，不产生重复条目', () => {
    const snapshot = [{
      clip_id: 'room-1_330_720',
      room_id: 'room-1',
      start: 33,
      end: 72,
      label: 'R01',
      round_key: 'round-000003',
      confirm_status: 'audio_pending' as const,
      export_deferred: true,
    }]

    const restored = reconcileContinuousListedClips([], snapshot)
    const updated = reconcileContinuousListedClips(restored, [{
      ...snapshot[0],
      clip_id: 'room-1_335_718',
      start: 33.5,
      end: 71.8,
    }])

    expect(restored).toHaveLength(1)
    expect(updated).toHaveLength(1)
    expect(updated[0]).toMatchObject({
      clip_id: 'room-1_335_718',
      start: 33.5,
      end: 71.8,
      confirm_status: 'audio_pending',
      export_status: 'pending',
    })
  })
})

function makeRoom(overrides: Partial<RoomSession> = {}): RoomSession {
  return {
    room_id: 'room-1',
    room_url: 'https://live.example.com/123',
    platform: 'huya',
    platform_name: '虎牙',
    streamer_name: '测试主播',
    stream_title: '测试直播',
    is_connecting: false,
    is_connected: true,
    is_recording: false,
    record_output_path: '',
    record_started_at: null,
    record_size_mb: 0,
    last_error: '',
    preview_enabled: true,
    preview_paused: false,
    preview_muted: true,
    stream_url: 'https://cdn.example.com/live.flv',
    mark_in: null,
    mark_out: null,
    ...overrides,
  }
}

function makeClip(overrides: Partial<ClipSegment> = {}): ClipSegment {
  return {
    start: 100,
    end: 130,
    label: '回合 1',
    room_id: 'room-1',
    clip_id: 'clip-001',
    confirm_status: 'user_confirmed',
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  wsMock.handlers.clear()
  controlBarMock.props = null
  try {
    localStorage.removeItem('lsc.wantAnalysisDraft')
  } catch {
    /* ignore */
  }
  useAppStore.setState({
    rooms: [],
    clips: [],
    selectedRoomId: null,
    connectionStatus: 'connected',
    timelineContext: null,
    timelineInvalidated: false,
    continuousAnalysisStatus: null,
    settingsDrawerOpen: false,
    previewDegradationBanner: null,
    uiState: {},
  })
  ;(window as any).electronAPI = undefined
  ;(window as any).__msePlayers = undefined
})

describe('Workbench 渲染', () => {
  it('渲染工作台标题与工具栏', () => {
    render(<Workbench />)
    expect(screen.getByText('多房间工作台')).toBeTruthy()
  })

  it('无房间时显示空态引导', () => {
    render(<Workbench />)
    expect(screen.getByText('暂无房间 · 在上方粘贴直播间链接开始')).toBeTruthy()
  })

  it('有房间时渲染 RoomCard', () => {
    useAppStore.setState({ rooms: [makeRoom()], selectedRoomId: 'room-1' })
    render(<Workbench />)
    expect(screen.getByTestId('room-card-room-1')).toBeTruthy()
    expect(screen.getByText('测试主播')).toBeTruthy()
  })

  it('多房间时全部渲染', () => {
    useAppStore.setState({
      rooms: [makeRoom(), makeRoom({ room_id: 'room-2', streamer_name: '主播B' })],
      selectedRoomId: 'room-1',
    })
    render(<Workbench />)
    expect(screen.getByTestId('room-card-room-1')).toBeTruthy()
    expect(screen.getByTestId('room-card-room-2')).toBeTruthy()
  })

  it('切片列表区域渲染切片数据', () => {
    useAppStore.setState({
      rooms: [makeRoom()],
      clips: [makeClip()],
      selectedRoomId: 'room-1',
    })
    render(<Workbench />)
    expect(screen.getByText('回合 1')).toBeTruthy()
    expect(screen.getByText('切片列表')).toBeTruthy()
  })

  it('WebSocket 断开时不渲染错误 Alert（2 秒防抖内）', () => {
    useAppStore.setState({ connectionStatus: 'disconnected' })
    render(<Workbench />)
    // 防抖 2 秒内不应出现断连提示
    expect(screen.queryByText(/WebSocket 连接断开/)).toBeNull()
  })
it('仅停止分析（immediate idle）后自动触发剪映草稿', async () => {
    localStorage.setItem('lsc.wantAnalysisDraft', '1')
    useAppStore.setState({
      rooms: [makeRoom({ room_id: 'room-1' })],
      clips: [makeClip({
        room_id: 'room-1',
        clip_id: 'clip-001',
        round_key: 'round-1',
        confirm_status: 'user_confirmed',
      })],
      continuousAnalysisStatus: {
        running: false,
        phase: 'idle',
        status: 'idle',
        room_id: 'room-1',
        target_room_ids: ['room-1'],
        finalization_state: 'idle',
        coverage_complete: false,
        audit_delivery_gap: 0,
        pending_queue_depth: 0,
      },
    })
    render(<Workbench />)

    await waitFor(() => {
      expect(sendRequest).toHaveBeenCalledWith(
        expect.anything(),
        'generate_jianying_draft',
        expect.objectContaining({
          clips: expect.arrayContaining([
            expect.objectContaining({ clip_id: 'clip-001' }),
          ]),
        }),
        120000,
      )
    })
  })
})

// ─── BUG-03 / UI-04：切片就绪状态推送与本地预检移除 ──────────────────

function makeTimelineContext(clipReady: boolean, recordingId = ''): TimelineContext {
  return {
    timeline_id: 'tl-1',
    reference_room_id: 'room-1',
    preview_ready: true,
    clip_ready: clipReady,
    created_at: 100,
    room_snapshots: {
      'room-1': {
        preview_epoch_id: 'epoch-1',
        recording_id: recordingId,
        preview_to_common_delta: 0,
        recording_to_common_delta: 100,
        align_confidence: 0.9,
        media_start_mono: 100,
      },
    },
  }
}

/** 公共轴已就绪、控制栏可添加切片的场景；clip_ready 模拟前端缓存的旧值。 */
function seedCommonAxisScenario(clipReady: boolean) {
  useAppStore.setState({
    rooms: [makeRoom({ mark_in: 10, mark_out: 20, record_output_path: '/tmp/room-1.mp4' })],
    selectedRoomId: 'room-1',
    timelineContext: makeTimelineContext(clipReady, clipReady ? 'rec-1' : ''),
  })
}

describe('切片就绪状态推送（BUG-03 / UI-04）', () => {
  it('收到 timeline_updated 后 store 的 clip_ready 变为 true，添加切片不再被本地预检拦下', async () => {
    seedCommonAxisScenario(false)
    render(<Workbench />)

    const handler = wsMock.handlers.get('timeline_updated')
    expect(handler, '前端必须订阅 timeline_updated').toBeTruthy()

    // 后端在录制就绪后推送最新上下文（clip_ready False → True）；payload 与 timeline_ready 同构
    await act(async () => {
      handler!({ timeline: makeTimelineContext(true, 'rec-1') })
    })
    expect(useAppStore.getState().timelineContext?.clip_ready).toBe(true)

    vi.mocked(sendRequest).mockResolvedValueOnce({
      success: true,
      clips: [{ clip_id: 'clip-1', room_id: 'room-1', common_start: 10, common_end: 20 }],
    })
    await act(async () => {
      await controlBarMock.props!.onAddClip()
    })

    expect(sendRequest).toHaveBeenCalledWith(
      expect.anything(),
      'create_clip_snapshot',
      expect.objectContaining({ timeline_id: 'tl-1', target_room_ids: ['room-1'] }),
    )
  })

  it('后端返回 CLIP_NOT_READY 时展示 UI-04 可操作提示，并给出重新对齐入口', async () => {
    // 缓存仍是旧的 clip_ready=false：旧实现在本地直接 return，根本不会发请求
    seedCommonAxisScenario(false)
    vi.mocked(sendRequest).mockResolvedValueOnce({ success: false, error: 'CLIP_NOT_READY' })
    render(<Workbench />)

    await act(async () => {
      await controlBarMock.props!.onAddClip()
    })

    // 关键回归点：请求已发出（旧实现被本地预检拦在这里之前）
    expect(sendRequest).toHaveBeenCalledWith(
      expect.anything(),
      'create_clip_snapshot',
      expect.objectContaining({ timeline_id: 'tl-1' }),
    )

    const text = await screen.findByText('录制尚未就绪，请稍候或点击重新对齐')
    const notice = text.closest('.ant-message-notice-content')
    expect(notice).toBeTruthy()
    const entry = within(notice as HTMLElement).getByRole('button', { name: '一键对齐' })

    // 入口真的接进了「一键对齐」流程：测试环境无 MSE 播放器注册表，流程自身拦截并留日志
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      await act(async () => {
        fireEvent.click(entry)
      })
      expect(warnSpy).toHaveBeenCalledWith(
        '[Workbench] 一键对齐被拦截：window.__msePlayers 注册表不存在',
      )
    } finally {
      warnSpy.mockRestore()
    }
  })
})
