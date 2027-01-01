#!/usr/bin/env python3
"""AVAkiOSC Service - Browser remote control for kiosk systems"""

import os, sys, time, base64, glob, hmac, hashlib, html, json, re, select, shlex, shutil, socket, subprocess, threading, signal, yaml, logging
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from xml.etree import ElementTree
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlparse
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
    'screensaver_at': None,       # WPE: when it follows the start page, which loads first
    'cursor_script_id': None,
    'player_address': None,       # WPE: of the player, once a stream was shown
    'wanted_url': None,           # the page asked for last: loaded again when it could not be reached
    'on_test_picture': False,     # the test picture is the page shown (a remote goto can leave it)
    'test_picture': None,         # its address, which has the name and the IP addresses in it
    'before_test': None,          # the page that comes back after it
    'on_screensaver': False,      # the screensaver is the page shown (a remote goto can leave it)
    'alive': time.monotonic(),    # the last time the browser monitor, or a start of the browser, got on
    'page_hangs': 0,              # so many times in a row the page did not answer
    'was_connected': False,       # this browser has already answered through DevTools
    'gpu_process': None,          # (browser, its graphics process), to notice when that one crashed
    'gpu_restart': float('-inf'), # the last start of the browser because of it
    'hardware_video': None,       # (version, start) of a browser that was started with the video decoder of the device
    'video_crashes': [],          # when it crashed with that
    'cache_check': 0,
    'memory_restart': float('-inf'),
    'browser_lock': threading.RLock(),   # launch / terminate / crash restart, one at a time
}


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


def read_yaml_config(path):
    """Read configuration from YAML file"""
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
        if not isinstance(config, dict):
            raise ValueError('empty or not a list of settings')
        state['config'] = config
        logger.info(f"Loaded config: {path}")
    except Exception as e:
        state['config'] = dict(DEFAULT_CONFIG)
        logger.warning(f"Using defaults, {path}: {e}")


def config_path():
    return os.environ.get('AVAKIOSC_CONFIG', '/etc/avakiosc/config.yaml')


def save_setting(name, value):
    """Keeps a setting that came as a command, also after a restart. The WebAdmin saves its own first."""
    state['config'][name] = value
    try:
        nodeapps.change_config(config_path(), {name: value}, DEFAULT_CONFIG)
    except (OSError, yaml.YAMLError) as e:
        logger.error(f"Save {name}: {e}")


def is_on(value):
    """The value of a switch, from OSC, UDP or HTTP"""
    return str(value).strip().lower() in ('1', 'true', 'on', 'yes', '1.0')


# ── Watchdog ──────────────────────────────────────────────────────────────────

HANG_SECONDS = 90   # together with WatchdogSec= of the unit two minutes
PAGE_HANGS = 6      # checks in a row, each of which waits 5 s for an answer and comes 5 s after the last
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
    whitelist = state['config'].get('allowed_ips', [])
    return not whitelist or ip in whitelist


def validate_hmac_auth(message, signature):
    """Verify HMAC signature"""
    secret = state['config'].get('hmac_secret', '')
    if not secret:
        return True
    computed = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed.encode(), signature.encode())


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
    return nodeapps.home_url(state['config'])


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
        logger.error("The player for streams is missing. Update AVAkiOSC once more: setup-avakiosc.sh --update")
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
    try:
        return subprocess.check_output(['hostname', '-I'], text=True, timeout=2).split()
    except (OSError, subprocess.SubprocessError):
        return []


def test_picture_url():
    """A page with the name and the IP addresses of this kiosk. It needs neither a file nor a server."""
    rows = ''.join(f'<p>{html.escape(ip)}</p>' for ip in ip_addresses()) or '<p>No network</p>'
    page = (
        '<!DOCTYPE html><meta charset="utf-8"><title>Test picture</title><style>'
        '*{margin:0;box-sizing:border-box}'
        'body{height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1vh;'
        'background:#000;color:#fff;font-family:sans-serif;text-align:center;border:4px solid #fbbf24;overflow:hidden}'
        'h1{font-size:10vw;line-height:1.1;word-break:break-all;padding:0 4vw}'
        'p{font:3vw monospace;color:#9ca3af}time{position:fixed;bottom:4vh;font:4vw monospace;color:#34d399}'
        '</style>'
        f'<h1>{html.escape(state["config"].get("mdns_name") or socket.gethostname())}</h1>{rows}<time></time>'
        '<script>setInterval(()=>{document.querySelector("time").textContent=new Date().toTimeString().slice(0,8)},500)</script>'
    )
    return 'data:text/html;charset=utf-8,' + quote(page)


def start_page():
    """What the browser opens when it starts: the test picture as long as it is on"""
    if state['config'].get('test_mode'):
        state['test_picture'] = test_picture_url()
        return state['test_picture']
    return home_url()


