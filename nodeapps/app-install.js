'use strict'

// Installs the modules of an app, builds it, and finds out how to start it.
const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')
const { findMissingTypes, findModules, parseFlows } = require('./app-flows.js')
const { readJson } = require('./app-data.js')

const STEP_TIMEOUT = 30 * 60 * 1000
const isWindows = process.platform === 'win32'
const nodeDir = path.dirname(process.execPath)
const globalModules = isWindows ? path.join(nodeDir, 'node_modules') : path.join(nodeDir, '..', 'lib', 'node_modules')
const NPM = path.join(globalModules, 'npm', 'bin', 'npm-cli.js')
const COREPACK = path.join(globalModules, 'corepack', 'dist', 'corepack.js')

/** The environment with this Node.js first in the PATH, whose name differs in upper and lower case on Windows. */
function createEnv () {
  const env = { ...process.env }
  const key = Object.keys(env).find((k) => k.toUpperCase() === 'PATH') || 'PATH'
  env[key] = [nodeDir, env[key]].filter(Boolean).join(path.delimiter)
  delete env.NODE_ENV // would leave out dev dependencies, which builds need
  const headers = path.join(nodeDir, '..')
  if (fs.existsSync(path.join(headers, 'include', 'node', 'common.gypi'))) env.npm_config_nodedir = headers
  return Object.assign(env, {
    npm_config_update_notifier: 'false',
    npm_config_fund: 'false',
    npm_config_audit: 'false',
    COREPACK_ENABLE_DOWNLOAD_PROMPT: '0',
    YARN_NODE_LINKER: 'node-modules',
    HUSKY: '0'
  })
}

/** Runs the first command that works. Throws an error if none does, unless the step may fail. */
function runStep (dir, alternatives, { mayFail = false, env = {} } = {}) {
  let label = ''
  for (const [tool, ...args] of alternatives) {
    label = [path.basename(tool, '.js').replace('-cli', ''), ...args].join(' ')
    console.log(`$ ${label}`)
    const { status, error } = spawnSync(process.execPath, [tool, ...args], {
      cwd: dir, env: { ...createEnv(), ...env }, stdio: ['ignore', 'inherit', 'inherit'], timeout: STEP_TIMEOUT, windowsHide: true
    })
    if (status === 0) return
    console.log(`--> failed (${error ? error.message : `exit ${status}`})`)
  }
  if (!mayFail) throw new Error(`${label} failed, see log`)
  console.log('--> continuing anyway')
}

function getPackageManager (dir, manifest) {
  const declared = typeof manifest.packageManager === 'string' ? manifest.packageManager : ''
  for (const [tool, lock] of [['pnpm', 'pnpm-lock.yaml'], ['yarn', 'yarn.lock']]) {
    if (declared.startsWith(`${tool}@`) || fs.existsSync(path.join(dir, lock))) return fs.existsSync(COREPACK) ? tool : 'npm'
  }
  return 'npm'
}

function installModules (dir, manifest) {
  const plain = [NPM, 'install', '--include=dev']
  const tool = getPackageManager(dir, manifest)
  const hasLock = ['package-lock.json', 'npm-shrinkwrap.json'].some((f) => fs.existsSync(path.join(dir, f)))
  if (tool === 'pnpm') runStep(dir, [[COREPACK, 'pnpm', 'install', '--frozen-lockfile'], [COREPACK, 'pnpm', 'install', '--no-frozen-lockfile'], plain])
  else if (tool === 'yarn') runStep(dir, [[COREPACK, 'yarn', 'install'], plain])
  else if (hasLock) runStep(dir, [[NPM, 'ci', '--include=dev'], plain])
  else if (hasEntries(manifest.dependencies) || hasEntries(manifest.devDependencies) || hasEntries(manifest.optionalDependencies)) runStep(dir, [plain])
}

const hasEntries = (object) => Object.keys(object || {}).length > 0

