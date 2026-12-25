/**
 * 独立安装版（standalone）程序内更新器：受控下载 + 校验 + 拉起 Inno Setup 静默安装。
 *
 * 安全边界：
 * - 只接受公网 HTTPS 安装包地址（初始地址 validateDownloadUrl；重定向每跳
 *   validateInstallerRedirectUrl，最多 3 跳，GitHub 官方发布资产白名单仅限 github.com 初跳）；
 * - 响应体大小硬上限（默认 1 GiB），30 秒无数据中止；
 * - 落盘前强制校验：文件大小、Windows PE 魔数 `MZ`（0x4d 0x5a）、SHA-256（timingSafeEqual）；
 * - 安装前对落盘文件二次重算 SHA-256，并校验路径确实位于 updatesDir 之内。
 *
 * 可测性：全部外部依赖（updatesDir / isPackaged / launchInstaller / 超时与大小上限 /
 * allowLoopbackForTest）都经 deps 注入，便于 Node 合成测试。Store 构建时本模块会被
 * vite.config.ts 别名替换为 standaloneUpdater.storeStub.ts（物理不含下载/安装代码）。
 */

import fs from 'fs'
import path from 'path'
import http from 'http'
import https from 'https'
import { createHash, timingSafeEqual } from 'crypto'
import { SupportServiceError } from './supportClient'
import {
  isLoopbackHost,
  isValidSha256Hex,
  validateDownloadUrl,
  validateInstallerRedirectUrl,
  type UrlCheckResult,
} from './supportConfig'

export interface UpdateDownloadState {
  phase: 'idle' | 'downloading' | 'verifying' | 'ready' | 'installing' | 'error' | 'cancelled'
  version?: string
  receivedBytes: number
  totalBytes: number | null
  percent: number | null
  bytesPerSecond: number | null
  error?: string
}

export interface UpdateDownloadTarget {
  version: string
  installerUrl: string
  installerSha256: string
  installerSize: number | null
}

export interface StandaloneUpdaterLike {
  startDownload(target: UpdateDownloadTarget): Promise<UpdateDownloadState>
  cancelDownload(): Promise<void>
  invalidate(): void
  installReady(expectedVersion: string): Promise<void>
  getState(): UpdateDownloadState
}

export interface StandaloneUpdaterDeps {
  updatesDir: string
  isPackaged: boolean
  userAgent: () => string
  allowedDownloadHosts: () => string[]
  onStateChange?: (state: UpdateDownloadState) => void
  log?: (level: 'INFO' | 'WARN' | 'ERROR', message: string) => void
  launchInstaller?: (installerPath: string, args: string[]) => Promise<void>
  /** 仅测试：允许 http 回环地址；isPackaged === true 时强制忽略。 */
  allowLoopbackForTest?: boolean
  /** 无数据停滞超时（ms），默认 30 秒。 */
  stallTimeoutMs?: number
  /** 响应体字节上限，默认 1 GiB。 */
  maxBytes?: number
}

export const IN_APP_UPDATE_SUPPORTED = true

export const INSTALLER_ARGS: readonly string[] = [
  '/SP-',
  '/SILENT',
  '/CLOSEAPPLICATIONS',
  '/NORESTART',
  '/LAUNCHAFTERUPDATE',
]

const DEFAULT_STALL_TIMEOUT_MS = 30_000
const DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
const MAX_REDIRECTS = 3
const PROGRESS_THROTTLE_MS = 150
const DOWNLOAD_PREFIX = 'lsc-setup-'

const IDLE_STATE: UpdateDownloadState = {
  phase: 'idle',
  receivedBytes: 0,
  totalBytes: null,
  percent: null,
  bytesPerSecond: null,
}

function sanitizeVersionForFilename(version: string): string {
  const cleaned = version
    .trim()
    .replace(/[^0-9A-Za-z._-]/g, '_')
    .replace(/^\.+/, '')
    .slice(0, 64)
  return cleaned || 'unknown'
}

function normalizeHost(hostname: string): string {
  return hostname.replace(/^\[/, '').replace(/\]$/, '').toLowerCase().replace(/\.+$/, '')
}

