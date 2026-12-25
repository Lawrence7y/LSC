/**
 * 支持服务配置与可信地址校验（纯函数，不依赖 Electron 运行时，便于单测）。
 *
 * 信任边界：
 * - 服务基地址来自主进程运行时环境变量 LSC_SUPPORT_API_URL，或分发者构建期经 Vite
 *   define 注入的 __LSC_SUPPORT_API_URL__（HTTPS，或仅开发模式的回环 HTTP）。
 * - 构建期常量用 typeof 安全降级：未经 Vite 注入（如直接 tsc 输出、测试）时视为未配置，
 *   沿用禁用行为；绝不注入任何密钥。
 * - 独立版下载页必须是公网 HTTPS 地址（拒绝 localhost/私网 IP/凭证/非 443/8443 端口）。
 * - 商店深链固定为产品 9NQWM5KPRWF1，不接收渲染进程传入的任何网址。
 */

declare const __LSC_SUPPORT_API_URL__: string | undefined
declare const __LSC_SUPPORT_DOWNLOAD_HOSTS__: string | undefined
declare const __LSC_STORE_BUILD__: boolean | undefined

export type SupportChannel = 'store' | 'standalone'
export type UpdatePriority = 'normal' | 'recommended' | 'important'

export const STORE_PRODUCT_ID = '9NQWM5KPRWF1'
export const STORE_DEEP_LINK = `ms-windows-store://pdp/?productid=${STORE_PRODUCT_ID}`
export const STORE_WEB_URL = `https://apps.microsoft.com/detail/${STORE_PRODUCT_ID}`

export const SUPPORT_PRIORITIES: readonly UpdatePriority[] = ['normal', 'recommended', 'important']

export interface SupportRuntimeConfig {
  configured: boolean
  baseUrl: string | null
  reason?: string
}

export interface UrlCheckResult {
  ok: boolean
  url?: string
  reason?: string
}

const VERSION_RE = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/

export function computeChannel(windowsStore: unknown): SupportChannel {
  return windowsStore === true ? 'store' : 'standalone'
}

function stripBrackets(hostname: string): string {
  return hostname.replace(/^\[/, '').replace(/\]$/, '').toLowerCase()
}

export function isLoopbackHost(hostname: string): boolean {
  const host = stripBrackets(hostname)
  return host === 'localhost' || host === '127.0.0.1' || host === '::1'
}

/**
 * 解析并校验支持服务基地址。未配置返回 configured=false；非法地址同样视为未配置并给出原因。
 */
export function resolveSupportApiBaseUrl(
  raw: string | undefined | null,
  options: { isPackaged: boolean },
): SupportRuntimeConfig {
  const value = typeof raw === 'string' ? raw.trim() : ''
  if (!value) {
    return { configured: false, baseUrl: null, reason: 'unconfigured' }
  }
  if (value.length > 512 || /[\s\x00-\x1f]/.test(value)) {
    return { configured: false, baseUrl: null, reason: 'invalid_url' }
  }
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    return { configured: false, baseUrl: null, reason: 'invalid_url' }
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    return { configured: false, baseUrl: null, reason: 'unsupported_scheme' }
  }
  if (parsed.username || parsed.password) {
    return { configured: false, baseUrl: null, reason: 'credentials_not_allowed' }
  }
  if (parsed.search || parsed.hash) {
    return { configured: false, baseUrl: null, reason: 'query_not_allowed' }
  }
  if (!parsed.hostname) {
    return { configured: false, baseUrl: null, reason: 'invalid_host' }
  }
  if (parsed.protocol === 'http:') {
    if (options.isPackaged) {
      return { configured: false, baseUrl: null, reason: 'insecure_http_packaged' }
    }
    if (!isLoopbackHost(parsed.hostname)) {
      return { configured: false, baseUrl: null, reason: 'insecure_http_remote' }
    }
  }
  const pathname = parsed.pathname.replace(/\/+$/, '')
  const baseUrl = `${parsed.protocol}//${parsed.host}${pathname}`
  return { configured: true, baseUrl }
}

