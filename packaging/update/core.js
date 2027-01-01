'use strict'

// What a published update has to be before anything of it is installed. Used by AVAkiOSC itself and by the root
// helper of Linux (resources/update), which has no node_modules and cannot read app.asar: only Node.js itself here.
// Nothing in a setting, an argument or the environment changes the address or the keys.
const crypto = require('crypto')
const fs = require('fs')

const ADDRESS = 'https://github.com/DHPKE/AvaScanPorts/releases/download/updates/avakiosc.json'
const PREFIX = 'https://github.com/DHPKE/AvaScanPorts/releases/download/'
const DOWNLOAD_PAGE = 'https://github.com/DHPKE/AvaScanPorts/releases/tag/updates'
const NOTES_PREFIX = 'https://github.com/DHPKE/AvaScanPorts/'
const PROTOCOL = 'https:'
const KEYS = [
  'MCowBQYDK2VwAyEALc9EOjIQdXWMUCeFcvnfhh99q/C8xiMt8TGde83EXL8=',
  'MCowBQYDK2VwAyEADEnmrGjv2Zs7Xo48h2j5NkAeOewAHl4eSWcfqI9JYvI='
]

const MAX_MANIFEST = 1024 * 1024
const MAX_FILE = 2 * 1024 ** 3
const MANIFEST_TIMEOUT = 20 * 1000
const STALL_TIMEOUT = 60 * 1000 // a large file over a slow network takes as long as it takes, as long as something arrives
const SPARE_SPACE = 100 * 1024 ** 2

const OFFLINE = 'github.com cannot be reached. Is this device connected to the internet?'
const NOTHING = 'No updates are published at the moment. Try again later'
const BROKEN = 'The information about the update is not valid. Nothing was changed' // the words of the kiosk (app/update-tool.py)

/** A sentence that a person can read. */
class UpdateError extends Error {}

function parseVersion (text) {
  const match = typeof text === 'string' && /^(\d{1,6})\.(\d{1,6})\.(\d{1,6})$/.exec(text)
  return match ? match.slice(1).map(Number) : null
}

function isNewer (version, than) {
  const a = parseVersion(version)
  const b = parseVersion(than)
  if (!a || !b) return false
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] > b[i]
  return false
}

/** Follows redirects itself, so that none of them leaves https. */
async function request (address, signal) {
  let url = new URL(address)
  for (let hop = 0; hop < 6; hop++) {
    if (url.protocol !== PROTOCOL) throw new UpdateError('The download leads to an address that is not safe. Nothing was installed')
    const response = await fetch(url, { redirect: 'manual', signal, headers: { 'User-Agent': 'AVAkiOSC', 'Cache-Control': 'no-cache' } })
    if (![301, 302, 303, 307, 308].includes(response.status)) return response
    await response.body?.cancel()
    url = new URL(response.headers.get('location'), url)
  }
  throw new UpdateError(OFFLINE)
}

/** The payload of the signed envelope, if one of the keys signed exactly these bytes. */
function readManifest (bytes) {
  let payload, signature
  try {
    const envelope = JSON.parse(bytes.toString('utf8'))
    payload = Buffer.from(envelope.payload, 'base64')
    signature = Buffer.from(envelope.signature, 'base64')
  } catch {
    throw new UpdateError(BROKEN)
  }
  const isSigned = KEYS.some((key) => crypto.verify(null, payload, crypto.createPublicKey({ key: Buffer.from(key, 'base64'), format: 'der', type: 'spki' }), signature))
  if (!isSigned) throw new UpdateError('The signature of the update is wrong. Nothing was changed')
  let manifest
  try { manifest = JSON.parse(payload.toString('utf8')) } catch { throw new UpdateError(BROKEN) }
  if (manifest?.app !== 'avakiosc' || !parseVersion(manifest.version) || typeof manifest.files !== 'object' || !manifest.files) throw new UpdateError(BROKEN)
  const notes = typeof manifest.notes_url === 'string' && manifest.notes_url.startsWith(NOTES_PREFIX) ? manifest.notes_url : null
  return { ...manifest, notes_url: notes }
}

async function fetchManifest (timeout = MANIFEST_TIMEOUT) {
  const chunks = []
  try {
    const response = await request(ADDRESS, AbortSignal.timeout(timeout))
    if (response.status === 404) throw new UpdateError(NOTHING)
    if (!response.ok) throw new UpdateError(`github.com answers with an error (${response.status}). Try again later`)
    let length = 0
    for await (const chunk of response.body) {
      length += chunk.length
      if (length > MAX_MANIFEST) throw new UpdateError(BROKEN)
      chunks.push(chunk)
    }
  } catch (e) {
    throw e instanceof UpdateError ? e : new UpdateError(OFFLINE)
  }
  return readManifest(Buffer.concat(chunks))
}

/** The file of the manifest for this kind of device, checked, or null if there is none. */
function fileFor (manifest, key) {
  if (!Object.hasOwn(manifest.files, key)) return null
  const { url, size, sha256 } = manifest.files[key] || {}
  let address = ''
  try { address = new URL(url).href } catch { /* refused below */ }
  if (!address.startsWith(PREFIX) || !Number.isSafeInteger(size) || size <= 0 || size > MAX_FILE || !/^[0-9a-f]{64}$/i.test(sha256)) {
    throw new UpdateError(BROKEN)
  }
  return { url: address, size, sha256: sha256.toLowerCase() }
}

function needSpace (folder, bytes) {
  const { bavail, bsize } = fs.statfsSync(folder)
  const needed = bytes + SPARE_SPACE
  if (bavail * bsize < needed) throw new UpdateError(`Not enough free space. ${Math.ceil(needed / 1024 ** 2)} MB are needed`)
}

/** Writes the file to target, which is only left there if size and checksum are right. */
async function download (file, target, onProgress = () => {}, stall = STALL_TIMEOUT) {
  const abort = new AbortController()
  let timer = null
  const wait = () => {
    clearTimeout(timer)
    timer = setTimeout(() => abort.abort(), stall)
  }
  const hash = crypto.createHash('sha256')
  let length = 0
  let handle = null
  let isWriting = false
  try {
    fs.rmSync(target, { force: true })
    isWriting = true
    handle = fs.openSync(target, 'wx', 0o644) // never through a link that somebody put there
    isWriting = false
    wait()
    const response = await request(file.url, abort.signal)
    if (!response.ok) throw new UpdateError(`The download failed: github.com answers with ${response.status}`)
    for await (const chunk of response.body) {
      wait()
      length += chunk.length
      if (length > file.size) break
      hash.update(chunk)
      isWriting = true
      for (let at = 0; at < chunk.length;) at += fs.writeSync(handle, chunk, at)
      isWriting = false
      onProgress(Math.floor(length / file.size * 100))
    }
    if (length !== file.size || hash.digest('hex') !== file.sha256) throw new UpdateError('The download is not the file that was published. Nothing was changed')
    isWriting = true
    fs.fsyncSync(handle)
  } catch (e) {
    if (handle !== null) fs.closeSync(handle)
    handle = null
    fs.rmSync(target, { force: true })
    if (e instanceof UpdateError) throw e
    throw new UpdateError(isWriting ? `The download cannot be saved: ${e.message}` : 'The download broke off. Try again')
  } finally {
    clearTimeout(timer)
    if (handle !== null) fs.closeSync(handle)
  }
}

module.exports = { ADDRESS, DOWNLOAD_PAGE, UpdateError, isNewer, parseVersion, readManifest, fetchManifest, fileFor, needSpace, download }
