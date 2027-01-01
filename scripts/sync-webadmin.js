#!/usr/bin/env node
'use strict'

// app/webadmin.py has the page of electron/webadmin/index.html in it, because old installers do not fetch new
// files. This writes it there; with --check it only says whether it is the same.
//   node scripts/sync-webadmin.js [--check] [index.html] [webadmin.py]
const fs = require('fs')
const path = require('path')

const PAGE = path.join(__dirname, '..', 'electron', 'webadmin', 'index.html')
const SERVER = path.join(__dirname, '..', 'app', 'webadmin.py')
const START = /^PAGE_TEMPLATE = r?"""/m

/** Where the page is in the text of webadmin.py, with its quotes */
function find (server) {
  const found = START.exec(server)
  if (!found) throw new Error('webadmin.py has no PAGE_TEMPLATE')
  const from = found.index + found[0].length
  const to = server.indexOf('"""', from)
  if (to < 0) throw new Error('PAGE_TEMPLATE does not end')
  return { start: found.index, from, to, end: to + 3 }
}

/** The text of webadmin.py with this page in it, with the line ends of the file. Nothing else is changed. */
function embed (server, page) {
  // Neither can be written into a raw string
  if (page.includes('"""')) throw new Error('The page must not contain three double quotes')
  if (/[\\"]$/.test(page)) throw new Error('The page must not end with a backslash or a double quote')
  const eol = server.includes('\r\n') ? '\r\n' : '\n'
  const { start, end } = find(server)
  return `${server.slice(0, start)}PAGE_TEMPLATE = r"""${page.replace(/\r\n/g, '\n').replace(/\n/g, eol)}"""${server.slice(end)}`
}

function main (args) {
  const isCheck = args.includes('--check')
  const [page = PAGE, server = SERVER] = args.filter((arg) => arg !== '--check')
  const old = fs.readFileSync(server, 'utf8')
  const text = embed(old, fs.readFileSync(page, 'utf8'))
  if (text === old) return console.log(`${server} has the page already`)
  if (isCheck) {
    console.error(`${server} does not have the page of ${page}. Run: node scripts/sync-webadmin.js`)
    process.exitCode = 1
    return
  }
  fs.writeFileSync(server, text)
  console.log(`${server}: page written`)
}

if (require.main === module) {
  try {
    main(process.argv.slice(2))
  } catch (e) {
    console.error(e.message)
    process.exitCode = 1
  }
}

module.exports = { embed, find }
