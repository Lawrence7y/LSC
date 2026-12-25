import type { FeedbackItem } from '@/types'
/**
 * 更新与反馈的本机偏好与状态（仅存渲染进程 localStorage，不写后端 settings.json）。
 * 约定：
 * - 自动检查更新、反馈进度提醒默认关闭，由用户知情后开启。
 * - 记录 24h 限频时间戳、跳过版本、3 天稍后提醒、单次自动弹层已提示版本、反馈已读标记。
 */
export interface SupportPrefs {
  autoCheckUpdates: boolean
  autoCheckIntervalHours: number
  /** 允许自动弹出非遮罩更新浮层的最低优先级 */
  popupMinPriority: 'recommended' | 'important'
  progressNotifyEnabled: boolean
}

export interface SupportLocalState {
  lastAutoCheckAt: number
  /** 后台自动反馈进度联网查询的最近时间戳（4h 限频，跨重启持久化；用户手动刷新不写此字段） */
  lastProgressQueryAt: number
  skippedVersions: string[]
  remindLaterUntil: Record<string, number>
  autoPromptedVersions: string[]
  /** feedbackId -> 已读时的 updatedAt/createdAt 签名 */
  readFeedbackMarks: Record<string, string>
  /** feedbackId -> 已提醒过的进度签名（避免同一进展重复提醒） */
  notifiedFeedbackMarks: Record<string, string>
  /** 最近一次读取到的本机/同步反馈清单，供顶栏未读圆点与「我的反馈」共用同一份数据 */
  feedbackItems: FeedbackItem[]
}

export const SUPPORT_PREFS_KEY = 'lsc.support.prefs.v1'
export const SUPPORT_STATE_KEY = 'lsc.support.state.v1'
export const THREE_DAYS_MS = 3 * 24 * 60 * 60 * 1000
export const DAY_MS = 24 * 60 * 60 * 1000

export const DEFAULT_SUPPORT_PREFS: SupportPrefs = {
  autoCheckUpdates: false,
  autoCheckIntervalHours: 24,
  popupMinPriority: 'recommended',
  progressNotifyEnabled: false,
}

export const DEFAULT_SUPPORT_STATE: SupportLocalState = {
  lastAutoCheckAt: 0,
  lastProgressQueryAt: 0,
  skippedVersions: [],
  remindLaterUntil: {},
  autoPromptedVersions: [],
  readFeedbackMarks: {},
  notifiedFeedbackMarks: {},
  feedbackItems: [],
}

/** 显式字段白名单：feedbackItems（反馈摘要/回复内容）仅存在内存中，绝不写入 localStorage。 */
function toPersistedState(state: SupportLocalState): Omit<SupportLocalState, 'feedbackItems'> {
  return {
    lastAutoCheckAt: state.lastAutoCheckAt,
    lastProgressQueryAt: state.lastProgressQueryAt,
    skippedVersions: state.skippedVersions,
    remindLaterUntil: state.remindLaterUntil,
    autoPromptedVersions: state.autoPromptedVersions,
    readFeedbackMarks: state.readFeedbackMarks,
    notifiedFeedbackMarks: state.notifiedFeedbackMarks,
  }
}

function persistState(state: SupportLocalState): void {
  try {
    localStorage.setItem(SUPPORT_STATE_KEY, JSON.stringify(toPersistedState(state)))
  } catch {
    // 隐私模式 / 配额失败时仅保留内存态
  }
}

/** 读取持久化偏好；若历史版本曾写入 feedbackItems，初始化时剥离并立即重写清理该字段（保留原偏好设置）。 */
export function loadInitialSupportState(): SupportLocalState {
  let rawParsed: Record<string, unknown> = {}
  try {
    const raw = localStorage.getItem(SUPPORT_STATE_KEY)
    if (raw) rawParsed = JSON.parse(raw) as Record<string, unknown>
  } catch {
    rawParsed = {}
  }
  const hadLegacyItems = 'feedbackItems' in rawParsed
  if (hadLegacyItems) delete rawParsed.feedbackItems
  const merged: SupportLocalState = {
    ...DEFAULT_SUPPORT_STATE,
    ...(rawParsed as Partial<Omit<SupportLocalState, 'feedbackItems'>>),
    feedbackItems: [],
  }
  if (hadLegacyItems) persistState(merged)
  return merged
}

function safeReadPrefs(key: string, fallback: SupportPrefs): SupportPrefs {
  try {
    const raw = localStorage.getItem(key)
    if (!raw) return { ...fallback }
    return { ...fallback, ...(JSON.parse(raw) as Partial<SupportPrefs>) }
  } catch {
    return { ...fallback }
  }
}

function safeWrite(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // 隐私模式 / 配额失败时仅保留内存态
  }
}

type Listener = () => void

export function feedbackMark(item: { id: string; updatedAt?: string; createdAt: string }): string {
  return item.updatedAt || item.createdAt || item.id
}

class SupportPrefsStore {
  private prefs: SupportPrefs = safeReadPrefs(SUPPORT_PREFS_KEY, DEFAULT_SUPPORT_PREFS)
  private state: SupportLocalState = loadInitialSupportState()
  private listeners = new Set<Listener>()
  private snapshot = { prefs: this.prefs, state: this.state }

