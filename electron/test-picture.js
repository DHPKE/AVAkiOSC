'use strict'

// Puts the name and the IP addresses into test-picture.html. app/avakiosc.py does the same with its copy of that file.
const fs = require('fs')
const path = require('path')

const TEMPLATE = path.join(__dirname, 'test-picture.html')

const escape = (text) => String(text).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]))

/** The page as an address, which needs neither a file nor a server. */
function testPictureUrl (name, addresses, template = fs.readFileSync(TEMPLATE, 'utf8')) {
  const rows = (addresses.length ? addresses : ['No network']).map((ip) => `<div class="ip">${escape(ip)}</div>`).join('')
  // Functions, because a name may contain $&
  const page = template.replace('__ADDRESSES__', () => rows).replace('__NAME__', () => escape(name))
  return 'data:text/html;charset=utf-8,' + encodeURIComponent(page)
}

module.exports = { testPictureUrl }
