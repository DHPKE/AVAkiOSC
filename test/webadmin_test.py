"""The HTTP interface of the Linux kiosk, without its services and root tools: python3 test/webadmin_test.py (needs Flask)"""
import gc, http.client, io, json, os, socket, struct, subprocess, sys, tempfile, threading, time, unittest
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = tempfile.TemporaryDirectory()
CONFIG = os.path.join(FOLDER.name, 'config.yaml')
for variable, value in (('AVAKIOSC_CONFIG', CONFIG), ('AVAKIOSC_BASE', os.path.join(FOLDER.name, 'base')),
                        ('HOME', FOLDER.name), ('XDG_RUNTIME_DIR', os.path.join(FOLDER.name, 'run'))):
    os.environ[variable] = value
os.makedirs(os.environ['XDG_RUNTIME_DIR'])
with open(CONFIG, 'w') as f:
    f.write('web_user: a\nweb_pass: b\n')
sys.path.insert(0, os.path.join(HERE, '..', 'app'))
try:
    import webadmin
    import nodeapps
except ImportError:
    webadmin = None

PNG = b'\x89PNG\r\n\x1a\n' + bytes(20)


@unittest.skipUnless(webadmin, 'needs Flask')
class Case(unittest.TestCase):
    def setUp(self):
        self.sent, self.tools, self.restarts, self.systemctl = [], [], [], []
        self.active = True
        self.config()
        self.patch(webadmin, 'send_osc', lambda command, *args: self.sent.append((command, *args)))
        self.patch(webadmin, 'run_root_tool', self.root_tool)
        self.patch(webadmin, 'restart_avakiosc_service', lambda: self.restarts.append(1))
        self.patch(webadmin, 'get_service_restarts', lambda: 2)
        self.patch(webadmin, 'is_clock_synchronized', lambda: True)
        self.patch(webadmin, 'get_ip_addresses', lambda: ['192.0.2.7'])
        self.patch(webadmin, 'is_chrome_active', lambda cfg: self.active)
        self.patch(webadmin, 'read_browser_version', lambda cfg, program: '148')
        self.patch(webadmin, 'is_video_decoder_used', lambda: True)
        self.patch(webadmin, 'is_onboard_running', lambda: False)
        self.patch(webadmin, 'start_onboard', lambda: self.tools.append('onboard'))
        self.patch(webadmin, 'stop_onboard', lambda: self.tools.append('no onboard'))
        self.patch(webadmin, 'can_block_input', lambda: True)
        self.patch(webadmin, 'has_keyboard', lambda cfg: webadmin.has_x11(cfg))
        self.patch(webadmin, 'devtools', self.no_browser)
        self.patch(webadmin, 'MDNS_FILES', {kind: os.path.join(FOLDER.name, kind) for kind in ('osc', 'http')})
        self.patch(nodeapps, '_systemctl', self.fake_systemctl)
        self.patch(nodeapps, '_port_in_use', lambda port: False)
        self.patch(nodeapps, 'has_video_decoder', lambda: False)
        webadmin._cache.clear()
        webadmin._browser_names.clear()
        self.client = webadmin.app.test_client()

    def tearDown(self):
        nodeapps.shutil.rmtree(nodeapps.APPS_DIR, ignore_errors=True)
        self.state_file(None)

    def patch(self, target, name, value):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def root_tool(self, tool, *args):
        self.tools.append((os.path.basename(tool), *args))
        return '{"interfaces": [], "trial": null}'

    def fake_systemctl(self, *args, check=True):
        self.systemctl.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

    def no_browser(self, cfg, what):
        raise OSError('no browser')

    def config(self, **values):
        self.settings = dict({'web_user': 'a', 'web_pass': 'b'}, **values)
        if os.path.exists(CONFIG + '.last'):   # a new device, not one whose file lost a setting
            os.remove(CONFIG + '.last')
        with open(CONFIG, 'w') as f:
            yaml.safe_dump(self.settings, f)

    def saved(self):
        with open(CONFIG) as f:
            return yaml.safe_load(f)

    def state_file(self, content):
        path = os.path.join(os.environ['XDG_RUNTIME_DIR'], 'avakiosc-state.json')
        if content is None:
            if os.path.exists(path):
                os.remove(path)
            return
        with open(path, 'w') as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def app(self, name, page='/dash', port=3001, autostart=True):
        os.makedirs(os.path.join(nodeapps.APPS_DIR, name))
        nodeapps._write_meta(name, {'port': port, 'page': page, 'status': 'ready', 'autostart': autostart})
        os.makedirs(nodeapps._work_dir(name), exist_ok=True)
        with open(os.path.join(nodeapps._work_dir(name), 'spec.json'), 'w') as f:
            json.dump({'page': ''}, f)   # nothing was found

    def call(self, method, path, body=None, status=200, auth=('a', 'b'), **options):
        if body is not None:
            options['data'] = body if isinstance(body, (bytes, str)) else json.dumps(body)
        answer = self.client.open(path, method=method, auth=auth, **options)
        self.assertEqual(answer.status_code, status, f'{method} {path} {body!r}: {answer.text[:300]}')
        return answer.json if answer.is_json else answer

    def post(self, path, body=None, status=200, **options):
        return self.call('POST', path, body, status, **options)

    def refused(self, path, body, text=None, status=400):
        before = self.saved()
        error = self.post(path, body, status)['error']
        if text:
            self.assertEqual(error, text, body)
        self.assertEqual((self.sent, self.tools, self.saved()), ([], [], before), body)
        return error

    def command(self, cmd, **params):
        self.sent.clear()
        self.post('/api/command', {'cmd': cmd, 'params': params})
        return self.sent


