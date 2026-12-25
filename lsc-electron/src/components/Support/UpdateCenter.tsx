import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Button, App, Tag, Progress } from 'antd'
import {
  MessageOutlined,
  CloseOutlined,
  DownloadOutlined,
  ReloadOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
} from '@ant-design/icons'
import { useI18n } from '@/i18n'
import { useAppStore } from '@/store/appStore'
import { useUpdateSupportStore, scheduleAutoUpdateCheck, hasPendingFeedbackNotice } from '@/store/updateSupportStore'
import { supportPrefsStore, countUnseenFeedback } from '@/services/supportPrefs'
import { getBusyReason, getSupportApi } from '@/services/supportService'
import { openFeedbackModal, openSettingsSection } from '@/services/supportUiBus'
import { islandManager } from '@/services/notificationBridge'
import { isFeedbackNoticeOccluded } from '@/store/updateSupportStore'

export function priorityLabelKey(p?: 'normal' | 'recommended' | 'important'): string {
  if (p === 'important') return '重要更新'
  if (p === 'recommended') return '推荐更新'
  return '普通更新'
}

export function PriorityTag({ priority }: { priority?: 'normal' | 'recommended' | 'important' }) {
  const { t } = useI18n()
  return (
    <Tag color={priority === 'important' ? 'orange' : priority === 'recommended' ? 'cyan' : 'blue'} style={{ margin: 0 }}>
      {t(priorityLabelKey(priority))}
    </Tag>
  )
}

/** 共享的新版本说明与要点列表（顶栏浮层与设置页内联面板复用，避免内容漂移） */
export function UpdateHighlightsBlock({
  title,
  highlights,
  isStore,
}: {
  title?: string
  highlights?: string[]
  isStore?: boolean
}) {
  const { t } = useI18n()
  return (
    <>
      {title && (
        <div style={{ fontWeight: 600, marginBottom: 6, color: 'var(--text-primary)' }}>{title}</div>
      )}
      {highlights && highlights.length > 0 && (
        <ul style={{ margin: '0 0 10px 0', paddingLeft: 18, color: 'var(--text-secondary)', lineHeight: 1.6, maxHeight: 140, overflowY: 'auto' }}>
          {highlights.slice(0, 6).map((h, i) => (
            <li key={i} style={{ fontSize: 12 }}>{h}</li>
          ))}
        </ul>
      )}
      {isStore && (
        <div style={{ fontSize: 11, color: 'var(--text-tertiary)', marginBottom: 10, lineHeight: 1.5 }}>
          {t('商店版通过 Microsoft Store 获取更新，不会自动安装。若商店尚未显示新版，可稍后在商店中重试。')}
        </div>
      )}
    </>
  )
}

/** 字节数格式化：MB 保留一位小数（如 260.5 MB），去掉多余的 .0 */
export function formatDownloadBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '--'
  const trim = (v: number) => v.toFixed(1).replace(/\.0$/, '')
  if (bytes < 1024) return `${Math.round(bytes)} B`
  if (bytes < 1024 * 1024) return `${trim(bytes / 1024)} KB`
  return `${trim(bytes / (1024 * 1024))} MB`
}

/** 下载速度格式化（如 8.5 MB/s、512 KB/s） */
export function formatDownloadSpeed(bytesPerSecond: number | null | undefined): string {
  if (typeof bytesPerSecond !== 'number' || !Number.isFinite(bytesPerSecond) || bytesPerSecond <= 0) return ''
  const trim = (v: number) => v.toFixed(1).replace(/\.0$/, '')
  if (bytesPerSecond < 1024) return `${Math.round(bytesPerSecond)} B/s`
  if (bytesPerSecond < 1024 * 1024) return `${trim(bytesPerSecond / 1024)} KB/s`
  return `${trim(bytesPerSecond / (1024 * 1024))} MB/s`
}

/**
 * 仅当独立版 + 服务端下发可校验安装包直链 + 桥接提供下载入口时，
 * 才展示应用内下载/校验/安装控件；商店版与旧桥接一律走原有按钮。
 */
export function checkCanUseInAppUpdate(): boolean {
  const { info, update } = useUpdateSupportStore.getState()
  return info?.channel !== 'store'
    && Boolean(update?.available && update?.canInAppUpdate)
    && Boolean(info?.inAppUpdateSupported)
    && typeof getSupportApi()?.startUpdateDownload === 'function'
}

