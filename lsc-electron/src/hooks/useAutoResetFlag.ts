import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * 一个「置位后自动复位」的布尔标志 —— MNT-03 从 `Workbench/index.tsx` 抽出的
 * 第 7 个 hook。
 *
 * 场景（抽离前是内联的 useEffect + useState）：用户点「分析导出」后
 * `continuousSubmitting` 置 true 让按钮转圈；若后端的响应因故没回来，
 * 标志必须**自己超时复位**，否则按钮永久灰掉、用户只能重启应用。
 *
 * 两个约束（原实现就有的，抽离不许改）：
 * 1. **只看 `value`**：每次它变 true 就重新计时，变 false 立刻清定时器
 *    （不留一个会在之后把别的标志复位的野定时器）。
 * 2. **卸载时清理**：组件卸载后调 setState 是 React 警告 + 内存泄漏。
 */
export const DEFAULT_AUTO_RESET_MS = 10_000

export function useAutoResetFlag(
  timeoutMs: number = DEFAULT_AUTO_RESET_MS,
): [boolean, (next: boolean) => void] {
  const [value, setValue] = useState(false)
  const timerRef = useRef<number | null>(null)

  const clear = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current)
      timerRef.current = null
    }
  }, [])

  useEffect(() => {
    clear()
    if (!value) return
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null
      setValue(false)
    }, timeoutMs)
    return clear
  }, [value, timeoutMs, clear])

  return [value, setValue]
}
