'use strict'

// The IPv4 settings of a Linux computer with NetworkManager. A mistake must not cut the computer off for good, so new
// settings are only tried: without "keep" the old ones return, also after a crash. The same as the NetworkManager part
// of app/network-tool.py on the Linux kiosk. Has no dependency on Electron.
const fs = require('fs')
const { execFileSync, execFile, spawn } = require('child_process')
const { isIPv4 } = require('net')

const TRIAL_SECONDS = 180
const APPLY_DELAY = 1000 // so that the answer still reaches the browser
const RETRY_DELAY = 30 * 1000
const KEYS = ['ipv4.method', 'ipv4.addresses', 'ipv4.gateway', 'ipv4.dns']
const NOT_A_CARD = /^(lo$|docker|virbr|br-|veth|tun|tap|wg|tailscale|sit|bond\d+$|dummy)/
const NOTHING_TRIED = 'No settings are being tried. The old ones may be back already'
const NEEDS_RIGHTS = 'This user may not change the network settings. INSTALL.md, "IP settings on the Linux desktop", says how to allow it. Then restart AVAkiOSC'
// What polkit has to allow without asking, so that nmcli works without sudo
const POLKIT = ['settings.modify.system', 'network-control'].map((name) => `org.freedesktop.NetworkManager.${name}:yes`)
const PERMISSIONS = ['-t', '-f', 'PERMISSION,VALUE', 'general', 'permissions']

// nmcli answers in the language of the computer
const env = { ...process.env, LC_ALL: 'C' }

