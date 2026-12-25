/**
 * 支持服务主进程控制器：版本检查、商店/独立版分流、本地日志预览、反馈提交与进度查询。
 *
 * 所有网络请求只在手动操作或用户已授权的周期任务触发时经主进程发出；服务不可用/超时只影响
 * 该次操作，不影响录制。渲染进程永远拿不到反馈查询凭证，也不能传入下载网址。
 *
 * 凭证隔离：本地反馈凭证按“受信支持服务基地址”分作用域存放，切换服务地址不会把旧服务
 * 的 token 发给新服务；列表刷新与并发提交按 id 合并，避免旧快照覆盖新记录。
 */

import path from 'path'
import { createHash } from 'crypto'
import {
  STORE_DEEP_LINK,
  STORE_WEB_URL,
  SUPPORT_PRIORITIES,
  compareVersions,
  computeChannel,
  isBuildTimeStoreBuild,
  isValidSha256Hex,
  isValidVersion,
  resolveDownloadHostsInput,
  resolveSupportApiBaseUrl,
  resolveSupportApiInput,
  validateDownloadUrl,
  type SupportChannel,
  type UpdatePriority,
} from './supportConfig'
import {
  createStandaloneUpdater,
  IN_APP_UPDATE_SUPPORTED,
  type StandaloneUpdaterLike,
  type UpdateDownloadState,
} from './standaloneUpdater'
import { requestSupportJson, SupportServiceError } from './supportClient'
import {
  loadCredentialEntries,
  publicFeedbackList,
  saveCredentialEntries,
  type CredentialCrypto,
  type PublicFeedbackItem,
  type StoredFeedbackEntry,
} from './supportCredentials'
import { buildLogPreview } from './supportLogs'
import {
  makeFeedbackSummary,
  validateFeedbackInput,
  type FeedbackKind,
} from './supportValidation'

export interface SupportInfo {
  version: string
  channel: SupportChannel
  configured: boolean
  inAppUpdateSupported: boolean
}

export interface SupportUpdate {
  available: boolean
  version?: string
  title?: string
  highlights?: string[]
  priority?: UpdatePriority
  canInAppUpdate?: boolean
  installerSize?: number
}

export interface SupportControllerDeps {
  version: string
  isPackaged: boolean
  windowsStore: unknown
  userDataDir: string
  logsDir: string
  platform: NodeJS.Platform
  env: NodeJS.ProcessEnv
  openExternal: (url: string) => Promise<void>
  crypto: CredentialCrypto | null
  now?: () => Date
  log?: (level: 'INFO' | 'WARN' | 'ERROR', message: string) => void
  requestTimeoutMs?: number
  submitTimeoutMs?: number
  /** 默认取构建期常量 __LSC_STORE_BUILD__（Store 构建为 true，应用内更新整镐禁用）。 */
  isStoreBuild?: boolean
  /** 测试可注入替身；null 表示禁用应用内更新。 */
  updater?: StandaloneUpdaterLike | null
  onUpdateDownloadState?: (state: UpdateDownloadState) => void
  launchInstallerAndQuit?: (installerPath: string, args: string[]) => Promise<void>
}

interface CachedDownload {
  version: string
  url: string
  baseUrl: string
  installerUrl?: string
  installerSha256?: string
  installerSize?: number | null
}

const FEEDBACK_STATUSES: readonly string[] = [
  'new',
  'processing',
  'accepted',
  'resolved',
  'closed',
]
const FEEDBACK_KINDS: readonly FeedbackKind[] = ['bug', 'suggestion', 'other']
const MAX_LOCAL_ENTRIES = 50

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isValidFeedbackId(value: unknown): value is string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{8,128}$/.test(value)
}

function cleanText(value: unknown, maxLength: number): string {
  if (typeof value !== 'string') return ''
  return value.trim().slice(0, maxLength)
}

function cleanHighlights(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  const result: string[] = []
  for (const item of value) {
    if (result.length >= 10) break
    if (typeof item !== 'string') continue
    const cleaned = item.trim().slice(0, 200)
    if (cleaned) result.push(cleaned)
  }
  return result
}

