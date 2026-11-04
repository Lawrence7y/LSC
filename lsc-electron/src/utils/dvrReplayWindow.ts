import type { DvrReplayWindow } from '@/components/Timeline'
import type { RoomSession, TimelineContext } from '@/types'
import { computeDvrLeftEdge } from './timelineWindow'
import { isNoDvrPreviewMode } from './timelineCoords'
import { normalizeReplayBufferSeconds } from './replaySettings'

/**
 * DVR 回放窗口（时间线紫标）的构造（MNT-03 从 `Workbench` 抽出）。
 *
 * ## 口径（CLAUDE.md §8.9，2026-09-15 真机排查后定稿）
 *
 * 紫标过去画在「liveEdge − 用户配置时长」上，但用户量的是「标签到右沿的
 * 距离」—— 两者在缓冲深度不足或配额缩容时能差出一个数量级（实测设置 300s、
 * 真实缓冲 157s、标签到右沿 190s），而 tooltip 却承诺"右侧可立即回放"。
 *
 * 现在：
 * - `start`（紫标/标签）= **真实连续缓冲起点** —— 「此处起可立即回放」为真；
 * - `configuredStart` = `liveEdge − 用户配置时长` —— 设置承诺窗口，另画淡虚线；
 * - `availableSeconds` = 真实缓冲深度；`configuredSeconds` / `effectiveSeconds`
 *   来自播放器（含配额缩容），供 UI 说清"设置 5 分钟为什么只有 2 分钟"。
 *
 * ## 为什么选中逻辑要单独抽
 *
 * `resolveDvrSourceRoomId` 有 5 级候选（参考房 → 单选 → 多选 → 全部房间）且
 * 每级都要过滤"没有预览 / 回看中 / 已降级 / phase 不是 streaming / 没缓冲"。
 * 这段此前只能靠肉眼看紫标出不出来验证。
 */

export interface RoomBufferedRange {
  start: number
  end: number
}

export interface RoomReplayBufferStatus {
  configuredSeconds: number
  effectiveSeconds: number
  degraded: boolean
}

/** 播放器侧的回放缓冲现状；没有该房间/播放器时为 null。 */
export type BufferedRangeReader = (roomId: string) => RoomBufferedRange | null
export type ReplayStatusReader = (roomId: string) => RoomReplayBufferStatus | null

/** 从 `window.__msePlayers` 读缓冲区间（浏览器/Electron 环境）。 */
export function readRoomBufferedRange(roomId: string): RoomBufferedRange | null {
  const entry = (globalThis as any).__msePlayers?.[roomId]
  return entry?.player?.getBufferedRange?.() ?? null
}

/**
 * 播放器侧的回放缓冲现状（设置值 / 实际保留量 / 是否被配额缩容）。
 *
 * 时间线标签必须能如实回答"为什么设置 5 分钟却只有 2 分钟可回放"：
 * 前者是用户设置，后者受 MSE 连续缓冲深度与 QuotaExceeded 缩容共同影响。
 */
export function readRoomReplayBufferStatus(roomId: string): RoomReplayBufferStatus | null {
  const entry = (globalThis as any).__msePlayers?.[roomId]
  return entry?.player?.getReplayBufferStatus?.() ?? null
}

/** 这些 phase 下即使有缓冲也不画紫标（流还没进入稳定播放）。 */
const NON_DVR_PHASES = new Set(['error', 'idle', 'refreshing_url', 'probing'])

export interface DvrSourceCandidate {
  room_id: string
  preview_enabled?: boolean
  preview_phase?: string
  preview_mode?: string
}

/**
 * 选出 DVR 紫标的来源房间：优先参考房，否则选中列表里第一个**有缓冲**的预览房。
 *
 * 逐级过滤，任一条不满足就换下一个候选：
 * - 必须 `preview_enabled`；
 * - 不能是 `recording_review` / `degraded`（那两种模式没有直播 DVR 窗口）；
 * - phase 不能是 error/idle/refreshing_url/probing；
 * - **必须真的读到缓冲**（`readBufferedRange` 非空）。
 *
 * 最后一条是关键：`preview_phase` 可能被 `rooms_updated` 整表替换冲掉，
 * 所以以"有没有缓冲"为准，而不是只信 phase。
 */
