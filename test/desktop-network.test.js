'use strict'

// The trial of new IP settings, with a stand-in for nmcli
const assert = require('assert/strict')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { after, describe, test } = require('node:test')
const { createNetwork, checkNetwork, mayChangeNetwork, NEEDS_RIGHTS } = require('../electron/network.js')

const OLD = { 'ipv4.method': 'manual', 'ipv4.addresses': '192.0.2.10/24', 'ipv4.gateway': '192.0.2.1', 'ipv4.dns': '192.0.2.2,192.0.2.3' }
const NEW = { mode: 'manual', address: '192.0.2.20', prefix: '24', gateway: '192.0.2.1', dns: '192.0.2.4, 192.0.2.5 192.0.2.6' }
const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-net-'))
after(() => fs.rmSync(folder, { recursive: true, force: true }))
let files = 0

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/** A computer with one connection. fail(args) may return why a call does not work. */
function computer (fail = () => null) {
  const disk = { ...OLD }
  const now = { ...OLD }
  const used = { ...OLD } // by the device: only "up" changes it
  const calls = []
  const run = async (program, args) => {
    const words = program === 'sudo' ? args.slice(2) : args
    calls.push([program, ...args])
    const why = fail(words, program)
    if (why) throw new Error(why)
    if (program === 'ping') throw new Error('no answer')
    if (words.includes('--active')) return 'Wired\\: 1:uuid-1:eth0:activated\nlo:uuid-2:lo:activated\n'
    if (words.includes('modify')) {
      const pairs = words.slice(words.indexOf('uuid-1') + 1)
      for (let i = 0; i < pairs.length; i += 2) {
        now[pairs[i]] = pairs[i + 1]
        if (!words.includes('--temporary')) disk[pairs[i]] = pairs[i + 1]
      }
      return ''
    }
    if (words.includes('up')) {
      Object.assign(used, now)
      return ''
    }
    const live = { 'IP4.ADDRESS[1]': used['ipv4.addresses'] || '192.0.2.99/24', 'IP4.GATEWAY': '192.0.2.1', ...Object.fromEntries(used['ipv4.dns'].split(',').map((server, i) => [`IP4.DNS[${i + 1}]`, server])) }
    const fields = words[words.indexOf('-f') + 1].includes('IP4') ? { ...now, ...live } : now
    return Object.entries(fields).map(([key, value]) => `${key}:${value}`).join('\n') + '\n'
  }
  return { disk, now, used, calls, run }
}

function start (pc, options = {}) {
  const file = options.file || path.join(folder, `trial${++files}.json`)
  const detached = []
  const network = createNetwork({ file, run: pc.run, platform: 'linux', applyDelay: 5, retryDelay: 20, detach: (args) => detached.push(args), log: () => {}, ...options })
  return { network, file, detached }
}

/** POST /api/network, and the time after the answer. */
async function tryNew (network, body = {}) {
  const { answer, afterwards } = await network.try({ device: 'eth0', ...NEW, ...body })
  afterwards()
  await pause(30)
  await network.idle()
  return answer
}

