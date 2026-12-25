import {
  DEFAULT_TIMELINE_REPLAY_SECONDS,
  effectivePlaybackBufferSeconds,
  MIN_PLAYBACK_BUFFER_SECONDS,
  REPLAY_TRIM_HEADROOM_SECONDS,
} from '@/utils/replaySettings'
import { toUint8ArrayView } from '@/utils/mseBinary'

export type MsePlayerState = 'idle' | 'loading' | 'playing' | 'paused' | 'error'

export interface MsePlayerOptions {
  videoElement: HTMLVideoElement
  /** 用户可见 DVR 回放时长；0 表示关闭历史回放但保留播放安全缓存。 */
  replayBufferSeconds?: number
  /** 文件回看使用文件起点对齐，不应套用直播 live-edge 对齐。 */
  isFile?: boolean
  channel?: 'live' | 'review'
  sessionId?: string
  onStateChange?: (state: MsePlayerState) => void
  onError?: (error: string) => void
  onSourceOpen?: () => void
  /** pending 过高/回落时通知（用于后端背压） */
  onBackpressure?: (state: 'pause' | 'resume', pending: number) => void
  /**
   * 恢复阶梯的最后一层：请求重建后端预览 sink（UI 层发送 enable_preview {restart:true}）。
   * 返回 true = 请求已发出，调用方不要再报错（后端会换 preview_epoch_id，前端据此重建播放器）。
   * 仅直播通道使用：文件回看没有后端 sink，实现方应直接返回 false。
   */
  onRequestSinkRestart?: (reason: string) => boolean
  debug?: boolean
}

export function getMp4MimeFromInitSegment(data: Uint8Array | ArrayBuffer): string {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data)
  const avcC = findAscii(bytes, 'avcC')
  let videoCodec = 'avc1.42E01E'

  if (avcC !== -1 && avcC + 7 < bytes.length) {
    const profile = bytes[avcC + 5]
    const compatibility = bytes[avcC + 6]
    const level = bytes[avcC + 7]
    videoCodec = `avc1.${toHex(profile)}${toHex(compatibility)}${toHex(level)}`
  }

  const codecs = [videoCodec]
  if (findAscii(bytes, 'mp4a') !== -1 || findAscii(bytes, 'esds') !== -1) {
    codecs.push('mp4a.40.2')
  }

  return `video/mp4; codecs="${codecs.join(',')}"`
}

function findAscii(bytes: Uint8Array, text: string): number {
  const needle = Array.from(text, (char) => char.charCodeAt(0))
  for (let i = 0; i <= bytes.length - needle.length; i++) {
    let matched = true
    for (let j = 0; j < needle.length; j++) {
      if (bytes[i + j] !== needle[j]) {
        matched = false
        break
      }
    }
    if (matched) return i
  }
  return -1
}

function toHex(value: number): string {
  return value.toString(16).padStart(2, '0')
}

/**
 * MediaSource Player for Electron MSE preview.
 *
 * 基于 MediaSource Extensions (MSE) 的直播流播放器，用于在 Electron 渲染进程中
 * 实时预览多房间直播切片。接收后端通过 WebSocket 推送的 fMP4 分片（init segment +
 * media segments），喂给 `<video>` 元素实现低延迟播放。
 *
 * 核心流程：
 * 1. 后端 FFmpeg 将 H.264/AAC 直播流转码为 fMP4 格式，通过 WebSocket 推送 init
 *    段（ftyp + moov）和 media 段（moof + mdat）。
 * 2. 前端创建 MediaSource，绑定到 video.src，监听 sourceopen 后创建 SourceBuffer。
 * 3. init 段首先 append，建立解码上下文；media 段持续 append，video 自动播放。
 * 4. 缓冲区按用户设置自动 trim，保留有限的最近媒体，既保留回看能力，又防止内存泄漏。
 * 5. live-edge 对齐：MSE 直播流 duration=Infinity，currentTime 默认 0，
 *    可能落在 buffered 范围外导致 play() pending；首次 updateend 检测到该情况时
 *    自动 seek 至 live edge（buffered.end - 0.2s），确保 readyState 升到 2+。
 *
 * 与后端 MSE Streamer 的对接：
 * - WebSocket 消息类型 `mse_init` → 调用 feedInit()
 * - WebSocket 消息类型 `mse_segment` → 调用 feedMedia()
 * - 后端负责按 GOP 边界切分 fMP4 分片并推送；前端只负责 append 和播放控制。
 */
export class MsePlayer {
  private _video: HTMLVideoElement
  private _mediaSource: MediaSource | null = null
  private _sourceBuffer: SourceBuffer | null = null
  private _state: MsePlayerState = 'idle'
  private _onStateChange?: (state: MsePlayerState) => void
  private _onError?: (error: string) => void
  private _onSourceOpen?: () => void
  private _onBackpressure?: (state: 'pause' | 'resume', pending: number) => void
  private _debug: boolean
  private _pendingSegments: Uint8Array[] = []
  private _initReceived = false
  private _initSegment: Uint8Array | null = null
  // init 段是否已成功 append 到 SourceBuffer。init 段不进入 pending 队列
  // （队列超限会 shift 丢弃队头，可能把 init 丢掉且 _initReceived 已置位、
  // 后端补发的重复 init 被忽略，导致不可恢复的黑屏），由 _flushPending 优先补 append。
  private _initAppended = false
  // 用 AbortController 统一管理 MediaSource/SourceBuffer 事件监听器，便于清理时移除（M14）
  private _abortController: AbortController | null = null
  // play() 延迟重试机制：避免 play() 被 pause() 中断或静默失败
  private _playRetryTimer: ReturnType<typeof setTimeout> | null = null
  // 标记是否已执行 live-edge 对齐（去顶，避免反复 seek）
  private _liveEdgeAligned = false
  // 标记是否正在执行 SourceBuffer trim（remove）：trim 完成触发的 updateend
  // 不再递归进入 trim 分支，仅处理 _pendingSegments，避免链式 updateend 卡死
  private _isTrimming = false
  // QuotaExceededError 发生时若 SourceBuffer 正忙（updating=true）或暂时无法驱逐，
  // 置位此标记，下一次 updateend 先执行紧急驱逐再重试失败分段，绝不吞掉驱逐。
  private _pendingEmergencyEvict = false
  // 最大待处理分段数：超出时丢弃最旧的，避免主线程卡顿时无限堆积
  private readonly _maxPendingSegments = 20
  private readonly _backpressurePauseAt = 10
  private readonly _backpressureResumeAt = 3
  private _backpressurePaused = false
  private _lastBackpressureSentAt = 0
  private readonly _backpressureMinIntervalMs = 500
  // 用户主动暂停时停止向该播放器继续堆积直播分片，避免停在缓冲左缘时无限增长。
  private _userPaused = false
  // 卡顿检测：记录上次 currentTime 变化的时间和位置
  private _stallCheckTimer: ReturnType<typeof setInterval> | null = null
  /**
   * 本轮连续冻结的起点（播放头真实前进即清零）。
   * `_lastStallTime` 每轮恢复后被重置，只能给出"距上次尝试多久"；
   * 现场需要的是累计冻结时长（2026-09-15 的滞后从 -113s 一路涨到 -158s）。
   */
  private _frozenSinceMs = 0
  /** 冻结过程 WARN 的节流时刻，避免 500ms tick 把 debug.log 刷爆 */
  private _lastFrozenWarnAtMs = 0
  private _lastStallTime = 0
  private _lastStallPosition = 0
  // 最近一次观测到的播放头位置（用于 currentTime 真实前进才清零恢复预算）
  private _lastObservedCt = 0
  // 跨空洞跳变最近一次执行时刻（限流，避免每次 updateend/tick 重复 seek）
  private _lastGapSeekAt = 0
  private _lastGapSeekTargetStart = 0
  private _gapSeekAttempts = 0
  // 页面可见性跟踪：后台标签 Chromium 节流定时器期间暂停 stall/watchdog 计时
  private _pageHidden = false
  private _hiddenStartedAt = 0
  private _visibilityHandler: (() => void) | null = null
  // 数据饥饿检测：记录 buffer 末端最后增长时间，超过阈值判定为流中断
  private _lastBufferEnd = 0
  private _lastBufferEndTime = 0
  private _stallRecoveryCount = 0
  private readonly _stallRecoveryLimit = 3
  private readonly _bufferStallTimeoutMs = 8000
  // play() 已耗尽全部重试仍失败：media clock 可能冻结，stall recovery 应强制 seek 而非无限重试。
  // 置位于 _tryPlay 重试耗尽；清除于 play() 成功 / playing / seeked / currentTime 前进。
  private _playExhausted = false
  // 强制 seek 恢复的次数：仅 currentTime 前进时重置（不受 buffer 增长重置），
  // 防止"buffer 持续增长掩盖 media clock 冻结"时无限 seek 死循环。
  private _forcedSeekRecoveryCount = 0
  /**
   * 文件回看源已读到文件末尾（由 LocalFileMseSource 在 EOF 时置位）。
   * 置位后缓冲不再增长是**正常结束**：不得判成"直播流连接中断"，也不得
   * 强制 seek 回缓冲起点重播。
   */
  private _eofReached = false
  private _currentBlobUrl: string | null = null
  // 记录最近一次主动 seek 的时间戳，用于卡顿恢复保护期
  private _lastSeekTime = 0
  // 配额超出连续恢复计数，成功写入后归零
  private _quotaRetryCount = 0
  // 硬重建（重建 MediaSource）恢复预算：解码器/MediaSource 卡死时 seek 与 play() 都救不回来，
  // 只有重建能救。旧实现在 stall/强制 seek 预算耗尽时直接终态报错，用户只能手动重开预览。
  private _hardResetCount = 0
  private readonly _hardResetLimit = 2
  private _lastHardResetAt = 0
  private readonly _hardResetCooldownMs = 5 * 60 * 1000
  // 后端 sink 重建请求（恢复阶梯最后一层）：重建 MediaSource 也救不回来的管线级卡死，
  // 在客户端已经无解，重开后端预览是用户唯一的手动自救手段（CLAUDE.md §7.2.2 遗留项）。
  // 每个播放器实例最多请求一次：后端重建会换 preview_epoch_id → 前端重建播放器 → 计数归零，
  // 因此房间级预算由 UI 层（utils/previewRecovery）兜底，防止无限重启后端 FFmpeg。
  private _sinkRestartRequested = false
  private _onRequestSinkRestart?: (reason: string) => boolean
  // 当前 MSE 实际保留时长。0（关闭 DVR）映射为短安全缓存，而不是完全无缓存。
  // 配额压力下会被自适应缩减（见 _handleQuotaExceeded），故与"用户设置值"分开记。
  private _replayBufferSeconds: number
  // 用户在设置里选的保留时长（经 effectivePlaybackBufferSeconds 归一），
  // 用于让 UI 说清"设置 5 分钟 vs 实际 2 分钟"的差额来源。
  private _configuredReplaySeconds: number
  // 文件回看首个 media 到达时，从文件缓冲起点启动；直播才跳到 live edge。
  private readonly _isFile: boolean
  public readonly channel: 'live' | 'review'
  public sessionId?: string

