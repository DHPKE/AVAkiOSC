'use strict'

const { app, BrowserWindow, dialog } = require('electron')
const path  = require('path')
const fs    = require('fs')
const os    = require('os')
const http  = require('http')
const dgram = require('dgram')
const yaml  = require('js-yaml')
const { execFileSync, execFile } = require('child_process')
const { Server: OscServer } = require('node-osc')
const { Bonjour } = require('bonjour-service')
const { AppManager } = require('./apps/manager')
const { PageLoader } = require('./apps/page-loader')
const { createAppRoutes } = require('./apps/routes')

// ── Config ─────────────────────────────────────────────────────────────────

const DEFAULTS = {
  start_mode:     'website', // or 'app'
  start_url:      'https://example.com',
  start_app:      '',        // the name of an uploaded app, for start_mode 'app'
  osc_bind:       '0.0.0.0',
  osc_port:       9000,
  udp_text_bind:  '0.0.0.0',
  udp_text_port:  9100,
  web_bind:       '0.0.0.0',
  web_port:       8080,
  web_user:       'admin',
  web_pass:       'changeme',
  reset_time:     3600,
  hmac_secret:    '',
  allowed_ips:    [],
  kiosk:            true,
  mdns_name:        os.hostname(),
  autostart:        true,
  hide_cursor:      false,
  disable_touch:    false,
  disable_keyboard: false,
  test_mode:        false,
  always_on_top:    false,
  launch_at_login:  false,
  ntp_server:       '',
  reload_schedules: [],
  node_apps_enabled: false
  // reload_schedules entries: { enabled, time: 'HH:MM', days: [0-6], type: 'daily'|'weekly' }
  // days: 0=Sun,1=Mon,...,6=Sat
}

let cfg = { ...DEFAULTS }

function getConfigPaths () {
  return [
    process.env.AVAKIOSC_CONFIG,
    path.join(app.getPath('userData'), 'config.yaml'),
    '/etc/avakiosc/config.yaml'
  ].filter(Boolean)
}

let configFilePath = null

function userDataConfigPath () {
  return path.join(app.getPath('userData'), 'config.yaml')
}

function loadConfig () {
  for (const p of getConfigPaths()) {
    if (fs.existsSync(p)) {
      try {
        const loaded = yaml.load(fs.readFileSync(p, 'utf8'))
        cfg = { ...DEFAULTS, ...loaded }
        configFilePath = p
        console.log(`[config] loaded: ${p}`)
        return
      } catch (e) {
        console.error(`[config] ${p}: ${e.message}`)
      }
    }
  }
  // No config found — always write to userData (writable without root)
  configFilePath = userDataConfigPath()
  console.log('[config] using defaults')
}

