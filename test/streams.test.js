'use strict'

const assert = require('assert/strict')
const fs = require('fs')
const path = require('path')
const { fileURLToPath } = require('url')
const { describe, test } = require('node:test')
const { checkUrl } = require('../electron/config.js')
const { PageLoader } = require('../electron/apps/page-loader.js')
const { PLAYER, allowPlayer, hideLogin, isStream, pageOf } = require('../electron/streams.js')
const { streams, pages } = require('./streams.json') // kiosk_input_test.py has the same list

const STREAM = 'http://localhost:3000/live/index.m3u8'

describe('streams', () => {
  test('are told apart from pages by their address', () => {
    for (const url of streams) assert.ok(isStream(url), url)
    for (const url of pages) assert.ok(!isStream(url), url)
    assert.equal(isStream(null), false)
  })

  test('are accepted wherever an address is', () => {
    for (const url of streams) assert.equal(checkUrl(` ${url} `), url)
    assert.ok(isStream(checkUrl('10.0.0.5:8888/live/index.m3u8')))
    assert.throws(() => checkUrl('rtsp://10.0.0.5/live'), /cannot play RTSP.*m3u8/)
    assert.throws(() => checkUrl('whep://'), /Not an address/)
  })

  test('open in the player, which gets the whole address', () => {
    for (const url of streams) assert.equal(decodeURIComponent(new URL(pageOf(url)).search.slice(1)), url)
    for (const url of pages) assert.equal(pageOf(url), url)
  })

  test('the player and its library are there, also for the Linux kiosk', () => {
    const folder = path.dirname(fileURLToPath(PLAYER))
    const scripts = [...fs.readFileSync(fileURLToPath(PLAYER), 'utf8').matchAll(/<script src="([^"]+)"/g)].map((match) => match[1])
    assert.deepEqual(scripts, ['hls.min.js'])
    assert.ok(fs.existsSync(path.join(folder, scripts[0])))
    for (const installer of ['scripts', 'Debian-installer']) {
      const [, files] = /^APP_FILES="([^"]+)"/m.exec(fs.readFileSync(path.join(__dirname, '..', installer, 'setup-avakiosc.sh'), 'utf8'))
      for (const file of files.split(' ')) assert.ok(fs.existsSync(path.join(__dirname, '..', file)), file)
      for (const file of ['player/player.html', 'player/hls.min.js']) assert.ok(files.split(' ').includes(file), `${installer}: ${file}`)
      const names = files.split(' ').map((file) => path.basename(file)) // all of them go into one folder
      assert.equal(new Set(names).size, names.length)
    }
  })

  test('do not write their login into the log', () => {
    assert.equal(hideLogin('at http://user:p@ss@10.0.0.5/x.m3u8'), 'at http://…@10.0.0.5/x.m3u8')
    assert.equal(hideLogin('http://10.0.0.5/@name?mail=a@b.at'), 'http://10.0.0.5/@name?mail=a@b.at')
  })

  test('of an app are left to the player, and not waited for', () => {
    const loaded = []
    const window = {
      isDestroyed: () => false,
      loadURL: async (url) => { loaded.push(url) },
      webContents: { session: { webRequest: { onHeadersReceived () {} } } }
    }
    const loader = new PageLoader(() => window, () => ({ find: () => 'app' }))
    loader.show(STREAM)
    assert.deepEqual(loaded, [pageOf(STREAM)])
    assert.equal(loader.url, STREAM)
    loader.cancel()
  })
})

describe('servers that allow no other pages', () => {
  const ask = (details, isOn = true) => {
    let listener = null
    allowPlayer({ webRequest: { onHeadersReceived: (filter, f) => { listener = filter && f } } }, isOn)
    let answer = null
    listener?.({ method: 'GET', statusCode: 200, responseHeaders: {}, webContents: { isDestroyed: () => false, getURL: () => pageOf(STREAM) }, ...details }, (a) => { answer = a })
    return answer
  }

  test('are opened for the player', () => {
    const { responseHeaders, statusLine } = ask({ responseHeaders: { 'access-control-allow-origin': ['http://other'], Location: ['/x'] } })
    assert.equal(statusLine, undefined)
    assert.deepEqual(responseHeaders['Access-Control-Allow-Origin'], ['*'])
    assert.equal(responseHeaders['access-control-allow-origin'], undefined)
    assert.deepEqual(responseHeaders.Location, ['/x'])
    assert.match(ask({ method: 'OPTIONS', statusCode: 405 }).statusLine, / 204 /)
  })

  test('stay closed for every other page', () => {
    const webContents = (url) => ({ isDestroyed: () => false, getURL: () => url })
    assert.deepEqual(ask({ webContents: webContents('https://example.com/?' + PLAYER) }), {})
    assert.deepEqual(ask({ webContents: undefined }), {})
    assert.equal(ask({}, false), null)
  })
})
