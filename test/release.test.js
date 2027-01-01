'use strict'

// scripts/release.js on a copy of this folder in a git repository of its own, with a key made for the test
const { test, describe, before, after } = require('node:test')
const assert = require('node:assert/strict')
const crypto = require('crypto')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { execFileSync } = require('child_process')
const release = require('../scripts/release.js')

const ROOT = path.join(__dirname, '..')
const KEYS = [
  'MCowBQYDK2VwAyEALc9EOjIQdXWMUCeFcvnfhh99q/C8xiMt8TGde83EXL8=',
  'MCowBQYDK2VwAyEADEnmrGjv2Zs7Xo48h2j5NkAeOewAHl4eSWcfqI9JYvI='
]
const DOWNLOADS = 'https://github.com/DHPKE/AVAkiOSC/releases/download/'
const MANIFEST = 'https://github.com/DHPKE/AVAkiOSC/releases/latest/download/avakiosc.json'
const { version } = require('../package.json')
const sha256 = (data) => crypto.createHash('sha256').update(data).digest('hex')

const pair = crypto.generateKeyPairSync('ed25519')
const TEST_KEY = pair.publicKey.export({ type: 'spki', format: 'der' }).toString('base64')

let temp, repo, dist, keyFile, made

const write = (file, content) => {
  fs.mkdirSync(path.dirname(file), { recursive: true })
  fs.writeFileSync(file, content)
}
const git = (...args) => execFileSync('git', ['-C', repo, ...args], { stdio: 'pipe' })
const NAMES = [
  `AVAkiOSC Setup ${version}.exe`, `AVAkiOSC-${version}-arm64-mac.zip`, `AVAkiOSC-${version}-mac.zip`,
  `avakiosc_${version}_amd64.deb`, `avakiosc_${version}_arm64.deb`, `AVAkiOSC-${version}.AppImage`,
  `AVAkiOSC-${version}-arm64.AppImage`, `AVAkiOSC-${version}.dmg`, `AVAkiOSC Setup ${version}.exe.blockmap`, 'builder-debug.yml'
]
const fakeDist = (names) => {
  fs.rmSync(dist, { recursive: true, force: true })
  for (const name of names) write(path.join(dist, name), `package ${name}`)
}
const options = (extra) => ({ root: path.join(repo, 'avakiosc'), dist, key: keyFile, keys: [TEST_KEY], base: DOWNLOADS, log: () => {}, ...extra })

before(() => {
  temp = fs.mkdtempSync(path.join(os.tmpdir(), 'avk-release-'))
  repo = path.join(temp, 'repo')
  dist = path.join(temp, 'dist')
  keyFile = path.join(temp, 'key.pem')
  write(keyFile, pair.privateKey.export({ type: 'pkcs8', format: 'pem' }))
  // In a folder of a larger repository, which has to work too: only files of AVAkiOSC may get into the package
  fs.cpSync(ROOT, path.join(repo, 'avakiosc'), {
    recursive: true,
    filter: (source) => !['node_modules', 'dist', '.git', '__pycache__'].includes(path.basename(source))
  })
  // So that this test does not depend on the version that the picture shows right now (the script refuses a wrong one)
  const picture = path.join(repo, 'avakiosc', 'electron', 'test-picture.html')
  write(picture, fs.readFileSync(picture, 'utf8').replace(/AVAkiOSC [\d.]+</, `AVAkiOSC ${version}<`))
  write(path.join(repo, 'other-program.txt'), 'not ours\n')
  git('init', '-q')
  git('config', 'user.name', 'test')
  git('config', 'user.email', 'test@example.invalid')
  git('add', '-A')
  git('commit', '-q', '-m', 'test')
})

after(() => fs.rmSync(temp, { recursive: true, force: true }))

describe('release: the packages in the folder', () => {
  test('are told apart by their names, spaces become dots', () => {
    fakeDist(NAMES)
    const found = release.pickPackages(dist, version)
    assert.deepEqual(Object.fromEntries(found.filter((p) => p.key).map((p) => [p.key, p.name])), {
      'win-x64': `AVAkiOSC.Setup.${version}.exe`,
      'mac-arm64': `AVAkiOSC-${version}-arm64-mac.zip`,
      'mac-x64': `AVAkiOSC-${version}-mac.zip`,
      'deb-x64': `avakiosc_${version}_amd64.deb`,
      'deb-arm64': `avakiosc_${version}_arm64.deb`,
      'appimage-x64': `AVAkiOSC-${version}.AppImage`,
      'appimage-arm64': `AVAkiOSC-${version}-arm64.AppImage`
    })
    assert.equal(found.length, 8) // and the dmg, which no program downloads
  })

  test('of another version or twice are refused', () => {
    fakeDist(['AVAkiOSC-0.0.1.AppImage'])
    assert.throws(() => release.pickPackages(dist, version), /is not a package of version/)
    fakeDist([`AVAkiOSC Setup ${version}.exe`, `AVAkiOSC.Setup.${version}.exe`])
    assert.throws(() => release.pickPackages(dist, version), /two packages/)
  })
})

