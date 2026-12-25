/// <reference types="@testing-library/jest-dom/vitest" />
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { App as AntdApp, Modal } from 'antd'
import { MemoryRouter } from 'react-router-dom'
import { HelpFeedbackSection } from '@/pages/Settings/AboutSupportRows'
import AboutSupportRows from '@/pages/Settings/AboutSupportRows'
import { VersionBadgeWithPopover } from './UpdateCenter'
import FeedbackModal from './FeedbackModal'
import { useUpdateSupportStore } from '@/store/updateSupportStore'
import { supportPrefsStore } from '@/services/supportPrefs'
import { openSettingsSection } from '@/services/supportUiBus'
import { useAppStore } from '@/store/appStore'
import { setLocale } from '@/i18n'
import type { ElectronAPI, SupportAPI } from '@/types'
import { stubElectronApi, unstubElectronApi, makeUpdateDownloadState } from './supportTestFixtures'

function makeBaseElectronApi(): ElectronAPI {
  return {
    getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
    getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
    maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
    selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
  }
}

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({ send: vi.fn(), reconnect: vi.fn(), restartBackend: vi.fn(), isConnected: false, on: () => () => {} }),
}))
vi.mock('@/pages/Settings', () => ({
  default: () => <div id="about">关于与更新面板</div>,
}))

function installApi(overrides: Partial<SupportAPI> = {}): SupportAPI {
  const api: SupportAPI = {
    getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true }),
    checkUpdate: vi.fn().mockResolvedValue({
      available: true, version: '1.8.0', priority: 'important',
      title: '重要稳定性修复', highlights: ['修复录制中断问题', '优化多房间对齐'],
    }),
    openUpdate: vi.fn().mockResolvedValue(undefined),
    previewLogs: vi.fn().mockResolvedValue(''),
    submitFeedback: vi.fn().mockResolvedValue({ id: 'x' }),
    listFeedback: vi.fn().mockResolvedValue([]),
    ...overrides,
  }
  const base = makeBaseElectronApi()
  stubElectronApi({ ...base, support: api })
  return api
}

function Host({ openFeedback = false }: { openFeedback?: boolean }) {
  const settingsOpen = useAppStore((s) => s.settingsDrawerOpen)
  return (
    <AntdApp>
      <VersionBadgeWithPopover />
      <Modal open={settingsOpen} title="系统全局设置" width={920} footer={null} zIndex={1000}>
        <AboutSupportRows />
      </Modal>
      {openFeedback && <FeedbackModal />}
    </AntdApp>
  )
}

