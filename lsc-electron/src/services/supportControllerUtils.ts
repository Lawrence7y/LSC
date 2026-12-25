import type { SupportAPI } from '@/types'
import { getSupportApi as _getSupportApi, getBusyReason, errorMessage } from '@/services/supportService'
import { useAppStore } from '@/store/appStore'

export { errorMessage, getBusyReason }

export function getSupportApi(): SupportAPI | undefined {
  return _getSupportApi()
}

export function getBusyNowReason(): ReturnType<typeof getBusyReason> {
  const s = useAppStore.getState()
  return getBusyReason(s.rooms, s.clips, s.continuousAnalysisStatus)
}
