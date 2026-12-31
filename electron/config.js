'use strict'

// The settings, and the checks of what comes in from outside. Has no dependency on Electron.
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')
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
  node_apps_enabled: false
  // reload_schedules entries: { enabled, time: 'HH:MM', days: [0-6], type: 'daily'|'weekly' }
  // days: 0=Sun,1=Mon,...,6=Sat
}

const isMapping = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)

function parseBool (v) {
  if (typeof v === 'boolean') return v
  if (typeof v === 'number')  return v !== 0
  if (typeof v === 'string')  return ['1', 'true', 'on', 'yes'].includes(v.toLowerCase())
  return !!v
}

/** Returns the address as the kiosk loads it. Without a scheme it is http, as in localhost:3000. Streams: see streams.js. */
function checkUrl (value) {
  const text = typeof value === 'string' ? value.trim() : ''
  if (text === 'about:blank') return text
  const [, scheme] = /^([a-z][a-z\d+.-]*):\/\//i.exec(text) || []
  if (/^(rtsps?|rtmps?|srt|udp|rtp|mms)$/i.test(scheme)) {
    throw new Error(`A browser cannot play ${scheme.toUpperCase()}. Use the HLS (….m3u8) or WebRTC (…/whep) address of the stream`)
  }
  const url = scheme ? text : `http://${text}`
  if (!/^(https?|file|(hls|whep)s?):/i.test(url) || !URL.canParse(url.replace(/^(hls|whep)(s?):/i, 'http$2:'))) {
    throw new Error(`Not an address that the kiosk can load: ${JSON.stringify(value)}. It has to be http, https or file, or a stream`)
  }
  return url
}

/** Returns undefined for a value that cannot be used. */
function cleanValue (key, value) {
  const standard = DEFAULTS[key]
  if (key === 'start_mode') return ['website', 'app'].includes(value) ? value : undefined
  if (key === 'start_url') try { return checkUrl(value) } catch { return undefined }
  // A single address without a list still has to protect the kiosk
  if (key === 'allowed_ips') return [].concat(value).map((ip) => String(ip).trim()).filter(Boolean)
  if (key === 'reload_schedules') return Array.isArray(value) ? value.filter(isMapping) : undefined
  if (typeof standard === 'boolean') return parseBool(value)
  if (typeof standard === 'number') {
    const number = Number(value)
    const isValid = key === 'reset_time' ? number >= 0 : number >= 1 && number <= 65535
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

module.exports = { DEFAULTS, parseBool, checkUrl, cleanConfig, loadConfig, saveConfig, isSame, checkSignature }