class Status(Case):
    KEYS = ('version platform browser active url screen home start_mode start_url start_app reset_time reset_interval mdns_name mdns '
            'hostname ip_addresses osc_port udp_text_port web_port hide_cursor disable_touch disable_keyboard test_mode always_on_top '
            'launch_at_login watchdog hardware_video hardware_video_active crashes restarts needs_signature ntp_server '
            'clock_synchronized reload_schedules screensaver_enabled screensaver_timeout screensaver_interval node_apps_enabled features').split()

    def test_every_key_with_what_counts(self):
        status = self.call('GET', '/api/status')
        self.assertEqual([key for key in self.KEYS if key not in status], [])
        self.assertEqual((status['version'], status['platform'], status['browser']), (nodeapps.VERSION, 'kiosk', 'Chromium 148'))
        self.assertEqual((status['reset_time'], status['reset_interval'], status['crashes'], status['restarts']), (0, 0, 2, 2))
        self.assertEqual((status['watchdog'], status['launch_at_login'], status['screensaver_enabled'], status['test_mode']), (True, True, True, False))
        self.assertEqual((status['hostname'], status['mdns_name']), (socket.gethostname().split('.')[0],) * 2)
        self.assertEqual(status['ip_addresses'], ['192.0.2.7'])
        self.assertEqual(status['features']['launch_at_login'], 'This device always starts AVAkiOSC')
        self.assertEqual(status['features']['quit'], 'This device always runs AVAkiOSC')
        self.assertEqual(status['features']['hardware_video'], 'The browser decides this by itself here')
        self.assertEqual((status['features']['always_on_top'], status['features']['keyboard']), (True, True))

    def test_no_secrets_and_the_other_keys_of_the_file(self):
        self.config(hmac_secret='s', browser_profile='pi', allowed_ips='192.0.2.1, 192.0.2.2')
        for path in ('/api/status', '/api/config'):
            answer = self.call('GET', path)
            self.assertEqual([key for key in ('web_pass', 'hmac_secret') if key in answer], [], path)
            self.assertEqual((answer['browser_profile'], answer['allowed_ips']), ('pi', ['192.0.2.1', '192.0.2.2']))
        self.assertTrue(self.call('GET', '/api/status')['needs_signature'])

    def test_features_of_the_browsers(self):
        no_browser = 'Not available with the browser of this device'
        for values, expected in (({'display_server': 'wayland'}, {'always_on_top': 'There are no other windows on this device', 'keyboard': no_browser, 'hide_cursor': True}),
                                 ({'browser_engine': 'wpe'}, {'always_on_top': 'There are no other windows on this device', 'keyboard': no_browser, 'hide_cursor': no_browser})):
            self.config(**values)
            found = self.call('GET', '/api/status')['features']
            self.assertEqual({key: found[key] for key in expected}, expected)
        self.config()
        webadmin.has_keyboard = lambda cfg: False
        webadmin.can_block_input = lambda: False
        found = self.call('GET', '/api/status')['features']
        self.assertEqual(found['keyboard'], 'Not installed, because no touchscreen was connected')
        self.assertEqual(found['disable_touch'], 'The system of this device is too old for this')

    def shown(self):
        status = self.call('GET', '/api/status')
        return status['url'], status['screen']

    def test_screen_from_the_kiosk_service(self):
        self.state_file({'url': 'http://example/page', 'screen': 'test'})
        self.assertEqual(self.shown(), ('http://example/page', 'test'))
        self.state_file({'url': 'file:///opt/avakiosc/app/player.html?http%3A%2F%2Fs%2Fx.m3u8', 'screen': 'page'})
        self.assertEqual(self.shown(), ('http://s/x.m3u8', 'page'))
        self.active = False   # left over from a crash
        self.assertEqual(self.shown(), (None, None))

    def test_screen_from_the_browser_without_the_file(self):
        self.config(start_url='http://home/')
        for page, expected in (('http://a/', ('http://a/', 'page')), ('about:blank', ('about:blank', 'black')),
                               ('data:text/html,x', (None, 'test')), ('file:///o/screensaver.html?x=1', ('http://home/', 'screensaver'))):
            webadmin.devtools = lambda cfg, what, page=page: [{'type': 'page', 'url': page}]
            webadmin._cache.clear()
            self.assertEqual(self.shown(), expected, page)
        self.state_file('{"url": ')   # half written
        self.assertEqual(self.shown()[1], 'screensaver')

    def test_what_is_slow_is_not_asked_every_time(self):
        calls = []
        webadmin.get_service_restarts = lambda: calls.append(1) or 0
        self.call('GET', '/api/status'), self.call('GET', '/api/status')
        self.assertEqual(len(calls), 1)


