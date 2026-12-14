import { useEffect, useRef, useState, type MutableRefObject } from 'react'
import { App } from 'antd'
import { t } from '@/i18n'
import { useAppStore } from '@/store/appStore'

type OnFn = (type: string, handler: (data: any) => void) => () => void
type SendFn = (type: string, data?: any) => boolean

/** 单次添加房间的最大链接数 */
const MAX_ROOM_URLS_PER_ADD = 12

/**
 * 校验超时（毫秒）。后端在该 request_id 上彻底没回音（进程卡死 / WS 假死）时，
 * 输入栏必须自己解锁；否则 loading 永远为 true，用户再也发不出第二个链接。
 */
const VALIDATION_TIMEOUT_MS = 15_000

/** 模块级操作计数器，确保 validate request_id 唯一 */
let _addRoomOpCounter = 0

export type RoomUrlValidationState = {
  status: 'idle' | 'checking' | 'success' | 'error'
  message: string
}

export type RoomUrlValidationResult = {
  valid?: boolean
  url?: string
  normalized_url?: string
  platform_name?: string
  streamer?: string
  is_live?: boolean
  warning?: string
  message?: string
  error?: string
  error_code?: string
}

/** 校验用户输入的直播间链接（支持多行多链接），返回规范化 URL 列表或错误。 */
export function parseRoomUrlsForValidation(raw: string): { urls: string[]; error?: string } {
  const urls = raw.split(/\r?\n/).map(item => item.trim()).filter(Boolean)
  if (urls.length === 0) return { urls: [], error: t('请输入直播间链接') }
  if (urls.length > MAX_ROOM_URLS_PER_ADD) {
    return { urls: [], error: t('一次最多添加 {count} 个直播间', { count: MAX_ROOM_URLS_PER_ADD }) }
  }

  const seen = new Set<string>()
  const normalizedUrls: string[] = []
  for (const line of urls) {
    if (line.length > 2048) return { urls: [], error: t('直播间链接过长') }
    let url = line
    if (/\s/.test(url)) {
      // 智能提取：用户从 App 复制的文案中往往嵌入了完整 http/https 链接
      const match = url.match(/https?:\/\/[^\s"'<>]+/i)
      if (match) {
        url = match[0]
      } else {
        return { urls: [], error: t('每行只能填写一个完整链接，链接中不能包含空格') }
      }
    }
    let parsed: URL
    try {
      parsed = new URL(url)
    } catch {
      return { urls: [], error: t('链接格式无效：{url}', { url }) }
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return { urls: [], error: t('仅支持 http:// 或 https:// 直播间链接') }
    }
    if (!parsed.hostname || parsed.username || parsed.password) {
      return { urls: [], error: t('链接缺少有效域名或包含不安全的登录信息：{url}', { url }) }
    }
    const duplicateKey = `${parsed.protocol}//${parsed.host}${parsed.pathname.replace(/\/+$/, '')}${parsed.search}`.toLowerCase()
    if (seen.has(duplicateKey)) {
      return { urls: [], error: t('输入中存在重复链接：{url}', { url }) }
    }
    seen.add(duplicateKey)
    normalizedUrls.push(url)
  }
  return { urls: normalizedUrls }
}

/**
 * 添加房间流程（从 Workbench 拆出，降低巨型组件体积）。
 *
 * 职责：直播间链接输入态、批量校验、逐条 add_room 提交与结果汇总。
 *
 * @param pendingRoomSavesRef 由 Workbench 持有并共享的房间变更计数（rooms_updated /
 *        useRoomActions 也会读写），本 hook 在 add_room 成功入队时递增、失败时递减。
 */
export function useAddRoom(opts: {
  on: OnFn
  send: SendFn
  pendingRoomSavesRef: MutableRefObject<number>
}) {
  const { on, send, pendingRoomSavesRef } = opts
  // context 版 message：跟随 ConfigProvider 主题，暗色界面不再弹浅色气泡
  const { message } = App.useApp()

  const [url, setUrl] = useState('')
  const [loading, setLoading] = useState(false)
  const [roomUrlValidation, setRoomUrlValidation] = useState<RoomUrlValidationState>({
    status: 'idle',
    message: '',
  })

  const pendingAddCountRef = useRef(0)
  const pendingAddUrlRef = useRef('')
  const pendingAddHadErrorRef = useRef(false)
  const pendingValidationRequestRef = useRef('')
  const validationTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  /** 清掉校验超时定时器（收到响应 / 被新请求覆盖 / 卸载时都要清） */
  const clearValidationTimer = () => {
    if (validationTimerRef.current) {
      clearTimeout(validationTimerRef.current)
      validationTimerRef.current = null
    }
  }

  useEffect(() => {
    const unsubs: (() => void)[] = []

    unsubs.push(on('validate_room_urls_response', (data: {
      success?: boolean
      valid?: boolean
      results?: RoomUrlValidationResult[]
      error?: string
      request_id?: string
    }) => {
      if (data?.request_id && data.request_id !== pendingValidationRequestRef.current) return
      pendingValidationRequestRef.current = ''
      clearValidationTimer()

      const results = Array.isArray(data?.results) ? data.results : []
      const invalidResults = results.filter(result => !result.valid)
      if (!data?.valid || invalidResults.length > 0 || results.length === 0) {
        const detail = invalidResults
          .slice(0, 2)
          .map(result => `${result.url || t('输入内容')}：${result.error || t('无法识别')}`)
          .join('；')
        const error = detail || data?.error || t('直播间链接未通过验证')
        setLoading(false)
        setRoomUrlValidation({ status: 'error', message: error })
        message.error(error)
        return
      }

      const normalizedUrls = results.map(result => result.normalized_url || result.url || '').filter(Boolean)
      if (normalizedUrls.length !== results.length) {
        const error = t('验证结果缺少有效链接，请重新输入后再试')
        setLoading(false)
        setRoomUrlValidation({ status: 'error', message: error })
        message.error(error)
        return
      }

      const firstResult = results[0]
      const validatedMessage = results.length === 1
        ? (firstResult.warning || `${firstResult.message || t('链接验证通过')}${firstResult.streamer ? `：${firstResult.streamer}` : ''}`)
        : t('{count} 个直播间链接均已验证通过，正在添加', { count: results.length })
      setRoomUrlValidation({ status: 'success', message: validatedMessage })

      pendingAddCountRef.current = normalizedUrls.length
      pendingAddHadErrorRef.current = false
      normalizedUrls.forEach(validatedUrl => {
        const sent = send('add_room', { url: validatedUrl })
        if (sent) {
          pendingRoomSavesRef.current += 1
        } else {
          pendingAddHadErrorRef.current = true
          pendingAddCountRef.current -= 1
        }
      })
      if (pendingAddCountRef.current === 0) {
        setLoading(false)
        setRoomUrlValidation({ status: 'error', message: t('后端未连接，已取消添加') })
      }
    }))

    unsubs.push(on('add_room_response', (data: { success?: boolean; error?: string; room_id?: string }) => {
      const failed = data?.success === false || !!data?.error
      if (failed) {
        pendingAddHadErrorRef.current = true
        if (pendingRoomSavesRef.current > 0) {
          pendingRoomSavesRef.current -= 1
        }
        message.error(data.error || t('添加房间失败'))
      }

      if (pendingAddCountRef.current > 0) {
        pendingAddCountRef.current -= 1
        if (pendingAddCountRef.current === 0) {
          setLoading(false)
          if (pendingAddHadErrorRef.current) {
            setUrl(pendingAddUrlRef.current)
            setRoomUrlValidation({
              status: 'error',
              message: t('链接验证已通过，但部分房间添加失败，请根据提示重试'),
            })
          } else {
            setUrl('')
            setRoomUrlValidation({ status: 'success', message: t('链接有效，直播间已添加') })
          }
          pendingAddUrlRef.current = ''
        }
      } else {
        setLoading(false)
        if (failed && pendingAddUrlRef.current) {
          setUrl(pendingAddUrlRef.current)
        }
        pendingAddUrlRef.current = ''
      }
    }))

    unsubs.push(on('remove_room_response', (data: { error?: string }) => {
      if (data?.error && pendingRoomSavesRef.current > 0) {
        pendingRoomSavesRef.current -= 1
      }
    }))

    return () => {
      clearValidationTimer()
      unsubs.forEach(u => u())
    }
  }, [on, send, pendingRoomSavesRef])

  const handleAddRoom = async () => {
    if (loading) return
    const input = url.trim()
    const parsed = parseRoomUrlsForValidation(input)
    if (parsed.error) {
      setRoomUrlValidation({ status: 'error', message: parsed.error })
      message.warning(parsed.error)
      return
    }

    const currentRooms = useAppStore.getState().rooms
    const existingNorm = new Set(
      currentRooms.map(r => (r.room_url || '').trim().replace(/\/+$/, '').toLowerCase())
    )
    const duplicateExisting = parsed.urls.find(u => {
      const norm = u.trim().replace(/\/+$/, '').toLowerCase()
      return existingNorm.has(norm)
    })
    if (duplicateExisting) {
      const err = t('该直播间已在列表中，无需重复添加')
      setRoomUrlValidation({ status: 'error', message: err })
      message.warning(err)
      return
    }

    const requestId = `validate-room-${Date.now()}-${++_addRoomOpCounter}`
    pendingValidationRequestRef.current = requestId
    pendingAddUrlRef.current = input
    pendingAddHadErrorRef.current = false
    pendingAddCountRef.current = 0
    setLoading(true)
    setRoomUrlValidation({
      status: 'checking',
      message: parsed.urls.length > 1
        ? t('正在验证 {count} 个直播间链接…', { count: parsed.urls.length })
        : t('正在连接平台验证直播间链接…'),
    })
    const sent = send('validate_room_urls', {
      urls: parsed.urls,
      request_id: requestId,
    })
    if (!sent) {
      pendingValidationRequestRef.current = ''
      setLoading(false)
      setRoomUrlValidation({ status: 'error', message: t('后端未连接，无法验证直播间链接') })
      return
    }
    // 发送成功不等于一定会有回音：定时器是输入栏的逃生锁。
    clearValidationTimer()
    validationTimerRef.current = setTimeout(() => {
      validationTimerRef.current = null
      pendingValidationRequestRef.current = ''
      pendingAddUrlRef.current = ''
      pendingAddCountRef.current = 0
      setLoading(false)
      const timeoutError = t('验证超时，请检查连接后重试')
      setRoomUrlValidation({ status: 'error', message: timeoutError })
      message.error(timeoutError)
    }, VALIDATION_TIMEOUT_MS)
  }

  return {
    url,
    setUrl,
    loading,
    roomUrlValidation,
    setRoomUrlValidation,
    handleAddRoom,
  }
}
