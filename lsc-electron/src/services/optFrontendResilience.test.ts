import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MsePlayer } from './mediaSourcePlayer'
import { Fmp4BoxSplitter } from './fmp4Box'
import { tryParseMseBinaryFrame, parseMseBinaryFrame } from '@/utils/mseBinary'
import { roomsShallowEqual, useAppStore } from '@/store/appStore'
import { WebSocketClient } from './websocket'
import { getAligner } from '@/utils/previewAudioAligner'
import type { RoomSession } from '@/types'

// ── 测试工具 ─────────────────────────────────────────────

function makeTimeRanges(ranges: Array<[number, number]>) {
  return {
    length: ranges.length,
    start: (i: number) => ranges[i][0],
    end: (i: number) => ranges[i][1],
  }
}

interface FakeSourceBufferHarness {
  sb: {
    updating: boolean
    appendBuffer: (data: Uint8Array | ArrayBuffer) => void
    remove: (start: number, end: number) => void
    abort: () => void
    addEventListener: (type: string, cb: () => void) => void
    emit: (type: string) => void
  }
  appended: Array<Uint8Array>
  removed: Array<[number, number]>
  failNextAppendWith: (err: unknown) => void
  setAutoComplete: (v: boolean) => void
  finishUpdate: () => void
}

function createSourceBufferHarness(opts: { autoComplete?: boolean } = {}): FakeSourceBufferHarness {
  let autoComplete = opts.autoComplete ?? true
  const listeners = new Map<string, Array<() => void>>()
  const appended: Array<Uint8Array> = []
  const removed: Array<[number, number]> = []
  let queuedError: unknown = null

  const fire = (type: string) => {
    listeners.get(type)?.forEach((fn) => fn())
  }

  const sb = {
    updating: false,
    appendBuffer: vi.fn((data: Uint8Array | ArrayBuffer) => {
      if (sb.updating) throw new Error('InvalidStateError: updating')
      appended.push(data instanceof Uint8Array ? data : new Uint8Array(data))
      sb.updating = true
      if (queuedError) {
        const err = queuedError
        queuedError = null
        // 模拟 Chromium：append 已使 updating=true，随后抛 QuotaExceededError
        throw err
      }
      if (autoComplete) {
        queueMicrotask(() => {
          sb.updating = false
          fire('updateend')
        })
      }
    }) as unknown as (data: Uint8Array | ArrayBuffer) => void,
    remove: vi.fn((start: number, end: number) => {
      if (sb.updating) throw new Error('InvalidStateError: updating')
      removed.push([start, end])
      sb.updating = true
      if (autoComplete) {
        queueMicrotask(() => {
          sb.updating = false
          fire('updateend')
        })
      }
    }) as unknown as (start: number, end: number) => void,
    abort: vi.fn(() => {
      sb.updating = false
    }) as unknown as () => void,
    addEventListener: (type: string, cb: () => void) => {
      if (!listeners.has(type)) listeners.set(type, [])
      listeners.get(type)!.push(cb)
    },
    emit: fire,
  }

  return {
    sb,
    appended,
    removed,
    failNextAppendWith: (err: unknown) => { queuedError = err },
    setAutoComplete: (v: boolean) => { autoComplete = v },
    finishUpdate: () => {
      sb.updating = false
      fire('updateend')
    },
  }
}

function setupPlayerWithSourceBuffer(harness: FakeSourceBufferHarness, opts: { isFile?: boolean; replayBufferSeconds?: number; currentTime?: number; buffered?: Array<[number, number]> } = {}) {
  const video = {
    play: vi.fn(async () => {}),
    pause: vi.fn(),
    load: vi.fn(),
    removeAttribute: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    currentTime: opts.currentTime ?? 0,
    readyState: 2,
    paused: false,
    muted: true,
    volume: 1,
    buffered: makeTimeRanges(opts.buffered ?? []),
    src: '',
  }
  const mediaSource = {
    readyState: 'open',
    addSourceBuffer: vi.fn(() => harness.sb),
    endOfStream: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }
  vi.stubGlobal('MediaSource', Object.assign(
    class MockMediaSource {
      constructor() { return mediaSource }
      static isTypeSupported() { return true }
    },
    { isTypeSupported: () => true },
  ))
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-ms')
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})

  const onError = vi.fn()
  const onRequestSinkRestart = vi.fn(() => true)
  const player = new MsePlayer({
    videoElement: video as unknown as HTMLVideoElement,
    isFile: opts.isFile,
    replayBufferSeconds: opts.replayBufferSeconds ?? 300,
    onError,
    onRequestSinkRestart,
  })
  player.start('room-test')
  const p = player as unknown as {
    _sourceBuffer: unknown
    _initAppended: boolean
    _mediaSource: unknown
    _abortController: AbortController | null
    _flushPending: () => void
    _startStallDetection: () => void
    _stopStallDetection: () => void
    _isTrimming: boolean
    _pendingEmergencyEvict: boolean
    _stallRecoveryCount: number
    _state: string
    _handleAppendError: (e: unknown, seg: Uint8Array, ctx: string) => void
    _emergencyEvict: () => boolean
    _handleError: (m: string) => void
    _lastSeekTime: number
    _lastBufferEndTime: number
  }
  p._sourceBuffer = harness.sb
  p._abortController = new AbortController()
  harness.sb.addEventListener('updateend', () => p._flushPending())
  return { player, p, video, mediaSource, onError, onRequestSinkRestart, harness }
}

