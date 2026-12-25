/**
 * 构建期注入的主进程常量（由 vite.config.ts 调用）。
 *
 * 仅允许读取公开配置：支持服务地址与可信下载域名；绝不读取/注入任何密钥、令牌或管理凭证。
 * 未设置环境变量时注入空串，运行时按“未配置”禁用相关功能。
 *
 * Store 构建裁剪：LSC_STORE_BUILD=1 时注入 __LSC_STORE_BUILD__=true，并配合 vite.config.ts
 * 把独立版更新器物理替换为无下载/安装执行的 stub（政策 10.2.5）。
 */

export type BuildEnv = Record<string, string | undefined>

/** 是否为 Microsoft Store（AppX）构建：仅接受显式的 "1" 或 "true"（大小写不敏感）。 */
export function isStoreBuildEnv(env: BuildEnv): boolean {
  const raw = env.LSC_STORE_BUILD
  return raw === '1' || (typeof raw === 'string' && raw.toLowerCase() === 'true')
}

export function buildSupportMainDefines(env: BuildEnv): Record<string, string> {
  const apiUrl = typeof env.LSC_SUPPORT_API_URL === 'string' ? env.LSC_SUPPORT_API_URL.trim() : ''
  const downloadHosts =
    typeof env.LSC_SUPPORT_DOWNLOAD_HOSTS === 'string'
      ? env.LSC_SUPPORT_DOWNLOAD_HOSTS.trim()
      : ''
  return {
    __LSC_SUPPORT_API_URL__: JSON.stringify(apiUrl),
    __LSC_SUPPORT_DOWNLOAD_HOSTS__: JSON.stringify(downloadHosts),
    __LSC_STORE_BUILD__: JSON.stringify(isStoreBuildEnv(env)),
  }
}

/** preload 只需要 Store 构建标记，不注入任何服务地址或域名。 */
export function buildSupportPreloadDefines(env: BuildEnv): Record<string, string> {
  return {
    __LSC_STORE_BUILD__: JSON.stringify(isStoreBuildEnv(env)),
  }
}
