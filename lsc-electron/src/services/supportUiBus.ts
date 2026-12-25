export type FeedbackModalPrefill = {
  kind?: 'bug' | 'suggestion' | 'other'
  category?: string
  description?: string
  tab?: 'submit' | 'mine'
}

export const OPEN_FEEDBACK_EVENT = 'lsc:open-feedback'
export const OPEN_SETTINGS_SECTION_EVENT = 'lsc:open-settings-section'

/** 跨弹窗定位目标：在 Settings 首次挂载前事件已派发时，由 Settings 挂载后消费 */
let pendingSettingsSection: 'about' | 'help' | null = null

export function openFeedbackModal(prefill?: FeedbackModalPrefill): void {
  if (typeof window === 'undefined') return
  window.dispatchEvent(new CustomEvent(OPEN_FEEDBACK_EVENT, { detail: prefill || {} }))
}

export function openSettingsSection(sectionId: 'about' | 'help'): void {
  if (typeof window === 'undefined') return
  pendingSettingsSection = sectionId
  window.dispatchEvent(new CustomEvent(OPEN_SETTINGS_SECTION_EVENT, { detail: { sectionId } }))
}

export function consumePendingSettingsSection(): 'about' | 'help' | null {
  const value = pendingSettingsSection
  pendingSettingsSection = null
  return value
}
