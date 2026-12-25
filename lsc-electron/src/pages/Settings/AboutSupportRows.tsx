import { useEffect, useState, useSyncExternalStore } from 'react'
import { Button, Select, App } from 'antd'
import {
  DownloadOutlined,
  ReloadOutlined,
  MessageOutlined,
  UnorderedListOutlined,
  ClockCircleOutlined,
} from '@ant-design/icons'
import { useI18n } from '@/i18n'
import { getSupportApi } from '@/services/supportService'
import { supportPrefsStore, type SupportPrefs } from '@/services/supportPrefs'
import { useUpdateSupportStore } from '@/store/updateSupportStore'
import { openFeedbackModal } from '@/services/supportUiBus'
import { PriorityTag, UpdateHighlightsBlock } from '@/components/Support/UpdateCenter'
import { SettingsRow } from './SettingsRow'
import { ToggleSwitch } from './ToggleSwitch'

export default function AboutSupportRows() {
  const { t } = useI18n()
  const { message } = App.useApp()
  const info = useUpdateSupportStore((s) => s.info)
  const checking = useUpdateSupportStore((s) => s.checking)
  const update = useUpdateSupportStore((s) => s.update)
  const lastManualError = useUpdateSupportStore((s) => s.lastManualError)
  const checkUpdate = useUpdateSupportStore((s) => s.checkUpdate)
  const openDownloadOrStore = useUpdateSupportStore((s) => s.openDownloadOrStore)
  const [manualState, setManualState] = useState<'idle' | 'latest'>('idle')
  const skipVersion = useUpdateSupportStore((s) => s.skipVersion)
  const remindLater = useUpdateSupportStore((s) => s.remindLater)
  const snap = useSyncExternalStore(supportPrefsStore.subscribe, supportPrefsStore.getSnapshot)

  const prefs = snap.prefs
  const isStore = info?.channel === 'store'

  useEffect(() => {
    if (getSupportApi()) void useUpdateSupportStore.getState().loadInfo()
  }, [])

  // 仅在「开始一次新检查」时重置手动最新提示，避免手动成功后因 update 引用变化被立即清掉
  useEffect(() => {
    if (checking) setManualState('idle')
  }, [checking])

  const updatePref = (patch: Partial<SupportPrefs>) => {
    supportPrefsStore.setPrefs(patch)
  }

  // 设置内手动检查：只在设置内联展示结果，绝不开被设置遮罩挡住的顶栏浮层
  const handleManualCheck = async () => {
    setManualState('idle')
    // 若顶栏浮层之前处于打开状态，先关闭避免残留遮挡
    useUpdateSupportStore.getState().setPopoverOpen(false)
    const res = await checkUpdate(true)
    if (res.ok && !res.available) {
      setManualState('latest')
    }
  }

  const handleSkip = (version: string) => {
    // store 的 skipVersion 已同步收起设置卡片与顶栏浮层（与顶栏按钮行为一致）
    skipVersion(version)
    setManualState('idle')
    message.info(t('已跳过版本 v{version}，之后检测到该版本不会再自动提醒', { version }))
  }

  const handleRemindLater = (version: string) => {
    remindLater(version)
    setManualState('idle')
    message.info(t('已设为 3 天后再提醒 v{version}', { version }))
  }

  const handleOpenDownload = async () => {
    const res = await openDownloadOrStore()
    if (!res.ok) message.error(res.error || t('打开下载页失败'))
    else message.info(isStore ? t('已请求打开 Microsoft Store 产品页') : t('已打开可信下载链接'))
  }

  const channelText = ((): string => {
    if (isStore) return t('Microsoft Store 商店版（通过商店获取更新）')
    if (info?.channel === 'standalone') return t('独立安装包版（通过可信下载页获取安装包）')
    return t('读取中')
  })()

  // 只有明确完成过一次「无更新」的手动检查后，才显示已是最新；未检查/未配置绝不误报
  const showLatest = manualState === 'latest' && update && !update.available && !lastManualError

  return (
    <>
      <SettingsRow label={t('安装渠道')} description={t('根据安装来源提供对应的更新入口，不访问外部代码托管站')}>
        <span style={{ fontSize: 12, color: 'var(--text-secondary)' }}>{channelText}</span>
      </SettingsRow>
      <SettingsRow
        label={t('自动检查更新')}
        description={t('默认关闭，需你知情授权后开启。开启后每天最多在后台自动检查一次，失败静默不打扰')}
      >
        <ToggleSwitch checked={prefs.autoCheckUpdates} onChange={(v) => updatePref({ autoCheckUpdates: v })} />
      </SettingsRow>
      <SettingsRow
        label={t('自动提醒偏好')}
        description={t('需同时开启「自动检查更新」授权才生效。普通更新只改左上角版本标签；推荐/重要更新仅在录制、导出、分析均空闲时提示一次')}
      >
        <Select
          size="small"
          aria-label={t('自动提醒偏好')}
          style={{ width: 180 }}
          value={prefs.popupMinPriority}
          onChange={(v) => updatePref({ popupMinPriority: v })}
          options={[
            { value: 'recommended', label: t('推荐与重要更新提醒') },
            { value: 'important', label: t('仅重要更新提醒') },
          ]}
        />
      </SettingsRow>
      <SettingsRow
        label={t('在线更新')}
        description={
          isStore
            ? t('商店版可通过 Microsoft Store 更新；即使尚未检测到版本或服务未配置，也可直接打开商店查看')
            : t('手动检查会给你明确结果反馈；独立版检查到新版后可打开已验证的可信下载页')
        }
      >
        <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 6, maxWidth: '100%' }}>
          {showLatest && (
            <span style={{ fontSize: 12, color: 'var(--state-success)' }}>{t('✓ 当前已是最新版本')}</span>
          )}
          {lastManualError && (
            <span role="alert" style={{ fontSize: 11, color: 'var(--state-error)', maxWidth: 320, textAlign: 'right' }}>{lastManualError}</span>
          )}
          {update?.available && update.version && (
            <div
              data-testid="settings-inline-update-card"
              style={{
                width: 360, maxWidth: '100%', padding: 12, borderRadius: 8, textAlign: 'left',
                background: 'var(--bg-primary)', border: '1px solid var(--border-default)',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, marginBottom: 8 }}>
                <span style={{ fontWeight: 700, fontSize: 13, color: 'var(--text-primary)' }}>
                  {t('发现新版本 v{version}', { version: update.version })}
                </span>
                <PriorityTag priority={update.priority} />
              </div>
              <div style={{ fontSize: 11, color: 'var(--text-tertiary)', marginBottom: 8, fontFamily: 'var(--font-mono)' }}>
                {t('当前版本')} v{info?.version || '--'} → v{update.version}
              </div>
              <UpdateHighlightsBlock title={update.title} highlights={update.highlights} isStore={isStore} />
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 6, marginTop: 6 }}>
                <div style={{ display: 'flex', gap: 4 }}>
                  <Button size="small" type="text" aria-label={t('跳过此版本')} onClick={() => handleSkip(update.version!)}>{t('跳过此版本')}</Button>
                  <Button size="small" type="text" aria-label={t('稍后提醒')} icon={<ClockCircleOutlined />} onClick={() => handleRemindLater(update.version!)}>{t('稍后提醒')}</Button>
                </div>
                <Button
                  type="primary"
                  size="small"
                  aria-label={isStore ? t('打开商店') : t('前往下载')}
                  icon={<DownloadOutlined />}
                  onClick={() => { void handleOpenDownload() }}
                >
                  {isStore ? t('打开商店') : t('前往下载')}
                </Button>
              </div>
            </div>
          )}
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
            {isStore && !update?.available && (
              <Button size="small" icon={<DownloadOutlined />} onClick={() => { void handleOpenDownload() }}>
                {t('打开商店')}
              </Button>
            )}
            <Button size="small" icon={<ReloadOutlined />} onClick={() => { void handleManualCheck() }} loading={checking}>
              {t('检查更新')}
            </Button>
          </div>
        </div>
      </SettingsRow>
      <SettingsRow label={t('导出日志与诊断')} description={t('保留原有本地诊断包导出与日志查看能力（不含 Cookie/Token）')}>
        <span style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{t('见下方诊断包与运行日志')}</span>
      </SettingsRow>
    </>
  )
}

