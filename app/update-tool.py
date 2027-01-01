#!/usr/bin/python3 -I
"""Updates of the Linux kiosk. setup-avakiosc.sh installs this as /usr/local/sbin/avakiosc-update, owned by root.

  check               asks for the newest version and prints what its signed manifest says (any user)
  status              how far an update is (any user)
  start               starts an update on its own and returns (root; the web admin may do this through sudo)
  run                 does the update; after a power cut it finishes or takes back the one that was cut off (root)
  resume              at the start of the device: finishes an update that was cut off, and nothing else (root)
  run-resume          what "resume" starts on its own; never installs anything that was not under way (root)
  fetch DIR           unpacks the newest kiosk package into DIR and prints its folder (root, for setup-avakiosc.sh)
  fetch-file KEY FILE downloads one file of the manifest, checked (any user, for install-rpi4.sh)

It trusts nothing that the kiosk user can change, and neither the address nor the key can be given from outside.
"""
import base64
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

MANIFEST_URL = 'https://github.com/DHPKE/AvaScanPorts/releases/download/updates/avakiosc.json'
URL_PREFIX = 'https://github.com/DHPKE/AvaScanPorts/releases/download/'
PUBLIC_KEYS = ('MCowBQYDK2VwAyEALc9EOjIQdXWMUCeFcvnfhh99q/C8xiMt8TGde83EXL8=',
               'MCowBQYDK2VwAyEADEnmrGjv2Zs7Xo48h2j5NkAeOewAHl4eSWcfqI9JYvI=')

STATE_DIR = '/var/lib/avakiosc-install'     # the install record of setup-avakiosc.sh; never created here
WORK_DIR = STATE_DIR + '/update'
PACKAGE = STATE_DIR + '/package.tar.gz'     # of the version that runs: the way back
RUN_DIR = '/run/avakiosc-update'
CONFIG_FILE = '/etc/avakiosc/config.yaml'
UNIT = 'avakiosc-update'
SERVICES = ('avakiosc.service', 'avakiosc-webadmin.service')

MAX_MANIFEST = 1024 * 1024
MAX_FILE = 1024 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024
FREE_EXTRA = 100 * 1024 * 1024
KEPT_EXTRA = 5 * 1024 * 1024    # for the way back: a full disk must not keep the kiosk on the broken version
NETWORK_SECONDS = 30           # for one step of a connection
CHECK_SECONDS = 17             # the web admin waits 20
DOWNLOAD_SECONDS = 2 * 3600
SETUP_SECONDS = 30 * 60
UNIT_SECONDS = 4 * 3600         # download, both installations and both health checks: then it hangs
ANSWER_SECONDS = 5              # for the whole answer of the web admin or the browser
HEALTH_SECONDS = 120
STABLE_SECONDS = 35            # longer than WatchdogSec of avakiosc.service: a hang shows in that time
POLL_SECONDS = 2
TRIES_NEW = 2                  # after so many starts that did not finish it, the old version comes back
TRIES_ALL = 5

NOTHING_PUBLISHED = 'No updates are published at the moment. Try again later'
NOT_REACHABLE = 'github.com cannot be reached. Is this device connected to the internet?'
BAD_MANIFEST = 'The information about the update is not valid. Nothing was changed'
BROKEN_DOWNLOAD = 'The download broke off. Try again'
WRONG_DOWNLOAD = 'The download is not the file that was published. Nothing was changed'
BAD_PACKAGE = 'The package of the update is not as expected. Nothing was changed'
NO_RECORD = 'This kiosk was installed without an install record: update it with get-avakiosc.sh --update'
RUNNING = 'An update is already running'
BUSY = ('checking', 'downloading', 'installing')


class Failed(Exception):
    """A sentence for the person who pressed the button"""


def log(text):
    print(text, file=sys.stderr, flush=True)


def version_tuple(text):
    if not isinstance(text, str) or not re.fullmatch(r'\d{1,6}\.\d{1,6}\.\d{1,6}', text, re.ASCII):
        return None
    return tuple(int(part) for part in text.split('.'))


# ── Files ─────────────────────────────────────────────────────────────────────
def sync_folder(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value, mode=0o600):
    """In one step, and on the disk when this returns"""
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.new-')
    try:
        with open(fd, 'w') as f:
            os.fchmod(f.fileno(), mode)
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_folder(folder)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def read_json(path):
    try:
        with open(path) as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.lexists(path):
        os.remove(path)