function makeRoom(overrides: Partial<RoomSession> = {}): RoomSession {
  return {
    room_id: 'room-1',
    room_url: 'https://example.test/room-1',
    platform: 'test',
    platform_name: 'Test',
    streamer_name: 'Streamer',
    stream_title: 'Title',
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
    stream_url: 'https://cdn.example.test/live.flv',
    mark_in: null,
    mark_out: null,
    preview_mode: 'live_mse',
    ...overrides,
  }
}

// ── OPT-03b: 零拷贝 Uint8Array 视图 ─────────────────────

describe('OPT-03b 零拷贝 MSE 二进制解析与 append', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('v1/v2 帧 payload 是共享底层 ArrayBuffer 的 Uint8Array 视图（零拷贝、无 slice）', () => {
    const payload = Uint8Array.from([11, 22, 33, 44, 55, 66, 77, 88])
    const rid = new TextEncoder().encode('room-zc')
    const frame = new Uint8Array(6 + rid.length + payload.length)
    frame[0] = 0x4d; frame[1] = 0x53; frame[2] = 0x45; frame[3] = 2
    new DataView(frame.buffer).setUint16(4, rid.length, false)
    frame.set(rid, 6)
    frame.set(payload, 6 + rid.length)

    const sliceSpy = vi.spyOn(frame.buffer, 'slice')
    const parsed = tryParseMseBinaryFrame(frame.buffer)
    expect(parsed).not.toBeNull()
    expect(parsed!.payload).toBeInstanceOf(Uint8Array)
    expect(parsed!.payload.buffer).toBe(frame.buffer)
    expect(parsed!.payload.byteOffset).toBe(6 + rid.length)
    expect(parsed!.payload.byteLength).toBe(payload.length)
    expect(Array.from(parsed!.payload)).toEqual(Array.from(payload))
    expect(sliceSpy).not.toHaveBeenCalled()

    // parseMseBinaryFrame 别名同样可用
    expect(parseMseBinaryFrame(frame.buffer)!.payload.buffer).toBe(frame.buffer)

    // v2 MS2 通道
    const sid = new TextEncoder().encode('s1')
    const v2 = new Uint8Array(6 + sid.length + 2 + rid.length + payload.length)
    v2[0] = 0x4d; v2[1] = 0x53; v2[2] = 0x32; v2[3] = 2
    v2[4] = 0; v2[5] = sid.length
    v2.set(sid, 6)
    const ridOff = 6 + sid.length
    new DataView(v2.buffer).setUint16(ridOff, rid.length, false)
    v2.set(rid, ridOff + 2)
    v2.set(payload, ridOff + 2 + rid.length)
    const parsed2 = tryParseMseBinaryFrame(v2.buffer)!
    expect(parsed2.payload.buffer).toBe(v2.buffer)
    expect(parsed2.payload.byteOffset).toBe(ridOff + 2 + rid.length)
    expect(Array.from(parsed2.payload)).toEqual(Array.from(payload))
  })

  it('MsePlayer feedInit/feedMedia/_flushPending 直接把原始 Uint8Array 视图传给 appendBuffer（不 slice 底层 ArrayBuffer）', async () => {
    const harness = createSourceBufferHarness()
    const { player, p } = setupPlayerWithSourceBuffer(harness)

    const initRaw = new Uint8Array(32)
    initRaw.set([0, 0, 0, 24], 0)
    initRaw.set([0x66, 0x74, 0x79, 0x70], 4)
    const initFrame = new Uint8Array(16 + initRaw.length)
    initFrame.set([0x4d, 0x53, 0x45, 1, 0, 1, 114], 0)
    initFrame.set(initRaw, 7)
    const parsedInit = tryParseMseBinaryFrame(initFrame.buffer)!

    const sliceSpy = vi.spyOn(initFrame.buffer, 'slice')
    player.feedInit(parsedInit.payload)
    await new Promise((r) => setTimeout(r, 0)) // 等 init 的 updateend 把 updating 复位
    p._flushPending()

    const mediaRaw = new Uint8Array(64).fill(9)
    const mediaFrame = new Uint8Array(9 + mediaRaw.length)
    mediaFrame.set([0x4d, 0x53, 0x45, 2, 0, 1, 114], 0)
    mediaFrame.set(mediaRaw, 7)
    const parsedMedia = tryParseMseBinaryFrame(mediaFrame.buffer)!
    player.feedMedia(parsedMedia.payload)
    await new Promise((r) => setTimeout(r, 0))
    p._flushPending()

    expect(harness.appended.length).toBe(2)
    expect(harness.appended[0].buffer).toBe(initFrame.buffer)
    expect(harness.appended[0].byteOffset).toBe(7)
    expect(harness.appended[1].buffer).toBe(mediaFrame.buffer)
    expect(harness.appended[1].byteOffset).toBe(7)
    expect(sliceSpy).not.toHaveBeenCalled()
    player.stop()
  })
})

