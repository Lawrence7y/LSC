/**
 * SplashScreen - 启动页 / 依赖安装页
 *
 * 应用启动时显示：
 * 1. 如果依赖已就绪 → 短暂显示 logo 后进入主界面
 * 2. 如果依赖缺失 → 显示安装进度，完成后自动进入主界面
 *
 * 进度事件来自 Electron 主进程的 dependency-progress IPC。
 */
import { useEffect, useState, useCallback } from 'react'
import { Progress, Button, Typography, Space, ConfigProvider, theme } from 'antd'
import { CheckCircleFilled, DownloadOutlined, ReloadOutlined, WarningOutlined } from '@ant-design/icons'
import { useI18n } from '@/i18n'
import './SplashScreen.css'

const { Title, Text } = Typography

/** 安装阶段定义 */
interface InstallPhase {
  key: string
  label: string
  status: 'pending' | 'running' | 'done' | 'error'
  percent: number
  detail?: string
}

/** 依赖状态 */
export interface DepCheckResult {
  python: Record<string, boolean>
  core_ok: boolean
  ai_ok: boolean
  ffmpeg_ok: boolean
  all_ok: boolean
}

export interface SplashScreenProps {
  /** 依赖检测完成回调（依赖已就绪） */
  onReady: () => void
  /** 是否由启动页自行检测。Electron 启动时由主进程统一检测，避免重复检测。 */
  autoCheck?: boolean
  initialResult?: DepCheckResult
  initialStatus?: 'checking' | 'installing' | 'ready' | 'error'
  initialError?: string
}