class Login(Case):
    def test_a_file_without_a_login_lets_nobody_in(self):
        for text in ('start_url: http://a/\n', 'web_user: admin\n', 'web_user: admin\nweb_pass:\n', 'web_pass: changeme\n'):
            if os.path.exists(CONFIG + '.last'):   # a file that never had a login, not one that lost it
                os.remove(CONFIG + '.last')
            with open(CONFIG, 'w') as f:
                f.write(text)
            self.call('GET', '/api/status', status=401, auth=('admin', 'changeme'))
            self.call('GET', '/api/status', status=401, auth=('admin', 'None'))

    def test_an_empty_file_lets_nobody_in(self):
        open(CONFIG, 'w').close()
        self.call('GET', '/api/status', status=401, auth=('admin', 'changeme'))

    def test_a_damaged_file_does_not_quote_the_password(self):
        if os.path.exists(CONFIG + '.last'):
            os.remove(CONFIG + '.last')
        with open(CONFIG, 'w') as f:
            f.write('web_pass: "secret-word\n')
        with self.assertLogs('avakiosc', 'ERROR') as log:
            self.call('GET', '/api/status', status=401, auth=('a', 'b'))
        self.assertNotIn('secret-word', '\n'.join(log.output))

    def test_a_damaged_file_is_replaced_by_the_last_good_one(self):
        self.call('GET', '/api/status')
        with open(CONFIG, 'w') as f:
            f.write('web_pass: [')
        with self.assertLogs('avakiosc', 'ERROR'):
            self.call('GET', '/api/status')
        self.assertEqual(self.saved(), self.settings)

    def test_errors_are_json(self):
        self.assertIn('error', self.call('GET', '/api/status', status=401, auth=('a', 'no')))
        self.assertEqual(self.call('GET', '/api/nothing', status=404), {'error': 'Not found'})
        answer = self.client.get('/api/command', auth=('a', 'b'))
        self.assertEqual((answer.status_code, answer.json['error'], 'POST' in answer.headers['Allow']), (405, 'This address does not take GET', True))
        webadmin.get_ip_addresses = lambda: 1 / 0
        with self.assertLogs(webadmin.app.logger, 'ERROR'):
            self.assertEqual(self.call('GET', '/api/status', status=500), {'error': 'Something went wrong on the device'})

    def test_other_sites(self):
        self.post('/api/command', {'cmd': 'home'}, 403, headers={'Origin': 'http://elsewhere'})
        self.post('/api/command', {'cmd': 'home'}, headers={'Origin': 'http://localhost'})
        self.assertEqual(self.sent, [('home',)])


class Commands(Case):
    def test_what_is_sent(self):
        self.app('house')
        for cmd, params, sent in (('home', {}, ('home',)), ('goto', {}, ('goto',)), ('goto', {'url': 'example.com'}, ('goto', 'http://example.com')),
                                  ('start', {'url': ''}, ('start',)), ('restart', {'url': None}, ('restart',)), ('stop', {}, ('stop',)),
                                  ('reload', {}, ('reload',)), ('clear', {}, ('clear',)), ('status', {}, ('status',)),
                                  ('app', {'name': 'house'}, ('app', 'house')), ('set_reset_time', {'seconds': '60'}, ('set_reset_time', 60)),
                                  ('hide_cursor', {}, ('hide_cursor', 1)), ('test_mode', {'value': 'off'}, ('test_mode', 0)),
                                  ('disable_touch', {'value': None}, ('disable_touch', 1)), ('launch_at_login', {}, None)):
            self.assertEqual(self.command(cmd, **params), [sent] if sent else [], (cmd, params))
        self.post('/api/command', {'cmd': 'home', 'params': None})

    def test_refused_before_anything_is_sent(self):
        self.app('none', page='')
        for body, text in (('{', 'The request is not valid JSON'), ('[]', 'The request must be a JSON object'), ('', 'The request is not valid JSON'),
                           ({}, 'cmd must be a string'), ({'cmd': 'dance'}, 'Unknown command: dance'), ({'cmd': 'reload_config'}, 'Unknown command: reload_config'),
                           ({'cmd': 'home', 'params': []}, 'params must be an object'), ({'cmd': 'goto', 'params': {'url': 'ftp://x'}}, None),
                           ({'cmd': 'goto', 'params': {'url': 5}}, None), ({'cmd': 'start', 'params': {'url': 'rtsp://x'}}, None),
                           ({'cmd': 'app', 'params': {'name': 'gone'}}, None), ({'cmd': 'app', 'params': {'name': 'none'}}, None),
                           ({'cmd': 'app'}, 'app needs the name of an app'), ({'cmd': 'set_reset_time'}, 'set_reset_time needs a whole number of seconds'),
                           ({'cmd': 'set_reset_time', 'params': {'seconds': 5.5}}, None),
                           ({'cmd': 'quit_app'}, 'This device always runs AVAkiOSC'),
                           ({'cmd': 'launch_at_login', 'params': {'value': 0}}, 'This device always starts AVAkiOSC')):
            self.refused('/api/command', body, text)

    def test_what_the_device_does_not_have(self):
        self.config(display_server='wayland')
        self.refused('/api/command', {'cmd': 'always_on_top'}, 'There are no other windows on this device')
        self.assertEqual(self.command('always_on_top', value=0), [('always_on_top', 0)])
        self.assertEqual(self.command('hardware_video'), [('hardware_video', 1)])   # on already, as on every such device

    def test_watchdog_is_saved_here(self):
        self.assertEqual(self.command('watchdog', value=0), [('reload_config',)])
        self.assertIs(self.saved()['watchdog'], False)
        self.command('watchdog')
        self.assertIs(self.saved()['watchdog'], True)

    def test_restart_app_takes_the_apps_with_it(self):
        order, done = [], threading.Event()
        webadmin.restart_avakiosc_service = lambda: (order.append('kiosk'), done.set())
        patch = mock.patch.object(nodeapps, 'restart_autostart', lambda: order.append('apps'), create=True)
        with patch:
            self.command('restart_app')
            self.assertTrue(done.wait(5))
        self.assertEqual((order, self.sent), (['apps', 'kiosk'], []))

    def test_sync_ntp_answers_the_result(self):
        self.command('sync_ntp')
        self.assertEqual(self.tools, [('avakiosc-ntp', 'sync')])

        def fail(tool, *args):
            raise nodeapps.AppError('No network')
        webadmin.run_root_tool = fail
        self.assertEqual(self.post('/api/command', {'cmd': 'sync_ntp'}, 400), {'error': 'No network'})