// ── RISK-005: 区间断裂与 stall 恢复预算 ─────────────────

describe('RISK-005 MsePlayer 缓冲区间断裂与 _stallRecoveryCount', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('buffered=[[373.8,374.2],[672.6,848.3]]、ct=374.19 且 bufEnd 增长 → 1.5s 内跨空洞 seek，且 _stallRecoveryCount 不因 bufEnd 增长清零', async () => {
    const ranges: Array<[number, number]> = [[373.8, 374.2], [672.6, 848.3]]
    const harness = createSourceBufferHarness()
    const { player, p, video } = setupPlayerWithSourceBuffer(harness, {
      currentTime: 374.19,
      buffered: ranges,
    })
    // 用户回看/未暂停状态（直播非回看态也同理）
    video.paused = false
    ;(video as { play: () => Promise<void> }).play = vi.fn(() => new Promise<void>(() => {}))
    p._initAppended = true
    p._state = 'playing'
    p._stallRecoveryCount = 2
    p._lastSeekTime = 0

    p._startStallDetection()

    // 每次 tick 推进 bufEnd（模拟新 range 持续增长），但播放头钉死 374.19
    let step = 0
    const grow = setInterval(() => {
      step += 2
      ranges[1][1] = 848.3 + step
      video.buffered = makeTimeRanges(ranges)
    }, 500)

    await vi.advanceTimersByTimeAsync(1000)
    clearInterval(grow)

    // 1.5s 内已跳到最新 range 起点附近（+0.05s 安全边距）
    expect(video.currentTime).toBeGreaterThanOrEqual(672.6)
    expect(video.currentTime).toBeLessThan(675)
    expect(p._stallRecoveryCount).not.toBe(0) // 未因 bufEnd 增长清零
    player.stop()
  })

  it('播放头未移动但 bufEnd 每次增长时，_stallRecoveryCount 单调不降；只有 currentTime 前进才清零', async () => {
    const ranges: Array<[number, number]> = [[100, 120]]
    const harness = createSourceBufferHarness()
    const { player, p, video } = setupPlayerWithSourceBuffer(harness, {
      currentTime: 110,
      buffered: ranges,
    })
    video.paused = false
    ;(video as { play: () => Promise<void> }).play = vi.fn(() => new Promise<void>(() => {}))
    p._initAppended = true
    p._state = 'playing'
    p._lastSeekTime = 0
    p._stallRecoveryCount = 0
    p._startStallDetection()

    const seen: number[] = []
    for (let i = 0; i < 12; i += 1) {
      ranges[0][1] = 120 + i * 0.5 // bufEnd 持续增长
      video.buffered = makeTimeRanges(ranges)
      await vi.advanceTimersByTimeAsync(500)
      seen.push(p._stallRecoveryCount)
    }

    for (let i = 1; i < seen.length; i += 1) {
      expect(seen[i]).toBeGreaterThanOrEqual(seen[i - 1])
    }
    expect(Math.max(...seen)).toBeGreaterThan(0)

    // currentTime 真实前进 >0.01 → 清零
    const prev = Math.max(...seen)
    if (prev > 0) {
      video.currentTime = 110.5
      await vi.advanceTimersByTimeAsync(600)
      expect(p._stallRecoveryCount).toBe(0)
    }
    player.stop()
  })
})

// ── RISK-017: updateend 状态机、安全驱逐、回看保护、音频对齐泄漏 ──

