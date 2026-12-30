'use strict'

// App data: values that an app asks for (inputs) and shows (outputs) in the WebAdmin.
// Works with the "brightsign" part of package.json, so apps for BrightSign Pack run unchanged.
// As a command, for the Debian WebAdmin:
//   node app-data.js get <spec.json> <inputs.json> <run.json> [<app>]  prints the data
//   node app-data.js set <spec.json> <inputs.json> < changes.json      saves changes
const fs = require('fs')
const path = require('path')
const { parseEnv } = require('util')

const TYPES = ['text', 'secret', 'location', 'number', 'select']
const ATTRIBUTES = ['placeholder', 'pattern', 'title', 'min', 'max', 'step', 'required']
const NAME = /^[A-Za-z_][A-Za-z0-9_]{0,59}$/
const RESERVED_NAMES = ['PORT', 'PATH', 'HOME', 'NODE_PATH', 'NODE_OPTIONS']
const SECRET_NAME = /TOKEN|SECRET|PASS|KEY|CREDENTIAL/i
const MAX_LENGTH = 64 * 1024
/** Set by the system or by tools: nothing that somebody would enter for an app. */
const SYSTEM_NAME = /^(NODE_|NPM_|NR_|XDG_|LC_|AVAKIOSC|DBUS_|SYSTEMD_|(CI|DEBUG|USER|USERNAME|LOGNAME|HOSTNAME|COMPUTERNAME|USERPROFILE|APPDATA|LOCALAPPDATA|PROGRAMDATA|SYSTEMROOT|WINDIR|COMSPEC|TEMP|TMP|TMPDIR|PWD|INIT_CWD|SHELL|TERM|LANG|DISPLAY|WAYLAND_DISPLAY|NO_COLOR|FORCE_COLOR|BABEL_ENV|JEST_WORKER_ID)$)/i
const CODE_FILE = /\.([cm]?[jt]s)$/
const NOT_THE_APP = new Set(['node_modules', 'test', 'tests', '__tests__', 'coverage'])
const MAX_FILES = 1000
const MAX_FILE_SIZE = 1024 * 1024

const isUsable = (name) => typeof name === 'string' && NAME.test(name) && !RESERVED_NAMES.includes(name.toUpperCase())
const describe = (name) => ({ name, label: name, type: SECRET_NAME.test(name) ? 'secret' : 'text' })

/** What the package offers: { inputs, outputs, defaults }. The values of secrets are left out. */
function readAppData ({ dir, manifest = {}, flows = [], isExport = false, env = {} }) {
  const { inputs = [], outputs = [] } = manifest.brightsign || {}
  if (!Array.isArray(inputs) || !Array.isArray(outputs)) throw new Error('"inputs" and "outputs" of "brightsign" in package.json have to be lists')

  const described = inputs.map(checkInput)
  const names = new Set(described.map(({ name }) => name))
  if (names.size < described.length) throw new Error('An input of "brightsign" in package.json is there twice')
  const open = findOpenVariables(flows, isExport).map(({ name }) => name)
  const others = [...new Set([...open, ...Object.keys(env)])].filter((name) => isUsable(name) && !names.has(name))

  let file = {}
  try { file = parseEnv(fs.readFileSync(path.join(dir, '.env'), 'utf8')) } catch { /* has none */ }
  const packaged = { ...file, ...env }
  const defaults = {}
  const all = [...described, ...others.map(describe)].map(({ default: standard, ...input }) => {
    const { name, type } = input
    const isPackaged = Object.hasOwn(packaged, name)
    if (standard !== undefined && !isPackaged) defaults[name] = `${standard}`
    const value = `${(isPackaged ? packaged[name] : standard) ?? ''}`
    return { ...input, value: type === 'secret' ? '' : value, is_set: value !== '' }
  })
  return { inputs: all, outputs: outputs.map(checkOutput), defaults }
}

function checkInput (input) {
  const { name, label = name, type = 'text', hint, options, default: standard } = input || {}
  const refuse = (reason) => { throw new Error(`The input "${name}" in package.json ${reason}`) }
  if (!NAME.test(name)) refuse('needs a name such as MY_INPUT')
  if (!isUsable(name)) refuse('has a name that AVAkiOSC uses itself')
  if (!TYPES.includes(type)) refuse(`has to be of the type ${TYPES.join(', ')}`)
  if (type === 'select' && !Object.keys(options || {}).length) refuse('needs options, such as { "en": "English" }')
  const attributes = Object.fromEntries(ATTRIBUTES.filter((key) => key in input).map((key) => [key, input[key]]))
  return { name, label, type, hint, options: type === 'select' ? options : undefined, attributes, default: standard }
}