function computePercent(received: number, total: number | null): number | null {
  if (total === null || !Number.isFinite(total) || total <= 0) return null
  const pct = Math.round((received / total) * 1000) / 10
  return Math.max(0, Math.min(100, pct))
}

function mapDownloadStatus(status: number): string {
  if (status === 404) return '更新安装包不存在或已被撤回'
  if (status === 429) return '下载请求过于频繁，请稍后重试'
  if (status >= 500) return '更新服务暂时不可用，请稍后重试'
  return '更新安装包下载失败，请稍后重试'
}

function sha256File(filePath: string): Promise<string> {
  return new Promise((resolve) => {
    let done = false
    const finish = (value: string): void => {
      if (done) return
      done = true
      resolve(value)
    }
    try {
      const hash = createHash('sha256')
      const stream = fs.createReadStream(filePath)
      stream.on('data', (chunk) => hash.update(chunk))
      stream.on('error', () => finish(''))
      stream.on('end', () => finish(hash.digest('hex')))
    } catch {
      finish('')
    }
  })
}

function sha256Equal(actualHex: string, expectedHex: string): boolean {
  if (!actualHex || actualHex.length !== expectedHex.length) return false
  try {
    return timingSafeEqual(Buffer.from(actualHex, 'utf8'), Buffer.from(expectedHex, 'utf8'))
  } catch {
    return false
  }
}

interface ActiveDownload {
  version: string
  promise: Promise<UpdateDownloadState>
  cancel: (silent: boolean) => void
}

interface RunDownloadParams {
  gen: number
  version: string
  initialUrl: string
  expectedSha: string
  expectedSize: number | null
  partPath: string
  exePath: string
}

export class StandaloneUpdater implements StandaloneUpdaterLike {
  private readonly deps: StandaloneUpdaterDeps
  private readonly updatesDir: string
  private readonly stallTimeoutMs: number
  private readonly maxBytes: number
  private state: UpdateDownloadState = { ...IDLE_STATE }
  private generation = 0
  private active: ActiveDownload | null = null
  private ready: { version: string; filePath: string; sha256: string } | null = null

  constructor(deps: StandaloneUpdaterDeps) {
    this.deps = deps
    this.updatesDir = path.resolve(deps.updatesDir)
    this.stallTimeoutMs =
      typeof deps.stallTimeoutMs === 'number' && deps.stallTimeoutMs > 0
        ? deps.stallTimeoutMs
        : DEFAULT_STALL_TIMEOUT_MS
    this.maxBytes =
      typeof deps.maxBytes === 'number' && deps.maxBytes > 0 ? deps.maxBytes : DEFAULT_MAX_BYTES
  }

  private log(level: 'INFO' | 'WARN' | 'ERROR', message: string): void {
    try {
      this.deps.log?.(level, message)
    } catch {
      // 日志失败不影响更新流程
    }
  }

  private setState(next: UpdateDownloadState): void {
    this.state = next
    try {
      this.deps.onStateChange?.({ ...next })
    } catch {
      // 渲染层通知失败不影响更新流程
    }
  }

  getState(): UpdateDownloadState {
    return { ...this.state }
  }

  private loopbackAllowed(): boolean {
    return this.deps.allowLoopbackForTest === true && this.deps.isPackaged !== true
  }

  private checkLoopbackUrl(raw: string): UrlCheckResult | null {
    if (!this.loopbackAllowed()) return null
    try {
      const parsed = new URL(raw)
      if (
        (parsed.protocol === 'http:' || parsed.protocol === 'https:') &&
        isLoopbackHost(parsed.hostname) &&
        !parsed.username &&
        !parsed.password
      ) {
        return { ok: true, url: raw }
      }
    } catch {
      // 交给正式校验给出拒绝原因
    }
    return null
  }

  private checkInitialUrl(rawUrl: string): UrlCheckResult {
    const loopback = this.checkLoopbackUrl(rawUrl)
    if (loopback) return loopback
    return validateDownloadUrl(rawUrl, this.deps.allowedDownloadHosts())
  }

