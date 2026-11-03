import { app, BrowserWindow, ipcMain, dialog, shell, Tray, Menu, nativeImage, Notification, session } from 'electron'
import path from 'path'
import fs from 'fs'
import https from 'https'
import { createHash, randomBytes } from 'crypto'
import { spawn, execSync, ChildProcess } from 'child_process'
import { extractBackendWsUrl } from './backendUrl'
import { MAX_READ_LENGTH, normalizeRoot, parseReadRequest, resolveAllowedMediaPath } from './localMedia'
import {
  buildDiagnosticEntries,
  buildManifest,
  buildZipStore,
  LOG_TAIL_LINES,
  sanitizeSettings,
} from './diagnosticPack'

// ===== EPIPE 防护：stdout/stderr 管道断裂时不崩溃 =====
process.on('uncaughtException', (err: NodeJS.ErrnoException) => {
  if (err.code === 'EPIPE' || err.code === 'ERR_STREAM_DESTROYED') {
    // 管道已关闭（如父进程退出），静默忽略后续写入
    return
  }
  // 非 EPIPE 异常仍走默认行为（打印 + 退出）
  console.error('Uncaught Exception:', err)
  process.exit(1)
})

// ===== 全局日志持久化 =====
const _MAX_LOG_SIZE = 2 * 1024 * 1024 // 2MB
const _MAX_LOG_BACKUPS = 5
const _LOG_FLUSH_MS = 50
const _LOG_ERROR_COOLDOWN_MS = 5000

let _logBuffer: string[] = []
let _logFlushTimer: ReturnType<typeof setTimeout> | null = null
let _lastLogWriteErrorAt = 0

function _rotateLogFile(logFile: string): void {
  try {
    if (!fs.existsSync(logFile)) return
    const stats = fs.statSync(logFile)
    if (stats.size < _MAX_LOG_SIZE) return
    for (let i = _MAX_LOG_BACKUPS; i >= 1; i--) {
      const oldPath = `${logFile}.${i}`
      const newPath = `${logFile}.${i + 1}`
      if (i === _MAX_LOG_BACKUPS) {
        if (fs.existsSync(oldPath)) fs.unlinkSync(oldPath)
      } else {
        if (fs.existsSync(oldPath)) fs.renameSync(oldPath, newPath)
      }
    }
    fs.renameSync(logFile, `${logFile}.1`)
  } catch {
    // 轮转失败不应影响日志写入
  }
}

// backend-stdout.log 专用轮转：该文件由常驻 WriteStream 持续写入，
// 直接 rename 后流仍指向旧文件（Windows 共享删除语义），导致新文件永不增长、
// 旧文件无限膨胀。必须先关流 → 轮转 → 重新打开。
let _backendStdoutWriteCount = 0

function _rotateBackendStdoutLog(): void {
  try {
    const logPath = getBackendLogPath()
    if (!fs.existsSync(logPath)) return
    const stats = fs.statSync(logPath)
    if (stats.size < _MAX_LOG_SIZE) return
    if (backendLogStream) {
      try { backendLogStream.end() } catch { /* ignore */ }
      backendLogStream = null
    }
    for (let i = _MAX_LOG_BACKUPS; i >= 1; i--) {
      const oldPath = `${logPath}.${i}`
      const newPath = `${logPath}.${i + 1}`
      if (i === _MAX_LOG_BACKUPS) {
        if (fs.existsSync(oldPath)) fs.unlinkSync(oldPath)
      } else {
        if (fs.existsSync(oldPath)) fs.renameSync(oldPath, newPath)
      }
    }
    fs.renameSync(logPath, `${logPath}.1`)
    backendLogStream = fs.createWriteStream(logPath, { flags: 'a' })
    backendLogStream.on('error', () => {
      backendLogStream = null
    })
  } catch {
    // 轮转失败不应影响后端启动与日志写入
  }
}

function _scheduleLogFlush(logFile: string): void {
  if (_logFlushTimer) return
  _logFlushTimer = setTimeout(() => {
    _logFlushTimer = null
    const batch = _logBuffer.splice(0)
    if (!batch.length) return
    fs.appendFile(logFile, batch.join(''), 'utf-8', (err) => {
      if (!err) return
      const now = Date.now()
      if (now - _lastLogWriteErrorAt < _LOG_ERROR_COOLDOWN_MS) return
      _lastLogWriteErrorAt = now
      try { console.error('[appLog] 日志写入失败:', err) } catch { /* EPIPE safe */ }
    })
  }, _LOG_FLUSH_MS)
}

export function appLog(level: 'INFO' | 'WARN' | 'ERROR', module: string, msg: string): void {
  try {
    const logDir = path.join(app.getPath('userData'), 'logs')
    if (!fs.existsSync(logDir)) {
      fs.mkdirSync(logDir, { recursive: true })
    }
    const logFile = path.join(logDir, 'debug.log')
    const line = `${new Date().toISOString()} [${level}] [${module}] ${msg}\n`
    _logBuffer.push(line)
    _scheduleLogFlush(logFile)
    if (Math.random() < 0.01) {
      _rotateLogFile(logFile)
    }
    try {
      if (level === 'ERROR') {
        console.error(line.trim())
      } else if (level === 'WARN') {
        console.warn(line.trim())
      } else {
        console.log(line.trim())
      }
    } catch {
      // EPIPE: stdout 管道已断裂，静默跳过控制台输出
    }
  } catch {
    // 日志写入失败不应影响主进程稳定性
  }
}


// ===== 模块级状态 =====
let backendProcess: ChildProcess | null = null
let mainWindow: BrowserWindow | null = null
let tray: Tray | null = null
let backendLogStream: fs.WriteStream | null = null
// Python 解释器检测失败时缓存错误信息，待窗口加载完成后通知前端
let pythonDetectError: string | null = null
let backendWsUrl: string | null = null
let backendOutputBuffer = ''
const backendWsToken = randomBytes(32).toString('base64url')
// 依赖安装进程（用于前端取消或监控）
let depInstallProcess: ChildProcess | null = null
let depInstallCancelled = false

type StartupDependencyPhase = 'checking' | 'installing' | 'ready' | 'error'

interface StartupDependencyState {
  phase: StartupDependencyPhase
  result?: DepCheckResult
  error?: string
  /**
   * 机器可读的失败分类（BUG-01）：python_version / network / disk_space /
   * permission / no_matching_distribution / unknown。
   */
  errorReason?: string
  /** 核心组件就绪时，即使安装失败也允许「跳过并以降级模式启动」。 */
  canStartDegraded?: boolean
}

/**
 * 把后端分类出的失败原因映射成用户能行动的提示。
 *
 * 旧实现所有失败都写死「运行依赖安装失败，请检查网络后重试」——Python 3.13 上
 * 的真实原因是 `rapidocr-onnxruntime` 没有对应发行版，用户照着提示反复重试网络
 * 永远修不好（BUG-01）。
 */
function dependencyErrorMessage(reason: string): string {
  switch (reason) {
    case 'python_version':
      return '当前 Python 版本暂不支持，请使用 Python 3.10–3.12 后重试'
    case 'no_matching_distribution':
      return '依赖没有与当前 Python 版本匹配的发行版，请更新应用或改用受支持的 Python 版本'
    case 'disk_space':
      return '磁盘空间不足，请清理磁盘后重试'
    case 'permission':
      return '没有写入权限，请检查安装目录权限或以当前用户重新安装'
    case 'network':
      return '网络连接失败，请检查网络或代理后重试'
    default:
      return '运行依赖安装失败，请查看安装日志（logs/dependency-install.log）了解详情'
  }
}

let startupDependencyState: StartupDependencyState = { phase: 'checking' }
/** 最近一次安装失败的原因分类，供 ensureDependenciesThenStartBackend 取用。 */
let lastDependencyErrorReason = ''

function updateStartupDependencyState(state: StartupDependencyState): void {
  startupDependencyState = state
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('startup-dependency-state', state)
  }
}

/** 是否运行在 Microsoft Store / MSIX 容器中。
 *  Store 版必须零联网安装：所有 Python 依赖与 FFmpeg 都在 MSIX 包内，
 *  否则违反 10.2.5（Store 应用不得是其他应用的安装器）。
 */
function isStoreBuild(): boolean {
  return app.isPackaged && process.windowsStore === true
}

/**
 * 是否为自包含构建：包内已内置全部 Python 依赖与 FFmpeg。
 * Store 版必然自包含；自包含的 NSIS 版同样不应在运行时联网安装依赖
 * （否则会被判定为“其他应用的安装器”，政策 10.2.5）。
 * 注意：是否自包含只用于“依赖安装”相关逻辑，不影响更新来源判断（更新仍按 isStoreBuild）。
 */
function hasBundledRuntime(): boolean {
  if (!app.isPackaged) return false
  try {
    const pkgDir = path.join(process.resourcesPath, 'python-packages')
    const ffmpegExe = path.join(process.resourcesPath, 'ffmpeg', 'ffmpeg.exe')
    return fs.existsSync(path.join(pkgDir, 'numpy')) && fs.existsSync(ffmpegExe)
  } catch {
    return false
  }
}

interface AppSettings {
  autoLaunch: boolean
  minimizeToTray: boolean
  /** 渲染层 UI 语言偏好（'zh-CN' | 'en-US' | ''=未上报，默认中文） */
  locale: string
}

let settingsCache: AppSettings = {
  autoLaunch: false,
  minimizeToTray: false,
  locale: '',
}

// ===== 设置持久化 =====

function getSettingsFilePath(): string {
  return path.join(app.getPath('userData'), 'app-settings.json')
}

function loadSettings(): AppSettings {
  try {
    const filePath = getSettingsFilePath()
    if (fs.existsSync(filePath)) {
      const content = fs.readFileSync(filePath, 'utf-8')
      const parsed = JSON.parse(content)
      appLog('INFO', 'Settings', `读取本地设置成功: keys=${Object.keys(parsed).join(',')}`)
      return {
        autoLaunch: !!parsed.autoLaunch,
        minimizeToTray: !!parsed.minimizeToTray,
        locale: typeof parsed.locale === 'string' ? parsed.locale : '',
      }
    }
  } catch (err) {
    appLog('ERROR', 'Settings', `读取设置失败: ${err}`)
  }
  return { autoLaunch: false, minimizeToTray: false, locale: '' }
}

function saveSettings(settings: AppSettings): void {
  try {
    const content = JSON.stringify(settings, null, 2)
    fs.writeFileSync(getSettingsFilePath(), content, 'utf-8')
    appLog('INFO', 'Settings', `保存设置到本地成功: keys=${Object.keys(settings).join(',')}`)
  } catch (err) {
    appLog('ERROR', 'Settings', `写入设置失败: ${err}`)
  }
}

function pushSettingsToRenderer(): void {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('app:settings-changed', settingsCache)
  }
}

/** 渲染层是否上报了英文 UI（未上报时默认中文）。 */
function isEnglishUI(): boolean {
  return settingsCache.locale === 'en-US'
}

// ===== Python 后端管理 =====

function getBackendDir(): string {
  const devBackend = path.join(__dirname, '../../../python-backend')
  if (fs.existsSync(devBackend)) {
    return devBackend
  }
  return path.join(process.resourcesPath, 'python-backend')
}

function getBackendLogPath(): string {
  return path.join(app.getPath('userData'), 'logs', 'backend-stdout.log')
}

function getBackendProcessStatePath(): string {
  return path.join(app.getPath('userData'), 'runtime', 'backend-process.json')
}

function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

function cleanupRecordedOrphanBackend(): void {
  const statePath = getBackendProcessStatePath()
  try {
    const state = JSON.parse(fs.readFileSync(statePath, 'utf8')) as {
      backendPid?: number
      parentPid?: number
    }
    const backendPid = Number(state.backendPid || 0)
    const parentPid = Number(state.parentPid || 0)
    if (isProcessAlive(backendPid) && !isProcessAlive(parentPid)) {
      appLog('WARN', 'Backend', `发现孤儿后端 PID=${backendPid}，启动前清理`)
      if (process.platform === 'win32') {
        execSync(`taskkill /T /F /PID ${backendPid}`, { stdio: 'ignore' })
      } else {
        process.kill(backendPid, 'SIGKILL')
      }
    }
  } catch {
    // 首次启动或状态文件损坏时忽略。
  }
  try {
    fs.unlinkSync(statePath)
  } catch {
    // 文件不存在或已被占用时不影响启动。
  }
}

