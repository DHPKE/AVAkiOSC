"""Pointer, touch, keyboard and Cage settings of the Linux kiosk: python3 test/kiosk_input_test.py"""
import os, sys, tempfile, time, types, unittest
from unittest import mock

for name in ('pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server', 'pychrome', 'websocket', 'nodeapps'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].ThreadingOSCUDPServer = type('Server', (), {})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
os.environ['LOGS_DIRECTORY'] = tempfile.mkdtemp()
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
    def run_with(self, protocol, reachable):
        tab = mock.MagicMock()
        tab.call_method.return_value = {'result': {'value': protocol}}
        avk.state.update(chrome_tab=tab, wanted_url='http://localhost:3001/x')
        with mock.patch.object(avk, 'can_connect', return_value=reachable), mock.patch.object(avk, 'wait_for_local_url', return_value=reachable):
            avk.recover_error_page()
        return [c.kwargs.get('url') or c.kwargs.get('expression')[:12] for c in tab.call_method.call_args_list]

    def test_good_page_is_left_alone(self):
        self.assertEqual(self.run_with('http:', True), ['location.pro'])

    def test_black_until_the_server_answers(self):
        self.assertEqual(self.run_with('chrome-error:', False), ['location.pro', 'document.doc'])
        self.assertEqual(self.run_with('chrome-error:', True), ['location.pro', 'document.doc', 'http://localhost:3001/x'])

    def test_node_red_before_its_page_exists(self):
        import http.server, threading
        class Handler(http.server.BaseHTTPRequestHandler):
            status = 404
            def do_GET(self):
                self.send_response(Handler.status); self.end_headers()
            def log_message(self, *args): pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}/dashboard'
        for protocol, pending in (('chrome-error:', False), ('http:', True)):   # after an error; opened too early
            tab = mock.MagicMock()
            tab.call_method.return_value = {'result': {'value': protocol}}
            avk.state.update(chrome_tab=tab, wanted_url=url, page_pending=pending)
            navigated = lambda: any(c.args[0] == 'Page.navigate' for c in tab.call_method.call_args_list)
            Handler.status = 404
            avk.recover_error_page()
            self.assertFalse(navigated(), protocol)
            Handler.status = 200
            avk.recover_error_page()
            self.assertTrue(navigated(), protocol)
            self.assertFalse(avk.state['page_pending'])
        server.shutdown()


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


class Settings(unittest.TestCase):
    def test_only_a_change_is_written(self):
        path = os.path.join(tempfile.mkdtemp(), 'config.yaml')
        with open(path, 'w') as f:
            f.write('web_pass: geheim\nreset_time: 60\n')
        with mock.patch.dict(os.environ, AVAKIOSC_CONFIG=path), mock.patch.object(avk.nodeapps, 'write_config') as write:
            avk.save_setting('reset_time', 60)
            avk.save_setting('test_mode', False)   # what it is without the setting
            write.assert_not_called()
            avk.save_setting('test_mode', True)
            write.assert_called_once_with(path, {'web_pass': 'geheim', 'reset_time': 60, 'test_mode': True})


class Cage(unittest.TestCase):
    def test_only_with_the_setting(self):
        for config, want in (({}, False), ({'display_server': 'wayland'}, True), ({'display_server': 'wayland', 'browser_engine': 'wpe'}, False)):
            avk.state['config'] = config
            self.assertIs(avk.on_wayland(), want)

    def test_outputs(self):
        self.assertEqual(avk.wayland_outputs('HDMI-A-1 "ENC 2092"\n  Enabled: yes\n  Modes:\n    1920x1200 px\nDSI-1 "x"\n  Enabled: no\n'), ['HDMI-A-1', 'DSI-1'])


if __name__ == '__main__':
    unittest.main(warnings='ignore')
