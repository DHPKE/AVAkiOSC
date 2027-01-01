#!/usr/bin/env python3
"""AVAkiOSC WebAdmin - HTTP admin panel for the AVAkiOSC service"""

import glob
import hmac
import http.client
import json
import os
import re
import selectors
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import types
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import unquote, urlparse
from urllib.error import HTTPError
from urllib.request import urlopen
from xml.sax.saxutils import escape

import werkzeug.serving
import yaml
from flask import Flask, Request, Response, jsonify, request
from pythonosc.udp_client import SimpleUDPClient
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.serving import WSGIRequestHandler

import nodeapps

# For each request Werkzeug opens an epoll file, which stays open when the browser hangs up early: after some hours or
# days the WebAdmin had no files left and answered nothing. poll does the same and needs no file
werkzeug.serving.selectors = types.SimpleNamespace(**{**vars(selectors), 'DefaultSelector': selectors.PollSelector})

# From setup-avakiosc.sh, the sudo rule allows them
NTP_TOOL = '/usr/local/sbin/avakiosc-ntp'
NETWORK_TOOL = '/usr/local/sbin/avakiosc-network'
UPDATE_TOOL = '/usr/local/sbin/avakiosc-update'
UPDATE_RECORD = '/var/lib/avakiosc-install'   # the helper needs the install record; only its existence can be seen
UPDATE_PAGE = 'https://github.com/DHPKE/AvaScanPorts/releases/tag/updates'   # for people
# from setup-avakiosc.sh, for avahi-daemon; the service user may write into them
MDNS_FILES = {'osc': '/etc/avahi/services/avakiosc-osc.service', 'http': '/etc/avahi/services/avakiosc-admin.service'}
CONFIG_FILE = os.environ.get('AVAKIOSC_CONFIG', '/etc/avakiosc/config.yaml')
STATE_FILE_NAME = 'avakiosc-state.json'   # the kiosk service writes there what is on the screen
MAX_JSON_BYTES = 1024 * 1024
MAX_PICTURE_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # Node.js app tarballs may ship node_modules
MAX_SECONDS = 999999999

# What the kiosk service does when a setting is missing in the file
DEFAULTS = {
    'start_mode': 'website', 'start_url': '', 'start_app': '', 'autostart': True, 'reset_time': 0,
    'osc_bind': '0.0.0.0', 'osc_port': 9000, 'udp_text_bind': '0.0.0.0', 'udp_text_port': 9100,
    'web_bind': '0.0.0.0', 'web_port': 8080, 'web_user': 'admin', 'debug_port': 9222, 'allowed_ips': [],
    'browser_engine': 'chromium', 'display_server': 'x11', 'screen_rotation': 'normal', 'virtual_keyboard': True,
    'screensaver_enabled': True, 'screensaver_timeout': 120, 'screensaver_interval': 60,
    'hide_cursor': False, 'disable_touch': False, 'disable_keyboard': False, 'suppress_dialogs': True,
    'test_mode': False, 'always_on_top': False, 'launch_at_login': True, 'watchdog': True, 'hardware_video': True,
    'ntp_server': '', 'reload_schedules': [], 'node_apps_enabled': False,
}
SECRETS = ('web_pass', 'hmac_secret')

ALWAYS_STARTS = 'This device always starts AVAkiOSC'
ALWAYS_RUNS = 'This device always runs AVAkiOSC'
NOT_WITH_THIS_BROWSER = 'Not available with the browser of this device'


class UploadRequest(Request):
    # Spool uploads to disk next to the apps instead of /tmp, which is RAM-backed (tmpfs) on Debian 13.
    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        return tempfile.TemporaryFile(dir=nodeapps.upload_tmp_dir())


app = Flask(__name__)
app.request_class = UploadRequest
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES


def body_limit(path):
    if path == '/api/apps':
        return MAX_UPLOAD_BYTES
    return MAX_PICTURE_BYTES if path.startswith('/api/screensaver/') else MAX_JSON_BYTES


def too_large_text(path):
    if path == '/api/apps':
        return f'Upload too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)'
    if path.startswith('/api/screensaver/'):
        return f'The picture is too large, {MAX_PICTURE_BYTES // (1024 * 1024)} MB at most'
    return 'The request is too long'


DRAIN_LIMIT = 64 * 1024 * 1024


class RequestHandler(WSGIRequestHandler):
    """Refuses a body that is too large before it is sent or read. Werkzeug would read all of it first."""

    def is_too_large(self):
        length = self.headers.get('Content-Length', '')
        return length.isdigit() and int(length) > body_limit(urlparse(self.path).path)

    def drain(self):
        """Reads a body that is only somewhat too large, such as a big photo: a browser reads the answer after
        it has sent everything. Not when it waits to be asked for it, and not a huge one."""
        length = self.headers.get('Content-Length', '')
        if self.headers.get('Expect') or not length.isdigit() or int(length) > DRAIN_LIMIT:
            return
        try:
            self.connection.settimeout(10)
            left = int(length)
            while left > 0:
                read = len(self.rfile.read1(min(left, 65536)))
                if not read:
                    break
                left -= read
        except OSError:
            pass

    def handle_expect_100(self):
        if self.is_too_large():
            self.refuse()
            return False
        return super().handle_expect_100()

    def run_wsgi(self):
        if self.is_too_large():
            return self.refuse()
        return super().run_wsgi()

    def refuse(self):
        body = json.dumps({'error': too_large_text(urlparse(self.path).path)}).encode()
        self.close_connection = True
        self.drain()
        self.send_response(413)
        for name, value in (('Content-Type', 'application/json'), ('Content-Length', str(len(body))), ('Connection', 'close')):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        # a little of what is on the way already, so that the answer arrives and not only a broken connection
        try:
            self.connection.settimeout(0.5)
            for _ in range(128):
                if not self.rfile.read1(65536):
                    break
        except OSError:
            pass


_config_cache = (None, {})


def read_config():
    """The settings as they are in the file. Read again only after it changed. A damaged file is repaired."""
    global _config_cache
    info = os.stat(CONFIG_FILE)
    stamp = (CONFIG_FILE, info.st_mtime_ns, info.st_size, info.st_ino)
    known, cfg = _config_cache
    if known != stamp:
        cfg = nodeapps.load_config(CONFIG_FILE)
        _config_cache = (stamp, cfg)
    return dict(cfg)


def change_config(changes):
    return nodeapps.change_config(CONFIG_FILE, changes)


# The page asks every few seconds, on small computers: what seldom changes is only looked up now and then
_cache = {}


def cached(key, seconds, look):
    at, value = _cache.get(key, (None, None))
    if at is None or time.monotonic() - at >= seconds:
        value = look()
        _cache[key] = (time.monotonic(), value)
    return value


def short_hostname():
    return socket.gethostname().split('.')[0]


def loaded_address(value):
    """An address of the file as the kiosk service loads it"""
    try:
        return nodeapps.check_url(value)
    except nodeapps.AppError:
        return 'https://example.com'   # DEFAULT_CONFIG of avakiosc.py


def settings(cfg):
    """Every setting with the value that counts, without the secrets"""
    result = {**DEFAULTS, **{key: value for key, value in cfg.items() if value is not None and key not in SECRETS}}
    for key, default in DEFAULTS.items():
        if isinstance(default, bool):
            result[key] = bool(result[key])
    result['launch_at_login'] = True   # the service is started with the device
    result['mdns_name'] = cfg.get('mdns_name') or short_hostname()
    result['allowed_ips'] = nodeapps.ip_list(result['allowed_ips'])
    result['start_url'] = loaded_address(result['start_url'])
    if not nodeapps.has_video_decoder():
        result['hardware_video'] = True   # the browser decides: nothing here is switched off
    return result


def send_osc(command, *args):
    cfg = read_config()
    client = SimpleUDPClient(
        cfg.get('osc_bind') if cfg.get('osc_bind') not in ('0.0.0.0', '', None) else '127.0.0.1',
        cfg.get('osc_port', 9000)
    )
    client.send_message(f"/{command}", list(args))


def restart_avakiosc_service():
    # Relies on the NOPASSWD sudoers rule installed by setup-avakiosc.sh
    subprocess.run(['sudo', 'systemctl', 'restart', 'avakiosc.service'], check=False)


def restart_apps():
    """The apps that start with AVAkiOSC start anew with it, as in the desktop app"""
    try:
        restart_autostart = getattr(nodeapps, 'restart_autostart', None)
        if restart_autostart:
            return restart_autostart()
        for entry in nodeapps.list_apps():
            if entry['autostart'] and entry['status'] == 'ready':
                try:
                    nodeapps.restart(entry['name'])
                except nodeapps.AppError as e:
                    print(f"Restart {entry['name']}: {e}", flush=True)
    except (nodeapps.AppError, OSError, subprocess.SubprocessError) as e:
        print(f'Restart the apps: {e}', flush=True)


def restart_all():
    restart_apps()
    restart_avakiosc_service()


