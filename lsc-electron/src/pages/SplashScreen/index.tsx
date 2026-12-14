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
import { needsOptionalDependencyChoice, pythonVersionNotice, summarizeAvailability } from './degradedMode'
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
  /** OCR / AI 分析依赖是否齐全。缺失不拦住后端启动（降级模式）。 */
  ai_ok: boolean
  ffmpeg_ok: boolean
  all_ok: boolean
  /** 解释器是否在支持窗口（3.10–3.12）内（D-05 / ENG-03）。 */
  python_version_ok?: boolean
  python_version?: string
  /**
   * 安装流程是否「装齐过」——与 `all_ok`（当前状态）是**两个独立字段**。
   * `all_ok && deps_complete === false` 表示核心可用但可选依赖没装完，
   * 主进程不 spawn 后端，等用户选「装齐」或「跳过」。
   */
  deps_complete?: boolean
}

export interface SplashScreenProps {
  /** 依赖检测完成回调（依赖已就绪） */
  onReady: () => void
  /** 是否由启动页自行检测。Electron 启动时由主进程统一检测，避免重复检测。 */
  autoCheck?: boolean
  initialResult?: DepCheckResult
  initialStatus?: 'checking' | 'installing' | 'ready' | 'error'
  initialError?: string
  /**
   * 自包含离线包（包内已带 Python 依赖 + FFmpeg）：永远装不上依赖，
   * 所以不能给用户一个「重试（联网安装）」按钮——那是一条死路。
   */
  initialBundled?: boolean
  /**
   * 自包含包的核心运行时（核心模块 + FFmpeg）是否到位。
   * 为 false 时连「跳过（降级启动）」都没意义（后端根本起不来），只能重装。
   */
  initialCoreRuntimeReady?: boolean
}

