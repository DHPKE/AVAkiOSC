'use strict'

// What is on the screen: a page, black after "stop", or the test picture. Holds the address that a person would type
// and the timer that returns to the home page. Has no dependency on Electron.
const { checkUrl } = require('./config')
const { PLAYER, isStream, hideLogin } = require('./streams')

const MAX_TIMEOUT = 2 ** 31 - 1 // setTimeout fires at once if it is longer

/** Nothing covers the page. The desktop app passes the screensaver */
const NO_COVER = { isShown: () => false, lift: () => {} }

/**
 * @param {object} kiosk
 *   config(): the settings. homeUrl(). hasWindow(), openWindow(), renewWindow(): the browser window, opened without a page.
 *   show(url): loads a page. showTest(): loads the test picture. reload(). cover: { isShown(), lift() }
 */
function createScreen ({ config, homeUrl, hasWindow, openWindow, renewWindow, show, showTest, reload, cover = NO_COVER, log = console.log }) {
  let current = null // the address, also the one under the test picture
  let seen = null // where the page went from there by itself
  let shown = 'page' // 'page' | 'black' | 'test'
  let isStopped = false
  let isStoppedBelow = false // the test picture covers a stopped screen
  let timer = null

  function scheduleReset () {
    clearTimeout(timer)
    const { test_mode: isTest, reset_time: seconds } = config()
    // After "stop" the screen stays black, and in test mode the picture stays
    if (!hasWindow() || isTest || isStopped || !seconds) return
    timer = setTimeout(() => {
      if (cover.isShown()) return // the screensaver stays until somebody is there
      // It connects again by itself, and would only be interrupted
      if (isStream(current) && current === homeUrl()) return scheduleReset()
      log('[reset] auto-reset to home')
      goto(homeUrl())
    }, Math.min(seconds * 1000, MAX_TIMEOUT))
  }

  function set (url, what) {
    current = url
    seen = null
    shown = what
  }

  /** Loads what should be there, also in a new window. */
  function showCurrent () {
    if (!hasWindow()) return
    if (shown === 'test') showTest()
    else show(current || homeUrl())
  }

  /** Shows a page, and opens the browser first if it is closed. */
  function goto (address) {
    const url = checkUrl(address)
    if (!hasWindow()) openWindow()
    cover.lift()
    isStopped = false
    set(url, url === 'about:blank' ? 'black' : 'page')
    scheduleReset()
    show(url)
    log(`[nav] → ${hideLogin(url)}`)
  }

  return {
    goto,
    showCurrent,
    scheduleReset,

    /** Loads a page beneath the screensaver, which stays. */
    below (address) {
      const url = checkUrl(address)
      isStopped = false
      set(url, url === 'about:blank' ? 'black' : 'page')
      clearTimeout(timer)
      show(url)
      log(`[nav] → ${hideLogin(url)}`)
    },

    /** A reload at a set time: a screensaver over the page stays. */
    refresh () {
      if (!hasWindow()) return
      reload()
      scheduleReset()
      log('[nav] reload')
    },

    /** At the start, and when somebody asks for the window again. */
    start () {
      if (!isStopped) set(current || homeUrl(), config().test_mode ? 'test' : 'page')
      showCurrent()
      scheduleReset()
    },

    /** A black page until the next command that shows one. A closed browser stays closed. */
    stop () {
      cover.lift()
      isStopped = true
      set('about:blank', 'black')
      scheduleReset()
      if (hasWindow()) show(current)
    },

    /** A new browser window, with the address, the test picture, or the home page. */
    restart (address) {
      const { test_mode: isTest } = config()
      const url = address ? checkUrl(address) : null
      cover.lift()
      isStopped = false
      if (url) set(url, url === 'about:blank' ? 'black' : 'page')
      else if (isTest) set(current || homeUrl(), 'test')
      else set(homeUrl(), 'page')
      renewWindow()
      showCurrent()
      scheduleReset()
    },

    reload () {
      cover.lift()
      if (!hasWindow()) {
        openWindow()
        if (!isStopped) set(current || homeUrl(), config().test_mode ? 'test' : 'page')
        showCurrent()
      } else reload()
      scheduleReset()
      log('[nav] reload')
    },

    /** After the test mode was switched. Switching off only matters while the picture is on the screen. */
    setTest (isOn) {
      if (isOn) {
        cover.lift()
        if (shown !== 'test') isStoppedBelow = isStopped
        isStopped = false
        current = current || homeUrl()
        shown = 'test'
        showCurrent()
      } else if (shown === 'test') {
        isStopped = isStoppedBelow
        set(current || homeUrl(), current === 'about:blank' ? 'black' : 'page')
        showCurrent()
      }
      scheduleReset()
    },

    /** The home page is another one now. Neither the test picture nor the black page give way to it. */
    homeChanged () {
      if (shown === 'test' || isStopped) return
      if (hasWindow()) goto(homeUrl())
      else set(homeUrl(), 'page')
    },

    /** The app that loads at the start is not that anymore. What is on the screen stays. */
    keep () {
      current = current || homeUrl()
    },

    /** An app listens on another port now. */
    move (change) {
      if (current) current = change(current)
      if (seen) seen = change(seen)
    },

    /** The page went somewhere else by itself, such as by a link or a redirect. */
    visited (url) {
      if (shown === 'page' && /^(https?|file):/i.test(url) && !url.startsWith(PLAYER)) seen = url
    },

    /** The address that a person would type, also of the page under the test picture. null while the browser is closed */
    url: () => hasWindow() ? seen || current : null,

    /** 'page', 'black', 'test', 'screensaver', or null while the browser is closed */
    what () {
      if (!hasWindow()) return null
      return cover.isShown() ? 'screensaver' : shown
    },

    close: () => clearTimeout(timer)
  }
}

module.exports = { createScreen }
