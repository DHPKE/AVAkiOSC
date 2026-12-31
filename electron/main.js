'use strict'

const { app, BrowserWindow, Menu, powerSaveBlocker, session } = require('electron')
const path  = require('path')
const fs    = require('fs')
const os    = require('os')
const http  = require('http')
const dgram = require('dgram')
const { isIPv4 } = require('net')
const { execFileSync, execFile } = require('child_process')
const { Server: OscServer } = require('node-osc')
const { Bonjour } = require('bonjour-service')
const { AppManager } = require('./apps/manager')
const { PageLoader, escape } = require('./apps/page-loader')
const { createAppRoutes } = require('./apps/routes')
const { hideLogin, isStream } = require('./streams')
const { endWhenHung } = require('./page-health')
const { watch } = require('./watchdog')
const { DEFAULTS, parseBool, checkUrl, cleanConfig, loadConfig, saveConfig: writeConfig, isSame, checkSignature } = require('./config')

const PORT_RETRY = 10 * 1000
const HANG_TIMEOUT = 30 * 1000
const GPU_RETRY = 60 * 60 * 1000
const CACHE_INTERVAL = 10 * 60 * 1000
const MAX_CACHE = 500 * 1024 * 1024
const MAX_MEMORY = Math.min(os.totalmem() / 2, 4 * 1024 ** 3)
const DAY = 24 * 60 * 60
const NETWORK_INTERVAL = 60 * 1000
const UPLOAD_TIMEOUT = 60 * 60 * 1000 // a large package over a slow network
const MAX_TIMEOUT = 2 ** 31 - 1 // setTimeout fires at once if it is longer
const MAX_BODY = 1024 * 1024

// Without these, Electron shows an error box over the kiosk and waits for somebody to close it
process.on('uncaughtException', (e) => console.error('[app]', e))
process.on('unhandledRejection', (e) => console.error('[app]', e))
// When the terminal is gone, logging that a line could not be written would fail as well, without end
for (const output of [process.stdout, process.stderr]) output.on('error', () => {})

// A scrollbar would be a grey bar on the kiosk. Pages still scroll by touch, wheel and keys
app.commandLine.appendSwitch('hide-scrollbars')
// After a crash of the graphics process, such as during the update of a driver, pages would get no WebGL for a while
app.commandLine.appendSwitch('disable-domain-blocking-for-3d-apis')

// ── Config ─────────────────────────────────────────────────────────────────

let cfg = { ...DEFAULTS }
let configFilePath = null

function readConfig () {
  const userDataPath = path.join(app.getPath('userData'), 'config.yaml')
  const loaded = loadConfig([process.env.AVAKIOSC_CONFIG, userDataPath, '/etc/avakiosc/config.yaml'].filter(Boolean))
  cfg = loaded.config
  configFilePath = loaded.path || userDataPath // writable without root
  console.log(loaded.path ? `[config] loaded: ${loaded.path}` : '[config] using defaults')
}

function saveConfig () {
  if (writeConfig(configFilePath, cfg)) console.log(`[config] saved: ${configFilePath}`)
}

// ── State ──────────────────────────────────────────────────────────────────

let mainWindow      = null
let oscServer       = null
let udpSock         = null
let bonjour         = null
let resetTimer      = null
let currentUrl      = null
let keyboardBlocker      = null
let blurRefocusHandler   = null
let scheduleTimer        = null  // fires at the next minute to check reload_schedules
let lastMinute           = 0     // the last minute that was checked
let ntpTimer             = null  // periodic NTP sync
let apps                 = null  // uploaded Node.js apps and Node-RED flows

const pages = new PageLoader(() => mainWindow, () => apps)

let isQuitting = false
let endWatchdog = null // set while the watchdog runs

/** How often the watchdog had to start AVAkiOSC again. Not for an AVAkiOSC that this one starts. */
const crashes = Number(process.env.AVAKIOSC_CRASHES) || 0
delete process.env.AVAKIOSC_CRASHES

const logged = new Set()
setInterval(() => logged.clear(), 60 * 60 * 1000)

/** For what anybody on the network can cause as often as they like. */
function warnOnce (message) {
  const text = message.slice(0, 300)
  if (logged.has(text) || logged.size >= 200) return
  logged.add(text)
  console.warn(text)
  if (logged.size === 200) console.warn('[app] too many different warnings, the next ones are not logged for up to an hour')
}

/** Calls listen() again until the port is free: that must not keep the kiosk from starting. */
function keepListening (name, server, address, listen) {
  let isListening = false
  let lastError = ''
  server.on('listening', () => {
    isListening = true
    console.log(`[${name}] listening on ${address}`)
  })
  server.on('error', (e) => {
    if (e.message !== lastError) console.error(`[${name}] ${lastError = e.message}`)
    if (!isListening) setTimeout(() => { if (!isQuitting) listen() }, PORT_RETRY)
  })
}

// ── Helpers ────────────────────────────────────────────────────────────────

function getLocalIPs () {
  const result = []
  for (const ifaces of Object.values(os.networkInterfaces())) {
    for (const iface of ifaces) {
      if (!iface.internal && iface.family === 'IPv4') result.push(iface.address)
    }
  }
  return result
}

// Split a nmcli terse line on unescaped ':' (values with ':' are escaped as '\:')
function parseTerseFields (line) {
  const fields = []
  let cur = ''
  for (let i = 0; i < line.length; i++) {
    if (line[i] === '\\' && i + 1 < line.length && line[i + 1] === ':') {
      cur += ':'
      i++
    } else if (line[i] === ':') {
      fields.push(cur)
      cur = ''
    } else {
      cur += line[i]
    }
  }
  fields.push(cur)
  return fields
}