class Config(Case):
    def test_get(self):
        self.app('house')
        self.config(start_app='house')
        answer = self.call('GET', '/api/config')
        self.assertEqual((answer['start_page'], answer['reset_time'], answer['screensaver_timeout'], answer['web_user']), ('/dash', 0, 120, 'a'))
        self.sent.clear()
        self.post('/api/config', answer | {'start_url': 'http://a/'})   # what came may go back
        self.assertEqual(self.saved()['web_user'], 'a')
        self.assertEqual(self.restarts, [])

    def test_saved_and_told_to_the_service(self):
        self.config(start_url='http://a/')
        self.post('/api/config', {'reset_time': 60, 'screensaver_timeout': 30, 'watchdog': False, 'hide_cursor': True,
                                  'reload_schedules': [{'time': '08:00', 'enabled': True}], 'mdns_name': ' Foyer '})
        saved = self.saved()
        self.assertEqual((saved['reset_time'], saved['screensaver_timeout'], saved['watchdog'], saved['hide_cursor'], saved['mdns_name']),
                         (60, 30, False, True, 'Foyer'))
        self.assertEqual((self.sent, self.restarts), ([('reload_config',)], []))

    def test_the_page_changes_only_with_the_home_page(self):
        self.config(start_url='http://a/')
        self.post('/api/config', {'start_mode': 'website', 'start_url': 'http://a/'})
        self.assertNotIn(('home',), self.sent)
        self.sent.clear()
        self.post('/api/config', {'start_url': 'b.example'})
        self.assertEqual((self.saved()['start_url'], self.sent), ('http://b.example', [('reload_config',), ('home',)]))
        self.sent.clear()
        self.post('/api/config', {'start_url': 'http://c/', 'test_mode': True})
        self.assertEqual(self.sent, [('test_mode', 1), ('reload_config',)])
        self.sent.clear()
        self.post('/api/config', {'start_url': 'http://d/'})
        self.assertEqual(self.sent, [('reload_config',)])
        self.sent.clear()
        self.post('/api/config', {'test_mode': False, 'start_url': 'http://e/', 'hardware_video': False})
        self.assertEqual(self.sent, [('test_mode', 0), ('reload_config',), ('home',)])
        self.assertIs(self.saved()['hardware_video'], False)

    def test_the_black_page_stays_when_the_home_page_changes(self):
        self.app('house')
        self.config(start_url='http://a/', node_apps_enabled=True)
        self.state_file({'url': 'about:blank', 'screen': 'black'})
        self.addCleanup(self.state_file, None)
        self.post('/api/config', {'start_url': 'http://b/'})
        self.post('/api/apps/house/home')
        self.assertNotIn(('home',), self.sent)
        self.config(start_url='about:blank')   # looks like the black page, but it is the home page
        self.sent.clear()
        self.post('/api/config', {'start_url': 'http://c/'})
        self.assertEqual(self.sent, [('reload_config',), ('home',)])
        self.state_file({'url': None, 'screen': None})
        self.sent.clear()
        self.post('/api/config', {'start_url': 'http://d/'})
        self.assertEqual(self.sent, [('reload_config',)])   # saving does not open a closed browser

    def test_app_at_the_start(self):
        self.app('house', page='')
        self.app('old', port=3002)
        self.config(start_mode='app', start_app='old', node_apps_enabled=True)
        self.refused('/api/config', {'start_mode': 'app', 'start_app': 'house'}, 'house has no page. Enter one, such as /dashboard')
        self.refused('/api/config', {'start_mode': 'app', 'start_app': 'house', 'start_page': 'x'}, 'The page has to start with / or http://')
        self.refused('/api/config', {'start_mode': 'app', 'start_app': ''}, 'Choose an app')
        self.post('/api/config', {'start_mode': 'app', 'start_app': 'house', 'start_page': '/p', 'start_url': ''})
        self.assertEqual((self.saved()['start_app'], nodeapps.page('house'), nodeapps._read_meta('old')['autostart']), ('house', '/p', False))
        self.assertEqual(self.sent, [('reload_config',), ('home',)])

    def test_one_wrong_value_changes_nothing(self):
        self.app('house', autostart=False)
        self.config(node_apps_enabled=True)
        good = {'start_mode': 'app', 'start_app': 'house', 'start_page': '/new', 'reset_time': 5, 'ntp_server': 'time.example'}
        for wrong in ({'reset_time': -1}, {'reset_time': '60'}, {'reset_time': True}, {'reset_time': 10 ** 12}, {'screensaver_timeout': 9},
                      {'screensaver_interval': 4}, {'watchdog': 'true'}, {'test_mode': 1}, {'mdns_name': 'x' * 41}, {'mdns_name': 'a\nb'},
                      {'mdns_name': 5}, {'ntp_server': '-x'}, {'ntp_server': 5}, {'reload_schedules': [{'time': '25:00'}]},
                      {'reload_schedules': [{'time': '08:00', 'days': 3}]}, {'start_mode': 'other'}, {'start_url': 'ftp://x', 'start_mode': 'website'},
                      {'start_url': 5}, {'launch_at_login': False}, {'kiosk': False}, {'web_pass': 'x'}, {'web_port': 1}, {'colour': 'red'}):
            self.refused('/api/config', good | wrong)
            self.assertEqual((nodeapps.page('house'), nodeapps._read_meta('house')['autostart']), ('/dash', False), wrong)
        for body in ('{', '[1]', ''):
            self.refused('/api/config', body)

    def test_ntp_failure_saves_nothing(self):
        self.app('house', autostart=False)
        self.config(node_apps_enabled=True)

        def fail(tool, *args):
            raise nodeapps.AppError('Not allowed')
        webadmin.run_root_tool = fail
        self.refused('/api/config', {'ntp_server': 'time.example', 'start_mode': 'app', 'start_app': 'house'}, 'Not allowed')
        self.assertFalse(nodeapps._read_meta('house')['autostart'])

    def test_what_the_device_does_not_have(self):
        self.config(browser_engine='wpe')
        self.refused('/api/config', {'hide_cursor': True}, 'Not available with the browser of this device')
        self.refused('/api/config', {'always_on_top': True, 'reset_time': 9}, 'There are no other windows on this device')
        self.post('/api/config', {'hide_cursor': False, 'always_on_top': False, 'launch_at_login': True, 'hardware_video': True})


