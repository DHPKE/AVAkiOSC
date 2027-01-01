'use strict'

// The Update function of the desktop app and the root helper of Linux. Address and keys are fixed in the code, so a
// copy of it with the address of a server of its own and a key pair of its own is tested.
const assert = require('assert/strict')
const crypto = require('crypto')
const fs = require('fs')
const http = require('http')
const os = require('os')
const path = require('path')
const { spawn, spawnSync } = require('child_process')
const { EventEmitter } = require('events')
const { PassThrough } = require('stream')
const { after, before, beforeEach, describe, test } = require('node:test')

const REPO = path.join(__dirname, '..')
const work = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-upd-'))
const keys = crypto.generateKeyPairSync('ed25519')
const publicKey = keys.publicKey.export({ format: 'der', type: 'spki' }).toString('base64')
const answers = new Map() // path -> (request, response)
let server, base, core, createUpdater

function patch (file, changes) {
  let text = fs.readFileSync(path.join(REPO, file), 'utf8')
  for (const [from, to] of changes) {
    assert.ok(from.test(text), `${file}: ${from}`)
    text = text.replace(from, () => to)
  }
  fs.mkdirSync(path.dirname(path.join(work, file)), { recursive: true })
  fs.writeFileSync(path.join(work, file), text)
}

before(async () => {
  server = http.createServer((req, res) => {
    const answer = answers.get(req.url)
    if (answer) return answer(req, res)
    res.writeHead(404).end('no')
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  base = `http://127.0.0.1:${server.address().port}/`
  patch('packaging/update/core.js', [
    [/const ADDRESS = .*/, `const ADDRESS = '${base}updates/avakiosc.json'`],
    [/const PREFIX = .*/, `const PREFIX = '${base}download/'`],
    [/const PROTOCOL = .*/, "const PROTOCOL = 'http:'"],
    [/const KEYS = \[[^\]]*\]/, `const KEYS = ['MCowBQYDK2VwAyEADEnmrGjv2Zs7Xo48h2j5NkAeOewAHl4eSWcfqI9JYvI=', '${publicKey}']`]
  ])
  patch('electron/update.js', [])
  core = require(path.join(work, 'packaging/update/core.js'))
  ;({ createUpdater } = require(path.join(work, 'electron/update.js')))
})
after(() => {
  server.close()
  server.closeAllConnections()
  try { fs.rmSync(work, { recursive: true, force: true }) } catch { /* something still ends */ }
})
beforeEach(() => answers.clear())

const sha256 = (data) => crypto.createHash('sha256').update(data).digest('hex')
const serve = (url, body, status = 200) => answers.set(url, (_req, res) => res.writeHead(status, { 'Content-Length': Buffer.byteLength(body) }).end(body))

function envelope (payload, key = keys.privateKey) {
  const bytes = Buffer.from(typeof payload === 'string' ? payload : JSON.stringify(payload))
  return JSON.stringify({ payload: bytes.toString('base64'), signature: crypto.sign(null, bytes, key).toString('base64') })
}

/** Publishes a version with one file of the given content for each key. */
function publish (version, files = {}, extra = {}) {
  const entries = {}
  for (const [key, content] of Object.entries(files)) {
    serve(`/download/v${version}/${key}`, content)
    entries[key] = { name: key, url: `${base}download/v${version}/${key}`, size: content.length, sha256: sha256(content) }
  }
  serve('/updates/avakiosc.json', envelope({ app: 'avakiosc', version, notes_url: `https://github.com/DHPKE/AvaScanPorts/releases/tag/v${version}`, files: entries, ...extra }))
}

const newFolder = () => fs.mkdtempSync(path.join(work, 't-'))

async function until (isDone, what = 'it') {
  const end = Date.now() + 15000
  while (!isDone()) {
    assert.ok(Date.now() < end, `${what} did not happen`)
    await new Promise((resolve) => setTimeout(resolve, 20))
  }
}

describe('what is accepted', () => {
  test('the shipped code has the address, both keys and only https', () => {
    const shipped = require('../packaging/update/core.js')
    assert.equal(shipped.ADDRESS, 'https://github.com/DHPKE/AvaScanPorts/releases/download/updates/avakiosc.json')
    const text = fs.readFileSync(path.join(REPO, 'packaging/update/core.js'), 'utf8')
    assert.match(text, /const PROTOCOL = 'https:'/)
    assert.equal(text.match(/MCowBQYDK2VwAyE[A-Za-z0-9+/=]+/g).length, 2)
    for (const file of ['packaging/update/core.js', 'packaging/update/root-update.js', 'electron/update.js']) {
      assert.doesNotMatch(fs.readFileSync(path.join(REPO, file), 'utf8'), /env\.(AVK|AVAKIOSC_UPDATE)|argv.*(url|key)/i)
    }
  })

  test('versions', () => {
    assert.ok(core.isNewer('0.3.10', '0.3.9'))
    assert.ok(core.isNewer('1.0.0', '0.99.99'))
    for (const [a, b] of [['0.3.1', '0.3.1'], ['0.3.0', '0.3.1'], ['0.4', '0.3.1'], ['0.4.0-beta', '0.3.1'], [null, '0.3.1'], ['9.9.9 ', '0.3.1']]) {
      assert.equal(core.isNewer(a, b), false, `${a} ${b}`)
    }
  })

  test('a signed list of updates', async () => {
    publish('0.3.2')
    assert.equal((await core.fetchManifest()).version, '0.3.2')
  })

  test('nothing else', async () => {
    const other = crypto.generateKeyPairSync('ed25519').privateKey
    const good = { app: 'avakiosc', version: '0.3.2', files: {} }
    const changed = JSON.parse(envelope(good))
    changed.payload = Buffer.from(JSON.stringify({ ...good, version: '9.0.0' })).toString('base64')
    for (const [body, message] of [
      [envelope(good, other), /signature of the update is wrong/],
      [JSON.stringify(changed), /signature of the update is wrong/],
      [envelope({ ...good, app: 'avascan' }), /is not valid/],
      [envelope({ ...good, version: '1.0' }), /is not valid/],
      [envelope('null'), /is not valid/],
      ['<html>', /is not valid/],
      ['x'.repeat(1024 * 1024 + 1), /is not valid/]
    ]) {
      serve('/updates/avakiosc.json', body)
      await assert.rejects(core.fetchManifest(), message)
    }
  })

  test('says why there is no list', async () => {
    await assert.rejects(core.fetchManifest(), /No updates are published at the moment. Try again later/)
    answers.set('/updates/avakiosc.json', (_req, res) => res.destroy())
    await assert.rejects(core.fetchManifest(), /github.com cannot be reached. Is this device connected to the internet\?/)
    answers.set('/updates/avakiosc.json', () => {})
    await assert.rejects(core.fetchManifest(200), /cannot be reached/)
    serve('/updates/avakiosc.json', 'busy', 503)
    await assert.rejects(core.fetchManifest(), /error \(503\)/)
  })

  test('follows redirects, but not to another protocol', async () => {
    publish('0.3.2')
    const list = answers.get('/updates/avakiosc.json')
    answers.set('/elsewhere', list)
    answers.set('/updates/avakiosc.json', (_req, res) => res.writeHead(302, { Location: '/elsewhere' }).end())
    assert.equal((await core.fetchManifest()).version, '0.3.2')
    for (const location of ['ftp://127.0.0.1/x', 'data:text/plain,x', 'https://127.0.0.1:1/x']) {
      answers.set('/updates/avakiosc.json', (_req, res) => res.writeHead(302, { Location: location }).end())
      await assert.rejects(core.fetchManifest(), /not safe/)
    }
  })

  test('the shipped code refuses a redirect to http', async () => {
    const text = fs.readFileSync(path.join(work, 'packaging/update/core.js'), 'utf8').replace("const PROTOCOL = 'http:'", "const PROTOCOL = 'https:'")
    const strict = path.join(newFolder(), 'core.js')
    fs.writeFileSync(strict, text)
    publish('0.3.2')
    await assert.rejects(require(strict).fetchManifest(), /not safe/)
  })

  test('only files below the address of the releases', () => {
    const file = (url, more) => core.fileFor({ files: { a: { url, size: 1, sha256: 'a'.repeat(64), ...more } } }, 'a')
    assert.equal(file(`${base}download/v/a`).size, 1)
    for (const url of [`${base}elsewhere/a`, `${base}download/../evil`, `${base}download/%2e%2e/evil`, 'file:///etc/passwd', `http://evil.example/download/a`, 5]) {
      assert.throws(() => file(url), /is not valid/, String(url))
    }
    for (const more of [{ size: 0 }, { size: '1' }, { size: 3 * 1024 ** 3 }, { sha256: 'ab' }]) assert.throws(() => file(`${base}download/a`, more), /is not valid/)
    assert.equal(core.fileFor({ files: {} }, '__proto__'), null)
  })

  test('a download with the wrong size or checksum is not kept', async () => {
    const target = path.join(newFolder(), 'file')
    const content = Buffer.from('the new version')
    const good = { url: `${base}download/f`, size: content.length, sha256: sha256(content) }
    serve('/download/f', content)
    const steps = []
    await core.download(good, target, (p) => steps.push(p))
    assert.deepEqual([fs.readFileSync(target, 'utf8'), steps.at(-1)], ['the new version', 100])
    for (const wrong of [{ sha256: 'a'.repeat(64) }, { size: content.length + 1 }, { size: content.length - 1 }]) {
      await assert.rejects(core.download({ ...good, ...wrong }, target), /not the file that was published/)
      assert.equal(fs.existsSync(target), false)
    }
    serve('/download/f', 'x', 500)
    await assert.rejects(core.download(good, target), /answers with 500/)
    answers.set('/download/f', (_req, res) => { res.writeHead(200, { 'Content-Length': 100 }); res.write('abc') })
    await assert.rejects(core.download(good, target, undefined, 300), /broke off/)
    assert.equal(fs.existsSync(target), false)
    serve('/download/f', content)
    await assert.rejects(core.download(good, path.join(target, 'no', 'such')), /cannot be saved/)
  })

  test('asks for free space first', () => {
    assert.throws(() => core.needSpace(work, 1e18), /Not enough free space/)
    core.needSpace(work, 1)
  })
})

/** Stands in for a started program. */
function fakeChild (lines = [], code = 0) {
  const child = new EventEmitter()
  child.stdout = new PassThrough()
  child.unref = () => {}
  setImmediate(() => {
    child.emit('spawn')
    for (const line of lines) child.stdout.write(JSON.stringify(line) + '\n')
    child.stdout.end()
    setTimeout(() => child.emit('close', code), 30)
  })
  return child
}

/** An AVAkiOSC 0.3.1 in a folder of its own, that does not really start or end anything. */
function makeApp (options = {}) {
  const dir = options.dir || newFolder()
  const calls = []
  const spawned = []
  const userData = path.join(dir, 'user')
  const resources = path.join(dir, 'program', 'resources')
  fs.mkdirSync(path.join(resources, 'update'), { recursive: true })
  const app = {
    dir,
    calls,
    spawned,
    userData,
    resources,
    note: () => JSON.parse(fs.readFileSync(path.join(userData, 'update.json'), 'utf8')),
    updater: createUpdater({
      version: '0.3.1',
      isPackaged: true,
      userData,
      resources,
      execPath: path.join(dir, 'program', 'avakiosc'),
      args: ['--no-sandbox'],
      platform: 'linux',
      arch: 'x64',
      env: {},
      pid: 4242,
      log: () => {},
      pkexec: process.execPath,
      startTries: 20,
      goneTries: 4,
      endApps: async () => calls.push('endApps'),
      quit: () => calls.push('quit'),
      relaunch: () => calls.push('relaunch'),
      run: async (command) => ({ code: 1, stdout: '', stderr: `${command} is not there` }),
      spawn: (command, params, how) => {
        spawned.push({ command, params, how })
        return fakeChild()
      },
      ...options.host
    })
  }
  return app
}

const appImageApp = async (options = {}) => {
  const dir = newFolder()
  const image = path.join(dir, 'AVAkiOSC.AppImage')
  fs.writeFileSync(image, 'old')
  const app = makeApp({ dir, host: { env: { APPIMAGE: image, APPDIR: '/tmp/mount' }, ...options } })
  await app.updater.start()
  return { ...app, image }
}

const finished = (app) => until(() => app.calls.includes('quit') || app.updater.status().state === 'failed', 'the end of the update')

describe('GET, check and install', () => {
  test('not packaged', async () => {
    const app = makeApp({ host: { isPackaged: false } })
    await app.updater.start()
    assert.equal(app.updater.canInstall(), 'Only an installed AVAkiOSC can update itself')
  })

  test('the answer has all its keys, and nothing asks by itself', async () => {
    let asked = 0
    answers.set('/updates/avakiosc.json', (_req, res) => { asked++; res.end() })
    const { updater } = await appImageApp()
    assert.deepEqual(updater.status(), {
      version: '0.3.1', latest: null, available: false, notes_url: null, download_url: 'https://github.com/DHPKE/AvaScanPorts/releases/tag/updates',
      checked_at: null, state: 'idle', progress: null, error: null, updated_from: null, can_install: true, needs_confirmation: null
    })
    assert.equal(asked, 0)
  })

  test('a check finds the newer version, and a failed one keeps it', async () => {
    const { updater } = await appImageApp()
    publish('0.3.2', { 'appimage-x64': Buffer.from('new') })
    let answer = await updater.check()
    assert.deepEqual([answer.latest, answer.available, answer.state, answer.error, answer.can_install], ['0.3.2', true, 'idle', null, true])
    assert.match(answer.checked_at, /^\d{4}-\d\d-\d\dT/)
    assert.match(answer.notes_url, /v0\.3\.2$/)
    answers.clear()
    answer = await updater.check()
    assert.deepEqual([answer.latest, answer.state], ['0.3.2', 'idle'])
    assert.match(answer.error, /No updates are published/)
  })

  test('the same and a lower version are not installed', async () => {
    const { updater } = await appImageApp()
    for (const version of ['0.3.1', '0.3.0']) {
      publish(version, { 'appimage-x64': Buffer.from('new') })
      assert.equal((await updater.check()).available, false)
      await assert.rejects(updater.install(version), /not the newest version/)
    }
  })

  test('only the known version is installed', async () => {
    const { updater } = await appImageApp()
    await assert.rejects(updater.install('0.3.2'), /Check for updates first/)
    publish('0.3.2', { 'appimage-x64': Buffer.from('new') })
    await updater.check()
    await assert.rejects(updater.install('0.4.0'), /Check for updates first/)
    await assert.rejects(updater.install(undefined), /Check for updates first/)
  })

  test('no package for this device', async () => {
    const { updater } = await appImageApp()
    publish('0.3.2', { 'appimage-arm64': Buffer.from('new') })
    const answer = await updater.check()
    assert.equal(answer.can_install, 'There is no package of 0.3.2 for this device yet')
    await assert.rejects(updater.install('0.3.2'), /no package of 0.3.2/)
  })
})

test('the web admin asks for the password, and refuses other sites', async () => {
  const { createWebApi } = require('../electron/webapi.js')
  const asked = []
  const web = http.createServer(createWebApi({
    config: () => ({ web_user: 'a', web_pass: 'b' }),
    features: () => ({}),
    update: { status: () => ({ state: 'idle' }), check: async () => (asked.push('check'), { state: 'idle' }), install: async (version) => (asked.push(version), { ok: true }) }
  }))
  await new Promise((resolve) => web.listen(0, '127.0.0.1', resolve))
  const ask = async (method, url, headers = {}, body) => {
    const response = await fetch(`http://127.0.0.1:${web.address().port}${url}`, { method, body, headers: { authorization: 'Basic ' + Buffer.from('a:b').toString('base64'), ...headers } })
    return [response.status, await response.json()]
  }
  try {
    assert.equal((await ask('GET', '/api/update', { authorization: '' }))[0], 401)
    assert.deepEqual(await ask('GET', '/api/update'), [200, { state: 'idle' }])
    assert.equal((await ask('POST', '/api/update/install', { origin: 'http://evil.example' }, '{"version":"0.3.2"}'))[0], 403)
    assert.equal((await ask('GET', '/api/update/install'))[0], 405)
    assert.deepEqual(await ask('POST', '/api/update/check'), [200, { state: 'idle' }])
    assert.deepEqual(await ask('POST', '/api/update/install', {}, '{"version":"0.3.2"}'), [200, { ok: true }])
    assert.deepEqual(asked, ['check', '0.3.2'])
  } finally {
    web.close()
    web.closeAllConnections()
  }
})

describe('AppImage', () => {
  test('is replaced under its name and started again', async () => {
    const app = await appImageApp()
    publish('0.3.2', { 'appimage-x64': Buffer.from('the new one') })
    await app.updater.check()
    assert.deepEqual(await app.updater.install('0.3.2'), { ok: true })
    await assert.rejects(app.updater.install('0.3.2'), /An update is already running/)
    await finished(app)
    assert.equal(fs.readFileSync(app.image, 'utf8'), 'the new one')
    assert.deepEqual(app.calls, ['endApps', 'quit'])
    const [{ command, params, how }] = app.spawned
    assert.equal(command, '/bin/sh')
    const old = path.join(fs.realpathSync(app.dir), '.AVAkiOSC-old')
    assert.deepEqual(params.slice(3), ['4242', path.join(app.userData, 'update-started'), path.join(app.userData, 'update-rolled-back'), old,
      fs.realpathSync(app.image), '20', '4', app.image, '--no-sandbox'])
    assert.equal(fs.readFileSync(old, 'utf8'), 'old') // kept until the new one runs
    assert.deepEqual([how.detached, how.env.APPIMAGE, how.env.APPDIR], [true, undefined, undefined])
    assert.deepEqual([app.note().from, app.note().to], ['0.3.1', '0.3.2'])
    assert.deepEqual(fs.readdirSync(app.dir).sort(), ['.AVAkiOSC-old', 'AVAkiOSC.AppImage', 'program', 'user'])
  })

  test('a damaged download changes nothing, and can be tried again', async () => {
    const app = await appImageApp()
    publish('0.3.2', { 'appimage-x64': Buffer.from('the new one') })
    await app.updater.check()
    serve('/download/v0.3.2/appimage-x64', 'the bad one')
    await app.updater.install('0.3.2')
    await finished(app)
    const answer = app.updater.status()
    assert.deepEqual([answer.state, answer.progress], ['failed', null])
    assert.match(answer.error, /not the file that was published/)
    assert.equal(fs.readFileSync(app.image, 'utf8'), 'old')
    assert.deepEqual([app.calls, app.spawned], [[], []])
    assert.equal(fs.existsSync(path.join(app.userData, 'update.json')), false)
    publish('0.3.2', { 'appimage-x64': Buffer.from('the new one') })
    await app.updater.install('0.3.2')
    await finished(app)
    assert.equal(fs.readFileSync(app.image, 'utf8'), 'the new one')
  })

  test('without the helper for the restart AVAkiOSC starts itself', async () => {
    const app = await appImageApp({
      spawn: () => {
        const child = new EventEmitter()
        setImmediate(() => child.emit('error', new Error('no shell')))
        return child
      }
    })
    publish('0.3.2', { 'appimage-x64': Buffer.from('new') })
    await app.updater.check()
    await app.updater.install('0.3.2')
    await finished(app)
    assert.deepEqual(app.calls, ['endApps', 'relaunch', 'quit'])
  })
})

describe('after the start', () => {
  const withNote = async (note) => {
    const dir = newFolder()
    fs.mkdirSync(path.join(dir, 'user', 'updates'), { recursive: true })
    fs.writeFileSync(path.join(dir, 'user', 'update.json'), JSON.stringify(note))
    fs.writeFileSync(path.join(dir, 'user', 'updates', 'old-setup.exe'), 'x')
    const app = makeApp({ dir })
    await app.updater.start()
    assert.deepEqual(fs.readdirSync(path.join(app.userData, 'updates')), [])
    return { app, answer: app.updater.status() }
  }

  test('done', async () => {
    const { app, answer } = await withNote({ from: '0.3.0', to: '0.3.1', at: Date.now() - 1000 })
    assert.deepEqual([answer.state, answer.updated_from, answer.error], ['done', '0.3.0', null])
    publish('0.3.1')
    const checked = await app.updater.check()
    assert.deepEqual([checked.state, checked.updated_from], ['idle', null])
    assert.equal(fs.existsSync(path.join(app.userData, 'update.json')), false)
  })

  test('failed, with the reason of the helper', async () => {
    const { answer } = await withNote({ from: '0.3.1', to: '0.3.2', at: Date.now(), error: 'The installer did not finish the update (2)' })
    assert.deepEqual([answer.state, answer.updated_from], ['failed', null])
    assert.equal(answer.error, 'The installer did not finish the update (2). Version 0.3.1 still runs')
  })

  test('the result is gone a day later, also while AVAkiOSC keeps running', async () => {
    const dir = newFolder()
    fs.mkdirSync(path.join(dir, 'user'), { recursive: true })
    fs.writeFileSync(path.join(dir, 'user', 'update.json'), JSON.stringify({ from: '0.3.0', to: '0.3.1', at: Date.now() }))
    let late = 0
    const app = makeApp({ dir, host: { now: () => Date.now() + late } })
    await app.updater.start()
    assert.equal(app.updater.status().state, 'done')
    late = 25 * 60 * 60 * 1000
    const answer = app.updater.status()
    assert.deepEqual([answer.state, answer.updated_from, answer.error], ['idle', null, null])
  })

  test('says so when the new version did not start', async () => {
    const dir = newFolder()
    fs.mkdirSync(path.join(dir, 'user'), { recursive: true })
    fs.writeFileSync(path.join(dir, 'user', 'update.json'), JSON.stringify({ from: '0.3.1', to: '0.3.2', at: Date.now() }))
    fs.writeFileSync(path.join(dir, 'user', 'update-rolled-back'), '')
    const app = makeApp({ dir })
    await app.updater.start()
    assert.equal(app.updater.status().error, 'The new version did not start. Version 0.3.1 is back')
    assert.equal(fs.existsSync(path.join(dir, 'user', 'update-rolled-back')), false)
  })

  test('tells the restart script that it runs, and only then removes the version from before', async () => {
    const dir = newFolder()
    const image = path.join(dir, 'AVAkiOSC.AppImage')
    const old = path.join(dir, '.AVAkiOSC-old')
    fs.writeFileSync(image, 'new')
    fs.writeFileSync(old, 'old')
    const app = makeApp({ dir, host: { env: { APPIMAGE: image }, settle: 150 } })
    await app.updater.start()
    assert.ok(fs.existsSync(old))
    // The name and the place are a promise to the versions before: their scripts wait for this file
    const started = path.join(app.userData, 'update-started')
    await until(() => fs.existsSync(started) && !fs.existsSync(old), 'the word to the script')
  })

  test('says that it runs also when an update is on its way by then, and keeps the version from before', async () => {
    const dir = newFolder()
    const image = path.join(dir, 'AVAkiOSC.AppImage')
    const old = path.join(dir, '.AVAkiOSC-old')
    fs.writeFileSync(image, 'new')
    fs.writeFileSync(old, 'old')
    const app = makeApp({ dir, host: { env: { APPIMAGE: image }, settle: 300 } })
    await app.updater.start()
    publish('0.3.2', { 'appimage-x64': Buffer.from('the next') })
    answers.set('/download/v0.3.2/appimage-x64', () => {}) // the download never ends
    await app.updater.check()
    await app.updater.install('0.3.2')
    await until(() => fs.existsSync(path.join(app.userData, 'update-started')), 'the word to the script')
    assert.equal(app.updater.status().state, 'downloading')
    assert.ok(fs.existsSync(old))
  })

  test('forgotten after a day, and a broken note does no harm', async () => {
    assert.equal((await withNote({ from: '0.3.0', to: '0.3.1', at: Date.now() - 25 * 60 * 60 * 1000 })).answer.state, 'idle')
    assert.equal((await withNote('nonsense')).answer.state, 'idle')
  })
})

describe('.deb and unpacked', () => {
  const FOLDER = (dir) => path.join(dir, 'program')

  async function rootApp ({ lines = [], code = 0, allowed = 0, unpacked = false, owner = 'avakiosc: /opt/AVAkiOSC/avakiosc', pkexec = process.execPath } = {}) {
    const dir = newFolder()
    const update = path.join(FOLDER(dir), 'resources', 'update')
    fs.mkdirSync(update, { recursive: true })
    fs.writeFileSync(path.join(update, 'avakiosc-update'), '')
    if (unpacked) fs.writeFileSync(path.join(update, 'unpacked'), '')
    const asked = []
    const spawned = []
    const app = makeApp({
      dir,
      host: {
        linuxFolder: FOLDER(dir),
        pkexec,
        run: async (command, params) => {
          asked.push([command, ...params])
          if (command === 'dpkg') return { code: owner ? 0 : 1, stdout: owner || '' }
          return { code: command === 'pkcheck' ? allowed : 1, stdout: '' }
        },
        spawn: (command, params) => {
          spawned.push([command, ...params])
          return command === 'pkexec' ? fakeChild(lines, code) : fakeChild()
        }
      }
    })
    await app.updater.start()
    return { ...app, asked, spawned }
  }

  test('asks whether this user may, and says so if not', async () => {
    const app = await rootApp()
    assert.equal(app.updater.canInstall(), true)
    assert.deepEqual(app.asked.at(-1), ['pkcheck', '--action-id', 'com.dhpke.avakiosc.update', '--process', '4242'])
    for (const options of [{ allowed: 1 }, { allowed: 2 }, { allowed: -1, unpacked: true }]) {
      assert.match((await rootApp(options)).updater.canInstall(), /may not install programs/)
    }
    assert.match((await rootApp({ owner: null })).updater.canInstall(), /not installed with a package/)
    assert.match((await rootApp({ pkexec: '/not/there/pkexec' })).updater.canInstall(), /has no pkexec/)
  })

  test('another folder than /opt/AVAkiOSC cannot', async () => {
    const dir = newFolder()
    const app = makeApp({ dir, host: { run: async () => ({ code: 0, stdout: 'avakiosc: x' }) } })
    await app.updater.start()
    assert.match(app.updater.canInstall(), /may not install programs/)
  })

  test('started while the helper still installs: waits, then starts the new version', async () => {
    const dir = newFolder()
    const update = path.join(FOLDER(dir), 'resources', 'update')
    const lockFile = path.join(dir, 'lock')
    fs.mkdirSync(update, { recursive: true })
    fs.writeFileSync(path.join(update, 'unpacked'), '')
    fs.writeFileSync(path.join(update, 'version'), '0.3.1')
    fs.writeFileSync(path.join(update, 'avakiosc-update'), '')
    fs.writeFileSync(lockFile, String(process.pid))
    const app = makeApp({ dir, host: { linuxFolder: FOLDER(dir), lockFile, poll: 20, run: async () => ({ code: 0, stdout: '' }) } })
    const started = app.updater.start()
    await until(() => app.updater.status().state === 'installing')
    await assert.rejects(app.updater.install('0.3.2'), /already running/)
    fs.writeFileSync(path.join(update, 'version'), '0.3.2')
    fs.rmSync(lockFile)
    await started
    assert.deepEqual(app.calls, ['endApps', 'quit'])
    assert.equal(app.note().to, '0.3.2')
  })

  for (const unpacked of [false, true]) {
    test(`the root helper installs, then AVAkiOSC starts again (${unpacked ? 'unpacked' : 'deb'})`, async () => {
      const app = await rootApp({ unpacked, lines: [{ version: '0.3.2' }, { state: 'downloading', progress: 50 }, { state: 'installing' }] })
      publish('0.3.2', { [unpacked ? 'appimage-x64' : 'deb-x64']: Buffer.from('p') })
      await app.updater.check()
      await app.updater.install('0.3.2')
      await finished(app)
      assert.deepEqual(app.spawned[0], ['pkexec', path.join(FOLDER(app.dir), 'resources', 'update', 'avakiosc-update')])
      assert.equal(app.spawned[1][0], '/bin/sh')
      assert.deepEqual(app.calls, ['endApps', 'quit'])
      assert.equal(app.note().to, '0.3.2')
    })
  }

  for (const [what, options, message] of [
    ['its sentence', { code: 1, lines: [{ version: '0.3.2' }, { state: 'installing' }, { error: 'The package could not be installed: E: no' }] }, /E: no/],
    ['not allowed', { code: 127 }, /may not install programs/],
    ['ended without a word', { code: 1 }, /The update failed \(1\)/],
    ['success without having done anything', { code: 0 }, /The update failed/]
  ]) {
    test(`a helper that fails: ${what}`, async () => {
      const app = await rootApp(options)
      publish('0.3.2', { 'deb-x64': Buffer.from('p') })
      await app.updater.check()
      await app.updater.install('0.3.2')
      await finished(app)
      assert.match(app.updater.status().error, message)
      assert.deepEqual([app.calls, app.spawned.length], [[], 1])
      assert.equal(fs.existsSync(path.join(app.userData, 'update.json')), false)
    })
  }
})

describe('macOS', () => {
  const plist = (id, version) => `<plist><dict><key>CFBundleIdentifier</key>\n\t<string>${id}</string><key>CFBundleShortVersionString</key><string>${version}</string></dict></plist>`

  function bundleIn (folder, id, version, mark) {
    const contents = path.join(folder, 'AVAkiOSC.app', 'Contents')
    fs.mkdirSync(path.join(contents, 'MacOS'), { recursive: true })
    fs.writeFileSync(path.join(contents, 'Info.plist'), plist(id, version))
    fs.writeFileSync(path.join(contents, 'mark'), mark)
  }

  async function macApp ({ id = 'com.dhpke.avakiosc', version = '0.3.2', ditto = 0 } = {}) {
    const dir = newFolder()
    const apps = path.join(dir, 'Applications')
    bundleIn(apps, 'com.dhpke.avakiosc', '0.3.1', 'old')
    const app = makeApp({
      dir,
      host: {
        platform: 'darwin',
        arch: 'arm64',
        execPath: path.join(apps, 'AVAkiOSC.app', 'Contents', 'MacOS', 'AVAkiOSC'),
        run: async (command, params) => {
          assert.deepEqual([command, params[0], params[1]], ['ditto', '-x', '-k'])
          if (!ditto) bundleIn(params[3], id, version, 'new')
          return { code: ditto, stdout: '', stderr: 'broken zip' }
        }
      }
    })
    await app.updater.start()
    publish('0.3.2', { 'mac-arm64': Buffer.from('zip') })
    await app.updater.check()
    await app.updater.install('0.3.2')
    await finished(app)
    const mark = () => fs.readFileSync(path.join(apps, 'AVAkiOSC.app', 'Contents', 'mark'), 'utf8')
    return { ...app, apps, mark }
  }

  test('the bundle changes places, the old one waits beside it', async () => {
    const app = await macApp()
    assert.equal(app.mark(), 'new')
    assert.deepEqual(fs.readdirSync(app.apps).sort(), ['.AVAkiOSC-old.app', 'AVAkiOSC.app'])
    const [{ command, params }] = app.spawned
    assert.equal(command, '/bin/sh')
    assert.deepEqual(params.slice(3), ['4242', path.join(app.userData, 'update-started'), path.join(app.userData, 'update-rolled-back'),
      path.join(app.apps, 'AVAkiOSC.app'), path.join(app.apps, '.AVAkiOSC-old.app'), '20', '--no-sandbox'])
  })

  for (const [what, options, message] of [
    ['another program', { id: 'com.example.other' }, /not AVAkiOSC 0.3.2/],
    ['another version', { version: '0.3.3' }, /not AVAkiOSC 0.3.2/],
    ['a zip that cannot be unpacked', { ditto: 1 }, /broken zip/]
  ]) {
    test(`${what} is not installed`, async () => {
      const app = await macApp(options)
      assert.match(app.updater.status().error, message)
      assert.equal(app.mark(), 'old')
      assert.deepEqual(fs.readdirSync(app.apps), ['AVAkiOSC.app'])
    })
  }

  test('not from the disk image', async () => {
    for (const execPath of ['/Volumes/AVAkiOSC/AVAkiOSC.app/Contents/MacOS/AVAkiOSC', '/private/var/folders/x/AppTranslocation/1/d/AVAkiOSC.app/Contents/MacOS/AVAkiOSC']) {
      const app = makeApp({ host: { platform: 'darwin', execPath } })
      await app.updater.start()
      // resolve() puts a drive letter in front on Windows
      if (process.platform !== 'win32') assert.equal(app.updater.canInstall(), 'Move AVAkiOSC to the Applications folder first')
      else assert.notEqual(app.updater.canInstall(), true)
    }
  })
})

describe('Windows', () => {
  async function winApp ({ hkcu = true, hklm = false, uninstaller = true, spawn: starts = null } = {}) {
    const dir = newFolder()
    const program = path.join(dir, 'program')
    const local = path.join(dir, 'local')
    fs.mkdirSync(path.join(program, 'resources', 'node'), { recursive: true })
    fs.mkdirSync(path.join(program, 'resources', 'update'), { recursive: true })
    fs.mkdirSync(path.join(local, 'avakiosc-updater'), { recursive: true })
    fs.writeFileSync(path.join(program, 'resources', 'node', 'node.exe'), 'node')
    fs.writeFileSync(path.join(program, 'resources', 'update', 'win-helper.js'), 'helper')
    fs.writeFileSync(path.join(local, 'avakiosc-updater', 'installer.exe'), 'old setup')
    if (uninstaller) fs.writeFileSync(path.join(program, 'Uninstall AVAkiOSC.exe'), '')
    let app = null
    app = makeApp({
      dir,
      host: {
        ...(starts && { spawn: () => starts(app.calls) }),
        platform: 'win32',
        env: { LOCALAPPDATA: local },
        execPath: path.join(program, 'AVAkiOSC.exe'),
        run: async () => ({ code: 0, stdout: `HKCU=${hkcu ? program : ''}\r\nHKLM=${hklm ? program : ''}\r\n` })
      }
    })
    await app.updater.start()
    return app
  }

  test('the helper is started before the apps are ended', async () => {
    const app = await winApp({ spawn: (calls) => { calls.push('helper'); return fakeChild() } })
    publish('0.3.2', { 'win-x64': Buffer.from('new setup') })
    await app.updater.check()
    await app.updater.install('0.3.2')
    await finished(app)
    assert.deepEqual(app.calls, ['helper', 'endApps', 'quit'])
  })

  test('without the helper nothing is ended, because nothing was replaced', async () => {
    const app = await winApp({
      spawn: () => {
        const child = new EventEmitter()
        setImmediate(() => child.emit('error', new Error('not allowed')))
        return child
      }
    })
    publish('0.3.2', { 'win-x64': Buffer.from('new setup') })
    await app.updater.check()
    await app.updater.install('0.3.2')
    await finished(app)
    assert.match(app.updater.status().error, /cannot be started: not allowed/)
    assert.deepEqual(app.calls, [])
    await app.updater.install('0.3.2') // not stuck
  })

  test('started while the helper works: keeps its files, and reports nothing', async () => {
    const dir = newFolder()
    const downloads = path.join(dir, 'user', 'updates')
    fs.mkdirSync(downloads, { recursive: true })
    const note = path.join(dir, 'user', 'update.json')
    fs.writeFileSync(note, JSON.stringify({ from: '0.3.1', to: '0.3.2', at: Date.now() }))
    fs.writeFileSync(path.join(downloads, 'previous-setup.exe'), 'old setup')
    fs.writeFileSync(path.join(downloads, 'helper.lock'), String(process.pid))
    const app = makeApp({ dir, host: { platform: 'win32', poll: 20, run: async () => ({ code: 1, stdout: '' }) } })
    const started = app.updater.start()
    assert.equal(app.updater.status().state, 'installing') // from the first moment
    await app.updater.check()
    assert.ok(fs.existsSync(note))
    await assert.rejects(app.updater.install('0.3.2'), /already running/)
    assert.equal(app.updater.status().error, null)
    assert.ok(fs.existsSync(path.join(downloads, 'previous-setup.exe')))
    fs.rmSync(path.join(downloads, 'helper.lock'))
    await started
    assert.deepEqual([app.updater.status().state, app.updater.status().error], ['failed', 'Version 0.3.2 was not installed. Version 0.3.1 still runs'])
  })

  test('a lock that nobody writes any more does not count', async () => {
    const dir = newFolder()
    const downloads = path.join(dir, 'user', 'updates')
    fs.mkdirSync(downloads, { recursive: true })
    const lock = path.join(downloads, 'helper.lock')
    fs.writeFileSync(lock, String(process.pid))
    const before = new Date(Date.now() - 10 * 60 * 1000)
    fs.utimesSync(lock, before, before)
    const app = makeApp({ dir, host: { platform: 'win32', run: async () => ({ code: 1, stdout: '' }) } })
    await app.updater.start()
    assert.deepEqual(fs.readdirSync(downloads), [])
  })

  test('only what the setup program installed', async () => {
    assert.match((await winApp({ hkcu: false })).updater.canInstall(), /cannot update itself/)
    assert.match((await winApp({ uninstaller: false })).updater.canInstall(), /cannot update itself/)
    assert.equal((await winApp()).updater.status().needs_confirmation, null)
    assert.equal((await winApp({ hkcu: false, hklm: true })).updater.status().needs_confirmation, 'Windows asks for permission on the screen of this computer')
  })

  for (const [hklm, option] of [[false, '/currentuser'], [true, '/allusers']]) {
    test(`hands over to the helper with ${option}`, async () => {
      const app = await winApp({ hkcu: !hklm, hklm })
      publish('0.3.2', { 'win-x64': Buffer.from('new setup') })
      await app.updater.check()
      await app.updater.install('0.3.2')
      await finished(app)
      const downloads = path.join(app.userData, 'updates')
      const [{ command, params }] = app.spawned
      assert.deepEqual([command, params], [path.join(downloads, 'node.exe'), [path.join(downloads, 'win-helper.js'), path.join(downloads, 'job.json')]])
      const job = JSON.parse(fs.readFileSync(params[1], 'utf8'))
      assert.deepEqual(job.setup, [path.join(downloads, 'AVAkiOSC-Setup-0.3.2.exe'), '/S', '--updated', option])
      assert.deepEqual(job.previous, [path.join(downloads, 'previous-setup.exe'), '/S', '--updated', option])
      assert.deepEqual([job.pid, job.args, job.note, job.from, job.version], [4242, ['--no-sandbox'], path.join(app.userData, 'update.json'), '0.3.1', '0.3.2'])
      assert.deepEqual([job.runOnce.name, /\\RunOnce$/.test(job.runOnce.key)], ['AVAkiOSC-update', true])
      assert.equal(fs.readFileSync(job.setup[0], 'utf8'), 'new setup')
      assert.deepEqual(app.calls, ['endApps', 'quit'])
    })
  }
})

// Node.js itself stands in for AVAkiOSC.exe and the setup programs
describe('the helper of Windows', () => {
  const setupScript = (dir, name, code) => {
    const file = path.join(dir, `${name}.js`)
    fs.writeFileSync(file, code)
    return [process.execPath, file, '/S', '--updated', '/currentuser']
  }

  /** The program that is started again at the end writes that it was. */
  async function help ({ setup, previous = null, exe = process.execPath, times, waitForStart = true, more = {}, dir = newFolder(), mode = null }) {
    const started = path.join(dir, 'started')
    const note = path.join(dir, 'update.json')
    fs.writeFileSync(note, JSON.stringify({ from: '0.3.1', to: '0.3.2', at: 1 }))
    const app = path.join(dir, 'app.js')
    fs.writeFileSync(app, `require('fs').writeFileSync(${JSON.stringify(started)}, JSON.stringify(process.argv.slice(2)))`)
    const old = spawn(process.execPath, ['-e', 'setTimeout(() => {}, 300)'], { stdio: 'ignore' })
    const job = { pid: old.pid, exe: exe.replace('DIR', dir), args: [app, '--kept', 'with space'], cwd: dir, note, setup: setup(dir), previous: previous && previous(dir), times: { quit: 5000, setup: 5000, appear: 300, step: 50, ...times }, ...more }
    fs.writeFileSync(path.join(dir, 'job.json'), JSON.stringify(job))
    const script = path.join(dir, 'win-helper.js')
    fs.copyFileSync(path.join(REPO, 'packaging/update/win-helper.js'), script)
    const helper = spawn(process.execPath, [script, mode || path.join(dir, 'job.json')], { stdio: 'inherit' })
    await new Promise((resolve) => helper.on('exit', resolve))
    if (waitForStart) await until(() => fs.existsSync(started) && fs.statSync(started).size > 0, 'the start of the program')
    return { dir, started, error: JSON.parse(fs.readFileSync(note, 'utf8')).error }
  }

  test('waits, installs, starts again with the arguments', async () => {
    const system = installation()
    const result = await help({ dir: system.dir, exe: system.exe, setup: (dir) => setupScript(dir, 'setup', "require('fs').writeFileSync(__dirname + '/installed', process.argv.slice(2).join(' '))") })
    assert.equal(fs.readFileSync(path.join(result.dir, 'installed'), 'utf8'), `/S --updated /currentuser /D=${system.program}`)
    assert.equal(fs.existsSync(path.join(result.dir, 'helper.lock')), false)
    assert.deepEqual(JSON.parse(fs.readFileSync(result.started, 'utf8')), ['--kept', 'with space'])
    assert.equal(result.error, undefined)
  })

  test('starts the program also when the installer fails', async () => {
    const result = await help({ setup: (dir) => setupScript(dir, 'setup', 'process.exit(2)') })
    assert.equal(result.error, 'The installer did not finish the update (2)')
  })

  test('also when the installer cannot be run', async () => {
    const result = await help({ setup: (dir) => [path.join(dir, 'not-there.exe'), '/S'] })
    assert.match(result.error, /did not finish the update/)
  })

  test('also when the installer hangs', async () => {
    const result = await help({ setup: (dir) => setupScript(dir, 'setup', 'setTimeout(() => {}, 3000)'), times: { setup: 300 } })
    assert.match(result.error, /it did not finish/)
  })

  test('runs the installer of before when nothing is left', async () => {
    const dir = newFolder()
    const exe = path.join(dir, path.basename(process.execPath))
    const restore = `require('fs').copyFileSync(process.execPath, ${JSON.stringify(exe)}); require('fs').chmodSync(${JSON.stringify(exe)}, 0o755)`
    const result = await help({ exe, setup: (d) => setupScript(d, 'setup', 'process.exit(1)'), previous: (d) => setupScript(d, 'previous', restore), times: { appear: 2000 } })
    assert.match(result.error, /did not finish the update \(1\)/)
  })

  /** An installed AVAkiOSC in a folder with a space, and setup programs that leave some of it. */
  function installation (version = '0.3.1') {
    const dir = newFolder()
    const program = path.join(dir, 'Own Programs')
    const exe = path.join(program, path.basename(process.execPath))
    const write = (parts, as = version) => {
      fs.mkdirSync(path.join(program, 'resources', 'update'), { recursive: true })
      if (parts.includes('exe')) fs.copyFileSync(process.execPath, exe)
      if (parts.includes('uninstaller')) fs.writeFileSync(path.join(program, 'Uninstall AVAkiOSC.exe'), '')
      if (parts.includes('version')) fs.writeFileSync(path.join(program, 'resources', 'update', 'version'), as)
    }
    write(['exe', 'uninstaller', 'version'])
    const script = (name, body) => (d) => setupScript(d, name, `const fs = require('fs'), path = require('path')
      const program = ${JSON.stringify(program)}
      fs.writeFileSync(__dirname + '/${name}.ran', JSON.stringify(process.argv.slice(2)))
      ${body}`)
    const remove = "fs.rmSync(program, { recursive: true, force: true }); fs.mkdirSync(path.join(program, 'resources', 'update'), { recursive: true })"
    const exeOnly = `fs.copyFileSync(process.execPath, ${JSON.stringify(exe)}); fs.chmodSync(${JSON.stringify(exe)}, 0o755)`
    const all = (as) => `${exeOnly}; fs.writeFileSync(path.join(program, 'Uninstall AVAkiOSC.exe'), ''); fs.writeFileSync(path.join(program, 'resources', 'update', 'version'), '${as}')`
    const ran = (name) => fs.existsSync(path.join(dir, `${name}.ran`)) && JSON.parse(fs.readFileSync(path.join(dir, `${name}.ran`), 'utf8'))
    return { dir, program, exe, write, script, remove, exeOnly, all, ran }
  }

  const update = (system, setup, more = {}) => help({
    dir: system.dir, exe: system.exe, setup: system.script('setup', setup), previous: system.script('previous', system.all('0.3.1')), times: { appear: 2000 }, more: { from: '0.3.1', version: '0.3.2', ...more }
  })

  for (const [what, result] of [['nothing is left', 'process.exit(1)'], ['the program is there but half written', 'EXE; process.exit(1)']]) {
    test(`puts the one before back into its folder when ${what}`, async () => {
      const system = installation()
      const { error } = await update(system, `${system.remove}; ${result.replace('EXE', system.exeOnly)}`)
      assert.match(error, /did not finish the update \(1\)/)
      // The folder comes last and without quotes, as the setup program reads it: to the end of the line
      const args = system.ran('previous')
      const at = args.findIndex((arg) => arg.startsWith('/D='))
      assert.equal(args.slice(at).join(' '), `/D=${system.program}`)
      if (process.platform === 'win32') assert.ok(args.length - at > 1, 'quoted')
    })
  }

  test('also when the setup program says it went well, but left another version', async () => {
    for (const body of ["fs.rmSync(path.join(program, 'resources', 'update', 'version'))", "fs.writeFileSync(path.join(program, 'resources', 'update', 'version'), '0.3.0')"]) {
      const system = installation()
      const { error } = await update(system, body)
      assert.match(error, /did not finish the update \(0\)/)
      assert.ok(system.ran('previous'), body)
    }
  })

  test('an installation that was not touched is left alone, whatever the setup program says', async () => {
    const system = installation()
    const { error } = await update(system, '')
    assert.match(error, /did not finish the update \(0\)/)
    assert.equal(system.ran('previous'), false)
  })

  test('the installation stays when it went well, or when nothing was changed', async () => {
    for (const [body, message] of [['ALL', undefined], ['process.exit(2)', 'The installer did not finish the update (2)']]) {
      const system = installation()
      const { error } = await update(system, body.replace('ALL', system.all('0.3.2')))
      assert.equal(error, message)
      assert.equal(system.ran('previous'), false)
    }
  })

  test('no second setup program while the first still works', async () => {
    const system = installation()
    const { error } = await help({
      dir: system.dir, exe: system.exe, setup: system.script('setup', 'fs.unlinkSync(path.join(program, "Uninstall AVAkiOSC.exe")); setTimeout(() => {}, 2000)'),
      previous: system.script('previous', ''), times: { setup: 400 }, more: { version: '0.3.2' }
    })
    assert.match(error, /it did not finish/)
    assert.equal(system.ran('previous'), false)
  })

  test('at the next logon: repairs what is broken, and starts the program', async () => {
    const system = installation()
    fs.rmSync(path.join(system.program, 'Uninstall AVAkiOSC.exe'))
    // job.pid is some other program by now: this process. It is neither waited for nor ended
    const { error } = await help({
      dir: system.dir, exe: system.exe, setup: system.script('setup', ''), previous: system.script('previous', system.all('0.3.1')),
      times: { appear: 2000 }, more: { version: '0.3.2', pid: process.pid }, mode: '--resume'
    })
    assert.equal(error, 'The update was interrupted')
    assert.ok(system.ran('previous'))
    assert.equal(system.ran('setup'), false)
  })

  test('at the next logon: a finished installation is only started', async () => {
    const system = installation('0.3.2')
    const { error } = await help({ dir: system.dir, exe: system.exe, setup: system.script('setup', ''), previous: system.script('previous', ''), more: { version: '0.3.2' }, mode: '--resume' })
    assert.equal(error, undefined)
    assert.deepEqual([system.ran('setup'), system.ran('previous')], [false, false])
  })

  test('has a note for the next logon while it works, and removes it', { skip: process.platform !== 'win32' }, async () => {
    const key = `HKCU\\Software\\avk-test-${process.pid}`
    const query = () => spawnSync('reg.exe', ['query', key, '/v', 'note'], { encoding: 'utf8' })
    try {
      const system = installation()
      const see = `fs.writeFileSync(__dirname + '/seen', require('child_process').execFileSync('reg.exe', ['query', ${JSON.stringify(key)}, '/v', 'note'], { encoding: 'utf8' }))`
      await update(system, `${see}; ${system.all('0.3.2')}`, { runOnce: { key, name: 'note' } })
      assert.match(fs.readFileSync(path.join(system.dir, 'seen'), 'utf8'), /win-helper\.js" --resume/)
      assert.notEqual(query().status, 0)
    } finally {
      spawnSync('reg.exe', ['delete', key, '/f'], { stdio: 'ignore' })
    }
  })

  test('ends what still runs from the program folder, and nothing else', { skip: process.platform !== 'win32' }, async () => {
    const folder = fs.realpathSync.native(newFolder())
    const inside = path.join(folder, 'leftover.exe')
    fs.copyFileSync(process.execPath, inside)
    fs.writeFileSync(path.join(folder, 'Uninstall AVAkiOSC.exe'), '')
    const wait = ['-e', 'setTimeout(() => {}, 60000)']
    const leftover = spawn(inside, wait, { stdio: 'ignore' })
    const other = spawn(process.execPath, wait, { stdio: 'ignore' })
    try {
      // the program that is started again is a copy in that folder too
      const exe = path.join(folder, 'AVAkiOSC.exe')
      fs.copyFileSync(process.execPath, exe)
      await help({ exe, setup: (dir) => setupScript(dir, 'setup', '') })
      await until(() => leftover.exitCode !== null || leftover.signalCode !== null, 'the end of the leftover')
      assert.equal(other.exitCode, null)
    } finally {
      leftover.kill()
      other.kill()
    }
  })

  test('says so when the program is gone', async () => {
    const result = await help({ exe: 'DIR/gone.exe', setup: (dir) => setupScript(dir, 'setup', ''), waitForStart: false })
    assert.match(result.error, /no longer installed/)
  })
})

describe('the restart on Linux and macOS', { skip: process.platform === 'win32' }, () => {
  test('a program that has ended but is still listed does not hold it up', { skip: process.platform !== 'linux' }, async () => {
    const dir = newFolder()
    const log = path.join(dir, 'log')
    // The shell becomes "sleep", which never collects the child that it had
    const parent = spawn('/bin/sh', ['-c', `true & echo $! > ${dir}/pid; exec sleep 20`], { stdio: 'ignore' })
    await until(() => fs.existsSync(`${dir}/pid`) && fs.readFileSync(`${dir}/pid`, 'utf8').trim())
    const image = path.join(dir, 'AVAkiOSC')
    fs.writeFileSync(image, 'old', { mode: 0o755 })
    const app = makeApp({ host: { env: { APPIMAGE: image }, pid: Number(fs.readFileSync(`${dir}/pid`, 'utf8')), spawn } })
    await app.updater.start()
    publish('0.3.2', { 'appimage-x64': Buffer.from(`#!/bin/sh\necho new >> ${log}\n`) })
    await app.updater.check()
    await app.updater.install('0.3.2')
    await until(() => fs.existsSync(log), 'the start of the new one')
    parent.kill()
  })

  const restartWith = async (dir, content, host = {}) => {
    const image = path.join(dir, 'AVAkiOSC')
    const log = path.join(dir, 'log')
    fs.writeFileSync(image, `#!/bin/sh\necho "old $*" >> ${log}\n`, { mode: 0o755 })
    const old = spawn('/bin/sh', ['-c', 'sleep 0.3'], { stdio: 'ignore' })
    const app = makeApp({ dir, host: { env: { APPIMAGE: image }, pid: old.pid, spawn, ...host } })
    await app.updater.start()
    publish('0.3.2', { 'appimage-x64': Buffer.from(content(log, path.join(app.userData, 'update-started'))) })
    await app.updater.check()
    await app.updater.install('0.3.2')
    const read = () => fs.existsSync(log) ? fs.readFileSync(log, 'utf8') : ''
    return { app, image, log: read, old: path.join(dir, '.AVAkiOSC-old'), back: path.join(app.userData, 'update-rolled-back') }
  }

  test('a new version that does not start is taken back, and the one before started', async () => {
    const run = await restartWith(newFolder(), (log) => `#!/bin/sh\necho new >> ${log}\nexit 1\n`)
    await until(() => run.log().includes('old'), 'the start of the one before')
    assert.equal(run.log(), 'new\nold --no-sandbox\n')
    assert.match(fs.readFileSync(run.image, 'utf8'), /echo "old/)
    assert.equal(fs.existsSync(run.old), false)
    assert.ok(fs.existsSync(run.back))
  })

  test('so is one that hangs and never says that it runs', async () => {
    const run = await restartWith(newFolder(), (log) => `#!/bin/sh\necho new >> ${log}\nexec sleep 30\n`, { startTries: 6 })
    await until(() => run.log().includes('old'), 'the start of the one before')
    assert.match(fs.readFileSync(run.image, 'utf8'), /echo "old/)
  })

  test('one that says it runs stays, and the one before is removed', async () => {
    const run = await restartWith(newFolder(), (log, mark) => `#!/bin/sh\necho new >> ${log}\necho > ${mark}\n`)
    await until(() => run.log() && !fs.existsSync(run.old), 'the removal of the one before')
    assert.equal(run.log(), 'new\n')
    assert.equal(fs.existsSync(run.back), false)
  })

  test('the open files of the old AppImage are closed', { skip: process.platform !== 'linux' }, async () => {
    const dir = newFolder()
    const held = fs.openSync(path.join(dir, 'held'), 'w')
    // Node hands the descriptor 3 on, as the runtime of an AppImage does with its pipe
    const inherit = (command, params, how) => spawn(command, params, { ...how, stdio: ['ignore', 'ignore', 'ignore', held] })
    const run = await restartWith(dir, (log, mark) => `#!/bin/sh\n{ true >&3; } 2>/dev/null && echo open >> ${log} || echo closed >> ${log}\necho > ${mark}\n`, { spawn: inherit })
    await until(() => run.log(), 'the start of the new one')
    fs.closeSync(held)
    assert.equal(run.log(), 'closed\n')
  })

  test('waits until AVAkiOSC has ended', async () => {
    const dir = newFolder()
    const log = path.join(dir, 'log')
    const old = spawn('/bin/sh', ['-c', `sleep 1; echo ended >> ${log}`], { stdio: 'ignore' })
    const image = path.join(dir, 'AVAkiOSC')
    fs.writeFileSync(image, `#!/bin/sh\necho "started $*" >> ${log}\n`)
    fs.chmodSync(image, 0o755)
    const app = makeApp({ host: { env: { APPIMAGE: image }, pid: old.pid, spawn } })
    await app.updater.start()
    publish('0.3.2', { 'appimage-x64': Buffer.from(`#!/bin/sh\necho "new $*" >> ${log}\n`) })
    await app.updater.check()
    await app.updater.install('0.3.2')
    await until(() => fs.existsSync(log) && fs.readFileSync(log, 'utf8').includes('new'), 'the start of the new one')
    assert.equal(fs.readFileSync(log, 'utf8'), 'ended\nnew --no-sandbox\n')
  })
})

// As root on Linux: the helper with folders of its own and stand-ins for apt and dpkg-deb
describe('the root helper', { skip: process.platform === 'win32' || process.getuid() !== 0 }, () => {
  function makeSystem ({ unpacked = false, version = '0.3.1', apt = 'exit 0', about = 'Package: avakiosc\nVersion: 0.3.2', dpkg = null } = {}) {
    const dir = newFolder()
    const install = path.join(dir, 'opt', 'AVAkiOSC')
    const update = path.join(install, 'resources', 'update')
    const bin = path.join(dir, 'bin')
    for (const folder of [update, bin, path.join(dir, 'actions'), path.join(dir, 'units'), path.join(dir, 'run')]) fs.mkdirSync(folder, { recursive: true })
    const tool = (name, script) => fs.writeFileSync(path.join(bin, name), `#!/bin/sh\necho "${name} $*" >> ${dir}/log\n${script}\n`, { mode: 0o755 })
    tool('apt-get', apt)
    tool('dpkg', 'exit 0')
    tool('dpkg-query', dpkg ? `printf '%s\\n' '${dpkg[0]}' '${dpkg[1]}'` : 'exit 1')
    tool('systemctl', 'exit 0')
    tool('dpkg-deb', `printf '%s\\n' '${about.split('\n')[0]}' '${about.split('\n')[1]}'`)
    fs.writeFileSync(path.join(update, 'version'), `${version}\n`)
    if (unpacked) fs.writeFileSync(path.join(update, 'unpacked'), '')
    fs.writeFileSync(path.join(install, 'mark'), 'old')
    fs.copyFileSync(path.join(work, 'packaging/update/core.js'), path.join(update, 'core.js'))
    let text = fs.readFileSync(path.join(REPO, 'packaging/update/root-update.js'), 'utf8')
    for (const [name, value] of [['INSTALL', install], ['CACHE', path.join(dir, 'cache')], ['LOCK', path.join(dir, 'run', 'lock')], ['ACTIONS', path.join(dir, 'actions')], ['UNITS', path.join(dir, 'units')]]) {
      text = text.replace(new RegExp(`const ${name} = .*`), `const ${name} = '${value}'`)
    }
    text = text.replaceAll('/usr/sbin:/usr/bin:/sbin:/bin', `${bin}:/usr/sbin:/usr/bin:/sbin:/bin`)
    fs.writeFileSync(path.join(update, 'root-update.js'), text)
    const run = async () => {
      const child = spawn(process.execPath, [path.join(update, 'root-update.js'), '--url=http://evil.example'], { stdio: ['ignore', 'pipe', 'inherit'] })
      let out = ''
      child.stdout.on('data', (data) => { out += data })
      const code = await new Promise((resolve) => child.on('close', resolve))
      const lines = out.trim().split('\n').map((line) => JSON.parse(line))
      return { code, lines, error: lines.at(-1).error }
    }
    const log = () => fs.existsSync(path.join(dir, 'log')) ? fs.readFileSync(path.join(dir, 'log'), 'utf8') : ''
    return { dir, install, run, log }
  }

  test('installs a newer .deb, and leaves no download behind', async () => {
    const system = makeSystem()
    publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
    const result = await system.run()
    assert.deepEqual([result.code, result.error], [0, undefined])
    assert.deepEqual(result.lines[0], { version: '0.3.2' })
    assert.deepEqual(result.lines.at(-1), { state: 'installing' })
    assert.match(system.log(), /apt-get install -y -o DPkg::Lock::Timeout=600 .*cache\/avakiosc\.deb/)
    assert.equal(fs.existsSync(path.join(system.dir, 'cache')), false)
    assert.equal(fs.existsSync(path.join(system.dir, 'run', 'lock')), false)
  })

  test('not the same or a lower version, not unsigned, not damaged, not another package', async () => {
    for (const [options, change, message] of [
      [{ version: '0.3.2' }, () => {}, /is installed, and there is no newer one/],
      [{ version: '0.4.0' }, () => {}, /no newer one/],
      [{}, () => serve('/updates/avakiosc.json', envelope({ app: 'avakiosc', version: '9.0.0', files: {} }, crypto.generateKeyPairSync('ed25519').privateKey)), /signature of the update is wrong/],
      [{}, () => serve(`/download/v0.3.2/deb-${process.arch}`, 'packagX'), /not the file that was published/],
      [{ about: 'Package: other\nVersion: 0.3.2' }, () => {}, /not AVAkiOSC of that version/],
      [{ about: 'Package: avakiosc\nVersion: 0.3.0' }, () => {}, /not AVAkiOSC of that version/]
    ]) {
      const system = makeSystem(options)
      publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
      change()
      const result = await system.run()
      assert.equal(result.code, 1)
      assert.match(result.error, message)
      assert.doesNotMatch(system.log(), /apt-get/)
    }
  })

  test('finishes what dpkg was doing before it asks apt', async () => {
    const system = makeSystem()
    publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
    assert.equal((await system.run()).code, 0)
    const log = system.log()
    assert.ok(log.indexOf('dpkg --configure -a --force-confdef --force-confold') >= 0, log)
    assert.ok(log.indexOf('dpkg --configure') < log.indexOf('apt-get'))
    assert.doesNotMatch(log, /--reinstall/)
  })

  test('a .deb that was cut off is installed again, also when its files are new already, but nothing lower', async () => {
    // The files say 0.3.2, dpkg is not done
    for (const dpkg of [['install reinstreq half-installed', '0.3.1'], ['install reinstreq half-installed', '0.3.2']]) {
      const system = makeSystem({ version: '0.3.2', dpkg })
      publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
      const result = await system.run()
      assert.deepEqual([result.code, result.error], [0, undefined], dpkg.join(' '))
      assert.match(system.log(), /apt-get install -y --reinstall /)
    }
    for (const dpkg of [['install ok installed', '0.3.2'], ['install reinstreq half-installed', '0.3.3']]) {
      const system = makeSystem({ version: '0.3.1', dpkg })
      publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
      assert.match((await system.run()).error, /no newer one/)
      assert.doesNotMatch(system.log(), /apt-get|--configure/)
    }
  })

  test('says what apt said', async () => {
    const system = makeSystem({ apt: 'echo "E: You don\'t have enough free space" >&2; exit 100' })
    publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
    assert.match((await system.run()).error, /could not be installed: E: You don't have enough free space/)
  })

  test('only one at a time, but an old lock does not count', async () => {
    const system = makeSystem()
    publish('0.3.2', { [`deb-${process.arch}`]: Buffer.from('package') })
    fs.writeFileSync(path.join(system.dir, 'run', 'lock'), String(process.pid))
    assert.match((await system.run()).error, /already running/)
    assert.equal(fs.existsSync(path.join(system.dir, 'run', 'lock')), true)
    fs.writeFileSync(path.join(system.dir, 'run', 'lock'), '999999999')
    assert.equal((await system.run()).code, 0)
  })

  /** Stands in for an AppImage: --appimage-extract makes the program folder. */
  const image = (files) => Buffer.from(`#!/bin/sh\nmkdir -p squashfs-root/resources/node/bin squashfs-root/resources/update\ncd squashfs-root\nfor f in ${files}; do echo new > $f; done\necho policy > resources/update/com.dhpke.avakiosc.update.policy\necho unit > resources/update/avakiosc-desktop-recover.service\n`)
  const ALL = 'mark avakiosc resources/app.asar resources/node/bin/node resources/update/avakiosc-update resources/update/root-update.js'

  test('swaps the unpacked program, and writes the mark again', async () => {
    const system = makeSystem({ unpacked: true })
    publish('0.3.2', { [`appimage-${process.arch}`]: image(ALL) })
    const result = await system.run()
    assert.deepEqual([result.code, result.error], [0, undefined])
    assert.equal(fs.readFileSync(path.join(system.install, 'mark'), 'utf8'), 'new\n')
    assert.ok(fs.existsSync(path.join(system.install, 'resources/update/unpacked')))
    assert.equal(fs.statSync(path.join(system.install, 'avakiosc')).mode & 0o777, 0o755)
    assert.equal(fs.statSync(system.install).mode & 0o022, 0)
    assert.equal(fs.readFileSync(path.join(system.dir, 'actions', 'com.dhpke.avakiosc.update.policy'), 'utf8'), 'policy\n')
    assert.deepEqual(fs.readdirSync(path.join(system.dir, 'opt')), ['AVAkiOSC'])
    assert.equal(fs.readFileSync(path.join(system.dir, 'units', 'avakiosc-desktop-recover.service'), 'utf8'), 'unit\n')
    assert.match(system.log(), /systemctl enable avakiosc-desktop-recover\.service/)
  })

  test('the unit for a cut between the two renames fits the paths of the helper', () => {
    const unit = fs.readFileSync(path.join(REPO, 'packaging/update/avakiosc-desktop-recover.service'), 'utf8')
    assert.match(unit, /^ConditionPathExists=!\/opt\/AVAkiOSC$/m)
    assert.match(unit, /^ConditionPathIsDirectory=\/opt\/AVAkiOSC\.old$/m)
    assert.match(unit, /^ExecStart=\/bin\/mv \/opt\/AVAkiOSC\.old \/opt\/AVAkiOSC$/m)
  })

  test('an incomplete program changes nothing', async () => {
    const system = makeSystem({ unpacked: true })
    publish('0.3.2', { [`appimage-${process.arch}`]: image('mark avakiosc') })
    assert.match((await system.run()).error, /incomplete/)
    assert.equal(fs.readFileSync(path.join(system.install, 'mark'), 'utf8'), 'old')
  })
})
