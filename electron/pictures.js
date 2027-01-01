'use strict'

// The own logo and backgrounds of the screensaver, as the Linux kiosk keeps them. Has no dependency on Electron.
const fs = require('fs')
const path = require('path')
const { pathToFileURL } = require('url')
const { retry } = require('../nodeapps/app-data.js')

const MAX_PICTURE_BYTES = 20 * 1024 * 1024

/** The kinds that the screensaver can show, the same as picture_type in app/nodeapps.py; null for anything else. */
function pictureType (data) {
  if (data.subarray(0, 8).equals(Buffer.from('\x89PNG\r\n\x1a\n', 'latin1'))) return 'image/png'
  if (data.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]))) return 'image/jpeg'
  if (data.toString('latin1', 0, 4) === 'RIFF' && data.toString('latin1', 8, 12) === 'WEBP') return 'image/webp'
  return null
}

/**
 * @param {string} folder  of the own pictures. The file "logo" is the own logo, empty for none
 * @param {string} page  app/screensaver.html, which the kiosk shows too
 * @param {string} standardLogo
 */
function createPictures ({ folder, page, standardLogo }) {
  const logoFile = path.join(folder, 'logo')
  let lastStamp = 0

  /** The names of the backgrounds, the oldest first. */
  function backgrounds () {
    try {
      return fs.readdirSync(folder).filter((name) => name.startsWith('background-') && !name.endsWith('.tmp')).sort()
    } catch {
      return []
    }
  }

  const statOrNull = (file) => { try { return fs.statSync(file) } catch { return null } }

  /** 'own', 'none' or 'standard' */
  function logo () {
    const stat = statOrNull(logoFile)
    if (!stat) return 'standard'
    return stat.size ? 'own' : 'none'
  }

  /** In one step, so that a power cut leaves either the old or the new picture. */
  function write (file, data) {
    fs.mkdirSync(folder, { recursive: true })
    try {
      fs.writeFileSync(`${file}.tmp`, data, { flush: true })
      retry(() => fs.renameSync(`${file}.tmp`, file))
    } catch (e) {
      fs.rmSync(`${file}.tmp`, { force: true })
      throw e
    }
  }

  function check (data) {
    if (!pictureType(data)) throw new Error('Only PNG, JPEG and WebP pictures')
  }

  /** Only a name from the list, never a path. */
  function find (name) {
    if (!backgrounds().includes(name)) throw new Error('This picture is not there any more')
    return path.join(folder, name)
  }

  const read = (file) => {
    const data = fs.readFileSync(file)
    return { data, type: pictureType(data) || 'application/octet-stream' }
  }

  return {
    list: () => ({ logo: logo(), backgrounds: backgrounds() }),

    readLogo () {
      if (logo() === 'standard') throw new Error('There is no logo of your own')
      return read(logoFile)
    },
    setLogo (data) {
      check(data)
      write(logoFile, data)
    },
    chooseLogo (choice) {
      if (choice === 'none') write(logoFile, Buffer.alloc(0))
      else fs.rmSync(logoFile, { force: true })
    },

    readBackground: (name) => read(find(name)),
    addBackground (data) {
      check(data)
      lastStamp = Math.max(Date.now() * 1000, lastStamp + 1)
      write(path.join(folder, `background-${lastStamp}`), data)
    },
    removeBackground: (name) => fs.rmSync(find(name)),

    /** The address of the screensaver page. It changes when a picture or the interval does. */
    url (interval) {
      const href = (file) => pathToFileURL(file).href
      const own = logo()
      const query = new URLSearchParams({
        logo: own === 'none' ? '' : href(own === 'own' ? logoFile : standardLogo),
        interval: String(interval)
      })
      for (const name of backgrounds()) query.append('background', href(path.join(folder, name)))
      // A new logo has the name of the old one
      if (own === 'own') query.set('changed', String(Math.round(statOrNull(logoFile)?.mtimeMs || 0)))
      return `${href(page)}?${query}`
    }
  }
}

module.exports = { createPictures, pictureType, MAX_PICTURE_BYTES }
