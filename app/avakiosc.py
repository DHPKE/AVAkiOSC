#!/usr/bin/env python3
"""AVAkiOSC Service - Browser remote control for kiosk systems"""

import os, sys, time, glob, hmac, hashlib, html, select, shlex, shutil, socket, subprocess, threading, signal, yaml, logging
from http.client import HTTPConnection, HTTPException
from logging.handlers import RotatingFileHandler
from urllib.parse import quote, urlparse
from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import ThreadingOSCUDPServer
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
    'cursor_script_id': None,
    'wanted_url': None,           # the page asked for last: loaded again when it could not be reached
    'on_test_picture': False,     # the test picture is the page shown (a remote goto can leave it)
    'test_picture': None,         # its address, which has the name and the IP addresses in it
    'before_test': None,          # the page that comes back after it
    'on_screensaver': False,      # the screensaver is the page shown (a remote goto can leave it)
    'alive': time.monotonic(),    # the last time the browser monitor, or a start of the browser, got on
    'page_hangs': 0,              # so many times in a row the page did not answer
    'browser_lock': threading.RLock(),   # launch / terminate / crash restart, one at a time
}


DEFAULT_CONFIG = {
    'start_url': 'https://example.com', 'debug_port': 9222, 'autostart': True,
    'osc_bind': '0.0.0.0', 'osc_port': 9000, 'udp_text_bind': '0.0.0.0',
    'udp_text_port': 9100, 'reset_time': 3600, 'hmac_secret': '', 'allowed_ips': [],
    'chrome_cmd_template': "chromium --no-first-run --disable-infobars --kiosk --start-maximized --remote-debugging-port={debug} '{url}'",
    'screensaver_enabled': True, 'screensaver_timeout': 120,
    'hide_cursor': False, 'disable_touch': False, 'disable_keyboard': False, 'suppress_dialogs': True,
    'test_mode': False, 'reload_schedules': [], 'ntp_server': '', 'always_on_top': False, 'watchdog': True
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
    """For the log: the test picture is a whole page in one address"""
    return 'test picture' if str(text).startswith('data:') else text


def launch_chrome(target_url=None):
    """Launch the browser process (Chromium or WPE, see browser_engine)"""
    with state['browser_lock']:
        state['browser_wanted'] = True
        _launch_browser(target_url)


def _launch_browser(target_url=None):
    if state['chrome_process']:
        logger.warning("Browser already running")
        return
    state['screensaver_active'] = state['on_screensaver'] = state['page_pending'] = False
    
    url = target_url or start_page()
    if url and url.lstrip().startswith('-'):
        # would be read as a browser option (Chromium has options that run programs)
        logger.error(f"Refusing URL that looks like a command-line option: {url}")
        url = target_url = start_page()
    deadline = time.monotonic() + state['config'].get('local_url_wait', 60)
    while not wait_for_local_url(url, min(5, deadline - time.monotonic())):
        if not state['running'] or time.monotonic() >= deadline:
            logger.warning(f"{url} has no page yet, opening anyway")
            state['page_pending'] = True
            break
        if not target_url:
            url = start_page()  # an app that ignores its PORT is only found once it listens
    state['on_test_picture'] = url == state['test_picture']
    state['wanted_url'] = url
    if browser_engine() == 'wpe':
        launch_wpe(url)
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
    template = (state['config'].get('chrome_cmd_template') or DEFAULT_CONFIG['chrome_cmd_template']).format(
        debug=state['config'].get('debug_port', 9222),
        url=url_token
    )
    cmd = [part.replace(url_token, url or '') for part in shlex.split(template)]
    if 'chrom' in os.path.basename(cmd[0]) and '--hide-scrollbars' not in cmd:
        cmd.insert(1, '--hide-scrollbars')  # would be a grey bar on the kiosk; pages still scroll by touch, wheel and keys
    if env and not any(part.startswith('--ozone-platform=') for part in cmd):
        cmd.insert(1, '--ozone-platform=wayland')
    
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
            return
        except Exception as e:
            if time.monotonic() > deadline or state['chrome_process'].poll() is not None:
                logger.error(f"Connection error: {e}")
                return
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
    state['cursor_script_id'] = None   # belongs to the connection before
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


def tab_command(method, **params):
    """Send a DevTools command; True on success. After a lost connection or a crashed tab,
    connects again and tries once more."""
    with state['browser_lock']:
        if not state['chrome_process']:
            return False
        for retry in (False, True):
            try:
                if retry or not state['chrome_tab']:
                    _connect_devtools()
                state['chrome_tab'].call_method(method, _timeout=5, **params)
                return True
            except Exception as e:
                error = e
        _close_tab()   # the browser monitor connects again
        logger.error(f"{method}: {error}")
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
        logger.error(f"cogctl {' '.join(args)}: {e}")
        return False
    if r.returncode != 0:
        logger.error(f"cogctl {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r.returncode == 0


def wpe_command(url):
    cfg = state['config']
    params = cfg.get('wpe_platform_params') or 'renderer=gles'
    rotation = WPE_ROTATION.get(cfg.get('screen_rotation', 'normal'), 0)
    if rotation and 'rotation=' not in params:
        params += f',rotation={rotation}'
    return ['cog', '--platform=drm', f'--platform-params={params}', *cfg.get('wpe_extra_args', []), url]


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


BLACK_PAGE = "document.documentElement.innerHTML='';document.documentElement.style.background='#000'"


def recover_error_page():
    """Chromium stays on its "This site can't be reached" page for good: show black instead, and
    load the page again as soon as its server answers"""
    with state['browser_lock']:
        tab, url = state['chrome_tab'], state['wanted_url']
        if not tab or not url:
            return
        r = tab.call_method('Runtime.evaluate', _timeout=5, expression='location.protocol', returnByValue=True)
        if r.get('result', {}).get('value') != 'chrome-error:' and not state['page_pending']:
            state['page_error'] = False
            return
        tab.call_method('Runtime.evaluate', _timeout=5, expression=BLACK_PAGE)
        if not state['page_error']:
            logger.warning(f"{url} cannot be reached, trying until it works")
            state['page_error'] = True
    # Node-RED accepts connections before it has its pages, and "Cannot GET" would stay
    if can_connect(url) and wait_for_local_url(url, 1):
        with state['browser_lock']:
            if state['chrome_tab'] is tab and state['wanted_url'] == url:
                state['page_pending'] = False
                tab.call_method('Page.navigate', _timeout=5, url=url)


def restart_hung_page():
    """A page that hangs answers nothing any more, and one that crashed never comes back by itself"""
    with state['browser_lock']:
        tab = state['chrome_tab']
        if not tab or not state['config'].get('watchdog', True):
            state['page_hangs'] = 0
            return
        if state['page_hangs'] < PAGE_HANGS:
            try:
                tab.call_method('Runtime.evaluate', _timeout=5, expression='1')
                state['page_hangs'] = 0
            except Exception:
                state['page_hangs'] += 1
        if state['page_hangs'] < PAGE_HANGS:
            return
        state['page_hangs'] = 0
        url = None if state['on_test_picture'] or state['on_screensaver'] else state['wanted_url']
        logger.warning("The page does not respond, starting the browser again")
        _terminate_browser()
        _launch_browser(url)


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
                check_browser()
                if browser_engine() != 'wpe':
                    restart_hung_page()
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
    
    if state['chrome_process']:
        try:
            state['chrome_process'].terminate()
            state['chrome_process'].wait(timeout=5)
        except:
            state['chrome_process'].kill()
        state['chrome_process'] = None
    
    logger.info("Browser terminated")


def goto_url(url):
    """Navigate to URL; True on success"""
    if browser_engine() == 'wpe':
        ok = browser_ready() and cogctl('open', url)
    else:
        ok = tab_command("Page.navigate", url=url)
    if ok:
        state['on_screensaver'] = url == SCREENSAVER_URL
        state['on_test_picture'] = url == state['test_picture']
        state['wanted_url'] = url
        state['page_pending'] = False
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
            logger.info("Auto-reset")
            state['screensaver_active'] = False   # a remote goto may have replaced it
            if not goto_url(home_url()) and state['browser_wanted']:
                schedule_auto_reset()
        
        state['reset_timer'] = threading.Timer(interval, execute_reset)
        state['reset_timer'].start()
        logger.info(f"Reset timer: {interval}s")


SCREENSAVER_URL = f"file://{os.path.join(os.path.dirname(os.path.abspath(__file__)), 'screensaver.html')}"


class InputActivity:
    """Time of the last keyboard/mouse/touch event, read straight from /dev/input/event*
    (needs the 'input' group). Used for the screensaver when there is no X server (WPE, Cage)."""

    def __init__(self, pattern='/dev/input/event*', rescan=30):
        self.pattern = pattern
        self.rescan = rescan
        self.last = time.monotonic()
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


def get_idle_seconds():
    """Seconds since the last user input: xprintidle on X11, /dev/input without X; None if unknown"""
    if browser_engine() == 'wpe' or on_wayland():
        return input_activity.idle_seconds()
    try:
        out = subprocess.check_output(['xprintidle'], timeout=3)
        return int(out.strip()) / 1000.0
    except Exception:
        return None


def activate_screensaver():
    """Show the burn-in protection screensaver"""
    if not state['screensaver_active'] and not state['config'].get('test_mode') and goto_url(SCREENSAVER_URL):
        state['screensaver_active'] = True
        logger.info("Screensaver activated")


def deactivate_screensaver():
    """Return to the configured start URL after input resumes"""
    # stays active when this fails, so that it is tried again
    if state['screensaver_active'] and goto_url(home_url()):
        state['screensaver_active'] = False
        logger.info("Screensaver deactivated")


def init_screensaver_thread():
    """Poll X11 idle time and toggle the screensaver when the configured timeout is reached"""
    if not state['config'].get('screensaver_enabled', True):
        return
    if browser_engine() == 'wpe' or on_wayland():
        input_activity.start()

    def loop():
        while state['running']:
            try:
                timeout = state['config'].get('screensaver_timeout', 120)
                idle = get_idle_seconds()
                if idle is not None and browser_ready():
                    if idle >= timeout and not state['screensaver_active']:
                        activate_screensaver()
                    elif idle < timeout and state['screensaver_active']:
                        deactivate_screensaver()
            except Exception as e:
                logger.error(f"Screensaver monitor error: {e}")
            time.sleep(5)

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
                if due and not state['on_screensaver']:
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
    elif cmd_name in ('hide_cursor', 'disable_touch', 'disable_keyboard'):
        set_input_option(cmd_name, cmd_params.get('value', 1))
    elif cmd_name == 'set_reset_time':
        save_setting('reset_time', max(int(cmd_params.get('seconds', 0)), 0))
        schedule_auto_reset()


class KioskOSCServer(ThreadingOSCUDPServer):
    """OSC server that only takes commands from allowed_ips and from this device (the WebAdmin)"""
    daemon_threads = True

    def verify_request(self, request, client_address):
        ip = client_address[0]
        if ip not in ('127.0.0.1', state['config'].get('osc_bind')) and not validate_client_ip(ip):
            logger.warning(f"Blocked: {ip}")
            return False
        return super().verify_request(request, client_address)


SWITCHES = ('hide_cursor', 'disable_touch', 'disable_keyboard', 'test_mode', 'always_on_top')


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
    state['udp_socket'] = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    state['udp_socket'].setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    state['udp_socket'].bind((
        state['config'].get('udp_text_bind', '0.0.0.0'),
        state['config'].get('udp_text_port', 9100)
    ))
    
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
    init_osc_protocol()
    init_udp_protocol()
    init_screensaver_thread()
    init_browser_monitor_thread()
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
