'use strict'

// Projects of Roomwire Studio: a web server with the user interfaces of rooms, which it connects to a Q-SYS Core.
// The Studio may write project.json and rooms/ of the running app, so AVAkiOSC never changes these files. What is entered
// in the WebAdmin only replaces the values that the server reads.
const dgram = require('dgram')
const fs = require('fs')
const http = require('http')
const path = require('path')
const { syncBuiltinESMExports } = require('module')

const ENTRY = 'server/index.js'
const PROJECT = 'project.json'
const INTERVAL = 2000
const AGENT_PORT = 1720
const QRC_PORT = 1710
const TAKEN_WITHIN = 60 * 1000
const TAKEN_TIMES = 4 // a new start of the Core also causes one

const INPUTS = [
  { name: 'ROOMWIRE_CORE_HOST', label: 'Q-SYS Core: IP address', hint: 'Empty = as in Roomwire Studio' },
  {
    name: 'ROOMWIRE_CORE_MODE',
    label: 'Q-SYS Core: connection',
    type: 'select',
    options: { '': 'As in Roomwire Studio', agent: 'Roomwire plugin (UDP)', qrc: 'QRC with a Text Controller (TCP)', sim: 'Simulation, without a Core' }
  },
  { name: 'ROOMWIRE_CORE_UDP_PORT', label: 'Roomwire plugin: UDP port of room 1', type: 'number', min: 1, max: 65535, hint: `Empty = as in Roomwire Studio, usually ${AGENT_PORT}` },
  { name: 'ROOMWIRE_CORE_PORT', label: 'QRC: TCP port', type: 'number', min: 1, max: 65535, hint: `Empty = as in Roomwire Studio, usually ${QRC_PORT}` },
  { name: 'ROOMWIRE_CORE_USER', label: 'QRC: user', hint: 'Only if the Core asks for a login' },
  { name: 'ROOMWIRE_CORE_PIN', label: 'QRC: PIN', type: 'secret' },
  {
    name: 'HOST',
    label: 'Who can open the rooms',
    type: 'select',
    options: { '127.0.0.1': 'Only this kiosk', '': 'Also other panels and Roomwire Studio' },
    default: '127.0.0.1',
    hint: 'Other devices still need to be allowed by the access rules of the rooms'
  }
]
const OUTPUTS = [{ name: 'core', label: 'Q-SYS Core' }, { name: 'rooms', label: 'Rooms' }]
/** Only for its development and tests. */
const UNUSED = ['ROOMWIRE_SERVER_PORT', 'RW_AGENT_TIMING']

const readProject = (dir) => {
  try {
    const project = JSON.parse(fs.readFileSync(path.join(dir, PROJECT), 'utf8').replace(/^\uFEFF/, ''))
    return project && Array.isArray(project.rooms) ? project : null
  } catch { return null }
}

/** The project when the folder has one of Roomwire Studio, otherwise null. */
function findRoomwire (dir) {
  const isServer = fs.existsSync(path.join(dir, ENTRY)) && fs.existsSync(path.join(dir, 'server', 'live.js')) && fs.existsSync(path.join(dir, 'rooms'))
  return isServer ? readProject(dir) : null
}

const titles = new Map() // file → { stamp, title }, because rooms can be large

/** What the WebAdmin shows of a project: { title, rooms: [{ id, title }] }. The Studio may change it at any time. */
function describeProject (dir) {
  const project = readProject(dir)
  if (!project) return { title: '', rooms: [] }
  const rooms = project.rooms.map((id) => {
    const file = path.join(dir, 'rooms', `${id}.json`)
    try {
      const stamp = fs.statSync(file).mtimeMs
      if ((titles.get(file) || {}).stamp !== stamp) titles.set(file, { stamp, title: JSON.parse(fs.readFileSync(file, 'utf8')).title })
      return { id: `${id}`, title: `${titles.get(file).title || id}` }
    } catch { return { id: `${id}`, title: `${id} (not readable)` } }
  })
  return { title: `${project.title || ''}`, rooms }
}

/** What differs from other Node.js projects. manifest: package.json, which may describe inputs of its own */
function describeRoomwire (dir, project, manifest) {
  const has = (...parts) => fs.existsSync(path.join(dir, ...parts))
  const isBuilt = has('ui', '.output', 'public', 'index.html')
  const { inputs = [], outputs = [] } = manifest.brightsign || {}
  const add = (own, list) => [...own, ...list.filter(({ name }) => !own.some((o) => o.name === name))]
  return {
    roomwire: true,
    description: `Roomwire: ${project.title || 'without a title'}`,
    // Finished exports have everything. Without the modules only those of the server are needed, and not the tools to build
    ...(isBuilt && { prebuilt: has('node_modules', 'express') ? 'complete' : 'pages', entry: ENTRY, args: [] }),
    ...(!isBuilt && { prebuilt: '' }),
    port: Number(project.server && project.server.port) || undefined, // the Studio and other panels know it
    unused: UNUSED,
    brightsign: { inputs: add(inputs, INPUTS), outputs: add(outputs, OUTPUTS) }
  }
}

