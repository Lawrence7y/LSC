import { useState, useEffect, useMemo, memo, useRef } from 'react'
import { Card, Button, Tooltip, App, Select } from 'antd'
import {
  PlayCircleOutlined,
  PauseCircleOutlined,
  StepBackwardOutlined,
  StepForwardOutlined,
  DeleteOutlined,
  LinkOutlined,
  DisconnectOutlined,
  VideoCameraOutlined,
  StopOutlined,
  SoundOutlined,
  AudioMutedOutlined,
  FullscreenOutlined,
  FullscreenExitOutlined,
  ShrinkOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import { RoomSession } from '@/types'
import { VideoPreview } from '@/components/VideoPreview'
import { formatTime } from '@/utils/time'
import { clampSeekToRange, computeExpandedPreviewWindow } from '@/utils/timelineWindow'
import { useAutoHideControls } from '@/hooks/useAutoHideControls'
import { usePictureInPicture } from '@/hooks/usePictureInPicture'
import { normalizeReplayBufferSeconds } from '@/utils/replaySettings'
import { isNoDvrPreviewMode } from '@/utils/timelineCoords'
import { readPlayhead, retainClockLoop, subscribeClock } from '@/utils/playheadStore'
import { useAppStore } from '@/store/appStore'
import { confirmDangerous } from '@/utils/confirmDangerous'
import { useI18n, t } from '@/i18n'
import { isCredentialError } from '@/utils/roomError'

function openCredentialSettings(e: React.MouseEvent) {
  e.stopPropagation()
  useAppStore.getState().setSettingsDrawerOpen(true)
}

function credentialSettingsAvailable(room: RoomSession): boolean {
  // The capability declaration, rather than a platform-name branch, owns
  // whether the configured Cookie/credential provider has a settings surface.
  return (room.pipeline_health?.credential_kinds || []).length > 0
}

function credentialErrorTitle(room: RoomSession): string {
  const label = room.platform_name || room.platform || t('平台')
  return t('需要{label}凭据', { label })
}

function readMseBuffered(video: HTMLVideoElement | undefined | null): { start: number; end: number } {
  try {
    const ranges = video?.buffered
    if (ranges && ranges.length > 0) {
      return { start: ranges.start(0), end: ranges.end(ranges.length - 1) }
    }
  } catch {
    // SourceBuffer 更新中可能抛 InvalidStateError
  }
  return { start: 0, end: 0 }
}

/**
 * 「窗口播放」图标：外框 + 右下角实心小窗（业界通用的画中画语汇）。
 *
 * 刻意不用 ShrinkOutlined（向内收拢的箭头，已被「缩小回网格」占用），也不用
 * FullscreenOutlined（向外发散的箭头）：那两者都在讲“画面占多大”，而这里讲的是
 * “画面被放进一个小窗口继续播”——用户第一眼就该看出区别。
 */
function PiPWindowGlyph() {
  return (
    <svg className="room-card__pip-glyph" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <rect x="1.1" y="2.5" width="13.8" height="11" rx="2.4" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <rect x="7.2" y="8.2" width="6.4" height="4.3" rx="1.1" fill="currentColor" />
    </svg>
  )
}

/**
 * 放大态控制条（时间线 + 按键一体化）的空闲自动隐藏时长（ms）。
 * 鼠标在预览区静止这么久后，控制条向下滑出画面；再次移动/经过即滑出展示。
 */
const EXPANDED_CONTROLS_IDLE_MS = 2500

function expandedWindowFromVideo(opts: {
  liveDvr: boolean
  previewPos: number
  previewDuration: number
  markIn?: number | null
  markOut?: number | null
  video?: HTMLVideoElement | null
  followLive?: boolean
  replaySeconds?: number
}) {
  const buffered = readMseBuffered(opts.video)
  const duration = opts.video?.duration
  return computeExpandedPreviewWindow({
    liveDvr: opts.liveDvr,
    previewPos: opts.previewPos,
    bufferedStart: buffered.start,
    bufferedEnd: buffered.end,
    previewDuration: opts.previewDuration,
    fileDuration: Number.isFinite(duration) ? duration as number : 0,
    markIn: opts.markIn,
    markOut: opts.markOut,
    followLive: opts.followLive,
    replaySeconds: opts.replaySeconds,
  })
}

interface RoomCardProps {
  room: RoomSession
  selected: boolean
  multiSelected?: boolean
  send: (type: string, data: any) => void
  onSelect: (roomId: string, e: React.MouseEvent) => void
  onConnect: (roomId: string) => void
  onDisconnect: (roomId: string) => void
  onStartRecord: (roomId: string) => void
  onStopRecord: (roomId: string) => void
  onRemove: (roomId: string) => void
  onTogglePreview: (roomId: string, enabled: boolean) => void
  onToggleMute: (roomId: string) => void
  onFullscreen: (roomId: string) => void
  /** 浏览器原生全屏（video.requestFullscreen / exitFullscreen）切换 */
  onBrowserFullscreen?: (roomId: string) => void
  /** 点击 checkbox 切换多选状态（无需 Ctrl 键） */
  onToggleMultiSelect?: (roomId: string, e: React.MouseEvent) => void
  /** 当前区域放大的 roomId */
  expandedRoomId?: string | null
  /** 退出区域放大 */
  onCollapse?: (roomId: string) => void
  /** 父级共享录制计时 tick（秒级），避免每卡独立 setInterval */
  recordingTick?: number
  /** 放大态播放器控制：预览播放位置（秒，仅放大房间传入实时值） */
  previewPos?: number
  previewDuration?: number
  /** 放大预览条跟播：true 时播放头钉在右沿 */
  followLive?: boolean
  onPlayPause?: () => void
  onSeekBack?: () => void
  onSeekFwd?: () => void
  onSeekTo?: (roomId: string, time: number) => void
  /** AI 检测到的回合列表（用于在预览时间线上显示） */
  detectedRounds?: Array<{ start: number; end: number; confirm_status?: string }>
  /** 主时间线 windowStart（common 模式下用于同步指示） */
  mainWindowStart?: number | null
  /** 是否处于 common 模式 */
  isCommonMode?: boolean
}

/**
 * rooms_updated 广播每次都会创建新的 room 对象引用，即使字段值没有变化，
 * 也会导致 React.memo 默认浅比较认为 props 变了而触发重渲染。
 * 此比较器对 room 做字段级浅比较，只有真正影响渲染的字段变化时才重新渲染。
 */
function areRoomPropsEqual(prev: RoomCardProps, next: RoomCardProps): boolean {
  if (prev.selected !== next.selected) return false
  if (prev.multiSelected !== next.multiSelected) return false
  if (prev.send !== next.send) return false
  if (prev.onSelect !== next.onSelect) return false
  if (prev.onConnect !== next.onConnect) return false
  if (prev.onDisconnect !== next.onDisconnect) return false
  if (prev.onStartRecord !== next.onStartRecord) return false
  if (prev.onStopRecord !== next.onStopRecord) return false
  if (prev.onRemove !== next.onRemove) return false
  if (prev.onTogglePreview !== next.onTogglePreview) return false
  if (prev.onToggleMute !== next.onToggleMute) return false
  if (prev.onFullscreen !== next.onFullscreen) return false
  if (prev.onBrowserFullscreen !== next.onBrowserFullscreen) return false
  if (prev.onToggleMultiSelect !== next.onToggleMultiSelect) return false
  if (prev.expandedRoomId !== next.expandedRoomId) return false
  if (prev.onCollapse !== next.onCollapse) return false
  if (prev.recordingTick !== next.recordingTick) return false
  if (prev.onPlayPause !== next.onPlayPause) return false
  if (prev.onSeekBack !== next.onSeekBack) return false
  if (prev.onSeekFwd !== next.onSeekFwd) return false
  if (prev.onSeekTo !== next.onSeekTo) return false
  if (prev.previewDuration !== next.previewDuration) return false
  if (prev.followLive !== next.followLive) return false
  if (prev.detectedRounds !== next.detectedRounds) return false
  // previewPos 高频变化：仅当本卡处于放大态才参与比较，避免普通卡片每秒重渲染
  if (prev.previewPos !== next.previewPos && next.expandedRoomId != null && next.expandedRoomId === next.room.room_id) return false

  // room 字段级浅比较
  const a = prev.room
  const b = next.room
  if (a === b) return true
  return (
    a.room_id === b.room_id &&
    a.is_connected === b.is_connected &&
    a.is_connecting === b.is_connecting &&
    a.is_recording === b.is_recording &&
    a.is_recording_starting === b.is_recording_starting &&
    a.is_recording_queued === b.is_recording_queued &&
    a.recording_queue_position === b.recording_queue_position &&
    a.preview_enabled === b.preview_enabled &&
    a.preview_phase === b.preview_phase &&
    a.preview_paused === b.preview_paused &&
    a.preview_muted === b.preview_muted &&
    a.streamer_name === b.streamer_name &&
    a.stream_title === b.stream_title &&
    a.platform_name === b.platform_name &&
    a.last_error === b.last_error &&
    a.mse_error === b.mse_error &&
    a.record_started_at === b.record_started_at &&
    a.record_size_mb === b.record_size_mb &&
    a.mark_in === b.mark_in &&
    a.mark_out === b.mark_out &&
    a.stream_url === b.stream_url &&
    a.preview_mode === b.preview_mode
    && a.pipeline_health?.platform_id === b.pipeline_health?.platform_id
    && a.pipeline_health?.pipeline_mode === b.pipeline_health?.pipeline_mode
    && a.pipeline_health?.platform === b.pipeline_health?.platform
    && a.pipeline_health?.support_level === b.pipeline_health?.support_level
    && a.pipeline_health?.connection_policy === b.pipeline_health?.connection_policy
    && a.pipeline_health?.credential_status === b.pipeline_health?.credential_status
    && JSON.stringify(a.pipeline_health?.credential_kinds) === JSON.stringify(b.pipeline_health?.credential_kinds)
    && a.pipeline_health?.resolver === b.pipeline_health?.resolver
    && a.pipeline_health?.ingest === b.pipeline_health?.ingest
    && a.pipeline_health?.recording === b.pipeline_health?.recording
    && a.pipeline_health?.preview === b.pipeline_health?.preview
    && a.pipeline_health?.error === b.pipeline_health?.error
    && a.pipeline_health?.failure_kind === b.pipeline_health?.failure_kind
    && a.pipeline_health?.lease_id === b.pipeline_health?.lease_id
    && a.pipeline_health?.candidate_id === b.pipeline_health?.candidate_id
    && a.pipeline_health?.generation === b.pipeline_health?.generation
    && a.pipeline_health?.recovery_attempt === b.pipeline_health?.recovery_attempt
    && a.pipeline_health?.max_recovery_attempts === b.pipeline_health?.max_recovery_attempts
    && JSON.stringify(a.pipeline_health?.resources) === JSON.stringify(b.pipeline_health?.resources)
    && a.preview_epoch_id === b.preview_epoch_id
    && a.recording_id === b.recording_id
    && a.recording_media_start_mono === b.recording_media_start_mono
    && a.recording_start_mono === b.recording_start_mono
    && a.recording_to_preview_delta === b.recording_to_preview_delta
    && a.preview_review_start_sec === b.preview_review_start_sec
  )
}

export const RoomCard = memo(function RoomCard({
  room,
  selected,
  multiSelected = false,
  send,
  onSelect,
  onConnect,
  onDisconnect,
  onStartRecord,
  onStopRecord,
  onRemove,
  onTogglePreview,
  onToggleMute,
  onFullscreen,
  onBrowserFullscreen,
  onToggleMultiSelect,
  expandedRoomId,
  onCollapse,
  recordingTick = 0,
  previewPos = 0,
  previewDuration = 0,
  followLive = true,
  onPlayPause,
  onSeekBack,
  onSeekFwd,
  onSeekTo,
  detectedRounds = [],
  mainWindowStart = null,
  isCommonMode = false,
}: RoomCardProps) {
  const tick = recordingTick
  const { t } = useI18n()
  // context 版 modal/message：静态调用在 antd v5 下不跟随 ConfigProvider 主题
  const { modal, message } = App.useApp()
  const [disconnecting, setDisconnecting] = useState(false)
  const [localMuted, setLocalMuted] = useState(room.preview_muted)
  const [localVolume, setLocalVolume] = useState(1.0)
  const [volumeOpen, setVolumeOpen] = useState(false)
  const [isBrowserFullscreen, setIsBrowserFullscreen] = useState(false)
  const disconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const isExpanded = expandedRoomId === room.room_id
  // 放大态控制条（时间线 + 按键）交互标志：拖动中 / 画质下拉打开时钉住，不被空闲计时收起
  const [expandedControlsDragging, setExpandedControlsDragging] = useState(false)
  const [qualityOpen, setQualityOpen] = useState(false)

  // 同步后端广播的实际静音状态（覆盖乐观更新）
  useEffect(() => {
    setLocalMuted(room.preview_muted)
  }, [room.preview_muted])

  // 音量本地控制：初始化/跟随 video.volume（后端无音量接口，仅前端生效）
  useEffect(() => {
    const video = window.__msePlayers?.[room.room_id]?.player?.videoElement
    if (video && typeof video.volume === 'number') {
      setLocalVolume(video.volume)
    }
  }, [room.room_id, room.preview_enabled])

  // 浏览器全屏状态监听（video 元素全屏时图标切换为“退出全屏”）
  useEffect(() => {
    const onChange = () => {
      const video = window.__msePlayers?.[room.room_id]?.player?.videoElement
      setIsBrowserFullscreen(Boolean(video && document.fullscreenElement === video))
    }
    document.addEventListener('fullscreenchange', onChange)
    return () => document.removeEventListener('fullscreenchange', onChange)
  }, [room.room_id])

  useEffect(() => {
    return () => {
      if (disconnectTimerRef.current) {
        clearTimeout(disconnectTimerRef.current)
      }
    }
  }, [])

  // 注入录制指示条脉冲动画 CSS（全局共享，仅注入一次）
  useEffect(() => {
    const styleId = 'room-card-recording-pulse-style'
    if (document.getElementById(styleId)) return
    const style = document.createElement('style')
    style.id = styleId
    style.textContent = `
      @keyframes roomCardPulse {
        0%, 100% { opacity: 1; }
        50% { opacity: 0.4; }
      }
      .room-card-recording-bar {
        animation: roomCardPulse 1.5s ease-in-out infinite;
      }
      @keyframes livePulse {
        0%, 100% { opacity: 1; transform: scale(1); }
        50% { opacity: 0.35; transform: scale(0.85); }
      }
    `
    document.head.appendChild(style)
  }, [])

  const isLive = !!(room.preview_enabled && room.preview_phase === 'streaming' && room.preview_mode !== 'recording_review')
  const isRecordingReview = room.preview_mode === 'recording_review'

  const recordingElapsedSeconds = useMemo(() => {
    if (!room.is_recording || !room.record_started_at) return 0
    return (Date.now() - new Date(room.record_started_at).getTime()) / 1000
  }, [room.is_recording, room.record_started_at, tick])

  const recordedLabelRef = useRef<HTMLSpanElement>(null)
  const expStartLabelRef = useRef<HTMLSpanElement>(null)
  const expEndLabelRef = useRef<HTMLSpanElement>(null)
  const expThumbRef = useRef<HTMLSpanElement>(null)
  const expFillRef = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    if (!room.is_recording || !room.record_started_at) return
    const startedAt = new Date(room.record_started_at).getTime()
    const release = retainClockLoop()
    const unsub = subscribeClock(() => {
      const el = recordedLabelRef.current
      if (!el) return
      const sec = Math.max(0, (Date.now() - startedAt) / 1000)
      el.textContent = t('已录 {time}', { time: formatTime(sec) })
    })
    return () => {
      unsub()
      release()
    }
  }, [room.is_recording, room.record_started_at])

  /** 放大态播放控制所需派生量 */
  const isPreviewPlaying = room.preview_enabled && !room.preview_paused
  const videoElement = window.__msePlayers?.[room.room_id]?.player?.videoElement
  const configuredReplaySeconds = useAppStore((state) => state.settings.timeline_replay_seconds)
  const replayBufferSeconds = normalizeReplayBufferSeconds(configuredReplaySeconds)
  const isLivePreview = !isNoDvrPreviewMode(room.preview_mode)
  // 回看轴偏移带符号（本地文件原始 PTS 基座）+ 播放头，换算回录制轴
  const reviewStartSec = isRecordingReview
    ? (Number(room.preview_review_start_sec) || 0)
    : 0
  const supportsLiveDvr = isLivePreview && replayBufferSeconds > 0
  const expandedWindow = expandedWindowFromVideo({
    liveDvr: isLivePreview,
    previewPos: previewPos + reviewStartSec,
    previewDuration,
    markIn: room.mark_in,
    markOut: room.mark_out,
    video: videoElement,
    followLive: supportsLiveDvr && followLive,
    replaySeconds: replayBufferSeconds,
  })
  const expTimelineStart = expandedWindow.start
  const expTimelineEnd = expandedWindow.end
  const expTimelineSpan = Math.max(1e-6, expTimelineEnd - expTimelineStart)
  const replayBoundary = expandedWindow.purple
  const expProgressPct = expandedWindow.playheadPct
  const progressFillLeftPct = expandedWindow.fillLeftPct
  const progressFillWidthPct = expandedWindow.fillWidthPct
  const hasLiveDvrRange = expandedWindow.hasLiveDvr
  // 放大预览条一次拖动内冻结左右时间，避免直播 buffered.end 持续增长
  // 造成同一个鼠标位置映射到不同的实际秒数。
  const expandedDragWindowRef = useRef<ReturnType<typeof expandedWindowFromVideo> | null>(null)

  useEffect(() => {
    if (!isExpanded) return
    const release = retainClockLoop()
    const unsub = subscribeClock(() => {
      const video = window.__msePlayers?.[room.room_id]?.player?.videoElement
      const pos = video && Number.isFinite(video.currentTime)
        ? Math.max(0, video.currentTime)
        : readPlayhead(room.room_id)
      const win = expandedWindowFromVideo({
        liveDvr: isLivePreview,
        previewPos: pos + reviewStartSec,
        previewDuration,
        markIn: room.mark_in,
        markOut: room.mark_out,
        video,
        followLive: supportsLiveDvr && followLive,
        replaySeconds: replayBufferSeconds,
      })
      if (expStartLabelRef.current) expStartLabelRef.current.textContent = formatTime(win.start)
      if (expEndLabelRef.current) expEndLabelRef.current.textContent = formatTime(win.end)
      if (expThumbRef.current) expThumbRef.current.style.left = `${win.playheadPct}%`
      if (expFillRef.current) {
        expFillRef.current.style.left = `${win.fillLeftPct}%`
        expFillRef.current.style.width = `${win.fillWidthPct}%`
      }
    })
    return () => {
      unsub()
      release()
    }
  }, [isExpanded, room.room_id, isLivePreview, isRecordingReview, reviewStartSec, supportsLiveDvr, replayBufferSeconds, previewDuration, room.mark_in, room.mark_out, followLive])

  /**
   * 放大态控制条（时间线 + 按键一体化）显隐：鼠标在预览区经过/移动 → 滑出展示；
   * 静止 `EXPANDED_CONTROLS_IDLE_MS` → 自动向下隐藏（放大后默认隐藏，画面不被压住）。
   * 拖动时间线与画质下拉打开期间钉住；键盘焦点在条内时由 CSS `:focus-within` 兜底。
   */
  const {
    visible: expandedControlsVisible,
    reveal: revealExpandedControls,
    hide: hideExpandedControls,
  } = useAutoHideControls({
    enabled: isExpanded,
    idleMs: EXPANDED_CONTROLS_IDLE_MS,
    pinned: expandedControlsDragging || (qualityOpen && isExpanded),
  })

  /**
   * 「缩小为窗口播放」= 原生画中画（见 usePictureInPicture）。
   * 取的是**当前通道**的 video：回看模式下 registry.player 指向回看播放器，
   * 小窗自然跟随用户正在看的那一路，而不是永远抓直播流。
   */
  const {
    supported: pipSupported,
    active: pipActive,
    toggle: togglePip,
  } = usePictureInPicture(
    () => window.__msePlayers?.[room.room_id]?.player?.videoElement ?? null,
  )

  /**
   * 切换窗口播放：进入成功后**顺带收起区域放大**——同一路画面不该在卡片与小窗里各播一份，
   * 这正是「缩小为窗口播放」的完整语义（一次点击 = 缩小 + 窗口播放）；退出小窗只退小窗。
   */
  const handleTogglePip = async () => {
    const wasActive = pipActive
    const ok = await togglePip()
    if (!ok) {
      message.warning(t('无法进入窗口播放，请确认预览已出画后重试'))
      return
    }
    if (!wasActive) onCollapse?.(room.room_id)
  }

  const seekExpandedTimeline = (
    clientX: number,
    track: HTMLElement,
    frozenWindow?: ReturnType<typeof expandedWindowFromVideo> | null,
  ) => {
    if (!onSeekTo) return
    const video = window.__msePlayers?.[room.room_id]?.player?.videoElement
    const pos = video && Number.isFinite(video.currentTime)
      ? Math.max(0, video.currentTime)
      : previewPos
    const win = frozenWindow ?? expandedWindowFromVideo({
      liveDvr: isLivePreview,
      previewPos: pos + reviewStartSec,
      previewDuration,
      markIn: room.mark_in,
      markOut: room.mark_out,
      video,
      followLive: supportsLiveDvr && followLive,
      replaySeconds: replayBufferSeconds,
    })
    const span = Math.max(1e-6, win.end - win.start)
    const rect = track.getBoundingClientRect()
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)))
    let target = win.start + ratio * span
    if (win.hasLiveDvr) {
      const snapRatio = Math.min(0.08, 14 / Math.max(1, rect.width))
      if (ratio <= snapRatio) {
        target = win.purple
      }
    }
    // 落点必须收进可立即回放的范围（含边界安全边距）：贴边 seek 会被 mseSeek
    // 判成“缓冲外”，从而切到重量级的本地文件回看通道。
    onSeekTo(room.room_id, clampSeekToRange(target, win.start, win.end))
  }
  const overlayBtnStyle: React.CSSProperties = {
    color: 'var(--overlay-text, #f5f5f7)',
    background: 'var(--overlay-btn-bg, rgba(0,0,0,0.5))',
    backdropFilter: 'blur(8px)',
    borderRadius: 'var(--radius-md)',
  }
  /** 画质选择 / 静音 / 取消预览：放大与普通态共用，保证原有按键一个不少 */
  const qualitySelect = (
    <Select
      size="small"
      value={room.preview_quality || '高清'}
      onChange={(val) => {
        // 只发 set_preview_quality，后端负责保存 + 重启预览（避免前端 disable/enable 竞态）
        send('set_preview_quality', { room_id: room.room_id, quality: val })
      }}
      onClick={(e) => e.stopPropagation()}
      getPopupContainer={() => document.body}
      // 下拉挂在 body 上，指针离开卡片会触发控制条自动隐藏：打开期间钉住，关闭后重新展示
      onOpenChange={(open) => {
        setQualityOpen(open)
        if (!open) revealExpandedControls()
      }}
      // UI-13：88px 装不下「高清 720p」，实测被截断成「高清 …」。
      // 加宽到 104 并给下拉面板设最小宽度，保证四个档位都能完整显示。
      style={{ width: 104, fontSize: 11 }}
      popupMatchSelectWidth={false}
      options={[
        { value: '原画', label: t('原画') },
        { value: '高清', label: t('高清 720p') },
        { value: '标清', label: t('标清 480p') },
        { value: '流畅', label: t('流畅 360p') },
      ]}
    />
  )
  /** 音量控制：点击切换静音；悬停向上弹出竖向音量滑条（仅前端本地生效） */
  const muteBtn = (
    <div
      style={{ position: 'relative', display: 'flex', alignItems: 'center' }}
      onMouseEnter={() => setVolumeOpen(true)}
      onMouseLeave={() => setVolumeOpen(false)}
      onClick={(e) => e.stopPropagation()}
    >
      <Tooltip title={localMuted ? t('取消静音') : t('静音')}>
        <Button
          type="text"
          size="small"
          icon={localMuted ? <AudioMutedOutlined /> : <SoundOutlined />}
          style={overlayBtnStyle}
          onClick={(e) => {
            e.stopPropagation()
            // 本地图标即时翻转；store/后端由 onToggleMute 乐观更新
            setLocalMuted(!localMuted)
            onToggleMute(room.room_id)
          }}
        />
      </Tooltip>
      {volumeOpen && (
        <div
          style={{
            position: 'absolute',
            bottom: 'calc(100% + 8px)',
            left: '50%',
            transform: 'translateX(-50%)',
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            gap: 5,
            background: 'rgba(20, 22, 26, 0.92)',
            backdropFilter: 'blur(10px)',
            border: '1px solid rgba(255,255,255,0.12)',
            borderRadius: 10,
            padding: '8px 6px',
            boxShadow: '0 8px 24px rgba(0,0,0,0.45)',
            zIndex: 30,
          }}
        >
          <SoundOutlined style={{ color: 'var(--overlay-text, #f5f5f7)', fontSize: 12 }} />
          {/* 竖向滑条：垂直方向调节音量 */}
          <input
            type="range"
            min={0}
            max={100}
            value={Math.round(localVolume * 100)}
            onChange={(e) => {
              e.stopPropagation()
              const v = Number(e.target.value) / 100
              setLocalVolume(v)
              const video = window.__msePlayers?.[room.room_id]?.player?.videoElement
              if (video) {
                video.volume = v
                if (localMuted) {
                  video.muted = false
                  setLocalMuted(false)
                  if (room.preview_muted) onToggleMute(room.room_id)
                }
              }
            }}
            style={{
              width: 4,
              height: 84,
              accentColor: 'var(--brand-500)',
              cursor: 'pointer',
              writingMode: 'vertical-lr',
              direction: 'rtl',
            }}
          />
          <span style={{ color: 'var(--overlay-text, #f5f5f7)', fontSize: 11, minWidth: 30, textAlign: 'center', fontVariantNumeric: 'tabular-nums' }}>
            {Math.round(localVolume * 100)}%
          </span>
        </div>
      )}
    </div>
  )
  const stopPreviewBtn = (
    <Tooltip title={t('取消预览')}>
      <Button
                      aria-label={t('取消预览')}
        type="text"
        size="small"
        icon={<StopOutlined />}
        style={overlayBtnStyle}
        onClick={(e) => {
          e.stopPropagation()
          onTogglePreview(room.room_id, false)
        }}
      />
    </Tooltip>
  )
  /**
   * 「缩小为窗口播放」（原生画中画）。
   *
   * 与「缩小回网格」同为“离开放大态”的出口，但结果不同：这个把画面放进悬浮小窗继续看。
   * 设计语言与其他玻璃按钮一致（同为 small / 圆角 / 毛玻璃），差异靠三处一眼可辨：
   * ① 图标是“外框 + 右下角实心小窗”的画中画语汇；② 带文字标签「窗口播放」；
   * ③ 品牌青描边 + 淡青底，激活后整块变品牌色（与灰色玻璃图标按钮形成对比）。
   */
  const pipBtn = (
    <Tooltip
      title={
        !pipSupported
          ? t('当前环境不支持窗口播放（画中画）')
          : pipActive
            ? t('退出窗口播放，回到卡片预览')
            : t('缩小为窗口播放（画中画）：在悬浮小窗里继续看，腾出工作台')
      }
    >
      <Button
        type="text"
        size="small"
        disabled={!pipSupported}
        className={`room-card__pip-btn${pipActive ? ' room-card__pip-btn--active' : ''}`}
        onClick={(e) => {
          e.stopPropagation()
          void handleTogglePip()
        }}
      >
        <PiPWindowGlyph />
        <span>{t('窗口播放')}</span>
      </Button>
    </Tooltip>
  )

  return (
    <Card
      hoverable
      onClick={(e) => onSelect(room.room_id, e)}
      // 控制条显隐的信号源必须覆盖「预览画面 + 控制条」两者（挂在公共祖先上）：
      // 挂在预览容器上时，指针从画面移向控制条会先触发 pointerleave 而把条藏掉。
      onPointerEnter={revealExpandedControls}
      onPointerMove={revealExpandedControls}
      onPointerLeave={hideExpandedControls}
      className={`room-card${isExpanded ? ' room-card--expanded' : ''}${room.is_recording ? ' room-card--recording' : ''}${selected ? ' room-card--selected' : ''}${multiSelected ? ' room-card--multiselected' : ''}${isLive ? ' room-card--live' : ''}`}
      style={{
        background: selected ? 'var(--surface-2)' : 'var(--surface-1)',
        cursor: 'pointer',
      }}
      styles={{ body: { padding: '10px 12px 12px' } }}
    >
      {/* Header：checkbox | 平台 | 主播名 | LIVE/录制 */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 7,
          marginBottom: 8,
          minWidth: 0,
        }}
      >
        {onToggleMultiSelect && (
          <div
            role="checkbox"
            aria-checked={multiSelected || selected}
            tabIndex={0}
            onClick={(e) => {
              e.stopPropagation()
              onToggleMultiSelect(room.room_id, e)
            }}
            onKeyDown={(e) => {
              if (e.key === ' ' || e.key === 'Enter') {
                e.preventDefault()
                e.stopPropagation()
                onToggleMultiSelect(room.room_id, e as unknown as React.MouseEvent)
              }
            }}
            title={multiSelected || selected ? t('取消选择') : t('选择此房间')}
            style={{
              flexShrink: 0,
              width: 18,
              height: 18,
              borderRadius: 4,
              border: `1.5px solid ${
                multiSelected || selected
                  ? 'var(--brand-500)'
                  : 'var(--border-subtle)'
              }`,
              background:
                multiSelected || selected
                  ? 'var(--brand-500)'
                  : 'transparent',
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              transition: 'all .12s ease',
              color: '#ffffff',
              fontSize: 11,
              fontWeight: 700,
              lineHeight: 1,
              userSelect: 'none',
              boxSizing: 'border-box',
            }}
          >
            {multiSelected || selected ? '✓' : ''}
          </div>
        )}
        {(room.platform_name || room.platform) && (
          <span
            style={{
              fontSize: 10,
              fontWeight: 700,
              padding: '1px 6px',
              borderRadius: 4,
              background: 'rgba(49, 179, 174, 0.12)',
              color: 'var(--brand-500)',
              border: '1px solid rgba(49, 179, 174, 0.25)',
              flexShrink: 0,
            }}
          >
            {room.platform_name || room.platform}
          </span>
        )}
        <Tooltip title={room.streamer_name || t('未知主播')}>
          <span
            style={{
              flex: 1,
              minWidth: 0,
              fontWeight: 600,
              fontSize: 14,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {room.streamer_name || t('未知主播')}
          </span>
        </Tooltip>
        {multiSelected && (
          <span
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 4,
              padding: '1px 6px',
              borderRadius: 4,
              fontSize: 9,
              fontWeight: 600,
              background: 'rgba(77, 196, 191, 0.12)',
              color: 'var(--brand-500)',
              border: '1px solid rgba(77, 196, 191, 0.25)',
              flexShrink: 0,
            }}
          >
            <span
              style={{
                display: 'inline-block',
                width: 5,
                height: 5,
                borderRadius: '50%',
                background: 'var(--brand-500)',
              }}
            />
            {t('已选中')}
          </span>
        )}
        {isRecordingReview && (
          <div
            className="room-card__review-badge"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 4,
              flexShrink: 0,
              padding: '2px 8px',
              borderRadius: 6,
              background: 'rgba(175, 82, 222, 0.12)',
              border: '1px solid rgba(175, 82, 222, 0.25)',
            }}
          >
            <span
              style={{
                width: 6,
                height: 6,
                borderRadius: '50%',
                background: '#af52de',
              }}
            />
            <span
              style={{
                fontSize: 10,
                fontWeight: 700,
                letterSpacing: 0.8,
                color: '#af52de',
              }}
            >
              {t('回看')}
            </span>
          </div>
        )}
        {isLive && (
          <div
            className="room-card__live-badge"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 4,
              flexShrink: 0,
              padding: '2px 8px',
              borderRadius: 6,
              background: 'rgba(48, 209, 88, 0.12)',
              border: '1px solid rgba(48, 209, 88, 0.25)',
            }}
          >
            <span
              style={{
                width: 6,
                height: 6,
                borderRadius: '50%',
                background: '#30d158',
                animation: 'livePulse 1.4s ease-in-out infinite',
              }}
            />
            <span
              style={{
                fontSize: 10,
                fontWeight: 700,
                letterSpacing: 0.8,
                color: '#30d158',
              }}
            >
              LIVE
            </span>
          </div>
        )}
      </div>

      {/* 预览区域 */}
      <div
        style={{
          width: '100%',
          // 预览容器统一保持 16:9；高度交给 aspect-ratio 根据卡片宽度计算。
          // 不再同时指定固定 height，否则 aspect-ratio 不会真正约束布局。
          height: 'auto',
          aspectRatio: '16 / 9',
          minHeight: 0,
          background: '#0a0a0a',
          borderRadius: 8,
          marginBottom: 8,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          position: 'relative',
          overflow: 'hidden',
        }}
      >
        {room.last_error ? (
          <div style={{ textAlign: 'center', padding: '0 16px' }}>
            <div
              style={{
                color: 'var(--state-error)',
                fontSize: 13,
                fontWeight: 500,
                marginBottom: 4,
              }}
            >
              {isCredentialError(room) ? credentialErrorTitle(room) : t('连接失败')}
            </div>
            <Tooltip title={room.last_error}>
              <div
                style={{
                  color: 'var(--text-tertiary)',
                  fontSize: 11,
                  lineHeight: 1.3,
                  maxWidth: '100%',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                  marginBottom: isCredentialError(room) && credentialSettingsAvailable(room) ? 4 : 0,
                }}
              >
                {t(room.last_error)}
              </div>
            </Tooltip>
            {isCredentialError(room) && credentialSettingsAvailable(room) && (
              <Button size="small" type="primary" onClick={openCredentialSettings} style={{ height: 22, fontSize: 10, padding: '0 6px', marginTop: 2 }}>
                {t('去设置凭据')}
              </Button>
            )}
          </div>
        ) : !room.is_connected ? (
          <div style={{ textAlign: 'center' }}>
            <VideoCameraOutlined style={{ fontSize: 36, color: 'rgba(255,255,255,0.3)' }} />
            <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.45)', marginTop: 6 }}>{t('未连接')}</div>
          </div>
        ) : room.preview_enabled && room.mse_error ? (
          // UI-01（实测修正）：`mse_error` 必须**优先于** `preview_enabled`。
          // 预览失败时 `preview_enabled` 仍是 true（后端还没清标记），旧的判断顺序让它
          // 落进 VideoPreview 分支，错误被里面的「正在拉流/转码…」加载态盖住 ——
          // 实测在浏览器里注入 mse_error 完全看不见。
          <div style={{ textAlign: 'center', maxWidth: 320 }}>
            <WarningOutlined style={{ fontSize: 32, color: 'var(--state-error)' }} />
            <div style={{
              marginTop: 6, fontSize: 12, color: 'var(--state-error)',
              lineHeight: 1.45, wordBreak: 'break-word',
            }}>
              {t(room.mse_error)}
            </div>
            <div style={{ marginTop: 10 }}>
              <Button
                size="small"
                type="primary"
                onClick={(e) => {
                  e.stopPropagation()
                  onTogglePreview(room.room_id, true)
                }}
              >
                {t('重试')}
              </Button>
            </div>
          </div>
        ) : room.preview_enabled ? (
          <>
            {/* VideoPreview 实例始终保持挂载，区域放大时铺满卡片，不销毁/重建 MsePlayer */}
            <div
              // 预览容器通过 aspect-ratio 定高，播放器用绝对填充避免百分比高度链失效。
              style={{ position: 'absolute', inset: 0 }}
            >
              <VideoPreview
                key={`preview-${room.room_id}`}
                roomId={room.room_id}
                active={true}
                send={send}
                controls={false}
                style={
                  isExpanded
                    ? {
                        position: 'absolute',
                        inset: 0,
                        zIndex: 8,
                        width: '100%',
                        height: '100%',
                        background: '#000',
                      }
                    : { width: '100%', height: '100%' }
                }
                muted={localMuted}
              />
            </div>
            {/* 底部控制区：普通态单行；放大态 = 动态进度条 + 播放控制行（原有按键全部保留、不被遮挡） */}
            {isExpanded ? (
              <div
                className={
                  'room-card__expanded-controls'
                  + (expandedControlsVisible ? ' room-card__expanded-controls--shown' : '')
                }
              >
                <div className="room-card__expanded-timeline">
                  <span ref={expStartLabelRef} className="room-card__expanded-time">{formatTime(expTimelineStart)}</span>
                  <div
                    role="slider"
                    tabIndex={0}
                    aria-label={t('预览时间线')}
                    aria-valuemin={Math.round(replayBoundary)}
                    aria-valuemax={Math.round(expTimelineEnd)}
                    aria-valuenow={Math.round(previewPos + reviewStartSec)}
                    className="room-card__expanded-track"
                    onPointerDown={(e) => {
                      e.stopPropagation()
                      // 拖动期间钉住控制条：指针被捕获后可能滑出卡片，不能让条在拖动中消失
                      setExpandedControlsDragging(true)
                      e.currentTarget.setPointerCapture(e.pointerId)
                      const video = window.__msePlayers?.[room.room_id]?.player?.videoElement
                      const pos = video && Number.isFinite(video.currentTime)
                        ? Math.max(0, video.currentTime)
                        : previewPos
                      expandedDragWindowRef.current = expandedWindowFromVideo({
                        liveDvr: isLivePreview,
                        previewPos: pos + reviewStartSec,
                        previewDuration,
                        markIn: room.mark_in,
                        markOut: room.mark_out,
                        video,
                        followLive: supportsLiveDvr && followLive,
                        replaySeconds: replayBufferSeconds,
                      })
                      seekExpandedTimeline(e.clientX, e.currentTarget, expandedDragWindowRef.current)
                    }}
                    onPointerMove={(e) => {
                      if (!e.currentTarget.hasPointerCapture(e.pointerId)) return
                      e.stopPropagation()
                      seekExpandedTimeline(e.clientX, e.currentTarget, expandedDragWindowRef.current)
                    }}
                    onPointerUp={(e) => {
                      e.stopPropagation()
                      seekExpandedTimeline(e.clientX, e.currentTarget, expandedDragWindowRef.current)
                      expandedDragWindowRef.current = null
                      setExpandedControlsDragging(false)
                      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
                        e.currentTarget.releasePointerCapture(e.pointerId)
                      }
                    }}
                    onPointerCancel={(e) => {
                      expandedDragWindowRef.current = null
                      setExpandedControlsDragging(false)
                      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
                        e.currentTarget.releasePointerCapture(e.pointerId)
                      }
                    }}
                    onKeyDown={(e) => {
                      if (!onSeekTo) return
                      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                        e.preventDefault()
                        e.stopPropagation()
                        onSeekTo(room.room_id, clampSeekToRange(
                          previewPos + (e.key === 'ArrowLeft' ? -10 : 10),
                          expTimelineStart,
                          expTimelineEnd,
                        ))
                      }
                    }}
                  >
                    {hasLiveDvrRange && (
                      <span
                        className="room-card__expanded-replay-boundary"
                        title={t('可立即回放起点 {time}：这里是 MSE 缓冲最早的位置，右侧可直接回放', { time: formatTime(replayBoundary) })}
                      />
                    )}
                    {/* 主时间线位置指示器（P3: 预览时间线与主时间线同步滚动） */}
                    {isCommonMode && mainWindowStart != null && (() => {
                      const mwPct = Math.max(0, Math.min(100, ((mainWindowStart - expTimelineStart) / expTimelineSpan) * 100))
                      return (
                        <span
                          className="room-card__expanded-main-pos"
                          style={{ left: `${mwPct}%` }}
                          title={t('主时间线位置 {time}', { time: formatTime(mainWindowStart) })}
                        />
                      )
                    })()}
                    {/* AI 检测到的回合色带（P1: 预览时间线显示检测回合） */}
                    {detectedRounds.map((round, idx) => {
                      const rLeft = Math.max(0, Math.min(100, ((round.start - expTimelineStart) / expTimelineSpan) * 100))
                      const rWidth = Math.max(0, Math.min(100 - rLeft, ((round.end - round.start) / expTimelineSpan) * 100))
                      if (rWidth <= 0) return null
                      const isAudioPending = round.confirm_status === 'audio_pending'
                      const isConfirmed = round.confirm_status === 'vision_confirmed' || round.confirm_status === 'ocr_confirmed'
                      const roundClass = isAudioPending ? 'room-card__expanded-round--audio'
                        : isConfirmed ? 'room-card__expanded-round--confirmed'
                        : 'room-card__expanded-round--pending'
                      return (
                        <span
                          key={idx}
                          className={`room-card__expanded-round ${roundClass}`}
                          style={{ left: `${rLeft}%`, width: `${rWidth}%` }}
                          title={`${formatTime(round.start)}–${formatTime(round.end)}`}
                        />
                      )
                    })}
                    <span
                      ref={expFillRef}
                      className="room-card__expanded-track-fill"
                      style={{
                        left: `${progressFillLeftPct}%`,
                        width: `${progressFillWidthPct}%`,
                      }}
                    />
                    <span
                      ref={expThumbRef}
                      className="room-card__expanded-track-thumb"
                      style={{ left: `${expProgressPct}%` }}
                    />
                  </div>
                  <span ref={expEndLabelRef} className="room-card__expanded-time room-card__expanded-time--end">
                    {formatTime(expTimelineEnd)}
                  </span>
                </div>
                <div className="room-card__expanded-actions">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                    <Tooltip title={isPreviewPlaying ? t('暂停') : t('播放')}>
                      <Button type="text" size="small" icon={isPreviewPlaying ? <PauseCircleOutlined /> : <PlayCircleOutlined />} style={overlayBtnStyle} onClick={(e) => { e.stopPropagation(); onPlayPause?.() }} />
                    </Tooltip>
                    <Tooltip title={t('后退 10 秒（与总体时间线一致）')}>
                      <Button
                      aria-label={t('后退 10 秒（与总体时间线一致）')} type="text" size="small" icon={<StepBackwardOutlined />} style={overlayBtnStyle} onClick={(e) => { e.stopPropagation(); onSeekBack?.() }}>10s</Button>
                    </Tooltip>
                    <Tooltip title={t('前进 10 秒（与总体时间线一致）')}>
                      <Button
                      aria-label={t('前进 10 秒（与总体时间线一致）')} type="text" size="small" icon={<StepForwardOutlined />} style={overlayBtnStyle} onClick={(e) => { e.stopPropagation(); onSeekFwd?.() }}>10s</Button>
                    </Tooltip>
                    {qualitySelect}
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                    {muteBtn}
                    {/* 缩小回网格 → 缩小为窗口播放 → 全屏：三个“画面在哪看”的出口紧挨着，
                        窗口播放用画中画图标 + 文字标签 + 品牌青描边，一眼与其它两个箭头图标区分。 */}
                    <Tooltip title={t('缩小（回到网格，不改变播放）')}>
                      <Button
                      aria-label={t('缩小（回到网格，不改变播放）')} type="text" size="small" icon={<ShrinkOutlined />} style={overlayBtnStyle} onClick={(e) => { e.stopPropagation(); onCollapse?.(room.room_id) }} />
                    </Tooltip>
                    {pipBtn}
                    <Tooltip title={isBrowserFullscreen ? t('退出全屏') : t('全屏放大')}>
                      <Button
                        type="text"
                        size="small"
                        icon={isBrowserFullscreen ? <FullscreenExitOutlined /> : <FullscreenOutlined />}
                        style={overlayBtnStyle}
                        onClick={(e) => { e.stopPropagation(); onBrowserFullscreen?.(room.room_id) }}
                      />
                    </Tooltip>
                    {stopPreviewBtn}
                  </div>
                </div>
              </div>
            ) : (
              <div
                style={{
                  position: 'absolute',
                  bottom: 0,
                  left: 0,
                  right: 0,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '6px 8px',
                  background: 'linear-gradient(transparent, rgba(0,0,0,0.7))',
                  zIndex: 3,
                }}
              >
                {qualitySelect}
                <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                  {muteBtn}
                  <Tooltip title={t('放大')}>
                    <Button
                      aria-label={t('放大')}
                      type="text"
                      size="small"
                      icon={<FullscreenOutlined />}
                      style={overlayBtnStyle}
                      onClick={(e) => {
                        e.stopPropagation()
                        onFullscreen(room.room_id)
                      }}
                    />
                  </Tooltip>
                  {stopPreviewBtn}
                </div>
              </div>
            )}
          </>
        ) : (
          <div style={{ textAlign: 'center' }}>
            <PlayCircleOutlined style={{ fontSize: 36, color: 'var(--brand-500)' }} />
            <div style={{ marginTop: 6 }}>
              <Button
                size="small"
                onClick={(e) => {
                  e.stopPropagation()
                  onTogglePreview(room.room_id, true)
                }}
              >
                {t('启用预览')}
              </Button>
            </div>
          </div>
        )}

        {/* 录制中指示条 */}
        {room.is_recording && (
          <div
            className="room-card-recording-bar"
            style={{
              position: 'absolute',
              bottom: 0,
              left: 0,
              right: 0,
              height: 2,
              width: '100%',
              background: 'var(--state-error, #ff453a)',
              zIndex: 4,
            }}
          />
        )}
      </div>

      {/* Meta 行：已录墙钟时长（与时间线预览轴不同，可能差几秒） */}
      {room.is_recording && (
        <Tooltip title={t('「已录」为录制墙钟时长；时间线显示的是预览播放位置，二者可能相差数秒')}>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              marginBottom: 6,
              fontSize: 12,
              color: 'var(--text-secondary)',
              minWidth: 0,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              cursor: 'help',
            }}
          >
            <span style={{ color: 'var(--state-success)', fontWeight: 500, flexShrink: 0 }}>
              {t('录制中')}
            </span>
            {room.record_started_at && (
              <>
                <span style={{ color: 'var(--text-tertiary)', flexShrink: 0 }}>·</span>
                <span ref={recordedLabelRef} style={{ fontFamily: 'monospace', flexShrink: 0 }}>
                  {t('已录 {time}', { time: formatTime(recordingElapsedSeconds) })}
                </span>
              </>
            )}
            {room.record_size_mb > 0 && (
              <>
                <span style={{ color: 'var(--text-tertiary)', flexShrink: 0 }}>·</span>
                <span style={{ fontFamily: 'monospace', flexShrink: 0 }}>
                  {room.record_size_mb >= 1024
                    ? `${(room.record_size_mb / 1024).toFixed(1)} GB`
                    : `${room.record_size_mb.toFixed(0)} MB`}
                </span>
              </>
            )}
          </div>
        </Tooltip>
      )}

      {/* 标题行：仅 stream_title */}
      <div style={{ marginBottom: 10 }}>
        <Tooltip title={room.stream_title || t('暂无标题')}>
          <div
            style={{
              fontSize: 12,
              color: 'var(--text-tertiary)',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {room.stream_title || t('暂无标题')}
          </div>
        </Tooltip>
      </div>

      {/* 操作按钮组：精密扁平现代质感 */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 2 }}>
        {/* 主操作按钮（连接 / 开始录制 / 停止录制） */}
        {!room.is_connected ? (
          <Button
            type="primary"
            size="small"
            icon={<LinkOutlined />}
            onClick={(e) => {
              e.stopPropagation()
              onConnect(room.room_id)
            }}
            disabled={room.is_connecting}
            loading={room.is_connecting}
            style={{
              flex: 1,
              height: 28,
              fontSize: 12,
              fontWeight: 600,
              borderRadius: 'var(--radius-xs)',
              background: 'var(--brand-500)',
              borderColor: 'var(--brand-500)',
            }}
          >
            {t('连接')}
          </Button>
        ) : room.is_recording ? (
          <Button
            size="small"
            icon={<StopOutlined />}
            danger
            onClick={(e) => {
              e.stopPropagation()
              // 二次确认由父级 requestStopRecord 统一承担（含持续分析收尾提示），
              // 以前提这里自己弹一份简化确认，导致同一动作按入口文案不一致
              onStopRecord(room.room_id)
            }}
            style={{
              flex: 1,
              height: 28,
              fontSize: 12,
              fontWeight: 600,
              borderRadius: 'var(--radius-xs)',
              background: 'rgba(255,69,58,0.12)',
              borderColor: 'rgba(255,69,58,0.3)',
              color: 'var(--state-error)',
            }}
          >
            {t('停止录制')}
          </Button>
        ) : (
          <Button
            type="primary"
            size="small"
            icon={<PlayCircleOutlined />}
            loading={!!room.is_recording_starting}
            disabled={!!room.is_recording_starting}
            onClick={(e) => {
              e.stopPropagation()
              onStartRecord(room.room_id)
            }}
            style={{
              flex: 1,
              height: 28,
              fontSize: 12,
              fontWeight: 600,
              borderRadius: 'var(--radius-xs)',
              background: 'var(--brand-500)',
              borderColor: 'var(--brand-500)',
            }}
          >
            {room.is_recording_queued
              ? `${t('排队中')}${room.recording_queue_position ? ` #${room.recording_queue_position}` : ''}`
              : room.is_recording_starting
                ? t('启动中')
                : t('开始录制')}
          </Button>
        )}

        {/* 断开按钮（已连接时显示） */}
        {room.is_connected && (
          <Button
            size="small"
            icon={<DisconnectOutlined />}
            loading={disconnecting}
            onClick={(e) => {
              e.stopPropagation()
              if (disconnecting) return
              setDisconnecting(true)
              try {
                onDisconnect(room.room_id)
              } finally {
                disconnectTimerRef.current = setTimeout(() => {
                  disconnectTimerRef.current = null
                  setDisconnecting(false)
                }, 1500)
              }
            }}
            style={{
              flex: 1,
              height: 28,
              fontSize: 12,
              borderRadius: 'var(--radius-xs)',
              background: 'var(--surface-2)',
              borderColor: 'var(--border-hairline)',
              color: 'var(--text-secondary)',
            }}
          >
            {t('断开')}
          </Button>
        )}

        {/* 删除按钮 */}
        <Tooltip title={t('删除房间')}>
          <Button
                      aria-label={t('删除房间')}
            type="text"
            size="small"
            icon={<DeleteOutlined />}
            danger
            onClick={(e) => {
              e.stopPropagation()
              confirmDangerous(
                modal,
                t('确认删除'),
                t('确定要删除房间“{streamer}”吗？此操作不可撤销。', { streamer: room.streamer_name || t('未知主播') }),
                () => onRemove(room.room_id),
                t('确认删除'),
              )
            }}
            style={{
              width: 28,
              height: 28,
              borderRadius: 'var(--radius-xs)',
              flexShrink: 0,
            }}
          />
        </Tooltip>
      </div>
    </Card>
  )
}, areRoomPropsEqual)
