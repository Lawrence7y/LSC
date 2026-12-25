'use strict'

/**
 * 桌面桥接契约 / 脱敏 / 主进程控制器行为测试（Node 22，编译后的 electron/*.js）。
 * 只使用本地回环假服务与合成数据，不发送任何真实信息。
 */

const assert = require('assert')
const crypto = require('crypto')
const fs = require('fs')
const http = require('http')
const os = require('os')
const path = require('path')

const buildDir = process.env.SUPPORT_BUILD_DIR
if (!buildDir) {
  console.error('SUPPORT_BUILD_DIR is required')
  process.exit(2)
}

const supportConfig = require(path.join(buildDir, 'supportConfig.js'))
const supportLogs = require(path.join(buildDir, 'supportLogs.js'))
const supportValidation = require(path.join(buildDir, 'supportValidation.js'))
const supportClient = require(path.join(buildDir, 'supportClient.js'))
const supportCredentials = require(path.join(buildDir, 'supportCredentials.js'))
const { SupportController } = require(path.join(buildDir, 'supportController.js'))
const {
  createStandaloneUpdater,
  IN_APP_UPDATE_SUPPORTED,
  INSTALLER_ARGS,
} = require(path.join(buildDir, 'standaloneUpdater.js'))

const REPO_ROOT = path.resolve(__dirname, '..')

const STORE_DEEP_LINK = supportConfig.STORE_DEEP_LINK
const STORE_WEB_URL = supportConfig.STORE_WEB_URL
const SYNTHETIC_DOWNLOAD_URL = 'https://downloads.example.com/lsc-setup-1.6.2.exe'
const PNG_BYTES = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.alloc(64)])
const JPEG_BYTES = Buffer.concat([Buffer.from([0xff, 0xd8, 0xff, 0xe0]), Buffer.alloc(64)])
const pngDataUrl = () => 'data:image/png;base64,' + PNG_BYTES.toString('base64')
const jpegDataUrl = () => 'data:image/jpeg;base64,' + JPEG_BYTES.toString('base64')

const fakeCrypto = {
  encrypt: (plain) => 'ENC:' + Buffer.from(plain, 'utf8').toString('base64'),
  decrypt: (cipher) => {
    if (typeof cipher !== 'string' || !cipher.startsWith('ENC:')) throw new Error('bad cipher')
    return Buffer.from(cipher.slice(4), 'base64').toString('utf8')
  },
}

const tempRoots = []
function makeTempDir(prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix))
  tempRoots.push(dir)
  return dir
}

function makeController(overrides = {}) {
  const userDataDir = overrides.userDataDir || makeTempDir('lsc-support-ud-')
  const logsDir = overrides.logsDir || path.join(userDataDir, 'logs')
  fs.mkdirSync(logsDir, { recursive: true })
  const opened = []
  const logs = []
  const deps = {
    version: overrides.version || '1.6.1',
    isPackaged: overrides.isPackaged === undefined ? false : overrides.isPackaged,
    windowsStore: overrides.windowsStore === undefined ? false : overrides.windowsStore,
    userDataDir,
    logsDir,
    platform: overrides.platform || 'win32',
    env: overrides.env || {},
    openExternal:
      overrides.openExternal ||
      (async (url) => {
        opened.push(url)
      }),
    crypto: overrides.crypto === undefined ? fakeCrypto : overrides.crypto,
    now: overrides.now || (() => new Date('2026-12-14T00:00:00.000Z')),
    log: overrides.log || ((level, message) => logs.push([level, message])),
    requestTimeoutMs: overrides.requestTimeoutMs,
    submitTimeoutMs: overrides.submitTimeoutMs,
  }
  if (Object.prototype.hasOwnProperty.call(overrides, 'isStoreBuild')) {
    deps.isStoreBuild = overrides.isStoreBuild
  }
  if (Object.prototype.hasOwnProperty.call(overrides, 'updater')) {
    deps.updater = overrides.updater
  }
  if (overrides.onUpdateDownloadState) deps.onUpdateDownloadState = overrides.onUpdateDownloadState
  if (overrides.launchInstallerAndQuit) deps.launchInstallerAndQuit = overrides.launchInstallerAndQuit
  return { controller: new SupportController(deps), opened, logs, userDataDir, logsDir }
}

function startServer(handler) {
  const requests = []
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const chunks = []
      req.on('data', (c) => chunks.push(c))
      req.on('end', () => {
        const body = Buffer.concat(chunks).toString('utf8')
        const entry = { method: req.method, url: req.url, headers: req.headers, body }
        requests.push(entry)
        try {
          handler(req, res, entry, requests)
        } catch (err) {
          res.statusCode = 500
          res.end(JSON.stringify({ error: { code: 'test_handler_error' } }))
        }
      })
    })
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port
      resolve({
        server,
        requests,
        url: `http://127.0.0.1:${port}`,
        close: () =>
          new Promise((done) => {
            server.closeAllConnections()
            server.close(() => done())
          }),
      })
    })
  })
}

function sendJson(res, status, payload, extraHeaders = {}) {
  const body = JSON.stringify(payload)
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
    ...extraHeaders,
  })
  res.end(body)
}

async function expectReject(promise, includes) {
  let caught = null
  try {
    await promise
  } catch (err) {
    caught = err
  }
  assert.ok(caught instanceof Error, 'expected rejection')
  if (includes) {
    assert.ok(
      caught.message.includes(includes),
      `expected message to include "${includes}", got "${caught.message}"`,
    )
  }
  return caught
}

const tests = []
function test(name, fn) {
  tests.push([name, fn])
}

// ---------------------------------------------------------------------------
// 配置与可信地址
// ---------------------------------------------------------------------------

test('supportConfig: base URL trust rules', () => {
  const { resolveSupportApiBaseUrl, computeChannel } = supportConfig
  const packagedHttps = resolveSupportApiBaseUrl('https://support.example.com/', { isPackaged: true })
  assert.deepStrictEqual(packagedHttps, {
    configured: true,
    baseUrl: 'https://support.example.com',
  })
  const withBasePath = resolveSupportApiBaseUrl('https://support.example.com/api/', { isPackaged: true })
  assert.strictEqual(withBasePath.baseUrl, 'https://support.example.com/api')

  const devLoopback = resolveSupportApiBaseUrl('http://127.0.0.1:8787/', { isPackaged: false })
  assert.strictEqual(devLoopback.configured, true)
  assert.strictEqual(devLoopback.baseUrl, 'http://127.0.0.1:8787')
  assert.strictEqual(
    resolveSupportApiBaseUrl('http://localhost:8787', { isPackaged: false }).configured,
    true,
  )
  assert.strictEqual(
    resolveSupportApiBaseUrl('http://[::1]:8787', { isPackaged: false }).configured,
    true,
  )

  // 打包版拒绝明文 HTTP（即使是本机回环）；开发模式拒绝远程 HTTP
  assert.strictEqual(resolveSupportApiBaseUrl('http://127.0.0.1:8787', { isPackaged: true }).configured, false)
  assert.strictEqual(resolveSupportApiBaseUrl('http://example.com', { isPackaged: false }).configured, false)
  assert.strictEqual(resolveSupportApiBaseUrl('http://192.168.1.2:8787', { isPackaged: false }).configured, false)
  // 凭证 / 查询串 / 非法协议 / 空值
  assert.strictEqual(resolveSupportApiBaseUrl('https://u:p@support.example.com', { isPackaged: true }).configured, false)
  assert.strictEqual(resolveSupportApiBaseUrl('https://support.example.com?x=1', { isPackaged: true }).configured, false)
  assert.strictEqual(resolveSupportApiBaseUrl('ftp://support.example.com', { isPackaged: true }).configured, false)
  assert.strictEqual(resolveSupportApiBaseUrl('', { isPackaged: true }).configured, false)
  assert.strictEqual(resolveSupportApiBaseUrl(undefined, { isPackaged: true }).configured, false)

  assert.strictEqual(computeChannel(true), 'store')
  assert.strictEqual(computeChannel(false), 'standalone')
  assert.strictEqual(computeChannel(undefined), 'standalone')
  assert.ok(STORE_DEEP_LINK.includes('productid=9NQWM5KPRWF1'))
  assert.strictEqual(STORE_WEB_URL, 'https://apps.microsoft.com/detail/9NQWM5KPRWF1')
})

test('supportConfig: download URL validation', () => {
  const { validateDownloadUrl, isPublicHostname, compareVersions, isValidVersion } = supportConfig
  assert.strictEqual(validateDownloadUrl(SYNTHETIC_DOWNLOAD_URL).ok, true)
  const badUrls = [
    'http://downloads.example.com/lsc.exe',
    'https://localhost/lsc.exe',
    'https://127.0.0.1/lsc.exe',
    'https://10.0.0.5/lsc.exe',
    'https://192.168.1.5/lsc.exe',
    'https://172.16.0.5/lsc.exe',
    'https://169.254.1.5/lsc.exe',
    'https://[::1]/lsc.exe',
    'https://[fc00::1]/lsc.exe',
    'https://user:pass@downloads.example.com/lsc.exe',
    'https://downloads.example.com/lsc.exe#frag',
    'https://downloads.example.com:1234/lsc.exe',
    'https://intranet/lsc.exe',
    'https://134744072/lsc.exe',          // 整数 IPv4（会解析到公网 8.8.8.8）
    'https://0x08080808/lsc.exe',         // 十六进制 IPv4 -> 8.8.8.8
    'https://010.010.010.010/lsc.exe',    // 前导零 -> 8.8.8.8
    'https://0177.0.0.1/lsc.exe',         // 八进制 -> 127.0.0.1
    'https://127.1/lsc.exe',              // 简写 IPv4
    'https://1.2.3/lsc.exe',              // 三段数字
    'https://8.8.8.8.5/lsc.exe',          // 五段数字
    'https://999.999.999.999/lsc.exe',    // 非法段值
    'https://foo.in-addr.arpa/lsc.exe',   // 反向 DNS 保留域
    'https://in-addr.arpa/lsc.exe',
    'javascript:alert(1)',
    '',
    42,
  ]
  for (const bad of badUrls) {
    assert.strictEqual(validateDownloadUrl(bad).ok, false, String(bad))
  }
  assert.strictEqual(isPublicHostname('downloads.example.com'), true)
  assert.strictEqual(isPublicHostname('example.local'), false)
  assert.strictEqual(isPublicHostname('foo.in-addr.arpa'), false)
  // 前导零/十六进制/整数/简写 IPv4 即使解析到公网也必须拒绝；标准公网 IPv4 保留
  for (const badHost of ['134744072', '0x08080808', '010.010.010.010', '127.1', '8.8.8.8.5', '999.999.999.999']) {
    assert.strictEqual(isPublicHostname(badHost), false, badHost)
  }
  assert.strictEqual(isPublicHostname('8.8.8.8'), true)
  assert.strictEqual(validateDownloadUrl('https://8.8.8.8/lsc.exe').ok, true)
  assert.strictEqual(validateDownloadUrl('https://downloads.example.com:8443/lsc.exe').ok, true)
  assert.strictEqual(validateDownloadUrl('https://downloads.example.com:8443/lsc.exe', ['downloads.example.com']).ok, true)
  assert.strictEqual(validateDownloadUrl('https://downloads.example.com:8443/lsc.exe', ['cdn.example.com']).ok, false)
  assert.strictEqual(
    validateDownloadUrl(SYNTHETIC_DOWNLOAD_URL, ['downloads.example.com']).ok,
    true,
  )
  assert.strictEqual(
    validateDownloadUrl(SYNTHETIC_DOWNLOAD_URL, ['cdn.example.com']).ok,
    false,
  )
  assert.strictEqual(
    validateDownloadUrl('https://cdn.example.com/lsc.exe', ['example.com']).ok,
    true,
  )

  assert.strictEqual(compareVersions('1.6.2', '1.6.1'), 1)
  assert.strictEqual(compareVersions('1.6.1', '1.6.1'), 0)
  assert.strictEqual(compareVersions('1.6.0', '1.6.1'), -1)
  assert.strictEqual(compareVersions('1.6.2', '1.6.2-beta.1'), 1)
  assert.strictEqual(compareVersions('1.6.2-beta.2', '1.6.2-beta.1'), 1)
  assert.strictEqual(isValidVersion('1.6.2'), true)
  assert.strictEqual(isValidVersion('1.6'), false)
  assert.strictEqual(isValidVersion('1.6.2;drop'), false)
})

// ---------------------------------------------------------------------------
// 日志预览脱敏
// ---------------------------------------------------------------------------

