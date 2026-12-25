/// <reference types="@testing-library/jest-dom/vitest" />
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { App as AntdApp, Modal } from 'antd'
import MainLayout from '@/components/Layout/MainLayout'
import FeedbackModal from './FeedbackModal'
import { HelpFeedbackSection } from '@/pages/Settings/AboutSupportRows'
import Settings from '@/pages/Settings'
import { useAppStore } from '@/store/appStore'
import { supportPrefsStore } from '@/services/supportPrefs'
import { useUpdateSupportStore } from '@/store/updateSupportStore'
import { openSettingsSection, openFeedbackModal } from '@/services/supportUiBus'
import { cleanBridgeErrorText } from '@/services/supportService'
import { setLocale } from '@/i18n'
import type { ElectronAPI, SupportAPI } from '@/types'
import { stubElectronApi, unstubElectronApi } from './supportTestFixtures'

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({ send: vi.fn(), reconnect: vi.fn(), restartBackend: vi.fn(), isConnected: false, on: () => () => {} }),
}))
class MockImage {
  width = 64
  height = 64
  onload: (() => void) | null = null
  onerror: (() => void) | null = null
  set src(_v: string) {
    setTimeout(() => this.onload?.(), 0)
  }
}
vi.stubGlobal('Image', MockImage)

function installApi(overrides: Partial<SupportAPI> = {}): SupportAPI {
  const api: SupportAPI = {
    getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true }),
    checkUpdate: vi.fn().mockResolvedValue({ available: false }),
    openUpdate: vi.fn().mockResolvedValue(undefined),
    previewLogs: vi.fn().mockResolvedValue('LOG CONTENT'),
    submitFeedback: vi.fn().mockResolvedValue({ id: 'FB-NEW-1' }),
    listFeedback: vi.fn().mockResolvedValue([]),
    ...overrides,
  }
  const electronApi: ElectronAPI = {
    getAppVersion: vi.fn().mockResolvedValue('1.6.1'),
    getPlatform: () => 'win32',
    getBackendWsUrl: () => Promise.resolve(null),
    minimizeWindow: () => Promise.resolve(),
    maximizeWindow: () => Promise.resolve(),
    closeWindow: () => Promise.resolve(),
    selectDirectory: () => Promise.resolve(null),
    openPath: () => Promise.resolve({ success: true }),
    support: api,
  }
  stubElectronApi(electronApi)
  return api
}