  constructor(options: MsePlayerOptions) {
    this._video = options.videoElement
    this._onStateChange = options.onStateChange
    this._onError = options.onError
    this._onSourceOpen = options.onSourceOpen
    this._onBackpressure = options.onBackpressure
    this._onRequestSinkRestart = options.onRequestSinkRestart
    this._debug = options.debug ?? false
    this._isFile = options.isFile === true
    this.channel = options.channel ?? (this._isFile ? 'review' : 'live')
    this.sessionId = options.sessionId
    this._configuredReplaySeconds = effectivePlaybackBufferSeconds(
      options.replayBufferSeconds ?? DEFAULT_TIMELINE_REPLAY_SECONDS,
    )
    this._replayBufferSeconds = this._configuredReplaySeconds
    this._syncPageVisibility()
  }

  /** 当前文档是否处于后台隐藏态（测试可直接覆盖 `_pageHidden` 或 mock document.hidden）。 */
  private _isPageHidden(): boolean {
    return this._pageHidden || (typeof document !== 'undefined' && document.hidden === true)
  }

  private _syncPageVisibility(): void {
    if (typeof document === 'undefined' || this._visibilityHandler) return
    this._pageHidden = document.hidden === true
    if (this._pageHidden && this._hiddenStartedAt === 0) this._hiddenStartedAt = Date.now()
    const handler = () => {
      const hidden = document.hidden === true
      const now = Date.now()
      if (hidden) {
        if (this._hiddenStartedAt === 0) this._hiddenStartedAt = now
        this._lastStallTime = 0
      } else {
        // 恢复前台：给一段保护窗并把缓冲时间基准平移到恢复时刻，避免把后台墙钟时长算成断流时长
        const hiddenDuration = this._hiddenStartedAt > 0 ? now - this._hiddenStartedAt : 0
        this._hiddenStartedAt = 0
        if (this._lastBufferEndTime > 0) {
          this._lastBufferEndTime = now
          if (this._lastBufferEndTime - this._lastSeekTime < 0) this._lastSeekTime = 0
        }
        this._lastStallTime = 0
        this._lastStallPosition = this._video?.currentTime ?? 0
        this._lastObservedCt = this._lastStallPosition
        this._lastSeekTime = Math.max(this._lastSeekTime, now)
        this._log(`Visibility restored after ${hiddenDuration}ms hidden: stall timers re-armed`)
      }
      this._pageHidden = hidden
    }
    this._visibilityHandler = handler
    document.addEventListener('visibilitychange', handler)
  }

