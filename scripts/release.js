#!/usr/bin/env node
'use strict'

// Prepares a release of AVAkiOSC: takes the built packages, makes the kiosk package, get-avakiosc.sh,
// the signed manifest avakiosc.json and SHA256SUMS, and prints the commands that publish them.
// It never publishes by itself. See docs/RELEASE.md.
const crypto = require('crypto')
const fs = require('fs')
const path = require('path')
const zlib = require('zlib')
const { spawnSync } = require('child_process')

const REPO = 'DHPKE/AvaScanPorts'
const PAGE = `https://github.com/${REPO}/releases`
const ROOT = path.join(__dirname, '..')
const MANIFEST_LIMIT = 1024 * 1024

// What goes into the kiosk package, which is public: only what is named here
const KIOSK_PATHS = [
  'LICENSE', 'app', 'player', 'video/video-decoder.so', 'electron/webadmin', 'nodeapps', 'packaging/systemd',
  'scripts/setup-avakiosc.sh', 'scripts/install-rpi4.sh', 'scripts/install-sbc.sh'
]

// The names of electron-builder; <v> is the version
const PACKAGES = [
  ['win-x64', /^AVAkiOSC[ .]Setup[ .]<v>\.exe$/],
  ['mac-arm64', /^AVAkiOSC-<v>-arm64-mac\.zip$/],
  ['mac-x64', /^AVAkiOSC-<v>(-x64)?-mac\.zip$/],
  ['deb-x64', /^avakiosc_<v>_amd64\.deb$/],
  ['deb-arm64', /^avakiosc_<v>_arm64\.deb$/],
  ['appimage-x64', /^AVAkiOSC-<v>(-x64|-x86_64)?\.AppImage$/],
  ['appimage-arm64', /^AVAkiOSC-<v>-arm64\.AppImage$/],
  [null, /^AVAkiOSC-<v>(-arm64|-x64)?\.dmg$/] // published for people, not for the Update button
]

const sha256 = (data) => crypto.createHash('sha256').update(data).digest('hex')
const publicKey = (base64) => crypto.createPublicKey({ key: Buffer.from(base64, 'base64'), format: 'der', type: 'spki' })
const assetName = (name) => name.replace(/ /g, '.') // what GitHub does with an uploaded file

function git (cwd, ...args) {
  const { status, stdout, stderr, error } = spawnSync('git', args, { cwd, maxBuffer: 256 * 1024 * 1024 })
  if (status !== 0) throw new Error(`git ${args.join(' ')}: ${error ? error.message : stderr.toString().trim()}`)
  return stdout
}

/** The packages of this version in dir: [{ key, source, name }]. Throws for anything that does not fit. */
function pickPackages (dir, version) {
  const found = []
  const escaped = version.replace(/\./g, '\\.')
  for (const file of fs.readdirSync(dir).sort()) {
    if (!/^avakiosc.*\.(exe|deb|appimage|zip|dmg)$/i.test(file)) continue
    const entry = PACKAGES.find(([, pattern]) => new RegExp(pattern.source.replace('<v>', escaped)).test(file))
    if (!entry) throw new Error(`${file} is not a package of version ${version}. Take it out of ${dir}`)
    const [key] = entry
    const name = assetName(file)
    if (found.some((p) => p.name === name || (key && p.key === key))) throw new Error(`There are two packages like ${file} in ${dir}`)
    found.push({ key, source: path.join(dir, file), name })
  }
  return found
}

/** The files of a .tar.gz as a Map: name → { mode, data }. Only what git archive writes. */
function readTar (gz) {
  const tar = zlib.gunzipSync(gz)
  const files = new Map()
  const text = (from, length) => tar.toString('utf8', from, from + length).split('\0')[0]
  for (let at = 0; at + 512 <= tar.length && tar[at];) {
    const size = parseInt(text(at + 124, 12), 8) || 0
    const type = text(at + 156, 1) || '0'
    const prefix = text(at + 345, 155)
    const name = (prefix ? `${prefix}/` : '') + text(at, 100)
    if (!'05g'.includes(type)) throw new Error(`The kiosk package has an entry that is no plain file: ${name}`)
    if (type === '0') files.set(name, { mode: parseInt(text(at + 100, 8), 8), data: tar.subarray(at + 512, at + 512 + size) })
    at += 512 + Math.ceil(size / 512) * 512
  }
  return files
}

