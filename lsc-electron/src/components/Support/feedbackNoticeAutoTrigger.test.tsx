/// <reference types="@testing-library/jest-dom/vitest" />
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, act, cleanup, fireEvent } from '@testing-library/react'
import { Modal } from 'antd'
import { useState, forwardRef, useImperativeHandle } from 'react'
import { UpdateSupportController } from './UpdateCenter'
import { useUpdateSupportStore } from '@/store/updateSupportStore'
import { supportPrefsStore, SUPPORT_STATE_KEY } from '@/services/supportPrefs'
import { islandManager } from '@/services/notificationBridge'
import { useAppStore } from '@/store/appStore'
import type { ElectronAPI, FeedbackItem, SupportAPI } from '@/types'
import { stubElectronApi, unstubElectronApi } from './supportTestFixtures'

function makeProgressItem(id: string, reply = '官方已回复你的问题'): FeedbackItem {
  return {
    id,
    kind: 'bug',
    summary: `summary-${id}`,
    status: 'processing',
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-03T00:00:00Z',
    reply,
  }
}

interface HostHandle {
  setOpen: (open: boolean) => void
}

function mountControllerWithModal() {
  const ref = { current: null as HostHandle | null }
  const Host = forwardRef<HostHandle, object>(function Host(_props, forwardedRef) {
    const [open, setOpen] = useState(true)
    useImperativeHandle(forwardedRef, () => ({ setOpen }), [])
    return (
      <>
        <UpdateSupportController />
        <Modal open={open} onCancel={() => setOpen(false)} title="设置" transitionName="" maskTransitionName="">
          设置内容
        </Modal>
      </>
    )
  })
  const utils = render(<Host ref={ref} />)
  const setModalOpen = (v: boolean) => ref.current?.setOpen(v)
  return { ...utils, setModalOpen }
}

function mountBareController() {
  return render(<UpdateSupportController />)
}

function countNetworkListCalls(api: SupportAPI): number {
  return vi.mocked(api.listFeedback).mock.calls.filter((args) => args[0] === true).length
}

