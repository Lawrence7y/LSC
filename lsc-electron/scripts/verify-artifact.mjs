#!/usr/bin/env node
/**
 * 打包**产物**验收：校验 electron-builder 实际吐出来的 `resources/` 目录。
 *
 * 为什么需要它（P1-6）：
 *   `verify-bundle.mjs` 校验的是 `.bundle/`（输入），不是安装包（输出）。
 *   extraResources 的 filter 写错一个字符、`*.dist-info` 被 `!**` 顺带排除、
 *   `python-packages` 少了一层目录 —— 输入预检全绿，装出来的包照样缺件。
 *   这类问题只有在 unpacked 目录里才能看见，而用户看到的表现是「装了但用不了」。
 *
 * 关键设计：**剥离 PATH 的隔离环境**。
 *   打包机（含 CI runner）的 PATH 里有系统 Python、Chocolatey 的 ffmpeg、
 *   系统 VC++ 运行库。带着它们跑 import，缺件也会“通过”；装到干净用户机上
 *   才炸。所以这里把 PATH 砍到 `C:\Windows\System32;C:\Windows`，并清掉
 *   PYTHONPATH / PYTHONHOME / 用户 site，逼嵌入式 Python 只用包内依赖。
 *
 * 用法：
 *   node scripts/verify-artifact.mjs                       # release/win-unpacked（自包含）
 *   node scripts/verify-artifact.mjs --dir release/win-unpacked
 *   node scripts/verify-artifact.mjs --thin                # 薄包：跳过内置依赖/FFmpeg
 *
 * 退出码：0 = 产物可用；1 = 缺件（逐条打印缺什么、怎么修）。
 *
 * 适用范围：自包含/薄包产物（`release/win-unpacked`）—— 即 Inno Setup 安装包
 * （`scripts/build-inno.ps1`）唯一的载荷来源。安装包本身只是把这些文件拷到
 * `{app}`，所以这里验过的就是用户装到的东西。
 */
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const appDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const argv = process.argv.slice(2)

function readArg(name) {
  const index = argv.findIndex((item) => item === name || item.startsWith(`${name}=`))
  if (index === -1) return null
  const raw = argv[index]
  if (raw.includes('=')) return raw.slice(raw.indexOf('=') + 1)
  const next = argv[index + 1]
  return next && !next.startsWith('--') ? next : null
}

const isThin = argv.includes('--thin')
const dirArg = readArg('--dir')
const unpackedDir = path.resolve(appDir, dirArg ?? path.join('release', 'win-unpacked'))
const resourcesDir = path.join(unpackedDir, 'resources')

/** 无论薄包/自包含都必须存在的文件（相对 resources/）。 */
const REQUIRED_FILES = [
  ['python/python.exe', '嵌入式 Python 解释器'],
  ['uv/uv.exe', 'uv 依赖安装器（首次启动安装依赖用）'],
  ['python-backend/main.py', '后端入口'],
  ['scripts/douyin_record.py', '抖音取流兜底脚本（运行时 importlib 加载）'],
  ['lsc/__init__.py', '核心业务包'],
  ['requirements.txt', '核心依赖清单'],
  ['requirements-ai.txt', 'OCR/AI 依赖清单'],
  ['install-runtime-dependencies.ps1', '安装期/首次启动依赖安装脚本'],
]

/** 自包含构建额外要求的文件。 */
const REQUIRED_FILES_SELF_CONTAINED = [
  ['ffmpeg/ffmpeg.exe', '打包内 FFmpeg'],
  ['ffmpeg/ffprobe.exe', '打包内 FFprobe'],
  ['python-packages/numpy', '内置 numpy'],
]

/**
 * 运行时真正加载的 5 个 Valorant 模型文件（相对 resources/lsc/analyzer/models）。
 * RISK-012：历史实验权重 / teacher_targets.json / .bak 绝不应进安装包。
 * 注意 valorant_marker_v1.json 不在运行时加载（marker_roi_branch 只读 .onnx），
 * 因此白名单刻意只保留 5 个运行时文件。
 */