def set_test_mode(value):
    was_on = bool(state['config'].get('test_mode'))
    save_setting('test_mode', is_on(value))
    if state['config']['test_mode']:
        state['screensaver_active'] = False
        if not was_on or not state['on_test_picture']:
            state['before_test'] = None if state['on_screensaver'] or state['on_test_picture'] else state['wanted_url']
        goto_url(start_page())
    elif state['on_test_picture']:
        goto_url(state['before_test'] or home_url())
    schedule_auto_reset()


def refresh_test_picture():
    """The network can come up, or the address change, while the picture is shown"""
    if state['on_test_picture'] and test_picture_url() != state['test_picture']:
        goto_url(start_page())


def short(text):
    """For the log: the test picture is a whole page in one address, and the player has the one of the stream in its own"""
    if str(text).startswith((f'file://{quote(PLAYER_PAGE)}?', f"{state['player_address']}?")):
        return unquote(text.split('?', 1)[1])
    return 'test picture' if str(text).startswith('data:') else text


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
        return 'video-decoder.so is missing: run setup-avakiosc.sh --update once more'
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


def launch_chrome(target_url=None):
    """Launch the browser process (Chromium or WPE, see browser_engine)"""
    with state['browser_lock']:
        state['browser_wanted'] = True
        _launch_browser(target_url)


def _launch_browser(target_url=None):
    if state['chrome_process']:
        logger.warning("Browser already running")
        return
    state['screensaver_active'] = state['on_screensaver'] = state['screensaver_overlay'] = state['page_pending'] = False
    
    url = target_url or start_page()
    if url and url.lstrip().startswith('-'):
        # would be read as a browser option (Chromium has options that run programs)
        logger.error(f"Refusing URL that looks like a command-line option: {url}")
        url = target_url = start_page()
    deadline = time.monotonic() + state['config'].get('local_url_wait', 60)
    while not wait_for_local_url(page_of(url), min(5, deadline - time.monotonic())):
        if not state['running'] or time.monotonic() >= deadline:
            logger.warning(f"{url} has no page yet, opening anyway")
            state['page_pending'] = True
            break
        if not target_url:
            url = start_page()  # an app that ignores its PORT is only found once it listens
    state['on_test_picture'] = url == state['test_picture']
    state['wanted_url'] = url
    if browser_engine() == 'wpe':
        state['page_pending'] = state['page_pending'] or not can_connect(page_of(url))
        launch_wpe(page_of(url))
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
    cmd = [part.replace(url_token, page_of(url) or '') for part in shlex.split(template)]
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
    return ("(()=>{let s=window.__avk_cursor;if(!s){s=window.__avk_cursor=new CSSStyleSheet();"
            "document.adoptedStyleSheets=[...document.adoptedStyleSheets,s]}"
            f"s.replaceSync('{css}')}})()")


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
    state['page_hangs'] = PAGE_HANGS   # the browser monitor starts the browser again


def prepare_tab(tab):
    state['cursor_script_id'] = state['screensaver_script_id'] = None   # belong to the connection before
    tab.set_listener('Inspector.targetCrashed', lambda **event: on_page_crash())
    if state['config'].get('suppress_dialogs', True):
        tab.set_listener('Page.javascriptDialogOpening', lambda **event: close_dialog(tab, event.get('type')))
        tab.set_listener('Target.targetCreated', lambda **event: close_extra_window(tab, event.get('targetInfo', {})))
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
        for retry in (False, True):
            try:
                if retry or not state['chrome_tab']:
                    _connect_devtools()
                return state['chrome_tab'].call_method(method, _timeout=5, **params) or {}
            except Exception as e:
                error = e
        _close_tab()   # the browser monitor connects again
        logger.error(f"{method}: {error}")
        return None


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
                if state['hardware_video'] and time.monotonic() - state['hardware_video'][1] < VIDEO_START_TIME:
                    video_crashed()
                _terminate_browser()
            _launch_browser()
        elif browser_engine() != 'wpe' and not state['chrome_tab']:
            _connect_devtools()
            logger.info("Chrome connected")
            schedule_auto_reset()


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


# A page with which the server reports an error, such as while it starts again, counts as one of the browser
PAGE_STATE = "(performance.getEntriesByType('navigation')[0]||{}).responseStatus>=500?'chrome-error:':location.protocol"
BLACK_PAGE = "document.documentElement.replaceChildren(...document.querySelectorAll('#avk-screensaver'));document.documentElement.style.background='#000'"


def has_server_error(url):
    if not url.startswith('http'):
        return False
    try:
        with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'text/html,*/*;q=0.8'}), timeout=5):
            return False
    except HTTPError as e:
        return e.code >= 500
    except (OSError, HTTPException, ValueError):
        return False   # the browser may do better


