import { useEffect, useRef } from 'react'
import { App } from 'antd'
import { wsClient } from '@/services/websocket'
import { t } from '@/i18n'
import { useAppStore } from '@/store/appStore'

interface NotificationPayload {
  title: string
  body: string
  silent?: boolean
}

const TRIGGERS: Record<string, (data: any) => NotificationPayload | null> = {
  clip_completed: (d) => ({
    title: t('切片导出完成'),
    body: `${d.room_name || t('房间')} ${t('切片已就绪')}`,
  }),
  clip_failed: (d) => ({
    title: t('切片导出失败'),
    body: d.error || t('未知错误'),
  }),
  recording_started: (d) => d.success
    ? { title: t('录制已开始'), body: d.room_name || t('直播间'), silent: true }
    : { title: t('录制启动失败'), body: d.error || t('未知错误') },
  room_connect_finished: (d) => d.success
    ? null
    : { title: t('房间连接失败'), body: d.error || t('连接失败') },
  reconnect_failed: () => ({
    title: t('后端连接断开'),
    body: t('WebSocket 重连失败，请检查后端状态'),
  }),
  backend_crashed: () => ({
    title: t('后端无响应'),
    body: t('后端心跳超时，请在顶栏点击「重新连接」重启后端'),
  }),
  recording_stopped: (d) => ({
    title: d.reason === 'disk_full' ? t('磁盘空间不足') : t('录制已停止'),
    body: d.message || (d.room_name || t('房间')) + t('录制已停止'),
  }),
}

// 关键错误事件：即使窗口聚焦也必须通知，避免用户错过重要失败信息
const CRITICAL_EVENTS = new Set(['clip_failed', 'reconnect_failed', 'recording_stopped', 'backend_crashed'])

export function useNotifications() {
  const unsubsRef = useRef<(() => void)[]>([])
  // context 版 message：跟随 ConfigProvider 主题（暗色界面不会弹浅色气泡）。
  // 注意：`notificationBridge` 把 App.useApp() 包装成每次调用都返回新对象，
  // message 的引用**不稳定** ⇒ 绝不能写进 useEffect 依赖（会每次渲染重订阅，
  // “查启动错误 → 弹提示 → 状态变化 → 重渲染”会变成死循环）。
  const { message } = App.useApp()

  useEffect(() => {
    const triggers = Object.keys(TRIGGERS)

    for (const event of triggers) {
      const handler = (data: any) => {
        const factory = TRIGGERS[event]
        const payload = factory(data)
        if (!payload) return
        // 窗口聚焦时跳过非关键通知；关键错误事件始终通知
        if (document.hasFocus() && !CRITICAL_EVENTS.has(event)) return
        window.electronAPI?.showNotification?.(payload)
      }
      unsubsRef.current.push(wsClient.on(event as any, handler))
    }

    // backend-error 监听（返回单条注销函数，卸载时只注销自己，
    // 不再 removeBackendErrorListeners 全量清除误删其他模块的监听）
    let unsubBackendError: (() => void) | void = undefined
    if (window.electronAPI?.onBackendError) {
      unsubBackendError = window.electronAPI.onBackendError((error) => {
        if (error) {
          window.electronAPI?.showNotification?.({
            title: t('后端启动失败'),
            body: error,
          })
          // 主进程的 show-notification 在窗口聚焦时会直接 return：
          // 「后端没起来」这种致命信息必须同时走页面内提示，否则窗口在前台就丢了。
          message.error(t('后端启动失败：{error}', { error }), 8)
        }
      })
    }

    // 主动拉一次主进程缓存的启动错误：pythonDetectError 可能发生在
    // did-finish-load 之前（或窗口重建之后），只靠事件会永久丢掉它。
    let cancelled = false
    window.electronAPI?.getBackendError?.()
      .then((error) => {
        if (!cancelled && error) message.error(t('后端启动失败：{error}', { error }), 8)
      })
      .catch(() => {
        // 拿不到启动错误不影响主流程
      })

    // 后端进程意外退出：主进程在 handleBackendGone 里立即推送。
    // 没有这条通道时，前端要等 WS 心跳超时（约 3.5 分钟）才知道后端死了，
    // 期间所有按钮都还在正常渲染，用户只会以为「点了没反应」。
    let unsubBackendExited: (() => void) | void = undefined
    if (window.electronAPI?.onBackendExited) {
      unsubBackendExited = window.electronAPI.onBackendExited((payload) => {
        const reason = payload?.error
          || (typeof payload?.code === 'number' ? `exit=${payload.code}` : '')
        message.error(
          reason
            ? t('后端进程已意外退出（{reason}），正在自动重连…', { reason })
            : t('后端进程已意外退出，正在自动重连…'),
          8,
        )
        // 立刻把 UI 切到「已断开」并进入重连，而不是继续显示「已连接」。
        useAppStore.getState().setConnectionStatus('disconnected')
        void wsClient.reconnect()
      })
    }

    return () => {
      cancelled = true
      unsubsRef.current.forEach((fn) => fn())
      unsubsRef.current = []
      unsubBackendError?.()
      unsubBackendExited?.()
    }
  }, [])
}
