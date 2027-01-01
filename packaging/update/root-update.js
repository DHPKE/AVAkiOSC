'use strict'

// The root part of an update on Linux: the .deb, and the unpacked program of install-rpi4.sh. It believes nothing that
// the caller says: it reads the list of updates itself, takes only a newer version, and works only in folders of root.
// Tells on stdout how far it is, one JSON object per line.
const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')
const core = require('./core.js')

const INSTALL = '/opt/AVAkiOSC'
const CACHE = '/var/cache/avakiosc-update'
const LOCK = '/run/avakiosc-desktop-update.lock'
const ACTIONS = '/usr/share/polkit-1/actions'
const POLICY = 'com.dhpke.avakiosc.update.policy'
const UNITS = '/etc/systemd/system'
const RECOVER = 'avakiosc-desktop-recover.service'
const SPACE_FACTOR = 5 // the download, what is unpacked from it, and the old program until it is gone

const say = (message) => { try { process.stdout.write(JSON.stringify(message) + '\n') } catch { /* nobody listens */ } }

function run (command, args, options = {}) {
  const env = { PATH: '/usr/sbin:/usr/bin:/sbin:/bin', LANG: 'C', DEBIAN_FRONTEND: 'noninteractive', ...options.env }
  const { status, error, stdout = '', stderr = '' } = spawnSync(command, args, { encoding: 'utf8', maxBuffer: 64 * 1024 ** 2, ...options, env })
  return { isOk: status === 0, output: stdout, error: error ? error.message : stderr }
}

const lastError = ({ error, output }) => {
  const lines = `${output}\n${error}`.split('\n').map((line) => line.trim()).filter(Boolean)
  return (lines.filter((line) => /^(E:|dpkg: error)/.test(line)).pop() || lines.pop() || 'no reason given').slice(0, 300)
}

/** Only one at a time. A lock that a program left which is gone does not count. */
function lock () {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      fs.writeFileSync(LOCK, String(process.pid), { flag: 'wx' })
      return
    } catch (e) {
      if (e.code !== 'EEXIST') throw e
    }
    try {
      process.kill(Number(fs.readFileSync(LOCK, 'utf8')) || -1, 0)
      break
    } catch {
      fs.rmSync(LOCK, { force: true })
    }
  }
  throw new core.UpdateError('An update is already running')
}

/** What dpkg knows of the package, or null. isBroken: an installation of it was cut off. */
function debState () {
  const { isOk, output } = run('dpkg-query', ['-W', '-f=${Status}\\n${Version}', 'avakiosc'])
  const [status, version] = output.split('\n')
  return isOk && core.parseVersion(version) ? { version, isBroken: status !== 'install ok installed' } : null
}

function installDeb (file, version, isBroken) {
  const about = run('dpkg-deb', ['-f', file, 'Package', 'Version'])
  if (!/^Package: avakiosc$/m.test(about.output) || !about.output.split('\n').includes(`Version: ${version}`)) {
    throw new core.UpdateError('The package is not AVAkiOSC of that version. Nothing was installed')
  }
  // After a power cut apt refuses everything until dpkg has finished what it was doing, and nobody is there to do that
  run('dpkg', ['--configure', '-a', '--force-confdef', '--force-confold'])
  const install = () => run('apt-get', ['install', '-y', ...(isBroken ? ['--reinstall'] : []), '-o', 'DPkg::Lock::Timeout=600', file])
  let result = install()
  // A new version may need a package that the old lists of apt do not know
  if (!result.isOk && run('apt-get', ['update']).isOk) result = install()
  if (!result.isOk) throw new core.UpdateError(`The package could not be installed: ${lastError(result)}`)
}

