'use strict'

// Clock, permissions, features and the test picture
const assert = require('assert/strict')
const fs = require('fs')
const path = require('path')
const { describe, test } = require('node:test')
const { createClock, NEEDS_ADMIN } = require('../electron/ntp.js')
const { isPermitted, applyPermissions } = require('../electron/permissions.js')
const { placeFor } = require('../electron/window-place.js')
const { getFeatures, platformName } = require('../electron/features.js')
const { testPictureUrl } = require('../electron/test-picture.js')

/** answers: what each program prints, or an Error */
function clock (platform, answers, files = {}) {
  const calls = []
  const run = async (command, args) => {
    calls.push([command, ...args].join(' '))
    const answer = answers[command]
    if (answer === undefined) throw Object.assign(new Error('not found'), { code: 'ENOENT' })
    if (answer instanceof Error) throw answer
    return typeof answer === 'function' ? answer(args) : answer
  }
  const readFile = (file) => { if (!(file in files)) throw new Error('no file'); return files[file] }
  return { ...createClock({ platform, run, readFile }), calls }
}
const failed = (output) => Object.assign(new Error('failed'), { output })

describe('clock', () => {
  test('Linux: the server that is set, else those of the system', async () => {
    const own = clock('linux', { ntpdate: 'adjust' })
    await own.sync(' time.test ')
    assert.deepEqual(own.calls, ['ntpdate -u time.test'])
    const system = clock('linux', { timedatectl: 'FallbackNTPServers=a.test b.test\n', sntp: '' })
    await system.sync('')
    assert.deepEqual(system.calls, ['timedatectl show-timesync --all', 'ntpdate -u a.test b.test', 'sntp -sS a.test'])
    const file = clock('linux', { sntp: '' }, { '/etc/ntp.conf': '# x\nserver c.test iburst\n' })
    await file.sync()
    assert.equal(file.calls.at(-1), 'sntp -sS c.test')
    await assert.rejects(clock('linux', {}).sync(), /no time server set/)
  })

  test('says why it could not', async () => {
    await assert.rejects(clock('linux', {}).sync('a.test'), /Neither ntpdate nor sntp/)
    await assert.rejects(clock('linux', { ntpdate: failed('step-systime: Operation not permitted') }).sync('a.test'), { message: NEEDS_ADMIN })
    await assert.rejects(clock('darwin', { sntp: 'settimeofday: Operation not permitted' }).sync('a.test'), { message: NEEDS_ADMIN })
    await assert.rejects(clock('linux', { ntpdate: failed('no server suitable') }).sync('a.test'), /not set: no server suitable/)
    await assert.rejects(clock('linux', {}).sync('-x'), /name or an IP/)
  })

  test('Windows', async () => {
    const plain = clock('win32', { w32tm: 'done' })
    await plain.sync('')
    assert.deepEqual(plain.calls, ['w32tm /resync /force'])
    await assert.rejects(clock('win32', { w32tm: failed('Zugriff verweigert. (0x80070005)') }).sync(''), { message: NEEDS_ADMIN })
    await assert.rejects(clock('win32', { w32tm: '(0x80070426)' }).sync(''), /not running/)
    const answers = (source) => ({ w32tm: (args) => args[0] === '/query' ? source : 'done' })
    await clock('win32', answers('time.test,0x8')).sync('time.test')
    await assert.rejects(clock('win32', answers('other')).sync('time.test'), /only uses the time server of its own settings/)
  })

  test('whether it is right', async () => {
    assert.equal(await clock('linux', { timedatectl: 'yes\n' }).isSynchronized(), true)
    assert.equal(await clock('linux', { timedatectl: 'no\n' }).isSynchronized(), false)
    assert.equal(await clock('linux', {}).isSynchronized(), null)
    assert.equal(await clock('win32', { w32tm: 'Sprungindikator: 0(keine Warnung)\r\nStratum: 3' }).isSynchronized(), true)
    assert.equal(await clock('win32', { w32tm: 'Leap Indicator: 3(not synchronized)' }).isSynchronized(), false)
    assert.equal(await clock('darwin', {}).isSynchronized(), null)
  })
})

