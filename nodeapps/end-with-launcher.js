'use strict'

// Loaded into the Node.js processes of a start script on Windows. There, taskkill only ends the processes that it finds
// at that moment, and an app that npm starts just then would stay behind with its port.
const { isMainThread } = require('worker_threads')

const launcher = Number(process.env.AVAKIOSC_LAUNCHER)
if (launcher && isMainThread) {
  setInterval(() => {
    try { process.kill(launcher, 0) } catch (e) { if (e.code === 'ESRCH') process.exit(1) }
  }, 500).unref()
}
