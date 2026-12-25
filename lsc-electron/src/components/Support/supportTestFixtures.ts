import { vi } from 'vitest'
import type { ElectronAPI, RoomSession, UpdateDownloadState } from '@/types'

/** 类型完整的 RoomSession 测试夹具 */
export function makeRoomFixture(overrides: Partial<RoomSession> = {}): RoomSession {
  return {
    room_id: 'room-test-1',
    room_url: 'https://example.invalid/room/1',
    platform: 'douyin',
    platform_name: '抖音',
    streamer_name: 'tester',
    stream_title: 'test title',
    is_connecting: false,
    is_connected: true,
    is_recording: false,
    record_output_path: '/tmp/record.mp4',
    record_started_at: null,
    record_size_mb: 0,
    last_error: '',
    preview_enabled: false,
    preview_paused: false,
    preview_muted: true,
    stream_url: '',
    mark_in: null,
    mark_out: null,
    ...overrides,
  }
}

/** 应用内下载状态测试夹具 */
export function makeUpdateDownloadState(overrides: Partial<UpdateDownloadState> = {}): UpdateDownloadState {
  return {
    phase: 'idle',
    receivedBytes: 0,
    totalBytes: null,
    percent: null,
    bytesPerSecond: null,
    ...overrides,
  }
}

/** 通过 vi.stubGlobal 注入合成 window.electronAPI，测试结束用 unstubElectronApi() 完整恢复 */
export function stubElectronApi(electronAPI: Partial<ElectronAPI>): void {
  vi.stubGlobal('electronAPI', electronAPI)
}

export function unstubElectronApi(): void {
  vi.unstubAllGlobals()
}

/** 读取 mock 函数指定次序调用的第一个参数 */
export function firstArgOf<TArgs extends unknown[], TResult>(fn: (...args: TArgs) => TResult, callIndex = 0): TArgs[0] | undefined {
  const mock = vi.mocked(fn)
  const call = mock.mock.calls[callIndex]
  return call?.[0]
}

/** 统计 refresh 参数等于指定布尔值的调用次数 */
export function countCallsWithBoolArg(fn: (refresh: boolean) => unknown, expected: boolean): number {
  return vi.mocked(fn).mock.calls.filter((args) => args[0] === expected).length
}
