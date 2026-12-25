import { create } from 'zustand'
import type { SupportInfo, SupportUpdateCheckResult, UpdateDownloadState } from '@/types'
import { getSupportApi, getBusyNowReason } from '@/services/supportControllerUtils'
import { supportPrefsStore, shouldAutoPrompt } from '@/services/supportPrefs'
import { feedbackMark, hasUnseenFeedbackProgress } from '@/services/supportPrefs'
import { friendlyBridgeError } from '@/services/supportService'
import { emitPillToast } from '@/components/Layout/PillNotification'
import { islandManager } from '@/services/notificationBridge'
import { t } from '@/i18n'
import { useAppStore } from '@/store/appStore'

function useAppStoreSettingsOpen(): boolean {
  return Boolean(useAppStore.getState().settingsDrawerOpen)
}

/** 顶栏灵动岛是否被设置 Modal、反馈 Modal 或其他可见 Modal 遮挡（含关闭动画未结束阶段） */
export function isFeedbackNoticeOccluded(): boolean {
  if (typeof document === 'undefined') return Boolean(useAppStoreSettingsOpen())
  if (useAppStoreSettingsOpen()) return true
  // ant-modal-wrap 仅在关闭动画彻底结束后移除（或设置 display:none）
  const wraps = document.querySelectorAll('.ant-modal-wrap')
  for (const wrap of Array.from(wraps)) {
    if ((wrap as HTMLElement).style?.display !== 'none') return true
  }
  return false
}

export function hasPendingFeedbackNotice(): boolean {
  const { prefs, state } = supportPrefsStore.getSnapshot()
  if (!prefs.progressNotifyEnabled) return false
  return state.feedbackItems.some((it) =>
    hasUnseenFeedbackProgress(it, state.readFeedbackMarks) &&
    state.notifiedFeedbackMarks[it.id] !== feedbackMark(it)
  )
}

export interface UpdateSupportStoreState {
  info: SupportInfo | null
  infoLoaded: boolean
  update: SupportUpdateCheckResult | null
  /** 最新一次检查结果的来源；只有后台自动检查结果允许自动补弹浮层 */
  updateSource: 'manual' | 'auto' | null
  checking: boolean
  lastManualError: string | null
  popoverOpen: boolean
  setPopoverOpen: (open: boolean) => void
  loadInfo: () => Promise<void>
  /** 检查更新：manual=true 时无论结果如何都会返回可展示反馈；后台自动检查失败静默。 */
  checkUpdate: (manual: boolean) => Promise<{ ok: boolean; available: boolean; error?: string }>
  /** 当前应用内下载/校验/安装状态；仅独立版桥接可用时由进度推送维护 */
  downloadState: UpdateDownloadState | null
  setDownloadState: (state: UpdateDownloadState | null) => void
  /** 订阅主进程下载进度推送，并在挂载时读取一次当前状态；返回清理函数 */
  bindDownloadProgress: () => () => void
  startInAppDownload: () => Promise<{ ok: boolean; error?: string }>
  cancelInAppDownload: () => Promise<void>
  installDownloadedUpdate: () => Promise<{ ok: boolean; error?: string }>
  openDownloadOrStore: () => Promise<{ ok: boolean; error?: string }>
  skipVersion: (version: string) => void
  remindLater: (version: string) => void
  /** 若当前空闲且存在满足提醒策略且未提示过的版本，则自动打开非遮罩浮层（一次）。 */
  evaluateAutoPrompt: () => void
  /** 授权进度提醒开启后调用：本地先读，按授权频率联网同步并用灵动岛轻提示；关闭授权/未配置时不联网。 */
  syncFeedbackProgress: (forceNetwork?: boolean) => Promise<void>
  /** 忙碌或业务通知占用解除后，用已缓存的共享 feedbackItems 补发未提醒的新进展（不额外联网）。 */
  flushPendingFeedbackNotice: () => void
}

export const PROGRESS_SYNC_INTERVAL_MS = 4 * 60 * 60 * 1000

// 并发去重与过期响应丢弃：模块级在途请求与单调递增请求序号
let progressSyncInFlight: Promise<void> | null = null
let progressRequestSeq = 0

