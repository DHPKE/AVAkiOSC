"""Commands, settings and the state file of the Linux kiosk: python3 test/kiosk_commands_test.py"""
import hashlib, hmac, json, os, socket, sys, tempfile, threading, time, unittest
from unittest import mock

for name in ('pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server', 'pychrome', 'websocket'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].BlockingOSCUDPServer = type('Server', (), {})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
os.environ['LOGS_DIRECTORY'] = tempfile.mkdtemp()
os.environ['XDG_RUNTIME_DIR'] = tempfile.mkdtemp()
import avakiosc as avk
import yaml

REAL_TAB_COMMAND = avk.tab_command


def patch(test, **values):
    for name, new in values.items():
        patcher = mock.patch.object(avk, name, new)
        patcher.start()
        test.addCleanup(patcher.stop)


class Base(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), 'config.yaml')
        environment = mock.patch.dict(os.environ, AVAKIOSC_CONFIG=self.path)
        environment.start()
        self.addCleanup(environment.stop)
        self.write({'start_url': 'http://home/', 'reset_time': 0})
        avk.state['config'] = {**avk.DEFAULT_CONFIG, 'start_url': 'http://home/', 'reset_time': 0}
        avk.state.update(chrome_process=mock.MagicMock(), chrome_tab=mock.MagicMock(), wanted_url='http://shown/', stopped=False, wait=None,
                         app=None, shown_url=None, loading_since=None, on_test_picture=False, test_picture=None, on_screensaver=False,
                         screensaver_active=False, screensaver_overlay=False, reset_timer=None, before_test=None, page_pending=False,
                         published=None, bad_home=None, running=True, woken_at=float('-inf'))
        self.opened = []
        patch(self, tab_command=lambda method, url='', **more: self.opened.append(url or method) or True,
              lift_screensaver=mock.MagicMock(return_value=True))
        timers = mock.patch.object(avk.threading, 'Timer')   # a real one would keep the test running
        timers.start()
        self.addCleanup(timers.stop)

    def write(self, config):
        with open(self.path, 'w') as f:
            yaml.safe_dump(config, f)

    def saved(self):
        with open(self.path) as f:
            return yaml.safe_load(f)

    def run_commands(self, *commands):
        self.opened.clear()
        for name, *params in commands:
            avk.dispatch_command(name, params[0] if params else {})
        return self.opened


class Addresses(Base):
    def test_checked_and_completed(self):
        for command in ('goto', 'start'):
            self.assertEqual(self.run_commands((command, {'url': 'localhost:3000/x'})), ['http://localhost:3000/x'])
            self.assertEqual(self.run_commands((command, {'url': None})), ['http://home/'])
        for bad in ('javascript:alert(1)', 'data:text/html,x', 'chrome://settings', 'rtsp://camera/1', 7):
            self.assertEqual(self.run_commands(('goto', {'url': bad}), ('start', {'url': bad}), ('restart', {'url': bad})), [])

    def test_odd_start_page(self):
        for value in ('', None, 'ftp://server/x'):
            avk.state['config']['start_url'] = value
            with self.assertLogs(avk.logger, 'WARNING') as log:
                avk.state['bad_home'] = None
                self.assertEqual(avk.home_url(), 'https://example.com')
            self.assertIn('Start page', log.output[0])
        avk.state['config']['start_url'] = 'example.org'
        self.assertEqual(avk.home_url(), 'http://example.org')


    def test_a_login_in_the_address(self):
        import base64, http.server
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                is_known = self.headers.get('Authorization') == 'Basic ' + base64.b64encode(b'me:p@ss').decode()
                self.send_response(200 if is_known else 500)
                self.end_headers()
            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(avk.probe(f'http://me:p%40ss@127.0.0.1:{server.server_port}/x'), '')
        self.assertEqual(avk.probe('http://127.0.0.1:port/x'), '')   # only the browser can tell