function checkOutput ({ name, label = name }) {
  if (!name) throw new Error('Every output in package.json needs a name')
  return { name, label }
}

/** The variables of flow tabs that were left empty, or were handed over by linkOpenVariables(). */
function findOpenVariables (flows, isExport) {
  return flows
    .filter(({ type }) => type === 'tab')
    .flatMap(({ env = [] }) => env)
    .filter(({ name, type = 'str', value = '' }) => {
      if (!isUsable(name)) return false
      if (type === 'env') return value === name
      if (type === 'cred') return isExport // An export never has its value
      return value === ''
    })
}

/** Lets the open variables of flow tabs take the value of the environment variable of the same name. */
function linkOpenVariables (flows, isExport) {
  for (const variable of findOpenVariables(flows, isExport)) Object.assign(variable, { type: 'env', value: variable.name })
}

// ── Variables that an app uses without describing them ─────────────────────

/** The names that JavaScript reads from process.env. An assignment alone is not a use. */
function findInCode (source) {
  const code = source.replace(/^\s*(\/\/|\*|\/\*).*$/gm, '')
  const names = [...code.matchAll(/\bprocess\.env(?:\.|\?\.|\[\s*(['"`]))([A-Za-z_]\w*)(?:\1\s*\])?(?!\w|\s*=(?!=))/g)].map((match) => match[2])
  for (const [, list] of code.matchAll(/\{([^{}]*)\}\s*=\s*process\.env\b(?!\s*[.[])/g)) {
    names.push(...list.split(',').map((part) => part.trim().split(/[\s:=]/)[0]))
  }
  return names
}

/** env.get('NAME') in function nodes, $env('NAME') in JSONata. */
const findInFunction = (source) => [...source.matchAll(/(?:\benv\.get|\$env)\(\s*(['"`])(?:\$parent\.)*([A-Za-z_]\w*)\1/g)].map((match) => match[2])

/** Fields such as payloadType: 'env' say that the field payload has the name of a variable. */
const TYPED_FIELDS = { type: 'value', vt: 'v', tot: 'to', fromt: 'from', pt: 'p' }

function findInFlows (flows) {
  const names = []
  const own = new Set() // have their value in the flow, or get it from there
  const visit = (value) => {
    if (typeof value === 'string') {
      const [, name] = /^\$\{(\w+)\}$/.exec(value) || [] // Node-RED only replaces it when it is the whole field
      if (name) names.push(name)
      names.push(...findInFunction(value))
    } else if (value && typeof value === 'object') {
      for (const [key, content] of Object.entries(value)) {
        if (content === 'env') {
          const text = value[TYPED_FIELDS[key] || key.replace(/Type$/, '')]
          if (typeof text === 'string') names.push(...(text.includes('${') ? [...text.matchAll(/\$\{(\w+)\}/g)].map((match) => match[1]) : [text]))
        }
        visit(content)
      }
    }
  }
  for (const node of flows) {
    for (const { name, type, value } of Array.isArray(node.env) ? node.env : []) if (type !== 'env' || value !== name) own.add(name)
    visit(node)
  }
  return names.filter((name) => !own.has(name))
}

function listCode (dir, files = []) {
  let entries = []
  try { entries = fs.readdirSync(dir, { withFileTypes: true }) } catch { /* not readable */ }
  for (const entry of entries) {
    if (files.length >= MAX_FILES) break
    const file = path.join(dir, entry.name)
    if (entry.isDirectory() && !entry.name.startsWith('.') && !NOT_THE_APP.has(entry.name)) listCode(file, files)
    else if (entry.isFile() && CODE_FILE.test(entry.name) && fs.statSync(file).size <= MAX_FILE_SIZE) files.push(file)
  }
  return files
}

/** Describes the variables that the app uses, but does not ask for. Only reads the app. */
function findUsed (dir, { flowFile, inputs = [], unused = [] }) {
  const read = (file) => { try { return fs.readFileSync(path.join(dir, file), 'utf8') } catch { return '' } }
  const readEnv = (file) => { try { return parseEnv(read(file)) } catch { return {} } }
  const names = [...Object.keys(readEnv('.env.example')), ...Object.keys(readEnv('.env'))]
  if (flowFile) {
    const content = readJson(path.join(dir, flowFile), [])
    names.push(...findInFlows((Array.isArray(content) ? content : content.flows) || []))
  }
  for (const file of listCode(dir)) names.push(...findInCode(fs.readFileSync(file, 'utf8')))

  const known = new Set([...inputs.map(({ name }) => name), ...unused])
  const file = readEnv('.env')
  return [...new Set(names)].filter((name) => isUsable(name) && !SYSTEM_NAME.test(name) && !known.has(name)).sort().map((name) => {
    const input = describe(name)
    const value = Object.hasOwn(file, name) ? file[name] : ''
    return { ...input, hint: value ? 'From the .env file of the app' : 'The app uses it. Empty = its own default', value: input.type === 'secret' ? '' : value, is_set: value !== '', is_found: true }
  })
}

/** Reads the description of an installed app. Those from earlier versions do not have the used variables yet. */
function readSpec (file, dir) {
  const spec = readJson(file, {})
  if (spec.used || !dir || !fs.existsSync(dir)) return spec
  spec.used = findUsed(dir, spec)
  try {
    fs.writeFileSync(`${file}.tmp`, JSON.stringify(spec, null, 2))
    fs.renameSync(`${file}.tmp`, file)
  } catch { /* looks again next time */ }
  return spec
}

/** What the WebAdmin shows. saved: what was entered, [{ name, value, type? }]. run: written by the launcher. */
function describeData (spec, saved = [], run = {}) {
  const entered = new Map(saved.map((i) => [i.name, i]))
  const described = [...(spec.inputs || []), ...(spec.used || [])]
  const known = new Set(described.map(({ name }) => name))
  const inputs = [
    ...described,
    ...saved.filter(({ name }) => !known.has(name)).map((i) => ({ ...describe(i.name), type: i.type || describe(i.name).type, is_extra: true }))
  ].map((input) => {
    const own = entered.get(input.name)
    if (!own) return input
    return { ...input, value: input.type === 'secret' ? '' : own.value, is_set: own.value !== '', is_entered: true }
  })

  const values = run.outputs || {}
  const labels = new Map((spec.outputs || []).map(({ name, label }) => [name, label]))
  const outputs = [...new Set([...labels.keys(), ...Object.keys(values)])]
    .map((name) => ({ name, label: labels.get(name) || name, value: values[name] }))
  return { inputs, outputs }
}

/** Applies [{ name, value, type? }] and [{ name, remove: true }] to what was entered. Returns the new list. */
function changeInputs (saved, changes) {
  if (!Array.isArray(changes)) throw new Error('A list of inputs is needed')
  const entered = new Map(saved.map((i) => [i.name, i]))
  for (const { name, value, type, remove } of changes) {
    if (!isUsable(name)) throw new Error(`"${name}" cannot be used as a name`)
    if (remove) {
      entered.delete(name)
      continue
    }
    if (typeof value !== 'string') throw new Error(`The value of ${name} has to be a text`)
    if (value.includes('\0')) throw new Error(`The value of ${name} is not allowed`)
    if (type !== undefined && !TYPES.includes(type)) throw new Error(`Unknown type of ${name}`)
    const old = entered.get(name) || {}
    entered.set(name, { name, value, type: type || old.type })
  }
  const list = [...entered.values()]
  if (JSON.stringify(list).length > MAX_LENGTH) throw new Error('The values are too long')
  return list
}

/** A virus scanner or a backup can lock a file for a moment. */
function retry (action, attempts = 10) {
  for (;;) {
    try { return action() } catch (e) {
      if (!['EBUSY', 'EPERM', 'EACCES'].includes(e.code) || --attempts <= 0) throw e
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 50)
    }
  }
}

/** The fallback is for a file that is not there, or damaged. isNeeded: also throw when it is there but cannot be read. */
function readJson (file, fallback, isNeeded = false) {
  let text
  try {
    text = retry(() => fs.readFileSync(file, 'utf8'))
  } catch (e) {
    if (isNeeded && e.code !== 'ENOENT') throw e
    return fallback
  }
  try { return JSON.parse(text) } catch { return fallback }
}

/** Others may read at any moment, and must never see half a file, also after a power cut. */
function writeFile (file, text, options) {
  fs.writeFileSync(`${file}.tmp`, text, { ...options, flush: true })
  retry(() => fs.renameSync(`${file}.tmp`, file))
}

const readInputs = (file, isNeeded) => (readJson(file, {}, isNeeded).inputs || [])

const writeInputs = (file, inputs) => writeFile(file, JSON.stringify({ inputs }), { mode: 0o600 })

if (require.main === module) {
  const [action, spec, inputs, run, app] = process.argv.slice(2)
  try {
    if (action === 'set') writeInputs(inputs, changeInputs(readInputs(inputs, true), JSON.parse(fs.readFileSync(0, 'utf8'))))
    console.log(JSON.stringify(action === 'set' ? { ok: true } : describeData(readSpec(spec, app), readInputs(inputs), readJson(run, {}))))
  } catch (e) {
    console.log(JSON.stringify({ error: e.message }))
    process.exitCode = 1
  }
}

module.exports = { readAppData, linkOpenVariables, findUsed, readSpec, describeData, changeInputs, readJson, readInputs, writeInputs, writeFile, retry }
