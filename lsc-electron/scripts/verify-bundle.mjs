#!/usr/bin/env node
/**
 * 打包前预检：确认 lsc-electron/.bundle 足以产出一个「装完即用」的安装包。
 *
 * 为什么需要它（2026-12-10）：
 *   electron-builder 对 extraResources 里**不存在的 from 目录**只打一条
 *   `file source doesn't exist` 警告就继续（app-builder-lib/out/fileMatcher.js
 *   的 copyFiles），于是「忘了跑 prep-bundle」会静默产出一个**不含嵌入式 Python /
 *   uv / FFmpeg / 依赖包**的安装包。这种包在用户机器上要么在安装阶段联网拉依赖
 *   失败、要么装完起不来 —— 典型的「依赖本机环境」事故。
 *
 * 用法：
 *   node scripts/verify-bundle.mjs            # 自包含构建（默认，要求依赖包齐全）
 *   node scripts/verify-bundle.mjs --thin     # 运行时下载版构建（只校验解释器/uv/ffmpeg）
 *
 * 退出码：0 = 可打包；1 = 缺件（列出缺什么、该跑哪条命令）。
 */
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const appDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const bundleDir = path.join(appDir, '.bundle')
const isThin = process.argv.includes('--thin')

/** 自包含构建必须内置的运行时模块（与 main.ts 的 REQUIRED_RUNTIME_MODULES 同源）。 */
const REQUIRED_MODULES = ['numpy', 'websockets', 'psutil']
/**
 * 自包含构建还必须**能 import** 的可选依赖（OCR / AI / 草稿）。
 *
 * 这些不在启动门禁里（缺失时后端降级启动），但自包含包承诺「装完即用」：
 * 它们进不了包就是用户侧「功能显示未安装」。旧版预检只看目录存在 + 前面三个
 * 模块，于是 cv2 被 opencv-python/headless 双发行版覆盖成 165MB 混合体、
 * onnxruntime 只有 CPU 发行版这些事故全都拦不住。
 */
const BUNDLED_OPTIONAL_MODULES = [
  'PIL',
  'cv2',
  'rapidocr_onnxruntime',
  'onnxruntime',
  'pyJianYingDraft',
]
/** Windows 推理加速发行版：缺它 main.ts 的 hasRequiredRuntimeFiles() 会硬失败。 */
const INFERENCE_PROVIDER_RE = /^onnxruntime_(directml|gpu)-.+\.dist-info$/i
/**
 * opencv 的两个发行版写的是**同一个** cv2/ 目录：opencv-python(5.x，由
 * rapidocr-onnxruntime 拉进来) 与 opencv-python-headless(<5)。同时存在就可以
 * 断定 cv2/ 是混合体，import 随机崩。
 */
const OPENCV_DIST_INFO_RE = /^opencv[_-]python.*\.dist-info$/i
const NVIDIA_DIRTY_RE = /^nvidia corporation$/i
const DEPS_FINGERPRINT_FILE = '.deps-fingerprint'
const FIX_HINT = 'npm run prep-bundle   # 或 .\\scripts\\prep-bundle.ps1'

const failures = []
const warnings = []

function fail(message, hint) {
  failures.push(hint ? `${message}\n      → ${hint}` : message)
}

function warn(message) {
  warnings.push(message)
}

function mustExist(relPath, what) {
  const full = path.join(bundleDir, relPath)
  if (!fs.existsSync(full)) {
    fail(`缺少${what}：${path.relative(appDir, full)}`, FIX_HINT)
    return null
  }
  return full
}

function run(cmd, args, options = {}) {
  const result = spawnSync(cmd, args, {
    cwd: options.cwd,
    encoding: 'utf8',
    timeout: options.timeout ?? 60_000,
    windowsHide: true,
  })
  return {
    ok: result.status === 0,
    output: `${result.stdout ?? ''}${result.stderr ?? ''}`.trim(),
    error: result.error ? String(result.error.message ?? result.error) : '',
  }
}

