'use strict'

// Installs uploaded Node.js apps and Node-RED flows, and keeps them running. Has no dependency on Electron.
//
//   <dir>/node/                 Node.js, unless the installer included it
//   <dir>/versions/<id>/        spec.json and app/ of one upload. An update gets a new id, so the old one keeps
//                               running until the new one is installed, and stays when that fails
//   <dir>/state/<name>.json     { current, candidate, port, autostart, page, error, ... }
//   <dir>/state/<name>.*        .inputs.json .run.json .launch.json .log .install.log
const crypto = require('crypto')
const { EventEmitter } = require('events')
const fs = require('fs')
const net = require('net')
const path = require('path')
const { spawn, spawnSync } = require('child_process')
const { findRuntime, installRuntime } = require('./runtime.js')

const FIRST_PORT = 3001
const NAME = /^[a-z0-9][a-z0-9_-]{0,39}$/
const LOG_TAIL = 64 * 1024
const LOG_MAX = 2 * 1024 * 1024
const STABLE_AFTER = 60 * 1000 // a run this long ends a series of crashes
const MAX_DELAY = 60 * 1000
const CRASHES = 3 // so many in a row are shown as crashed
const BEAT = 10 * 1000
const MISSED_BEATS = 12 // so an app that hangs is ended after two minutes
const PORT_GRACE = 30 * 1000 // for an app to open its own port, after others
const RUNTIME_RETRY = 60 * 1000
const RESTART = 75 // exit code of app-launcher.js after a change of the App data

// Node.js outside of Electron cannot read inside app.asar
const TOOLS = path.join(__dirname, '..', '..', 'nodeapps').replace(/app\.asar(?=[\\/])/, 'app.asar.unpacked')
const { describeProject } = require('../../nodeapps/app-roomwire.js')
const { describeData, changeInputs, readSpec, readInputs, writeInputs, writeFile, readJson } = require('../../nodeapps/app-data.js')

