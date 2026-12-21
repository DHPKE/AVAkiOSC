"""AVAkiOSC Node.js apps - upload tarballs, install them with npm, run them as services.

Layout (all owned by the kiosk user, no root needed at runtime):
  /opt/avakiosc/node/                 official Node.js LTS build (node + npm), see install-node.sh
  /opt/avakiosc/apps/<name>/          app code, the directory that holds package.json
  /opt/avakiosc/apps/.state/<name>.*  per-app settings (.json), env (.env), logs (.log, .install.log)

Each app runs as a systemd *user* service (avakiosc-app@<name>.service) of the kiosk
user with PORT=<port> in its environment, started with `npm start` (a "start" script or
server.js) or else `node <"main" or index.js>`. The kiosk browser shows it at
http://localhost:<port>/, or at the port the app really listens on if it ignores PORT.

Install: npm ci (npm install if the lockfile is out of sync or missing), pnpm/yarn through
corepack when the project uses them, then `npm run build` if there is a build script.
A tarball that ships node_modules is used as-is after `npm rebuild` (native addons and
.bin links for this machine). A failed update puts the previous version back.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time

BASE_DIR = os.environ.get('AVAKIOSC_BASE', '/opt/avakiosc')
NODE_DIR = os.path.join(BASE_DIR, 'node')
NODE_BIN = os.path.join(NODE_DIR, 'bin')
APPS_DIR = os.path.join(BASE_DIR, 'apps')
STATE_DIR = os.path.join(APPS_DIR, '.state')
RUNTIME_LOG = os.path.join(STATE_DIR, 'runtime-install.log')
INSTALL_NODE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'install-node.sh')

UNIT_TEMPLATE_NAME = 'avakiosc-app@.service'
FIRST_PORT = 3001
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,39}$')
LOG_TAIL_BYTES = 64 * 1024
LOG_MAX_BYTES = 2 * 1024 * 1024      # an app log above this is cut down to its last LOG_KEEP_BYTES
LOG_KEEP_BYTES = 256 * 1024
LOG_CHECK_SECONDS = 60
NPM_TIMEOUT = 30 * 60
TAR_SUFFIXES = ('.tar.gz', '.tar.xz', '.tar.bz2', '.tgz', '.txz', '.tbz2', '.tar')
PREV_PREFIX = '.prev-'               # previous version of an app while its update installs

# A crashing app is restarted 5 times, then left "failed" (shown as crashed) instead of looping.
# AVK_MAIN (set in the app's .env) means: no start script and no server.js, run node <file>.
UNIT_TEMPLATE = f"""# Managed by AVAkiOSC WebAdmin (nodeapps.py) - changes are overwritten.
[Unit]
Description=AVAkiOSC Node.js app %i
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory={APPS_DIR}/%i
Environment=PATH={NODE_BIN}:/usr/local/bin:/usr/bin:/bin
Environment=NODE_ENV=production
EnvironmentFile={STATE_DIR}/%i.env
ExecStartPre=-/bin/mv -f {STATE_DIR}/%i.log {STATE_DIR}/%i.log.1
ExecStart=/bin/sh -c 'if [ -n "$$AVK_MAIN" ]; then exec node -- "$$AVK_MAIN"; else exec npm start; fi'
StandardOutput=append:{STATE_DIR}/%i.log
StandardError=inherit
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""


class AppError(Exception):
    pass


_lock = threading.RLock()
_install_threads = {}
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
    """Clean up after an interrupted upload or install (e.g. WebAdmin restarted mid-way)
    and start the log size watcher."""
    if os.path.isdir(APPS_DIR):
        for entry in os.listdir(APPS_DIR):
            if entry.startswith('.upload-'):
                shutil.rmtree(os.path.join(APPS_DIR, entry), ignore_errors=True)
            elif entry.startswith(PREV_PREFIX):
                name = entry[len(PREV_PREFIX):]
                if NAME_RE.match(name) and not os.path.exists(os.path.join(APPS_DIR, name)):
                    os.rename(os.path.join(APPS_DIR, entry), os.path.join(APPS_DIR, name))
        for name in _app_names():
            meta = _read_meta(name)
            if meta.get('status') == 'installing':
                if _restore_previous(name, 'The update was interrupted'):
                    continue
                meta.update(status='failed', error='Install was interrupted, use Reinstall')
                _write_meta(name, meta)
            shutil.rmtree(_prev_dir(name), ignore_errors=True)
    threading.Thread(target=_log_watcher, daemon=True).start()


