"""Go2 button teleoperation UI over the Jetson motion server.

  /usr/bin/python3 scripts/go2_teleop_ui.py           # REAL robot (needs GO2_BRIDGE_TOKEN)
  /usr/bin/python3 scripts/go2_teleop_ui.py --demo    # no robot: in-process fake server

Each button sends one finite move that the Jetson runs to completion (server
limits: 1.0 m, 90 deg). There is no heartbeat: closing this window sends /stop
once, but a lost link does not stop a move already running; it ends by itself
within a few seconds.
Keys: Up/Down forward/back, Left/Right turn, A/D sidestep, Space or Esc stops.
"""
import argparse
from pathlib import Path
import sys
import threading
import time

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from tracebot.providers.go2_motion import Go2MotionClient, Go2MotionError  # noqa: E402

CSS = b'''
window {background:#131b24;} label {color:#dae5ef;}
button {padding:14px; font-size:15px;}
button.stop {background:#c62828; color:#ffffff; font-weight:bold; font-size:20px; padding:22px;}
'''


def start_demo_server():
    from tracebot.providers.go2_motion_fake import FakeGo2Bridge, demo_frame
    bridge = FakeGo2Bridge(token='demo', time_scale=1.0,
                           jpeg=demo_frame())
    return Go2MotionClient(bridge.url, bridge.token)


