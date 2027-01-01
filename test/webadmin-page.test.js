'use strict'

// The parts of the web admin that need no page, and how the page gets into app/webadmin.py
const { test, describe } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { execFileSync } = require('child_process')
const { embed, find } = require('../scripts/sync-webadmin.js')

const file = (name) => path.join(__dirname, '..', name)
const HTML = fs.readFileSync(file('electron/webadmin/index.html'), 'utf8').replaceAll('\r', '')
const pure = HTML.slice(HTML.indexOf('// ── Without the page'), HTML.indexOf('// ── End of the part without the page'))
const NAMES = ['esc', 'call', 'wholeNumber', 'appPill', 'appRules', 'onScreen', 'whyNot', 'blockedReason', 'once', 'COMMANDS', 'commandLines', 'inputField', 'startChanges', 'focusAfter']
const page = new Function(`${pure}; return { ${NAMES.join(', ')} }`)()
const unescape = (html) => html.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&')
const HOSTILE = `a'b"c<img src=x onerror=alert(1)>\\`

describe('web admin: texts from apps and the network', () => {
  test('are escaped also inside attributes', () => {
    assert.equal(page.esc(`<"'&>`), '&lt;&quot;&#39;&amp;&gt;')
    assert.equal(page.esc(null), '')
  })

  test('stay texts in a handler', () => {
    const name = `x'); alert(1);//"\\`
    const code = unescape(page.call('appAction', name, 'show'))
    let got
    new Function('appAction', code)((...args) => { got = args })
    assert.deepEqual(got, [name, 'show'])
    assert.doesNotMatch(page.call('f', name), /["'<>]/)
    assert.equal(unescape(page.call('loadAtStart', 'a', true, undefined)), 'loadAtStart("a", true, undefined)')
  })

  test('a field of an app has no handler of its own', () => {
    const html = page.inputField({ name: HOSTILE, label: HOSTILE, type: 'text', value: HOSTILE, hint: HOSTILE, is_entered: true, attributes: { onfocus: 'alert(1)', 'x" onblur="alert(2)': true, min: '1" autofocus="', required: true } })
    assert.doesNotMatch(html, /<img|onfocus|onblur| autofocus="/)
    assert.match(html, /min="1&quot; autofocus=&quot;" required/)
    let removed
    new Function('removeInput', unescape(/onclick="([^"]*);return false"/.exec(html)[1]))((name) => { removed = name })
    assert.equal(removed, HOSTILE)
  })
})

describe('web admin: apps', () => {
  const app = (more) => ({ status: 'ready', state: 'active', url: 'http://localhost:1/x', ...more })

  test('every state of both servers has words', () => {
    assert.deepEqual(page.appPill(app({ state: 'restarting' })), ['exited, restarting…', 'bad'])
    assert.deepEqual(page.appPill(app({ state: 'unknown' })), ['unknown', ''])
    assert.deepEqual(page.appPill(app({ state: 'toString' })), ['unknown', ''])
    assert.deepEqual(page.appPill(app({ status: 'installing' })), ['installing…', 'warn'])
    assert.deepEqual(page.appPill(app({ status: 'failed' })), ['install failed', 'bad'])
    assert.deepEqual(page.appPill(app({ status: 'failed', roomwire: {} })), ['not imported', 'bad'])
  })

  test('what can be done', () => {
    assert.deepEqual(page.appRules(app()), { isInstalled: true, isOn: true, canShow: true, canRestart: true })
    // a stopped app can be shown (the waiting page says why it does not load), but not restarted
    assert.deepEqual(page.appRules(app({ state: 'inactive' })), { isInstalled: true, isOn: false, canShow: true, canRestart: false })
    // crashed or restarting: Stop
    assert.equal(page.appRules(app({ state: 'failed' })).isOn, true)
    // a first installation
    assert.equal(page.appRules(app({ status: 'installing', state: 'inactive', url: null })).isInstalled, false)
    // an update: the old version still runs
    assert.equal(page.appRules(app({ status: 'installing', url: null })).isInstalled, true)
    assert.equal(page.appRules(app({ status: 'failed', state: 'inactive', url: null })).isInstalled, false)
  })
})

describe('web admin: words and values', () => {
  test('numbers are not replaced by a default', () => {
    assert.equal(page.wholeNumber('0', 0, 'no'), 0)
    assert.equal(page.wholeNumber('300', 10, 'no'), 300)
    for (const text of ['', ' ', '-1', '2.5', '1e3', 'x', '9']) assert.throws(() => page.wholeNumber(text, 10, 'no'), /no/, text)
  })

  test('what is on the screen', () => {
    assert.equal(page.onScreen({ screen: 'black', url: 'http://a/' }), 'Black screen')
    assert.equal(page.onScreen({ screen: 'test' }), 'Test picture')
    assert.equal(page.onScreen({ screen: 'screensaver' }), 'Screensaver')
    assert.equal(page.onScreen({ screen: 'page', url: 'http://a/' }), 'http://a/')
    assert.equal(page.onScreen({ screen: null, url: null }), '—')
  })

  test('why something is switched off', () => {
    const features = { quit: 'This device always runs AVAkiOSC', rotation: true, install_node: 'Included in AVAkiOSC' }
    assert.equal(page.whyNot(features, 'quit'), 'This device always runs AVAkiOSC')
    assert.equal(page.whyNot(features, 'rotation'), '')
    assert.equal(page.whyNot(undefined, 'quit'), '')
    const desktop = { platform: 'linux', features }
    const kiosk = { platform: 'kiosk', features: { install_node: 'Node.js is not available for the processor of this device' } }
    for (const device of [desktop, kiosk]) {
      assert.equal(page.blockedReason(device, { installed: true }, 'install_node'), '') // nothing to install
      assert.equal(page.blockedReason(device, undefined, 'install_node'), '') // not known yet
    }
    assert.equal(page.blockedReason(desktop, { installed: false }, 'install_node'), '') // the button is what helps
    assert.equal(page.blockedReason(kiosk, { installed: false }, 'install_node'), kiosk.features.install_node)
    assert.equal(page.blockedReason(desktop, { installed: true }, 'quit'), features.quit)
  })

  test('Save only says what was changed about the start', () => {
    const old = { mode: 'website', url: 'http://a/', app: '' }
    const form = { mode: 'website', url: 'http://a/', app: 'lobby' }
    assert.deepEqual(page.startChanges(form, old), {})
    assert.deepEqual(page.startChanges({ ...form, url: 'http://b/' }, old), { start_mode: 'website', start_url: 'http://b/' })
    assert.deepEqual(page.startChanges({ ...form, mode: 'app' }, old), { start_mode: 'app', start_app: 'lobby' })
    const app = { mode: 'app', url: 'http://a/', app: 'lobby' }
    assert.deepEqual(page.startChanges(app, app), {})
    assert.deepEqual(page.startChanges({ ...app, app: 'hall' }, app), { start_mode: 'app', start_app: 'hall' })
    assert.deepEqual(page.startChanges({ ...app, page: '/x' }, app), { start_mode: 'app', start_app: 'lobby', start_page: '/x' })
    assert.deepEqual(page.startChanges({ ...app, mode: 'website' }, app), { start_mode: 'website', start_url: 'http://a/' })
    // the list of apps is not there: the rest can be saved, but the app cannot be chosen
    assert.deepEqual(page.startChanges({ ...app, app: '' }, app), {})
    assert.throws(() => page.startChanges({ ...form, mode: 'app', app: '' }, old), /Choose an app/)
  })

  test('a field keeps what a line or a number cannot hold', () => {
    const field = (more) => page.inputField({ name: 'N', label: 'N', type: 'text', ...more })
    assert.match(field({ value: 'one\ntwo' }), /<textarea [^>]*>\none\ntwo<\/textarea>/)
    assert.match(field({ value: '\nsecond' }), />\n\nsecond</)
    assert.match(field({ type: 'number', value: '5,5' }), /<input type="text"[^>]*value="5,5"/)
    for (const value of ['', '5', '-2.5', '1e3']) assert.match(field({ type: 'number', value }), /<input type="number"/, value)
  })

  test('the keyboard stays in a row that is drawn again', () => {
    const button = (code, more) => ({ code, isButton: true, ...more })
    const now = [{ code: 'switch' }, button('show'), button('start'), button('restart', { isOff: true }), button('delete', { isDanger: true })]
    assert.equal(page.focusAfter('show', 0, now), 1)
    assert.equal(page.focusAfter('switch', -1, now), 0)
    assert.equal(page.focusAfter('stop', 1, now), 2) // Stop became Start
    assert.equal(page.focusAfter('restart', 2, now), 2) // switched off
    assert.equal(page.focusAfter('gone', 3, now), 2) // not Delete
    assert.equal(page.focusAfter('delete', 3, now), 4) // but it keeps it
    assert.equal(page.focusAfter('gone', 0, []), -1)
  })

  test('the commands are sent as the servers read them', () => {
    const samples = { url: 'http://a/', name: 'my-app', seconds: 5 }
    const of = (cmd) => page.COMMANDS.find((c) => c.cmd === cmd)
    assert.deepEqual(page.commandLines(of('goto'), 'udp', samples), [{ text: 'goto http://a/' }])
    assert.deepEqual(page.commandLines(of('app'), 'http', samples), [{ text: '{"cmd":"app","params":{"name":"my-app"}}' }])
    assert.deepEqual(page.commandLines(of('home'), 'osc', samples), [{ label: 'address', text: '/home' }])
    assert.deepEqual(page.commandLines(of('hide_cursor'), 'osc', samples).map((l) => l.text), ['/hide_cursor', '1', '0'])
    for (const cmd of ['start', 'restart', 'stop', 'clear', 'restart_app', 'sync_ntp', 'launch_at_login', 'hardware_video']) assert.ok(of(cmd), cmd)
    assert.deepEqual(page.COMMANDS.filter((c) => c.isOnlyHttp).map((c) => c.cmd), ['watchdog', 'quit_app'])
  })
})

describe('web admin: polling', () => {
  test('never twice at a time, and a call meanwhile runs it once more', async () => {
    let running = 0
    let most = 0
    let runs = 0
    const load = page.once(async () => {
      most = Math.max(most, ++running)
      await new Promise((resolve) => setTimeout(resolve, 5))
      running--
      runs++
    })
    const first = load()
    assert.equal(load.isBusy(), true)
    load()
    load()
    await first
    assert.deepEqual([most, runs, load.isBusy()], [1, 2, false])
  })
})

describe('web admin: the copy in app/webadmin.py', () => {
  const server = fs.readFileSync(file('app/webadmin.py'), 'utf8')

  test('is the same page (node scripts/sync-webadmin.js)', () => {
    const { from, to } = find(server)
    assert.match(server, /^PAGE_TEMPLATE = r"""/m)
    assert.equal(server.slice(from, to).replaceAll('\r', ''), HTML)
  })

  test('the script changes only the page and keeps the line ends', () => {
    const before = 'a = "\\\\"\r\nPAGE_TEMPLATE = """old \\\\n\r\n"""\r\n\r\n@app.route\r\n'
    const after = embed(before, "x = '\\n' $& $'\ny\n")
    assert.equal(after, 'a = "\\\\"\r\nPAGE_TEMPLATE = r"""x = \'\\n\' $& $\'\r\ny\r\n"""\r\n\r\n@app.route\r\n')
    assert.equal(embed(after, "x = '\\n' $& $'\r\ny\r\n"), after)
    assert.equal(embed('PAGE_TEMPLATE = r"""a"""\n', 'b\r\n'), 'PAGE_TEMPLATE = r"""b\n"""\n')
  })

  test('the script refuses what a raw string cannot hold', () => {
    for (const bad of ['a """ b', 'a\\', 'a"']) assert.throws(() => embed('PAGE_TEMPLATE = """"""', bad), /must not/, bad)
    assert.throws(() => embed('x = 1', 'a'), /no PAGE_TEMPLATE/)
  })

  test('--check says whether it has to be run', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-sync-'))
    const [html, py] = [path.join(dir, 'index.html'), path.join(dir, 'webadmin.py')]
    fs.writeFileSync(html, 'new\n')
    fs.writeFileSync(py, 'PAGE_TEMPLATE = """old"""\n')
    const run = (...args) => execFileSync(process.execPath, [file('scripts/sync-webadmin.js'), ...args, html, py], { stdio: 'pipe' })
    assert.throws(() => run('--check'), /sync-webadmin/)
    run()
    run('--check')
    assert.equal(fs.readFileSync(py, 'utf8'), 'PAGE_TEMPLATE = r"""new\n"""\n')
    fs.rmSync(dir, { recursive: true })
  })
})