/**
 * 顶栏更新浮层与设置页「关于与更新」内联卡片共享的更新操作区：
 * 下载 → 校验 → 安装并重启，出错可重试，旁边始终保留官网下载页兜底入口。
 */
export function UpdateActionArea({ isStore, availableVersion }: { isStore: boolean; availableVersion: string }) {
  const { t } = useI18n()
  const { message } = App.useApp()
  const update = useUpdateSupportStore((s) => s.update)
  const downloadState = useUpdateSupportStore((s) => s.downloadState)
  const startInAppDownload = useUpdateSupportStore((s) => s.startInAppDownload)
  const cancelInAppDownload = useUpdateSupportStore((s) => s.cancelInAppDownload)
  const installDownloadedUpdate = useUpdateSupportStore((s) => s.installDownloadedUpdate)
  const openDownloadOrStore = useUpdateSupportStore((s) => s.openDownloadOrStore)
  const [actionBusy, setActionBusy] = useState<'start' | 'install' | 'open' | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)

  const canUseInAppUpdate = checkCanUseInAppUpdate()

  const handleOpenAction = async () => {
    setActionBusy('open')
    setActionError(null)
    try {
      const res = await openDownloadOrStore()
      if (!res.ok) {
        const err = res.error || t('打开更新页面失败，请稍后重试')
        setActionError(err)
        message.error(err)
      }
    } finally {
      setActionBusy(null)
    }
  }

  if (!canUseInAppUpdate) {
    if (!isStore && !availableVersion) return null
    return (
      <Button
        type="primary"
        size="small"
        aria-label={isStore ? t('打开商店') : t('前往下载')}
        icon={<DownloadOutlined />}
        loading={actionBusy === 'open'}
        onClick={() => { void handleOpenAction() }}
      >
        {isStore ? t('打开商店') : t('前往下载')}
      </Button>
    )
  }

  const phase = downloadState?.phase ?? 'idle'
  const totalBytes = downloadState?.totalBytes ?? update?.installerSize ?? null
  const sizeText = totalBytes && totalBytes > 0 ? formatDownloadBytes(totalBytes) : ''
  const percent = downloadState?.percent != null
    ? Math.max(0, Math.min(100, downloadState.percent))
    : (totalBytes && downloadState && totalBytes > 0
      ? Math.max(0, Math.min(100, (downloadState.receivedBytes / totalBytes) * 100))
      : null)
  const speedText = formatDownloadSpeed(downloadState?.bytesPerSecond)

  const handleStart = async () => {
    setActionBusy('start')
    setActionError(null)
    try {
      const res = await startInAppDownload()
      if (!res.ok) setActionError(res.error || t('下载更新失败，请稍后重试'))
    } finally {
      setActionBusy(null)
    }
  }

  const handleInstall = async () => {
    setActionBusy('install')
    setActionError(null)
    try {
      const res = await installDownloadedUpdate()
      if (!res.ok) setActionError(res.error || t('安装更新失败，请稍后重试'))
    } finally {
      setActionBusy(null)
    }
  }

  const renderPrimary = () => {
    switch (phase) {
      case 'downloading':
        return (
          <Button
            type="default"
            size="small"
            aria-label={t('取消下载')}
            icon={<CloseCircleOutlined />}
            onClick={() => { void cancelInAppDownload() }}
          >
            {t('取消下载')}
          </Button>
        )
      case 'verifying':
        return (
          <Button type="primary" size="small" loading disabled aria-label={t('正在校验安装包完整性 (SHA-256)...')}>
            {t('正在校验安装包完整性 (SHA-256)...')}
          </Button>
        )
      case 'ready':
        return (
          <Button
            type="primary"
            size="small"
            aria-label={t('立即安装并重启')}
            icon={<ReloadOutlined />}
            loading={actionBusy === 'install'}
            onClick={() => { void handleInstall() }}
          >
            {t('立即安装并重启')}
          </Button>
        )
      case 'installing':
        return (
          <Button type="primary" size="small" loading disabled aria-label={t('正在安装并重启...')}>
            {t('正在安装并重启...')}
          </Button>
        )
      case 'error':
        return (
          <Button
            type="primary"
            size="small"
            aria-label={t('重试下载')}
            icon={<ReloadOutlined />}
            loading={actionBusy === 'start'}
            onClick={() => { void handleStart() }}
          >
            {t('重试下载')}
          </Button>
        )
      default:
        return (
          <Button
            type="primary"
            size="small"
            aria-label={t('立即下载更新')}
            icon={<DownloadOutlined />}
            loading={actionBusy === 'start'}
            onClick={() => { void handleStart() }}
          >
            <span>{t('立即下载更新')}</span>
            {sizeText && <span style={{ marginLeft: 6, fontSize: 11, opacity: 0.85 }}>{sizeText}</span>}
          </Button>
        )
    }
  }

  const displayError = actionError || (phase === 'error' ? downloadState?.error : null)

  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 6, width: '100%' }}>
      {phase === 'downloading' && (
        <div style={{ width: '100%', maxWidth: 260 }}>
          <Progress
            percent={percent ?? 0}
            size="small"
            showInfo={false}
            strokeColor="var(--brand-400, #31b3ae)"
          />
          <div
            data-testid="update-download-progress"
            style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-secondary)', lineHeight: 1.4 }}
          >
            <span>
              {percent != null ? `${Math.round(percent)}% · ` : ''}
              {formatDownloadBytes(downloadState?.receivedBytes)} / {formatDownloadBytes(totalBytes)}
            </span>
            {speedText && <span>{speedText}</span>}
          </div>
        </div>
      )}
      {displayError && (
        <div role="alert" style={{ fontSize: 11, color: 'var(--state-error)', textAlign: 'right', lineHeight: 1.5, wordBreak: 'break-word' }}>
          {displayError}
        </div>
      )}
      <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6, justifyContent: 'flex-end' }}>
        {renderPrimary()}
        <Button
          type="link"
          size="small"
          style={{ padding: 0, fontSize: 11 }}
          aria-label={t('浏览器打开下载页')}
          loading={actionBusy === 'open'}
          onClick={() => { void handleOpenAction() }}
        >
          {t('浏览器打开下载页')}
        </Button>
      </div>
    </div>
  )
}

