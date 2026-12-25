/**
 * 反馈日志预览：纯本地读取、只取尾部、允许列表过滤 + 深度脱敏。
 *
 * 隐私约束：
 * - 只读取固定白名单日志文件的尾部（不读全文件）；
 * - 只保留带时间戳/日志级别的结构化行（允许列表），堆栈与杂项行直接丢弃；
 * - 去凭证、URL、邮箱、IP、绝对路径/用户名、房间/主播等标识、长数字 ID 与长 token；
 * - 输出 UTF-8 最多 256 KiB（保留最新尾部），由用户勾选后才经主进程提交。
 */

import fs from 'fs'
import path from 'path'

export const PREVIEW_MAX_BYTES = 256 * 1024
export const TAIL_READ_BYTES = 512 * 1024
export const MAX_LINES_PER_FILE = 400
export const MAX_LINE_LENGTH = 2000
export const LOG_FILE_NAMES = ['debug.log', 'backend.log', 'backend-stdout.log'] as const

const ALLOWED_LINE_RE =
  /^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?\s+)?(?:\[(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL)\]|(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL)(?=[: ]))/

const URL_RE = /\b(?:https?|wss?|ftp|rtmps?|file):\/\/[^\s"'<>]+/gi
const WWW_URL_RE = /\bwww\.[^\s"'<>]+/gi
// 裸域 URL / 直播间路径（无 scheme）：支持任意子域与无斜杠的 ?query / #fragment，必须先于数字 ID 与路径规则
const KNOWN_LIVE_HOST_RE =
  /\b(?:[A-Za-z0-9-]+\.)*(?:douyin\.com|bilibili\.com|huya\.com|douyu\.com|kuaishou\.com|xiaohongshu\.com|weibo\.com|twitch\.tv|kick\.com)(?::\d{1,5})?(?:[/?#][^\s"'<>]*)?/gi
const BARE_DOMAIN_PATH_RE =
  /\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d{1,5})?\/[^\s"'<>]*/g
const BARE_DOMAIN_QUERY_RE =
  /\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d{1,5})?[?#][^\s"'<>]*/g
// 路径允许包含空格（如 C:\Users\Alice Smith\my rec.mp4），宁可多删也不漏用户名/文件名
const WIN_PATH_RE = /\b[A-Za-z]:[\\/][^"'<>|\r\n;]*/g
const UNC_PATH_RE = /\\\\[^"'<>|\r\n;]*/g
const TILDE_PATH_RE = /~[\\/][^"'<>|\r\n;]*/g
const UNIX_PATH_RE =
  /(?<![\w.-])\/(?:home|Users|root|tmp|var|etc|opt|mnt|private|srv|run|usr|proc|dev)\/[^"'<>|\r\n;]*/g
const UNIX_MULTI_PATH_RE = /(?<![\w])\/(?:[A-Za-z0-9_.-]+\/){2,}[^"'<>|\r\n;]*/g
const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g
const IPV4_RE = /\b(?:\d{1,3}\.){3}\d{1,3}\b/g
const IPV6_RE =
  /\b(?:(?:[0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}|(?:[0-9A-Fa-f]{1,4}:){1,7}:(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})?|::(?:[0-9A-Fa-f]{1,4}:){0,6}[0-9A-Fa-f]{1,4})\b/g
const ENV_PATH_RE = /%(?:USERPROFILE|APPDATA|LOCALAPPDATA|TEMP|TMP|HOMEPATH|USERNAME)%/gi
const JWT_RE = /\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/g
const HEX_TOKEN_RE = /\b[A-Fa-f0-9]{32,}\b/g
const LONG_TOKEN_RE = /\b[A-Za-z0-9+/=_-]{40,}\b/g
const LONG_DIGITS_RE = /(?<![\d.])\d{6,}(?![\d.])/g
const CONTROL_CHARS_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g
const AUTH_SCHEME_RE = /\b(?:Bearer|Basic)\s+[^\s"',;}\]]+/gi

// 密钥/凭据类键名核心（大小写不敏感，允许前后缀与下划线/连字符/点号变体）。
// 覆盖抖音/B站常见 Cookie 与请求签名：ttwid、sessionid/sessionid_ss、odin_tt、msToken、
// a_bogus、DedeUserID、passport_csrf_token、udb_uid/udb_guid、x-secsdk-csrf-token 等。
const SENSITIVE_KEY_CORE = [
  'cookie',
  'set[_-]?cookie',
  'authorization',
  'proxy[_-]?authorization',
  'auth(?:entication)?',
  'token',
  'secret',
  'password',
  'passwd',
  'pwd',
  'credential',
  'private[_-]?key',
  'api[_-]?key',
  'apikey',
  'csrf',
  'signature',
  'sign',
  'sig',
  'sessdata',
  'buvid\d*',
  'bili[_-]?jct',
  'session',
  'sid',
  'ttwid',
  'odin[_-]?tt',
  'ms[_-]?token',
  'a[_-]?bogus',
  'dedeuserid',
  'passport',
  'udb[_-]?(?:uid|guid)',
  'xsec[_-]?token',
  'dyshid',
  'hdnea',
  'hdnts',
  'vtoken',
  'ws[_-]?secret',
  'wssecret',
  's[_-]?v[_-]?web[_-]?id',
  'verifyfp',
  '__ac_nonce',
  '__ac_signature',
  'referer',
].join('|')

const SENSITIVE_KEY_SRC = String.raw`[A-Za-z0-9_.-]{0,60}(?:${SENSITIVE_KEY_CORE})[A-Za-z0-9_.-]{0,60}`

const IDENTIFIER_KEY_CORE = [
  'room(?:[_-]?(?:id|name|title))?',
  'roomid',
  'streamer(?:[_-]?(?:name|id))?',
  'anchor(?:[_-]?(?:name|id))?',
  'nick(?:name)?',
  'display[_-]?name',
  'user(?:[_-]?(?:name|id))?',
  'uid',
  'open[_-]?id',
  'sec[_-]?uid',
  'web[_-]?rid',
  'unique[_-]?id',
  'short[_-]?id',
  'device[_-]?id',
  'hostname',
  'computername',
  'up[_-]?name',
  'douyin[_-]?id',
  'bili[_-]?uid',
  '主播(?:名|名字|昵称|id|ID)?',
  '房间(?:号|名|标题|id|ID)?',
  '昵称',
  '用户名?',
].join('|')

const IDENTIFIER_KEY_SRC = String.raw`[A-Za-z0-9_.-]{0,60}(?:${IDENTIFIER_KEY_CORE})[A-Za-z0-9_.-]{0,60}`

// 凭据边界不可靠（未闭合引号、括号/分号/逗号等分隔歧义）：
// 命中敏感键后不枚举分隔符，直接从值开始隐藏到行末，避免后缀泄漏。
const REDACT_TO_LINE_END_PATTERN = String.raw`[^\r\n]*`

// 整行 Cookie / Authorization / 认证头（含带空格的认证值、引号键）直接吞掉本行余下内容
const HEADER_LINE_RE = new RegExp(
  String.raw`(?<![A-Za-z0-9_-])(\\?["']?)(set[_-]?cookie|cookie(?:[_-]?header)?|authorization|proxy[_-]?authorization|auth[_-]?header|x[_-]?auth[_-]?token|x[_-]?api[_-]?key|www-authenticate|referer)\1(\s*[:=：]\s*).*$`,
  'i',
)

// 密钥/凭据键值：命中后从值开始隐藏到行末（覆盖带引号 JSON、混合大小写、下划线/连字符变体、
// 未闭合单/双引号、括号/分号/逗号等分隔符歧义），避免反复枚举分隔符导致后缀泄漏。
const SENSITIVE_KV_RE = new RegExp(
  String.raw`(?<![A-Za-z0-9_-])(\\?["']?)(${SENSITIVE_KEY_SRC})\1(\s*[:=：]\s*)${REDACT_TO_LINE_END_PATTERN}`,
  'gi',
)

// 标识类字段（房间/主播/昵称/用户名等）：同样从值开始隐藏到行末，避免空格/分隔符后缀泄漏
const IDENTIFIER_KV_RE = new RegExp(
  String.raw`(?<![A-Za-z0-9_-])(\\?["']?)(${IDENTIFIER_KEY_SRC})\1(\s*[:=：]\s*)${REDACT_TO_LINE_END_PATTERN}`,
  'gi',
)

// 脱敏后安全闸：仍存在未打码的敏感键值（含转义引号 JSON / 变体写法）或认证 scheme 未打码则整行丢弃
const UNSAFE_SECRET_RE = new RegExp(
  String.raw`(?<![A-Za-z0-9_-])(?:${SENSITIVE_KEY_SRC})(?:\\?["'])?\s*[:=：]\s*(?:\\?["'])?\s*(?!\s*<redacted>)`,
  'i',
)
const UNSAFE_IDENTIFIER_RE = new RegExp(
  String.raw`(?<![A-Za-z0-9_-])(?:${IDENTIFIER_KEY_SRC})(?:\\?["'])?\s*(?:[:=：]|\s)\s*(?:\\?["'])?\s*(?!\s*<redacted>)`,
  'i',
)
const UNSAFE_AUTH_SCHEME_RE = /\b(?:Bearer|Basic)\s+(?!<redacted>)/i

function isUnsafeAfterRedaction(line: string): boolean {
  if (UNSAFE_SECRET_RE.test(line)) return true
  if (UNSAFE_IDENTIFIER_RE.test(line)) return true
  if (UNSAFE_AUTH_SCHEME_RE.test(line)) return true
  return false
}

/** 只放行结构化日志行（时间戳/日志级别开头），其余行一律丢弃。 */
export function isAllowlistedLogLine(line: string): boolean {
  if (!line) return false
  if (line.length > 20000) return false
  return ALLOWED_LINE_RE.test(line)
}

/**
 * 单行深度脱敏（不含 allowlist 过滤）。不适合安全脱敏的行返回空串由上层丢弃。
 * 额外约束：包含内嵌 JSON/转义结构或引号嵌套异常的行无法可靠边界判断，整行丢弃。
 */
export function sanitizeLogLine(line: string): string {
  let out = line.replace(CONTROL_CHARS_RE, '')
  // 0) 引号嵌套/转义结构异常（含 \" 转义 JSON 或未闭合引号）无法可靠判断值的边界：
  //    整行丢弃（安全首选）。
  if ((out.match(/"/g)?.length ?? 0) % 2 === 1) return ''
  if (/\\"(?:[^"\\]|\\.)*\\"/.test(out)) return ''
  // 1) URL / 裸域直播间路径：整体替换，避免 query 中键值被局部打码后残留后缀
  out = out.replace(URL_RE, '<url>')
  out = out.replace(WWW_URL_RE, '<url>')
  out = out.replace(KNOWN_LIVE_HOST_RE, '<url>')
  out = out.replace(BARE_DOMAIN_PATH_RE, '<url>')
  out = out.replace(BARE_DOMAIN_QUERY_RE, '<url>')
  // 2) 整行认证头（Cookie / Authorization / auth_header 等）打码到行尾：
  //    值里可能含分号分隔的多个 Cookie、空格、引号，逐段匹配会漏。
  out = out.replace(HEADER_LINE_RE, (_match, quote: string, key: string, sep: string) =>
    `${quote}${key}${quote}${sep}<redacted>`,
  )
  // 3) 密钥键值：闭合引号只吃引号内值（保留后续 JSON 字段），
  //    未闭合引号/未加引号则把余下内容全部吞掉，避免后缀泄漏。
  out = out.replace(SENSITIVE_KV_RE, (_match, quote: string, key: string, sep: string) =>
    `${quote}${key}${quote}${sep}<redacted>`,
  )
  // 4) 房间/主播/昵称/用户名等标识字段
  out = out.replace(IDENTIFIER_KV_RE, (_match, quote: string, key: string, sep: string) =>
    `${quote}${key}${quote}${sep}<redacted>`,
  )
  // 5) 路径（含空格/中文用户名路径）、邮箱、IP、认证 scheme
  out = out.replace(WIN_PATH_RE, '<path>')
  out = out.replace(UNC_PATH_RE, '<path>')
  out = out.replace(TILDE_PATH_RE, '<path>')
  out = out.replace(UNIX_PATH_RE, '<path>')
  out = out.replace(UNIX_MULTI_PATH_RE, '<path>')
  out = out.replace(ENV_PATH_RE, '<path>')
  out = out.replace(EMAIL_RE, '<email>')
  out = out.replace(IPV4_RE, '<ip>')
  out = out.replace(IPV6_RE, '<ip>')
  out = out.replace(AUTH_SCHEME_RE, 'Bearer <redacted>')
  // 6) JWT / 长 token / 长数字 ID
  out = out.replace(JWT_RE, '<redacted>')
  out = out.replace(HEX_TOKEN_RE, '<redacted>')
  out = out.replace(LONG_TOKEN_RE, '<redacted>')
  out = out.replace(LONG_DIGITS_RE, '<id>')
  // 7) 再次结构化兜底（通用规则可能暴露新的键值形态）
  out = out.replace(SENSITIVE_KV_RE, (_match, quote: string, key: string, sep: string) =>
    `${quote}${key}${quote}${sep}<redacted>`,
  )
  // 8) 安全闸：仍无法确认安全脱敏的整行丢弃
  if (isUnsafeAfterRedaction(out)) return ''
  if (out.length > MAX_LINE_LENGTH) {
    out = `${out.slice(0, MAX_LINE_LENGTH)}…`
  }
  return out
}

/** 过滤 + 脱敏整段日志文本。 */
export function sanitizeLogForPreview(raw: string): string {
  if (!raw) return ''
  const lines = raw.replace(/\r\n?/g, '\n').split('\n')
  const kept: string[] = []
  for (const line of lines) {
    if (!isAllowlistedLogLine(line)) continue
    const sanitized = sanitizeLogLine(line)
    if (sanitized.trim()) kept.push(sanitized)
  }
  return kept.join('\n')
}

/** 读取文件尾部 maxBytes 字节；若截断则丢弃开头半行。 */
export function readFileTail(filePath: string, maxBytes: number): string | null {
  let fd: number | null = null
  try {
    fd = fs.openSync(filePath, 'r')
    const stat = fs.fstatSync(fd)
    if (!stat.isFile() || stat.size <= 0) return ''
    const start = Math.max(0, stat.size - Math.max(1, maxBytes))
    const length = stat.size - start
    const buffer = Buffer.alloc(length)
    const bytesRead = fs.readSync(fd, buffer, 0, length, start)
    if (bytesRead <= 0) return ''
    let text = buffer.subarray(0, bytesRead).toString('utf8')
    if (start > 0) {
      const newlineIndex = text.indexOf('\n')
      if (newlineIndex >= 0) {
        text = text.slice(newlineIndex + 1)
      }
    }
    return text
  } catch {
    return null
  } finally {
    if (fd !== null) {
      try {
        fs.closeSync(fd)
      } catch {
        // 关闭失败不影响预览结果
      }
    }
  }
}

/** 按 UTF-8 字节数截取尾部，不切断多字节字符。 */
export function truncateUtf8Tail(text: string, maxBytes: number): string {
  if (!text) return ''
  if (maxBytes <= 0) return ''
  const buffer = Buffer.from(text, 'utf8')
  if (buffer.length <= maxBytes) return text
  let sliced = buffer.subarray(buffer.length - maxBytes)
  const newlineIndex = sliced.indexOf(0x0a)
  if (newlineIndex >= 0 && newlineIndex < 512) {
    sliced = sliced.subarray(newlineIndex + 1)
  }
  // 去掉开头可能被截断的 UTF-8 续字节/替换符
  let decoded = sliced.toString('utf8').replace(/^\uFFFD+/, '')
  while (Buffer.byteLength(decoded, 'utf8') > maxBytes) {
    decoded = decoded.slice(1)
  }
  return decoded
}

export interface LogPreviewOptions {
  maxBytes?: number
  tailReadBytes?: number
  maxLinesPerFile?: number
  fileNames?: readonly string[]
}

/** 汇总日志目录下允许文件的尾部，生成脱敏预览文本。 */
export function buildLogPreview(logsDir: string, options: LogPreviewOptions = {}): string {
  const maxBytes = options.maxBytes ?? PREVIEW_MAX_BYTES
  const tailReadBytes = options.tailReadBytes ?? TAIL_READ_BYTES
  const maxLines = options.maxLinesPerFile ?? MAX_LINES_PER_FILE
  const fileNames = options.fileNames ?? LOG_FILE_NAMES
  const sections: string[] = []
  for (const fileName of fileNames) {
    if (path.basename(fileName) !== fileName) continue
    const tail = readFileTail(path.join(logsDir, fileName), tailReadBytes)
    if (!tail) continue
    const lines = tail.replace(/\r\n?/g, '\n').split('\n').slice(-maxLines)
    const sanitized: string[] = []
    for (const line of lines) {
      if (!isAllowlistedLogLine(line)) continue
      const cleaned = sanitizeLogLine(line)
      if (cleaned.trim()) sanitized.push(cleaned)
    }
    if (sanitized.length === 0) continue
    sections.push(`=== ${fileName} ===\n${sanitized.join('\n')}`)
  }
  if (sections.length === 0) return ''
  return truncateUtf8Tail(sections.join('\n'), maxBytes)
}
