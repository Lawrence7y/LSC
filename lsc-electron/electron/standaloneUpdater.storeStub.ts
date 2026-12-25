/**
 * Store 构建物理替换版更新器 stub（vite.config.ts 在 LSC_STORE_BUILD=1 时把
 * `./standaloneUpdater` 别名到本文件）。
 *
 * Microsoft Store 政策 10.2.5：商店包内不得包含下载/安装另一份程序的执行代码。
 * 本文件只导出常量与返回 null 的工厂，**严格不包含**任何网络/子进程/文件系统
 * 下载、安装或安装器命令行 / GitHub CDN 域名字符串。
 */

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

/** 与真实实现保持相同的公开方法面，供 supportController 类型对齐。 */
export interface StandaloneUpdaterLike {
  startDownload(target: UpdateDownloadTarget): Promise<UpdateDownloadState>
  cancelDownload(): Promise<void>
  invalidate(): void
  installReady(expectedVersion: string): Promise<void>
  getState(): UpdateDownloadState
}

export const IN_APP_UPDATE_SUPPORTED = false

export function createStandaloneUpdater(_deps?: unknown): StandaloneUpdaterLike | null {
  return null
}