class Device(Case):
    def test_input(self):
        self.post('/api/input', {'disable_touch': True})
        self.assertEqual((self.saved()['disable_touch'], self.sent), (True, [('disable_touch', 1)]))
        self.sent.clear()
        webadmin.can_block_input = lambda: False
        self.config()
        self.refused('/api/input', {'disable_touch': True}, 'The system of this device is too old for this')
        self.refused('/api/input', {'hide_cursor': 1})

    def test_keyboard(self):
        self.assertEqual(self.call('GET', '/api/keyboard')['reason'], None)
        self.post('/api/keyboard', {'enabled': True})
        self.assertEqual(self.tools, ['onboard'])
        self.tools.clear()
        self.config(display_server='wayland')
        answer = self.call('GET', '/api/keyboard')
        self.assertEqual((answer['available'], answer['reason']), (False, 'Not available with the browser of this device'))
        self.refused('/api/keyboard', {'enabled': True}, 'Not available with the browser of this device')
        self.post('/api/keyboard', {'enabled': False})

    def test_rotation(self):
        turned = []
        self.patch(webadmin, 'apply_wayland_rotation', lambda cfg, rotation: turned.append(rotation))
        self.config(display_server='wayland')
        self.assertEqual(self.post('/api/screen', {'rotation': 'left'}), {'ok': True})
        self.assertEqual((turned, self.sent, self.restarts, self.saved()['screen_rotation']), (['left'], [('reload_config',)], [], 'left'))

        def fail(cfg, rotation):
            raise OSError('no wlr-randr')
        webadmin.apply_wayland_rotation = fail
        self.assertIn('warning', self.post('/api/screen', {'rotation': 'right'}))
        self.assertEqual(self.restarts, [1])
        self.config(browser_engine='wpe')
        self.sent.clear()
        self.post('/api/screen', {'rotation': 'inverted'})
        self.assertEqual((self.sent, self.restarts), ([('reload_config',), ('restart',)], [1]))
        self.sent.clear()
        self.refused('/api/screen', {'rotation': ['left']})

    def test_wlr_randr(self):
        runs = []
        self.patch(webadmin.subprocess, 'check_output', lambda command, env, **options: 'HDMI-A-1 "x"\n  Enabled: yes\nDP-1 "y"\n')
        self.patch(webadmin.subprocess, 'run', lambda command, env, **options: runs.append((command[2], command[4], env['WAYLAND_DISPLAY'], 'DISPLAY' in env)))
        webadmin.apply_wayland_rotation({}, 'left')
        self.assertEqual(runs, [('HDMI-A-1', '90', 'wayland-0', False), ('DP-1', '90', 'wayland-0', False)])

    def test_network(self):
        self.post('/api/network', {'connection': 'eth0', 'mode': 'auto'})
        self.assertEqual(self.tools, [('avakiosc-network', 'try', 'eth0', 'auto')])

    def test_pictures(self):
        self.post('/api/screensaver/backgrounds', PNG)
        name = self.call('GET', '/api/screensaver')['backgrounds'][0]
        self.call('DELETE', f'/api/screensaver/backgrounds/{name}')
        self.assertEqual(self.post('/api/screensaver/logo', PNG + bytes(webadmin.MAX_PICTURE_BYTES), 413),
                         {'error': 'The picture is too large, 20 MB at most'})


