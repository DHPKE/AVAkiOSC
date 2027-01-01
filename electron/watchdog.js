'use strict'

// Starts AVAkiOSC again when it crashes or hangs (after a hang only while the watchdog is switched on). This file has both sides: watch() runs in AVAkiOSC, and the rest in a
// process of its own, because nothing inside AVAkiOSC survives a crash. They talk through a socket: AVAkiOSC sends a
// beat every few seconds ("rest" instead while hangs are to be left alone), and says goodbye when it is closed on purpose. Has no dependency on Electron.
const crypto = require('crypto')
const fs = require('fs')
const net = require('net')
const os = require('os')
const path = require('path')
const { spawn } = require('child_process')

const TIMES = {
  beat: 5000,
  missed: 24, // beats, so two minutes. Counted, because the time also goes on while the computer sleeps
  delay: 2000, // before a restart, doubled up to maxDelay while AVAkiOSC keeps crashing
  maxDelay: 60000,
  stable: 5 * 60000, // after that long, a crash is a new one
  maxFailures: 30 // starts in a row without a sign of life, such as after the user logged out
}

const getSocketPath = (dir) => process.platform === 'win32'
  ? `\\\\.\\pipe\\avakiosc-${crypto.createHash('sha256').update(dir).digest('hex').slice(0, 24)}`
  : path.join(dir, 'watchdog.sock')

/**
 * Keeps a watchdog running for this process. Returns a function that ends it, for when AVAkiOSC is closed on purpose.
 * @param {{ dir: string, command: string, args: string[], log?: (message: string) => void, times?: object,
 *   hangs?: () => boolean }} options
 *   dir: a folder that only this AVAkiOSC uses. command, args: start it again. hangs: whether to do that after a hang too
 */
function watch ({ dir, command, args, log = console.log, times = {}, hangs = () => true }) {
  const { beat } = { ...TIMES, ...times }
  const socketPath = getSocketPath(dir)
  const job = JSON.stringify({ socketPath, command, args, cwd: process.cwd(), times })
  let socket = null
  let isEnded = false
  let retry = null
  const pulse = () => hangs() ? 'beat\n' : 'rest\n'

  const connect = (isRetry) => {
    socket = net.connect(socketPath)
    socket.on('connect', () => {
      log('[watchdog] running')
      socket.write(`pid ${process.pid}\n${pulse()}`)
    })
    socket.on('error', () => {}) // is followed by close
    socket.on('close', () => {
      socket = null
      if (isEnded) return
      if (!isRetry) startWatchdog()
      retry = setTimeout(connect, isRetry ? beat : beat / 5, !isRetry) // it needs a moment to start
    })
  }

  const startWatchdog = () => {
    // Under the name of AVAkiOSC, so that an installer that closes AVAkiOSC also closes the watchdog.
    // An AppImage is only there while its AVAkiOSC runs, so the watchdog gets one of its own
    const child = spawn(process.env.APPIMAGE || process.execPath, [__filename], {
      env: { ...process.env, ELECTRON_RUN_AS_NODE: '1', AVAKIOSC_WATCHDOG: job },
      cwd: os.tmpdir(), // would otherwise block the folder of the program
      detached: true,
      stdio: 'ignore',
      windowsHide: true
    })
    child.on('error', (e) => log(`[watchdog] ${e.message}`))
    child.unref()
  }

  connect(false)
  const timer = setInterval(() => { if (socket && !socket.connecting) socket.write(pulse()) }, beat)

  return () => {
    isEnded = true
    clearInterval(timer)
    clearTimeout(retry)
    if (socket) socket.end('bye\n')
  }
}

/** The process of the watchdog. */
function run ({ socketPath, command, args, cwd, times }) {
  const { beat, missed, delay, maxDelay, stable, maxFailures } = { ...TIMES, ...times }
  let current = null // the connection of the AVAkiOSC that runs
  let pid = null
  let missedBeats = 0
  let isResting = false
  let since = 0
  let crashes = 0
  let quickCrashes = 0
  let failures = 0
  let timer = null

  const server = net.createServer((socket) => {
    let text = ''
    socket.on('error', () => {})
    socket.on('data', (data) => {
      const lines = (text + data).split('\n')
      text = lines.pop().slice(0, 100)
      for (const line of lines) {
        if (line.startsWith('pid ')) {
          current = socket
          pid = Number(line.slice(4))
          since = Date.now()
          failures = 0
          isResting = false
          clearTimeout(timer)
        }
        if (socket !== current) continue
        missedBeats = 0
        if (line === 'rest' || line === 'beat') isResting = line === 'rest'
        if (line === 'bye') process.exit()
      }
    })
    socket.on('close', () => {
      if (socket !== current) return
      current = null
      restart()
    })
  })

  const restart = () => {
    crashes++
    quickCrashes = Date.now() - since < stable ? quickCrashes + 1 : 1
    start(Math.min(delay * 2 ** (quickCrashes - 1), maxDelay))
  }

  const start = (wait) => {
    clearTimeout(timer)
    timer = setTimeout(() => {
      if (++failures > maxFailures) process.exit()
      const env = { ...process.env, AVAKIOSC_CRASHES: String(crashes) }
      delete env.ELECTRON_RUN_AS_NODE
      delete env.AVAKIOSC_WATCHDOG
      const child = spawn(command, args, { cwd: fs.existsSync(cwd) ? cwd : undefined, env, detached: true, stdio: 'ignore' })
      child.unref()
      child.on('error', () => {})
      // It says its pid when it runs
      timer = setTimeout(() => {
        kill(child.pid)
        start(Math.min(delay * 2 ** failures, maxDelay))
      }, beat * missed)
      child.on('exit', () => { if (!current && failures) start(Math.min(delay * 2 ** failures, maxDelay)) })
    }, wait)
  }

  const kill = (id) => { try { if (id) process.kill(id, 'SIGKILL') } catch { /* has ended */ } }

  setInterval(() => {
    if (current && !isResting && ++missedBeats > missed) kill(pid) // closes the connection, which starts it again
  }, beat)

  server.on('error', () => {
    // Another watchdog has it, or one that was killed left the file
    const test = net.connect(socketPath)
    test.on('connect', () => process.exit())
    test.on('error', () => {
      if (process.platform === 'win32') process.exit()
      fs.rmSync(socketPath, { force: true })
      server.listen(socketPath)
    })
  })
  server.on('listening', () => { if (process.platform !== 'win32') fs.chmodSync(socketPath, 0o600) })
  server.listen(socketPath)
  // Nobody came: AVAkiOSC was closed in the meantime
  setTimeout(() => { if (!since) process.exit() }, beat * 4)
}

if (require.main === module && process.env.AVAKIOSC_WATCHDOG) run(JSON.parse(process.env.AVAKIOSC_WATCHDOG))

module.exports = { watch }