def upload_tmp_dir():
    """Where Flask spools uploads: on disk next to the apps, not in a RAM-backed /tmp."""
    os.makedirs(STATE_DIR, exist_ok=True)
    return APPS_DIR


# ── systemd --user ─────────────────────────────────────────────────────────────

def _user_env():
    env = os.environ.copy()
    runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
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
    if not names:
        return {}
    r = _systemctl('is-active', *[_unit(n) for n in names], check=False)
    lines = r.stdout.split()
    if len(lines) != len(names):
        return {n: 'unknown' for n in names}
    return dict(zip(names, lines))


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
            raise AppError('Node.js runtime install is already running')
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(RUNTIME_LOG, 'w') as log:
            _runtime_proc = subprocess.Popen(
                ['bash', INSTALL_NODE_SCRIPT], stdout=log, stderr=subprocess.STDOUT,
                env=dict(_node_env(), NODE_PREFIX=NODE_DIR), start_new_session=True)


# ── Per-app state ──────────────────────────────────────────────────────────────

def _check_name(name):
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise AppError('Invalid app name')
    if not os.path.isdir(os.path.join(APPS_DIR, name)):
        raise AppError(f'No such app: {name}')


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
    os.replace(path + '.tmp', path)


def _prev_dir(name):
    return os.path.join(APPS_DIR, PREV_PREFIX + name)


def _write_env(name, port, main=None):
    with open(_state_file(name, '.env'), 'w') as f:
        f.write(f'PORT={port}\n')
        if main:
            f.write(f'AVK_MAIN={main}\n')


def _start_spec(app_dir, pkg):
    """How the app starts: (None, None) for `npm start` (a start script, or server.js which
    npm runs by default), ('<file>', None) for node <file>, or (None, '<reason>') if it can't."""
    scripts = pkg.get('scripts') if isinstance(pkg.get('scripts'), dict) else {}
    if scripts.get('start') or os.path.isfile(os.path.join(app_dir, 'server.js')):
        return None, None
    candidates = []
    main = pkg.get('main')
    if isinstance(main, str) and main.strip():
        main = os.path.normpath(main.strip())
        candidates += [main, main + '.js', main + '.mjs', main + '.cjs', os.path.join(main, 'index.js')]
    candidates.append('index.js')
    base = os.path.realpath(app_dir)
    for rel in candidates:
        path = os.path.realpath(os.path.join(base, rel))
        if _inside(base, path) and os.path.isfile(path):
            return os.path.relpath(path, base), None
    hint = ''
    for out in ('dist', 'build', 'out', 'public'):
        if os.path.isfile(os.path.join(app_dir, out, 'index.html')):
            hint = (f' It looks like a static site ({out}/index.html): add a "start" script that '
                    f'serves {out}/ on process.env.PORT.')
            break
    return None, ('No way to start the app: package.json has no "start" script and there is no '
                  'server.js, "main" file or index.js.' + hint)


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


def _url_and_note(meta, state, ports):
    """The URL the kiosk should open, and a hint when the app does not use its PORT."""
    port = meta.get('port')
    if not port:
        return None, None
    if state != 'active' or ports is None or port in ports:
        return f'http://localhost:{port}/', None
    if ports:
        return (f'http://localhost:{ports[0]}/',
                f'The app ignores PORT={port} and listens on {", ".join(map(str, ports))}; '
                f'Show in kiosk uses {ports[0]}.')
    return f'http://localhost:{port}/', f'Nothing listens on port {port} (the app should use process.env.PORT).'


