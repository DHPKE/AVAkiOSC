'use strict'

const { app, BrowserWindow, Menu, ipcMain, powerMonitor, powerSaveBlocker, screen: displays, session } = require('electron')
const path  = require('path')
const fs    = require('fs')
const os    = require('os')
const http  = require('http')
const dgram = require('dgram')
const { Server: OscServer } = require('node-osc')
const { Bonjour } = require('bonjour-service')
const { AppManager } = require('./apps/manager')
const { PageLoader } = require('./apps/page-loader')
const { createAppRoutes } = require('./apps/routes')
const { hideLogin } = require('./streams')
const { endWhenHung } = require('./page-health')
const { watch } = require('./watchdog')
const { DEFAULTS, checkUrl, checkSettings, isIpAllowed, loadConfig, saveConfig: writeConfig, checkSignature } = require('./config')
const { createScreen } = require('./screen')
const { createCommands } = require('./commands')
const { createWebApi } = require('./webapi')
const { createClock } = require('./ntp')
const { applyPermissions } = require('./permissions')
const { platformName, getFeatures } = require('./features')
const { testPictureUrl } = require('./test-picture')
const { createNetwork, hasNetworkManager, mayChangeNetwork } = require('./network')
const { createScreensaver } = require('./screensaver')
const { createOverlay } = require('./overlay')
const { createPictures } = require('./pictures')
const { createUpdater } = require('./update')
const { placeFor } = require('./window-place')

const PORT_RETRY = 10 * 1000
const HANG_TIMEOUT = 90 * 1000 // 'unresponsive' comes after half a minute, so two minutes in all
const GPU_RETRY = 60 * 60 * 1000
const CACHE_INTERVAL = 10 * 60 * 1000
const MAX_CACHE = 500 * 1024 * 1024
const MAX_MEMORY = Math.min(os.totalmem() / 2, 4 * 1024 ** 3)
const DAY = 24 * 60 * 60
const NETWORK_INTERVAL = 5 * 1000
const CLOCK_INTERVAL = 60 * 1000
const UPLOAD_TIMEOUT = 60 * 60 * 1000 // a large package over a slow network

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
let isAnnouncing    = false
let blurRefocusHandler   = null
let sleepBlocker         = null
let scheduleTimer        = null  // fires at the next minute to check reload_schedules
let lastMinute           = 0     // the last minute that was checked
let ntpTimer             = null  // periodic NTP sync
let apps                 = null  // uploaded Node.js apps and Node-RED flows
let features             = getFeatures()
let isClockSynchronized  = null  // null: cannot be told
let saver                = null  // the screensaver
let pictures             = null  // of the screensaver
let network              = null
let updater              = null

const clock = createClock()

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

/** Without a domain, such as the .local that macOS adds. */
const getHostname = () => os.hostname().split('.')[0]

/** The name in the network and on the test picture. Empty means the name of the computer */
const getName = () => cfg.mdns_name.trim() || getHostname()

function getStatus () {
  return {
    version:          app.getVersion(),
    platform:         platformName(),
    browser:          `Chromium ${process.versions.chrome.split('.')[0]}`,
    active:           !!(mainWindow && !mainWindow.isDestroyed()),
    url:              screen.url(),
    screen:           screen.what(),
    home:             getHomeUrl(),
    start_mode:       cfg.start_mode,
    start_url:        cfg.start_url,
    start_app:        cfg.start_app,
    reset_time:       cfg.reset_time,
    reset_interval:   cfg.reset_time,
    mdns_name:        getName(),
    mdns:             !!bonjour || isAnnouncing,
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
    hardware_video:   true,
    hardware_video_active: app.getGPUFeatureStatus().video_decode?.startsWith('enabled') === true,
    crashes,
    restarts:         crashes,
    needs_signature:  !!cfg.hmac_secret,
    ntp_server:       cfg.ntp_server,
    clock_synchronized: isClockSynchronized,
    reload_schedules: cfg.reload_schedules,
    screensaver_enabled:  cfg.screensaver_enabled,
    screensaver_timeout:  cfg.screensaver_timeout,
    screensaver_interval: cfg.screensaver_interval,
    node_apps_enabled: cfg.node_apps_enabled === true,
    features: currentFeatures()
  }
}

