"""Go2 motion client and drive loop against a fake HTTP server imitating the Jetson contract."""
import importlib.util
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from tracebot.providers import go2_motion  # noqa: E402
from tracebot.providers.go2_motion import Go2MotionClient, Go2MotionError, load_settings, move_body  # noqa: E402
from tracebot.providers.go2_motion_fake import FakeGo2Bridge  # noqa: E402

spec = importlib.util.spec_from_file_location('go2_vlm_drive', ROOT / 'scripts/go2_vlm_drive.py')
drive_script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drive_script)

MOVING = {'/stand', '/stand_down', '/sit', '/rise_sit', '/move'}
FORWARD = '{"action": "forward", "amount": 0.3, "reason": "clear"}'


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeGo2Bridge()
        self.addCleanup(self.bridge.close)
        self.client = Go2MotionClient(self.bridge.url, self.bridge.token)

    def moving_requests(self):
        return [path for path in self.bridge.paths() if path in MOVING]


class SettingsTests(unittest.TestCase):
    def test_token_required_and_url_defaults(self):
        missing = {'GO2_BRIDGE_CONFIG': '/nonexistent/go2.env'}
        with self.assertRaises(Go2MotionError):
            load_settings(missing)
        self.assertEqual(load_settings(dict(missing, GO2_BRIDGE_TOKEN='t')), (go2_motion.DEFAULT_URL, 't'))
        self.assertEqual(load_settings(dict(missing, GO2_BRIDGE_TOKEN='t', GO2_MOTION_URL='http://h:1')),
                         ('http://h:1', 't'))

    def test_config_file_is_a_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'go2.env'
            path.write_text('GO2_MOTION_URL=http://file:2\nexport GO2_BRIDGE_TOKEN="from-file"\n')
            env = {'GO2_BRIDGE_CONFIG': str(path)}
            self.assertEqual(load_settings(env), ('http://file:2', 'from-file'))
            self.assertEqual(load_settings(dict(env, GO2_BRIDGE_TOKEN='from-env'))[1], 'from-env')

    def test_move_body_takes_exactly_one_finite_axis(self):
        self.assertEqual(move_body(forward_m=0.2), {'forward_m': 0.2})
        self.assertEqual(move_body(turn_deg=-30, wait=False), {'turn_deg': -30, 'wait': False})
        for kwargs in [{}, {'forward_m': 1, 'left_m': 1}, {'forward_m': float('nan')},
                       {'turn_deg': float('inf')}, {'left_m': '0.2'}, {'forward_m': True}]:
            with self.assertRaises(ValueError, msg=kwargs):
                move_body(**kwargs)