  private checkRedirectUrl(rawUrl: string, initialHost: string): UrlCheckResult {
    const loopback = this.checkLoopbackUrl(rawUrl)
    if (loopback) return loopback
    return validateInstallerRedirectUrl(rawUrl, initialHost, this.deps.allowedDownloadHosts())
  }

  private ensureUpdatesDir(): void {
    fs.mkdirSync(this.updatesDir, { recursive: true })
  }

  /** 清理 updatesDir 里由本更新器产生的残留（只动 lsc-setup-* 前缀）。 */
  private cleanupResidualFiles(extensions: readonly string[] = ['.part', '.exe']): void {
    let entries: fs.Dirent[]
    try {
      entries = fs.readdirSync(this.updatesDir, { withFileTypes: true })
    } catch {
      return
    }
    for (const entry of entries) {
      if (!entry.isFile()) continue
      const name = entry.name.toLowerCase()
      if (!name.startsWith(DOWNLOAD_PREFIX)) continue
      if (!extensions.some((ext) => name.endsWith(ext))) continue
      try {
        fs.unlinkSync(path.join(this.updatesDir, entry.name))
      } catch {
        // 尽力清理，失败不阻塞
      }
    }
  }

  private unlinkQuiet(filePath: string): void {
    try {
      fs.unlinkSync(filePath)
    } catch {
      // 忽略
    }
  }

  private assertInsideUpdatesDir(filePath: string): void {
    let resolved: string
    try {
      resolved = path.resolve(filePath)
    } catch {
      throw new SupportServiceError('更新安装包路径不合法，已拒绝')
    }
    const rel = path.relative(this.updatesDir, resolved)
    if (!rel || rel === '..' || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) {
      throw new SupportServiceError('更新安装包路径不合法，已拒绝')
    }
  }

  async startDownload(target: UpdateDownloadTarget): Promise<UpdateDownloadState> {
    const rawVersion = typeof target?.version === 'string' ? target.version.trim() : ''
    const rawUrl = typeof target?.installerUrl === 'string' ? target.installerUrl.trim() : ''
    const rawSha = typeof target?.installerSha256 === 'string' ? target.installerSha256.trim() : ''
    if (!rawVersion) {
      throw new SupportServiceError('更新版本号无效，已拒绝')
    }
    const urlCheck = this.checkInitialUrl(rawUrl)
    if (!urlCheck.ok || !urlCheck.url) {
      throw new SupportServiceError('更新安装包地址不可信，已拒绝')
    }
    if (!isValidSha256Hex(rawSha)) {
      throw new SupportServiceError('更新安装包校验信息无效，已拒绝')
    }

    // 同一版本正在下载/校验：复用当前 Promise
    if (this.active && this.active.version === rawVersion) {
      const phase = this.state.phase
      if (phase === 'downloading' || phase === 'verifying') {
        return this.active.promise
      }
    }
    // 同一版本已就绪且落盘文件仍在：直接返回 ready 状态
    if (this.ready && this.ready.version === rawVersion && fs.existsSync(this.ready.filePath)) {
      if (this.state.phase !== 'ready') {
        this.setState({
          phase: 'ready',
          version: rawVersion,
          receivedBytes: this.state.receivedBytes,
          totalBytes: this.state.totalBytes,
          percent: 100,
          bytesPerSecond: null,
        })
      }
      return this.getState()
    }

    // 取消旧下载并清理残留
    this.cancelActive(true)
    this.ready = null
    this.cleanupResidualFiles(['.part', '.exe'])
    try {
      this.ensureUpdatesDir()
    } catch {
      throw new SupportServiceError('无法创建更新下载目录，请检查磁盘空间')
    }

    const safeVersion = sanitizeVersionForFilename(rawVersion)
    const partPath = path.join(this.updatesDir, `${DOWNLOAD_PREFIX}${safeVersion}.exe.part`)
    const exePath = path.join(this.updatesDir, `${DOWNLOAD_PREFIX}${safeVersion}.exe`)
    const expectedSize =
      typeof target.installerSize === 'number' &&
      Number.isFinite(target.installerSize) &&
      target.installerSize > 0
        ? Math.floor(target.installerSize)
        : null

    const gen = ++this.generation
    this.setState({
      phase: 'downloading',
      version: rawVersion,
      receivedBytes: 0,
      totalBytes: expectedSize,
      percent: expectedSize !== null ? 0 : null,
      bytesPerSecond: null,
    })

    const active = this.runDownload({
      gen,
      version: rawVersion,
      initialUrl: urlCheck.url,
      expectedSha: rawSha,
      expectedSize,
      partPath,
      exePath,
    })
    // 若 runDownload 在同步阶段已失败（state 已转为 error），不得再挂上已结束的 active
    if (this.generation === gen && this.state.phase === 'downloading') {
      this.active = active
    }
    return active.promise
  }