function getNetworkInterfaces () {
  if (process.platform !== 'linux') return []
  try {
    const out = execFileSync('nmcli', ['-t', '-f', 'NAME,DEVICE,STATE', 'con', 'show', '--active'],
      { encoding: 'utf8', timeout: 5000 })
    const result = []
    for (const line of out.trim().split('\n')) {
      if (!line) continue
      const fields = parseTerseFields(line)
      if (fields.length < 3) continue
      const [name, device, state] = fields
      if (!device || device === '--') continue
      if (!state.includes('activated')) continue
      if (device === 'lo' || device.startsWith('virbr') || device.startsWith('docker') || device.startsWith('br-')) continue
      try {
        const detail = execFileSync('nmcli',
          ['-t', '-f', 'IP4.ADDRESS,IP4.GATEWAY,IP4.DNS,ipv4.method', 'con', 'show', name],
          { encoding: 'utf8', timeout: 5000 })
        const ipMatch     = detail.match(/^IP4\.ADDRESS\[1\]:(.+)$/m)
        const gwMatch     = detail.match(/^IP4\.GATEWAY:(.+)$/m)
        const dnsMatch    = detail.match(/^IP4\.DNS\[1\]:(.+)$/m)
        const methodMatch = detail.match(/^ipv4\.method:(.+)$/m)
        const address = ipMatch ? ipMatch[1].trim() : ''
        const slashIdx = address.lastIndexOf('/')
        const ip     = slashIdx >= 0 ? address.slice(0, slashIdx) : address
        const prefix = slashIdx >= 0 ? address.slice(slashIdx + 1) : '24'
        const method = methodMatch ? methodMatch[1].trim() : 'auto'
        result.push({
          connection: name,
          device,
          mode:    method === 'manual' ? 'manual' : 'auto',
          address: ip     || '',
          prefix:  prefix || '24',
          gateway: gwMatch  ? gwMatch[1].trim().replace(/^--$/, '')  : '',
          dns:     dnsMatch ? dnsMatch[1].trim().replace(/^--$/, '')  : ''
        })
      } catch { /* skip */ }
    }
    return result
  } catch {
    return []
  }
}

/** Without a domain, such as the .local that macOS adds. */
const getHostname = () => os.hostname().split('.')[0]

function getStatus () {
  return {
    active:           !!(mainWindow && !mainWindow.isDestroyed()),
    url:              currentUrl,
    home:             getHomeUrl(),
    reset_interval:   cfg.reset_time,
    mdns_name:        cfg.mdns_name,
    hostname:         getHostname(),
    ip_addresses:     getLocalIPs(),
    osc_port:         cfg.osc_port,
    udp_text_port:    cfg.udp_text_port,
    web_port:         cfg.web_port,
    hide_cursor:      cfg.hide_cursor,
    disable_touch:    cfg.disable_touch,
    disable_keyboard: cfg.disable_keyboard,
    test_mode:        cfg.test_mode,
    always_on_top:    cfg.always_on_top,
    launch_at_login:  cfg.launch_at_login,
    watchdog:         cfg.watchdog,
    crashes,
    needs_signature:  !!cfg.hmac_secret,
    ntp_server:       cfg.ntp_server,
    reload_schedules: cfg.reload_schedules
  }
}

// ── Home page ──────────────────────────────────────────────────────────────

/** The page that the kiosk loads at the start: the website, or the page of the chosen app. */
function getHomeUrl () {
  if (cfg.start_mode !== 'app') return cfg.start_url
  const url = apps && apps.names().includes(cfg.start_app) && apps.getUrl(cfg.start_app)
  return url || cfg.start_url // the app was deleted
}

/**
 * Changes what loads at the start. An app has to have a page, and starts with AVAkiOSC from now on.
 * The one that loaded there before no longer does, unless the address of the website is its page.
 */
function setHome (changes, isForced = false) {
  const { start_mode: mode = cfg.start_mode, start_app: name = cfg.start_app, start_page: page } = changes
  if (!['website', 'app'].includes(mode)) throw new Error('start_mode must be website or app')
  // The form also sends the address while an app is chosen, and it may be empty then
  const url = changes.start_url === undefined || (mode === 'app' && !changes.start_url) ? cfg.start_url : checkUrl(changes.start_url)
  if (mode === 'app' && (isForced || page !== undefined || mode !== cfg.start_mode || name !== cfg.start_app)) {
    if (!name) throw new Error('Choose an app')
    const { current, page: oldPage } = apps.check(name)
    if (page !== undefined) apps.setPage(name, page)
    if (!apps.getUrl(name)) {
      apps.setPage(name, oldPage)
      throw new Error(`${name} has no page. Enter one, such as /dashboard`)
    }
    apps.setAutostart(name, true)
    if (current && apps.mayRun(name) && apps.getState(name) === 'inactive') apps.start(name)
  }
  const before = getHomeApp()
  if (before && before !== (mode === 'app' ? name : apps.find(url)) && apps.names().includes(before)) apps.setAutostart(before, false)
  Object.assign(cfg, { start_mode: mode, start_app: name, start_url: url })
}

/** The name of the app that loads at the start, if one does. */
const getHomeApp = () => cfg.start_mode === 'app' ? cfg.start_app : ''

// ── Navigation ─────────────────────────────────────────────────────────────

function navigate (address) {
  const url = checkUrl(address)
  currentUrl = url
  scheduleReset()
  pages.show(url)
  console.log(`[nav] → ${hideLogin(url)}`)
}

/** Shows again what should be on the screen. Leaves the reset timer alone, so that it also ends a page that keeps crashing. */
function showCurrent () {
  if (cfg.test_mode) loadTestMode()
  else pages.show(currentUrl || getHomeUrl())
}

function reload () {
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.reload()
  scheduleReset()
  console.log('[nav] reload')
}

function clearData () {
  if (!mainWindow || mainWindow.isDestroyed()) return
  const ses = mainWindow.webContents.session
  ses.clearCache()
  ses.clearStorageData()
  console.log('[nav] cache + storage cleared')
}

/** The cache of Chromium grows without an end, also with --disk-cache-size, and would fill the disk over the years. */
async function limitCache () {
  try {
    const { defaultSession } = session
    if (await defaultSession.getCacheSize() <= MAX_CACHE) return
    await defaultSession.clearCache() // no logins or data of the pages
    console.log('[app] the cache was full and is empty again')
  } catch (e) {
    warnOnce(`[app] cache: ${e.message}`)
  }
}