export function HelpFeedbackSection() {
  const { t } = useI18n()
  const snap = useSyncExternalStore(supportPrefsStore.subscribe, supportPrefsStore.getSnapshot)
  const syncFeedbackProgress = useUpdateSupportStore((s) => s.syncFeedbackProgress)
  const [configured, setConfigured] = useState<boolean | null>(null)

  useEffect(() => {
    const api = getSupportApi()
    if (!api) { setConfigured(false); return }
    api.getInfo()
      .then((i) => setConfigured(i.configured))
      .catch(() => setConfigured(null))
  }, [])

  return (
    <>
      {configured === false && (
        <div style={{
          margin: '12px 16px 0', padding: '8px 12px', borderRadius: 6, fontSize: 12,
          background: 'rgba(255, 159, 10, 0.1)', border: '1px solid rgba(255, 159, 10, 0.35)', color: 'var(--text-primary)',
        }}>
          {t('反馈/更新服务尚未配置：在线提交反馈与进度查询暂不可用，商店更新和本地诊断导出仍可使用。')}
        </div>
      )}
      <SettingsRow label={t('提交反馈')} description={t('报告遇到的问题或提出建议，可附带自选截图与已预览日志')}>
        <Button type="primary" size="small" aria-label={t('我要反馈')} icon={<MessageOutlined />} onClick={() => openFeedbackModal()}>
          {t('我要反馈')}
        </Button>
      </SettingsRow>
      <SettingsRow label={t('我的反馈')} description={t('查看已提交反馈的处理状态与官方回复（默认只读本机记录）')}>
        <Button size="small" aria-label={t('查看我的反馈')} icon={<UnorderedListOutlined />} onClick={() => openFeedbackModal({ tab: 'mine' })}>
          {t('查看我的反馈')}
        </Button>
      </SettingsRow>
      <SettingsRow
        label={t('反馈进度提醒')}
        description={t('默认关闭。开启后授权客户端按约每 4 小时的频率联网同步进度，仅在录制/导出空闲、无弹窗遮挡且灵动岛通知队列完全释放时提醒')}
      >
        <ToggleSwitch
          checked={snap.prefs.progressNotifyEnabled}
          onChange={(v) => {
            supportPrefsStore.setPrefs({ progressNotifyEnabled: v })
            if (v) void syncFeedbackProgress(true)
          }}
        />
      </SettingsRow>
      <SettingsRow
        label={t('反馈隐私说明')}
        description={t('默认不附带日志，不勾选不会上传日志。勾选后请先核对本地预览（本地自动脱敏仍可能有遗漏），只会附带预览过的同一份日志；截图仅上传你主动选择的图片。版本与平台由客户端补充，请提交前确认预览内容可公开。')}
      >
        <span style={{ fontSize: 11, color: 'var(--text-tertiary)' }}>{t('本地预览后由你决定是否上传')}</span>
      </SettingsRow>
    </>
  )
}
