/// <reference types="@testing-library/jest-dom/vitest" />
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, cleanup, act } from '@testing-library/react'
import Settings from './index'
import { openSettingsSection, consumePendingSettingsSection } from '@/services/supportUiBus'
import { SUPPORT_STATE_KEY, supportPrefsStore } from '@/services/supportPrefs'
import type { FeedbackItem } from '@/types'

vi.mock('@/hooks/useWebSocket', () => ({
  useWebSocket: () => ({ send: vi.fn(), reconnect: vi.fn(), restartBackend: vi.fn(), isConnected: false, on: () => () => {} }),
}))
vi.mock('@/components/LogViewer', () => ({ default: () => <div /> }))
vi.mock('./PlatformSelfCheck', () => ({ PlatformSelfCheck: () => <div /> }))

describe('Settings 定位真实滚动容器 .settings-main（初次与再次打开）', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    consumePendingSettingsSection()
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  function mockGeometry(scroller: HTMLElement, about: HTMLElement, help: HTMLElement) {
    // happy-dom 的 DOMRect 构造函数会把部分位置参数映射到 x/y 而 top 为 0，这里用对象字面量精确提供 DOMRect 接口
    const makeRect = (left: number, top: number, width: number, height: number): DOMRectReadOnly => ({
      x: left, y: top, left, top, width, height,
      right: left + width, bottom: top + height,
      toJSON: () => ({}),
    })
    scroller.getBoundingClientRect = (): DOMRectReadOnly => makeRect(200, 100, 660, 440)
    let scrollTop = 0
    Object.defineProperty(scroller, 'scrollTop', {
      get: () => scrollTop,
      set: (v: number) => { scrollTop = v },
      configurable: true,
    })
    const scrollToMock = vi.fn((...args: [options?: ScrollToOptions] | [x: number, y: number]) => {
      const first = args[0]
      if (typeof first === 'object' && first && typeof first.top === 'number') scrollTop = first.top
      else if (typeof args[1] === 'number') scrollTop = args[1]
    })
    scroller.scrollTo = scrollToMock

    about.getBoundingClientRect = (): DOMRectReadOnly => makeRect(220, 100 + 5200 - scrollTop, 620, 50)
    help.getBoundingClientRect = (): DOMRectReadOnly => makeRect(220, 100 + 5850 - scrollTop, 620, 50)
  }

  it('初次在 Settings 挂载前派发 openSettingsSection，真实滚动 .settings-main 而非其父元素，且卸载清理 timer', () => {
    const parentScrollSpy = vi.fn()
    act(() => { openSettingsSection('about') })
    const { container, unmount } = render(<Settings />)
    const scroller = container.querySelector('.settings-main') as HTMLElement
    const layoutParent = scroller.parentElement as HTMLElement
    layoutParent.scrollTo = parentScrollSpy
    const about = container.querySelector('#about') as HTMLElement
    const help = container.querySelector('#help') as HTMLElement
    mockGeometry(scroller, about, help)

    // 重新触发一次挂载后事件（模拟挂载晚于事件或再次点击）
    act(() => { window.dispatchEvent(new CustomEvent('lsc:open-settings-section', { detail: { sectionId: 'about' } })) })
    vi.advanceTimersByTime(400)

    expect(scroller.scrollTop).toBeGreaterThan(4000)
    // about 在容器可视区域内（scroller top=100, height=440 → 可视区间 100..540）
    expect(about.getBoundingClientRect().top).toBeLessThan(540)
    expect(about.getBoundingClientRect().top).toBeGreaterThanOrEqual(100)
    expect(parentScrollSpy).not.toHaveBeenCalled()
    expect(layoutParent.scrollTop).toBe(0)

    // 再次打开 help 并立即 unmount，推进 timer 不报错、不遗留回跳
    act(() => { window.dispatchEvent(new CustomEvent('lsc:open-settings-section', { detail: { sectionId: 'help' } })) })
    vi.advanceTimersByTime(130)
    const helpTopBeforeUnmount = help.getBoundingClientRect().top
    expect(helpTopBeforeUnmount).toBeLessThan(540)
    unmount()
    expect(() => vi.advanceTimersByTime(2000)).not.toThrow()
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('feedbackItems 仅内存态，localStorage 不保存/恢复反馈明文', () => {
  const items: FeedbackItem[] = [
    { id: 'sec-1', kind: 'bug', summary: '机密摘要：我的直播间标题', status: 'resolved', createdAt: '2026-01-01T00:00:00Z', reply: '机密官方回复内容', updatedAt: '2026-01-02T00:00:00Z' },
  ]

  beforeEach(() => {
    localStorage.clear()
  })

  it('setFeedbackItems 与后续任意 setState 都只写偏好/标记，不持久化 summary/reply', () => {
    supportPrefsStore.resetForTests()
    supportPrefsStore.setFeedbackItems(items)
    supportPrefsStore.setState({ lastAutoCheckAt: 123456 })
    supportPrefsStore.markFeedbackRead([{ id: 'sec-1', mark: '2026-01-02T00:00:00Z' }])
    supportPrefsStore.setPrefs({ autoCheckUpdates: true })

    expect(supportPrefsStore.getState().feedbackItems).toHaveLength(1) // 内存态保持，供顶栏红点与弹窗同步
    for (const key of Object.keys(localStorage)) {
      const val = localStorage.getItem(key) || ''
      expect(val).not.toContain('机密摘要')
      expect(val).not.toContain('机密官方回复内容')
      expect(val).not.toContain('feedbackItems')
    }
    const persisted = JSON.parse(localStorage.getItem(SUPPORT_STATE_KEY) || '{}')
    expect('feedbackItems' in persisted).toBe(false)
    expect(persisted.lastAutoCheckAt).toBe(123456)
  })

  it('历史 localStorage 含 feedbackItems 时初始化剥离该字段、立即清理存储且保留原设置与已读标记', async () => {
    localStorage.setItem(SUPPORT_STATE_KEY, JSON.stringify({
      lastAutoCheckAt: 777,
      skippedVersions: ['1.7.0'],
      readFeedbackMarks: { 'sec-1': '2026-01-02T00:00:00Z' },
      feedbackItems: items,
    }))
    const { loadInitialSupportState } = await import('@/services/supportPrefs')
    const loaded = loadInitialSupportState()
    // 内存态也不恢复旧明文
    expect(loaded.feedbackItems).toEqual([])
    // 原偏好与已读标记保留
    expect(loaded.lastAutoCheckAt).toBe(777)
    expect(loaded.skippedVersions).toEqual(['1.7.0'])
    expect(loaded.readFeedbackMarks['sec-1']).toBe('2026-01-02T00:00:00Z')
    // localStorage 立即重写清理，不含 feedbackItems 与明文
    const stored = JSON.parse(localStorage.getItem(SUPPORT_STATE_KEY) || '{}')
    expect('feedbackItems' in stored).toBe(false)
    expect(localStorage.getItem(SUPPORT_STATE_KEY)).not.toContain('机密摘要')
    expect(localStorage.getItem(SUPPORT_STATE_KEY)).not.toContain('机密官方回复内容')
  })
})
