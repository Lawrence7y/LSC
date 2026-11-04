import { describe, expect, it } from 'vitest'
import { execSync } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'

import { formatClipDuration, formatTime } from '@/utils/time'

/**
 * 阶段 4 · UI 补充的守卫。
 *
 * 这批改动的共同点：都是"看起来没问题、实际处处掉细节"的那类 ——
 * 时长少显示一秒、失败原因被吞掉、措辞比事实更乐观。单测能锁住的是
 * **判据**，视觉部分仍需人工走查。
 */

const SRC = join(process.cwd(), 'src')
const read = (rel: string) => readFileSync(join(SRC, rel), 'utf8')

describe('UI-06 切片时长精确到 0.01s', () => {
  it('formatClipDuration 保留两位小数', () => {
    expect(formatClipDuration(9.77)).toBe('9.77s')
    expect(formatClipDuration(9.7)).toBe('9.70s')
    expect(formatClipDuration(0)).toBe('0.00s')
  })

  it('formatTime 是时钟格式，不适用于时长（对照）', () => {
    // 9.77s 用时钟格式显示成 00:00:09 —— 截断而非四舍五入，用户看到"少了 0.77 秒"
    expect(formatTime(9.77)).toBe('00:00:09')
    expect(formatClipDuration(9.77)).not.toBe(formatTime(9.77))
  })

  it('非法输入返回占位符而不是 NaN', () => {
    expect(formatClipDuration(null)).toBe('--')
    expect(formatClipDuration(undefined)).toBe('--')
    expect(formatClipDuration(Number.NaN)).toBe('--')
    expect(formatClipDuration(-1)).toBe('0.00s')
  })

  it('切片时长显示点不再用 formatTime', () => {
    const clipList = read('pages/Workbench/components/ClipList.tsx')
    expect(clipList).toContain('formatClipDuration(shownDuration)')
    expect(clipList).not.toMatch(/className="dur">\{formatTime/)

    const workbench = read('pages/Workbench/index.tsx')
    expect(workbench).toContain("formatClipDuration(previewClip.end - previewClip.start)")

    const controlBar = read('pages/Workbench/components/ControlBar.tsx')
    expect(controlBar).toContain('formatClipDuration(room.mark_out - room.mark_in)')
  })
})

describe('UI-03 不得宣称「精确」', () => {
  it('对齐完成文案去掉「精确」', () => {
    const workbench = read('pages/Workbench/index.tsx')
    expect(workbench).not.toContain('已精确对齐')
    expect(workbench).toContain('已对齐 {aligned} 个直播间')
  })

  it('低置信度时给出可操作提示', () => {
    const workbench = read('pages/Workbench/index.tsx')
    expect(workbench).toContain('对齐置信度偏低')
  })

  it('切片成功提示不再标「公共轴精确」', () => {
    const workbench = read('pages/Workbench/index.tsx')
    expect(workbench).not.toContain('公共轴精确')
  })
})

describe('UI-01 预览失败必须留下原因', () => {
  it('RoomCard 在 mse_error 时渲染原因与重试按钮', () => {
    const card = read('pages/Workbench/components/RoomCard.tsx')
    expect(card).toContain('room.mse_error')
    expect(card).toContain('{t(room.mse_error)}')
    // 失败态必须有「重试」，不能只回到「启用预览」占位
    expect(card).toMatch(/room\.mse_error[\s\S]{0,900}t\('重试'\)/)
  })

  it('错误分支必须**优先于** preview_enabled 分支', () => {
    // 浏览器实测发现的缺陷：预览失败时 preview_enabled 仍是 true（后端还没清标记），
    // 若错误分支排在它后面，就会被 VideoPreview 内部的「正在拉流/转码…」加载态盖住 ——
    // 现象是注入了 mse_error 但界面上完全看不见。
    const card = read('pages/Workbench/components/RoomCard.tsx')
    const errIdx = card.indexOf('room.preview_enabled && room.mse_error')
    const okIdx = card.indexOf(') : room.preview_enabled ? (')
    expect(errIdx, '缺少 preview_enabled && mse_error 分支').toBeGreaterThan(-1)
    expect(okIdx).toBeGreaterThan(-1)
    expect(errIdx).toBeLessThan(okIdx)
  })
})

describe('UI-02 导出完成提示可跳转到产物', () => {
  it('clip_completed 的 toast 带 showItemInFolder 动作', () => {
    const hook = read('hooks/useExportProgressListeners.ts')
    expect(hook).toContain('切片导出完成')
    expect(hook).toContain('showItemInFolder')
  })
})

describe('UI-09 多选时快捷键生效', () => {
  it('判据是「有任何选中房间」，不再要求唯一选中', () => {
    // MNT-03：判据抽到 utils/shortcutGuards，**判据不变** ——
    // 仍以"有任何选中"为准（多选时取首个），不要求唯一选中。
    const workbench = read('pages/Workbench/index.tsx')
    expect(workbench).toContain('canRunShortcut(id, selectedRoomIds, selectedRoomId)')
    expect(workbench).toContain('resolveShortcutTargetRoom(selectedRoomIds, selectedRoomId)')

    const guards = read('utils/shortcutGuards.ts')
    expect(guards).toContain('if (selectedRoomIds.size > 0)')
    expect(guards).toContain('return first ?? null')
    // 不需要房间的动作列表必须还在（批量录制/停止、全选、导出）
    for (const action of ['batch:record', 'batch:stop', 'select:all', 'export:clip']) {
      expect(guards).toContain(action)
    }
  })
})

describe('UI-13 画质下拉不截断', () => {
  it('宽度足以显示「高清 720p」', () => {
    const card = read('pages/Workbench/components/RoomCard.tsx')
    const m = card.match(/style=\{\{ width: (\d+), fontSize: 11 \}\}/)
    expect(m, '未找到画质下拉宽度').toBeTruthy()
    expect(Number(m![1])).toBeGreaterThanOrEqual(100)
  })
})

describe('BUG-15 Logo 必须是已入库的资源', () => {
  it('MainLayout 不得引用未入库的 .png 静态路径', () => {
    // 实测：`src="./assets/logo.png"` 让浏览器加载出 naturalWidth 0（破图）——
    // `.gitignore` 的 `*.png` 规则让这个文件从未入库。改用已入库的 SVG 并 import。
    const layout = read('components/Layout/MainLayout.tsx')
    // 只匹配真实属性，不匹配注释里提到的旧写法
    expect(layout).not.toMatch(/src="\.\/assets\/logo\.png"/)
    expect(layout).toMatch(/import logoUrl from '\.\.\/\.\.\/\.\.\/assets\/logo\.svg'/)
    expect(layout).toContain('src={logoUrl}')
  })

  it('被引用的 logo 文件确实存在且已被 git 跟踪', () => {
    const repoRoot = join(process.cwd(), '..')
    expect(existsSync(join(repoRoot, 'lsc-electron/assets/logo.svg'))).toBe(true)
    const tracked = execSync('git ls-files --error-unmatch lsc-electron/assets/logo.svg', {
      cwd: repoRoot,
      encoding: 'utf8',
    })
    expect(tracked.trim()).toBe('lsc-electron/assets/logo.svg')
  })
})

describe('UI-15 可访问性', () => {
  it('静态 lang 默认中文，避免首帧按英文发音', () => {
    const html = readFileSync(join(process.cwd(), 'index.html'), 'utf8')
    expect(html).toContain('<html lang="zh-CN">')
  })

  it('图标按钮补了可访问名称', () => {
    for (const rel of ['pages/Workbench/components/RoomCard.tsx', 'pages/Workbench/components/ControlBar.tsx']) {
      const text = read(rel)
      const labels = (text.match(/aria-label=/g) ?? []).length
      expect(labels, `${rel} 的 aria-label 数量过少`).toBeGreaterThanOrEqual(6)
    }
  })
})