/** Some pages, and the graphics process, slowly need more memory. Not more than once a day, as a page may need that much. */
function limitMemory () {
  const used = app.getAppMetrics().reduce((sum, { memory }) => sum + memory.workingSetSize * 1024, 0)
  if (used < MAX_MEMORY || process.uptime() < DAY) return
  console.warn(`[app] uses ${Math.round(used / 1024 ** 2)} MB, starting again`)
  restartApp()
}

/** Shows an app on the kiosk, for the commands "/app name" (OSC) and "app name" (UDP). */
function showApp (name) {
  const url = apps.names().includes(name) && apps.getUrl(name)
  if (url) navigate(url)
  else warnOnce(`[apps] no app with a page is called ${JSON.stringify(name)}`)
}

function scheduleReset () {
  clearTimeout(resetTimer)
  if (cfg.test_mode || !cfg.reset_time) return // navigate() would end the test mode
  resetTimer = setTimeout(() => {
    // It connects again by itself, and would only be interrupted
    if (isStream(currentUrl) && currentUrl === getHomeUrl()) return scheduleReset()
    console.log('[reset] auto-reset to home')
    navigate(getHomeUrl())
  }, Math.min(cfg.reset_time * 1000, MAX_TIMEOUT))
}

// ── NTP sync ───────────────────────────────────────────────────────────────

/**
 * Sync system time from an NTP server.
 * On Linux: uses `ntpdate -u` (falls back to `sntp` if not available).
 * On macOS: uses `sntp` (bundled with macOS).
 * On Windows: uses `w32tm /resync`.
 * A non-zero exit is logged but does not throw.
 */
let isSyncing = false

function syncNtp (server) {
  const host = server.trim()
  if (!host) return
  if (!/^[\w.:][\w.:-]*$/.test(host)) return console.warn('[ntp] ntp_server is not the name of a server')
  console.log(`[ntp] syncing from ${host}`)
  let cmd, args
  if (process.platform === 'win32') {
    cmd = 'w32tm'
    args = ['/resync', '/force']
  } else if (process.platform === 'darwin') {
    cmd = 'sntp'
    args = ['-sS', host]
  } else {
    // Linux — prefer ntpdate, fall back to sntp
    try {
      execFileSync('which', ['ntpdate'], { stdio: 'ignore' })
      cmd = 'ntpdate'
      args = ['-u', host]
    } catch {
      cmd = 'sntp'
      args = ['-sS', host]
    }
  }
  if (isSyncing) return // not one program for every command
  isSyncing = true
  execFile(cmd, args, { timeout: 10000 }, (err) => {
    isSyncing = false
    if (err) console.warn(`[ntp] sync failed: ${err.message}`)
    else     console.log(`[ntp] synced OK`)
  })
}

function startNtpSync () {
  if (ntpTimer) clearInterval(ntpTimer)
  ntpTimer = null
  if (!cfg.ntp_server) return
  // Sync immediately, then every hour
  syncNtp(cfg.ntp_server)
  ntpTimer = setInterval(() => syncNtp(cfg.ntp_server), 60 * 60 * 1000)
}

// ── Reload scheduler ───────────────────────────────────────────────────────

/**
 * Returns true if a schedule entry should fire at the given Date.
 * type 'daily'  → fires every day at the specified time.
 * type 'weekly' → fires on the specified days of the week (days array, 0=Sun).
 */
function scheduleMatchesNow (entry, now) {
  if (!entry.enabled) return false
  const [hStr, mStr] = String(entry.time || '').split(':')
  const h = parseInt(hStr, 10)
  const m = parseInt(mStr, 10)
  if (isNaN(h) || isNaN(m)) return false
  if (now.getHours() !== h || now.getMinutes() !== m) return false
  if (entry.type === 'weekly') {
    const days = Array.isArray(entry.days) ? entry.days : []
    return days.includes(now.getDay())
  }
  // 'daily' — matches any day
  return true
}

function tickScheduler () {
  const now = new Date()
  const minute = Math.floor(now / 60000)
  if (minute === lastMinute) return // the clock was set back, or the timer was a little early
  lastMinute = minute
  for (const entry of cfg.reload_schedules) {
    if (scheduleMatchesNow(entry, now)) {
      console.log(`[scheduler] reload triggered by schedule: ${entry.time} type=${entry.type}`)
      reload()
      break  // only one reload per minute tick
    }
  }
}

/** One timer for the start of the next minute, which then sets the next one. */
function startScheduler () {
  clearTimeout(scheduleTimer)
  if (!cfg.reload_schedules.length) return
  scheduleTimer = setTimeout(() => {
    startScheduler()
    tickScheduler()
  }, 60000 - Date.now() % 60000)
}

// ── Input / Display helpers ────────────────────────────────────────────────

function testModeHtml () {
  const name   = cfg.mdns_name || os.hostname()
  const ips    = getLocalIPs()
  const ipRows = ips.map(ip => `<div class="ip">${ip}</div>`).join('')
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AVAkiOSC \u00b7 Test Mode</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#000;color:#fff;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,monospace;
  width:100vw;height:100vh;display:flex;flex-direction:column;align-items:center;
  justify-content:center;overflow:hidden;user-select:none}
