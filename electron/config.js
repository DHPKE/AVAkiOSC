'use strict'

// The settings, and the checks of what comes in from outside. Has no dependency on Electron.
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { isDeepStrictEqual } = require('util')
const yaml = require('js-yaml')
const { retry } = require('../nodeapps/app-data.js')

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
  watchdog:         true, // starts AVAkiOSC again when it crashes or hangs
  ntp_server:       '',
  reload_schedules: [],
  node_apps_enabled: false,
  suppress_dialogs:     true, // message boxes of pages are answered at once
  allowed_permissions:  [],   // such as ['media'], for pages that need the camera
  screensaver_enabled:  false,
  screensaver_timeout:  120,
  screensaver_interval: 60
  // reload_schedules entries: { enabled, time: 'HH:MM', days: [0-6], type: 'daily'|'weekly' }
  // days: 0=Sun,1=Mon,...,6=Sat
}

const isMapping = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)

/** The value of a switch, the same as is_on in app/nodeapps.py. A command without a value switches on. */
function isOn (value) {
  if (value === undefined || value === null) return true
  if (typeof value === 'object') return false // a list or a mapping
  if (typeof value === 'boolean') return value
  if (typeof value === 'number') return value !== 0
  const text = String(value).trim().toLowerCase()
  if (/^[+-]?(\d+(\.\d*)?|\.\d+)(e[+-]?\d+)?$/.test(text)) return Number(text) !== 0
  return ['true', 'on', 'yes'].includes(text)
}

/** A list of whole entries, also from one text with commas or spaces. */
const textList = (value) => [value].flat().filter((entry) => entry !== null && entry !== undefined)
  .flatMap((entry) => String(entry).split(/[\s,;]+/)).filter(Boolean)

/** allowed_ips, the same as ip_list in app/nodeapps.py */
const ipList = textList

/** Programs on this computer always may send: the apps do. An empty list allows everybody. */
function isIpAllowed (address, value) {
  const allowed = ipList(value)
  return !allowed.length || allowed.includes(address) || address.startsWith('127.') || address === '::1'
}

/** The seconds of set_reset_time, or null. Only whole numbers. */
function readSeconds (value) {
  if (typeof value === 'number') return Number.isInteger(value) && value >= 0 && value <= 999999999 ? value : null
  return typeof value === 'string' && /^\d{1,9}$/.test(value) ? Number(value) : null
}

/** The name or address of a time server. */
const isServerName = (text) => /^[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}$/.test(text)

/** Returns the address as the kiosk loads it. Without a scheme it is http, as in localhost:3000. Streams: see streams.js. */
function checkUrl (value) {
  const text = typeof value === 'string' ? value.trim() : ''
  if (text === 'about:blank') return text
  const [, scheme] = /^([a-z][a-z\d+.-]*):\/\//i.exec(text) || []
  if (/^(rtsps?|rtmps?|srt|udp|rtp|mms)$/i.test(scheme)) {
    throw new Error(`A browser cannot play ${scheme.toUpperCase()}. Use the HLS (….m3u8) or WebRTC (…/whep) address of the stream`)
  }
  const url = scheme ? text : `http://${text}`
  // OSC carries it from the web admin to the Linux kiosk, in one packet
  if (Buffer.byteLength(url) > MAX_ADDRESS) throw new Error('The address is too long')
  // The parser of the browser would take the first part of a path for the computer
  const isWithoutHost = /^[\\/]/.test(text) || /^(https?|(hls|whep)s?):\/\/\//i.test(url)
  if (isWithoutHost || !/^(https?|file|(hls|whep)s?):/i.test(url) || !URL.canParse(url.replace(/^(hls|whep)(s?):/i, 'http$2:'))) {
    throw new Error(`Not an address that the kiosk can load: ${JSON.stringify(value)}. It has to be http, https or file, or a stream`)
  }
  return url
}

const MAX_ADDRESS = 60000

