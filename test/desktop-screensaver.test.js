'use strict'

// The screensaver of the desktop app: when it comes and goes, its pictures and routes
const assert = require('assert/strict')
const fs = require('fs')
const http = require('http')
const os = require('os')
const path = require('path')
const { pathToFileURL } = require('url')
const { after, afterEach, beforeEach, describe, mock, test } = require('node:test')
const { createScreensaver } = require('../electron/screensaver.js')
const { createScreen } = require('../electron/screen.js')
const { createPictures, pictureType } = require('../electron/pictures.js')
const { createWebApi } = require('../electron/webapi.js')

const PNG = Buffer.from('\x89PNG\r\n\x1a\nrest', 'latin1')
const HOME = 'http://home.test/'

describe('when it comes and goes', () => {
  let clock, cfg, saver, screen, shown, covers, system, isOnlyWindow, query

  beforeEach(() => {
    mock.timers.enable({ apis: ['setTimeout'] })
    clock = 0
    cfg = { screensaver_enabled: true, screensaver_timeout: 10, test_mode: false, reset_time: 0 }
    shown = []
    covers = []
    system = 0
    isOnlyWindow = true
    query = 'file:///saver?1'
    screen = createScreen({
      config: () => cfg,
      homeUrl: () => HOME,
      hasWindow: () => true,
      openWindow: () => {},
      renewWindow: () => {},
      show: (url) => shown.push(url),
      showTest: () => shown.push('test'),
      reload: () => shown.push('reload'),
      cover: { isShown: () => saver.isShown(), lift: () => saver.lift(), rearm: () => saver.rearm() },
      log: () => {}
    })
    saver = createScreensaver({
      config: () => cfg,
      homeUrl: () => HOME,
      screen,
      query: () => query,
      overlay: Object.fromEntries(['open', 'load', 'fade', 'close'].map((what) => [what, (url) => {
        covers.push(url ? `${what} ${url}` : what)
        return Promise.resolve()
      }])),
      systemIdle: () => system,
      isOnlyWindow: () => isOnlyWindow,
      now: () => clock,
      log: () => {}
    })
    screen.goto('http://page.test/')
    shown.length = 0
  })
  afterEach(() => {
    saver.close()
    screen.close()
    mock.timers.reset()
  })

  /** Seconds pass, with a tick in each. */
  async function wait (seconds) {
    for (let i = 0; i < seconds; i++) {
      clock += 1000
      mock.timers.tick(1000)
      saver.tick()
      await Promise.resolve()
    }
  }

  test('comes after the time, and loads the home page beneath', async () => {
    await wait(9)
    assert.equal(screen.what(), 'page')
    await wait(1)
    assert.equal(screen.what(), 'screensaver')
    assert.deepEqual(covers, ['open file:///saver?1'])
    assert.deepEqual(shown, [HOME])
    assert.equal(screen.url(), HOME)
  })

  test('the input of the wake-up does not reach the page until it is over', async () => {
    await wait(10)
    covers.length = 0
    saver.input({ type: 'mouseDown', button: 'left' })
    assert.equal(screen.what(), 'page')
    assert.deepEqual([covers, saver.isBlocking()], [['fade'], true])
    mock.timers.tick(4000) // held
    assert.equal(saver.isBlocking(), true)
    saver.input({ type: 'mouseUp', button: 'left' })
    mock.timers.tick(399)
    assert.equal(saver.isBlocking(), true)
    mock.timers.tick(1)
    assert.deepEqual([covers, saver.isBlocking()], [['fade', 'close'], false])
  })

  test('a pointer that lies still is no input', async () => {
    await wait(10)
    const move = (globalX) => saver.input({ type: 'mouseMove', globalX, globalY: 5 })
    saver.input({ type: 'mouseEnter' })
    move(1)
    move(1)
    assert.equal(saver.isShown(), true)
    move(2)
    assert.equal(saver.isShown(), false)
  })

  test('after a command the page stays until somebody has been there', async () => {
    await wait(10)
    screen.goto('http://other.test/')
    assert.equal(screen.what(), 'page')
    await wait(30)
    assert.equal(screen.what(), 'page')
    saver.input({ type: 'keyDown', keyCode: 'a' })
    await wait(10)
    assert.equal(screen.what(), 'screensaver')
  })

  test('comes again after the return timer has shown the home page, also after a command', async () => {
    cfg.reset_time = 3600
    await wait(10)
    screen.goto('http://other.test/') // such as over OSC, with nobody there
    await wait(3599)
    assert.equal(screen.what(), 'page')
    await wait(2)
    assert.equal(screen.what(), 'screensaver')
    assert.equal(screen.url(), HOME)
  })

  test('not in test mode or on the black page, and the idle time starts anew after black', async () => {
    cfg.test_mode = true
    await wait(30)
    assert.equal(saver.isShown(), false)
    cfg.test_mode = false
    screen.stop()
    await wait(30)
    assert.equal(screen.what(), 'black')
    screen.goto('http://other.test/')
    await wait(9)
    assert.equal(screen.what(), 'page')
    await wait(1)
    assert.equal(screen.what(), 'screensaver')
  })

  test('live switching', async () => {
    cfg.screensaver_enabled = false
    await wait(30)
    assert.equal(saver.isShown(), false)
    cfg.screensaver_enabled = true
    saver.changed(true)
    await wait(9)
    assert.equal(saver.isShown(), false)
    await wait(1)
    assert.equal(saver.isShown(), true)
    query = 'file:///saver?2'
    await wait(1)
    assert.equal(covers.at(-1), 'load file:///saver?2')
    cfg.screensaver_enabled = false
    saver.changed(true)
    assert.deepEqual([saver.isShown(), covers.at(-1)], [false, 'close'])
  })

  test('the return timer waits while it covers, and a scheduled reload leaves it there', async () => {
    cfg.reset_time = 15
    screen.scheduleReset()
    await wait(40)
    assert.deepEqual(shown, [HOME]) // only the one beneath
    screen.refresh()
    assert.deepEqual([saver.isShown(), shown.at(-1)], [true, 'reload'])
    saver.input({ type: 'mouseWheel' })
    mock.timers.tick(15000)
    assert.equal(shown.at(-1), HOME)
    assert.equal(shown.length, 3)
  })

  test('streams are not covered', async () => {
    screen.goto('http://server.test/live/whep.m3u8')
    shown.length = 0
    await wait(30)
    assert.deepEqual([saver.isShown(), shown], [false, []])
  })

  test('input that the window does not get ends it', async () => {
    system = 10
    await wait(10)
    assert.equal(saver.isShown(), true)
    system = 20
    await wait(5)
    system = 0 // reset by Chromium itself: does not count while the window has the focus
    await wait(1)
    assert.equal(saver.isShown(), true)
    isOnlyWindow = false
    await wait(1)
    assert.equal(saver.isShown(), false)
  })

  test('a system that always says 0 is not believed', async () => {
    system = 0
    isOnlyWindow = false
    await wait(10)
    assert.equal(saver.isShown(), true)
    await wait(30)
    assert.equal(saver.isShown(), true)
  })

  test('a system with more recent input than the window keeps it away', async () => {
    system = 100
    await wait(1)
    system = 2
    await wait(30)
    assert.equal(saver.isShown(), false)
  })
})

