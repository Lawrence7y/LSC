import { describe, expect, it } from 'vitest'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'

/**
 * 守卫：`window.electronAPI?.xxx()` 这种写法只保护**对象**缺失，
 * 不保护**方法**缺失 —— 对象在但方法不在时，返回 `undefined`，
 * 后面的 `.then()` / 直接调用立刻抛 TypeError。
 *
 * 实测（2026-11-04，Vite dev + 浏览器）：点「设置」直接白屏
 * 「应用遇到问题 — window.electronAPI?.getAppVersion is not a function」，
 * ErrorBoundary 把整个 Setting 页吃掉。同一项目里 `App.tsx` 用的是
 * `?.()`，Settings 漏了 —— 类型系统发现不了（`electronAPI` 声明为可选属性，
 * 每个方法都是必填，编译期看是安全的；只有「运行时的 window 对象不带全部方法」
 * 才会暴露）。
 *
 * 正确写法统一为 `window.electronAPI?.method?.()`。
 */
const SRC = join(process.cwd(), 'src')

function walk(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (/\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name)) out.push(p)
  }
  return out
}

describe('electronAPI 调用必须逐个方法判空', () => {
  it('不存在 electronAPI?.method( 这种只判对象的写法', () => {
    const offenders: string[] = []
    for (const file of walk(SRC)) {
      const text = readFileSync(file, 'utf8')
      text.split('\n').forEach((line, i) => {
        // 跳过注释行（说明文字里会引用旧写法作反例）
        const trimmed = line.trim()
        if (trimmed.startsWith('//') || trimmed.startsWith('*') || trimmed.startsWith('/*')) return
        // 只抓 `electronAPI?.name(` —— `electronAPI?.name?.(` 是正确写法
        const m = line.match(/electronAPI\?\.(\w+)\(/)
        if (m) {
          offenders.push(`${file.replace(SRC, 'src')}:${i + 1}  electronAPI?.${m[1]}(`)
        }
      })
    }
    expect(offenders, `以下调用在方法缺失时会抛 TypeError：\n${offenders.join('\n')}`).toEqual([])
  })

  it('设置页在 electronAPI 缺席时不得崩（结构判据）', () => {
    // getAppVersion 的调用必须带两段可选链，否则 getAppVersion 缺失会在
    // `.then` 上抛错并使整个设置页进 ErrorBoundary
    const settings = readFileSync(join(SRC, 'pages/Settings/index.tsx'), 'utf8')
    expect(settings).toContain('window.electronAPI?.getAppVersion?.()')
    expect(settings).toContain('window.electronAPI?.onUpdateStatus?.(')
    expect(settings).toContain('window.electronAPI?.removeUpdateStatusListeners?.()')
  })

  it('目录选择判据是方法存在，不是对象存在', () => {
    const settings = readFileSync(join(SRC, 'pages/Settings/index.tsx'), 'utf8')
    // 旧写法 `if (window.electronAPI) { ... selectDirectory() }` 会在方法缺失时抛错
    expect(settings).not.toMatch(/if \(window\.electronAPI\) \{\s*\n\s*const dir = await window\.electronAPI\.selectDirectory\(\)/)
    expect(settings).toContain('if (!window.electronAPI?.selectDirectory)')
  })
})
