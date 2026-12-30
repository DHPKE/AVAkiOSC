'use strict'

// Turns whatever was uploaded into an app folder and a description of it (the "spec").
// Accepts Node-RED flows (.json), scripts (.js), projects and Node-RED user directories (.zip, .tgz, .tar ...),
// projects of Roomwire Studio (.zip), and packages and backups of BrightSign Pack (.zip).
const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')
const { readAppData, linkOpenVariables } = require('./app-data.js')
const { NODE_RED_VERSION, parseFlows, getDeclaredModules, findDashboardPage, createSettings } = require('./app-flows.js')
const { unzip } = require('./unzip.js')
const { isPackedFolder, unpackFolder } = require('./unpack-folder.js')

const ARCHIVE = /\.(tar|tgz|txz|tbz2|tar\.(gz|xz|bz2))$/i
const SCRIPT = /\.[cm]?js$/i
const USER_SETTINGS = 'settings.user.js'

/** Files of BrightSign Pack */
const PACK_LAUNCHER = 'brightsign-start.js'
const PACK_APP = 'app.zip'
const PACK_ZIP = 'brightsign-app.zip'
const PACK_SCRIPT = 'brightsign-app.brs'

const NODE_RED_START = { entry: 'node_modules/node-red/red.js', args: ['--userDir', '.', '--settings', 'settings.js'] }

const exists = (...parts) => fs.existsSync(path.join(...parts))
const readText = (...parts) => { try { return fs.readFileSync(path.join(...parts), 'utf8').replace(/^\uFEFF/, '') } catch { return '' } }

function readJsonFile (...parts) {
  try {
    return JSON.parse(readText(...parts))
  } catch (e) {
    throw new Error(`${path.basename(path.join(...parts))} is not valid JSON: ${e.message}`)
  }
}

function writeManifest (dir, manifest) {
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify(manifest, null, 2) + '\n')
}

/**
 * @param {string} upload    The uploaded file, or a folder with its unpacked content
 * @param {string} fileName  Its original name
 * @param {string} work      An existing folder. The app ends up in work/app
 */
function openSource (upload, fileName, work) {
  const app = path.join(work, 'app')
  const name = path.basename(fileName).replace(ARCHIVE, '').replace(/\.(zip|json|[cm]?js)$/i, '')

  if (/\.json$/i.test(fileName)) {
    const flows = parseFlows(readJsonFile(upload))
    if (!flows) throw new Error('The JSON file does not contain Node-RED flows')
    fs.mkdirSync(app)
    return openFlows(app, 'flows.json', flows, { name, isExport: true })
  }
  if (SCRIPT.test(fileName)) {
    fs.mkdirSync(app)
    fs.copyFileSync(upload, path.join(app, path.basename(fileName)))
    writeManifest(app, { name: 'app', private: true, main: path.basename(fileName) })
    return openNode(app, { name })
  }

  let folder = path.join(work, 'unpacked')
  if (fs.statSync(upload).isDirectory()) {
    folder = upload
  } else {
    fs.mkdirSync(folder)
    if (/\.zip$/i.test(fileName)) unzip(upload, folder)
    else if (isPackedFolder(upload)) unpackFolder(upload, folder)
    else if (ARCHIVE.test(fileName)) untar(upload, folder)
    else throw new Error('Upload a flow file (.json), a script (.js), or a project as .zip, .tgz or .tar')
  }

  const root = findRoot(folder)
  const spec = openPackage(root, app, work, name) || openProject(root, app, name)
  if (folder !== upload) fs.rmSync(folder, { recursive: true, force: true })
  return spec
}

function untar (file, folder) {
  // Windows has its own tar, and Git another one that takes C: for a host
  const tar = process.platform === 'win32' ? path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'tar.exe') : 'tar'
  const { status, error, stderr } = spawnSync(tar, ['-xf', file, '-C', folder], { encoding: 'utf8', windowsHide: true })
  if (error) throw new Error(`Cannot start tar: ${error.message}`)
  if (status !== 0) throw new Error(`Not a readable tar archive: ${stderr.trim().split('\n')[0]}`)
}

/** Archives often have everything in a single folder. */
function findRoot (folder) {
  for (;;) {
    const entries = fs.readdirSync(folder, { withFileTypes: true }).filter((e) => !['__MACOSX', '.DS_Store'].includes(e.name))
    if (entries.length !== 1 || !entries[0].isDirectory()) return folder
    folder = path.join(folder, entries[0].name)
  }
}

// ── Projects ───────────────────────────────────────────────────────────────

/** Whether the folder is an app of its own, whatever else is in it. */
const hasEntry = (dir) => ['package.json', 'index.js', 'server.js', 'app.js'].some((file) => exists(dir, file))

