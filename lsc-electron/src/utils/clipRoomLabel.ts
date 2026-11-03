/**
 * 切片列表里「房间」一栏的可读名称（UI-10）。
 *
 * 旧行为：`clip.room_name || clip.room_id` —— 手动切片路径从不写 `room_name`，
 * 于是列表里显示的是一串截断的 UUID（`fa3c9c42…`）。多房间时完全分不清
 * 哪条切片属于哪一路。
 *
 * 回退顺序（计划 UI-10）：
 *   1. 切片自带的 `room_name`（AI 切片的服务端名称）
 *   2. 主播名 `streamer_name`
 *   3. 直播标题 `stream_title`
 *   4. 「平台 + 房间号」——`platform_name` 与取自 URL 末段的房间号
 *   5. 用户自定义名 `custom_name`
 *   6. 最后才退回短 ID（前 6 位 + 省略号），而不是整串 UUID
 *
 * 直链房间（无平台、无主播名）也能落到第 4 步给出可读名称。
 */
export interface RoomDisplaySource {
  room_name?: string | null
  streamer_name?: string | null
  stream_title?: string | null
  platform_name?: string | null
  custom_name?: string | null
  room_url?: string | null
  room_id?: string | null
}

/** 从直播间 URL 里提取最后一段作为"房间号"。取不到返回空串。 */
export function roomNumberFromUrl(roomUrl: string | null | undefined): string {
  if (!roomUrl) return ''
  try {
    const withoutQuery = roomUrl.split(/[?#]/)[0].replace(/\/+$/, '')
    const parts = withoutQuery.split('/').filter(Boolean)
    // 直播地址常以媒体文件名结尾（.../a/live.m3u8、.../room/987/index.html）：
    // 末段是文件名时不具区分度，往上一层找房间号。
    while (parts.length > 0) {
      const last = parts.pop() as string
      if (!/\.(m3u8|flv|html?|mp4)$/i.test(last)) return last
    }
    return ''
  } catch {
    return ''
  }
}

function tidy(value: string | null | undefined): string {
  return (value ?? '').trim()
}

export function clipRoomLabel(source: RoomDisplaySource): string {
  const direct = tidy(source.room_name)
  if (direct) return direct

  const streamer = tidy(source.streamer_name)
  if (streamer) return streamer

  const title = tidy(source.stream_title)
  if (title) return title

  const platform = tidy(source.platform_name)
  const number = roomNumberFromUrl(source.room_url)
  if (platform && number) return `${platform} ${number}`
  if (number) return number
  if (platform) return platform

  const custom = tidy(source.custom_name)
  if (custom) return custom

  const id = tidy(source.room_id)
  return id ? `${id.slice(0, 6)}…` : ''
}
