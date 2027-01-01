"""Pointer, touch, keyboard and Cage settings of the Linux kiosk: python3 test/kiosk_input_test.py"""
import importlib.util, json, logging, os, sys, tempfile, threading, time, types, unittest
from unittest import mock

for name in ('pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server', 'pychrome', 'websocket'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].BlockingOSCUDPServer = type('Server', (), {})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
os.environ['LOGS_DIRECTORY'] = tempfile.mkdtemp()
os.environ['XDG_RUNTIME_DIR'] = tempfile.mkdtemp()   # for the state file
import avakiosc as avk

TOUCH, KEYBOARD, MOUSE = 'E:ID_INPUT=1\nE:ID_INPUT_TOUCHSCREEN=1\n', 'E:ID_INPUT_KEYBOARD=1\n', 'E:ID_INPUT_MOUSE=1\n'


class Input(unittest.TestCase):
    def setUp(self):
        avk.state['config'] = dict(avk.DEFAULT_CONFIG)
        avk.state['chrome_tab'] = None
        self.sys, self.udev = tempfile.mkdtemp(), tempfile.mkdtemp()
        for i, data in enumerate((TOUCH, KEYBOARD, MOUSE)):
            os.makedirs(f'{self.sys}/event{i}/device')
            open(f'{self.sys}/event{i}/dev', 'w').write(f'13:{64 + i}\n')
            open(f'{self.sys}/event{i}/device/inhibited', 'w').write('0\n')
            open(f'{self.udev}/c13:{64 + i}', 'w').write(data)

    def blocked(self):
        avk.apply_input_blocks(self.sys, self.udev)
        return [open(f'{self.sys}/event{i}/device/inhibited').read().strip() for i in range(3)]

    def test_blocks_only_what_is_asked(self):
        self.assertEqual(self.blocked(), ['0', '0', '0'])
        avk.state['config']['disable_touch'] = True
        self.assertEqual(self.blocked(), ['1', '0', '0'])
        avk.state['config'].update(disable_touch=False, disable_keyboard=True)
        self.assertEqual(self.blocked(), ['0', '1', '0'])
        avk.state['config']['disable_keyboard'] = False
        self.assertEqual(self.blocked(), ['0', '0', '0'])

    def test_unplugged_device_is_skipped(self):
        os.remove(f'{self.udev}/c13:64')
        avk.state['config'].update(disable_touch=True, disable_keyboard=True)
        self.assertEqual(self.blocked(), ['0', '1', '0'])

    def test_values_of_osc_and_udp(self):
        with mock.patch.object(avk, 'apply_input_blocks'), mock.patch.object(avk, 'save_setting', avk.state['config'].__setitem__):
            for value, want in ((1, True), (0, False), (1.0, True), ('1', True), ('0', False), ('true', True), (False, False)):
                avk.set_input_option('disable_touch', value)
                self.assertIs(avk.state['config']['disable_touch'], want, value)

    def test_cursor_is_applied_and_removed(self):
        tab = mock.MagicMock()
        tab.call_method.return_value = {'identifier': '7'}
        avk.state.update(chrome_tab=tab, cursor_script_id=None)
        avk.set_input_option('hide_cursor', 1)
        self.assertEqual([c.args[0] for c in tab.call_method.call_args_list], ['Page.addScriptToEvaluateOnNewDocument', 'Runtime.evaluate'])
        self.assertIn('cursor:none', tab.call_method.call_args.kwargs['expression'])
        tab.call_method.reset_mock()
        avk.set_input_option('hide_cursor', 0)
        self.assertEqual([c.args[0] for c in tab.call_method.call_args_list], ['Page.removeScriptToEvaluateOnNewDocument', 'Runtime.evaluate'])
        self.assertNotIn('cursor:none', tab.call_method.call_args.kwargs['expression'])

    def test_message_boxes(self):
        for kind, accept in (('alert', True), ('beforeunload', True), ('confirm', False), ('prompt', False)):
            tab = mock.MagicMock()
            avk.close_dialog(tab, kind)
            self.assertIs(tab.call_method.call_args.kwargs['accept'], accept)

    def test_windows_of_the_page(self):
        for target, closed in (({'type': 'page', 'targetId': '2', 'openerId': '1'}, True), ({'type': 'page', 'targetId': '1'}, False),
                               ({'type': 'iframe', 'targetId': '3', 'openerId': '1'}, False)):
            tab = mock.MagicMock()
            avk.close_extra_window(tab, target)
            self.assertIs(tab.call_method.called, closed)


