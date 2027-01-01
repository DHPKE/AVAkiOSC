"""A monitor that is connected later, for the Linux kiosk, without X: python3 test/monitor_test.py"""
import os, subprocess, sys, tempfile, unittest
from unittest import mock

for name in ('pychrome', 'websocket', 'pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].BlockingOSCUDPServer = object
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
import avakiosc as kiosk
import nodeapps

SCREEN = 'Screen 0: minimum 320 x 200, current 1920 x 1080, maximum 4096 x 4096\n'
MODES = '   1920x1080     60.00{}+  50.00    59.94\n   1280x720      60.00    50.00\n'
SIDES = '(normal left inverted right x axis y axis) 480mm x 270mm\n'
ON = SCREEN + 'HDMI-1 connected primary 1920x1080+0+0 ' + SIDES + MODES.format('*')
TURNED = ON.replace('1920x1080+0+0 (', '1080x1920+0+0 left (')
OFF = SCREEN + 'HDMI-1 connected primary ' + SIDES + MODES.format(' ')
GONE = SCREEN + 'HDMI-1 disconnected primary (normal left inverted right x axis y axis)\n'
GONE_BUT_ON = SCREEN + 'HDMI-1 disconnected primary 1920x1080+0+0 (normal left inverted right x axis y axis) 0mm x 0mm\n'
OTHER_MONITOR = SCREEN + 'HDMI-1 connected primary 1920x1080+0+0 ' + SIDES + '   1280x1024     60.02 +\n   1024x768      60.00\n'
NO_MODES = SCREEN + 'HDMI-1 connected primary ' + SIDES


class Monitor(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.calls, self.touch, self.screens, self.time = [], [], [ON], 0
        self.on_sleep = lambda: None
        self.config('normal')
        for target, name, value in ((kiosk, 'MONITOR_STATES', os.path.join(self.folder.name, 'card*-*', 'status')),
                                    (kiosk, 'config_path', lambda: os.path.join(self.folder.name, 'config.yaml')),
                                    (kiosk, 'on_wayland', lambda: False), (kiosk, 'browser_engine', lambda: 'chromium'),
                                    (kiosk.time, 'sleep', self.sleep), (kiosk.subprocess, 'check_output', self.query), (kiosk.subprocess, 'run', self.run_command),
                                    (nodeapps, 'apply_touch_rotation', self.touch.append)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        kiosk.state.update(config={}, running=True)

    def sleep(self, seconds):
        self.time += seconds
        self.on_sleep()

    def query(self, command, **options):
        self.assertEqual(command, ['xrandr', '--query'])
        self.calls.append('query')
        screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        if isinstance(screen, Exception):
            raise screen
        return screen

    def run_command(self, command, **options):
        self.calls.append(' '.join(command[1:]))
        return subprocess.CompletedProcess(command, 0, stderr='')

    def config(self, rotation):
        with open(os.path.join(self.folder.name, 'config.yaml'), 'w') as f:
            f.write(f'screen_rotation: {rotation}\n')

    def connect(self, output, text='connected'):
        os.makedirs(os.path.join(self.folder.name, output), exist_ok=True)
        with open(os.path.join(self.folder.name, output, 'status'), 'w') as f:
            f.write(text + '\n')

    def test_what_xrandr_has_to_do(self):
        for listing, options in ((GONE, None), (GONE_BUT_ON, None), (NO_MODES, None), ('', None),
                                 (OFF, '--output HDMI-1 --auto --rotate left'),
                                 (OTHER_MONITOR, '--output HDMI-1 --preferred --rotate left'),
                                 (GONE_BUT_ON + OFF.replace(SCREEN, '').replace('HDMI-1', 'DP-1'), '--output HDMI-1 --off --output DP-1 --auto --rotate left'),
                                 (OFF + TURNED.replace(SCREEN, '').replace('HDMI-1', 'DP-1'), []),   # one picture is enough
                                 (TURNED, []), (ON, '--output HDMI-1 --rotate left')):
            self.assertEqual(kiosk.picture_options(kiosk.read_outputs(listing), 'left'), options.split() if options else options, listing)

    def test_connected_later(self):
        self.connect('card0-HDMI-A-1', 'disconnected')
        known = kiosk.watch_monitors(None)
        self.assertEqual((known, self.calls), (set(), []))
        self.connect('card0-HDMI-A-1')
        self.screens = [OFF, ON]
        known = kiosk.watch_monitors(known)
        self.assertEqual(self.calls, ['query', '--output HDMI-1 --auto --rotate normal', 'query'])
        self.assertEqual(self.touch, [])
        for _ in range(100):   # and then it is left alone
            known = kiosk.watch_monitors(known)
        self.assertEqual(len(self.calls), 3)

    def test_a_screen_that_works_is_only_looked_at(self):
        self.connect('card0-HDMI-A-1')
        known = None
        for _ in range(20):
            self.connect('card0-HDMI-A-1', 'disconnected')
            known = kiosk.watch_monitors(known)
            self.connect('card0-HDMI-A-1')
            known = kiosk.watch_monitors(known)
        self.assertEqual(set(self.calls), {'query'})

    def test_gone_for_a_moment(self):
        self.connect('card0-HDMI-A-1', 'disconnected')
        self.on_sleep = lambda: self.connect('card0-HDMI-A-1')   # back before the three seconds are over
        self.screens = [OFF, ON]
        known = kiosk.watch_monitors({'card0-HDMI-A-1'})
        self.assertIsNone(known)
        known = kiosk.watch_monitors(known)
        self.assertEqual(known, {'card0-HDMI-A-1'})
        self.assertIn('--output HDMI-1 --auto --rotate normal', self.calls)

    def test_rotation_of_the_file_and_touch(self):
        self.connect('card0-HDMI-A-1')
        kiosk.state['config'] = {'screen_rotation': 'normal'}   # old: the WebAdmin saved another one since
        self.config('right')
        self.screens = [OFF, TURNED.replace('left (', 'right (')]
        kiosk.watch_monitors(None)
        self.assertIn('--output HDMI-1 --auto --rotate right', self.calls)
        self.assertEqual(self.touch, ['right'] * len(kiosk.TOUCH_DELAYS))

    def test_x_shows_it_but_not_turned(self):
        self.connect('card0-HDMI-A-1')
        self.config('left')
        self.screens = [ON, TURNED]
        kiosk.watch_monitors(None)
        self.assertEqual(self.calls, ['query', '--output HDMI-1 --rotate left', 'query'])
        self.assertEqual(self.touch, ['left'] * len(kiosk.TOUCH_DELAYS))

    def test_touch_fits_a_picture_that_cannot_be_turned(self):
        self.connect('card0-HDMI-A-1')
        self.config('left')
        self.screens = [OFF, OFF, OFF, ON]
        kiosk.watch_monitors(None)
        self.assertEqual([call for call in self.calls if call != 'query'][-1], '--output HDMI-1 --auto')
        self.assertEqual(self.touch, ['normal'] * len(kiosk.TOUCH_DELAYS))
        self.assertEqual(self.calls.count('query'), 4)

    def test_it_gives_up(self):
        self.connect('card0-HDMI-A-1')
        self.screens = [OFF]
        self.assertIsNone(kiosk.restore_picture())
        self.assertEqual(self.calls.count('query'), kiosk.MONITOR_TRIES)
        sets = [call for call in self.calls if call != 'query']
        self.assertEqual(len(sets), kiosk.MONITOR_SETS)
        self.assertEqual(sets[-1], '--output HDMI-1 --auto')   # perhaps it cannot be turned

    def test_x_is_not_there_yet(self):
        self.connect('card0-HDMI-A-1')
        self.screens = [subprocess.CalledProcessError(1, 'xrandr'), FileNotFoundError('xrandr'), NO_MODES, OFF, ON]
        self.assertEqual(kiosk.restore_picture(), 'normal')
        self.assertEqual(len(self.calls), 6)

    def test_unplugged_while_trying(self):
        self.connect('card0-HDMI-A-1')
        self.screens = [NO_MODES]
        self.on_sleep = lambda: self.connect('card0-HDMI-A-1', 'disconnected')
        self.assertIsNone(kiosk.restore_picture())
        self.assertEqual(self.calls, ['query'])

    def test_cage_only_needs_the_rotation(self):
        turns = []
        with mock.patch.object(kiosk, 'on_wayland', lambda: True), mock.patch.object(kiosk, 'apply_wayland_rotation', lambda: turns.append(1)):
            kiosk.monitor_connected()
            self.assertEqual(turns, [])
            self.config('left')
            kiosk.monitor_connected()
        self.assertEqual((turns, self.calls), ([1], []))

    def test_rotation(self):
        for text, rotation in (('left', 'left'), ('sideways', 'normal'), ('[', 'inverted')):   # the last is no YAML
            kiosk.state['config'] = {'screen_rotation': 'inverted'}
            self.config(text)
            self.assertEqual(kiosk.saved_rotation(), rotation)


if __name__ == '__main__':
    unittest.main()
