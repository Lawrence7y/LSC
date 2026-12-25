'use strict'

/**
 * 管理台前端集成驱动：在 happy-dom 中加载真实 admin.html + admin.js，
 * 对接真实运行中的支持服务（本地回环 + 临时 DB）。只操作合成数据。
 */
const assert = require('assert')
const fs = require('fs')
const path = require('path')

const STATIC_DIR = process.env.ADMIN_STATIC_DIR
const BASE_URL = process.env.ADMIN_BASE_URL
const ADMIN_KEY = process.env.ADMIN_KEY
const NODE_MODULES = process.env.ADMIN_NODE_MODULES
if (!STATIC_DIR || !BASE_URL || !ADMIN_KEY || !NODE_MODULES) {
  console.error('missing env')
  process.exit(2)
}
const { Window } = require(path.join(NODE_MODULES, 'happy-dom'))

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

async function waitFor(predicate, timeoutMs = 5000, label = 'condition') {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (await predicate()) return
    await sleep(15)
  }
  throw new Error('timeout waiting for ' + label)
}

async function setupWindow() {
  const window = new Window({
    url: BASE_URL + '/admin',
    settings: {
      disableJavaScriptEvaluation: false,
      disableJavaScriptFileLoading: true,
      disableLocalFileLoading: false,
    },
  })
  const html = fs.readFileSync(path.join(STATIC_DIR, 'admin.html'), 'utf8')
  window.document.write(html)

  let cookieHeader = ''
  const realFetch = async (url, init = {}) => {
    const target = typeof url === 'string' && url.startsWith('/') ? BASE_URL + url : String(url)
    const headers = Object.assign({}, init.headers || {})
    if (cookieHeader) headers.Cookie = cookieHeader
    const res = await fetch(target, { ...init, headers, redirect: 'manual' })
    const setCookie = res.headers.get('set-cookie')
    if (setCookie) {
      const pair = setCookie.split(';')[0]
      if (pair.startsWith('lsc_admin_session=')) cookieHeader = pair
    }
    return res
  }

  window.fetch = realFetch
  window.confirm = () => true
  window.alert = () => {}
  window.scrollTo = () => {}

  const code = fs.readFileSync(path.join(STATIC_DIR, 'admin.js'), 'utf8')
  window.eval(code)
  window.document.dispatchEvent(new window.Event('DOMContentLoaded'))
  return { window, getCookie: () => cookieHeader }
}

function feedbackButton(doc, id) {
  return doc.querySelector('#feedback-list .feedback-item[data-feedback-id="' + id + '"]')
}

function activeFeedbackId(doc) {
  const active = doc.querySelector('#feedback-list .feedback-item.active')
  return active ? active.getAttribute('data-feedback-id') : null
}

function detailId(doc) {
  return doc.getElementById('feedback-detail').getAttribute('data-feedback-id')
}

async function waitDetailLoaded(doc, id, label) {
  await waitFor(
    () => detailId(doc) === id && doc.getElementById('feedback-update-form') && doc.getElementById('feedback-reply'),
    5000,
    label || ('detail loaded ' + id),
  )
}

async function clickFeedback(window, id) {
  const doc = window.document
  await waitFor(() => feedbackButton(doc, id), 5000, 'button for ' + id)
  feedbackButton(doc, id).dispatchEvent(new window.Event('click', { bubbles: true }))
}

