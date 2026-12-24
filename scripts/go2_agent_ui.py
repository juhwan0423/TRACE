"""Go2 chat harness: type an instruction, Qwen watches the live camera and drives the robot.

  /usr/bin/python3 scripts/go2_agent_ui.py              # REAL robot (needs GO2_BRIDGE_TOKEN)
  /usr/bin/python3 scripts/go2_agent_ui.py --dry-run    # real camera + real Qwen, no robot motion
  /usr/bin/python3 scripts/go2_agent_ui.py --demo       # fake robot, real Qwen on a saved frame
  /usr/bin/python3 scripts/go2_agent_ui.py --demo --fake-vlm   # no robot, no Qwen

Opens a local web page (127.0.0.1 only). The page shows the live camera, the
remote pad, and for every step the prompt sent to Qwen, its raw reply, the HTTP
request that reply became, and the robot's answer. The bridge token stays in
this process and is never sent to the browser.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from tracebot.providers import go2_agent  # noqa: E402
from tracebot.providers.go2_motion import Go2MotionClient, Go2MotionError  # noqa: E402

PAGE = Path(__file__).with_name('go2_agent_ui.html')
MANUAL_MOVES = {'forward_m', 'left_m', 'turn_deg'}
MANUAL_POSTURES = {'stand', 'stand_down', 'sit', 'rise_sit'}
MANUAL_LABEL = {'stand': '일어서기', 'stand_down': '엎드리기', 'sit': '앉기', 'rise_sit': '앉은 자세에서 일어서기'}


class DryRunClient:
    """Real camera and state, but nothing that moves the robot is ever sent."""

    def __init__(self, real):
        self._real = real
        self._height = None
        self.health, self.frame = real.health, real.frame

    def state(self):
        state = self._real.state()
        if self._height is not None:
            state['state']['body_height'] = self._height
        return state

    def _posture(self, name, height):
        time.sleep(0.8)
        self._height = height
        return {'action': name, 'codes': None, 'dry_run': True}

    def stand(self): return self._posture('stand', 0.33)
    def rise_sit(self): return self._posture('rise_sit', 0.33)
    def sit(self): return self._posture('sit', 0.2)
    def stand_down(self): return self._posture('stand_down', 0.08)

    def move(self, **kwargs):
        (axis, target), = [(key, value) for key, value in kwargs.items() if key != 'wait' and value is not None]
        time.sleep(1.0)
        return {'axis': axis, 'target': target, 'clamped': False, 'measured': None,
                'reason': 'dry-run (전송 안 함)', 'ok': True, 'duration_s': 0.0}

    def stop(self, attempts=1):
        return {'action': 'stop', 'dry_run': True}


def scripted_vlm():
    script = [
        ('stand', 0, '엎드린 상태에서 바닥과 벽 일부가 보입니다.', '이동하려면 먼저 일어서야 합니다.'),
        ('turn_left', 20, '배전함이 화면 왼쪽에 보입니다.', '배전함을 화면 중앙에 두기 위해 왼쪽으로 돕니다.'),
        ('forward', 0.4, '배전함이 정면 중앙에 작게 보입니다.', '아직 멀어서 앞으로 갑니다.'),
        ('forward', 0.2, '배전함이 화면을 크게 차지합니다.', '가까워져서 짧게 한 번 더 접근합니다.'),
        ('sit', 0, '배전함 바로 앞입니다.', '도착했으므로 앉습니다.'),
        ('done', 0, '배전함 앞에 앉아 있습니다.', '지시를 모두 수행했습니다.'),
    ]
    calls = {'n': 0}

    def ask(system, user, jpeg):
        action, amount, observation, reason = script[calls['n'] % len(script)]
        calls['n'] += 1
        time.sleep(1.5)
        return json.dumps({'observation': observation, 'target_visible': True, 'action': action,
                           'amount': amount, 'success': True, 'reason': reason}, ensure_ascii=False)
    return ask


class Hub:
    def __init__(self, client, ask, mode, auto=False, max_steps=12):
        self.client, self.ask, self.mode = client, ask, mode
        self.auto, self.max_steps = auto, max_steps
        self.key = secrets.token_urlsafe(18)
        self.lock = threading.Lock()
        self.new_frame = threading.Condition()
        self.events, self.step_frames = [], {}
        self.frame = None            # (jpeg, age_s, sequence)
        self.frame_error = None
        self.robot, self.robot_error = None, 'state not received yet'
        self.scripted = False
        self.agent, self.agent_thread = None, None
        self.manual_busy = False
        self.closed = False
        for target in (self._frame_loop, self._state_loop):
            threading.Thread(target=target, daemon=True).start()

    # ---- events ----
    def emit(self, event):
        event = dict(event)
        jpeg = event.pop('jpeg', None)
        with self.lock:
            event['seq'] = len(self.events)
            event['t'] = time.time()
            if jpeg is not None:
                event['frame_id'] = event['seq']
                self.step_frames[event['seq']] = jpeg
                for old in sorted(self.step_frames)[:-300]:
                    del self.step_frames[old]
            self.events.append(event)

    # ---- background polling (read-only requests) ----
    def _frame_loop(self):
        sequence = 0
        while not self.closed:
            try:
                jpeg, age = self.client.frame()
                sequence += 1
                with self.new_frame:
                    self.frame, self.frame_error = (jpeg, age, sequence), None
                    self.new_frame.notify_all()
                time.sleep(0.12)
            except Go2MotionError as error:
                self.frame_error = str(error)
                time.sleep(1.0)

    def _state_loop(self):
        while not self.closed:
            try:
                self.robot, self.robot_error = self.client.state(), None
            except Go2MotionError as error:
                self.robot_error = str(error)
            time.sleep(0.4)

    # ---- commands ----
    def running(self):
        return self.agent_thread is not None and self.agent_thread.is_alive()

    def chat(self, text):
        text = (text or '').strip()
        if not text:
            return 400, {'error': '지시가 비어 있습니다.'}
        with self.lock:
            if self.running() or self.manual_busy:
                return 409, {'error': '다른 동작이 진행 중입니다.'}
            if self.scripted:
                self.ask = scripted_vlm()
            self.agent = go2_agent.Go2Agent(self.client, self.ask, self.emit, self.max_steps, self.auto)
            self.agent_thread = threading.Thread(target=self.agent.run, args=(text[:500],), daemon=True)
            self.agent_thread.start()
        return 200, {'ok': True}

    def approve(self, step, approved):
        if self.agent is None or self.agent.awaiting != step:
            return 409, {'error': '승인을 기다리는 스텝이 아닙니다.'}
        self.agent.resolve(step, approved)
        return 200, {'ok': True}

    def stop(self):
        agent = self.agent
        if agent is not None:
            agent.cancel.set()
        try:
            result, error = self.client.stop(), None
        except Go2MotionError as exc:
            result, error = None, str(exc)
        self.emit({'type': 'manual_stop', 'result': result, 'error': error})
        return (200, {'ok': True}) if error is None else (502, {'error': error})

    def manual(self, command, value):
        if command in MANUAL_MOVES:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value == 0:
                return 400, {'error': '값이 올바르지 않습니다.'}
            unit = '°' if command == 'turn_deg' else 'm'
            label, call, kwargs = '%s %+g%s' % (command, value, unit), 'move', {command: value}
            path, body = '/move', {command: value}
            pad = {('forward_m', True): 'forward', ('forward_m', False): 'back', ('left_m', True): 'left',
                   ('left_m', False): 'right', ('turn_deg', True): 'turn_left',
                   ('turn_deg', False): 'turn_right'}[command, value > 0]
        elif command in MANUAL_POSTURES:
            label, call, kwargs, path, body = MANUAL_LABEL[command], command, {}, '/' + command, None
            pad = {'stand': 'stand', 'stand_down': 'lie_down', 'sit': 'sit', 'rise_sit': 'rise'}[command]
        else:
            return 400, {'error': '알 수 없는 명령입니다.'}
        with self.lock:
            if self.running() or self.manual_busy:
                return 409, {'error': '다른 동작이 진행 중입니다.'}
            self.manual_busy = True

        def work():
            self.emit({'type': 'manual', 'label': label, 'method': 'POST', 'path': path, 'body': body, 'pad': pad})
            try:
                result = getattr(self.client, call)(**kwargs)
                self.emit({'type': 'manual_result', 'pad': pad, 'ok': bool(result.get('ok', True)),
                           'summary': go2_agent.summarize(result), 'raw': result})
            except Go2MotionError as error:
                self.emit({'type': 'manual_result', 'pad': pad, 'ok': False, 'summary': str(error), 'raw': None})
            finally:
                self.manual_busy = False
        threading.Thread(target=work, daemon=True).start()
        return 200, {'ok': True}

    def poll(self, since):
        with self.lock:
            events = self.events[max(0, since):]
        frame = self.frame
        agent = self.agent
        return {
            'events': events, 'mode': self.mode, 'scripted': self.scripted, 'robot': self.robot, 'robot_error': self.robot_error,
            'frame_age_s': frame[1] if frame else None, 'frame_error': self.frame_error,
            'agent': {'running': self.running(), 'awaiting': agent.awaiting if agent else None,
                      'auto': self.auto, 'max_steps': self.max_steps, 'manual_busy': self.manual_busy},
            'limits': {'forward_m': go2_agent.MAX_FORWARD_M, 'turn_deg': go2_agent.MAX_TURN_DEG},
        }


def make_server(hub, port):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type='application/json'):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self, query):
            host = (self.headers.get('Host') or '').split(':')[0]
            supplied = self.headers.get('X-UI-Key') or (query.get('k') or [''])[0]
            return host in ('127.0.0.1', 'localhost') and secrets.compare_digest(supplied, hub.key)

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == '/':
                if not self._authorised(query):
                    return self._send(403, b'open the URL printed in the terminal', 'text/plain')
                page = PAGE.read_text().replace('__UI_KEY__', hub.key)
                return self._send(200, page.encode(), 'text/html; charset=utf-8')
            if not self._authorised(query):
                return self._send(403, {'error': 'forbidden'})
            if url.path == '/api/poll':
                return self._send(200, hub.poll(int((query.get('since') or ['0'])[0])))
            if url.path == '/api/step_frame':
                jpeg = hub.step_frames.get(int((query.get('id') or ['-1'])[0]))
                return self._send(200, jpeg, 'image/jpeg') if jpeg else self._send(404, {'error': 'gone'})
            if url.path == '/api/stream':
                return self._stream()
            return self._send(404, {'error': 'not found'})

        def _stream(self):
            self.send_response(200)
            self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            last = 0
            try:
                while not hub.closed:
                    with hub.new_frame:
                        hub.new_frame.wait_for(lambda: hub.frame and hub.frame[2] != last, timeout=1.0)
                        frame = hub.frame
                    if not frame or frame[2] == last or not frame[0]:
                        continue
                    last = frame[2]
                    self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n'
                                     % len(frame[0]) + frame[0] + b'\r\n')
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            url = urlsplit(self.path)
            if not self._authorised(parse_qs(url.query)):
                return self._send(403, {'error': 'forbidden'})
            length = int(self.headers.get('Content-Length') or 0)
            try:
                body = json.loads(self.rfile.read(length)) if 0 < length < 4096 else {}
            except ValueError:
                return self._send(400, {'error': 'bad json'})
            if not isinstance(body, dict):
                return self._send(400, {'error': 'bad json'})
            if url.path == '/api/stop':
                return self._send(*hub.stop())
            if url.path == '/api/chat':
                return self._send(*hub.chat(body.get('text')))
            if url.path == '/api/approve':
                return self._send(*hub.approve(body.get('step'), body.get('approved')))
            if url.path == '/api/manual':
                return self._send(*hub.manual(body.get('command'), body.get('value')))
            if url.path == '/api/config':
                if isinstance(body.get('auto'), bool):
                    hub.auto = body['auto']
                if isinstance(body.get('max_steps'), int) and 1 <= body['max_steps'] <= 30:
                    hub.max_steps = body['max_steps']
                return self._send(200, {'auto': hub.auto, 'max_steps': hub.max_steps})
            return self._send(404, {'error': 'not found'})

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    return Server(('127.0.0.1', port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode_args = parser.add_mutually_exclusive_group()
    mode_args.add_argument('--demo', action='store_true', help='fake robot with a fixed simulation image')
    mode_args.add_argument('--dry-run', action='store_true', help='real camera and state, no robot motion')
    parser.add_argument('--fake-vlm', action='store_true', help='scripted decisions instead of Qwen')
    parser.add_argument('--think', action='store_true', help='let Qwen reason before answering (15-60 s per step)')
    parser.add_argument('--auto', action='store_true', help='start with per-step approval turned off')
    parser.add_argument('--max-steps', type=int, default=12)
    parser.add_argument('--model', default='qwen3-vl:8b')
    parser.add_argument('--ollama', default='http://127.0.0.1:11434/api/chat')
    parser.add_argument('--port', type=int, default=8770)
    parser.add_argument('--no-open', action='store_true')
    args = parser.parse_args()

    if args.fake_vlm and not args.demo:
        parser.error('--fake-vlm requires --demo')
    if not 1 <= args.max_steps <= 30:
        parser.error('--max-steps must be between 1 and 30')
    if args.demo:
        from tracebot.providers.go2_motion_fake import FakeGo2Bridge, demo_frame
        bridge = FakeGo2Bridge(token='demo', time_scale=1.0, jpeg=demo_frame())
        client, mode = Go2MotionClient(bridge.url, bridge.token), 'demo'
    elif args.dry_run:
        client, mode = DryRunClient(Go2MotionClient.from_env()), 'dry-run'
    else:
        client, mode = Go2MotionClient.from_env(), 'real'
    ask = scripted_vlm() if args.fake_vlm else (
        lambda system, user, jpeg: go2_agent.ask_qwen(system, user, jpeg, args.model, args.ollama,
                                                      think=args.think))

    hub = Hub(client, ask, mode, auto=args.auto, max_steps=args.max_steps)
    hub.scripted = args.fake_vlm
    server = make_server(hub, args.port)
    url = 'http://127.0.0.1:%d/?k=%s' % (server.server_port, hub.key)
    print('Go2 agent UI (%s): %s' % (mode, url), flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.closed = True
        if hub.running():
            hub.stop()
        server.server_close()
        if args.demo:
            bridge.close()


if __name__ == '__main__':
    main()