export function resolveDvrSourceRoomId(
  referenceRoomId: string | null,
  selectedRoomId: string | null,
  selectedRoomIds: Iterable<string>,
  rooms: readonly DvrSourceCandidate[],
  readBufferedRange: BufferedRangeReader = readRoomBufferedRange,
): string | null {
  const candidates = [
    referenceRoomId,
    selectedRoomId,
    ...selectedRoomIds,
    ...rooms.map(r => r.room_id),
  ].filter(Boolean) as string[]

  const seen = new Set<string>()
  for (const rid of candidates) {
    if (seen.has(rid)) continue
    seen.add(rid)
    const room = rooms.find(r => r.room_id === rid)
    if (!room?.preview_enabled) continue
    if (isNoDvrPreviewMode(room.preview_mode)) continue
    if (NON_DVR_PHASES.has(String(room.preview_phase ?? ''))) continue
    if (readBufferedRange(rid)) return rid
  }
  return null
}

export interface BuildDvrReplayWindowInput {
  referenceRoomId: string | null
  selectedRoomId: string | null
  selectedRoomIds: Iterable<string>
  rooms: readonly (RoomSession & DvrSourceCandidate)[]
  commonMode: boolean
  timelineContext: TimelineContext | null
  /** 用户设置的回放时长（秒，未归一化）。 */
  timelineReplaySeconds: unknown
  /** 预览轴 → 公共轴；房间不在快照里时应抛错。 */
  previewToCommon: (ctx: TimelineContext, roomId: string, previewSec: number) => number
  readBufferedRange?: BufferedRangeReader
  readReplayStatus?: ReplayStatusReader
}

/**
 * 构造 DVR 回放窗口；不该显示时返回 `null`。
 *
 * 对齐（`commonMode`）下要把起止点换算到公共轴，但换算失败时**回退 preview 轴**
 * 而不是返回 null —— 否则对齐快照瞬时不可用会让紫标整段消失。
 */
export function buildDvrReplayWindow({
  referenceRoomId,
  selectedRoomId,
  selectedRoomIds,
  rooms,
  commonMode,
  timelineContext,
  timelineReplaySeconds,
  previewToCommon,
  readBufferedRange = readRoomBufferedRange,
  readReplayStatus = readRoomReplayBufferStatus,
}: BuildDvrReplayWindowInput): DvrReplayWindow | null {
  const rid = resolveDvrSourceRoomId(
    referenceRoomId, selectedRoomId, selectedRoomIds, rooms, readBufferedRange,
  )
  if (!rid) return null

  const room = rooms.find(r => r.room_id === rid)
  if (isNoDvrPreviewMode(room?.preview_mode)) return null
  if (!room?.preview_enabled) return null
  if (NON_DVR_PHASES.has(String(room.preview_phase ?? ''))) return null

  const buf = readBufferedRange(rid)
  if (!buf) return null

  const configuredSeconds = normalizeReplayBufferSeconds(timelineReplaySeconds)
  const status = readReplayStatus(rid)
  const effectiveSeconds = status?.effectiveSeconds ?? configuredSeconds
  const degraded = status?.degraded ?? false
  const availableSeconds = Math.max(0, buf.end - buf.start)

  // 关闭回放档位（0）时不画"设置窗口"参考线（没有承诺可参照），只如实显示当前缓冲
  const configuredStart = configuredSeconds > 0
    ? computeDvrLeftEdge(buf.end, configuredSeconds)
    : null

  const window: DvrReplayWindow = {
    start: Math.max(0, buf.start),
    configuredStart,
    availableSeconds,
    configuredSeconds,
    effectiveSeconds,
    degraded,
  }

  if (commonMode && timelineContext?.room_snapshots?.[rid]) {
    try {
      return {
        ...window,
        start: previewToCommon(timelineContext, rid, window.start),
        configuredStart: configuredStart == null
          ? null
          : previewToCommon(timelineContext, rid, configuredStart),
      }
    } catch {
      // 对齐快照瞬时不可用时回退 preview 轴，避免紫标整段消失
      return window
    }
  }
  return window
}