const REQUIRED_MODEL_FILES = [
  'valorant_phase_v1.onnx',
  'valorant_phase_v1.json',
  'valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_phase_v1.onnx',
  'valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_phase_v1.json',
  'valorant_phase_broadcast_finetune_v4_fused_20260907/valorant_marker_v1.onnx',
]

/** 模型目录体积预算：5 个运行时文件实测 ~17.6 MiB，20 MiB 为硬上限。 */
const MODELS_SIZE_BUDGET_BYTES = 20 * 1024 * 1024

/**
 * 自包含包必须能 import 的三方包。
 * 前三个是启动门禁（main.ts 的 REQUIRED_RUNTIME_MODULES），其余是 OCR/AI 运行时。
 */
const THIRD_PARTY_MODULES = [
  'numpy',
  'websockets',
  'psutil',
  'pyJianYingDraft',
  'PIL',
  'cv2',
  'rapidocr_onnxruntime',
  'onnxruntime',
]

/** onnxruntime 的 GPU/DirectML 发行版（自包含包启动门禁硬要求之一）。 */
const INFERENCE_PROVIDER_RE = /^onnxruntime_(directml|gpu)-.+\.dist-info$/i

/**
 * opencv 的两个发行版写同一个 cv2/ 目录：同时存在即 cv2/ 已被覆盖成
 * 165MB 混合体（import 随机崩）。产物里必须**至多一个**。
 */
const OPENCV_DIST_INFO_RE = /^opencv[_-]python.*\.dist-info$/i

const NVIDIA_DIRTY_RE = /^nvidia corporation$/i

const failures = []
const warnings = []

function fail(message, hint) {
  failures.push(hint ? `${message}\n      → ${hint}` : message)
}

function warn(message) {
  warnings.push(message)
}

function rel(full) {
  return path.relative(appDir, full) || '.'
}

/** Recursively list regular files under a directory (empty array when missing). */
function directoryFiles(root) {
  const files = []
  if (!fs.existsSync(root)) return files
  for (const entry of fs.readdirSync(root, { withFileTypes: true })) {
    const full = path.join(root, entry.name)
    if (entry.isDirectory()) {
      files.push(...directoryFiles(full))
    } else if (entry.isFile()) {
      files.push(full)
    }
  }
  return files
}

function requireFile(relPath, what) {
  const full = path.join(resourcesDir, relPath)
  if (!fs.existsSync(full)) {
    fail(
      `产物缺少${what}：${rel(full)}`,
      '检查 package.json 的 build.extraResources（from/filter），或重新跑 prep-bundle 后重打包',
    )
    return null
  }
  return full
}

/**
 * 剥离 PATH 的隔离环境。
 *
 * Windows 的 DLL 搜索顺序里 exe 所在目录优先，所以 `resources/python/python.exe`
 * 会先找 `resources/python/` 下的 VC++ 运行库 —— 这才是用户机上真实的行为。
 * 保留 System32 是因为 kernel32/ucrtbase 这类系统 DLL 必须能解析。
 */
function isolatedEnv() {
  const base =
    process.platform === 'win32'
      ? { PATH: 'C:\\Windows\\System32;C:\\Windows' }
      : { PATH: '/usr/bin:/bin' }
  const env = { ...base, PYTHONNOUSERSITE: '1' }
  delete env.PYTHONPATH
  delete env.PYTHONHOME
  return env
}

function run(cmd, args, options = {}) {
  const result = spawnSync(cmd, args, {
    cwd: options.cwd,
    encoding: 'utf8',
    timeout: options.timeout ?? 180_000,
    windowsHide: true,
    env: options.env ?? isolatedEnv(),
  })
  return {
    ok: result.status === 0,
    output: `${result.stdout ?? ''}${result.stderr ?? ''}`.trim(),
    error: result.error ? String(result.error.message ?? result.error) : '',
  }
}

