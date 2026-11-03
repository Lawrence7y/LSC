import type { ClipSegment, TimelineHighlightBand, TimelineContext } from '@/types'

/**
 * 时间线高光色带的构造（MNT-03 从 `Workbench` 抽出）。
 *
 * 这段逻辑此前只能靠"打开工作台看时间线上有没有色带"验证，而它其实有
 * 三条**会在用户侧表现为"时间线回放不能用"的判据**：
 *
 * 1. 只画 AI 高光（手打切片有自己的渲染路径）；
 * 2. **无公共轴时不画**：AI 切片的 `start/end` 是录制轴秒数，而当前预览轴
 *    是 MSE 的任意基座 —— 画上去点击必然 seek 出缓冲；
 * 3. 有 `common_start` 就直接用；没有才做 `recording → common` 换算，
 *    换算失败（房间不在快照里）**跳过该条**而不是塞 0。
 *
 * 精度推断也在这里：`audio_pending` = 音频粗定位（橙色虚线），
 * 其余 = OCR 精确定位（实色）。改错会让用户以为粗定位是精确边界。
 */
export interface BuildTimelineHighlightsInput {
  clips: readonly ClipSegment[]
  /** 是否处于「公共轴」模式（已对齐且有 timelineContext）。 */
  commonMode: boolean
  timelineContext: TimelineContext | null
  /** 录制轴秒 → 公共轴秒；房间不在快照里时应抛错或返回 undefined。 */
  recordingToCommon: (ctx: TimelineContext, roomId: string, recordingSec: number) => number
}

export function buildTimelineHighlights({
  clips,
  commonMode,
  timelineContext,
  recordingToCommon,
}: BuildTimelineHighlightsInput): TimelineHighlightBand[] {
  const out: TimelineHighlightBand[] = []
  for (const c of clips) {
    if (!c.is_ai_highlight) continue
    // 无公共轴（失效/未对齐）时 AI 切片不显示：其坐标（录制秒/旧公共轴）与
    // 当前预览轴错位，点击回放必然 seek 出缓冲 → "时间线回放不能用"。
    if (!commonMode || !timelineContext) continue

    let start = c.common_start ?? c.start
    let end = c.common_end ?? c.end
    if (c.room_id && c.common_start == null) {
      try {
        // AI 切片的 start/end 是录制文件时间轴（recording）
        start = recordingToCommon(timelineContext, c.room_id, c.start)
        end = recordingToCommon(timelineContext, c.room_id, c.end)
      } catch {
        // 换算不出来就整条跳过：塞 0 会在时间线最左端画一条假色带
        continue
      }
    }
    if (!Number.isFinite(start) || !Number.isFinite(end)) continue

    // 推断边界精度：audio_pending 为音频粗定位，其余为 OCR 精确定位
    const precision: TimelineHighlightBand['boundary_precision'] =
      c.confirm_status === 'audio_pending' ? 'audio_approximate' : 'ocr_exact'
    out.push({
      id: c.clip_id || `${c.room_id}-${start}`,
      start,
      end,
      reason: c.highlight_reason,
      score: c.highlight_score,
      label: c.label,
      confirm_status: c.confirm_status,
      boundary_precision: precision,
      room_id: c.room_id || undefined,
    })
  }
  return out
}