class ClientTests(BridgeCase):
    def test_health_needs_no_token_everything_else_does(self):
        anonymous = Go2MotionClient(self.bridge.url, 'wrong')
        self.assertEqual(anonymous.health(), {'ok': True})
        for call in (anonymous.state, anonymous.frame, anonymous.stand, anonymous.stop,
                     lambda: anonymous.move(forward_m=0.2)):
            with self.assertRaises(Go2MotionError) as caught:
                call()
            self.assertEqual(caught.exception.status, 401)
        self.assertNotIn('wrong', str(caught.exception))

    def test_state_and_frame(self):
        state = self.client.state()
        self.assertEqual(state['motion']['active'], False)
        self.assertIn('body_height', state['state'])
        jpeg, age = self.client.frame()
        self.assertEqual(jpeg[:2], b'\xff\xd8')
        self.assertAlmostEqual(age, 0.05)

    def test_posture_endpoints(self):
        self.assertEqual(self.client.stand()['action'], 'stand')
        self.assertEqual(self.client.stand_down()['action'], 'stand_down')
        self.client.sit(); self.client.rise_sit()
        self.assertEqual(self.moving_requests(), ['/stand', '/stand_down', '/sit', '/rise_sit'])

    def test_blocking_move_result_and_body(self):
        result = self.client.move(forward_m=0.2)
        self.assertEqual((result['axis'], result['target'], result['ok'], result['reason'], result['clamped']),
                         ('forward_m', 0.2, True, 'reached', False))
        self.assertEqual(self.bridge.requests[-1], ('POST', '/move', {'forward_m': 0.2}))
        self.assertEqual(self.client.move(turn_deg=-30)['target'], -30)
        self.assertEqual(self.client.move(left_m=-0.1)['axis'], 'left_m')

    def test_over_limit_is_clamped_not_rejected(self):
        self.bridge.time_scale = 0.01
        result = self.client.move(turn_deg=200)
        self.assertEqual((result['target'], result['clamped'], result['ok']), (90.0, True, True))
        self.assertEqual(self.client.move(forward_m=-5)['target'], -1.0)

    def test_invalid_move_never_reaches_the_server(self):
        with self.assertRaises(ValueError):
            self.client.move(forward_m=0.2, turn_deg=10)
        self.assertEqual(self.bridge.requests, [])

    def test_stop_cancels_a_blocking_move(self):
        self.bridge.time_scale = 5.0
        results = []
        worker = threading.Thread(target=lambda: results.append(self.client.move(forward_m=1.0)))
        worker.start()
        time.sleep(0.2)
        with self.assertRaises(Go2MotionError) as busy:
            self.client.move(turn_deg=10)
        self.assertEqual(busy.exception.status, 409)
        started = time.monotonic()
        self.client.stop()
        worker.join(timeout=3)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual((results[0]['ok'], results[0]['reason']), (False, 'stopped'))

    def test_non_blocking_move_is_polled_through_state(self):
        self.bridge.time_scale = 0.5
        self.client.move(forward_m=0.3, wait=False)
        self.assertEqual(self.bridge.requests[-1][2], {'forward_m': 0.3, 'wait': False})
        self.assertTrue(self.client.state()['motion']['active'])
        final = self.client.wait_idle(interval=0.05)
        self.assertEqual(final['motion']['last']['reason'], 'reached')

    def test_503_is_surfaced(self):
        self.bridge.state_available = False
        self.bridge.camera_available = False
        for call in (self.client.state, self.client.frame, lambda: self.client.move(forward_m=0.2)):
            with self.assertRaises(Go2MotionError) as caught:
                call()
            self.assertEqual(caught.exception.status, 503)

    def test_unreachable_server_raises(self):
        with self.assertRaises(Go2MotionError) as caught:
            Go2MotionClient('http://127.0.0.1:9', 't', timeout=0.5).health()
        self.assertIsNone(caught.exception.status)

    def test_client_has_no_heartbeat(self):
        self.assertFalse(hasattr(self.client, 'heartbeat'))
        self.assertFalse(hasattr(self.client, 'wait'))


class DecisionTests(unittest.TestCase):
    def test_maps_to_exactly_one_axis(self):
        parse = drive_script.parse_decision
        self.assertEqual(parse(FORWARD)['move'], {'forward_m': 0.3})
        self.assertEqual(parse('{"action": "turn_left", "amount": 20}')['move'], {'turn_deg': 20.0})
        self.assertEqual(parse('{"action": "turn_right", "amount": 20}')['move'], {'turn_deg': -20.0})
        self.assertIsNone(parse('{"action": "stop", "amount": 0, "reason": "blocked"}')['move'])

    def test_rejects_everything_else(self):
        for text in ['[]', 'x', '{"action": "back", "amount": 1}', '{"action": "forward", "amount": 0}',
                     '{"action": "forward", "amount": -1}', '{"action": "forward", "amount": "1"}',
                     '{"action": "forward", "amount": NaN}', '{"action": "forward", "amount": true}',
                     '{"forward_m": 1}']:
            with self.assertRaises(ValueError, msg=text):
                drive_script.parse_decision(text)