function cleanupLegacyOrphanBackendsOnce(): void {
  if (process.platform !== 'win32') return
  const markerPath = path.join(app.getPath('userData'), 'runtime', 'orphan-cleanup-v1')
  if (fs.existsSync(markerPath)) return
  const command = [
    "$items = Get-CimInstance Win32_Process | Where-Object {",
    "($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and",
    "$_.CommandLine -match '[\\\\/]python-backend[\\\\/]main\\.py(?:\\s|$)'",
    "};",
    "foreach ($item in $items) {",
    "$parent = Get-Process -Id $item.ParentProcessId -ErrorAction SilentlyContinue;",
    "if (-not $parent) { Stop-Process -Id $item.ProcessId -Force -ErrorAction SilentlyContinue }",
    "}",
  ].join(' ')
  try {
    execSync(`powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -Command "${command}"`, {
      stdio: 'ignore',
      windowsHide: true,
    })
  } catch (err) {
    appLog('WARN', 'Backend', `旧版孤儿后端扫描失败: ${err}`)
  }
  try {
    fs.mkdirSync(path.dirname(markerPath), { recursive: true })
    fs.writeFileSync(markerPath, new Date().toISOString(), 'utf8')
  } catch {
    // 标记失败只会导致下次重复扫描，不影响后端启动。
  }
}

function writeLog(line: string): void {
  try {
    backendLogStream?.write(line)
    // backend-stdout.log 永不轮转会无限增长（挂机数天可达数百 MB）：
    // 按写入次数节流检查大小并轮转（每次 stat 太频繁，500 次写 ≈ 数百 KB）
    if (++_backendStdoutWriteCount % 500 === 0) {
      _rotateBackendStdoutLog()
    }
  } catch (err) {
    // 使用 console.error 避免递归调用 writeLog
    console.error('[writeLog] 日志写入失败:', err)
  }
}

function consumeBackendOutput(data: Buffer): void {
  const output = data.toString()
  writeLog(output)
  backendOutputBuffer = (backendOutputBuffer + output).slice(-2048)

  const wsUrl = extractBackendWsUrl(backendOutputBuffer)
  if (wsUrl && backendWsUrl !== wsUrl) {
    backendWsUrl = wsUrl
    writeLog(`[backend-url-detected] ${wsUrl}\n`)
    appLog('INFO', 'Backend', `检测到后端 WebSocket URL: ${wsUrl}`)
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('backend-ready', { url: wsUrl })
    }
  }
}

// 检测可用的 Python 解释器，返回命令或可执行文件路径；找不到返回 null
function detectPython(): string | null {
  // 1. 优先使用打包内嵌入式 Python(版本与依赖经过验证,避免系统 Python 缺依赖)
  try {
    const bundled = path.join(process.resourcesPath, 'python', 'python.exe')
    if (fs.existsSync(bundled)) {
      appLog('INFO', 'DetectPython', `使用打包内 Python: ${bundled}`)
      return bundled
    }
  } catch (err) {
    // resourcesPath 在开发模式下可能不可用,忽略
    appLog('WARN', 'DetectPython', `检查打包内 Python 失败: ${err}`)
  }
  // 2. 尝试系统 PATH 中的 python / python3(开发模式或未打包时)
  const candidates = process.platform === 'win32' ? ['python', 'python3'] : ['python3', 'python']
  for (const cmd of candidates) {
    try {
      execSync(`${cmd} --version`, { stdio: 'ignore' })
      return cmd
    } catch (err) {
      // 该命令不可用（可能未安装或 Windows 上指向 Microsoft Store 重定向），继续尝试下一个
      appLog('WARN', 'DetectPython', `${cmd} 不可用: ${err}`)
    }
  }
  // 3. 尝试 WorkBuddy 管理的 Python（~/.workbuddy/binaries/python/versions/）
  try {
    const home = process.env.USERPROFILE || process.env.HOME || ''
    if (home) {
      const wbPythonDir = path.join(home, '.workbuddy', 'binaries', 'python', 'versions')
      if (fs.existsSync(wbPythonDir)) {
        const versions = fs.readdirSync(wbPythonDir).filter(d => /^\d+\.\d+\.\d+$/.test(d)).sort().reverse()
        for (const ver of versions) {
          const p = path.join(wbPythonDir, ver, process.platform === 'win32' ? 'python.exe' : 'python')
          if (fs.existsSync(p)) {
            appLog('INFO', 'DetectPython', `使用 WorkBuddy 管理的 Python: ${p}`)
            return p
          }
        }
      }
    }
  } catch (err) {
    appLog('ERROR', 'DetectPython', `检查 WorkBuddy Python 失败: ${err}`)
  }
  return null
}

// ===== 依赖安装管理 =====

/** 获取 dependency_manager.py 的路径 */
function getDepManagerScriptPath(): string {
  const backendDir = getBackendDir()
  return path.join(backendDir, 'dependency_manager.py')
}

/** 获取 FFmpeg 解压目标目录 */
function getFfmpegBundleDir(): string {
  if (app.isPackaged) {
    const bundled = path.join(process.resourcesPath, 'ffmpeg')
    if (fs.existsSync(path.join(bundled, 'ffmpeg.exe'))) return bundled
  }
  return path.join(app.getPath('userData'), 'runtime', 'ffmpeg')
}

/** 依赖安装目录。必须位于用户数据目录，不能写入受保护的安装目录。 */
function getRuntimePackagesDir(): string {
  // 打包内置的 Python 依赖（Store / 内置依赖版安装包）：直接使用包内目录，
  // 无需复制到 userData，也不做任何联网安装（政策 10.2.5）。
  if (app.isPackaged) {
    const bundled = path.join(process.resourcesPath, 'python-packages')
    if (fs.existsSync(path.join(bundled, 'numpy'))) return bundled
  }
  return path.join(app.getPath('userData'), 'runtime', 'python-packages')
}

/** requirements 文件位置：生产环境来自 extraResources，开发环境来自项目根目录。 */
function getRequirementsDir(): string {
  if (app.isPackaged) return process.resourcesPath
  return path.join(__dirname, '../../..')
}

const DEPENDENCY_MARKER_VERSION = 7
// 启动门禁只看**核心**模块。AI/OCR 组件（PIL / rapidocr / cv2）是可选功能：
// 缺它们时后端必须能以降级模式启动（BUG-01）。旧列表里还有 torch /
// faster_whisper / open_clip，三者运行时零导入，却让首次启动多下载约 1.5 GB。
const REQUIRED_RUNTIME_MODULES = [
  'numpy',
  'websockets',
  'psutil',
]
const OPTIONAL_RUNTIME_MODULES = [
  'PIL',
  'rapidocr_onnxruntime',
  'cv2',
]

function getDependencyMarkerPath(): string {
  return path.join(app.getPath('userData'), 'runtime', 'dependencies-ready.json')
}

function getDependencyFingerprint(): string {
  const hash = createHash('sha256')
  hash.update(`${DEPENDENCY_MARKER_VERSION}:${process.platform}:${process.arch}`)
  for (const fileName of ['requirements.txt', 'requirements-ai.txt']) {
    const filePath = path.join(getRequirementsDir(), fileName)
    hash.update(`:${fileName}:`)
    try {
      hash.update(fs.readFileSync(filePath))
    } catch {
      hash.update('missing')
    }
  }
  return hash.digest('hex')
}

function hasRequiredRuntimeFiles(): boolean {
  const packageDir = getRuntimePackagesDir()
  const modulesReady = REQUIRED_RUNTIME_MODULES.every((moduleName) =>
    fs.existsSync(path.join(packageDir, moduleName)) ||
    fs.existsSync(path.join(packageDir, `${moduleName}.py`))
  )
  let inferenceProviderReady = true
  if (process.platform === 'win32') {
    try {
      const entries = fs.readdirSync(packageDir)
      inferenceProviderReady = entries.some((name) =>
        /^onnxruntime_(directml|gpu)-.+\.dist-info$/i.test(name)
      )
    } catch {
      inferenceProviderReady = false
    }
  }
  // 快速通道的可执行文件名必须按平台判断。旧实现硬编码 ffmpeg.exe，
  // 非 Windows 平台因此**永远走不了快速通道**，每次启动都跑完整检查（BUG-01）。
  const ffmpegName = process.platform === 'win32' ? 'ffmpeg.exe' : 'ffmpeg'
  return modulesReady &&
    inferenceProviderReady &&
    fs.existsSync(path.join(getFfmpegBundleDir(), ffmpegName))
}

/** 可选 AI 组件是否就绪（只用于 UI 提示，不参与启动门禁）。 */
function hasOptionalAiModules(): boolean {
  const packageDir = getRuntimePackagesDir()
  return OPTIONAL_RUNTIME_MODULES.every((moduleName) =>
    fs.existsSync(path.join(packageDir, moduleName)) ||
    fs.existsSync(path.join(packageDir, `${moduleName}.py`))
  )
}

function hasValidDependencyMarker(): boolean {
  try {
    const marker = JSON.parse(fs.readFileSync(getDependencyMarkerPath(), 'utf8')) as {
      version?: number
      fingerprint?: string
    }
    return marker.version === DEPENDENCY_MARKER_VERSION &&
      marker.fingerprint === getDependencyFingerprint() &&
      hasRequiredRuntimeFiles()
  } catch {
    return false
  }
}

function writeDependencyMarker(): void {
  try {
    const markerPath = getDependencyMarkerPath()
    fs.mkdirSync(path.dirname(markerPath), { recursive: true })
    fs.writeFileSync(markerPath, JSON.stringify({
      version: DEPENDENCY_MARKER_VERSION,
      fingerprint: getDependencyFingerprint(),
      verifiedAt: new Date().toISOString(),
    }), 'utf8')
  } catch (err) {
    appLog('WARN', 'Dependencies', `写入依赖就绪标记失败: ${err}`)
  }
}

function getDependencyEnv(): NodeJS.ProcessEnv {
  const packageDir = getRuntimePackagesDir()
  const pythonPath = [packageDir, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter)
  return {
    ...process.env,
    PYTHONUNBUFFERED: '1',
    LSC_RUNTIME_DIR: path.join(app.getPath('userData'), 'runtime'),
    LSC_PYTHON_PACKAGES: packageDir,
    LSC_REQUIREMENTS_DIR: getRequirementsDir(),
    LSC_BUNDLED_FFMPEG_DIR: app.isPackaged ? path.join(process.resourcesPath, 'ffmpeg') : '',
    PYTHONPATH: pythonPath,
  }
}

/**
 * 运行依赖检测，返回结构化结果。
 * 检测失败（脚本不存在或执行出错）时返回 null。
 */
function checkDependencies(): Promise<DepCheckResult | null> {
  return new Promise((resolve) => {
    const pythonExe = detectPython()
    if (!pythonExe) {
      resolve(null)
      return
    }
    const script = getDepManagerScriptPath()
    if (!fs.existsSync(script)) {
      // 脚本不存在（旧版本兼容），跳过检测
      resolve(null)
      return
    }

    const proc = spawn(pythonExe, [script, 'check'], {
      cwd: getBackendDir(),
      env: getDependencyEnv(),
      windowsHide: true,
    })

    let stdout = ''
    let stderr = ''
    if (proc.stdout) proc.stdout.on('data', (d) => { stdout += d.toString() })
    if (proc.stderr) proc.stderr.on('data', (d) => { stderr += d.toString() })

    proc.on('error', () => resolve(null))
    proc.on('exit', (code) => {
      if (code !== 0 && code !== 2) {
        // 0 = all ok, 2 = missing deps, 其他 = 执行出错
        resolve(null)
        return
      }
      // 解析最后一行 JSON 结果
      const lines = stdout.trim().split('\n')
      for (let i = lines.length - 1; i >= 0; i--) {
        try {
          const obj = JSON.parse(lines[i])
          if (obj.event === 'result') {
            resolve(obj as DepCheckResult)
            return
          }
        } catch {
          // 跳过非 JSON 行
        }
      }
      resolve(null)
    })
  })
}

interface DepCheckResult {
  event: 'result'
  python: Record<string, boolean>
  core_ok: boolean
  ai_ok: boolean
  ffmpeg_ok: boolean
  all_ok: boolean
  /** AI 组件是可选功能，不参与启动门禁（BUG-01）。 */
  ai_optional?: boolean
  /** 主进程补充：AI 模块文件是否真的在运行时目录里（供 UI 显示「未安装」）。 */
  ai_installed?: boolean
}

