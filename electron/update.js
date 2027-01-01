'use strict'

// The Update function of the desktop app. Nothing happens by itself: check() and install() are only called for the web
// admin page. Has no dependency on Electron. What has to be true of an update is in packaging/update/core.js.
const childProcess = require('child_process')
const fs = require('fs')
const os = require('os')
const path = require('path')
const core = require('../packaging/update/core.js')

const APP_ID = 'com.dhpke.avakiosc'
const WINDOWS_KEY = 'Software\\8c0e0eff-bf4e-5110-8e32-703682fed27c' // of the setup program, made from APP_ID by electron-builder
const LINUX_FOLDER = '/opt/AVAkiOSC'
const ACTION = `${APP_ID}.update`
const LOCK = '/run/avakiosc-desktop-update.lock' // of the root helper, see packaging/update/root-update.js
const HELPER_SILENT = 2 * 60 * 1000 // the lock of the Windows helper is older than this: it has ended
const PKEXEC = '/usr/bin/pkexec'
// Where Windows starts the helper once more at the next logon, if somebody ends it during an update
const RUN_ONCE = { key: 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\RunOnce', name: 'AVAkiOSC-update' }
const DAY = 24 * 60 * 60 * 1000
const SPACE_FACTOR = 4 // the download and what is unpacked or installed from it

const NOT_INSTALLED = 'Only an installed AVAkiOSC can update itself'
const NOT_ALLOWED = 'Update AVAkiOSC on this computer with its package, because this user may not install programs'
const NO_PKEXEC = 'This computer has no pkexec. Install the package pkexec for the Update button, or update AVAkiOSC with its package'
const NOT_KNOWN = 'This copy of AVAkiOSC was not installed with a package, so it cannot update itself'
const LOOKING = 'Still looking at this computer. Try again in a moment'
const CONFIRM = 'Windows asks for permission on the screen of this computer'

// Waits until AVAkiOSC has ended, then starts it again. Not app.relaunch(), which needs the program that was replaced.
// A process that has ended but that its parent never collects (state Z) is gone too. After two minutes it goes on anyway
const WAIT = 'i=0; while kill -0 "$1" 2>/dev/null && ! grep -qs "^State:.Z" "/proc/$1/status" && [ $i -lt 240 ]; do i=$((i+1)); [ $i -eq 120 ] && kill -9 "$1"; sleep 0.5; done; '
// The pipe that keeps the old AppImage mounted is inherited. Closed, or every update leaves one behind
const CLOSE = 'exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-; '
const RESTART = WAIT + CLOSE + 'shift; exec "$@"'
// The new version has to write the file $mark when it is really up (see confirm below). The script of the version
// before judges it, so every later version has to keep doing that. Otherwise the one from before comes back, and
// $back tells it why. It is moved back before the new one is ended, which a watchdog may start again.
const MARK = '[ ! -f "$mark" ] && [ $i -lt $limit ]'
// AppImage. The one that was started may be gone while another one of the new version runs: a while for that
const RESTART_APPIMAGE = WAIT + CLOSE + 'mark="$2"; back="$3"; old="$4"; file="$5"; limit="$6"; grace="$7"; shift 7; rm -f "$mark" "$back"; ' +
  '"$@" & new=$!; i=0; gone=0; while ' + MARK + ' && [ $gone -lt $grace ]; do ' +
  'if ! kill -0 $new 2>/dev/null || grep -qs "^State:.Z" "/proc/$new/status"; then gone=$((gone+1)); fi; i=$((i+1)); sleep 0.5; done; ' +
  '[ -f "$mark" ] && exec rm -f "$old"; ' +
  'mv -f "$old" "$file" && : > "$back"; kill $new 2>/dev/null; sleep 3; kill -9 $new 2>/dev/null; exec "$@"'
// macOS: open returns at once, and with an error if the program cannot be started
const RESTART_MAC = WAIT + CLOSE + 'mark="$2"; back="$3"; app="$4"; old="$5"; limit="$6"; shift 6; rm -f "$mark" "$back"; ' +
  'if open -n "$app" --args "$@"; then i=0; while ' + MARK + '; do i=$((i+1)); sleep 0.5; done; ' +
  '[ -f "$mark" ] && exec rm -rf "$old"; fi; ' +
  '[ -d "$old" ] && mv "$app" "$app.failed" && mv "$old" "$app" && : > "$back" && { pkill -f "$app/Contents/MacOS/"; sleep 3; open -n "$app" --args "$@"; }'

/** The exit code and what was written, also when the command is not there. */
const runCommand = (command, args) => new Promise((resolve) => {
  childProcess.execFile(command, args, { encoding: 'utf8', timeout: 10 * 60 * 1000, windowsHide: true, maxBuffer: 16 * 1024 ** 2 }, (error, stdout, stderr) => {
    resolve({ code: error ? (typeof error.code === 'number' ? error.code : -1) : 0, stdout, stderr: stderr || error?.message || '' })
  })
})

const isWritable = (file) => {
  try { fs.accessSync(file, fs.constants.W_OK); return true } catch { return false }
}

const remove = (file) => {
  try { fs.rmSync(file, { recursive: true, force: true }) } catch { /* in use, the next time */ }
}

const plistValue = (plist, key) => (new RegExp(`<key>${key}</key>\\s*<string>([^<]*)</string>`).exec(plist) || [])[1]

/**
 * @param {object} host
 *   version, isPackaged, userData, resources (process.resourcesPath), execPath, args (without the program);
 *   endApps(): ends the uploaded apps and the watchdog, and resolves when they are gone; quit(): ends AVAkiOSC;
 *   relaunch(): starts this AVAkiOSC anew, for when the helper that should do that cannot be started.
 *   The rest is there for the tests.
 */
function createUpdater ({
  version, isPackaged, userData, resources, execPath, args, endApps, quit, relaunch,
  platform = process.platform, arch = process.arch, env = process.env, pid = process.pid,
  run = runCommand, spawn = childProcess.spawn, log = console.log, linuxFolder = LINUX_FOLDER, now = Date.now, lockFile = LOCK, poll = 2000,
  pkexec = PKEXEC, settle = 15 * 1000, startTries = 360, goneTries = 60 // half seconds that the restart waits
}) {
  const noteFile = path.join(userData, 'update.json')
  const downloads = path.join(userData, 'updates')
  const startedFile = path.join(userData, 'update-started')
  const rolledBackFile = path.join(userData, 'update-rolled-back')
  const bundle = platform === 'darwin' ? path.resolve(execPath, '../../..') : null
  const oldBundle = bundle && path.join(path.dirname(bundle), '.AVAkiOSC-old.app')
  const staging = bundle && path.join(path.dirname(bundle), '.AVAkiOSC-update')

  let kind = null // 'windows' | 'mac' | 'appimage' | 'deb' | 'unpacked'
  let scope = null // Windows: '/currentuser' | '/allusers'
  let reason = LOOKING
  let manifest = null // the last one that was read
  let checkedAt = null
  let state = 'idle'
  let progress = null
  let error = null
  let updatedFrom = null
  let endedAt = 0 // when the state became done or failed
  let checking = null
  let isInstalling = false

  // ── What this is ───────────────────────────────────────────────────────

  async function findWindowsScope () {
    // The setup program leaves its uninstaller in the folder, and the folder in the registry
    const folder = path.dirname(execPath)
    if (!fs.existsSync(path.join(folder, 'Uninstall AVAkiOSC.exe'))) return null
    const { stdout } = await run('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
      `[Console]::OutputEncoding = [Text.Encoding]::UTF8; foreach ($root in 'HKCU', 'HKLM') { "$root=" + (Get-ItemProperty ($root + ':\\${WINDOWS_KEY}') -ErrorAction SilentlyContinue).InstallLocation }`])
    for (const [root, option] of [['HKCU', '/currentuser'], ['HKLM', '/allusers']]) {
      const found = (new RegExp(`^${root}=(.+?)\\r?$`, 'm').exec(stdout) || [])[1]
      if (found && path.resolve(found).toLowerCase() === path.resolve(folder).toLowerCase()) return option
    }
    return null
  }

  async function findKind () {
    if (platform === 'win32') {
      scope = await findWindowsScope()
      return scope ? 'windows' : null
    }
    if (platform === 'darwin') return bundle.endsWith('.app') ? 'mac' : null
    if (env.APPIMAGE) return 'appimage'
    if (fs.existsSync(path.join(resources, 'update', 'unpacked'))) return 'unpacked'
    const { code, stdout } = await run('dpkg', ['-S', execPath])
    return code === 0 && stdout.startsWith('avakiosc:') ? 'deb' : null
  }

  /** Why this device cannot install, or null. */
  async function findReason () {
    if (!isPackaged) return NOT_INSTALLED
    kind ||= await findKind()
    if (!kind) return NOT_KNOWN
    if (kind === 'mac') {
      if (bundle.startsWith('/Volumes/') || bundle.includes('/AppTranslocation/')) return 'Move AVAkiOSC to the Applications folder first'
      if (!isWritable(path.dirname(bundle)) || !isWritable(bundle)) return 'This user may not change the folder of AVAkiOSC. Install the new version with its disk image'
    }
    if (kind === 'appimage') {
      let folder
      try { folder = path.dirname(fs.realpathSync(env.APPIMAGE)) } catch { return 'The file of this AppImage is no longer there' }
      if (!isWritable(folder)) return 'This user may not change the folder of the AppImage. Put the new version there by hand'
    }
    if (kind === 'deb' || kind === 'unpacked') {
      if (path.dirname(execPath) !== linuxFolder || !fs.existsSync(helper())) return NOT_ALLOWED
      if (!fs.existsSync(pkexec)) return NO_PKEXEC
      const { code } = await run('pkcheck', ['--action-id', ACTION, '--process', String(pid)])
      if (code !== 0) return NOT_ALLOWED
    }
    return null
  }

  /** Asked again at every check, because a session can become active, or a folder writable. */
  async function refresh () {
    try {
      reason = await findReason()
    } catch (e) {
      log(`[update] ${e.message}`)
      reason = NOT_KNOWN
    }
  }

  const helper = () => path.join(linuxFolder, 'resources', 'update', 'avakiosc-update')
  const fileKey = () => `${{ windows: 'win', mac: 'mac', appimage: 'appimage', unpacked: 'appimage', deb: 'deb' }[kind]}-${arch}`

  function canInstall () {
    if (reason) return reason
    if (manifest && core.isNewer(manifest.version, version) && !Object.hasOwn(manifest.files, fileKey())) {
      return `There is no package of ${manifest.version} for this device yet`
    }
    return true
  }

  // ── The note for the next start ────────────────────────────────────────

  function writeNote (to) {
    fs.mkdirSync(userData, { recursive: true })
    fs.writeFileSync(noteFile, JSON.stringify({ from: version, to, at: now() }))
  }

  function end (what, message = null, at = now()) {
    state = what
    error = message
    endedAt = at
    if (message) log(`[update] ${message}`)
  }

  /** What became of the update that the note is about. */
  function readOutcome () {
    let note = null
    try { note = JSON.parse(fs.readFileSync(noteFile, 'utf8')) } catch { /* there was none */ }
    const isRolledBack = fs.existsSync(rolledBackFile)
    remove(rolledBackFile)
    if (!note || !core.parseVersion(note.to) || !(now() - note.at < DAY && now() >= note.at - DAY)) return remove(noteFile)
    if (note.to === version) {
      updatedFrom = note.from
      end('done', null, note.at)
      log(`[update] updated from ${note.from} to ${version}`)
    } else if (core.isNewer(note.to, version)) {
      if (isRolledBack) end('failed', `The new version did not start. Version ${version} is back`, note.at)
      else end('failed', `${note.error || `Version ${note.to} was not installed`}. Version ${version} still runs`, note.at)
    }
  }

  function removeDownloads () {
    try {
      for (const name of fs.readdirSync(downloads)) remove(path.join(downloads, name))
    } catch { /* nothing was downloaded yet */ }
    if (bundle && isPackaged) remove(staging)
    if (env.APPIMAGE) remove(appImagePart())
  }

  /**
   * AVAkiOSC runs for a while: tells the script that restarted it, and only then is the version from before removed.
   * While an update is on its way, that one stays: it is kept again.
   */
  function confirm () {
    // Always, even when somebody has pressed Update meanwhile: the script would take this version back
    try {
      fs.mkdirSync(userData, { recursive: true })
      fs.writeFileSync(startedFile, version)
    } catch (e) {
      log(`[update] ${e.message}`)
    }
    if (isInstalling) return
    if (bundle && isPackaged) for (const folder of [oldBundle, `${bundle}.failed`]) remove(folder)
    if (env.APPIMAGE) remove(appImageOld())
  }

  /** At the start: what became of an update, and the downloads that are no longer needed. */
  function start () {
    setTimeout(confirm, settle).unref()
    // On Windows somebody can start AVAkiOSC while the helper works: its files and the note stay
    if (platform === 'win32' && isWindowsHelperRunning()) {
      isInstalling = true // at once: a check would remove the note
      installing()
      return refresh().then(followWindowsHelper)
    }
    readOutcome()
    removeDownloads()
    return refresh().then(followHelper)
  }

  const installedVersion = () => {
    try { return fs.readFileSync(path.join(resources, 'update', 'version'), 'utf8').trim() } catch { return null }
  }

  const untilEnded = async (isRunning) => {
    while (isRunning()) await new Promise((resolve) => setTimeout(resolve, poll))
  }

  function isWindowsHelperRunning () {
    try {
      const file = path.join(downloads, 'helper.lock')
      if (Date.now() - fs.statSync(file).mtimeMs > HELPER_SILENT) return false
      process.kill(Number(fs.readFileSync(file, 'utf8')) || -1, 0)
      return true
    } catch (e) {
      return e.code === 'EPERM'
    }
  }

  async function followWindowsHelper () {
    log('[update] an installation is still running')
    await untilEnded(isWindowsHelperRunning)
    // Mostly the setup program has ended this AVAkiOSC by now
    if (core.isNewer(installedVersion(), version)) {
      relaunch()
      return quit()
    }
    isInstalling = false
    state = 'idle'
    readOutcome()
    removeDownloads()
  }

  function isHelperRunning () {
    try {
      process.kill(Number(fs.readFileSync(lockFile, 'utf8')) || -1, 0)
      return true
    } catch (e) {
      return e.code === 'EPERM' // it belongs to root
    }
  }

  /**
   * AVAkiOSC can be started again while the root helper of the one before still installs: by the watchdog after a crash,
   * or by somebody. It may then run the old program on new files, so it starts once more when the helper has ended.
   */
  async function followHelper () {
    if ((kind !== 'deb' && kind !== 'unpacked') || !isHelperRunning()) return
    log('[update] an installation is still running')
    isInstalling = true
    installing()
    error = null
    await untilEnded(isHelperRunning)
    const installed = installedVersion()
    if (core.isNewer(installed, version)) {
      writeNote(installed)
      return restartProgram(execPath)
    }
    isInstalling = false
    state = error ? 'failed' : 'idle'
    endedAt = now()
  }

  // ── Check ──────────────────────────────────────────────────────────────

  function status () {
    if ((state === 'done' || state === 'failed') && now() - endedAt >= DAY) [state, error, updatedFrom] = ['idle', null, null]
    const latest = manifest?.version ?? null
    return {
      version,
      latest,
      available: core.isNewer(latest, version),
      notes_url: manifest?.notes_url ?? null,
      download_url: core.DOWNLOAD_PAGE,
      checked_at: checkedAt,
      state,
      progress,
      error,
      updated_from: updatedFrom,
      can_install: canInstall(),
      needs_confirmation: scope === '/allusers' ? CONFIRM : null
    }
  }

  async function ask () {
    state = 'checking'
    error = null
    updatedFrom = null
    remove(noteFile)
    await refresh()
    try {
      manifest = await core.fetchManifest()
    } catch (e) {
      error = e instanceof core.UpdateError ? e.message : `The check failed: ${e.message}`
    }
    checkedAt = new Date(now()).toISOString()
    state = 'idle'
  }

  async function check () {
    if (!isInstalling) {
      checking ||= ask().finally(() => { checking = null })
      await checking
    }
    return status()
  }

  // ── Install ────────────────────────────────────────────────────────────

  /** Answers when the request is accepted. The work goes on, status() tells how far. */
  async function install (wanted) {
    if (isInstalling) throw new Error('An update is already running')
    isInstalling = true
    try {
      await checking
      await refresh()
      if (!manifest || wanted !== manifest.version || !core.isNewer(wanted, version)) {
        throw new Error('This is not the newest version that is known. Check for updates first')
      }
      if (canInstall() !== true) throw new Error(canInstall())
    } catch (e) {
      isInstalling = false
      throw e
    }
    state = 'downloading'
    progress = 0
    error = null
    updatedFrom = null
    remove(noteFile)
    work(manifest).catch((e) => {
      progress = null
      isInstalling = false
      remove(noteFile)
      end('failed', e instanceof core.UpdateError ? e.message : `The update failed: ${e.message}`)
    })
    return { ok: true }
  }

  function work (wanted) {
    log(`[update] installing ${wanted.version} (${kind})`)
    if (kind === 'deb' || kind === 'unpacked') return installAsRoot()
    const file = core.fileFor(wanted, fileKey())
    return { windows: installWindows, mac: installMac, appimage: installAppImage }[kind](file, wanted.version)
  }

  async function fetchFile (file, target) {
    fs.mkdirSync(path.dirname(target), { recursive: true })
    core.needSpace(path.dirname(target), file.size * SPACE_FACTOR)
    await core.download(file, target, (done) => { progress = done })
  }

  const installing = () => {
    state = 'installing'
    progress = null
  }

  /** Starts a program that goes on when AVAkiOSC has ended. Rejects if it cannot be started. */
  const launch = (command, params, options) => new Promise((resolve, reject) => {
    const child = spawn(command, params, { detached: true, stdio: 'ignore', windowsHide: true, ...options })
    child.once('error', reject)
    child.once('spawn', () => {
      child.unref()
      resolve()
    })
  })

  function cleanEnv () {
    const clean = { ...env }
    // Of the AppImage that ran until now. The next one sets its own
    for (const name of ['APPIMAGE', 'APPDIR', 'ARGV0', 'OWD', 'ELECTRON_RUN_AS_NODE', 'AVAKIOSC_CRASHES']) delete clean[name]
    return clean
  }

  /**
   * Starts the helper, which waits for AVAkiOSC to end, then ends the apps and AVAkiOSC. The helper comes first: a
   * crash in between then leaves nothing dark. isSwapped: the files of the new version are in place already.
   */
  async function handOver (command, params, options, isSwapped = true) {
    let failure = null
    try {
      await launch(command, params, options)
    } catch (e) {
      if (!isSwapped) throw new core.UpdateError(`The update cannot be started: ${e.message}`)
      failure = e
    }
    await endApps() // the next AVAkiOSC needs their ports, and on Windows they run from the program folder
    if (failure) {
      // Only a new start brings the new version
      log(`[update] ${failure.message}`)
      relaunch()
    }
    quit()
  }

  const restart = (params) => handOver('/bin/sh', params, { cwd: os.homedir(), env: cleanEnv() })

  const restartProgram = (program) => restart(['-c', RESTART, 'avakiosc-update', String(pid), program, ...args])

  /** A file beside the AppImage, so that it can change places with it. */
  const besideAppImage = (name, otherwise) => {
    try {
      return path.join(path.dirname(fs.realpathSync(env.APPIMAGE)), name)
    } catch {
      return path.join(downloads, otherwise)
    }
  }
  const appImageOld = () => besideAppImage('.AVAkiOSC-old', 'AppImage.old')

  const appImagePart = () => besideAppImage('.AVAkiOSC-update.part', 'AppImage.part')

  async function installAppImage (file, to) {
    const target = fs.realpathSync(env.APPIMAGE) // autostart entries point to it, so its name stays
    const part = appImagePart()
    await fetchFile(file, part)
    installing()
    try {
      fs.chmodSync(part, 0o755)
      writeNote(to)
      // The one from before stays until the new one runs. A second name for it costs no space, where that works
      const old = appImageOld()
      remove(old)
      try { fs.linkSync(target, old) } catch { fs.copyFileSync(target, old) }
      fs.renameSync(part, target)
    } finally {
      remove(part)
    }
    await restart(['-c', RESTART_APPIMAGE, 'avakiosc-update', String(pid), startedFile, rolledBackFile, appImageOld(), target,
      String(startTries), String(goneTries), env.APPIMAGE, ...args])
  }

  async function installMac (file, to) {
    const zip = path.join(downloads, `AVAkiOSC-${to}.zip`)
    fs.mkdirSync(downloads, { recursive: true })
    core.needSpace(path.dirname(bundle), file.size * SPACE_FACTOR)
    await fetchFile(file, zip)
    installing()
    const fresh = path.join(staging, 'AVAkiOSC.app')
    try {
      remove(staging)
      fs.mkdirSync(staging)
      const { code, stderr } = await run('ditto', ['-x', '-k', zip, staging])
      if (code !== 0) throw new core.UpdateError(`The new version cannot be unpacked: ${stderr.trim()}`)
      let plist = ''
      try { plist = fs.readFileSync(path.join(fresh, 'Contents', 'Info.plist'), 'utf8') } catch { /* refused below */ }
      if (plistValue(plist, 'CFBundleIdentifier') !== APP_ID || plistValue(plist, 'CFBundleShortVersionString') !== to) {
        throw new core.UpdateError(`The download is not AVAkiOSC ${to}. Nothing was installed`)
      }
      writeNote(to)
      remove(oldBundle)
      fs.renameSync(bundle, oldBundle)
      try {
        fs.renameSync(fresh, bundle)
      } catch (e) {
        fs.renameSync(oldBundle, bundle)
        throw e
      }
    } finally {
      remove(staging)
      remove(zip)
    }
    await restart(['-c', RESTART_MAC, 'avakiosc-update', String(pid), startedFile, rolledBackFile, bundle, oldBundle, String(startTries), ...args])
  }

  async function installWindows (file, to) {
    const setup = path.join(downloads, `AVAkiOSC-Setup-${to}.exe`)
    await fetchFile(file, setup)
    installing()
    const node = path.join(downloads, 'node.exe')
    const script = path.join(downloads, 'win-helper.js')
    const jobFile = path.join(downloads, 'job.json')
    fs.copyFileSync(path.join(resources, 'node', 'node.exe'), node)
    fs.copyFileSync(path.join(resources, 'update', 'win-helper.js'), script)
    // The setup program that installed this version, kept by electron-builder. The way back if the new one fails
    const stored = path.join(env.LOCALAPPDATA || '', 'avakiosc-updater', 'installer.exe')
    let previous = null
    if (env.LOCALAPPDATA && fs.existsSync(stored)) {
      previous = path.join(downloads, 'previous-setup.exe')
      fs.copyFileSync(stored, previous)
    }
    const options = ['/S', '--updated', scope]
    writeNote(to)
    fs.writeFileSync(jobFile, JSON.stringify({
      pid, exe: execPath, args, cwd: os.homedir(), note: noteFile, from: version, version: to, runOnce: RUN_ONCE,
      setup: [setup, ...options], previous: previous && [previous, ...options]
    }))
    await handOver(node, [script, jobFile], { cwd: downloads, env: cleanEnv() }, false)
  }

  /** The .deb and the unpacked program belong to root. The helper downloads and checks on its own. */
  function installAsRoot () {
    return new Promise((resolve, reject) => {
      const child = spawn('pkexec', [helper()], { stdio: ['ignore', 'pipe', 'ignore'], cwd: '/' })
      let rest = ''
      let to = null
      let failure = null
      child.stdout.setEncoding('utf8')
      child.stdout.on('data', (data) => {
        const lines = (rest + data).split('\n')
        rest = lines.pop()
        for (const line of lines) {
          let message
          try { message = JSON.parse(line) } catch { continue }
          if (message.error) failure = String(message.error)
          if (core.parseVersion(message.version)) to = message.version
          if (message.state === 'downloading') progress = message.progress
          if (message.state === 'installing') {
            installing()
            // From here on the files change, and whatever starts AVAkiOSC next should say how it ended
            try { writeNote(to) } catch (e) { log(`[update] ${e.message}`) }
          }
        }
      })
      child.on('error', (e) => reject(new core.UpdateError(e.code === 'ENOENT' ? NOT_ALLOWED : e.message)))
      child.on('close', (code) => {
        if (code === 0 && to) return resolve(restartProgram(execPath))
        // 126 and 127: pkexec did not let it run
        reject(new core.UpdateError(failure || (code === 126 || code === 127 ? NOT_ALLOWED : `The update failed (${code})`)))
      })
    })
  }

  return { start, check, install, status, canInstall }
}

module.exports = { createUpdater, NOT_INSTALLED }