describe('UpdateSupportController：业务通知释放 / 弹窗遮挡解除后的自动补提示与低开销', () => {
  let api: SupportAPI

  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    supportPrefsStore.resetForTests()
    islandManager.clearImmediately()
    useAppStore.setState({ settingsDrawerOpen: false, rooms: [], clips: [], continuousAnalysisStatus: null })
    useUpdateSupportStore.setState({
      info: { version: '1.6.1', channel: 'standalone', configured: true },
      infoLoaded: true,
      update: null, updateSource: null, checking: false, lastManualError: null, popoverOpen: false,
    })
    api = {
      getInfo: vi.fn().mockResolvedValue({ version: '1.6.1', channel: 'standalone', configured: true }),
      checkUpdate: vi.fn().mockResolvedValue({ available: false }),
      openUpdate: vi.fn().mockResolvedValue(undefined),
      previewLogs: vi.fn().mockResolvedValue(''),
      submitFeedback: vi.fn().mockResolvedValue({ id: 'x' }),
      listFeedback: vi.fn().mockResolvedValue([makeProgressItem('reply-1')]),
    }
    const electronApi: ElectronAPI = {
      getAppVersion: () => Promise.resolve('1.6.1'), getPlatform: () => 'win32',
      getBackendWsUrl: () => Promise.resolve(null), minimizeWindow: () => Promise.resolve(),
      maximizeWindow: () => Promise.resolve(), closeWindow: () => Promise.resolve(),
      selectDirectory: () => Promise.resolve(null), openPath: () => Promise.resolve({ success: true }),
      support: api,
    }
    stubElectronApi(electronApi)
  })

  afterEach(() => {
    cleanup()
    islandManager.clearImmediately()
    try { vi.runOnlyPendingTimers() } catch { /* fake timers not active */ }
    vi.useRealTimers()
    unstubElectronApi()
  })

  it('真实挂载控制器：业务通知占用→收到新回复（真实 sync）→业务消息结束，不改 rooms/clips、不手动调 flush、不额外查网络，自动补提示一次且不重复', async () => {
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const { container } = mountBareController()
    expect(container).toBeTruthy()

    // 业务通知占用灵动岛
    act(() => {
      islandManager.open({ type: 'record', content: '正在录制业务通知', duration: 0 })
    })
    // 真实调用 syncFeedbackProgress：listFeedback(true) 写入共享 feedbackItems；业务占用期间不弹
    await act(async () => {
      await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    })
    expect(supportPrefsStore.getState().feedbackItems.map((i) => i.id)).toContain('reply-1')
    expect(islandManager.getCurrent()?.content).toBe('正在录制业务通知')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeUndefined()

    const netCallsAfterSync = countNetworkListCalls(api)
    expect(netCallsAfterSync).toBe(1)

    // 业务通知结束（240ms 动画后 notify 订阅回调 → 控制器自动补提示，不手动调 flush）
    act(() => {
      islandManager.dismiss()
      vi.advanceTimersByTime(300)
    })

    expect(islandManager.getCurrent()?.content).toContain('1 条反馈进度更新')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeDefined()
    // 未额外联网查询
    expect(countNetworkListCalls(api)).toBe(netCallsAfterSync)

    // 提示自动到期后不重复弹出同一条进展
    act(() => { vi.advanceTimersByTime(10000) })
    expect(islandManager.getCurrent()).toBeNull()
  })

  it('业务通知队列中仍有下一条业务消息时不会抢占；全部业务消息释放后才补提示（不手动调 flush）', async () => {
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    mountBareController()
    act(() => {
      islandManager.open({ type: 'record', content: '业务通知 A', duration: 0 })
      islandManager.open({ type: 'align', content: '业务通知 B 排队', duration: 0 })
    })
    await act(async () => {
      await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    })
    act(() => {
      islandManager.dismiss()
      vi.advanceTimersByTime(300)
    })
    expect(islandManager.getCurrent()?.content).toBe('业务通知 B 排队')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeUndefined()

    act(() => {
      islandManager.dismiss()
      vi.advanceTimersByTime(300)
    })
    expect(islandManager.getCurrent()?.content).toContain('1 条反馈进度更新')
  })

  it('同一宿主、同一 UpdateSupportController 实例存活下，真实 Modal 从 open=true 切到 false 并完成关闭后由订阅自动补提示（不手动调 flush）', async () => {
    vi.useRealTimers() // 让真实 MutationObserver 微任务与 antd Portal 关闭流程自然执行
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const { setModalOpen } = mountControllerWithModal()

    expect(document.querySelector('.ant-modal-wrap')).not.toBeNull()
    await act(async () => {
      await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    })
    expect(supportPrefsStore.getState().feedbackItems.map((i) => i.id)).toContain('reply-1')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeUndefined()
    expect(islandManager.getCurrent()).toBeNull()

    // 同一宿主与同一 UpdateSupportController 实例不卸载，只切换 Modal open: true → false
    act(() => { setModalOpen(false) })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300))
    })

    // 关闭动画结束（antd 设置 display:none 或移除 wrap）→ MutationObserver 触发自动补提示
    const visibleWraps = Array.from(document.querySelectorAll('.ant-modal-wrap')).filter((w) => (w as HTMLElement).style.display !== 'none')
    expect(visibleWraps).toHaveLength(0)
    expect(islandManager.getCurrent()?.content).toContain('1 条反馈进度更新')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeDefined()
  })

  it('同一实例切换 Modal：遮挡期间已读反馈或关闭授权后，关闭 Modal 并完成动画均不补提示', async () => {
    vi.useRealTimers()
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const first = mountControllerWithModal()
    act(() => {
      supportPrefsStore.setFeedbackItems([makeProgressItem('read-case')])
    })
    act(() => {
      supportPrefsStore.markFeedbackRead([{ id: 'read-case', mark: '2026-01-03T00:00:00Z' }])
    })
    act(() => { first.setModalOpen(false) })
    await act(async () => { await new Promise((r) => setTimeout(r, 300)) })
    expect(islandManager.getCurrent()).toBeNull()
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['read-case']).toBeUndefined()
    cleanup()

    // 场景 B：未读但关闭授权 → 关闭 Modal 后不补提示
    supportPrefsStore.setFeedbackItems([makeProgressItem('notify-disabled-case')])
    supportPrefsStore.setPrefs({ progressNotifyEnabled: false })
    const second = mountControllerWithModal()
    act(() => { second.setModalOpen(false) })
    await act(async () => { await new Promise((r) => setTimeout(r, 300)) })
    expect(islandManager.getCurrent()).toBeNull()
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['notify-disabled-case']).toBeUndefined()
    expect(localStorage.getItem(SUPPORT_STATE_KEY) || '').not.toContain('summary-')
  })

  it('叠加/轮换两个 Modal 时：关闭第一个后仍遮挡不提示，关闭最后一个后才自动补提示（同一控制器实例）', async () => {
    vi.useRealTimers()
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })

    function StackedHost() {
      const [firstOpen, setFirstOpen] = useState(true)
      const [secondOpen, setSecondOpen] = useState(true)
      ;(window as unknown as { __closeFirst?: () => void; __closeSecond?: () => void })
      return (
        <>
          <UpdateSupportController />
          <Modal open={firstOpen} onCancel={() => setFirstOpen(false)} title="设置一" transitionName="" maskTransitionName="">
            <button type="button" onClick={() => setFirstOpen(false)}>关闭第一个</button>
          </Modal>
          <Modal open={secondOpen} onCancel={() => setSecondOpen(false)} title="设置二" transitionName="" maskTransitionName="">
            <button type="button" onClick={() => setSecondOpen(false)}>关闭第二个</button>
          </Modal>
        </>
      )
    }
    const { getByText, container } = render(<StackedHost />)
    expect(container).toBeTruthy()

    await act(async () => {
      await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    })
    expect(supportPrefsStore.getState().feedbackItems.length).toBeGreaterThan(0)

    // 关闭第一个 Modal（第二个仍打开遮挡）→ 不补提示、不消耗标记
    act(() => { fireEvent.click(getByText('关闭第一个')) })
    await act(async () => { await new Promise((r) => setTimeout(r, 200)) })
    expect(islandManager.getCurrent()).toBeNull()
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeUndefined()

    // 关闭最后一个 Modal → 监听仍有效，自动补提示
    act(() => { fireEvent.click(getByText('关闭第二个')) })
    await act(async () => { await new Promise((r) => setTimeout(r, 300)) })
    expect(islandManager.getCurrent()?.content).toContain('1 条反馈进度更新')
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeDefined()
  })

  it('卸载控制器后清理订阅与 timer，后续业务通知释放不再触发提示', async () => {
    supportPrefsStore.setPrefs({ progressNotifyEnabled: true })
    const { unmount } = mountBareController()
    act(() => {
      islandManager.open({ type: 'error', content: '占用中', duration: 0 })
    })
    await act(async () => {
      await useUpdateSupportStore.getState().syncFeedbackProgress(true)
    })
    unmount()
    act(() => {
      islandManager.dismiss()
      vi.advanceTimersByTime(500)
    })
    expect(islandManager.getCurrent()).toBeNull()
    expect(supportPrefsStore.getState().notifiedFeedbackMarks['reply-1']).toBeUndefined()
  })

  it('未授权（progressNotifyEnabled=false）时不因无关工作台 DOM 高频更新生成额外补发任务或查询网络', async () => {
    // 默认 progressNotifyEnabled=false
    const { container } = mountBareController()
    expect(container).toBeTruthy()
    // 预先构造测试节点（避免测试自身的 createElement 污染 spy 计数）
    const noiseNodes = Array.from({ length: 200 }, () => {
      const n = document.createElement('div')
      n.textContent = '0'
      return n
    })
    document.body.append(...noiseNodes)
    const createElementSpy = vi.spyOn(document, 'createElement')
    const netBefore = vi.mocked(api.listFeedback).mock.calls.length

    act(() => {
      // 模拟播放头、性能读数、房间卡片高频 style/class/text/childList 更新（纯 mutation，不再创建新元素）
      for (let round = 0; round < 5; round++) {
        for (let i = 0; i < noiseNodes.length; i++) {
          const n = noiseNodes[i]
          n.className = `playhead-${round}-${i}`
          n.style.width = `${(i + round) % 100}%`
          n.textContent = `${round * i}`
        }
        document.body.appendChild(noiseNodes[0])
      }
      vi.advanceTimersByTime(2000)
    })
    expect(createElementSpy).not.toHaveBeenCalled()
    expect(islandManager.getCurrent()).toBeNull()
    expect(vi.mocked(api.listFeedback).mock.calls.length).toBe(netBefore)
    expect(supportPrefsStore.getState().notifiedFeedbackMarks).toEqual({})
    noiseNodes.forEach((n) => n.remove())
    createElementSpy.mockRestore()
  })
})
