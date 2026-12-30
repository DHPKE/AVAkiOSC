'use strict'

// Prepares uploaded apps, for the Electron app and for the Debian WebAdmin. Run it with the Node.js of the apps:
//   node app-tool.js open <upload> <fileName> <work>    unpacks into <work>/app, writes <work>/spec.json
//   node app-tool.js install <work> [<app>]             installs the modules, output is the log
//   node app-tool.js describe <work> <app> <prebuilt>   writes <work>/spec.json for an app that has none, only reads the app
// Errors for the user are in <work>/error.txt, with the exit code 1.
const fs = require('fs')
const path = require('path')
const { installApp } = require('./app-install.js')
const { openSource, describeInstalled } = require('./app-source.js')
const { findUsed } = require('./app-data.js')

const readSpec = (work) => JSON.parse(fs.readFileSync(path.join(work, 'spec.json'), 'utf8'))
const writeSpec = (work, spec) => fs.writeFileSync(path.join(work, 'spec.json'), JSON.stringify(spec, null, 2))

async function main ([command, ...args]) {
  if (command === 'open') {
    const [upload, fileName, work] = args
    writeSpec(work, openSource(upload, fileName, work))
  } else if (command === 'install') {
    const app = args[1] || path.join(args[0], 'app')
    const spec = await installApp(app, readSpec(args[0]))
    writeSpec(args[0], { ...spec, used: findUsed(app, spec) })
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
