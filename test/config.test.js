'use strict'

const assert = require('assert/strict')
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { after, describe, mock, test } = require('node:test')
const { DEFAULTS, checkSignature, checkUrl, cleanConfig, isSame, loadConfig, saveConfig } = require('../electron/config.js')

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