  private cancelActive(silent: boolean): void {
    const active = this.active
    if (!active) return
    this.active = null
    try {
      active.cancel(silent)
    } catch {
      // 忽略
    }
  }

  private runDownload(params: RunDownloadParams): ActiveDownload {
    const { gen, version, initialUrl, expectedSha, expectedSize, partPath, exePath } = params
    const maxBytes = this.maxBytes
    const stallTimeoutMs = this.stallTimeoutMs
    const initialHost = normalizeHost(new URL(initialUrl).hostname)

    let settled = false
    let received = 0
    let totalBytes: number | null = expectedSize
    let redirectCount = 0
    let startedAt = Date.now()
    let lastEmitAt = 0
    const hash = createHash('sha256')
    let req: http.ClientRequest | null = null
    let res: http.IncomingMessage | null = null
    let sink: fs.WriteStream | null = null
    let stallTimer: ReturnType<typeof setTimeout> | null = null

    let resolvePromise!: (state: UpdateDownloadState) => void
    let rejectPromise!: (error: Error) => void
    const promise = new Promise<UpdateDownloadState>((resolve, reject) => {
      resolvePromise = resolve
      rejectPromise = reject
    })

    const clearStall = (): void => {
      if (stallTimer) {
        clearTimeout(stallTimer)
        stallTimer = null
      }
    }

    const destroyTransport = (): void => {
      clearStall()
      try {
        res?.destroy()
      } catch {
        // 忽略
      }
      try {
        req?.destroy()
      } catch {
        // 忽略
      }
      res = null
      req = null
    }

    const resetStall = (): void => {
      clearStall()
      stallTimer = setTimeout(() => {
        fail(new SupportServiceError('更新安装包下载超时，请稍后重试'))
      }, stallTimeoutMs)
    }

    const closeSinkThen = (stream: fs.WriteStream, done: () => void): void => {
      let called = false
      const once = (): void => {
        if (called) return
        called = true
        done()
      }
      if (stream.closed) {
        once()
        return
      }
      stream.once('close', once)
      try {
        stream.destroy()
      } catch {
        once()
      }
    }

    const fail = (error: SupportServiceError): void => {
      if (settled) return
      settled = true
      destroyTransport()
      const finish = (): void => {
        this.unlinkQuiet(partPath)
        if (this.generation === gen) {
          this.active = null
          this.setState({
            phase: 'error',
            version,
            receivedBytes: received,
            totalBytes,
            percent: computePercent(received, totalBytes),
            bytesPerSecond: null,
            error: error.message,
          })
        }
        rejectPromise(error)
      }
      const currentSink = sink
      sink = null
      if (currentSink) closeSinkThen(currentSink, finish)
      else finish()
    }

    const cancel = (silent = false): void => {
      if (settled) return
      settled = true
      destroyTransport()
      const cancelledState: UpdateDownloadState = {
        phase: 'cancelled',
        version,
        receivedBytes: received,
        totalBytes,
        percent: computePercent(received, totalBytes),
        bytesPerSecond: null,
      }
      const finish = (): void => {
        this.unlinkQuiet(partPath)
        if (this.generation === gen) {
          this.active = null
          if (!silent) this.setState(cancelledState)
        }
        resolvePromise(cancelledState)
      }
      const currentSink = sink
      sink = null
      if (currentSink) closeSinkThen(currentSink, finish)
      else finish()
    }

    const emitProgress = (): void => {
      if (settled || this.generation !== gen) return
      const now = Date.now()
      if (now - lastEmitAt < PROGRESS_THROTTLE_MS) return
      lastEmitAt = now
      const elapsedSeconds = (now - startedAt) / 1000
      const bps = elapsedSeconds > 0.05 ? Math.round(received / elapsedSeconds) : null
      this.setState({
        phase: 'downloading',
        version,
        receivedBytes: received,
        totalBytes,
        percent: computePercent(received, totalBytes),
        bytesPerSecond: bps,
      })
    }

    const failVerification = (message: string): void => {
      fail(new SupportServiceError(message))
    }

    const finalize = async (): Promise<void> => {
      if (settled) return
      destroyTransport()
      this.setState({
        phase: 'verifying',
        version,
        receivedBytes: received,
        totalBytes,
        percent: computePercent(received, totalBytes),
        bytesPerSecond: null,
      })

      // 1. 文件大小校验
      let size = 0
      try {
        size = fs.statSync(partPath).size
      } catch {
        failVerification('更新安装包校验失败，请重新下载')
        return
      }
      if (size <= 0 || received !== size) {
        failVerification('更新安装包校验失败，请重新下载')
        return
      }
      if (expectedSize !== null && size !== expectedSize) {
        failVerification('更新安装包大小与预期不符，已拒绝')
        return
      }

      // 2. Windows PE 魔数（MZ = 0x4d 0x5a）
      let magicOk = false
      try {
        const fd = fs.openSync(partPath, 'r')
        try {
          const header = Buffer.alloc(2)
          const n = fs.readSync(fd, header, 0, 2, 0)
          magicOk = n === 2 && header[0] === 0x4d && header[1] === 0x5a
        } finally {
          fs.closeSync(fd)
        }
      } catch {
        magicOk = false
      }
      if (!magicOk) {
        failVerification('更新安装包格式校验失败，已拒绝')
        return
      }

      // 3. SHA-256（timingSafeEqual）
      let digest = ''
      try {
        digest = hash.digest('hex')
      } catch {
        digest = ''
      }
      if (!sha256Equal(digest, expectedSha)) {
        failVerification('更新安装包完整性校验失败，已拒绝')
        return
      }

      // 4. 原子重命名 .part -> .exe
      if (settled) return
      let renamed = false
      try {
        this.unlinkQuiet(exePath)
        fs.renameSync(partPath, exePath)
        renamed = true
      } catch {
        renamed = false
      }
      if (!renamed) {
        failVerification('无法保存更新安装包，请检查磁盘空间')
        return
      }
      if (settled) return
      settled = true
      destroyTransport()
      const elapsedSeconds = (Date.now() - startedAt) / 1000
      const finalState: UpdateDownloadState = {
        phase: 'ready',
        version,
        receivedBytes: size,
        totalBytes: size,
        percent: 100,
        bytesPerSecond: elapsedSeconds > 0.05 ? Math.round(size / elapsedSeconds) : null,
      }
      if (this.generation === gen) {
        this.ready = { version, filePath: exePath, sha256: expectedSha }
        this.active = null
        this.setState(finalState)
      }
      this.log('INFO', `更新安装包已下载并校验通过: ${version}`)
      resolvePromise(finalState)
    }

    const requestUrl = (urlString: string): void => {
      if (settled) return
      let parsed: URL
      try {
        parsed = new URL(urlString)
      } catch {
        fail(new SupportServiceError('更新安装包地址不可信，已拒绝'))
        return
      }
      const transport = parsed.protocol === 'https:' ? https : http
      const hostname = parsed.hostname.replace(/^\[/, '').replace(/\]$/, '')

      const onResponse = (response: http.IncomingMessage): void => {
        if (settled) {
          try {
            response.resume()
          } catch {
            // 忽略
          }
          return
        }
        res = response
        const status = response.statusCode ?? 0

        if (status === 301 || status === 302 || status === 303 || status === 307 || status === 308) {
          const location = response.headers.location
          try {
            response.resume()
          } catch {
            // 忽略
          }
          if (typeof location !== 'string' || !location.trim()) {
            fail(new SupportServiceError('更新安装包下载失败，请稍后重试'))
            return
          }
          if (redirectCount >= MAX_REDIRECTS) {
            fail(new SupportServiceError('更新安装包重定向过多，已拒绝'))
            return
          }
          let nextUrl: string
          try {
            nextUrl = new URL(location, urlString).toString()
          } catch {
            fail(new SupportServiceError('更新安装包地址不可信，已拒绝'))
            return
          }
          const redirectCheck = this.checkRedirectUrl(nextUrl, initialHost)
          if (!redirectCheck.ok || !redirectCheck.url) {
            fail(new SupportServiceError('更新安装包地址不可信，已拒绝'))
            return
          }
          redirectCount += 1
          try {
            response.destroy()
          } catch {
            // 忽略
          }
          res = null
          req = null
          requestUrl(redirectCheck.url)
          return
        }

        if (status !== 200) {
          try {
            response.resume()
          } catch {
            // 忽略
          }
          fail(new SupportServiceError(mapDownloadStatus(status)))
          return
        }

        const contentLengthHeader = response.headers['content-length']
        let contentLength: number | null = null
        if (typeof contentLengthHeader === 'string' && /^\d+$/.test(contentLengthHeader.trim())) {
          const n = Number(contentLengthHeader.trim())
          if (Number.isFinite(n) && n >= 0) contentLength = n
        }
        if (contentLength !== null) {
          if (contentLength > maxBytes) {
            try {
              response.resume()
            } catch {
              // 忽略
            }
            fail(new SupportServiceError('更新安装包过大，已拒绝'))
            return
          }
          if (contentLength > 0 && expectedSize !== null && contentLength !== expectedSize) {
            try {
              response.resume()
            } catch {
              // 忽略
            }
            fail(new SupportServiceError('更新安装包大小与预期不符，已拒绝'))
            return
          }
          if (contentLength > 0) totalBytes = contentLength
        }

        try {
          this.ensureUpdatesDir()
          sink = fs.createWriteStream(partPath, { flags: 'w' })
        } catch {
          try {
            response.resume()
          } catch {
            // 忽略
          }
          fail(new SupportServiceError('无法写入更新安装包，请检查磁盘空间'))
          return
        }
        const currentSink = sink
        currentSink.on('error', () => {
          fail(new SupportServiceError('无法写入更新安装包，请检查磁盘空间'))
        })

        startedAt = Date.now()
        lastEmitAt = 0
        resetStall()

        response.on('data', (chunk: Buffer) => {
          if (settled) return
          resetStall()
          const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)
          received += buf.length
          if (received > maxBytes) {
            fail(new SupportServiceError('更新安装包过大，已拒绝'))
            return
          }
          hash.update(buf)
          if (sink && !sink.write(buf)) {
            response.pause()
            sink.once('drain', () => {
              if (!settled) response.resume()
            })
          }
          emitProgress()
        })
        response.on('error', () => {
          fail(new SupportServiceError('更新安装包下载中断，请稍后重试'))
        })
        response.on('aborted', () => {
          fail(new SupportServiceError('更新安装包下载中断，请稍后重试'))
        })
        response.on('end', () => {
          if (settled) return
          clearStall()
          if (response.complete === false || !sink) {
            fail(new SupportServiceError('更新安装包下载中断，请稍后重试'))
            return
          }
          const finalSink = sink
          let finished = false
          finalSink.once('finish', () => {
            finished = true
          })
          finalSink.once('close', () => {
            if (settled) return
            if (!finished) {
              fail(new SupportServiceError('无法写入更新安装包，请检查磁盘空间'))
              return
            }
            sink = null
            void finalize()
          })
          finalSink.end()
        })
      }

      let request: http.ClientRequest
      try {
        request = transport.request(
          {
            protocol: parsed.protocol,
            hostname,
            port: parsed.port ? Number(parsed.port) : undefined,
            path: `${parsed.pathname}${parsed.search}`,
            method: 'GET',
            headers: {
              'User-Agent': this.deps.userAgent(),
              Accept: 'application/octet-stream',
              'Accept-Encoding': 'identity',
              Host: parsed.host,
            },
          },
          onResponse,
        )
      } catch {
        fail(new SupportServiceError('更新安装包下载失败，请稍后重试'))
        return
      }
      req = request
      if (redirectCount === 0) resetStall()
      request.on('error', () => {
        fail(new SupportServiceError('无法下载更新安装包，请检查网络'))
      })
      request.end()
    }