class Apps(Case):
    def setUp(self):
        super().setUp()
        self.uploads = []
        self.config(node_apps_enabled=True, start_url='http://website/')

        def install(source, filename, name=None, port=None, is_roomwire=False):
            self.uploads.append((source.read(), filename, name, port, is_roomwire))
            return {'name': name or 'x', 'port': port or 3001, 'replaced': False}
        self.patch(nodeapps, 'install_upload', install)

    def test_upload_as_body_and_as_form(self):
        answer = self.post('/api/apps?filename=a.tgz&name=house&port=3005&kind=roomwire', b'a=1&b=2', content_type='application/x-www-form-urlencoded')
        self.assertEqual(answer, {'ok': True, 'name': 'house', 'port': 3005, 'replaced': False})
        self.post('/api/apps?filename=flows.json', b'[]', content_type='application/octet-stream')
        self.call('POST', '/api/apps', status=200, data={'file': (io.BytesIO(b'data'), 'b.tgz'), 'port': '', 'name': ''})
        self.assertEqual(self.uploads, [(b'a=1&b=2', 'a.tgz', 'house', 3005, True), (b'[]', 'flows.json', None, None, False),
                                        (b'data', 'b.tgz', None, None, False)])

    def test_upload_refused(self):
        self.refused('/api/apps?filename=a&port=x', b'1', 'The port must be a number')
        self.refused('/api/apps?filename=a', b'', 'The file is empty')
        self.refused('/api/apps', b'', 'The file is empty')
        self.config()
        self.refused('/api/apps?filename=a', b'1', 'Apps are switched off')
        self.patch(webadmin, 'MAX_UPLOAD_BYTES', 10)
        self.refused('/api/apps?filename=a', bytes(11), status=413)
        self.assertEqual(self.uploads, [])

    def test_routes(self):
        done = []
        for name in ('reinstall', 'start', 'set_autostart', 'install_runtime', 'apply_enabled'):
            self.patch(nodeapps, name, lambda *args, name=name: done.append((name, *args)))
        for path, body in (('x/retry', None), ('x/reinstall', None), ('x/start', None), ('x/autostart', {'enabled': 'false'}),
                           ('-/runtime', None), ('runtime', None), ('-/enabled', {'enabled': True}), ('enabled', {'enabled': True})):
            self.post(f'/api/apps/{path}', body)
        self.assertEqual(done, [('reinstall', 'x'), ('reinstall', 'x'), ('start', 'x'), ('set_autostart', 'x', False),
                                ('install_runtime',), ('install_runtime',), ('apply_enabled', True), ('apply_enabled', True)])
        self.assertEqual(self.post('/api/apps/x/dance', status=404), {'error': 'Not found'})
        self.post('/api/apps/x/start', '{', 400)

    def test_the_kiosk_hears_of_the_apps_switch(self):
        self.patch(nodeapps, 'apply_enabled', lambda enabled: None)
        self.post('/api/apps/-/enabled', {'enabled': False})
        self.assertEqual((self.saved()['node_apps_enabled'], self.sent), (False, [('reload_config',)]))

    def test_load_at_start_needs_a_page(self):
        self.app('house', autostart=False)

        def no_page(name, page=None):
            raise nodeapps.AppError('This app has no page. Enter one under Data')
        self.patch(nodeapps, 'url', no_page)
        self.refused('/api/apps/house/home', None, 'This app has no page. Enter one under Data')
        self.assertEqual((self.saved().get('start_app'), self.sent), (None, []))

    def test_load_at_start_without_a_restart(self):
        self.app('house', autostart=False)
        self.post('/api/apps/house/home')
        self.assertEqual((self.saved()['start_app'], self.sent, self.restarts), ('house', [('reload_config',), ('home',)], []))
        self.sent.clear()
        self.post('/api/apps/house/home', {'enabled': False})
        self.assertEqual((self.saved()['start_mode'], self.sent), ('website', [('reload_config',)]))
        self.config(node_apps_enabled=True, test_mode=True)
        self.sent.clear()
        self.post('/api/apps/house/home')
        self.assertEqual(self.sent, [('reload_config',)])