describe('RISK-017 MsePlayer 驱逐/状态机、appStore 回看保护与 PreviewAudioAligner 泄漏修复', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('QuotaExceededError + updating=true：不立即吞掉驱逐，挂起标记并在 updateend 立即驱逐后再重试失败分段', async () => {
    const harness = createSourceBufferHarness({ autoComplete: false })
    const { player, p } = setupPlayerWithSourceBuffer(harness, {
      currentTime: 250,
      buffered: [[0, 400]],
    })
    p._initAppended = true
    p._state = 'playing'
    harness.failNextAppendWith(Object.assign(new Error('quota'), { name: 'QuotaExceededError' }))

    player.feedMedia(new Uint8Array(16))

    // appendBuffer 抛出 QuotaExceededError 时 updating=true：_emergencyEvict 返回 false，置挂起标记
    expect(harness.sb.updating).toBe(true)
    expect(p._pendingEmergencyEvict).toBe(true)
    expect(harness.removed.length).toBe(0)
    const attemptsAfterFailure = harness.appended.length

    // SourceBuffer 仍 updating=true：_flushPending 不得提前驱逐或重试
    p._flushPending()
    expect(harness.removed.length).toBe(0)
    expect(harness.appended.length).toBe(attemptsAfterFailure)

    // updateend 到达：必须先执行紧急驱逐，而不是直接重试 append
    harness.finishUpdate()
    expect(harness.removed.length).toBe(1)
    expect(harness.removed[0][0]).toBe(0)
    expect(harness.removed[0][1]).toBeLessThanOrEqual(250 - 10)
    expect(harness.appended.length).toBe(attemptsAfterFailure) // 驱逐期间不并发 append

    // 驱逐的 updateend 回来：_isTrimming 复位，失败分段被成功重试
    expect(p._isTrimming).toBe(true)
    harness.finishUpdate()
    expect(p._isTrimming).toBe(false)
    expect(p._pendingEmergencyEvict).toBe(false)
    expect(harness.appended.length).toBe(attemptsAfterFailure + 1)
    player.stop()
  })

  it('左缘播放头 ct=100、buffered=[100,400]：紧急驱逐与普通 trim 绝不调用 remove(115, 400) 删除未来帧', () => {
    const harness = createSourceBufferHarness({ autoComplete: false })
    const { player, p } = setupPlayerWithSourceBuffer(harness, {
      currentTime: 100,
      buffered: [[100, 400]],
      replayBufferSeconds: 30,
    })
    p._initAppended = true
    p._state = 'playing'

    const ok = p._emergencyEvict()
    expect(ok).toBe(false)
    expect(harness.removed).toEqual([])

    // 普通 trim 也不得越过 curTime - margin（100 - 20 = 80 < 100）
    p._flushPending()
    expect(harness.removed).toEqual([])
    for (const [start, end] of harness.removed) {
      expect(end).toBeLessThanOrEqual(100)
      expect(start).toBeLessThan(end)
    }
    player.stop()
  })

  it('_isTrimming 在 sourceclose / stop / cleanup / reset 时复位为 false', () => {
    const harness = createSourceBufferHarness({ autoComplete: false })
    const { player, p, mediaSource } = setupPlayerWithSourceBuffer(harness)
    p._isTrimming = true

    // 触发 stop() → _cleanup()
    player.stop()
    expect(p._isTrimming).toBe(false)

    p._isTrimming = true
    p._handleError('boom')
    expect(p._isTrimming).toBe(false)
    player.stop()
    expect(mediaSource.endOfStream).toBeDefined()
  })

  it('updateRoomIncremental 在 uiState.preview_channel==="review" 时保留 preview_mode 不被 live_mse 覆盖；enterReview 置 review_offset_sec 为 null', () => {
    useAppStore.setState({ rooms: [], roomsById: {}, uiState: {}, selectedRoomId: null })
    useAppStore.getState().setRooms([makeRoom({ room_id: 'r-rev' })])
    useAppStore.getState().enterReview('r-rev', { path: 'D:/rec/a.dvr.mp4', seekSec: 30 })

    const ui = useAppStore.getState().uiState['r-rev']
    expect(ui.preview_channel).toBe('review')
    expect(ui.review_offset_sec).toBeNull()
    expect(useAppStore.getState().roomsById['r-rev'].preview_mode).toBe('recording_review')

    useAppStore.getState().updateRoomIncremental('r-rev', makeRoom({ room_id: 'r-rev', preview_mode: 'live_mse', is_recording: true }))
    expect(useAppStore.getState().roomsById['r-rev'].preview_mode).toBe('recording_review')
    expect(useAppStore.getState().rooms[0].preview_mode).toBe('recording_review')
    expect(useAppStore.getState().roomsById['r-rev'].is_recording).toBe(true)

    // 增量负偏移写入后仍不被撕裂，且不截断负值
    useAppStore.getState().setReviewOffset('r-rev', -123.45)
    useAppStore.getState().updateRoomIncremental('r-rev', makeRoom({ room_id: 'r-rev', preview_mode: 'live_mse' }))
    expect(useAppStore.getState().uiState['r-rev'].review_offset_sec).toBe(-123.45)
    expect(useAppStore.getState().roomsById['r-rev'].preview_review_start_sec).toBe(-123.45)

    useAppStore.getState().setRooms([makeRoom({ room_id: 'r-rev', preview_mode: 'live_mse' })])
    expect(useAppStore.getState().roomsById['r-rev'].preview_mode).toBe('recording_review')
  })

  it('PreviewAudioAligner：loadWorklet 抛错时通过 finally revokeObjectURL 回收 Blob URL', async () => {
    const createdUrls: string[] = []
    const revokedUrls: string[] = []
    vi.spyOn(URL, 'createObjectURL').mockImplementation(() => {
      const u = `blob:worklet-${createdUrls.length + 1}`
      createdUrls.push(u)
      return u
    })
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation((u: string) => {
      revokedUrls.push(u)
    })
    vi.spyOn(console, 'error').mockImplementation(() => {})

    const track = { stop: vi.fn() }
    vi.stubGlobal('MediaStream', class FakeMediaStream {
      constructor(private readonly _tracks: unknown[] = []) {}
      getTracks() { return this._tracks }
      getAudioTracks() { return this._tracks }
    })
    const msSourceDisconnect = vi.fn()
    const fakeCtx = {
      sampleRate: 48000,
      state: 'running',
      destination: {},
      resume: vi.fn(async () => {}),
      audioWorklet: {
        addModule: vi.fn(async () => { throw new Error('CSP blocked worklet') }),
      },
      createMediaElementSource: () => { throw new Error('no MES') },
      createMediaStreamSource: () => ({ connect: vi.fn(), disconnect: msSourceDisconnect }),
      createScriptProcessor: () => ({
        connect: vi.fn(() => { throw new Error('stop right after setup') }),
        disconnect: vi.fn(),
        onaudioprocess: null,
      }),
      createGain: () => ({ gain: { value: 0 }, connect: vi.fn(), disconnect: vi.fn() }),
    }
    vi.stubGlobal('AudioContext', class MockAudioContext {
      constructor() { return fakeCtx }
    })

    const stream = new MediaStream([track] as unknown as MediaStreamTrack[])
    const video = {
      muted: false,
      volume: 1,
      paused: false,
      readyState: 4,
      currentTime: 0,
      buffered: makeTimeRanges([[0, 10]]),
      play: vi.fn(async () => {}),
      captureStream: vi.fn(() => stream),
    } as unknown as HTMLVideoElement
    const aligner = getAligner()
    const internals = aligner as unknown as {
      ctx: unknown
      workletLoaded: boolean
      workletPromise: Promise<boolean> | null
      loadWorklet: (ctx: AudioContext) => Promise<boolean>
    }
    internals.ctx = null
    internals.workletLoaded = false
    internals.workletPromise = null

    const result = await aligner.captureAudio('leak-room', video, 0.05)
    expect(result).toBeNull()
    expect(createdUrls.length).toBeGreaterThanOrEqual(1)
    for (const u of createdUrls) {
      expect(revokedUrls).toContain(u)
    }

    // 直接验证 loadWorklet 失败也 revoke
    createdUrls.length = 0
    revokedUrls.length = 0
    internals.workletPromise = null
    internals.workletLoaded = false
    await internals.loadWorklet(fakeCtx as unknown as AudioContext)
    expect(createdUrls).toHaveLength(1)
    expect(revokedUrls).toEqual(createdUrls)
  })

  it('PreviewAudioAligner：captureStream() 回退在捕获异常结束时 stop 所有音轨并 disconnect MediaStreamAudioSourceNode', async () => {
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:ok-worklet')
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(console, 'log').mockImplementation(() => {})

    const track = { stop: vi.fn(), kind: 'audio' }
    vi.stubGlobal('MediaStream', class FakeMediaStream {
      constructor(private readonly _tracks: unknown[] = []) {}
      getTracks() { return this._tracks }
      getAudioTracks() { return this._tracks }
    })

    const fakeWorkletNode = {
      port: { onmessage: null, postMessage: vi.fn() },
      connect: vi.fn(),
      disconnect: vi.fn(),
    }
    vi.stubGlobal('AudioWorkletNode', class FakeAudioWorkletNode {
      constructor() { return fakeWorkletNode }
    })

    const msSourceDisconnect = vi.fn()
    const fakeCtx = {
      sampleRate: 48000,
      state: 'running',
      destination: {},
      resume: vi.fn(async () => {}),
      audioWorklet: { addModule: vi.fn(async () => {}) },
      createMediaElementSource: () => { throw new Error('no MES') },
      createMediaStreamSource: () => ({ connect: vi.fn(), disconnect: msSourceDisconnect }),
      createGain: () => ({ gain: { value: 0 }, connect: vi.fn(), disconnect: vi.fn() }),
    }
    vi.stubGlobal('AudioContext', class MockAudioContext {
      constructor() { return fakeCtx }
    })

    const stream = new MediaStream([track] as unknown as MediaStreamTrack[])
    const video = {
      muted: false,
      volume: 1,
      paused: false,
      readyState: 4,
      currentTime: 0,
      buffered: makeTimeRanges([[0, 10]]),
      play: vi.fn(async () => {}),
      captureStream: vi.fn(() => stream),
    } as unknown as HTMLVideoElement
    const aligner = getAligner()
    const internals = aligner as unknown as {
      ctx: unknown
      workletLoaded: boolean
      workletPromise: Promise<boolean> | null
    }
    internals.ctx = fakeCtx
    internals.workletLoaded = false
    internals.workletPromise = null
    delete (window as { __msePlayers?: unknown }).__msePlayers

    const promise = aligner.captureAudio('cap-leak', video, 5)
    // 模拟 AudioWorklet 收到有效 PCM 完成采样（触发 cleanup）
    await vi.waitFor(() => {
      expect(fakeWorkletNode.port.onmessage).not.toBeNull()
    })
    const samples = new Float32Array(48000).fill(0.25)
    ;(fakeWorkletNode.port.onmessage as unknown as ((e: MessageEvent) => void) | null)?.({ data: { type: 'complete', samples } } as MessageEvent)
    await promise

    expect(track.stop).toHaveBeenCalled()
    expect(msSourceDisconnect).toHaveBeenCalled()
  })
})

