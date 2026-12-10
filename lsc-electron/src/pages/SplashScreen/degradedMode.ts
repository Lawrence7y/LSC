/**
 * 依赖降级模式的纯逻辑（BUG-01 / UI-19）。
 *
 * 抽成纯函数是为了能真跑用例：组件本身依赖 antd + i18n，不容易在 vitest 里
 * 断言"哪些功能可用、哪些模块显示未安装"这类判定。这里只做判定，不做渲染，
 * 文案 key 交给组件用 t() 翻译。
 */

/** 后端 check_all() 上报的依赖快照（字段与 python-backend/dependency_manager.py 对齐）。 */
export interface DependencySummary {
  /** 各 import 名的可导入状态（numpy / websockets / psutil / PIL / rapidocr_onnxruntime / cv2 ...）。 */
  python?: Record<string, boolean>
  core_ok?: boolean
  /** OCR / AI 分析依赖是否齐全。缺失**不会**拦住后端启动。 */
  ai_ok?: boolean
  ffmpeg_ok?: boolean
  all_ok?: boolean
  /** 解释器是否在支持窗口（3.10–3.12）内。 */
  python_version_ok?: boolean
  python_version?: string
  /** 安装流程是否「装齐过」，与 `all_ok` 独立。 */
  deps_complete?: boolean
}

/**
 * 「核心依赖可用，但可选依赖没装完」——需要用户选择继续安装还是跳过。
 *
 * 主进程在这种状态下**刻意不 spawn 后端**（等用户选择）。旧实现让启动页停在
 * `installing` 的 0%，而「跳过」按钮只在 error 态渲染 ⇒ 启动被彻底卡死
 * （2026-11-28 两次桌面实测复现，只能直接调 IPC 才能进主界面）。
 *
 * 注意：这是**真实 Electron 启动路径**上的判定（`App.tsx` 传 `autoCheck={false}`），
 * 因此必须独立于 `doCheck()` 存在——只写在自动检测分支里等于永远不执行。
 */
export function needsOptionalDependencyChoice(
  result: DependencySummary | null | undefined,
): boolean {
  if (!result) return false
  return result.all_ok === true && result.deps_complete === false
}

export interface FeatureAvailability {
  /** 中文文案 key（组件用 t() 翻译）。 */
  label: string
  available: boolean
}

/** OCR / AI 分析依赖的模块名（与 main.ts 的 OPTIONAL_AI_MODULES 同源）。 */
export const OPTIONAL_AI_MODULES = ['PIL', 'rapidocr_onnxruntime', 'cv2'] as const

/**
 * 降级模式下的功能可用性清单。
 *
 * 录制 / 预览 / 对齐 / 切片 / 导出只依赖核心依赖 + FFmpeg；
 * OCR / AI 分析依赖 rapidocr-onnxruntime / opencv / Pillow，缺失即为「未安装」。
 */
export function summarizeAvailability(
  result: DependencySummary | null | undefined,
): FeatureAvailability[] {
  const coreReady = result?.core_ok !== false && result?.ffmpeg_ok !== false
  const analysisReady = Boolean(result?.ai_ok)
  return [
    { label: '录制', available: coreReady },
    { label: '预览', available: coreReady },
    { label: '对齐', available: coreReady },
    { label: '切片', available: coreReady },
    { label: '导出', available: coreReady },
    { label: 'OCR / AI 分析', available: analysisReady },
  ]
}

/** 缺失的可选（OCR/AI）模块名；空数组表示都装了。 */
export function missingOptionalModules(
  result: DependencySummary | null | undefined,
): string[] {
  const python = result?.python
  if (!python) return []
  return OPTIONAL_AI_MODULES.filter((name) => python[name] === false)
}

/**
 * 某个可选依赖是否显示为「未安装」。
 *
 * 只有明确上报为 false 才算缺失：旧后端不返回这些键时按"未知"处理（返回 false），
 * 不能在信息不足时给用户报一个假的「未安装」。
 */
export function isOptionalModuleMissing(
  result: DependencySummary | null | undefined,
  moduleName: string,
): boolean {
  return result?.python?.[moduleName] === false
}

export interface PythonVersionNotice {
  /** 解释器是否落在支持窗口外（D-05：>=3.10,<3.13）。 */
  unsupported: boolean
  /** 解释器版本串（可能为空：旧后端未上报）。 */
  version: string
}

/**
 * 版本不兼容提示的结构化取值。
 *
 * 只返回"是否不支持 + 版本号"，**不返回拼好的句子** —— 拼好的中文句子在英文
 * 界面下无法被词典命中（coverage.test.ts 只扫 t() 字面量），会漏出中文。
 * 具体文案由组件用带 {version} 占位符的 key 调 t() 生成。
 */
export function pythonVersionNotice(
  result: DependencySummary | null | undefined,
): PythonVersionNotice {
  const unsupported = result?.python_version_ok === false
  return {
    unsupported,
    version: unsupported ? result?.python_version || '' : '',
  }
}