export function VersionBadgeWithPopover({ onOpenHelp }: { onOpenHelp?: () => void }) {
  const { t } = useI18n()
  const info = useUpdateSupportStore((s) => s.info)
  const update = useUpdateSupportStore((s) => s.update)
  const checking = useUpdateSupportStore((s) => s.checking)
  const lastError = useUpdateSupportStore((s) => s.lastManualError)
  const popoverOpen = useUpdateSupportStore((s) => s.popoverOpen)
  const setPopoverOpen = useUpdateSupportStore((s) => s.setPopoverOpen)
  const checkUpdate = useUpdateSupportStore((s) => s.checkUpdate)
  const skipVersion = useUpdateSupportStore((s) => s.skipVersion)
  const remindLater = useUpdateSupportStore((s) => s.remindLater)
  const wrapperRef = useRef<HTMLDivElement>(null)

  const currentVersion = info?.version || ''
  const availableVersion = update?.available && update.version ? update.version : ''
  const isStore = info?.channel === 'store'

  // 点击浮层外部关闭（非遮罩，不阻塞工作台操作）
  useEffect(() => {
    if (!popoverOpen) return
    const onDocMouseDown = (e: MouseEvent) => {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target as Node)) {
        setPopoverOpen(false)
      }
    }
    document.addEventListener('mousedown', onDocMouseDown)
    return () => document.removeEventListener('mousedown', onDocMouseDown)
  }, [popoverOpen, setPopoverOpen])

  const badgeLabel = availableVersion
    ? t('新版 v{version}', { version: availableVersion })
    : currentVersion
      ? `v${currentVersion}`
      : 'v--'

  return (
    <div ref={wrapperRef} style={{ position: 'relative', display: 'inline-flex', flexShrink: 0 }}>
      <button
        type="button"
        aria-label={t('版本与更新')}
        aria-expanded={popoverOpen}
        onClick={() => setPopoverOpen(!popoverOpen)}
        style={{
          height: 20,
          padding: '0 7px',
          borderRadius: 10,
          fontSize: 10,
          fontFamily: 'var(--font-mono)',
          fontWeight: 600,
          lineHeight: '18px',
          cursor: 'pointer',
          whiteSpace: 'nowrap',
          border: availableVersion
            ? '1px solid rgba(49, 179, 174, 0.55)'
            : '1px solid var(--border-hairline)',
          background: availableVersion ? 'rgba(49, 179, 174, 0.14)' : 'var(--surface-2)',
          color: availableVersion ? 'var(--brand-400)' : 'var(--text-tertiary)',
          transition: 'all 0.2s ease',
        }}
      >
        {badgeLabel}
      </button>

      {popoverOpen && (
        <div
          role="dialog"
          aria-label={t('版本与更新')}
          onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); setPopoverOpen(false) } }}
          style={{
            position: 'absolute',
            top: 'calc(100% + 12px)',
            left: 0,
            width: 348,
            padding: 16,
            borderRadius: 12,
            background: 'var(--bg-secondary, var(--surface-1))',
            border: '1px solid var(--border-default)',
            boxShadow: '0 12px 32px rgba(0, 0, 0, 0.28)',
            color: 'var(--text-primary)',
            zIndex: 1200,
            fontSize: 12,
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span style={{ fontWeight: 700, fontSize: 14 }}>
                {availableVersion ? t('发现新版本') : t('版本与更新')}
              </span>
              {update?.available && <PriorityTag priority={update.priority} />}
            </div>
            <Button type="text" size="small" icon={<CloseOutlined />} aria-label={t('关闭')} onClick={() => setPopoverOpen(false)} />
          </div>

          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', background: 'var(--bg-primary)', borderRadius: 8, padding: '8px 10px', marginBottom: 10 }}>
            {availableVersion ? (
              <>
                <div>
                  <div style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{t('当前版本')}</div>
                  <div style={{ fontFamily: 'var(--font-mono)', fontWeight: 600, fontSize: 13 }}>v{currentVersion || '--'}</div>
                </div>
                <div style={{ color: 'var(--text-tertiary)' }}>→</div>
                <div style={{ textAlign: 'right' }}>
                  <div style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{t('目标版本')}</div>
                  <div style={{ fontFamily: 'var(--font-mono)', fontWeight: 600, fontSize: 13, color: 'var(--brand-400)' }}>v{availableVersion}</div>
                </div>
              </>
            ) : (
              <div>
                <div style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{t('当前版本')}</div>
                <div style={{ fontFamily: 'var(--font-mono)', fontWeight: 600, fontSize: 13 }}>v{currentVersion || '--'}</div>
              </div>
            )}
          </div>

          {checking && (
            <div style={{ color: 'var(--text-secondary)', padding: '8px 0' }}>{t('正在检查更新...')}</div>
          )}

          {!checking && lastError && (
            <div role="alert" style={{ color: 'var(--state-error)', marginBottom: 10, lineHeight: 1.5, wordBreak: 'break-word' }}>
              {t('检查更新失败: {error}', { error: lastError })}
            </div>
          )}

          {!checking && !lastError && update && !update.available && (
            <div style={{ color: 'var(--state-success)', marginBottom: 10 }}>{t('✓ 当前已是最新版本')}</div>
          )}

          {availableVersion && (
            <UpdateHighlightsBlock title={update?.title} highlights={update?.highlights} isStore={isStore} />
          )}

          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 6, marginTop: 8 }}>
            <div style={{ display: 'flex', gap: 4 }}>
              {availableVersion ? (
                <>
                  <Button size="small" type="text" aria-label={t('跳过此版本')} onClick={() => skipVersion(availableVersion)}>{t('跳过此版本')}</Button>
                  <Button size="small" type="text" aria-label={t('稍后提醒')} icon={<ClockCircleOutlined />} onClick={() => remindLater(availableVersion)}>{t('稍后提醒')}</Button>
                </>
              ) : (
                <Button size="small" type="link" style={{ padding: 0 }} onClick={() => { setPopoverOpen(false); openSettingsSection('about'); onOpenHelp?.() }}>
                  {t('更新偏好设置')}
                </Button>
              )}
            </div>
            <div style={{ display: 'flex', gap: 6, flex: 1, justifyContent: 'flex-end' }}>
              <UpdateActionArea isStore={isStore} availableVersion={availableVersion} />
              <Button size="small" icon={<ReloadOutlined />} loading={checking} onClick={() => { void checkUpdate(true) }}>
                {t('检查更新')}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