export function parseAllowedDownloadHosts(envValue: string | undefined | null): string[] {
  if (!envValue) return []
  return envValue
    .split(',')
    .map((item) => item.trim().toLowerCase().replace(/\.+$/, ''))
    .filter((item) => item.length > 0 && /^[a-z0-9.-]+$/.test(item))
}

/** 是否在 Store 构建期通过 Vite define 注入了 __LSC_STORE_BUILD__=true（未注入/直接 tsc 时为 false）。 */
export function isBuildTimeStoreBuild(): boolean {
  return typeof __LSC_STORE_BUILD__ === 'boolean' ? __LSC_STORE_BUILD__ : false
}

/** 分发者构建期注入的服务地址（未注入时安全返回空串）。 */
export function getBuildTimeSupportApiUrl(): string {
  try {
    return typeof __LSC_SUPPORT_API_URL__ === 'string' ? __LSC_SUPPORT_API_URL__.trim() : ''
  } catch {
    return ''
  }
}

/** 分发者构建期注入的可信下载域名列表（未注入时安全返回空串）。 */
export function getBuildTimeSupportDownloadHosts(): string {
  try {
    return typeof __LSC_SUPPORT_DOWNLOAD_HOSTS__ === 'string'
      ? __LSC_SUPPORT_DOWNLOAD_HOSTS__.trim()
      : ''
  } catch {
    return ''
  }
}

/** 运行时环境变量优先，其次使用构建期注入值；两者都无则为未配置。 */
export function resolveSupportApiInput(env: Record<string, string | undefined>): string {
  const runtime = typeof env.LSC_SUPPORT_API_URL === 'string' ? env.LSC_SUPPORT_API_URL.trim() : ''
  if (runtime) return runtime
  return getBuildTimeSupportApiUrl()
}

/** 运行时可信下载域名优先，其次使用构建期注入值。 */
export function resolveDownloadHostsInput(env: Record<string, string | undefined>): string[] {
  const runtimeHosts = parseAllowedDownloadHosts(env.LSC_SUPPORT_DOWNLOAD_HOSTS)
  if (runtimeHosts.length > 0) return runtimeHosts
  return parseAllowedDownloadHosts(getBuildTimeSupportDownloadHosts())
}

const NUMERIC_HOST_LABEL_RE = /^(?:0x[0-9a-f]+|\d+)$/i
const CANONICAL_IPV4_LABEL_RE = /^(?:0|[1-9]\d{0,2})$/

/** 全部标签均为十进制/十六进制数字写法（含前导零、整数、简写 IPv4）。 */
function isNumericHostForm(hostname: string): boolean {
  if (!hostname) return false
  const parts = hostname.split('.')
  return parts.length > 0 && parts.every((part) => NUMERIC_HOST_LABEL_RE.test(part))
}

/** 仅接受标准点分十进制 IPv4（四段、无前导零、每段 0-255）。 */
function isCanonicalIpv4(hostname: string): boolean {
  const parts = hostname.split('.')
  if (parts.length !== 4) return false
  for (const part of parts) {
    if (!CANONICAL_IPV4_LABEL_RE.test(part)) return false
    const n = Number(part)
    if (!Number.isInteger(n) || n > 255) return false
  }
  return true
}

/** 在 WHATWG URL 归一化之前提取原始 URL 主机名（不含 userinfo/端口；IPv6 字面量返回 null 跳过）。 */
function extractRawHost(value: string): string | null {
  const match = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^/?#]*)/.exec(value)
  if (!match) return null
  let authority = match[1]
  if (!authority || authority.startsWith('[')) return null
  const at = authority.lastIndexOf('@')
  if (at >= 0) authority = authority.slice(at + 1)
  if (authority.includes(':')) {
    const parts = authority.split(':')
    if (parts.length !== 2 || !/^\d*$/.test(parts[1])) return null
    authority = parts[0]
  }
  return authority || null
}