const remove = (target) => {
  try {
    fs.rmSync(target, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
  } catch (e) {
    console.warn(`[apps] cannot delete ${target} yet: ${e.message}`) // init() tries again
  }
}

/** Ends a process with everything it started. */
function killTree (child, signal = 'SIGTERM') {
  if (process.platform === 'win32') spawnSync('taskkill', ['/T', '/F', '/PID', String(child.pid)], { windowsHide: true })
  else try { process.kill(-child.pid, signal) } catch { /* already gone */ }
}

class AppManager extends EventEmitter {
  /**
   * Emits 'started' (name) whenever the process of an app starts, and 'port' (old, new) when its page moves. The item
   * of list() has started_at, which changes with every start.
   * @param {{ dir: string, bundledNode?: string, isEnabled: () => boolean, getReservedPorts: () => number[], beat?: number, portGrace?: number }} options
   */
  constructor ({ dir, bundledNode, isEnabled, getReservedPorts, beat = BEAT, portGrace = PORT_GRACE }) {
    super()
    Object.assign(this, { dir, isEnabled, getReservedPorts, beat, portGrace })
    this.versions = path.join(dir, 'versions')
    this.state = path.join(dir, 'state')
    this.nodeDirs = [bundledNode, path.join(dir, 'node')].filter(Boolean)
    this.processes = new Map() // name → { child, startedAt, crashes, timer, isWanted, exit }
    this.installs = new Map() // name → child process
    this.runtime = null
    this.runtimeInstall = null
    this.queue = Promise.resolve() // uploads choose names and ports one after the other
  }

  init () {
    fs.mkdirSync(this.versions, { recursive: true })
    fs.mkdirSync(this.state, { recursive: true })
    for (const file of fs.readdirSync(this.dir)) if (file.startsWith('upload-')) remove(path.join(this.dir, file))
    const used = new Set()
    let isDamaged = false
    for (const name of this.names()) {
      const meta = this.readMeta(name)
      if (meta.installing || (meta.current && meta.newPort)) {
        Object.assign(meta, { installing: false, error: 'The installation was interrupted' })
        if (meta.current) Object.assign(meta, { candidate: null, newPort: undefined, copied: undefined }) // retry() needs them otherwise
        try { this.writeMeta(name, meta) } catch (e) { console.error(`[apps] ${name}: ${e.message}`) } // the disk may be full
      }
      if (!meta.current && !meta.candidate) {
        isDamaged = true
        console.error(`[apps] ${this.file(name, '.json')} is damaged, so unknown versions are kept`)
      }
      used.add(meta.current).add(meta.candidate)
    }
    if (!isDamaged) for (const id of fs.readdirSync(this.versions)) if (!used.has(id)) remove(path.join(this.versions, id))
    this.findRuntime()
  }

  /** A computer that has just started can be too busy to run the Node.js that is there. */
  findRuntime () {
    this.runtime = findRuntime(this.nodeDirs)
    if (this.runtime) return this.startAll()
    if (this.nodeDirs.some((dir) => fs.existsSync(dir))) this.runtimeTimer = setTimeout(() => { if (!this.runtime) this.findRuntime() }, RUNTIME_RETRY)
  }

  // ── State ────────────────────────────────────────────────────────────────

  file (name, ending) { return path.join(this.state, `${name}${ending}`) }

  names () {
    return fs.readdirSync(this.state).filter((f) => f.endsWith('.json')).map((f) => f.slice(0, -5)).filter((n) => NAME.test(n)).sort()
  }

  readMeta (name) { return readJson(this.file(name, '.json'), {}) }

  writeMeta (name, meta) { writeFile(this.file(name, '.json'), JSON.stringify(meta, null, 2)) }

  changeMeta (name, change) {
    const meta = { ...readJson(this.file(name, '.json'), {}, true), ...change }
    this.writeMeta(name, meta)
    return meta
  }

  /** Projects of Roomwire are a part of AVAkiOSC, and do not need the switch for apps. */
  isRoomwire (name) {
    const { current, candidate } = this.readMeta(name)
    return !!this.readSpec(current || candidate).roomwire
  }

  mayRun (name) { return this.isEnabled() || this.isRoomwire(name) }

  readSpec (id) { return id ? readJson(path.join(this.versions, id, 'spec.json'), {}) : {} }

  check (name) {
    if (typeof name !== 'string' || !NAME.test(name) || !fs.existsSync(this.file(name, '.json'))) throw new Error('There is no such app')
    return this.readMeta(name)
  }

  checkReady (name) {
    const meta = this.check(name)
    if (!this.mayRun(name)) throw new Error('Apps are switched off')
    if (!meta.current) throw new Error(meta.installing ? `${name} is still being installed` : `${name} is not installed`)
    if (!this.runtime) throw new Error('Node.js is not installed')
    return meta
  }

  // ── Node.js ──────────────────────────────────────────────────────────────

  downloadRuntime () {
    if (this.runtimeInstall && this.runtimeInstall.isRunning) throw new Error('Node.js is already being installed')
    const install = { isRunning: true, isFailed: false, log: '' }
    this.runtimeInstall = install
    installRuntime(path.join(this.dir, 'node'), { log: (line) => { install.log += `${line}\n` } })
      .then(() => {
        this.runtime = findRuntime(this.nodeDirs)
        if (!this.runtime) throw new Error('The downloaded Node.js does not run on this computer')
        this.startAll()
      })
      .catch((e) => {
        install.isFailed = true
        install.log += `${e.message}${e.cause ? ` (${e.cause.message})` : ''}\n`
      })
      .finally(() => { install.isRunning = false })
  }

  runtimeInfo () {
    const { runtime, runtimeInstall: install } = this
    return {
      installed: !!runtime,
      node_version: runtime && runtime.version,
      npm_version: runtime && runtime.npm,
      installing: !!install && install.isRunning,
      install_failed: !!install && install.isFailed,
      log: install && (install.isRunning || install.isFailed) ? install.log : null
    }
  }

  // ── Upload and install ───────────────────────────────────────────────────

  /** Runs nodeapps/app-tool.js. Rejects with its message for the user. */
  runTool (args, work, { logFile, onStart } = {}) {
    return new Promise((resolve, reject) => {
      const errorFile = path.join(work, 'error.txt')
      fs.rmSync(errorFile, { force: true })
      const output = logFile ? fs.openSync(logFile, 'w') : 'ignore'
      const child = spawn(this.runtime.node, [path.join(TOOLS, 'app-tool.js'), ...args], {
        env: this.createEnv(), stdio: ['ignore', output, output], windowsHide: true, detached: process.platform !== 'win32'
      })
      if (logFile) fs.closeSync(output)
      if (onStart) onStart(child)
      child.on('error', reject)
      child.on('exit', (code) => {
        if (process.platform !== 'win32') killTree(child, 'SIGKILL') // what npm or a build has left behind
        if (code === 0) return resolve()
        let message = 'Stopped'
        try { message = fs.readFileSync(errorFile, 'utf8') } catch { /* was killed */ }
        reject(new Error(message))
      })
    })
  }

  /** Unpacks an uploaded file and starts the installation, which goes on in the background. */
  async upload (file, { fileName, name, port, isRoomwire = false }) {
    if (!isRoomwire && !this.isEnabled()) throw new Error('Apps are switched off')
    if (!this.runtime) throw new Error('Node.js is not installed')
    if (name && !NAME.test(name)) throw new Error('Name: only lowercase letters, digits, - and _ (up to 40 characters)')
    const id = crypto.randomBytes(6).toString('hex')
    const work = path.join(this.versions, id)
    fs.mkdirSync(work)
    try {
      await this.runTool(['open', file, fileName, work], work)
      if (isRoomwire && !this.readSpec(id).roomwire) throw new Error('This is not a project of Roomwire Studio. Download the package for the web server there')
      const result = this.queue.then(() => this.accept(id, name, port))
      this.queue = result.catch(() => {})
      return await result
    } catch (e) {
      remove(work)
      throw e
    }
  }

  /** Makes an unpacked upload the candidate of its app. */
  async accept (id, name, port) {
    const spec = this.readSpec(id)
    name = name || toName(spec.name)
    const isKnown = fs.existsSync(this.file(name, '.json'))
    const meta = isKnown ? this.readMeta(name) : { autostart: true }
    if (meta.installing) throw new Error(`${name} is still being installed`)
    const newPort = await this.pickPort(name, port, meta.port, spec.port)
    const old = meta.candidate
    this.writeMeta(name, { ...meta, port: meta.current ? meta.port : newPort, newPort, candidate: id, copied: undefined, error: null, uploaded: new Date().toISOString() })
    if (old) remove(path.join(this.versions, old))
    this.install(name)
    return { name, port: newPort, replaced: !!meta.current }
  }

  async pickPort (name, wanted, current, packaged) {
    // Also the ports on which apps that ignore PORT really listen, also while they do not run
    const used = this.names().filter((n) => n !== name).flatMap((n) => { const m = this.readMeta(n); return [m.port, m.newPort, m.pagePort] })
    const isTaken = (port) => used.includes(port) || this.getReservedPorts().includes(port)
    if (wanted) {
      if (!Number.isInteger(wanted) || wanted < 1024 || wanted > 65535) throw new Error('The port must be between 1024 and 65535')
      if (isTaken(wanted)) throw new Error(`Port ${wanted} is used by another app or by AVAkiOSC`)
      return wanted
    }
    if (current && !isTaken(current)) return current
    if (packaged >= 1024 && !isTaken(packaged) && await isFree(packaged)) return packaged
    let port = FIRST_PORT
    while (isTaken(port) || !await isFree(port)) port++
    return port
  }

  /** Installs the candidate. The version in use only makes room when that has worked. */
  install (name) {
    const { candidate } = this.changeMeta(name, { installing: true, error: null })
    const work = path.join(this.versions, candidate)
    this.runTool(['install', work], work, { logFile: this.file(name, '.install.log'), onStart: (child) => this.installs.set(name, child) })
      .then(() => this.useCandidate(name, candidate))
      .catch((e) => this.installFailed(name, work, e))
      .catch((e) => console.error(`[apps] ${name}: ${e.message}`))
      .finally(() => this.installs.delete(name))
  }

  installFailed (name, work, error) {
    if (!fs.existsSync(this.file(name, '.json'))) return remove(work) // deleted meanwhile
    const { current, candidate } = readJson(this.file(name, '.json'), {}, true) // not {} while it is locked
    // Deleted and uploaded again while it was copied: the error is not about the new upload, which may be in use already
    const id = path.basename(work)
    if (candidate !== id) {
      if (current !== id) remove(work)
      return
    }
    if (!current) return this.changeMeta(name, { installing: false, error: error.message })
    remove(work) // first, because the disk may be full
    this.changeMeta(name, { installing: false, candidate: null, newPort: undefined, copied: undefined, error: `Update failed: ${error.message}. The previous version stays` })
  }

  /** Replaces the version in use by the installed candidate. Only throws an error while the old one is still in use. */
  async useCandidate (name, candidate) {
    if (!fs.existsSync(this.file(name, '.json'))) return // deleted meanwhile
    const { current, port, newPort, autostart, copied } = this.readMeta(name)
    const wasWanted = this.isWanted(name)
    await this.stop(name)
    if (!fs.existsSync(this.file(name, '.json'))) return // deleted while it stopped
    const startAgain = () => { if (this.mayRun(name) && (current ? wasWanted : autostart)) this.start(name) }
    try {
      if (copied) this.carryOver(current, candidate, copied)
      this.changeMeta(name, { installing: false, current: candidate, candidate: null, port: newPort, newPort: undefined, copied: undefined, error: null })
    } catch (e) {
      if (current) startAgain()
      throw e
    }
    if (current) remove(path.join(this.versions, current))
    try {
      startAgain()
      if (current && port !== newPort) this.emit('port', port, newPort)
    } catch (e) {
      this.log(name, `${e.message}\n`)
    }
  }

  /**
   * Installs an app again, also called retry. A version that works is copied and stays until that has worked, so
   * without internet it is still there.
   */
  reinstall (name) {
    const meta = this.check(name)
    if (!this.mayRun(name)) throw new Error('Apps are switched off')
    if (!this.runtime) throw new Error('Node.js is not installed')
    if (meta.installing) throw new Error(`${name} is still being installed`)
    if (!meta.current) {
      if (!meta.candidate) throw new Error('There is nothing to install. Upload the app again')
      return this.install(name)
    }
    const id = crypto.randomBytes(6).toString('hex')
    const copied = Date.now()
    this.changeMeta(name, { installing: true, candidate: id, newPort: meta.port, copied, error: null })
    const work = path.join(this.versions, id)
    this.copyVersion(meta.current, id)
      .then(() => {
        const now = fs.existsSync(this.file(name, '.json')) && this.readMeta(name)
        if (now && now.candidate === id) this.install(name)
        else remove(work) // deleted meanwhile
      })
      .catch((e) => this.installFailed(name, work, e))
      .catch((e) => console.error(`[apps] ${name}: ${e.message}`))
  }

  retry (name) { return this.reinstall(name) }

  /** A version without the modules that npm gets again. */
  async copyVersion (from, to) {
    const source = path.join(this.versions, from)
    const { warning, ...spec } = this.readSpec(from) // the installation finds it again if it still applies
    const app = path.join(source, 'app')
    const target = path.join(this.versions, to, 'app')
    const modules = spec.prebuilt ? null : path.join(app, 'node_modules')
    const links = []
    const filter = async (file) => {
      if (file === modules) return false
      if (process.platform !== 'win32' || !(await fs.promises.lstat(file)).isSymbolicLink()) return true
      links.push(file)
      return false
    }
    await fs.promises.cp(app, target, { recursive: true, verbatimSymlinks: true, filter })
    for (const link of links) await copyLink(link, app, target)
    writeFile(path.join(this.versions, to, 'spec.json'), JSON.stringify(spec, null, 2))
  }

  /** Files that the app has written while it was installed again, such as what the Studio changes in a project. */
  carryOver (from, to, since, folder = '') {
    const source = path.join(this.versions, from, 'app', folder)
    for (const entry of fs.readdirSync(source, { withFileTypes: true })) {
      const file = path.join(folder, entry.name)
      if (file === 'node_modules') continue
      if (entry.isDirectory()) this.carryOver(from, to, since, file)
      else if (entry.isFile() && fs.statSync(path.join(source, entry.name)).mtimeMs >= since) {
        const target = path.join(this.versions, to, 'app', file)
        fs.mkdirSync(path.dirname(target), { recursive: true })
        fs.copyFileSync(path.join(source, entry.name), target)
      }
    }
  }

  async delete (name) {
    const { current, candidate } = this.check(name)
    for (const file of ['.json', '.inputs.json']) fs.rmSync(this.file(name, file), { force: true })
    if (this.installs.has(name)) {
      const child = this.installs.get(name)
      if (child.exitCode === null && child.signalCode === null) {
        const isGone = new Promise((resolve) => child.once('exit', resolve))
        killTree(child)
        await isGone
      }
    }
    await this.stop(name)
    this.processes.delete(name)
    for (const id of [current, candidate]) if (id) remove(path.join(this.versions, id))
    for (const file of ['.run.json', '.launch.json', '.log', '.log.1', '.install.log']) remove(this.file(name, file))
  }

  // ── Processes ────────────────────────────────────────────────────────────

  /** The environment of this process without what only concerns Electron. */
  createEnv () {
    const env = { ...process.env }
    for (const key of Object.keys(env)) if (/^(ELECTRON_|NODE_OPTIONS$|NODE_ENV$|APPIMAGE$|APPDIR$)/.test(key)) delete env[key]
    const key = Object.keys(env).find((k) => k.toUpperCase() === 'PATH') || 'PATH'
    env[key] = [path.dirname(this.runtime.node), env[key]].filter(Boolean).join(path.delimiter)
    return env
  }

  isWanted (name) {
    const { isWanted, startsAgain } = this.processes.get(name) || {}
    return !!(isWanted || startsAgain)
  }

  start (name) {
    this.checkReady(name)
    const process_ = this.processes.get(name)
    if (process_ && process_.child) {
      if (!process_.isWanted) process_.startsAgain = true // as soon as it has stopped
      return
    }
    if (process_) clearTimeout(process_.timer)
    this.processes.set(name, { crashes: 0, isWanted: true })
    this.spawn(name)
  }

  spawn (name) {
    const entry = this.processes.get(name)
    entry.startedAt = Date.now()
    let child
    try {
      child = this.launch(name)
    } catch (e) { // for example a full disk, which may have room again later
      this.log(name, `${e.message}\n`)
      this.onEnded(name, entry, -1)
      return
    }
    entry.child = child
    this.endWhenHung(name, child)
    entry.gone = new Promise((resolve) => {
      const finish = (code, signal) => {
        if (entry.child !== child) return
        child.stdout?.destroy()
        child.stderr?.destroy()
        entry.child = null
        resolve()
        this.onEnded(name, entry, code, signal)
      }
      child.on('error', (e) => { this.log(name, `${e.message}\n`); if (!child.pid) finish(-1) })
      child.on('exit', (code, signal) => {
        if (process.platform !== 'win32') killTree(child, 'SIGKILL') // what the app has left behind
        child.once('close', () => finish(code, signal))
        setTimeout(() => finish(code, signal), 500) // another process may still have its output open
      })
    })
    this.log(name, `── ${timestamp()} started ──\n`)
    // There are none when too many files are open. The error follows
    child.stdout?.on('data', (chunk) => this.log(name, chunk))
    child.stderr?.on('data', (chunk) => this.log(name, chunk))
    this.emit('started', name)
  }

  /** Starts the launcher with the app. */
  launch (name) {
    const { current, port } = this.readMeta(name)
    const work = path.join(this.versions, current)
    const launch = { dir: path.join(work, 'app'), spec: this.readSpec(current), port, inputsFile: this.file(name, '.inputs.json'), runFile: this.file(name, '.run.json'), beat: this.beat }
    fs.writeFileSync(this.file(name, '.launch.json'), JSON.stringify(launch), { mode: 0o600 })
    fs.rmSync(launch.runFile, { force: true })

    return spawn(this.runtime.node, [path.join(TOOLS, 'app-launcher.js'), this.file(name, '.launch.json')], {
      cwd: launch.dir,
      env: { ...this.createEnv(), NODE_ENV: 'production' },
      stdio: ['ignore', 'pipe', 'pipe', 'ipc'], // the launcher ends when the last one closes
      windowsHide: true,
      // On Linux and macOS, a group of its own for killTree(). On Windows, processes that are not detached end with
      // AVAkiOSC at once, and the launcher could not stop what npm has started
      detached: process.platform !== 'win32' || !!launch.spec.useNpm
    })
  }

  /** The launcher sends beats from inside the app. Those of start scripts do not. */
  endWhenHung (name, child) {
    let missed = -1 // until the first one
    child.on('message', (message) => { if (message && message.avakiosc === 'beat') missed = 0 })
    const timer = setInterval(() => {
      if (missed < 0 || ++missed <= MISSED_BEATS) return
      clearInterval(timer)
      this.log(name, '── does not respond ──\n')
      killTree(child, 'SIGKILL')
    }, this.beat)
    child.on('exit', () => clearInterval(timer))
    child.on('error', () => { if (!child.pid) clearInterval(timer) })
  }

  onEnded (name, entry, code, signal) {
    if (!entry.isWanted) {
      if (!entry.startsAgain) return
      try { this.start(name) } catch (e) { this.log(name, `${e.message}\n`) }
      return
    }
    const duration = Date.now() - entry.startedAt
    const isRequested = code === RESTART && duration > 1000 // the launcher never asks earlier, but an app may use the code too
    if (!isRequested) {
      if (duration > STABLE_AFTER) entry.crashes = 0
      entry.crashes++
    }
    const delay = isRequested ? 0 : Math.min(1000 * 2 ** entry.crashes, MAX_DELAY)
    entry.isListening = undefined
    this.log(name, `── ${timestamp()} ended (${signal || `exit ${code}`}), starts again in ${delay / 1000} s ──\n`)
    entry.timer = setTimeout(() => {
      try { this.spawn(name) } catch (e) { this.log(name, `${e.message}\n`) }
    }, delay)
  }

  async stop (name) {
    const entry = this.processes.get(name)
    if (!entry) return
    entry.isWanted = false
    entry.startsAgain = false
    clearTimeout(entry.timer)
    if (!entry.child) return
    const { child } = entry
    killTree(child)
    const timer = setTimeout(() => killTree(child, 'SIGKILL'), 4000)
    await Promise.race([entry.gone, new Promise((resolve) => setTimeout(resolve, 8000))])
    clearTimeout(timer)
  }

  async restart (name) {
    this.checkReady(name)
    await this.stop(name)
    this.start(name)
  }

  /** Ends everything, so that the ports are free for the next start of AVAkiOSC. */
  async close () {
    clearTimeout(this.runtimeTimer)
    for (const child of this.installs.values()) killTree(child)
    await Promise.all([...this.processes.keys()].map((name) => this.stop(name)))
  }

  setEnabled (isEnabled) {
    if (!isEnabled) return Promise.all([...this.processes.keys()].filter((name) => !this.isRoomwire(name)).map((name) => this.stop(name)))
    this.startAll()
  }

  /** Starts what is allowed to run and starts by itself. */
  startAll () {
    if (!this.runtime) return
    for (const name of this.names()) {
      try {
        if (!this.mayRun(name)) continue
        const { current, autostart } = this.readMeta(name)
        if (current && autostart) this.start(name)
      } catch (e) { // the others start nevertheless
        this.log(name, `${e.message}\n`)
      }
    }
  }

  setAutostart (name, isOn) {
    this.check(name)
    this.changeMeta(name, { autostart: !!isOn })
  }

  // ── Pages ────────────────────────────────────────────────────────────────

  /** The page to show: a path on the app or an address. Empty for the one that was found. */
  setPage (name, page) {
    this.check(name)
    const text = String(page || '').trim()
    if (text && !text.startsWith('/') && !/^https?:\/\/[^/]/.test(text)) throw new Error('The page has to start with / or http://')
    this.changeMeta(name, { page: text || undefined })
  }

  /** The address of the page, null when the app has none. */
  getUrl (name) {
    const meta = this.readMeta(name)
    const page = meta.page || this.readSpec(meta.current).page
    if (!page) return null
    return page.startsWith('/') ? `http://localhost:${this.getPagePort(name, meta)}${page}` : page
  }

  /** Usually the port that the app was given. Some ignore it, and are then remembered with their own. */
  getPagePort (name, meta) {
    const ports = (readJson(this.file(name, '.run.json'), {}).listening || []).filter((l) => l.http).map((l) => l.port)
    if (!ports.length) return meta.pagePort || meta.port
    const { startedAt } = this.processes.get(name) || {}
    if (!ports.includes(meta.port) && Date.now() - startedAt < this.portGrace) return meta.pagePort || meta.port
    const port = ports.includes(meta.port) ? meta.port : ports[0]
    const pagePort = port === meta.port ? undefined : port
    if (pagePort !== meta.pagePort) {
      this.changeMeta(name, { pagePort })
      this.emit('port', meta.pagePort || meta.port, port)
    }
    return port
  }

  /** The app that an address belongs to, or null. */
  find (url) {
    let parsed
    try { parsed = new URL(url) } catch { return null }
    if (parsed.protocol !== 'http:' || !['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname)) return null
    const port = Number(parsed.port)
    return this.names().find((name) => {
      const meta = this.readMeta(name)
      return meta.port === port || meta.pagePort === port
    }) || null
  }

  // ── What the WebAdmin shows ──────────────────────────────────────────────

  getState (name) {
    const { child, crashes = 0, isWanted, startsAgain, startedAt } = this.processes.get(name) || {}
    if (!isWanted) return startsAgain ? 'activating' : 'inactive'
    const isStable = child && Date.now() - startedAt > 10000
    if (crashes >= CRASHES && !isStable) return 'failed'
    if (child) return 'active'
    return crashes ? 'restarting' : 'activating'
  }

  /** The port of an app that runs: true when it listens there. */
  isListening (name, meta, state) {
    const entry = this.processes.get(name)
    if (state !== 'active' || !meta.port) return null
    const { listening = [] } = readJson(this.file(name, '.run.json'), {})
    if (listening.some((l) => l.port === meta.port)) return true
    if (Date.now() - entry.startedAt < this.portGrace) return null // still starting
    // The launcher does not see the ports of other processes, such as of a start script, so ask the port itself.
    // The answer is there for the next list()
    const socket = net.connect({ port: meta.port, host: 'localhost' })
    socket.on('connect', () => { entry.isListening = true; socket.destroy() })
    socket.on('error', () => { entry.isListening = false })
    return entry.isListening ?? null
  }

  list () {
    return this.names().map((name) => {
      const meta = this.readMeta(name)
      const version = meta.current || meta.candidate
      const spec = this.readSpec(version)
      const url = this.getUrl(name) // may find out the port
      const { pagePort } = this.readMeta(name)
      const state = this.getState(name)
      const listening = pagePort ? false : this.isListening(name, meta, state)
      const roomwire = spec.roomwire && this.describeRooms(name, meta)
      const note = pagePort
        ? `The app ignores PORT=${meta.port} and listens on ${pagePort}.`
        : listening === false && `Nothing listens on port ${meta.port} (the app should use process.env.PORT).`
      const { child, startedAt } = this.processes.get(name) || {}
      return {
        name,
        title: (roomwire && roomwire.title) || name,
        kind: spec.kind,
        // all keys always, as on the Linux kiosk
        roomwire: roomwire || null,
        package: readJson(path.join(this.versions, `${version}`, 'app', 'package.json'), {}).name ?? null,
        version: spec.version ?? null,
        description: spec.description ?? null,
        port: meta.port,
        page: meta.page || spec.page || '',
        autostart: meta.autostart !== false,
        status: meta.installing ? 'installing' : meta.current ? 'ready' : 'failed',
        error: meta.error,
        state,
        started_at: child ? startedAt : null,
        listening,
        note: [spec.warning, note].filter(Boolean).join(' ') || null,
        url: meta.current ? url : null
      }
    })
  }

  /** Title and rooms of a project of Roomwire, and the state of its connection to the Core. */
  describeRooms (name, { current, candidate }) {
    const isRunning = !!(this.processes.get(name) || {}).child
    const { core } = (isRunning && readJson(this.file(name, '.run.json'), {}).outputs) || {}
    return { ...describeProject(path.join(this.versions, `${current || candidate}`, 'app')), core }
  }

  getData (name) {
    const meta = this.check(name)
    const version = meta.current || meta.candidate
    const dir = path.join(this.versions, `${version}`)
    // Not while the installation writes the same file
    const spec = version ? readSpec(path.join(dir, 'spec.json'), !meta.installing && path.join(dir, 'app')) : {}
    const isRunning = !!(this.processes.get(name) || {}).child
    const run = isRunning ? readJson(this.file(name, '.run.json'), {}) : {}
    return { ...describeData(spec, readInputs(this.file(name, '.inputs.json')), run), page: meta.page || '', found_page: spec.page || '' }
  }

  /** The app notices the change itself. */
  setInputs (name, changes) {
    this.check(name)
    const file = this.file(name, '.inputs.json')
    writeInputs(file, changeInputs(readInputs(file, true), changes))
  }

  getLog (name) {
    this.check(name)
    const log = this.file(name, '.log')
    // Right after the log was moved aside, what explains a crash is in the old one
    const older = readTail(`${log}.1`, Math.max(LOG_TAIL - sizeOf(log), 0))
    const parts = [['install', readTail(this.file(name, '.install.log'), LOG_TAIL / 4)], ['app', older + readTail(log)]]
    return parts.filter(([, text]) => text).map(([title, text]) => `──── ${title} ────\n${text}`).join('\n') || '(no output yet)'
  }

  log (name, content) {
    if (!fs.existsSync(this.file(name, '.json'))) return // deleted
    const file = this.file(name, '.log')
    try {
      fs.appendFileSync(file, content)
      if (fs.statSync(file).size > LOG_MAX) fs.renameSync(file, `${file}.1`)
    } catch (e) {
      console.error(`[apps] ${name}: ${e.message}`)
    }
  }
}

/** The same as the Debian kiosk writes into the logs. */
function timestamp (date = new Date()) {
  const two = (number) => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())} ${two(date.getHours())}:${two(date.getMinutes())}:${two(date.getSeconds())}`
}

function toName (text) {
  return String(text || '').split('/').pop().toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+/, '').slice(0, 40).replace(/[-_]+$/, '') || 'app'
}

async function isFree (port) {
  // Windows lets a program listen on all addresses while another one has the port on 0.0.0.0 or 127.0.0.1, and that one
  // gets the requests
  for (const host of ['127.0.0.1', '0.0.0.0', undefined]) {
    const isHostFree = await new Promise((resolve) => {
      const server = net.createServer()
      server.once('error', () => resolve(false))
      server.listen(port, host, () => server.close(() => resolve(true)))
    })
    if (!isHostFree) return false
  }
  return true
}

/**
 * A link of a Windows app, such as of a workspace. Only junctions can be made without extra rights. One into the app
 * has to lead into the copy, because the old version is removed.
 */
async function copyLink (link, app, target) {
  const copy = path.join(target, path.relative(app, link))
  const isFolder = await fs.promises.stat(link).then((stats) => stats.isDirectory(), () => null)
  if (isFolder === null) return // leads nowhere
  if (!isFolder) return fs.promises.copyFile(link, copy)
  const end = path.resolve(path.dirname(link), await fs.promises.readlink(link))
  const inside = path.relative(app, end)
  const isOutside = inside.split(path.sep)[0] === '..' || path.isAbsolute(inside)
  await fs.promises.symlink(isOutside ? end : path.join(target, inside), copy, 'junction')
}

function sizeOf (file) {
  try { return fs.statSync(file).size } catch { return 0 }
}

function readTail (file, length = LOG_TAIL) {
  let handle
  try {
    handle = fs.openSync(file, 'r')
    const { size } = fs.fstatSync(handle)
    const buffer = Buffer.alloc(Math.min(size, length))
    fs.readSync(handle, buffer, 0, buffer.length, size - buffer.length)
    return buffer.toString('utf8')
  } catch {
    return ''
  } finally {
    if (handle !== undefined) fs.closeSync(handle)
  }
}

module.exports = { AppManager }
