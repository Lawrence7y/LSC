import { describe, expect, it, beforeAll, afterAll } from 'vitest'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import {
  MAX_READ_LENGTH,
  normalizeRoot,
  parseReadRequest,
  resolveAllowedMediaPath,
} from '../../electron/localMedia'

/**
 * `electron/localMedia.ts` 是本地回看（方案 A）的唯一路径闸门：
 * 渲染进程按字节读录制文件，任何一次误放行都等于把整块磁盘暴露给页面。
 *
 * 这里跑的是**真实文件系统**（不是 mock）：白名单判定里同时包含
 * `path.resolve` 结果与 `realpath` 结果、Windows 大小写折叠与分隔符边界匹配，
 * 只 mock 掉 fs 的话这些分支全都不执行，测了等于没测。
 */

let baseDir = ''
let rootDir = ''
let spoofDir = ''

/** 在指定目录下建一个空文件并返回绝对路径 */
function makeFile(dir: string, name: string): string {
  fs.mkdirSync(dir, { recursive: true })
  const full = path.join(dir, name)
  fs.writeFileSync(full, 'x')
  return full
}

beforeAll(() => {
  baseDir = fs.mkdtempSync(path.join(os.tmpdir(), 'lsc-localmedia-'))
  rootDir = path.join(baseDir, 'root')
  // "root" 与 "rootspoof"：纯字符串前缀比较会把后者误判成在白名单内
  spoofDir = path.join(baseDir, 'rootspoof')
  fs.mkdirSync(rootDir, { recursive: true })
  fs.mkdirSync(spoofDir, { recursive: true })
})

afterAll(() => {
  try {
    fs.rmSync(baseDir, { recursive: true, force: true })
  } catch {
    // 测试目录清理失败不影响断言结果
  }
})

describe('normalizeRoot', () => {
  it('去掉尾部分隔符并把相对路径解析成绝对路径', () => {
    expect(normalizeRoot(`${rootDir}${path.sep}`)).toBe(path.resolve(rootDir))
    expect(normalizeRoot('  ')).toBe('')
    // 非字符串输入（IPC 参数可能是任意 JSON）必须收敛成 ''，而不是抛异常
    expect(normalizeRoot(undefined as unknown as string)).toBe('')
  })
})

describe('resolveAllowedMediaPath', () => {
  it('白名单根目录下的普通媒体文件放行', () => {
    const file = makeFile(rootDir, 'clip.mp4')
    const res = resolveAllowedMediaPath(file, [rootDir])
    expect(res.ok).toBe(true)
    if (res.ok) expect(res.path).toBe(path.resolve(file))
  })

  it('扩展名大小写不敏感', () => {
    const file = makeFile(rootDir, 'CLIP.MP4')
    expect(resolveAllowedMediaPath(file, [rootDir]).ok).toBe(true)
  })

  it('拒绝非白名单扩展名（含可执行文件伪装）', () => {
    for (const name of ['clip.exe', 'clip.js', 'clip.draft', 'clip']) {
      const file = makeFile(rootDir, name)
      const res = resolveAllowedMediaPath(file, [rootDir])
      expect(res.ok, `${name} 不应被放行`).toBe(false)
    }
  })

  it('拒绝包含 ".." 的路径（必须在 resolve 之前判定）', () => {
    const file = makeFile(rootDir, 'clip.mp4')
    // 注意：不能用 path.join 拼（它会把 .. 直接折叠掉，测不到真实风险路径）
    const traversal = `${rootDir}${path.sep}..${path.sep}root${path.sep}clip.mp4`
    expect(path.resolve(traversal)).toBe(path.resolve(file))
    const res = resolveAllowedMediaPath(traversal, [rootDir])
    expect(res.ok).toBe(false)
    if (!res.ok) expect(res.error).toContain('..')
  })

  it('拒绝前缀伪装的目录（rootspoof 不在 root 之下）', () => {
    const file = makeFile(spoofDir, 'clip.mp4')
    const res = resolveAllowedMediaPath(file, [rootDir])
    expect(res.ok).toBe(false)
    if (!res.ok) expect(res.error).toContain('根目录')
  })

  it('没有白名单根时一律拒绝', () => {
    const file = makeFile(rootDir, 'clip.mp4')
    const res = resolveAllowedMediaPath(file, [])
    expect(res.ok).toBe(false)
  })

  it('文件不存在 / 目标是目录 / 空路径都拒绝', () => {
    expect(resolveAllowedMediaPath(path.join(rootDir, 'missing.mp4'), [rootDir]).ok).toBe(false)
    const sub = path.join(rootDir, 'afolder.mp4')
    fs.mkdirSync(sub, { recursive: true })
    expect(resolveAllowedMediaPath(sub, [rootDir]).ok).toBe(false)
    expect(resolveAllowedMediaPath('', [rootDir]).ok).toBe(false)
    expect(resolveAllowedMediaPath('   ', [rootDir]).ok).toBe(false)
  })

  it('绝不抛异常：任意垃圾输入都返回 { ok: false }', () => {
    for (const bad of [null, undefined, 42, {}, []] as unknown[]) {
      const res = resolveAllowedMediaPath(bad as string, [rootDir])
      expect(res.ok).toBe(false)
    }
  })
})

describe('parseReadRequest', () => {
  it('缺省 offset=0、length=上限', () => {
    const res = parseReadRequest(undefined)
    expect(res).toEqual({ ok: true, offset: 0, length: MAX_READ_LENGTH })
    expect(parseReadRequest({})).toEqual({ ok: true, offset: 0, length: MAX_READ_LENGTH })
  })

  it('length 超过上限时截断到上限而不是报错', () => {
    const res = parseReadRequest({ offset: 16, length: MAX_READ_LENGTH * 4 })
    expect(res).toEqual({ ok: true, offset: 16, length: MAX_READ_LENGTH })
  })

  it('调用方传入的超大上限同样被硬约束在 MAX_READ_LENGTH 之内', () => {
    // 上限参数只能往小调：传 64 MiB 也必须被夹到 MAX_READ_LENGTH
    const res = parseReadRequest({}, 1024 * 1024 * 64)
    expect(res).toEqual({ ok: true, offset: 0, length: MAX_READ_LENGTH })
  })

  it('非法 offset / length（负数、小数、NaN、字符串）一律拒绝', () => {
    for (const offset of [-1, 1.5, NaN, Infinity, '10' as unknown as number]) {
      expect(parseReadRequest({ offset }).ok, `offset=${String(offset)}`).toBe(false)
    }
    for (const length of [-1, 2.5, NaN, Infinity, '10' as unknown as number]) {
      expect(parseReadRequest({ length }).ok, `length=${String(length)}`).toBe(false)
    }
  })
})