async function login(window) {
  const doc = window.document
  await waitFor(() => doc.getElementById('login-view'), 4000, 'login view')
  doc.getElementById('admin-key').value = ADMIN_KEY
  doc.getElementById('login-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => doc.getElementById('app-view').hidden === false, 4000, 'app view visible')
  await waitFor(() => doc.getElementById('feedback-list') && doc.getElementById('feedback-list').children.length > 0, 4000, 'feedback list loaded')
}

async function main() {
  const { window, getCookie } = await setupWindow()
  const doc = window.document
  const apiUrl = BASE_URL
  const authHeaders = { Authorization: 'Bearer ' + ADMIN_KEY, 'Content-Type': 'application/json' }

  // 准备 5 条反馈 + 1 条发布记录（合成数据）
  const ids = []
  for (let i = 0; i < 5; i++) {
    const res = await fetch(apiUrl + '/api/v1/feedback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: i % 2 ? 'suggestion' : 'bug',
        category: 'cat' + i,
        description: '合成 UI 测试反馈 ' + i,
        contact: 'tester' + i + '@example.com',
        logs: '2026-12-14 10:00:00 [INFO] lsc.test: ui harness line ' + i,
        screenshots: [],
        version: '1.6.1',
        platform: 'win32',
        channel: 'standalone',
      }),
    })
    assert.strictEqual(res.status, 201)
    const body = await res.json()
    ids.push(body.id)
  }
  const descById = {}
  ids.forEach((id, i) => { descById[id] = '合成 UI 测试反馈 ' + i })
  const relRes = await fetch(apiUrl + '/api/v1/admin/releases', {
    method: 'POST',
    headers: authHeaders,
    body: JSON.stringify({ channel: 'standalone', version: '1.6.2', title: '旧标题', highlights: ['旧要点'], priority: 'normal', downloadUrl: 'https://downloads.example.com/lsc-1.6.2.exe', storeTested: false, status: 'published' }),
  })
  assert.strictEqual(relRes.status, 201)
  const release = await relRes.json()
  const originalPublishedAt = release.publishedAt
  assert.ok(originalPublishedAt, 'release has publishedAt')

  await login(window)
  const baseFetch = window.fetch
  assert.ok(doc.getElementById('feedback-page-info').textContent.includes('共 5 条'), 'pager total 5')

  const A = ids[0]
  const B = ids[1]
  const C = ids[2]

  // --- MUST DO 2：延迟 PATCH 保存 A -> 立即选中 B -> A 返回不得覆盖 B 的详情/高亮/输入 ---
  await clickFeedback(window, A)
  await waitDetailLoaded(doc, A, 'detail A loaded')
  doc.getElementById('feedback-status').value = 'accepted'
  doc.getElementById('feedback-reply').value = 'A 延迟保存内容'

  const patchState = { started: false, finished: false, count: 0 }
  const getBState = { started: false }
  window.fetch = async (url, init = {}) => {
    const method = (init && init.method) || 'GET'
    if (typeof url === 'string' && method === 'PATCH' && url === '/api/v1/admin/feedback/' + A) {
      patchState.started = true
      patchState.count += 1
      await sleep(450)
      const res = await baseFetch(url, init)
      patchState.finished = true
      return res
    }
    if (typeof url === 'string' && method === 'GET' && url === '/api/v1/admin/feedback/' + B) {
      getBState.started = true
      await sleep(250)
    }
    return baseFetch(url, init)
  }

  doc.getElementById('feedback-update-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => patchState.started, 3000, 'A PATCH started')

  // A 的 PATCH 在途时切换到 B
  await clickFeedback(window, B)
  // 加载 B 详情期间：旧 A 表单必须立即移除，不能继续编辑上一条
  assert.strictEqual(doc.getElementById('feedback-update-form'), null, 'old A form removed while loading B')
  await waitFor(() => getBState.started, 3000, 'B detail GET started')
  assert.strictEqual(doc.getElementById('feedback-update-form'), null, 'no editable old form during B loading')
  await waitDetailLoaded(doc, B, 'detail B loaded after switch')
  // 在 B 的表单里输入尚未保存的内容
  doc.getElementById('feedback-status').value = 'resolved'
  doc.getElementById('feedback-reply').value = 'B 正在输入未保存'

  // 等待 A 的延迟 PATCH 返回并完成其 loadFeedback
  await waitFor(() => patchState.finished, 4000, 'A PATCH finished')
  await sleep(350)

  // 高亮、详情、正在输入的内容都必须仍属 B
  assert.strictEqual(activeFeedbackId(doc), B, 'list highlight remains B')
  assert.strictEqual(detailId(doc), B, 'detail remains B after stale A response')
  assert.strictEqual(doc.getElementById('feedback-reply').value, 'B 正在输入未保存', 'B unsaved input preserved')
  assert.ok(doc.getElementById('feedback-detail').textContent.includes(descById[B]), 'B description shown')
  assert.ok(!doc.getElementById('feedback-detail').textContent.includes(descById[A]), 'A detail not shown')
  assert.strictEqual(patchState.count, 1, 'A PATCH sent once')
  // A 的保存确实生效（服务器端可查）
  const adminA = await (await fetch(apiUrl + '/api/v1/admin/feedback/' + A, { headers: authHeaders })).json()
  assert.strictEqual(adminA.reply, 'A 延迟保存内容')
  assert.strictEqual(adminA.status, 'accepted')
  // 之后列表数据也反映了 A 的更新（但当前详情仍为 B）
  await waitFor(() => {
    const btn = feedbackButton(doc, A)
    return btn && btn.textContent.includes('accepted')
  }, 4000, 'A list status refreshed')
  assert.strictEqual(detailId(doc), B, 'detail still B after list refresh')
  assert.strictEqual(doc.getElementById('feedback-reply').value, 'B 正在输入未保存', 'B input still preserved after list refresh')
  window.fetch = baseFetch

  // --- 延迟 PATCH 失败（旧错误）不得影响已切换到的 B ---
  await clickFeedback(window, A)
  await waitDetailLoaded(doc, A, 'detail A reload for stale error')
  doc.getElementById('feedback-reply').value = 'A 延迟失败内容'
  let failStarted = false
  let failReleased = false
  window.fetch = async (url, init = {}) => {
    const method = (init && init.method) || 'GET'
    if (typeof url === 'string' && method === 'PATCH' && url === '/api/v1/admin/feedback/' + A) {
      failStarted = true
      await sleep(350)
      failReleased = true
      return { ok: false, status: 503, json: async () => ({ error: { code: 'unavailable', message: '模拟 A 保存失败' } }) }
    }
    return baseFetch(url, init)
  }
  doc.getElementById('feedback-update-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => failStarted, 3000, 'A failing PATCH started')
  await clickFeedback(window, B)
  await waitDetailLoaded(doc, B, 'detail B loaded before stale error')
  doc.getElementById('feedback-reply').value = 'B 输入避免旧错误覆盖'
  await waitFor(() => failReleased, 3000, 'A failing PATCH returned')
  await sleep(250)
  assert.strictEqual(detailId(doc), B, 'stale error must not switch detail')
  assert.strictEqual(doc.getElementById('feedback-reply').value, 'B 输入避免旧错误覆盖', 'stale error must not overwrite B input')
  assert.ok(!doc.getElementById('global-status').textContent.includes('模拟 A 保存失败'), 'stale error not displayed')
  window.fetch = baseFetch

  // --- 延迟 DELETE（旧清空动作）不得清空已切换到的 B ---
  await clickFeedback(window, C)
  await waitDetailLoaded(doc, C, 'detail C loaded for delete')
  let delStarted = false
  let delFinished = false
  window.fetch = async (url, init = {}) => {
    const method = (init && init.method) || 'GET'
    if (typeof url === 'string' && method === 'DELETE' && url === '/api/v1/admin/feedback/' + C) {
      delStarted = true
      await sleep(400)
      const res = await baseFetch(url, init)
      delFinished = true
      return res
    }
    return baseFetch(url, init)
  }
  const delBtn = Array.from(doc.querySelectorAll('#feedback-detail button')).find((b) => b.textContent === '删除反馈')
  assert.ok(delBtn, 'delete button exists')
  delBtn.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => delStarted, 3000, 'C DELETE started')
  await clickFeedback(window, B)
  await waitDetailLoaded(doc, B, 'detail B loaded during C delete')
  doc.getElementById('feedback-reply').value = 'B 删除期间输入'
  await waitFor(() => delFinished, 4000, 'C DELETE finished')
  await sleep(300)
  assert.strictEqual(activeFeedbackId(doc), B, 'highlight remains B after stale delete')
  assert.strictEqual(detailId(doc), B, 'detail remains B after stale delete')
  assert.strictEqual(doc.getElementById('feedback-reply').value, 'B 删除期间输入', 'B input survives stale delete')
  // C 的删除确实生效（服务器端 404）
  const cRes = await fetch(apiUrl + '/api/v1/admin/feedback/' + C, { headers: authHeaders })
  assert.strictEqual(cRes.status, 404, 'C actually deleted')
  window.fetch = baseFetch

  // --- 正常保存当前条目（等正确的详情 ID，而不是只等存在旧 form） ---
  await clickFeedback(window, B)
  await waitDetailLoaded(doc, B, 'detail B for normal save')
  doc.getElementById('feedback-status').value = 'resolved'
  doc.getElementById('feedback-reply').value = '已处理（UI 回归）'
  doc.getElementById('feedback-update-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => {
    return detailId(doc) === B &&
      doc.getElementById('feedback-reply') &&
      doc.getElementById('feedback-reply').value === '已处理（UI 回归）' &&
      doc.getElementById('global-status').textContent.includes('反馈已更新')
  }, 4000, 'normal save rendered on B')
  assert.strictEqual(activeFeedbackId(doc), B, 'B remains active after save')
  assert.ok(doc.getElementById('feedback-detail').textContent.includes('resolved'), 'status updated in B detail')

  // --- 快速切换详情：慢响应旧请求不得覆盖最后选择（等正确 data-feedback-id） ---
  const detailRequests = []
  window.fetch = async (url, init = {}) => {
    const method = (init && init.method) || 'GET'
    if (typeof url === 'string' && method === 'GET' && url.startsWith('/api/v1/admin/feedback/') && !url.includes('/attachments/') && !url.includes('limit=')) {
      const idInUrl = decodeURIComponent(url.split('/').pop())
      detailRequests.push(idInUrl)
      if (detailRequests.length === 1) await sleep(400)
    }
    return baseFetch(url, init)
  }
  await clickFeedback(window, A)
  await sleep(30)
  await clickFeedback(window, B)
  await waitDetailLoaded(doc, B, 'detail B after rapid switch')
  await sleep(500)
  assert.strictEqual(detailRequests.length, 2, 'both rapid detail requests fired')
  assert.notStrictEqual(detailRequests[0], detailRequests[1], 'two different feedbacks requested')
  assert.strictEqual(detailId(doc), detailRequests[1], 'detail id equals last clicked')
  assert.strictEqual(activeFeedbackId(doc), B, 'active id remains last clicked')
  assert.ok(doc.getElementById('feedback-detail').textContent.includes(descById[B]))
  window.fetch = baseFetch

  // --- MUST DO 3：发布编辑（PATCH 原地更新 + published_at 不变 + 防重复提交） ---
  await waitFor(() => doc.querySelector('#release-list .release-item'), 4000, 'release rendered')
  const editBtn = doc.querySelector('#release-list .release-item .actions button')
  editBtn.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('release-edit-form').hidden === false, 4000, 'edit form visible')
  doc.getElementById('release-edit-title').value = '新标题(已编辑)'
  doc.getElementById('release-edit-priority').value = 'important'
  doc.getElementById('release-edit-highlights').value = '新要点一\n新要点二'
  doc.getElementById('release-edit-download-url').value = 'https://downloads.example.com/lsc-1.6.2-new.exe'
  doc.getElementById('release-edit-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => doc.getElementById('release-list').textContent.includes('新标题(已编辑)'), 4000, 'release title updated')
  const check = await (await fetch(apiUrl + '/api/v1/admin/releases', { headers: authHeaders })).json()
  const updated = check.items.find((r) => r.id === release.id)
  assert.strictEqual(updated.title, '新标题(已编辑)')
  assert.strictEqual(updated.priority, 'important')
  assert.deepStrictEqual(updated.highlights, ['新要点一', '新要点二'])
  assert.strictEqual(updated.downloadUrl, 'https://downloads.example.com/lsc-1.6.2-new.exe')
  assert.strictEqual(updated.status, 'published')
  assert.strictEqual(updated.publishedAt, originalPublishedAt, 'editing published metadata must preserve publishedAt')
  assert.strictEqual(check.items.length, 1, 'edit must not recreate release')

  // 发布编辑防重复提交：延迟 PATCH + 连续两次 submit 只发一次请求
  const editBtn2 = doc.querySelector('#release-list .release-item .actions button')
  editBtn2.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('release-edit-form').hidden === false, 4000, 'edit form visible again')
  doc.getElementById('release-edit-title').value = '防重复提交标题'
  let releasePatchCount = 0
  let releasePatchStarted = false
  let releasePatchDone = false
  window.fetch = async (url, init = {}) => {
    const method = (init && init.method) || 'GET'
    if (typeof url === 'string' && method === 'PATCH' && url === '/api/v1/admin/releases/' + release.id) {
      releasePatchCount += 1
      releasePatchStarted = true
      await sleep(300)
      const res = await baseFetch(url, init)
      releasePatchDone = true
      return res
    }
    return baseFetch(url, init)
  }
  const editForm = doc.getElementById('release-edit-form')
  editForm.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  editForm.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => releasePatchStarted, 3000, 'release PATCH started')
  await waitFor(() => releasePatchDone, 4000, 'release PATCH finished')
  await sleep(300)
  assert.strictEqual(releasePatchCount, 1, 'duplicate submit must send only one PATCH')
  const check2 = await (await fetch(apiUrl + '/api/v1/admin/releases', { headers: authHeaders })).json()
  assert.strictEqual(check2.items.find((r) => r.id === release.id).title, '防重复提交标题')
  assert.strictEqual(check2.items.find((r) => r.id === release.id).publishedAt, originalPublishedAt)
  window.fetch = baseFetch

  // --- 独立版安装包直链 / SHA-256 / 大小：新建联动禁用、编辑回填、保存与原地清空 ---
  doc.getElementById('release-installer-url').value = 'https://downloads.example.com/draft.exe'
  doc.getElementById('release-installer-sha256').value = 'a'.repeat(64)
  doc.getElementById('release-installer-size').value = '123'
  doc.getElementById('release-channel').value = 'store'
  doc.getElementById('release-channel').dispatchEvent(new window.Event('change', { bubbles: true }))
  assert.strictEqual(doc.getElementById('release-installer-url').disabled, true, 'create installer url disabled for store')
  assert.strictEqual(doc.getElementById('release-installer-sha256').disabled, true, 'create installer sha disabled for store')
  assert.strictEqual(doc.getElementById('release-installer-size').disabled, true, 'create installer size disabled for store')
  assert.strictEqual(doc.getElementById('release-installer-url').value, '', 'create installer url cleared for store')
  assert.strictEqual(doc.getElementById('release-installer-sha256').value, '', 'create installer sha cleared for store')
  assert.strictEqual(doc.getElementById('release-installer-size').value, '', 'create installer size cleared for store')
  doc.getElementById('release-channel').value = 'standalone'
  doc.getElementById('release-channel').dispatchEvent(new window.Event('change', { bubbles: true }))
  assert.strictEqual(doc.getElementById('release-installer-url').disabled, false, 'create installer url enabled for standalone')
  assert.strictEqual(doc.getElementById('release-installer-sha256').disabled, false, 'create installer sha enabled for standalone')
  assert.strictEqual(doc.getElementById('release-installer-size').disabled, false, 'create installer size enabled for standalone')

  const installerUrl = 'https://downloads.example.com/lsc-setup-1.6.2-installer.exe'
  const installerSha = 'a'.repeat(64)
  const editBtn3 = doc.querySelector('#release-list .release-item .actions button')
  editBtn3.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('release-edit-form').hidden === false, 4000, 'edit form visible for installer fields')
  doc.getElementById('release-edit-installer-url').value = installerUrl
  doc.getElementById('release-edit-installer-sha256').value = installerSha
  doc.getElementById('release-edit-installer-size').value = '104857600'
  doc.getElementById('release-edit-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => doc.getElementById('release-list').textContent.includes(installerUrl), 4000, 'installer url rendered in release list')
  assert.ok(doc.getElementById('release-list').textContent.includes(installerSha), 'installer sha rendered in release list')
  const check3 = await (await fetch(apiUrl + '/api/v1/admin/releases', { headers: authHeaders })).json()
  const withInstaller = check3.items.find((r) => r.id === release.id)
  assert.strictEqual(withInstaller.installerUrl, installerUrl)
  assert.strictEqual(withInstaller.installerSha256, installerSha)
  assert.strictEqual(withInstaller.installerSize, 104857600)
  assert.strictEqual(withInstaller.publishedAt, originalPublishedAt, 'installer edit preserves publishedAt')

  // 重新打开编辑表单：新字段回填
  const editBtn4 = doc.querySelector('#release-list .release-item .actions button')
  editBtn4.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('release-edit-form').hidden === false, 4000, 'edit form reopened for backfill')
  assert.strictEqual(doc.getElementById('release-edit-installer-url').value, installerUrl, 'installer url backfilled')
  assert.strictEqual(doc.getElementById('release-edit-installer-sha256').value, installerSha, 'installer sha backfilled')
  assert.strictEqual(doc.getElementById('release-edit-installer-size').value, '104857600', 'installer size backfilled')
  assert.strictEqual(doc.getElementById('release-edit-installer-url').disabled, false, 'standalone edit installer inputs enabled')

  // 原地清空：清空三项并保存，服务器字段变 null
  doc.getElementById('release-edit-installer-url').value = ''
  doc.getElementById('release-edit-installer-sha256').value = ''
  doc.getElementById('release-edit-installer-size').value = ''
  doc.getElementById('release-edit-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }))
  await waitFor(() => !doc.getElementById('release-list').textContent.includes(installerUrl), 4000, 'installer url cleared from release list')
  const check4 = await (await fetch(apiUrl + '/api/v1/admin/releases', { headers: authHeaders })).json()
  const cleared = check4.items.find((r) => r.id === release.id)
  assert.strictEqual(cleared.installerUrl, null)
  assert.strictEqual(cleared.installerSha256, null)
  assert.strictEqual(cleared.installerSize, null)
  assert.strictEqual(cleared.publishedAt, originalPublishedAt, 'installer clear preserves publishedAt')

  // --- store 渠道编辑表单打开时：安装包输入禁用并清空 ---
  const storeCreate = await fetch(apiUrl + '/api/v1/admin/releases', {
    method: 'POST',
    headers: authHeaders,
    body: JSON.stringify({ channel: 'store', version: '1.6.9', title: '商店版', highlights: [], priority: 'normal', storeTested: true, status: 'draft' }),
  })
  assert.strictEqual(storeCreate.status, 201)
  const unpublishBtn = Array.from(doc.querySelectorAll('#release-list .release-item .actions button')).find((b) => b.textContent === '下架')
  assert.ok(unpublishBtn, 'unpublish button exists')
  unpublishBtn.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('release-list').textContent.includes('商店版'), 4000, 'store release rendered')
  const storeItem = Array.from(doc.querySelectorAll('#release-list .release-item')).find((el) => el.textContent.includes('商店版'))
  assert.ok(storeItem, 'store release item exists')
  const storeEditBtn = Array.from(storeItem.querySelectorAll('.actions button')).find((b) => b.textContent === '编辑')
  storeEditBtn.dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('release-edit-form').hidden === false, 4000, 'store edit form visible')
  assert.strictEqual(doc.getElementById('release-edit-installer-url').disabled, true, 'store edit installer url disabled')
  assert.strictEqual(doc.getElementById('release-edit-installer-sha256').disabled, true, 'store edit installer sha disabled')
  assert.strictEqual(doc.getElementById('release-edit-installer-size').disabled, true, 'store edit installer size disabled')
  assert.strictEqual(doc.getElementById('release-edit-installer-url').value, '', 'store edit installer url cleared')
  assert.strictEqual(doc.getElementById('release-edit-installer-sha256').value, '', 'store edit installer sha cleared')
  assert.strictEqual(doc.getElementById('release-edit-installer-size').value, '', 'store edit installer size cleared')
  doc.getElementById('release-edit-cancel').dispatchEvent(new window.Event('click', { bubbles: true }))

  // --- MUST DO 3：分页（limit=2）与翻页失败不乱 offset ---
  const sizeSelect = doc.getElementById('feedback-page-size')
  const opt2 = doc.createElement('option')
  opt2.value = '2'
  opt2.textContent = '2'
  sizeSelect.appendChild(opt2)
  sizeSelect.value = '2'
  sizeSelect.dispatchEvent(new window.Event('change', { bubbles: true }))
  await waitFor(() => doc.getElementById('feedback-page-info').textContent.includes('第 1 / 2 页'), 4000, 'page 1/2 after delete C')
  assert.strictEqual(doc.getElementById('feedback-next').disabled, false)
  assert.strictEqual(doc.getElementById('feedback-prev').disabled, true)

  // 下一次翻页请求故意失败：offset 与页码不能变
  let failNextOnce = true
  window.fetch = async (url, init = {}) => {
    if (typeof url === 'string' && url.startsWith('/api/v1/admin/feedback?limit=2&offset=2') && failNextOnce) {
      failNextOnce = false
      return { ok: false, status: 503, json: async () => ({ error: { code: 'unavailable', message: '模拟翻页失败' } }) }
    }
    return baseFetch(url, init)
  }
  doc.getElementById('feedback-next').dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('feedback-page-error').textContent.includes('模拟翻页失败'), 4000, 'page error shown')
  assert.ok(doc.getElementById('feedback-page-info').textContent.includes('第 1 / 2 页'), 'page offset unchanged after failed next')
  assert.strictEqual(doc.getElementById('feedback-prev').disabled, true, 'prev still disabled after failed next')
  // 再次点击下一页成功：从第 1 页进入第 2 页（不是从已错乱的 offset 3 开始）
  doc.getElementById('feedback-next').dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('feedback-page-info').textContent.includes('第 2 / 2 页'), 4000, 'page 2/2 after retry')
  assert.strictEqual(doc.getElementById('feedback-next').disabled, true)
  assert.strictEqual(doc.getElementById('feedback-prev').disabled, false)
  window.fetch = baseFetch

  // --- total 缩水退回有效页：停在第 2 页（offset=2），外部删掉 2 条使 total=2 -> 目标 offset=2 越界，刷新后自动回第 1 页 ---
  assert.ok(doc.getElementById('feedback-page-info').textContent.includes('第 2 / 2 页'))
  // 外部删除一条（total 2 -> 1? 此时剩 ids: A, B, ... 等 4 条 total=4? Wait after C deleted total=4, page1/2 means 2 pages; page2 has 2. Delete two externally for total=2 -> page2 offset2 >= total2 => clamp to page1.
  const remaining = await (await fetch(apiUrl + '/api/v1/admin/feedback?limit=200', { headers: authHeaders })).json()
  const extraIds = remaining.items.map((it) => it.id).filter((id) => id !== A && id !== B)
  assert.strictEqual(extraIds.length, 2, 'two extra feedbacks remain to delete externally')
  for (const id of extraIds) {
    const r = await fetch(apiUrl + '/api/v1/admin/feedback/' + id, { method: 'DELETE', headers: authHeaders })
    assert.strictEqual(r.status, 204)
  }
  doc.getElementById('refresh-feedback').dispatchEvent(new window.Event('click', { bubbles: true }))
  await waitFor(() => doc.getElementById('feedback-page-info').textContent.includes('第 1 / 1 页'), 4000, 'total shrink clamped to valid page')
  assert.ok(doc.getElementById('feedback-page-info').textContent.includes('共 2 条'), 'total updated to 2')

  // 清理验证状态：清空筛选（若之前选过）并确认列表/详情仍正常
  const statusFilter = doc.getElementById('feedback-status-filter')
  statusFilter.value = ''
  statusFilter.dispatchEvent(new window.Event('change', { bubbles: true }))
  await waitFor(() => doc.getElementById('feedback-page-info').textContent.includes('第 1 / 1 页'), 4000, 'filter reset page')

  assert.ok(getCookie().startsWith('lsc_admin_session='), 'session cookie set')
  console.log('ADMIN_UI_HARNESS_OK')
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err))
  process.exit(1)
})
