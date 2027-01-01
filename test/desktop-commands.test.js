'use strict'

// The commands and what they do to the screen
const assert = require('assert/strict')
const { afterEach, beforeEach, describe, mock, test } = require('node:test')
const { createScreen } = require('../electron/screen.js')
const { createCommands } = require('../electron/commands.js')
const { PLAYER } = require('../electron/streams.js')

const HOME = 'http://home.test'
let cfg, isOpen, isWaiting, events, warnings, screen, commands, cleared

beforeEach(() => {
  cfg = { reset_time: 60, test_mode: false }
  isOpen = false
  isWaiting = false
  events = []
  warnings = []
  cleared = 0
  screen = createScreen({
    config: () => cfg,
    homeUrl: () => HOME,
    hasWindow: () => isOpen,
    openWindow: () => { isOpen = true; events.push('open') },
    renewWindow: () => { isOpen = true; events.push('renew') },
    show: (url) => events.push(url),
    showTest: () => events.push('test picture'),
    reload: () => events.push('reload'),
    isWaiting: () => isWaiting,
    log: () => {}
  })
  commands = createCommands({
    screen,
    homeUrl: () => HOME,
    appUrl: (name) => { if (name !== 'flow') throw new Error('There is no app called ' + name); return 'http://localhost:3000/ui' },
    change: (changes) => {
      const was = cfg.test_mode
      cfg = { ...cfg, ...changes }
      if ('test_mode' in changes && (cfg.test_mode || was)) screen.setTest(cfg.test_mode)
      else if ('reset_time' in changes) screen.scheduleReset()
    },
    clear: () => { cleared++ },
    restartApp: () => events.push('restart app'),
    quit: () => events.push('quit'),
    syncClock: () => Promise.reject(new Error('no rights')),
    status: () => ({}),
    features: { hardware_video: 'The browser decides this by itself here' },
    warn: (message) => warnings.push(message),
    log: () => {}
  })
})

afterEach(() => screen.close())

const run = (cmd, params) => commands.dispatch(cmd, params)
const last = () => events.at(-1)

