import { describe, expect, it, beforeEach } from 'vitest'
import {
  supportPrefsStore,
  shouldAutoPrompt,
  DEFAULT_SUPPORT_PREFS,
  THREE_DAYS_MS,
  SUPPORT_STATE_KEY,
} from './supportPrefs'
import { getBusyReason, buildRoomErrorPrefill, sanitizeSummary } from './supportService'

describe('supportPrefs：本地偏好与 24h/3天/跳过/已读持久化', () => {
  beforeEach(() => {
    supportPrefsStore.resetForTests()
  })

  it('自动检查与进度提醒默认关闭', () => {
    const { prefs } = supportPrefsStore.getSnapshot()
    expect(prefs.autoCheckUpdates).toBe(false)
    expect(prefs.progressNotifyEnabled).toBe(false)
    expect(DEFAULT_SUPPORT_PREFS.popupMinPriority).toBe('recommended')
  })

  it('跳过版本、3 天稍后、单次自动弹层、已读状态均写入 localStorage', () => {
    const now = 1_000_000
    supportPrefsStore.markSkipped('1.7.0')
    supportPrefsStore.markRemindLater('1.7.1', now)
    supportPrefsStore.markAutoPrompted('1.7.2')
    supportPrefsStore.markAutoChecked(now)
    supportPrefsStore.markFeedbackRead([{ id: 'fb-1', mark: '2026-01-01T00:00:00Z' }])

    const rawPrefs = JSON.parse(localStorage.getItem(SUPPORT_STATE_KEY) || '{}')
    expect(rawPrefs.skippedVersions).toContain('1.7.0')
    expect(rawPrefs.remindLaterUntil['1.7.1']).toBe(now + THREE_DAYS_MS)
    expect(rawPrefs.autoPromptedVersions).toContain('1.7.2')
    expect(rawPrefs.lastAutoCheckAt).toBe(now)
    expect(rawPrefs.readFeedbackMarks['fb-1']).toBe('2026-01-01T00:00:00Z')
  })
})

describe('shouldAutoPrompt：更新提示时序与忙碌门禁', () => {
  const baseState = supportPrefsStore.getSnapshot().state
  const basePrefs = { ...DEFAULT_SUPPORT_PREFS, autoCheckUpdates: true }

  it('普通更新绝不自动弹浮层（只变标签）', () => {
    expect(shouldAutoPrompt({
      version: '2.0.0', priority: 'normal', prefs: basePrefs, state: baseState, busy: false,
    })).toBe(false)
  })

  it('推荐/重要更新在空闲时只提示一次；录制/导出/分析/收尾忙碌时禁止弹', () => {
    const args = { version: '2.0.0', priority: 'recommended' as const, prefs: basePrefs }
    expect(shouldAutoPrompt({ ...args, state: baseState, busy: true })).toBe(false)
    expect(shouldAutoPrompt({ ...args, state: baseState, busy: false })).toBe(true)

    const afterPrompt = { ...baseState, autoPromptedVersions: ['2.0.0'] }
    expect(shouldAutoPrompt({ ...args, state: afterPrompt, busy: false })).toBe(false)
  })

  it('跳过版本与 3 天稍后窗口内不提示，过期后恢复', () => {
    const now = 10_000_000
    const skipped = { ...baseState, skippedVersions: ['2.1.0'] }
    expect(shouldAutoPrompt({ version: '2.1.0', priority: 'important', prefs: basePrefs, state: skipped, busy: false, now })).toBe(false)

    const remindLater = { ...baseState, remindLaterUntil: { '2.2.0': now + 1000 } }
    expect(shouldAutoPrompt({ version: '2.2.0', priority: 'important', prefs: basePrefs, state: remindLater, busy: false, now })).toBe(false)
    expect(shouldAutoPrompt({ version: '2.2.0', priority: 'important', prefs: basePrefs, state: remindLater, busy: false, now: now + 2000 })).toBe(true)
  })

  it('偏好设为仅重要更新时，推荐更新不自动弹', () => {
    const prefs = { ...basePrefs, popupMinPriority: 'important' as const }
    expect(shouldAutoPrompt({ version: '2.0.0', priority: 'recommended', prefs, state: baseState, busy: false })).toBe(false)
    expect(shouldAutoPrompt({ version: '2.0.0', priority: 'important', prefs, state: baseState, busy: false })).toBe(true)
  })
})

describe('getBusyReason：录制 / 导出 / 分析 / 收尾综合判定', () => {
  it('覆盖录制中、启动/排队、导出中、排队导出、持续分析运行与收尾', () => {
    expect(getBusyReason([{ is_recording: true }], [], null)).toBe('recording')
    expect(getBusyReason([{ is_recording: false, is_recording_starting: true }], [], null)).toBe('recording')
    expect(getBusyReason([], [{ export_status: 'exporting' }], null)).toBe('exporting')
    expect(getBusyReason([], [{ export_status: 'queued' }], null)).toBe('exporting')
    expect(getBusyReason([], [], { running: true, phase: 'running' })).toBe('analyzing')
    expect(getBusyReason([], [], { running: false, phase: 'finalizing' })).toBe('finalizing')
    expect(getBusyReason([], [], { running: false, phase: 'stopping' })).toBe('finalizing')
    expect(getBusyReason([{ is_recording: false }], [{ export_status: 'completed' }], { running: false, phase: 'idle' })).toBeNull()
  })
})

describe('buildRoomErrorPrefill：受控错误码预填脱敏（绝不拼接 last_error）', () => {
  it('只用平台和受控错误码文案，拒绝 URL、主播名、凭证或自由文本', () => {
    const prefill = buildRoomErrorPrefill({
      platform: 'douyin',
      platform_name: '抖音',
      error_code: 'https://live.douyin.com/123 token=secret 主播昵称',
      pipeline_health: { failure_kind: 'AUTH_REQUIRED' },
    })
    expect(prefill.platform).toBe('抖音')
    expect(prefill.summary).toContain('平台登录凭证缺失或需要重新登录')
    expect(prefill.summary).not.toContain('douyin.com')
    expect(prefill.summary).not.toContain('secret')
    expect(prefill.summary).not.toContain('主播昵称')
    expect(prefill.summary).toContain('AUTH_REQUIRED')
  })

  it('error_code 合法但非内置时只显示错误码标识，不展示原始错误文本', () => {
    const p = buildRoomErrorPrefill({ platform: 'huya', error_code: 'CUSTOM_ERR_42' })
    expect(p.summary).toContain('CUSTOM_ERR_42')
    expect(p.summary).not.toContain('http')
  })

  it('sanitizeSummary 仍对通用动态错误兜底脱敏', () => {
    expect(sanitizeSummary('token=xyz789 https://example.com/a')).not.toContain('xyz789')
    expect(sanitizeSummary('https://a.com/b?token=123')).not.toContain('a.com')
  })
})