export const useUpdateSupportStore = create<UpdateSupportStoreState>((set, get) => ({
  info: null,
  infoLoaded: false,
  update: null,
  updateSource: null,
  checking: false,
  lastManualError: null,
  popoverOpen: false,
  downloadState: null,

  setPopoverOpen: (open) => set({ popoverOpen: open }),

  setDownloadState: (state) => set({ downloadState: state }),

  bindDownloadProgress: () => {
    const api = getSupportApi()
    if (!api) return () => {}
    let active = true
    let unsub: () => void = () => {}
    if (typeof api.onUpdateDownloadProgress === 'function') {
      try {
        unsub = api.onUpdateDownloadProgress((state) => {
          if (active) set({ downloadState: state })
        })
      } catch {
        // 桥接订阅失败时保持空清理，不影响其余更新能力
      }
    }
    if (typeof api.getUpdateDownloadState === 'function') {
      void api.getUpdateDownloadState()
        .then((state) => {
          if (active && state) set({ downloadState: state })
        })
        .catch(() => {})
    }
    return () => {
      active = false
      unsub()
    }
  },

  startInAppDownload: async () => {
    const api = getSupportApi()
    if (typeof api?.startUpdateDownload !== 'function') {
      const error = t('当前环境不支持应用内下载更新')
      set({ downloadState: { phase: 'error', receivedBytes: 0, totalBytes: null, percent: null, bytesPerSecond: null, error } })
      return { ok: false, error }
    }
    try {
      const state = await api.startUpdateDownload()
      set({ downloadState: state })
      return { ok: true }
    } catch (err) {
      const error = friendlyBridgeError(err, t('下载更新失败，请稍后重试'))
      set({ downloadState: { phase: 'error', receivedBytes: 0, totalBytes: null, percent: null, bytesPerSecond: null, error } })
      return { ok: false, error }
    }
  },

  cancelInAppDownload: async () => {
    const api = getSupportApi()
    if (typeof api?.cancelUpdateDownload !== 'function') return
    try {
      await api.cancelUpdateDownload()
    } catch (err) {
      const error = friendlyBridgeError(err, t('取消下载失败，请稍后重试'))
      set({ downloadState: { phase: 'error', receivedBytes: 0, totalBytes: null, percent: null, bytesPerSecond: null, error } })
    }
  },

  installDownloadedUpdate: async () => {
    // 绝不中断录制/导出/分析/收尾：先查忙碌原因，忙碌时只提示，不调用安装桥接
    const busy = getBusyNowReason()
    if (busy === 'recording') {
      return { ok: false, error: t('当前正在录制，请先停止录制后再安装更新') }
    }
    if (busy === 'exporting') {
      return { ok: false, error: t('当前正在导出切片，请等待导出完成后再安装更新') }
    }
    if (busy === 'analyzing' || busy === 'finalizing') {
      return { ok: false, error: t('当前正在进行 AI 分析，请等待完成后再安装更新') }
    }
    const api = getSupportApi()
    if (typeof api?.installDownloadedUpdate !== 'function') {
      const error = t('当前环境不支持应用内安装更新')
      set({ downloadState: { phase: 'error', receivedBytes: 0, totalBytes: null, percent: null, bytesPerSecond: null, error } })
      return { ok: false, error }
    }
    try {
      set({ downloadState: { phase: 'installing', receivedBytes: 0, totalBytes: null, percent: null, bytesPerSecond: null } })
      await api.installDownloadedUpdate()
      return { ok: true }
    } catch (err) {
      const error = friendlyBridgeError(err, t('安装更新失败，请稍后重试'))
      set({ downloadState: { phase: 'error', receivedBytes: 0, totalBytes: null, percent: null, bytesPerSecond: null, error } })
      return { ok: false, error }
    }
  },
  loadInfo: async () => {
    const api = getSupportApi()
    if (!api) {
      let fallbackVersion = ''
      try {
        fallbackVersion = await window.electronAPI?.getAppVersion?.() || ''
      } catch {
        fallbackVersion = ''
      }
      set({
        info: fallbackVersion
          ? { version: fallbackVersion, channel: 'standalone', configured: false }
          : null,
        infoLoaded: true,
      })
      return
    }
    try {
      const info = await api.getInfo()
      set({ info, infoLoaded: true })
    } catch {
      set({ infoLoaded: true })
    }
  },

  checkUpdate: async (manual) => {
    // 每次新检查都清掉上一版本的下载进度，避免残留旧进度误导
    set({ downloadState: null })
    const api = getSupportApi()
    const source: 'manual' | 'auto' = manual ? 'manual' : 'auto'
    if (!api) {
      const err = t('当前环境不支持在线检查更新')
      if (manual) set({ lastManualError: err, update: null, updateSource: source })
      return { ok: false, available: false, error: err }
    }
    if (get().checking) {
      return { ok: false, available: false, error: t('正在检查更新，请稍候') }
    }
    set({ checking: true, lastManualError: null, updateSource: source })
    try {
      // 本地频道信息可能尚未加载，先确保 info
      if (!get().info) await get().loadInfo()
      const result = await api.checkUpdate()
      const info = get().info
      const isDuplicate = result.available && result.version && info?.version && result.version === info.version
      const nextUpdate: SupportUpdateCheckResult = isDuplicate ? { ...result, available: false } : result
      set({ update: nextUpdate, updateSource: source })
      if (!manual) supportPrefsStore.markAutoChecked()
      set({ checking: false })
      // 只有后台自动检查（且已开启授权）才允许自动补弹；手动检查结果绝不触发补弹
      if (!manual) get().evaluateAutoPrompt()
      return { ok: true, available: Boolean(nextUpdate.available) }
    } catch (err) {
      // 自动检查失败后台静默，并清空旧的更新可用展示，避免残留旧版本或旧下载链接误导
      if (!manual) {
        supportPrefsStore.markAutoChecked()
        set({ checking: false, update: null, updateSource: 'auto' })
        return { ok: false, available: false, error: friendlyBridgeError(err, '') }
      }
      const msg = friendlyBridgeError(err, t('检查更新失败，请检查网络后重试'))
      // 手动失败同样清空过期的可用新版本缓存，避免拿旧链接下载
      set({ checking: false, lastManualError: msg, update: null, updateSource: 'manual' })
      return { ok: false, available: false, error: msg }
    }
  },

  openDownloadOrStore: async () => {
    const api = getSupportApi()
    if (!api) {
      return { ok: false, error: t('当前环境不支持打开更新页面') }
    }
    try {
      await api.openUpdate()
      return { ok: true }
    } catch (err) {
      return { ok: false, error: friendlyBridgeError(err, t('打开更新页面失败，请稍后重试')) }
    }
  },

  skipVersion: (version) => {
    if (!version) {
      set({ popoverOpen: false })
      return
    }
    supportPrefsStore.markSkipped(version)
    // 顶栏浮层与设置内联卡片共用同一份 store 行为：立即收起当前结果，手动再次检查仍可重新获取
    set({ popoverOpen: false, update: null, downloadState: null })
  },

  remindLater: (version) => {
    if (!version) {
      set({ popoverOpen: false })
      return
    }
    supportPrefsStore.markRemindLater(version)
    set({ popoverOpen: false, update: null, downloadState: null })
  },

  evaluateAutoPrompt: () => {
    const { update, updateSource, popoverOpen } = get()
    // 只有最近一次后台自动检查的结果才允许在忙闲切换时补弹
    if (updateSource !== 'auto' || popoverOpen || !update?.available || !update.version) return
    // 设置弹窗或反馈弹窗打开时顶栏浮层会被遮挡，不弹也不消耗本版本的一次提醒机会
    if (typeof document !== 'undefined') {
      if (useAppStoreSettingsOpen() || document.querySelector('.ant-modal-wrap:not([style*="display: none"])')) return
    }
    const { prefs, state } = supportPrefsStore.getSnapshot()
    const busy = Boolean(getBusyNowReason())
    if (shouldAutoPrompt({
      version: update.version,
      priority: update.priority,
      prefs,
      state,
      busy,
    })) {
      supportPrefsStore.markAutoPrompted(update.version)
      set({ popoverOpen: true })
    }
  },

  syncFeedbackProgress: async (forceNetwork = false) => {
    const api = getSupportApi()
    if (!api || !supportPrefsStore.getPrefs().progressNotifyEnabled) return

    // 仅首次尚未读取本地信息时通过 loadInfo 获取一次（不在每次同步里重复调 getInfo）
    if (!get().infoLoaded) {
      await get().loadInfo()
      if (!supportPrefsStore.getPrefs().progressNotifyEnabled) return
    }

    const prefState = supportPrefsStore.getState()
    const now = Date.now()
    const canNetworkByInterval = forceNetwork || now - prefState.lastProgressQueryAt >= PROGRESS_SYNC_INTERVAL_MS
    // 服务未配置（configured=false）时不发起联网查询
    const isConfigured = get().info?.configured === true
    const shouldQueryNetwork = canNetworkByInterval && isConfigured

    // 已有在途请求时复用同一个 Promise（不重复发请求；同步占位保证并发去重正确）
    if (progressSyncInFlight) {
      await progressSyncInFlight
      return
    }
    if (!supportPrefsStore.getPrefs().progressNotifyEnabled) return

    if (!shouldQueryNetwork) {
      // 本地读取（refresh=false 不联网）：刷新共享 feedbackItems（红点）后用缓存尝试补提示
      try {
        const local = await api.listFeedback(false)
        if (Array.isArray(local)) supportPrefsStore.setFeedbackItems(local)
      } catch {
        // 本地读取失败则沿用内存缓存
      }
      if (!supportPrefsStore.getPrefs().progressNotifyEnabled) return
      get().flushPendingFeedbackNotice()
      return
    }

    let releaseDone!: () => void
    const donePromise = new Promise<void>((r) => { releaseDone = r })
    progressSyncInFlight = donePromise
    progressRequestSeq += 1
    const mySeq = progressRequestSeq
    try {
      supportPrefsStore.markProgressQueried(Date.now())
      const list = await api.listFeedback(true)
      if (mySeq !== progressRequestSeq || !Array.isArray(list)) return
      supportPrefsStore.setFeedbackItems(list)
      if (!supportPrefsStore.getPrefs().progressNotifyEnabled) return
      get().flushPendingFeedbackNotice()
    } catch {
      // 后台同步失败静默
    } finally {
      if (progressSyncInFlight === donePromise) progressSyncInFlight = null
      releaseDone()
    }
  },

  flushPendingFeedbackNotice: () => {
    const { prefs, state } = supportPrefsStore.getSnapshot()
    if (!prefs.progressNotifyEnabled) return
    // 设置 / 反馈等 Modal 正在遮挡顶栏灵动岛时不弹也不消费标记，待关闭动画完成后再补提示
    if (isFeedbackNoticeOccluded()) return
    // 忙碌（录制、导出、分析或收尾）时不弹也不消费 notifiedFeedbackMarks，等解除后再补
    if (getBusyNowReason()) return
    // 灵动岛当前有任意通知（包括另一条 info）正在展示或等待释放时不发出提示、不消费标记，等队列完全释放后再补
    const current = islandManager.getCurrent()
    if (current) return

    const unreadItems = state.feedbackItems.filter((it) => {
      // 使用真实 readFeedbackMarks：用户已读或已在「我的反馈」看过的条目不提醒
      if (!hasUnseenFeedbackProgress(it, state.readFeedbackMarks)) return false
      // 已经针对同一进展版本提醒过的不再重复提醒
      return state.notifiedFeedbackMarks[it.id] !== feedbackMark(it)
    })
    if (unreadItems.length === 0) return

    emitPillToast({
      id: 'support-feedback-progress',
      type: 'info',
      message: t('你有 {count} 条反馈进度更新，可在「我的反馈」中查看', { count: unreadItems.length }),
      duration: 6,
    })
    // 仅在真正发出提示之后记录 notifiedFeedbackMarks
    supportPrefsStore.markFeedbackNotified(unreadItems.map((it) => ({ id: it.id, mark: feedbackMark(it) })))
  },
}))

/** 应用启动后延迟触发一次授权内的自动检查（默认关闭，24h 限频）。 */
export function scheduleAutoUpdateCheck(now = Date.now()): boolean {
  const { prefs, state } = supportPrefsStore.getSnapshot()
  if (!prefs.autoCheckUpdates) return false
  const intervalMs = Math.max(24, prefs.autoCheckIntervalHours || 24) * 60 * 60 * 1000
  if (now - state.lastAutoCheckAt < intervalMs) return false
  // 先同步占用本次额度，避免并发定时器在请求未完成时重复触发；失败由后台静默策略处理
  supportPrefsStore.markAutoChecked(now)
  void useUpdateSupportStore.getState().checkUpdate(false)
  return true
}
