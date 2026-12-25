/**
 * 反馈提交数据的主进程校验（防御性二次校验，渲染进程输入一律不可信）。
 * 与后端约束保持同一口径：description 1..2000、category<=80、contact<=120、
 * logs UTF-8<=256KiB 且必须等于本次预览内容、截图最多 3 张 PNG/JPEG 且每张<=2MiB。
 */

export type FeedbackKind = 'bug' | 'suggestion' | 'other'

export interface ValidatedFeedback {
  kind: FeedbackKind
  description: string
  category?: string
  contact?: string
  logs?: string
  screenshots: string[]
}

export const MAX_DESCRIPTION_CHARS = 2000
export const MAX_CATEGORY_CHARS = 80
export const MAX_CONTACT_CHARS = 120
export const MAX_LOGS_BYTES = 256 * 1024
export const MAX_SCREENSHOTS = 3
export const MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
export const MAX_SCREENSHOT_DATA_URL_CHARS = 3_000_000

const FEEDBACK_KINDS: readonly FeedbackKind[] = ['bug', 'suggestion', 'other']
const DATA_URL_RE = /^data:(image\/(?:png|jpeg));base64,([A-Za-z0-9+/=\r\n]+)$/

export function charCount(value: string): number {
  return Array.from(value).length
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function makeFeedbackSummary(description: string, limit = 80): string {
  const collapsed = description.split(/\s+/).filter(Boolean).join(' ')
  const chars = Array.from(collapsed)
  if (chars.length <= limit) return collapsed
  return `${chars.slice(0, limit).join('').trimEnd()}…`
}

export interface ScreenshotCheck {
  ok: boolean
  reason?: string
}

export function validateScreenshotDataUrl(value: unknown): ScreenshotCheck {
  if (typeof value !== 'string') return { ok: false, reason: 'invalid_type' }
  if (value.length > MAX_SCREENSHOT_DATA_URL_CHARS) return { ok: false, reason: 'too_large' }
  const match = DATA_URL_RE.exec(value)
  if (!match) return { ok: false, reason: 'invalid_format' }
  const mime = match[1]
  const encoded = match[2].replace(/\s+/g, '')
  if (!encoded || !/^[A-Za-z0-9+/]+={0,2}$/.test(encoded) || encoded.length % 4 !== 0) {
    return { ok: false, reason: 'invalid_base64' }
  }
  let data: Buffer
  try {
    data = Buffer.from(encoded, 'base64')
  } catch {
    return { ok: false, reason: 'invalid_base64' }
  }
  if (data.length === 0) return { ok: false, reason: 'empty' }
  if (data.length > MAX_SCREENSHOT_BYTES) return { ok: false, reason: 'too_large' }
  if (mime === 'image/png') {
    if (!(data.length >= 8 && data.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])))) {
      return { ok: false, reason: 'magic_mismatch' }
    }
    return { ok: true }
  }
  if (!(data.length >= 3 && data[0] === 0xff && data[1] === 0xd8 && data[2] === 0xff)) {
    return { ok: false, reason: 'magic_mismatch' }
  }
  return { ok: true }
}

function readOptionalText(
  raw: Record<string, unknown>,
  field: 'category' | 'contact',
  maxChars: number,
): string | undefined {
  const value = raw[field]
  if (value === undefined || value === null) return undefined
  if (typeof value !== 'string') throw new Error(`${field} 必须是文本`)
  const trimmed = value.trim()
  if (!trimmed) return undefined
  if (charCount(trimmed) > maxChars) throw new Error(`${field} 超过长度限制`)
  return trimmed
}

/**
 * 校验并收敛渲染进程传入的反馈数据。
 * 只保留白名单字段，版本/平台/渠道由主进程补充，不接受渲染进程伪造。
 */
export function validateFeedbackInput(
  raw: unknown,
  options: { previewedLogs: string | null },
): ValidatedFeedback {
  if (!isRecord(raw)) throw new Error('反馈数据格式不合法')
  const kind = raw.kind
  if (typeof kind !== 'string' || !(FEEDBACK_KINDS as readonly string[]).includes(kind)) {
    throw new Error('反馈类型不合法')
  }
  if (typeof raw.description !== 'string') throw new Error('反馈描述不能为空')
  const description = raw.description.trim()
  const descLength = charCount(description)
  if (descLength < 1) throw new Error('反馈描述不能为空')
  if (descLength > MAX_DESCRIPTION_CHARS) throw new Error('反馈描述超过 2000 字符限制')

  const category = readOptionalText(raw, 'category', MAX_CATEGORY_CHARS)
  const contact = readOptionalText(raw, 'contact', MAX_CONTACT_CHARS)

  let logs: string | undefined
  if (raw.logs !== undefined && raw.logs !== null && raw.logs !== '') {
    if (typeof raw.logs !== 'string') throw new Error('日志内容格式不合法')
    if (Buffer.byteLength(raw.logs, 'utf8') > MAX_LOGS_BYTES) {
      throw new Error('日志内容超过 256 KiB 限制')
    }
    if (options.previewedLogs === null) {
      throw new Error('请先预览日志后再附带日志')
    }
    if (raw.logs !== options.previewedLogs) {
      throw new Error('日志内容与本次预览不一致，请重新预览')
    }
    logs = raw.logs
  }

  const screenshots: string[] = []
  if (raw.screenshots !== undefined && raw.screenshots !== null) {
    if (!Array.isArray(raw.screenshots)) throw new Error('截图数据格式不合法')
    if (raw.screenshots.length > MAX_SCREENSHOTS) throw new Error('最多只能附带 3 张截图')
    for (const item of raw.screenshots) {
      const check = validateScreenshotDataUrl(item)
      if (!check.ok) {
        if (check.reason === 'too_large') throw new Error('单张截图不能超过 2 MiB')
        throw new Error('截图必须是 PNG/JPEG 且内容校验通过')
      }
      screenshots.push(item as string)
    }
  }

  const result: ValidatedFeedback = {
    kind: kind as FeedbackKind,
    description,
    screenshots,
  }
  if (category !== undefined) result.category = category
  if (contact !== undefined) result.contact = contact
  if (logs !== undefined) result.logs = logs
  return result
}
