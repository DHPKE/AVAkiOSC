'use strict'

// The HTTP side of the web admin: who may ask, and what is answered. Has no dependency on Electron.
const { isSame } = require('./config')
const { MAX_PICTURE_BYTES } = require('./pictures')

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

/** Reads the body of a request, up to a limit. */
function readBytes (req, limit, tooLong) {
  return new Promise((resolve, reject) => {
    const chunks = []
    let length = 0
    req.on('data', (chunk) => {
      length += chunk.length
      if (length <= limit) chunks.push(chunk) // the rest is not kept, but the browser only reads the answer after it
    })
    req.on('error', reject)
    req.on('end', () => {
      if (length > limit) return reject(new HttpError(413, tooLong))
      resolve(Buffer.concat(chunks))
    })
  })
}

/** Reads and parses the JSON object of a request. */
async function readBody (req) {
  const bytes = await readBytes(req, MAX_BODY, 'The request is too long')
  let body
  try { body = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) } catch { throw new Error('The request is not valid JSON') }
  if (body === null || typeof body !== 'object' || Array.isArray(body)) throw new Error('The request must be a JSON object')
  return body
}

const readPicture = (req) => readBytes(req, MAX_PICTURE_BYTES, `The picture is too large, ${MAX_PICTURE_BYTES / (1024 * 1024)} MB at most`)

function sendPicture (res, { data, type }) {
  res.writeHead(200, { 'Content-Type': type, 'Content-Length': data.length, 'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-cache' })
  res.end(data)
}

/** Another website, open in the browser of the administrator, can send requests with the saved password. */
function isForeign ({ headers }) {
  if (!headers.origin) return false // not a browser
  try { return new URL(headers.origin).host !== headers.host } catch { return true }
}

/**
 * @param {object} kiosk
 *   config(), page(): the HTML, status(), getSettings(), postSettings(body), command(cmd, params), apps(req, res, url),
 *   features(), network: see network.js. pictures: see pictures.js. update: see update.js
 */
function createWebApi ({ config, page, status, getSettings, postSettings, command, apps, features, network, pictures, update }) {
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
    'POST /api/screen': async (req) => {
      await readBody(req)
      return unavailable('rotation')()
    },
    'GET /api/keyboard': () => ({ available: false, reason: features().keyboard, enabled: false, running: false }),
    'POST /api/keyboard': async (req) => {
      const { enabled } = await readBody(req)
      if (typeof enabled !== 'boolean') throw new Error('enabled has to be true or false')
      return enabled ? unavailable('keyboard')() : { ok: true } // what is off can be switched off
    },
    'GET /api/update': () => update.status(),
    'POST /api/update/check': () => update.check(),
    'POST /api/update/install': async (req) => update.install((await readBody(req)).version),
    'GET /api/network': () => network.state(),
    'POST /api/network': async (req, res) => trial(res, network.try, await readBody(req)),
    'POST /api/network/keep': (req, res) => trial(res, network.keep),
    'POST /api/network/undo': (req, res) => trial(res, network.undo),
    'GET /api/screensaver': () => pictures.list(),
    'GET /api/screensaver/logo': () => pictures.readLogo(),
    'POST /api/screensaver/logo': async (req) => {
      pictures.setLogo(await readPicture(req))
      return { ok: true }
    },
    'POST /api/screensaver/logo/standard': () => (pictures.chooseLogo('standard'), { ok: true }),
    'POST /api/screensaver/logo/none': () => (pictures.chooseLogo('none'), { ok: true }),
    'POST /api/screensaver/backgrounds': async (req) => {
      pictures.addBackground(await readPicture(req))
      return { ok: true }
    }
  }

  /** What takes the connection down for a moment is done after the answer. */
  async function trial (res, what, body) {
    if (features().network !== true) throw new Error(features().network)
    const { answer, afterwards } = await what(body)
    // The browser may be gone already, and then 'close' does not come again
    if (afterwards) res.destroyed ? afterwards() : res.once('close', afterwards)
    return answer
  }

  /** /api/screensaver/backgrounds/<name> */
  function backgroundRoute (method, pathname) {
    const [, name] = /^\/api\/screensaver\/backgrounds\/([^/]+)$/.exec(pathname) || []
    if (!name) return null
    if (method === 'GET') return () => pictures.readBackground(name)
    if (method === 'DELETE') return () => (pictures.removeBackground(name), { ok: true })
    return null
  }

  async function handle (req, res) {
    let url
    try {
      url = new URL(req.url, `http://${req.headers.host}`)
    } catch {
      throw new Error('Bad request')
    }

    if (req.method !== 'GET' && isForeign(req)) throw new HttpError(403, 'Request from another site refused')

    // Basic auth
    const credentials = Buffer.from((req.headers.authorization || '').replace('Basic ', ''), 'base64').toString()
    const colon = credentials.indexOf(':')
    const isUser = isSame(credentials.slice(0, colon), config().web_user)
    if (!isSame(credentials.slice(colon + 1), config().web_pass) || !isUser) {
      return sendJson(res, 401, { error: 'Wrong user name or password' }, { 'WWW-Authenticate': 'Basic realm="AVAkiOSC Admin"' })
    }

    // /api/apps... → uploaded Node.js apps and Node-RED flows
    if (url.pathname === '/api/apps' || url.pathname.startsWith('/api/apps/')) return apps(req, res, url)

    if (req.method === 'GET' && url.pathname === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      return res.end(page())
    }

    const route = routes[`${req.method} ${url.pathname}`] || backgroundRoute(req.method, url.pathname)
    if (!route) {
      const isThere = url.pathname === '/' || Object.keys(routes).some((key) => key.split(' ')[1] === url.pathname) ||
        backgroundRoute('GET', url.pathname)
      throw isThere ? new HttpError(405, `This address does not take ${req.method}`) : new HttpError(404, 'Not found')
    }
    const result = await route(req, res)
    if (Buffer.isBuffer(result?.data)) return sendPicture(res, result)
    sendJson(res, 200, result)
  }

  return (req, res) => {
    handle(req, res).catch((e) => {
      if (res.headersSent) return res.destroy()
      sendJson(res, e.status || 400, { error: e.message })
    })
  }
}

module.exports = { createWebApi }
