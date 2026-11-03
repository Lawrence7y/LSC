import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

/**
 * ENG-08：启动阶段的重连噪声。
 *
 * 后端进程要先 spawn、再绑端口，渲染层通常在它之前就开始连了。原实现在这个
 * 窗口里每次失败都打 error/warn（onerror + onclose 各一条），日志全是连接失败，
 * 分不清是「启动中的正常等待」还是「后端真挂了」。
 */

const SRC = join(process.cwd(), 'src')
const read = (rel: string) => readFileSync(join(SRC, rel), 'utf8')

describe('ENG-08 启动噪声抑制', () => {
  it('启动窗口内的连接失败降级为 debug', () => {
    const ws = read('services/websocket.ts')
    expect(ws).toContain('QUIET_RECONNECT_ATTEMPTS')
    expect(ws).toContain('_logConnIssue')
    // onclose / onerror 都必须走抑制日志，而不是直接 console.warn/error
    expect(ws).toMatch(/onclose = \(event\) => \{[\s\S]{0,400}_logConnIssue/)
    expect(ws).toMatch(/onerror = \(error\) => \{[\s\S]{0,400}_logConnIssue/)
  })

  it('启动窗口只有前几次，之后仍失败要升级为 warn', () => {
    const ws = read('services/websocket.ts')
    // 必须有阈值判断，而不是永久静音
    expect(ws).toMatch(/_inStartupWindow[\s\S]{0,200}reconnectAttempts <= WebSocketClient\.QUIET_RECONNECT_ATTEMPTS/)
    expect(ws).toMatch(/private _logConnIssue[\s\S]{0,200}console\.warn/)
  })

  it('重连尝试日志不再是 console.log', () => {
    const ws = read('services/websocket.ts')
    expect(ws).not.toContain('console.log(`Attempting to reconnect')
    expect(ws).toContain('console.debug(`Attempting to reconnect')
  })

  it('IPC 未就绪的 URL 回退是 debug 而非 warn', () => {
    const url = read('services/websocketUrl.ts')
    expect(url).not.toContain('console.warn(\'[resolveWebSocketUrl]')
    expect(url).toContain('console.debug(\'[resolveWebSocketUrl]')
  })

  it('退避仍然保留启动期快速档', () => {
    const ws = read('services/websocket.ts')
    // 抑制日志不等于放慢重连：启动期仍要快速探测首屏
    expect(ws).toContain('startupDelays = [150, 300, 600, 1000]')
  })
})
