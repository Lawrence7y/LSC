import { useState, useEffect, useRef, useCallback, useMemo } from 'react'
import { t as tModule, useI18n } from '@/i18n'

// 模块级操作计数器，确保 operation_id 唯一性
let _operationCounter = 0
import { Row, Col, Input, Button, Space, message, Empty, Modal, Tooltip, Select, Alert, Radio, Switch, App, Collapse } from 'antd'
import { PlusOutlined, VideoCameraOutlined, SoundOutlined, AudioMutedOutlined, SyncOutlined } from '@ant-design/icons'
import { useWebSocket } from '@/hooks/useWebSocket'
import { useExportProgressListeners } from '@/hooks/useExportProgressListeners'
import { usePlayheadSampling } from '@/hooks/usePlayheadSampling'
import { useRoomActions } from '@/hooks/useRoomActions'
import {
  RecordingSpecSelector,
  recordingSpecFromSettings,
} from '@/components/RecordingSpecSelector'
import { useAppStore } from '@/store/appStore'
import { useKeyboardShortcuts, PLAYBACK_RATE_STEPS, type PlaybackRate } from '@/hooks/useKeyboardShortcuts'
import { RoomCard } from './components/RoomCard'
import { ControlBar } from './components/ControlBar'
import { ClipList, getClipStableId, type ExportProgressInfo } from './components/ClipList'
import { RefreshButton } from './components/RefreshButton'
import { Onboarding } from './components/Onboarding'
import { ClipSegment, ContinuousAnalysisStatus, TimelineHighlightBand, JianyingDraftResult } from '@/types'
import { EXPORT_PRESETS, getDefaultPreset } from '@/services/exportPresets'
import { useAutoResetFlag } from '@/hooks/useAutoResetFlag'
import { formatClipDuration, formatTime } from '@/utils/time'
import { computeCompactColumns, roomGridSpan } from '@/utils/roomGrid'
import { TOAST_QUICK_SEC } from '@/utils/toast'
import { detectPreviewDrift } from '@/utils/previewDrift'
import { getAligner, type PreviewAudioCaptureDiagnostics } from '@/utils/previewAudioAligner'
import { applyAlignmentSeek } from '@/utils/previewAlignment'
import { writePlayhead, writeDisplayPlayhead } from '@/utils/playheadStore'
import {
  commonToPreview,
  commonToRecording,
  computeRecordedDurationHint,
  getAlignStatus,
  isNoDvrPreviewMode,
  isRecordingReviewMode,
  pickAutoBindRoomId,
  pickReferenceRoomId,
  previewToCommon,
  previewToRecordingLocal,
  recordingToCommon,
  recordingToPreviewLocal,
  resolveRecordingReviewSpan,
} from '@/utils/timelineCoords'
import { clampSeekToRange, computeDvrLeftEdge, isWithinSeekRange } from '@/utils/timelineWindow'
import { normalizeReplayBufferSeconds } from '@/utils/replaySettings'
import type { DvrReplayWindow } from '@/components/Timeline'
import { useTimelineViewModel } from '@/hooks/useTimelineViewModel'
import {
  canExportClip as canExportClipPolicy,
  summarizeClipExport,
  clipSnapshotJobId,
  isApproximateClip,
} from '@/utils/clipExportPolicy'
import {
  applyConfirmedClipUpdate,
  resolveConfirmBounds,
  selectSyncTargetRooms,
} from '@/utils/clipConfirmPolicy'
import {
  buildExportRequest,
  markClipsFailed,
  markClipsQueued,
  normalizeExportedRange,
} from '@/utils/clipExportFlow'

/** 贴右此容差内视为回到 Live（秒） */
const LIVE_EDGE_TOLERANCE_SEC = 1.0
/** 越过紫标左沿此容差内视为回到 Live（秒） */
const MAX_ROOM_URLS_PER_ADD = 12
const BROADCAST_PROFILE_HINTS = [
  '官方赛事', '官方解说', '赛事直播', '赛事转播', '赛事解说',
  '比赛直播', '比赛解说', '赛事实况', '二路', '联赛', '锦标赛',
  '太平洋', '进化者', 'vct', 'valorant champions', 'valorant masters',
  'tournament', 'official match',
]

function likelyBroadcastProfileMismatch(room: { streamer_name?: string; stream_title?: string; room_url?: string }): boolean {
  const text = [room.streamer_name, room.stream_title, room.room_url]
    .filter(Boolean)
    .join(' ')
    .toLowerCase()
  return Boolean(text) && !BROADCAST_PROFILE_HINTS.some((hint) => text.includes(hint))
}

type RoomUrlValidationState = {
  status: 'idle' | 'checking' | 'success' | 'error'
  message: string
}

type RoomUrlValidationResult = {
  valid?: boolean
  url?: string
  normalized_url?: string
  platform_name?: string
  streamer?: string
  is_live?: boolean
  warning?: string
  message?: string
  error?: string
  error_code?: string
}

function parseRoomUrlsForValidation(raw: string): { urls: string[]; error?: string } {
  const urls = raw.split(/\r?\n/).map(item => item.trim()).filter(Boolean)
  if (urls.length === 0) return { urls: [], error: tModule('请输入直播间链接') }
  if (urls.length > MAX_ROOM_URLS_PER_ADD) {
    return { urls: [], error: tModule('一次最多添加 {count} 个直播间', { count: MAX_ROOM_URLS_PER_ADD }) }
  }

  const seen = new Set<string>()
  for (const url of urls) {
    if (url.length > 2048) return { urls: [], error: tModule('直播间链接过长') }
    if (/\s/.test(url)) return { urls: [], error: tModule('每行只能填写一个完整链接，链接中不能包含空格') }
    let parsed: URL
    try {
      parsed = new URL(url)
    } catch {
      return { urls: [], error: tModule('链接格式无效：{url}', { url }) }
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return { urls: [], error: tModule('仅支持 http:// 或 https:// 直播间链接') }
    }
    if (!parsed.hostname || parsed.username || parsed.password) {
      return { urls: [], error: tModule('链接缺少有效域名或包含不安全的登录信息：{url}', { url }) }
    }
    const duplicateKey = `${parsed.protocol}//${parsed.host}${parsed.pathname.replace(/\/+$/, '')}${parsed.search}`.toLowerCase()
    if (seen.has(duplicateKey)) {
      return { urls: [], error: tModule('输入中存在重复链接：{url}', { url }) }
    }
    seen.add(duplicateKey)
  }
  return { urls }
}

function getRoomBufferedRange(roomId: string): { start: number; end: number } | null {
  const registry = window.__msePlayers
  const entry = registry?.[roomId]
  return entry?.player?.getBufferedRange?.() ?? null
}

/**
 * 播放器侧的回放缓冲现状（设置值 / 实际保留量 / 是否被配额缩容）。
 *
 * 时间线标签必须能如实回答"为什么设置 5 分钟却只有 2 分钟可回放"：
 * 前者是用户设置，后者受 MSE 连续缓冲深度与 QuotaExceeded 缩容共同影响。
 */
function getRoomReplayBufferStatus(roomId: string): {
  configuredSeconds: number
  effectiveSeconds: number
  degraded: boolean
} | null {
  const registry = window.__msePlayers
  const entry = registry?.[roomId]
  return entry?.player?.getReplayBufferStatus?.() ?? null
}

/** 优先参考房，否则选中列表里第一个有缓冲的预览房 */
function resolveDvrSourceRoomId(
  referenceRoomId: string | null,
  selectedRoomId: string | null,
  selectedRoomIds: Iterable<string>,
  rooms: { room_id: string; preview_enabled?: boolean; preview_phase?: string; preview_mode?: string }[],
): string | null {
  const candidates = [
    referenceRoomId,
    selectedRoomId,
    ...selectedRoomIds,
    ...rooms.map((r) => r.room_id),
  ].filter(Boolean) as string[]
  const seen = new Set<string>()
  for (const rid of candidates) {
    if (seen.has(rid)) continue
    seen.add(rid)
    const room = rooms.find((r) => r.room_id === rid)
    if (!room?.preview_enabled) continue
    if (room.preview_mode === 'recording_review' || room.preview_mode === 'degraded') continue
    // preview_phase 可能被 rooms_updated 冲掉；有缓冲即可作为 DVR 源
    const phase = room.preview_phase
    if (phase === 'error' || phase === 'idle' || phase === 'refreshing_url' || phase === 'probing') continue
    if (getRoomBufferedRange(rid)) return rid
  }
  return null
}

function getRoomMediaDuration(roomId: string): number | null {
  const video = window.__msePlayers?.[roomId]?.player?.videoElement as HTMLVideoElement | undefined
  const dur = video?.duration
  return dur != null && Number.isFinite(dur) && dur > 0 ? dur : null
}

function targetsIncludeNoDvrMode(targets: Set<string>, roomList: { room_id: string; preview_mode?: string }[]): boolean {
  for (const rid of targets) {
    const mode = roomList.find(r => r.room_id === rid)?.preview_mode
    if (isNoDvrPreviewMode(mode)) return true
  }
  return false
}
import { sendRequest } from '@/utils/wsRequest'
import { scheduleBatchedToast } from '@/utils/toastBatch'
import { formatManualClipLabel } from '@/utils/clipNaming'
import { isContinuousAnalysisModeAllowed } from '@/utils/analysisProgress'
import {
  buildManualClip,
  countManualClips,
  distributeManualIndexes,
} from '@/utils/manualClip'
import { AnalysisProgress } from '@/components/AnalysisProgress'
import './Workbench.css'
/** 分析模式 */
type AnalysisMode = 'valorant_round' | 'generic'

type DraftSessionStatus = 'idle' | 'armed' | 'generating' | 'done' | 'failed'

type AnalysisDraftSession = {
  wantDraft: boolean
  mainRoomId: string
  targetRoomIds: string[]
  sessionId: string
  clipKeys: Set<string>
  status: DraftSessionStatus
  sawRunning: boolean
  lastError?: string
  autoFired: boolean
  /** 应用重启/刷新后补武装：clip_queued 不会重放，允许按目标房回退收集切片 */
  rearmed?: boolean
}

type CaptureFailure = {
  roomId: string
  reason: string
  diagnostics?: PreviewAudioCaptureDiagnostics | null
}

function canExportForShortcut(c: ClipSegment): boolean {
  return canExportClipPolicy(c)
}

function usesLocalRecordingAxis(room: {
  is_recording?: boolean
  record_output_path?: string
  preview_mode?: string
} | null | undefined): boolean {
  return Boolean(
    room
    && (
      room.is_recording
      || room.record_output_path
      || isRecordingReviewMode(room.preview_mode)
    )
  )
}

type ContinuousListedClip = ClipSegment & { export_deferred?: boolean }

/** Reconcile a reconnect snapshot without duplicating the same room/round. */
export function reconcileContinuousListedClips(
  current: ContinuousListedClip[],
  incoming: ContinuousListedClip[],
): ContinuousListedClip[] {
  const result = [...current]
  for (const clip of incoming) {
    const key = clip.round_key || clip.clip_id
    const index = result.findIndex(
      item => item.room_id === clip.room_id
        && key != null
        && (item.round_key || item.clip_id) === key,
    )
    const merged: ContinuousListedClip = {
      ...(index >= 0 ? result[index] : {}),
      ...clip,
    }
    if (clip.export_deferred && !merged.export_status) {
      merged.export_status = 'pending'
    }
    if (index >= 0) result[index] = merged
    else result.push(merged)
  }
  return result
}

/** 会停止录制的危险操作统一二次确认（使用 context modal 避免静态调用主题不跟随） */
function confirmStopRecording(modal: { confirm: (config: any) => any }, title: string, content: string, onOk: () => void) {
  modal.confirm({
    title,
    content,
    okText: tModule('确认'),
    okButtonProps: { danger: true },
    cancelText: tModule('取消'),
    onOk,
  })
}

function formatCaptureFailureSummary(
  failures: CaptureFailure[],
  roomNames?: Map<string, string>,
): string {
  if (failures.length === 0) return tModule('原因未知')
  const labels: Record<string, string> = {
    no_video: tModule('无预览播放器'),
    worklet_not_loaded: tModule('音频 Worklet 未加载'),
    capture_stream_unavailable: tModule('浏览器不支持音频捕获'),
    no_audio_track: tModule('无音轨'),
    buffer_empty: tModule('buffer 空'),
    silent: tModule('静音或音量过低'),
    silent_audio: tModule('静音或音量过低'),
    timeout: tModule('捕获超时'),
    capture_timeout: tModule('捕获超时'),
    capture_exception: tModule('捕获异常'),
  }
  return failures
    .map(failure => {
      const label = labels[failure.reason] ?? failure.reason
      const sampleCount = failure.diagnostics?.sample_count
      const rms = failure.diagnostics?.rms
      const suffix = sampleCount !== undefined
        ? ` samples=${sampleCount}${typeof rms === 'number' ? ` rms=${rms.toFixed(5)}` : ''}`
        : ''
      const display = roomNames?.get(failure.roomId) ?? failure.roomId.slice(0, 8)
      return `${display}(${label}${suffix})`
    })
    .join('；')
}

