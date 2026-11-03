"""应用设置的读取与保存 WebSocket handlers（从 room_handler 抽离）。

**仅搬迁，不重构业务逻辑。** 依赖通过 `register_settings_handlers` 注入。

覆盖：`get_settings` / `save_settings`。

## 两条不能改的口径

1. **`get_settings` 会回填运行时真值**：`shared_ingest_enabled` / `ocr_accel` /
   `jianying_draft_dir` 在 settings.json 里缺席时，用运行时实际值补齐。
   少了这段，设置页会显示「关闭」，而生产实际是共享进样（见 CLAUDE.md §3.2
   记录的同类事故）。
2. **`save_settings` 的 `output_dir` 必须过白名单**：`_is_allowed_output_dir`
   拒绝系统关键目录。这是唯一一道阻止把录制写进 `C:\\Windows` 的闸。
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from lsc.utils.error_messages import humanize_error

_log = logging.getLogger('lsc.handlers')

_DEFAULT_TIMELINE_REPLAY_SECONDS = 300


def register_settings_handlers(
    server,
    *,
    load_settings: Callable[[], dict],
    save_settings: Callable[[dict], None],
    invalidate_settings_cache: Callable[[], None],
    is_allowed_output_dir: Callable[[str], bool],
    load_config: Callable[[], object],
    normalize_timeline_replay_seconds: Callable[[object], int],
) -> None:
    """注册设置读写 handlers。

    Args:
        server: WebSocket server（提供 `.on`）。
        load_settings: 读取 settings.json（带缓存）。
        save_settings: 写入 settings.json。
        invalidate_settings_cache: 作废 `load_settings` 缓存（见其 docstring：
            清零与清零 mtime 必须成对）。
        is_allowed_output_dir: 导出目录白名单判据。
        load_config: 读 `LscConfig` 单例（回填 `shared_ingest_enabled`）。
        normalize_timeline_replay_seconds: 时间线回放时长归一化。
    """

    @server.on('get_settings')
    async def handle_get_settings(data):
        """获取应用设置。"""
        _log.debug("获取应用设置")
        settings = dict(load_settings())
        # UI 缺省时回填运行时真值，避免开关显示与实际模式不一致
        if 'shared_ingest_enabled' not in settings:
            settings['shared_ingest_enabled'] = bool(
                getattr(load_config(), 'shared_ingest_enabled', False)
            )
        if 'ocr_accel' not in settings:
            settings['ocr_accel'] = 'auto'
        if 'jianying_draft_dir' not in settings:
            settings['jianying_draft_dir'] = ''
        settings['timeline_replay_seconds'] = normalize_timeline_replay_seconds(
            settings.get('timeline_replay_seconds')
        )
        return settings

    @server.on('save_settings')
    async def handle_save_settings(data):
        """保存应用设置。"""
        if not isinstance(data, dict):
            _log.warning("save_settings 校验失败: data 不是对象")
            return {'success': False, 'error': '设置数据必须是对象'}
        if not isinstance(data.get('output_dir'), str):
            _log.warning("save_settings 校验失败: output_dir 不是字符串")
            return {'success': False, 'error': 'output_dir 必须是字符串'}
        if not is_allowed_output_dir(data.get('output_dir', '')):
            _log.warning("save_settings 校验失败: output_dir 不在允许范围内")
            return {'success': False, 'error': '导出目录不在允许范围内'}
        if (
            data.get('jianying_draft_dir') is not None
            and not isinstance(data.get('jianying_draft_dir'), str)
        ):
            _log.warning("save_settings 校验失败: jianying_draft_dir 不是字符串")
            return {'success': False, 'error': 'jianying_draft_dir 必须是字符串'}
        try:
            save_settings(data)
        except ValueError as exc:
            _log.warning("save_settings 校验失败: %s", exc)
            return {'success': False, 'error': str(exc)}
        except OSError as exc:
            _log.error("保存设置失败: %s", exc)
            return {'success': False, 'error': humanize_error(str(exc))}
        invalidate_settings_cache()
        _log.info(
            "设置已保存: output_dir=%s, shared_ingest_enabled=%s, timeline_replay_seconds=%s",
            data.get('output_dir', ''),
            data.get('shared_ingest_enabled'),
            data.get('timeline_replay_seconds'),
        )
        return {'success': True}