class Screensaver(Base):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        avk.state['config']['screensaver_timeout'] = 60
        patch(self, lay_screensaver=mock.MagicMock(return_value={'isAwake': False}), get_idle_seconds=lambda: 9999)
        clock = mock.patch.object(avk.time, 'monotonic', lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        avk.activate_screensaver()

    def watch(self):
        self.opened.clear()
        self.now += 300
        with mock.patch.object(avk.input_activity, 'fds', {'event0': 1}), mock.patch.object(avk.input_activity, 'last', 0):
            avk.watch_screensaver()
        return self.opened

    def test_a_page_opened_remotely_stays(self):
        self.assertTrue(avk.state['screensaver_overlay'])
        self.run_commands(('goto', {'url': 'http://remote/'}))
        self.assertEqual((avk.screen_state(), self.watch()), ('page', []))

    def test_not_at_once_after_the_black_page(self):
        self.run_commands(('stop',), ('goto', {'url': 'http://remote/'}))
        self.opened.clear()
        with mock.patch.object(avk.input_activity, 'fds', {}):
            avk.watch_screensaver()
        self.assertEqual(self.opened, [])


class Profile(Base):
    def test_folders_of_the_browsers(self):
        for command, folder in (('chromium --kiosk', '.config/chromium'), ('/usr/bin/chromium-browser', '.config/chromium-browser'),
                                ('/usr/bin/google-chrome-stable --kiosk', '.config/google-chrome'),
                                ('chromium --user-data-dir=/data/profile', '/data/profile')):
            avk.state['config']['chrome_cmd_template'] = command
            self.assertEqual(avk.profile_dirs()[0], os.path.join(os.path.expanduser('~'), folder, 'Default'))


class Stop(Base):
    def test_black_until_a_page_is_shown(self):
        avk.state['config']['reset_time'] = 60
        with mock.patch.object(avk.threading, 'Timer') as timer:
            self.assertEqual(self.run_commands(('stop',)), ['about:blank'])
            avk.schedule_auto_reset()
            timer.assert_not_called()
            self.assertEqual(self.run_commands(('reload',)), [])
            avk.activate_screensaver()
            with mock.patch.object(avk, 'get_idle_seconds', return_value=999):
                avk.watch_screensaver()
            self.assertEqual((self.opened, avk.screen_state(), avk.shown_address()), ([], 'black', 'about:blank'))
            self.assertEqual(self.run_commands(('goto',)), ['http://home/'])
            timer.assert_called()
        self.assertEqual(avk.screen_state(), 'page')
        self.assertGreater(avk.state['woken_at'], 0)

    def test_the_browser_keeps_running(self):
        with mock.patch.object(avk, 'terminate_chrome') as end:
            self.run_commands(('stop',))
        end.assert_not_called()

    def test_test_picture_over_the_black_page(self):
        with mock.patch.object(avk, 'ip_addresses', return_value=[]):
            self.run_commands(('stop',), ('test_mode', {'value': 1}))
            self.assertEqual(avk.screen_state(), 'test')
            self.assertEqual(self.run_commands(('test_mode', {'value': 0})), ['about:blank'])
        self.assertTrue(avk.state['stopped'])

    def test_closed_browser(self):
        avk.state.update(chrome_process=None)
        with mock.patch.object(avk, 'launch_chrome') as start:
            for command in ('goto', 'start', 'reload', 'home'):
                self.run_commands((command,))
            self.assertEqual(start.call_count, 4)
            self.run_commands(('test_mode', {'value': 1}), ('stop',))
            self.assertEqual(start.call_count, 4)
        self.assertEqual((avk.screen_state(), avk.shown_address()), (None, None))


class Values(Base):
    def test_reset_time_is_strict(self):
        for value, want in (('60', 60), (60, 60), (60.0, 60), ('0', 0), (None, None), ('', None), ('-1', None), (-1, None), (2.5, None),
                            ('300s', None), ('1e3', None), (True, None), ('1234567890', None), ('\u0663', None)):
            self.assertEqual(avk.seconds_of(value), want, repr(value))
        self.run_commands(('set_reset_time', {'seconds': '90'}))
        self.run_commands(('set_reset_time', {'seconds': None}))
        self.assertEqual(self.saved()['reset_time'], 90)

    def test_the_default_is_saved_when_the_file_has_none(self):
        self.write({'start_url': 'http://home/'})
        avk.state['config'] = {'start_url': 'http://home/'}
        self.run_commands(('set_reset_time', {'seconds': 3600}))
        self.assertEqual(self.saved()['reset_time'], 3600)

    def test_refused_and_unknown(self):
        with self.assertLogs(avk.logger, 'WARNING') as log, mock.patch.object(avk, 'run_as_root') as root:
            self.run_commands(('watchdog', {'value': 0}), ('quit_app',), ('launch_at_login', {'value': 0}), ('launch_at_login', {'value': 1}), ('dance',))
        self.assertEqual(len(log.output), 4, log.output)
        self.assertNotIn('watchdog', self.saved())
        root.assert_not_called()

    def test_restart_starts_the_apps_too(self):
        order = []
        with mock.patch.object(avk.nodeapps, 'restart_autostart', lambda enabled: order.append(('apps', enabled))), \
                mock.patch.object(avk, 'run_as_root', lambda *command: order.append(command[-1])):
            avk.restart_everything()
        self.assertEqual(order, [('apps', False), 'avakiosc.service'])

    def test_allowed_ips(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'shared.json')) as f:
            cases = json.load(f)['allowed_ips']
        for allowed, ip, want in cases:
            avk.state['config']['allowed_ips'] = allowed
            self.assertIs(avk.validate_client_ip(ip), want, (allowed, ip))

    def test_signature_in_any_case(self):
        avk.state['config']['hmac_secret'] = 'secret'
        signature = hmac.new(b'secret', b'home', hashlib.sha256).hexdigest()
        self.assertTrue(avk.validate_hmac_auth('home', signature.upper()))
        self.assertFalse(avk.validate_hmac_auth('stop', signature))

    def test_long_udp_command(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as r, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            r.bind(('127.0.0.1', 0))
            r.settimeout(2)
            s.sendto(bytes(21000), r.getsockname())
            try:
                r.recvfrom(65535)
            except socket.timeout:
                self.skipTest('this system loses large datagrams on its own loopback, as WSL can (unshare -n helps)')
        got, done = [], threading.Event()
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        avk.state['config'].update(udp_text_bind='127.0.0.1', udp_text_port=port)
        with mock.patch.object(avk, 'dispatch_command', lambda name, params: got.append((name, params)) or done.set()):
            avk.init_udp_protocol()
            url = 'http://a/' + 'x' * 20000
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(f'goto {url} more'.encode(), ('127.0.0.1', port))
            self.assertTrue(done.wait(5))
        avk.state['udp_socket'].close()
        self.assertEqual(got, [('goto', {'url': url})])
        self.assertEqual(avk.KioskOSCServer.max_packet_size, 65535)


class Reload(Base):
    def test_only_from_this_device(self):
        with mock.patch.object(avk, 'reload_config') as again:
            for ip, is_ok in (('127.0.0.1', True), ('::1', True), ('192.0.2.7', False), ('10.9.8.7', True)):
                avk.state['config']['osc_bind'] = '10.9.8.7'   # the WebAdmin sends from it then
                again.reset_mock()
                avk.on_reload_config((ip, 5000))
                self.assertIs(again.called, is_ok, ip)

    def test_applies_without_opening_a_page(self):
        tab = avk.state['chrome_tab']
        self.write({'start_url': 'http://other/', 'reset_time': 30, 'hide_cursor': True, 'screensaver_enabled': False})
        with mock.patch.object(avk.threading, 'Timer') as timer, mock.patch.object(avk, 'apply_input_blocks') as blocks:
            avk.reload_config()
        timer.assert_called_once()
        blocks.assert_called_once()
        self.assertIn('cursor:none', tab.call_method.call_args.kwargs['expression'])
        self.assertEqual((self.opened, avk.home_url()), ([], 'http://other/'))
        self.assertGreater(avk.state['woken_at'], 0)

    def test_damaged_file_keeps_the_settings(self):
        avk.reload_config()
        before = dict(avk.state['config'])
        with open(self.path, 'w') as f:
            f.write('a: [')
        avk.reload_config()
        self.assertEqual((avk.state['config'], self.saved()), (before, before))
        with open(self.path + '.bad') as f:
            self.assertEqual(f.read(), 'a: [')

    def test_damaged_file_at_the_start(self):
        avk.read_yaml_config(self.path)
        before = dict(avk.state['config'])
        for text in ('a: [', '', '- a\n- b\n'):
            with open(self.path, 'w') as f:
                f.write(text)
            avk.read_yaml_config(self.path)
            with open(self.path + '.bad') as f:
                self.assertEqual(f.read(), text)
            self.assertEqual((avk.state['config'], self.saved()), (before, before))

    def test_file_that_is_not_there(self):
        os.remove(self.path)
        avk.read_yaml_config(self.path)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), [])