/** As install_program of install-rpi4.sh: the new program beside the old one, then they change places. */
function installUnpacked (file, work) {
  fs.chmodSync(file, 0o755)
  // The AppImage asks for libz.so, which only the developer package of zlib has. libz.so.1 is the same and always there
  const libz = (run('/sbin/ldconfig', ['-p']).output.match(/libz\.so\.1 .*=> (\S+)/) || [])[1]
  if (libz) fs.symlinkSync(libz, path.join(work, 'libz.so'))
  const unpacked = run(file, ['--appimage-extract'], { cwd: work, env: { LD_LIBRARY_PATH: work } })
  if (!unpacked.isOk) throw new core.UpdateError(`The new version cannot be unpacked: ${lastError(unpacked)}`)

  const fresh = `${INSTALL}.new`
  const old = `${INSTALL}.old`
  for (const folder of [fresh, old]) fs.rmSync(folder, { recursive: true, force: true })
  const copied = run('cp', ['-r', path.join(work, 'squashfs-root'), fresh])
  if (!copied.isOk) throw new core.UpdateError(`The new version cannot be copied: ${lastError(copied)}`)
  for (const name of ['avakiosc', 'resources/app.asar', 'resources/node/bin/node', 'resources/update/avakiosc-update', 'resources/update/root-update.js']) {
    if (!fs.existsSync(path.join(fresh, name))) throw new core.UpdateError(`The new version is incomplete (${name}). Nothing was installed`)
  }
  fs.writeFileSync(path.join(fresh, 'resources/update/unpacked'), '') // without it the next update would not know this kind
  for (const name of ['avakiosc', 'resources/update/avakiosc-update']) fs.chmodSync(path.join(fresh, name), 0o755)
  run('chmod', ['-R', 'a+rX,go-w', fresh])
  // Between the two renames there is no program: this puts the old one back when the computer starts again
  try {
    fs.copyFileSync(path.join(fresh, 'resources/update', RECOVER), path.join(UNITS, RECOVER))
    run('systemctl', ['daemon-reload'])
    run('systemctl', ['enable', RECOVER])
  } catch { /* no systemd */ }
  run('sync', [])

  fs.renameSync(INSTALL, old)
  try {
    fs.renameSync(fresh, INSTALL)
  } catch (e) {
    fs.renameSync(old, INSTALL)
    throw e
  }
  run('sync', [])
  fs.rmSync(old, { recursive: true, force: true })
  try {
    fs.copyFileSync(path.join(INSTALL, 'resources/update', POLICY), path.join(ACTIONS, POLICY))
  } catch { /* the one of the version before stays */ }
}

async function update () {
  const resources = path.join(INSTALL, 'resources')
  if (path.resolve(__dirname) !== path.join(resources, 'update')) throw new core.UpdateError(`Only the AVAkiOSC in ${INSTALL} can be updated this way`)
  const isUnpacked = fs.existsSync(path.join(resources, 'update/unpacked'))
  // Of a .deb dpkg knows better: its files can be newer than what it has installed
  const deb = isUnpacked ? null : debState()
  const version = deb?.version ?? fs.readFileSync(path.join(resources, 'update/version'), 'utf8').trim()

  const manifest = await core.fetchManifest()
  // An installation that was cut off is done again, never with a lower version
  if (!core.isNewer(manifest.version, version) && !(deb?.isBroken && manifest.version === version)) throw new core.UpdateError(`Version ${version} is installed, and there is no newer one`)
  const file = core.fileFor(manifest, `${isUnpacked ? 'appimage' : 'deb'}-${process.arch}`)
  if (!file) throw new core.UpdateError(`There is no package of ${manifest.version} for this device yet`)
  say({ version: manifest.version })

  fs.rmSync(CACHE, { recursive: true, force: true })
  fs.mkdirSync(CACHE, { recursive: true, mode: 0o755 })
  try {
    core.needSpace(CACHE, file.size * SPACE_FACTOR)
    core.needSpace(INSTALL, file.size * (SPACE_FACTOR - 1))
    const target = path.join(CACHE, isUnpacked ? 'avakiosc.AppImage' : 'avakiosc.deb')
    let told = -1
    await core.download(file, target, (progress) => {
      if (progress !== told) say({ state: 'downloading', progress: told = progress })
    })
    say({ state: 'installing' })
    if (isUnpacked) installUnpacked(target, CACHE)
    else installDeb(target, manifest.version, deb?.isBroken)
  } finally {
    fs.rmSync(CACHE, { recursive: true, force: true })
  }
}

async function main () {
  process.umask(0o022)
  // It goes on when AVAkiOSC ends or its session does: half an installation is the worst there is
  for (const signal of ['SIGHUP', 'SIGINT', 'SIGTERM', 'SIGPIPE']) process.on(signal, () => {})
  process.stdout.on('error', () => {})
  try {
    if (process.getuid() !== 0) throw new core.UpdateError('This has to run as root')
    lock()
    try {
      await update()
    } finally {
      fs.rmSync(LOCK, { force: true })
    }
  } catch (e) {
    say({ error: e instanceof core.UpdateError ? e.message : `The update failed: ${e.message}` })
    process.exitCode = 1
  }
}

main()