export function FeedbackHeaderButton() {
  const { t } = useI18n()
  const snap = useSyncExternalStore(supportPrefsStore.subscribe, supportPrefsStore.getSnapshot)
  const unread = countUnseenFeedback(snap.state.feedbackItems, snap.state.readFeedbackMarks)

  useEffect(() => {
    let cancelled = false
    const api = getSupportApi()
    if (!api) return
    // 挂载时只读本机回执清单（refresh=false 不联网），供顶栏圆点使用
    api.listFeedback(false)
      .then((list) => {
        if (cancelled || !Array.isArray(list)) return
        supportPrefsStore.setFeedbackItems(list)
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [])

  return (
    <Button
      type="text"
      size="small"
      aria-label={unread > 0 ? t('反馈（有 {count} 条新进展）', { count: unread }) : t('反馈')}
      icon={
        <span style={{ position: 'relative', display: 'inline-flex' }}>
          <MessageOutlined style={{ fontSize: 13 }} />
          {unread > 0 && (
            <span
              data-testid="feedback-unread-dot"
              aria-label={t('有未读反馈进展')}
              style={{
                position: 'absolute',
                top: -2,
                right: -3,
                width: 6,
                height: 6,
                borderRadius: '50%',
                background: 'var(--state-error, #ff453a)',
                boxShadow: '0 0 0 1.5px var(--surface-1)',
              }}
            />
          )}
        </span>
      }
      onClick={() => openFeedbackModal()}
      style={{
        color: 'var(--text-secondary)',
        fontSize: 11,
        height: 26,
        padding: '0 8px',
        borderRadius: 'var(--radius-xs)',
        flexShrink: 0,
      }}
    >
      {t('反馈')}
    </Button>
  )
}

/** 挂载于 MainLayout：负责本地信息读取、空闲补弹、授权自动检查与授权反馈进度轮询。 */
export function UpdateSupportController() {
  const prefsSnap = useSyncExternalStore(supportPrefsStore.subscribe, supportPrefsStore.getSnapshot)
  const rooms = useAppStore((s) => s.rooms)
  const clips = useAppStore((s) => s.clips)
  const ca = useAppStore((s) => s.continuousAnalysisStatus)
  const settingsDrawerOpen = useAppStore((s) => s.settingsDrawerOpen)
  const setPopoverOpen = useUpdateSupportStore((s) => s.setPopoverOpen)
  const loadInfo = useUpdateSupportStore((s) => s.loadInfo)
  const bindDownloadProgress = useUpdateSupportStore((s) => s.bindDownloadProgress)
  const evaluateAutoPrompt = useUpdateSupportStore((s) => s.evaluateAutoPrompt)
  const syncFeedbackProgress = useUpdateSupportStore((s) => s.syncFeedbackProgress)
  const flushPendingFeedbackNotice = useUpdateSupportStore((s) => s.flushPendingFeedbackNotice)

  // 设置弹窗打开时关闭可能被遮罩挡住的顶栏更新浮层；关闭设置时绝不自动补弹（由 evaluateAutoPrompt 拦截遮挡期补弹）
  useEffect(() => {
    if (settingsDrawerOpen) setPopoverOpen(false)
  }, [settingsDrawerOpen, setPopoverOpen])

  useEffect(() => bindDownloadProgress(), [bindDownloadProgress])

  useEffect(() => {
    void loadInfo()
    const timer = window.setTimeout(() => {
      scheduleAutoUpdateCheck()
      void syncFeedbackProgress(false)
    }, 4000)
    const interval = window.setInterval(() => {
      scheduleAutoUpdateCheck()
      void syncFeedbackProgress(false)
    }, 60 * 60 * 1000)
    return () => {
      window.clearTimeout(timer)
      window.clearInterval(interval)
    }
  }, [loadInfo, syncFeedbackProgress])

  // 授权开启自动检查后立即检查一次（若频率允许）
  useEffect(() => {
    if (prefsSnap.prefs.autoCheckUpdates) scheduleAutoUpdateCheck()
  }, [prefsSnap.prefs.autoCheckUpdates, prefsSnap.prefs.autoCheckIntervalHours])

  // 忙碌结束 / 设置弹窗关闭后重新评估补弹（遮挡期 flush 内部也会兜底拒绝，不消费标记）
  useEffect(() => {
    const busy = getBusyReason(rooms, clips, ca)
    if (!busy && !settingsDrawerOpen) {
      evaluateAutoPrompt()
      flushPendingFeedbackNotice()
    }
  }, [rooms, clips, ca, settingsDrawerOpen, evaluateAutoPrompt, flushPendingFeedbackNotice])

  // 1) 业务通知释放后的自动补提示：只在已授权开启反馈进度提醒时订阅灵动岛。
  //    islandManager.subscribe 回调只在灵动岛状态变化时触发（房间播放头/DOM 更新不会触发它），开销极低。
  useEffect(() => {
    if (!prefsSnap.prefs.progressNotifyEnabled) return
    let active = true
    let timer: ReturnType<typeof setTimeout> | null = null
    const unsub = islandManager.subscribe(() => {
      if (!active) return
      if (timer) clearTimeout(timer)
      // 异步微延迟避开 islandManager.dismiss() 同一同步栈先 notify(null) 再 showItem(下一条排队业务通知) 的窗口
      timer = setTimeout(() => {
        timer = null
        if (!active) return
        flushPendingFeedbackNotice()
      }, 30)
    })
    return () => {
      active = false
      if (timer) clearTimeout(timer)
      unsub()
    }
  }, [prefsSnap.prefs.progressNotifyEnabled, flushPendingFeedbackNotice])

  // 2) 弹窗遮挡解除后的补提示：仅在「确有已授权且未读未提示项」且「当前正被 Modal 遮挡」时才挂定向 MutationObserver。
  //    只监听 body 的直接 childList（观察 ant-modal-root / wrap 挂载移除），不监听任何子树属性（杜绝播放头/性能数字/房间更新触发）。
  useEffect(() => {
    if (!prefsSnap.prefs.progressNotifyEnabled) return
    if (!isFeedbackNoticeOccluded() || !hasPendingFeedbackNotice()) return

    let active = true
    let timer: ReturnType<typeof setTimeout> | null = null
    const scheduleCheck = () => {
      if (!active || timer) return // timer 已在排队则合并，不重复生成任务
      timer = setTimeout(() => {
        timer = null
        if (!active) return
        // 若仍被遮挡或未满足条件，flush 自身会兜底返回不消费标记
        flushPendingFeedbackNotice()
      }, 50)
    }

    // 定向监听：
    // - 仅 .ant-modal-root 内的 childList 变化（最后一个 wrap 卸载移除），不是 document.body 子树全属性监听；
    // - 以及当前已存在 .ant-modal-wrap 的 style 隐藏属性（antd 关闭动画完成设置 display:none）；
    // 一旦 flush 后不再遮挡或无待提示项，useEffect 清理立即断开全部 observer。
    const observers: MutationObserver[] = []
    if (typeof MutationObserver !== 'undefined') {
      document.querySelectorAll('.ant-modal-root').forEach((root) => {
        const o = new MutationObserver(scheduleCheck)
        o.observe(root, { childList: true, subtree: true })
        observers.push(o)
      })
      // 若尚未出现 ant-modal-root（例如外部动态插入 portal 到 body），仅监听 body 第一层 childList 发现 root
      const bodyO = new MutationObserver(() => {
        const roots = document.querySelectorAll('.ant-modal-root')
        if (roots.length > 0) {
          // 让 React 状态触发下一次精确绑定；同时先做一次检查
          scheduleCheck()
        }
      })
      bodyO.observe(document.body, { childList: true, subtree: false })
      observers.push(bodyO)

      document.querySelectorAll('.ant-modal-wrap').forEach((wrap) => {
        const o = new MutationObserver(scheduleCheck)
        o.observe(wrap, { childList: true, attributes: true, attributeFilter: ['style'] })
        observers.push(o)
      })
    }

    return () => {
      active = false
      if (timer) clearTimeout(timer)
      observers.forEach((o) => o.disconnect())
    }
  }, [prefsSnap.prefs.progressNotifyEnabled, prefsSnap.state.feedbackItems, prefsSnap.state.readFeedbackMarks, settingsDrawerOpen, flushPendingFeedbackNotice])

  return null
}
