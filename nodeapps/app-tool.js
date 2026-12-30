'use strict'

// Prepares uploaded apps, for the Electron app and for the Debian WebAdmin. Run it with the Node.js of the apps:
//   node app-tool.js open <upload> <fileName> <work>    unpacks into <work>/app, writes <work>/spec.json
//   node app-tool.js install <work> [<app>]             installs the modules, output is the log
//   node app-tool.js describe <work> <app> <prebuilt>   writes <work>/spec.json for an app that has none, only reads the app
// Errors for the user are in <work>/error.txt, with the exit code 1.
const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')
const { installApp } = require('./app-install.js')
const { openSource, describeInstalled } = require('./app-source.js')
const { findUsed, writeFile } = require('./app-data.js')

const readSpec = (work) => JSON.parse(fs.readFileSync(path.join(work, 'spec.json'), 'utf8'))
const writeSpec = (work, spec) => writeFile(path.join(work, 'spec.json'), JSON.stringify(spec, null, 2))

/** The version before is deleted after this one was installed, so a power cut must not leave empty files here. */
function flush (dir) {
  if (process.platform !== 'win32') return spawnSync('sync')
  for (const entry of fs.readdirSync(dir, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile()) continue
    try {
      const file = fs.openSync(path.join(entry.parentPath, entry.name), 'r+')
      try { fs.fsyncSync(file) } finally { fs.closeSync(file) }
    } catch { /* cannot be written, so it is not new */ }
  }
}

async function main ([command, ...args]) {
  if (command === 'open') {
    const [upload, fileName, work] = args
    writeSpec(work, openSource(upload, fileName, work))
  } else if (command === 'install') {
    const app = args[1] || path.join(args[0], 'app')
    const spec = await installApp(app, readSpec(args[0]))
    writeSpec(args[0], { ...spec, used: findUsed(app, spec) })
    flush(app)
    console.log('Install finished.')
  } else if (command === 'describe') {
    const [work, app, prebuilt] = args
    writeSpec(work, describeInstalled(app, prebuilt))
  } else {
    throw new Error(`Unknown command: ${command}`)
  }
}

const argv = process.argv.slice(2)
main(argv).catch((e) => {
  const work = argv[0] === 'open' ? argv[3] : argv[1]
  console.error(e.message)
  try { fs.writeFileSync(path.join(work, 'error.txt'), e.message) } catch { /* the message above has to do */ }
  process.exitCode = 1
})
