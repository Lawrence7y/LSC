import { afterEach, describe, expect, it } from 'vitest'
import { applyDocumentLang, getLocale, setLocale } from './core'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

/**
 * UI-15 守卫：`<html lang>` 必须跟随当前界面语言。
 *
 * 背景（这是本轮修掉的真实缺陷，不只是补属性）：
 * `index.html` 静态写死 `lang="en"`；`core.setLocale()` 虽然会改
 * `document.documentElement.lang`，但它写在 `if (locale === currentLocale) return`
 * **之后**。而 `main.tsx` 启动时调的正是 `setLocale(getLocale())` —— 同值、
 * 直接 return ⇒ **lang 永远停在静态的 en**。中文界面被当成英文页面：
 * 屏幕阅读器用英文发音读中文，浏览器还会对中文页弹「是否翻译成英文」。
 *
 * 修法：抽出 `applyDocumentLang()`（无条件写 lang），setLocale 先调它，
 * main.tsx 启动时也显式调一次。本文件把这两条不变式钉住。
 */

const INDEX_HTML = join(process.cwd(), 'index.html')

afterEach(() => {
  setLocale('zh-CN')
})

describe('applyDocumentLang', () => {
  it('中文 → zh-CN', () => {
    applyDocumentLang('zh-CN')
    expect(document.documentElement.lang).toBe('zh-CN')
  })

  it('英文 → en', () => {
    applyDocumentLang('en-US')
    expect(document.documentElement.lang).toBe('en')
  })

  it('不传参时按当前语言', () => {
    setLocale('en-US')
    applyDocumentLang()
    expect(document.documentElement.lang).toBe('en')
  })
})

describe('setLocale 必须无条件同步 lang', () => {
  it('切到英文：lang 变 en', () => {
    setLocale('en-US')
    expect(getLocale()).toBe('en-US')
    expect(document.documentElement.lang).toBe('en')
  })

  it('切回中文：lang 变回 zh-CN', () => {
    setLocale('en-US')
    setLocale('zh-CN')
    expect(document.documentElement.lang).toBe('zh-CN')
  })

  it('「同值调用」也必须纠正 lang —— 这正是旧实现漏掉的路径', () => {
    // 复刻 main.tsx 的启动序列：setLocale(getLocale())
    // 旧实现此时直接 early-return，lang 保持 index.html 里的静态值。
    setLocale('zh-CN')
    document.documentElement.lang = 'en' // 模拟 index.html 静态写死的 en
    setLocale(getLocale()) // 同值
    expect(document.documentElement.lang).toBe('zh-CN')
  })
})

describe('index.html 静态 lang 与中文默认一致', () => {
  it('静态 lang 是 zh-CN（不是写死 en）', () => {
    const html = readFileSync(INDEX_HTML, 'utf8')
    const m = html.match(/<html[^>]*\blang\s*=\s*["']([^"']+)["']/)
    expect(m, 'index.html 缺少 <html lang="...">').toBeTruthy()
    expect(m![1]).toBe('zh-CN')
  })
})

describe('main.tsx 启动时显式应用 lang', () => {
  it('调用了 applyDocumentLang（不能只靠 setLocale 同值 early-return）', () => {
    const src = readFileSync(join(process.cwd(), 'src', 'main.tsx'), 'utf8')
    expect(src).toMatch(/applyDocumentLang\s*\(/)
    // 旧写法 setLocale(getLocale()) 单独存在时不足以纠正 lang
    expect(src).toMatch(/import\s*\{[^}]*applyDocumentLang[^}]*\}\s*from\s*['"]\.\/i18n['"]/)
  })
})
