'use strict'

// The HTTP side of the web admin: who may ask, and what is answered. Has no dependency on Electron.
const { isSame } = require('./config')

const MAX_BODY = 1024 * 1024
const INPUTS = ['hide_cursor', 'disable_touch', 'disable_keyboard']

function sendJson (res, status, body, headers = {}) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers })
  res.end(JSON.stringify(body))
}

class HttpError extends Error {
  constructor (status, message) {
    super(message)
    this.status = status
  }
}

/** Reads and parses the JSON object of a request. */
function readBody (req) {
  return new Promise((resolve, reject) => {
    const chunks = []
    let length = 0
    req.on('data', (chunk) => {
      length += chunk.length
      if (length <= MAX_BODY) chunks.push(chunk) // the rest is not kept, but the browser only reads the answer after it
    })
    req.on('error', reject)
    req.on('end', () => {
      if (length > MAX_BODY) return reject(new HttpError(413, 'The request is too long'))
      let body
      try { body = JSON.parse(Buffer.concat(chunks).toString('utf8')) } catch { return reject(new Error('The request is not valid JSON')) }
      if (body === null || typeof body !== 'object' || Array.isArray(body)) return reject(new Error('Send a JSON object'))
      resolve(body)
    })
  })
}

/** Another website, open in the browser of the administrator, can send requests with the saved password. */
function isForeign ({ headers }) {
  if (!headers.origin) return false // not a browser
  try { return new URL(headers.origin).host !== headers.host } catch { return true }
}

/**
 * @param {object} kiosk
 *   config(), page(): the HTML, status(), getSettings(), postSettings(body), command(cmd, params), apps(req, res, url),
 *   features(), network: { list(), apply(body): returns what to do after the answer }
 */
function createWebApi ({ config, page, status, getSettings, postSettings, command, apps, features, network }) {
  const unavailable = (name) => () => { throw new Error(features()[name]) }

  const routes = {
    'GET /api/status': () => status(),
    'GET /api/config': () => getSettings(),
    'POST /api/config': async (req) => {
      await postSettings(await readBody(req))
      return { ok: true }
    },
    'POST /api/command': async (req) => {
      const { cmd, params } = await readBody(req)
      if (typeof cmd !== 'string') throw new Error('cmd must be a string')
      await command(cmd, params ?? {})
      return { ok: true }
    },
    'POST /api/input': async (req) => {
      const body = await readBody(req)
      const given = INPUTS.filter((key) => key in body)
      if (!given.length || !given.every((key) => typeof body[key] === 'boolean')) {
        throw new Error(`send true or false for one of ${INPUTS.join(', ')}`)
      }
      await postSettings(Object.fromEntries(given.map((key) => [key, body[key]])))
      return { ok: true }
    },
    // The operating system turns the screen and has a keyboard of its own
    'GET /api/screen': () => ({ rotation: 'normal', output: null }),
    'POST /api/screen': unavailable('rotation'),
    'GET /api/keyboard': () => ({ available: false, enabled: false, running: false }),
    'POST /api/keyboard': unavailable('keyboard'),
    'GET /api/network': () => ({ interfaces: network.list() }),
    'POST /api/network': async (req, res) => {
      if (features().network !== true) throw new Error(features().network)
      const afterwards = network.apply(await readBody(req))
      res.once('finish', afterwards) // it may cut the connection for a moment
      return { ok: true }
    }
  }

  async function handle (req, res) {
    let url
    try {
      url = new URL(req.url, `http://${req.headers.host}`)
    } catch {
      throw new Error('Bad request')
    }

    if (req.method !== 'GET' && isForeign(req)) throw new HttpError(403, 'Not allowed from another website')

    // Basic auth
    const credentials = Buffer.from((req.headers.authorization || '').replace('Basic ', ''), 'base64').toString()
    const colon = credentials.indexOf(':')
    const isUser = isSame(credentials.slice(0, colon), config().web_user)
    if (!isSame(credentials.slice(colon + 1), config().web_pass) || !isUser) {
      return sendJson(res, 401, { error: 'The user name or password is wrong' }, { 'WWW-Authenticate': 'Basic realm="AVAkiOSC Admin"' })
    }

    // /api/apps... → uploaded Node.js apps and Node-RED flows
    if (url.pathname === '/api/apps' || url.pathname.startsWith('/api/apps/')) return apps(req, res, url)

    if (req.method === 'GET' && url.pathname === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      return res.end(page())
    }

    const route = routes[`${req.method} ${url.pathname}`]
    if (!route) throw new HttpError(404, `There is nothing at ${req.method} ${url.pathname}`)
    sendJson(res, 200, await route(req, res))
  }

  return (req, res) => {
    handle(req, res).catch((e) => {
      if (res.headersSent) return res.destroy()
      sendJson(res, e.status || 400, { error: e.message })
    })
  }
}

module.exports = { createWebApi }
