import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { act } from '@testing-library/react'
import { useUpdateSupportStore, scheduleAutoUpdateCheck } from './updateSupportStore'
import { useAppStore } from '@/store/appStore'
import type { ElectronAPI } from '@/types'
import { makeRoomFixture, stubElectronApi, unstubElectronApi } from '@/components/Support/supportTestFixtures'
import { supportPrefsStore, SUPPORT_STATE_KEY } from '@/services/supportPrefs'
import type { SupportAPI } from '@/types'

function mockSupport(overrides: Partial<SupportAPI> = {}): SupportAPI {
  return {
    getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true }),
    checkUpdate: vi.fn().mockResolvedValue({ available: false }),
    openUpdate: vi.fn().mockResolvedValue(undefined),
    previewLogs: vi.fn().mockResolvedValue('log'),
    submitFeedback: vi.fn().mockResolvedValue({ id: 'id-1' }),
    listFeedback: vi.fn().mockResolvedValue([]),
    ...overrides,
  }
}

describe('updateSupportStore：手动/自动检查反馈与忙碌门禁', () => {
  beforeEach(() => {
    supportPrefsStore.resetForTests()
    unstubElectronApi()
    useUpdateSupportStore.setState({
      info: null, infoLoaded: false, update: null, checking: false,
      lastManualError: null, popoverOpen: false,
    })
  })

  it('自动检查失败后台静默：不弹浮层、不记录手动错误', async () => {
    const api = mockSupport({ checkUpdate: vi.fn().mockRejectedValue(new Error('network down')) })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    const res = await useUpdateSupportStore.getState().checkUpdate(false)
    expect(res.ok).toBe(false)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
    expect(useUpdateSupportStore.getState().lastManualError).toBeNull()
  })

  it('手动检查失败记录明确错误且不当作最新，由调用方决定展示位置（不强开被遮挡的浮层）', async () => {
    const api = mockSupport({ checkUpdate: vi.fn().mockRejectedValue(new Error('HTTP 503')) })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    const res = await useUpdateSupportStore.getState().checkUpdate(true)
    expect(res.ok).toBe(false)
    expect(useUpdateSupportStore.getState().update).toBeNull()
    expect(useUpdateSupportStore.getState().lastManualError).toContain('HTTP 503')
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
  })

  it('检查到更新时调用主进程 checkUpdate/openUpdate，绝不传网址', async () => {
    const api = mockSupport({
      checkUpdate: vi.fn().mockResolvedValue({
        available: true, version: '1.7.0', title: '修复录制稳定性', priority: 'normal', highlights: ['h1'],
      }),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    const res = await useUpdateSupportStore.getState().checkUpdate(true)
    expect(res).toEqual({ ok: true, available: true })
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false) // normal 不自动弹
    expect(api.openUpdate).not.toHaveBeenCalled()

    await useUpdateSupportStore.getState().openDownloadOrStore()
    expect(api.openUpdate).toHaveBeenCalledWith()
  })

  it('recommended 更新在忙碌时不弹，busy 解除后 evaluateAutoPrompt 只弹一次并持久化', async () => {
    const api = mockSupport({
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '1.7.0', priority: 'recommended' }),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    const { useAppStore } = await import('@/store/appStore')
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })
    useAppStore.setState({
      rooms: [makeRoomFixture({ room_id: 'r1', is_recording: true })],
    })
    await useUpdateSupportStore.getState().checkUpdate(false)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

    useAppStore.setState({ rooms: [] })
    useUpdateSupportStore.getState().evaluateAutoPrompt()
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(true)
    expect(JSON.parse(localStorage.getItem(SUPPORT_STATE_KEY) || '{}').autoPromptedVersions).toContain('1.7.0')

    // 第二次评估不再重复提示
    useUpdateSupportStore.getState().setPopoverOpen(false)
    useUpdateSupportStore.getState().evaluateAutoPrompt()
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
  })

  it('scheduleAutoUpdateCheck 默认关闭不执行，开启后遵守限频间隔', async () => {
    const api = mockSupport()
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    expect(scheduleAutoUpdateCheck(100_000_000)).toBe(false)
    expect(api.checkUpdate).not.toHaveBeenCalled()

    supportPrefsStore.setPrefs({ autoCheckUpdates: true, autoCheckIntervalHours: 24 })
    expect(scheduleAutoUpdateCheck(100_000_000)).toBe(true)
    expect(scheduleAutoUpdateCheck(100_000_000 + 60_000)).toBe(false) // 24h 内限频
  })

  it('进度提醒默认关闭不查询网络；开启后仅在有新进展且灵动岛空闲时提醒', async () => {
    const api = mockSupport({
      listFeedback: vi.fn().mockResolvedValue([
        { id: 'f1', kind: 'bug', summary: 's', status: 'resolved', createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-02T00:00:00Z' },
      ]),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    const { islandManager } = await import('@/services/notificationBridge')
    islandManager.clearImmediately()
    islandManager.open({ type: 'record', content: '正在录制中', duration: 0 })

    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(api.listFeedback).not.toHaveBeenCalled()

    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(api.listFeedback).toHaveBeenCalledWith(true)
    // 录制中的业务通知不被挤掉
    expect(islandManager.getCurrent()?.content).toBe('正在录制中')
    islandManager.clearImmediately()
  })
})

describe('复核回归：跳过、稍后、24h 一次授权、手动检查不补弹', () => {
  beforeEach(() => {
    supportPrefsStore.resetForTests()
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      infoLoaded: true,
      update: null, checking: false, lastManualError: null, popoverOpen: false,
    })
  })

  it('重复检查发现新版本不会清掉用户选择的跳过；稍后在 3 天后能再次提示一次', async () => {
    const api = mockSupport({
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '1.7.0', priority: 'important' }),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })

    // 用户跳过
    useUpdateSupportStore.getState().skipVersion('1.7.0')
    await useUpdateSupportStore.getState().checkUpdate(false)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
    expect(supportPrefsStore.getState().skippedVersions).toContain('1.7.0')

    // 用户点稍后：重置已提示标记、设置 3 天后到期
    const t0 = Date.now()
    vi.spyOn(Date, 'now').mockReturnValue(t0)
    try {
      useUpdateSupportStore.getState().remindLater('1.7.0')
      expect(supportPrefsStore.getState().autoPromptedVersions).not.toContain('1.7.0')
      // 3 天内不提示
      await useUpdateSupportStore.getState().checkUpdate(false)
      expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

      // 3 天后到期 → 可再次自动提示一次
      vi.spyOn(Date, 'now').mockReturnValue(t0 + 3 * 24 * 60 * 60 * 1000 + 1000)
      useUpdateSupportStore.getState().evaluateAutoPrompt()
      expect(useUpdateSupportStore.getState().popoverOpen).toBe(true)
    } finally {
      vi.restoreAllMocks()
    }
  })

  it('自动弹层必须开启自动检查授权；关闭授权后业务忙闲切换也不能补弹', async () => {
    const api = mockSupport({
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '1.8.0', priority: 'important' }),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    // 未开启授权：后台即使拿到推荐更新也不弹
    await useUpdateSupportStore.getState().checkUpdate(false)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

    // 开启授权后手动检查：结果不触发自动弹层（由调用方 UI 处理反馈）
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })
    await useUpdateSupportStore.getState().checkUpdate(true)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

    // 未开启授权时忙闲切换 evaluateAutoPrompt 也不补弹
    supportPrefsStore.setPrefs({ autoCheckUpdates: false })
    useUpdateSupportStore.getState().evaluateAutoPrompt()
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
  })

  it('授权开启后后台自动检查每 24 小时最多一次', () => {
    const api = mockSupport()
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ autoCheckUpdates: true, autoCheckIntervalHours: 24 })
    const day0 = 10 * 24 * 60 * 60 * 1000
    expect(scheduleAutoUpdateCheck(day0)).toBe(true)
    supportPrefsStore.markAutoChecked(day0)
    expect(scheduleAutoUpdateCheck(day0 + 23 * 3600 * 1000)).toBe(false)
    expect(scheduleAutoUpdateCheck(day0 + 24 * 3600 * 1000 + 1)).toBe(true)
  })

  it('首次提交的无回复 new 记录不误报为新回复', async () => {
    const api = mockSupport({
      listFeedback: vi.fn().mockResolvedValue([
        { id: 'new-1', kind: 'bug', summary: '刚提交', status: 'new', createdAt: '2026-01-01T00:00:00Z' },
      ]),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const { islandManager } = await import('@/services/notificationBridge')
    islandManager.clearImmediately()
    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(islandManager.getCurrent()).toBeNull()
    expect(Object.keys(supportPrefsStore.getState().notifiedFeedbackMarks)).not.toContain('new-1')
  })
})

