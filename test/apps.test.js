'use strict'

const assert = require('assert/strict')
const { spawn } = require('child_process')
const { once } = require('events')
const fs = require('fs')
const dgram = require('dgram')
const http = require('http')
const os = require('os')
const path = require('path')
const { after, describe, mock, test } = require('node:test')
const { crc32, deflateRawSync } = require('zlib')
const { AppManager } = require('../electron/apps/manager.js')
const { PageLoader, probe } = require('../electron/apps/page-loader.js')
const { createAppRoutes } = require('../electron/apps/routes.js')
const { changeInputs, describeData, findUsed, readSpec } = require('../nodeapps/app-data.js')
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

function createManager (dir = createDir(), options = {}) {
  const manager = new AppManager({ dir, bundledNode: nodeDir, isEnabled: () => true, getReservedPorts: () => [8080], ...options })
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

  test('unpacks no more than a zip has declared', () => {
    const deflated = (text, size) => {
      const content = zip({ 'a.txt': deflateRawSync(text) })
      const entry = content.indexOf('PK\x01\x02')
      content.writeUInt16LE(8, entry + 10)
      content.writeUInt32LE(crc32(text), entry + 16)
      content.writeUInt32LE(size, entry + 24)
      return save(content, 'a.zip')
    }
    const dir = createDir()
    for (const text of ['x'.repeat(5000), '']) {
      unzip(deflated(text, text.length), dir)
      assert.equal(fs.readFileSync(path.join(dir, 'a.txt'), 'utf8'), text)
    }
    assert.throws(() => unzip(deflated('x'.repeat(5000), 10), createDir()), /a\.txt: it is larger than the zip says/)

    const content = zip({ 'a.txt': 'x', 'b.txt': 'x' })
    for (let entry = content.indexOf('PK\x01\x02'); entry >= 0; entry = content.indexOf('PK\x01\x02', entry + 1)) content.writeUInt32LE(0x90000000, entry + 24)
    assert.throws(() => unzip(save(content, 'big.zip'), createDir()), /big\.zip is larger than 4 GB/)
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

  test('finds the variables that an app uses without describing them', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-used-'))
    const write = (name, text) => { fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true }); fs.writeFileSync(path.join(dir, name), text) }
    write('index.js', `
      const { ALPHA, BETA: b, GAMMA = 'x' } = process.env
      const url = process.env.API_URL ?? 'http://a'; const key = process.env['API_KEY']
      process.env.ONLY_SET = '1'; process.env.SAME === '1'; process.env.LATE ||= 'x'
      // process.env.COMMENT
      listen(process.env.PORT, process.env.NODE_ENV, process.env.HOME)`)
    write('node_modules/a/index.js', 'process.env.MODULE')
    write('test/a.js', 'process.env.TESTING')
    write('.env', 'FROM_FILE=5\nMY_TOKEN=abc')
    write('flows.json', JSON.stringify([
      { id: 't', type: 'tab', env: [{ name: 'FIXED', type: 'str', value: '1' }, { name: 'OPEN', type: 'env', value: 'OPEN' }] },
      { id: 'f', type: 'function', func: "env.get('IN_CODE'); env.get('FIXED'); env.get('NR_NODE_ID'); env.get(\"$parent.PARENT\"); `${notOne} ${M.cfg.port}`" },
      { id: 'u', type: 'ui-template', format: '<p>${text}</p>' },
      { id: 'm', type: 'mqtt-broker', broker: '${BROKER}', port: '18${83}' },
      { id: 'c', type: 'change', rules: [{ t: 'set', p: 'payload', pt: 'msg', to: 'CHANGED', tot: 'env' }] },
      { id: 'i', type: 'inject', payload: 'http://${HOST_A}:${HOST_B}/', payloadType: 'env', props: [{ p: 'topic', v: "$env('JSONATA')", vt: 'jsonata' }] }
    ]))
    const used = findUsed(dir, { flowFile: 'flows.json', inputs: [{ name: 'OPEN' }] })
    assert.deepEqual(used.map((i) => i.name), ['ALPHA', 'API_KEY', 'API_URL', 'BETA', 'BROKER', 'CHANGED', 'FROM_FILE', 'GAMMA', 'HOST_A', 'HOST_B', 'IN_CODE', 'JSONATA', 'LATE', 'MY_TOKEN', 'PARENT', 'SAME'])
    const get = (name) => used.find((i) => i.name === name)
    assert.deepEqual([get('API_KEY').type, get('API_KEY').is_set, get('FROM_FILE').value], ['secret', false, '5'])
    assert.deepEqual([get('MY_TOKEN').value, get('MY_TOKEN').is_set], ['', true])

    // An app from an earlier version is looked at once
    const file = path.join(dir, 'spec.json')
    fs.writeFileSync(file, JSON.stringify({ inputs: [], outputs: [] }))
    assert.equal(readSpec(file).used, undefined)
    assert.ok(readSpec(file, dir).used.length)
    assert.ok(JSON.parse(fs.readFileSync(file, 'utf8')).used.length)
    const { inputs } = describeData(readSpec(file, dir), [{ name: 'ALPHA', value: '1' }])
    assert.deepEqual(inputs.filter((i) => i.name === 'ALPHA').map((i) => [i.value, i.is_entered, i.is_extra]), [['1', true, undefined]])
    fs.rmSync(dir, { recursive: true })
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

  test('starts an app again that hangs, but not one that is only busy for a moment', async () => {
    const manager = createManager(undefined, { beat: 100 })
    const { name, port } = await install(manager, { 'server.js': `
      const wait = (ms) => { for (const end = Date.now() + ms; Date.now() < end;); }
      process.on('message', () => process.exit(9)) // an app must not notice anything
      require('http').createServer((q, r) => { r.end(String(process.pid)); if (q.url !== '/') setTimeout(wait, 50, Number(q.url.slice(1))) }).listen(process.env.PORT)` })
    const url = `http://localhost:${port}/`
    const pid = await until(() => get(url), 'start')
    await new Promise((resolve) => setTimeout(resolve, 400))
    await get(`${url}500`)
    await new Promise((resolve) => setTimeout(resolve, 1500))
    assert.equal(await get(url), pid)
    await get(`${url}60000`)
    await until(() => manager.getLog(name).includes('does not respond'), 'end')
    await until(async () => ![pid, ''].includes(await fetch(url, { signal: AbortSignal.timeout(500) }).then((r) => r.text()).catch(() => '')), 'new start')
  })

  test('ends an app that already hangs while it starts', async () => {
    const manager = createManager(undefined, { beat: 100 })
    const { name } = await install(manager, { 'server.js': 'for (;;);' })
    await until(() => manager.getLog(name).split('does not respond').length > 2, 'end of the second start')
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

  describe('projects of Roomwire Studio', () => {
    const PROJECT = { title: 'Tower', core: { mode: 'agent', host: '10.0.0.9', port: 1710, user: '', pin: '' }, server: { port: 3000 }, rooms: ['1'] }
    // Reads the project like the real server, as a module with imports
    const files = {
      'tower/package.json': '{"name":"tower","version":"0.1.0","type":"module","scripts":{"start":"node server/index.js","build":"nuxt generate ui","postinstall":"nuxt prepare ui"},"devDependencies":{"nuxt":"^4"}}',
      'tower/project.json': JSON.stringify(PROJECT),
      'tower/rooms/1.json': '{}',
      'tower/server/live.js': '',
      'tower/server/index.js': `import fs from 'node:fs'
        import http from 'node:http'
        import path from 'node:path'
        import { fileURLToPath } from 'node:url'
        const file = path.join(path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..'), 'project.json')
        const { core } = JSON.parse(fs.readFileSync(file, 'utf8'))
        const status = { mode: core.host ? core.mode : 'sim', host: core.host, port: core.port, up: true, rooms: [{ id: '1', up: false, port: 1720 }] }
        http.createServer((q, r) => r.end(JSON.stringify(q.url === '/api/live/status' ? status : core))).listen(process.env.PORT, process.env.HOST || '0.0.0.0')`,
      'tower/node_modules/express/package.json': '{}',
      'tower/ui/.output/public/index.html': '<html>'
    }
    test('need no switch for apps, and show their rooms', async () => {
      let isEnabled = false
      const dir = createDir()
      const manager = createManager(dir, { isEnabled: () => isEnabled })
      await assert.rejects(manager.upload(save(zip(files), 'tower.zip'), { fileName: 'tower.zip' }), /switched off/)
      await assert.rejects(manager.upload(save('[{"id":"1","type":"tab"}]', 'flows.json'), { fileName: 'flows.json', isRoomwire: true }), /not a project of Roomwire/)
      const { name } = await install(manager, { ...files, 'tower/rooms/1.json': '{"title":"Office"}' }, { fileName: 'tower.zip', isRoomwire: true })
      await until(() => manager.getState(name) === 'active', 'start')
      assert.deepEqual({ ...manager.list()[0].roomwire, core: undefined }, { title: 'Tower', rooms: [{ id: '1', title: 'Office' }], core: undefined })
      isEnabled = true
      const { name: other } = await install(manager, { 'server.js': SERVER })
      await until(() => manager.getState(other) === 'active', 'start of an app')
      isEnabled = false
      await manager.setEnabled(false)
      assert.deepEqual([manager.getState(name), manager.getState(other)], ['active', 'inactive'])
      await manager.close()
      const next = createManager(dir, { isEnabled: () => false })
      await until(() => next.getState(name) === 'active', 'start with AVAkiOSC')
      assert.equal(next.getState(other), 'inactive')

      const shown = []
      const routes = createAppRoutes(next, { show: (url) => shown.push(url), getHomeApp: () => name, setHome: (...args) => shown.push(args), clearHome: (...args) => shown.push(['clear', ...args]) })
      const server = http.createServer((q, r) => routes(q, r, new URL(q.url, 'http://localhost'))).listen(0)
      await once(server, 'listening')
      const post = (action, body) => fetch(`http://127.0.0.1:${server.address().port}/api/apps/${name}/${action}`, { method: 'POST', headers: { 'X-AVAkiOSC': '1' }, body: JSON.stringify(body) }).then((r) => r.status)
      assert.equal(await post('show', { page: '/1' }), 200)
      assert.equal(await post('home', { page: '/1' }), 200)
      assert.equal(await post('home', { page: '/1', enabled: false }), 200)
      assert.equal(await post('show', { page: '//example.com' }), 400)
      assert.equal((await (await fetch(`http://127.0.0.1:${server.address().port}/api/apps`)).json()).home, name)
      server.close()
      assert.deepEqual(shown, [`http://localhost:${next.readMeta(name).port}/1`, [name, '/1'], ['clear', name]])
    })

    const read = async (manager, name) => { try { return JSON.parse(await get(manager.getUrl(name))) } catch { return {} } }

    test('are recognized, with the port of the project', () => {
      const { spec } = open(zip(files), 'tower.zip')
      assert.equal(spec.prebuilt, 'complete')
      assert.equal(spec.port, 3000)
      assert.equal(spec.inputs[0].name, 'ROOMWIRE_CORE_HOST')
      const { 'tower/node_modules/express/package.json': _, ...withoutModules } = files
      assert.equal(open(zip(withoutModules), 'tower.zip').spec.prebuilt, 'pages')
      const { 'tower/ui/.output/public/index.html': __, ...source } = files
      assert.equal(open(zip(source), 'tower.zip').spec.prebuilt, '')
    })

    test('run with the connection from the WebAdmin, without a change of their files', async () => {
      const manager = createManager()
      const { name } = await install(manager, files, { fileName: 'tower.zip' })
      await until(async () => (await read(manager, name)).host === '10.0.0.9', 'project as it is')
      const data = () => manager.getData(name)
      const output = (label) => data().outputs.find((o) => o.name === label).value
      await until(() => /^Not connected to 10\.0\.0\.9 .* 0 of 1/.test(output('core')), 'status')
      assert.match(output('rooms'), /1: no answer from UDP port 1720/)
      assert.ok(!data().inputs.some((i) => i.name === 'RW_AGENT_TIMING'))

      manager.setInputs(name, [{ name: 'ROOMWIRE_CORE_HOST', value: ' 10.0.0.7 ' }, { name: 'ROOMWIRE_CORE_MODE', value: 'qrc' }, { name: 'ROOMWIRE_CORE_PIN', value: '1234' }])
      const core = await until(async () => { const c = await read(manager, name); return c.host === '10.0.0.7' && c }, 'entered connection')
      assert.deepEqual(core, { ...PROJECT.core, mode: 'qrc', host: '10.0.0.7', pin: '1234' })
      assert.equal(data().inputs.find((i) => i.name === 'ROOMWIRE_CORE_PIN').value, '')
      const file = path.join(manager.versions, manager.readMeta(name).current, 'app', 'project.json')
      assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), PROJECT)

      // As Roomwire Studio does. The user is not entered here, so it comes from there
      fs.writeFileSync(`${file}.tmp`, JSON.stringify({ ...PROJECT, core: { ...PROJECT.core, host: '10.0.0.8', user: 'panel' } }))
      fs.renameSync(`${file}.tmp`, file)
      await until(async () => (await read(manager, name)).user === 'panel', 'change from the Studio')
      assert.equal((await read(manager, name)).host, '10.0.0.7')

      manager.setInputs(name, [{ name: 'ROOMWIRE_CORE_MODE', value: 'sim' }])
      await until(async () => (await read(manager, name)).host === '', 'simulation')
      await until(() => /Simulation/.test(output('core')), 'status of the simulation')
    })

    test('say when another device takes the room', async () => {
      const plugin = dgram.createSocket('udp4').bind(0, '127.0.0.1')
      await once(plugin, 'listening')
      const { port } = plugin.address()
      const manager = createManager()
      const server = `import dgram from 'node:dgram'
        import http from 'node:http'
        const socket = dgram.createSocket('udp4')
        socket.on('message', () => {}).send('{"t":"hello"}', ${port}, '127.0.0.1')
        const status = { mode: 'agent', host: 'core', up: true, rooms: [{ id: '1', up: true, port: ${port} }] }
        http.createServer((q, r) => r.end(JSON.stringify(status))).listen(process.env.PORT)`
      const hello = once(plugin, 'message')
      const { name } = await install(manager, { ...files, 'tower/server/index.js': server }, { fileName: 'tower.zip' })
      const [, kiosk] = await hello
      const core = () => manager.list()[0].roomwire.core
      const say = (text, times) => { for (let i = 0; i < times; i++) plugin.send(text, kiosk.port, '127.0.0.1') }
      say('{"s":"a","t":"state"}', 10)
      say('{"s":"a","t":"who"}', 3)
      await until(() => /^Connected/.test(core()), 'connection')
      await new Promise((resolve) => setTimeout(resolve, 2500))
      assert.match(core(), /^Connected/)
      say('{"s":"a","t":"who"}', 1)
      await until(() => /^Another device is connected to room 1 too/.test(core()), 'warning')
      await manager.stop(name)
      plugin.close()
    })
  })

  test('waits for the own port of an app that opens another one first', async () => {
    const manager = createManager()
    const { name, port } = await install(manager, Buffer.from(`const http = require('http')
      http.createServer((q, r) => r.end('metrics')).listen(39418)
      setTimeout(() => http.createServer((q, r) => r.end('page')).listen(process.env.PORT), 3000)`), { fileName: 'two.js' })
    await until(async () => await get('http://127.0.0.1:39418') === 'metrics', 'other port')
    await new Promise((resolve) => setTimeout(resolve, 1200)) // the launcher has noticed it
    assert.equal(manager.getUrl(name), `http://localhost:${port}/`)
    await until(async () => await get(manager.getUrl(name)) === 'page', 'own port')
    assert.equal(manager.readMeta(name).pagePort, undefined)
  })

  test('keeps the state of an app when its file cannot be read for a moment', async () => {
    const manager = createManager()
    const { name } = await install(manager, { 'server.js': SERVER })
    manager.setInputs(name, [{ name: 'A', value: '1' }])
    const before = manager.readMeta(name)
    const { readFileSync } = fs
    let locked = Infinity
    const locks = mock.method(fs, 'readFileSync', (file, ...options) => {
      if (/\.json$/.test(file) && locked-- > 0) throw Object.assign(new Error('EBUSY: locked'), { code: 'EBUSY' })
      return readFileSync(file, ...options)
    })
    try {
      assert.throws(() => manager.changeMeta(name, { autostart: false }), /EBUSY/)
      locked = 3
      manager.changeMeta(name, { autostart: false })
      locked = 3
      manager.setInputs(name, [{ name: 'B', value: '2' }])
    } finally {
      locks.mock.restore()
    }
    assert.deepEqual(manager.readMeta(name), { ...before, autostart: false })
    assert.deepEqual(manager.getData(name).inputs.filter((i) => i.is_entered).map((i) => i.name), ['A', 'B'])
  })

  test('finds the page of an app that ignores PORT', async () => {
    const manager = createManager(undefined, { portGrace: 0 })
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

  test('an error after an update does not delete the new version', async () => {
    const manager = createManager()
    await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER })
    manager.on('port', () => { throw new Error('no space for the settings') })
    const { port } = await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER.replace('hello', 'new') }, { port: FIRST_PORT + ++count })
    await until(async () => (await get(`http://localhost:${port}/`)).startsWith('new'), 'new version')
    const { current, error } = manager.readMeta('demo')
    assert.deepEqual([fs.readdirSync(manager.versions), error], [[current], null])
  })

  test('the old version runs again when an update cannot be saved', async () => {
    const manager = createManager()
    const { port } = await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER })
    const { current } = manager.readMeta('demo')
    await until(async () => (await get(`http://localhost:${port}/`)).startsWith('hello'), 'page')
    const { changeMeta } = manager
    manager.changeMeta = (name, change) => {
      if (change.current) throw new Error('no space left')
      return changeMeta.call(manager, name, change)
    }
    await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER.replace('hello', 'new') })
    assert.match(manager.readMeta('demo').error, /Update failed: no space left/)
    assert.deepEqual(fs.readdirSync(manager.versions), [current])
    await until(async () => (await get(`http://localhost:${port}/`)).startsWith('hello'), 'old version')
  })

  test('an app that cannot be started is tried again and does not hold up the others', async () => {
    const manager = createManager()
    for (const name of ['a', 'b']) await install(manager, Buffer.from('setInterval(() => {}, 1000)'), { fileName: `${name}.js` })
    await manager.setEnabled(false)
    const file = manager.file('a', '.launch.json')
    fs.rmSync(file)
    fs.mkdirSync(file) // cannot be written now
    manager.setEnabled(true)
    assert.deepEqual([manager.getState('a'), manager.getState('b')], ['restarting', 'active'])
    await until(() => manager.processes.get('a').crashes > 1, 'second attempt')
    fs.rmdirSync(file)
    await until(() => manager.getState('a') === 'active', 'start')
  })

  test('keeps unknown versions while the state of an app is damaged', () => {
    const dir = createDir()
    const version = path.join(dir, 'versions', 'abc')
    const state = path.join(dir, 'state', 'demo.json')
    for (const folder of [version, path.dirname(state)]) fs.mkdirSync(folder, { recursive: true })
    fs.writeFileSync(state, '')
    createManager(dir)
    assert.ok(fs.existsSync(version))
    fs.writeFileSync(state, '{"current":"def"}')
    createManager(dir)
    assert.ok(!fs.existsSync(version))
  })

  test('forgets the port of an interrupted update, but not of a first installation', () => {
    const dir = createDir()
    fs.mkdirSync(path.join(dir, 'state'))
    const interrupted = { installing: true, candidate: 'new', port: 4001, newPort: 4002 }
    fs.writeFileSync(path.join(dir, 'state', 'first.json'), JSON.stringify(interrupted))
    fs.writeFileSync(path.join(dir, 'state', 'update.json'), JSON.stringify({ ...interrupted, current: 'old' }))
    const manager = createManager(dir)
    const read = (name) => { const { candidate, port, newPort } = manager.readMeta(name); return [candidate, port, newPort] }
    assert.deepEqual(read('first'), ['new', 4001, 4002])
    assert.deepEqual(read('update'), [null, 4001, undefined])
  })

  test('writes an output only when it has changed', async () => {
    const dir = createDir()
    const file = (name) => path.join(dir, name)
    fs.writeFileSync(file('index.js'), "let n = 0; setInterval(() => process.emit('brightsign-output', 'late', ++n > 35), 100)")
    fs.writeFileSync(file('launch.json'), JSON.stringify({ dir, spec: { entry: 'index.js' }, port: 1, inputsFile: file('inputs.json'), runFile: file('run.json') }))
    const launcher = spawn(process.execPath, [path.join(__dirname, '../nodeapps/app-launcher.js'), file('launch.json')], { stdio: 'inherit' })
    const read = () => { try { return JSON.parse(fs.readFileSync(file('run.json'), 'utf8')).outputs.late } catch { return undefined } }
    try {
      await until(() => read() === false, 'first value')
      fs.rmSync(file('run.json'))
      // Only the changed value brings the file back
      assert.equal(await until(() => read() !== undefined && String(read()), 'changed value'), 'true')
    } finally {
      launcher.kill()
    }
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

  test('installs a working app again, and keeps what it writes meanwhile', async () => {
    const manager = createManager()
    const { name, port } = await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': SERVER })
    const url = `http://localhost:${port}/`
    await until(async () => (await get(url)).startsWith('hello'), 'page')
    const before = manager.readMeta(name).current
    const [{ started_at: startedAt }] = manager.list()
    const { runTool } = manager
    manager.runTool = async (...args) => { // npm takes a while, and the app goes on
      fs.writeFileSync(path.join(manager.versions, before, 'app', 'saved.json'), 'written by the app')
      return runTool.apply(manager, args)
    }
    manager.reinstall(name)
    assert.equal(manager.list()[0].status, 'installing')
    assert.throws(() => manager.reinstall(name), /demo is still being installed/)
    assert.match(await get(url), /hello/, 'the old version runs meanwhile')
    await until(() => !manager.readMeta(name).installing, 'installation')
    manager.runTool = runTool
    const { current, error, port: after, copied } = manager.readMeta(name)
    assert.deepEqual([current !== before, error, after, copied], [true, null, port, undefined])
    assert.deepEqual(fs.readdirSync(manager.versions), [current])
    assert.equal(fs.readFileSync(path.join(manager.versions, current, 'app', 'saved.json'), 'utf8'), 'written by the app')
    await until(async () => (await get(url)).startsWith('hello'), 'page again')
    assert.ok(manager.list()[0].started_at > startedAt)

    // Without internet
    await manager.stop(name)
    manager.runTool = async () => { throw new Error('no internet') }
    manager.retry(name)
    await until(() => !manager.readMeta(name).installing, 'failure')
    assert.deepEqual([manager.readMeta(name).current, manager.readMeta(name).error], [current, 'Update failed: no internet. The previous version stays'])
    assert.deepEqual(fs.readdirSync(manager.versions), [current])
    assert.equal(manager.getState(name), 'inactive', 'a stopped app stays stopped')
    manager.runTool = runTool

    // Deleted while it is copied
    manager.reinstall(name)
    await manager.delete(name)
    await new Promise((resolve) => setTimeout(resolve, 1000))
    assert.deepEqual([manager.names(), fs.readdirSync(manager.versions), fs.readdirSync(manager.state)], [[], [], []])
  })

  test('an upload after an interrupted reinstall wins over what was written before', async () => {
    const dir = createDir()
    let manager = createManager(dir)
    const { name } = await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': 'setInterval(() => {}, 1000)', 'flows.txt': 'one' })
    await manager.close()
    const meta = manager.readMeta(name)
    manager.writeMeta(name, { ...meta, installing: true, candidate: 'cut', newPort: meta.port, copied: 1 })
    manager = createManager(dir)
    assert.equal(manager.readMeta(name).copied, undefined)
    manager.changeMeta(name, { copied: 1 })
    await install(manager, { 'package.json': '{"name":"demo"}', 'index.js': 'setInterval(() => {}, 1000)', 'flows.txt': 'two' })
    assert.equal(fs.readFileSync(path.join(manager.versions, manager.readMeta(name).current, 'app', 'flows.txt'), 'utf8'), 'two')
  })

  test('refuses a wrong name or port with the sentences of the Debian kiosk', async () => {
    const manager = createManager()
    const file = () => save('setInterval(() => {}, 1000)', 'a.js')
    await assert.rejects(manager.upload(file(), { fileName: 'a.js', name: 'No Name' }), { message: 'Name: only lowercase letters, digits, - and _ (up to 40 characters)' })
    await assert.rejects(manager.upload(file(), { fileName: 'a.js', port: 80 }), { message: 'The port must be between 1024 and 65535' })
    await assert.rejects(manager.upload(file(), { fileName: 'a.js', port: 8080 }), { message: 'Port 8080 is used by another app or by AVAkiOSC' })
  })

  test('ends npm when an app is deleted during its installation', async () => {
    const manager = createManager()
    const marker = path.join(createDir(), 'building')
    const build = `node -e "require('fs').writeFileSync(${JSON.stringify(marker).replaceAll('\\\\', '/').replaceAll('"', "'")}, String(process.pid)); setTimeout(() => {}, 60000)"`
    const { name } = await manager.upload(save(zip({ 'package.json': JSON.stringify({ name: 'slow', scripts: { build } }), 'index.js': '' }), 'slow.zip'), { fileName: 'slow.zip', port: FIRST_PORT + ++count })
    const pid = Number(await until(() => fs.existsSync(marker) && fs.readFileSync(marker, 'utf8'), 'build'))
    await manager.delete(name)
    const isRunning = () => { try { return process.kill(pid, 0) } catch { return false } }
    await until(() => !isRunning(), 'end of the build', 5000)
    await new Promise((resolve) => setTimeout(resolve, 500))
    assert.deepEqual([manager.names(), fs.readdirSync(manager.versions), fs.readdirSync(manager.state)], [[], [], []])
  })

  test('shows an app that keeps crashing as restarting, then as failed, and writes both into its log', async () => {
    const manager = createManager()
    const { name } = await install(manager, Buffer.from('process.exit(3)'), { fileName: 'crash.js' })
    await until(() => manager.getState(name) === 'restarting', 'restarting')
    const stamp = '── \\d{4}-\\d\\d-\\d\\d \\d\\d:\\d\\d:\\d\\d '
    await until(() => manager.getState(name) === 'failed', 'failed')
    assert.match(manager.getLog(name), new RegExp(`${stamp}started ──\n${stamp}ended \\(exit 3\\), starts again in 2 s ──\n${stamp}started ──\n${stamp}ended \\(exit 3\\), starts again in 4 s`))
    assert.equal(manager.list()[0].started_at, null)
  })

  test('says when nothing listens on the port', async () => {
    const manager = createManager(undefined, { portGrace: 0 })
    const { name, port } = await install(manager, Buffer.from('setInterval(() => {}, 1000)'), { fileName: 'quiet.js' })
    const item = () => manager.list()[0]
    await until(() => item().listening === false, 'note')
    assert.equal(item().note, `Nothing listens on port ${port} (the app should use process.env.PORT).`)
    assert.deepEqual(['name', 'title', 'kind', 'status', 'state', 'port', 'url', 'page', 'autostart', 'error', 'note', 'started_at'].filter((key) => !(key in item())), [])
    assert.deepEqual([item().title, item().page, item().name], [name, '/', name])
  })

  test('answers like the Debian kiosk', async () => {
    const manager = createManager()
    const switched = []
    const shown = []
    const handle = createAppRoutes(manager, { getHomeApp: () => '', setEnabled: (on) => switched.push(on), show: (url) => shown.push(url) })
    const server = http.createServer((q, r) => handle(q, r, new URL(q.url, 'http://x'))).listen(0)
    await once(server, 'listening')
    const base = `http://127.0.0.1:${server.address().port}/api/apps`
    const post = async (route, body) => {
      const response = await fetch(base + route, { method: 'POST', headers: { 'X-AVAkiOSC': '1' }, body })
      return [response.status, (await response.json()).error]
    }
    for (const route of ['/-/enabled', '/enabled']) assert.deepEqual(await post(route, '{"enabled":true}'), [200, undefined])
    assert.deepEqual(await post('/enabled', '{"enabled":"false"}'), [400, 'enabled has to be true or false'])
    assert.deepEqual(await post('/enabled', '{'), [400, 'The request is not valid JSON'])
    assert.deepEqual(await post('/enabled', ' '.repeat(2 * 1024 * 1024)), [413, 'The request is too long'])
    assert.deepEqual(switched, [true, true])
    assert.deepEqual(await post('/nothing/dance', '{}'), [404, 'Not found'])
    assert.deepEqual(await post('?filename=a.js&port=80x', 'x'), [400, 'The port must be a number'])
    assert.deepEqual(await post('?filename=a.js', ''), [400, 'The file is empty'])
    assert.equal((await (await fetch(base)).json()).home, null)
    for (const action of ['reinstall', 'retry']) assert.deepEqual(await post(`/gone/${action}`, '{}'), [400, 'There is no such app'])

    // An app without a page of its own shows the page that is asked for
    const { name, port } = await install(manager, Buffer.from('setInterval(() => {}, 1000)'), { fileName: 'quiet.js' })
    const work = path.join(manager.versions, manager.readMeta(name).current, 'spec.json')
    fs.writeFileSync(work, JSON.stringify({ ...JSON.parse(fs.readFileSync(work, 'utf8')), page: '' }))
    assert.deepEqual(await post(`/${name}/show`, '{}'), [400, 'This app has no page. Enter one under Data'])
    assert.deepEqual(await post(`/${name}/home`, '{"enabled":true}'), [400, 'This app has no page. Enter one under Data'])
    assert.deepEqual(await post(`/${name}/show`, '{"page":"/a"}'), [200, undefined])
    assert.deepEqual(shown, [`http://localhost:${port}/a`])
    assert.deepEqual(await post(`/${name}/reinstall`, '{}'), [200, undefined])
    await until(() => !manager.readMeta(name).installing, 'installation')
    server.closeAllConnections()
    server.close()
  })

  test('leaves a port alone on which a stopped app really listens', async () => {
    const manager = createManager()
    manager.writeMeta('deaf', { current: 'x', port: FIRST_PORT + 90, pagePort: FIRST_PORT + 91 })
    await assert.rejects(manager.pickPort('next', FIRST_PORT + 91), /is used by another app/)
    assert.notEqual(await manager.pickPort('next', undefined, FIRST_PORT + 91), FIRST_PORT + 91)
    assert.notEqual(await manager.pickPort('next', undefined, undefined, FIRST_PORT + 91), FIRST_PORT + 91)
    assert.equal(await manager.pickPort('deaf', FIRST_PORT + 91), FIRST_PORT + 91) // its own
  })

  test('shows the end of the log from before it was moved aside', () => {
    const manager = createManager()
    manager.writeMeta('chatty', { current: 'x', port: FIRST_PORT + 92 })
    manager.log('chatty', `${'x'.repeat(2 * 1024 * 1024)}\nthe reason\n`)
    assert.match(manager.getLog('chatty'), /the reason/) // there is no new log yet
    manager.log('chatty', 'next line\n')
    assert.match(manager.getLog('chatty'), /the reason\nnext line/)
    assert.ok(manager.getLog('chatty').length < 70 * 1024)
  })

  test('copies the links of an app, which then lead into the copy', async () => {
    const manager = createManager(path.join(createDir(), 'Büro Räume'))
    const app = path.join(manager.versions, 'old', 'app')
    const outside = createDir()
    fs.writeFileSync(path.join(outside, 'o.txt'), 'outside')
    fs.mkdirSync(path.join(app, 'lib'), { recursive: true })
    fs.mkdirSync(path.join(app, 'packages', 'a', 'node_modules'), { recursive: true })
    fs.writeFileSync(path.join(app, 'lib', 'l.txt'), 'inside')
    const link = (target, name) => {
      const at = path.join(app, 'packages', 'a', 'node_modules', name)
      // Windows without extra rights only has junctions, which hold the whole path. npm makes relative links elsewhere
      fs.symlinkSync(process.platform === 'win32' ? target : path.relative(path.dirname(at), target), at, 'junction')
    }
    link(path.join(app, 'lib'), 'lib')
    link(outside, 'out')
    await manager.copyVersion('old', 'new')
    fs.rmSync(path.join(manager.versions, 'old'), { recursive: true, force: true })
    const copy = path.join(manager.versions, 'new', 'app', 'packages', 'a', 'node_modules')
    assert.equal(fs.readFileSync(path.join(copy, 'lib', 'l.txt'), 'utf8'), 'inside')
    assert.equal(fs.readFileSync(path.join(copy, 'out', 'o.txt'), 'utf8'), 'outside')
  })

  test('a copy that fails late does not mark a new upload as failed', () => {
    const manager = createManager()
    manager.writeMeta('again', { candidate: 'new', installing: true, port: FIRST_PORT + 93 })
    const work = path.join(manager.versions, 'old')
    fs.mkdirSync(work)
    manager.installFailed('again', work, new Error('ENOENT'))
    assert.deepEqual([manager.readMeta('again').installing, manager.readMeta('again').error, fs.existsSync(work)], [true, undefined, false])
    // the new upload is installed already
    manager.writeMeta('again', { current: 'new', candidate: null, installing: false, port: FIRST_PORT + 93 })
    for (const id of ['old', 'new']) fs.mkdirSync(path.join(manager.versions, id))
    manager.installFailed('again', work, new Error('ENOENT'))
    assert.deepEqual([manager.readMeta('again').error, fs.existsSync(work), fs.existsSync(path.join(manager.versions, 'new'))], [undefined, false, true])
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

  test('leaves the port of a package to a program that only listens on this computer', async () => {
    const server = http.createServer().listen(0, '127.0.0.1')
    await once(server, 'listening')
    const { port } = server.address()
    const chosen = await createManager().pickPort('demo', undefined, undefined, port)
    server.close()
    assert.notEqual(chosen, port)
  })

  test('both web admins pack a folder so that it can be opened', async () => {
    const server = fs.readFileSync(path.join(__dirname, '../app/webadmin.py'), 'utf8')
    const pages = [
      fs.readFileSync(path.join(__dirname, '../electron/webadmin/index.html'), 'utf8'),
      /^PAGE_TEMPLATE = r"""/m.test(server) ? server : server.replaceAll('\\\\', '\\') // in a Python string without the r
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
      webContents: { on: (name, f) => { listeners[name] = f }, executeJavaScript: async () => {}, session: { webRequest: { onHeadersReceived () {} } } },
      loadURL: async (u) => { loaded.push(u); if (u === url) setTimeout(() => listeners['did-navigate'](null, u, 500)) }
    }
    const pages = new PageLoader(() => window, () => ({ find: () => 'demo', isEnabled: () => true, getState: () => 'active', getUrl: () => url, mayRun: () => true }))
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
    const handle = createAppRoutes(manager, { getHomeApp: () => '' })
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
