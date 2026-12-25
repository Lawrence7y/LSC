/**
 * 主进程统一网络层：只发 JSON 请求，不跟随重定向，限制响应大小与总超时，
 * 失败统一映射为简明脱敏的中文错误（不含 URL、主机、响应体或凭证）。
 */

import http from 'http'
import https from 'https'
import { isLoopbackHost } from './supportConfig'

export class SupportServiceError extends Error {
  status?: number
  code?: string

  constructor(message: string, options: { status?: number; code?: string } = {}) {
    super(message)
    this.name = 'SupportServiceError'
    this.status = options.status
    this.code = options.code
  }
}

export interface SupportRequestOptions {
  method?: 'GET' | 'POST' | 'PATCH'
  headers?: Record<string, string>
  body?: string
  timeoutMs?: number
  maxResponseBytes?: number
  userAgent?: string
}

const DEFAULT_TIMEOUT_MS = 8000
const DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024

function mapStatusToMessage(status: number, code: string | undefined): string {
  if (status === 429 || code === 'rate_limited') return '请求过于频繁，请稍后再试'
  if (status === 413 || code === 'payload_too_large') return '提交内容过大，已被服务拒绝'
  if (status === 401 || status === 403) return '请求未通过服务认证'
  if (status === 404 || code === 'not_found') return '请求的内容不存在或凭证已失效'
  if (status === 422 || code === 'validation_error' || code === 'invalid_screenshot') {
    return '提交内容不符合要求'
  }
  if (status >= 500) return '支持服务暂时不可用，请稍后重试'
  return '支持服务拒绝了请求'
}

function mapNetworkError(error: NodeJS.ErrnoException): string {
  const code = error.code || ''
  if (code === 'ETIMEDOUT' || code === 'ESOCKETTIMEDOUT') {
    return '支持服务响应超时，请稍后重试'
  }
  if (
    code === 'ECONNREFUSED' ||
    code === 'ENOTFOUND' ||
    code === 'EAI_AGAIN' ||
    code === 'ECONNRESET' ||
    code === 'EPIPE' ||
    code === 'EHOSTUNREACH' ||
    code === 'ENETUNREACH'
  ) {
    return '无法连接支持服务，请检查网络'
  }
  return '支持服务请求失败，请稍后重试'
}

function extractErrorCode(body: string): string | undefined {
  try {
    const parsed = JSON.parse(body) as { error?: { code?: unknown } }
    if (parsed && parsed.error && typeof parsed.error.code === 'string') {
      return parsed.error.code.slice(0, 64)
    }
  } catch {
    // 非 JSON 错误体：忽略
  }
  return undefined
}

/**
 * 发起受控 JSON 请求。返回解析后的 JSON（unknown），任何失败都 reject SupportServiceError。
 */
export function requestSupportJson(
  urlString: string,
  options: SupportRequestOptions = {},
): Promise<unknown> {
  return new Promise((resolve, reject) => {
    let parsedUrl: URL
    try {
      parsedUrl = new URL(urlString)
    } catch {
      reject(new SupportServiceError('服务地址不合法'))
      return
    }
    if (parsedUrl.protocol !== 'https:' && parsedUrl.protocol !== 'http:') {
      reject(new SupportServiceError('服务地址不合法'))
      return
    }
    if (parsedUrl.username || parsedUrl.password) {
      reject(new SupportServiceError('服务地址不合法'))
      return
    }
    if (parsedUrl.protocol === 'http:' && !isLoopbackHost(parsedUrl.hostname)) {
      reject(new SupportServiceError('服务地址不受信任'))
      return
    }

    const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS
    const maxResponseBytes = options.maxResponseBytes ?? DEFAULT_MAX_RESPONSE_BYTES
    const body = options.body
    const headers: Record<string, string> = {
      Accept: 'application/json',
      'User-Agent': options.userAgent ?? 'LSC-App',
      Host: parsedUrl.host,
      ...(options.headers ?? {}),
    }
    if (body !== undefined) {
      headers['Content-Type'] = headers['Content-Type'] ?? 'application/json'
      headers['Content-Length'] = String(Buffer.byteLength(body, 'utf8'))
    }

    let settled = false
    let timer: ReturnType<typeof setTimeout> | null = null
    let response: http.IncomingMessage | null = null

    const cleanup = (): void => {
      if (timer) {
        clearTimeout(timer)
        timer = null
      }
    }
    const fail = (error: SupportServiceError): void => {
      if (settled) return
      settled = true
      cleanup()
      try {
        response?.destroy()
      } catch {
        // 忽略销毁异常
      }
      reject(error)
    }
    const succeed = (value: unknown): void => {
      if (settled) return
      settled = true
      cleanup()
      resolve(value)
    }

    const transport = parsedUrl.protocol === 'https:' ? https : http
    const requestHostname = parsedUrl.hostname.replace(/^\[/, '').replace(/\]$/, '')
    let req: http.ClientRequest
    try {
      req = transport.request(
        {
          protocol: parsedUrl.protocol,
          hostname: requestHostname,
          port: parsedUrl.port || undefined,
          path: `${parsedUrl.pathname}${parsedUrl.search}`,
          method: options.method ?? 'GET',
          headers,
        },
        (res) => {
          response = res
          const status = res.statusCode ?? 0
          if (status >= 300 && status < 400) {
            res.resume()
            fail(new SupportServiceError('服务返回了重定向，已拒绝', { status }))
            return
          }
          const chunks: Buffer[] = []
          let received = 0
          res.on('data', (chunk: Buffer) => {
            if (settled) return
            received += chunk.length
            if (received > maxResponseBytes) {
              res.destroy()
              fail(new SupportServiceError('支持服务响应过大'))
              return
            }
            chunks.push(chunk)
          })
          res.on('error', () => {
            fail(new SupportServiceError('支持服务响应中断，请稍后重试'))
          })
          res.on('end', () => {
            if (settled) return
            const text = Buffer.concat(chunks).toString('utf8')
            if (status < 200 || status >= 300) {
              const code = extractErrorCode(text)
              fail(
                new SupportServiceError(mapStatusToMessage(status, code), {
                  status,
                  code,
                }),
              )
              return
            }
            if (!text) {
              succeed({})
              return
            }
            try {
              succeed(JSON.parse(text))
            } catch {
              fail(new SupportServiceError('支持服务返回了无法识别的数据'))
            }
          })
        },
      )
    } catch (error) {
      fail(new SupportServiceError(mapNetworkError(error as NodeJS.ErrnoException)))
      return
    }

    timer = setTimeout(() => {
      fail(new SupportServiceError('支持服务响应超时，请稍后重试'))
      try {
        req.destroy()
      } catch {
        // 忽略销毁异常
      }
    }, timeoutMs)

    req.on('error', (error: NodeJS.ErrnoException) => {
      fail(new SupportServiceError(mapNetworkError(error)))
    })
    if (body !== undefined) {
      req.write(body)
    }
    req.end()
  })
}
