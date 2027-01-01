'use strict'

// The screensaver page as a view of its own over the page of the window. It gets all input while it is there.
const { WebContentsView } = require('electron')

const NO_CURSOR = '*,*::before,*::after{cursor:none!important}'
const INVISIBLE = 'html,body{background:transparent!important}body{opacity:0!important}'
const RELOAD_MS = 1000

/** @param {object} kiosk  window(): the browser window. onInput(event). log(...) */
function createOverlay ({ window, onInput, log = console.log }) {
  let view = null
  let host = null
  let address = '' // of the page that the view is to show

  function fit () {
    if (!view || host.isDestroyed()) return
    const [width, height] = host.getContentSize()
    view.setBounds({ x: 0, y: 0, width, height })
  }
  const EVENTS = ['resize', 'enter-full-screen', 'leave-full-screen', 'maximize', 'unmaximize', 'show']

  function load (url) {
    if (!view) return Promise.resolve()
    address = url
    // A page that cannot be loaded leaves the view black, which covers as well
    return view.webContents.loadURL(url).catch((e) => log(`[screensaver] ${e.message}`))
  }

  function close () {
    if (!view) return
    const old = view
    view = null
    const contents = old.webContents
    if (!host.isDestroyed()) {
      for (const event of EVENTS) host.removeListener(event, fit)
      host.webContents.setBackgroundThrottling(true)
      const wasFocused = !contents.isDestroyed() && contents.isFocused()
      host.contentView.removeChildView(old)
      // Keys go to the page again. Not for a window in the background, which this could raise
      if (wasFocused || host.isFocused()) host.webContents.focus()
    }
    if (!contents.isDestroyed()) contents.close() // the view does not free it by itself
  }

  return {
    open (url) {
      close()
      host = window()
      view = new WebContentsView({ webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false, transparent: true } })
      view.setBackgroundColor('#000000')
      // Chromium takes a covered page for hidden. So its video and timers go on, as on the Linux kiosk. It still
      // draws no frames: animations made with requestAnimationFrame wait until the screensaver goes
      host.webContents.setBackgroundThrottling(false)
      host.contentView.addChildView(view)
      fit()
      for (const event of EVENTS) host.on(event, fit)
      const contents = view.webContents
      contents.on('input-event', (_e, input) => onInput(input))
      contents.on('dom-ready', () => { contents.insertCSS(NO_CURSOR, { cssOrigin: 'user' }).catch(() => {}) })
      contents.on('will-navigate', (e) => e.preventDefault())
      contents.setWindowOpenHandler(() => ({ action: 'deny' }))
      contents.on('render-process-gone', (_e, { reason }) => {
        if (reason === 'clean-exit') return
        log(`[screensaver] the page ended: ${reason}`)
        setTimeout(() => { if (view && view.webContents === contents && !contents.isDestroyed()) load(address) }, RELOAD_MS)
      })
      if (host.isFocused()) contents.focus()
      return load(url)
    },

    load,

    /** Invisible at once, and still in the way of the input. */
    fade () {
      if (!view) return
      view.setBackgroundColor('#00000000')
      view.webContents.insertCSS(INVISIBLE, { cssOrigin: 'user' }).catch(() => {})
    },

    close
  }
}

module.exports = { createOverlay }