/** Whether the settings can be changed here at all. */
function hasNetworkManager () {
  if (process.platform !== 'linux') return false
  try {
    return execFileSync('nmcli', ['-t', '-f', 'RUNNING', 'general'], { env, encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'] }).trim() === 'running'
  } catch {
    return false
  }
}

/** "auth" would open a password dialog over the kiosk, so only "yes" counts. */
const allowsPlain = (permissions) => {
  const lines = permissions.split('\n')
  return POLKIT.every((line) => lines.includes(line))
}

/** Whether this user can change the settings: by polkit, or with sudo without a password. */
function mayChangeNetwork (run = (program, args) => execFileSync(program, args, { env, encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'] })) {
  try {
    if (allowsPlain(run('nmcli', PERMISSIONS))) return true
  } catch { /* sudo may still do it */ }
  try {
    // -l: only asks whether the two commands are allowed
    for (const command of [['connection', 'modify', 'x'], ['-w', '45', 'connection', 'up', 'x']]) run('sudo', ['-n', '-l', 'nmcli', ...command])
    return true
  } catch {
    return false
  }
}

// Split a nmcli terse line on unescaped ':' (values with ':' are escaped as '\:')
function parseTerseFields (line) {
  const fields = ['']
  for (let i = 0; i < line.length; i++) {
    if (line[i] === '\\' && i + 1 < line.length) fields[fields.length - 1] += line[++i]
    else if (line[i] === ':') fields.push('')
    else fields[fields.length - 1] += line[i]
  }
  return fields
}

/** Runs a program without a shell, so that nothing that somebody has typed is a command. */
function execProgram (program, args) {
  return new Promise((resolve, reject) => {
    execFile(program, args, { env, encoding: 'utf8', timeout: 60000 }, (error, stdout, stderr) => {
      if (error) reject(new Error(`${args.includes('nmcli') ? 'nmcli' : program}: ${stderr.trim() || error.message}`))
      else resolve(stdout)
    })
  })
}

const toNumber = (address) => address.split('.').reduce((sum, part) => sum * 256 + Number(part), 0)

/** What somebody wants to try, checked. Throws a sentence for a person. */
function checkNetwork ({ mode, address, prefix, gateway, dns }) {
  const text = (value) => String(value ?? '').trim()
  if (mode === 'auto') return { mode, address: '', prefix: '', gateway: '', dns: [] }
  if (mode !== 'manual') throw new Error('The mode has to be auto or manual')
  const ip = (value, what) => {
    if (!isIPv4(value)) throw new Error(`${what} is not an IPv4 address: ${value || 'empty'}`)
    return value
  }
  const own = ip(text(address), 'The address')
  const bits = text(prefix) || '24'
  if (!/^\d{1,2}$/.test(bits) || !(bits >= 1 && bits <= 32)) {
    throw new Error('The prefix has to be a number from 1 to 32, such as 24 for 255.255.255.0')
  }
  const size = 2 ** (32 - bits)
  const start = Math.floor(toNumber(own) / size) * size
  const [first] = own.split('.').map(Number)
  const isEdge = bits < 31 && (toNumber(own) === start || toNumber(own) === start + size - 1)
  if (first === 0 || first === 127 || first >= 224 || isEdge) throw new Error(`${own}/${Number(bits)} cannot be the address of a device`)
  const router = text(gateway)
  if (router) {
    ip(router, 'The gateway')
    if (router === own || Math.floor(toNumber(router) / size) * size !== start) {
      throw new Error(`The gateway ${router} has to be another address in the network ${[3, 2, 1, 0].map((i) => Math.floor(start / 256 ** i) % 256).join('.')}/${Number(bits)}`)
    }
  }
  const servers = text(dns).split(/[\s,]+/).filter(Boolean).map((server) => ip(server, 'The DNS server'))
  return { mode, address: own, prefix: String(Number(bits)), gateway: router, dns: servers }
}

/** What nmcli has to set, as pairs of name and value. */
function valuesFor ({ mode, address, prefix, gateway, dns }) {
  const values = mode === 'auto' ? ['auto', '', '', ''] : ['manual', `${address}/${prefix}`, gateway, dns.join(',')]
  return Object.fromEntries(KEYS.map((key, i) => [key, values[i]]))
}

const asArguments = (values) => KEYS.flatMap((key) => [key, String(values[key] ?? '')])

/**
 * @param {object} options
 *   file: where a trial is written down. run(program, args): see execProgram. detach(args): starts a shell that
 *   outlives AVAkiOSC. seconds: the length of a trial. log(...)
 */
function createNetwork ({
  file, run = execProgram, seconds = TRIAL_SECONDS, applyDelay = APPLY_DELAY, retryDelay = RETRY_DELAY, log = console.log,
  detach = (args) => spawn('sh', args, { env, detached: true, stdio: 'ignore' }).unref(),
  platform = process.platform
}) {
  let trial = null
  let deadline = 0 // of the trial, on a clock that no change of the time moves
  let timer = null
  let queue = Promise.resolve()
  let lastProblem = ''

  /** One change after the other. */
  function inTurn (task) {
    const result = queue.then(task)
    queue = result.catch(() => {})
    return result
  }

  const nmcli = (...args) => run('nmcli', args)
  const mayPlain = () => nmcli(...PERMISSIONS).then(allowsPlain, () => false)

  /** Changes something: plain nmcli where polkit allows it, otherwise with sudo. */
  async function change (isPlain, args) {
    if (isPlain) {
      try {
        return await nmcli(...args)
      } catch (e) {
        if (!/not authorized|insufficient privileges|permission denied/i.test(e.message)) throw e
      }
    }
    try {
      // -n: without the right to do this, sudo must not wait for a password
      return await run('sudo', ['-n', 'nmcli', ...args])
    } catch (e) {
      throw /(password|authentication) is required|not allowed to|not in the sudoers|spawn sudo ENOENT/i.test(e.message) ? new Error(NEEDS_RIGHTS) : e
    }
  }

  const modify = ({ uuid, isPlain }, values, ...options) => change(isPlain, ['connection', 'modify', ...options, uuid, ...asArguments(values)])
  const up = ({ uuid, device, isPlain }) => change(isPlain, ['-w', '45', 'connection', 'up', uuid, 'ifname', device])

  /** The settings of a connection as "name:value" lines. */
  async function details (uuid, fields) {
    const out = await nmcli('-e', 'no', '-t', '-f', fields, 'connection', 'show', uuid)
    return out.split('\n').filter(Boolean).map((line) => {
      const colon = line.indexOf(':')
      const value = line.slice(colon + 1).trim()
      return [line.slice(0, colon), value === '--' ? '' : value]
    })
  }

  async function stored (uuid) {
    const found = Object.fromEntries(await details(uuid, 'ipv4'))
    return Object.fromEntries(KEYS.map((key) => [key, found[key] || '']))
  }

  async function read (uuid) {
    const rows = await details(uuid, 'ipv4,IP4')
    const all = (name) => rows.filter(([key]) => key === name || key.startsWith(`${name}[`)).map(([, value]) => value).filter(Boolean)
    const one = (name) => all(name)[0] || ''
    const servers = (texts) => texts.flatMap((text) => text.split(/[\s,|]+/)).filter(Boolean)
    const isManual = one('ipv4.method') === 'manual'
    const live = one('IP4.ADDRESS')
    const [address, prefix] = ((isManual && one('ipv4.addresses').split(',')[0].trim()) || live).split('/')
    return {
      mode: isManual ? 'manual' : 'auto',
      address: address || '',
      prefix: prefix || '24',
      gateway: (isManual && one('ipv4.gateway')) || one('IP4.GATEWAY'),
      dns: servers(isManual ? all('ipv4.dns') : all('IP4.DNS')).join(', '),
      is_up: !!live,
      live: live.split('/')[0],
      // What the device uses right now, which only changes when the connection is brought up
      used: JSON.stringify([all('IP4.ADDRESS'), one('IP4.GATEWAY'), all('IP4.DNS')])
    }
  }

  async function interfaces () {
    if (platform !== 'linux') return []
    let out
    try {
      out = await nmcli('-t', '-f', 'NAME,UUID,DEVICE,STATE', 'connection', 'show', '--active')
    } catch {
      return []
    }
    const found = out.split('\n').filter(Boolean).map(parseTerseFields)
      .filter(([, , device, state]) => device && device !== '--' && state === 'activated' && !NOT_A_CARD.test(device))
    const result = await Promise.all(found.map(async ([connection, uuid, device]) => {
      try {
        return { connection, device, uuid, ...await read(uuid) }
      } catch {
        return null // it is just gone
      }
    }))
    return result.filter(Boolean)
  }

  const secondsLeft = () => Math.max(Math.round((deadline - performance.now()) / 1000), 0)

  const publicTrial = () => trial && {
    device: trial.device,
    mode: trial.mode,
    address: trial.address,
    before: trial.before,
    is_applied: !!trial.isApplied,
    seconds: secondsLeft()
  }

  /** So that a power cut leaves either the old or the new file. */
  function write () {
    const saved = { ...trial, until: Date.now() + Math.max(deadline - performance.now(), 0) }
    fs.writeFileSync(`${file}.tmp`, JSON.stringify(saved), { mode: 0o600, flush: true })
    fs.renameSync(`${file}.tmp`, file)
  }

  function forget () {
    clearTimeout(timer)
    trial = null
    lastProblem = ''
    fs.rmSync(file, { force: true })
  }

  function revertIn (delay) {
    clearTimeout(timer)
    deadline = performance.now() + delay
    timer = setTimeout(() => revert(), delay)
  }

  /** Back to the settings from before. The trial is only forgotten when the connection is up with them again. */
  function revert () {
    return inTurn(async () => {
      if (!trial || trial.isKeeping) return
      try {
        // After a crash from here on, the next start finishes this
        trial.isReverting = true
        try { write() } catch (e) { log(`[network] ${e.message}`) }
        const now = await stored(trial.uuid)
        const isOld = KEYS.every((key) => now[key] === trial.old[key])
        // Nothing to do, such as after a restart of the computer, which drops what is only tried
        if (isOld && (await read(trial.uuid)).used === trial.used) return forget()
        if (!isOld) await modify(trial, trial.old, '--temporary') // the disk has them already
        await up(trial)
      } catch (e) {
        if (e.message !== lastProblem) log(`[network] the old settings are not back yet: ${lastProblem = e.message}`) // tried for good
        if (/unknown connection|no such connection/i.test(e.message)) return forget()
        return revertIn(retryDelay)
      }
      log('[network] the old settings are back')
      forget()
    })
  }

  async function makePermanent () {
    await modify(trial, trial.new)
    log('[network] the new settings stay')
    forget()
  }

  function bringUp () {
    const tried = trial
    setTimeout(() => {
      inTurn(async () => {
        if (trial !== tried) return
        try {
          await up(trial)
        } catch (e) {
          log(`[network] ${e.message}. Going back to the settings from before`)
          deadline = performance.now()
          revert()
          return
        }
        trial.isApplied = true
        write()
      }).catch((e) => log(`[network] ${e.message}`))
    }, applyDelay)
  }

  /** Whether another device answers at this address. Without ping, nothing is known. */
  const isTaken = (address) => run('ping', ['-n', '-c', '1', '-W', '1', address]).then(() => true, () => false)

  return {
    /** What GET /api/network answers. */
    async state () {
      const list = await interfaces()
      return { interfaces: list.map(({ uuid, live, used, ...rest }) => rest), trial: publicTrial() }
    },

    /** POST /api/network. Returns the answer, and what to do after it: that may cut the connection for a moment. */
    try (body) {
      return inTurn(async () => {
        if (trial) throw new Error('Other settings are being tried. Keep or undo them first')
        const name = String(body.device || body.connection || '')
        const list = await interfaces()
        const chosen = list.find((entry) => entry.device === name) || list.find((entry) => entry.connection === name)
        if (!chosen) throw new Error(`The settings of ${name || 'no device'} cannot be changed here`)
        const settings = checkNetwork(body)
        if (settings.address && !list.some((entry) => entry.live === settings.address) && await isTaken(settings.address)) {
          throw new Error(`Another device already uses ${settings.address}`)
        }
        const { uuid, device, live, used } = chosen
        trial = { uuid, device, mode: settings.mode, address: settings.address, before: live, used, isApplied: false, isPlain: await mayPlain(), old: await stored(uuid), new: valuesFor(settings) }
        try {
          revertIn(seconds * 1000) // the way back first
          write()
          await modify(trial, trial.new, '--temporary') // only until the computer starts again
        } catch (e) {
          forget()
          throw e
        }
        return { answer: { ok: true, seconds }, afterwards: bringUp }
      })
    },

    keep () {
      return inTurn(async () => {
        if (!trial || trial.isReverting) throw new Error(NOTHING_TRIED)
        if (!trial.isApplied) throw new Error('The new settings are not in use yet. Try again in a moment')
        // After a crash from here on, the next start finishes this and does not undo it
        trial.isKeeping = true
        write()
        try {
          await makePermanent()
        } catch (e) {
          trial.isKeeping = false
          write()
          throw e
        }
        return { answer: { ok: true } }
      })
    },

    async undo () {
      if (!trial || trial.isKeeping) throw new Error(NOTHING_TRIED)
      return { answer: { ok: true }, afterwards: () => setTimeout(revert, applyDelay) }
    },

    /** At the start: goes on with a trial that AVAkiOSC did not see the end of. */
    init () {
      let saved
      try {
        saved = JSON.parse(fs.readFileSync(file, 'utf8'))
        if (typeof saved.uuid !== 'string' || typeof saved.device !== 'string' || !saved.old || !saved.new) throw new Error('has no trial')
      } catch (e) {
        if (e.code !== 'ENOENT') {
          log(`[network] ${file}: ${e.message}`)
          fs.rmSync(file, { force: true })
        }
        return Promise.resolve()
      }
      trial = saved
      // The clock may have been set since
      const left = Math.min(Math.max(saved.until - Date.now(), 0), seconds * 1000) || 0
      deadline = performance.now() + left
      if (trial.isKeeping) {
        return inTurn(makePermanent).catch((e) => {
          log(`[network] ${e.message}`)
          trial.isKeeping = false
          return revert()
        })
      }
      // It may have ended before the new settings were in use
      if (trial.isReverting || !trial.isApplied || !left) return revert()
      log(`[network] new settings are being tried, the old ones return in ${secondsLeft()} s`)
      revertIn(left)
      // Not in use anymore, such as after a restart of the computer: then "keep" must not save them
      return stored(trial.uuid).then((now) => KEYS.every((key) => now[key] === trial.new[key]) ? null : revert(), () => null)
    },

    /** When AVAkiOSC is quit nobody would undo the trial, so a program that goes on without it does. */
    quit () {
      clearTimeout(timer)
      if (!trial || trial.isKeeping) return
      const how = trial.isPlain ? 'nmcli "$@" || sudo -n nmcli "$@"' : 'sudo -n nmcli "$@"'
      const script = `uuid=$1 device=$2; shift 2; n() { ${how}; }; n connection modify --temporary "$uuid" "$@" && n -w 45 connection up "$uuid" ifname "$device"`
      // The file stays: the next start sees that the old settings are there, or brings them back
      detach(['-c', script, 'sh', trial.uuid, trial.device, ...asArguments(trial.old)])
    },

    /** Resolves when what is being changed is done. */
    idle: () => queue
  }
}

module.exports = { createNetwork, hasNetworkManager, mayChangeNetwork, checkNetwork, parseTerseFields, NEEDS_RIGHTS, TRIAL_SECONDS }
