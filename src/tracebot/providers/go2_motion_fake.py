"""In-process stand-in for the Jetson Go2 motion server, for tests and the UI demo.

It imitates the HTTP contract only (auth, validation, clamping, blocking moves,
409 while busy, /stop). It is not the Jetson implementation and sends nothing
to any robot.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import threading

LIMITS = {'forward_m': 1.0, 'left_m': 1.0, 'turn_deg': 90.0}
SPEEDS = {'forward_m': 0.3, 'left_m': 0.2, 'turn_deg': math.degrees(0.6)}
POSTURES = ('stand', 'stand_down', 'sit', 'rise_sit')


def demo_frame():
    # A fixed simulation image already distributed with the repository.
    root = Path(__file__).resolve().parents[3]
    return (root / 'artifacts/ksme_slide_package_20261111/s01_cover/lab_overview.jpg').read_bytes()


class FakeGo2Bridge:
    def __init__(self, token='test-token', time_scale=0.1, jpeg=b'\xff\xd8fake-jpeg'):
        self.token, self.time_scale, self.jpeg = token, time_scale, jpeg
        self.requests = []          # (method, path, parsed body or None), authorised or not
        self.state_available = True
        self.camera_available = True
        self.frame_age_s = 0.05
        self.pose = {'forward_m': 0.0, 'left_m': 0.0, 'turn_deg': 0.0}
        self.mode = 0
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._current = None
        self._last = None
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _serve(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                status, headers, body = bridge.handle(self.command, self.path,
                                                      self.headers.get('X-Bridge-Token'), raw)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _serve

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self.server = Server(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self._cancel.set()
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [path for _, path, _ in self.requests]

    # ---- contract ----
    @staticmethod
    def _json(status, payload):
        return status, {'Content-Type': 'application/json'}, json.dumps(payload).encode()

    def handle(self, method, path, token, raw):
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw
        self.requests.append((method, path, body))
        if (method, path) == ('GET', '/health'):
            return self._json(200, {'ok': True})
        if token != self.token:
            return self._json(401, {'error': 'unauthorized'})
        if (method, path) == ('POST', '/stop'):
            self._cancel.set()
            return self._json(200, {'action': 'stop', 'codes': {'StopMove': 0}})
        if (method, path) == ('GET', '/state'):
            return self._state()
        if (method, path) == ('GET', '/frame'):
            if not self.camera_available:
                return self._json(503, {'error': 'camera unavailable'})
            return 200, {'Content-Type': 'image/jpeg', 'X-Frame-Age-S': '%.3f' % self.frame_age_s}, self.jpeg
        if method == 'POST' and path.lstrip('/') in POSTURES:
            return self._posture(path.lstrip('/'))
        if (method, path) == ('POST', '/move'):
            return self._move(body)
        return self._json(404, {'error': 'not found'})

    def _state(self):
        if not self.state_available:
            return self._json(503, {'error': 'robot state not received'})
        with self._lock:
            motion = {'active': self._current is not None, 'last': self._last}
            if self._current:
                motion['current'] = self._current
            yaw = math.radians(self.pose['turn_deg'])
            return self._json(200, {
                'state': {'mode': self.mode, 'gait_type': 0, 'error_code': 0,
                          'position': [self.pose['forward_m'], self.pose['left_m'], 0.3 if self.mode else 0.08],
                          'velocity': [0.0, 0.0, 0.0], 'yaw_deg': math.degrees(yaw),
                          'body_height': 0.33 if self.mode else 0.08},
                'age_s': 0.002, 'motion': motion, 'dry_run': False, 'limits': LIMITS})

    def _posture(self, name):
        with self._lock:
            if self._current is not None:
                return self._json(409, {'error': 'another motion is running'})
            self.mode = 1 if name in ('stand', 'rise_sit') else 0
        codes = {'StandUp': 0, 'BalanceStand': 0} if name == 'stand' else {name: 0}
        return self._json(200, {'action': name, 'codes': codes})

    def _move(self, body):
        if not isinstance(body, dict):
            return self._json(400, {'error': 'body must be a JSON object'})
        axes = [key for key in body if key != 'wait']
        if len(axes) != 1 or axes[0] not in LIMITS:
            return self._json(400, {'error': 'exactly one of forward_m, left_m, turn_deg is required'})
        axis, value = axes[0], body[axes[0]]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value == 0:
            return self._json(400, {'error': '%s must be a finite non-zero number' % axis})
        if not self.state_available:
            return self._json(503, {'error': 'robot state not received'})
        target = max(-LIMITS[axis], min(LIMITS[axis], float(value)))
        motion = {'axis': axis, 'target': target, 'clamped': target != float(value)}
        with self._lock:
            if self._current is not None:
                return self._json(409, {'error': 'another motion is running'})
            self._current = motion
            self._cancel.clear()
        if body.get('wait') is False:
            threading.Thread(target=self._execute, args=(motion,), daemon=True).start()
            return self._json(200, dict(motion, started=True))
        return self._json(200, self._execute(motion))

    def _execute(self, motion):
        duration = abs(motion['target']) / SPEEDS[motion['axis']] * self.time_scale
        stopped = self._cancel.wait(duration)
        measured = 0.0 if stopped else motion['target']
        result = dict(motion, measured=measured, reason='stopped' if stopped else 'reached',
                      ok=not stopped, duration_s=duration)
        with self._lock:
            self.pose[motion['axis']] += measured
            self._current, self._last = None, result
        return result
