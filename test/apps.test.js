'use strict'

const assert = require('assert/strict')
const { spawn } = require('child_process')
const { once } = require('events')
const fs = require('fs')
const http = require('http')
const os = require('os')
const path = require('path')
const { after, describe, test } = require('node:test')
const { crc32 } = require('zlib')
const { AppManager } = require('../electron/apps/manager.js')
const { PageLoader, probe } = require('../electron/apps/page-loader.js')
const { createAppRoutes } = require('../electron/apps/routes.js')
const { changeInputs, describeData } = require('../nodeapps/app-data.js')
const { findDashboardPage } = require('../nodeapps/app-flows.js')
const { findStart } = require('../nodeapps/app-install.js')
const { describeInstalled, openSource } = require('../nodeapps/app-source.js')
const { unzip } = require('../nodeapps/unzip.js')

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'avakiosc-test-'))
const nodeDir = process.platform === 'win32' ? path.dirname(process.execPath) : path.join(path.dirname(process.execPath), '..')
const managers = []
after(async () => {
  for (const manager of managers) await manager.close()
  fs.rmSync(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 })
})

// WSL can share the ports of Windows, and they stay in use for a while
const FIRST_PORT = process.platform === 'win32' ? 38200 : 38600

let count = 0
function createDir () {
  const dir = path.join(root, String(++count))
  fs.mkdirSync(dir)
  return dir
}

function createManager (dir = createDir()) {
  const manager = new AppManager({ dir, bundledNode: nodeDir, isEnabled: () => true, getReservedPorts: () => [8080] })
  manager.init()
  managers.push(manager)
  return manager
}

/** A zip without compression. */
function zip (files) {
  const locals = []
  const directory = []
  let offset = 0
  for (const [name, text] of Object.entries(files)) {
    const data = Buffer.from(text)
    const fields = Buffer.alloc(26)
    fields.writeUInt16LE(20, 0)
    fields.writeUInt32LE(crc32(data), 10)
    fields.writeUInt32LE(data.length, 14)
    fields.writeUInt32LE(data.length, 18)
    fields.writeUInt16LE(Buffer.byteLength(name), 22)
    const local = Buffer.concat([Buffer.from('PK\x03\x04'), fields, Buffer.from(name), data])
    const tail = Buffer.alloc(14)
    tail.writeUInt32LE(offset, 10)
    directory.push(Buffer.concat([Buffer.from('PK\x01\x02\x14\x00'), fields, tail, Buffer.from(name)]))
    locals.push(local)
    offset += local.length
  }
  const end = Buffer.alloc(18)
  end.writeUInt16LE(directory.length, 4)
  end.writeUInt16LE(directory.length, 6)
  end.writeUInt32LE(Buffer.concat(directory).length, 8)
  end.writeUInt32LE(offset, 12)
  return Buffer.concat([...locals, ...directory, Buffer.from('PK\x05\x06'), end])
}

function save (content, name) {
  const file = path.join(createDir(), name)
  fs.writeFileSync(file, content)
  return file
}

function open (content, name) {
  const work = createDir()
  return { spec: openSource(save(content, name), name, work), app: path.join(work, 'app') }
}

async function until (check, what, timeout = 20000) {
  const end = Date.now() + timeout
  for (;;) {
    const result = await check()
    if (result) return result
    if (Date.now() > end) throw new Error(`Waited too long: ${what}`)
    await new Promise((resolve) => setTimeout(resolve, 100))
  }
}

const get = (url) => fetch(url).then((r) => r.text()).catch(() => '')

async function install (manager, files, options = {}) {
  const fileName = options.fileName || 'demo.zip'
  // The tests run at the same time, so each has a port of its own
  const port = manager.names().length ? undefined : FIRST_PORT + ++count
  const result = await manager.upload(save(Buffer.isBuffer(files) ? files : zip(files), fileName), { fileName, port, ...options })
  await until(() => !manager.readMeta(result.name).installing, 'installation')
  return result
}

