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
}
