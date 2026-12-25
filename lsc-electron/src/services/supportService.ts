import type {
  FeedbackItem,
  RoomSession,
  SupportAPI,
  SupportInfo,
  SupportUpdateCheckResult,
} from '@/types'
import { useAppStore } from '@/store/appStore'

export function getSupportApi(): SupportAPI | undefined {
  if (typeof window === 'undefined') return undefined
  const api = window.electronAPI?.support
  if (!api) return undefined
  const required: Array<keyof SupportAPI> = [
    'getInfo', 'checkUpdate', 'openUpdate', 'previewLogs', 'submitFeedback', 'listFeedback',
  ]
  if (required.some((k) => typeof api[k] !== 'function')) return undefined
  return api
}

export function errorMessage(err: unknown): string {
  if (err instanceof Error && err.message) return err.message
  if (typeof err === 'string' && err.trim()) return err
  return ''
}

/**
 * 剥离 Electron IPC invoke reject 自带的英文包装前缀，例如：
 * "Error invoking remote method 'support:check-update': SupportServiceError: 网络超时"
 * → "网络超时"
 */
export function cleanBridgeErrorText(raw: string): string {
  let s = String(raw || '').trim()
  for (let i = 0; i < 6; i++) {
    const before = s
    s = s.replace(/^Error invoking remote method\s+['"][^'"]*['"]\s*:\s*/i, '').trim()
    s = s.replace(/^Error:\s*Error invoking remote method\s+['"][^'"]*['"]\s*:\s*/i, '').trim()
    s = s.replace(/^(?:SupportServiceError|Error|TypeError|RangeError)\s*:\s*/i, '').trim()
    if (s === before) break
  }
  return s
}

/** 主进程未接入 support 或 reject 时给用户的脱敏提示（去除 IPC 前缀、URL、换行与超长内容）。 */
export function friendlyBridgeError(err: unknown, fallback: string): string {
  const raw = cleanBridgeErrorText(errorMessage(err))
  if (!raw) return fallback
  const sanitized = sanitizeSummary(raw, 160)
  return sanitized || fallback
}

/**
 * 提取繁忙原因：录制、录制启动/排队、导出（排队/导出中）、AI/持续分析运行/收尾。
 * 返回 null 表示当前空闲，可弹非遮罩更新浮层。
 */
export function getBusyReason(
  rooms: Pick<RoomSession, 'is_recording' | 'is_recording_starting' | 'is_recording_queued'>[],
  clips: Array<{ export_status?: string }>,
  continuousAnalysis: { running?: boolean; phase?: string; status?: string } | null,
): 'recording' | 'exporting' | 'analyzing' | 'finalizing' | null {
  if (rooms.some((r) => r.is_recording || r.is_recording_starting || r.is_recording_queued)) {
    return 'recording'
  }
  if (clips.some((c) => c.export_status === 'queued' || c.export_status === 'exporting')) {
    return 'exporting'
  }
  const phase = String(continuousAnalysis?.phase || continuousAnalysis?.status || '')
  if (phase === 'finalizing' || phase === 'stopping') return 'finalizing'
  if (continuousAnalysis?.running || phase === 'running') return 'analyzing'
  return null
}

export function isBusyNow(): boolean {
  const s = useAppStore.getState()
  return getBusyReason(s.rooms, s.clips, s.continuousAnalysisStatus) !== null
}

/**
 * 脱敏摘要：去 URL、本机绝对路径、凭证/token/cookie 片段、控制字符与房间名，限制长度。
 */
