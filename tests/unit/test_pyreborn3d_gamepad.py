"""Gamepad mapping, device selection and merging for the 3D client: synthetic states only (no hardware)."""
from __future__ import annotations

import math
import subprocess
import sys

import pytest

from pyreborn3d import gamepad
from pyreborn3d.controls import InputState
from pyreborn3d.gamepad import (GamepadMapper, GamepadSelector, GamepadState, merge_into, stick)

REST = (0.01, 0.0, -0.02, -0.02, -1.0, -1.0)         # the real DualSense at rest


def state(axes=REST, **pressed):
    names = {"cross": 0, "circle": 1, "square": 2, "triangle": 3, "l1": 4, "r1": 5, "create": 6, "options": 7,
             "ps": 8, "l3": 9, "r3": 10, "up": 11, "right": 12, "down": 13, "left": 14}
    b = [0] * 15
    for k, v in pressed.items():
        b[names[k]] = int(v)
    return GamepadState(tuple(axes), tuple(b))


def axes(lx=0.0, ly=0.0, rx=0.0, ry=0.0, l2=-1.0, r2=-1.0):
    return (lx, ly, rx, ry, l2, r2)


# -- mapping ------------------------------------------------------------------------------------------------------

def test_rest_state_asks_for_nothing():
    f = GamepadMapper().map(state(), 0.016)
    assert not f.active and f.forward == 0.0 and f.strafe == 0.0 and not f.run and f.vertical == 0.0


def test_dead_zone_edge_and_rescale():
    assert stick(0.15, 0.0) == (0.0, 0.0)
    x, y = stick(0.16, 0.0)
    assert 0.0 < x < 0.02 and y == 0.0                           # motion starts at zero just outside the zone
    assert stick(1.0, 0.0) == pytest.approx((1.0, 0.0))
    x, y = stick(0.575, 0.0)                                     # halfway between the edge and full tilt
    assert x == pytest.approx(0.5)


def test_diagonal_magnitude_is_capped_at_one():
    x, y = stick(1.0, 1.0)
    assert math.hypot(x, y) == pytest.approx(1.0)
    f = GamepadMapper().map(state(axes(lx=1.0, ly=-1.0)), 0.016)
    assert math.hypot(f.forward, f.strafe) == pytest.approx(1.0) and f.forward > 0 and f.strafe > 0


def test_left_stick_up_is_forward_and_full_tilt_runs():
    m = GamepadMapper()
    assert m.map(state(axes(ly=-0.5)), 0.016).run is False
    f = m.map(state(axes(ly=-1.0)), 0.016)
    assert f.forward == pytest.approx(1.0) and f.run


def test_triggers_rest_at_minus_one_and_run_when_held():
    m = GamepadMapper()
    assert not m.map(state(axes(r2=-1.0)), 0.016).run
    assert not m.map(state(axes(r2=0.0)), 0.016).run           # half pressed is on the threshold, not past it
    assert m.map(state(axes(r2=0.2)), 0.016).run
    assert m.map(state(axes(r2=1.0)), 0.016).run


def test_free_camera_triggers_fly_up_and_down():
    m = GamepadMapper()
    assert m.map(state(axes(r2=1.0)), 0.016, free_camera=True).vertical == 1.0
    assert m.map(state(axes(l2=1.0)), 0.016, free_camera=True).vertical == -1.0
    assert m.map(state(axes(l2=1.0, r2=1.0)), 0.016, free_camera=True).vertical == 0.0
    assert m.map(state(axes(l2=1.0)), 0.016, free_camera=False).vertical == 0.0     # walking: no elevator