def recover_error_page():
    """Chromium stays on its "This site can't be reached" page for good: show black instead, and
    load the page again as soon as its server answers"""
    with state['browser_lock']:
        tab, url = state['chrome_tab'], state['wanted_url']
        if not tab or not url:
            return
        r = tab.call_method('Runtime.evaluate', _timeout=5, expression=PAGE_STATE, returnByValue=True)
        if r.get('result', {}).get('value') != 'chrome-error:' and not state['page_pending']:
            state['page_error'] = False
            return
        tab.call_method('Runtime.evaluate', _timeout=5, expression=BLACK_PAGE)
        if not state['page_error']:
            logger.warning(f"{url} cannot be reached, trying until it works")
            state['page_error'] = True
    # Node-RED accepts connections before it has its pages, and "Cannot GET" would stay
    page = page_of(url)
    if can_connect(page) and wait_for_local_url(page, 1) and not has_server_error(page):
        with state['browser_lock']:
            if state['chrome_tab'] is tab and state['wanted_url'] == url:
                state['page_pending'] = False
                tab.call_method('Page.navigate', _timeout=5, url=page)


def recover_wpe_page():
    """WPE cannot say whether it shows an error page. It does when the server could not be reached."""
    url = state['wanted_url']
    page = page_of(url)
    if state['page_pending'] and browser_ready() and can_connect(page) and wait_for_local_url(page, 1):
        with state['browser_lock']:
            if state['wanted_url'] == url and cogctl('open', page):
                logger.info(f"{short(url)} can be reached now")
                state['page_pending'] = False


def restart_browser():
    """With the page that it shows now"""
    url = None if state['on_test_picture'] or state['on_screensaver'] else state['wanted_url']
    _terminate_browser()
    _launch_browser(url)


def restart_hung_page():
    """A page that hangs answers nothing any more, and one that crashed never comes back by itself"""
    with state['browser_lock']:
        if not state['was_connected'] or not state['config'].get('watchdog', True):
            state['page_hangs'] = 0
            return
        if state['page_hangs'] < PAGE_HANGS:
            try:
                if not state['chrome_tab']:   # and check_browser() cannot connect to it again
                    raise RuntimeError('no connection')
                state['chrome_tab'].call_method('Runtime.evaluate', _timeout=5, expression='1')
                state['page_hangs'] = 0
            except Exception:
                state['page_hangs'] += 1
        if state['page_hangs'] < PAGE_HANGS:
            return
        state['page_hangs'] = 0
        logger.warning("The page does not respond, starting the browser again")
        restart_browser()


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
                    recover_error_page()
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
    state['was_connected'] = False
    
    if state['chrome_process']:
        try:
            state['chrome_process'].terminate()
            state['chrome_process'].wait(timeout=5)
        except:
            state['chrome_process'].kill()
        state['chrome_process'] = None
    
    logger.info("Browser terminated")


def goto_url(url, below_screensaver=False):
    """Navigate to URL; True on success"""
    if state['screensaver_overlay'] and not below_screensaver:
        lift_screensaver(is_now=True)
        state['screensaver_overlay'] = False
    if browser_engine() == 'wpe':
        ok = browser_ready() and cogctl('open', page_of(url))
    else:
        ok = tab_command("Page.navigate", url=page_of(url))
    if ok:
        state['on_screensaver'] = below_screensaver or url.startswith(f'file://{SCREENSAVER_PAGE}')
        state['on_test_picture'] = url == state['test_picture']
        state['wanted_url'] = url
        state['page_pending'] = browser_engine() == 'wpe' and not can_connect(page_of(url))
        logger.info(f"Navigated: {short(url)}")
        schedule_auto_reset()
    return ok


def refresh_page():
    """Reload current page"""
    if browser_engine() == 'wpe':
        ok = browser_ready() and cogctl('reload')
    else:
        ok = tab_command("Page.reload")
    if ok:
        logger.info("Reloaded")
        schedule_auto_reset()


def purge_browser_data():
    """Clear cache and cookies"""
    if browser_engine() == 'wpe':
        # cogctl has no clear-data command: restart cog with empty cache/data directories
        terminate_chrome()
        for d in WPE_DATA_DIRS:
            shutil.rmtree(os.path.expanduser(d), ignore_errors=True)
        logger.info("Data cleared")
        launch_chrome()
        return
    if tab_command("Network.clearBrowserCache") and tab_command("Network.clearBrowserCookies"):
        logger.info("Data cleared")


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
    if state['config'].get('test_mode'):
        return  # the picture stays until it is switched off
    
    interval = state['config'].get('reset_time', 0)
    if isinstance(interval, (int, float)) and interval > 0:
        def execute_reset():
            if state['on_screensaver']:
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
    save_setting(name, is_on(value))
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
        if state['screensaver_active'] or state['config'].get('test_mode'):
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