export function sanitizeSummary(input: string, maxLen = 160): string {
  let s = String(input || '')
  // 去掉 URL（含 query / 房间号）
  s = s.replace(/(?:https?|wss?):\/\/[^\s，。；;、)'"<>]+/gi, '[url]')
  // 去掉 Windows / Unix 路径
  s = s.replace(/[a-zA-Z]:\\[^\s，。；;)'"]+/g, '[path]')
  s = s.replace(/\/(?:Users|home|var|tmp)\/[^\s，。；;)'"]+/g, '[path]')
  // 凭证类片段
  s = s.replace(/(?:token|cookie|authorization|password|passwd|secret|sessdata|bili_jct)\s*[=:：]\s*[^\s,;，；]+/gi, '[redacted]')
  s = s.replace(/[A-Za-z0-9_-]{32,}/g, '[id]')
  s = s.replace(/[\r\n\t]+/g, ' ').replace(/\s{2,}/g, ' ').trim()
  if (s.length > maxLen) s = `${s.slice(0, Math.max(0, maxLen - 1))}…`
  return s
}

export interface RoomErrorPrefill {
  platform: string
  summary: string
}

/** 已知错误码/失败类型的受控中文文案（绝不回传 last_error 原文、URL、主播名或凭证） */
const CONTROLLED_ERROR_TEXT: Record<string, string> = {
  AUTH_REQUIRED: '平台登录凭证缺失或需要重新登录',
  AUTH_EXPIRED: '平台登录凭证已过期',
  OFFLINE: '直播间未开播或直播已结束',
  NOT_LIVE: '直播间未开播',
  unsupported_url: '直播间链接不受支持',
  restricted: '直播间或平台访问受限（可能需要登录或地区权限）',
  parse_failed: '直播间流地址解析失败',
  RATE_LIMIT: '平台接口请求过于频繁，暂时被限流',
  TIMEOUT: '连接或解析请求超时',
  NETWORK_ERROR: '网络连接失败或请求被中断',
  STREAM_EXPIRED: '直播流地址已过期，需重新拉流',
  MSE_ERROR: '播放器媒体流解码或缓冲异常',
  NO_PREVIEW: '预览流未正常建立',
}

/** 仅允许干净的标准错误码（字母/数字/下划线），拒绝包含 URL、昵称或自由文本的内容。 */
export function safeErrorCode(code: unknown): string {
  const s = String(code || '').trim()
  return /^[A-Za-z][A-Za-z0-9_]{1,39}$/.test(s) ? s : ''
}

/** 房间错误快捷反馈预填：只用已知平台和受控错误码文案，绝不拼接原始 last_error。 */
export function buildRoomErrorPrefill(room: {
  platform?: string | null
  platform_name?: string | null
  pipeline_health?: { failure_kind?: string | null } | null
  error_code?: string
}): RoomErrorPrefill {
  const rawPlatform = String(room.platform_name || room.platform || '').trim()
  // 平台名若异常夹带 URL 或符号则回退到 platform id
  const safePlatformName = rawPlatform && !/[:/\\\s?=&]/.test(rawPlatform) ? rawPlatform.slice(0, 24) : (String(room.platform || '未知平台').replace(/[^a-zA-Z0-9_-]/g, '').slice(0, 24) || '未知平台')
  const platformLabel = safePlatformName || '未知平台'
  const failureKind = String(room.pipeline_health?.failure_kind || '').trim().toUpperCase()
  const code = safeErrorCode(room.error_code).toUpperCase()
  const mapped = (code && CONTROLLED_ERROR_TEXT[code])
    || (failureKind && CONTROLLED_ERROR_TEXT[failureKind])
    || (code ? '平台返回错误码' : failureKind ? '平台解析或连接失败' : '房间连接或预览异常')
  const codeSuffix = code || failureKind
    ? `（错误类型：${code || failureKind}）`
    : ''
  const summary = `平台：${platformLabel}\n错误摘要：${mapped}${codeSuffix}`.slice(0, 300)
  return { platform: platformLabel, summary }
}

export const MAX_SCREENSHOTS = 3
export const MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024

export interface ScreenshotAttachment {
  id: string
  dataUrl: string
  name: string
}

const ALLOWED_IMAGE_MIMES = new Set(['image/png', 'image/jpeg', 'image/jpg'])

/** 将图片文件规范化为 PNG/JPEG data URL（非目标格式时尝试 canvas 转码）；不做压缩降质，编码后超过 2MiB 直接拒绝。 */
export async function fileToScreenshot(file: File | Blob): Promise<ScreenshotAttachment> {
  const type = (file.type || '').toLowerCase()
  if (type && !ALLOWED_IMAGE_MIMES.has(type)) {
    throw new Error('unsupported_image_type')
  }
  const dataUrl = await readAsDataUrl(file)
  const normalized = await normalizeDataUrl(dataUrl, type)
  const approxBytes = Math.ceil((normalized.length - normalized.indexOf(',') - 1) * 0.75)
  if (approxBytes > MAX_SCREENSHOT_BYTES) {
    throw new Error('image_too_large')
  }
  return {
    id: `shot_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
    dataUrl: normalized,
    name: (file as File).name || 'screenshot',
  }
}

function readAsDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result || ''))
    reader.onerror = () => reject(new Error('read_failed'))
    reader.readAsDataURL(blob)
  })
}

async function normalizeDataUrl(dataUrl: string, mime: string): Promise<string> {
  const targetMime = mime === 'image/jpeg' || mime === 'image/jpg' ? 'image/jpeg' : 'image/png'
  if (dataUrl.startsWith(`data:${targetMime};base64,`)) return dataUrl
  if (typeof document === 'undefined') return dataUrl
  try {
    const img = await loadImage(dataUrl)
    const canvas = document.createElement('canvas')
    canvas.width = img.width
    canvas.height = img.height
    const ctx = canvas.getContext('2d')
    if (!ctx) return dataUrl
    ctx.drawImage(img, 0, 0)
    return canvas.toDataURL(targetMime, 0.9)
  } catch {
    return dataUrl
  }
}

function loadImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image()
    img.onload = () => resolve(img)
    img.onerror = () => reject(new Error('decode_failed'))
    img.src = src
  })
}

/** 反馈状态展示标签 key（zh 原文，交给 t()） */
export function feedbackStatusLabelKey(status: string): string {
  switch (String(status || '').toLowerCase()) {
    case 'new': return '待受理'
    case 'processing': return '处理中'
    case 'accepted': return '已受理'
    case 'resolved': return '已解决'
    case 'closed': return '已关闭'
    default: return '待受理'
  }
}

export type { FeedbackItem, SupportInfo, SupportUpdateCheckResult }