  private emit() {
    this.snapshot = { prefs: this.prefs, state: this.state }
    this.listeners.forEach((fn) => fn())
  }

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  getSnapshot = () => this.snapshot

  getPrefs(): SupportPrefs { return this.prefs }
  getState(): SupportLocalState { return this.state }

  setPrefs(patch: Partial<SupportPrefs>): SupportPrefs {
    this.prefs = { ...this.prefs, ...patch }
    safeWrite(SUPPORT_PREFS_KEY, this.prefs)
    this.emit()
    return this.prefs
  }

  setState(patch: Partial<SupportLocalState>): SupportLocalState {
    this.state = { ...this.state, ...patch }
    persistState(this.state)
    this.emit()
    return this.state
  }

  markSkipped(version: string) {
    const cur = this.state.skippedVersions
    if (!cur.includes(version)) {
      this.setState({ skippedVersions: [...cur, version].slice(-20) })
    }
  }

  clearSkipped(version: string) {
    if (this.state.skippedVersions.includes(version)) {
      this.setState({ skippedVersions: this.state.skippedVersions.filter((v) => v !== version) })
    }
  }

  markRemindLater(version: string, now = Date.now()) {
    // 重置该版本的已自动提示标记，保证 3 天后到期时确实可以再提示一次
    const nextPrompted = this.state.autoPromptedVersions.filter((v) => v !== version)
    this.setState({
      remindLaterUntil: { ...this.state.remindLaterUntil, [version]: now + THREE_DAYS_MS },
      autoPromptedVersions: nextPrompted,
      skippedVersions: this.state.skippedVersions.filter((v) => v !== version),
    })
  }

  markAutoPrompted(version: string) {
    const cur = this.state.autoPromptedVersions
    if (!cur.includes(version)) {
      this.setState({ autoPromptedVersions: [...cur, version].slice(-20) })
    }
  }

  markAutoChecked(now = Date.now()) {
    this.setState({ lastAutoCheckAt: now })
  }

  markProgressQueried(now = Date.now()) {
    this.setState({ lastProgressQueryAt: now })
  }

  markFeedbackNotified(idsAndMarks: Array<{ id: string; mark: string }>) {
    const next = { ...this.state.notifiedFeedbackMarks }
    for (const { id, mark } of idsAndMarks) next[id] = mark
    this.setState({ notifiedFeedbackMarks: next })
  }

  setFeedbackItems(items: FeedbackItem[]) {
    const safe = Array.isArray(items) ? items.slice(0, 200) : []
    this.setState({ feedbackItems: safe })
  }

  markFeedbackRead(idsAndMarks: Array<{ id: string; mark: string }>) {
    const next = { ...this.state.readFeedbackMarks }
    for (const { id, mark } of idsAndMarks) next[id] = mark
    this.setState({ readFeedbackMarks: next })
  }

  /** 仅测试用：清空内存与持久化状态 */
  resetForTests() {
    this.prefs = { ...DEFAULT_SUPPORT_PREFS }
    this.state = { ...DEFAULT_SUPPORT_STATE }
    safeWrite(SUPPORT_PREFS_KEY, this.prefs)
    persistState(this.state)
    this.emit()
  }
}

export const supportPrefsStore = new SupportPrefsStore()

export function priorityRank(p?: 'normal' | 'recommended' | 'important'): number {
  if (p === 'important') return 3
  if (p === 'recommended') return 2
  return 1
}

export function shouldAutoPrompt(opts: {
  version: string
  priority?: 'normal' | 'recommended' | 'important'
  prefs: SupportPrefs
  state: SupportLocalState
  busy: boolean
  now?: number
}): boolean {
  const now = opts.now ?? Date.now()
  const { prefs, state, version, busy } = opts
  const priority = opts.priority || 'normal'
  if (!prefs.autoCheckUpdates) return false
  if (priority === 'normal') return false
  if (busy) return false
  if (state.skippedVersions.includes(version)) return false
  if ((state.remindLaterUntil[version] || 0) > now) return false
  if (state.autoPromptedVersions.includes(version)) return false
  if (priorityRank(priority) < priorityRank(prefs.popupMinPriority)) return false
  return true
}

/**
 * 反馈是否有「用户尚未看过的新进展/回复」：
 * 刚提交且仍为 new、无回复、无更新时间的记录不算未读，避免首次提交被误报为新回复。
 */
export function hasUnseenFeedbackProgress(
  item: { id: string; status: string; reply?: string; updatedAt?: string; createdAt: string },
  readMarks: Record<string, string>,
): boolean {
  const hasReply = Boolean(item.reply && item.reply.trim())
  const statusAdvanced = item.status !== 'new'
  const hasUpdatedAt = Boolean(item.updatedAt && item.updatedAt !== item.createdAt)
  if (!hasReply && !statusAdvanced && !hasUpdatedAt) return false
  return readMarks[item.id] !== feedbackMark(item)
}

/** 使用统一的进展口径统计未读条数（新提交且无回复/无状态推进的新回执不计未读）。 */
export function countUnseenFeedback(
  items: Array<{ id: string; status: string; reply?: string; updatedAt?: string; createdAt: string }>,
  readMarks: Record<string, string>,
): number {
  if (!Array.isArray(items)) return 0
  return items.filter((it) => hasUnseenFeedbackProgress(it, readMarks)).length
}