describe('设置内「检查更新」内联展示（不打开被设置遮罩挡住的顶栏浮层）', () => {
  beforeEach(() => {
    setLocale('zh-CN')
    localStorage.clear()
    supportPrefsStore.resetForTests()
    useAppStore.setState({ settingsDrawerOpen: false, rooms: [], clips: [], continuousAnalysisStatus: null })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      update: null, updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
    })
  })

  afterEach(() => {
    cleanup()
    unstubElectronApi()
  })

  function clickInlineCheckButton() {
    // 只查 SettingsRow 内的「检查更新」按钮（避免 header 检查更新干扰）
    const btn = document.querySelector('.ant-modal-wrap:not([style*="display: none"]) button.ant-btn-default') as HTMLButtonElement
    const candidates = Array.from(document.querySelectorAll('.ant-modal-wrap button')).filter((b) => b.textContent?.replace(/\s+/g, '') === '检查更新')
    void btn
    return (candidates[0] as HTMLButtonElement)
  }

  it('设置打开时点检查更新：内联卡片显示当前/新版本、重要橙色标签、要点、跳过、稍后、下载，顶栏 popoverOpen 保持 false', async () => {
    const api = installApi()
    render(
      <MemoryRouter>
        <Host />
      </MemoryRouter>,
    )
    act(() => { useAppStore.getState().setSettingsDrawerOpen(true) })
    await screen.findByText('安装渠道')

    fireEvent.click(clickInlineCheckButton())
    await screen.findByTestId('settings-inline-update-card')

    // 顶栏浮层绝不被强开
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
    expect(screen.queryByRole('dialog', { name: '版本与更新' })).toBeNull()

    const card = screen.getByTestId('settings-inline-update-card')
    expect(card.textContent).toContain('v1.8.0')
    expect(card.textContent).toContain('修复录制中断问题')
    expect(card.textContent).toContain('优化多房间对齐')
    expect(card.textContent).toContain('重要更新')
    expect(card.querySelector('.ant-tag-orange')).not.toBeNull()

    // 下载/打开入口直接可用，不走顶栏浮层
    const downloadBtn = card.querySelector('button[aria-label="前往下载"]') as HTMLButtonElement
    expect(downloadBtn).not.toBeNull()
    fireEvent.click(downloadBtn)
    await waitFor(() => expect(api.openUpdate).toHaveBeenCalledWith())
  })

  it('设置内跳过与稍后生效到偏好存储且不弹顶栏浮层；设置内手动失败内联报错', async () => {
    installApi({
      checkUpdate: vi.fn()
        .mockResolvedValueOnce({ available: true, version: '1.8.1', priority: 'recommended', highlights: [] })
        .mockResolvedValueOnce({ available: true, version: '1.8.2', priority: 'recommended', highlights: [] })
        .mockRejectedValueOnce(new Error("Error invoking remote method 'support:check-update': Error: 商店未确认发布")),
    })
    render(<MemoryRouter><Host /></MemoryRouter>)
    act(() => { useAppStore.getState().setSettingsDrawerOpen(true) })
    await screen.findByText('安装渠道')

    // 第一次发现更新 → 点跳过此版本
    fireEvent.click(clickInlineCheckButton())
    await screen.findByTestId('settings-inline-update-card')
    fireEvent.click(document.querySelector('.ant-modal-wrap button[aria-label="跳过此版本"]') as HTMLElement)
    expect(supportPrefsStore.getState().skippedVersions).toContain('1.8.1')
    expect(screen.queryByTestId('settings-inline-update-card')).toBeNull()
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

    // 第二次发现更新 → 点稍后提醒
    fireEvent.click(clickInlineCheckButton())
    await screen.findByTestId('settings-inline-update-card')
    fireEvent.click(document.querySelector('.ant-modal-wrap button[aria-label="稍后提醒"]') as HTMLElement)
    expect(supportPrefsStore.getState().remindLaterUntil['1.8.2']).toBeGreaterThan(0)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

    // 第三次手动失败：错误内联显示，剥掉 IPC 前缀，不开顶栏浮层
    fireEvent.click(clickInlineCheckButton())
    await screen.findByText('商店未确认发布')
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
  })

  it('设置关闭时不会突然补弹被遮挡期间的结果；关闭后左上角原浮层手动点开仍可用', async () => {
    installApi({
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '2.0.0', priority: 'important', title: '大版本' }),
    })
    // 开启自动授权并预置一条后台自动结果
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })
    useUpdateSupportStore.setState({
      update: { available: true, version: '1.9.0', priority: 'important', title: '后台发现' },
      updateSource: 'auto',
      popoverOpen: false,
    })
    render(<MemoryRouter><Host /></MemoryRouter>)
    act(() => { useAppStore.getState().setSettingsDrawerOpen(true) })
    await screen.findByText('安装渠道')

    // 设置内手动检查结果为 2.0.0（source=manual）
    fireEvent.click(clickInlineCheckButton())
    await screen.findByText('发现新版本 v2.0.0')
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)

    // 关闭设置 Modal
    act(() => { useAppStore.getState().setSettingsDrawerOpen(false) })
    await waitFor(() => expect(useUpdateSupportStore.getState().popoverOpen).toBe(false))

    // 用户主动点击左上角版本标签 → 顶栏原浮层正常打开
    fireEvent.click(document.querySelector('button[aria-label="版本与更新"]') as HTMLElement)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(true)
    await waitFor(() => { const pop = screen.getByRole('dialog', { name: '版本与更新' }); expect(pop.textContent).toContain('大版本') })
    // 注意 store update 此时已被设置内手动检查更新为 2.0.0（内容共享不漂移，如实显示 2.0.0）
  })

  it('帮助与反馈的隐私说明不再出现「绝不附带」绝对措辞，并提示本地自动脱敏仍可能有遗漏', async () => {
    installApi()
    render(<HelpFeedbackSection />)
    await waitFor(() => expect(document.body.textContent).toContain('本地自动脱敏仍可能有遗漏'))
    expect(document.body.textContent).not.toContain('绝不附带')
    // 旧的「反馈连接问题」按钮也已移除
    expect(Array.from(document.querySelectorAll('button')).some((b) => b.textContent?.includes('反馈连接问题'))).toBe(false)
    void openSettingsSection
    void HelpFeedbackSection
  })
})

