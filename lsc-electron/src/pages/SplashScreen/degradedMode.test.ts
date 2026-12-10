import { describe, expect, it } from 'vitest'
import {
  isOptionalModuleMissing,
  missingOptionalModules,
  needsOptionalDependencyChoice,
  pythonVersionNotice,
  summarizeAvailability,
  type DependencySummary,
} from './degradedMode'

/**
 * BUG-01 / UI-19 守卫：降级模式下"什么可用、什么未安装"的判定必须是可执行的，
 * 而不是只写在启动页的 JSX 里（那样永远跑不到用例）。
 */

const allReady: DependencySummary = {
  python: { numpy: true, websockets: true, psutil: true, PIL: true, rapidocr_onnxruntime: true, cv2: true },
  core_ok: true,
  ai_ok: true,
  ffmpeg_ok: true,
  all_ok: true,
  python_version_ok: true,
  python_version: '3.12.10',
}

/** 只装了核心依赖：OCR 三个包缺失（BUG-01 现场形态）。 */
const degraded: DependencySummary = {
  python: { numpy: true, websockets: true, psutil: true, PIL: false, rapidocr_onnxruntime: false, cv2: false },
  core_ok: true,
  ai_ok: false,
  ffmpeg_ok: true,
  all_ok: true,
  python_version_ok: true,
  python_version: '3.12.10',
}

describe('降级模式功能清单', () => {
  it('依赖齐全时所有功能都可用', () => {
    expect(summarizeAvailability(allReady).every((f) => f.available)).toBe(true)
  })

  it('缺 OCR/AI 包时核心功能仍可用，只有 OCR / AI 分析显示未安装', () => {
    const availability = summarizeAvailability(degraded)
    const byLabel = Object.fromEntries(availability.map((f) => [f.label, f.available]))
    for (const core of ['录制', '预览', '对齐', '切片', '导出']) {
      expect(byLabel[core], core).toBe(true)
    }
    expect(byLabel['OCR / AI 分析']).toBe(false)
  })

  it('核心依赖缺失时核心功能也算不可用（不能对用户承诺假的可用）', () => {
    const broken: DependencySummary = { ...degraded, core_ok: false }
    const availability = summarizeAvailability(broken)
    expect(availability.find((f) => f.label === '录制')?.available).toBe(false)
  })

  it('快照缺失时按"可用"处理，不对未知信息报假故障', () => {
    const availability = summarizeAvailability(null)
    expect(availability.find((f) => f.label === '录制')?.available).toBe(true)
    expect(availability.find((f) => f.label === 'OCR / AI 分析')?.available).toBe(false)
  })
})

describe('可选模块缺失判定', () => {
  it('只把明确上报为 false 的模块列为缺失', () => {
    expect(missingOptionalModules(degraded)).toEqual(['PIL', 'rapidocr_onnxruntime', 'cv2'])
    expect(missingOptionalModules(allReady)).toEqual([])
    // 旧后端不返回这些键 → 未知，不报假「未安装」
    expect(missingOptionalModules({ core_ok: true })).toEqual([])
  })

  it('isOptionalModuleMissing 只认 false', () => {
    expect(isOptionalModuleMissing(degraded, 'PIL')).toBe(true)
    expect(isOptionalModuleMissing(degraded, 'numpy')).toBe(false)
    expect(isOptionalModuleMissing(allReady, 'PIL')).toBe(false)
    expect(isOptionalModuleMissing(undefined, 'PIL')).toBe(false)
  })
})

describe('可选依赖未装齐时必须给用户选择（不再是死等 0%）', () => {
  it('核心就绪但安装流程没跑完 ⇒ 需要选择', () => {
    expect(needsOptionalDependencyChoice({ all_ok: true, deps_complete: false })).toBe(true)
  })

  it('装齐过、或核心未就绪、或没快照 ⇒ 不走这条选择分支', () => {
    expect(needsOptionalDependencyChoice({ all_ok: true, deps_complete: true })).toBe(false)
    expect(needsOptionalDependencyChoice({ all_ok: false, deps_complete: false })).toBe(false)
    // 缺字段时保持旧行为：只有明确 false 才判定为「没装完」
    expect(needsOptionalDependencyChoice({ all_ok: true })).toBe(false)
    expect(needsOptionalDependencyChoice(null)).toBe(false)
    expect(needsOptionalDependencyChoice(undefined)).toBe(false)
  })
})

describe('Python 版本提示（D-05 / ENG-03）', () => {
  it('版本不支持时给出待渲染的版本号', () => {
    // 文案由组件用 t('当前 Python {version} 暂不支持，请使用 3.10–3.12') 渲染，
    // 这里只负责判定与取值（拼好的中文句子在英文界面下无法命中词典）。
    expect(pythonVersionNotice({ python_version_ok: false, python_version: '3.13.1' })).toEqual({
      unsupported: true,
      version: '3.13.1',
    })
  })

  it('版本支持或无快照时不提示', () => {
    expect(pythonVersionNotice(allReady).unsupported).toBe(false)
    expect(pythonVersionNotice(null).unsupported).toBe(false)
  })

  it('不支持但后端未上报版本号时，version 为空串（组件走无占位符的文案）', () => {
    expect(pythonVersionNotice({ python_version_ok: false })).toEqual({
      unsupported: true,
      version: '',
    })
  })
})
