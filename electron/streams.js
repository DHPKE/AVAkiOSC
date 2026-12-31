'use strict'

// HLS and WebRTC (WHEP) streams. The kiosk shows them in player/player.html, everywhere where it takes an address.
const path = require('path')
const { pathToFileURL } = require('url')

const PLAYER = pathToFileURL(path.join(__dirname, '..', 'player', 'player.html')).href
// The same as STREAM in app/avakiosc.py. The schemes are for addresses that do not show that they are a stream
const STREAM = /^(?:(?:hls|whep)s?:\/\/|https?:\/\/[^/?#]+\/(?:[^?#]*\.m3u8|(?:[^?#]*\/)?whep)\/?(?:[?#]|$))/i

const isStream = (url) => STREAM.test(url || '')

/** The page that the browser has to load for an address. */
const pageOf = (url) => isStream(url) ? `${PLAYER}?${encodeURIComponent(url)}` : url

/** For the log. */
const hideLogin = (text) => String(text).replace(/(:\/\/)[^/?#\s]*@/g, '$1…@')

const ALLOWED = {
  'Access-Control-Allow-Origin': ['*'],
  'Access-Control-Allow-Methods': ['GET, POST, DELETE, OPTIONS'],
  'Access-Control-Allow-Headers': ['Authorization, Content-Type, Range'],
  'Access-Control-Expose-Headers': ['*']
}

/** Many cameras and servers do not say that other pages may read their streams. The player may, and only the player. */
function allowPlayer ({ webRequest }, isOn) {
  if (!isOn) return webRequest.onHeadersReceived(null)
  webRequest.onHeadersReceived({ urls: ['http://*/*', 'https://*/*'] }, ({ method, statusCode, responseHeaders, webContents }, callback) => {
    if (!webContents || webContents.isDestroyed() || !webContents.getURL().startsWith(PLAYER)) return callback({})
    const others = Object.entries(responseHeaders || {}).filter(([name]) => !/^access-control-/i.test(name))
    const isRefused = method === 'OPTIONS' && (statusCode < 200 || statusCode > 299)
    callback({ responseHeaders: { ...Object.fromEntries(others), ...ALLOWED }, ...(isRefused && { statusLine: 'HTTP/1.1 204 No Content' }) })
  })
}

module.exports = { PLAYER, isStream, pageOf, hideLogin, allowPlayer }
