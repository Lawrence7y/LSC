import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'

/**
 * 阶段 2 / UI-05 守卫：设置页必须显示**实际**编码器，并置灰本机不可用的选项。
 *
 * 旧实现同屏既显示「NVENC 硬件加速：不可用」又显示「默认编码器：h264_nvenc
 * （NVIDIA，推荐）」，自相矛盾；用户选了 QSV/AMF 也只是静默回落 libx264，
 * 界面上没有任何提示（BUG-04/05/06）。
 */

const state = {
  dependencyStatus: null as unknown,
}

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({ isConnected: true, connectionStatus: 'connected', send: vi.fn(), on: vi.fn(() => () => {}) }),
  wsClient: { on: vi.fn(() => () => {}), send: vi.fn() },
}))
vi.mock('@/i18n', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/i18n')>()
  return {
    ...actual,
    useI18n: () => ({
      // 模拟真实 t() 的 {name} 插值，否则断言里的具体编码器名对不上。
      t: (s: string, p?: Record<string, unknown>) =>
        p ? s.replace(/\{(\w+)\}/g, (_m, k: string) => String(p[k] ?? '')) : s,
      locale: 'zh-CN',
    }),
  }
})
vi.mock('@/store/appStore', () => ({
  useAppStore: (sel: (s: Record<string, unknown>) => unknown) =>
    sel({
      dependencyStatus: state.dependencyStatus,
      setDependencyStatus: vi.fn(),
      appSettings: { theme: 'dark' },
      setAppSettings: vi.fn(),
      settings: {
        encoder: 'h264_qsv',
        crf: 23,
        param_mode: 'CRF 质量',
        bitrate: '8000',
        bitrate_unit: 'kbps',
        quality: '原画',
        resolution: '',
        framerate: '原画',
        audio_codec: 'AAC 128k',
        audio_bitrate: '128k',
        output_dir: '',
        timeline_replay_seconds: 300,
        export_max_concurrent: 2,
        ocr_accel: 'dml',
      },
      setSettings: vi.fn(),
      saveSettings: vi.fn(),
      notifications: { enabled: true },
    }),
}))

import Settings from './index'

function caps(available: Record<string, boolean>, autoResolvesTo = 'libx264') {
  return {
    ffmpeg: { available: true, path: '', version: '8' },
    ffprobe: { available: true, path: '', version: '8' },
    nvenc: { available: false },
    python: { version: 'Python 3.12', path: '' },
    encoder_caps: {
      encoders: Object.fromEntries(
        Object.entries(available).map(([k, v]) => [k, { label: k, hardware: true, available: v }]),
      ),
      auto_resolves_to: autoResolvesTo,
    },
  }
}

describe('设置页编码器能力（UI-05）', () => {
  beforeEach(() => {
    state.dependencyStatus = null
    localStorage.clear()
  })

  it('首选编码器不可用时，界面必须说出会回退到哪个编码器', () => {
    state.dependencyStatus = caps({ h264_qsv: false, h264_nvenc: true, h264_amf: true })
    render(<Settings />)
    // settings.encoder = 'h264_qsv'
    expect(screen.getByText(/实际将回退到 libx264/)).toBeTruthy()
  })

  it('首选编码器可用时，界面显示实际使用的编码器', () => {
    state.dependencyStatus = caps({ h264_qsv: true })
    render(<Settings />)
    expect(screen.getByText(/实际将使用 h264_qsv/)).toBeTruthy()
  })

  it('后端未返回 encoder_caps 时不谎报，也不置灰任何选项', () => {
    state.dependencyStatus = {
      ffmpeg: { available: true, path: '', version: '8' },
      ffprobe: { available: true, path: '', version: '8' },
      nvenc: { available: false },
      python: { version: 'Python 3.12', path: '' },
    }
    render(<Settings />)
    expect(screen.queryByText(/实际将回退到/)).toBeNull()
    expect(screen.queryByText(/实际将使用/)).toBeNull()
  })
})
