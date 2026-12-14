import { describe, expect, it } from 'vitest'
import { extractBackendWsUrl } from '../../electron/backendUrl'

/**
 * 后端 WS 地址是从 Python 进程 stdout 里「捞」出来的（主进程先把输出拼进
 * 一个滚动缓冲区再匹配）。两个真实故障点：
 *  1. 端口写错 / 正则过于宽松 ⇒ 连到一个不存在的端口，前端一直重连；
 *  2. 一行输出被 stdout 分块切开 ⇒ 第一次匹配不到就放弃，永远连不上。
 */
describe('extractBackendWsUrl', () => {
  it('识别 ready at / listening on 两种启动文案', () => {
    expect(extractBackendWsUrl('WebSocket server ready at ws://localhost:9876')).toBe(
      'ws://localhost:9876',
    )
    expect(extractBackendWsUrl('WebSocket server listening on ws://127.0.0.1:19877')).toBe(
      'ws://127.0.0.1:19877',
    )
  })

  it('只取本地回环地址：远端主机不算（可能是日志里的无关 URL）', () => {
    expect(extractBackendWsUrl('WebSocket server ready at ws://example.com:9876')).toBeNull()
    expect(extractBackendWsUrl('WebSocket server ready at ws://192.168.1.9:9876')).toBeNull()
  })

  it('不匹配非 WS 协议与缺端口的地址', () => {
    expect(extractBackendWsUrl('WebSocket server ready at http://localhost:9876')).toBeNull()
    expect(extractBackendWsUrl('WebSocket server ready at ws://localhost')).toBeNull()
  })

  it('被 stdout 分块切开时，拼进缓冲区后仍能取到（真实启动路径）', () => {
    const chunks = ['WebSocket ', 'server ready at ws://local', 'host:9876\n']
    let buffer = ''
    const found: Array<string | null> = []
    for (const chunk of chunks) {
      buffer += chunk
      found.push(extractBackendWsUrl(buffer))
    }
    expect(found[0]).toBeNull()
    expect(found[1]).toBeNull()
    expect(found[2]).toBe('ws://localhost:9876')
  })

  it('多条输出里取第一条可识别的地址（端口回退场景）', () => {
    const output = [
      '[info] starting backend',
      'WebSocket server ready at ws://localhost:19877',
      'WebSocket server ready at ws://localhost:19878',
    ].join('\n')
    expect(extractBackendWsUrl(output)).toBe('ws://localhost:19877')
  })

  it('空输入 / 无匹配都返回 null（不抛异常）', () => {
    expect(extractBackendWsUrl('')).toBeNull()
    expect(extractBackendWsUrl('[info] nothing to see here')).toBeNull()
  })
})