.badge{position:fixed;top:4vh;right:4vw;background:#fbbf24;color:#000;
  padding:.5em 1.4em;border-radius:2em;font-size:clamp(12px,1.2vw,18px);
  font-weight:800;letter-spacing:.12em;text-transform:uppercase;
  animation:pulse 1.8s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.label{font-size:clamp(11px,1.1vw,16px);text-transform:uppercase;letter-spacing:.25em;
  color:#34d399;margin-bottom:3vh}
.name{font-size:clamp(40px,10vw,160px);font-weight:800;letter-spacing:-.02em;
  color:#fff;margin-bottom:5vh;word-break:break-all;text-align:center;
  line-height:1;padding:0 4vw}
.ips{display:flex;flex-direction:column;align-items:center;gap:1vh}
.ip{font-size:clamp(14px,2vw,32px);color:#6b7280;font-family:monospace;letter-spacing:.05em}
.clock{position:fixed;bottom:4vh;font-size:clamp(20px,4vw,64px);color:#1f2937;
  font-family:monospace;letter-spacing:.1em}
.version{position:fixed;top:4vh;left:4vw;font-size:clamp(10px,.9vw,14px);
  color:#374151;font-family:monospace}
</style>
</head>
<body>
<div class="badge">Test Mode</div>
<div class="version">AVAkiOSC v2</div>
<div class="label">Kiosk Name</div>
<div class="name">${escape(name)}</div>
<div class="ips">${ipRows}</div>
<div class="clock" id="clk"></div>
<script>
function tick(){
  var n=new Date()
  document.getElementById('clk').textContent=n.toTimeString().slice(0,8)
  setTimeout(tick,1000-n.getMilliseconds())
}
tick()
</script>
</body></html>`
}

function applyInputSettings () {
  if (!mainWindow || mainWindow.isDestroyed()) return
  const wc = mainWindow.webContents

  // Cursor — injected <style> tag; persists within a page, re-injected on each navigation
  wc.executeJavaScript(`(function(){
    var el=document.getElementById('__kc_cur')
    if(!el){el=document.createElement('style');el.id='__kc_cur';
      (document.head||document.documentElement).appendChild(el)}
    el.textContent=${JSON.stringify(cfg.hide_cursor ? '*,*::before,*::after{cursor:none!important}' : '')}
  })()`).catch(() => {})

  // Touch — capture-phase listeners that block all touch events
  wc.executeJavaScript(`(function(){
    var id='__kc_touch',ev=['touchstart','touchend','touchmove','touchcancel']
    if(${cfg.disable_touch}){
      if(!window[id]){
        var h=function(e){e.preventDefault();e.stopImmediatePropagation()}
        window[id]=h
        ev.forEach(function(t){document.addEventListener(t,h,{capture:true,passive:false})})
      }
    }else{
      if(window[id]){
        ev.forEach(function(t){document.removeEventListener(t,window[id],{capture:true})})
        delete window[id]
      }
    }
  })()`).catch(() => {})

  // Keyboard — Electron-level before-input-event; blocks all key input to the renderer
  if (cfg.disable_keyboard && !keyboardBlocker) {
    keyboardBlocker = (event) => { event.preventDefault() }
    wc.on('before-input-event', keyboardBlocker)
  } else if (!cfg.disable_keyboard && keyboardBlocker) {
    wc.removeListener('before-input-event', keyboardBlocker)
    keyboardBlocker = null
  }
}

function loadTestMode () {
  pages.cancel()
  // Not from the WebAdmin, whose port may be in use, or only be open on another address
  pages.load('data:text/html;charset=utf-8,' + encodeURIComponent(testModeHtml()))
}

let isRestarting = false

async function restartApp () {
  if (isRestarting) return // every relaunch() would start one more AVAkiOSC
  isRestarting = true
  console.log('[app] restarting…')
  // The new AVAkiOSC needs the ports of the apps
  await apps.close().catch((e) => console.error('[apps]', e.message))
  // The program of an AppImage is in a folder that is gone when AVAkiOSC ends
  const { APPIMAGE } = process.env
  app.relaunch(APPIMAGE ? { execPath: APPIMAGE, args: process.argv.slice(1) } : undefined)
  app.quit()
}

/** isAsked: somebody has switched it, and it is not only the start */
function applyLoginItem (isAsked = false) {
  if (process.platform === 'linux') {
    const desktopDir  = path.join(os.homedir(), '.config', 'autostart')
    const desktopFile = path.join(desktopDir, 'avakiosc.desktop')
    if (cfg.launch_at_login) {
      try {
        fs.mkdirSync(desktopDir, { recursive: true })
        fs.writeFileSync(desktopFile, [
          '[Desktop Entry]',
          'Type=Application',
          'Name=AVAkiOSC',
          `Exec="${(process.env.APPIMAGE || process.execPath).replace(/%/g, '%%')}"`,
          'Hidden=false',
          'NoDisplay=false',
          'X-GNOME-Autostart-enabled=true'
        ].join('\n') + '\n', 'utf8')
        console.log('[autostart] desktop entry written:', desktopFile)
      } catch (e) {
        console.error('[autostart]', e.message)
      }
    } else {
      try {
        // At the start only what was written above. Somebody may have copied the entry of the .deb there, to start AVAkiOSC
        if (!isAsked && !/^\[Desktop Entry\]\nType=Application\nName=AVAkiOSC\nExec=/.test(fs.readFileSync(desktopFile, 'utf8'))) return
        fs.unlinkSync(desktopFile)
        console.log('[autostart] desktop entry removed')
      } catch { /* there is none */ }
    }
  } else {
    try {
      // On macOS 13+ Electron uses SMAppService — path is ignored; the current
      // running bundle is registered automatically by bundle ID.
      // On macOS ≤12 pass the .app bundle path (3 levels up from the binary).
      const bundlePath = process.platform === 'darwin'
        ? path.resolve(app.getPath('exe'), '../../..')
        : app.getPath('exe')
      app.setLoginItemSettings({ openAtLogin: cfg.launch_at_login, path: bundlePath })
      // Verify the OS accepted the change (SMAppService silently rejects unsigned
      // apps or apps not in /Applications).
      const actual = app.getLoginItemSettings()
      if (cfg.launch_at_login && !actual.openAtLogin) {
        console.warn('[autostart] login item NOT registered — ensure the app is ' +
          'installed in /Applications (run Install.command from the DMG).')
      } else {
        console.log(`[autostart] login item set: ${cfg.launch_at_login}`)
      }
    } catch (e) {
      console.error('[autostart]', e.message)
    }
  }
}

/** Not during the development with --no-kiosk, where AVAkiOSC is often ended the hard way. */
function applyWatchdog () {
  const isWanted = cfg.watchdog && !process.argv.includes('--no-kiosk')
  if (isWanted === !!endWatchdog) return
  if (isWanted) {
    const { APPIMAGE } = process.env
    endWatchdog = watch({ dir: app.getPath('userData'), command: APPIMAGE || process.execPath, args: process.argv.slice(1) })
  } else {
    endWatchdog()
    endWatchdog = null
  }
}

function applyWindowBehavior () {
  if (!mainWindow || mainWindow.isDestroyed()) return
  mainWindow.setAlwaysOnTop(cfg.always_on_top, 'screen-saver')
  if (blurRefocusHandler) {
    mainWindow.removeListener('blur', blurRefocusHandler)
    blurRefocusHandler = null
  }
  if (cfg.always_on_top) {
    blurRefocusHandler = () => {
      if (mainWindow && !mainWindow.isDestroyed()) mainWindow.focus()
    }
    mainWindow.on('blur', blurRefocusHandler)
  }
}

// ── Commands ───────────────────────────────────────────────────────────────

function dispatch (cmd, params = {}) {
  switch (cmd) {
    case 'goto':
    case 'start':
      navigate(params.url || getHomeUrl())
      break
    case 'home':
      navigate(getHomeUrl())
      break
    case 'app':
      showApp(String(params.name || ''))
      break
    case 'stop':
      navigate('about:blank')
      break
    case 'restart':
      navigate(params.url || getHomeUrl())
      break
    case 'reload':
      reload()
      break
    case 'clear':
      clearData()
      break
    case 'set_reset_time': {
      const seconds = parseInt(params.seconds, 10)
      if (isNaN(seconds)) throw new Error('set_reset_time needs a number of seconds')
      cfg.reset_time = Math.max(seconds, 0)
      scheduleReset()
      saveConfig()
      break
    }
    case 'hide_cursor':
      cfg.hide_cursor = parseBool(params.value)
      applyInputSettings()
      saveConfig()
      console.log(`[input] hide_cursor=${cfg.hide_cursor}`)
      break
    case 'disable_touch':
      cfg.disable_touch = parseBool(params.value)
      applyInputSettings()
      saveConfig()
      console.log(`[input] disable_touch=${cfg.disable_touch}`)
      break
    case 'disable_keyboard':
      cfg.disable_keyboard = parseBool(params.value)
      applyInputSettings()
      saveConfig()
      console.log(`[input] disable_keyboard=${cfg.disable_keyboard}`)
      break
    case 'test_mode':
      cfg.test_mode = parseBool(params.value)
      showCurrent()
      scheduleReset()
      saveConfig()
      console.log(`[input] test_mode=${cfg.test_mode}`)
      break
    case 'restart_app':
      restartApp()
      break
    case 'quit_app':
      app.quit()
      break
    case 'sync_ntp':
      if (cfg.ntp_server) syncNtp(cfg.ntp_server)
      break
    case 'always_on_top':
      cfg.always_on_top = parseBool(params.value)
      applyWindowBehavior()
      saveConfig()
      console.log(`[window] always_on_top=${cfg.always_on_top}`)
      break
    case 'launch_at_login':
      cfg.launch_at_login = parseBool(params.value)
      applyLoginItem(true)
      saveConfig()
      console.log(`[autostart] launch_at_login=${cfg.launch_at_login}`)
      break
    case 'watchdog':
      cfg.watchdog = parseBool(params.value)
      applyWatchdog()
      saveConfig()
      break
    case 'status':
      console.log('[status]', hideLogin(JSON.stringify(getStatus())))
      break
    default:
      return warnOnce(`[cmd] unknown command: ${JSON.stringify(cmd)}`)
  }
  console.log(`[cmd] ${cmd}`, hideLogin(JSON.stringify(params)))
}

function isAllowed (source, address) {
  if (!cfg.allowed_ips.length || cfg.allowed_ips.includes(address)) return true
  warnOnce(`[${source}] blocked ${address}`)
  return false
}

/** A command from the network. Whatever is in it, AVAkiOSC has to go on. */
function receive (source, address, cmd, value) {
  // Nobody could start the kiosk again from the network, so these need the password of the web admin
  if (['quit_app', 'watchdog'].includes(cmd)) return warnOnce(`[${source}] ${address}: ${cmd} is only for the web admin`)
  const params = {}
  if (['start', 'restart', 'goto'].includes(cmd)) params.url = value
  if (cmd === 'set_reset_time') params.seconds = value
  if (cmd === 'app') params.name = value
  if (['hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode',
       'always_on_top', 'launch_at_login'].includes(cmd)) params.value = value
  try {
    dispatch(cmd, params)
  } catch (e) {
    warnOnce(`[${source}] ${address}: ${e.message}`)
  }
}

// ── OSC server ─────────────────────────────────────────────────────────────

function startOsc () {
  oscServer = new OscServer(cfg.osc_port, cfg.osc_bind)
  const socket = oscServer._sock // node-osc does not pass on its errors
  keepListening('osc', socket, `${cfg.osc_bind}:${cfg.osc_port}`, () => socket.bind(cfg.osc_port, cfg.osc_bind))

  const handle = ([address, value], rinfo) => receive('osc', rinfo.address, address.replace(/^\//, ''), value)
  const handleBundle = (bundle, rinfo) => {
    if (!bundle || !Array.isArray(bundle.elements)) return // damaged
    for (const element of bundle.elements) Array.isArray(element) ? handle(element, rinfo) : handleBundle(element, rinfo)
  }
  // node-osc also emits every message under its own address, which can be "bundle" or "error"
  oscServer.on('message', (msg, rinfo) => { if (isAllowed('osc', rinfo.address)) handle(msg, rinfo) })
  oscServer.on('bundle', (bundle, rinfo) => { if (bundle && bundle.elements && isAllowed('osc', rinfo.address)) handleBundle(bundle, rinfo) })
  oscServer.on('error', (e, rinfo) => { if (e instanceof Error) warnOnce(`[osc] ${rinfo.address}: ${e.message}`) })
}

// ── UDP plaintext server ───────────────────────────────────────────────────

function startUdp () {
  udpSock = dgram.createSocket('udp4')
  const listen = () => udpSock.bind(cfg.udp_text_port, cfg.udp_text_bind)
  keepListening('udp', udpSock, `${cfg.udp_text_bind}:${cfg.udp_text_port}`, listen)
  listen()

  udpSock.on('message', (buf, { address }) => {
    if (!isAllowed('udp', address)) return
    let tokens = buf.toString('utf8').trim().split(/\s+/)
    if (cfg.hmac_secret) tokens = checkSignature(tokens, cfg.hmac_secret)
    if (!tokens) return warnOnce(`[udp] ${address}: the signature is missing or wrong`)
    const [verb, value] = tokens
    if (verb) receive('udp', address, verb, value)
  })
}

// ── mDNS advertisement ────────────────────────────────────────────────────
//
//  Advertises two services on the local network so clients can be found
//  without knowing IP addresses:
//
//   _osc._udp  "AVAkiOSC (<hostname>)"   → OSC control port
//   _http._tcp "AVAkiOSC Admin (<name>)"  → web admin port
//
//  From any OSC app on the LAN: browse _osc._udp to find kiosk instances.
//  From a browser: http://<hostname>.local:<web_port>
// ──────────────────────────────────────────────────────────────────────────

let announcedIPs = ''

function startMdns () {
  try {
    // The default is to throw
    const onError = (e) => warnOnce(`[mdns] ${e.message}`)
    bonjour = new Bonjour({}, onError)
    bonjour.server.mdns.on('error', onError) // such as port 5353 in use

    // Not the name of the computer: macOS announces that itself, takes this for another computer, and changes its name
    const host = `avakiosc-${getHostname()}.local`

    bonjour.publish({
      host,
      name:     `AVAkiOSC (${cfg.mdns_name})`,
      type:     'osc',
      protocol: 'udp',
      port:     cfg.osc_port,
      txt: {
        udp_text_port: String(cfg.udp_text_port),
        app:           'avakiosc',
        version:       '2'
      }
    })

    bonjour.publish({
      host,
      name:     `AVAkiOSC Admin (${cfg.mdns_name})`,
      type:     'http',
      protocol: 'tcp',
      port:     cfg.web_port,
      txt: {
        path: '/',
        app:  'avakiosc'
      }
    })

    console.log(`[mdns] advertising "${cfg.mdns_name}"`)
    console.log(`[mdns]   OSC  → ${getHostname()}.local:${cfg.osc_port} (_osc._udp)`)
    console.log(`[mdns]   HTTP → ${getHostname()}.local:${cfg.web_port} (_http._tcp)`)
  } catch (e) {
    console.error('[mdns] error:', e.message)
  }
  announcedIPs = getLocalIPs().join()
}

/** The addresses are announced as they were at the start, and the network may come up later or change. */
function followNetwork () {
  if (isQuitting || getLocalIPs().join() === announcedIPs) return
  if (bonjour) bonjour.destroy()
  bonjour = null
  startMdns()
}

// ── Node.js apps and Node-RED flows ────────────────────────────────────────

function startApps () {
  apps = new AppManager({
    dir:              path.join(app.getPath('userData'), 'apps'),
    bundledNode:      app.isPackaged ? path.join(process.resourcesPath, 'node') : undefined,
    isEnabled:        () => cfg.node_apps_enabled === true,
    getReservedPorts: () => [cfg.web_port, cfg.osc_port, cfg.udp_text_port]
  })
  apps.on('started', (name) => pages.onStarted(name))
  apps.on('port', (oldPort, newPort) => {
    // The home page may be the page of the app
    const move = (url) => (url || '').replace(`http://localhost:${oldPort}/`, `http://localhost:${newPort}/`)
    if (move(cfg.start_url) !== cfg.start_url) {
      cfg.start_url = move(cfg.start_url)
      saveConfig()
    }
    currentUrl = move(currentUrl) // where test mode goes back to
    if (pages.url && move(pages.url) !== pages.url) navigate(move(pages.url))
  })
  try {
    apps.init()
  } catch (e) {
    console.error('[apps]', e.message)
  }
}

const appKiosk = {
  show: navigate,
  getHomeApp,
  setHome (name, page) {
    setHome({ start_mode: 'app', start_app: name, start_page: page }, true) // starts it, also if it is the home page already
    saveConfig()
    navigate(getHomeUrl())
  },
  /** From the next start on. What is on the screen now stays there. */
  clearHome (name) {
    if (getHomeApp() !== name) return
    currentUrl = currentUrl || getHomeUrl()
    setHome({ start_mode: 'website' })
    saveConfig()
  },
  setEnabled (isOn) {
    cfg.node_apps_enabled = isOn
    saveConfig()
    return apps.setEnabled(isOn)
  }
}

// ── Web admin HTTP server ──────────────────────────────────────────────────

function startWebAdmin () {
  const htmlPath = path.join(__dirname, 'webadmin', 'index.html')
  const handleApps = createAppRoutes(apps, appKiosk)

  const handle = (req, res) => {
    let url
    try {
      url = new URL(req.url, `http://${req.headers.host}`)
    } catch {
      res.writeHead(400)
      return res.end('Bad request')
    }

    if (req.method !== 'GET' && isForeign(req)) return sendJson(res, 403, { error: 'Not allowed from another website' })

    // Basic auth
    const auth  = req.headers['authorization'] || ''
    const creds = Buffer.from(auth.replace('Basic ', ''), 'base64').toString()
    const colon = creds.indexOf(':')
    const user  = creds.slice(0, colon)
    const pass  = creds.slice(colon + 1)

    const isUser = isSame(user, cfg.web_user)
    if (!isSame(pass, cfg.web_pass) || !isUser) {
      res.writeHead(401, {
        'WWW-Authenticate': 'Basic realm="AVAkiOSC Admin"',
        'Content-Type':     'text/plain'
      })
      return res.end('Unauthorized')
    }

    // /api/apps... → uploaded Node.js apps and Node-RED flows
    if (url.pathname === '/api/apps' || url.pathname.startsWith('/api/apps/')) return handleApps(req, res, url)

    // GET /  → serve admin UI
    if (req.method === 'GET' && url.pathname === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      return res.end(fs.readFileSync(htmlPath, 'utf8'))
    }

    // GET /api/status
    if (req.method === 'GET' && url.pathname === '/api/status') {
      return sendJson(res, 200, getStatus())
    }

    // GET /api/config  (password and hmac_secret omitted)
    if (req.method === 'GET' && url.pathname === '/api/config') {
      const safe = { ...cfg }
      delete safe.web_pass
      delete safe.hmac_secret
      return sendJson(res, 200, safe)
    }

    // POST /api/command
    if (req.method === 'POST' && url.pathname === '/api/command') {
      return readBody(req, res, (body) => {
        const { cmd, params } = body
        if (typeof cmd !== 'string') throw new Error('cmd must be a string')
        dispatch(cmd, params || {})
        return { ok: true }
      })
    }

    // POST /api/config  (only live-editable keys; ports/binds require restart)
    if (req.method === 'POST' && url.pathname === '/api/config') {
      return readBody(req, res, (body) => {
        const editable = ['reset_time', 'mdns_name', 'kiosk',
                          'hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode',
                          'always_on_top', 'launch_at_login', 'watchdog',
                          'ntp_server', 'reload_schedules']
        const prevHome = getHomeUrl()
        setHome(body) // first, because it can refuse
        const previous = cfg
        const changes = Object.fromEntries(editable.filter((k) => k in body).map((k) => [k, body[k]]))
        cfg = cleanConfig({ ...cfg, ...changes })
        saveConfig()
        applyInputSettings()
        applyWindowBehavior()
        applyWatchdog()
        if (cfg.launch_at_login !== previous.launch_at_login) applyLoginItem(true)
        if (cfg.ntp_server !== previous.ntp_server) startNtpSync()
        if (JSON.stringify(cfg.reload_schedules) !== JSON.stringify(previous.reload_schedules)) startScheduler()
        if (cfg.test_mode !== previous.test_mode) {
          showCurrent()
          scheduleReset()
        } else if (!cfg.test_mode && getHomeUrl() !== prevHome) navigate(getHomeUrl())
        return { ok: true }
      })
    }

    // GET /api/network
    if (req.method === 'GET' && url.pathname === '/api/network') {
      return sendJson(res, 200, { interfaces: getNetworkInterfaces() })
    }

    // POST /api/network — apply static IP or DHCP via nmcli
    if (req.method === 'POST' && url.pathname === '/api/network') {
      if (process.platform !== 'linux') return sendJson(res, 400, { error: 'Network configuration is only supported on Linux' })
      return readBody(req, res, (body) => {
        const { connection } = body
        const settings = checkNetwork(body)
        // -n: without the right to do this, sudo must not wait for a password
        execFileSync('sudo', ['-n', 'nmcli', 'con', 'mod', connection, ...settings], { timeout: 10000 })
        // After the response, because it may cause a brief disconnect
        res.once('finish', () => {
          execFile('sudo', ['-n', 'nmcli', 'con', 'up', connection], { timeout: 60000 }, (err) => {
            if (err) console.error('[network] nmcli con up failed:', err.message)
            else console.log('[network] applied connection:', connection)
          })
        })
        return { ok: true }
      })
    }

    res.writeHead(404, { 'Content-Type': 'text/plain' })
    res.end('Not found')
  }

  const server = http.createServer((req, res) => {
    try {
      handle(req, res)
    } catch (e) {
      console.error('[webadmin]', e)
      if (!res.headersSent) sendJson(res, 500, { error: e.message })
    }
  })
  server.requestTimeout = UPLOAD_TIMEOUT
  const listen = () => server.listen(cfg.web_port, cfg.web_bind)
  keepListening('webadmin', server, `http://${cfg.web_bind}:${cfg.web_port}`, listen)
  listen()
}

/** Another website, open in the browser of the administrator, can send requests with the saved password. */
function isForeign ({ headers }) {
  if (!headers.origin) return false // not a browser
  try { return new URL(headers.origin).host !== headers.host } catch { return true }
}

/** Returns the arguments for nmcli. */
function checkNetwork ({ connection, mode, address, prefix, gateway, dns }) {
  if (!connection || typeof connection !== 'string') throw new Error('connection required')
  if (connection.startsWith('-')) throw new Error('connection must not start with -') // nmcli would take it for an option
  if (mode === 'auto') return ['ipv4.method', 'auto', 'ipv4.addresses', '', 'ipv4.gateway', '', 'ipv4.dns', '']
  if (mode !== 'manual') throw new Error('mode must be "auto" or "manual"')
  const addr = (address || '').trim()
  const gw   = (gateway || '').trim()
  const servers = (dns || '').split(/[\s,]+/).filter(Boolean)
  if (!addr) throw new Error('IP address is required for static mode')
  if (!isIPv4(addr)) throw new Error('invalid IP address')
  if (gw && !isIPv4(gw)) throw new Error('invalid gateway address')
  if (!servers.every(isIPv4)) throw new Error('invalid DNS address')
  const bits = parseInt(prefix || '24', 10)
  if (!(bits >= 1 && bits <= 32)) throw new Error('prefix must be 1–32')
  return ['ipv4.method', 'manual', 'ipv4.addresses', `${addr}/${bits}`, 'ipv4.gateway', gw, 'ipv4.dns', servers.join(',')]
}

function sendJson (res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json' })
  res.end(JSON.stringify(body))
}

/** Helper: read + parse JSON body, send JSON response, catch errors. */
function readBody (req, res, handler) {
  const chunks = []
  let length = 0
  req.on('data', (c) => {
    length += c.length
    if (length <= MAX_BODY) chunks.push(c) // the rest is not kept, but the browser only reads the answer after it
  })
  req.on('end', () => {
    if (length > MAX_BODY) return sendJson(res, 413, { error: 'The request is too long' })
    try {
      sendJson(res, 200, handler(JSON.parse(Buffer.concat(chunks).toString('utf8'))))
    } catch (e) {
      sendJson(res, 400, { error: e.message })
    }
  })
}

// ── Electron window ────────────────────────────────────────────────────────

const isKiosk = () => cfg.kiosk && !process.argv.includes('--no-kiosk')

function createWindow () {
  const useKiosk = isKiosk()
  keyboardBlocker = blurRefocusHandler = null // they belonged to the last window

  mainWindow = new BrowserWindow({
    width:            1920,
    height:           1080,
    kiosk:            useKiosk,
    fullscreen:       useKiosk,
    frame:            !useKiosk,
    autoHideMenuBar:  true,
    backgroundColor:  '#000000',
    webPreferences: {
      nodeIntegration:  false,
      contextIsolation: true,
      sandbox:          true,
      webSecurity:      true
    }
  })

  // F12 opens devtools only in non-kiosk / dev mode
  if (!useKiosk) {
    mainWindow.webContents.on('before-input-event', (_e, input) => {
      if (input.key === 'F12') {
        mainWindow.webContents.openDevTools({ mode: 'detach' })
      }
    })
  }

  mainWindow.on('closed', () => {
    mainWindow = null
    // Such as with Alt+F4
    if (useKiosk && cfg.autostart && !isQuitting) createWindow()
  })
  pages.attach(mainWindow)
  keepAlive(mainWindow.webContents)

  // Re-apply input/display settings after every page load (injections reset on navigation)
  mainWindow.webContents.on('did-finish-load', () => applyInputSettings())

  currentUrl = currentUrl || getHomeUrl()
  showCurrent()
  scheduleReset()
  applyWindowBehavior()
  console.log(`[window] kiosk=${useKiosk}, loading ${hideLogin(currentUrl)}`)
}

let gpuCrashes = 0
let gpuTimer = null

/**
 * Chromium starts the graphics process again, but WebGL pages stay black until they load again. After three crashes it
 * goes on without the graphics card for good, and after six it ends AVAkiOSC. A new start brings the card back.
 */
function onGpuCrash (reason) {
  gpuCrashes++
  console.error(`[window] the graphics process ended: ${reason}`)
  clearTimeout(gpuTimer)
  gpuTimer = setTimeout(() => { if (!isQuitting) showCurrent() }, 1000)
  // Not more than once an hour, as the graphics card may be broken, and it also works without
  if (gpuCrashes === 3) setTimeout(restartApp, Math.max(GPU_RETRY - process.uptime() * 1000, 2000))
  if (gpuCrashes === 5) restartApp()
}

/** Nothing that a page does may leave the kiosk with a dead screen or another window. */
function keepAlive (contents) {
  let hangTimer = null
  contents.on('unresponsive', () => {
    clearTimeout(hangTimer)
    hangTimer = setTimeout(() => contents.forcefullyCrashRenderer(), HANG_TIMEOUT)
  })
  for (const event of ['responsive', 'did-navigate', 'render-process-gone', 'destroyed']) contents.on(event, () => clearTimeout(hangTimer))

  contents.on('render-process-gone', (_e, { reason }) => {
    if (reason === 'clean-exit') return
    console.error(`[window] the page ended: ${reason}`)
    setTimeout(() => { if (!isQuitting) showCurrent() }, 1000)
  })
  endWhenHung(contents)
  contents.on('will-prevent-unload', (e) => e.preventDefault()) // leaves the page anyway
  contents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) pages.load(url)
    return { action: 'deny' }
  })
}