/** Returns undefined for a value that cannot be used. */
function cleanValue (key, value) {
  const standard = DEFAULTS[key]
  if (key === 'start_mode') return ['website', 'app'].includes(value) ? value : undefined
  if (key === 'start_url') try { return checkUrl(value) } catch { return undefined }
  // A single address without a list still has to protect the kiosk
  if (key === 'allowed_ips') return ipList(value)
  if (key === 'allowed_permissions') return textList(value)
  if (key === 'reload_schedules') return Array.isArray(value) ? value.filter(isMapping) : undefined
  if (typeof standard === 'boolean') return isOn(value)
  if (typeof standard === 'number') {
    const number = Number(value)
    const minimum = { reset_time: 0, screensaver_timeout: 10, screensaver_interval: 5 }[key]
    const isValid = minimum === undefined ? number >= 1 && number <= 65535 : number >= minimum
    return isValid && Number.isInteger(number) ? number : undefined
  }
  return typeof value === 'object' ? undefined : String(value)
}

/** Every setting with a value of the right type. Keeps what it does not know, such as the settings of the Python service. */
function cleanConfig (config) {
  const clean = { ...config }
  for (const [key, standard] of Object.entries(DEFAULTS)) {
    const value = config[key] ?? standard
    clean[key] = cleanValue(key, value)
    if (clean[key] === undefined) {
      console.warn(`[config] ${key} is not valid, using ${JSON.stringify(standard)}`)
      clean[key] = standard
    }
  }
  return clean
}

// ── Settings from the web admin ────────────────────────────────────────────
// Unlike the file, which is read tolerantly, a request is refused as a whole: nothing is silently replaced

const SWITCHES = ['hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode', 'always_on_top',
  'launch_at_login', 'watchdog', 'screensaver_enabled', 'hardware_video', 'kiosk']
const MINIMUMS = { reset_time: 0, screensaver_timeout: 10, screensaver_interval: 5 }
const FEATURE_OF = { screensaver_enabled: 'screensaver', hardware_video: 'hardware_video' }

function checkSchedules (entries) {
  if (!Array.isArray(entries) || entries.length > 100) throw new Error('reload_schedules must be a list')
  return entries.map((entry) => {
    if (!isMapping(entry) || typeof entry.time !== 'string' || !/^([01]\d|2[0-3]):[0-5]\d$/.test(entry.time)) {
      throw new Error('Every schedule needs a time such as 08:00')
    }
    const { time, type = 'daily' } = entry
    const days = entry.days || []
    if (!['daily', 'weekly'].includes(type) || !Array.isArray(days) || !days.every((day) => Number.isInteger(day) && day >= 0 && day <= 6)) {
      throw new Error('A schedule is daily, or weekly with days from 0 (Sunday) to 6')
    }
    return { enabled: !!entry.enabled, time, type, days: [...new Set(days)].sort() }
  })
}

function checkSetting (key, value) {
  if (SWITCHES.includes(key)) {
    if (typeof value !== 'boolean') throw new Error(`${key} must be true or false`)
    return value
  }
  if (key in MINIMUMS) {
    if (!Number.isInteger(value) || value < MINIMUMS[key] || value > 999999999) {
      throw new Error(`${key} must be a whole number of at least ${MINIMUMS[key]}`)
    }
    return value
  }
  if (key === 'reload_schedules') return checkSchedules(value)
  if (typeof value !== 'string') throw new Error(`${key} must be text`)
  const text = value.trim()
  if (key === 'start_mode' && !['website', 'app'].includes(value)) throw new Error('start_mode must be website or app')
  if (key === 'mdns_name' && (Buffer.byteLength(text) > 40 || /[\p{C}\p{Zl}\p{Zp}]/u.test(text))) {
    throw new Error('The name is too long, or has characters that cannot be shown')
  }
  if (key === 'ntp_server' && text && !isServerName(text)) throw new Error('The time server must be a name or an IP address')
  return ['mdns_name', 'ntp_server'].includes(key) ? text : value
}

const KEYS = [...SWITCHES, ...Object.keys(MINIMUMS), 'start_mode', 'start_url', 'start_app', 'start_page', 'mdns_name', 'ntp_server', 'reload_schedules']

/**
 * The changes that POST /api/config asks for, checked. Throws a sentence for a person if one of them is wrong.
 * @param {object} current  the settings as GET /api/config gives them. What is sent back unchanged is not a change
 * @param {object} features  true, or why something is not available here
 */