describe('release: what it makes', () => {
  before(() => {
    fakeDist(NAMES)
    made = release.makeRelease(options())
  })

  const out = (name) => path.join(dist, 'release', name)
  const envelope = () => JSON.parse(fs.readFileSync(out('avakiosc.json'), 'utf8'))

  test('a manifest that the checking code of the desktop app accepts', () => {
    // A copy of that code which trusts the key of this test
    const copy = path.join(temp, 'core.js')
    write(copy, fs.readFileSync(path.join(ROOT, 'packaging/update/core.js'), 'utf8').replace(KEYS[0], TEST_KEY))
    const core = require(copy)
    const manifest = core.readManifest(fs.readFileSync(out('avakiosc.json')))
    assert.equal(manifest.version, version)
    assert.equal(manifest.notes_url, made.payload.notes_url)
    for (const key of Object.keys(manifest.files)) assert.equal(core.fileFor(manifest, key).sha256, manifest.files[key].sha256, key)
  })

  test('a signed manifest with address, size and sha256 of every file', () => {
    const { payload, signature } = envelope()
    const bytes = Buffer.from(payload, 'base64')
    const key = crypto.createPublicKey({ key: Buffer.from(TEST_KEY, 'base64'), format: 'der', type: 'spki' })
    assert.ok(crypto.verify(null, bytes, key, Buffer.from(signature, 'base64')))
    const manifest = JSON.parse(bytes)
    assert.equal(manifest.app, 'avakiosc')
    assert.equal(manifest.version, version)
    assert.match(manifest.date, /^\d{4}-\d\d-\d\d$/)
    assert.equal(manifest.notes_url, `https://github.com/DHPKE/AVAkiOSC/releases/tag/v${version}`)
    assert.deepEqual(Object.keys(manifest.files).sort(), ['appimage-arm64', 'appimage-x64', 'deb-arm64', 'deb-x64', 'kiosk', 'mac-arm64', 'mac-x64', 'win-x64'])
    for (const file of Object.values(manifest.files)) {
      assert.equal(file.url, `${DOWNLOADS}v${version}/${file.name}`)
      const data = fs.readFileSync(out(file.name))
      assert.equal(file.size, data.length)
      assert.equal(file.sha256, sha256(data))
    }
  })

  test('which another key does not open', () => {
    assert.throws(() => release.verifyManifest(fs.readFileSync(out('avakiosc.json'), 'utf8'), KEYS), /signature/)
  })

  test('SHA256SUMS of the packages and get-avakiosc.sh', () => {
    const lines = fs.readFileSync(out('SHA256SUMS'), 'utf8').trim().split('\n')
    assert.equal(lines.length, 10)
    for (const line of lines) {
      const [hash, name] = line.split('  ')
      assert.equal(hash, sha256(fs.readFileSync(out(name))), name)
    }
  })

  test('get-avakiosc.sh with everything filled in', () => {
    const script = fs.readFileSync(out('get-avakiosc.sh'), 'utf8')
    const { files } = made.payload
    for (const value of [version, files.kiosk.url, files.kiosk.sha256, files['appimage-arm64'].url, files['appimage-arm64'].sha256]) {
      assert.ok(script.includes(value), value)
    }
    assert.doesNotMatch(script, /@[A-Z0-9_]+@/)
    assert.ok(!script.includes('\r'))
  })

  test('a kiosk package with the program and nothing of the build', () => {
    const top = `avakiosc-kiosk-${version}/`
    const files = release.readTar(fs.readFileSync(out(`avakiosc-kiosk-${version}.tar.gz`)))
    const names = [...files.keys()].map((name) => name.slice(top.length))
    assert.ok([...files.keys()].every((name) => name.startsWith(top)))
    assert.equal(files.get(`${top}PACKAGE`).data.toString(), `${version}\n`)
    for (const name of ['scripts/setup-avakiosc.sh', 'scripts/install-rpi4.sh', 'scripts/install-sbc.sh', 'app/avakiosc.py',
      'app/update-tool.py', 'app/network-tool.py', 'video/video-decoder.so', 'electron/webadmin/index.html', 'nodeapps/unzip.js',
      'packaging/systemd/avakiosc.service', 'packaging/systemd/avakiosc-update-resume.service']) assert.ok(names.includes(name), name)
    const unwanted = names.filter((name) => /^(test|build|dist|src|docs|node_modules|resources)\/|^electron\/(?!webadmin\/)|release\.js|sync-webadmin|build-mac|\.sh\.in$|package(-lock)?\.json$|electron-builder/.test(name))
    assert.deepEqual(unwanted, [])
    assert.ok(files.get(`${top}video/video-decoder.so`).data.equals(fs.readFileSync(path.join(ROOT, 'video/video-decoder.so'))))
  })

  test('commands that make one draft with every file, publish it, and only then touch main', () => {
    const lines = made.commands.split('\n').filter((line) => !line.startsWith('#'))
    const commit = git('rev-parse', 'HEAD').toString().trim()
    const at = (pattern) => lines.findIndex((line) => pattern.test(line))
    const create = lines[at(/^gh release create /)]
    assert.match(create, new RegExp(`create v${version.replace(/\./g, '\\.')} .*--draft --target ${commit} `))
    for (const name of [...Object.values(made.payload.files).map((f) => f.name), 'get-avakiosc.sh', 'SHA256SUMS', 'avakiosc.json']) {
      assert.ok(create.includes(`/${name}"`), name)
    }
    assert.ok(at(/^gh release create/) < at(/--draft=false --latest$/) && at(/--draft=false/) < at(/^git push/))
    assert.equal(lines.at(-1), `git push origin ${commit}:main`)
    for (const line of lines.filter((l) => /^gh release/.test(l))) assert.match(line, /--repo DHPKE\/AVAkiOSC( |$)/)
  })

  test('notes that say how to get it, and where macOS stays without a package', () => {
    const notes = () => fs.readFileSync(out('notes.md'), 'utf8')
    assert.match(notes(), /releases\/latest\/download\/get-avakiosc\.sh/)
    assert.doesNotMatch(notes(), /macOS/)
    fakeDist(NAMES.filter((name) => !name.includes('mac')))
    release.makeRelease(options())
    assert.match(notes(), /macOS.*0\.2\.4/)
    fakeDist(NAMES)
    made = release.makeRelease(options())
  })
})

