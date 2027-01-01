"""AVAkiOSC apps - upload Node.js apps and Node-RED flows, install them with npm, run them as services.

Layout (all owned by the kiosk user, no root needed at runtime):
  /opt/avakiosc/node/                 official Node.js LTS build (node + npm), see install-node.sh
  /opt/avakiosc/apps/<name>/          app code, the directory that holds package.json
  /opt/avakiosc/apps/.state/<name>.*  per-app settings (.json), env (.env), logs (.log, .install.log),
                                      what the upload is (.d/spec.json), App data (.inputs.json, .run.json)

Opening, installing and launching is done by the files of nodeapps/ in the repository, which the
Electron app uses too: app-tool.js, app-launcher.js and app-data.js.

Each app runs as a systemd *user* service (avakiosc-app@<name>.service) of the kiosk
user with PORT=<port> in its environment. The kiosk browser shows its page at
http://localhost:<port>/..., or at the port the app really listens on if it ignores PORT.

Install: npm ci (npm install if the lockfile is out of sync or missing), pnpm/yarn through
corepack when the project uses them, then `npm run build` if there is a build script.
A tarball that ships node_modules is used as-is after `npm rebuild` (native addons and
.bin links for this machine).

An update is installed beside the running version (.new-<name>), and takes its place when that
has worked. The version before is kept as .prev-<name> until the new one is saved.
"""

import contextlib
import fcntl
import glob
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
from urllib.parse import urlsplit

import yaml

BASE_DIR = os.environ.get('AVAKIOSC_BASE', '/opt/avakiosc')
NODE_DIR = os.path.join(BASE_DIR, 'node')
NODE_BIN = os.path.join(NODE_DIR, 'bin')
APPS_DIR = os.path.join(BASE_DIR, 'apps')
SCREENSAVER_DIR = os.path.join(BASE_DIR, 'screensaver')   # own pictures, uploaded in the WebAdmin
SCREENSAVER_LOGO = os.path.join(SCREENSAVER_DIR, 'logo')   # an empty file: no logo; no file: the usual one
STATE_DIR = os.path.join(APPS_DIR, '.state')
RUNTIME_LOG = os.path.join(STATE_DIR, 'runtime-install.log')
HERE = os.path.dirname(os.path.abspath(__file__))
INSTALL_NODE_SCRIPT = os.path.join(HERE, 'install-node.sh')
# next to this file when installed, in nodeapps/ in the repository
TOOLS = next((d for d in (HERE, os.path.join(HERE, '..', 'nodeapps')) if os.path.isfile(os.path.join(d, 'app-tool.js'))), HERE)

UNIT_TEMPLATE_NAME = 'avakiosc-app@.service'
FIRST_PORT = 3001
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,39}$')
LOG_TAIL_BYTES = 64 * 1024
LOG_MAX_BYTES = 2 * 1024 * 1024      # an app log above this is cut down to its last LOG_KEEP_BYTES
LOG_KEEP_BYTES = 256 * 1024
LOG_CHECK_SECONDS = 60
BEAT_SECONDS = 10                    # app-launcher.js writes a beat this often
MISSED_BEATS = 12                    # so an app that hangs is ended after two minutes
NPM_TIMEOUT = 30 * 60
MAX_UPLOAD = 1024 * 1024 * 1024
MIN_FREE = 50 * 1024 * 1024          # that has to stay free beside an update
CRASHES = 3                          # so many in a row are shown as failed
STABLE_AFTER = 60                    # seconds of a run that end such a row
TAR_SUFFIXES = ('.tar.gz', '.tar.xz', '.tar.bz2', '.tgz', '.txz', '.tbz2', '.tar')
PORT_GRACE = 30                      # seconds until another port of an app counts as its page
PREV_PREFIX = '.prev-'               # previous version of an app while the new one takes its place
NEW_PREFIX = '.new-'                 # the new version while it installs

# An app that exits is always started again, however often: the kiosk runs unattended and must not
# give up (e.g. while a server that the app needs is down). The pause grows from 2 to 60 seconds. systemd
# can do that itself only from version 254 on, and never makes the pause short again, so the unit counts:
# %t/avakiosc-<name>.crashes are the ends in a row, .since is when it was started (seconds since boot).
# AVK_BEAT is a file in memory (%t is /run/user/<uid>) that changes as long as the app does not hang.
# AVK_LAUNCH (set in the app's .env) is the launch file. The launcher ends with 75 after a change of the App
# data, and starts again at once. setsid, because it ends its process group. Apps from before App data have
# none, and start as they did then: with node <AVK_MAIN> or npm start.
_STAMP = '$(date "+%Y-%m-%d %H:%M:%S")'

# $1 is %t/avakiosc-<name>. RestartSec= is the first 2 seconds of the pause.
BEFORE_START = ('n=$(cat "$1.crashes" 2>/dev/null || echo 0); '
                'case $n in 0|1) d=0;; 2) d=2;; 3) d=6;; 4) d=14;; 5) d=30;; *) d=58;; esac; sleep $d; '
                'read up rest < /proc/uptime; echo ${up%.*} > "$1.since"; '
                f'echo "── {_STAMP} started ──"')

# A stop that was asked for ends the shell of the service with TERM, and is neither logged nor counted
AFTER_END = ('case "$EXIT_CODE/$EXIT_STATUS" in /*|killed/TERM) exit 0;; exited/*) how="exit $EXIT_STATUS";; '
             '*) how="SIG$EXIT_STATUS";; esac; '
             'n=$(cat "$1.crashes" 2>/dev/null || echo 0); read up rest < /proc/uptime; '
             f'since=$(cat "$1.since" 2>/dev/null || echo 0); [ $((${{up%.*}} - since)) -gt {STABLE_AFTER} ] && n=0; '
             'n=$((n + 1)); echo $n > "$1.crashes"; '
             'case $n in 1) d=2;; 2) d=4;; 3) d=8;; 4) d=16;; 5) d=32;; *) d=60;; esac; '
             f'echo "── {_STAMP} ended ($how), starts again in $d s ──"')


# the same lines when the launcher asks to be started again after a change of the App data
_LAUNCHED_AGAIN = (f'echo "── {_STAMP} ended (exit 75), starts again in 0 s ──"; echo "── {_STAMP} started ──"'
                   ).replace('$', '$$').replace('%', '%%')


def _in_unit(script):
    """A shell script as an argument in a unit, where $ and % mean something else"""
    return "/bin/sh -c '" + script.replace('$', '$$').replace('%', '%%') + "' sh %t/avakiosc-%i"


UNIT_TEMPLATE = f"""# Managed by AVAkiOSC WebAdmin (nodeapps.py) - changes are overwritten.
[Unit]
Description=AVAkiOSC Node.js app %i
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory={APPS_DIR}/%i
Environment=PATH={NODE_BIN}:/usr/local/bin:/usr/bin:/bin
Environment=NODE_ENV=production
Environment=AVK_BEAT=%t/avakiosc-%i.beat
EnvironmentFile={STATE_DIR}/%i.env
ExecStartPre=-/bin/rm -f %t/avakiosc-%i.beat {STATE_DIR}/%i.run.json
ExecStartPre=-{_in_unit(BEFORE_START)}
ExecStart=/bin/sh -c 'if [ -n "$$AVK_LAUNCH" ]; then while setsid node {TOOLS}/app-launcher.js "$$AVK_LAUNCH"; code=$$?; [ $$code = 75 ]; do {_LAUNCHED_AGAIN}; done; exit $$code; elif [ -n "$$AVK_MAIN" ]; then exec node -- "$$AVK_MAIN"; else exec npm start; fi'
ExecStopPost=-/bin/rm -f %t/avakiosc-%i.beat %t/avakiosc-%i.run.json
ExecStopPost=-{_in_unit(AFTER_END)}
StandardOutput=append:{STATE_DIR}/%i.log
StandardError=inherit
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
"""


class AppError(Exception):
    status = 400   # the HTTP status for the WebAdmin


class TooLarge(AppError):
    status = 413


_lock = threading.RLock()
_install_threads = {}
_install_procs = {}   # name -> app-tool.js while it installs
_cancelled = set()    # apps that are being deleted
_runtime_proc = None
_version_cache = {}
_is_enabled = lambda: False  # noqa: E731 - replaced by configure()
_reserved_ports = lambda: set()  # noqa: E731


def configure(is_enabled, reserved_ports):
    """Wire in config lookups from webadmin (feature switch, ports used by AVAkiOSC itself)."""
    global _is_enabled, _reserved_ports
    _is_enabled = is_enabled
    _reserved_ports = reserved_ports


