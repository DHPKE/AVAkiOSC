'use strict'

const assert = require('assert/strict')
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { after, describe, mock, test } = require('node:test')
const { DEFAULTS, checkSettings, checkSignature, checkUrl, cleanConfig, isIpAllowed, isOn, isSame, loadConfig, readSeconds, saveConfig } = require('../electron/config.js')
const shared = require('./shared.json')

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'avakiosc-config-'))
after(() => fs.rmSync(root, { recursive: true, force: true }))

let count = 0
function write (text) {
  const file = path.join(root, `${++count}.yaml`)
  if (text !== undefined) fs.writeFileSync(file, text)
  return file
}

describe('config', () => {
  test('gives every setting the right type', () => {
    const config = cleanConfig({
      kiosk: 'no', hide_cursor: 'on', test_mode: 1, web_pass: 1234, hmac_secret: 42, mdns_name: null,
      reset_time: '60', osc_port: 99999, web_port: '8081', start_mode: 'x', start_url: 'example.com', reload_schedules: [null, 'x', { time: '08:00' }]
    })
    assert.deepEqual([config.kiosk, config.hide_cursor, config.test_mode], [false, true, true])
    assert.deepEqual([config.web_pass, config.hmac_secret, config.mdns_name], ['1234', '42', DEFAULTS.mdns_name])
    assert.deepEqual([config.reset_time, config.osc_port, config.web_port], [60, 9000, 8081])
    assert.deepEqual([config.start_mode, config.start_url], ['website', 'http://example.com'])
    assert.deepEqual(config.reload_schedules, [{ time: '08:00' }])
    for (const wrong of [-1, 1.5, 'soon', {}]) assert.equal(cleanConfig({ reset_time: wrong }).reset_time, DEFAULTS.reset_time)
    assert.equal(cleanConfig({ start_url: 5 }).start_url, DEFAULTS.start_url)
    assert.deepEqual(cleanConfig({}), DEFAULTS)
  })

  test('never allows more addresses than the file says', () => {
    assert.deepEqual(cleanConfig({ allowed_ips: '10.0.0.1' }).allowed_ips, ['10.0.0.1'])
    assert.deepEqual(cleanConfig({ allowed_ips: [' 10.0.0.1 ', 5] }).allowed_ips, ['10.0.0.1', '5'])
    for (const none of [null, '', []]) assert.deepEqual(cleanConfig({ allowed_ips: none }).allowed_ips, [])
  })

  test('saves and loads, and keeps settings that it does not know', () => {
    const file = path.join(root, 'new', 'config.yaml')
    const config = cleanConfig({ debug_port: 9222, start_url: 'http://localhost:3000' })
    assert.equal(saveConfig(file, config), true)
    assert.equal(saveConfig(file, config), false, 'nothing has changed')
    assert.deepEqual(loadConfig([file]), { path: file, config })
    assert.deepEqual(fs.readdirSync(path.dirname(file)), ['config.yaml'])
    if (process.platform !== 'win32') assert.equal(fs.statSync(file).mode & 0o777, 0o600)
  })

  test('saves to the target of a link', { skip: process.platform === 'win32' }, () => {
    const file = write('kiosk: true')
    const link = `${file}.link`
    fs.symlinkSync(file, link)
    saveConfig(link, cleanConfig({ kiosk: false }))
    assert.ok(fs.lstatSync(link).isSymbolicLink())
    assert.equal(loadConfig([file]).config.kiosk, false)
  })

  test('waits for a locked file, and never overwrites one that it could not read', () => {
    const file = write('web_pass: own')
    const { readFileSync } = fs
    let locked = 3
    const locks = mock.method(fs, 'readFileSync', (name, ...options) => {
      if (name === file && locked-- > 0) throw Object.assign(new Error('EBUSY: locked'), { code: 'EBUSY' })
      return readFileSync(name, ...options)
    })
    try {
      assert.equal(loadConfig([file]).config.web_pass, 'own')
      locked = Infinity
      assert.equal(loadConfig([file]).path, null)
    } finally {
      locks.mock.restore()
    }
    assert.throws(() => saveConfig(file, cleanConfig({})), /not overwritten/)
    assert.equal(fs.readFileSync(file, 'utf8'), 'web_pass: own')
  })

  test('keeps a damaged file and uses the next one', () => {
    const good = write('reset_time: 5')
    for (const text of ['a: [', '- a list', 'text', '']) {
      const damaged = write(text)
      const { path: used, config } = loadConfig([write(), damaged, good])
      assert.deepEqual([used, config.reset_time], [good, 5])
      assert.equal(fs.readFileSync(`${damaged}.bad`, 'utf8'), text)
      assert.ok(!fs.existsSync(damaged))
    }
    assert.deepEqual(loadConfig([write()]), { path: null, config: DEFAULTS })
  })
})

