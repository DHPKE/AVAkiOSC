'use strict'

// The HTTP side of the web admin
const assert = require('assert/strict')
const http = require('http')
const { after, before, describe, test } = require('node:test')
const { createWebApi } = require('../electron/webapi.js')
const { getFeatures } = require('../electron/features.js')

const calls = []
let server, base

before(async () => {
  const features = getFeatures({ platform: 'win32' })
  server = http.createServer(createWebApi({
    config: () => ({ web_user: 'admin', web_pass: 'secret' }),
    page: () => '<p>admin</p>',
    status: () => ({ version: '1' }),
    getSettings: () => ({ reset_time: 1 }),
    postSettings: async (body) => { if (body.bad) throw new Error('bad is wrong'); calls.push(body) },
    command: async (cmd, params) => { if (cmd === 'no') throw new Error('Unknown command: no'); calls.push([cmd, params]) },
    apps: (_req, res) => { res.end('apps') },
    features: () => features,
    network: { state: async () => ({ interfaces: [], trial: null }) }
  }))
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  base = `http://127.0.0.1:${server.address().port}`
})
after(() => server.close())

const auth = { Authorization: 'Basic ' + Buffer.from('admin:secret').toString('base64') }
async function ask (method, path, body, headers = auth) {
  const response = await fetch(base + path, { method, headers, body: typeof body === 'string' ? body : body && JSON.stringify(body) })
  const text = await response.text()
  return { status: response.status, type: response.headers.get('content-type'), body: text.startsWith('{') ? JSON.parse(text) : text }
}

test('what follows an answer is also done when the browser is gone already', async () => {
  const done = []
  const handle = createWebApi({
    config: () => ({ web_user: 'a', web_pass: 'b' }),
    features: () => ({ network: true }),
    network: { undo: async () => ({ answer: { ok: true }, afterwards: () => done.push('undo') }) }
  })
  const req = { method: 'POST', url: '/api/network/undo', headers: { host: 'x', authorization: 'Basic ' + Buffer.from('a:b').toString('base64') } }
  await new Promise((resolve) => handle(req, { destroyed: true, once: () => {}, writeHead: () => {}, end: resolve }))
  assert.deepEqual(done, ['undo'])
})

describe('web API', () => {
  test('asks for the password, in JSON', async () => {
    const answer = await ask('GET', '/api/status', undefined, {})
    assert.deepEqual([answer.status, typeof answer.body.error], [401, 'string'])
    assert.equal((await ask('GET', '/')).body, '<p>admin</p>')
  })

  test('errors are JSON with a sentence', async () => {
    for (const [method, path, body, status, message] of [
      ['GET', '/api/nothing', undefined, 404, /Not found/],
      ['PUT', '/api/config', {}, 405, /does not take PUT/],
      ['POST', '/api/command', '{', 400, /not valid JSON/],
      ['POST', '/api/config', '[]', 400, /JSON object/],
      ['POST', '/api/config', { bad: 1 }, 400, /bad is wrong/],
      ['POST', '/api/command', {}, 400, /cmd must be/],
      ['POST', '/api/command', { cmd: 'no' }, 400, /Unknown command: no/],
      ['POST', '/api/input', { hide_cursor: 'yes' }, 400, /true or false/],
      ['POST', '/api/screen', { rotation: 'left' }, 400, /display settings/],
      ['POST', '/api/keyboard', { enabled: true }, 400, /on-screen keyboard of this computer/],
      ['POST', '/api/network', { mode: 'auto' }, 400, /settings of this computer/]
    ]) {
      const answer = await ask(method, path, body)
      assert.equal(answer.status, status, path)
      assert.match(answer.body.error, message)
      assert.match(answer.type, /json/)
    }
  })

  test('routes', async () => {
    calls.length = 0
    assert.equal((await ask('POST', '/api/command', { cmd: 'home' })).status, 200)
    assert.equal((await ask('POST', '/api/input', { disable_touch: true, test_mode: true })).status, 200)
    assert.deepEqual(calls, [['home', {}], { disable_touch: true }])
    assert.deepEqual((await ask('GET', '/api/screen')).body, { rotation: 'normal', output: null })
    const { reason, ...keyboard } = (await ask('GET', '/api/keyboard')).body
    assert.deepEqual(keyboard, { available: false, enabled: false, running: false })
    assert.deepEqual((await ask('GET', '/api/network')).body, { interfaces: [], trial: null })
    assert.equal((await ask('GET', '/api/apps/x')).body, 'apps')
  })

  test('refuses other websites', async () => {
    const answer = await ask('POST', '/api/command', { cmd: 'home' }, { ...auth, Origin: 'http://evil.test' })
    assert.equal(answer.status, 403)
  })
})