describe('最后一轮复核：updateSource 来源区分、IPC 前缀清理、busy 进度通知抑制', () => {
  beforeEach(() => {
    supportPrefsStore.resetForTests()
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      infoLoaded: true,
      update: null, updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
    })
  })

  it('手动检查的结果在关闭浮层后，即使经历忙碌→空闲切换也绝不自动补弹', async () => {
    const api = mockSupport({
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '1.9.0', priority: 'important' }),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    const { useAppStore } = await import('@/store/appStore')
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })

    await useUpdateSupportStore.getState().checkUpdate(true)
    expect(useUpdateSupportStore.getState().updateSource).toBe('manual')
    useUpdateSupportStore.getState().setPopoverOpen(true)
    useUpdateSupportStore.getState().setPopoverOpen(false)

    useAppStore.setState({ rooms: [makeRoomFixture({ room_id: 'r1', is_recording: true })] })
    useAppStore.setState({ rooms: [] })
    useUpdateSupportStore.getState().evaluateAutoPrompt()
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
  })

  it('后续检查失败（含无发布/商店未实测安全失败）清空旧版本与下载展示，并剥掉 Electron IPC 异常前缀', async () => {
    const api = mockSupport({
      checkUpdate: vi.fn()
        .mockResolvedValueOnce({ available: true, version: '1.9.5', priority: 'normal' })
        .mockRejectedValueOnce(new Error("Error invoking remote method 'support:check-update': Error: 商店暂无可确认的新版本")),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)

    await useUpdateSupportStore.getState().checkUpdate(true)
    expect(useUpdateSupportStore.getState().update?.version).toBe('1.9.5')

    const res = await useUpdateSupportStore.getState().checkUpdate(true)
    expect(res.ok).toBe(false)
    expect(useUpdateSupportStore.getState().update).toBeNull()
    expect(useUpdateSupportStore.getState().lastManualError).toBe('商店暂无可确认的新版本')
    expect(useUpdateSupportStore.getState().lastManualError).not.toContain('Error invoking')
    expect(useUpdateSupportStore.getState().lastManualError).not.toContain('Error:')
  })

  it('反馈进度提醒在录制/导出/分析忙碌时不发灵动岛，恢复空闲后才提示', async () => {
    const api = mockSupport({
      listFeedback: vi.fn().mockResolvedValue([
        { id: 'f-busy', kind: 'bug', summary: 's', status: 'processing', createdAt: '2026-01-01T00:00:00Z', reply: '正在处理', updatedAt: '2026-01-03T00:00:00Z' },
      ]),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const { islandManager } = await import('@/services/notificationBridge')
    const { useAppStore } = await import('@/store/appStore')
    islandManager.clearImmediately()
    useAppStore.setState({ rooms: [makeRoomFixture({ room_id: 'r1', is_recording: true })] })

    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(islandManager.getCurrent()).toBeNull()
    // 忙碌时不应消费 notifiedFeedbackMarks
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['f-busy']).toBeUndefined()

    useAppStore.setState({ rooms: [] })
    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(islandManager.getCurrent()?.content).toContain('1 条反馈进度更新')
    islandManager.clearImmediately()
  })
})