/** The connection of the project with what was entered in the WebAdmin. */
function changeCore (core, env) {
  const changed = { ...core }
  const enter = (key, value) => { if (value) changed[key] = value }
  enter('host', (env.ROOMWIRE_CORE_HOST || '').trim())
  enter('port', Number(env.ROOMWIRE_CORE_PORT))
  enter('udpPort', Number(env.ROOMWIRE_CORE_UDP_PORT))
  enter('user', env.ROOMWIRE_CORE_USER)
  enter('pin', env.ROOMWIRE_CORE_PIN)
  if (env.ROOMWIRE_CORE_MODE === 'sim') changed.host = ''
  else enter('mode', env.ROOMWIRE_CORE_MODE)
  return changed
}

/** Lets the server read the project with the connection from the WebAdmin. Call it before the server starts. */
function connectSettings (dir) {
  const { readFileSync } = fs
  const file = path.join(fs.realpathSync(dir), PROJECT) // the server knows its own folder without symbolic links
  fs.readFileSync = function (name, ...options) {
    const content = readFileSync.call(this, name, ...options)
    if (typeof name !== 'string' || path.resolve(name) !== file) return content
    try {
      const project = JSON.parse(content)
      const text = JSON.stringify({ ...project, core: changeCore(project.core, process.env) })
      return typeof content === 'string' ? text : Buffer.from(text)
    } catch { return content }
  }
  syncBuiltinESMExports()
}

const taken = new Map() // UDP port of a room → times at which the plugin said that it no longer knows this kiosk

/**
 * The plugin only talks to the last device that asked for a room. Two of them take it from each other all the time, and
 * still seem to be connected. Call it before the server starts.
 */
function watchTakeovers () {
  const { createSocket } = dgram
  dgram.createSocket = function (...options) {
    return createSocket.apply(this, options).on('message', (message, { port }) => {
      if (message.length > 200 || !/"t":\s*"who"/.test(message)) return
      taken.set(port, [...(taken.get(port) || []).slice(1 - TAKEN_TIMES), Date.now()])
    })
  }
  syncBuiltinESMExports()
}

const isShared = (port) => {
  const times = taken.get(port) || []
  return times.length === TAKEN_TIMES && Math.abs(Date.now() - times[0]) < TAKEN_WITHIN
}

/** The server only reads the connection when it starts, but the Studio can change it at any time. */
function followProject (dir, startAgain) {
  const read = () => { const project = readProject(dir); return project && JSON.stringify(project.core || {}) }
  const first = read()
  setInterval(() => {
    const core = read()
    if (first && core && core !== first) startAgain()
  }, INTERVAL).unref()
}

function describeStatus ({ mode, up, host, port, error, authError, rooms = [] }, isShared = () => false) {
  if (mode === 'sim') return { core: 'Simulation, no Core is used', rooms: null }
  if (mode === 'qrc') return { core: up ? `Connected to ${host}:${port} (QRC)` : `Not connected to ${host}:${port} (QRC)${authError ? `, login: ${authError}` : ''}`, rooms: null }
  const isConnected = rooms.filter((room) => room.up).length
  const shared = rooms.filter((room) => isShared(room.port)).map((room) => room.id)
  const describe = (room) => {
    if (shared.includes(room.id)) return 'another device takes it again and again'
    if (!room.up) return room.error || `no answer from UDP port ${room.port}`
    return room.missing && room.missing.length ? `connected, but Q-SYS has an old configuration without ${room.missing.join(', ')}` : 'connected'
  }
  return {
    core: error || (shared.length && `Another device is connected to room ${shared.join(', ')} too, and they take it from each other. Stop the project on one of them`) || `${isConnected ? 'Connected' : 'Not connected'} to ${host} (Roomwire plugin), ${isConnected} of ${rooms.length} rooms`,
    rooms: rooms.map((room) => `${room.id}: ${describe(room)}`).join('; ')
  }
}

/** Shows the connection in the WebAdmin. */
function followStatus (getPort) {
  setInterval(() => {
    const port = getPort()
    if (!port) return
    const request = http.get({ host: '127.0.0.1', port, path: '/api/live/status', timeout: INTERVAL }, (response) => {
      let text = ''
      response.setEncoding('utf8').on('error', () => {}).on('data', (part) => { text += part }).on('end', () => {
        try {
          for (const [name, value] of Object.entries(describeStatus(JSON.parse(text), isShared))) process.emit('brightsign-output', name, value)
        } catch { /* a version without it */ }
      })
    })
    request.on('error', () => {}).on('timeout', () => request.destroy())
  }, INTERVAL).unref()
}

module.exports = { findRoomwire, describeProject, describeRoomwire, changeCore, connectSettings, watchTakeovers, followProject, followStatus, describeStatus }
