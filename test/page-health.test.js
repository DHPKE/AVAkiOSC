'use strict'

const assert = require('assert/strict')
const { EventEmitter } = require('events')
const { beforeEach, afterEach, mock, test } = require('node:test')
const { endWhenHung } = require('../electron/page-health.js')

let contents, ended, answers
const pass = async (checks) => {
  for (let i = 0; i < checks; i++) {
    mock.timers.tick(1000)
    await new Promise((resolve) => setImmediate(resolve))
  }
}

beforeEach(() => {
  mock.timers.enable({ apis: ['setInterval'] })
  ended = 0
  answers = true
  contents = Object.assign(new EventEmitter(), {
    isDestroyed: () => false,
    isDevToolsOpened: () => false,
    forcefullyCrashRenderer: () => { ended++ },
    mainFrame: { executeJavaScript: () => answers ? Promise.resolve(0) : new Promise(() => {}) }
  })
  endWhenHung(contents, { interval: 1000, missed: 4, log () {} })
})
afterEach(() => mock.timers.reset())

test('leaves a page alone that answers, also with an error', async () => {
  await pass(20)
  contents.mainFrame.executeJavaScript = () => Promise.reject(new Error('x'))
  await pass(20)
  contents.mainFrame.executeJavaScript = () => { throw new Error('no frame') }
  await pass(20)
  assert.equal(ended, 0)
})

test('ends a page that hangs, and the next one too', async () => {
  answers = false
  await pass(4)
  assert.equal(ended, 0)
  await pass(1)
  assert.equal(ended, 1)
  await pass(5)
  assert.equal(ended, 2)
})

test('starts from the beginning for another page', async () => {
  answers = false
  await pass(4)
  contents.emit('did-navigate')
  await pass(4)
  assert.equal(ended, 0)
  answers = true
  contents.emit('did-navigate')
  await pass(20)
  assert.equal(ended, 0)
})

test('does not end a page at a breakpoint', async () => {
  answers = false
  contents.isDevToolsOpened = () => true
  await pass(20)
  assert.equal(ended, 0)
})

test('leaves a hanging page alone while the watchdog is switched off', async () => {
  let isOn = false
  contents.removeAllListeners()
  mock.timers.reset()
  mock.timers.enable({ apis: ['setInterval'] })
  endWhenHung(contents, { interval: 1000, missed: 4, log () {}, isOn: () => isOn })
  answers = false
  await pass(20)
  assert.equal(ended, 0)
  isOn = true
  await pass(5)
  assert.equal(ended, 1)
})