/** Everything the installer in the package copies must be in the package. */
function checkKioskPackage (files, top, version) {
  const get = (name) => files.get(top + name)
  if (!get('PACKAGE') || get('PACKAGE').data.toString().trim() !== version) throw new Error('The kiosk package has no PACKAGE file with the version')
  for (const [name, { mode, data }] of files) {
    if (!name.startsWith(top)) throw new Error(`The kiosk package has a file outside its folder: ${name}`)
    if (mode & 0o022) throw new Error(`The kiosk package has a file that others may write: ${name}`)
    if (!name.endsWith('.so') && !name.endsWith('.svg') && data.includes('\r\n')) throw new Error(`${name} has Windows line ends`)
  }
  const setup = get('scripts/setup-avakiosc.sh')
  if (!setup) throw new Error('The kiosk package has no scripts/setup-avakiosc.sh')
  const script = setup.data.toString()
  const list = /^APP_FILES="([^"]+)"/m.exec(script)
  if (!list) throw new Error('setup-avakiosc.sh has no APP_FILES list')
  const needed = [...list[1].trim().split(/\s+/), 'app/network-tool.py', 'app/update-tool.py',
    ...['avakiosc.service', 'avakiosc-webadmin.service', 'avakiosc-update-resume.service'].map((unit) => `packaging/systemd/${unit}`)]
  const missing = needed.filter((name) => !get(name))
  if (missing.length) throw new Error(`The kiosk package misses: ${missing.join(', ')}`)
}

/** The kiosk package from the committed HEAD, as a Buffer. */
function makeKioskPackage (root, version) {
  const top = git(root, 'rev-parse', '--show-toplevel').toString().trim()
  const folder = git(root, 'rev-parse', '--show-prefix').toString().trim().replace(/\/$/, '')
  const prefix = `avakiosc-kiosk-${version}/`
  const gz = git(top, '-c', 'tar.umask=0022', '-c', 'core.autocrlf=false', 'archive', '--format=tar.gz',
    `--prefix=${prefix}`, `--add-virtual-file=${prefix}PACKAGE:${version}\n`,
    folder ? `HEAD:${folder}` : 'HEAD', ...KIOSK_PATHS)
  checkKioskPackage(readTar(gz), prefix, version)
  return gz
}

/** The version is written down in several places: all of them have to say the same. */
function releaseVersion (head) {
  const { version } = JSON.parse(head('package.json'))
  if (!/^\d+\.\d+\.\d+$/.test(version)) throw new Error(`package.json: "${version}" is not a version like 1.2.3`)
  const lock = JSON.parse(head('package-lock.json'))
  const shown = /<div class="version">AVAkiOSC ([\d.]+)<\/div>/
  const places = [
    ['package-lock.json', lock.version],
    ['package-lock.json (packages)', lock.packages?.['']?.version],
    ['app/nodeapps.py', /^VERSION = '([^']+)'/m.exec(head('app/nodeapps.py'))?.[1]],
    ['the test picture in app/avakiosc.py', shown.exec(head('app/avakiosc.py'))?.[1]],
    ['electron/test-picture.html', shown.exec(head('electron/test-picture.html'))?.[1]]
  ]
  const wrong = places.filter(([, found]) => found !== version).map(([place, found]) => `${place} says ${found}`)
  if (wrong.length) throw new Error(`package.json says version ${version}, but ${wrong.join(', ')}`)
  return version
}

/** Reads a private key without ever putting any of it into an error. */
function readPrivateKey (file) {
  let content
  try { content = fs.readFileSync(file) } catch (err) { throw new Error(`Cannot read the key file: ${err.code}`) }
  const der = (key) => ({ key, format: 'der', type: 'pkcs8' })
  for (const input of [content, der(content), der(Buffer.from(content.toString(), 'base64'))]) {
    try {
      const key = crypto.createPrivateKey(input)
      if (key.asymmetricKeyType === 'ed25519') return key
    } catch { /* the next form */ }
  }
  throw new Error('The key file holds no ed25519 private key without a passphrase')
}