export default function SplashScreen({
  onReady,
  autoCheck = true,
  initialResult,
  initialStatus = 'checking',
  initialError = '',
  initialBundled = false,
  initialCoreRuntimeReady = true,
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
  const [depResult, setDepResult] = useState<DepCheckResult | null>(initialResult ?? null)

  // 降级模式可用性清单（BUG-01）：核心功能与 OCR/AI 分析分开表述，
  // 缺的分析依赖在 UI 上显示「未安装」，而不是笼统的"安装失败"。
  const availability = summarizeAvailability(depResult)
  const versionNotice = pythonVersionNotice(depResult)
  // OCR 依赖缺失：安装阶段行显示「未安装」而不是「失败/等待中」。
  const aiNotInstalled = depResult ? depResult.ai_ok === false : false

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

  // ★ 真实启动路径（Electron：`App.tsx` 传 `autoCheck={false}`，主进程只下发
  //   `phase:'installing'`）**必须**也走这条判定 —— 而不是只在 `doCheck()` 里判。
  //
  //   条件：核心依赖已就绪（`all_ok`）、但安装流程的完成标记不存在
  //   （`deps_complete === false`，典型：手工装过 Python 依赖、标记文件被清理或迁移）。
  //   主进程此时**刻意不 spawn 后端**，等用户选「装齐」或「跳过」。
  //   旧行为是一直停在 `installing` 的 0%，而「跳过」按钮只在 error 态渲染
  //   ⇒ 启动被彻底卡死（2026-11-28 两次桌面实测都复现，只能直接调 IPC 才能进主界面）。
  //
  //   **必须在渲染期判定，不能放进 effect**：下面还有
  //   `useEffect(..., [initialError, initialStatus])` 会把 status 重新写回
  //   `initialStatus`（`'installing'`），两次 effect 的先后顺序决定谁生效 ——
  //   实测该 effect 版本的修复进了产物、条件也成立，error 区仍然不出现。
  //   渲染期派生没有这种竞争：只要条件成立，本次渲染就是 error 态。
  const needsOptionalChoice = needsOptionalDependencyChoice(depResult)
  const viewStatus = status === 'installing' && needsOptionalChoice ? 'error' : status
  const viewErrorMessage = errorMsg
    || (needsOptionalChoice ? '核心依赖已就绪，OCR / AI 分析等可选依赖尚未安装' : '')
  // 自包含离线包里核心运行时（核心模块 + FFmpeg）缺失时，降级启动也起不来：
  // 此时只给「重装」指引，不给一个注定失败的开机按钮。
  const canDegradedSkip = !initialBundled || initialCoreRuntimeReady !== false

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

  // 总进度 = 各阶段均值。必须是**副作用**而不是 setState updater 里的副作用：
  // 旧写法在 setPhases(updater) 里调 setOverallPercent（updater 会在渲染期被调，
  // React 严格模式下还会双调），属于「在 updater 里做副作用」的反模式。
  useEffect(() => {
    if (phases.length === 0) return
    const total = phases.reduce((sum, p) => sum + p.percent, 0)
    setOverallPercent(Math.round(total / phases.length))
  }, [phases])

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
          }
          break
        case 'done':
          if (evt.phase && evt.phase !== 'all') {
            updatePhase(evt.phase, { status: 'done', percent: 100 })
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
            // OCR/AI 阶段失败后，该阶段在 UI 上表述为「未安装」而不是「失败」：
            // 核心功能不依赖它，用户可以选择跳过。
            if (evt.phase === 'python_ai') {
              setDepResult((prev) => (prev ? { ...prev, ai_ok: false } : prev))
            }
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
  }, [updatePhase, onReady])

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
          if (needsOptionalDependencyChoice(res.data)) {
            // 与真实启动路径共用同一判据（见 needsOptionalDependencyChoice 的注释）。
            // 这里只需补阶段行状态，状态切换由上面的 effect 统一完成。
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
          } else if (res.data.all_ok) {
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

  // 点「跳过（部分功能不可用）」：先让主进程以降级模式拉起后端，
  // 再关掉启动页。旧实现只调用 onReady()，后端根本不启动 —— 于是"跳过"
  // 等于"整个应用都不可用"（BUG-01）。
  const handleSkip = useCallback(async () => {
    const api = (window as any).electronAPI
    try {
      if (typeof api?.skipDependencyInstall === 'function') {
        await api.skipDependencyInstall()
      } else if (typeof api?.restartBackend === 'function') {
        // 兼容旧 preload：没有跳过通道时至少把后端拉起来（后端没跑时是纯启动）。
        await api.restartBackend()
      }
    } catch {
      // 主进程调用失败不阻塞进入工作台：用户仍能看到后端的真实连接状态。
    }
    setStatus('done')
    onReady()
  }, [onReady])

  // 手动重试安装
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
            {viewStatus === 'checking' && (
              <Text className="splash-status-text">{t('正在检测运行环境...')}</Text>
            )}

            {viewStatus === 'installing' && (
              <>
                <div className="overall-progress">
                  <Progress
                    percent={overallPercent}
                    status="active"
                    strokeColor={{ from: '#31B3AE', to: '#2dd4bf' }}
                    format={(p) => <span className="progress-text">{p}%</span>}
                  />
                  <Text className="splash-status-text">
                    {t('首次使用需要下载运行依赖（OCR / 分析组件），请耐心等待')}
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
                        {phase.key === 'python_ai' && aiNotInstalled && phase.status !== 'done'
                          ? <Text type="warning">{t('未安装')}</Text>
                          : (
                            <>
                              {phase.status === 'pending' && <Text type="secondary">{t('等待中')}</Text>}
                              {phase.status === 'error' && <Text type="danger">{t('失败')}</Text>}
                            </>
                          )}
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}

            {viewStatus === 'error' && (
              <div className="error-area">
                <WarningOutlined style={{ fontSize: 32, color: '#ff3b30', marginBottom: 12 }} />
                <div className="error-message" role="alert">{t(viewErrorMessage)}</div>
                {versionNotice.unsupported && (
                  <div className="error-version-hint" role="status">
                    <Text type="danger">
                      {versionNotice.version
                        ? t('当前 Python {version} 暂不支持，请使用 3.10–3.12', { version: versionNotice.version })
                        : t('当前 Python 版本暂不支持，请使用 3.10–3.12')}
                    </Text>
                  </div>
                )}
                {initialBundled && (
                  <div className="error-version-hint" role="status" style={{ marginTop: 8 }}>
                    <Text type="secondary">
                      {canDegradedSkip
                        ? t('当前安装包为自包含离线包，内置组件不完整时无法在本机联网补装。可重装完整安装包，或先以降级模式使用核心功能。')
                        : t('当前安装包为自包含离线包，且核心运行组件缺失，无法在本机联网补装。请重新安装完整安装包。')}
                    </Text>
                  </div>
                )}
                {/* BUG-01：明示"跳过"之后到底哪些能用、哪些未安装，
                    而不是让用户以为整个应用都不可用。核心组件都没了就不展示这份清单
                    （否则会暗示「还有一部分能用」）。 */}
                {canDegradedSkip && (
                <div className="degraded-availability">
                  <Text type="secondary">{t('跳过（部分功能不可用）后仍可使用：')}</Text>
                  {availability.map((feature) => (
                    <span
                      key={feature.label}
                      className={feature.available ? 'feature-ok' : 'feature-missing'}
                    >
                      {t(feature.label)} · {feature.available ? t('可用') : t('未安装')}
                    </span>
                  ))}
                  <Text type="secondary">
                    {initialBundled
                      ? t('自包含离线包无法在线补装，缺少的 OCR / AI 分析依赖需重新安装完整安装包。')
                      : t('缺少的 OCR / AI 分析依赖可稍后在设置中重试安装。')}
                  </Text>
                </div>
                )}
                <Space style={{ marginTop: 16 }}>
                  {/* 自包含包永远装不上依赖：留「重试」= 给用户一个永远失败的死按钮。 */}
                  {!initialBundled && (
                    <Button
                      type="primary"
                      icon={<ReloadOutlined />}
                      onClick={handleRetry}
                    >
                      {t('重试')}
                    </Button>
                  )}
                  {canDegradedSkip && (
                    <Button type={initialBundled ? 'primary' : 'default'} onClick={handleSkip}>
                      {initialBundled ? t('跳过（降级启动）') : t('跳过（部分功能不可用）')}
                    </Button>
                  )}
                </Space>
              </div>
            )}

            {viewStatus === 'done' && (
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