test('supportLogs: allowlist filtering and deep redaction', () => {
  const { sanitizeLogForPreview, sanitizeLogLine, isAllowlistedLogLine } = supportLogs
  assert.strictEqual(isAllowlistedLogLine('2026-12-14T10:00:00.000Z [INFO] [App] ready'), true)
  assert.strictEqual(isAllowlistedLogLine('2026-12-14 10:00:00 [INFO] lsc.server: ready'), true)
  assert.strictEqual(isAllowlistedLogLine('raw line without level token=abc'), false)
  assert.strictEqual(isAllowlistedLogLine('    at Object.<anonymous> (C:\\Users\\Alice\\x.js:1:1)'), false)

  const raw = [
    '2026-12-14T10:00:00.000Z [INFO] [App] starting',
    'raw secret line token=rawsecret123',
    '    at Object.<anonymous> (C:\\Users\\Alice\\app\\index.js:1:1)',
    '2026-12-14 10:00:00 [ERROR] lsc.test: open https://live.douyin.com/123456789?token=SECRET123 failed',
    '2026-12-14 10:00:00 [INFO] lsc.test: file C:\\Users\\Alice\\Videos\\rec.mp4 and /home/alice/secret/file',
    '2026-12-14 10:00:00 [INFO] lsc.test: contact alice@example.com from 192.168.1.20 and 2001:db8::1',
    '2026-12-14 10:00:00 [INFO] lsc.test: Cookie: SESSDATA=cookievalue123; bili_jct=bili123',
    '2026-12-14 10:00:00 [INFO] lsc.test: Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig',
    '2026-12-14 10:00:00 [INFO] lsc.test: room_id=123456789 streamer=Alice nickname=小张',
    '2026-12-14 10:00:00 [INFO] lsc.test: 主播=张三 房间号: 88888888 用户=alice',
    '2026-12-14 10:00:00 [INFO] lsc.test: hash deadbeefdeadbeefdeadbeefdeadbeefdeadbeef id 1234567890123456',
  ].join('\n')
  const out = sanitizeLogForPreview(raw)
  for (const secret of [
    'rawsecret123',
    'SECRET123',
    'Alice',
    'alice',
    'rec.mp4',
    'alice@example.com',
    '192.168.1.20',
    '2001:db8::1',
    'cookievalue123',
    'bili123',
    'eyJhbGciOiJIUzI1NiJ9',
    '123456789',
    '小张',
    '张三',
    '88888888',
    'deadbeefdeadbeefdeadbeefdeadbeefdeadbeef',
    '1234567890123456',
  ]) {
    assert.ok(!out.includes(secret), `preview leaked ${secret}:\n${out}`)
  }
  assert.ok(!out.includes('raw secret line'), 'non-allowlisted line must be dropped')
  assert.ok(!out.includes('at Object'), 'stack trace line must be dropped')
  assert.ok(out.includes('<url>'))
  assert.ok(out.includes('<path>'))
  assert.ok(out.includes('<email>'))
  assert.ok(out.includes('<ip>'))
  assert.ok(out.includes('<redacted>'))
  assert.ok(out.includes('<id>'))
  // 时间戳不得被 IPv6/长数字规则破坏
  assert.ok(out.includes('2026-12-14 10:00:00 [ERROR] lsc.test:'))
  assert.ok(out.includes('2026-12-14T10:00:00.000Z [INFO] [App] starting'))
  // 单行超长截断
  const longLine = sanitizeLogLine('2026-12-14 10:00:00 [INFO] lsc.test: ' + 'a'.repeat(5000))
  assert.ok(longLine.length <= 2001)
})

test('supportLogs: spaced paths, quoted JSON credentials and streamer identifiers', () => {
  const { sanitizeLogForPreview } = supportLogs
  const raw = [
    '2026-12-14 10:00:00 [INFO] lsc.test: open C:\\Users\\Alice Smith\\我的 视频\\直播 回放.mp4 failed',
    '2026-12-14 10:00:00 [INFO] lsc.test: unix "/home/Alice Smith/My Videos/live clip.mp4" ok',
    '2026-12-14 10:00:00 [INFO] lsc.test: {"token":"json-secret-token-value","password":"p@ss word 123","Cookie":"json-cookie-value; bili_jct=json-bili-value","Authorization":"Bearer json-bearer-value","note":"ok"}',
    "2026-12-14 10:00:00 [INFO] lsc.test: {'nickname': '小 张', 'streamer_name': 'Alice Smith', 'room_title': '某某的直播间', 'open_id': 'oid-secret-123'}",
    '2026-12-14 10:00:00 [INFO] lsc.test: 主播名=张三丰 主播昵称: 李四 房间标题：周末聊天室 房间号: 88888888',
    '2026-12-14 10:00:00 [INFO] lsc.test: escaped "{\\"token\\":\\"escaped secret value\\",\\"user\\":\\"Bob\\"}" DROP_MARKER',
    '2026-12-14 10:00:00 [INFO] lsc.test: C:/Users/Alice Smith/AppData/Roaming/x.json',
  ].join('\n')
  const out = sanitizeLogForPreview(raw)
  for (const leak of [
    'Alice Smith',
    '我的 视频',
    '直播 回放',
    'live clip.mp4',
    'json-secret-token-value',
    'p@ss word 123',
    'word 123',
    'json-cookie-value',
    'json-bili-value',
    'json-bearer-value',
    '小 张',
    '某某的直播间',
    'oid-secret-123',
    '张三丰',
    '李四',
    '周末聊天室',
    'escaped secret value',
    'DROP_MARKER',
    'Bob',
    'AppData',
  ]) {
    assert.ok(!out.includes(leak), `preview leaked ${leak}:\n${out}`)
  }
  assert.ok(out.includes('<path>'))
  assert.ok(out.includes('<redacted>'))
  assert.ok(out.includes('"token"'))
})

test('supportLogs: tail read and 256 KiB UTF-8 limit', () => {
  const { buildLogPreview, truncateUtf8Tail, PREVIEW_MAX_BYTES } = supportLogs
  const dir = makeTempDir('lsc-support-logs-')
  const oldLine = '2026-12-14 09:00:00 [INFO] lsc.old: OLD_LINE_MARKER'
  const newLine = '2026-12-14 10:00:00 [INFO] lsc.new: NEW_LINE_MARKER'
  // 超过尾部读取窗口（512 KiB）的填充内容 + 新行
  fs.writeFileSync(
    path.join(dir, 'debug.log'),
    oldLine + '\n' + '2026-12-14 09:30:00 [INFO] lsc.x: ' + 'p'.repeat(600 * 1024) + '\n' + newLine + '\n',
    'utf8',
  )
  const preview = buildLogPreview(dir)
  assert.ok(!preview.includes('OLD_LINE_MARKER'), 'must not read from start of huge log')
  assert.ok(preview.includes('NEW_LINE_MARKER'))
  assert.ok(preview.includes('=== debug.log ==='))

  // 非白名单文件名与不存在的文件被忽略
  const ignored = buildLogPreview(dir, { fileNames: ['../secret.log', 'missing.log'] })
  assert.strictEqual(ignored, '')

  // 输出 UTF-8 最多 256 KiB，保留最新尾部，且多字节字符不被切坏
  const bigLines = []
  for (let i = 0; i < 6000; i++) {
    bigLines.push(`2026-12-14 10:00:00 [INFO] lsc.big: 第${i}行 ` + '汉字'.repeat(20))
  }
  bigLines.push('2026-12-14 10:00:00 [INFO] lsc.big: FINAL_MARKER')
  const bigDir = makeTempDir('lsc-support-logs-big-')
  fs.writeFileSync(path.join(bigDir, 'backend.log'), bigLines.join('\n'), 'utf8')
  const bigPreview = buildLogPreview(bigDir)
  assert.ok(Buffer.byteLength(bigPreview, 'utf8') <= PREVIEW_MAX_BYTES)
  assert.ok(bigPreview.includes('FINAL_MARKER'))
  assert.ok(!bigPreview.includes('\uFFFD'), 'truncation must not leave broken UTF-8 replacement chars')
  const truncated = truncateUtf8Tail('甲乙丙丁戊己庚辛壬癸', 7)
  assert.ok(Buffer.byteLength(truncated, 'utf8') <= 7)
  assert.ok(!truncated.includes('\uFFFD'))
})

// ---------------------------------------------------------------------------
// 主进程控制器：版本 / 更新 / 商店
// ---------------------------------------------------------------------------

