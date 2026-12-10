import type { I18nT } from '@/i18n'
import type { DependencyStatus } from '@/types'

type Capabilities = DependencyStatus['encoders']

export function encoderId(value: string): string {
  const normalized = value.trim().toLowerCase()
  switch (normalized) {
    case 'h.264 nvenc': return 'h264_nvenc'
    case 'h.265 nvenc': return 'hevc_nvenc'
    case 'h.264 cpu': return 'libx264'
    case 'h.265 cpu': return 'libx265'
    default: return normalized
  }
}

export function encoderStatus(t: I18nT, preferred: string, capabilities: Capabilities): string {
  const codec = encoderId(preferred)
  if (capabilities?.copy?.available === false) return t('FFmpeg 未就绪，录制与导出暂不可用。')
  if (codec === 'copy') return t('直拷保留原始音视频参数。')
  const capability = capabilities?.[codec]
  if (!capability?.actual) return t('编码器可用性待检测。')
  if (!capability.available && codec !== 'auto' && codec !== 'auto_hevc') {
    return t('实际将使用 {actual}（本机的 {preferred} 不可用）。', {
      actual: capability.actual,
      preferred: codec,
    })
  }
  if (codec === 'auto_hevc' && capability.actual === 'libx264') {
    return t('实际将使用 {actual}（本机没有可用的硬件 HEVC 编码器）。', { actual: capability.actual })
  }
  return t('实际将使用 {actual}。', { actual: capability.actual })
}

export function originalExportEncoderStatus(
  t: I18nT,
  recordingStart: number | null | undefined,
  capabilities: Capabilities,
): string {
  if (capabilities?.copy?.available === false) return encoderStatus(t, 'copy', capabilities)
  const reencode = capabilities?.copy_reencode?.actual
  if (recordingStart != null && recordingStart > 0 && reencode) {
    return t('实际将使用 {actual} 重新编码，以保留切片精度。', { actual: reencode })
  }
  return t('原画直出会优先直拷。非零入点需要重新编码以保留切片精度。')
}

export function recordingEncoderOptions(t: I18nT, capabilities: Capabilities) {
  return [
    { value: 'copy', label: t('原画直拷') },
    { value: 'auto', label: t('自动选择编码器') },
    { value: 'h264_nvenc', label: 'H.264 NVIDIA' },
    { value: 'hevc_nvenc', label: 'H.265 NVIDIA' },
    { value: 'h264_qsv', label: 'H.264 Intel' },
    { value: 'h264_amf', label: 'H.264 AMD' },
    { value: 'libx264', label: t('H.264 CPU（兼容）') },
    { value: 'libx265', label: 'H.265 CPU' },
  ].map(option => {
    const disabled = capabilities?.[option.value]?.available === false
    return { ...option, disabled, title: disabled ? encoderStatus(t, option.value, capabilities) : undefined }
  })
}
