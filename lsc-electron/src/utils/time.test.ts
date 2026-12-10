import { describe, expect, it } from 'vitest'
import { formatDuration, formatTime } from './time'

/**
 * UI-06 守卫：时长显示必须精确到 0.01s。
 *
 * 背景：时长显示曾复用 `formatTime`（HH:MM:SS，按秒取整），9.77s 的切片显示成
 * `00:00:09` —— 用户打点时看到的是 9.77s，导出后列表/预览弹窗少掉 0.77s，
 * 属于「看起来没问题、实际到处掉精度」的缺陷，肉眼发现不了、CI 也不管。
 *
 * 本文件把三件事钉住：
 * 1. `formatDuration` 的 0.01s 精度与分档格式；
 * 2. 边界（0 / 59.999 / 3600+ / 非法值 / 负数）；
 * 3. `formatTime` 保持「时间点」语义不变（时间轴刻度 / 播放头仍按秒取整）。
 */
describe('formatDuration（时长，0.01s 精度）', () => {
  it('不足 1 分钟：保留两位小数并带 s 单位', () => {
    expect(formatDuration(9.77)).toBe('9.77 s')
    expect(formatDuration(0.5)).toBe('0.50 s')
    expect(formatDuration(1.234)).toBe('1.23 s')
    expect(formatDuration(59.99)).toBe('59.99 s')
  })

  it('0 秒显示 0.00 s（不是空串，也不是 00:00:00）', () => {
    expect(formatDuration(0)).toBe('0.00 s')
  })

  it('0.01s 是最小可分辨精度：0.004 归零、0.005 进位', () => {
    expect(formatDuration(0.004)).toBe('0.00 s')
    expect(formatDuration(0.005)).toBe('0.01 s')
    // 浮点误差不能把 0.1 + 0.2 这类值显示成 0.30000000000000004
    expect(formatDuration(0.1 + 0.2)).toBe('0.30 s')
  })

  it('59.999 先四舍五入到 0.01s 再分档：进位成 1:00.00 而不是 60.00 s', () => {
    expect(formatDuration(59.999)).toBe('1:00.00')
    expect(formatDuration(59.994)).toBe('59.99 s')
    expect(formatDuration(59.995)).toBe('1:00.00')
  })

  it('不足 1 小时：M:SS.ss，秒位补零到 2 位', () => {
    expect(formatDuration(60)).toBe('1:00.00')
    expect(formatDuration(83.45)).toBe('1:23.45')
    expect(formatDuration(125.5)).toBe('2:05.50')
    expect(formatDuration(3599.99)).toBe('59:59.99')
  })

  it('1 小时以上：H:MM:SS.ss', () => {
    expect(formatDuration(3600)).toBe('1:00:00.00')
    expect(formatDuration(3661.25)).toBe('1:01:01.25')
    expect(formatDuration(36000.5)).toBe('10:00:00.50')
  })

  it('非法值不抛错，返回占位符 --', () => {
    expect(formatDuration(null)).toBe('--')
    expect(formatDuration(undefined)).toBe('--')
    expect(formatDuration(Number.NaN)).toBe('--')
    expect(formatDuration(Number.POSITIVE_INFINITY)).toBe('--')
    expect(formatDuration(Number.NEGATIVE_INFINITY)).toBe('--')
  })

  it('负数按 0 处理（时长没有负值）', () => {
    expect(formatDuration(-0.5)).toBe('0.00 s')
    expect(formatDuration(-125)).toBe('0.00 s')
  })
})

describe('formatTime（时间点，仍按秒取整）', () => {
  it('时间点格式化语义不变：9.77 秒是 00:00:09 而不是 9.77 s', () => {
    // 时间轴刻度 / 播放头位置用这个：精度到秒，不显示小数
    expect(formatTime(9.77)).toBe('00:00:09')
    expect(formatTime(83.45)).toBe('00:01:23')
    expect(formatTime(3661.25)).toBe('01:01:01')
  })

  it('非法值返回 --:--:--', () => {
    expect(formatTime(null)).toBe('--:--:--')
    expect(formatTime(Number.NaN)).toBe('--:--:--')
  })
})
