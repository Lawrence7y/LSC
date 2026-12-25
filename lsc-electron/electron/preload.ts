import { contextBridge, ipcRenderer } from 'electron'

declare const __LSC_STORE_BUILD__: boolean | undefined
const IS_STORE_BUILD = typeof __LSC_STORE_BUILD__ === 'boolean' && __LSC_STORE_BUILD__

// backend-error 改为多注册安全：每次 on 独立 wrapper，返回单条注销函数；
// removeBackendErrorListeners 通过集合全量清除（兼容旧调用方）
const _backendErrorWrappers = new Set<(_event: any, error: any) => void>()
let _appSettingsWrapper: ((_event: any, settings: any) => void) | null = null

export interface SupportFeedbackInput {
  kind: 'bug' | 'suggestion' | 'other'
  category?: string
  description: string
  contact?: string
  logs?: string
  screenshots?: string[]
}

export interface SupportInfo {
  version: string
  channel: 'store' | 'standalone'
  configured: boolean
  inAppUpdateSupported?: boolean
}

export interface SupportUpdate {
  available: boolean
  version?: string
  title?: string
  highlights?: string[]
  priority?: 'normal' | 'recommended' | 'important'
  canInAppUpdate?: boolean
  installerSize?: number
}

export interface UpdateDownloadState {
  phase: 'idle' | 'downloading' | 'verifying' | 'ready' | 'installing' | 'error' | 'cancelled'
  version?: string
  receivedBytes: number
  totalBytes: number | null
  percent: number | null
  bytesPerSecond: number | null
  error?: string
}

export interface SupportFeedbackItem {
  id: string
  kind: 'bug' | 'suggestion' | 'other'
  summary: string
  status: string
  createdAt: string
  reply?: string
  fixedVersion?: string
  updatedAt?: string
}

export interface AppAPI {
  setAutoLaunch(enabled: boolean): Promise<void>
  getAutoLaunch(): Promise<boolean>
  setMinimizeToTray(enabled: boolean): Promise<void>
  getMinimizeToTray(): Promise<boolean>
  /** 主进程持久化的完整应用设置（含 pipIndex 这类只能主进程生效的配置） */
  getAppSettings(): Promise<{
    autoLaunch: boolean
    minimizeToTray: boolean
    locale: string
    pipIndex: '' | 'tsinghua' | 'aliyun' | 'ustc'
  }>
  /** 局部更新（目前只接受 pipIndex） */
  updateAppSettings(patch: { pipIndex?: '' | 'tsinghua' | 'aliyun' | 'ustc' }): Promise<{
    autoLaunch: boolean
    minimizeToTray: boolean
    locale: string
    pipIndex: '' | 'tsinghua' | 'aliyun' | 'ustc'
  }>
  // 设置变化时主进程通知前端（用于启动时从主进程读取持久化值）
  onAppSettingsChange(callback: (settings: { autoLaunch: boolean; minimizeToTray: boolean }) => void): void
}

declare global {
  interface Window {
    app: AppAPI
  }
}

