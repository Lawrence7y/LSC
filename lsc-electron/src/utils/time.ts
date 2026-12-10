// 时间格式化工具函数

/**
 * 将秒数格式化为 HH:MM:SS 形式。
 * 入参为 null/undefined/NaN 时返回 '--:--:--'。
 *
 * ⚠️ 这是**时间点**格式化（时间轴刻度 / 播放头位置 / 入出点），不是时长。
 * 时长请用 {@link formatDuration}：切片时长需要 0.01s 精度，
 * 用本函数会把 9.77s 显示成 00:00:09，丢掉用户打点时看到的精度。
 */
export function formatTime(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || isNaN(seconds)) return '--:--:--'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const s = Math.floor(seconds % 60)
  return `${h.toString().padStart(2, '0')}:${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`
}

/**
 * 将秒数格式化为**时长**文本，精确到 0.01 秒。
 *
 * 输出形态按量级切换（都保留两位小数，不丢精度）：
 * - 不足 1 分钟：`9.77 s`
 * - 不足 1 小时：`1:23.45`
 * - 1 小时以上：`1:02:03.45`
 *
 * 边界处理：
 * - null / undefined / NaN / Infinity → `'--'`（与 formatTime 一样不抛错）
 * - 负数 → 按 0 处理（时长无负值）
 * - 先四舍五入到 0.01s 再拆分量级，避免 59.999 显示成 `60.00 s`（应为 `1:00.00`）
 */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '--'
  const rounded = Math.round(Math.max(0, seconds) * 100) / 100
  const h = Math.floor(rounded / 3600)
  const m = Math.floor((rounded % 3600) / 60)
  const s = rounded - h * 3600 - m * 60
  // 2 位小数 + 至少 2 位整数位（'9.77' → '09.77'），保证同一行时长右对齐可比
  const ss = s.toFixed(2).padStart(5, '0')
  if (h > 0) return `${h}:${m.toString().padStart(2, '0')}:${ss}`
  if (m > 0) return `${m}:${ss}`
  // 不足 1 分钟：直接用数值，避免 `09.77 s` 这种多余前导零
  return `${rounded.toFixed(2)} s`
}
