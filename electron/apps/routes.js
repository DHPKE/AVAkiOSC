'use strict'

// The part of the WebAdmin that belongs to the apps: /api/apps...
const fs = require('fs')
const path = require('path')
const { pipeline } = require('stream/promises')
const { Transform } = require('stream')
const { isOn } = require('../config')

const MAX_UPLOAD = 1024 * 1024 * 1024
const MAX_BODY = 1024 * 1024

class HttpError extends Error {
  constructor (status, message) {
    super(message)
    this.status = status
  }
}

function send (res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
  res.end(JSON.stringify(body))
}

async function readJsonBody (req) {
  const chunks = []
  let length = 0
  for await (const chunk of req) {
    length += chunk.length
    if (length <= MAX_BODY) chunks.push(chunk) // the rest is read too, or the answer gets lost
  }
  if (length > MAX_BODY) throw new HttpError(413, 'The request is too long')
  let body
  try {
    body = length ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : {}
  } catch {
    throw new HttpError(400, 'The request is not valid JSON')
  }
  return body && typeof body === 'object' ? body : {}
}

/** Uploads can be large, so they go to the disk and not into the memory. */
async function saveUpload (req, file) {
  // Refused before the first byte when the size is known, because the answer can be read then
  if (Number(req.headers['content-length']) > MAX_UPLOAD) throw new HttpError(413, 'The file is larger than 1 GB')
  let length = 0
  const limit = new Transform({
    transform (chunk, _encoding, done) {
      length += chunk.length
      done(length > MAX_UPLOAD ? new HttpError(413, 'The file is larger than 1 GB') : null, chunk)
    }
  })
  await pipeline(req, limit, fs.createWriteStream(file))
  if (!length) throw new Error('The file is empty')
}

/**
 * @param {import('./manager.js').AppManager} manager
 * @param {{ setEnabled: (on: boolean) => void, show: (url: string) => void, getHomeApp: () => string,
 *   setHome: (name: string, page?: string) => void, clearHome: (name: string) => void }} kiosk
 * @returns {(req, res, url: URL) => Promise<void>}
 */
function createAppRoutes (manager, kiosk) {
  const getUrl = (name, page) => {
    manager.check(name)
    const url = manager.getUrl(name)
    if (page === undefined || page === null) {
      if (!url) throw new Error('This app has no page. Enter one under Data')
      return url
    }
    if (typeof page !== 'string' || !/^\/(?![\/\\])/.test(page)) throw new Error('The page has to start with /')
    const meta = manager.readMeta(name) // a page on the app itself, also when its own one is elsewhere
    return `http://localhost:${manager.getPagePort(name, meta)}${page}`
  }
  const actions = {
    start: (name) => manager.start(name),
    stop: (name) => manager.stop(manager.check(name) && name),
    restart: (name) => manager.restart(name),
    retry: (name) => manager.reinstall(name),
    reinstall: (name) => manager.reinstall(name),
    autostart: (name, body) => manager.setAutostart(name, body.enabled !== undefined && body.enabled !== null && isOn(body.enabled)),
    inputs: (name, body) => manager.setInputs(name, body.inputs),
    page: (name, body) => manager.setPage(name, body.page),
    show: (name, body) => kiosk.show(getUrl(name, body.page)),
    home: (name, body) => body.enabled === false ? kiosk.clearHome(name) : getUrl(name, body.page) && kiosk.setHome(name, body.page)
  }

  async function handle (req, url) {
    const [name, action] = url.pathname.split('/').slice(3).map(decodeURIComponent)
    if (req.method === 'GET') {
      if (!name) return { enabled: manager.isEnabled(), runtime: manager.runtimeInfo(), home: kiosk.getHomeApp() || null, apps: manager.list() }
      if (action === 'log') return { log: manager.getLog(name) }
      if (action === 'data') return manager.getData(name)
      throw new HttpError(405, 'This address does not take GET')
    }
    // Another website that is open in the browser of the administrator cannot send this header
    if (!req.headers['x-avakiosc']) throw new Error('The header X-AVAkiOSC is missing')

    if (req.method === 'DELETE' && name && !action) {
      await manager.delete(name)
      return { ok: true }
    }
    if (req.method !== 'POST') return null
    // /api/apps/enabled and /runtime as the Debian kiosk had them
    const alias = !action && ['enabled', 'runtime'].includes(name) && name
    if (!name) {
      const isRoomwire = url.searchParams.get('kind') === 'roomwire'
      if (!isRoomwire && !manager.isEnabled()) throw new Error('Apps are switched off')
      const file = path.join(manager.dir, `upload-${Date.now()}-${Math.random().toString(36).slice(2)}`)
      const port = url.searchParams.get('port')
      if (port && !/^\d{1,5}$/.test(port)) throw new Error('The port must be a number')
      try {
        await saveUpload(req, file)
        const result = await manager.upload(file, {
          fileName: path.basename(url.searchParams.get('filename') || ''),
          name: (url.searchParams.get('name') || '').trim().toLowerCase(),
          port: port ? Number(port) : undefined,
          isRoomwire
        })
        return { ok: true, ...result }
      } finally {
        fs.rmSync(file, { force: true })
      }
    }
    const body = await readJsonBody(req)
    if (name === '-' || alias) { // no app can have the name -
      const what = alias || action
      if (what === 'enabled') {
        if (typeof body.enabled !== 'boolean') throw new Error('enabled has to be true or false')
        await kiosk.setEnabled(body.enabled)
      } else if (what === 'runtime') manager.downloadRuntime()
      else return null
      return { ok: true }
    }
    if (!Object.hasOwn(actions, action)) return null // 404
    await actions[action](name, body)
    return { ok: true }
  }

  return async (req, res, url) => {
    try {
      const result = await handle(req, url)
      if (result) send(res, 200, result)
      else send(res, 404, { error: 'Not found' })
    } catch (e) {
      if (!res.headersSent) send(res, e.status || 400, { error: e.message })
    }
  }
}

module.exports = { createAppRoutes }
