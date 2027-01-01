'use strict'

// Runs in every page and every frame before their own scripts: mouse pointer, touch, and the dialogs that only a
// person at the computer could close. Message boxes are switched off for the whole window (disableDialogs).
const { contextBridge, ipcRenderer, webFrame } = require('electron')

const CHANNEL = 'avakiosc:page-settings'
const NO_CURSOR = '*,*::before,*::after{cursor:none!important}'
const NO_TOUCH = '*,*::before,*::after{touch-action:none!important}'

let settings = ipcRenderer.sendSync(CHANNEL) || {}
const styles = {}

function style (name, css, isOn) {
  if (isOn && !styles[name]) styles[name] = webFrame.insertCSS(css, { cssOrigin: 'user' })
  if (!isOn && styles[name]) {
    webFrame.removeInsertedCSS(styles[name])
    delete styles[name]
  }
}

function apply () {
  style('cursor', NO_CURSOR, settings.hide_cursor)
  style('touch', NO_TOUCH, settings.disable_touch)
}

ipcRenderer.on(CHANNEL, (_event, next) => {
  settings = next
  apply()
})

// A touch comes as touch events, as pointer events, and as the mouse events and the click that follow from them
const fromTouch = (event) => event.type.startsWith('touch') || event.pointerType === 'touch' ||
  (!event.pointerType && !!event.sourceCapabilities?.firesTouchEvents)

const block = (event) => {
  if (!settings.disable_touch || !fromTouch(event)) return
  event.preventDefault()
  event.stopImmediatePropagation()
}

for (const type of ['touchstart', 'touchend', 'touchmove', 'touchcancel', 'pointerdown', 'pointerup', 'pointermove',
  'pointercancel', 'pointerover', 'pointerout', 'pointerenter', 'pointerleave', 'mousedown', 'mouseup', 'mousemove',
  'mouseover', 'mouseout', 'click', 'dblclick', 'auxclick', 'contextmenu']) {
  window.addEventListener(type, block, { capture: true, passive: false })
}

// A file dialog would stay on the screen of the kiosk
window.addEventListener('click', (event) => {
  const target = event.composedPath()[0]
  if (settings.kiosk && target && target.tagName === 'INPUT' && target.type === 'file') event.preventDefault()
}, true)

/** In the world of the page, whose own functions these are. */
function replaceDialogs (isKiosk, isSuppressed) {
  // As if cancelled. Electron would throw, and in frames it puts its own function there after this script, which has
  // to be ignored. A page's own function counts: its scripts run as document.currentScript, or after the loading.
  // Configurable, so that a page can still have a "const prompt" of its own
  if (isSuppressed) {
    let prompt = () => null
    const set = (value) => { if (document.currentScript || document.readyState !== 'loading') prompt = value }
    Object.defineProperty(window, 'prompt', { get: () => prompt, set, enumerable: true, configurable: true })
  }
  if (!isKiosk) return
  window.print = () => {}
  // This script does not run in an empty frame that a page makes for printing. The page reaches it through here
  for (const type of [HTMLIFrameElement, HTMLFrameElement]) {
    const property = Object.getOwnPropertyDescriptor(type.prototype, 'contentWindow')
    const get = function () {
      const frame = property.get.call(this)
      try { frame.print = window.print } catch { /* another website, where this script runs itself */ }
      return frame
    }
    Object.defineProperty(type.prototype, 'contentWindow', { ...property, get })
  }
  for (const name of ['showOpenFilePicker', 'showSaveFilePicker', 'showDirectoryPicker']) {
    if (window[name]) window[name] = () => Promise.reject(new DOMException('The user aborted a request.', 'AbortError'))
  }
  // Also for a field that is not part of the page, whose click no listener sees
  for (const method of ['click', 'showPicker']) {
    const real = HTMLInputElement.prototype[method]
    if (!real) continue
    HTMLInputElement.prototype[method] = function () {
      if (this.type !== 'file') return real.apply(this, arguments)
    }
  }
}

contextBridge.executeInMainWorld({ func: replaceDialogs, args: [!!settings.kiosk, !!settings.suppress_dialogs] })
apply()