function signManifest (payload, privateKey) {
  const bytes = Buffer.from(JSON.stringify(payload))
  return JSON.stringify({ payload: bytes.toString('base64'), signature: crypto.sign(null, bytes, privateKey).toString('base64') }) + '\n'
}

/** The payload, if one of the public keys (SPKI base64) signed it. */
function verifyManifest (text, keys) {
  const { payload, signature } = JSON.parse(text)
  const bytes = Buffer.from(payload, 'base64')
  if (!keys.some((key) => crypto.verify(null, bytes, publicKey(key), Buffer.from(signature, 'base64')))) {
    throw new Error('The signature does not fit the public keys in the code. Is this the right key file?')
  }
  return JSON.parse(bytes)
}

/** The public keys and the download address that the programs in root trust. Both programs must agree. */
function codeConstants (root) {
  const read = (file, keyList, prefix) => {
    const code = fs.readFileSync(path.join(root, file), 'utf8')
    const keys = (keyList.exec(code)?.[1].match(/MCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=/g) || []).sort()
    const base = prefix.exec(code)?.[1]
    if (!keys.length || !base) throw new Error(`${file}: cannot find the public keys or the download address`)
    return { keys, base }
  }
  const desktop = read('packaging/update/core.js', /^const KEYS = \[([^\]]*)\]/m, /^const PREFIX = '([^']+)'/m)
  const kiosk = read('app/update-tool.py', /^PUBLIC_KEYS = \(([^)]*)\)/m, /^URL_PREFIX = '([^']+)'/m)
  if (JSON.stringify(desktop) !== JSON.stringify(kiosk)) {
    throw new Error('packaging/update/core.js and app/update-tool.py do not trust the same keys and address')
  }
  return desktop
}

function fill (template, values) {
  return template.replace(/@([A-Z0-9_]+)@/g, (all, name) => {
    if (!(name in values)) throw new Error(`get-avakiosc.sh.in: there is nothing for ${all}`)
    return values[name]
  })
}

const quote = (file) => `"${file.replace(/\\/g, '/')}"`

function commands (out, version, names) {
  const tag = `avakiosc-v${version}`
  const repo = `--repo ${REPO}`
  const file = (name) => quote(path.join(out, name))
  return [
    '# 1. The packages',
    `gh release create ${tag} ${repo} --prerelease --latest=false --title "AVAkiOSC ${version}" --notes-file ${file('notes-version.md')} ${[...names, 'get-avakiosc.sh', 'SHA256SUMS'].map(file).join(' ')}`,
    '# 2. The release "updates": make it once, if "gh release view" says that there is none',
    `gh release view updates ${repo}`,
    `gh release create updates ${repo} --prerelease --latest=false --title "Updates" --notes-file ${file('notes-updates.md')}`,
    `gh release edit updates ${repo} --prerelease --notes-file ${file('notes-updates.md')}`,
    `gh release upload updates ${repo} --clobber ${file('get-avakiosc.sh')}`,
    '# 3. Last, because from now on every device is offered this version',
    `gh release upload updates ${repo} --clobber ${file('avakiosc.json')}`,
    '# 4. This must still print r and a number (the web edition of AvaScan)',
    `gh api repos/${REPO}/releases/latest --jq .tag_name`
  ].join('\n')
}