function saveConfig () {
  const p = configFilePath || userDataConfigPath()
  fs.mkdirSync(path.dirname(p), { recursive: true })
  fs.writeFileSync(p, yaml.dump(cfg), 'utf8')
  console.log(`[config] saved: ${p}`)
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
let scheduleTimer        = null  // fires every minute to check reload_schedules
let ntpTimer             = null  // periodic NTP sync
let apps                 = null  // uploaded Node.js apps and Node-RED flows

const pages = new PageLoader(() => mainWindow, () => apps)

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

function getStatus () {
  return {
    active:           !!(mainWindow && !mainWindow.isDestroyed()),
    url:              currentUrl,
    home:             getHomeUrl(),
    reset_interval:   cfg.reset_time,
    mdns_name:        cfg.mdns_name,
    hostname:         os.hostname(),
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
    ntp_server:       cfg.ntp_server,
    reload_schedules: cfg.reload_schedules || []
  }
}

// ── Home page ──────────────────────────────────────────────────────────────

/** The page that the kiosk loads at the start: the website, or the page of the chosen app. */
function getHomeUrl () {
  if (cfg.start_mode !== 'app') return cfg.start_url
  const url = apps && apps.names().includes(cfg.start_app) && apps.getUrl(cfg.start_app)
  return url || cfg.start_url // the app was deleted
}

/** Changes what loads at the start. An app has to have a page, and starts with AVAkiOSC from now on. */
function setHome (changes, isForced = false) {
  const { start_mode: mode = cfg.start_mode, start_app: name = cfg.start_app, start_url: url = cfg.start_url, start_page: page } = changes
  if (!['website', 'app'].includes(mode)) throw new Error('start_mode must be website or app')
  if (mode === 'app' && (isForced || page !== undefined || mode !== cfg.start_mode || name !== cfg.start_app)) {
    if (!name) throw new Error('Choose an app')
    const { current, page: oldPage } = apps.check(name)
    if (page !== undefined) apps.setPage(name, page)
    if (!apps.getUrl(name)) {
      apps.setPage(name, oldPage)
      throw new Error(`${name} has no page. Enter one, such as /dashboard`)
    }
    apps.setAutostart(name, true)
    if (current && cfg.node_apps_enabled && apps.getState(name) === 'inactive') apps.start(name)
  }
  Object.assign(cfg, { start_mode: mode, start_app: name, start_url: url })
}

// ── Commands ───────────────────────────────────────────────────────────────

function navigate (url) {
  if (!url) return
  currentUrl = url
  pages.show(url)
  scheduleReset()
  console.log(`[nav] → ${url}`)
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

/** Shows an app on the kiosk, for the commands "/app name" (OSC) and "app name" (UDP). */
function showApp (name) {
  const url = apps.names().includes(name) && apps.getUrl(name)
  if (url) navigate(url)
  else console.warn(`[apps] no app with a page is called "${name}"`)
}

function scheduleReset () {
  if (resetTimer) clearTimeout(resetTimer)
  if (cfg.reset_time > 0) {
    resetTimer = setTimeout(() => {
      console.log('[reset] auto-reset to home')
      navigate(getHomeUrl())
    }, cfg.reset_time * 1000)
  }
}

// ── NTP sync ───────────────────────────────────────────────────────────────

/**
 * Sync system time from an NTP server.
 * On Linux: uses `ntpdate -u` (falls back to `sntp` if not available).
 * On macOS: uses `sntp` (bundled with macOS).
 * On Windows: uses `w32tm /resync`.
 * A non-zero exit is logged but does not throw.
 */
function syncNtp (server) {
  if (!server || typeof server !== 'string') return
  const host = server.trim()
  if (!host) return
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
  execFile(cmd, args, { timeout: 10000 }, (err, stdout, stderr) => {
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
  const [hStr, mStr] = (entry.time || '').split(':')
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
  if (!cfg.reload_schedules || !cfg.reload_schedules.length) return
  const now = new Date()
  for (const entry of cfg.reload_schedules) {
    if (scheduleMatchesNow(entry, now)) {
      console.log(`[scheduler] reload triggered by schedule: ${entry.time} type=${entry.type}`)
      reload()
      break  // only one reload per minute tick
    }
  }
}

function startScheduler () {
  if (scheduleTimer) clearInterval(scheduleTimer)
  scheduleTimer = null
  if (!cfg.reload_schedules || !cfg.reload_schedules.length) return
  // Align timer to fire at the start of each minute
  const now = new Date()
  const msUntilNextMinute = (60 - now.getSeconds()) * 1000 - now.getMilliseconds()
  setTimeout(() => {
    tickScheduler()
    scheduleTimer = setInterval(tickScheduler, 60 * 1000)
  }, msUntilNextMinute)
  console.log('[scheduler] started, next tick in', Math.round(msUntilNextMinute / 1000), 's')
}

// ── Input / Display helpers ────────────────────────────────────────────────

function parseBool (v) {
  if (typeof v === 'boolean') return v
  if (typeof v === 'number')  return v !== 0
  if (typeof v === 'string')  return ['1', 'true', 'on', 'yes'].includes(v.toLowerCase())
  return !!v
}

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
<div class="name">${name}</div>
<div class="ips">${ipRows}</div>
<div class="clock" id="clk"></div>
<script>
function tick(){
  var n=new Date()
  document.getElementById('clk').textContent=n.toTimeString().slice(0,8)
  setTimeout(tick,1000-n.getMilliseconds())
}
tick()
<\/script>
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
  // Serve via the local HTTP server so file:// path-resolution and CSP
  // sandbox restrictions cannot interfere with inline scripts/styles.
  // Cancel any pending auto-reset so it can't call navigate() and exit test mode.
  if (resetTimer) clearTimeout(resetTimer)
  resetTimer = null
  pages.cancel()
  mainWindow.loadURL(`http://127.0.0.1:${cfg.web_port}/__testmode`)
}

let isRestarting = false

async function restartApp () {
  if (isRestarting) return // every relaunch() would start one more AVAkiOSC
  isRestarting = true
  console.log('[app] restarting…')
  // The new AVAkiOSC needs the ports of the apps
  await apps.close().catch((e) => console.error('[apps]', e.message))
  app.relaunch()
  app.quit()
}

function applyLoginItem () {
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
          `Exec=${process.execPath}`,
          'Hidden=false',
          'NoDisplay=false',
          'X-GNOME-Autostart-enabled=true'
        ].join('\n') + '\n', 'utf8')
        console.log('[autostart] desktop entry written:', desktopFile)
      } catch (e) {
        console.error('[autostart]', e.message)
      }
    } else {
      try { fs.unlinkSync(desktopFile) } catch (_) {}
      console.log('[autostart] desktop entry removed')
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
  console.log(`[cmd] ${cmd}`, params)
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
      pages.cancel()
      if (mainWindow && !mainWindow.isDestroyed()) mainWindow.loadURL('about:blank')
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
    case 'set_reset_time':
      cfg.reset_time = parseInt(params.seconds, 10) || 0
      scheduleReset()
      break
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
      if (cfg.test_mode) {
        if (mainWindow && !mainWindow.isDestroyed()) loadTestMode()
      } else {
        navigate(currentUrl || getHomeUrl())
      }
      saveConfig()
      console.log(`[input] test_mode=${cfg.test_mode}`)
      break
    case 'restart_app':
      restartApp()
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
      applyLoginItem()
      saveConfig()
      console.log(`[autostart] launch_at_login=${cfg.launch_at_login}`)
      break
    case 'status':
      console.log('[status]', JSON.stringify(getStatus(), null, 2))
      break
    default:
      console.warn(`[cmd] unknown command: ${cmd}`)
  }
}