/** Whether an update can be installed here is found out after the start, and may change. */
function currentFeatures () {
  if (updater) features.update = updater.canInstall()
  return features
}

/** Every setting as it works now, without the password and the secret. */
function getSettings () {
  const safe = { ...cfg, mdns_name: getName(), start_page: '', hardware_video: true }
  try { safe.start_page = apps.check(cfg.start_app).page || '' } catch { /* no such app */ }
  delete safe.web_pass
  delete safe.hmac_secret
  return safe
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
      throw new Error(`${name} has no page. Enter one, such as /dashboard`) // the field of the start page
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

// ── What is on the screen ──────────────────────────────────────────────────

const screen = createScreen({
  config:      () => cfg,
  homeUrl:     () => getHomeUrl(),
  hasWindow:   () => !!mainWindow && !mainWindow.isDestroyed(),
  openWindow:  () => createWindow(),
  renewWindow: () => renewWindow(),
  show:        (url) => pages.show(url),
  showTest () {
    pages.cancel()
    // Not from the WebAdmin, whose port may be in use, or only be open on another address
    pages.load(testPictureUrl(getName(), getLocalIPs()))
  },
  reload:      () => mainWindow.reload(),
  isWaiting:   () => mainWindow.webContents.isWaitingForResponse(),
  cover:       { isShown: () => !!saver?.isShown(), lift: () => saver?.lift(), rearm: () => saver?.rearm() }
})

/** Also while the browser is closed. */
async function clearData () {
  const ses = session.defaultSession
  await Promise.all([ses.clearCache(), ses.clearStorageData(), ses.clearAuthCache()])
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

/** The page of an app, for the command "app name". */
function getAppUrl (name) {
  if (!apps.names().includes(name)) throw new Error('There is no such app')
  const url = apps.getUrl(name)
  if (!url) throw new Error('This app has no page. Enter one under Data')
  return url
}

// ── NTP sync ───────────────────────────────────────────────────────────────

async function syncClock () {
  const server = cfg.ntp_server
  console.log(`[ntp] setting the clock from ${server || 'the time servers of the system'}`)
  try {
    await clock.sync(server)
    console.log('[ntp] synced OK')
  } finally {
    readClock()
  }
}

async function readClock () {
  isClockSynchronized = await clock.isSynchronized()
}

function startNtpSync () {
  clearInterval(ntpTimer)
  ntpTimer = null
  if (!cfg.ntp_server) return
  const sync = () => syncClock().catch((e) => warnOnce(`[ntp] sync failed: ${e.message}`))
  // Sync immediately, then every hour
  sync()
  ntpTimer = setInterval(sync, 60 * 60 * 1000)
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
      screen.refresh() // does not open a closed browser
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

// ── Screensaver and network ────────────────────────────────────────────────

function startScreensaver () {
  pictures = createPictures({
    folder:       path.join(app.getPath('userData'), 'screensaver'),
    page:         path.join(__dirname, '..', 'app', 'screensaver.html'),
    standardLogo: path.join(__dirname, 'webadmin', 'pke-logo.svg')
  })
  saver = createScreensaver({
    config:     () => cfg,
    homeUrl:    () => getHomeUrl(),
    screen,
    query:      () => pictures.url(cfg.screensaver_interval),
    overlay:    createOverlay({ window: () => mainWindow, onInput: (input) => saver.input(input) }),
    systemIdle: () => powerMonitor.getSystemIdleTime(),
    // On Linux, Chromium resets the idle time itself, such as when a video starts. Windows and macOS count only input
    isOnlyWindow: () => process.platform === 'linux' && !!mainWindow && !mainWindow.isDestroyed() && mainWindow.isFocused()
  })
  setInterval(() => saver.tick(), 1000)
}

/** Also puts the settings back that were being tried when AVAkiOSC ended. */
function startNetwork () {
  network = createNetwork({ file: path.join(app.getPath('userData'), 'network-trial.json') })
  network.init()
}

// ── Input / Display helpers ────────────────────────────────────────────────

/** What preload.js needs in every page and frame. */
const pageSettings = () => ({
  hide_cursor:      cfg.hide_cursor,
  disable_touch:    cfg.disable_touch,
  suppress_dialogs: cfg.suppress_dialogs,
  kiosk:            isKiosk()
})

function applyInputSettings () {
  if (!mainWindow || mainWindow.isDestroyed()) return
  for (const frame of mainWindow.webContents.mainFrame.framesInSubtree) {
    try { frame.send('avakiosc:page-settings', pageSettings()) } catch { /* it is just gone */ }
  }
}

let isRestarting = false

/** For the Update function. From here on nothing else starts AVAkiOSC again, and a network trial stays. */
async function endForUpdate () {
  isRestarting = true
  if (endWatchdog) endWatchdog()
  endWatchdog = null
  await apps.close().catch((e) => console.error('[apps]', e.message))
}

function startUpdater () {
  updater = createUpdater({
    version:    app.getVersion(),
    isPackaged: app.isPackaged,
    userData:   app.getPath('userData'),
    resources:  process.resourcesPath,
    execPath:   process.execPath,
    args:       process.argv.slice(1),
    endApps:    endForUpdate,
    quit:       () => app.quit(),
    relaunch:   () => app.relaunch(process.env.APPIMAGE ? { execPath: process.env.APPIMAGE, args: process.argv.slice(1) } : undefined)
  })
  updater.start()
}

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

/**
 * Starts AVAkiOSC again after a crash, and while the watchdog is switched on also after a hang.
 * Not during the development with --no-kiosk, where AVAkiOSC is often ended the hard way.
 */
function startWatchdog () {
  if (process.argv.includes('--no-kiosk')) return
  const { APPIMAGE } = process.env
  endWatchdog = watch({ dir: app.getPath('userData'), command: APPIMAGE || process.execPath, args: process.argv.slice(1), hangs: () => cfg.watchdog })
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

// ── Commands and settings ──────────────────────────────────────────────────

function applyKioskMode () {
  const useKiosk = isKiosk()
  // The standard menu has shortcuts to quit, close and reload. macOS needs one to copy and paste
  const menu = [{ label: app.name, submenu: [{ role: 'about' }] }, { role: 'editMenu' }]
  if (useKiosk) Menu.setApplicationMenu(process.platform === 'darwin' ? Menu.buildFromTemplate(menu) : null)
  if (useKiosk && sleepBlocker === null) sleepBlocker = powerSaveBlocker.start('prevent-display-sleep')
  if (!useKiosk && sleepBlocker !== null) {
    powerSaveBlocker.stop(sleepBlocker)
    sleepBlocker = null
  }
}

/** Makes the changed settings work, without starting anything again. */
function applySettings (changes, previous) {
  const has = (key) => Object.hasOwn(changes, key)
  const isNew = (key) => has(key) && JSON.stringify(cfg[key]) !== JSON.stringify(previous[key])
  if (has('hide_cursor') || has('disable_touch')) applyInputSettings()
  if (['screensaver_enabled', 'screensaver_timeout', 'screensaver_interval'].some(has)) {
    saver.changed(isNew('screensaver_enabled') || isNew('screensaver_timeout'))
  }
  if (has('always_on_top')) applyWindowBehavior()
  if (has('launch_at_login')) applyLoginItem(true)
  if (isNew('ntp_server')) startNtpSync()
  if (isNew('reload_schedules')) startScheduler()
  if (isNew('mdns_name')) {
    announce()
    if (screen.what() === 'test') screen.showCurrent()
  }
  if (isNew('kiosk')) {
    applyKioskMode()
    // A window gets its frame only when it is made
    if (mainWindow) {
      renewWindow()
      screen.showCurrent()
    }
  }
  // Switching off what is off changes nothing
  if (has('test_mode') && (cfg.test_mode || previous.test_mode)) screen.setTest(cfg.test_mode)
  else if (has('reset_time')) screen.scheduleReset()
}

/** A setting from a command. It works also if the file cannot be written, and then the caller is told. */
function change (changes) {
  const previous = cfg
  cfg = { ...cfg, ...changes }
  applySettings(changes, previous)
  saveConfig()
}

/** POST /api/config: nothing is changed or saved if one setting is wrong. */
function postSettings (body) {
  const { start_mode, start_url, start_app, start_page, ...changes } = checkSettings(body, getSettings(), features)
  const previous = { ...cfg }
  const prevHome = getHomeUrl()
  const home = Object.fromEntries(Object.entries({ start_mode, start_url, start_app, start_page }).filter(([, value]) => value !== undefined))
  if (Object.keys(home).length) setHome(home) // first, because it can refuse
  Object.assign(cfg, changes)
  try {
    saveConfig()
  } catch (e) {
    cfg = previous
    throw e
  }
  applySettings(changes, previous)
  if (getHomeUrl() !== prevHome) screen.homeChanged(prevHome)
}

const commands = createCommands({
  screen,
  homeUrl:    () => getHomeUrl(),
  appUrl:     getAppUrl,
  change,
  clear:      clearData,
  restartApp,
  quit:       () => app.quit(),
  syncClock,
  status:     getStatus,
  features,
  warn:       warnOnce
})

function isAllowed (source, address) {
  if (isIpAllowed(address, cfg.allowed_ips)) return true
  warnOnce(`[${source}] blocked ${address}`)
  return false
}

// ── OSC server ─────────────────────────────────────────────────────────────

function startOsc () {
  oscServer = new OscServer(cfg.osc_port, cfg.osc_bind)
  const socket = oscServer._sock // node-osc does not pass on its errors
  keepListening('osc', socket, `${cfg.osc_bind}:${cfg.osc_port}`, () => socket.bind(cfg.osc_port, cfg.osc_bind))

  const handle = ([address, value], rinfo) => commands.receive('osc', rinfo.address, address.replace(/^\//, ''), value)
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
    if (verb) commands.receive('udp', address, verb, value)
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
      name:     `AVAkiOSC (${getName()})`,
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
      name:     `AVAkiOSC Admin (${getName()})`,
      type:     'http',
      protocol: 'tcp',
      port:     cfg.web_port,
      txt: {
        path: '/',
        app:  'avakiosc'
      }
    })

    console.log(`[mdns] advertising "${getName()}"`)
    console.log(`[mdns]   OSC  → ${getHostname()}.local:${cfg.osc_port} (_osc._udp)`)
    console.log(`[mdns]   HTTP → ${getHostname()}.local:${cfg.web_port} (_http._tcp)`)
  } catch (e) {
    console.error('[mdns] error:', e.message)
  }
  announcedIPs = getLocalIPs().join()
}

/** Says goodbye under the old name and addresses, then announces the new ones. */
function announce () {
  const old = bonjour
  if (isAnnouncing) return // reads the settings when it starts
  if (!old) return startMdns()
  isAnnouncing = true
  bonjour = null
  let isDone = false
  const next = () => {
    if (isDone) return
    isDone = true
    old.destroy()
    isAnnouncing = false
    if (!isQuitting) startMdns()
  }
  old.unpublishAll(next)
  setTimeout(next, 2000) // without a network, the goodbye is never sent
}

/** The addresses are announced and shown as they were at the start, and the network may come up later or change. */
function followNetwork () {
  if (isQuitting || isAnnouncing || getLocalIPs().join() === announcedIPs) return
  announcedIPs = getLocalIPs().join()
  announce()
  if (screen.what() === 'test') screen.showCurrent()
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
    screen.move(move) // also where test mode goes back to
    // Beneath the screensaver, which stays
    if (pages.url && move(pages.url) !== pages.url) screen[saver.isShown() ? 'below' : 'goto'](move(pages.url))
  })
  try {
    apps.init()
  } catch (e) {
    console.error('[apps]', e.message)
  }
}

const appKiosk = {
  show: (url) => screen.goto(url),
  getHomeApp,
  setHome (name, page) {
    const before = getHomeUrl()
    setHome({ start_mode: 'app', start_app: name, start_page: page }, true) // starts it, also if it is the home page already
    saveConfig()
    screen.homeChanged(before)
  },
  /** From the next start on. What is on the screen now stays there. */
  clearHome (name) {
    if (getHomeApp() !== name) return
    screen.keep()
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
  const handle = createWebApi({
    config:   () => cfg,
    page:     () => fs.readFileSync(htmlPath, 'utf8'),
    status:   getStatus,
    getSettings,
    postSettings,
    command:  (cmd, params) => commands.dispatch(cmd, params),
    apps:     createAppRoutes(apps, appKiosk),
    features: currentFeatures,
    network,
    pictures,
    update:   updater
  })
  const server = http.createServer(handle)
  server.requestTimeout = UPLOAD_TIMEOUT
  const listen = () => server.listen(cfg.web_port, cfg.web_bind)
  keepListening('webadmin', server, `http://${cfg.web_bind}:${cfg.web_port}`, listen)
  listen()
}

// ── Electron window ────────────────────────────────────────────────────────

const isKiosk = () => cfg.kiosk && !process.argv.includes('--no-kiosk')

/** Opens the browser window, at the place of the one that it replaces. The caller says what it shows. */
function createWindow (place) {
  const useKiosk = isKiosk()
  blurRefocusHandler = null // it belonged to the last window

  const window = new BrowserWindow({
    width:            1920,
    height:           1080,
    ...place,
    kiosk:            useKiosk,
    fullscreen:       useKiosk,
    frame:            !useKiosk,
    autoHideMenuBar:  true,
    backgroundColor:  '#000000',
    webPreferences: {
      nodeIntegration:  false,
      contextIsolation: true,
      sandbox:          true,
      webSecurity:      true,
      preload:          path.join(__dirname, 'preload.js'),
      nodeIntegrationInSubFrames: true, // only for the preload: pages in the sandbox get nothing of Node.js
      disableDialogs:   cfg.suppress_dialogs // alert is closed, confirm and prompt are cancelled, also in frames
    }
  })
  mainWindow = window
  const contents = window.webContents

  contents.on('before-input-event', (event, input) => {
    // The page beneath the screensaver may have taken the focus back. Its keys end it, and do not reach the page
    const isCovered = saver.isBlocking()
    saver.input({ type: input.type, keyCode: input.code })
    if (isCovered || cfg.disable_keyboard) event.preventDefault()
    // F12 opens devtools only in non-kiosk / dev mode
    else if (!isKiosk() && input.key === 'F12') contents.openDevTools({ mode: 'detach' })
  })
  contents.on('input-event', (_e, input) => saver.input(input))
  // Not at 'did-navigate': the page before may still arrive while the next one is on its way
  contents.on('did-stop-loading', () => { if (window === mainWindow && !contents.isLoading()) screen.visited(contents.getURL()) })
  contents.on('did-navigate-in-page', (_e, url, isMainFrame) => { if (window === mainWindow && isMainFrame) screen.visited(url) })

  window.on('closed', () => {
    if (window !== mainWindow) return // "restart" has opened the next one
    saver.lift()
    mainWindow = null
    // Such as with Alt+F4
    if (isKiosk() && cfg.autostart && !isQuitting) openWindow()
  })
  pages.attach(window)
  keepAlive(contents)
  applyWindowBehavior()
  console.log(`[window] kiosk=${useKiosk}`)
}

/** At the start, and when somebody asks for the window again. */
function openWindow () {
  createWindow()
  screen.start()
}

/** For "restart": the new window is there before the old one goes, so that AVAkiOSC does not end with its last one. */
function renewWindow () {
  const old = mainWindow
  saver.lift()
  pages.cancel()
  const isOld = !!old && !old.isDestroyed()
  // It may have been moved to another screen
  const place = isOld ? placeFor(old, isKiosk(), displays) : undefined
  const isMaximized = isOld && !isKiosk() && old.isMaximized()
  createWindow(place)
  if (isMaximized) mainWindow.maximize()
  if (isOld) old.destroy()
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
  gpuTimer = setTimeout(() => { if (!isQuitting) screen.showCurrent() }, 1000)
  // Not more than once an hour, as the graphics card may be broken, and it also works without
  if (gpuCrashes === 3) setTimeout(restartApp, Math.max(GPU_RETRY - process.uptime() * 1000, 2000))
  if (gpuCrashes === 5) restartApp()
}

/** Nothing that a page does may leave the kiosk with a dead screen or another window. */
function keepAlive (contents) {
  let hangTimer = null
  contents.on('unresponsive', () => {
    clearTimeout(hangTimer)
    hangTimer = setTimeout(() => { if (cfg.watchdog && !contents.isDestroyed()) contents.forcefullyCrashRenderer() }, HANG_TIMEOUT)
  })
  for (const event of ['responsive', 'did-navigate', 'render-process-gone', 'destroyed']) contents.on(event, () => clearTimeout(hangTimer))

  contents.on('render-process-gone', (_e, { reason }) => {
    if (reason === 'clean-exit') return
    console.error(`[window] the page ended: ${reason}`)
    setTimeout(() => { if (!isQuitting && mainWindow && mainWindow.webContents === contents) screen.pageEnded() }, 1000)
  })
  endWhenHung(contents, { isOn: () => cfg.watchdog })
  contents.on('will-prevent-unload', (e) => e.preventDefault()) // leaves the page anyway
  contents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) pages.load(url)
    return { action: 'deny' }
  })
}