describe('pictures and their routes', () => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-saver-'))
  const pictures = createPictures({ folder: path.join(folder, 'screensaver'), page: path.join(folder, 'a b', 'screensaver.html'), standardLogo: path.join(folder, 'pke-logo.svg') })
  const server = http.createServer(createWebApi({ config: () => ({ web_user: 'a', web_pass: 'b' }), pictures, features: () => ({}) }))
  const ready = new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  after(() => {
    server.close()
    fs.rmSync(folder, { recursive: true, force: true })
  })

  async function ask (method, route, body) {
    await ready
    const response = await fetch(`http://127.0.0.1:${server.address().port}/api/screensaver${route}`, {
      method, body, headers: { Authorization: 'Basic ' + Buffer.from('a:b').toString('base64') }
    })
    const type = response.headers.get('content-type')
    return [response.status, type.startsWith('image') ? Buffer.from(await response.arrayBuffer()) : await response.json(), type]
  }

  test('the kinds that can be shown', () => {
    assert.equal(pictureType(PNG), 'image/png')
    assert.equal(pictureType(Buffer.from([0xff, 0xd8, 0xff, 0])), 'image/jpeg')
    assert.equal(pictureType(Buffer.from('RIFF0000WEBPx')), 'image/webp')
    assert.equal(pictureType(Buffer.from('<svg/>')), null)
  })

  test('logo', async () => {
    assert.deepEqual((await ask('GET', ''))[1], { logo: 'standard', backgrounds: [] })
    assert.deepEqual((await ask('GET', '/logo')).slice(0, 2), [400, { error: 'There is no logo of your own' }])
    assert.equal((await ask('POST', '/logo', PNG))[0], 200)
    assert.deepEqual(await ask('GET', '/logo'), [200, PNG, 'image/png'])
    assert.equal((await ask('GET', ''))[1].logo, 'own')
    await ask('POST', '/logo/none')
    assert.equal((await ask('GET', ''))[1].logo, 'none')
    assert.equal(new URL(pictures.url(60)).searchParams.get('logo'), '')
    await ask('POST', '/logo/standard')
    assert.equal(new URL(pictures.url(60)).searchParams.get('logo'), pathToFileURL(path.join(folder, 'pke-logo.svg')).href)
  })

  test('backgrounds', async () => {
    await ask('POST', '/backgrounds', PNG)
    await ask('POST', '/backgrounds', PNG)
    const [, { backgrounds }] = await ask('GET', '')
    assert.equal(backgrounds.length, 2)
    assert.deepEqual(await ask('GET', `/backgrounds/${backgrounds[0]}`), [200, PNG, 'image/png'])
    const url = new URL(pictures.url(7))
    assert.ok(url.pathname.endsWith('/a%20b/screensaver.html'))
    assert.deepEqual(url.searchParams.getAll('background'), backgrounds.map((name) => pathToFileURL(path.join(folder, 'screensaver', name)).href))
    assert.equal(url.searchParams.get('interval'), '7')
    await ask('DELETE', `/backgrounds/${backgrounds[0]}`)
    assert.deepEqual((await ask('GET', ''))[1].backgrounds, [backgrounds[1]])
  })

  test('refuses other files, names and sizes', async () => {
    assert.deepEqual((await ask('POST', '/backgrounds', 'text')).slice(0, 2), [400, { error: 'Only PNG, JPEG and WebP pictures' }])
    const large = Buffer.concat([PNG, Buffer.alloc(20 * 1024 * 1024)])
    assert.deepEqual((await ask('POST', '/logo', large)).slice(0, 2), [413, { error: 'The picture is too large, 20 MB at most' }])
    for (const name of ['background-1', '..%2F..%2Fx', 'logo']) {
      assert.deepEqual((await ask('DELETE', `/backgrounds/${name}`)).slice(0, 2), [400, { error: 'This picture is not there any more' }])
    }
    assert.equal((await ask('GET', '/backgrounds/a/b'))[0], 404)
  })
})
