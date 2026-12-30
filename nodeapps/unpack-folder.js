'use strict'

// Unpacks the folders that the web admin packs (packFolder there). The tar of Windows refuses file names with characters
// that are not in the code page of the computer.
const fs = require('fs')
const path = require('path')

const BLOCK = 512
const CHUNK = 1024 * 1024

const readText = (block, start, length) => block.toString('utf8', start, start + length).replace(/\0[^]*$/, '')

function readBlock (fd, position) {
  const block = Buffer.alloc(BLOCK)
  fs.readSync(fd, block, 0, BLOCK, position)
  return block
}

function withFile (file, flags, action) {
  const fd = fs.openSync(file, flags)
  try { return action(fd) } finally { fs.closeSync(fd) }
}

function isPackedFolder (file) {
  const block = withFile(file, 'r', (fd) => readBlock(fd, 0))
  return readText(block, 257, 6) === 'ustar' && readText(block, 265, 32) === 'avakiosc'
}

function unpackFolder (file, folder) {
  const base = path.resolve(folder)
  const { size: end } = fs.statSync(file)
  withFile(file, 'r', (fd) => {
    let longName = ''
    for (let position = 0; position < end;) {
      const block = readBlock(fd, position)
      const name = longName || readText(block, 0, 100)
      if (!name) return // the end
      const size = parseInt(readText(block, 124, 12), 8)
      position += BLOCK
      if (position + size > end) throw new Error('The upload is not complete')
      if (readText(block, 156, 1) === 'x') {
        const record = Buffer.alloc(size)
        fs.readSync(fd, record, 0, size, position)
        longName = (/^\d+ path=([^]*)\n$/.exec(record.toString('utf8')) || [])[1]
        if (!longName) throw new Error('The packed folder is damaged')
      } else {
        longName = ''
        const target = path.resolve(base, name)
        if (!target.startsWith(base + path.sep)) throw new Error(`Unsafe path in the folder: ${name}`)
        if (process.platform === 'win32' && /[<>:"|?*\\]/.test(name)) throw new Error(`Windows cannot store a file with this name: ${name}`)
        fs.mkdirSync(path.dirname(target), { recursive: true })
        copyPart(fd, position, size, target)
      }
      position += Math.ceil(size / BLOCK) * BLOCK
    }
  })
}

function copyPart (fd, position, size, target) {
  withFile(target, 'w', (output) => {
    const chunk = Buffer.alloc(Math.min(CHUNK, size))
    for (let done = 0; done < size;) {
      const length = fs.readSync(fd, chunk, 0, Math.min(chunk.length, size - done), position + done)
      if (!length) throw new Error('The upload is not complete')
      fs.writeSync(output, chunk, 0, length)
      done += length
    }
  })
}

module.exports = { isPackedFolder, unpackFolder }