describe('Gemini Helium 复审：4h 持久化限频、真实已读判定、补提示不吞标记', () => {
  const makeItem = (id: string, extra: Partial<import('@/types').FeedbackItem> = {}): import('@/types').FeedbackItem => ({
    id, kind: 'bug', summary: `s-${id}`, status: 'processing',
    createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-03T00:00:00Z', reply: `reply-${id}`,
    ...extra,
  })

  beforeEach(async () => {
    supportPrefsStore.resetForTests()
    localStorage.clear()
    supportPrefsStore.resetForTests()
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      infoLoaded: true,
      update: null, updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
    })
    useAppStore.setState({ rooms: [], clips: [], continuousAnalysisStatus: null, settingsDrawerOpen: false })
    const { islandManager } = await import('@/services/notificationBridge')
    islandManager.clearImmediately()
  })

  afterEach(async () => {
    const { islandManager } = await import('@/services/notificationBridge')
    islandManager.clearImmediately()
  })

  it('授权关闭或服务未配置时绝不调用 listFeedback(true) 联网', async () => {
    const api = mockSupport()
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)

    // 授权关闭
    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(api.listFeedback).not.toHaveBeenCalledWith(true)

    // 授权开启但服务未配置
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    api.getInfo = vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: false })
    useUpdateSupportStore.setState({ info: { version: '1.6.1', channel: 'standalone', configured: false }, infoLoaded: true })
    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(api.listFeedback).not.toHaveBeenCalledWith(true)
  })

  it('4h 限频时间戳持久化到白名单 state（含重启加载恢复），跨重启不重复联网；手动刷新不经限频', async () => {
    const api = mockSupport({ listFeedback: vi.fn().mockResolvedValue([makeItem('i1')]) })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const t0 = 5 * 24 * 60 * 60 * 1000
    vi.spyOn(Date, 'now').mockReturnValue(t0)
    try {
      await useUpdateSupportStore.getState().syncFeedbackProgress(false)
      expect(api.listFeedback).toHaveBeenCalledWith(true)
      const trueCallsAfterFirst = countListFeedbackNetworkCalls(api)
      expect(trueCallsAfterFirst).toBe(1)

      // 模拟应用重启：从 localStorage 重新加载持久化 state（重启后跨会话限频仍生效）
      const { loadInitialSupportState, SUPPORT_STATE_KEY } = await import('@/services/supportPrefs')
      const raw = JSON.parse(localStorage.getItem(SUPPORT_STATE_KEY) || '{}')
      expect(raw.lastProgressQueryAt).toBe(t0)
      const reloaded = loadInitialSupportState()
      expect(reloaded.lastProgressQueryAt).toBe(t0)
      expect(raw.feedbackItems).toBeUndefined()

      // 3 小时后再次自动同步：不再 listFeedback(true)
      vi.spyOn(Date, 'now').mockReturnValue(t0 + 3 * 3600 * 1000)
      // 内存已无独立限频时间戳，限频完全依赖持久化 lastProgressQueryAt
      await useUpdateSupportStore.getState().syncFeedbackProgress(false)
      const trueCallsAfter3h = countListFeedbackNetworkCalls(api)
      expect(trueCallsAfter3h).toBe(1)
      // 但共享 feedbackItems 通过本地 listFeedback(false) 更新
      expect(api.listFeedback).toHaveBeenCalledWith(false)

      // 用户手动刷新（FeedbackModal 直接调 listFeedback(true)）不经过限频
      await api.listFeedback(true)
      const trueCallsManual = countListFeedbackNetworkCalls(api)
      expect(trueCallsManual).toBe(2)
    } finally {
      vi.restoreAllMocks()
    }
  })

  it('并发 syncFeedbackProgress 去重只发一次网络查询；查询返回更新内存 feedbackItems 但绝不持久化摘要/回复', async () => {
    let resolveFetch: ((v: import('@/types').FeedbackItem[]) => void) | null = null
    const api = mockSupport({
      listFeedback: vi.fn((refresh: boolean) => refresh
        ? new Promise<import('@/types').FeedbackItem[]>((r) => { resolveFetch = r })
        : Promise.resolve([])),
    })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })

    const p1 = useUpdateSupportStore.getState().syncFeedbackProgress(true)
    const p2 = useUpdateSupportStore.getState().syncFeedbackProgress(true)
    await new Promise((r) => setTimeout(r, 10))
    const netCalls = vi.mocked(api.listFeedback).mock.calls.filter((args) => args[0] === true)
    expect(netCalls).toHaveLength(1)

    await act_resolve(resolveFetch, [makeItem('m1', { summary: '超私密摘要', reply: '私密回复' })])
    await Promise.all([p1, p2])
    expect(supportPrefsStore.getState().feedbackItems[0]?.id).toBe('m1')
    expect(localStorage.getItem(SUPPORT_STATE_KEY) || '').not.toContain('超私密摘要')
    expect(localStorage.getItem(SUPPORT_STATE_KEY) || '').not.toContain('私密回复')
  })

  it('真实 readFeedbackMarks：已读的新进展不提醒；忙碌/业务通知占用不吞 notifiedFeedbackMarks，解除后不额外联网补提示；关闭授权即停', async () => {
    const items = [
      makeItem('alreadyRead'), // 已被用户读过的回复 → 永不提醒
      makeItem('freshNew'),    // 真正的新回复 → 应提醒
    ]
    const api = mockSupport({ listFeedback: vi.fn().mockResolvedValue(items) })
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    supportPrefsStore.markFeedbackRead([{ id: 'alreadyRead', mark: '2026-01-03T00:00:00Z' }])

    const { islandManager } = await import('@/services/notificationBridge')
    // 1. 业务通知占用灵动岛（error 类型）→ 不发提示、不吞 notifiedFeedbackMarks、不写重复网络
    islandManager.clearImmediately()
    islandManager.open({ type: 'error', content: '导出失败业务通知', duration: 0 })
    useAppStore.setState({ rooms: [] })

    await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    expect(islandManager.getCurrent()?.content).toBe('导出失败业务通知')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['freshNew']).toBeUndefined()

    // 业务通知结束后调用 flushPendingFeedbackNotice → 用缓存补提示，不再调用 listFeedback(true)
    islandManager.clearImmediately()
    const netBeforeFlush = countListFeedbackNetworkCalls(api)
    useUpdateSupportStore.getState().flushPendingFeedbackNotice()
    expect(islandManager.getCurrent()?.content).toContain('1 条反馈进度更新')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['freshNew']).toBeDefined()
    expect(countListFeedbackNetworkCalls(api)).toBe(netBeforeFlush)

    // 2. 忙碌时同样不弹不吞标记，且关闭授权后不弹
    islandManager.clearImmediately()
    supportPrefsStore.setState({ feedbackItems: [makeItem('busyOne')] })
    useAppStore.setState({ rooms: [makeRoomFixture({ room_id: 'r1', is_recording: true })] })
    useUpdateSupportStore.getState().flushPendingFeedbackNotice()
    expect(islandManager.getCurrent()).toBeNull()
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['busyOne']).toBeUndefined()

    useAppStore.setState({ rooms: [] })
    supportPrefsStore.setPrefs({ progressNotifyEnabled: false })
    useUpdateSupportStore.getState().flushPendingFeedbackNotice()
    expect(islandManager.getCurrent()).toBeNull()
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['busyOne']).toBeUndefined()
  })

  it('反馈自动补弹在设置 Modal 打开时不触发也不消耗 autoPromptedVersions', async () => {
    const api = mockSupport()
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })
    useAppStore.setState({ settingsDrawerOpen: true })
    useUpdateSupportStore.setState({
      update: { available: true, version: '9.9.9', priority: 'important' },
      updateSource: 'auto',
      popoverOpen: false,
    })
    useUpdateSupportStore.getState().evaluateAutoPrompt()
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
    expect(supportPrefsStore.getState().autoPromptedVersions).not.toContain('9.9.9')
  })
})