class DriveLoopTests(BridgeCase):
    def run_drive(self, answers, steps, **kwargs):
        answers = iter(answers)
        records = []
        finished = drive_script.drive(self.client, lambda jpeg: next(answers), steps,
                                      record=records.append, **kwargs)
        return finished, records

    def test_each_step_is_frame_then_move(self):
        finished, records = self.run_drive([FORWARD, '{"action": "turn_right", "amount": 30, "reason": ""}'],
                                           2, auto=True)
        self.assertTrue(finished)
        self.assertEqual(self.bridge.paths(), ['/frame', '/move', '/frame', '/move'])
        self.assertEqual([body for _, path, body in self.bridge.requests if path == '/move'],
                         [{'forward_m': 0.3}, {'turn_deg': -30.0}])
        self.assertTrue(all(record['result']['ok'] for record in records))

    def test_invalid_output_and_model_stop_send_no_move(self):
        finished, records = self.run_drive(
            ['garbage', '{"action": "stop", "amount": 0, "reason": "blocked"}', FORWARD], 3, auto=True)
        self.assertTrue(finished)
        self.assertEqual(self.moving_requests(), [])
        self.assertEqual(len(records), 2)

    def test_stale_frame_is_not_acted_on(self):
        self.bridge.frame_age_s = 9.0
        self.run_drive([FORWARD], 1, auto=True)
        self.assertEqual(self.moving_requests(), [])

    def test_operator_must_confirm_without_auto(self):
        self.run_drive([FORWARD, FORWARD], 2, confirm=lambda prompt: 'n')
        self.assertEqual(self.moving_requests(), [])
        self.run_drive([FORWARD], 1, confirm=lambda prompt: 'y')
        self.assertEqual(self.moving_requests(), ['/move'])

    def test_dry_run_sends_nothing_that_moves(self):
        finished, _ = self.run_drive([FORWARD, FORWARD], 2, dry_run=True, auto=True)
        self.assertTrue(finished)
        self.assertEqual(self.bridge.paths(), ['/frame', '/frame'])

    def test_loop_ends_when_move_is_not_ok(self):
        self.bridge.time_scale = 5.0
        threading.Timer(0.2, self.client.stop).start()
        finished, records = self.run_drive(['{"action": "forward", "amount": 1, "reason": ""}', FORWARD],
                                           2, auto=True)
        self.assertFalse(finished)
        self.assertEqual(records[-1]['result']['reason'], 'stopped')
        self.assertEqual(self.moving_requests(), ['/move'])


class MainTests(BridgeCase):
    def run_main(self, *argv, answers=(FORWARD,) * 9, interrupt=False):
        answers = iter(answers)

        def ask(jpeg, *args, **kwargs):
            if interrupt:
                raise KeyboardInterrupt
            return next(answers)

        env = {'GO2_MOTION_URL': self.bridge.url, 'GO2_BRIDGE_TOKEN': self.bridge.token,
               'GO2_BRIDGE_CONFIG': '/nonexistent/go2.env'}
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', env), \
                patch.object(drive_script, 'ask_qwen', ask), redirect_stdout(io.StringIO()) as out:
            code = drive_script.main(list(argv) + ['--log-dir', directory])
            logged = ''.join(path.read_text() for path in Path(directory).iterdir())
        self.assertNotIn(self.bridge.token, out.getvalue() + logged)
        return code

    def test_stand_and_sit_map_to_stand_and_stand_down(self):
        self.assertEqual(self.run_main('--stand', '--sit', '--auto', '--steps', '1'), 0)
        self.assertEqual(self.bridge.paths(), ['/stand', '/frame', '/move', '/stand_down'])

    def test_dry_run_with_all_flags_sends_no_moving_request(self):
        self.assertEqual(self.run_main('--dry-run', '--stand', '--sit', '--auto', '--steps', '2'), 0)
        self.assertEqual(self.bridge.paths(), ['/frame', '/frame'])

    def test_http_error_ends_loop_and_sends_stop(self):
        self.bridge.state_available = False  # /move answers 503
        self.assertEqual(self.run_main('--auto', '--sit', '--steps', '3'), 1)
        self.assertEqual(self.bridge.paths(), ['/frame', '/move', '/stop'])

    def test_move_not_ok_sends_stop_and_skips_stand_down(self):
        self.bridge.time_scale = 5.0
        threading.Timer(0.2, self.client.stop).start()
        answers = ('{"action": "forward", "amount": 1, "reason": ""}', FORWARD)
        self.assertEqual(self.run_main('--auto', '--sit', '--steps', '2', answers=answers), 1)
        self.assertEqual(self.bridge.paths(), ['/frame', '/move', '/stop', '/stop'])

    def test_ctrl_c_sends_stop(self):
        self.assertEqual(self.run_main('--auto', '--steps', '2', interrupt=True), 130)
        self.assertEqual(self.bridge.paths(), ['/frame', '/stop'])

    def test_ctrl_c_in_dry_run_sends_nothing(self):
        self.assertEqual(self.run_main('--dry-run', '--steps', '2', interrupt=True), 130)
        self.assertEqual(self.bridge.paths(), ['/frame'])


if __name__ == '__main__':
    unittest.main()
