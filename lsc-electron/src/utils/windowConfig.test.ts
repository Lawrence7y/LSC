import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

/**
 * UI-16 静态守卫：最小窗口 1280×720，且**不再**锁宽高比。
 *
 * 为什么是静态断言而不是真机截图：
 * 本仓库的 CI 与本次改动环境都没有桌面会话（无 X/Wayland、无 Windows 交互式
 * 会话），`electron` 起不了窗口，`BrowserWindow` 的 minWidth/minHeight 与
 * `setAspectRatio` 的实际表现**无法在本环境观测**。能验证的只有「主进程源码里
 * 传了什么参数」这一层 —— 这恰恰也是回归最容易丢的一层（改窗口参数的人未必
 * 会跑 GUI）。所以这里锁死源码契约，并**明确说明**它是源码级证据，不是视觉证据。
 *
 * 背景（为什么要改）：
 * 旧值是 `minWidth: 1360 / minHeight: 800` 且 `setAspectRatio(1520/920)`。
 * 1366×768 的笔记本屏或 150% 缩放的 Windows 上，锁比例后能拖到的最小外框
 * 反而大于可用工作区：窗口底部（时间线 / 控制栏）被任务栏裁掉，用户够不到。
 */

const MAIN_TS = join(process.cwd(), 'electron', 'main.ts')

function readMainTs(): string {
  return readFileSync(MAIN_TS, 'utf8')
}

/** 取出 `new BrowserWindow({...})` 的字面量实参文本（括号配平，含嵌套对象）。 */
function browserWindowOptionsSource(src: string): string {
  const start = src.indexOf('new BrowserWindow(')
  expect(start, 'electron/main.ts 里找不到 new BrowserWindow(...)').toBeGreaterThanOrEqual(0)
  const open = src.indexOf('{', start)
  expect(open, 'new BrowserWindow( 后没有对象字面量').toBeGreaterThanOrEqual(0)
  let depth = 0
  for (let i = open; i < src.length; i++) {
    const ch = src[i]
    if (ch === '{') depth++
    else if (ch === '}') {
      depth--
      if (depth === 0) return src.slice(open, i + 1)
    }
  }
  throw new Error('new BrowserWindow({...}) 对象字面量没有闭合')
}

/** 去掉行注释与块注释：注释里提到 setAspectRatio 不算「调用」。 */
function stripComments(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
}

describe('UI-16 最小窗口 1280×720', () => {
  it('BrowserWindow 的 minWidth 是 1280、minHeight 是 720', () => {
    const opts = browserWindowOptionsSource(readMainTs())
    expect(opts, 'minWidth 必须显式为 1280').toMatch(/\bminWidth\s*:\s*1280\b/)
    expect(opts, 'minHeight 必须显式为 720').toMatch(/\bminHeight\s*:\s*720\b/)
    // 旧值必须彻底消失，否则「改了注释没改代码」会被漏掉
    expect(opts).not.toMatch(/\bminWidth\s*:\s*1360\b/)
    expect(opts).not.toMatch(/\bminHeight\s*:\s*800\b/)
  })

  it('不再调用 setAspectRatio（锁比例会让 1366×768 / 150% 缩放放不下）', () => {
    const code = stripComments(readMainTs())
    expect(code).not.toMatch(/\bsetAspectRatio\s*\(/)
    // 旧实现为了调 setAspectRatio 还留着这个中间变量，一并清掉避免「幽灵常量」
    expect(code).not.toMatch(/\bwindowAspectRatio\b/)
  })

  it('窗口其它行为没被动过：仍可调整大小、仍保留初始尺寸与最大化/记忆逻辑', () => {
    const opts = browserWindowOptionsSource(readMainTs())
    // 不设 resizable:false —— 取消锁比例不等于禁止缩放
    expect(opts).not.toMatch(/\bresizable\s*:\s*false\b/)
    expect(opts).toMatch(/\bwidth\s*:\s*defaultWindowWidth\b/)
    expect(opts).toMatch(/\bheight\s*:\s*defaultWindowHeight\b/)
    const src = readMainTs()
    expect(src).toMatch(/defaultWindowWidth\s*=\s*1520\b/)
    expect(src).toMatch(/defaultWindowHeight\s*=\s*920\b/)
    // 最大化 / 全屏 / 尺寸记忆的既有入口仍在（本任务不碰它们）
    expect(src).toMatch(/mainWindow\.maximize\(\)|maximize\(\)/)
  })
})