/**
 * 启动依赖安装进程，通过事件向前端报告进度。
 * 返回 Promise，安装完成时 resolve(true)，失败或取消时 resolve(false)。
 */
function installDependencies(includeAi: boolean): Promise<boolean> {
  return new Promise((resolve) => {
    const pythonExe = detectPython()
    if (!pythonExe) {
      resolve(false)
      return
    }
    const script = getDepManagerScriptPath()
    if (!fs.existsSync(script)) {
      resolve(false)
      return
    }

    depInstallCancelled = false
    const args = [script, 'install']
    if (!includeAi) args.push('--no-ai')

    const env = getDependencyEnv()

    depInstallProcess = spawn(pythonExe, args, {
      cwd: getBackendDir(),
      env,
      windowsHide: true,
    })

    if (depInstallProcess.stdout) {
      depInstallProcess.stdout.on('data', (data: Buffer) => {
        const text = data.toString()
        // 每行是一个 JSON 事件
        for (const line of text.split('\n')) {
          const trimmed = line.trim()
          if (!trimmed) continue
          try {
            const evt = JSON.parse(trimmed)
            // 记录失败分类：后端在 error 事件里带 reason，这里留一份给启动流程用。
            if (evt && evt.event === 'error' && typeof evt.reason === 'string' && evt.reason) {
              lastDependencyErrorReason = evt.reason
              appLog('WARN', 'DepInstall', `安装失败分类: ${evt.reason} — ${evt.hint || evt.message || ''}`)
            }
            // 转发到前端
            if (mainWindow && !mainWindow.isDestroyed()) {
              mainWindow.webContents.send('dependency-progress', evt)
            }
          } catch {
            // 非 JSON 行，作为日志输出
            appLog('INFO', 'DepInstall', trimmed)
          }
        }
      })
    }
    if (depInstallProcess.stderr) {
      depInstallProcess.stderr.on('data', (data: Buffer) => {
        const text = data.toString().trim()
        if (text) appLog('WARN', 'DepInstall', text)
      })
    }

    depInstallProcess.on('error', (err) => {
      appLog('ERROR', 'DepInstall', `安装进程启动失败: ${err}`)
      depInstallProcess = null
      resolve(false)
    })

    depInstallProcess.on('exit', (code) => {
      depInstallProcess = null
      if (depInstallCancelled) {
        appLog('INFO', 'DepInstall', '依赖安装已取消')
        resolve(false)
        return
      }
      const success = code === 0
      appLog(
        success ? 'INFO' : 'ERROR',
        'DepInstall',
        `依赖安装${success ? '完成' : '失败'} (exit=${code})`,
      )
      resolve(success)
    })
  })
}

/** 取消正在进行的依赖安装 */
function cancelDependencyInstall(): void {
  if (!depInstallProcess) return
  depInstallCancelled = true
  const pid = depInstallProcess.pid
  if (!pid) {
    depInstallProcess = null
    return
  }
  try {
    if (process.platform === 'win32') {
      execSync(`taskkill /T /F /PID ${pid}`, { stdio: 'ignore' })
    } else {
      process.kill(pid, 'SIGTERM')
    }
  } catch {
    // 忽略终止失败
  }
}

// 获取打包内的 FFmpeg 目录(开发模式下返回 null,由系统 PATH 兜底)
function getBundledFfmpegDir(): string | null {
  try {
    const dir = getFfmpegBundleDir()
    if (fs.existsSync(dir) && fs.existsSync(path.join(dir, 'ffmpeg.exe'))) {
      return dir
    }
  } catch (err) {
    appLog('WARN', 'Backend', `检查打包内 FFmpeg 失败: ${err}`)
  }
  return null
}

function spawnBackend(): void {
  if (backendProcess && backendProcess.exitCode === null && !backendProcess.killed) {
    appLog('INFO', 'Backend', '后端已在运行，跳过重复启动')
    return
  }
  const backendDir = getBackendDir()
  const backendEntry = path.join(backendDir, 'main.py')
  const interpreter = detectPython()
  // 安装目录（尤其是 Program Files）对普通用户只读；后端的配置、房间记录和
  // 缓存必须统一写入 Electron 的 userData 目录。
  const backendDataDir = app.getPath('userData')
  cleanupRecordedOrphanBackend()
  cleanupLegacyOrphanBackendsOnce()
  backendWsUrl = null
  backendOutputBuffer = ''

  appLog('INFO', 'Backend', `正在启动后端: interpreter=${interpreter}, entry=${backendEntry}, exists=${fs.existsSync(backendEntry)}`)

  // 确保日志目录存在
  const logDir = path.join(app.getPath('userData'), 'logs')
  appLog('INFO', 'Backend', `日志目录: ${logDir}`)
  try {
    fs.mkdirSync(logDir, { recursive: true })
    fs.mkdirSync(backendDataDir, { recursive: true })
  } catch (err) {
    appLog('ERROR', 'Backend', `创建后端数据目录失败: ${err}`)
  }

  // 创建日志写入流（必须监听 error 事件，否则异步打开失败会变成 uncaught exception）
  try {
    // 重复创建前关闭旧流，避免流泄漏与并发写同一文件
    if (backendLogStream) {
      try {
        backendLogStream.end()
      } catch (err) {
        appLog('ERROR', 'Backend', `关闭旧日志流失败: ${err}`)
      }
    }
    backendLogStream = fs.createWriteStream(getBackendLogPath(), { flags: 'a' })
    backendLogStream.on('error', () => {
      // 日志写入失败不应影响后端启动
      backendLogStream = null
    })
  } catch (err) {
    appLog('ERROR', 'Backend', `创建日志流失败: ${err}`)
    backendLogStream = null
  }

  // 检测不到 Python 解释器：记录详细日志并缓存错误信息，待窗口加载完成后通知前端
  if (!interpreter) {
    const msg = '未检测到可用的 Python 解释器，请安装 Python 并加入 PATH，或将嵌入式 Python 放入 extraResources/python 目录'
    pythonDetectError = msg
    writeLog(`\n[spawn-failed] ${msg}\n`)
    appLog('ERROR', 'Backend', msg)
    return
  }

  writeLog(`\n[spawn] interpreter=${interpreter} entry=${backendEntry} cwd=${backendDir}\n`)

  // 环境变量白名单透传，避免传递 NODE_ENV/ELECTRON_* 等不必要变量影响子进程
  // 优先把打包内 Python/FFmpeg 目录加入 PATH 头部,使子进程 shutil.which() 能直接定位
  const pathParts: string[] = []
  const bundledFfmpegDir = getBundledFfmpegDir()
  if (bundledFfmpegDir) {
    pathParts.push(bundledFfmpegDir)
    appLog('INFO', 'Backend', `使用打包内 FFmpeg 目录: ${bundledFfmpegDir}`)
  }
  // 打包内 Python 目录也加入 PATH(便于子进程找到 python.exe,以及 PySide6 Qt 插件相对定位)
  const bundledPythonDir = path.dirname(interpreter)
  if (bundledPythonDir && fs.existsSync(bundledPythonDir)) {
    pathParts.push(bundledPythonDir)
  }
  if (process.env.PATH) {
    pathParts.push(process.env.PATH)
  }

  const safeEnv: NodeJS.ProcessEnv = {
    PATH: pathParts.join(path.delimiter),
    USERPROFILE: process.env.USERPROFILE,
    APPDATA: process.env.APPDATA,
    LOCALAPPDATA: process.env.LOCALAPPDATA,
    TEMP: process.env.TEMP,
    TMP: process.env.TMP,
    HOME: process.env.HOME,
    SYSTEMROOT: process.env.SYSTEMROOT,
    PATHEXT: process.env.PATHEXT,
    PYTHONUNBUFFERED: '1',
    // 强制后端 stdout/stderr 以 UTF-8 输出，与 consumeBackendOutput 的 UTF-8 解码一致，
    // 否则 Python 在中文 Windows 上默认 GBK 写控制台导致 backend-stdout.log 中文乱码。
    PYTHONIOENCODING: 'utf-8',
    LSC_LOG_DIR: path.join(backendDataDir, 'logs'),
    // 所有后端可变状态必须保存在用户数据目录，不能写入 Program Files/resources。
    LSC_DATA_DIR: backendDataDir,
    LSC_CONFIG_PATH: process.env.LSC_CONFIG_PATH || path.join(backendDataDir, 'lsc_config.json'),
    LSC_PYTHON_PACKAGES: getRuntimePackagesDir(),
    LSC_PARENT_PID: String(process.pid),
    LSC_WS_TOKEN: backendWsToken,
    LSC_WS_TOKEN_REQUIRED: '1',
    // 后端据此**忽略** LSC_DEV_ALLOW_PRIVATE_URLS 放行开关（打包版一律拒绝
    // 私网/回环地址）。打包后的 Python 后端不是 frozen（内置解释器跑源码），
    // 所以不能靠 sys.frozen 判断，必须由主进程显式注入。
    // 见 lsc/platforms/url_policy.py::dev_private_urls_allowed。
    LSC_PACKAGED: app.isPackaged ? '1' : '0',
    // 仅注入打包 runtime packages 目录；严禁透传父进程 PYTHONPATH
    // （CLAUDE.md §11.2：防止通过环境变量注入恶意 Python 模块路径）
    PYTHONPATH: getRuntimePackagesDir(),
  }
  // 赛事/视觉专项开关白名单：只显式透传与 Valorant 分析相关的开关，其余环境变量
  // 一律不进后端（见上方 PYTHONPATH 注释与 CLAUDE.md §11.2 的环境变量注入防御）。
  for (const key of [
    'LSC_VALORANT_MODEL_DIR',
    'LSC_VALORANT_VISION_SHADOW',
    // broadcast_mode 影子模式（赛事回放保护切换前取数）。缺此项时该开关会被白名单
    // 静默丢弃，导致按文档「开 LSC_VALORANT_BROADCAST_MODE_SHADOW=1 取数」拿到 0 数据。
    // 见 docs/plans/valorant-broadcast-inpoint-workstream-20260910.md §3 第 1 步。
    'LSC_VALORANT_BROADCAST_MODE_SHADOW',
    // 广播档模型目录覆盖（`ValorantFrameClassifier(profile="broadcast")` 读它）。
    // 缺此项时**无法在不改仓库的前提下**把广播档切到候选模型做真实环境验证：
    // 白名单会静默丢弃它，程序照旧加载内置模型，测出来的还是旧模型的结果。
    // 见 docs/reports/valorant-broadcast-marker-roi-branch-20260911.md §7。
    'LSC_VALORANT_BROADCAST_MODEL_DIR',
  ] as const) {
    if (process.env[key]) {
      safeEnv[key] = process.env[key]
    }
  }
  // 显式传递打包内 FFmpeg 目录,供 config.py 优先使用
  if (bundledFfmpegDir) {
    safeEnv.LSC_BUNDLED_FFMPEG_DIR = bundledFfmpegDir
  }
  try {
    backendProcess = spawn(interpreter, [backendEntry], {
      cwd: backendDir,
      env: safeEnv,
      windowsHide: true,
      // 后端必须跟随 Electron 生命周期；可写目录已统一指向 userData，
      // 不再通过 detached 绕过权限，否则 Electron 异常退出会留下孤儿分析进程。
      detached: false,
    })
  } catch (err) {
    writeLog(`[spawn-failed] ${err}\n`)
    return
  }

  const spawnedPid = backendProcess.pid
  if (spawnedPid) {
    try {
      const statePath = getBackendProcessStatePath()
      fs.mkdirSync(path.dirname(statePath), { recursive: true })
      fs.writeFileSync(statePath, JSON.stringify({
        backendPid: spawnedPid,
        parentPid: process.pid,
        startedAt: new Date().toISOString(),
      }), 'utf8')
    } catch (err) {
      appLog('WARN', 'Backend', `写入后端进程状态失败: ${err}`)
    }
  }

  // 子进程意外退出 / spawn 失败时统一清理（幂等，可被 exit 与 error 双调）
  const goneProc = backendProcess
  const handleBackendGone = (label: string) => {
    // 身份守卫：若这期间又 spawn 了新后端（restart-backend 竞态），
    // 旧进程的迟到事件不得把新句柄清掉。
    if (backendProcess !== goneProc) return
    writeLog(`[backend-gone] ${label}\n`)
    try {
      backendLogStream?.end()
    } catch (err) {
      appLog('ERROR', 'Backend', `关闭日志流失败: ${err}`)
    }
    backendLogStream = null
    backendProcess = null
    backendWsUrl = null
    backendOutputBuffer = ''
    try {
      const statePath = getBackendProcessStatePath()
      const state = JSON.parse(fs.readFileSync(statePath, 'utf8')) as { backendPid?: number }
      if (Number(state.backendPid || 0) === Number(spawnedPid || 0)) {
        fs.unlinkSync(statePath)
      }
    } catch {
      // 状态文件可能已由下一实例接管。
    }
  }

  // 捕获 stdout/stderr 写入日志
  if (backendProcess.stdout) {
    backendProcess.stdout.on('data', consumeBackendOutput)
  }
  if (backendProcess.stderr) {
    backendProcess.stderr.on('data', consumeBackendOutput)
  }

  // 子进程意外退出时记录退出码
  backendProcess.on('exit', (code, signal) => {
    writeLog(`[backend-exit] code=${code} signal=${signal}\n`)
    handleBackendGone(`exit code=${code} signal=${signal}`)
  })

  backendProcess.on('error', (err) => {
    writeLog(`[backend-error] ${err}\n`)
    // spawn 失败（解释器缺失/被 AV 拦截）时 Node 不保证再发 exit：句柄不置空
    // 会让 spawnBackend 的存活守卫恒真 ⇒ 后端再也起不来，只能等
    // restart-backend 的 killBackendAndWait(8s) 超时才恢复（2026-09-24 修复）。
    // 清理与 exit 同口径且幂等（双调无害）。
    handleBackendGone(`error ${err}`)
  })
}