// ── RISK-021: 可见性感知 stall/watchdog 与 _seq 缺号补同步 ─────

describe('RISK-021 可见性感知与 _seq 缺号补同步', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    vi.useRealTimers()
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
  })

  it('页面隐藏时 MsePlayer 暂停 stall 计时与缓冲断流累计，恢复可见后不立即误报断流', async () => {
    vi.useFakeTimers()
    const harness = createSourceBufferHarness()
    const { player, p, video, onError } = setupPlayerWithSourceBuffer(harness, {
      currentTime: 50,
      buffered: [[0, 100]],
    })
    video.paused = false
    ;(video as { play: () => Promise<void> }).play = vi.fn(() => new Promise<void>(() => {}))
    p._initAppended = true
    p._state = 'playing'
    p._lastSeekTime = 0
    p._lastBufferEndTime = Date.now()
    p._startStallDetection()

    // 切到后台隐藏 60s（超过 8s 数据饥饿阈值与 1.5s 卡顿阈值）
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(60_000)

    expect(onError).not.toHaveBeenCalled()
    expect(player.state).toBe('playing')

    // 恢复可见：不应立刻触发 stream failure 断流报错
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(1000)
    expect(onError).not.toHaveBeenCalled()
    player.stop()
  })

  it('useWebSocket 的 mse_segment watchdog 在 document.hidden 时不触发恢复，而前台超时触发恢复', async () => {
    vi.useFakeTimers()
    const { renderHook, act } = await import('@testing-library/react')
    const mod = await import('@/hooks/useWebSocket')
    const { wsClient, useWebSocket } = mod
    const sendSpy = vi.spyOn(wsClient, 'send').mockReturnValue(true)
    vi.spyOn(wsClient, 'connect').mockResolvedValue(undefined)
    Object.defineProperty(wsClient, 'connected', { configurable: true, get: () => true })

    useAppStore.setState({
      rooms: [makeRoom({ room_id: 'w-room', preview_enabled: true, is_connected: true, preview_phase: 'streaming' })],
      roomsById: { 'w-room': makeRoom({ room_id: 'w-room', preview_enabled: true, is_connected: true, preview_phase: 'streaming' }) },
      uiState: {},
    })

    // 先渲染前台对照组
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    let hook = renderHook(() => useWebSocket())
    act(() => {
      (wsClient as unknown as { emit: (e: string, d: unknown) => void }).emit('mse_segment', { room_id: 'w-room', data: 'AAAA' })
    })
    sendSpy.mockClear()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(16_000)
    })
    const foregroundSends = sendSpy.mock.calls.map(([type]) => type)
    expect(foregroundSends.some((t) => t === 'request_mse_init' || t === 'enable_preview')).toBe(true)
    act(() => hook.unmount())

    // 后台隐藏组：同样的 60s 无分片不应触发 watchdog 恢复
    sendSpy.mockClear()
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    hook = renderHook(() => useWebSocket())
    act(() => {
      (wsClient as unknown as { emit: (e: string, d: unknown) => void }).emit('mse_segment', { room_id: 'w-room', data: 'AAAA' })
    })
    sendSpy.mockClear()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000)
    })
    const hiddenSends = sendSpy.mock.calls.map(([type]) => type)
    expect(hiddenSends).not.toContain('request_mse_init')
    expect(hiddenSends).not.toContain('enable_preview')
    act(() => hook.unmount())
  }, 20000)

  it('_noteBroadcastSeq 遇到无法解释的 _seq 缺号时同时补发 get_rooms、get_clips、get_settings（且节流去重）', () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    const client = new WebSocketClient('ws://127.0.0.1:1')
    const sent: string[] = []
    vi.spyOn(client, 'send').mockImplementation((type: string) => {
      sent.push(type)
      return true
    })

    const note = (type: string, data: unknown) =>
      (client as unknown as { _noteBroadcastSeq: (t: string, d: unknown) => void })._noteBroadcastSeq(type, data)

    note('clip_completed', { _seq: 10 })
    expect(sent).toEqual([])
    // 缺 11、12（假设其中含 clip_completed / settings_loaded），13 到达触发补同步
    note('room_updated', { _seq: 13 })
    expect(sent).toContain('get_rooms')
    expect(sent).toContain('get_clips')
    expect(sent).toContain('get_settings')
    expect(sent.filter((t) => t === 'get_rooms')).toHaveLength(1)
    expect(sent.filter((t) => t === 'get_clips')).toHaveLength(1)
    expect(sent.filter((t) => t === 'get_settings')).toHaveLength(1)

    // 紧接着第 15 条又到：节流窗口内不重复风暴
    note('room_updated', { _seq: 15 })
    expect(sent.filter((t) => t === 'get_clips')).toHaveLength(1)

    // 可由 _coalesced 解释的缺口不触发补同步
    sent.length = 0
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 10_000)
    note('room_updated', { _seq: 17, _coalesced: 2 })
    expect(sent).toEqual([])
  })
})

