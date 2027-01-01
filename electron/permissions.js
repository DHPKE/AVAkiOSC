'use strict'

// What a page may ask the computer for. Has no dependency on Electron.

// The kiosk browser allows these as well, and videos and streams need some of them
const HARMLESS = ['fullscreen', 'pointerLock', 'keyboardLock', 'clipboard-sanitized-write', 'mediaKeySystem',
  'persistent-storage', 'background-sync', 'local-network-access', 'local-network', 'loopback-network']

/** Camera, microphone, location, notifications and all the rest only if allowed_permissions names it */
const isPermitted = (name, allowed = []) => HARMLESS.includes(name) || allowed.includes(name)

/** @param {() => string[]} getAllowed */
function applyPermissions (session, getAllowed) {
  session.setPermissionRequestHandler((_contents, name, callback) => callback(isPermitted(name, getAllowed())))
  session.setPermissionCheckHandler((_contents, name) => isPermitted(name, getAllowed()))
}

module.exports = { isPermitted, applyPermissions }