def list_apps():
    names = _app_names()
    states = {}
    try:
        states = _active_states(names)
    except AppError:
        states = {n: 'unknown' for n in names}
    apps = []
    for name in names:
        meta = _read_meta(name)
        pkg = _read_pkg(os.path.join(APPS_DIR, name))
        state = states.get(name, 'unknown')
        ports = _listen_ports(name) if state == 'active' else None
        url, note = _url_and_note(meta, state, ports)
        apps.append({
            'name': name,
            'package': pkg.get('name'),
            'version': pkg.get('version'),
            'description': pkg.get('description'),
            'port': meta.get('port'),
            'autostart': meta.get('autostart', True),
            'status': 'installing' if _busy(name) else meta.get('status', 'ready'),
            'error': meta.get('error'),
            'state': state,
            'listening': None if ports is None else meta.get('port') in ports,
            'note': note,
            'url': url,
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


def _find_app_root(extract_dir):
    """package.json at the top, or inside a single top-level folder (npm pack's
    'package/', GitHub's '<repo>-<ref>/', or 'tar czf app.tgz myapp/')."""
    if os.path.isfile(os.path.join(extract_dir, 'package.json')):
        return extract_dir
    entries = [e for e in os.listdir(extract_dir) if e not in ('__MACOSX', '.DS_Store')]
    if len(entries) == 1:
        sub = os.path.join(extract_dir, entries[0])
        if os.path.isdir(sub) and not os.path.islink(sub) and os.path.isfile(os.path.join(sub, 'package.json')):
            return sub
    raise AppError('No package.json found at the top of the archive (or in its single top-level folder)')


def _pick_name(requested, pkg, filename):
    if requested:
        name = requested.strip().lower()
        if not NAME_RE.match(name):
            raise AppError('App name: lowercase letters, digits, - and _ only (max 40 characters)')
        return name
    base = pkg.get('name') if isinstance(pkg.get('name'), str) else ''
    if not base:
        base = os.path.basename(filename or '')
        for suffix in TAR_SUFFIXES:
            if base.lower().endswith(suffix):
                base = base[:-len(suffix)]
                break
    base = base.split('/')[-1].lower()
    name = re.sub(r'[^a-z0-9_-]+', '-', base).strip('-_')[:40].strip('-_')
    return name or 'app'


def _port_in_use(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.3):
            return True
    except OSError:
        return False


def _pick_port(name, requested, meta):
    used = {_read_meta(n).get('port') for n in _app_names() if n != name}
    reserved = set(_reserved_ports())
    if requested:
        if not 1024 <= requested <= 65535:
            raise AppError('Port must be between 1024 and 65535')
        if requested in used:
            raise AppError(f'Port {requested} is already used by another app')
        if requested in reserved:
            raise AppError(f'Port {requested} is used by AVAkiOSC itself')
        return requested
    if meta.get('port') and meta['port'] not in used:
        return meta['port']
    port = FIRST_PORT
    while port in used or port in reserved or _port_in_use(port):
        port += 1
    return port


def install_upload(fileobj, filename, name=None, port=None):
    """Unpack an uploaded app tarball and start npm install in the background.
    Uploading under an existing name replaces that app's code but keeps its settings."""
    if not _is_enabled():
        raise AppError('Node.js apps are disabled')
    if not runtime_installed():
        raise AppError('The Node.js runtime is not installed')
    os.makedirs(STATE_DIR, exist_ok=True)
    staging = tempfile.mkdtemp(prefix='.upload-', dir=APPS_DIR)
    try:
        extract_dir = os.path.join(staging, 'x')
        os.mkdir(extract_dir)
        _safe_extract(fileobj, extract_dir)
        root = _find_app_root(extract_dir)
        try:
            with open(os.path.join(root, 'package.json'), encoding='utf-8') as f:
                pkg = json.load(f)
        except (OSError, ValueError) as e:
            raise AppError(f'package.json is not valid JSON: {e}')
        if not isinstance(pkg, dict):
            raise AppError('package.json must contain a JSON object')
        name = _pick_name(name, pkg, filename)
        with _lock:
            if _busy(name):
                raise AppError(f'{name} is still installing')
            dest = os.path.join(APPS_DIR, name)
            meta = _read_meta(name)
            port = _pick_port(name, port, meta)
            replaced = os.path.isdir(dest)
            if replaced:
                _systemctl('stop', _unit(name), check=False)
                shutil.rmtree(_prev_dir(name), ignore_errors=True)
                meta.pop('prev_meta', None)
                if meta.get('status', 'ready') == 'ready':
                    # a working version is kept until the new one installed; a failed update puts it back
                    os.rename(dest, _prev_dir(name))
                    meta['prev_meta'] = dict(meta)
                else:
                    os.rename(dest, os.path.join(staging, 'old'))
            os.rename(root, dest)
            meta.update(port=port, autostart=meta.get('autostart', True), status='installing', error=None,
                        npm_install=not os.path.isdir(os.path.join(dest, 'node_modules')),
                        uploaded=time.strftime('%Y-%m-%d %H:%M:%S'))
            _write_meta(name, meta)
            _write_env(name, port)
            _start_install(name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {'name': name, 'port': port, 'replaced': replaced}


# ── npm install / build ────────────────────────────────────────────────────────

def _start_install(name):
    t = threading.Thread(target=_install_worker, args=(name,), daemon=True)
    _install_threads[name] = t
    t.start()


def _package_manager(app_dir, pkg):
    """npm, or pnpm/yarn when the project says so (packageManager field or its lockfile)."""
    declared = pkg.get('packageManager') if isinstance(pkg.get('packageManager'), str) else ''
    for pm, lock in (('pnpm', 'pnpm-lock.yaml'), ('yarn', 'yarn.lock')):
        if declared.startswith(pm + '@') or os.path.isfile(os.path.join(app_dir, lock)):
            return pm
    return 'npm'


def _install_steps(app_dir, pkg, shipped_modules):
    """[(alternatives, fatal)]: each alternative is a command; the next one runs only if the
    previous failed. Like Heroku/Render: all dependencies (dev too), then the build script."""
    npm = os.path.join(NODE_BIN, 'npm')
    corepack = os.path.join(NODE_BIN, 'corepack')
    npm_install = [npm, 'install', '--include=dev']
    if shipped_modules:
        # prebuilt: compile native addons for this machine and recreate node_modules/.bin links
        # (a tarball made on Windows has .cmd shims there, made on a PC x64 binaries)
        return [([[npm, 'rebuild']], False)]
    steps = []
    pm = _package_manager(app_dir, pkg)
    if pm == 'pnpm' and os.path.isfile(corepack):
        steps.append(([[corepack, 'pnpm', 'install', '--frozen-lockfile'],
                       [corepack, 'pnpm', 'install', '--no-frozen-lockfile'], npm_install], True))
    elif pm == 'yarn' and os.path.isfile(corepack):
        steps.append(([[corepack, 'yarn', 'install'], npm_install], True))
    elif any(os.path.isfile(os.path.join(app_dir, f)) for f in ('package-lock.json', 'npm-shrinkwrap.json')):
        # npm ci refuses a lockfile that is out of sync with package.json: then resolve again
        steps.append(([[npm, 'ci', '--include=dev'], npm_install], True))
    else:
        steps.append(([npm_install], True))
    scripts = pkg.get('scripts') if isinstance(pkg.get('scripts'), dict) else {}
    if scripts.get('build'):
        steps.append(([[npm, 'run', 'build']], True))
    return steps


def _run_steps(app_dir, steps, log):
    for alternatives, fatal in steps:
        for i, cmd in enumerate(alternatives):
            label = ' '.join([os.path.basename(cmd[0])] + cmd[1:])
            log.write(f'$ {label}\n')
            log.flush()
            env = _node_env()
            if cmd[1:3] == ['run', 'build']:
                env['NODE_ENV'] = 'production'     # production build; installs keep dev dependencies
            env['YARN_NODE_LINKER'] = 'node-modules'   # yarn 2+: a normal node_modules, no Plug'n'Play
            try:
                rc = subprocess.run(cmd, cwd=app_dir, stdout=log, stderr=subprocess.STDOUT,
                                    env=env, timeout=NPM_TIMEOUT).returncode
            except subprocess.TimeoutExpired:
                rc = 'timeout'
            if rc == 0:
                break
            log.write(f'--> {label} failed (exit {rc})\n')
            if i + 1 < len(alternatives):
                log.write('--> trying the next way\n')
        else:
            if fatal:
                raise AppError(f'{label} failed (exit {rc}), see log')
            log.write('--> continuing anyway\n')


def _install_worker(name):
    app_dir = os.path.join(APPS_DIR, name)
    meta = _read_meta(name)
    try:
        pkg = _read_pkg(app_dir)
        with open(_state_file(name, '.install.log'), 'w') as log:
            _run_steps(app_dir, _install_steps(app_dir, pkg, not meta.get('npm_install', True)), log)
            pkg = _read_pkg(app_dir)
            main, problem = _start_spec(app_dir, pkg)
            if problem:
                raise AppError(problem)
            log.write(f"Start command: {'node ' + main if main else 'npm start'}\nInstall finished.\n")
        meta = _read_meta(name)
        meta.pop('prev_meta', None)
        meta.update(status='ready', error=None)
        _write_env(name, meta['port'], main)
        _write_meta(name, meta)
        shutil.rmtree(_prev_dir(name), ignore_errors=True)
        if _is_enabled() and meta.get('autostart', True):
            _ensure_unit()
            _systemctl('enable', _unit(name))
            _restart_unit(name)
    except Exception as e:
        if _restore_previous(name, f'Update failed: {e}'):
            return
        meta = _read_meta(name)
        if meta.get('status') == 'installing':
            meta.update(status='failed', error=str(e))
        else:
            meta['error'] = str(e)
        _write_meta(name, meta)


def _restore_previous(name, why):
    """Put back the version an update replaced. False if there is none."""
    prev = _prev_dir(name)
    if not os.path.isdir(prev):
        return False
    dest = os.path.join(APPS_DIR, name)
    with _lock:
        shutil.rmtree(dest, ignore_errors=True)
        os.rename(prev, dest)
        meta = dict(_read_meta(name).get('prev_meta') or {})
        meta.update(status='ready', error=f'{why} - the previous version was put back')
        _write_meta(name, meta)
        main, _ = _start_spec(dest, _read_pkg(dest))
        _write_env(name, meta.get('port'), main)
    if _is_enabled() and meta.get('autostart', True):
        try:
            _ensure_unit()
            _restart_unit(name)
        except AppError:
            pass
    return True


def _restart_unit(name, action='restart'):
    # a unit that hit its start limit (crash loop) refuses to start until reset
    _systemctl('reset-failed', _unit(name), check=False)
    _systemctl(action, _unit(name))


# ── Actions ────────────────────────────────────────────────────────────────────

def _require_ready(name):
    _check_name(name)
    if not _is_enabled():
        raise AppError('Node.js apps are disabled')
    if _busy(name):
        raise AppError(f'{name} is still installing')
    if _read_meta(name).get('status', 'ready') != 'ready':
        raise AppError(f'{name} is not installed successfully, use Reinstall')


def start(name):
    _require_ready(name)
    _ensure_unit()
    _restart_unit(name, 'start')


def stop(name):
    _check_name(name)
    _systemctl('stop', _unit(name))


def restart(name):
    _require_ready(name)
    _ensure_unit()
    _restart_unit(name)


def set_autostart(name, enabled):
    _check_name(name)
    meta = _read_meta(name)
    meta['autostart'] = bool(enabled)
    _write_meta(name, meta)
    if _is_enabled():
        _ensure_unit()
        _systemctl('enable' if enabled else 'disable', _unit(name))


def reinstall(name):
    _check_name(name)
    if not _is_enabled():
        raise AppError('Node.js apps are disabled')
    if not runtime_installed():
        raise AppError('The Node.js runtime is not installed')
    with _lock:
        if _busy(name):
            raise AppError(f'{name} is still installing')
        _systemctl('stop', _unit(name), check=False)
        meta = _read_meta(name)
        if meta.get('npm_install', True):
            shutil.rmtree(os.path.join(APPS_DIR, name, 'node_modules'), ignore_errors=True)
        meta.update(status='installing', error=None)
        _write_meta(name, meta)
        _start_install(name)


def delete(name):
    _check_name(name)
    with _lock:
        if _busy(name):
            raise AppError(f'{name} is still installing')
        _systemctl('disable', '--now', _unit(name), check=False)
        _systemctl('reset-failed', _unit(name), check=False)
        shutil.rmtree(os.path.join(APPS_DIR, name))
        shutil.rmtree(_prev_dir(name), ignore_errors=True)
        for ext in ('.json', '.env', '.log', '.log.1', '.install.log'):
            try:
                os.remove(_state_file(name, ext))
            except OSError:
                pass


def url(name):
    """The app's address for the kiosk: its PORT, or the port it really listens on."""
    _check_name(name)
    meta = _read_meta(name)
    if not meta.get('port'):
        raise AppError(f'{name} has no port')
    state = _active_states([name]).get(name, 'unknown')
    return _url_and_note(meta, state, _listen_ports(name) if state == 'active' else None)[0]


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
    """Feature switch: start autostart apps when turned on, stop everything when turned off."""
    names = _app_names()
    if enabled:
        if not names:
            return
        _ensure_unit()
        for name in names:
            meta = _read_meta(name)
            if meta.get('status', 'ready') == 'ready' and meta.get('autostart', True) and not _busy(name):
                _systemctl('reset-failed', _unit(name), check=False)
                _systemctl('enable', '--now', _unit(name), check=False)
    else:
        for name in names:
            _systemctl('disable', '--now', _unit(name), check=False)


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
        for name in _app_names():
            _cap_log(_state_file(name, '.log'))