class State(Base):
    def read(self):
        with open(avk.state_file()) as f:
            return json.load(f)

    def test_written_only_on_a_change(self):
        avk.publish_state()
        self.assertEqual(self.read(), {'url': 'http://shown/', 'screen': 'page'})
        self.assertEqual(os.stat(avk.state_file()).st_mode & 0o777, 0o600)
        number = os.stat(avk.state_file()).st_ino
        avk.publish_state()
        self.assertEqual(os.stat(avk.state_file()).st_ino, number)
        os.remove(avk.state_file())
        avk.publish_state()
        self.assertEqual(self.read()['screen'], 'page')

    def test_the_address_a_person_would_type(self):
        avk.state['shown_url'] = 'http://shown/further'
        self.assertEqual(avk.shown_address(), 'http://shown/further')
        avk.state.update(wanted_url='http://a/live/index.m3u8', shown_url=f'file://{avk.PLAYER_PAGE}?x')
        self.assertEqual(avk.shown_address(), 'http://a/live/index.m3u8')
        avk.state.update(wanted_url='http://shown/', shown_url='data:text/html,waiting', wait={'url': 'http://shown/'})
        self.assertEqual(avk.shown_address(), 'http://shown/')
        avk.state.update(on_test_picture=True, before_test='http://under/', wanted_url='data:text/html,test')
        self.assertEqual((avk.shown_address(), avk.screen_state()), ('http://under/', 'test'))
        avk.state.update(on_test_picture=False, screensaver_overlay=True, wanted_url='http://home/', shown_url=None, wait=None)
        self.assertEqual((avk.shown_address(), avk.screen_state()), ('http://home/', 'screensaver'))

    def test_without_a_runtime_folder(self):
        with mock.patch.dict(os.environ, XDG_RUNTIME_DIR='/not/there', HOME='/h'):
            self.assertEqual(avk.state_file(), '/h/.cache/avakiosc-state.json')