// ── App lifecycle ──────────────────────────────────────────────────────────

function start () {
  // One that fails must not keep the kiosk from starting
  const readFeatures = () => {
    const isManaged = hasNetworkManager()
    Object.assign(features, getFeatures({ hasNetworkManager: isManaged, mayChangeNetwork: isManaged && mayChangeNetwork() }))
  }
  ipcMain.on('avakiosc:page-settings', (event) => { event.returnValue = pageSettings() })
  for (const step of [readConfig, startWatchdog, applyLoginItem, readFeatures, startOsc, startUdp, startMdns, startNtpSync, startScheduler, startApps, startScreensaver, startNetwork, startUpdater, startWebAdmin]) {
    try { step() } catch (e) { console.error(`[app] ${step.name}:`, e) }
  }
  applyPermissions(session.defaultSession, () => cfg.allowed_permissions)
  session.defaultSession.on('will-download', (e, item) => {
    e.preventDefault()
    warnOnce(`[window] download refused: ${item.getURL()}`)
  })
  setInterval(() => { limitCache(); limitMemory() }, CACHE_INTERVAL)
  setInterval(followNetwork, NETWORK_INTERVAL)
  setInterval(readClock, CLOCK_INTERVAL)
  readClock()
  applyKioskMode()
  if (cfg.autostart) openWindow()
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
  if (BrowserWindow.getAllWindows().length === 0) openWindow()
})

app.on('before-quit', () => {
  if (isQuitting) return
  isQuitting = true
  if (endWatchdog) endWatchdog()
  // Does not wait for them, which would hold up a logout
  if (apps) apps.close().catch((e) => console.error('[apps]', e.message))
  screen.close()
  saver?.close()
  // After "restart_app" the next AVAkiOSC goes on with the trial
  if (!isRestarting) network?.quit()
  clearTimeout(scheduleTimer)
  clearInterval(ntpTimer)
  if (oscServer) oscServer.close()
  if (udpSock)   udpSock.close()
  if (bonjour)   bonjour.destroy()
  console.log('[app] exit')
})
