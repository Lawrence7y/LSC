import { describe, expect, it, vi } from 'vitest'
import { isMuteSyncSuppressed, withMuteSyncSuppressed } from './muteSyncGuard'

/**
 * 静音同步抑制守卫。
 *
 * 程序内部临时改 `video.muted`（如对齐音频采集期间临时取消静音）会触发
 * `volumechange`，把程序内覆盖误同步成用户的静音偏好。这个守卫用一个标志
 * 在抑制窗口内跳过同步。
 */

const fakeVideo = () => ({}) as HTMLVideoElement

describe('muteSyncGuard', () => {
  it('默认不抑制', () => {
    expect(isMuteSyncSuppressed(fakeVideo())).toBe(false)
  })

  it('窗口内为 true，退出后恢复 false', () => {
    const video = fakeVideo()
    withMuteSyncSuppressed(video, () => {
      expect(isMuteSyncSuppressed(video)).toBe(true)
    })
    expect(isMuteSyncSuppressed(video)).toBe(false)
  })

  it('即使 fn 抛异常也必须复位', () => {
    // 不复位的话，之后所有 volumechange 都会被跳过 —— 用户的静音操作直接失效
    const video = fakeVideo()
    expect(() => withMuteSyncSuppressed(video, () => { throw new Error('boom') })).toThrow('boom')
    expect(isMuteSyncSuppressed(video)).toBe(false)
  })

  it('返回 fn 的返回值', () => {
    expect(withMuteSyncSuppressed(fakeVideo(), () => 42)).toBe(42)
  })

  it('只影响传入的那个 video，不串台', () => {
    const a = fakeVideo()
    const b = fakeVideo()
    withMuteSyncSuppressed(a, () => {
      expect(isMuteSyncSuppressed(a)).toBe(true)
      expect(isMuteSyncSuppressed(b)).toBe(false)
    })
  })

  it('嵌套使用时外层退出后仍复位为 false（不是引用计数）', () => {
    // 明确当前语义：这是布尔开关而非计数。嵌套只影响内层，外层退出即清。
    const video = fakeVideo()
    withMuteSyncSuppressed(video, () => {
      withMuteSyncSuppressed(video, () => {})
      expect(isMuteSyncSuppressed(video)).toBe(false)
    })
    expect(isMuteSyncSuppressed(video)).toBe(false)
  })
})
