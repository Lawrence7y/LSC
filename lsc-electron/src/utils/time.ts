// 时间格式化工具函数

/**
 * 将秒数格式化为 HH:MM:SS 形式。
 * 入参为 null/undefined/NaN 时返回 '--:--:--'。
 */
export function formatTime(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || isNaN(seconds)) return '--:--:--'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const s = Math.floor(seconds % 60)
  return `${h.toString().padStart(2, '0')}:${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`
}

/**
 * 把**片段时长**格式化为带两位小数的秒数，例如 `9.77s`。
 *
 * UI-06：时长不能用 `formatTime` 显示。`formatTime` 是**时钟**格式
 * （HH:MM:SS，向下取整），一个 9.77s 的切片会显示成 `00:00:09` ——
 * 四舍五入的方向都不对，用户看到的是"少了 0.77 秒"。
 *
 * 与 `analysisProgress.formatDuration` 也不同：那个是给分析进度用的
 * 人类可读量级（`2m 13s`），这里是切片时长，需要精确到 0.01s 以便核对。
 */
export function formatClipDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '--'
  const value = Math.max(0, seconds)
  return `${value.toFixed(2)}s`
}