function cleanPriority(value: unknown): UpdatePriority {
  if (typeof value === 'string' && (SUPPORT_PRIORITIES as readonly string[]).includes(value)) {
    return value as UpdatePriority
  }
  return 'normal'
}

/** 判断刷新结果是否比本地当前记录更旧（用于并发刷新按 updatedAt 防止过期覆盖）。 */
function isOlderUpdatedAt(candidate: string | undefined, current: string | undefined): boolean {
  if (!candidate) return Boolean(current)
  if (!current) return false
  const candidateTime = Date.parse(candidate)
  const currentTime = Date.parse(current)
  if (!Number.isNaN(candidateTime) && !Number.isNaN(currentTime)) {
    return candidateTime < currentTime
  }
  return candidate < current
}

export class SupportController {
  private readonly deps: SupportControllerDeps
  private readonly isStoreBuild: boolean
  private readonly updater: StandaloneUpdaterLike | null
  private lastPreviewedLogs: string | null = null
  private cachedDownload: CachedDownload | null = null
  private entries: StoredFeedbackEntry[] = []
  private entriesBaseUrl: string | null = null
  private entriesLoaded = false
  private warnedUnavailableCrypto = false
  private inFlightCheck: Promise<SupportUpdate> | null = null
  private refreshSequence = 0
  private readonly appliedRefreshSeq = new Map<string, number>()

  constructor(deps: SupportControllerDeps) {
    this.deps = deps
    this.isStoreBuild =
      typeof deps.isStoreBuild === 'boolean' ? deps.isStoreBuild : isBuildTimeStoreBuild()
    if (deps.updater !== undefined) {
      this.updater = deps.updater
    } else if (
      !this.isStoreBuild &&
      computeChannel(deps.windowsStore) === 'standalone' &&
      IN_APP_UPDATE_SUPPORTED
    ) {
      this.updater = createStandaloneUpdater({
        updatesDir: path.join(deps.userDataDir, 'updates'),
        isPackaged: deps.isPackaged,
        userAgent: () => this.userAgent(),
        allowedDownloadHosts: () => this.allowedDownloadHosts(),
        onStateChange: (state) => {
          deps.onUpdateDownloadState?.(state)
        },
        log: deps.log,
        launchInstaller: async (installerPath, args) => {
          if (!deps.launchInstallerAndQuit) {
            throw new SupportServiceError('无法启动更新安装程序，请稍后重试')
          }
          await deps.launchInstallerAndQuit(installerPath, args)
        },
      })
    } else {
      this.updater = null
    }
    const raw = this.rawSupportApiUrl()
    if (raw.trim()) {
      const resolved = resolveSupportApiBaseUrl(raw, { isPackaged: deps.isPackaged })
      if (!resolved.configured) {
        this.log('WARN', '支持服务地址配置无效，已按未配置处理')
      }
    }
  }

  private log(level: 'INFO' | 'WARN' | 'ERROR', message: string): void {
    if (this.deps.log) this.deps.log(level, message)
  }

  private nowIso(): string {
    const now = this.deps.now ? this.deps.now() : new Date()
    return now.toISOString()
  }

  /** 运行时环境变量优先，其次为分发者构建期注入的常量；都无则未配置。 */
  private rawSupportApiUrl(): string {
    return resolveSupportApiInput(this.deps.env)
  }

  private resolveConfig() {
    return resolveSupportApiBaseUrl(this.rawSupportApiUrl(), {
      isPackaged: this.deps.isPackaged,
    })
  }

  private allowedDownloadHosts(): string[] {
    return resolveDownloadHostsInput(this.deps.env)
  }

  private userAgent(): string {
    return `LSC-App/${this.deps.version}`
  }