def init():
    """Clean up after an interrupted upload or install (e.g. WebAdmin restarted mid-way),
    bring the unit of an earlier version up to date and start the log size watcher."""
    if os.path.isdir(APPS_DIR):
        for entry in os.listdir(APPS_DIR):
            if entry.startswith('.upload-'):
                shutil.rmtree(os.path.join(APPS_DIR, entry), ignore_errors=True)
            elif entry.startswith(PREV_PREFIX):
                name = entry[len(PREV_PREFIX):]
                if NAME_RE.match(name) and not os.path.exists(os.path.join(APPS_DIR, name)):
                    os.rename(os.path.join(APPS_DIR, entry), os.path.join(APPS_DIR, name))
                    if os.path.isdir(_prev_work_dir(name)) and not os.path.isdir(_work_dir(name)):
                        os.rename(_prev_work_dir(name), _work_dir(name))
                    if _read_meta(name).get('prev_meta'):
                        _write_meta(name, dict(_read_meta(name)['prev_meta'], error='The installation was interrupted'))
        for name in _app_names():
            meta = _read_meta(name)
            if 'update' in meta or 'swap' in meta:
                try:
                    _undo_update(name, None)
                except OSError as e:   # the WebAdmin has to start nevertheless; the next start tries again
                    print(f'{name}: {e}', flush=True)
                    continue
            elif meta.get('status') == 'installing':
                if _restore_previous(name, 'The installation was interrupted'):
                    continue
                meta.update(status='failed', error='The installation was interrupted')
                _write_meta(name, meta)
            elif os.path.isdir(_prev_modules(name)) and not os.path.isdir(_modules(name)):
                os.rename(_prev_modules(name), _modules(name))   # Reinstall of an earlier version had only just begun
            _drop_previous(name)
            _drop_new(name)
    # what an app that was deleted while it was being copied has left behind
    for folder in (APPS_DIR, STATE_DIR):
        for entry in os.listdir(folder) if os.path.isdir(folder) else ():
            name = entry[len(NEW_PREFIX):].removesuffix('.d')
            if entry.startswith(NEW_PREFIX) and NAME_RE.match(name) and 'update' not in _read_meta(name):
                shutil.rmtree(os.path.join(folder, entry), ignore_errors=True)
    if os.path.isdir(APPS_DIR):
        if _app_names():
            try:
                _ensure_unit()
            except (AppError, OSError):
                pass  # a user manager that starts later reads the file anyway
    threading.Thread(target=_log_watcher, daemon=True).start()
    threading.Thread(target=_hang_watcher, daemon=True).start()


def picture_type(data):
    """The kinds that every browser engine here can show; None for anything else"""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


# ── The same as in electron/config.js, tested with test/shared.json ───────────

VERSION = '0.3.1'   # the same as in package.json


MAX_ADDRESS = 60000


def check_url(value):
    """The address as the kiosk loads it. Without a scheme it is http, as in localhost:3000."""
    text = value.strip() if isinstance(value, str) else ''
    if text == 'about:blank':
        return text
    scheme = re.match(r'([a-z][a-z\d+.-]*)://', text, re.I)
    if scheme and re.fullmatch(r'rtsps?|rtmps?|srt|udp|rtp|mms', scheme[1], re.I):
        raise AppError(f'A browser cannot play {scheme[1].upper()}. Use the HLS (….m3u8) or WebRTC (…/whep) address of the stream')
    url = text if scheme else f'http://{text}'
    # OSC carries it from the web admin to the kiosk service, in one packet
    if len(url.encode('utf-8', 'replace')) > MAX_ADDRESS:
        raise AppError('The address is too long')
    try:
        parts = urlsplit(url)
        is_valid = parts.scheme == 'file' or (re.fullmatch(r'https?|(hls|whep)s?', parts.scheme) and parts.hostname
                                              and not re.search(r'[\s<>^|%\\]', parts.hostname) and (parts.port or 0) >= 0)
    except ValueError:
        is_valid = False
    if not is_valid:
        raise AppError(f'Not an address that the kiosk can load: {json.dumps(value, ensure_ascii=False, default=str)}. It has to be http, https or file, or a stream')
    return url


def is_on(value):
    """The value of a switch, from OSC, UDP or HTTP. A command without a value switches on: None is on."""
    if value is None:
        return True
    if isinstance(value, (bool, int, float)):
        return value != 0
    text = str(value).strip().lower()
    try:
        return float(text) != 0
    except ValueError:
        return text in ('true', 'on', 'yes')


def ip_list(value):
    """allowed_ips as a list of whole addresses, also when it was written as one text with commas or spaces"""
    entries = value if isinstance(value, (list, tuple)) else [value]
    return [ip for entry in entries if entry is not None for ip in re.split(r'[\s,;]+', str(entry)) if ip]


def is_ip_allowed(address, value):
    """Programs on this device always may send: the WebAdmin and the apps do"""
    allowed = ip_list(value)
    return not allowed or address in allowed or address.startswith('127.') or address == '::1'


# Video decoders that Chromium was tested with, see avakiosc.py
VIDEO_DECODERS = ('rockchip,rk3288-vpu-dec',)


def has_video_decoder():
    for path in glob.glob('/sys/class/video4linux/*/name'):
        try:
            with open(path) as f:
                if f.read().strip() in VIDEO_DECODERS:
                    return True
        except OSError:
            pass   # unplugged just now
    return False


# Coordinate Transformation Matrix per rotation, so touch input stays aligned with the rotated display.
TOUCH_MATRIX = {
    'normal':   ('1', '0', '0', '0', '1', '0', '0', '0', '1'),
    'left':     ('0', '-1', '1', '1', '0', '0', '0', '0', '1'),
    'right':    ('0', '1', '0', '-1', '0', '1', '0', '0', '1'),
    'inverted': ('-1', '0', '1', '0', '-1', '1', '0', '0', '1'),
}


def get_touch_device_ids():
    ids = []
    try:
        out = subprocess.check_output(['xinput', 'list'], text=True, timeout=3)
        for line in out.splitlines():
            if 'slave  pointer' in line and 'XTEST' not in line and 'touch' in line.lower():
                m = re.search(r'id=(\d+)', line)
                if m:
                    ids.append(m.group(1))
    except Exception:
        pass
    return ids


def apply_touch_rotation(rotation):
    matrix = TOUCH_MATRIX.get(rotation, TOUCH_MATRIX['normal'])
    for dev_id in get_touch_device_ids():
        subprocess.run(
            ['xinput', 'set-prop', dev_id, 'Coordinate Transformation Matrix', *matrix],
            check=False, timeout=3
        )


def screensaver_backgrounds():
    """Names of the uploaded pictures, the oldest first"""
    try:
        return sorted(name for name in os.listdir(SCREENSAVER_DIR) if name.startswith('background-') and not name.endswith('.tmp'))
    except OSError:
        return []


def upload_tmp_dir():
    """Where Flask spools uploads: on disk next to the apps, not in a RAM-backed /tmp."""
    os.makedirs(STATE_DIR, exist_ok=True)
    return APPS_DIR


# ── systemd --user ─────────────────────────────────────────────────────────────

def _runtime_dir():
    return os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'


def _run_file(name):
    """What a running app reports. In memory, because outputs can change all the time. Apps that were started
    before an update still have it on the disk."""
    path = os.path.join(_runtime_dir(), f'avakiosc-{name}.run.json')
    return path if os.path.exists(path) else _state_file(name, '.run.json')


def _user_env():
    env = os.environ.copy()
    runtime_dir = _runtime_dir()
    env['XDG_RUNTIME_DIR'] = runtime_dir
    env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={runtime_dir}/bus'
    return env