describe('commands', () => {
  for (const cmd of ['goto', 'start', 'home']) {
    test(`${cmd} opens the browser first`, () => {
      run(cmd)
      assert.deepEqual(events, ['open', HOME])
      assert.equal(screen.what(), 'page')
    })
  }

  test('goto and app', () => {
    run('goto', { url: 'example.com' })
    assert.deepEqual([last(), screen.url()], ['http://example.com', 'http://example.com'])
    run('app', { name: 'flow' })
    assert.equal(last(), 'http://localhost:3000/ui')
    assert.throws(() => run('app', { name: 'x' }), /no app called x/)
    assert.throws(() => run('app'), /needs the name/)
    assert.throws(() => run('goto', { url: 'ftp://a' }), /http, https or file/)
  })

  test('unknown commands and parameters', () => {
    assert.throws(() => run('dance'), /^Error: Unknown command: dance$/)
    assert.throws(() => run('constructor'), /Unknown command/)
    assert.throws(() => run('goto', 'x'), /params must be an object/)
    run('hardware_video', { value: 0 }) // counts as always on here: nothing to do
  })

  test('stop shows a black page and stays', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    try {
      run('stop')
      assert.equal(screen.what(), null, 'a closed browser stays closed')
      run('home')
      run('stop')
      assert.deepEqual([last(), screen.what(), screen.url()], ['about:blank', 'black', 'about:blank'])
      run('set_reset_time', { seconds: 1 })
      run('reload')
      mock.timers.tick(100000)
      assert.equal(screen.what(), 'black')
      run('home')
      run('goto', { url: 'http://other.test' })
      mock.timers.tick(1000)
      assert.equal(last(), HOME)
    } finally {
      mock.timers.reset()
    }
  })

  test('set_reset_time re-arms the timer, and 0 is never', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    try {
      run('goto', { url: 'http://other.test' })
      run('set_reset_time', { seconds: '0' })
      mock.timers.tick(100000)
      assert.equal(last(), 'http://other.test')
      run('set_reset_time', { seconds: 2 })
      mock.timers.tick(2000)
      assert.equal(last(), HOME)
    } finally {
      mock.timers.reset()
    }
    for (const seconds of [undefined, '', '5s', -1, 1.5]) assert.throws(() => run('set_reset_time', { seconds }), /whole number/)
    assert.equal(cfg.reset_time, 2)
  })

  test('switches without a value are on', () => {
    for (const name of ['hide_cursor', 'disable_touch', 'disable_keyboard', 'always_on_top', 'launch_at_login', 'watchdog']) {
      run(name)
      assert.equal(cfg[name], true, name)
      run(name, { value: '0' })
      assert.equal(cfg[name], false, name)
    }
  })

  test('test mode', () => {
    run('goto', { url: 'http://other.test' })
    events = []
    run('test_mode', { value: 0 })
    assert.deepEqual(events, [], 'off while off changes nothing')
    run('test_mode')
    assert.deepEqual([last(), screen.what(), screen.url()], ['test picture', 'test', 'http://other.test'])
    run('restart')
    assert.deepEqual(events.slice(-2), ['renew', 'test picture'])
    run('test_mode', { value: 0 })
    assert.deepEqual([last(), screen.what()], ['http://other.test', 'page'])
    run('test_mode')
    run('goto', { url: 'http://third.test' })
    assert.equal(screen.what(), 'page', 'a command that shows a page')
    events = []
    run('test_mode', { value: 0 })
    assert.deepEqual(events, [])
  })

  test('test mode over a black page', () => {
    mock.timers.enable({ apis: ['setTimeout'] })
    try {
      run('home')
      run('stop')
      run('test_mode')
      run('test_mode')
      run('test_mode', { value: 0 })
      mock.timers.tick(100000)
      assert.deepEqual([screen.what(), screen.url(), last()], ['black', 'about:blank', 'about:blank'])
    } finally {
      mock.timers.reset()
    }
  })

  test('a closed browser has no address', () => {
    run('stop')
    assert.deepEqual([screen.what(), screen.url()], [null, null])
  })

  test('restart makes a new window', () => {
    run('goto', { url: 'http://other.test' })
    run('restart')
    assert.deepEqual(events.slice(-2), ['renew', HOME])
    run('stop')
    run('restart', { url: 'example.com' })
    assert.deepEqual([last(), screen.what()], ['http://example.com', 'page'])
  })

  test('a reload does not drop a page that is on its way', () => {
    run('goto', { url: 'http://slow.test' })
    isWaiting = true
    run('reload')
    assert.equal(last(), 'http://slow.test')
    screen.refresh() // at a set time
    assert.equal(last(), 'http://slow.test')
    isWaiting = false
    screen.refresh()
    assert.equal(last(), 'reload')
  })

  test('reload opens a closed browser', () => {
    run('reload')
    assert.deepEqual(events, ['open', HOME])
    run('reload')
    assert.equal(last(), 'reload')
  })

  test('clear works with a closed browser', () => {
    run('clear')
    assert.equal(cleared, 1)
    assert.equal(isOpen, false)
  })

  test('the address of the status is the one of the page', () => {
    run('home')
    screen.visited('http://home.test/next')
    assert.equal(screen.url(), 'http://home.test/next')
    for (const url of ['data:text/html,waiting', `${PLAYER}?x`]) screen.visited(url)
    assert.equal(screen.url(), 'http://home.test/next')
    run('goto', { url: 'https://a.test/live.m3u8' })
    screen.visited(`${PLAYER}?${encodeURIComponent('https://a.test/live.m3u8')}`)
    assert.equal(screen.url(), 'https://a.test/live.m3u8')
  })

  test('a new home page', () => {
    screen.homeChanged()
    assert.equal(isOpen, false, 'saving settings opens nothing')
    run('stop')
    run('home')
    run('stop')
    events = []
    screen.homeChanged('http://old.test/')
    assert.deepEqual(events, [])
    screen.homeChanged('about:blank')
    assert.notDeepEqual(events, [], 'an empty home page looks like the black page, and gives way')
  })
})

describe('a page that keeps crashing', () => {
  test('gives way to the start page after three times', () => {
    screen.goto('http://bad.test/')
    events = []
    for (const at of [0, 1000, 2000]) screen.pageEnded(at)
    assert.deepEqual(events, ['http://bad.test/', 'http://bad.test/', HOME])
    assert.equal(screen.url(), HOME)
  })

  test('but not when that was long ago', () => {
    screen.goto('http://bad.test/')
    for (const at of [0, 1000, 11 * 60 * 1000]) screen.pageEnded(at)
    assert.equal(screen.url(), 'http://bad.test/')
  })
})

describe('from OSC and UDP', () => {
  const receive = (cmd, value) => commands.receive('udp', '10.0.0.1', cmd, value)

  test('values and refusals', async () => {
    receive('goto')
    assert.equal(last(), HOME)
    receive('hide_cursor')
    assert.equal(cfg.hide_cursor, true)
    receive('set_reset_time', 30)
    assert.equal(cfg.reset_time, 30)
    for (const cmd of ['quit_app', 'watchdog', 'set_reset_time', 'dance', 'app', 'sync_ntp']) receive(cmd)
    await new Promise(setImmediate)
    assert.equal(warnings.length, 6, warnings.join('\n'))
    assert.match(warnings.at(-1), /no rights/)
    assert.deepEqual([events.includes('quit'), cfg.watchdog, cfg.reset_time], [false, undefined, 30])
  })
})