  /** 每个受信服务地址独立一个凭证文件（作用域 = baseUrl 的 SHA-256 前缀）。 */
  private credentialFileFor(baseUrl: string): string {
    const scope = createHash('sha256')
      .update(`lsc-support-credential-scope:${baseUrl}`, 'utf8')
      .digest('hex')
      .slice(0, 32)
    return path.join(this.deps.userDataDir, 'support', 'credentials', `${scope}.json`)
  }

  /**
   * 只加载当前受信服务地址作用域内的本地记录；地址变化时切换到对应作用域，
   * 未配置时返回空清单（不会读取或使用任何旧服务凭证）。
   */
  private ensureEntries(baseUrl: string | null): StoredFeedbackEntry[] {
    if (!baseUrl) {
      this.entries = []
      this.entriesBaseUrl = null
      this.entriesLoaded = true
      this.appliedRefreshSeq.clear()
      return this.entries
    }
    if (!this.entriesLoaded || this.entriesBaseUrl !== baseUrl) {
      this.entriesBaseUrl = baseUrl
      this.entriesLoaded = true
      this.appliedRefreshSeq.clear()
      if (!this.deps.crypto) {
        // 无加密能力时磁盘记录无法解密（也从不写明文），仅使用内存副本
        this.entries = []
      } else {
        this.entries = loadCredentialEntries(this.credentialFileFor(baseUrl), this.deps.crypto)
      }
    }
    return this.entries
  }

  private persistEntries(baseUrl: string): void {
    if (!this.deps.crypto) {
      if (!this.warnedUnavailableCrypto && this.entries.length > 0) {
        this.warnedUnavailableCrypto = true
        this.log('WARN', '系统加密不可用，反馈查询凭证仅在本次会话内存中保留')
      }
      return
    }
    const ok = saveCredentialEntries(this.credentialFileFor(baseUrl), this.entries, this.deps.crypto)
    if (!ok) {
      this.log('WARN', '本地反馈凭证保存失败，旧凭证文件已保留，本次会话仍可在内存中查询进度')
    }
  }

  getInfo(): SupportInfo {
    const config = this.resolveConfig()
    const channel = computeChannel(this.deps.windowsStore)
    return {
      version: this.deps.version,
      channel,
      configured: config.configured,
      inAppUpdateSupported:
        !this.isStoreBuild && channel === 'standalone' && Boolean(this.updater),
    }
  }

  /** 同一时刻只允许一个检查流程；重复调用复用同一结果，避免并发覆盖下载缓存。 */
  async checkUpdate(): Promise<SupportUpdate> {
    if (this.inFlightCheck) return this.inFlightCheck
    const promise = this.performCheckUpdate()
    this.inFlightCheck = promise
    try {
      return await promise
    } finally {
      if (this.inFlightCheck === promise) this.inFlightCheck = null
    }
  }