export default function SplashScreen({
  onReady,
  autoCheck = true,
  initialResult,
  initialStatus = 'checking',
  initialError = '',
}: SplashScreenProps) {
  const { t } = useI18n()

  // 依赖阶段定义（key 为协议值，label 需随语言切换，须在组件内用 t 构建）
  const PHASE_DEFS: Array<{ key: string; label: string }> = [
    { key: 'python_core', label: t('Python 核心依赖') },
    { key: 'python_ai', label: t('AI 分析依赖') },
    { key: 'ffmpeg', label: t('FFmpeg 多媒体框架') },
  ]

  const [phases, setPhases] = useState<InstallPhase[]>(
    PHASE_DEFS.map((p) => ({ ...p, status: 'pending', percent: 0 }))
  )
  const [overallPercent, setOverallPercent] = useState(0)
  const [status, setStatus] = useState<'checking' | 'installing' | 'error' | 'done'>(
    initialStatus === 'ready' ? 'done' : initialStatus
  )
  const [errorMsg, setErrorMsg] = useState(initialError)
  const [, setDepResult] = useState<DepCheckResult | null>(initialResult ?? null)

  useEffect(() => {
    if (!initialResult) return
    setDepResult(initialResult)
    setPhases((prev) =>
      prev.map((phase) => {
        const ready = phase.key === 'python_core'
          ? initialResult.core_ok
          : phase.key === 'python_ai'
            ? initialResult.ai_ok
            : initialResult.ffmpeg_ok
        return { ...phase, status: ready ? 'done' : 'pending', percent: ready ? 100 : 0 }
      })
    )
  }, [initialResult])

  useEffect(() => {
    setStatus(initialStatus === 'ready' ? 'done' : initialStatus)
    if (initialError) setErrorMsg(initialError)
  }, [initialError, initialStatus])

  // 更新阶段状态
  const updatePhase = useCallback((key: string, updates: Partial<InstallPhase>) => {
    setPhases((prev) =>
      prev.map((p) => (p.key === key ? { ...p, ...updates } : p))
    )
  }, [])

  // 计算总进度
  const recalcOverall = useCallback((currentPhases: InstallPhase[]) => {
    const total = currentPhases.reduce((sum, p) => sum + p.percent, 0)
    setOverallPercent(Math.round(total / currentPhases.length))
  }, [])

  // 监听依赖进度事件
  useEffect(() => {
    const api = (window as any).electronAPI
    if (!api?.onDependencyProgress) return

    const unsubProgress = api.onDependencyProgress((evt: any) => {
      if (!evt || !evt.event) return

      switch (evt.event) {
        case 'start':
          if (evt.phase && evt.phase !== 'all') {
            updatePhase(evt.phase, { status: 'running', detail: evt.message })
          }
          break
        case 'progress':
          if (evt.phase && evt.phase !== 'all') {
            const percent = evt.percent ?? 0
            updatePhase(evt.phase, {
              status: 'running',
              percent,
              detail: evt.detail ?? `${Math.round(percent)}%`,
            })
            setPhases((prev) => {
              recalcOverall(prev)
              return prev
            })
          }
          break
        case 'done':
          if (evt.phase && evt.phase !== 'all') {
            updatePhase(evt.phase, { status: 'done', percent: 100 })
            setPhases((prev) => {
              recalcOverall(prev)
              return prev
            })
          }
          if (evt.phase === 'all') {
            setStatus('done')
            setOverallPercent(100)
            onReady()
          }
          break
        case 'error':
          if (evt.phase && evt.phase !== 'all') {
            updatePhase(evt.phase, { status: 'error', detail: evt.message })
          }
          setStatus('error')
          // 内层阶段的错误更具体；不要被随后发出的 all 阶段通用错误覆盖。
          setErrorMsg((previous) =>
            evt.phase === 'all' && previous ? previous : t(evt.message ?? '安装失败')
          )
          break
      }
    })

    return () => {
      if (unsubProgress) unsubProgress()
    }
  }, [updatePhase, recalcOverall, onReady])

  // 初始依赖检测
  useEffect(() => {
    if (!autoCheck) return
    const api = (window as any).electronAPI
    if (!api?.checkDependencies) return

    let cancelled = false

    async function doCheck() {
      try {
        const res = await api.checkDependencies()
        if (cancelled) return

        if (res?.success && res.data) {
          setDepResult(res.data)
          if (res.data.all_ok) {
            // 所有依赖已就绪
            setStatus('done')
            setOverallPercent(100)
            onReady()
          } else {
            // 有缺失依赖，更新阶段状态
            setStatus('installing')
            setPhases((prev) =>
              prev.map((p) => {
                if (p.key === 'python_core') {
                  return { ...p, status: res.data.core_ok ? 'done' : 'pending', percent: res.data.core_ok ? 100 : 0 }
                }
                if (p.key === 'python_ai') {
                  return { ...p, status: res.data.ai_ok ? 'done' : 'pending', percent: res.data.ai_ok ? 100 : 0 }
                }
                if (p.key === 'ffmpeg') {
                  return { ...p, status: res.data.ffmpeg_ok ? 'done' : 'pending', percent: res.data.ffmpeg_ok ? 100 : 0 }
                }
                return p
              })
            )
          }
        } else {
          // 检测失败，直接进入主界面（后端会处理）
          setStatus('done')
          onReady()
        }
      } catch {
        if (cancelled) return
        setStatus('done')
        onReady()
      }
    }

    doCheck()
    return () => { cancelled = true }
  }, [autoCheck, onReady])

  // 手动重试安装
  /**
   * 「跳过」（BUG-01）：必须先让主进程真的启动后端，再收起启动页。
   *
   * 旧实现只是调 `onReady()` 关掉遮罩 —— 后端根本没起来，用户看到的是
   * 「无法连接到后端服务」，所谓「部分功能不可用」实际是全部不可用。
   */
  const handleSkip = useCallback(async () => {
    const api = (window as any).electronAPI
    if (!api?.startDegradedBackend) {
      onReady()
      return
    }
    try {
      const res = await api.startDegradedBackend()
      if (res && res.started === false) {
        // 核心组件确实缺失：留在启动页并说明原因，不要假装成功。
        setStatus('error')
        setErrorMsg(res.error || t('核心运行组件缺失，无法启动'))
        return
      }
      onReady()
    } catch {
      onReady()
    }
  }, [onReady, t])

  const handleRetry = useCallback(async () => {
    const api = (window as any).electronAPI
    if (!api?.installDependencies) return

    setStatus('installing')
    setErrorMsg('')
    setPhases((prev) =>
      prev.map((p) => ({ ...p, status: 'pending', percent: 0, detail: undefined }))
    )
    setOverallPercent(0)

    try {
      const result = await api.installDependencies({ includeAi: true })
      if (result?.success === false) {
        setStatus('error')
        setErrorMsg(t(result.error || '依赖安装失败'))
      }
    } catch {
      setStatus('error')
      setErrorMsg(t('启动安装失败'))
    }
  }, [])

  return (
    <ConfigProvider
      theme={{
        algorithm: theme.darkAlgorithm,
        token: { colorPrimary: '#31B3AE' },
      }}
    >
      <div className="splash-screen">
        <div className="splash-content">
          {/* Logo 区域 */}
          <div className="splash-logo">
            <div className="logo-icon">LSC</div>
            <Title level={2} className="splash-title">
              {t('直播切片系统')}
            </Title>
            <Text className="splash-subtitle">Live Stream Clipper</Text>
          </div>

          {/* 进度区域 */}
          <div className="splash-progress-area">
            {status === 'checking' && (
              <Text className="splash-status-text">{t('正在检测运行环境...')}</Text>
            )}

            {status === 'installing' && (
              <>
                <div className="overall-progress">
                  <Progress
                    percent={overallPercent}
                    status="active"
                    strokeColor={{ from: '#31B3AE', to: '#2dd4bf' }}
                    format={(p) => <span className="progress-text">{p}%</span>}
                  />
                  <Text className="splash-status-text">
                    {/* BUG-01：删除 torch / faster-whisper / open-clip 后，首装体积
                        不再有「约 1.5 GB」的大头；具体大小随平台与网络波动，
                        故不再写死数字。 */}
                    {t('首次使用需要下载运行组件，请耐心等待')}
                  </Text>
                </div>

                <div className="phase-list">
                  {phases.map((phase) => (
                    <div key={phase.key} className={`phase-item phase-${phase.status}`}>
                      <div className="phase-icon">
                        {phase.status === 'done' && <CheckCircleFilled style={{ color: '#34c759' }} />}
                        {phase.status === 'running' && <DownloadOutlined spin style={{ color: '#31B3AE' }} />}
                        {phase.status === 'pending' && <span className="phase-dot" />}
                        {phase.status === 'error' && <WarningOutlined style={{ color: '#ff3b30' }} />}
                      </div>
                      <div className="phase-info">
                        <Text className="phase-label">{phase.label}</Text>
                        {phase.detail && (
                          <Text className="phase-detail">{t(phase.detail)}</Text>
                        )}
                      </div>
                      <div className="phase-percent">
                        {phase.status === 'running' && <Text>{Math.round(phase.percent)}%</Text>}
                        {phase.status === 'done' && <Text style={{ color: '#34c759' }}>{t('完成')}</Text>}
                        {phase.status === 'pending' && <Text type="secondary">{t('等待中')}</Text>}
                        {phase.status === 'error' && <Text type="danger">{t('失败')}</Text>}
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}

            {status === 'error' && (
              <div className="error-area">
                <WarningOutlined style={{ fontSize: 32, color: '#ff3b30', marginBottom: 12 }} />
                <div className="error-message" role="alert">{t(errorMsg)}</div>
                <Space style={{ marginTop: 16 }}>
                  <Button
                    type="primary"
                    icon={<ReloadOutlined />}
                    onClick={handleRetry}
                  >
                    {t('重试')}
                  </Button>
                  <Button onClick={handleSkip}>
                    {/* BUG-01：旧文案暗示「核心功能还能用」，但旧实现点下去后端根本不启动。
                        现在这句话是真的：核心就绪时以降级模式拉起后端。 */}
                    {t('跳过（仅分析功能不可用）')}
                  </Button>
                </Space>
              </div>
            )}

            {status === 'done' && (
              <div className="done-area">
                <CheckCircleFilled style={{ fontSize: 32, color: '#34c759' }} />
                <Text className="splash-status-text">{t('环境就绪，正在启动...')}</Text>
              </div>
            )}
          </div>

          {/* 底部提示 */}
          <div className="splash-footer">
            <Text type="secondary" style={{ fontSize: 12 }}>
              {t('依赖将安装至当前用户数据目录，不会污染系统环境')}
            </Text>
          </div>
        </div>
      </div>
    </ConfigProvider>
  )
}
