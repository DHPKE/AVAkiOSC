'use strict'

// When the screensaver comes and goes, as on the Linux kiosk (activate_screensaver and watch_screensaver in
// app/avakiosc.py). Has no dependency on Electron: overlay.js lays the page over the window.
const { isStream } = require('./streams')

const RELEASE_MS = 400 // after the last input of the wake-up, until the page gets input again
const HELD_MS = 5000 // the end of a touch can get lost
const RELEASES = ['mouseUp', 'keyUp', 'touchEnd', 'touchCancel', 'pointerUp', 'pointerCancel']
// Chromium sends these also when nothing has happened but the page below a pointer that lies still
const NOT_INPUT = ['mouseEnter', 'mouseLeave', 'contextMenu', 'undefined']

/** What is held down by this input, or null. */
function heldBy ({ type, button, keyCode }) {
  if (/^mouse(Down|Up)$/.test(type)) return `mouse ${button}`
  if (/^(rawKeyDown|keyDown|keyUp)$/.test(type)) return `key ${keyCode}`
  if (/^touch(Start|End|Cancel)$/.test(type)) return 'touch'
  return null
}

/**
 * @param {object} kiosk
 *   config(): the settings. homeUrl(). screen: see screen.js. query(): the address of the screensaver page.
 *   overlay: { open(url): a promise for "it is painted", load(url), fade(), close() }.
 *   systemIdle(): seconds without input on this computer. isOnlyWindow(): whether nothing but input in the window
 *   counts right now. now(): milliseconds that no clock change moves.
 */
function createScreensaver ({ config, homeUrl, screen, query, overlay, systemIdle, isOnlyWindow = () => false, now = () => performance.now(), log = console.log }) {
  let cover = 'none' // 'none' | 'shown' | 'waking': invisible, and still takes the input of the wake-up
  // Stays after a command has shown a page: that one is not covered again until somebody has been there
  let isActive = false
  let activeSince = 0
  let wokenAt = -Infinity // the last end of the screensaver: counts as input
  let lastInput = now() // in the window
  let hasSystemIdle = false // Wayland, and X without the screensaver extension, always say 0
  let opened = ''
  let place = null // of the mouse pointer
  let releaseTimer = null
  const held = new Set()

  const seconds = (since) => (now() - since) / 1000

  function close () {
    clearTimeout(releaseTimer)
    if (cover === 'none') return
    cover = 'none'
    held.clear()
    overlay.close()
  }

  /** Switched off, or the screen is black. */
  function end () {
    const wasCovering = cover === 'shown'
    close()
    isActive = false
    if (wasCovering) screen.scheduleReset()
  }

  function releaseSoon () {
    clearTimeout(releaseTimer)
    releaseTimer = setTimeout(close, held.size ? HELD_MS : RELEASE_MS)
  }

  /** Somebody is there. */
  function wake () {
    isActive = false
    wokenAt = now()
    if (cover !== 'shown') return
    cover = 'waking'
    overlay.fade()
    releaseSoon()
    screen.scheduleReset()
    log('[screensaver] ended')
  }

  function activate () {
    const home = homeUrl()
    const current = screen.url()
    isActive = true
    activeSince = now()
    // A stream takes the place of the screensaver
    if (isStream(current) || isStream(home)) {
      if (!isStream(current)) screen.below(home)
      return
    }
    cover = 'shown'
    place = null
    held.clear()
    opened = query()
    log('[screensaver] started')
    const since = activeSince
    // The start page is loaded when it cannot be seen anymore
    overlay.open(opened).then(() => {
      if (cover === 'shown' && activeSince === since) screen.below(homeUrl())
    }).catch((e) => log(`[screensaver] ${e.message}`))
  }

  /** Once a second, and after a change of the settings. */
  function tick () {
    const { screensaver_enabled: isOn, screensaver_timeout: timeout, test_mode: isTest } = config()
    const what = screen.what()
    if (what === null) return close() // the browser is closed
    if (what === 'black') wokenAt = now()
    if (!isOn || what === 'black') return end()
    const system = systemIdle()
    if (system >= 5) hasSystemIdle = true
    if (!isActive) {
      const own = seconds(lastInput)
      const idle = Math.min(hasSystemIdle ? Math.min(system, own) : own, seconds(wokenAt))
      if (idle >= timeout && !isTest) activate()
      return
    }
    // Input that the window did not get, such as on another screen or in another program
    if (hasSystemIdle && !isOnlyWindow() && system < seconds(activeSince) - 2) return wake()
    if (cover === 'shown' && query() !== opened) overlay.load(opened = query()) // other pictures
  }

  return {
    tick,

    /** Every input in the window or on the screensaver, as Electron reports it. */
    input (event) {
      const { type } = event
      if (NOT_INPUT.includes(type)) return
      if (type === 'mouseMove' || type === 'pointerMove') {
        const next = `${event.globalX ?? event.x},${event.globalY ?? event.y}`
        const isMoved = place !== null && place !== next
        place = next
        if (!isMoved) return
      }
      lastInput = now()
      const what = heldBy(event)
      if (what) {
        if (RELEASES.includes(type)) held.delete(what)
        else held.add(what)
      }
      if (cover === 'waking') {
        if (!/Move$|Update$/.test(type)) releaseSoon()
      } else if (isActive) wake()
    },

    /** The page is covered. Then also keys must not reach it while the input of the wake-up is not over */
    isShown: () => cover === 'shown',
    isBlocking: () => cover !== 'none',

    /** The return timer has shown the home page: the screensaver may come again, as on the Linux kiosk. */
    rearm () {
      isActive = false
    },

    /** A command shows a page. It stays until somebody has been there. */
    lift () {
      close()
    },

    /** After a change of screensaver_enabled or screensaver_timeout, the idle time starts anew. */
    changed (isTimingNew) {
      if (isTimingNew) wokenAt = now()
      tick()
    },

    close
  }
}

module.exports = { createScreensaver }