/** Node-RED names the file flows.json, flows_<hostname>.json (old versions) or flow.json (projects). */
function findFlowFile (dir) {
  const names = fs.readdirSync(dir).filter((n) => n.endsWith('.json') && !n.endsWith('_cred.json'))
  const known = ['flows.json', 'flow.json'].filter((n) => names.includes(n))
  const perHost = names.filter((n) => /^flows_.+\.json$/.test(n))
  const others = hasEntry(dir) ? [] : names // an export that was zipped
  for (const group of [known, perHost, others]) {
    const found = group.map((file) => {
      try { return { file, flows: parseFlows(JSON.parse(readText(dir, file))) } } catch { return {} }
    }).filter(({ flows }) => flows)
    if (known !== group && found.length > 1) throw new Error(`Several flow files: ${found.map((f) => f.file).join(', ')}. Rename the right one to flows.json`)
    if (found.length) return found[0]
  }
  return null
}

function openProject (root, app, name) {
  if (exists(root, 'autorun.brs') || exists(root, 'autorun.zip')) {
    throw new Error('This is a BrightScript project for BrightSign players. AVAkiOSC runs Node.js apps and Node-RED flows')
  }
  const flow = findFlowFile(root)
  if (!flow && !hasEntry(root)) throw new Error('Found no package.json, no flow file and no index.js at the top of the archive')
  fs.renameSync(root, app)
  return flow ? openFlows(app, flow.file, flow.flows, { name, isExport: false }) : openNode(app, { name })
}

function openNode (app, { name }) {
  const manifest = exists(app, 'package.json') ? readJsonFile(app, 'package.json') : { name: 'app', private: true }
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) throw new Error('package.json must contain a JSON object')
  if (!exists(app, 'package.json')) writeManifest(app, manifest)
  // An installer of the Debian kiosk from before this file does not bring it with its first update
  const { findRoomwire, describeRoomwire } = exists(__dirname, 'app-roomwire.js') ? require('./app-roomwire.js') : { findRoomwire: () => null }
  const project = findRoomwire(app)
  const { brightsign = manifest.brightsign, ...roomwire } = project ? describeRoomwire(app, project, manifest) : {}
  return {
    kind: 'node',
    ...describePackage(manifest, name),
    prebuilt: exists(app, 'node_modules') ? 'modules' : '',
    env: {},
    page: '/',
    ...roomwire,
    ...readAppData({ dir: app, manifest: { ...manifest, brightsign } })
  }
}

/** Prepares flows the way BrightSign Pack does: the real Node-RED without its editor, all modules in package.json. */
function openFlows (app, flowFile, flows, { name, isExport }) {
  const manifest = exists(app, 'package.json') ? readJsonFile(app, 'package.json') : {}
  const appData = readAppData({ dir: app, manifest, flows, isExport })
  linkOpenVariables(flows, isExport)
  fs.writeFileSync(path.join(app, flowFile), JSON.stringify(flows, null, 2))

  // Modules of another computer are installed again, unless Node-RED itself is there too
  const isComplete = exists(app, 'node_modules/node-red')
  if (!isComplete) fs.rmSync(path.join(app, 'node_modules'), { recursive: true, force: true })
  for (const file of ['.config.nodes.json', '.config.nodes.json.backup']) fs.rmSync(path.join(app, file), { force: true })

  const hasSettings = exists(app, 'settings.js')
  if (hasSettings) fs.renameSync(path.join(app, 'settings.js'), path.join(app, USER_SETTINGS))
  fs.writeFileSync(path.join(app, 'settings.js'), createSettings({ flowFile, userSettings: hasSettings && USER_SETTINGS }))

  const { scripts, ...rest } = manifest // e.g. "build", which is for the computer where the flows are made
  writeManifest(app, {
    name: 'app',
    version: '1.0.0',
    private: true,
    ...rest,
    dependencies: { ...getDeclaredModules(flows), ...manifest.dependencies, 'node-red': NODE_RED_VERSION }
  })
  return {
    kind: 'node-red',
    ...describePackage(manifest, name),
    flowFile,
    prebuilt: isComplete ? 'modules' : '',
    ...NODE_RED_START,
    env: {},
    page: findDashboardPage(flows),
    warning: isExport && !fs.existsSync(path.join(app, flowFile.replace(/\.json$/, '_cred.json'))) && hasCredentialNodes(flows)
      ? 'Flow exports contain no passwords. If nodes need them, upload the Node-RED user folder as a zip'
      : '',
    ...appData
  }
}

