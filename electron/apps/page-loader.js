'use strict'

// Shows pages in the kiosk window. The page of an app is only loaded once the app really answers with it: after a
// start that takes a while, and Node-RED first answers "Cannot GET /..." before its dashboard is there.
const http = require('http')
const { allowPlayer, hideLogin, isStream, pageOf } = require('../streams.js')

const INTERVAL = 1000
const TIMEOUT = 10000
const MAX_REDIRECTS = 5
const MAX_DELAY = 30000
const LOAD_TIMEOUT = 2 * 60000
const ERROR_PAGE_TIME = 100

/** Some servers only have the page for browsers. */
const HEADERS = { Accept: 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8' }

/** Returns '' when the page is there, otherwise what is wrong. */
function probe (url, redirects = 0) {
  return new Promise((resolve) => {
    const request = http.get(url, { timeout: TIMEOUT, headers: HEADERS }, (response) => {
      response.destroy()
      const { statusCode: status, headers } = response
      if (status >= 300 && status < 400 && headers.location && redirects < MAX_REDIRECTS) {
        let target
        try { target = new URL(headers.location, url) } catch { return resolve('The app redirects to an address that is not valid') }
        return resolve(target.protocol === 'http:' ? probe(target.href, redirects + 1) : '')
      }
      resolve(isError(status) ? `The app answers with error ${status} for ${new URL(url).pathname}` : '')
    })
    request.on('timeout', () => request.destroy())
    request.on('error', () => resolve('The app does not answer yet'))
  })
}

const isError = (status) => status === 404 || status >= 500

const pathOf = (url) => { try { return new URL(url).pathname } catch { return '/' } }
const hostOf = (url) => { try { return new URL(url).host || 'AVAkiOSC' } catch { return 'AVAkiOSC' } }

const escape = (text) => String(text).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]))

const waitingPage = (name, text = 'Starting…') => 'data:text/html;charset=utf-8,' + encodeURIComponent(`<!DOCTYPE html><meta charset="utf-8"><title>${escape(name)}</title>
<style>body{margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2vh;background:#0d1117;color:#e5e7eb;font-family:system-ui,sans-serif}
h1{margin:0;font-size:4vw;font-weight:600}p{margin:0;font-size:1.6vw;color:#7d9ab5}
i{width:4vw;height:4vw;border:.4vw solid #253040;border-top-color:#128FCF;border-radius:50%;animation:t 1s linear infinite}@keyframes t{to{transform:rotate(1turn)}}</style>
<i></i><h1>${escape(name)}</h1><p id="s">${escape(text)}</p>`)

class PageLoader {
  /** @param {() => import('electron').BrowserWindow | null} getWindow  @param {() => import('./manager.js').AppManager} getApps */
  constructor (getWindow, getApps) {
    Object.assign(this, { getWindow, getApps, wait: null, url: null, failures: 0 })
  }

  /** Follows errors of the pages. Call it for every new window. */
  attach (window) {
    window.webContents.on('did-navigate', (_e, url, status) => {
      clearTimeout(this.loadTimer)
      if (isError(status)) this.recover(url, `The server answers with error ${status} for ${pathOf(url)}`)
      else if (this.url && /^(http|file)/.test(url)) {
        this.failures = 0
        if (this.wait && this.wait.isWebsite) this.stopWaiting() // it was loaded again in another way
      }
    })
    window.webContents.on('did-fail-load', (_e, code, _text, url, isMainFrame) => {
      if (!isMainFrame || code === -3) return // -3: another page was loaded instead
      clearTimeout(this.loadTimer)
      this.recover(url, url.startsWith('file:') ? 'The page cannot be loaded' : undefined)
    })
    // The address changed without a load, such as only after the #: no 'did-navigate' says that it is there
    window.webContents.on('did-navigate-in-page', (_e, _url, isMainFrame) => {
      if (isMainFrame) clearTimeout(this.loadTimer)
    })
  }