const SERVER = `
const http = require('http')
process.on('brightsign-inputs', (names) => process.emit('brightsign-output', 'changed', names))
process.emit('brightsign-output', 'pid', process.pid)
http.createServer((q, r) => { if (q.url === '/crash') process.exit(1); r.end('hello ' + process.env.PLACE) }).listen(process.env.PORT)`

describe('apps', { concurrency: 6 }, () => {
  test('refuses files outside of the folder', () => {
    for (const name of ['../evil.txt', '..\\evil.txt', 'a/../../evil.txt']) {
      assert.throws(() => unzip(save(zip({ [name]: 'x' }), 'a.zip'), createDir()), /Unsafe path/)
    }
  })

  test('unpacks the backslashes of Windows PowerShell', () => {
    const dir = createDir()
    unzip(save(zip({ 'my-app\\lib\\a.js': 'x' }), 'a.zip'), dir)
    assert.equal(fs.readFileSync(path.join(dir, 'my-app/lib/a.js'), 'utf8'), 'x')
  })

  test('opens exported flows', () => {
    const flows = [
      { id: '1', type: 'tab', env: [{ name: 'API_KEY', type: 'str', value: '' }, { name: 'FIXED', type: 'str', value: 'x' }] },
      { id: '2', type: 'ui-base', path: '/dashboard' },
      { id: '3', type: 'ui-page', ui: '2', path: '/live', order: 2 },
      { id: '4', type: 'ui-page', ui: '2', path: '/first', order: 1 },
      { id: '5', type: 'function', libs: [{ var: 'dayjs', module: 'dayjs@1.11.0' }, { var: 'fs', module: 'fs' }] }
    ]
    const { spec, app } = open(JSON.stringify(flows), 'Lobby Screen.json')
    assert.equal(spec.kind, 'node-red')
    assert.equal(spec.name, 'Lobby Screen')
    assert.equal(spec.page, '/dashboard/first')
    assert.deepEqual(spec.inputs.map(({ name, type }) => [name, type]), [['API_KEY', 'secret']])
    const { dependencies } = JSON.parse(fs.readFileSync(path.join(app, 'package.json')))
    assert.deepEqual(dependencies, { dayjs: '1.11.0', 'node-red': '4.1.20' })
    const [tab] = JSON.parse(fs.readFileSync(path.join(app, 'flows.json')))
    assert.deepEqual(tab.env[0], { name: 'API_KEY', type: 'env', value: 'API_KEY' })
  })

  test('keeps settings and credentials of a Node-RED folder', () => {
    const { spec, app } = open(zip({
      '.node-red/flows.json': '[{"id":"1","type":"ui_tab"}]',
      '.node-red/flows_cred.json': '{"$":"x"}',
      '.node-red/.config.runtime.json': '{"_credentialSecret":"s"}',
      '.node-red/settings.js': 'module.exports = { adminAuth: 1, functionGlobalContext: { a: 1 } }',
      '.node-red/package.json': '{"name":"node-red-project","dependencies":{"node-red-dashboard":"3.6.5"}}',
      '.node-red/node_modules/x/index.js': ''
    }), 'backup.zip')
    assert.equal(spec.page, '/ui')
    const settings = require(path.join(app, 'settings.js'))
    assert.equal(settings.functionGlobalContext.a, 1)
    assert.equal(settings.httpAdminRoot, false)
    assert.ok(fs.existsSync(path.join(app, '.config.runtime.json')))
    assert.ok(!fs.existsSync(path.join(app, 'node_modules')))
  })

  test('refuses other files with a reason', () => {
    assert.throws(() => open('{"a":1}', 'a.json'), /does not contain Node-RED flows/)
    assert.throws(() => open('x', 'a.zip'), /not a zip/)
    assert.throws(() => open('x', 'a.exe'), /Upload a flow file/)
    assert.throws(() => open(zip({ 'readme.txt': '' }), 'a.zip'), /Found no package.json/)
    assert.throws(() => open(zip({ 'autorun.brs': '' }), 'a.zip'), /BrightScript/)
    assert.throws(() => open(zip({ 'brightsign-app.brs': 'isWebsite = true\ndisplayUrl = "https://a.at/"' }), 'a.zip'), /https:\/\/a\.at\//)
  })

  test('finds the way to start', () => {
    const dir = createDir()
    for (const file of ['server.js', 'index.js', 'src.js']) fs.writeFileSync(path.join(dir, file), '')
    assert.deepEqual(findStart(dir, { scripts: { start: 'node src --a b' } }), { entry: 'src.js', args: ['--a', 'b'] })
    assert.deepEqual(findStart(dir, { scripts: { start: 'node .' }, main: 'server.js' }), { entry: 'server.js', args: [] })
    assert.deepEqual(findStart(dir, { scripts: { start: 'node a.js && b' } }), { useNpm: true })
    assert.deepEqual(findStart(dir, { scripts: { start: 'node src.js', prestart: 'x' } }), { useNpm: true })
    assert.deepEqual(findStart(dir, { main: 'server' }), { entry: 'server.js', args: [] })
    assert.throws(() => findStart(createDir(), {}), /No way to start/)
  })

  test('dashboard pages', () => {
    assert.equal(findDashboardPage([{ type: 'inject' }]), '')
    assert.equal(findDashboardPage([{ type: 'ui-page', path: '/a', visible: 'false' }]), '')
  })

  test('app data keeps secrets and refuses reserved names', () => {
    const spec = { inputs: [{ name: 'KEY', label: 'Key', type: 'secret', value: '', is_set: false }], outputs: [{ name: 'a', label: 'A' }] }
    const saved = changeInputs([], [{ name: 'KEY', value: 'hidden' }, { name: 'MORE', value: '1' }])
    const data = describeData(spec, saved, { outputs: { a: 1, b: 2 } })
    assert.ok(!JSON.stringify(data).includes('hidden'))
    assert.deepEqual(data.inputs.map((i) => [i.name, i.is_set, !!i.is_extra]), [['KEY', true, false], ['MORE', true, true]])
    assert.deepEqual(data.outputs.map((o) => [o.label, o.value]), [['A', 1], ['b', 2]])
    assert.throws(() => changeInputs([], [{ name: 'PORT', value: '1' }]), /cannot be used/)
    assert.throws(() => changeInputs([], [{ name: 'Path', value: '1' }]), /cannot be used/)
    assert.deepEqual(changeInputs(saved, [{ name: 'KEY', remove: true }]).map((i) => i.name), ['MORE'])
  })

  test('runs a project, passes changed data on and recovers from a crash', async () => {
    const manager = createManager()
    const { name, port } = await install(manager, {
      'x/package.json': '{"name":"@me/My App","brightsign":{"inputs":[{"name":"PLACE","default":"Foyer"}]}}',
      'x/index.js': SERVER
    })
    assert.equal(name, 'my-app')
    const url = manager.getUrl(name)
    assert.equal(url, `http://localhost:${port}/`)
    assert.equal(manager.find(url), name)
    await until(async () => await get(url) === 'hello Foyer', 'first page')

    const output = async (label) => (await until(() => manager.getData(name).outputs.find((o) => o.name === label), label)).value
    const pid = await output('pid')
    manager.setInputs(name, [{ name: 'PLACE', value: 'Bar' }])
    await until(async () => await get(url) === 'hello Bar', 'changed data')
    assert.deepEqual(await output('changed'), ['PLACE'])
    assert.equal(await output('pid'), pid) // listens for changes, so there was no restart

    await get(`${url}crash`)
    await until(async () => await get(url) === 'hello Bar', 'start after the crash')
    assert.match(manager.getLog(name), /exit 1/)
    await manager.stop(name)
    assert.equal(manager.getState(name), 'inactive')
    assert.equal(await get(url), '')
  })

  test('starts an app again that does not listen for changed data', async () => {
    const manager = createManager()
    const code = "require('http').createServer((q, r) => r.end(String(process.env.PLACE))).listen(process.env.PORT)"
    const { name } = await install(manager, Buffer.from(code), { fileName: 'tiny.js' })
    const url = manager.getUrl(name)
    await until(async () => await get(url) === 'undefined', 'first page')
    manager.setInputs(name, [{ name: 'PLACE', value: 'Bar' }])
    await until(async () => await get(url) === 'Bar', 'restart')
    // systemd would not start it again after another code, and here it would count as a crash
    assert.match(fs.readFileSync(manager.file(name, '.log'), 'utf8'), /ended \(exit 75\), starts again in 0 s/)
  })

  test('finds the page of an app that ignores PORT', async () => {
    const manager = createManager()
    const { name, port } = await install(manager, Buffer.from("require('http').createServer((q, r) => r.end('own')).listen(39417)"), { fileName: 'own.js' })
    const url = await until(() => { const u = manager.getUrl(name); return u.includes('39417') && u }, 'port')
    assert.equal(await get(url), 'own')
    assert.equal(manager.find(url), name)
    assert.match(manager.list()[0].note, new RegExp(`ignores PORT=${port}`))
  })

  test('runs start scripts of npm, and stops them completely', async () => {
    const manager = createManager()
    const { name } = await install(manager, {
      'package.json': '{"name":"scripted","scripts":{"prestart":"node -e 0","start":"node index.js"}}', 'index.js': SERVER
    })
    const url = manager.getUrl(name)
    await until(async () => (await get(url)).startsWith('hello'), 'page')
    await manager.stop(name)
    assert.equal(await get(url), '')
  })

  test('keeps the version that works when an update fails, and its port', async () => {
    const manager = createManager()
    const first = await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER }, { port: FIRST_PORT - 77 })
    assert.equal(first.port, FIRST_PORT - 77)
    await install(manager, { 'package.json': '{"name":"demo"}', 'readme.md': '' })
    assert.match(manager.list()[0].error, /Update failed: No way to start.*previous version stays/)
    await until(async () => (await get(`http://localhost:${FIRST_PORT - 77}/`)).startsWith('hello'), 'old version')
    const again = await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER.replace('hello', 'new') })
    assert.deepEqual([again.port, again.replaced], [FIRST_PORT - 77, true])
    await until(async () => (await get(`http://localhost:${FIRST_PORT - 77}/`)).startsWith('new'), 'new version')
    assert.equal(fs.readdirSync(manager.versions).length, 1)
    await manager.delete('demo')
    assert.deepEqual([manager.names(), fs.readdirSync(manager.versions), fs.readdirSync(manager.state)], [[], [], []])
  })

  test('opens a backup of BrightSign Pack without running or installing anything', async () => {
    const manager = createManager()
    const backup = zip({
      'brightsign-app.brs': `_app: "Lobby.json"\n  displayUrl = "http://localhost:8080/show?a=1"\n`,
      'brightsign-start.js': `'use strict';\nconst config = {\n  "entry": "index.js",\n  "args": [],\n  "env": {\n    "PORT": "8080",\n    "PLACE": "Hall"\n  },\n  "defaults": {}\n};\nthrow new Error('never run')`,
      'app.zip': zip({ 'index.js': SERVER, 'node_modules/a/package.json': '{}' })
    })
    const { name, port } = await install(manager, backup, { fileName: 'backup.zip', port: undefined })
    assert.equal(name, 'lobby')
    assert.notEqual(port, 8080) // belongs to the WebAdmin
    assert.equal(manager.getUrl(name), `http://localhost:${port}/show?a=1`)
    await until(async () => await get(manager.getUrl(name)) === 'hello Hall', 'page')
  })

  for (const scripts of ['{}', '{"prestart":"node -e 0","start":"node index.js"}']) {
    test(`apps end when AVAkiOSC is killed, scripts ${scripts}`, async () => {
      const manager = createManager()
      const { name } = await install(manager, { 'package.json': `{"name":"demo","scripts":${scripts}}`, 'index.js': SERVER })
      const url = manager.getUrl(name)
      await manager.close()
      const parent = spawn(process.execPath, ['-e', `
        const { AppManager } = require(${JSON.stringify(require.resolve('../electron/apps/manager.js'))})
        const m = new AppManager({ dir: ${JSON.stringify(manager.dir)}, bundledNode: ${JSON.stringify(nodeDir)}, isEnabled: () => true, getReservedPorts: () => [] })
        m.init()`], { stdio: 'inherit' })
      await until(async () => (await get(url)).startsWith('hello'), 'page')
      parent.kill('SIGKILL')
      await until(async () => await get(url) === '', 'end of the app')
    })
  }

  test('an app that ignores the request to end is ended, also with npm', async () => {
    const manager = createManager()
    const { name } = await install(manager, {
      'package.json': '{"name":"stubborn","scripts":{"start":"node index.js && node -e 0"}}', 'index.js': `process.on('SIGTERM', () => {})\n${SERVER}`
    })
    const url = manager.getUrl(name)
    await until(async () => (await get(url)).startsWith('hello'), 'page')
    await manager.stop(name)
    assert.equal(await get(url), '')
  })

  test('starts again after a crash while a helper keeps the output open', async () => {
    const manager = createManager()
    const helper = "require('child_process').spawn(process.execPath, ['-e', 'setTimeout(() => {}, 9000)'], { stdio: 'inherit', detached: true, windowsHide: true, cwd: require('os').tmpdir() })\n"
    const { name } = await install(manager, { 'package.json': '{"name":"helped"}', 'index.js': helper + SERVER })
    const url = manager.getUrl(name)
    await until(async () => (await get(url)).startsWith('hello'), 'page')
    await get(`${url}crash`)
    await until(async () => (await get(url)).startsWith('hello'), 'second start', 7000)
  })

  test('start during a stop, and delete during an update', async () => {
    const manager = createManager()
    const files = { 'package.json': '{"name":"demo"}', 'index.js': SERVER }
    const { name } = await install(manager, files)
    const url = manager.getUrl(name)
    await until(async () => (await get(url)).startsWith('hello'), 'page')
    const stopping = manager.stop(name)
    manager.start(name)
    await stopping
    await until(async () => (await get(url)).startsWith('hello'), 'start after the stop')

    const { stop } = manager
    let isSwapping = false
    manager.stop = async (n) => { isSwapping = true; await new Promise((resolve) => setTimeout(resolve, 800)); return stop.call(manager, n) }
    await manager.upload(save(zip(files), 'demo.zip'), { fileName: 'demo.zip' })
    await until(() => isSwapping, 'swap')
    await manager.delete(name)
    await new Promise((resolve) => setTimeout(resolve, 1200))
    assert.deepEqual(manager.names(), [])
    assert.equal(await get(url), '')
  })

  test('uploads at the same time get different ports', async () => {
    const manager = createManager()
    const results = await Promise.all(['a', 'b', 'c'].map((name) =>
      manager.upload(save("setInterval(() => {}, 1000)", `${name}.js`), { fileName: `${name}.js` })))
    assert.equal(new Set(results.map((r) => r.port)).size, 3)
    await until(() => manager.names().every((n) => !manager.readMeta(n).installing), 'installation')
  })

  test('does not choose a port that another program has on IPv4', async () => {
    const server = http.createServer().listen(0, '0.0.0.0')
    await once(server, 'listening')
    const { port } = server.address()
    const chosen = await createManager().pickPort('demo', undefined, undefined, port)
    server.close()
    assert.notEqual(chosen, port)
  })

  test('both web admins pack a folder so that it can be opened', async () => {
    const pages = [
      fs.readFileSync(path.join(__dirname, '../electron/webadmin/index.html'), 'utf8'),
      fs.readFileSync(path.join(__dirname, '../app/webadmin.py'), 'utf8').replaceAll('\\\\', '\\') // is in a Python string
    ].map((text) => /  function packFolder[^]*?\n  }\r?\n/.exec(text)[0].replaceAll('\r', ''))
    assert.equal(pages[0], pages[1])
    const packFolder = new Function(`${pages[0]}; return packFolder`)()
    const pack = async (files, top = 'Mein Projekt') => {
      const list = Object.entries(files).map(([name, text]) => Object.defineProperty(new File([text], path.basename(name)), 'webkitRelativePath', { value: `${top}/${name}` }))
      const file = packFolder(list)
      return open(Buffer.from(await file.arrayBuffer()), file.name)
    }
    const long = `public/${'long-folder-name/'.repeat(9)}page.html`
    const { spec, app } = await pack({
      'package.json': '{"scripts":{"start":"node index.js"}}', 'index.js': 'x'.repeat(512), 'public/Übersicht 1.html': 'ü', [long]: 'long', empty: '',
      '.config.json': '{}', '.git/HEAD': 'x', 'node_modules/a/index.js': 'x', 'client/package.json': '{}', 'client/node_modules/b/index.js': 'b',
      '測試/😀.txt': 'emoji', 'Icon\r': '', 'public/.DS_Store': 'x'
    })
    assert.deepEqual([spec.kind, spec.name, spec.prebuilt], ['node', 'Mein Projekt', ''])
    assert.deepEqual(fs.readdirSync(app).sort(), ['.config.json', 'client', 'empty', 'index.js', 'package.json', 'public', '測試'].sort())
    assert.equal(fs.readFileSync(path.join(app, '測試/😀.txt'), 'utf8'), 'emoji')
    assert.ok(fs.existsSync(path.join(app, 'client/node_modules/b/index.js'))) // nobody would install these again
    assert.equal(fs.readFileSync(path.join(app, 'index.js'), 'utf8').length, 512)
    assert.equal(fs.readFileSync(path.join(app, 'public/Übersicht 1.html'), 'utf8'), 'ü')
    assert.equal(fs.readFileSync(path.join(app, long), 'utf8'), 'long')
    assert.equal((await pack({ 'flows.json': '[{"id":"1","type":"tab"}]' })).spec.kind, 'node-red')
    assert.equal((await pack({ 'index.js': '', 'node_modules/a/index.js': '' })).spec.prebuilt, 'modules')
  })

  test('the kiosk refuses unsafe names in packed folders', () => {
    const entry = (name, type, content) => {
      const block = Buffer.alloc(1024)
      block.write(name, 0)
      block.write(content.length.toString(8).padStart(11, '0'), 124)
      block.write(type, 156)
      block.write('ustar\0' + '00avakiosc', 257)
      block.write(content, 512)
      return block
    }
    const tar = (name) => Buffer.concat([entry('pax', 'x', `${name.length + 9} path=${name}\n`), entry('a', '0', 'x'), Buffer.alloc(1024)])
    assert.throws(() => open(tar('../../evil.js'), 'a.tar'), /Unsafe path/)
    assert.throws(() => open(tar('/evil.js'), 'a.tar'), /Unsafe path/)
    assert.throws(() => open(tar('a/index.js').subarray(0, 1536), 'a.tar'), /not complete/)
    if (process.platform === 'win32') assert.throws(() => open(tar('a/x:y.js'), 'a.tar'), /Windows cannot store/)
  })

  test('data files are not flows, and Node-RED folders keep their own names', () => {
    const { spec, app } = open(zip({ 'index.js': '', 'devices.json': '[{"id":1,"type":"light"}]', 'zones.json': '[{"id":1,"type":"z"}]' }), 'house.zip')
    assert.deepEqual([spec.kind, spec.name], ['node', 'house'])
    assert.equal(fs.readFileSync(path.join(app, 'devices.json'), 'utf8'), '[{"id":1,"type":"light"}]')
    assert.equal(open(zip({ 'export.json': '[{"id":"1","type":"tab"}]' }), 'a.zip').spec.kind, 'node-red')
    assert.equal(open(zip({ 'flows.json': '[{"id":"1","type":"tab"}]', 'package.json': '{"name":"node-red-project"}' }), 'lobby.zip').spec.name, 'lobby')
  })

  test('describes installed apps without changing them', () => {
    const dir = createDir()
    const files = { 'package.json': '{"main":"lib.js","brightsign":{"inputs":[{"name":"HOME"}]}}', 'lib.js': '', 'server.js': '', 'flows.json': '[{"id":"1","type":"tab"}]', 'autorun.brs': '' }
    for (const [name, text] of Object.entries(files)) fs.writeFileSync(path.join(dir, name), text)
    const spec = describeInstalled(dir, '')
    assert.deepEqual([spec.kind, spec.prebuilt, spec.inputs], ['node', '', []])
    assert.equal(findStart(dir, JSON.parse(files['package.json']), spec.isOld).entry, 'server.js')
    assert.deepEqual(fs.readdirSync(dir).sort(), Object.keys(files).sort())
  })

  test('asks like a browser, and does not reload an error in circles', async () => {
    const server = http.createServer((q, r) => {
      if (q.url === '/bad') r.writeHead(302, { location: 'http://[bad' })
      else r.writeHead(/html/.test(q.headers.accept) ? 200 : 404)
      r.end()
    }).listen(0)
    await once(server, 'listening')
    const url = `http://localhost:${server.address().port}/`
    assert.equal(await probe(url), '')
    assert.match(await probe(`${url}bad`), /not valid/)

    const loaded = []
    const listeners = {}
    const window = {
      isDestroyed: () => false,
      webContents: { on: (name, f) => { listeners[name] = f }, executeJavaScript: async () => {} },
      loadURL: async (u) => { loaded.push(u); if (u === url) setTimeout(() => listeners['did-navigate'](null, u, 500)) }
    }
    const pages = new PageLoader(() => window, () => ({ find: () => 'demo', isEnabled: () => true, getState: () => 'active', getUrl: () => url }))
    pages.attach(window)
    pages.show(url)
    await new Promise((resolve) => setTimeout(resolve, 3000))
    pages.cancel()
    assert.ok(loaded.filter((u) => u === url).length <= 2, `${loaded.length} pages in 3 s`)
    server.closeAllConnections()
    server.close()
  })

  test('waits for errors and follows redirects', async () => {
    let status = 404
    const server = http.createServer((q, r) => { r.writeHead(q.url === '/' ? 302 : status, { location: '/page' }); r.end() }).listen(0)
    await once(server, 'listening')
    const url = `http://localhost:${server.address().port}/`
    assert.match(await probe(url), /404 for \/page/)
    status = 200
    assert.equal(await probe(url), '')
    server.closeAllConnections()
    server.close()
    assert.match(await probe(url), /does not answer/)
  })

  test('the WebAdmin needs its header for changes', async () => {
    const manager = createManager()
    const handle = createAppRoutes(manager, {})
    const server = http.createServer((q, r) => handle(q, r, new URL(q.url, 'http://x'))).listen(0)
    await once(server, 'listening')
    const url = `http://localhost:${server.address().port}/api/apps`
    const post = (headers) => fetch(`${url}?filename=tiny.js&port=38199`, { method: 'POST', headers, body: "require('http').createServer().listen(process.env.PORT)" }).then((r) => r.json())
    assert.match((await post({})).error, /X-AVAkiOSC/)
    assert.equal((await post({ 'X-AVAkiOSC': '1' })).name, 'tiny')
    assert.equal((await (await fetch(url)).json()).apps[0].name, 'tiny')
    assert.match((await (await fetch(`${url}/..%2f..%2fx/log`)).json()).error, /no such app/)
    await until(() => !manager.readMeta('tiny').installing, 'installation')
    server.closeAllConnections()
    server.close()
  })
})
