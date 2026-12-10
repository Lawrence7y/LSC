import path from 'path'
import { describe, expect, it } from 'vitest'

import {
  ALLOWED_OPEN_EXTENSIONS,
  evaluateOpenPath,
  extensionOf,
  isInsideRoot,
} from '../../electron/safePath'

// 用一个「绝对且平台原生」的根，避免依赖宿主盘符写法
const ROOT = path.resolve('lsc-out-test')
const OUTSIDE = path.resolve('lsc-out-test-evil')

function inside(...segments: string[]): string {
  return path.join(ROOT, ...segments)
}

/** 默认按 Windows 语义（大小写不敏感 + 目录允许）构造判定输入。 */
function check(target: string, overrides: Partial<Parameters<typeof evaluateOpenPath>[0]> = {}) {
  return evaluateOpenPath({
    target,
    allowedRoots: [ROOT],
    caseInsensitive: true,
    allowDirectories: true,
    ...overrides,
  })
}

function allowed(target: string, overrides = {}): boolean {
  return check(target, overrides).allowed
}

describe('safePath · SEC-05 白名单', () => {
  it('允许输出目录内的白名单文件（.mp4 / .jpg / .draft）', () => {
    for (const name of ['clip.mp4', '封面.jpg', 'project.draft']) {
      const verdict = check(inside(name))
      expect(verdict.allowed, name).toBe(true)
      if (verdict.allowed) expect(verdict.kind).toBe('file')
    }
    expect(ALLOWED_OPEN_EXTENSIONS).toContain('.mp4')
  })

  it('拒绝输出目录内的可执行/脚本类文件（旧黑名单口径的四条）', () => {
    for (const name of ['evil.bat', 'evil.ps1', 'evil.exe', 'evil.lnk']) {
      const verdict = check(inside(name))
      expect(verdict.allowed, name).toBe(false)
      if (!verdict.allowed) expect(verdict.reason).toContain('不允许打开此类型文件')
    }
  })

  it('拒绝旧黑名单**漏掉**的那些扩展名（这才是黑名单的真实缺陷面）', () => {
    // 旧实现只列了 12 种，其余一律放行；白名单必须 deny by default。
    for (const name of [
      'evil.js',
      'evil.jse',
      'evil.wsf',
      'evil.wsh',
      'evil.psm1',
      'evil.psd1',
      'evil.cpl',
      'evil.msc',
      'evil.jar',
      'evil.py',
      'evil.url',
      'evil.chm',
      'evil.scr',
    ]) {
      expect(allowed(inside(name)), name).toBe(false)
    }
  })

  it('拒绝尾缀伪装：evil.exe. / evil.exe␠（Windows 会忽略尾部的点与空格）', () => {
    expect(allowed(inside('evil.exe.'))).toBe(false)
    expect(allowed(inside('evil.exe '))).toBe(false)
    expect(extensionOf(inside('evil.exe.'))).toBe('.exe')
    expect(extensionOf(inside('evil.exe '))).toBe('.exe')
  })

  it('拒绝输出目录之外的 .mp4', () => {
    const outside = path.join(OUTSIDE, 'x.mp4')
    const verdict = check(outside)
    expect(verdict.allowed).toBe(false)
    if (!verdict.allowed) expect(verdict.reason).toContain('不在允许的输出目录内')
  })

  it('拒绝前缀伪装：<out>-evil/x.mp4（startsWith 实现会误放行）', () => {
    const trap = path.join(OUTSIDE, 'x.mp4')
    expect(trap.startsWith(ROOT)).toBe(true) // 证明这个用例确实踩在 startsWith 的坑上
    expect(allowed(trap)).toBe(false)
  })

  it('拒绝 .. 穿越：<out>/../x.mp4', () => {
    expect(allowed(path.join(ROOT, '..', 'x.mp4'))).toBe(false)
    // 归一化后的写法同样拒绝
    expect(allowed(path.resolve(ROOT, '..', 'x.mp4'))).toBe(false)
  })

  it('允许输出目录本身与子目录（"打开文件夹"不能被误杀）', () => {
    const rootVerdict = check(ROOT, { isDirectory: true })
    expect(rootVerdict.allowed).toBe(true)
    if (rootVerdict.allowed) expect(rootVerdict.kind).toBe('directory')

    const subVerdict = check(inside('room-a'), { isDirectory: true })
    expect(subVerdict.allowed).toBe(true)
  })

  it('allowDirectories=false 时目录被拒（只读通道用得上）', () => {
    const verdict = check(inside('room-a'), { isDirectory: true, allowDirectories: false })
    expect(verdict.allowed).toBe(false)
  })

  it('大小写不敏感：同一目录的不同大小写写法仍然放行', () => {
    const upper = path.join(ROOT.toUpperCase(), 'clip.mp4')
    expect(allowed(upper)).toBe(true)
    expect(isInsideRoot(upper, ROOT, true)).toBe(true)
  })

  it('realpath 复核：符号链接指向目录之外一律拒绝（AND 语义）', () => {
    const link = inside('link.mp4')
    const verdict = check(link, { realPath: path.join(OUTSIDE, 'secret.mp4'), realRoots: [ROOT] })
    expect(verdict.allowed).toBe(false)
    if (!verdict.allowed) expect(verdict.reason).toContain('符号链接')
    // realpath 仍在根内 ⇒ 放行
    expect(allowed(link, { realPath: inside('real.mp4'), realRoots: [ROOT] })).toBe(true)
  })

  it('fail-closed：没有可用允许根时拒绝一切', () => {
    const verdict = check(inside('clip.mp4'), { allowedRoots: [] })
    expect(verdict.allowed).toBe(false)
    if (!verdict.allowed) expect(verdict.reason).toContain('未配置输出目录')
  })

  it('空路径 / 非字符串入参不抛异常', () => {
    expect(check('').allowed).toBe(false)
    expect(check('   ').allowed).toBe(false)
    // @ts-expect-error 故意传错类型，验证不抛异常
    expect(evaluateOpenPath({ target: null, allowedRoots: [ROOT], caseInsensitive: true, allowDirectories: true }).allowed).toBe(false)
  })

  it('跨盘符/跨卷不因 path.relative 的绝对返回值误判（Windows）', () => {
    if (process.platform !== 'win32') return
    expect(isInsideRoot('D:\\other\\x.mp4', ROOT, true)).toBe(false)
  })
})
