"""Go2 instruction agent against the fake bridge with scripted model replies."""
import json
from pathlib import Path
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from tracebot.providers import go2_agent  # noqa: E402
from tracebot.providers.go2_agent import Go2Agent, Refused, command_for, parse_decision  # noqa: E402
from tracebot.providers.go2_motion import Go2MotionClient  # noqa: E402
from tracebot.providers.go2_motion_fake import FakeGo2Bridge  # noqa: E402

MOVING = {'/stand', '/stand_down', '/sit', '/rise_sit', '/move'}


def reply(action, amount=0, success=True):
    return json.dumps({'observation': '관찰', 'target_visible': True, 'action': action, 'amount': amount,
                       'success': success, 'reason': '이유'})


class DecisionTests(unittest.TestCase):
    def test_parse_accepts_schema_and_rejects_the_rest(self):
        self.assertEqual(parse_decision(reply('forward', 0.3))['amount'], 0.3)
        self.assertEqual(parse_decision(reply('sit', 5))['amount'], 0.0)
        for text in ['x', '[]', reply('jump', 1), reply('forward', 0), reply('forward', -1),
                     '{"action": "forward", "amount": "1"}', '{"action": "turn_left", "amount": NaN}']:
            with self.assertRaises(ValueError, msg=text):
                parse_decision(text)

    def test_invalid_success_cannot_complete_task(self):
        decision = json.loads(reply('done'))
        for value in ('false', 1, None):
            with self.assertRaises(ValueError):
                parse_decision(json.dumps(dict(decision, success=value)))
        del decision['success']
        with self.assertRaises(ValueError):
            parse_decision(json.dumps(decision))

    def test_commands_map_to_one_request_with_harness_caps(self):
        standing = lambda action, amount=0: command_for({'action': action, 'amount': amount}, 'standing')
        self.assertEqual((standing('forward', 0.3)['path'], standing('forward', 0.3)['body']), ('/move', {'forward_m': 0.3}))
        self.assertEqual(standing('forward', 3)['body'], {'forward_m': go2_agent.MAX_FORWARD_M})
        self.assertTrue(standing('forward', 3)['clamped_by_harness'])
        self.assertEqual(standing('turn_left', 20)['body'], {'turn_deg': 20.0})
        self.assertEqual(standing('turn_right', 80)['body'], {'turn_deg': -go2_agent.MAX_TURN_DEG})
        self.assertEqual(standing('sit')['path'], '/sit')
        self.assertEqual(standing('lie_down')['path'], '/stand_down')
        self.assertEqual(command_for({'action': 'stand', 'amount': 0}, 'lying')['path'], '/stand')
        self.assertEqual(command_for({'action': 'stand', 'amount': 0}, 'sitting')['path'], '/rise_sit')

    def test_posture_rules_refuse_instead_of_sending(self):
        for action, posture in [('forward', 'lying'), ('turn_left', 'sitting'), ('sit', 'lying'),
                                ('stand', 'standing'), ('lie_down', 'lying')]:
            with self.assertRaises(Refused, msg=(action, posture)):
                command_for({'action': action, 'amount': 1}, posture)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeGo2Bridge(time_scale=0.02)
        self.addCleanup(self.bridge.close)
        self.client = Go2MotionClient(self.bridge.url, self.bridge.token)
        self.events = []

    def agent(self, replies, **kwargs):
        replies = iter(replies)
        self.prompts = []

        def ask(system, user, jpeg):
            self.prompts.append(user)
            return next(replies)
        return Go2Agent(self.client, ask, self.events.append, **kwargs)

    def moving(self):
        return [(path, body) for _, path, body in self.bridge.requests if path in MOVING]

    def types(self):
        return [event['type'] for event in self.events]

    def test_full_instruction_reaches_target_and_sits(self):
        agent = self.agent([reply('stand'), reply('turn_left', 20), reply('forward', 0.4), reply('sit'), reply('done')],
                           auto=True)
        self.assertEqual(agent.run('배전함에 가서 앉아'), 'done')
        self.assertEqual(self.moving(), [('/stand', None), ('/move', {'turn_deg': 20.0}),
                                         ('/move', {'forward_m': 0.4}), ('/sit', None)])
        self.assertEqual(self.types()[:8], ['run_start', 'step_start', 'prompt', 'model', 'decision',
                                            'command', 'executing', 'result'])
        self.assertIn('현재 자세: lying', self.prompts[0])
        self.assertIn('현재 자세: standing', self.prompts[1])
        self.assertIn('현재 자세: sitting', self.prompts[4])
        self.assertIn('1. 일어서기', self.prompts[1])
        self.assertTrue(all('jpeg' in e for e in self.events if e['type'] == 'step_start'))

    def test_moving_while_lying_is_refused_and_reported_back(self):
        agent = self.agent([reply('forward', 0.4), reply('stand'), reply('done')], auto=True)
        self.assertEqual(agent.run('앞으로'), 'done')
        self.assertEqual(self.moving(), [('/stand', None)])
        self.assertIn('거부됨', self.prompts[1])

    def test_repeated_unusable_replies_end_the_run(self):
        agent = self.agent(['garbage'] * 5, auto=True)
        self.assertEqual(agent.run('앞으로'), 'failed')
        self.assertEqual(self.moving(), [])
        self.assertEqual(len(self.prompts), go2_agent.MAX_CONSECUTIVE_PROBLEMS)

    def test_model_can_give_up(self):
        agent = self.agent([reply('done', success=False)], auto=True)
        self.assertEqual(agent.run('앞으로'), 'failed')
        self.assertEqual(self.moving(), [])

    def test_step_limit(self):
        agent = self.agent([reply('stand')] + [reply('turn_left', 10)] * 9, auto=True, max_steps=3)
        self.assertEqual(agent.run('둘러봐'), 'max_steps')
        self.assertEqual(len(self.moving()), 3)

    def test_nothing_is_sent_without_approval(self):
        agent = self.agent([reply('stand'), reply('done')])
        worker = threading.Thread(target=agent.run, args=('일어서',))
        worker.start()
        deadline = time.monotonic() + 3
        while agent.awaiting is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(agent.awaiting, 1)
        time.sleep(0.2)
        self.assertEqual(self.moving(), [])
        agent.resolve(1, True)
        worker.join(timeout=5)
        self.assertEqual(self.moving(), [('/stand', None)])
        self.assertEqual(self.events[-1]['status'], 'done')

    def test_declining_ends_the_run_without_motion(self):
        agent = self.agent([reply('stand'), reply('done')])
        worker = threading.Thread(target=agent.run, args=('일어서',))
        worker.start()
        while agent.awaiting is None:
            time.sleep(0.01)
        agent.resolve(1, False)
        worker.join(timeout=5)
        self.assertEqual(self.events[-1]['status'], 'declined')
        self.assertEqual(self.moving(), [])

    def test_cancel_while_waiting_for_approval(self):
        agent = self.agent([reply('stand')])
        worker = threading.Thread(target=agent.run, args=('일어서',))
        worker.start()
        while agent.awaiting is None:
            time.sleep(0.01)
        agent.cancel.set()
        worker.join(timeout=5)
        self.assertEqual(self.events[-1]['status'], 'cancelled')
        self.assertEqual(self.moving(), [])

    def test_stop_during_move_ends_the_run(self):
        self.bridge.mode = 1
        self.bridge.time_scale = 5.0
        agent = self.agent([reply('forward', 0.5), reply('forward', 0.5)], auto=True)

        def operator_stop():
            agent.cancel.set()
            self.client.stop()
        threading.Timer(0.3, operator_stop).start()
        self.assertEqual(agent.run('앞으로'), 'cancelled')
        self.assertEqual(len(self.moving()), 1)
        self.assertEqual(self.events[-2]['ok'], False)

    def test_server_error_stops_the_robot_and_ends_the_run(self):
        self.bridge.mode = 1
        agent = self.agent([reply('forward', 0.3)], auto=True)
        original = self.bridge._move
        self.bridge._move = lambda body: self.bridge._json(503, {'error': 'robot state not received'})
        self.assertEqual(agent.run('앞으로'), 'error')
        self.bridge._move = original
        self.assertEqual(self.bridge.paths()[-2:], ['/move', '/stop'])

    def test_stale_frame_is_never_shown_to_the_model(self):
        self.bridge.frame_age_s = 9.0
        agent = self.agent([reply('stand')], auto=True)
        self.assertEqual(agent.run('일어서'), 'failed')
        self.assertEqual((self.prompts, self.moving()), ([], []))


if __name__ == '__main__':
    unittest.main()