def test_right_stick_orbits_at_a_rate_and_invert_y_flips_pitch():
    f = GamepadMapper().map(state(axes(rx=1.0)), 0.5)
    assert f.d_yaw == pytest.approx(math.radians(gamepad.LOOK_YAW_DEG_PER_S) * 0.5) and f.d_pitch == 0.0
    up = GamepadMapper().map(state(axes(ry=-1.0)), 0.5)               # stick up looks up
    assert up.d_pitch == pytest.approx(math.radians(gamepad.LOOK_PITCH_DEG_PER_S) * 0.5)
    inv = GamepadMapper(invert_y=True).map(state(axes(ry=-1.0)), 0.5)
    assert inv.d_pitch == pytest.approx(-up.d_pitch)


def test_buttons_fire_on_the_press_edge_only():
    m = GamepadMapper()
    assert m.map(state(triangle=1), 0.016).cycle_camera
    assert not m.map(state(triangle=1), 0.016).cycle_camera       # held: no repeat
    assert not m.map(state(), 0.016).cycle_camera
    assert m.map(state(triangle=1), 0.016).cycle_camera           # a new press fires again
    f = m.map(state(circle=1, options=1, create=1, r1=1), 0.016)
    assert f.cancel and f.toggle_hud and f.open_chat and f.zoom == gamepad.ZOOM_STEP
    f = m.map(state(l1=1), 0.016)
    assert f.zoom == -gamepad.ZOOM_STEP
    m.map(state(circle=1, options=1, create=1, l1=1, r1=1), 0.016)
    assert not m.map(state(circle=1, options=1, create=1, l1=1, r1=1), 0.016).active     # all still held


def test_cross_jumps_while_held_and_dpad_is_unbound():
    m = GamepadMapper()
    assert m.map(state(cross=1), 0.016).jump and m.map(state(cross=1), 0.016).jump
    assert not m.map(state(up=1, down=1, left=1, right=1, square=1, ps=1, l3=1, r3=1), 0.016).active
    assert {gamepad.BTN_DPAD_UP, gamepad.BTN_DPAD_LEFT} <= set(gamepad.UNBOUND_BUTTONS)


def test_non_finite_and_out_of_range_values_are_zero():
    bad = (math.nan, math.inf, -math.inf, 5.0, -7.0, math.nan)
    f = GamepadMapper().map(state(bad), 0.016, free_camera=True)
    assert not f.active
    assert stick(math.nan, 1.0) == (0.0, 0.0) or stick(math.nan, 1.0)[1] == pytest.approx(1.0)
    assert GamepadMapper().map(state(axes(rx=1.0)), math.nan).d_yaw == 0.0      # no time passes
    assert GamepadState.from_glfw(None) is None
    assert GamepadState.from_glfw(([1], [0.5])).axes[:1] == (0.5,)             # short sequences are padded
    assert GamepadMapper().map(None, 0.016).active is False


# -- device selection -----------------------------------------------------------------------------------------------

class FakeGlfw:
    def __init__(self):
        self.devices = {}       # jid -> (is_gamepad, name)
        self.reads = 0
        self.raise_on_state = False

    def present(self, jid):
        return jid in self.devices

    def is_gamepad(self, jid):
        return self.devices[jid][0] if jid in self.devices else False

    def state(self, jid):
        self.reads += 1
        if self.raise_on_state:
            raise RuntimeError("gone")
        if jid not in self.devices:
            return None
        return ((0,) * 15, REST)

    def name(self, jid):
        return self.devices[jid][1]

    def selector(self):
        return GamepadSelector(self.present, self.is_gamepad, self.state, self.name)


def test_non_gamepad_joysticks_are_ignored_even_with_the_same_guid():
    g = FakeGlfw()
    g.devices = {0: (False, "laptop touchpad"), 1: (False, "DualSense Touchpad"), 2: (True, "Sony DualSense"),
                 3: (True, "second pad")}
    sel = g.selector()
    assert sel.poll(0.0) is not None and sel.jid == 2 and sel.device_name == "Sony DualSense"


def test_only_unmapped_joysticks_means_no_gamepad():
    g = FakeGlfw()
    g.devices = {0: (False, "touchpad a"), 1: (False, "touchpad b")}
    sel = g.selector()
    assert sel.poll(0.0) is None and sel.jid is None