  private async performCheckUpdate(): Promise<SupportUpdate> {
    // 先失效旧下载缓存：失败、撤回、未发布或未实测后都不得继续打开旧缓存链接
    this.cachedDownload = null
    // 同时作废主进程内已下载的安装包缓存/进行中的下载（旧版本或已撤回的安装包不得再被安装）
    this.updater?.invalidate()
    const config = this.resolveConfig()
    if (!config.configured || !config.baseUrl) {
      throw new SupportServiceError('未配置更新服务，无法检查更新')
    }
    const baseUrl = config.baseUrl
    const channel = computeChannel(this.deps.windowsStore)
    const url =
      `${baseUrl}/api/v1/version?channel=${encodeURIComponent(channel)}` +
      `&current=${encodeURIComponent(this.deps.version)}`
    const data = await requestSupportJson(url, {
      timeoutMs: this.deps.requestTimeoutMs ?? 8000,
      maxResponseBytes: 64 * 1024,
      userAgent: this.userAgent(),
    })
    if (!isRecord(data)) {
      throw new SupportServiceError('更新服务返回了无法识别的数据')
    }
    if (data.channel !== undefined && data.channel !== channel) {
      throw new SupportServiceError('更新服务返回了无法识别的数据')
    }
    if (data.published !== true) {
      // 无已发布版本不等于“已是最新”：明确报错由 UI 展示提示
      throw new SupportServiceError(
        channel === 'store'
          ? '商店渠道暂未发布已实测版本，无法确认更新；可在 Microsoft Store 中查看'
          : '当前渠道暂无已发布版本，无法确认是否有更新',
      )
    }
    if (channel === 'store' && data.storeTested !== true) {
      // 商店渠道保留人工渠道兜底：未标记实测前不声称有更新，也不误报已是最新
      // 说明：当前打包约束下未接入 Windows StoreContext 原生只读更新检测（需原生扩展或
      // 运行期外部工具），也不抓取网页/调用非官方接口，因此只能依赖管理员实测标记。
      throw new SupportServiceError(
        '商店渠道版本尚未标记为已实测，无法确认更新；可在 Microsoft Store 中查看',
      )
    }
    const remoteVersion = data.version
    if (!isValidVersion(remoteVersion)) {
      throw new SupportServiceError('更新服务返回了无法识别的数据')
    }
    const normalizedVersion = remoteVersion.trim().replace(/^v/i, '')
    if (compareVersions(normalizedVersion, this.deps.version) <= 0) {
      // 已发布且（商店）已实测的版本不高于当前版本：才是真正的已是最新
      return { available: false }
    }
    if (data.available !== true) {
      throw new SupportServiceError('更新服务返回的版本状态不一致，无法确认更新')
    }
    if (channel === 'store') {
      return this.buildUpdateResult(normalizedVersion, data)
    }
    const check = validateDownloadUrl(data.downloadUrl, this.allowedDownloadHosts())
    if (!check.ok || !check.url) {
      throw new SupportServiceError('更新下载地址不可信，已拒绝')
    }
    const installer = this.extractInstallerInfo(data)
    this.cachedDownload = {
      version: normalizedVersion,
      url: check.url,
      baseUrl,
      installerUrl: installer?.installerUrl,
      installerSha256: installer?.installerSha256,
      installerSize: installer?.installerSize ?? null,
    }
    const result = this.buildUpdateResult(normalizedVersion, data)
    if (installer && this.updater) {
      result.canInAppUpdate = true
      if (installer.installerSize !== null) result.installerSize = installer.installerSize
    } else {
      result.canInAppUpdate = false
    }
    return result
  }

  /**
   * 从版本接口响应里提取并校验应用内安装包信息（仅存主进程内存，绝不返回给渲染进程）。
   * 缺失或任一非法都返回 null：不影响 downloadUrl 兜底，只把 canInAppUpdate 置为 false。
   */
  private extractInstallerInfo(
    data: Record<string, unknown>,
  ): { installerUrl: string; installerSha256: string; installerSize: number | null } | null {
    const rawSha = data.installerSha256
    if (!isValidSha256Hex(rawSha)) return null
    const urlCheck = validateDownloadUrl(data.installerUrl, this.allowedDownloadHosts())
    if (!urlCheck.ok || !urlCheck.url) return null
    const rawSize = data.installerSize
    let installerSize: number | null = null
    if (typeof rawSize === 'number' && Number.isSafeInteger(rawSize) && rawSize > 0) {
      installerSize = rawSize
    }
    return {
      installerUrl: urlCheck.url,
      installerSha256: rawSha.trim(),
      installerSize,
    }
  }

  private buildUpdateResult(version: string, data: Record<string, unknown>): SupportUpdate {
    const result: SupportUpdate = { available: true, version }
    const title = cleanText(data.title, 120)
    if (title) result.title = title
    const highlights = cleanHighlights(data.highlights)
    if (highlights.length > 0) result.highlights = highlights
    result.priority = cleanPriority(data.priority)
    return result
  }

