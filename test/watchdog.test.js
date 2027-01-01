'use strict'

const { test, beforeEach, afterEach } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { spawn } = require('child_process')

const TIMES = { beat: 200, missed: 5, delay: 100, maxDelay: 400 }
let dir, log, script

/** Starts a program that is watched. It writes a line for every start, then does what the file "todo" says. */
beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-dog-'))
  log = path.join(dir, 'log')
  script = path.join(dir, 'app.js')
  fs.writeFileSync(log, '')
  fs.writeFileSync(script, `
    const fs = require('fs'), dir = ${JSON.stringify(dir)}
    const end = require(${JSON.stringify(path.join(__dirname, '../electron/watchdog.js'))}).watch({ dir, command: process.execPath, args: [__filename], log () {}, times: ${JSON.stringify(TIMES)}, hangs: () => !fs.existsSync(dir + '/rest') })
    fs.appendFileSync(dir + '/log', process.pid + ' ' + (process.env.AVAKIOSC_CRASHES || 0) + '\\n')
    setInterval(() => {
      let todo; try { todo = fs.readFileSync(dir + '/todo', 'utf8'); fs.rmSync(dir + '/todo') } catch { return }
      if (todo === 'crash') process.kill(process.pid, 'SIGKILL')
      if (todo === 'hang') for (;;);
      if (todo === 'quit') { end(); setTimeout(() => process.exit(), 100) }
    }, 50)
    setTimeout(() => process.exit(), 25000)`)
  spawn(process.execPath, [script], { stdio: 'ignore' })
})

const starts = () => fs.readFileSync(log, 'utf8').split('\n').filter(Boolean).map((line) => line.split(' ').map(Number))
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const tell = (todo) => { // in one step, or the program may read it while it is still empty
  fs.writeFileSync(path.join(dir, 'new'), todo)
  fs.renameSync(path.join(dir, 'new'), path.join(dir, 'todo'))
}

async function until (check, what) {
  for (let i = 0; i < 100; i++) {
    if (check()) return
    await sleep(100)
  }
  assert.fail(`Timeout: ${what}`)
}

afterEach(async () => {
  tell('quit')
  await until(() => !fs.existsSync(path.join(dir, 'todo')) || !isRunning(), 'end')
  await sleep(500)
  fs.rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 })
})

function isRunning () {
  try { return process.kill(starts().at(-1)[0], 0) } catch { return false }
}

test('starts again after every crash, and counts them', async () => {
  for (const count of [1, 2]) {
    await until(() => starts().length === count, `start ${count}`)
    await sleep(700) // until the watchdog is there
    tell('crash')
  }
  await until(() => starts().length === 3, 'third start')
  assert.deepEqual(starts().map(([, crashes]) => crashes), [0, 1, 2])
})

test('ends one that hangs, and starts it again', async () => {
  await until(() => starts().length === 1, 'start')
  await sleep(700)
  const [[pid]] = starts()
  tell('hang')
  await until(() => starts().length === 2, 'second start')
  assert.throws(() => process.kill(pid, 0))
})

test('does not start it again when it was closed on purpose', async () => {
  await until(() => starts().length === 1, 'start')
  await sleep(700)
  tell('quit')
  await until(() => !isRunning(), 'end')
  await sleep(1500)
  assert.equal(starts().length, 1)
})

test('while switched off, leaves one that hangs alone, and still starts it after a crash', async () => {
  fs.writeFileSync(path.join(dir, 'rest'), '')
  await until(() => starts().length === 1, 'start')
  await sleep(700)
  const [[pid]] = starts()
  tell('hang')
  await sleep(2500)
  assert.equal(starts().length, 1)
  process.kill(pid, 'SIGKILL') // a crash
  await until(() => starts().length === 2, 'second start')
})
