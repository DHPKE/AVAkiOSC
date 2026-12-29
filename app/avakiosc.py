#!/usr/bin/env python3
"""AVAkiOSC Service - Browser remote control for kiosk systems"""

import os, sys, time, glob, hmac, hashlib, select, shlex, shutil, socket, subprocess, threading, signal, yaml, logging
from http.client import HTTPConnection, HTTPException
from urllib.parse import quote, urlparse
from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import ThreadingOSCUDPServer
import pychrome
import nodeapps

# Logging
logger = logging.getLogger('avakiosc')
logger.setLevel(logging.INFO)
fh = logging.FileHandler('/var/log/avakiosc.log')
ch = logging.StreamHandler(sys.stdout)
fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s')
fh.setFormatter(fmt)
ch.setFormatter(fmt)
logger.addHandler(fh)
logger.addHandler(ch)

# State
state = {
    'config': {},
    'chrome_process': None,       # browser process (Chromium, or cog for the WPE engine)
    'chrome_browser': None,
    'chrome_tab': None,
    'reset_timer': None,
    'running': True,
    'osc_server': None,
    'udp_socket': None,
    'screensaver_active': False,
    'browser_lock': threading.RLock(),   # launch / terminate / crash restart, one at a time
}


def read_yaml_config(path):
    """Read configuration from YAML file"""
    try:
        with open(path) as f:
            state['config'] = yaml.safe_load(f)
        logger.info(f"Loaded config: {path}")
    except:
        state['config'] = {
            'start_url': 'https://example.com', 'debug_port': 9222, 'autostart': True,
            'osc_bind': '0.0.0.0', 'osc_port': 9000, 'udp_text_bind': '0.0.0.0',
            'udp_text_port': 9100, 'reset_time': 3600, 'hmac_secret': '', 'allowed_ips': [],
            'chrome_cmd_template': "chromium --no-first-run --disable-infobars --kiosk --start-maximized --remote-debugging-port={debug} '{url}'",
            'screensaver_enabled': True, 'screensaver_timeout': 120
        }
        logger.warning("Using defaults")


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
    return hmac.compare_digest(computed, signature)


def init_watchdog_thread():
    """Initialize systemd watchdog"""
    watchdog_usec = os.environ.get('WATCHDOG_USEC')
    if not watchdog_usec:
        return
    
    interval_seconds = int(watchdog_usec) / 2000000.0
    
    def watchdog_loop():
        while state['running']:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                sock.sendto(b'WATCHDOG=1', os.environ.get('NOTIFY_SOCKET', ''))
                sock.close()
            except:
                pass
            time.sleep(interval_seconds)
    
    threading.Thread(target=watchdog_loop, daemon=True).start()
    logger.info(f"Watchdog: {interval_seconds}s")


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
    deadline = time.time() + timeout
    while state['running'] and time.time() < deadline:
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


def wait_for_x(timeout=60):
    """Chromium needs the kiosk X session (autologin + xinit on tty1) to be up first."""
    display = os.environ.get('DISPLAY', ':0').split(':')[-1].split('.')[0] or '0'
    sock = f'/tmp/.X11-unix/X{display}'
    deadline = time.time() + timeout
    while state['running'] and time.time() < deadline:
        if os.path.exists(sock):
            return
        time.sleep(1)
    logger.warning(f"X display :{display} not up after {timeout}s, starting the browser anyway")


def home_url():
    """The page to load at the start and after a reset"""
    return nodeapps.home_url(state['config'])


def launch_chrome(target_url=None):
    """Launch the browser process (Chromium or WPE, see browser_engine)"""
    with state['browser_lock']:
        _launch_browser(target_url)