function main() {
  console.log(
    `[verify-artifact] 验收 ${rel(unpackedDir)}（${isThin ? 'thin' : 'self-contained'}）`,
  )

  if (!fs.existsSync(resourcesDir)) {
    console.error(
      `[verify-artifact] 找不到产物目录：${rel(resourcesDir)}\n` +
        '      → 先跑 electron-builder（或 build-installer.ps1），或传 --dir 指向真实产物',
    )
    process.exit(1)
  }

  // ── 1. 必含文件 ──────────────────────────────────────────────────────
  for (const [relPath, what] of REQUIRED_FILES) requireFile(relPath, what)

  // ── 1b. 运行时模型白名单与体积预算（RISK-012）────────────────────────
  // 安装包只允许 5 个运行时模型文件；实验目录 / 备份 / .bak 泄漏会直接把
  // 安装包撑大 ~40 MB，这里做硬门禁（缺文件或超预算都 exit 1）。
  // 核心 POV 2 文件始终必填；赛事融合 3 文件在源码目录存在时（本地打包机）同样必填。
  const modelsDir = path.join(resourcesDir, 'lsc', 'analyzer', 'models')
  const sourceModelsDir = path.resolve(appDir, '..', 'lsc', 'analyzer', 'models')
  const coreModelFiles = new Set(['valorant_phase_v1.onnx', 'valorant_phase_v1.json'])
  for (const modelRel of REQUIRED_MODEL_FILES) {
    const sourceExists = fs.existsSync(path.join(sourceModelsDir, modelRel))
    if (!coreModelFiles.has(modelRel) && !sourceExists) continue
    const modelFull = path.join(modelsDir, modelRel)
    if (!fs.existsSync(modelFull) || !fs.statSync(modelFull).isFile()) {
      fail(
        `产物缺少运行时模型文件：${rel(modelFull)}`,
        '检查 package.json 的 build.extraResources（lsc/analyzer/models 5 文件白名单）',
      )
    }
  }
  const modelFiles = directoryFiles(modelsDir)
  const modelsBytes = modelFiles.reduce((sum, file) => sum + fs.statSync(file).size, 0)
  if (modelsBytes > MODELS_SIZE_BUDGET_BYTES) {
    fail(
      `产物 lsc/analyzer/models 体积 ${(modelsBytes / (1024 * 1024)).toFixed(2)} MiB 超过 ` +
        `${(MODELS_SIZE_BUDGET_BYTES / (1024 * 1024)).toFixed(0)} MiB 预算：实验权重/备份不应进安装包（RISK-012）`,
      '检查 package.json 的 ../lsc filter 是否包含 !analyzer/models/**，只保留 5 个运行时模型白名单',
    )
  }
  const unexpectedModels = modelFiles
    .map((file) => path.relative(modelsDir, file).split(path.sep).join('/'))
    .filter((modelRel) => !REQUIRED_MODEL_FILES.includes(modelRel))
  if (unexpectedModels.length > 0) {
    fail(
      `产物 lsc/analyzer/models 含白名单外文件：${unexpectedModels.join(', ')}`,
      '只允许 5 个运行时模型文件进入安装包（RISK-012）',
    )
  }
  if (modelFiles.length > 0 && unexpectedModels.length === 0 && modelsBytes <= MODELS_SIZE_BUDGET_BYTES) {
    console.log(
      `[verify-artifact] 模型白名单 OK（${modelFiles.length} 个文件，` +
        `${(modelsBytes / (1024 * 1024)).toFixed(2)} MiB <= 20 MiB）`,
    )
  }

  const pythonExe = path.join(resourcesDir, 'python', 'python.exe')
  const ffmpegExe = path.join(resourcesDir, 'ffmpeg', 'ffmpeg.exe')
  const packagesDir = path.join(resourcesDir, 'python-packages')

  if (!isThin) {
    for (const [relPath, what] of REQUIRED_FILES_SELF_CONTAINED) requireFile(relPath, what)

    // 内置依赖的发行版形态：onnxruntime-directml/gpu 必须存在，opencv 只能有一个。
    let packageEntries = []
    try {
      packageEntries = fs.readdirSync(packagesDir)
    } catch (err) {
      fail(`无法读取产物内置依赖目录：${rel(packagesDir)}（${err}）`, '重新打包')
    }

    if (packageEntries.length > 0) {
      if (!packageEntries.some((name) => INFERENCE_PROVIDER_RE.test(name))) {
        fail(
          '产物内置依赖里没有 onnxruntime-directml / onnxruntime-gpu 发行版；' +
            '自包含包启动时会被 hasRequiredRuntimeFiles() 判为不完整而拒绝启动。',
          '重跑 prep-bundle（DirectML 段会替换掉 CPU onnxruntime）',
        )
      }
      const opencvDistInfos = packageEntries.filter((name) => OPENCV_DIST_INFO_RE.test(name))
      if (opencvDistInfos.length === 0) {
        fail('产物内置依赖里没有 opencv 发行版（cv2 不可用，OCR 会显示未安装）', '重跑 prep-bundle')
      } else if (opencvDistInfos.length > 1) {
        fail(
          `产物内置依赖里有 ${opencvDistInfos.length} 个 opencv 发行版（${opencvDistInfos.join(', ')}）：` +
            '它们写同一个 cv2/ 目录，已被覆盖成损坏的混合体（P1-1）。只允许 opencv-python-headless。',
          'node scripts/prep-bundle.ps1 会用 uv --overrides 剔掉 opencv-python 后重建',
        )
      }
    }

    // NVIDIA 驱动在 ffmpeg 目录里留的日志目录：体积白增，且不该进安装包。
    // 只告警不硬失败：真正的防线是 package.json 的 `!NVIDIA Corporation/**`
    // filter，这里只负责把「filter 没生效」变成日志里可见的一行。
    try {
      for (const name of fs.readdirSync(path.join(resourcesDir, 'ffmpeg'))) {
        if (NVIDIA_DIRTY_RE.test(name)) {
          warn(
            `产物 ffmpeg/ 里有 NVIDIA 驱动脏目录：${name}` +
              '（应在 package.json 的 .bundle/ffmpeg filter 里用 "!NVIDIA Corporation/**" 排除）',
          )
        }
      }
    } catch {
      // ffmpeg 目录本身缺失已被上面 requireFile 记录
    }
  }

  // ── 2. 真跑一次解释器（剥离 PATH）────────────────────────────────────
  if (fs.existsSync(pythonExe)) {
    // sys.path 必须手动补 resources 与 resources/python-backend：
    // 打包后 python.exe 的 ._pth 只给了 python-packages，`lsc` / `server` 靠
    // 后端进程自己 sys.path.insert，不是解释器默认路径。
    const probe = [
      'import sys',
      `sys.path.insert(0, ${JSON.stringify(resourcesDir)})`,
      `sys.path.insert(0, ${JSON.stringify(path.join(resourcesDir, 'python-backend'))})`,
      `import ${THIRD_PARTY_MODULES.join(', ')}`,
      'import lsc',
      'import server',
      "print('imports-ok')",
    ].join('; ')
    const result = run(pythonExe, ['-c', probe], { cwd: path.dirname(pythonExe) })
    if (!result.ok || !result.output.includes('imports-ok')) {
      fail(
        `产物解释器无法在隔离环境里导入依赖（${THIRD_PARTY_MODULES.join('/')} + lsc + server）：\n` +
          `      ${result.output || result.error}`,
        '多为缺 VC++ 运行库 / 依赖目录不全 / cv2 混合体；重跑 prep-bundle 后重打包',
      )
    } else {
      console.log('[verify-artifact] 隔离环境导入通过（8 个三方包 + lsc + server）')
    }
  }

  // ── 3. FFmpeg 自检（同样剥离 PATH）──────────────────────────────────
  if (!isThin && fs.existsSync(ffmpegExe)) {
    const result = run(ffmpegExe, ['-version'], { cwd: path.dirname(ffmpegExe) })
    if (!result.ok || !/ffmpeg version/i.test(result.output)) {
      fail(
        `产物 FFmpeg 无法运行（多为缺同目录 DLL）：${result.output || result.error}`,
        '检查 .bundle/ffmpeg/*.dll 是否齐全',
      )
    } else {
      console.log(`[verify-artifact] FFmpeg OK：${result.output.split('\n')[0].trim()}`)
    }
  }

  // ── 4. 结论 ─────────────────────────────────────────────────────────
  for (const message of warnings) console.warn(`[verify-artifact] WARN ${message}`)

  if (failures.length > 0) {
    console.error('[verify-artifact] 产物验收失败：')
    for (const message of failures) console.error(`  - ${message}`)
    process.exit(1)
  }
  console.log(`[verify-artifact] OK — ${rel(resourcesDir)} 可用。`)
}

main()
