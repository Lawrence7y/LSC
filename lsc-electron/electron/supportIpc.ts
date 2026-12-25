/**
 * Electron 主进程 IPC 注册：把支持服务控制器暴露为 renderer 的 electronAPI.support。
 * 只允许主窗口 webContents 调用；不向渲染进程返回任何凭证或服务地址。
 */

import { app, ipcMain, safeStorage, shell, type IpcMainInvokeEvent } from 'electron'
import path from 'path'
import { SupportController } from './supportController'
import type { CredentialCrypto } from './supportCredentials'

export interface RegisterSupportIpcOptions {
  isTrustedSender: (event: IpcMainInvokeEvent) => boolean
  log: (level: 'INFO' | 'WARN' | 'ERROR', message: string) => void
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
  const controller = new SupportController({
    version: app.getVersion(),
    isPackaged: app.isPackaged,
    windowsStore: readWindowsStoreFlag(),
    userDataDir,
    logsDir: path.join(userDataDir, 'logs'),
    platform: process.platform,
    env: process.env,
    openExternal: async (url: string) => {
      await shell.openExternal(url)
    },
    crypto: buildCredentialCrypto(),
    log: options.log,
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
}