// ── 1. 解释器与工具链 ──────────────────────────────────────────────────
const pythonExe = mustExist(path.join('python', 'python.exe'), '嵌入式 Python')
mustExist(path.join('uv', 'uv.exe'), 'uv 依赖安装器')
const ffmpegExe = mustExist(path.join('ffmpeg', 'ffmpeg.exe'), '打包内 FFmpeg')
mustExist(path.join('ffmpeg', 'ffprobe.exe'), '打包内 FFprobe')

if (pythonExe) {
  const probe = run(pythonExe, ['-c', 'import sys; print(sys.version.split()[0])'], {
    cwd: path.dirname(pythonExe),
  })
  if (!probe.ok) {
    fail(`嵌入式 Python 无法运行：${probe.output || probe.error}`, '删除 .bundle/python 后重新跑 prep-bundle')
  } else if (!/^3\.(1[0-2])\./.test(probe.output)) {
    // 与 python-backend/dependency_manager.py 的 _SUPPORTED_PYTHON_* 同窗口。
    fail(`嵌入式 Python 版本 ${probe.output} 不在 3.10–3.12 支持窗口内`, FIX_HINT)
  }
}

if (ffmpegExe) {
  const probe = run(ffmpegExe, ['-version'], { cwd: path.dirname(ffmpegExe) })
  if (!probe.ok) {
    fail(`打包内 FFmpeg 无法运行（多为缺少同目录 DLL）：${probe.output || probe.error}`, FIX_HINT)
  }
}

// NVIDIA 驱动跑 ffmpeg 时会在 cwd 留下 `NVIDIA Corporation/` 脏目录（含 umdlogs）。
// 它会被 bundled 进安装包：体积白增，且在部分环境里触发驱动日志狂写。
// 只告警不硬失败 —— 打包机上没装 NVIDIA 驱动时本来就查不到。
if (fs.existsSync(bundleDir)) {
  let dirtyEntries = []
  try {
    dirtyEntries = fs.readdirSync(bundleDir).filter((name) => NVIDIA_DIRTY_RE.test(name))
  } catch {
    dirtyEntries = []
  }
  const nestedDirty = []
  const ffmpegDirForScan = path.join(bundleDir, 'ffmpeg')
  if (fs.existsSync(ffmpegDirForScan)) {
    try {
      for (const name of fs.readdirSync(ffmpegDirForScan)) {
        if (NVIDIA_DIRTY_RE.test(name)) nestedDirty.push(path.join('ffmpeg', name))
      }
    } catch {
      // 目录不可读时上面 mustExist 已经报过
    }
  }
  for (const dirty of [...dirtyEntries, ...nestedDirty]) {
    warn(
      `检测到 NVIDIA 驱动脏目录 .bundle/${dirty}（多由在 .bundle 里跑过 ffmpeg 造成）：` +
        '它会被打进安装包。清理：Remove-Item -Recurse -Force .bundle/ffmpeg/"NVIDIA Corporation"',
    )
  }
}

// ── 2. 运行时依赖包（自包含构建硬要求）────────────────────────────────
const packagesDir = path.join(bundleDir, 'python', 'python-packages')

