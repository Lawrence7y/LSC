/**
 * 预览对齐漂移检测（UI-17，BUG-14 的过渡方案）。
 *
 * 背景：一键对齐只在**执行那一刻** seek 一次播放头。之后各路预览会按各自
 * 的 CDN 延迟继续走，几分钟后就漂回原始差值，而底部仍显示「已对齐」——
 * 现场实测对齐后 5 分钟两路又差 2 秒。
 *
 * BUG-14 的完整修复（持续锁定：周期性比较 + playbackRate 微调 / 大偏差 seek）
 * 尚未实现。本模块只做**如实报告**：一旦检测到漂移，把状态从「已对齐」
 * 改成「已漂移 · 重新对齐」，不让界面继续宣称一个已经不成立的结论。
 *
 * 判据：
 * - 用**公共轴**上的位置比较（各房 `currentTime` 先经 `preview_to_common_delta`
 *   换算），否则不同房间的 PTS 基座不同，差值没有意义；
 * - 阈值 `DRIFT_THRESHOLD_SEC`：低于它属正常抖动（浏览器 seek 落点、
 *   分片边界），高于它才叫漂移；
 * - 至少要有 2 路可比，单路无从谈"对齐"。
 */

/** 超过这个差值就认为漂移了。30fps 下约 15 帧 —— 明显可见但不误报。 */
export const DRIFT_THRESHOLD_SEC = 0.5

export interface RoomPreviewPosition {
  /** MSE 播放器 currentTime（预览本地轴） */
  currentTime: number
  /** 该房在公共轴上的锚点（TimelineContext.room_snapshots[id].preview_to_common_delta） */
  previewToCommonDelta: number
}

export interface DriftResult {
  /** 是否已漂移 */
  drifted: boolean
  /** 公共轴上的最大差值（秒）。可比房间不足 2 路时为 0 */
  maxSpreadSec: number
  /** 参与比较的房间数 */
  comparedRooms: number
}

/**
 * 比较各房在公共轴上的位置，返回最大离散度。
 *
 * 只看 `Math.abs` 的最大两值之差（离散度），不看与某个"基准"的偏差 ——
 * 漂移是**彼此之间**的错位，选谁当基准不影响结论。
 */
export function detectPreviewDrift(
  positions: Record<string, RoomPreviewPosition | undefined | null>,
  thresholdSec: number = DRIFT_THRESHOLD_SEC,
): DriftResult {
  const commons: number[] = []
  for (const pos of Object.values(positions)) {
    if (!pos) continue
    if (!Number.isFinite(pos.currentTime) || !Number.isFinite(pos.previewToCommonDelta)) continue
    // currentTime 为 0 通常表示播放器还没出画，纳入比较会把"未就绪"误判成漂移
    if (pos.currentTime <= 0) continue
    commons.push(pos.currentTime + pos.previewToCommonDelta)
  }
  if (commons.length < 2) {
    return { drifted: false, maxSpreadSec: 0, comparedRooms: commons.length }
  }
  const spread = Math.max(...commons) - Math.min(...commons)
  return {
    drifted: spread > thresholdSec,
    maxSpreadSec: spread,
    comparedRooms: commons.length,
  }
}