describe('入口连通性、未读圆点、设置首次定位与弹窗叠加', () => {
  beforeEach(() => {
    setLocale('zh-CN')
    localStorage.setItem('lsc.locale', 'zh-CN')
    supportPrefsStore.resetForTests()
    Element.prototype.scrollIntoView = vi.fn()
    vi.spyOn(HTMLElement.prototype, 'scrollTo').mockImplementation(() => {})
    useAppStore.setState({ settingsDrawerOpen: false, rooms: [], clips: [], continuousAnalysisStatus: null })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      update: null, updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
    })
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    unstubElectronApi()
  })

  it('设置 → 帮助与反馈 → 我的反馈：FeedbackModal 落在 mine tab，且 zIndex(1300) 高于设置 Modal(1000)', async () => {
    installApi({
      listFeedback: vi.fn().mockResolvedValue([
        { id: 'm1', kind: 'bug', summary: '既有反馈单', status: 'processing', createdAt: '2026-01-01T00:00:00Z', reply: '已收到', updatedAt: '2026-01-02T00:00:00Z' },
      ]),
    })
    // Render a Settings-like modal with HelpFeedbackSection + global FeedbackModal (same layering as MainLayout)
    function Host() {
      const open = useAppStore((s) => s.settingsDrawerOpen)
      return (
        <AntdApp>
          <Modal open={open} title="系统全局设置" width={920} footer={null}>
            <HelpFeedbackSection />
          </Modal>
          <FeedbackModal />
        </AntdApp>
      )
    }
    render(<Host />)
    act(() => { useAppStore.getState().setSettingsDrawerOpen(true) })
    const settingsModalContent = await waitFor(() => document.querySelector('.ant-modal-content') as HTMLElement)
    expect(settingsModalContent).toBeTruthy()

    fireEvent.click(await waitFor(() => { const b = Array.from(document.querySelectorAll('.ant-modal-wrap button')).find((b) => b.getAttribute('aria-label') === '查看我的反馈'); expect(b).toBeTruthy(); return b as HTMLElement }))
    await screen.findByText('既有反馈单')

    const wraps = Array.from(document.querySelectorAll('.ant-modal-wrap')) as HTMLElement[]
    const mineWrap = wraps.find((m) => m.textContent?.includes('既有反馈单')) as HTMLElement
    const settingWrap = wraps.find((m) => m.textContent?.includes('系统全局设置')) as HTMLElement
    expect(Number(mineWrap.style.zIndex)).toBe(1300)
    expect(Number(settingWrap.style.zIndex || 1000)).toBeLessThan(1300)
    const mineModal = mineWrap.querySelector('.ant-modal') as HTMLElement
    // mine tab is selected and submit tab is not
    const activeTab = mineModal.querySelector('.ant-tabs-tab-active')?.textContent
    expect(activeTab).toContain('我的反馈')
  })

  it('FeedbackModal 直接传 open + tab 预填也落在 mine tab（applyPrefill 无覆盖 bug）', async () => {
    installApi()
    render(<AntdApp><FeedbackModal /></AntdApp>)
    act(() => { openFeedbackModal({ tab: 'mine' }) })
    await waitFor(() => {
      expect(document.querySelector('.ant-tabs-tab-active')?.textContent).toContain('我的反馈')
    })
  })

  it('版本浮层 → 更新偏好设置：在 Settings 尚未挂载时先发事件，Settings 首次挂载后可靠定位 about 并高亮导航', async () => {
    installApi()
    function Host() {
      const open = useAppStore((s) => s.settingsDrawerOpen)
      return (
        <AntdApp>
          <Modal open={open} title="系统全局设置" footer={null}>
            {open ? <Settings /> : null}
          </Modal>
        </AntdApp>
      )
    }
    render(<Host />)
    // Fire BEFORE Settings mounts (Modal closed -> children not rendered)
    act(() => {
      openSettingsSection('about')
      useAppStore.getState().setSettingsDrawerOpen(true)
    })
    await waitFor(() => {
      const navActive = document.querySelector('.settings-nav__item.is-active')
      expect(navActive?.textContent).toContain('关于与更新')
    })
    // Also for help on fresh close & re-mount
    cleanup()
    useAppStore.getState().setSettingsDrawerOpen(false)
    render(<Host />)
    act(() => {
      openSettingsSection('help')
      useAppStore.getState().setSettingsDrawerOpen(true)
    })
    await waitFor(() => {
      const navActive = document.querySelector('.settings-nav__item.is-active')
      expect(navActive?.textContent).toContain('帮助与反馈')
    })
    const scrollerEl = document.querySelector('.settings-main') as HTMLElement
    expect(scrollerEl).not.toBeNull()

  })

  it('未读圆点：新提交回执不亮，回复/状态推进后亮；手动刷新不全标已读；点条目或全部已读后消失', async () => {
    const localList = [
      { id: 'a', kind: 'bug' as const, summary: '刚提交未受理', status: 'new', createdAt: '2026-01-01T00:00:00Z' },
      { id: 'b', kind: 'suggestion' as const, summary: '已有回复', status: 'processing', createdAt: '2026-01-01T00:00:00Z', reply: '官方回复1', updatedAt: '2026-01-02T00:00:00Z' },
    ]
    const remoteList = [
      { id: 'a', kind: 'bug' as const, summary: '刚提交未受理', status: 'accepted', createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-03T00:00:00Z' },
      { id: 'b', kind: 'suggestion' as const, summary: '已有回复', status: 'processing', createdAt: '2026-01-01T00:00:00Z', reply: '官方回复1', updatedAt: '2026-01-02T00:00:00Z' },
    ]
    const listFeedback = vi.fn().mockImplementation((refresh: boolean) => Promise.resolve(refresh ? remoteList : localList))
    installApi({ listFeedback })

    render(
      <MemoryRouter>
        <AntdApp>
          <MainLayout />
        </AntdApp>
      </MemoryRouter>,
    )
    // Wait for initial local list load
    await waitFor(() => expect(supportPrefsStore.getState().feedbackItems).toHaveLength(2))
    // b has reply & not read -> dot visible
    const headerBtn = document.querySelector('header button:last-of-type') ? Array.from(document.querySelectorAll('header button')).find((b) => b.textContent?.trim() === '反馈') as HTMLElement : document.querySelector('header button') as HTMLElement
    await waitFor(() => expect(headerBtn.querySelector('[data-testid="feedback-unread-dot"]')).not.toBeNull())

    // Open feedback modal: 'a' (status new, no reply) should NOT have unread border/dot count, only 1 unread from b
    fireEvent.click(headerBtn)
    fireEvent.click(await waitFor(() => { const tabs = document.querySelectorAll('.ant-modal-wrap [role="tab"]'); expect(tabs.length).toBeGreaterThan(1); return tabs[1] as HTMLElement }))
    await screen.findByText('刚提交未受理')
    const tabsText = document.querySelector('.ant-tabs-nav')?.textContent || ''
    expect(tabsText).toContain('(1)')

    // Manual refresh brings new progress for 'a' AND must NOT mark 'b' as read
    fireEvent.click(document.querySelector('button[aria-label="刷新进度"]') as HTMLElement)
    await waitFor(() => expect(supportPrefsStore.getState().feedbackItems.find((i) => i.id === 'a')?.status).toBe('accepted'))
    expect(supportPrefsStore.getState().readFeedbackMarks['b']).toBeUndefined()
    expect(supportPrefsStore.getState().readFeedbackMarks['a']).toBeUndefined()

    // Click item b -> only b read, dot for a remains (count (1) -> still (1) before click then (1) for a)
    const itemB = document.querySelector('[data-feedback-item-id="b"]') as HTMLElement
    fireEvent.click(itemB)
    expect(supportPrefsStore.getState().readFeedbackMarks['b']).toBeTruthy()
    expect(supportPrefsStore.getState().readFeedbackMarks['a']).toBeUndefined()

    // Mark all read -> all read and header dot disappears after modal close
    fireEvent.click(document.querySelector('button[aria-label="全部标为已读"]') as HTMLElement)
    await waitFor(() => expect(supportPrefsStore.getState().readFeedbackMarks['a']).toBeTruthy())
    fireEvent.click(document.querySelector('.ant-modal-close') as HTMLElement)
    await waitFor(() => { const hb = Array.from(document.querySelectorAll('header button')).find((b) => b.getAttribute('aria-label') === '反馈') as HTMLElement; expect(hb.querySelector('[data-testid="feedback-unread-dot"]')).toBeNull() })
  })

  it('空日志预览返回 "" 时允许提交且不附加 logs，并给出本地日志为空提示；关闭重开清除旧回执', async () => {
    const api = installApi({ previewLogs: vi.fn().mockResolvedValue('') })
    render(<AntdApp><FeedbackModal open onOpenChange={() => {}} /></AntdApp>)
    await screen.findByText('反馈类型')
    // check logs -> empty preview
    act(() => { (document.querySelector('.ant-modal .ant-checkbox-input') as HTMLInputElement as HTMLInputElement).click() })
    await screen.findByText(/本地日志预览为空/)
    expect(screen.queryByText(/日志预览尚未完成/)).toBeNull()

    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '空日志也允许提交' } })
    const submitBtn = document.querySelector('button[aria-label="提交反馈"]') as HTMLButtonElement
    expect(submitBtn).toBeEnabled()
    fireEvent.click(submitBtn)
    await screen.findByText(/回执编号：FB-NEW-1/)
    expect(api.submitFeedback).toHaveBeenCalledTimes(1)
    const payload = vi.mocked(api.submitFeedback).mock.calls[0]?.[0]
    expect('logs' in payload).toBe(false)
  })

  it('提交成功后切换入口预填或关闭重开不会残留旧回执/旧附件，异步截图解码在切换后被丢弃', async () => {
    const api = installApi()
    const { rerender } = render(<AntdApp><FeedbackModal open onOpenChange={() => {}} /></AntdApp>)
    await screen.findByText('反馈类型')
    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '第一条' } })
    fireEvent.click(document.querySelector('button[aria-label="提交反馈"]') as HTMLButtonElement)
    await screen.findByText('反馈已提交成功')

    // Switch context via openFeedbackModal prefill
    act(() => { openFeedbackModal({ kind: 'bug', category: 'connection', description: '平台：抖音\n错误摘要：...' }) })
    await waitFor(() => expect(screen.queryByText('反馈已提交成功')).toBeNull())
    expect((screen.getByLabelText('详细描述') as HTMLTextAreaElement).value).toContain('平台：抖音')

    // Simulate slow screenshot decode while switching kind -> must be dropped
    const input = document.querySelector('[data-testid="feedback-screenshot-input"]') as HTMLInputElement
    fireEvent.change(input, { target: { files: [new File(['z'], 'slow.png', { type: 'image/png' })] } })
    fireEvent.click(Array.from(document.querySelectorAll('.support-kind-btn')).find((b) => b.textContent === '建议') as HTMLElement)
    await new Promise((r) => setTimeout(r, 50))
    expect(screen.queryByLabelText('删除截图 1')).toBeNull()

    // Close & reopen -> no old description leftover? (description from prefill is allowed to persist if not submitted, receipt must be gone)
    expect(api.submitFeedback).toHaveBeenCalledTimes(1)
    rerender(<AntdApp><FeedbackModal open={false} onOpenChange={() => {}} /></AntdApp>)
    rerender(<AntdApp><FeedbackModal open onOpenChange={() => {}} /></AntdApp>)
    await waitFor(() => expect(screen.queryByText('反馈已提交成功')).toBeNull())
  })

  it('cleanBridgeErrorText 去除多层 IPC invoke 前缀', () => {
    expect(cleanBridgeErrorText("Error invoking remote method 'support:submit-feedback': SupportServiceError: 提交失败: 请求超时")).toBe('提交失败: 请求超时')
    expect(cleanBridgeErrorText('Error: Error invoking remote method "x": Error: 网络异常')).toBe('网络异常')
  })
})