function isPublicIpv4(hostname: string): boolean {
  const parts = hostname.split('.')
  if (parts.length !== 4) return false
  const numbers: number[] = []
  for (const part of parts) {
    if (!CANONICAL_IPV4_LABEL_RE.test(part)) return false
    const n = Number(part)
    if (!Number.isInteger(n) || n < 0 || n > 255) return false
    numbers.push(n)
  }
  const [a, b, c] = numbers
  if (a === 0 || a === 10 || a === 127 || a >= 224) return false
  if (a === 100 && b >= 64 && b <= 127) return false
  if (a === 169 && b === 254) return false
  if (a === 172 && b >= 16 && b <= 31) return false
  if (a === 192 && b === 168) return false
  if (a === 192 && b === 0 && (c === 0 || c === 2)) return false
  if (a === 198 && (b === 18 || b === 19)) return false
  if (a === 198 && b === 51 && c === 100) return false
  if (a === 203 && b === 0 && c === 113) return false
  return true
}

function isPublicIpv6(hostname: string): boolean {
  const host = hostname.toLowerCase()
  if (!host.includes(':')) return false
  if (host === '::' || host === '::1') return false
  if (host.startsWith('::ffff:')) return false
  if (/^(fc|fd|fe8|fe9|fea|feb|ff)/.test(host)) return false
  if (host.startsWith('2001:db8')) return false
  return /^[23][0-9a-f]{3}:/.test(host)
}

/** 公网主机校验：拒绝 localhost、单标签主机名、私网/保留 IP、非标准数字 IP 与明显内网后缀。 */
export function isPublicHostname(hostname: string): boolean {
  const host = stripBrackets(hostname).replace(/\.+$/, '')
  if (!host || host.length > 253) return false
  if (host === 'localhost' || host === 'localhost.localdomain') return false
  if (/\.(local|internal|lan|home|localhost|arpa)$/.test(host)) return false
  // 非标准数字 IP（前导零/十六进制/整数/简写 IPv4）与标准 IPv4 统一只接受规范点分四段
  if (isNumericHostForm(host)) {
    return isCanonicalIpv4(host) && isPublicIpv4(host)
  }
  if (host.includes(':')) return isPublicIpv6(host)
  if (!host.includes('.')) return false
  const labels = host.split('.')
  return labels.every((label) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))
}

/** 校验独立安装包下载页：只允许公网 HTTPS、无凭证/片段/非常规端口。 */
export function validateDownloadUrl(raw: unknown, allowedHosts: string[] = []): UrlCheckResult {
  if (typeof raw !== 'string') return { ok: false, reason: 'not_a_string' }
  const value = raw.trim()
  if (!value || value.length > 2048 || /[\s\x00-\x1f]/.test(value)) {
    return { ok: false, reason: 'invalid_url' }
  }
  // 在 WHATWG URL 归一化之前检查原始主机名：URL 会把 0x08080808 / 134744072 / 010.010.010.010 /
  // 127.1 等非常规数字 IP 归一化成标准 IPv4（甚至解析到公网地址），必须在归一化前拒绝。
  if (/^https:\/\//i.test(value)) {
    const rawHost = extractRawHost(value)
    if (rawHost !== null) {
      const normalizedRaw = rawHost.toLowerCase().replace(/\.+$/, '')
      if (normalizedRaw === 'arpa' || normalizedRaw.endsWith('.arpa')) {
        return { ok: false, reason: 'untrusted_host' }
      }
      if (isNumericHostForm(normalizedRaw)) {
        if (!isCanonicalIpv4(normalizedRaw) || !isPublicIpv4(normalizedRaw)) {
          return { ok: false, reason: 'untrusted_host' }
        }
      }
    }
  }
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    return { ok: false, reason: 'invalid_url' }
  }
  if (parsed.protocol !== 'https:') return { ok: false, reason: 'https_required' }
  if (parsed.username || parsed.password) return { ok: false, reason: 'credentials_not_allowed' }
  if (parsed.hash) return { ok: false, reason: 'fragment_not_allowed' }
  const hostname = stripBrackets(parsed.hostname).replace(/\.+$/, '')
  if (!hostname || !isPublicHostname(hostname)) return { ok: false, reason: 'untrusted_host' }
  if (parsed.port && parsed.port !== '443' && parsed.port !== '8443') {
    return { ok: false, reason: 'untrusted_port' }
  }
  if (allowedHosts.length > 0) {
    const matched = allowedHosts.some(
      (allowed) => hostname === allowed || hostname.endsWith(`.${allowed}`),
    )
    if (!matched) return { ok: false, reason: 'host_not_allowed' }
  }
  return { ok: true, url: value }
}