  async openUpdate(): Promise<void> {
    const channel = computeChannel(this.deps.windowsStore)
    if (channel === 'store') {
      // 商店版固定深链；服务未配置也允许用户自行打开商店查看更新
      try {
        await this.deps.openExternal(STORE_DEEP_LINK)
        return
      } catch {
        try {
          await this.deps.openExternal(STORE_WEB_URL)
          return
        } catch {
          throw new SupportServiceError('无法打开应用商店页面')
        }
      }
    }
    const cached = this.cachedDownload
    const config = this.resolveConfig()
    if (
      !cached ||
      !config.configured ||
      !config.baseUrl ||
      cached.baseUrl !== config.baseUrl
    ) {
      this.cachedDownload = null
      throw new SupportServiceError('请先检查更新，确认有新版本后再打开下载页')
    }
    const check = validateDownloadUrl(cached.url, this.allowedDownloadHosts())
    if (!check.ok || !check.url) {
      this.cachedDownload = null
      throw new SupportServiceError('更新下载链接不可信，已拒绝')
    }
    try {
      await this.deps.openExternal(check.url)
    } catch {
      throw new SupportServiceError('无法打开更新下载页')
    }
  }

  private requireUpdater(): StandaloneUpdaterLike {
    const channel = computeChannel(this.deps.windowsStore)
    if (channel === 'store' || this.isStoreBuild || !this.updater) {
      throw new SupportServiceError('当前渠道不支持应用内更新')
    }
    return this.updater
  }

  /** 开始下载已缓存（由 checkUpdate 验证过的）应用内安装包。 */
  async startUpdateDownload(): Promise<UpdateDownloadState> {
    const updater = this.requireUpdater()
    const cached = this.cachedDownload
    const config = this.resolveConfig()
    if (!cached || !config.configured || !config.baseUrl || cached.baseUrl !== config.baseUrl) {
      this.cachedDownload = null
      throw new SupportServiceError('请先检查更新，确认有新版本后再下载')
    }
    if (!cached.installerUrl || !isValidSha256Hex(cached.installerSha256)) {
      throw new SupportServiceError('当前更新未提供应用内安装包，请打开下载页手动下载')
    }
    const installerCheck = validateDownloadUrl(cached.installerUrl, this.allowedDownloadHosts())
    if (!installerCheck.ok || !installerCheck.url) {
      this.cachedDownload = null
      throw new SupportServiceError('更新安装包地址不可信，已拒绝')
    }
    return updater.startDownload({
      version: cached.version,
      installerUrl: installerCheck.url,
      installerSha256: cached.installerSha256,
      installerSize: cached.installerSize ?? null,
    })
  }

  async cancelUpdateDownload(): Promise<void> {
    const updater = this.requireUpdater()
    await updater.cancelDownload()
  }

  async installDownloadedUpdate(): Promise<void> {
    const updater = this.requireUpdater()
    const cached = this.cachedDownload
    const config = this.resolveConfig()
    if (!cached || !config.configured || !config.baseUrl || cached.baseUrl !== config.baseUrl) {
      this.cachedDownload = null
      throw new SupportServiceError('请先检查更新并下载安装包')
    }
    if (!cached.installerUrl || !isValidSha256Hex(cached.installerSha256)) {
      throw new SupportServiceError('当前更新未提供应用内安装包，无法安装')
    }
    await updater.installReady(cached.version)
  }

  getUpdateDownloadState(): UpdateDownloadState {
    const updater = this.requireUpdater()
    return updater.getState()
  }

  /** 纯本地：读取日志尾部、允许列表过滤并深度脱敏；记录本次预览内容用于提交校验。 */
  previewLogs(): string {
    const text = buildLogPreview(this.deps.logsDir)
    this.lastPreviewedLogs = text
    return text
  }

