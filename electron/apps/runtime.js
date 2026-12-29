'use strict'

// The official Node.js that runs the apps. Installers of AVAkiOSC include it (see build/after-pack.js);
// otherwise it is downloaded once. Electron's own Node.js has no npm and cannot load many compiled modules.
const crypto = require('crypto')
const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')
const { unzip } = require('../../nodeapps/unzip.js')

const NODE_MAJOR = 24
const DOWNLOAD_TIMEOUT = 15 * 60 * 1000
const BASE_URL = `https://nodejs.org/dist/latest-v${NODE_MAJOR}.x`

const getNodeFile = (dir, platform = process.platform) => path.join(dir, ...(platform === 'win32' ? ['node.exe'] : ['bin', 'node']))

/** { node, version, npm } of the first folder that has a Node.js, or null. */
function findRuntime (dirs) {
  for (const dir of dirs) {
    const node = getNodeFile(dir)
    if (!fs.existsSync(node)) continue
    const { status, stdout } = spawnSync(node, ['--version'], { encoding: 'utf8', timeout: 20000, windowsHide: true })
    if (status !== 0) continue
    const npm = path.join(dir, ...(process.platform === 'win32' ? [] : ['lib']), 'node_modules', 'npm', 'package.json')
    let npmVersion = null
    try { npmVersion = JSON.parse(fs.readFileSync(npm, 'utf8')).version } catch { /* shown as unknown */ }
    return { node, version: stdout.trim(), npm: npmVersion }
  }
  return null
}

async function download (url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(DOWNLOAD_TIMEOUT) })
  if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`)
  return Buffer.from(await response.arrayBuffer())
}

/** Downloads the latest Node.js of the major version into dir, checked against its published SHA-256. */
async function installRuntime (dir, { platform = process.platform, arch = process.arch, log = console.log } = {}) {
  const system = { win32: 'win', darwin: 'darwin', linux: 'linux' }[platform]
  const ending = platform === 'win32' ? '.zip' : '.tar.gz'
  log(`Looking up the latest Node.js ${NODE_MAJOR} for ${system}-${arch}`)
  const sums = (await download(`${BASE_URL}/SHASUMS256.txt`)).toString()
  const line = sums.split('\n').map((l) => l.trim().split(/\s+/)).find(([, name]) => name && name.endsWith(`-${system}-${arch}${ending}`))
  if (!line) throw new Error(`There is no Node.js ${NODE_MAJOR} for ${system}-${arch}`)
  const [checksum, name] = line

  log(`Downloading ${name}`)
  const content = await download(`${BASE_URL}/${name}`)
  if (crypto.createHash('sha256').update(content).digest('hex') !== checksum) throw new Error(`${name} is damaged, try again`)

  log(`Unpacking to ${dir}`)
  const work = `${dir}.new`
  fs.rmSync(work, { recursive: true, force: true })
  fs.mkdirSync(work, { recursive: true })
  const archive = path.join(work, name)
  fs.writeFileSync(archive, content)
  if (platform === 'win32') {
    unzip(archive, work)
  } else {
    const { status, error, stderr } = spawnSync('tar', ['-xzf', archive, '-C', work], { encoding: 'utf8' })
    if (status !== 0) throw new Error(`Cannot unpack ${name}: ${error ? error.message : stderr}`)
  }
  fs.rmSync(dir, { recursive: true, force: true })
  fs.renameSync(path.join(work, name.slice(0, -ending.length)), dir)
  fs.rmSync(work, { recursive: true, force: true })
  log(`Installed ${name}`)
}

module.exports = { findRuntime, installRuntime }
