'use strict'

// Where the window goes that replaces another one, such as for "restart". Has no dependency on Electron.

/**
 * @param {Electron.BrowserWindow} old
 * @param {boolean} isKiosk  whether the new window fills a screen
 * @param {{ getDisplayMatching: Function }} displays  the screen module of Electron
 * @returns {{ x: number, y: number, width?: number, height?: number }} for the options of the new window
 */
function placeFor (old, isKiosk, displays) {
  const wasKiosk = old.isKiosk() || old.isFullScreen()
  if (!isKiosk && !wasKiosk) return old.getNormalBounds()
  // A minimized window is nowhere
  const { x, y } = displays.getDisplayMatching(old.isMinimized() ? old.getNormalBounds() : old.getBounds()).bounds
  return { x, y }
}

module.exports = { placeFor }
