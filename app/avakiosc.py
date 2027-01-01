#!/usr/bin/env python3
"""AVAkiOSC Service - Browser remote control for kiosk systems"""

import os, sys, time, base64, glob, hmac, hashlib, html, json, re, select, shlex, shutil, socket, subprocess, tempfile, threading, signal, yaml, logging
from http.client import HTTPConnection, HTTPException, InvalidURL
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from xml.etree import ElementTree
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlparse, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import BlockingOSCUDPServer
import pychrome
import websocket
import nodeapps

websocket.setdefaulttimeout(5)   # pychrome sets none for connecting: a hung browser would block for good

# Logging
logger = logging.getLogger('avakiosc')
logger.setLevel(logging.INFO)
fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s')
ch = logging.StreamHandler(sys.stdout)
ch.setFormatter(fmt)
logger.addHandler(ch)
# LOGS_DIRECTORY is set by systemd (LogsDirectory= in the unit): rotating needs a folder of our own
LOG_FILE = os.path.join(os.environ.get('LOGS_DIRECTORY', '/var/log'), 'avakiosc.log')
try:
    fh = RotatingFileHandler(LOG_FILE, maxBytes=1024 * 1024, backupCount=3)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
except OSError as e:
    logger.warning(f"No log file, logging to the journal only: {e}")

# State
state = {
    'config': {},
    'chrome_process': None,       # browser process (Chromium, or cog for the WPE engine)
    'browser_wanted': False,      # started and not stopped since: the monitor keeps it running
    'chrome_browser': None,
    'chrome_tab': None,
    'reset_timer': None,
    'input_error': False,         # reported once
    'page_error': False,          # reported once
    'page_pending': False,        # opened before its app had a page: load it again once it has one
    'running': True,
    'osc_server': None,
    'udp_socket': None,
    'screensaver_active': False,
    'screensaver_overlay': False, # it lies over the start page, instead of being a page itself
    'screensaver_script_id': None,
    'screensaver_since': 0,
    'woken_at': float('-inf'),   # the last end of the screensaver: counts as input
    'commands': 0,               # that said what is on the screen: what was on its way for an earlier one is dropped
    'unsent': False,             # the browser has not taken wanted_url yet
    'silent_since': None,        # the first navigation that nothing has been heard of since
    'deaths': [],                # (page, time) when the browser or the page was gone by itself
    'screensaver_at': None,       # WPE: when it follows the start page, which loads first
    'cursor_script_id': None,
    'player_address': None,       # WPE: of the player, once a stream was shown
    'wanted_url': None,           # the page asked for last: loaded again when it could not be reached
    'on_test_picture': False,     # the test picture is the page shown (a remote goto can leave it)
    'test_picture': None,         # its address, which has the name and the IP addresses in it
    'before_test': None,          # the page that comes back after it
    'stopped': False,             # after "stop": black until a command shows a page again
    'stopped_below': False,       # the test picture covers a stopped screen, which comes back after it
    'wait': None,                 # the waiting page is shown instead of wanted_url, until that can be loaded
    'failures': 0,                # of wanted_url in a row: the pauses before the next try grow
    'loading_since': None,        # a navigation that the browser has not got an answer to
    'shown_url': None,            # the address that the browser shows, also after somebody went on from wanted_url
    'app': None,                  # the app whose page is wanted: {name, port, started, checked}
    'home_seen': None,            # the start page as last worked out
    'bad_home': None,             # reported once
    'crashed': False,             # the page did, and comes back also with the watchdog off
    'published': None,            # what the state file says
    'on_screensaver': False,      # the screensaver is the page shown (a remote goto can leave it)
    'alive': time.monotonic(),    # the last time the browser monitor, or a start of the browser, got on
    'page_hangs': 0,              # so many times in a row the page did not answer
    'was_connected': False,       # this browser has already answered through DevTools
    'gpu_process': None,          # (browser, its graphics process), to notice when that one crashed
    'gpu_restart': float('-inf'), # the last start of the browser because of it
    'hardware_video': None,       # (version, start) of a browser that was started with the video decoder of the device
    'video_crashes': [],          # when it crashed with that
    'cache_check': 0,
    'launched': float('-inf'),    # the last start of the browser
    'tab_answered': False,        # a page of this browser has answered: Chromium itself can do so while its graphics hang
    'connected_since': None,      # and since then
    'waits_for_monitor': False,   # the browser does, as far as we know
    'failed_starts': 0,           # browsers in a row that never answered
    'failing_since': None,        # the first of them
    'next_recovery': 0,           # when more is done than starting the browser again
    'screen_restarted': False,    # that was tried last
    'start_confirmed': False,     # a browser of this service ran well, and avakiosc-recover knows it
    'memory_restart': float('-inf'),
    'browser_lock': threading.RLock(),   # launch / terminate / crash restart, one at a time
}


DEFAULT_CONFIG = nodeapps.DEFAULT_CONFIG


def read_yaml_config(path):
    """Read configuration from YAML file. A damaged one is repaired, see nodeapps.load_config."""
    try:
        state['config'] = nodeapps.load_config(path)
        logger.info(f"Loaded config: {path}")
    except OSError as e:
        logger.warning(f"Using defaults, {path}: {e}")
        state['config'] = dict(DEFAULT_CONFIG)


def config_path():
    return os.environ.get('AVAKIOSC_CONFIG', '/etc/avakiosc/config.yaml')


def save_setting(name, value):
    """Keeps a setting that came as a command, also after a restart. The WebAdmin saves its own first."""
    state['config'][name] = value
    try:
        # without reset_time in the file the kiosk never returns, so 3600 is not the same as nothing
        nodeapps.change_config(config_path(), {name: value}, {k: v for k, v in DEFAULT_CONFIG.items() if k != 'reset_time'})
    except (OSError, yaml.YAMLError) as e:
        logger.error(f"Save {name}: {e}")


# ── Watchdog ──────────────────────────────────────────────────────────────────

HANG_SECONDS = 90   # together with WatchdogSec= of the unit two minutes
PAGE_HANGS = 12     # checks in a row, each of which waits 5 s for an answer and comes 5 s after the last: 2 minutes
GPU_RETRY = 60 * 60
MEMORY_MIN = 0.07
MEMORY_RETRY = 6 * 60 * 60
CHROMIUM_CACHES = ('~/.cache/chromium', '~/.cache/google-chrome')
CACHE_INTERVAL = 10 * 60
CACHE_MAX = 500 * 1024 * 1024


def alive():
    """Called by everything that may take long, as long as it gets on"""
    state['alive'] = time.monotonic()


def init_watchdog_thread():
    """systemd starts this service again when it hears nothing for WatchdogSec="""
    def loop():
        while state['running']:
            if not state['config'].get('watchdog', True) or time.monotonic() - state['alive'] < HANG_SECONDS:
                nodeapps.sd_notify('WATCHDOG=1')
            time.sleep(5)

    threading.Thread(target=loop, daemon=True).start()


def validate_client_ip(ip):
    """Check if IP is in whitelist"""
    return nodeapps.is_ip_allowed(ip, state['config'].get('allowed_ips'))


def validate_hmac_auth(message, signature):
    """Verify HMAC signature"""
    secret = state['config'].get('hmac_secret', '')
    if not secret:
        return True
    computed = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed.encode(), signature.lower().encode())


def wait_for_local_url(url, timeout=60):
    """If url points at a local app (e.g. an uploaded Node.js app on http://localhost:3001/),
    wait until it answers with its page (then returns True), so the browser does not show an error at boot. Node-RED accepts
    connections before its dashboard is there, and answers "Cannot GET /..." until then."""
    try:
        parsed = urlparse(url or '')
        host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)
    except ValueError:
        return True
    if parsed.scheme not in ('http', 'https') or host not in ('localhost', '127.0.0.1', '::1'):
        return True
    deadline = time.monotonic() + timeout
    while state['running'] and time.monotonic() < deadline:
        alive()
        try:
            if parsed.scheme == 'https':
                socket.create_connection((host, port), timeout=1).close()
                return True
            connection = HTTPConnection(host, port, timeout=5)
            try:
                page = (parsed.path or '/') + (f'?{parsed.query}' if parsed.query else '')
                connection.request('GET', quote(page, safe="/?&=%:#+,;@!$'()*-._~"), headers={'Accept': 'text/html,*/*;q=0.8'})
                status = connection.getresponse().status
            except socket.timeout:
                return True   # it is there, only slow: the browser can wait longer
            finally:
                connection.close()
            if status != 404 and status < 500:
                return True
        except (OSError, HTTPException, ValueError):
            pass
        time.sleep(1)
    return False


def browser_engine():
    """'chromium' (X11, controlled via CDP) or 'wpe' (cog on DRM/KMS, controlled via cogctl)"""
    return state['config'].get('browser_engine', 'chromium')


def on_wayland():
    """True when Chromium runs on the Cage compositor (display_server: wayland) instead of X11"""
    return browser_engine() != 'wpe' and state['config'].get('display_server', 'x11') == 'wayland'


def wayland_env():
    """Environment of a client of the kiosk user's Wayland session"""
    env = os.environ.copy()
    env['XDG_RUNTIME_DIR'] = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    env['WAYLAND_DISPLAY'] = state['config'].get('wayland_display') or 'wayland-0'
    env.pop('DISPLAY', None)
    return env


# wlr-randr counts counter-clockwise, like "left" of xrandr
WAYLAND_ROTATION = {'normal': 'normal', 'left': '90', 'inverted': '180', 'right': '270'}


def wayland_outputs(listing):
    """Output names from what wlr-randr prints: they start in the first column"""
    return [line.split()[0] for line in listing.splitlines() if line and not line[0].isspace()]


def apply_wayland_rotation():
    """Cage starts unrotated: set the configured rotation (touch input follows the output)"""
    transform = WAYLAND_ROTATION.get(state['config'].get('screen_rotation', 'normal'), 'normal')
    try:
        listing = subprocess.check_output(['wlr-randr'], env=wayland_env(), text=True, timeout=5)
        for output in wayland_outputs(listing):
            subprocess.run(['wlr-randr', '--output', output, '--transform', transform],
                           env=wayland_env(), check=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        logger.error(f"Screen rotation: {e}")


def wait_for_wayland(timeout=60):
    """Chromium needs the Cage session (autologin on tty1) to be up first."""
    env = wayland_env()
    sock = os.path.join(env['XDG_RUNTIME_DIR'], env['WAYLAND_DISPLAY'])
    deadline = time.monotonic() + timeout
    while state['running'] and time.monotonic() < deadline:
        alive()
        try:
            with socket.socket(socket.AF_UNIX) as s:   # the file alone can be left over from a crash
                s.connect(sock)
            return True
        except OSError:
            time.sleep(0.2)
    logger.warning(f"No Wayland session at {sock} after {timeout}s, starting the browser anyway")
    return False


def wait_for_x(timeout=60):
    """Chromium needs the kiosk X session (autologin + xinit on tty1) to be up first."""
    display = os.environ.get('DISPLAY', ':0').split(':')[-1].split('.')[0] or '0'
    sock = f'/tmp/.X11-unix/X{display}'
    deadline = time.monotonic() + timeout
    while state['running'] and time.monotonic() < deadline:
        alive()
        if os.path.exists(sock):
            return
        time.sleep(1)
    logger.warning(f"X display :{display} not up after {timeout}s, starting the browser anyway")


def home_url():
    """The page to load at the start and after a reset"""
    url = nodeapps.home_url(state['config'])
    try:
        url = nodeapps.check_url(url)
    except nodeapps.AppError as e:
        if state['bad_home'] != str(e):
            state['bad_home'] = str(e)
            logger.warning(f"Start page, using {DEFAULT_CONFIG['start_url']} instead: {e}")
        url = DEFAULT_CONFIG['start_url']
    state['home_seen'] = url
    return url


def is_black():
    """Nothing is to be seen: no screensaver, no return to the start page, nothing that loads a page by itself"""
    return state['stopped'] or state['wanted_url'] == 'about:blank'


# ── Streams ───────────────────────────────────────────────────────────────────
# HLS and WebRTC (WHEP) streams are shown in player.html, everywhere where the kiosk takes an address.
PLAYER_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'player.html')
# The same as STREAM in electron/streams.js. The schemes are for addresses that do not show that they are a stream
STREAM = re.compile(r'(?:(?:hls|whep)s?://|https?://[^/?#]+/(?:[^?#]*\.m3u8|(?:[^?#]*/)?whep)/?(?:[?#]|$))', re.I)


def is_stream(url):
    return bool(STREAM.match(url or ''))


class PlayerFiles(BaseHTTPRequestHandler):
    """WPE only plays HLS on a page from a server. This one has nothing but the player, and is only there for this computer."""
    TYPES = {'/player.html': 'text/html; charset=utf-8', '/hls.min.js': 'text/javascript'}
    timeout = 10

    def do_GET(self):
        name = self.path.split('?', 1)[0]
        if name not in self.TYPES:
            return self.send_error(404)
        try:
            with open(os.path.join(os.path.dirname(PLAYER_PAGE), name[1:]), 'rb') as f:
                content = f.read()
        except OSError:
            return self.send_error(404)
        self.send_response(200)
        self.send_header('Content-Type', self.TYPES[name])
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


def player_address():
    if browser_engine() != 'wpe':
        return f'file://{quote(PLAYER_PAGE)}'
    if not state['player_address']:
        server = ThreadingHTTPServer(('127.0.0.1', 0), PlayerFiles)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        state['player_address'] = f'http://127.0.0.1:{server.server_port}/player.html'
    return state['player_address']