function sendBackendKillSignal(proc: ChildProcess): void {
  const pid = proc.pid
  if (!pid) {
    return
  }

  try {
    if (process.platform === 'win32') {
      // Windows：taskkill 强杀整棵树（SIGTERM 在 Windows 不可靠）
      try {
        execSync(`taskkill /T /F /PID ${pid}`, { stdio: 'ignore' })
        appLog('INFO', 'Backend', `成功终止 Windows 后端进程 tree (PID: ${pid})`)
      } catch (err) {
        appLog('ERROR', 'Backend', `taskkill 失败: ${err}`)
      }
    } else {
      try {
        process.kill(pid, 'SIGTERM')
        appLog('INFO', 'Backend', `发送 SIGTERM 至后端进程 (PID: ${pid})`)
      } catch (err) {
        appLog('ERROR', 'Backend', `SIGTERM 失败: ${err}`)
      }
    }
  } catch (err) {
    appLog('ERROR', 'Backend', `终止后端失败: ${err}`)
  }
}

function killBackendAndWait(timeoutMs: number): Promise<void> {
  return new Promise((resolve) => {
    const proc = backendProcess
    if (!proc) {
      resolve()
      return
    }

    const pid = proc.pid
    if (!pid) {
      backendProcess = null
      resolve()
      return
    }

    let settled = false
    const finish = (): void => {
      if (settled) {
        return
      }
      settled = true
      clearTimeout(timer)
      backendProcess = null
      resolve()
    }

    const timer = setTimeout(() => {
      if (!settled && pid && process.platform !== 'win32') {
        try {
          process.kill(pid, 'SIGKILL')
          appLog('WARN', 'Backend', `超时，强杀进程 (PID: ${pid})`)
        } catch (err) {
          appLog('ERROR', 'Backend', `SIGKILL 失败: ${err}`)
        }
      }
      finish()
    }, timeoutMs)

    proc.once('exit', () => {
      appLog('INFO', 'Backend', `后端进程 (PID: ${pid}) 已退出`)
      finish()
    })

    sendBackendKillSignal(proc)
  })
}

function killBackend(): void {
  if (!backendProcess) {
    return
  }
  const proc = backendProcess
  backendProcess = null
  const pid = proc.pid
  if (!pid) {
    return
  }

  sendBackendKillSignal(proc)

  if (process.platform !== 'win32') {
    // POSIX fire-and-forget：异步轮询进程是否存活，超时则 SIGKILL
    const maxAttempts = 30
    let attempts = 0
    const checkAlive = (): void => {
      attempts++
      try {
        process.kill(pid, 0) // 检测进程是否存在
      } catch (err) {
        appLog('INFO', 'Backend', `后端进程 (PID: ${pid}) 已退出`)
        return
      }
      if (attempts >= maxAttempts) {
        try {
          process.kill(pid, 'SIGKILL')
          appLog('WARN', 'Backend', `超时，强杀进程 (PID: ${pid})`)
        } catch (err) {
          appLog('ERROR', 'Backend', `SIGKILL 失败: ${err}`)
        }
        return
      }
      setTimeout(checkAlive, 100)
    }
    setTimeout(checkAlive, 100)
  }
}

// ===== 托盘 =====

function createTray(): void {
  let image = nativeImage.createEmpty()

  // 尝试多个图标路径兜底
  const iconCandidates = [
    path.join(__dirname, '../../assets/icon.ico'),
    path.join(__dirname, '../../build/icon.png'),
    path.join(__dirname, '../../build/icon.ico'),
    path.join(process.resourcesPath, 'icon.png'),
  ]
  for (const p of iconCandidates) {
    try {
      if (fs.existsSync(p)) {
        const img = nativeImage.createFromPath(p)
        if (!img.isEmpty()) {
          image = img
          break
        }
      }
    } catch (err) {
      appLog('ERROR', 'Tray', `加载图标失败: ${p} ${err}`)
    }
  }

  try {
    tray = new Tray(image)
    tray.setToolTip(isEnglishUI() ? 'Live Stream Clipper' : 'LSC 直播切片系统')

    const menu = Menu.buildFromTemplate([
      {
        label: isEnglishUI() ? 'Show' : '显示',
        click: () => {
          if (mainWindow) {
            mainWindow.show()
            mainWindow.focus()
          }
        },
      },
      {
        label: isEnglishUI() ? 'Quit' : '退出',
        click: () => {
          if (tray) {
            tray.destroy()
            tray = null
          }
          app.quit()
        },
      },
    ])
    tray.setContextMenu(menu)

    // 单击托盘图标显示窗口
    tray.on('click', () => {
      if (mainWindow) {
        mainWindow.show()
        mainWindow.focus()
      }
    })
    appLog('INFO', 'Tray', '托盘菜单创建成功')
  } catch (err) {
    appLog('ERROR', 'Tray', `托盘创建失败: ${err}`)
  }
}

// ===== 窗口 =====

function shouldSkipRendererConsole(message: string, level?: number): boolean {
  if (!message) return true
  // 播放器的 INFO 级追踪仍然过滤（量大）；WARN/ERROR 必须放行 ——
  // 现场「预览恢复失败」这类事故只有这条通道能留下证据（debug:false 时 _log 是空操作）。
  if (message.includes('[MsePlayer]')) return (level ?? 0) < 2
  if (message.includes('[Workbench] 直播按钮诊断')) return true
  const noisy = [
    'heartbeat',
    'rooms_updated',
    'room_updated',
    'system_stats',
    'mse_segment',
    'mse_init',
    'preview_phase',
    'continuous_analysis_status',
    'export_progress',
  ]
  if (message.includes('[WebSocket]')) {
    return noisy.some((type) => message.includes(type))
  }
  return false
}

function _readJianyingDraftDirFromSettings(): string | null {
  try {
    const backendDir = getBackendDir()
    const candidates = [
      path.join(process.cwd(), 'settings.json'),
      path.join(app.getPath('userData'), 'settings.json'),
      path.join(backendDir, 'settings.json'),
      path.join(backendDir, '..', 'settings.json'),
    ]
    for (const fp of candidates) {
      if (!fs.existsSync(fp)) continue
      const raw = JSON.parse(fs.readFileSync(fp, 'utf-8'))
      const dir = (raw.jianying_draft_dir || '').trim()
      if (dir) return path.resolve(dir)
    }
    const local = process.env.LOCALAPPDATA
    if (local) {
      const auto = path.join(local, 'JianyingPro', 'User Data', 'Projects', 'com.lveditor.draft')
      if (fs.existsSync(auto)) return path.resolve(auto)
    }
  } catch (e) {
    appLog('WARN', 'SafePath', `read jianying draft dir failed: ${e}`)
  }
  return null
}

// 判断 openPath 目标是否安全：必须在允许目录内且扩展名不在可执行文件黑名单
function _isSafePath(p: string): boolean {
  if (!p || typeof p !== 'string') {
    return false
  }
  const resolved = path.resolve(p)
  // 解析符号链接，防止通过白名单目录内的符号链接绕过路径校验
  let realResolved: string
  try {
    realResolved = fs.realpathSync(resolved)
  } catch {
    realResolved = resolved
  }
  // 允许的目录白名单：userData 目录与用户主目录下的 LSC 文件夹（覆盖默认 output_dir ~/LSC/output 及录制产物路径）
  const allowedRoots = [
    app.getPath('userData'),
    path.join(app.getPath('home'), 'LSC'),
  ]
  const jy = _readJianyingDraftDirFromSettings()
  if (jy) allowedRoots.push(jy)
  const allowedRootsNorm = allowedRoots.map((dir) => path.resolve(dir) + path.sep)
  // Windows 路径大小写不敏感，比较时统一小写；POSIX 保持原样
  const norm = (s: string) => (process.platform === 'win32' ? s.toLowerCase() : s)
  // resolved 与 realResolved 必须都在白名单内（AND 语义）：
  // 旧 OR 实现下，白名单目录内的 junction/symlink 指向外部时会被
  // resolved 命中短路放行，符号链接防护失效
  const insideWhitelist = (target: string) =>
    allowedRootsNorm.some((root) => norm(target + path.sep).startsWith(norm(root)))
  if (!insideWhitelist(resolved) || !insideWhitelist(realResolved)) {
    return false
  }
  // 目录直接放行：`open-path` 也用于「打开输出文件夹」，目录没有扩展名，
  // 走下面的扩展名白名单会被误拒。白名单根目录已在上面校验过。
  try {
    if (fs.statSync(realResolved).isDirectory()) {
      return true
    }
  } catch {
    // 路径不存在：继续走扩展名校验，让上层的 openPath 去报"文件不存在"
  }

  // SEC-05：**扩展名白名单**，取代原来的黑名单。
  //
  // 黑名单的问题：只要出一个没想到的可执行后缀（.jse / .wsf / .cpl / .scf /
  // .url / .settingcontent-ms …）就漏一次，而漏一次的后果是 RCE。白名单反过来
  // —— 没想到的一律不放行。
  //
  // 只列本应用真正会产出的类型：录制/导出视频、缩略图、剪映草稿。
  //
  // Win32 ShellExecute 会剥离文件名尾部的点与空格（"file.mp4.exe." 实际按
  // .exe 执行），所以先剥尾再取扩展名 —— 这条防护保留。
  const strippedName = path.basename(realResolved).replace(/[. ]+$/, '')
  const ext = path.extname(strippedName).toLowerCase()
  const allowedExts = [
    // 视频产物
    '.mp4', '.mov', '.mkv', '.flv', '.ts', '.m4v', '.webm',
    // 缩略图 / 图片
    '.jpg', '.jpeg', '.png', '.webp', '.bmp',
    // 剪映草稿
    '.draft', '.json',
    // 日志与诊断包（设置页「打开日志」）
    '.log', '.zip', '.txt',
  ]
  if (!allowedExts.includes(ext)) {
    return false
  }
  return true
}


// ===== 本地媒体文件读取 IPC（方案 A §3.1：回看直接读本地录制文件，不经后端流）=====

/** 允许渲染进程按字节读取的媒体根目录白名单（模块级，启动时从 settings.json 加载 + allow-root 追加）。 */
const localMediaRoots = new Set<string>()

/** settings.json 的候选位置（与 _readJianyingDraftDirFromSettings 用同一套项目根解析口径）。 */
function getProjectSettingsCandidates(): string[] {
  const backendDir = getBackendDir()
  return [
    path.join(process.cwd(), 'settings.json'),
    path.join(app.getPath('userData'), 'settings.json'),
    path.join(backendDir, 'settings.json'),
    path.join(backendDir, '..', 'settings.json'),
  ]
}

