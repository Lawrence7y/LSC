/// <reference types="@testing-library/jest-dom/vitest" />
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { App as AntdApp } from 'antd'
import { setLocale } from '@/i18n'
import { supportPrefsStore } from '@/services/supportPrefs'
import { useUpdateSupportStore } from '@/store/updateSupportStore'
import { VersionBadgeWithPopover } from './UpdateCenter'
import MainLayout from '@/components/Layout/MainLayout'
import { useAppStore } from '@/store/appStore'
import type { ElectronAPI } from '@/types'
import { stubElectronApi, unstubElectronApi, makeUpdateDownloadState, makeRoomFixture } from './supportTestFixtures'

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({
    send: vi.fn(), reconnect: vi.fn(), restartBackend: vi.fn(), isConnected: false,
    on: vi.fn(() => () => {}),
  }),
}))

vi.mock('@/pages/Settings', () => ({ default: () => <div data-testid="settings-panel" /> }))
vi.mock('@/pages/Workbench', () => ({ default: () => <div /> }))

function renderWithProviders(ui: React.ReactElement) {
  return render(
    <MemoryRouter initialEntries={['/workbench']}>
      <AntdApp>{ui}</AntdApp>
    </MemoryRouter>,
  )
}

describe('MainLayout 版本标签、更新非遮罩浮层与顶栏布局', () => {
  beforeEach(() => {
    setLocale('zh-CN')
    supportPrefsStore.resetForTests()
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      update: null,
      checking: false,
      lastManualError: null,
      popoverOpen: false,
    })
    useAppStore.setState({
      systemStats: { cpu_percent: 78, memory_percent: 90, disk_percent: 45, memory_total_gb: 32, memory_used_gb: 28, disk_total_gb: 500, disk_free_gb: 275 },
      connectionStatus: 'connected',
    })
    const electronApi: ElectronAPI = {
      getAppVersion: vi.fn().mockResolvedValue('1.6.1'),
      getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null),
      minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(),
      closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null),
      openPath: () => Promise.resolve({ success: true }),
      support: {
        getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true }),
        checkUpdate: vi.fn().mockResolvedValue({ available: false }),
        openUpdate: vi.fn().mockResolvedValue(undefined),
        previewLogs: vi.fn().mockResolvedValue(''),
        submitFeedback: vi.fn(),
        listFeedback: vi.fn().mockResolvedValue([]),
      },
    }
    stubElectronApi(electronApi)
  })

  afterEach(() => {
    cleanup()
    setLocale('zh-CN')
    unstubElectronApi()
  })

  it('左上产品名后有小版本标签；普通更新仅变标签不弹浮层，点击浮层显示当前/新版本与要点及跳过/稍后/下载', async () => {
    useUpdateSupportStore.setState({
      update: {
        available: true, version: '1.7.0', title: '多房间稳定性改进',
        highlights: ['优化录制队列', '改进错误提示'], priority: 'normal',
      },
    })
    renderWithProviders(<VersionBadgeWithPopover />)
    const badge = screen.getByRole('button', { name: '版本与更新' })
    expect(badge.textContent).toBe('新版 v1.7.0')
    expect(screen.queryByRole('dialog')).toBeNull()

    fireEvent.click(badge)
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.getByText('多房间稳定性改进')).toBeInTheDocument()
    expect(screen.getByText('优化录制队列')).toBeInTheDocument()
    expect(screen.getByText('v1.6.1')).toBeInTheDocument()
    expect(screen.getByText('v1.7.0')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '跳过此版本' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '稍后提醒' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '前往下载' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '稍后提醒' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('store 渠道允许打开商店，调用 openUpdate 且不带参数', async () => {
    const openUpdate = vi.fn().mockResolvedValue(undefined)
    const currentSupport = window.electronAPI?.support
    if (!currentSupport) throw new Error('test bridge missing')
    stubElectronApi({ ...window.electronAPI!, support: { ...currentSupport, openUpdate } })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'store', configured: true },
    })
    renderWithProviders(<VersionBadgeWithPopover />)
    fireEvent.click(screen.getByRole('button', { name: '版本与更新' }))
    fireEvent.click(screen.getByRole('button', { name: '打开商店' }))
    await waitFor(() => expect(openUpdate).toHaveBeenCalledWith())
  })

  it('顶栏 42px 保持，右上「青白」左侧为线性图标+反馈文字；英文 + 性能读数 + 断线重连时标签互不挤压', () => {
    setLocale('en-US')
    useAppStore.setState({ connectionStatus: 'disconnected', appSettings: { ...useAppStore.getState().appSettings, theme: 'light' } })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      update: { available: true, version: '1.7.0', priority: 'recommended' },
    })
    const { container } = renderWithProviders(<MainLayout />)
    const header = container.querySelector('header') as HTMLElement
    expect(header.style.height).toBe('42px')

    const buttons = Array.from(header.querySelectorAll('button'))
    const names = buttons.map((b) => b.textContent?.trim() || '')
    expect(names.some((n) => n.includes('Feedback'))).toBe(true)
    expect(names.some((n) => n && n.includes('Teal'))).toBe(true)
    expect(names.findIndex((n) => n.includes('Feedback'))).toBeLessThan(names.findIndex((n) => n.includes('Teal')))

    // 性能读数与重新连接按钮同时存在
    expect(header.textContent).toContain('CPU 78%')
    expect(screen.getByText('Reconnect')).toBeInTheDocument()
    expect(screen.getByText('New v1.7.0')).toBeInTheDocument()
  })
})