/** SHA-256 十六进制摘要：去空白后严格 64 位小写十六进制。 */
export function isValidSha256Hex(raw: unknown): raw is string {
  if (typeof raw !== 'string') return false
  return /^[0-9a-f]{64}$/.test(raw.trim())
}

/** GitHub 官方发布资产（浏览器下载重定向目标）白名单。 */
const GITHUB_RELEASE_ASSET_HOSTS: readonly string[] = [
  'objects.githubusercontent.com',
  'release-assets.githubusercontent.com',
  'github-releases.githubusercontent.com',
]

function normalizeHost(host: string): string {
  return stripBrackets(host).replace(/\.+$/, '')
}

function hostMatchesAllowed(hostname: string, allowedHosts: string[]): boolean {
  return allowedHosts.some((allowed) => {
    const normalized = normalizeHost(allowed)
    return normalized.length > 0 && (hostname === normalized || hostname.endsWith(`.${normalized}`))
  })
}

/**
 * 校验安装包重定向目标（最多 3 跳，每跳都走这里）。
 *
 * 安全级别与 validateDownloadUrl 一致：公网 HTTPS、无凭证/片段、端口仅 443/8443、
 * 通过 isPublicHostname 与原始数字 IP 检查。主机放行规则：
 * - 命中 allowedHosts（含子域名匹配）；或
 * - initialHost 为 github.com 且目标为 GitHub 官方发布资产域名（objects/release-assets/github-releases）；或
 * - allowedHosts 为空且非上述受信重定向时按公网 HTTPS 放行（与 validateDownloadUrl 一致）；
 *   allowedHosts 非空时，非白名单主机一律拒绝。
 */
export function validateInstallerRedirectUrl(
  raw: unknown,
  initialHost: string,
  allowedHosts: string[] = [],
): UrlCheckResult {
  const base = validateDownloadUrl(raw, [])
  if (!base.ok || !base.url) return base
  const hostname = normalizeHost(new URL(base.url).hostname)
  if (hostMatchesAllowed(hostname, allowedHosts)) {
    return { ok: true, url: base.url }
  }
  const origin = normalizeHost(typeof initialHost === 'string' ? initialHost : '')
  if (origin === 'github.com' && GITHUB_RELEASE_ASSET_HOSTS.includes(hostname)) {
    return { ok: true, url: base.url }
  }
  if (allowedHosts.length > 0) {
    return { ok: false, reason: 'host_not_allowed' }
  }
  return { ok: true, url: base.url }
}

export function isValidVersion(raw: unknown): raw is string {
  return typeof raw === 'string' && raw.trim().length <= 64 && VERSION_RE.test(raw.trim())
}

/** 版本比较：与后端 compare_versions 保持同一口径。 */
export function compareVersions(left: string, right: string): number {
  const a = VERSION_RE.exec(left.trim())
  const b = VERSION_RE.exec(right.trim())
  if (!a || !b) return 0
  const leftCore = [Number(a[1]), Number(a[2]), Number(a[3])]
  const rightCore = [Number(b[1]), Number(b[2]), Number(b[3])]
  for (let i = 0; i < 3; i++) {
    if (leftCore[i] !== rightCore[i]) return leftCore[i] > rightCore[i] ? 1 : -1
  }
  const leftPre = a[4]
  const rightPre = b[4]
  if (leftPre === undefined && rightPre === undefined) return 0
  if (leftPre === undefined) return 1
  if (rightPre === undefined) return -1
  return comparePrerelease(leftPre, rightPre)
}

function comparePrerelease(left: string, right: string): number {
  const leftParts = left.split('.')
  const rightParts = right.split('.')
  const max = Math.max(leftParts.length, rightParts.length)
  for (let i = 0; i < max; i++) {
    if (i >= leftParts.length) return -1
    if (i >= rightParts.length) return 1
    const a = leftParts[i]
    const b = rightParts[i]
    if (a === b) continue
    const aNum = /^\d+$/.test(a)
    const bNum = /^\d+$/.test(b)
    if (aNum && bNum) return Number(a) > Number(b) ? 1 : -1
    if (aNum !== bNum) return aNum ? -1 : 1
    return a > b ? 1 : -1
  }
  return 0
}