/** 展开 ~ 家目录前缀（settings.json 的 output_dir 允许写 ~/LSC/output）。 */
function expandHomePath(p: string): string {
  const trimmed = p.trim()
  if (!trimmed.startsWith('~')) return trimmed
  try {
    // path.join 会吞掉后续片段的前导分隔符，故 ~/LSC/output 与 ~\LSC\output 都能正确拼接
    return path.join(app.getPath('home'), trimmed.slice(1))
  } catch {
    return trimmed
  }
}

/**
 * 启动时把项目根 settings.json 的 output_dir 加入本地媒体白名单。
 * 找不到 settings.json 或没有 output_dir 一律静默忽略，绝不阻塞启动。
 */
function loadLocalMediaRootsFromSettings(): void {
  let found = false
  try {
    for (const settingsPath of getProjectSettingsCandidates()) {
      if (!fs.existsSync(settingsPath)) continue
      let parsed: any
      try {
        parsed = JSON.parse(fs.readFileSync(settingsPath, 'utf-8'))
      } catch (err) {
        appLog('WARN', 'LocalMedia', 'settings.json 解析失败（已跳过）: ' + settingsPath + ' ' + err)
        continue
      }
      const outputDir = typeof parsed?.output_dir === 'string' ? parsed.output_dir.trim() : ''
      if (!outputDir) continue
      // 相对值按「settings.json 自身所在目录（= 项目根）」解析，绝不依赖进程 cwd
      const root = normalizeRoot(path.resolve(path.dirname(settingsPath), expandHomePath(outputDir)))
      if (!root) continue
      localMediaRoots.add(root)
      found = true
      appLog('INFO', 'LocalMedia', '本地媒体白名单已加入 output_dir: ' + root)
    }
  } catch (err) {
    appLog('WARN', 'LocalMedia', '读取 output_dir 失败（已忽略）: ' + err)
  }
  if (!found) {
    appLog('INFO', 'LocalMedia', '未从 settings.json 解析到 output_dir，本地媒体白名单为空（等待 allow-root 追加）')
  }
}

function localMediaRootsList(): string[] {
  return Array.from(localMediaRoots)
}

/**
 * 受信媒体根：userData、~/LSC、剪映草稿目录、settings.output_dir。
 * allow-root 只允许在这些根之下「确认子目录」，禁止渲染层把任意绝对路径塞进白名单。
 */
function builtInTrustedMediaRoots(): string[] {
  const trusted: string[] = [
    normalizeRoot(app.getPath('userData')) || '',
    normalizeRoot(path.join(app.getPath('home'), 'LSC')) || '',
  ]
  const jy = _readJianyingDraftDirFromSettings()
  if (jy) trusted.push(normalizeRoot(jy) || '')
  for (const settingsPath of getProjectSettingsCandidates()) {
    try {
      if (!fs.existsSync(settingsPath)) continue
      const parsed: any = JSON.parse(fs.readFileSync(settingsPath, 'utf-8'))
      const outputDir = typeof parsed?.output_dir === 'string' ? parsed.output_dir.trim() : ''
      if (!outputDir) continue
      const root = normalizeRoot(path.resolve(path.dirname(settingsPath), expandHomePath(outputDir)))
      if (root) trusted.push(root)
    } catch {
      // 忽略单个损坏的 settings 候选
    }
  }
  return trusted.filter(Boolean)
}

function isUnderAnyRoot(target: string, roots: string[]): boolean {
  const norm = (s: string) => (process.platform === 'win32' ? s.toLowerCase() : s)
  const t = norm(target.endsWith(path.sep) ? target : target + path.sep)
  return roots.some((root) => {
    const r = norm(root.endsWith(path.sep) ? root : root + path.sep)
    return t === r || t.startsWith(r) || norm(root) === norm(target)
  })
}

// 注册本地媒体读取 IPC（只在 whenReady 中调用一次）。四个通道全部返回对象，
// 任何失败都以 { ok: false, error } 收口，绝不向渲染进程抛异常。
function registerLocalMediaIpc(): void {
  ipcMain.handle('local-media:roots', () => {
    return { ok: true, roots: localMediaRootsList() }
  })

  ipcMain.handle('local-media:allow-root', (_event, args: { root?: unknown } | undefined) => {
    try {
      const raw = typeof args?.root === 'string' ? args.root.trim() : ''
      if (!raw || !path.isAbsolute(raw)) {
        return { ok: false, error: 'root 必须是非空绝对路径', roots: localMediaRootsList() }
      }
      const root = normalizeRoot(raw)
      if (!root) {
        return { ok: false, error: 'root 无法规范化', roots: localMediaRootsList() }
      }
      // 安全约束：只允许在受信根（output_dir / ~/LSC / userData / 剪映草稿）之下注册，
      // 禁止渲染层用 allow-root 把任意目录（如整个用户文档）扩进读盘白名单。
      const trusted = builtInTrustedMediaRoots()
      const already = localMediaRootsList()
      if (!isUnderAnyRoot(root, trusted) && !isUnderAnyRoot(root, already)) {
        appLog('WARN', 'LocalMedia', '拒绝非受信根目录: ' + root)
        return { ok: false, error: '不允许将该目录加入本地媒体白名单', roots: localMediaRootsList() }
      }
      localMediaRoots.add(root)
      appLog('INFO', 'LocalMedia', '本地媒体白名单追加根目录: ' + root)
      return { ok: true, roots: localMediaRootsList() }
    } catch (err) {
      appLog('WARN', 'LocalMedia', '追加白名单根失败: ' + err)
      return { ok: false, error: err instanceof Error ? err.message : String(err), roots: localMediaRootsList() }
    }
  })

  ipcMain.handle('local-media:info', (_event, args: { path?: unknown } | undefined) => {
    try {
      const result = resolveAllowedMediaPath(typeof args?.path === 'string' ? args.path : '', localMediaRootsList())
      if (!result.ok) {
        appLog('WARN', 'LocalMedia', 'info 被拒绝: ' + result.error)
        return { ok: false, size: 0, mtimeMs: 0, error: result.error }
      }
      const stat = fs.statSync(result.path)
      return { ok: true, size: stat.size, mtimeMs: stat.mtimeMs }
    } catch (err) {
      appLog('WARN', 'LocalMedia', 'info 失败: ' + err)
      return { ok: false, size: 0, mtimeMs: 0, error: err instanceof Error ? err.message : String(err) }
    }
  })

  ipcMain.handle(
    'local-media:read',
    async (_event, args: { path?: unknown; offset?: unknown; length?: unknown } | undefined) => {
      let handle: Awaited<ReturnType<typeof fs.promises.open>> | null = null
      try {
        const request = parseReadRequest(args, MAX_READ_LENGTH)
        if (!request.ok) {
          return { ok: false, bytesRead: 0, size: 0, eof: true, error: request.error }
        }
        const result = resolveAllowedMediaPath(typeof args?.path === 'string' ? args.path : '', localMediaRootsList())
        if (!result.ok) {
          appLog('WARN', 'LocalMedia', 'read 被拒绝: ' + result.error)
          return { ok: false, bytesRead: 0, size: 0, eof: true, error: result.error }
        }
        handle = await fs.promises.open(result.path, 'r')
        const stat = await handle.stat()
        const size = stat.size
        // 只读「当前已知大小」之内的字节，避免在 EOF 附近为无数据区域分配大缓冲
        const toRead = Math.min(request.length, Math.max(0, size - request.offset))
        const tile = Buffer.allocUnsafe(toRead)
        const { bytesRead } = await handle.read(tile, 0, toRead, request.offset)
        // 拷贝出精确长度的独立 Uint8Array：Buffer 可能来自 node 内存池，
        // 直接外传视图会把底层 ArrayBuffer 的额外字节一并交给渲染进程
        const data = new Uint8Array(bytesRead)
        if (bytesRead > 0) data.set(tile.subarray(0, bytesRead))
        return {
          ok: true,
          bytesRead,
          size,
          eof: request.offset + bytesRead >= size,
          data,
        }
      } catch (err) {
        appLog('WARN', 'LocalMedia', 'read 失败: ' + err)
        return { ok: false, bytesRead: 0, size: 0, eof: true, error: err instanceof Error ? err.message : String(err) }
      } finally {
        if (handle) {
          try {
            await handle.close()
          } catch {
            // 句柄已失效，忽略
          }
        }
      }
    },
  )
}

