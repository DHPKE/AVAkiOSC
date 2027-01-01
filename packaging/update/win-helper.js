'use strict'

// Installs an update on Windows while AVAkiOSC is not running. Runs with a copy of the included node.exe from a folder
// of the user, because the installer ends everything that runs from the program folder. Whatever happens, it starts
// AVAkiOSC again at the end: a kiosk must not stay dark. The only argument is a JSON file that says what to do.
const fs = require('fs')
const path = require('path')
const { spawn, spawnSync } = require('child_process')

const TIMES = { quit: 60 * 1000, setup: 15 * 60 * 1000, appear: 60 * 1000, step: 500 }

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

/** The exit code, or a text if it did not end. It is left running then: ending an installer halfway is worse. */
function runSetup ([command, ...args], limit) {
  return new Promise((resolve) => {
    let child
    try {
      child = spawn(command, args, { stdio: 'ignore', detached: true })
    } catch (e) {
      return resolve(e.message)
    }
    const timer = setTimeout(() => { child.unref(); resolve('it did not finish') }, limit)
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

async function main (jobFile) {
  const job = JSON.parse(fs.readFileSync(jobFile, 'utf8'))
  const times = { ...TIMES, ...job.times }
  const folder = path.dirname(job.exe)
  try {
    if (!await waitFor(() => !isAlive(job.pid), times.quit, times.step)) {
      try { process.kill(job.pid) } catch { /* it is gone */ }
    }
    // Only a folder that the setup program made: everything that runs from it is ended
    if (fs.existsSync(path.join(folder, 'Uninstall AVAkiOSC.exe'))) endLeftovers(folder)
    await sleep(times.step)
    const result = await runSetup(job.setup, times.setup)
    // The old version is removed before the new one is written. If that went wrong, the installer of the old one is still there
    if (!fs.existsSync(job.exe) && job.previous) await runSetup(job.previous, times.setup)
    if (result !== 0) writeError(job.note, `The installer did not finish the update (${result})`)
  } catch (e) {
    writeError(job.note, `The update failed: ${e.message}`)
  } finally {
    if (await waitFor(() => fs.existsSync(job.exe), times.appear, times.step)) {
      const env = { ...process.env }
      delete env.ELECTRON_RUN_AS_NODE
      spawn(job.exe, job.args, { detached: true, stdio: 'ignore', cwd: job.cwd, env }).on('error', (e) => writeError(job.note, e.message)).unref()
    } else {
      writeError(job.note, 'AVAkiOSC is no longer installed. Run its setup program again')
    }
  }
}

main(process.argv[2])