class Teleop(Gtk.Window):
    def __init__(self, client, demo=False):
        super().__init__(title='Go2 원격 조종 · ' + ('DEMO (로봇 없음)' if demo else '실제 로봇'))
        self.client = client
        self.closed = False
        self.set_border_width(16)
        self.set_default_size(1080, 620)
        layout = Gtk.Box(spacing=18)
        self.add(layout)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        layout.pack_start(left, True, True, 0)
        self.camera_label = Gtk.Label(label='카메라 연결 대기')
        left.pack_start(self.camera_label, False, False, 0)
        self.image = Gtk.Image()
        left.pack_start(self.image, True, True, 0)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        right.set_size_request(360, -1)
        layout.pack_start(right, False, False, 0)

        stop = Gtk.Button(label='정지 (Space)')
        stop.get_style_context().add_class('stop')
        stop.connect('clicked', lambda *_: self.stop())
        right.pack_start(stop, False, False, 0)

        self.step_m = self.spin(right, '이동 거리 (m)', 0.2, 0.05, 1.0, 0.05, 2)
        self.turn_deg = self.spin(right, '회전 각도 (도)', 20, 5, 90, 5, 0)

        grid = Gtk.Grid(column_spacing=8, row_spacing=8, column_homogeneous=True)
        right.pack_start(grid, False, False, 0)
        grid.attach(self.button('↺ 좌회전', lambda: self.move('turn_deg', 1)), 0, 0, 1, 1)
        grid.attach(self.button('▲ 전진', lambda: self.move('forward_m', 1)), 1, 0, 1, 1)
        grid.attach(self.button('우회전 ↻', lambda: self.move('turn_deg', -1)), 2, 0, 1, 1)
        grid.attach(self.button('◀ 좌로', lambda: self.move('left_m', 1)), 0, 1, 1, 1)
        grid.attach(self.button('▼ 후진', lambda: self.move('forward_m', -1)), 1, 1, 1, 1)
        grid.attach(self.button('우로 ▶', lambda: self.move('left_m', -1)), 2, 1, 1, 1)

        posture = Gtk.Box(spacing=8, homogeneous=True)
        right.pack_start(posture, False, False, 0)
        posture.pack_start(self.button('일어서기', lambda: self.run('일어서기', self.client.stand)), True, True, 0)
        posture.pack_start(self.button('엎드리기', lambda: self.run('엎드리기', self.client.stand_down)), True, True, 0)

        self.state = Gtk.Label(label='상태: 연결 대기', xalign=0)
        self.state.set_line_wrap(True)
        right.pack_start(self.state, False, False, 0)
        self.message = Gtk.Label(label='', xalign=0)
        self.message.set_line_wrap(True)
        right.pack_start(self.message, False, False, 0)

        self.connect('key-press-event', self.on_key)
        self.connect('destroy', self.on_close)
        threading.Thread(target=self.state_loop, daemon=True).start()
        threading.Thread(target=self.frame_loop, daemon=True).start()

    def spin(self, box, label, value, low, high, step, digits):
        row = Gtk.Box(spacing=8)
        box.pack_start(row, False, False, 0)
        row.pack_start(Gtk.Label(label=label, xalign=0), True, True, 0)
        spin = Gtk.SpinButton.new_with_range(low, high, step)
        spin.set_digits(digits)
        spin.set_value(value)
        row.pack_start(spin, False, False, 0)
        return spin

    def button(self, label, action):
        button = Gtk.Button(label=label)
        button.connect('clicked', lambda *_: action())
        return button

    # ---- commands (each on its own thread so the stop button is never queued) ----
    def run(self, label, call):
        def work():
            GLib.idle_add(self.message.set_text, '%s 전송…' % label)
            try:
                result = call()
                if 'axis' in result:
                    text = '%s: %s · 목표 %g · 측정 %s%s' % (
                        label, result.get('reason', '진행 중'), result['target'],
                        result.get('measured'), ' · 상한 적용' if result.get('clamped') else '')
                else:
                    text = '%s 응답: %s' % (label, result.get('codes', result))
            except Go2MotionError as error:
                text = '%s 실패: %s' % (label, error)
            GLib.idle_add(self.message.set_text, text)
        threading.Thread(target=work, daemon=True).start()

    def move(self, axis, sign):
        amount = self.turn_deg.get_value() if axis == 'turn_deg' else self.step_m.get_value()
        label = {('forward_m', 1): '전진', ('forward_m', -1): '후진', ('left_m', 1): '좌로 이동',
                 ('left_m', -1): '우로 이동', ('turn_deg', 1): '좌회전', ('turn_deg', -1): '우회전'}[axis, sign]
        self.run(label, lambda: self.client.move(**{axis: sign * amount}))

    def stop(self):
        self.run('정지', self.client.stop)

    def on_key(self, _widget, event):
        if event.keyval in (Gdk.KEY_space, Gdk.KEY_Escape):
            self.stop()
            return True
        if isinstance(self.get_focus(), Gtk.SpinButton):
            return False
        moves = {Gdk.KEY_Up: ('forward_m', 1), Gdk.KEY_Down: ('forward_m', -1),
                 Gdk.KEY_Left: ('turn_deg', 1), Gdk.KEY_Right: ('turn_deg', -1),
                 Gdk.KEY_a: ('left_m', 1), Gdk.KEY_d: ('left_m', -1)}
        if event.keyval not in moves:
            return False
        self.move(*moves[event.keyval])
        return True

    def on_close(self, *_):
        self.closed = True
        try:
            self.client.stop(attempts=1)
        except Go2MotionError:
            pass
        Gtk.main_quit()

    # ---- background polling (read-only requests) ----
    def state_loop(self):
        while not self.closed:
            try:
                data = self.client.state()
                state, motion = data['state'], data.get('motion') or {}
                text = '상태: %s%s\nmode %s · error_code %s · 높이 %.2fm\n위치 (%.2f, %.2f) · yaw %.0f° · 수신 %.0fms 전' % (
                    '이동 중' if motion.get('active') else '대기',
                    ' · 서버 dry-run' if data.get('dry_run') else '',
                    state['mode'], state['error_code'], state['body_height'],
                    state['position'][0], state['position'][1], state['yaw_deg'], data['age_s'] * 1000)
                last = motion.get('current') or motion.get('last')
                if last:
                    text += '\n%s 동작: %s %s%s' % ('현재' if motion.get('active') else '마지막', last.get('axis'),
                                                 last.get('target'), ' · ' + last['reason'] if last.get('reason') else '')
            except (Go2MotionError, KeyError, TypeError) as error:
                text = '상태: 수신 실패\n%s' % error
            GLib.idle_add(self.state.set_text, text)
            time.sleep(0.3)

    def frame_loop(self):
        while not self.closed:
            try:
                jpeg, age = self.client.frame()
                GLib.idle_add(self.show_frame, jpeg, age)
            except Go2MotionError as error:
                GLib.idle_add(self.camera_label.set_text, '카메라 프레임 없음: %s' % error)
                time.sleep(1.0)
            time.sleep(0.15)

    def show_frame(self, jpeg, age):
        try:
            loader = GdkPixbuf.PixbufLoader.new_with_type('jpeg')
            loader.write(jpeg)
            loader.close()
            self.image.set_from_pixbuf(loader.get_pixbuf())
            self.camera_label.set_text('Jetson RealSense · %s 수신 · 프레임 나이 %.2fs' % (time.strftime('%H:%M:%S'), age))
        except GLib.Error as error:
            self.camera_label.set_text('프레임 디코딩 실패: %s' % error.message)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--demo', action='store_true', help='run against an in-process fake robot')
    args = parser.parse_args()
    client = start_demo_server() if args.demo else Go2MotionClient.from_env()
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    window = Teleop(client, demo=args.demo)
    window.show_all()
    Gtk.main()


if __name__ == '__main__':
    main()
