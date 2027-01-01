'use strict'

const assert = require('assert/strict')
const { beforeEach, describe, mock, test } = require('node:test')
const { PageLoader } = require('../electron/apps/page-loader.js')

const SITE = 'https://example.com/'

describe('websites', () => {
  let loaded, waiting, listeners, pages
  beforeEach(() => {
    loaded = []
    waiting = []
    listeners = {}
    const window = {
      isDestroyed: () => false,
      webContents: { on: (name, f) => { listeners[name] = f }, executeJavaScript: async () => {}, session: { webRequest: { onHeadersReceived () {} } } },
      loadURL: async (url) => { (url.startsWith('data:') ? waiting : loaded).push(url) }
    }
    pages = new PageLoader(() => window, () => ({ find: () => null }))
    pages.attach(window)
    pages.show(SITE)
    loaded.length = 0
  })
  const fail = (url = SITE, code = -105) => listeners['did-fail-load'](null, code, '', url, true)
  const answer = (status, url = SITE) => listeners['did-navigate'](null, url, status)

  test('are loaded again after longer and longer pauses', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    for (const seconds of [2, 4, 8, 16, 30, 30]) {
      fail()
      fail() // does not start a second timer
      mock.timers.tick(seconds * 1000 - 1)
      assert.deepEqual(loaded, [])
      mock.timers.tick(1)
      assert.deepEqual(loaded.splice(0), [SITE])
    }
    answer(200)
    answer(503)
    mock.timers.tick(2000)
    assert.deepEqual(loaded, [SITE], 'starts with a short pause again')
    mock.timers.reset()
  })

  test('are not loaded again when something else is shown', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    fail(SITE, -3)
    answer(404)
    pages.cancel()
    mock.timers.tick(60000)
    pages.show(SITE)
    loaded.length = 0
    fail()
    answer(200) // somebody pressed Reload
    mock.timers.tick(60000)
    assert.deepEqual(loaded, [])
    mock.timers.reset()
  })

  test('are loaded again when the server accepts the connection but never answers', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    pages.show(SITE)
    mock.timers.tick(120000)
    mock.timers.tick(2000)
    assert.deepEqual(loaded.splice(0), [SITE, SITE])
    answer(200)
    mock.timers.tick(300000)
    pages.show(SITE)
    pages.cancel()
    mock.timers.tick(300000)
    assert.deepEqual(loaded, [SITE])
    mock.timers.reset()
  })

  test('are not loaded again two minutes after only the part after # changed', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    pages.show(`${SITE}#a`)
    pages.show(`${SITE}#b`)
    loaded.length = 0
    listeners['did-navigate-in-page'](null, `${SITE}#b`, true)
    mock.timers.tick(5 * 60000)
    assert.deepEqual(loaded, [])
    mock.timers.reset()
  })

  test('show the waiting page with the reason meanwhile', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    answer(503)
    mock.timers.tick(100)
    assert.match(decodeURIComponent(waiting[0]), /<h1>example\.com<\/h1><p id="s">The server answers with error 503 for \/</)
    mock.timers.reset()
  })

  test('come back after an error on a page they link to', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    answer(404, 'https://example.org/gone')
    mock.timers.tick(2000)
    assert.deepEqual(loaded, [SITE])
    mock.timers.reset()
  })
})

test('goes on waiting for an app after an error', async () => {
  let calls = 0
  const pages = new PageLoader(() => null, () => ({ find: () => 'demo', getUrl: () => { calls++; throw new Error('no file') } }))
  pages.show('http://localhost:1/')
  for (let i = 0; i < 100 && calls < 2; i++) await new Promise((resolve) => setTimeout(resolve, 100))
  pages.cancel()
  assert.ok(calls >= 2)
})
