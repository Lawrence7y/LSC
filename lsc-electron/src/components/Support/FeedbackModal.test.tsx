/// <reference types="@testing-library/jest-dom/vitest" />
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { App as AntdApp } from 'antd'
import FeedbackModal from './FeedbackModal'
import { supportPrefsStore } from '@/services/supportPrefs'
import type { SupportAPI } from '@/types'
import { stubElectronApi, unstubElectronApi } from './supportTestFixtures'

// 用可控尺寸的图片类替代真实浏览器解码（happy-dom 无布局尺寸）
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

const PNG_DATA_URL = 'data:image/png;base64,' + 'A'.repeat(120)

function setupSupport(overrides: Partial<SupportAPI> = {}): SupportAPI {
  const api: SupportAPI = {
    getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true }),
    checkUpdate: vi.fn().mockResolvedValue({ available: false }),
    openUpdate: vi.fn().mockResolvedValue(undefined),
    previewLogs: vi.fn().mockResolvedValue('SANITIZED LOG LINE 1\nSANITIZED LOG LINE 2'),
    submitFeedback: vi.fn().mockResolvedValue({ id: 'FB-2026-0001' }),
    listFeedback: vi.fn().mockResolvedValue([]),
    ...overrides,
  }
  stubElectronApi({ support: api })
  return api
}



function getModal(): HTMLElement {
  return (document.querySelector('.ant-modal-content') || document.body) as HTMLElement
}
function getSubmitBtn(): HTMLButtonElement {
  return getModal().querySelector('button[aria-label="提交反馈"]') as HTMLButtonElement
}
function getLogCheckbox(): HTMLInputElement {
  return getModal().querySelector('.ant-checkbox-input') as HTMLInputElement
}
function getRefreshBtn(): HTMLButtonElement {
  return getModal().querySelector('button[aria-label="刷新进度"]') as HTMLButtonElement
}
function getMarkAllBtn(): HTMLButtonElement {
  return getModal().querySelector('button[aria-label="全部标为已读"]') as HTMLButtonElement
}

function renderModal(open = true) {
  return render(
    <AntdApp>
      <FeedbackModal open={open} onOpenChange={() => {}} />
    </AntdApp>,
  )
}