class Apps(Base):
    def setUp(self):
        super().setUp()
        self.started, self.port = 1, 3001
        for name, new in (('find', lambda url: 'demo' if ':3001' in url or f':{self.port}' in url else None), ('url', lambda name: f'http://localhost:{self.port}/'),
                          ('started_at', lambda name: self.started)):
            patcher = mock.patch.object(avk.nodeapps, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patch(self, probe=lambda url, who='': '')
        avk.goto_url('http://localhost:3001/room?x=1')
        avk.state['wanted_url'] = 'http://localhost:3001/room?x=1'

    def follow(self):
        self.opened.clear()
        avk.state['app']['checked'] = -avk.APP_CHECK
        avk.follow_app()
        return self.opened

    def test_loaded_again_after_a_new_start(self):
        self.assertEqual(self.follow(), [])
        self.started = None   # stopped: the page stays
        self.assertEqual(self.follow(), [])
        self.started = 2
        self.assertEqual(self.follow(), ['http://localhost:3001/room?x=1'])
        self.assertEqual(self.follow(), [])

    def test_an_app_of_an_earlier_version_does_not_say_when_it_started(self):
        self.started = None
        avk.watch_app('http://localhost:3001/room?x=1')
        self.assertEqual(self.follow(), [])
        self.started = time.time() * 1000 + 1000   # started after the page was loaded
        self.assertEqual(self.follow(), ['http://localhost:3001/room?x=1'])
        self.started = None
        avk.watch_app('http://localhost:3001/room?x=1')
        self.started = time.time() * 1000 - 1000   # was running before: nothing to load
        self.assertEqual(self.follow(), [])

    def test_follows_a_new_port(self):
        self.port = 3002
        self.assertEqual(self.follow(), ['http://localhost:3002/room?x=1'])

    def test_on_wpe_too(self):
        avk.state['config']['browser_engine'] = 'wpe'
        avk.state['chrome_tab'] = None
        self.started = 2
        with mock.patch.object(avk, 'goto_url') as again:
            self.follow()
        again.assert_called_once()

    def test_not_while_stopped(self):
        avk.state['stopped'] = True
        self.started = 2
        self.assertEqual(self.follow(), [])


class Slow(Base):
    def server(self, seconds):
        import http.server
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(seconds)
                try:
                    self.send_response(200)
                    self.end_headers()
                except OSError:
                    pass
            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}/dash'

    def test_a_slow_page_is_there(self):
        url = self.server(0.6)
        patch(self, PROBE_TIMEOUT=0.2)
        self.assertEqual(avk.probe(url), '')
        self.assertEqual(avk.probe('http://127.0.0.1:1/'), 'The server does not answer yet')

    def test_a_slow_local_page_is_there_for_wpe(self):
        url = self.server(1)
        real = avk.HTTPConnection
        patch(self, HTTPConnection=lambda host, port, timeout: real(host, port, timeout=0.2))
        self.assertTrue(avk.wait_for_local_url(url, 0.5))

    def test_after_a_while_the_browser_tries_anyway(self):
        patch(self, probe=lambda url, who='': f'{who or "The server"} does not answer yet', browser_engine=lambda: 'chromium')

        def after_minutes():
            avk.wait_for('http://shown/', 'The server does not answer yet', 0)
            avk.state['wait']['since'] -= 10 * avk.TRY_ANYWAY
            self.opened.clear()
            avk.watch_page()
            return self.opened
        self.assertEqual(after_minutes(), [])   # the error page of the browser is not to be seen during an outage
        avk.state['config']['chrome_cmd_template'] = "chromium --proxy-server=192.0.2.1:3128 '{url}'"
        self.assertEqual((after_minutes(), avk.state['wait']), (['http://shown/'], None))


