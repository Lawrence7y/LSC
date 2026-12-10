import { describe, expect, it } from 'vitest'
import { t } from '@/i18n'
import { encoderStatus, originalExportEncoderStatus, recordingEncoderOptions } from './encoderStatus'

const encoders = {
  h264_nvenc: { actual: 'libx264', available: false },
  h264_qsv: { actual: 'h264_qsv', available: true },
  auto_hevc: { actual: 'libx264', available: true },
  copy_reencode: { actual: 'libx264', available: true },
}

describe('编码器状态', () => {
  it('旧的 NVIDIA 首选显示真实回落，并且本机可用的 Intel 仍可选', () => {
    expect(encoderStatus(t, 'H.264 NVENC', encoders)).toContain('本机的 h264_nvenc 不可用')
    expect(recordingEncoderOptions(t, encoders)).toEqual(expect.arrayContaining([
      expect.objectContaining({ value: 'h264_nvenc', disabled: true, title: expect.stringContaining('libx264') }),
      expect.objectContaining({ value: 'h264_qsv', disabled: false }),
    ]))
  })

  it('探测结果缺失时不猜编码器，直拷无需探测', () => {
    expect(encoderStatus(t, 'auto', undefined)).toBe('编码器可用性待检测。')
    expect(encoderStatus(t, 'Copy', undefined)).toBe('直拷保留原始音视频参数。')
    expect(recordingEncoderOptions(t, undefined).every(option => !option.disabled)).toBe(true)
  })

  it('FFmpeg 缺失时优先说明录制和导出均不可用', () => {
    const unavailable = { ...encoders, copy: { actual: 'copy', available: false } }
    expect(encoderStatus(t, 'copy', unavailable)).toContain('FFmpeg 未就绪')
    expect(originalExportEncoderStatus(t, 1.5, unavailable)).toContain('FFmpeg 未就绪')
  })

  it('HEVC 自动预设的软件回落显示编码格式变化', () => {
    expect(encoderStatus(t, 'auto_hevc', encoders)).toContain('本机没有可用的硬件 HEVC 编码器')
  })

  it('原画导出只有在已知录制入点为正时声明重编码器', () => {
    expect(originalExportEncoderStatus(t, 1.5, encoders)).toContain('使用 libx264 重新编码')
    expect(originalExportEncoderStatus(t, 0, encoders)).toContain('优先直拷')
    expect(originalExportEncoderStatus(t, undefined, encoders)).toContain('优先直拷')
  })
})
