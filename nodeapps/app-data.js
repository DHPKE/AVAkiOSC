'use strict'

// App data: values that an app asks for (inputs) and shows (outputs) in the WebAdmin.
// Works with the "brightsign" part of package.json, so apps for BrightSign Pack run unchanged.
// As a command, for the Debian WebAdmin:
//   node app-data.js get <spec.json> <inputs.json> <run.json>          prints the data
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

/** What the WebAdmin shows. saved: what was entered, [{ name, value, type? }]. run: written by the launcher. */
function describeData (spec, saved = [], run = {}) {
  const entered = new Map(saved.map((i) => [i.name, i]))
  const described = spec.inputs || []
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

function readJson (file, fallback) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')) } catch { return fallback }
}

const readInputs = (file) => (readJson(file, {}).inputs || [])

/** The launcher may read at any moment, so it must never see half a file, also after a power cut. */
function writeInputs (file, inputs) {
  fs.writeFileSync(`${file}.tmp`, JSON.stringify({ inputs }), { mode: 0o600, flush: true })
  fs.renameSync(`${file}.tmp`, file)
}

if (require.main === module) {
  const [action, spec, inputs, run] = process.argv.slice(2)
  try {
    if (action === 'set') writeInputs(inputs, changeInputs(readInputs(inputs), JSON.parse(fs.readFileSync(0, 'utf8'))))
    console.log(JSON.stringify(action === 'set' ? { ok: true } : describeData(readJson(spec, {}), readInputs(inputs), readJson(run, {}))))
  } catch (e) {
    console.log(JSON.stringify({ error: e.message }))
    process.exitCode = 1
  }
}

module.exports = { readAppData, linkOpenVariables, describeData, changeInputs, readJson, readInputs, writeInputs }
