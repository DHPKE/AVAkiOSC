"""What the Linux kiosk does when its browser does not start any more: python3 test/recovery_test.py"""
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
for name in ('pychrome', 'websocket', 'pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].BlockingOSCUDPServer = object
import avakiosc as avk

logging.disable(logging.CRITICAL)
CHROMIUM = "chromium --kiosk --remote-debugging-port={debug} '{url}'"


class Recovery(unittest.TestCase):
    """A clock of its own, and browsers that only exist here. Nothing is started, least of all this computer."""

    def setUp(self):
        self.now = 1000.0
        self.asked = []       # what was asked of root
        self.launches = 0
        self.exits = True     # the browser ends at once; else it runs on
        self.answers = False  # DevTools does
        self.slow = 0         # seconds from the start until it does
        self.hangs = False    # it does, but its page does not
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = os.path.join(folder.name, 'worked.json')
        saved = dict(avk.state)
        self.addCleanup(lambda: (avk.state.clear(), avk.state.update(saved)))
        avk.state.update(config={**avk.DEFAULT_CONFIG, 'browser_engine': 'chromium', 'watchdog': True, 'devtools_wait': 60},
                         running=True, browser_wanted=True, chrome_process=None, chrome_tab=None, was_connected=False,
                         tab_answered=False, start_confirmed=True, connected_since=None, failed_starts=0, failing_since=None, next_recovery=0, screen_restarted=False,
                         hardware_video=None, wanted_url='http://page/', stopped=False, deaths=[], reset_timer=None)
        self.command = CHROMIUM
        self.outputs = os.path.join(folder.name, 'drm')
        self.monitor('connected')
        for name, value in (('WORKED_FILE', self.file), ('MONITOR_STATES', os.path.join(self.outputs, 'card*-*', 'status')), ('RECOVER_TOOL', __file__), ('browser_command', lambda: self.command), ('_launch_browser', self.launch),
                            ('_connect_devtools', self.connect), ('schedule_auto_reset', lambda: None),
                            ('run_as_root', lambda *command: self.asked.append((self.now, command)))):
            patch = mock.patch.object(avk, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(avk.time, 'monotonic', lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)
        self.worked()

    def monitor(self, *states):
        for number, text in enumerate((*states, 'unknown')):
            name = 'card1-Writeback-1' if number == len(states) else f'card1-HDMI-A-{number + 1}'
            os.makedirs(os.path.join(self.outputs, name), exist_ok=True)
            with open(os.path.join(self.outputs, name, 'status'), 'w') as f:
                f.write(text + '\n')

    def worked(self, seconds=15.0):
        """This browser command has answered before, after so many seconds"""
        with open(self.file, 'w') as f:
            json.dump({'browser': avk.browser_key(), 'seconds': seconds}, f)

    def launch(self, url=None):
        self.launches += 1
        proc = mock.MagicMock(returncode=1)
        proc.poll.return_value = 1 if self.exits else None
        avk.state.update(chrome_process=proc, chrome_tab=None, launched=self.now)
        if self.answers and not self.exits:
            self.connect()

    def connect(self):
        if not self.answers or self.now - avk.state['launched'] < self.slow:
            raise ConnectionError('refused')
        tab = mock.MagicMock()
        if self.hangs:
            tab.call_method.side_effect = TimeoutError('hangs')
        else:
            avk.tab_answered()
        avk.state.update(chrome_tab=tab, was_connected=True)

    def watch(self, seconds):
        """The browser monitor: one look every 5 s"""
        for _ in range(int(seconds / 5)):
            self.now += 5
            try:
                avk.check_browser()
            except ConnectionError:
                pass
            finally:
                avk.restart_hung_page()

    def actions(self):
        return [command[-1] for _, command in self.asked]

    def test_a_browser_that_ends_at_once_is_started_again_and_again(self):
        self.watch(60)
        self.assertGreater(self.launches, 5)
        self.assertEqual(self.asked, [], 'a browser package may just be being replaced')

    def test_then_the_screen_then_the_device(self):
        self.watch(5 * 60)
        self.assertEqual(self.asked[0][1], (avk.RECOVER_TOOL, 'screen'))
        self.assertGreaterEqual(self.asked[0][0] - 1000, avk.SCREEN_AFTER)
        self.assertEqual(len(self.asked), 1)
        self.watch(10 * 60)
        self.assertEqual(self.actions(), ['screen', 'reboot'])
        self.assertGreaterEqual(self.asked[1][0] - self.asked[0][0], avk.RECOVERY_PAUSE)

    def test_when_root_refuses_it_goes_on_in_turns_and_slowly(self):
        self.watch(60 * 60)
        self.assertEqual(self.actions()[:4], ['screen', 'reboot', 'screen', 'reboot'])
        self.assertLessEqual(len(self.asked), 6)

    def test_a_browser_that_runs_but_never_answers_is_ended(self):
        self.exits = False
        self.watch(170)
        self.assertEqual(self.launches, 1)
        self.watch(60)
        self.assertEqual(self.launches, 2)
        self.watch(20 * 60)
        self.assertEqual(self.actions(), ['screen', 'reboot'])

    def test_a_slow_start_is_left_alone(self):
        self.exits = False
        self.watch(120)
        self.answers = True
        self.watch(60 * 60)
        self.assertEqual((self.launches, self.asked), (1, []))

    def test_a_long_devtools_wait_counts_twice(self):
        avk.state['config']['devtools_wait'] = 300
        self.exits = False
        self.watch(590)
        self.assertEqual(self.launches, 1)
        self.watch(30)
        self.assertEqual(self.launches, 2)

    def test_what_helped_is_forgotten(self):
        self.watch(4 * 60)
        self.assertEqual(self.actions(), ['screen'])
        self.exits, self.answers = False, True
        self.watch(5 * 60)
        self.assertIsNone(avk.state['failing_since'])
        self.assertEqual(self.actions(), ['screen', 'done'], 'and root forgets its count')
        avk._terminate_browser()
        self.exits, self.answers = True, False
        self.watch(4 * 60)
        self.assertEqual(self.actions(), ['screen', 'done', 'screen'], 'from the first step again')

    def test_a_short_answer_does_not_count_as_started(self):
        self.watch(60)
        self.exits, self.answers = False, True
        self.watch(30)
        self.assertIsNotNone(avk.state['failing_since'])

    def test_a_browser_that_answered_is_no_failed_start(self):
        """A page that takes the browser down has its own way out (url_after_crash)"""
        for _ in range(100):
            self.now += 20
            avk.state.update(chrome_process=mock.MagicMock(**{'poll.return_value': 1}), was_connected=True, tab_answered=True, connected_since=self.now - 10)
            avk.check_browser()
        self.assertEqual(self.asked, [])

    def test_not_with_the_watchdog_off(self):
        avk.state['config']['watchdog'] = False
        self.watch(30 * 60)
        self.exits = False
        launches = self.launches
        self.watch(30 * 60)
        self.assertEqual((self.asked, self.launches), ([], launches + 1))

    def test_not_for_a_command_that_never_answered(self):
        """Firefox, a port of somebody's own, or Google Chrome with its usual profile: the page is there all the same"""
        self.command, self.exits = "google-chrome-stable --remote-debugging-port={debug} '{url}'", False
        self.watch(60 * 60)
        self.assertEqual((self.launches, self.asked), (1, []))
        self.exits = True
        avk._terminate_browser()
        self.watch(60 * 60)
        self.assertEqual(self.asked, [], 'nor when it ends: a restart does not repair a wrong command')

    def test_another_port_is_another_command(self):
        avk.state['config']['debug_port'] = 9333
        self.exits = False
        self.watch(60 * 60)
        self.assertEqual((self.launches, self.asked), (1, []))

    def test_the_first_answer_is_noted(self):
        os.remove(self.file)
        self.exits, self.answers, self.slow = False, True, 200
        self.watch(10 * 60)
        self.assertEqual(self.launches, 1)
        self.assertAlmostEqual(avk.worked_after(), 200, delta=10)
        avk._terminate_browser()
        self.watch(10 * 60)
        self.assertEqual((self.launches, self.asked), (2, []), 'as slow as the first time: left alone')

    def test_a_damaged_note_counts_as_none(self):
        for text in ('', '[]', '{"browser": 1}', 'null', '{"browser": ["x"], "seconds": "y"}'):
            with open(self.file, 'w') as f:
                f.write(text)
            self.assertIsNone(avk.worked_after(), text)

    def test_a_browser_whose_page_never_answers(self):
        """Chromium itself still does, while its graphics hang"""
        self.exits, self.answers, self.hangs = False, True, True
        self.watch(40 * 60)
        self.assertEqual(self.actions()[:2], ['screen', 'reboot'])

    def test_root_is_told_once_that_the_browser_runs(self):
        avk.state['start_confirmed'] = False
        self.exits, self.answers = False, True
        self.watch(100)
        self.assertEqual(self.asked, [])
        self.watch(60 * 60)
        self.assertEqual(self.actions(), ['done'])

    def test_not_without_a_monitor(self):
        """Chromium on Cage waits for one. Seen on a Raspberry Pi whose monitor was unplugged for hours"""
        self.monitor('disconnected', 'disconnected')
        self.exits = False
        self.watch(5 * 60 * 60)
        self.assertEqual((self.launches, self.asked), (1, []))
        self.monitor('connected', 'disconnected')
        self.watch(170)
        self.assertEqual(self.launches, 1, 'it has its time from now on')
        self.answers = True
        self.watch(60 * 60)
        self.assertEqual((self.launches, self.asked), (1, []))
        self.assertLess(avk.worked_after(), 200, 'the hours of waiting are not its own')

    def test_nor_when_it_ends_without_one(self):
        self.monitor('disconnected')
        self.watch(60 * 60)
        self.assertEqual(self.asked, [])

    def test_a_monitor_that_does_not_help(self):
        self.monitor('disconnected')
        self.exits = False
        self.watch(60 * 60)
        self.monitor('connected')
        self.watch(40 * 60)
        self.assertEqual(self.actions()[:2], ['screen', 'reboot'])

    def test_an_output_that_does_not_know(self):
        for states, expected in ((['unknown'], False), (['disconnected', 'unknown'], False), (['disconnected'], True), ([], False)):
            shutil.rmtree(self.outputs)
            self.monitor(*states)
            self.assertEqual(avk.is_without_monitor(), expected, states)

    def test_not_for_wpe(self):
        avk.state['config']['browser_engine'] = 'wpe'
        self.watch(30 * 60)
        self.assertEqual(self.asked, [])

    def test_not_when_the_browser_is_missing(self):
        """Neither the screen nor a restart brings a program back"""
        def missing(url=None):
            raise FileNotFoundError('chromium')
        with mock.patch.object(avk, '_launch_browser', missing):
            for _ in range(500):
                self.now += 5
                self.assertRaises(FileNotFoundError, avk.check_browser)
        self.assertEqual(self.asked, [])

    def test_not_for_a_stopped_browser(self):
        avk.state['browser_wanted'] = False
        self.watch(30 * 60)
        self.assertEqual((self.launches, self.asked), (0, []))


if __name__ == '__main__':
    unittest.main()