def init_screensaver_thread():
    if not state['config'].get('screensaver_enabled', True):
        return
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
                if due and (state['screensaver_overlay'] or not state['on_screensaver']):
                    logger.info(f"Reload, scheduled for {due[0].get('time')}")
                    refresh_page()
            except Exception as e:
                logger.error(f"Schedule: {e}")

    threading.Thread(target=loop, daemon=True).start()


# ── Commands ──────────────────────────────────────────────────────────────────

def show_app(name):
    """Shows an uploaded app by its name"""
    try:
        url = nodeapps.url(str(name or ''))
    except (nodeapps.AppError, OSError) as e:
        logger.warning(f"Show app: {e}")
        return
    show_page(url)


def show_page(url):
    """Opens the page, and the browser first if it is closed"""
    if state['chrome_process']:
        goto_url(url)
    else:
        launch_chrome(url)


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


def dispatch_command(cmd_name, cmd_params):
    """Dispatch command to appropriate handler"""
    logger.info(f"Cmd: {cmd_name} {cmd_params}")
    
    if cmd_name == 'start':
        if state['chrome_process']:
            goto_url(cmd_params.get('url') or home_url())
        else:
            launch_chrome(cmd_params.get('url'))
    elif cmd_name == 'home':
        show_page(home_url())
    elif cmd_name == 'app':
        show_app(cmd_params.get('name'))
    elif cmd_name == 'test_mode':
        set_test_mode(cmd_params.get('value', 1))
    elif cmd_name == 'restart_app':
        run_as_root('systemctl', 'restart', 'avakiosc.service')
    elif cmd_name == 'sync_ntp':
        run_as_root('/usr/local/sbin/avakiosc-ntp', 'sync')
    elif cmd_name == 'stop':
        terminate_chrome()
    elif cmd_name == 'restart':
        terminate_chrome()
        time.sleep(1)
        launch_chrome(cmd_params.get('url'))
    elif cmd_name == 'reload':
        refresh_page()
    elif cmd_name == 'goto':
        if cmd_params.get('url'):
            goto_url(cmd_params['url'])
    elif cmd_name == 'clear':
        purge_browser_data()
    elif cmd_name == 'status':
        logger.info(f"Status: {query_status()}")
    elif cmd_name == 'always_on_top':
        save_setting('always_on_top', is_on(cmd_params.get('value', 1)))
    elif cmd_name == 'hardware_video':
        set_hardware_video(is_on(cmd_params.get('value', 1)))
    elif cmd_name in ('hide_cursor', 'disable_touch', 'disable_keyboard'):
        set_input_option(cmd_name, cmd_params.get('value', 1))
    elif cmd_name == 'set_reset_time':
        save_setting('reset_time', max(int(cmd_params.get('seconds', 0)), 0))
        schedule_auto_reset()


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

    def verify_request(self, request, client_address):
        ip = client_address[0]
        if ip not in ('127.0.0.1', state['config'].get('osc_bind')) and not validate_client_ip(ip):
            logger.warning(f"Blocked: {ip}")
            return False
        return super().verify_request(request, client_address)


SWITCHES = ('hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode', 'always_on_top', 'hardware_video')


def init_osc_protocol():
    """Initialize OSC protocol server"""
    disp = Dispatcher()
    disp.map("/start", lambda a, *args: dispatch_command('start', {'url': args[0] if args else None}))
    disp.map("/stop", lambda a, *args: dispatch_command('stop', {}))
    disp.map("/restart", lambda a, *args: dispatch_command('restart', {'url': args[0] if args else None}))
    disp.map("/reload", lambda a, *args: dispatch_command('reload', {}))
    disp.map("/goto", lambda a, url: dispatch_command('goto', {'url': url}))
    disp.map("/set_reset_time", lambda a, s: dispatch_command('set_reset_time', {'seconds': s}))
    disp.map("/app", lambda a, name, *args: dispatch_command('app', {'name': name}))
    for name in ('home', 'restart_app', 'sync_ntp'):
        disp.map(f"/{name}", lambda a, *args: dispatch_command(a.lstrip('/'), {}))
    for name in SWITCHES:
        disp.map(f"/{name}", lambda a, value=1, *args: dispatch_command(a.lstrip('/'), {'value': value}))
    disp.map("/clear", lambda a, *args: dispatch_command('clear', {}))
    disp.map("/status", lambda a, *args: dispatch_command('status', {}))
    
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
                packet, sender = state['udp_socket'].recvfrom(4096)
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
                    params['seconds'] = arguments[0] if arguments else 0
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
    if state['osc_server']:
        state['osc_server'].shutdown()
    if state['udp_socket']:
        state['udp_socket'].close()
    logger.info("Exit")


if __name__ == '__main__':
    main()