describe('跳过/稍后在顶栏与设置内行为一致', () => {
  afterEach(() => {
    cleanup()
    unstubElectronApi()
  })

  it('顶栏点跳过/稍后也会清空当前 update 展示并关闭浮层，与设置内共用同一 store 方法，手动可再次检查', async () => {
    supportPrefsStore.resetForTests()
    localStorage.clear()
    useUpdateSupportStore.setState({ popoverOpen: false, update: null, lastManualError: null })
    const api = installApi({
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '3.1.0', priority: 'recommended', title: '一致测试' }),
    })
    render(<AntdApp><VersionBadgeWithPopover /></AntdApp>)

    // 第一次打开浮层手动检查 → 展示新版本卡片
    fireEvent.click(document.querySelector('button[aria-label="版本与更新"]') as HTMLElement)
    await act(async () => { await useUpdateSupportStore.getState().checkUpdate(true) })
    expect(screen.queryByText('一致测试')).not.toBeNull()

    // 顶栏点跳过此版本 → 写入跳过偏好、update 清空、浮层关闭（与设置内 handleSkip 完全同一入口）
    fireEvent.click(document.querySelector('button[aria-label="跳过此版本"]') as HTMLElement)
    expect(supportPrefsStore.getState().skippedVersions).toContain('3.1.0')
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
    expect(useUpdateSupportStore.getState().update).toBeNull()

    // 手动再次检查（跳过限制不阻手动）→ 展示 → 顶栏点稍后提醒
    fireEvent.click(document.querySelector('button[aria-label="版本与更新"]') as HTMLElement)
    await act(async () => { await useUpdateSupportStore.getState().checkUpdate(true) })
    expect(screen.queryByText('一致测试')).not.toBeNull()
    fireEvent.click(document.querySelector('button[aria-label="稍后提醒"]') as HTMLElement)
    expect(useUpdateSupportStore.getState().popoverOpen).toBe(false)
    expect(useUpdateSupportStore.getState().update).toBeNull()
    expect(supportPrefsStore.getState().remindLaterUntil['3.1.0']).toBeGreaterThan(0)

    // 设置内 handleSkip / handleRemindLater 调用的也是同一 store.skipVersion / remindLater：
    // 直接核对两端的底层方法引用行为一致
    const { skipVersion, remindLater } = useUpdateSupportStore.getState()
    skipVersion('3.1.0')
    expect(supportPrefsStore.getState().skippedVersions).toContain('3.1.0')
    remindLater('3.1.0')
    expect(supportPrefsStore.getState().skippedVersions).not.toContain('3.1.0')
    expect(useUpdateSupportStore.getState().update).toBeNull()

    // 手动再次检查仍可获取更新用于内联卡片
    const res = await useUpdateSupportStore.getState().checkUpdate(true)
    expect(res.available).toBe(true)
    expect(useUpdateSupportStore.getState().update?.version).toBe('3.1.0')
    expect(api.checkUpdate).toHaveBeenCalledTimes(3)
  })
})

