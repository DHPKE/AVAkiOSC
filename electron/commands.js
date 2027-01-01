'use strict'

// The commands of OSC, UDP and the web admin. Has no dependency on Electron.
const { isOn, readSeconds } = require('./config')
const { hideLogin } = require('./streams')

const SWITCHES = ['hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode', 'always_on_top', 'launch_at_login', 'watchdog']
// Nobody could start the kiosk again from the network, or it is about its safety, so these need the password of the web admin
const WEB_ONLY = ['quit_app', 'watchdog']

const isMissing = (value) => value === undefined || value === null || value === ''

/**
 * @param {object} kiosk
 *   screen: see screen.js. homeUrl(). appUrl(name): throws if there is no such page. change(changes): saves and applies
 *   settings. clear(), restartApp(), quit(), syncClock(), status(). features. warn(message), log(...)
 */
function createCommands ({ screen, homeUrl, appUrl, change, clear, restartApp, quit, syncClock, status, features = {}, warn, log = console.log }) {
  const url = (params) => isMissing(params.url) ? null : params.url

  const commands = {
    goto: (params) => screen.goto(url(params) ?? homeUrl()),
    start: (params) => screen.goto(url(params) ?? homeUrl()),
    home: () => screen.goto(homeUrl()),
    app: (params) => {
      if (isMissing(params.name)) throw new Error('app needs the name of an app')
      screen.goto(appUrl(String(params.name)))
    },
    stop: () => screen.stop(),
    restart: (params) => screen.restart(url(params)),
    reload: () => screen.reload(),
    clear: () => clear(),
    set_reset_time: (params) => {
      const seconds = readSeconds(params.seconds)
      if (seconds === null) throw new Error('set_reset_time needs a whole number of seconds')
      change({ reset_time: seconds })
    },
    restart_app: () => restartApp(),
    quit_app: () => quit(),
    sync_ntp: () => syncClock(),
    // The Linux kiosk has this switch. Here it always counts as on, and nothing is to be done
    hardware_video: () => {},
    status: () => log('[status]', hideLogin(JSON.stringify(status())))
  }
  for (const name of SWITCHES) commands[name] = (params) => change({ [name]: isOn(params.value) })

  /** Throws if the command cannot be done. Some return a promise. */
  function dispatch (cmd, params = {}) {
    if (!Object.hasOwn(commands, cmd)) throw new Error(`Unknown command: ${cmd}`)
    if (params === null || typeof params !== 'object' || Array.isArray(params)) throw new Error('params must be an object')
    const result = commands[cmd](params)
    log(`[cmd] ${cmd}`, hideLogin(JSON.stringify(params)))
    return result
  }

  /** A command from OSC or UDP. Whatever is in it, AVAkiOSC has to go on. */
  function receive (source, address, cmd, value) {
    const refuse = (e) => warn(`[${source}] ${address}: ${e.message}`)
    if (WEB_ONLY.includes(cmd)) return refuse(new Error(`${cmd} is only for the web admin`))
    const params = {}
    if (['start', 'restart', 'goto'].includes(cmd)) params.url = value
    if (cmd === 'set_reset_time') params.seconds = value
    if (cmd === 'app') params.name = value
    if (SWITCHES.includes(cmd)) params.value = value
    try {
      Promise.resolve(dispatch(cmd, params)).catch(refuse)
    } catch (e) {
      refuse(e)
    }
  }

  return { dispatch, receive }
}

module.exports = { createCommands }
