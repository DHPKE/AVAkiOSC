'use strict'

// What a page may ask the computer for. Has no dependency on Electron.

// The kiosk browser allows these as well, and videos and streams need some of them
const HARMLESS = ['fullscreen', 'pointerLock', 'keyboardLock', 'clipboard-sanitized-write', 'mediaKeySystem',
  'persistent-storage', 'background-sync', 'local-network-access', 'local-network', 'loopback-network',
  // 0.2.5 gave these to every page: show control, screens that stay on, and logins of pages inside pages
  'midi', 'midiSysex', 'screen-wake-lock', 'speaker-selection', 'storage-access', 'top-level-storage-access',
  'sensors', 'idle-detection', 'window-management', 'automatic-fullscreen']

/** Camera, microphone, location, notifications and all the rest only if allowed_permissions names it */
const isPermitted = (name, allowed = []) => HARMLESS.includes(name) || allowed.includes(name)

/** @param {() => string[]} getAllowed */
function applyPermissions (session, getAllowed, log = console.warn) {
  const refused = new Set() // each is logged once, as pages ask again and again
  function ask (name) {
    const isAllowed = isPermitted(name, getAllowed())
    if (!isAllowed && !refused.has(name)) {
      refused.add(name)
      log(`[window] refused to a page: ${name}. To allow it, add it to allowed_permissions in the config file`)
    }
    return isAllowed
  }
  session.setPermissionRequestHandler((_contents, name, callback) => callback(ask(name)))
  // Only asks how things are, also without a page that wants it
  session.setPermissionCheckHandler((_contents, name) => isPermitted(name, getAllowed()))
}

module.exports = { isPermitted, applyPermissions }
