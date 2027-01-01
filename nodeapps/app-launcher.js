'use strict'

// Starts an uploaded app as the main module and connects it with the WebAdmin:
//   node app-launcher.js <launch.json>
// launch.json: { dir, spec, port, inputsFile, runFile, beat }, with the spec that app-tool.js wrote
// The events 'brightsign-inputs' and 'brightsign-output' are those of BrightSign Pack.
const fs = require('fs')
const http = require('http')
const Module = require('module')
const net = require('net')
const path = require('path')
const { spawn, spawnSync } = require('child_process')

const INPUTS_INTERVAL = 1000
const BEAT_INTERVAL = 10 * 1000
const MAX_OUTPUTS = 50
const MAX_OUTPUT_LENGTH = 2000
const RESTART = 75 // the exit code that asks for a new start

const launch = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'))
const { spec } = launch
// The Debian kiosk has a folder in memory for it, as outputs can change all the time
if (process.env.AVK_BEAT) launch.runFile = process.env.AVK_BEAT.replace(/beat$/, 'run.json')
const run = { pid: process.pid, started_at: Date.now(), listening: [], outputs: {} }
let child = null

function writeRun () {
  try { fs.writeFileSync(launch.runFile, JSON.stringify(run)) } catch (e) { console.error(`[avakiosc] ${e.message}`) }
}

/** Ends the app with everything it started. Its launcher leads the process group (Electron app) or service (systemd). */
function stop (code) {
  if (stop.isRunning) return
  stop.isRunning = true
  if (process.platform === 'win32') {
    if (child) spawnSync('taskkill', ['/T', '/F', '/PID', String(child.pid)], { windowsHide: true })
    return process.exit(code)
  }
  const signalGroup = (signal) => { try { process.kill(-process.pid, signal) } catch { if (child) child.kill(signal) } }
  if (!child) {
    process.on('SIGTERM', () => {}) // the group includes this process, and the signal would replace the exit code
    signalGroup('SIGTERM')
    return process.exit(code)
  }
  // Without this, an app that takes its time to end would stay behind with its port
  child.removeAllListeners('exit')
  child.on('exit', () => process.exit(code))
  signalGroup('SIGTERM')
  setTimeout(() => { signalGroup('SIGKILL'); process.exit(code) }, 3000)
}

/** When AVAkiOSC is gone, nobody would stop the app, and it would keep its port. */
function followParent () {
  if (!process.channel) return
  process.on('disconnect', () => stop(0))
  process.channel.unref()
  if (!launch.beat || spec.useNpm) return // the app is another process
  // AVAkiOSC ends an app that hangs. It only does when it has had a beat
  const send = () => process.send({ avakiosc: 'beat' }, () => {}) // it may be gone just now
  send() // the app may already hang while it starts
  setInterval(send, launch.beat).unref()
}

/** On the Debian kiosk, systemd starts the app. There nodeapps.py ends it when this file stops changing. */
function writeBeats () {
  const file = process.env.AVK_BEAT
  delete process.env.AVK_BEAT
  if (!file || spec.useNpm) return // the app is another process
  let count = 0
  const write = () => { try { fs.writeFileSync(file, `${++count}`) } catch { /* the next one */ } }
  write()
  setInterval(write, BEAT_INTERVAL).unref()
}

/** Keeps the environment the same as the inputs in the WebAdmin. */
function followInputs () {
  const packaged = { __proto__: null, ...process.env } // without a prototype, as an input may be called "constructor"
  let text = ''
  let inputs = {}
  const update = () => {
    let newText = ''
    try { newText = fs.readFileSync(launch.inputsFile, 'utf8') } catch { /* nothing entered */ }
    if (newText === text) return []
    let list
    try { list = newText ? JSON.parse(newText).inputs : [] } catch { return [] }
    const newInputs = { __proto__: null, ...Object.fromEntries(list.map(({ name, value }) => [name, value])) }
    const changed = Object.keys({ ...inputs, ...newInputs }).filter((name) => inputs[name] !== newInputs[name])
    for (const name of changed) {
      const value = newInputs[name] ?? packaged[name]
      if (value === undefined) delete process.env[name]
      else process.env[name] = value
    }
    text = newText
    inputs = newInputs
    return changed
  }
  update()
  setInterval(() => {
    const changed = update()
    if (!changed.length || process.emit('brightsign-inputs', changed)) return
    console.log('[avakiosc] App data changed, starting again')
    stop(RESTART)
  }, INPUTS_INTERVAL).unref()
}

/** process.emit('brightsign-output', name, value) shows a value in the WebAdmin. */
function followOutputs () {
  let timer
  process.on('brightsign-output', (name, value = null) => {
    let text
    try { text = JSON.stringify(value) } catch { /* contains itself */ }
    if (text === undefined) return console.error(`The output "${name}" cannot be shown in the WebAdmin.`)
    const isNew = !Object.hasOwn(run.outputs, name)
    if (text.length > MAX_OUTPUT_LENGTH || (isNew && Object.keys(run.outputs).length >= MAX_OUTPUTS)) {
      return console.error(`The output "${name}" is too long for the WebAdmin, or there are too many.`)
    }
    if (!isNew && JSON.stringify(run.outputs[name]) === text) return // apps may repeat a value for years, and flash memory wears out
    run.outputs[name] = JSON.parse(text)
    timer = timer || setTimeout(() => { timer = undefined; writeRun() }, 1000).unref()
  })
}

/** Finds out on which ports the app really listens, for apps that ignore PORT. */
function followPorts () {
  const { listen } = net.Server.prototype
  const seen = new WeakSet()
  net.Server.prototype.listen = function (...args) {
    if (!seen.has(this)) {
      seen.add(this)
      let port
      this.on('listening', () => {
        port = (this.address() || {}).port
        if (!port) return // a pipe
        run.listening.push({ port, http: this instanceof http.Server })
        writeRun()
      })
      this.on('close', () => {
        run.listening = run.listening.filter((l) => l.port !== port)
        writeRun()
      })
    }
    return listen.apply(this, args)
  }
}

/** For start scripts that are more than "node file.js". Their ports and outputs are not known. */
function startNpm () {
  const { NPM } = require('./app-install.js')
  const env = { ...process.env }
  if (process.platform === 'win32') {
    const file = path.join(__dirname, 'end-with-launcher.js').replaceAll('\\', '/')
    env.NODE_OPTIONS = `${env.NODE_OPTIONS || ''} --require "${file}"`.trim()
    env.AVAKIOSC_LAUNCHER = String(process.pid)
  }
  child = spawn(process.execPath, [NPM, 'start'], { stdio: 'inherit', windowsHide: true, env })
  child.on('error', (e) => { console.error(e.message); process.exit(1) })
  child.on('exit', (code) => process.exit(code ?? 1))
  for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => stop(0))
}

process.chdir(launch.dir)
Object.assign(process.env, spec.defaults, spec.env, { PORT: String(launch.port) })
writeRun()
followParent()
writeBeats()
followInputs()
if (spec.useNpm) {
  startNpm()
} else {
  followOutputs()
  followPorts()
  if (spec.roomwire) {
    const { connectSettings, watchTakeovers, followProject, followStatus } = require('./app-roomwire.js')
    connectSettings(launch.dir)
    watchTakeovers()
    followProject(launch.dir, () => {
      console.log('[avakiosc] Roomwire Studio changed the connection to the Core, starting again')
      stop(RESTART)
    })
    followStatus(() => (run.listening.find((l) => l.http) || {}).port)
  }
  process.argv = [process.argv[0], path.join(launch.dir, spec.entry), ...(spec.args || [])]
  Module.runMain()
}