describe('FeedbackModal：字段、附件/日志预览、提交与隐私契约', () => {
  beforeEach(() => {
    supportPrefsStore.resetForTests()
    localStorage.setItem('lsc.locale', 'zh-CN')
  })

  afterEach(() => {
    cleanup()
    unstubElectronApi()
    vi.restoreAllMocks()
  })

  it('日志默认不选；勾选后预览本地日志，取消勾选立即移除且提交省略 logs', async () => {
    const api = setupSupport()
    renderModal()
    await screen.findByText('反馈类型')
    expect(api.previewLogs).not.toHaveBeenCalled()

    const checkbox = getLogCheckbox()
    expect(checkbox).not.toBeChecked()
    act(() => { (checkbox as HTMLInputElement).click() })
    await waitFor(() => expect(api.previewLogs).toHaveBeenCalledTimes(1))
    await screen.findByText(/已本地预览 [0-9]+ 字符/)

    // 取消勾选
    act(() => { (getLogCheckbox() as HTMLInputElement).click() })
    await waitFor(() => expect(screen.queryByText(/已本地预览 [0-9]+ 字符/)).toBeNull())

    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '测试反馈内容' } })
    fireEvent.click(getSubmitBtn())
    await waitFor(() => expect(api.submitFeedback).toHaveBeenCalledTimes(1))
    const payload = vi.mocked(api.submitFeedback).mock.calls[0]?.[0]
    expect(payload).toMatchObject({ kind: 'bug', description: '测试反馈内容' })
    expect('logs' in payload).toBe(false)
  })

  it('勾选日志并保留勾选时，提交上传与本地预览完全相同的同一份日志', async () => {
    const api = setupSupport()
    renderModal()
    await screen.findByText('反馈类型')
    act(() => { (getLogCheckbox() as HTMLInputElement).click() })
    await screen.findByText(/已本地预览 [0-9]+ 字符/)
    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '附带日志' } })
    fireEvent.click(getSubmitBtn())
    await waitFor(() => expect(api.submitFeedback).toHaveBeenCalledTimes(1))
    expect(api.submitFeedback).toHaveBeenCalledWith(expect.objectContaining({
      logs: 'SANITIZED LOG LINE 1\nSANITIZED LOG LINE 2',
    }))
  })

  it('点击添加截图预览、删除后不上传；Ctrl+V 添加截图并随表单提交', async () => {
    const api = setupSupport()
    renderModal()
    await screen.findByText('反馈类型')
    const input = document.querySelector('[data-testid="feedback-screenshot-input"]') as HTMLInputElement
    const file = new File(['x'], 'a.png', { type: 'image/png' })
    fireEvent.change(input, { target: { files: [file] } })
    await screen.findByLabelText('删除截图 1')

    // 删除第一张
    fireEvent.click(screen.getByLabelText('删除截图 1'))
    await waitFor(() => expect(screen.queryByLabelText('删除截图 1')).toBeNull())

    // Ctrl+V 粘贴图片
    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: {
        items: [{
          kind: 'file', type: 'image/png',
          getAsFile: () => new File(['y'], 'paste.png', { type: 'image/png' }),
        }],
      },
    })
    await act(async () => {
      window.dispatchEvent(pasteEvent)
    })
    await screen.findByLabelText('删除截图 1')

    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '带图反馈' } })
    fireEvent.click(getSubmitBtn())
    await waitFor(() => expect(api.submitFeedback).toHaveBeenCalledTimes(1))
    const payload = vi.mocked(api.submitFeedback).mock.calls[0]?.[0]
    expect(payload).toBeDefined()
    expect(payload?.screenshots).toHaveLength(1)
    expect(payload?.screenshots?.[0]).toMatch(/^data:image\/(png|jpeg);base64,/)
    expect(PNG_DATA_URL.length).toBeGreaterThan(0)
  })

  it('失败保留表单可重试，且防重复提交；成功展示回执', async () => {
    let rejectFirst: ((e: Error) => void) | null = null
    const submitFeedback = vi.fn<Parameters<SupportAPI['submitFeedback']>, ReturnType<SupportAPI['submitFeedback']>>()
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectFirst = reject }))
      .mockResolvedValueOnce({ id: 'FB-RETRY-9' })
    setupSupport({ submitFeedback })
    renderModal()
    await screen.findByText('反馈类型')

    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '先失败后重试的描述' } })
    const btn = getSubmitBtn()
    fireEvent.click(btn)
    fireEvent.click(btn) // 重复点击不应产生第二个请求
    expect(submitFeedback).toHaveBeenCalledTimes(1)

    await act(async () => { rejectFirst?.(new Error('server unreachable')) })
    await screen.findByText(/server unreachable/)
    // 失败保留描述文本
    expect((screen.getByLabelText('详细描述') as HTMLTextAreaElement).value).toBe('先失败后重试的描述')

    fireEvent.click(getSubmitBtn())
    await screen.findByText('回执编号：FB-RETRY-9')
    expect(submitFeedback).toHaveBeenCalledTimes(2)
  })

  it('未配置时明确提示并禁用提交，不调用 submitFeedback', async () => {
    const api = setupSupport({ getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'store', configured: false }) })
    renderModal()
    await screen.findByText(/反馈服务地址尚未配置/)
    expect(getSubmitBtn()).toBeDisabled()
    expect(api.submitFeedback).not.toHaveBeenCalled()
  })

  it('弹窗内按 r / m / Space 等录制与播放快捷键不会冒泡触发工作台监听', async () => {
    setupSupport()
    const outerSpy = vi.fn()
    window.addEventListener('keydown', outerSpy)
    try {
      renderModal()
      await screen.findByText('反馈类型')
      const textarea = screen.getByLabelText('详细描述')
      fireEvent.keyDown(textarea, { key: 'r', bubbles: true })
      fireEvent.keyDown(textarea, { key: 'm', bubbles: true })
      fireEvent.keyDown(textarea, { key: ' ', bubbles: true })
      const dialog = document.querySelector('.ant-modal-content')!
      fireEvent.keyDown(dialog, { key: 'r', bubbles: true })
      // 事件均未冒泡到 window 上的 useKeyboardShortcuts 监听器
      expect(outerSpy).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener('keydown', outerSpy)
    }
  })

  it('我的反馈：默认 listFeedback(false) 只读本地，手动刷新调用 true 并支持标记已读', async () => {
    const listFeedback = vi.fn()
      .mockResolvedValueOnce([{ id: 'f1', kind: 'suggestion', summary: '希望支持更多平台', status: 'processing', createdAt: '2026-01-01T00:00:00Z' }])
      .mockResolvedValueOnce([
        { id: 'f1', kind: 'suggestion', summary: '希望支持更多平台', status: 'resolved', createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-02T00:00:00Z', reply: '已在 1.7.0 支持', fixedVersion: '1.7.0' },
      ])
    setupSupport({ listFeedback })
    renderModal()
    await waitFor(() => expect(listFeedback).toHaveBeenCalledWith(false))
    fireEvent.click(getModal().querySelectorAll('[role="tab"]')[1] as HTMLElement)
    await screen.findByText('希望支持更多平台')
    expect(listFeedback).not.toHaveBeenCalledWith(true)

    fireEvent.click(getRefreshBtn())
    await screen.findByText('已在 1.7.0 支持')
    expect(listFeedback).toHaveBeenLastCalledWith(true)
    expect(screen.getByText('已解决')).toBeInTheDocument()

    fireEvent.click(getMarkAllBtn())
    await waitFor(() => expect(getMarkAllBtn()).toBeDisabled())
  })
})

