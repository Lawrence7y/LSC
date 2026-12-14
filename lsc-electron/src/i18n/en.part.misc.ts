/**
 * en-US 词典分片：启动页与录制规格选择（SplashScreen、RecordingSpecSelector）。
 * key 必须与代码中 t('...') 的参数逐字一致。
 */
export const enPartMisc: Record<string, string> = {
  // SplashScreen 依赖阶段标签
  'Python 核心依赖': 'Python Core Dependencies',
  'AI 分析依赖': 'AI Analysis Dependencies',
  'FFmpeg 多媒体框架': 'FFmpeg Multimedia Framework',
  // SplashScreen 状态/文案
  '直播切片系统': 'Live Stream Clipper',
  '正在检测运行环境...': 'Checking the runtime environment...',
  '首次使用需要下载依赖，请耐心等待（约 1.5 GB）':
    'Dependencies need to be downloaded on first use. Please wait patiently (about 1.5 GB)',
  '完成': 'Done',
  '等待中': 'Waiting',
  '失败': 'Failed',
  '安装失败': 'Installation failed',
  '依赖安装失败': 'Dependency installation failed',
  '启动安装失败': 'Failed to start installation',
  '重试': 'Retry',
  '跳过（部分功能不可用）': 'Skip (some features unavailable)',
  '环境就绪，正在启动...': 'Environment ready, starting up...',
  '依赖将安装至当前用户数据目录，不会污染系统环境':
    'Dependencies are installed into the current user data directory and will not pollute the system environment',

  // RecordingSpecSelector 规格方案
  '规格方案': 'Preset scheme',
  '使用设置中的默认规格': 'Use defaults from Settings',
  '原画直拷（体积较大、占用最低）': 'Lossless direct copy (large size, lowest CPU usage)',
  '1080p 30fps 均衡规格': 'Balanced 1080p 30fps preset',
  '自定义': 'Custom',
  '默认沿用设置中的录制规格。本次调整仅用于本次录制。':
    'Defaults come from Settings. Changes here apply to this recording only.',

  // RecordingSpecSelector 编码器
  '编码器': 'Encoder',
  'H.264 CPU（兼容）': 'H.264 CPU (compatible)',
  '原画直拷': 'Lossless direct copy',
  '自动选择编码器': 'Automatic encoder selection',
  '直拷保留原始音视频参数。': 'Stream copy preserves the source video and audio settings.',
  'FFmpeg 未就绪，录制与导出暂不可用。': 'Recording and export require FFmpeg.',
  '编码器可用性待检测。': 'Encoder availability has yet to be checked.',
  '实际将使用 {actual}（本机的 {preferred} 不可用）。': 'Will use {actual} ({preferred} is unavailable on this device).',
  '实际将使用 {actual}（本机没有可用的硬件 HEVC 编码器）。': 'Will use {actual} (no hardware HEVC encoder is available).',
  '实际将使用 {actual}。': 'Will use {actual}.',
  '实际将使用 {actual} 重新编码，以保留切片精度。': 'Will re-encode with {actual} for an accurate cut.',
  '原画直出会优先直拷。非零入点需要重新编码以保留切片精度。': 'Original export prefers stream copy. A nonzero start requires re-encoding for accurate cuts.',

  // RecordingSpecSelector 编码参数
  '编码参数': 'Encoding parameters',
  'CRF 质量': 'CRF quality',
  '自定义码率': 'Custom bitrate',
  '不限制': 'Unlimited',

  // RecordingSpecSelector 分辨率
  '分辨率': 'Resolution',
  '原画': 'Source',

  // RecordingSpecSelector 帧率
  '帧率': 'Frame rate',

  // RecordingSpecSelector CRF 滑块
  'CRF：{crf}': 'CRF: {crf}',
  '高质量': 'High quality',
  '推荐': 'Recommended',
  '小体积': 'Small size',

  // RecordingSpecSelector 码率
  '码率单位': 'Bitrate unit',
  '码率': 'Bitrate',

  // RecordingSpecSelector 音频
  '音频': 'Audio',

  // SplashScreen：自包含离线包错误态（不允许再给「重试在线安装」的死按钮）
  '跳过（降级启动）': 'Skip (start in degraded mode)',
  '当前安装包为自包含离线包，内置组件不完整时无法在本机联网补装。可重装完整安装包，或先以降级模式使用核心功能。':
    'This is a self-contained offline build, so incomplete components cannot be installed online. Reinstall the full package, or start in degraded mode to use the core features first.',
  '当前安装包为自包含离线包，且核心运行组件缺失，无法在本机联网补装。请重新安装完整安装包。':
    'This is a self-contained offline build and the core runtime components are missing, so they cannot be installed online. Please reinstall the full package.',
  '自包含离线包无法在线补装，缺少的 OCR / AI 分析依赖需重新安装完整安装包。':
    'A self-contained offline build cannot install packages online. Reinstall the full package to get the missing OCR / AI analysis dependencies.',
}