class NotTaken(Base):
    """The browser cannot take a navigation, such as while it starts or when it hangs"""
    def setUp(self):
        super().setUp()
        self.works = False
        patch(self, tab_command=lambda method, url='', **more: self.works and (self.opened.append(url or method) or True))

    def send(self):
        self.works = True
        self.opened.clear()
        avk.send_unsent()
        avk.send_unsent()
        return self.opened

    def test_stop_is_sent_later(self):
        self.run_commands(('stop',))
        self.assertEqual((avk.screen_state(), self.send()), ('black', ['about:blank']))

    def test_goto_after_stop_is_not_lost(self):
        self.works = True
        self.run_commands(('stop',))
        self.works = False
        self.run_commands(('goto', {'url': 'http://remote/'}))
        self.assertEqual((avk.screen_state(), avk.restart_url()), ('page', 'http://remote/'))
        self.assertEqual(self.send(), ['http://remote/'])

    def test_the_waiting_goes_on_when_the_navigation_fails(self):
        patch(self, probe=lambda url, who='': '', browser_engine=lambda: 'chromium')
        avk.wait_for('http://shown/', 'The server does not answer yet', 0)
        avk.watch_page()
        self.assertIsNotNone(avk.state['wait'])
        self.works, avk.state['wait']['next'] = True, 0
        avk.watch_page()
        self.assertEqual((self.opened, avk.state['wait']), (['http://shown/'], None))