async function act_resolve<T>(resolver: ((v: T) => void) | null, value: T) {
  resolver?.(value)
}

function countListFeedbackNetworkCalls(api: SupportAPI): number {
  return vi.mocked(api.listFeedback).mock.calls.filter((args) => args[0] === true).length
}

describe('info 通知队列完全释放后才发反馈进度提示', () => {
  it('已有普通 info 提示在前时 flush 不提前发出也不消费 notifiedFeedbackMarks，控制器在 info 全部释放后自动补提示', async () => {
    const { useAppStore } = await import('@/store/appStore')
    const { islandManager } = await import('@/services/notificationBridge')
    const { render, cleanup } = await import('@testing-library/react')
    const { UpdateSupportController } = await import('@/components/Support/UpdateCenter')
    const { createElement } = await import('react')

    supportPrefsStore.resetForTests()
    islandManager.clearImmediately()
    useAppStore.setState({ settingsDrawerOpen: false, rooms: [], clips: [], continuousAnalysisStatus: null })
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    supportPrefsStore.setFeedbackItems([{
      id: 'info-q-item', kind: 'bug', summary: 's', status: 'processing',
      createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-02T00:00:00Z', reply: 'r',
    }])

    // 先放置两条业务/普通 info 通知（当前一条 + 队列一条），再挂载控制器（避免挂载时无人占用灵动岛而直接弹）
    islandManager.open({ key: 'biz-info-1', type: 'info', content: '普通提示1', duration: 0 })
    islandManager.open({ key: 'biz-info-2', type: 'info', content: '普通提示2', duration: 0 })
    render(createElement(UpdateSupportController))

    // 直接触发一次 flush：灵动岛当前有通知/队列非空，不能发出也不能消费标记
    useUpdateSupportStore.getState().flushPendingFeedbackNotice()
    expect(islandManager.getCurrent()?.content).toBe('普通提示1')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['info-q-item']).toBeUndefined()

    // 释放第一条 → 弹出第二条普通提示，反馈提醒仍不抢占
    act(() => { islandManager.dismiss() })
    await act(async () => { await new Promise((r) => setTimeout(r, 350)) })
    expect(islandManager.getCurrent()?.content).toBe('普通提示2')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['info-q-item']).toBeUndefined()

    // 释放第二条 → 灵动岛完全空闲后由控制器订阅自动补提示
    act(() => { islandManager.dismiss() })
    await act(async () => { await new Promise((r) => setTimeout(r, 350)) })
    expect(islandManager.getCurrent()?.content).toContain('反馈进度更新')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['info-q-item']).toBeDefined()

    islandManager.clearImmediately()
    cleanup()
  })
})