// 注册窗口相关 IPC（只在 whenReady 中调用一次，避免 macOS activate 二次注册触发
// "Attempted to register a second handler" 错误）
function registerWindowIpc(): void {
  ipcMain.handle('get-app-version', () => {
    appLog('INFO', 'IPC', '获取应用版本')
    return app.getVersion()
  })
  ipcMain.handle('get-backend-ws-url', () => {
    return backendWsUrl
  })
  ipcMain.handle('get-startup-dependency-state', () => startupDependencyState)
  ipcMain.handle('get-backend-ws-token', (event) => {
    // Token 只发给主窗口，避免任意 webContents（弹窗/子页面）拿到本机后端凭证
    if (!mainWindow || mainWindow.isDestroyed() || event.sender !== mainWindow.webContents) {
      appLog('WARN', 'IPC', '拒绝非主窗口获取 backend WS token')
      return null
    }
    return backendWsToken
  })

  ipcMain.handle('minimize-window', () => {
    appLog('INFO', 'IPC', '最小化窗口')
    mainWindow?.minimize()
  })

  ipcMain.handle('maximize-window', () => {
    appLog('INFO', 'IPC', '切换最大化/还原')
    if (mainWindow && mainWindow.isMaximized()) {
      mainWindow.unmaximize()
    } else {
      mainWindow?.maximize()
    }
  })

  ipcMain.handle('close-window', () => {
    appLog('INFO', 'IPC', '关闭窗口')
    mainWindow?.close()
  })

  ipcMain.on('cleanup-all-rooms-complete', (event, result) => {
    if (!mainWindow || mainWindow.isDestroyed() || event.sender !== mainWindow.webContents) {
      appLog('WARN', 'App', '忽略非主窗口发送的退出清理确认')
      return
    }
    if (!shutdownCleanupInProgress) {
      return
    }
    const success = result?.success === true
    const errors = Array.isArray(result?.errors) ? result.errors.length : 0
    appLog(
      success ? 'INFO' : 'WARN',
      'App',
      `收到退出清理确认: success=${success}, errors=${errors}, finalization_state=${result?.finalization_state || 'unknown'}, finalization_job_id=${result?.finalization_job_id || '<none>'}`,
    )
    void finishGracefulAppQuit(success ? 'renderer_ack' : 'renderer_ack_with_errors')
  })

  ipcMain.handle('select-directory', async () => {
    appLog('INFO', 'IPC', '打开选择文件夹对话框')
    if (!mainWindow) return null
    const result = await dialog.showOpenDialog(mainWindow, {
      properties: ['openDirectory']
    })
    appLog('INFO', 'IPC', `文件夹选择结果: ${result.filePaths[0] || '已取消'}`)
    return result.canceled ? null : result.filePaths[0]
  })

  ipcMain.handle('open-path', async (_event, openPathStr) => {
    appLog('INFO', 'IPC', `请求打开路径: ${openPathStr}`);
    // 路径白名单校验，拒绝可执行文件与越界路径
    if (!_isSafePath(openPathStr)) {
      writeLog(`[open-path-rejected] ${openPathStr}\n`);
      appLog('WARN', 'IPC', `打开路径被拒绝 (不安全): ${openPathStr}`);
      return { success: false, error: '不允许打开此类型文件' };
    }
    // shell.openPath 成功返回空字符串，失败返回错误信息
    const errMsg = await shell.openPath(openPathStr);
    if (errMsg) {
      writeLog(`[open-path-failed] ${openPathStr} ${errMsg}\n`);
      appLog('ERROR', 'IPC', `打开路径失败: ${openPathStr} ${errMsg}`);
      return { success: false, error: errMsg };
    }
    appLog('INFO', 'IPC', `成功打开路径: ${openPathStr}`);
    return { success: true };
  })

  // 在资源管理器中高亮定位文件（用于导出产物"打开文件夹"按钮）。
  // 区别于 open-path：openPath 会用默认程序打开 .mp4 文件（启动播放器），
  // showItemInFolder 则在资源管理器中选中并高亮该文件。
  ipcMain.handle('show-item-in-folder', async (_event, filePath) => {
    appLog('INFO', 'IPC', `请求在目录中显示文件: ${filePath}`);
    if (!_isSafePath(filePath)) {
      writeLog(`[show-item-in-folder-rejected] ${filePath}\n`);
      appLog('WARN', 'IPC', `在目录中显示文件被拒绝: ${filePath}`);
      return { success: false, error: '不允许打开此路径' };
    }
    try {
      shell.showItemInFolder(filePath);
      appLog('INFO', 'IPC', `成功在目录中显示文件: ${filePath}`);
      return { success: true };
    } catch (e) {
      writeLog(`[show-item-in-folder-failed] ${filePath} ${e}\n`);
      appLog('ERROR', 'IPC', `在目录中显示文件失败: ${filePath} ${e}`);
      return { success: false, error: String(e) };
    }
  })

  // ===== 版本更新检测 =====
  // 检测仓库：https://github.com/Lawrence7y/LSC
  // API：https://api.github.com/repos/Lawrence7y/LSC/releases/latest

  /**
   * 向 GitHub API 发起 HTTPS GET 请求，返回响应体 JSON。
   * timeout=10s，失败时抛出含中文的错误信息方便前端展示。
   */
  function fetchGitHubLatestRelease(): Promise<{
    tag_name: string
    name: string
    html_url: string
    body: string
    assets: Array<{ name: string; browser_download_url: string; size: number }>
  }> {
    return new Promise((resolve, reject) => {
      const options = {
        hostname: 'api.github.com',
        path: '/repos/Lawrence7y/LSC/releases/latest',
        method: 'GET',
        headers: {
          'User-Agent': `LSC-App/${app.getVersion()}`,
          'Accept': 'application/vnd.github+json',
        },
        timeout: 10000,
      }
      const req = https.request(options, (res) => {
        let body = ''
        res.setEncoding('utf-8')
        res.on('data', (chunk) => { body += chunk })
        res.on('end', () => {
          if (res.statusCode === 200) {
            try {
              resolve(JSON.parse(body))
            } catch (e) {
              reject(new Error('GitHub API 返回数据解析失败'))
            }
          } else if (res.statusCode === 403 || res.statusCode === 429) {
            reject(new Error('GitHub API 请求过于频繁，请稍后重试'))
          } else if (res.statusCode === 404) {
            reject(new Error('未找到发布版本（仓库可能尚未发布 Release）'))
          } else {
            reject(new Error(`GitHub API 返回异常状态码: ${res.statusCode}`))
          }
        })
      })
      req.on('timeout', () => {
        req.destroy()
        reject(new Error('检查更新超时（可能是网络问题或 GitHub 访问受限），请稍后重试'))
      })
      req.on('error', (err) => {
        if ((err as NodeJS.ErrnoException).code === 'ENOTFOUND') {
          reject(new Error('无法连接到 GitHub，请检查网络连接'))
        } else {
          reject(new Error(`网络请求失败: ${err.message}`))
        }
      })
      req.end()
    })
  }

  /**
   * 比较两个 semver 版本字符串（去除开头 v）。
   * 返回 1 = remote > local（有新版本），0 = 相同，-1 = remote < local。
   */
  function compareVersions(local: string, remote: string): number {
    const normalize = (v: string) => v.replace(/^v/, '').split('.').map(Number)
    const [la, lb, lc] = normalize(local)
    const [ra, rb, rc] = normalize(remote)
    if (ra !== la) return ra > la ? 1 : -1
    if (rb !== lb) return rb > lb ? 1 : -1
    if (rc !== lc) return rc > lc ? 1 : -1
    return 0
  }

  // 缓存最近一次检查结果，避免短时间内频繁请求 GitHub API
  let _lastUpdateCheck: { time: number; result: object } | null = null
  const _UPDATE_CACHE_MS = 5 * 60 * 1000  // 5 分钟缓存

  ipcMain.handle('check-for-update', async () => {
    appLog('INFO', 'Update', '用户触发检查更新')

    // Store 版由 Microsoft Store 统一管理更新，不查询 GitHub 安装器。
    if (isStoreBuild()) {
      const statusPayload = { type: 'not-available', version: app.getVersion(), storeManaged: true }
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('update-status', statusPayload)
      }
      return { success: true, storeManaged: true }
    }

    // 通知前端：正在检查
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('update-status', { type: 'checking' })
    }

    // 命中缓存时直接返回
    if (_lastUpdateCheck && Date.now() - _lastUpdateCheck.time < _UPDATE_CACHE_MS) {
      appLog('INFO', 'Update', '使用缓存的更新检查结果')
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('update-status', _lastUpdateCheck.result)
      }
      return { success: true }
    }

    try {
      const release = await fetchGitHubLatestRelease()
      const remoteVersion = release.tag_name.replace(/^v/, '')
      const localVersion = app.getVersion()
      const cmp = compareVersions(localVersion, remoteVersion)

      let statusPayload: object
      if (cmp > 0) {
        // 有新版本
        statusPayload = {
          type: 'available',
          version: remoteVersion,
          releaseUrl: release.html_url,
          releaseNotes: release.body || '',
          assets: release.assets,
        }
        appLog('INFO', 'Update', `发现新版本: v${remoteVersion}（当前 v${localVersion}）`)
      } else {
        // 已是最新
        statusPayload = {
          type: 'not-available',
          version: localVersion,
        }
        appLog('INFO', 'Update', `已是最新版本 v${localVersion}`)
      }

      _lastUpdateCheck = { time: Date.now(), result: statusPayload }
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('update-status', statusPayload)
      }
      return { success: true }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      appLog('ERROR', 'Update', `检查更新失败: ${msg}`)
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('update-status', { type: 'error', message: msg })
      }
      return { success: false, error: msg }
    }
  })

  // 打开 GitHub Release 页面（浏览器下载）
  ipcMain.handle('download-update', async () => {
    if (isStoreBuild()) {
      return { success: false, error: '请通过 Microsoft Store 更新' }
    }
    appLog('INFO', 'Update', '用户点击下载更新，跳转到 GitHub Release 页面')
    // 使用缓存的 releaseUrl，否则直接跳转仓库 releases 页
    const releaseUrl =
      (_lastUpdateCheck?.result as Record<string, string> | undefined)?.releaseUrl ||
      'https://github.com/Lawrence7y/LSC/releases/latest'
    try {
      const parsed = new URL(releaseUrl)
      if (parsed.protocol !== 'https:') {
        appLog('ERROR', 'Update', `Refused non-HTTPS URL: ${releaseUrl}`)
        return { success: false, error: '仅支持 HTTPS 链接' }
      }
      await shell.openExternal(releaseUrl)
      return { success: true }
    } catch (err) {
      appLog('ERROR', 'Update', `打开 Release 页面失败: ${err}`)
      return { success: false, error: String(err) }
    }
  })

  // 安装更新（保留接口兼容性，提示用户手动安装）
  ipcMain.handle('install-update', () => {
    if (isStoreBuild()) {
      appLog('INFO', 'Update', 'Store 版本更新由 Microsoft Store 管理')
      return { success: false, error: '请通过 Microsoft Store 更新' }
    }
    appLog('INFO', 'Update', 'install-update called（手动下载模式，跳转 GitHub）')
    shell.openExternal('https://github.com/Lawrence7y/LSC/releases/latest').catch(() => {})
  })

  // 系统通知
  ipcMain.handle('show-notification', (_event, payload: {
    title: string
    body: string
    silent?: boolean
  }) => {
    if (!Notification.isSupported()) return
    // 窗口聚焦时跳过系统通知（antd message 已处理）
    if (mainWindow?.isFocused()) return
    const notif = new Notification({
      title: payload.title,
      body: payload.body,
      icon: path.join(__dirname, '../../assets/icon.ico'),
      silent: payload.silent ?? false,
    })
    notif.on('click', () => {
      mainWindow?.show()
      mainWindow?.focus()
    })
    notif.show()
    // 任务栏闪烁
    if (mainWindow && !mainWindow.isFocused()) {
      mainWindow.flashFrame(true)
      mainWindow.once('focus', () => mainWindow!.flashFrame(false))
    }
  })

  // 任务栏进度条
  ipcMain.handle('set-progress-bar', (_event, progress: number) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setProgressBar(progress)
    }
  })

  // 托盘动态状态：通过 tooltip 文字区分状态（图标暂不切换，缺少多状态图标资源）
  const _trayTooltips: Record<string, string> = {
    idle: isEnglishUI() ? 'Live Stream Clipper' : 'LSC 直播切片系统',
    recording: isEnglishUI() ? 'Live Stream Clipper — Recording' : 'LSC 直播切片系统 — 录制中',
    error: isEnglishUI() ? 'Live Stream Clipper — Error' : 'LSC 直播切片系统 — 有错误',
  }
  ipcMain.handle('set-tray-state', (_event, state: 'idle' | 'recording' | 'error') => {
    if (!tray) return
    try {
      tray.setToolTip(_trayTooltips[state] || _trayTooltips.idle)
    } catch {
      // ignore
    }
  })

  // 重启 Python 后端：杀旧进程后重新拉起。
  // 前端「重新连接」在 WS 重连耗尽（reconnect_failed，后端进程大概率已死亡）
  // 时调用本接口，使按钮具备真正的后端恢复能力，无需重启整个应用。
  ipcMain.handle('restart-backend', async () => {
    appLog('INFO', 'IPC', '用户触发后端重启')
    try {
      await killBackendAndWait(8000)
    } catch (err) {
      appLog('WARN', 'Backend', `重启前终止后端异常: ${err}`)
    }
    spawnBackend()
    return { success: true }
  })

  // 渲染层上报 UI 语言偏好：持久化并刷新托盘文案
  ipcMain.on('app:set-locale', (_event, locale: string) => {
    if (locale !== 'zh-CN' && locale !== 'en-US') return
    settingsCache.locale = locale
    saveSettings(settingsCache)
    if (tray) {
      try {
        tray.setToolTip(isEnglishUI() ? 'Live Stream Clipper' : 'LSC 直播切片系统')
      } catch {
        // ignore
      }
    }
  })

  // backend-error 前端监听桥接
  ipcMain.handle('get-backend-error', () => {
    return pythonDetectError
  })

  // 读取日志文件内容（尾部 N 行）
  ipcMain.handle('read-log-file', (_event, opts: { file: string; lines?: number }) => {
    const logDir = path.join(app.getPath('userData'), 'logs')
    const allowedFiles = ['debug.log', 'backend.log', 'backend-stdout.log']
    const fileName = opts.file || 'debug.log'
    if (!allowedFiles.includes(fileName)) {
      return { success: false, error: '不支持的日志文件', content: '' }
    }
    const logPath = path.join(logDir, fileName)
    try {
      if (!fs.existsSync(logPath)) {
        return { success: true, content: '(日志文件不存在或为空)', path: logPath, size: 0 }
      }
      const stats = fs.statSync(logPath)
      const content = fs.readFileSync(logPath, 'utf-8')
      const allLines = content.split('\n').filter(Boolean)
      const tailLines = opts.lines && opts.lines > 0 ? allLines.slice(-opts.lines) : allLines.slice(-500)
      return { success: true, content: tailLines.join('\n'), path: logPath, size: stats.size }
    } catch (err) {
      return { success: false, error: String(err), content: '' }
    }
  })

  // 在资源管理器中打开日志目录
  ipcMain.handle('open-log-folder', () => {
    const logDir = path.join(app.getPath('userData'), 'logs')
    try {
      if (!fs.existsSync(logDir)) {
        fs.mkdirSync(logDir, { recursive: true })
      }
      shell.openPath(logDir)
      return { success: true }
    } catch (err) {
      return { success: false, error: String(err) }
    }
  })

  // 导出诊断包：脱敏日志尾部 + 版本/platform/windowsStore + settings 脱敏快照（禁 Cookie/Token）
  ipcMain.handle('export-diagnostic-pack', async () => {
    try {
      const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)
      const saveOpts: Electron.SaveDialogOptions = {
        title: isEnglishUI() ? 'Export diagnostic pack' : '导出诊断包',
        defaultPath: `lsc-diagnostic-${stamp}.zip`,
        filters: [{ name: 'ZIP', extensions: ['zip'] }],
      }
      const saveResult = mainWindow && !mainWindow.isDestroyed()
        ? await dialog.showSaveDialog(mainWindow, saveOpts)
        : await dialog.showSaveDialog(saveOpts)
      if (saveResult.canceled || !saveResult.filePath) {
        return { success: false, canceled: true }
      }

      const logDir = path.join(app.getPath('userData'), 'logs')
      const logFiles = ['debug.log', 'backend.log', 'backend-stdout.log']
      const logs: Array<{ name: string; content: string }> = []
      for (const name of logFiles) {
        const p = path.join(logDir, name)
        try {
          logs.push({
            name,
            content: fs.existsSync(p) ? fs.readFileSync(p, 'utf-8') : '(日志文件不存在)',
          })
        } catch (err) {
          logs.push({ name, content: `(读取失败: ${String(err)})` })
        }
      }

      // settings 脱敏快照：主进程 app-settings + 项目 settings.json 候选
      const settingsSnapshot: Record<string, unknown> = {
        appSettings: sanitizeSettings(settingsCache),
      }
      for (const settingsPath of getProjectSettingsCandidates()) {
        try {
          if (!fs.existsSync(settingsPath)) continue
          const parsed = JSON.parse(fs.readFileSync(settingsPath, 'utf-8'))
          settingsSnapshot[path.basename(path.dirname(settingsPath)) + '/' + path.basename(settingsPath)] =
            sanitizeSettings(parsed)
        } catch {
          // 单个损坏的 settings 候选忽略
        }
      }

      const entries = buildDiagnosticEntries({
        manifest: buildManifest({
          version: app.getVersion(),
          platform: process.platform,
          windowsStore: process.windowsStore === true,
        }),
        settingsSnapshot,
        logs,
        logTailLines: LOG_TAIL_LINES,
      })
      const zip = buildZipStore(entries)
      fs.writeFileSync(saveResult.filePath, zip)
      appLog('INFO', 'IPC', `诊断包已导出: ${saveResult.filePath}`)
      return { success: true, path: saveResult.filePath }
    } catch (err) {
      appLog('ERROR', 'IPC', `导出诊断包失败: ${err}`)
      return { success: false, error: String(err) }
    }
  })
}