def read_untrusted(path, limit=65536):
    """A file that the kiosk user can write: no pipe that never ends, and no more than a little of it"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return ''
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ''
        return os.read(fd, limit).decode('utf-8', 'replace')
    except OSError:
        return ''
    finally:
        os.close(fd)


# ── Status ────────────────────────────────────────────────────────────────────
def set_status(state, progress=None, error=None, old=None, new=None):
    os.makedirs(RUN_DIR, exist_ok=True)
    os.chmod(RUN_DIR, 0o755)
    write_json(os.path.join(RUN_DIR, 'status.json'),
               {'state': state, 'progress': progress, 'error': error, 'from': old, 'to': new, 'at': time.time()}, 0o644)


def is_running():
    try:
        out = subprocess.run(['systemctl', 'show', '-p', 'ActiveState', '--value', UNIT + '.service'],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out in ('active', 'activating', 'reloading', 'deactivating')


def get_status():
    status = read_json(os.path.join(RUN_DIR, 'status.json')) or {'state': 'idle'}
    if status.get('state') in BUSY and not is_running():
        # it may have ended between the two looks
        status = read_json(os.path.join(RUN_DIR, 'status.json')) or status
        if status.get('state') in BUSY:
            status.update(state='failed', progress=None, error='The update was interrupted. Try again')
    return status


# ── Manifest and downloads ────────────────────────────────────────────────────
def scheme():
    return urlsplit(URL_PREFIX).scheme


class SecureRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != scheme():
            raise Failed('The server answered with an unsafe address. Nothing was changed')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url):
    if urlsplit(url).scheme != scheme():
        raise Failed(BAD_MANIFEST)
    request = urllib.request.Request(url, headers={'User-Agent': 'avakiosc-update', 'Cache-Control': 'no-cache'})
    return urllib.request.build_opener(SecureRedirects).open(request, timeout=NETWORK_SECONDS)


def download(url, limit, sink, seconds, not_found=NOT_REACHABLE):
    """Reads at most limit + 1 bytes into sink(chunk, total so far); returns how many there were"""
    end = time.monotonic() + seconds
    size = 0
    try:
        with open_url(url) as answer:
            length = answer.headers.get('Content-Length', '')
            while size <= limit:
                chunk = answer.read1(min(65536, limit + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                sink(chunk, size)
                if time.monotonic() > end:
                    raise Failed('The download takes too long. Try again')
            if length.isdigit() and size < min(int(length), limit + 1):
                raise Failed(BROKEN_DOWNLOAD)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Failed(not_found)
        raise Failed(f'github.com answered with error {e.code}. Try again later')
    except http.client.HTTPException:
        raise Failed(BROKEN_DOWNLOAD)
    except (urllib.error.URLError, OSError) as e:
        log(f'{url}: {e}')
        raise Failed(BROKEN_DOWNLOAD if size else NOT_REACHABLE)
    return size


def is_signed(payload, signature):
    with tempfile.TemporaryDirectory(prefix='avakiosc-verify-') as folder:   # private: mode 0700
        data, sig, key = (os.path.join(folder, name) for name in ('data', 'sig', 'key'))
        for path, content in ((data, payload), (sig, signature)):
            with open(path, 'wb') as f:
                f.write(content)
        for public in PUBLIC_KEYS:
            with open(key, 'w') as f:
                f.write(f'-----BEGIN PUBLIC KEY-----\n{public}\n-----END PUBLIC KEY-----\n')
            try:
                result = subprocess.run(['openssl', 'pkeyutl', '-verify', '-rawin', '-pubin', '-inkey', key,
                                         '-in', data, '-sigfile', sig], capture_output=True, timeout=30)
            except FileNotFoundError:
                raise Failed('openssl is missing on this device: run get-avakiosc.sh --update')
            if result.returncode == 0:
                return True
    return False


def check_file(entry):
    if not (isinstance(entry, dict)
            and isinstance(entry.get('name'), str)
            and isinstance(entry.get('url'), str) and entry['url'].startswith(URL_PREFIX) and '/..' not in entry['url']
            and type(entry.get('size')) is int and 0 < entry['size'] <= MAX_FILE
            and isinstance(entry.get('sha256'), str) and re.fullmatch(r'[0-9a-f]{64}', entry['sha256'])):
        raise Failed(BAD_MANIFEST)


def read_manifest(data):
    """The payload of a signed manifest, checked. Nothing of it is looked at before the signature is."""
    try:
        envelope = json.loads(data)
        payload = base64.b64decode(envelope['payload'], validate=True)
        signature = base64.b64decode(envelope['signature'], validate=True)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise Failed(BAD_MANIFEST)
    if not is_signed(payload, signature):
        raise Failed('The signature of the update is wrong. Nothing was changed')
    try:
        manifest = json.loads(payload.decode('utf-8'))
    except (ValueError, RecursionError):
        raise Failed(BAD_MANIFEST)
    if not (isinstance(manifest, dict) and manifest.get('app') == 'avakiosc' and version_tuple(manifest.get('version'))
            and isinstance(manifest.get('files'), dict)):
        raise Failed(BAD_MANIFEST)
    for entry in manifest['files'].values():
        check_file(entry)
    return manifest


def get_manifest(seconds=CHECK_SECONDS):
    chunks = []
    if download(MANIFEST_URL, MAX_MANIFEST, lambda chunk, size: chunks.append(chunk), seconds,
                NOTHING_PUBLISHED) > MAX_MANIFEST:
        raise Failed(BAD_MANIFEST)
    return read_manifest(b''.join(chunks))


def check_space(folder, needed, extra=None):
    needed += FREE_EXTRA if extra is None else extra
    if shutil.disk_usage(folder).free < needed:
        raise Failed(f'Not enough free space on this device: {needed // (1024 * 1024)} MB are needed')


def fetch_file(entry, dest, progress=lambda percent: None):
    """One file of the manifest into dest; dest only exists when size and checksum are right"""
    check_space(os.path.dirname(dest) or '.', entry['size'])
    digest = hashlib.sha256()
    shown = [None]
    part = dest + '.part'
    try:
        with open(part, 'wb') as f:
            def sink(chunk, size):
                f.write(chunk)
                digest.update(chunk)
                percent = min(100, size * 100 // entry['size'])
                if percent != shown[0]:
                    shown[0] = percent
                    progress(percent)
            size = download(entry['url'], entry['size'], sink, DOWNLOAD_SECONDS)
            f.flush()
            os.fsync(f.fileno())
        if size < entry['size']:
            raise Failed(BROKEN_DOWNLOAD)
        if size != entry['size'] or digest.hexdigest() != entry['sha256']:
            raise Failed(WRONG_DOWNLOAD)
        os.replace(part, dest)
    finally:
        remove(part)


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def top_version(name):
    """The version in the top folder of a package, else None"""
    top = name.split('/')[0]
    version = top[len('avakiosc-kiosk-'):]
    return version if top.startswith('avakiosc-kiosk-') and version_tuple(version) else None


def package_version(path):
    try:
        with tarfile.open(path, 'r:gz') as tar:
            first = tar.next()
    except (tarfile.TarError, EOFError, ValueError, OSError):
        return None
    return first and top_version(first.name)


def unpack(package, folder, extra=None):
    """Unpacks a kiosk package into the empty folder; returns its top folder and version. Only plain files and
    folders below avakiosc-kiosk-<version>/, with rights of our own."""
    try:
        with tarfile.open(package, 'r:gz') as tar:
            members = tar.getmembers()
            top = members[0].name.split('/')[0] if members else ''
            version = top_version(top)
            if not version:
                raise Failed(BAD_PACKAGE)
            total = 0
            for member in members:
                parts = member.name.rstrip('/').split('/')
                if parts[0] != top or any(part in ('', '.', '..') for part in parts) or not (member.isreg() or member.isdir()):
                    raise Failed(BAD_PACKAGE)
                total += member.size
            if total > MAX_UNPACKED:
                raise Failed(BAD_PACKAGE)
            check_space(folder, total, extra)
            for member in members:
                path = os.path.join(folder, *member.name.rstrip('/').split('/'))
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with tar.extractfile(member) as source, open(path, 'xb') as target:
                    shutil.copyfileobj(source, target)
                    os.fchmod(target.fileno(), 0o755 if member.mode & 0o111 else 0o644)
    except (tarfile.TarError, EOFError, ValueError):
        raise Failed(BAD_PACKAGE)
    except OSError as e:
        raise Failed(f'The package cannot be unpacked: {e.strerror or e}')
    for path, _, _ in os.walk(folder):
        os.chmod(path, 0o755)
    root = os.path.join(folder, top)
    written = read_untrusted(os.path.join(root, 'PACKAGE'), 100).strip()
    if written != version or not os.path.isfile(os.path.join(root, 'scripts', 'setup-avakiosc.sh')):
        raise Failed(BAD_PACKAGE)
    return root, version


def installed_version():
    """From the record of root, where setup-avakiosc.sh writes it, else from the kept package. Never from the app
    files: they belong to the kiosk user, who could ask for an older version with them."""
    text = read_untrusted(os.path.join(STATE_DIR, 'version'), 100).strip()
    return text if version_tuple(text) else package_version(PACKAGE)


# ── Health ────────────────────────────────────────────────────────────────────
def unit_state(unit):
    """(process id, restarts) of a service that runs, else None"""
    try:
        out = subprocess.run(['systemctl', 'show', '-p', 'ActiveState', '-p', 'SubState', '-p', 'MainPID', '-p', 'NRestarts', unit],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    values = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if values.get('ActiveState') != 'active' or values.get('SubState') != 'running':
        return None
    return values.get('MainPID'), values.get('NRestarts')


def setting(name, pattern, default):
    found = re.search(rf'^{name}:[ \t]*["\']?({pattern})["\']?[ \t]*$', read_untrusted(CONFIG_FILE), re.M)
    return found[1] if found else default


def answers(port_name, default_port, path, bind=None):
    host = setting(bind, r'[0-9.]{7,15}', '0.0.0.0') if bind else '0.0.0.0'
    host = '127.0.0.1' if host == '0.0.0.0' else host
    port = int(setting(port_name, r'\d{1,5}', default_port))
    return status_of(host, port, path)


def status_of(host, port, path):
    """The status of the answer to GET path, else None. The port is a setting of the kiosk user, whose server could
    send a byte now and then for ever: one limit for all of it."""
    end = time.monotonic() + ANSWER_SECONDS
    data = b''
    try:
        with socket.create_connection((host, port), timeout=ANSWER_SECONDS) as connection:
            connection.sendall(f'GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n'.encode())
            while b'\n' not in data and len(data) < 1024:
                connection.settimeout(max(0.001, end - time.monotonic()))
                chunk = connection.recv(1024)
                if not chunk or time.monotonic() > end:
                    break
                data += chunk
    except (OSError, OverflowError, ValueError):
        return None
    found = re.match(rb'HTTP/\d\.\d (\d{3})[^\n]*\n', data)
    return int(found[1]) if found else None


def web_answers():
    return answers('web_port', 8080, '/', bind='web_bind') is not None   # 401 counts


def browser_answers():
    return answers('debug_port', 9222, '/json/version') == 200


def health():
    return {**{unit: unit_state(unit) is not None for unit in SERVICES}, 'web': web_answers(), 'browser': browser_answers()}


def wait_healthy(before):
    """True once everything that was fine before is fine again and stays so: same processes, no new starts"""
    end = time.monotonic() + HEALTH_SECONDS
    since, last = None, None
    while True:
        states = {unit: unit_state(unit) for unit in SERVICES if before.get(unit)}
        fine = all(states.values()) and (not before.get('web') or web_answers())
        now = time.monotonic()
        if not fine or states != last:
            since = now if fine else None
        last = states
        if since is not None and now - since >= STABLE_SECONDS and (not before.get('browser') or browser_answers()):
            return True
        # a run of good answers that began in time may finish
        if now >= end and (since is None or now >= end + STABLE_SECONDS):
            return False
        time.sleep(POLL_SECONDS)


# ── The update ────────────────────────────────────────────────────────────────
def run_setup(root):
    """setup-avakiosc.sh --update of an unpacked package; True if it ended well"""
    env = {**os.environ, 'AVK_BY_UPDATE': '1'}
    process = subprocess.Popen(['bash', os.path.join(root, 'scripts', 'setup-avakiosc.sh'), '--update'], cwd=root, env=env,
                               stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        return process.wait(timeout=SETUP_SECONDS) == 0
    except subprocess.TimeoutExpired:
        log('The installation takes too long: ended')
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        return False


def install(package, before, extra=None):
    """Unpacks and installs; returns None, or why it did not work: 'setup' or 'health'"""
    folder = os.path.join(WORK_DIR, 'unpacked')
    remove(folder)
    os.makedirs(folder)
    try:
        root, _ = unpack(package, folder, extra)
        if not run_setup(root):
            return 'setup'
        # "try-restart" of the setup script leaves a service stopped that had given up
        for unit in SERVICES:
            if before.get(unit) and unit_state(unit) is None:
                subprocess.run(['systemctl', 'restart', unit], check=False, timeout=120)
        return None if wait_healthy(before) else 'health'
    except (Failed, OSError, subprocess.SubprocessError) as e:
        log(f'Installation: {e}')
        return 'setup'
    finally:
        os.sync()
        remove(folder)


def note_path():
    return os.path.join(WORK_DIR, 'pending.json')


def next_package():
    return os.path.join(WORK_DIR, 'next.tar.gz')


def finish(note, state, error=None):
    set_status(state, error=error, old=note['from'], new=note['to'])
    remove(note_path())
    sync_folder(WORK_DIR)
    remove(next_package())
    log(error or f'AVAkiOSC {note["to"]} is installed')


def take_new(note):
    """The new version runs: it is the way back of the next update. A power cut between the two steps is harmless."""
    os.replace(next_package(), PACKAGE)
    sync_folder(STATE_DIR)
    finish(note, 'done')


def go_back(note, why):
    old, before = note['from'], note['before']
    start = 'The new version could not be installed' if why == 'setup' else 'The new version did not start'
    if not os.path.isfile(PACKAGE):
        finish(note, 'failed', f'{start}, and this device has no copy of version {old} to go back to. '
                               'Install it again with get-avakiosc.sh')
        return
    # an update by hand that was cut off can have left another version in the package than in the record
    kept = package_version(PACKAGE) or old
    log(f'{start}: going back to {kept}')
    note.update(phase='old', why=why)
    try:
        write_json(note_path(), note)
    except OSError as e:   # a full disk: the way back matters more than the note about it
        log(f'The note cannot be written: {e}')
    set_status('installing', old=old, new=note['to'])
    if install(PACKAGE, before, KEPT_EXTRA) is None:
        finish(note, 'failed', f'{start}. Version {kept} is back')
    else:
        finish(note, 'failed', f'{start}, and version {kept} does not run either. See: journalctl -u {UNIT}')


def apply_new(note):
    set_status('installing', old=note['from'], new=note['to'])
    why = install(next_package(), note['before'])
    if why is None:
        take_new(note)
    else:
        go_back(note, why)


def resume_cut_off(note):
    if note['phase'] != 'old' and not os.path.isfile(next_package()):
        # cut off between taking the new package and removing the note: looked at first, because the new package is
        # the kept one now, and "going back" to it after a full disk would say the wrong thing
        finish(note, 'done')
        return
    note['tries'] += 1
    try:
        write_json(note_path(), note)   # counted before it is tried
    except OSError as e:   # a full disk: what cannot be counted is not tried again
        log(f'The note cannot be written: {e}')
        go_back(note, note.get('why') or 'setup')
        return
    if note['tries'] > TRIES_ALL:
        finish(note, 'failed', 'The update could not be finished. Install AVAkiOSC again with get-avakiosc.sh')
    elif note['phase'] == 'old':
        go_back(note, note.get('why'))
    else:
        if note['tries'] > TRIES_NEW or sha256_of(next_package()) != note['sha256']:
            go_back(note, 'setup')
        else:
            apply_new(note)


def update():
    old = installed_version()
    if not old:
        raise Failed('The installed version cannot be read. Install it again with get-avakiosc.sh --update')
    set_status('checking', old=old)
    for name in os.listdir(WORK_DIR):   # whatever an update left that was cut off before its note
        if name != 'lock':
            remove(os.path.join(WORK_DIR, name))
    manifest = get_manifest()
    new = manifest['version']
    if version_tuple(new) <= version_tuple(old):
        raise Failed(f'AVAkiOSC {old} is the newest version')
    entry = manifest['files'].get('kiosk')
    if not entry:
        raise Failed(f'There is no package of {new} for this device yet')
    set_status('downloading', 0, old=old, new=new)
    fetch_file(entry, next_package(), lambda percent: set_status('downloading', percent, old=old, new=new))
    # a broken package is found now, before anything is touched
    with tempfile.TemporaryDirectory(dir=WORK_DIR, prefix='try-') as folder:
        if unpack(next_package(), folder)[1] != new:
            raise Failed(BAD_PACKAGE)
    note = {'from': old, 'to': new, 'sha256': entry['sha256'], 'tries': 0, 'phase': 'new', 'before': health()}
    write_json(note_path(), note)
    sync_folder(WORK_DIR)
    apply_new(note)


def lock_update():
    """The open lock file, held until it is closed; None while an update or setup-avakiosc.sh has it"""
    os.makedirs(WORK_DIR, mode=0o700, exist_ok=True)
    lock = open(os.path.join(WORK_DIR, 'lock'), 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    return lock


def do_run(resuming=False):
    """resuming: at the start of the device, where only what was under way may be finished"""
    if not os.path.isdir(STATE_DIR):
        raise Failed(NO_RECORD)
    lock = lock_update()
    if not lock:
        log(RUNNING)
        return 1
    with lock:
        note = read_json(note_path())
        if os.path.exists(note_path()) and not (note and {'from', 'to', 'sha256', 'tries', 'phase', 'before'} <= note.keys()):
            log('The note about a cut-off update cannot be read: dropped')   # it would block every later update
            remove(note_path())
            note = None
            if resuming:
                set_status('failed', error='An update was cut off and cannot be finished. Press Update again')
                return 1
        if resuming and not note:
            return 0
        try:
            if note:
                resume_cut_off(note)
            else:
                update()
        except Exception as e:
            log(f'{type(e).__name__}: {e}')
            error = str(e) if isinstance(e, Failed) else f'The update failed: {getattr(e, "strerror", None) or type(e).__name__}'
            pending = read_json(note_path())
            # a note that stays is picked up at the next start of the device
            known = pending or read_json(os.path.join(RUN_DIR, 'status.json')) or {}
            set_status('failed', error=error, old=known.get('from'), new=known.get('to'))
            if not pending:
                remove(next_package())
            return 1
    status = read_json(os.path.join(RUN_DIR, 'status.json')) or {}
    return 0 if status.get('state') == 'done' else 1


def launch(command='run'):
    """A unit of its own: the update restarts the web admin, which asked for it"""
    result = subprocess.run(['systemd-run', f'--unit={UNIT}', '--collect', '--quiet', '--property=TimeoutStopSec=30',
                             f'--property=RuntimeMaxSec={UNIT_SECONDS}', os.path.abspath(__file__), command], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise Failed(f'The update cannot be started: {result.stderr.strip()}')


def do_start():
    if not os.path.isdir(STATE_DIR):
        raise Failed(NO_RECORD)
    if is_running():
        raise Failed(RUNNING)
    lock = lock_update()   # an update by hand has it: "run" would end at once and the page would not know why
    if not lock:
        raise Failed(RUNNING)
    lock.close()
    old = installed_version()
    set_status('checking', old=old)   # the page asks at once
    try:
        launch()
    except (Failed, OSError, subprocess.SubprocessError) as e:
        if not is_running():
            set_status('failed', error=str(e), old=old)
        raise Failed(str(e))
    return 0


def newest_into(folder):
    manifest = get_manifest()
    new, old = manifest['version'], installed_version()
    if old and version_tuple(new) < version_tuple(old):
        raise Failed(f'The published version {new} is older than the installed {old}. Nothing was changed')
    entry = manifest['files'].get('kiosk')
    if not entry:
        raise Failed(f'There is no kiosk package of {new}')
    package = os.path.join(folder, 'package.tar.gz')
    fetch_file(entry, package)
    root, version = unpack(package, folder)
    remove(package)
    if version != new:
        raise Failed(BAD_PACKAGE)
    return root


def main(args):
    # nothing of the caller: TMPDIR, proxies and PATH could come from the kiosk user
    os.environ.clear()
    os.environ.update(PATH='/usr/sbin:/usr/bin:/sbin:/bin', HOME='/root' if os.getuid() == 0 else '/nonexistent',
                      LANG='C.UTF-8')
    tempfile.tempdir = None
    os.umask(0o022)
    command = args[0] if args else ''
    if len(args) != {'check': 1, 'status': 1, 'start': 1, 'run': 1, 'resume': 1, 'run-resume': 1, 'fetch': 2, 'fetch-file': 3}.get(command):
        log(__doc__)
        return 2
    if command in ('start', 'run', 'resume', 'run-resume', 'fetch') and os.getuid() != 0:
        log('Run as root (sudo)')
        return 1
    try:
        if command == 'check':
            print(json.dumps(get_manifest()))
        elif command == 'status':
            print(json.dumps(get_status()))
        elif command == 'start':
            return do_start()
        elif command == 'run':
            return do_run()
        elif command == 'run-resume':
            return do_run(resuming=True)
        elif command == 'resume':
            if os.path.exists(note_path()):
                launch('run-resume')
        elif command == 'fetch':
            print(newest_into(args[1]))
        else:
            entry = get_manifest()['files'].get(args[1])
            if not entry:
                raise Failed('There is no package for this device yet')
            fetch_file(entry, args[2])
    except Failed as e:
        log(str(e))
        return 1
    except (OSError, subprocess.SubprocessError) as e:
        log(f'{type(e).__name__}: {e}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