class Update(Case):
    def setUp(self):
        super().setUp()
        self.manifest = {'app': 'avakiosc', 'version': '9.9.9', 'notes_url': 'https://example.invalid/n', 'files': {'kiosk': {}}}
        self.status = {'state': 'idle'}
        self.failure = None
        tool = os.path.join(FOLDER.name, 'avakiosc-update')
        open(tool, 'w').close()
        self.patch(webadmin, 'UPDATE_TOOL', tool)
        self.patch(webadmin, 'UPDATE_RECORD', FOLDER.name)
        self.patch(webadmin, 'run_update_tool', self.update_tool)
        if os.path.exists(webadmin.update_check_file()):
            os.remove(webadmin.update_check_file())

    def update_tool(self, command):
        if command == 'check' and self.failure:
            raise nodeapps.AppError(self.failure)
        return json.dumps(self.manifest if command == 'check' else self.status)

    def test_nothing_is_asked_by_itself(self):
        self.failure = 'asked'
        answer = self.call('GET', '/api/update')
        self.assertEqual(answer, {
            'version': nodeapps.VERSION, 'latest': None, 'available': False, 'notes_url': None,
            'download_url': 'https://github.com/DHPKE/AvaScanPorts/releases/tag/updates', 'checked_at': None,
            'state': 'idle', 'progress': None, 'error': None, 'updated_from': None, 'can_install': True,
            'needs_confirmation': None})

    def test_check(self):
        answer = self.post('/api/update/check')
        self.assertEqual((answer['latest'], answer['available'], answer['error'], answer['state']), ('9.9.9', True, None, 'idle'))
        self.assertTrue(answer['checked_at'].startswith('20'))
        self.failure = 'github.com cannot be reached. Is this device connected to the internet?'
        answer = self.post('/api/update/check')
        self.assertEqual((answer['latest'], answer['error'], answer['state']), ('9.9.9', self.failure, 'idle'))

    def test_install(self):
        self.post('/api/update/install', {'version': '9.9.9'}, status=400)   # not known yet
        self.post('/api/update/check')
        for body in ({'version': '9.9.8'}, {}, {'version': None}):
            self.post('/api/update/install', body, status=400)
        self.assertEqual(self.tools, [])
        self.assertEqual(self.post('/api/update/install', {'version': '9.9.9'}), {'ok': True})
        self.assertEqual(self.tools, [('avakiosc-update', 'start')])
        self.status = {'state': 'downloading', 'progress': 40, 'at': time.time()}
        self.assertEqual(self.post('/api/update/install', {'version': '9.9.9'}, status=400),
                         {'error': 'An update is already running'})
        answer = self.call('GET', '/api/update')
        self.assertEqual((answer['state'], answer['progress'], answer['error']), ('downloading', 40, None))

    def test_start_refused_after_a_warning_of_sudo(self):
        self.post('/api/update/check')

        def refuse(tool, *args):
            raise nodeapps.AppError('sudo: unable to resolve host kiosk\nAn update is already running')
        self.patch(webadmin, 'run_root_tool', refuse)
        self.assertEqual(self.post('/api/update/install', {'version': '9.9.9'}, status=400),
                         {'error': 'An update is already running'})

    def test_not_higher(self):
        self.manifest['version'] = nodeapps.VERSION
        self.assertFalse(self.post('/api/update/check')['available'])
        self.post('/api/update/install', {'version': nodeapps.VERSION}, status=400)

    def test_no_package_for_the_kiosk(self):
        self.manifest['files'] = {'win-x64': {}}
        why = 'There is no package of 9.9.9 for this device yet'
        self.assertEqual(self.post('/api/update/check')['can_install'], why)
        self.assertEqual(self.post('/api/update/install', {'version': '9.9.9'}, status=400), {'error': why})

    def test_device_that_cannot(self):
        self.patch(webadmin, 'UPDATE_RECORD', os.path.join(FOLDER.name, 'none'))
        why = self.call('GET', '/api/status')['features']['update']
        self.assertIn('get-avakiosc.sh', why)
        self.post('/api/update/check')
        self.assertEqual(self.post('/api/update/install', {'version': '9.9.9'}, status=400), {'error': why})
        self.patch(webadmin, 'UPDATE_TOOL', os.path.join(FOLDER.name, 'gone'))
        self.assertIn('get-avakiosc.sh --update', self.call('GET', '/api/update')['can_install'])
        self.assertEqual(self.tools, [])

    def test_result(self):
        self.status = {'state': 'done', 'from': '0.3.0', 'to': nodeapps.VERSION, 'at': time.time()}
        answer = self.call('GET', '/api/update')
        self.assertEqual((answer['state'], answer['updated_from'], answer['error']), ('done', '0.3.0', None))
        self.status = {'state': 'failed', 'from': nodeapps.VERSION, 'to': '9.9.9', 'error': 'The new version did not start',
                       'at': time.time()}
        answer = self.call('GET', '/api/update')
        self.assertEqual((answer['state'], answer['error'], answer['updated_from']), ('failed', 'The new version did not start', None))
        answer = self.post('/api/update/check')   # until the next check
        self.assertEqual((answer['state'], answer['error']), ('idle', None))
        self.status['at'] = time.time() - 90000   # at most a day
        os.remove(webadmin.update_check_file())
        self.assertEqual(self.call('GET', '/api/update')['state'], 'idle')

    def test_login_and_other_sites(self):
        for method, path in (('GET', '/api/update'), ('POST', '/api/update/check'), ('POST', '/api/update/install')):
            self.call(method, path, status=401, auth=None)
        for path in ('/api/update/check', '/api/update/install'):
            self.post(path, {}, status=403, headers={'Origin': 'http://elsewhere.invalid'})