contextBridge.exposeInMainWorld('electronAPI', {
  // 系统相关
  getAppVersion: () => ipcRenderer.invoke('get-app-version'),
  getPlatform: () => process.platform,
  getBackendWsUrl: () => ipcRenderer.invoke('get-backend-ws-url'),
  getBackendWsToken: () => ipcRenderer.invoke('get-backend-ws-token'),
  onBackendReady: (callback: (payload: { url: string }) => void) => {
    const wrapper = (_event: any, payload: { url: string }) => callback(payload)
    ipcRenderer.on('backend-ready', wrapper)
    return () => ipcRenderer.removeListener('backend-ready', wrapper)
  },

  // 窗口控制
  minimizeWindow: () => ipcRenderer.invoke('minimize-window'),
  maximizeWindow: () => ipcRenderer.invoke('maximize-window'),
  closeWindow: () => ipcRenderer.invoke('close-window'),

  // 文件操作
  selectDirectory: () => ipcRenderer.invoke('select-directory'),
  openPath: (path: string) => ipcRenderer.invoke('open-path', path),
  showItemInFolder: (path: string) => ipcRenderer.invoke('show-item-in-folder', path),

  // 本地媒体读取（方案 A §3.1：回看直接按字节读本地录制文件，不经后端流）
  localMedia: {
    info: (payload: { path: string }) =>
      ipcRenderer.invoke('local-media:info', payload) as Promise<{
        ok: boolean
        size: number
        mtimeMs: number
        error?: string
      }>,
    read: (payload: { path: string; offset: number; length: number }) =>
      ipcRenderer.invoke('local-media:read', payload) as Promise<{
        ok: boolean
        bytesRead: number
        size: number
        eof: boolean
        data?: Uint8Array
        error?: string
      }>,
    allowRoot: (payload: { root: string }) =>
      ipcRenderer.invoke('local-media:allow-root', payload) as Promise<{ ok: boolean; roots: string[]; error?: string }>,
    roots: () =>
      ipcRenderer.invoke('local-media:roots') as Promise<{ ok: boolean; roots: string[] }>,
  },

  // 版本信息与反馈（主进程统一网络；凭证只在主进程；旧 GitHub 更新流已移除）
  support: {
    getInfo: () => ipcRenderer.invoke('support:get-info') as Promise<SupportInfo>,
    checkUpdate: () => ipcRenderer.invoke('support:check-update') as Promise<SupportUpdate>,
    openUpdate: () => ipcRenderer.invoke('support:open-update') as Promise<void>,
    previewLogs: () => ipcRenderer.invoke('support:preview-logs') as Promise<string>,
    submitFeedback: (data: SupportFeedbackInput) =>
      ipcRenderer.invoke('support:submit-feedback', data) as Promise<{ id: string }>,
    listFeedback: (refresh: boolean) =>
      ipcRenderer.invoke('support:list-feedback', refresh) as Promise<SupportFeedbackItem[]>,
    // 应用内更新（仅独立安装版；Store 构建期物理裁剪，通道不注册也不暴露）
    ...(IS_STORE_BUILD
      ? {}
      : {
          startUpdateDownload: () =>
            ipcRenderer.invoke('support:start-update-download') as Promise<UpdateDownloadState>,
          cancelUpdateDownload: () =>
            ipcRenderer.invoke('support:cancel-update-download') as Promise<void>,
          installDownloadedUpdate: () =>
            ipcRenderer.invoke('support:install-downloaded-update') as Promise<void>,
          getUpdateDownloadState: () =>
            ipcRenderer.invoke('support:get-update-download-state') as Promise<UpdateDownloadState>,
          onUpdateDownloadProgress: (callback: (state: UpdateDownloadState) => void) => {
            const wrapper = (_event: any, state: UpdateDownloadState) => callback(state)
            ipcRenderer.on('support:update-download-progress', wrapper)
            return () => ipcRenderer.removeListener('support:update-download-progress', wrapper)
          },
        }),
  },

  // 系统通知
  showNotification: (payload: { title: string; body: string; silent?: boolean }) =>
    ipcRenderer.invoke('show-notification', payload),
  setProgressBar: (progress: number) =>
    ipcRenderer.invoke('set-progress-bar', progress),
  setTrayState: (state: 'idle' | 'recording' | 'error') =>
    ipcRenderer.invoke('set-tray-state', state),
  getBackendError: () =>
    ipcRenderer.invoke('get-backend-error'),
  onBackendError: (callback: (error: string) => void) => {
    const wrapper = (_event: any, error: any) => callback(error)
    _backendErrorWrappers.add(wrapper)
    ipcRenderer.on('backend-error', wrapper)
    // 返回单条注销函数：调用方卸载时只注销自己，不误删其他模块的监听
    return () => {
      _backendErrorWrappers.delete(wrapper)
      ipcRenderer.removeListener('backend-error', wrapper)
    }
  },
  removeBackendErrorListeners: () => {
    for (const wrapper of _backendErrorWrappers) {
      ipcRenderer.removeListener('backend-error', wrapper)
    }
    _backendErrorWrappers.clear()
  },
  // 后端进程意外退出（主进程在 handleBackendGone 里立即推送）：
  // 只靠 WS 心跳超时要等约 3.5 分钟，期间 UI 仍显示「已连接」。
  onBackendExited: (callback: (payload: {
    code?: number | null
    signal?: string | null
    error?: string | null
  }) => void) => {
    const wrapper = (_event: any, payload: any) => callback(payload || {})
    ipcRenderer.on('backend-exited', wrapper)
    return () => ipcRenderer.removeListener('backend-exited', wrapper)
  },

  // 日志查看
  readLogFile: (opts: { file: string; lines?: number }) =>
    ipcRenderer.invoke('read-log-file', opts),
  openLogFolder: () =>
    ipcRenderer.invoke('open-log-folder'),

  // 诊断包（脱敏日志尾部 + settings 快照，禁 Cookie/Token）
  exportDiagnosticPack: () =>
    ipcRenderer.invoke('export-diagnostic-pack') as Promise<{
      success: boolean
      path?: string
      error?: string
      canceled?: boolean
    }>,

  // 退出清理：主进程通知渲染进程清理所有房间
  onCleanupAllRooms: (callback: () => void) => {
    const handler = () => callback()
    ipcRenderer.on('cleanup-all-rooms', handler)
    return () => ipcRenderer.removeListener('cleanup-all-rooms', handler)
  },
  notifyCleanupAllRoomsComplete: (result: {
    success: boolean
    finalization_state?: 'idle' | 'checkpoint_saved' | 'finalizing' | 'completed' | 'error'
    finalization_job_id?: string | null
    stopped_recording_room_ids?: string[]
    errors?: string[]
  }) => ipcRenderer.send('cleanup-all-rooms-complete', result),

  // 重启 Python 后端（「重新连接」在后端进程死亡时使用）
  restartBackend: () => ipcRenderer.invoke('restart-backend'),

  // 依赖安装管理
  getStartupDependencyState: () => ipcRenderer.invoke('get-startup-dependency-state'),
  onStartupDependencyState: (callback: (state: any) => void) => {
    const wrapper = (_event: any, state: any) => callback(state)
    ipcRenderer.on('startup-dependency-state', wrapper)
    return () => ipcRenderer.removeListener('startup-dependency-state', wrapper)
  },

  // 语言偏好：渲染层上报给主进程（托盘文案等跟随语言）
  setLocale: (locale: string) => ipcRenderer.send('app:set-locale', locale),
  checkDependencies: () => ipcRenderer.invoke('check-dependencies'),
  installDependencies: (options?: { includeAi?: boolean }) =>
    ipcRenderer.invoke('install-dependencies', options),
  cancelDependencies: () => ipcRenderer.invoke('cancel-dependencies'),
  // BUG-01：用户选「跳过（部分功能不可用）」→ 主进程以降级模式启动后端。
  skipDependencyInstall: () => ipcRenderer.invoke('skip-dependency-install'),
  onDependencyProgress: (callback: (event: any) => void) => {
    const wrapper = (_event: any, evt: any) => callback(evt)
    ipcRenderer.on('dependency-progress', wrapper)
    return () => ipcRenderer.removeListener('dependency-progress', wrapper)
  },
  onDependenciesMissing: (callback: (result: any) => void) => {
    const wrapper = (_event: any, result: any) => callback(result)
    ipcRenderer.on('dependencies-missing', wrapper)
    return () => ipcRenderer.removeListener('dependencies-missing', wrapper)
  },
})