  /** The app that has this page. Not for its streams, which the player waits for. */
  findApp (url) {
    return isStream(url) ? undefined : this.getApps().find(url)
  }

  /** Loads the page again after an error. The error may be on another page, that somebody went to from there. */
  recover (url, reason = 'The server does not answer yet') {
    if (!this.url || this.wait) return
    // The app may answer the browser in another way than probe(), so this must not go round in circles
    const delay = Math.min(INTERVAL * 2 ** ++this.failures, MAX_DELAY)
    const name = this.findApp(this.url)
    if (name) return this.waitFor(name, this.url, delay)
    if (this.failures === 1) console.warn(`[nav] ${hideLogin(url)} failed, trying ${hideLogin(this.url)} until it works`)
    const wait = { isWebsite: true }
    wait.timer = setTimeout(() => {
      this.wait = null
      this.load(this.url)
    }, delay)
    this.wait = wait
    // Not while the browser still puts up its own error page, which would replace this one
    setTimeout(() => {
      const window = this.getWindow()
      if (this.wait !== wait || !window || window.isDestroyed()) return
      window.loadURL(waitingPage(hostOf(url), reason)).catch(() => {})
    }, ERROR_PAGE_TIME)
  }

  /** Loads an app's page again after the app has started again. */
  onStarted (name) {
    if (this.url && !this.wait && this.findApp(this.url) === name) this.show(this.url)
  }

  /** Something else is on screen now. */
  cancel () {
    this.stopWaiting()
    clearTimeout(this.loadTimer)
    this.url = null
  }

  stopWaiting () {
    if (this.wait) clearTimeout(this.wait.timer)
    this.wait = null
  }

  show (url) {
    this.cancel()
    this.failures = 0
    this.url = url
    const name = this.findApp(url)
    if (name) this.waitFor(name, url)
    else this.load(url)
  }

  load (url) {
    const window = this.getWindow()
    if (!window || window.isDestroyed()) return
    allowPlayer(window.webContents.session, isStream(url))
    window.loadURL(pageOf(url)).catch(() => {}) // attach() follows the errors, and Electron logs them
    // Chromium waits for good for a server that accepts the connection and does not answer
    clearTimeout(this.loadTimer)
    this.loadTimer = setTimeout(() => { if (!window.isDestroyed()) this.recover(url) }, LOAD_TIMEOUT)
    this.loadTimer.unref()
  }

  waitFor (name, url, delay = 0) {
    const wait = { timer: null }
    this.wait = wait
    let isShown = false
    const attempt = async () => {
      try {
        const problem = await probe(url)
        if (this.wait !== wait) return // another page was asked for
        if (problem) this.getApps().getUrl(name) // may notice that the app listens elsewhere, and then shows that page
        if (this.wait !== wait) return
        if (!problem) {
          this.wait = null
          return this.load(url)
        }
        const text = this.describe(name, problem)
        if (!isShown) this.load(waitingPage(name, text))
        isShown = true
        this.tell(text)
      } catch (e) {
        if (e.message !== wait.error) console.warn(`[nav] ${wait.error = e.message}`)
      }
      if (this.wait === wait) wait.timer = setTimeout(attempt, INTERVAL)
    }
    if (!delay) return attempt()
    this.load(waitingPage(name, this.describe(name, 'Starting…'))) // such as switched off, which is known at once
    isShown = true
    wait.timer = setTimeout(attempt, delay)
  }

  describe (name, problem) {
    if (!this.getApps().mayRun(name)) return 'Apps are switched off in the WebAdmin'
    return { inactive: 'The app is stopped', failed: 'The app keeps crashing. Its log is in the WebAdmin' }[this.getApps().getState(name)] || problem
  }

  tell (text) {
    const window = this.getWindow()
    if (!window || window.isDestroyed()) return
    window.webContents.executeJavaScript(`{const s=document.getElementById('s');if(s&&location.protocol==='data:')s.textContent=${JSON.stringify(text)}}`).catch(() => {})
  }
}

module.exports = { PageLoader, probe, escape }
