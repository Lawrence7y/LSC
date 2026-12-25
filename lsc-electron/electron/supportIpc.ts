/**
 * Electron 主进程 IPC 注册：把支持服务控制器暴露为 renderer 的 electronAPI.support。
 * 只允许主窗口 webContents 调用；不向渲染进程返回任何凭证或服务地址。
 *
 * 独立版额外注册应用内更新 IPC（下载/取消/安装/进度查询）；Store 构建（构建期常量
 * __LSC_STORE_BUILD__=true）或运行时 Windows Store 标志下**不会注册**这四个通道，
 * 且 Store 构建经 Rollup 常量折叠把整块代码物理移除（政策 10.2.5）。
 */

import { app, ipcMain, safeStorage, shell, type IpcMainInvokeEvent } from 'electron'
import path from 'path'
import { SupportController } from './supportController'
import { isBuildTimeStoreBuild } from './supportConfig'
import { IN_APP_UPDATE_SUPPORTED } from './standaloneUpdater'
import type { CredentialCrypto } from './supportCredentials'

declare const __LSC_STORE_BUILD__: boolean | undefined

// 构建期常量：Vite define 在 Store 构建替换为字面量 true，Rollup 据此把下面的
// 应用内更新 IPC 注册整块裁剪（不能在运行时再判断，否则渠道字符串会残留进产物）。
const IS_BUILD_TIME_STORE =
  typeof __LSC_STORE_BUILD__ === 'boolean' ? __LSC_STORE_BUILD__ : isBuildTimeStoreBuild()

export interface RegisterSupportIpcOptions {
  isTrustedSender: (event: IpcMainInvokeEvent) => boolean
  log: (level: 'INFO' | 'WARN' | 'ERROR', message: string) => void
  sendToRenderer?: (channel: string, payload: unknown) => void
  launchInstallerAndQuit?: (installerPath: string, args: string[]) => Promise<void>
}

function readWindowsStoreFlag(): boolean {
  const flag = (process as NodeJS.Process & { windowsStore?: unknown }).windowsStore
  return flag === true
}

function buildCredentialCrypto(): CredentialCrypto | null {
  try {
    if (!safeStorage.isEncryptionAvailable()) return null
    return {
      encrypt: (plain: string) => safeStorage.encryptString(plain).toString('base64'),
      decrypt: (cipher: string) => safeStorage.decryptString(Buffer.from(cipher, 'base64')),
    }
  } catch {
    return null
  }
}

export function registerSupportIpc(options: RegisterSupportIpcOptions): void {
  const userDataDir = app.getPath('userData')
  const windowsStore = readWindowsStoreFlag()
  const controller = new SupportController({
    version: app.getVersion(),
    isPackaged: app.isPackaged,
    windowsStore,
    userDataDir,
    logsDir: path.join(userDataDir, 'logs'),
    platform: process.platform,
    env: process.env,
    openExternal: async (url: string) => {
      await shell.openExternal(url)
    },
    crypto: buildCredentialCrypto(),
    log: options.log,
    isStoreBuild: IS_BUILD_TIME_STORE,
    onUpdateDownloadState: (state) => {
      options.sendToRenderer?.('support:update-download-progress', state)
    },
    launchInstallerAndQuit: options.launchInstallerAndQuit,
  })

  const guard = (event: IpcMainInvokeEvent): void => {
    if (!options.isTrustedSender(event)) {
      throw new Error('不允许的调用来源')
    }
  }

  ipcMain.handle('support:get-info', (event) => {
    guard(event)
    return controller.getInfo()
  })

  ipcMain.handle('support:check-update', async (event) => {
    guard(event)
    return controller.checkUpdate()
  })

  ipcMain.handle('support:open-update', async (event) => {
    guard(event)
    return controller.openUpdate()
  })

  ipcMain.handle('support:preview-logs', (event) => {
    guard(event)
    return controller.previewLogs()
  })

  ipcMain.handle('support:submit-feedback', async (event, data: unknown) => {
    guard(event)
    return controller.submitFeedback(data)
  })

  ipcMain.handle('support:list-feedback', async (event, refresh: unknown) => {
    guard(event)
    return controller.listFeedback(refresh === true)
  })

  // 仅独立安装版（非 Store 构建且非运行时商店渠道）注册应用内更新通道
  if (!IS_BUILD_TIME_STORE && !windowsStore && IN_APP_UPDATE_SUPPORTED) {
    ipcMain.handle('support:start-update-download', async (event) => {
      guard(event)
      return controller.startUpdateDownload()
    })

    ipcMain.handle('support:cancel-update-download', async (event) => {
      guard(event)
      return controller.cancelUpdateDownload()
    })

    ipcMain.handle('support:install-downloaded-update', async (event) => {
      guard(event)
      return controller.installDownloadedUpdate()
    })

    ipcMain.handle('support:get-update-download-state', (event) => {
      guard(event)
      return controller.getUpdateDownloadState()
    })
  }
}