describe('release: refuses', () => {
  test('changes that are not committed', () => {
    fakeDist(NAMES)
    const stray = path.join(repo, 'avakiosc', 'app', 'stray.py')
    write(stray, 'x = 1\n')
    try { assert.throws(() => release.makeRelease(options()), /Commit first/) } finally { fs.rmSync(stray) }
  })

  test('a version that is not the same everywhere', () => {
    fakeDist(NAMES)
    const picture = path.join(repo, 'avakiosc', 'electron', 'test-picture.html')
    const text = fs.readFileSync(picture, 'utf8')
    write(picture, text.replace(/AVAkiOSC [\d.]+</, 'AVAkiOSC 0.0.1<'))
    git('commit', '-q', '-a', '-m', 'wrong version')
    try {
      assert.throws(() => release.makeRelease(options()), /test-picture\.html says 0\.0\.1/)
    } finally {
      write(picture, text)
      git('commit', '-q', '-a', '-m', 'right version')
    }
  })

  test('a key that the code does not trust', () => {
    fakeDist(NAMES)
    assert.throws(() => release.makeRelease(options({ keys: KEYS })), /right key file/)
  })

  test('a folder without the arm64 AppImage', () => {
    fakeDist([`avakiosc_${version}_amd64.deb`])
    assert.throws(() => release.makeRelease(options()), /arm64 AppImage/)
  })

  test('a key file that is none, without showing it', () => {
    const file = path.join(temp, 'not-a-key')
    write(file, 'SECRETCONTENT')
    assert.throws(() => release.readPrivateKey(file), (err) => !err.message.includes('SECRET'))
  })
})

describe('release: the keys and the address in the code', () => {
  const read = (file) => fs.readFileSync(path.join(ROOT, file), 'utf8')
  const keysIn = (text) => [...new Set(text.match(/MCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=/g))].sort()

  test('are those of the contract, in the desktop app and in the kiosk', () => {
    const { keys, base } = release.codeConstants(ROOT)
    assert.deepEqual(keys, [...KEYS].sort())
    assert.equal(base, DOWNLOADS)
  })

  for (const [file, name] of [['packaging/update/core.js', 'ADDRESS'], ['app/update-tool.py', 'MANIFEST_URL']]) {
    test(`${file}: no other key, and the address of the manifest`, () => {
      const text = read(file)
      assert.deepEqual(keysIn(text), [...KEYS].sort())
      assert.ok(text.split('\n').some((line) => line.replace('const ', '') === `${name} = '${MANIFEST}'`))
    })
  }
})