class Races(Base):
    def test_stop_while_a_goto_asks_the_server(self):
        asking, go_on = threading.Event(), threading.Event()
        def slow(url):
            if url == 'http://remote/':
                asking.set()
                go_on.wait(5)
            return ''
        patch(self, app_problem=slow)
        goto = threading.Thread(target=avk.show_page, args=('http://remote/',))
        goto.start()
        self.assertTrue(asking.wait(5))
        avk.stop_page()
        go_on.set()
        goto.join(5)
        self.assertEqual((self.opened, avk.screen_state()), (['about:blank'], 'black'))

    def test_a_goto_while_the_browser_starts(self):
        """chrome_process is not there yet when the command looks, and is when it gets the lock"""
        avk.launch_chrome('http://remote/', avk.next_command())
        self.assertEqual(self.opened, ['http://remote/'])


    def test_a_goto_while_the_browser_restarts(self):
        avk.state['chrome_process'] = None
        restart = avk.next_command()
        avk.next_command()   # the goto, which the browser could not take
        avk.state.update(wanted_url='http://remote/', unsent=True)
        with mock.patch.object(avk, '_launch_browser') as launch:
            avk.launch_chrome(None, restart)
        launch.assert_called_once_with('http://remote/')


class Hangs(Base):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        clock = mock.patch.object(avk.time, 'monotonic', lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tab = mock.MagicMock()
        avk.state.update(chrome_tab=self.tab, was_connected=True, crashed=False, page_hangs=0, silent_since=None)
        self.restart = mock.MagicMock()
        patch(self, restart_browser=self.restart, tab_command=REAL_TAB_COMMAND, devtools_answers=lambda: True)

    def navigate(self, error):
        self.tab.call_method.side_effect = error
        with mock.patch.object(avk, '_connect_devtools'):
            avk.tab_command('Page.navigate', url='http://shown/')
        avk.state['chrome_tab'] = self.tab

    def test_a_failed_navigation_is_not_a_load(self):
        with self.assertLogs(avk.logger, 'ERROR'):
            self.navigate(OSError('gone'))
        self.assertIsNone(avk.state['loading_since'])

    def test_a_goto_every_minute_does_not_hide_a_hang(self):
        TimeoutException = type('TimeoutException', (Exception,), {})
        for _ in range(10):
            self.navigate(TimeoutException())
            self.tab.call_method.side_effect = TimeoutException()
            for _ in range(6):
                self.now += 10
                avk.restart_hung_page()
        self.restart.assert_called()


class CrashLoop(Base):
    def test_the_start_page_after_three_times(self):
        avk.state['deaths'] = []
        self.assertEqual([avk.url_after_crash() for _ in range(2)], ['http://shown/'] * 2)
        with self.assertLogs(avk.logger, 'WARNING'):
            self.assertIsNone(avk.url_after_crash())   # the start page
        self.assertEqual(avk.url_after_crash(), 'http://shown/')

    def test_a_page_that_hangs_counts_too(self):
        avk.state.update(deaths=[], crashed=False, was_connected=True, loading_since=None)
        opened = []
        with mock.patch.object(avk, '_terminate_browser'), mock.patch.object(avk, '_launch_browser', opened.append):
            for _ in range(3):
                avk.state['page_hangs'] = avk.PAGE_HANGS
                with self.assertLogs(avk.logger, 'WARNING'):
                    avk.restart_hung_page()
        self.assertEqual(opened, ['http://shown/'] * 2 + [None])

    def test_black_stays_black(self):
        self.run_commands(('stop',))
        self.assertEqual([avk.url_after_crash() for _ in range(4)], ['about:blank'] * 4)


class Windows(Base):
    def test_new_window_is_opened_here(self):
        for url, calls in (('http://a/x', 1), ('HTTPS://a/', 1), ('about:blank', 0), ('file:///etc/passwd', 0), ('javascript:1', 0), (None, 0)):
            tab = mock.MagicMock()
            with mock.patch.object(avk.threading, 'Thread', lambda target, daemon: mock.MagicMock(start=target)):
                avk.open_here(tab, url)
            self.assertEqual(tab.call_method.call_count, calls, url)


if __name__ == '__main__':
    unittest.main(warnings='ignore')