  async submitFeedback(raw: unknown): Promise<{ id: string }> {
    const config = this.resolveConfig()
    if (!config.configured || !config.baseUrl) {
      throw new SupportServiceError('反馈服务未配置，无法提交反馈')
    }
    const baseUrl = config.baseUrl
    const validated = validateFeedbackInput(raw, { previewedLogs: this.lastPreviewedLogs })
    const channel = computeChannel(this.deps.windowsStore)
    const payload: Record<string, unknown> = {
      kind: validated.kind,
      description: validated.description,
      screenshots: validated.screenshots,
      version: this.deps.version,
      platform: this.deps.platform,
      channel,
    }
    if (validated.category !== undefined) payload.category = validated.category
    if (validated.contact !== undefined) payload.contact = validated.contact
    if (validated.logs !== undefined) payload.logs = validated.logs

    const data = await requestSupportJson(`${baseUrl}/api/v1/feedback`, {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: this.deps.submitTimeoutMs ?? 30000,
      maxResponseBytes: 64 * 1024,
      userAgent: this.userAgent(),
    })
    if (!isRecord(data) || !isValidFeedbackId(data.id)) {
      throw new SupportServiceError('反馈服务返回了无法识别的数据')
    }
    const token = data.token
    if (typeof token !== 'string' || token.length < 16 || token.length > 256) {
      throw new SupportServiceError('反馈服务返回了无法识别的数据')
    }
    const entry: StoredFeedbackEntry = {
      id: data.id,
      token,
      kind: validated.kind,
      summary: makeFeedbackSummary(validated.description),
      status: typeof data.status === 'string' && data.status ? data.status.slice(0, 32) : 'new',
      createdAt:
        typeof data.createdAt === 'string' && data.createdAt ? data.createdAt : this.nowIso(),
    }
    // 以提交时捕获的受信服务地址作用域保存凭证；若环境期间切换，会切换到该作用域文件，
    // 不会把此服务凭证混入另一个服务。
    const entries = this.ensureEntries(baseUrl)
    entries.unshift(entry)
    if (entries.length > MAX_LOCAL_ENTRIES) entries.length = MAX_LOCAL_ENTRIES
    this.persistEntries(baseUrl)
    // 本次预览已随本次提交消耗；下次附带日志必须重新预览
    this.lastPreviewedLogs = null
    this.log('INFO', '反馈已提交并保存本地查询凭证')
    return { id: entry.id }
  }

  private async fetchFeedbackStatus(
    baseUrl: string,
    entry: StoredFeedbackEntry,
  ): Promise<StoredFeedbackEntry | null> {
    let data: unknown
    try {
      data = await requestSupportJson(
        `${baseUrl}/api/v1/feedback/${encodeURIComponent(entry.id)}`,
        {
          headers: { 'X-Feedback-Token': entry.token },
          timeoutMs: this.deps.requestTimeoutMs ?? 8000,
          maxResponseBytes: 64 * 1024,
          userAgent: this.userAgent(),
        },
      )
    } catch (error) {
      if (
        error instanceof SupportServiceError &&
        (error.status === 404 || error.status === 401 || error.status === 403)
      ) {
        // 反馈已被删除或凭证失效：保留本地记录，不把它当成刷新失败
        return null
      }
      throw error
    }
    if (!isRecord(data) || data.id !== entry.id) {
      throw new SupportServiceError('反馈服务返回了无法识别的数据')
    }
    if (typeof data.status !== 'string' || !FEEDBACK_STATUSES.includes(data.status)) {
      throw new SupportServiceError('反馈服务返回了无法识别的数据')
    }
    const updated: StoredFeedbackEntry = { ...entry, status: data.status }
    if (typeof data.kind === 'string' && (FEEDBACK_KINDS as readonly string[]).includes(data.kind)) {
      updated.kind = data.kind as FeedbackKind
    }
    if (typeof data.summary === 'string' && data.summary.trim()) {
      updated.summary = data.summary.trim().slice(0, 200)
    }
    if (typeof data.createdAt === 'string' && data.createdAt) {
      updated.createdAt = data.createdAt
    }
    if (typeof data.updatedAt === 'string' && data.updatedAt) {
      updated.updatedAt = data.updatedAt
    }
    const reply = cleanText(data.reply, 2000)
    if (reply) updated.reply = reply
    else delete updated.reply
    const fixedVersion = cleanText(data.fixedVersion, 64)
    if (fixedVersion) updated.fixedVersion = fixedVersion
    else delete updated.fixedVersion
    return updated
  }

