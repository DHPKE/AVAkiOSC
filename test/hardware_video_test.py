"""Video decoder of the device for the Linux kiosk, without a browser: python3 test/hardware_video_test.py"""
import os, sys, tempfile, unittest
from unittest import mock

for name in ('pychrome', 'websocket', 'pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].BlockingOSCUDPServer = object
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
import avakiosc as kiosk
import nodeapps


class HardwareVideo(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.helper = os.path.join(self.folder.name, 'video-decoder.so')
        open(self.helper, 'w').close()
        self.program = os.path.join(self.folder.name, 'chromium')
        self.update_browser('version 1')
        for target, name, value in ((kiosk, 'VIDEO_HELPER', self.helper), (kiosk, 'VIDEO_OFF_FILE', os.path.join(self.folder.name, 'x', 'off')),
                                    (kiosk, 'on_wayland', lambda: False), (kiosk, 'browser_engine', lambda: 'chromium'),
                                    (kiosk, 'video_helper_loads', lambda: True), (nodeapps, 'has_video_decoder', lambda: True),
                                    (kiosk, 'save_setting', lambda name, value: kiosk.state['config'].update({name: value}))):
            self.replace(target, name, value)
        kiosk.state.update(config={'chrome_cmd_template': f'{self.program} {{url}}'}, hardware_video=None, video_crashes=[], chrome_process=None, gpu_process=None)

    def replace(self, target, name, value):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def update_browser(self, text):
        with open(self.program, 'w') as f:
            f.write(text)
        os.chmod(self.program, 0o755)

    def problem(self):
        return kiosk.hardware_video_problem()

    def test_only_where_everything_is_there(self):
        self.assertIsNone(self.problem())
        for target, name, value, text in ((nodeapps, 'has_video_decoder', lambda: False, 'not supported'), (kiosk, 'on_wayland', lambda: True, 'not supported'),
                                          (kiosk, 'browser_engine', lambda: 'wpe', 'not supported'), (kiosk, 'video_helper_loads', lambda: False, 'does not fit'),
                                          (kiosk, 'VIDEO_HELPER', '/nowhere.so', 'missing')):
            with mock.patch.object(target, name, value):
                self.assertIn(text, self.problem())
        kiosk.state['config']['hardware_video'] = False
        self.assertEqual(self.problem(), 'switched off')

    def test_command(self):
        cmd, env = kiosk.add_hardware_video(['chromium', '--enable-features=A,B', '--kiosk', '--use-gl=egl', '--enable-features=C', 'http://x/--use-gl=a'], {'HOME': '/h'})
        self.assertEqual(cmd, ['chromium', f'--enable-features=A,B,C,{kiosk.VIDEO_FEATURES}', '--use-gl=angle', '--use-angle=gles-egl', '--kiosk', 'http://x/--use-gl=a'])
        self.assertEqual(env, {'HOME': '/h', 'LD_PRELOAD': self.helper})
        _, env = kiosk.add_hardware_video(['chromium'], None)
        self.assertEqual(env.get('PATH'), os.environ.get('PATH'))
        self.assertNotIn(self.helper, os.environ.get('LD_PRELOAD', ''))   # not for the apps

    def test_two_crashes_in_a_day_turn_it_off_until_the_next_browser(self):
        self.assertFalse(kiosk.video_crashed())   # decodes without it: not its fault
        kiosk.state['hardware_video'] = (kiosk.browser_version(), 0)
        clock = mock.patch.object(kiosk.time, 'monotonic')
        now = clock.start()
        self.addCleanup(clock.stop)
        for at, is_off in ((0, False), (25 * 3600, False), (26 * 3600, True)):
            now.return_value = at
            self.assertEqual(kiosk.video_crashed(), is_off, at)
        self.assertEqual(self.problem(), 'the browser crashed with it')
        self.update_browser('version 2.0')
        self.assertIsNone(self.problem())

    def test_the_version_that_crashed(self):
        kiosk.state['hardware_video'] = (kiosk.browser_version(), 0)
        self.update_browser('version 2.0')   # the old one still runs
        self.assertEqual([kiosk.video_crashed(), kiosk.video_crashed()], [False, True])
        self.assertIsNone(self.problem())

    def test_switch(self):
        with mock.patch.object(kiosk, 'restart_browser') as restart:
            kiosk.state.update(chrome_process=object(), hardware_video=(kiosk.browser_version(), 0))
            kiosk.video_crashed(), kiosk.video_crashed()
            kiosk.state['hardware_video'] = None
            kiosk.set_hardware_video(True)   # is on already: neither a new try nor a restart
            self.assertEqual((restart.call_count, self.problem()), (0, 'the browser crashed with it'))
            kiosk.set_hardware_video(False)
            self.assertEqual((restart.call_count, self.problem()), (0, 'switched off'))
            kiosk.set_hardware_video(True)
            self.assertEqual((restart.call_count, self.problem()), (1, None))
            kiosk.state['hardware_video'] = (kiosk.browser_version(), 0)
            kiosk.set_hardware_video(False)
            self.assertEqual(restart.call_count, 2)
            kiosk.state['hardware_video'] = None
            with mock.patch.object(kiosk, 'browser_engine', lambda: 'wpe'):
                kiosk.set_hardware_video(True)
            self.assertEqual(restart.call_count, 2)

    def test_browser_that_ends_right_after_the_start(self):
        kiosk.state.update(running=True, browser_wanted=True)
        with mock.patch.object(kiosk, '_terminate_browser'), mock.patch.object(kiosk, '_launch_browser') as launch, mock.patch.object(kiosk.time, 'monotonic') as clock:
            for now, start, crashes in ((1000, 900, 1), (5000, 1000, 1), (5010, 5000, 0)):
                clock.return_value = now
                kiosk.state.update(chrome_process=mock.Mock(pid=1, returncode=5), hardware_video=('version', start))
                kiosk.check_browser()
                self.assertEqual(len(kiosk.state['video_crashes']), crashes)
            self.assertEqual(launch.call_count, 3)
        self.assertTrue(os.path.exists(kiosk.VIDEO_OFF_FILE))

    def test_crash_before_the_first_check(self):
        kiosk.state.update(chrome_process=mock.Mock(pid=1), chrome_tab=object(), gpu_restart=float('-inf'), hardware_video=('version', 0))
        with mock.patch.object(kiosk, 'restart_browser') as restart, mock.patch.object(kiosk, 'is_graphics_process', lambda pid: False), \
             mock.patch.object(kiosk, 'graphics_process') as gpu:
            for pid in (None, 10, 11):   # not there yet, there, another one after the crash
                gpu.return_value = pid
                kiosk.find_graphics_process()
            self.assertEqual(kiosk.state['gpu_process'], (1, 10))
            kiosk.recover_graphics()
            self.assertEqual((restart.call_count, len(kiosk.state['video_crashes'])), (1, 1))

    def test_without_a_place_for_the_file(self):
        kiosk.state['hardware_video'] = (kiosk.browser_version(), 0)
        with mock.patch.object(kiosk, 'VIDEO_OFF_FILE', '/proc/none/off'):
            self.assertEqual([kiosk.video_crashed(), kiosk.video_crashed()], [False, True])
        self.assertEqual(self.problem(), 'switched off')

    def test_graphics_process_crashes(self):
        browser = mock.Mock(pid=1)
        kiosk.state.update(chrome_process=browser, chrome_tab=object(), gpu_process=(1, 10), gpu_restart=float('-inf'), hardware_video=(kiosk.browser_version(), 0), screensaver_overlay=False)
        with mock.patch.object(kiosk, 'restart_browser') as restart, mock.patch.object(kiosk, 'tab_command') as reload, \
             mock.patch.object(kiosk, 'is_graphics_process', lambda pid: False), mock.patch.object(kiosk, 'graphics_process') as gpu:
            for pid in (11, 12):
                gpu.return_value = pid
                kiosk.recover_graphics()
            self.assertEqual((restart.call_count, reload.call_count, self.problem()), (2, 0, 'the browser crashed with it'))


@unittest.skipUnless(sys.platform == 'linux', 'needs ld.so')
class HelperLoads(unittest.TestCase):
    def test_a_file_that_does_not_fit(self):
        with tempfile.NamedTemporaryFile(suffix='.so') as f:
            f.write(b'not a library')
            f.flush()
            with mock.patch.object(kiosk, 'VIDEO_HELPER', f.name):
                self.assertFalse(kiosk.video_helper_loads())


if __name__ == '__main__':
    unittest.main()
