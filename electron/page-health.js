'use strict'

// Notices pages that hang. Electron only does while somebody touches the screen or types.

const INTERVAL = 30 * 1000
const MISSED = 4 // checks, so two minutes. Counted, because the time also goes on while the computer sleeps

/** Ends the process of a page that does not answer for a while. 'render-process-gone' follows. */
function endWhenHung (contents, { interval = INTERVAL, missed = MISSED, log = console.error, isOn = () => true } = {}) {
  let question = 0
  let isWaiting = false
  let misses = 0
  const reset = () => {
    question++ // the last one may never be answered
    isWaiting = false
    misses = 0
  }

  const timer = setInterval(() => {
    if (contents.isDestroyed()) return clearInterval(timer)
    if (!isOn() || contents.isDevToolsOpened()) return reset() // switched off, or it may stand at a breakpoint
    if (isWaiting) {
      if (++misses < missed) return
      reset()
      log('[window] the page does not respond')
      return contents.forcefullyCrashRenderer()
    }
    const id = ++question
    const onAnswer = () => { if (id === question) reset() }
    isWaiting = true
    // Not contents.executeJavaScript(), which waits until the page has loaded
    try { contents.mainFrame.executeJavaScript('0').then(onAnswer, onAnswer) } catch { reset() } // there is no page just now
  }, interval)

  contents.on('did-navigate', reset)
  contents.on('render-process-gone', reset)
  contents.once('destroyed', () => clearInterval(timer))
}

module.exports = { endWhenHung }
