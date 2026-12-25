import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'
import electron from 'vite-plugin-electron'
import {
  buildSupportMainDefines,
  buildSupportPreloadDefines,
  isStoreBuildEnv,
} from './electron/supportBuildConfig'

export default defineConfig(({ mode }) => {
  const isProd = mode === 'production'
  // 分发者可在构建期设置 LSC_SUPPORT_API_URL / LSC_SUPPORT_DOWNLOAD_HOSTS，
  // 由 Vite define 写入 Electron 主进程产物，终端用户无需配置环境变量。
  // 仅注入公开配置，绝不注入管理密钥或任何凭据；未设置时为空串（沿用禁用行为）。
  const supportMainDefines = buildSupportMainDefines(process.env)
  const isStoreBuild = isStoreBuildEnv(process.env)
  // Store 构建（政策 10.2.5）：把独立版更新器物理替换为无下载/安装执行的 stub。
  const storeUpdaterStub = path.resolve(__dirname, 'electron/standaloneUpdater.storeStub.ts')
  const storeUpdaterAlias = isStoreBuild
    ? [
        { find: /^\.\/standaloneUpdater$/, replacement: storeUpdaterStub },
        {
          find: path.resolve(__dirname, 'electron/standaloneUpdater.ts'),
          replacement: storeUpdaterStub,
        },
      ]
    : undefined
  const electronBuild = {
    sourcemap: !isProd,
    minify: isProd,
    rollupOptions: {
      external: ['electron', 'path', 'fs', 'child_process', 'os', 'crypto', 'stream', 'util', 'url', 'events'],
    },
  }

  return {
    plugins: [
      react(),
      electron([
        {
          entry: 'electron/main.ts',
          onstart: (options) => {
            // ELECTRON_RUN_AS_NODE=1 会导致 Electron 退化为纯 Node.js 进程，
            // 使 require('electron') 返回 npm 包路径而非内置 API。启动前必须清除。
            delete process.env.ELECTRON_RUN_AS_NODE
            options.startup()
          },
          vite: {
            define: supportMainDefines,
            resolve: storeUpdaterAlias ? { alias: storeUpdaterAlias } : undefined,
            build: {
              ...electronBuild,
              outDir: 'dist-electron/main',
            },
          },
        },
        {
          entry: 'electron/preload.ts',
          onstart: (options) => options.reload(),
          vite: {
            define: buildSupportPreloadDefines(process.env),
            build: {
              ...electronBuild,
              outDir: 'dist-electron/preload',
            },
          },
        },
      ]),
    ],
    resolve: {
      alias: {
        '@': path.resolve(__dirname, './src'),
      },
    },
    server: {
      // 使用 5300，避开本机 Windows 排除端口 5192-5291
      host: '127.0.0.1',
      port: 5300,
      strictPort: true,
    },
    build: {
      outDir: 'dist',
      emptyOutDir: true,
    },
  }
})
