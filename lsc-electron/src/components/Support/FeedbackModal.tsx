import { useState, useEffect, useRef, useCallback, useMemo, useSyncExternalStore } from 'react'
import { Modal, Button, Input, Select, Checkbox, App, Tabs, Tag, Spin } from 'antd'
import {
  UploadOutlined,
  DeleteOutlined,
  ReloadOutlined,
  CheckCircleOutlined,
  PictureOutlined,
} from '@ant-design/icons'
import { useI18n } from '@/i18n'
import {
  feedbackStatusLabelKey,
  fileToScreenshot,
  friendlyBridgeError,
  getSupportApi,
  MAX_SCREENSHOTS,
  type FeedbackItem,
  type ScreenshotAttachment,
  type SupportInfo,
} from '@/services/supportService'
import { supportPrefsStore, hasUnseenFeedbackProgress } from '@/services/supportPrefs'
import { feedbackMark } from '@/services/supportPrefs'
import { OPEN_FEEDBACK_EVENT, openSettingsSection, type FeedbackModalPrefill } from '@/services/supportUiBus'

type TabKey = 'submit' | 'mine'

const CATEGORIES = [
  { value: 'connection', labelKey: '连接与解析' },
  { value: 'recording', labelKey: '录制与文件' },
  { value: 'export', labelKey: '切片与导出' },
  { value: 'preview', labelKey: '预览与播放' },
  { value: 'analysis', labelKey: 'AI 分析与对齐' },
  { value: 'other', labelKey: '其他问题' },
]

const SUGGESTION_CATEGORIES = [
  { value: 'feature', labelKey: '新功能建议' },
  { value: 'experience', labelKey: '交互体验' },
  { value: 'performance', labelKey: '性能优化' },
]

function statusColor(status: string): string {
  switch (status) {
    case 'resolved': return 'var(--state-success)'
    case 'accepted':
    case 'processing': return 'var(--brand-500)'
    case 'closed': return 'var(--text-tertiary)'
    default: return 'var(--state-warning)'
  }
}