// ── App lifecycle ──────────────────────────────────────────────────────────

function start () {
  // One that fails must not keep the kiosk from starting
  for (const step of [readConfig, applyWatchdog, applyLoginItem, startOsc, startUdp, startMdns, startNtpSync, startScheduler, startApps, startWebAdmin]) {
    try { step() } catch (e) { console.error(`[app] ${step.name}:`, e) }
  }
  session.defaultSession.on('will-download', (e, item) => {
    e.preventDefault()
    warnOnce(`[window] download refused: ${item.getURL()}`)
  })
  setInterval(() => { limitCache(); limitMemory() }, CACHE_INTERVAL)
  setInterval(followNetwork, NETWORK_INTERVAL)
  if (isKiosk()) {
    // The standard menu has shortcuts to quit, close and reload. macOS needs one to copy and paste
    const menu = [{ label: app.name, submenu: [{ role: 'about' }] }, { role: 'editMenu' }]
    Menu.setApplicationMenu(process.platform === 'darwin' ? Menu.buildFromTemplate(menu) : null)
    powerSaveBlocker.start('prevent-display-sleep')
  }
  if (cfg.autostart) createWindow()
}

// Two would fight over the ports and the screen
if (app.requestSingleInstanceLock()) {
  app.whenReady().then(start)
} else {
  console.error('[app] AVAkiOSC is already running')
  app.exit()
}

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin' && !mainWindow) app.quit() // there may be a new one already
})

app.on('child-process-gone', (_e, { type, reason }) => {
  if (type === 'GPU' && reason !== 'clean-exit' && !isQuitting) onGpuCrash(reason)
})

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow()
})

app.on('before-quit', () => {
  if (isQuitting) return
  isQuitting = true
  if (endWatchdog) endWatchdog()
  // Does not wait for them, which would hold up a logout
  if (apps) apps.close().catch((e) => console.error('[apps]', e.message))
  clearTimeout(resetTimer)
  clearTimeout(scheduleTimer)
  clearInterval(ntpTimer)
  if (oscServer) oscServer.close()
  if (udpSock)   udpSock.close()
  if (bonjour)   bonjour.destroy()
  console.log('[app] exit')
})