function makeRelease ({ root = ROOT, dist, out = path.join(dist, 'release'), key, keys, base, notes, date = new Date(), log = console.log }) {
  const changed = git(root, 'status', '--porcelain', '--untracked-files=all', '--', '.').toString().trim()
  if (changed) throw new Error(`Commit first: the kiosk package is made from the last commit, and these files differ:\n${changed}`)
  const head = (name) => git(root, 'show', `HEAD:./${name}`).toString()
  const version = releaseVersion(head)
  const privateKey = readPrivateKey(key)
  const intro = notes ? fs.readFileSync(notes, 'utf8').trim() + '\n' : `AVAkiOSC ${version}\n`

  const packages = pickPackages(dist, version)
  if (!packages.some((p) => p.key === 'appimage-arm64')) throw new Error(`There is no arm64 AppImage in ${dist}. get-avakiosc.sh needs it`)
  const committed = Number(git(root, 'log', '-1', '--format=%ct').toString()) * 1000
  for (const p of packages) {
    if (fs.statSync(p.source).mtimeMs < committed) log(`WARNING: ${p.name} is older than the last commit. Was it built from this source?`)
  }

  if (fs.existsSync(out) && fs.readdirSync(out).length && !fs.existsSync(path.join(out, 'SHA256SUMS'))) {
    throw new Error(`${out} is not empty and not an output of this script`)
  }
  fs.rmSync(out, { recursive: true, force: true })
  fs.mkdirSync(out, { recursive: true })
  for (const p of packages) fs.copyFileSync(p.source, path.join(out, p.name))
  const kioskName = `avakiosc-kiosk-${version}.tar.gz`
  fs.writeFileSync(path.join(out, kioskName), makeKioskPackage(root, version))
  packages.push({ key: 'kiosk', name: kioskName })

  const url = (name) => `${base}avakiosc-v${version}/${name}`
  const files = {}
  const sums = []
  for (const { key, name } of packages) {
    const data = fs.readFileSync(path.join(out, name))
    const entry = { name, url: url(name), size: data.length, sha256: sha256(data) }
    if (key) files[key] = entry
    sums.push(`${entry.sha256}  ${name}\n`)
  }

  const arm = files['appimage-arm64']
  const script = fill(head('scripts/get-avakiosc.sh.in'), {
    VERSION: version,
    KIOSK_URL: files.kiosk.url,
    KIOSK_SHA256: files.kiosk.sha256,
    APPIMAGE_URL: arm.url,
    APPIMAGE_SHA256: arm.sha256
  })
  fs.writeFileSync(path.join(out, 'get-avakiosc.sh'), script, { mode: 0o755 })
  sums.push(`${sha256(script)}  get-avakiosc.sh\n`)

  const payload = { app: 'avakiosc', version, date: date.toISOString().slice(0, 10), notes_url: `${PAGE}/tag/avakiosc-v${version}`, files }
  const manifest = signManifest(payload, privateKey)
  if (manifest.length > MANIFEST_LIMIT) throw new Error('avakiosc.json is larger than the programs accept')
  fs.writeFileSync(path.join(out, 'avakiosc.json'), manifest)
  verifyManifest(fs.readFileSync(path.join(out, 'avakiosc.json'), 'utf8'), keys)

  fs.writeFileSync(path.join(out, 'SHA256SUMS'), sums.sort((a, b) => a.slice(66).localeCompare(b.slice(66))).join(''))
  fs.writeFileSync(path.join(out, 'notes-version.md'), intro)
  fs.writeFileSync(path.join(out, 'notes-updates.md'), [
    `The newest AVAkiOSC is ${version}. Installed programs get it with the button "Update" on their System page.`,
    '',
    ...packages.map((p) => `- [${p.name}](${url(p.name)})`),
    '',
    `A new Linux kiosk, or one of version 0.2.5 or older: download [get-avakiosc.sh](${base}updates/get-avakiosc.sh) and run \`sudo bash get-avakiosc.sh\` (to update: \`--update\`).`,
    ''
  ].join('\n'))

  const missing = PACKAGES.map(([k]) => k).filter((k) => k && !files[k])
  if (missing.length) log(`WARNING: no package for ${missing.join(', ')}. Devices of these kinds are told that there is none`)
  log(`AVAkiOSC ${version} is ready in ${out}\n`)
  const text = commands(out, version, packages.map((p) => p.name))
  log(text)
  return { out, payload, commands: text }
}

function main (args) {
  const usage = 'Usage: node scripts/release.js --dist DIR --key FILE [--notes FILE]'
  const options = {}
  for (let i = 0; i < args.length; i += 2) {
    const name = args[i].slice(2)
    if (!['--dist', '--key', '--notes'].includes(args[i]) || args[i + 1] === undefined) throw new Error(usage)
    options[name] = path.resolve(args[i + 1])
  }
  if (!options.dist || !options.key) throw new Error(usage)
  makeRelease({ ...options, ...codeConstants(ROOT) })
}

if (require.main === module) {
  try { main(process.argv.slice(2)) } catch (err) {
    console.error(`release: ${err.message}`)
    process.exit(1)
  }
}

module.exports = { KIOSK_PATHS, pickPackages, readTar, makeKioskPackage, readPrivateKey, signManifest, verifyManifest, codeConstants, makeRelease }
