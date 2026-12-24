"""HTTP client for the Go2 motion + camera server running on the Jetson.

The server lives in the Jetson's go2_bridge_project (rclpy). Every move is a
finite motion executed to completion on the Jetson, so there is no heartbeat.

Settings: GO2_MOTION_URL (default below) and GO2_BRIDGE_TOKEN, from the
environment or from a KEY=VALUE file at GO2_BRIDGE_CONFIG
(default ~/.config/tracebot/go2_bridge.env). The token is never logged.
"""
import json
import math
import os
from pathlib import Path
import shlex
import time
import urllib.error
import urllib.request

DEFAULT_URL = 'http://127.0.0.1:8766'
DEFAULT_CONFIG = '~/.config/tracebot/go2_bridge.env'
AXES = ('forward_m', 'left_m', 'turn_deg')
SLOW_TIMEOUT_S = 15.0  # blocking /move (about 4 s), posture changes, first /frame


class Go2MotionError(RuntimeError):
    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def load_settings(env=None):
    """Return (base_url, token); environment variables win over the config file."""
    env = os.environ if env is None else env
    values = {}
    path = Path(env.get('GO2_BRIDGE_CONFIG', DEFAULT_CONFIG)).expanduser()
    if path.is_file():
        for line in path.read_text().splitlines():
            fields = shlex.split(line, comments=True)
            if fields and fields[0] == 'export':
                fields = fields[1:]
            if fields and '=' in fields[0]:
                key, value = fields[0].split('=', 1)
                values[key] = value
    url = env.get('GO2_MOTION_URL') or values.get('GO2_MOTION_URL') or DEFAULT_URL
    token = env.get('GO2_BRIDGE_TOKEN') or values.get('GO2_BRIDGE_TOKEN')
    if not token:
        raise Go2MotionError('GO2_BRIDGE_TOKEN must be set in the environment or in %s' % path)
    return url, token


def move_body(forward_m=None, left_m=None, turn_deg=None, wait=True):
    """Build a /move body holding exactly one axis; raises ValueError otherwise."""
    given = {key: value for key, value in
             (('forward_m', forward_m), ('left_m', left_m), ('turn_deg', turn_deg)) if value is not None}
    if len(given) != 1:
        raise ValueError('exactly one of forward_m, left_m, turn_deg is required')
    (axis, value), = given.items()
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('%s must be a finite number' % axis)
    body = {axis: value}
    if not wait:
        body['wait'] = False
    return body


class Go2MotionClient:
    def __init__(self, base_url, token, timeout=5.0):
        self.base_url = base_url.rstrip('/')
        self._token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def from_env(cls, env=None, **kwargs):
        return cls(*load_settings(env), **kwargs)

    def _request(self, method, path, payload=None, timeout=None, auth=True):
        data = None if payload is None else json.dumps(payload).encode()
        if method == 'POST' and data is None:
            data = b''
        headers = {'Content-Type': 'application/json'}
        if auth:
            headers['X-Bridge-Token'] = self._token
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                return response.headers, response.read()
        except urllib.error.HTTPError as error:
            body = error.read()
            try:
                detail = json.loads(body)
            except ValueError:
                detail = {'error': body.decode('utf-8', 'replace')[:200]}
            if not isinstance(detail, dict):
                detail = {'error': str(detail)[:200]}
            raise Go2MotionError('%s %s -> HTTP %s: %s' % (method, path, error.code, detail.get('error')),
                                 error.code, detail) from None
        except (urllib.error.URLError, OSError) as error:
            raise Go2MotionError('%s %s failed: %s' % (method, path, error)) from None

    def _json(self, method, path, payload=None, timeout=None, auth=True):
        return json.loads(self._request(method, path, payload, timeout, auth)[1])

    # ---- read-only ----
    def health(self):
        return self._json('GET', '/health', auth=False)

    def state(self):
        return self._json('GET', '/state')

    def frame(self):
        """Latest 640x480 JPEG and its age in seconds. The first call may take seconds."""
        headers, body = self._request('GET', '/frame', timeout=SLOW_TIMEOUT_S)
        return body, float(headers.get('X-Frame-Age-S', 'nan'))

    # ---- these move the real robot ----
    def stand(self):
        return self._json('POST', '/stand', timeout=SLOW_TIMEOUT_S)

    def stand_down(self):
        return self._json('POST', '/stand_down', timeout=SLOW_TIMEOUT_S)

    def sit(self):
        return self._json('POST', '/sit', timeout=SLOW_TIMEOUT_S)

    def rise_sit(self):
        return self._json('POST', '/rise_sit', timeout=SLOW_TIMEOUT_S)

    def move(self, forward_m=None, left_m=None, turn_deg=None, wait=True):
        """One finite move. Blocks until the Jetson finishes it unless wait=False.

        Negative values mean backward / right / clockwise. The result carries
        ok, reason (reached | time_limit | stopped | state_lost), clamped, measured.
        """
        return self._json('POST', '/move', move_body(forward_m, left_m, turn_deg, wait),
                          timeout=SLOW_TIMEOUT_S)

    # ---- always allowed ----
    def stop(self, attempts=3):
        """Cancel the current motion and StopMove, retrying quickly on failure."""
        error = None
        for _ in range(attempts):
            try:
                return self._json('POST', '/stop', timeout=2.0)
            except Go2MotionError as exc:
                error = exc
        raise error

    def wait_idle(self, interval=0.2, timeout=10.0, sleep=time.sleep, clock=time.monotonic):
        """After move(wait=False): poll /state until motion.active is false; return that state."""
        deadline = clock() + timeout
        while True:
            state = self.state()
            if not (state.get('motion') or {}).get('active'):
                return state
            if clock() >= deadline:
                raise Go2MotionError('motion still active after %.1f s' % timeout)
            sleep(interval)