describe('设置页与顶栏共享的应用内下载更新体验', () => {
  const MB = 1024 * 1024

  function installInAppApi(overrides: Partial<SupportAPI> = {}): SupportAPI {
    const api: SupportAPI = {
      getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true, inAppUpdateSupported: true }),
      checkUpdate: vi.fn().mockResolvedValue({ available: true, version: '1.8.0', canInAppUpdate: true, installerSize: 260.5 * MB }),
      openUpdate: vi.fn().mockResolvedValue(undefined),
      previewLogs: vi.fn().mockResolvedValue(''),
      submitFeedback: vi.fn().mockResolvedValue({ id: 'x' }),
      listFeedback: vi.fn().mockResolvedValue([]),
      startUpdateDownload: vi.fn().mockResolvedValue(makeUpdateDownloadState({ phase: 'downloading', percent: 1, totalBytes: 260.5 * MB })),
      cancelUpdateDownload: vi.fn().mockResolvedValue(undefined),
      installDownloadedUpdate: vi.fn().mockResolvedValue(undefined),
      getUpdateDownloadState: vi.fn().mockResolvedValue(makeUpdateDownloadState({ phase: 'idle' })),
      onUpdateDownloadProgress: vi.fn(() => () => {}),
      ...overrides,
    }
    stubElectronApi({ ...makeBaseElectronApi(), support: api })
    return api
  }

  beforeEach(() => {
    setLocale('zh-CN')
    localStorage.clear()
    supportPrefsStore.resetForTests()
    useAppStore.setState({ settingsDrawerOpen: false, rooms: [], clips: [], continuousAnalysisStatus: null })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true, inAppUpdateSupported: true },
      update: { available: true, version: '1.8.0', canInAppUpdate: true, installerSize: 260.5 * MB },
      updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
      downloadState: null,
    })
  })

  afterEach(() => {
    cleanup()
    unstubElectronApi()
    useAppStore.setState({ settingsDrawerOpen: false, rooms: [], clips: [], continuousAnalysisStatus: null })
  })

  function renderSettingsCard() {
    render(<MemoryRouter><Host /></MemoryRouter>)
    act(() => { useAppStore.getState().setSettingsDrawerOpen(true) })
    return screen.findByTestId('settings-inline-update-card')
  }

  it('独立版说明文案更新，内联卡片显示「立即下载更新」+ 大小 + 「浏览器打开下载页」，点击调用桥接', async () => {
    const api = installInAppApi()
    const card = await renderSettingsCard()
    expect(document.body.textContent).toContain('独立安装包版（支持应用内下载校验升级，也可通过官网下载页获取安装包）')
    expect(document.body.textContent).toContain('支持应用内下载校验升级，也可通过官网下载页获取安装包')
    expect(card.querySelector('button[aria-label="立即下载更新"]')).not.toBeNull()
    expect(card.textContent).toContain('260.5 MB')
    expect(card.querySelector('button[aria-label="浏览器打开下载页"]')).not.toBeNull()
    expect(card.querySelector('button[aria-label="前往下载"]')).toBeNull()

    fireEvent.click(card.querySelector('button[aria-label="立即下载更新"]') as HTMLElement)
    await waitFor(() => expect(api.startUpdateDownload).toHaveBeenCalledTimes(1))
    fireEvent.click(card.querySelector('button[aria-label="浏览器打开下载页"]') as HTMLElement)
    await waitFor(() => expect(api.openUpdate).toHaveBeenCalledTimes(1))
  })

  it('进度推送同时同步设置内联卡片与顶栏浮层（下载中、校验中、可安装）', async () => {
    let push: ((state: import('@/types').UpdateDownloadState) => void) | null = null
    installInAppApi({
      onUpdateDownloadProgress: vi.fn((cb) => { push = cb; return () => {} }),
    })
    const cleanupBinding = useUpdateSupportStore.getState().bindDownloadProgress()
    const card = await renderSettingsCard()
    // 同时打开顶栏浮层，校验两处展示共享同一份 downloadState
    act(() => { useUpdateSupportStore.setState({ popoverOpen: true }) })
    const pop = screen.getByRole('dialog', { name: '版本与更新' })

    act(() => {
      push?.(makeUpdateDownloadState({
        phase: 'downloading', receivedBytes: 85.2 * MB, totalBytes: 260.5 * MB,
        percent: 32.7, bytesPerSecond: 512 * 1024,
      }))
    })
    expect(card.textContent).toContain('85.2 MB / 260.5 MB')
    expect(card.textContent).toContain('512 KB/s')
    expect(pop.textContent).toContain('85.2 MB / 260.5 MB')
    expect(pop.textContent).toContain('512 KB/s')
    expect(card.querySelector('button[aria-label="取消下载"]')).not.toBeNull()
    expect(pop.querySelector('button[aria-label="取消下载"]')).not.toBeNull()

    act(() => { push?.(makeUpdateDownloadState({ phase: 'verifying', percent: 100, bytesPerSecond: null })) })
    expect(card.textContent).toContain('正在校验安装包完整性 (SHA-256)...')
    expect(pop.textContent).toContain('正在校验安装包完整性 (SHA-256)...')

    act(() => { push?.(makeUpdateDownloadState({ phase: 'ready', percent: 100, bytesPerSecond: null })) })
    expect(card.querySelector('button[aria-label="立即安装并重启"]')).not.toBeNull()
    expect(pop.querySelector('button[aria-label="立即安装并重启"]')).not.toBeNull()
    cleanupBinding()
  })

  it('设置内联卡片在导出中点击「立即安装并重启」被阻止并提示，空闲后可安装', async () => {
    const api = installInAppApi()
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({ phase: 'ready', percent: 100, bytesPerSecond: null }),
    })
    useAppStore.setState({ clips: [{ start: 0, end: 1, label: 'c', export_status: 'queued' }] })
    const card = await renderSettingsCard()
    const installBtn = card.querySelector('button[aria-label="立即安装并重启"]') as HTMLElement
    fireEvent.click(installBtn)
    await waitFor(() => expect(card.textContent).toContain('当前正在导出切片，请等待导出完成后再安装更新'))
    expect(api.installDownloadedUpdate).not.toHaveBeenCalled()

    act(() => { useAppStore.setState({ clips: [] }) })
    fireEvent.click(installBtn)
    await waitFor(() => expect(api.installDownloadedUpdate).toHaveBeenCalledTimes(1))
  })

  it('设置内联卡片出错时展示脱敏错误并可「重试下载」；校验中/安装中按钮禁用', async () => {
    const api = installInAppApi({
      startUpdateDownload: vi.fn().mockResolvedValue(makeUpdateDownloadState({ phase: 'idle' })),
    })
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({ phase: 'error', percent: null, bytesPerSecond: null, error: '下载失败 [url] [redacted]' }),
    })
    const card = await renderSettingsCard()
    expect(card.querySelector('[role="alert"]')?.textContent).toContain('下载失败 [url] [redacted]')
    fireEvent.click(card.querySelector('button[aria-label="重试下载"]') as HTMLElement)
    await waitFor(() => expect(api.startUpdateDownload).toHaveBeenCalledTimes(1))

    act(() => {
      useUpdateSupportStore.setState({
        downloadState: makeUpdateDownloadState({ phase: 'verifying', percent: 100, bytesPerSecond: null }),
      })
    })
    expect(card.querySelector('button[aria-label="正在校验安装包完整性 (SHA-256)..."]')).toBeDisabled()
    act(() => {
      useUpdateSupportStore.setState({
        downloadState: makeUpdateDownloadState({ phase: 'installing', percent: 100, bytesPerSecond: null }),
      })
    })
    expect(card.querySelector('button[aria-label="正在安装并重启..."]')).toBeDisabled()
  })

  it('store 渠道内联卡片保持原有「打开商店」，不展示应用内下载/安装按钮与浏览器下载页链接', async () => {
    const api = installInAppApi({
      getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'store', configured: true, inAppUpdateSupported: true }),
    })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'store', configured: true, inAppUpdateSupported: true },
    })
    const card = await renderSettingsCard()
    expect(card.querySelector('button[aria-label="打开商店"]')).not.toBeNull()
    expect(card.querySelector('button[aria-label="立即下载更新"]')).toBeNull()
    expect(card.querySelector('button[aria-label="立即安装并重启"]')).toBeNull()
    expect(card.querySelector('button[aria-label="浏览器打开下载页"]')).toBeNull()
    fireEvent.click(card.querySelector('button[aria-label="打开商店"]') as HTMLElement)
    await waitFor(() => expect(api.openUpdate).toHaveBeenCalledTimes(1))
  })
})
