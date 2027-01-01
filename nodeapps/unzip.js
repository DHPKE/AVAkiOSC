'use strict'

// Reads zip files without any module, so that it works before npm has run.
const fs = require('fs')
const path = require('path')
const { crc32, inflateRawSync } = require('zlib')

const MAX_UNPACKED = 4 * 1024 ** 3
const END_OF_DIRECTORY = Buffer.from([0x50, 0x4b, 0x05, 0x06])

/** The files in a zip: [{ name, size, read() }]. read() throws an error for a damaged file. */
function readZip (file) {
  const zip = fs.readFileSync(file)
  const label = 'The file' // it has a temporary name here
  const end = zip.lastIndexOf(END_OF_DIRECTORY)
  if (end < 0) throw new Error(`${label} is not a zip file`)

  const entries = []
  let entry = zip.readUInt32LE(end + 16)
  if (entry === 0xffffffff) throw new Error(`${label} is too large for a zip, use a .tgz`)
  for (let remaining = zip.readUInt16LE(end + 10); remaining > 0; remaining--) {
    const nameLength = zip.readUInt16LE(entry + 28)
    // Windows PowerShell 5 writes backslashes
    const name = zip.toString('utf8', entry + 46, entry + 46 + nameLength).replace(/\\/g, '/')
    const isDeflated = zip.readUInt16LE(entry + 10) === 8
    const header = zip.readUInt32LE(entry + 42)
    const start = header + 30 + zip.readUInt16LE(header + 26) + zip.readUInt16LE(header + 28)
    const data = zip.subarray(start, start + zip.readUInt32LE(entry + 20))
    const checksum = zip.readUInt32LE(entry + 16)
    const size = zip.readUInt32LE(entry + 24)
    const read = () => {
      const content = isDeflated ? inflate(data, size, name) : data
      if (content.length !== size || (crc32 && crc32(content) !== checksum)) throw new Error(`${name} is damaged in the file`)
      return content
    }
    entries.push({ name, size, read })
    entry += 46 + nameLength + zip.readUInt16LE(entry + 30) + zip.readUInt16LE(entry + 32)
  }
  return entries
}

/** Never unpacks more than the zip has declared, because a small file can grow to fill the memory. */
function inflate (data, size, name) {
  try {
    return inflateRawSync(data, { maxOutputLength: Math.max(size, 1) }) // 0 is not allowed
  } catch (e) {
    throw new Error(`Cannot unpack ${name}: ${e.code === 'ERR_BUFFER_TOO_LARGE' ? 'it is larger than the zip says' : e.message}`)
  }
}

/** Unpacks a zip. Refuses files that would end up outside the folder. */
function unzip (file, folder) {
  const base = path.resolve(folder)
  const entries = readZip(file)
  if (entries.reduce((sum, { size }) => sum + size, 0) > MAX_UNPACKED) throw new Error(`${path.basename(file)} is larger than 4 GB when it is unpacked`)
  for (const { name, read } of entries) {
    const target = path.resolve(base, name)
    if (target !== base && !target.startsWith(base + path.sep)) throw new Error(`Unsafe path in archive: ${name}`)
    if (name.endsWith('/')) {
      fs.mkdirSync(target, { recursive: true })
    } else {
      fs.mkdirSync(path.dirname(target), { recursive: true })
      fs.writeFileSync(target, read())
    }
  }
}

module.exports = { readZip, unzip }