def test_hot_plug_is_noticed_within_about_a_second_and_removal_drops_it():
    g = FakeGlfw()
    sel = g.selector()
    assert sel.poll(0.0) is None
    g.devices[0] = (True, "Sony DualSense")
    assert sel.poll(0.5) is None                                   # not yet re-scanned
    assert sel.poll(1.1) is not None and sel.jid == 0
    del g.devices[0]
    assert sel.poll(1.2) is None                                   # the read fails: dropped at once, no raise
    assert sel.jid is None
    g.devices[1] = (True, "other")
    assert sel.poll(1.3) is None and sel.poll(2.5) is not None and sel.jid == 1


def test_a_device_that_raises_or_vanishes_mid_poll_never_raises():
    g = FakeGlfw()
    g.devices[0] = (True, "pad")
    sel = g.selector()
    assert sel.poll(0.0) is not None
    g.raise_on_state = True
    assert sel.poll(0.1) is None
    sel2 = GamepadSelector(lambda j: (_ for _ in ()).throw(RuntimeError()), g.is_gamepad, g.state)
    assert sel2.poll(0.0) is None and sel2.poll(5.0) is None
    assert sel.poll(math.nan) is None


# -- merge with keyboard input ----------------------------------------------------------------------------------------

def test_stick_adds_to_the_keyboard_and_either_can_drive():
    inp = InputState()
    inp.set_move(forward=1.0)
    frame = GamepadMapper().map(state(axes(lx=1.0, ly=-1.0)), 0.016)
    merge_into(inp, frame)
    assert inp.forward == 1.0 and inp.strafe > 0.0                 # capped at 1, the stick adds a strafe
    inp = InputState()
    merge_into(inp, GamepadMapper().map(state(axes(ly=-1.0), cross=1), 0.016))
    assert inp.forward == pytest.approx(1.0) and inp.run and inp.jump
    inp = InputState()
    inp.set_move(forward=1.0)
    merge_into(inp, GamepadMapper().map(state(), 0.016))           # a resting pad does not cancel the keyboard
    assert inp.forward == 1.0


def test_pad_edges_reach_the_input_state_and_app_actions():
    inp = InputState()
    f = GamepadMapper().map(state(triangle=1, options=1, r1=1, create=1), 0.016)
    assert merge_into(inp, f) == ["open_chat"]
    assert inp.take_cycle() and inp.hud_visible is False
    assert inp.drive().zoom == gamepad.ZOOM_STEP


def test_chat_focus_stops_the_sticks_and_only_circle_acts():
    inp = InputState()
    inp.chat.open()
    f = GamepadMapper().map(state(axes(lx=1.0, ly=-1.0, rx=1.0, r2=1.0), cross=1, triangle=1, create=1, circle=1), 0.5)
    assert merge_into(inp, f) == ["cancel"]
    d = inp.drive()
    assert (d.forward, d.strafe, d.jump, d.run, d.d_yaw, d.zoom) == (0.0, 0.0, False, False, 0.0, 0.0)
    assert not inp.take_cycle()


def test_import_pulls_in_no_glfw():
    code = ("import sys, pyreborn3d, pyreborn3d.gamepad\n"
            "bad = [m for m in ('numpy', 'pygame', 'moderngl', 'glfw', 'OpenGL') if m in sys.modules]\n"
            "print(bad)\nsys.exit(1 if bad else 0)\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_held_button_after_a_missing_state_is_not_a_new_press():
    m = GamepadMapper()
    assert m.map(state(triangle=1, options=1, create=1), 0.016).cycle_camera
    m.map(None, 0.016)                                       # a transient missing reading
    f = m.map(state(triangle=1, options=1, create=1), 0.016)
    assert not (f.cycle_camera or f.toggle_hud or f.open_chat)
    m.map(state(), 0.016)
    assert m.map(state(triangle=1), 0.016).cycle_camera     # a real new press still fires
    m.reset()
    assert not m.map(state(triangle=1), 0.016).cycle_camera
