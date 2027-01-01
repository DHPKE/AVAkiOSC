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
const NAMES = ['esc', 'call', 'wholeNumber', 'appPill', 'appRules', 'onScreen', 'whyNot', 'blockedReason', 'once', 'COMMANDS', 'commandLines', 'inputField', 'startChanges', 'focusAfter', 'updateView', 'isCheckDue', 'UPDATE_BUSY']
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

describe('web admin: the group Update', () => {
  const releases = 'https://github.com/DHPKE/AvaScanPorts/releases/tag/'
  const u = (more) => ({ version: '0.3.1', latest: '0.3.1', available: false, notes_url: releases + 'avakiosc-v0.3.1', download_url: releases + 'updates', checked_at: '2027-01-02T10:00:00Z', state: 'idle', progress: null, error: null, updated_from: null, can_install: true, needs_confirmation: null, ...more })
  const newer = (more) => u({ latest: '0.3.2', available: true, notes_url: releases + 'avakiosc-v0.3.2', ...more })
  const view = (...args) => page.updateView(...args)

  test('before the device has answered', () => {
    const v = view(null)
    assert.deepEqual([v.latest, v.canCheck, v.install, v.progress], ['—', false, '', null])
  })

  test('up to date, available, never checked', () => {
    const same = view(u())
    assert.deepEqual([same.installed, same.latest, same.canCheck, same.install, same.note], ['0.3.1', 'Up to date', true, '', ''])
    assert.match(same.checked, /^Checked .*2027/)
    assert.equal(same.notes, releases + 'avakiosc-v0.3.1')
    const more = view(newer())
    assert.deepEqual([more.latest, more.install, more.canInstall, more.note, more.download], ['Version 0.3.2 is available', 'Update to 0.3.2', true, '', ''])
    const never = view(u({ latest: null, notes_url: null, checked_at: null }))
    assert.deepEqual([never.latest, never.checked, never.install, never.notes], ['Not checked yet', '', '', ''])
  })

  test('not "Up to date" while the new version is still being installed', () => {
    const v = view(u({ version: '0.3.2', latest: '0.3.2', state: 'installing' }))
    assert.equal(v.latest, 'Version 0.3.2 is being installed')
  })

  test('nothing can be pressed while something is on the way', () => {
    for (const v of [view(u({ state: 'checking' })), view(newer(), 'checking')]) {
      assert.deepEqual([v.latest, v.canCheck, v.canInstall, v.progress], ['Checking…', false, false, null])
    }
    const starting = view(newer(), 'starting')
    assert.deepEqual([starting.step, starting.progress, starting.canCheck, starting.canInstall], ['Starting the update…', -1, false, false])
    const loading = view(newer({ state: 'downloading', progress: 42.4 }))
    assert.deepEqual([loading.step, loading.progress, loading.canCheck, loading.canInstall], ['Downloading version 0.3.2… 42 %', 42, false, false])
    assert.match(loading.note, /screen goes dark/)
    const installing = view(newer({ state: 'installing', needs_confirmation: 'Windows asks for permission on the screen of this computer' }))
    assert.deepEqual([installing.step, installing.progress], ['Installing version 0.3.2…', -1])
    assert.equal(installing.note, 'Windows asks for permission on the screen of this computer')
    assert.deepEqual([...page.UPDATE_BUSY], ['checking', 'downloading', 'installing'])
  })

  test('while the program is gone', () => {
    const v = view(newer({ state: 'installing', progress: 80 }), '', 20000)
    assert.deepEqual([v.step, v.progress, v.canCheck, v.canInstall, v.isBad], ['Restarting…', -1, false, false, false])
    assert.match(view(newer({ state: 'installing' }), '', 301000).note, /No answer for some minutes/)
    // offline without an update: what was known stays, and nothing can be pressed
    assert.deepEqual([view(newer(), '', 1000).canCheck, view(newer(), '', 1000).canInstall, view(newer(), '', 1000).progress], [false, false, null])
  })

  test('done, and only then "Updated from"', () => {
    const done = view(u({ state: 'done', updated_from: '0.3.0', latest: null }))
    assert.deepEqual([done.latest, done.note], ['Up to date', 'Updated from 0.3.0 to 0.3.1'])
    assert.doesNotMatch(view(u({ state: 'installing', updated_from: '0.3.0' })).note, /Updated from/)
  })

  test('failed, and a failed check', () => {
    const failed = view(newer({ state: 'failed', error: 'The new version did not start. Version 0.3.1 is back' }))
    assert.deepEqual([failed.latest, failed.isBad, failed.install, failed.canInstall, failed.canCheck], ['The new version did not start. Version 0.3.1 is back', true, 'Update to 0.3.2', true, true])
    const offline = view(u({ latest: null, error: 'github.com cannot be reached. Is this device connected to the internet?' }))
    assert.deepEqual([offline.isBad, offline.canCheck, offline.install], [true, true, ''])
    assert.match(offline.latest, /cannot be reached/)
  })

  test('where it is not possible: the button is off, with the sentence and the page to download from', () => {
    const why = 'Only an installed AVAkiOSC can update itself'
    const v = view(newer({ can_install: why }))
    assert.deepEqual([v.install, v.canInstall, v.note, v.download], ['Update to 0.3.2', false, why, releases + 'updates'])
    const none = view(u({ can_install: why }))
    assert.deepEqual([none.latest, none.install, none.canInstall, none.note], ['Up to date', 'Update', false, why])
    const missing = 'There is no package of 0.3.2 for this device yet'
    assert.equal(view(newer({ can_install: missing })).note, missing)
  })

  test('only links to https', () => {
    const v = view(newer({ can_install: 'no', notes_url: 'javascript:alert(1)', download_url: 'http://a/' }))
    assert.deepEqual([v.notes, v.download], ['', ''])
  })

  test('opening the System page asks the internet only after an hour, and not over a result', () => {
    const now = Date.parse('2027-01-02T12:00:00Z')
    assert.equal(page.isCheckDue(u({ checked_at: null }), now), true)
    assert.equal(page.isCheckDue(u({ checked_at: '2027-01-02T10:59:00Z' }), now), true)
    assert.equal(page.isCheckDue(u({ checked_at: '2027-01-02T11:01:00Z' }), now), false)
    for (const state of ['checking', 'downloading', 'installing', 'done', 'failed']) assert.equal(page.isCheckDue(u({ state, checked_at: null }), now), false, state)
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
