import { ExportPreset } from '@/types'

/**
 * 导出预设定义（前端展示层）
 *
 * ⚠️ 本表是**后端内置预设的镜像**：导出请求只发 `preset_id`
 * （见 `utils/clipExportFlow.buildExportRequest`），真正的编码参数由后端
 * `python-backend/handlers/export_handlers.py` 的 `_get_export_preset` 决定。
 * 这里的 crf / resolution / framerate / codec / vertical_crop / audio_bitrate
 * 必须与后端逐字段一致，否则用户在弹窗里看到的画幅与参数和实际导出不是一回事
 * （2026-10-19 EXP-01：曾出现"前端说软编、后端默认 nvenc"的反向漂移）。
 * 一致性由 `tests/test_export_presets_parity.py` 守卫。
 *
 * 编码器：这里只记录预设声明的**意图**（`auto` = 由后端按本机能力解析，
 * `copy` = 直拷）。前端**不做**能力探测、**不**把 auto 改写成具体硬件编码器 ——
 * 探测已收口到后端 `lsc.utils.encoder_caps.resolve_encoder`；"实际将使用哪个
 * 编码器"的展示属于 UI-05/PR-2.3，不在本层造第二套探测。
 */
export const EXPORT_PRESETS: ExportPreset[] = [
  {
    id: 'douyin_vertical',
    name: '抖音竖屏',
    description: '1080x1920 竖屏（原画居中+上下黑边）, 30fps, H.264, CRF 23',
    resolution: '1080:1920',
    framerate: '30',
    codec: 'auto',
    crf: 23,
    vertical_crop: true,
    audio_bitrate: '128k',
  },
  {
    id: 'bilibili_horizontal',
    name: 'B站横屏',
    description: '最长 1920x1080（只缩不放，宽高比不同时补边）, 30fps, H.264, CRF 23',
    resolution: '1920:1080',
    framerate: '30',
    codec: 'auto',
    crf: 23,
    vertical_crop: false,
    audio_bitrate: '128k',
  },
  {
    id: 'original',
    name: '原画直出',
    description: '保持原始分辨率/帧率, 流复制, 最快',
    resolution: '',
    framerate: '原画',
    codec: 'copy',
    crf: 0,
    vertical_crop: false,
    audio_bitrate: '128k',
  },
  {
    id: 'high_quality',
    name: '高品质存档',
    description: '原画分辨率/帧率, H.264 CRF 18, AAC 256k',
    resolution: '',
    framerate: '原画',
    codec: 'auto',
    crf: 18,
    vertical_crop: false,
    audio_bitrate: '256k',
  },
  {
    id: 'small_file',
    name: '小文件快速',
    description: '720p, 24fps, H.265, CRF 28, 不可用时回落 H.264',
    resolution: '1280:720',
    framerate: '24',
    codec: 'auto',
    codec_preference: 'hevc',
    crf: 28,
    vertical_crop: false,
    audio_bitrate: '96k',
  },
]

/**
 * 根据 ID 查找预设（返回浅拷贝，防止调用方意外突变污染全局预设表）
 */
export function getPresetById(id: string): ExportPreset | undefined {
  const found = EXPORT_PRESETS.find(p => p.id === id)
  return found ? { ...found } : undefined
}

/**
 * 获取默认预设（返回浅拷贝，防止调用方意外突变污染全局预设表）
 */
export function getDefaultPreset(): ExportPreset {
  return { ...EXPORT_PRESETS[0] }
}