if (isThin) {
  if (fs.existsSync(packagesDir)) {
    warn(
      '检测到残留的 .bundle/python/python-packages（-Thin 构建本应不含依赖）。' +
        '它会**被一起打进安装包**，让「薄包」变成体积失控又不确定的混合体；' +
        'prep-bundle.ps1 -Thin 会拒绝构建；确认要清缓存时用 -Thin -Force。',
    )
  }
  console.log('[verify-bundle] --thin：跳过内置依赖校验（安装阶段/首次启动需联网安装）。')
} else {
  if (!fs.existsSync(path.join(packagesDir, 'numpy'))) {
    fail(
      '缺少内置 Python 依赖（python-packages/numpy）。自包含构建必须把它打进安装包，' +
        '否则用户机器上安装阶段要靠联网 pip 装依赖 —— 这就是「无法在其他设备安装」的主因。',
      FIX_HINT,
    )
  } else {
    for (const moduleName of REQUIRED_MODULES) {
      const present =
        fs.existsSync(path.join(packagesDir, moduleName)) ||
        fs.existsSync(path.join(packagesDir, `${moduleName}.py`))
      if (!present) {
        fail(`内置依赖缺少启动门禁模块：${moduleName}`, FIX_HINT)
      }
    }
    let inferenceProviderReady = true
    try {
      inferenceProviderReady = fs
        .readdirSync(packagesDir)
        .some((name) => INFERENCE_PROVIDER_RE.test(name))
    } catch (err) {
      inferenceProviderReady = false
      fail(`无法读取 python-packages 目录：${err}`, FIX_HINT)
    }
    if (!inferenceProviderReady) {
      // main.ts hasRequiredRuntimeFiles() 要求它存在，否则自包含包会直接报
      // 「missing bundled runtime components」并拒绝启动。
      fail(
        '内置依赖缺少 onnxruntime-directml / onnxruntime-gpu 发行版；' +
          '自包含包启动时会被 hasRequiredRuntimeFiles() 判为不完整。',
        FIX_HINT,
      )
    }

    // cv2 只能有一个发行版（P1-1）。两个 dist-info 同时存在 = cv2/ 被
    // opencv-python 与 opencv-python-headless 互相覆盖成混合体，import 会随机崩。
    let opencvDistInfos = []
    try {
      opencvDistInfos = fs.readdirSync(packagesDir).filter((name) => OPENCV_DIST_INFO_RE.test(name))
    } catch {
      opencvDistInfos = []
    }
    if (opencvDistInfos.length === 0) {
      fail('内置依赖缺少 opencv 发行版（cv2 不可导入，OCR 会显示未安装）', FIX_HINT)
    } else if (opencvDistInfos.length > 1) {
      fail(
        `内置依赖存在 ${opencvDistInfos.length} 个 opencv 发行版（${opencvDistInfos.join(', ')}）：` +
          '它们写入同一个 cv2/ 目录，会互相覆盖成损坏的混合体。' +
          '只允许 opencv-python-headless 存在。',
        FIX_HINT,
      )
    }

    // 真正 import 一次：只查目录存在无法发现「VC++ 运行库缺失 / 轮子架构不符 / 半截解压」。
    if (pythonExe) {
      const importNames = [...REQUIRED_MODULES, ...BUNDLED_OPTIONAL_MODULES]
      const probe = run(
        pythonExe,
        ['-c', `import ${importNames.join(', ')}; print('imports-ok')`],
        { cwd: path.dirname(pythonExe) },
      )
      if (!probe.ok || !probe.output.includes('imports-ok')) {
        fail(
          `内置依赖无法导入（${importNames.join('/')}）：${probe.output || probe.error}`,
          '删除 .bundle 后重新跑 prep-bundle（打包机需能访问 PyPI）',
        )
      }
    }

    // 指纹：打包机上的 .bundle 必须与当前 requirements 同源，否则装出来的包是旧依赖。
    const fingerprintPath = path.join(bundleDir, DEPS_FINGERPRINT_FILE)
    if (!fs.existsSync(fingerprintPath)) {
      warn('缺少 .bundle/.deps-fingerprint（旧版 prep-bundle 产物）：无法确认内置依赖与 requirements 同源，建议重跑 prep-bundle。')
    }
  }
}

// ── 3. 结论 ───────────────────────────────────────────────────────────
for (const message of warnings) console.warn(`[verify-bundle] WARN ${message}`)

if (failures.length > 0) {
  console.error('[verify-bundle] 打包预检失败，已中止（避免产出装不上的安装包）：')
  for (const message of failures) console.error(`  - ${message}`)
  process.exit(1)
}

console.log(
  `[verify-bundle] OK — ${isThin ? 'thin（运行时下载）' : 'self-contained（离线可用）'} 构建所需资源齐全。`,
)
