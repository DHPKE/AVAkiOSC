#!/usr/bin/env bash
# Makes the macOS packages (zip, arm64 and x64) on Linux, without a Mac, with an ad-hoc signature.
# Usage: build-mac-on-linux.sh OUTDIR
# Needs: Node.js with npm, curl, python3 and the internet. Works in AVK_MAC_WORK (default ~/avk-mac-build).
# electron-builder on Linux cannot sign, and its zip target would pack before the signature: so it only
# builds the folder, rcodesign (project apple-codesign) signs it, and python packs it with the symlinks.
set -euo pipefail

RC_VERSION=0.29.0
RC_NAME="apple-codesign-${RC_VERSION}-x86_64-unknown-linux-musl"
RC_URL="https://github.com/indygreg/apple-platform-rs/releases/download/apple-codesign%2F${RC_VERSION}/${RC_NAME}.tar.gz"
RC_SHA256=dbe85cedd8ee4217b64e9a0e4c2aef92ab8bcaaa41f20bde99781ff02e600002

[ $# -eq 1 ] || { echo "Usage: $0 OUTDIR" >&2; exit 2; }
[ "$(uname -s)-$(uname -m)" = Linux-x86_64 ] || { echo "This script runs on x86_64 Linux" >&2; exit 1; }
mkdir -p "$1"; OUT="$(cd "$1" && pwd)"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${AVK_MAC_WORK:-$HOME/avk-mac-build}"
mkdir -p "$WORK"

RC="$WORK/$RC_NAME/rcodesign"
if [ ! -x "$RC" ]; then
  curl -fsSL -o "$WORK/rcodesign.tar.gz" "$RC_URL"
  echo "$RC_SHA256  $WORK/rcodesign.tar.gz" | sha256sum -c - >/dev/null || { echo "rcodesign: wrong sha256" >&2; exit 1; }
  tar -xzf "$WORK/rcodesign.tar.gz" -C "$WORK"
fi

rm -rf "$WORK/src"; mkdir -p "$WORK/src"
tar -C "$SRC" --exclude=./node_modules --exclude=./dist --exclude=./.git -cf - . | tar -C "$WORK/src" -xf -
# A checkout on a Windows drive shows every file as 777: the package gets the usual permissions
chmod -R u=rwX,go=rX "$WORK/src"
cd "$WORK/src"
npm ci --no-audit --no-fund
npx electron-builder --mac dir --arm64 --x64 --publish never

cat > "$WORK/mac.py" <<'PY'
import hashlib, os, plistlib, shutil, stat, struct, subprocess, sys, zipfile
CPU = {0x01000007: 'x86_64', 0x0100000c: 'arm64'}

def macho(path):
    """The architectures of a Mach-O file, or None for any other file."""
    with open(path, 'rb') as f:
        head = f.read(4096)
    if head[:4] == b'\xcf\xfa\xed\xfe':
        return [CPU.get(struct.unpack('<I', head[4:8])[0], '?')]
    if head[:4] == b'\xca\xfe\xba\xbe':  # universal (Java class files start alike)
        n = struct.unpack('>I', head[4:8])[0]
        if n < 20:
            return [CPU.get(struct.unpack('>I', head[8 + 20 * i:12 + 20 * i])[0], '?') for i in range(n)]
    return None

def walk(top):
    for root, dirs, files in os.walk(top):
        for name in sorted(dirs + files):
            yield os.path.join(root, name)

def pack(app, target):
    base = os.path.dirname(app)
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path in [app, *walk(app)]:
            st = os.lstat(path)
            name = os.path.relpath(path, base) + ('/' if stat.S_ISDIR(st.st_mode) else '')
            info = zipfile.ZipInfo.from_file(path, name) if not stat.S_ISLNK(st.st_mode) else zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = st.st_mode << 16
            if stat.S_ISLNK(st.st_mode):
                z.writestr(info, os.readlink(path))
            elif stat.S_ISDIR(st.st_mode):
                z.writestr(info, b'')
            else:
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(path, 'rb') as f, z.open(info, 'w') as out:
                    shutil.copyfileobj(f, out)

def unpack(source, folder):
    links = []
    with zipfile.ZipFile(source) as z:
        for info in z.infolist():
            path = os.path.join(folder, info.filename)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                links.append((z.read(info).decode(), path))
                continue
            z.extract(info, folder)
            os.chmod(path, stat.S_IMODE(mode))
    for target, path in links:
        os.symlink(target, path)

def sha(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()

def seals(app):
    """What the signatures seal must still be the files in the package."""
    problems, count = [], 0
    for path in walk(app):
        if not path.endswith('/_CodeSignature/CodeResources'):
            continue
        base = os.path.dirname(os.path.dirname(path))
        with open(path, 'rb') as f:
            listed = plistlib.load(f)['files2']
        for name, seal in listed.items():
            digest = seal.get('hash2') if isinstance(seal, dict) else seal
            if digest is None:  # a nested program (its own signature) or a link
                continue
            count += 1
            file = os.path.join(base, name)
            if not os.path.isfile(file) or sha(file) != digest.hex():
                problems.append(f'seal broken: {os.path.relpath(file, app)}')
    print(f'  {count} sealed files checked')
    return problems

def check(app, arch, version, rcodesign):
    problems = []
    with open(f'{app}/Contents/Info.plist', 'rb') as f:
        plist = plistlib.load(f)
    for key in ('CFBundleIdentifier', 'CFBundleShortVersionString', 'CFBundleVersion', 'LSMinimumSystemVersion', 'CFBundleExecutable'):
        print(f'  {key}: {plist.get(key)}')
    if plist.get('CFBundleIdentifier') != 'com.dhpke.avakiosc': problems.append('wrong bundle id')
    if plist.get('CFBundleShortVersionString') != version: problems.append('wrong version')
    links = binaries = 0
    for path in walk(app):
        st = os.lstat(path)
        rel = os.path.relpath(path, app)
        if stat.S_ISLNK(st.st_mode):
            links += 1
            if os.readlink(path).startswith('/') or not os.path.exists(path): problems.append(f'broken link {rel}')
            continue
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o022 or mode & 0o444 != 0o444: problems.append(f'permissions {mode:o} {rel}')
        if not stat.S_ISREG(st.st_mode): continue
        archs = macho(path)
        if archs is None: continue
        binaries += 1
        if arch not in archs: problems.append(f'{rel} is for {archs}, not {arch}')
        if not mode & 0o111 and not rel.endswith(('.dylib', '.node', '.so')): problems.append(f'not executable: {rel}')
        info = subprocess.run([rcodesign, 'print-signature-info', path], capture_output=True, text=True)
        text = info.stdout
        if info.returncode or 'code_directory' not in text:
            problems.append(f'no signature: {rel}')
            continue
        flags = sorted({l.strip() for l in text.splitlines() if 'CodeSignatureFlags' in l or l.strip().startswith('flags:')})
        signer = 'certificate' if 'cms:' in text and 'certificates:' in text else 'ad-hoc'
        entitled = 'entitlements' in text
        print(f'  {",".join(archs):7} {mode:o} {signer}{" entitlements" if entitled else ""} {" ".join(flags)} {rel}')
        bundle = os.path.dirname(os.path.dirname(path))
        if path.endswith('/Contents/MacOS/' + os.path.basename(path)):  # the program of a bundle seals these two
            for slot, sealed in (('Info (1)', 'Info.plist'), ('Resources (3)', '_CodeSignature/CodeResources')):
                if os.path.exists(f'{bundle}/{sealed}') and f'{slot}: {sha(f"{bundle}/{sealed}")}' not in text:
                    problems.append(f'{rel} does not seal {sealed}')
        if not rel.startswith('Contents/Resources/node/') and 'RUNTIME' in text:
            problems.append(f'hardened runtime without entitlements for the JIT: {rel}')
    if not links: problems.append('no symlinks: the frameworks are broken')
    for framework in os.listdir(f'{app}/Contents/Frameworks'):
        if framework.endswith('.framework') and not os.path.islink(f'{app}/Contents/Frameworks/{framework}/Versions/Current'):
            problems.append(f'{framework}: Versions/Current is not a link')
    print(f'  {links} symlinks, {binaries} Mach-O files')
    return problems + seals(app)

if __name__ == '__main__':
    src, out, rcodesign = sys.argv[1:]
    import json
    with open(f'{src}/package.json') as f:
        version = json.load(f)['version']
    failed = False
    for folder, arch, suffix in (('mac-arm64', 'arm64', '-arm64-mac'), ('mac', 'x86_64', '-mac')):
        app = f'{src}/dist/{folder}/AVAkiOSC.app'
        node = f'{app}/Contents/Resources/node/bin/node'
        before = sha(node)
        # The included Node.js keeps the signature of the Node.js project, with its hardened runtime and entitlements
        subprocess.run([rcodesign, 'sign', '--exclude', 'Contents/Resources/node/bin/node', app], check=True, capture_output=True)
        if sha(node) != before:
            sys.exit(f'{arch}: signing changed the included node')
        print(f'{arch}: signed, the included node is unchanged')
        target = f'{out}/AVAkiOSC-{version}{suffix}.zip'
        pack(app, target)
        copy = f'{src}/dist/unpacked-{folder}'
        shutil.rmtree(copy, ignore_errors=True)
        unpack(target, copy)  # what is checked is what gets published
        problems = check(f'{copy}/AVAkiOSC.app', arch, version, rcodesign)
        for p in problems:
            print(f'  PROBLEM: {p}')
        if problems:
            os.remove(target)
            failed = True
        else:
            print(f'made {target} ({os.path.getsize(target)} bytes)')
    sys.exit(1 if failed else 0)
PY
python3 -I "$WORK/mac.py" "$WORK/src" "$OUT" "$RC"
