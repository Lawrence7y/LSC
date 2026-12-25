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
import { stubElectronApi, unstubElectronApi } from './supportTestFixtures'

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