contextBridge.exposeInMainWorld('app', {
  setAutoLaunch: async (enabled: boolean) => {
    await ipcRenderer.invoke('app:set-auto-launch', enabled)
  },
  getAutoLaunch: () => ipcRenderer.invoke('app:get-auto-launch'),
  setMinimizeToTray: async (enabled: boolean) => {
    await ipcRenderer.invoke('app:set-minimize-to-tray', enabled)
  },
  getMinimizeToTray: () => ipcRenderer.invoke('app:get-minimize-to-tray'),
  getAppSettings: () => ipcRenderer.invoke('app:get-settings'),
  updateAppSettings: (patch: { pipIndex?: '' | 'tsinghua' | 'aliyun' | 'ustc' }) =>
    ipcRenderer.invoke('app:update-settings', patch),
  removeAppSettingsChangeListeners: () => {
    if (_appSettingsWrapper) {
      ipcRenderer.removeListener('app:settings-changed', _appSettingsWrapper)
      _appSettingsWrapper = null
    }
  },
  onAppSettingsChange: (callback: (settings: { autoLaunch: boolean; minimizeToTray: boolean }) => void) => {
    if (_appSettingsWrapper) {
      ipcRenderer.removeListener('app:settings-changed', _appSettingsWrapper)
    }
    _appSettingsWrapper = (_event: any, settings: any) => callback(settings)
    ipcRenderer.on('app:settings-changed', _appSettingsWrapper)
  },
})