/** Only a hint, so the usual nodes with a login are enough. */
const hasCredentialNodes = (flows) => flows.some((n) => n.type === 'mqtt-broker' && !/^(localhost|127\.)/.test(n.broker || ''))

function describePackage (manifest, name) {
  // Every Node-RED folder has the second name, so apps would replace each other
  const isNamed = typeof manifest.name === 'string' && manifest.name && !['app', 'node-red-project'].includes(manifest.name)
  return {
    name: isNamed ? manifest.name : name,
    version: manifest.version,
    description: manifest.description
  }
}

// ── BrightSign Pack ────────────────────────────────────────────────────────

/** Opens a finished package or a backup. Its modules are already there, so it needs no internet. */
function openPackage (root, app, work, name) {
  const script = readText(root, PACK_SCRIPT)
  if (script.includes('isWebsite = true')) {
    throw new Error(`This package only shows a website. Enter its address as Home URL instead: ${readString(script, /displayUrl = /)}`)
  }
  if (exists(root, PACK_ZIP)) {
    const inner = path.join(work, 'package')
    fs.mkdirSync(inner)
    unzip(path.join(root, PACK_ZIP), inner)
    if (script) fs.writeFileSync(path.join(inner, PACK_SCRIPT), script)
    const spec = openPackage(inner, app, work, name)
    fs.rmSync(inner, { recursive: true, force: true })
    return spec
  }
  const launch = readObject(readText(root, PACK_LAUNCHER), 'config')
  if (!launch) return null

  if (exists(root, PACK_APP)) unzip(path.join(root, PACK_APP), app)
  else if (exists(root, 'app')) fs.renameSync(path.join(root, 'app'), app) // before 0.8.14
  else throw new Error('The package is incomplete: app.zip is missing')

  const manifest = exists(app, 'package.json') ? readJsonFile(app, 'package.json') : {}
  const isNodeRed = launch.entry === NODE_RED_START.entry
  const overrides = isNodeRed ? readObject(readText(app, 'settings.js'), 'overrides') : null
  const flowFile = overrides && overrides.flowFile
  const flows = flowFile ? parseFlows(readJsonFile(app, flowFile)) || [] : []
  const { PORT: port, ...env } = launch.env || {}

  // The page is an address on the app itself, or anywhere else
  const displayUrl = readString(script, /displayUrl = /)
  const own = /^http:\/\/localhost:\d+(\/.*)$/.exec(displayUrl)
  const page = own ? own[1] : displayUrl || (isNodeRed ? findDashboardPage(flows) : script ? '' : '/')

  const { inputs, outputs, defaults } = readAppData({ dir: app, manifest, flows, isExport: false, env })
  const packedAs = readString(script, /_app: /).replace(/\.(json|[cm]?js)$/i, '')
  return {
    kind: isNodeRed ? 'node-red' : 'node',
    ...describePackage(manifest, name),
    ...(packedAs && { name: packedAs }),
    flowFile,
    prebuilt: 'complete',
    entry: launch.entry,
    args: launch.args || [],
    env,
    port: Number(port) || undefined,
    page,
    inputs,
    outputs,
    defaults: { ...defaults, ...launch.defaults }
  }
}

/** Reads "const name = { ... };" as BrightSign Pack writes it, without running the file. */
function readObject (source, name) {
  const [, json] = new RegExp(`^const ${name} = (\\{.*?\\}|\\{\\r?\\n.*?\\n\\});\\r?$`, 'ms').exec(source) || []
  return json ? JSON.parse(json) : null
}

/** The value of a string in a BrightScript file. */
function readString (script, start) {
  const [, text = ''] = new RegExp(`${start.source}((?:"(?:[^"]|"")*"|Chr\\(34\\)| \\+ )+)`).exec(script) || []
  return text.replace(/"((?:[^"]|"")*)"|Chr\(34\)| \+ /g, (part, content) => (part === 'Chr(34)' ? '"' : (content || '').replaceAll('""', '"')))
}

/**
 * Describes an app that the Debian kiosk installed before there was a spec. Only reads, and accepts everything,
 * because the app has worked so far. It keeps its old rule for the start (see findStart).
 */
function describeInstalled (app, prebuilt) {
  let manifest = {}
  try { manifest = readJsonFile(app, 'package.json') || {} } catch { /* npm will say so */ }
  let appData = { inputs: [], outputs: [], defaults: {} }
  try { appData = readAppData({ dir: app, manifest }) } catch { /* it did without so far */ }
  return { kind: 'node', ...describePackage(manifest, path.basename(app)), prebuilt, isOld: true, env: {}, page: '/', ...appData }
}

module.exports = { openSource, describeInstalled }