describe('FeedbackModal 异步日志与类型切换安全', () => {
  afterEach(() => { cleanup(); unstubElectronApi() })

  it('勾选日志预览未完成时禁止提交，取消勾选后丢弃迟到的预览结果', async () => {
    let resolveLog: ((s: string) => void) | null = null
    const api = setupSupport({
      previewLogs: vi.fn(() => new Promise<string>((r) => { resolveLog = r })),
    })
    renderModal()
    await screen.findByText('反馈类型')
    fireEvent.change(screen.getByLabelText('详细描述'), { target: { value: '日志竞态测试' } })
    act(() => { (getLogCheckbox() as HTMLInputElement).click() })
    // 预览 pending 时按钮禁用
    await waitFor(() => expect(getSubmitBtn()).toBeDisabled())

    // 取消勾选
    act(() => { (getLogCheckbox() as HTMLInputElement).click() })
    // 迟到的预览返回
    await act(async () => { resolveLog?.('LATE LOG CONTENT') })
    expect(screen.queryByText(/已本地预览 [0-9]+ 字符/)).toBeNull()

    fireEvent.click(getSubmitBtn())
    await waitFor(() => expect(api.submitFeedback).toHaveBeenCalledTimes(1))
    const payload = vi.mocked(api.submitFeedback).mock.calls[0]?.[0]
    expect('logs' in payload).toBe(false)
  })

  it('切换反馈类型清空已添加截图与日志勾选，避免误带附件', async () => {
    const api = setupSupport()
    renderModal()
    await screen.findByText('反馈类型')
    const input = document.querySelector('[data-testid="feedback-screenshot-input"]') as HTMLInputElement
    fireEvent.change(input, { target: { files: [new File(['a'], 's.png', { type: 'image/png' })] } })
    await screen.findByLabelText('删除截图 1')

    fireEvent.click(Array.from(getModal().querySelectorAll('.support-kind-btn')).find((b) => b.textContent === '建议') as HTMLElement)
    await waitFor(() => expect(screen.queryByLabelText('删除截图 1')).toBeNull())
    expect((getLogCheckbox() as HTMLInputElement).checked).toBe(false)
    expect(api.submitFeedback).not.toHaveBeenCalled()
  })
})
