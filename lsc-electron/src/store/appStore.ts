import { create } from 'zustand'
import { RoomSession, ClipSegment, RecordSettings, AppSettings, DependencyStatus, SystemStats, TimelineContext, ContinuousAnalysisStatus } from '@/types'

export type ConnectionStatus = 'connected' | 'connecting' | 'disconnected' | 'reconnect_failed'

/** 前端切片列表上限（与 ClipList 的虚拟列表口径一致）；超出则挤掉最旧一条。 */
const CLIP_LIST_LIMIT = 200

export interface PreviewDegradationInfo {
  width: number
  height: number
  fps?: number
  reason?: string
}

export interface PreviewDegradationBanner {
  width: number
  height: number
  fps?: number
  reason?: string
}

// 前端 UI 状态（后端不感知，rooms_updated 不会覆盖）
interface RoomUIState {
  preview_phase?: RoomSession['preview_phase']
  mse_error?: string
  mse_reconnecting?: { attempt: number; maxAttempts: number }
  preview_frame_data?: string
  /**
   * 回看通道（方案 A）：**前端本地权威**，后端不感知、无会话/epoch。
   * 'review' 表示预览画面来自本地录制文件（LocalFileMseSource → MSE）。
   */
  preview_channel?: 'live' | 'review'
  /** 回看来源文件绝对路径（录制中优先 .dvr.mp4 镜像，否则录制文件本身） */
  review_path?: string
  /** 回看目标位置（录制轴秒） */
  review_seek_sec?: number
  /** 回看源首帧在录制轴上的偏移（秒，可为负）；未探测到时为 null，禁止默认当 0 截断语义 */
  review_offset_sec?: number | null
  /** 回看通道首帧是否已到达（预热切换：未到达前不隐藏 live 画面） */
  review_feeding?: boolean
  /** 回看通道错误文案 */
  review_error?: string
}

interface AppState {
  rooms: RoomSession[]
  /** rooms 的 O(1) 索引镜像（room_id -> RoomSession），由所有 room 变更 action 同步维护 */
  roomsById: Record<string, RoomSession>
  selectedRoomId: string | null
  clips: ClipSegment[]
  settings: RecordSettings
  appSettings: AppSettings
  connectionStatus: ConnectionStatus
  backendUnresponsive: boolean
  systemStats: SystemStats | null
  dependencyStatus: DependencyStatus | null
  timelineContext: TimelineContext | null
  timelineInvalidated: boolean
  continuousAnalysisStatus: ContinuousAnalysisStatus | null
  settingsDrawerOpen: boolean
  previewDegradationBanner: PreviewDegradationBanner | null
  /**
   * 切片列表上限挤出计数：addClip 超过上限时会把最旧的切片从列表移除。
   * 不记录的话切片会在用户眼皮底下安静消失（列表只是变短）。
   */
  evictedClipCount: number
  uiState: Record<string, RoomUIState>  // 前端 UI 状态，按 room_id 索引
  // P2-4: 房间分组功能
  roomGroups: Record<string, string[]>  // groupName -> roomIds
  roomGroupOrder: string[]  // 分组顺序
}

interface AppActions {
  setRooms: (rooms: RoomSession[]) => void
  addRoom: (room: RoomSession) => void
  removeRoom: (roomId: string) => void
  /** 只清房间的 uiState 条目（房间已从整表消失时的长跑卫生，不动 rooms/selection）。 */
  dropRoomUiState: (roomId: string) => void
  updateRoom: (roomId: string, updates: Partial<RoomSession>) => void
  updateRoomIncremental: (roomId: string, roomData: RoomSession) => void
  setSelectedRoomId: (roomId: string | null) => void
  setClips: (clips: ClipSegment[]) => void
  addClip: (clip: ClipSegment) => void
  /** 清零「已被上限挤掉的切片数」（Workbench 弹过一次提示后调用） */
  clearEvictedClipCount: () => void
  setSettings: (settings: Partial<RecordSettings>) => void
  setAppSettings: (s: Partial<AppSettings>) => void
  setConnectionStatus: (status: ConnectionStatus) => void
  setBackendUnresponsive: (v: boolean) => void
  setSystemStats: (stats: SystemStats | null) => void
  setDependencyStatus: (status: DependencyStatus | null) => void
  setTimelineContext: (ctx: TimelineContext | null) => void
  setTimelineInvalidated: (invalidated: boolean) => void
  setContinuousAnalysisStatus: (status: ContinuousAnalysisStatus | null) => void
  // P2-4: 房间分组功能
  setRoomGroups: (groups: Record<string, string[]>) => void
  setRoomGroupOrder: (order: string[]) => void
  assignRoomToGroup: (roomId: string, groupName: string) => void
  setSettingsDrawerOpen: (open: boolean) => void
  setPreviewDegradationBanner: (info: PreviewDegradationInfo | null) => void
  dismissPreviewDegradationBanner: () => void
  /** 进入本地文件回看通道（方案 A）。path = 回看来源文件。 */
  enterReview: (roomId: string, payload: { path: string; seekSec: number; offsetSec?: number }) => void
  /** 退出回看通道，回到直播。 */
  exitReview: (roomId: string) => void
  /** 回看通道首帧到达状态 */
  setReviewFeeding: (roomId: string, feeding: boolean) => void
  /** 回看通道错误 */
  setReviewError: (roomId: string, error?: string) => void
  /** 回看源首帧偏移（读取器索引建立后回填） */
  setReviewOffset: (roomId: string, offsetSec: number) => void
}

