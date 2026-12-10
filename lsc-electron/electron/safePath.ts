/**
 * open-path / show-item-in-folder 的目标校验（SEC-05）——纯函数模块。
 *
 * 旧实现（main.ts 的 _isSafePath）是**12 种扩展名黑名单** + 一组宽泛的允许根
 * （userData、~/LSC、剪映草稿目录）：黑名单天然漏，凡是它没列到的扩展名一律放行
 * （.js / .jse / .wsf / .wsh / .psm1 / .psd1 / .cpl / .msc / .jar / .py / .url …），
 * 而 `shell.openPath` 会用**系统默认程序**打开目标 —— 漏一个就是一次执行面。
 * 现在改成**白名单**（deny by default）：只允许「允许根（及其子目录）」之下的
 * 已知媒体/图片/草稿扩展名，以及**目录本身**（"打开文件夹"必须继续可用）。
 *
 * 本模块不依赖 electron 运行时（只用 node 的 path/fs），便于用 vitest 直接真跑。
 * 约定与 electron/localMedia.ts 一致：
 * - 判定失败返回可读原因，绝不抛异常；
 * - Windows 大小写不敏感（由调用方按平台传 caseInsensitive，测试可显式构造两种模式）；
 * - 路径归属用 `path.resolve` + `path.relative`，**不用 startsWith**：
 *   前缀伪装（`<out>-evil/x.mp4`）必须挡住，跨盘符/跨卷也必须挡住；
 * - 字面 resolve 与 realpath **两条路径都要过根校验**（AND 语义，挡 junction/symlink 外逃，
 *   与 localMedia.ts 的口径一致）。
 */
import path from 'path'

import { normalizeRoot } from './localMedia'

/** 允许用系统默认程序/资源管理器打开的文件扩展名（大小写不敏感）。 */
export const ALLOWED_OPEN_EXTENSIONS = [
  '.mp4',
  '.mov',
  '.mkv',
  '.flv',
  '.ts',
  '.jpg',
  '.png',
  '.draft',
] as const

export type OpenPathKind = 'file' | 'directory'

export type OpenPathVerdict =
  | { allowed: true; kind: OpenPathKind; ext: string }
  | { allowed: false; reason: string }

export interface OpenPathCheck {
  /** 待校验的路径（渲染层传入的原样值）。 */
  target: string
  /** 允许根（字面路径，可多个）。空数组 ⇒ 一律拒绝（fail-closed）。 */
  allowedRoots: string[]
  /** 各允许根的 realpath（可缺省；缺省时该根的 realpath 复核退化为字面根）。 */
  realRoots?: string[]
  /** Windows ⇒ true。 */
  caseInsensitive: boolean
  /** true ⇒ 目录本身/子目录都允许（"在资源管理器中显示"语义）；false ⇒ 只允许白名单扩展名的文件。 */
  allowDirectories: boolean
  /** 可选：`fs.realpathSync(path.resolve(target))` 的结果（解析 junction/symlink）。 */
  realPath?: string
  /** 可选：目标是否为目录。 */
  isDirectory?: boolean
}

/** 去掉尾部分隔符，但保留文件系统根（"D:\\" / "/"）本身。 */
function stripTrailingSeparators(p: string): string {
  const fsRoot = path.parse(p).root
  let out = p
  while (out.length > fsRoot.length && (out.endsWith(path.sep) || out.endsWith('/'))) {
    out = out.slice(0, -1)
  }
  return out
}

function fold(p: string, caseInsensitive: boolean): string {
  return caseInsensitive ? p.toLowerCase() : p
}

/**
 * 目标是否位于根之下（含根本身）。
 *
 * **必须用 path.relative，不能用 startsWith**：字符串前缀法会把
 * `<root>-evil/x.mp4` 误判成在 root 之内；path.relative 还会把
 * `..`、跨盘符（Windows 返回绝对路径）这些情况一并暴露出来。
 */