function createWindow() {
  const defaultWindowWidth = 1520
  const defaultWindowHeight = 920
  // 保留现有工作台窗口比例。Electron 原生窗口会在拖动任意边缘时
  mainWindow = new BrowserWindow({
    width: defaultWindowWidth,
    height: defaultWindowHeight,
    // UI-16：1360×800 在 1366×768 屏或 150% 缩放的 1080p 笔记本（有效 1280×720）
    // 上放不下 —— 而那正是很多切片作者的主力机。1280×720 是这两类设备的下限。
    minWidth: 1280,
    minHeight: 720,
    icon: path.join(__dirname, '../../assets/icon.ico'),
    webPreferences: {
      preload: path.join(__dirname, '../preload/preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false, // 禁用后台节流，确保预览/录制计时器在窗口非活跃时仍精确运行
    },
    titleBarStyle: process.platform === 'darwin' ? 'hiddenInset' : 'default',
    backgroundColor: '#0f1018',
    show: false,
    autoHideMenuBar: true,
  });

  // UI-16：**不再** setAspectRatio 锁死宽高比。
  // 锁定比例后用户无法把窗口压到 16:10 以外的形状，小屏上等于两侧留大黑边；
  // 多房间网格本来就需要横向空间，锁比例与它的诉求相反。
  // 工作台布局本身是 flex + 自适应网格，不依赖固定比例。

  // S-1: Content-Security-Policy — 限制脚本/样式/连接来源，防止 XSS 加载外部资源
  // 开发模式 Vite 需要 unsafe-inline + unsafe-eval 用于 HMR/React Refresh
  // 生产模式使用严格策略（无 unsafe-eval，script-src 限 self + file:）
  // blob: 必须允许：预览音频对齐用 Blob URL 加载 AudioWorklet（否则 addModule → DOMException，
  // 表现为「音频 Worklet 未加载 / 有效音频不足」）。
  const csp = process.env.VITE_DEV_SERVER_URL
    ? "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; connect-src 'self' ws://localhost:* http://localhost:* ws://127.0.0.1:* http://127.0.0.1:*; img-src 'self' data: blob:; media-src 'self' blob:"
    : "default-src 'self' file:; script-src 'self' file: blob:; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; connect-src 'self' ws://localhost:* http://localhost:* ws://127.0.0.1:* http://127.0.0.1:*; img-src 'self' data: blob:; media-src 'self' blob:"
  session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
    callback({
      responseHeaders: {
        ...details.responseHeaders,
        'Content-Security-Policy': [csp]
      }
    })
  })

  // S-2: 阻止渲染进程导航到非预期 URL（防 XSS 通过 location.href 跳转）
  mainWindow.webContents.on('will-navigate', (event, url) => {
    const devUrl = process.env.VITE_DEV_SERVER_URL
    if (devUrl) {
      try {
        const a = new URL(url)
        const b = new URL(devUrl)
        if (a.origin === b.origin && a.pathname === b.pathname) return
      } catch {}
    }
    event.preventDefault()
    appLog('WARN', 'Security', `Blocked navigation to: ${url}`)
  })

  // S-3: 拦截 window.open()，仅允许在系统浏览器中打开 HTTPS 链接
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://')) {
      shell.openExternal(url)
    }
    appLog('WARN', 'Security', `Blocked window.open to: ${url}`)
    return { action: 'deny' }
  })

  // 始终注册渲染进程日志转发和生命周期日志
  mainWindow.webContents.on('console-message', (_event, level, message) => {
    if (message.includes('Electron Security Warning')) return
    if (shouldSkipRendererConsole(message, level)) return
    const levelMap: Record<number, 'INFO' | 'WARN' | 'ERROR'> = {
      0: 'INFO',
      1: 'INFO',
      2: 'WARN',
      3: 'ERROR',
    }
    const logLevel = levelMap[level] || 'INFO'
    appLog(logLevel, 'renderer', message);
  });

  // 加载失败 / 渲染崩溃的自愈（2026-09-24 修复）：
  // 修前 did-fail-load 的重试被 VITE_DEV_SERVER_URL 门死为 dev-only、
  // render-process-gone 只打日志 ⇒ 生产环境 GPU 崩溃或 dist 资源异常时，
  // 进程+托盘活着但**没有任何窗口**，用户只能任务管理器杀进程。
  let _readyToShowFired = false
  let _loadRetries = 0
  const _MAX_LOAD_RETRIES = 3

  const _loadEntry = (): Promise<void> => {
    const devUrl = process.env.VITE_DEV_SERVER_URL
    if (devUrl) return mainWindow!.loadURL(devUrl)
    const indexPath = path.join(__dirname, '../../dist/index.html')
    return mainWindow!.loadFile(indexPath)
  }

  // 先建后销：销毁旧窗口再创建会有 zero-window 瞬态，可能触发
  // window-all-closed 把整个应用退掉
  const _recreateWindow = () => {
    appLog('WARN', 'createWindow', '重建主窗口（先建后销）')
    const previous = mainWindow
    createWindow()
    if (previous && !previous.isDestroyed()) {
      previous.destroy()
    }
  }

  mainWindow.webContents.on('did-fail-load', (_event, errorCode, errorDescription, validatedURL) => {
    appLog('ERROR', 'createWindow', `LOAD FAILED: code=${errorCode} desc=${errorDescription} url=${validatedURL}`);
    const retriable = [-3, -102, -106, -111] // ERR_NETWORK_CHANGED, CONNECTION_REFUSED, CONNECTION_RESET, CONNECTION_CLOSED
    // 生产同样重试：修前只有 dev 分支会重试，生产的一次性 loadFile 失败后
    // 窗口永远停在 show:false
    if (retriable.includes(errorCode) && _loadRetries < _MAX_LOAD_RETRIES) {
      _loadRetries++
      const delay = Math.pow(2, _loadRetries - 1) * 1000
      appLog('WARN', 'createWindow', `正在重试加载 (${_loadRetries}/${_MAX_LOAD_RETRIES})，${delay}ms 后重试`)
      setTimeout(() => {
        if (!mainWindow || mainWindow.isDestroyed()) return
        _loadEntry().catch(err => {
          appLog('ERROR', 'createWindow', `重试加载失败: ${err.message}`)
        })
      }, delay)
    } else if (!_readyToShowFired && retriable.includes(errorCode)) {
      // 重试耗尽仍未出首帧：重建窗口（旧渲染体可能已损坏，空窗口无意义）
      appLog('ERROR', 'createWindow', '加载重试耗尽且无首帧，重建窗口')
      _recreateWindow()
    }
  })

  mainWindow.webContents.on('render-process-gone' as any, (_event: any, details: any) => {
    const reason = details?.reason || 'unknown'
    const exitCode = details?.exitCode
    appLog('ERROR', 'createWindow', `RENDERER CRASHED reason=${reason} code=${exitCode}`);
    if (!mainWindow || mainWindow.isDestroyed()) {
      _recreateWindow()
      return
    }
    // 未出首帧就崩溃：直接重建比 reload 更干净
    if (!_readyToShowFired) {
      _recreateWindow()
      return
    }
    // 已出首帧：优先 reload 保住窗口（后端仍在跑，重连后会 rooms_loaded 全量同步）
    if (_loadRetries < _MAX_LOAD_RETRIES) {
      _loadRetries++
      const delay = Math.pow(2, _loadRetries - 1) * 1000
      appLog('WARN', 'createWindow', `渲染崩溃，${delay}ms 后重载 (${_loadRetries}/${_MAX_LOAD_RETRIES})`)
      setTimeout(() => {
        if (!mainWindow || mainWindow.isDestroyed()) {
          _recreateWindow()
          return
        }
        mainWindow.webContents.reloadIgnoringCache()
      }, delay)
    } else {
      appLog('ERROR', 'createWindow', '崩溃重载次数耗尽，重建窗口')
      _recreateWindow()
    }
  })

  if (process.env.VITE_DEV_SERVER_URL) {
    appLog('INFO', 'createWindow', `加载开发服务器: ${process.env.VITE_DEV_SERVER_URL}`);
    mainWindow.loadURL(process.env.VITE_DEV_SERVER_URL);
    mainWindow.webContents.openDevTools();
  } else {
    const indexPath = path.join(__dirname, '../../dist/index.html');
    appLog('INFO', 'createWindow', `加载生产网页资源: ${indexPath}`);
    mainWindow.loadFile(indexPath).catch(err => {
      appLog('ERROR', 'createWindow', `加载 index.html 失败: ${err.message}`);
    });
  }

  mainWindow.once('ready-to-show', () => {
    _readyToShowFired = true
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.show();
      appLog('INFO', 'createWindow', '窗口准备就绪并显示');
    }
  });

  // 最小化到托盘
  mainWindow.on('close', (e) => {
    if (!isQuitting && settingsCache.minimizeToTray && tray && mainWindow && !mainWindow.isDestroyed()) {
      e.preventDefault();
      mainWindow.hide();
      appLog('INFO', 'createWindow', '拦截窗口关闭，最小化到系统托盘');
      return
    }
    if (!isQuitting && backendProcess) {
      e.preventDefault()
      appLog('INFO', 'createWindow', '拦截窗口关闭，等待录制封尾与收尾 checkpoint')
      requestGracefulAppQuit('window_close')
      return
    }
    appLog('INFO', 'createWindow', '窗口即将关闭并退出进程');
  });

  mainWindow.webContents.once('did-finish-load', () => {
    appLog('INFO', 'createWindow', '网页加载完成，推送初始设置');
    pushSettingsToRenderer();
    if (pythonDetectError) {
      mainWindow?.webContents.send('backend-error', pythonDetectError);
    }
  });
}

// ===== 应用设置 IPC =====

function registerAppSettingsIpc(): void {
  ipcMain.handle('app:set-auto-launch', (_event, enabled) => {
    appLog('INFO', 'IPC', `设置开机自启: ${enabled}`);
    settingsCache.autoLaunch = !!enabled;
    try {
      app.setLoginItemSettings({ openAtLogin: !!enabled });
    } catch (err) {
      appLog('ERROR', 'IPC', `设置开机启动失败: ${err}`);
    }
    saveSettings(settingsCache);
    pushSettingsToRenderer();
    return settingsCache.autoLaunch;
  });

  ipcMain.handle('app:get-auto-launch', () => {
    return settingsCache.autoLaunch;
  });

  ipcMain.handle('app:set-minimize-to-tray', (_event, enabled) => {
    appLog('INFO', 'IPC', `设置最小化到托盘: ${enabled}`);
    settingsCache.minimizeToTray = !!enabled;
    saveSettings(settingsCache);
    pushSettingsToRenderer();
    return settingsCache.minimizeToTray;
  });

  ipcMain.handle('app:get-minimize-to-tray', () => {
    return settingsCache.minimizeToTray;
  });
}