class ErrorPage(unittest.TestCase):
    def setUp(self):
        avk.state['config'] = dict(avk.DEFAULT_CONFIG)
        avk.state.update(chrome_process=mock.MagicMock(), stopped=False, on_test_picture=False, app=None, wait=None,
                         failures=0, loading_since=None, page_pending=False)

    def run_with(self, value, problem='', url='http://localhost:3001/x'):
        tab = mock.MagicMock()
        tab.call_method.return_value = {'result': {'value': value}}
        avk.state.update(chrome_tab=tab, wanted_url=url)
        with mock.patch.object(avk, 'probe', return_value=problem):
            avk.watch_page()
        return ['WAIT' if c.kwargs.get('url', '').startswith('data:') else c.kwargs.get('url') or 'look' for c in tab.call_method.call_args_list]

    def test_good_page_is_left_alone(self):
        self.assertEqual(self.run_with('http:'), ['look'])

    def test_waiting_page_until_the_server_answers(self):
        for value in ('chrome-error:', 'error:404', 'error:503'):
            avk.state.update(wait=None, failures=0)
            self.assertEqual(self.run_with(value, 'gone'), ['look', 'WAIT'], value)
            self.assertEqual(self.run_with(value, 'gone'), [])   # not before the pause is over
            avk.state['wait']['next'] = 0
            self.assertEqual(self.run_with(value, 'still gone'), ['look'])   # the text of the waiting page
            avk.state['wait']['next'] = 0
            self.assertEqual(self.run_with(value, ''), ['http://localhost:3001/x'])
            self.assertIsNone(avk.state['wait'])

    def test_pauses_grow_until_a_page_is_good(self):
        pauses = []
        for _ in range(7):
            avk.state['wait'] = None
            self.run_with('error:500', 'gone')
            pauses.append(round(avk.state['wait']['next'] - time.monotonic()))
        self.assertEqual(pauses, [2, 4, 8, 16, 30, 30, 30])
        avk.state['wait'] = None
        self.run_with('http:')
        self.assertEqual(avk.state['failures'], 0)

    def test_load_that_hangs(self):
        avk.state['loading_since'] = time.monotonic() - avk.LOAD_TIMEOUT + 10
        self.assertEqual(self.run_with('http:'), [])   # the page before is still shown: not looked at
        avk.state['loading_since'] -= 20
        self.assertEqual(self.run_with('http:'), ['WAIT'])

    def test_not_on_the_black_page(self):
        avk.state['stopped'] = True
        self.assertEqual(self.run_with('chrome-error:', 'gone'), [])

    def test_what_a_server_answers(self):
        import http.server
        class Handler(http.server.BaseHTTPRequestHandler):
            status = 404
            def do_GET(self):
                self.send_response(Handler.status); self.end_headers()
            def log_message(self, *args): pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}/dashboard'
        for status, want in ((404, 'The server answers with error 404 for /dashboard'), (503, 'The server answers with error 503 for /dashboard'),
                             (401, ''), (200, '')):
            Handler.status = status
            self.assertEqual(avk.probe(url), want)
        server.shutdown()
        server.server_close()
        self.assertEqual(avk.probe(url, 'The app'), 'The app does not answer yet')
        self.assertEqual(avk.probe('about:blank'), '')


class WpePage(unittest.TestCase):
    def test_opened_again_when_the_server_answers(self):
        avk.state.update(wanted_url='http://a/', page_pending=True)
        with mock.patch.object(avk, 'browser_ready', return_value=True), mock.patch.object(avk, 'wait_for_local_url', return_value=True), \
                mock.patch.object(avk, 'cogctl', return_value=True) as cogctl:
            for is_there, calls in ((False, 0), (True, 1), (True, 1)):
                with mock.patch.object(avk, 'can_connect', return_value=is_there):
                    avk.recover_wpe_page()
                self.assertEqual(cogctl.call_count, calls)
        cogctl.assert_called_with('open', 'http://a/')