/** Finds modules for nodes that the flows use without naming where they come from. */
async function addMissingModules (dir, spec) {
  const flows = parseFlows(readJson(path.join(dir, spec.flowFile))) || []
  let missing = findMissingTypes(flows, dir)
  if (!missing.length) return
  console.log(`Looking for the modules of: ${missing.join(', ')}`)
  const modules = await findModules(missing)
  if (modules.length) {
    runStep(dir, [[NPM, 'install', '--omit=dev', ...modules]])
    missing = findMissingTypes(flows, dir)
  }
  if (missing.length) {
    spec.warning = `No module found for these node types: ${missing.join(', ')}. The flows do not start without them`
    console.log(`WARNING: ${spec.warning}`)
  }
}

function findFile (dir, name) {
  for (const file of [name, `${name}.js`, `${name}.mjs`, `${name}.cjs`, path.join(name, 'index.js')]) {
    const target = path.resolve(dir, file)
    const isInside = target.startsWith(path.resolve(dir) + path.sep)
    if (isInside && fs.existsSync(target) && fs.statSync(target).isFile()) return path.relative(dir, target).split(path.sep).join('/')
  }
  return ''
}

/** { entry, args } for a file that Node.js can run directly, which App data needs. { useNpm } for other start scripts. */
function findStart (dir, manifest, isOld = false) {
  const scripts = manifest.scripts || {}
  const main = typeof manifest.main === 'string' ? manifest.main.trim() : ''
  if (scripts.start) {
    const [, file, args = ''] = /^\s*node\s+([^\s"'&|;<>$%-][^\s"'&|;<>$%]*)((?:\s+[^\s"'&|;<>$%]+)*)\s*$/.exec(scripts.start) || []
    const entry = file && !scripts.prestart && !scripts.poststart && findFile(dir, file === '.' ? main || 'index' : file)
    return entry ? { entry, args: args.split(/\s+/).filter(Boolean) } : { useNpm: true }
  }
  // Apps from before the spec were started by npm, which prefers server.js
  const entry = [isOld && 'server', main, 'index', 'server', 'app'].filter(Boolean).map((name) => findFile(dir, name)).find(Boolean)
  if (entry) return { entry, args: [] }
  const site = ['dist', 'build', 'out', 'public'].find((out) => fs.existsSync(path.join(dir, out, 'index.html')))
  throw new Error('No way to start the app: package.json has no "start" script and there is no "main" file, index.js, server.js or app.js.' +
    (site ? ` It looks like a static site (${site}/index.html): add a "start" script that serves ${site}/ on process.env.PORT.` : ''))
}

/** Returns the spec with everything that is needed to start the app. */
async function installApp (dir, spec) {
  const manifest = readJson(path.join(dir, 'package.json'), {})
  if (spec.prebuilt === 'complete') return spec // Has no compiled code, so it runs as it is

  if (spec.prebuilt === 'pages') {
    runStep(dir, [[NPM, 'install', '--omit=dev', '--ignore-scripts']])
    return spec
  }

  if (spec.prebuilt === 'modules') {
    // Compiles addons for this computer and creates the links in node_modules/.bin
    runStep(dir, [[NPM, 'rebuild']], { mayFail: true })
  } else if (spec.kind === 'node-red') {
    runStep(dir, [[NPM, 'install', '--omit=dev']])
  } else {
    installModules(dir, manifest)
    if (manifest.scripts && manifest.scripts.build) runStep(dir, [[NPM, 'run', 'build']], { env: { NODE_ENV: 'production' } })
  }
  if (spec.kind === 'node-red') {
    await addMissingModules(dir, spec)
    return spec
  }
  const start = findStart(dir, manifest, spec.isOld)
  console.log(`Start command: ${start.useNpm ? 'npm start' : ['node', start.entry, ...start.args].join(' ')}`)
  return { ...spec, ...start }
}

module.exports = { installApp, findStart, createEnv, NPM }