  private _teardownVisibilityListener(): void {
    if (this._visibilityHandler && typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this._visibilityHandler)
    }
    this._visibilityHandler = null
  }

  get state(): MsePlayerState {
    return this._state
  }

  get videoElement(): HTMLVideoElement {
    return this._video
  }

  /** 动态更新 MSE 缓冲保留时长；已被 remove 的历史分片不会重新出现。 */
  setReplayBufferSeconds(seconds: number): void {
    this._configuredReplaySeconds = effectivePlaybackBufferSeconds(seconds)
    // 改档即复位配额降级：否则一旦缩过容，之后升档也回不到用户设的时长。
    this._replayBufferSeconds = this._configuredReplaySeconds
    this._quotaRetryCount = 0
    this._flushPending()
  }

  /**
   * 回放缓冲现状（供时间线/房间卡如实展示"实际可立即回放多少"）。
   *
   * `degraded=true` 表示 QuotaExceededError 自适应缩容已生效——真实保留量
   * 小于设置值。UI 必须能说出这个原因，而不是让用户对着"设置 5 分钟、实际
   * 只有 2 分钟"自行猜测（2026-09-15 真机排查结论）。
   */
  getReplayBufferStatus(): {
    configuredSeconds: number
    effectiveSeconds: number
    degraded: boolean
  } {
    return {
      configuredSeconds: this._configuredReplaySeconds,
      effectiveSeconds: this._replayBufferSeconds,
      degraded: this._replayBufferSeconds < this._configuredReplaySeconds,
    }
  }

  /** Start receiving init + media segments.
   *
   * 重置所有内部状态（pending segments、init received、live-edge 标志），
   * 创建新的 MediaSource 并绑定到 video 元素，进入 loading 状态等待后端推送 init 段。
   *
   * @param _url - 预留参数，当前版本未使用（流地址由后端 WebSocket 推送决定）
   */
  start(_url: string): void {
    this.stop()
    this._pendingSegments = []
    this._initReceived = false
    this._initSegment = null
    this._initAppended = false
    this._liveEdgeAligned = false
    this._lastStallTime = 0
    this._lastStallPosition = 0
    this._lastBufferEnd = 0
    this._lastBufferEndTime = 0
    this._isTrimming = false
    this._pendingEmergencyEvict = false
    this._stallRecoveryCount = 0
    this._playExhausted = false
    this._forcedSeekRecoveryCount = 0
    this._lastSeekTime = 0
    this._backpressurePaused = false
    this._eofReached = false
    this._setState('loading')
    this._initMediaSource()
    this._startStallDetection()
  }

  /**
   * 喂入 init segment（ftyp + moov boxes）。
   *
   * 建立 SourceBuffer 解码上下文，必须在 media segment 之前调用。
   * 若 SourceBuffer 尚未就绪，init 段缓存在 _initSegment 中（不进入 pending
   * 队列，避免队列超限丢弃队头时把 init 丢掉），由 _flushPending() 在
   * sourceopen 或 updateend 时优先补 append。
   *
   * 重复调用会被忽略（init received 标志位保护）。
   *
   * @param data - init segment 的原始二进制数据（ArrayBuffer）
   */
  feedInit(data: ArrayBuffer | Uint8Array): void {
    const isError = this._state === 'error'
    const newBytes = toUint8ArrayView(data)
    let isDifferent = false
    if (this._initSegment && this._initSegment.byteLength === newBytes.byteLength) {
      for (let i = 0; i < newBytes.byteLength; i++) {
        if (this._initSegment[i] !== newBytes[i]) {
          isDifferent = true
          break
        }
      }
    } else if (this._initSegment) {
      isDifferent = true
    }

    if (this._initReceived && !isError && !isDifferent) {
      this._log('Init already received, ignoring duplicate')
      return
    }

    // 收到新的不同 init 段（推流源切换如录制回看/直播切换）或从错误中恢复
    if (this._initReceived && (isDifferent || isError)) {
      this._log(`New init segment received (different=${isDifferent}, recovering=${isError}), resetting stream pipeline`)
      this._initSegment = newBytes
      // 源切换/错误恢复不计入「卡死恢复预算」（那是给 stall/append 失败用的）
      this._resetStreamPipeline('new init segment', false)
      return
    }

    this._initReceived = true
    this._initSegment = newBytes

    if (!this._sourceBuffer && this._mediaSource?.readyState === 'open') {
      this._createSourceBuffer()
    }

    if (this._sourceBuffer && !this._sourceBuffer.updating && !this._isTrimming && !this._pendingEmergencyEvict) {
      this._appendInitSegment()
    } else {
      // Buffer not ready yet：init 段缓存在 _initSegment，等 _flushPending 补 append
      this._log(`Init segment deferred (${data.byteLength} bytes)`)
    }
  }

  /**
   * 将缓存的 init 段 append 到 SourceBuffer（幂等）。
   *
   * init 段只含 ftyp+moov 元数据，无视频帧。不在此处切到 playing ——
   * 等首个 media 段 append 完成（updateend）且 <video>.readyState >= 2
   * (HAVE_CURRENT_DATA) 时再切，避免出现 state='playing' 但画面黑屏的问题。
   *
   * @returns 本次是否成功发起 append（SourceBuffer 忙或未就绪时返回 false）
   */
  private _appendInitSegment(): boolean {
    if (!this._initSegment || this._initAppended) return false
    if (!this._sourceBuffer || this._sourceBuffer.updating || this._isTrimming || this._pendingEmergencyEvict) return false
    try {
      const seg = this._initSegment
      this._sourceBuffer.appendBuffer(toUint8ArrayView(seg))
      this._initAppended = true
      this._log(`Init segment appended (${seg.byteLength} bytes)`)
      return true
    } catch (e) {
      this._handleError(`Init segment append failed: ${e}`)
      return false
    }
  }

  /**
   * 喂入 media segment（moof + mdat boxes）。
   *
   * 若 init 段未就绪或 SourceBuffer 正在 updating，media 段进入 pending 队列。
   * pending 超过 {@link _maxPendingSegments}（20 条）时丢弃最旧分段，优先保证直播低延迟。
   * SourceBuffer 空闲时 append，触发 updateend → _flushPending() 循环，持续消费队列。
   *
   * @param data - media segment 的原始二进制数据（ArrayBuffer）
   */
  feedMedia(data: ArrayBuffer | Uint8Array): void {
    if (this._state === 'error') return
    // 直播用户暂停时不追赶直播沿；文件回看必须继续接收有限分片，
    // 否则暂停期间文件流走完后再播放会找不到连续的 SourceBuffer 数据。
    if (this._userPaused && !this._isFile) return

    const seg = toUint8ArrayView(data)
    if (!this._initAppended || this._sourceBuffer?.updating || this._isTrimming || this._pendingEmergencyEvict) {
      this._pendingSegments.push(seg)
      if (this._pendingSegments.length > this._maxPendingSegments) {
        // 保留最新的分段，丢弃最旧的（直播流丢弃旧帧优于堆积）
        this._pendingSegments.shift()
        this._log(`Dropping oldest segment (pending > ${this._maxPendingSegments})`)
      }
      this._maybeEmitBackpressure()
      // 若只是源缓冲忙则由 updateend 驱动；若无 buffer 或正在忙，_flushPending 内部自守。
      this._flushPending()
      return
    }

    // 所有 append 统一收口到 _flushPending（单一 updateend 状态机），避免旁路并发 append。
    this._pendingSegments.push(seg)
    this._flushPending()
  }

  private _maybeEmitBackpressure(): void {
    if (!this._onBackpressure) return
    const pending = this._pendingSegments.length
    let next: 'pause' | 'resume' | null = null
    if (!this._backpressurePaused && pending >= this._backpressurePauseAt) {
      next = 'pause'
    } else if (this._backpressurePaused && pending <= this._backpressureResumeAt) {
      next = 'resume'
    }
    if (!next) return
    const now = Date.now()
    // 节流只作用于 pause（削峰发送频率）。resume 是「后端别再丢该房 media」
    // 的恢复信号，被节流丢弃会让后端停留在暂停态继续丢弃分片，直到 20s
    // 自愈才恢复 —— 2026-09-15 事故签名的弱化复现（2026-09-24 修复）。
    if (next === 'pause' && now - this._lastBackpressureSentAt < this._backpressureMinIntervalMs) {
      return
    }
    this._lastBackpressureSentAt = now
    // 状态翻转必须与「确实发出」绑定：翻在前、发在后（或根本发不出去）时，
    // 前端认为已 resume、后端仍在暂停 —— 两侧状态背离且没有自愈路径。
    this._backpressurePaused = next === 'pause'
    try {
      this._onBackpressure(next, pending)
    } catch (e) {
      this._log(`backpressure callback failed: ${e}`)
    }
  }

  private _setUserPaused(paused: boolean): void {
    if (this._userPaused === paused) return
    this._userPaused = paused
    try {
      this._onBackpressure?.(paused ? 'pause' : 'resume', this._pendingSegments.length)
    } catch (e) {
      this._log(`user pause backpressure callback failed: ${e}`)
    }
  }

  /** Play the video. */
  play(): void {
    if (this._video && this._state !== 'error') {
      this._setUserPaused(false)
      this._video.play().catch((err) => {
        console.warn('[MsePlayer] play() failed:', err)
      })
    }
  }

  /** Pause the video. */
  pause(): void {
    this._setUserPaused(true)
    if (this._video) {
      this._video.pause()
    }
    if (this._state === 'playing') {
      this._setState('paused')
    }
  }

  /** Seek to a time in seconds.
   *
   * 直播流 duration=Infinity，clamp 到 buffered 区间，避免 seek 到缓冲外
   * 导致 play() Promise 永久 pending。
   */
  seek(time: number): void {
    if (!this._video) return
    this._lastSeekTime = Date.now()
    this._setUserPaused(false)
    if (this._state === 'paused') {
      this._setState('playing')
    }
    if (this._video.buffered.length > 0) {
      const ranges = this.getBufferedRanges()
      const activeRange = ranges.find(range => time >= range.start && time <= range.end)
      const range = activeRange ?? ranges[0]
      if (!range) return
      const safeStart = Math.min(range.end, range.start + 0.3)
      this._video.currentTime = Math.min(Math.max(time, safeStart), range.end)
      this._tryPlay(0)
    } else if (Number.isFinite(this._video.duration) && this._video.duration > 0) {
      this._video.currentTime = Math.min(time, this._video.duration)
      this._tryPlay(0)
    }
  }

  /** 标记发生过主动 seek，激活 3 秒卡顿保护窗口（防止卡顿自恢复误跳直播沿） */
  markSeeked(): void {
    this._lastSeekTime = Date.now()
  }

  /**
   * 文件回看源读到文件末尾时调用（见 LocalFileMseSource EOF 收尾）。
   *
   * 之后缓冲不再增长属于正常结束：卡顿检测应停在末尾而不是报"直播流中断"
   * 或回跳重播；再次 seek 会重新喂入数据，需由 start()/seek 路径复位。
   */
  markEndOfStream(): void {
    this._eofReached = true
  }

  /** Toggle mute. */
  setMuted(muted: boolean): void {
    if (this._video) {
      this._video.muted = muted
    }
  }

  /**
   * 重置 live-edge 对齐标志，允许下次 updateend 重新对齐 currentTime。
   *
   * 用于全屏切换后恢复小预览播放：player 实例仍存活，但 currentTime 可能已落后
   * 于 buffered 范围；重置后新 segment 到达会触发 live-edge 对齐逻辑。
   */
  resetLiveEdgeAligned(): void {
    this._liveEdgeAligned = false
  }

  /**
   * 恢复播放（从后台切回前台时主动调用）。
   *
   * 操作：
   * 1. 若 currentTime 不在 buffered 范围内，seek 到缓冲区内最近的点（bufEnd - 0.5s）。
   * 2. 重置 live-edge 对齐标志，允许重新对齐。
   * 3. 调用 _tryPlay() 以延迟重试机制恢复播放。
   *
   * @remarks
   * 仅当状态非 idle/error 时生效；paused 状态不自动恢复（尊重用户主动暂停）。
   */
  resumePlayback(_userInitiated = false): void {
    if (this._state === 'error' || this._state === 'idle') return
    this._setUserPaused(false)
    if (this._video && this._video.buffered.length > 0) {
      const bufStart = this._video.buffered.start(0)
      const bufEnd = this._video.buffered.end(this._video.buffered.length - 1)
      if (this._video.currentTime < bufStart || this._video.currentTime > bufEnd) {
        this._video.currentTime = Math.max(bufStart, bufEnd - 0.5)
      }
    }
    this._liveEdgeAligned = false
    this._setState('playing')
    this._tryPlay(0)
  }

  /**
   * 强制跳到直播最新位置。
   *
   * 与 resumePlayback() 不同，这里即使 currentTime 仍在缓冲区内，也会主动
   * seek 到缓冲区末尾附近，用于控制栏“直播”按钮。
   */
  goLive(): void {
    this._setUserPaused(false)
    if (this._state === 'error') {
      this._log('goLive: recovering from error state, re-initializing media source')
      this._setState('loading')
      this._initReceived = false
      this._initAppended = false
      this._liveEdgeAligned = false
      this._initMediaSource()
      return
    }
    if (this._state === 'idle') return
    if (this._video && this._video.buffered.length > 0) {
      const bufStart = this._video.buffered.start(0)
      const bufEnd = this._video.buffered.end(this._video.buffered.length - 1)
      const safeStart = Math.min(bufEnd, bufStart + 0.3)
      const target = Math.max(bufStart, bufEnd - 0.3)
      const safeTarget = Math.max(safeStart, target)
      this._lastSeekTime = Date.now()
      this._video.currentTime = target // this._video.currentTime = target (safeTarget fallback)
      this._video.currentTime = safeTarget
    } else {
      this._log('goLive: buffer empty, waiting for next segment')
    }
    this._liveEdgeAligned = false
    if (this._state === 'paused') {
      this._setState('playing')
    }
    this._tryPlay(0)
  }

  /** 返回当前 SourceBuffer 的所有连续 seek 区间（preview 轴秒）。 */
  getBufferedRanges(): Array<{ start: number; end: number }> {
    if (!this._video || this._video.buffered.length === 0) return []
    const ranges: Array<{ start: number; end: number }> = []
    for (let i = 0; i < this._video.buffered.length; i += 1) {
      const start = this._video.buffered.start(i)
      const end = this._video.buffered.end(i)
      if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
        ranges.push({ start, end })
      }
    }
    return ranges
  }

  /** 返回当前 SourceBuffer 的整体边界（兼容旧调用方）。 */
  getBufferedRange(): { start: number; end: number } | null {
    const ranges = this.getBufferedRanges()
    if (ranges.length === 0) return null
    return { start: ranges[0].start, end: ranges[ranges.length - 1].end }
  }

  /** Get current playback time. */
  get currentTime(): number {
    return this._video?.currentTime ?? 0
  }

  /**
   * 停止播放并清理所有资源。
   *
   * 操作：
   * 1. 取消待执行的 play() 重试定时器。
   * 2. 暂停 video，移除 src，调用 load() 释放解码器。
   * 3. 调用 _cleanup() 结束 MediaSource 流，释放 Object URL。
   * 4. 清空 pending segments、init received 标志，回到 idle 状态。
   */
  stop(): void {
    // 停止卡顿检测
    this._stopStallDetection()
    // 取消所有待执行的 play 重试
    if (this._playRetryTimer) {
      clearTimeout(this._playRetryTimer)
      this._playRetryTimer = null
    }
    this._setState('idle')
    this._userPaused = false
    // 播放器停用（组件卸载/切换到回看）也必须收口：后端暂停标记只在预览「停止」时清，
    // 若此处不发 resume，下次复用该房预览会拿不到任何 media 段。
    this._emitBackpressureResume('player stop')
    this._backpressurePaused = false
    // S5: abort SourceBuffer 防止 pending 的 append 阻塞 _cleanup
    if (this._sourceBuffer) {
      try { this._sourceBuffer.abort() } catch {}
    }
    if (this._video) {
      this._video.pause()
      this._video.removeAttribute('src')
      this._video.load()
    }
    this._cleanup()
    this._teardownVisibilityListener()
    this._isTrimming = false
    this._pendingEmergencyEvict = false
    this._pendingSegments = []
    this._initReceived = false
    this._initSegment = null
    this._initAppended = false
  }

  /**
   * 初始化 MediaSource 并绑定到 video 元素。
   *
   * 步骤：
   * 1. 清理旧 MediaSource/SourceBuffer（_cleanup）。
   * 2. 创建新 MediaSource，通过 URL.createObjectURL 赋值给 video.src。
   * 3. 创建 AbortController，统一管理所有 MediaSource 事件监听器，便于 _cleanup 时批量移除。
   * 4. 监听 sourceopen：MediaSource 就绪后，若有 init segment 则创建 SourceBuffer，
   *    并 flush 缓冲的 pending segments。
   * 5. 监听 sourceended / sourceclose 用于日志诊断。
   */
  private _initMediaSource(): void {
    this._cleanup()
    try {
      this._mediaSource = new MediaSource()
      this._currentBlobUrl = URL.createObjectURL(this._mediaSource)
      this._video.src = this._currentBlobUrl
      // 用 AbortController 统一管理事件监听器，_cleanup 时 abort 即可全部移除（M14）
      this._abortController = new AbortController()
      const { signal } = this._abortController

      this._mediaSource.addEventListener('sourceopen', () => {
        if (!this._mediaSource || this._mediaSource.readyState !== 'open') return

        // 通知外部（VideoPreview）MediaSource 已打开，此时 video.src 已绑定到新 MediaSource，
        // 可以安全地创建 Web Audio 路由（createMediaElementSource）
        this._onSourceOpen?.()

        try {
          if (this._initSegment) {
            this._createSourceBuffer()
          }

          // SourceBuffer 就绪后立即 flush 缓冲的 init/media 段，消除 sourceopen
          // 异步导致的竞态（init 在 sourceopen 前到达会被 unshift 进 pending）
          this._flushPending()

          this._log(`MediaSource opened${this._sourceBuffer ? ', SourceBuffer created' : ''}`)

        } catch (e) {
          this._handleError(`MediaSource init failed: ${e}`)
        }
      }, { signal })

      this._mediaSource.addEventListener('sourceended', () => {
        this._log('MediaSource ended')
      }, { signal })

      this._mediaSource.addEventListener('sourceclose', () => {
        // MediaSource 关闭时 SourceBuffer 被销毁，绝不会再有 updateend 到达：必须复位状态机标志
        this._isTrimming = false
        this._pendingEmergencyEvict = false
        this._log('MediaSource closed')
      }, { signal })

    } catch (e) {
      this._handleError(`MediaSource creation failed: ${e}`)
    }
  }

  /**
   * 刷新 pending 队列中的 segments 到 SourceBuffer。
   *
   * 行为：
   * - 每次只 append 一个 segment，避免 SourceBuffer.updating 溢出。
   * - append 后若 buffer 仍在 updating，立即退出，等待下一次 updateend 触发继续。
   *
   * 缓冲区管理（trim 策略）：
   * - 当 buffered 总时长超过“用户设置时长 + headroom”时，移除旧数据，
   *   保留用户设置的最近媒体供回看；关闭 DVR 时仅保留短安全缓存。
   * - 使用 _isTrimming 标志防止 remove() 触发的 updateend 递归进入 trim 分支，
   *   避免链式回调导致 SourceBuffer 卡在 updating=true。
   *
   * @remarks
   * 此方法在多个时机被调用：
   * - sourceopen 事件（MediaSource 就绪）
   * - SourceBuffer updateend 事件（每次 append 完成）
   * - feedInit / feedMedia（数据到达时尝试直接 append）
   */
  private _flushPending(): void {
    // 跨空洞断裂检测放在 updating 守卫之前：即便 SourceBuffer 卡在 updating，
    // 只要播放头钉死在非末尾 range 末端且后方新段持续增长，也应主动跨空洞 seek 或重建。
    this._checkDiscontinuousBufferedRanges()

    if (!this._sourceBuffer || this._sourceBuffer.updating) return

    // 上一次 remove() 触发的 updateend 回来：先清除 _isTrimming 标记
    const wasTrimming = this._isTrimming
    if (wasTrimming) {
      this._isTrimming = false
    }

    // 紧急驱逐优先于一切 append：QuotaExceededError 在 updating=true 期间发生时置位
    // _pendingEmergencyEvict，updateend 必须先腾出空间再重试失败分段。
    if (this._pendingEmergencyEvict) {
      this._pendingEmergencyEvict = false
      if (!this._emergencyEvict()) {
        this._handleEvictionFallback()
      }
      return
    }

    // init 段优先：init 未 append 前不消费 media 队列。
    if (!this._initAppended) {
      this._appendInitSegment()
      return
    }

    // 每次只 append 一个 segment，append 后若 updating 立即退出，等待下一次 updateend。
    if (this._pendingSegments.length > 0) {
      const seg = this._pendingSegments.shift()!
      try {
        this._sourceBuffer.appendBuffer(toUint8ArrayView(seg))
        this._log(`Flushed pending segment (${seg.byteLength} bytes)`)
        this._quotaRetryCount = 0
        this._markPlaying()
        this._maybeEmitBackpressure()
        return
      } catch (e) {
        this._handleAppendError(e, seg, 'Pending segment append')
        return
      }
    }

    // Trim SourceBuffer to prevent memory leak.
    // 绝不删除播放头当前位置及前方的未来帧：removeEnd 严格 ≤ curTime - safetyMargin。
    if (!this._sourceBuffer.updating && this._video && !this._isPageHidden()) {
      const buffered = this._video.buffered
      if (buffered.length > 0) {
        const bufStart = buffered.start(0)
        const bufEnd = buffered.end(buffered.length - 1)
        const bufDuration = bufEnd - bufStart
        const targetReplaySeconds = Math.max(MIN_PLAYBACK_BUFFER_SECONDS, this._replayBufferSeconds)
        const trimThreshold = targetReplaySeconds + REPLAY_TRIM_HEADROOM_SECONDS
        const curTime = this._video.currentTime
        if (bufDuration > trimThreshold) {
          let removeEnd = bufEnd - targetReplaySeconds
          const safetyMargin = REPLAY_TRIM_HEADROOM_SECONDS
          removeEnd = Math.min(removeEnd, curTime - safetyMargin)
          if (removeEnd > bufStart + 5) {
            try {
              this._isTrimming = true
              this._sourceBuffer.remove(bufStart, removeEnd)
            } catch {
              this._isTrimming = false
            }
          }
        }
      }
    }
  }

  /**
   * RISK-005：检测 buffered 区间断裂（播放头落在非末尾 range 且 bufEnd - ct > 30s）。
   * 命中时主动 seek 到最新 range 起点（+0.05s 安全边距）；若 seek 无效则触发管线重建。
   * 返回 true 表示已采取跨空洞恢复动作。
   */
  private _checkDiscontinuousBufferedRanges(): boolean {
    if (!this._video || this._eofReached) return false
    // 文件回看 / review 通道不跨空洞追直播沿（文件内可能存在多段不连续片段或用户正在回看）；
    // 仅直播通道执行跨空洞跳最新 range 恢复。
    if (this._isFile || this.channel === 'review') return false
    if (this._userPaused) return false
    if (this._isPageHidden()) return false
    const buffered = this._video.buffered
    if (!buffered || buffered.length < 2) return false

    const now = Date.now()
    if (now - this._lastSeekTime < 1000 && this._lastGapSeekAt < now) {
      // 普通 seek 保护期内仍允许首轮断裂恢复（初始 _lastSeekTime=0）
      if (this._lastGapSeekAt !== 0) return false
    }

    const ranges = this.getBufferedRanges()
    if (ranges.length < 2) return false
    const curTime = this._video.currentTime
    const bufEnd = ranges[ranges.length - 1].end
    const latestRange = ranges[ranges.length - 1]

    const currentRangeIdx = ranges.findIndex((range) => curTime >= range.start - 0.05 && curTime <= range.end + 0.01)
    const inNonFinalRange = currentRangeIdx >= 0 && currentRangeIdx < ranges.length - 1
    const outsideAllRanges = currentRangeIdx === -1 && curTime < latestRange.start
    if ((!inNonFinalRange && !outsideAllRanges) || bufEnd - curTime <= 30) return false

    // 节流：1s 内最多一次跨空洞 seek
    if (now - this._lastGapSeekAt < 1000) return false
    this._lastGapSeekAt = now

    // 若已连续多次跳到同一区间但播放头仍被拉回旧 range（原地自跳），直接触发管线重建
    if (this._lastGapSeekTargetStart > 0 && Math.abs(this._lastGapSeekTargetStart - latestRange.start) < 1) {
      this._gapSeekAttempts += 1
    } else {
      this._gapSeekAttempts = 1
      this._lastGapSeekTargetStart = latestRange.start
    }
    if (this._gapSeekAttempts > 3) {
      this._gapSeekAttempts = 0
      this._lastGapSeekTargetStart = 0
      this._log('Discontinuous buffered range seek not sticking, rebuilding pipeline')
      return this._tryHardResetRecovery('discontinuous range seek ineffective')
    }

    const target = latestRange.start + 0.05
    this._log(`Discontinuous buffered ranges detected (ranges=${ranges.length}, ct=${curTime.toFixed(2)}, bufEnd=${bufEnd.toFixed(2)}): seeking to ${target.toFixed(2)}`)
    try {
      this._lastSeekTime = now
      this._video.currentTime = target
      this._lastObservedCt = target
      this._liveEdgeAligned = false
      this._lastStallTime = 0
      this._playExhausted = false
      if (!this._userPaused) this._tryPlay(0)
      return true
    } catch (e) {
      this._log(`Gap jump seek failed: ${e}, falling back to pipeline rebuild`)
      return this._tryHardResetRecovery('discontinuous buffered range seek failed')
    }
  }

  /**
   * 紧急驱逐无法进行时（例如播放头紧贴缓冲左缘、前方没有可删历史帧）的回退处理：
   * 绝不删除播放头前方的未来帧，改为安全跳到最新直播沿或触发硬重建。
   */
  private _handleEvictionFallback(): void {
    if (!this._sourceBuffer) {
      this._pendingEmergencyEvict = false
      return
    }
    const ranges = this.getBufferedRanges()
    if (ranges.length === 0 || this._isFile || this.channel === 'review') {
      this._pendingEmergencyEvict = false
      if (this._tryHardResetRecovery('emergency eviction unavailable')) return
      return
    }
    // 直播通道且非用户主动回看：跳到最新 range 的 live 沿，后续 trim 可自然清理旧段
    const latest = ranges[ranges.length - 1]
    const ct = this._video.currentTime
    if (ct < latest.end - 1) {
      const target = Math.max(latest.start, latest.end - 0.3)
      this._pendingEmergencyEvict = false
      this._lastSeekTime = Date.now()
      this._lastGapSeekAt = Date.now()
      this._video.currentTime = target
      this._log(`Emergency eviction skipped ahead of playhead: jumped to live edge ${target.toFixed(2)}`)
      this._tryPlay(0)
      return
    }
    // 无法安全驱逐且无法安全跳转：放弃本次驱逐重试，避免死循环
    this._pendingEmergencyEvict = false
  }

  /**
   * 创建 SourceBuffer 并注册事件监听器。
   *
   * 编解码器选择逻辑：
   * 1. 从 init segment 中解析 avcC box，提取 H.264 profile/level，构造精确 codecs 字符串。
   * 2. 若检测到 mp4a/esds 则附加 AAC 音频轨道（mp4a.40.2）。
   * 3. 用 MediaSource.isTypeSupported() 验证浏览器支持；不支持则尝试去掉音频轨的 fallback。
   *
   * 注册的事件：
   * - updateend：append 完成后 flush pending，诊断日志，触发 live-edge 对齐或 _markPlaying。
   * - error：转发到 _handleError。
   * - video loadeddata / canplay / playing / seeked：作为 readyState 升级的备用触发器，
   *   确保 _markPlaying 在解码就绪时被调用。
   */
  private _createSourceBuffer(): void {
    if (!this._mediaSource || this._mediaSource.readyState !== 'open' || this._sourceBuffer) return

    const mime = this._initSegment
      ? getMp4MimeFromInitSegment(this._initSegment)
      : 'video/mp4; codecs="avc1.42E01E,mp4a.40.2"'
    const fallback = mime.includes(',mp4a')
      ? mime.replace(',mp4a.40.2', '')
      : 'video/mp4; codecs="avc1.42E01E"'

    const selectedMime = MediaSource.isTypeSupported(mime)
      ? mime
      : MediaSource.isTypeSupported(fallback)
        ? fallback
        : null

    if (!selectedMime) {
      this._handleError(`Browser does not support H.264 MSE playback (${mime})`)
      return
    }

    if (selectedMime === fallback && mime.includes(',mp4a')) {
      console.warn('[MsePlayer] Audio codec not supported by browser, falling back to video-only — no audio will be available')
    }

    this._sourceBuffer = this._mediaSource.addSourceBuffer(selectedMime)
    const signal = this._abortController?.signal
    this._sourceBuffer.addEventListener('updateend', () => {
      this._flushPending()
      // 诊断：记录每次 updateend 时的 readyState、buffered 范围、currentTime
      // （惰性求值：debug 关闭时不构造字符串，高频 append 下避免主线程浪费）
      const buf = this._video?.buffered
      const bufLen = buf?.length ?? 0
      const bufStart = bufLen > 0 ? buf!.start(0) : -1
      const bufEnd = bufLen > 0 ? buf!.end(bufLen - 1) : -1
      const curTime = this._video?.currentTime ?? 0
      this._log(() => {
        const rs = this._video?.readyState ?? 0
        const vw = this._video?.videoWidth ?? 0
        const vh = this._video?.videoHeight ?? 0
        const dur = this._video?.duration ?? 0
        return `updateend readyState=${rs} videoSize=${vw}x${vh} duration=${dur} buffered=${bufLen}[${bufStart.toFixed(2)}-${bufEnd.toFixed(2)}] currentTime=${curTime.toFixed(2)}`
      })

      if (this._video && this._video.readyState >= 2) {
        // readyState 已升到 2+：正常播放
        this._markPlaying()
      } else if (this._video && this._video.readyState < 2 && bufLen > 0 && !this._liveEdgeAligned) {
        // 首段 tfdt 可能不从 0 开始，currentTime 落在 buffered 之外时必须先对齐。
        // 直播从 live edge 启动；文件回看从请求对应的 buffered 起点启动，
        // 绝不能把用户点选的历史位置改成文件末端。
        this._liveEdgeAligned = true
        const target = this._isFile
          ? Math.min(bufEnd, bufStart + 0.3)
          : Math.max(bufStart, bufEnd - 0.2)
        if (curTime < bufStart || curTime > bufEnd) {
          this._log(`${this._isFile ? 'File-start' : 'Live-edge'} align: currentTime ${curTime.toFixed(2)} -> ${target.toFixed(2)} (buffered ${bufStart.toFixed(2)}-${bufEnd.toFixed(2)})`)
          try {
            this._lastSeekTime = Date.now()
            this._video.currentTime = target
          } catch (e) {
            this._log(`${this._isFile ? 'File-start' : 'Live-edge'} align failed: ${e}`)
          }
        } else {
          this._log(`currentTime ${curTime.toFixed(2)} already in buffered range, no seek needed`)
        }
        // 即使无需 seek，也触发 _markPlaying 让 _tryPlay 启动
        this._markPlaying()
      } else if (this._video && this._video.readyState < 2 && this._liveEdgeAligned) {
        // 已对齐过但仍 readyState < 2：继续重试 play()
        this._markPlaying()
      }
    }, signal ? { signal } : undefined)
    this._sourceBuffer.addEventListener('error', () => {
      this._handleError('SourceBuffer error')
    }, signal ? { signal } : undefined)
    this._log(`SourceBuffer created with ${selectedMime}`)

    // 监听 video 元素的 canplay 事件作为 readyState 升级的备用触发：
    // 某些情况下 updateend 触发时 readyState 还没更新，canplay/canplaythrough
    // 会在解码就绪后触发，此时再尝试 _markPlaying。
    if (this._video) {
      const videoSignal = signal
      this._video.addEventListener('loadeddata', () => {
        this._log(`video loadeddata readyState=${this._video?.readyState}`)
        if (this._video && this._video.readyState >= 2) {
          this._markPlaying()
        }
      }, videoSignal ? { signal: videoSignal } : undefined)
      this._video.addEventListener('canplay', () => {
        this._log(`video canplay readyState=${this._video?.readyState}`)
        if (this._video && this._video.readyState >= 2) {
          this._markPlaying()
        }
      }, videoSignal ? { signal: videoSignal } : undefined)
      // 'playing' 事件：video 元素真正开始播放。此时清除 play() 重试定时器，
      // 并确保状态为 playing。这是最可靠的播放就绪信号。
      this._video.addEventListener('playing', () => {
        this._log(`video playing event, readyState=${this._video?.readyState}`)
        if (this._playRetryTimer) {
          clearTimeout(this._playRetryTimer)
          this._playRetryTimer = null
        }
        this._playExhausted = false
        if (this._state !== 'error' && this._state !== 'paused') {
          this._markPlaying()
        }
      }, videoSignal ? { signal: videoSignal } : undefined)
      // 'seeked' 事件：live-edge 对齐的 seek 完成后触发播放。
      // seek 完成后 currentTime 已在缓冲区内，play() 应能快速 resolve。
      this._video.addEventListener('seeked', () => {
        this._log(`video seeked event, currentTime=${this._video?.currentTime?.toFixed(2)}`)
        this._playExhausted = false
        if (this._state !== 'error' && this._state !== 'paused') {
          this._markPlaying()
        }
      }, videoSignal ? { signal: videoSignal } : undefined)
      // 原生 controls 触发的暂停/播放也要同步上游背压状态，
      // 否则用户停在缓冲左缘时仍会持续积累直播分片。
      this._video.addEventListener('pause', () => {
        // seeking 期间或刚执行过主动 seek（3 秒内）触发的 pause 属于浏览器内部行为，
        // 绝不是用户主动暂停，禁止触发上游背压丢弃分片与 UI 暂停遮罩！
        if (this._video?.seeking || Date.now() - this._lastSeekTime < 3000) {
          return
        }
        if (this._state === 'playing') {
          this._setUserPaused(true)
          this._setState('paused')
        }
      }, videoSignal ? { signal: videoSignal } : undefined)
      this._video.addEventListener('play', () => {
        this._setUserPaused(false)
      }, videoSignal ? { signal: videoSignal } : undefined)
    }
  }

  /**
   * 清理 MediaSource / SourceBuffer 资源。
   *
   * 操作：
   * 1. 若 MediaSource 仍处于 open，调用 endOfStream() 正常结束流。
   * 2. 释放 Object URL（URL.revokeObjectURL）。
   * 3. 将 _sourceBuffer 和 _mediaSource 置 null，等待下次 start() 重新初始化。
   */
  private _cleanup(): void {
    this._isTrimming = false
    this._pendingEmergencyEvict = false
    this._abortController?.abort()
    this._abortController = null
    if (this._sourceBuffer) {
      try {
        if (this._mediaSource?.readyState === 'open') {
          this._mediaSource.endOfStream()
        }
      } catch { /* ignore */ }
      this._sourceBuffer = null
    }
    if (this._mediaSource) {
      if (this._currentBlobUrl) {
        URL.revokeObjectURL(this._currentBlobUrl)
      }
      this._currentBlobUrl = null
      this._mediaSource = null
    }
  }

  /**
   * 切换播放器状态并通知外部回调。
   *
   * 状态流转：idle → loading → playing ⇄ paused → error
   * 切到 playing 时自动触发 _tryPlay() 以延迟重试机制启动 video 播放。
   *
   * @param state - 目标状态
   */
  private _setState(state: MsePlayerState): void {
    if (this._state !== state) {
      this._state = state
      this._onStateChange?.(state)
      // Auto-update video state
      if (state === 'playing') {
        // 延迟调用 play()，让浏览器完成当前事件循环中的内部处理
        // （如 SourceBuffer append、MediaSource 状态切换等），避免
        // "play() interrupted by pause()" 或静默失败。
        this._tryPlay(0)
      }
    }
  }

  /** 延迟播放并在失败时重试。
   *
   * Electron/Chromium 中，muted video 的 play() 通常不会被 autoplay policy
   * 阻止，但在 SourceBuffer append 的同一事件循环内调用 play() 可能被
   * "interrupted by a call to pause()" 打断。延迟 50ms 可避开此问题。
   * 若仍失败（如后台标签页优化），最多重试 5 次，间隔 200ms。
   *
   * 针对 MSE 直播流的特殊处理：play() Promise 可能长时间 pending（既不
   * resolve 也不 reject），这是 Chromium 对 duration=Infinity 直播流的
   * 已知行为。添加 500ms 超时：超时后视为失败并重试，确保不会因 pending
   * Promise 卡死整个播放流程。一旦 readyState 升到 2+ 或收到 'playing'
   * 事件，后续重试会因状态检查而自动取消。
   *
   * live-edge 对齐后（_liveEdgeAligned=true），currentTime 已在缓冲区内，
   * play() 应该能快速 resolve。若仍 pending 说明对齐失败或缓冲区数据不足，
   * 重试 5 次（共 2.5s）后放弃，等待用户交互或更多 segment 到达。
   */
  private _tryPlay(retry: number): void {
    if (this._state !== 'playing') return  // 状态已变更，取消播放
    if (this._playRetryTimer) {
      clearTimeout(this._playRetryTimer)
    }
    this._playRetryTimer = setTimeout(() => {
      this._playRetryTimer = null
      if (this._state !== 'playing') return
      // 超时标志：play() Promise 长时间未 resolve 时主动重试
      let settled = false
      const playTimeout = setTimeout(() => {
        if (settled) return
        settled = true
        if (retry < 5 && this._state === 'playing') {
          this._log(`play() timeout, retry ${retry + 1}/5`)
          this._tryPlay(retry + 1)
        } else {
          this._log('play() timeout, max retries reached')
          // media clock 冻结：重试耗尽仍无法播放，交给 stall recovery 强制 seek
          this._playExhausted = true
        }
      }, 300)
      this._video.play().then(() => {
        if (settled) return
        settled = true
        clearTimeout(playTimeout)
        this._playExhausted = false
        this._log('play() succeeded')
      }).catch((err) => {
        if (settled) return
        settled = true
        clearTimeout(playTimeout)
        if (retry < 5 && this._state === 'playing') {
          this._log(`play() failed (retry ${retry + 1}/5): ${err.message}`)
          this._tryPlay(retry + 1)
        } else {
          this._log(`play() failed after ${retry + 1} attempts: ${err.message}`)
          // 不改变 state 为 paused：数据流正常，用户交互后可恢复
          this._playExhausted = true
        }
      })
    }, retry === 0 ? 50 : 200)
  }

  private _isQuotaExceededError(e: unknown): boolean {
    if (e instanceof DOMException) {
      return e.name === 'QuotaExceededError' || e.code === 22
    }
    const str = String(e || '')
    return str.includes('QuotaExceededError') || str.includes('The SourceBuffer is full') || str.includes('cannot free space')
  }

  private _handleAppendError(e: unknown, seg: Uint8Array, context: string): void {
    if (!this._isQuotaExceededError(e)) {
      // 解码/时间戳类失败（源切换后 PTS 跳变等）重建管线就能恢复；
      // 旧实现直接终态报错，用户只能手动重开预览。
      if (this._tryHardResetRecovery(`${context} append error`)) {
        this._pendingSegments.unshift(seg)
        return
      }
      this._handleError(`${context} failed: ${e}`)
      return
    }

    this._quotaRetryCount++
    if (this._quotaRetryCount > 3) {
      this._log(`QuotaExceededError recovery exhausted (${this._quotaRetryCount}/3), aborting`)
      this._handleError(`Media buffer quota exceeded: ${e}`)
      return
    }

    // 将当前未写入的 segment 重新推入待处理队列前端
    this._pendingSegments.unshift(seg)

    // 自适应缩减保留时长：配额紧张时逐步减半，最低保留 MIN_PLAYBACK_BUFFER_SECONDS。
    this._replayBufferSeconds = Math.max(
      MIN_PLAYBACK_BUFFER_SECONDS,
      Math.floor(this._replayBufferSeconds * 0.6),
    )
    this._log(`QuotaExceededError handled: buffer target reduced to ${this._replayBufferSeconds}s, triggering emergency eviction`)

    // 立即执行紧急驱逐腾出空间；若 SourceBuffer 正在 updating 导致无法立即 remove，
    // 标记 _pendingEmergencyEvict，下一次 updateend 必须先驱逐再重试失败段，绝不吞掉驱逐。
    const evictStarted = this._emergencyEvict()
    if (!evictStarted) {
      this._pendingEmergencyEvict = true
      if (this._sourceBuffer && !this._sourceBuffer.updating) {
        this._pendingEmergencyEvict = false
        this._handleEvictionFallback()
      }
    }
  }

  /**
   * 紧急驱逐：当发生 QuotaExceededError 时，只释放当前播放头之前的安全历史缓冲。
   * 严格禁止删除播放头及前方的未来帧（end 必须 ≤ currentTime - safetyMargin）。
   */
  private _emergencyEvict(): boolean {
    if (!this._sourceBuffer || this._sourceBuffer.updating || this._isTrimming || !this._video) {
      return false
    }
    const buffered = this._video.buffered
    if (buffered.length === 0) return false

    // 逐段检查：优先删最老 range 中严格位于 currentTime 之前的部分
    const safetyMargin = 10
    const curTime = this._video.currentTime
    for (let i = 0; i < buffered.length; i += 1) {
      const start = buffered.start(i)
      const end = buffered.end(i)
      const removeStart = start
      const removeEnd = Math.min(end, curTime - safetyMargin)
      if (removeEnd > removeStart + 1) {
        try {
          this._isTrimming = true
          this._log(`Emergency eviction: removing range [${removeStart.toFixed(1)}, ${removeEnd.toFixed(1)}]`)
          this._sourceBuffer.remove(removeStart, removeEnd)
          return true
        } catch (err) {
          this._isTrimming = false
          this._log(`Emergency eviction failed: ${err}`)
          return false
        }
      }
    }
    return false
  }

  /**
   * 硬重建流管线：丢弃待播队列、重建 MediaSource、重新 append 缓存的 init 段。
   *
   * 与 feedInit 的「新 init 段」分支同一套动作（那里用于源切换/从错误恢复）。
   * `recovery=true` 时计入卡死恢复预算（5 分钟冷却窗口内最多 _hardResetLimit 次），
   * 防止卡死循环里无限重建。
   *
   * @returns 是否真的发起了重建（无缓存的 init 段时返回 false）
   */
  private _resetStreamPipeline(reason: string, recovery = false): boolean {
    if (!this._initSegment) {
      this._log(`Hard pipeline reset skipped (${reason}): no init segment cached yet`)
      return false
    }
    if (recovery) {
      this._hardResetCount++
      this._lastHardResetAt = Date.now()
    }
    this._log(
      `Hard pipeline reset (${reason}, recovery=${recovery}, count=${this._hardResetCount}/${this._hardResetLimit})`,
    )
    this._setState('loading')
    this._initReceived = true
    this._initAppended = false
    this._liveEdgeAligned = false
    this._pendingSegments = []
    this._stallRecoveryCount = 0
    this._forcedSeekRecoveryCount = 0
    this._playExhausted = false
    this._quotaRetryCount = 0
    this._initMediaSource()
    return true
  }

  /**
   * 恢复预算耗尽时的最后一层自愈：有界硬重建。
   * @returns true = 已发起重建（调用方不要再报错）；false = 预算用尽，应报错
   */
  private _tryHardResetRecovery(reason: string): boolean {
    const now = Date.now()
    if (this._hardResetCount > 0 && now - this._lastHardResetAt > this._hardResetCooldownMs) {
      // 距上次重建已过冷却窗口：视为新一轮故障，恢复预算
      this._hardResetCount = 0
    }
    if (this._hardResetCount >= this._hardResetLimit) {
      this._log(`Hard reset budget exhausted (${this._hardResetCount}/${this._hardResetLimit})`)
      return false
    }
    return this._resetStreamPipeline(reason, true)
  }

  /**
   * 恢复阶梯的最后一层：有界地请求重建后端预览 sink。
   *
   * 为什么需要：本地重建 MediaSource 也救不回管线级卡死时，用户唯一的手动自救手段是
   * 「重新开启预览」——旧实现前端发不出任何「强制重启后端 sink」的请求，后端只会回
   * 'already streaming, init replayed'（CLAUDE.md §7.2.2 遗留项）。
   *
   * 只负责「有界地问一次」：是否允许（房间级预算/冷却）由 UI 层实现决定，避免这一层
   * 耦合 WebSocket 与设置。
   *
   * @returns true = 已请求后端重建（调用方不要再报错）；false = 无人接单，按原口径报错
   */
  private _trySinkRestart(reason: string): boolean {
    if (this._isFile) return false // 文件回看没有后端 sink，重建无意义
    if (this._sinkRestartRequested) return false
    const request = this._onRequestSinkRestart
    if (!request) return false
    let accepted = false
    try {
      accepted = request(reason) === true
    } catch (e) {
      this._log(`sink restart callback failed: ${e}`)
      accepted = false
    }
    if (!accepted) return false
    this._sinkRestartRequested = true
    this._log(`Sink restart requested (${reason}): 等待后端重建预览流`)
    // 刻意不进入 error 终态：后端重建成功后前端按新 preview_epoch_id 重建播放器并等新 init；
    // 若后端重启失败/无数据，新播放器的加载超时与缓冲停滞防线会如期报错（不承诺自动恢复）。
    this._setState('loading')
    return true
  }

  /**
   * 离开 backpressure 暂停态时**必须**通知后端恢复推送。
   *
   * 否则后端会一直丢弃该房所有 media 段（room_handler._mse_push_paused），前端永远拿不到
   * 数据、任何自动恢复都不可能成功 —— 现场（2026-09-15）表现为「预览恢复失败，请手动
   * 重新开启预览」，且只有重开预览（清暂停标记）才能救回来。
   */
  private _emitBackpressureResume(reason: string): void {
    if (!this._backpressurePaused) return
    this._backpressurePaused = false
    try {
      this._onBackpressure?.('resume', this._pendingSegments.length)
    } catch (e) {
      this._log(`backpressure resume callback failed: ${e}`)
    }
    this._log(`backpressure resume emitted (${reason})`)
  }

  /**
   * 把「冻结恶化过程」写进日志。
   *
   * 生产环境 `_log` 受 `_debug` 开关压制，只有 `_handleError` 那条 console.error
   * 能进 debug.log —— 它记录的是死亡瞬间，拿不到致死过程：2026-09-15 现场那条
   * "预览滞后从 -113s 涨到 -158s/3min" 的曲线就是这么漏掉的，导致根因至今未定论。
   * 每 5s 至多一条，并按缓冲是否仍在增长分型：
   * render-frozen = 数据在到、渲染端时钟不动；data-starved = 管道本身断了。
   */
  private _warnFrozenProgression(): void {
    const now = Date.now()
    if (now - this._lastFrozenWarnAtMs < 5000) return
    this._lastFrozenWarnAtMs = now
    const video = this._video
    const bufEnd = video && video.buffered.length
      ? video.buffered.end(video.buffered.length - 1)
      : 0
    const bufIdleMs = this._lastBufferEndTime > 0 ? now - this._lastBufferEndTime : -1
    const starved = bufIdleMs > this._bufferStallTimeoutMs
    const frozenSec = this._frozenSinceMs > 0 ? (now - this._frozenSinceMs) / 1000 : 0
    console.warn(
      `[MsePlayer] WARN: clock frozen total=${frozenSec.toFixed(1)}s `
      + `mode=${starved ? 'data-starved' : 'render-frozen'} `
      + `bufGap=${(bufEnd - (video ? video.currentTime : 0)).toFixed(1)}s `
      + `bufIdle=${bufIdleMs < 0 ? '-' : (bufIdleMs / 1000).toFixed(1)}s | `
      + this._healthSnapshot(),
    )
  }

  /** 错误时的健康快照：现场 debug:false 时 _log 全被吞掉，错误必须自带上下文。 */
  private _healthSnapshot(): string {
    const video = this._video
    let ranges = ''
    try {
      const buffered = video?.buffered
      if (buffered) {
        const parts: string[] = []
        for (let i = 0; i < buffered.length; i += 1) {
          parts.push(`${buffered.start(i).toFixed(1)}-${buffered.end(i).toFixed(1)}`)
        }
        ranges = parts.join(',')
      }
    } catch {}
    return [
      `state=${this._state}`,
      `ct=${video ? video.currentTime.toFixed(2) : '-'}`,
      `readyState=${video ? video.readyState : '-'}`,
      `pending=${this._pendingSegments.length}`,
      `buffered=[${ranges}]`,
      `stall=${this._stallRecoveryCount}/${this._stallRecoveryLimit}`,
      `forced=${this._forcedSeekRecoveryCount}`,
      `hardReset=${this._hardResetCount}/${this._hardResetLimit}`,
      `quota=${this._quotaRetryCount}`,
      `bpPaused=${this._backpressurePaused}`,
      `initAppended=${this._initAppended}`,
      `userPaused=${this._userPaused}`,
    ].join(' ')
  }

  private _handleError(msg: string): void {
    this._isTrimming = false
    this._pendingEmergencyEvict = false
    // 错误必须无条件可见：_log 受 debug 开关控制（生产 debug:false），
    // 现场只有这条 console.error 能进 debug.log（main.ts 放行 [MsePlayer] 的 WARN/ERROR）。
    try {
      console.error(`[MsePlayer] ERROR: ${msg} | ${this._healthSnapshot()}`)
    } catch {}
    // backpressure 收口：不能让后端停在「暂停推送」（见 _emitBackpressureResume 注释）
    this._emitBackpressureResume('player error')
    this._setState('error')
    this._stopStallDetection()
    this._onError?.(msg)
  }

  /** 数据成功写入 SourceBuffer 后切到 playing（若当前可播放）。

   仅在 idle/loading 且非 error/paused 时切换，避免覆盖错误或用户主动暂停态。
   不直接调 _setState('playing') 以免在 paused 时抢回播放控制。
   在多个 readyState 升级路径（updateend、loadeddata、canplay、playing、seeked）中被调用。
   */
  private _markPlaying(): void {
    if (this._state === 'error' || this._state === 'paused') return
    if (this._state !== 'playing') {
      this._setState('playing')
    }
  }

  private _log(msg: string | (() => string)): void {
    if (this._debug) {
      console.log(`[MsePlayer] ${typeof msg === 'function' ? msg() : msg}`)
    }
  }

  /**
   * 卡顿检测：定期检查 currentTime 是否在前进。
   * 检测间隔 500ms，容忍 1.5 秒停滞（从原来的 1s/3s 缩短）。
   * 恢复策略：
   *   a. currentTime 在缓冲区外 → seek 到 bufEnd-0.3
   *   b. currentTime 在缓冲区内 → 重新 play()
   *   c. 缓冲区为空 → 等待新数据到达（不盲目 seek）
   */
  private _startStallDetection(): void {
    this._stopStallDetection()
    this._syncPageVisibility()
    this._lastObservedCt = this._video?.currentTime ?? 0
    this._stallCheckTimer = setInterval(() => {
      if (this._state !== 'playing') return
      if (this._userPaused || this._video?.paused) return

      // 页面隐藏（后台标签/最小化）：Chromium 节流定时器期间暂停 stall/watchdog 累计，
      // 防止恢复前台瞬间把后台墙钟时间算成断流/卡死时长触发误报与 sink 重建。
      if (this._isPageHidden()) {
        this._pageHidden = true
        if (this._hiddenStartedAt === 0) this._hiddenStartedAt = Date.now()
        this._lastStallTime = 0
        this._lastBufferEndTime = Date.now()
        this._lastStallPosition = this._video?.currentTime ?? 0
        this._lastObservedCt = this._lastStallPosition
        return
      }
      if (this._hiddenStartedAt !== 0) {
        const now = Date.now()
        this._hiddenStartedAt = 0
        this._lastStallTime = 0
        this._lastBufferEndTime = now
        this._lastStallPosition = this._video?.currentTime ?? 0
        this._lastObservedCt = this._lastStallPosition
        this._lastSeekTime = now // 给 3s 前台恢复保护窗
        this._pageHidden = false
        return
      }

      // 用户主动 seek 保护期（3 秒）：给解码器加载与渲染时间，暂停强制跳回直播沿
      if (Date.now() - this._lastSeekTime < 3000) {
        this._lastObservedCt = this._video?.currentTime ?? 0
        return
      }
      const ct = this._video?.currentTime ?? 0

      // RISK-005：先检查跨 range 断裂（播放头钉死在旧 range 末端且后方新 range 持续增长）。
      // 该路径 1s 内即可生效，不等常规 1.5s stall 计时与 3s 保护期。
      if (this._checkDiscontinuousBufferedRanges()) {
        return
      }

      // 数据饥饿检测：记录 buffer 末端增长时间（仅用于区分 data-starved / render-frozen 与断流超时）。
      // 注意：_stallRecoveryCount 绝不在此处清零！只有 currentTime 真实前进才允许清零，
      // 否则「新 range 持续增长 + 播放头冻结」会把恢复预算不断清零形成死锁。
      if (this._video && this._video.buffered.length > 0) {
        const bufEnd = this._video.buffered.end(this._video.buffered.length - 1)
        if (bufEnd > this._lastBufferEnd) {
          this._lastBufferEnd = bufEnd
          this._lastBufferEndTime = Date.now()
        }
      }

      if (Math.abs(ct - this._lastObservedCt) > 0.01) {
        // currentTime 真实前进（位移 > 0.01s）：播放恢复正常，重置恢复计数与冻结标志
        this._lastObservedCt = ct
        this._lastStallPosition = ct
        this._lastStallTime = 0
        if (this._stallRecoveryCount > 0) {
          this._log('Playback position advanced, reset recovery count')
        }
        this._stallRecoveryCount = 0
        this._forcedSeekRecoveryCount = 0
        this._playExhausted = false
        this._frozenSinceMs = 0
        return
      }
      if (this._lastStallTime === 0) {
        this._lastStallTime = Date.now()
        if (this._frozenSinceMs === 0) this._frozenSinceMs = this._lastStallTime
        return
      }
      const stallDuration = Date.now() - this._lastStallTime
      if (stallDuration < 1500) return

      // 超过 1.5 秒卡顿，尝试恢复
      this._warnFrozenProgression()
      this._log(`Stall detected (${(stallDuration / 1000).toFixed(1)}s), attempting recovery`)
      this._lastStallTime = 0

      const video = this._video
      if (!video || video.buffered.length === 0) {
        this._log('Stall recovery: buffer empty, waiting for data')
        return
      }

      // 文件回看已到 EOF：播放头停在缓冲末端是正常结束（不是流中断），
      // 也不能回跳重播——直接停在末尾，等用户 seek 或回到直播。
      if (this._eofReached) {
        const eofBufEnd = this._video?.buffered.length
          ? this._video.buffered.end(this._video.buffered.length - 1)
          : 0
        if (ct >= eofBufEnd - 1.0) {
          this._log('EOF: playback reached end of loaded file, pausing (no error)')
          this.pause()
          return
        }
      }

      // 数据饥饿防线：buffer 超过 8s 未增长，停止自动恢复并报错
      const now = Date.now()
      if (this._lastBufferEndTime > 0 && now - this._lastBufferEndTime > this._bufferStallTimeoutMs) {
        const waitSec = ((now - this._lastBufferEndTime) / 1000).toFixed(1)
        this._log(`Buffer stalled for ${waitSec}s, treating as stream failure`)
        // error 是终态（feedInit/feedMedia 直接忽略），文案如实描述，不承诺自动恢复
        this._handleError('直播流连接中断，预览已停止，请重新开启预览')
        return
      }

      // 连续恢复次数上限：超过 3 次停止自动恢复，避免无限循环占满主线程
      this._stallRecoveryCount++
      if (this._stallRecoveryCount > this._stallRecoveryLimit) {
        this._log(`Stall recovery limit reached (${this._stallRecoveryCount}/${this._stallRecoveryLimit})`)
        // 最后一层自愈：重建 MediaSource。seek/play() 救不了卡死的解码器，重建可以。
        if (this._tryHardResetRecovery('stall recovery exhausted')) return
        // 重建预算耗尽：再问一次「能否重开后端 sink」（有界，见 _trySinkRestart）。
        if (this._trySinkRestart('stall recovery exhausted')) return
        this._handleError('预览恢复失败，请手动重新开启预览')
        return
      }

      const bufferedRanges = this.getBufferedRanges()
      const bufEnd = bufferedRanges[bufferedRanges.length - 1]?.end ?? video.buffered.end(video.buffered.length - 1)
      const bufStart = bufferedRanges[0]?.start ?? video.buffered.start(0)
      const currentRange = bufferedRanges.find(range => ct >= range.start && ct <= range.end)
      const currentRangeIdx = currentRange ? bufferedRanges.indexOf(currentRange) : -1
      const inNonFinalRange = currentRangeIdx >= 0 && currentRangeIdx < bufferedRanges.length - 1

      // 强制 seek 恢复：currentTime 出界，或 media clock 冻结（play() 重试耗尽仍不动）。
      // 回看时保持当前连续 range；文件流出界则回到文件缓冲起点，直播才回 live edge。
      if (!currentRange || inNonFinalRange || ct < bufStart || ct > bufEnd - 0.3 || this._playExhausted) {
        const target = inNonFinalRange && bufferedRanges[bufferedRanges.length - 1].start + 0.05 < bufEnd
          ? bufferedRanges[bufferedRanges.length - 1].start + 0.05
          : Boolean(currentRange && bufEnd - ct > 3.0)
            ? Math.max(currentRange!.start, ct)
            : this._isFile
              ? Math.min(bufEnd, bufStart + 0.3)
              : Math.max(bufStart, bufEnd - 0.3)
        this._log(`Stall recovery: force seek ${ct.toFixed(2)} -> ${target.toFixed(2)} (buffered ${bufStart.toFixed(2)}-${bufEnd.toFixed(2)})`)
        // 强制 seek 独立限流：不受 buffer 增长重置（否则"buffer 持续增长 + media clock 冻结"会无限循环）
        this._forcedSeekRecoveryCount++
        if (this._forcedSeekRecoveryCount > this._stallRecoveryLimit) {
          this._log(`Forced seek recovery limit reached (${this._forcedSeekRecoveryCount}/${this._stallRecoveryLimit})`)
          if (this._tryHardResetRecovery('forced seek recovery exhausted')) return
          if (this._trySinkRestart('forced seek recovery exhausted')) return
          this._handleError('预览恢复失败，请手动重新开启预览')
          return
        }
        try {
          video.currentTime = target
          this._lastObservedCt = target
        } catch {}
        this._liveEdgeAligned = false
        this._playExhausted = false
        this._tryPlay(0)
      } else {
        this._log(`Stall recovery: re-trigger play() at ${ct.toFixed(2)} (buffered ${bufStart.toFixed(2)}-${bufEnd.toFixed(2)})`)
        this._tryPlay(0)
      }
    }, 500)
  }
  private _stopStallDetection(): void {
    if (this._stallCheckTimer) {
      clearInterval(this._stallCheckTimer)
      this._stallCheckTimer = null
    }
  }
}
