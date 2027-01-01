'use strict'

// Puts the official Node.js next to the packaged app, so that a kiosk needs no internet to run its apps.
const fs = require('fs')
const path = require('path')
const { installRuntime } = require('../electron/apps/runtime.js')

const ARCHS = { 1: 'x64', 3: 'arm64' } // electron-builder's numbers

exports.default = async ({ appOutDir, arch, electronPlatformName, packager }) => {
  if (!ARCHS[arch]) throw new Error(`Unknown architecture ${arch}: there is no Node.js to include`)
  const resources = electronPlatformName === 'darwin'
    ? path.join(appOutDir, `${packager.appInfo.productFilename}.app`, 'Contents', 'Resources')
    : path.join(appOutDir, 'resources')
  const dir = path.join(resources, 'node')
  await installRuntime(dir, { platform: electronPlatformName, arch: ARCHS[arch] })
  // Headers and manuals. node-gyp downloads the headers when it needs them
  for (const name of ['include', 'share', 'CHANGELOG.md']) fs.rmSync(path.join(dir, name), { recursive: true, force: true })

  // The Update function: the root helper of Linux cannot read the version inside app.asar
  const update = path.join(resources, 'update')
  fs.writeFileSync(path.join(update, 'version'), `${packager.appInfo.version}\n`)
  // A checkout on Windows knows no rights of files, and what root runs must not be writable by others
  if (electronPlatformName === 'linux') {
    fs.chmodSync(update, 0o755)
    for (const name of fs.readdirSync(update)) fs.chmodSync(path.join(update, name), name === 'avakiosc-update' ? 0o755 : 0o644)
    // The .deb takes the rule of polkit straight from the source. One that others may write would give them root
    const policy = path.join(packager.projectDir, 'packaging', 'update', 'com.dhpke.avakiosc.update.policy')
    fs.chmodSync(policy, 0o644)
    if (fs.statSync(policy).mode & 0o022) throw new Error('Build from a Linux file system: the rights of files cannot be set here')
  }
}