describe('独立版应用内下载更新：进度订阅、脱敏与忙碌安装门禁', () => {
  const makeState = (overrides: Partial<import('@/types').UpdateDownloadState> = {}): import('@/types').UpdateDownloadState => ({
    phase: 'downloading',
    receivedBytes: 1024 * 1024,
    totalBytes: 260 * 1024 * 1024,
    percent: 0.4,
    bytesPerSecond: 8.5 * 1024 * 1024,
    ...overrides,
  })

  function stubInAppSupport(overrides: Partial<SupportAPI> = {}): SupportAPI {
    const api = mockSupport({
      getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true, inAppUpdateSupported: true }),
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '1.8.0', canInAppUpdate: true, installerSize: 260 * 1024 * 1024 }),
      startUpdateDownload: vi.fn().mockResolvedValue(makeState()),
      cancelUpdateDownload: vi.fn().mockResolvedValue(undefined),
      installDownloadedUpdate: vi.fn().mockResolvedValue(undefined),
      getUpdateDownloadState: vi.fn().mockResolvedValue(makeState({ phase: 'verifying', percent: null, bytesPerSecond: null })),
      onUpdateDownloadProgress: vi.fn(() => vi.fn()),
      ...overrides,
    })
    stubElectronApi({
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    })
    return api
  }

  beforeEach(() => {
    supportPrefsStore.resetForTests()
    unstubElectronApi()
    useAppStore.setState({ rooms: [], clips: [], continuousAnalysisStatus: null })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true, inAppUpdateSupported: true },
      infoLoaded: true,
      update: { available: true, version: '1.8.0', canInAppUpdate: true, installerSize: 260 * 1024 * 1024 },
      updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
      downloadState: null,
    })
  })

  afterEach(() => {
    unstubElectronApi()
    useAppStore.setState({ rooms: [], clips: [], continuousAnalysisStatus: null })
  })

  it('bindDownloadProgress 订阅进度推送并读取一次当前状态，卸载时调用清理函数', async () => {
    let push: ((state: import('@/types').UpdateDownloadState) => void) | null = null
    const unsub = vi.fn()
    const api = stubInAppSupport({
      onUpdateDownloadProgress: vi.fn((cb) => { push = cb; return unsub }),
      getUpdateDownloadState: vi.fn().mockResolvedValue(makeState({ phase: 'ready', percent: 100, bytesPerSecond: null })),
    })
    const cleanup = useUpdateSupportStore.getState().bindDownloadProgress()
    expect(api.onUpdateDownloadProgress).toHaveBeenCalledTimes(1)
    expect(api.getUpdateDownloadState).toHaveBeenCalledTimes(1)
    await act(async () => { await Promise.resolve() })
    expect(useUpdateSupportStore.getState().downloadState?.phase).toBe('ready')

    act(() => { push?.(makeState({ phase: 'verifying', percent: null, bytesPerSecond: null })) })
    expect(useUpdateSupportStore.getState().downloadState?.phase).toBe('verifying')
    act(() => { push?.(makeState({ phase: 'downloading', percent: 55.5 })) })
    expect(useUpdateSupportStore.getState().downloadState?.percent).toBe(55.5)

    cleanup()
    expect(unsub).toHaveBeenCalledTimes(1)
    expect(api.onUpdateDownloadProgress).toHaveBeenCalledTimes(1)
  })

  it('桥接缺少进度推送方法时 bindDownloadProgress 返回安全空清理', () => {
    stubInAppSupport({ onUpdateDownloadProgress: undefined, getUpdateDownloadState: undefined })
    const cleanup = useUpdateSupportStore.getState().bindDownloadProgress()
    expect(() => cleanup()).not.toThrow()
    expect(useUpdateSupportStore.getState().downloadState).toBeNull()
  })

  it('checkUpdate 开始时重置旧下载进度，避免残留旧版本进度', async () => {
    useUpdateSupportStore.setState({ downloadState: makeState({ phase: 'ready', percent: 100 }) })
    stubInAppSupport({
      checkUpdate: vi.fn().mockResolvedValue({ available: false }),
    })
    // 新检查一开始即清空；即便新结果无更新也不残留 ready
    const p = useUpdateSupportStore.getState().checkUpdate(true)
    expect(useUpdateSupportStore.getState().downloadState).toBeNull()
    await p
    expect(useUpdateSupportStore.getState().downloadState).toBeNull()
  })

  it('startInAppDownload 成功写回状态；异常经 friendlyBridgeError 脱敏并写入 error 阶段', async () => {
    const api = stubInAppSupport({
      startUpdateDownload: vi.fn()
        .mockResolvedValueOnce(makeState({ phase: 'downloading', percent: 12.3 }))
        .mockRejectedValueOnce(new Error("Error invoking remote method 'support:start-update-download': Error: 下载失败 https://cdn.example.com/x.exe?token=abcdefghijklmnopqrstuvwxyz0123456789")),
    })
    const ok = await useUpdateSupportStore.getState().startInAppDownload()
    expect(ok).toEqual({ ok: true })
    expect(useUpdateSupportStore.getState().downloadState?.percent).toBe(12.3)

    const bad = await useUpdateSupportStore.getState().startInAppDownload()
    expect(bad.ok).toBe(false)
    expect(bad.error).not.toContain('Error invoking remote method')
    expect(bad.error).not.toContain('https://')
    expect(bad.error).not.toContain('abcdefghijklmnopqrstuvwxyz0123456789')
    expect(bad.error).toContain('下载失败')
    const state = useUpdateSupportStore.getState().downloadState
    expect(state?.phase).toBe('error')
    expect(state?.error).toBe(bad.error)
    expect(api.startUpdateDownload).toHaveBeenCalledTimes(2)
  })

  it('cancelInAppDownload 调用桥接取消方法', async () => {
    const api = stubInAppSupport()
    await useUpdateSupportStore.getState().cancelInAppDownload()
    expect(api.cancelUpdateDownload).toHaveBeenCalledTimes(1)
  })

  it('installDownloadedUpdate 在录制/导出/AI 分析/收尾时一律阻止安装并给出对应提示，绝不调用安装桥接', async () => {
    const api = stubInAppSupport()
    const { makeRoomFixture } = await import('@/components/Support/supportTestFixtures')

    useAppStore.setState({ rooms: [makeRoomFixture({ room_id: 'r1', is_recording: true })] })
    expect(await useUpdateSupportStore.getState().installDownloadedUpdate()).toEqual({
      ok: false, error: '当前正在录制，请先停止录制后再安装更新',
    })
    expect(api.installDownloadedUpdate).not.toHaveBeenCalled()

    useAppStore.setState({ rooms: [], clips: [{ start: 0, end: 1, label: 'c', export_status: 'exporting' }] })
    expect(await useUpdateSupportStore.getState().installDownloadedUpdate()).toEqual({
      ok: false, error: '当前正在导出切片，请等待导出完成后再安装更新',
    })
    expect(api.installDownloadedUpdate).not.toHaveBeenCalled()

    useAppStore.setState({ clips: [], continuousAnalysisStatus: { running: true, phase: 'running' } })
    expect(await useUpdateSupportStore.getState().installDownloadedUpdate()).toEqual({
      ok: false, error: '当前正在进行 AI 分析，请等待完成后再安装更新',
    })
    expect(api.installDownloadedUpdate).not.toHaveBeenCalled()

    useAppStore.setState({ continuousAnalysisStatus: { running: true, phase: 'finalizing' } })
    expect(await useUpdateSupportStore.getState().installDownloadedUpdate()).toEqual({
      ok: false, error: '当前正在进行 AI 分析，请等待完成后再安装更新',
    })
    expect(api.installDownloadedUpdate).not.toHaveBeenCalled()
  })

  it('空闲时安装调用桥接；安装失败脱敏并写回 error 状态', async () => {
    const api = stubInAppSupport({
      installDownloadedUpdate: vi.fn()
        .mockResolvedValueOnce(undefined)
        .mockRejectedValueOnce(new Error("Error invoking remote method 'support:install-downloaded-update': Error: 安装失败 C:\\Users\\Admin\\secret.exe")),
    })
    expect(await useUpdateSupportStore.getState().installDownloadedUpdate()).toEqual({ ok: true })
    expect(api.installDownloadedUpdate).toHaveBeenCalledTimes(1)
    expect(useUpdateSupportStore.getState().downloadState?.phase).toBe('installing')

    const bad = await useUpdateSupportStore.getState().installDownloadedUpdate()
    expect(bad.ok).toBe(false)
    expect(bad.error).toContain('安装失败')
    expect(bad.error).not.toContain('Error invoking')
    expect(bad.error).not.toContain('C:\\Users')
    expect(useUpdateSupportStore.getState().downloadState?.phase).toBe('error')
    expect(useUpdateSupportStore.getState().downloadState?.error).toBe(bad.error)
  })
})
