'use strict'

// Sets the clock of the computer from a time server, and says what came of it. Has no dependency on Electron.
const fs = require('fs')
const { execFile } = require('child_process')
const { isServerName } = require('./config')

const TIMEOUT = 15000
const NEEDS_ADMIN = 'Setting the clock needs administrator rights. Turn on automatic time in the settings of this computer'

/** Resolves with what the program printed. Rejects with the error, which has it in .output */
const run = (command, args) => new Promise((resolve, reject) => {
  // In English, for the messages that are looked for
  execFile(command, args, { env: { ...process.env, LC_ALL: 'C' }, timeout: TIMEOUT, windowsHide: true }, (error, stdout = '', stderr = '') => {
    const output = `${stdout}\n${stderr}`
    if (error) reject(Object.assign(error, { output }))
    else resolve(output)
  })
})

const lastLine = (text) => String(text).split('\n').map((line) => line.trim()).filter(Boolean).pop() || ''

/** The time servers that a Linux or macOS computer has set itself. */
async function systemServers (platform, { run, readFile }) {
  if (platform === 'linux') {
    const output = await run('timedatectl', ['show-timesync', '--all']).catch(() => '')
    for (const key of ['ServerName', 'SystemNTPServers', 'LinkNTPServers', 'FallbackNTPServers']) {
      const [, value] = new RegExp(`^${key}=(.+)$`, 'm').exec(output) || []
      const servers = (value || '').split(/\s+/).filter(isServerName)
      if (servers.length) return servers
    }
  }
  for (const file of ['/etc/chrony/chrony.conf', '/etc/chrony.conf', '/etc/ntpsec/ntp.conf', '/etc/ntp.conf']) {
    let text
    try { text = readFile(file, 'utf8') } catch { continue }
    const servers = [...text.matchAll(/^\s*(?:server|pool)\s+(\S+)/gm)].map((match) => match[1]).filter(isServerName)
    if (servers.length) return servers
  }
  return []
}

async function syncWindows (server, { run }) {
  let output
  try {
    output = await run('w32tm', ['/resync', '/force'])
  } catch (e) {
    output = e.output || e.message
    if (!/0x8/.test(output)) throw new Error(`Windows could not set the clock: ${lastLine(output)}`)
  }
  // The messages are in the language of Windows, the numbers are not
  if (/0x80070005/i.test(output)) throw new Error(NEEDS_ADMIN)
  if (/0x80070426/i.test(output)) throw new Error('The Windows Time service is not running')
  if (/0x8[0-9a-f]{7}/i.test(output)) throw new Error(`Windows could not set the clock: ${lastLine(output)}`)
  if (!server) return
  const source = await run('w32tm', ['/query', '/source']).catch(() => '')
  if (!source.toLowerCase().includes(server.toLowerCase())) {
    throw new Error(`Windows only uses the time server of its own settings, not ${server}. Change it in the date and time settings of this computer`)
  }
}

async function syncUnix (server, platform, tools) {
  const servers = server ? [server] : await systemServers(platform, tools)
  if (!servers.length) throw new Error('This computer has no time server set. Enter one')
  const programs = [['sntp', ['-sS', servers[0]]]]
  if (platform === 'linux') programs.unshift(['ntpdate', ['-u', ...servers]])
  for (const [command, args] of programs) {
    let output
    let failure = null
    try {
      output = await tools.run(command, args)
    } catch (e) {
      if (e.code === 'ENOENT') continue
      failure = e
      output = e.output || e.message
    }
    if (/not permitted|permission denied|must be (root|superuser)/i.test(output)) throw new Error(NEEDS_ADMIN)
    if (failure) throw new Error(failure.killed ? `The time server ${servers[0]} does not answer` : `The clock was not set: ${lastLine(output)}`)
    return
  }
  throw new Error(platform === 'linux' ? 'Neither ntpdate nor sntp is installed' : 'The program sntp is missing')
}

/** Returns a function that sets the clock. Calls during a run for the same server wait for that one. */
function createClock ({ platform = process.platform, run: runTool = run, readFile = fs.readFileSync } = {}) {
  const tools = { run: runTool, readFile }
  const running = new Map()
  const sync = (server = '') => {
    const host = server.trim()
    if (host && !isServerName(host)) return Promise.reject(new Error('The time server must be a name or an IP address'))
    if (!running.has(host)) {
      const done = platform === 'win32' ? syncWindows(host, tools) : syncUnix(host, platform, tools)
      running.set(host, done.finally(() => running.delete(host)))
    }
    return running.get(host)
  }

  /** Whether the clock is right, where that can be read without rights. Otherwise null */
  const isSynchronized = async () => {
    try {
      if (platform === 'linux') {
        const answer = (await runTool('timedatectl', ['show', '-p', 'NTPSynchronized', '--value'])).trim()
        return { yes: true, no: false }[answer] ?? null
      }
      if (platform === 'win32') {
        // The first line is the leap indicator, in every language. 3: not synchronized
        const [, indicator] = /^[^:\n]*:\s*([0-3])\(/.exec((await runTool('w32tm', ['/query', '/status'])).trim()) || []
        return indicator === undefined ? null : indicator !== '3'
      }
    } catch { /* not available, or only for administrators */ }
    return null
  }

  return { sync, isSynchronized }
}

module.exports = { createClock, NEEDS_ADMIN }