// ===== 生命周期 =====

let isQuitting = false
let shutdownCleanupInProgress = false
let shutdownCleanupTimer: ReturnType<typeof setTimeout> | null = null
const SHUTDOWN_CLEANUP_TIMEOUT_MS = 45_000

// ===== 单实例锁 =====
// 多开会起多份后端进程：抢同一个 WS 端口（9876 被占则退到 19877…），并各自持有房间
// 账本，可能互相写坏 settings.json / rooms.json（FEATURE-INVENTORY §17 列为 P1 缺口）。
// 第二个实例不初始化任何资源，直接退出并把已有窗口拉到前台。
const hasSingleInstanceLock = app.requestSingleInstanceLock()

app.on('second-instance', () => {
  appLog('INFO', 'App', '检测到第二个实例启动，聚焦已有窗口')
  if (!mainWindow || mainWindow.isDestroyed()) return
  if (mainWindow.isMinimized()) mainWindow.restore()
  mainWindow.show()
  mainWindow.focus()
})

if (!hasSingleInstanceLock) {
  appLog('WARN', 'App', '已有实例在运行，本次启动退出（单实例锁）')
  app.quit()
}

function requestGracefulAppQuit(reason: string): void {
  if (isQuitting || shutdownCleanupInProgress) {
    return
  }
  if (!backendProcess) {
    isQuitting = true
    app.quit()
    return
  }
  shutdownCleanupInProgress = true
  appLog('INFO', 'App', `开始退出清理握手: reason=${reason}`)
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('cleanup-all-rooms')
    appLog('INFO', 'App', '已通知渲染进程持久化收尾任务并封尾录制')
  } else {
    appLog('WARN', 'App', '渲染进程不可用，无法执行退出清理握手')
    void finishGracefulAppQuit('renderer_unavailable')
    return
  }
  shutdownCleanupTimer = setTimeout(() => {
    appLog('WARN', 'App', `退出清理握手超时 (${SHUTDOWN_CLEANUP_TIMEOUT_MS}ms)`)
    void finishGracefulAppQuit('renderer_timeout')
  }, SHUTDOWN_CLEANUP_TIMEOUT_MS)
}

async function finishGracefulAppQuit(reason: string): Promise<void> {
  if (isQuitting) {
    return
  }
  isQuitting = true
  shutdownCleanupInProgress = false
  if (shutdownCleanupTimer) {
    clearTimeout(shutdownCleanupTimer)
    shutdownCleanupTimer = null
  }
  appLog('INFO', 'App', `退出清理握手结束: reason=${reason}`)
  await killBackendAndWait(5000)
  app.quit()
}

  // ===== 依赖安装 IPC =====

  function registerDependencyIpc(): void {
    // 前端查询依赖状态
    ipcMain.handle('check-dependencies', async () => {
      appLog('INFO', 'IPC', '前端查询依赖状态')
      const result = await checkDependencies()
      return { success: true, data: result }
    })

    // Store / 自包含包：禁止运行时安装/下载依赖（政策 10.2.5）。
    // 不再注册 install/cancel 相关 IPC，避免被判定为“其他应用的安装器”。
    if (app.isPackaged && hasBundledRuntime()) {
      return
    }

    // 前端触发依赖安装
    ipcMain.handle('install-dependencies', async (_event, options?: { includeAi?: boolean }) => {
      // Store 版禁止运行时安装/下载依赖（政策 10.2.5）。
      if (isStoreBuild()) {
        return { success: false, error: 'Microsoft Store 版本已内置全部运行组件，无需安装依赖。' }
      }
      const includeAi = options?.includeAi !== false
      appLog('INFO', 'IPC', `前端触发依赖安装 (includeAi=${includeAi})`)
      if (depInstallProcess) {
        return { success: false, error: '依赖正在安装中，请稍候' }
      }
      updateStartupDependencyState({ phase: 'installing', result: startupDependencyState.result })
      const success = await installDependencies(includeAi)
      if (success && includeAi) {
        writeDependencyMarker()
        updateStartupDependencyState({ phase: 'ready' })
        spawnBackend()
      } else if (!success) {
        updateStartupDependencyState({
          phase: 'error',
          result: startupDependencyState.result,
          error: '运行依赖安装失败，请检查网络后重试',
        })
      }
      return { success }
    })

    // 前端取消依赖安装
    ipcMain.handle('cancel-dependencies', () => {
      appLog('INFO', 'IPC', '前端取消依赖安装')
      cancelDependencyInstall()
      return { success: true }
    })

    // 启动页「跳过（部分功能不可用）」：核心就绪时真的把后端拉起来（BUG-01）。
    ipcMain.handle('start-degraded-backend', () => {
      appLog('INFO', 'IPC', '前端请求跳过依赖安装并以降级模式启动')
      return startBackendAfterSkip()
    })
  }

  /**
   * 启动流程：检查依赖 → 安装缺失 → 启动后端。
   * 如果依赖已就绪则直接启动后端。
   */
  async function ensureDependenciesThenStartBackend(): Promise<void> {
    // Microsoft Store / 自包含（MSIX 或内置依赖版）构建：所有运行依赖必须在包内。
    // 这里不调用 checkDependencies / installDependencies，也不会显示
    // “下载依赖”安装界面，完全符合 10.2.5 的要求。
    if (app.isPackaged && hasBundledRuntime()) {
      if (hasValidDependencyMarker() || hasRequiredRuntimeFiles()) {
        appLog('INFO', 'App', '内置依赖已就绪，直接启动后端')
        writeDependencyMarker()
        updateStartupDependencyState({ phase: 'ready' })
        spawnBackend()
      } else {
        const msg = 'This build is missing bundled runtime components. Please reinstall the app from Microsoft Store.'
        pythonDetectError = msg
        appLog('ERROR', 'App', msg)
        updateStartupDependencyState({ phase: 'error', error: msg })
        // 不尝试联网安装，也不启动后端。
      }
      return
    }

    // 开发版和安装版共用同一运行时目录与检测流程。首次发现只有 CPU 版
    // onnxruntime 时会自动迁移到 DirectML；验证完成后仍走毫秒级快速路径。
    if (hasValidDependencyMarker()) {
      appLog('INFO', 'App', '依赖快速校验通过，直接启动后端')
      updateStartupDependencyState({ phase: 'ready' })
      spawnBackend()
      return
    }

    const depResult = await checkDependencies()

    if (!depResult) {
      // 检测失败（脚本不存在或执行出错），尝试直接启动
      appLog('WARN', 'App', '依赖检测失败，尝试直接启动后端')
      updateStartupDependencyState({ phase: 'ready' })
      spawnBackend()
      return
    }

    if (depResult.all_ok) {
      // 核心依赖 + FFmpeg 已就绪：直接启动。AI 组件是否就绪只影响分析功能，
      // 单独记录并在启动后由 UI 以「未安装」呈现（BUG-01）。
      if (!depResult.ai_ok) {
        appLog('INFO', 'App', 'AI 分析组件未安装，以降级模式启动（核心功能不受影响）')
      }
      appLog('INFO', 'App', '所有依赖已就绪，启动后端')
      writeDependencyMarker()
      updateStartupDependencyState({
        phase: 'ready',
        result: { ...depResult, ai_installed: hasOptionalAiModules() },
      })
      spawnBackend()
      return
    }

    // 有缺失依赖，通知前端显示安装界面（仅非 Store 的 NSIS/开发模式）
    appLog('WARN', 'App', `依赖缺失: core=${depResult.core_ok}, ai=${depResult.ai_ok}, ffmpeg=${depResult.ffmpeg_ok}`)
    updateStartupDependencyState({ phase: 'installing', result: depResult })
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('dependencies-missing', depResult)
    }

    // 自动开始安装（前端也可以通过 IPC 控制）
    const success = await installDependencies(true)
    if (success) {
      appLog('INFO', 'App', '依赖安装完成，启动后端')
      writeDependencyMarker()
      updateStartupDependencyState({
        phase: 'ready',
        result: { ...depResult, ai_installed: hasOptionalAiModules() },
      })
      spawnBackend()
    } else {
      appLog('ERROR', 'App', '依赖安装失败，等待用户重试或跳过')
      const reason = lastDependencyErrorReason || 'unknown'
      updateStartupDependencyState({
        phase: 'error',
        result: depResult,
        error: dependencyErrorMessage(reason),
        errorReason: reason,
        // 只有「核心依赖 / FFmpeg」缺失才彻底不可用；AI 组件失败不影响核心。
        canStartDegraded: Boolean(depResult.core_ok && depResult.ffmpeg_ok),
      })
    }
  }

  /**
   * 用户在启动页点「跳过（部分功能不可用）」时调用。
   *
   * BUG-01：旧实现里 `onReady` 只是前端把 overlay 收起来，**后端根本没启动**
   * —— 用户拿到的不是「部分功能不可用」，而是「全部功能不可用」。
   * 现在：只要核心依赖就绪就真的把后端拉起来；核心也不可用时如实报错。
   */
  function startBackendAfterSkip(): { started: boolean; error?: string } {
    if (backendProcess) {
      return { started: true }
    }
    const hasRuntime = hasBundledRuntime()
    const coreReady = (!app.isPackaged || hasRuntime) && (
      hasRequiredRuntimeFiles() || startupDependencyState.result?.core_ok === true
    )
    const ffmpegReady = startupDependencyState.result
      ? startupDependencyState.result.ffmpeg_ok
      : true
    if (!coreReady || !ffmpegReady) {
      const msg = startupDependencyState.result?.ffmpeg_ok === false
        ? '缺少 FFmpeg，无法录制与导出。请重试安装或手动放置 FFmpeg。'
        : '核心运行组件缺失（Python 依赖未安装），无法启动后端。请重试安装。'
      appLog('ERROR', 'App', `跳过依赖安装但核心组件不可用: ${msg}`)
      updateStartupDependencyState({ phase: 'error', error: msg })
      return { started: false, error: msg }
    }
    appLog('WARN', 'App', '用户跳过依赖安装，以降级模式启动后端')
    updateStartupDependencyState({
      phase: 'ready',
      result: startupDependencyState.result
        ? { ...startupDependencyState.result, ai_installed: hasOptionalAiModules() }
        : undefined,
    })
    spawnBackend()
    return { started: true }
  }

  app.whenReady().then(() => {
    // 未取得单实例锁（已有实例在跑）：不初始化窗口/托盘/后端，直接退出。
    // 这里必须守在 ready 回调最前面——否则第二个实例仍会 spawnBackend 抢端口。
    if (!hasSingleInstanceLock) {
      app.quit()
      return
    }

    // 必须在 app.ready 之后才能访问 commandLine
    app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required')

    // 启动时读取 app-settings.json 初始化缓存
    settingsCache = loadSettings()
    // 同步 autoLaunch 状态到系统
    try {
      app.setLoginItemSettings({ openAtLogin: settingsCache.autoLaunch })
    } catch (err) {
      appLog('ERROR', 'App', `同步开机启动设置失败: ${err}`)
    }

    if (process.platform === 'win32') {
      app.setAppUserModelId('com.lsc.app')
    }

    // 切片工作台不需要 Electron 默认 File/Edit/Window 菜单
    Menu.setApplicationMenu(null)

    // 注册应用设置 IPC（只注册一次）
    registerAppSettingsIpc()

    // 注册窗口 IPC（只注册一次）
    registerWindowIpc()

    // 本地媒体读取 IPC + 启动时把 settings.json 的 output_dir 加入白名单（方案 A §3.1）
    registerLocalMediaIpc()
    loadLocalMediaRootsFromSettings()

    // 注册依赖安装相关 IPC
    registerDependencyIpc()

    // 先创建窗口（显示加载界面），再异步检查依赖并启动后端
    createWindow()
    createTray()

    // 异步检查依赖，缺失时安装，完成后启动后端
    ensureDependenciesThenStartBackend()
  })

  app.on('before-quit', (event) => {
    if (isQuitting) {
      return
    }
    if (!backendProcess) {
      isQuitting = true
      return
    }
    event.preventDefault()
    requestGracefulAppQuit('before_quit')
  })

  process.on('exit', () => {
    killBackend()
  })

  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') {
      app.quit()
    }
  })

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow()
    } else if (mainWindow) {
      mainWindow.show()
      mainWindow.focus()
    }
  })