def page_of(url):
    """The page that the browser has to load for an address. The player waits for its stream by itself."""
    if not is_stream(url):
        return url
    if not os.path.exists(PLAYER_PAGE):   # an older installer does not download it
        logger.error("The player for streams is missing. Update AVAkiOSC once more: get-avakiosc.sh --update")
        return url
    return f"{player_address()}?{quote(url, safe='')}"


class HideLogins(logging.Filter):
    """An address can have a user and a password in it, which are not for the log"""
    def filter(self, record):
        record.msg, record.args = re.sub(r'(://)[^/?#\s\'"]*@', r'\1…@', record.getMessage()), ()
        return True


logger.addFilter(HideLogins())


# ── Test picture ──────────────────────────────────────────────────────────────

def ip_addresses():
    """IPv4 only, without the loopback ones"""
    try:
        found = subprocess.check_output(['hostname', '-I'], text=True, timeout=2).split()
    except (OSError, subprocess.SubprocessError):
        return []
    return [ip for ip in found if ':' not in ip and not ip.startswith('127.')]


# The text of electron/test-picture.html: older installers do not fetch a new file. A test compares the two.
TEST_PICTURE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AVAkiOSC · Test Mode</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#000;color:#fff;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
  width:100vw;height:100vh;display:flex;flex-direction:column;align-items:center;
  justify-content:center;overflow:hidden;user-select:none}