describe('permissions', () => {
  test('refused unless harmless or allowed', () => {
    for (const name of ['media', 'geolocation', 'notifications', 'display-capture', 'openExternal', 'clipboard-read', 'unknown']) {
      assert.equal(isPermitted(name, []), false, name)
    }
    assert.equal(isPermitted('fullscreen', []), true)
    assert.equal(isPermitted('media', ['media']), true)
  })

  test('what show control needs keeps working after an update', () => {
    for (const name of ['midi', 'midiSysex', 'screen-wake-lock', 'speaker-selection', 'storage-access', 'top-level-storage-access']) assert.equal(isPermitted(name, []), true, name)
  })

  test('a refused request is logged once, with the way to allow it', () => {
    let request
    const answers = []
    const lines = []
    applyPermissions({ setPermissionRequestHandler: (handler) => { request = handler }, setPermissionCheckHandler: () => {} }, () => [], (line) => lines.push(line))
    for (const name of ['media', 'media', 'fullscreen']) request(null, name, (answer) => answers.push(answer))
    assert.deepEqual(answers, [false, false, true])
    assert.equal(lines.length, 1)
    assert.match(lines[0], /media.*allowed_permissions/)
  })
})

describe('features', () => {
  test('true or a sentence', () => {
    for (const platform of ['win32', 'darwin', 'linux']) {
      for (const [name, value] of Object.entries(getFeatures({ platform }))) assert.ok(value === true || typeof value === 'string', name)
    }
    assert.equal(getFeatures({ platform: 'linux' }).network, 'Needs NetworkManager')
    assert.equal(getFeatures({ platform: 'linux', hasNetworkManager: true }).network, true)
    assert.match(getFeatures({ platform: 'linux', hasNetworkManager: true, mayChangeNetwork: false }).network, /INSTALL\.md/)
    assert.equal(getFeatures({ platform: 'darwin' }).network, 'Change the IP address in the settings of this computer')
    assert.deepEqual(['win32', 'darwin', 'linux'].map(platformName), ['windows', 'mac', 'linux'])
  })
})

describe('the place of a new window', () => {
  // A screen to the left of the main one has negative places. A removed one is not among the screens any more
  const screens = [{ x: 0, y: 0, width: 1920, height: 1080 }, { x: -1280, y: 0, width: 1280, height: 1024 }]
  const displays = {
    getDisplayMatching: ({ x }) => ({ bounds: screens.find((screen) => x >= screen.x && x < screen.x + screen.width) || screens[0] })
  }
  const old = ({ bounds, normal = bounds, isKiosk = false, isMinimized = false }) => ({
    isKiosk: () => isKiosk, isFullScreen: () => isKiosk, isMinimized: () => isMinimized, getBounds: () => bounds, getNormalBounds: () => normal
  })
  const left = { x: -1280, y: 0, width: 1280, height: 1024 }

  test('a kiosk stays on its screen', () => {
    assert.deepEqual(placeFor(old({ bounds: left, isKiosk: true }), true, displays), { x: -1280, y: 0 })
    assert.deepEqual(placeFor(old({ bounds: { ...left, x: 5000 }, isKiosk: true }), true, displays), { x: 0, y: 0 })
    // Windows puts a minimized window far away
    assert.deepEqual(placeFor(old({ bounds: { ...left, x: -32000 }, normal: left, isKiosk: true, isMinimized: true }), true, displays), { x: -1280, y: 0 })
  })

  test('a normal window keeps its size and place, and changing the mode keeps the screen', () => {
    const window = { x: -1000, y: 40, width: 800, height: 600 }
    assert.deepEqual(placeFor(old({ bounds: window }), false, displays), window)
    assert.deepEqual(placeFor(old({ bounds: window }), true, displays), { x: -1280, y: 0 })
    assert.deepEqual(placeFor(old({ bounds: left, isKiosk: true }), false, displays), { x: -1280, y: 0 })
  })
})

describe('test picture', () => {
  const read = (url) => decodeURIComponent(url.slice(url.indexOf(',') + 1))
  const template = fs.readFileSync(path.join(__dirname, '../electron/test-picture.html'), 'utf8')

  test('name and addresses', () => {
    const page = read(testPictureUrl('A $& <b>', ['10.0.0.5', '10.0.1.5']))
    assert.ok(page.includes('<div class="name">A $&amp; &lt;b&gt;</div>'))
    assert.ok(page.includes('<div class="ip">10.0.0.5</div><div class="ip">10.0.1.5</div>'))
    assert.ok(read(testPictureUrl('x', [])).includes('<div class="ip">No network</div>'))
  })

  test('shows the version of the program', () => {
    assert.ok(template.includes(`AVAkiOSC ${require('../package.json').version}<`))
    for (const mark of ['__NAME__', '__ADDRESSES__']) assert.equal(template.split(mark).length, 2, mark)
  })
})