export function isInsideRoot(target: string, root: string, caseInsensitive: boolean): boolean {
  const normalizedRoot = normalizeRoot(root)
  if (!normalizedRoot) return false
  let normalizedTarget: string
  try {
    normalizedTarget = stripTrailingSeparators(path.resolve(target))
  } catch {
    return false
  }
  const t = fold(normalizedTarget, caseInsensitive)
  const r = fold(normalizedRoot, caseInsensitive)
  if (t === r) return true
  const rel = path.relative(r, t)
  if (!rel) return t === r
  // 跨盘符/跨卷时 path.relative 返回绝对路径
  if (path.isAbsolute(rel)) return false
  return rel !== '..' && !rel.startsWith('..' + path.sep)
}

/**
 * 取小写扩展名。
 *
 * 先剥掉文件名尾部的点与空格：Windows ShellExecute 会忽略它们
 * （`evil.exe.` / `evil.exe ` 实际按 .exe 执行），不剥就会既漏判又误判。
 */
export function extensionOf(target: string): string {
  const base = path.basename(target).replace(/[. ]+$/, '')
  return path.extname(base).toLowerCase()
}

/** 允许的打开扩展名（只读副本，方便调用方/测试断言）。 */
export function isAllowedOpenExtension(ext: string): boolean {
  return (ALLOWED_OPEN_EXTENSIONS as readonly string[]).includes(ext)
}

/**
 * 统一的判定入口：`open-path` 与 `show-item-in-folder` 共用。
 *
 * 判定顺序（任一不满足即拒绝，并给出可读原因）：
 * 1. 非空字符串、配置了允许根（否则 fail-closed）；
 * 2. 字面 resolve 结果在某个允许根之下；
 * 3. 提供 realPath 时，realpath 也必须在某个（real）允许根之下；
 * 4. 目录：仅当 allowDirectories 为真（"打开文件夹"）；
 * 5. 文件：扩展名 ∈ ALLOWED_OPEN_EXTENSIONS。
 */
export function evaluateOpenPath(check: OpenPathCheck): OpenPathVerdict {
  const target = typeof check.target === 'string' ? check.target.trim() : ''
  if (!target) {
    return { allowed: false, reason: '路径为空' }
  }
  const roots = (Array.isArray(check.allowedRoots) ? check.allowedRoots : [])
    .map((root) => normalizeRoot(root))
    .filter((root): root is string => Boolean(root))
  if (roots.length === 0) {
    return { allowed: false, reason: '未配置输出目录，拒绝打开任何路径' }
  }

  const caseInsensitive = check.caseInsensitive === true
  const resolved = path.resolve(target)
  if (!roots.some((root) => isInsideRoot(resolved, root, caseInsensitive))) {
    const label = check.isDirectory ? '目录' : '文件'
    return { allowed: false, reason: `${label}不在允许的输出目录内: ${resolved}` }
  }

  if (check.realPath) {
    const realRoots = (check.realRoots && check.realRoots.length > 0 ? check.realRoots : roots)
      .map((root) => normalizeRoot(root))
      .filter((root): root is string => Boolean(root))
    const realInside = realRoots.some((root) =>
      isInsideRoot(check.realPath as string, root, caseInsensitive)
    )
    if (!realInside) {
      return {
        allowed: false,
        reason: `符号链接/junction 指向允许目录之外: ${check.realPath}`,
      }
    }
  }

  if (check.isDirectory) {
    if (!check.allowDirectories) {
      return { allowed: false, reason: '不允许打开目录' }
    }
    return { allowed: true, kind: 'directory', ext: '' }
  }

  const ext = extensionOf(resolved)
  if (!isAllowedOpenExtension(ext)) {
    return { allowed: false, reason: `不允许打开此类型文件: ${ext || '(无扩展名)'}` }
  }
  return { allowed: true, kind: 'file', ext }
}