def _systemctl(*args, check=True):
    try:
        r = subprocess.run(['systemctl', '--user', *args], env=_user_env(),
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AppError(f'systemctl failed: {e}')
    if check and r.returncode != 0:
        msg = (r.stderr or r.stdout).strip() or f'systemctl --user {" ".join(args)} failed'
        if 'Failed to connect' in msg or 'No medium' in msg:
            msg += ' (the systemd user manager is not running; run: sudo loginctl enable-linger $USER)'
        raise AppError(msg)
    return r


def _unit(name):
    return f'avakiosc-app@{name}.service'


def _memory_file(name, ending):
    return os.path.join(_runtime_dir(), f'avakiosc-{name}.{ending}')


def _read_number(path):
    try:
        with open(path) as f:
            return int(f.read())
    except (OSError, ValueError):
        return 0


def _since_boot():
    try:
        with open('/proc/uptime') as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return time.monotonic()


def _shown_state(name, state):
    """The state as the WebAdmin names it, from that of systemd and the ends in a row that the unit counts"""
    crashes = _read_number(_memory_file(name, 'crashes'))
    if state == 'auto-restart' or (state == 'activating' and crashes):   # also while the pause goes on
        return 'failed' if crashes >= CRASHES else 'restarting'
    if state in ('active', 'reloading'):
        is_stable = _since_boot() - _read_number(_memory_file(name, 'since')) > 10
        return 'failed' if crashes >= CRASHES and not is_stable else 'active'
    return state if state in ('activating', 'failed') else 'inactive'


def _ensure_unit():
    path = os.path.join(os.path.expanduser('~'), '.config', 'systemd', 'user', UNIT_TEMPLATE_NAME)
    try:
        with open(path) as f:
            current = f.read()
    except OSError:
        current = None
    if current != UNIT_TEMPLATE:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(UNIT_TEMPLATE)
        _systemctl('daemon-reload')


def _active_states(names):
    """systemd's state of each app; 'auto-restart' while it waits to be started again after an exit"""
    if not names:
        return {}
    r = _systemctl('show', '--property=ActiveState', '--property=SubState', *[_unit(n) for n in names], check=False)
    blocks = r.stdout.strip().split('\n\n')
    if len(blocks) != len(names):
        return {n: 'unknown' for n in names}
    states = {}
    for name, block in zip(names, blocks):
        props = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        waiting = props.get('SubState', '').startswith('auto-restart')
        states[name] = 'auto-restart' if waiting else props.get('ActiveState', 'unknown')
    return states


# ── Node.js runtime ────────────────────────────────────────────────────────────

def _node_env():
    env = os.environ.copy()
    env['PATH'] = f'{NODE_BIN}:/usr/local/bin:/usr/bin:/bin'
    env['npm_config_update_notifier'] = 'false'
    env['npm_config_fund'] = 'false'
    env['npm_config_audit'] = 'false'
    if os.path.isfile(os.path.join(NODE_DIR, 'include', 'node', 'common.gypi')):
        # node-gyp compiles native addons against the headers of the official build
        # instead of downloading them on every build
        env['npm_config_nodedir'] = NODE_DIR
    env['COREPACK_ENABLE_DOWNLOAD_PROMPT'] = '0'   # pnpm/yarn are fetched without asking
    env['HUSKY'] = '0'                             # git hooks make no sense on the kiosk (no .git)
    return env


def _versions():
    node = os.path.join(NODE_BIN, 'node')
    try:
        key = os.stat(node).st_mtime
    except OSError:
        return None, None
    if _version_cache.get('key') != key:
        def ver(cmd):
            try:
                return subprocess.check_output(cmd, env=_node_env(), text=True, timeout=20).strip()
            except Exception:
                return None
        _version_cache.update(key=key, node=ver([node, '--version']),
                              npm=ver([os.path.join(NODE_BIN, 'npm'), '--version']))
    return _version_cache['node'], _version_cache['npm']


def runtime_installed():
    return _versions()[0] is not None


def runtime_info():
    node, npm = _versions()
    installing = _runtime_proc is not None and _runtime_proc.poll() is None
    failed = _runtime_proc is not None and not installing and _runtime_proc.returncode != 0
    info = {'installed': node is not None, 'node_version': node, 'npm_version': npm,
            'installing': installing, 'install_failed': failed, 'log': None}
    if installing or failed:
        info['log'] = _tail(RUNTIME_LOG, 4096)
    return info


def install_runtime():
    """Download the official Node.js LTS build in the background (needs internet)."""
    global _runtime_proc
    with _lock:
        if _runtime_proc is not None and _runtime_proc.poll() is None:
            raise AppError('Node.js is already being installed')
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(RUNTIME_LOG, 'w') as log:
            _runtime_proc = subprocess.Popen(
                ['bash', INSTALL_NODE_SCRIPT], stdout=log, stderr=subprocess.STDOUT,
                env=dict(_node_env(), NODE_PREFIX=NODE_DIR), start_new_session=True)


# ── Per-app state ──────────────────────────────────────────────────────────────

def _check_name(name):
    if not isinstance(name, str) or not NAME_RE.match(name) or not os.path.isdir(os.path.join(APPS_DIR, name)):
        raise AppError('There is no such app')


def exists(name):
    return name in _app_names()


def _app_names():
    if not os.path.isdir(APPS_DIR):
        return []
    return sorted(e for e in os.listdir(APPS_DIR)
                  if NAME_RE.match(e) and os.path.isdir(os.path.join(APPS_DIR, e)))


def _state_file(name, ext):
    return os.path.join(STATE_DIR, f'{name}{ext}')


def _read_meta(name):
    try:
        with open(_state_file(name, '.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_meta(name, meta):
    os.makedirs(STATE_DIR, exist_ok=True)
    path = _state_file(name, '.json')
    with open(path + '.tmp', 'w') as f:
        json.dump(meta, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + '.tmp', path)


def _prev_dir(name):
    return os.path.join(APPS_DIR, PREV_PREFIX + name)


def _work_dir(name):
    """Holds spec.json, in which app-tool.js describes the app."""
    return os.path.join(STATE_DIR, f'{name}.d')


def _prev_work_dir(name):
    return os.path.join(STATE_DIR, f'{PREV_PREFIX}{name}.d')


def _prev_env_file(name):
    return os.path.join(STATE_DIR, f'{PREV_PREFIX}{name}.env')


def _modules(name):
    return os.path.join(APPS_DIR, name, 'node_modules')


def _prev_modules(name):
    """node_modules of an app while Reinstall gets them again"""
    return os.path.join(STATE_DIR, f'{PREV_PREFIX}{name}.modules')


def _drop_previous(name):
    shutil.rmtree(_prev_dir(name), ignore_errors=True)
    shutil.rmtree(_prev_modules(name), ignore_errors=True)
    shutil.rmtree(_prev_work_dir(name), ignore_errors=True)
    _remove_file(_prev_env_file(name))


def _new_dir(name):
    return os.path.join(APPS_DIR, NEW_PREFIX + name)


def _new_work_dir(name):
    return os.path.join(STATE_DIR, f'{NEW_PREFIX}{name}.d')


def _drop_new(name):
    shutil.rmtree(_new_dir(name), ignore_errors=True)
    shutil.rmtree(_new_work_dir(name), ignore_errors=True)


def _dir_size(path):
    total = 0
    for root, dirs, files in os.walk(path):
        for entry in dirs + files:
            try:
                total += os.lstat(os.path.join(root, entry)).st_size
            except OSError:
                pass
    return total


def _check_space(needed):
    """Before an update: both versions have to fit, and a full disk would hurt more than this message"""
    free = shutil.disk_usage(APPS_DIR).free
    if free < needed + MIN_FREE:
        mb = 1024 * 1024
        raise AppError(f'Not enough free space to install the new version beside the old one (needs about '
                       f'{(needed + MIN_FREE) // mb + 1} MB, {free // mb} MB are free). The app stays as it is')


def _remove_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _read_spec(name):
    return _read_json(os.path.join(_work_dir(name), 'spec.json'))


def _is_roomwire(name):
    """Projects of Roomwire are a part of AVAkiOSC, and do not need the switch for apps."""
    return bool(_read_spec(name).get('roomwire'))


def may_run(name):
    return _is_enabled() or _is_roomwire(name)


_room_titles = {}   # file -> (time of the change, title), because rooms can be large


def _describe_project(app_dir):
    """Title and rooms of a project of Roomwire. The Studio may change them at any time."""
    def read(path):
        with open(path, encoding='utf-8-sig') as f:
            return json.load(f)
    try:
        project = read(os.path.join(app_dir, 'project.json'))
        ids = [str(room) for room in project['rooms']]
    except (OSError, ValueError, KeyError, TypeError):
        return {'title': '', 'rooms': []}
    rooms = []
    for room in ids:
        path = os.path.join(app_dir, 'rooms', f'{room}.json')
        try:
            changed = os.stat(path).st_mtime_ns
            if _room_titles.get(path, (None,))[0] != changed:
                _room_titles[path] = (changed, str(read(path).get('title') or room))
            title = _room_titles[path][1]
        except (OSError, ValueError, AttributeError):
            title = f'{room} (not readable)'
        rooms.append({'id': room, 'title': title})
    return {'title': str(project.get('title') or ''), 'rooms': rooms}


def _describe_rooms(name, state):
    """Also has the state of the connection to the Core, which app-roomwire.js finds out"""
    outputs = _read_json(_run_file(name)).get('outputs') if state == 'active' else None
    return dict(_describe_project(os.path.join(APPS_DIR, name)), core=(outputs or {}).get('core'))


def _write_env(name, port):
    """What the service needs to start the app."""
    launch = _state_file(name, '.launch.json')
    with open(os.open(launch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump({'dir': os.path.join(APPS_DIR, name), 'spec': _read_spec(name), 'port': port,
                   'inputsFile': _state_file(name, '.inputs.json'), 'runFile': _state_file(name, '.run.json')}, f)
    with open(_state_file(name, '.env'), 'w') as f:
        f.write(f'PORT={port}\nAVK_LAUNCH={launch}\n')


def _kill_group(proc):
    """Ends a tool with everything that it has started, such as npm"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass   # already gone


def _run_tool(args, work, log=subprocess.DEVNULL, name=None):
    """Runs app-tool.js. Raises its message for the user. name: delete() of that app ends it."""
    if not os.path.isfile(os.path.join(TOOLS, 'app-tool.js')):
        # an installer from before these files were there updated only the files that it knew
        raise AppError('app-tool.js is missing: run setup-avakiosc.sh --update once more')
    error_file = os.path.join(work, 'error.txt')
    if os.path.exists(error_file):
        os.remove(error_file)
    cmd = [os.path.join(NODE_BIN, 'node'), os.path.join(TOOLS, 'app-tool.js'), *args]
    try:
        with _lock:
            if name in _cancelled:
                raise AppError('Stopped')
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=_node_env(), start_new_session=True)
            if name:
                _install_procs[name] = proc
        try:
            rc = proc.wait(timeout=2 * NPM_TIMEOUT)
        finally:
            _kill_group(proc)   # also what a build has left behind
            proc.wait()
            if name:
                _install_procs.pop(name, None)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AppError(f'app-tool.js failed: {e}')
    if rc != 0:
        try:
            with open(error_file, encoding='utf-8') as f:
                raise AppError(f.read())
        except OSError:
            raise AppError(f'app-tool.js failed (exit {rc})')


def _read_pkg(app_dir):
    try:
        with open(os.path.join(app_dir, 'package.json')) as f:
            pkg = json.load(f)
        return pkg if isinstance(pkg, dict) else {}
    except (OSError, ValueError):
        return {}


def _busy(name):
    t = _install_threads.get(name)
    return t is not None and t.is_alive()


def _tail(path, size=LOG_TAIL_BYTES):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def _listen_ports(name):
    """TCP ports the app's processes listen on (from its cgroup and /proc), None if unknown."""
    try:
        cgroup = _systemctl('show', '-p', 'ControlGroup', '--value', _unit(name), check=False).stdout.strip()
        with open(f'/sys/fs/cgroup{cgroup}/cgroup.procs') as f:
            pids = f.read().split()
    except (AppError, OSError):
        return None
    inodes = set()
    for pid in pids:
        try:
            fds = os.listdir(f'/proc/{pid}/fd')
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(f'/proc/{pid}/fd/{fd}')
            except OSError:
                continue
            if link.startswith('socket:['):
                inodes.add(link[8:-1])
    ports = set()
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            with open(table) as f:
                next(f, None)
                for line in f:
                    p = line.split()
                    if len(p) > 9 and p[3] == '0A' and p[9] in inodes:  # 0A = LISTEN
                        ports.add(int(p[1].rsplit(':', 1)[1], 16))
        except OSError:
            pass
    return sorted(ports)


def _uptime(name):
    """Seconds since the app was started"""
    out = _systemctl('show', '-p', 'ActiveEnterTimestampMonotonic', '--value', _unit(name), check=False).stdout.strip()
    return time.monotonic() - int(out) / 1e6 if out.isdigit() else float('inf')


def _remember_port(name, port):
    """The port that an app really listens on stays its own, also while it does not run. A file of its own,
    because both services get here, and the other settings of the app must not be written from two places."""
    path = _state_file(name, '.port')
    if _read_number(path) == port:
        return
    try:
        with open(f'{path}.{os.getpid()}', 'w') as f:
            f.write(str(port))
        os.replace(f'{path}.{os.getpid()}', path)
    except OSError as e:
        print(f'Remember the port of {name}: {e}', flush=True)


def _url_and_note(name, meta, state, ports):
    """The URL the kiosk should open (None without a page), and a hint when the app does not use its PORT."""
    port = meta.get('port')
    page = meta.get('page') or _read_spec(name).get('page', '/')
    if not port:
        return None, None
    if page and not page.startswith('/'):
        return page, None
    used, note = port, None
    if state == 'active' and ports is not None and port in ports:
        _remove_file(_state_file(name, '.port'))
    # Some open another port first
    elif state == 'active' and ports is not None and _uptime(name) >= PORT_GRACE:
        if ports:
            _remember_port(name, ports[0])
            used, note = ports[0], f'The app ignores PORT={port} and listens on {ports[0]}.'
        else:
            note = f'Nothing listens on port {port} (the app should use process.env.PORT).'
    return f'http://localhost:{used}{page}' if page else None, note


def started_at(name):
    """When the app was started, in milliseconds since 1970, or None while it does not run. It changes with
    every new start, and then its page has to be loaded again."""
    written = _read_json(_run_file(name)).get('started_at')   # the launcher also starts again by itself
    if isinstance(written, int):
        return written
    try:
        return int(os.stat(_memory_file(name, 'since')).st_mtime * 1000)
    except OSError:
        return None


def waiting_reason(name, enabled=None):
    """Why the page of an app cannot come, for the page that is shown while waiting for it. '' if it can."""
    if not (_is_enabled() if enabled is None else enabled) and not _is_roomwire(name):
        return 'Apps are switched off in the WebAdmin'
    try:
        state = _shown_state(name, _active_states([name]).get(name, 'unknown'))
    except AppError:
        return ''
    return {'inactive': 'The app is stopped', 'failed': 'The app keeps crashing. Its log is in the WebAdmin'}.get(state, '')


def list_apps():
    names = _app_names()
    try:
        states = _active_states(names)
    except AppError:
        states = {n: 'unknown' for n in names}
    apps = []
    for name in names:
        meta = _read_meta(name)
        pkg = _read_pkg(os.path.join(APPS_DIR, name))
        state = states.get(name, 'unknown')
        shown = _shown_state(name, state)
        ports = _listen_ports(name) if state == 'active' else None
        url, note = _url_and_note(name, meta, state, ports)
        spec = _read_spec(name)
        note = ' '.join(filter(None, [spec.get('warning'), note])) or None
        status = 'installing' if _busy(name) else meta.get('status', 'ready')
        roomwire = _describe_rooms(name, state) if spec.get('roomwire') else None
        apps.append({
            'kind': spec.get('kind', 'node'),
            'roomwire': roomwire,
            'name': name,
            'title': (roomwire or {}).get('title') or name,
            'package': pkg.get('name'),
            'version': pkg.get('version'),
            'description': pkg.get('description'),
            'port': meta.get('port'),
            'page': meta.get('page') or spec.get('page', ''),
            'autostart': meta.get('autostart', True),
            'status': status,
            'error': meta.get('error'),
            'state': shown,
            'started_at': started_at(name) if state == 'active' else None,
            'listening': None if ports is None else meta.get('port') in ports,
            'note': note,
            # a first installation has no page yet, an update still has the one of the old version
            'url': url if meta.get('status', 'ready') == 'ready' else None,
        })
    return apps


# ── Upload / extract ───────────────────────────────────────────────────────────

def _inside(base, path):
    return path == base or path.startswith(base + os.sep)


def _safe_extract(fileobj, dest):
    try:
        tf = tarfile.open(fileobj=fileobj, mode='r:*')
    except tarfile.TarError:
        raise AppError('Not a readable tar archive (.tar, .tar.gz/.tgz, .tar.xz or .tar.bz2)')
    with tf:
        if hasattr(tarfile, 'data_filter'):
            # Python >= 3.12 (and patched 3.8-3.11): rejects absolute paths, '..',
            # links leaving the tree, device files, and strips setuid bits.
            try:
                tf.extractall(dest, filter='data')
            except tarfile.FilterError as e:
                raise AppError(f'Unsafe archive rejected: {e}')
            return
        base = os.path.realpath(dest)
        members = []
        for m in tf.getmembers():
            target = os.path.realpath(os.path.join(base, m.name))
            if not _inside(base, target):
                raise AppError(f'Unsafe path in archive: {m.name}')
            if m.issym():
                link = os.path.realpath(os.path.join(os.path.dirname(target), m.linkname))
                if os.path.isabs(m.linkname) or not _inside(base, link):
                    raise AppError(f'Unsafe symlink in archive: {m.name}')
            elif m.islnk():
                if not _inside(base, os.path.realpath(os.path.join(base, m.linkname))):
                    raise AppError(f'Unsafe hardlink in archive: {m.name}')
            elif not (m.isfile() or m.isdir()):
                continue  # skip devices and fifos
            m.mode &= 0o755
            members.append(m)
        tf.extractall(dest, members=members)


def _open_upload(source, filename, staging):
    """Lets app-tool.js turn an upload, or a folder with its content, into <staging>/app and spec.json."""
    _run_tool(['open', source, filename, staging], staging)
    return _read_json(os.path.join(staging, 'spec.json'))


def _pick_name(requested, suggested):
    if requested:
        name = requested.strip().lower()
        if not NAME_RE.match(name):
            raise AppError('Name: only lowercase letters, digits, - and _ (up to 40 characters)')
        return name
    base = str(suggested or '').split('/')[-1].lower()
    name = re.sub(r'[^a-z0-9_-]+', '-', base).strip('-_')[:40].strip('-_')
    return name or 'app'


def _port_in_use(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.3):
            return True
    except OSError:
        return False


def _pick_port(name, requested, meta, packaged=None):
    others = [_read_meta(n) for n in _app_names() if n != name]
    used = {m.get('port') for m in others} | {(m.get('update') or {}).get('port') for m in others}
    used |= {_read_number(_state_file(n, '.port')) for n in _app_names() if n != name}
    reserved = set(_reserved_ports())
    if requested:
        if not 1024 <= requested <= 65535:
            raise AppError('The port must be between 1024 and 65535')
        if requested in used or requested in reserved:
            raise AppError(f'Port {requested} is used by another app or by AVAkiOSC')
        return requested
    if meta.get('port') and meta['port'] not in used and meta['port'] not in reserved:
        return meta['port']
    if (isinstance(packaged, int) and packaged >= 1024 and packaged not in used and packaged not in reserved
            and not _port_in_use(packaged)):
        return packaged
    port = FIRST_PORT
    while port in used or port in reserved or _port_in_use(port):
        port += 1
    return port


def _check_size(size):
    if size > MAX_UPLOAD:
        raise TooLarge('The file is larger than 1 GB')
    if not size:
        raise AppError('The file is empty')


def _save_upload(source, target):
    size = 0
    with open(target, 'wb') as f:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            size += len(block)
            if size > MAX_UPLOAD:
                break
            f.write(block)
    _check_size(size)


def _unpack_upload(fileobj, filename, target):
    """The upload as the file <target>, or a tar archive unpacked into the folder <target>"""
    try:
        size = fileobj.seek(0, os.SEEK_END)
        fileobj.seek(0)
    except (AttributeError, OSError):
        size = None   # such as the body of a request, which can only be read once and from the start
    if size is not None:
        _check_size(size)
    if not filename.lower().endswith(TAR_SUFFIXES):
        return _save_upload(fileobj, target)
    saved = None
    if size is None:
        saved = target + '.tar'
        _save_upload(fileobj, saved)
    os.mkdir(target)
    if saved:
        with open(saved, 'rb') as f:
            _safe_extract(f, target)
        os.remove(saved)
    else:
        _safe_extract(fileobj, target)


def install_upload(fileobj, filename, name=None, port=None, is_roomwire=False):
    """Unpack an upload (project, flows, BrightSign Pack package) and install it in the background.
    Uploading under an existing name replaces that app's code but keeps its settings."""
    if not is_roomwire and not _is_enabled():
        raise AppError('Apps are switched off')
    if not runtime_installed():
        raise AppError('Node.js is not installed')
    if is_roomwire and not os.path.isfile(os.path.join(TOOLS, 'app-roomwire.js')):
        # like app-tool.js above
        raise AppError('app-roomwire.js is missing: run setup-avakiosc.sh --update once more')
    os.makedirs(STATE_DIR, exist_ok=True)
    staging = tempfile.mkdtemp(prefix='.upload-', dir=APPS_DIR)
    try:
        filename = os.path.basename(filename or '')
        source = os.path.join(staging, 'x')
        _unpack_upload(fileobj, filename, source)
        spec = _open_upload(source, filename, staging)
        if is_roomwire and not spec.get('roomwire'):
            raise AppError('This is not a project of Roomwire Studio. Download the package for the web server there')
        name = _pick_name(name, spec.get('name'))
        with _lock:
            if _busy(name):
                raise AppError(f'{name} is still being installed')
            dest = os.path.join(APPS_DIR, name)
            meta = _settled_meta(name)
            port = _pick_port(name, port, meta, spec.get('port'))
            replaced = os.path.isdir(dest)
            details = {'port': port, 'npm_install': not spec.get('prebuilt'), 'uploaded': time.strftime('%Y-%m-%d %H:%M:%S')}
            if replaced and meta.get('status', 'ready') == 'ready':
                _stage_update(name, meta, details, staging)
            else:
                _replace_failed(name, meta, details, staging, replaced)
            _start_install(name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {'name': name, 'port': port, 'replaced': replaced}


def _settled_meta(name):
    """The settings of an app that is not being installed. First finishes what could not be undone, such as
    with a full disk."""
    if 'swap' in _read_meta(name):
        _undo_update(name, None)
    return _read_meta(name)


def _stage_update(name, meta, details, staging):
    """Puts a new version beside the one that runs, which is not touched"""
    _drop_previous(name)
    _drop_new(name)
    if details['npm_install']:
        _check_space(_dir_size(_modules(name)))   # about what npm is going to get again
    else:
        _check_space(0)
    try:
        os.rename(os.path.join(staging, 'app'), _new_dir(name))
        _store_spec(_new_work_dir(name), staging)
        _write_meta(name, dict(meta, update=details, error=None))
    except OSError as e:   # such as a full disk
        _drop_new(name)
        raise AppError(str(e))


def _replace_failed(name, meta, details, staging, replaced):
    """A first installation, also over one that failed: there is no version that works"""
    dest = os.path.join(APPS_DIR, name)
    if replaced:
        _systemctl('stop', _unit(name), check=False)
    _drop_previous(name)
    meta.pop('prev_meta', None)
    is_new = False
    try:
        if replaced:
            os.rename(dest, os.path.join(staging, 'old'))
        meta.update(details, autostart=meta.get('autostart', True), status='installing', error=None)
        _write_meta(name, meta)   # first, so that init() knows about it after a power cut
        os.rename(os.path.join(staging, 'app'), dest)
        is_new = True
        _store_spec(_work_dir(name), staging)
        _write_env(name, details['port'])
    except OSError as e:   # such as a full disk
        if not is_new and os.path.isdir(os.path.join(staging, 'old')):
            os.rename(os.path.join(staging, 'old'), dest)
        if is_new:
            meta.update(status='failed', error=str(e))
            _write_meta(name, meta)
        raise AppError(str(e))


# ── npm install / build ────────────────────────────────────────────────────────

def _start_install(name):
    _cancelled.discard(name)
    t = threading.Thread(target=_install_worker, args=(name,), daemon=True)
    _install_threads[name] = t
    t.start()


def _store_spec(work, staging):
    shutil.rmtree(work, ignore_errors=True)
    os.mkdir(work)
    os.rename(os.path.join(staging, 'spec.json'), os.path.join(work, 'spec.json'))


def _install(name, work, app_dir):
    with open(_state_file(name, '.install.log'), 'w') as log:
        _run_tool(['install', work, app_dir], work, log, name)


def _install_worker(name):
    meta = _read_meta(name)
    is_update = 'update' in meta
    try:
        if is_update:
            if meta['update'].get('is_reinstall'):
                _copy_version(name, meta['update'])
            _install(name, _new_work_dir(name), _new_dir(name))
            return _swap(name)
        _install(name, _work_dir(name), os.path.join(APPS_DIR, name))
        with _lock:
            if name in _cancelled:
                return
            meta = _read_meta(name)
            meta.pop('prev_meta', None)
            meta.update(status='ready', error=None)
            _write_env(name, meta['port'])
            _write_meta(name, meta)
            _drop_previous(name)
        if may_run(name) and meta.get('autostart', True):
            _ensure_unit()
            _systemctl('enable', _unit(name))
            _restart_unit(name)
    except Exception as e:
        with _lock:
            if name in _cancelled:
                return   # delete() removes it all
            try:
                _install_failed(name, e, is_update)
            except OSError as again:   # such as a full disk; init() tries again
                print(f'{name}: {again}', flush=True)
    finally:
        if name in _cancelled:
            _drop_new(name)   # delete() may have given up waiting while the copy went on


def _install_failed(name, e, is_update):
    if is_update:
        meta = _read_meta(name)
        if 'update' in meta or 'swap' in meta:
            _undo_update(name, str(e))
        else:   # the new version is in use already, and could not be started
            _write_meta(name, dict(meta, error=str(e)))
        return
    meta = _read_meta(name)
    if meta.get('status') == 'installing':
        meta.update(status='failed', error=str(e))
    else:
        meta['error'] = str(e)
    _write_meta(name, meta)


def _copy_version(name, details):
    """The app as it is, without the modules that npm gets again: what Reinstall installs"""
    dest = os.path.join(APPS_DIR, name)
    skip = (lambda folder, names: ['node_modules'] if folder == dest else []) if details['npm_install'] else None
    shutil.copytree(dest, _new_dir(name), symlinks=True, ignore=skip)
    shutil.copytree(_work_dir(name), _new_work_dir(name))
    spec = _read_json(os.path.join(_new_work_dir(name), 'spec.json'))
    if spec.pop('warning', None) is not None:   # the installation finds it again if it still applies
        with open(os.path.join(_new_work_dir(name), 'spec.json'), 'w') as f:
            json.dump(spec, f, indent=2)


def _carry_over(name, since):
    """Files that the app has written while Reinstall ran, such as what the Studio changes in a project"""
    dest = os.path.join(APPS_DIR, name)
    for folder, dirs, files in os.walk(dest):
        if folder == dest and 'node_modules' in dirs:
            dirs.remove('node_modules')
        for file in files:
            path = os.path.join(folder, file)
            if os.path.isfile(path) and not os.path.islink(path) and os.stat(path).st_mtime >= since:
                target = os.path.join(_new_dir(name), os.path.relpath(path, dest))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(path, target)


def _swap(name):
    """The installed new version takes the place of the old one. Each step can be undone by _undo_update()
    until the settings say that the new one is in use."""
    with _lock:
        if name in _cancelled:
            return
        meta = _read_meta(name)
        details = meta['update']
        try:
            was_running = _active_states([name]).get(name) in ('active', 'activating', 'auto-restart', 'reloading')
        except AppError:
            was_running = meta.get('autostart', True)
        _drop_previous(name)
        dest = os.path.join(APPS_DIR, name)
        if os.path.exists(_prev_dir(name)):   # _undo_update() would take it for the version before
            raise AppError(f'Cannot delete {_prev_dir(name)}')
        if os.path.isfile(_state_file(name, '.env')):
            shutil.copyfile(_state_file(name, '.env'), _prev_env_file(name))
        _write_meta(name, dict(meta, swap={'was_running': was_running}))
        _systemctl('stop', _unit(name), check=False)
        if details.get('is_reinstall'):
            _carry_over(name, details['since'])
        os.rename(dest, _prev_dir(name))
        if os.path.isdir(_work_dir(name)):
            os.rename(_work_dir(name), _prev_work_dir(name))
        os.rename(_new_dir(name), dest)
        os.rename(_new_work_dir(name), _work_dir(name))
        _write_env(name, details['port'])
        meta = {key: value for key, value in meta.items() if key not in ('update', 'swap', 'prev_meta')}
        meta.update(port=details['port'], npm_install=details['npm_install'], uploaded=details.get('uploaded'),
                    status='ready', error=None)
        _write_meta(name, meta)   # from here on it is the new version
        _drop_previous(name)
        if was_running and may_run(name):
            _ensure_unit()
            _restart_unit(name)


def _undo_update(name, why):
    """Keeps the old version after an update that failed (why) or was cut off (None)."""
    with _lock:
        meta = _read_meta(name)
        swap = meta.pop('swap', None)
        meta.pop('update', None)
        _drop_new(name)   # first, because the disk may be full; the old version is dest or .prev-
        dest = os.path.join(APPS_DIR, name)
        # without swap nothing was moved
        if swap and os.path.isdir(_prev_dir(name)):
            shutil.rmtree(dest, ignore_errors=True)
            os.rename(_prev_dir(name), dest)
        if swap and os.path.isdir(_prev_work_dir(name)):
            shutil.rmtree(_work_dir(name), ignore_errors=True)
            os.rename(_prev_work_dir(name), _work_dir(name))
        meta.update(status='ready', error=f'Update failed: {why}. The previous version stays' if why
                    else 'The installation was interrupted')
        try:
            if swap and os.path.isfile(_prev_env_file(name)):
                os.replace(_prev_env_file(name), _state_file(name, '.env'))   # takes no room
                with open(_state_file(name, '.env')) as f:
                    if 'AVK_LAUNCH=' in f.read():
                        _write_env(name, meta.get('port'))   # and the launch file
            _write_meta(name, meta)
            _drop_previous(name)
        except OSError as e:   # init() does this again; the old version is back in any case
            print(f'{name}: {e}', flush=True)
    if swap and swap.get('was_running') and may_run(name):
        try:
            _ensure_unit()
            _restart_unit(name)
        except AppError:
            pass


def _restore_previous(name, why):
    """Put back the version an update replaced. False if there is none."""
    prev = _prev_dir(name)
    dest = os.path.join(APPS_DIR, name)
    if not os.path.isdir(prev):
        return _restore_modules(name, why)
    with _lock:
        shutil.rmtree(dest, ignore_errors=True)
        os.rename(prev, dest)
        shutil.rmtree(_work_dir(name), ignore_errors=True)
        meta = _read_meta(name)
        meta = dict(meta.get('prev_meta') or meta)
        meta.update(status='ready', error=f'{why} - the previous version was put back')
        _write_meta(name, meta)
        if os.path.isdir(_prev_work_dir(name)):
            os.rename(_prev_work_dir(name), _work_dir(name))
            _write_env(name, meta.get('port'))
        else:
            # From before there was a spec: it starts with its old .env again
            _remove_file(_state_file(name, '.launch.json'))
            if os.path.isfile(_prev_env_file(name)):
                os.replace(_prev_env_file(name), _state_file(name, '.env'))
        _drop_previous(name)
    _start_restored(name, meta)
    return True


def _restore_modules(name, why):
    """The same after Reinstall, which only replaces the modules"""
    if not os.path.isdir(_prev_modules(name)):
        return False
    with _lock:
        shutil.rmtree(_modules(name), ignore_errors=True)
        os.rename(_prev_modules(name), _modules(name))
        meta = _read_meta(name)
        meta.update(status='ready', error=f'{why} - the previous modules were put back')
        _write_meta(name, meta)
    _start_restored(name, meta)
    return True


def _start_restored(name, meta):
    if may_run(name) and meta.get('autostart', True):
        try:
            _ensure_unit()
            _restart_unit(name)
        except AppError:
            pass


def _describe_old_app(name, meta):
    """Writes spec.json for an app that was installed before there was one. Does not change the app."""
    os.makedirs(_work_dir(name), exist_ok=True)
    prebuilt = '' if meta.get('npm_install', True) else 'modules'
    _run_tool(['describe', _work_dir(name), os.path.join(APPS_DIR, name), prebuilt], _work_dir(name))


def _restart_unit(name, action='restart'):
    # a unit left "failed" (e.g. by the start limit of an earlier version) starts afresh
    _systemctl('reset-failed', _unit(name), check=False)
    if action == 'restart' or _active_states([name]).get(name) != 'active':
        _remove_file(_memory_file(name, 'crashes'))   # somebody asked: at once, and a new row
    _systemctl(action, _unit(name))


# ── Actions ────────────────────────────────────────────────────────────────────

def _require_ready(name):
    """An app that is being updated has its old version, which can be started and stopped."""
    _check_name(name)
    if not may_run(name):
        raise AppError('Apps are switched off')
    status = _read_meta(name).get('status', 'ready')
    if status == 'installing':
        raise AppError(f'{name} is still being installed')
    if status != 'ready':
        raise AppError(f'{name} is not installed')


def start(name):
    _require_ready(name)
    _ensure_unit()
    is_waiting = _active_states([name]).get(name) in ('auto-restart', 'activating')   # do not wait for the pause to end
    _restart_unit(name, 'restart' if is_waiting else 'start')


def stop(name):
    _check_name(name)
    _systemctl('stop', _unit(name))
    _remove_file(_memory_file(name, 'crashes'))


def restart(name):
    _require_ready(name)
    _ensure_unit()
    _restart_unit(name)


def restart_autostart(enabled=None):
    """Starts the apps that start with AVAkiOSC anew, for restart_app. enabled: the switch for apps,
    for a program that has not called configure()."""
    names = _app_names()
    if not names:
        return
    _ensure_unit()
    for name in names:
        meta = _read_meta(name)
        if not (_is_enabled() if enabled is None else enabled) and not _is_roomwire(name):
            continue
        if meta.get('status', 'ready') == 'ready' and meta.get('autostart', True):
            try:
                _restart_unit(name)
            except AppError as e:   # the others start nevertheless
                print(f'{name}: {e}', flush=True)


def set_autostart(name, enabled):
    _check_name(name)
    with _lock:
        meta = _read_meta(name)
        meta['autostart'] = bool(enabled)
        _write_meta(name, meta)
    if may_run(name):
        _ensure_unit()
        _systemctl('enable' if enabled else 'disable', _unit(name))


def reinstall(name):
    """Installs the app again, also called retry. A version that works stays until that has worked."""
    _check_name(name)
    if not may_run(name):
        raise AppError('Apps are switched off')
    if not runtime_installed():
        raise AppError('Node.js is not installed')
    with _lock:
        if _busy(name):
            raise AppError(f'{name} is still being installed')
        meta = _settled_meta(name)
        if not _read_spec(name):
            _describe_old_app(name, meta)  # first, because it can fail
        if meta.get('status', 'ready') == 'ready':
            _drop_new(name)
            npm_install = meta.get('npm_install', True)
            _check_space(_dir_size(os.path.join(APPS_DIR, name)))
            try:
                _write_meta(name, dict(meta, error=None, update={
                    'port': meta.get('port'), 'npm_install': npm_install, 'uploaded': meta.get('uploaded'),
                    'is_reinstall': True, 'since': time.time()}))
            except OSError as e:   # such as a full disk
                raise AppError(str(e))
        else:
            _systemctl('stop', _unit(name), check=False)
            if meta.get('npm_install', True):
                shutil.rmtree(_modules(name), ignore_errors=True)
            try:
                _write_meta(name, dict(meta, status='installing', error=None))
            except OSError as e:
                raise AppError(str(e))
        _start_install(name)


retry = reinstall


def delete(name):
    """Also while it is being installed, which ends the installation."""
    with _lock:
        _check_name(name)
        _cancelled.add(name)
        proc, thread = _install_procs.get(name), _install_threads.get(name)
        if proc:
            _kill_group(proc)
    try:
        if thread and thread.is_alive():
            thread.join(60)   # without the lock, which it may be waiting for
        with _lock:
            _systemctl('disable', '--now', _unit(name), check=False)
            _systemctl('reset-failed', _unit(name), check=False)
            shutil.rmtree(os.path.join(APPS_DIR, name), ignore_errors=True)
            _drop_previous(name)
            _drop_new(name)
            shutil.rmtree(_work_dir(name), ignore_errors=True)
            for ext in ('.json', '.env', '.log', '.log.1', '.install.log', '.launch.json', '.inputs.json', '.run.json', '.port'):
                _remove_file(_state_file(name, ext))
            for ending in ('crashes', 'since', 'beat', 'run.json'):
                _remove_file(_memory_file(name, ending))
    finally:
        if not (thread and thread.is_alive()):   # one that still copies must not bring the app back
            _cancelled.discard(name)


def url(name, page=None):
    """The app's address for the kiosk: its PORT, or the port it really listens on. page: another one than
    its own, such as a room of Roomwire."""
    _check_name(name)
    meta = _read_meta(name)
    if meta.get('status', 'ready') != 'ready':   # the first installation runs, or has failed
        raise AppError('This app has no page. Enter one under Data')
    if page is not None:
        if not isinstance(page, str) or not re.match(r'/(?![/\\])', page):
            raise AppError('The page has to start with /')
        meta['page'] = page
    state = _active_states([name]).get(name, 'unknown')
    result = _url_and_note(name, meta, state, _listen_ports(name) if state == 'active' else None)[0]
    if not result:
        raise AppError('This app has no page. Enter one under Data')
    return result


def find(address):
    """The app that has this page, if one does"""
    try:
        parsed = urlsplit(address or '')
        if parsed.scheme != 'http' or parsed.hostname not in ('localhost', '127.0.0.1', '::1') or not parsed.port:
            return None
        # by the ports of the apps, as the desktop app: a page that was entered may be on a server of somebody else
        for name in _app_names():
            if parsed.port in (_read_meta(name).get('port'), _read_number(_state_file(name, '.port'))):
                return name
    except ValueError:
        pass  # not a valid address
    return None


def home_url(config):
    """The page that the kiosk loads at the start: the website, or the page of the chosen app."""
    if config.get('start_mode') == 'app':
        try:
            return url(config.get('start_app'))
        except (AppError, OSError):
            pass  # the app was deleted
    return config.get('start_url')


def page(name):
    """The page that somebody has entered for the app"""
    _check_name(name)
    return _read_meta(name).get('page', '')


def set_page(name, page):
    """The page to show: a path on the app or an address. Empty for the one that was found."""
    _check_name(name)
    page = str(page or '').strip()
    if page and not re.match(r'/|https?://[^/]', page):
        raise AppError('The page has to start with / or http://')
    with _lock:
        meta = _read_meta(name)
        meta['page'] = page
        _write_meta(name, meta)


def sd_notify(message):
    """Tells systemd something about this service, such as WATCHDOG=1: "still working" (see WatchdogSec= in the unit)"""
    address = os.environ.get('NOTIFY_SOCKET')
    if not address:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect('\0' + address[1:] if address.startswith('@') else address)
            s.sendall(message.encode())
    except OSError:
        pass


def write_config(path, cfg):
    """Replaces the settings in one step, so that a power cut cannot leave half of them. They hold
    the password: readable for the service user only."""
    path = os.path.realpath(path)
    data = yaml.safe_dump(cfg, default_flow_style=False).encode()
    try:
        _replace_file(path, data)
    except PermissionError:
        # the folder belongs to somebody else: only the file itself can be written
        with open(path, 'wb') as f:
            f.write(data)


def _replace_file(path, data, like=None):
    """Writes the file in one step. With like=, it gets the rights and the owner of that file."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.config-')
    try:
        with open(fd, 'wb') as f:
            if like:
                info = os.stat(like)
                os.fchmod(f.fileno(), info.st_mode & 0o777)
                try:
                    os.fchown(f.fileno(), info.st_uid, info.st_gid)
                except PermissionError:
                    pass
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# The settings of a device whose file is lost, and of the keys that the kiosk service needs
DEFAULT_CONFIG = {
    'start_url': 'https://example.com', 'debug_port': 9222, 'autostart': True,
    'osc_bind': '0.0.0.0', 'osc_port': 9000, 'udp_text_bind': '0.0.0.0',
    'udp_text_port': 9100, 'reset_time': 3600, 'hmac_secret': '', 'allowed_ips': [],
    'chrome_cmd_template': "chromium --no-first-run --disable-infobars --kiosk --start-maximized --remote-debugging-port={debug} '{url}'",
    'screensaver_enabled': True, 'screensaver_timeout': 120, 'screensaver_interval': 60,
    'hide_cursor': False, 'disable_touch': False, 'disable_keyboard': False, 'suppress_dialogs': True,
    'test_mode': False, 'reload_schedules': [], 'ntp_server': '', 'always_on_top': False, 'watchdog': True,
    'hardware_video': True
}
# what else can be in the file and is taken over from a damaged one, with its kind
OTHER_SETTINGS = {
    'web_user': '', 'web_pass': '', 'web_bind': '', 'web_port': 0, 'browser_engine': '', 'browser_profile': '',
    'display_server': '', 'wayland_display': '', 'screen_rotation': '', 'virtual_keyboard': True,
    'node_apps_enabled': True, 'start_mode': '', 'start_app': '', 'start_page': '', 'mdns_name': '',
}
DIRECT_VIDEO_BROWSER = '/opt/avakiosc-video/chromium/chrome'
# as setup-avakiosc.sh writes it
_BROWSER_COMMAND = ('{program} --no-first-run --disable-infobars --noerrdialogs --disable-session-crashed-bubble '
                    "--kiosk --start-maximized --remote-debugging-port={{debug}}{flags} '{{url}}'")
_DIRECT_VIDEO_FLAGS = (' --use-angle=gles --disable-dev-shm-usage --enable-features=WaylandOverlayDelegation'
                       ' --disable-gpu-memory-buffer-video-frames --password-store=basic')


@contextlib.contextmanager
def _settings_lock(path):
    """The kiosk service and the WebAdmin, one after the other. Not to be taken twice."""
    try:
        lock = os.open(os.path.dirname(path), os.O_RDONLY)
    except PermissionError:
        yield
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _parse_settings(data):
    cfg = yaml.safe_load(data.decode('utf-8-sig'))
    if not isinstance(cfg, dict) or not cfg:
        raise ValueError('empty or not a list of settings')
    return cfg


# written at the installation and never taken out again: a file without one of them has lost a part
_MUST_STAY = ('web_user', 'web_pass', 'browser_engine', 'display_server', 'chrome_cmd_template')


def _compare_with_last(path, data, cfg):
    """A file that lost a part can still read as a list of settings. Only the last good one tells.
    Returns whether its end is cut off, and the settings of _MUST_STAY that it does not have."""
    try:
        with open(path + '.last', 'rb') as f:
            content = f.read()
        last = _parse_settings(content)
    except (OSError, ValueError, yaml.YAMLError):
        return False, {}
    lost = {key: last[key] for key in _MUST_STAY if last.get(key) is not None and cfg.get(key) is None}
    # what is left is the start of the last good one; an editor that only drops the last line end changes nothing
    is_start = content.startswith(data) and content not in (data, data + b'\n')
    return is_start and (bool(lost) or not data.endswith(b'\n')), lost


def _put_back(path, cfg, lost):
    """Lines that somebody took out come back. Everything else stays as it is in the file now."""
    log = logging.getLogger('avakiosc')
    cfg = {**cfg, **lost}
    content = yaml.safe_dump(cfg, default_flow_style=False).encode()
    log.error(f'{path}: {", ".join(lost)} missing, taken from {path}.last')
    try:
        _replace_file(path, content, like=path)
        _keep_last(path, content)
    except OSError as e:
        log.error(f'{path} cannot be written: {e}')
    return cfg


def _keep_last(path, data):
    """config.yaml.last: the settings as they were read the last time, for the day the file is damaged"""
    last = path + '.last'
    try:
        with open(last, 'rb') as f:
            if f.read() == data:
                return
    except OSError:
        pass
    try:
        _replace_file(last, data, like=path)
    except OSError as e:
        logging.getLogger('avakiosc').debug(f'{last}: {e}')


def _salvage(data):
    """The settings that can still be read in a damaged file, one by one"""
    lines = data.decode('utf-8', 'replace').lstrip('\ufeff').splitlines(True)
    if lines and not lines[-1].endswith('\n'):
        lines.pop()   # cut off in the middle
    blocks = []
    for line in lines:
        if re.match(r'[A-Za-z_]', line):
            blocks.append(line)
        elif blocks and line[:1] in (' ', '-'):
            blocks[-1] += line
    found = {}
    for block in blocks:
        try:
            entry = yaml.safe_load(block)
        except (yaml.YAMLError, ValueError):
            continue
        for key, value in entry.items() if isinstance(entry, dict) else ():
            kind = DEFAULT_CONFIG.get(key, OTHER_SETTINGS.get(key))
            if kind is None or value is None:
                continue
            if isinstance(kind, str):   # a password or a name of digits only is a number to YAML
                fits = isinstance(value, (str, int))
            elif isinstance(kind, list):
                fits = isinstance(value, (list, str))
            else:
                fits = type(value) is type(kind)
            if fits and (key != 'chrome_cmd_template' or '{url}' in str(value)):
                found[key] = value
    return found


def _installed_browser(folder):
    """browser_engine, display_server and chrome_cmd_template, from what setup-avakiosc.sh has installed"""
    if os.path.exists(DIRECT_VIDEO_BROWSER):
        return {'browser_engine': 'chromium', 'display_server': 'wayland',
                'chrome_cmd_template': _BROWSER_COMMAND.format(program=DIRECT_VIDEO_BROWSER, flags=_DIRECT_VIDEO_FLAGS)}
    try:
        with open(os.path.join(folder, 'hardware-report.txt'), encoding='utf-8', errors='replace') as f:
            found = re.search(r'^\s*Installed\s*:\s*(cage|chromium|chrome|wpe)\b', f.read(), re.M)
    except OSError:
        found = None
    if found:
        engine = found.group(1)
    elif shutil.which('cage'):
        engine = 'cage'
    elif shutil.which('google-chrome-stable'):
        engine = 'chrome'
    else:
        engine = 'wpe' if shutil.which('cog') and not shutil.which('chromium') else 'chromium'
    program = 'google-chrome-stable' if engine == 'chrome' else 'chromium'
    return {'browser_engine': 'wpe' if engine == 'wpe' else 'chromium',
            'display_server': 'wayland' if engine == 'cage' else 'x11',
            'chrome_cmd_template': _BROWSER_COMMAND.format(program=program, flags='')}


def _repair_settings(path, data, why):
    """The damaged file is kept as config.yaml.bad and replaced by the last good one. Without that: by what
    can still be read in it, what is installed and the defaults. Returns the settings."""
    log = logging.getLogger('avakiosc')
    log.error(f'{path} is damaged: {why}')
    is_new_password = False
    try:
        with open(path + '.last', 'rb') as f:
            content = f.read()
        cfg = _parse_settings(content)
        source = 'the settings as they were before'
    except (OSError, ValueError, yaml.YAMLError):
        salvaged = _salvage(data)
        cfg = {**DEFAULT_CONFIG, **_installed_browser(os.path.dirname(path)), 'web_user': 'admin', **salvaged}
        source = 'default settings' + (f', and from the damaged file: {", ".join(sorted(salvaged))}' if salvaged else '')
        # never a password that everybody knows, unless this device had it
        if not str(cfg.get('web_pass') or ''):
            cfg['web_pass'] = secrets.token_urlsafe(12)
            is_new_password = True
        content = yaml.safe_dump(cfg, default_flow_style=False).encode()
    try:
        _replace_file(path + '.bad', data, like=path)
        _replace_file(path, content, like=path)
        log.error(f'The damaged file is kept as {path}.bad, now in use: {source}')
        _keep_last(path, content)
        if is_new_password:
            log.error(f'The password of the WebAdmin is lost and now a random one: see or change web_pass in {path}')
    except OSError as e:
        log.error(f'{path} cannot be repaired ({e}), in use: {source}')
        if is_new_password:
            log.error(f'The password of the WebAdmin is lost: set web_pass in {path}')
    return cfg


def _read_settings(path):
    before = None
    for _ in range(10):
        with open(path, 'rb') as f:
            data = f.read()   # a file that cannot be read says nothing about what is in it: OSError goes on
        why, lost = '', {}
        try:
            cfg = _parse_settings(data)
            is_cut_off, lost = _compare_with_last(path, data, cfg)
            why = 'cut off' if is_cut_off else ''
        except (ValueError, yaml.YAMLError) as e:
            why = str(e).split('\n')[0]   # the first line only: the next ones quote the file, maybe the password
        if not why and not lost:
            _keep_last(path, data)
            return cfg
        if data == before:
            break
        before = data
        time.sleep(0.3)   # an editor that saves empties the file first: nothing is decided while it writes
    return _repair_settings(path, data, why) if why else _put_back(path, cfg, lost)


def load_config(path):
    """The settings of the file. Both services read it with this: a damaged or empty file is repaired."""
    path = os.path.realpath(path)
    with _settings_lock(path):
        return _read_settings(path)


def change_config(path, changes, defaults=None):
    """Changes these settings and leaves all others as they are in the file at this moment. The kiosk
    service and the WebAdmin both use it, one after the other: neither may write back an old value."""
    path = os.path.realpath(path)
    with _settings_lock(path):
        cfg = _read_settings(path)
        if any(cfg.get(key, (defaults or {}).get(key)) != value for key, value in changes.items()):
            cfg.update(changes)
            write_config(path, cfg)
            _keep_last(path, yaml.safe_dump(cfg, default_flow_style=False).encode())
        return cfg


def _app_data(action, name, text='', run_file=''):
    _check_name(name)
    if not os.path.isfile(_state_file(name, '.launch.json')):
        raise AppError(f'{name} was installed before App data was there, use Reinstall')
    cmd = [os.path.join(NODE_BIN, 'node'), os.path.join(TOOLS, 'app-data.js'), action,
           os.path.join(_work_dir(name), 'spec.json'), _state_file(name, '.inputs.json'), run_file]
    if not _busy(name) and _read_meta(name).get('status', 'ready') == 'ready':
        cmd.append(os.path.join(APPS_DIR, name))  # to look for variables that the app does not describe
    try:
        r = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=20, env=_node_env())
        result = json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise AppError(f'app-data.js failed: {e}')
    if result.get('error'):
        raise AppError(result['error'])
    return result


def app_data(name):
    """Inputs and outputs of the app, for the WebAdmin."""
    is_running = _active_states([name]).get(name) == 'active'
    data = _app_data('get', name, run_file=_run_file(name) if is_running else '')
    return dict(data, page=_read_meta(name).get('page', ''), found_page=_read_spec(name).get('page', ''))


def set_inputs(name, changes):
    """Changes App data. The launcher in the running app notices it by itself."""
    _app_data('set', name, json.dumps(changes))


def log(name):
    _check_name(name)
    parts = []
    install_log = _tail(_state_file(name, '.install.log'), 16 * 1024)
    if install_log:
        parts.append('──── install ────\n' + install_log)
    app_log = _tail(_state_file(name, '.log'))
    if app_log:
        parts.append('──── app ────\n' + app_log)
    return '\n'.join(parts) or '(no output yet)'


def apply_enabled(enabled):
    """Feature switch: start autostart apps when turned on, stop them all when turned off. Not for Roomwire."""
    names = _app_names()
    if enabled:
        if not names:
            return
        _ensure_unit()
        for name in names:
            meta = _read_meta(name)
            if meta.get('status', 'ready') == 'ready' and meta.get('autostart', True):
                _systemctl('reset-failed', _unit(name), check=False)
                _remove_file(_memory_file(name, 'crashes'))
                _systemctl('enable', '--now', _unit(name), check=False)
    else:
        for name in names:
            if not _is_roomwire(name):
                _systemctl('disable', '--now', _unit(name), check=False)


# ── Apps that hang ─────────────────────────────────────────────────────────────

def _end_hung_apps(beats):
    """Ends apps whose beat has not changed for a while: systemd starts them again. Called every BEAT_SECONDS
    with the same dict. Counts the calls, because the clock of a small computer can jump."""
    for name in _app_names():
        try:
            with open(os.path.join(_runtime_dir(), f'avakiosc-{name}.beat')) as f:
                beat = f.read()
        except OSError:
            beats.pop(name, None)   # not started yet, or without beats
            continue
        last, missed = beats.get(name, (None, 0))
        missed = missed + 1 if beat == last else 0
        if missed > MISSED_BEATS and _active_states([name]).get(name) == 'active':
            missed = 0
            print(f'{name} does not respond, starting it again', flush=True)
            with open(_state_file(name, '.log'), 'a') as log:
                log.write('── does not respond ──\n')
            _systemctl('kill', '--signal=SIGKILL', _unit(name))
        beats[name] = (beat, missed)


def _hang_watcher():
    beats = {}
    while True:
        time.sleep(BEAT_SECONDS)
        try:
            _end_hung_apps(beats)
        except (AppError, OSError) as e:
            print(f'Apps that hang: {e}', flush=True)


# ── Log size ───────────────────────────────────────────────────────────────────

def _cap_log(path):
    """systemd appends to the app log (O_APPEND), so it can be cut in place while the app runs."""
    try:
        if os.path.getsize(path) <= LOG_MAX_BYTES:
            return
        with open(path, 'rb') as f:
            f.seek(-LOG_KEEP_BYTES, os.SEEK_END)
            tail = f.read()
        with open(path + '.1', 'wb') as f:
            f.write(tail)
        os.truncate(path, 0)
    except OSError:
        pass


def _log_watcher():
    while True:
        time.sleep(LOG_CHECK_SECONDS)
        try:
            for name in _app_names():
                _cap_log(_state_file(name, '.log'))
        except OSError as e:   # such as no free files: the next round may work again
            print(f'The size of the app logs was not checked: {e}', flush=True)