def _launch_browser(target_url=None):
    if state['chrome_process']:
        logger.warning("Browser already running")
        return
    
    url = target_url or home_url()
    if url and url.lstrip().startswith('-'):
        # would be read as a browser option (Chromium has options that run programs)
        logger.error(f"Refusing URL that looks like a command-line option: {url}")
        url = target_url = home_url()
    deadline = time.time() + state['config'].get('local_url_wait', 60)
    while not wait_for_local_url(url, min(5, deadline - time.time())):
        if not state['running'] or time.time() >= deadline:
            logger.warning(f"{url} has no page yet, opening anyway")
            break
        if not target_url:
            url = home_url()  # an app that ignores its PORT is only found once it listens
    if browser_engine() == 'wpe':
        launch_wpe(url)
        return
    wait_for_x()
    # The URL can come from the network (OSC/UDP "start <url>"): it is put into the argument
    # list after splitting the template, never through a shell, so quotes in it can't run commands.
    url_token = '\x00AVKURL\x00'
    template = state['config'].get('chrome_cmd_template').format(
        debug=state['config'].get('debug_port', 9222),
        url=url_token
    )
    cmd = [part.replace(url_token, url or '') for part in shlex.split(template)]
    
    logger.info(f"Launching: {cmd}")
    # Output is discarded: an unread PIPE fills up and eventually blocks the browser.
    state['chrome_process'] = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Chromium opens its DevTools port only once it is up, which takes well over the old fixed
    # 3 s on slow ARM boards: keep trying, otherwise every OSC/WebAdmin command is ignored.
    deadline = time.time() + state['config'].get('devtools_wait', 60)
    error = None
    while True:
        try:
            state['chrome_browser'] = pychrome.Browser(url=f"http://127.0.0.1:{state['config'].get('debug_port', 9222)}")
            tabs = state['chrome_browser'].list_tab()
            if tabs:
                state['chrome_tab'] = tabs[0]
                state['chrome_tab'].start()
                logger.info("Chrome connected")
                schedule_auto_reset()
                return
            error = 'no tab open yet'
        except Exception as e:
            error = e
        if time.time() > deadline or state['chrome_process'].poll() is not None:
            logger.error(f"Connection error: {error}")
            return
        time.sleep(1)


# ── WPE WebKit (cog) ──────────────────────────────────────────────────────────
# cog renders straight to the screen through DRM/KMS (no X server) and is remote-controlled
# over D-Bus with cogctl. Used on weak hardware, see setup-avakiosc.sh's hardware check.
WPE_ROTATION = {'normal': 0, 'left': 1, 'inverted': 2, 'right': 3}
WPE_DATA_DIRS = ('~/.cache/cog', '~/.local/share/cog')
WPE_LOG = '~/.cache/avakiosc-cog.log'   # cog's own output of its last start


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
    deadline = time.time() + timeout
    while state['running'] and time.time() < deadline:
        if os.path.exists(bus):
            return
        time.sleep(1)
    logger.warning(f"No session bus at {bus} after {timeout}s, starting cog anyway")


def launch_wpe(url):
    wait_for_session_bus()
    cmd = wpe_command(url)
    logger.info(f"Launching: {' '.join(cmd)}")
    log_path = os.path.expanduser(WPE_LOG)
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        out = open(log_path, 'wb')
    except OSError:
        out = subprocess.DEVNULL
    state['chrome_process'] = subprocess.Popen(cmd, env=user_session_env(), stdout=out, stderr=subprocess.STDOUT)
    if out is not subprocess.DEVNULL:
        out.close()
    # cog is ready once it answers on D-Bus
    for _ in range(30):
        if state['chrome_process'].poll() is not None:
            # left in place: the WPE monitor starts it again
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


def init_wpe_monitor_thread():
    """WPE: start cog again when it exits on its own (crash, GPU reset), so the screen never
    falls back to the text console. Chromium is kept alive by its own process model."""
    if browser_engine() != 'wpe':
        return

    def monitor_loop():
        while state['running']:
            time.sleep(5)
            with state['browser_lock']:
                proc = state['chrome_process']
                if state['running'] and proc is not None and proc.poll() is not None:
                    logger.warning(f"cog exited with code {proc.returncode}, starting it again")
                    state['chrome_process'] = None
                    _launch_browser()

    threading.Thread(target=monitor_loop, daemon=True).start()


def browser_ready():
    """True when the browser can take navigation commands"""
    if browser_engine() == 'wpe':
        return state['chrome_process'] is not None and state['chrome_process'].poll() is None
    return state['chrome_tab'] is not None


def terminate_chrome():
    """Terminate the browser"""
    with state['browser_lock']:
        _terminate_browser()


def _terminate_browser():
    if state['reset_timer']:
        state['reset_timer'].cancel()
        state['reset_timer'] = None
    if browser_engine() == 'wpe' and state['chrome_process'] and state['chrome_process'].poll() is None:
        cogctl('quit')
    
    if state['chrome_tab']:
        try:
            state['chrome_tab'].stop()
        except:
            pass
        state['chrome_tab'] = None
    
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
    """Navigate to URL"""
    if browser_engine() == 'wpe':
        if browser_ready() and cogctl('open', url):
            logger.info(f"Navigated: {url}")
            schedule_auto_reset()
        return
    if state['chrome_tab']:
        try:
            state['chrome_tab'].call_method("Page.navigate", url=url, _timeout=5)
            logger.info(f"Navigated: {url}")
            schedule_auto_reset()
        except Exception as e:
            logger.error(f"Nav error: {e}")