// ── OPT-07: Fmp4BoxSplitter 与 roomsShallowEqual / roomsById ──

describe('OPT-07 Fmp4BoxSplitter 零放大切分与 appStore 索引/浅比较', () => {
  it('Fmp4BoxSplitter 在逐字节/随机碎块推入下保持正确 box 边界、tfdt、偏移与 pendingBytes', () => {
    function u32(v: number) {
      return new Uint8Array([(v >>> 24) & 255, (v >>> 16) & 255, (v >>> 8) & 255, v & 255])
    }
    function box(type: string, payload: Uint8Array): Uint8Array {
      const out = new Uint8Array(8 + payload.length)
      out.set(u32(out.length), 0)
      out.set([...type].map((c) => c.charCodeAt(0)), 4)
      out.set(payload, 8)
      return out
    }
    function concat(...parts: Uint8Array[]): Uint8Array {
      const total = parts.reduce((n, p) => n + p.length, 0)
      const out = new Uint8Array(total)
      let c = 0
      for (const p of parts) { out.set(p, c); c += p.length }
      return out
    }
    const ftyp = box('ftyp', new Uint8Array(16))
    const tkhd = box('tkhd', concat(new Uint8Array([0, 0, 0, 0]), u32(0), u32(0), u32(1), u32(0), u32(0), u32(0), u32(0), u32(0)))
    const mdhd = box('mdhd', concat(new Uint8Array([0, 0, 0, 0]), u32(0), u32(0), u32(90000), u32(0), new Uint8Array([0x55, 0xc4, 0, 0])))
    const hdlr = box('hdlr', concat(new Uint8Array(8), new TextEncoder().encode('vide'), new Uint8Array(12)))
    const moov = box('moov', concat(box('trak', concat(tkhd, box('mdia', concat(mdhd, hdlr))))))
    const initExpected = concat(ftyp, moov)

    const buildMoof = (tfdt: number) => box('moof', concat(
      box('traf', concat(
        box('tfhd', concat(new Uint8Array(4), u32(1))),
        box('tfdt', concat(new Uint8Array(4), u32(tfdt))),
      )),
    ))

    const expectedSegments: Uint8Array[] = []
    for (let i = 1; i <= 40; i += 1) {
      expectedSegments.push(concat(buildMoof(i * 180000), box('mdat', new Uint8Array(i * 17))))
    }
    const stream = concat(ftyp, moov, ...expectedSegments)

    for (const mode of ['byte-by-byte', 'random', 'mixed-with-sidx-and-free'] as const) {
      const splitter = new Fmp4BoxSplitter()
      let init: Uint8Array | null = null
      const got: Array<{ bytes: Uint8Array; offset: number; tPtsSec: number | null }> = []
      const noise = mode === 'mixed-with-sidx-and-free'
        ? [box('sidx', new Uint8Array(10)), box('free', new Uint8Array(5))]
        : []
      // 混进未知 metadata 盒验证 skip 语义
      const noisyStream = noise.length > 0 ? concat(ftyp, moov, noise[0], ...expectedSegments.slice(0, 0)) : stream

      if (mode === 'byte-by-byte') {
        for (let i = 0; i < stream.length; i += 1) {
          const r = splitter.push(stream.subarray(i, i + 1))
          if (r.init) init = r.init
          got.push(...r.segments)
        }
      } else if (mode === 'random') {
        let pos = 0
        let seed = 42
        while (pos < stream.length) {
          seed = (seed * 1664525 + 1013904223) >>> 0
          const n = 1 + (seed % 500)
          const r = splitter.push(stream.subarray(pos, Math.min(stream.length, pos + n)))
          if (r.init) init = r.init
          got.push(...r.segments)
          pos += n
        }
      } else {
        void noisyStream
        // 混合 push：sidx/free 盒 + 分段碎块（noise[1] 为偶数 idx 前缀，流内位于 segment[idx] 之前）
        const chunks = [ftyp, noise[0], moov, ...expectedSegments.map((s, idx) => (idx % 2 === 0 ? concat(noise[1], s) : s))]
        for (const c of chunks) {
          for (let at = 0; at < c.length; at += 37) {
            const r = splitter.push(c.subarray(at, at + 37))
            if (r.init) init = r.init
            got.push(...r.segments)
          }
        }
      }

      expect(init).toEqual(initExpected)
      expect(got).toHaveLength(expectedSegments.length)
      let expectedOffset = initExpected.length
      // 按实际推入的完整字节流累计绝对字节位置（跳过的 free/sidx 也占文件字节偏移）
      const pushedBoxes = mode === 'mixed-with-sidx-and-free'
        ? [ftyp, noise[0], moov, ...expectedSegments.flatMap((s, idx) => (idx % 2 === 0 ? [noise[1], s] : [s]))]
        : null
      const mediaPositions: number[] = []
      if (pushedBoxes) {
        let acc = 0
        for (const b of pushedBoxes) {
          if (b === expectedSegments[mediaPositions.length]) mediaPositions.push(acc)
          acc += b.length
        }
      }
      got.forEach((seg, i) => {
        if (mediaPositions.length > 0) expectedOffset = mediaPositions[i]
        expect(seg.offset).toBe(expectedOffset)
        expect(Array.from(seg.bytes)).toEqual(Array.from(expectedSegments[i]))
        expect(seg.tPtsSec).toBeCloseTo((i + 1) * 2, 5)
        expectedOffset += expectedSegments[i].length
      })
      expect(splitter.pendingBytes).toBe(0)
    }
  })

  it('roomsShallowEqual 覆盖 Room 全部字段与 pipeline_health；roomsById 与 rooms 在所有 action 后保持同步', () => {
    const base = makeRoom()
    expect(roomsShallowEqual([base], [{ ...base }])).toBe(true)

    // 遍历每个字段确认比较不会漏掉
    const keys: (keyof RoomSession)[] = [
      'room_id', 'room_url', 'platform', 'platform_name', 'canonical_room_id', 'streamer_name', 'streamer',
      'stream_title', 'title', 'is_connecting', 'is_connected', 'is_recording', 'is_recording_starting',
      'is_recording_queued', 'recording_queue_position', 'is_reconnecting', 'record_output_path',
      'dvr_output_path', 'record_manifest_path', 'record_started_at', 'record_size_mb', 'last_error',
      'preview_enabled', 'preview_paused', 'preview_muted', 'stream_url', 'mark_in', 'mark_out',
      'mark_in_wallclock', 'mark_out_wallclock', 'recording_start_mono', 'recording_media_start_mono',
      'recording_to_preview_delta', 'preview_clock_epoch_id', 'recording_id', 'preview_latency',
      'content_offset', 'preview_frame_data', 'mse_error', 'preview_phase',
      'preview_mode', 'preview_review_start_sec', 'preview_epoch_id', 'is_live', 'preview_quality',
      'category', 'align_group_id',
    ]
    for (const key of keys) {
      const sentinel = `changed-${String(key)}` as never
      expect(roomsShallowEqual([base], [{ ...base, [key]: sentinel }])).toBe(false)
    }
    expect(roomsShallowEqual([base], [makeRoom({ pipeline_health: { schema_version: 1, platform: 'LIVE', resolver: 'IDLE', ingest: 'IDLE', recording: 'IDLE', preview: 'IDLE' } })])).toBe(false)
    expect(roomsShallowEqual(
      [makeRoom({ pipeline_health: { schema_version: 1, platform: 'LIVE', resolver: 'IDLE', ingest: 'IDLE', recording: 'IDLE', preview: 'IDLE' } })],
      [makeRoom({ pipeline_health: { schema_version: 1, platform: 'IDLE', resolver: 'IDLE', ingest: 'IDLE', recording: 'IDLE', preview: 'IDLE' } })],
    )).toBe(false)

    // roomsById 同步
    useAppStore.setState({ rooms: [], roomsById: {}, uiState: {} })
    useAppStore.getState().setRooms([makeRoom({ room_id: 'a' }), makeRoom({ room_id: 'b' })])
    expect(useAppStore.getState().roomsById['a']?.room_id).toBe('a')
    useAppStore.getState().updateRoom('a', { is_recording: true })
    expect(useAppStore.getState().roomsById['a']).toBe(useAppStore.getState().rooms[0])
    useAppStore.getState().updateRoomIncremental('b', makeRoom({ room_id: 'b', is_connected: false }))
    expect(useAppStore.getState().roomsById['b'].is_connected).toBe(false)
    useAppStore.getState().addRoom(makeRoom({ room_id: 'c' }))
    expect(useAppStore.getState().roomsById['c']).toBeDefined()
    useAppStore.getState().removeRoom('a')
    expect(useAppStore.getState().roomsById['a']).toBeUndefined()
  })
})