const defaultSettings: RecordSettings = {
  output_dir: '~/LSC/output',
  encoder: 'copy',
  crf: 23,
  param_mode: 'CRF 质量',
  bitrate: '8000',
  bitrate_unit: 'kbps',
  quality: '原画',
  resolution: '原画',
  framerate: '原画',
  audio_codec: 'AAC 128k',
  audio_bitrate: '128k',
  preview_quality: '高清',
  timeline_replay_seconds: 300,
  preset: 'medium',
  ocr_accel: 'dml',
  export_max_concurrent: 2,
  jianying_draft_dir: '',
}

const defaultAppSettings: AppSettings = {
  theme: 'dark',
  language: 'zh-CN',
  autoLaunch: false,
  minimizeToTray: false,
  default_export_preset: 'douyin_vertical',
  workbenchViewMode: 'compact',
  autoAlignOnLive: true,
  defaultMuteAll: true,
}

/** RoomSession 全部字段的静态键表（与 src/types/index.ts RoomSession 一一对应，禁动态 Object.keys 分配）。 */
const ROOM_KEYS = [
  'room_id', 'room_url', 'platform', 'platform_name', 'canonical_room_id', 'streamer_name', 'streamer',
  'stream_title', 'title', 'is_connecting', 'is_connected', 'is_recording', 'is_recording_starting',
  'is_recording_queued', 'recording_queue_position', 'is_reconnecting', 'record_output_path',
  'dvr_output_path', 'record_manifest_path', 'record_started_at', 'record_size_mb', 'last_error',
  'preview_enabled', 'preview_paused', 'preview_muted', 'stream_url', 'mark_in', 'mark_out',
  'mark_in_wallclock', 'mark_out_wallclock', 'recording_start_mono', 'recording_media_start_mono',
  'recording_to_preview_delta', 'preview_clock_epoch_id', 'recording_id', 'preview_latency',
  'content_offset', 'preview_frame_data', 'mse_error', 'mse_reconnecting', 'preview_phase',
  'preview_mode', 'preview_review_start_sec', 'preview_epoch_id', 'is_live', 'preview_quality',
  'category', 'align_group_id', 'pipeline_health',
] as const

const HEALTH_KEYS = [
  'schema_version', 'platform_id', 'pipeline_mode', 'platform', 'support_level',
  'connection_policy', 'credential_status', 'credential_kinds', 'resolver',
  'ingest', 'recording', 'preview', 'error', 'failure_kind', 'lease_id', 'candidate_id',
  'quality_id', 'protocol', 'cdn_id', 'lease_expires_at', 'lease_refresh_at',
  'manifest_path', 'generation', 'upstream_generation', 'recovery_attempt', 'max_recovery_attempts',
  'resources', 'updated_at',
] as const

function healthEqual(
  l: Record<string, unknown> | undefined,
  r: Record<string, unknown> | undefined,
): boolean {
  if (l === r) return true
  if (!l || !r) return false
  for (let i = 0; i < HEALTH_KEYS.length; i += 1) {
    const k = HEALTH_KEYS[i]
    const lv = l[k]
    const rv = r[k]
    if (lv === rv) continue
    if (k === 'credential_kinds' || k === 'resources') {
      if (JSON.stringify(lv) !== JSON.stringify(rv)) return false
    } else {
      return false
    }
  }
  return true
}

