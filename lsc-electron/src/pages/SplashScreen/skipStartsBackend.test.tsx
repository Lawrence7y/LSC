import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

/**
 * BUG-01 前端守卫：启动页「跳过」必须真的把后端拉起来。
 *
 * 旧实现里该按钮只调 `onReady()` 把遮罩收起来，后端根本没启动 —— 用户点完看到
 * 的是「无法连接到后端服务」，所谓「部分功能不可用」实际是「全部不可用」。
 */

vi.mock('@/i18n', () => ({
  useI18n: () => ({ t: (s: string) => s }),
}))

import SplashScreen from './index'

function stubApi(overrides: Record<string, unknown> = {}) {
  const api = {
    startDegradedBackend: vi.fn(() => Promise.resolve({ started: true })),
    installDependencies: vi.fn(() => Promise.resolve({ success: true })),
    checkDependencies: vi.fn(() => Promise.resolve({ success: true, data: null })),
    ...overrides,
  }
  ;(window as any).electronAPI = api
  return api
}

describe('BUG-01 启动页跳过', () => {
  beforeEach(() => {
    ;(window as any).electronAPI = undefined
  })
  afterEach(() => {
    ;(window as any).electronAPI = undefined
  })

  it('点「跳过」会调用 startDegradedBackend 并收起启动页', async () => {
    const api = stubApi()
    const onReady = vi.fn()
    render(<SplashScreen onReady={onReady} autoCheck={false} initialStatus="error" initialError="安装失败" />)

    await userEvent.click(screen.getByRole('button', { name: /跳过/ }))

    await waitFor(() => expect(api.startDegradedBackend).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1))
  })

  it('核心组件缺失时不假装成功：留在启动页并显示原因', async () => {
    stubApi({
      startDegradedBackend: vi.fn(() =>
        Promise.resolve({ started: false, error: '核心运行组件缺失，无法启动' }),
      ),
    })
    const onReady = vi.fn()
    render(<SplashScreen onReady={onReady} autoCheck={false} initialStatus="error" initialError="安装失败" />)

    await userEvent.click(screen.getByRole('button', { name: /跳过/ }))

    await waitFor(() => expect(onReady).not.toHaveBeenCalled())
    expect(await screen.findByText('核心运行组件缺失，无法启动')).toBeTruthy()
  })

  it('旧版主进程没有该 IPC 时退化为原行为，不卡死用户', async () => {
    stubApi({ startDegradedBackend: undefined })
    const onReady = vi.fn()
    render(<SplashScreen onReady={onReady} autoCheck={false} initialStatus="error" initialError="安装失败" />)

    await userEvent.click(screen.getByRole('button', { name: /跳过/ }))

    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1))
  })
})