class Commands(unittest.TestCase):
    def setUp(self):
        avk.state['config'] = dict(avk.DEFAULT_CONFIG)
        avk.state.update(chrome_process=mock.MagicMock(), wanted_url='http://shown/', before_test=None,
                         on_test_picture=False, on_screensaver=False, screensaver_active=False, test_picture=None)
        self.opened = []
        for name, new in (('save_setting', lambda k, v: avk.state['config'].__setitem__(k, v)), ('tab_command', self.navigate),
                          ('home_url', lambda: 'http://home/'), ('ip_addresses', lambda: ['10.0.0.1']), ('schedule_auto_reset', lambda: None)):
            patch = mock.patch.object(avk, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def navigate(self, method, url=''):
        self.opened.append('TEST' if url.startswith('data:') else url)
        return True

    def test_test_picture_comes_and_goes(self):
        avk.dispatch_command('test_mode', {'value': '1'})
        avk.dispatch_command('test_mode', {'value': '1'})
        avk.dispatch_command('test_mode', {'value': '0'})
        self.assertEqual(self.opened, ['TEST', 'TEST', 'http://shown/'])
        avk.dispatch_command('test_mode', {'value': 1})
        avk.dispatch_command('goto', {'url': 'http://other/'})
        avk.dispatch_command('test_mode', {'value': 0})
        self.assertEqual(self.opened[3:], ['TEST', 'http://other/'])   # what somebody opened meanwhile stays

    def test_test_picture_follows_the_address_and_survives_a_restart(self):
        avk.state['config']['test_mode'] = True
        self.assertIn('10.0.0.1', avk.start_page())
        avk.state['on_test_picture'] = True
        avk.refresh_test_picture()
        self.assertEqual(self.opened, [])
        with mock.patch.object(avk, 'ip_addresses', return_value=['10.0.0.2']):
            avk.refresh_test_picture()
        self.assertEqual(self.opened, ['TEST'])

    def test_no_screensaver_over_the_test_picture(self):
        avk.state['config']['test_mode'] = True
        avk.activate_screensaver()
        self.assertEqual(self.opened, [])

    def test_pages(self):
        avk.dispatch_command('home', {})
        avk.dispatch_command('start', {'url': 'http://a/'})
        with mock.patch.object(avk.nodeapps, 'url', return_value='http://localhost:3001/'):
            avk.dispatch_command('app', {'name': 'demo'})
        self.assertEqual(self.opened, ['http://home/', 'http://a/', 'http://localhost:3001/'])

    def test_schedule(self):
        monday = time.struct_time((2026, 12, 28, 8, 5, 0, 0, 362, 0))
        for entry, want in (({'enabled': True, 'time': '08:05', 'type': 'daily'}, True), ({'enabled': False, 'time': '08:05'}, False),
                            ({'enabled': True, 'time': '08:06'}, False), ({'enabled': True, 'time': '08:05', 'type': 'weekly', 'days': [1]}, True),
                            ({'enabled': True, 'time': '08:05', 'type': 'weekly', 'days': [0, 2]}, False), ({'enabled': True, 'time': None}, False), ('x', False)):
            self.assertIs(bool(avk.schedule_is_due(entry, monday)), want, entry)


class Streams(unittest.TestCase):
    HOME = 'http://10.0.0.5/live/index.m3u8'

    def setUp(self):
        self.opened, self.timers = [], []
        avk.state['config'] = {**avk.DEFAULT_CONFIG, 'reset_time': 60}
        avk.state.update(chrome_process=mock.MagicMock(), chrome_tab=mock.MagicMock(), wanted_url='http://website/', on_test_picture=False, test_picture=None,
                         on_screensaver=False, screensaver_active=False, screensaver_overlay=False, screensaver_at=None, reset_timer=None, browser_wanted=True)
        avk.state['chrome_process'].poll.return_value = None
        self.player = os.path.join(tempfile.mkdtemp(), 'player.html')
        open(self.player, 'w').close()
        for name, new in (('PLAYER_PAGE', self.player), ('home_url', lambda: self.HOME), ('lay_screensaver', mock.MagicMock()), ('can_connect', lambda url: True),
                          ('tab_command', lambda method, url='': self.opened.append(url) or True),
                          ('cogctl', lambda verb, url: self.opened.append(url) or True)):
            patch = mock.patch.object(avk, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(avk.threading, 'Timer', lambda seconds, f: self.timers.append(f) or mock.MagicMock())
        patch.start()
        self.addCleanup(patch.stop)

    def test_are_told_apart_from_pages(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'streams.json')) as f:   # the desktop app has the same list
            addresses = json.load(f)
        for url in addresses['streams']:
            self.assertTrue(avk.is_stream(url), url)
            self.assertEqual(avk.short(avk.page_of(url)), url)
        for url in (*addresses['pages'], None):
            self.assertFalse(avk.is_stream(url), url)
            self.assertEqual(avk.page_of(url), url)

    def test_open_in_the_player(self):
        for engine in ('chromium', 'wpe'):
            avk.state['config']['browser_engine'] = engine
            avk.dispatch_command('goto', {'url': self.HOME})
            self.assertEqual(self.opened.pop(), avk.page_of(self.HOME))
            self.assertEqual((avk.state['wanted_url'], avk.state['page_pending']), (self.HOME, False))   # and is not waited for

    def test_wpe_gets_the_player_from_a_server(self):
        avk.state['config']['browser_engine'] = 'wpe'
        address = avk.page_of(self.HOME)
        self.assertEqual((address, avk.short(address)), (avk.page_of(self.HOME), self.HOME))
        with open(self.player, 'w') as f:
            f.write('the player')
        with avk.urlopen(address, timeout=5) as answer:
            self.assertEqual((answer.headers['Content-Type'], answer.read()), ('text/html; charset=utf-8', b'the player'))
        for path in ('/', '/avakiosc.py', '/../avakiosc.py', '/hls.min.js'):   # the last one is not there
            with self.assertRaises(avk.HTTPError) as error:
                avk.urlopen(address.split('/player')[0] + path, timeout=5)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()

    def test_open_without_the_player_when_it_is_missing(self):
        os.remove(self.player)
        self.assertEqual(avk.page_of(self.HOME), self.HOME)

    def test_are_not_interrupted_by_the_return_to_the_start_page(self):
        avk.goto_url('http://other/')
        self.timers.pop()()
        self.assertEqual(self.opened, ['http://other/', avk.page_of(self.HOME)])
        for _ in range(3):
            self.assertEqual(len(self.timers), 1)
            self.timers.pop()()
        self.assertEqual(len(self.opened), 2)
        avk.goto_url('http://10.0.0.5/other/whep')
        self.timers.pop()()
        self.assertEqual(self.opened[-1], avk.page_of(self.HOME))

    def watch(self, idle):
        with mock.patch.object(avk, 'get_idle_seconds', return_value=idle), mock.patch.object(avk.time, 'sleep'), \
                mock.patch.object(avk.input_activity, 'fds', {}):
            for _ in range(4):
                avk.watch_screensaver()
        opened, self.opened[:] = list(self.opened), []
        return opened

    def test_take_the_place_of_the_screensaver(self):
        for engine in ('chromium', 'wpe'):
            for home in (self.HOME, 'http://website/'):
                avk.state.update(wanted_url='http://website/', screensaver_active=False, woken_at=float('-inf'))
                avk.state['config']['browser_engine'] = engine
                with mock.patch.object(avk, 'home_url', lambda: home):
                    if home == self.HOME:   # nobody is at the website any more
                        self.assertEqual(self.watch(idle=999), [avk.page_of(home)])
                    else:
                        avk.dispatch_command('goto', {'url': self.HOME})
                        self.assertEqual(self.watch(idle=999), [avk.page_of(self.HOME)])   # only what was asked for
                    self.assertFalse(avk.state['on_screensaver'] or avk.state['screensaver_overlay'])
                    avk.dispatch_command('goto', {'url': 'http://remote/'})
                    self.assertEqual(self.watch(idle=999), ['http://remote/'])   # stays, though nobody touches the screen
                    self.assertEqual(self.watch(idle=0), [])                     # somebody does
                    self.assertFalse(avk.state['screensaver_active'])
        avk.lay_screensaver.assert_not_called()

    def test_do_not_write_their_login_into_the_log(self):
        record = logging.LogRecord('', logging.INFO, '', 0, "Cmd: goto {'url': 'http://user:p@ss@10.0.0.5/x.m3u8'} %s", ('a@b',), None)
        avk.HideLogins().filter(record)
        self.assertEqual(record.getMessage(), "Cmd: goto {'url': 'http://…@10.0.0.5/x.m3u8'} a@b")


class Screensaver(unittest.TestCase):
    def setUp(self):
        self.calls, self.idle, self.now = [], 0, 1000.0
        avk.state['config'] = {**avk.DEFAULT_CONFIG, 'screensaver_timeout': 60}
        avk.state.update(chrome_process=mock.MagicMock(), chrome_tab=mock.MagicMock(), on_test_picture=False, test_picture=None, wanted_url='http://home/', reset_timer=None,
                         on_screensaver=False, screensaver_active=False, screensaver_overlay=False, screensaver_script_id=None, screensaver_at=None, woken_at=float('-inf'))
        avk.state['chrome_process'].poll.return_value = None
        for name, new in (('get_idle_seconds', lambda: self.idle), ('home_url', lambda: 'http://home/'), ('screensaver_logo', lambda: ''), ('screensaver_background', lambda: ''),
                          ('tab_call', self.tab_call), ('cogctl', lambda *a: self.calls.append(a) or True), ('schedule_auto_reset', lambda: self.calls.append('reset timer')),
                          ('screensaver_url', lambda: f'file://{avk.SCREENSAVER_PAGE}?'), ('can_connect', lambda url: True)):
            patch = mock.patch.object(avk, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        clock = mock.patch.object(avk.time, 'monotonic', lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.is_awake = False

    def tab_call(self, method, **params):
        self.calls.append((method, params.get('url')) if 'url' in params else method)
        return {'identifier': '7', 'result': {'value': '{"isAwake": %s, "logo": "", "background": ""}' % str(self.is_awake).lower()}}

    def watch(self, idle):
        self.idle = idle
        self.calls.clear()
        return avk.watch_screensaver()

    def test_start_page_is_loaded_before_the_wake_up_not_after(self):
        self.watch(61)
        self.assertIn(('Page.navigate', 'http://home/'), self.calls)
        self.assertTrue(avk.state['on_screensaver'])
        self.watch(62)
        self.assertNotIn(('Page.navigate', 'http://home/'), self.calls)
        self.watch(0)
        self.assertEqual(self.calls, ['Page.removeScriptToEvaluateOnNewDocument', 'Runtime.evaluate', 'reset timer'])
        self.assertFalse(avk.state['on_screensaver'] or avk.state['screensaver_active'])

    def test_idle_time_that_chromium_set_back(self):
        self.watch(61)
        with mock.patch.object(avk.input_activity, 'fds', {'event0': 1}), mock.patch.object(avk.input_activity, 'last', self.now - 60):
            self.watch(1)
            self.assertTrue(avk.state['screensaver_active'])
            avk.input_activity.last = self.now + 1
            self.watch(0)
            self.assertFalse(avk.state['screensaver_active'])

    def test_ended_by_the_page_itself(self):
        self.watch(61)
        self.is_awake = True
        self.watch(62)   # input that only the page has seen
        self.assertFalse(avk.state['screensaver_active'])
        self.is_awake = False
        self.watch(63)
        self.assertFalse(avk.state['screensaver_active'])   # not at once again
        self.now += 60
        self.watch(123)
        self.assertTrue(avk.state['screensaver_active'])

    def test_a_page_opened_remotely_stays(self):
        self.watch(61)
        avk.goto_url('http://other/')
        self.assertFalse(avk.state['on_screensaver'])
        self.watch(70)
        self.watch(0)
        self.assertEqual((self.calls, avk.state['wanted_url'], avk.state['screensaver_active']), ([], 'http://other/', False))

    def test_wpe_goes_back_to_the_loaded_page(self):
        avk.state['config']['browser_engine'] = 'wpe'
        self.watch(61)
        self.assertIn(('open', 'http://home/'), self.calls)
        self.watch(62)
        self.assertEqual(self.calls, [])
        self.now += avk.WPE_PAGE_SECONDS
        self.watch(72)
        self.assertTrue(avk.state['on_screensaver'])
        self.watch(0)
        self.assertEqual(self.calls, [('previous',), 'reset timer'])
        self.assertEqual(avk.state['wanted_url'], 'http://home/')


class Watchdog(unittest.TestCase):
    def setUp(self):
        avk.state['config'] = dict(avk.DEFAULT_CONFIG)
        avk.state.update(running=True, page_hangs=0, deaths=[], was_connected=True, wanted_url='http://a/', on_test_picture=False, on_screensaver=False, chrome_tab=mock.MagicMock())

    def pings(self, stalled, **config):
        avk.state['config'].update(config)
        avk.state['alive'] = time.monotonic() - stalled
        with mock.patch.object(avk.nodeapps, 'sd_notify') as notify, mock.patch.object(avk.threading, 'Thread') as thread, \
                mock.patch.object(avk.time, 'sleep', side_effect=lambda s: avk.state.update(running=False)):
            avk.init_watchdog_thread()
            thread.call_args.kwargs['target']()
        avk.state['running'] = True
        return notify.called

    def test_reports_only_while_it_gets_on(self):
        self.assertTrue(self.pings(0))
        self.assertFalse(self.pings(avk.HANG_SECONDS + 1))
        self.assertTrue(self.pings(avk.HANG_SECONDS + 1, watchdog=False))   # switched off: never ended

    def check(self, times):
        with mock.patch.object(avk, '_terminate_browser') as end, mock.patch.object(avk, '_launch_browser') as start:
            for _ in range(times):
                avk.restart_hung_page()
        return end.call_count, [c.args[0] for c in start.call_args_list]

    def test_page_that_hangs(self):
        self.assertEqual(self.check(20), (0, []))
        avk.state['chrome_tab'].call_method.side_effect = TimeoutError
        self.assertEqual(self.check(avk.PAGE_HANGS - 1), (0, []))
        self.assertEqual(self.check(1), (1, ['http://a/']))
        avk.state['config']['watchdog'] = False
        self.assertEqual(self.check(20), (0, []))

    def test_browser_that_cannot_be_connected_to(self):
        avk.state['chrome_tab'] = None   # a command found out before the watchdog
        self.assertEqual(self.check(avk.PAGE_HANGS), (1, ['http://a/']))
        avk.state['was_connected'] = False   # still starting, or without DevTools
        self.assertEqual(self.check(20), (0, []))

    def test_memory(self):
        avk.state.update(chrome_process=mock.MagicMock(), memory_restart=float('-inf'))
        with mock.patch.object(avk, 'restart_browser') as restart:
            for free, now, count in ((0.5, 0, 0), (0.05, 1, 1), (0.05, 60, 1), (0.05, avk.MEMORY_RETRY + 2, 2)):
                with mock.patch.object(avk, 'available_memory', return_value=free), mock.patch.object(avk.time, 'monotonic', return_value=now):
                    avk.limit_memory()
                self.assertEqual(restart.call_count, count)
        if os.path.exists('/proc/meminfo'):
            self.assertTrue(0 < avk.available_memory() < 1)

    def test_port_that_is_taken(self):
        tries, done = [], threading.Event()
        def listen():
            tries.append(1)
            if len(tries) < 3:
                raise OSError('Address already in use')
            done.set()
        with mock.patch.object(avk.time, 'sleep'):
            avk.keep_trying('OSC', listen)   # returns at once, so that the browser starts
            self.assertTrue(done.wait(5))
        self.assertEqual(len(tries), 3)

    def test_page_that_crashed(self):
        avk.on_page_crash()
        self.assertEqual(self.check(1), (1, ['http://a/']))


    def test_graphics_process_that_crashed(self):
        tab = avk.state['chrome_tab']
        avk.state.update(chrome_process=mock.MagicMock(pid=10), gpu_process=None, gpu_restart=float('-inf'), screensaver_overlay=False)
        def look(gpu):
            with mock.patch.object(avk, 'graphics_process', return_value=gpu), mock.patch.object(avk, 'is_graphics_process', side_effect=lambda pid: pid == gpu), mock.patch.object(avk, '_terminate_browser'), \
                    mock.patch.object(avk, '_launch_browser') as start:
                avk.recover_graphics()
            return [c.args[0] for c in start.call_args_list], [c.args[0] for c in tab.call_method.call_args_list]
        self.assertEqual(look(20), ([], []))
        self.assertEqual(look(20), ([], []))
        self.assertEqual(look(None), ([], []))   # being started
        self.assertEqual(look(21), (['http://a/'], []))
        self.assertEqual(look(22), ([], ['Page.reload']))   # only one new browser an hour
        avk.state['chrome_process'].pid = 11
        self.assertEqual(look(30), ([], ['Page.reload']))   # another browser: no crash

    def test_cache_is_emptied_when_it_is_full(self):
        folder = tempfile.mkdtemp()
        with open(os.path.join(folder, 'f_000001'), 'wb') as f:
            f.write(bytes(1000))
        avk.state.update(chrome_process=mock.MagicMock())
        for limit, want in ((1000, []), (999, ['Network.clearBrowserCache'])):
            avk.state['cache_check'] = float('-inf')
            with mock.patch.object(avk, 'CHROMIUM_CACHES', (folder, '/not/there')), mock.patch.object(avk, 'CACHE_MAX', limit):
                avk.limit_cache()
                avk.limit_cache()   # too soon
            self.assertEqual([c.args[0] for c in avk.state['chrome_tab'].call_method.call_args_list], want)


class OnTop(unittest.TestCase):
    def activated(self, *classes, on=True):
        """classes: from the back to the front"""
        avk.state['config'] = {'always_on_top': on}
        avk.state['chrome_tab'] = mock.MagicMock()
        def prop(name, *window):
            return ', '.join(f'0x{i}' for i in range(len(classes))) if name != 'WM_CLASS' else classes[int(window[1], 16)]
        with mock.patch.object(avk, 'x_property', prop), mock.patch.object(avk.subprocess, 'run') as run:
            avk.keep_on_top()
        return [c.args[0][2] for c in run.call_args_list]

    def test_only_when_something_else_is_in_front(self):
        self.assertEqual(self.activated('"xterm"', '"chromium", "Chromium"'), [])
        self.assertEqual(self.activated('"chromium", "Chromium"', '"xterm"'), ['0x0'])
        self.assertEqual(self.activated('"chromium", "Chromium"', '"onboard", "Onboard"'), [])
        self.assertEqual(self.activated('"xterm"'), [])
        self.assertEqual(self.activated('"chromium", "Chromium"', '"xterm"', on=False), [])


class Settings(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), 'config.yaml')
        with open(self.path, 'w') as f:
            f.write('web_pass: geheim\nreset_time: 60\n')
        spec = importlib.util.spec_from_file_location('real_nodeapps', os.path.join(os.path.dirname(avk.__file__), 'nodeapps.py'))
        self.apps = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.apps)

    def read(self):
        with open(self.path) as f:
            return avk.yaml.safe_load(f)

    def test_only_a_change_is_written(self):
        with mock.patch.dict(os.environ, AVAKIOSC_CONFIG=self.path), mock.patch.object(avk, 'nodeapps', self.apps):
            before = os.stat(self.path).st_ino
            avk.save_setting('reset_time', 60)
            avk.save_setting('test_mode', False)   # what it is without the setting
            self.assertEqual(os.stat(self.path).st_ino, before)
            avk.save_setting('test_mode', True)
        self.assertEqual(self.read(), {'web_pass': 'geheim', 'reset_time': 60, 'test_mode': True})

    def test_both_services_at_the_same_time(self):
        def change(key):
            for i in range(60):
                self.apps.change_config(self.path, {key: i})
        threads = [threading.Thread(target=change, args=(key,)) for key in 'abcd']
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(self.read(), {'web_pass': 'geheim', 'reset_time': 60, 'a': 59, 'b': 59, 'c': 59, 'd': 59})


class Cage(unittest.TestCase):
    def test_only_with_the_setting(self):
        for config, want in (({}, False), ({'display_server': 'wayland'}, True), ({'display_server': 'wayland', 'browser_engine': 'wpe'}, False)):
            avk.state['config'] = config
            self.assertIs(avk.on_wayland(), want)

    def test_outputs(self):
        self.assertEqual(avk.wayland_outputs('HDMI-A-1 "ENC 2092"\n  Enabled: yes\n  Modes:\n    1920x1200 px\nDSI-1 "x"\n  Enabled: no\n'), ['HDMI-A-1', 'DSI-1'])


if __name__ == '__main__':
    unittest.main(warnings='ignore')