describe('network trial', () => {
  test('GET keeps all DNS servers', async () => {
    const { network } = start(computer())
    assert.deepEqual(await network.state(), {
      interfaces: [{ connection: 'Wired: 1', device: 'eth0', mode: 'manual', address: '192.0.2.10', prefix: '24', gateway: '192.0.2.1', dns: '192.0.2.2, 192.0.2.3', is_up: true }],
      trial: null
    })
  })

  test('is only temporary until "keep"', async () => {
    const pc = computer()
    const { network, file } = start(pc)
    assert.deepEqual(await tryNew(network), { ok: true, seconds: 180 })
    assert.equal(pc.now['ipv4.dns'], '192.0.2.4,192.0.2.5,192.0.2.6')
    assert.deepEqual(pc.disk, OLD)
    const { trial } = await network.state()
    assert.deepEqual({ ...trial, seconds: 0 }, { device: 'eth0', mode: 'manual', address: '192.0.2.20', before: '192.0.2.10', is_applied: true, seconds: 0 })
    assert.ok(trial.seconds > 170)
    await assert.rejects(network.try({ device: 'eth0', mode: 'auto' }), /Other settings are being tried/)
    await network.keep()
    assert.equal(pc.disk['ipv4.addresses'], '192.0.2.20/24')
    assert.equal(fs.existsSync(file), false)
    assert.equal((await network.state()).trial, null)
    await assert.rejects(network.keep(), /No settings are being tried/)
    for (const call of pc.calls.filter((entry) => entry[0] === 'sudo')) assert.deepEqual(call.slice(1, 3), ['-n', 'nmcli'])
  })

  test('"undo" and the time bring the old settings back', async () => {
    for (const how of ['undo', 'time']) {
      const pc = computer()
      const { network, file } = start(pc, how === 'time' ? { seconds: 0.08 } : {})
      await tryNew(network)
      if (how === 'undo') (await network.undo()).afterwards()
      await pause(150)
      await network.idle()
      assert.deepEqual(pc.now, OLD, how)
      assert.deepEqual(pc.disk, OLD, how)
      assert.equal(fs.existsSync(file), false, how)
    }
  })

  test('"keep" is refused before the new settings are in use', async () => {
    const { network } = start(computer(), { applyDelay: 10000 })
    const { afterwards } = await network.try({ device: 'eth0', ...NEW })
    await assert.rejects(network.keep(), /not in use yet/)
    assert.equal(typeof afterwards, 'function')
    network.quit()
  })

  test('without the right to change, nothing is tried', async () => {
    const pc = computer((words) => words.includes('modify') && 'nmcli: sudo: a password is required')
    const { network, file } = start(pc)
    await assert.rejects(network.try({ connection: 'Wired: 1', ...NEW }), { message: NEEDS_RIGHTS })
    for (const why of ['sudo: interactive authentication is required', 'spawn sudo ENOENT']) {
      const other = start(computer((words) => words.includes('modify') && `nmcli: ${why}`))
      await assert.rejects(other.network.try({ device: 'eth0', ...NEW }), { message: NEEDS_RIGHTS }, why)
    }
    assert.equal(fs.existsSync(file), false)
    assert.equal((await network.state()).trial, null)
  })

  const permissions = (system, control) => `org.freedesktop.NetworkManager.network-control:${control}\norg.freedesktop.NetworkManager.settings.modify.system:${system}\n`

  /** A computer on which polkit says this. */
  function polkit (answer, fail) {
    const pc = computer(fail)
    const { run } = pc
    pc.run = async (program, args) => args.includes('permissions') ? answer : run(program, args)
    return pc
  }

  test('plain nmcli where polkit allows it without asking, and sudo otherwise', async () => {
    for (const [answer, program] of [[permissions('yes', 'yes'), 'nmcli'], [permissions('auth', 'yes'), 'sudo'], [permissions('yes', 'no'), 'sudo']]) {
      const pc = polkit(answer)
      const { network, detached } = start(pc)
      await tryNew(network)
      network.quit()
      assert.equal(detached[0][1].includes('n() { nmcli'), program === 'nmcli', answer)
      await network.keep()
      const changes = pc.calls.filter((call) => call.includes('modify') || call.includes('up'))
      assert.equal(changes.length, 3, answer)
      for (const call of changes) assert.equal(call[0], program, answer)
    }
  })

  test('sudo also when nmcli is refused after all, but not after another error', async () => {
    const refused = polkit(permissions('yes', 'yes'), (words, program) => program === 'nmcli' && words.includes('modify') && 'nmcli: Error: Insufficient privileges.')
    const first = start(refused)
    await tryNew(first.network)
    assert.equal(refused.now['ipv4.addresses'], '192.0.2.20/24')
    first.network.quit()
    const broken = polkit(permissions('yes', 'yes'), (words) => words.includes('up') && 'nmcli: no carrier')
    const second = start(broken, { retryDelay: 100000 })
    await tryNew(second.network)
    assert.deepEqual(broken.calls.filter((call) => call[0] === 'sudo'), [])
    second.network.quit()
  })

  test('whether this user can change anything', () => {
    const computerWith = (answer, isSudo) => (program) => {
      if (program === 'nmcli') return answer
      if (!isSudo) throw new Error('sudo: a password is required')
      return ''
    }
    assert.equal(mayChangeNetwork(computerWith(permissions('yes', 'yes'), false)), true)
    assert.equal(mayChangeNetwork(computerWith(permissions('auth', 'yes'), true)), true)
    assert.equal(mayChangeNetwork(computerWith(permissions('auth', 'auth'), false)), false)
  })

  test('a connection that does not come up goes back at once', async () => {
    let ups = 0
    const pc = computer((words) => words.includes('up') && ++ups === 1 && 'nmcli: no')
    const { network } = start(pc)
    await tryNew(network)
    assert.deepEqual(pc.now, OLD)
    assert.equal((await network.state()).trial, null)
  })

  test('tries again to bring the old settings back', async () => {
    let isBroken = false
    const pc = computer((words) => isBroken && words.includes('modify') && 'nmcli: busy')
    const { network, file } = start(pc, { seconds: 0.05 })
    await tryNew(network)
    isBroken = true
    await pause(60)
    assert.equal(fs.existsSync(file), true)
    isBroken = false
    await pause(60)
    await network.idle()
    assert.deepEqual(pc.now, OLD)
    assert.equal(fs.existsSync(file), false)
  })

  test('a connection that does not come up again is tried until it does', async () => {
    let isBroken = false
    const pc = computer((words) => isBroken && words.includes('up') && 'nmcli: no carrier')
    const { network, file } = start(pc, { seconds: 0.05 })
    await tryNew(network)
    isBroken = true
    await pause(60)
    assert.equal(fs.existsSync(file), true)
    assert.equal(pc.used['ipv4.addresses'], '192.0.2.20/24')
    await assert.rejects(network.keep(), /No settings are being tried/)
    isBroken = false
    await pause(60)
    await network.idle()
    assert.deepEqual(pc.used, OLD)
    assert.equal(fs.existsSync(file), false)
  })

  test('a crash between the two steps of an undo is finished at the next start', async () => {
    for (const changed of [{}, { address: '192.0.2.10' }]) { // also when only the DNS servers differ
      let isDead = false
      const pc = computer((words) => isDead && words.includes('up') && 'nmcli: killed')
      const first = start(pc, { retryDelay: 100000 })
      await tryNew(first.network, changed)
      isDead = true
      ;(await first.network.undo()).afterwards()
      await pause(30)
      await first.network.idle()
      assert.deepEqual(pc.now, OLD)
      assert.notDeepEqual(pc.used, OLD)
      isDead = false
      const second = start(pc, { file: first.file })
      await second.network.init()
      assert.deepEqual(pc.used, OLD)
      assert.equal(fs.existsSync(first.file), false)
      first.network.quit()
    }
  })

  test('after a crash the next start undoes, or goes on', async () => {
    for (const how of ['before the new settings were in use', 'time over', 'time left']) {
      const pc = computer()
      const first = start(pc, how === 'before the new settings were in use' ? { applyDelay: 10000 } : {})
      await tryNew(first.network)
      if (how === 'time over') fs.writeFileSync(first.file, JSON.stringify({ ...JSON.parse(fs.readFileSync(first.file)), until: 1 }))
      // the first one is gone now: a new one reads its file
      const second = start(pc, { file: first.file })
      await second.network.init()
      if (how === 'time left') {
        assert.equal((await second.network.state()).trial.is_applied, true)
        assert.equal(pc.now['ipv4.addresses'], '192.0.2.20/24')
        ;(await second.network.undo()).afterwards()
        await pause(30)
        await second.network.idle()
      }
      assert.deepEqual(pc.now, OLD, how)
      assert.equal(fs.existsSync(first.file), false, how)
      first.network.quit()
    }
  })

  test('after a restart of the computer there is nothing to undo, or to keep', async () => {
    const pc = computer()
    const first = start(pc)
    await tryNew(first.network)
    Object.assign(pc.now, OLD) // what was only temporary is gone
    Object.assign(pc.used, OLD)
    pc.calls.length = 0
    const second = start(pc, { file: first.file })
    await second.network.init()
    await second.network.idle()
    assert.equal((await second.network.state()).trial, null)
    await assert.rejects(second.network.keep(), /No settings are being tried/)
    assert.deepEqual(pc.calls.filter((call) => call.includes('modify') || call.includes('up')), [])
    assert.equal(fs.existsSync(first.file), false)
    first.network.quit()
  })

  test('a crash during "keep" finishes it', async () => {
    const pc = computer()
    const first = start(pc)
    await tryNew(first.network)
    fs.writeFileSync(first.file, JSON.stringify({ ...JSON.parse(fs.readFileSync(first.file)), isKeeping: true }))
    const second = start(pc, { file: first.file })
    await second.network.init()
    assert.equal(pc.disk['ipv4.addresses'], '192.0.2.20/24')
    assert.equal(fs.existsSync(first.file), false)
    first.network.quit()
  })

  test('quitting hands the way back to a program that goes on', async () => {
    const { network, detached } = start(computer())
    await tryNew(network)
    network.quit()
    assert.deepEqual(detached[0].slice(2), ['sh', 'uuid-1', 'eth0', 'ipv4.method', 'manual', 'ipv4.addresses', '192.0.2.10/24', 'ipv4.gateway', '192.0.2.1', 'ipv4.dns', '192.0.2.2,192.0.2.3'])
  })

  test('a broken file is removed', async () => {
    const file = path.join(folder, 'broken.json')
    fs.writeFileSync(file, '{"uuid":')
    const { network } = start(computer(), { file })
    await network.init()
    assert.equal(fs.existsSync(file), false)
  })

  test('refuses what cannot work', () => {
    for (const [body, message] of [
      [{ mode: 'x' }, /auto or manual/],
      [{ address: '' }, /not an IPv4 address: empty/],
      [{ address: '$(reboot)' }, /not an IPv4 address/],
      [{ prefix: '33' }, /prefix/],
      [{ address: '192.0.2.0' }, /cannot be the address/],
      [{ address: '192.0.2.255' }, /cannot be the address/],
      [{ address: '127.0.0.1', gateway: '' }, /cannot be the address/],
      [{ gateway: '198.51.100.1' }, /another address in the network 192\.0\.2\.0\/24/],
      [{ gateway: '192.0.2.20' }, /another address/],
      [{ dns: '192.0.2.4;reboot' }, /DNS server/]
    ]) assert.throws(() => checkNetwork({ ...NEW, ...body }), message, JSON.stringify(body))
    assert.deepEqual(checkNetwork({ mode: 'auto', address: 'x' }).dns, [])
    assert.equal(checkNetwork({ ...NEW, prefix: '' }).prefix, '24')
  })
})