def run_root_tool(tool, *args):
    if not os.path.exists(tool):
        raise nodeapps.AppError(missing_tool_text(tool))
    try:
        r = subprocess.run(['sudo', '-n', tool, *args], capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise nodeapps.AppError(f'{os.path.basename(tool)} did not finish in time')
    if r.returncode:
        raise nodeapps.AppError((r.stderr or r.stdout).strip() or f'{os.path.basename(tool)} failed')
    return r.stdout


def missing_tool_text(tool):
    return f'Run get-avakiosc.sh --update on the device first: it brings {os.path.basename(tool)}, which is needed for this'


def run_ntp_tool(*args):
    """'set' and the time server of systemd-timesyncd (an empty one brings back those of the installation), or 'sync'"""
    run_root_tool(NTP_TOOL, *args)


def mdns_service(kind, name, cfg):
    """What avahi-daemon tells the network: the same as the desktop app"""
    if kind == 'osc':
        title, transport, port = f'AVAkiOSC ({name})', '_osc._udp', cfg.get('osc_port', 9000)
        texts = [f"udp_text_port={cfg.get('udp_text_port', 9100)}", 'app=avakiosc', 'version=2']
    else:
        title, transport, port = f'AVAkiOSC Admin ({name})', '_http._tcp', cfg.get('web_port', 8080)
        texts = ['path=/', 'app=avakiosc']
    records = ''.join(f'<txt-record>{escape(text)}</txt-record>' for text in texts)
    return ('<?xml version="1.0" standalone="no"?>\n<!DOCTYPE service-group SYSTEM "avahi-service.dtd">\n'
            f'<service-group><name>{escape(title)}</name>'
            f'<service><type>{transport}</type><port>{int(port)}</port>{records}</service></service-group>\n')


def announce(cfg):
    """Writes the name and ports for mDNS. avahi-daemon notices a changed file by itself."""
    for kind, path in MDNS_FILES.items():
        text = mdns_service(kind, cfg.get('mdns_name') or short_hostname(), cfg)
        try:
            with open(path, 'r+') as f:
                if f.read() != text:
                    f.seek(0)
                    f.write(text)
                    f.truncate()
        except OSError as e:
            print(f'mDNS: {e}', flush=True)


def is_announced():
    return os.path.exists('/run/avahi-daemon/socket') and all(os.path.exists(path) for path in MDNS_FILES.values())


def is_answering(address):
    """Reads the answer to its end, as a server may not clean up after somebody who hangs up before"""
    try:
        try:
            with urlopen(address, timeout=10) as answer:
                answer.read()
        except HTTPError as e:   # it asks for the password
            with e:
                e.read()
        return True
    except (OSError, http.client.HTTPException):
        return False


def answer_watchdog(cfg):
    """systemd starts the WebAdmin again when it does not answer its own requests"""
    bind = cfg.get('web_bind', '0.0.0.0')
    address = f"http://{'127.0.0.1' if bind in ('0.0.0.0', '', None) else bind}:{cfg.get('web_port', 8080)}/"
    while True:
        if is_answering(address):
            nodeapps.sd_notify('WATCHDOG=1')
        time.sleep(15)


def is_clock_synchronized():
    try:
        out = subprocess.check_output(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return {'yes': True, 'no': False}.get(out.strip())


def get_service_restarts():
    """How often systemd had to start the kiosk again since it was last started on purpose"""
    try:
        out = subprocess.check_output(['systemctl', 'show', '-p', 'NRestarts', '--value', 'avakiosc.service'], text=True, timeout=3)
        return int(out.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def get_ip_addresses():
    """IPv4 only, as the desktop app: an IPv6 address would need brackets in every address made with it"""
    try:
        out = subprocess.check_output(['hostname', '-I'], text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return []
    return [ip for ip in out.split() if re.fullmatch(r'(\d{1,3}\.){3}\d{1,3}', ip) and not ip.startswith('127.')]


def is_wpe(cfg):
    return cfg.get('browser_engine', 'chromium') == 'wpe'


def is_wayland(cfg):
    """Chromium on the Cage compositor instead of X11"""
    return not is_wpe(cfg) and cfg.get('display_server', 'x11') == 'wayland'


def has_x11(cfg):
    return not is_wpe(cfg) and not is_wayland(cfg)


def has_keyboard(cfg):
    """The on-screen keyboard needs X11, and is only installed for a touchscreen"""
    return has_x11(cfg) and shutil.which('onboard') is not None


def can_block_input():
    """The kiosk service blocks a device with its file 'inhibited', which Linux has since 5.11"""
    devices = glob.glob('/sys/class/input/input*')
    if devices:
        return any(os.path.exists(os.path.join(device, 'inhibited')) for device in devices)
    return tuple(int(number) for number in re.findall(r'\d+', os.uname().release)[:2]) >= (5, 11)


def features(cfg):
    """True, or why this device does not have it. The same names as in the desktop app."""
    result = dict.fromkeys(('launch_at_login', 'quit', 'always_on_top', 'hide_cursor', 'disable_touch', 'disable_keyboard',
                            'screensaver', 'rotation', 'keyboard', 'network', 'hardware_video', 'install_node', 'update'), True)
    result.update(launch_at_login=ALWAYS_STARTS, quit=ALWAYS_RUNS)
    if not has_x11(cfg):
        result.update(always_on_top='There are no other windows on this device', keyboard=NOT_WITH_THIS_BROWSER)
    elif not has_keyboard(cfg):
        result['keyboard'] = 'Not installed, because no touchscreen was connected'
    if is_wpe(cfg):
        result['hide_cursor'] = NOT_WITH_THIS_BROWSER
    if not can_block_input():
        result.update(dict.fromkeys(('disable_touch', 'disable_keyboard'), 'The system of this device is too old for this'))
    if not (has_x11(cfg) and nodeapps.has_video_decoder()):
        result['hardware_video'] = 'The browser decides this by itself here'
    if not os.path.exists(NETWORK_TOOL):
        result['network'] = missing_tool_text(NETWORK_TOOL)
    if not os.path.exists(UPDATE_TOOL):
        result['update'] = missing_tool_text(UPDATE_TOOL)
    elif not os.path.isdir(UPDATE_RECORD):
        result['update'] = 'This kiosk was installed without an install record: update it with get-avakiosc.sh --update'
    if not re.match(r'x86_64|amd64|aarch64|arm64|armv7', os.uname().machine):   # see install-node.sh
        result['install_node'] = 'Node.js is not available for the processor of this device'
    return result


# Settings that switch a feature on
FEATURE_OF = {'hide_cursor': 'hide_cursor', 'disable_touch': 'disable_touch', 'disable_keyboard': 'disable_keyboard',
              'always_on_top': 'always_on_top', 'hardware_video': 'hardware_video', 'screensaver_enabled': 'screensaver'}


def check_available(cfg, key, value):
    """Refuses to switch on what this device does not have. What is on already may be sent again."""
    if key == 'launch_at_login' and not value:
        raise nodeapps.AppError(ALWAYS_STARTS)
    if value and key in FEATURE_OF and not settings(cfg)[key]:
        reason = features(cfg)[FEATURE_OF[key]]
        if reason is not True:
            raise nodeapps.AppError(reason)


def running_commands():
    """The command lines of all programs, without starting one to look for them"""
    for path in glob.glob('/proc/[0-9]*/cmdline'):
        try:
            with open(path, 'rb') as f:
                yield f.read().split(b'\0')
        except OSError:
            pass   # ended just now


def is_running(program):
    def names(command):
        is_script = os.path.basename(command[0]).startswith(b'python')   # the program is the script then
        return [os.path.basename(part) for part in command[:2 if is_script else 1]]
    return any(program.encode() in names(command) for command in running_commands())


def is_video_decoder_used():
    """Whether the browser was started with it. The kiosk service leaves it out when it crashed."""
    # Chromium writes its command line anew: one text with spaces
    pattern = re.compile(rb'(?:^| )--enable-features=[^ ]*AcceleratedVideoDecoder,PreferV4L2')
    return any(pattern.search(b' '.join(command)) for command in running_commands())


def is_chrome_active(cfg):
    if is_wpe(cfg):
        return is_running('cog')
    try:
        with socket.create_connection(('127.0.0.1', cfg.get('debug_port', 9222)), timeout=0.3):
            return True
    except OSError:
        return False


def devtools(cfg, what):
    with urlopen(f"http://127.0.0.1:{int(cfg.get('debug_port', 9222))}/json{what}", timeout=2) as r:
        return json.load(r)


def read_service_state():
    """{url, screen} as the kiosk service wrote it, None without the file"""
    run = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'   # avakiosc.py has the same expression
    try:
        with open(os.path.join(run if os.path.isdir(run) else os.path.expanduser('~/.cache'), STATE_FILE_NAME), encoding='utf-8') as f:
            found = json.load(f)
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) and 'screen' in found else None


def typed_address(url):
    """The address as a person would type it: of a stream not that of the player, and never the test picture"""
    if not isinstance(url, str) or not url or url.startswith('data:'):
        return None
    if re.match(r'(file://|http://127\.0\.0\.1:\d+/)[^?]*player\.html\?', url):
        return unquote(url.split('?', 1)[1])
    return url


def look_at_browser(cfg):
    """(url, screen) from the browser itself, for a kiosk service that does not write them down"""
    if is_wpe(cfg):
        return None, 'test' if cfg.get('test_mode') else 'page'
    try:
        pages = [target.get('url', '') for target in devtools(cfg, '') if target.get('type') == 'page']
    except (OSError, ValueError):
        return None, None
    if not pages:
        return None, None
    if pages[0].startswith('data:'):
        return None, 'test'
    if pages[0] == 'about:blank':
        return pages[0], 'black'
    if re.match(r'file://[^?]*/screensaver\.html', pages[0]):
        return home_address(cfg), 'screensaver'
    return typed_address(pages[0]), 'page'


def shown(cfg):
    state = read_service_state()
    if state is None:
        return look_at_browser(cfg)
    return typed_address(state.get('url')), state.get('screen')


def home_address(cfg):
    """For an app it takes several systemctl calls"""
    key = ('home', cfg.get('start_mode'), cfg.get('start_app'), cfg.get('start_url'))
    return cached(key, 10, lambda: loaded_address(nodeapps.home_url(cfg)))


def browser_program(cfg):
    try:
        return shlex.split(cfg.get('chrome_cmd_template') or 'chromium')[0]
    except (ValueError, IndexError):
        return 'chromium'


_browser_names = {}


def browser_name(cfg):
    """Such as 'Chromium 148'. Looked up once, and again after an update of the browser."""
    program = 'cog' if is_wpe(cfg) else browser_program(cfg)
    files = []
    # the program is often only a script
    for path in (shutil.which(program), '/usr/lib/chromium/chromium', '/usr/lib/chromium-browser/chromium-browser'):
        try:
            files.append(os.stat(path).st_mtime_ns if path else 0)
        except OSError:
            files.append(0)
    key = (program, *files)
    if key not in _browser_names:
        name = 'WPE WebKit' if is_wpe(cfg) else 'Google Chrome' if 'google-chrome' in program else 'Chromium'
        version = read_browser_version(cfg, program)
        if not version:
            return name
        _browser_names[key] = f'{name} {version}'
    return _browser_names[key]


def read_browser_version(cfg, program):
    if not is_wpe(cfg):
        try:
            return re.search(r'/(\d+)', devtools(cfg, '/version')['Browser'])[1]   # without starting a program
        except (OSError, ValueError, KeyError, TypeError):
            pass
    # a program that does not tell it is not asked again with every request
    return cached(('version', program), 600, lambda: program_version(program, is_wpe(cfg)))


def program_version(program, is_cog):
    try:
        out = subprocess.run([program, '--version'], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r'WPE\D*?(\d+\.\d+)' if is_cog else r'(\d+)\.\d+\.\d+', out)
    return found[1] if found else None


VALID_ROTATIONS = {'normal', 'left', 'right', 'inverted'}
# wlr-randr counts counter-clockwise, like "left" of xrandr. The same as in avakiosc.py
WAYLAND_ROTATION = {'normal': 'normal', 'left': '90', 'inverted': '180', 'right': '270'}


def get_xrandr_output(option='--query'):
    try:
        out = subprocess.check_output(['xrandr', option], text=True, timeout=3)
        for line in out.splitlines():
            if ' connected' in line:
                return line.split()[0]
    except Exception:
        pass
    return None


def apply_rotation(rotation):
    output = get_xrandr_output()
    if not output:
        raise RuntimeError('No connected display output found')
    subprocess.run(['xrandr', '--output', output, '--rotate', rotation], check=True, timeout=5)
    nodeapps.apply_touch_rotation(rotation)


def apply_wayland_rotation(cfg, rotation):
    """On Cage, in the Wayland session of the kiosk user. The touch input follows the output."""
    env = os.environ.copy()
    env['XDG_RUNTIME_DIR'] = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    env['WAYLAND_DISPLAY'] = cfg.get('wayland_display') or 'wayland-0'
    env.pop('DISPLAY', None)
    listing = subprocess.check_output(['wlr-randr'], env=env, text=True, timeout=5)
    outputs = [line.split()[0] for line in listing.splitlines() if line and not line[0].isspace()]
    if not outputs:
        raise RuntimeError('No connected display output found')
    for output in outputs:
        subprocess.run(['wlr-randr', '--output', output, '--transform', WAYLAND_ROTATION[rotation]], env=env, check=True, timeout=5)


def is_onboard_running():
    return is_running('onboard')


def start_onboard():
    if is_onboard_running():
        return
    env = os.environ.copy()
    # Join the kiosk X session's real D-Bus session bus so onboard's AT-SPI focus
    # detection actually sees Chromium's accessibility events (instead of spawning
    # its own isolated private bus when DBUS_SESSION_BUS_ADDRESS is unset).
    bus_path = f"/run/user/{os.getuid()}/bus"
    if os.path.exists(bus_path):
        env['DBUS_SESSION_BUS_ADDRESS'] = f"unix:path={bus_path}"
    onboard = subprocess.Popen(['onboard'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    threading.Thread(target=onboard.wait, daemon=True).start()  # collects it when it ends


def stop_onboard():
    subprocess.run(['pkill', '-x', 'onboard'], check=False)


def same_secret(given, expected):
    """Compares a login value in constant time; a missing one never matches."""
    if given is None or expected is None:
        return False
    return hmac.compare_digest(str(given).encode(), str(expected).encode())


_login_missing = set()   # reported once


def login(cfg):
    """A file without user name or password lets nobody in: the web admin sets up the network and installs
    programs, and admin / changeme is known to everybody."""
    user, password = cfg.get('web_user'), cfg.get('web_pass')
    missing = tuple(key for key, value in (('web_user', user), ('web_pass', password)) if value is None)
    if missing and missing not in _login_missing:
        _login_missing.add(missing)
        print(f'Nobody can log in: add {" and ".join(missing)} to {CONFIG_FILE}, such as "web_pass: your password"', flush=True)
    return user, password


@app.before_request
def refuse_other_sites():
    """A browser sends the saved login along with requests of other pages too: those may not change anything"""
    origin = request.headers.get('Origin')
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and origin is not None \
            and urlparse(origin).netloc != request.host:
        return jsonify({'error': 'Request from another site refused'}), 403
    if (request.content_length or 0) > body_limit(request.path):
        raise RequestEntityTooLarge()


@app.after_request
def forget_what_may_have_changed(response):
    if request.method != 'GET':
        _cache.clear()
    return response


def require_auth(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        user, password = login(read_config())
        auth = request.authorization
        if not auth or not same_secret(auth.username, user) or not same_secret(auth.password, password):
            answer = jsonify({'error': 'Wrong user name or password'}) if request.path.startswith('/api/') else Response('Unauthorized')
            answer.status_code = 401
            answer.headers['WWW-Authenticate'] = 'Basic realm="AVAkiOSC Admin"'
            return answer
        return handler(*args, **kwargs)
    return wrapped


def read_body(limit):
    """The body, also of a request that does not say how long it is"""
    chunks, size = [], 0
    while size <= limit:
        chunk = request.stream.read(min(65536, limit + 1 - size))
        if not chunk:
            return b''.join(chunks)
        chunks.append(chunk)
        size += len(chunk)
    raise RequestEntityTooLarge()


def json_body(is_optional=False):
    data = read_body(MAX_JSON_BYTES)
    if is_optional and not data.strip():
        return {}
    def refuse(constant):   # NaN and Infinity are not JSON
        raise ValueError(constant)
    try:
        body = json.loads(data, parse_constant=refuse)
    except (ValueError, RecursionError):
        raise nodeapps.AppError('The request is not valid JSON')
    if not isinstance(body, dict):
        raise nodeapps.AppError('The request must be a JSON object')
    return body


PAGE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AVAkiOSC</title>
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230b6a63'/%3E%3Cg fill='%23fff' stroke='%23fff' stroke-width='2'%3E%3Cpath d='M16 16L7 7M16 16l5-10M16 16l11-2M16 16l7 9M16 16l-6 8'/%3E%3Crect x='9' y='11' width='14' height='10' rx='2'/%3E%3Ccircle cx='7' cy='7' r='1.6'/%3E%3Ccircle cx='21' cy='6' r='1'/%3E%3Ccircle cx='27' cy='14' r='1'/%3E%3Ccircle cx='23' cy='25' r='1.6'/%3E%3Ccircle cx='10' cy='24' r='1'/%3E%3C/g%3E%3Cpath d='M14 13v6l5-3z' fill='%230b6a63'/%3E%3C/svg%3E">
  <style>
    /*
     * The look of AvaScan: dark, after Apple's Human Interface Guidelines, with a source-list sidebar and a title bar.
     * One page for the desktop app and the Linux kiosk. app/webadmin.py has a copy of this file,
     * written by scripts/sync-webadmin.js.
     */
    :root {
      color-scheme: dark;
      --font: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI Variable Text", "Segoe UI", Inter, Ubuntu, system-ui, sans-serif;
      --mono: "SF Mono", ui-monospace, Menlo, "Cascadia Mono", Consolas, "DejaVu Sans Mono", monospace;
      /* Fills carry white text; the lighter blue and red are for text on dark */
      --blue: #0071e3; --blue-text: #6cb6ff; --green: #30d158; --orange: #ff9f0a; --red: #d70015; --red-text: #ff6961;
      --label: rgba(255, 255, 255, .88); --label-secondary: rgba(235, 235, 245, .65); --mark: rgba(235, 235, 245, .35);
      --separator: rgba(255, 255, 255, .08); --fill: rgba(120, 120, 128, .24); --fill-secondary: rgba(120, 120, 128, .16); --fill-hover: rgba(255, 255, 255, .05);
      --bg-window: #1c1c1e; --bg-sidebar: #232325; --bg-elevated: #2c2c2e; --bg-control: #3a3a3c;
      --radius: 10px; --toolbar-height: 52px; --sidebar-width: 232px;
    }
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    [hidden] { display: none !important; }
    body {
      display: grid; grid-template-columns: var(--sidebar-width) minmax(0, 1fr); height: 100vh; height: 100dvh; overflow: hidden;
      background: var(--bg-window); color: var(--label); font: 13px/1.4 var(--font); -webkit-font-smoothing: antialiased;
    }
    button, input, select, textarea { font: inherit; color: inherit; }
    button { border: 0; background: none; }
    a { color: var(--blue-text); }
    code, .mono { font-family: var(--mono); font-size: 12px; }
    ::placeholder { color: var(--label-secondary); opacity: 1; }
    :focus-visible { outline: 2px solid var(--blue-text); outline-offset: 1px; }
    .symbol { width: 16px; height: 16px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }

    /* Sidebar */
    .sidebar { display: flex; flex-direction: column; min-height: 0; background: var(--bg-sidebar); border-right: 1px solid rgba(0, 0, 0, .5); }
    .brand { display: flex; align-items: center; gap: 8px; flex: none; height: var(--toolbar-height); padding: 0 16px; font-size: 14px; font-weight: 600; letter-spacing: -.01em; }
    .brand svg { width: 22px; height: 22px; }
    .source-list { flex: 1; overflow-y: auto; padding: 0 10px 12px; }
    .source-list h2 { margin: 10px 0 2px; padding: 3px 8px; color: var(--label-secondary); font-size: 11px; font-weight: 600; }
    .source-list a { display: flex; align-items: center; gap: 8px; height: 28px; padding: 0 8px; border-radius: 6px; color: inherit; text-decoration: none; }
    .source-list a:hover { background: var(--fill-hover); }
    .source-list a[aria-current] { background: var(--fill); }
    .source-list a:focus-visible { outline-offset: -2px; }
    .source-list .symbol { color: var(--blue-text); }
    .sidebar-footer { display: flex; align-items: center; gap: 8px; padding: 10px 16px; border-top: 1px solid var(--separator); color: var(--label-secondary); font-size: 11px; }
    .dot { width: 8px; height: 8px; flex: none; border-radius: 50%; background: var(--mark); }
    .dot.active { background: var(--green); }

    /* Title bar */
    main { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
    .toolbar { display: flex; align-items: center; gap: 10px; flex: none; height: var(--toolbar-height); padding: 0 20px; border-bottom: 1px solid var(--separator); }
    .toolbar h1 { font-size: 15px; font-weight: 600; white-space: nowrap; }
    .subtitle { color: var(--label-secondary); font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .nav-toggle, .nav-backdrop { display: none; }

    /* A page: groups of rows with the name on the left and the control on the right */
    .view { flex: 1; overflow: auto; min-height: 0; padding: 20px 20px 72px; }
    .view > section { max-width: 820px; }
    .view h3 { margin: 20px 16px 6px; color: var(--label-secondary); font-size: 12px; font-weight: 600; }
    .view section > h3:first-child { margin-top: 0; }
    .group { border-radius: var(--radius); background: var(--bg-elevated); }
    .group > * + *, .part > * + * { border-top: 1px solid var(--separator); }
    .row { display: flex; align-items: center; gap: 6px 16px; min-height: 42px; padding: 6px 16px; }
    .row > :first-child { flex: 1 1 180px; min-width: 0; font-weight: 500; overflow-wrap: anywhere; }
    .row small, .note { display: block; color: var(--label-secondary); font-size: 11px; font-weight: 400; }
    .row > .value { flex: 0 1 auto; min-width: 0; text-align: right; overflow-wrap: anywhere; color: var(--label-secondary); }
    .row > .control { flex: 0 1 380px; min-width: 0; display: flex; align-items: center; justify-content: flex-end; gap: 8px; }
    .note { padding: 6px 16px 0; }
    .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .group > .actions { padding: 8px 16px; }
    .save { margin-top: 12px; justify-content: flex-end; }
    .muted { color: var(--label-secondary); font-size: 12px; }

    /* Controls */
    .btn { height: 28px; padding: 0 14px; border-radius: 7px; background: var(--bg-control); font-weight: 500; white-space: nowrap; }
    .btn:hover { background: #48484a; }
    .btn-primary { background: var(--blue); color: white; }
    .btn-primary:hover { background: #0068d1; }
    .btn-danger { color: var(--red-text); }
    .btn-danger:hover { background: var(--red); color: white; }
    .btn:disabled { background: var(--fill-secondary); color: var(--label-secondary); opacity: .7; }
    .btn[aria-pressed=true] { background: var(--green); color: black; }
    .icon-button { place-items: center; width: 30px; height: 28px; flex: none; border-radius: 7px; color: var(--label-secondary); }
    .icon-button:hover { background: var(--fill-secondary); color: var(--label); }
    .end { margin-left: auto; }
    input:not([type=checkbox]):not([type=radio]), select, textarea { width: 100%; min-width: 0; height: 28px; padding: 0 8px; border: 0; border-radius: 6px; background: var(--fill); }
    select option { background: var(--bg-elevated); }
    input[type=file] { padding: 2px; }
    input[type=file]::file-selector-button { height: 24px; margin-right: 8px; padding: 0 10px; border: 0; border-radius: 5px; background: var(--bg-control); color: inherit; font: inherit; font-weight: 500; }
    input[type=number].short { width: 100px; flex: none; }
    input[type=time] { width: 100px !important; flex: none; }
    textarea { height: 90px !important; padding: 6px 8px !important; resize: vertical; font: 12px var(--mono); }
    .switch { appearance: none; flex: none; position: relative; width: 38px; height: 22px; border-radius: 11px; background: var(--fill); transition: background .2s; }
    .switch::after { content: ''; position: absolute; top: 2px; left: 2px; width: 18px; height: 18px; border-radius: 50%; background: white; transition: transform .2s; }
    .switch:checked { background: var(--green); }
    .switch:checked::after { transform: translateX(16px); }
    .switch:disabled { opacity: .5; }
    .segments { display: inline-flex; gap: 2px; flex: none; padding: 2px; border-radius: 8px; background: var(--fill-secondary); }
    .segments label { position: relative; }
    .segments input { position: absolute; inset: 0; opacity: 0; }
    .segments span, .seg { display: flex; align-items: center; height: 26px; padding: 0 14px; border-radius: 6px; color: var(--label-secondary); font-weight: 500; }
    .segments span:hover, .seg:hover { color: var(--label); }
    .segments input:checked + span, .seg.active { background: #636366; color: var(--label); }
    .segments input:focus-visible + span { outline: 2px solid var(--blue-text); }

    /* Schedules */
    .days { display: flex; flex-wrap: wrap; gap: 4px; }
    .day { min-width: 38px; height: 26px; border-radius: 6px; background: var(--fill); color: var(--label-secondary); }
    .day[aria-pressed=true] { background: var(--blue); color: white; font-weight: 600; }

    /* Apps */
    summary { padding: 11px 16px; font-weight: 500; }
    details > .part { border-top: 1px solid var(--separator); }
    .app { padding: 12px 16px; }
    .project { margin-top: 20px; }
    .project .row { padding-inline: 0; }
    .app-head { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; margin-bottom: 8px; }
    .app-head > * { min-width: 0; overflow-wrap: anywhere; } /* long words of an app, such as an address */
    .app-head strong { font-size: 13px; font-weight: 600; }
    .pill { padding: 0 8px; border-radius: 10px; background: var(--fill-secondary); color: var(--label-secondary); font-size: 11px; }
    .pill.ok { background: var(--green); color: black; }
    .pill.warn { background: var(--orange); color: black; }
    .pill.bad { background: var(--red); color: white; }
    .app-err, .app-note { margin-bottom: 8px; color: var(--orange); font-size: 12px; overflow-wrap: anywhere; }
    .app-err { color: var(--red-text); }
    .app-panel { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--separator); }
    .view .app-panel h3 { margin: 14px 0 6px; }
    .view .app-panel h3:first-child { margin-top: 0; }
    .data-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 10px; }
    .field { min-width: 0; overflow-wrap: anywhere; }
    .field label { display: block; margin-bottom: 3px; }
    .field label, .field small { color: var(--label-secondary); font-size: 12px; }
    .log-box { max-height: 320px; margin: 8px 0; padding: 8px 12px; overflow: auto; border-radius: var(--radius); background: var(--bg-elevated); font: 12px/1.6 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }
    .app .log-box { background: var(--bg-window); }
    .outputs { width: 100%; border-collapse: collapse; }
    .outputs td { height: 28px; padding: 4px 8px 4px 0; border-top: 1px solid var(--separator); overflow-wrap: anywhere; }

    /* Commands */
    .command { padding: 8px 16px; }
    .command strong { font-weight: 500; }
    .lines { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
    .copy { display: inline-flex; align-items: center; gap: 10px; max-width: 100%; min-height: 28px; padding: 3px 10px; border-radius: 6px; background: var(--fill); text-align: left; }
    .copy:hover { background: var(--bg-control); }
    .copy code { overflow-wrap: anywhere; }
    .copy span { color: var(--label-secondary); font-size: 11px; white-space: nowrap; }
    .copy .symbol { width: 14px; height: 14px; color: var(--blue-text); }

    #toast {
      position: fixed; bottom: 20px; left: 50%; z-index: 9; width: max-content; max-width: min(560px, calc(100vw - 32px)); padding: 10px 16px; overflow-wrap: anywhere; transform: translateX(-50%);
      border: 1px solid rgba(255, 255, 255, .1); border-radius: var(--radius); background: var(--bg-control); box-shadow: 0 8px 30px rgba(0, 0, 0, .45); opacity: 0; visibility: hidden; transition: opacity .2s, visibility .2s;
    }
    #toast.show { opacity: 1; visibility: visible; }
    #toast.error { background: var(--red); color: white; }

    input:not([type=checkbox]):disabled, select:disabled, textarea:disabled, .seg:disabled, .copy:disabled { opacity: .5; }
    .copy:disabled:hover { background: var(--fill); }
    .command .reason { display: block; }

    .add { margin-top: 8px; }
    p.note[data-why], #net-none { padding: 0 16px 6px; }
    .intro { margin: 0 16px 12px; }
    #net-trial { max-width: 820px; margin-bottom: 20px; }
    #room-runtime { margin-bottom: 20px; }
    #net-prefix { width: 70px; }
    .schedule, #saver-backgrounds { flex-wrap: wrap; }
    .schedule select { width: auto; }
    /* A sentence that says what went wrong needs the width */
    .row > .value.bad { color: var(--red-text); }
    #upd-progress { width: 100%; max-width: 240px; accent-color: var(--blue); }
    #saver-logo { max-width: 120px; max-height: 36px; border-radius: 4px; background: #000; }
    #saver-backgrounds { justify-content: flex-start; gap: 12px; }
    .background { position: relative; flex: none !important; }
    .background img { display: block; width: 160px; height: 100px; object-fit: cover; border-radius: 6px; }
    .background .btn { position: absolute; top: 6px; right: 6px; }

    ::-webkit-scrollbar { width: 10px; height: 10px; }
    ::-webkit-scrollbar-thumb { border: 3px solid transparent; border-radius: 5px; background: rgba(255, 255, 255, .2) padding-box; }
    ::-webkit-scrollbar-corner { background: transparent; }

    /* Narrow windows: the sidebar slides in */
    @media (max-width: 900px) {
      body { grid-template-columns: minmax(0, 1fr); }
      .toolbar { padding: 0 10px; }
      .nav-toggle { display: grid; }
      .sidebar { position: fixed; z-index: 5; inset: 0 auto 0 0; width: min(280px, 85vw); visibility: hidden; transform: translateX(-100%); transition: transform .2s ease, visibility .2s; }
      .nav-open .sidebar { visibility: visible; transform: none; box-shadow: 0 8px 30px rgba(0, 0, 0, .45); }
      .nav-open .nav-backdrop { display: block; position: fixed; z-index: 4; inset: 0; background: rgba(0, 0, 0, .4); }
    }
    /* Phones: the control below its name */
    @media (max-width: 640px) {
      .view { padding: 12px 12px 72px; }
      .row { flex-wrap: wrap; }
      .row:has(> .value) { flex-wrap: nowrap; }
      .row:has(> .value) > :first-child { flex-basis: 90px; }
      .row:has(> .value.bad) { flex-wrap: wrap; }
      .row > .value.bad { flex-basis: 100%; text-align: left; }
      .row > .control { flex: 1 1 100%; justify-content: flex-start; }
    }
    @media (pointer: coarse) {
      .btn, .copy, .day, .segments span, .seg, .source-list a, input:not([type=checkbox]):not([type=radio]), select { height: auto; min-height: 40px; }
      input[type=file]::file-selector-button { height: 34px; }
      .icon-button { width: 40px; height: 40px; }
      input, select, textarea { font-size: 16px !important; } /* smaller text makes iOS zoom in on focus */
    }
    @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
  </style>
</head>
<body>

<aside class="sidebar" id="sidebar">
  <div class="brand"><svg viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="7" fill="#0b6a63"/><g fill="#fff" stroke="#fff" stroke-width="2"><path d="M16 16L7 7M16 16l5-10M16 16l11-2M16 16l7 9M16 16l-6 8"/><rect x="9" y="11" width="14" height="10" rx="2"/><circle cx="7" cy="7" r="1.6"/><circle cx="21" cy="6" r="1"/><circle cx="27" cy="14" r="1"/><circle cx="23" cy="25" r="1.6"/><circle cx="10" cy="24" r="1"/></g><path d="M14 13v6l5-3z" fill="#0b6a63"/></svg>AVAkiOSC</div>
  <nav class="source-list" aria-label="Pages">
    <h2>Show</h2>
    <a href="#kiosk"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>Kiosk</a>
    <a href="#apps"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg>Apps</a>
    <a href="#roomwire"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 21V5l9-2v18M13 6h6v15M2 21h20M9.5 12v1"/></svg>Roomwire</a>
    <a href="#startup"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v9M6.3 7a8 8 0 1 0 11.4 0"/></svg>Startup</a>
    <a href="#schedule"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>Schedule</a>
    <h2>Device</h2>
    <a href="#display"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2"/></svg>Display and input</a>
    <a href="#network"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c5 5 5 13 0 18M12 3c-5 5-5 13 0 18"/></svg>Network</a>
    <a href="#system"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="3"/><circle cx="8" cy="17" r="3"/></svg>System</a>
    <h2>Control</h2>
    <a href="#commands"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6l5 6-5 6M12 18h8"/></svg>Commands</a>
  </nav>
  <footer class="sidebar-footer"><span class="dot" id="hdr-dot"></span><span id="hdr-status">connecting…</span></footer>
</aside>
<div class="nav-backdrop" onclick="toggleMenu(false)"></div>

<main>
  <header class="toolbar">
    <button class="icon-button nav-toggle" id="nav-toggle" aria-label="Pages" aria-controls="sidebar" aria-expanded="false" onclick="toggleMenu()"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>
    <h1 id="view-title"></h1>
    <span class="subtitle" id="hdr-hostname"></span>
  </header>
  <div class="view" id="view">
  <div class="group" id="net-trial" role="status" hidden>
    <div class="row"><span><span id="net-trial-title"></span><small id="net-trial-text"></small></span><div class="control" id="net-trial-buttons"><button class="btn" onclick="endTrial('undo')">Undo</button><button class="btn btn-primary" onclick="endTrial('keep')">Keep</button></div></div>
  </div>

  <section data-page="kiosk">
    <div class="group">
      <div class="row"><span>On screen now</span><span class="value" id="status-url">—</span></div>
      <div class="row"><span>Start page</span><span class="value" id="status-home">—</span></div>
      <div class="row"><span>Returns to the start page</span><span class="value" id="status-reset">—</span></div>
      <div class="row"><span>Browser</span><span class="value" id="status-engine">—</span></div>
    </div>
    <h3>Control</h3>
    <div class="group">
      <div class="row"><label for="nav-url">Open a page or stream</label><form class="control" onsubmit="sendNav();return false"><input type="text" inputmode="url" autocapitalize="off" spellcheck="false" id="nav-url" placeholder="https://…" autocomplete="off"><button class="btn btn-primary">Open</button></form></div>
      <div class="actions">
        <button class="btn" onclick="cmd('home', 'Start page')">Start page</button>
        <button class="btn" onclick="cmd('reload', 'Loading again')">Reload</button>
        <button class="btn" onclick="cmd('stop', 'The screen is black')">Black screen</button>
        <button class="btn btn-danger end" onclick="clearBrowser()">Clear browser data…</button>
      </div>
    </div>
  </section>

  <section data-page="apps" hidden>
    <div class="group">
      <div class="row"><label for="apps-toggle">Run apps<small id="apps-runtime"></small><small data-why="install_node" hidden></small></label><span class="actions"><span data-feature="install_node"><button class="btn" id="apps-runtime-btn" hidden onclick="installRuntime()">Install Node.js</button></span><input type="checkbox" role="switch" class="switch" id="apps-toggle" onchange="setAppsEnabled(this.checked)"></span></div>
    </div>
    <pre class="log-box" id="apps-runtime-log" hidden></pre>
    <div id="apps-body" hidden>
      <h3>Node.js and Node-RED</h3>
      <div class="group">
        <details id="app-add"><summary>Add or replace an app</summary>
          <div class="part">
            <div class="row"><label for="app-file">File<small>Flows (.json), project, Node-RED folder, Roomwire project or BrightSign Pack package (.zip, .tgz), script (.js)</small></label><div class="control"><input type="file" id="app-file" accept=".json,.zip,.tgz,.gz,.tar,.txz,.xz,.tbz2,.bz2,.js,.cjs,.mjs" onchange="clearOther('app-folder')"></div></div>
            <div class="row"><label for="app-folder">or a whole folder</label><div class="control"><input type="file" id="app-folder" webkitdirectory onchange="clearOther('app-file')"></div></div>
            <div class="row"><label for="app-paste">or paste flows<small>Node-RED: Menu → Export → Copy to clipboard</small></label><div class="control"><textarea id="app-paste" spellcheck="false"></textarea></div></div>
            <div class="row"><label for="app-name">Name<small>Optional. An app with the same name is replaced and keeps its port and data</small></label><div class="control"><input type="text" id="app-name" placeholder="from the file" autocomplete="off"></div></div>
            <div class="row"><label for="app-port">Port<small>Optional</small></label><input type="number" class="short" id="app-port" min="1024" max="65535" placeholder="auto"></div>
            <div class="row"><small>Apps can do everything that AVAkiOSC may do on this computer. Only upload what you trust.</small><button class="btn btn-primary" id="app-upload" onclick="uploadApp()">Upload</button></div>
          </div>
        </details>
      </div>
      <h3>Your apps</h3>
      <div class="group" id="apps-list"></div>
      <p class="note" id="apps-empty" hidden>No apps yet. Add one above.</p>
    </div>
  </section>

  <section data-page="roomwire" hidden>
    <div class="group" id="room-runtime" hidden>
      <div class="row"><span>Node.js<small id="room-runtime-text"></small><small data-why="install_node" hidden></small></span><span data-feature="install_node"><button class="btn btn-primary" id="room-runtime-btn" onclick="installRuntime()">Install Node.js</button></span></div>
    </div>
    <div class="group">
      <details id="room-add"><summary>Import a project</summary>
        <div class="part">
          <div class="row"><label for="room-file">Package from Roomwire Studio<small>The .zip for the web server, as it is. It replaces a project with the same name, and the connection to the Core stays</small></label><div class="control"><input type="file" id="room-file" accept=".zip,.tgz,.gz,.tar"></div></div>
          <div class="row"><small>The package contains programs, which can do everything that AVAkiOSC may do on this computer. Only import what you trust.</small><button class="btn btn-primary" id="room-import" onclick="importProject()">Import</button></div>
        </div>
      </details>
    </div>
    <div id="rooms-list"></div>
    <p class="note" id="rooms-empty" hidden>No project yet. Import one above. Its rooms then run on this kiosk, with their own connection to the Q-SYS Core.</p>
  </section>

  <section data-page="startup" hidden>
    <div class="group">
      <div class="row"><span>Load at start</span>
        <div class="segments" role="radiogroup" aria-label="Load at start">
          <label><input type="radio" name="start-mode" value="website" checked onchange="showStartMode()"><span>Website or stream</span></label>
          <label><input type="radio" name="start-mode" value="app" onchange="showStartMode()"><span>App</span></label>
        </div>
      </div>
      <div class="row" id="start-website"><label for="cfg-start-url">Address<small>Of a page, or of an HLS (….m3u8) or WebRTC (…/whep) stream</small></label><div class="control"><input type="text" inputmode="url" autocapitalize="off" spellcheck="false" id="cfg-start-url" placeholder="https://example.com"></div></div>
      <div class="part" id="start-app" hidden>
        <div class="row"><label for="cfg-start-app">App</label><div class="control"><select id="cfg-start-app" onchange="showStartPage()"></select></div></div>
        <div class="row"><label for="cfg-start-page">Page of the app<small id="start-app-hint"></small></label><div class="control"><input type="text" id="cfg-start-page" placeholder="/dashboard" autocomplete="off"></div></div>
      </div>
      <div class="row"><label for="cfg-reset-time">Return to this page after<small>Seconds after the last command, 0 = never</small></label><input type="number" class="short" id="cfg-reset-time" min="0" step="60"></div>
    </div>
    <div class="actions save"><button class="btn btn-primary" onclick="saveSettings()">Save</button></div>
  </section>

  <section data-page="schedule" hidden>
    <h3>Load the page again at a set time</h3>
    <div class="group" id="sched-list"></div>
    <div class="actions add"><button class="btn" onclick="addSchedule()">Add a time</button></div>
    <h3>Clock</h3>
    <div class="group">
      <div class="row"><label for="cfg-ntp">Time server (NTP)<small id="clock-state">Empty = the time servers of the system</small></label><div class="control"><input type="text" id="cfg-ntp" placeholder="pool.ntp.org" autocomplete="off"><button class="btn" onclick="syncNtpNow()">Sync now</button></div></div>
    </div>
    <div class="actions save"><button class="btn btn-primary" onclick="saveSchedulerNtp()">Save</button></div>
  </section>

  <section data-page="display" hidden>
    <div class="group">
      <div class="row"><label for="cfg-rotation">Rotation<small data-why="rotation" hidden></small></label><div class="control" data-feature="rotation"><select id="cfg-rotation">
        <option value="normal">Normal (0°)</option>
        <option value="left">Left (90° counterclockwise)</option>
        <option value="right">Right (90° clockwise)</option>
        <option value="inverted">Upside down (180°)</option>
      </select><button class="btn" onclick="applyRotation()">Apply</button></div></div>
      <div class="row" data-feature="hide_cursor"><label for="tog-hide-cursor">Hide the mouse pointer<small>On the screen of the kiosk</small><small data-why="hide_cursor" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-hide-cursor" onchange="toggleSetting('hide_cursor', this)"></div>
      <div class="row" data-feature="disable_touch"><label for="tog-disable-touch">Block touch<small>The page does not react to the touchscreen</small><small data-why="disable_touch" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-disable-touch" onchange="toggleSetting('disable_touch', this)"></div>
      <div class="row" data-feature="disable_keyboard"><label for="tog-disable-keyboard">Block the keyboard<small>The page does not react to keys</small><small data-why="disable_keyboard" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-disable-keyboard" onchange="toggleSetting('disable_keyboard', this)"></div>
      <div class="row"><label for="tog-test-mode">Test picture<small>Shows the name and IP addresses instead of the page</small></label><input type="checkbox" role="switch" class="switch" id="tog-test-mode" onchange="toggleSetting('test_mode', this)"></div>
      <div class="row" data-feature="keyboard"><label for="tog-keyboard">On-screen keyboard<small>Appears when somebody taps a text field</small><small data-why="keyboard" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-keyboard" onchange="setKeyboard(this.checked)"></div>
    </div>
    <h3>Screensaver</h3>
    <div data-feature="screensaver">
      <div class="group">
        <div class="row"><label for="cfg-screensaver-enabled">Show a clock when nobody uses the kiosk<small data-why="screensaver" hidden></small></label><input type="checkbox" role="switch" class="switch" id="cfg-screensaver-enabled"></div>
        <div class="row"><label for="cfg-screensaver-timeout">After<small>Seconds, at least 10</small></label><input type="number" class="short" id="cfg-screensaver-timeout" min="10" step="10"></div>
        <div class="row"><label for="cfg-screensaver-interval">Next background after<small>Seconds, when there are several</small></label><input type="number" class="short" id="cfg-screensaver-interval" min="5" step="5"></div>
      </div>
      <div class="actions save"><button class="btn btn-primary" onclick="saveScreensaver()">Save</button></div>
      <h3>Pictures of the screensaver</h3>
      <div class="group">
        <div class="row"><span>Logo<small id="saver-logo-text"></small></span><div class="control">
          <img id="saver-logo" alt="Logo of the screensaver" hidden>
          <button class="btn" onclick="$('saver-logo-file').click()">Upload…</button>
          <button class="btn" id="saver-logo-standard" onclick="saverCall('POST', 'logo/standard', 'The usual logo is back')">Standard</button>
          <button class="btn" id="saver-logo-none" onclick="saverCall('POST', 'logo/none', 'No logo')">None</button>
        </div></div>
        <div class="row"><span>Backgrounds<small>Fill the whole screen behind the clock. Several take turns</small></span><div class="control"><button class="btn" id="saver-add" onclick="$('saver-files').click()">Add pictures…</button></div></div>
        <div class="row" id="saver-backgrounds" hidden></div>
      </div>
      <p class="note">Pictures are used at once. This browser makes large ones smaller before it sends them.</p>
      <input type="file" id="saver-logo-file" accept="image/*" aria-label="Logo of the screensaver" onchange="uploadLogo(this)" hidden>
      <input type="file" id="saver-files" accept="image/*" aria-label="Backgrounds of the screensaver" onchange="uploadBackgrounds(this)" multiple hidden>
    </div>
  </section>

  <section data-page="network" hidden>
    <div class="group">
      <div class="row"><span>Name</span><span class="value mono" id="mdns-hostname">—</span><button class="btn" data-from="mdns-hostname" aria-label="Copy the name">Copy</button></div>
      <div class="row"><span>IP addresses</span><span class="value mono" id="ip-list">—</span><button class="btn" data-from="ip-list" aria-label="Copy the IP addresses">Copy</button></div>
      <div class="row"><span>OSC (UDP)</span><span class="value mono" id="addr-osc">—</span><button class="btn" data-from="addr-osc" aria-label="Copy the OSC address">Copy</button></div>
      <div class="row"><span>Text commands (UDP)</span><span class="value mono" id="addr-udp">—</span><button class="btn" data-from="addr-udp" aria-label="Copy the UDP address">Copy</button></div>
      <div class="row"><span>This web admin</span><span class="value mono" id="addr-web">—</span><button class="btn" data-from="addr-web" aria-label="Copy the address of the web admin">Copy</button></div>
    </div>
    <h3>IP settings</h3>
    <p class="note" data-why="network" hidden></p>
    <p class="note" id="net-none" hidden></p>
    <div id="net-ui" data-feature="network">
      <div class="group">
        <div class="row"><label for="net-iface">Interface</label><div class="control"><select id="net-iface" onchange="showNetInterface(this.value)"></select></div></div>
        <div class="row"><span>Address</span><div class="segments" role="group" aria-label="Address"><button class="seg" id="net-mode-dhcp" onclick="setNetMode('auto')">Automatic (DHCP)</button><button class="seg" id="net-mode-static" onclick="setNetMode('manual')">Manual</button></div></div>
        <div class="part" id="net-static-fields">
          <div class="row"><label for="net-address">IP address / prefix</label><div class="control"><input type="text" id="net-address" placeholder="192.168.1.100" autocomplete="off"><span>/</span><input type="number" class="short" id="net-prefix" min="1" max="32" value="24" aria-label="Prefix"></div></div>
          <div class="row"><label for="net-gateway">Gateway</label><div class="control"><input type="text" id="net-gateway" placeholder="192.168.1.1" autocomplete="off"></div></div>
          <div class="row"><label for="net-dns">DNS</label><div class="control"><input type="text" id="net-dns" placeholder="8.8.8.8" autocomplete="off"></div></div>
        </div>
      </div>
      <p class="note">New settings are tried for 3 minutes first. The old ones come back if you do not press Keep, or if the device restarts. For that, this browser has to reach the new address.</p>
      <div class="actions save"><button class="btn btn-primary" id="net-apply" onclick="saveNetwork()">Try</button></div>
    </div>
  </section>

  <section data-page="system" hidden>
    <div class="group">
      <div class="row"><label for="cfg-mdns-name">Device name<small id="mdns-state">Shown to OSC apps that search the network (mDNS)</small></label><form class="control" onsubmit="saveName();return false"><input type="text" id="cfg-mdns-name" autocomplete="off"><button class="btn">Save</button></form></div>
    </div>
    <h3>Keep the kiosk running</h3>
    <div class="group">
      <div class="row"><label for="tog-watchdog">Watchdog<small id="watchdog-text">Starts AVAkiOSC or the browser again when it hangs</small></label><input type="checkbox" role="switch" class="switch" id="tog-watchdog" onchange="toggleSetting('watchdog', this)"></div>
      <div class="row" data-feature="launch_at_login"><label for="tog-launch-at-login">Start with the computer<small>AVAkiOSC starts together with the computer</small><small data-why="launch_at_login" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-launch-at-login" onchange="toggleSetting('launch_at_login', this)"></div>
      <div class="row" data-feature="always_on_top"><label for="tog-always-on-top">Always on top<small>Brings the page back in front if another window opens</small><small data-why="always_on_top" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-always-on-top" onchange="toggleSetting('always_on_top', this)"></div>
    </div>
    <h3>Videos and streams</h3>
    <div class="group">
      <div class="row" data-feature="hardware_video"><label for="tog-hardware-video">Decode in the hardware<small id="hardware-video-text"></small><small data-why="hardware_video" hidden></small></label><input type="checkbox" role="switch" class="switch" id="tog-hardware-video" onchange="toggleSetting('hardware_video', this)"></div>
    </div>
    <h3>AVAkiOSC</h3>
    <div class="group">
      <div class="row"><span>Version</span><span class="value" id="sys-version">—</span></div>
      <div class="row"><span>Platform</span><span class="value" id="sys-platform">—</span></div>
      <div class="row"><span>Browser</span><span class="value" id="sys-browser">—</span></div>
      <div class="actions">
        <button class="btn" onclick="confirmRestart()">Restart…</button>
        <button class="btn btn-danger end" data-feature="quit" onclick="confirmQuit()">Quit…</button>
      </div>
    </div>
    <p class="note" data-why="quit" hidden></p>
    <h3>Update</h3>
    <div class="group">
      <div class="row"><span>Installed version</span><span class="value" id="upd-installed">—</span></div>
      <div class="row"><span>Newest version<small id="upd-checked"></small></span><span class="value" id="upd-latest" role="status">—</span></div>
      <div class="row" id="upd-progress-row" hidden><span id="upd-step"></span><div class="control"><progress id="upd-progress" max="100" aria-label="Progress of the update"></progress></div></div>
      <div class="actions">
        <button class="btn" id="upd-check" onclick="checkUpdate()" disabled>Check for updates</button>
        <a id="upd-notes" target="_blank" rel="noopener" hidden>What is new</a>
        <button class="btn btn-primary end" id="upd-install" onclick="installUpdate()" hidden>Update</button>
      </div>
    </div>
    <p class="note" id="upd-note" role="status" hidden></p>
    <p class="note" id="upd-manual" hidden><a id="upd-download" target="_blank" rel="noopener">Download it by hand</a></p>
  </section>

  <section data-page="commands" hidden>
    <p class="muted intro">Everything that a control system can send to this device. Click a command to copy it.</p>
    <div class="group">
      <div class="row"><span>Protocol</span>
        <div class="segments" role="radiogroup" aria-label="Protocol">
          <label><input type="radio" name="protocol" value="osc" checked onchange="renderCommands()"><span>OSC</span></label>
          <label><input type="radio" name="protocol" value="udp" onchange="renderCommands()"><span>UDP text</span></label>
          <label><input type="radio" name="protocol" value="http" onchange="renderCommands()"><span>HTTP</span></label>
        </div>
      </div>
      <div class="row"><label for="target-host">Send to</label><div class="control"><select id="target-host" onchange="renderCommands()"></select><button class="btn" onclick="this.dataset.copy = $('target-host').value">Copy</button></div></div>
      <div class="row"><span>Port</span><span class="value mono" id="target-port">—</span><button class="btn" data-from="target-port" aria-label="Copy the port">Copy</button></div>
      <div class="row" id="target-url-row" hidden><span>URL</span><span class="value mono" id="target-url"></span><button class="btn" data-from="target-url" aria-label="Copy the URL">Copy</button></div>
    </div>
    <p class="note" id="target-note"></p>
    <h3>Your values, used in the commands below</h3>
    <div class="group">
      <div class="row"><label for="sample-url">Page</label><div class="control"><input type="text" inputmode="url" autocapitalize="off" spellcheck="false" id="sample-url" placeholder="https://example.com" autocomplete="off" oninput="renderCommands()"></div></div>
      <div class="row"><label for="sample-app">App</label><div class="control"><input type="text" id="sample-app" list="app-names" placeholder="my-app" autocomplete="off" oninput="renderCommands()"><datalist id="app-names"></datalist></div></div>
      <div class="row"><label for="sample-seconds">Seconds</label><div class="control"><input type="number" class="short" id="sample-seconds" min="0" value="300" oninput="renderCommands()"></div></div>
    </div>
    <div id="commands-list"></div>
    <div class="actions save"><button class="btn" id="commands-all">Copy all as a list</button></div>
  </section>
  </div>
</main>

<div id="toast" role="status"></div>

<script>
  // ── Without the page (test/webadmin-page.test.js runs this part alone) ──
  function esc (v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))
  }

  /** A call for an onclick attribute. Names come from apps: as JSON they stay texts, whatever is in them. */
  const call = (name, ...args) => esc(`${name}(${args.map(a => a === undefined ? 'undefined' : JSON.stringify(a)).join(', ')})`)

  /** A number as it was entered, or an error: a wrong one must not become a default without a word. */
  function wholeNumber (text, minimum, message) {
    const number = Number(text)
    if (!/^\d{1,9}$/.test(String(text).trim()) || number < minimum) throw new Error(message)
    return number
  }

  const APP_STATES = {
    active: ['running', 'ok'], activating: ['starting…', 'warn'], reloading: ['starting…', 'warn'], restarting: ['exited, restarting…', 'bad'],
    'auto-restart': ['exited, restarting…', 'bad'], failed: ['crashed', 'bad'], inactive: ['stopped', '']
  }

  /** [text, look] of the state of an app or Roomwire project */
  function appPill (a) {
    if (a.status === 'installing') return [a.roomwire ? 'importing…' : 'installing…', 'warn']
    if (a.status === 'failed') return [a.roomwire ? 'not imported' : 'install failed', 'bad']
    return Object.hasOwn(APP_STATES, a.state) ? APP_STATES[a.state] : ['unknown', '']
  }

  /** What can be done with an app. While an update installs, the version from before is still there. */
  function appRules (a) {
    const isInstalled = a.status === 'ready' || (a.status === 'installing' && (!!a.url || a.state !== 'inactive'))
    const isOn = a.state !== 'inactive'
    return { isInstalled, isOn, canShow: isInstalled && !!a.url, canRestart: isInstalled && isOn }
  }

  /** What is on the screen, in words */
  function onScreen ({ screen, url }) {
    return { black: 'Black screen', test: 'Test picture', screensaver: 'Screensaver' }[screen] || url || '—'
  }

  const PLATFORMS = { windows: 'Windows', mac: 'macOS', linux: 'Linux', kiosk: 'Linux kiosk' }

  /** '' if this device has the feature, otherwise why it does not */
  function whyNot (features, name) {
    const value = (features || {})[name]
    return typeof value === 'string' ? value : ''
  }

  /**
   * The same, for what the page switches off. Where Node.js is there, nothing has to be said about installing it,
   * and where it is missing on a desktop, its button is what helps.
   */
  function blockedReason (status, runtime, name) {
    if (name === 'install_node' && (!runtime || runtime.installed || status.platform !== 'kiosk')) return ''
    return whyNot(status.features, name)
  }

  /**
   * What Save says about the start: nothing while it is as the form was filled, so that what another browser chose
   * meanwhile stays. Otherwise the choice as the form shows it. page is undefined while it was not edited.
   */
  function startChanges ({ mode, url, app, page }, old) {
    const isApp = mode === 'app'
    if (mode === old.mode && url === old.url && !(isApp && app && (app !== old.app || page !== undefined))) return {}
    if (isApp && !app) throw new Error('Choose an app')
    const start = { start_mode: mode }
    // The hidden address of the form may be an old one
    if (!isApp || url !== old.url) start.start_url = url
    if (isApp) start.start_app = app
    if (isApp && page !== undefined) start.start_page = page
    return start
  }

  /**
   * Which control gets the keyboard after a row was drawn again, or -1: the same one, or the button that is now
   * where it was (Stop becomes Start). Never Delete by chance.
   * controls: [{ code, isButton, isOff, isDanger }], code: what it does, at: its place among the buttons before
   */
  function focusAfter (code, at, controls) {
    const same = controls.findIndex(c => c.code === code)
    if (same >= 0 && !controls[same].isOff) return same
    const buttons = controls.map((c, i) => ({ ...c, i })).filter(c => c.isButton)
    const from = same >= 0 ? buttons.findIndex(b => b.i === same) : Math.min(at, buttons.length - 1)
    const near = [...buttons.slice(0, from + 1).reverse(), ...buttons.slice(from + 1)]
    const next = near.find(b => !b.isOff && !b.isDanger)
    return next ? next.i : -1
  }

  /** Runs load() never twice at a time. A call while it runs makes it run once more afterwards. */
  function once (load) {
    let running = null
    let isWanted = false
    const run = () => {
      if (running) {
        isWanted = true
        return running
      }
      running = (async () => {
        try {
          do {
            isWanted = false
            await load()
          } while (isWanted)
        } finally { running = null }
      })()
      return running
    }
    run.isBusy = () => !!running
    return run
  }

  const COMMANDS = [
    { group: 'Pages', cmd: 'goto', param: 'url', title: 'Show a page or stream', text: 'A stream is HLS (….m3u8) or WebRTC (…/whep). Stays until the next command or the return to the start page.' },
    { group: 'Pages', cmd: 'app', param: 'name', title: 'Show an app', text: 'One of the uploaded apps, by its name.' },
    { group: 'Pages', cmd: 'home', title: 'Start page', text: 'What loads at the start.' },
    { group: 'Pages', cmd: 'reload', title: 'Reload', text: 'Loads the page again.' },
    { group: 'Pages', cmd: 'stop', title: 'Black screen', text: 'Until the next page.' },
    { group: 'Browser', cmd: 'start', title: 'Open the browser', text: 'Shows the start page, and opens the browser first if it is closed. OSC and UDP can add another address.' },
    { group: 'Browser', cmd: 'restart', title: 'Restart the browser', text: 'Starts it anew with the start page. OSC and UDP can add another address.' },
    { group: 'Browser', cmd: 'clear', title: 'Clear browser data', text: 'Deletes the cache, cookies and logins of all pages.' },
    { group: 'Settings', cmd: 'test_mode', param: 'value', values: [1, 0], title: 'Test picture', text: '1 = shows the name and IP addresses, 0 = off.' },
    { group: 'Settings', cmd: 'set_reset_time', param: 'seconds', title: 'Return to the start page', text: 'After this many seconds, 0 = never.' },
    { group: 'Settings', cmd: 'hide_cursor', param: 'value', values: [1, 0], feature: 'hide_cursor', title: 'Hide the mouse pointer', text: '1 = hidden, 0 = visible.' },
    { group: 'Settings', cmd: 'disable_touch', param: 'value', values: [1, 0], feature: 'disable_touch', title: 'Block touch', text: '1 = blocked, 0 = allowed.' },
    { group: 'Settings', cmd: 'disable_keyboard', param: 'value', values: [1, 0], feature: 'disable_keyboard', title: 'Block the keyboard', text: '1 = blocked, 0 = allowed.' },
    { group: 'Settings', cmd: 'always_on_top', param: 'value', values: [1, 0], feature: 'always_on_top', title: 'Always on top', text: '1 = in front of all other windows, 0 = off.' },
    { group: 'Settings', cmd: 'launch_at_login', param: 'value', values: [1, 0], feature: 'launch_at_login', title: 'Start with the computer', text: '1 = on, 0 = off.' },
    { group: 'Settings', cmd: 'hardware_video', param: 'value', values: [1, 0], feature: 'hardware_video', title: 'Decode videos in the hardware', text: '1 = with the video decoder of the device, 0 = off.' },
    { group: 'Settings', cmd: 'watchdog', param: 'value', values: [1, 0], isOnlyHttp: true, title: 'Watchdog', text: '1 = starts AVAkiOSC or the browser again when it hangs, 0 = off. Only over HTTP.' },
    { group: 'Maintenance', cmd: 'restart_app', title: 'Restart AVAkiOSC', text: 'Closes it and starts it again.' },
    { group: 'Maintenance', cmd: 'sync_ntp', title: 'Set the clock', text: 'Asks the time server now.' },
    { group: 'Maintenance', cmd: 'quit_app', isOnlyHttp: true, feature: 'quit', title: 'Quit AVAkiOSC', text: 'Closes it. It can only be started again on the device itself. Only over HTTP.' }
  ]

  /** What a command needs, as the control system has to send it: { label, text } */
  function commandLines ({ cmd, param, values }, protocol, samples) {
    const sent = !param ? [undefined] : values || [samples[param]]
    if (protocol === 'udp') return sent.map(value => ({ text: value === undefined ? cmd : `${cmd} ${value}` }))
    if (protocol === 'http') return sent.map(value => ({ text: JSON.stringify({ cmd, params: value === undefined ? undefined : { [param]: value } }) }))
    if (!param) return [{ label: 'address', text: '/' + cmd }]
    return [{ label: 'address', text: '/' + cmd }, ...sent.map(value => ({
      label: values ? `integer: ${value ? 'on' : 'off'}` : param === 'seconds' ? 'integer' : 'string', text: String(value)
    }))]
  }

  // What an app may say about its fields: no handlers of its own
  const FIELD_ATTRIBUTES = ['placeholder', 'pattern', 'title', 'min', 'max', 'step', 'required', 'minlength', 'maxlength']

  function inputField (i) {
    const attributes = Object.entries(i.attributes || {}).filter(([k]) => FIELD_ATTRIBUTES.includes(k))
      .map(([k, v]) => v === true ? k : v === false ? '' : `${k}="${esc(v)}"`).join(' ')
    const common = `aria-label="${esc(i.label)}" data-input="${esc(i.name)}" data-type="${esc(i.type)}" data-old="${esc(i.value || '')}" data-found="${i.is_found ? 1 : ''}"`
    let field
    if (i.type === 'select') {
      // Without a valid value nothing is chosen, so that saving does not choose the first one
      const isKnown = Object.hasOwn(i.options || {}, i.value)
      field = `<select ${isKnown ? common : common.replace(/data-old="[^"]*"/, 'data-old=""')}>${isKnown ? '' : '<option value="" selected></option>'}${Object.entries(i.options || {}).map(([k, v]) => `<option value="${esc(k)}" ${k === i.value ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select>`
    } else if (i.type === 'secret') {
      field = `<input type="password" autocomplete="new-password" ${common} ${attributes.replace(/\brequired\b(?!=)/, '')} placeholder="${i.is_set ? '•••••• (set, leave empty to keep)' : 'not set'}">`
    } else if (/[\r\n]/.test(i.value || '')) {
      // A field of one line would drop the line breaks. The first one after the tag is not part of the text
      field = `<textarea spellcheck="false" ${common} ${attributes}>\n${esc(i.value)}</textarea>`
    } else {
      // A field for numbers shows nothing for other text, such as 5,5
      const isNumber = i.type === 'number' && (!i.value || /^-?(\d+|\d*\.\d+)([eE][+-]?\d+)?$/.test(i.value))
      field = `<input type="${isNumber ? 'number' : 'text'}" ${isNumber && !/step=/.test(attributes) ? 'step="any"' : ''} ${common} value="${esc(i.value || '')}" ${attributes}>`
    }
    const reset = i.is_entered ? ` <a href="#" onclick="${call('removeInput', i.name)};return false">${i.is_extra ? 'remove' : 'reset'}</a>` : ''
    return `<div class="field"><label>${esc(i.label)}${reset}</label>${field}${i.hint ? `<small>${esc(i.hint)}</small>` : ''}</div>`
  }

  /** Puts the files of a chosen folder into a .tar, which both kiosks can open. The files are only read during the upload. */
  function packFolder (files) {
    const paths = files.map(f => f.webkitRelativePath)
    const top = paths[0].split('/')[0]
    // Like the kiosk, which opens the only folder in a folder
    const wanted = paths.filter(name => !/\/\.git\/|[\x00-\x1f]|\.DS_Store$/.test(name))
    const isWanted = new Set(wanted)
    let root = `${top}/`
    for (let next; wanted.length; root = next) {
      next = root + wanted[0].slice(root.length).split('/')[0] + '/'
      if (!wanted.every(name => name.startsWith(next))) break
    }
    const has = name => paths.includes(root + name)
    // The browser cannot pass on which files are programs or links, so npm has to install the modules again.
    // Packages of BrightSign Pack and finished projects of Roomwire are not installed, they need theirs.
    const skipsModules = has('package.json') && !has('brightsign-start.js') && !has('ui/.output/public/index.html')
    const encoder = new TextEncoder()
    const parts = []
    const add = (name, content, size, type) => {
      const header = new Uint8Array(512)
      const put = (text, at) => header.set(encoder.encode(text), at)
      const octal = (number, length) => number.toString(8).padStart(length, '0')
      put(name, 0)
      put('0000755\0' + '0000000\0' + '0000000\0' + octal(size, 11) + '\0' + octal(Math.floor(Date.now() / 1000), 11) + '\0' + '        ' + type, 100)
      put('ustar\0' + '00' + 'avakiosc', 257) // the last is the owner, by which the kiosk knows these files
      put(octal(header.reduce((sum, byte) => sum + byte, 0), 6) + '\0 ', 148)
      parts.push(header, content, new Uint8Array((512 - size % 512) % 512))
    }
    files.forEach((file, i) => {
      const name = paths[i]
      if (!isWanted.has(name) || (skipsModules && name.startsWith(`${root}node_modules/`))) return
      if (/^[\x20-\x7e]{1,100}$/.test(name)) return add(name, file, file.size, '0')
      // Long names and other characters go into a record of their own, which starts with its own length
      const record = encoder.encode(` path=${name}\n`)
      let length = record.length
      while (String(length).length + record.length !== length) length = String(length).length + record.length
      const pax = encoder.encode(`${length} path=${name}\n`)
      add('pax', pax, pax.length, 'x')
      add(`file${i}`, file, file.size, '0')
    })
    parts.push(new Uint8Array(1024))
    return new File(parts, `${top}.tar`)
  }
  const UPDATE_BUSY = ['checking', 'downloading', 'installing']

  /** Only links to https: the addresses come from outside */
  const webAddress = (url) => /^https:\/\//.test(url || '') ? url : ''

  /**
   * What the group Update shows. u: the last answer of /api/update, or null. local: 'checking' or 'starting' while
   * what this page asked for is on its way. lost: for how many milliseconds the device has not answered, or null.
   * progress: null without a bar, -1 for a bar without a number.
   */
  function updateView (u, local = '', lost = null) {
    const view = { installed: '—', latest: '—', isBad: false, checked: '', step: '', progress: null, canCheck: false, install: '', canInstall: false, note: '', notes: '', download: '' }
    if (!u) return view
    const isBusy = !!local || UPDATE_BUSY.includes(u.state)
    const isInstalling = local === 'starting' || u.state === 'downloading' || u.state === 'installing'
    const newer = u.available && u.latest ? u.latest : ''
    const blocked = typeof u.can_install === 'string' ? u.can_install : ''
    const when = u.checked_at ? new Date(u.checked_at) : null
    view.installed = u.version
    view.checked = when && !isNaN(when) ? 'Checked ' + when.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : ''
    if (u.state === 'checking' || local === 'checking') view.latest = 'Checking…'
    else if (u.error && !isInstalling) [view.latest, view.isBad] = [u.error, true]
    else if (newer) view.latest = `Version ${newer} is available`
    else if (isInstalling) view.latest = u.latest ? `Version ${u.latest} is being installed` : 'Being installed' // not yet up to date
    else view.latest = u.latest || u.state === 'done' ? 'Up to date' : 'Not checked yet'
    const target = u.latest ? `version ${u.latest}` : 'the new version'
    if (isInstalling) {
      view.progress = -1
      if (lost != null) view.step = 'Restarting…'
      else if (local === 'starting') view.step = 'Starting the update…'
      else {
        const percent = Number.isFinite(u.progress) ? Math.min(Math.max(Math.round(u.progress), 0), 100) : null
        view.step = (u.state === 'downloading' ? `Downloading ${target}…` : `Installing ${target}…`) + (percent == null ? '' : ` ${percent} %`)
        if (percent != null) view.progress = percent
      }
    }
    view.canCheck = !isBusy && lost == null
    if (newer || blocked) view.install = newer ? `Update to ${newer}` : 'Update'
    view.canInstall = !!newer && !blocked && !isBusy && lost == null
    if (isInstalling) {
      view.note = lost > 300000 ? 'No answer for some minutes. Look at the screen of the device. This page keeps asking.'
        : u.needs_confirmation || 'The screen goes dark for a moment. This page waits and then loads itself again.'
    } else if (u.state === 'done' && u.updated_from) view.note = `Updated from ${u.updated_from} to ${u.version}`
    else if (blocked) view.note = blocked
    if (u.latest) view.notes = webAddress(u.notes_url)
    if (blocked && !isInstalling) view.download = webAddress(u.download_url)
    return view
  }

  /** Whether opening the System page asks for the newest version: not over the result of an update */
  function isCheckDue (u, now) {
    return u.state === 'idle' && !(now - Date.parse(u.checked_at) < 3600000)
  }
  // ── End of the part without the page ──

  // ── API helpers ────────────────────────────────────────────────────────
  /** wait: give up after that many milliseconds, so that one lost answer does not end the polling */
  async function api (method, path, body, wait, hasErrorField) {
    const options = { method, headers: { 'X-AVAkiOSC': '1' } }
    if (body !== undefined) {
      options.headers['Content-Type'] = 'application/json'
      options.body = JSON.stringify(body)
    }
    let timer
    if (wait) {
      const abort = new AbortController()
      options.signal = abort.signal
      timer = setTimeout(() => abort.abort(), wait)
    }
    let r, data
    try {
      r = await fetch(location.origin + path, options) // without the login that the address of this page may have, which fetch refuses
      data = await r.json().catch(() => ({}))
    } catch {
      throw new Error('No connection to the device')
    } finally { clearTimeout(timer) }
    if (!r.ok || (data.error && !hasErrorField)) throw new Error(data.error || `HTTP ${r.status}`)
    return data
  }

  function $(id) { return document.getElementById(id) }

  // ── The menu, messages and copying ─────────────────────────────────────
  /** Shows the page of the menu that the address names, such as #apps. */
  function showSection () {
    const sections = [...document.querySelectorAll('.view > section')]
    const current = sections.find(s => '#' + s.dataset.page === location.hash) || sections[0]
    for (const s of sections) s.hidden = s !== current
    for (const a of document.querySelectorAll('.source-list a')) {
      const isCurrent = a.hash === '#' + current.dataset.page
      if (isCurrent) {
        a.setAttribute('aria-current', 'page')
        $('view-title').textContent = a.textContent
        document.title = a.textContent + ' – AVAkiOSC'
      } else a.removeAttribute('aria-current')
    }
    toggleMenu(false)
    $('view').scrollTop = 0
    if (current.dataset.page === 'system') openUpdate()
    for (const box of current.querySelectorAll('.log-box')) box.scrollTop = box.scrollHeight // is forgotten while hidden
  }

  /** The menu of narrow windows */
  function toggleMenu (isOpen = !document.body.classList.contains('nav-open')) {
    const wasOpen = document.body.classList.contains('nav-open')
    document.body.classList.toggle('nav-open', isOpen)
    $('nav-toggle').setAttribute('aria-expanded', isOpen)
    if (isOpen) document.querySelector('.source-list [aria-current]').focus()
    else if (wasOpen) $('nav-toggle').focus()
  }
  addEventListener('keydown', (e) => { if (e.key === 'Escape') toggleMenu(false) })
  addEventListener('hashchange', showSection)

  let toastTimer = null
  function toast (message, isError) {
    const el = $('toast')
    el.textContent = message
    el.className = 'show' + (isError ? ' error' : '')
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => { el.className = '' }, isError ? 7000 : 2500)
  }
  const fail = (message) => toast(message, true)

  // Buttons with data-copy copy that text, those with data-from the text of another element
  document.addEventListener('click', async (e) => {
    const button = e.target.closest('[data-copy], [data-from]')
    if (!button) return
    const text = button.dataset.copy ?? $(button.dataset.from).textContent
    if (await copyText(text, button)) toast(text.length > 80 ? 'Copied' : 'Copied: ' + text)
    else fail('The browser does not allow copying. Select the text instead')
  })

  async function copyText (text, button) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch { /* browsers only allow this with https or on the device itself */ }
    const field = document.createElement('textarea')
    field.value = text
    field.style.cssText = 'position:fixed;top:0;opacity:0'
    document.body.append(field)
    field.select()
    const isCopied = document.execCommand('copy')
    field.remove()
    button.focus()
    return isCopied
  }

  // ── Status ─────────────────────────────────────────────────────────────
  let device = null          // the last answer of /api/status
  let appsState = null
  const pending = new Set()  // switches whose change is on the way
  let hasSaverPictures = false

  const refresh = once(async () => {
    let s
    try {
      s = await api('GET', '/api/status', undefined, 15000)
    } catch {
      $('hdr-status').textContent = 'offline'
      $('hdr-dot').className = 'dot'
      return
    }
    device = s
    showStatus(s)
    applyFeatures()
    renderCommands()
    if (!isLoaded) await loadSettings()
    if (!whyNot(s.features, 'screensaver') && !hasSaverPictures) await loadScreensaver(true)
  })

  function showStatus (s) {
    const name = s.hostname + (s.mdns ? '.local' : '') // only mDNS knows .local
    $('hdr-hostname').textContent = name
    $('hdr-status').textContent = s.active ? 'Running' : 'Browser is closed'
    $('hdr-dot').className = 'dot' + (s.active ? ' active' : '')

    $('mdns-hostname').textContent = name
    $('addr-osc').textContent = `${name}:${s.osc_port}`
    $('addr-udp').textContent = `${name}:${s.udp_text_port}`
    $('addr-web').textContent = `http://${name}:${s.web_port}`
    $('ip-list').textContent = (s.ip_addresses || []).join(', ') || '—'

    $('status-url').textContent = onScreen(s)
    $('status-home').textContent = s.home || '—'
    $('status-reset').textContent = s.reset_time > 0 ? `after ${s.reset_time} seconds` : 'never'
    $('status-engine').textContent = s.browser || '—'
    $('sys-version').textContent = s.version || '—'
    $('sys-platform').textContent = PLATFORMS[s.platform] || s.platform || '—'
    $('sys-browser').textContent = s.browser || '—'
    // An update that was started elsewhere: the group finds out whether this page has to be loaded again
    if (!pageVersion) pageVersion = s.version
    else if (s.version && s.version !== pageVersion) loadUpdate()

    setChecked('hide_cursor', s.hide_cursor)
    setChecked('disable_touch', s.disable_touch)
    setChecked('disable_keyboard', s.disable_keyboard)
    setChecked('test_mode', s.test_mode)
    setChecked('watchdog', s.watchdog)
    setChecked('launch_at_login', s.launch_at_login)
    // Without other windows the page is always on top
    setChecked('always_on_top', s.always_on_top || !!whyNot(s.features, 'always_on_top'))
    const hasDecoder = !whyNot(s.features, 'hardware_video')
    setChecked('hardware_video', hasDecoder && s.hardware_video)

    $('watchdog-text').textContent = 'Starts AVAkiOSC or the browser again when it hangs. After a crash they always start again' + (s.restarts ? `. Restarts so far: ${s.restarts}` : '')
    $('hardware-video-text').textContent = 'Smooth H.264 up to 1080p60, with less load. The page is loaded again' +
      (!hasDecoder || !s.hardware_video || !s.active || s.hardware_video_active ? ''
        : s.has_video_helper === false ? '. Not in use now, because a file is missing: run get-avakiosc.sh --update once more'
          : '. Not in use now, because the browser crashed with it. Off and on tries it again')
    $('mdns-state').textContent = s.mdns ? 'Shown to OSC apps that search the network (mDNS)'
      : 'The network does not see it: ' + (s.platform === 'kiosk' ? 'avahi-daemon is not installed or not running' : 'announcing it (mDNS) does not work here')
    $('clock-state').textContent = 'Empty = the time servers of the system' + (s.clock_synchronized == null ? '' : s.clock_synchronized ? '. The clock is right' : '. The clock is not set yet')
  }

  function setChecked (key, value) {
    if (!pending.has(key)) $('tog-' + key.replace(/_/g, '-')).checked = !!value
  }

  /** Switches off what this device cannot do, and says why under its row. */
  function applyFeatures () {
    if (!device) return
    const runtime = appsState && appsState.runtime
    for (const el of document.querySelectorAll('[data-feature]')) {
      const isBlocked = !!blockedReason(device, runtime, el.dataset.feature)
      const controls = el.matches('input, select, button, textarea') ? [el] : el.querySelectorAll('input, select, button, textarea')
      for (const control of controls) {
        if (isBlocked) {
          control.disabled = true
          control.dataset.blocked = '1'
        } else if (control.dataset.blocked) {
          control.disabled = false
          delete control.dataset.blocked
        }
      }
    }
    for (const note of document.querySelectorAll('[data-why]')) {
      note.textContent = blockedReason(device, runtime, note.dataset.why)
      note.hidden = !note.textContent
    }
  }

  // ── Settings forms ─────────────────────────────────────────────────────
  // Filled once and after their own Save only, so that nothing typed gets lost
  let isLoaded = false

  const getConfig = () => api('GET', '/api/config', undefined, 15000)

  /** Fills a field, and remembers what is in it: Save only sends what somebody has changed since. */
  function fill (id, value) {
    const field = $(id)
    if (field.type === 'checkbox') field.checked = !!value
    else field.value = value
    field.dataset.old = field.type === 'checkbox' ? field.checked : field.value
  }

  const isEdited = (id) => String($(id).type === 'checkbox' ? $(id).checked : $(id).value) !== $(id).dataset.old

  async function loadSettings () {
    let c
    try { c = await getConfig() } catch { return } // tried again with the next status
    loadStartForm(c)
    $('cfg-rotation').value = c.screen_rotation || 'normal'
    $('cfg-mdns-name').value = c.mdns_name || ''
    loadClock(c)
    loadSaverForm(c)
    isLoaded = true
  }

  function loadStartForm (c) {
    loadStart(c)
    fill('cfg-start-url', c.start_url || '')
    fill('cfg-reset-time', c.reset_time)
  }

  let oldSchedules = '[]'

  function loadClock (c) {
    fill('cfg-ntp', c.ntp_server || '')
    renderSchedules(c.reload_schedules || [])
    oldSchedules = JSON.stringify(schedules)
  }

  function loadSaverForm (c) {
    fill('cfg-screensaver-enabled', c.screensaver_enabled)
    fill('cfg-screensaver-timeout', c.screensaver_timeout)
    fill('cfg-screensaver-interval', c.screensaver_interval)
  }

  /** Saves what the function returns. Before the settings are there, the form would save empty ones. */
  async function save (settings, done = 'Settings saved') {
    try {
      if (!isLoaded) throw new Error('The settings are not loaded yet')
      const changes = settings()
      if (Object.keys(changes).length) await api('POST', '/api/config', changes)
      else done = 'Nothing was changed'
    } catch (e) {
      fail('Save failed: ' + e.message)
      return false
    }
    toast(done)
    refresh()
    return true
  }

  async function saveSettings () {
    const isSaved = await save(() => ({
      ...readStart(),
      ...isEdited('cfg-reset-time') && { reset_time: wholeNumber($('cfg-reset-time').value, 0, 'The return time must be a whole number of seconds, 0 = never') }
    }))
    if (!isSaved) return
    // As the device took it, such as with http:// before the address
    const c = await getConfig().catch(() => null)
    if (c) loadStartForm(c)
    loadApps()
  }

  async function saveName () {
    if (!await save(() => ({ mdns_name: $('cfg-mdns-name').value.trim() }), 'Name saved')) return
    const c = await getConfig().catch(() => null)
    if (c) $('cfg-mdns-name').value = c.mdns_name // an empty one is the name of the computer
  }

  async function saveScreensaver () {
    const isSaved = await save(() => ({
      ...isEdited('cfg-screensaver-enabled') && { screensaver_enabled: $('cfg-screensaver-enabled').checked },
      ...isEdited('cfg-screensaver-timeout') && { screensaver_timeout: wholeNumber($('cfg-screensaver-timeout').value, 10, 'The screensaver starts after at least 10 seconds') },
      ...isEdited('cfg-screensaver-interval') && { screensaver_interval: wholeNumber($('cfg-screensaver-interval').value, 5, 'The next background comes after at least 5 seconds') }
    }))
    if (!isSaved) return
    const c = await getConfig().catch(() => null)
    if (c) loadSaverForm(c)
  }

  // ── What loads at the start ────────────────────────────────────────────
  let startMode = 'website' // as saved, like the app
  let startApp = ''      // the saved choice, which may be an app that was deleted
  let startPageOf = null // the app that the page field belongs to

  const getStartMode = () => document.querySelector('[name=start-mode]:checked').value

  /** Mode, app and page. The address of the website is left to the caller. */
  function loadStart (c) {
    startMode = c.start_mode === 'app' ? 'app' : 'website'
    startApp = c.start_app || ''
    startPageOf = null
    document.querySelector(`[name=start-mode][value=${startMode}]`).checked = true
    $('cfg-start-app').innerHTML = ''
    showStartMode()
  }

  function showStartMode () {
    $('start-website').hidden = getStartMode() === 'app'
    $('start-app').hidden = getStartMode() !== 'app'
    renderStartApps()
  }

  /** Runs whenever the list of apps was loaded, and keeps what is chosen. */
  function renderStartApps () {
    if (!appsState) return
    const select = $('cfg-start-app')
    const chosen = select.value || startApp
    const names = appsState.apps.map(a => a.name)
    const isThere = (n) => appsState.apps.find(a => a.name === n)
    if (chosen && !names.includes(chosen)) names.unshift(chosen)
    const html = names.map(n => `<option value="${esc(n)}">${esc(n)}${!isThere(n) ? ' (deleted)' : isThere(n).roomwire ? ' (Roomwire)' : ''}</option>`).join('')
    if (select.dataset.html !== html || !select.options.length) {
      select.innerHTML = select.dataset.html = html
      if (chosen) select.value = chosen
    }
    $('start-app-hint').textContent = (isThere(select.value) || {}).roomwire ? 'A room, such as /office. / shows the list of rooms.' : !appsState.enabled ? 'Apps are switched off. Switch them on under Apps.'
      : !names.length ? 'Add an app under Apps first.'
        : 'The page is found automatically if the app has a dashboard. Otherwise enter it, such as /hello.'
    showStartPage()
  }

  function showStartPage () {
    const name = $('cfg-start-app').value
    const app = appsState.apps.find(a => a.name === name)
    const field = $('cfg-start-page')
    const isEdited = name === startPageOf && field.value !== field.dataset.old
    if (isEdited) return
    if (!app) {
      // Deleted, or there is none yet: nothing to save, so that the other settings can be saved
      startPageOf = null
      field.value = field.dataset.old = ''
      return
    }
    startPageOf = name
    field.value = field.dataset.old = pageOf(app)
  }

  /** The page as somebody would enter it: without the address if it is a page of the app itself. */
  const pageOf = (app) => (app.url || '').replace(/^http:\/\/localhost:\d+/, '')

  /** What the form says about the start that is not as it was saved */
  function readStart () {
    const page = $('cfg-start-page')
    return startChanges({
      mode: getStartMode(),
      url: $('cfg-start-url').value.trim(),
      app: $('cfg-start-app').value,
      page: page.value.trim() === (page.dataset.old || '') ? undefined : page.value.trim()
    }, { mode: startMode, url: $('cfg-start-url').dataset.old, app: startApp })
  }

  // ── Commands of this page ──────────────────────────────────────────────
  async function sendNav () {
    const url = $('nav-url').value.trim()
    if (!url) return
    try {
      await api('POST', '/api/command', { cmd: 'goto', params: { url } })
    } catch (e) {
      return fail(e.message)
    }
    toast('Loading ' + url)
    $('nav-url').value = ''
    setTimeout(refresh, 600)
  }

  async function cmd (name, done) {
    try {
      await api('POST', '/api/command', { cmd: name })
    } catch (e) {
      return fail(e.message)
    }
    toast(done)
    setTimeout(refresh, 600)
  }

  async function clearBrowser () {
    if (confirm('Delete the cache, cookies and logins of all pages on the kiosk?')) await cmd('clear', 'Browser data cleared')
  }

  async function confirmRestart () {
    if (confirm('Restart AVAkiOSC now? The screen is dark for a few seconds.')) await cmd('restart_app', 'Restarting…')
  }

  async function confirmQuit () {
    if (confirm('Quit AVAkiOSC? The kiosk goes dark, and it can only be started again on the device itself.')) await cmd('quit_app', 'AVAkiOSC was closed')
  }

  /** A switch that works at once */
  async function toggleSetting (key, input) {
    const value = input.checked
    pending.add(key)
    try {
      await api('POST', '/api/config', { [key]: value })
      toast(input.labels[0].firstChild.textContent + (value ? ': on' : ': off'))
    } catch (e) {
      fail(e.message)
      input.checked = !value
    }
    pending.delete(key)
    refresh() // shows the setting as it is
  }

  async function applyRotation () {
    try {
      const r = await api('POST', '/api/screen', { rotation: $('cfg-rotation').value })
      toast(r.warning || 'Rotation applied')
    } catch (e) {
      fail(e.message)
    }
  }

  async function loadKeyboard () {
    try {
      const k = await api('GET', '/api/keyboard', undefined, 15000)
      $('tog-keyboard').checked = !!(k.enabled && k.available !== false)
    } catch { /* stays off */ }
  }

  async function setKeyboard (enabled) {
    try {
      await api('POST', '/api/keyboard', { enabled })
      toast(enabled ? 'On-screen keyboard: on' : 'On-screen keyboard: off')
    } catch (e) {
      fail(e.message)
    }
    loadKeyboard()
  }

  // ── Pictures of the screensaver ────────────────────────────────────────
  async function loadScreensaver (isRetry) {
    try {
      const { logo, backgrounds } = await api('GET', '/api/screensaver', undefined, 15000)
      hasSaverPictures = true
      $('saver-logo').hidden = logo !== 'own'
      if (logo === 'own') $('saver-logo').src = '/api/screensaver/logo?' + Date.now()
      $('saver-logo-text').textContent = { own: 'Your own', standard: 'The usual one', none: 'None, only the clock' }[logo] || ''
      $('saver-logo-standard').disabled = logo === 'standard'
      $('saver-logo-none').disabled = logo === 'none'
      $('saver-backgrounds').hidden = !backgrounds.length
      $('saver-backgrounds').innerHTML = backgrounds.map((name, idx) => `<div class="background">
        <img src="/api/screensaver/backgrounds/${esc(encodeURIComponent(name))}" alt="Background ${idx + 1}" loading="lazy">
        <button class="btn" aria-label="Delete background ${idx + 1}" onclick="${call('deleteBackground', name)}">Delete</button>
      </div>`).join('')
    } catch (e) { if (!isRetry) fail(e.message) }
  }

  async function saverCall (method, path, message) {
    try {
      await api(method, '/api/screensaver/' + path)
      toast(message)
    } catch (e) { fail(e.message) }
    loadScreensaver()
  }

  function deleteBackground (name) {
    if (confirm('Delete this background?')) saverCall('DELETE', 'backgrounds/' + encodeURIComponent(name), 'Deleted')
  }

  /** Any picture that this browser can read, as one that the kiosk can. Drawings (SVG) become as large as allowed. */
  async function toPicture (file, maxWidth, maxHeight, type) {
    const url = URL.createObjectURL(file)
    try {
      const img = new Image()
      img.src = url
      await img.decode().catch(() => { throw new Error(`${file.name}: this browser cannot read the picture`) })
      const fit = Math.min(maxWidth / img.naturalWidth, maxHeight / img.naturalHeight)
      const scale = file.type === 'image/svg+xml' ? fit : Math.min(fit, 1)
      const canvas = document.createElement('canvas')
      canvas.width = Math.max(Math.round(img.naturalWidth * scale), 1)
      canvas.height = Math.max(Math.round(img.naturalHeight * scale), 1)
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height)
      return await new Promise(resolve => canvas.toBlob(resolve, type, 0.88))
    } finally { URL.revokeObjectURL(url) }
  }

  async function sendPicture (path, picture) {
    const r = await fetch(location.origin + '/api/screensaver/' + path, { method: 'POST', headers: { 'X-AVAkiOSC': '1' }, body: picture })
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`)
  }

  async function uploadLogo (input) {
    try {
      await sendPicture('logo', await toPicture(input.files[0], 1200, 600, 'image/png'))
      toast('Logo saved')
    } catch (e) { fail(e.message) }
    input.value = ''
    loadScreensaver()
  }

  async function uploadBackgrounds (input) {
    const files = [...input.files]
    const problems = []
    $('saver-add').disabled = true
    for (const [idx, file] of files.entries()) {
      $('saver-add').textContent = `Sending ${idx + 1} of ${files.length}…`
      try { await sendPicture('backgrounds', await toPicture(file, 3840, 3840, 'image/jpeg')) } catch (e) { problems.push(e.message) }
    }
    $('saver-add').disabled = false
    $('saver-add').textContent = 'Add pictures…'
    input.value = ''
    if (problems.length) fail(problems.join('. '))
    else toast(files.length === 1 ? 'Background added' : `${files.length} backgrounds added`)
    loadScreensaver()
  }

  // ── Commands for a control system ──────────────────────────────────────
  const COPY_SYMBOL = '<svg class="symbol" viewBox="0 0 24 24" aria-label="Copy"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>'

  const getProtocol = () => document.querySelector('[name=protocol]:checked').value

  function renderCommands () {
    if (!device) return
    const protocol = getProtocol()
    const hosts = [...new Set([...(device.ip_addresses || []), ...(device.mdns ? [device.hostname + '.local'] : []), device.hostname])]
    const hostHtml = hosts.map(h => `<option>${esc(h)}</option>`).join('')
    const select = $('target-host')
    if (select.dataset.html !== hostHtml) {
      const chosen = select.value || location.hostname
      select.innerHTML = select.dataset.html = hostHtml
      if (hosts.includes(chosen)) select.value = chosen
    }
    const isHttp = protocol === 'http'
    $('target-port').textContent = isHttp ? device.web_port : protocol === 'osc' ? device.osc_port : device.udp_text_port
    $('target-url-row').hidden = !isHttp
    $('target-url').textContent = `http://${select.value}:${device.web_port}/api/command`
    $('target-note').textContent = isHttp ? 'Send each command as the body of a POST request, with Basic authentication: the user and password of this web admin.'
      : protocol === 'osc' ? 'Send OSC over UDP. Enter the address and the value separately. OSC has no password.'
        : device.needs_signature ? 'Send plain text over UDP. This device needs a signature (HMAC-SHA256, hex) after every command, because hmac_secret is set.'
          : 'Send plain text over UDP, one command in each packet.'
    const samples = { url: $('sample-url').value.trim() || 'https://example.com', name: $('sample-app').value.trim() || 'my-app', seconds: Number($('sample-seconds').value) || 0 }
    const list = COMMANDS.filter(c => isHttp || !c.isOnlyHttp)
    const reason = (c) => c.feature ? whyNot(device.features, c.feature) : ''
    const html = [...new Set(list.map(c => c.group))].map(group => `<h3>${group}</h3><div class="group">${list.filter(c => c.group === group).map(c =>
      `<div class="command"><strong>${c.title}</strong><small class="muted"> ${c.text}</small>${reason(c) ? `<small class="muted reason">${esc(reason(c))}</small>` : ''}<div class="lines">${commandLines(c, protocol, samples).map(({ label, text }) =>
        `<button class="copy" data-copy="${esc(text)}" title="Copy" ${reason(c) ? 'disabled' : ''}><code>${esc(text)}</code>${label ? `<span>${label}</span>` : ''}${COPY_SYMBOL}</button>`).join('')}</div></div>`).join('')}</div>`).join('')
    const box = $('commands-list')
    if (box.dataset.html !== html) box.innerHTML = box.dataset.html = html
    $('commands-all').dataset.copy = [`${select.value} ${protocol.toUpperCase()} port ${$('target-port').textContent}`,
      ...list.filter(c => !reason(c)).map(c => `${c.title}: ${commandLines(c, protocol, samples).map(l => l.text).join(protocol === 'osc' ? ' ' : ' | ')}`)].join(String.fromCharCode(10))
  }

  // ── Apps ───────────────────────────────────────────────────────────────
  let appsShown = false
  let openPanel = null   // { name, kind: 'log' | 'data' }
  const uploading = new Set() // the buttons of the uploads that run

  const appPath = (name, action) => `/api/apps/${encodeURIComponent(name)}${action ? '/' + action : ''}`

  /** A change to the apps. The list is loaded again, whatever came of it. */
  async function appsCall (method, path, body, done) {
    try {
      await api(method, path, body)
      if (done) toast(done)
      return true
    } catch (e) {
      fail(e.message)
      return false
    } finally {
      loadApps()
    }
  }

  const setAppsEnabled = (enabled) => appsCall('POST', '/api/apps/-/enabled', { enabled }, enabled ? 'Apps switched on' : 'All apps stopped')
  const installRuntime = () => appsCall('POST', '/api/apps/-/runtime', undefined, 'Downloading Node.js…')

  const loadApps = once(async () => {
    let answer
    try { answer = await api('GET', '/api/apps', undefined, 20000) } catch { return }
    if (!Array.isArray(answer.apps)) return // the list from before stays
    appsState = { ...answer, runtime: answer.runtime || {} }
    showApps()
    if (openPanel && !appsState.apps.some(a => a.name === openPanel.name)) openPanel = null
    if (openPanel && openPanel.kind === 'log') await loadLog()
    if (openPanel && openPanel.kind === 'data') await loadOutputs()
  })

  function showApps () {
    const { enabled, runtime, apps } = appsState
    $('apps-runtime').textContent = runtime.installing ? 'Installing Node.js…'
      : runtime.installed ? `Node.js ${runtime.node_version} · npm ${runtime.npm_version || '?'}` : 'Node.js is not installed'
    $('apps-runtime-btn').hidden = !!(runtime.installing || runtime.installed)
    $('apps-runtime-btn').textContent = runtime.install_failed ? 'Try again' : 'Install Node.js'
    $('apps-runtime-log').hidden = !runtime.log
    $('apps-runtime-log').textContent = runtime.log || ''
    $('apps-toggle').checked = enabled
    $('apps-body').hidden = !enabled

    $('room-runtime').hidden = runtime.installed && !runtime.installing
    $('room-runtime-text').textContent = runtime.installing ? 'Is being downloaded…' : runtime.install_failed ? 'The download failed. Its log is on the Apps page' : 'Rooms need it. It is downloaded from nodejs.org'
    $('room-runtime-btn').hidden = !!runtime.installing
    $('room-runtime-btn').textContent = runtime.install_failed ? 'Try again' : 'Install Node.js'

    const projects = apps.filter(a => a.roomwire)
    const others = apps.filter(a => !a.roomwire)
    if (!appsShown) { // later they stay as the user left them
      $('app-add').open = !others.length
      $('room-add').open = !projects.length
    }
    appsShown = true
    $('apps-empty').hidden = !!others.length
    $('apps-list').hidden = !others.length
    $('rooms-empty').hidden = !!projects.length
    for (const button of [$('app-upload'), $('room-import')]) if (!uploading.has(button)) button.disabled = !runtime.installed

    $('app-names').innerHTML = apps.map(a => `<option value="${esc(a.name)}">`).join('')
    if (!$('sample-app').value && document.activeElement !== $('sample-app') && apps.length) $('sample-app').value = apps[0].name
    renderApps($('apps-list'), others, 'app', appHead)
    renderApps($('rooms-list'), projects, 'app group project', projectHead)
    renderStartApps()
    applyFeatures()
    renderCommands()
  }

  /** Only the head of each app is drawn again, so that a form stays as it is while somebody types. */
  function renderApps (list, apps, look, head) {
    for (const el of [...list.children]) if (!apps.some(a => 'approw-' + a.name === el.id)) el.remove()
    for (const a of apps) {
      let el = $('approw-' + a.name)
      if (!el) {
        el = document.createElement('div')
        el.className = look
        el.id = 'approw-' + a.name
        el.innerHTML = '<div class="app-top"></div><div class="app-panel" hidden></div>'
        list.append(el)
      }
      const html = head(a)
      const top = el.firstElementChild
      if (top.dataset.html !== html) redraw(top, html)
    }
  }

  /** The keyboard stays in the row. */
  function redraw (box, html) {
    const read = () => [...box.querySelectorAll('button, input, a')].map(el => ({
      el, code: el.getAttribute('onclick') || el.getAttribute('onchange') || el.getAttribute('href'),
      isButton: el.tagName === 'BUTTON', isOff: el.disabled, isDanger: el.classList.contains('btn-danger')
    }))
    const before = read()
    const focused = before.find(c => c.el === document.activeElement)
    box.innerHTML = box.dataset.html = html
    if (!focused) return
    const now = read()
    now[focusAfter(focused.code, before.filter(c => c.isButton).indexOf(focused), now)]?.el.focus({ preventScroll: true })
  }

  /** The app that loads at the start */
  const isHome = (a) => appsState.home === a.name

  const button = (code, label, on = true, look = '') => `<button class="btn ${look}" ${on ? '' : 'disabled'} onclick="${code}">${label}</button>`

  /** Green while it is on. An app that lost its page can still be switched off. */
  function startButton (a, isReady, page) {
    const isOn = isHome(a) && (page === undefined || pageOf(a) === page)
    return `<button class="btn" aria-pressed="${isOn}" ${isOn || isReady ? '' : 'disabled'} onclick="${call('loadAtStart', a.name, !isOn, page)}">Load at start</button>`
  }

  async function loadAtStart (name, enabled, page) {
    const done = enabled ? 'Loads at the start now' : 'No longer starts by itself. The website loads at the start'
    if (!await appsCall('POST', appPath(name, 'home'), { enabled, page }, done)) return
    const c = await getConfig().catch(() => null)
    if (c && isLoaded) loadStart(c) // an address that somebody is typing stays
    refresh()
  }

  const autostartSwitch = (a) => `<label class="actions muted end" ${isHome(a) ? 'title="Always on for what loads at the start"' : ''}>Start with AVAkiOSC <input type="checkbox" role="switch" class="switch" ${a.autostart || isHome(a) ? 'checked' : ''} ${isHome(a) ? 'disabled' : ''} onchange="${esc(`setAutostart(${JSON.stringify(a.name)}, this)`)}"></label>`

  async function setAutostart (name, input) {
    const enabled = input.checked
    const done = `${name}: ${enabled ? 'starts' : 'no longer starts'} with AVAkiOSC`
    if (!await appsCall('POST', appPath(name, 'autostart'), { enabled }, done)) input.checked = !enabled
  }

  const messages = (a) => `${a.error ? `<div class="app-err">${esc(a.error)}</div>` : ''}${a.note ? `<div class="app-note">${esc(a.note)}</div>` : ''}`

  function appHead (a) {
    const [text, look] = appPill(a)
    const { isInstalled, isOn, canShow, canRestart } = appRules(a)
    const link = a.url && a.url.replace('//localhost:', `//${location.hostname}:`)
    const act = (action, label, on, look) => button(call('appAction', a.name, action), label, on, look)
    return `<div class="app-head">
        <strong>${esc(a.name)}</strong><span class="pill ${look}">${text}</span>
        <span class="muted">${esc([a.kind === 'node-red' ? 'Node-RED' : 'Node.js', a.version && 'v' + a.version, a.port && 'port ' + a.port, a.description].filter(Boolean).join(' · '))}</span>
        ${/^https?:\/\//i.test(link) && a.state === 'active' ? `<a href="${esc(link)}" target="_blank" rel="noopener">Open here</a>` : ''}
        ${autostartSwitch(a)}
      </div>
      ${messages(a)}${a.status === 'ready' && !a.url ? '<div class="app-note">No page found. To show the app on the kiosk, enter its page under Data.</div>' : ''}
      <div class="actions">
        ${act('show', 'Show on kiosk', canShow, 'btn-primary')}
        ${a.status === 'failed' ? act('retry', 'Try again') : isOn ? act('stop', 'Stop') : act('start', 'Start', isInstalled)}
        ${act('restart', 'Restart', canRestart)}
        ${startButton(a, canShow)}
        ${button(call('togglePanel', a.name, 'data'), 'Data')}
        ${button(call('togglePanel', a.name, 'log'), 'Log')}
        ${act('reinstall', 'Reinstall', a.status !== 'installing')}
        ${button(call('deleteApp', a.name), 'Delete…', true, 'btn-danger end')}
      </div>`
  }

  // ── Roomwire ───────────────────────────────────────────────────────────
  function projectHead (a) {
    const [text, look] = appPill(a)
    const { title, core } = a.roomwire
    const rooms = a.roomwire.rooms || []
    const { isInstalled, isOn, canShow, canRestart } = appRules(a)
    const act = (action, label, on) => button(call('appAction', a.name, action), label, on)
    const row = (page, name, note) => `<div class="row"><span>${esc(name)}${note ? `<small>${esc(note)}</small>` : ''}</span><span class="control">
        ${button(call('showRoom', a.name, page), 'Show on kiosk', canShow, 'btn-primary')}
        ${startButton(a, canShow, page)}</span></div>`
    const pages = rooms.map(r => ['/' + encodeURIComponent(r.id), r.title === r.id ? 'Room ' + r.id : r.title])
    if (rooms.length > 1) pages.push(['/', 'List of rooms', 'To choose a room on the screen'])
    // Another page may have been entered under Startup. It needs a button too, to switch it off
    if (isHome(a) && !pages.some(([page]) => page === pageOf(a))) pages.push([pageOf(a), 'Page ' + pageOf(a)])
    return `<div class="app-head"><strong>${esc(title || a.name)}</strong><span class="pill ${look}">${text}</span>${autostartSwitch(a)}</div>
      ${messages(a)}
      <div class="row"><span>Q-SYS Core</span><span class="value">${esc(core || (isOn ? 'connecting…' : '—'))}</span></div>
      ${pages.map(page => row(...page)).join('')}
      <div class="actions">
        ${button(call('togglePanel', a.name, 'data'), 'Connection')}
        ${button(call('togglePanel', a.name, 'log'), 'Log')}
        ${a.status === 'failed' ? act('retry', 'Try again') : isOn ? act('stop', 'Stop') + act('restart', 'Restart', canRestart) : act('start', 'Start', isInstalled)}
        ${button(call('deleteApp', a.name), 'Delete…', true, 'btn-danger end')}
      </div>`
  }

  const showRoom = (name, page) => appsCall('POST', appPath(name, 'show'), { page }, 'Shown on the kiosk')

  function appAction (name, action) {
    const done = { show: 'shown on the kiosk', stop: 'stopped', start: 'started', restart: 'restarted', retry: 'is being installed', reinstall: 'is being installed' }
    return appsCall('POST', appPath(name, action), {}, `${name} ${done[action]}`)
  }

  async function deleteApp (name) {
    if (!confirm(`Delete ${name} with its data?`)) return
    // loadApps closes the panel of an app that is gone
    return appsCall('DELETE', appPath(name), undefined, `${name} deleted`)
  }

  // ── Uploads ────────────────────────────────────────────────────────────
  /** Only one of the two can be uploaded. */
  function clearOther (id) {
    if ($(id).value) $(id).value = ''
  }

  function uploadApp () {
    const pasted = $('app-paste').value.trim()
    const folder = [...$('app-folder').files]
    const file = $('app-file').files[0] || (folder.length && packFolder(folder)) || (pasted && new File([pasted], 'flows.json'))
    if (!file) return fail('Choose a file or a folder, or paste flows')
    upload(file, { filename: file.name, name: $('app-name').value.trim(), port: $('app-port').value.trim() }, $('app-upload'), 'Upload', (r) => {
      for (const id of ['app-file', 'app-folder', 'app-name', 'app-port', 'app-paste']) $(id).value = ''
      $('app-add').open = false
      return `${r.name} ${r.replaced ? 'replaced' : 'uploaded'} on port ${r.port}, installing…`
    }, 'log')
  }

  function importProject () {
    const file = $('room-file').files[0]
    if (!file) return fail('Choose the package from Roomwire Studio')
    upload(file, { kind: 'roomwire', filename: file.name }, $('room-import'), 'Import', () => {
      $('room-file').value = ''
      $('room-add').open = false
      return 'Imported. Enter the address of the Q-SYS Core under Connection'
    }, 'data')
  }

  /** onDone returns what to say, and then the panel of the app opens. */
  function upload (file, query, button, label, onDone, panel) {
    const TOO_LARGE = 'Upload failed: The file is larger than 1 GB'
    if (file.size > 1024 * 1024 * 1024) return fail(TOO_LARGE)
    const xhr = new XMLHttpRequest()
    const finish = (message, isError) => {
      uploading.delete(button)
      button.disabled = false
      button.textContent = label
      toast(message, isError)
    }
    uploading.add(button)
    button.disabled = true
    xhr.open('POST', '/api/apps?' + new URLSearchParams(query))
    xhr.setRequestHeader('X-AVAkiOSC', '1')
    xhr.upload.onprogress = e => { button.textContent = e.loaded < e.total ? Math.floor(100 * e.loaded / e.total) + ' %' : 'Unpacking…' }
    xhr.onerror = () => { finish('Upload failed: no connection, or a file could not be read', true); loadApps() }
    xhr.onload = async () => {
      let r = {}
      try { r = JSON.parse(xhr.responseText) } catch { /* shown as status */ }
      if (!r.ok) {
        finish(xhr.status === 413 ? TOO_LARGE : 'Upload failed: ' + (r.error || `HTTP ${xhr.status}`), true)
        return loadApps()
      }
      finish(onDone(r))
      await loadApps()
      if (!openPanel || openPanel.name !== r.name || openPanel.kind !== panel) togglePanel(r.name, panel)
    }
    xhr.send(file)
  }

  // ── Log and data of an app ─────────────────────────────────────────────
  function togglePanel (name, kind) {
    if (!$('approw-' + name)) return
    const isSame = openPanel && openPanel.name === name && openPanel.kind === kind
    const old = openPanel && $('approw-' + openPanel.name)
    if (old) {
      old.lastElementChild.hidden = true
      old.lastElementChild.replaceChildren() // or its fields would be there twice
    }
    openPanel = isSame ? null : { name, kind }
    if (isSame) return
    const panel = $('approw-' + name).lastElementChild
    panel.hidden = false
    panel.innerHTML = kind === 'log' ? '<pre class="log-box"></pre>' : ''
    if (kind === 'log') loadLog(); else loadData()
  }

  async function loadLog () {
    const { name } = openPanel
    try {
      const { log } = await api('GET', appPath(name, 'log'), undefined, 15000)
      const box = $('approw-' + name).querySelector('.log-box')
      if (!box || box.textContent === log) return
      const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 20
      box.textContent = log
      if (atEnd) box.scrollTop = box.scrollHeight
    } catch { /* deleted meanwhile */ }
  }

  const DATA_FIELDS = '[data-input], #app-page, #new-name, #new-value'
  const fieldKey = (field) => field.dataset.input || field.id

  /** removed: the input that was just removed. What is typed into the other fields stays then. */
  async function loadData (removed) {
    const { name } = openPanel
    let d
    try { d = await api('GET', appPath(name, 'data')) } catch (e) { return fail(e.message) }
    if (openPanel?.name !== name || openPanel.kind !== 'data') return // closed meanwhile
    const panel = $('approw-' + name).lastElementChild
    const { roomwire } = appsState.apps.find(a => a.name === name) || {}
    const typed = new Map(removed === undefined ? [] : [...panel.querySelectorAll(DATA_FIELDS)]
      .filter(f => f.value !== f.dataset.old && f.dataset.input !== removed).map(f => [fieldKey(f), f.value]))
    panel.innerHTML = roomwire ? projectForm(d) : `<form onsubmit="saveData();return false">
      <h3>Inputs</h3>
      <div class="data-grid">${(d.inputs || []).map(inputField).join('') || '<span class="muted">This app does not ask for any.</span>'}</div>
      <h3>Add a variable (process.env)</h3>
      <div class="data-grid"><input type="text" id="new-name" aria-label="Name of the variable" placeholder="NAME" autocomplete="off"><input type="text" id="new-value" aria-label="Value of the variable" placeholder="Value" autocomplete="off"></div>
      <h3>Page on the kiosk</h3>
      <input type="text" id="app-page" aria-label="Page on the kiosk" data-old="${esc(d.page)}" value="${esc(d.page)}" placeholder="${esc(d.found_page || 'none found, such as /dashboard')}" autocomplete="off">
      <div class="actions save"><button class="btn btn-primary">Save</button></div>
    </form><h3>Outputs</h3><table class="outputs"><tbody id="app-outputs"></tbody></table>`
    renderOutputs(d.outputs)
    for (const field of panel.querySelectorAll(DATA_FIELDS)) {
      field.dataset.old = field.value // as the browser holds it, so that only what is typed counts as changed
      if (typed.has(fieldKey(field))) field.value = typed.get(fieldKey(field))
    }
  }

  const projectForm = (d) => `<form onsubmit="saveData();return false">
      <div class="data-grid">${(d.inputs || []).map(inputField).join('')}</div>
      <div class="actions save"><button class="btn btn-primary">Save</button></div>
    </form><h3>State</h3><table class="outputs"><tbody id="app-outputs"></tbody></table>`

  function renderOutputs (outputs) {
    const text = (v) => v === undefined ? '—' : typeof v === 'string' ? v : JSON.stringify(v)
    $('app-outputs').innerHTML = (outputs || []).map(o => `<tr><td>${esc(o.label)}</td><td>${esc(text(o.value))}</td></tr>`).join('') || '<tr><td class="muted">None yet.</td></tr>'
  }

  async function loadOutputs () {
    try {
      const { outputs } = await api('GET', appPath(openPanel.name, 'data'), undefined, 15000)
      if ($('app-outputs')) renderOutputs(outputs)
    } catch { /* deleted meanwhile */ }
  }

  /** Not when another panel was opened meanwhile: what is typed there stays. */
  function reloadData (name, removed) {
    if (openPanel?.name === name && openPanel.kind === 'data') loadData(removed)
  }

  async function saveData () {
    if (!openPanel) return
    const { name } = openPanel
    const fields = [...$('approw-' + name).querySelectorAll('[data-input]')].filter(f => f.value !== f.dataset.old)
    // Empty means "the default of the app" for a variable that was only found in it, and that is not an empty text
    const inputs = fields.map(f => f.dataset.found && !f.value ? { name: f.dataset.input, remove: true } : { name: f.dataset.input, value: f.value, type: f.dataset.type })
    if ($('new-name') && $('new-name').value.trim()) inputs.push({ name: $('new-name').value.trim(), value: $('new-value').value })
    const page = $('app-page')
    if (page && page.value !== page.dataset.old && !await appsCall('POST', appPath(name, 'page'), { page: page.value })) return
    if (inputs.length && !await appsCall('POST', appPath(name, 'inputs'), { inputs })) return
    toast('Saved')
    reloadData(name)
  }

  async function removeInput (input) {
    if (!openPanel) return
    const { name } = openPanel
    if (await appsCall('POST', appPath(name, 'inputs'), { inputs: [{ name: input, remove: true }] })) reloadData(name, input)
  }

  // ── IP settings ────────────────────────────────────────────────────────
  let netInterfaces = []
  let netMode = 'auto'
  let netTrial = null   // { device, mode, address, before, is_applied, seconds, ending: '', 'keep' or 'undo' }

  async function loadNetwork () {
    let data = {}
    let problem = ''
    try { data = await api('GET', '/api/network', undefined, 30000) } catch (e) { problem = e.message }
    netInterfaces = data.interfaces || []
    const selected = $('net-iface').value
    $('net-iface').innerHTML = netInterfaces.map((iface, idx) => `<option value="${idx}">${esc(iface.device)} — ${esc(iface.connection)}${iface.is_up === false ? ' (not connected)' : ''}</option>`).join('') || '<option value="">—</option>'
    const idx = netInterfaces[selected] ? selected : Math.max(netInterfaces.findIndex(i => i.is_up !== false), 0)
    $('net-iface').value = netInterfaces.length ? idx : ''
    showNetInterface(idx)
    // Where nothing can be changed at all, features says why
    const isAble = device && !whyNot(device.features, 'network')
    $('net-none').textContent = isAble && !netInterfaces.length ? problem || 'No network settings that can be changed here were found. Change the address in the settings of the system.' : ''
    $('net-none').hidden = !$('net-none').textContent
    $('net-apply').disabled = !netInterfaces.length || !!netTrial
    applyFeatures()
    if (data.trial && !netTrial) followTrial(data.trial)
  }

  function showNetInterface (idx) {
    const iface = netInterfaces[idx] || { mode: 'auto', address: '', prefix: '24', gateway: '', dns: '' }
    setNetMode(iface.mode)
    $('net-address').value = iface.address || ''
    $('net-prefix').value  = iface.prefix || '24'
    $('net-gateway').value = iface.gateway || ''
    $('net-dns').value     = iface.dns || ''
  }

  function setNetMode (mode) {
    netMode = mode
    for (const [id, value] of [['net-mode-dhcp', 'auto'], ['net-mode-static', 'manual']]) {
      $(id).setAttribute('aria-pressed', mode === value)
      $(id).className = 'seg' + (mode === value ? ' active' : '')
    }
    $('net-static-fields').hidden = mode !== 'manual'
  }

  async function saveNetwork () {
    const iface = netInterfaces[$('net-iface').value]
    if (!iface) return
    const settings = {
      device:     iface.device,
      connection: iface.connection,
      mode:       netMode,
      address:    $('net-address').value.trim(),
      prefix:     $('net-prefix').value.trim(),
      gateway:    $('net-gateway').value.trim(),
      dns:        $('net-dns').value.trim()
    }
    $('net-apply').disabled = true
    try {
      const { seconds = 180 } = await api('POST', '/api/network', settings)
      followTrial({ device: iface.device, mode: netMode, address: netMode === 'manual' ? settings.address : '', is_applied: false, seconds })
    } catch (e) {
      $('net-apply').disabled = false
      fail(e.message)
    }
  }

  /** Asks this address and the new one in turn until the trial is over, and moves to the new one as soon as it answers. */
  async function followTrial (trial) {
    netTrial = { ending: '', ...trial }
    let end = Date.now() + trial.seconds * 1000
    let isReached = true
    const port = location.port ? ':' + location.port : ''
    const pageAt = (host) => `http://${host}${port}/`
    const next = pageAt(trial.address || $('addr-web').textContent.replace('http://', '').split(':')[0])
    const show = () => {
      const left = Math.max(Math.round((end - Date.now()) / 1000), 0)
      const time = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`
      const canKeep = isReached && netTrial.is_applied && !netTrial.ending
      $('net-trial').hidden = false
      $('net-apply').disabled = true
      $('net-trial-buttons').hidden = !canKeep
      $('net-trial-title').textContent = canKeep ? 'Keep the new IP settings?' : netTrial.ending ? 'Going back to the old IP settings…' : 'Trying the new IP settings…'
      $('net-trial-text').textContent = netTrial.ending ? '' : canKeep
        ? `${netTrial.device}: ${netTrial.address || 'automatic (DHCP)'}. The old settings come back in ${time}`
        : `This page moves to ${next} when it answers there; log in again and press Keep. Otherwise the old settings come back in ${time}`
    }
    show()
    const clock = setInterval(show, 1000)
    try {
      while (true) {
        await new Promise(resolve => setTimeout(resolve, 1500))
        try {
          const data = await api('GET', '/api/network', undefined, 4000)
          isReached = true
          if (!data.trial) break
          Object.assign(netTrial, data.trial)
          end = Date.now() + data.trial.seconds * 1000
        } catch {
          isReached = false
          const pages = [next, ...netTrial.before ? [pageAt(netTrial.before)] : []]
          for (const page of pages.filter(page => page !== location.origin + '/')) {
            // Without the login: any answer will do
            const abort = new AbortController()
            const timer = setTimeout(() => abort.abort(), 3000)
            const answers = await fetch(page, { mode: 'no-cors', signal: abort.signal }).then(() => true, () => false)
            clearTimeout(timer)
            if (answers) {
              location.href = page + '#network'
              return
            }
          }
          if (Date.now() > end + 60000) {
            $('net-trial-title').textContent = 'No answer'
            $('net-trial-text').textContent = 'The old settings should be back: open the web admin at the address from before.'
            return
          }
        }
      }
    } finally { clearInterval(clock) }
    if (netTrial.ending !== 'keep') toast('The old IP settings are back')
    netTrial = null
    $('net-trial').hidden = true
    loadNetwork()
  }

  async function endTrial (action) {
    try {
      await api('POST', '/api/network/' + action)
      netTrial.ending = action   // followTrial does the rest
      $('net-trial-buttons').hidden = true
      if (action === 'keep') toast('The new IP settings stay')
    } catch (e) { fail(e.message) }
  }

  // ── Schedules and the clock ────────────────────────────────────────────
  const DAY_NAMES = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
  let schedules = []

  function renderSchedules (list) {
    schedules = list.map(e => ({ ...e }))  // deep copy
    const container = $('sched-list')
    if (!schedules.length) {
      container.innerHTML = '<div class="row muted">No times yet</div>'
      return
    }
    container.innerHTML = schedules.map((entry, idx) => `
      <div class="row schedule" id="sched-${idx}">
        <div class="actions">
          <input type="time" aria-label="Time" value="${esc(entry.time)}" onchange="updateSchedField(${idx},'time',this.value)">
          <select aria-label="How often" onchange="updateSchedField(${idx},'type',this.value)">
            <option value="daily" ${entry.type === 'daily' ? 'selected' : ''}>Every day</option>
            <option value="weekly" ${entry.type === 'weekly' ? 'selected' : ''}>On these days</option>
          </select>
          <div class="days" id="sched-days-${idx}" ${entry.type === 'weekly' ? '' : 'hidden'}>${dayButtons(idx)}</div>
        </div>
        <input type="checkbox" role="switch" class="switch" aria-label="Use this time" ${entry.enabled ? 'checked' : ''} onchange="toggleSchedEnabled(${idx},this.checked)">
        <button class="btn btn-danger" onclick="deleteSchedule(${idx})">Remove</button>
      </div>`).join('')
  }

  const dayButtons = (idx) => DAY_NAMES.map((name, day) =>
    `<button class="day" aria-pressed="${(schedules[idx].days || []).includes(day)}" onclick="toggleDay(${idx},${day})">${name}</button>`).join('')

  function addSchedule () {
    schedules.push({ enabled: true, time: '08:00', type: 'daily', days: [1, 2, 3, 4, 5] })
    renderSchedules(schedules)
  }

  function deleteSchedule (idx) {
    schedules.splice(idx, 1)
    renderSchedules(schedules)
  }

  function toggleSchedEnabled (idx, val) {
    schedules[idx].enabled = val
  }

  function updateSchedField (idx, key, val) {
    schedules[idx][key] = val
    if (key === 'type') $(`sched-days-${idx}`).hidden = val !== 'weekly'
  }

  function toggleDay (idx, day) {
    const days = schedules[idx].days || []
    const pos = days.indexOf(day)
    if (pos >= 0) days.splice(pos, 1); else days.push(day)
    schedules[idx].days = days
    const box = $(`sched-days-${idx}`)
    box.innerHTML = dayButtons(idx)
    box.children[day].focus()
  }

  async function saveSchedulerNtp () {
    const isSaved = await save(() => ({
      ...isEdited('cfg-ntp') && { ntp_server: $('cfg-ntp').value.trim() },
      ...JSON.stringify(schedules) !== oldSchedules && { reload_schedules: schedules }
    }), 'Saved')
    if (!isSaved) return
    const c = await getConfig().catch(() => null)
    if (c) loadClock(c)
  }

  async function syncNtpNow () {
    toast('Setting the clock…')
    try {
      await api('POST', '/api/command', { cmd: 'sync_ntp' })
    } catch (e) {
      return fail('Sync failed: ' + e.message)
    }
    toast('The clock is set')
    refresh()
  }

  // ── Update ─────────────────────────────────────────────────────────────
  let update = null       // the last answer of /api/update
  let updateLocal = ''    // 'checking' or 'starting', see updateView
  let updateLostAt = 0    // since when there is no answer
  let updateStart = null  // when Update was pressed, and what was shown then
  let updateAskedAt = 0
  let pageVersion = ''    // of the program that this page came from

  const askUpdate = (method, path, wait) => api(method, path, undefined, wait, true)

  const loadUpdate = once(async () => {
    updateAskedAt = Date.now()
    let answer
    try { answer = await askUpdate('GET', '/api/update', 5000) } catch { /* the program restarts: ask again, say nothing */ }
    showUpdate(answer)
  })

  function showUpdate (answer) {
    if (!answer || !answer.version || !answer.state) {
      updateLostAt = updateLostAt || Date.now()
      return renderUpdate()
    }
    updateLostAt = 0
    update = answer
    // The new program may already answer while it is still being checked, and go back afterwards
    if (pageVersion && answer.version !== pageVersion && !UPDATE_BUSY.includes(answer.state)) return location.reload()
    pageVersion = pageVersion || answer.version
    // The work may show only a moment after Update was pressed
    if (updateLocal === 'starting' && updateStart && (UPDATE_BUSY.includes(answer.state) ||
        (answer.state === 'failed' && answer.error !== updateStart.error) || Date.now() - updateStart.at > 15000)) updateLocal = ''
    renderUpdate()
  }

  function renderUpdate () {
    const view = updateView(update, updateLocal, updateLostAt ? Date.now() - updateLostAt : null)
    for (const key of ['installed', 'latest', 'checked', 'step', 'note']) {
      const el = $('upd-' + key)
      if (el.textContent !== view[key]) el.textContent = view[key]
    }
    $('upd-latest').classList.toggle('bad', view.isBad)
    $('upd-progress-row').hidden = view.progress == null
    if (view.progress >= 0 && view.progress != null) $('upd-progress').value = view.progress
    else $('upd-progress').removeAttribute('value')
    $('upd-check').disabled = !view.canCheck
    $('upd-install').hidden = !view.install
    $('upd-install').textContent = view.install
    $('upd-install').disabled = !view.canInstall
    $('upd-note').hidden = !view.note
    $('upd-notes').hidden = !view.notes
    if (view.notes) $('upd-notes').href = view.notes
    $('upd-manual').hidden = !view.download
    if (view.download) $('upd-download').href = view.download
  }

  /** The only time that the internet is asked: with the button, and when the System page is opened. */
  async function checkUpdate (isByItself) {
    updateLocal = 'checking'
    renderUpdate()
    try {
      const answer = await askUpdate('POST', '/api/update/check', 25000)
      updateLocal = ''
      showUpdate(answer)
    } catch (e) {
      updateLocal = ''
      renderUpdate()
      if (!isByItself) fail(e.message)
    }
  }

  async function openUpdate () {
    await loadUpdate()
    if (update && !updateLostAt && !updateLocal && isCheckDue(update, Date.now())) checkUpdate(true)
  }

  async function installUpdate () {
    const { latest: version, needs_confirmation: asks, error } = update
    const question = [`Update AVAkiOSC to version ${version}?`, 'The screen goes dark for a moment. Settings and apps stay.', asks]
    if (!confirm(question.filter(Boolean).join('\n\n'))) return
    updateLocal = 'starting'
    updateStart = null
    renderUpdate()
    try {
      await api('POST', '/api/update/install', { version }, 30000)
    } catch (e) {
      updateLocal = ''
      fail(e.message)
      return loadUpdate()
    }
    updateStart = { at: Date.now(), error }
  }

  /** Every second while an update runs, also through the restart. Otherwise now and then on the System page. */
  setInterval(() => {
    if (document.hidden || loadUpdate.isBusy()) return
    const isFollowing = updateLocal === 'starting' || UPDATE_BUSY.includes(update && update.state)
    if (isFollowing || (location.hash === '#system' && Date.now() - updateAskedAt >= 5000)) loadUpdate()
  }, 1000)

  // ── Init ───────────────────────────────────────────────────────────────
  /** Not while the page is in the background, and not again before the last answer. */
  function poll (load, interval) {
    setInterval(() => { if (!document.hidden && !load.isBusy()) load() }, interval)
  }
  addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); loadApps() } })

  showSection()
  refresh().then(() => { loadNetwork(); loadKeyboard() }) // they depend on what the device has
  loadApps()
  poll(refresh, 5000)
  poll(loadApps, 3000)
</script>
</body>
</html>
"""

@app.route('/')
@require_auth
def index():
    return PAGE_TEMPLATE


@app.route('/api/status')
@require_auth
def status():
    cfg = read_config()
    result = settings(cfg)
    active = is_chrome_active(cfg)
    url, screen = shown(cfg) if active else (None, None)
    available = features(cfg)
    has_decoder = available['hardware_video'] is True
    restarts = cached('restarts', 30, get_service_restarts)
    result.update(
        version=nodeapps.VERSION,
        platform='kiosk',
        browser=browser_name(cfg),
        active=active,
        url=url,
        screen=screen,
        home=home_address(cfg) or None,
        reset_interval=result['reset_time'],
        mdns=is_announced(),
        hostname=short_hostname(),
        ip_addresses=cached('ip_addresses', 10, get_ip_addresses),
        needs_signature=bool(cfg.get('hmac_secret')),
        crashes=restarts,
        restarts=restarts,
        clock_synchronized=cached('clock', 30, is_clock_synchronized),
        hardware_video_active=bool(has_decoder and active and cached('video', 10, is_video_decoder_used)),
        features=available,
        # read by the page
        can_be_on_top=has_x11(cfg),
        has_video_decoder=has_decoder,
    )
    if has_decoder:
        result['has_video_helper'] = os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'video-decoder.so'))
    return jsonify(result)


# Commands that the kiosk service carries out, without anything to check
PLAIN_COMMANDS = ('home', 'stop', 'reload', 'clear', 'status')
ADDRESS_COMMANDS = ('goto', 'start', 'restart')
INPUT_OPTIONS = ('hide_cursor', 'disable_touch', 'disable_keyboard')
SWITCHES = (*INPUT_OPTIONS, 'test_mode', 'always_on_top', 'hardware_video')


@app.route('/api/command', methods=['POST'])
@require_auth
def command():
    body = json_body()
    cmd = body.get('cmd')
    if not isinstance(cmd, str):
        raise nodeapps.AppError('cmd must be a string')
    params = body.get('params')
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise nodeapps.AppError('params must be an object')
    args = []
    if cmd == 'quit_app':
        raise nodeapps.AppError(ALWAYS_RUNS)
    elif cmd == 'launch_at_login':
        check_available(read_config(), cmd, nodeapps.is_on(params.get('value')))
        return jsonify({'ok': True})
    # Not through the kiosk service: it may hang, and would not say whether this worked
    elif cmd == 'watchdog':
        change_config({'watchdog': nodeapps.is_on(params.get('value'))})
        cmd = 'reload_config'
    elif cmd == 'restart_app':
        # stopping an app can take a while, and the answer must not wait for that
        threading.Thread(target=restart_all, daemon=True).start()
        return jsonify({'ok': True})
    elif cmd == 'sync_ntp':
        run_ntp_tool('sync')
        return jsonify({'ok': True})
    elif cmd in ADDRESS_COMMANDS:
        if params.get('url') not in (None, ''):
            args = [nodeapps.check_url(params['url'])]
    elif cmd == 'app':
        name = str(params.get('name') or '')
        if not name:
            raise nodeapps.AppError('app needs the name of an app')
        nodeapps.url(name)  # refuses an app that is not there, or has no page
        args = [name]
    elif cmd == 'set_reset_time':
        seconds = params.get('seconds')
        if isinstance(seconds, float) and seconds.is_integer():   # such as 300.0
            seconds = int(seconds)
        if not re.fullmatch(r'\d{1,9}', str(seconds), re.ASCII):
            raise nodeapps.AppError('set_reset_time needs a whole number of seconds')
        args = [int(seconds)]
    elif cmd in SWITCHES:
        value = nodeapps.is_on(params.get('value'))
        check_available(read_config(), cmd, value)
        args = [int(value)]
    elif cmd not in PLAIN_COMMANDS:
        raise nodeapps.AppError(f'Unknown command: {cmd}')
    send_osc(cmd, *args)
    return jsonify({'ok': True})


HOME_KEYS = ('start_mode', 'start_url', 'start_app', 'start_page')


def loads_new_app(cfg, home, body, force):
    return home['start_mode'] == 'app' and (force or 'start_page' in body
                                            or any(home[key] != cfg.get(key) for key in ('start_mode', 'start_app')))


def check_page(name, new_page):
    """Refuses an app that is not there, or has no page with this one. Changes nothing."""
    old_page = nodeapps.page(name)
    try:
        if new_page is not None:
            nodeapps.set_page(name, new_page)
        nodeapps.url(name)
    except nodeapps.AppError as e:
        if 'has no page' in str(e):
            raise nodeapps.AppError(f'{name} has no page. Enter one, such as /dashboard')
        raise
    finally:
        if new_page is not None:
            nodeapps.set_page(name, old_page)


def check_home(cfg, body, force=False):
    """The settings for what loads at the start, without changing anything yet"""
    for key in HOME_KEYS:
        if key in body and not isinstance(body[key], str):
            raise nodeapps.AppError(f'{key} must be text')
    home = {key: body.get(key, cfg.get(key, DEFAULTS[key])) for key in ('start_mode', 'start_app')}
    home['start_url'] = cfg.get('start_url', DEFAULTS['start_url'])
    if home['start_mode'] not in ('website', 'app'):
        raise nodeapps.AppError('start_mode must be website or app')
    # The form also sends the address while an app is chosen, and it may be empty then
    if 'start_url' in body and (home['start_mode'] == 'website' or body['start_url'].strip()):
        home['start_url'] = nodeapps.check_url(body['start_url'])
    if loads_new_app(cfg, home, body, force):
        if not home['start_app']:
            raise nodeapps.AppError('Choose an app')
        check_page(home['start_app'], body.get('start_page'))
    return home


def apply_home(cfg, home, body, force=False):
    """An app that loads at the start starts at boot from now on. The one that loaded there before no longer
    does, unless the address of the website is its page."""
    if loads_new_app(cfg, home, body, force):
        name = home['start_app']
        if 'start_page' in body:
            nodeapps.set_page(name, body['start_page'])
        nodeapps.set_autostart(name, True)
        if nodeapps.may_run(name):
            try:
                nodeapps.start(name)
            except nodeapps.AppError:
                pass  # still being installed, starts afterwards
    before = home_app(cfg)
    after = home['start_app'] if home['start_mode'] == 'app' else nodeapps.find(home['start_url'])
    if before and before != after and nodeapps.exists(before):
        nodeapps.set_autostart(before, False)


def set_home(cfg, body, force=False):
    home = check_home(cfg, body, force)
    apply_home(cfg, home, body, force)
    return home


def show_new_home(old_home):
    """The black page after "stop" stays. A home page that is about:blank looks the same, and gives way."""
    found = read_service_state()
    if found and found['screen'] is None:
        return   # the browser is closed, and saving settings does not open it
    if old_home == 'about:blank' or (found or {}).get('screen') != 'black':
        send_osc('home')


def home_app(cfg):
    """The name of the app that loads at the start, if one does"""
    return cfg.get('start_app') if cfg.get('start_mode') == 'app' else None


def check_schedules(entries):
    """The times to reload the page, with nothing else in them"""
    if not isinstance(entries, list) or len(entries) > 100:
        raise nodeapps.AppError('reload_schedules must be a list')
    clean = []
    for entry in entries:
        time = entry.get('time') if isinstance(entry, dict) else None
        if not isinstance(time, str) or not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', time):
            raise nodeapps.AppError('Every schedule needs a time such as 08:00')
        days = entry.get('days') or []
        if entry.get('type', 'daily') not in ('daily', 'weekly') or not isinstance(days, list) \
                or not all(type(day) is int and 0 <= day <= 6 for day in days):
            raise nodeapps.AppError('A schedule is daily, or weekly with days from 0 (Sunday) to 6')
        clean.append({'enabled': bool(entry.get('enabled')), 'time': time, 'type': entry.get('type', 'daily'), 'days': sorted(set(days))})
    return clean


def config_view(cfg):
    """What GET /api/config answers"""
    result = settings(cfg)
    result['start_page'] = ''
    if result['start_app']:
        try:
            result['start_page'] = nodeapps.page(result['start_app'])
        except nodeapps.AppError:
            pass  # the app was deleted
    return result


CONFIG_SWITCHES = (*SWITCHES, 'launch_at_login', 'watchdog', 'screensaver_enabled')
CONFIG_NUMBERS = {'reset_time': 0, 'screensaver_timeout': 10, 'screensaver_interval': 5}   # with the smallest
CONFIG_KEYS = (*HOME_KEYS, *CONFIG_SWITCHES, *CONFIG_NUMBERS, 'mdns_name', 'ntp_server', 'reload_schedules')


FILE_ONLY = ('web_pass', 'hmac_secret', 'allowed_permissions')   # not in what GET answers


def check_config(cfg, body):
    """The settings to save from a request, apart from what loads at the start. Refuses all for one wrong one."""
    changes = {}
    known = config_view(cfg)
    for key, value in body.items():
        # what GET answered may come back; 1 is not true
        if key in CONFIG_KEYS or (key in known and isinstance(known[key], bool) == isinstance(value, bool) and known[key] == value):
            continue
        if key == 'kiosk':   # a setting of the desktop app
            if not isinstance(value, bool):
                raise nodeapps.AppError('kiosk must be true or false')
            if value is not True:
                raise nodeapps.AppError(ALWAYS_RUNS)
            continue
        is_of_file = key in known or key in FILE_ONLY
        raise nodeapps.AppError(f'{key} can only be changed in the config file' if is_of_file else f'Unknown setting: {key}')
    for key in CONFIG_SWITCHES:
        if key in body:
            if not isinstance(body[key], bool):
                raise nodeapps.AppError(f'{key} must be true or false')
            check_available(cfg, key, body[key])
            if key != 'launch_at_login':   # always on, nothing to save
                changes[key] = body[key]
    for key, minimum in CONFIG_NUMBERS.items():
        if key in body:
            if type(body[key]) is not int or not minimum <= body[key] <= MAX_SECONDS:
                raise nodeapps.AppError(f'{key} must be a whole number of at least {minimum}')
            changes[key] = body[key]
    for key in ('mdns_name', 'ntp_server'):
        if key in body and not isinstance(body[key], str):
            raise nodeapps.AppError(f'{key} must be text')
    if 'mdns_name' in body:
        name = body['mdns_name']
        if not isinstance(name, str) or len(name.strip().encode('utf-8', 'replace')) > 40 or not name.strip().isprintable():
            raise nodeapps.AppError('The name is too long, or has characters that cannot be shown')   # 63 bytes with the text around it
        if name.strip() != known['mdns_name']:
            changes['mdns_name'] = name.strip()
    if 'reload_schedules' in body:
        changes['reload_schedules'] = check_schedules(body['reload_schedules'])
    if 'ntp_server' in body:
        server = body['ntp_server'].strip() if isinstance(body['ntp_server'], str) else None
        if server is None or (server and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', server)):
            raise nodeapps.AppError('The time server must be a name or an IP address')
        if server != (cfg.get('ntp_server') or ''):
            changes['ntp_server'] = server
    return changes


@app.route('/api/config', methods=['GET'])
@require_auth
def get_config():
    return jsonify(config_view(read_config()))


@app.route('/api/config', methods=['POST'])
@require_auth
def update_config():
    """Saves, and tells the kiosk service, which applies it without a restart"""
    body = json_body()
    cfg = read_config()
    changes = check_config(cfg, body)
    has_home = any(key in body for key in HOME_KEYS)
    home = check_home(cfg, body) if has_home else None
    old_home = nodeapps.home_url(cfg) if has_home else None
    if 'ntp_server' in changes:
        run_ntp_tool('set', changes['ntp_server'])   # before anything else changes, because it can fail
    if has_home:
        apply_home(cfg, home, body)
        changes.update(home)
    saved = change_config(changes) if changes else cfg
    if 'mdns_name' in body:
        announce(saved)
    if 'test_mode' in changes and changes['test_mode'] != bool(cfg.get('test_mode')):
        send_osc('test_mode', int(changes['test_mode']))
    if changes:
        send_osc('reload_config')
    if has_home and not saved.get('test_mode') and nodeapps.home_url(saved) != old_home:
        show_new_home(old_home)
    return jsonify({'ok': True})


# ── Update ───────────────────────────────────────────────────────────────────
# /usr/local/sbin/avakiosc-update does the work: here it is only asked, and started through sudo
UPDATE_BUSY = ('checking', 'downloading', 'installing')
_update_lock = threading.Lock()   # one "install" at a time
_checks = []                      # one entry per check that is under way


def is_newer(version, than):
    def parts(text):
        return [int(part) for part in str(text).split('.') if part.isdigit()]
    return parts(version) > parts(than)


def update_check_file():
    """The last answer to "Check for updates", kept over a restart of the web admin (in memory of the device)"""
    return os.path.join(nodeapps._runtime_dir(), 'avakiosc-update-check.json')


def last_check():
    try:
        with open(update_check_file()) as f:
            return dict(json.load(f))
    except (OSError, ValueError, TypeError):
        return {}


def run_update_tool(command):
    try:
        r = subprocess.run([UPDATE_TOOL, command], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise nodeapps.AppError('github.com cannot be reached. Is this device connected to the internet?')
    except OSError:
        raise nodeapps.AppError(missing_tool_text(UPDATE_TOOL))
    if r.returncode:
        lines = r.stderr.strip().splitlines()
        raise nodeapps.AppError(lines[-1] if lines else 'The check for updates failed')
    return r.stdout


def update_status():
    try:
        return dict(json.loads(run_update_tool('status')))
    except (nodeapps.AppError, ValueError, TypeError):
        return {'state': 'idle'}


def look_for_update():
    _checks.append(1)
    try:
        try:
            manifest = json.loads(run_update_tool('check'))
            result = {'latest': manifest['version'], 'notes_url': manifest.get('notes_url'),
                      'has_package': 'kiosk' in manifest['files'], 'error': None}
        except (nodeapps.AppError, ValueError, KeyError, TypeError) as e:
            result = {**last_check(), 'error': str(e)}   # what was known stays
        result['checked_at'] = time.time()
        try:
            with open(update_check_file() + '.new', 'w') as f:
                json.dump(result, f)
            os.replace(update_check_file() + '.new', update_check_file())
        except OSError as e:
            print(f'Update check: {e}', flush=True)
    finally:
        _checks.pop()


def update_view(cfg):
    known, status = last_check(), update_status()
    latest, checked_at = known.get('latest'), known.get('checked_at')
    state, progress, error, updated_from = 'idle', None, known.get('error'), None
    ended = status.get('at') or 0
    if status.get('state') in UPDATE_BUSY:
        state, error = status['state'], None
        progress = status.get('progress') if state == 'downloading' else None
    # the result of an update stays until the next check, at most a day
    elif status.get('state') in ('done', 'failed') and ended > (checked_at or 0) and time.time() - ended < 86400:
        state = status['state']
        error = status.get('error') if state == 'failed' else None
        if state == 'done' and status.get('to') == nodeapps.VERSION:
            updated_from = status.get('from')
    if _checks:
        state = 'checking'
    can_install = features(cfg)['update']
    if can_install is True and latest and not known.get('has_package'):
        can_install = f'There is no package of {latest} for this device yet'
    return {
        'version': nodeapps.VERSION, 'latest': latest,
        'available': bool(latest) and is_newer(latest, nodeapps.VERSION),
        'notes_url': known.get('notes_url'), 'download_url': UPDATE_PAGE,
        'checked_at': datetime.fromtimestamp(checked_at, timezone.utc).isoformat(timespec='seconds') if checked_at else None,
        'state': state, 'progress': progress, 'error': error, 'updated_from': updated_from,
        'can_install': can_install, 'needs_confirmation': None,
    }


@app.route('/api/update', methods=['GET'])
@require_auth
def get_update():
    return jsonify(update_view(read_config()))


@app.route('/api/update/check', methods=['POST'])
@require_auth
def check_update():
    look_for_update()
    return jsonify(update_view(read_config()))


@app.route('/api/update/install', methods=['POST'])
@require_auth
def install_update():
    version = json_body().get('version')
    with _update_lock:
        view = update_view(read_config())
        if update_status().get('state') in UPDATE_BUSY:
            raise nodeapps.AppError('An update is already running')
        available = features(read_config())['update']
        if available is not True:
            raise nodeapps.AppError(available)
        if not view['available'] or version != view['latest']:
            raise nodeapps.AppError('This is not the newest version that is known. Check for updates first')
        if view['can_install'] is not True:
            raise nodeapps.AppError(view['can_install'])
        try:
            run_root_tool(UPDATE_TOOL, 'start')
        except nodeapps.AppError as e:   # sudo can warn about the host name first: the last line is the sentence
            raise nodeapps.AppError(str(e).splitlines()[-1])
    return jsonify({'ok': True})


@app.route('/api/network', methods=['GET'])
@require_auth
def get_network():
    return jsonify(json.loads(run_root_tool(NETWORK_TOOL, 'show')))


@app.route('/api/network', methods=['POST'])
@require_auth
def try_network():
    """Only a trial: without /api/network/keep the settings from before come back"""
    body = json_body()
    text = lambda key: str(body.get(key) or '').strip()
    args = [text('device') or text('connection'), text('mode')]
    if args[1] == 'manual':
        args += [f"{text('address')}/{text('prefix') or 24}", text('gateway'), text('dns')]
    return jsonify(json.loads(run_root_tool(NETWORK_TOOL, 'try', *args)))


@app.route('/api/network/<any(keep, undo):action>', methods=['POST'])
@require_auth
def end_network_trial(action):
    return jsonify(json.loads(run_root_tool(NETWORK_TOOL, action)))


# ── Pictures of the screensaver ───────────────────────────────────────────────
# Files of their own, which the kiosk service looks at while it shows them: no restart needed

def save_picture(path):
    data = read_body(MAX_PICTURE_BYTES)
    if not nodeapps.picture_type(data):
        raise nodeapps.AppError('Only PNG, JPEG and WebP pictures')
    os.makedirs(nodeapps.SCREENSAVER_DIR, exist_ok=True)
    with open(path + '.tmp', 'wb') as f:
        f.write(data)
    os.replace(path + '.tmp', path)


def find_background(name):
    if name not in nodeapps.screensaver_backgrounds():
        raise nodeapps.AppError('This picture is not there any more')
    return os.path.join(nodeapps.SCREENSAVER_DIR, name)


def send_picture(path):
    with open(path, 'rb') as f:
        data = f.read()
    return Response(data, mimetype=nodeapps.picture_type(data) or 'application/octet-stream',
                    headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-cache'})


@app.route('/api/screensaver', methods=['GET'])
@require_auth
def get_screensaver():
    try:
        logo = 'own' if os.path.getsize(nodeapps.SCREENSAVER_LOGO) else 'none'
    except OSError:
        logo = 'standard'
    return jsonify({'logo': logo, 'backgrounds': nodeapps.screensaver_backgrounds()})


@app.route('/api/screensaver/logo', methods=['GET', 'POST'])
@require_auth
def screensaver_logo():
    if request.method == 'POST':
        save_picture(nodeapps.SCREENSAVER_LOGO)
        return jsonify({'ok': True})
    if not os.path.isfile(nodeapps.SCREENSAVER_LOGO):
        raise nodeapps.AppError('There is no logo of your own')
    return send_picture(nodeapps.SCREENSAVER_LOGO)


@app.route('/api/screensaver/logo/<any(standard, none):choice>', methods=['POST'])
@require_auth
def choose_screensaver_logo(choice):
    if choice == 'none':
        os.makedirs(nodeapps.SCREENSAVER_DIR, exist_ok=True)
        open(nodeapps.SCREENSAVER_LOGO, 'wb').close()
    elif os.path.exists(nodeapps.SCREENSAVER_LOGO):
        os.remove(nodeapps.SCREENSAVER_LOGO)
    return jsonify({'ok': True})


@app.route('/api/screensaver/backgrounds', methods=['POST'])
@require_auth
def add_screensaver_background():
    save_picture(os.path.join(nodeapps.SCREENSAVER_DIR, f'background-{time.time_ns()}'))
    return jsonify({'ok': True})


@app.route('/api/screensaver/backgrounds/<name>', methods=['GET', 'DELETE'])
@require_auth
def screensaver_background(name):
    path = find_background(name)
    if request.method == 'DELETE':
        os.remove(path)
        return jsonify({'ok': True})
    return send_picture(path)


@app.route('/api/screen', methods=['GET'])
@require_auth
def get_screen():
    cfg = read_config()
    return jsonify({
        'rotation': cfg.get('screen_rotation', 'normal'),
        'output': get_xrandr_output('--current') if has_x11(cfg) else None   # does not ask the monitor, as --query does
    })


@app.route('/api/screen', methods=['POST'])
@require_auth
def set_screen():
    rotation = json_body().get('rotation')
    if not isinstance(rotation, str) or rotation not in VALID_ROTATIONS:
        raise nodeapps.AppError(f'rotation must be one of {sorted(VALID_ROTATIONS)}')
    cfg = read_config()
    change_config({'screen_rotation': rotation})
    send_osc('reload_config')   # for the next start of the browser
    if is_wpe(cfg):
        send_osc('restart')     # cog only turns when it starts
        return jsonify({'ok': True, 'warning': 'Rotation saved, restarting the browser'})
    if is_wayland(cfg):
        try:
            apply_wayland_rotation(cfg, rotation)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            print(f'Screen rotation: {e}', flush=True)
            restart_avakiosc_service()
            return jsonify({'ok': True, 'warning': 'Rotation saved, restarting the browser'})
        return jsonify({'ok': True})
    try:
        apply_rotation(rotation)
    except Exception as e:
        return jsonify({'ok': True, 'warning': f'Saved, but live apply failed: {e}'})
    return jsonify({'ok': True})


@app.route('/api/input', methods=['POST'])
@require_auth
def set_input():
    """Mouse pointer, touch and keyboard of the kiosk: saved, and applied without a restart"""
    body = json_body()
    changes = {key: body[key] for key in INPUT_OPTIONS if key in body}
    if not changes or not all(isinstance(value, bool) for value in changes.values()):
        raise nodeapps.AppError(f'send true or false for one of {", ".join(INPUT_OPTIONS)}')
    cfg = read_config()
    for key, value in changes.items():
        check_available(cfg, key, value)
    change_config(changes)
    for key, value in changes.items():
        send_osc(key, int(value))
    return jsonify({'ok': True})


@app.route('/api/keyboard', methods=['GET'])
@require_auth
def get_keyboard():
    cfg = read_config()
    reason = features(cfg)['keyboard']
    return jsonify({
        'available': reason is True,
        'reason': None if reason is True else reason,
        'enabled': bool(cfg.get('virtual_keyboard', True)) and reason is True,
        'running': is_onboard_running()
    })


@app.route('/api/keyboard', methods=['POST'])
@require_auth
def set_keyboard():
    enabled = json_body().get('enabled')
    if not isinstance(enabled, bool):
        raise nodeapps.AppError('enabled has to be true or false')
    cfg = read_config()
    reason = features(cfg)['keyboard']
    if enabled and reason is not True:
        raise nodeapps.AppError(reason)
    change_config({'virtual_keyboard': enabled})
    if enabled:
        start_onboard()
    elif has_x11(cfg):
        stop_onboard()
    return jsonify({'ok': True})


# ── Node.js apps ───────────────────────────────────────────────────────────────

def node_apps_enabled():
    return bool(read_config().get('node_apps_enabled', False))


def reserved_ports():
    cfg = read_config()
    return {cfg.get('osc_port', 9000), cfg.get('udp_text_port', 9100),
            cfg.get('web_port', 8080), cfg.get('debug_port', 9222)}


nodeapps.configure(node_apps_enabled, reserved_ports)
nodeapps.init()
if not node_apps_enabled():
    try:
        nodeapps.apply_enabled(False)  # e.g. config.yaml rewritten by the installer: keep apps in line
    except nodeapps.AppError:
        pass


@app.errorhandler(nodeapps.AppError)
def app_error(e):
    return jsonify({'error': str(e)}), e.status


@app.errorhandler(HTTPException)
def http_error(e):
    """The API answers in JSON, also where Flask refuses by itself"""
    if e.code < 400:
        return e
    text = {404: 'Not found', 405: f'This address does not take {request.method}',
            413: too_large_text(request.path)}.get(e.code, e.description)
    answer = e.get_response()   # keeps headers such as Allow
    answer.data = json.dumps({'error': text})
    answer.content_type = 'application/json'
    return answer


@app.errorhandler(Exception)
def unexpected_error(e):
    app.logger.exception(f'{request.method} {request.path}')
    # not the text of the error: one about the settings file can quote the password in it
    if isinstance(e, yaml.YAMLError):
        text = 'The settings file of this device cannot be read'
    else:
        reason = f': {e.strerror}' if isinstance(e, OSError) and e.strerror else ''
        text = f'Something went wrong on the device{reason}'
    return jsonify({'error': text}), 500


@app.route('/api/apps', methods=['GET'])
@require_auth
def apps_list():
    return jsonify({
        'enabled': node_apps_enabled(),
        'runtime': nodeapps.runtime_info(),
        'home': home_app(read_config()),
        'apps': nodeapps.list_apps(),
    })


# no app can have the name "-"; without it as before
@app.route('/api/apps/-/enabled', methods=['POST'])
@app.route('/api/apps/enabled', methods=['POST'])
@require_auth
def apps_set_enabled():
    enabled = json_body().get('enabled')
    if not isinstance(enabled, bool):
        raise nodeapps.AppError('enabled has to be true or false')
    change_config({'node_apps_enabled': enabled})
    send_osc('reload_config')   # its waiting page says why an app does not come
    nodeapps.apply_enabled(enabled)
    return jsonify({'ok': True})


@app.route('/api/apps/-/runtime', methods=['POST'])
@app.route('/api/apps/runtime', methods=['POST'])
@require_auth
def apps_install_runtime():
    nodeapps.install_runtime()
    return jsonify({'ok': True})


def spool_body():
    """An upload that is the body itself, on the disk and not in the memory"""
    size, spool = 0, None
    try:
        spool = tempfile.TemporaryFile(dir=nodeapps.upload_tmp_dir())
        for chunk in iter(lambda: request.stream.read(1024 * 1024), b''):
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise RequestEntityTooLarge()
            spool.write(chunk)
        if not size:
            raise nodeapps.AppError('The file is empty')
        if request.content_length is not None and size != request.content_length:
            raise nodeapps.AppError('The upload was interrupted')
        spool.seek(0)
        return spool
    except BaseException as e:
        if spool:
            spool.close()
        if isinstance(e, OSError):   # such as a full disk
            raise nodeapps.AppError(f'The file could not be saved: {e.strerror or e}')
        raise


@app.route('/api/apps', methods=['POST'])
@require_auth
def apps_upload():
    # a form as from the page of the kiosk, or the file itself as the desktop app takes it. The form parser
    # would swallow such a body, so it is only asked for a form
    is_form = request.mimetype == 'multipart/form-data'
    fields = request.form if is_form else request.args
    upload = request.files.get('file') if is_form else None
    if is_form and (upload is None or not upload.filename):
        raise nodeapps.AppError('The file is empty')
    filename = upload.filename if is_form else request.args.get('filename', '')
    port = fields.get('port', '').strip()
    if port and not re.fullmatch(r'[0-9]{1,9}', port):
        raise nodeapps.AppError('The port must be a number')
    is_roomwire = fields.get('kind') == 'roomwire'
    if not is_roomwire and not node_apps_enabled():
        raise nodeapps.AppError('Apps are switched off')   # before the whole upload is read
    with upload.stream if is_form else spool_body() as source:
        result = nodeapps.install_upload(source, filename,
                                         name=fields.get('name', '').strip() or None,
                                         port=int(port) if port else None,
                                         is_roomwire=is_roomwire)
    return jsonify(dict(result, ok=True))


@app.route('/api/apps/<name>/<action>', methods=['POST'])
@require_auth
def apps_action(name, action):
    body = json_body(is_optional=True)
    if action == 'start':
        nodeapps.start(name)
    elif action == 'stop':
        nodeapps.stop(name)
    elif action == 'restart':
        nodeapps.restart(name)
    elif action in ('reinstall', 'retry'):
        nodeapps.reinstall(name)
    elif action == 'autostart':
        enabled = body.get('enabled')
        nodeapps.set_autostart(name, enabled is not None and nodeapps.is_on(enabled))
    elif action == 'inputs':
        nodeapps.set_inputs(name, body.get('inputs'))
    elif action == 'page':
        nodeapps.set_page(name, body.get('page'))
    elif action == 'show':
        send_osc('goto', nodeapps.url(name, body.get('page')))
    elif action == 'home' and body.get('enabled') is False:
        cfg = read_config()
        if home_app(cfg) == name:   # the home page is the website at once: what is on the screen stays
            change_config(set_home(cfg, {'start_mode': 'website'}))
            send_osc('reload_config')
    elif action == 'home':
        home = {'start_mode': 'app', 'start_app': name}
        nodeapps.url(name, body.get('page'))   # refuses an app without a page, and what is not a page of it
        if body.get('page') is not None:
            home['start_page'] = body['page']
        cfg = read_config()
        old_home = nodeapps.home_url(cfg)
        saved = change_config(set_home(cfg, home, force=True))
        send_osc('reload_config')
        if not saved.get('test_mode'):
            show_new_home(old_home)
    else:
        return jsonify({'error': 'Not found'}), 404
    return jsonify({'ok': True})


@app.route('/api/apps/<name>', methods=['DELETE'])
@require_auth
def apps_delete(name):
    nodeapps.delete(name)
    return jsonify({'ok': True})


@app.route('/api/apps/<name>/data', methods=['GET'])
@require_auth
def apps_data(name):
    return jsonify(nodeapps.app_data(name))


@app.route('/api/apps/<name>/log', methods=['GET'])
@require_auth
def apps_log(name):
    return jsonify({'log': nodeapps.log(name)})


if __name__ == '__main__':
    cfg = read_config()
    announce(cfg)
    threading.Thread(target=answer_watchdog, args=(cfg,), daemon=True).start()
    app.run(host=cfg.get('web_bind', '0.0.0.0'), port=cfg.get('web_port', 8080), request_handler=RequestHandler)