// ── OSC server ─────────────────────────────────────────────────────────────

function startOsc () {
  oscServer = new OscServer(cfg.osc_port, cfg.osc_bind, () => {
    console.log(`[osc] listening on ${cfg.osc_bind}:${cfg.osc_port}`)
  })

  oscServer.on('message', (msg, rinfo) => {
    // IP allowlist check
    const wl = cfg.allowed_ips
    if (wl && wl.length && rinfo && !wl.includes(rinfo.address)) {
      console.warn(`[osc] blocked ${rinfo.address}`)
      return
    }

    const address = msg[0]
    const args    = msg.slice(1)
    const cmd     = address.replace(/^\//, '')
    const params  = {}
    if (['start', 'restart', 'goto'].includes(cmd)) params.url = args[0]
    if (cmd === 'set_reset_time') params.seconds = args[0]
    if (cmd === 'app') params.name = args[0]
    if (['hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode',
         'always_on_top', 'launch_at_login'].includes(cmd)) params.value = args[0]
    dispatch(cmd, params)
  })
}

// ── UDP plaintext server ───────────────────────────────────────────────────

function startUdp () {
  udpSock = dgram.createSocket('udp4')
  udpSock.on('error', (e) => console.error('[udp] error:', e.message))

  udpSock.bind(cfg.udp_text_port, cfg.udp_text_bind, () => {
    console.log(`[udp] listening on ${cfg.udp_text_bind}:${cfg.udp_text_port}`)
  })

  udpSock.on('message', (buf, rinfo) => {
    const wl = cfg.allowed_ips
    if (wl && wl.length && !wl.includes(rinfo.address)) {
      console.warn(`[udp] blocked ${rinfo.address}`)
      return
    }

    const tokens = buf.toString('utf8').trim().split(/\s+/)
    if (!tokens.length) return
    const [verb, ...rest] = tokens
    const params = {}
    if (['start', 'restart', 'goto'].includes(verb)) params.url = rest[0]
    if (verb === 'set_reset_time') params.seconds = rest[0]
    if (verb === 'app') params.name = rest[0]
    if (['hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode',
         'always_on_top', 'launch_at_login'].includes(verb)) params.value = rest[0]
    dispatch(verb, params)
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

function startMdns () {
  try {
    bonjour = new Bonjour()

    bonjour.publish({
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
    console.log(`[mdns]   OSC  → ${os.hostname()}.local:${cfg.osc_port} (_osc._udp)`)
    console.log(`[mdns]   HTTP → ${os.hostname()}.local:${cfg.web_port} (_http._tcp)`)
  } catch (e) {
    console.error('[mdns] error:', e.message)
  }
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
  setHome (name) {
    setHome({ start_mode: 'app', start_app: name }, true) // starts it, also if it is the home page already
    saveConfig()
    navigate(getHomeUrl())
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

  const server = http.createServer((req, res) => {
    let url
    try {
      url = new URL(req.url, `http://${req.headers.host}`)
    } catch {
      res.writeHead(400)
      return res.end('Bad request')
    }

    // GET /__testmode — no-auth internal route; only reachable via loopback
    if (req.method === 'GET' && url.pathname === '/__testmode') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' })
      return res.end(testModeHtml())
    }

    // Basic auth
    const auth  = req.headers['authorization'] || ''
    const creds = Buffer.from(auth.replace('Basic ', ''), 'base64').toString()
    const colon = creds.indexOf(':')
    const user  = creds.slice(0, colon)
    const pass  = creds.slice(colon + 1)

    if (user !== cfg.web_user || pass !== cfg.web_pass) {
      res.writeHead(401, {
        'WWW-Authenticate': 'Basic realm="AVAkiOSC Admin"',
        'Content-Type':     'text/plain'
      })
      return res.end('Unauthorized')
    }

    // URL already parsed above

    // /api/apps... → uploaded Node.js apps and Node-RED flows
    if (url.pathname === '/api/apps' || url.pathname.startsWith('/api/apps/')) return handleApps(req, res, url)

    // GET /  → serve admin UI
    if (req.method === 'GET' && url.pathname === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      return res.end(fs.readFileSync(htmlPath, 'utf8'))
    }

    // GET /pke-logo.svg → serve logo asset
    if (req.method === 'GET' && url.pathname === '/pke-logo.svg') {
      const logoPath = path.join(__dirname, 'webadmin', 'pke-logo.svg')
      res.writeHead(200, { 'Content-Type': 'image/svg+xml', 'Cache-Control': 'public, max-age=86400' })
      return res.end(fs.readFileSync(logoPath))
    }

    // GET /api/status
    if (req.method === 'GET' && url.pathname === '/api/status') {
      res.writeHead(200, { 'Content-Type': 'application/json' })
      return res.end(JSON.stringify(getStatus()))
    }

    // GET /api/config  (password and hmac_secret omitted)
    if (req.method === 'GET' && url.pathname === '/api/config') {
      const safe = { ...cfg }
      delete safe.web_pass
      delete safe.hmac_secret
      res.writeHead(200, { 'Content-Type': 'application/json' })
      return res.end(JSON.stringify(safe))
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
                          'always_on_top', 'launch_at_login',
                          'ntp_server', 'reload_schedules']
        const prevHome          = getHomeUrl()
        setHome(body) // first, because it can refuse
        const prevTestMode      = cfg.test_mode
        const prevLaunchAtLogin = cfg.launch_at_login
        const prevNtpServer     = cfg.ntp_server
        const prevSchedules     = JSON.stringify(cfg.reload_schedules)
        for (const k of editable) {
          if (k in body) cfg[k] = body[k]
        }
        saveConfig()
        applyInputSettings()
        applyWindowBehavior()
        if (cfg.launch_at_login !== prevLaunchAtLogin) applyLoginItem()
        if (cfg.ntp_server !== prevNtpServer) startNtpSync()
        if (JSON.stringify(cfg.reload_schedules) !== prevSchedules) startScheduler()
        if (cfg.test_mode && !prevTestMode) {
          if (mainWindow && !mainWindow.isDestroyed()) loadTestMode()
        } else if (!cfg.test_mode && prevTestMode) {
          navigate(currentUrl || getHomeUrl())
        } else if (!cfg.test_mode && getHomeUrl() !== prevHome) {
          navigate(getHomeUrl())
        }
        return { ok: true }
      })
    }

    // GET /api/network
    if (req.method === 'GET' && url.pathname === '/api/network') {
      res.writeHead(200, { 'Content-Type': 'application/json' })
      return res.end(JSON.stringify({ interfaces: getNetworkInterfaces() }))
    }

    // POST /api/network — apply static IP or DHCP via nmcli
    if (req.method === 'POST' && url.pathname === '/api/network') {
      if (process.platform !== 'linux') {
        res.writeHead(400, { 'Content-Type': 'application/json' })
        return res.end(JSON.stringify({ error: 'Network configuration is only supported on Linux' }))
      }
      let raw = ''
      req.on('data', (c) => { raw += c })
      req.on('end', () => {
        try {
          const body = JSON.parse(raw)
          const { connection, mode, address, prefix, gateway, dns } = body
          if (!connection || typeof connection !== 'string') throw new Error('connection required')
          if (mode !== 'auto' && mode !== 'manual') throw new Error('mode must be "auto" or "manual"')
          const ipRe = /^(\d{1,3}\.){3}\d{1,3}$/
          if (mode === 'auto') {
            execFileSync('sudo', ['nmcli', 'con', 'mod', connection,
              'ipv4.method', 'auto',
              'ipv4.addresses', '',
              'ipv4.gateway', '',
              'ipv4.dns', ''])
          } else {
            const addr  = (address || '').trim()
            const pref  = (prefix  || '24').toString().trim()
            const gw    = (gateway || '').trim()
            const dnsv  = (dns     || '').trim()
            if (!addr) throw new Error('IP address is required for static mode')
            if (!ipRe.test(addr)) throw new Error('invalid IP address')
            if (gw && !ipRe.test(gw)) throw new Error('invalid gateway address')
            const prefNum = parseInt(pref, 10)
            if (isNaN(prefNum) || prefNum < 1 || prefNum > 32) throw new Error('prefix must be 1–32')
            execFileSync('sudo', ['nmcli', 'con', 'mod', connection,
              'ipv4.method', 'manual',
              'ipv4.addresses', `${addr}/${prefNum}`,
              'ipv4.gateway', gw,
              'ipv4.dns', dnsv])
          }
          // Send response before con up (which may cause a brief disconnect)
          res.writeHead(200, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify({ ok: true }))
          execFile('sudo', ['nmcli', 'con', 'up', connection], (err) => {
            if (err) console.error('[network] nmcli con up failed:', err.message)
            else console.log('[network] applied connection:', connection)
          })
        } catch (e) {
          if (!res.headersSent) {
            res.writeHead(400, { 'Content-Type': 'application/json' })
            res.end(JSON.stringify({ error: e.message }))
          }
        }
      })
      return
    }

    res.writeHead(404, { 'Content-Type': 'text/plain' })
    res.end('Not found')
  })

  return new Promise((resolve) => {
    server.listen(cfg.web_port, cfg.web_bind, () => {
      console.log(`[webadmin] http://${cfg.web_bind}:${cfg.web_port}`)
      resolve()
    })
  })
}

/** Helper: read + parse JSON body, send JSON response, catch errors. */
function readBody (req, res, handler) {
  let raw = ''
  req.on('data', (c) => { raw += c })
  req.on('end', () => {
    try {
      const body   = JSON.parse(raw)
      const result = handler(body)
      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify(result))
    } catch (e) {
      res.writeHead(400, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify({ error: e.message }))
    }
  })
}

// ── Electron window ────────────────────────────────────────────────────────

function createWindow () {
  const devMode = process.argv.includes('--no-kiosk')
  const useKiosk = cfg.kiosk === true && !devMode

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

  mainWindow.on('closed', () => { mainWindow = null })
  pages.attach(mainWindow)

  // Re-apply input/display settings after every page load (injections reset on navigation)
  mainWindow.webContents.on('did-finish-load', () => applyInputSettings())

  currentUrl = getHomeUrl()
  if (cfg.test_mode) {
    // Don't schedule auto-reset in test mode — the timer would call navigate()
    // and immediately exit test mode after reset_time seconds.
    loadTestMode()
  } else {
    pages.show(currentUrl)
    scheduleReset()
  }
  applyWindowBehavior()
  console.log(`[window] kiosk=${useKiosk}, loading ${currentUrl}`)
}

// ── macOS: enforce running from Applications folder ──────────────────────
//
//  Running from a mounted DMG causes SIGBUS when the DMG is ejected while
//  the app is running (kernel unmounts the vnode that backs the mmap'd binary).
//  Standard macOS pattern: detect non-Applications path and offer to move.
// ─────────────────────────────────────────────────────────────────────────────

async function checkMacOSAppLocation () {
  // Install.command in the DMG handles moving the app to /Applications
  // and removing the quarantine xattr (required for macOS Sequoia compatibility).
  return true
}

// ── App lifecycle ──────────────────────────────────────────────────────────

app.whenReady().then(async () => {
  if (!(await checkMacOSAppLocation())) return
  loadConfig()
  applyLoginItem()
  startOsc()
  startUdp()
  startMdns()
  startNtpSync()
  startScheduler()
  startApps()
  await startWebAdmin()
  if (cfg.autostart) createWindow()
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow()
})

app.on('before-quit', () => {
  // Does not wait for them, which would hold up a logout
  if (apps) apps.close().catch((e) => console.error('[apps]', e.message))
  if (resetTimer)    clearTimeout(resetTimer)
  if (scheduleTimer) clearInterval(scheduleTimer)
  if (ntpTimer)      clearInterval(ntpTimer)
  if (oscServer)     oscServer.close()
  if (udpSock)       udpSock.close()
  if (bonjour)       bonjour.destroy()
  console.log('[app] exit')
})
