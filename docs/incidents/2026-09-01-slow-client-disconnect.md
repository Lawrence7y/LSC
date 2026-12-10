# 2026-09-01 22:56 全房断流事故（WS 慢客户端剔除）

> 从 `CLAUDE.md §11.3` 迁出。

## 事故

渲染进程单次卡顿（React 大快照重渲染/GC）致唯一客户端被 1s 超时踢出 → 全部房间预览同时停滞且恢复失败。

## 修复契约

`server.py` 广播单次 send 超时（2s）**只记录变慢起点，禁止踢人**；持续慢超过 **15s** 才剔除，发送成功即清除标记，硬异常（连接已关）立即剔除。

## 守卫测试

- `tests/test_server.py::TestBroadcastHub::test_persistent_slow_client_kicked`
- `tests/test_server.py::TestBroadcastHub::test_dead_client_kicked_immediately`