    requestUrl(initialUrl)

    return { version, promise, cancel }
  }

  async cancelDownload(): Promise<void> {
    if (this.active) {
      const active = this.active
      this.active = null
      active.cancel(false)
      return
    }
    if (this.state.phase === 'downloading' || this.state.phase === 'verifying') {
      this.generation += 1
      this.cleanupResidualFiles(['.part'])
      this.setState({
        phase: 'cancelled',
        version: this.state.version,
        receivedBytes: this.state.receivedBytes,
        totalBytes: this.state.totalBytes,
        percent: computePercent(this.state.receivedBytes, this.state.totalBytes),
        bytesPerSecond: null,
      })
    }
    // idle / ready / error / cancelled：保持不变
  }

  invalidate(): void {
    this.generation += 1
    const active = this.active
    this.active = null
    if (active) {
      try {
        active.cancel(true)
      } catch {
        // 忽略
      }
    }
    this.ready = null
    this.cleanupResidualFiles(['.part'])
    this.setState({ ...IDLE_STATE })
  }

  async installReady(expectedVersion: string): Promise<void> {
    const expected = typeof expectedVersion === 'string' ? expectedVersion.trim() : ''
    if (!expected) {
      throw new SupportServiceError('更新版本不匹配，已拒绝')
    }
    const ready = this.ready
    if (!ready || this.state.phase !== 'ready' || ready.version !== expected) {
      throw new SupportServiceError('更新安装包尚未就绪，请先完成下载')
    }
    this.assertInsideUpdatesDir(ready.filePath)
    if (!fs.existsSync(ready.filePath)) {
      this.ready = null
      this.setState({
        phase: 'error',
        version: expected,
        receivedBytes: 0,
        totalBytes: null,
        percent: null,
        bytesPerSecond: null,
        error: '更新安装包已丢失，请重新下载',
      })
      throw new SupportServiceError('更新安装包已丢失，请重新下载')
    }

    // 安装前二次重算落盘文件 SHA-256
    const actualSha = await sha256File(ready.filePath)
    if (!sha256Equal(actualSha, ready.sha256)) {
      this.unlinkQuiet(ready.filePath)
      this.ready = null
      this.setState({
        phase: 'error',
        version: expected,
        receivedBytes: 0,
        totalBytes: null,
        percent: null,
        bytesPerSecond: null,
        error: '更新安装包完整性校验失败，已拒绝',
      })
      throw new SupportServiceError('更新安装包完整性校验失败，已拒绝')
    }

    if (!this.deps.launchInstaller) {
      throw new SupportServiceError('无法启动更新安装程序，请稍后重试')
    }

    this.setState({
      phase: 'installing',
      version: expected,
      receivedBytes: this.state.receivedBytes,
      totalBytes: this.state.totalBytes,
      percent: 100,
      bytesPerSecond: null,
    })
    try {
      await this.deps.launchInstaller(ready.filePath, [...INSTALLER_ARGS])
    } catch {
      this.setState({
        phase: 'error',
        version: expected,
        receivedBytes: this.state.receivedBytes,
        totalBytes: this.state.totalBytes,
        percent: null,
        bytesPerSecond: null,
        error: '无法启动更新安装程序，请稍后重试',
      })
      throw new SupportServiceError('无法启动更新安装程序，请稍后重试')
    }
  }
}

export function createStandaloneUpdater(deps: StandaloneUpdaterDeps): StandaloneUpdater {
  return new StandaloneUpdater(deps)
}