describe('checks', () => {
  test('addresses', () => {
    for (const url of ['https://example.com/a?b=c://d', 'HTTP://example.com', 'file:///home/a.html', 'about:blank']) assert.equal(checkUrl(url), url)
    for (const url of ['example.com', 'localhost:3000', 'myhost:8080/x', 'example.com/?u=https://x.y']) assert.equal(checkUrl(url), `http://${url}`)
    for (const url of ['ftp://a', 'chrome://gpu', 'javascript:alert(1)', 'javascript://%0aalert(1)', 'data:text/html,x', 'http://', 'a b', '', 5, null, undefined, {}]) {
      assert.throws(() => checkUrl(url), /http, https or file/, String(url))
    }
  })

  test('signatures', () => {
    const sign = (text) => crypto.createHmac('sha256', 'key').update(text).digest('hex')
    assert.deepEqual(checkSignature(['goto', 'https://a.b', sign('goto https://a.b')], 'key'), ['goto', 'https://a.b'])
    assert.deepEqual(checkSignature(['reload', sign('reload').toUpperCase()], 'key'), ['reload'])
    for (const tokens of [['reload'], [''], ['reload', 'x'], ['stop', sign('reload')], ['reload', sign('reload') + '00']]) assert.equal(checkSignature(tokens, 'key'), null)
    assert.equal(checkSignature(['reload', sign('reload')], 'other'), null)
  })

  test('passwords', () => {
    assert.ok(isSame('pässword', 'pässword'))
    assert.ok(!isSame('password', 'passwor'))
  })
})

describe('the same as on the Linux kiosk (shared.json)', () => {
  test('addresses', () => {
    for (const [value, url] of shared.urls) {
      if (url === null) assert.throws(() => checkUrl(value), undefined, String(value))
      else assert.equal(checkUrl(value), url, value)
    }
  })

  test('switches', () => {
    for (const [value, on] of shared.switches) assert.equal(isOn(value), on, JSON.stringify(value))
    assert.equal(isOn(undefined), true)
  })

  test('allowed addresses', () => {
    for (const [list, address, allowed] of shared.allowed_ips) {
      assert.equal(isIpAllowed(address, list), allowed, JSON.stringify(list))
      assert.equal(isIpAllowed(address, cleanConfig({ allowed_ips: list }).allowed_ips), allowed, JSON.stringify(list))
    }
  })
})

describe('settings from the web admin', () => {
  const current = { ...DEFAULTS, mdns_name: 'Foyer', start_page: '', hardware_video: true }
  const features = { screensaver: 'Not here yet', hardware_video: 'The browser decides this by itself here' }
  const check = (body) => checkSettings(body, current, features)

  test('takes what is right', () => {
    assert.deepEqual(check({ reset_time: 0, hide_cursor: true, start_url: 'example.com', mdns_name: ' Bar ', ntp_server: '', screensaver_timeout: 10 }),
      { reset_time: 0, hide_cursor: true, start_url: 'http://example.com', mdns_name: 'Bar', screensaver_timeout: 10 })
    assert.deepEqual(check({ mdns_name: '' }), { mdns_name: '' })
    assert.deepEqual(check({ reload_schedules: [{ time: '08:00', days: [3, 1, 3], type: 'weekly', enabled: 1, extra: 1 }] }),
      { reload_schedules: [{ enabled: true, time: '08:00', type: 'weekly', days: [1, 3] }] })
    assert.deepEqual(check({ start_mode: 'app', start_app: 'x', start_url: '' }), { start_mode: 'app', start_app: 'x' })
  })

  test('ignores what comes back unchanged', () => {
    assert.deepEqual(check({ ...current }), {})
    assert.deepEqual(check({ screensaver_enabled: false, hardware_video: false }), { hardware_video: false })
  })

  test('keeps the page that is sent with another app', () => {
    assert.deepEqual(check({ start_app: 'x', start_page: '' }), { start_app: 'x', start_page: '' })
    assert.deepEqual(check({ start_app: '', start_page: '' }), {})
  })

  test('refuses everything else with a sentence', () => {
    const wrong = [
      [{ reset_time: -1 }, /at least 0/], [{ reset_time: '60' }, /whole number/], [{ reset_time: 1.5 }, /whole number/],
      [{ screensaver_timeout: 9 }, /at least 10/], [{ screensaver_interval: 4 }, /at least 5/],
      [{ hide_cursor: 'true' }, /true or false/], [{ watchdog: 1 }, /true or false/],
      [{ start_mode: 'x' }, /website or app/], [{ start_url: '' }, /http, https or file/], [{ start_url: 5 }, /http, https or file/],
      [{ mdns_name: 'ä'.repeat(21) }, /too long/], [{ mdns_name: 'a\nb' }, /cannot be shown/],
      [{ ntp_server: '-x' }, /name or an IP/], [{ ntp_server: 'a b' }, /name or an IP/],
      [{ reload_schedules: [{ time: '' }] }, /such as 08:00/], [{ reload_schedules: [{ time: '08:00', days: [7] }] }, /0 \(Sunday\) to 6/],
      [{ reload_schedules: 'x' }, /must be a list/],
      [{ osc_port: 9001 }, /config file/], [{ web_pass: 'x' }, /config file/], [{ screen_rotation: 'left' }, /Unknown setting/],
      [{ screensaver_enabled: true }, /Not here yet/]
    ]
    for (const [body, message] of wrong) assert.throws(() => check(body), message, JSON.stringify(body))
    assert.throws(() => check([]), /JSON object/)
  })

  test('the new settings of a file', () => {
    const config = cleanConfig({ allowed_permissions: 'media, geolocation', screensaver_timeout: 5, screensaver_interval: '30' })
    assert.deepEqual([config.allowed_permissions, config.screensaver_timeout, config.screensaver_interval], [['media', 'geolocation'], 120, 30])
    assert.deepEqual([config.suppress_dialogs, config.screensaver_enabled], [true, false])
  })

  test('seconds', () => {
    for (const [value, seconds] of [[0, 0], [300, 300], ['300', 300], ['0', 0]]) assert.equal(readSeconds(value), seconds)
    for (const value of [undefined, null, '', -1, 1.5, '1.5', '300s', ' 300', '1234567890', true]) assert.equal(readSeconds(value), null, String(value))
  })
})
