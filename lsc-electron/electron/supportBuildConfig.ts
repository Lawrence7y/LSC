/**
 * 构建期注入的主进程常量（由 vite.config.ts 调用）。
 *
 * 仅允许读取公开配置：支持服务地址与可信下载域名；绝不读取/注入任何密钥、令牌或管理凭证。
 * 未设置环境变量时注入空串，运行时按“未配置”禁用相关功能。
 */

export type BuildEnv = Record<string, string | undefined>

export function buildSupportMainDefines(env: BuildEnv): Record<string, string> {
  const apiUrl = typeof env.LSC_SUPPORT_API_URL === 'string' ? env.LSC_SUPPORT_API_URL.trim() : ''
  const downloadHosts =
    typeof env.LSC_SUPPORT_DOWNLOAD_HOSTS === 'string'
      ? env.LSC_SUPPORT_DOWNLOAD_HOSTS.trim()
      : ''
  return {
    __LSC_SUPPORT_API_URL__: JSON.stringify(apiUrl),
    __LSC_SUPPORT_DOWNLOAD_HOSTS__: JSON.stringify(downloadHosts),
  }
}