test('controller: standalone checkUpdate / openUpdate happy path', async () => {
  const fake = await startServer((req, res) => {
    if (req.url.startsWith('/api/v1/version')) {
      sendJson(res, 200, {
        channel: 'standalone',
        current: '1.6.1',
        published: true,
        available: true,
        version: '1.6.2',
        title: 'LSC 1.6.2',
        highlights: ['修复导出', '优化更新'],
        priority: 'recommended',
        downloadUrl: SYNTHETIC_DOWNLOAD_URL,
        storeTested: false,
        publishedAt: '2026-12-13T00:00:00Z',
      })
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  try {
    const { controller, opened } = makeController({
      env: { LSC_SUPPORT_API_URL: fake.url },
    })
    assert.deepStrictEqual(controller.getInfo(), {
      version: '1.6.1',
      channel: 'standalone',
      configured: true,
      inAppUpdateSupported: true,
    })
    const update = await controller.checkUpdate()
    assert.deepStrictEqual(update, {
      available: true,
      version: '1.6.2',
      title: 'LSC 1.6.2',
      highlights: ['修复导出', '优化更新'],
      priority: 'recommended',
      canInAppUpdate: false,
    })
    assert.ok(fake.requests[0].url.includes('channel=standalone'))
    assert.ok(fake.requests[0].url.includes('current=1.6.1'))
    assert.strictEqual(fake.requests[0].headers['user-agent'], 'LSC-App/1.6.1')
    assert.strictEqual(fake.requests[0].headers.cookie, undefined)
    await controller.openUpdate()
    assert.deepStrictEqual(opened, [SYNTHETIC_DOWNLOAD_URL])
  } finally {
    await fake.close()
  }
})

test('controller: standalone equal version / untrusted download URL', async () => {
  let mode = 'equal'
  const fake = await startServer((req, res) => {
    if (mode === 'equal') {
      sendJson(res, 200, {
        channel: 'standalone',
        published: true,
        available: true,
        version: '1.6.1',
        downloadUrl: SYNTHETIC_DOWNLOAD_URL,
        priority: 'important',
      })
    } else {
      sendJson(res, 200, {
        channel: 'standalone',
        published: true,
        available: true,
        version: '1.6.2',
        downloadUrl: 'https://127.0.0.1/lsc.exe',
        priority: 'important',
      })
    }
  })
  try {
    const { controller, opened } = makeController({ env: { LSC_SUPPORT_API_URL: fake.url } })
    assert.deepStrictEqual(await controller.checkUpdate(), { available: false })
    await expectReject(controller.openUpdate(), '请先检查更新')
    mode = 'untrusted'
    await expectReject(controller.checkUpdate(), '不可信')
    await expectReject(controller.openUpdate(), '请先检查更新')
    assert.deepStrictEqual(opened, [])
  } finally {
    await fake.close()
  }
})

test('controller: store channel requires storeTested and uses fixed deep link', async () => {
  let tested = false
  const fake = await startServer((req, res) => {
    sendJson(res, 200, {
      channel: 'store',
      published: true,
      available: tested,
      version: '1.6.2',
      title: '商店版 1.6.2',
      highlights: ['商店更新'],
      priority: 'important',
      downloadUrl: null,
      storeTested: tested,
    })
  })
  try {
    const { controller, opened } = makeController({
      windowsStore: true,
      env: { LSC_SUPPORT_API_URL: fake.url },
    })
    assert.strictEqual(controller.getInfo().channel, 'store')
    // 未标记实测：不声称有更新，也不误报已是最新；商店页仍可手动打开
    await expectReject(controller.checkUpdate(), '未标记为已实测')
    await controller.openUpdate()
    assert.deepStrictEqual(opened, [STORE_DEEP_LINK])
    tested = true
    const update = await controller.checkUpdate()
    assert.strictEqual(update.available, true)
    assert.strictEqual(update.version, '1.6.2')
    await controller.openUpdate()
    assert.deepStrictEqual(opened, [STORE_DEEP_LINK, STORE_DEEP_LINK])
  } finally {
    await fake.close()
  }
})

test('controller: store openUpdate fallback and works unconfigured', async () => {
  const opened = []
  let failFirst = true
  const { controller } = makeController({
    windowsStore: true,
    env: {},
    openExternal: async (url) => {
      opened.push(url)
      if (failFirst) {
        failFirst = false
        throw new Error('deep link failed')
      }
    },
  })
  assert.deepStrictEqual(controller.getInfo(), {
    version: '1.6.1',
    channel: 'store',
    configured: false,
    inAppUpdateSupported: false,
  })
  await controller.openUpdate()
  assert.deepStrictEqual(opened, [STORE_DEEP_LINK, STORE_WEB_URL])
  await expectReject(controller.checkUpdate(), '未配置更新服务')
})

test('controller: unconfigured standalone disables update/feedback but preview works', async () => {
  const { controller, userDataDir } = makeController({ env: {} })
  const logsDir = path.join(userDataDir, 'logs')
  fs.writeFileSync(
    path.join(logsDir, 'debug.log'),
    '2026-12-14T10:00:00.000Z [INFO] [App] ready\n',
    'utf8',
  )
  assert.strictEqual(controller.getInfo().configured, false)
  await expectReject(controller.checkUpdate(), '未配置更新服务')
  await expectReject(controller.openUpdate(), '请先检查更新')
  await expectReject(
    controller.submitFeedback({ kind: 'bug', description: '合成描述' }),
    '反馈服务未配置',
  )
  await expectReject(controller.listFeedback(true), '反馈服务未配置')
  assert.deepStrictEqual(await controller.listFeedback(false), [])
  const preview = controller.previewLogs()
  assert.ok(preview.includes('ready'))
})

test('controller: packaged app rejects http loopback config', () => {
  const { controller } = makeController({
    isPackaged: true,
    env: { LSC_SUPPORT_API_URL: 'http://127.0.0.1:8787' },
  })
  assert.strictEqual(controller.getInfo().configured, false)
})

test('controller: redirect / timeout / 500 / 429 / bad JSON are mapped safely', async () => {
  const second = await startServer((req, res) => sendJson(res, 200, { ok: true }))
  let mode = 'redirect'
  const fake = await startServer((req, res) => {
    if (mode === 'redirect') {
      res.writeHead(302, { Location: `${second.url}/redirected` })
      res.end()
    } else if (mode === '500') {
      sendJson(res, 500, { error: { code: 'internal_error', message: 'secret stack' } })
    } else if (mode === '429') {
      sendJson(res, 429, { error: { code: 'rate_limited', message: 'x' } }, { 'Retry-After': '60' })
    } else if (mode === 'badjson') {
      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end('not json')
    } else if (mode === 'hang') {
      // 不响应，触发超时
    }
  })
  try {
    const { controller } = makeController({
      env: { LSC_SUPPORT_API_URL: fake.url },
      requestTimeoutMs: 200,
    })
    mode = 'redirect'
    const redirectErr = await expectReject(controller.checkUpdate(), '重定向')
    assert.strictEqual(second.requests.length, 0, 'must not follow redirect')
    assert.ok(!redirectErr.message.includes('127.0.0.1'))
    mode = '500'
    await expectReject(controller.checkUpdate(), '暂时不可用')
    mode = '429'
    await expectReject(controller.checkUpdate(), '过于频繁')
    mode = 'badjson'
    await expectReject(controller.checkUpdate(), '无法识别')
    mode = 'hang'
    const started = Date.now()
    await expectReject(controller.checkUpdate(), '超时')
    assert.ok(Date.now() - started < 3000)
  } finally {
    await fake.close()
    await second.close()
  }
})

// ---------------------------------------------------------------------------
// 反馈提交 / 凭证 / 进度刷新
// ---------------------------------------------------------------------------

test('controller: submitFeedback validation and full flow', async () => {
  const feedbackId = 'a'.repeat(32)
  const token = 'tok_' + 'x'.repeat(40)
  const serverState = { status: 'new', reply: null, fixedVersion: null, updatedAt: '2026-12-14T01:02:03Z' }
  const fake = await startServer((req, res, entry) => {
    if (req.method === 'POST' && req.url === '/api/v1/feedback') {
      sendJson(res, 201, {
        id: feedbackId,
        token,
        status: 'new',
        createdAt: '2026-12-14T01:00:00Z',
      })
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${feedbackId}`) {
      if (req.headers['x-feedback-token'] !== token) {
        sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
        return
      }
      const body = {
        id: feedbackId,
        kind: 'bug',
        summary: '合成测试反馈',
        status: serverState.status,
        createdAt: '2026-12-14T01:00:00Z',
        updatedAt: serverState.updatedAt,
      }
      if (serverState.reply) body.reply = serverState.reply
      if (serverState.fixedVersion) body.fixedVersion = serverState.fixedVersion
      sendJson(res, 200, body)
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  try {
    const { controller, userDataDir } = makeController({ env: { LSC_SUPPORT_API_URL: fake.url } })
    const logsDir = path.join(userDataDir, 'logs')
    fs.writeFileSync(
      path.join(logsDir, 'debug.log'),
      [
        '2026-12-14T10:00:00.000Z [INFO] [App] starting',
        '2026-12-14T10:00:01.000Z [ERROR] [Backend] open C:\\Users\\Alice\\rec.mp4 failed token=abc123secret',
      ].join('\n'),
      'utf8',
    )
    // 未预览就附带日志必须拒绝
    await expectReject(
      controller.submitFeedback({
        kind: 'bug',
        description: 'ok',
        logs: '2026-12-14T10:00:00.000Z [INFO] [App] starting',
      }),
      '请先预览日志',
    )
    const preview = controller.previewLogs()
    assert.ok(!preview.includes('Alice'))
    assert.ok(!preview.includes('abc123secret'))
    assert.ok(preview.includes('<path>'))
    assert.ok(preview.includes('<redacted>'))

    // 校验：描述为空 / 超长 / 类型错误 / 联系方式超长
    await expectReject(controller.submitFeedback({ kind: 'bug', description: '   ' }), '不能为空')
    await expectReject(controller.submitFeedback({ kind: 'bug', description: 'x'.repeat(2001) }), '2000')
    await expectReject(controller.submitFeedback({ kind: 'spam', description: 'x' }), '类型')
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', contact: 'c'.repeat(121) }),
      'contact',
    )
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', category: 'c'.repeat(81) }),
      'category',
    )
    // 日志：与预览不一致拒绝 / 超过 256 KiB 拒绝
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', logs: preview + '\n2026-12-14 10:00:02 [INFO] lsc.x: extra' }),
      '不一致',
    )
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', logs: 'x'.repeat(256 * 1024 + 1) }),
      '256 KiB',
    )
    // 截图：数量 / 格式 / 魔数 / 大小
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', screenshots: [pngDataUrl(), pngDataUrl(), pngDataUrl(), pngDataUrl()] }),
      '3 张',
    )
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', screenshots: ['data:image/svg+xml;base64,PHN2Zz4='] }),
      'PNG/JPEG',
    )
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', screenshots: [jpegDataUrl().replace('data:image/jpeg', 'data:image/png')] }),
      'PNG/JPEG',
    )
    const oversizedPng = Buffer.concat([PNG_BYTES, Buffer.alloc(2 * 1024 * 1024)])
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: 'ok', screenshots: ['data:image/png;base64,' + oversizedPng.toString('base64')] }),
      '2 MiB',
    )
    assert.strictEqual(fake.requests.length, 0, 'invalid input must not reach network')

    // 成功提交：只返回 {id}，token 只在主进程保存；渲染层伪造字段不生效
    const result = await controller.submitFeedback({
      kind: 'bug',
      category: '录制',
      description: '合成测试反馈',
      contact: 'tester@example.com',
      logs: preview,
      screenshots: [pngDataUrl(), jpegDataUrl()],
      settings: { output_dir: 'C:\\secret' },
      version: '9.9.9',
      platform: 'evil',
      channel: 'store',
      token: 'forged',
    })
    assert.deepStrictEqual(result, { id: feedbackId })
    assert.ok(!JSON.stringify(result).includes(token))
    assert.strictEqual(fake.requests.length, 1)
    const sent = fake.requests[0]
    assert.strictEqual(sent.method, 'POST')
    const body = JSON.parse(sent.body)
    assert.strictEqual(body.version, '1.6.1')
    assert.strictEqual(body.platform, 'win32')
    assert.strictEqual(body.channel, 'standalone')
    assert.strictEqual(body.logs, preview)
    assert.strictEqual(body.screenshots.length, 2)
    assert.strictEqual(body.settings, undefined)
    assert.strictEqual(body.token, undefined)
    assert.ok(!sent.body.includes(token))

    // 本次预览已随提交消耗：不重新预览不得复用旧预览内容
    await expectReject(
      controller.submitFeedback({ kind: 'bug', description: '第二次', logs: preview }),
      '请先预览日志',
    )
    assert.strictEqual(fake.requests.length, 1)

    // 凭证加密落盘：按受信服务地址作用域存放，磁盘文件不含 token 明文
    const credDir = path.join(userDataDir, 'support', 'credentials')
    const credFiles = fs.readdirSync(credDir)
    assert.strictEqual(credFiles.length, 1)
    const rawCred = fs.readFileSync(path.join(credDir, credFiles[0]), 'utf8')
    assert.ok(!rawCred.includes(token), 'credential file must not contain plaintext token')
    assert.ok(rawCred.includes('tokenEnc'))
    assert.ok(rawCred.includes('ENC:'))

    // 本地清单不返回 token
    const localList = await controller.listFeedback(false)
    assert.strictEqual(localList.length, 1)
    assert.deepStrictEqual(localList[0], {
      id: feedbackId,
      kind: 'bug',
      summary: '合成测试反馈',
      status: 'new',
      createdAt: '2026-12-14T01:00:00Z',
    })
    assert.ok(!JSON.stringify(localList).includes(token))

    // 手动刷新：带私密凭证头查询并合并进度
    serverState.status = 'resolved'
    serverState.reply = '已修复，请更新'
    serverState.fixedVersion = '1.6.2'
    serverState.updatedAt = '2026-12-14T03:00:00Z'
    const refreshed = await controller.listFeedback(true)
    assert.strictEqual(refreshed[0].status, 'resolved')
    assert.strictEqual(refreshed[0].reply, '已修复，请更新')
    assert.strictEqual(refreshed[0].fixedVersion, '1.6.2')
    assert.strictEqual(refreshed[0].updatedAt, '2026-12-14T03:00:00Z')
    assert.ok(!JSON.stringify(refreshed).includes(token))
    const statusRequest = fake.requests.find((r) => r.method === 'GET')
    assert.strictEqual(statusRequest.headers['x-feedback-token'], token)
    // 刷新后本地缓存同步更新
    const afterRefresh = await controller.listFeedback(false)
    assert.strictEqual(afterRefresh[0].status, 'resolved')
    assert.strictEqual(afterRefresh[0].reply, '已修复，请更新')

    // 新控制器从磁盘加载加密凭证（token 可解密，列表不暴露）
    const second = makeController({ env: { LSC_SUPPORT_API_URL: fake.url }, userDataDir })
    const loaded = await second.controller.listFeedback(false)
    assert.strictEqual(loaded[0].id, feedbackId)
    assert.strictEqual(loaded[0].status, 'resolved')
    assert.ok(!JSON.stringify(loaded).includes(token))
  } finally {
    await fake.close()
  }
})

test('controller: refresh failure keeps local cache and 404 keeps entry', async () => {
  let mode = 'ok'
  let statusHits = 0
  const feedbackId = 'b'.repeat(32)
  const token = 'tok_' + 'y'.repeat(40)
  const fake = await startServer((req, res) => {
    if (req.method === 'POST') {
      sendJson(res, 201, { id: feedbackId, token, status: 'new', createdAt: '2026-12-14T01:00:00Z' })
      return
    }
    statusHits += 1
    if (mode === '404') {
      sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
      return
    }
    if (mode === '500') {
      sendJson(res, 500, { error: { code: 'internal_error', message: 'x' } })
      return
    }
    sendJson(res, 200, {
      id: feedbackId,
      kind: 'suggestion',
      summary: '新摘要',
      status: 'accepted',
      createdAt: '2026-12-14T01:00:00Z',
      updatedAt: '2026-12-14T02:00:00Z',
    })
  })
  try {
    const { controller, userDataDir } = makeController({ env: { LSC_SUPPORT_API_URL: fake.url } })
    await controller.submitFeedback({ kind: 'suggestion', description: '本地摘要' })
    // 404：保留本地记录，不报错
    mode = '404'
    const kept = await controller.listFeedback(true)
    assert.strictEqual(kept.length, 1)
    assert.strictEqual(kept[0].status, 'new')
    assert.strictEqual(statusHits, 1)
    // 500：刷新失败必须 reject，且不改本地缓存
    mode = '500'
    await expectReject(controller.listFeedback(true), '暂时不可用')
    assert.strictEqual((await controller.listFeedback(false))[0].status, 'new')
    // 正常刷新成功
    mode = 'ok'
    const updated = await controller.listFeedback(true)
    assert.strictEqual(updated[0].status, 'accepted')
    assert.strictEqual(updated[0].summary, '新摘要')

    // 网络断开（服务关闭）：刷新 reject，缓存保持上次成功状态
    await fake.close()
    await expectReject(controller.listFeedback(true), '无法连接')
    const cached = await controller.listFeedback(false)
    assert.strictEqual(cached[0].status, 'accepted')
    // 重新创建控制器（从磁盘读取）仍为 accepted
    const reloaded = makeController({ env: { LSC_SUPPORT_API_URL: fake.url }, userDataDir })
    assert.strictEqual((await reloaded.controller.listFeedback(false))[0].status, 'accepted')
  } finally {
    try {
      await fake.close()
    } catch {
      // 已关闭
    }
  }
})

test('controller: no crypto keeps credentials in memory only; malformed response rejected', async () => {
  let responseMode = 'ok'
  const fake = await startServer((req, res) => {
    if (responseMode === 'malformed') {
      sendJson(res, 201, { id: 'c'.repeat(32) })
      return
    }
    sendJson(res, 201, {
      id: 'c'.repeat(32),
      token: 'tok_' + 'z'.repeat(40),
      status: 'new',
      createdAt: '2026-12-14T01:00:00Z',
    })
  })
  try {
    const { controller, userDataDir, logs } = makeController({
      env: { LSC_SUPPORT_API_URL: fake.url },
      crypto: null,
    })
    const submitted = await controller.submitFeedback({ kind: 'other', description: '无加密环境' })
    assert.strictEqual(submitted.id, 'c'.repeat(32))
    const credDir = path.join(userDataDir, 'support', 'credentials')
    const persisted = fs.existsSync(credDir) ? fs.readdirSync(credDir) : []
    assert.strictEqual(persisted.length, 0, 'must not persist plaintext credentials')
    assert.strictEqual((await controller.listFeedback(false)).length, 1)
    assert.ok(logs.some(([, msg]) => msg.includes('系统加密不可用')))

    const { controller: bad } = makeController({ env: { LSC_SUPPORT_API_URL: fake.url } })
    responseMode = 'malformed'
    await expectReject(bad.submitFeedback({ kind: 'other', description: '响应异常' }), '无法识别')
    assert.strictEqual((await bad.listFeedback(false)).length, 0)
  } finally {
    await fake.close()
  }
})

test('supportValidation: summary and screenshot helpers', () => {
  const { makeFeedbackSummary, validateScreenshotDataUrl, charCount } = supportValidation
  assert.strictEqual(makeFeedbackSummary('  第一行\n\n第二行  '), '第一行 第二行')
  assert.ok(makeFeedbackSummary('字'.repeat(200)).endsWith('…'))
  assert.strictEqual(validateScreenshotDataUrl(pngDataUrl()).ok, true)
  assert.strictEqual(validateScreenshotDataUrl(jpegDataUrl()).ok, true)
  assert.strictEqual(validateScreenshotDataUrl('data:image/gif;base64,R0lGODlh').ok, false)
  assert.strictEqual(validateScreenshotDataUrl(pngDataUrl().replace('iVBOR', 'AAAA')).ok, false)
  assert.strictEqual(charCount('😀😀'), 2)
})

test('supportClient: response size limit and redirect rejection', async () => {
  const big = await startServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify({ data: 'x'.repeat(5000) }))
  })
  try {
    await expectReject(
      supportClient.requestSupportJson(`${big.url}/x`, { maxResponseBytes: 1024 }),
      '过大',
    )
    // 非回环 HTTP 直接拒绝
    await expectReject(supportClient.requestSupportJson('http://example.com/x'), '不受信任')
    await expectReject(supportClient.requestSupportJson('ftp://example.com/x'), '不合法')
  } finally {
    await big.close()
  }
})

test('supportCredentials: traversal-safe disk format and public projection', () => {
  const dir = makeTempDir('lsc-cred-')
  const file = path.join(dir, 'support', 'feedback-credentials.json')
  const entry = {
    id: 'd'.repeat(32),
    token: 'tok_' + 'q'.repeat(40),
    kind: 'bug',
    summary: '摘要',
    status: 'new',
    createdAt: '2026-12-14T00:00:00Z',
  }
  assert.strictEqual(supportCredentials.saveCredentialEntries(file, [entry], fakeCrypto), true)
  const loaded = supportCredentials.loadCredentialEntries(file, fakeCrypto)
  assert.strictEqual(loaded.length, 1)
  assert.strictEqual(loaded[0].token, entry.token)
  const pub = supportCredentials.toPublicFeedback(loaded[0])
  assert.ok(!('token' in pub))
  assert.ok(!JSON.stringify(pub).includes(entry.token))
  // 无解密能力 / 损坏文件返回空而不是抛错
  assert.deepStrictEqual(supportCredentials.loadCredentialEntries(file, null), [])
  fs.writeFileSync(file, '{broken', 'utf8')
  assert.deepStrictEqual(supportCredentials.loadCredentialEntries(file, fakeCrypto), [])
  // 无加密能力不落盘
  assert.strictEqual(supportCredentials.saveCredentialEntries(file, [entry], null), false)
})



test('supportLogs: platform credentials, unclosed quotes, auth headers and bare live paths', () => {
  const { sanitizeLogForPreview, sanitizeLogLine } = supportLogs
  const raw = [
    '2026-12-14 10:00:00 [INFO] lsc.test: cookie ttwid=TTWID_SECRET_VALUE; sessionid_ss=SESSIONID_SS_SECRET; odin_tt=ODIN_TT_SECRET',
    '2026-12-14 10:00:00 [INFO] lsc.test: headers {"ttwid":"TTWID_JSON_SECRET","sessionid_ss":"SESSIONID_JSON_SECRET","msToken":"MSTOKEN_JSON_SECRET","a_bogus":"ABOGUS_JSON_SECRET"}',
    '2026-12-14 10:00:00 [INFO] lsc.test: response auth_header="Bearer AUTH_HEADER_SECRET" cookie_header=cookie_header_value=COOKIE_HEADER_SECRET; path=/',
    '2026-12-14 10:00:00 [INFO] lsc.test: auth_header: Bearer bearer with space secret; other=ok',
    '2026-12-14 10:00:00 [INFO] lsc.test: cookie=UNCLOSED_QUOTE_SECRET" trailing-other',
    '2026-12-14 10:00:00 [INFO] lsc.test: value="unclosed quote secret rest of line',
    '2026-12-14 10:00:00 [INFO] lsc.test: open live.douyin.com/123456789?foo=DOUYIN_PATH_SECRET failed',
    '2026-12-14 10:00:00 [INFO] lsc.test: get https://www.bilibili.com/video/BV1xx?buvid=URL_QUERY_SECRET',
    '2026-12-14 10:00:00 [INFO] lsc.test: passport_csrf_token=PASSPORT_CSRF_SECRET; udb_uid=UDB_UID_SECRET; udb_guid=UDB_GUID_SECRET; DedeUserID=DEDEUSERID_SECRET',
    '2026-12-14 10:00:00 [INFO] lsc.test: bili_jct=BILI_JCT_SECRET; SESSDATA=SESSDATA_SECRET; DedeUserID__ckMd5=CKMD5_SECRET; buvid3=BUVID3_SECRET',
    '2026-12-14 10:00:00 [INFO] lsc.test: mstoken=MSTOKEN_LOWER_SECRET&a_bogus=ABOGUS_LOWER_SECRET',
    '2026-12-14 10:00:00 [INFO] lsc.test: x-secsdk-csrf-token=XSECSDK_SECRET, sec-ch-ua: ok',
    '2026-12-14 10:00:00 [INFO] lsc.test: {"SessionId":"MIXED_SESSION_SECRET","AUTH_HEADER":"MIXED_AUTH_SECRET","Cookie_Header":"MIXED_COOKIE_SECRET"}',
    '2026-12-14 10:00:00 [INFO] lsc.test: Cookie: ok=1; bili_jct=COOKIE_HEADER_BILI; SESSDATA=COOKIE_HEADER_SESS; DedeUserID=COOKIE_HEADER_DEDE',
    '2026-12-14 10:00:00 [INFO] lsc.test: set-cookie: sid=SET_COOKIE_SECRET; Path=/; HttpOnly',
    '2026-12-14 10:00:00 [INFO] lsc.test: referer=https://live.bilibili.com/123456?x=REFERER_SECRET',
    '2026-12-14 10:00:00 [INFO] lsc.test: 普通诊断信息：录制开始 quality=原画 crf=23',
  ].join('\n')
  const out = sanitizeLogForPreview(raw)
  for (const leak of [
    'TTWID_SECRET_VALUE', 'SESSIONID_SS_SECRET', 'ODIN_TT_SECRET',
    'TTWID_JSON_SECRET', 'SESSIONID_JSON_SECRET', 'MSTOKEN_JSON_SECRET', 'ABOGUS_JSON_SECRET',
    'AUTH_HEADER_SECRET', 'COOKIE_HEADER_SECRET', 'bearer with space secret',
    'UNCLOSED_QUOTE_SECRET', 'unclosed quote secret rest of line',
    'DOUYIN_PATH_SECRET', '123456789', 'URL_QUERY_SECRET',
    'PASSPORT_CSRF_SECRET', 'UDB_UID_SECRET', 'UDB_GUID_SECRET', 'DEDEUSERID_SECRET',
    'BILI_JCT_SECRET', 'SESSDATA_SECRET', 'CKMD5_SECRET', 'BUVID3_SECRET',
    'MSTOKEN_LOWER_SECRET', 'ABOGUS_LOWER_SECRET', 'XSECSDK_SECRET',
    'MIXED_SESSION_SECRET', 'MIXED_AUTH_SECRET', 'MIXED_COOKIE_SECRET',
    'COOKIE_HEADER_BILI', 'COOKIE_HEADER_SESS', 'COOKIE_HEADER_DEDE',
    'SET_COOKIE_SECRET', 'REFERER_SECRET',
  ]) {
    assert.ok(!out.includes(leak), `preview leaked ${leak}:\n${out}`)
  }
  // 未闭合引号行与无法安全脱敏的认证头行整行丢弃
  assert.ok(!out.includes('UNCLOSED_QUOTE_SECRET'))
  assert.ok(!out.includes('auth_header: Bearer'))
  // 安全诊断行仍然保留
  assert.ok(out.includes('普通诊断信息：录制开始 quality=原画 crf=23'))
  assert.ok(out.includes('live.douyin.com/<id>') || out.includes('<url>'))
  // 安全闸：即便一行只含未知后缀但引号正常，也必须要么打码要么丢弃，不能保留原值
  assert.strictEqual(sanitizeLogLine('2026-12-14 10:00:00 [INFO] lsc.test: value="half'), '')
})

test('supportLogs: safe diagnostic lines remain intact and preview text is exact', () => {
  const { sanitizeLogForPreview } = supportLogs
  const safeLines = [
    '2026-12-14T10:00:00.000Z [INFO] [App] starting',
    '2026-12-14 10:00:00 [INFO] lsc.server: listening on port 9876',
    '2026-12-14 10:00:00 [INFO] lsc.test: export clip done quality=origin crf=23',
    '2026-12-14 10:00:00 [WARNING] lsc.test: retry attempt 3/5',
  ]
  const out = sanitizeLogForPreview(safeLines.join('\n'))
  assert.strictEqual(out, safeLines.join('\n'))
  // 空输入 / 非 allowlist 输入
  assert.strictEqual(sanitizeLogForPreview('plain text without level'), '')
})


test('controller: partial refresh failure keeps successes and failed entries; all-fail rejects', async () => {
  const idA = 'a3'.repeat(16)
  const idB = 'b4'.repeat(16)
  const tokenA = 'tokA_' + 'c'.repeat(36)
  const tokenB = 'tokB_' + 'd'.repeat(36)
  let idAFail = false
  let idBFail = false
  const server = await startServer((req, res, entry) => {
    if (req.method === 'POST') {
      const body = JSON.parse(entry.body || '{}')
      if (body.description === '第二条') {
        sendJson(res, 201, { id: idB, token: tokenB, status: 'new', createdAt: '2026-12-14T02:00:00Z' })
      } else {
        sendJson(res, 201, { id: idA, token: tokenA, status: 'new', createdAt: '2026-12-14T01:00:00Z' })
      }
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${idA}`) {
      if (idAFail) {
        sendJson(res, 500, { error: { code: 'internal_error', message: 'x' } })
        return
      }
      sendJson(res, 200, {
        id: idA, kind: 'bug', summary: '第一条', status: 'resolved',
        createdAt: '2026-12-14T01:00:00Z', updatedAt: '2026-12-14T03:00:00Z', reply: '已修复',
      })
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${idB}`) {
      if (idBFail) {
        sendJson(res, 503, { error: { code: 'unavailable', message: 'x' } })
        return
      }
      sendJson(res, 200, {
        id: idB, kind: 'bug', summary: '第二条', status: 'accepted',
        createdAt: '2026-12-14T02:00:00Z', updatedAt: '2026-12-14T04:00:00Z',
      })
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  try {
    const userDataDir = makeTempDir('lsc-partial-ud-')
    const env = { LSC_SUPPORT_API_URL: server.url }
    const { controller, logs } = makeController({ env, userDataDir })
    await controller.submitFeedback({ kind: 'bug', description: '第一条' })
    await controller.submitFeedback({ kind: 'bug', description: '第二条' })

    // 第一条成功、第二条失败：保留成功合并（idA=resolved），失败项保留旧记录（idB=new），不整表丢弃
    idBFail = true
    const partial = await controller.listFeedback(true)
    assert.strictEqual(partial.find((x) => x.id === idA).status, 'resolved')
    assert.strictEqual(partial.find((x) => x.id === idB).status, 'new')
    assert.ok(logs.some(([, msg]) => msg.includes('部分失败')))

    // 全部失败：明确 reject；本地旧记录保持不变
    idAFail = true
    await expectReject(controller.listFeedback(true), '暂时不可用')
    const afterAllFail = await controller.listFeedback(false)
    assert.strictEqual(afterAllFail.find((x) => x.id === idA).status, 'resolved')
    assert.strictEqual(afterAllFail.find((x) => x.id === idB).status, 'new')

    // 恢复后两条都成功刷新
    idAFail = false
    idBFail = false
    const recovered = await controller.listFeedback(true)
    assert.strictEqual(recovered.find((x) => x.id === idA).status, 'resolved')
    assert.strictEqual(recovered.find((x) => x.id === idB).status, 'accepted')

    // 成功结果已持久化（新控制器读盘）
    const reloaded = makeController({ env, userDataDir })
    const persisted = await reloaded.controller.listFeedback(false)
    assert.strictEqual(persisted.find((x) => x.id === idB).status, 'accepted')
  } finally {
    await server.close()
  }
})

test('controller: same-second feedback updates produce distinguishable updatedAt signatures', async () => {
  const id = 'e5'.repeat(16)
  const token = 'tok_' + 'f'.repeat(40)
  let status = 'processing'
  let updateCount = 0
  const server = await startServer((req, res) => {
    if (req.method === 'POST') {
      sendJson(res, 201, { id, token, status: 'new', createdAt: '2026-12-14T01:00:00Z' })
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${id}`) {
      updateCount += 1
      sendJson(res, 200, {
        id, kind: 'bug', summary: '签名测试', status,
        createdAt: '2026-12-14T01:00:00Z', updatedAt: `2026-12-14T01:00:00.${String(updateCount).padStart(6, '0')}Z`,
      })
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  try {
    const { controller } = makeController({ env: { LSC_SUPPORT_API_URL: server.url } })
    await controller.submitFeedback({ kind: 'bug', description: '签名测试' })
    status = 'processing'
    const first = await controller.listFeedback(true)
    status = 'resolved'
    const second = await controller.listFeedback(true)
    assert.notStrictEqual(first[0].updatedAt, second[0].updatedAt)
    assert.strictEqual(second[0].status, 'resolved')
  } finally {
    await server.close()
  }
})


test('supportLogs: bare-domain query/fragment, single-quote and bracket boundaries never leak canary', () => {
  const { sanitizeLogForPreview, sanitizeLogLine } = supportLogs
  const prefix = '2026-12-25 10:00:00 [INFO] lsc.test: '
  const cases = [
    'open live.douyin.com?foo=QA_CANARY',
    'api.live.bilibili.com?x=QA_CANARY',
    "token='PART1;QA_CANARY",
    "token='PART1,QA_CANARY",
    'ttwid=foo]QA_CANARY',
    'open live.douyin.com#room=QA_CANARY',
    'open www.bilibili.com?sessionid=QA_CANARY',
  ]
  const out = sanitizeLogForPreview(cases.map((c) => prefix + c).join('\n'))
  assert.ok(!out.includes('QA_CANARY'), 'preview leaked QA_CANARY:\n' + out)
  assert.ok(!out.includes('PART1'), 'preview leaked PART1:\n' + out)
  // 每条含凭据/直播路径的行要么整行丢弃，要么从敏感值隐藏到行末
  for (const line of out.split('\n').filter(Boolean)) {
    assert.ok(line.includes('<url>') || line.includes('<redacted>'), 'unsafe leftover line: ' + line)
  }
  // 未闭合单引号整行隐藏到行末，不含后缀
  assert.strictEqual(
    sanitizeLogLine(prefix + "token='PART1;QA_CANARY suffix"),
    prefix + 'token=<redacted>',
  )
  assert.strictEqual(
    sanitizeLogLine(prefix + 'ttwid=foo]QA_CANARY tail'),
    prefix + 'ttwid=<redacted>',
  )
  // 安全诊断行保持原样，可正常预览上传
  const safe = prefix + 'plain diagnostic line quality=origin crf=23 ready'
  assert.strictEqual(sanitizeLogForPreview(safe), safe)
})

async function waitFor(predicate, timeoutMs = 2500) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (predicate()) return true
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  return false
}

test('controller: no published / failure / withdrawal invalidates download cache', async () => {
  let mode = 'ok'
  const fake = await startServer((req, res) => {
    const requestedChannel = new URL(req.url, 'http://localhost').searchParams.get('channel') || 'standalone'
    if (mode === 'ok') {
      sendJson(res, 200, {
        channel: requestedChannel,
        published: true,
        available: true,
        version: '1.6.2',
        title: 'LSC 1.6.2',
        highlights: ['修复'],
        priority: 'recommended',
        downloadUrl: SYNTHETIC_DOWNLOAD_URL,
        storeTested: false,
      })
      return
    }
    if (mode === 'nopub') {
      sendJson(res, 200, {
        channel: requestedChannel,
        published: false,
        available: false,
        version: null,
        downloadUrl: null,
        storeTested: false,
      })
      return
    }
    if (mode === 'error500') {
      sendJson(res, 500, { error: { code: 'internal_error', message: 'x' } })
      return
    }
    if (mode === 'untrusted') {
      sendJson(res, 200, {
        channel: requestedChannel,
        published: true,
        available: true,
        version: '1.6.3',
        downloadUrl: 'https://127.0.0.1/lsc.exe',
        storeTested: false,
      })
      return
    }
    if (mode === 'equal') {
      sendJson(res, 200, {
        channel: requestedChannel,
        published: true,
        available: false,
        version: '1.6.1',
        downloadUrl: SYNTHETIC_DOWNLOAD_URL,
        storeTested: false,
      })
      return
    }
  })
  try {
    const env = { LSC_SUPPORT_API_URL: fake.url }
    const { controller, opened } = makeController({ env })
    mode = 'ok'
    assert.strictEqual((await controller.checkUpdate()).available, true)
    await controller.openUpdate()
    assert.deepStrictEqual(opened, [SYNTHETIC_DOWNLOAD_URL])

    // 无已发布版本：必须 reject 提示，不能返回 available:false 假装已是最新；旧缓存失效
    mode = 'nopub'
    await expectReject(controller.checkUpdate(), '暂无已发布版本')
    await expectReject(controller.openUpdate(), '请先检查更新')

    // 成功检查后再遇服务失败：旧缓存必须失效
    mode = 'ok'
    assert.strictEqual((await controller.checkUpdate()).available, true)
    mode = 'error500'
    await expectReject(controller.checkUpdate(), '暂时不可用')
    await expectReject(controller.openUpdate(), '请先检查更新')

    // 成功检查后下载地址不可信：旧缓存失效且不缓存新地址
    mode = 'ok'
    assert.strictEqual((await controller.checkUpdate()).available, true)
    mode = 'untrusted'
    await expectReject(controller.checkUpdate(), '不可信')
    await expectReject(controller.openUpdate(), '请先检查更新')

    // 成功检查后版本撤回/不高于当前：旧缓存失效（此处才是真正的已是最新）
    mode = 'ok'
    assert.strictEqual((await controller.checkUpdate()).available, true)
    mode = 'equal'
    assert.deepStrictEqual(await controller.checkUpdate(), { available: false })
    await expectReject(controller.openUpdate(), '请先检查更新')

    // 缓存的下载链接绑定受信服务地址：切换服务地址后禁止继续打开旧服务链接
    mode = 'ok'
    assert.strictEqual((await controller.checkUpdate()).available, true)
    env.LSC_SUPPORT_API_URL = 'http://127.0.0.1:9'
    await expectReject(controller.openUpdate(), '请先检查更新')
    assert.deepStrictEqual(opened, [SYNTHETIC_DOWNLOAD_URL])

    // 商店渠道：无发布/未实测均不误报已最新，固定商店深链仍可用
    const store = makeController({ windowsStore: true, env: { LSC_SUPPORT_API_URL: fake.url } })
    mode = 'nopub'
    await expectReject(store.controller.checkUpdate(), '已实测')
    await store.controller.openUpdate()
    assert.deepStrictEqual(store.opened, [STORE_DEEP_LINK])
    mode = 'ok'
    const untestedStore = await startServer((req, res) => {
      sendJson(res, 200, {
        channel: 'store',
        published: true,
        available: false,
        version: '1.6.2',
        storeTested: false,
      })
    })
    try {
      const store2 = makeController({ windowsStore: true, env: { LSC_SUPPORT_API_URL: untestedStore.url } })
      await expectReject(store2.controller.checkUpdate(), '未标记为已实测')
    } finally {
      await untestedStore.close()
    }
  } finally {
    await fake.close()
  }
})

test('controller: credential scope isolation across trusted service origins', async () => {
  const idA = 'a1'.repeat(16)
  const idB = 'b2'.repeat(16)
  const tokenA = 'tokA_' + 'a'.repeat(36)
  const tokenB = 'tokB_' + 'b'.repeat(36)
  const serverA = await startServer((req, res, entry) => {
    if (req.method === 'POST') {
      sendJson(res, 201, { id: idA, token: tokenA, status: 'new', createdAt: '2026-12-14T01:00:00Z' })
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${idA}`) {
      if (req.headers['x-feedback-token'] !== tokenA) {
        sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
        return
      }
      sendJson(res, 200, {
        id: idA,
        kind: 'bug',
        summary: 'A 服务反馈',
        status: 'accepted',
        createdAt: '2026-12-14T01:00:00Z',
        updatedAt: '2026-12-14T03:00:00Z',
      })
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  const serverB = await startServer((req, res) => {
    if (req.method === 'POST') {
      sendJson(res, 201, { id: idB, token: tokenB, status: 'new', createdAt: '2026-12-14T02:00:00Z' })
      return
    }
    sendJson(res, 200, {
      id: req.url.endsWith(idB) ? idB : idA,
      kind: 'bug',
      summary: 'B 服务反馈',
      status: 'new',
      createdAt: '2026-12-14T02:00:00Z',
      updatedAt: '2026-12-14T02:00:00Z',
    })
  })
  try {
    const userDataDir = makeTempDir('lsc-scope-ud-')
    const env = { LSC_SUPPORT_API_URL: serverA.url }
    const first = makeController({ env, userDataDir })
    await first.controller.submitFeedback({ kind: 'bug', description: 'A 服务反馈' })
    assert.deepStrictEqual((await first.controller.listFeedback(false)).map((x) => x.id), [idA])

    // 切换到另一受信服务地址：看不到 A 的本地记录，刷新也不会把 A 的 id/token 发给 B
    env.LSC_SUPPORT_API_URL = serverB.url
    assert.deepStrictEqual(await first.controller.listFeedback(false), [])
    assert.deepStrictEqual(await first.controller.listFeedback(true), [])
    assert.strictEqual(serverB.requests.length, 0)

    await first.controller.submitFeedback({ kind: 'bug', description: 'B 服务反馈' })
    assert.deepStrictEqual((await first.controller.listFeedback(false)).map((x) => x.id), [idB])
    assert.ok(serverB.requests.every((r) => !r.url.includes(idA)))
    assert.ok(serverB.requests.every((r) => r.headers['x-feedback-token'] === undefined))

    // 新控制器回到 A：只加载 A 作用域凭证并只向 A 发 tokenA
    env.LSC_SUPPORT_API_URL = serverA.url
    const backToA = makeController({ env, userDataDir })
    const listA = await backToA.controller.listFeedback(false)
    assert.deepStrictEqual(listA.map((x) => x.id), [idA])
    const refreshedA = await backToA.controller.listFeedback(true)
    assert.strictEqual(refreshedA[0].status, 'accepted')
    assert.ok(!JSON.stringify(refreshedA).includes(tokenA))
    const getA = serverA.requests.filter((r) => r.method === 'GET')
    assert.strictEqual(getA.length, 1)
    assert.strictEqual(getA[0].url, `/api/v1/feedback/${idA}`)
    assert.strictEqual(getA[0].headers['x-feedback-token'], tokenA)

    // 两个作用域各自一个凭证文件，均不含明文 token
    const credDir = path.join(userDataDir, 'support', 'credentials')
    const files = fs.readdirSync(credDir)
    assert.strictEqual(files.length, 2)
    for (const file of files) {
      const raw = fs.readFileSync(path.join(credDir, file), 'utf8')
      assert.ok(!raw.includes(tokenA) && !raw.includes(tokenB))
    }

    // 未配置服务地址：不加载任何作用域凭证，刷新明确拒绝
    const unconfigured = makeController({ env: {}, userDataDir })
    assert.deepStrictEqual(await unconfigured.controller.listFeedback(false), [])
    await expectReject(unconfigured.controller.listFeedback(true), '反馈服务未配置')
    assert.strictEqual(serverA.requests.filter((r) => r.method === 'GET').length, 1)
    assert.strictEqual(serverB.requests.filter((r) => r.method === 'GET').length, 0)
  } finally {
    await serverA.close()
    await serverB.close()
  }
})

test('controller: concurrent refresh merges by id without losing concurrent submit', async () => {
  const idA = 'a1'.repeat(16)
  const idB = 'b2'.repeat(16)
  const tokenA = 'tokA_' + 'a'.repeat(36)
  const tokenB = 'tokB_' + 'b'.repeat(36)
  let getACalls = 0
  const server = await startServer((req, res, entry) => {
    if (req.method === 'POST') {
      const body = JSON.parse(entry.body || '{}')
      if (body.description === '并发提交的新反馈') {
        sendJson(res, 201, { id: idB, token: tokenB, status: 'new', createdAt: '2026-12-14T02:00:00Z' })
      } else {
        sendJson(res, 201, { id: idA, token: tokenA, status: 'new', createdAt: '2026-12-14T01:00:00Z' })
      }
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${idA}`) {
      getACalls += 1
      const call = getACalls
      if (call === 1) {
        // 第一次刷新：慢慢返回旧状态 processing T2
        setTimeout(() => {
          sendJson(res, 200, {
            id: idA,
            kind: 'bug',
            summary: '并发规范',
            status: 'processing',
            createdAt: '2026-12-14T01:00:00Z',
            updatedAt: '2026-12-14T02:00:00Z',
            reply: '旧状态',
          })
        }, 250)
      } else if (call === 2) {
        // 并发刷新中的旧响应：与 T3 同秒（updatedAt 相同）但晚到，不得覆盖新状态
        setTimeout(() => {
          sendJson(res, 200, {
            id: idA,
            kind: 'bug',
            summary: '并发规范',
            status: 'accepted',
            createdAt: '2026-12-14T01:00:00Z',
            updatedAt: '2026-12-14T03:00:00Z',
            reply: '较旧状态',
          })
        }, 250)
      } else {
        // 并发刷新中的新响应：T3 先到
        sendJson(res, 200, {
          id: idA,
          kind: 'bug',
          summary: '并发规范',
          status: 'resolved',
          createdAt: '2026-12-14T01:00:00Z',
          updatedAt: '2026-12-14T03:00:00Z',
          reply: '最新状态',
        })
      }
      return
    }
    if (req.method === 'GET' && req.url === `/api/v1/feedback/${idB}`) {
      sendJson(res, 200, {
        id: idB,
        kind: 'suggestion',
        summary: '并发提交的新反馈',
        status: 'accepted',
        createdAt: '2026-12-14T02:00:00Z',
        updatedAt: '2026-12-14T04:00:00Z',
      })
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  try {
    const userDataDir = makeTempDir('lsc-concurrent-ud-')
    const env = { LSC_SUPPORT_API_URL: server.url }
    const { controller } = makeController({ env, userDataDir })
    await controller.submitFeedback({ kind: 'bug', description: '并发规范' })

    // 刷新进行中提交新反馈：刷新结束不得用旧快照覆盖丢失新凭证
    const refresh1 = controller.listFeedback(true)
    assert.ok(await waitFor(() => getACalls === 1))
    const submittedB = await controller.submitFeedback({ kind: 'suggestion', description: '并发提交的新反馈' })
    assert.strictEqual(submittedB.id, idB)
    const afterRefresh1 = await refresh1
    assert.ok(afterRefresh1.some((item) => item.id === idA && item.status === 'processing'))
    assert.ok(afterRefresh1.some((item) => item.id === idB && item.status === 'new'))
    assert.ok((await controller.listFeedback(false)).some((item) => item.id === idB))

    // 并发两次刷新乱序返回：晚到的旧响应不得覆盖已拿到的新状态
    const refresh2 = controller.listFeedback(true)
    assert.ok(await waitFor(() => getACalls === 2))
    const refresh3 = controller.listFeedback(true)
    const latest = await refresh3
    const stale = await refresh2
    for (const list of [latest, stale, await controller.listFeedback(false)]) {
      const itemA = list.find((item) => item.id === idA)
      assert.ok(itemA)
      assert.strictEqual(itemA.status, 'resolved')
      assert.strictEqual(itemA.reply, '最新状态')
      assert.ok(list.some((item) => item.id === idB))
    }

    // 持久化结果合并了 A 的新状态与并发提交的 B（重新加载验证）
    const reloaded = makeController({ env, userDataDir })
    const list = await reloaded.controller.listFeedback(false)
    const itemA = list.find((item) => item.id === idA)
    const itemB = list.find((item) => item.id === idB)
    assert.strictEqual(itemA.status, 'resolved')
    assert.strictEqual(itemB.status, 'accepted')
    const raw = fs.readFileSync(
      path.join(userDataDir, 'support', 'credentials', fs.readdirSync(path.join(userDataDir, 'support', 'credentials'))[0]),
      'utf8',
    )
    assert.ok(!raw.includes(tokenA) && !raw.includes(tokenB))
  } finally {
    await server.close()
  }
})

test('controller: persist failure keeps previous credential file and memory entries', async () => {
  let postCount = 0
  const server = await startServer((req, res) => {
    if (req.method === 'POST') {
      postCount += 1
      const id = String(postCount).repeat(32).slice(0, 32)
      sendJson(res, 201, { id, token: `tok_${postCount}_` + 'k'.repeat(36), status: 'new', createdAt: `2026-12-14T0${postCount}:00:00Z` })
      return
    }
    sendJson(res, 404, { error: { code: 'not_found', message: 'x' } })
  })
  try {
    const userDataDir = makeTempDir('lsc-persist-fail-')
    let failEncrypt = false
    const crypto = {
      encrypt: (plain) => {
        if (failEncrypt) throw new Error('encrypt failed')
        return fakeCrypto.encrypt(plain)
      },
      decrypt: fakeCrypto.decrypt,
    }
    const { controller, logs } = makeController({ env: { LSC_SUPPORT_API_URL: server.url }, userDataDir, crypto })
    await controller.submitFeedback({ kind: 'bug', description: '第一条' })
    const credDir = path.join(userDataDir, 'support', 'credentials')
    const credFile = path.join(credDir, fs.readdirSync(credDir)[0])
    const before = fs.readFileSync(credFile, 'utf8')

    failEncrypt = true
    await controller.submitFeedback({ kind: 'bug', description: '第二条' })
    // 旧凭证文件保持完整、未被删除或改动
    assert.strictEqual(fs.existsSync(credFile), true)
    assert.strictEqual(fs.readFileSync(credFile, 'utf8'), before)
    assert.strictEqual(fs.readdirSync(credDir).filter((n) => n.endsWith('.tmp')).length, 0)
    // 本次会话内存中两条都保留
    assert.strictEqual((await controller.listFeedback(false)).length, 2)
    assert.ok(logs.some(([, msg]) => msg.includes('旧凭证文件已保留')))
    // 新控制器（加密可用）仍能读取旧文件中第一条，不会因失败而丢文件
    failEncrypt = false
    const reloaded = makeController({ env: { LSC_SUPPORT_API_URL: server.url }, userDataDir })
    const loaded = await reloaded.controller.listFeedback(false)
    assert.strictEqual(loaded.length, 1)
    assert.strictEqual(loaded[0].summary, '第一条')
  } finally {
    await server.close()
  }
})

test('supportBuildConfig: build-time defines and safe typeof fallback', () => {
  const buildConfig = require(path.join(buildDir, 'supportBuildConfig.js'))
  const defines = buildConfig.buildSupportMainDefines({
    LSC_SUPPORT_API_URL: '  https://support.example.com  ',
    LSC_SUPPORT_DOWNLOAD_HOSTS: ' downloads.example.com , cdn.example.com ',
    LSC_SUPPORT_ADMIN_KEY: 'ADMIN_SECRET_SHOULD_NOT_BE_BAKED',
    LSC_WS_TOKEN: 'TOKEN_SHOULD_NOT_BE_BAKED',
  })
  assert.deepStrictEqual(defines, {
    __LSC_SUPPORT_API_URL__: '"https://support.example.com"',
    __LSC_SUPPORT_DOWNLOAD_HOSTS__: '"downloads.example.com , cdn.example.com"',
    __LSC_STORE_BUILD__: 'false',
  })
  assert.ok(!JSON.stringify(defines).includes('ADMIN_SECRET'))
  assert.ok(!JSON.stringify(defines).includes('TOKEN_SHOULD_NOT'))
  assert.deepStrictEqual(buildConfig.buildSupportMainDefines({}), {
    __LSC_SUPPORT_API_URL__: '""',
    __LSC_SUPPORT_DOWNLOAD_HOSTS__: '""',
    __LSC_STORE_BUILD__: 'false',
  })

  // Store 构建标记只接受显式 "1" / "true"（大小写不敏感），其余一律 false
  assert.strictEqual(buildConfig.isStoreBuildEnv({ LSC_STORE_BUILD: '1' }), true)
  assert.strictEqual(buildConfig.isStoreBuildEnv({ LSC_STORE_BUILD: 'true' }), true)
  assert.strictEqual(buildConfig.isStoreBuildEnv({ LSC_STORE_BUILD: 'TRUE' }), true)
  assert.strictEqual(buildConfig.isStoreBuildEnv({}), false)
  assert.strictEqual(buildConfig.isStoreBuildEnv({ LSC_STORE_BUILD: '0' }), false)
  const storeDefines = buildConfig.buildSupportMainDefines({
    LSC_SUPPORT_API_URL: 'https://support.example.com',
    LSC_STORE_BUILD: '1',
  })
  assert.strictEqual(storeDefines.__LSC_STORE_BUILD__, 'true')
  // preload 只注入 Store 构建标记，不注入任何服务地址或域名
  assert.deepStrictEqual(buildConfig.buildSupportPreloadDefines({}), {
    __LSC_STORE_BUILD__: 'false',
  })
  assert.deepStrictEqual(
    buildConfig.buildSupportPreloadDefines({
      LSC_STORE_BUILD: '1',
      LSC_SUPPORT_API_URL: 'https://support.example.com',
      LSC_SUPPORT_DOWNLOAD_HOSTS: 'downloads.example.com',
    }),
    { __LSC_STORE_BUILD__: 'true' },
  )

  // 未经 Vite define（直接 tsc 输出）：typeof 安全降级为未配置，不抛 ReferenceError
  assert.strictEqual(supportConfig.getBuildTimeSupportApiUrl(), '')
  assert.strictEqual(supportConfig.getBuildTimeSupportDownloadHosts(), '')
  assert.strictEqual(supportConfig.resolveSupportApiInput({}), '')
  assert.deepStrictEqual(supportConfig.resolveDownloadHostsInput({}), [])

  // 用 esbuild 按 Vite define 同口径替换常量，验证注入后的实际运行行为
  const repoRoot = path.resolve(__dirname, '..')
  const esbuild = require(path.join(repoRoot, 'lsc-electron', 'node_modules', 'esbuild'))
  const sourcePath = path.join(repoRoot, 'lsc-electron', 'electron', 'supportConfig.ts')
  const built = esbuild.buildSync({
    entryPoints: [sourcePath],
    bundle: false,
    write: false,
    format: 'cjs',
    platform: 'node',
    target: 'node18',
    define: defines,
  })
  const code = built.outputFiles[0].text
  assert.ok(!code.includes('__LSC_SUPPORT_API_URL__'))
  const tempFile = path.join(makeTempDir('lsc-baked-'), 'supportConfig.cjs')
  fs.writeFileSync(tempFile, code, 'utf8')
  const baked = require(tempFile)
  assert.strictEqual(baked.getBuildTimeSupportApiUrl(), 'https://support.example.com')
  assert.strictEqual(baked.getBuildTimeSupportDownloadHosts(), 'downloads.example.com , cdn.example.com')
  assert.strictEqual(baked.resolveSupportApiInput({}), 'https://support.example.com')
  // 运行时环境变量仍可覆盖构建期默认值（本地调试/运维覆盖）
  assert.strictEqual(
    baked.resolveSupportApiInput({ LSC_SUPPORT_API_URL: 'https://override.example.com' }),
    'https://override.example.com',
  )
  assert.deepStrictEqual(baked.resolveDownloadHostsInput({}), ['downloads.example.com', 'cdn.example.com'])
  assert.deepStrictEqual(
    baked.resolveDownloadHostsInput({ LSC_SUPPORT_DOWNLOAD_HOSTS: 'runtime.example.com' }),
    ['runtime.example.com'],
  )
  assert.deepStrictEqual(
    baked.resolveSupportApiBaseUrl(baked.getBuildTimeSupportApiUrl(), { isPackaged: true }),
    { configured: true, baseUrl: 'https://support.example.com' },
  )
  // define 为空串时视为未配置，保持禁用行为
  const emptyBuilt = esbuild.buildSync({
    entryPoints: [sourcePath],
    bundle: false,
    write: false,
    format: 'cjs',
    platform: 'node',
    target: 'node18',
    define: buildConfig.buildSupportMainDefines({}),
  })
  const emptyBaked = require(
    (() => {
      const f = path.join(makeTempDir('lsc-baked-empty-'), 'supportConfig.cjs')
      fs.writeFileSync(f, emptyBuilt.outputFiles[0].text, 'utf8')
      return f
    })(),
  )
  assert.strictEqual(emptyBaked.resolveSupportApiInput({}), '')
  assert.deepStrictEqual(emptyBaked.resolveDownloadHostsInput({}), [])

  // Store 构建：__LSC_STORE_BUILD__ 烘焙为 true，运行时 isBuildTimeStoreBuild() 为真
  const storeBuilt = esbuild.buildSync({
    entryPoints: [sourcePath],
    bundle: false,
    write: false,
    format: 'cjs',
    platform: 'node',
    target: 'node18',
    define: storeDefines,
  })
  const storeBakedFile = path.join(makeTempDir('lsc-baked-store-'), 'supportConfig.cjs')
  fs.writeFileSync(storeBakedFile, storeBuilt.outputFiles[0].text, 'utf8')
  const storeBaked = require(storeBakedFile)
  assert.strictEqual(storeBaked.isBuildTimeStoreBuild(), true)
  assert.strictEqual(baked.isBuildTimeStoreBuild(), false)
})

test('supportCredentials: save failure preserves previous file and cleans temp', () => {
  const dir = makeTempDir('lsc-cred-fail-')
  const file = path.join(dir, 'support', 'credentials', 'scope.json')
  const entryA = {
    id: 'a'.repeat(32),
    token: 'tok_' + 'a'.repeat(40),
    kind: 'bug',
    summary: '第一条',
    status: 'new',
    createdAt: '2026-12-14T01:00:00Z',
  }
  const entryB = { ...entryA, id: 'b'.repeat(32), token: 'tok_' + 'b'.repeat(40), summary: '第二条' }
  assert.strictEqual(supportCredentials.saveCredentialEntries(file, [entryA], fakeCrypto), true)
  const before = fs.readFileSync(file, 'utf8')

  // 加密阶段抛错：旧文件保持不变
  const brokenCrypto = {
    encrypt: () => {
      throw new Error('encrypt failed')
    },
    decrypt: fakeCrypto.decrypt,
  }
  assert.strictEqual(supportCredentials.saveCredentialEntries(file, [entryA, entryB], brokenCrypto), false)
  assert.strictEqual(fs.readFileSync(file, 'utf8'), before)

  // rename 失败：不得删除旧凭证文件，仅清理临时文件
  const originalRename = fs.renameSync
  fs.renameSync = () => {
    throw new Error('target locked')
  }
  try {
    assert.strictEqual(supportCredentials.saveCredentialEntries(file, [entryB], fakeCrypto), false)
  } finally {
    fs.renameSync = originalRename
  }
  assert.strictEqual(fs.readFileSync(file, 'utf8'), before)
  assert.deepStrictEqual(
    fs.readdirSync(path.dirname(file)).filter((name) => name.includes('.tmp')),
    [],
  )
  const loaded = supportCredentials.loadCredentialEntries(file, fakeCrypto)
  assert.strictEqual(loaded.length, 1)
  assert.strictEqual(loaded[0].token, entryA.token)
})

// ---------------------------------------------------------------------------
// 独立版应用内更新器：下载 / 校验 / 取消 / Store 裁剪
// ---------------------------------------------------------------------------

function sha256Hex(buffer) {
  return crypto.createHash('sha256').update(buffer).digest('hex')
}

function makeUpdater(updatesDir, overrides = {}) {
  const states = []
  const logs = []
  let launched = null
  const updater = createStandaloneUpdater({
    updatesDir,
    isPackaged: overrides.isPackaged === undefined ? false : overrides.isPackaged,
    userAgent: overrides.userAgent || (() => 'LSC-App/1.6.2'),
    allowedDownloadHosts: overrides.allowedDownloadHosts || (() => []),
    onStateChange: (state) => states.push(state),
    log: (level, message) => logs.push([level, message]),
    launchInstaller:
      overrides.launchInstaller ||
      (async (installerPath, args) => {
        launched = { installerPath, args }
      }),
    allowLoopbackForTest: overrides.allowLoopbackForTest === true,
    stallTimeoutMs: overrides.stallTimeoutMs || 5000,
    maxBytes: overrides.maxBytes,
  })
  return { updater, states, logs, getLaunched: () => launched }
}

test('standaloneUpdater: loopback download verifies PE + sha256, reports progress, installs with silent args', async () => {
  assert.strictEqual(IN_APP_UPDATE_SUPPORTED, true)
  const installerBytes = Buffer.concat([
    Buffer.from('MZ'),
    Buffer.from('fake-inno-setup-payload-'.repeat(200), 'utf8'),
  ])
  const sha = sha256Hex(installerBytes)
  const server = await startServer((req, res) => {
    if (req.url === '/dl/lsc-setup-1.7.0.exe') {
      res.writeHead(200, {
        'Content-Type': 'application/octet-stream',
        'Content-Length': String(installerBytes.length),
      })
      // 分块写出：保证进度回调与流式落盘都真实走一遍
      let offset = 0
      const chunkSize = 1024
      const tick = () => {
        if (offset >= installerBytes.length) {
          res.end()
          return
        }
        const chunk = installerBytes.subarray(offset, offset + chunkSize)
        offset += chunk.length
        res.write(chunk)
        setTimeout(tick, 5)
      }
      tick()
      return
    }
    res.statusCode = 404
    res.end()
  })
  const updatesDir = makeTempDir('lsc-updater-ok-')
  const { updater, states, getLaunched } = makeUpdater(updatesDir, { allowLoopbackForTest: true })
  try {
    const ready = await updater.startDownload({
      version: '1.7.0',
      installerUrl: `${server.url}/dl/lsc-setup-1.7.0.exe`,
      installerSha256: sha,
      installerSize: installerBytes.length,
    })
    assert.strictEqual(ready.phase, 'ready')
    assert.strictEqual(ready.version, '1.7.0')
    assert.strictEqual(ready.percent, 100)
    assert.strictEqual(ready.receivedBytes, installerBytes.length)
    assert.strictEqual(ready.totalBytes, installerBytes.length)
    const downloadingStates = states.filter((s) => s.phase === 'downloading')
    assert.ok(downloadingStates.length >= 1, 'expected downloading progress state')
    assert.ok(
      downloadingStates.some((s) => s.receivedBytes > 0 && s.percent !== null && s.percent <= 100),
      'progress state must carry receivedBytes and percent',
    )
    assert.ok(states.some((s) => s.phase === 'verifying'), 'expected verifying state')
    assert.ok(states.some((s) => s.phase === 'ready' && s.percent === 100), 'expected ready state')
    assert.strictEqual(server.requests[0].headers['user-agent'], 'LSC-App/1.6.2')
    assert.strictEqual(server.requests[0].headers['accept-encoding'], 'identity')
    // .part 已原子重命名为最终 .exe，内容与摘要一致
    assert.deepStrictEqual(fs.readdirSync(updatesDir), ['lsc-setup-1.7.0.exe'])
    const saved = fs.readFileSync(path.join(updatesDir, 'lsc-setup-1.7.0.exe'))
    assert.strictEqual(sha256Hex(saved), sha)
    assert.strictEqual(updater.getState().phase, 'ready')

    await updater.installReady('1.7.0')
    const launched = getLaunched()
    assert.ok(launched, 'launchInstaller must be called')
    assert.deepStrictEqual(launched.args, [...INSTALLER_ARGS])
    assert.deepStrictEqual(launched.args, [
      '/SP-',
      '/SILENT',
      '/CLOSEAPPLICATIONS',
      '/NORESTART',
      '/LAUNCHAFTERUPDATE',
    ])
    assert.strictEqual(path.dirname(path.resolve(launched.installerPath)), path.resolve(updatesDir))
    assert.strictEqual(updater.getState().phase, 'installing')
  } finally {
    await server.close()
  }
})

test('standaloneUpdater: rejects sha256 mismatch and non-MZ payloads and cleans .part files', async () => {
  const mzBytes = Buffer.concat([Buffer.from('MZ'), Buffer.alloc(2048, 0x42)])
  const nonMzBytes = Buffer.concat([Buffer.from('PK'), Buffer.alloc(2048, 0x43)])
  const nonMzSha = sha256Hex(nonMzBytes)
  const server = await startServer((req, res) => {
    const body = req.url === '/badmagic' ? nonMzBytes : mzBytes
    res.writeHead(200, {
      'Content-Type': 'application/octet-stream',
      'Content-Length': String(body.length),
    })
    res.end(body)
  })
  const updatesDir = makeTempDir('lsc-updater-reject-')
  const { updater, states } = makeUpdater(updatesDir, { allowLoopbackForTest: true })
  try {
    // SHA-256 不匹配：拒绝并删除临时 .part
    await expectReject(
      updater.startDownload({
        version: '1.7.0',
        installerUrl: `${server.url}/sha`,
        installerSha256: '0'.repeat(64),
        installerSize: mzBytes.length,
      }),
      '完整性校验失败',
    )
    assert.deepStrictEqual(fs.readdirSync(updatesDir), [], 'sha mismatch must clean .part')
    assert.strictEqual(updater.getState().phase, 'error')
    assert.ok(updater.getState().error.includes('完整性校验失败'))

    // 非 MZ 文件头（即便摘要完全匹配）：拒绝并删除临时 .part
    await expectReject(
      updater.startDownload({
        version: '1.7.0',
        installerUrl: `${server.url}/badmagic`,
        installerSha256: nonMzSha,
        installerSize: nonMzBytes.length,
      }),
      '格式校验失败',
    )
    assert.deepStrictEqual(fs.readdirSync(updatesDir), [], 'bad PE magic must clean .part')
    assert.strictEqual(updater.getState().phase, 'error')
    assert.ok(states.some((s) => s.phase === 'error'))

    // 非法输入在发网络请求前就被拒绝
    await expectReject(
      updater.startDownload({
        version: '1.7.0',
        installerUrl: 'http://downloads.example.com/lsc.exe',
        installerSha256: nonMzSha,
      }),
      '地址不可信',
    )
    await expectReject(
      updater.startDownload({
        version: '1.7.0',
        installerUrl: `${server.url}/sha`,
        installerSha256: 'not-a-sha',
      }),
      '校验信息无效',
    )
    assert.strictEqual(server.requests.length, 2, 'invalid targets must not reach network')
  } finally {
    await server.close()
  }
})

test('supportConfig: controlled installer redirect whitelist', () => {
  const { validateInstallerRedirectUrl } = supportConfig
  const ok = (url, initialHost, allowedHosts = []) =>
    validateInstallerRedirectUrl(url, initialHost, allowedHosts).ok
  // GitHub 官方发布资产重定向放行
  assert.strictEqual(
    ok('https://objects.githubusercontent.com/github-production-release-asset/abc', 'github.com'),
    true,
  )
  assert.strictEqual(
    ok('https://release-assets.githubusercontent.com/github-production-release-asset/abc', 'github.com'),
    true,
  )
  assert.strictEqual(ok('https://github-releases.githubusercontent.com/abc', 'github.com'), true)
  // 允许列表域名（含子域名）放行
  assert.strictEqual(
    ok('https://downloads.example.com/lsc.exe', 'github.com', ['downloads.example.com']),
    true,
  )
  assert.strictEqual(
    ok('https://cdn.downloads.example.com/lsc.exe', 'github.com', ['downloads.example.com']),
    true,
  )
  // 内网 / 回环 / 非常规数字 IP / 明文 HTTP / 凭证 / 片段 一律拒绝
  for (const bad of [
    'http://objects.githubusercontent.com/x',
    'http://downloads.example.com/lsc.exe',
    'https://127.0.0.1/lsc.exe',
    'https://10.0.0.5/lsc.exe',
    'https://192.168.1.5/lsc.exe',
    'https://[::1]/lsc.exe',
    'https://localhost/lsc.exe',
    'https://134744072/lsc.exe',
    'https://downloads.example.com/lsc.exe#frag',
    'https://u:p@downloads.example.com/lsc.exe',
    'https://downloads.example.com:1234/lsc.exe',
  ]) {
    assert.strictEqual(ok(bad, 'github.com', ['downloads.example.com']), false, bad)
  }
  // 未知第三方：配置了允许列表时拒绝
  assert.strictEqual(
    ok('https://evil.example.net/lsc.exe', 'github.com', ['downloads.example.com']),
    false,
  )
  assert.strictEqual(
    ok('https://objects.githubusercontent.com/x', 'example.net', ['downloads.example.com']),
    false,
  )
  // 未配置允许列表时按公网 HTTPS 放行（与 validateDownloadUrl 同口径）
  assert.strictEqual(ok('https://evil.example.net/lsc.exe', 'github.com', []), true)
})

test('standaloneUpdater: redirect to non-whitelisted host is rejected', async () => {
  const redirectServer = await startServer((req, res) => {
    res.writeHead(302, { Location: 'https://evil.example.net/lsc-setup-1.7.0.exe' })
    res.end()
  })
  const updatesDir = makeTempDir('lsc-updater-redirect-')
  const { updater } = makeUpdater(updatesDir, {
    allowLoopbackForTest: true,
    allowedDownloadHosts: () => ['downloads.example.com'],
  })
  try {
    await expectReject(
      updater.startDownload({
        version: '1.7.0',
        installerUrl: `${redirectServer.url}/dl`,
        installerSha256: 'a'.repeat(64),
      }),
      '地址不可信',
    )
    assert.deepStrictEqual(fs.readdirSync(updatesDir), [], 'rejected redirect must not leave files')
    assert.strictEqual(updater.getState().phase, 'error')
  } finally {
    await redirectServer.close()
  }
})

test('standaloneUpdater: cancelDownload cleans .part and invalidate drops ready state', async () => {
  const slowBytes = Buffer.concat([Buffer.from('MZ'), Buffer.alloc(256 * 1024, 0x41)])
  const slowSha = sha256Hex(slowBytes)
  const fastBytes = Buffer.concat([Buffer.from('MZ'), Buffer.alloc(2048, 0x42)])
  const fastSha = sha256Hex(fastBytes)
  const nextBytes = Buffer.concat([Buffer.from('MZ'), Buffer.alloc(1024, 0x43)])
  const nextSha = sha256Hex(nextBytes)
  let slowRequestSeen = false
  let pendingSlowResponse = null
  let fastServeCount = 0
  const server = await startServer((req, res) => {
    if (req.url === '/slow') {
      slowRequestSeen = true
      res.writeHead(200, {
        'Content-Type': 'application/octet-stream',
        'Content-Length': String(slowBytes.length),
      })
      res.write(slowBytes.subarray(0, 4096))
      pendingSlowResponse = res
      return
    }
    if (req.url === '/fast') {
      fastServeCount += 1
      const body = fastServeCount === 1 ? fastBytes : nextBytes
      res.writeHead(200, {
        'Content-Type': 'application/octet-stream',
        'Content-Length': String(body.length),
      })
      res.end(body)
      return
    }
    res.statusCode = 404
    res.end()
  })
  const updatesDir = makeTempDir('lsc-updater-cancel-')
  const { updater } = makeUpdater(updatesDir, { allowLoopbackForTest: true })
  try {
    const pending = updater.startDownload({
      version: '1.7.0',
      installerUrl: `${server.url}/slow`,
      installerSha256: slowSha,
      installerSize: slowBytes.length,
    })
    assert.ok(
      await waitFor(
        () =>
          slowRequestSeen &&
          updater.getState().receivedBytes > 0 &&
          fs.readdirSync(updatesDir).some((name) => name.endsWith('.part')),
      ),
      'slow download should start and create .part',
    )
    await updater.cancelDownload()
    const cancelled = await pending
    assert.strictEqual(cancelled.phase, 'cancelled')
    assert.strictEqual(updater.getState().phase, 'cancelled')
    assert.deepStrictEqual(
      fs.readdirSync(updatesDir).filter((name) => name.endsWith('.part')),
      [],
      'cancelDownload must remove .part',
    )
    if (pendingSlowResponse) {
      try {
        pendingSlowResponse.destroy()
      } catch {
        // 忽略
      }
    }

    // 下载成功进入 ready；invalidate 后不得再安装旧包
    const ready = await updater.startDownload({
      version: '1.7.0',
      installerUrl: `${server.url}/fast`,
      installerSha256: fastSha,
      installerSize: fastBytes.length,
    })
    assert.strictEqual(ready.phase, 'ready')
    assert.ok(fs.existsSync(path.join(updatesDir, 'lsc-setup-1.7.0.exe')))
    updater.invalidate()
    assert.strictEqual(updater.getState().phase, 'idle')
    await expectReject(updater.installReady('1.7.0'), '尚未就绪')

    // 后续新版本下载必须清掉旧版本残留的 .exe/.part
    const nextReady = await updater.startDownload({
      version: '1.7.1',
      installerUrl: `${server.url}/fast`,
      installerSha256: nextSha,
      installerSize: nextBytes.length,
    })
    assert.strictEqual(nextReady.phase, 'ready')
    assert.deepStrictEqual(fs.readdirSync(updatesDir), ['lsc-setup-1.7.1.exe'])
  } finally {
    await server.close()
  }
})

test('controller: in-app download lifecycle, cache invalidation and store-channel rejection', async () => {
  const installerBytes = Buffer.concat([Buffer.from('MZ'), Buffer.alloc(4096, 0x5a)])
  const installerSha = sha256Hex(installerBytes)
  const PUBLIC_INSTALLER_URL = 'https://downloads.example.com/lsc-setup-1.7.0.exe'
  const PUBLIC_DOWNLOAD_URL = 'https://downloads.example.com/lsc-setup-1.7.0.exe'
  let mode = 'update'
  const versionServer = await startServer((req, res) => {
    const channel = new URL(req.url, 'http://localhost').searchParams.get('channel') || 'standalone'
    if (mode === 'equal') {
      sendJson(res, 200, {
        channel,
        published: true,
        available: false,
        version: '1.6.1',
        downloadUrl: channel === 'standalone' ? PUBLIC_DOWNLOAD_URL : null,
        storeTested: true,
      })
      return
    }
    if (channel === 'store') {
      sendJson(res, 200, {
        channel: 'store',
        published: true,
        available: true,
        version: '1.7.0',
        title: '商店版 1.7.0',
        priority: 'recommended',
        downloadUrl: null,
        storeTested: true,
      })
      return
    }
    sendJson(res, 200, {
      channel: 'standalone',
      published: true,
      available: true,
      version: '1.7.0',
      title: 'LSC 1.7.0',
      priority: 'recommended',
      downloadUrl: PUBLIC_DOWNLOAD_URL,
      installerUrl: PUBLIC_INSTALLER_URL,
      installerSha256: installerSha,
      installerSize: installerBytes.length,
      storeTested: false,
    })
  })
  try {
    const calls = { start: [], cancel: 0, install: [], invalidate: 0 }
    const idleState = {
      phase: 'idle',
      receivedBytes: 0,
      totalBytes: null,
      percent: null,
      bytesPerSecond: null,
    }
    const fakeUpdater = {
      startDownload: async (target) => {
        calls.start.push(target)
        return {
          phase: 'ready',
          version: target.version,
          receivedBytes: target.installerSize || 1,
          totalBytes: target.installerSize || 1,
          percent: 100,
          bytesPerSecond: null,
        }
      },
      cancelDownload: async () => {
        calls.cancel += 1
      },
      invalidate: () => {
        calls.invalidate += 1
      },
      installReady: async (version) => {
        calls.install.push(version)
      },
      getState: () => idleState,
    }
    const { controller } = makeController({
      env: {
        LSC_SUPPORT_API_URL: versionServer.url,
        LSC_SUPPORT_DOWNLOAD_HOSTS: 'downloads.example.com',
      },
      updater: fakeUpdater,
    })
    assert.strictEqual(controller.getInfo().inAppUpdateSupported, true)
    const update = await controller.checkUpdate()
    assert.strictEqual(update.available, true)
    assert.strictEqual(update.canInAppUpdate, true)
    assert.strictEqual(update.installerSize, installerBytes.length)
    // 安装包直链与 SHA-256 只留在主进程，不返回渲染层
    const serialized = JSON.stringify(update)
    assert.ok(!serialized.includes(installerSha))
    assert.ok(!serialized.includes('downloads.example.com'))

    const downloading = await controller.startUpdateDownload()
    assert.strictEqual(downloading.phase, 'ready')
    assert.strictEqual(calls.start.length, 1)
    assert.deepStrictEqual(calls.start[0], {
      version: '1.7.0',
      installerUrl: PUBLIC_INSTALLER_URL,
      installerSha256: installerSha,
      installerSize: installerBytes.length,
    })
    await controller.cancelUpdateDownload()
    assert.strictEqual(calls.cancel, 1)
    await controller.installDownloadedUpdate()
    assert.deepStrictEqual(calls.install, ['1.7.0'])
    assert.strictEqual(controller.getUpdateDownloadState().phase, 'idle')

    // 再次 checkUpdate：先失效旧下载缓存与已下载安装包
    const invalidateBefore = calls.invalidate
    const cachedBefore = calls.start.length
    mode = 'equal'
    assert.deepStrictEqual(await controller.checkUpdate(), { available: false })
    assert.strictEqual(calls.invalidate, invalidateBefore + 1)
    await expectReject(controller.startUpdateDownload(), '请先检查更新')
    await expectReject(controller.installDownloadedUpdate(), '请先检查更新')
    assert.strictEqual(calls.start.length, cachedBefore)

    // Store 渠道 / Store 构建：应用内更新不可用，且下载与安装强制拒绝
    mode = 'update'
    const variants = [
      { name: 'windowsStore', windowsStore: true, isStoreBuild: false },
      { name: 'isStoreBuild', windowsStore: false, isStoreBuild: true },
    ]
    for (const variant of variants) {
      const { controller: storeController } = makeController({
        windowsStore: variant.windowsStore,
        isStoreBuild: variant.isStoreBuild,
        env: {
          LSC_SUPPORT_API_URL: versionServer.url,
          LSC_SUPPORT_DOWNLOAD_HOSTS: 'downloads.example.com',
        },
      })
      const info = storeController.getInfo()
      assert.strictEqual(info.inAppUpdateSupported, false, variant.name)
      const storeUpdate = await storeController.checkUpdate()
      assert.strictEqual(storeUpdate.available, true, variant.name)
      assert.notStrictEqual(storeUpdate.canInAppUpdate, true, variant.name)
      await expectReject(storeController.startUpdateDownload(), '不支持应用内更新', variant.name)
      await expectReject(storeController.installDownloadedUpdate(), '不支持应用内更新', variant.name)
      await expectReject(storeController.cancelUpdateDownload(), '不支持应用内更新', variant.name)
      assert.throws(() => storeController.getUpdateDownloadState(), /不支持应用内更新/, variant.name)
    }
  } finally {
    await versionServer.close()
  }
})

test('standaloneUpdater.storeStub: inert Store build stub without download/install code', () => {
  const stub = require(path.join(buildDir, 'standaloneUpdater.storeStub.js'))
  assert.strictEqual(stub.IN_APP_UPDATE_SUPPORTED, false)
  assert.strictEqual(stub.createStandaloneUpdater(), null)
  const stubSource = fs.readFileSync(
    path.join(REPO_ROOT, 'lsc-electron', 'electron', 'standaloneUpdater.storeStub.ts'),
    'utf8',
  )
  for (const forbidden of (
    ['child_process', '/LAUNCHAFTERUPDATE', 'https://', 'createWriteStream', '__LSC_STORE_BUILD__']
  )) {
    assert.ok(!stubSource.includes(forbidden), forbidden)
  }
})

async function main() {
  let failed = 0
  for (const [name, fn] of tests) {
    try {
      await fn()
      console.log(`PASS ${name}`)
    } catch (err) {
      failed += 1
      console.error(`FAIL ${name}`)
      console.error(err && err.stack ? err.stack : String(err))
    }
  }
  for (const dir of tempRoots) {
    try {
      fs.rmSync(dir, { recursive: true, force: true })
    } catch {
      // 清理失败不影响结果
    }
  }
  if (failed > 0) {
    console.error(`${failed} test(s) failed`)
    process.exit(1)
  }
  console.log(`ALL ${tests.length} DESKTOP SUPPORT TESTS PASSED`)
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err))
  process.exit(1)
})