export default function FeedbackModal({
  open: controlledOpen,
  onOpenChange,
}: {
  open?: boolean
  onOpenChange?: (open: boolean) => void
} = {}) {
  const { t } = useI18n()
  const { message } = App.useApp()
  const [internalOpen, setInternalOpen] = useState(false)
  const open = controlledOpen !== undefined ? controlledOpen : internalOpen
  const setOpen = useCallback((next: boolean) => {
    setInternalOpen(next)
    onOpenChange?.(next)
  }, [onOpenChange])

  const [tab, setTab] = useState<TabKey>('submit')
  const [kind, setKind] = useState<'bug' | 'suggestion' | 'other'>('bug')
  const [category, setCategory] = useState<string | undefined>(undefined)
  const [description, setDescription] = useState('')
  const [contact, setContact] = useState('')
  const [screenshots, setScreenshots] = useState<ScreenshotAttachment[]>([])
  const [includeLogs, setIncludeLogs] = useState(false)
  const [logPreview, setLogPreview] = useState<string | null>(null)
  const [logLoading, setLogLoading] = useState(false)
  const latestLogReqRef = useRef(0)
  const shotEpochRef = useRef(0)
  const prevOpenRef = useRef(false)
  const formEpochRef = useRef(0)
  const [showLogText, setShowLogText] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const [receiptId, setReceiptId] = useState<string | null>(null)
  const [supportInfo, setSupportInfo] = useState<SupportInfo | null>(null)
  const [infoLoaded, setInfoLoaded] = useState(false)
  const [pasteHint, setPasteHint] = useState(false)

  const [feedbackList, setFeedbackList] = useState<FeedbackItem[]>([])
  const [listLoading, setListLoading] = useState(false)
  const [listError, setListError] = useState('')

  const fileInputRef = useRef<HTMLInputElement>(null)
  const inFlightRef = useRef(false)
  const prefsSnapshot = useSyncExternalStore(supportPrefsStore.subscribe, supportPrefsStore.getSnapshot)
  const readMarks = prefsSnapshot.state.readFeedbackMarks

  // 顶栏未读圆点与弹窗共享同一份反馈清单（顶栏本地读取后写入 store，弹窗直接派生）
  useEffect(() => {
    if (!open) return
    setFeedbackList(prefsSnapshot.state.feedbackItems)
  }, [open, prefsSnapshot.state.feedbackItems])
  const api = getSupportApi()
  const configured = Boolean(api && supportInfo?.configured)

  useEffect(() => {
    let alive = true
    if (!api) {
      setSupportInfo(null)
      setInfoLoaded(true)
      return
    }
    api.getInfo()
      .then((info) => { if (alive) { setSupportInfo(info); setInfoLoaded(true) } })
      .catch(() => { if (alive) { setSupportInfo(null); setInfoLoaded(true) } })
    return () => { alive = false }
  }, [api, open])

  const loadList = useCallback(async (refresh: boolean) => {
    const sapi = getSupportApi()
    if (!sapi) {
      setListError(t('当前环境不支持在线反馈，请使用导出诊断包联系支持'))
      return
    }
    if (refresh) {
      setListLoading(true)
      setListError('')
    }
    try {
      const list = await sapi.listFeedback(refresh)
      const safeList = Array.isArray(list) ? list : []
      // 与顶栏共享同一份数据；手动刷新绝不自动把所有条目标为已读
      supportPrefsStore.setFeedbackItems(safeList)
      setListError('')
    } catch (err) {
      setListError(friendlyBridgeError(err, t('获取我的反馈失败，请稍后重试')))
    } finally {
      if (refresh) setListLoading(false)
    }
  }, [t])


  const clearDraftAttachments = useCallback(() => {
    shotEpochRef.current += 1
    latestLogReqRef.current += 1
    setScreenshots([])
    setIncludeLogs(false)
    setLogPreview(null)
    setShowLogText(false)
    setLogLoading(false)
    setPasteHint(false)
  }, [])

  const applyPrefill = useCallback((detail?: FeedbackModalPrefill) => {
    const targetTab: TabKey = detail?.tab || 'submit'
    // 每次显式打开/预填时重置旧回执、错误、日志勾选与残留截图，避免跨入口上下文污染
    formEpochRef.current += 1
    clearDraftAttachments()
    setReceiptId(null)
    setSubmitError('')
    setTab(targetTab)
    if (!detail || targetTab === 'mine') return
    if (detail.kind) {
      setKind(detail.kind)
      setCategory(detail.kind === 'bug' ? 'connection' : detail.kind === 'suggestion' ? 'feature' : 'other')
    } else {
      setCategory(undefined)
    }
    if (detail.category !== undefined) setCategory(detail.category)
    if (detail.description !== undefined) setDescription(detail.description.slice(0, 2000))
  }, [clearDraftAttachments])

  // 每次从关闭变为打开时清掉上次成功回执/失败提示（保留未提交草稿仅在用户主动关闭重开且无新预填时无妨；
  // 按任务要求「关闭重开仍有旧回执」需清除，所以关闭再打开一律清理回执与残留附件）
  useEffect(() => {
    if (open && !prevOpenRef.current) {
      setReceiptId(null)
      setSubmitError('')
      clearDraftAttachments()
      void loadList(false)
    }
    prevOpenRef.current = open
    if (!open) {
      // 关闭时使尚未完成的截图解码结果失效
      shotEpochRef.current += 1
      latestLogReqRef.current += 1
      setLogLoading(false)
    }
  }, [open, clearDraftAttachments, loadList])

  useEffect(() => {
    const handler = (ev: Event) => {
      const detail = (ev as CustomEvent<FeedbackModalPrefill>).detail
      setOpen(true)
      applyPrefill(detail)
    }
    window.addEventListener(OPEN_FEEDBACK_EVENT, handler)
    return () => window.removeEventListener(OPEN_FEEDBACK_EVENT, handler)
  }, [setOpen, applyPrefill])

  // 弹窗开启期间拦截键盘事件冒泡到 window 上的录制/工作台快捷键监听器。
  // 在 document 冒泡阶段阻止（早于 window 监听器执行），不阻断 Escape 以免 Modal 无法关闭。
  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') return
      e.stopPropagation()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [open])

  const addFiles = useCallback(async (files: File[]) => {
    if (!files.length) return
    const epoch = shotEpochRef.current
    const formEpoch = formEpochRef.current
    const remaining = MAX_SCREENSHOTS - screenshots.length
    if (remaining <= 0) {
      message.warning(t('最多上传 {count} 张截图', { count: MAX_SCREENSHOTS }))
      return
    }
    const accepted = files.slice(0, remaining)
    for (const f of accepted) {
      try {
        const shot = await fileToScreenshot(f)
        // 若期间切换类型、关闭弹窗、预填新上下文或提交成功，丢弃过期解码结果
        if (epoch !== shotEpochRef.current || formEpoch !== formEpochRef.current) return
        setScreenshots((prev) => prev.length < MAX_SCREENSHOTS ? [...prev, shot] : prev)
      } catch (err) {
        if (epoch !== shotEpochRef.current || formEpoch !== formEpochRef.current) return
        const code = err instanceof Error ? err.message : ''
        if (code === 'image_too_large') {
          message.error(t('单张截图不能超过 2MB'))
        } else if (code === 'unsupported_image_type') {
          message.error(t('仅支持 PNG 或 JPG 格式截图'))
        } else {
          message.error(t('截图读取失败，请重试'))
        }
      }
    }
  }, [screenshots.length, message, t])

  // 支持 Ctrl+V 粘贴截图（仅当剪贴板确实包含图片时拦截，不影响文本粘贴）
  useEffect(() => {
    if (!open || tab !== 'submit') return
    const onPaste = (e: ClipboardEvent) => {
      const items = e.clipboardData?.items
      if (!items) return
      const files: File[] = []
      for (let i = 0; i < items.length; i++) {
        const item = items[i]
        if (item.kind === 'file' && item.type.startsWith('image/')) {
          const f = item.getAsFile()
          if (f) files.push(f)
        }
      }
      if (files.length > 0) {
        e.preventDefault()
        e.stopPropagation()
        setPasteHint(true)
        void addFiles(files)
      }
    }
    window.addEventListener('paste', onPaste, true)
    return () => window.removeEventListener('paste', onPaste, true)
  }, [open, tab, addFiles])

  // 勾选日志：本地预览、取消勾选移除已缓存内容
  const handleIncludeLogsChange = async (checked: boolean) => {
    const reqId = latestLogReqRef.current + 1
    latestLogReqRef.current = reqId
    setIncludeLogs(checked)
    if (!checked) {
      setLogPreview(null)
      setShowLogText(false)
      setLogLoading(false)
      return
    }
    const sapi = getSupportApi()
    if (!sapi) {
      setIncludeLogs(false)
      message.warning(t('当前环境不支持读取本地日志'))
      return
    }
    setLogLoading(true)
    try {
      const text = await sapi.previewLogs()
      // 若期间取消勾选、换类型或重新勾选，丢弃过期异步结果
      if (reqId !== latestLogReqRef.current) return
      setLogPreview(text)
      setShowLogText(true)
    } catch (err) {
      if (reqId !== latestLogReqRef.current) return
      setIncludeLogs(false)
      setLogPreview(null)
      message.error(friendlyBridgeError(err, t('读取日志预览失败，未附加日志')))
    } finally {
      if (reqId === latestLogReqRef.current) setLogLoading(false)
    }
  }

  const handleKindChange = (next: 'bug' | 'suggestion' | 'other') => {
    if (submitting) return
    setKind(next)
    setCategory(undefined)
    setReceiptId(null)
    // 切换反馈类型时清空已选附件与日志勾选并使在途截图解码失效
    formEpochRef.current += 1
    clearDraftAttachments()
  }

  const canSubmit = useMemo(() => {
    const len = description.trim().length
    return Boolean(configured) && len >= 1 && len <= 2000 && !submitting && !logLoading
  }, [configured, description, submitting, logLoading])

  const handleSubmit = async () => {
    if (inFlightRef.current || submitting || logLoading) return
    if (includeLogs && logPreview === null) {
      setSubmitError(t('日志预览尚未完成，请等待预览生成或先取消勾选日志后再提交'))
      return
    }
    if (!configured) {
      setSubmitError(t('反馈服务暂未配置或未连接桌面端，暂时无法提交；你仍可导出诊断包反馈问题'))
      return
    }
    const trimmed = description.trim()
    if (!trimmed || trimmed.length > 2000) {
      setSubmitError(t('请填写 1–2000 字的问题或建议描述'))
      return
    }
    const sapi = getSupportApi()!
    inFlightRef.current = true
    setSubmitting(true)
    setSubmitError('')
    try {
      // logs：预览已完成（含空日志 ''）则附带同一份预览文本；空日志不附加 logs 字段并给本地提示
      const logsToSend = includeLogs && logPreview ? logPreview : undefined
      const res = await sapi.submitFeedback({
        kind,
        category: category || undefined,
        description: trimmed,
        contact: contact.trim() ? contact.trim().slice(0, 120) : undefined,
        ...(logsToSend !== undefined ? { logs: logsToSend } : {}),
        ...(screenshots.length > 0 ? { screenshots: screenshots.map((s) => s.dataUrl) } : {}),
      })
      setReceiptId(res?.id || '')
      setDescription('')
      setContact('')
      setScreenshots([])
      formEpochRef.current += 1
      clearDraftAttachments()
      setCategory(undefined)
      setSubmitError('')
      if (includeLogs && logPreview === '') {
        message.info(t('本地日志为空，本次仅提交了文字与所选截图'))
      }
      message.success(t('反馈已提交，感谢你的帮助'))
      // 只读取本地回执列表（refresh=false），绝不把刚提交的回执标为新回复红点
      void loadList(false)
    } catch (err) {
      // 失败保留全部表单内容以便重试
      setSubmitError(friendlyBridgeError(err, t('提交失败，请检查网络后重试（已填写内容已保留）')))
    } finally {
      inFlightRef.current = false
      setSubmitting(false)
    }
  }

  const handleManualRefreshList = async () => {
    await loadList(true)
  }

  const markAllRead = () => {
    supportPrefsStore.markFeedbackRead(feedbackList.map((it) => ({ id: it.id, mark: feedbackMark(it) })))
    message.success(t('已全部标为已读'))
  }

  const unreadCount = useMemo(() => {
    return feedbackList.filter((it) => hasUnseenFeedbackProgress(it, readMarks)).length
  }, [feedbackList, readMarks])

  const kindOptions = [
    { value: 'bug' as const, label: t('遇到问题') },
    { value: 'suggestion' as const, label: t('建议') },
    { value: 'other' as const, label: t('其他') },
  ]

  const activeCategories = kind === 'bug'
    ? CATEGORIES.map((c) => ({ value: c.value, label: t(c.labelKey) }))
    : kind === 'suggestion'
      ? SUGGESTION_CATEGORIES.map((c) => ({ value: c.value, label: t(c.labelKey) }))
      : [{ value: 'other', label: t('其他') }]

  const tabItems = [
    {
      key: 'submit',
      label: t('提交反馈'),
      children: (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {receiptId !== null && (
            <div
              role="status"
              style={{
                display: 'flex', alignItems: 'flex-start', gap: 10, padding: '10px 12px',
                borderRadius: 'var(--radius-xs)', border: '1px solid rgba(52, 199, 89, 0.4)',
                background: 'rgba(52, 199, 89, 0.08)', color: 'var(--text-primary)', fontSize: 12,
              }}
            >
              <CheckCircleOutlined style={{ color: 'var(--state-success)', marginTop: 2 }} />
              <div style={{ flex: 1 }}>
                <div style={{ fontWeight: 600 }}>{t('反馈已提交成功')}</div>
                {receiptId && <div style={{ fontSize: 11, color: 'var(--text-secondary)', marginTop: 2 }}>{t('回执编号：{id}', { id: receiptId })}</div>}
                <Button
                  size="small"
                  type="link"
                  style={{ padding: 0, height: 'auto', marginTop: 4, fontSize: 12 }}
                  onClick={() => { setReceiptId(null); setTab('mine'); void loadList(false) }}
                >
                  {t('查看我的反馈')}
                </Button>
              </div>
            </div>
          )}

          {!configured && infoLoaded && (
            <div
              role="alert"
              style={{
                padding: '9px 12px', borderRadius: 'var(--radius-xs)', fontSize: 12, lineHeight: 1.5,
                border: '1px solid rgba(255, 159, 10, 0.4)', background: 'rgba(255, 159, 10, 0.1)',
                color: 'var(--text-primary)',
              }}
            >
              {api
                ? t('反馈服务地址尚未配置，在线提交暂不可用。你可以先在本地导出诊断包，稍后配置完成后再提交。')
                : t('当前未连接桌面支持服务（浏览器预览或旧版主进程），在线反馈不可用；可在「设置 → 关于与更新」导出诊断包。')}
            </div>
          )}

          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-primary)', marginBottom: 6 }}>{t('反馈类型')}</div>
            <div style={{ display: 'flex', gap: 8 }}>
              {kindOptions.map((opt) => {
                const active = kind === opt.value
                return (
                  <button
                    key={opt.value}
                    type="button"
                    className={`support-kind-btn${active ? ' is-active' : ''}`}
                    onClick={() => handleKindChange(opt.value)}
                    style={{
                      flex: 1, height: 32, borderRadius: 'var(--radius-xs)', cursor: 'pointer',
                      fontSize: 12, fontWeight: 500,
                      border: active ? '1px solid var(--brand-500)' : '1px solid var(--border-default)',
                      background: active ? 'rgba(49, 179, 174, 0.14)' : 'var(--bg-secondary)',
                      color: active ? 'var(--brand-400)' : 'var(--text-secondary)',
                    }}
                  >
                    {opt.label}
                  </button>
                )
              })}
            </div>
          </div>

          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-primary)', marginBottom: 6 }}>
              {t('问题分类')} <span style={{ color: 'var(--text-tertiary)', fontWeight: 400 }}>{t('（选填）')}</span>
            </div>
            <Select
              aria-label={t('问题分类')}
              placeholder={t('选择问题分类（可选）')}
              style={{ width: '100%' }}
              value={category}
              onChange={setCategory}
              allowClear
              options={activeCategories}
            />
          </div>

          <div>
            <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6 }}>
              <span style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-primary)' }}>{t('详细描述')}</span>
              <span style={{ fontSize: 11, color: description.length > 2000 ? 'var(--state-error)' : 'var(--text-tertiary)' }}>
                {description.length}/2000
              </span>
            </div>
            <Input.TextArea
              aria-label={t('详细描述')}
              value={description}
              onChange={(e) => { setDescription(e.target.value); setReceiptId(null) }}
              placeholder={t('请描述发生了什么、期望的表现以及复现步骤…（也可直接 Ctrl+V 粘贴截图）')}
              autoSize={{ minRows: 3, maxRows: 7 }}
              maxLength={2200}
              style={{ fontSize: 13 }}
            />
          </div>

          <div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
              <span style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-primary)' }}>
                {t('截图')} <span style={{ color: 'var(--text-tertiary)', fontWeight: 400 }}>{t('（最多 3 张，单张 ≤2MB）')}</span>
              </span>
              <span style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{screenshots.length}/{MAX_SCREENSHOTS}</span>
            </div>
            <div
              role="button"
              tabIndex={0}
              aria-label={t('点击或按 Ctrl+V 添加截图')}
              onClick={() => { if (screenshots.length < MAX_SCREENSHOTS) fileInputRef.current?.click() }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  if (screenshots.length < MAX_SCREENSHOTS) fileInputRef.current?.click()
                }
              }}
              style={{
                border: '1px dashed var(--border-default)', borderRadius: 'var(--radius-xs)',
                padding: '12px 14px', background: 'var(--bg-secondary)', cursor: 'pointer',
                display: 'flex', flexDirection: 'column', gap: 8, alignItems: 'center',
              }}
            >
              <PictureOutlined style={{ fontSize: 20, color: 'var(--text-tertiary)' }} />
              <span style={{ fontSize: 12, color: 'var(--text-secondary)' }}>{t('点击选择图片，或在此窗口按 Ctrl+V 粘贴截图')}</span>
              {pasteHint && screenshots.length > 0 && (
                <span style={{ fontSize: 11, color: 'var(--brand-400)' }}>{t('已从剪贴板添加截图')}</span>
              )}
            </div>
            <input
              ref={fileInputRef}
              type="file"
              accept="image/png,image/jpeg"
              multiple
              style={{ display: 'none' }}
              data-testid="feedback-screenshot-input"
              onChange={(e) => {
                const files = Array.from(e.target.files || [])
                void addFiles(files)
                e.target.value = ''
              }}
            />
            {screenshots.length > 0 && (
              <div style={{ display: 'flex', gap: 8, marginTop: 8, flexWrap: 'wrap' }}>
                {screenshots.map((shot, idx) => (
                  <div
                    key={shot.id}
                    style={{
                      position: 'relative', width: 88, height: 64, borderRadius: 6,
                      overflow: 'hidden', border: '1px solid var(--border-default)', background: '#000',
                    }}
                  >
                    <img src={shot.dataUrl} alt={`${t('截图')} ${idx + 1}`} style={{ width: '100%', height: '100%', objectFit: 'cover' }} />
                    <button
                      type="button"
                      aria-label={t('删除截图 {index}', { index: idx + 1 })}
                      onClick={() => setScreenshots((prev) => prev.filter((s) => s.id !== shot.id))}
                      style={{
                        position: 'absolute', top: 2, right: 2, width: 20, height: 20,
                        borderRadius: 4, border: 'none', cursor: 'pointer', padding: 0,
                        background: 'rgba(0,0,0,0.7)', color: '#fff', display: 'flex', alignItems: 'center', justifyContent: 'center',
                      }}
                    >
                      <DeleteOutlined style={{ fontSize: 11 }} />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-primary)', marginBottom: 4 }}>{t('联系方式（选填）')}</div>
            <Input
              aria-label={t('联系方式（选填）')}
              value={contact}
              maxLength={120}
              onChange={(e) => setContact(e.target.value)}
              placeholder={t('邮箱、QQ 或其他便于回访的方式（不会公开）')}
            />
          </div>

          <div style={{ borderTop: '1px solid var(--border-default)', paddingTop: 10 }}>
            <Checkbox checked={includeLogs} onChange={(e) => { void handleIncludeLogsChange(e.target.checked) }}>
              <span style={{ fontSize: 12, color: 'var(--text-primary)' }}>{t('附带本地脱敏日志')}</span>
              {logLoading && <span style={{ fontSize: 11, color: 'var(--text-tertiary)', marginLeft: 8 }}>{t('正在读取本地日志预览…')}</span>}
            </Checkbox>
            {includeLogs && logPreview !== null && (
              <div style={{ marginTop: 6, marginLeft: 24 }}>
                <div style={{ fontSize: 11, color: 'var(--text-tertiary)', marginBottom: 4 }}>
                  {logPreview.length === 0
                    ? t('本地日志预览为空：提交时不会附加日志内容。')
                    : t('已本地预览 {size} 字符，仅上传此处预览的同一份内容；取消勾选将立即移除。', { size: logPreview.length })}
                </div>
                {logPreview.length > 0 && (
                  <Button size="small" type="link" style={{ padding: 0, height: 'auto', fontSize: 11 }} onClick={() => setShowLogText((v) => !v)}>
                    {showLogText ? t('收起日志预览') : t('展开日志预览')}
                  </Button>
                )}
                {showLogText && (
                  <pre style={{
                    marginTop: 6, maxHeight: 120, overflow: 'auto', padding: 8, fontSize: 10,
                    background: 'var(--bg-primary)', border: '1px solid var(--border-default)', borderRadius: 6,
                    whiteSpace: 'pre-wrap', wordBreak: 'break-all', color: 'var(--text-secondary)',
                  }}>
                    {logPreview}
                  </pre>
                )}
              </div>
            )}
          </div>

          {submitError && (
            <div role="alert" style={{ fontSize: 12, color: 'var(--state-error)', lineHeight: 1.5 }}>
              {submitError}
            </div>
          )}

          <div style={{
            fontSize: 11, color: 'var(--text-tertiary)', lineHeight: 1.6,
            background: 'var(--bg-secondary)', padding: '8px 10px', borderRadius: 'var(--radius-xs)',
          }}>
            {includeLogs
              ? t('提交内容与隐私说明：本次会附带上方已预览的日志内容（取消勾选立即移除，不勾选则不上传日志），以及你填写的类型、分类、描述、可选联系方式与已选截图。日志已在本地自动脱敏，但仍可能有遗漏，提交前请务必展开检查预览；版本与平台信息由客户端补充。')
              : t('提交内容与隐私说明：当前未勾选日志，不会上传日志。本次仅上传你填写的类型、分类、描述、可选联系方式与已选截图；版本与平台由客户端补充。如需附带日志，勾选后请先检查本地预览（自动脱敏仍可能有遗漏）再提交。')}
          </div>

          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', paddingTop: 2 }}>
            <Button
              size="small"
              type="link"
              icon={<UploadOutlined />}
              onClick={() => {
                setOpen(false)
                openSettingsSection('about')
              }}
              style={{ padding: 0, fontSize: 11 }}
            >
              {t('需要本地排查文件？前往导出诊断包')}
            </Button>
            <div style={{ display: 'flex', gap: 8 }}>
              <Button onClick={() => setOpen(false)}>{t('关闭')}</Button>
              <Button
                type="primary"
                aria-label={t('提交反馈')}
                loading={submitting}
                disabled={!canSubmit}
                onClick={() => { void handleSubmit() }}
              >
                {t('提交反馈')}
              </Button>
            </div>
          </div>
        </div>
      ),
    },
    {
      key: 'mine',
      label: unreadCount > 0 ? `${t('我的反馈')} (${unreadCount})` : t('我的反馈'),
      children: (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
            <span style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>
              {t('默认仅读取本机回执；点击刷新立即联网查询，开启进度提醒后按约每 4 小时自动联网同步，空闲且无遮挡时才提醒。')}
            </span>
            <div style={{ display: 'flex', gap: 8 }}>
              <Button size="small" aria-label={t('全部标为已读')} onClick={markAllRead} disabled={feedbackList.length === 0 || unreadCount === 0}>
                {t('全部标为已读')}
              </Button>
              <Button
                size="small"
                aria-label={t('刷新进度')}
                icon={<ReloadOutlined />}
                loading={listLoading}
                onClick={() => { void handleManualRefreshList() }}
              >
                {t('刷新进度')}
              </Button>
            </div>
          </div>

          {prefsSnapshot.prefs.progressNotifyEnabled && (
            <div style={{ fontSize: 11, color: 'var(--brand-400)', display: 'flex', alignItems: 'center', gap: 6 }}>
              <Spin size="small" />
              {t('进度提醒已开启：应用会在空闲时按授权频率同步反馈进展。')}
            </div>
          )}

          {listError && <div role="alert" style={{ fontSize: 12, color: 'var(--state-error)' }}>{listError}</div>}

          {feedbackList.length === 0 ? (
            <div style={{ textAlign: 'center', padding: '36px 12px', color: 'var(--text-tertiary)', fontSize: 12 }}>
              {t('暂无反馈记录。提交后的回执会保存在本机，方便随时查看处理进度。')}
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {feedbackList.map((item) => {
                const isUnread = hasUnseenFeedbackProgress(item, readMarks)
                return (
                  <div
                    key={item.id}
                    data-feedback-item-id={item.id}
                    onClick={() => {
                      if (isUnread) supportPrefsStore.markFeedbackRead([{ id: item.id, mark: feedbackMark(item) }])
                    }}
                    style={{
                      padding: '10px 12px', borderRadius: 'var(--radius-xs)', cursor: 'pointer',
                      background: 'var(--bg-secondary)',
                      border: isUnread ? '1px solid var(--brand-500)' : '1px solid var(--border-default)',
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                        {isUnread && <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--brand-400)', flexShrink: 0 }} />}
                        <Tag color={item.kind === 'bug' ? 'red' : item.kind === 'suggestion' ? 'cyan' : 'default'} style={{ margin: 0 }}>
                          {item.kind === 'bug' ? t('遇到问题') : item.kind === 'suggestion' ? t('建议') : t('其他')}
                        </Tag>
                        <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--text-primary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {item.summary || item.id}
                        </span>
                      </div>
                      <span style={{ fontSize: 11, fontWeight: 600, color: statusColor(item.status), whiteSpace: 'nowrap' }}>
                        {t(feedbackStatusLabelKey(item.status))}
                      </span>
                    </div>
                    <div style={{ fontSize: 11, color: 'var(--text-tertiary)', marginTop: 6, display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 4 }}>
                      <span>{t('编号：{id}', { id: item.id })}</span>
                      <span>{item.createdAt ? new Date(item.createdAt).toLocaleString() : ''}</span>
                    </div>
                    {item.reply && (
                      <div style={{ marginTop: 8, padding: '7px 9px', fontSize: 12, background: 'var(--bg-primary)', borderRadius: 6, color: 'var(--text-secondary)', lineHeight: 1.5 }}>
                        <span style={{ fontWeight: 600, color: 'var(--text-primary)' }}>{t('官方回复：')}</span>
                        {item.reply}
                      </div>
                    )}
                    {item.fixedVersion && (
                      <div style={{ marginTop: 6, fontSize: 11, color: 'var(--state-success)' }}>
                        {t('预计/已在 v{version} 修复', { version: item.fixedVersion })}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      ),
    },
  ]

  return (
    <Modal
      open={open}
      title={
        <div style={{ fontSize: 15, fontWeight: 700, color: 'var(--text-primary)' }}>
          {t('帮助与反馈')}
        </div>
      }
      onCancel={() => setOpen(false)}
      footer={null}
      width={540}
      zIndex={1300}
      className="feedback-modal"
      centered
      destroyOnHidden={false}
      maskClosable={!submitting}
      styles={{
        body: { maxHeight: 'calc(100vh - 160px)', overflowY: 'auto', paddingTop: 4, paddingRight: 4 },
      }}
    >
      <Tabs
        activeKey={tab}
        onChange={(key) => {
          setTab(key as TabKey)
        }}
        items={tabItems}
      />
    </Modal>
  )
}