  /**
   * 把刷新结果按 id 合并进当前内存清单（不整表替换）：
   * - 并发提交新增的凭证不会被旧快照覆盖丢失；
   * - 并发刷新乱序返回时：较晚发起的刷新序列优先；updatedAt 更旧的响应不覆盖新状态
   *   （同时防止服务端秒级时间戳相同导致的旧响应覆盖）；
   * - token 始终保留本地当前值，不接受服务端响应携带的任何凭证。
   */
  private mergeRefreshedEntries(refreshed: StoredFeedbackEntry[], sequence: number): void {
    for (const updated of refreshed) {
      const index = this.entries.findIndex((entry) => entry.id === updated.id)
      if (index < 0) continue
      const lastSeq = this.appliedRefreshSeq.get(updated.id) ?? 0
      if (sequence < lastSeq) continue
      const current = this.entries[index]
      if (isOlderUpdatedAt(updated.updatedAt, current.updatedAt)) continue
      const merged: StoredFeedbackEntry = {
        id: current.id,
        token: current.token,
        kind: updated.kind,
        summary: updated.summary,
        status: updated.status,
        createdAt: updated.createdAt,
      }
      if (updated.reply) merged.reply = updated.reply
      if (updated.fixedVersion) merged.fixedVersion = updated.fixedVersion
      if (updated.updatedAt) merged.updatedAt = updated.updatedAt
      this.entries[index] = merged
      this.appliedRefreshSeq.set(updated.id, sequence)
    }
  }

  async listFeedback(refresh: boolean): Promise<PublicFeedbackItem[]> {
    const config = this.resolveConfig()
    const baseUrl = config.configured && config.baseUrl ? config.baseUrl : null
    const entries = this.ensureEntries(baseUrl)
    if (refresh !== true) {
      return publicFeedbackList(entries)
    }
    if (!baseUrl) {
      throw new SupportServiceError('反馈服务未配置，无法刷新进度')
    }
    if (entries.length === 0) return []
    const sequence = ++this.refreshSequence
    const snapshot = [...entries]
    // 逐条顺序请求（不并发，避免无限制并发压垮服务）；单条失败不丢弃此前成功项：
    // - 成功项合并进当前记录；
    // - 失败项保留原记录（旧状态不变）；
    // - 全部条目都因网络/服务故障失败时才 reject，明确“全部失败”语义。
    const refreshed: StoredFeedbackEntry[] = []
    let attempted = 0
    let failed = 0
    let lastFailure: SupportServiceError | null = null
    for (const entry of snapshot) {
      attempted += 1
      try {
        const updated = await this.fetchFeedbackStatus(baseUrl, entry)
        if (updated) refreshed.push(updated)
      } catch (error) {
        failed += 1
        lastFailure =
          error instanceof SupportServiceError
            ? error
            : new SupportServiceError('反馈进度刷新失败，请稍后重试')
      }
    }
    const latestConfig = this.resolveConfig()
    const currentBaseUrl = latestConfig.configured ? latestConfig.baseUrl : null
    if (currentBaseUrl === baseUrl && this.entriesBaseUrl === baseUrl) {
      if (refreshed.length > 0) {
        this.mergeRefreshedEntries(refreshed, sequence)
        this.persistEntries(baseUrl)
      }
      if (attempted > 0 && failed === attempted && lastFailure) {
        // 全部条目请求失败：明确 reject，但本地旧记录保持不动
        throw new SupportServiceError(lastFailure.message, { status: lastFailure.status, code: lastFailure.code })
      }
      if (failed > 0) {
        this.log('WARN', `反馈进度刷新部分失败：${failed}/${attempted}，已保留成功合并与失败项旧记录`)
      }
      return publicFeedbackList(this.entries)
    }
    // 刷新期间受信服务地址已切换：丢弃旧作用域结果，返回当前作用域清单（不跨服务混用）
    return publicFeedbackList(this.ensureEntries(currentBaseUrl))
  }
}