class TooLarge(Case):
    """The real server: a body that is too large is refused before it is sent"""

    def test_refused_before_the_body(self):
        from werkzeug.serving import make_server
        server = make_server('127.0.0.1', 0, webadmin.app, threaded=True, request_handler=webadmin.RequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for extra in ('Expect: 100-continue\r\n', ''):
            with socket.create_connection(('127.0.0.1', server.port), timeout=10) as s:
                s.sendall(f'POST /api/apps HTTP/1.1\r\nHost: x\r\nContent-Length: {2 * 1024 ** 3}\r\n{extra}\r\n'.encode())
                answer = http.client.HTTPResponse(s)
                answer.begin()
                self.assertEqual((answer.status, json.load(answer)), (413, {'error': 'Upload too large (max 1024 MB)'}))


class OpenFiles(Case):
    """The real server: nothing stays open after those who hang up early, also without a password"""

    def setUp(self):
        super().setUp()
        from werkzeug.serving import make_server
        self.server = make_server('127.0.0.1', 0, webadmin.app, threaded=True, request_handler=webadmin.RequestHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def pollers(self):
        found = 0
        for fd in os.listdir('/proc/self/fd'):
            try:
                found += 'eventpoll' in os.readlink(f'/proc/self/fd/{fd}')
            except OSError:
                pass
        return found

    @unittest.skipUnless(os.path.isdir('/proc/self/fd'), 'Linux only')
    def test_early_hang_ups(self):
        gc.disable()   # it would hide some of them
        self.addCleanup(gc.enable)
        before = self.pollers()
        for _ in range(150):
            with socket.create_connection(('127.0.0.1', self.server.port), timeout=10) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))   # a reset, not a goodbye
                s.sendall(b'GET / HTTP/1.1\r\nHost: x\r\n\r\n')
                s.recv(20)
        time.sleep(0.5)
        self.assertEqual(self.pollers(), before)

    def test_own_check(self):
        self.assertTrue(webadmin.is_answering(f'http://127.0.0.1:{self.server.port}/'))
        self.assertFalse(webadmin.is_answering('http://127.0.0.1:1/'))


class RunningPrograms(unittest.TestCase):
    def check(self, function, *args, commands):
        with mock.patch.object(webadmin, 'running_commands', lambda: iter(commands)):
            return function(*args)

    def test_video_decoder_in_use(self):
        option = b'--enable-features=Other,AcceleratedVideoDecoder,PreferV4L2VideoAcceleration'
        used = lambda command: self.check(webadmin.is_video_decoder_used, commands=[[b'init', b''], command])
        self.assertTrue(used([b'/usr/lib/chromium/chromium', b'--kiosk', option, b'']))
        self.assertTrue(used([b'/usr/lib/chromium/chromium --kiosk ' + option + b' --type=gpu-process', b'']))
        self.assertFalse(used([b'/usr/lib/chromium/chromium --kiosk --enable-features=Other --type=gpu-process', b'']))
        self.assertFalse(used([b'']))

    def test_script_is_found_by_its_name(self):
        running = lambda command: self.check(webadmin.is_running, 'onboard', commands=[[b''], command])
        self.assertTrue(running([b'/usr/bin/python3', b'/usr/bin/onboard', b'']))
        self.assertTrue(running([b'/usr/bin/onboard', b'']))
        self.assertFalse(running([b'nano', b'/usr/bin/onboard', b'']))


if __name__ == '__main__':
    unittest.main()