function checkSettings (body, current, features = {}) {
  if (!isMapping(body)) throw new Error('The request must be a JSON object')
  const changes = {}
  const isSameAsNow = (key, value) => Object.hasOwn(current, key) && isDeepStrictEqual(value, current[key])
  // The page belongs to the app: the same text for another app is a change
  const isOtherApp = ['start_mode', 'start_app'].some((key) => key in body && !isSameAsNow(key, body[key]))
  for (const [key, value] of Object.entries(body)) {
    if (isSameAsNow(key, value) && !(key === 'start_page' && isOtherApp)) continue
    if (!KEYS.includes(key)) {
      const isOfFile = Object.hasOwn(current, key) || ['web_pass', 'hmac_secret'].includes(key)
      throw new Error(isOfFile ? `${key} can only be changed in the config file` : `Unknown setting: ${key}`)
    }
    // The form sends the address also while an app is chosen, and it may be empty then
    if (key === 'start_url' && value === '' && (body.start_mode ?? current.start_mode) === 'app') continue
    changes[key] = key === 'start_url' && typeof value === 'string' ? checkUrl(value) : checkSetting(key, value)
    const feature = features[FEATURE_OF[key] ?? key]
    if (changes[key] === true && typeof feature === 'string') throw new Error(feature)
  }
  return changes
}

const unreadable = new Set()

/** Reads the first file that has settings. path is null when there is none. */
function loadConfig (files) {
  for (const file of files) {
    let text
    try {
      text = retry(() => fs.readFileSync(file, 'utf8'), 100) // rather a late start than one without the settings
    } catch (e) {
      if (e.code !== 'ENOENT') {
        console.error(`[config] ${file}: ${e.message}`)
        unreadable.add(file)
      }
      continue
    }
    try {
      const loaded = yaml.load(text)
      if (!isMapping(loaded)) throw new Error('has no settings')
      return { path: file, config: cleanConfig(loaded) }
    } catch (e) {
      console.error(`[config] ${file}: ${e.message}`)
      keepDamaged(file)
    }
  }
  return { path: null, config: cleanConfig({}) }
}

/** The next save must not overwrite a file that somebody may want to repair. */
function keepDamaged (file) {
  try {
    fs.renameSync(file, `${file}.bad`)
    console.error(`[config] kept as ${file}.bad`)
  } catch (e) {
    console.error(`[config] ${e.message}`)
  }
}

/** Writes the settings so that a power cut leaves either the old or the new file. Returns whether they had changed. */
function saveConfig (file, config) {
  if (unreadable.has(file)) throw new Error(`${file} could not be read at the start, so it is not overwritten. Restart AVAkiOSC`)
  const text = yaml.dump(config)
  const target = fs.existsSync(file) ? fs.realpathSync(file) : file
  if (fs.existsSync(target) && fs.readFileSync(target, 'utf8') === text) return false
  fs.mkdirSync(path.dirname(target), { recursive: true })
  const temporary = `${target}.tmp`
  try {
    fs.writeFileSync(temporary, text, { mode: 0o600, flush: true })
    retry(() => fs.renameSync(temporary, target))
  } catch (e) {
    fs.rmSync(temporary, { force: true })
    // In /etc, AVAkiOSC may be allowed to change the file but not the folder
    if (!['EACCES', 'EPERM', 'EBUSY'].includes(e.code)) throw e
    fs.writeFileSync(target, text, { flush: true })
  }
  return true
}

/** Whether two texts are the same, in a time that does not tell how much of them is. */
function isSame (a, b) {
  const [hashA, hashB] = [a, b].map((text) => crypto.createHash('sha256').update(text).digest())
  return crypto.timingSafeEqual(hashA, hashB)
}

/** The last token signs the others: hex HMAC-SHA256 of them, joined by one space. Returns the others, or null. */
function checkSignature (tokens, secret) {
  const signed = tokens.slice(0, -1)
  const expected = crypto.createHmac('sha256', secret).update(signed.join(' ')).digest('hex')
  return isSame(tokens.at(-1).toLowerCase(), expected) ? signed : null
}

module.exports = {
  DEFAULTS, isOn, ipList, isIpAllowed, readSeconds, isServerName, checkUrl, checkSettings, cleanConfig, loadConfig, saveConfig, isSame, checkSignature
}
