'use strict'

// What this computer can do: true, or a sentence that says why not. The same names as on the Linux kiosk.
const { NEEDS_RIGHTS } = require('./network')
const { NOT_INSTALLED } = require('./update')

const PLATFORMS = { win32: 'windows', darwin: 'mac' }

const platformName = (platform = process.platform) => PLATFORMS[platform] || 'linux'

function getFeatures ({ platform = process.platform, hasNetworkManager = false, mayChangeNetwork = true, update = NOT_INSTALLED } = {}) {
  const network = platform !== 'linux'
    ? 'Change the IP address in the settings of this computer'
    : !hasNetworkManager ? 'Needs NetworkManager' : mayChangeNetwork || NEEDS_RIGHTS
  return {
    launch_at_login: true,
    quit: true,
    always_on_top: true,
    hide_cursor: true,
    disable_touch: true,
    disable_keyboard: true,
    screensaver: true,
    rotation: 'Turn the screen in the display settings of this computer',
    keyboard: 'Use the on-screen keyboard of this computer',
    network,
    hardware_video: 'The browser decides this by itself here',
    install_node: 'Included in AVAkiOSC',
    update
  }
}

module.exports = { platformName, getFeatures }