describe('独立版应用内下载更新（顶栏浮层）', () => {
  const MB = 1024 * 1024

  function installInAppApi(overrides: Record<string, unknown> = {}) {
    const api = {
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
    stubElectronApi({
      getAppVersion: vi.fn().mockResolvedValue('1.6.1'),
      getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null),
      minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(),
      closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null),
      openPath: () => Promise.resolve({ success: true }),
      support: api,
    })
    return api
  }

  beforeEach(() => {
    setLocale('zh-CN')
    supportPrefsStore.resetForTests()
    useAppStore.setState({ rooms: [], clips: [], continuousAnalysisStatus: null })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true, inAppUpdateSupported: true },
      update: { available: true, version: '1.8.0', canInAppUpdate: true, installerSize: 260.5 * MB },
      updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
      downloadState: null,
    })
  })

  afterEach(() => {
    cleanup()
    setLocale('zh-CN')
    unstubElectronApi()
    useAppStore.setState({ rooms: [], clips: [], continuousAnalysisStatus: null })
  })

  function openPopover() {
    renderWithProviders(<VersionBadgeWithPopover />)
    fireEvent.click(screen.getByRole('button', { name: '版本与更新' }))
    return screen.getByRole('dialog', { name: '版本与更新' })
  }

  it('独立版可应用内更新时主按钮显示「立即下载更新」与文件大小，旁边保留「浏览器打开下载页」兜底', async () => {
    const api = installInAppApi()
    const pop = openPopover()
    expect(screen.getByRole('button', { name: '立即下载更新' })).toBeInTheDocument()
    expect(pop.textContent).toContain('260.5 MB')
    expect(screen.getByRole('button', { name: '浏览器打开下载页' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '前往下载' })).toBeNull()
    expect(screen.queryByRole('button', { name: '立即安装并重启' })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '浏览器打开下载页' }))
    await waitFor(() => expect(api.openUpdate).toHaveBeenCalledWith())

    fireEvent.click(screen.getByRole('button', { name: '立即下载更新' }))
    await waitFor(() => expect(api.startUpdateDownload).toHaveBeenCalledTimes(1))
    expect(useUpdateSupportStore.getState().downloadState?.phase).toBe('downloading')
  })

  it('下载中显示进度条、百分比、已下载/总大小、速度与「取消下载」', async () => {
    const api = installInAppApi()
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({
        phase: 'downloading', version: '1.8.0',
        receivedBytes: 85.2 * MB, totalBytes: 260.5 * MB,
        percent: 32.7, bytesPerSecond: 8.5 * MB,
      }),
    })
    openPopover()
    const progress = screen.getByTestId('update-download-progress')
    expect(progress.textContent).toContain('33%')
    expect(progress.textContent).toContain('85.2 MB / 260.5 MB')
    expect(progress.textContent).toContain('8.5 MB/s')
    expect(screen.getByRole('button', { name: '取消下载' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '取消下载' }))
    await waitFor(() => expect(api.cancelUpdateDownload).toHaveBeenCalledTimes(1))
  })

  it('速度低于 1 MB/s 时显示为 KB/s', () => {
    installInAppApi()
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({
        phase: 'downloading', receivedBytes: 10 * MB, totalBytes: 260.5 * MB,
        percent: 4, bytesPerSecond: 512 * 1024,
      }),
    })
    openPopover()
    expect(screen.getByTestId('update-download-progress').textContent).toContain('512 KB/s')
  })

  it('校验中显示「正在校验安装包完整性 (SHA-256)...」', () => {
    installInAppApi()
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({ phase: 'verifying', percent: 100, bytesPerSecond: null }),
    })
    openPopover()
    expect(screen.getByRole('button', { name: '正在校验安装包完整性 (SHA-256)...' })).toBeInTheDocument()
  })

  it('校验完成后显示「立即安装并重启」；录制中点击被阻止并提示先停止录制', async () => {
    const api = installInAppApi()
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({ phase: 'ready', percent: 100, bytesPerSecond: null }),
    })
    useAppStore.setState({ rooms: [makeRoomFixture({ room_id: 'r1', is_recording: true })] })
    openPopover()
    const installBtn = screen.getByRole('button', { name: '立即安装并重启' })
    fireEvent.click(installBtn)
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('当前正在录制，请先停止录制后再安装更新'))
    expect(api.installDownloadedUpdate).not.toHaveBeenCalled()

    useAppStore.setState({ rooms: [] })
    fireEvent.click(installBtn)
    await waitFor(() => expect(api.installDownloadedUpdate).toHaveBeenCalledTimes(1))
  })

  it('出错时展示脱敏错误与「重试下载」按钮', async () => {
    const api = installInAppApi({
      startUpdateDownload: vi.fn().mockResolvedValue(makeUpdateDownloadState({ phase: 'idle' })),
    })
    useUpdateSupportStore.setState({
      downloadState: makeUpdateDownloadState({
        phase: 'error', percent: null, bytesPerSecond: null,
        error: '下载失败 [url] [redacted]',
      }),
    })
    openPopover()
    expect(screen.getByRole('alert').textContent).toContain('下载失败 [url] [redacted]')
    expect(screen.getByRole('alert').textContent).not.toContain('https://')
    fireEvent.click(screen.getByRole('button', { name: '重试下载' }))
    await waitFor(() => expect(api.startUpdateDownload).toHaveBeenCalledTimes(1))
  })

  it('store 渠道即使服务端下发 canInAppUpdate 也只显示「打开商店」，绝不展示应用内下载/安装按钮', async () => {
    const api = installInAppApi()
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'store', configured: true, inAppUpdateSupported: true },
    })
    openPopover()
    expect(screen.getByRole('button', { name: '打开商店' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '立即下载更新' })).toBeNull()
    expect(screen.queryByRole('button', { name: '立即安装并重启' })).toBeNull()
    expect(screen.queryByRole('button', { name: '浏览器打开下载页' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '打开商店' }))
    await waitFor(() => expect(api.openUpdate).toHaveBeenCalledWith())
  })

  it('独立版但 canInAppUpdate=false / 桥接无下载方法 / info 未声明支持时，平滑回退「前往下载」', () => {
    installInAppApi()
    useUpdateSupportStore.setState({ update: { available: true, version: '1.8.0', canInAppUpdate: false } })
    openPopover()
    expect(screen.getByRole('button', { name: '前往下载' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '浏览器打开下载页' })).toBeNull()
    cleanup()

    installInAppApi({ startUpdateDownload: undefined })
    useUpdateSupportStore.setState({ update: { available: true, version: '1.8.0', canInAppUpdate: true }, popoverOpen: false })
    renderWithProviders(<VersionBadgeWithPopover />)
    fireEvent.click(screen.getByRole('button', { name: '版本与更新' }))
    expect(screen.getByRole('button', { name: '前往下载' })).toBeInTheDocument()
    cleanup()

    installInAppApi()
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      popoverOpen: false,
    })
    renderWithProviders(<VersionBadgeWithPopover />)
    fireEvent.click(screen.getByRole('button', { name: '版本与更新' }))
    expect(screen.getByRole('button', { name: '前往下载' })).toBeInTheDocument()
  })
})