.badge{position:fixed;top:4vh;right:4vw;background:#fbbf24;color:#000;
  padding:.5em 1.4em;border-radius:2em;font-size:clamp(12px,1.2vw,18px);
  font-weight:800;letter-spacing:.12em;text-transform:uppercase;
  animation:pulse 1.8s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.label{font-size:clamp(11px,1.1vw,16px);text-transform:uppercase;letter-spacing:.25em;
  color:#34d399;margin-bottom:3vh}
.name{font-size:clamp(40px,10vw,160px);font-weight:800;letter-spacing:-.02em;
  color:#fff;margin-bottom:5vh;word-break:break-all;text-align:center;
  line-height:1;padding:0 4vw}
.ips{display:flex;flex-direction:column;align-items:center;gap:1vh}
.ip{font-size:clamp(14px,2vw,32px);color:#9ca3af;font-family:monospace;letter-spacing:.05em}
.clock{position:fixed;bottom:4vh;font-size:clamp(20px,4vw,64px);color:#34d399;
  font-family:monospace;letter-spacing:.1em}
.version{position:fixed;top:4vh;left:4vw;font-size:clamp(10px,.9vw,14px);
  color:#6b7280;font-family:monospace}
</style>
</head>
<body>
<div class="badge">Test Mode</div>
<div class="version">AVAkiOSC 0.3.1</div>
<div class="label">Kiosk Name</div>
<div class="name">__NAME__</div>
<div class="ips">__ADDRESSES__</div>
<div class="clock" id="clk"></div>
<script>
function tick(){
  var n=new Date()
  document.getElementById('clk').textContent=n.toTimeString().slice(0,8)
  setTimeout(tick,1000-n.getMilliseconds())
}
tick()
</script>
</body>
</html>
"""


def test_picture_url():
    """A page with the name and the IP addresses of this kiosk. It needs neither a file nor a server."""
    values = {
        '__ADDRESSES__': ''.join(f'<div class="ip">{html.escape(ip, quote=False)}</div>' for ip in ip_addresses() or ['No network']),
        '__NAME__': html.escape(state['config'].get('mdns_name') or socket.gethostname().split('.')[0], quote=False),
        '__VERSION__': nodeapps.VERSION,
    }
    # in one go: a name may contain one of the marks
    page = re.sub('|'.join(values), lambda mark: values[mark[0]], TEST_PICTURE)
    return 'data:text/html;charset=utf-8,' + quote(page, safe="!'()*")


def start_page():
    """What the browser opens when it starts: the test picture as long as it is on"""
    if state['config'].get('test_mode'):
        state['test_picture'] = test_picture_url()
        return state['test_picture']
    return home_url()


def set_test_mode(value):
    was_on = bool(state['config'].get('test_mode'))
    value = nodeapps.is_on(value)
    if not value and not was_on and not state['on_test_picture']:
        return   # nothing changes
    save_setting('test_mode', value)
    if not state['chrome_process']:
        return   # a closed browser stays closed, and starts with the picture
    if value:
        if not was_on or not state['on_test_picture']:
            state['before_test'] = None if state['on_screensaver'] or state['on_test_picture'] else state['wanted_url']
            state['stopped_below'] = state['stopped']
        show_page(start_page())
    elif state['on_test_picture']:
        state['stopped'] = state['stopped_below']
        show_wanted('about:blank' if state['stopped'] else state['before_test'] or home_url(), next_command())
    schedule_auto_reset()


def refresh_test_picture():
    """The network can come up, or the address change, while the picture is shown"""
    if state['on_test_picture'] and state['config'].get('test_mode') and test_picture_url() != state['test_picture']:
        goto_url(start_page())


def short(text):
    """For the log: the test picture is a whole page in one address, and the player has the one of the stream in its own"""
    if str(text).startswith((f'file://{quote(PLAYER_PAGE)}?', f"{state['player_address']}?")):
        return unquote(text.split('?', 1)[1])
    if not str(text).startswith('data:'):
        return text
    return 'test picture' if text == state['test_picture'] else 'waiting page'


# ── Video decoder of the device ───────────────────────────────────────────────
# Chromium has the code for it, but leaves it off. Only for hardware that it was tested with: the RK3288 of the ASUS
# Tinker Board, which needs video-decoder.so for it (see video/video-decoder.c). Without it the browser would crash
# at the first picture, so it is both or nothing.

VIDEO_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'video-decoder.so')
VIDEO_FEATURES = 'AcceleratedVideoDecoder,PreferV4L2VideoAcceleration'
VIDEO_CRASHES = 2                    # so many within VIDEO_CRASH_TIME, and this Chromium goes on without the decoder
VIDEO_CRASH_TIME = 24 * 60 * 60
VIDEO_START_TIME = 2 * 60            # a browser that ends in this time may have crashed because of it
VIDEO_OFF_FILE = os.path.expanduser('~/.config/avakiosc-video-off')
FEATURES = '--enable-features='


def browser_command():
    return state['config'].get('chrome_cmd_template') or DEFAULT_CONFIG['chrome_cmd_template']


def browser_version():
    """Another one after an update of the browser. The program itself is often only a script."""
    paths = [shutil.which(shlex.split(browser_command())[0]), *(f'/usr/lib/{name}/{name}' for name in ('chromium', 'chromium-browser'))]
    versions = []
    for path in filter(None, paths):
        try:
            info = os.stat(path)
            versions.append(f'{info.st_size}-{int(info.st_mtime)}')
        except OSError:
            pass
    return ' '.join(versions)


def video_helper_loads():
    """ld.so only prints a message when it cannot load a library, and starts the program without it"""
    try:
        result = subprocess.run(['/bin/true'], env={**os.environ, 'LD_PRELOAD': VIDEO_HELPER}, timeout=10,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return result.returncode == 0 and not result.stderr
    except (OSError, subprocess.SubprocessError):
        return False


def hardware_video_problem():
    """Why the browser decodes videos without the hardware, None if it does not"""
    if browser_engine() == 'wpe' or on_wayland() or not nodeapps.has_video_decoder():
        return 'not supported'
    if not state['config'].get('hardware_video', True):
        return 'switched off'
    try:
        with open(VIDEO_OFF_FILE) as f:
            if f.read().strip() == browser_version():
                return 'the browser crashed with it'
    except (OSError, ValueError):
        pass
    if not os.path.isfile(VIDEO_HELPER):
        return 'video-decoder.so is missing: run get-avakiosc.sh --update once more'
    if not video_helper_loads():
        return 'video-decoder.so does not fit to this system'
    return None


def add_hardware_video(cmd, env):
    """The command and the environment of the browser with the video decoder of the device"""
    given = [part for part in cmd if part.startswith(FEATURES)]
    # Chromium only takes the last --enable-features
    features = ','.join([*(part[len(FEATURES):] for part in given if part != FEATURES), VIDEO_FEATURES])
    cmd = [part for part in cmd if part not in given and not part.startswith(('--use-gl=', '--use-angle='))]
    cmd[1:1] = [FEATURES + features, '--use-gl=angle', '--use-angle=gles-egl']
    env = dict(os.environ if env is None else env)
    env['LD_PRELOAD'] = ' '.join(filter(None, [VIDEO_HELPER, env.get('LD_PRELOAD')]))
    return cmd, env


def video_crashed():
    """The browser or its graphics process crashed. True if it is time to go on without the video decoder."""
    if not state['hardware_video']:
        return False
    version, _ = state['hardware_video']
    now = time.monotonic()
    state['video_crashes'] = [at for at in state['video_crashes'] if now - at < VIDEO_CRASH_TIME] + [now]
    if len(state['video_crashes']) < VIDEO_CRASHES:
        return False
    state['video_crashes'] = []
    logger.warning("Videos are decoded without the hardware from now on, until the browser is updated")
    try:
        os.makedirs(os.path.dirname(VIDEO_OFF_FILE), exist_ok=True)
        with open(VIDEO_OFF_FILE, 'w') as f:
            f.write(version)
    except OSError as e:
        logger.error(f"Save {VIDEO_OFF_FILE}: {e}")
        state['config']['hardware_video'] = False   # at least until AVAkiOSC starts again
    return True


def set_hardware_video(value):
    if value == state['config'].get('hardware_video', True):
        return   # some controllers send it again and again
    save_setting('hardware_video', value)
    state['video_crashes'] = []
    try:
        os.remove(VIDEO_OFF_FILE)   # one more try
    except FileNotFoundError:
        pass
    with state['browser_lock']:
        if state['chrome_process'] and bool(state['hardware_video']) == bool(hardware_video_problem()):
            restart_browser()


def launch_chrome(target_url=None, number=None):
    """Launch the browser process (Chromium or WPE, see browser_engine). number: of the command that asks for it."""
    with state['browser_lock']:
        if number is not None and number != state['commands']:   # a later command has said what to show
            if state['chrome_process']:
                return
            target_url = restart_url()
        state['browser_wanted'] = True
        if state['chrome_process'] and target_url:
            show_wanted(target_url)   # started by somebody else meanwhile
        else:
            _launch_browser(target_url)


def _launch_browser(target_url=None):
    if state['chrome_process']:
        logger.warning("Browser already running")
        return
    state['screensaver_active'] = state['on_screensaver'] = state['screensaver_overlay'] = state['page_pending'] = False
    
    url = target_url or ('about:blank' if state['stopped'] else start_page())
    if url and url.lstrip().startswith('-'):
        # would be read as a browser option (Chromium has options that run programs)
        logger.error(f"Refusing URL that looks like a command-line option: {url}")
        url = start_page()
    state['on_test_picture'] = url == state['test_picture']
    state['wanted_url'] = url
    state['failures'], state['loading_since'], state['shown_url'], state['crashed'] = 0, None, None, False
    state['unsent'], state['silent_since'] = False, None
    watch_app(url)
    # the browser starts at once, with the waiting page when the app of the address is not there yet
    problem = app_problem(url)
    first = wait_for(url, problem) if problem else page_of(url)
    state['wait'] = state['wait'] if problem else None
    if browser_engine() == 'wpe':
        state['page_pending'] = bool(problem) or not can_connect(page_of(url))
        launch_wpe(first)
        return
    env = None
    if on_wayland():
        if wait_for_wayland():
            apply_wayland_rotation()
        env = wayland_env()
    else:
        wait_for_x()
    # The URL can come from the network (OSC/UDP "start <url>"): it is put into the argument
    # list after splitting the template, never through a shell, so quotes in it can't run commands.
    url_token = '\x00AVKURL\x00'
    template = browser_command().format(
        debug=state['config'].get('debug_port', 9222),
        url=url_token
    )
    cmd = [part.replace(url_token, first or '') for part in shlex.split(template)]
    if 'chrom' in os.path.basename(cmd[0]) and '--hide-scrollbars' not in cmd:
        cmd.insert(1, '--hide-scrollbars')  # would be a grey bar on the kiosk; pages still scroll by touch, wheel and keys
        cmd.insert(1, '--disable-domain-blocking-for-3d-apis')  # or no WebGL for a while after a crash of the graphics process
    if 'chrom' in os.path.basename(cmd[0]) and not any(part.startswith('--autoplay-policy=') for part in cmd):
        cmd.insert(1, '--autoplay-policy=no-user-gesture-required')  # streams and videos with sound: nobody may be there to touch the screen
    if env and not any(part.startswith('--ozone-platform=') for part in cmd):
        cmd.insert(1, '--ozone-platform=wayland')
    state['hardware_video'] = None
    if 'chrom' in os.path.basename(cmd[0]):
        problem = hardware_video_problem()
        if not problem:
            state['hardware_video'] = (browser_version(), time.monotonic())
            cmd, env = add_hardware_video(cmd, env)
        elif problem != 'not supported':
            logger.warning(f"Videos are decoded without the hardware: {problem}")

    logger.info(f"Launching: {[short(part) for part in cmd]}")
    # Output is discarded: an unread PIPE fills up and eventually blocks the browser.
    state['chrome_process'] = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    state['launched'] = time.monotonic()

    # Chromium opens its DevTools port only once it is up, which takes well over the old fixed
    # 3 s on slow ARM boards: keep trying, otherwise every OSC/WebAdmin command is ignored.
    deadline = time.monotonic() + state['config'].get('devtools_wait', 60)
    while True:
        alive()
        try:
            _connect_devtools()
            logger.info("Chrome connected")
            schedule_auto_reset()
            find_graphics_process()
            return
        except Exception as e:
            if time.monotonic() > deadline or state['chrome_process'].poll() is not None:
                logger.error(f"Connection error: {e}")
                return
        find_graphics_process()   # it may crash before the browser answers
        time.sleep(1)


def _close_tab():
    if state['chrome_tab']:
        try:
            state['chrome_tab'].stop()
        except Exception:
            pass
        state['chrome_tab'] = None


def cursor_script():
    """Hides the mouse pointer on the page. A stylesheet object, because a page's own security
    policy can refuse a <style> element."""
    css = '*,*::before,*::after{cursor:none!important}' if state['config'].get('hide_cursor') else ''
    # also the frames that are there already. One from another server gets it with its next load
    return ("(function hide(w){try{let s=w.__avk_cursor;if(!s){s=w.__avk_cursor=new w.CSSStyleSheet();"
            "w.document.adoptedStyleSheets=[...w.document.adoptedStyleSheets,s]}"
            f"s.replaceSync('{css}')}}catch(e){{}}"
            "for(let i=0;i<w.frames.length;i++)hide(w.frames[i])})(window)")


def apply_cursor(tab):
    """On the page shown now and on every later one"""
    if state['cursor_script_id']:
        tab.call_method('Page.removeScriptToEvaluateOnNewDocument', _timeout=5, identifier=state['cursor_script_id'])
        state['cursor_script_id'] = None
    script = cursor_script()
    if state['config'].get('hide_cursor'):
        r = tab.call_method('Page.addScriptToEvaluateOnNewDocument', _timeout=5, source=script)
        state['cursor_script_id'] = r['identifier']
    tab.call_method('Runtime.evaluate', _timeout=5, expression=script)


def close_dialog(tab, kind):
    """Answers a message box of a page: nobody may be there to do it, and it blocks the page"""
    logger.info(f"Closed a message box of the page ({kind})")
    try:
        tab.call_method('Page.handleJavaScriptDialog', _timeout=5, accept=kind in ('alert', 'beforeunload'))
    except Exception as e:
        logger.warning(f"Message box: {e}")


def close_extra_window(tab, target):
    """Closes a window or tab that the page opened. The browser policy refuses them only as long as
    nobody has tapped, and without a tab bar there is no way back from one."""
    if target.get('type') != 'page' or not target.get('openerId'):
        return
    logger.info(f"Closed a window that the page opened: {target.get('url') or 'no address yet'}")
    try:
        tab.call_method('Target.closeTarget', _timeout=5, targetId=target['targetId'])
    except Exception as e:
        logger.warning(f"Extra window: {e}")


def on_page_crash():
    logger.warning("The page crashed")
    state['crashed'] = True   # the browser monitor starts the browser again


def open_here(tab, url):
    """The address of a new window or of a target=_blank link is loaded in the kiosk window"""
    if not re.match(r'https?://', url or '', re.I):
        return
    logger.info(f"A new window is opened here: {url}")

    def load():
        try:
            tab.call_method('Page.navigate', _timeout=NAVIGATE_TIMEOUT, url=url)
        except Exception as e:
            logger.warning(f"New window: {e}")
    # not in the thread of the events: a message box of the page that is left would wait for it
    threading.Thread(target=load, daemon=True).start()


def on_frame_navigated(frame):
    if not frame.get('parentId'):
        state['main_frame'] = frame.get('id')
        state['loading_since'] = state['silent_since'] = None
        state['shown_url'] = frame.get('unreachableUrl') or frame.get('url', '') + frame.get('urlFragment', '')


def on_navigated_within_document(frame_id, url):
    if frame_id == state.get('main_frame'):
        state['shown_url'] = url


def prepare_tab(tab):
    state['cursor_script_id'] = state['screensaver_script_id'] = None   # belong to the connection before
    tab.set_listener('Inspector.targetCrashed', lambda **event: on_page_crash())
    if state['config'].get('suppress_dialogs', True):
        tab.set_listener('Page.javascriptDialogOpening', lambda **event: close_dialog(tab, event.get('type')))
    tab.set_listener('Target.targetCreated', lambda **event: close_extra_window(tab, event.get('targetInfo', {})))
    tab.set_listener('Page.windowOpen', lambda **event: open_here(tab, event.get('url')))
    tab.set_listener('Page.frameNavigated', lambda **event: on_frame_navigated(event.get('frame', {})))
    tab.set_listener('Page.navigatedWithinDocument', lambda **event: on_navigated_within_document(event.get('frameId'), event.get('url')))
    tab.call_method('Inspector.enable', _timeout=5)
    tab.call_method('Page.enable', _timeout=5)
    tab.call_method('Target.setDiscoverTargets', _timeout=5, discover=True)
    apply_cursor(tab)


def _connect_devtools():
    """Attach to the browser's first tab, replacing an earlier connection; raises if there is none yet"""
    _close_tab()
    state['chrome_browser'] = pychrome.Browser(url=f"http://127.0.0.1:{state['config'].get('debug_port', 9222)}")
    # Chromium's own windows (address bar suggestions) are in the list too
    tabs = [tab for tab in state['chrome_browser'].list_tab(timeout=5)
            if not str(tab._kwargs.get('url', '')).startswith(('chrome://omnibox', 'devtools://'))]
    if not tabs:
        raise RuntimeError('no tab open yet')
    tabs[0].start()
    try:
        prepare_tab(tabs[0])
        tab_answered()
    except Exception as e:
        logger.warning(f"Pointer and message box settings: {e}")
    state['chrome_tab'] = tabs[0]
    state['was_connected'] = True


def tab_command(method, **params):
    """Send a DevTools command; True on success"""
    return tab_call(method, **params) is not None


def tab_call(method, **params):
    """Send a DevTools command; its answer, or None. After a lost connection or a crashed tab,
    connects again and tries once more."""
    with state['browser_lock']:
        if not state['chrome_process']:
            return None
        is_navigation = method == 'Page.navigate'
        for retry in (False, True):
            try:
                if retry or not state['chrome_tab']:
                    _connect_devtools()
                if is_navigation:
                    state['loading_since'], state['shown_url'] = time.monotonic(), None
                    state['silent_since'] = state['silent_since'] or state['loading_since']
                answer = state['chrome_tab'].call_method(method, _timeout=NAVIGATE_TIMEOUT if is_navigation else 5, **params) or {}
                if is_navigation:
                    state['loading_since'] = state['silent_since'] = None
                return answer
            except Exception as e:
                error = e
                # the server takes its time: the browser goes on loading, and loading it again would not help
                if is_navigation and type(e).__name__ == 'TimeoutException' and devtools_answers():
                    return {}
        _close_tab()   # the browser monitor connects again
        if is_navigation:
            state['loading_since'] = None   # nothing is on its way
        logger.error(f"{method}: {error}")
        return None


def devtools_answers():
    try:
        state['chrome_tab'].call_method('Browser.getVersion', _timeout=5)
        return True
    except Exception:
        return False


# ── WPE WebKit (cog) ──────────────────────────────────────────────────────────
# cog renders straight to the screen through DRM/KMS (no X server) and is remote-controlled
# over D-Bus with cogctl. Used on weak hardware, see setup-avakiosc.sh's hardware check.
WPE_ROTATION = {'normal': 0, 'left': 1, 'inverted': 2, 'right': 3}
WPE_DATA_DIRS = ('~/.cache/cog', '~/.local/share/cog')
WPE_LOG = '~/.cache/avakiosc-cog.log'   # cog's own output of its last start
WPE_LOG_MAX = 1024 * 1024


def user_session_env():
    """Environment with the kiosk user's D-Bus session bus (cogctl talks to cog over it)"""
    env = os.environ.copy()
    runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    env['XDG_RUNTIME_DIR'] = runtime_dir
    env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={runtime_dir}/bus'
    env.pop('DISPLAY', None)
    return env


def cogctl(*args):
    """Run a cogctl command; True on success"""
    try:
        r = subprocess.run(['cogctl', *args], env=user_session_env(), capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.error(f"cogctl {' '.join(map(short, args))}: {e}")
        return False
    if r.returncode != 0:
        logger.error(f"cogctl {' '.join(map(short, args))}: {(r.stderr or r.stdout).strip()}")
    return r.returncode == 0


def wpe_command(url):
    cfg = state['config']
    params = cfg.get('wpe_platform_params') or 'renderer=gles'
    rotation = WPE_ROTATION.get(cfg.get('screen_rotation', 'normal'), 0)
    if rotation and 'rotation=' not in params:
        params += f',rotation={rotation}'
    return ['cog', '--platform=drm', f'--platform-params={params}', '--webprocess-failure=restart', *cfg.get('wpe_extra_args', []), url]


def wait_for_session_bus(timeout=60):
    """At boot the kiosk user's session bus (from the lingering user manager) may not exist yet;
    cog registers on it and cogctl reaches cog through it."""
    bus = user_session_env()['DBUS_SESSION_BUS_ADDRESS'].split('=', 1)[1]
    deadline = time.monotonic() + timeout
    while state['running'] and time.monotonic() < deadline:
        alive()
        if os.path.exists(bus):
            return
        time.sleep(1)
    logger.warning(f"No session bus at {bus} after {timeout}s, starting cog anyway")


def launch_wpe(url):
    wait_for_session_bus()
    cmd = wpe_command(url)
    logger.info(f"Launching: {' '.join(short(part) for part in cmd)}")
    log_path = os.path.expanduser(WPE_LOG)
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        # append mode, so that the monitor can empty the file while cog writes to it
        open(log_path, 'wb').close()
        out = open(log_path, 'ab')
    except OSError:
        out = subprocess.DEVNULL
    state['chrome_process'] = subprocess.Popen(cmd, env=user_session_env(), stdout=out, stderr=subprocess.STDOUT)
    if out is not subprocess.DEVNULL:
        out.close()
    # cog is ready once it answers on D-Bus
    for _ in range(30):
        alive()
        if state['chrome_process'].poll() is not None:
            # left in place: the browser monitor starts it again
            logger.error(f"cog exited with code {state['chrome_process'].returncode} (output: {log_path})")
            return
        try:
            if subprocess.run(['cogctl', 'ping'], env=user_session_env(), capture_output=True, timeout=5).returncode == 0:
                break
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.5)
    logger.info("WPE connected")
    schedule_auto_reset()


# ── Recovery ──────────────────────────────────────────────────────────────────
# When the browser starts again and again but never answers, a new one does not help: the screen session below
# it, or the graphics driver, hangs. Then that is started again, and after that the device.
# Only for a browser command that has worked on this device. One that never did is not repaired by that, and it may
# show its page all the same: Google Chrome, for example, does not answer with its usual profile.
RECOVER_TOOL = '/usr/local/sbin/avakiosc-recover'   # root's, with limits of its own; from setup-avakiosc.sh
WORKED_FILE = os.path.join(nodeapps.BASE_DIR, 'browser-worked.json')
START_TIMEOUT = 180       # from the start of the browser until it has to answer; longer where it was slow before
START_STABLE = 2 * 60     # of answering, then it counts as started
STARTS = 3                # failed ones, before anything else is tried
SCREEN_AFTER = 2 * 60     # from the first failed start: a browser package may just be being replaced
RECOVERY_PAUSE = 10 * 60  # between one try and the next


def browser_key():
    return [browser_command(), state['config'].get('debug_port', 9222)]


def worked_after():
    """The most seconds that this browser command took to answer on this device; None if it never has"""
    try:
        with open(WORKED_FILE) as f:
            saved = json.load(f)
        return float(saved['seconds']) if saved['browser'] == browser_key() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def tab_answered():
    """A page of this browser has answered"""
    if state['tab_answered']:
        return
    now = time.monotonic()
    state['tab_answered'], state['connected_since'] = True, now
    seconds, before = round(now - max(state['launched'], 0), 1), worked_after()
    if state['launched'] < 0 or (before is not None and seconds <= before):
        return
    try:
        with open(WORKED_FILE + '.new', 'w') as f:
            json.dump({'browser': browser_key(), 'seconds': seconds}, f)
        os.replace(WORKED_FILE + '.new', WORKED_FILE)
    except OSError as e:
        logger.error(f"Save {WORKED_FILE}: {e}")


def can_recover():
    """Only with the watchdog on, like every hang. WPE has neither DevTools nor a screen session."""
    return bool(state['config'].get('watchdog', True)) and browser_engine() != 'wpe' and worked_after() is not None


def start_limit():
    """Seconds that the browser may take to answer"""
    return max(START_TIMEOUT, 2 * state['config'].get('devtools_wait', 60), min(600, 3 * (worked_after() or 0)))


def is_without_monitor():
    """Every output says so. Chromium on Cage starts only once there is a monitor, and waits for it as long as it takes."""
    states = []
    for path in glob.glob(MONITOR_STATES):
        try:
            with open(path) as f:
                states.append((os.path.basename(os.path.dirname(path)), f.read().strip()))
        except OSError:
            return False   # changing just now
    states = [value for name, value in states if 'Writeback' not in name]
    return bool(states) and all(value == 'disconnected' for value in states)


def never_answered():
    """The browser runs, but is not there although it had its time"""
    if state['was_connected']:
        return False
    is_waiting = is_without_monitor()
    if is_waiting != state['waits_for_monitor']:
        state['waits_for_monitor'] = is_waiting
        logger.info("The browser does not answer, and no monitor is connected: waiting for one" if is_waiting else "A monitor is connected")
    if is_waiting:
        state['launched'] = time.monotonic()   # its time begins with the monitor
        return False
    return can_recover() and time.monotonic() - state['launched'] > start_limit()


def start_failed():
    """Counts a browser that ended, or is ended, without ever having answered. More than one: see above."""
    if state['tab_answered'] or not can_recover() or is_without_monitor():
        return
    now = time.monotonic()
    if not state['failing_since']:
        state['failing_since'], state['next_recovery'] = now, now + SCREEN_AFTER
    state['failed_starts'] += 1
    if state['failed_starts'] < STARTS or now < state['next_recovery']:
        return
    state['failed_starts'], state['next_recovery'] = 0, now + RECOVERY_PAUSE
    state['screen_restarted'] = not state['screen_restarted']
    if state['screen_restarted']:
        logger.warning("The browser does not start, starting the screen session again")
        run_as_root(RECOVER_TOOL, 'screen')
    else:
        logger.warning("The browser still does not start, asking for a restart of the device")
        run_as_root(RECOVER_TOOL, 'reboot')


def browser_runs_well():
    """For some time now: what was tried before is forgotten"""
    if state['start_confirmed'] and not state['failing_since']:
        return
    state['failed_starts'], state['failing_since'], state['screen_restarted'] = 0, None, False
    state['start_confirmed'] = True
    if os.path.exists(RECOVER_TOOL):
        run_as_root(RECOVER_TOOL, 'done')


def check_browser():
    """Start the browser again when it is gone without having been stopped, and connect to it
    again when the DevTools connection is lost"""
    with state['browser_lock']:
        if not state['running'] or not state['browser_wanted']:
            return
        proc = state['chrome_process']
        if proc is None or proc.poll() is not None:
            if proc:
                logger.warning(f"Browser exited with code {proc.returncode}, starting it again")
                start_failed()
                if state['hardware_video'] and time.monotonic() - state['hardware_video'][1] < VIDEO_START_TIME:
                    video_crashed()
                _terminate_browser()
                _launch_browser(url_after_crash())
            else:
                _launch_browser(restart_url())
        elif browser_engine() != 'wpe' and not state['chrome_tab']:
            try:
                _connect_devtools()
            except Exception:
                if not never_answered():
                    raise
                logger.warning(f"The browser does not answer {start_limit():.0f} seconds after its start, starting it again")
                start_failed()
                restart_browser()
                return
            logger.info("Chrome connected")
            schedule_auto_reset()
        elif state['connected_since'] and time.monotonic() - state['connected_since'] > START_STABLE:
            browser_runs_well()


def can_connect(url):
    """Whether something answers at the address; True when that cannot be told (files, bad addresses)"""
    try:
        parsed = urlparse(url or '')
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return True
        socket.create_connection((parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)), timeout=2).close()
        return True
    except (OSError, ValueError):
        return False


# The error page of the browser, and a page with which the server reports an error, such as while it starts again
PAGE_STATE = ("location.protocol==='chrome-error:'?'chrome-error:':(s=>s===404||s>=500?'error:'+s:location.protocol)"
              "((performance.getEntriesByType('navigation')[0]||{}).responseStatus)")
NAVIGATE_TIMEOUT = 5     # then the browser is left to go on by itself, and commands do not wait any longer
LOAD_TIMEOUT = 2 * 60
MAX_PAUSE = 30
TRY_ANYWAY = 60          # seconds of "does not answer", then a browser with a proxy of its own tries nevertheless
CRASH_LIMIT = 3          # so often within CRASH_TIME the same page takes the browser down or hangs, then the start page is shown
CRASH_TIME = 10 * 60
PROBE_TIMEOUT = 5
APP_CHECK = 5            # seconds between two looks at whether the app on the screen was started again
WAITING_PAGE = ('<!DOCTYPE html><meta charset="utf-8"><title>__TITLE__</title>'
                '<style>body{margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2vh;'
                'background:#0d1117;color:#e5e7eb;font-family:system-ui,sans-serif;text-align:center}'
                'h1{margin:0;font-size:4vw;font-weight:600}p{margin:0;font-size:1.6vw;color:#7d9ab5}'
                'i{width:4vw;height:4vw;border:.4vw solid #253040;border-top-color:#128FCF;border-radius:50%;'
                'animation:t 1s linear infinite}@keyframes t{to{transform:rotate(1turn)}}</style>'
                '<i></i><h1>__TITLE__</h1><p id="s">__REASON__</p>')


def find_app(url):
    """The uploaded app whose page this is, if one"""
    if is_stream(url):
        return None
    try:
        return nodeapps.find(url)
    except (nodeapps.AppError, OSError):
        return None


def probe(url, who='The server'):
    """'' when the page is there, as far as that can be told from here; otherwise what is wrong"""
    if not re.match(r'https?://', url or '', re.I) or is_stream(url):
        return ''
    parts = urlsplit(url)
    try:
        headers = {'User-Agent': 'Mozilla/5.0', 'Accept': 'text/html,*/*;q=0.8'}
        login, at, host = parts.netloc.rpartition('@')   # urlopen takes a login for a part of the host name
        if at:
            user, _, password = login.partition(':')
            headers['Authorization'] = 'Basic ' + base64.b64encode(f'{unquote(user)}:{unquote(password)}'.encode()).decode()
        address = quote(urlunsplit(parts._replace(netloc=host)), safe="/?&=%:#+,;@!$'()*-._~[]")
        with urlopen(Request(address, headers=headers), timeout=PROBE_TIMEOUT):
            return ''
    except HTTPError as e:
        e.close()
        return f'{who} answers with error {e.code} for {parts.path or "/"}' if e.code == 404 or e.code >= 500 else ''
    except (InvalidURL, ValueError):
        return ''   # an address that only the browser understands
    except socket.timeout:
        return ''   # connected, and only slow. A connection that is not made in time comes as URLError.
    except (OSError, HTTPException) as e:
        if 'CERTIFICATE' in str(e):
            return ''   # the browser may do better
        return f'{who} does not answer yet'


def app_problem(url):
    """Before a page of an app is loaded: Node-RED answers "Cannot GET" until its pages are there"""
    name = find_app(url)
    if not name:
        return ''
    problem = probe(url, 'The app')
    if not problem:
        return ''
    try:
        return nodeapps.waiting_reason(name, bool(state['config'].get('node_apps_enabled'))) or problem
    except (nodeapps.AppError, OSError):
        return problem


def waiting_page(url, reason):
    title = (state['app'] or {}).get('name') or urlsplit(url).netloc.rpartition('@')[2] or 'AVAkiOSC'
    page = WAITING_PAGE.replace('__TITLE__', html.escape(title)).replace('__REASON__', html.escape(reason))
    return 'data:text/html;charset=utf-8,' + quote(page)


def wait_for(url, reason, pause=1):
    """Notes that url is waited for; returns the page to show meanwhile"""
    state['wait'] = {'url': url, 'next': time.monotonic() + pause, 'reason': reason, 'since': time.monotonic()}
    return waiting_page(url, reason)


def watch_app(url):
    """Notes whose page is wanted, to load it again after that app was started again"""
    name = find_app(url)
    if not name:
        state['app'] = None
        return
    try:
        port = urlsplit(nodeapps.url(name)).port
        started = nodeapps.started_at(name)
    except (nodeapps.AppError, OSError, ValueError):
        port, started = urlsplit(url).port, None
    state['app'] = {'name': name, 'port': port, 'started': started, 'checked': time.monotonic(), 'watched': time.time() * 1000}


def follow_app():
    """After the app on the screen was started again or updated, its page is loaded again, on a new port too"""
    app, url = state['app'], state['wanted_url']
    if not app or is_black() or state['on_test_picture'] or not state['chrome_process'] or time.monotonic() - app['checked'] < APP_CHECK:
        return
    app['checked'] = time.monotonic()
    try:
        started = nodeapps.started_at(app['name'])
        port = urlsplit(nodeapps.url(app['name'])).port
    except (nodeapps.AppError, OSError, ValueError):
        return
    # an app that an earlier version started does not say when: then any start after the page was loaded counts
    known = app['started'] if app['started'] is not None else None if state['wait'] else app['watched']
    is_new = started is not None and known is not None and (started != known if app['started'] is not None else started > known)
    app['started'] = started if started is not None else app['started']
    parts = urlsplit(url)
    if port and app['port'] and port != app['port'] and parts.port == app['port']:
        url = urlunsplit(parts._replace(netloc=f'{parts.netloc.rpartition(":")[0]}:{port}'))
        is_new = True
    app['port'] = port
    if is_new:
        with state['browser_lock']:
            if state['app'] is app and not is_black() and not state['on_test_picture']:
                logger.info(f"{app['name']} was started again, loading its page")
                show_wanted(url, below_screensaver=state['screensaver_overlay'])


def watch_page():
    """One look at the page: waits for what is not there yet, and for errors, which Chromium would keep for good.
    A screensaver over the page stays."""
    if browser_engine() == 'wpe' or is_black() or state['unsent'] or state['on_test_picture'] or not state['chrome_tab'] \
            or not state['wanted_url']:
        return
    tab, url, wait = state['chrome_tab'], state['wanted_url'], state['wait']
    if not url.startswith(('http', 'file:')):
        return
    if wait and wait['url'] == url:
        if time.monotonic() < wait['next']:
            return
        problem = app_problem(url) if state['app'] else probe(url)
        # a proxy that only the browser knows. Without one, it would only show its error page again and again
        if not state['app'] and problem.endswith('does not answer yet') and '--proxy-' in browser_command() \
                and time.monotonic() - wait['since'] >= TRY_ANYWAY:
            problem = ''
        with state['browser_lock']:
            if state['wait'] is not wait or state['wanted_url'] != url or is_black():
                return
            if problem:
                wait['next'] = time.monotonic() + 1
                if problem != wait['reason']:
                    wait['reason'] = problem
                    tab_command('Runtime.evaluate', expression="{const s=document.getElementById('s');if(s&&location.protocol==='data:')"
                                                               f"s.textContent={json.dumps(problem)}}}")
            elif tab_command('Page.navigate', url=page_of(url)):
                state['wait'], state['page_pending'] = None, False
            else:
                wait['next'] = time.monotonic() + 1
        return
    with state['browser_lock']:
        if state['chrome_tab'] is not tab or state['wanted_url'] != url:
            return
        if state['loading_since'] is not None:   # what is shown is still the page before
            if time.monotonic() - state['loading_since'] < LOAD_TIMEOUT:
                return
            problem = 'The page does not load'
        else:
            value = tab.call_method('Runtime.evaluate', _timeout=5, expression=PAGE_STATE, returnByValue=True).get('result', {}).get('value')
            if value == 'chrome-error:':
                problem = (app_problem(url) if state['app'] else probe(url)) or 'The page cannot be loaded'
            elif str(value).startswith('error:'):
                problem = f"The {'app' if state['app'] else 'server'} answers with error {value[6:]}"
            elif state['page_pending']:
                problem = probe(url)
                state['page_pending'] = bool(problem)
            else:
                state['failures'] = 0
                return
            if not problem:
                return
        state['failures'] += 1
        if state['failures'] == 1:
            logger.warning(f"{url}: {problem}, trying until it works")
        state['loading_since'], state['page_pending'] = None, False
        # through tab_call and not goto_url, which would take the screensaver away
        tab_command('Page.navigate', url=wait_for(url, problem, min(2 ** state['failures'], MAX_PAUSE)))
        state['loading_since'] = None


def recover_wpe_page():
    """WPE cannot say whether it shows an error page. It does when the server could not be reached."""
    url = state['wanted_url']
    page = page_of(url)
    if not is_black() and state['page_pending'] and browser_ready() and can_connect(page) and wait_for_local_url(page, 1):
        with state['browser_lock']:
            if state['wanted_url'] == url and cogctl('open', page):
                logger.info(f"{short(url)} can be reached now")
                state['page_pending'], state['wait'] = False, None


def restart_url():
    """The page that a new browser shows instead of the present one; None for the usual one"""
    return None if state['on_test_picture'] or state['on_screensaver'] else state['wanted_url']


def url_after_crash():
    """restart_url() for a browser that follows a crash: the start page when this page took it down, or hung, again and again"""
    url = restart_url()
    if not url or state['stopped']:
        return url
    now = time.monotonic()
    state['deaths'] = [(page, at) for page, at in state['deaths'] if page == url and now - at < CRASH_TIME] + [(url, now)]
    if len(state['deaths']) < CRASH_LIMIT:
        return url
    state['deaths'] = []
    logger.warning(f"{short(url)} ended the browser {CRASH_LIMIT} times, showing the start page")
    return None


def restart_browser(url_of=restart_url):
    """With the page that it shows now"""
    url = url_of()
    _terminate_browser()
    _launch_browser(url)


def restart_hung_page():
    """A page that hangs answers nothing any more, and one that crashed never comes back by itself"""
    with state['browser_lock']:
        if state['crashed'] and state['was_connected']:   # whatever the watchdog switch says
            state['crashed'], state['page_hangs'] = False, 0
            logger.warning("Starting the browser again after the crash of the page")
            restart_browser(url_after_crash)
            return
        loading = state['loading_since']
        # while a server takes its time, Chromium answers nothing either: that is watched as a load, not as a hang.
        # Not for ever: a browser that hangs does not get better by being sent a page every minute
        is_loading = loading is not None and time.monotonic() - min(loading, state['silent_since'] or loading) < LOAD_TIMEOUT
        if not state['was_connected'] or not state['config'].get('watchdog', True) or is_loading:
            state['page_hangs'] = 0
            return
        if state['page_hangs'] < PAGE_HANGS:
            try:
                if not state['chrome_tab']:   # and check_browser() cannot connect to it again
                    raise RuntimeError('no connection')
                state['chrome_tab'].call_method('Runtime.evaluate', _timeout=5, expression='1')
                state['page_hangs'], state['silent_since'] = 0, None
                tab_answered()
            except Exception:
                state['page_hangs'] += 1
        if state['page_hangs'] < PAGE_HANGS:
            return
        state['page_hangs'] = 0
        logger.warning("The page does not respond, starting the browser again")
        start_failed()
        restart_browser(url_after_crash)


def is_graphics_process(pid):
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            return b'--type=gpu-process' in f.read()
    except OSError:
        return False


def graphics_process(browser):
    """The process id of Chromium's graphics process, None if there is none. Its parent is not the browser
    itself, but a helper process of it."""
    parents, found = {}, []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            with open(f'/proc/{entry}/stat') as f:
                parents[int(entry)] = int(f.read().rpartition(')')[2].split()[1])
            if is_graphics_process(entry):
                found.append(int(entry))
        except (OSError, ValueError, IndexError):
            pass   # ended just now
    for pid in found:
        parent = parents.get(pid)
        while parent and parent != browser:
            parent = parents.get(parent)
        if parent:
            return pid
    return None


def find_graphics_process():
    """The first one of a new browser: any other one later means that it crashed"""
    browser = state['chrome_process'].pid
    if (state['gpu_process'] or (None,))[0] != browser:
        gpu = graphics_process(browser)
        if gpu:
            state['gpu_process'] = (browser, gpu)


def recover_graphics():
    """Chromium starts its graphics process again after a crash, but WebGL pages stay black until they are
    loaded again, and after three crashes it goes on without the graphics card. A new browser has it back."""
    with state['browser_lock']:
        proc = state['chrome_process']
        if not proc or not state['chrome_tab']:
            return
        browser, before = state['gpu_process'] or (None, None)
        if browser == proc.pid and is_graphics_process(before):
            return
        gpu = graphics_process(proc.pid)
        if not gpu:
            return   # being started
        state['gpu_process'] = (proc.pid, gpu)
        if browser != proc.pid or before == gpu:
            return
        if video_crashed():
            restart_browser()
            return
        # Not more than once an hour, as the graphics card may be broken
        if time.monotonic() - state['gpu_restart'] > GPU_RETRY:
            state['gpu_restart'] = time.monotonic()
            logger.warning("The graphics process of the browser crashed, starting the browser again")
            restart_browser()
        elif not state['screensaver_overlay']:
            logger.warning("The graphics process of the browser crashed, loading the page again")
            tab_command('Page.reload')


def cache_size(folder):
    size = 0
    for path, _, names in os.walk(folder):
        for name in names:
            try:
                size += os.lstat(os.path.join(path, name)).st_size
            except OSError:
                pass
    return size


def limit_cache():
    """The cache of Chromium grows for years, and would fill the small disk of a kiosk"""
    if time.monotonic() - state['cache_check'] < CACHE_INTERVAL:
        return
    state['cache_check'] = time.monotonic()
    if sum(cache_size(os.path.expanduser(folder)) for folder in CHROMIUM_CACHES) > CACHE_MAX and tab_command('Network.clearBrowserCache'):
        logger.info("The cache was full and is empty again")   # no logins or data of the pages


def available_memory():
    """The part of the memory that is free, from 0 to 1"""
    with open('/proc/meminfo') as f:
        values = {line.split(':')[0]: int(line.split()[1]) for line in f}
    return values['MemAvailable'] / values['MemTotal']


def limit_memory():
    """Some pages slowly need more and more. Better a short start of the browser than a system without memory."""
    now = time.monotonic()
    if now - state['memory_restart'] < MEMORY_RETRY or not state['chrome_process'] or available_memory() > MEMORY_MIN:
        return
    logger.warning("The memory is nearly full, starting the browser again")
    state['memory_restart'] = now
    with state['browser_lock']:
        restart_browser()


# ── Monitor ───────────────────────────────────────────────────────────────────
# X keeps running without a monitor, but nothing there sets the picture up again when one is connected
# later. Cage does, without the rotation. WPE has the screen for itself.
MONITOR_STATES = '/sys/class/drm/card*-*/status'
MONITOR_SETTLE = 3    # seconds without a change: a TV that is switched on reports itself more than once
MONITOR_TRIES = 12    # one every 5 s, X may still be starting
MONITOR_SETS = 3      # of these may set the mode, it lets the screen go dark for a moment
TOUCH_DELAYS = (0, 5, 15)   # the touch input of a monitor is a USB device of its own, and can come later


def connected_monitors():
    """Outputs with a monitor, as the kernel knows them. Unlike "xrandr --query" this does not ask the monitor."""
    connected = set()
    for path in glob.glob(MONITOR_STATES):
        try:
            with open(path) as f:
                if f.read().strip() == 'connected':
                    connected.add(os.path.basename(os.path.dirname(path)))
        except OSError:
            pass   # unplugged just now
    return connected


def saved_rotation():
    """From the file: the WebAdmin turns the screen without a restart of this service"""
    try:
        with open(config_path()) as f:
            rotation = (yaml.safe_load(f) or {}).get('screen_rotation')
    except (OSError, AttributeError, yaml.YAMLError):
        rotation = state['config'].get('screen_rotation')
    return rotation if rotation in nodeapps.TOUCH_MATRIX else 'normal'


def read_outputs(listing):
    """The outputs that "xrandr --query" prints"""
    outputs = []
    for line in listing.splitlines():
        m = re.match(r'(\S+) (connected|disconnected)\b(?: primary)?(?: (\d+x\d+\+\d+\+\d+)(?: (left|inverted|right)\b)?)?', line)
        if m:
            outputs.append({'name': m[1], 'connected': m[2] == 'connected', 'on': bool(m[3]), 'rotation': m[4] or 'normal', 'modes': 0, 'fits': False})
        elif line.startswith('   ') and outputs:
            outputs[-1]['modes'] += 1
            outputs[-1]['fits'] |= '*' in line   # without it the mode is of the monitor before
    return outputs


def picture_of(outputs):
    """The output with a picture, or None"""
    return next((o for o in outputs if o['connected'] and o['on'] and o['fits']), None)


def picture_options(outputs, rotation):
    """What xrandr has to do for a picture: [] when there is one already, None when there is no monitor it could be done for"""
    shown = picture_of(outputs)
    if shown:
        return [] if shown['rotation'] == rotation else ['--output', shown['name'], '--rotate', rotation]
    monitor = next((o for o in outputs if o['connected'] and o['modes']), None)
    if not monitor:
        return None
    options = [part for o in outputs if o['on'] and not o['connected'] for part in ('--output', o['name'], '--off')]
    return options + ['--output', monitor['name'], '--preferred' if monitor['on'] else '--auto', '--rotate', rotation]


def restore_picture():
    """After a monitor was connected: sets its mode and rotation if X did not. Never touches a screen that
    is right. Returns the rotation that the picture has, None without a picture."""
    sets = 0
    for attempt in range(MONITOR_TRIES):
        if attempt:
            time.sleep(5)
        if not state['running'] or not connected_monitors():
            return None
        try:
            outputs = read_outputs(subprocess.check_output(['xrandr', '--query'], text=True, timeout=10, stderr=subprocess.DEVNULL))
            options = picture_options(outputs, saved_rotation())
            shown = picture_of(outputs)
            if options == [] or shown and sets >= MONITOR_SETS:   # perhaps it cannot be turned
                return shown['rotation']
            if options and sets < MONITOR_SETS:
                sets += 1
                if sets == MONITOR_SETS and not shown:
                    options = options[:-2]   # a picture that is not turned is better than none
                logger.info(f"Monitor: xrandr {' '.join(options)}")
                done = subprocess.run(['xrandr', *options], timeout=10, text=True, stderr=subprocess.PIPE)   # the next look tells if it worked
                if done.returncode:
                    logger.warning(f"Monitor: {done.stderr.strip() or done.returncode}")
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(f"Monitor: {e}")
    logger.error('Monitor connected, but it cannot be given a picture')
    return None


def monitor_connected():
    if on_wayland():
        if saved_rotation() != 'normal':
            apply_wayland_rotation()
        return
    rotation = restore_picture()
    if rotation and (rotation != 'normal' or saved_rotation() != 'normal'):
        for delay in TOUCH_DELAYS:
            time.sleep(delay)
            nodeapps.apply_touch_rotation(rotation)   # of the picture, also when that could not be turned


def watch_monitors(known):
    """One look. Returns what is connected, for the next one; None when that is not known."""
    now = connected_monitors()
    if now == known:
        return now
    time.sleep(MONITOR_SETTLE)
    if connected_monitors() != now:
        return None   # still changing, and the picture may be gone by now: look again
    if now - (known or set()):
        monitor_connected()
    return now


def init_monitor_thread():
    if browser_engine() == 'wpe':
        return

    def loop():
        known = connected_monitors() if on_wayland() else None   # X may have started without a monitor
        while state['running']:
            try:
                known = watch_monitors(known)
            except Exception as e:
                logger.error(f"Monitor check: {e}")
            time.sleep(1)

    threading.Thread(target=loop, daemon=True).start()


# ── Always on top ─────────────────────────────────────────────────────────────

def x_property(name, *window):
    out = subprocess.check_output(['xprop', *window, name], text=True, timeout=3, stderr=subprocess.DEVNULL)
    return out.partition('#')[2] or out.partition('=')[2]


def keep_on_top():
    """Puts the browser in front again when another window is. The on-screen keyboard may be there.
    Only for X: with Cage and WPE there is nothing but the page."""
    if not state['config'].get('always_on_top') or not browser_ready() or browser_engine() == 'wpe' or on_wayland():
        return
    windows = [w.strip() for w in x_property('_NET_CLIENT_LIST_STACKING', '-root').split(',') if w.strip()]
    browser = None
    in_front = []
    for window in reversed(windows):   # the first is at the back
        kind = x_property('WM_CLASS', '-id', window).lower()
        if 'chrom' in kind:
            browser = window
            break
        if 'onboard' not in kind:
            in_front.append(kind.strip())
    if browser and in_front:
        logger.info(f"Back in front of {', '.join(in_front)}")
        subprocess.run(['xdotool', 'windowactivate', browser], check=True, timeout=3, stderr=subprocess.DEVNULL)


def cap_wpe_log():
    """cog can run for months: don't let its output fill the disk"""
    path = os.path.expanduser(WPE_LOG)
    try:
        if os.path.getsize(path) > WPE_LOG_MAX:
            os.truncate(path, 0)
    except OSError:
        pass


def init_browser_monitor_thread():
    """Keep the browser running (crash, GPU reset), so the screen never falls back to the text console"""
    def monitor_loop():
        while state['running']:
            time.sleep(5)
            alive()
            try:
                if browser_engine() == 'wpe':
                    cap_wpe_log()
                apply_input_blocks()
                limit_memory()
                if browser_engine() == 'wpe':
                    check_browser()
                    recover_wpe_page()
                else:
                    try:
                        check_browser()
                    finally:   # a browser that hangs cannot be connected to
                        restart_hung_page()
                    recover_graphics()
                    limit_cache()
                    keep_on_top()
                refresh_test_picture()
            except Exception as e:
                logger.error(f"Browser monitor error: {e}")

    threading.Thread(target=monitor_loop, daemon=True).start()


def browser_ready():
    """True when the browser can take navigation commands"""
    if browser_engine() == 'wpe':
        return state['chrome_process'] is not None and state['chrome_process'].poll() is None
    return state['chrome_tab'] is not None


def terminate_chrome():
    """Terminate the browser"""
    with state['browser_lock']:
        state['browser_wanted'] = False
        _terminate_browser()


def _terminate_browser():
    if state['reset_timer']:
        state['reset_timer'].cancel()
        state['reset_timer'] = None
    if browser_engine() == 'wpe' and state['chrome_process'] and state['chrome_process'].poll() is None:
        cogctl('quit')
    
    _close_tab()
    state['chrome_browser'] = None
    state['was_connected'], state['tab_answered'], state['connected_since'] = False, False, None
    state['loading_since'] = state['silent_since'] = None
    
    if state['chrome_process']:
        try:
            state['chrome_process'].terminate()
            state['chrome_process'].wait(timeout=5)
        except:
            state['chrome_process'].kill()
        state['chrome_process'] = None
    
    logger.info("Browser terminated")


def next_command():
    """For a command that says what is on the screen; returns its number"""
    with state['browser_lock']:
        state['commands'] += 1
        return state['commands']


def goto_url(url, below_screensaver=False, number=None):
    """Navigate to URL; True on success. Nothing happens when a command came after number, by default the
    last one at the time of the call."""
    number = state['commands'] if number is None else number
    problem = app_problem(url)   # outside the lock, as it can take seconds
    # WPE shows nothing at all while a server cannot be reached
    if not problem and browser_engine() == 'wpe' and not is_stream(url) and not can_connect(url):
        problem = 'The server does not answer yet'
    # in one go: nothing may see the new page with the address of the one before
    with state['browser_lock']:
        if number != state['commands']:
            return False   # such as a "stop" while the server was asked
        return _goto_url(url, problem, below_screensaver)


def show_wanted(url, number=None, below_screensaver=False):
    """goto_url for what has to be on the screen in the end: what the browser cannot take now is sent
    again by send_unsent()"""
    number = state['commands'] if number is None else number
    if goto_url(url, below_screensaver, number):
        return
    with state['browser_lock']:
        if number == state['commands']:
            state.update(wanted_url=url, unsent=True, wait=None, shown_url=None, page_pending=False,
                         on_screensaver=below_screensaver, on_test_picture=url == state['test_picture'])


def send_unsent():
    number, url = state['commands'], state['wanted_url']
    if state['unsent'] and url and browser_ready():
        goto_url(url, state['on_screensaver'], number)


def _goto_url(url, problem, below_screensaver):
    if state['screensaver_overlay'] and not below_screensaver:
        lift_screensaver(is_now=True)
        state['screensaver_overlay'] = False
    before = state['wait']
    state['wait'], state['failures'] = None, 0
    watch_app(url)
    page = wait_for(url, problem) if problem else page_of(url)
    if browser_engine() == 'wpe':
        ok = browser_ready() and cogctl('open', page)
    else:
        ok = tab_command("Page.navigate", url=page)
    if ok:
        state['on_screensaver'] = below_screensaver or url.startswith(f'file://{SCREENSAVER_PAGE}')
        state['on_test_picture'] = url == state['test_picture']
        state['wanted_url'], state['unsent'] = url, False
        state['page_pending'] = browser_engine() == 'wpe' and (bool(problem) or not can_connect(page_of(url)))
        logger.info(f"Navigated: {short(url)}")
        schedule_auto_reset()
    else:
        state['wait'] = before
    return ok


def refresh_page():
    """Reload current page"""
    if state['wait'] or state['page_pending'] or state['unsent']:
        goto_url(state['wanted_url'], below_screensaver=state['screensaver_overlay'])
        return
    if browser_engine() == 'wpe':
        ok = browser_ready() and cogctl('reload')
    else:
        ok = tab_command("Page.reload")
    if ok:
        logger.info("Reloaded")
        schedule_auto_reset()


def profile_dirs():
    """The folders of Chromium with the data of the pages and with the cache"""
    given = [part.split('=', 1)[1] for part in shlex.split(browser_command()) if part.startswith('--user-data-dir=')]
    program = os.path.basename(shlex.split(browser_command())[0])
    name = next((folder for folder in ('google-chrome', 'chromium-browser') if folder in program), 'chromium')
    data = os.path.expanduser(given[-1] if given else f'~/.config/{name}')
    # only what is Chromium's own, whatever the folder is
    return [os.path.join(data, 'Default'), *map(os.path.expanduser, CHROMIUM_CACHES)]


def purge_browser_data():
    """Clears the cache, cookies and all storage of all pages. The page stays."""
    if browser_engine() != 'wpe' and state['chrome_process']:
        if (tab_command('Network.clearBrowserCache') and tab_command('Network.clearBrowserCookies')
                and tab_command('Storage.clearDataForOrigin', origin='*', storageTypes='all')):
            logger.info("Data cleared")
            return
        logger.warning("The browser cannot clear its data now, starting it without them")
    with state['browser_lock']:
        # cogctl has no clear-data command: WPE always starts again with empty folders
        is_running, url, wanted = state['chrome_process'] is not None, restart_url(), state['browser_wanted']
        if is_running:
            terminate_chrome()
        for folder in WPE_DATA_DIRS if browser_engine() == 'wpe' else profile_dirs():
            shutil.rmtree(os.path.expanduser(folder), ignore_errors=True)
        logger.info("Data cleared")
        if is_running:
            launch_chrome(url)


def query_status():
    """Get current status"""
    return {
        'active': state['chrome_process'] is not None,
        'pid': state['chrome_process'].pid if state['chrome_process'] else None,
        'home': home_url(),
        'reset_interval': state['config'].get('reset_time'),
        'screensaver_active': state['screensaver_active']
    }


def schedule_auto_reset():
    """Schedule automatic reset timer"""
    if state['reset_timer']:
        state['reset_timer'].cancel()
        state['reset_timer'] = None
    if state['config'].get('test_mode') or state['stopped']:
        return  # the picture stays until it is switched off, the black page until the next command
    
    interval = state['config'].get('reset_time', 0)
    if isinstance(interval, (int, float)) and interval > 0:
        def execute_reset():
            with state['browser_lock']:   # or a "stop" meanwhile would be undone
                if state['on_screensaver'] or state['stopped']:
                    return  # the screensaver stays until somebody is there
                if is_stream(state['wanted_url']) and state['wanted_url'] == home_url():
                    schedule_auto_reset()   # it connects again by itself, and would only be interrupted
                    return
                logger.info("Auto-reset")
                state['screensaver_active'] = False   # a remote goto may have replaced it
                if not goto_url(home_url()) and state['browser_wanted']:
                    schedule_auto_reset()
        
        state['reset_timer'] = threading.Timer(interval, execute_reset)
        state['reset_timer'].start()
        logger.info(f"Reset timer: {interval}s")


# ── State for the WebAdmin ────────────────────────────────────────────────────

def state_file():
    """Which page is shown or wanted, and what is on the screen. webadmin.py has the same expression."""
    run = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return os.path.join(run if os.path.isdir(run) else os.path.expanduser('~/.cache'), 'avakiosc-state.json')


def screen_state():
    """'page', 'black', 'test', 'screensaver', or None when there is no browser"""
    if not state['chrome_process']:
        return None
    if state['on_test_picture']:
        return 'test'
    if state['screensaver_overlay'] or state['on_screensaver']:
        return 'screensaver'
    return 'black' if is_black() else 'page'


def shown_address():
    """The address that a person would type: of the page under the test picture or the screensaver"""
    url = state['wanted_url']
    if not state['chrome_process']:
        return None
    if state['on_test_picture']:
        return state['before_test'] or state['home_seen'] or home_url()   # not yet asked for after a start in test mode
    if url and url.startswith(f'file://{SCREENSAVER_PAGE}'):
        return state['home_seen']
    # where somebody went from the wanted page; the player, the waiting page and error pages are not addresses
    shown = state['shown_url']
    if url and not state['wait'] and not is_stream(url) and not is_black() and shown \
            and shown.startswith(('http:', 'https:', 'file:')) and not shown.startswith(f'file://{quote(PLAYER_PAGE)}'):
        return shown
    return url


publish_lock = threading.Lock()


def publish_state():
    """Writes the state file, only after a change"""
    with publish_lock:
        if not state['running']:
            return   # the file is removed at the end
        data = {'url': shown_address(), 'screen': screen_state()}
        try:
            path = state_file()
            if data == state['published'] and os.path.exists(path):
                return
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.avakiosc-state-')   # mode 0600: addresses can have logins
            with open(fd, 'w') as f:
                json.dump(data, f)
            os.replace(tmp, path)
            state['published'] = data
        except (OSError, AttributeError) as e:
            logger.debug(f"State file: {e}")


def init_page_thread():
    def loop():
        last = None
        while state['running']:
            time.sleep(1)
            try:
                publish_state()
                send_unsent()
                follow_app()
                watch_page()
                last = None
            except Exception as e:
                if str(e) != last:   # not every second while a browser starts
                    last = str(e)
                    logger.warning(f"Page check: {e}")

    threading.Thread(target=loop, daemon=True).start()


class InputActivity:
    """Time of the last keyboard/mouse/touch event, read straight from /dev/input/event*
    (needs the 'input' group). Ends the screensaver at once, and tells the idle time when there is
    no X server (WPE, Cage)."""

    def __init__(self, pattern='/dev/input/event*', rescan=30):
        self.pattern = pattern
        self.rescan = rescan
        self.last = time.monotonic()
        self.is_new = threading.Event()
        self.fds = {}

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def idle_seconds(self):
        return time.monotonic() - self.last if self.fds else None

    def _scan(self):
        for path in glob.glob(self.pattern):
            if path not in self.fds:
                try:
                    self.fds[path] = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                except OSError:
                    pass

    def _drop(self, path):
        try:
            os.close(self.fds.pop(path))
        except (OSError, KeyError):
            pass

    def _loop(self):
        last_scan = float('-inf')
        while state['running']:
            if time.monotonic() - last_scan > self.rescan:
                self._scan()
                last_scan = time.monotonic()
            if not self.fds:
                time.sleep(5)
                continue
            by_fd = {fd: path for path, fd in self.fds.items()}
            try:
                readable, _, _ = select.select(list(by_fd), [], [], 5)
            except OSError:
                readable = []
            for fd in readable:
                try:
                    if os.read(fd, 4096):
                        self.last = time.monotonic()
                        self.is_new.set()
                except BlockingIOError:
                    pass
                except OSError:  # device unplugged
                    self._drop(by_fd[fd])


input_activity = InputActivity()


# ── Block touch and keyboard ──────────────────────────────────────────────────
# The kernel can silence a single input device ("inhibited", since Linux 5.11), whatever shows the
# picture. A udev rule of setup-avakiosc.sh lets the 'input' group write to it.
INPUT_BLOCKS = (('disable_touch', 'ID_INPUT_TOUCHSCREEN'), ('disable_keyboard', 'ID_INPUT_KEYBOARD'))


def input_blocked(udev_data, config):
    """Whether the settings block a device, from its udev record; None = not a device they are about"""
    kinds = [key for key, kind in INPUT_BLOCKS if f'E:{kind}=1' in udev_data.split('\n')]
    return any(config.get(key) for key in kinds) if kinds else None


def apply_input_blocks(sys_root='/sys/class/input', udev_root='/run/udev/data'):
    """Also called every few seconds, for devices that were plugged in"""
    for path in glob.glob(os.path.join(sys_root, 'event*')):
        try:
            with open(os.path.join(path, 'dev')) as f:
                number = f.read().strip()
            with open(os.path.join(udev_root, f'c{number}')) as f:
                blocked = input_blocked(f.read(), state['config'])
            if blocked is None:
                continue
            with open(os.path.join(path, 'device', 'inhibited')) as f:
                if f.read().strip() == str(int(blocked)):
                    continue
            with open(os.path.join(path, 'device', 'inhibited'), 'w') as f:
                f.write(str(int(blocked)))
            logger.info(f"{'Blocked' if blocked else 'Allowed'} input device {os.path.basename(path)}")
        except FileNotFoundError:
            continue   # unplugged, or a kernel without it
        except OSError as e:
            if not state['input_error']:
                logger.error(f"Block touch/keyboard: {e}")
            state['input_error'] = True


def set_input_option(name, value):
    """hide_cursor, disable_touch, disable_keyboard: at once"""
    save_setting(name, nodeapps.is_on(value))
    if name != 'hide_cursor':
        state['input_error'] = False
        apply_input_blocks()
        return
    with state['browser_lock']:
        if state['chrome_tab']:
            try:
                apply_cursor(state['chrome_tab'])
            except Exception as e:
                logger.error(f"Mouse pointer: {e}")


def has_x_idle():
    return browser_engine() != 'wpe' and not on_wayland()


def get_idle_seconds():
    """Seconds since the last user input: xprintidle on X11, /dev/input without X; None if unknown"""
    if not has_x_idle():
        return input_activity.idle_seconds()
    try:
        out = subprocess.check_output(['xprintidle'], timeout=3)
        return int(out.strip()) / 1000.0
    except Exception:
        return None


# ── Screensaver ───────────────────────────────────────────────────────────────
# Chromium: laid over the page, with the start page loaded below. So the first touch only has to take
# it away, which the page does itself. WPE has no DevTools and shows screensaver.html instead.
SCREENSAVER_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'screensaver.html')
STANDARD_LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pke-logo.svg')
WPE_PAGE_SECONDS = 10   # for the start page to load, before the screensaver page takes its place
# Only built with functions and styles that no security policy of a page can refuse
SCREENSAVER_SCRIPT = r"""(function (isFresh) {
  if (window !== window.top) return ''
  const SWALLOWED = ['pointerdown', 'pointermove', 'pointerup', 'pointercancel', 'mousedown', 'mousemove', 'mouseup', 'click', 'dblclick', 'auxclick',
    'contextmenu', 'touchstart', 'touchmove', 'touchend', 'touchcancel', 'wheel', 'keydown', 'keypress', 'keyup']
  let saver = window.__avk_screensaver
  if (saver && !isFresh && (saver.isAwake || saver.dialog.isConnected)) return saver.report()
  if (saver) saver.remove()
  const root = document.documentElement
  if (!root) {
    new MutationObserver((_, observer) => {
      if (document.documentElement) { observer.disconnect(); window.__avk_show() }
    }).observe(document, { childList: true })
    return ''
  }
  const style = (element, values) => { for (const [name, value] of Object.entries(values)) element.style.setProperty(name, value, 'important') }
  const add = (parent, tag, values) => { const element = document.createElement(tag); style(element, values); return parent.appendChild(element) }

  const dialog = document.createElement('dialog')
  dialog.id = 'avk-screensaver'
  style(dialog, { all: 'initial', display: 'block', position: 'fixed', inset: '0', width: '100vw', height: '100vh', 'max-width': 'none', 'max-height': 'none',
    background: '#000', overflow: 'hidden', cursor: 'none', 'touch-action': 'none', outline: 'none', opacity: '1' })
  const host = add(dialog, 'div', { all: 'initial', cursor: 'none' })
  const inside = host.attachShadow({ mode: 'closed' })
  const cover = { position: 'absolute', inset: '0', width: '100%', height: '100%', 'object-fit': 'cover', opacity: '0', transition: 'opacity 1s' }
  let [shown, spare] = [add(inside, 'canvas', cover), add(inside, 'canvas', cover)]
  const group = add(inside, 'div', { position: 'absolute', display: 'flex', 'flex-direction': 'column', 'align-items': 'center' })
  const clock = add(group, 'div', { color: '#fff', font: "200 9vw -apple-system, 'Segoe UI', Roboto, sans-serif", 'letter-spacing': '.05em', 'white-space': 'nowrap' })
  let logo = add(group, 'div', {})

  const updateClock = () => {
    const now = new Date()
    clock.textContent = [now.getHours(), now.getMinutes(), now.getSeconds()].map(n => String(n).padStart(2, '0')).join(':')
  }
  const move = () => {
    style(group, { left: Math.random() * Math.max(innerWidth - group.offsetWidth, 0) + 'px', top: Math.random() * Math.max(innerHeight - group.offsetHeight, 0) + 'px' })
  }
  const timers = [setInterval(updateClock, 1000), setInterval(move, 20000)]
  const keys = { logo: null, background: null }

  const toBitmap = (type, data) => createImageBitmap(new Blob([Uint8Array.from(atob(data), c => c.charCodeAt(0))], { type }))
  const draw = (canvas, bitmap, width, height) => {
    const scale = Math.max(width / bitmap.width, height / bitmap.height)
    canvas.width = width
    canvas.height = height
    canvas.getContext('2d').drawImage(bitmap, (width - bitmap.width * scale) / 2, (height - bitmap.height * scale) / 2, bitmap.width * scale, bitmap.height * scale)
    bitmap.close()
  }

  // Not an <img>: a page can refuse those that are not its own
  const toDrawing = ([tag, attributes, children]) => {
    const element = document.createElementNS('http://www.w3.org/2000/svg', tag)
    for (const [name, value] of Object.entries(attributes)) {
      if (name === 'style') element.style.cssText = value
      else element.setAttribute(name, value)
    }
    element.append(...children.map(toDrawing))
    return element
  }

  let wakeTimer
  const held = new Set()   // fingers, buttons and keys that are down: they belong to the wake-up, not to the page
  const removeSoon = () => {
    clearTimeout(wakeTimer)
    wakeTimer = setTimeout(saver.remove, held.size ? 5000 : 400)   // the end of a touch can get lost
  }
  let last = null
  const onInput = (event) => {
    if (!event.isTrusted) return
    event.stopImmediatePropagation()
    if (event.cancelable) event.preventDefault()
    const { type } = event
    if (type === 'pointerdown') held.add('p' + event.pointerId)
    if (type === 'keydown') held.add(event.code)
    if (type === 'pointerup' || type === 'pointercancel') held.delete('p' + event.pointerId)
    if (type === 'keyup') held.delete(event.code)
    if (type === 'pointermove') {
      // Chromium also reports a pointer that lies still, when the page below it changes
      const place = event.screenX + ',' + event.screenY
      const isMoved = last !== null && last !== place
      last = place
      if (!isMoved) return
    }
    if (saver.isAwake) { if (!type.endsWith('move')) removeSoon() }
    else if (['pointerdown', 'pointermove', 'wheel', 'keydown'].includes(type)) saver.wake()
  }

  saver = window.__avk_screensaver = {
    dialog,
    isAwake: false,
    report () {
      // A message box or full-screen part that the page opened meanwhile would be above it
      if (!saver.isAwake && document.elementFromPoint(innerWidth / 2, innerHeight / 2) !== host && document.elementFromPoint(innerWidth / 2, innerHeight / 2) !== dialog) {
        dialog.close()
        dialog.showModal()
      }
      return JSON.stringify({ isAwake: saver.isAwake, ...keys })
    },
    async set (kind, key, type, data) {
      keys[kind] = key
      if (kind === 'background') {
        if (data) draw(spare, await toBitmap(type, data), Math.round(innerWidth * devicePixelRatio), Math.round(innerHeight * devicePixelRatio))
        style(spare, { opacity: data ? '1' : '0' })
        style(shown, { opacity: '0' })
        ;[shown, spare] = [spare, shown]
        style(clock, { 'text-shadow': data ? '0 0 .15em rgba(0,0,0,.8)' : 'none' })
        return
      }
      const isDrawing = type === 'image/svg+xml'
      const next = isDrawing ? toDrawing(data) : document.createElement('canvas')
      style(next, { display: data ? 'block' : 'none', 'margin-top': '1.2vw', 'max-width': clock.offsetWidth + 'px', 'max-height': '30vh', 'object-fit': 'contain' })
      if (isDrawing) style(next, { width: clock.offsetWidth + 'px', height: 'auto' })
      else if (data) {
        const bitmap = await toBitmap(type, data)
        draw(next, bitmap, bitmap.width, bitmap.height)
      }
      logo.replaceWith(next)
      logo = next
      move()
    },
    /** The page is visible at once. It gets no input until the touch that did this is over. */
    wake (isNow) {
      if (isNow) return saver.remove()
      if (saver.isAwake) return
      saver.isAwake = true
      timers.forEach(clearInterval)
      style(dialog, { opacity: '0', cursor: 'auto' })
      removeSoon()
    },
    remove () {
      saver.isAwake = true
      timers.forEach(clearInterval)
      clearTimeout(wakeTimer)
      for (const type of SWALLOWED) window.removeEventListener(type, onInput, true)
      if (dialog.open) dialog.close()
      dialog.remove()
    }
  }
  for (const type of SWALLOWED) window.addEventListener(type, onInput, { capture: true, passive: false })
  dialog.addEventListener('cancel', event => event.preventDefault())
  root.append(dialog)
  dialog.showModal()   // above everything
  updateClock()
  move()
  return saver.report()
})"""


def read_drawing(element):
    """[tag, attributes, children] of an SVG file"""
    return [element.tag.split('}')[-1], {k: v for k, v in element.attrib.items() if '}' not in k},
            [read_drawing(child) for child in element]]


def read_picture(path):
    """(type, base64), or None. A drawing comes as its elements."""
    if path == STANDARD_LOGO:
        return 'image/svg+xml', read_drawing(ElementTree.parse(path).getroot())
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return None
    kind = nodeapps.picture_type(data)
    return (kind, base64.b64encode(data).decode()) if kind else None


def screensaver_logo():
    """Its file, or '' for none"""
    try:
        return nodeapps.SCREENSAVER_LOGO if os.path.getsize(nodeapps.SCREENSAVER_LOGO) else ''
    except OSError:
        return STANDARD_LOGO


def screensaver_background():
    """The file whose turn it is, or ''"""
    names = nodeapps.screensaver_backgrounds()
    seconds = max(state['config'].get('screensaver_interval') or 60, 5)
    return os.path.join(nodeapps.SCREENSAVER_DIR, names[int(time.time() // seconds) % len(names)]) if names else ''


def screensaver_url():
    query = {'logo': screensaver_logo(), 'interval': state['config'].get('screensaver_interval') or 60,
             'background': [os.path.join(nodeapps.SCREENSAVER_DIR, name) for name in nodeapps.screensaver_backgrounds()]}
    return f"file://{SCREENSAVER_PAGE}?{urlencode(query, doseq=True)}"


def lay_screensaver(is_fresh=False):
    """Over the page shown now and every later one, until wake_screensaver(). Also brings back what is missing, such as
    after a reload. Returns its state, or None when this page cannot have it."""
    with state['browser_lock']:
        script = f"window.__avk_show={SCREENSAVER_SCRIPT};__avk_show"
        if not state['screensaver_script_id']:
            r = tab_call('Page.addScriptToEvaluateOnNewDocument', source=script + '()')
            state['screensaver_script_id'] = (r or {}).get('identifier')
        r = tab_call('Runtime.evaluate', returnByValue=True, expression=f"{script}({json.dumps(is_fresh)})")
        try:
            shown = json.loads((r or {}).get('result', {}).get('value') or 'null')
        except (TypeError, ValueError):
            return None
        if not shown or shown['isAwake']:
            return shown
        for kind, path in (('logo', screensaver_logo()), ('background', screensaver_background())):
            key = f'{path}:{os.path.getmtime(path)}' if path and os.path.exists(path) else ''
            if shown[kind] != key:
                picture = (read_picture(path) if key else None) or ('', '')
                tab_call('Runtime.evaluate', expression=f"__avk_screensaver.set({', '.join(map(json.dumps, (kind, key, *picture)))})")
        return shown


def lift_screensaver(is_now=False):
    """is_now: for another page. Otherwise the page gets no input until the finger is up again."""
    with state['browser_lock']:
        if state['screensaver_script_id']:
            tab_call('Page.removeScriptToEvaluateOnNewDocument', identifier=state['screensaver_script_id'])
            state['screensaver_script_id'] = None
        return tab_command('Runtime.evaluate', expression=f"window.__avk_screensaver&&__avk_screensaver.wake({json.dumps(is_now)})")


def activate_screensaver():
    """Protects the screen from burn-in while nobody is there"""
    with state['browser_lock']:
        if state['screensaver_active'] or state['config'].get('test_mode') or is_black():
            return
        # A stream takes the place of the screensaver. So a page that is opened remotely after it stays, as after the screensaver
        if is_stream(state['wanted_url']) or is_stream(home_url()):
            if is_stream(state['wanted_url']) or goto_url(home_url()):
                state['screensaver_active'] = True
                state['screensaver_since'] = time.monotonic()
                state['screensaver_at'] = None
            return
        if browser_engine() == 'wpe':
            if not state['screensaver_at']:
                if goto_url(home_url()):
                    state['screensaver_at'] = time.monotonic() + WPE_PAGE_SECONDS
                return
            if time.monotonic() < state['screensaver_at'] or not goto_url(screensaver_url()):
                return
        elif lay_screensaver(is_fresh=True):
            state['on_screensaver'] = state['screensaver_overlay'] = True
            goto_url(home_url(), below_screensaver=True)
        elif not goto_url(screensaver_url()):
            return
        state['screensaver_active'] = True
        state['screensaver_since'] = time.monotonic()
        state['screensaver_at'] = None
        logger.info("Screensaver activated")


def deactivate_screensaver():
    """Back to the start page after input"""
    with state['browser_lock']:
        if not state['screensaver_active']:
            return
        # stays active when this fails, so that it is tried again
        if state['screensaver_overlay']:
            if not lift_screensaver():
                return
            state['on_screensaver'] = state['screensaver_overlay'] = False
            schedule_auto_reset()
        elif state['on_screensaver'] and browser_engine() == 'wpe' and cogctl('previous'):
            state['on_screensaver'] = False   # WPE has kept the start page, so it is there at once
            state['wanted_url'] = home_url()
            schedule_auto_reset()
        elif state['on_screensaver'] and not goto_url(home_url()):   # a page that was opened remotely meanwhile stays
            return
        state['screensaver_active'] = False
        state['woken_at'] = time.monotonic()
        logger.info("Screensaver deactivated")


def watch_screensaver():
    """One look at the input; returns the seconds until the next"""
    is_input = input_activity.is_new.is_set()
    input_activity.is_new.clear()
    if is_input and state['screensaver_active'] and has_x_idle():
        time.sleep(0.05)   # the X server hears of it a moment later
    if not state['config'].get('screensaver_enabled', True) or is_black():
        deactivate_screensaver()   # switched off while it was on the screen
        state['screensaver_at'] = None
        return 2
    timeout = state['config'].get('screensaver_timeout', 120)
    idle = get_idle_seconds()
    if idle is None or not browser_ready():
        return 5
    if not state['screensaver_active']:
        idle = min(idle, time.monotonic() - state['woken_at'])
        if idle >= timeout:
            activate_screensaver()
            return 0.2 if state['screensaver_active'] else 1
        state['screensaver_at'] = None
        return min(max(timeout - idle, 0.5), 5)
    # Chromium itself sets the idle time of X back, such as when a video of the page starts
    if idle < timeout and (not input_activity.fds or input_activity.last > state['screensaver_since']):
        deactivate_screensaver()
    elif state['screensaver_overlay'] and (lay_screensaver() or {}).get('isAwake'):
        deactivate_screensaver()
    return 1


def end_screensaver():
    """A command shows a page: the screensaver goes. screensaver_active stays, so the page stays until somebody
    has been there. After the black page the idle time starts anew."""
    with state['browser_lock']:
        if state['screensaver_overlay']:
            lift_screensaver(is_now=True)
        state['screensaver_overlay'] = state['on_screensaver'] = False
        state['screensaver_at'] = None
        if is_black():
            state['screensaver_active'] = False
            state['woken_at'] = time.monotonic()


def init_screensaver_thread():
    """Always there, because the screensaver can be switched on without a restart"""
    input_activity.start()

    def loop():
        while state['running']:
            pause = 5
            try:
                pause = watch_screensaver()
            except Exception as e:
                logger.error(f"Screensaver monitor error: {e}")
            if state['screensaver_active']:
                input_activity.is_new.wait(pause)
            else:
                time.sleep(pause)

    threading.Thread(target=loop, daemon=True).start()
    logger.info(f"Screensaver monitor: timeout={state['config'].get('screensaver_timeout', 120)}s")


# ── Reload at set times ───────────────────────────────────────────────────────

def schedule_is_due(entry, now):
    """Whether an entry of reload_schedules is for this minute: { enabled, time: 'HH:MM', type: daily or weekly,
    days: 0 = Sunday to 6 }"""
    if not isinstance(entry, dict) or not entry.get('enabled'):
        return False
    hour, _, minute = str(entry.get('time') or '').partition(':')
    if not (hour.isdigit() and minute.isdigit()) or (int(hour), int(minute)) != (now.tm_hour, now.tm_min):
        return False
    return entry.get('type') != 'weekly' or (now.tm_wday + 1) % 7 in (entry.get('days') or [])


def read_schedules():
    """From the file, because the WebAdmin changes them without a restart, like the name and the watchdog"""
    try:
        with open(config_path()) as f:
            saved = yaml.safe_load(f) or {}
        state['config'].update(reload_schedules=saved.get('reload_schedules') or [], mdns_name=saved.get('mdns_name'),
                               watchdog=saved.get('watchdog', True))
    except (OSError, yaml.YAMLError, AttributeError) as e:
        logger.error(f"Schedule: {e}")
    return state['config'].get('reload_schedules') or []


def init_scheduler_thread():
    def loop():
        last = None
        while state['running']:
            time.sleep(max(60 - time.time() % 60, 0.1))
            minute = int(time.time() // 60)
            if minute == last:
                continue  # the clock was set back, or this was a little early
            last = minute
            try:
                # not localtime() without a value: its clock can still be in the minute before
                due = [entry for entry in read_schedules() if schedule_is_due(entry, time.localtime(minute * 60))]
                if due and not is_black() and (state['screensaver_overlay'] or not state['on_screensaver']):
                    logger.info(f"Reload, scheduled for {due[0].get('time')}")
                    refresh_page()
            except Exception as e:
                logger.error(f"Schedule: {e}")

    threading.Thread(target=loop, daemon=True).start()


# ── Commands ──────────────────────────────────────────────────────────────────

def show_app(name):
    """Shows an uploaded app by its name"""
    before = state['commands']
    try:
        url = nodeapps.url(str(name or ''))
    except (nodeapps.AppError, OSError) as e:
        logger.warning(f"Show app: {e}")
        return
    if before == state['commands']:   # asking for the address takes a moment
        show_page(url)


def show_page(url):
    """Opens the page, and the browser first if it is closed"""
    with state['browser_lock']:
        number = next_command()
        end_screensaver()
        state['stopped'] = False
    if state['chrome_process']:
        show_wanted(url, number)
    else:
        launch_chrome(url, number)


def stop_page():
    """Black until the next command that shows a page. The browser keeps running."""
    with state['browser_lock']:
        number = next_command()
        state['stopped'] = True
        if state['reset_timer']:
            state['reset_timer'].cancel()
            state['reset_timer'] = None
        end_screensaver()
        state['screensaver_active'] = False
        sent = not state['chrome_process'] or goto_url('about:blank', number=number)
        state['wanted_url'], state['wait'], state['app'] = 'about:blank', None, None
        state['on_test_picture'] = state['page_pending'] = False
        state['unsent'] = not sent   # such as while the browser starts


def reload_command():
    if not state['chrome_process']:
        launch_chrome()   # black again after "stop"
    elif not state['stopped']:
        end_screensaver()
        refresh_page()


def run_as_root(*command):
    """One of the commands that the sudo rule of setup-avakiosc.sh allows. Does not wait for it."""
    def run():
        try:
            r = subprocess.run(['sudo', '-n', *command], capture_output=True, text=True, timeout=60)
            if r.returncode and state['running']:   # a restart also ends the command that asked for it
                logger.error(f"{command[0]}: {(r.stderr or r.stdout).strip()}")
        except (OSError, subprocess.SubprocessError) as e:
            logger.error(f"{command[0]}: {e}")
    threading.Thread(target=run, daemon=True).start()


def restart_everything():
    """The apps that start with AVAkiOSC too, as with the desktop app, where they are part of the program"""
    try:
        nodeapps.restart_autostart(bool(state['config'].get('node_apps_enabled')))
    except (nodeapps.AppError, OSError) as e:
        logger.error(f"Restart the apps: {e}")
    run_as_root('systemctl', 'restart', 'avakiosc.service')


def seconds_of(value):
    """Whole seconds of set_reset_time, or None. An OSC controller may send them as a float."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    return int(value) if re.fullmatch(r'\d{1,9}', str(value), re.ASCII) else None


def dispatch_command(cmd_name, cmd_params):
    """Dispatch command to appropriate handler"""
    logger.info(f"Cmd: {cmd_name} {cmd_params}")
    url = cmd_params.get('url')
    if cmd_name in ('start', 'goto', 'restart') and url not in (None, ''):
        try:
            url = nodeapps.check_url(url)
        except nodeapps.AppError as e:
            logger.warning(f"{cmd_name}: {e}")
            return
    
    if cmd_name in ('start', 'goto'):
        show_page(url or home_url())
    elif cmd_name == 'home':
        show_page(home_url())
    elif cmd_name == 'app':
        show_app(cmd_params.get('name'))
    elif cmd_name == 'test_mode':
        set_test_mode(cmd_params.get('value'))
    elif cmd_name == 'restart_app':
        threading.Thread(target=restart_everything, daemon=True).start()
    elif cmd_name == 'sync_ntp':
        run_as_root('/usr/local/sbin/avakiosc-ntp', 'sync')
    elif cmd_name == 'stop':
        stop_page()
    elif cmd_name == 'restart':
        with state['browser_lock']:
            number = next_command()
            # the test picture comes again: the address stays that of the page that was under it or shown since
            if state['config'].get('test_mode') and not url and not state['on_test_picture'] and not state['on_screensaver']:
                state['before_test'] = state['wanted_url']
            end_screensaver()
            state['stopped'] = False
        terminate_chrome()
        time.sleep(1)
        launch_chrome(url or None, number)
    elif cmd_name == 'reload':
        reload_command()
    elif cmd_name == 'clear':
        purge_browser_data()
    elif cmd_name == 'status':
        logger.info(f"Status: {query_status()}")
    elif cmd_name == 'always_on_top':
        save_setting('always_on_top', nodeapps.is_on(cmd_params.get('value')))
    elif cmd_name == 'hardware_video':
        set_hardware_video(nodeapps.is_on(cmd_params.get('value')))
    elif cmd_name in ('hide_cursor', 'disable_touch', 'disable_keyboard'):
        set_input_option(cmd_name, cmd_params.get('value'))
    elif cmd_name == 'launch_at_login':
        if not nodeapps.is_on(cmd_params.get('value')):
            logger.warning("launch_at_login: This device always starts AVAkiOSC")
    elif cmd_name in ('watchdog', 'quit_app'):
        logger.warning(f"{cmd_name} is refused from OSC and UDP: use the WebAdmin")
    elif cmd_name == 'set_reset_time':
        seconds = seconds_of(cmd_params.get('seconds'))
        if seconds is None:
            logger.warning(f"set_reset_time needs a number of seconds, not {cmd_params.get('seconds')!r}")
        else:
            save_setting('reset_time', seconds)
            schedule_auto_reset()
    else:
        logger.warning(f"Unknown command: {cmd_name}")
    publish_state()


def reload_config():
    """Reads the file again after the WebAdmin has saved it, and applies what differs. Never opens another page."""
    try:
        config = nodeapps.load_config(config_path())
    except (OSError, ValueError, yaml.YAMLError) as e:
        logger.error(f"Reload config, keeping the present settings: {e}")
        return
    old = state['config']
    changed = {key for key in {*old, *config} if old.get(key) != config.get(key)}
    if 'hardware_video' in changed:
        set_hardware_video(bool(config.get('hardware_video', True)))
    state['config'] = config
    logger.info(f"Reloaded config, changed: {', '.join(sorted(map(str, changed))) or 'nothing'}")
    if changed & {'reset_time', 'test_mode'}:
        schedule_auto_reset()
    if changed & {'screensaver_enabled', 'screensaver_timeout'}:
        state['woken_at'] = time.monotonic()
    state['input_error'] = False
    apply_input_blocks()
    if 'hide_cursor' in changed:
        with state['browser_lock']:
            if state['chrome_tab']:
                try:
                    apply_cursor(state['chrome_tab'])
                except Exception as e:
                    logger.error(f"Mouse pointer: {e}")
    if 'screen_rotation' in changed and on_wayland():
        apply_wayland_rotation()
    publish_state()


def on_reload_config(client, *unused):
    """Only from this device. The WebAdmin sends from osc_bind when that is one address of it."""
    ip = client[0]
    if not (ip.startswith('127.') or ip == '::1' or ip == state['config'].get('osc_bind')):
        logger.warning(f"reload_config is only for this device: {ip}")
        return
    reload_config()


def keep_trying(name, listen):
    """The port can be in use, or its address not there yet. The screen must not wait for that."""
    def loop(error):
        while state['running']:
            time.sleep(10)
            try:
                return listen()
            except OSError as e:
                if str(e) != error:
                    logger.error(f"{name}: {e}")
                    error = str(e)
    try:
        listen()
    except OSError as e:
        logger.error(f"{name}: {e}, trying until it works")
        threading.Thread(target=loop, args=(str(e),), daemon=True).start()


class KioskOSCServer(BlockingOSCUDPServer):
    """OSC server that only takes commands from allowed_ips and from this device (the WebAdmin). One after the
    other, because a flood of them would otherwise need a thread for each."""

    max_packet_size = 65535

    def verify_request(self, request, client_address):
        ip = client_address[0]
        if ip != state['config'].get('osc_bind') and not validate_client_ip(ip):
            logger.warning(f"Blocked: {ip}")
            return False
        return super().verify_request(request, client_address)


SWITCHES = ('hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode', 'always_on_top', 'hardware_video', 'launch_at_login',
            'watchdog')


def init_osc_protocol():
    """Initialize OSC protocol server"""
    disp = Dispatcher()
    def command(address, *args):
        name = address.lstrip('/')
        value = args[0] if args else None   # more arguments are ignored
        key = {'start': 'url', 'goto': 'url', 'restart': 'url', 'set_reset_time': 'seconds', 'app': 'name'}.get(name)
        if name in SWITCHES:
            key = 'value'
        dispatch_command(name, {key: value} if key else {})

    for name in ('start', 'stop', 'restart', 'reload', 'goto', 'set_reset_time', 'app', 'home', 'restart_app', 'sync_ntp',
                 'clear', 'status', 'quit_app', *SWITCHES):
        disp.map(f"/{name}", command)
    disp.map("/reload_config", lambda client, address, *args: on_reload_config(client), needs_reply_address=True)
    disp.set_default_handler(lambda address, *args: logger.warning(f"Unknown command: {address}"))
    
    state['osc_server'] = KioskOSCServer(
        (state['config'].get('osc_bind', '0.0.0.0'), state['config'].get('osc_port', 9000)),
        disp
    )
    threading.Thread(target=state['osc_server'].serve_forever, daemon=True).start()
    logger.info(f"OSC server: {state['config'].get('osc_bind')}:{state['config'].get('osc_port')}")


def init_udp_protocol():
    """Initialize UDP plaintext server"""
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        server.bind((state['config'].get('udp_text_bind', '0.0.0.0'), state['config'].get('udp_text_port', 9100)))
    except OSError:
        server.close()
        raise
    state['udp_socket'] = server
    
    def udp_receiver_loop():
        while state['running']:
            try:
                packet, sender = state['udp_socket'].recvfrom(65535)
                sender_ip = sender[0]
                
                if not validate_client_ip(sender_ip):
                    logger.warning(f"Blocked: {sender_ip}")
                    continue
                
                message = packet.decode('utf-8').strip()
                tokens = message.split()
                if not tokens:
                    continue
                
                verb = tokens[0]
                arguments = tokens[1:]
                
                if state['config'].get('hmac_secret'):
                    signature = arguments.pop() if arguments else ''
                    if not validate_hmac_auth(' '.join([verb, *arguments]), signature):
                        logger.warning(f"HMAC fail: {sender_ip}")
                        continue
                
                params = {}
                if verb in ['start', 'restart', 'goto']:
                    params['url'] = arguments[0] if arguments else None
                elif verb == 'set_reset_time':
                    params['seconds'] = arguments[0] if arguments else None
                elif verb == 'app':
                    params['name'] = arguments[0] if arguments else ''
                elif verb in SWITCHES and arguments:
                    params['value'] = arguments[0]
                
                dispatch_command(verb, params)
            except Exception as e:
                if state['running']:
                    logger.error(f"UDP error: {e}")
    
    threading.Thread(target=udp_receiver_loop, daemon=True).start()
    logger.info(f"UDP server: {state['config'].get('udp_text_bind')}:{state['config'].get('udp_text_port')}")


def handle_signal(signum, frame):
    """Handle termination signal"""
    logger.info(f"Signal: {signum}")
    state['running'] = False


def main():
    """Main entry point"""
    read_yaml_config(config_path())
    init_watchdog_thread()
    
    apply_input_blocks()
    keep_trying('OSC', init_osc_protocol)
    keep_trying('UDP', init_udp_protocol)
    init_screensaver_thread()
    init_browser_monitor_thread()
    init_monitor_thread()
    init_scheduler_thread()
    init_page_thread()
    
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    
    if state['config'].get('autostart', True):
        launch_chrome()
    
    logger.info("Service active")
    
    try:
        while state['running']:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    
    logger.info("Shutdown")
    terminate_chrome()
    with publish_lock:
        try:
            os.remove(state_file())
        except OSError:
            pass
    if state['osc_server']:
        state['osc_server'].shutdown()
    if state['udp_socket']:
        state['udp_socket'].close()
    logger.info("Exit")


if __name__ == '__main__':
    main()
