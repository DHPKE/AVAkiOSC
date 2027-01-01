'use strict'

// The IP settings of a Linux computer with NetworkManager. Has no dependency on Electron.
const { execFileSync, execFile } = require('child_process')
const { isIPv4 } = require('net')

// nmcli answers in the language of the computer
const env = { ...process.env, LC_ALL: 'C' }

/** Whether the settings can be changed here at all. */
function hasNetworkManager () {
  if (process.platform !== 'linux') return false
  try {
    return execFileSync('nmcli', ['-t', '-f', 'RUNNING', 'general'], { env, encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'] }).trim() === 'running'
  } catch {
    return false
  }
}

// Split a nmcli terse line on unescaped ':' (values with ':' are escaped as '\:')
function parseTerseFields (line) {
  const fields = []
  let cur = ''
  for (let i = 0; i < line.length; i++) {
    if (line[i] === '\\' && i + 1 < line.length && line[i + 1] === ':') {
      cur += ':'
      i++
    } else if (line[i] === ':') {
      fields.push(cur)
      cur = ''
    } else {
      cur += line[i]
    }
  }
  fields.push(cur)
  return fields
}

function getNetworkInterfaces () {
  if (process.platform !== 'linux') return []
  try {
    const out = execFileSync('nmcli', ['-t', '-f', 'NAME,DEVICE,STATE', 'con', 'show', '--active'],
      { env, encoding: 'utf8', timeout: 5000 })
    const result = []
    for (const line of out.trim().split('\n')) {
      if (!line) continue
      const fields = parseTerseFields(line)
      if (fields.length < 3) continue
      const [name, device, state] = fields
      if (!device || device === '--') continue
      if (!state.includes('activated')) continue
      if (device === 'lo' || device.startsWith('virbr') || device.startsWith('docker') || device.startsWith('br-')) continue
      try {
        const detail = execFileSync('nmcli',
          ['-t', '-f', 'IP4.ADDRESS,IP4.GATEWAY,IP4.DNS,ipv4.method', 'con', 'show', name],
          { env, encoding: 'utf8', timeout: 5000 })
        const ipMatch     = detail.match(/^IP4\.ADDRESS\[1\]:(.+)$/m)
        const gwMatch     = detail.match(/^IP4\.GATEWAY:(.+)$/m)
        const dnsMatch    = detail.match(/^IP4\.DNS\[1\]:(.+)$/m)
        const methodMatch = detail.match(/^ipv4\.method:(.+)$/m)
        const address = ipMatch ? ipMatch[1].trim() : ''
        const slashIdx = address.lastIndexOf('/')
        const ip     = slashIdx >= 0 ? address.slice(0, slashIdx) : address
        const prefix = slashIdx >= 0 ? address.slice(slashIdx + 1) : '24'
        const method = methodMatch ? methodMatch[1].trim() : 'auto'
        result.push({
          connection: name,
          device,
          mode:    method === 'manual' ? 'manual' : 'auto',
          address: ip     || '',
          prefix:  prefix || '24',
          gateway: gwMatch  ? gwMatch[1].trim().replace(/^--$/, '')  : '',
          dns:     dnsMatch ? dnsMatch[1].trim().replace(/^--$/, '')  : ''
        })
      } catch { /* skip */ }
    }
    return result
  } catch {
    return []
  }
}

/** Returns the arguments for nmcli. */
function checkNetwork ({ connection, mode, address, prefix, gateway, dns }) {
  if (!connection || typeof connection !== 'string') throw new Error('connection required')
  if (connection.startsWith('-')) throw new Error('connection must not start with -') // nmcli would take it for an option
  if (mode === 'auto') return ['ipv4.method', 'auto', 'ipv4.addresses', '', 'ipv4.gateway', '', 'ipv4.dns', '']
  if (mode !== 'manual') throw new Error('mode must be "auto" or "manual"')
  const addr = (address || '').trim()
  const gw   = (gateway || '').trim()
  const servers = (dns || '').split(/[\s,]+/).filter(Boolean)
  if (!addr) throw new Error('IP address is required for static mode')
  if (!isIPv4(addr)) throw new Error('invalid IP address')
  if (gw && !isIPv4(gw)) throw new Error('invalid gateway address')
  if (!servers.every(isIPv4)) throw new Error('invalid DNS address')
  const bits = parseInt(prefix || '24', 10)
  if (!(bits >= 1 && bits <= 32)) throw new Error('prefix must be 1–32')
  return ['ipv4.method', 'manual', 'ipv4.addresses', `${addr}/${bits}`, 'ipv4.gateway', gw, 'ipv4.dns', servers.join(',')]
}

/** Saves the settings of a connection. Returns what brings it up with them. */
function apply (body) {
  const { connection } = body
  const settings = checkNetwork(body)
  // -n: without the right to do this, sudo must not wait for a password
  execFileSync('sudo', ['-n', 'nmcli', 'con', 'mod', connection, ...settings], { timeout: 10000 })
  return () => {
    execFile('sudo', ['-n', 'nmcli', 'con', 'up', connection], { timeout: 60000 }, (err) => {
      if (err) console.error('[network] nmcli con up failed:', err.message)
      else console.log('[network] applied connection:', connection)
    })
  }
}

module.exports = { hasNetworkManager, list: getNetworkInterfaces, apply, checkNetwork }