def refresh_page():
    """Reload current page"""
    if browser_engine() == 'wpe':
        if browser_ready() and cogctl('reload'):
            logger.info("Reloaded")
            schedule_auto_reset()
        return
    if state['chrome_tab']:
        try:
            state['chrome_tab'].call_method("Page.reload", _timeout=5)
            logger.info("Reloaded")
            schedule_auto_reset()
        except Exception as e:
            logger.error(f"Reload error: {e}")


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
    if state['chrome_tab']:
        try:
            state['chrome_tab'].call_method("Network.clearBrowserCache", _timeout=5)
            state['chrome_tab'].call_method("Network.clearBrowserCookies", _timeout=5)
            logger.info("Data cleared")
        except Exception as e:
            logger.error(f"Clear error: {e}")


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
    
    interval = state['config'].get('reset_time', 0)
    if interval > 0:
        def execute_reset():
            logger.info("Auto-reset")
            goto_url(home_url())
        
        state['reset_timer'] = threading.Timer(interval, execute_reset)
        state['reset_timer'].start()
        logger.info(f"Reset timer: {interval}s")


SCREENSAVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'screensaver.html')


class InputActivity:
    """Time of the last keyboard/mouse/touch event, read straight from /dev/input/event*
    (needs the 'input' group). Used for the screensaver when there is no X server (WPE)."""

    def __init__(self, pattern='/dev/input/event*', rescan=30):
        self.pattern = pattern
        self.rescan = rescan
        self.last = time.time()
        self.fds = {}

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def idle_seconds(self):
        return time.time() - self.last if self.fds else None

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
        last_scan = 0
        while state['running']:
            if time.time() - last_scan > self.rescan:
                self._scan()
                last_scan = time.time()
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
                        self.last = time.time()
                except BlockingIOError:
                    pass
                except OSError:  # device unplugged
                    self._drop(by_fd[fd])


input_activity = InputActivity()


def get_idle_seconds():
    """Seconds since the last user input: xprintidle on X11, /dev/input for WPE; None if unknown"""
    if browser_engine() == 'wpe':
        return input_activity.idle_seconds()
    try:
        out = subprocess.check_output(['xprintidle'], timeout=3)
        return int(out.strip()) / 1000.0
    except Exception:
        return None


def activate_screensaver():
    """Show the burn-in protection screensaver"""
    if state['screensaver_active']:
        return
    state['screensaver_active'] = True
    goto_url(f'file://{SCREENSAVER_PATH}')
    logger.info("Screensaver activated")


def deactivate_screensaver():
    """Return to the configured start URL after input resumes"""
    if not state['screensaver_active']:
        return
    state['screensaver_active'] = False
    goto_url(home_url())
    logger.info("Screensaver deactivated")


def init_screensaver_thread():
    """Poll X11 idle time and toggle the screensaver when the configured timeout is reached"""
    if not state['config'].get('screensaver_enabled', True):
        return
    if browser_engine() == 'wpe':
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


def dispatch_command(cmd_name, cmd_params):
    """Dispatch command to appropriate handler"""
    logger.info(f"Cmd: {cmd_name} {cmd_params}")
    
    if cmd_name == 'start':
        launch_chrome(cmd_params.get('url'))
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
    elif cmd_name == 'set_reset_time':
        state['config']['reset_time'] = int(cmd_params.get('seconds', 0))
        schedule_auto_reset()


def init_osc_protocol():
    """Initialize OSC protocol server"""
    disp = Dispatcher()
    disp.map("/start", lambda a, *args: dispatch_command('start', {'url': args[0] if args else None}))
    disp.map("/stop", lambda a, *args: dispatch_command('stop', {}))
    disp.map("/restart", lambda a, *args: dispatch_command('restart', {'url': args[0] if args else None}))
    disp.map("/reload", lambda a, *args: dispatch_command('reload', {}))
    disp.map("/goto", lambda a, url: dispatch_command('goto', {'url': url}))
    disp.map("/set_reset_time", lambda a, s: dispatch_command('set_reset_time', {'seconds': s}))
    disp.map("/clear", lambda a, *args: dispatch_command('clear', {}))
    disp.map("/status", lambda a, *args: dispatch_command('status', {}))
    
    state['osc_server'] = ThreadingOSCUDPServer(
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
                
                if state['config'].get('hmac_secret') and arguments:
                    signature = arguments[-1]
                    plaintext = ' '.join([verb] + arguments[:-1])
                    if not validate_hmac_auth(plaintext, signature):
                        logger.warning(f"HMAC fail: {sender_ip}")
                        continue
                    arguments = arguments[:-1]
                
                params = {}
                if verb in ['start', 'restart', 'goto']:
                    params['url'] = arguments[0] if arguments else None
                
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
    config_file = os.environ.get('AVAKIOSC_CONFIG', '/etc/avakiosc/config.yaml')
    read_yaml_config(config_file)
    
    init_watchdog_thread()
    init_osc_protocol()
    init_udp_protocol()
    init_screensaver_thread()
    init_wpe_monitor_thread()
    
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
