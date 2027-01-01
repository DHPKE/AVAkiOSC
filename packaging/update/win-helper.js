'use strict'

// Installs an update on Windows while AVAkiOSC is not running. Runs with a copy of the included node.exe from a folder
// of the user, because the installer ends everything that runs from the program folder. Whatever happens, it starts
// AVAkiOSC again at the end: a kiosk must not stay dark. The argument is a JSON file that says what to do. While it
// works, Windows has a note to start it once more at the next logon (--resume), in case somebody ends it.
const fs = require('fs')
const path = require('path')
const { spawn, spawnSync } = require('child_process')

const TIMES = { quit: 60 * 1000, setup: 15 * 60 * 1000, appear: 60 * 1000, step: 500, beat: 10 * 1000 }
const UNINSTALLER = 'Uninstall AVAkiOSC.exe' // the setup program writes it after the program
const STILL_RUNNING = 'it did not finish'

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

const isAlive = (pid) => {
  try { process.kill(pid, 0); return true } catch (e) { return e.code === 'EPERM' }
}

async function waitFor (isDone, limit, step) {
  const end = Date.now() + limit
  while (!isDone()) {
    if (Date.now() > end) return false
    await sleep(step)
  }
  return true
}

/** What still runs from the program folder, such as an app that took long to end. */
function endLeftovers (folder) {
  if (process.platform !== 'win32') return
  const inside = `${folder}\\`.replace(/'/g, "''")
  spawnSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
    `Get-CimInstance Win32_Process | ? { $_.Path -and $_.Path.StartsWith('${inside}', 'CurrentCultureIgnoreCase') } | % { Stop-Process -Id $_.ProcessId -Force }`],
  { windowsHide: true, timeout: 30000, stdio: 'ignore' })
}

/**
 * The exit code, or a text if it did not end. It is left running then: ending an installer halfway is worse.
 * /D tells the setup program the folder, which the one before may have removed from the registry. NSIS reads it
 * to the end of the line, so it comes last and without quotes, and Node must not add any.
 */
function runSetup ([command, ...args], folder, limit) {
  const quote = (text) => /\s/.test(text) ? `"${text}"` : text
  const isWindows = process.platform === 'win32'
  return new Promise((resolve) => {
    let child
    try {
      child = spawn(command, [...(isWindows ? args.map(quote) : args), `/D=${folder}`],
        { stdio: 'ignore', detached: true, ...(isWindows && { windowsVerbatimArguments: true, argv0: `"${command}"` }) })
    } catch (e) {
      return resolve(e.message)
    }
    const timer = setTimeout(() => { child.unref(); resolve(STILL_RUNNING) }, limit)
    child.on('error', (e) => { clearTimeout(timer); resolve(e.message) })
    child.on('exit', (code) => { clearTimeout(timer); resolve(code ?? 'it was ended') })
  })
}

function writeError (note, message) {
  try {
    const content = JSON.parse(fs.readFileSync(note, 'utf8'))
    fs.writeFileSync(note, JSON.stringify({ ...content, error: message }))
  } catch { /* AVAkiOSC still tells from its version that the update did not happen */ }
}

/** Windows runs a value of RunOnce at the next logon, and removes it. */
function noteForLogon (entry, isWanted) {
  if (!entry || process.platform !== 'win32') return
  const command = `"${process.execPath}" "${__filename}" --resume`
  if (isWanted && command.length > 260) return // longer ones are not run
  const what = isWanted ? ['add', entry.key, '/v', entry.name, '/t', 'REG_SZ', '/d', command, '/f'] : ['delete', entry.key, '/v', entry.name, '/f']
  spawnSync('reg.exe', what, { windowsHide: true, timeout: 30000, stdio: 'ignore' })
}

async function main (jobFile, isResumed) {
  let job
  try { job = JSON.parse(fs.readFileSync(jobFile, 'utf8')) } catch { return }
  const times = { ...TIMES, ...job.times }
  const folder = path.dirname(job.exe)
  const isComplete = () => fs.existsSync(job.exe) && fs.existsSync(path.join(folder, UNINSTALLER))
  const installed = () => {
    try { return fs.readFileSync(path.join(folder, 'resources', 'update', 'version'), 'utf8').trim() } catch { return null }
  }
  // Tells an AVAkiOSC that is started now that the downloads are in use. Written again and again, because after a
  // restart of the computer another process may have the same number
  const lock = path.join(path.dirname(jobFile), 'helper.lock')
  const beat = () => { try { fs.writeFileSync(lock, String(process.pid)) } catch { /* only the lock */ } }
  beat()
  const heart = setInterval(beat, times.beat)
  try {
    noteForLogon(job.runOnce, true)
    if (isResumed) {
      // Somebody ended the helper, or the computer. job.pid may be any program by now
      if (!isComplete()) await runSetup(job.previous || job.setup, folder, times.setup)
      if (job.version && installed() !== job.version) writeError(job.note, 'The update was interrupted')
    } else {
      if (!await waitFor(() => !isAlive(job.pid), times.quit, times.step)) {
        try { process.kill(job.pid) } catch { /* it is gone */ }
      }
      // Only a folder that the setup program made: everything that runs from it is ended
      if (fs.existsSync(path.join(folder, UNINSTALLER))) endLeftovers(folder)
      await sleep(times.step)
      const result = await runSetup(job.setup, folder, times.setup)
      // The old version is removed before the new one is written. If that went wrong, the installer of the old one is
      // still there. Not while the new one still writes
      // A complete installation of the version from before was not touched, such as after a refused question of Windows
      const isMissed = job.version && installed() !== job.version
      const isWrong = !isComplete() || (result === 0 && isMissed && installed() !== job.from)
      if (result !== STILL_RUNNING && isWrong && job.previous) await runSetup(job.previous, folder, times.setup)
      if (result !== 0 || isWrong || isMissed) writeError(job.note, `The installer did not finish the update (${result})`)
    }
  } catch (e) {
    writeError(job.note, `The update failed: ${e.message}`)
  } finally {
    // Before the start: the new AVAkiOSC takes a lock for an update that still runs
    clearInterval(heart)
    fs.rmSync(lock, { force: true })
    noteForLogon(job.runOnce, false)
    if (await waitFor(() => fs.existsSync(job.exe), times.appear, times.step)) {
      const env = { ...process.env }
      delete env.ELECTRON_RUN_AS_NODE
      spawn(job.exe, job.args, { detached: true, stdio: 'ignore', cwd: job.cwd, env }).on('error', (e) => writeError(job.note, e.message)).unref()
    } else {
      writeError(job.note, 'AVAkiOSC is no longer installed. Run its setup program again')
    }
  }
}

const here = () => path.join(__dirname, 'job.json')
// Windows opens a window for what it starts at the logon, which somebody could close: go on without one
if (process.argv[2] === '--resume') spawn(process.execPath, [__filename, '--resumed'], { detached: true, stdio: 'ignore', windowsHide: true }).unref()
else if (process.argv[2] === '--resumed') main(here(), true)
else main(process.argv[2], false)