/** rooms_updated 浅比较：字段全同则跳过 set，避免无意义整树替换（静态键循环，零键数组分配）。 */
export function roomsShallowEqual(a: RoomSession[], b: RoomSession[]): boolean {
  if (a === b) return true
  if (!a || !b || a.length !== b.length) return false
  for (let i = 0; i < a.length; i += 1) {
    const left = a[i] as unknown as Record<string, unknown>
    const right = b[i] as unknown as Record<string, unknown>
    if (left === right) continue
    for (let j = 0; j < ROOM_KEYS.length; j += 1) {
      const key = ROOM_KEYS[j]
      if (key === 'pipeline_health') {
        if (!healthEqual(
          left.pipeline_health as Record<string, unknown> | undefined,
          right.pipeline_health as Record<string, unknown> | undefined,
        )) return false
        continue
      }
      if (left[key] !== right[key]) return false
    }
  }
  return true
}

function buildRoomsById(rooms: RoomSession[]): Record<string, RoomSession> {
  const map: Record<string, RoomSession> = Object.create(null)
  for (const room of rooms) map[room.room_id] = room
  return map
}


export const useAppStore = create<AppState & AppActions>((set) => ({
  rooms: [],
  roomsById: {},
  selectedRoomId: null,
  clips: [],
  settings: defaultSettings,
  appSettings: defaultAppSettings,
  connectionStatus: 'disconnected',
  backendUnresponsive: false,
  systemStats: null,
  dependencyStatus: null,
  timelineContext: null,
  uiState: {},
  timelineInvalidated: false,
  continuousAnalysisStatus: null,
  settingsDrawerOpen: false,
  previewDegradationBanner: null,
  evictedClipCount: 0,
  roomGroups: {},  // P2-4: 房间分组
  roomGroupOrder: [],  // P2-4: 分组顺序

  setRooms: (rooms) => set((state) => {
    if (state.rooms === rooms) return state
    // preview_phase 等事件态由独立 WS 消息更新，后端 rooms_updated 快照不含
    // 这些字段。整表替换时重新合并 uiState，避免 LIVE 标记、加载阶段与
    // MSE watchdog 在一次 rooms_updated 后退回未知状态。
    const previousById = new Map(state.rooms.map((room) => [room.room_id, room]))
    const uiStateNext = { ...state.uiState }
    let uiChanged = false
    for (const incoming of rooms) {
      const prev = previousById.get(incoming.room_id)
      const ui = state.uiState[incoming.room_id]
      if (ui?.preview_channel === 'review' && ui.review_offset_sec == null && prev?.preview_review_start_sec != null) {
        uiStateNext[incoming.room_id] = { ...ui, review_offset_sec: prev.preview_review_start_sec }
        uiChanged = true
      }
    }
    const mergedRooms = rooms.map((incoming) => {
      const prev = previousById.get(incoming.room_id)
      const ui = state.uiState[incoming.room_id]
      const hasClockFields = Object.prototype.hasOwnProperty.call(incoming, 'recording_to_preview_delta')
      const preserveAcceptedClock = Boolean(
        prev?.recording_to_preview_delta != null
        && incoming.preview_enabled
        && incoming.recording_id === prev.recording_id
        && incoming.preview_epoch_id
        && incoming.preview_epoch_id === prev.preview_clock_epoch_id
        && incoming.recording_to_preview_delta == null,
      )
      const localReview = ui?.preview_channel === 'review'
      return {
        ...incoming,
        // 回看通道为前端本地状态：后端快照（live_mse/degraded）不得覆盖它，
        // 否则一次 rooms_updated 就会把回看画面"改回"直播通道（旧实现的状态残留根因）。
        preview_mode: localReview ? 'recording_review' : incoming.preview_mode,
        preview_review_start_sec: localReview
          ? (ui?.review_offset_sec ?? prev?.preview_review_start_sec ?? undefined)
          : (incoming.preview_review_start_sec ?? prev?.preview_review_start_sec),
        preview_phase: incoming.preview_phase ?? ui?.preview_phase ?? prev?.preview_phase,
        mse_error: incoming.mse_error ?? ui?.mse_error ?? prev?.mse_error,
        mse_reconnecting: incoming.mse_reconnecting ?? ui?.mse_reconnecting ?? prev?.mse_reconnecting,
        preview_frame_data: incoming.preview_frame_data ?? ui?.preview_frame_data ?? prev?.preview_frame_data,
        // 后端新版本会显式返回 null 清理过期映射；旧版本未返回时才保留
        // 当前运行时值，避免兼容期间一次 rooms_updated 丢失本地校准。
        recording_to_preview_delta: hasClockFields
          ? (preserveAcceptedClock ? prev?.recording_to_preview_delta : incoming.recording_to_preview_delta)
          : prev?.recording_to_preview_delta,
        preview_clock_epoch_id: Object.prototype.hasOwnProperty.call(incoming, 'preview_clock_epoch_id')
          ? (preserveAcceptedClock ? prev?.preview_clock_epoch_id : incoming.preview_clock_epoch_id)
          : prev?.preview_clock_epoch_id,
      }
    })
    if (roomsShallowEqual(state.rooms, mergedRooms)) {
      const nextRoomsById = buildRoomsById(state.rooms)
      if (state.rooms.length === 0 || Object.keys(state.roomsById).length !== state.rooms.length) {
        return { roomsById: nextRoomsById, ...(uiChanged ? { uiState: uiStateNext } : {}) }
      }
      if (uiChanged) return { uiState: uiStateNext }
      return state
    }
    return { rooms: mergedRooms, roomsById: buildRoomsById(mergedRooms), ...(uiChanged ? { uiState: uiStateNext } : {}) }
  }),

  addRoom: (room) =>
    set((state) => {
      const exists = room.room_id in state.roomsById
      const nextRooms = exists
        ? state.rooms.map((r) => (r.room_id === room.room_id ? room : r))
        : [...state.rooms, room]
      return {
        rooms: nextRooms,
        roomsById: { ...state.roomsById, [room.room_id]: room },
      }
    }),

  removeRoom: (roomId) =>
    set((state) => {
      const { [roomId]: _removedUiState, ...remainingUiState } = state.uiState
      const { [roomId]: _removedById, ...remainingById } = state.roomsById
      return {
        rooms: state.rooms.filter((r) => r.room_id !== roomId),
        roomsById: remainingById,
        selectedRoomId:
          state.selectedRoomId === roomId ? null : state.selectedRoomId,
        uiState: remainingUiState,
      }
    }),

  dropRoomUiState: (roomId) =>
    set((state) => {
      if (!(roomId in state.uiState)) return state
      const { [roomId]: _droppedUiState, ...remainingUiState } = state.uiState
      return { uiState: remainingUiState }
    }),

  updateRoom: (roomId, updates) =>
    set((state) => {
      // 前端 UI 字段写入 uiState，不污染后端数据模型
      const uiFields = ['preview_phase', 'mse_error', 'mse_reconnecting', 'preview_frame_data']
      const roomUpdates: Partial<RoomSession> = {}
      const uiUpdates: Partial<RoomUIState> = {}
      const localReview = state.uiState[roomId]?.preview_channel === 'review'
      for (const [key, value] of Object.entries(updates)) {
        // 回看期间后端增量字段也不得把 preview_mode 撕裂成 live_mse/degraded
        if (key === 'preview_mode' && localReview && value !== 'recording_review') {
          continue
        }
        if (uiFields.includes(key)) {
          uiUpdates[key as keyof RoomUIState] = value as any
          // RoomCard / Workbench 的热路径直接消费 RoomSession。同步镜像一份，
          // 后续 rooms_updated 仍由 setRooms 的 uiState 合并保护。
          roomUpdates[key as keyof RoomSession] = value as any
        } else {
          roomUpdates[key as keyof RoomSession] = value as any
        }
      }
      const prevRoom = state.roomsById[roomId] ?? state.rooms.find((r) => r.room_id === roomId)
      const hasRoomUpdates = Object.keys(roomUpdates).length > 0 && Boolean(prevRoom)
      const nextRoom = hasRoomUpdates && prevRoom ? { ...prevRoom, ...roomUpdates } : undefined
      return {
        rooms: nextRoom
          ? state.rooms.map((r) => (r.room_id === roomId ? nextRoom : r))
          : state.rooms,
        roomsById: nextRoom ? { ...state.roomsById, [roomId]: nextRoom } : state.roomsById,
        uiState: {
          ...state.uiState,
          [roomId]: { ...state.uiState[roomId], ...uiUpdates },
        },
      }
    }),

  // 增量更新单个房间（P0-2: rooms_updated 增量更新）
  updateRoomIncremental: (roomId: string, roomData: RoomSession) =>
    set((state) => {
      const existing = state.roomsById[roomId] ?? state.rooms.find(r => r.room_id === roomId)
      if (!existing) {
        // 新房间，追加
        return { rooms: [...state.rooms, roomData], roomsById: { ...state.roomsById, [roomId]: roomData } }
      }
      const localReview = state.uiState[roomId]?.preview_channel === 'review'
      const protectedData: Partial<RoomSession> = localReview
        ? {
            ...roomData,
            preview_mode: 'recording_review',
            preview_review_start_sec: state.uiState[roomId]?.review_offset_sec ?? existing.preview_review_start_sec,
          }
        : roomData
      const nextRoom = { ...existing, ...protectedData }
      if (existing === roomData && nextRoom === existing) return state
      return {
        rooms: state.rooms.map((r) => (r.room_id === roomId ? nextRoom : r)),
        roomsById: { ...state.roomsById, [roomId]: nextRoom },
      }
    }),

  // ── 回看通道（方案 A：本地文件回看，前端本地权威） ──
  enterReview: (roomId, payload) =>
    set((state) => {
      const rooms = state.rooms.map((r) =>
        r.room_id === roomId
          ? {
              ...r,
              preview_mode: 'recording_review' as const,
              preview_review_start_sec: payload.offsetSec ?? undefined,
            }
          : r,
      )
      const prevOffset = state.uiState[roomId]?.review_offset_sec
      const nextOffset: number | null = payload.offsetSec ?? (prevOffset != null ? prevOffset : null)
      const nextRoom = rooms.find((r) => r.room_id === roomId)
      return {
        rooms,
        roomsById: nextRoom ? { ...state.roomsById, [roomId]: nextRoom } : state.roomsById,
        uiState: {
          ...state.uiState,
          [roomId]: {
            ...state.uiState[roomId],
            preview_channel: 'review',
            review_path: payload.path,
            review_seek_sec: payload.seekSec,
            review_offset_sec: nextOffset,
            review_feeding: false,
            review_error: undefined,
          },
        },
      }
    }),

  exitReview: (roomId) =>
    set((state) => {
      const rooms = state.rooms.map((r) =>
        r.room_id === roomId
          ? { ...r, preview_mode: 'live_mse' as const, preview_review_start_sec: 0 }
          : r,
      )
      const nextRoom = rooms.find((r) => r.room_id === roomId)
      return {
        rooms,
        roomsById: nextRoom ? { ...state.roomsById, [roomId]: nextRoom } : state.roomsById,
        uiState: {
          ...state.uiState,
          [roomId]: {
            ...state.uiState[roomId],
            preview_channel: 'live',
            review_path: '',
            review_seek_sec: 0,
            review_offset_sec: null,
            review_feeding: false,
            review_error: undefined,
          },
        },
      }
    }),

  setReviewFeeding: (roomId, feeding) =>
    set((state) => ({
      uiState: {
        ...state.uiState,
        [roomId]: { ...state.uiState[roomId], review_feeding: feeding },
      },
    })),

  setReviewError: (roomId, error) =>
    set((state) => ({
      uiState: {
        ...state.uiState,
        [roomId]: { ...state.uiState[roomId], review_error: error },
      },
    })),

  setReviewOffset: (roomId, offsetSec) =>
    set((state) => {
      const rooms = state.rooms.map((r) =>
        r.room_id === roomId ? { ...r, preview_review_start_sec: offsetSec } : r,
      )
      const nextRoom = rooms.find((r) => r.room_id === roomId)
      return {
        rooms,
        roomsById: nextRoom ? { ...state.roomsById, [roomId]: nextRoom } : state.roomsById,
        uiState: {
          ...state.uiState,
          [roomId]: { ...state.uiState[roomId], review_offset_sec: offsetSec },
        },
      }
    }),

  setSelectedRoomId: (roomId) => set({ selectedRoomId: roomId }),

  setClips: (clips, meta?: { source: string; reason?: string }) => {
    // DEV 模式：记录调用来源，便于诊断切片计数异常
    if (import.meta.env.DEV) {
      console.groupCollapsed(`[store] setClips(${clips.length}) ${meta?.source ?? 'unknown'}`)
      console.trace('setClips called')
      console.log('reason:', meta?.reason)
      console.log('first 3:', clips.slice(0, 3).map(c => ({ id: c.clip_id, label: c.label })))
      console.groupEnd()
    }
    set({ clips })
  },

  addClip: (clip) =>
    set((state) => {
      // clip_id 去重：已存在则跳过
      if (clip.clip_id && state.clips.some(c => c.clip_id === clip.clip_id)) return state
      // DEV 模式：记录新增
      if (import.meta.env.DEV) {
        console.log(`[store] addClip(${clip.clip_id})`, clip.label)
      }
      // 上限 200 条，超出移除最旧；被挤掉的条数累加，由 Workbench 弹一次提示，
      // 否则切片会无声消失（用户只看到列表变短，会当成 bug 或丢数据）。
      const next = [...state.clips, clip]
      const overflow = Math.max(0, next.length - CLIP_LIST_LIMIT)
      return {
        clips: overflow > 0 ? next.slice(-CLIP_LIST_LIMIT) : next,
        evictedClipCount: state.evictedClipCount + overflow,
      }
    }),

  clearEvictedClipCount: () =>
    set((state) => (state.evictedClipCount === 0 ? state : { evictedClipCount: 0 })),

  setSettings: (settings) =>
    set((state) => ({
      settings: { ...state.settings, ...settings },
    })),

  setAppSettings: (s) =>
    set((state) => ({
      appSettings: { ...state.appSettings, ...s },
    })),

  setConnectionStatus: (connectionStatus) => set((state) => state.connectionStatus === connectionStatus ? state : { connectionStatus }),

  setBackendUnresponsive: (v) => set((state) => state.backendUnresponsive === v ? state : { backendUnresponsive: v }),

  setSystemStats: (systemStats) =>
    set((state) => {
      const prev = state.systemStats
      if (
        prev?.cpu_percent === systemStats?.cpu_percent &&
        prev?.memory_percent === systemStats?.memory_percent &&
        prev?.memory_total_gb === systemStats?.memory_total_gb &&
        prev?.memory_used_gb === systemStats?.memory_used_gb &&
        prev?.disk_percent === systemStats?.disk_percent &&
        prev?.disk_total_gb === systemStats?.disk_total_gb &&
        prev?.disk_free_gb === systemStats?.disk_free_gb
      ) {
        return state
      }
      return { systemStats }
    }),

  setDependencyStatus: (dependencyStatus) => set({ dependencyStatus }),

  setTimelineContext: (timelineContext) => set({ timelineContext }),
  setTimelineInvalidated: (timelineInvalidated) => set({ timelineInvalidated }),
  setContinuousAnalysisStatus: (continuousAnalysisStatus) =>
    set((state) => {
      if (!continuousAnalysisStatus) return { continuousAnalysisStatus }
      // 前端不消费 listed_clips（切片列表由 clip_queued 事件驱动），剔除大数组避免 store 膨胀
      const { listed_clips: _ignored, ...rest } = continuousAnalysisStatus as unknown as Record<string, unknown>
      const next = rest as unknown as ContinuousAnalysisStatus
      const prev = state.continuousAnalysisStatus
      // 字段级守卫：运行关键状态未变化时不更新，避免每 5s 轮询 / 每 tick 广播强制重渲染 Workbench
      if (prev && (
        prev.running === next.running
        && prev.phase === next.phase
        && prev.analysis_stage === next.analysis_stage
        && prev.confirmed_rounds === next.confirmed_rounds
        && prev.pending_rounds === next.pending_rounds
        && prev.total_highlights === next.total_highlights
        && prev.analyzed_duration === next.analyzed_duration
        && prev.recorded_duration === next.recorded_duration
        && prev.progress === next.progress
        && prev.last_scan_error === next.last_scan_error
        && prev.mapping_error === next.mapping_error
      )) {
        return state
      }
      return { continuousAnalysisStatus: next }
    }),
  setSettingsDrawerOpen: (open) => set({ settingsDrawerOpen: open }),
  setPreviewDegradationBanner: (previewDegradationBanner) => set({ previewDegradationBanner }),
  dismissPreviewDegradationBanner: () => set({ previewDegradationBanner: null }),
  // P2-4: 房间分组功能
  setRoomGroups: (roomGroups) => set({ roomGroups }),
  setRoomGroupOrder: (roomGroupOrder) => set({ roomGroupOrder }),
  assignRoomToGroup: (roomId, groupName) =>
    set((state) => {
      const groups = { ...state.roomGroups }
      // 从其他分组移除
      for (const g of Object.keys(groups)) {
        groups[g] = groups[g].filter(id => id !== roomId)
      }
      // 添加到目标分组
      if (!groups[groupName]) groups[groupName] = []
      if (!groups[groupName].includes(roomId)) groups[groupName].push(roomId)
      // 更新顺序
      const order = state.roomGroupOrder.filter(g => g !== groupName)
      order.unshift(groupName)
      return { roomGroups: groups, roomGroupOrder: order }
    }),
}))