export default function Workbench() {
  const { t } = useI18n()
  const { isConnected, send, on } = useWebSocket()
  const { modal } = App.useApp()
  const rooms = useAppStore((state) => state.rooms)
  const selectedRoomId = useAppStore((state) => state.selectedRoomId)
  const connectionStatus = useAppStore((state) => state.connectionStatus)
  const appSettings = useAppStore((state) => state.appSettings)
  // L11: WebSocket 断连提示防抖——仅在断开超过 2 秒后才显示 banner，
  // 避免后端启动慢时反复 connect/disconnect 导致 banner 闪烁
  const [showDisconnectAlert, setShowDisconnectAlert] = useState(false)
  useEffect(() => {
    if (connectionStatus === 'disconnected') {
      const timer = setTimeout(() => setShowDisconnectAlert(true), 2000)
      return () => clearTimeout(timer)
    }
    setShowDisconnectAlert(false)
    return undefined
  }, [connectionStatus])
  const clips = useAppStore((state) => state.clips)
  const continuousAnalysisStatus = useAppStore((state) => state.continuousAnalysisStatus)
  const timelineReplaySeconds = useAppStore((state) => state.settings.timeline_replay_seconds)
  const setSelectedRoomId = useAppStore((state) => state.setSelectedRoomId)
  const addClip = useAppStore((state) => state.addClip)
  const setClips = useAppStore((state) => state.setClips)
  const setContinuousAnalysisStatus = useAppStore((state) => state.setContinuousAnalysisStatus)
  const timelineContext = useAppStore((state) => state.timelineContext)
  const timelineInvalidated = useAppStore((state) => state.timelineInvalidated)
  const setTimelineContext = useAppStore((state) => state.setTimelineContext)
  const setTimelineInvalidated = useAppStore((state) => state.setTimelineInvalidated)
  const [loading, setLoading] = useState(false)
  const [url, setUrl] = useState('')
  const [roomUrlValidation, setRoomUrlValidation] = useState<RoomUrlValidationState>({
    status: 'idle',
    message: '',
  })
  const [previewClip, setPreviewClip] = useState<ClipSegment | null>(null)
  const [exportPresetId, setExportPresetId] = useState(appSettings.default_export_preset || getDefaultPreset().id)
  // 同步 store 的默认预设变更（如用户在设置页修改后切回工作台）
  useEffect(() => {
    const storeDefault = useAppStore.getState().appSettings.default_export_preset || getDefaultPreset().id
    setExportPresetId(prev => prev === getDefaultPreset().id || prev === useAppStore.getState().appSettings.default_export_preset ? storeDefault : prev)
  }, [appSettings.default_export_preset])
  const [jianyingLoading, setJianyingLoading] = useState(false)
  const [jianyingResult, setJianyingResult] = useState<JianyingDraftResult | null>(null)
  // 分析导出 Modal 状态（持续分析 + 同步分析导出合并）
  const [continuousModalOpen, setContinuousModalOpen] = useState(false)
  const [continuousMainRoom, setContinuousMainRoom] = useState<string | null>(null)
  // 停止持续分析模式选择（统一弹选择框）
  const stopModeRef = useRef<'stop_with_finalize' | 'stop_only'>('stop_with_finalize')
  // 精修状态
  const [refiningClipId, setRefiningClipId] = useState<string | null>(null)
  const refiningClipIdRef = useRef<string | null>(null)
  refiningClipIdRef.current = refiningClipId
  // 本地拖拽 marker 的即时显示值（拖拽中覆盖 room mark，松手清除）
  const [localDragMark, setLocalDragMark] = useState<{ type: 'in' | 'out'; time: number } | null>(null)

  const [wantAnalysisDraft, setWantAnalysisDraft] = useState<boolean>(() => {
    // 持久化：用户选择跨应用重启保留，避免重启后「完成后生成剪映草稿」被静默关闭
    try {
      return localStorage.getItem('lsc.wantAnalysisDraft') === '1'
    } catch {
      return false
    }
  })
  const [draftSessionStatus, setDraftSessionStatus] = useState<DraftSessionStatus>('idle')
  const draftSessionRef = useRef<AnalysisDraftSession>({
    wantDraft: false,
    mainRoomId: '',
    targetRoomIds: [],
    sessionId: '',
    clipKeys: new Set(),
    status: 'idle',
    sawRunning: false,
    autoFired: false,
  })
  const [analysisIsContinuous, setAnalysisIsContinuous] = useState(false)
  // MNT-03：置位后 10s 自动复位（提交响应丢失时不至于让按钮永久锁死）。
  // 逻辑与注释原样抽到 hooks/useAutoResetFlag，行为不变。
  const [continuousSubmitting, setContinuousSubmitting] = useAutoResetFlag(10_000)
  // 运行中的持续分析状态
  const [continuousAnalyzing, setContinuousAnalyzing] = useState(false)
  const [continuousRoomId, setContinuousRoomId] = useState<string | null>(null)
  const [continuousTargetRoomIds, setContinuousTargetRoomIds] = useState<string[]>([])
  const [analysisGameType, setAnalysisGameType] = useState<AnalysisMode>('valorant_round')
  const isValorantRoundCutting = analysisGameType === 'valorant_round'
  const [valorantSourceProfile, setValorantSourceProfile] = useState<'auto' | 'pov' | 'broadcast'>('auto')
  const continuousActiveRoomRef = useRef<string | null>(null)
  const openedWithMultiRef = useRef(false)
  // 同步导出模式标记（response 监听器据此预创建 clips 关联 job_id）
  const isSyncExportModeRef = useRef(false)
  const syncMainRoomRef = useRef<string | null>(null)
  const syncTargetRoomIdsRef = useRef<string[]>([])
  /** 乐观入队的 job_id，用于导出提交失败时精确回滚 */
  const pendingExportJobIdsRef = useRef<Set<string>>(new Set())
  const [loopPreview, setLoopPreview] = useState(false)
  const [playbackRate, setPlaybackRate] = useState<PlaybackRate>(1)
  const [timelineZoom, setTimelineZoom] = useState(1)
  const [commonMarkIn, setCommonMarkIn] = useState<number | null>(null)
  const [commonMarkOut, setCommonMarkOut] = useState<number | null>(null)
  const commonMarkInRef = useRef<number | null>(null)
  const commonMarkOutRef = useRef<number | null>(null)
  commonMarkInRef.current = commonMarkIn
  commonMarkOutRef.current = commonMarkOut
  const [waveformPeaks, setWaveformPeaks] = useState<number[]>([])
  // allMuted 从 rooms 派生，避免 state 与实际数据不同步
  const allMuted = rooms.length > 0 && rooms.every(r => !r.preview_enabled || r.preview_muted)
  const setAllMuted = (muted: boolean) => {
    rooms.forEach(r => {
      if (r.preview_enabled) {
        useAppStore.getState().updateRoom(r.room_id, { preview_muted: muted })
        send('set_preview_muted', { room_id: r.room_id, muted })
      }
    })
  }
  const [sortBy, setSortBy] = useState<string>('default')
  const [aligning, setAligning] = useState(false)
  const [exportProgressMap, setExportProgressMap] = useState<Record<string, ExportProgressInfo>>({})
  const exportProgressPendingRef = useRef<Record<string, ExportProgressInfo>>({})
  const exportProgressFlushTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const exportProgressStatusPendingRef = useRef<Set<string>>(new Set())
  const aligningRoomIdsRef = useRef<Set<string>>(new Set())
  const alignmentInFlightRef = useRef(false)
  const alignmentBackgroundRef = useRef(false)
  const alignmentWatchdogRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const alignButtonRef = useRef<HTMLButtonElement | null>(null)
  // 公共轴失效（预览重启/画质切换）后自动重新对齐的入口（由 timeline_invalidated 触发）
  const autoRealignRef = useRef<() => void>(() => {})
  const loopRafRef = useRef<number | null>(null)
  const loopBoundsRef = useRef<{ in: number; out: number; common: boolean } | null>(null)
  // 长按刷新：由 RefreshButton 组件内部管理粒子动效
  // 区域放大：填满左侧房间网格区域
  const [expandedRoomId, setExpandedRoomId] = useState<string | null>(null)
  const [selectedRoomIds, setSelectedRoomIds] = useState<Set<string>>(new Set())
  const [clipSelectedIds, setClipSelectedIds] = useState<Set<string>>(new Set())
  const selectedRoomIdsRef = useRef<Set<string>>(new Set())
  const [lastClickedIndex, setLastClickedIndex] = useState<number | null>(null)
  const pendingRoomSavesRef = useRef(0)
  const pendingAddUrlRef = useRef('')
  const pendingAddHadErrorRef = useRef(false)
  const pendingValidationRequestRef = useRef('')
  // 多 URL 添加时追踪待完成的响应数量，全部到达后才关闭 loading（M17）
  const pendingAddCountRef = useRef(0)
  // 预览播放位置（从 MSE player 定期读取，驱动时间线播放头）
  const [previewPositions, setPreviewPositions] = useState<Record<string, number>>({})
  // 缓存上次 previewPositions 快照，仅在 currentTime 真正变化时 setState，避免无差别重渲染
  const lastPreviewPositionsRef = useRef<Record<string, number>>({})
  // React state 降频刷新：播放头视觉走 playheadStore 每帧直写（~60fps），
  // setPreviewPositions 仅驱动 contentEnd/窗口公式等低频逻辑（500ms）
  const lastPositionsSetStateAtRef = useRef(0)
  /** 用户拖拽/步进后的 UI 播放头；超出 MSE 缓冲时仍保持，避免被拽回直播沿 */
  const scrubOverrideRef = useRef<Record<string, number>>({})
  // 房间移除时清理播放头快照键：ref 与 state 均以 room_id 为键，
  // 长期添加/删除房间会残留陈旧键（rAF 热路径展开成本线性增长）
  useEffect(() => {
    const roomIds = new Set(rooms.map(r => r.room_id))
    for (const rid of Object.keys(lastPreviewPositionsRef.current)) {
      if (!roomIds.has(rid)) delete lastPreviewPositionsRef.current[rid]
    }
    for (const rid of Object.keys(scrubOverrideRef.current)) {
      if (!roomIds.has(rid)) delete scrubOverrideRef.current[rid]
    }
    setPreviewPositions(prev => {
      let changed = false
      const next: Record<string, number> = {}
      for (const [rid, v] of Object.entries(prev)) {
        if (roomIds.has(rid)) next[rid] = v
        else changed = true
      }
      return changed ? next : prev
    })
  }, [rooms])
  /** 跟随直播沿：窗口贴右、播放头可顶在最右；用户 scrub 后关闭，点「直播」恢复 */
  const [timelineFollowLive, setTimelineFollowLive] = useState(true)
  /** 拖拽 scrub 中：冻结 windowStart，避免窗跟着播放头平移导致圆点「拖不动」 */
  const [timelineScrubbing, setTimelineScrubbing] = useState(false)
  const timelineScrubbingRef = useRef(false)
  /** 收尾阶段只触发一次的后台复核对齐防抖（防止 effect 重跑重复复核） */
  const finalizeRecheckRef = useRef(false)
  const [frozenWindowStart, setFrozenWindowStart] = useState<number | null>(null)
  const lastWindowStartRef = useRef(0)
  /** 时间线内容右沿（只增不减）：回看时不得随播放头收缩，否则光标会「钉」在缩短后的最右 */
  const lastContentEndRef = useRef(1)
  usePlayheadSampling({
    setPreviewPositions,
    lastPreviewPositionsRef,
    scrubOverrideRef,
    timelineScrubbingRef,
    selectedRoomIdsRef,
    lastPositionsSetStateAtRef,
  })

  const [timelineTick, setTimelineTick] = useState(0)
  const anyRoomRecording = rooms.some(r => r.is_recording)
  useEffect(() => {
    // 1000ms 驱动总体时间线/DVR 边界；RoomCard 接收降频后的秒级 tick。
    // 从 250ms 提升到 1000ms：人眼对时间轴精度感知 ~1s 足够，减少 75% re-render。
    if (!anyRoomRecording) return
    const id = setInterval(() => setTimelineTick(t => t + 1), 1000)
    return () => clearInterval(id)
  }, [anyRoomRecording])

  const alignStatus = getAlignStatus(timelineContext, timelineInvalidated)
  const commonMode = alignStatus === 'ready' && !!timelineContext

  const referenceRoomId = useMemo(
    () => pickReferenceRoomId(timelineContext, selectedRoomIds, selectedRoomId),
    [timelineContext, selectedRoomIds, selectedRoomId],
  )

  // P3-2（2026-09-18）：未勾选任何房间时，底部时间线不再退化成 0-1s 假轴（远 seek 静默无效）。
  // 唯一候选（录制中优先，其次已开预览）自动跟随，并在控制栏明示跟的是谁；多候选 / 无候选不猜，
  // 由控制栏提示「勾选房间」。放在这里是为了让 resolveSeekTargets 与底部控制栏共用同一份绑定。
  const hasRoomSelection = selectedRoomIds.size > 0 || selectedRoomId != null
  const autoBoundRoomId = useMemo(
    () => (hasRoomSelection ? null : pickAutoBindRoomId(rooms)),
    [hasRoomSelection, rooms],
  )
  const autoBoundRoom = useMemo(
    () => (autoBoundRoomId ? rooms.find((r) => r.room_id === autoBoundRoomId) : undefined),
    [autoBoundRoomId, rooms],
  )

  useEffect(() => {
    const unsubReady = on('timeline_ready', (data: { timeline?: typeof timelineContext }) => {
      if (data?.timeline) {
        const prevCtx = useAppStore.getState().timelineContext
        const prevTimelineId = prevCtx?.timeline_id ?? null
        setTimelineContext(data.timeline)
        setTimelineInvalidated(false)
        setCommonMarkIn(null)
        setCommonMarkOut(null)
        setRefiningClipId(null)
        setLocalDragMark(null)
        // 后台重对齐会更换 TimelineContext：旧 AI 切片的 common_start/end 冻结在旧
        // 上下文的 recording_to_common_delta 上。录制未变（recording_id 相同）时按新
        // 上下文重算，否则时间线会把旧切片显示在漂移后的位置（对齐延迟再次放大）。
        if (prevTimelineId) {
          const st = useAppStore.getState()
          const ctx = data.timeline
          const needRecompute = st.clips.some(
            c => c.is_ai_highlight && c.timeline_id === prevTimelineId,
          )
          if (needRecompute) {
            const next = st.clips.map(c => {
              if (!c.is_ai_highlight || c.timeline_id !== prevTimelineId) return c
              if (!ctx || !c.room_id) return c
              const snap = ctx.room_snapshots?.[c.room_id]
              if (!snap) return c
              // 录制重启/重连（recording_id 变化）后旧切片的录制标记属于旧文件，
              // 禁止用新上下文重算公共轴，避免旧切片被错误摆放。
              if (c.recording_id && snap.recording_id && c.recording_id !== snap.recording_id) {
                return c
              }
              if (typeof c.start !== 'number' || typeof c.end !== 'number') return c
              try {
                const cs = recordingToCommon(ctx, c.room_id, c.start)
                const ce = recordingToCommon(ctx, c.room_id, c.end)
                if (c.common_start === cs && c.common_end === ce && c.timeline_id === ctx.timeline_id) {
                  return c
                }
                return { ...c, common_start: cs, common_end: ce, timeline_id: ctx.timeline_id }
              } catch {
                return c
              }
            })
            if (next.some((c, i) => c !== st.clips[i])) {
              st.setClips(next)
            }
          }
        }
      }
    })
    // BUG-03：录制开始/结束后端会就地更新 clip_ready，但此前不推任何消息，
    // 前端只能用「对齐那一刻」缓存的旧值做预检 ⇒ 「先对齐、后录制」永远拒绝
    // 创建切片，用户被迫重新对齐一次。
    //
    // 语义与 timeline_ready / timeline_invalidated 的分工：
    // - timeline_ready：新建上下文 → 清空入出点、重算旧 AI 切片（见上）
    // - timeline_updated：**同一上下文**的字段更新，公共轴完全可用
    //   ⇒ 只覆盖缓存，不动标记、不清对齐状态、不触发重新对齐。
    const unsubUpdated = on('timeline_updated', (data: { timeline?: typeof timelineContext }) => {
      const next = data?.timeline
      if (!next) return
      const prev = useAppStore.getState().timelineContext
      // 只接受同一 timeline 的更新：若期间已经换成新的上下文，旧消息不得回滚状态。
      if (prev?.timeline_id && prev.timeline_id !== next.timeline_id) return
      setTimelineContext(next)
      setTimelineInvalidated(false)
    })
    const unsubInvalid = on('timeline_invalidated', () => {
      setTimelineContext(null)
      setTimelineInvalidated(true)
      setCommonMarkIn(null)
      setCommonMarkOut(null)
      setWaveformPeaks([])
      const refiningId = refiningClipIdRef.current
      if (refiningId) {
        const clip = useAppStore.getState().clips.find(
          c => c.round_key === refiningId || c.clip_id === refiningId,
        )
        if (clip) {
          send('cancel_refine_clip', {
            room_id: clip.room_id,
            round_key: clip.round_key || clip.clip_id || '',
            start: clip.start,
            end: clip.end,
          })
        }
      }
      setRefiningClipId(null)
      setLocalDragMark(null)
      // 持续分析运行中自动重新对齐，尽快恢复公共轴（预览重启/画质切换导致失效时，
      // 等待新预览缓冲就绪再采集，避免 seek 打断）
      setTimeout(() => {
        autoRealignRef.current()
      }, 1200)
      message.warning(
        t('公共轴已失效，请重新对齐。各房间本地入出点仍保留；多房间精确切片需对齐后重标公共轴'),
        5,
      )
    })
    return () => {
      unsubReady()
      unsubUpdated()
      unsubInvalid()
    }
  }, [on, send, setTimelineContext, setTimelineInvalidated])

  // 同步参考房的 mark 到公共轴；值未变则跳过（防竞态写），mark 清除时同步清除
  useEffect(() => {
    if (!timelineContext?.timeline_id || !referenceRoomId) return
    const room = rooms.find(r => r.room_id === referenceRoomId)
    const nextIn = room?.mark_in != null ? previewToCommon(timelineContext, referenceRoomId, room.mark_in) : null
    const nextOut = room?.mark_out != null ? previewToCommon(timelineContext, referenceRoomId, room.mark_out) : null
    if (nextIn !== commonMarkInRef.current) setCommonMarkIn(nextIn)
    if (nextOut !== commonMarkOutRef.current) setCommonMarkOut(nextOut)
  }, [timelineContext?.timeline_id, referenceRoomId, rooms])

  const timelineHighlights = useMemo((): TimelineHighlightBand[] => {
    const out: TimelineHighlightBand[] = []
    for (const c of clips) {
      if (!c.is_ai_highlight) continue
      // 无公共轴（失效/未对齐）时 AI 切片不显示：其坐标（录制秒/旧公共轴）与
      // 当前预览轴错位，点击回放必然 seek 出缓冲 → "时间线回放不能用"。
      if (!commonMode || !timelineContext) continue
      let start = c.common_start ?? c.start
      let end = c.common_end ?? c.end
      if (c.room_id && c.common_start == null) {
        try {
          // AI 切片的 start/end 是录制文件时间轴（recording）
          start = recordingToCommon(timelineContext, c.room_id, c.start)
          end = recordingToCommon(timelineContext, c.room_id, c.end)
        } catch {
          continue
        }
      }
      // 推断边界精度：audio_pending 为音频粗定位，其余为 OCR 精确定位
      const precision = c.confirm_status === 'audio_pending' ? 'audio_approximate' : 'ocr_exact'
      out.push({
        id: c.clip_id || `${c.room_id}-${start}`,
        start,
        end,
        reason: c.highlight_reason,
        score: c.highlight_score,
        label: c.label,
        confirm_status: c.confirm_status,
        boundary_precision: precision,
        room_id: c.room_id || undefined,
      })
    }
    return out
  }, [clips, commonMode, timelineContext])

  // 预生成每房 detectedRounds 的稳定引用，避免每次渲染重建数组击穿 RoomCard 的 memo
  const detectedRoundsByRoom = useMemo(() => {
    const m = new Map<string, Array<{ start: number; end: number; confirm_status?: string }>>()
    for (const c of clips) {
      if (c.is_ai_highlight && c.room_id) {
        let arr = m.get(c.room_id)
        if (!arr) {
          arr = []
          m.set(c.room_id, arr)
        }
        arr.push({ start: c.start, end: c.end, confirm_status: c.confirm_status })
      }
    }
    return m
  }, [clips])

  const timelineView = useTimelineViewModel({
    commonMode,
    timelineContext,
    referenceRoomId,
    rooms,
    previewPositions,
    commonMarkIn,
    commonMarkOut,
    clips,
    timelineHighlights,
    refiningClipId,
    waveformPeaks,
    timelineFollowLive,
    timelineScrubbing,
    frozenWindowStart,
    recordedDurationHint: continuousAnalysisStatus?.recorded_duration,
    mediaDuration: referenceRoomId ? (getRoomMediaDuration(referenceRoomId) ?? undefined) : undefined,
    timelineTick,
    zoomLevel: timelineZoom,
  })

  // 同步 Worker/纯函数算出的 contentEnd，供 seek/Live 贴边使用
  useEffect(() => {
    if (timelineView?.contentEnd != null) {
      lastContentEndRef.current = Math.max(lastContentEndRef.current, timelineView.contentEnd)
    }
    if (timelineView?.windowStart != null) {
      lastWindowStartRef.current = timelineView.windowStart
    }
  }, [timelineView?.contentEnd, timelineView?.windowStart])

  // DVR 回放窗口（时间线紫标 + 如实口径）。recording_review / degraded 无此窗口。
  //
  // 口径修正（2026-09-15 真机排查）：紫标过去画在「liveEdge − 用户配置时长」上，
  // 但用户量的是「标签到右沿的距离」——两者在缓冲深度不足或配额缩容时能差出
  // 一个数量级（实测设置 300s、真实缓冲 157s、标签到右沿 190s），而 tooltip 却
  // 承诺"右侧可立即回放"。现在改为：
  //   · `start`（紫标/标签）= 真实连续缓冲起点 buf.start —— 「此处起可立即回放」为真；
  //   · `configuredStart` = liveEdge − 用户配置时长 —— 设置承诺窗口，另画一条淡虚线；
  //   · `availableSeconds` = 真实缓冲深度；`configuredSeconds`/`effectiveSeconds`
  //     来自播放器（含配额缩容），供 UI 说清"设置 5 分钟为什么只有 2 分钟"。
  const dvrReplay = useMemo((): DvrReplayWindow | null => {
    const rid = resolveDvrSourceRoomId(
      referenceRoomId,
      selectedRoomId,
      selectedRoomIds,
      rooms,
    )
    if (!rid) return null
    const room = rooms.find(r => r.room_id === rid)
    if (isNoDvrPreviewMode(room?.preview_mode)) return null
    if (!room?.preview_enabled) return null
    const phase = room.preview_phase
    if (phase === 'error' || phase === 'idle' || phase === 'refreshing_url' || phase === 'probing') {
      return null
    }
    const buf = getRoomBufferedRange(rid)
    if (!buf) return null
    const configuredSeconds = normalizeReplayBufferSeconds(timelineReplaySeconds)
    const status = getRoomReplayBufferStatus(rid)
    const effectiveSeconds = status?.effectiveSeconds ?? configuredSeconds
    const degraded = status?.degraded ?? false
    const availableSeconds = Math.max(0, buf.end - buf.start)
    // 关闭回放档位：不画"设置窗口"参考线（没有承诺可参照），只如实显示当前缓冲
    const configuredStart = configuredSeconds > 0
      ? computeDvrLeftEdge(buf.end, configuredSeconds)
      : null
    const window = {
      start: Math.max(0, buf.start),
      configuredStart,
      availableSeconds,
      configuredSeconds,
      effectiveSeconds,
      degraded,
    }
    if (commonMode && timelineContext?.room_snapshots[rid]) {
      try {
        return {
          ...window,
          start: previewToCommon(timelineContext, rid, window.start),
          configuredStart: configuredStart == null
            ? null
            : previewToCommon(timelineContext, rid, configuredStart),
        }
      } catch {
        // 对齐快照瞬时不可用时回退 preview 轴，避免紫标整段消失
        return window
      }
    }
    return window
  }, [referenceRoomId, selectedRoomId, selectedRoomIds, rooms, commonMode, timelineContext, previewPositions, timelineTick, timelineReplaySeconds])

  const dvrStart = dvrReplay?.start ?? null

  // recording_review / degraded：强制退出 followLive
  useEffect(() => {
    const rid = referenceRoomId || selectedRoomId
    if (!rid) return
    const room = rooms.find(r => r.room_id === rid)
    if (isNoDvrPreviewMode(room?.preview_mode)) {
      setTimelineFollowLive(false)
    }
  }, [rooms, referenceRoomId, selectedRoomId])

  // Escape 键退出放大（capture 阶段拦截，避免触发其他快捷键如 mark_in/out）
  useEffect(() => {
    if (expandedRoomId === null) return
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        setExpandedRoomId(null)
      }
    }
    window.addEventListener('keydown', handleKeyDown, true)
    return () => window.removeEventListener('keydown', handleKeyDown, true)
  }, [expandedRoomId])

  // 程序切到后台后再切回前台时，恢复所有 MSE player 的播放
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        const registry = window.__msePlayers
        if (!registry) return
        for (const rid of Object.keys(registry)) {
          const player = registry[rid]?.player
          if (player && typeof player.resumePlayback === 'function') {
            player.resumePlayback()
          }
        }
      }
    }
    document.addEventListener('visibilitychange', handleVisibilityChange)
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange)
  }, [])

  // Sync store's selectedRoomId with multi-select state
  useEffect(() => {
    selectedRoomIdsRef.current = selectedRoomIds
    setSelectedRoomId(selectedRoomIds.size === 1 ? [...selectedRoomIds][0] : null)
  }, [selectedRoomIds, setSelectedRoomId])

  // 反向同步：当 store 的 selectedRoomId 变化且不在多选集合中时，
  // 将其同步到 selectedRoomIds，确保 Workbench 选中该房间。
  // 注意：不依赖 selectedRoomIds，改用 ref 读取，避免取消勾选时 effect 误触发导致循环。
  useEffect(() => {
    if (selectedRoomId && !selectedRoomIdsRef.current.has(selectedRoomId)) {
      setSelectedRoomIds(new Set([selectedRoomId]))
    }
  }, [selectedRoomId])

  // 获取房间列表 + 查询当前是否有正在运行的持续分析任务
  useEffect(() => {
    if (isConnected) {
      send('get_rooms', {})
      send('get_continuous_analysis_status', {})
    }
  }, [isConnected, send])

  // 轮询补偿：每 5s 查询持续分析状态，防止后端广播遗漏导致 UI 冻结
  useEffect(() => {
    if (!isConnected || !continuousAnalyzing) return
    const timer = setInterval(() => {
      send('get_continuous_analysis_status', {})
    }, 5000)
    return () => clearInterval(timer)
  }, [isConnected, continuousAnalyzing, send])

  // 监听后端事件（仅用于界面反馈，状态由 useWebSocket 统一写入 store）
  useEffect(() => {
    const unsubs: (() => void)[] = []
    const applyContinuousStatus = (data: ContinuousAnalysisStatus) => {
      const previous = useAppStore.getState().continuousAnalysisStatus
      const rawUpdated = data?.updated_at
      // 后端 time.time() 为秒；前端 Date.now() 为毫秒。统一存秒。
      const normalizedUpdated =
        typeof rawUpdated === 'number' && Number.isFinite(rawUpdated)
          ? (rawUpdated > 1e12 ? Math.floor(rawUpdated / 1000) : Math.floor(rawUpdated))
          : rawUpdated
      const normalized = {
        ...data,
        ...(normalizedUpdated != null ? { updated_at: normalizedUpdated } : {}),
      }
      // 部分后端广播/响应不带 room_id（如任务槽已释放时的 idle 快照）。
      // 按 previous 的 room_id 合并而非整段替换，避免丢 total_highlights 等统计。
      const resolvedRoomId = normalized?.room_id ?? previous?.room_id ?? null
      const merged = previous && resolvedRoomId != null && previous.room_id === resolvedRoomId
        ? { ...previous, ...normalized, room_id: resolvedRoomId }
        : normalized
      setContinuousAnalysisStatus(merged)

      const phase = merged?.phase
      // stopping：任务槽未释放，保持忙碌，禁止立刻再启动（避免「点两次」）
      const busy =
        phase === 'stopping'
        || phase === 'running'
        || phase === 'finalizing'
        || (merged?.running === true && phase !== 'idle' && phase !== 'completed' && phase !== 'error')

      if (busy && merged?.room_id) {
        setContinuousAnalyzing(true)
        setContinuousRoomId(merged.room_id)
        continuousActiveRoomRef.current = merged.room_id
        if (Array.isArray(merged.target_room_ids)) {
          setContinuousTargetRoomIds(merged.target_room_ids)
        }
      } else {
        setContinuousAnalyzing(false)
        setContinuousRoomId(null)
        continuousActiveRoomRef.current = null
        // 保留 continuousTargetRoomIds：停析后用户仍可能确认切片，须按原目标集同步
      }
    }
    unsubs.push(on('continuous_analysis_status', applyContinuousStatus))
    unsubs.push(on('get_continuous_analysis_status_response', applyContinuousStatus))
    unsubs.push(on('room_connect_finished', (data: { room_id: string; success: boolean; error: string; suggestion?: string }) => {
      if (!data.success) {
        const content = data.suggestion
          ? `${data.error || t('连接失败')}\n💡 ${data.suggestion}`
          : t('连接失败：{err}', { err: data.error || t('未知错误') })
        message.error(content)
      }
    }))
    unsubs.push(on('recording_started', (data: { room_id: string; success: boolean; error: string; suggestion?: string }) => {
      if (!data.success) {
        const content = data.suggestion
          ? `${data.error || t('录制启动失败')}\n💡 ${data.suggestion}`
          : t('录制启动失败：{err}', { err: data.error || t('未知错误') })
        message.error(content)
      }
    }))
    // W8.2：磁盘满停录 —— 强制 toast.error（聚焦窗口也显示）
    unsubs.push(on('recording_stopped', (data: { room_id?: string; reason?: string; message?: string }) => {
      if (data?.reason === 'disk_full' && data?.message) {
        message.error({ content: data.message, duration: 0 })
      }
    }))
    // 仅 accepted=false / success=false+error 时回滚乐观 is_connecting；
    // async 受理成功不得 toast「连接成功」，真正结果等 room_connect_finished
    unsubs.push(on('connect_room_response', (data: {
      success?: boolean
      accepted?: boolean
      async?: boolean
      error?: string
      room_id?: string
    }) => {
      const rejected = data?.accepted === false || (data?.success === false && !!data?.error)
      if (data?.room_id && rejected) {
        useAppStore.getState().updateRoom(data.room_id, { is_connecting: false })
        if (data.error) {
          message.error(t('连接失败：{err}', { err: data.error }))
        }
      }
    }))
    // 单房间录制响应（后端返回 start_recording_response，不是 recording_started）
    unsubs.push(on('start_recording_response', (data: { success?: boolean; error?: string; room_id?: string }) => {
      if (data?.room_id) {
        useAppStore.getState().updateRoom(data.room_id, { is_recording_starting: false })
      }
      if (data?.success) {
        message.success(t('录制已开始'))
      } else {
        message.error(t('录制启动失败：{err}', { err: data?.error || t('未知错误') }))
      }
    }))
    // 停止录制响应
    unsubs.push(on('stop_recording_response', (data: { success?: boolean; error?: string }) => {
      if (data?.success) {
        message.success(t('录制已停止'))
      } else {
        message.error(t('停止录制失败：{err}', { err: data?.error || t('未知错误') }))
      }
    }))
    // REC-01：批量停止只回一条汇总响应，按失败数给反馈。
    unsubs.push(on('stop_recording_batch_response', (data: {
      success?: boolean; stopped?: string[]; failed?: string[]; error?: string
    }) => {
      const stopped = data?.stopped?.length ?? 0
      const failed = data?.failed?.length ?? 0
      if (data?.error) {
        message.error(t('批量停止失败：{err}', { err: data.error }))
      } else if (failed > 0) {
        message.warning(t('已停止 {stopped} 个房间，{failed} 个失败', { stopped, failed }))
      } else {
        message.success(t('已停止 {count} 个房间的录制', { count: stopped }))
      }
    }))

    // MSE 断流：按 reason 分层——仅 offline 停录并提示下线，网络类错误只提示预览异常
    unsubs.push(on('mse_error', (data: { room_id?: string; error?: string; reason?: string }) => {
      if (!data?.room_id) return
      const reason = data.reason || 'unknown'
      const r = useAppStore.getState().rooms.find(x => x.room_id === data.room_id)
      if (reason === 'offline') {
        if (r?.is_recording) send('stop_recording', { room_id: data.room_id })
        message.warning(t('主播已下线，录制已保存，可回看录制内容'), 5)
        return
      }
      message.warning(data.error || t('预览异常，请检查网络或重试预览'), 5)
    }))

    return () => unsubs.forEach(u => u())
  }, [on, send])

  // 房间列表不再跨启动持久化（启动也不再 load_rooms），故不再 save_rooms
  useEffect(() => {
    const unsubs: (() => void)[] = []

    unsubs.push(on('rooms_updated', () => {
      if (pendingRoomSavesRef.current > 0) {
        pendingRoomSavesRef.current -= 1
      }
    }))

    unsubs.push(on('validate_room_urls_response', (data: {
      success?: boolean
      valid?: boolean
      results?: RoomUrlValidationResult[]
      error?: string
      request_id?: string
    }) => {
      if (data?.request_id && data.request_id !== pendingValidationRequestRef.current) return
      pendingValidationRequestRef.current = ''

      const results = Array.isArray(data?.results) ? data.results : []
      const invalidResults = results.filter(result => !result.valid)
      if (!data?.valid || invalidResults.length > 0 || results.length === 0) {
        const detail = invalidResults
          .slice(0, 2)
          .map(result => `${result.url || t('输入内容')}：${result.error || t('无法识别')}`)
          .join('；')
        const error = detail || data?.error || t('直播间链接未通过验证')
        setLoading(false)
        setRoomUrlValidation({ status: 'error', message: error })
        message.error(error)
        return
      }

      const normalizedUrls = results.map(result => result.normalized_url || result.url || '').filter(Boolean)
      if (normalizedUrls.length !== results.length) {
        const error = t('验证结果缺少有效链接，请重新输入后再试')
        setLoading(false)
        setRoomUrlValidation({ status: 'error', message: error })
        message.error(error)
        return
      }

      const firstResult = results[0]
      const validatedMessage = results.length === 1
        ? (firstResult.warning || `${firstResult.message || t('链接验证通过')}${firstResult.streamer ? `：${firstResult.streamer}` : ''}`)
        : t('{count} 个直播间链接均已验证通过，正在添加', { count: results.length })
      setRoomUrlValidation({ status: 'success', message: validatedMessage })

      pendingAddCountRef.current = normalizedUrls.length
      pendingAddHadErrorRef.current = false
      normalizedUrls.forEach(validatedUrl => {
        const sent = send('add_room', { url: validatedUrl })
        if (sent) {
          pendingRoomSavesRef.current += 1
        } else {
          pendingAddHadErrorRef.current = true
          pendingAddCountRef.current -= 1
        }
      })
      if (pendingAddCountRef.current === 0) {
        setLoading(false)
        setRoomUrlValidation({ status: 'error', message: t('后端未连接，已取消添加') })
      }
    }))

    unsubs.push(on('add_room_response', (data: { success?: boolean; error?: string; room_id?: string }) => {
      const failed = data?.success === false || !!data?.error
      if (failed) {
        pendingAddHadErrorRef.current = true
        if (pendingRoomSavesRef.current > 0) {
          pendingRoomSavesRef.current -= 1
        }
        message.error(data.error || t('添加房间失败'))
      }

      if (pendingAddCountRef.current > 0) {
        pendingAddCountRef.current -= 1
        if (pendingAddCountRef.current === 0) {
          setLoading(false)
          if (pendingAddHadErrorRef.current) {
            setUrl(pendingAddUrlRef.current)
            setRoomUrlValidation({
              status: 'error',
              message: t('链接验证已通过，但部分房间添加失败，请根据提示重试'),
            })
          } else {
            setUrl('')
            setRoomUrlValidation({ status: 'success', message: t('链接有效，直播间已添加') })
          }
          pendingAddUrlRef.current = ''
        }
      } else {
        setLoading(false)
        if (failed && pendingAddUrlRef.current) {
          setUrl(pendingAddUrlRef.current)
        }
        pendingAddUrlRef.current = ''
      }
    }))

    unsubs.push(on('remove_room_response', (data: { error?: string }) => {
      if (data?.error && pendingRoomSavesRef.current > 0) {
        pendingRoomSavesRef.current -= 1
      }
    }))

    return () => unsubs.forEach(u => u())
  }, [on, send])

  // 监听导出完成事件，更新导出队列状态
  useExportProgressListeners({
    on,
    send,
    setExportProgressMap,
    exportProgressPendingRef,
    exportProgressFlushTimerRef,
    exportProgressStatusPendingRef,
    pendingExportJobIdsRef,
  })

  // 添加房间
  const handleAddRoom = async () => {
    if (loading) return
    const input = url.trim()
    const parsed = parseRoomUrlsForValidation(input)
    if (parsed.error) {
      setRoomUrlValidation({ status: 'error', message: parsed.error })
      message.warning(parsed.error)
      return
    }

    const requestId = `validate-room-${Date.now()}-${++_operationCounter}`
    pendingValidationRequestRef.current = requestId
    pendingAddUrlRef.current = input
    pendingAddHadErrorRef.current = false
    pendingAddCountRef.current = 0
    setLoading(true)
    setRoomUrlValidation({
      status: 'checking',
      message: parsed.urls.length > 1
        ? t('正在验证 {count} 个直播间链接…', { count: parsed.urls.length })
        : t('正在连接平台验证直播间链接…'),
    })
    const sent = send('validate_room_urls', {
      urls: parsed.urls,
      request_id: requestId,
    })
    if (!sent) {
      pendingValidationRequestRef.current = ''
      setLoading(false)
      setRoomUrlValidation({ status: 'error', message: t('后端未连接，无法验证直播间链接') })
    }
  }

  // 连接 / 断开 / 录制 / 预览 / 静音 / 删除（抽 hook，依赖稳定）
  const {
    handleConnect,
    handleDisconnect,
    handleToggleMute,
    handleStartRecord,
    handleStopRecord,
    handleTogglePreview,
    handleFullscreen,
    handleCollapse,
    handleRemove,
  } = useRoomActions({
    send,
    setExpandedRoomId,
    setSelectedRoomIds,
    pendingRoomSavesRef,
  })

  // 选择房间（支持 Ctrl/Shift 多选）
  const handleSelect = useCallback((roomId: string, e: React.MouseEvent) => {
    // 选择房间
    const currentRooms = useAppStore.getState().rooms
    const roomIndex = currentRooms.findIndex(r => r.room_id === roomId)

    if (e.ctrlKey || e.metaKey) {
      // Ctrl+Click: toggle selection
      setSelectedRoomIds(prev => {
        const next = new Set(prev)
        if (next.has(roomId)) {
          next.delete(roomId)
        } else {
          next.add(roomId)
        }
        return next
      })
      setLastClickedIndex(roomIndex)
    } else if (e.shiftKey && lastClickedIndex !== null) {
      // Shift+Click: range selection
      const start = Math.min(lastClickedIndex, roomIndex)
      const end = Math.max(lastClickedIndex, roomIndex)
      const rangeIds = currentRooms.slice(start, end + 1).map(r => r.room_id)
      setSelectedRoomIds(new Set(rangeIds))
      setLastClickedIndex(roomIndex)
    } else {
      // Normal click: single selection
      setSelectedRoomIds(new Set([roomId]))
      setLastClickedIndex(roomIndex)
    }
  }, [lastClickedIndex])

  // Checkbox 多选切换（无需 Ctrl 键，点击即切换选中/取消）
  const handleToggleMultiSelect = useCallback((roomId: string, e: React.MouseEvent) => {
    const currentRooms = useAppStore.getState().rooms
    const roomIndex = currentRooms.findIndex(r => r.room_id === roomId)

    if (e.shiftKey && lastClickedIndex !== null) {
      // Shift+Click on checkbox: range selection
      const start = Math.min(lastClickedIndex, roomIndex)
      const end = Math.max(lastClickedIndex, roomIndex)
      const rangeIds = currentRooms.slice(start, end + 1).map(r => r.room_id)
      setSelectedRoomIds(prev => {
        const next = new Set(prev)
        rangeIds.forEach(id => next.add(id))
        return next
      })
    } else {
      // Normal click on checkbox: toggle selection
      setSelectedRoomIds(prev => {
        const next = new Set(prev)
        if (next.has(roomId)) {
          next.delete(roomId)
        } else {
          next.add(roomId)
        }
        return next
      })
    }
    setLastClickedIndex(roomIndex)
  }, [lastClickedIndex])

  // 批量录制（绑定快捷键 Ctrl+R，需二次确认以防误触）
  const handleBatchRecord = useCallback(() => {
    const connectableRooms = useAppStore.getState().rooms.filter(r => r.is_connected && !r.is_recording)
    if (connectableRooms.length === 0) {
      message.info(t('没有可录制的房间'))
      return
    }
    const spec = recordingSpecFromSettings(useAppStore.getState().settings)
    let selectedSpec = spec
    modal.confirm({
      title: t('选择批量录制规格（{count} 个房间）', { count: connectableRooms.length }),
      icon: null,
      width: 620,
      content: (
        <RecordingSpecSelector
          initial={spec}
          onChange={(next) => { selectedSpec = next }}
        />
      ),
      okText: t('开始批量录制'),
      cancelText: t('取消'),
      onOk: () => {
        connectableRooms.forEach(r => {
          useAppStore.getState().updateRoom(r.room_id, { is_recording_starting: true, last_error: '' })
          send('start_recording', { room_id: r.room_id, recording_spec: selectedSpec })
        })
      },
    })
  }, [send, modal])

  // 批量停止（绑定快捷键 Ctrl+Shift+R，需二次确认以防误触）
  const handleBatchStop = useCallback(() => {
    const recordingRooms = useAppStore.getState().rooms.filter(r => r.is_recording)
    if (recordingRooms.length === 0) {
      message.info(t('没有正在录制的房间'))
      return
    }
    // 批量停止
    const continuousStatus = useAppStore.getState().continuousAnalysisStatus
    const analyzing = Boolean(continuousStatus?.running)
    modal.confirm({
      title: t('确认批量停止'),
      content: analyzing
        ? t('将停止 {count} 个房间的录制。持续分析将收尾并将回合入列待确认，请勿立刻停止分析', { count: recordingRooms.length })
        : t('将停止 {count} 个房间的录制', { count: recordingRooms.length }),
      okText: t('确认停止'),
      cancelText: t('取消'),
      okButtonProps: { danger: true },
      onOk: () => {
        // REC-01：多房时用**一条**批量消息，而不是并发发 N 条 stop_recording。
        // WS 连接是串行处理消息的（server.py 的 await dispatch），N 条 stop 会
        // 在服务端逐个执行、每个都要等编排线程把该房停完 —— 实测每路约 4 秒。
        if (recordingRooms.length > 1) {
          send('stop_recording_batch', { room_ids: recordingRooms.map(r => r.room_id) })
        } else {
          send('stop_recording', { room_id: recordingRooms[0].room_id })
        }
      },
    })
  }, [send, modal])

  // 获取 MSE player 的当前播放位置
  const getPreviewCurrentTime = useCallback((roomId: string): number => {
    const registry = window.__msePlayers
    const entry = registry?.[roomId]
    if (entry?.player?.videoElement) {
      return entry.player.videoElement.currentTime
    }
    return 0
  }, [])

  /**
   * 目标房间处于本地回看通道时，把**录制轴**秒换算为回看播放器时间轴秒。
   * 返回 null 表示该房间不在回看通道（调用方按直播轴处理）。
   */
  const reviewPlayerTimeFor = useCallback((rid: string, recordingAxisSec: number): number | null => {
    const ui = useAppStore.getState().uiState[rid]
    if (ui?.preview_channel !== 'review') return null
    // 回看播放器的 currentTime 是本地文件原始 PTS，轴偏移为负值
    return Math.max(0, recordingAxisSec - (ui.review_offset_sec ?? 0))
  }, [])

  const resolveReviewSeekEdge = useCallback((targets: Set<string>): number => {
    const refId = referenceRoomId || selectedRoomId || [...targets][0]
    if (!refId) return Math.max(lastContentEndRef.current, 1)
    const refRoom = rooms.find(r => r.room_id === refId)
    if (!isRecordingReviewMode(refRoom?.preview_mode)) {
      return Math.max(lastContentEndRef.current, 1)
    }
    const hint = computeRecordedDurationHint(refRoom, continuousAnalysisStatus?.recorded_duration)
    // 回看播放器时间轴是本地文件原始 PTS：先叠加带符号轴偏移得到录制轴秒，
    // 否则右沿会被撑到 PTS 基座量级（时间线整段失真）。
    const reviewAxisPos = getPreviewCurrentTime(refId) + (Number(refRoom?.preview_review_start_sec) || 0)
    return resolveRecordingReviewSpan(
      reviewAxisPos,
      hint,
      getRoomMediaDuration(refId),
      refRoom?.mark_in,
      refRoom?.mark_out,
    )
  }, [
    referenceRoomId, selectedRoomId, rooms,
    continuousAnalysisStatus?.recorded_duration, getPreviewCurrentTime,
  ])

  // 直接控制 MSE player 的 video 元素（Electron 模式下后端无法控制 MSE video）
  /**
   * 直接控制 MSE player 的 video 元素。
   *
   * `opts.axisSec`：本次跳转在**显示轴**上的目标秒（时间线刻度值）。
   * 回看入口必须用它换算录制轴——不能用 `t` 反推：`t` 是播放器轴，
   * 一旦 `recording_to_preview_delta` 缺失/过期，反推会得到越界目标，
   * 表现为"轴切到回看但画面迟迟不出"。
   */
  const mseSeek = useCallback((roomId: string, time: number, opts?: { quiet?: boolean; axisSec?: number }) => {
    const t = Math.max(0, time)
    const quiet = opts?.quiet === true || timelineScrubbingRef.current
    if (!quiet) {
      // seek 日志仅在非 scrub 时输出（已移除 console.log 降噪）
    }
    // UI 播放头立即跟上；超出缓冲也不回弹到直播沿
    scrubOverrideRef.current[roomId] = t
    lastPreviewPositionsRef.current = { ...lastPreviewPositionsRef.current, [roomId]: t }
    writePlayhead(roomId, t)
    // scrub 中时间线用本地 dragTime，跳过父级 setState 避免整页重渲染卡光标
    if (!quiet) {
      setPreviewPositions(prev => ({ ...prev, [roomId]: t }))
      setTimelineFollowLive(false)
      const ctx = useAppStore.getState().timelineContext
      const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
      if (status === 'ready' && ctx?.room_snapshots[roomId]) {
        try {
          writeDisplayPlayhead(previewToCommon(ctx, roomId, t))
        } catch {
          writeDisplayPlayhead(t)
        }
      } else {
        const roomState = useAppStore.getState().rooms.find(r => r.room_id === roomId)
        writeDisplayPlayhead(
          usesLocalRecordingAxis(roomState)
            ? (previewToRecordingLocal(roomState, t) ?? t)
            : t,
        )
      }
    }

    const registry = window.__msePlayers
    const video = registry?.[roomId]?.player?.videoElement as HTMLVideoElement | undefined
    const player = registry?.[roomId]?.player
    const hasBuffer = Boolean(video && video.buffered.length > 0)
    const bufStart = hasBuffer ? video!.buffered.start(0) : null
    const bufEnd = hasBuffer ? video!.buffered.end(video!.buffered.length - 1) : null
    // 「能点的范围 = 真能回放的范围」：边界容差内的落点一律按缓冲内处理并收进缓冲
    // 内侧——分片边界/浮点误差常让“刚好点在左沿或右沿”越界零点几秒，旧实现会把它
    // 判成缓冲外，白跑一趟重量级的本地文件回看（预览区显示「正在准备回看…」）。
    if (video && bufStart != null && bufEnd != null && isWithinSeekRange(t, bufStart, bufEnd)) {
      const safe = clampSeekToRange(t, bufStart, bufEnd)
      try {
        player?.markSeeked?.()
        video.currentTime = safe
      } catch { /* seek 可能被浏览器拒绝 */ }
    } else if (!quiet) {
      player?.markSeeked?.()
      // 非拖动回放（点击切片/标记/跳转）缓冲外：如果存在录制文件，切换到
      // 录制文件回看（recording_review）并按目标秒数起播，而不是只回退到
      // MSE 直播缓冲边缘（通常只有数秒到数十秒）。
      // **无直播缓冲**（预览尚未出画/已停/出错）时同样允许进回看：此前整个
      // 分支被 `buffered.length > 0` 挡住，表现为"点回看没反应"。
      const st = useAppStore.getState()
      const roomState = st.rooms.find(r => r.room_id === roomId)

      // 回看来源：录制中的镜像文件优先（moov 一次写定的 fMP4），否则用录制文件本身
      const canReview = Boolean(roomState?.dvr_output_path || roomState?.record_output_path)
      if (canReview) {
        let recTime = t
        const ctx = st.timelineContext
        const status = getAlignStatus(ctx, st.timelineInvalidated)
        if (opts?.axisSec != null && Number.isFinite(opts.axisSec)) {
          // 首选：调用方给了显示轴刻度（时间线点击/拖拽/标记都是这个值）
          if (status === 'ready' && ctx?.room_snapshots[roomId]) {
            try {
              recTime = commonToRecording(ctx, roomId, opts.axisSec)
            } catch {
              recTime = opts.axisSec
            }
          } else {
            recTime = opts.axisSec
          }
        } else if (status === 'ready' && ctx?.room_snapshots[roomId]) {
          try {
            const common = previewToCommon(ctx, roomId, t)
            recTime = commonToRecording(ctx, roomId, common)
          } catch { /* 保持 t */ }
        } else {
          recTime = Math.max(
            0,
            previewToRecordingLocal(roomState, t)
              ?? (t - (roomState?.content_offset ?? 0)),
          )
        }
        const reviewSource = roomState?.dvr_output_path || roomState?.record_output_path || ''
        // 已在回看且目标位置未变：忽略重复点击（换位置由 store 的 seekSec 变化驱动重建）
        const reviewUi = st.uiState[roomId]
        if (reviewUi?.preview_channel === 'review' && reviewUi.review_path === reviewSource
          && Math.abs((reviewUi.review_seek_sec ?? -1) - recTime) < 0.05) {
          return
        }
        console.info(
          `[Workbench] seek ${t.toFixed(1)}s 超出直播缓冲 `
          + `[${bufStart != null && bufEnd != null ? `${bufStart.toFixed(1)}, ${bufEnd.toFixed(1)}` : '无缓冲'}]，`
          + `切换到本地文件回看 @${recTime.toFixed(1)}s`,
        )
        // 播放头兜底值必须记在**录制轴**（回看播放器轴会按 preview_review_start_sec
        // 换算回录制轴再比较）。写成显示轴/预览轴的值时，usePlayheadSampling 的
        // 0.35s 释放条件永不满足，播放头会被钉死在进入位置（实测 9 分钟不动）。
        scrubOverrideRef.current[roomId] = Math.max(0, recTime)
        // 方案 A：回看 = 本地文件读取，不再请求后端起流/建会话
        useAppStore.getState().enterReview(roomId, {
          path: reviewSource,
          seekSec: Math.max(0, recTime),
        })
        return
      }
      if (video && bufStart != null && bufEnd != null) {
        // 没有可回看文件时：clamp 到当前连续有效缓冲起点，保证平滑回放且不暂停。
        const fallback = clampSeekToRange(t, bufStart, bufEnd)
        try {
          video.currentTime = fallback
          player?.markSeeked?.()
          player?.resumePlayback?.(true)
        } catch { /* ignore */ }
        console.info(
          `[Workbench] seek ${t.toFixed(1)}s 超出缓冲 [${bufStart.toFixed(1)}, ${bufEnd.toFixed(1)}]，平滑回退到 ${fallback.toFixed(1)}s`,
        )
      }
      // 无缓冲且无录制文件：仅保留播放头/时间线 UI 的写入（下方 send('seek') 仍照发）
    }
    // scrub 中不刷 WebSocket seek，松手后再同步
    if (!quiet) {
      send('seek', { room_id: roomId, time: t })
    }
  }, [send])

  const mseTogglePlayPause = useCallback((roomId: string) => {
    const registry = window.__msePlayers
    const player = registry?.[roomId]?.player
    if (player) {
      if (player.state === 'paused' || player.videoElement?.paused) {
        player.resumePlayback?.(true)
      } else {
        player.pause()
      }
    }
    send('toggle_play_pause', { room_id: roomId })
  }, [send])

  /** 浏览器原生全屏：对房间的 <video> 元素 requestFullscreen / exitFullscreen 切换 */
  const handleBrowserFullscreen = useCallback((roomId: string) => {
    const video = window.__msePlayers?.[roomId]?.player?.videoElement
    if (!video) return
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {
        console.warn('[Workbench] exitFullscreen failed', roomId)
      })
    } else if (typeof video.requestFullscreen === 'function') {
      video.requestFullscreen().catch((err) => {
        console.warn('[Workbench] requestFullscreen failed:', roomId, err)
      })
    }
  }, [])

  // 时间线跳转（多选时按 content_offset 调整每房间 seek 位置）
  const resolveSeekTargets = useCallback((): Set<string> => {
    if (selectedRoomIds.size > 0) return selectedRoomIds
    if (selectedRoomId) return new Set([selectedRoomId])
    if (referenceRoomId) return new Set([referenceRoomId])
    // P3-2：时间线轴显示的是自动绑定的房间，seek 必须落在同一个房间，否则「看到的轴」
    // 与「实际跳转的房间」不一致（旧实现退到 rooms[0]，可能不是用户正在看的那一路）。
    if (autoBoundRoomId) return new Set([autoBoundRoomId])
    if (rooms[0]?.room_id) return new Set([rooms[0].room_id])
    return new Set()
  }, [selectedRoomIds, selectedRoomId, referenceRoomId, autoBoundRoomId, rooms])

  const enterTimelineLive = useCallback((targets?: Set<string>) => {
    const ids = targets && targets.size > 0 ? targets : resolveSeekTargets()
    const roomList = useAppStore.getState().rooms
    const hasNoDvrTargets = targetsIncludeNoDvrMode(ids, roomList)
    const skippedNoDvr: string[] = []
    const dvrIds: string[] = []
    const restoreLiveIds: string[] = []
    const ui = useAppStore.getState().uiState
    ids.forEach(rid => {
      const room = roomList.find(r => r.room_id === rid)
      if (ui[rid]?.preview_channel === 'review') {
        // 本地文件回看（方案 A）：退出回看通道即可回到直播，无需后端复位
        restoreLiveIds.push(rid)
      } else if (isNoDvrPreviewMode(room?.preview_mode)) {
        // degraded（主播离线且无预览）：没有实时沿可跳
        skippedNoDvr.push(rid)
      } else {
        dvrIds.push(rid)
      }
    })
    if (dvrIds.length === 0 && restoreLiveIds.length === 0) return
    if (hasNoDvrTargets && skippedNoDvr.length > 0) {
      message.info(t('部分房间为回看模式，未跳转直播沿'), 3)
    }
    scrubOverrideRef.current = {}
    setFrozenWindowStart(null)
    setTimelineFollowLive(true)
    timelineScrubbingRef.current = false
    setTimelineScrubbing(false)
    // 退出本地回看：通道状态完全由前端 store 持有，不存在后端残留导致"回不去"
    restoreLiveIds.forEach(rid => {
      useAppStore.getState().exitReview(rid)
      // live preview sink 在回看期间保持运行，无需重新 enable_preview
    })
    const registry = window.__msePlayers
    ;[...dvrIds, ...restoreLiveIds].forEach(rid => {
      const entry = registry?.[rid]
      // 必须取 live 播放器：回看期间 registry.player 指向 review 播放器
      const player = entry?.live ?? entry?.player
      const video = player?.videoElement as HTMLVideoElement | undefined
      const bufferedLength = video?.buffered?.length ?? 0
      const bufferedStart = bufferedLength > 0 ? video!.buffered.start(0) : null
      const bufferedEnd = bufferedLength > 0 ? video!.buffered.end(bufferedLength - 1) : null
      console.info('[Workbench] 直播按钮诊断', {
        roomId: rid,
        hasPlayer: Boolean(player),
        bufferedStart,
        bufferedEnd,
        readyState: video?.readyState ?? null,
      })
      if (player && typeof player.goLive === 'function') {
        player.goLive()
      } else if (video && bufferedLength > 0 && bufferedEnd != null) {
        video.currentTime = Math.max(0, bufferedEnd - 0.5)
        video.play().catch(() => {})
      }
    })
  }, [resolveSeekTargets, send])

  const handleTimelineSeek = useCallback((time: number) => {
    const targets = resolveSeekTargets()
    const scrubbing = timelineScrubbingRef.current
    if (!scrubbing) {
      // 时间线跳转日志已移除降噪
    }
    if (targets.size === 0) return

    const roomList = useAppStore.getState().rooms
    const noDvr = targetsIncludeNoDvrMode(targets, roomList)
    const edge = noDvr ? resolveReviewSeekEdge(targets) : Math.max(lastContentEndRef.current, 1)
    // 不可拖过直播沿；贴右容差内视为回 Live（recording_review 无 Live 沿）
    const clamped = Math.max(0, Math.min(time, edge))
    // 早于当前 MSE 缓冲的位置交给 mseSeek() 切换到录制文件回看，
    // 不能在这里直接拉回直播沿。
    if (!scrubbing && !noDvr && edge - clamped <= LIVE_EDGE_TOLERANCE_SEC) {
      enterTimelineLive(targets)
      return
    }

    if (!scrubbing) setTimelineFollowLive(false)
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    // scrub 中只预览一路 video，多路正式落点在松手时同步
    const seekIds = scrubbing ? [[...targets][0]].filter(Boolean) : [...targets]
    seekIds.forEach(rid => {
      const reviewTime = reviewPlayerTimeFor(rid, clamped)
      if (reviewTime != null) {
        mseSeek(rid, reviewTime, { quiet: scrubbing, axisSec: clamped })
        return
      }
      if (status === 'ready' && ctx?.room_snapshots[rid]) {
        mseSeek(rid, Math.max(0, commonToPreview(ctx, rid, clamped)), { quiet: scrubbing, axisSec: clamped })
        return
      }
      const room = roomList.find(r => r.room_id === rid)
      const offset = room?.content_offset ?? 0
      const previewTime = targets.size === 1 && usesLocalRecordingAxis(room)
        ? (recordingToPreviewLocal(room, clamped) ?? clamped)
        : clamped - offset
      mseSeek(rid, Math.max(0, previewTime), { quiet: scrubbing, axisSec: clamped })
    })
  }, [resolveSeekTargets, enterTimelineLive, mseSeek, dvrStart, resolveReviewSeekEdge])

  // 稳定 onHighlightClick 引用，避免每次渲染新建内联箭头击穿 ControlBar 的 memo 比较器
  const handleHighlightClick = useCallback((h: { start: number; end: number }) => {
    setCommonMarkIn(h.start)
    setCommonMarkOut(h.end)
    handleTimelineSeek(h.start)
  }, [setCommonMarkIn, setCommonMarkOut, handleTimelineSeek])

  const handleTimelineScrubStart = useCallback((ws: number) => {
    // 冻结真实左缘；一拖即退出 Live
    setFrozenWindowStart(Math.max(0, ws))
    timelineScrubbingRef.current = true
    setTimelineScrubbing(true)
    setTimelineFollowLive(false)
  }, [])

  const handleTimelineScrubEnd = useCallback((finalTime?: number) => {
    timelineScrubbingRef.current = false
    setTimelineScrubbing(false)
    const targets = resolveSeekTargets()
    const roomList = useAppStore.getState().rooms
    const noDvr = targetsIncludeNoDvrMode(targets, roomList)
    const edge = noDvr ? resolveReviewSeekEdge(targets) : Math.max(lastContentEndRef.current, 1)
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)

    let playhead = finalTime
    if (playhead == null) {
      const rid = referenceRoomId
        || selectedRoomId
        || (selectedRoomIds.size > 0 ? [...selectedRoomIds][0] : null)
        || roomList[0]?.room_id
        || null
      if (!rid) return
      playhead = lastPreviewPositionsRef.current[rid] ?? 0
      if (status === 'ready' && ctx?.room_snapshots[rid]) {
        try {
          playhead = previewToCommon(ctx, rid, playhead)
        } catch { /* 保持 preview 轴 */ }
      }
    }

    const clamped = Math.max(0, Math.min(playhead, edge))
    // 早于 DVR 左边界的位置保留给录制文件回看，不应回弹直播沿。
    if (!noDvr && edge - clamped <= LIVE_EDGE_TOLERANCE_SEC) {
      enterTimelineLive(targets)
      return
    }
    setTimelineFollowLive(false)
    // 正式落点：写 UI + WS（拖拽过程不 seek，仅松手一次）
    targets.forEach(targetRid => {
      const reviewTime = reviewPlayerTimeFor(targetRid, clamped)
      if (reviewTime != null) {
        mseSeek(targetRid, reviewTime, { axisSec: clamped })
        return
      }
      if (status === 'ready' && ctx?.room_snapshots[targetRid]) {
        mseSeek(targetRid, Math.max(0, commonToPreview(ctx, targetRid, clamped)), { axisSec: clamped })
        return
      }
      const room = roomList.find(r => r.room_id === targetRid)
      const offset = room?.content_offset ?? 0
      const previewTime = targets.size === 1 && usesLocalRecordingAxis(room)
        ? (recordingToPreviewLocal(room, clamped) ?? clamped)
        : clamped - offset
      mseSeek(targetRid, Math.max(0, previewTime), { axisSec: clamped })
    })
  }, [referenceRoomId, selectedRoomId, selectedRoomIds, enterTimelineLive, resolveSeekTargets, mseSeek, dvrStart, resolveReviewSeekEdge])

  // 添加到切片列表
  const handleAddClip = useCallback((roomId: string) => {
    const currentRooms = useAppStore.getState().rooms
    const currentClips = useAppStore.getState().clips
    const room = currentRooms.find(r => r.room_id === roomId)
    if (!room?.record_output_path) {
      message.warning(t('请先开始录制后再添加切片'))
      return
    }
    // 构造口径（含 exact / approximate 判定）收在 `utils/manualClip`，
    // 与批量导出拦近似切片的 `isApproximateClip` 共用同一套判据。
    const newClip = room ? buildManualClip(room, countManualClips(currentClips, roomId) + 1) : null
    if (newClip) {
      addClip(newClip)
      message.success(t('已添加到切片列表'))
    } else {
      message.warning(t('请先设置入点和出点'))
    }
  }, [addClip])

  // ── 稳定的 ControlBar / RoomCard 回调 ──

  const handleControlPlayPause = useCallback(() => {
    // 控制栏播放/暂停
    selectedRoomIds.forEach(rid => mseTogglePlayPause(rid))
  }, [selectedRoomIds, mseTogglePlayPause])

  /** 相对当前播放头步进（公共轴同步各房）；后退退出 Live，贴右回 Live */
  const handleSeekByDelta = useCallback((delta: number) => {
    const targets = resolveSeekTargets()
    if (targets.size === 0) return
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    const roomList = useAppStore.getState().rooms
    const noDvr = targetsIncludeNoDvrMode(targets, roomList)
    const edge = noDvr ? resolveReviewSeekEdge(targets) : Math.max(lastContentEndRef.current, 1)
    if (status === 'ready' && ctx) {
      const refId = pickReferenceRoomId(ctx, selectedRoomIds, selectedRoomId)
      if (!refId) return
      const commonT = previewToCommon(ctx, refId, getPreviewCurrentTime(refId)) + delta
      const clamped = Math.max(0, Math.min(commonT, edge))
      if (!noDvr && edge - clamped <= LIVE_EDGE_TOLERANCE_SEC) {
        enterTimelineLive(targets)
        return
      }
      setTimelineFollowLive(false)
      targets.forEach(rid => {
        if (!ctx.room_snapshots[rid]) return
        mseSeek(rid, Math.max(0, commonToPreview(ctx, rid, clamped)))
      })
      return
    }
    const anyId = [...targets][0]
    // 本地回看通道：当前时刻先换算到录制轴，步进后再换算回回看播放器时间轴
    if (useAppStore.getState().uiState[anyId]?.preview_channel === 'review') {
      setTimelineFollowLive(false)
      targets.forEach(rid => {
        const offsetSec = useAppStore.getState().uiState[rid]?.review_offset_sec ?? 0
        const curAxis = getPreviewCurrentTime(rid) + offsetSec
        const nextAxis = Math.max(0, Math.min(curAxis + delta, edge))
        mseSeek(rid, Math.max(0, nextAxis - offsetSec))
      })
      return
    }
    const next = Math.max(0, Math.min(getPreviewCurrentTime(anyId) + delta, edge))
    if (!noDvr && edge - next <= LIVE_EDGE_TOLERANCE_SEC) {
      enterTimelineLive(targets)
      return
    }
    setTimelineFollowLive(false)
    targets.forEach(rid => {
      const cur = getPreviewCurrentTime(rid)
      mseSeek(rid, Math.max(0, Math.min(cur + delta, edge)))
    })
  }, [selectedRoomIds, selectedRoomId, getPreviewCurrentTime, mseSeek, resolveSeekTargets, enterTimelineLive, dvrStart, resolveReviewSeekEdge])

  const handleControlSeekBack = useCallback(() => {
    handleSeekByDelta(-10)
  }, [handleSeekByDelta])

  const handleControlSeekFwd = useCallback(() => {
    handleSeekByDelta(10)
  }, [handleSeekByDelta])

  const handleNudgeMark = useCallback((which: 'in' | 'out', delta: number) => {
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    if (status === 'ready' && ctx) {
      const base = which === 'in' ? commonMarkInRef.current : commonMarkOutRef.current
      if (base == null) {
        message.warning(which === 'in' ? t('请先设置入点') : t('请先设置出点'))
        return
      }
      const next = Math.max(0, base + delta)
      if (which === 'in') setCommonMarkIn(next)
      else setCommonMarkOut(next)
      selectedRoomIds.forEach(rid => {
        if (!ctx.room_snapshots[rid]) return
        const local = commonToPreview(ctx, rid, next)
        send(which === 'in' ? 'set_mark_in' : 'set_mark_out', { room_id: rid, time: local, live: false })
      })
      return
    }
    selectedRoomIds.forEach(rid => {
      const room = useAppStore.getState().rooms.find(r => r.room_id === rid)
      const base = which === 'in' ? room?.mark_in : room?.mark_out
      if (base == null) return
      const next = Math.max(0, base + delta)
      send(which === 'in' ? 'set_mark_in' : 'set_mark_out', { room_id: rid, time: next, live: false })
    })
  }, [selectedRoomIds, send])

  const applyPlaybackRate = useCallback((rate: number) => {
    selectedRoomIds.forEach(rid => {
      const registry = window.__msePlayers
      const video = registry?.[rid]?.player?.videoElement as HTMLVideoElement | undefined
      if (video) {
        try { video.playbackRate = rate } catch { /* ignore */ }
      }
    })
  }, [selectedRoomIds])

  const handleSetPlaybackRate = useCallback((rate: PlaybackRate) => {
    setPlaybackRate(rate)
    applyPlaybackRate(rate)
  }, [applyPlaybackRate])

  const handleCyclePlaybackRate = useCallback((dir: 1 | -1) => {
    const idx = PLAYBACK_RATE_STEPS.indexOf(playbackRate)
    const nextIdx = Math.max(0, Math.min(PLAYBACK_RATE_STEPS.length - 1, (idx < 0 ? 1 : idx) + dir))
    const next = PLAYBACK_RATE_STEPS[nextIdx] as PlaybackRate
    handleSetPlaybackRate(next)
  }, [playbackRate, handleSetPlaybackRate])

  const ensureNotAligning = useCallback((): boolean => {
    if (!aligning) return true
    message.warning(t('正在对齐，请稍候'))
    return false
  }, [aligning])

  const ensureMarkPreviewReady = useCallback((): boolean => {
    const registry = window.__msePlayers
    const roomList = useAppStore.getState().rooms
    for (const rid of selectedRoomIds) {
      const room = roomList.find(r => r.room_id === rid)
      const hasVideo = !!registry?.[rid]?.player?.videoElement
      if (!room?.preview_enabled || !hasVideo) {
        message.warning(t('请先开启预览再标记入出点'))
        return false
      }
    }
    return true
  }, [selectedRoomIds])

  const handleControlMarkIn = useCallback(() => {
    if (!ensureNotAligning()) return
    if (!ensureMarkPreviewReady()) return
    // 控制栏设置入点
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    if (selectedRoomIds.size >= 2 && status !== 'ready') {
      message.warning(t('多房间未对齐：各房入出点按各自预览时间标记，导出可能不同步。建议先「一键对齐」'), 4)
    }
    if (status === 'ready' && ctx) {
      const refId = pickReferenceRoomId(ctx, selectedRoomIds, selectedRoomId)
      if (!refId) return
      const commonT = previewToCommon(ctx, refId, getPreviewCurrentTime(refId))
      setCommonMarkIn(commonT)
      selectedRoomIds.forEach(rid => {
        if (!ctx.room_snapshots[rid]) return
        const local = commonToPreview(ctx, rid, commonT)
        send('set_mark_in', { room_id: rid, time: local, live: true })
      })
      return
    }
    selectedRoomIds.forEach(rid => {
      const time = getPreviewCurrentTime(rid)
      send('set_mark_in', { room_id: rid, time, live: true })
    })
  }, [selectedRoomIds, send, getPreviewCurrentTime, selectedRoomId, ensureNotAligning, ensureMarkPreviewReady])

  const handleControlMarkOut = useCallback(() => {
    if (!ensureNotAligning()) return
    if (!ensureMarkPreviewReady()) return
    // 控制栏设置出点
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    if (status === 'ready' && ctx) {
      const refId = pickReferenceRoomId(ctx, selectedRoomIds, selectedRoomId)
      if (!refId) return
      const commonT = previewToCommon(ctx, refId, getPreviewCurrentTime(refId))
      setCommonMarkOut(commonT)
      selectedRoomIds.forEach(rid => {
        if (!ctx.room_snapshots[rid]) return
        const local = commonToPreview(ctx, rid, commonT)
        send('set_mark_out', { room_id: rid, time: local, live: true })
      })
      return
    }
    selectedRoomIds.forEach(rid => {
      const time = getPreviewCurrentTime(rid)
      send('set_mark_out', { room_id: rid, time, live: true })
    })
  }, [selectedRoomIds, send, getPreviewCurrentTime, selectedRoomId, ensureNotAligning, ensureMarkPreviewReady])

  const handleControlAddClip = useCallback(async () => {
    if (!ensureNotAligning()) return
    if (selectedRoomIds.size === 0) return
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    if (status === 'ready' && ctx && commonMarkIn != null && commonMarkOut != null && commonMarkIn < commonMarkOut) {
      // BUG-03：这里曾用 `if (!ctx.clip_ready)` 做本地预检 —— 但 ctx 是「对齐那一刻」
      // 缓存的对象，录制开始后后端已把 clip_ready 置 True 却不会回写它，于是
      // 「先对齐、后录制」的场景永远被拦（提示「请确认各房间正在录制」，而各房
      // 实际都在录制），用户必须重新对齐一次才能加切片。
      //
      // 判据只保留后端一处：`create_clip_snapshot` 的 handler 会用**最新** ctx 校验
      // 并返回 CLIP_NOT_READY（见 timeline_handlers.py）。前端据错误码给提示即可，
      // 不再维护第二份可能过期的真值。
      const targetIds = [...selectedRoomIds].filter(rid => {
        const room = useAppStore.getState().rooms.find(r => r.room_id === rid)
        return !!room?.record_output_path && !!ctx.room_snapshots[rid]
      })
      if (targetIds.length === 0) {
        message.warning(t('请先开始录制后再添加切片'))
        return
      }
      try {
        const res = await sendRequest({ send, on }, 'create_clip_snapshot', {
          timeline_id: ctx.timeline_id,
          common_start: commonMarkIn,
          common_end: commonMarkOut,
          target_room_ids: targetIds,
          source: 'manual',
        }) as {
          success?: boolean
          clips?: Array<{
            clip_id: string
            room_id: string
            common_start: number
            common_end: number
            recording_start_sec?: number | null
            recording_end_sec?: number | null
          }>
          error?: string
          failed_room?: string
        }
        if (!res?.success || !res.clips?.length) {
          const code = String(res?.error || '')
          if (code === 'CLIP_NOT_READY') {
            // UI-04：可操作的说法。BUG-03 修复后后端会在录制就绪时推
            // timeline_updated，这条提示只应在「确实还没开始录制」时出现。
            message.warning(t('录制尚未就绪，请稍候或点击「一键对齐」后再试'))
          } else if (code === 'RANGE_UNAVAILABLE') {
            message.error(t('时间范围不可用: {room}', { room: res?.failed_room ?? '' }))
          } else {
            message.error(code || t('创建切片失败'))
          }
          return
        }
        const store = useAppStore.getState()
        // 序号按房间各自累加：曾经用全局下标 i，两间房同时添加会让第二间跳号
        const manualIndexes = distributeManualIndexes(
          res.clips,
          rid => countManualClips(store.clips, rid),
        )
        res.clips.forEach((c, i) => {
          const room = store.rooms.find(r => r.room_id === c.room_id)
          addClip({
            start: c.common_start,
            end: c.common_end,
            common_start: c.common_start,
            common_end: c.common_end,
            recording_start_sec: c.recording_start_sec ?? null,
            recording_end_sec: c.recording_end_sec ?? null,
            label: formatManualClipLabel(room?.streamer_name ?? c.room_id, manualIndexes[i]),
            room_id: c.room_id,
            clip_id: c.clip_id,
            clip_snapshot_id: c.clip_id,
            timeline_id: ctx.timeline_id,
            source: 'manual',
            mark_precision: 'exact',
          })
        })
        message.success(t('已添加 {count} 个切片', { count: res.clips.length }))
      } catch (err) {
        console.error('[Workbench] create_clip_snapshot 失败:', err)
        message.error(t('创建切片失败'))
      }
      return
    }
    // 控制栏添加切片
    selectedRoomIds.forEach(rid => handleAddClip(rid))
  }, [selectedRoomIds, handleAddClip, addClip, commonMarkIn, commonMarkOut, send, on, ensureNotAligning])

  const handleGoLive = useCallback(() => {
    const targets = resolveSeekTargets()
    if (targets.size === 0) return
    // 统一收口：本地回看房间由 enterTimelineLive 退出回看并回直播沿，
    // degraded（离线）房间在其内部提示"无实时沿"。
    enterTimelineLive(targets)
  }, [resolveSeekTargets, enterTimelineLive])

  const handleExpandedPreviewSeek = useCallback((roomId: string, requestedTime: number) => {
    const room = useAppStore.getState().rooms.find(item => item.room_id === roomId)
    const range = getRoomBufferedRange(roomId)
    let target = Math.max(0, requestedTime)
    if (range && !isNoDvrPreviewMode(room?.preview_mode)) {
      // 只限制不能越过当前直播沿/缓冲右端；早于缓冲左端的位置保留给
      // mseSeek() 自动切到录制文件回看。
      target = Math.min(range.end, target)
      if (range.end - target <= LIVE_EDGE_TOLERANCE_SEC) {
        enterTimelineLive(new Set([roomId]))
        return
      }
    }
    setTimelineFollowLive(false)
    setFrozenWindowStart(null)
    scrubOverrideRef.current[roomId] = target
    const next = { ...lastPreviewPositionsRef.current, [roomId]: target }
    lastPreviewPositionsRef.current = next
    setPreviewPositions(next)
    mseSeek(roomId, target, { axisSec: Math.max(0, requestedTime) })
  }, [enterTimelineLive, mseSeek])

  // Phase 3: 音频对齐结果监听器
  useEffect(() => {
    const unsub = on('align_preview_audio_response', (data: any) => {
      const backgroundRefresh = alignmentBackgroundRef.current
      alignmentInFlightRef.current = false
      alignmentBackgroundRef.current = false
      if (alignmentWatchdogRef.current) {
        clearTimeout(alignmentWatchdogRef.current)
        alignmentWatchdogRef.current = null
      }
      setAligning(false)
      message.destroy('align')
      if (!data?.success || !data?.offsets) {
        console.warn('[Workbench] 音频对齐失败:', data?.error, data?.scores)
        const err = String(data?.error || '')
        if (err.includes('公共时间轴创建失败') || err.includes('公共时间轴未就绪')) {
          message.warning(t('公共时间轴未就绪'))
          setTimelineContext(null)
          setTimelineInvalidated(true)
        } else if (err.includes('可信对齐不足')) {
          const scores = (data?.scores || {}) as Record<string, number>
          const vals = Object.values(scores).map(v => Number(v) || 0)
          const best = vals.length ? Math.max(...vals) : 0
          message.warning(
            t('未精确对齐：声音匹配度不足（最高置信度 {pct}%）。请确认各房间在播同一场、音量正常，并停在直播沿后重试', { pct: Math.round(best * 100) }),
          )
        } else {
          message.warning(t('未精确对齐：{err}，导出可能不同步（已用本地时间）', { err: err || t('对齐计算失败') }))
        }
        return
      }
      if (!data.timeline) {
        message.warning(t('公共时间轴未就绪'))
        setTimelineContext(null)
        setTimelineInvalidated(true)
        return
      }
      if (data.timeline) {
        setTimelineContext(data.timeline)
        setTimelineInvalidated(false)
        setCommonMarkIn(null)
        setCommonMarkOut(null)
      }
      const offsets = data.offsets as Record<string, number>
      const scores = (data.scores || {}) as Record<string, number>
      const referenceRoomId = data.reference_room_id as string
      const registry = window.__msePlayers
      const alignmentTrustThreshold = 0.3
      let alignedCount = 0
      let lowConfidenceCount = 0
      const trustedScores: number[] = []
      const aligningRoomIds = Array.from(aligningRoomIdsRef.current)
      aligningRoomIds.forEach((rid: string) => {
        const offset = offsets[rid]
        if (offset === undefined) return
        const score = scores[rid] ?? 0
        if (score < alignmentTrustThreshold) {
          lowConfidenceCount++
          send('set_content_offset', { room_id: rid, offset: 0 })
          return
        }

        trustedScores.push(score)
        // 回传 content_offset 到后端（用于导出时补偿）
        send('set_content_offset', { room_id: rid, offset })

        const video = registry?.[rid]?.player?.videoElement as HTMLVideoElement | undefined
        const outcome = applyAlignmentSeek(video, offset)
        // no-buffer / seek-failed 不计入"已对齐"：报出来的数量必须真的动过播放头
        if (outcome === 'seeked' || outcome === 'negligible') alignedCount++
      })

      const avgScore = trustedScores.length > 0
        ? trustedScores.reduce((a, b) => a + b, 0) / trustedScores.length
        : 0
      console.log(
        '[Workbench] 音频对齐完成: aligned=' + alignedCount
        + ', lowConfidence=' + lowConfidenceCount
        + ', avgScore=' + avgScore.toFixed(3),
      )

      const fastRoomIds = aligningRoomIds.filter((rid: string) => {
        const offset = offsets[rid]
        const score = scores[rid] ?? 0
        return offset !== undefined && score >= alignmentTrustThreshold && offset > 0.05 && rid !== referenceRoomId
      })

      if (avgScore > 0 && avgScore < 0.5) {
        // UI-03：置信度低时明确建议人工确认画面，而不是让用户以为已经对齐好了。
        message.warning(t('对齐置信度偏低（{pct}%），建议先确认各画面内容一致', { pct: Math.round(avgScore * 100) }))
      } else if (lowConfidenceCount > 0) {
        message.warning(
          t('{aligned} 个直播间已对齐，{low} 个置信度不足已跳过', { aligned: alignedCount, low: lowConfidenceCount }),
        )
      } else if (!backgroundRefresh) {
        message.success(
          // UI-03：去掉「精确」二字。对齐只是音频互相关的一次估计，实测误差
          // 87–171ms（计划报告 §6.5），且切片端到端残余可达 1.4s（BUG-08 未修）。
          // 说「已对齐 N 个直播间（置信度 X%）」是如实的；说「精确」不是。
          t('已对齐 {aligned} 个直播间（置信度 {pct}%）', { aligned: alignedCount, pct: Math.round(avgScore * 100) }),
        )
      }

      if (fastRoomIds.length > 0 && !backgroundRefresh) {
        message.info({
          content: (
            <span>
              {t('检测到 {count} 个快房间，', { count: fastRoomIds.length })}
              <Button
                type="link"
                size="small"
                style={{ padding: '0 4px' }}
                onClick={() => {
                  fastRoomIds.forEach(rid => {
                    send('set_preview_muted', { room_id: rid, muted: true })
                  })
                  message.success(t('已静音 {count} 个快房间', { count: fastRoomIds.length }))
                }}
              >
                {t('点击静音')}
              </Button>
            </span>
          ),
          duration: 6,
        })
      }
    })
    return () => {
      unsub()
      if (alignmentWatchdogRef.current) {
        clearTimeout(alignmentWatchdogRef.current)
        alignmentWatchdogRef.current = null
      }
      alignmentInFlightRef.current = false
      alignmentBackgroundRef.current = false
    }
  }, [on, send, setTimelineContext, setTimelineInvalidated])

  const seekAlignmentRoomsToLive = useCallback(async (
    roomIds: Set<string>,
  ): Promise<boolean> => {
    const registry = window.__msePlayers
    if (!registry) return false
    let anyBuffered = false
    await Promise.all([...roomIds].map(async rid => {
      const entry = registry?.[rid]
      const player = entry?.player
      const video = player?.videoElement as HTMLVideoElement | undefined
      if (!video || video.buffered.length === 0) return
      anyBuffered = true
      const end = video.buffered.end(video.buffered.length - 1)
      const targetTime = Math.max(0, end - 0.5)
      if (Math.abs(video.currentTime - targetTime) < 0.8) {
        video.play().catch(() => {})
        return
      }
      if (player && typeof player.goLive === 'function') {
        player.goLive()
      } else {
        try { video.currentTime = targetTime } catch { /* ignore */ }
        video.play().catch(() => {})
      }
      await new Promise<void>(resolve => {
        let settled = false
        const onSeeked = () => {
          if (settled) return
          settled = true
          video.removeEventListener('seeked', onSeeked)
          clearTimeout(timer)
          resolve()
        }
        const timer = setTimeout(() => {
          if (settled) return
          settled = true
          video.removeEventListener('seeked', onSeeked)
          resolve()
        }, 1500)
        video.addEventListener('seeked', onSeeked)
      })
    }))
    if (anyBuffered && roomIds.size >= 2) {
      await new Promise(resolve => setTimeout(resolve, 350))
    }
    return anyBuffered
  }, [])

  const captureAndSendAlignment = useCallback(async (
    roomIds: Set<string>,
    backgroundRefresh = false,
  ): Promise<boolean> => {
    if (roomIds.size < 2 || alignmentInFlightRef.current) return false
    const registry = window.__msePlayers
    if (!registry) return false

    alignmentInFlightRef.current = true
    alignmentBackgroundRef.current = backgroundRefresh
    setAligning(true)
    aligningRoomIdsRef.current = new Set(roomIds)
    if (!backgroundRefresh) {
      message.loading({ content: t('采集预览音频并对齐（约 8 秒）...'), key: 'align', duration: 0 })
    }

    try {
      const aligner = getAligner()
      const previewAlignDuration = 8.0
      const captureFailures: CaptureFailure[] = []
      const capturePromises = [...roomIds].map(async rid => {
        const entry = registry?.[rid]
        const video = (
          entry?.player?.videoElement
          ?? document.querySelector(`video[data-room-id="${rid}"]`)
        ) as HTMLVideoElement | null | undefined
        if (!video) {
          captureFailures.push({ roomId: rid, reason: 'no_video' })
          return null
        }
        const pcm = await aligner.captureAudio(rid, video, previewAlignDuration)
        const captureDiagnostics = aligner.getLastCaptureDiagnostics(rid)
        if (!pcm) {
          captureFailures.push({
            roomId: rid,
            reason: captureDiagnostics?.reason ?? 'unknown',
            diagnostics: captureDiagnostics,
          })
          return null
        }
        const buffered = video.buffered
        // 记录“读取 currentTime 的同一时刻”作为该路音频捕获结束的墙钟时间。
        // 后端用它换成本机 monotonic，避免把不同时刻结束的捕获统一锚到请求接收时刻。
        const currentTime = video.currentTime
        const captureEndEpochMs = Date.now()
        return {
          room_id: rid,
          sample_rate: 16000,
          pcm_base64: aligner.base64Encode(pcm),
          diagnostics: {
            current_time: currentTime,
            capture_end_epoch_ms: captureEndEpochMs,
            buffer_start: buffered.length ? buffered.start(0) : null,
            buffer_end: buffered.length ? buffered.end(buffered.length - 1) : null,
            ingest_mode: entry?.ingestMode || 'unknown',
            ready_state: captureDiagnostics?.ready_state ?? video.readyState,
            has_audio_track: captureDiagnostics?.has_audio_track ?? true,
            rms: captureDiagnostics?.rms ?? null,
            sample_count: captureDiagnostics?.sample_count ?? pcm.length,
            capture_reason: captureDiagnostics?.reason ?? 'ok',
          },
        }
      })
      const results = (await Promise.all(capturePromises)).filter((r): r is {
        room_id: string
        sample_rate: number
        pcm_base64: string
        diagnostics: {
          current_time: number
          capture_end_epoch_ms: number
          buffer_start: number | null
          buffer_end: number | null
          ingest_mode: string
          ready_state: number
          has_audio_track: boolean
          rms: number | null
          sample_count: number
          capture_reason: string
        }
      } => r !== null)
      if (results.length < 2) {
        alignmentInFlightRef.current = false
        alignmentBackgroundRef.current = false
        setAligning(false)
        message.destroy('align')
        const roomNameMap = new Map<string, string>()
        rooms.forEach(r => {
          roomNameMap.set(r.room_id, r.streamer || r.title || r.room_id.slice(0, 8))
        })
        const failureSummary = formatCaptureFailureSummary(captureFailures, roomNameMap)
        console.warn('[Workbench] 音频捕获不足诊断', {
          selectedRooms: [...roomIds],
          capturedRooms: results.map(r => r.room_id),
          captureFailures,
          failureSummary,
        })
        if (!backgroundRefresh) {
          message.warning(t('未精确对齐：有效音频不足——{summary}', { summary: failureSummary }), 8)
        }
        return false
      }
      // 采集可能短暂触碰 muted/play；发送前把各房预览拉回播放，避免一端卡死拖垮对齐等待
      for (const rid of roomIds) {
        try {
          registry?.[rid]?.player?.resumePlayback?.(true)
        } catch (e) {
          console.warn('[Workbench] resumePlayback after capture failed:', rid, e)
        }
      }
      const queued = send('align_preview_audio', { rooms: results })
      if (!queued) {
        alignmentInFlightRef.current = false
        alignmentBackgroundRef.current = false
        setAligning(false)
        message.destroy('align')
        return false
      }
      alignmentWatchdogRef.current = setTimeout(() => {
        alignmentInFlightRef.current = false
        alignmentBackgroundRef.current = false
        alignmentWatchdogRef.current = null
        setAligning(false)
        message.destroy('align')
        if (!backgroundRefresh) {
          message.warning(t('音频对齐响应超时，请重试'))
        }
      }, 30000)
      return true
    } catch (err) {
      alignmentInFlightRef.current = false
      alignmentBackgroundRef.current = false
      setAligning(false)
      message.destroy('align')
      console.error('[Workbench] 音频对齐异常:', err)
      if (!backgroundRefresh) {
        message.warning(t('未精确对齐：音频捕获异常，导出可能不同步（已用本地时间）'))
      }
      return false
    }
  }, [send])

  // 公共轴失效后的自动重新对齐：持续分析运行中且所有目标房都在直播沿时，
  // 静默重新采集音频对齐，尽快恢复公共轴（预览重启/画质切换会导致失效）。
  useEffect(() => {
    autoRealignRef.current = () => {
      const ca = useAppStore.getState().continuousAnalysisStatus
      if (!ca?.running) return
      const targets = (ca.target_room_ids || []).filter(Boolean)
      if (targets.length < 2) return
      if (alignmentInFlightRef.current) return
      const registry = window.__msePlayers
      const allAtLiveEdge = targets.every(rid => {
        const video = registry?.[rid]?.player?.videoElement as HTMLVideoElement | undefined
        if (!video || video.buffered.length === 0) return false
        const liveEdge = video.buffered.end(video.buffered.length - 1)
        const room = useAppStore.getState().rooms.find(item => item.room_id === rid)
        const allowedLag = Math.max(2.5, Math.abs(room?.content_offset ?? 0) + 1.5)
        return liveEdge - video.currentTime <= allowedLag
      })
      if (!allAtLiveEdge) return
      void (async () => {
        const roomSet = new Set(targets)
        const ready = await seekAlignmentRoomsToLive(roomSet)
        if (ready) {
          await captureAndSendAlignment(roomSet, true)
        }
      })()
    }
  }, [captureAndSendAlignment, seekAlignmentRoomsToLive])

  const handleAlignLive = useCallback(async () => {
    if (selectedRoomIds.size === 0) return
    if (alignmentInFlightRef.current) {
      message.info(t('音频对齐正在进行中'))
      return
    }
    // 一键对齐
    const registry = window.__msePlayers
    if (!registry) {
      console.warn('[Workbench] 一键对齐被拦截：window.__msePlayers 注册表不存在')
      return
    }

    if (selectedRoomIds.size < 2) {
      console.warn('[Workbench] 一键对齐被拦截：选中房间 < 2，仅同步预览进度', [...selectedRoomIds])
      message.info(t('已同步预览进度（单房间无需音频对齐）'))
      return
    }

    const missingPreview = [...selectedRoomIds].filter((rid) => {
      const entry = registry[rid]
      const video = (
        entry?.player?.videoElement
        ?? document.querySelector(`video[data-room-id="${rid}"]`)
      ) as HTMLVideoElement | null | undefined
      return !video
    })
    if (missingPreview.length > 0) {
      const names = missingPreview.map((rid) => {
        const room = rooms.find((r) => r.room_id === rid)
        return room?.streamer || room?.title || rid.slice(0, 8)
      })
      console.warn('[Workbench] 一键对齐被拦截：以下房间无预览 <video>', missingPreview, names)
      message.warning(
        t('未精确对齐：以下房间未开预览（需先点预览出画面）：{names}', { names: names.join('、') }),
        6,
      )
      return
    }

    // Phase 1: 各房间独立跳到自己的直播沿。禁止共用 currentTime 绝对值。
    const anyBuffered = await seekAlignmentRoomsToLive(new Set(selectedRoomIds))
    if (!anyBuffered && selectedRoomIds.size >= 2) {
      console.warn('[Workbench] 一键对齐被拦截：所有选中房间预览均无缓冲（buffered.length === 0）')
      message.warning(t('未精确对齐：预览缓冲未就绪，请等画面开始播放后再试'))
      return
    }

    // Phase 2: 并行音频捕获 + 后端多特征计算
    await captureAndSendAlignment(new Set(selectedRoomIds), false)
  }, [selectedRoomIds, captureAndSendAlignment, seekAlignmentRoomsToLive, rooms])

  // 持续分析期间定期复核对齐。仅在所有目标房都贴近直播沿时运行，
  // 用户正在 DVR 回看时跳过，避免后台 seek 打断操作。
  const continuousAlignmentTargetKey = (
    continuousAnalysisStatus?.target_room_ids || []
  ).join('|')
  useEffect(() => {
    if (!continuousAnalysisStatus?.running) return
    const targetRoomIds = continuousAlignmentTargetKey.split('|').filter(Boolean)
    if (targetRoomIds.length < 2) return

    const refreshAlignment = () => {
      if (alignmentInFlightRef.current) return
      // 不再要求窗口失焦：聚焦时也允许后台复核对齐。直播沿门槛（allAtLiveEdge）已
      // 保证用户 DVR 回看/精修时自动跳过；音频采集为无声 AudioWorklet，不打扰观看。
      // 旧逻辑仅在窗口隐藏/失焦时复核，实测多房间持续分析全程窗口聚焦 → 对齐漂移
      // 从不对齐复核，副房 content_offset 长期过期，映射切片随时间再次错位。
      const registry = window.__msePlayers
      const allAtLiveEdge = targetRoomIds.every(rid => {
        const video = registry?.[rid]?.player?.videoElement as HTMLVideoElement | undefined
        if (!video || video.buffered.length === 0) return false
        const liveEdge = video.buffered.end(video.buffered.length - 1)
        const room = useAppStore.getState().rooms.find(item => item.room_id === rid)
        // 快房间会按 content_offset 主动落后直播沿；该正常同步量不算 DVR 回看。
        const allowedLag = Math.max(2.5, Math.abs(room?.content_offset ?? 0) + 1.5)
        return liveEdge - video.currentTime <= allowedLag
      })
      if (!allAtLiveEdge) {
        console.info('[Workbench] 跳过持续分析后台重对齐：至少一路不在直播沿')
        return
      }
      void (async () => {
        const roomSet = new Set(targetRoomIds)
        const ready = await seekAlignmentRoomsToLive(roomSet)
        if (ready) {
          await captureAndSendAlignment(roomSet, true)
        }
      })()
    }

    const interval = setInterval(refreshAlignment, 10 * 60 * 1000)
    // 停录收尾（finalizing）时立即复核一次：尾部回合的副房映射使用最新偏移，
    // 避免「最后几回合入列即错位」（用户收尾时通常正在窗口内操作，旧逻辑必跳过）。
    if (continuousAnalysisStatus?.phase === 'finalizing' && !finalizeRecheckRef.current) {
      finalizeRecheckRef.current = true
      refreshAlignment()
    } else if (continuousAnalysisStatus?.phase !== 'finalizing') {
      finalizeRecheckRef.current = false
    }
    return () => clearInterval(interval)
  }, [
    continuousAnalysisStatus?.running,
    continuousAnalysisStatus?.phase,
    continuousAlignmentTargetKey,
    captureAndSendAlignment,
    seekAlignmentRoomsToLive,
  ])

  // 拖拽中：仅本地更新显示，不发 WS（松手才 commit）
  const handleMarkerDrag = useCallback((type: 'in' | 'out', time: number) => {
    setLocalDragMark({ type, time })
  }, [])

  const handleMarkerDragEnd = useCallback((type: 'in' | 'out', time: number) => {
    setLocalDragMark(null)  // 清除本地拖拽显示
    // 标记拖拽结束
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)
    if (status === 'ready' && ctx) {
      if (type === 'in') setCommonMarkIn(time)
      else setCommonMarkOut(time)
      selectedRoomIds.forEach(rid => {
        if (!ctx.room_snapshots[rid]) return
        const local = commonToPreview(ctx, rid, time)
        send(type === 'in' ? 'set_mark_in' : 'set_mark_out', { room_id: rid, time: local, live: false })
      })
      if (selectedRoomIds.size > 0) {
        const refId = pickReferenceRoomId(ctx, selectedRoomIds, selectedRoomId)
        if (refId) mseSeek(refId, Math.max(0, commonToPreview(ctx, refId, time)))
      }
      return
    }
    selectedRoomIds.forEach(rid => {
      const room = useAppStore.getState().rooms.find(r => r.room_id === rid)
      const previewTime = reviewPlayerTimeFor(rid, time)
        ?? (selectedRoomIds.size === 1 && usesLocalRecordingAxis(room)
          ? (recordingToPreviewLocal(room, time) ?? time)
          : time)
      if (type === 'in') {
        send('set_mark_in', { room_id: rid, time: previewTime, live: false })
      } else {
        send('set_mark_out', { room_id: rid, time: previewTime, live: false })
      }
    })
    if (selectedRoomIds.size > 0) {
      const rid = [...selectedRoomIds][0]
      const room = useAppStore.getState().rooms.find(r => r.room_id === rid)
      const previewTime = reviewPlayerTimeFor(rid, time)
        ?? (selectedRoomIds.size === 1 && usesLocalRecordingAxis(room)
          ? (recordingToPreviewLocal(room, time) ?? time)
          : time)
      mseSeek(rid, previewTime, { axisSec: time })
    }
    message.info(t('近似定位：拖拽标记可能偏差数秒，精确导出请用 I / O 键'), 3)
  }, [selectedRoomIds, send, mseSeek, selectedRoomId])

  const handleDeleteMarker = useCallback((type: 'in' | 'out') => {
    // 删除标记
    if (type === 'in') setCommonMarkIn(null)
    else setCommonMarkOut(null)
    selectedRoomIds.forEach(rid => {
      if (type === 'in') {
        send('set_mark_in', { room_id: rid, time: null })
      } else {
        send('set_mark_out', { room_id: rid, time: null })
      }
    })
    // 列表已反映变化，无需 toast
  }, [selectedRoomIds, send])

  // 删除切片（W8.1：删除前取消相关导出/精修任务）
  const handleDeleteClip = (clipId: string) => {
    // 删除切片
    const clip = clips.find(c => getClipStableId(c) === clipId)
    if (!clip) return
    if (clip.export_status === 'queued' || clip.export_status === 'exporting') {
      if (clip.job_id) {
      // 取消导出任务
        send('cancel_export', { job_id: clip.job_id })
      }
    }
    if (clip.confirm_status === 'refining' && refiningClipId != null) {
      const clipKey = clip.round_key || clip.clip_id || ''
      if (clipKey === refiningClipId) {
        // 取消精修
        send('cancel_refine_clip', {
          room_id: clip.room_id,
          round_key: clipKey,
          start: clip.start,
          end: clip.end,
        })
        setRefiningClipId(null)
      }
    }
    setClips(clips.filter(c => getClipStableId(c) !== clipId))
    setClipSelectedIds(prev => {
      if (!prev.has(clipId)) return prev
      const next = new Set(prev)
      next.delete(clipId)
      return next
    })
  }

  // 导出切片
  const handleExportClip = (clip: ClipSegment) => {
    if (!ensureNotAligning()) return
    // 导出切片
    setPreviewClip(clip)
  }

  // 进入精修：发送 begin_refine_clip，写入 mark_in/out，seek 到入点
  const applySelectClip = (clip: ClipSegment, clipKey: string, oldRefiningClip?: ClipSegment) => {
    if (oldRefiningClip) {
      send('cancel_refine_clip', {
        room_id: oldRefiningClip.room_id,
        round_key: oldRefiningClip.round_key || oldRefiningClip.clip_id || '',
        start: oldRefiningClip.start,
        end: oldRefiningClip.end,
      })
    }
    setRefiningClipId(clipKey)
    const roomId = clip.room_id
    if (roomId) {
      setSelectedRoomIds(new Set([roomId]))
      setSelectedRoomId(roomId)
    }

    const start = clip.start
    const end = clip.end
    const ctx = useAppStore.getState().timelineContext
    const status = getAlignStatus(ctx, useAppStore.getState().timelineInvalidated)

    const clipRoom = useAppStore.getState().rooms.find(r => r.room_id === roomId)
    const toPreview = (rec: number): number => {
      const snap = ctx?.room_snapshots[roomId!]
      if (!snap) return recordingToPreviewLocal(clipRoom, rec) ?? rec
      return rec + snap.recording_to_common_delta - snap.preview_to_common_delta
    }

    const pvStart = toPreview(start)
    const pvEnd = toPreview(end)
    if (status === 'ready' && ctx && roomId) {
      try {
        const commonStart = clip.common_start ?? recordingToCommon(ctx, roomId, start)
        const commonEnd = clip.common_end ?? recordingToCommon(ctx, roomId, end)
        setCommonMarkIn(commonStart)
        setCommonMarkOut(commonEnd)
        // 精修选片只写本房 mark，禁止展开 selectedRoomIds 污染副房
        const targets = roomId ? [roomId] : []
        targets.forEach(rid => {
          const snap = ctx.room_snapshots[rid]
          if (!snap) return
          send('set_mark_in', { room_id: rid, time: commonToPreview(ctx, rid, commonStart), live: false })
          send('set_mark_out', { room_id: rid, time: commonToPreview(ctx, rid, commonEnd), live: false })
        })
        mseSeek(roomId, clip.common_start != null ? commonToPreview(ctx, roomId, clip.common_start) : pvStart)
      } catch {
        setCommonMarkIn(null)
        setCommonMarkOut(null)
        send('set_mark_in', { room_id: roomId, time: pvStart, live: false })
        send('set_mark_out', { room_id: roomId, time: pvEnd, live: false })
        mseSeek(roomId, pvStart)
      }
    } else if (roomId) {
      setCommonMarkIn(null)
      setCommonMarkOut(null)
      send('set_mark_in', { room_id: roomId, time: pvStart, live: false })
      send('set_mark_out', { room_id: roomId, time: pvEnd, live: false })
      mseSeek(roomId, pvStart)
    }

    send('begin_refine_clip', {
      room_id: roomId,
      round_key: clipKey,
      start,
      end,
    })
  }

  const hasRefineMarksChanged = (oldClip: ClipSegment): boolean => {
    const EPS = 0.05
    const st = useAppStore.getState()
    const room = st.rooms.find(r => r.room_id === oldClip.room_id)
    const ctx = st.timelineContext
    const status = getAlignStatus(ctx, st.timelineInvalidated)

    if (status === 'ready' && ctx && commonMarkIn != null && commonMarkOut != null) {
      let start = commonMarkIn
      let end = commonMarkOut
      if (localDragMark) {
        if (localDragMark.type === 'in') start = localDragMark.time
        else end = localDragMark.time
      }
      const origStart = oldClip.common_start ?? oldClip.start
      const origEnd = oldClip.common_end ?? oldClip.end
      return Math.abs(start - origStart) > EPS || Math.abs(end - origEnd) > EPS
    }

    if (room?.mark_in != null && room?.mark_out != null) {
      let start = usesLocalRecordingAxis(room)
        ? (previewToRecordingLocal(room, room.mark_in) ?? room.mark_in)
        : room.mark_in
      let end = usesLocalRecordingAxis(room)
        ? (previewToRecordingLocal(room, room.mark_out) ?? room.mark_out)
        : room.mark_out
      if (localDragMark) {
        if (localDragMark.type === 'in') start = localDragMark.time
        else end = localDragMark.time
      }
      return Math.abs(start - oldClip.start) > EPS || Math.abs(end - oldClip.end) > EPS
    }
    return false
  }

  const handleSelectClip = (clip: ClipSegment) => {
    // 手动切片（非 AI 高光，无 round_key）不进精修，直接提示可导出
    const isManual = clip.source === 'manual' || (!clip.source && !clip.is_ai_highlight && !clip.round_key)
    if (isManual && clip.clip_id) {
      message.info(t('手动切片可直接导出，无需进入精修'))
      return
    }
    if (!clip.round_key && !clip.clip_id) return
    const clipKey = clip.round_key || clip.clip_id || ''
    if (refiningClipId === clipKey) return

    const oldRefiningClip = refiningClipId
      ? clips.find(c => c.round_key === refiningClipId || c.clip_id === refiningClipId)
      : undefined

    if (oldRefiningClip && hasRefineMarksChanged(oldRefiningClip)) {
      modal.confirm({
        title: t('放弃未保存的精修调整？'),
        content: t('当前回合的入出点已修改，切换后将丢弃这些调整。'),
        okText: t('切换'),
        cancelText: t('留在当前'),
        onOk: () => applySelectClip(clip, clipKey, oldRefiningClip),
      })
      return
    }

    applySelectClip(clip, clipKey, oldRefiningClip)
  }

  const handleConfirmClip = (
    clip: ClipSegment,
    opts?: { syncTargets?: boolean; boundsOnly?: boolean },
  ): ClipSegment | null => {
    const clipKey = clip.round_key || clip.clip_id || ''
    const store = useAppStore.getState()
    const room = store.rooms.find(r => r.room_id === clip.room_id)
    const ctx = store.timelineContext
    const status = getAlignStatus(ctx, store.timelineInvalidated)
    const syncTargets = opts?.syncTargets !== false
    const boundsOnly = opts?.boundsOnly === true
    // 仅当前精修条才读时间线 mark；批量确认 pending 必须用该条自身边界，避免串用残留 mark
    const isThisRefining = !boundsOnly && refiningClipId != null &&
      (clip.round_key === refiningClipId || clip.clip_id === refiningClipId)

    const rid = clip.room_id
    const toRecording = (pv: number): number => {
      const snap = ctx?.room_snapshots[rid ?? '']
      if (!snap) return previewToRecordingLocal(room, pv) ?? pv
      return pv - snap.recording_to_common_delta + snap.preview_to_common_delta
    }

    // 边界候选先按原口径换算成录制轴秒数，"取哪一对 + 有效性"交给
    // `utils/clipConfirmPolicy.resolveConfirmBounds`（优先级与 end>start 判据可测）。
    let commonMarks: { start: number; end: number } | null = null
    let roomMarks: { start: number; end: number } | null = null
    if (isThisRefining && status === 'ready' && ctx && rid && commonMarkIn != null && commonMarkOut != null && commonMarkIn < commonMarkOut) {
      try {
        commonMarks = { start: commonToRecording(ctx, rid, commonMarkIn), end: commonToRecording(ctx, rid, commonMarkOut) }
      } catch {
        /* 换算失败即回退房间 mark */
      }
    } else if (isThisRefining && room?.mark_in != null && room?.mark_out != null && room.mark_in < room.mark_out) {
      try {
        roomMarks = { start: toRecording(room.mark_in), end: toRecording(room.mark_out) }
      } catch { /* 保留切片自身边界 */ }
    }
    let dragMark: { type: 'in' | 'out'; time: number } | null = null
    if (isThisRefining && localDragMark) {
      try {
        const moved = status === 'ready' && ctx && rid
          ? commonToRecording(ctx, rid, localDragMark.time)
          : toRecording(localDragMark.time)
        dragMark = { type: localDragMark.type, time: moved }
      } catch { /* 保留前面的结果 */ }
    }
    const bounds = resolveConfirmBounds({
      clipStart: clip.start,
      clipEnd: clip.end,
      refining: isThisRefining,
      commonMarks,
      roomMarks,
      dragMark,
    })
    if (!bounds) {
      message.warning(t('入出点无效，请先调整后再确认'))
      return null
    }
    const { start, end } = bounds

    // 同步范围：本次分析冻结的目标集 > 同对齐组 > 空（禁止退回"所有已连接房"）
    const targetRoomIds = syncTargets
      ? selectSyncTargetRooms({
        clipRoomId: clip.room_id ?? '',
        alignGroupId: store.rooms.find(r => r.room_id === clip.room_id)?.align_group_id,
        analysisTargetRoomIds: continuousTargetRoomIds,
        rooms: store.rooms,
      })
      : []
    send('confirm_highlight_clip', {
      room_id: clip.room_id,
      round_key: clipKey,
      start,
      end,
      target_room_ids: targetRoomIds,
    })
    if (isThisRefining) {
      setRefiningClipId(null)
      setLocalDragMark(null)
    }

    const confirmed: ClipSegment = {
      ...clip,
      start,
      end,
      ...(clip.is_ai_highlight
        ? { recording_start_sec: start, recording_end_sec: end }
        : {}),
      confirm_status: 'user_confirmed',
    }
    // 乐观更新限定同 room_id + 同一条切片；判据在 `utils/clipConfirmPolicy`
    store.setClips(applyConfirmedClipUpdate(store.clips, clip, bounds))
    return confirmed
  }

  const handleConfirmAndExport = (clip: ClipSegment) => {
    // 确认并导出
    const confirmed = handleConfirmClip(clip)
    if (!confirmed) return
    setPreviewClip(confirmed)
  }

  const requestJianyingDraft = useCallback(async (opts: {
    roomIds: string[]
    clips: ClipSegment[]
    includeClips: boolean
    allowSingleFallback?: boolean
    includePending?: boolean
    mainRoomId?: string
  }): Promise<JianyingDraftResult | null> => {
    setJianyingLoading(true)
    try {
      const payload = {
        room_ids: opts.roomIds,
        ...(opts.mainRoomId ? { main_room_id: opts.mainRoomId } : {}),
        include_pending: opts.includePending ?? false,
        clip_ids: opts.clips
          .map(c => c.clip_snapshot_id || c.clip_id)
          .filter(Boolean),
        clips: opts.clips.map(c => ({
          clip_id: c.clip_id,
          clip_snapshot_id: c.clip_snapshot_id,
          round_key: c.round_key,
          room_id: c.room_id,
          label: c.label,
          start: c.start,
          end: c.end,
          common_start: c.common_start,
          common_end: c.common_end,
          mark_in_wallclock: c.mark_in_wallclock,
          mark_out_wallclock: c.mark_out_wallclock,
          recording_start_mono: c.recording_start_mono,
          recording_media_start_mono: c.recording_media_start_mono,
          content_offset: c.content_offset,
          recording_start_sec: c.recording_start_sec,
          recording_end_sec: c.recording_end_sec,
          mark_precision: c.mark_precision,
          confirm_status: c.confirm_status,
          // 赛事审计元数据随切片端到端透传（后端草稿门禁仍以权威快照为准）
          source_profile: c.source_profile,
          broadcast_audit: c.broadcast_audit,
          broadcast_audit_reason: c.broadcast_audit_reason,
          broadcast_excluded_reason: c.broadcast_excluded_reason,
          broadcast_review_required: c.broadcast_review_required,
          start_quality: c.start_quality,
          end_quality: c.end_quality,
          start_review_required: c.start_review_required,
          end_review_required: c.end_review_required,
          duration_anomaly: c.duration_anomaly,
          end_by: c.end_by,
        })),
        options: {
          include_recordings: true,
          include_clips: opts.includeClips,
          text_labels: opts.includeClips,
          vertical: false,
          draft_name: '',
        },
        allow_single_fallback: opts.allowSingleFallback ?? false,
      }
      const res = await sendRequest({ send, on }, 'generate_jianying_draft', payload, 120000) as JianyingDraftResult
      return res
    } catch (err) {
      const msg = err instanceof Error ? err.message : t('剪映草稿生成失败')
      message.error(msg)
      return { success: false, error: msg }
    } finally {
      setJianyingLoading(false)
    }
  }, [send, on])

  const syncDraftSessionUi = useCallback((status?: DraftSessionStatus) => {
    setDraftSessionStatus(status ?? draftSessionRef.current.status)
  }, [])

  const armDraftSession = useCallback((mainRoomId: string, targetRoomIds: string[]) => {
    const s = draftSessionRef.current
    if (!wantAnalysisDraft) {
      s.wantDraft = false
      s.status = 'idle'
      s.clipKeys = new Set()
      s.sawRunning = false
      s.autoFired = false
      s.lastError = undefined
      syncDraftSessionUi('idle')
      return
    }
    s.wantDraft = true
    s.mainRoomId = mainRoomId
    s.targetRoomIds = [...targetRoomIds]
    s.sessionId = `draft-${Date.now()}`
    s.clipKeys = new Set()
    s.sawRunning = false
    s.autoFired = false
    s.lastError = undefined
    s.rearmed = false
    s.status = 'armed'
    syncDraftSessionUi('armed')
  }, [wantAnalysisDraft, syncDraftSessionUi])

  const clearDraftSession = useCallback(() => {
    const s = draftSessionRef.current
    s.wantDraft = false
    s.status = 'idle'
    s.clipKeys = new Set()
    s.sawRunning = false
    s.autoFired = false
    s.lastError = undefined
    syncDraftSessionUi('idle')
  }, [syncDraftSessionUi])

  const trackDraftClipKey = useCallback((clipId?: string, roundKey?: string) => {
    const s = draftSessionRef.current
    if (!s.wantDraft) return
    if (s.status !== 'armed' && s.status !== 'generating' && s.status !== 'failed') return
    if (clipId) s.clipKeys.add(clipId)
    if (roundKey) s.clipKeys.add(roundKey)
  }, [])

  const runAnalysisDraftIfNeeded = useCallback(async (reason: 'auto' | 'retry') => {
    const s = draftSessionRef.current
    if (!s.wantDraft || s.status === 'generating' || s.status === 'done') return
    if (reason === 'auto' && s.status !== 'armed' && s.status !== 'failed') return
    if (reason === 'auto' && s.autoFired && s.status !== 'failed') return

    let sessionClips = useAppStore.getState().clips.filter(c =>
      (c.clip_id && s.clipKeys.has(c.clip_id))
      || (c.round_key && s.clipKeys.has(c.round_key)),
    )
    // 会话补武装场景（应用重启后分析仍在运行）：clip_queued 不会重放，
    // clipKeys 为空 → 按目标房回退收集当前已入列的切片。
    if (sessionClips.length === 0 && s.clipKeys.size === 0
      && s.rearmed && s.targetRoomIds.length > 0) {
      sessionClips = useAppStore.getState().clips.filter(c =>
        c.room_id != null && s.targetRoomIds.includes(c.room_id),
      )
    }
    if (sessionClips.length === 0) {
      message.info(t('无切片，跳过草稿'))
      s.status = 'done'
      syncDraftSessionUi('done')
      return
    }

    if (reason === 'auto') s.autoFired = true
    s.status = 'generating'
    syncDraftSessionUi('generating')

    const res = await requestJianyingDraft({
      roomIds: s.targetRoomIds,
      mainRoomId: s.mainRoomId,
      clips: sessionClips,
      includeClips: true,
      // 自动草稿失败关闭：严禁无条件包含 pending / 未通过赛事审计的切片。
      // 需要包含待确认切片时，用户应通过手工生成（includePending=true）并确认。
      includePending: false,
      allowSingleFallback: false,
    })
    if (res?.success) {
      s.status = 'done'
      s.lastError = undefined
      syncDraftSessionUi('done')
      setJianyingResult(res)
      ;(res.warnings || []).forEach(w => message.warning(w, 4))
    } else {
      s.status = 'failed'
      s.lastError = res?.error || t('剪映草稿生成失败')
      syncDraftSessionUi('failed')
      message.error(s.lastError)
    }
  }, [requestJianyingDraft, syncDraftSessionUi])

  const handleExportMany = (targets: ClipSegment[]) => {
    if (!ensureNotAligning()) return
    if (targets.length === 0) {
      message.warning(t('没有可导出的切片。AI 回合请先确认，或使用单条「确认并导出」'))
      return
    }
    const prepared: ClipSegment[] = []
    for (const clip of targets) {
      const awaitingConfirm = clip.confirm_status === 'pending' || clip.confirm_status === 'refining'
      if (awaitingConfirm) {
        const confirmed = handleConfirmClip(clip, { syncTargets: false, boundsOnly: true })
        if (confirmed) prepared.push(confirmed)
      } else if (canExportForShortcut(clip)) {
        prepared.push(clip)
      }
    }
    if (prepared.length === 0) {
      message.warning(t('没有可导出的切片。AI 回合请先确认，或使用单条「确认并导出」'))
      return
    }
    if (prepared.length === 1) {
      handleExportClip(prepared[0])
      return
    }
    const approxCount = prepared.filter(isApproximateClip).length

    const submitPrepared = async () => {
      const store = useAppStore.getState()
      let queued = 0
      let skipped = 0
      let failed = 0
      for (const [i, clip] of prepared.entries()) {
        const room = store.rooms.find(r => r.room_id === clip.room_id)
        if (!room?.record_output_path) { skipped++; continue }
        const jobId = `export-${Date.now()}-${i}`
        const preset = exportPresetId || useAppStore.getState().appSettings?.default_export_preset || ''
        // 消息类型 / payload / 认领 id 三件事收在 `utils/clipExportFlow`，可逐字段断言
        const request = buildExportRequest(clip, { preset, jobId })
        const snapshotJobId = request.acceptedJobIdFallback
        try {
          const response = await sendRequest({ send, on }, request.type, request.payload,
          ) as {
            success?: boolean
            job_id?: string
            error?: string
            export_start?: number
            export_end?: number
          }
          if (!response?.success) {
            throw new Error(response?.error || t('后端未接受导出任务'))
          }
          const acceptedJobId = response.job_id || snapshotJobId
          const exportedRange = normalizeExportedRange(response.export_start, response.export_end)
          queued += 1
          pendingExportJobIdsRef.current.add(acceptedJobId)
          store.setClips(markClipsQueued(useAppStore.getState().clips, clip, {
            jobId: acceptedJobId, exportedRange,
          }))
        } catch (error) {
          failed += 1
          const errorText = error instanceof Error ? error.message : t('导出请求失败')
          store.setClips(markClipsFailed(useAppStore.getState().clips, clip, errorText))
        }
      }
      if (queued > 0) {
        const skipMsg = skipped > 0 ? t('，跳过 {count}（无录制文件）', { count: skipped }) : ''
        const failedMsg = failed > 0 ? t('，{count} 条入队失败', { count: failed }) : ''
        if (approxCount > 0) {
          message.warning(
            t('含近似定位切片，导出时间可能偏差数秒；精确导出请用 I / O 键标记。已排队 {queued}{skip}{failed}', { queued, skip: skipMsg, failed: failedMsg }),
          )
        } else {
          message.success(t('已排队 {queued}{skip}{failed}', { queued, skip: skipMsg, failed: failedMsg }))
        }
      } else {
        message.warning(t('没有可导出的切片（缺少录制文件）'))
      }
    }
    if (approxCount > 0) {
      modal.confirm({
        title: t('近似定位切片'),
        content: t('所选含 {count} 个近似定位切片，导出时间可能偏差数秒。仍要导出？', { count: approxCount }),
        okText: t('仍要导出'),
        cancelText: t('取消'),
        onOk: submitPrepared,
      })
      return
    }
    submitPrepared()
  }

  // 打开导出的文件
  const handleOpenExportFile = (outputPath: string) => {
    // 打开导出文件
    // 判据必须是**方法**存在：只判 `window.electronAPI` 时，对象在但方法缺失
    // 会抛 TypeError（设置页 getAppVersion 就是这样把整页吃掉的）。
    window.electronAPI?.openPath?.(outputPath)
  }

  const handleConfirmExport = () => {
    if (!ensureNotAligning()) return
    if (!previewClip) return
    const latestClip = previewClip.round_key
      ? useAppStore.getState().clips.find(
          c => c.room_id === previewClip.room_id && c.round_key === previewClip.round_key,
        ) ?? previewClip
      : previewClip
    if (!canExportClipPolicy(latestClip)) {
      message.warning(t('该赛事切片边界仍在审计/复核中：请稍候，或点击【确认导出】完成人工复核后再导出'))
      setPreviewClip(null)
      return
    }
    // 确认导出

    const room = rooms.find(r => r.room_id === latestClip.room_id)
    if (!room) {
      message.error(t('房间不存在'))
      return
    }
    if (!room.record_output_path) {
      message.error(t('该房间没有录制文件，请先开始录制再导出切片'))
      return
    }

    const submitMp4Export = () => {
      _operationCounter++
      const operationId = `op-${Date.now()}-${_operationCounter}`
      const jobId = latestClip.clip_snapshot_id
        ? clipSnapshotJobId(latestClip.clip_snapshot_id)
        : operationId

      const sent = latestClip.clip_snapshot_id
        ? send('export_clip_by_id', {
          clip_id: latestClip.clip_snapshot_id,
          label: latestClip.label,
          preset_id: exportPresetId,
          source: latestClip.is_ai_highlight ? 'ai_highlight' : 'manual',
          operation_id: operationId,
        })
        : send('export_clip', {
          room_id: latestClip.room_id,
          start: latestClip.start,
          end: latestClip.end,
          label: latestClip.label,
          preset_id: exportPresetId,
          job_id: jobId,
          operation_id: operationId,
          source: latestClip.is_ai_highlight ? 'ai_highlight' : 'manual',
          round_key: latestClip.round_key,
          mark_in_wallclock: latestClip.mark_in_wallclock,
          mark_out_wallclock: latestClip.mark_out_wallclock,
          recording_start_mono: latestClip.recording_start_mono,
          recording_media_start_mono: latestClip.recording_media_start_mono,
          content_offset: latestClip.content_offset,
          use_room_marks: false,
        })
      if (!sent) {
        // send()=false ⇒ 断连且 export_clip 不可入队：response 永不会来，
        // 5s 安全网的 get_export_job_status 也不认识这个 job_id ⇒ 必须就地
        // 回滚。否则切片永久卡「排队中」、导出按钮灰掉（CLAUDE.md §8.3，
        // 2026-09-24 修复）。
        const store = useAppStore.getState()
        store.setClips(markClipsFailed(store.clips, latestClip, t('导出提交失败：未连接到后端')))
        message.error(t('导出提交失败：未连接到后端'))
        setPreviewClip(null)
        return
      }
      pendingExportJobIdsRef.current.add(jobId)
      const store = useAppStore.getState()
      store.setClips(store.clips.map(c =>
        c.clip_id === latestClip.clip_id ||
          getClipStableId(c) === getClipStableId(latestClip) ||
          (c.start === latestClip.start && c.end === latestClip.end && c.room_id === latestClip.room_id)
          ? { ...c, job_id: jobId, exported: false, export_status: 'queued', export_error: undefined }
          : c
      ))
      setPreviewClip(null)
      message.info(t('导出任务已提交'))
    }

    if (isApproximateClip(latestClip)) {
      message.warning(t('该切片为近似定位，导出时间可能偏差数秒；精确导出请用 I / O 键标记'))
      modal.confirm({
        title: t('近似定位切片'),
        content: t('该切片为近似定位，导出时间可能偏差数秒；精确导出请用 I / O 键标记。仍要导出？'),
        okText: t('仍要导出'),
        cancelText: t('取消'),
        onOk: submitMp4Export,
      })
      return
    }
    submitMp4Export()
  }

  const handleCancelExportModal = () => {
    setPreviewClip(null)
  }

  const handleCancelExport = useCallback((jobId: string) => {
    send('cancel_export', { job_id: jobId })
  }, [send])

  // ── 选区试听（A-B 真循环：rAF 听播放头） ──
  const loopPreviewRef = useRef(loopPreview)
  loopPreviewRef.current = loopPreview

  const stopLoopPreview = useCallback(() => {
    setLoopPreview(false)
    loopBoundsRef.current = null
    if (loopRafRef.current != null) {
      cancelAnimationFrame(loopRafRef.current)
      loopRafRef.current = null
    }
  }, [])

  const handleToggleLoop = useCallback(() => {
    if (loopPreviewRef.current) {
      // 停止循环试听
      stopLoopPreview()
      return
    }

    const state = useAppStore.getState()
    const ctx = state.timelineContext
    const status = getAlignStatus(ctx, state.timelineInvalidated)
    const ids = selectedRoomIds.size > 0
      ? [...selectedRoomIds]
      : (state.selectedRoomId ? [state.selectedRoomId] : [])
    if (ids.length === 0) return

    let markIn: number | null = null
    let markOut: number | null = null
    const useCommon = status === 'ready' && !!ctx
    if (useCommon && commonMarkIn != null && commonMarkOut != null) {
      markIn = commonMarkIn
      markOut = commonMarkOut
    } else {
      const room = state.rooms.find(r => r.room_id === ids[0])
      markIn = room?.mark_in ?? null
      markOut = room?.mark_out ?? null
    }
    if (markIn == null || markOut == null || markIn >= markOut) {
      message.warning(t('请先设置入点和出点'))
      return
    }

    loopBoundsRef.current = { in: markIn, out: markOut, common: useCommon }

    if (useCommon && ctx) {
      ids.forEach(rid => {
        if (!ctx.room_snapshots[rid]) return
        mseSeek(rid, Math.max(0, commonToPreview(ctx, rid, markIn!)))
        ;window.__msePlayers?.[rid]?.player?.resumePlayback?.(true)
      })
    } else {
      ids.forEach(rid => {
        mseSeek(rid, markIn!)
        ;window.__msePlayers?.[rid]?.player?.resumePlayback?.(true)
      })
    }

    setLoopPreview(true)
    // 开始循环试听

    const tick = () => {
      if (!loopPreviewRef.current) {
        loopRafRef.current = null
        return
      }
      const bounds = loopBoundsRef.current
      if (!bounds) {
        loopRafRef.current = null
        return
      }
      const st = useAppStore.getState()
      const c = st.timelineContext
      const probeId = ids[0]
      let cur: number
      if (bounds.common && c?.room_snapshots[probeId]) {
        cur = previewToCommon(c, probeId, getPreviewCurrentTime(probeId))
      } else {
        cur = getPreviewCurrentTime(probeId)
      }
      if (cur >= bounds.out - 0.04) {
        if (bounds.common && c) {
          ids.forEach(rid => {
            if (!c.room_snapshots[rid]) return
            mseSeek(rid, Math.max(0, commonToPreview(c, rid, bounds.in)))
          })
        } else {
          ids.forEach(rid => mseSeek(rid, bounds.in))
        }
      }
      loopRafRef.current = requestAnimationFrame(tick)
    }
    loopRafRef.current = requestAnimationFrame(tick)
  }, [mseSeek, selectedRoomIds, commonMarkIn, commonMarkOut, getPreviewCurrentTime, stopLoopPreview])

  // Cleanup loop on unmount
  useEffect(() => {
    return () => {
      if (loopRafRef.current != null) cancelAnimationFrame(loopRafRef.current)
    }
  }, [])
  // 同步分析导出启用条件：多选≥2 + 所有选中房间 align_group_id 一致非空 + 有录制文件
  const selectedRoomList = rooms.filter(r => selectedRoomIds.has(r.room_id))
  const currentTargetIds = selectedRoomIds.size > 0
    ? [...selectedRoomIds]
    : (selectedRoomId ? [selectedRoomId] : [])
  const currentTargetRoomList = rooms.filter(r => currentTargetIds.includes(r.room_id))
  const continuousTargetRooms = rooms.filter(r => continuousTargetRoomIds.includes(r.room_id))
  const targetHasRecordings = currentTargetRoomList.every(r => r.record_output_path)
  const targetAlignGroupReady = currentTargetRoomList.length <= 1 || (() => {
    const groups = new Set(currentTargetRoomList.map(r => r.align_group_id || ''))
    return groups.size === 1 && !groups.has('')
  })()
  const analysisEnabled = currentTargetRoomList.length >= 1
    && targetHasRecordings
    && targetAlignGroupReady
  const analysisNeedsAlign = currentTargetRoomList.length >= 1
    && targetHasRecordings
    && !targetAlignGroupReady

  useEffect(() => {
    if (!continuousModalOpen || continuousAnalyzing) return
    const nextIds = currentTargetIds
    setContinuousTargetRoomIds(nextIds)
    setContinuousMainRoom(prev =>
      prev && nextIds.includes(prev) ? prev : (nextIds[0] ?? null),
    )
  }, [continuousModalOpen, continuousAnalyzing, selectedRoomIds, selectedRoomId])
  const analysisTooltip = currentTargetRoomList.length < 1
    ? t('请先选择要分析的房间')
    : !targetHasRecordings
      ? t('选中房间需先有录制文件，请先开始录制')
      : !targetAlignGroupReady
        ? currentTargetRoomList.length > 1
          ? t('多房间分析需先点击「一键对齐」，且各房间对齐组一致（仅缓冲区对齐不可用于分析）')
          : t('请先点击一键对齐')
        : t('分析主直播间高光，按对齐偏移映射导出')

  const scrollToAlignButton = useCallback(() => {
    alignButtonRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    message.info(t('请点击上方「一键对齐」完成多房间同步'))
  }, [])

  const handleResumeFinalization = useCallback((roomId: string) => {
    const current = useAppStore.getState().continuousAnalysisStatus
    const queued = send('resume_continuous_finalization', {
      main_room_id: roomId,
      finalization_job_id: current?.finalization_job_id,
      target_room_ids: current?.target_room_ids?.length
        ? current.target_room_ids
        : [roomId],
      mode: current?.mode || 'valorant_round',
      game: 'valorant',
      valorant_profile: current?.valorant_profile || 'broadcast',
    })
    if (!queued) return
    setContinuousAnalyzing(true)
    setContinuousRoomId(roomId)
    continuousActiveRoomRef.current = roomId
    setContinuousAnalysisStatus({
      ...(current || { running: false }),
      running: true,
      room_id: roomId,
      phase: 'finalizing',
      status: 'finalizing',
      finalization_state: 'finalizing',
      analysis_stage: t('正在恢复收尾扫描…'),
      updated_at: Math.floor(Date.now() / 1000),
    })
    message.info(t('正在恢复收尾扫描…'))
  }, [send, setContinuousAnalysisStatus, t])

  // 分析导出确认（持续分析 / 同步分析导出 合并）
  const handleConfirmAnalysisExport = () => {
    if (!continuousMainRoom) {
      message.warning(t('请选择主直播间'))
      return
    }
    const targetRoomIds = continuousTargetRoomIds.length > 0
      ? continuousTargetRoomIds
      : [...selectedRoomIds]
    const targetRooms = rooms.filter(r => targetRoomIds.includes(r.room_id))
    if (targetRooms.length === 0) {
      message.warning(t('请先选择房间'))
      return
    }
    if (!targetRooms.every(r => r.record_output_path)) {
      message.error(t('选中房间缺少录制文件'))
      return
    }
    if (!targetRoomIds.includes(continuousMainRoom)) {
      message.error(t('主直播间必须在目标房间中'))
      return
    }
    if (targetRooms.length > 1) {
      const groupSet = new Set(targetRooms.map(r => r.align_group_id || ''))
      if (groupSet.size !== 1 || groupSet.has('')) {
        message.error(t('多房间分析需要先一键对齐，且对齐组一致'))
        return
      }
    }

    if (analysisIsContinuous) {
      if (!isContinuousAnalysisModeAllowed(analysisGameType, true)) {
        message.error(t('持续分析目前只支持无畏契约回合，请改选无畏契约或取消持续分析'))
        return
      }
      if (!targetRooms.every(r => r.is_recording)) {
        message.error(t('持续分析只能用于正在录制的房间，请先启动所有目标房间的录制'))
        return
      }
      if (openedWithMultiRef.current && targetRoomIds.length < 2) {
        message.error(t('持续分析需要至少两间目标房间，请再选中一间'))
        return
      }
      if (continuousAnalysisStatus?.phase === 'stopping' || continuousAnalyzing) {
        message.warning(t('持续分析仍在停止中或运行中，请稍后再试'))
        return
      }
      const mainRoomPreviewEnabled = rooms.find(r => r.room_id === continuousMainRoom)?.preview_enabled ?? false
      const startContinuousAnalysis = () => {
        if (!mainRoomPreviewEnabled) {
          // 后端 valorant 强制 interval=5；此处仅提示未开预览时观感更依赖状态面板
          message.info(t('主房未开启预览：请以状态面板中的有效间隔为准'), 4)
        }
        setContinuousSubmitting(true)
        const queued = send('start_continuous_analysis', {
          main_room_id: continuousMainRoom,
          target_room_ids: targetRoomIds,
          mode: isValorantRoundCutting ? 'valorant_round' : 'scene',
          interval: isValorantRoundCutting ? (mainRoomPreviewEnabled ? 60 : 45) : 60,
          preview_enabled: mainRoomPreviewEnabled,
          threshold: 0.3,
          game: isValorantRoundCutting ? 'valorant' : 'generic',
          valorant_profile: isValorantRoundCutting ? valorantSourceProfile : undefined,
        })
        if (!queued) {
          setContinuousSubmitting(false)
          return
        }
        armDraftSession(continuousMainRoom, targetRoomIds)
        setContinuousModalOpen(false)
        message.info(t('持续分析启动请求已发送'))
      }
      const mainRoom = rooms.find(r => r.room_id === continuousMainRoom)
      if (
        isValorantRoundCutting
        && valorantSourceProfile === 'broadcast'
        && mainRoom
        && likelyBroadcastProfileMismatch(mainRoom)
      ) {
        modal.confirm({
          title: t('视角策略与直播信息不匹配'),
          content: t('当前直播间没有明显赛事特征。broadcast 会启用赛事审计，可能带来更大滞后。确定继续？'),
          okText: t('继续使用 broadcast'),
          cancelText: t('返回修改'),
          onOk: startContinuousAnalysis,
        })
      } else {
        startContinuousAnalysis()
      }
    } else {
      const jobPrefix = `hlexport-${Date.now()}`
      isSyncExportModeRef.current = true
      syncMainRoomRef.current = continuousMainRoom
      syncTargetRoomIdsRef.current = [...targetRoomIds]
      setContinuousSubmitting(true)
      const analysisMode = isValorantRoundCutting ? 'valorant_round' : 'scene'
      // 多房间同步分析导出
      const queued = send('start_analysis_export', {
        main_room_id: continuousMainRoom,
        target_room_ids: targetRoomIds,
        mode: analysisMode,
        threshold: 0.3,
        weights: { audio: 0.45, visual: 0.35, scene: 0.20 },
        job_prefix: jobPrefix,
        game: isValorantRoundCutting ? 'valorant' : 'generic',
        valorant_profile: isValorantRoundCutting ? valorantSourceProfile : undefined,
      })
      if (!queued) {
        setContinuousSubmitting(false)
        isSyncExportModeRef.current = false
        return
      }
      armDraftSession(continuousMainRoom, targetRoomIds)
      setContinuousModalOpen(false)
      // continuousSubmitting 在 start_analysis_export_response 中清除
    }
  }

  // 监听分析结果与进度
  useEffect(() => {
    const unsubs: (() => void)[] = []
    // 同步分析导出响应：后端已自动提交导出，前端预创建 clips 关联 job_id
    unsubs.push(on('start_analysis_export_response', (data: any) => {
      isSyncExportModeRef.current = false
      syncTargetRoomIdsRef.current = []
      setContinuousSubmitting(false)
      if (data?.success && data?.highlights) {
        // 与持续分析一致：切片通过 clip_queued 事件入列（confirm_status=pending），不自动导出
        message.success(t('已分析 {count} 个高光（{submitted} 个已入列待确认，确认后再导出）', { count: data.highlights.length, submitted: data.submitted_count }))
        const s = draftSessionRef.current
        if (s.wantDraft && s.status === 'armed') {
          setTimeout(() => void runAnalysisDraftIfNeeded('auto'), 400)
        }
      } else {
        if (draftSessionRef.current.wantDraft) {
          clearDraftSession()
        }
        message.error(data?.error || t('同步分析失败'))
      }
    }))
    unsubs.push(on('start_continuous_analysis_response', (data: any) => {
      setContinuousSubmitting(false)
      if (data?.success) {
        // 用 response 回显的 id 优先，避免闭包陈旧
        const roomId = data.main_room_id || useAppStore.getState().rooms.find(r => r.is_connected)?.room_id || null
        const targetRoomIds = Array.isArray(data.target_room_ids) ? data.target_room_ids : []
        setContinuousAnalyzing(true)
        setContinuousRoomId(roomId)
        continuousActiveRoomRef.current = roomId
        if (Array.isArray(data.target_room_ids)) {
          setContinuousTargetRoomIds(data.target_room_ids)
        }
        setContinuousAnalysisStatus({
          running: true,
          room_id: roomId,
          target_room_ids: targetRoomIds,
          mode: data.mode || 'scene',
          analyzed_duration: 0,
          total_highlights: 0,
          phase: 'running',
          updated_at: Math.floor(Date.now() / 1000),
        })
        message.success(
          data.mode === 'valorant_round'
            ? t('持续分析已启动（无畏契约回合），切片将入列待确认')
            : t('持续分析已启动（通用场景），切片将入列待确认'),
        )
      } else {
        setContinuousAnalyzing(false)
        setContinuousRoomId(null)
        continuousActiveRoomRef.current = null
        if (draftSessionRef.current.wantDraft) {
          clearDraftSession()
        }
        // 保留目标房，便于停析后确认切片仍同步到原分析集
        setContinuousAnalysisStatus({
          running: false,
          room_id: null,
          phase: 'error',
          error: data?.error || t('持续分析启动失败'),
          updated_at: Math.floor(Date.now() / 1000),
        })
        message.error(data?.error || t('持续分析启动失败'))
      }
    }))
    unsubs.push(on('resume_continuous_finalization_response', (data: any) => {
      if (data?.success) {
        message.info(t('正在恢复收尾扫描…'))
        return
      }
      const previous = useAppStore.getState().continuousAnalysisStatus
      setContinuousAnalyzing(false)
      setContinuousRoomId(null)
      continuousActiveRoomRef.current = null
      setContinuousAnalysisStatus({
        ...(previous || { running: false }),
        running: false,
        phase: 'checkpoint_saved',
        status: 'checkpoint_saved',
        finalization_state: 'checkpoint_saved',
        finalization_recoverable: true,
        error: data?.error || t('恢复收尾失败'),
        updated_at: Math.floor(Date.now() / 1000),
      })
      message.error(data?.error || t('恢复收尾失败'))
    }))
    unsubs.push(on('stop_continuous_analysis_response', (data: any) => {
      if (data?.success) {
        // 不立即宣告已停止：保持忙碌直到 idle 广播（任务槽释放）
        const previous = useAppStore.getState().continuousAnalysisStatus
        setContinuousAnalysisStatus({
          ...(previous || {}),
          running: false,
          phase: 'stopping',
          status: 'stopping',
          analysis_stage: t('停止中'),
          room_id: data?.room_id ?? previous?.room_id ?? null,
          updated_at: Math.floor(Date.now() / 1000),
        })
        setContinuousAnalyzing(true)
        message.info(t('正在停止持续分析…'))
      } else {
        message.error(data?.error || t('持续分析停止失败'))
      }
    }))
    // 录制结束后持续分析收尾完成/异常终止通知
    unsubs.push(on('continuous_analysis_complete', (data: any) => {
      const previous = useAppStore.getState().continuousAnalysisStatus
      if (data?.error) {
        message.error(t('持续分析异常终止：{err}', { err: data.error }))
        setContinuousAnalysisStatus({
          ...previous,
          running: false,
          room_id: data?.room_id ?? previous?.room_id ?? null,
          total_highlights: data?.total_highlights ?? previous?.total_highlights ?? 0,
          phase: 'error',
          status: 'error',
          error: data.error,
          analysis_stage: t('视觉模型不可用'),
          finalization_state: data.finalization_state ?? 'error',
          coverage_complete: false,
          audit_delivery_gap: data.audit_delivery_gap ?? 0,
          pending_queue_depth: data.pending_queue_depth ?? 0,
          updated_at: Math.floor(Date.now() / 1000),
        })
      } else {
        message.success(t('录制结束分析完成：共 {count} 个回合（已入列，请确认后导出）', { count: data?.total_highlights || 0 }))
        setContinuousAnalysisStatus({
          ...previous,
          running: false,
          room_id: data?.room_id ?? previous?.room_id ?? null,
          total_highlights: data?.total_highlights ?? previous?.total_highlights ?? 0,
          confirmed_rounds: previous?.confirmed_rounds ?? 0,
          pending_rounds: previous?.pending_rounds ?? 0,
          phase: 'completed',
          analysis_stage: t('已完成'),
          coverage_ranges: data?.coverage_ranges ?? previous?.coverage_ranges,
          coverage_complete: data?.coverage_complete ?? true,
          finalization_state: data?.finalization_state ?? 'completed',
          finalization_job_id: data?.finalization_job_id ?? previous?.finalization_job_id,
          audit_delivery_gap: data?.audit_delivery_gap ?? 0,
          pending_queue_depth: data?.pending_queue_depth ?? 0,
          updated_at: Math.floor(Date.now() / 1000),
        })
      }
      setContinuousAnalyzing(false)
      setContinuousRoomId(null)
      continuousActiveRoomRef.current = null
    }))
    // 刷新房间状态响应
    unsubs.push(on('refresh_room_status', (data: any) => {
      if (data?.success) {
        // 刷新完成后的房间列表已自动更新，无需额外 toast
      }
    }))
    // 预览画质变更：可能重启预览并使公共轴失效
    unsubs.push(on('set_preview_quality_response', (data: any) => {
      if (data?.success === false) {
        message.error(data?.error || t('预览画质设置失败'))
        return
      }
      const hasTimeline = !!useAppStore.getState().timelineContext
      if (hasTimeline || data?.restarted) {
        message.warning(t('预览画质已变更，公共轴可能失效，请重新一键对齐'), 5)
      }
    }))
    // 持续分析高光更新：仅显示通知，不添加切片到列表
    // 切片由 clip_queued 统一添加（使用映射后时间做 clip_id，避免多房间时 clip_id 不一致导致重复）
    unsubs.push(on('continuous_highlights', (data: any) => {
      if (data?.mapping_fallback) {
        message.warning(
          t('副房间映射失败：{err}。请检查对齐偏移后重试', { err: data.error || t('已回退仅主房间') }),
        )
      } else if (
        data?.main_room_id &&
        Array.isArray(data?.target_room_ids) &&
        data.target_room_ids.length > 1 &&
        data?.mapped_highlights_by_room &&
        typeof data.mapped_highlights_by_room === 'object'
      ) {
        const mappedRooms = Object.keys(data.mapped_highlights_by_room)
        if (mappedRooms.length <= 1) {
          message.warning(t('副房间未映射到切片，请检查对齐偏移后重试'))
        }
      }
      const newCount = data?.new_count || 0
      if (newCount > 0) {
        scheduleBatchedToast(
          'continuous_highlights',
          (count, meta) => {
            const total = (meta.total as number | undefined) ?? data?.total ?? 0
            message.success(t('持续分析: 新增 {count} 个回合 (累计 {total})', { count, total }))
          },
          800,
          { total: data?.total ?? 0 },
        )
      }
    }))
    return () => unsubs.forEach(u => u())
  }, [on, runAnalysisDraftIfNeeded, clearDraftSession, t, setContinuousAnalysisStatus])

  // ── 后端自动导出入队通知：切片添加到列表 ──
  useEffect(() => {
    const unsubs: Array<() => void> = []
    unsubs.push(on('clip_queued', (data: any) => {
      if (!data?.clip_id || !data?.room_id) return
      trackDraftClipKey(data.clip_id, data.round_key)
      const st = useAppStore.getState()
      const ctx = st.timelineContext
      const commonReady = getAlignStatus(ctx, st.timelineInvalidated) === 'ready' && !!ctx
      let commonStart: number | undefined
      let commonEnd: number | undefined
      if (commonReady && ctx) {
        try {
          // clip_queued 的 start/end 是录制文件时间轴（recording），
          // 必须用 recordingToCommon；误用 previewToCommon 会导致公共轴坐标偏差，
          // 自动草稿 map_clip_timeranges 全部越界跳过（草稿只剩录制轨无切片）。
          commonStart = recordingToCommon(ctx, data.room_id, data.start)
          commonEnd = recordingToCommon(ctx, data.room_id, data.end)
        } catch {
          /* keep preview-local coords */
        }
      }
      // 同 room_id+round_key 已存在则 update 边界/状态，不重复 add；upsert 不弹「新切片」
      // 记录入列时的 timeline_id / recording_id：重对齐更换 TimelineContext 后，
      // 旧切片据此判定能否按新上下文重算公共轴（录制未变才可重算）。
      const ctxTimelineId = ctx?.timeline_id ?? data.timeline_id ?? undefined
      const ctxRecordingId = ctx?.room_snapshots?.[data.room_id]?.recording_id ?? undefined
      if (data.round_key) {
        const existing = st.clips.find(
          c => c.room_id === data.room_id && c.round_key === data.round_key
        )
        if (existing) {
          st.setClips(st.clips.map(c => {
            if (c.room_id === data.room_id && c.round_key === data.round_key) {
              return {
                ...c,
                start: data.start,
                end: data.end,
                recording_start_sec: data.start,
                recording_end_sec: data.end,
                common_start: commonStart ?? c.common_start,
                common_end: commonEnd ?? c.common_end,
                confirm_status: data.confirm_status ?? c.confirm_status,
                boundary_evidence: data.boundary_evidence ?? c.boundary_evidence,
                boundary_source: data.boundary_source ?? c.boundary_source,
                boundary_quality: data.boundary_quality ?? c.boundary_quality,
                boundary_quality_reason_code: data.boundary_quality_reason_code ?? c.boundary_quality_reason_code,
                boundary_review_required: data.boundary_review_required ?? c.boundary_review_required,
                start_quality: data.start_quality ?? c.start_quality,
                end_quality: data.end_quality ?? c.end_quality,
                start_review_required: data.start_review_required ?? c.start_review_required,
                end_review_required: data.end_review_required ?? c.end_review_required,
                broadcast_result_tail_sec: data.broadcast_result_tail_sec ?? c.broadcast_result_tail_sec,
                source_profile: data.source_profile ?? c.source_profile,
                broadcast_audit: data.broadcast_audit ?? c.broadcast_audit,
                broadcast_audit_reason: data.broadcast_audit_reason ?? c.broadcast_audit_reason,
                broadcast_excluded_reason: data.broadcast_excluded_reason ?? c.broadcast_excluded_reason,
                broadcast_review_required: data.broadcast_review_required ?? c.broadcast_review_required,
                duration_anomaly: data.duration_anomaly ?? c.duration_anomaly,
                end_by: data.end_by ?? c.end_by,
                start_by: data.start_by ?? c.start_by,
                label: data.label || c.label,
                clip_id: data.clip_id || c.clip_id,
                job_id: data.job_id || c.job_id,
                timeline_id: ctxTimelineId || c.timeline_id,
                recording_id: ctxRecordingId || c.recording_id,
              }
            }
            return c
          }))
          return
        }
      }
      // 无 round_key 时按 clip_id 去重；有 round_key 的 upsert 已在上方处理
      if (!data.round_key && st.clips.some(c => c.clip_id === data.clip_id)) return
      if (data.upsert) {
        // 后端标记 upsert 但前端尚无条目（竞态）：静默补一条，不 toast
        st.addClip({
          start: data.start,
          end: data.end,
          recording_start_sec: data.start,
          recording_end_sec: data.end,
          common_start: commonStart,
          common_end: commonEnd,
          label: data.label || t('高光'),
          room_id: data.room_id,
          room_name: data.room_name,
          clip_id: data.clip_id,
          clip_snapshot_id: data.clip_snapshot_id,
          timeline_id: ctxTimelineId,
          recording_id: ctxRecordingId,
          job_id: data.job_id,
          export_status: data.export_deferred ? 'pending' : 'queued',
          is_ai_highlight: true,
          highlight_reason: data.highlight_reason ?? data.reason,
          highlight_score: data.score,
          mark_precision: data.clip_snapshot_id ? 'exact' : undefined,
          confirm_status: data.confirm_status ?? (data.export_deferred ? 'pending' : undefined),
          boundary_evidence: data.boundary_evidence,
          boundary_source: data.boundary_source,
          boundary_quality: data.boundary_quality,
          boundary_quality_reason_code: data.boundary_quality_reason_code,
          boundary_review_required: data.boundary_review_required,
          start_quality: data.start_quality,
          end_quality: data.end_quality,
          start_review_required: data.start_review_required,
          end_review_required: data.end_review_required,
          broadcast_result_tail_sec: data.broadcast_result_tail_sec,
          source_profile: data.source_profile,
          broadcast_audit: data.broadcast_audit,
          broadcast_audit_reason: data.broadcast_audit_reason,
          broadcast_excluded_reason: data.broadcast_excluded_reason,
          broadcast_review_required: data.broadcast_review_required,
          duration_anomaly: data.duration_anomaly,
          end_by: data.end_by,
          start_by: data.start_by,
          round_key: data.round_key,
        })
        return
      }
      st.addClip({
        start: data.start,
        end: data.end,
        recording_start_sec: data.start,
        recording_end_sec: data.end,
        common_start: commonStart,
        common_end: commonEnd,
        label: data.label || t('高光'),
        room_id: data.room_id,
        room_name: data.room_name,
        clip_id: data.clip_id,
        clip_snapshot_id: data.clip_snapshot_id,
        timeline_id: ctxTimelineId,
        recording_id: ctxRecordingId,
        job_id: data.job_id,
        export_status: data.export_deferred ? 'pending' : 'queued',
        is_ai_highlight: true,
        highlight_reason: data.highlight_reason ?? data.reason,
        highlight_score: data.score,
        mark_precision: data.clip_snapshot_id ? 'exact' : undefined,
        confirm_status: data.confirm_status ?? (data.export_deferred ? 'pending' : undefined),
        boundary_evidence: data.boundary_evidence,
        boundary_source: data.boundary_source,
        boundary_quality: data.boundary_quality,
        boundary_quality_reason_code: data.boundary_quality_reason_code,
        boundary_review_required: data.boundary_review_required,
        start_quality: data.start_quality,
        end_quality: data.end_quality,
        start_review_required: data.start_review_required,
        end_review_required: data.end_review_required,
        broadcast_result_tail_sec: data.broadcast_result_tail_sec,
        source_profile: data.source_profile,
        broadcast_audit: data.broadcast_audit,
        broadcast_audit_reason: data.broadcast_audit_reason,
        broadcast_excluded_reason: data.broadcast_excluded_reason,
        broadcast_review_required: data.broadcast_review_required,
        duration_anomaly: data.duration_anomaly,
        end_by: data.end_by,
        start_by: data.start_by,
        round_key: data.round_key,
      })
      scheduleBatchedToast(
        'clip_queued',
        (count) => {
          const latest = useAppStore.getState()
          const totalClips = latest.clips.length
          const pendingCount = latest.clips.filter(c => c.confirm_status === 'pending').length
          if (pendingCount > 0) {
            message.success(t('新增 {count} 个回合（累计 {total} 个，{pending} 个待调整）', { count, total: totalClips, pending: pendingCount }), TOAST_QUICK_SEC)
          } else if (count === 1) {
            message.success(t('[AI] {label} · {dur}', { label: data.label || t('回合'), dur: formatClipDuration(data.end - data.start) }), TOAST_QUICK_SEC)
          } else {
            message.success(t('[AI] 新增 {count} 个高光回合', { count }), TOAST_QUICK_SEC)
          }
        },
        800,
        { label: data.label, duration: data.end - data.start },
      )
    }))
    // 精修状态更新（refining / user_confirmed / ocr_confirmed / vision_confirmed）；目标房缺条目时 upsert
    unsubs.push(on('clip_confirm_status', (data: any) => {
      if (!data?.room_id || !data?.round_key) return
      const st = useAppStore.getState()
      // 审计拒绝终态：从切片列表移除（权威快照已同步清理，残留会混入剪映草稿）
      if (data.confirm_status === 'rejected') {
        st.setClips(st.clips.filter(
          c => !(c.room_id === data.room_id && c.round_key === data.round_key)
        ))
        return
      }
      const existing = st.clips.find(
        c => c.room_id === data.room_id && c.round_key === data.round_key
      )
      if (existing) {
        st.setClips(st.clips.map(c => {
          if (c.room_id === data.room_id && c.round_key === data.round_key) {
            return {
              ...c,
              confirm_status: data.confirm_status,
              ...(data.start != null ? { start: data.start } : {}),
              ...(data.end != null ? { end: data.end } : {}),
              ...(data.label ? { label: data.label } : {}),
            }
          }
          return c
        }))
        if (data.confirm_status === 'pending' && data.start != null && data.end != null) {
          const room = st.rooms.find(r => r.room_id === data.room_id)
          const hasBothMarks = room?.mark_in != null && room?.mark_out != null
          const refiningId = refiningClipIdRef.current
          const isThisRefining = refiningId != null && (
            refiningId === data.round_key || refiningId === data.clip_id
          )
          // AI pending 不得覆盖已有有效手标（非本回合精修时）
          if (!(hasBothMarks && !isThisRefining)) {
            const ctx = st.timelineContext
            const snap = ctx?.room_snapshots?.[data.room_id]
            const toPreview = (rec: number) =>
              snap
                ? rec + snap.recording_to_common_delta - snap.preview_to_common_delta
                : rec
            send('set_mark_in', { room_id: data.room_id, time: toPreview(data.start), live: false })
            send('set_mark_out', { room_id: data.room_id, time: toPreview(data.end), live: false })
          }
        }
        return
      }
      // 多房确认同步：目标房尚无同 round_key 条目则补一条
      if (data.confirm_status === 'user_confirmed' || data.confirm_status === 'ocr_confirmed' || data.confirm_status === 'vision_confirmed') {
        const start = typeof data.start === 'number' ? data.start : 0
        const end = typeof data.end === 'number' ? data.end : start
        const room = st.rooms.find(r => r.room_id === data.room_id)
        st.addClip({
          start,
          end,
          label: data.label || t('高光'),
          room_id: data.room_id,
          room_name: room?.streamer_name || room?.stream_title || data.room_id,
          clip_id: data.clip_id || `${data.room_id}-${data.round_key}`,
          is_ai_highlight: true,
          confirm_status: data.confirm_status,
          round_key: data.round_key,
          export_status: 'pending',
        })
      }
    }))
    unsubs.push(on('clip_export_started', (data: any) => {
      if (!data?.clip_id && !data?.job_id) return
      const st = useAppStore.getState()
      st.setClips(st.clips.map(c => {
        if ((data.clip_id && c.clip_id === data.clip_id) || (data.job_id && c.job_id === data.job_id)) {
          return { ...c, export_status: 'exporting' as const, job_id: data.job_id || c.job_id }
        }
        return c
      }))
    }))
    return () => unsubs.forEach(u => u())
  }, [on, trackDraftClipKey])

  // 持续分析终态 → 自动触发草稿
  useEffect(() => {
    const s = draftSessionRef.current
    const status = continuousAnalysisStatus
    if (!status) return

    const phase = status.phase
    if (status.running || phase === 'running' || phase === 'finalizing' || phase === 'stopping') {
      s.sawRunning = true
    }

    // 会话未武装（如应用重启后分析仍在运行）：开关开着时按状态就地补武装，
    // 保证收尾后仍能自动生成草稿；已武装则保持原路径。
    if (wantAnalysisDraft && !s.wantDraft && s.status === 'idle' && !status.running
      && (phase === 'idle' || phase === 'completed') && status.room_id) {
      const targets = Array.isArray(status.target_room_ids) && status.target_room_ids.length > 0
        ? status.target_room_ids
        : [status.room_id]
      armDraftSession(status.room_id, targets)
      // 补武装发生在终态之后，sawRunning 不会再由 running 阶段置位，这里直接确认
      s.sawRunning = true
      s.rearmed = true
    }

    if (!s.wantDraft || s.status !== 'armed' || s.autoFired) return
    if (!s.sawRunning) return
    if (status.running) return
    if (phase !== 'idle' && phase !== 'completed') return

    // 收尾完成门禁（fail closed）：自动草稿必须等收尾真正完成——
    // finalization_state == completed && coverage_complete == true
    // && audit_delivery_gap == 0 && 后台审计队列为空（pending_queue_depth == 0）。
    // 任一不满足则继续等待，绝不提前生成包含未审计/未覆盖内容的草稿。
    const finalizedOk =
      status.finalization_state === 'completed'
      && status.coverage_complete === true
      && (status.audit_delivery_gap ?? 0) === 0
      && (status.pending_queue_depth ?? 0) === 0
    // “仅停止分析（立即停止）”不进入正常收尾，后端会直接取消在途扫描并以
    // idle 结束。此时当前已确认/已入列的切片就是可生成草稿的权威集合，
    // 不能因为 finalization_state 不是 completed 而永远不触发草稿。
    const immediateStopOk =
      phase === 'idle'
      && status.finalization_recoverable !== true
      && (status.finalization_state === 'idle' || status.finalization_state == null)
    if (!finalizedOk && !immediateStopOk) return
    // 草稿素材必须引用停录后的最终文件名。仅停止分析时
    // 录制可能仍在继续；等 rooms_updated 把 is_recording 切为 false
    // 后 effect 自动重跑，禁止生成指向随后被改名的 _录制中.mp4。
    const recordingStillActive = rooms.some(
      room => s.targetRoomIds.includes(room.room_id) && room.is_recording,
    )
    if (recordingStillActive) return

    // autoFired 仅由 runAnalysisDraftIfNeeded 置位；此处预置会导致函数内立即 return
    void runAnalysisDraftIfNeeded('auto')
  }, [continuousAnalysisStatus, runAnalysisDraftIfNeeded, wantAnalysisDraft, armDraftSession, rooms])

  // ── 导出文件操作 ──
  const handleOpenExportFolder = (outputPath: string) => {
    // 打开导出文件夹
    // 优先用 showItemInFolder 在资源管理器中高亮定位文件，
    // 避免 openPath 用默认播放器打开 .mp4（与"打开文件夹"按钮语义不符）。
    // 逐方法判空：`electronAPI` 在但某个方法缺失时，只判对象会抛 TypeError。
    if (window.electronAPI?.showItemInFolder) {
      window.electronAPI.showItemInFolder(outputPath)
    } else if (window.electronAPI?.openPath) {
      window.electronAPI.openPath(outputPath)
    }
  }

  // 点击切片：选中房间并跳转到入点
  // 多选时取第一个选中房间作为时间线代表，确保时间线正常显示
  const selectedRoom = rooms.find(r => r.room_id === selectedRoomId)
    || (selectedRoomIds.size > 0 ? rooms.find(r => r.room_id === [...selectedRoomIds][0]) : undefined)

  // P3-2（2026-09-18）：时间线实际绑定的房间 = 勾选优先，否则自动跟随那一路（唯一的录制中 /
  // 唯一已开预览的房间）。只影响时间线轴、seek 落点与提示，不改变标记 / 切片 / 导出口径。
  // 跟随时在控制栏明示「跟的是谁」，避免时间线悄悄换了一路而用户不知道。
  const timelineRoom = selectedRoom ?? autoBoundRoom
  const autoBoundRoomName = !selectedRoom && autoBoundRoom
    ? (autoBoundRoom.streamer || autoBoundRoom.title || autoBoundRoom.room_url || autoBoundRoom.room_id)
    : null

  // 本地模式也维护直播沿（只增不减）
  {
    const previewT = previewPositions[selectedRoom?.room_id ?? ''] ?? 0
    let localEnd = usesLocalRecordingAxis(selectedRoom)
      ? (previewToRecordingLocal(selectedRoom, previewT) ?? previewT)
      : previewT
    if (selectedRoom?.mark_out != null && selectedRoom.mark_out > localEnd) localEnd = selectedRoom.mark_out
    if (selectedRoom?.mark_in != null && selectedRoom.mark_in > localEnd) localEnd = selectedRoom.mark_in
    const end = Math.max(timelineView?.duration ?? 0, localEnd, 1)
    lastContentEndRef.current = Math.max(lastContentEndRef.current, end)
  }

  /** 放大预览时单选该房间，使放大态播放控制（播放/±10s）精确作用于本房间 */
  const handleExpandRoom = useCallback((roomId: string) => {
    setSelectedRoomIds(new Set([roomId]))
    handleFullscreen(roomId)
  }, [handleFullscreen, setSelectedRoomIds])

  const activeRefineRange = useMemo(() => {
    if (!refiningClipId) return null
    const ctx = timelineContext
    const toDisplay = (
      localStart: number,
      localEnd: number,
      roomId?: string | null,
      sourceAxis: 'preview' | 'recording' = 'preview',
    ) => {
      if (commonMode && ctx && roomId && ctx.room_snapshots[roomId]) {
        try {
          return {
            start: sourceAxis === 'recording'
              ? recordingToCommon(ctx, roomId, localStart)
              : previewToCommon(ctx, roomId, localStart),
            end: sourceAxis === 'recording'
              ? recordingToCommon(ctx, roomId, localEnd)
              : previewToCommon(ctx, roomId, localEnd),
          }
        } catch {
          /* fallthrough */
        }
      }
      if (sourceAxis === 'preview' && roomId) {
        const room = rooms.find(r => r.room_id === roomId)
        if (usesLocalRecordingAxis(room)) {
          return {
            start: previewToRecordingLocal(room, localStart) ?? localStart,
            end: previewToRecordingLocal(room, localEnd) ?? localEnd,
          }
        }
      }
      return { start: localStart, end: localEnd }
    }

    if (localDragMark) {
      let start = commonMarkIn
      let end = commonMarkOut
      if (start == null || end == null) {
        const room = selectedRoom
        if (room?.mark_in != null && room?.mark_out != null) {
          const mapped = toDisplay(room.mark_in, room.mark_out, room.room_id)
          start = start ?? mapped.start
          end = end ?? mapped.end
        }
      }
      if (localDragMark.type === 'in') start = localDragMark.time
      else end = localDragMark.time
      if (start != null && end != null && end > start) return { start, end }
    }
    if (commonMarkIn != null && commonMarkOut != null && commonMarkOut > commonMarkIn) {
      return { start: commonMarkIn, end: commonMarkOut }
    }
    if (selectedRoom?.mark_in != null && selectedRoom?.mark_out != null
      && selectedRoom.mark_out > selectedRoom.mark_in) {
      return toDisplay(selectedRoom.mark_in, selectedRoom.mark_out, selectedRoom.room_id)
    }
    const clip = clips.find(c => c.round_key === refiningClipId || c.clip_id === refiningClipId)
    if (clip && clip.end > clip.start) {
      if (clip.common_start != null && clip.common_end != null) {
        return { start: clip.common_start, end: clip.common_end }
      }
      return toDisplay(clip.start, clip.end, clip.room_id, 'recording')
    }
    return null
  }, [
    refiningClipId, localDragMark, commonMarkIn, commonMarkOut, selectedRoom, clips,
    commonMode, timelineContext, rooms,
  ])

  const recordedDurationHint = useMemo(() => {
    return computeRecordedDurationHint(selectedRoom, continuousAnalysisStatus?.recorded_duration)
  }, [continuousAnalysisStatus?.recorded_duration, selectedRoom?.is_recording, selectedRoom?.record_started_at, timelineTick])

  const exportSummary = useMemo(() => summarizeClipExport(clips), [clips])

  // UI-14：网格列数按房间数决定（见 utils/roomGrid）。只改列数，不动卡片结构。
  // UI-14 / 设置页「工作台默认视图」：紧凑模式按**可用高度**反推列数，
  // 保证一屏放下（此前这个设置项完全没有被消费 —— 空开关，实测 1280×768 下
  // 6 路卡片需要内部滚动）。
  const gridContainerRef = useRef<HTMLDivElement>(null)
  const [gridBox, setGridBox] = useState({ width: 0, height: 0 })
  useEffect(() => {
    const el = gridContainerRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const r = entries[0]?.contentRect
      if (!r) return
      setGridBox((prev) => (
        Math.abs(prev.width - r.width) < 2 && Math.abs(prev.height - r.height) < 2
          ? prev
          : { width: r.width, height: r.height }
      ))
    })
    ro.observe(el)
    // ResizeObserver 只在**尺寸变化**时回调；首帧挂载时不保证触发一次，
    // 而 gridBox 初值是 0 —— 那样 computeCompactColumns 会直接返回 fallback
    // 列数（实测 6 路仍是 3 列、照样滚动）。这里补一次同步测量。
    const rect = el.getBoundingClientRect()
    if (rect.width > 0 && rect.height > 0) {
      setGridBox({ width: rect.width, height: rect.height })
    }
    return () => ro.disconnect()
  }, [])

  const gridSpan = useMemo(() => {
    const base = roomGridSpan(rooms.length)
    if ((appSettings.workbenchViewMode ?? 'compact') !== 'compact') return base
    // 容器 padding 是 16px 24px，这里扣掉
    const cols = computeCompactColumns({
      roomCount: rooms.length,
      availableWidth: Math.max(0, gridBox.width - 48),
      availableHeight: Math.max(0, gridBox.height - 32),
      preferredColumns: Math.floor(24 / base),
    })
    return Math.floor(24 / cols)
  }, [rooms.length, appSettings.workbenchViewMode, gridBox.width, gridBox.height])

  // UI-10：切片列表要显示可读房间名（主播名/标题/平台+房间号），
  // 而不是截断的 UUID。这里把房间信息按 id 索引后传给纯展示组件。
  // UI-17：已对齐但实测漂移 → 底部状态改为「已漂移」。
  // BUG-14（持续锁定）未修，对齐只在执行那一刻 seek 一次，之后各路按自己的
  // CDN 延迟继续走。这里只做如实报告，不改播放行为。
  const previewDrifted = useMemo(() => {
    const ctx = useAppStore.getState().timelineContext
    if (!ctx || !ctx.clip_ready) return false
    const positioned: Record<string, { currentTime: number; previewToCommonDelta: number }> = {}
    for (const [rid, snap] of Object.entries(ctx.room_snapshots ?? {})) {
      const ct = previewPositions[rid]
      if (ct === undefined || snap?.preview_to_common_delta === undefined) continue
      positioned[rid] = { currentTime: ct, previewToCommonDelta: snap.preview_to_common_delta }
    }
    return detectPreviewDrift(positioned).drifted
  }, [timelineContext, previewPositions])

  const roomsById = useMemo(() => {
    const map: Record<string, {
      streamer_name?: string | null
      stream_title?: string | null
      platform_name?: string | null
      room_url?: string | null
      room_id?: string | null
    }> = {}
    for (const r of rooms) {
      map[r.room_id] = {
        streamer_name: r.streamer_name,
        stream_title: r.stream_title,
        platform_name: r.platform_name,
        room_url: r.room_url,
        room_id: r.room_id,
      }
    }
    return map
  }, [rooms])

  // Sort rooms (memoize to prevent new array reference on every render)
  const sortedRooms = useMemo(() => [...rooms].sort((a, b) => {
    switch (sortBy) {
      case 'status':
        return (a.is_recording ? -1 : 1) - (b.is_recording ? -1 : 1) ||
               (a.is_connected ? -1 : 1) - (b.is_connected ? -1 : 1)
      case 'platform':
        return (a.platform_name || '').localeCompare(b.platform_name || '')
      case 'name':
        return (a.streamer_name || '').localeCompare(b.streamer_name || '')
      default:
        return 0
    }
  }), [rooms, sortBy])

  // ── 工作区全局快捷键 ──
  const handleWorkbenchShortcut = useCallback(
    (id: string) => {
      // UI-09 / BUG-12：多选时不再要求"先点某张卡片"。
      // 旧判据只在 size===1 时取房间，多选且未点卡片（selectedRoomId 为空）
      // 就报「请先选择房间」——而 Dock 上同样的按钮是可用的，行为不一致。
      // 现在的判据与 Dock 一致：**只要有任何选中房间**就算有目标。
      const firstSelectedId =
        selectedRoomIds.size > 0 ? [...selectedRoomIds][0] : selectedRoomId
      const hasAnyTarget = Boolean(firstSelectedId)

      const noRoomNeeded = ['batch:record', 'batch:stop', 'select:all', 'export:clip']
      if (!hasAnyTarget && !noRoomNeeded.includes(id)) {
        message.info(t('请先选择房间'))
        return
      }

      switch (id) {
        case 'play:toggle':
          selectedRoomIds.forEach(rid => mseTogglePlayPause(rid))
          break
        case 'seek:back-1':
          handleSeekByDelta(-1)
          break
        case 'seek:fwd-1':
          handleSeekByDelta(1)
          break
        case 'seek:back-fine':
          handleSeekByDelta(-0.2)
          break
        case 'seek:fwd-fine':
          handleSeekByDelta(0.2)
          break
        case 'seek:back-2':
          handleSeekByDelta(-2)
          break
        case 'seek:fwd-2':
          handleSeekByDelta(2)
          break
        case 'mark:nudge-out-back':
          handleNudgeMark('out', -0.5)
          break
        case 'mark:nudge-out-fwd':
          handleNudgeMark('out', 0.5)
          break
        case 'mark:nudge-in-back':
          handleNudgeMark('in', -0.5)
          break
        case 'mark:nudge-in-fwd':
          handleNudgeMark('in', 0.5)
          break
        case 'rate:cycle-down':
          handleCyclePlaybackRate(-1)
          break
        case 'rate:cycle-up':
          handleCyclePlaybackRate(1)
          break
        case 'mark:in':
          handleControlMarkIn()
          break
        case 'mark:out':
          handleControlMarkOut()
          break
        case 'record:toggle': {
          // Iterate each selected room individually to avoid mixed-state issues
          const toStop: string[] = []
          const toStart: string[] = []
          selectedRoomIds.forEach(rid => {
            const r = rooms.find(r2 => r2.room_id === rid)
            if (!r) return
            if (r.is_recording) {
              toStop.push(rid)
            } else if (r.is_connected) {
              toStart.push(rid)
            }
          })
          const hybridRecordState = toStop.length > 0 && toStart.length > 0
          if (hybridRecordState) {
            message.info(t('已选房间录制状态不一致：本次仅停止录制中的房间。未录制房间请再次按 R 启动'))
            if (toStop.length === 1) {
              const r = rooms.find(r2 => r2.room_id === toStop[0])
              const ca = useAppStore.getState().continuousAnalysisStatus
              const analyzing = Boolean(ca?.running)
              confirmStopRecording(
                modal,
                t('确认停止录制'),
                analyzing
                  ? t('将停止录制「{name}」。请先结束录制，再等待持续分析收尾并将回合入列待确认，请勿立刻停止分析。', { name: r?.streamer_name || t('未知主播') })
                  : t('将停止录制「{name}」', { name: r?.streamer_name || t('未知主播') }),
                () => handleStopRecord(toStop[0]),
              )
            } else if (toStop.length > 1) {
              const ca = useAppStore.getState().continuousAnalysisStatus
              const analyzing = Boolean(ca?.running)
              confirmStopRecording(
                modal,
                t('确认停止录制'),
                analyzing
                  ? t('将停止 {count} 个房间的录制。持续分析将收尾并将回合入列待确认，请勿立刻停止分析。', { count: toStop.length })
                  : t('将停止 {count} 个房间的录制', { count: toStop.length }),
                () => toStop.forEach(rid => handleStopRecord(rid)),
              )
            }
          } else {
            toStart.forEach(rid => handleStartRecord(rid))
            if (toStop.length === 1) {
              const r = rooms.find(r2 => r2.room_id === toStop[0])
              const ca = useAppStore.getState().continuousAnalysisStatus
              const analyzing = Boolean(ca?.running)
              confirmStopRecording(
                modal,
                t('确认停止录制'),
                analyzing
                  ? t('将停止录制「{name}」。请先结束录制，再等待持续分析收尾并将回合入列待确认，请勿立刻停止分析。', { name: r?.streamer_name || t('未知主播') })
                  : t('将停止录制「{name}」', { name: r?.streamer_name || t('未知主播') }),
                () => handleStopRecord(toStop[0]),
              )
            } else if (toStop.length > 1) {
              const ca = useAppStore.getState().continuousAnalysisStatus
              const analyzing = Boolean(ca?.running)
              confirmStopRecording(
                modal,
                t('确认停止录制'),
                analyzing
                  ? t('将停止 {count} 个房间的录制。持续分析将收尾并将回合入列待确认，请勿立刻停止分析。', { count: toStop.length })
                  : t('将停止 {count} 个房间的录制', { count: toStop.length }),
                () => toStop.forEach(rid => handleStopRecord(rid)),
              )
            }
          }
          break
        }
        case 'mute:toggle': {
          const muteRoomId = selectedRoomId || referenceRoomId || [...selectedRoomIds][0]
          if (muteRoomId) handleToggleMute(muteRoomId)
          break
        }
        case 'fullscreen':
          if (firstSelectedId) handleFullscreen(firstSelectedId)
          break
        case 'batch:record':
          handleBatchRecord()
          break
        case 'batch:stop':
          handleBatchStop()
          break
        case 'select:all':
          if (rooms.length > 0) {
            setSelectedRoomIds(new Set(rooms.map(r => r.room_id)))
            message.info(t('已选中 {count} 个房间', { count: rooms.length }))
          }
          break
        case 'export:clip': {
          // 优先级：勾选可导项 → 第一条已确认可导 → toast（pending/refining 不可走快捷导出）
          const exportableClips = clips.filter(c => {
            if (!clipSelectedIds.has(getClipStableId(c))) return false
            const room = rooms.find(r => r.room_id === c.room_id)
            return !!room?.record_output_path && canExportForShortcut(c)
          })
          if (exportableClips.length > 0) {
            handleExportMany(exportableClips)
            break
          }
          const firstExportable = clips.find(c => {
            const room = rooms.find(r => r.room_id === c.room_id)
            return !!room?.record_output_path && canExportForShortcut(c)
          })
          if (firstExportable) {
            handleExportMany([firstExportable])
          } else if (clips.length > 0) {
            message.info(t('没有可导出的切片（缺少录制文件或未确认）'))
          } else {
            message.info(t('切片列表为空'))
          }
          break
        }
      }
    },
    [selectedRoomIds, selectedRoomId, referenceRoomId, send, rooms, clips, handleControlMarkIn, handleControlMarkOut, mseTogglePlayPause, handleStartRecord, handleStopRecord, handleToggleMute, handleFullscreen, handleBatchRecord, handleBatchStop, handleExportClip, handleSeekByDelta, handleNudgeMark, handleCyclePlaybackRate]
  )

  useKeyboardShortcuts(
    [
      { key: ' ',                                   id: 'play:toggle' },
      { key: 'k',                                   id: 'play:toggle' },
      { key: 'i',                                   id: 'mark:in' },
      { key: 'o',                                   id: 'mark:out' },
      { key: 'ArrowLeft',                           id: 'seek:back-1' },
      { key: 'ArrowRight',                          id: 'seek:fwd-1' },
      { key: ',', shift: false,                     id: 'seek:back-fine' },
      { key: '.', shift: false,                     id: 'seek:fwd-fine' },
      { key: 'j',                                   id: 'seek:back-2' },
      { key: 'l',                                   id: 'seek:fwd-2' },
      { key: '[', shift: false,                     id: 'mark:nudge-out-back' },
      { key: ']', shift: false,                     id: 'mark:nudge-out-fwd' },
      { key: '{',                                   id: 'mark:nudge-in-back' },
      { key: '}',                                   id: 'mark:nudge-in-fwd' },
      { key: '<',                                   id: 'rate:cycle-down' },
      { key: '>',                                   id: 'rate:cycle-up' },
      { key: 'r', ctrl: false,        preventDefault: false, id: 'record:toggle' },
      { key: 'm',                                   id: 'mute:toggle' },
      { key: 'f',                                   id: 'fullscreen' },
      { key: 'r', ctrl: true,                       id: 'batch:record' },
      { key: 'r', ctrl: true, shift: true,          id: 'batch:stop' },
      { key: 'a', ctrl: true, shift: true,          id: 'select:all' },
      { key: 'e', ctrl: true,                       id: 'export:clip' },
    ],
    handleWorkbenchShortcut
  )

  // R 键按下的场景：仅在非输入框焦点时触发作录制/停止切换，且不吞掉默认行为（输入框需要 R）

  const batchRecordDisabled = !rooms.some(r => r.is_connected && !r.is_recording)
  const batchRecordTooltip = batchRecordDisabled
    ? (rooms.length === 0
        ? t('没有可录制的房间')
        : !rooms.some(r => r.is_connected)
          ? t('没有已连接的房间')
          : t('所有已连接房间已在录制中'))
    : undefined

  const batchStopDisabled = !rooms.some(r => r.is_recording)
  const batchStopTooltip = batchStopDisabled ? t('没有正在录制的房间') : undefined

  // ── 刷新按钮回调 ──
  const handleRefreshShortClick = useCallback(() => {
    const doRefresh = () => {
      send('refresh_room_status', {})
      const currentRooms = useAppStore.getState().rooms
      currentRooms.forEach(r => {
        // 刷新即回到直播通道：回看状态在前端，必须显式退出
        useAppStore.getState().exitReview(r.room_id)
        if (r.preview_enabled && r.is_connected) {
          send('enable_preview', { room_id: r.room_id, enabled: false, mode: 'mse' })
          setTimeout(() => {
            send('enable_preview', { room_id: r.room_id, enabled: true, mode: 'mse' })
          }, 300)
        }
      })
      message.info(t('正在刷新房间状态和预览...'))
    }
    const status = getAlignStatus(
      useAppStore.getState().timelineContext,
      useAppStore.getState().timelineInvalidated,
    )
    if (continuousAnalyzing || status === 'ready') {
      modal.confirm({
        title: t('确认刷新预览'),
        content: t('刷新预览将使公共轴失效；持续分析仍会继续。确定刷新？'),
        okText: t('刷新'),
        cancelText: t('取消'),
        onOk: doRefresh,
      })
      return
    }
    doRefresh()
  }, [send, continuousAnalyzing, modal])

  const handleRefreshLongPress = useCallback(() => {
    modal.confirm({
      title: t('确认刷新全部'),
      content: t('将停止全部房间的录制、预览与分析，然后重启预览'),
      okText: t('确认'),
      okButtonProps: { danger: true },
      cancelText: t('取消'),
      onOk: () => {
        const currentRooms = useAppStore.getState().rooms
        message.info(t('长按刷新全部：正在停止所有录制、预览和分析...'))
        currentRooms.forEach(r => {
          if (r.is_recording) send('stop_recording', { room_id: r.room_id })
          if (r.preview_enabled) send('enable_preview', { room_id: r.room_id, enabled: false, mode: 'mse' })
        })
        const currentAnalysisStatus = useAppStore.getState().continuousAnalysisStatus
        const analysisActive = Boolean(currentAnalysisStatus?.running && currentAnalysisStatus.room_id)
        if (analysisActive && currentAnalysisStatus?.room_id) {
          send('stop_continuous_analysis', { main_room_id: currentAnalysisStatus.room_id })
        }
        const restartAllPreviews = () => {
          send('refresh_room_status', {})
          const freshRooms = useAppStore.getState().rooms
          freshRooms.forEach(r => {
            if (r.is_connected) {
              setTimeout(() => {
                send('enable_preview', { room_id: r.room_id, enabled: true, mode: 'mse' })
              }, 500)
            }
          })
          message.success(t('刷新全部完成：所有房间已重启'))
        }
        if (!analysisActive) {
          // 无持续分析：保持原 1.5s 延迟重启
          setTimeout(restartAllPreviews, 1500)
          return
        }
        // 有持续分析：等任务槽真正释放（idle/completed）再重启预览，
        // 避免重启的预览与收尾扫描争抢资源导致回合丢失
        const waitDeadline = Date.now() + 40000
        const waitAnalysisIdle = () => {
          const st = useAppStore.getState().continuousAnalysisStatus
          const busy = Boolean(
            st && (
              st.phase === 'stopping' || st.phase === 'running' || st.phase === 'finalizing'
              || (st.running === true && st.phase !== 'idle' && st.phase !== 'completed' && st.phase !== 'error')
            )
          )
          if (!busy) {
            restartAllPreviews()
          } else if (Date.now() > waitDeadline) {
            message.warning(t('等待持续分析停止超时，已强制刷新'))
            restartAllPreviews()
          } else {
            setTimeout(waitAnalysisIdle, 500)
          }
        }
        setTimeout(waitAnalysisIdle, 500)
      },
    })
  }, [send, modal])

  // ── P0 UI 优化：切片面板定位 / 批量确认 / 空态启动持续分析 ──
  const clipPanelRef = useRef<HTMLDivElement>(null)
  const actionsBarRef = useRef<HTMLDivElement>(null)
  const [actionsBarWidth, setActionsBarWidth] = useState<number | undefined>(undefined)

  useEffect(() => {
    const el = actionsBarRef.current
    if (!el) return
    const updateWidth = () => {
      const w = Math.round(el.getBoundingClientRect().width)
      if (w > 0) setActionsBarWidth(w)
    }
    updateWidth()
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(() => updateWidth())
      ro.observe(el)
      return () => ro.disconnect()
    }
  }, [])
  const scrollToClipPanel = useCallback(() => {
    clipPanelRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }, [])
  const handleConfirmAllClips = (targets: ClipSegment[]) => {
    let confirmed = 0
    for (const clip of targets) {
      if (handleConfirmClip(clip, { syncTargets: false, boundsOnly: true })) confirmed += 1
    }
    if (confirmed > 0) message.success(t('已确认 {count} 个切片', { count: confirmed }))
  }
  const openAnalysisModal = () => {
    const targetRoomIds = currentTargetIds
    if (targetRoomIds.length === 0) {
      message.warning(t('请先选择房间'))
      return
    }
    openedWithMultiRef.current = targetRoomIds.length >= 2
    setContinuousTargetRoomIds(targetRoomIds)
    setContinuousMainRoom(targetRoomIds[0])
    // 保留上次持续/单次模式，避免每次打开都变回单次导致「点两次」
    setContinuousModalOpen(true)
  }

  return (
    <div style={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
      {/* 首次使用引导（localStorage 记忆，完成后不再弹出） */}
      <Onboarding />
      {/* WebSocket 连接状态提示（防抖：仅在断开超过 2 秒后显示） */}
      {showDisconnectAlert && (
        <Alert
          type="error"
          message={t('WebSocket 连接断开，正在重连...')}
          banner
          showIcon
        />
      )}
      {/* 顶部操作栏 */}
      <div className="workbench-toolbar">
        <div className="workbench-toolbar__row">
          <Space className="workbench-toolbar__identity" wrap size={8}>
            <h2 style={{ margin: 0, fontSize: 18, fontWeight: 600 }}>{t('多房间工作台')}</h2>
            <span style={{ color: 'var(--text-tertiary)', fontSize: 13 }}>
              {t('{count} 个房间', { count: rooms.length })}
            </span>
            <Select
              size="middle"
              value={sortBy}
              onChange={setSortBy}
              style={{ width: 110, marginLeft: 8, fontSize: 12 }}
              options={[
                { value: 'default', label: t('默认排序') },
                { value: 'status', label: t('按状态') },
                { value: 'platform', label: t('按平台') },
                { value: 'name', label: t('按名称') },
              ]}
            />
            <Tooltip title={
              continuousAnalyzing
                ? (() => {
                    const ca = continuousAnalysisStatus
                    const mainName = rooms.find(r => r.room_id === (ca?.room_id || continuousRoomId))?.streamer_name
                      || ca?.room_id
                      || continuousRoomId
                      || t('当前主房')
                    if (ca?.phase === 'stopping') {
                      return t('正在停止持续分析（主房：{name}）', { name: mainName })
                    }
                    if (ca?.phase === 'stalled' || ca?.stalled) {
                      return t('未检测到对局，分析已暂停（主房：{name}）', { name: mainName })
                    }
                    if (ca?.phase === 'finalizing' || ca?.analysis_stage === '收尾中') {
                      return t('正在收尾确认回合（主房：{name}），此时停止可能中断收尾扫描', { name: mainName })
                    }
                    return t('停止持续分析（主房：{name}）', { name: mainName })
                  })()
                : analysisTooltip
            }>
              <span>
                <Button
                  size="middle"
                  danger={continuousAnalyzing && continuousAnalysisStatus?.phase !== 'stopping'}
                  loading={continuousSubmitting || continuousAnalysisStatus?.phase === 'stopping'}
                  disabled={
                    continuousAnalysisStatus?.phase === 'stopping'
                    || continuousSubmitting
                    || (!continuousAnalyzing && !analysisEnabled)
                  }
                  onClick={() => {
                    if (!continuousAnalyzing && !analysisEnabled) {
                      if (currentTargetRoomList.length < 1) return
                      if (!targetHasRecordings) {
                        message.warning(t('请先开始录制'))
                        return
                      }
                      if (!targetAlignGroupReady) {
                        scrollToAlignButton()
                        return
                      }
                      return
                    }
                    if (continuousAnalyzing) {
                      const activeRoomId = continuousActiveRoomRef.current || continuousRoomId || undefined
                      const ca = useAppStore.getState().continuousAnalysisStatus
                      if (ca?.phase === 'stopping') {
                        message.info(t('持续分析正在停止，请稍候'))
                        return
                      }
                      // 每次打开都重置操作值；Radio.defaultValue 不会自动回写 ref，
                      // 否则上一次选择“仅停止分析”会污染下一次确认。
                      stopModeRef.current = 'stop_with_finalize'
                      // 只能停止本次持续分析的目标房，禁止误停其它独立录制任务。
                      const activeTargetIds = new Set(
                        Array.isArray(ca?.target_room_ids) && ca.target_room_ids.length > 0
                          ? ca.target_room_ids
                          : continuousTargetRoomIds,
                      )
                      if (activeRoomId) activeTargetIds.add(activeRoomId)
                      const recordingRooms = useAppStore.getState().rooms.filter(
                        r => r.is_recording && activeTargetIds.has(r.room_id),
                      )
                      modal.confirm({
                        title: t('停止持续分析'),
                        content: (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 12, marginTop: 12 }}>
                            <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                              {t('当前状态：')}<strong>{ca?.analysis_stage || ca?.phase || t('运行中')}</strong>
                              {ca?.scan_elapsed_sec ? ` · 已运行 ${Math.floor(ca.scan_elapsed_sec)}s` : ''}
                            </div>
                            <Radio.Group
                              defaultValue="stop_with_finalize"
                              onChange={(e) => { stopModeRef.current = e.target.value }}
                            >
                              <Space direction="vertical">
                                <Radio value="stop_with_finalize">
                                  {t('停止录制并收尾（推荐）')}<br />
                                  <span style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>
                                    {recordingRooms.length > 0
                                      ? t('先停录（{count} 间房），后端自动补扫尾部回合后完成', { count: recordingRooms.length })
                                      : t('后端自动补扫尾部回合后完成')}
                                  </span>
                                </Radio>
                                <Radio value="stop_only">
                                  {t('仅停止分析（立即停止）')}<br />
                                  <span style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{t('立即停止分析，不补扫尾部；最后几分钟的回合可能不会补入列表')}</span>
                                </Radio>
                              </Space>
                            </Radio.Group>
                          </div>
                        ),
                        okText: t('确认停止'),
                        okButtonProps: { danger: true },
                        cancelText: t('取消'),
                        onOk: () => {
                          if (stopModeRef.current === 'stop_with_finalize' && recordingRooms.length > 0) {
                            recordingRooms.forEach(r => send('stop_recording', { room_id: r.room_id }))
                          } else if (stopModeRef.current === 'stop_only') {
                            send('stop_continuous_analysis', { main_room_id: activeRoomId, immediate: true })
                          } else {
                            send('stop_continuous_analysis', { main_room_id: activeRoomId })
                          }
                          setContinuousModalOpen(false)
                        },
                      })
                    } else {
                      openAnalysisModal()
                    }
                  }}
                >
                  {continuousAnalysisStatus?.phase === 'stopping'
                    ? t('停止中…')
                    : continuousAnalyzing
                      ? t('停止持续分析')
                      : t('分析导出')}
                </Button>
              </span>
            </Tooltip>
            {analysisNeedsAlign && (
              <Button type="link" size="small" onClick={scrollToAlignButton} style={{ padding: '0 4px' }}>
                {t('去对齐')}
              </Button>
            )}
          </Space>
          <div ref={actionsBarRef} className="workbench-toolbar__actions-wrapper" style={{ display: 'inline-flex' }}>
            <Space className="workbench-toolbar__actions" wrap size={8}>
            <Button
              size="middle"
              onClick={() => {
                if (rooms.length > 0) {
                  setSelectedRoomIds(new Set(rooms.map(r => r.room_id)))
                  message.info(t('已选中 {count} 个房间', { count: rooms.length }))
                }
              }}
              disabled={rooms.length === 0}
            >
              {t('全选')}
            </Button>
            <Button
              ref={alignButtonRef}
              size="middle"
              icon={<SyncOutlined spin={aligning} />}
              onClick={handleAlignLive}
              loading={aligning}
              disabled={aligning || selectedRoomIds.size === 0}
            >
              {aligning ? t('对齐中...') : t('一键对齐')}
            </Button>

            <RefreshButton
              onShortClick={handleRefreshShortClick}
              onLongPress={handleRefreshLongPress}
            />

            <Button
              size="middle"
              type={allMuted ? 'primary' : 'default'}
              icon={allMuted ? <AudioMutedOutlined /> : <SoundOutlined />}
              onClick={() => {
                const newMuted = !allMuted
                setAllMuted(newMuted)
              }}
              disabled={rooms.length === 0}
            >
              {allMuted ? t('取消静音') : t('静音')}
            </Button>
            <Tooltip title={batchRecordTooltip}>
              <span>
                <Button
                  size="middle"
                  type="primary"
                  icon={<VideoCameraOutlined />}
                  onClick={handleBatchRecord}
                  disabled={batchRecordDisabled}
                >
                  {t('批量录制')}
                </Button>
              </span>
            </Tooltip>
            <Tooltip title={batchStopTooltip}>
              <span>
                <Button
                  size="middle"
                  danger
                  onClick={handleBatchStop}
                  disabled={batchStopDisabled}
                >
                  {t('批量停止')}
                </Button>
              </span>
            </Tooltip>
          </Space>
          </div>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16, minWidth: 0, marginTop: 4 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flexShrink: 0 }}>
            <AnalysisProgress
              status={continuousAnalysisStatus}
              compact
              exportSummary={exportSummary}
              onGoToClips={scrollToClipPanel}
              onResumeFinalization={handleResumeFinalization}
            />
            {draftSessionStatus === 'failed' && (
              <Button
                size="small"
                loading={jianyingLoading}
                disabled={jianyingLoading}
                onClick={() => void runAnalysisDraftIfNeeded('retry')}
                style={{ height: 28, fontSize: 12, borderRadius: 'var(--radius-xs)' }}
              >
                {t('重试生成草稿')}
              </Button>
            )}
          </div>

          {/* 添加直播间输入框和按键（移动到持续分析状态栏后方，与上方全选到批量停止按键等宽等高） */}
          <div
            className="workbench-toolbar__add-room"
            style={{
              width: actionsBarWidth ? `${actionsBarWidth}px` : undefined,
              minWidth: 260,
              maxWidth: 620,
              marginLeft: 'auto',
              flexShrink: 0,
            }}
          >
            <Tooltip
              open={roomUrlValidation.status !== 'idle'}
              title={roomUrlValidation.message}
              color={
                roomUrlValidation.status === 'error'
                  ? 'var(--state-error)'
                  : roomUrlValidation.status === 'success'
                    ? 'var(--state-success)'
                    : undefined
              }
              placement="bottomRight"
            >
              <Space.Compact style={{ width: '100%' }}>
                <Input
                  placeholder={t('粘贴直播间链接...')}
                  value={url}
                  onChange={e => {
                    setUrl(e.target.value)
                    if (roomUrlValidation.status !== 'idle') {
                      setRoomUrlValidation({ status: 'idle', message: '' })
                    }
                  }}
                  onPressEnter={handleAddRoom}
                  disabled={loading}
                />
                <Button
                  type="primary"
                  icon={<PlusOutlined />}
                  onClick={handleAddRoom}
                  loading={loading}
                  disabled={!url.trim()}
                  style={{ fontWeight: 600 }}
                >
                  {t('添加')}
                </Button>
              </Space.Compact>
            </Tooltip>
          </div>
        </div>
      </div>

      {refiningClipId && (() => {
        const alignS = getAlignStatus(timelineContext, timelineInvalidated)
        const axisLabel = alignS === 'ready' ? t('公共时间轴') : t('预览时间轴')
        return (
          <div style={{ padding: '6px 24px', background: 'rgba(250, 173, 20, 0.08)', borderBottom: '1px solid rgba(250, 173, 20, 0.25)', fontSize: 12 }}>
            <span style={{ color: 'var(--state-warning-dark, #ff9f0a)' }}>{t('精修模式：当前为{axis}，与录制文件可能有 2–5 秒延迟。拖拽标记请使用 I/O 键精确定位，确认前可预览入点前后各 1.5 秒。', { axis: axisLabel })}</span>
          </div>
        )
      })()}

      {/* 主内容区 */}
      <div style={{ flex: 1, display: 'flex', overflow: 'hidden' }}>
        {/* 左侧：房间卡片 + 控制栏 */}
        <div style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>

          {/* 房间卡片网格 — 放大通过 CSS position:fixed 在 RoomCard 内部实现，不销毁实例 */}
          <div
            ref={gridContainerRef}
            className="workbench-room-scroll"
            style={{ flex: 1, minHeight: 0, overflowY: 'auto', overflowX: 'hidden', padding: '16px 24px' }}
          >
            {rooms.length === 0 ? (
              <Empty
                description={t('暂无房间 · 在上方粘贴直播间链接开始')}
                style={{ marginTop: 100 }}
              />
            ) : (
              <Row gutter={[16, 16]}>
                {sortedRooms.map(room => {
                  const isExpanded = expandedRoomId === room.room_id
                  return (
                    <Col
                      key={room.room_id}
                      // UI-14：列数按房间数决定（1→1、2→2、3–4→2、5–9→3、10–12→4）。
                      // 固定 3 列时，2 路只占左侧两张小卡片、右侧大片空白。
                      xs={24}
                      sm={isExpanded ? 24 : gridSpan}
                      lg={isExpanded ? 24 : gridSpan}
                      xl={isExpanded ? 24 : gridSpan}
                    >
                      <RoomCard
                        room={room}
                        send={send}
                        selected={selectedRoomIds.has(room.room_id)}
                        multiSelected={selectedRoomIds.size > 1 && selectedRoomIds.has(room.room_id)}
                        onSelect={handleSelect}
                        onConnect={handleConnect}
                        onDisconnect={handleDisconnect}
                        onStartRecord={handleStartRecord}
                        onStopRecord={handleStopRecord}
                        onRemove={handleRemove}
                        onTogglePreview={handleTogglePreview}
                        onToggleMute={handleToggleMute}
                        onFullscreen={handleExpandRoom}
                        onBrowserFullscreen={handleBrowserFullscreen}
                        onToggleMultiSelect={handleToggleMultiSelect}
                        expandedRoomId={expandedRoomId}
                        onCollapse={handleCollapse}
                        previewPos={expandedRoomId === room.room_id ? (previewPositions[room.room_id] ?? 0) : 0}
                        previewDuration={
                          expandedRoomId === room.room_id && isNoDvrPreviewMode(room.preview_mode)
                            ? Math.max(recordedDurationHint, timelineView?.duration ?? 0)
                            : 0
                        }
                        followLive={expandedRoomId === room.room_id ? timelineFollowLive : true}
                        onPlayPause={handleControlPlayPause}
                        onSeekBack={handleControlSeekBack}
                        onSeekFwd={handleControlSeekFwd}
                        onSeekTo={handleExpandedPreviewSeek}
                        recordingTick={Math.floor(timelineTick / 4)}
                        detectedRounds={detectedRoundsByRoom.get(room.room_id)}
                        mainWindowStart={timelineView?.windowStart ?? null}
                        isCommonMode={!!(commonMode && timelineContext)}
                      />
                    </Col>
                  )
                })}
              </Row>
            )}
          </div>

          {/* 底部控制栏 */}
          <ControlBar
            room={timelineRoom}
            autoBoundRoomName={autoBoundRoomName}
            multiSelectCount={selectedRoomIds.size > 1 ? selectedRoomIds.size : 0}
            loopPreview={loopPreview}
            clips={clips}
            previewPos={previewPositions[timelineRoom?.room_id ?? ''] ?? 0}
            followLive={timelineFollowLive}
            isScrubbing={timelineScrubbing}
            frozenWindowStart={frozenWindowStart}
            alignStatus={alignStatus}
            previewDrifted={previewDrifted}
            timelineView={timelineView}
            axis={
              isRecordingReviewMode(timelineRoom?.preview_mode)
                ? 'recording_review'
                : timelineView
                  ? 'common'
                  : usesLocalRecordingAxis(timelineRoom)
                    ? 'recording'
                    : 'preview'
            }
            continuousStatus={continuousAnalysisStatus}
            analysisProgress={(() => {
              const rec = continuousAnalysisStatus?.recorded_duration ?? 0
              const analyzed = continuousAnalysisStatus?.analyzed_duration ?? 0
              return rec > 0 ? Math.min(1, analyzed / rec) : undefined
            })()}
            scanRange={continuousAnalysisStatus?.scan_range ?? null}
            onSeek={handleTimelineSeek}
            onScrubStart={handleTimelineScrubStart}
            onScrubEnd={handleTimelineScrubEnd}
            onPlayPause={handleControlPlayPause}
            onSeekBack={handleControlSeekBack}
            onSeekFwd={handleControlSeekFwd}
            playbackRate={playbackRate}
            onPlaybackRateChange={handleSetPlaybackRate}
            onMarkIn={handleControlMarkIn}
            onMarkOut={handleControlMarkOut}
            onAddClip={handleControlAddClip}
            onToggleLoop={handleToggleLoop}
            onGoLive={handleGoLive}
            zoomLevel={timelineZoom}
            onZoomChange={setTimelineZoom}
            onMarkerDrag={handleMarkerDrag}
            onMarkerDragEnd={handleMarkerDragEnd}
            onDeleteMarker={handleDeleteMarker}
            localDragMark={localDragMark}
            activeRefine={activeRefineRange}
            recordedDurationHint={recordedDurationHint}
            dvrStart={dvrStart}
            dvrReplay={dvrReplay}
            onHighlightClick={handleHighlightClick}
          />
        </div>

        {/* 右侧面板 */}
        <div
          ref={clipPanelRef}
          style={{
            width: 320,
            borderLeft: '1px solid var(--border-default)',
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
            minHeight: 0,
          }}
        >
          {/* 切片列表 */}
          <ClipList
            clips={clips}
            roomsById={roomsById}
            onDelete={handleDeleteClip}
            onExport={handleExportClip}
            onExportMany={handleExportMany}
            onOpenFile={handleOpenExportFile}
            onOpenFolder={handleOpenExportFolder}
            onCancelExport={handleCancelExport}
            exportProgress={exportProgressMap}
            onSelectClip={handleSelectClip}
            onConfirmClip={handleConfirmClip}
            onConfirmAndExport={handleConfirmAndExport}
            refiningClipId={refiningClipId}
            selectedClipIds={clipSelectedIds}
            onSelectedClipIdsChange={setClipSelectedIds}
            onConfirmAll={handleConfirmAllClips}
          />
        </div>
      </div>

      {/* 导出预览弹窗 */}
      <Modal
        title={t('导出切片预览')}
        open={!!previewClip}
        onCancel={handleCancelExportModal}
        footer={[
          <Button key="cancel" onClick={handleCancelExportModal}>{t('取消')}</Button>,
          <Button
            key="export"
            type="primary"
            onClick={handleConfirmExport}
          >
            {t('确认导出')}
          </Button>,
        ]}
      >
        {previewClip && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <div>
              <strong>{t('房间：')}</strong>
              {previewClip.room_name || rooms.find(r => r.room_id === previewClip.room_id)?.streamer_name || t('未知房间')}
            </div>
            <div><strong>{t('入点：')}</strong>{formatTime(previewClip.start)}</div>
            <div><strong>{t('出点：')}</strong>{formatTime(previewClip.end)}</div>
            <div><strong>{t('时长：')}</strong>{formatClipDuration(previewClip.end - previewClip.start)}</div>
            {/* UI-20：录制轴是"实际会切到哪里"的实现细节，主区只保留公共轴。
                两组时间并列同屏时，用户分不清该读哪一组（现场反馈过）。
                折进「详情」后主区只有一套时间。 */}
            <Collapse
              size="small"
              ghost
              items={[{
                key: 'detail',
                label: <span style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>{t('详情')}</span>,
                children: (
                  <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                    <div>
                      <strong>{t('实际导出（录制轴）：')}</strong>
                      {previewClip.recording_start_sec != null && previewClip.recording_end_sec != null
                        ? `${formatTime(previewClip.recording_start_sec)} → ${formatTime(previewClip.recording_end_sec)}`
                        : t('提交后由后端计算')}
                    </div>
                  </div>
                ),
              }]}
            />
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6, minWidth: 0 }}>
              <strong>{t('导出预设')}</strong>
              <Select
                value={exportPresetId}
                onChange={setExportPresetId}
                style={{ width: '100%', minWidth: 0 }}
                options={EXPORT_PRESETS.map(p => ({
                  value: p.id,
                  label: p.name,
                  title: `${p.name} — ${p.description}`,
                }))}
              />
            </div>
          </div>
        )}
      </Modal>

      <Modal
        title={t('剪映草稿已生成')}
        open={!!jianyingResult?.success}
        onCancel={() => setJianyingResult(null)}
        footer={[
          <Button key="close" onClick={() => setJianyingResult(null)}>{t('关闭')}</Button>,
          <Button
            key="open"
            type="primary"
            onClick={() => {
              const dir = jianyingResult?.draft_dir
              if (dir && window.electronAPI?.showItemInFolder) {
                void window.electronAPI.showItemInFolder(dir)
              }
              setJianyingResult(null)
            }}
          >
            {t('打开草稿目录')}
          </Button>,
        ]}
      >
        {jianyingResult && (
          <>
            <p>{t('草稿名：{name}', { name: jianyingResult.draft_name ?? '' })}</p>
            <p>{t('轨道：{tracks}', { tracks: jianyingResult.tracks ?? 0 })}　{t('片段：{segments}', { segments: jianyingResult.segments ?? 0 })}</p>
            <p>
              {t('请求 {req} · 写入 {inc} · 跳过 {skip}', {
                req: jianyingResult.requested_clip_count ?? 0,
                inc: jianyingResult.included_clip_count ?? 0,
                skip: jianyingResult.skipped_clip_count ?? 0,
              })}
            </p>
            {/* 逐条跳过明细：聚合告警分辨不出是哪道门禁拦的（现场 5 条共用一句话） */}
            {(jianyingResult.skipped || []).length > 0 && (
              <div style={{ marginTop: 6 }}>
                <div style={{ fontWeight: 600, fontSize: 12 }}>{t('跳过明细')}</div>
                <ul style={{ margin: '4px 0 0', paddingLeft: 18, fontSize: 12 }}>
                  {(jianyingResult.skipped || []).map((s, i) => (
                    <li key={i}>
                      {`${s.label || s.round_key || t('切片')}　${s.reason_code || ''}`}
                      {s.start != null && s.end != null
                        ? `　${formatTime(Number(s.start))}→${formatTime(Number(s.end))}`
                        : ''}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {(jianyingResult.warnings || []).length > 0 && (
              <ul>{jianyingResult.warnings!.map((w, i) => <li key={i}>{w}</li>)}</ul>
            )}
            <p style={{ color: 'var(--text-tertiary)', fontSize: 12 }}>
              {t('剪映中需重启或进出一次草稿以刷新列表')}
            </p>
          </>
        )}
      </Modal>

      {/* 分析导出 Modal（持续分析 + 同步分析导出合并） */}
      <Modal
        title={analysisIsContinuous ? t('持续分析设置') : t('多房间同步分析')}
        open={continuousModalOpen}
        onCancel={() => setContinuousModalOpen(false)}
        width={520}
        footer={[
          <Button key="cancel" onClick={() => setContinuousModalOpen(false)}>{t('取消')}</Button>,
          <Button
            key="confirm"
            type="primary"
            loading={continuousSubmitting}
            disabled={
              !continuousMainRoom
              || (analysisIsContinuous && !continuousTargetRooms.every(r => r.is_recording))
              || (!analysisIsContinuous && selectedRoomList.length > 1 && !targetAlignGroupReady)
            }
            onClick={handleConfirmAnalysisExport}
          >
            {analysisIsContinuous ? t('开始持续分析') : t('开始分析并入列')}
          </Button>,
        ]}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {!analysisIsContinuous && selectedRoomList.length > 1 && !targetAlignGroupReady && (
            <div style={{
              padding: '8px 12px', borderRadius: 'var(--radius-xs)',
              background: 'rgba(255, 153, 10, 0.15)', fontSize: 12, color: 'var(--state-warning-dark)',
              border: '1px solid var(--state-warning-dark)',
            }}>
              {t('⚠ 多房间分析导出需要先点击「一键对齐」，否则各房间切片无法同步对齐')}
            </div>
          )}
          <div style={{
            padding: '8px 12px', borderRadius: 'var(--radius-xs)',
            background: 'var(--bg-tertiary)', fontSize: 12, color: 'var(--text-secondary)',
          }}>
            {analysisIsContinuous
              ? t('边录边分析主直播间高光，自动同步导入所有目标房间的切片列表（目标 {count} 间）。切片入列后需确认再导出。', { count: continuousTargetRooms.length })
              : t('分析主直播间高光，按对齐偏移映射到所有目标房间的切片列表（目标 {count} 间）。入列待确认，不会自动导出。', { count: continuousTargetRooms.length })}
          </div>
          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>{t('主直播间（用于高光分析）')}</div>
            <Radio.Group
              value={continuousMainRoom}
              onChange={(e) => setContinuousMainRoom(e.target.value)}
              style={{ display: 'flex', flexDirection: 'column', gap: 6 }}
            >
              {continuousTargetRooms.map(r => (
                <Radio key={r.room_id} value={r.room_id}>
                  {r.streamer_name || r.room_id}
                  {!r.record_output_path && <span style={{ color: 'var(--state-error)', marginLeft: 8 }}>{t('（无录制文件）')}</span>}
                  {analysisIsContinuous && !r.is_recording && <span style={{ color: 'var(--state-error)', marginLeft: 8 }}>{t('（未在录制）')}</span>}
                </Radio>
              ))}
            </Radio.Group>
          </div>
          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>{t('直播类型')}</div>
            <Radio.Group
              value={analysisGameType}
              onChange={(e) => setAnalysisGameType(e.target.value)}
              optionType="button"
              buttonStyle="solid"
            >
              <Radio.Button value="valorant_round">{t('无畏契约')}</Radio.Button>
              <Radio.Button
                value="generic"
                disabled={!isContinuousAnalysisModeAllowed('generic', analysisIsContinuous)}
              >
                {t('通用直播')}
              </Radio.Button>
            </Radio.Group>
            {!isContinuousAnalysisModeAllowed(analysisGameType, analysisIsContinuous) && (
              <div style={{ color: 'var(--state-warning)', marginTop: 6 }}>
                {t('持续分析目前只支持无畏契约回合，请改选无畏契约或取消持续分析')}
              </div>
            )}
          </div>

          {isValorantRoundCutting && (
            <div>
              <div style={{ fontWeight: 600, marginBottom: 8 }}>{t('视角策略')}</div>
              <Radio.Group
                value={valorantSourceProfile}
                onChange={(e) => setValorantSourceProfile(e.target.value)}
                optionType="button"
                buttonStyle="solid"
              >
                <Radio.Button value="auto">{t('自动识别')}</Radio.Button>
                <Radio.Button value="pov">{t('主播 / 第一视角')}</Radio.Button>
                <Radio.Button value="broadcast">{t('官方赛事 / 二路解说')}</Radio.Button>
              </Radio.Group>
              <div style={{ marginTop: 6, fontSize: 12, color: 'var(--text-secondary)' }}>
                {valorantSourceProfile === 'pov' && t('纯第一视角画面，纯 OCR 极速检测，适合主播天梯排位')}
                {valorantSourceProfile === 'broadcast' && t('带视觉模型深度审计，严格截断慢动作回放与暂停，适合官方比赛与二路转播')}
                {valorantSourceProfile === 'auto' && t('根据直播间标题和主播信息自动适配策略（可手动强制指定）')}
              </div>
            </div>
          )}

          <div style={{
            display: 'flex', alignItems: 'center', gap: 24, flexWrap: 'wrap',
            padding: '10px 12px', borderRadius: 'var(--radius-xs)',
            background: 'var(--bg-tertiary)',
          }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <strong>{t('持续分析')}</strong>
              <Switch
                checked={analysisIsContinuous}
                onChange={(checked) => {
                  setAnalysisIsContinuous(checked)
                }}
                disabled={continuousAnalyzing}
              />
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <strong>{t('完成后生成剪映草稿')}</strong>
              <Switch
                checked={wantAnalysisDraft}
                onChange={(checked) => {
                  setWantAnalysisDraft(checked)
                  try {
                    localStorage.setItem('lsc.wantAnalysisDraft', checked ? '1' : '0')
                  } catch {
                    /* localStorage 不可用时静默降级 */
                  }
                }}
                disabled={continuousAnalyzing || continuousSubmitting}
              />
            </div>
          </div>
        </div>
      </Modal>
    </div>
  )
}
